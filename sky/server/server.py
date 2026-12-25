"""SkyPilot API Server exposing RESTful APIs."""

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime
import hashlib
import hmac
import html
import json
import multiprocessing
import os
import pathlib
import posixpath
import re
import resource
import secrets
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import traceback
import typing
from typing import (AbstractSet, Any, Callable, Dict, List, Literal, Optional,
                    Set, Tuple, Type, Union)
import uuid
import zipfile

import aiofiles
import anyio
import fastapi
from fastapi.middleware import cors
import jwt as pyjwt
import starlette.background
import starlette.datastructures
import starlette.middleware
import starlette.requests
import starlette.types
import uvloop

import sky
from sky import catalog
from sky import check as sky_check
from sky import clouds
from sky import core
from sky import exceptions
from sky import execution
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.data import storage_utils
from sky.jobs import state as managed_job_state
from sky.jobs import utils as managed_job_utils
from sky.jobs.server import server as jobs_rest
from sky.metrics import utils as metrics_utils
from sky.provision import metadata_utils
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.provision.slurm import utils as slurm_utils
from sky.recipes import server as recipes_rest
from sky.schemas.api import responses
from sky.serve import serve_state
from sky.serve.server import server as serve_rest
from sky.server import caller_usage
from sky.server import clean_env as clean_env_module
from sky.server import common
from sky.server import config as server_config
from sky.server import constants as server_constants
from sky.server import csp_utils
from sky.server import daemons
from sky.server import download_utils
from sky.server import local_disk
from sky.server import local_disk_gc
from sky.server import loop_stall
from sky.server import metrics
from sky.server import middleware_utils
from sky.server import plugins
from sky.server import state
from sky.server import stream_utils
from sky.server import version_check
from sky.server import versions
from sky.server import websocket_utils
from sky.server.api_reference import routes as api_reference_rest
from sky.server.api_reference import urls as api_reference_urls
from sky.server.auth import db_lookup
from sky.server.auth import impersonation
from sky.server.auth import loopback
from sky.server.auth import oauth2_proxy
from sky.server.auth import sa_token_cache
from sky.server.auth import sessions as auth_sessions
from sky.server.blob import blob_storage as bs
from sky.server.requests import executor
from sky.server.requests import log_provider
from sky.server.requests import payloads
from sky.server.requests import preconditions
from sky.server.requests import request_names
from sky.server.requests import requests as requests_lib
from sky.server.requests import role_filter
from sky.server.requests import threads
from sky.server.requests import workspace_access
from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.ssh_node_pools import server as ssh_node_pools_rest
from sky.usage import usage_lib
from sky.users import permission
from sky.users import rbac
from sky.users import server as users_rest
from sky.users import token_service
from sky.utils import admin_policy_utils
from sky.utils import asyncio_utils
from sky.utils import command_runner
from sky.utils import common as common_lib
from sky.utils import common_utils
from sky.utils import context
from sky.utils import context_utils
from sky.utils import controller_utils
from sky.utils import dag_utils
from sky.utils import debug_utils
from sky.utils import env_options
from sky.utils import interactive_utils
from sky.utils import perf_utils
from sky.utils import schemas
from sky.utils import status_lib
from sky.utils import subprocess_utils
from sky.utils import ux_utils
from sky.utils.db import db_utils
from sky.utils.db import sqlalchemy_deps
from sky.utils.kubernetes import exec_auth_cache
from sky.utils.kubernetes import gpu_labeler
from sky.volumes.server import server as volumes_rest
from sky.workspaces import constants as workspace_constants
from sky.workspaces import core as workspaces_core
from sky.workspaces import server as workspaces_rest
from sky.workspaces import visibility

if typing.TYPE_CHECKING:
    from sky import backends

# pylint: disable=ungrouped-imports
if sys.version_info >= (3, 10):
    from typing import ParamSpec
else:
    from typing_extensions import ParamSpec

P = ParamSpec('P')

_SERVER_USER_HASH_KEY = 'server_user_hash'
_INTERNAL_AUTH_TOKEN_DB_KEY = 'internal_auth_token'

logger = sky_logging.init_logger(__name__)

# Grace period for srun to exit after SIGTERM before the Slurm ssh proxy
# escalates to SIGKILL.
_SRUN_REAP_TIMEOUT_SECONDS = 5


def _reap_srun(proc: subprocess.Popen) -> None:
    """Waits for srun to exit, escalating to SIGKILL. Runs in a thread."""
    try:
        proc.wait(timeout=_SRUN_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning(f'srun did not exit within '
                       f'{_SRUN_REAP_TIMEOUT_SECONDS}s of SIGTERM; sending '
                       'SIGKILL.')
        proc.kill()
        proc.wait()


# TODO(zhwu): Streaming requests, such log tailing after sky launch or sky logs,
# need to be detached from the main requests queue. Otherwise, the streaming
# response will block other requests from being processed.


def _basic_auth_401_response(request: fastapi.Request, content: str):
    """Return a 401 response with basic auth realm."""
    middleware_utils.mark_rejection(request,
                                    middleware_utils.REJECT_REASON_UNAUTHORIZED)
    middleware_utils.mark_auth_rejection(request, content)
    return fastapi.responses.JSONResponse(
        status_code=401,
        headers={
            'WWW-Authenticate': 'Basic realm=\"SkyPilot\"',
            # Prevent CDNs/browsers from caching auth failures on cacheable
            # URLs (e.g. /dashboard/_next/...), which would otherwise poison
            # the dashboard for all subsequent users.
            'Cache-Control': 'no-store',
        },
        content=content)


def _bearer_auth_401_response(request: fastapi.Request,
                              content: Dict[str, str],
                              subject: Optional[str] = None):
    """Return a 401 response for bearer token authentication failures.

    `subject` is the service account the token was verified to belong to,
    when it was rejected after verification (revoked, expired, user gone).
    """
    middleware_utils.mark_rejection(request,
                                    middleware_utils.REJECT_REASON_UNAUTHORIZED)
    middleware_utils.mark_auth_rejection(request, content['detail'], subject)
    return fastapi.responses.JSONResponse(
        status_code=401,
        headers={
            # Prevent CDNs/browsers from caching auth failures on cacheable
            # URLs (e.g. /dashboard/_next/...), which would otherwise poison
            # the dashboard for all subsequent users.
            'Cache-Control': 'no-store',
        },
        content=content)


def _trusted_proxy_secret() -> Optional[bytes]:
    """The shared front-proxy secret, or None when enforcement is off.

    Set (by the Helm chart) only when authentication is enforced at the
    ingress. Unset for local servers, deployments exposed without auth, and
    deployments using the API server's built-in auth, which all keep the
    legacy behavior.
    """
    secret = os.environ.get(server_constants.TRUSTED_PROXY_SECRET_ENV_VAR, '')
    if not secret:
        return None
    return secret.encode('utf-8')


def _is_trusted_proxy_request(request: fastapi.Request) -> bool:
    """Whether the request is proven to originate from the front proxy.

    True when enforcement is off. When on, only requests presenting the shared
    secret in the proxy auth header — or the server's own internal requests —
    are trusted; everything else reached the API server without passing the
    front proxy, so identity headers it may carry are attacker-controlled.
    """
    secret = _trusted_proxy_secret()
    if secret is None:
        return True
    if loopback.is_trusted_local_request(request):
        return True
    provided = request.headers.get(server_constants.TRUSTED_PROXY_AUTH_HEADER,
                                   '')
    if not provided:
        return False
    return hmac.compare_digest(provided.encode('utf-8'), secret)


def _trusted_proxy_401_response(request: fastapi.Request):
    """Return a 401 response for requests that bypassed the front proxy."""
    middleware_utils.mark_rejection(request,
                                    middleware_utils.REJECT_REASON_UNAUTHORIZED)
    middleware_utils.mark_auth_rejection(
        request, 'Request did not come through the authenticated front proxy.')
    return fastapi.responses.JSONResponse(
        status_code=401,
        headers={
            'Cache-Control': 'no-store',
        },
        content={
            'detail': ('Authentication required: this API server only accepts '
                       'requests through its authenticated ingress (or with a '
                       'service account token / API server credentials).')
        })


def _find_basic_auth_user(username: str,
                          password: str) -> Optional[models.User]:
    """Look up and verify a basic-auth user. Sync: DB query + bcrypt verify.

    Runs on the auth thread executor — both the DB lookup and the
    (CPU-heavy) password hash verification would otherwise block the
    request event loop.
    """
    users = global_user_state.get_user_by_name(username)
    for user in users:
        if not user.name or not user.password:
            continue
        username_encoded = username.encode('utf8')
        db_username_encoded = user.name.encode('utf8')
        if (username_encoded == db_username_encoded and
                common.crypt_ctx.verify(password, user.password)):
            return user
    return None


async def _try_set_basic_auth_user(request: fastapi.Request):
    auth_header = request.headers.get('authorization')
    if not auth_header or not auth_header.lower().startswith('basic '):
        return

    # Check username and password
    encoded = auth_header.split(' ', 1)[1]
    try:
        decoded = base64.b64decode(encoded).decode()
        username, password = decoded.split(':', 1)
    except Exception:  # pylint: disable=broad-except
        return

    try:
        user = await db_lookup.call_with_deadline(_find_basic_auth_user,
                                                  username, password)
    except (asyncio.TimeoutError, exceptions.ConcurrentWorkerExhaustedError):
        # Best-effort only: this path serves /api/health, which must stay
        # available during a DB incident. Proceed unauthenticated instead
        # of failing the probe.
        logger.warning('Basic auth lookup unavailable on health path; '
                       'proceeding unauthenticated')
        return
    if user is not None:
        request.state.auth_user = user
        request.state.auth_source = metrics_utils.AUTH_SOURCE_BASIC


@middleware_utils.websocket_aware
class RBACMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to handle RBAC."""

    async def on_request(self, request: fastapi.Request):
        auth_user = getattr(request.state, 'auth_user', None)
        # Synchronous handlers run without a request context; record the
        # authenticated user so `common_utils.get_current_user()` names them
        # instead of falling back to the server's OS user. Recorded before
        # the RBAC exemptions below, which also cover handlers (e.g. under
        # `/api/`) that act on behalf of the user.
        if auth_user is not None:
            common_utils.set_current_auth_user(auth_user)
        # TODO(hailong): should have a list of paths
        # that are not checked for RBAC
        if (request.url.path.startswith('/dashboard/') or
                request.url.path.startswith('/api/')):
            return None

        if auth_user is None:
            return None

        permission_service = permission.permission_service
        # Check the role permission. Offload to the bounded auth thread
        # executor under a deadline: the check acquires the casbin enforcer
        # read lock (and reads the DB on a cache miss), so running it on
        # the loop lets a slow DB or a concurrent policy reload stall every
        # request on this worker. Fails closed: a timeout is a retryable
        # 503, never an allow.
        try:
            decision = await db_lookup.call_with_deadline(
                permission_service.authorize_endpoint, auth_user.id,
                request.url.path, request.method)
        except asyncio.TimeoutError:
            logger.error('RBAC check timed out, path: %s', request.url.path)
            return db_lookup.db_timeout_response(request)
        except exceptions.ConcurrentWorkerExhaustedError as e:
            logger.error(f'Concurrent worker exhausted during RBAC check: {e}')
            return db_lookup.worker_exhausted_response(request)
        if decision.blocked:
            middleware_utils.mark_rejection(
                request, middleware_utils.REJECT_REASON_FORBIDDEN)
            return fastapi.responses.JSONResponse(
                status_code=403, content={'detail': 'Forbidden'})
        middleware_utils.mark_rbac_allowed(request, auth_user.id)
        # So scheduling this request reuses the decision instead of asking the
        # permission authorizer again (`executor._may_skip_workspace_check`).
        workspace_access.record_skip_decision(auth_user.id, request.url.path,
                                              request.method,
                                              decision.skip_workspace_check)

        return None


class RequestIDMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to add a request ID to each request."""

    async def on_request(self, request: fastapi.Request):
        request.state.request_id = requests_lib.get_new_request_id()
        # Let code running inside the request (including synchronous handlers)
        # see the id through common_utils.
        common_utils.set_http_request_id(request.state.request_id,
                                         request.url.path)
        return None

    def on_response(self, request: fastapi.Request, status_code: int,
                    headers: starlette.datastructures.MutableHeaders) -> None:
        headers['X-Skypilot-Request-ID'] = request.state.request_id


def _strip_jwt_padding(jwt_token: str) -> str:
    """Remove base64 padding from each segment of a compact JWT.

    RFC 7515 compact serialization uses unpadded base64url, but some proxies
    emit padded segments: the AWS ALB ``x-amzn-oidc-data`` header is documented
    to include padding characters, and its 64-byte ES256 signature segment
    always ends in ``==``. PyJWT 2.14+ enforces the compact encoding rules and
    rejects any segment that contains ``=``, which would silently drop the
    identity (upstream: https://github.com/jpadilla/pyjwt/issues/1209).
    Stripping the padding is a pure normalization: the decoded bytes are
    identical, and this code path never verifies the signature.
    """
    return '.'.join(
        segment.rstrip('=') for segment in jwt_token.strip().split('.'))


def _extract_identity_from_jwt(
        jwt_token: str, claim: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract identity claim from a JWT token without verification.

    This is for trusted proxy scenarios where the external proxy has already
    verified the token. We only decode to extract the claim.

    Args:
        jwt_token: The JWT token string.
        claim: The claim name to extract (e.g., 'email', 'sub').

    Returns:
        (claim value, None) if found, otherwise (None, the reason the token
        is unusable, one of the metrics_utils.AUTH_PROXY_HEADER_* values).
    """
    try:
        # Trusted proxy scenario - skip all verification since the proxy
        # has already authenticated the request
        payload = pyjwt.decode(_strip_jwt_padding(jwt_token),
                               options={
                                   'verify_signature': False,
                                   'verify_exp': False,
                                   'verify_aud': False,
                               })
    except pyjwt.exceptions.DecodeError as e:
        # The proxy set the header but it cannot be parsed, so the request
        # proceeds without an identity. That must not be silent.
        logger.warning(f'Failed to decode JWT from header: {e}')
        return None, metrics_utils.AUTH_PROXY_HEADER_JWT_DECODE_ERROR
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Unexpected error decoding JWT: {e}')
        return None, metrics_utils.AUTH_PROXY_HEADER_JWT_DECODE_ERROR
    identity = payload.get(claim)
    if not identity or not isinstance(identity, str):
        logger.warning(f'JWT from header has no usable {claim!r} claim')
        return None, metrics_utils.AUTH_PROXY_HEADER_JWT_CLAIM_MISSING
    return identity, None


def _extract_user_from_header(
    request: fastapi.Request,
    proxy_config: server_config.ExternalProxyConfig,
    count_unusable: bool = False,
) -> Optional[models.User]:
    """Extract user identity from request header.

    Supports both plaintext headers (e.g., X-Auth-Request-Email) and
    JWT-encoded headers. With count_unusable, a header that is present but
    yields no identity is counted in the unusable-header metric, and marked on
    the request for `AnonymousRequestMiddleware`.
    """
    if proxy_config.header_name not in request.headers:
        return None

    header_value = request.headers[proxy_config.header_name]

    user_name: Optional[str]
    unusable_reason: Optional[str]
    if not header_value:
        user_name, unusable_reason = None, metrics_utils.AUTH_PROXY_HEADER_EMPTY
    elif proxy_config.header_format == 'jwt':
        user_name, unusable_reason = _extract_identity_from_jwt(
            header_value, proxy_config.jwt_identity_claim)
    else:
        user_name, unusable_reason = header_value, None

    if not user_name:
        if count_unusable:
            middleware_utils.record_safely(
                'an unusable auth proxy header',
                middleware_utils.increment,
                metrics_utils.SKY_APISERVER_AUTH_PROXY_HEADER_UNUSABLE_TOTAL,
                reason=unusable_reason)
            # An empty header carries no identity to misread, so it counts as
            # an absent one.
            request.state.auth_proxy_header_unusable = (
                unusable_reason != metrics_utils.AUTH_PROXY_HEADER_EMPTY)
        return None

    # MD5 only derives a stable user id from the (non-secret) user name;
    # not a security use.
    user_hash = hashlib.md5(
        user_name.encode(),
        usedforsecurity=False).hexdigest()[:common_utils.USER_HASH_LENGTH]
    if proxy_config.enabled:
        return models.User(id=user_hash,
                           name=user_name,
                           user_type=models.UserType.LEGACY.value)
    else:
        return models.User(id=user_hash,
                           name=user_name,
                           user_type=models.UserType.SSO.value)


def _get_auth_user_header(request: fastapi.Request) -> Optional[models.User]:
    """Legacy function for backward compatibility.

    This function is used by _generate_auth_token() which does not have
    access to the middleware config. It uses the default configuration
    which is backward compatible.
    """
    proxy_config = server_config.load_external_proxy_config()
    return _extract_user_from_header(request, proxy_config)


def _generate_auth_token(request: fastapi.Request) -> str:
    """Generate an auth token from the request.

    The token contains the user info and cookies, base64 encoded.
    Used by both /token and /api/v1/auth/authorize endpoints.
    """
    user = _get_auth_user_header(request)
    token_data = {
        # Token version number, bump for backwards incompatible changes.
        'v': 1,
        'user': user.id if user is not None else None,
        'cookies': dict(request.cookies),
    }
    json_bytes = json.dumps(token_data).encode('utf-8')
    return base64.b64encode(json_bytes).decode('utf-8')


@middleware_utils.websocket_aware
class InitializeRequestAuthUserMiddleware(middleware_utils.ASGIMiddleware):
    """Resets the per-request auth state the auth middlewares fill in."""

    async def on_request(self, request: fastapi.Request):
        # Make sure that request.state.auth_user is set. Otherwise, we may get a
        # KeyError while trying to read it.
        request.state.auth_user = None
        # The service account behind an impersonated request, see
        # ImpersonationMiddleware.
        request.state.impersonator = None
        # Which middleware set auth_user, for SKY_APISERVER_REQUEST_AUTH_TOTAL.
        request.state.auth_source = None
        return None


@middleware_utils.websocket_aware
class BasicAuthMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to handle HTTP Basic Auth."""

    async def on_request(self, request: fastapi.Request):
        # If a previous middleware already authenticated the user, pass through
        if request.state.auth_user is not None:
            return None

        if loopback.is_trusted_local_request(request):
            return None

        if request.url.path.startswith('/api/health'):
            # Try to set the auth user from basic auth
            await _try_set_basic_auth_user(request)
            return None

        auth_header = request.headers.get('authorization')
        if not auth_header:
            return _basic_auth_401_response(request, 'Authentication required')

        # Only handle basic auth
        if not auth_header.lower().startswith('basic '):
            return _basic_auth_401_response(request,
                                            'Invalid authentication method')

        # Check username and password
        encoded = auth_header.split(' ', 1)[1]
        try:
            decoded = base64.b64decode(encoded).decode()
            username, password = decoded.split(':', 1)
        except Exception:  # pylint: disable=broad-except
            return _basic_auth_401_response(request, 'Invalid basic auth')

        # Offload the DB lookup + bcrypt verification to the bounded auth
        # thread executor under a deadline, so a slow DB (or the CPU-heavy
        # hash verification) cannot stall the request event loop or hold
        # executor threads indefinitely. Both failure modes convert to a
        # 503 here: app-level exception handlers wrap the router only, so
        # an exception raised in a middleware surfaces as a bare 500,
        # which clients do not retry.
        try:
            user = await db_lookup.call_with_deadline(_find_basic_auth_user,
                                                      username, password)
        except asyncio.TimeoutError:
            logger.error('Basic auth DB lookup timed out, path: %s',
                         request.url.path)
            return db_lookup.db_timeout_response(request)
        except exceptions.ConcurrentWorkerExhaustedError as e:
            logger.error(f'Concurrent worker exhausted during basic auth: {e}')
            return db_lookup.worker_exhausted_response(request)
        if user is None:
            return _basic_auth_401_response(request, 'Invalid credentials')
        request.state.auth_user = user
        request.state.auth_source = metrics_utils.AUTH_SOURCE_BASIC

        return None


# Minimum seconds between persisted last_used_at updates per service-account
# token. The update is an UPDATE on the token's single DB row, so Postgres
# row-level locking serializes it across the whole deployment; with an
# unthrottled per-request write, a high-concurrency SDK fleet sharing one
# token queues on that row lock, each waiter pinning an auth-executor thread
# and a sync DB connection, until the auth executor exhausts and unrelated
# requests fail with retryable 503s. last_used_at is an audit/freshness
# field, so interval granularity is sufficient; each server process writes at
# most once per interval per token.
_SA_LAST_USED_UPDATE_INTERVAL_SECONDS = 60


async def _update_token_last_used(token_id: str) -> None:
    try:
        await db_lookup.call_with_deadline(
            global_user_state.update_service_account_token_last_used, token_id,
            _SA_LAST_USED_UPDATE_INTERVAL_SECONDS)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to update token last used time: {e}')


@middleware_utils.websocket_aware
class BearerTokenMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to handle Bearer Token Auth (Service Accounts)."""

    async def on_request(self, request: fastapi.Request):
        """Make sure correct bearer token auth is present.

        1. If the request has the X-Skypilot-Auth-Mode: token header, it must
           have a valid bearer token.
        2. For backwards compatibility, if the request has a Bearer token
           beginning with "sky_" (even if X-Skypilot-Auth-Mode is not present),
           it must be a valid token.
        3. If X-Skypilot-Auth-Mode is not set to "token", and there is no Bearer
           token beginning with "sky_", allow the request to continue.

        In conjunction with an auth proxy, the idea is to make the auth proxy
        bypass requests with bearer tokens, instead setting the
        X-Skypilot-Auth-Mode header. The auth proxy should either validate the
        auth or set the header X-Skypilot-Auth-Mode: token.
        """
        # If a previous middleware already authenticated the user, pass through
        if request.state.auth_user is not None:
            return None

        has_skypilot_auth_header = (
            request.headers.get('X-Skypilot-Auth-Mode') == 'token')
        auth_header = request.headers.get('authorization')
        has_bearer_token_starting_with_sky = (
            auth_header and auth_header.lower().startswith('bearer ') and
            auth_header.split(' ', 1)[1].startswith('sky_'))

        if (not has_skypilot_auth_header and
                not has_bearer_token_starting_with_sky):
            # This is case #3 above. We do not need to validate the request.
            # No Bearer token, continue with normal processing (OAuth2 cookies,
            # etc.)
            return None
        # After this point, all requests must be validated.

        if auth_header is None:
            return _bearer_auth_401_response(
                request, {'detail': 'Authentication required'})

        # Extract token
        split_header = auth_header.split(' ', 1)
        if split_header[0].lower() != 'bearer':
            return _bearer_auth_401_response(
                request, {'detail': 'Invalid authentication method'})
        sa_token = split_header[1]

        # Handle SkyPilot service account tokens
        return await self._handle_service_account_token(request, sa_token)

    async def _handle_service_account_token(
            self, request: fastapi.Request,
            sa_token: str) -> Optional[fastapi.Response]:
        """Handle SkyPilot service account tokens."""
        # Check if service account tokens are enabled
        sa_enabled = os.environ.get(constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS,
                                    'false').lower()
        if sa_enabled != 'true':
            return _bearer_auth_401_response(
                request, {'detail': 'Service account authentication disabled'})

        service = token_service.token_service

        try:
            # Load the signing secret off the event loop and under the same
            # deadline as the lookups below. On the first
            # service-account-authenticated request of a process this reads
            # the database, and every other DB call in this handler is
            # bounded for the reasons db_lookup's docstring gives.
            #
            # Gated, because after that first request this is an `is not None`
            # check. The auth executor rejects rather than queues once its 32
            # slots are in flight, so dispatching a no-op would let a request
            # needing no database work be turned away with a worker-exhausted
            # 503 -- on the scarcest resource in exactly the degraded-database
            # conditions this path has to survive.
            if not service.secret_loaded():
                await db_lookup.call_with_deadline(service.ensure_secret_loaded)

            # Verify and decode JWT token. Pure CPU work now that the secret
            # is loaded.
            payload = service.verify_token(sa_token)

            if payload is None:
                logger.warning('Service account token verification failed')
                return _bearer_auth_401_response(
                    request,
                    {'detail': 'Invalid or expired service account token'})

            # Extract user information from JWT payload
            user_id = payload.get('sub')
            user_name = payload.get('name')
            token_id = payload.get('token_id')

            if not user_id or not token_id:
                logger.warning(
                    'Invalid token payload: missing user_id or token_id')
                return _bearer_auth_401_response(
                    request, {'detail': 'Invalid token payload'})

            # Look up the token row by its sha256 hash. This is what makes
            # revocation (row deleted) and rotation (row's hash replaced)
            # take effect within the `sa_token_cache` TTL -- the JWT alone
            # cannot be revoked.
            # We match on hash rather than token_id because rotation updates
            # the row's hash but keeps the original token_id, while the new
            # JWT carries a freshly-generated token_id; only the hash is
            # consistent between the live JWT and the live DB row.
            incoming_hash = hashlib.sha256(sa_token.encode()).hexdigest()
            cached = sa_token_cache.get(incoming_hash)
            if cached is None:
                # Offload the sync DB lookups to the bounded auth thread
                # executor under a deadline, so a slow/locked DB cannot stall
                # the request event loop (this runs on the loop for every
                # service-account-authenticated request) nor hold executor
                # threads for as long as the DB layer allows. The auth
                # executor is kept separate from the request executor so
                # long-lived streaming requests cannot starve authentication;
                # timeouts and executor exhaustion are converted to retryable
                # 503s below.
                token_row, user_info = await db_lookup.call_with_deadline(
                    sa_token_cache.fetch_token_and_user, incoming_hash, user_id)
            else:
                token_row, user_info = cached
            if token_row is None:
                logger.warning(
                    f'Service account token {token_id} not found in DB '
                    '(revoked or rotated)')
                return _bearer_auth_401_response(
                    request,
                    {'detail': 'Service account token revoked or rotated'},
                    subject=user_id)

            if (token_row['expires_at'] is not None and
                    token_row['expires_at'] < int(time.time())):
                logger.warning(f'Service account token {token_id} has expired')
                return _bearer_auth_401_response(
                    request, {'detail': 'Service account token has expired'},
                    subject=user_id)

            if user_info is None:
                logger.warning(
                    f'Service account user {user_id} no longer exists')
                return _bearer_auth_401_response(
                    request,
                    {'detail': 'Service account user no longer exists'},
                    subject=user_id)
            if cached is None:
                sa_token_cache.put(incoming_hash, token_row, user_info)

            # Update last used timestamp for token tracking, skipped while
            # the row's last_used_at is fresher than
            # _SA_LAST_USED_UPDATE_INTERVAL_SECONDS (see the constant for
            # why an unthrottled per-request write is dangerous). This
            # pre-check filters the steady state for free (the row is
            # already in hand); the interval is ALSO passed to the update,
            # whose WHERE clause re-checks staleness atomically, so the
            # in-flight requests that all read a stale timestamp at an
            # interval boundary collapse to one real write instead of
            # herding on the row lock. Use the DB row's token_id (not the
            # JWT's): after rotation the JWT carries a different token_id
            # than the DB row.
            last_used_at = token_row.get('last_used_at')
            now = time.time()
            if (last_used_at is None or now - last_used_at >=
                    _SA_LAST_USED_UPDATE_INTERVAL_SECONDS):
                # The row may be cached: later hits must see it as fresh.
                token_row['last_used_at'] = int(now)
                asyncio_utils.run_in_background(
                    _update_token_last_used(token_row['token_id']))

            # Set the authenticated user
            auth_user = models.User(id=user_id,
                                    name=user_name or user_info.name)
            request.state.auth_user = auth_user
            request.state.auth_source = metrics_utils.AUTH_SOURCE_BEARER

            logger.debug(f'Authenticated service account: {user_id}')

        except asyncio.TimeoutError:
            # Convert to a retryable 503 here (not a 401 below, and not a
            # raise): app-level exception handlers wrap the router only, so
            # an exception raised in a middleware surfaces as a bare 500,
            # which clients do not retry.
            logger.error('Service account auth DB lookup timed out')
            return db_lookup.db_timeout_response(request)
        except exceptions.ConcurrentWorkerExhaustedError as e:
            # Same reasoning as the timeout above: convert in-middleware so
            # the client sees a retryable 503 instead of a bare 500.
            logger.error(f'Concurrent worker exhausted during service account '
                         f'auth: {e}')
            return db_lookup.worker_exhausted_response(request)
        except token_service.JWTSecretUnavailableError as e:
            # Above the catch-all on purpose: a 401 would tell the caller its
            # token is bad and send it off to rotate credentials, when the
            # token is fine and the database is not.
            logger.error(f'Service account auth unavailable: {e}')
            return db_lookup.jwt_secret_unavailable_response(request)
        except Exception as e:  # pylint: disable=broad-except
            # A 500: the token was never judged, so a 401 would send the
            # caller to re-login (and audit a credential failure), and a 503
            # would make the client wait out a bug for its 503 retry budget.
            logger.error(f'Service account authentication failed: {e}',
                         exc_info=True)
            middleware_utils.mark_rejection(
                request, middleware_utils.REJECT_REASON_UNHANDLED_EXCEPTION)
            return fastapi.responses.JSONResponse(
                status_code=500,
                headers={'Cache-Control': 'no-store'},
                content={
                    'detail': f'Service account authentication failed: {e}'
                })

        return None


@middleware_utils.websocket_aware
class ImpersonationMiddleware(middleware_utils.ASGIMiddleware):
    """Lets a caller act as another user, as `impersonation.check` allows.

    A request carrying the impersonation header runs as the named user: the
    user owns what the request creates, and RBAC and workspace checks apply to
    the user. Every impersonated request is logged with the caller behind it,
    which stays on `request.state.impersonator`. A refused impersonation is a
    403 whose detail says why.
    """

    async def on_request(self, request: fastapi.Request):
        target = request.headers.get(server_constants.IMPERSONATE_USER_HEADER)
        if target is None:
            return None
        # Clients run a health check before each call; a refusal there would
        # read as an unreachable server instead of the reason.
        if request.url.path.startswith('/api/health'):
            return None
        caller = request.state.auth_user
        # Also unset for session cookies, which plugin middleware reads later.
        if caller is None:
            return self._reject(
                request, 'Impersonation requires a service account token.')
        # Before taking an auth worker, which the other refusals need.
        try:
            impersonation.precheck(caller, request.url.path, request.method)
        except impersonation.Refused as e:
            return self._reject(request, e.detail)
        try:
            user = await db_lookup.call_with_deadline(impersonation.check,
                                                      caller, target.strip(),
                                                      request.url.path,
                                                      request.method)
        except impersonation.Refused as e:
            return self._reject(request, e.detail)
        except asyncio.TimeoutError:
            logger.error('Impersonation DB lookup timed out')
            return db_lookup.db_timeout_response(request)
        except exceptions.ConcurrentWorkerExhaustedError as e:
            logger.error(
                f'Concurrent worker exhausted during impersonation: {e}')
            return db_lookup.worker_exhausted_response(request)

        request_id = getattr(request.state, 'request_id', None)
        logger.info(f'{caller.name!r} ({caller.id}) is acting as user '
                    f'{user.name!r} ({user.id}): {request.method} '
                    f'{request.url.path} (request ID: {request_id})')
        request.state.impersonator = caller
        caller_usage.set_impersonator(caller)
        request.state.auth_user = models.User(id=user.id, name=user.name)
        return None

    @staticmethod
    def _reject(request: fastapi.Request,
                detail: str) -> fastapi.responses.JSONResponse:
        middleware_utils.mark_rejection(
            request, middleware_utils.REJECT_REASON_FORBIDDEN)
        return fastapi.responses.JSONResponse(status_code=403,
                                              content={'detail': detail})


@middleware_utils.websocket_aware
class TrustedProxyAuthMiddleware(middleware_utils.ASGIMiddleware):
    """Reject anonymous requests that did not pass the front proxy.

    Only active when the trusted-proxy secret is configured (the Helm chart
    sets it when authentication is enforced at the ingress). In that mode an
    anonymous request that lacks the proxy secret bypassed the ingress (e.g.,
    a pod in the cluster reaching the ClusterIP Service directly), where the
    legacy behavior would treat it as admin. It is rejected here instead.

    Unaffected: requests authenticated by a service account token or the
    built-in auth (auth_user is set by then — this middleware runs after all
    auth middlewares), requests carrying the proxy secret (they passed the
    ingress, which authenticated them), the server's own internal requests,
    and /api/health, which stays reachable anonymously for probes.

    With the secret unset (local servers, no-auth deployments, built-in
    server auth) this middleware passes everything through, preserving the
    legacy behavior exactly.
    """

    async def on_request(self, request: fastapi.Request):
        if _trusted_proxy_secret() is None:
            return None
        if request.state.auth_user is not None:
            # Authenticated by a bearer token, built-in auth, or a verified
            # proxy identity header.
            return None
        if _is_trusted_proxy_request(request):
            # Passed the front proxy (verified secret) or internal.
            return None
        if request.url.path.startswith('/api/health'):
            return None
        return _trusted_proxy_401_response(request)


# Reachable without an identity on a server that rejects anonymous requests:
# health checks, unchanged (a proxy may exempt them from auth, so marking them
# anonymous would tell logged-in clients to log in), and the CLI login poll
# (bound to its PKCE verifier).
_ANONYMOUS_ALLOWED_PATHS = ('/api/health', '/api/v1/auth/token')


@middleware_utils.websocket_aware
class AnonymousRequestMiddleware(middleware_utils.ASGIMiddleware):
    """Reject requests without an identity on an external proxy server.

    See `server_config.rejects_anonymous_requests`. A request whose identity
    header cannot be read is always rejected: only a server configured for JWT
    headers can get one. Innermost, so every core and plugin authentication
    middleware has had its chance to set auth_user. Unaffected: the server's own
    internal requests, and paths an auth middleware marked as allowed
    anonymously (`anonymous_user`).
    """

    async def on_request(self, request: fastapi.Request):
        if (request.state.auth_user is not None or
                getattr(request.state, 'anonymous_user', False) or
                loopback.is_trusted_local_request(request)):
            return None
        if not (getattr(request.state, 'auth_proxy_header_unusable', False) or
                server_config.rejects_anonymous_requests()):
            return None
        if request.url.path in _ANONYMOUS_ALLOWED_PATHS:
            return None
        middleware_utils.mark_rejection(
            request, middleware_utils.REJECT_REASON_UNAUTHORIZED)
        middleware_utils.mark_auth_rejection(
            request, 'Request without an identity on an external proxy '
            'server.')
        return fastapi.responses.JSONResponse(
            status_code=401,
            headers={'Cache-Control': 'no-store'},
            content={
                'detail': ('Authentication required: log in through the '
                           'authenticating proxy, or use a service account '
                           'token.')
            })


@middleware_utils.websocket_aware
class AuthProxyMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to handle external auth proxy.

    This middleware extracts user identity from HTTP headers set by an
    external authentication proxy (e.g., oauth2-proxy)
    """

    # pylint: disable=redefined-outer-name
    def __init__(self, app):
        super().__init__(app)
        self.config = server_config.load_external_proxy_config()
        if self.config.enabled:
            logger.debug('AuthProxyMiddleware enabled with header: '
                         f'{self.config.header_name}, '
                         f'format: {self.config.header_format}')
        else:
            logger.debug('AuthProxyMiddleware disabled via configuration')

    async def on_request(self, request: fastapi.Request):
        if not self.config.enabled:
            return None

        # With the trusted-proxy secret configured, the identity header is
        # only honored on requests proven to come from the front proxy (or
        # internal): a request that reached the API server directly could
        # carry a spoofed header and must not mint an identity.
        if (_trusted_proxy_secret() is not None and
                not _is_trusted_proxy_request(request)):
            return None

        # A header next to an already-authenticated identity is ignored
        # below, so it is not an unusable one.
        auth_user = _extract_user_from_header(
            request,
            self.config,
            count_unusable=request.state.auth_user is None)

        if request.state.auth_user is not None:
            # Previous middleware is trusted more than this middleware.  For
            # instance, a client could set the Authorization and the
            # X-Auth-Request-Email header. In that case, the auth proxy will be
            # skipped and we should rely on the Bearer token to authenticate the
            # user - but that means the user could set X-Auth-Request-Email to
            # whatever the user wants. We should thus ignore it.
            if auth_user is not None:
                logger.debug('Warning: ignoring auth proxy header since the '
                             'auth user was already set.')
            return None

        # Add user to database if auth_user is present. Offload the sync DB
        # upsert to the bounded auth thread executor under a deadline (it
        # would otherwise run on the event loop for every
        # auth-proxy-authenticated request); failures convert to retryable
        # 503s here because app-level exception handlers cannot see
        # exceptions raised in middlewares.
        if auth_user is not None:
            try:
                newly_added = await db_lookup.call_with_deadline(
                    global_user_state.add_or_update_user, auth_user)
            except asyncio.TimeoutError:
                logger.error('Auth proxy user upsert timed out')
                return db_lookup.db_timeout_response(request)
            except exceptions.ConcurrentWorkerExhaustedError as e:
                logger.error(f'Concurrent worker exhausted during auth proxy '
                             f'user upsert: {e}')
                return db_lookup.worker_exhausted_response(request)
            except exceptions.UserIdConflictError as e:
                return db_lookup.user_id_conflict_response(e, request)
            # Same deadline as the upsert above; see the helper for why a new
            # user's seed is awaited while a returning one's repair is queued.
            failed = await db_lookup.ensure_role_for_authenticated_user(
                auth_user.id,
                newly_added,
                request=request,
                actor=auth_user.name or auth_user.id)
            if failed is not None:
                return failed

        # Store user info in request.state for access by GET endpoints
        if auth_user is not None:
            request.state.auth_user = auth_user
            request.state.auth_source = metrics_utils.AUTH_SOURCE_PROXY_HEADER

        return None


# Default expiration time for upload ids before cleanup.
_DEFAULT_UPLOAD_EXPIRATION_TIME = datetime.timedelta(hours=1)
# Key: (upload_id, user_hash), Value: the time when the upload id needs to be
# cleaned up.
upload_ids_to_cleanup: Dict[Tuple[str, str], datetime.datetime] = {}


async def cleanup_upload_ids():
    """Cleans up the temporary chunks uploaded by the client after a delay."""
    # Clean up the temporary chunks uploaded by the client after an hour. This
    # is to prevent stale chunks taking up space on the API server.
    while True:
        await asyncio.sleep(3600)
        current_time = datetime.datetime.now()
        # We use list() to avoid modifying the dict while iterating over it.
        upload_ids_to_cleanup_list = list(upload_ids_to_cleanup.items())
        for (upload_id, user_hash), expire_time in upload_ids_to_cleanup_list:
            if current_time > expire_time:
                # Guard each entry so one bad entry (e.g. a filesystem error)
                # cannot kill the loop for the rest of the worker's life. The
                # upload handler is the only writer and validates before
                # queueing, so this is robustness, not a second check.
                try:
                    logger.info(f'Cleaning up upload id: {upload_id}')
                    client_file_mounts_dir = (
                        common.API_SERVER_CLIENT_DIR.expanduser().resolve() /
                        user_hash / 'file_mounts')
                    # A missing dir is normal (single-chunk upload, or an
                    # earlier partial cleanup); any other rmtree error must
                    # reach the handler so the entry is kept and retried, not
                    # swallowed by ignore_errors.
                    try:
                        shutil.rmtree(client_file_mounts_dir / upload_id)
                    except FileNotFoundError:
                        pass
                    (client_file_mounts_dir /
                     upload_id).with_suffix('.zip').unlink(missing_ok=True)
                except Exception as e:  # pylint: disable=broad-except
                    # Keep the entry so a later sweep retries; a transient
                    # error (e.g. a temporary permission failure) would
                    # otherwise strand the chunks on disk.
                    logger.warning(f'Failed to clean up upload id '
                                   f'{upload_id}, will retry: {e}')
                else:
                    upload_ids_to_cleanup.pop((upload_id, user_hash))


def cleanup_unreferenced_file_mounts_once():
    """Run one pass of the blob GC: delete blobs nobody references."""
    storage = bs.get_blob_storage()

    with storage.gc_lock() as should_run:
        if not should_run:
            logger.debug('Another server is running blob GC, skipping')
            return

        # A blob is kept alive by an active API request (e.g. the submit
        # request that is still running), a non-terminal managed job that
        # was started from it, or a service/pool that launches replicas
        # from it.
        active_blob_ids = (requests_lib.get_active_file_mounts_blob_ids() |
                           managed_job_state.get_active_file_mounts_blob_ids() |
                           serve_state.get_active_file_mounts_blob_ids())
        grace_cutoff = time.time() - bs.GC_GRACE_SECONDS

        for user_id in storage.list_users():
            try:
                for blob_id, mtime in storage.list_blob_ids(user_id):
                    if (blob_id not in active_blob_ids and
                            mtime < grace_cutoff):
                        logger.info(f'GC: removing unreferenced blob '
                                    f'{blob_id} for user {user_id}')
                        storage.delete_blob(user_id, blob_id)
                storage.release_stale_uploads(user_id)
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Error cleaning filemounts dir: {user_id}: '
                             f'{common_utils.format_exception(e)}')


async def cleanup_unreferenced_file_mounts():
    """Delete file mounts not referenced by any active request."""
    while True:
        await asyncio.sleep(3600)  # Run every hour
        try:
            # Synced cleanup, run in a thread to avoid blocking the event loop.
            await asyncio.to_thread(cleanup_unreferenced_file_mounts_once)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Error in cleanup_unreferenced_file_mounts: '
                         f'{common_utils.format_exception(e)}')


