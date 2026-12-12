"""Workspace management core."""

import copy
from dataclasses import dataclass
import functools
import secrets
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from sky import check as sky_check
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.backends import backend_utils
from sky.skylet import constants
from sky.usage import usage_lib
from sky.users import permission
from sky.users import resolver as user_resolver
from sky.utils import annotations
from sky.utils import common
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import locks
from sky.utils import resource_checker
from sky.utils import schemas
from sky.workspaces import constants as workspace_constants
from sky.workspaces import utils as workspaces_utils

logger = sky_logging.init_logger(__name__)

# Lock for workspace configuration updates to prevent race conditions
_WORKSPACE_CONFIG_LOCK_TIMEOUT_SECONDS = 60

# Fields whose change touches no infra, so it is allowed while the workspace
# has active resources. `name` is the user-facing label; the key is the id.
_ACCESS_AND_NAME_FIELDS = ('private', 'allowed_users', 'read_access', 'name')

# Returned by a workspace modifier; writes the access policies after the save.
_PolicyWriter = Callable[[], None]


@dataclass
class WorkspaceConfigComparison:
    """Result of comparing current and new workspace configurations.

    This class encapsulates the results of analyzing differences between
    workspace configurations, particularly focusing on user access changes
    and their implications for resource validation.

    Attributes:
        only_user_access_changes: True if only allowed_users or private changed
        private_changed: True if private setting changed
        private_old: Old private setting value
        private_new: New private setting value
        allowed_users_changed: True if allowed_users changed
        allowed_users_old: Old allowed users list
        allowed_users_new: New allowed users list
        removed_users: Users removed from allowed_users
        added_users: Users added to allowed_users
        additive_allowed_contexts: True if the only non-user-access change is an
            additive kubernetes.allowed_contexts change (old contexts remain a
            subset of the new contexts)
        narrowed_allowed_contexts: The new kubernetes.allowed_contexts when
            that is the only non-user-access change, it is not additive, and
            the new value is an explicit list. None otherwise.
    """
    only_user_access_changes: bool
    private_changed: bool
    private_old: bool
    private_new: bool
    allowed_users_changed: bool
    allowed_users_old: List[str]
    allowed_users_new: List[str]
    removed_users: List[str]
    added_users: List[str]
    additive_allowed_contexts: bool = False
    narrowed_allowed_contexts: Optional[List[str]] = None


# =========================
# = Workspace Management =
# =========================


def get_workspaces() -> Dict[str, Any]:
    """Returns the workspace config."""
    return workspaces_for_user(common_utils.get_current_user().id)


@annotations.lru_cache(scope='request', maxsize=1)
def _load_workspaces() -> Dict[str, Any]:
    """Read workspaces from config once per request (cached).

    Both workspace name filtering and full config lookup call this so they
    always operate on the same config snapshot within a single request.
    """
    workspaces = skypilot_config.get_nested(('workspaces',), default_value={})
    if constants.SKYPILOT_DEFAULT_WORKSPACE not in workspaces:
        workspaces[constants.SKYPILOT_DEFAULT_WORKSPACE] = {}
    return workspaces


def _accessible_workspace_names_for_user(user_id: str,
                                         workspace_names: Set[str],
                                         action: str) -> Set[str]:
    """Return the subset of workspace_names the user can access.

    ``action='read'`` includes read-only workspaces (for listing /
    visibility); ``action='write'`` returns only workspaces the user can
    mutate (used to pick the active workspace to operate in).

    Deliberately has no default: read and write differ by exactly the
    read-only-visible workspaces, and a caller that silently inherits the wrong
    one either hides resources (write where read was meant) or offers a
    workspace the user cannot act in (read where write was meant). Every call
    site states which it means.
    """
    return permission.permission_service.get_accessible_workspace_names(
        user_id, workspace_names, action=action)


def get_accessible_workspace_names(
        action: str = workspace_constants.WORKSPACE_ACTION_WRITE) -> Set[str]:
    """Returns workspace names the current user can access (no config dict).

    Use this when only workspace names are needed (e.g. filtering clusters/jobs)
    to avoid building the full workspace config dict.

    ``action='write'`` (default) returns the workspaces the user can act in —
    the historical meaning of "accessible", i.e. the answer to "where can I
    launch". ``action='read'`` additionally includes workspaces that are merely
    read-only-visible to a non-member; pass it explicitly at the call sites that
    want visibility rather than usability (resource listings, `/workspaces`).
    """
    workspaces = _load_workspaces()
    return _accessible_workspace_names_for_user(
        common_utils.get_current_user().id,
        set(workspaces.keys()),
        action=action)


def filter_workspace_ids_by_name(workspace_ids: Iterable[str],
                                 name_match: str) -> List[str]:
    """Returns the ids whose user-facing name contains `name_match`.

    For a workspace filter a user typed: stored rows and the jobs controller
    only know ids, so callers narrow by id set instead of passing the text.
    An exact id also matches (a legacy id is a renamed workspace's old
    name).
    """
    workspaces = _load_workspaces()
    match = name_match.lower()
    return [
        workspace_id for workspace_id in workspace_ids
        if workspace_id == name_match or match in
        skypilot_config.get_workspace_name(workspace_id, workspaces).lower()
    ]


def get_workspace_access_sets() -> Tuple[Set[str], Set[str]]:
    """Returns ``(readable, writable)`` workspace names for the current user.

    Single-scan equivalent of calling `get_accessible_workspace_names` with
    ``action='read'`` and ``action='write'``. Use when a caller needs both sets
    (e.g. to list read-only-visible workspaces separately from writable ones)
    so the casbin policy is scanned once instead of twice.
    """
    workspaces = _load_workspaces()
    return permission.permission_service.get_workspace_access_sets(
        common_utils.get_current_user().id, set(workspaces.keys()))


def get_readable_workspace_names() -> Optional[Set[str]]:
    """Returns workspace names the current user can read; None means all.

    See `PermissionService.get_readable_workspace_names`.
    """
    return readable_workspace_names_for_user(common_utils.get_current_user().id)


def readable_workspace_names_for_user(user_id: str) -> Optional[Set[str]]:
    """`get_readable_workspace_names` for the given user."""
    return permission.permission_service.get_readable_workspace_names(
        user_id, set(_load_workspaces().keys()))


def workspace_label_for_caller(workspace_id: str) -> str:
    """The workspace's name if the current user can read it, else its id.

    For errors that mention another workspace: its id says no more than
    before workspaces had names; its name might.
    """
    try:
        readable = get_readable_workspace_names()
    except Exception:  # pylint: disable=broad-except
        # Only builds an error message; must not replace the error itself.
        return workspace_id
    if readable is None or workspace_id in readable:
        return skypilot_config.get_workspace_name(workspace_id)
    return workspace_id


def readable_workspace_members_in_memory(user_id: str) -> Optional[Set[str]]:
    """Returns the user plus the members of the workspaces they can read.

    None means everyone. See
    `PermissionService.readable_workspace_members_in_memory`.
    """
    workspaces = _load_workspaces()
    return permission.permission_service.readable_workspace_members_in_memory(
        user_id, set(workspaces.keys()))


def _update_workspaces_config(
    workspace_modifier_fn: Callable[[Dict[str, Any]], Optional[_PolicyWriter]]
) -> Dict[str, Any]:
    """Update the workspaces configuration in the config file.

    This function uses file locking to prevent race conditions when multiple
    processes try to update the workspace configuration simultaneously.

    Args:
        workspace_modifier_fn: A function that takes the current workspaces
            dict and modifies it in-place. This ensures all read-modify-write
            operations happen atomically inside the lock. It may return a
            function that writes access policies; it runs after the save,
            still inside the lock.

    Returns:
        The updated workspaces configuration.
    """
    # Distributed config lock: serializes config read-modify-write across worker
    # processes.
    try:
        with skypilot_config.get_skypilot_config_lock(
                _WORKSPACE_CONFIG_LOCK_TIMEOUT_SECONDS):
            # Reload from the backing store INSIDE the lock. to_dict() returns
            # this process's in-memory config, which is stale w.r.t. writes
            # committed by others; without this reload the read-modify-
            # write below is computed from a stale snapshot.
            skypilot_config.reload_config()
            # Read the current (freshly reloaded) config inside the lock.
            current_config = skypilot_config.to_dict()
            current_workspaces = current_config.get('workspaces', {}).copy()
            old_workspaces = copy.deepcopy(current_workspaces)

            # Apply the modification inside the lock
            write_policies = workspace_modifier_fn(current_workspaces)
            _check_workspace_names_unique(old_workspaces, current_workspaces)

            # Update the config with the modified workspaces
            current_config['workspaces'] = current_workspaces

            # Write the configuration back to the file
            skypilot_config.update_api_server_config_no_lock(current_config)
            # Policies commit at once, so write them only once the save (and
            # its validators) went through.
            if write_policies is not None:
                write_policies()
            # This request may have read the workspaces before the write (e.g.
            # a permission check); the create-time `sky check` must see them.
            _load_workspaces.cache_clear()
            workspaces_for_user.cache_clear()

            return current_workspaces
    except locks.LockTimeout as e:
        raise RuntimeError(
            'Failed to update workspace configuration due to a timeout '
            'when trying to acquire the config lock. This may '
            'indicate another SkyPilot process is currently updating the '
            'configuration. Please try again.') from e


