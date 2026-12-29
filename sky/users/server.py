"""REST API for workspace management."""

import contextlib
import hashlib
import os
import re
import secrets
import time
from typing import Any, Dict, Generator, List, Optional, Set

import fastapi
import filelock

from sky import exceptions
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.server import common as server_common
from sky.server import plugin_hooks
from sky.server.requests import payloads
from sky.skylet import constants
from sky.users import permission
from sky.users import rbac
from sky.users import resolver as user_resolver
from sky.users import token_service
from sky.utils import common
from sky.utils import common_utils
from sky.utils import context
from sky.utils import resource_checker
from sky.workspaces import constants as workspace_constants
from sky.workspaces import core as workspaces_core

logger = sky_logging.init_logger(__name__)

# Filelocks for the user management.
USER_LOCK_PATH = os.path.expanduser('~/.sky/.{user_id}.lock')
USER_LOCK_TIMEOUT_SECONDS = 20

# Built-in user identities that the server seeds at startup. They must not
# be deletable or have their role changed via the user-management API.
_INTERNAL_USER_IDS = (
    common.SERVER_ID,
    constants.SKYPILOT_SYSTEM_USER_ID,
    constants.SKYPILOT_SYSTEM_VIEWER_USER_ID,
)

router = fastapi.APIRouter()


def _is_admin(roles: List[str]) -> bool:
    """Whether a role list means admin, i.e. `admin` is the only role.

    Deliberately stricter than the `admin in roles` reads elsewhere, which
    answer "does the viewer allowlist apply" rather than gating a grant. A
    leftover role beside `admin` is unreachable (`update_role` replaces), and
    `check_endpoint_permission` matches the blocklist against *any* of the
    caller's roles, so it would still deny such a caller the admin endpoints.
    """
    return roles == [rbac.RoleName.ADMIN.value]


def _caller_is_admin(user_id: str) -> bool:
    """`_is_admin` for a caller whose roles have not been fetched yet."""
    return _is_admin(permission.permission_service.get_user_roles(user_id))


def _check_role_grantable(role: str, caller_user_id: str) -> None:
    """Reject a role the caller may not grant, before anything is written.

    An unrecognized role name must be rejected rather than passed through:
    it has no Casbin policy at all, and the blocklist reads "no matching
    policy" as allow, so such a role grants *more* than `user`, not less.
    """
    supported_roles = rbac.get_supported_roles()
    if role not in supported_roles:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Invalid role {role!r}. Supported roles: '
            f'{", ".join(supported_roles)}.')
    if (role == rbac.RoleName.ADMIN.value and
            not _caller_is_admin(caller_user_id)):
        raise fastapi.HTTPException(
            status_code=403, detail='Only admins can grant the admin role.')


def _clamped_default_role(caller_user_id: str) -> str:
    """The default role to seed a service account with, capped at the caller's.

    `rbac.default_role` may be `admin`, so an operator who sets it while
    demoting individual people to `user` would otherwise hand a non-admin an
    admin-scoped token just by omitting `role` -- the same
    escalation `_check_role_grantable` blocks on the explicit path. A service
    account must not out-rank the identity that created it.

    Assumes the config was reloaded by the caller.
    """
    default_role = rbac.get_default_role()
    if default_role != rbac.RoleName.ADMIN.value:
        return default_role
    caller_roles = permission.permission_service.get_user_roles(caller_user_id)
    if _is_admin(caller_roles):
        return default_role
    if not caller_roles:
        logger.warning(f'User {caller_user_id} holds no role; seeding their '
                       f'service account with the most restricted role.')
    # A caller can hold more than one role, and the order they come back in is
    # not stable, so cap at the least privileged rather than the first.
    return rbac.least_privileged_role(caller_roles)


def get_user_type(user: models.User) -> str:
    """Get user type for a user for backward compatibility.

    Args:
        user: The user to get the type for.

    Returns:
        The user type string.
    """
    if user.is_service_account():
        return models.UserType.SA.value
    if user.id in _INTERNAL_USER_IDS:
        return models.UserType.SYSTEM.value
    if user.password is not None:
        return models.UserType.BASIC.value
    if user.name and '@' in user.name:
        return models.UserType.SSO.value
    return models.UserType.LEGACY.value


# All handlers in user handler are sync to get fastAPI run it in a
# ThreadPoolExecutor to avoid blocking the async event loop.
# TODO(aylei): make these async once we have the global_user_state async
# support.
@router.get('')
def users(request: fastapi.Request) -> List[Dict[str, Any]]:
    """Gets all users for admins, and for everyone else the members of the
    workspaces they can read, plus themselves.

    The readable workspaces are the ones that decide which clusters and jobs
    the caller sees. A public one makes every user visible. No authenticated
    user is treated as admin, as in `GET /users/role`.
    """
    all_users = []
    user_list = global_user_state.get_all_users()

    users_to_role = {}
    for role in rbac.get_supported_roles():
        user_ids = permission.permission_service.get_users_for_role(role)
        for user_id in user_ids:
            users_to_role[user_id] = role

    auth_user = request.state.auth_user
    # The loop above has just reloaded the policy.
    if auth_user is not None and not _is_admin(
            permission.permission_service.roles_in_memory(auth_user.id)):
        # The read_access settings that decide the readable workspaces may
        # have changed on another process.
        server_common.refresh_workspace_state_for_sync_handler()
        visible = workspaces_core.readable_workspace_members_in_memory(
            auth_user.id)
        if visible is not None:
            user_list = [user for user in user_list if user.id in visible]

    for user in user_list:
        # Filter out service accounts - they have IDs starting with "sa-"
        if user.is_service_account():
            continue

        user_type = user.user_type or get_user_type(user)
        all_users.append({
            'id': user.id,
            'name': user.name,
            'created_at': user.created_at,
            'role': users_to_role.get(user.id, ''),
            'user_type': user_type,
        })
    return all_users


@router.get('/role')
def get_current_user_role(request: fastapi.Request):
    """Get current user's role."""
    # TODO(hailong): is there a reliable way to get the user
    # hash for the request without 'X-Auth-Request-Email' header?
    auth_user = request.state.auth_user
    if auth_user is None:
        return {'id': '', 'name': '', 'role': rbac.RoleName.ADMIN.value}
    user_roles = permission.permission_service.get_user_roles(auth_user.id)
    return {
        'id': auth_user.id,
        'name': auth_user.name,
        # The order of user_roles is not stable; never report the first.
        'role': rbac.least_privileged_role(user_roles) if user_roles else ''
    }


