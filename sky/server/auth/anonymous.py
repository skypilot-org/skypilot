"""Requests without an identity on an external proxy deployment.

When server.yaml sets `auth.external_proxy.enabled: true`, every user is meant
to come through the proxy with an identity header. A request that reaches a
handler without one (and is not a trusted local request) does not run as
admin: it is held to `rbac.get_default_role()` and is a member of public
workspaces only. The user id it declares in a request body still owns what it
creates. Other deployments keep treating such a request as unscoped.
"""

import contextvars
import functools
from typing import Optional, Union

import fastapi

from sky import models
from sky.server import config as server_config
from sky.server.auth import loopback
from sky.users import rbac

# Recorded by the middleware that decides it, and stamped onto the request body
# like `loopback._request_from_loopback`, because the worker cannot see it.
_request_anonymous_role: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar('request_anonymous_role', default=None))

# Who an identity-less request is in this process: no users row, no grants.
ANONYMOUS_USER = models.User(id=rbac.ANONYMOUS_SUBJECT, name='anonymous')


@functools.lru_cache(maxsize=1)
def external_proxy_mode() -> bool:
    """Whether server.yaml explicitly enables external proxy auth.

    Not `load_external_proxy_config().enabled`, which also defaults to True on
    servers deployed without any auth; those stay unscoped, as do deployments
    that only set the legacy header env var.
    """
    return server_config.load_server_config().get_nested(
        ('auth', 'external_proxy', 'enabled'), None) is True


def role_for(
        request: Union[fastapi.Request, fastapi.WebSocket]) -> Optional[str]:
    """The role an identity-less request is held to, or None if it is not one.

    `server.AnonymousRoleMiddleware` decides with this. A plugin middleware
    that runs outside it (e.g. installed late) and must tell an anonymous
    caller from an unscoped one calls this instead of re-deriving the mode.
    """
    if (getattr(request.state, 'auth_user', None) is None and
            external_proxy_mode() and
            not loopback.is_trusted_local_request(request)):
        return rbac.get_default_role()
    return None


def set_request_anonymous_role(role: Optional[str]) -> None:
    _request_anonymous_role.set(role)


def get_request_anonymous_role() -> Optional[str]:
    return _request_anonymous_role.get()


def anonymous_role(
        request: Union[fastapi.Request, fastapi.WebSocket]) -> Optional[str]:
    """The role the request is held to, or None if it is not anonymous."""
    role = getattr(request.state, 'anonymous_role', None)
    # Anything but a role name, e.g. on a request built without the
    # middleware, is not anonymous.
    return role if isinstance(role, str) else None


def principal(
    request: Union[fastapi.Request,
                   fastapi.WebSocket]) -> Optional[models.User]:
    """Who to authorize the request as; None means unscoped.

    The authenticated user, `ANONYMOUS_USER` for a request held to the
    anonymous role, or None for one that has never been scoped (internal, or a
    deployment without per-user identity).
    """
    auth_user = getattr(request.state, 'auth_user', None)
    if auth_user is not None:
        return auth_user
    if anonymous_role(request) is not None:
        return ANONYMOUS_USER
    return None