def _without_access_and_name(config: Dict[str, Any]) -> Dict[str, Any]:
    # Plugin-registered access-only properties are as safe to change as
    # `allowed_users`: they add or remove no infra.
    access_fields = set(_ACCESS_AND_NAME_FIELDS)
    access_fields |= schemas.access_only_workspace_properties()
    stripped = {k: v for k, v in config.items() if k not in access_fields}
    # Allowed queues are left out. An empty cloud or quota block counts as
    # no block.
    for cloud in ('kubernetes', 'slurm'):
        if cloud not in stripped:
            continue
        cloud_config = dict(stripped.pop(cloud) or {})
        quota = {
            k: v
            for k, v in (cloud_config.pop('quota', None) or {}).items()
            if k != 'allowed_queues'
        }
        if quota:
            cloud_config['quota'] = quota
        if cloud_config:
            stripped[cloud] = cloud_config
    return stripped


def _check_workspace_names_unique(old_workspaces: Dict[str, Any],
                                  new_workspaces: Dict[str, Any]) -> None:
    """Raises if this write lets one string name two workspaces.

    A name may not equal another workspace's name or id, and a new id may not
    equal another workspace's name, so a typed reference always resolves to
    one workspace. Only workspaces whose name or id appeared or changed in
    this write are checked, so a clash left by a hand-edited config never
    blocks unrelated writes (e.g. membership sync).
    """
    default_id = constants.SKYPILOT_DEFAULT_WORKSPACE
    names = {
        workspace_id:
        skypilot_config.get_workspace_name(workspace_id, new_workspaces)
        for workspace_id in set(new_workspaces) | {default_id}
    }
    old_ids = set(old_workspaces) | {default_id}
    for workspace_id, name in names.items():
        if workspace_id not in old_ids:
            for other_id, other_name in names.items():
                if other_id != workspace_id and other_name == workspace_id:
                    raise ValueError(
                        f'Workspace id {workspace_id!r} is already the name '
                        f'of workspace {other_id!r}.')
        elif skypilot_config.get_workspace_name(workspace_id,
                                                old_workspaces) == name:
            continue
        for other_id, other_name in names.items():
            if other_id == workspace_id:
                continue
            if other_name == name:
                raise ValueError(f'Workspace {name!r} already exists.')
            if other_id == name:
                # A legacy workspace's id is its original name: it stays
                # taken (and keeps resolving to that workspace) after a rename.
                raise ValueError(
                    f'Workspace name {name!r} is the id of workspace '
                    f'{other_name!r}; choose another name.')


def _validate_workspace_config(
        workspace_name: str,
        workspace_config: Dict[str, Any],
        current_config: Optional[Dict[str, Any]] = None) -> None:
    """Validate the workspace configuration.

    `current_config` is the stored config this one replaces, if any.
    """
    workspace_schema = schemas.get_config_schema(
    )['properties']['workspaces']['additionalProperties']
    display_name = workspace_config.get('name') if isinstance(
        workspace_config.get('name'),
        str) else skypilot_config.get_workspace_name(workspace_name)
    try:
        common_utils.validate_schema(
            workspace_config, workspace_schema,
            f'Invalid configuration for workspace {display_name!r}: ')
    except exceptions.InvalidSkyPilotConfigError as e:
        # We need to replace this exception with a ValueError because: a) it is
        # more user-friendly and b) it will not be caught by the try-except by
        # the caller the may cause confusion.
        raise ValueError(str(e)) from e
    # Only a changed name is checked, so a hand-edited stored name does not
    # block membership writes to that workspace.
    if (current_config is None or
            current_config.get('name') != workspace_config.get('name')):
        _validate_workspace_name_field(workspace_name, workspace_config)


def _validate_workspace_name_field(workspace_id: str,
                                   workspace_config: Dict[str, Any]) -> None:
    name = workspace_config.get('name')
    if name is None:
        return
    # 'default' is also a literal fallback and a hard-coded id in callers, so
    # it keeps its name.
    if (workspace_id == constants.SKYPILOT_DEFAULT_WORKSPACE and
            name != workspace_id):
        raise ValueError(f'The {workspace_id!r} workspace cannot be renamed.')
    common_utils.check_workspace_name_is_valid(name)


def _extract_k8s_allowed_contexts(
        config: Dict[str, Any]) -> Tuple[Dict[str, Any], Any]:
    """Split out kubernetes.allowed_contexts from a workspace config.

    Returns a tuple of (config_without_that_field, allowed_contexts_value). The
    value is None when the field is absent. An empty or null kubernetes block
    is dropped from the returned config, so `{}` and
    `{'kubernetes': {'allowed_contexts': [...]}}` differ only in the value.
    The input config is not mutated.
    """
    # The kubernetes block may be missing or explicitly null (e.g. a bare
    # `kubernetes:` in YAML), so guard against non-dict values.
    kubernetes_config = config.get('kubernetes')
    allowed_contexts = None
    remaining = dict(config)
    if isinstance(kubernetes_config, dict):
        allowed_contexts = kubernetes_config.get('allowed_contexts')
        remaining['kubernetes'] = {
            k: v
            for k, v in kubernetes_config.items()
            if k != 'allowed_contexts'
        }
    if not remaining.get('kubernetes'):
        remaining.pop('kubernetes', None)
    return remaining, allowed_contexts


def _is_additive_contexts(current_allowed_contexts: Any,
                          new_allowed_contexts: Any) -> bool:
    """Return True if allowed_contexts only grew (no existing context dropped).

    Additive cases:
    - list -> list where the old contexts are a subset of the new contexts.
    - list -> 'all' (broadening to every kubeconfig context).

    Everything else (no change, 'all' -> list, absent/None on either side,
    removals, or reorders that drop a context) is not additive.
    """
    if current_allowed_contexts == new_allowed_contexts:
        return False
    # list -> 'all' is broadening.
    if new_allowed_contexts == 'all':
        return isinstance(current_allowed_contexts, list)
    # list -> list must keep old as a subset of new.
    if (isinstance(current_allowed_contexts, list) and
            isinstance(new_allowed_contexts, list)):
        return set(current_allowed_contexts).issubset(set(new_allowed_contexts))
    return False


def _narrows_allowed_queues(current_config: Dict[str, Any],
                            new_config: Dict[str, Any]) -> bool:
    """Whether the change drops a queue from the allowed queues, or starts
    limiting queues."""
    for cloud in ('kubernetes', 'slurm'):
        old = ((current_config.get(cloud) or {}).get('quota') or
               {}).get('allowed_queues')
        new = ((new_config.get(cloud) or {}).get('quota') or
               {}).get('allowed_queues')
        if new is not None and (old is None or not set(old) <= set(new)):
            return True
    return False