@router.get('/default-role')
def get_default_user_role() -> Dict[str, str]:
    """Get the role new users and service accounts get by default."""
    # Main-process handler: refresh config so a runtime `rbac.default_role`
    # change is honored without a server restart.
    skypilot_config.safe_reload_config()
    return {'role': rbac.get_default_role()}


@router.post('/me/workspace')
def set_user_preferred_workspace(
    request: fastapi.Request,
    body: payloads.UserPreferredWorkspaceBody,
) -> Dict[str, Any]:
    """Sets (or clears with `preferred: null`) the user's preferred workspace.

    Echoes the new preferred value on success. Callers that need the
    resolved workspace + accessible list should follow up with
    ``GET /users/me/workspace``.

    RBAC: rejects setting a workspace the user does not have access to.
    """
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Not authenticated.')
    preferred = body.preferred
    if preferred is not None:
        # Typed by the user (`sky workspace use NAME`); the users table stores
        # the id. Resolve against the latest config, not this process's copy.
        server_common.refresh_workspace_state_for_sync_handler()
        try:
            preferred = skypilot_config.resolve_workspace_ref(preferred)
        except ValueError as e:
            raise fastapi.HTTPException(status_code=409, detail=str(e)) from e
    try:
        workspaces_core.set_user_preferred_workspace(
            auth_user, preferred, workspace_ref=body.preferred)
    except exceptions.PermissionDeniedError as e:
        raise fastapi.HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        # Workspace does not exist.
        raise fastapi.HTTPException(status_code=404, detail=str(e)) from e
    return {'preferred': body.preferred}


@router.get('/me/workspace')
@context.contextual
def get_user_workspace(
    request: fastapi.Request,
    requested: Optional[str] = None,
) -> Dict[str, Any]:
    """Returns workspace state for the calling user.

    One stop for everything ``sky workspace info`` / dashboard pages /
    ``_show_enabled_infra`` need:

    * ``workspace``: the workspace the launch path would pick for this
      user RIGHT NOW. Mirrors the launch-path precedence — an explicit
      ``active_workspace`` (set client-side in ``.sky.yaml`` and passed
      here via ``?requested=``, or set in the server's own loaded
      config) wins; otherwise the resolver runs preferred /
      default-fallback / single-membership.
    * ``source``: one of ``WORKSPACE_SOURCE_*``. Tells the UI / CLI why
      the resolver landed where it did (``explicit`` when the active
      override won, otherwise ``preferred`` / ``default-fallback`` /
      ``single-membership``). Drives the optional ``note``.
    * ``note``: free-form message — drift on success
      (``preferred 'team-x' not accessible``), or the error message
      when the resolver couldn't pick a workspace
      (``WorkspaceAmbiguousError``, ``NoWorkspaceAccessError``, or a
      ``PermissionDeniedError`` against an explicit ``requested``). In
      those error cases ``workspace`` is ``None`` and ``source`` is
      ``None``; the caller should render ``note`` as guidance instead
      of treating the request as a server fault.
    * ``preferred``: the persisted preferred workspace (``None`` if the
      user has not set one).
    * ``accessible``: sorted list of every workspace the user can launch
      into. Same set ``/workspaces`` returns the config for, but just
      the names.

    Args:
        request: FastAPI request — the auth middleware must have
            populated ``request.state.auth_user``.
        requested: explicit active workspace from the caller. Mirrors
            the resolver's precedence-1 slot. The client SDK reads its
            local ``active_workspace`` (if any) and stamps it here, so
            the answer reflects what would actually land at launch.

    The handler is synchronous (no executor.schedule_request_async) —
    no request body, the resolver is pure-Python, and dashboard pages
    poll this frequently enough that latency matters.
    """
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Not authenticated.')
    # Sync FastAPI handler — see comment in user_update for why we have
    # to set the per-request user context here ourselves. Without this,
    # `workspaces_core.get_accessible_workspace_names()` (which calls
    # `common_utils.get_current_user()`) would fall back to the API-
    # server process's own identity and return the wrong user's
    # accessible set.
    common_utils.set_current_user(auth_user)
    # Same reason: refresh process-cached workspace config +
    # request-scoped lru cache so admin `workspace create/update`
    # ops that ran on a worker process are visible here.
    server_common.refresh_workspace_state_for_sync_handler()
    # The auth middleware does not populate `preferred_workspace` on
    # `auth_user` (only id/name/type travel via the request context); the
    # resolver reads it off the User dataclass directly. Re-fetch the user
    # row so this handler matches what worker-side `add_or_update_user(
    # return_user=True)` would supply.
    fresh_user = global_user_state.get_user(auth_user.id)
    user_for_resolve = fresh_user if fresh_user is not None else auth_user
    # Mirror launch-path precedence: an explicit `active_workspace` — set
    # by the client and shipped here as `?requested=`, or
    # set in the server's own loaded config — beats the resolver's 2-6
    # path. For queued requests the executor reads the merged thread-
    # local (client-overlay + server base), but this synchronous GET has
    # no request body, so the SDK stamps `?requested=` explicitly. We
    # still check the server-side config as a fallback so an admin who
    # set `active_workspace` globally gets honored.
    requested_ref = requested
    if requested is not None:
        # The client's `active_workspace` is what a person typed.
        try:
            requested = skypilot_config.resolve_workspace_ref(requested)
        except ValueError as e:
            raise fastapi.HTTPException(status_code=409, detail=str(e)) from e
    elif skypilot_config.is_active_workspace_set():
        # Already an id: the server's own value is resolved when it is read.
        requested = requested_ref = skypilot_config.get_active_workspace()
    response: Dict[str, Any] = {
        'workspace': None,
        'source': None,
        'note': None,
        'preferred': user_for_resolve.preferred_workspace,
        # Filled in AFTER resolution: the resolver can heal a missed
        # first-login grant, which grows the accessible set.
        'accessible': [],
    }
    try:
        resolution = workspaces_core.resolve_workspace_for_user(
            user_for_resolve, requested=requested, requested_ref=requested_ref)
    except exceptions.WorkspaceAmbiguousError as e:
        # Per-user state, not a server fault — return 200 with a state-
        # coded `source` and a SHORT `note`. The CLI / dashboard show
        # the long recovery guidance separately (see
        # `WorkspaceAmbiguousError.recovery_hint`) so the structured
        # payload (`workspace` / `source` / `note` / `preferred` /
        # `accessible`) stays clean and grep-able.
        response['source'] = workspace_constants.WORKSPACE_SOURCE_AMBIGUOUS
        # `e.note` only carries drift context ("preferred 'X' not
        # accessible"); fall back to a generic one-liner otherwise.
        response['note'] = (e.note
                            if e.note else 'multiple workspaces accessible; '
                            'no preferred or active workspace set')
    except exceptions.NoWorkspaceAccessError as e:
        # The resolver answers "where would a *write* land", so it reports no
        # access for a user whose every accessible workspace is read-only.
        # Re-resolve at read level to report where that user's reads land,
        # under a distinct state so the CLI / dashboard can say "read-only".
        response['source'] = workspace_constants.WORKSPACE_SOURCE_READ_ONLY
        try:
            resolution = workspaces_core.resolve_workspace_for_user(
                user_for_resolve,
                requested=requested,
                action=workspace_constants.WORKSPACE_ACTION_READ,
                requested_ref=requested_ref)
        except (exceptions.NoWorkspaceAccessError,
                exceptions.PermissionDeniedError):
            # No read access either, so the original message is the truth.
            # One-line message from the raise site ("User <name> (<id>) has
            # no accessible workspaces.") — short enough to fit in the tree
            # row and more informative than a generic stand-in.
            response['source'] = workspace_constants.WORKSPACE_SOURCE_NO_ACCESS
            response['note'] = str(e)
        else:
            response['workspace'] = resolution.workspace
            response['note'] = ('read-only access only: reads land here, but '
                                'launching requires membership of a writable '
                                'workspace')
    except exceptions.PermissionDeniedError as e:
        # Per-workspace deny — raised when an explicit `requested`
        # workspace exists but the user can't access it. We keep the
        # exception message here because it names the specific
        # workspace and the reason (RBAC / not-in-allowed-users),
        # which the payload alone wouldn't convey.
        response['source'] = (
            workspace_constants.WORKSPACE_SOURCE_PERMISSION_DENIED)
        response['note'] = str(e)
    else:
        response['workspace'] = resolution.workspace
        response['source'] = resolution.source
        response['note'] = resolution.note
    # `accessible` keeps its historical meaning: the workspaces the user can
    # launch into. Everything downstream treats it as a set of usable choices
    # (dropdowns, "where do I create this"), so read-only-visible workspaces
    # must NOT be folded in — they go in `read_only`, additively.
    readable, writable = workspaces_core.get_workspace_access_sets()
    response['accessible'] = sorted(writable)
    # Workspaces the user can only view (read-only visibility for non-members):
    # visible but not writable. Lets the CLI/dashboard list them separately.
    response['read_only'] = sorted(readable - writable)
    # Everything above is an id. Names only for workspaces the user can see,
    # so a preferred one they lost access to doesn't reveal its new name.
    named = set(readable)
    if response['workspace'] is not None:
        named.add(response['workspace'])
    response['names'] = {
        workspace_id: skypilot_config.get_workspace_name(workspace_id)
        for workspace_id in sorted(named)
    }
    return response