async def cleanup_clients_tmp():
    """Delete expired client tmp directories and deprecated task YAMLs.

    Downloaded logs are transient — synced from the cluster for the client
    to download, then no longer needed.  Clean up anything older than the
    blob GC grace period (1 hour by default).
    """

    def _do_cleanup():
        tmp_dir = bs.get_blob_storage().download_tmp_base_dir()
        if tmp_dir is None:
            # Backend shares the persistent log dir; no separate
            # cleanup needed.
            return
        if not os.path.exists(tmp_dir):
            return
        cutoff = time.time() - bs.GC_GRACE_SECONDS
        for user_entry in os.scandir(tmp_dir):
            if not user_entry.is_dir():
                continue
            for entry in os.scandir(user_entry.path):
                if entry.is_dir():
                    try:
                        if entry.stat().st_mtime < cutoff:
                            shutil.rmtree(entry.path, ignore_errors=True)
                    except OSError:
                        pass
                elif entry.name.endswith('_translated.yaml'):
                    # Deprecated: task YAMLs are no longer persisted, so any
                    # file left here is unreferenced regardless of its age.
                    # TODO(aylei): remove in next major release
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass

    while True:
        await asyncio.sleep(3600)
        try:
            # Offloaded to a worker thread: the event loop must not block.
            await anyio.to_thread.run_sync(_do_cleanup, abandon_on_cancel=True)
        except Exception as e:  # pylint: disable=broad-except
            logger.error('Error in cleanup_clients_tmp: '
                         f'{common_utils.format_exception(e)}')


def _record_sky_logs_metrics(sky_logs_dir: str, top_level_entries: int,
                             removed: int, duration: float) -> None:
    """Publish the ~/sky_logs retention instruments for one sweep."""
    if not metrics_utils.METRICS_ENABLED:
        return
    pid = str(os.getpid())
    metrics_utils.SKY_APISERVER_SKY_LOGS_TOP_LEVEL_ENTRIES.labels(
        pid=pid).set(top_level_entries)
    metrics_utils.SKY_APISERVER_SKY_LOGS_PRUNE_DURATION_SECONDS.labels(
        pid=pid).set(duration)
    metrics_utils.SKY_APISERVER_SKY_LOGS_PRUNED_ENTRIES_TOTAL.inc(removed)
    try:
        fs = os.statvfs(sky_logs_dir)
    except OSError as e:
        logger.debug(f'Failed to stat the filesystem hosting {sky_logs_dir}: '
                     f'{e}')
        return
    metrics_utils.SKY_APISERVER_SKY_LOGS_FS_USED_BYTES.labels(pid=pid).set(
        (fs.f_blocks - fs.f_bfree) * fs.f_frsize)


