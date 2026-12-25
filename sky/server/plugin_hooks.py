"""Plugin lifecycle hooks for the SkyPilot API server.

Plugins can register callbacks here to react to events emitted by core code
(e.g. a volume being deleted). Hooks are best-effort: any exception raised
by a callback is logged and swallowed so it cannot affect the originating
operation.
"""
import contextlib
import contextvars
import copy
import dataclasses
from typing import (Callable, Dict, FrozenSet, Iterable, Iterator, List,
                    Optional, Sequence, Tuple, TYPE_CHECKING)

from sky import sky_logging
from sky.utils import common_utils

if TYPE_CHECKING:
    from sky import admin_policy
    from sky import dag as dag_lib
    from sky import models
    from sky.server.requests import request_names
    from sky.utils import config_utils

logger = sky_logging.init_logger(__name__)

VolumeDeletedHook = Callable[[str, 'models.VolumeConfig'], None]
ManagedJobSubmittedHook = Callable[
    [List[int], 'dag_lib.Dag', Optional[str], str], None]
AdminPolicyAppliedHook = Callable[[
    'dag_lib.Dag', 'config_utils.Config',
    'request_names.AdminPolicyRequestName',
    Optional['admin_policy.RequestOptions']
], None]

_VOLUME_DELETED_HOOKS: Dict[str, VolumeDeletedHook] = {}
_MANAGED_JOB_SUBMITTED_HOOKS: Dict[str, ManagedJobSubmittedHook] = {}
# hook_id -> (callback, request names it observes; None observes all).
_ADMIN_POLICY_APPLIED_HOOKS: Dict[str, Tuple[AdminPolicyAppliedHook,
                                             Optional[FrozenSet[str]]]] = {}


def register_volume_deleted_hook(hook_id: str, fn: VolumeDeletedHook) -> None:
    """Register a callback to run after a volume is removed from the database.

    The callback receives the volume name and its ``VolumeConfig``. It is
    invoked whether the deletion path is normal or ``purge=True``.

    Args:
        hook_id: A stable, unique identifier for this hook (e.g.
            ``"my_plugin.on_volume_deleted"``). Re-registering with the
            same ID replaces the previous callback so a plugin loaded twice
            in the same process does not fire its hook twice.
        fn: The callback to invoke.
    """
    if hook_id in _VOLUME_DELETED_HOOKS:
        logger.debug(
            f'Replacing existing volume-deleted hook for id {hook_id!r}.')
    _VOLUME_DELETED_HOOKS[hook_id] = fn


def fire_volume_deleted(name: str, config: 'models.VolumeConfig') -> None:
    """Invoke all registered volume-deleted callbacks.

    Each callback runs in isolation; an exception in one does not affect
    other callbacks or the caller.
    """
    # Iterate over a snapshot so a hook that registers another hook (or a
    # concurrent register call) cannot mutate the dict mid-iteration.
    for hook_id, fn in list(_VOLUME_DELETED_HOOKS.items()):
        try:
            fn(name, config)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                f'volume-deleted hook {hook_id!r} raised for {name!r}: {e}')


def register_managed_job_submitted_hook(hook_id: str,
                                        fn: ManagedJobSubmittedHook) -> None:
    """Register a callback to run after managed job IDs are assigned.

    Callbacks run synchronously in the launch worker, before the controller
    task is launched. They receive the full job ID list, the submitted DAG, the
    optional file-mounts blob ID, and the submitting user's hash. Callbacks
    should return promptly and treat the job IDs and DAG as read-only.

    Args:
        hook_id: A stable, unique identifier. Re-registering with the same ID
            replaces the previous callback.
        fn: The callback to invoke.
    """
    if hook_id in _MANAGED_JOB_SUBMITTED_HOOKS:
        logger.debug(
            f'Replacing existing managed-job-submitted hook for id {hook_id!r}.'
        )
    _MANAGED_JOB_SUBMITTED_HOOKS[hook_id] = fn


def has_managed_job_submitted_hooks() -> bool:
    """Whether any managed job submission callbacks are registered."""
    return bool(_MANAGED_JOB_SUBMITTED_HOOKS)


def fire_managed_job_submitted(job_ids: List[int], dag: 'dag_lib.Dag',
                               file_mounts_blob_id: Optional[str],
                               user_hash: str) -> None:
    """Invoke submitted callbacks, isolating callback failures from launch."""
    # Snapshot the registry so callbacks can register hooks during dispatch.
    for hook_id, fn in list(_MANAGED_JOB_SUBMITTED_HOOKS.items()):
        try:
            fn(list(job_ids), dag, file_mounts_blob_id, user_hash)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'managed-job-submitted hook {hook_id!r} raised '
                           f'for jobs {job_ids!r}: {e}')