@router.post('/create')
def user_create(user_create_body: payloads.UserCreateBody) -> None:
    username = user_create_body.username
    password = user_create_body.password
    role = user_create_body.role

    if not username or not password:
        raise fastapi.HTTPException(status_code=400,
                                    detail='Username and password are required')
    if role and role not in rbac.get_supported_roles():
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Invalid role: {role}')

    # Main-process handler: refresh config so runtime `rbac.default_role` /
    # `workspaces` changes are honored without a server restart (executor
    # requests reload per request, sync handlers like this one do not).
    skypilot_config.safe_reload_config()
    if not role:
        role = rbac.get_default_role()

    # Create user
    password_hash = server_common.crypt_ctx.hash(password)
    # MD5 here only derives a stable user identifier from the (non-secret)
    # username; it is not used for any security purpose (passwords use bcrypt
    # via crypt_ctx).
    user_hash = hashlib.md5(
        username.encode(),
        usedforsecurity=False).hexdigest()[:common_utils.USER_HASH_LENGTH]
    with _user_lock(user_hash):
        # Check if user already exists
        if global_user_state.get_user_by_name(username):
            raise fastapi.HTTPException(
                status_code=400, detail=f'User {username!r} already exists')
        try:
            global_user_state.add_or_update_user(
                models.User(id=user_hash,
                            name=username,
                            password=password_hash,
                            user_type=models.UserType.BASIC.value))
        except exceptions.UserIdConflictError as e:
            logger.error(f'Refusing to create {username!r}: its user id '
                         f'{user_hash} belongs to {e.existing_name!r}.')
            raise fastapi.HTTPException(
                status_code=400,
                detail=(f'Username {username!r} cannot be used: its user id '
                        'collides with an existing user.')) from e
        permission.permission_service.update_role(user_hash, role)
        # Grant any private-workspace access the config's allowed_users owes
        # this user: an admin may have listed this username before the account
        # existed, in which case the startup / config-update sync dropped it.
        permission.permission_service.resync_workspace_policies_for_new_user(
            user_hash)


def _role_change_failure(
        user_id: str,
        held_roles: List[str],
        role: str,
        subject_name: Optional[str] = None) -> plugin_hooks.AccessChange:
    """The role change a rejected update would have made."""
    return plugin_hooks.AccessChange(subject_id=user_id,
                                     kind='role',
                                     before=list(held_roles),
                                     after=[role],
                                     subject_name=subject_name)


def _fire_precheck_failures(
        failures: Dict[str, List[plugin_hooks.AccessChange]]) -> None:
    """Report role changes rejected before reaching the policy service.

    Keyed by error text, so users rejected for the same reason are reported
    in one batch.
    """
    for error, changes in failures.items():
        plugin_hooks.fire_access_changes(changes, success=False, error=error)