def _prune_sky_logs(cutoff: float) -> int:
    """Remove ~/sky_logs artifacts older than cutoff; returns count removed.

    Only sky-* dirs are swept, sparing the job/request log trees that share
    ~/sky_logs (api_server/, jobs_controller/, managed_jobs/, <job_id>-*).
    Dirs holding the provision log of an existing cluster are kept regardless
    of age so /provision_logs keeps serving live clusters; once the cluster
    is terminated its logs fall back to the age-based retention.
    """
    start_time = time.time()
    sky_logs_dir = os.path.expanduser(constants.SKY_LOGS_DIRECTORY)
    if not os.path.isdir(sky_logs_dir):
        return 0
    protected_dirs = {
        os.path.basename(os.path.dirname(path))
        for path in global_user_state.get_all_cluster_provision_log_paths()
    }
    removed = 0
    top_level_entries = 0
    # os.stat releases the GIL during the stat syscall; DirEntry.stat() and
    # is_dir() on Python 3.10 do not (fixed in 3.11.0, python/cpython#89175).
    # On a high-latency filesystem (e.g. ~/sky_logs on NFS at ~1ms per stat),
    # a DirEntry-based walk over tens of thousands of entries becomes one long
    # GIL critical section that starves every other thread in the process.
    # Safe to use the DirEntry methods again once the minimum Python is 3.11.
    for entry in os.scandir(sky_logs_dir):
        top_level_entries += 1
        if not entry.name.startswith('sky-') or entry.name in protected_dirs:
            continue
        try:
            st = os.stat(entry.path, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode) and st.st_mtime < cutoff:
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    # sky.client.common.FILE_UPLOAD_LOGS_DIR; not imported since the server
    # should not depend on the client.
    file_uploads_dir = os.path.join(sky_logs_dir, 'file_uploads')
    if os.path.isdir(file_uploads_dir):
        for entry in os.scandir(file_uploads_dir):
            try:
                st = os.stat(entry.path, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                    os.remove(entry.path)
                    removed += 1
            except OSError:
                pass
    _record_sky_logs_metrics(sky_logs_dir, top_level_entries, removed,
                             time.time() - start_time)
    return removed


async def cleanup_sky_logs():
    """Hourly GC of expired per-operation ~/sky_logs artifacts."""
    await asyncio_utils.sleep_startup_jitter('sky_logs cleanup daemon')
    while True:
        try:
            # reload_config() does a blocking file read and, with the
            # Postgres backend, a synchronous SELECT on the config DB.
            # Run it off the event loop so it can't stall the other
            # background daemons sharing this loop.
            await asyncio.to_thread(skypilot_config.reload_config)
            retention_hours = skypilot_config.get_nested(
                ('api_server', 'logs_retention_hours'),
                server_constants.DEFAULT_LOGS_RETENTION_HOURS)
            if retention_hours >= 0:
                cutoff = time.time() - retention_hours * 3600
                removed = await asyncio.to_thread(_prune_sky_logs, cutoff)
                if removed:
                    logger.info(f'Cleaned up {removed} ~/sky_logs artifact(s) '
                                f'older than {retention_hours} hours')
        except Exception as e:  # pylint: disable=broad-except
            logger.error('Error in cleanup_sky_logs: '
                         f'{common_utils.format_exception(e)}')
        await asyncio.sleep(3600)


def _request_loop_lag_observer(
        loop: asyncio.AbstractEventLoop) -> Callable[[float], None]:
    """Records one request-serving loop's lag; see loop_stall.start_lag_monitor.

    Keeps the tumbling-window state for the per-pid peak gauge, which is
    why this is a closure rather than a plain function.
    """
    pid = str(os.getpid())
    lag_threshold = perf_utils.get_loop_lag_threshold()
    # Tumbling 30s window peak per process — paired with the pid-less lag
    # histogram so we keep per-worker visibility without histogram cardinality.
    # Uses loop.time() (monotonic) so NTP adjustments cannot warp the window.
    lag_max_window_seconds = 30.0
    lag_max_window_end = loop.time() + lag_max_window_seconds
    lag_max_in_window = 0.0

    def observe(lag: float) -> None:
        nonlocal lag_max_window_end, lag_max_in_window
        if not metrics_utils.METRICS_ENABLED:
            return
        if lag_threshold is not None and lag > lag_threshold:
            logger.warning(f'Event loop lag {lag} seconds exceeds threshold '
                           f'{lag_threshold} seconds.')
        metrics_utils.SKY_APISERVER_EVENT_LOOP_LAG_SECONDS.observe(lag)
        now = loop.time()
        if now >= lag_max_window_end:
            lag_max_window_end = now + lag_max_window_seconds
            lag_max_in_window = lag
        else:
            lag_max_in_window = max(lag_max_in_window, lag)
        metrics_utils.SKY_APISERVER_EVENT_LOOP_LAG_MAX_SECONDS.labels(
            pid=pid).set(lag_max_in_window)

    return observe


async def schedule_on_boot_check_async():
    try:
        await executor.schedule_request_async(
            request_id=server_constants.ON_BOOT_CHECK_REQUEST_ID,
            request_name=request_names.RequestName.CHECK,
            request_body=payloads.CheckBody(),
            func=sky_check.check,
            schedule_type=requests_lib.ScheduleType.SHORT,
            is_skypilot_system=True,
        )
    except exceptions.RequestAlreadyExistsError:
        # Lifespan will be executed in each uvicorn worker process, we
        # can safely ignore the error if the task is already scheduled.
        logger.debug(f'Request {server_constants.ON_BOOT_CHECK_REQUEST_ID} '
                     'already exists.')


@contextlib.asynccontextmanager
async def lifespan(app: fastapi.FastAPI):  # pylint: disable=redefined-outer-name
    """FastAPI lifespan context manager."""
    # Unused: the middleware-order check that used to live here runs at
    # import instead, right after the metrics middleware registration.
    del app
    threads.count_thread_starts()
    threads.keep_anyio_worker_threads()
    await asyncio.to_thread(executor.warm_thread_executors)
    # Startup: Run background tasks. Delete any persisted daemon rows whose
    # ids are no longer in INTERNAL_REQUEST_DAEMONS first (daemon renamed /
    # removed in code), then submit each current daemon.
    await requests_lib.delete_orphan_internal_daemons_async(
        daemons.INTERNAL_REQUEST_DAEMONS)
    for event in daemons.INTERNAL_REQUEST_DAEMONS:
        if event.should_skip():
            continue
        await executor.schedule_internal_daemon_async(event)
    await schedule_on_boot_check_async()
    asyncio.create_task(cleanup_upload_ids())
    # Start periodic version check task (runs daily)
    asyncio.create_task(version_check.check_versions_periodically())
    permission.permission_service.start_policy_watcher()
    # Attribute event loop stalls to the code that caused them. Not gated on
    # METRICS_ENABLED: its primary output is a log line, which is the only
    # thing available when debugging a deployment after the fact.
    stall_watchdog = loop_stall.start_watchdog()
    if metrics_utils.METRICS_ENABLED or stall_watchdog is not None:
        # One timer per worker loop, shared by the lag metrics and the stall
        # watchdog's heartbeat.
        loop = asyncio.get_event_loop()
        loop_stall.start_lag_monitor(loop,
                                     _request_loop_lag_observer(loop),
                                     stall_watchdog=stall_watchdog)
    try:
        yield
    finally:
        # Runs after uvicorn has drained its connections, so a stall during
        # the drain itself is still attributed.
        if stall_watchdog is not None:
            stall_watchdog.stop()


class SecurityHeadersMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to add security headers to all HTTP responses.

    Adds Content-Security-Policy and other security headers to mitigate
    XSS, clickjacking, and content-type sniffing attacks.

    Reference: OWASP A02:2025 - Security Misconfiguration (CWE-1021).
    """

    # Content-Security-Policy directives:
    # - default-src 'self': Only allow resources from the same origin
    # - script-src: For HTML responses a per-request nonce is used
    #   ('nonce-<value>') so inline scripts are allowed only when they
    #   carry the matching nonce attribute.  Non-HTML responses get a
    #   strict 'self'-only policy (no inline allowance needed).
    # - style-src: Uses 'unsafe-inline' because CSS-in-JS libraries
    #   (Emotion, react-remove-scroll-bar) dynamically create <style>
    #   elements that cannot easily carry nonces.  CSS cannot execute
    #   scripts, so the risk is negligible.
    # - font-src 'self': Only allow same-origin fonts
    # - connect-src 'self' https://usage-v3.skypilot.co
    #   http://localhost:* http://127.0.0.1:*:
    #   Allow same-origin fetch/XHR/WebSocket, analytics traffic via the
    #   usage-v3 reverse proxy, and localhost connections needed by the
    #   /token page's legacy auth callback flow (the page's JavaScript
    #   POSTs the auth token to a local HTTP server started by the CLI
    #   on localhost)
    # - worker-src 'self' blob:: Allow same-origin workers and blob
    #   workers (needed for analytics).
    # - frame-src 'self': Allow same-origin iframes (for Grafana panels)
    # - img-src 'self' data:: Allow same-origin images and data URIs
    # - object-src 'none': Block all plugin content (Flash, Java, etc.)
    # - base-uri 'self': Restrict <base> element to same origin
    # - form-action 'self': Restrict form submissions to same origin
    # - frame-ancestors 'self': Prevent clickjacking via framing
    _CSP_TEMPLATE = ('default-src \'self\'; '
                     'script-src {script_src} '
                     'https://usage-v3.skypilot.co; '
                     'style-src \'self\' \'unsafe-inline\'; '
                     'font-src \'self\'; '
                     'connect-src \'self\' https://usage-v3.skypilot.co '
                     'http://localhost:* http://127.0.0.1:*; '
                     'worker-src \'self\' blob:; '
                     'frame-src \'self\'; '
                     'img-src \'self\' data:; '
                     'object-src \'none\'; '
                     'base-uri \'self\'; '
                     'form-action \'self\'; '
                     'frame-ancestors \'self\'')

    def on_response(self, request: fastapi.Request, status_code: int,
                    headers: starlette.datastructures.MutableHeaders) -> None:
        # Endpoints that serve HTML set request.state.csp_nonce so the
        # CSP header can reference the nonce that was injected into the
        # HTML body.  Non-HTML responses get a strict policy with no
        # inline allowance.
        nonce = getattr(request.state, 'csp_nonce', None)
        if nonce:
            script_src = f'\'self\' \'nonce-{nonce}\''
        else:
            script_src = '\'self\''
        csp = self._CSP_TEMPLATE.format(script_src=script_src)
        headers['Content-Security-Policy'] = csp
        # X-Frame-Options for legacy browsers that don't support CSP
        # frame-ancestors directive.
        headers['X-Frame-Options'] = 'SAMEORIGIN'
        headers['X-Content-Type-Options'] = 'nosniff'
        headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        headers['Permissions-Policy'] = (
            'camera=(), microphone=(), geolocation=()')


# Add a new middleware class to handle /internal/dashboard prefix
class InternalDashboardPrefixMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to handle /internal/dashboard prefix in requests."""

    async def on_request(self, request: fastapi.Request):
        path = request.url.path
        if path.startswith('/internal/dashboard/'):
            # Remove /internal/dashboard prefix and update request scope
            request.scope['path'] = path.replace('/internal/dashboard/', '/', 1)
        return None


class CacheControlStaticMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to add cache control headers to static files."""

    async def __call__(self, scope: starlette.types.Scope,
                       receive: starlette.types.Receive,
                       send: starlette.types.Send) -> None:
        # Matched on the path as received, before inner layers rewrite it.
        if (scope['type'] == 'http' and
                scope['path'].startswith('/dashboard/_next')):
            await super().__call__(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    def on_response(self, request: fastapi.Request, status_code: int,
                    headers: starlette.datastructures.MutableHeaders) -> None:
        # Respect an explicit Cache-Control set by downstream middleware
        # or handlers (e.g. an auth middleware that set 'no-store' on a
        # 401). Otherwise, fall back to the static-asset defaults.
        if 'Cache-Control' in headers:
            return
        if status_code >= 400:
            # Error responses (e.g. 401 from an auth middleware) must
            # not be cached: a CDN that caches them for the same path
            # will serve the error to all subsequent users until the
            # cache entry expires, breaking the dashboard for
            # everyone.
            headers['Cache-Control'] = 'no-store'
        else:
            headers['Cache-Control'] = 'max-age=3600'


class PathCleanMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to check the path of requests."""

    async def on_request(self, request: fastapi.Request):
        if request.url.path.startswith('/dashboard/'):
            # If the requested path is not relative to the expected directory,
            # then the user is attempting path traversal, so deny the request.
            parent = pathlib.Path('/dashboard')
            request_path = pathlib.Path(posixpath.normpath(request.url.path))
            if not _is_relative_to(request_path, parent):
                middleware_utils.mark_rejection(
                    request, middleware_utils.REJECT_REASON_FORBIDDEN)
                return fastapi.responses.JSONResponse(
                    status_code=403, content={'detail': 'Forbidden'})
        return None


@middleware_utils.websocket_aware
class GracefulShutdownMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to control requests when server is shutting down."""

    async def on_request(self, request: fastapi.Request):
        if state.get_block_requests():
            # Allow /api/ paths to continue, which are critical to operate
            # on-going requests but will not submit new requests.
            if not request.url.path.startswith('/api/'):
                # Client will retry on 503 error.
                middleware_utils.mark_rejection(
                    request, middleware_utils.REJECT_REASON_SHUTTING_DOWN)
                return fastapi.responses.JSONResponse(
                    status_code=503,
                    content={
                        'detail': 'Server is shutting down, '
                                  'please try again later.'
                    })

        return None


@middleware_utils.websocket_aware
class APIVersionMiddleware(middleware_utils.ASGIMiddleware):
    """Middleware to add API version to the request.

    Also records the dispatched endpoint context-locally for workspace-access
    classification (see `sky.server.requests.workspace_access`). The access
    level a request needs on the caller's active workspace is derived from the
    endpoint rather than from the request name, so plugin endpoints are covered
    by the same declaration as OSS ones.

    This layer sits inside `PathCleanMiddleware` / `InternalDashboardPrefix
    Middleware`, so `request.url.path` here is the router-matched path after
    their rewrites -- the same path `RBACMiddleware` evaluates. It must stay
    inside those two for the recorded path to be correct.
    """

    async def on_request(self, request: fastapi.Request):
        workspace_access.set_request_endpoint(request.url.path, request.method)
        loopback.set_request_from_loopback(
            loopback.is_trusted_local_request(request))
        version_info = versions.check_compatibility_at_server(request.headers)
        # Bypass version handling for backward compatibility with clients prior
        # to v0.11.0, the client will check the version in the body of
        # /api/health response and hint an upgrade.
        # TODO(aylei): remove this after v0.13.0 is released.
        if version_info is None:
            return None
        request.state.client_version_checked = True
        if version_info.error is None:
            versions.set_remote_api_version(version_info.api_version)
            versions.set_remote_version(version_info.version)
            return None
        middleware_utils.mark_rejection(
            request, middleware_utils.REJECT_REASON_API_VERSION)
        return fastapi.responses.JSONResponse(
            status_code=400,
            content={
                'error': common.ApiServerStatus.VERSION_MISMATCH.value,
                'message': version_info.error,
            })

    def on_response(self, request: fastapi.Request, status_code: int,
                    headers: starlette.datastructures.MutableHeaders) -> None:
        if not getattr(request.state, 'client_version_checked', False):
            return
        headers[server_constants.API_VERSION_HEADER] = str(
            server_constants.API_VERSION)
        headers[server_constants.VERSION_HEADER] = (
            versions.get_local_readable_version())


# api_reference serves the documentation pages instead of FastAPI's own.
app = fastapi.FastAPI(debug=True,
                      lifespan=lifespan,
                      docs_url=None,
                      redoc_url=None)
# Middleware wraps in the order defined here. E.g., given
#   app.add_middleware(Middleware1)
#   app.add_middleware(Middleware2)
#   app.add_middleware(Middleware3)
# The effect will be like:
#   Middleware3(Middleware2(Middleware1(request)))
# If MiddlewareN prints n in both on_request and on_response, you'll get
#   3; 2; 1; <request>; 1; 2; 3
# The metrics middleware is added last, i.e. outermost; see below.
# APIVersionMiddleware also records the dispatched endpoint for workspace-access
# classification. Added near-first => inner to PathCleanMiddleware /
# InternalDashboardPrefixMiddleware, so the path it records is the router-
# matched one after their rewrites (see the class docstring).
app.add_middleware(APIVersionMiddleware)
# The order of all the authentication-related middleware is important.
# RBACMiddleware must precede all the auth middleware, so it can access
# request.state.auth_user.
app.add_middleware(RBACMiddleware)
# TrustedProxyAuthMiddleware wraps RBACMiddleware: added after it, it runs on
# the request path after every auth middleware has had its chance to set
# auth_user (they are all added later), and can reject anonymous requests
# that bypassed the front proxy before RBAC sees them.
app.add_middleware(TrustedProxyAuthMiddleware)
# ImpersonationMiddleware sits between RBACMiddleware and all the auth
# middleware: it needs the authenticated caller, and RBAC must check the
# impersonated user.
app.add_middleware(ImpersonationMiddleware)
app.add_middleware(InternalDashboardPrefixMiddleware)
app.add_middleware(GracefulShutdownMiddleware)
app.add_middleware(PathCleanMiddleware)
app.add_middleware(CacheControlStaticMiddleware)
app.add_middleware(
    cors.CORSMiddleware,
    # TODO(zhwu): in production deployment, we should restrict the allowed
    # origins to the domains that are allowed to access the API server.
    allow_origins=['*'],  # Specify the correct domains for production
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
    expose_headers=['X-Skypilot-Request-ID'])
# Authentication based on oauth2-proxy.
app.add_middleware(oauth2_proxy.OAuth2ProxyMiddleware)
# AuthProxyMiddleware should precede BasicAuthMiddleware and
# BearerTokenMiddleware, since it should be skipped if either of those set the
# auth user.
app.add_middleware(AuthProxyMiddleware)
enable_basic_auth = os.environ.get(constants.ENV_VAR_ENABLE_BASIC_AUTH, 'false')
disable_basic_auth_middleware = os.environ.get(
    constants.SKYPILOT_DISABLE_BASIC_AUTH_MIDDLEWARE, 'false')
if (str(enable_basic_auth).lower() == 'true' and
        str(disable_basic_auth_middleware).lower() != 'true'):
    app.add_middleware(BasicAuthMiddleware)
# Bearer token middleware should always be present to handle service account
# authentication
app.add_middleware(BearerTokenMiddleware)
# InitializeRequestAuthUserMiddleware must be the last added middleware so that
# request.state.auth_user is always set, but can be overridden by the auth
# middleware above.
app.add_middleware(InitializeRequestAuthUserMiddleware)
app.add_middleware(RequestIDMiddleware)
# SecurityHeadersMiddleware is the outermost middleware that touches a
# response, so its security headers (CSP, X-Content-Type-Options, etc.) are
# added to all of them. The metrics middleware below is registered outside it
# but only observes; it neither adds nor removes headers.
app.add_middleware(SecurityHeadersMiddleware)

# Load plugins after all the middlewares are added, to keep the core
# middleware stack intact if a plugin adds new middlewares.
# Note: server.py will be imported twice in server process, once as
# the top-level entrypoint module and once imported by uvicorn, we only
# load the plugin when imported by uvicorn for server process.
# TODO(aylei): move uvicorn app out of the top-level module to avoid
# duplicate app initialization.
if __name__ == 'sky.server.server':
    plugins.load_plugins(
        plugins.ExtensionContext(context=plugins.PluginContext.UVICORN,
                                 app=app))

# Appended, not added: innermost, inside every plugin middleware above, so it
# sees the identity plugin authentication sets.
app.user_middleware.append(
    starlette.middleware.Middleware(AnonymousRequestMiddleware))

# The metrics middleware must be the OUTERMOST middleware, so it is added
# after every core and plugin middleware: it counts the response the client
# actually receives, including the 401/403/503s the authentication, RBAC,
# shutdown and plugin middlewares answer themselves without calling the next
# layer. Placed inside the stack (where it used to be, as the first
# middleware added), none of those were counted and an authentication outage
# showed up on dashboards as a drop in successful requests rather than as
# errors. Use environment variable to make the metrics middleware optional.
if metrics_utils.METRICS_ENABLED:
    app.add_middleware(metrics.PrometheusMiddleware)

# The middleware stack is final here: plugins loaded above, the metrics layer
# registered, and only `include_router` follows. Report a stack that would
# make the metrics layer blind to middleware-produced responses -- which is
# silent otherwise, and looks exactly like a quiet system. Called
# unconditionally: the check reads the stack, so it says nothing when the
# layer is not installed at all.
metrics.warn_unless_outermost(app)

app.include_router(jobs_rest.router, prefix='/jobs', tags=['jobs'])
app.include_router(serve_rest.router, prefix='/serve', tags=['serve'])
app.include_router(users_rest.router, prefix='/users', tags=['users'])
app.include_router(workspaces_rest.router,
                   prefix='/workspaces',
                   tags=['workspaces'])
app.include_router(volumes_rest.router, prefix='/volumes', tags=['volumes'])
app.include_router(ssh_node_pools_rest.router,
                   prefix='/ssh_node_pools',
                   tags=['ssh_node_pools'])
app.include_router(recipes_rest.router, prefix='/recipes', tags=['recipes'])
app.include_router(api_reference_rest.router)
# increase the resource limit for the server
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))


@app.exception_handler(exceptions.InvalidUserIdError)
def handle_invalid_user_id_error(request: fastapi.Request,
                                 e: exceptions.InvalidUserIdError):
    del request  # request is not used
    # The request never reached the queue, so this is a client-side mistake.
    return fastapi.responses.JSONResponse(status_code=400,
                                          content={'detail': str(e)})


@app.exception_handler(exceptions.ConcurrentWorkerExhaustedError)
def handle_concurrent_worker_exhausted_error(
        request: fastapi.Request, e: exceptions.ConcurrentWorkerExhaustedError):
    # Let the metrics middleware count this 503 by cause.
    middleware_utils.mark_rejection(
        request, middleware_utils.REJECT_REASON_REQUEST_WORKER_EXHAUSTED)
    # Print detailed error message to server log
    logger.error('Concurrent worker exhausted: '
                 f'{common_utils.format_exception(e)}')
    with ux_utils.enable_traceback():
        logger.error(f'  Traceback: {traceback.format_exc()}')
    # Return human readable error message to client
    return fastapi.responses.JSONResponse(
        status_code=503,
        content={
            'detail':
                ('The server has exhausted its concurrent worker limit. '
                 'Please try again or scale the server if the load persists.')
        })


@app.get('/token')
async def token(request: fastapi.Request,
                local_port: Optional[int] = None) -> fastapi.responses.Response:
    del local_port  # local_port is used by the served js, but ignored by server
    # Use base64 encoding to avoid having to escape anything in the HTML.
    base64_str = _generate_auth_token(request)
    user = _get_auth_user_header(request)

    html_dir = pathlib.Path(__file__).parent / 'html'
    token_page_path = html_dir / 'token_page.html'
    try:
        with open(token_page_path, 'r', encoding='utf-8') as f:
            html_content = f.read()
    except FileNotFoundError as e:
        raise fastapi.HTTPException(
            status_code=500, detail='Token page template not found.') from e

    user_info_string = html.escape(
        f'Logged in as {user.name}') if user is not None else ''
    html_content = html_content.replace(
        'SKYPILOT_API_SERVER_USER_TOKEN_PLACEHOLDER',
        base64_str).replace('USER_PLACEHOLDER', user_info_string)

    nonce = csp_utils.generate_nonce()
    request.state.csp_nonce = nonce
    html_content = csp_utils.inject_nonce_into_html(html_content, nonce)

    return fastapi.responses.HTMLResponse(
        content=html_content,
        headers={
            'Cache-Control': 'no-cache, no-transform',
            # X-Accel-Buffering: no is useful for preventing buffering issues
            # with some reverse proxies.
            'X-Accel-Buffering': 'no'
        })


@app.get('/api/v1/auth/token')
async def poll_auth_token(
        code_verifier: Optional[str] = None) -> fastapi.responses.Response:
    """Poll for auth token using code_verifier.

    Computes code_challenge from code_verifier to look up the session.

    Query params:
        code_verifier: The original code verifier (required)

    Returns:
        - 200 with token if session is authorized
        - 404 if session not found (user hasn't clicked Authorize yet)
    """
    if not code_verifier:
        raise fastapi.HTTPException(status_code=400,
                                    detail='code_verifier is required')

    auth_token = await asyncio.to_thread(
        auth_sessions.auth_session_store.poll_session, code_verifier)

    if auth_token is None:
        raise fastapi.HTTPException(status_code=404, detail='Session not found')

    return fastapi.responses.JSONResponse(content={'token': auth_token},
                                          headers={'Cache-Control': 'no-store'})


@app.post('/api/v1/auth/authorize')
async def authorize_auth_session(
        request: fastapi.Request) -> fastapi.responses.JSONResponse:
    """Authorize an auth session (called when user clicks Authorize button).

    This endpoint requires authentication (via auth proxy cookies).
    It generates the token and creates a session for the CLI to retrieve.

    Request body:
        code_challenge: The code challenge from the CLI

    Returns:
        - 200 if successfully authorized
    """
    try:
        body = await request.json()
    except json.JSONDecodeError as e:
        raise fastapi.HTTPException(status_code=400,
                                    detail='Invalid JSON body') from e

    code_challenge = body.get('code_challenge')
    if not code_challenge:
        raise fastapi.HTTPException(status_code=400,
                                    detail='code_challenge is required')
    # Validate format: base64url-encoded SHA256, 43 chars of A-Za-z0-9_-
    if not re.match(r'^[A-Za-z0-9_-]{43}$', code_challenge):
        raise fastapi.HTTPException(status_code=400,
                                    detail='Invalid code_challenge format')

    auth_token = _generate_auth_token(request)

    # Create the session with the token
    await asyncio.to_thread(auth_sessions.auth_session_store.create_session,
                            code_challenge, auth_token)

    return fastapi.responses.JSONResponse(content={'status': 'authorized'},
                                          headers={'Cache-Control': 'no-store'})


@app.get('/auth/authorize')
async def authorize_page(
        request: fastapi.Request) -> fastapi.responses.Response:
    """Serve the authorization page where users click to authorize the CLI.

    This page requires authentication (via auth proxy). The code_challenge
    query param is read by JavaScript and sent to the POST endpoint.
    """
    user = request.state.auth_user
    if user is None:
        user = _get_auth_user_header(request)
    user_info = html.escape(
        f'Logged in as {user.name}') if user is not None else ''

    html_dir = pathlib.Path(__file__).parent / 'html'
    authorize_page_path = html_dir / 'authorize_page.html'
    with open(authorize_page_path, 'r', encoding='utf-8') as f:
        html_content = f.read()

    html_content = html_content.replace('USER_PLACEHOLDER', user_info)

    nonce = csp_utils.generate_nonce()
    request.state.csp_nonce = nonce
    html_content = csp_utils.inject_nonce_into_html(html_content, nonce)

    return fastapi.responses.HTMLResponse(
        content=html_content,
        headers={'Cache-Control': 'no-cache, no-transform'})


@app.post('/check')
async def check(request: fastapi.Request,
                check_body: payloads.CheckBody) -> None:
    """Checks enabled clouds."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CHECK,
        request_body=check_body,
        func=sky_check.check_for_request,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.get('/enabled_clouds')
async def enabled_clouds(request: fastapi.Request,
                         workspace: Optional[str] = None,
                         expand: bool = False) -> None:
    """Gets enabled clouds on the server."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.ENABLED_CLOUDS,
        request_body=payloads.EnabledCloudsBody(workspace=workspace,
                                                expand=expand),
        func=core.enabled_clouds_for_request,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.get('/enabled_clouds/batch')
async def enabled_clouds_batch(request: fastapi.Request,
                               workspaces: Optional[str] = None,
                               expand: bool = False) -> None:
    """Gets enabled clouds for multiple workspaces in a single request.

    Omitting `workspaces` means every workspace visible to the caller, so the
    URL does not grow with the number of workspaces.
    """
    workspace_list = None if workspaces is None else [
        w.strip() for w in workspaces.split(',') if w.strip()
    ]
    # API-layer authorization: filter out workspaces the caller cannot access
    # before the request reaches the core function (defense-in-depth).
    auth_user = request.state.auth_user
    if auth_user is not None and workspace_list:
        # Visibility, not usability: reporting a workspace's enabled clouds is a
        # read, so a read-only-visible workspace must survive this filter.
        workspace_list = list(await context_utils.to_thread_with_executor(
            None,
            permission.permission_service.get_accessible_workspace_names,
            auth_user.id,
            set(workspace_list),
            action=workspace_constants.WORKSPACE_ACTION_READ))
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.ENABLED_CLOUDS_BATCH,
        request_body=payloads.EnabledCloudsBatchBody(workspaces=workspace_list,
                                                     expand=expand),
        func=core.enabled_clouds_batch,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


def _kubernetes_scope(
        auth_user: models.User,
        resolve_current: bool) -> Tuple[visibility.InfraScope, Optional[str]]:
    scope = visibility.scope_for(auth_user, need_slurm=False)
    current = None
    if resolve_current and not scope.unscoped:
        current = visibility.current_kubernetes_context()
    return scope, current


async def _resolve_context_display_name(
        visible_contexts: Optional[AbstractSet[str]], name: str) -> str:
    """Resolves a context display name among the contexts the caller reads.

    The matching is `kubernetes_utils.resolve_context_name`, the same as
    when resources are validated; this only passes the caller's contexts as
    the candidates and maps the error. The caller then checks the returned
    name against the visible contexts, which is where a name that is not
    one of them becomes a 404.

    A context name takes precedence over a display name even if the caller
    cannot read that context: the name is returned as is and the visibility
    check answers 404, exactly as for a name that does not exist. Resolving
    it to the caller's context with that display name instead would answer
    with another context than the one a launch with the same name selects.
    The cost is that a caller who sees a display name on one of their
    contexts and gets a 404 for it can tell that another context has that
    name. This cannot be avoided while a context name wins, and it is
    limited to names an admin chose as display names; `sky check` warns
    whoever may see both contexts.

    Raises:
        fastapi.HTTPException: 400 if the name is the display name of
            several of the caller's contexts. Only those are named.
    """
    if visible_contexts is None or name in visible_contexts:
        return name
    try:
        # Parses the kubeconfig: run it off the event loop.
        resolved = await asyncio.to_thread(
            lambda: kubernetes_utils.resolve_context_name(
                name, kubernetes_utils.get_all_kube_context_names(),
                visible_contexts))
    except kubernetes_utils.AmbiguousContextDisplayNameError as e:
        raise fastapi.HTTPException(status_code=400, detail=str(e)) from e
    return name if resolved is None else resolved


async def _require_visible_kubernetes_context(
        request: fastapi.Request, k8s_context: Optional[str],
        resolve_current: bool) -> Optional[str]:
    """404s unless the caller may read ``k8s_context``; returns the one to use.

    Checked here, against the server's config, because the executor runs a
    request under config the client can override. With ``resolve_current``,
    a missing context means the server's current-context, which is resolved
    and checked rather than left for the worker to fall back to.
    """
    auth_user = request.state.auth_user
    if auth_user is None or (k8s_context is None and not resolve_current):
        return k8s_context
    scope, current = await context_utils.to_thread_with_executor(
        None, _kubernetes_scope, auth_user, k8s_context is None)
    if scope.unscoped:
        return k8s_context
    if k8s_context is None:
        if current is None:
            raise visibility.not_found('Kubernetes context')
        k8s_context = current
    # The caller may name the context by its display name.
    k8s_context = await _resolve_context_display_name(scope.kubernetes,
                                                      k8s_context)
    visibility.require_kubernetes_context(scope, k8s_context)
    return k8s_context


async def _require_visible_slurm_cluster(request: fastapi.Request,
                                         cluster: Optional[str]) -> None:
    """404s unless the caller may read the named Slurm ``cluster``."""
    auth_user = request.state.auth_user
    if auth_user is None or cluster is None:
        return
    scope = await context_utils.to_thread_with_executor(None,
                                                        visibility.scope_for,
                                                        auth_user,
                                                        need_kubernetes=False)
    visibility.require_slurm_cluster(scope, cluster)


async def _scope_accelerator_listing(
    request: fastapi.Request, body: Union[payloads.ListAcceleratorsBody,
                                          payloads.ListAcceleratorCountsBody]
) -> None:
    """Drops the infra clouds whose ``region_filter`` the caller can't read.

    ``region_filter`` is a context to Kubernetes and SSH, a cluster to Slurm
    and a region to every other cloud, so each infra cloud is checked against
    its own set. 404 only when nothing the caller named is left.
    """
    auth_user = request.state.auth_user
    if auth_user is None or body.region_filter is None:
        return
    # Both endpoints dispatch to the catalog's `list_accelerators`.
    requested = catalog.normalize_clouds(body.clouds, 'list_accelerators')
    if not {'kubernetes', 'ssh', 'slurm'} & set(requested):
        return
    scope = await context_utils.to_thread_with_executor(None,
                                                        visibility.scope_for,
                                                        auth_user)
    if scope.unscoped:
        return
    assert scope.kubernetes is not None and scope.slurm is not None
    if body.region_filter not in scope.slurm:
        # A Kubernetes context may be named by its display name.
        body.region_filter = await _resolve_context_display_name(
            scope.kubernetes, body.region_filter)
    visible = {
        'kubernetes': body.region_filter in scope.kubernetes,
        'ssh': body.region_filter in scope.kubernetes,
        'slurm': body.region_filter in scope.slurm,
    }
    kept = [cloud for cloud in requested if visible.get(cloud, True)]
    if not kept:
        raise visibility.not_found('Kubernetes context or Slurm cluster')
    if kept != requested:
        body.clouds = kept


@app.post('/realtime_kubernetes_gpu_availability')
async def realtime_kubernetes_gpu_availability(
    request: fastapi.Request,
    realtime_gpu_availability_body: payloads.RealtimeGpuAvailabilityRequestBody
) -> None:
    """Gets real-time Kubernetes GPU availability."""
    realtime_gpu_availability_body.context = (
        await _require_visible_kubernetes_context(
            request,
            realtime_gpu_availability_body.context,
            resolve_current=False))
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.
        REALTIME_KUBERNETES_GPU_AVAILABILITY,
        request_body=realtime_gpu_availability_body,
        func=core.realtime_kubernetes_gpu_availability,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/kubernetes_node_info')
async def kubernetes_node_info(
        request: fastapi.Request,
        kubernetes_node_info_body: payloads.KubernetesNodeInfoRequestBody
) -> None:
    """Gets Kubernetes nodes information and hints."""
    k8s_context = await _require_visible_kubernetes_context(
        request, kubernetes_node_info_body.context, resolve_current=True)
    kubernetes_node_info_body.context = k8s_context
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.KUBERNETES_NODE_INFO,
        request_body=kubernetes_node_info_body,
        func=core.kubernetes_node_info,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/slurm_gpu_availability')
async def slurm_gpu_availability(
    request: fastapi.Request,
    slurm_gpu_availability_body: payloads.SlurmGpuAvailabilityRequestBody
) -> None:
    """Gets real-time Slurm GPU availability."""
    await _require_visible_slurm_cluster(
        request, slurm_gpu_availability_body.slurm_cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.REALTIME_SLURM_GPU_AVAILABILITY,
        request_body=slurm_gpu_availability_body,
        func=core.realtime_slurm_gpu_availability,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


# Keep the GET method for backwards compatibility
@app.api_route('/slurm_node_info', methods=['GET', 'POST'])
async def slurm_node_info(
        request: fastapi.Request,
        slurm_node_info_body: payloads.SlurmNodeInfoRequestBody) -> None:
    """Gets detailed information for each node in the Slurm cluster."""
    await _require_visible_slurm_cluster(
        request, slurm_node_info_body.slurm_cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.SLURM_NODE_INFO,
        request_body=slurm_node_info_body,
        func=slurm_utils.slurm_node_info,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/slurm_cluster_names')
async def slurm_cluster_names(request: fastapi.Request) -> None:
    """Lists the Slurm clusters of every workspace the caller can read.

    Answers from ~/.slurm/config without contacting any login node, so it
    returns promptly and covers clusters that are currently unreachable —
    unlike /slurm_node_info and /slurm_gpu_availability, which can only
    report a cluster that answers them.
    """
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.SLURM_CLUSTER_NAMES,
        request_body=payloads.RequestBody(),
        # Without an authenticated user nothing is scoped: keep listing the
        # active workspace's clusters.
        func=(slurm_utils.slurm_cluster_names if request.state.auth_user is None
              else visibility.slurm_cluster_names),
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.get('/status_kubernetes')
async def status_kubernetes(request: fastapi.Request) -> None:
    """[Experimental] Get all SkyPilot resources (including from other '
    'users) in the current Kubernetes context."""
    await _require_visible_kubernetes_context(request,
                                              None,
                                              resolve_current=True)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.STATUS_KUBERNETES,
        request_body=payloads.RequestBody(),
        func=core.status_kubernetes,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/kubernetes_label_gpus')
async def kubernetes_label_gpus(
        request: fastapi.Request,
        kubernetes_label_gpus_body: payloads.KubernetesLabelGpusBody) -> None:
    """Labels GPU nodes in a Kubernetes cluster."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.KUBERNETES_LABEL_GPUS,
        request_body=kubernetes_label_gpus_body,
        func=gpu_labeler.label_gpus_server,
        schedule_type=requests_lib.ScheduleType.LONG,  # Can take 10+ min
        auth_user=request.state.auth_user,
    )


@app.post('/list_accelerators')
async def list_accelerators(
        request: fastapi.Request,
        list_accelerator_counts_body: payloads.ListAcceleratorsBody) -> None:
    """Gets list of accelerators from cloud catalog."""
    await _scope_accelerator_listing(request, list_accelerator_counts_body)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.LIST_ACCELERATORS,
        request_body=list_accelerator_counts_body,
        func=catalog.list_accelerators,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/list_accelerator_counts')
async def list_accelerator_counts(
        request: fastapi.Request,
        list_accelerator_counts_body: payloads.ListAcceleratorCountsBody
) -> None:
    """Gets list of accelerator counts from cloud catalog."""
    await _scope_accelerator_listing(request, list_accelerator_counts_body)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.LIST_ACCELERATOR_COUNTS,
        request_body=list_accelerator_counts_body,
        func=catalog.list_accelerator_counts,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/validate')
async def validate(validate_body: payloads.ValidateBody,
                   request: fastapi.Request) -> None:
    """Validates the user's DAG."""
    # TODO: validate if existing cluster satisfies the requested
    # resources, e.g. sky exec --gpus V100:8 existing-cluster-with-no-gpus

    # TODO: Our current launch process is split into three calls:
    # validate, optimize, and launch. This requires us to apply the admin policy
    # in each step, which may be an expensive operation. We should consolidate
    # these into a single call or have a TTL cache for (task, admin_policy)
    # pairs.
    logger.debug(f'Validating tasks: {validate_body.dag}')

    context.initialize()
    # The body is stamped as for a scheduled request, so validation runs as the
    # same user, in the same workspace.
    try:
        executor.stamp_request_body(validate_body, request.state.auth_user)
    except exceptions.InvalidUserIdError as e:
        # Serialize it as the except block below does, so the client
        # deserializes it to the same error rather than a plain string.
        requests_lib.set_exception_stacktrace(e)
        raise fastapi.HTTPException(
            status_code=400, detail=exceptions.serialize_exception(e)) from e

    def validate_dag():
        # TODO: Admin policy may contain arbitrary code, which may be expensive
        # to run and may block the server thread. However, moving it into the
        # executor adds a ~150ms penalty on the local API server because of
        # added RTTs. For now, we stick to doing the validation inline in the
        # server thread.
        # Apply the client's env and config and resolve the active workspace
        # as for a scheduled request. Load the DAG inside, so that nothing
        # reads the client's env vars before they are sanitized.
        # This thread belongs to the API server process, which other requests
        # share: sync_refresh keeps the process-wide log handler instead of
        # rebuilding it at this client's log level, which would otherwise
        # leak a debug level into every later request served in this process
        # (e.g. the server's own debug lines at the top of `sky jobs logs`).
        with executor.override_request_env_and_config(
                validate_body,
                request.state.request_id,
                request_names.AdminPolicyRequestName.VALIDATE.value,
                sync_refresh=True):
            dag = dag_utils.load_dag_from_yaml_str(validate_body.dag)
            with admin_policy_utils.apply_and_use_config_in_current_request(
                    dag,
                    request_name=request_names.AdminPolicyRequestName.VALIDATE,
                    request_options=validate_body.get_request_options()) as dag:
                dag.resolve_and_validate_volumes()
                # Skip validating workdir and file_mounts, as those need to be
                # validated after the files are uploaded to the SkyPilot API
                # server with `upload_mounts_to_api_server`.
                dag.validate(skip_file_mounts=True, skip_workdir=True)

    try:
        # Apply admin policy and validate DAG is blocking, run it in a separate
        # thread executor to avoid blocking the uvicorn event loop.
        await asyncio.to_thread(validate_dag)
    except Exception as e:  # pylint: disable=broad-except
        # Print the exception to the API server log.
        if env_options.Options.SHOW_DEBUG_INFO.get():
            logger.info('/validate exception:', exc_info=True)
        # Set the exception stacktrace for the serialized exception.
        requests_lib.set_exception_stacktrace(e)
        raise fastapi.HTTPException(
            status_code=400, detail=exceptions.serialize_exception(e)) from e


@app.post('/optimize')
async def optimize(optimize_body: payloads.OptimizeBody,
                   request: fastapi.Request) -> None:
    """Optimizes the user's DAG."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.OPTIMIZE,
        request_body=optimize_body,
        ignore_return_value=True,
        func=core.optimize,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


async def _prepare_client_mount_dir(user_id: str) -> pathlib.Path:
    # `user_id` is a validated single path component (see owner_user_id).
    client_file_mounts_dir = (
        common.API_SERVER_CLIENT_DIR.expanduser().resolve() / user_id /
        'file_mounts')
    await anyio.Path(client_file_mounts_dir).mkdir(parents=True, exist_ok=True)
    return client_file_mounts_dir


def _publish_chunk(zip_file_path: pathlib.Path, final_path: pathlib.Path,
                   chunk_dir: Optional[pathlib.Path],
                   total_chunks: int) -> Set[str]:
    """Publishes a received chunk and reports which chunks are still missing.

    Call this in a worker thread: the rename and the directory listing are
    both synchronous, and the upload directory can live on a shared
    filesystem (NFS/EFS) where a single operation costs milliseconds to
    seconds. On the event loop that blocks every other request served by the
    same worker for as long as the filesystem takes.

    Args:
        zip_file_path: The writer-unique temporary file holding the chunk.
        final_path: The name to publish the chunk under.
        chunk_dir: Directory holding the parts of a multi-chunk upload, or
            None for a single-chunk upload, which has nothing to wait for.
        total_chunks: The total number of chunks of this upload.

    Returns:
        The names of the chunks that have not been published yet, empty if
        the upload is complete.
    """
    os.rename(str(zip_file_path), str(final_path))
    if chunk_dir is None:
        return set()
    # A single directory read gives the state of the whole upload. Skip tmp
    # files (e.g. ``part0.tmp.<hex>``) that may belong to in-flight
    # concurrent writers: only published ``part{N}`` names count toward
    # completion.
    existing = set()
    with os.scandir(chunk_dir) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith('part') and name[len('part'):].isdigit():
                existing.add(name)
    return set(f'part{i}' for i in range(total_chunks)) - existing


# Filesystem allocation unit assumed when sizing an extraction. Every
# mainstream filesystem the server runs on uses 4 KiB.
_EXTRACT_BLOCK_BYTES = 4096


def _gb(num_bytes: int) -> str:
    return f'{num_bytes / 1000 ** 3:.1f} GB'


def _byte_limit_env(name: str) -> Optional[int]:
    """The byte limit *name* declares, or None when it declares none."""
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        logger.warning(f'Ignoring unparseable {name}={raw!r}')
        return None
    return value if value > 0 else None


def _max_upload_total_bytes() -> Optional[int]:
    """The configured cap on one upload, or None when uncapped."""
    return _byte_limit_env(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR)


def _max_stored_file_mounts_bytes() -> Optional[int]:
    """The configured cap on the stored file mounts, or None when uncapped."""
    return _byte_limit_env(
        server_constants.MAX_STORED_FILE_MOUNTS_BYTES_ENV_VAR)


def _upload_too_large(num_bytes: int, limit: int) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=413,
        detail=(f'Upload of {_gb(num_bytes)} exceeds the {_gb(limit)} limit '
                'on a single upload. Upload fewer or smaller files.'))


def _file_mounts_storage_full(stored: int, limit: int) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=507,
        detail=(f'The storage holding file mounts is at {_gb(stored)}, over '
                f'the {_gb(limit)} this server keeps. Read large inputs from '
                'a bucket or a volume instead of uploading them, or retry '
                'once the workloads using the current ones have finished.'))


def _stored_bytes(directory: Optional[pathlib.Path]) -> int:
    """Bytes the chunks already received for one upload occupy."""
    if directory is None:
        return 0
    total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        return 0
    return total


def _on_disk_bytes(members: List[zipfile.ZipInfo]) -> int:
    """Disk the extracted *members* occupy, in whole filesystem blocks.

    An archive of many tiny files costs far more on disk than the sum of
    its apparent sizes, and the same rounding is what the accounting side
    measures.
    """
    return sum(
        max(-(-member.file_size // _EXTRACT_BLOCK_BYTES), 1) *
        _EXTRACT_BLOCK_BYTES for member in members)


@contextlib.contextmanager
def _admit_extraction(members: List[zipfile.ZipInfo], target_dir: pathlib.Path):
    """Refuses an extraction that would not fit, and holds its space.

    Before refusing, it asks the local disk GC to make room, e.g. by
    deleting debug logs of finished requests, if the destination counts
    against this container's ephemeral storage. An extraction larger than
    the whole allowance is refused without deleting anything, since no
    amount of room would admit it.

    The space stays reserved for as long as the extraction is writing, so
    a concurrent one measures against what is left rather than against
    the same free space.
    """
    needed = _on_disk_bytes(members)
    room = local_disk.room_for_path(str(target_dir))
    if room is not None and room.allowance_bytes is not None:
        if needed > room.allowance_bytes:
            raise fastapi.HTTPException(
                status_code=507,
                detail=(f'Extracting this upload needs {_gb(needed)} of '
                        f'disk under {target_dir}, more than the '
                        f'{_gb(room.allowance_bytes)} this server allows '
                        'for local data. Upload fewer or smaller files.'))
        # The headroom is negative when use is already over the allowance,
        # so the shortfall also covers that overage.
        if (needed > room.available_bytes and
                local_disk_gc.reclaim(needed - room.headroom_bytes) > 0):
            room = local_disk.room_for_path(str(target_dir))
    if room is not None and needed > room.available_bytes:
        raise fastapi.HTTPException(
            status_code=507,
            detail=(f'Extracting this upload needs {_gb(needed)} of disk '
                    f'under {target_dir}, but only '
                    f'{_gb(room.available_bytes)} is available there. Upload '
                    'fewer or smaller files.'))
    with local_disk.reserve(needed):
        yield


async def _admit_stored_file_mounts(blobs_dir: pathlib.Path) -> None:
    """Refuses a chunk once the blob store's filesystem is full.

    The limit bounds that filesystem, not one user's uploads: anything
    else mounted there competes for the same space and counts too.

    The limit is soft: an upload admitted while there was still room runs
    to the end, and uploads in flight are admitted against the same
    reading. What bounds how far past the limit that carries the store is
    MAX_UPLOAD_TOTAL_BYTES, and on a backend that extracts, what an
    admitted archive expands to.
    """
    limit = _max_stored_file_mounts_bytes()
    if limit is None:
        return
    stored = await asyncio.to_thread(local_disk.used_for_path, str(blobs_dir))
    if stored is not None and stored >= limit:
        raise _file_mounts_storage_full(stored, limit)


async def _receive_and_assemble_chunks(
    base_dir: pathlib.Path,
    zip_name: str,
    request: fastapi.Request,
    chunk_index: int,
    total_chunks: int,
    extract: bool = True,
    assemble: bool = True,
) -> Optional[payloads.UploadZipFileResponse]:
    """Receive chunks, optionally assemble into a zip file, and extract.

    Returns:
        None if the upload is completed,
        A response to tell the client to upload more chunks otherwise.
    """
    if extract and not assemble:
        raise ValueError('extract=True requires assemble=True')
    # Field _body would be set if the request body has been received, fail fast
    # to surface potential memory issues, i.e. catch the issue in our smoke
    # test.
    # pylint: disable=protected-access
    if hasattr(request, '_body'):
        raise fastapi.HTTPException(
            status_code=500,
            detail='Upload request body should not be received before streaming'
        )
    # TODO: We need to double check security of uploading zip file.
    # Check chunk_index to be a valid integer
    if chunk_index < 0 or chunk_index >= total_chunks:
        raise ValueError(
            f'Invalid chunk_index: {chunk_index}. Please use a valid integer.')
    # Check total_chunks to be a valid integer
    if total_chunks < 1:
        raise ValueError(
            f'Invalid total_chunks: {total_chunks}. Please use a valid integer.'
        )
    max_total = _max_upload_total_bytes()
    if max_total is not None:
        declared_bytes = total_chunks * server_constants.UPLOAD_CHUNK_BYTES
        if declared_bytes > max_total:
            raise _upload_too_large(declared_bytes, max_total)
    # Write chunk to a unique private path first, so concurrent uploads for
    # a same blob does not interleave with each other.
    if total_chunks == 1:
        await anyio.Path(base_dir).mkdir(parents=True, exist_ok=True)
        # No parts directory: a single-chunk upload has nothing to wait for.
        chunk_dir = None
        final_path = base_dir / f'{zip_name}.zip'
        zip_file_path = base_dir / f'{zip_name}.tmp.{uuid.uuid4().hex}.zip'
    else:
        chunk_dir = base_dir / zip_name
        await anyio.Path(chunk_dir).mkdir(parents=True, exist_ok=True)
        final_path = chunk_dir / f'part{chunk_index}'
        zip_file_path = chunk_dir / f'part{chunk_index}.tmp.{uuid.uuid4().hex}'

    # The declared chunk count bounds nothing on its own: a client is free
    # to stream a chunk of any size. Bound what this upload has actually
    # put on disk, across its chunks.
    stored = 0
    if max_total is not None:
        stored = await asyncio.to_thread(
            _stored_bytes, chunk_dir if total_chunks > 1 else None)
    try:
        written = 0
        async with aiofiles.open(zip_file_path, 'wb') as f:
            async for chunk in request.stream():
                written += len(chunk)
                if max_total is not None and stored + written > max_total:
                    raise _upload_too_large(stored + written, max_total)
                await f.write(chunk)
    except starlette.requests.ClientDisconnect as e:
        # Client disconnected, remove the zip file.
        await asyncio.to_thread(zip_file_path.unlink, missing_ok=True)
        raise fastapi.HTTPException(
            status_code=400,
            detail='Client disconnected, please try again.') from e
    except fastapi.HTTPException:
        await asyncio.to_thread(zip_file_path.unlink, missing_ok=True)
        raise
    except Exception as e:
        logger.error(f'Error uploading zip file: {zip_file_path}')
        # Client disconnected, remove the zip file.
        await asyncio.to_thread(zip_file_path.unlink, missing_ok=True)
        raise fastapi.HTTPException(
            status_code=500,
            detail=('Error uploading zip file: '
                    f'{common_utils.format_exception(e)}'))

    # Rename the writer-unique tmp file to its final name and find out
    # whether that completed the upload.
    missing_chunks = await asyncio.to_thread(_publish_chunk, zip_file_path,
                                             final_path, chunk_dir,
                                             total_chunks)
    zip_file_path = final_path

    if missing_chunks:
        return payloads.UploadZipFileResponse(
            status=responses.UploadStatus.UPLOADING.value,
            missing_chunks=missing_chunks)
    logger.info(f'Uploaded chunk: {zip_file_path}')
    if assemble:
        await _finalize_chunked_upload(base_dir=base_dir,
                                       zip_name=zip_name,
                                       total_chunks=total_chunks,
                                       extract=extract)
    return None


async def _finalize_chunked_upload(
    base_dir: pathlib.Path,
    zip_name: str,
    total_chunks: int,
    extract: bool,
) -> None:
    """Assemble parts into a single zip and optionally extract it."""
    if total_chunks > 1:
        chunk_dir = base_dir / zip_name
        zip_file_path = base_dir / f'{zip_name}.zip'
        async with aiofiles.open(zip_file_path, 'wb') as zip_file:
            for chunk in range(total_chunks):
                async with aiofiles.open(chunk_dir / f'part{chunk}', 'rb') as f:
                    while True:
                        # Use 64KB buffer to avoid memory overflow, same
                        # size as shutil.copyfileobj.
                        data = await f.read(64 * 1024)
                        if not data:
                            break
                        await zip_file.write(data)
    else:
        # ``{base_dir}/{zip_name}.zip`` (renamed by the receive step).
        zip_file_path = base_dir / f'{zip_name}.zip'

    if extract:
        await unzip_file(zip_file_path, base_dir)
    if total_chunks > 1:
        await asyncio.to_thread(shutil.rmtree, base_dir / zip_name)


# TODO(aylei): for backward compatibility, remove after v0.14.0
@app.post('/upload')
async def upload_zip_file(request: fastapi.Request, user_hash: str,
                          upload_id: str, chunk_index: int,
                          total_chunks: int) -> payloads.UploadZipFileResponse:
    """Uploads a zip file to the API server.

    This endpoints can be called multiple times for the same upload_id with
    different chunk_index. The server will merge the chunks and unzip the file
    when all chunks are uploaded.

    This implementation is simplified and may need to be improved in the future,
    e.g., adopting S3-style multipart upload.

    Args:
        user_hash: The user hash.
        upload_id: The upload id, a valid SkyPilot run_timestamp appended with 8
            hex characters, e.g. 'sky-2025-01-17-09-10-13-933602-35d31c22'.
        chunk_index: The chunk index, starting from 0.
        total_chunks: The total number of chunks.
    """
    # Validate upload_id BEFORE any side effect: it is the last component of
    # the path this request writes to and the path a later cleanup deletes.
    # A valid SkyPilot run_timestamp appended with 8 hex characters, e.g.
    # 'sky-2025-01-17-09-10-13-933602-35d31c22'.
    if not re.fullmatch(
            r'sky-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-'
            r'[0-9]{2}-[0-9]{6}-[0-9a-f]{8}', upload_id):
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Invalid upload_id: {upload_id}')

    user_id = download_utils.owner_user_id(request, user_hash)
    # Register cleanup under the validated owner id, i.e. the dir actually
    # written, so cleanup deletes exactly that dir and nothing else.
    upload_ids_to_cleanup[(upload_id,
                           user_id)] = (datetime.datetime.now() +
                                        _DEFAULT_UPLOAD_EXPIRATION_TIME)

    base_dir = await _prepare_client_mount_dir(user_id)
    missing_chunks = await _receive_and_assemble_chunks(
        base_dir=base_dir,
        zip_name=upload_id,
        request=request,
        chunk_index=chunk_index,
        total_chunks=total_chunks)
    if missing_chunks is not None:
        return missing_chunks
    return payloads.UploadZipFileResponse(
        status=responses.UploadStatus.COMPLETED.value)


@app.get('/upload_v2/blob')
async def check_blob_exists(
    request: fastapi.Request,
    user_hash: str,
    blob_id: str,
    size_bytes: Optional[int] = fastapi.Query(
        None,
        ge=0,
        le=2**63 - 1,
        description='Client-reported compressed ZIP size in bytes.'),
) -> Dict[str, bool]:
    """Check if a file mount blob already exists."""
    if not re.fullmatch(r'[0-9a-f]{64}', blob_id):
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Invalid blob_id: {blob_id}')
    user_id = download_utils.owner_user_id(request, user_hash)
    exists = await bs.get_blob_storage().blob_exists(user_id, blob_id)
    if metrics_utils.METRICS_ENABLED and size_bytes is not None:
        metrics_utils.SKY_APISERVER_BLOB_CHECK_SIZE_BYTES.labels(
            result='hit' if exists else 'miss').observe(size_bytes)
    return {'exists': exists}


@app.post('/upload_v2')
async def upload_blob(request: fastapi.Request, user_hash: str, upload_id: str,
                      chunk_index: int,
                      total_chunks: int) -> payloads.UploadZipFileResponse:
    """Upload a file mount blob (chunked).

    Unlike /upload, this endpoint receives chunks, assembles and extracts
    into a staging directory, then atomically renames to a shared extraction
    directory (blobs/{upload_id}/) so all requests can reuse it.
    """
    if not re.fullmatch(r'[0-9a-f]{64}', upload_id):
        raise fastapi.HTTPException(
            status_code=400, detail=f'Invalid upload_id for v2: {upload_id}')

    user_id = download_utils.owner_user_id(request, user_hash)

    storage = bs.get_blob_storage()

    # Ensure blobs directory exists.
    await anyio.Path(storage.blobs_dir(user_id)).mkdir(parents=True,
                                                       exist_ok=True)
    target_dir = storage.get_target_dir(user_id, upload_id)

    if target_dir.exists():
        return payloads.UploadZipFileResponse(
            status=responses.UploadStatus.COMPLETED.value)

    # Receive the chunk WITHOUT holding the upload lock.  Each chunk
    # writes to a writer-unique tmp file, then atomic-renames to its
    # final ``part{N}`` name, so concurrent chunk POSTs (parallel
    # workers, retries, or two clients racing on the same content-
    # hashed blob_id) don't need lock coordination here.
    # Note that we skip assemble and extract here since cocurrent chunk
    # uploads will race, and we do finalize with the upload_lock instead.
    staging_dir = storage.get_staging_dir(user_id, upload_id)
    await _admit_stored_file_mounts(storage.blobs_dir(user_id))
    result = await _receive_and_assemble_chunks(base_dir=staging_dir,
                                                zip_name='staging',
                                                request=request,
                                                chunk_index=chunk_index,
                                                total_chunks=total_chunks,
                                                extract=False,
                                                assemble=False)
    if result is not None:
        return result

    # All chunks present — finalize and publish under the upload
    # lock so exactly one caller does the assemble/extract/rename.
    async with storage.acquire_upload_lock(user_id, upload_id):
        if target_dir.exists():
            return payloads.UploadZipFileResponse(
                status=responses.UploadStatus.COMPLETED.value)
        if storage.assemble_on_upload() or storage.extract_on_upload():
            await _finalize_chunked_upload(base_dir=staging_dir,
                                           zip_name='staging',
                                           total_chunks=total_chunks,
                                           extract=storage.extract_on_upload())
        await storage.store_blob(user_id, upload_id, staging_dir)
        logger.info(f'Uploaded blob: {target_dir}')
    return payloads.UploadZipFileResponse(
        status=responses.UploadStatus.COMPLETED.value)


def _is_relative_to(path: pathlib.Path, parent: pathlib.Path) -> bool:
    """Checks if path is a subpath of parent."""
    try:
        # We cannot use is_relative_to, as it is only added after 3.9.
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _extract_members(zipf, members: List[zipfile.ZipInfo],
                     client_file_mounts_dir: pathlib.Path) -> None:
    """Writes the zip's members under *client_file_mounts_dir*."""
    for member in members:
        # Determine the new path
        original_path = os.path.normpath(member.filename)
        new_path = client_file_mounts_dir / original_path.lstrip('/')

        # Security check: ensure extracted path stays within target
        # directory to prevent Zip Slip attacks (path traversal via
        # malicious "../" sequences in archive member names).
        resolved_path = new_path.resolve()
        if not _is_relative_to(resolved_path, client_file_mounts_dir):
            raise ValueError(f'Zip member {member.filename!r} would extract '
                             'outside target directory. Aborted.')

        if (member.external_attr >> 28) == 0xA:
            # Symlink. Read the target path and create a symlink.
            new_path.parent.mkdir(parents=True, exist_ok=True)
            target = zipf.read(member).decode()
            assert not os.path.isabs(target), target
            # Since target is a relative path, we need to check that
            # it is under `client_file_mounts_dir` for security.
            full_target_path = (new_path.parent / target).resolve()
            if not _is_relative_to(full_target_path, client_file_mounts_dir):
                raise ValueError(f'Symlink target {target} leads to a '
                                 'file not in userspace. Aborted.')

            if new_path.exists() or new_path.is_symlink():
                new_path.unlink(missing_ok=True)
            new_path.symlink_to(
                target, target_is_directory=member.filename.endswith('/'))
            continue

        # Handle directories
        if member.filename.endswith('/'):
            new_path.mkdir(parents=True, exist_ok=True)
            continue

        # Handle files
        new_path.parent.mkdir(parents=True, exist_ok=True)
        with zipf.open(member) as member_file, new_path.open('wb') as f:
            # Use shutil.copyfileobj to copy files in chunks,
            # so it does not load the entire file into memory.
            shutil.copyfileobj(member_file, f)


async def unzip_file(zip_file_path: pathlib.Path,
                     client_file_mounts_dir: pathlib.Path) -> None:
    """Unzips a zip file without blocking the event loop."""

    def _do_unzip() -> None:
        try:
            with zipfile.ZipFile(zip_file_path, 'r') as zipf:
                members = zipf.infolist()
                with _admit_extraction(members, client_file_mounts_dir):
                    _extract_members(zipf, members, client_file_mounts_dir)
        except zipfile.BadZipFile as e:
            logger.error(f'Bad zip file: {zip_file_path}')
            raise fastapi.HTTPException(
                status_code=400,
                detail=f'Invalid zip file: {common_utils.format_exception(e)}')
        except fastapi.HTTPException:
            # Keep a deliberate status code; the handler below would
            # rewrite it to a 500.
            raise
        except Exception as e:
            logger.error(f'Error unzipping file: {zip_file_path}')
            raise fastapi.HTTPException(
                status_code=500,
                detail=(f'Error unzipping file: '
                        f'{common_utils.format_exception(e)}'))
        finally:
            # Cleanup the temporary file regardless of
            # success/failure handling above
            zip_file_path.unlink(missing_ok=True)

    await asyncio.to_thread(_do_unzip)


def _is_canonical_uuid4(value: str) -> bool:
    """Return True if value is a canonical lowercase UUID4 string."""
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


@app.post('/launch')
async def launch(launch_body: payloads.LaunchBody,
                 request: fastapi.Request) -> None:
    """Launches a cluster or task."""
    request_id = request.state.request_id
    # Only the jobs and serve controllers set these, and they always call a
    # co-located server. From anyone else they would let the caller pick the
    # admin policy request name and the provisioning path.
    if ((launch_body.is_launched_by_jobs_controller or
         launch_body.is_launched_by_sky_serve_controller or
         launch_body.extra_launch_context or launch_body.request_id is not None)
            and not loopback.is_trusted_local_request(request)):
        peer = request.client.host if request.client else None
        logger.warning(f'Rejected launch request {request_id} for cluster '
                       f'{launch_body.cluster_name!r} from {peer}: '
                       'controller-only fields set by a non-local caller.')
        raise fastapi.HTTPException(
            status_code=403,
            detail='Controller-only launch fields are not accepted from '
            'remote clients.')
    if launch_body.request_id is not None:
        if not _is_canonical_uuid4(launch_body.request_id):
            raise fastapi.HTTPException(
                status_code=400,
                detail='Invalid launch request_id; expected canonical UUID4.')
        request_id = launch_body.request_id
        request.state.request_id = request_id
    logger.info(f'Launching request: {request_id}')
    try:
        await executor.schedule_request_async(
            request_id,
            request_name=request_names.RequestName.CLUSTER_LAUNCH,
            request_body=launch_body,
            func=execution.launch,
            schedule_type=requests_lib.ScheduleType.LONG,
            request_cluster_name=launch_body.cluster_name,
            retryable=launch_body.retry_until_up,
            auth_user=request.state.auth_user,
        )
    except exceptions.RequestAlreadyExistsError as e:
        if launch_body.request_id is not None:
            raise fastapi.HTTPException(
                status_code=409,
                detail=f'Launch request {request_id} already exists or was '
                'cancelled.') from e
        raise


async def _reject_cluster_write_for_unauthorized(
        request: fastapi.Request, cluster_name: Optional[str]) -> None:
    """Rejects a mutating request on a cluster the user cannot write to.

    Mutating an *existing* cluster (down/stop/start/autostop/cancel/exec) must
    be gated by the cluster's *own* workspace. The executor's active-workspace
    gate only checks the caller's active workspace (resolved from their own
    context), which is not the cluster's workspace, so it does not protect an
    existing cluster from a non-member.

    This helper only covers the HTTP endpoints. SSH/VSCode go over a websocket,
    which does not pass through here; that path calls the same
    ``check_cluster_write_permission`` in ``_check_ssh_proxy_ws_permission``.

    Runs at the API boundary (before a worker is scheduled) so external
    requests are gated while internal ``core.*`` callers (controllers,
    recovery, daemons) are untouched.
    """
    auth_user = request.state.auth_user
    if auth_user is None or cluster_name is None:
        return
    try:
        await context_utils.to_thread_with_executor(
            None, workspaces_core.check_cluster_write_permission, auth_user,
            cluster_name)
    except exceptions.PermissionDeniedError as e:
        raise fastapi.HTTPException(status_code=403, detail=str(e)) from e


def _check_workspace_read_permission(auth_user: models.User,
                                     workspace: str) -> None:
    """Checks a user may read the jobs and logs of a workspace's clusters.

    Raises:
        PermissionDeniedError: If the user cannot read the workspace.
    """
    try:
        # Membership does not depend on the config, so members skip the reload.
        workspaces_core.check_workspace_permission(auth_user, workspace)
    except exceptions.PermissionDeniedError:
        # Read-only visibility comes from the workspace config, which this
        # process does not reload per request.
        common.refresh_workspace_state_for_sync_handler()
        workspaces_core.check_workspace_permission(
            auth_user,
            workspace,
            action=workspace_constants.WORKSPACE_ACTION_READ)


def _check_cluster_read_permission(auth_user: models.User,
                                   cluster_name: str) -> None:
    workspace = global_user_state.get_cluster_workspace(cluster_name)
    if workspace is None:
        return
    try:
        _check_workspace_read_permission(auth_user, workspace)
    except exceptions.PermissionDeniedError as e:
        # The user named the cluster, not its workspace, which they may not
        # be allowed to see.
        raise exceptions.PermissionDeniedError(
            f'User {auth_user.name} ({auth_user.id}) does not have permission '
            f'to access the workspace of cluster {cluster_name!r}') from e


async def _reject_cluster_read_for_unauthorized(request: fastapi.Request,
                                                cluster_name: str) -> None:
    """Rejects a read of a cluster's jobs or logs the user cannot see.

    The read counterpart of ``_reject_cluster_write_for_unauthorized``. These
    endpoints report a missing cluster through the request, not as an HTTP
    error, so there is no not-found response to match and a denial is a 403.
    """
    auth_user = request.state.auth_user
    if auth_user is None:
        return
    try:
        await context_utils.to_thread_with_executor(
            None, _check_cluster_read_permission, auth_user, cluster_name)
    except exceptions.PermissionDeniedError as e:
        raise fastapi.HTTPException(status_code=403, detail=str(e)) from e


@app.post('/exec')
# pylint: disable=redefined-builtin
async def exec(request: fastapi.Request, exec_body: payloads.ExecBody) -> None:
    """Executes a task on an existing cluster."""
    cluster_name = exec_body.cluster_name
    await _reject_cluster_write_for_unauthorized(request, cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_EXEC,
        request_body=exec_body,
        func=execution.exec,
        precondition=preconditions.ClusterStartCompletePrecondition(
            request_id=request.state.request_id,
            cluster_name=cluster_name,
        ),
        schedule_type=requests_lib.ScheduleType.LONG,
        request_cluster_name=cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/stop')
async def stop(request: fastapi.Request,
               stop_body: payloads.StopOrDownBody) -> None:
    """Stops a cluster."""
    await _reject_cluster_write_for_unauthorized(request,
                                                 stop_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_STOP,
        request_body=stop_body,
        func=core.stop,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=stop_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/status')
async def status(
    request: fastapi.Request,
    status_body: payloads.StatusBody = fastapi.Depends(
        role_filter.force_viewer_status_body),
) -> None:
    """Gets cluster statuses."""
    if state.get_block_requests():
        raise fastapi.HTTPException(
            status_code=503,
            detail='Server is shutting down, please try again later.')
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_STATUS,
        request_body=status_body,
        func=core.status,
        schedule_type=(requests_lib.ScheduleType.LONG if
                       status_body.refresh != common_lib.StatusRefreshMode.NONE
                       else requests_lib.ScheduleType.SHORT),
        auth_user=request.state.auth_user,
    )


@app.post('/endpoints')
async def endpoints(request: fastapi.Request,
                    endpoint_body: payloads.EndpointsBody) -> None:
    """Gets the endpoint for a given cluster and port number (endpoint)."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_ENDPOINTS,
        request_body=endpoint_body,
        func=core.endpoints,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=endpoint_body.cluster,
        auth_user=request.state.auth_user,
    )


@app.post('/down')
async def down(request: fastapi.Request,
               down_body: payloads.StopOrDownBody) -> None:
    """Tears down a cluster."""
    await _reject_cluster_write_for_unauthorized(request,
                                                 down_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_DOWN,
        request_body=down_body,
        func=core.user_initiated_down,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=down_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/start')
async def start(request: fastapi.Request,
                start_body: payloads.StartBody) -> None:
    """Restarts a cluster."""
    await _reject_cluster_write_for_unauthorized(request,
                                                 start_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_START,
        request_body=start_body,
        func=core.start,
        schedule_type=requests_lib.ScheduleType.LONG,
        request_cluster_name=start_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/autostop')
async def autostop(request: fastapi.Request,
                   autostop_body: payloads.AutostopBody) -> None:
    """Schedules an autostop/autodown for a cluster."""
    await _reject_cluster_write_for_unauthorized(request,
                                                 autostop_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_AUTOSTOP,
        request_body=autostop_body,
        func=core.autostop,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=autostop_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/queue')
async def queue(request: fastapi.Request,
                queue_body: payloads.QueueBody) -> None:
    """Gets the job queue of a cluster."""
    await _reject_cluster_read_for_unauthorized(request,
                                                queue_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_QUEUE,
        request_body=queue_body,
        func=core.queue,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=queue_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/cluster_job_spec')
async def cluster_job_spec(request: fastapi.Request,
                           body: payloads.ClusterJobSpecBody) -> None:
    """Gets the task YAML and entrypoint a cluster job was submitted with."""
    await _reject_cluster_read_for_unauthorized(request, body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_JOB_SPEC,
        request_body=body,
        func=core.cluster_job_spec,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/job_status')
async def job_status(request: fastapi.Request,
                     job_status_body: payloads.JobStatusBody) -> None:
    """Gets the status of a job."""
    await _reject_cluster_read_for_unauthorized(request,
                                                job_status_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_JOB_STATUS,
        request_body=job_status_body,
        func=core.job_status,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=job_status_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/cancel')
async def cancel(request: fastapi.Request,
                 cancel_body: payloads.CancelBody) -> None:
    """Cancels jobs on a cluster."""
    await _reject_cluster_write_for_unauthorized(request,
                                                 cancel_body.cluster_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_JOB_CANCEL,
        request_body=cancel_body,
        func=core.cancel,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=cancel_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/logs')
async def logs(
    request: fastapi.Request, cluster_job_body: payloads.ClusterJobBody,
    background_tasks: fastapi.BackgroundTasks
) -> fastapi.responses.StreamingResponse:
    """Tails the logs of a job."""
    # TODO(zhwu): This should wait for the request on the cluster, e.g., async
    # launch, to finish, so that a user does not need to manually pull the
    # request status.
    await _reject_cluster_read_for_unauthorized(request,
                                                cluster_job_body.cluster_name)
    executor.check_request_thread_executor_available()
    request_task = await executor.prepare_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_JOB_LOGS,
        request_body=cluster_job_body,
        func=core.tail_logs,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=cluster_job_body.cluster_name,
        auth_user=request.state.auth_user,
    )
    task = executor.execute_request_in_coroutine(request_task)
    background_tasks.add_task(task.cancel)
    # TODO(zhwu): This makes viewing logs in browser impossible. We should adopt
    # the same approach as /stream.
    return stream_utils.stream_response_for_long_request(
        request_id=request.state.request_id,
        logs_path=request_task.log_path,
        background_tasks=background_tasks,
        kill_request_on_disconnect=False,
    )


@app.post('/download_logs')
async def download_logs(
        request: fastapi.Request,
        cluster_jobs_body: payloads.ClusterJobsDownloadLogsBody) -> None:
    """Downloads the logs of a job."""
    await _reject_cluster_read_for_unauthorized(request,
                                                cluster_jobs_body.cluster_name)
    user_hash = download_utils.owner_user_id(request,
                                             cluster_jobs_body.user_hash)
    logs_dir_on_api_server = pathlib.Path(
        bs.get_blob_storage().download_tmp_dir(user_hash))
    logs_dir_on_api_server.expanduser().mkdir(parents=True, exist_ok=True)
    # We should reuse the original request body, so that the env vars, such as
    # user hash, are kept the same.
    cluster_jobs_body.local_dir = str(logs_dir_on_api_server)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_JOB_DOWNLOAD_LOGS,
        request_body=cluster_jobs_body,
        func=core.download_logs,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=cluster_jobs_body.cluster_name,
        auth_user=request.state.auth_user,
    )


@app.post('/download')
async def download(download_body: payloads.DownloadBody,
                   request: fastapi.Request) -> None:
    """Downloads a folder from the cluster to the local machine."""
    user_hash = download_utils.owner_user_id(request, download_body.user_hash)
    logs_dir_on_api_server = common.api_server_user_logs_dir_prefix(user_hash)
    download_tmp = bs.get_blob_storage().download_tmp_dir(user_hash)
    allowed_roots = [
        runtime_utils.expanduser_path(pathlib.Path(root)).resolve()
        for root in (logs_dir_on_api_server, download_tmp)
    ]
    folder_paths = []
    for folder_path in download_body.folder_paths:
        resolved_path = runtime_utils.expanduser_path(
            pathlib.Path(folder_path)).resolve()
        if not any(resolved_path == root or root in resolved_path.parents
                   for root in allowed_roots):
            raise fastapi.HTTPException(
                status_code=400, detail=f'Invalid folder path: {folder_path}')
        if not resolved_path.exists():
            raise fastapi.HTTPException(
                status_code=404, detail=f'Folder not found: {folder_path}')
        folder_paths.append(resolved_path)

    # Create a temporary zip file
    log_id = str(uuid.uuid4().hex)
    zip_filename = f'folder_{log_id}.zip'
    zip_path = runtime_utils.expanduser_path(
        pathlib.Path(logs_dir_on_api_server)).resolve() / zip_filename

    try:

        def _zip_files_and_folders(folder_paths, zip_path):
            folders = [str(folder_path) for folder_path in folder_paths]
            # Check for optional query parameter to control zip entry structure
            relative = request.query_params.get('relative', 'home')
            if relative == 'items':
                # Dashboard-friendly: entries relative to selected folders
                storage_utils.zip_files_and_folders(folders,
                                                    zip_path,
                                                    relative_to_items=True)
            else:
                # CLI-friendly (default): entries with full paths for mapping
                storage_utils.zip_files_and_folders(folders, zip_path)

        await asyncio.to_thread(_zip_files_and_folders, folder_paths, zip_path)

        # Add home path to the response headers, so that the client can replace
        # the remote path in the zip file to the local path.
        headers = {
            'Content-Disposition': f'attachment; filename="{zip_filename}"',
            'X-Home-Path': str(pathlib.Path.home())
        }

        # Return the zip file as a download. starlette.background.BackgroundTask
        # (singular) runs after the response body is sent. The earlier
        # `BackgroundTasks().add_task(...)` form was a bug — `.add_task`
        # returns None, so the unlink never ran and prepared zips
        # accumulated on disk per download.
        return fastapi.responses.FileResponse(
            path=zip_path,
            filename=zip_filename,
            media_type='application/zip',
            headers=headers,
            background=starlette.background.BackgroundTask(zip_path.unlink,
                                                           missing_ok=True))
    except Exception as e:
        raise fastapi.HTTPException(status_code=500,
                                    detail=f'Error creating zip file: {str(e)}')


# TODO(aylei): run it asynchronously after global_user_state support async op
@app.post('/provision_logs')
def provision_logs(request: fastapi.Request,
                   provision_logs_body: payloads.ProvisionLogsBody,
                   follow: bool = True,
                   tail: int = 0) -> fastapi.responses.StreamingResponse:
    """Streams the provision.log for the latest launch request of a cluster."""
    log_path = None
    cluster_name = provision_logs_body.cluster_name
    worker = provision_logs_body.worker
    auth_user = request.state.auth_user

    def _not_found_unless_readable(workspace: Optional[str],
                                   detail: str) -> None:
        # Answer as for a cluster with no record, so a cluster the caller
        # cannot read cannot be told apart from one that does not exist.
        if auth_user is None or workspace is None:
            return
        try:
            _check_workspace_read_permission(auth_user, workspace)
        except exceptions.PermissionDeniedError as e:
            raise fastapi.HTTPException(status_code=404, detail=detail) from e

    # stream head node logs
    if worker is None:
        not_recorded = ('Provision log path is not recorded for this cluster. '
                        'Please relaunch to generate provisioning logs.')
        # Prefer clusters table first, then cluster_history as fallback.
        log_path_str, workspace = (
            global_user_state.get_cluster_provision_log_info(cluster_name))
        if not log_path_str:
            # The history row may be from an earlier cluster of this name, so
            # check the workspace recorded with the log path it returns.
            log_path_str, workspace = (
                global_user_state.get_cluster_history_provision_log_info(
                    cluster_name))
        _not_found_unless_readable(workspace, not_recorded)
        if not log_path_str:
            raise fastapi.HTTPException(status_code=404, detail=not_recorded)
        log_path = pathlib.Path(log_path_str).expanduser().resolve()
        if not log_path.exists():
            raise fastapi.HTTPException(
                status_code=404,
                detail=f'Provision log path does not exist: {str(log_path)}')

    # stream worker node logs
    else:
        no_handle = ('Cluster handle is not recorded for this cluster. '
                     'Please relaunch to generate provisioning logs.')
        _not_found_unless_readable(
            global_user_state.get_cluster_workspace(cluster_name), no_handle)
        handle = global_user_state.get_handle_from_cluster_name(cluster_name)
        if handle is None:
            raise fastapi.HTTPException(status_code=404, detail=no_handle)
        # instance_ids includes head node
        instance_ids = handle.instance_ids
        if instance_ids is None:
            raise fastapi.HTTPException(
                status_code=400,
                detail='Instance IDs are not recorded for this cluster. '
                'Please relaunch to generate provisioning logs.')
        if worker > len(instance_ids) - 1:
            raise fastapi.HTTPException(
                status_code=400,
                detail=f'Worker {worker} is out of range. '
                f'The cluster has {len(instance_ids)} nodes.')
        log_path = metadata_utils.get_instance_log_dir(
            handle.get_cluster_name_on_cloud(), instance_ids[worker])

    # Tail semantics: 0 means print all lines. Convert 0 -> None for streamer.
    effective_tail = None if tail is None or tail <= 0 else tail

    return fastapi.responses.StreamingResponse(
        content=stream_utils.log_streamer(None,
                                          log_path,
                                          tail=effective_tail,
                                          follow=follow,
                                          cluster_name=cluster_name),
        media_type='text/plain',
        headers={
            'Cache-Control': 'no-cache, no-transform',
            'X-Accel-Buffering': 'no',
            'Transfer-Encoding': 'chunked',
        },
    )


@app.post('/hook_logs')
async def hook_logs(
    request: fastapi.Request, hook_logs_body: payloads.HookLogsBody,
    background_tasks: fastapi.BackgroundTasks
) -> fastapi.responses.StreamingResponse:
    """Tails lifecycle-hook logs of a cluster.

    If ``event`` is None, auto-selects whichever hook event has fired.
    """
    await _reject_cluster_read_for_unauthorized(request,
                                                hook_logs_body.cluster_name)
    executor.check_request_thread_executor_available()
    request_task = await executor.prepare_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_HOOK_LOGS,
        request_body=hook_logs_body,
        func=core.tail_hook_logs,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=hook_logs_body.cluster_name,
        auth_user=request.state.auth_user,
    )
    task = executor.execute_request_in_coroutine(request_task)
    background_tasks.add_task(task.cancel)
    # Keep this request's log. Unlike the other log-tail endpoints, the
    # client of this one (``sdk.tail_hook_logs``) does not read the body
    # streamed here -- it re-reads the same log through /api/stream. A log
    # discarded when this response ends would leave that read with nothing.
    return stream_utils.stream_response_for_long_request(
        request_id=request.state.request_id,
        logs_path=request_task.log_path,
        background_tasks=background_tasks,
        kill_request_on_disconnect=False,
        discard_log_after_stream=False,
    )


@app.post('/cost_report')
async def cost_report(request: fastapi.Request,
                      cost_report_body: payloads.CostReportBody) -> None:
    """Gets the cost report of a cluster."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_COST_REPORT,
        request_body=cost_report_body,
        func=core.cost_report,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/cluster_events')
async def cluster_events(
        request: fastapi.Request,
        cluster_events_body: payloads.ClusterEventsBody) -> None:
    """Gets events for a cluster."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CLUSTER_EVENTS,
        request_body=cluster_events_body,
        func=core.get_cluster_events,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=cluster_events_body.cluster_name or '',
        auth_user=request.state.auth_user,
    )


@app.get('/storage/ls')
async def storage_ls(request: fastapi.Request,
                     limit: Optional[int] = None,
                     after_name: Optional[str] = None) -> None:
    """Gets the storages; with `limit`, a page by name after `after_name`."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.STORAGE_LS,
        request_body=payloads.StorageListBody(limit=limit,
                                              after_name=after_name),
        func=core.storage_ls,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/storage/delete')
async def storage_delete(request: fastapi.Request,
                         storage_body: payloads.StorageBody) -> None:
    """Deletes a storage."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.STORAGE_DELETE,
        request_body=storage_body,
        func=core.storage_delete,
        schedule_type=requests_lib.ScheduleType.LONG,
        auth_user=request.state.auth_user,
    )


@app.post('/local_up')
async def local_up(request: fastapi.Request,
                   local_up_body: payloads.LocalUpBody) -> None:
    """Launches a Kubernetes cluster on API server."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.LOCAL_UP,
        request_body=local_up_body,
        func=core.local_up,
        schedule_type=requests_lib.ScheduleType.LONG,
        auth_user=request.state.auth_user,
    )


@app.post('/local_down')
async def local_down(request: fastapi.Request,
                     local_down_body: payloads.LocalDownBody) -> None:
    """Tears down the Kubernetes cluster started by local_up."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.LOCAL_DOWN,
        request_body=local_down_body,
        func=core.local_down,
        schedule_type=requests_lib.ScheduleType.LONG,
        auth_user=request.state.auth_user,
    )


async def get_expanded_request_id(request_id: str,
                                  scope_user_id: Optional[str] = None) -> str:
    """Gets the expanded request ID for a given request ID prefix.

    When ``scope_user_id`` is set, only requests owned by that user are
    considered candidates. This both hides other users' requests (a
    non-owned prefix resolves to a 404, identical to a genuine miss) and
    closes an existence oracle: uniqueness is decided over the caller's own
    requests only, so another user's request can never turn the response
    into the distinguishable "multiple requests found" 400.
    """
    request_tasks = await requests_lib.get_requests_async_with_prefix(
        request_id, fields=['request_id', 'user_id'])
    if request_tasks is not None and scope_user_id is not None:
        request_tasks = [
            task for task in request_tasks if task.user_id == scope_user_id
        ]
    if not request_tasks:
        raise fastapi.HTTPException(status_code=404,
                                    detail=f'Request {request_id!r} not found')
    if len(request_tasks) > 1:
        raise fastapi.HTTPException(status_code=400,
                                    detail=('Multiple requests found for '
                                            f'request ID prefix: {request_id}'))
    return request_tasks[0].request_id


# === API server related APIs ===
@app.get('/api/get')
async def api_get(request: fastapi.Request,
                  request_id: str) -> payloads.RequestPayload:
    """Gets a request with a given request ID prefix."""
    # Validate request_id prefix matches a single request, scoped to the
    # caller so a non-admin cannot read another user's request.
    request_id = await get_expanded_request_id(
        request_id, scope_user_id=role_filter.request_owner_scope(request))

    # Exponential backoff: start fast (10ms) for short requests like
    # status/queue, then back off to 100ms for long requests like
    # launch/exec.
    poll_interval = 0.01
    while True:
        req_status = await requests_lib.get_request_status_async(request_id)
        if req_status is None:
            print(f'No task with request ID {request_id}', flush=True)
            raise fastapi.HTTPException(
                status_code=404, detail=f'Request {request_id!r} not found')
        if (req_status.status == requests_lib.RequestStatus.RUNNING and
                daemons.is_daemon_request_id(request_id)):
            # Daemon requests run forever, break without waiting for complete.
            break
        if req_status.status > requests_lib.RequestStatus.RUNNING:
            break
        await asyncio.sleep(poll_interval)
        # Back off: 10ms -> 20ms -> 40ms -> 80ms -> 100ms (cap)
        poll_interval = min(poll_interval * 2, 0.1)
    request_task = await requests_lib.get_request_async(request_id)
    # Stamp the request name so PrometheusMiddleware can record this /api/get
    # call's latency broken out by request type (see
    # SKY_APISERVER_REQUEST_GET_DURATION_SECONDS). Set on every non-404 outcome
    # (success, error, should_retry) since request_task is available here.
    request.state.request_name = request_task.name
    # Check the error before should_retry: an interrupted request is in a
    # terminal state (the server does not re-execute it after a restart),
    # so clients polling /api/get must get a definitive error telling them
    # to re-submit the original request. Returning a retryable 503 here
    # would make the client retry /api/get itself forever.
    request_error = request_task.get_error()
    if request_error is not None:
        raise fastapi.HTTPException(
            status_code=500,
            detail=request_task.encode_for_client().model_dump())
    if request_task.should_retry:
        # Interrupted by a server version that recorded no error object —
        # including the very rolling update that ships this code, whose
        # draining (old) servers still write bare should_retry rows.
        # Synthesize the same terminal error at read time so those rows,
        # and any already stuck in the database, stop 503ing on deploy.
        request_task.set_error(
            exceptions.RequestInterruptedError(
                f'Request {request_id!r} was interrupted by an API server '
                'restart and will not be resumed. Please re-submit the '
                'original request.'))
        raise fastapi.HTTPException(
            status_code=500,
            detail=request_task.encode_for_client().model_dump())
    if request_task.has_stored_result:
        return await asyncio.to_thread(request_task.encode_for_client)
    return request_task.encode_for_client()


@app.get('/api/stream')
async def stream(
    request: fastapi.Request,
    request_id: Optional[str] = None,
    log_path: Optional[str] = None,
    tail: Optional[int] = None,
    follow: bool = True,
    # Choices: 'auto', 'plain', 'html', 'console'
    # 'auto': automatically choose between HTML and plain text
    #         based on the request source
    # 'plain': plain text for HTML clients
    # 'html': HTML for browsers
    # 'console': console for CLI/API clients
    # pylint: disable=redefined-builtin
    format: Literal['auto', 'plain', 'html', 'console'] = 'auto',
    # When set, return the stream as an attachment (browser download)
    # with this filename. Forces plain-text formatting so the saved
    # file is the raw log content. Use this to download large running
    # job logs via `<a download href=/api/stream?...>`: bytes start
    # flowing the moment the underlying request emits its first chunk,
    # so the user sees the OS save dialog immediately instead of
    # waiting for sync_down to complete.
    download: Optional[str] = None,  # pylint: disable=redefined-outer-name
    # When 'gz', gzip-stream the bytes inline and adjust the saved
    # filename to end in .gz. Text logs compress ~10-30x, which makes
    # multi-GB downloads dramatically faster and smaller; macOS Finder
    # and most Linux file managers auto-extract on open.
    compress: Optional[Literal['gz']] = None,
) -> fastapi.responses.Response:
    """Streams the logs of a request.

    When format is 'auto' and the request is coming from a browser, the response
    is a HTML page with JavaScript to handle streaming, which will request the
    API server again with format='plain' to get the actual log content.

    Args:
        request_id: Request ID to stream logs for.
        log_path: Log path to stream logs for.
        tail: Number of lines to stream from the end of the log file.
        follow: Whether to follow the log file.
        format: Response format - 'auto' (HTML for browsers, plain for HTML
            clients, console for CLI/API clients), 'plain' (force plain text),
            'html' (force HTML), or 'console' (force console)
    """
    # We need to save the user-supplied request ID for the response header.
    user_supplied_request_id = request_id
    if request_id is not None and log_path is not None:
        raise fastapi.HTTPException(
            status_code=400,
            detail='Only one of request_id and log_path can be provided')

    scope_user_id = role_filter.request_owner_scope(request)

    if log_path is not None and scope_user_id is not None:
        # log_path streaming targets arbitrary files under the shared
        # ~/sky_logs tree and the multi-tenant API server log. A non-admin
        # has no supported use for it, so gate it to admins/no-auth.
        raise fastapi.HTTPException(
            status_code=403,
            detail='Streaming logs by log_path is restricted to admins.')

    if request_id is not None:
        request_id = await get_expanded_request_id(request_id,
                                                   scope_user_id=scope_user_id)

    if request_id is None and log_path is None:
        if scope_user_id is None:
            request_id = await requests_lib.get_latest_request_id_async()
        else:
            # Scope "latest request" to the caller instead of leaking the
            # server-wide most-recent request from any user.
            latest = await requests_lib.get_request_tasks_async(
                req_filter=requests_lib.RequestTaskFilter(user_id=scope_user_id,
                                                          fields=['request_id'],
                                                          sort=True,
                                                          limit=1))
            request_id = latest[0].request_id if latest else None
        if request_id is None:
            raise fastapi.HTTPException(status_code=404,
                                        detail='No request found')

    # download mode forces a plain-text streaming response with an
    # attachment header — the browser saves the bytes to disk as they
    # arrive instead of rendering them.
    if download is not None:
        format = 'plain'
        use_html = False
    elif format == 'auto':
        # Check if request is coming from a browser
        user_agent = request.headers.get('user-agent', '').lower()
        use_html = any(browser in user_agent
                       for browser in ['mozilla', 'chrome', 'safari', 'edge'])
    else:
        use_html = format == 'html'

    if use_html:
        # Return HTML page with JavaScript to handle streaming
        stream_url = request.url.include_query_params(format='plain')
        html_dir = pathlib.Path(__file__).parent / 'html'
        with open(html_dir / 'log.html', 'r', encoding='utf-8') as file:
            html_content = file.read()
        html_content = html_content.replace('{stream_url}', str(stream_url))

        nonce = csp_utils.generate_nonce()
        request.state.csp_nonce = nonce
        html_content = csp_utils.inject_nonce_into_html(html_content, nonce)

        return fastapi.responses.HTMLResponse(
            html_content,
            headers={
                'Cache-Control': 'no-cache, no-transform',
                'X-Accel-Buffering': 'no'
            })

    polling_interval = stream_utils.DEFAULT_POLL_INTERVAL
    # Original plain text streaming logic
    if request_id is not None:
        request_task = await requests_lib.get_request_async(
            request_id, fields=['request_id', 'schedule_type'])
        if request_task is None:
            print(f'No task with request ID {request_id}')
            raise fastapi.HTTPException(
                status_code=404, detail=f'Request {request_id!r} not found')
        # req.log_path is derived from request_id,
        # so it's ok to just grab the request_id in the above query.
        log_path_to_stream = request_task.log_path
        if request_task.schedule_type == requests_lib.ScheduleType.LONG:
            polling_interval = stream_utils.LONG_REQUEST_POLL_INTERVAL
        del request_task
    else:
        assert log_path is not None, (request_id, log_path)
        if log_path == constants.API_SERVER_LOGS:
            resolved_log_path = runtime_utils.expanduser_path(
                pathlib.Path(constants.API_SERVER_LOGS))
            if not resolved_log_path.exists():
                raise fastapi.HTTPException(
                    status_code=404,
                    detail='Server log file does not exist. The API server may '
                    'have been started with `--foreground` - check the '
                    'stdout of API server process, such as: '
                    '`kubectl logs -n api-server-namespace '
                    'api-server-pod-name`')
        else:
            # This should be a log path under ~/sky_logs.
            resolved_logs_directory = pathlib.Path(
                constants.SKY_LOGS_DIRECTORY).expanduser().resolve()
            resolved_log_path = resolved_logs_directory.joinpath(
                log_path).resolve()
            # Make sure the log path is under ~/sky_logs. We calculate the
            # common path to check if the log path is under ~/sky_logs.
            # This prevents path traversal using '..'
            if os.path.commonpath([resolved_log_path, resolved_logs_directory
                                  ]) != str(resolved_logs_directory):
                raise fastapi.HTTPException(
                    status_code=400,
                    detail=f'Unauthorized log path: {log_path!r}')
            elif not resolved_log_path.exists():
                raise fastapi.HTTPException(
                    status_code=404,
                    detail=f'Log path {log_path!r} does not exist')

        log_path_to_stream = resolved_log_path

    headers = {
        'Cache-Control': 'no-cache, no-transform',
        'X-Accel-Buffering': 'no',
        'Transfer-Encoding': 'chunked'
    }
    if request_id is not None:
        headers[server_constants.STREAM_REQUEST_HEADER] = (
            user_supplied_request_id
            if user_supplied_request_id else request_id)
    if download is not None:
        # Sanitize the filename to prevent header injection (CR/LF) and
        # path traversal (slashes, ..). Restrict to a conservative
        # ASCII set so we don't have to worry about UTF-8 truncation
        # landing mid-codepoint.
        safe_filename = re.sub(r'[^A-Za-z0-9._-]+', '_', download)[:200]
        if not safe_filename:
            safe_filename = 'download'
        if compress == 'gz' and not safe_filename.endswith('.gz'):
            safe_filename = f'{safe_filename}.gz'
        headers['Content-Disposition'] = (
            f'attachment; filename="{safe_filename}"')

    if request_id is not None:
        content = log_provider.get_log_provider().log_stream(
            request_id=request_id,
            log_path=log_path_to_stream,
            plain_logs=format == 'plain',
            tail=tail,
            follow=follow,
            polling_interval=polling_interval)
    else:
        content = stream_utils.log_streamer(request_id=None,
                                            log_path=log_path_to_stream,
                                            plain_logs=format == 'plain',
                                            tail=tail,
                                            follow=follow,
                                            polling_interval=polling_interval)

    media_type = 'text/plain'
    if compress == 'gz':
        # Gzip-stream the chunks. We do this as PAYLOAD (not transport)
        # encoding because the browser would decompress the latter
        # before saving — defeating the bandwidth/disk savings. The
        # downloaded file is a real .log.gz that double-clicks open
        # on macOS / extracts trivially with `gunzip` on Linux.
        media_type = 'application/gzip'
        out_content: Any = stream_utils.gzip_stream(content)
    else:
        out_content = content

    return fastapi.responses.StreamingResponse(
        content=out_content,
        media_type=media_type,
        headers=headers,
    )


@app.post('/api/cancel')
async def api_cancel(
    request: fastapi.Request,
    request_cancel_body: payloads.RequestCancelBody = fastapi.Depends(
        role_filter.force_caller_scope_cancel_body),
) -> None:
    """Cancels requests."""
    if request_cancel_body.fence_missing:
        if not loopback.is_trusted_local_request(request):
            peer = request.client.host if request.client else None
            logger.warning(
                f'Rejected api_cancel with fence_missing from {peer}: '
                'controller-only field set by a non-local caller.')
            raise fastapi.HTTPException(
                status_code=403,
                detail='Controller-only cancel fields are not accepted from '
                'remote clients.')
        if not request_cancel_body.request_ids:
            raise fastapi.HTTPException(
                status_code=400,
                detail='fence_missing requires non-empty request_ids.')
        auth_user = request.state.auth_user
        tombstone_user_id = (auth_user.id if auth_user is not None else
                             (request_cancel_body.user_id or
                              constants.SKYPILOT_SYSTEM_USER_ID))
        now = time.time()
        for rid in request_cancel_body.request_ids:
            if not _is_canonical_uuid4(rid):
                continue
            tombstone = requests_lib.Request(
                request_id=rid,
                name=(server_constants.REQUEST_NAME_PREFIX +
                      request_names.RequestName.CLUSTER_LAUNCH),
                entrypoint=execution.launch,
                request_body=payloads.RequestBody(),
                status=requests_lib.RequestStatus.CANCELLED,
                created_at=now,
                finished_at=now,
                schedule_type=requests_lib.ScheduleType.LONG,
                user_id=tombstone_user_id,
            )
            await requests_lib.create_if_not_exists_async(tombstone)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.API_CANCEL,
        request_body=request_cancel_body,
        func=requests_lib.kill_requests_with_prefix,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.get('/api/status', response_model=List[payloads.RequestPayload])
async def api_status(
    request: fastapi.Request,
    request_ids: Optional[List[str]] = fastapi.Query(
        None, description='Request ID prefixes to get status for.'),
    all_status: bool = fastapi.Query(
        False, description='Get finished requests as well.'),
    limit: Optional[int] = fastapi.Query(
        None, description='Number of requests to show.'),
    fields: Optional[List[str]] = fastapi.Query(
        None,
        description=('Fields to get. If None, get all fields except '
                     'return_value, error and request_body. Ignored if '
                     'request_ids is set.')),
    cluster_name: Optional[str] = fastapi.Query(
        None, description='Filter requests by cluster name.'),
) -> Union[List[payloads.RequestPayload], fastapi.Response]:
    """Gets the list of requests."""
    # `fields` is caller-supplied and ends up in the SQL column list. Reject an
    # unknown column here so the client gets a 400 instead of a 500 from the
    # query layer.
    try:
        requests_lib.validate_fields(fields)
    except ValueError as e:
        raise fastapi.HTTPException(status_code=400, detail=str(e)) from e
    # Scope to the caller so a non-admin only sees their own requests. None
    # (admin / no-auth) means unscoped, i.e. every user's requests.
    scope_user_id = role_filter.request_owner_scope(request)
    if request_ids is None:
        statuses = None
        if not all_status:
            statuses = requests_lib.RequestStatus.active_statuses()
        req_filter = requests_lib.RequestTaskFilter(
            status=statuses,
            cluster_names=[cluster_name] if cluster_name else None,
            user_id=scope_user_id,
            exclude_request_names=[
                server_constants.REQUEST_NAME_PREFIX + d.value
                for d in daemons.HIDDEN_REQUEST_NAMES
            ],
            limit=limit,
            fields=fields or requests_lib.DISPLAY_COLUMNS,
            sort=True,
        )
        content = await asyncio.to_thread(requests_lib.list_requests_json,
                                          req_filter)
        return fastapi.Response(content=content, media_type='application/json')
    else:
        matched_request_tasks = []
        for request_id in request_ids:
            request_tasks = await requests_lib.get_requests_async_with_prefix(
                request_id, requests_lib.DISPLAY_COLUMNS)
            if request_tasks is None:
                continue
            for request_task in request_tasks:
                # Drop requests the caller does not own (non-admin scope).
                if (scope_user_id is not None and
                        request_task.user_id != scope_user_id):
                    continue
                matched_request_tasks.append(request_task)
        # Encoding looks up each task's user in the DB.
        return await asyncio.to_thread(
            lambda: [task.readable_encode() for task in matched_request_tasks])


def _get_local_contexts(user: Optional[models.User]) -> List[str]:
    """Kubeconfig contexts that point at the API server's own cluster.

    Uses the same detection as the metrics federation routes, so the
    dashboard and the federation always agree on which contexts are
    local (their series are queried with cluster="" instead of a
    context name). Verdicts come from the detection cache, so a slow context
    never stalls it, but listing every workspace's contexts parses the
    kubeconfig: call it off the event loop. For a non-admin ``user``, only the
    contexts of the workspaces that user reads are returned.
    """
    # This worker does not get the executor's per-request config reload; the
    # federation reloads on every refresh, so match it.
    common.refresh_workspace_state_for_sync_handler()
    local_contexts, _ = metrics_utils.split_local_remote_contexts(
        core.get_every_workspace_contexts())
    if user is None or permission.is_admin(user.id):
        return local_contexts
    workspaces = list(workspaces_core.workspaces_for_user(user.id))
    readable = (visibility.visible_for_workspaces(workspaces, 'kubernetes') |
                visibility.visible_for_workspaces(workspaces, 'ssh'))
    return [c for c in local_contexts if c in readable]


def _get_context_display_names(user: Optional[models.User]) -> Dict[str, str]:
    """Display names of Kubernetes contexts, keyed by context name.

    For a non-admin ``user``, only the contexts of the workspaces that user
    reads are returned, so a display name never reveals a context the caller
    cannot see.
    """
    display_names = kubernetes_utils.get_context_display_names()
    if not display_names or user is None or permission.is_admin(user.id):
        return display_names
    # This worker does not get the executor's per-request config reload.
    common.refresh_workspace_state_for_sync_handler()
    workspaces = list(workspaces_core.workspaces_for_user(user.id))
    readable = visibility.visible_for_workspaces(workspaces, 'kubernetes')
    return {
        context: display_name
        for context, display_name in display_names.items()
        if context in readable
    }


@app.get('/kubernetes/allowed_nodes')
async def kubernetes_allowed_nodes(k8s_context: str) -> Dict[str, Any]:
    """Whether a K8s context's node list is filtered by ``allowed_nodes``.

    Drives the infra-page hint that tells users the node list for this
    context is filtered by an ``allowed_nodes`` config — so a node they
    expect to see but is missing isn't mistaken for a bug. Reads the loaded
    config directly (a cheap in-memory lookup with the same context-override
    resolution the provisioner uses), so it runs in the event loop without
    the request-id machinery.

    Fails closed: any error resolving the config yields ``configured: False``
    so the dashboard never shows a misleading banner.
    """
    try:
        allowed_nodes = kubernetes_utils.get_allowed_nodes_config(
            context=k8s_context)
    except Exception:  # pylint: disable=broad-except
        logger.debug('Failed to resolve allowed_nodes for context %r',
                     k8s_context,
                     exc_info=True)
        return {'configured': False}
    return {'configured': bool(allowed_nodes)}


@app.get('/dashboard_config')
async def dashboard_config(request: fastapi.Request) -> Dict[str, Any]:
    """Returns admin-configured dashboard settings consumed by the UI.

    Exposes the optional `external_links` entries: `regex` entries that
    the dashboard matches against streamed logs, and `url` template
    entries that the dashboard resolves against cluster/job metadata to
    render labeled external links on cluster and job detail pages. Each
    entry may carry an optional `scope` (a subset of
    schemas.DASHBOARD_EXTERNAL_LINK_SCOPES) restricting which pages
    render the link; entries without a scope appear on all pages. Also
    exposes `local_contexts` (contexts pointing at the API server's own
    cluster); the field is omitted when detection raises, so the
    dashboard keeps its last known list (or its ['in-cluster'] default
    on first load) instead of treating an error as "no local contexts".
    """
    external_links = skypilot_config.get_nested(('dashboard', 'external_links'),
                                                [])
    sanitized: List[Dict[str, Any]] = []
    if isinstance(external_links, list):
        for entry in external_links:
            if not isinstance(entry, dict):
                continue
            label = entry.get('label')
            if not isinstance(label, str):
                continue
            sanitized_entry: Optional[Dict[str, Any]] = None
            regex = entry.get('regex')
            url = entry.get('url')
            if isinstance(regex, str):
                sanitized_entry = {'label': label, 'regex': regex}
            elif isinstance(url, str):
                sanitized_entry = {'label': label, 'url': url}
            if sanitized_entry is None:
                continue
            # Optional page scope; only known values are passed through so
            # the dashboard never sees an unrecognized scope.
            scope = entry.get('scope')
            if isinstance(scope, list):
                valid_scope = [
                    s for s in scope
                    if s in schemas.DASHBOARD_EXTERNAL_LINK_SCOPES
                ]
                if valid_scope:
                    sanitized_entry['scope'] = valid_scope
            sanitized.append(sanitized_entry)
    dashboard_settings: Dict[str, Any] = {'external_links': sanitized}
    try:
        # Labels for Kubernetes contexts, keyed by context name. Omitted when
        # none is configured, or when they cannot be determined.
        context_display_names = await asyncio.to_thread(
            _get_context_display_names, request.state.auth_user)
        if context_display_names:
            dashboard_settings['context_display_names'] = context_display_names
    except Exception as e:  # pylint: disable=broad-except
        logger.warning('Failed to determine Kubernetes context display names '
                       f'for the dashboard: {common_utils.format_exception(e)}')
    try:
        # May probe each uncached context once (blocking k8s API calls);
        # keep it off the event loop. Failures must not break the rest of
        # the dashboard config.
        dashboard_settings['local_contexts'] = await asyncio.to_thread(
            _get_local_contexts, request.state.auth_user)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning('Failed to determine local Kubernetes contexts for '
                       f'the dashboard: {common_utils.format_exception(e)}')
    return dashboard_settings


@app.get('/api/plugins')
async def list_plugins() -> Dict[str, List[Dict[str, Any]]]:
    """Return metadata about loaded backend plugins."""
    plugin_infos = []
    for plugin_info in plugins.get_plugins():
        if plugin_info.hidden_from_display:
            continue
        info = {
            'js_extension_path': plugin_info.js_extension_path,
            'requires_early_init': plugin_info.requires_early_init,
        }
        for attr in ('name', 'version', 'commit'):
            value = getattr(plugin_info, attr, None)
            if value is not None:
                info[attr] = value
        plugin_infos.append(info)
    return {'plugins': plugin_infos}


@app.get(
    '/api/health',
    # response_model_exclude_unset omits unset fields
    # in the response JSON.
    response_model_exclude_unset=True)
async def health(request: fastapi.Request,
                 response: fastapi.Response) -> responses.APIHealthResponse:
    """Checks the health of the API server.

    Returns:
        responses.APIHealthResponse: The health response.
    """
    response.headers.append('Link',
                            api_reference_urls.catalog_link('/api/health'))
    user = request.state.auth_user
    server_status = common.ApiServerStatus.HEALTHY
    if getattr(request.state, 'anonymous_user', False):
        # API server authentication is enabled, but the request is not
        # authenticated. We still have to serve the request because the
        # /api/health endpoint has two different usage:
        # 1. For health check from `api start` and external ochestration
        #    tools (k8s), which does not require authentication and user info.
        # 2. Return server info to client and hint client to login if required.
        # Separating these two usage to different APIs will break backward
        # compatibility for existing ochestration solutions (e.g. helm chart).
        # So we serve these two usages in a backward compatible manner below.
        client_version = versions.get_remote_api_version()
        # - For Client with API version >= 14, we return 200 response with
        #   status=NEEDS_AUTH, new client will handle the login process.
        # - For health check from `sky api start`, the client code always uses
        #   the same API version with the server, thus there is no compatibility
        #   issue.
        server_status = common.ApiServerStatus.NEEDS_AUTH
        if client_version is None:
            # - For health check from ochestration tools (e.g. k8s), we also
            #   return 200 with status=NEEDS_AUTH, which passes HTTP probe
            #   check.
            # - There is no harm when an malicious client calls /api/health
            #   without authentication since no sensitive information is
            #   returned.
            return responses.APIHealthResponse(
                status=common.ApiServerStatus.HEALTHY,)
        # TODO(aylei): remove this after min_compatible_api_version >= 14.
        if client_version < 14:
            # For Client with API version < 14, the NEEDS_AUTH status is not
            # honored. Return 401 to trigger the login process.
            raise fastapi.HTTPException(status_code=401,
                                        detail='Authentication required')

    logger.debug(f'Health endpoint: request.state.auth_user = {user}')

    # Get latest version from cache (returns None for dev versions
    # or if not available)
    latest_version = version_check.get_latest_version_for_current()

    return responses.APIHealthResponse(
        status=server_status,
        # Kept for backward compatibility, clients before 0.11.0 will read this
        # field to check compatibility and hint the user to upgrade the CLI.
        # TODO(aylei): remove this field after 0.13.0
        api_version=str(server_constants.API_VERSION),
        version=sky.__version__,
        version_on_disk=common.get_skypilot_version_on_disk(),
        commit=sky.__commit__,
        # Whether basic auth on api server is enabled
        basic_auth_enabled=os.environ.get(constants.ENV_VAR_ENABLE_BASIC_AUTH,
                                          'false').lower() == 'true',
        user=user if user is not None else None,
        # Whether service account token is enabled
        service_account_token_enabled=(os.environ.get(
            constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS,
            'false').lower() == 'true'),
        # Whether basic auth on ingress is enabled
        ingress_basic_auth_enabled=os.environ.get(
            constants.SKYPILOT_INGRESS_BASIC_AUTH_ENABLED,
            'false').lower() == 'true',
        # Whether external proxy auth is enabled (from server.yaml config)
        external_proxy_auth_enabled=server_config.load_external_proxy_config().
        enabled,
        # Latest version info (if available and newer than current)
        latest_version=latest_version,
        # Whether telemetry/usage collection is enabled
        telemetry_enabled=not env_options.Options.DISABLE_LOGGING.get(),
        # Whether GET /workspaces/config is restricted to admins (so the
        # dashboard can hide the config UI for non-admins when enabled)
        restrict_config_to_admins=rbac.restrict_config_to_admins(),
        sync_call_max_limit=executor.get_sync_call_max_limit(),
    )


SSHMessageType = websocket_utils.SSHMessageType


def _get_cluster_records_for_ssh(
        cluster_name: str) -> List[responses.StatusResponse]:
    """Looks up a cluster for SSH, reloading the workspace config on a miss.

    core.status only returns clusters in the workspaces this process knows
    about, and this process does not reload the workspace config per request,
    so a cluster in a workspace created since the last reload is missing.
    """
    # Use summary_response=True to skip expensive DB columns (owner, metadata,
    # last_creation_yaml) and cluster event queries that are unnecessary for
    # simple cluster validation. This keeps per-call overhead low enough to
    # handle 20+ concurrent WebSocket SSH connections without timeout.
    # core.status runs as the server user, which can read every workspace;
    # _check_ssh_proxy_ws_permission checks the caller's access first.
    records = core.status(cluster_name, all_users=True, summary_response=True)
    if records:
        return records
    common.refresh_workspace_state_for_sync_handler()
    return core.status(cluster_name, all_users=True, summary_response=True)


async def _get_cluster_and_validate(
    cluster_name: str,
    cloud_type: Type[clouds.Cloud],
) -> 'backends.CloudVmRayResourceHandle':
    """Fetch cluster status and validate it's UP and correct cloud type."""
    # Run the lookup in another thread to avoid blocking the event loop.
    with ThreadPoolExecutor(max_workers=1) as thread_pool_executor:
        cluster_records = await context_utils.to_thread_with_executor(
            thread_pool_executor, _get_cluster_records_for_ssh, cluster_name)

    if not cluster_records:
        raise fastapi.HTTPException(status_code=404,
                                    detail=f'Cluster {cluster_name} not found')
    cluster_record = cluster_records[0]

    if cluster_record['status'] not in (status_lib.ClusterStatus.INIT,
                                        status_lib.ClusterStatus.UP,
                                        status_lib.ClusterStatus.AUTOSTOPPING):
        raise fastapi.HTTPException(
            status_code=400, detail=f'Cluster {cluster_name} is not running')

    handle: Optional['backends.CloudVmRayResourceHandle'] = cluster_record[
        'handle']
    assert handle is not None, 'Cluster handle is None'
    if not isinstance(handle.launched_resources.cloud, cloud_type):
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Cluster {cluster_name} is not a {str(cloud_type())} '
            'cluster. Use ssh to connect to the cluster instead.')

    return handle


async def _close_ssh_proxy_ws(websocket: fastapi.WebSocket, cluster_name: str,
                              detail: str) -> None:
    """Closes an already-accepted SSH proxy websocket with the error detail.

    The websocket is accepted before the checks run, so a raised HTTPException
    cannot be turned into an HTTP response: Starlette would emit
    ``websocket.http.response.start``, which uvicorn rejects with a
    ``RuntimeError``. On a websocket connection that error is unhandled and
    surfaces as an ``Exception in ASGI application`` traceback in the server
    logs, and the connection is dropped abnormally rather than closed
    cleanly. This is easy to trigger, e.g. a client repeatedly reconnecting
    to a deleted cluster spams the logs with tracebacks. Instead, close the
    websocket with the error detail as the close reason.
    """
    logger.info(f'Closing SSH proxy websocket for cluster '
                f'{cluster_name}: {detail}')
    # 1008 (policy violation) signals the client that the connection
    # cannot proceed; the reason carries the human-readable detail. A
    # websocket close frame payload is capped at 125 bytes (RFC 6455) and
    # 2 bytes go to the status code, so truncate the reason to 123 bytes
    # to avoid a serialization error on long details (e.g. long cluster
    # names) that would itself surface as the same unhandled RuntimeError.
    reason = detail.encode('utf-8')[:123].decode('utf-8', 'ignore')
    await websocket.close(code=1008, reason=reason)


async def _check_ssh_proxy_ws_permission(websocket: fastapi.WebSocket,
                                         cluster_name: str) -> bool:
    """Checks write access to the cluster's own workspace; closes if denied.

    Must run before anything else acts on the cluster, including the SSH
    redirect hook. A missing auth_user (loopback / local CLI) is trusted.
    Returns False if the websocket was closed.
    """
    auth_user = getattr(websocket.state, 'auth_user', None)
    if auth_user is None:
        return True
    try:
        await context_utils.to_thread_with_executor(
            None, workspaces_core.check_cluster_write_permission, auth_user,
            cluster_name)
    except exceptions.PermissionDeniedError as e:
        await _close_ssh_proxy_ws(websocket, cluster_name, str(e))
        return False
    return True


async def _validate_cluster_for_ssh_proxy_ws(
    websocket: fastapi.WebSocket,
    cluster_name: str,
    cloud_type: Type[clouds.Cloud],
) -> Optional['backends.CloudVmRayResourceHandle']:
    """Validate the cluster for an already-accepted SSH proxy websocket.

    Callers must run ``_check_ssh_proxy_ws_permission`` first. On a lookup
    or validation error, closes the websocket (see ``_close_ssh_proxy_ws``)
    and returns None so the caller can bail out cleanly.
    """
    try:
        return await _get_cluster_and_validate(cluster_name, cloud_type)
    except fastapi.HTTPException as e:
        await _close_ssh_proxy_ws(websocket, cluster_name, str(e.detail))
        return None


@app.websocket('/kubernetes-pod-ssh-proxy')
async def kubernetes_pod_ssh_proxy(websocket: fastapi.WebSocket,
                                   cluster_name: str,
                                   client_version: Optional[int] = None,
                                   no_redirect: Optional[int] = None) -> None:
    """Proxies SSH to the Kubernetes pod with websocket."""
    await websocket.accept()
    logger.info(f'WebSocket connection accepted for cluster: {cluster_name}')

    timestamps_supported = client_version is not None and client_version > 21
    logger.info(f'Websocket timestamps supported: {timestamps_supported}, \
        client_version = {client_version}')

    if not await _check_ssh_proxy_ws_permission(websocket, cluster_name):
        return

    # Check if there is a hook wants to redirect this connection.
    if (no_redirect != 1 and websocket_utils.ssh_redirect_hook is not None and
            client_version is not None and client_version >=
            server_constants.MIN_SSH_REDIRECT_PROTOCOL_VERSION):
        try:
            redirect_info = await websocket_utils.ssh_redirect_hook(
                websocket, cluster_name)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'SSH redirect hook failed for {cluster_name}: {e}')
            redirect_info = None
        if redirect_info is not None:
            frame = (struct.pack('!B', SSHMessageType.REDIRECT) +
                     json.dumps(redirect_info).encode())
            await websocket.send_bytes(frame)
            await websocket.close()
            # Counted before returning: this session is handed off, so none of
            # the SSH metrics below will ever see it. Without this label an
            # all-redirected deployment is indistinguishable from one where
            # nobody SSHes at all.
            metrics_utils.SKY_APISERVER_SSH_SESSIONS_TOTAL.labels(
                path=websocket_utils.SSH_PATH_REDIRECTED).inc()
            return

    handle = await _validate_cluster_for_ssh_proxy_ws(websocket, cluster_name,
                                                      clouds.Kubernetes)
    if handle is None:
        return

    # Under hostNetwork the pod's sshd binds a probed port (not 22,
    # which is owned by the K8s node's own sshd). head_ssh_port flows
    # from InstanceInfo.ssh_port through cached_external_ssh_ports.
    head_ssh_port = handle.head_ssh_port or 22
    kubectl_cmd = handle.get_command_runners()[0].port_forward_command(
        port_forward=[(None, head_ssh_port)])
    # Must not fork. Beyond the stall `spawn_without_fork` documents, a child
    # forked from this process runs `PyOS_AfterFork_Child`, which tears down
    # inherited Python objects; if any sqlite3 statement is among them, its
    # destructor calls `sqlite3_free -> pthread_mutex_lock` on the sqlite3
    # static allocator mutex. That mutex was held by another parent thread at
    # the fork moment (aiosqlite worker), and the child has only one thread,
    # so nobody releases it. The child then deadlocks before execv and leaks
    # every fd it inherited, including each `.<request>.lock` flock.
    loop = asyncio.get_running_loop()
    proc = await asyncio_utils.spawn_without_fork(kubectl_cmd)
    logger.info(f'Started kubectl port-forward with command: {kubectl_cmd}')
    assert proc.stdout is not None

    # Watch kubectl's stdout without handing its fd to the event loop.
    #
    # `loop.connect_read_pipe(..., proc.stdout)` must not be used here: it
    # gives the loop an object that owns the fd. Under uvloop the pipe
    # transport then closes the fd twice on the same number when it is torn
    # down: once through libuv (`uv_close`) and once through
    # `proc.stdout.close()`; whichever runs second gets EBADF, which is
    # swallowed. The order depends on whether the transport is closed
    # explicitly or collected by the cyclic GC. CPython releases the GIL
    # around its close(), so any other thread that allocates an fd in that
    # window (a DB connection, a /proc read, a socket) gets the freed number
    # and has it closed under it.
    # NonOwningPipeReader only watches the fd; `proc.stdout` stays its single
    # owner and is closed exactly once in the `finally` below.
    stdout_reader = asyncio_utils.NonOwningPipeReader(loop,
                                                      proc.stdout.fileno())
    conn_gauge = metrics_utils.SKY_APISERVER_WEBSOCKET_CONNECTIONS.labels(
        pid=os.getpid())
    proxying = False
    stdout_eof = False
    ssh_failed = False
    try:
        stdout_reader.start()
        # Wait for port-forward to be ready and get the local port
        local_port = None
        while True:
            stdout_line = await stdout_reader.readline()
            if not stdout_line:
                # kubectl closed its stdout, i.e. it exited (or is exiting)
                # before the port-forward came up, e.g. the pod is gone. The
                # `finally` below reaps it.
                stdout_eof = True
                await websocket.close()
                return
            decoded_line = stdout_line.decode()
            logger.info(f'kubectl port-forward stdout: {decoded_line}')
            if 'Forwarding from 127.0.0.1' in decoded_line:
                port_str = decoded_line.split(':')[-1]
                local_port = int(port_str.replace(' -> ', ':').split(':')[0])
                break
        # Nothing consumes kubectl's stdout during the session. The little it
        # prints ("Handling connection for <port>") stays in the kernel pipe
        # buffer and is drained for logging when the session ends.
        stdout_reader.stop()

        logger.info(f'Starting port-forward to local port: {local_port}')
        proxying = True
        conn_gauge.inc()
        metrics_utils.SKY_APISERVER_SSH_SESSIONS_TOTAL.labels(
            path=websocket_utils.SSH_PATH_PORT_FORWARD).inc()
        # Connect to the local port
        reader, writer = await asyncio.open_connection('127.0.0.1', local_port)

        async def write_and_drain(data: bytes) -> None:
            writer.write(data)
            await writer.drain()

        async def close_writer() -> None:
            writer.close()

        ssh_failed = await websocket_utils.run_websocket_proxy(
            websocket,
            read_from_backend=lambda: reader.read(1024),
            write_to_backend=write_and_drain,
            close_backend=close_writer,
            timestamps_supported=timestamps_supported,
            path=websocket_utils.SSH_PATH_PORT_FORWARD,
        )
    finally:
        if proxying:
            conn_gauge.dec()
        # Unregister the fd from the loop before anything closes it.
        stdout_reader.stop()
        exited_on_its_own = False
        try:
            # poll() reaps the child if it already exited on its own (before
            # the port-forward came up, or under an active session).
            exited_on_its_own = proc.poll() is not None
            if exited_on_its_own and proxying:
                leftover = stdout_reader.drain()
                logger.error('kubectl port-forward exited before the ssh '
                             'websocket connection was closed. Remaining '
                             f'output: {leftover!r}')
            if not exited_on_its_own:
                logger.info('Terminating kubectl port-forward process')
                proc.terminate()
                # Reap the kubectl child. `asyncio.create_subprocess_exec`
                # had this handled by asyncio's child watcher;
                # `subprocess.Popen` is outside that watcher so we must
                # wait() ourselves or leave a zombie.
                try:
                    waiter = loop.run_in_executor(None, proc.wait)
                    await asyncio.wait_for(waiter, timeout=5)
                except asyncio.TimeoutError:
                    logger.warning('kubectl did not exit 5s after SIGTERM; '
                                   'sending SIGKILL.')
                    proc.kill()
                    await loop.run_in_executor(None, proc.wait)
        finally:
            # The one and only close of the stdout pipe fd. Unconditional, so
            # a cancellation or an executor error while waiting for kubectl
            # cannot skip it.
            proc.stdout.close()
        if exited_on_its_own or stdout_eof:
            reason = 'KubectlPortForwardExit'
        elif ssh_failed:
            reason = 'SSHToPodDisconnected'
        else:
            reason = 'ClientClosed'
        metrics_utils.SKY_APISERVER_WEBSOCKET_CLOSED_TOTAL.labels(
            pid=os.getpid(), reason=reason).inc()