def register_admin_policy_applied_hook(
    hook_id: str,
    fn: AdminPolicyAppliedHook,
    request_names: Optional[
        Iterable['request_names.AdminPolicyRequestName']] = None,
) -> None:
    """Register a callback to run after the server applies the admin policy.

    Callbacks run synchronously each time the server applies the admin policy
    to a DAG (``admin_policy_utils.apply``), whether or not a policy is
    configured. They receive the DAG and the SkyPilot config as the policy
    returned them, the request name and the request options. This is the
    request right after the policy: later server-side steps may still adjust
    the DAG (e.g. volume resolution in ``execution.launch``).

    Each callback gets its own deep copy of these arguments, so it cannot
    alter the request through them, except for constructed storage stores,
    which ``deepcopy`` shares (``AbstractStore.__deepcopy__`` returns the
    store itself). Callbacks must treat every argument as read-only. The
    config is the full resolved config and may hold credentials. Callbacks
    should return promptly. They do not run for client-side policy
    application, nor for requests the policy rejects.

    Registrations are per process, and the policy is applied in the process
    that handles the request: request executor workers for launches and other
    scheduled requests, the API server process itself for request validation.
    A plugin must register in each process whose applications it wants to
    observe (e.g. load in both the executor and uvicorn contexts).

    Args:
        hook_id: A stable, unique identifier. Re-registering with the same ID
            replaces the previous callback.
        fn: The callback to invoke.
        request_names: The request names to observe, e.g.
            ``AdminPolicyRequestName.CLUSTER_LAUNCH``. Other applications skip
            this callback without copying anything. None observes all.
    """
    if hook_id in _ADMIN_POLICY_APPLIED_HOOKS:
        logger.debug(
            f'Replacing existing admin-policy-applied hook for id {hook_id!r}.')
    names = (None if request_names is None else frozenset(
        name.value for name in request_names))
    _ADMIN_POLICY_APPLIED_HOOKS[hook_id] = (fn, names)


def fire_admin_policy_applied(
        dag: 'dag_lib.Dag', config: 'config_utils.Config',
        request_name: 'request_names.AdminPolicyRequestName',
        request_options: Optional['admin_policy.RequestOptions']) -> None:
    """Invoke applied callbacks, isolating callback failures from the request.
    """
    # Snapshot the registry so callbacks can register hooks during dispatch.
    for hook_id, (fn, names) in list(_ADMIN_POLICY_APPLIED_HOOKS.items()):
        if names is not None and request_name.value not in names:
            continue
        try:
            # A private copy per callback: the caller goes on to execute this
            # request, so a callback must not be able to alter it.
            fn(copy.deepcopy(dag), copy.deepcopy(config), request_name,
               copy.deepcopy(request_options))
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'admin-policy-applied hook {hook_id!r} raised '
                           f'for request {request_name.value!r}: {e}')


# ---------------------------------------------------------------------------
# Access-control change hooks
# ---------------------------------------------------------------------------

# A change of a user's role or workspace membership. ``before`` and ``after``
# are the values held for that ``kind``: role names for ``'role'``, and
# ``['member']`` / ``[]`` for ``'workspace_member'`` (scoped by
# ``workspace``). ``workspace`` is None for roles. ``subject_name``, when
# known at the time of the write, carries the subject's display name (e.g.
# read before a user row is deleted).


@dataclasses.dataclass
class AccessChange:
    """One subject's access-control change, before and after."""
    subject_id: str
    kind: str  # 'role' or 'workspace_member'
    before: List[str]
    after: List[str]
    workspace: Optional[str] = None
    subject_name: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class AccessChangeContext:
    """Who made a batch of access changes, through what, and how it went.

    ``source`` labels the surface: ``'api'`` for an HTTP request, another
    caller-provided label for a non-HTTP path (e.g. a login seed or a repair
    worker), or ``'internal'`` when unset. ``actor``/``actor_id`` name the
    acting user: the current request's user unless the caller set one with
    :func:`access_change_context`. ``request_id``, ``request_name`` and
    ``request_path`` (the HTTP route, when known) are set when the change
    happens in a request context.
    """
    source: str
    actor: Optional[str] = None
    actor_id: Optional[str] = None
    request_id: Optional[str] = None
    request_name: Optional[str] = None
    request_path: Optional[str] = None
    success: bool = True
    error: Optional[str] = None