@router.post('/update')
@context.contextual
def user_update(request: fastapi.Request,
                user_update_body: payloads.UserUpdateBody) -> None:
    """Updates the user role."""
    user_id = user_update_body.user_id
    role = user_update_body.role
    password = user_update_body.password
    supported_roles = rbac.get_supported_roles()
    if role and role not in supported_roles:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Invalid role: {role}')
    target_user_roles = permission.permission_service.get_user_roles(user_id)
    need_update_role = role and (not target_user_roles or
                                 (role != target_user_roles[0]))
    current_user = request.state.auth_user
    if current_user is not None:
        # This is a sync FastAPI handler, so it doesn't go through the
        # executor's reload_for_new_request pipeline that normally
        # populates the per-request user context. Without this, downstream
        # calls (e.g. resource_checker -> queue_v2 ->
        # get_accessible_workspace_names) would fall back to the local
        # machine user and silently filter out anything in private
        # workspaces the local user can't see.
        common_utils.set_current_user(current_user)
        current_user_roles = permission.permission_service.get_user_roles(
            current_user.id)
        if not current_user_roles:
            raise fastapi.HTTPException(status_code=403, detail='Invalid user')
        if not _is_admin(current_user_roles):
            if need_update_role:
                raise fastapi.HTTPException(
                    status_code=403, detail='Only admin can update user role')
            if password and user_id != current_user.id:
                raise fastapi.HTTPException(
                    status_code=403,
                    detail='Only admin can update password for other users')
    user_info = global_user_state.get_user(user_id)
    if user_info is None:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'User {user_id} does not exist')
    # Disallow updating the internal users.
    if need_update_role and user_info.id in _INTERNAL_USER_IDS:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Cannot update role for internal '
                                    f'API server user {user_info.name}')
    if password and user_info.id in _INTERNAL_USER_IDS:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Cannot update password for internal '
            f'API server user {user_info.name}')

    # When demoting from admin to a non-admin role, ensure the user has no
    # active resources in private workspaces they will lose access to.
    is_demotion = (need_update_role and target_user_roles and
                   target_user_roles[0] == rbac.RoleName.ADMIN.value and
                   role != rbac.RoleName.ADMIN.value)
    if is_demotion:
        assert role is not None  # need_update_role implies a role.
        try:
            resource_checker.check_user_role_demotion(user_info)
        except ValueError as e:
            _fire_precheck_failures({
                str(e): [
                    _role_change_failure(user_info.id,
                                         target_user_roles,
                                         role,
                                         subject_name=user_info.name)
                ]
            })
            raise fastapi.HTTPException(status_code=400, detail=str(e))

    with _user_lock(user_info.id):
        # A user deleted since the check above gets no password and no role:
        # both writes only update an existing user.
        if password:
            password_hash = server_common.crypt_ctx.hash(password)
            if not global_user_state.set_user_password(user_info.id,
                                                       password_hash):
                raise fastapi.HTTPException(
                    status_code=400,
                    detail=f'User {user_info.id} does not exist')
        if role and need_update_role:
            if not permission.permission_service.update_role(
                    user_info.id, role, existing_user_only=True):
                raise fastapi.HTTPException(
                    status_code=400,
                    detail=f'User {user_info.id} does not exist')


@router.post('/batch_update')
@context.contextual
def user_batch_update(request: fastapi.Request,
                      body: payloads.UserBatchUpdateBody) -> Dict[str, Any]:
    """Updates the role for a batch of users.

    Returns a per-user result with ``succeeded`` and ``failed`` lists so the
    caller can show partial failures (e.g. one user is blocked
    while others are not).
    """
    role = body.role
    user_ids = body.user_ids
    supported_roles = rbac.get_supported_roles()
    if not role or role not in supported_roles:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Invalid role: {role}')
    if not user_ids:
        raise fastapi.HTTPException(status_code=400,
                                    detail='user_ids must not be empty')

    # Only admin can run a batch role update.
    current_user = request.state.auth_user
    if current_user is not None:
        # Sync FastAPI handler -- see comment in user_update for why we
        # have to set the per-request user context here ourselves.
        common_utils.set_current_user(current_user)
        current_user_roles = permission.permission_service.get_user_roles(
            current_user.id)
        if not current_user_roles:
            raise fastapi.HTTPException(status_code=403, detail='Invalid user')
        if not _is_admin(current_user_roles):
            raise fastapi.HTTPException(
                status_code=403, detail='Only admin can update user roles')

    # Pre-fetch the per-user role state ONCE for the whole batch so the
    # per-user loop is O(1) dict lookups instead of N * casbin
    # get_user_roles.
    users_to_role: Dict[str, str] = {}
    for supported_role in supported_roles:
        for uid in permission.permission_service.get_users_for_role(
                supported_role):
            users_to_role[uid] = supported_role

    batch_workspaces_allowed_users: Optional[Dict[str, Set[str]]] = None
    if role == rbac.RoleName.ADMIN.value:
        # Promotion -> nobody needs the demotion check, so we only need
        # user info for the batch's user_ids (one targeted IN query,
        # avoiding a full-table scan that gets wasted on this path).
        all_users_map = global_user_state.get_users(set(user_ids))
        batch_workspaces = None
        batch_resources = None
    else:
        # Demotion -> we need the full user list anyway to detect
        # username-uniqueness across the whole system when resolving each
        # private workspace's ``allowed_users``. Build one shared
        # UserResolver and derive the per-user map from the same fetch
        # so we still do exactly one DB round-trip.
        resolver = user_resolver.UserResolver()
        all_users_map = resolver.id_to_user
        batch_workspaces = resource_checker.load_fresh_workspaces()
        batch_resources = resource_checker.ResourceSnapshot.fetch_for_users(
            list(user_ids))
        # Pre-resolve each private workspace's allowed_users -> user_id
        # set ONCE for the batch. Without this, check_user_role_demotion
        # iterates private workspaces and calls get_workspace_users for
        # each (every call re-fetches get_all_users() from the DB),
        # giving N * P * get_all_users() round-trips in a batch.
        batch_workspaces_allowed_users = (
            resolver.resolve_workspaces_allowed_users(batch_workspaces))

    done: Set[str] = set()
    failed: List[Dict[str, str]] = []
    # Users whose role changes, written together after the checks below.
    to_update: List[str] = []
    # Failures in the per-user checks above, which never reach the policy
    # write; reported to observers as failed role changes.
    precheck_failures: Dict[str, List[plugin_hooks.AccessChange]] = {}

    for user_id in user_ids:
        try:
            user_info = all_users_map.get(user_id)
            if user_info is None:
                error = f'User {user_id} does not exist'
                failed.append({'user_id': user_id, 'error': error})
                held_role = users_to_role.get(user_id)
                precheck_failures.setdefault(error, []).append(
                    _role_change_failure(user_id,
                                         [held_role] if held_role else [],
                                         role))
                continue
            if user_info.id in _INTERNAL_USER_IDS:
                error = (f'Cannot update role for internal API server '
                         f'user {user_info.name}')
                failed.append({'user_id': user_id, 'error': error})
                held_role = users_to_role.get(user_id)
                precheck_failures.setdefault(error, []).append(
                    _role_change_failure(user_id,
                                         [held_role] if held_role else [],
                                         role,
                                         subject_name=user_info.name))
                continue
            current_role = users_to_role.get(user_id)
            target_user_roles = [current_role] if current_role else []
            need_update_role = (not target_user_roles or
                                role != target_user_roles[0])
            if not need_update_role:
                # Already in the desired role; record as success no-op.
                done.add(user_id)
                continue
            # When demoting from admin to a non-admin role (user / viewer),
            # ensure the user has no active resources in private workspaces
            # they will lose implicit access to. Reuse the per-batch
            # pre-fetched workspaces + active resources to keep this O(C+J)
            # for the whole batch instead of O(N * (C+J)).
            try:
                if (target_user_roles and
                        target_user_roles[0] == rbac.RoleName.ADMIN.value and
                        role != rbac.RoleName.ADMIN.value):
                    resource_checker.check_user_role_demotion(
                        user_info,
                        workspaces=batch_workspaces,
                        resources=batch_resources,
                        workspaces_allowed_users=batch_workspaces_allowed_users)
            except ValueError as e:
                failed.append({'user_id': user_id, 'error': str(e)})
                precheck_failures.setdefault(str(e), []).append(
                    _role_change_failure(user_id,
                                         target_user_roles,
                                         role,
                                         subject_name=user_info.name))
                continue
            to_update.append(user_info.id)
        except ValueError as e:
            failed.append({'user_id': user_id, 'error': str(e)})
        except Exception as e:  # pylint: disable=broad-except
            logger.exception(f'Failed to update role for user {user_id}')
            failed.append({'user_id': user_id, 'error': str(e)})

    _fire_precheck_failures(precheck_failures)

    # No per-user locks: the checks above ran without them, and update_roles
    # writes every role in one transaction under the policy lock, which
    # serialises with other writers across processes and replicas.
    targets = sorted(set(to_update))
    if targets:
        try:
            # A user deleted since the checks above gets no role.
            missing = permission.permission_service.update_roles(
                {user_id: role for user_id in targets},
                existing_users_only=True)
            done.update(set(targets) - set(missing))
            failed.extend({
                'user_id': user_id,
                'error': f'User {user_id} does not exist'
            } for user_id in missing)
        except Exception as e:  # pylint: disable=broad-except
            logger.exception(f'Failed to update roles for users {targets}')
            failed.extend({
                'user_id': user_id,
                'error': str(e)
            } for user_id in targets)

    succeeded = [user_id for user_id in user_ids if user_id in done]
    return {'succeeded': succeeded, 'failed': failed}