def _compare_workspace_configs(
    current_config: Dict[str, Any],
    new_config: Dict[str, Any],
    resolver: Optional[user_resolver.UserResolver] = None,
) -> WorkspaceConfigComparison:
    """Compare current and new workspace configurations.

    Args:
        current_config: The current workspace configuration.
        new_config: The new workspace configuration.
        resolver: Optional shared ``UserResolver`` so batch callers don't
            re-fetch ``get_all_users()`` / ``get_users_for_role(ADMIN)``
            per workspace. If not provided, a transient resolver is built
            internally.

    Returns:
        WorkspaceConfigComparison object containing the comparison results.
    """
    # Get private settings
    private_old = current_config.get('private', False)
    private_new = new_config.get('private', False)
    private_changed = private_old != private_new

    if resolver is None:
        resolver = user_resolver.UserResolver()
    admin_user_ids = resolver.admin_user_ids
    # Get allowed users (resolve to user IDs for comparison).
    # Routed through the free helper so test seams that patch
    # ``workspaces_utils.get_workspace_users`` keep working.
    allowed_users_old = (workspaces_utils.get_workspace_users(
        current_config, resolver=resolver) if private_old else [])
    allowed_users_old += admin_user_ids
    allowed_users_new = (workspaces_utils.get_workspace_users(
        new_config, resolver=resolver) if private_new else [])
    allowed_users_new += admin_user_ids

    # Convert to sets for easier comparison
    old_users_set = set(allowed_users_old)
    new_users_set = set(allowed_users_new)

    allowed_users_changed = old_users_set != new_users_set
    removed_users = list(old_users_set - new_users_set)
    added_users = list(new_users_set - old_users_set)

    # Check if only user access related fields changed. `read_access`
    # is an access-control field like `private`/`allowed_users`: changing it
    # adds/removes no member and touches no infra, so it must not be treated
    # as an "other" change that requires the workspace to have no active
    # resources. Exclude it here so a read_access-only change is
    # classified as a (safe) user-access change. A rename (`name`) is equally
    # safe.
    current_without_access = _without_access_and_name(current_config)
    new_without_access = _without_access_and_name(new_config)

    only_user_access_changes = current_without_access == new_without_access

    # Extract kubernetes.allowed_contexts once, getting back both the remaining
    # config and the value. Same pattern as above: if the remaining configs are
    # equal, then allowed_contexts is the ONLY non-user-access change (fails
    # fast on namespace, context_configs, other clouds, etc.).
    current_without_contexts, current_allowed_contexts = (
        _extract_k8s_allowed_contexts(current_without_access))
    new_without_contexts, new_allowed_contexts = (
        _extract_k8s_allowed_contexts(new_without_access))
    only_contexts_changed = (current_without_contexts == new_without_contexts
                             and
                             current_allowed_contexts != new_allowed_contexts)
    additive_allowed_contexts = (only_contexts_changed and
                                 _is_additive_contexts(current_allowed_contexts,
                                                       new_allowed_contexts))
    # An explicit list is the new allowed set as written. Other values resolve
    # through the global config and the kubeconfig, so keep the full check.
    narrowed_allowed_contexts = (list(new_allowed_contexts) if (
        only_contexts_changed and not additive_allowed_contexts and
        isinstance(new_allowed_contexts, list)) else None)

    # Dropping a queue needs the workspace to have no active resources.
    # TODO(amithadke): Only refuse when active work is in a removed queue, not
    # when the workspace has any active work.
    if _narrows_allowed_queues(current_config, new_config):
        only_user_access_changes = False
        additive_allowed_contexts = False
        narrowed_allowed_contexts = None

    return WorkspaceConfigComparison(
        only_user_access_changes=only_user_access_changes,
        private_changed=private_changed,
        private_old=private_old,
        private_new=private_new,
        allowed_users_changed=allowed_users_changed,
        allowed_users_old=allowed_users_old,
        allowed_users_new=allowed_users_new,
        removed_users=removed_users,
        added_users=added_users,
        additive_allowed_contexts=additive_allowed_contexts,
        narrowed_allowed_contexts=narrowed_allowed_contexts)


def _validate_workspace_config_changes_with_lock(
    workspace_name: str,
    current_config: Dict[str, Any],
    new_config: Dict[str, Any],
    resources: Optional[resource_checker.ResourceSnapshot] = None,
    resolver: Optional[user_resolver.UserResolver] = None,
) -> None:
    lock_id = backend_utils.workspace_lock_id(workspace_name)
    lock_timeout = backend_utils.WORKSPACE_LOCK_TIMEOUT_SECONDS
    try:
        with locks.get_lock(lock_id, lock_timeout):
            # Validate the configuration changes based on active resources
            _validate_workspace_config_changes(workspace_name,
                                               current_config,
                                               new_config,
                                               resources=resources,
                                               resolver=resolver)
    except locks.LockTimeout as e:
        raise RuntimeError(
            f'Failed to validate workspace '
            f'{skypilot_config.get_workspace_name(workspace_name)!r} due to '
            'a timeout when trying to access database. Please '
            f'try again or manually remove the lock at {lock_id}. '
            f'{common_utils.format_exception(e)}') from None


def _quote_users(names: List[str]) -> str:
    return ', '.join(repr(name) for name in names)


def _validate_workspace_config_changes(
    workspace_name: str,
    current_config: Dict[str, Any],
    new_config: Dict[str, Any],
    resources: Optional[resource_checker.ResourceSnapshot] = None,
    resolver: Optional[user_resolver.UserResolver] = None,
) -> None:
    """Validate workspace configuration changes based on active resources.

    This function implements the logic:
    - If only allowed_users or private changed, or the only non-user-access
      change is an additive kubernetes.allowed_contexts change:
      - If private changed from true to false: allow it
      - If private changed from false to true: check that all active resources
        belong to allowed_users
      - If private didn't change: check that removed users don't have active
        resources
    - Otherwise: check that workspace has no active resources

    Additive kubernetes.allowed_contexts changes (old contexts remain a subset
    of the new contexts) are safe because every existing context stays allowed,
    so running clusters and jobs keep resolving to a still-allowed context.
    Narrowing it to an explicit list only checks that no active resource runs
    on, or may still launch onto, a context outside the list; then the
    user-access checks run as above.

    Args:
        workspace_name: The name of the workspace.
        current_config: The current workspace configuration.
        new_config: The new workspace configuration.
        resources: Optional shared ``ResourceSnapshot`` covering this
            workspace. Batch callers build one
            ``ResourceSnapshot.fetch_for_workspaces`` and pass it
            through so the per-workspace slice is taken from the
            snapshot's index instead of fetching per call.
        resolver: Optional shared ``UserResolver`` (see
            ``_compare_workspace_configs``).

    Raises:
        ValueError: If the configuration change is not allowed due to active
        resources.
    """
    ws_name = skypilot_config.get_workspace_name(workspace_name)
    ws_label = skypilot_config.workspace_label(workspace_name)
    config_comparison = _compare_workspace_configs(current_config,
                                                   new_config,
                                                   resolver=resolver)

    if (config_comparison.only_user_access_changes or
            config_comparison.additive_allowed_contexts or
            config_comparison.narrowed_allowed_contexts is not None):
        # Only user access settings changed, and/or allowed_contexts changed.
        # Growing it is safe for active resources, narrowing it is checked
        # against their contexts; still run the user-access validation below
        # (a no-op when only contexts changed).
        if config_comparison.narrowed_allowed_contexts is not None:
            logger.info(
                f'Workspace {ws_label} narrows Kubernetes allowed_contexts to '
                f'{config_comparison.narrowed_allowed_contexts}. Checking that '
                'no active resource runs on another context.')
            resource_checker.check_no_active_resources_outside_k8s_contexts(
                workspace_name,
                config_comparison.narrowed_allowed_contexts,
                resources=resources)
        if config_comparison.additive_allowed_contexts:
            logger.info(
                f'Workspace {ws_label} only adds Kubernetes '
                'allowed_contexts; existing contexts remain allowed. Skipping '
                'the active-resource check for this change.')
        if config_comparison.private_changed:
            if (config_comparison.private_old and
                    not config_comparison.private_new):
                # Changed from private to public - always allow
                logger.info(f'Workspace {ws_label} changed from private to'
                            f' public.')
                return
            elif (not config_comparison.private_old and
                  config_comparison.private_new):
                # Changed from public to private - check that all active
                # resources belong to the new allowed users
                logger.info(
                    f'Workspace {ws_label} changed from public to'
                    f' private. Checking that all active resources belong'
                    f' to allowed users.')

                error_summary, missed_users_names, _ = (
                    resource_checker.check_users_workspaces_active_resources(
                        config_comparison.allowed_users_new, [workspace_name],
                        resources=resources))
                if error_summary:
                    users = _quote_users(missed_users_names)
                    if len(missed_users_names) == 1:
                        reason = (f'the user {users} is not in allowed_users '
                                  'but has')
                        advice = ('add the user to allowed_users, or '
                                  'terminate these resources first')
                    elif missed_users_names:
                        reason = (f'the users {users} are not in '
                                  'allowed_users but have')
                        advice = ('add the users to allowed_users, or '
                                  'terminate these resources first')
                    else:
                        # The owners are gone from the user table, so they
                        # cannot be added to allowed_users.
                        reason = 'users not in allowed_users have'
                        advice = 'terminate these resources first'
                    raise ValueError(
                        f'Cannot change workspace {ws_name!r} to private '
                        f'because {reason} {error_summary}. Please {advice}.')
        else:
            # Private setting didn't change, but allowed_users changed
            if (config_comparison.allowed_users_changed and
                    config_comparison.removed_users):
                # Check that removed users don't have active resources.
                # Resources of other non-members do not block the removal.
                logger.info(f'Checking that removed users'
                            f' {config_comparison.removed_users} do not have'
                            f' active resources in workspace {ws_label}.')
                error_summary, error_user_names, _ = (
                    resource_checker.check_users_workspaces_active_resources(
                        config_comparison.allowed_users_new, [workspace_name],
                        resources=resources,
                        owners=config_comparison.removed_users))
                if error_summary:
                    if len(error_user_names) == 1:
                        target = f'user {_quote_users(error_user_names)}'
                        who, has = 'the user', 'has'
                    else:
                        target = f'users {_quote_users(error_user_names)}'
                        who, has = 'the users', 'have'
                    raise ValueError(
                        f'Cannot remove {target} from workspace {ws_name!r} '
                        f'because {who} {has} {error_summary}. Please '
                        f'terminate these resources first, or keep {who} in '
                        'allowed_users.')
    else:
        # Other configuration changes - check that workspace has no active
        # resources
        logger.info(f'Non-user-access configuration changes detected for'
                    f' workspace {ws_label}. Checking that workspace has'
                    f' no active resources.')
        resource_checker.check_no_active_resources_for_workspaces(
            [(workspace_name, 'update')], resources=resources)