AccessChangeHook = Callable[[List[AccessChange], AccessChangeContext], None]
_ACCESS_CHANGE_HOOKS: Dict[str, AccessChangeHook] = {}

# Per-call overrides set by `access_change_context`. Plain contextvars (not
# `sky.utils.context`) so they are isolated per thread/task even in processes
# that never initialized a SkyPilot context.
_ACCESS_CHANGE_SOURCE: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar('access_change_source', default=None))
_ACCESS_CHANGE_ACTOR: contextvars.ContextVar[Optional[
    Tuple[Optional[str],
          Optional[str]]]] = contextvars.ContextVar('access_change_actor',
                                                    default=None)


def register_access_change_hook(hook_id: str, fn: AccessChangeHook) -> None:
    """Register a callback to observe access-control changes.

    The callback receives the batch of :class:`AccessChange` objects and an
    :class:`AccessChangeContext`. It runs synchronously and should return
    promptly: the changes have already been committed when it runs. Callbacks
    are per process, so register in every process whose writes you want to
    observe.

    Args:
        hook_id: A stable, unique identifier. Re-registering with the same ID
            replaces the previous callback.
        fn: The callback to invoke.
    """
    if hook_id in _ACCESS_CHANGE_HOOKS:
        logger.debug(
            f'Replacing existing access-change hook for id {hook_id!r}.')
    _ACCESS_CHANGE_HOOKS[hook_id] = fn


@contextlib.contextmanager
def access_change_context(source: str,
                          actor: Optional[str] = None,
                          actor_id: Optional[str] = None) -> Iterator[None]:
    """Label the surface (and optionally the actor) of access changes made
    within the block.

    For callers that are not an HTTP request (a login seed, an identity
    provider sync, a background repair, startup). The label applies to the
    next :func:`fire_access_changes` calls in this context. A ``None``
    ``actor`` keeps an enclosing context's actor.

    Args:
        source: The surface label recorded with the changes.
        actor: Display name (or id) of the acting user.
        actor_id: Id of the acting user, when known.
    """
    source_token = _ACCESS_CHANGE_SOURCE.set(source)
    actor_token = None
    if actor is not None or actor_id is not None:
        actor_token = _ACCESS_CHANGE_ACTOR.set((actor, actor_id))
    try:
        yield
    finally:
        _ACCESS_CHANGE_SOURCE.reset(source_token)
        if actor_token is not None:
            _ACCESS_CHANGE_ACTOR.reset(actor_token)


def _access_change_context(success: bool,
                           error: Optional[str]) -> AccessChangeContext:
    in_request = common_utils.is_in_http_request()
    source = _ACCESS_CHANGE_SOURCE.get()
    if source is None:
        source = 'api' if in_request else 'internal'
    actor: Optional[str] = None
    actor_id: Optional[str] = None
    actor_override = _ACCESS_CHANGE_ACTOR.get()
    if actor_override is not None:
        actor, actor_id = actor_override
    elif in_request:
        user = common_utils.get_current_user()
        actor = user.name or user.id
        actor_id = user.id
    request_id = common_utils.get_current_request_id() if in_request else None
    request_name = (common_utils.get_current_request_name()
                    if in_request else None)
    request_path = (common_utils.get_current_request_path()
                    if in_request else None)
    return AccessChangeContext(source=source,
                               actor=actor,
                               actor_id=actor_id,
                               request_id=request_id,
                               request_name=request_name,
                               request_path=request_path,
                               success=success,
                               error=error)


def fire_access_changes(changes: Sequence[AccessChange],
                        *,
                        success: bool = True,
                        error: Optional[str] = None) -> None:
    """Invoke all registered access-change callbacks.

    Call this after the write has committed. On a failed write, pass the
    intended changes with ``success=False`` and the error text. Each callback
    runs in isolation and gets its own copy of the changes; an exception in
    one never affects other callbacks or the caller.
    """
    batch = list(changes)
    if not batch:
        return
    try:
        context = _access_change_context(success, error)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to resolve access-change context: {e}')
        context = AccessChangeContext(source='internal',
                                      success=success,
                                      error=error)
    for hook_id, fn in list(_ACCESS_CHANGE_HOOKS.items()):
        try:
            fn([
                dataclasses.replace(change,
                                    before=list(change.before),
                                    after=list(change.after))
                for change in batch
            ], context)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'access-change hook {hook_id!r} raised for '
                           f'{len(batch)} change(s): {e}')