def _delete_user(user_id: str) -> None:
    """Delete a user."""
    user_info = global_user_state.get_user(user_id)
    if user_info is None:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'User {user_id} does not exist')
    # Disallow deleting the internal users.
    if user_info.id in _INTERNAL_USER_IDS:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Cannot delete internal '
                                    f'API server user {user_info.name}')

    # Check for active clusters and managed jobs owned by the user
    try:
        resource_checker.check_no_active_resources_for_users([(user_id,
                                                               'delete')])
    except ValueError as e:
        raise fastapi.HTTPException(status_code=400, detail=str(e))

    # A person's own tokens (e.g. managed jobs'), since a user recreated with
    # the same name gets the same id. Service accounts the user created
    # outlive them. Rows first, so a failed delete retries. A service account's
    # id is never reused, and its own row is left to the token delete.
    with _user_lock(user_id):
        if not user_info.is_service_account():
            global_user_state.delete_service_account_tokens_of_principal(
                user_id)
        permission.permission_service.delete_user_and_record(user_id)


@router.post('/delete')
@context.contextual
def user_delete(request: fastapi.Request,
                user_delete_body: payloads.UserDeleteBody) -> None:
    current_user = request.state.auth_user
    if current_user is not None:
        # Sync FastAPI handler -- see comment in user_update for why we
        # have to set the per-request user context here ourselves.
        common_utils.set_current_user(current_user)
    user_id = user_delete_body.user_id
    _delete_user(user_id)