def _check_expected_workspace_config(
        workspaces: Dict[str, Any], workspace_name: str,
        expected_config: Optional[Dict[str, Any]]) -> None:
    """Raises WorkspaceConfigConflictError if the workspace moved on.

    A no-op when ``expected_config`` is None. A workspace that no longer
    exists is a conflict too, even if the expected config was empty, except
    the default workspace, which exists implicitly as ``{}`` when it isn't in
    the stored config (see `_load_workspaces`).
    """
    if expected_config is None:
        return
    if workspace_name in workspaces:
        current = workspaces[workspace_name] or {}
    elif workspace_name == constants.SKYPILOT_DEFAULT_WORKSPACE:
        current = {}
    else:
        current = None
    if current is None or current != expected_config:
        raise exceptions.WorkspaceConfigConflictError(
            f'Workspace {workspace_name!r} was changed since this update '
            'was prepared. Reload it and apply your changes again.')


@usage_lib.entrypoint
def update_workspace(
        workspace_name: str,
        config: Dict[str, Any],
        expected_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Updates a specific workspace configuration.

    Args:
        workspace_name: The name of the workspace to update.
        config: The new configuration for the workspace.
        expected_config: The configuration this update was based on. If set
            and the workspace no longer holds it when the config lock is
            taken, nothing is written and WorkspaceConfigConflictError is
            raised, so a concurrent change is never silently overwritten.

    Returns:
        The updated workspaces configuration.

    Raises:
        ValueError: If the workspace configuration is invalid, or if there are
            active clusters or managed jobs that prevent the configuration
            change.
            The validation logic depends on what changed:
            - If only allowed_users or private changed:
              - Private true->false: Always allowed
              - Private false->true: All active resources must belong to
                allowed_users
              - allowed_users changes: Removed users must not have active
                resources
            - Other changes: Workspace must have no active resources
        FileNotFoundError: If the config file cannot be found.
        PermissionError: If the config file cannot be written.
        WorkspaceConfigConflictError: If ``expected_config`` is set and the
            workspace was changed since.
    """
    if expected_config is not None:
        # This process's config may predate a write handled elsewhere (another
        # worker or server); refresh it so the early conflict check below
        # doesn't report a conflict against a stale copy.
        skypilot_config.safe_reload_config()
    # Get the current workspace configuration for comparison
    current_workspaces = skypilot_config.get_nested(('workspaces',),
                                                    default_value={})
    current_config = current_workspaces.get(workspace_name, {})
    _validate_workspace_config(workspace_name, config, current_config)

    # Before the active-resource validation, so an outdated draft is reported
    # as a conflict rather than as a validation error about changes it only
    # appears to make. Checked again under the config lock below.
    _check_expected_workspace_config(current_workspaces, workspace_name,
                                     expected_config)
    _validate_workspace_config_changes_with_lock(workspace_name, current_config,
                                                 config)

    def update_workspace_fn(workspaces: Dict[str, Any]) -> _PolicyWriter:
        """Function to update workspace inside the lock."""
        _check_expected_workspace_config(workspaces, workspace_name,
                                         expected_config)
        workspaces[workspace_name] = config
        users = workspaces_utils.get_workspace_users(config)
        return lambda: permission.permission_service.update_workspace_policy(
            workspace_name, users)

    # Use the internal helper function to save
    result = _update_workspaces_config(update_workspace_fn)

    # A rename or access change touches no cloud config, so skip the
    # (slow) re-check.
    if (_without_access_and_name(current_config) == _without_access_and_name(
            config)):
        return result

    # Validate the workspace by running sky check for it
    try:
        sky_check.check(quiet=True, workspace=workspace_name)
    except Exception as e:  # pylint: disable=broad-except
        label = skypilot_config.workspace_label(workspace_name)
        logger.warning(f'Workspace {label} configuration saved but '
                       f'validation check failed: {e}')
        # Don't fail the update if the check fails, just warn

    return result


def _new_workspace_id(workspaces: Dict[str, Any]) -> str:
    names = {
        skypilot_config.get_workspace_name(workspace_id, workspaces)
        for workspace_id in workspaces
    }
    while True:
        workspace_id = f'ws-{secrets.token_hex(6)}'
        if workspace_id not in workspaces and workspace_id not in names:
            return workspace_id


@usage_lib.entrypoint
def create_workspace(workspace_name: str, config: Dict[str,
                                                       Any]) -> Dict[str, Any]:
    """Creates a new workspace configuration.

    The workspace gets a generated id (its key in `workspaces:`), and
    `workspace_name` is stored as its user-facing `name`.

    Args:
        workspace_name: The name of the workspace to create.
        config: The configuration for the new workspace.

    Returns:
        The updated workspaces configuration, keyed by workspace id.

    Raises:
        ValueError: If the workspace already exists or configuration is invalid.
        FileNotFoundError: If the config file cannot be found.
        PermissionError: If the config file cannot be written.
    """
    # Validate the workspace name
    if not workspace_name or not isinstance(workspace_name, str):
        raise ValueError('Workspace name must be a non-empty string.')
    common_utils.check_workspace_name_is_valid(workspace_name)

    config = dict(config, name=workspace_name)
    _validate_workspace_config(workspace_name, config)
    created_ids: List[str] = []

    def create_workspace_fn(workspaces: Dict[str, Any]) -> _PolicyWriter:
        """Function to create workspace inside the lock."""
        workspace_id = _new_workspace_id(workspaces)
        workspaces[workspace_id] = config
        users = workspaces_utils.get_workspace_users(config)
        created_ids.append(workspace_id)
        return lambda: permission.permission_service.add_workspace_policy(
            workspace_id, users)

    # Use the internal helper function to save
    result = _update_workspaces_config(create_workspace_fn)
    workspace_id = created_ids[-1]

    # Validate the workspace by running sky check for it
    try:
        sky_check.check(quiet=True, workspace=workspace_id)
    except Exception as e:  # pylint: disable=broad-except
        label = skypilot_config.workspace_label(workspace_id)
        logger.warning(f'Workspace {label} configuration saved but '
                       f'validation check failed: {e}')
        # Don't fail the update if the check fails, just warn

    return result


@usage_lib.entrypoint
def delete_workspace(workspace_name: str) -> Dict[str, Any]:
    """Deletes a workspace configuration.

    Args:
        workspace_name: The name of the workspace to delete.

    Returns:
        The updated workspaces configuration.

    Raises:
        ValueError: If the workspace doesn't exist, is the default workspace,
                   or has active clusters or managed jobs.
        FileNotFoundError: If the config file cannot be found.
        PermissionError: If the config file cannot be written.
    """
    # Prevent deletion of default workspace
    if workspace_name == constants.SKYPILOT_DEFAULT_WORKSPACE:
        raise ValueError(f'Cannot delete the default workspace '
                         f'{constants.SKYPILOT_DEFAULT_WORKSPACE!r}.')

    # Check if workspace exists
    current_workspaces = get_workspaces()
    if workspace_name not in current_workspaces:
        raise ValueError(f'Workspace {workspace_name!r} does not exist.')

    # Check for active clusters and managed jobs in the workspace
    resource_checker.check_no_active_resources_for_workspaces([(workspace_name,
                                                                'delete')])

    def delete_workspace_fn(workspaces: Dict[str, Any]) -> _PolicyWriter:
        """Function to delete workspace inside the lock."""
        if workspace_name not in workspaces:
            raise ValueError(f'Workspace {workspace_name!r} does not exist.')
        del workspaces[workspace_name]
        return lambda: permission.permission_service.remove_workspace_policy(
            workspace_name)

    # Use the internal helper function to save
    return _update_workspaces_config(delete_workspace_fn)


# =========================
# = Config Management =
# =========================


@usage_lib.entrypoint
def get_config() -> Dict[str, Any]:
    """Returns the entire SkyPilot configuration.

    Returns:
        The complete SkyPilot configuration as a dictionary.
    """
    return skypilot_config.to_dict()


@usage_lib.entrypoint
def update_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Updates the entire SkyPilot configuration.

    Writes the config and updates workspace permission policies. Does not
    run `sky check`; `sky.workspaces.server.schedule_update_config`
    schedules that as a follow-up request.

    Args:
        config: The new configuration to save.

    Returns:
        The updated configuration.

    Raises:
        ValueError: If the configuration is invalid, or if there are
            active clusters or managed jobs in workspaces being modified.
        FileNotFoundError: If the config file cannot be found.
        PermissionError: If the config file cannot be written.
    """
    # Validate the configuration using the schema
    try:
        common_utils.validate_schema(config, schemas.get_config_schema(),
                                     'Invalid SkyPilot configuration: ')
    except exceptions.InvalidSkyPilotConfigError as e:
        raise ValueError(str(e)) from e

    # Check for API server changes and validate them
    current_config = skypilot_config.to_dict()
    if current_config == config:
        # Nothing to save, but the save that stored this config may have
        # failed its policy write; retrying it must repair that.
        _save_config_and_sync_members(None)
        return config

    current_endpoint = current_config.get('api_server', {}).get('endpoint')
    new_endpoint = config.get('api_server', {}).get('endpoint')
    if current_endpoint != new_endpoint:
        raise ValueError('API server endpoint should not be changed to avoid '
                         'unexpected behavior.')

    # Check for workspace changes and validate them
    current_workspaces = current_config.get('workspaces', {})
    new_workspaces = config.get('workspaces', {})

    # Collect all workspaces that need to be checked for active resources
    workspaces_to_check: List[Tuple[str, str]] = []
    # One fetch for every changed or deleted workspace, made only if a check
    # needs it.
    resources = resource_checker.ResourceSnapshot.deferred_for_workspaces([
        name for name in current_workspaces
        if current_workspaces[name] != new_workspaces.get(name)
    ])

    # Check each workspace that is being modified
    for workspace_name, new_workspace_config in new_workspaces.items():
        if workspace_name not in current_workspaces:
            # Validate names for newly added workspaces only (not existing
            # ones, for backward compatibility with pre-validation names).
            common_utils.check_workspace_name_is_valid(workspace_name)
            _validate_workspace_name_field(workspace_name, new_workspace_config)
            continue

        current_workspace_config = current_workspaces.get(workspace_name, {})

        # If workspace configuration is changing, validate and mark for checking
        if current_workspace_config != new_workspace_config:
            _validate_workspace_config(workspace_name, new_workspace_config,
                                       current_workspace_config)
            _validate_workspace_config_changes_with_lock(
                workspace_name,
                current_workspace_config,
                new_workspace_config,
                resources=resources)

    # Check for workspace deletions
    for workspace_name in current_workspaces:
        if workspace_name not in new_workspaces:
            # Workspace is being deleted
            if workspace_name == constants.SKYPILOT_DEFAULT_WORKSPACE:
                raise ValueError(f'Cannot delete the default workspace '
                                 f'{constants.SKYPILOT_DEFAULT_WORKSPACE!r}.')
            workspaces_to_check.append((workspace_name, 'delete'))

    # Check all workspaces for active resources in one efficient call. It
    # reuses the snapshot above rather than refetching: racing creates are an
    # accepted gap here, as on every other path.
    resource_checker.check_no_active_resources_for_workspaces(
        workspaces_to_check, resources=resources)

    _save_config_and_sync_members(config)

    # The `sky check` that refreshes the enabled-clouds cache for the new
    # config is scheduled as a separate request by
    # sky/workspaces/server.py::schedule_update_config, gated on this
    # request succeeding, so the save does not wait on probing every cloud.
    # Callers that schedule this function as a request should go through
    # that helper to keep the follow-up check.
    return config


def check_workspace_permission(
        user: models.User,
        workspace: str,
        action: str = workspace_constants.WORKSPACE_ACTION_WRITE,
        workspace_ref: Optional[str] = None) -> None:
    """Checks that a user has permission to access the given workspace.

    Args:
        user: The user making the request.
        workspace: The workspace name to check.
        action: 'write' (default, membership) or 'read' (also satisfied by a
            read-only workspace).
        workspace_ref: What the user typed for this workspace, shown in the
            error instead of the id. Never the stored name: the caller may
            not be allowed to see it.

    Raises:
        PermissionDeniedError: If the user does not have permission to access
            the workspace.
    """
    if not permission.permission_service.check_workspace_permission(
            user.id, workspace, action=action):
        raise exceptions.PermissionDeniedError(
            f'User {user.name} ({user.id}) does not have '
            f'permission to access workspace {workspace_ref or workspace!r}')


def reject_request_for_unauthorized_workspace(
        user: models.User,
        action: str = workspace_constants.WORKSPACE_ACTION_WRITE,
        workspace_ref: Optional[str] = None) -> None:
    """Rejects a request that has no permission to access active workspace.

    Args:
        user: The user making the request.
        action: 'write' (default) requires membership of the active workspace
            (used for resource-creating / mutating requests, which write into
            the active workspace). 'read' also accepts a read-only workspace,
            so a non-member whose active workspace is read-only (e.g. a user
            whose only accessible workspaces are read-only) can still issue
            read requests.
        workspace_ref: What the user typed for the active workspace, for the
            error message.

    Raises:
        PermissionDeniedError: If the user does not have permission to access
            the active workspace.
    """
    check_workspace_permission(user,
                               skypilot_config.get_active_workspace(),
                               action=action,
                               workspace_ref=workspace_ref)


def check_cluster_write_permission(user: models.User,
                                   cluster_name: str) -> None:
    """Checks a user may perform a mutating operation on an existing cluster.

    Unlike ``reject_request_for_unauthorized_workspace``, which checks the
    request's *active* workspace, this checks the workspace the target cluster
    actually belongs to. Mutating an existing cluster (down/stop/start/
    autostop/cancel/exec/ssh) must be gated by that cluster's own workspace,
    not the caller's active workspace: the active workspace is resolved from
    the caller's own context and may differ from where the cluster lives, so
    the active-workspace check does not protect the cluster.

    A missing cluster is left to the caller's own not-found handling (there is
    no workspace to enforce), so this does not raise for unknown names.

    Args:
        user: The user making the request.
        cluster_name: The target cluster.

    Raises:
        PermissionDeniedError: If the user cannot access the cluster's
            workspace, or the cluster is server-owned and the user is not an
            admin.
    """
    check_server_owned_cluster_permission(user, cluster_name)
    workspace = global_user_state.get_cluster_workspace(cluster_name)
    if workspace is None:
        return
    # The user named the cluster, not its workspace, which they may not be
    # allowed to see.
    if not permission.permission_service.check_workspace_permission(
            user.id, workspace,
            action=workspace_constants.WORKSPACE_ACTION_WRITE):
        raise exceptions.PermissionDeniedError(
            f'User {user.name} ({user.id}) does not have permission to access '
            f'the workspace of cluster {cluster_name!r}')


def check_server_owned_cluster_permission(user: models.User,
                                          cluster_name: str) -> None:
    """Checks a user may act on a cluster name the API server owns.

    Controllers and plugin-registered names are shared infrastructure, so
    only admins may operate on them. The check is by name,
    whether or not the cluster exists, so a non-admin cannot take such a name
    before the server launches it.

    Raises:
        PermissionDeniedError: If the name is server-owned and the user is not
            an admin.
    """
    # Name first: is_admin reloads the policy.
    if (common.is_server_owned_cluster(cluster_name) and
            not permission.is_admin(user.id)):
        raise exceptions.PermissionDeniedError(
            f'Cluster {cluster_name!r} is managed by the API server; only '
            'admins can operate on it.')


def check_volume_write_permission(user: models.User, volume_name: str) -> None:
    """Checks a user may delete or mount an existing volume.

    The volume counterpart of ``check_cluster_write_permission``: gated by the
    workspace the volume belongs to, not the caller's active workspace. A
    missing volume is left to the caller's own not-found handling.

    Raises:
        PermissionDeniedError: If the user cannot write to the volume's
            workspace.
    """
    record = global_user_state.get_volume_by_name(volume_name)
    if record is None:
        return
    # Volumes recorded before workspaces existed belong to the default one.
    workspace = (record.get('workspace') or
                 constants.SKYPILOT_DEFAULT_WORKSPACE)
    if not permission.permission_service.check_workspace_permission(
            user.id, workspace,
            action=workspace_constants.WORKSPACE_ACTION_WRITE):
        raise exceptions.PermissionDeniedError(
            f'User {user.name} ({user.id}) does not have permission to access '
            f'the workspace of volume {volume_name!r}')


def _save_config_and_sync_members(config: Optional[Dict[str, Any]]) -> None:
    """Saves `config`, then syncs every workspace's members with it.

    With `config` None, syncs with the stored config instead. Members are
    resolved before anything is saved, so a workspace being changed whose
    members cannot be resolved fails the save; one left unchanged keeps its
    current members.
    """
    try:
        with skypilot_config.get_skypilot_config_lock(
                _WORKSPACE_CONFIG_LOCK_TIMEOUT_SECONDS):
            skypilot_config.reload_config()
            stored = skypilot_config.get_nested(('workspaces',),
                                                default_value={})
            workspaces = dict(
                stored if config is None else config.get('workspaces', {}))
            if config is not None:
                # Check names against the store as of now, not the pre-lock
                # read, so a concurrent create can't slip a duplicate in.
                _check_workspace_names_unique(stored, workspaces)
            workspaces.setdefault(constants.SKYPILOT_DEFAULT_WORKSPACE, {})
            resolver = user_resolver.UserResolver()
            members: Dict[str, List[str]] = {}
            for name, workspace_config in workspaces.items():
                try:
                    members[name] = workspaces_utils.get_workspace_users(
                        workspace_config, resolver)
                except ValueError as e:
                    if stored.get(name, {}) != workspace_config:
                        raise
                    logger.warning(
                        'Keeping the current members of workspace '
                        f'{skypilot_config.workspace_label(name)}: {e}')
            if config is not None:
                skypilot_config.update_api_server_config_no_lock(
                    config_utils.Config.from_dict(config))
            # Every configured workspace, so the members of one this save (or
            # an earlier, failed one) deleted are removed too.
            permission.permission_service.sync_workspace_members(
                members, all_workspaces=workspaces)
    except locks.LockTimeout as e:
        raise RuntimeError(
            'Failed to update configuration due to a timeout '
            'when trying to acquire the config lock. This may '
            'indicate another SkyPilot process is currently updating the '
            'configuration. Please try again.') from e


def is_workspace_private(workspace_config: Dict[str, Any]) -> bool:
    """Check if a workspace is private.

    Args:
        workspace_config: The workspace configuration dictionary.

    Returns:
        True if the workspace is private, False if it's public.
    """
    return workspace_config.get('private', False)


def _write_workspace_policies(policy_users: Dict[str, List[str]],
                              succeeded: List[str],
                              failed: List[Dict[str, Any]]) -> None:
    """Writes the access policies of saved workspaces, one failure each."""
    for workspace_name, users in policy_users.items():
        try:
            permission.permission_service.update_workspace_policy(
                workspace_name, users)
            succeeded.append(workspace_name)
        except Exception as e:  # pylint: disable=broad-except
            logger.exception(
                'Failed to update the access policy of workspace '
                f'{skypilot_config.workspace_label(workspace_name)}')
            failed.append({'workspace_name': workspace_name, 'error': str(e)})


@usage_lib.entrypoint
def batch_add_users_to_workspaces(workspace_names: List[str],
                                  user_ids: List[str]) -> Dict[str, Any]:
    """Adds users to the ``allowed_users`` of multiple private workspaces.

    Per-workspace failures are isolated so a single bad workspace doesn't
    block the rest of the batch. Public workspaces are rejected because
    ``allowed_users`` has no effect there.

    Args:
        workspace_names: Names of workspaces to update.
        user_ids: User IDs to add. Each is written as the username (if it
            uniquely resolves) or the user_id (if there is ambiguity).

    Returns:
        ``{'succeeded': [workspace_name, ...], 'failed': [{
            'workspace_name': ..., 'error': ...
        }, ...]}``.
    """
    if not workspace_names:
        raise ValueError('workspace_names must not be empty')
    if not user_ids:
        raise ValueError('user_ids must not be empty')

    # Resolve each user_id to its preferred allowed_users entry ONCE for the
    # whole batch (avoids O(W * N * M) work where W=workspaces, N=batch,
    # M=total users). UserResolver builds the id->User and name->[ids]
    # maps once so each preferred_entry call is O(1).
    resolver = user_resolver.UserResolver()
    user_id_to_entry: Dict[str, str] = {}
    failed: List[Dict[str, str]] = []
    for user_id in user_ids:
        if user_id in user_id_to_entry:
            continue
        entry = resolver.preferred_entry(user_id)
        if entry is None:
            # User resolution failure is not workspace-scoped; use a
            # placeholder so the UI doesn't render "workspace=" with an
            # empty value.
            failed.append({
                'workspace_name': '-',
                'error': f'User {user_id} does not exist',
            })
            continue
        user_id_to_entry[user_id] = entry

    if not user_id_to_entry:
        return {'succeeded': [], 'failed': failed}

    succeeded: List[str] = []
    policy_users: Dict[str, List[str]] = {}

    def modifier(workspaces: Dict[str, Any]) -> _PolicyWriter:
        for workspace_name in workspace_names:
            try:
                if workspace_name not in workspaces:
                    failed.append({
                        'workspace_name': workspace_name,
                        'error': f'Workspace {workspace_name!r} does not exist',
                    })
                    continue
                current_config = workspaces[workspace_name]
                if not current_config.get('private', False):
                    name = skypilot_config.get_workspace_name(
                        workspace_name, workspaces)
                    failed.append({
                        'workspace_name': workspace_name,
                        'error': (f'Workspace {name!r} is not private; '
                                  'allowed_users has no effect.'),
                    })
                    continue
                current_allowed = list(current_config.get('allowed_users', []))
                # Resolve the currently-listed entries to user_ids so we
                # don't add a duplicate row for users already present under
                # a different form (username vs user_id).
                resolved_current = set(
                    resolver.resolve_workspace_users(current_config))
                new_allowed = list(current_allowed)
                added = False
                for user_id, entry in user_id_to_entry.items():
                    if user_id in resolved_current:
                        continue
                    new_allowed.append(entry)
                    resolved_current.add(user_id)
                    added = True
                if not added:
                    succeeded.append(workspace_name)
                    continue
                new_config = dict(current_config)
                new_config['allowed_users'] = new_allowed
                # Schema check only. The active-resource validation in
                # _validate_workspace_config_changes is a no-op for pure
                # adds (it only fires on removed users / private toggles),
                # so we skip it here.
                _validate_workspace_config(workspace_name, new_config,
                                           current_config)
                workspaces[workspace_name] = new_config
                # resolved_current is the post-add user_id set we just
                # computed, so reuse it instead of re-resolving (which would
                # hit get_all_users() again).
                policy_users[workspace_name] = list(resolved_current)
            except ValueError as e:
                failed.append({
                    'workspace_name': workspace_name,
                    'error': str(e),
                })
            except Exception as e:  # pylint: disable=broad-except
                logger.exception(
                    f'Failed to add users to workspace '
                    f'{skypilot_config.workspace_label(workspace_name)}')
                failed.append({
                    'workspace_name': workspace_name,
                    'error': str(e),
                })
        return functools.partial(_write_workspace_policies, policy_users,
                                 succeeded, failed)

    _update_workspaces_config(modifier)

    return {'succeeded': succeeded, 'failed': failed}


@usage_lib.entrypoint
def batch_remove_users_from_workspaces(
        workspace_names: List[str],
        user_ids: List[str],
        *,
        check_resources: bool = True) -> Dict[str, Any]:
    """Removes users from the ``allowed_users`` of multiple private workspaces.

    Per-workspace failures are isolated. Removal of a user with active
    resources in the workspace is rejected via the existing
    ``_validate_workspace_config_changes`` "removed users" branch.

    Args:
        workspace_names: Names of workspaces to update.
        user_ids: User IDs to remove. Both the user_id and the username
            forms are stripped from each workspace's ``allowed_users``.
        check_resources: If False, a user is removed even while owning
            active resources in the workspace. Only for in-process callers
            that revoke access (identity provider sync); not exposed over
            the API.

    Returns:
        ``{'succeeded': [workspace_name, ...], 'failed': [{
            'workspace_name': ..., 'error': ...
        }, ...]}``.
    """
    if not workspace_names:
        raise ValueError('workspace_names must not be empty')
    if not user_ids:
        raise ValueError('user_ids must not be empty')

    # Build one shared UserResolver for the whole batch so each
    # entries_for / preferred_entry / resolve_workspace_users call is
    # O(1) instead of rebuilding the id->User and name->[ids] maps.
    # Admin user_ids is lazily fetched on first access (used by
    # _compare_workspace_configs inside the per-workspace validation
    # loop below).
    resolver = user_resolver.UserResolver()
    user_entries_map: Dict[str, List[str]] = {}
    failed: List[Dict[str, str]] = []
    for user_id in user_ids:
        # If the user doesn't exist, entries_for returns [user_id]; we
        # still allow removal in case the workspace has a stale entry.
        user_entries_map[user_id] = resolver.entries_for(user_id)

    entries_to_strip: Set[str] = set()
    for entries in user_entries_map.values():
        entries_to_strip.update(entries)

    succeeded: List[str] = []
    # Pre-pass OUTSIDE the global config file lock: validate per-workspace
    # changes (which acquire a per-workspace lock). The single-workspace
    # update_workspace path also validates before acquiring the config
    # file lock, so we match that nesting order to avoid an ABBA deadlock
    # against any caller that holds the workspace lock and waits on the
    # config lock.
    current_config = skypilot_config.to_dict()
    current_workspaces = current_config.get('workspaces', {})
    # Workspaces whose removal passed validation. The actual strip + write is
    # (re)done INSIDE the config lock in the modifier from the fresh config, not
    # from this pre-lock snapshot, so concurrent per-user removals across
    # workers/servers can't clobber each other via a stale read-modify-write.
    validated_changes: Set[str] = set()

    # Fetch active resources for the WHOLE batch of workspaces at most ONCE.
    # Otherwise each per-workspace _validate_workspace_config_changes call
    # would re-query them from scratch (the managed-jobs fetch in
    # particular is a blocking RPC to the controller), giving
    # O(W * (C+J)) instead of O(C+J). Deferred, so a batch that changes
    # nothing fetches nothing.
    resources = resource_checker.ResourceSnapshot.deferred_for_workspaces(
        workspace_names)

    for workspace_name in workspace_names:
        try:
            if workspace_name not in current_workspaces:
                failed.append({
                    'workspace_name': workspace_name,
                    'error': f'Workspace {workspace_name!r} does not exist',
                })
                continue
            current_ws_config = current_workspaces[workspace_name]
            if not current_ws_config.get('private', False):
                name = skypilot_config.get_workspace_name(
                    workspace_name, current_workspaces)
                failed.append({
                    'workspace_name': workspace_name,
                    'error': (f'Workspace {name!r} is not private; '
                              'allowed_users has no effect.'),
                })
                continue
            current_allowed = list(current_ws_config.get('allowed_users', []))
            new_allowed = [
                entry for entry in current_allowed
                if entry not in entries_to_strip
            ]
            if new_allowed == current_allowed:
                succeeded.append(workspace_name)
                continue
            new_ws_config = dict(current_ws_config)
            new_ws_config['allowed_users'] = new_allowed
            _validate_workspace_config(workspace_name, new_ws_config,
                                       current_ws_config)
            if check_resources:
                _validate_workspace_config_changes_with_lock(
                    workspace_name,
                    current_ws_config,
                    new_ws_config,
                    resources=resources,
                    resolver=resolver)
            validated_changes.add(workspace_name)
        except ValueError as e:
            failed.append({
                'workspace_name': workspace_name,
                'error': str(e),
            })
        except Exception as e:  # pylint: disable=broad-except
            logger.exception(
                f'Failed to validate removal from workspace '
                f'{skypilot_config.workspace_label(workspace_name)}')
            failed.append({
                'workspace_name': workspace_name,
                'error': str(e),
            })

    if not validated_changes:
        return {'succeeded': succeeded, 'failed': failed}

    policy_users: Dict[str, List[str]] = {}

    def modifier(workspaces: Dict[str, Any]) -> _PolicyWriter:
        for workspace_name in validated_changes:
            try:
                # Defensive re-check: the workspace might have been deleted
                # between validation and acquiring the file lock.
                if workspace_name not in workspaces:
                    failed.append({
                        'workspace_name': workspace_name,
                        'error': f'Workspace {workspace_name!r} does not exist',
                    })
                    continue
                # Read-modify-write INSIDE the lock from the fresh config, not
                # from the pre-lock snapshot above. Otherwise concurrent
                # removals of different users from the same workspace (e.g.
                # several deprovisions in parallel, across workers/servers)
                # each strip their own user from a stale snapshot and the last
                # writer's full-replace resurrects the users the others removed.
                ws_config = workspaces[workspace_name]
                allowed = list(ws_config.get('allowed_users', []))
                new_allowed = [
                    entry for entry in allowed if entry not in entries_to_strip
                ]
                if new_allowed == allowed:
                    # Already removed by a concurrent op; nothing to do.
                    succeeded.append(workspace_name)
                    continue
                new_ws_config = dict(ws_config)
                new_ws_config['allowed_users'] = new_allowed
                workspaces[workspace_name] = new_ws_config
                # Resolve from the fresh config; the resolver's user maps are
                # already built so this doesn't re-hit get_all_users.
                policy_users[workspace_name] = (
                    resolver.resolve_workspace_users(new_ws_config))
            except Exception as e:  # pylint: disable=broad-except
                logger.exception(
                    f'Failed to apply removal for workspace '
                    f'{skypilot_config.workspace_label(workspace_name)}')
                failed.append({
                    'workspace_name': workspace_name,
                    'error': str(e),
                })
        return functools.partial(_write_workspace_policies, policy_users,
                                 succeeded, failed)

    _update_workspaces_config(modifier)

    return {'succeeded': succeeded, 'failed': failed}


@annotations.lru_cache(scope='request', maxsize=1)
def workspaces_for_user(user_id: str) -> Dict[str, Any]:
    """Returns the workspaces that the user has access to.

    Uses a single batch permission check instead of N per-workspace checks,
    so the API server stays fast with many workspaces.

    Args:
        user_id: The user id to check.

    Returns:
        A map from workspace name to workspace configuration.
    """
    workspaces = _load_workspaces()
    # Visibility, not usability: this endpoint must also return the workspaces
    # that are only read-only-visible to a non-member, so the dashboard can
    # render them with the read-only badge. Consumers that need "where can I
    # create" must filter on the `writable` flag set below.
    #
    # `accessible_names` (read set) is what to show; `writable_names` is where
    # the user may act (a member, or an open workspace) -- read-only workspaces
    # surfaced to non-members are not writable. Both are computed in a single
    # casbin policy scan (this runs on the dashboard's clusters/jobs polling
    # path) rather than two separate `action=` calls.
    accessible_names, writable_names = (
        permission.permission_service.get_workspace_access_sets(
            user_id, set(workspaces.keys())))
    # Whether non-members see each workspace read-only. Computed server-side
    # (not derived client-side from the raw `read_access` field) so the org-wide
    # ``workspace_config.read_access`` fallback is applied: a private workspace
    # with no per-workspace override is still read-only when the global default
    # is ``all``.
    #
    # NOTE: this is not `accessible_names - writable_names` -- a *writable*
    # workspace can also be read-only-visible to non-members, and members need
    # that badge too (it tells them their workspace is visible to others).
    read_only_names = workspaces_utils.get_read_only_workspace_names()
    result: Dict[str, Any] = {}
    for name in accessible_names:
        writable = name in writable_names
        read_only = name in read_only_names
        if not writable:
            # Read-only-visible to a non-member: expose only what the dashboard
            # needs to render the row (the private/read-only badges), NOT the
            # stored config. The raw config carries `allowed_users` (the member
            # roster) and provider/infra settings (e.g. gcp.project_id,
            # kubernetes.allowed_contexts); the read-only-visibility feature is
            # "see the workspace and its workloads", not "read its membership
            # and infra". Members/admins (writable) still get the full config.
            ws_config: Dict[str, Any] = {
                'writable': False,
                'read_only': read_only,
            }
            if workspaces[name].get('private') is not None:
                ws_config['private'] = workspaces[name]['private']
            if workspaces[name].get('name') is not None:
                ws_config['name'] = workspaces[name]['name']
        else:
            # Copy so the request-cached config isn't mutated with computed
            # state.
            ws_config = dict(workspaces[name])
            ws_config['writable'] = True
            ws_config['read_only'] = read_only
        result[name] = ws_config
    return result


# ===========================
# = Per-user default workspace
# ===========================


@dataclass
class WorkspaceResolution:
    """Outcome of resolve_workspace_for_user().

    workspace: the resolved workspace name to use.
    source: where it came from — one of WORKSPACE_SOURCE_*. Surfaced by
        server logs, and the dashboard so users see why the
        chosen workspace landed where it did.
    note: optional human-readable explanation (e.g. "preferred 'team-a' not
        accessible") used when there is drift between what the user set and
        what we resolved.
    """
    workspace: str
    source: str
    note: Optional[str] = None


def set_user_preferred_workspace(user: models.User,
                                 workspace: Optional[str],
                                 workspace_ref: Optional[str] = None) -> None:
    """Sets (or clears with None) the user's preferred workspace.

    Validates that the target workspace exists AND that the user has access
    to it before writing. A future admin-assignment endpoint can share this
    setter by passing the target user (not the caller) as the user arg.

    Raises:
        ValueError: target workspace does not exist.
        exceptions.PermissionDeniedError: user lacks access to the workspace.
    """
    if workspace is None:
        global_user_state.set_user_preferred_workspace(user.id, None)
        return

    workspaces = _load_workspaces()
    if workspace not in workspaces:
        raise ValueError(f'Workspace {workspace!r} does not exist.')
    # Reuse the same permission check the launch path uses, so the error
    # message and the policy are consistent.
    check_workspace_permission(user, workspace, workspace_ref=workspace_ref)
    global_user_state.set_user_preferred_workspace(user.id, workspace)


def _try_resync_new_user_grants(user: models.User) -> None:
    """Best-effort one-shot re-sync of a possibly-missed first-login grant.

    Swallows (and logs) failures: callers are on a deny path and should
    fall through to their normal denial rather than surface a transient
    lock/DB error as a 500.
    """
    try:
        permission.permission_service.resync_workspace_policies_for_new_user(
            user.id)
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Workspace policy re-sync for user {user.name} '
                     f'({user.id}) failed; denying based on current policies: '
                     f'{common_utils.format_exception(e)}')


