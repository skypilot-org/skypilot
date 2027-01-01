"""Idempotency keys for requests that create requests.

A client may send ``X-SkyPilot-Idempotency-Key: <uuid>`` with a request whose
name is in ``KEYED_REQUESTS``. The request is then recorded under an ID derived
from the request name, the user the request runs as and the key, instead of a
random one:

- Sending the request again with the same key, e.g. after its response was
  lost, returns the request the first attempt recorded instead of creating a
  second one. The same key with different arguments is refused. The
  arguments are the whole request body except the caller's context
  (`_CALLER_CONTEXT_FIELDS`), which may differ between attempts, e.g. after
  the client restarts.
- The ID is namespaced by the caller, so a key never reaches another user's
  request.
- The key can be withdrawn (``POST /jobs/launch/withdraw``,
  ``POST /exec/withdraw``). If no request holds the key's ID, a CANCELLED
  placeholder takes it, so the request arriving afterwards is refused and
  never queued; otherwise the request holding it is returned unchanged. The
  request and the placeholder insert the same primary key, so exactly one of
  them is recorded.

A key lasts as long as the request holding its ID, which is kept like any
other request: once finished (placeholders are), it is deleted after
``api_server.requests_retention_hours``, and the SQLite request store is
cleared whenever the server starts.
"""
import contextvars
import json
from typing import Any, Dict, Optional
import uuid

from sky import exceptions
from sky.server import constants as server_constants
from sky.server.requests import payloads
from sky.server.requests import request_names
from sky.server.requests import requests as api_requests

# The kinds of requests that accept a key and can be withdrawn.
KEYED_REQUESTS = frozenset({
    request_names.RequestName.JOBS_LAUNCH,
    request_names.RequestName.CLUSTER_EXEC,
})

# Request body fields that describe the caller's process rather than the
# request: its env vars (e.g. the usage run ID), the command it was started
# with, how it reached the server, where its config file is (the config itself,
# `override_skypilot_config`, is compared), its client version, and the service
# account that acted for the user, if any (the user is part of the request ID).
_CALLER_CONTEXT_FIELDS = frozenset({
    'env_vars',
    'entrypoint',
    'entrypoint_command',
    'using_remote_api_server',
    'override_skypilot_config_path',
    'client_version',
    'client_api_version',
    'impersonator_id',
    'impersonator_name',
})

# The status message of a withdrawal placeholder.
WITHDRAWN_STATUS_MSG = 'Withdrawn by its idempotency key.'

# The key of the HTTP request being dispatched, recorded by
# `RequestIDMiddleware`. The request ID is derived where the request is
# scheduled, because the request name and the user it runs as are only known
# there; a ContextVar bridges the two as for `workspace_access`.
_request_key: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    'idempotency_key', default=None)


def parse_key(header_value: Optional[str]) -> Optional[str]:
    """Returns the canonical form of an idempotency key header value.

    Args:
        header_value: The value of the header, or None if it is not sent.

    Returns:
        The key as a canonical UUID string, or None if the header is not sent.

    Raises:
        ValueError: The value is not a UUID.
    """
    if header_value is None:
        return None
    return str(uuid.UUID(header_value))


def set_request_key(key: Optional[str]) -> None:
    """Records the idempotency key of the HTTP request being dispatched."""
    _request_key.set(key)


def refuse_key(request_name: request_names.RequestName) -> None:
    """Refuses an idempotency key sent with a request that does not take one.

    Args:
        request_name: The name of the request, without the 'sky.' prefix.

    Raises:
        exceptions.IdempotencyKeyError: The HTTP request carries a key.
    """
    if _request_key.get() is not None:
        raise exceptions.IdempotencyKeyError(
            f'{server_constants.REQUEST_NAME_PREFIX + request_name} does not '
            f'accept the {server_constants.IDEMPOTENCY_KEY_HEADER} header.')


def request_id(request_name: request_names.RequestName,
               user_id: str) -> Optional[str]:
    """Returns the ID of a request under the current HTTP request's key.

    Args:
        request_name: The name of the request, without the 'sky.' prefix.
        user_id: The ID of the user the request runs as.

    Returns:
        The request ID derived from the key, or None if the HTTP request
        carries no key.

    Raises:
        exceptions.IdempotencyKeyError: The request does not accept a key.
    """
    if request_name not in KEYED_REQUESTS:
        refuse_key(request_name)
        return None
    key = _request_key.get()
    if key is None:
        return None
    name = server_constants.REQUEST_NAME_PREFIX + request_name
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([name, user_id, key])))


def _arguments(request_body: payloads.RequestBody) -> Dict[str, Any]:
    """The request body without the caller's context."""
    return request_body.model_dump(exclude=set(_CALLER_CONTEXT_FIELDS))


def is_replay(held: Optional[api_requests.Request],
              request_body: payloads.RequestBody) -> bool:
    """Returns whether a keyed request was already recorded.

    Args:
        held: The request that holds the keyed request's ID, if any.
        request_body: The stamped body of the keyed request.

    Returns:
        True if `held` is the same request, False if no request holds the ID.

    Raises:
        exceptions.IdempotencyKeyConflictError: The key was withdrawn, or
            used with different arguments.
    """
    if held is None:
        return False
    if held.status_msg == WITHDRAWN_STATUS_MSG:
        raise exceptions.IdempotencyKeyConflictError(
            f'The idempotency key of request {held.request_id} was withdrawn.')
    if _arguments(held.request_body) != _arguments(request_body):
        raise exceptions.IdempotencyKeyConflictError(
            f'Request {held.request_id} was submitted with this idempotency '
            'key and different arguments.')
    return True