@router.post('/import')
def user_import(user_import_body: payloads.UserImportBody) -> Dict[str, Any]:
    """Import users from CSV content."""
    csv_content = user_import_body.csv_content

    if not csv_content:
        raise fastapi.HTTPException(status_code=400,
                                    detail='CSV content is required')

    # Parse CSV content
    lines = csv_content.strip().split('\n')
    if len(lines) < 2:
        raise fastapi.HTTPException(
            status_code=400,
            detail='CSV must have at least a header row and one data row')

    # Parse headers
    headers = [h.strip().lower() for h in lines[0].split(',')]
    required_headers = ['username', 'password', 'role']

    # Check if all required headers are present
    missing_headers = [
        header for header in required_headers if header not in headers
    ]
    if missing_headers:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Missing required columns: {", ".join(missing_headers)}')

    # Main-process handler: refresh config once (not per row) so rows that fall
    # back to `rbac.default_role` honor a runtime change without a restart.
    skypilot_config.safe_reload_config()

    # Parse user data
    users_to_create = []
    parse_errors = []

    for i, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue  # Skip empty lines

        values = [v.strip() for v in line.split(',')]
        if len(values) != len(headers):
            parse_errors.append(f'Line {i}: Invalid number of columns')
            continue

        user_data = dict(zip(headers, values))

        # Validate required fields
        if not user_data.get('username') or not user_data.get('password'):
            parse_errors.append(f'Line {i}: Username and password are required')
            continue

        # Validate role
        role = user_data.get('role', '').lower()
        if role and role not in rbac.get_supported_roles():
            role = rbac.get_default_role()  # Default to default role if invalid
        elif not role:
            role = rbac.get_default_role()

        users_to_create.append({
            'username': user_data['username'],
            'password': user_data['password'],
            'role': role
        })

    if not users_to_create and parse_errors:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'No valid users found. Errors: {"; ".join(parse_errors)}')

    # Create users
    success_count = 0
    error_count = 0
    creation_errors = []
    created_user_ids = []

    for user_data in users_to_create:
        try:
            username = user_data['username']
            password = user_data['password']
            role = user_data['role']

            # Check if user already exists
            if global_user_state.get_user_by_name(username):
                error_count += 1
                creation_errors.append(f'{username}: User already exists')
                continue

            # Check if password is already hashed
            if server_common.crypt_ctx.identify(password) is not None:
                # Password is already hashed, use it directly
                password_hash = password
            else:
                # Password is plain text, hash it
                password_hash = server_common.crypt_ctx.hash(password)

            # MD5 only derives a stable user identifier from the (non-secret)
            # username; not a security use (passwords use bcrypt via crypt_ctx).
            user_hash = hashlib.md5(username.encode(),
                                    usedforsecurity=False).hexdigest()
            user_hash = user_hash[:common_utils.USER_HASH_LENGTH]

            with _user_lock(user_hash):
                global_user_state.add_or_update_user(
                    models.User(
                        id=user_hash,
                        name=username,
                        password=password_hash,
                        user_type=models.UserType.BASIC.value,
                    ))
                permission.permission_service.update_role(user_hash, role)

            success_count += 1
            created_user_ids.append(user_hash)

        except Exception as e:  # pylint: disable=broad-except
            error_count += 1
            creation_errors.append(f'{user_data["username"]}: {str(e)}')

    if created_user_ids:
        # Grant the private-workspace access `allowed_users` owes the new
        # accounts, as `/users/create` does, once for the whole batch. The
        # users already exist, so a failure is logged rather than raised: the
        # grant is retried when a user next requests that workspace.
        try:
            (permission.permission_service.
             resync_workspace_policies_for_new_users(created_user_ids))
        except Exception as e:  # pylint: disable=broad-except
            logger.error('Failed to grant private-workspace access for '
                         f'imported users: {common_utils.format_exception(e)}')

    return {
        'success_count': success_count,
        'error_count': error_count,
        'total_processed': len(users_to_create),
        'parse_errors': parse_errors,
        'creation_errors': creation_errors
    }


@router.get('/export')
def user_export() -> Dict[str, Any]:
    """Export all users as CSV content."""
    try:
        # Main-process handler: refresh config once so the roleless-user display
        # fallback below reflects a runtime `rbac.default_role` change.
        skypilot_config.safe_reload_config()
        # Get all users
        user_list = global_user_state.get_all_users()
        # One reload for the whole export, then read roles from memory.
        permission.permission_service.refresh_policy()

        # Create CSV content
        csv_lines = ['username,password,role']  # Header

        exported_users = []
        for user in user_list:
            # Filter out service accounts - they have IDs starting with "sa-"
            if user.is_service_account():
                continue

            # Get user role
            user_roles = permission.permission_service.roles_in_memory(user.id)
            role = user_roles[0] if user_roles else rbac.get_default_role()
            # Avoid exporting `None` values
            line = ''
            if user.name:
                line += user.name
            line += ','
            if user.password:
                line += user.password
            line += ','
            if role:
                line += role
            csv_lines.append(line)
            exported_users.append(user)

        csv_content = '\n'.join(csv_lines)

        return {'csv_content': csv_content, 'user_count': len(exported_users)}

    except Exception as e:
        raise fastapi.HTTPException(status_code=500,
                                    detail=f'Failed to export users: {str(e)}')


@contextlib.contextmanager
def _user_lock(user_id: str) -> Generator[None, None, None]:
    """Context manager for user lock."""
    try:
        with filelock.FileLock(USER_LOCK_PATH.format(user_id=user_id),
                               USER_LOCK_TIMEOUT_SECONDS):
            yield
    except filelock.Timeout as e:
        raise RuntimeError(f'Failed to update user due to a timeout '
                           f'when trying to acquire the lock at '
                           f'{USER_LOCK_PATH.format(user_id=user_id)}. '
                           'Please try again or manually remove the lock '
                           f'file if you believe it is stale.') from e


# ===============================
# Service account tokens
# ===============================
# SkyPilot currently does not distinguish between service accounts and service
# account tokens, i.e. service accounts have a 1-1 mapping to service account
# tokens.


@router.get('/service-account-tokens')
def get_service_account_tokens(
        request: fastapi.Request) -> List[Dict[str, Any]]:
    """Get service account tokens.

    Admins see all tokens and other users the tokens they created.
    """
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Authentication required')

    tokens = global_user_state.get_all_service_account_tokens()
    if not _caller_is_admin(auth_user.id):
        tokens = [
            token for token in tokens
            if token['creator_user_hash'] == auth_user.id
        ]

    users_by_id: Dict[str, models.User] = {}
    if tokens:
        # One reload and one user query for the whole list, not per token.
        permission.permission_service.refresh_policy()
        # Both columns are nullable, and get_users sorts its input.
        users_by_id = global_user_state.get_users({
            i for t in tokens
            for i in (t['creator_user_hash'], t['service_account_user_id']) if i
        })

    result = []
    for token in tokens:
        token_info = {
            'token_id': token['token_id'],
            'token_name': token['token_name'],
            'created_at': token['created_at'],
            'last_used_at': token['last_used_at'],
            'expires_at': token['expires_at'],
            'creator_user_hash': token['creator_user_hash'],
            'service_account_user_id': token['service_account_user_id'],
        }

        # Add creator display name
        creator_user = users_by_id.get(token['creator_user_hash'])
        token_info[
            'creator_name'] = creator_user.name if creator_user else 'Unknown'

        # Add service account name
        sa_user = users_by_id.get(token['service_account_user_id'])
        token_info['service_account_name'] = (sa_user.name if sa_user else
                                              token['token_name'])

        # Add service account roles
        roles = permission.permission_service.roles_in_memory(
            token['service_account_user_id'])
        token_info['service_account_roles'] = roles

        result.append(token_info)

    return result