def resolve_workspace_for_user(
    user: models.User,
    requested: Optional[str] = None,
    action: str = workspace_constants.WORKSPACE_ACTION_WRITE,
    requested_ref: Optional[str] = None,
    pick_for_read: bool = False,
) -> WorkspaceResolution:
    """Resolves the effective workspace for a user when none was set.

    Auto-selection always considers only WRITABLE workspaces: the active
    workspace is one the request operates in, and a read-only workspace (a
    non-member's read-only visibility) can never be a user's active workspace,
    so it must not count toward auto-select or ambiguity. ``action`` only
    affects the fallback: for 'read' (vs the 'write' default), when the user
    has *no* writable workspace at all, read-only workspaces are considered so
    a read-only-only user can still resolve an active workspace instead of
    hitting NoWorkspaceAccessError, and several of them resolve to the first by
    name. With ``pick_for_read``, a read by a user with several writable
    workspaces also resolves to the first by name instead of raising
    WorkspaceAmbiguousError.

    Precedence (a future admin-assignment tier can splice in between
    `preferred_workspace` and the default-fallback step without changing
    this function's callers):

      1. requested explicitly (by caller, e.g. --workspace flag or the
         active_workspace value from override_skypilot_config)
         -> use it; access is validated.
      2. user.preferred_workspace, if still accessible
      3. 'default' if accessible
         -> use it. Preserves today's behavior for users (and admins) who
         can access the 'default' workspace and have not set a preference.
         Without this step, every legacy multi-workspace user — and every
         admin (who can access all workspaces) — would hit AMBIGUOUS on
         upgrade. The auto-select behavior is meant for users for whom
         the implicit default is NOT valid; this step makes sure we don't
         over-reach to users for whom it IS valid.
      4. exactly one accessible workspace -> auto-select
      5. zero accessible -> one-shot policy re-sync and recompute (heals a
         first-login re-sync that failed transiently); still zero ->
         NoWorkspaceAccessError
      6. multiple, none chosen, no 'default' access -> the first by name for
         a read with ``pick_for_read`` (or a read-only-only user);
         WorkspaceAmbiguousError otherwise

    Args:
        user: the user the resolution is for.
        requested: workspace explicitly named by the caller, or None.
        requested_ref: what the user typed for `requested`, shown in a
            denial instead of the id.
        pick_for_read: for a read, pick the first workspace by name instead
            of raising WorkspaceAmbiguousError.

    Returns:
        WorkspaceResolution carrying the workspace name + source + optional
        drift note.

    Raises:
        exceptions.NoWorkspaceAccessError: zero accessible workspaces, or
            requested workspace not accessible (PermissionDeniedError
            subclass).
        exceptions.WorkspaceAmbiguousError: multiple accessible and none
            chosen, the user has no access to 'default', and the request is
            not a read with ``pick_for_read``.
    """
    if requested is not None:
        try:
            check_workspace_permission(user,
                                       requested,
                                       action=action,
                                       workspace_ref=requested_ref)
        except exceptions.PermissionDeniedError:
            # The denial can be a first-login grant that was never
            # materialized (see the zero-accessible branch below); re-sync
            # once and re-check before denying for real.
            _try_resync_new_user_grants(user)
            check_workspace_permission(user,
                                       requested,
                                       action=action,
                                       workspace_ref=requested_ref)
        return WorkspaceResolution(
            workspace=requested,
            source=workspace_constants.WORKSPACE_SOURCE_EXPLICIT)

    # The active workspace is the one the request *operates in*, so
    # auto-selection considers only WRITABLE workspaces: a read-only workspace
    # is visible to a non-member but can never be their active workspace (they
    # can't use it), so it must not count toward auto-select / ambiguity. For a
    # read request we fall back to the read-accessible set only when the user
    # has no writable workspace at all, so a read-only-only user can still
    # resolve an active workspace (read-relaxation) instead of being denied.
    def _active_candidates() -> Tuple[List[str], bool]:
        """(candidates, whether they came from the read-only fallback)."""
        all_ws = set(_load_workspaces().keys())
        writable = _accessible_workspace_names_for_user(
            user.id, all_ws, action=workspace_constants.WORKSPACE_ACTION_WRITE)
        if not writable and action == workspace_constants.WORKSPACE_ACTION_READ:
            return sorted(
                _accessible_workspace_names_for_user(
                    user.id,
                    all_ws,
                    action=workspace_constants.WORKSPACE_ACTION_READ)), True
        return sorted(writable), False

    accessible, read_only_only = _active_candidates()
    if not accessible:
        # Zero accessible workspaces can mean the user's private-workspace
        # grant was never materialized: the new-user policy re-sync at first
        # login is keyed on user creation and can fail transiently (lock
        # timeout, DB error), after which it would never run again. Re-sync
        # once and recompute before denying. This is the coldest path (the
        # user is about to be denied everything) and the re-sync is
        # idempotent and race-safe, so the retry also heals users whose
        # records predate the re-sync.
        _try_resync_new_user_grants(user)
        accessible, read_only_only = _active_candidates()
        if accessible:
            labels = ', '.join(
                skypilot_config.workspace_label(w) for w in accessible)
            logger.info(f'Workspace access for user {user.name} ({user.id}) '
                        f'restored by policy re-sync: {labels}')

    # Read preferred from the User dataclass: it is populated by
    # global_user_state.add_or_update_user(return_user=True), which the
    # executor already calls upstream for every request. Re-querying the
    # users table per request would be redundant on the hot path.
    preferred = user.preferred_workspace
    if preferred is not None and preferred in accessible:
        return WorkspaceResolution(
            workspace=preferred,
            source=workspace_constants.WORKSPACE_SOURCE_PREFERRED)

    drift_note: Optional[str] = None
    if preferred is not None and preferred not in accessible:
        # The preference was set in the past but the user no longer has
        # access (RBAC drift). Surface this in the source note so users
        # understand why their preference wasn't honored.
        # Name it only if the user can still read it; otherwise the stored id,
        # so a workspace the user lost does not reveal its current name.
        shown = preferred
        if _accessible_workspace_names_for_user(
                user.id, {preferred},
                action=workspace_constants.WORKSPACE_ACTION_READ):
            shown = skypilot_config.get_workspace_name(preferred)
        drift_note = f'preferred {shown!r} not accessible'

    if constants.SKYPILOT_DEFAULT_WORKSPACE in accessible:
        # Default-fallback: don't break legacy multi-workspace users and
        # admins who used to land on 'default' implicitly.
        return WorkspaceResolution(
            workspace=constants.SKYPILOT_DEFAULT_WORKSPACE,
            source=workspace_constants.WORKSPACE_SOURCE_DEFAULT_FALLBACK,
            note=drift_note)

    if len(accessible) == 1:
        return WorkspaceResolution(
            workspace=accessible[0],
            source=workspace_constants.WORKSPACE_SOURCE_SINGLE_MEMBERSHIP,
            note=drift_note)

    if not accessible:
        raise exceptions.NoWorkspaceAccessError(
            f'User {user.name} ({user.id}) has no accessible workspaces.')

    if read_only_only or (pick_for_read and
                          action == workspace_constants.WORKSPACE_ACTION_READ):
        # Ambiguity is a *write* problem: only the user can say where a new
        # resource lands. Listings cover every accessible workspace whatever
        # the pick, and raising would fail every read (e.g. every dashboard
        # page). By name, so users can tell which workspace their reads use.
        return WorkspaceResolution(
            workspace=min(accessible, key=skypilot_config.get_workspace_name),
            source=(workspace_constants.WORKSPACE_SOURCE_READ_ONLY
                    if read_only_only else
                    workspace_constants.WORKSPACE_SOURCE_READ_FIRST),
            note=drift_note)

    # The user is a member of each, so names are safe to show.
    raise exceptions.WorkspaceAmbiguousError(
        [skypilot_config.get_workspace_name(w) for w in accessible],
        note=drift_note)
