"""Internal-request and loopback checks shared by the auth middlewares."""

import contextvars
import hmac
import ipaddress
import os

import fastapi

from sky import sky_logging
from sky.server import constants as server_constants
from sky.skylet import constants

logger = sky_logging.init_logger(__name__)

# Whether the HTTP request being dispatched is a trusted local request (see
# `is_trusted_local_request`), recorded by `APIVersionMiddleware` and stamped
# onto the request body, because the worker that runs the request cannot see
# this ContextVar. Unset means not trusted.
_request_from_loopback: contextvars.ContextVar[bool] = (contextvars.ContextVar(
    'request_from_loopback', default=False))


def set_request_from_loopback(from_loopback: bool) -> None:
    _request_from_loopback.set(from_loopback)


def get_request_from_loopback() -> bool:
    return _request_from_loopback.get()


COMMON_PROXY_HEADERS = [
    'X-Forwarded-For', 'Forwarded', 'X-Real-IP', 'X-Client-IP',
    'X-Forwarded-Host', 'X-Forwarded-Proto'
]


def _is_loopback_ip(ip_str: str) -> bool:
    """Check if an IP address is a loopback address."""
    try:
        ip = ipaddress.ip_address(ip_str)
        # A dual-stack IPv6 socket reports an IPv4 peer as ::ffff:a.b.c.d.
        mapped = getattr(ip, 'ipv4_mapped', None)
        return (mapped or ip).is_loopback
    except ValueError:
        return False


def _is_loopback_peer(request: fastapi.Request) -> bool:
    """Whether the TCP peer is loopback and no proxy header is present.

    Not proof of who is calling: a same-host reverse proxy, `kubectl
    port-forward` or a sidecar all connect from loopback. Never use it alone to
    skip authentication; see `is_trusted_local_request`.
    """
    if request.client is None:
        return False

    client_host = request.client.host
    if client_host == 'localhost' or _is_loopback_ip(client_host):
        # Additional checks: ensure no forwarding headers are present.
        # If there are any, assume this traffic went through a proxy.
        return not any(
            request.headers.get(header) for header in COMMON_PROXY_HEADERS)

    return False


def is_internal_request(request: fastapi.Request) -> bool:
    """Whether the request comes from the API server's own process tree.

    True only for a loopback peer carrying the server's internal auth token,
    which the server generates at startup and hands to its workers and
    consolidation-mode controllers through the environment.
    """
    token = os.environ.get(constants.ENV_VAR_INTERNAL_AUTH_TOKEN)
    provided = request.headers.get(server_constants.INTERNAL_AUTH_HEADER)
    if not token or not provided or not _is_loopback_peer(request):
        return False
    return hmac.compare_digest(provided.encode('utf-8'), token.encode('utf-8'))


def server_is_local_only() -> bool:
    """Whether this is a single-user server: no --deploy, loopback bind.

    Decided at server startup from the same rule as mount containment, but not
    affected by the containment override. Such a server trusts every loopback
    connection, including a same-host proxy, so a proxied server needs --deploy.
    """
    return os.environ.get(constants.ENV_VAR_SERVER_LOCAL_ONLY) == '1'


def is_trusted_local_request(request: fastapi.Request) -> bool:
    """Whether the request may skip authentication, keep env/config overrides
    and set controller-only launch fields.

    Internal requests always may. On a local-only server, so may any loopback
    caller: the client and the server are the same user on the same host.
    """
    return is_internal_request(request) or (server_is_local_only() and
                                            _is_loopback_peer(request))


# TODO(hailong): delete after the plugin call sites are renamed.
is_loopback_request = is_trusted_local_request