# Shapes of server-assigned user ids: the 8-hex user hash and `sa-` ids
# (16 hex, 32 in older versions).
# allowed_users falls back to a name lookup for an id whose user is gone, so
# an account named like an id would take over that entry.
_USER_ID_SHAPED_NAME = re.compile(
    r'[0-9a-f]{8}|sa-(?:[0-9a-f]{16}|[0-9a-f]{32})')


def _generate_service_account_user_id() -> str:
    """Generate a unique user ID for a service account."""
    random_suffix = secrets.token_hex(8)  # 16 character hex string
    service_account_id = (f'sa-{random_suffix}')
    return service_account_id


@router.post('/service-account-tokens')
def create_service_account_token(
        request: fastapi.Request,
        token_body: payloads.ServiceAccountTokenCreateBody) -> Dict[str, Any]:
    """Create a new service account token."""
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Authentication required')

    token_name = token_body.token_name.strip()

    # Check if token follows a valid format. fullmatch (not match): the regex is
    # not $-anchored, so re.match would accept a valid prefix with an arbitrary
    # (injectable) tail, which flows into SKYPILOT_USER on the controller.
    if not re.fullmatch(constants.CLUSTER_NAME_VALID_REGEX, token_name):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Token name must contain only letters, numbers, and '
            'underscores. Please use a different name.')

    if (_USER_ID_SHAPED_NAME.fullmatch(token_name) or
            token_name in (constants.SKYPILOT_SYSTEM_USER_ID,
                           constants.SKYPILOT_SYSTEM_VIEWER_USER_ID)):
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Name {token_name!r} looks like a user ID and cannot be '
            'used for a service account. Choose a different name.')

    # Validate expiration (allow 0 as special value for "never expire")
    if (token_body.expires_in_days is not None and
            token_body.expires_in_days < 0):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Expiration days must be positive or 0 for never expire')

    # Resolve the account's role up front, so we fail before creating anything
    # and can seed the right role in one write. Refresh the config first for
    # the same reason `seed_new_user_role` does: this handler runs in the main
    # API-server process, which has no per-request config reload, so a runtime
    # `rbac.default_role` change would otherwise be missed.
    skypilot_config.safe_reload_config()
    seed_role = token_body.role
    if seed_role is not None:
        _check_role_grantable(seed_role, auth_user.id)
    else:
        seed_role = _clamped_default_role(auth_user.id)

    # allowed_users is resolved by name, so a name listed there is a grant
    # waiting for its holder. Only an admin may claim one; otherwise any user
    # could join a private workspace by picking a listed (or deleted) name.
    name_taken_detail = (
        f'Name {token_name!r} is not available. Choose a different name. '
        '(A name already listed in a workspace\'s allowed_users can only be '
        'used by an admin.)')
    if not _caller_is_admin(auth_user.id):
        workspaces = skypilot_config.get_nested(
            ('workspaces',), default_value={}) or {}
        if any(token_name in ((ws or {}).get('allowed_users') or [])
               for ws in workspaces.values()):
            raise fastapi.HTTPException(status_code=400,
                                        detail=name_taken_detail)

    try:
        # Generate a unique service account user ID
        service_account_user_id = _generate_service_account_user_id()

        # Create a user entry for the service account
        service_account_user = models.User(id=service_account_user_id,
                                           name=token_name,
                                           user_type=models.UserType.SA.value)
        is_new_user = global_user_state.add_or_update_user(
            service_account_user, allow_duplicate_name=False)

        if not is_new_user:
            raise fastapi.HTTPException(status_code=400,
                                        detail=name_taken_detail)

        # Seed the resolved role directly, so the account is never briefly
        # more privileged than it ends up.
        permission.seed_new_user_role(service_account_user_id, role=seed_role)

        # Handle expiration: 0 means "never expire"
        expires_in_days = token_body.expires_in_days
        if expires_in_days == 0:
            expires_in_days = None

        # Create JWT-based token with service account user ID
        token_data = token_service.token_service.create_token(
            creator_user_id=auth_user.id,
            service_account_user_id=service_account_user_id,
            token_name=token_name,
            expires_in_days=expires_in_days)

        # Store token metadata in database
        global_user_state.add_service_account_token(
            token_id=token_data['token_id'],
            token_name=token_name,
            token_hash=token_data['token_hash'],
            creator_user_hash=auth_user.id,
            service_account_user_id=service_account_user_id,
            expires_at=token_data['expires_at'])

        # Return the JWT token only once (never stored in plain text)
        return {
            'token_id': token_data['token_id'],
            'token_name': token_name,
            'token': token_data['token'],  # Full JWT token with sky_ prefix
            'expires_at': token_data['expires_at'],
            'service_account_user_id': service_account_user_id,
            'creator_user_id': auth_user.id,
            'message': 'Please save this token - it will not be shown again!'
        }

    except fastapi.HTTPException:
        raise
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to create service account token: {e}')
        raise fastapi.HTTPException(
            status_code=500,
            detail=f'Failed to create service account token: {e}')


def _token_denied_detail(action: str, noun: str, auth_user_id: str,
                         token_info: Dict[str, Any]) -> str:
    """403 detail once check_service_account_token_permission refused."""
    if auth_user_id == token_info['creator_user_hash']:
        return f'Only admins can {action} {noun} with a higher role than yours.'
    return (f'You can only {action} your own {noun}. Only admins can '
            f'{action} {noun} owned by other users.')


@router.post('/service-account-tokens/delete')
def delete_service_account_token(
        request: fastapi.Request,
        token_body: payloads.ServiceAccountTokenDeleteBody) -> Dict[str, str]:
    """Delete a service account token.

    Admins can delete any token, users only their own that do not outrank
    them.
    """
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Authentication required')

    # Get token info first
    token_info = global_user_state.get_service_account_token(
        token_body.token_id)
    if token_info is None:
        raise fastapi.HTTPException(status_code=404, detail='Token not found')

    # Check permissions using Casbin policy system
    if not permission.permission_service.check_service_account_token_permission(
            auth_user.id, token_info['creator_user_hash'], 'delete',
            token_info['service_account_user_id']):
        raise fastapi.HTTPException(status_code=403,
                                    detail=_token_denied_detail(
                                        'delete', 'tokens', auth_user.id,
                                        token_info))

    # Delete the service account user first, so one with active resources
    # stays. A managed job's token acts as its creator, and a deleted
    # account's row is an orphan: delete only the row.
    service_account_user_id = token_info['service_account_user_id']
    if (service_account_user_id != token_info['creator_user_hash'] and
            global_user_state.get_user(service_account_user_id) is not None):
        _delete_user(service_account_user_id)

    # Already gone if a retry follows a failure after this point.
    global_user_state.delete_service_account_token(token_body.token_id)

    return {'message': 'Token deleted successfully'}