def _build_slurm_job_ssh_command(
    provider_config: Dict[str, Any],
    job_id: str,
    target_node: str,
    cluster_name_on_cloud: str,
    is_container_image: bool,
) -> str:
    login_node_user = provider_config['ssh']['user']
    slurm_user = provider_config.get('slurm_user')
    sshd_user = slurm_user if slurm_user is not None else login_node_user
    if is_container_image:
        sshd_user = 'root'
    command = slurm_utils.srun_sshd_command(
        job_id,
        target_node,
        sshd_user,
        cluster_name_on_cloud,
        is_container_image,
    )
    if slurm_user is not None:
        command = command_runner.wrap_command_as_user(
            shlex.split(command),
            slurm_user,
            use_sudo=login_node_user != 'root')
    return command


@app.websocket('/slurm-job-ssh-proxy')
async def slurm_job_ssh_proxy(websocket: fastapi.WebSocket,
                              cluster_name: str,
                              worker: int = 0,
                              client_version: Optional[int] = None) -> None:
    """Proxies SSH to the Slurm job via sshd inside srun."""
    await websocket.accept()
    logger.info(f'WebSocket connection accepted for cluster: '
                f'{cluster_name}')

    timestamps_supported = client_version is not None and client_version > 21
    logger.info(f'Websocket timestamps supported: {timestamps_supported}, \
        client_version = {client_version}')

    if not await _check_ssh_proxy_ws_permission(websocket, cluster_name):
        return
    handle = await _validate_cluster_for_ssh_proxy_ws(websocket, cluster_name,
                                                      clouds.Slurm)
    if handle is None:
        return

    assert handle.cached_cluster_info is not None, 'Cached cluster info is None'
    provider_config = handle.cached_cluster_info.provider_config
    assert provider_config is not None, 'Provider config is None'
    login_node_ssh_config = provider_config['ssh']
    login_node_host = login_node_ssh_config['hostname']
    login_node_port = int(login_node_ssh_config['port'])
    login_node_user = login_node_ssh_config['user']
    login_node_key = login_node_ssh_config.get('private_key', None)
    login_node_proxy_command = login_node_ssh_config.get('proxycommand', None)
    login_node_proxy_jump = login_node_ssh_config.get('proxyjump', None)

    login_node_runner = command_runner.SSHCommandRunner(
        (login_node_host, login_node_port),
        login_node_user,
        login_node_key,
        ssh_proxy_command=login_node_proxy_command,
        ssh_proxy_jump=login_node_proxy_jump,
    )

    ssh_cmd = login_node_runner.ssh_base_command(
        ssh_mode=command_runner.SshMode.NON_INTERACTIVE,
        port_forward=None,
        connect_timeout=None)

    # There can only be one InstanceInfo per instance_id.
    head_instance = handle.cached_cluster_info.get_head_instance()
    assert head_instance is not None, 'Head instance is None'
    job_id = head_instance.tags['job_id']

    # Instances are ordered: head first, then workers
    instances = handle.cached_cluster_info.instances
    node_hostnames = [inst[0].tags['node'] for inst in instances.values()]
    if worker >= len(node_hostnames):
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Worker index {worker} out of range. '
            f'Cluster has {len(node_hostnames)} nodes.')
    target_node = node_hostnames[worker]

    # Run sshd inside the Slurm job "container" via srun, such that it inherits
    # the resource constraints of the Slurm job.
    is_container_image = handle.launched_resources.extract_docker_image(
    ) is not None
    ssh_cmd += [
        shlex.quote(
            _build_slurm_job_ssh_command(
                provider_config,
                job_id,
                target_node,
                handle.cluster_name_on_cloud,
                is_container_image,
            ))
    ]

    loop = asyncio.get_running_loop()
    # `/bin/sh -c` is what `asyncio.create_subprocess_shell` would run, minus
    # the forking spawn that call carries under uvloop.
    proc = await asyncio_utils.spawn_without_fork(
        ['/bin/sh', '-c', ' '.join(ssh_cmd)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,  # Capture stderr separately for logging
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    # Drive the three pipes without handing their fds to the loop; `proc`
    # stays their single owner and closes each exactly once in the `finally`.
    stdin = asyncio_utils.NonOwningPipeWriter(loop, proc.stdin.fileno())
    stdout = asyncio_utils.NonOwningPipeReader(loop, proc.stdout.fileno())
    stderr = asyncio_utils.NonOwningPipeReader(loop, proc.stderr.fileno())
    stdin.start()
    stdout.start()
    stderr.start()

    async def log_stderr():
        while True:
            line = await stderr.readline()
            if not line:
                break
            logger.debug(f'srun stderr: {line.decode().rstrip()}')

    # Drain stderr for the life of the session, not only under SKYPILOT_DEBUG:
    # the reader empties the OS pipe as soon as srun writes, so an unconsumed
    # stderr grows the buffer it feeds instead of filling the pipe. `logger`
    # drops the lines itself when debug logging is off.
    stderr_task = asyncio.create_task(log_stderr())
    conn_gauge = metrics_utils.SKY_APISERVER_WEBSOCKET_CONNECTIONS.labels(
        pid=os.getpid())
    ssh_failed = False
    try:
        conn_gauge.inc()
        metrics_utils.SKY_APISERVER_SSH_SESSIONS_TOTAL.labels(
            path=websocket_utils.SSH_PATH_SLURM).inc()

        async def write_and_drain(data: bytes) -> None:
            await stdin.write(data)

        async def close_stdin() -> None:
            # Stop watching, then close the fd through its owner: srun reads
            # EOF on stdin and shuts the session down.
            stdin.close()
            assert proc.stdin is not None
            proc.stdin.close()

        ssh_failed = await websocket_utils.run_websocket_proxy(
            websocket,
            read_from_backend=lambda: stdout.read(4096),
            write_to_backend=write_and_drain,
            close_backend=close_stdin,
            timestamps_supported=timestamps_supported,
            # srun's stdio, not a port-forward: keep the two out of one
            # histogram, their latency profiles have nothing in common.
            path=websocket_utils.SSH_PATH_SLURM,
        )

    finally:
        # Nothing in this block may `await`: a cancellation delivered into one
        # skips every statement after it, and this is the only code that takes
        # the loop's watchers off the srun pipes before their owner closes
        # them. A watcher left on a closed fd fires for whatever the kernel
        # hands out next. `test_slurm_ssh_proxy_teardown_does_not_await`
        # enforces this.
        conn_gauge.dec()
        logger.info('Terminating srun process')
        # `subprocess.Popen.terminate()` is a no-op on a process that has
        # already been reaped rather than raising ProcessLookupError, so ask
        # for the exit status directly.
        srun_exited = proc.poll() is not None
        if not srun_exited:
            proc.terminate()
        stderr_task.cancel()
        # Reads the fd, so it has to run before the owner closes it below.
        leftover = stdout.drain() if srun_exited else b''

        # Every watcher has to come off its fd before the object that owns the
        # fd closes it.
        stdin.close()
        stdout.stop()
        stderr.stop()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        # `subprocess.Popen` is outside asyncio's child watcher, so nothing
        # else would ever wait() on srun.
        loop.run_in_executor(None, _reap_srun, proc)

        if srun_exited:
            logger.error('srun process exited with returncode '
                         f'{proc.returncode} before the ssh websocket '
                         'connection was closed; its stderr is in the debug '
                         f'log. Remaining output: {str(leftover)}')
            reason = 'SrunProcessExit'
        elif ssh_failed:
            reason = 'SSHToSlurmJobDisconnected'
        else:
            reason = 'ClientClosed'
        # Counted once per session. The early-exit branch used to increment
        # here as well as on its own, so one failed session reported two
        # closures.
        metrics_utils.SKY_APISERVER_WEBSOCKET_CLOSED_TOTAL.labels(
            pid=os.getpid(), reason=reason).inc()


@app.websocket('/ssh-interactive-auth')
async def ssh_interactive_auth(websocket: fastapi.WebSocket,
                               session_id: str) -> None:
    """Proxies PTY for SSH interactive authentication via websocket.

    This endpoint receives a PTY file descriptor from a worker process
    and bridges it bidirectionally with a websocket connection, allowing
    the client to handle interactive SSH authentication (e.g., 2FA).

    Detects auth completion by monitoring terminal echo state and data flow.
    """
    await websocket.accept()
    logger.info(f'WebSocket connection accepted for SSH auth session: '
                f'{session_id}')

    loop = asyncio.get_running_loop()

    # Connect to worker process to receive PTY file descriptor
    fd_socket_path = interactive_utils.get_pty_socket_path(session_id)
    fd_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    master_fd = -1
    try:
        # Connect to worker's FD-passing socket
        await loop.sock_connect(fd_sock, fd_socket_path)
        master_fd = await loop.run_in_executor(None, interactive_utils.recv_fd,
                                               fd_sock)
        logger.debug(f'Received PTY master fd {master_fd} for session '
                     f'{session_id}')

        # Bridge PTY ↔ websocket bidirectionally
        async def websocket_to_pty():
            """Forward websocket messages to PTY."""
            try:
                async for message in websocket.iter_bytes():
                    await loop.run_in_executor(None, os.write, master_fd,
                                               message)
            except fastapi.WebSocketDisconnect:
                logger.debug(f'WebSocket disconnected for session {session_id}')
            except asyncio.CancelledError:
                pass
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Error in websocket_to_pty: {e}')

        async def pty_to_websocket():
            """Forward PTY output to websocket and detect auth completion.

            Detects auth completion by monitoring terminal echo state.
            Echo is disabled during password prompts and enabled after
            successful authentication. Auth is considered complete when
            echo has been enabled for a sustained period (1s).
            """
            try:
                while True:
                    try:
                        data = await loop.run_in_executor(
                            None, os.read, master_fd, 4096)
                    except OSError as e:
                        logger.error(f'PTY read error (likely closed): {e}')
                        break

                    if not data:
                        break

                    await websocket.send_bytes(data)
            except asyncio.CancelledError:
                pass
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Error in pty_to_websocket: {e}')
            finally:
                try:
                    await websocket.close()
                except Exception:  # pylint: disable=broad-except
                    pass

        await asyncio.gather(websocket_to_pty(), pty_to_websocket())

    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Error in SSH interactive auth websocket: {e}')
        raise
    finally:
        # Clean up
        if master_fd >= 0:
            try:
                os.close(master_fd)
            except OSError:
                pass
        fd_sock.close()
        logger.debug(f'SSH interactive auth session {session_id} completed')


@app.get('/all_contexts')
async def all_contexts(request: fastapi.Request) -> None:
    """Gets the Kubernetes and SSH node pool contexts the caller can read."""

    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.ALL_CONTEXTS,
        request_body=payloads.RequestBody(),
        # Without an authenticated user nothing is scoped.
        func=(core.get_all_contexts if request.state.auth_user is None else
              core.get_workspace_contexts),
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@app.post('/debug/dump_create')
async def create_debug_dump(
        request: fastapi.Request,
        create_debug_dump_body: payloads.CreateDebugDumpBody) -> None:
    """Starts a debug dump."""

    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.CREATE_DEBUG_DUMP,
        request_body=create_debug_dump_body,
        func=core.create_debug_dump,
        schedule_type=requests_lib.ScheduleType.LONG,
        auth_user=request.state.auth_user,
    )


@app.get('/debug/dump_download/{dump_filename}')
async def download_debug_dump(
        dump_filename: str) -> fastapi.responses.FileResponse:
    """Download a debug dump file.

    The dump file is automatically deleted after the download completes.
    """
    dump_dir = pathlib.Path(debug_utils.DEBUG_DUMP_DIR).expanduser()
    dump_path = dump_dir / dump_filename

    # Security: check path traversal before existence to avoid
    # leaking whether arbitrary files exist on the filesystem.
    try:
        dump_path.resolve().relative_to(dump_dir.resolve())
    except ValueError as path_err:
        raise fastapi.HTTPException(status_code=403,
                                    detail='Invalid path') from path_err

    if not dump_path.exists():
        raise fastapi.HTTPException(status_code=404,
                                    detail='Debug dump not found')

    # Delete the dump file after download completes
    return fastapi.responses.FileResponse(
        path=dump_path,
        filename=dump_filename,
        media_type='application/zip',
        background=starlette.background.BackgroundTask(dump_path.unlink,
                                                       missing_ok=True),
    )


# === Internal APIs ===
def _completion_workspaces_filter(
        auth_user: Optional[models.User]) -> Optional[Set[str]]:
    """Workspaces whose names `sky status` / `sky volumes ls` would show.

    None (no authenticated user) means every workspace.
    """
    if auth_user is None:
        return None
    # Read-only visibility comes from the workspace config, which this
    # process does not reload per request.
    common.refresh_workspace_state_for_sync_handler()
    workspaces = set(
        skypilot_config.get_nested(('workspaces',), default_value={}))
    workspaces.add(constants.SKYPILOT_DEFAULT_WORKSPACE)
    return permission.permission_service.get_accessible_workspace_names(
        auth_user.id,
        workspaces,
        action=workspace_constants.WORKSPACE_ACTION_READ)


def _readable_cluster_names_start_with(auth_user: Optional[models.User],
                                       incomplete: str) -> List[str]:
    """Cluster names to complete: only those `sky status -u` would show."""
    return global_user_state.get_cluster_names_start_with(
        incomplete, workspaces_filter=_completion_workspaces_filter(auth_user))


@app.get('/api/completion/cluster_name')
async def complete_cluster_name(request: fastapi.Request,
                                incomplete: str) -> List[str]:
    return await asyncio.to_thread(_readable_cluster_names_start_with,
                                   request.state.auth_user, incomplete)


@app.get('/api/completion/storage_name')
async def complete_storage_name(request: fastapi.Request,
                                incomplete: str) -> List[str]:
    # Completion is a listing: it shows only what `sky storage ls` would.
    # Without an authenticated user the server has no identity to scope to
    # (a single-user server, or auth terminated upstream), as for
    # `role_filter.request_owner_scope`.
    auth_user = request.state.auth_user

    def _complete() -> List[str]:
        workspaces_filter = None
        if auth_user is not None:
            # This process does not get the executor's per-request config
            # reload; without it a workspace created after boot is missing.
            common.refresh_workspace_state_for_sync_handler()
            workspaces_filter = (
                workspaces_core.readable_workspace_names_for_user(auth_user.id))
        return global_user_state.get_storage_names_start_with(
            incomplete, workspaces_filter)

    return await asyncio.to_thread(_complete)


def _readable_volume_names_start_with(auth_user: Optional[models.User],
                                      incomplete: str) -> List[str]:
    """Volume names to complete: only those `sky volumes ls` would show."""
    return global_user_state.get_volume_names_start_with(
        incomplete, workspaces_filter=_completion_workspaces_filter(auth_user))


@app.get('/api/completion/volume_name')
async def complete_volume_name(request: fastapi.Request,
                               incomplete: str) -> List[str]:
    return await asyncio.to_thread(_readable_volume_names_start_with,
                                   request.state.auth_user, incomplete)


@app.get('/api/completion/api_request')
async def complete_api_request(request: fastapi.Request,
                               incomplete: str) -> List[str]:
    scope_user_id = role_filter.request_owner_scope(request)
    if scope_user_id is None:
        return await requests_lib.get_api_request_ids_start_with(incomplete)
    # Non-admin: complete only the caller's own request IDs. Fetch their recent
    # requests with the user_id filter, ordering, and 1000-row cap applied in
    # SQL (via RequestTaskFilter), then prefix-match in memory. This keeps the
    # bounded, recency-ordered behavior of the admin path instead of an
    # unbounded full-table scan (an empty prefix would otherwise load every
    # user's requests into memory).
    request_tasks = await requests_lib.get_request_tasks_async(
        req_filter=requests_lib.RequestTaskFilter(
            user_id=scope_user_id, fields=['request_id'], sort=True, limit=1000)
    )
    return [
        task.request_id
        for task in request_tasks
        if task.request_id.startswith(incomplete)
    ]


def _load_dynamic_routes() -> List[Tuple['re.Pattern[str]', str]]:
    """Load dynamic route patterns from the Next.js routes manifest.

    Returns a list of ``(compiled_regex, page_path)`` tuples parsed from the
    ``routes-manifest.json`` file generated by ``next build``.  The manifest is
    read once and cached for the lifetime of the process.
    """
    manifest_path = os.path.join(server_constants.DASHBOARD_DIR,
                                 'routes-manifest.json')
    try:
        with open(manifest_path, 'r', encoding='utf-8') as f:
            manifest = json.load(f)
        return [(re.compile(r['regex']), r['page'])
                for r in manifest.get('dynamicRoutes', [])]
    except (OSError, json.JSONDecodeError, KeyError) as e:
        logger.warning(f'Failed to load routes manifest: {e}')
        return []


# Cached dynamic routes loaded from the Next.js routes manifest.
_DYNAMIC_ROUTES: Optional[List[Tuple['re.Pattern[str]', str]]] = None


def _get_dynamic_routes() -> List[Tuple['re.Pattern[str]', str]]:
    """Return the cached dynamic routes, loading them on first call."""
    global _DYNAMIC_ROUTES
    if _DYNAMIC_ROUTES is None:
        _DYNAMIC_ROUTES = _load_dynamic_routes()
    return _DYNAMIC_ROUTES


def _resolve_dynamic_route(dashboard_dir: str, path: str) -> Optional[str]:
    """Resolve a URL path to a Next.js dynamic-route HTML file.

    Uses the ``routes-manifest.json`` generated by ``next build`` to match
    the *path* against pre-compiled dynamic route regexes.  The manifest
    already orders routes from most-specific to least-specific (catch-all
    routes come last), so the first match wins.

    Args:
        dashboard_dir: Absolute path to the dashboard ``out/`` directory.
        path: URL path without leading slash,
            e.g. ``clusters/my-cluster``.

    Returns:
        Absolute path to the matching HTML file, or ``None``.
    """
    for pattern, page in _get_dynamic_routes():
        if pattern.match('/' + path):
            html_file = page.lstrip('/') + '.html'
            html_path = os.path.join(dashboard_dir, html_file)
            if os.path.isfile(html_path):
                return html_path
    return None


def _serve_html_with_nonce(
    request: fastapi.Request,
    file_path: str,
) -> fastapi.responses.HTMLResponse:
    """Read an HTML file, inject a CSP nonce, and return as HTMLResponse.

    The nonce is also stored in ``request.state.csp_nonce`` so that
    :class:`SecurityHeadersMiddleware` can reference it in the CSP header.
    """
    nonce = csp_utils.generate_nonce()
    request.state.csp_nonce = nonce

    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()

    content = csp_utils.inject_nonce_into_html(content, nonce)
    return fastapi.responses.HTMLResponse(content=content)


@app.get('/dashboard/{full_path:path}')
async def serve_dashboard(request: fastapi.Request, full_path: str):
    """Serves the Next.js dashboard application.

    Args:
        request: The incoming HTTP request (used to attach the CSP nonce).
        full_path: The path requested by the client.
        e.g. /clusters, /jobs

    Returns:
        FileResponse for static files, or nonce-injected HTMLResponse for
        HTML pages.

    Raises:
        HTTPException: If the path is invalid or file not found.
    """
    # Reject path traversal attempts before any filesystem access.
    safe_full_path = full_path.lstrip('/')
    if '..' in safe_full_path.split('/'):
        raise fastapi.HTTPException(status_code=400, detail='Invalid path')

    # Try to serve the static file directly e.g. /skypilot.svg,
    # /favicon.ico, and /_next/, etc.
    file_path = os.path.join(server_constants.DASHBOARD_DIR, safe_full_path)
    if os.path.isfile(file_path):
        if file_path.endswith('.html'):
            return _serve_html_with_nonce(request, file_path)
        return fastapi.responses.FileResponse(file_path)

    # Build assets under _next/ are content-hashed static files; a missing
    # one must 404 instead of falling through to the index.html SPA shell
    # below. Returning HTML (200) for a missing .js/.css lets a CDN cache the
    # shell under the asset URL, which then fails the browser's strict MIME
    # check and blanks the dashboard until the cache entry expires.
    if safe_full_path.startswith('_next/'):
        raise fastapi.HTTPException(status_code=404,
                                    detail='Not found',
                                    headers={'Cache-Control': 'no-store'})

    # Try serving a pre-rendered HTML page for the path.
    # e.g. /clusters -> clusters.html, /jobs -> jobs.html
    html_path = os.path.join(server_constants.DASHBOARD_DIR,
                             f'{safe_full_path}.html')
    if os.path.isfile(html_path):
        return _serve_html_with_nonce(request, html_path)

    # Resolve Next.js dynamic routes using the routes manifest.
    # Handles patterns like:
    #   /clusters/my-cluster  -> clusters/[cluster].html
    #   /jobs/123/456         -> jobs/[job]/[task].html
    #   /plugins/foo/bar      -> plugins/[...slug].html
    if safe_full_path:
        resolved = _resolve_dynamic_route(server_constants.DASHBOARD_DIR,
                                          safe_full_path)
        if resolved is not None:
            return _serve_html_with_nonce(request, resolved)

    # Serve index.html as a last resort.
    index_path = os.path.join(server_constants.DASHBOARD_DIR, 'index.html')
    try:
        return _serve_html_with_nonce(request, index_path)
    except Exception as e:
        logger.error(f'Error serving dashboard: {e}')
        raise fastapi.HTTPException(status_code=500, detail=str(e))


# Redirect the root path to dashboard
@app.get('/')
async def root():
    return fastapi.responses.RedirectResponse(url='/dashboard/')


def _init_or_restore_server_user_hash():
    """Restores the server user hash from the global user state db.

    The API server must have a stable user hash across restarts and potential
    multiple instances. Thus we persist the user hash in db and restore it on
    startup. When upgrading from old version, the user hash will be read from
    the local file (if any) to keep the user hash consistent.
    """

    def apply_user_hash(user_hash: str) -> None:
        # For local API server, the user hash in db and local file should be
        # same so there is no harm to override here.
        common_utils.set_user_hash_locally(user_hash)
        # Refresh the server user hash for current process after restore or
        # initialize the user hash in db, child processes will get the correct
        # server id from the local cache file.
        common_lib.refresh_server_id()

    user_hash = global_user_state.get_system_config(_SERVER_USER_HASH_KEY)
    if user_hash is not None:
        apply_user_hash(user_hash)
        return

    # Initial deployment. Insert-if-absent and apply whatever is live
    # afterwards: servers starting together would otherwise each generate a
    # hash and the last write would win, leaving them disagreeing on the
    # server id they have already applied locally.
    user_hash = global_user_state.get_or_set_system_config(
        _SERVER_USER_HASH_KEY, common_utils.get_user_hash())
    apply_user_hash(user_hash)


def _bootstrap_jwt_secret() -> None:
    """Best-effort pre-fork bootstrap of the JWT signing secret.

    Runs in the parent process before uvicorn forks its workers, so generation
    happens exactly once and before any request exists rather than racing on
    the first service-account request. Workers do not inherit the cache, so
    each still reads the row lazily; that makes this an optimisation, not a
    correctness requirement.

    Hence best-effort. Unlike the database errors that already stop startup one
    line above, a corrupt `jwt_secret` row is a service-account-auth problem,
    and letting it abort startup would take the dashboard and every interactive
    user down with it -- in a crashloop.
    """
    try:
        token_service.token_service.ensure_secret_loaded()
    except Exception:  # pylint: disable=broad-except
        logger.error(
            'Could not bootstrap the JWT signing secret at startup. Service '
            'account authentication will retry on its first request; nothing '
            'else is affected.',
            exc_info=True)


def _init_internal_auth(deploy: bool, host: str, port: int) -> None:
    """Export the internal auth token, its port and whether the server is
    local-only.

    The token is stored in the database once and reused, so controllers that
    outlive a server restart keep a valid one, and replicas sharing a database
    agree on it.
    """
    internal_token = global_user_state.get_or_set_system_config(
        _INTERNAL_AUTH_TOKEN_DB_KEY, secrets.token_urlsafe(32))
    os.environ[constants.ENV_VAR_INTERNAL_AUTH_TOKEN] = internal_token
    os.environ[constants.ENV_VAR_INTERNAL_AUTH_PORT] = str(port)
    local_only = not common.mount_containment_enforced(deploy, host)
    os.environ[constants.ENV_VAR_SERVER_LOCAL_ONLY] = '1' if local_only else '0'


if __name__ == '__main__':
    # Raise the websockets library header limits before importing uvicorn.
    # The env vars are read by websockets.http11 and websockets.legacy.http
    # at import time. Large auth cookies from an auth proxy can exceed the
    # default 8KB limit, causing WebSocket upgrade to fail with HTTP 400.
    os.environ.setdefault('WEBSOCKETS_MAX_LINE_LENGTH',
                          server_constants.WEBSOCKETS_MAX_HEADER_LINE_LENGTH)
    os.environ.setdefault('WEBSOCKETS_MAX_NUM_HEADERS',
                          server_constants.WEBSOCKETS_MAX_NUM_HEADERS)

    import uvicorn

    from sky.server import uvicorn as skyuvicorn

    logger.info('Initializing SkyPilot API server')
    skyuvicorn.add_timestamp_prefix_for_server_logs()

    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port',
                        default=common.get_local_api_server_port(),
                        type=int)
    parser.add_argument('--deploy', action='store_true')
    # Serve metrics on a separate port to isolate it from the application APIs:
    # metrics port will not be exposed to the public network typically.
    parser.add_argument('--metrics-port', default=9090, type=int)
    cmd_args = parser.parse_args()
    if cmd_args.port == cmd_args.metrics_port:
        logger.error('port and metrics-port cannot be the same, exiting.')
        raise ValueError('port and metrics-port cannot be the same')

    # Fail fast if the port is not available to avoid corrupt the state
    # of potential running server instance.
    # We might reach here because the running server is currently not
    # responding, thus the healthz check fails and `sky api start` think
    # we should start a new server instance.
    if not common_utils.is_port_available(cmd_args.port):
        logger.error(f'Port {cmd_args.port} is not available, exiting.')
        raise RuntimeError(f'Port {cmd_args.port} is not available')

    # Decide whether to contain client file-mount sources and record it in the
    # process env before any worker is spawned, so workers inherit it. A
    # deployed / network-reachable server enforces; a loopback `sky api start`
    # is exempt (its legitimate sources are arbitrary local paths). An operator
    # may override this by exporting the env var explicitly before startup.
    common.init_mount_containment_enforced(cmd_args.deploy, cmd_args.host)

    # Changes PATH, so it must run before any worker is spawned and before
    # capture_clean_server_env().
    exec_auth_cache.install()

    # Initialize global user state db
    db_utils.set_max_connections(1)
    # Fail with install hint before ORM init (not TypeError on missing SA).
    sqlalchemy_deps.require_server_dependencies()
    logger.info('Initializing database engine')
    global_user_state.initialize_and_get_db()
    logger.info('Database engine initialized')
    # Before plugins load, so processes they spawn (plugin daemons) inherit it
    # too, and before any worker, controller or capture_clean_server_env().
    _init_internal_auth(cmd_args.deploy, cmd_args.host, cmd_args.port)

    # Always load plugin in main process, an edge case is that the main process
    # will also run uvicorn server when num_worker=1 and then the plugins will
    # be installed twice in main process (second time with the uvicorn app).
    # This is okay since plugin install is considered idempotent.
    plugins.load_plugins(
        plugins.ExtensionContext(context=plugins.PluginContext.MAIN))

    # Show the privacy policy if it is not already shown. We place it here so
    # that it is shown only when the API server is started.
    usage_lib.maybe_show_privacy_policy()

    # Initialize request db
    requests_lib.reset_db_and_logs()
    # Restore the server user hash
    logger.info('Initializing server user hash')
    _init_or_restore_server_user_hash()
    logger.info('Initializing JWT signing secret')
    _bootstrap_jwt_secret()
    # Set up consolidation mode signal file. Needs global user state DB access
    # to check for existing controller clusters. Placed after user hash restore
    # to avoid accidentally using the wrong server hash.
    managed_job_utils.setup_consolidation_mode_on_startup(cmd_args.deploy)
    # Pre-load plugin RBAC rules + viewer allowlist before initializing
    # the permission service. The permission service reads both during
    # _maybe_initialize_policies (blocklist seeded into Casbin; viewer
    # allowlist built into an in-memory structure).
    logger.info('Pre-loading plugin RBAC rules + viewer allowlist')
    plugins.load_plugin_rbac_rules()
    plugins.load_plugin_viewer_allowlist()
    logger.info('Initializing permission service')
    permission.permission_service.initialize()
    logger.info('Permission service initialized')

    # Nothing can legitimately be provisioning yet, so any launch attempt
    # still open belongs to a process that died mid-launch. Closing them here
    # keeps a new launch of the same cluster from stamping milestones onto a
    # dead attempt, and makes the measurements that were lost countable.
    #
    # Guarded because this is startup: tidying measurement rows must not be
    # able to stop the server from coming up. The daemon that also runs this
    # catches for the same reason, and the next tick of it will sweep whatever
    # was missed here.
    try:
        stranded = global_user_state.sweep_abandoned_launch_attempts()
        if stranded:
            logger.info(f'Closed {stranded} launch attempt(s) abandoned by a '
                        'previous server process.')
    except Exception as sweep_error:  # pylint: disable=broad-except
        logger.warning(f'Could not sweep abandoned launch attempts at '
                       f'startup: {sweep_error}')

    max_db_connections = global_user_state.get_max_db_connections()
    logger.info(f'Max db connections: {max_db_connections}')

    # Reserve memory for jobs and serve/pool controller in consolidation mode.
    # setup_consolidation_mode_on_startup() above has written the signal file.
    reserved_memory_mb = (
        controller_utils.compute_memory_reserved_for_controllers(
            # For jobs controller, we need to reserve for both jobs and
            # pool controller.
            reserve_extra_for_pool=not os.environ.get(
                constants.IS_SKYPILOT_SERVE_CONTROLLER)))

    # Explicit pool sizes are checked here, before requests are accepted: the
    # controller pool starts from a background thread that retries on errors,
    # and compute_server_config() does not check the short-pool floor.
    server_config.validate_explicit_worker_counts()
    controller_utils.explicit_jobs_controllers()

    config = server_config.compute_server_config(
        cmd_args.deploy,
        max_db_connections,
        reserved_memory_mb=reserved_memory_mb,
        check_min_pools_fit=True)

    num_workers = config.num_server_workers

    queue_server: Optional[multiprocessing.Process] = None
    workers: List[executor.RequestWorker] = []
    # Global background tasks that will be scheduled in a separate event loop.
    global_tasks: List[asyncio.Task] = []
    try:
        background = uvloop.new_event_loop()
        if metrics_utils.METRICS_ENABLED:
            metrics.maybe_register_managed_jobs_collector()
            # Deliberately not on `background`: the scrape shares that
            # loop's anyio thread limiter with every daemon below, and the
            # ones that unlink files a batch at a time can hold the scrape
            # off for tens of seconds. See metrics.start_metrics_server().
            metrics.start_metrics_server(cmd_args.host, cmd_args.metrics_port)
            # Reap per-pid prometheus multiproc files left behind by
            # workers that crashed (SIGKILL, OOM, hard crash) and never
            # called mark_process_dead. Without this, MultiProcessCollector
            # keeps serving the dead pid's last live-gauge value on every
            # /metrics scrape.
            global_tasks.append(
                background.create_task(metrics.multiproc_reaper_daemon()))
        global_tasks.append(
            background.create_task(requests_lib.requests_gc_daemon()))
        # Per server: each one has its own local disk.
        global_tasks.append(
            background.create_task(local_disk_gc.local_disk_gc_daemon()))
        global_tasks.append(
            background.create_task(
                global_user_state.cluster_event_retention_daemon()))
        global_tasks.append(
            background.create_task(
                managed_job_state.job_event_retention_daemon()))
        # Unreferenced file mounts cleanup is based on database so should
        # be a singleton task.
        global_tasks.append(
            background.create_task(cleanup_unreferenced_file_mounts()))
        global_tasks.append(background.create_task(cleanup_clients_tmp()))
        global_tasks.append(background.create_task(cleanup_sky_logs()))
        threading.Thread(target=background.run_forever, daemon=True).start()

        # managed-job-status-refresh runs as a thread inside this
        # supervisor process so the leader role and the controller
        # subprocesses it spawns share a single OS lifecycle.  Routing
        # this daemon through the executor task queue (as other daemons
        # do) lets it drift between servers while the controllers stay
        # behind, which orphans controllers on the server it left.  See
        # sky/jobs/managed_job_refresh_thread.py for details.
        # pylint: disable=import-outside-toplevel
        from sky.jobs import managed_job_refresh_thread
        managed_job_refresh_thread.start_managed_job_refresh_daemon()

        # Snapshot a clean copy of os.environ BEFORE spawning workers and
        # before any per-request env mutation can happen. Used when
        # spawning consolidation-mode controllers so they don't inherit
        # the client request's env vars (e.g. SKYPILOT_API_SERVER_ENDPOINT).
        # The same snapshot is forwarded to workers via initargs (see
        # executor.start) and to coroutine-path requests running in this
        # same process.
        clean_env_module.capture_clean_server_env()

        queue_server, workers = executor.start(config)
        # Before uvicorn spawns its workers: they find the poller's output
        # through the environment.
        permission.permission_service.start_policy_version_poller()

        logger.info(f'Starting SkyPilot API server, workers={num_workers}')
        # We don't support reload for now, since it may cause leakage of request
        # workers or interrupt running requests.
        uvicorn_config = uvicorn.Config('sky.server.server:app',
                                        host=cmd_args.host,
                                        port=cmd_args.port,
                                        workers=num_workers,
                                        ws_per_message_deflate=False)
        skyuvicorn.run(uvicorn_config,
                       max_db_connections=config.num_db_connections_per_worker)
    except Exception as exc:  # pylint: disable=broad-except
        logger.error(f'Failed to start SkyPilot API server: '
                     f'{common_utils.format_exception(exc, use_bracket=True)}')
        raise
    finally:
        logger.info('Shutting down SkyPilot API server...')

        for gt in global_tasks:
            gt.cancel()
        metrics.stop_metrics_server()
        for plugin in plugins.get_plugins():
            plugin.shutdown()
        subprocess_utils.run_in_parallel(lambda worker: worker.cancel(),
                                         workers,
                                         num_threads=len(workers))
        if queue_server is not None:
            queue_server.kill()
            queue_server.join()