@router.post('/service-account-tokens/get-role')
def get_service_account_role(
        request: fastapi.Request,
        role_body: payloads.ServiceAccountTokenRoleBody) -> Dict[str, Any]:
    """Get the role of a service account."""
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Authentication required')

    # Get token info to find the service account user ID
    token_info = global_user_state.get_service_account_token(role_body.token_id)
    if token_info is None:
        raise fastapi.HTTPException(status_code=404, detail='Token not found')

    # Check permissions - only creator or admin can view roles
    if not permission.permission_service.check_service_account_token_permission(
            auth_user.id, token_info['creator_user_hash'], 'view',
            token_info['service_account_user_id']):
        raise fastapi.HTTPException(
            status_code=403,
            detail='You can only view roles for your own service accounts. '
            'Only admins can view roles for service accounts owned by other '
            'users.')

    # Get service account roles
    service_account_user_id = token_info['service_account_user_id']
    roles = permission.permission_service.get_user_roles(
        service_account_user_id)

    return {
        'token_id': role_body.token_id,
        'service_account_user_id': service_account_user_id,
        'roles': roles
    }


@router.post('/service-account-tokens/update-role')
def update_service_account_role(
        request: fastapi.Request,
        role_body: payloads.ServiceAccountTokenUpdateRoleBody
) -> Dict[str, str]:
    """Update the role of a service account."""
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Authentication required')

    # Get token info to find the service account user ID
    token_info = global_user_state.get_service_account_token(role_body.token_id)
    if token_info is None:
        raise fastapi.HTTPException(status_code=404, detail='Token not found')

    # Check permissions - only creator or admin can update roles
    if not permission.permission_service.check_service_account_token_permission(
            auth_user.id, token_info['creator_user_hash'], 'update',
            token_info['service_account_user_id']):
        raise fastapi.HTTPException(status_code=403,
                                    detail=_token_denied_detail(
                                        'update roles for', 'service accounts',
                                        auth_user.id, token_info))

    # A token that acts as its creator (a managed job's, for one) has the
    # creator's own role.
    if token_info['service_account_user_id'] == token_info['creator_user_hash']:
        raise fastapi.HTTPException(
            status_code=400,
            detail='This token acts as the user who created it. Change that '
            'user\'s role on the Users page.')

    # Owning a service account does not entitle the caller to raise its role
    # above their own. Kept outside the try below so the 400/403 is not
    # swallowed into a 500 by the broad handler.
    _check_role_grantable(role_body.role, auth_user.id)

    try:
        # Update service account role
        service_account_user_id = token_info['service_account_user_id']
        permission.permission_service.update_role(service_account_user_id,
                                                  role_body.role)

        return {
            'message': f'Service account role updated to {role_body.role}',
            'token_id': role_body.token_id,
            'service_account_user_id': service_account_user_id,
            'new_role': role_body.role
        }
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to update service account role: {e}')
        raise fastapi.HTTPException(
            status_code=500, detail='Failed to update service account role')


@router.post('/service-account-tokens/rotate')
def rotate_service_account_token(
        request: fastapi.Request,
        token_body: payloads.ServiceAccountTokenRotateBody) -> Dict[str, Any]:
    """Rotate a service account token.

    Generates a new token value for an existing service account while keeping
    the same service account identity and roles.
    """
    auth_user = request.state.auth_user
    if auth_user is None:
        raise fastapi.HTTPException(status_code=401,
                                    detail='Authentication required')

    # Get token info
    token_info = global_user_state.get_service_account_token(
        token_body.token_id)
    if token_info is None:
        raise fastapi.HTTPException(status_code=404, detail='Token not found')

    # Check permissions - same as delete permission (only creator or admin)
    if not permission.permission_service.check_service_account_token_permission(
            auth_user.id, token_info['creator_user_hash'], 'delete',
            token_info['service_account_user_id']):
        raise fastapi.HTTPException(status_code=403,
                                    detail=_token_denied_detail(
                                        'rotate', 'tokens', auth_user.id,
                                        token_info))

    # Validate expiration if provided (allow 0 as special value for "never
    # expire")
    if (token_body.expires_in_days is not None and
            token_body.expires_in_days < 0):
        raise fastapi.HTTPException(
            status_code=400,
            detail='Expiration days must be positive or 0 for never expire')

    try:
        # Use provided expiration or preserve original expiration logic
        expires_in_days = token_body.expires_in_days
        if expires_in_days == 0:
            # Special value 0 means "never expire"
            expires_in_days = None
        elif expires_in_days is None:
            # No expiration specified, try to preserve original expiration
            if token_info['expires_at']:
                current_time = time.time()
                remaining_seconds = token_info['expires_at'] - current_time
                if remaining_seconds > 0:
                    expires_in_days = max(1,
                                          int(remaining_seconds / (24 * 3600)))
                else:
                    # Token already expired, default to 30 days
                    expires_in_days = 30

        # Generate new JWT token with same service account user ID
        token_data = token_service.token_service.create_token(
            creator_user_id=token_info['creator_user_hash'],
            service_account_user_id=token_info['service_account_user_id'],
            token_name=token_info['token_name'],
            expires_in_days=expires_in_days)

        # Update token in database with new token hash
        global_user_state.rotate_service_account_token(
            token_id=token_body.token_id,
            new_token_hash=token_data['token_hash'],
            new_expires_at=token_data['expires_at'])

        # Return the new JWT token only once (never stored in plain text)
        return {
            'token_id': token_body.token_id,
            'token_name': token_info['token_name'],
            'token': token_data['token'],  # Full JWT token with sky_ prefix
            'expires_at': token_data['expires_at'],
            'service_account_user_id': token_info['service_account_user_id'],
            'message': ('Token rotated successfully! Please save this new '
                        'token - it will not be shown again!')
        }

    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to rotate service account token: {e}')
        raise fastapi.HTTPException(
            status_code=500, detail='Failed to rotate service account token')
