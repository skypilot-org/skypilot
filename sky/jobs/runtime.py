"""ManagedJobRuntime: runtime adapter for managed jobs.

Extension point for runtime-specific behavior in the managed-jobs
lifecycle. Methods identify jobs by a cluster handle or managed job ID
and return ``None`` to defer to the default behavior at the call site,
or a non-None result to handle the operation.

Register a runtime with ``register(MyRuntime())``. Multiple runtimes
can be registered and form a dispatch chain: the chain iterates in
registration order and returns the first non-None result.

Callers use the module-level dispatch (``runtime.get_job_status(...)``,
``runtime.tail_logs(...)``, etc.) — the chain is private to this
module.
"""
import dataclasses
import enum
import functools
import inspect
import typing
from typing import Dict, List, Optional, Protocol, Tuple

from sky import sky_logging

if typing.TYPE_CHECKING:
    from sky import backends
    from sky import task as task_lib
    from sky.backends import cloud_vm_ray_backend
    from sky.skylet import job_lib

logger = sky_logging.init_logger(__name__)


class RuntimePhase(enum.Enum):
    """How the lifecycle layer should treat a runtime observation."""
    # The job is executing on the allocation.
    RUNNING = 'RUNNING'
    # The allocation is queued or restarting in place.
    WAITING = 'WAITING'
    # The job reached a terminal status on the allocation.
    TERMINATED = 'TERMINATED'
    # The allocation cannot continue; the controller must replace it.
    NEEDS_REPLACEMENT = 'NEEDS_REPLACEMENT'
    # The runtime could not observe the job; retry within the transient window.
    UNAVAILABLE = 'UNAVAILABLE'


@dataclasses.dataclass(frozen=True)
class RuntimeCursor:
    """The last runtime observation the lifecycle layer persisted for a task."""

    runtime_id: str
    restart_count: int = 0
    user_restart_count: int = 0
    nodes: Optional[List[str]] = None

    def baseline(self, runtime_id: str) -> 'RuntimeCursor':
        """Return this cursor for runtime_id, or an empty one for a new id."""
        if self.runtime_id == runtime_id:
            return self
        return RuntimeCursor(runtime_id)


@dataclasses.dataclass(frozen=True)
class RuntimeAllocation:
    """How users identify a runtime allocation in its scheduler."""

    # Scheduler kind, e.g. 'slurm'.
    scheduler: str
    # The scheduler instance that owns the allocation, e.g. a Slurm cluster.
    location: str
    # The allocation's id in that scheduler.
    job_id: str


@dataclasses.dataclass(frozen=True)
class RuntimeObservation:
    """An authoritative observation of one runtime allocation.

    Counters are absolute within ``runtime_id`` so repeated observations,
    skipped polls and controller restarts are idempotent. ``recovery_reasons``
    maps a restart number to its cause and only needs restarts newer than the
    ``previous`` cursor passed to the runtime.
    """

    runtime_id: str
    restart_count: int
    job_status: Optional['job_lib.JobStatus']
    reason: Optional[str] = None
    started_at: Optional[float] = None
    should_relaunch: bool = False
    handles_user_retries: bool = False
    user_restart_count: int = 0
    recovery_reasons: Optional[Dict[int, str]] = None
    # Node names of the allocation, head first; None when not yet placed.
    nodes: Optional[List[str]] = None
    # The allocation as its scheduler names it; the lifecycle layer keeps a
    # history of these per task.
    allocation: Optional[RuntimeAllocation] = None

    @property
    def phase(self) -> RuntimePhase:
        if self.should_relaunch:
            return RuntimePhase.NEEDS_REPLACEMENT
        if self.job_status is None:
            return RuntimePhase.UNAVAILABLE
        if self.job_status.is_terminal():
            return RuntimePhase.TERMINATED
        if self.job_status.value == 'RUNNING':
            return RuntimePhase.RUNNING
        return RuntimePhase.WAITING


def _accepts_keyword(hook: typing.Callable, name: str) -> bool:
    params = inspect.signature(hook).parameters
    return (
        name in params and
        params[name].kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                              inspect.Parameter.KEYWORD_ONLY) or
        any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()))


def get_recovery_status(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
    cluster_name: str,
    *,
    job_id: int,
    task_id: int,
    task: 'task_lib.Task',
    previous: Optional[RuntimeCursor] = None,
    job_id_on_pool_cluster: Optional[int] = None,
) -> Optional[RuntimeObservation]:
    """Observe in-place recovery before refreshing or tearing down a cluster.

    None defers to normal monitoring. An explicit observation owns monitoring
    until terminal, or until should_relaunch requests controller recovery.
    Exceptions indicate an unavailable observation; callers retry within their
    transient-error window before escalating controller failure.
    """
    if not _is_runtime_candidate(handle):
        return None
    for runtime in _claimants(handle):
        hook = getattr(runtime, 'get_recovery_status', None)
        if hook is not None:
            kwargs: Dict[str, typing.Any] = {
                'job_id': job_id,
                'task_id': task_id,
                'task': task,
                'previous': previous,
            }
            if job_id_on_pool_cluster is not None:
                # Out-of-tree runtimes may predate the pool job id. Adapt at
                # this boundary, without masking TypeError inside the hook.
                if _accepts_keyword(hook, 'job_id_on_pool_cluster'):
                    kwargs['job_id_on_pool_cluster'] = job_id_on_pool_cluster
            result = hook(handle, cluster_name, **kwargs)
            if result is not None:
                return result
    return None


class ManagedJobRuntime(Protocol):
    """Runtime adapter Protocol.

    Every method returns ``None`` to defer to the default behavior at
    the call site, or a non-None result to handle the operation. All
    methods are synchronous; async call sites wrap with
    ``asyncio.to_thread``.
    """

    # pylint: disable=unnecessary-ellipsis

    def owns(
        self,
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
    ) -> bool:
        """Return whether this runtime handles the cluster.

        Read runtime metadata and provider configuration without contacting
        the cluster. Handle-based dispatch calls only claiming runtimes."""
        ...

    def get_job_status(
        self,
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
        cluster_name: str,
        returncode: Optional[int] = None,
        job_id: Optional[int] = None,
    ) -> Optional[Tuple[Optional['job_lib.JobStatus'], Optional[str]]]:
        """Query job status from the underlying runtime.

        job_id is the job's id on the cluster, None for the cluster's latest
        job as in backend.get_job_status."""
        ...

    def get_recovery_status(
        self,
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
        cluster_name: str,
        *,
        job_id: int,
        task_id: int,
        task: 'task_lib.Task',
        previous: Optional[RuntimeCursor] = None,
        job_id_on_pool_cluster: Optional[int] = None,
    ) -> Optional[RuntimeObservation]:
        """Observe runtime recovery, or defer to controller recovery.

        ``previous`` is the last persisted observation of the task and may
        belong to another allocation; use ``previous.baseline(runtime_id)``.
        ``job_id_on_pool_cluster`` identifies this task's job on a shared
        worker; None means no pool job id is available.
        Runtimes keep only the private progress their recovery actions need
        and report everything else through the returned observation."""
        ...

    def get_job_submitted_at(
        self,
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
        cluster_name: str,
    ) -> Optional[float]:
        """Return the job's submitted-at timestamp, or None to defer to
        the call site's default (``managed_job_utils.get_job_timestamp``
        over skylet)."""
        ...

    def get_job_ended_at(
        self,
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
        cluster_name: str,
    ) -> Optional[float]:
        """Return the job's ended-at timestamp, or None to defer to the
        call site's default (``managed_job_utils.get_job_timestamp``
        over skylet)."""
        ...

    def get_exit_codes(
        self,
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
    ) -> Optional[List[int]]:
        """Retrieve per-node exit codes (sorted by node index)."""
        ...

    def download_logs(
        self,
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
        job_id: int,
        task_id: Optional[int],
    ) -> Optional[str]:
        """Download logs to a local file. Returns the path or None."""
        ...

    def on_before_recovery(
        self,
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
        backend: 'backends.CloudVmRayBackend',
        job_id: int,
        task_id: Optional[int],
        exit_codes: Optional[List[int]] = None,
        job_id_on_pool_cluster: Optional[int] = None,
    ) -> None:
        """Hook invoked just before a managed job recovers.

        Called from the controller's recovery branch before the failing
        cluster is torn down or relaunched. The cluster may already be
        unreachable when this fires; implementations must handle a
        ``None`` handle and network timeouts gracefully. ``exit_codes``
        carries the failed run's per-node exit codes when recovery was
        triggered by a job failure (``None`` for an infra-level failure
        such as preemption). ``job_id_on_pool_cluster`` is the job's id on
        the (possibly shared) pool cluster; pass it through to log
        downloads so a pool cluster running multiple jobs returns this
        job's log and not another's. Side-effecting; the return value is
        ignored, and the caller swallows exceptions so a failure here
        never blocks recovery."""
        ...

    def tail_logs(
        self,
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
        *,
        backend: 'backends.CloudVmRayBackend',
        job_id: int,
        task_id: Optional[int],
        job_id_on_cluster: Optional[int],
        worker: Optional[int],
        follow: bool,
        tail: Optional[int],
        tail_offset: Optional[int] = None,
    ) -> Optional[int]:
        """Tail logs to stdout. Returns an exit code, or None to defer
        to the call site's default (``backend.tail_logs``)."""
        ...

    def tail_managed_job_logs(
        self,
        *,
        job_id: int,
        task_id: Optional[int],
        follow: bool,
        tail: Optional[int],
        tail_offset: Optional[int] = None,
    ) -> Optional[int]:
        """Stream logs by managed job ID, independently of a cluster handle.

        Called after validating the job and resolving the task selector,
        before branching on job status. ``task_id=None`` requests all tasks.
        Return an exit code when handled, or None to use the standard reader.
        """
        ...

    def job_group_envs(
        self,
        tasks: List['task_lib.Task'],
        job_id: int,
    ) -> Optional[Dict[str, str]]:
        """Return extra env vars to inject into all JobGroup tasks.

        Called once before launching any task in a JobGroup. Returns a
        dict of env vars merged into every task, or ``None`` to skip.
        """
        ...

    def k8s_dns_addresses_for_task(
        self,
        task: 'task_lib.Task',
        job_id: int,
    ) -> Optional[List[str]]:
        """Return K8s DNS names for this task's nodes, or ``None``."""
        ...

    def k8s_dns_addresses_for_handle(
        self,
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
    ) -> Optional[List[str]]:
        """Return K8s DNS names for this handle's nodes, or ``None``."""
        ...

    def cost_units(
        self,
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
    ) -> Optional[int]:
        """Controller cost units of a job running on this cluster.

        Return a cost from 1 to ``controller_utils.JOB_COST_UNITS``, or
        ``None`` for the full cost. A job counts in full against its
        controller's job cap until a launch brings its cluster up: while it
        launches or waits for resources, it costs the controller about the
        same whatever its runtime."""
        ...


_runtimes: List[ManagedJobRuntime] = []


def register(runtime: ManagedJobRuntime) -> None:
    """Append ``runtime`` to the dispatch chain.

    Two runtimes claiming the same handle is a configuration bug;
    dispatch resolves in registration order and the first claimer
    wins, but a warning is logged when more than one ``owns(handle)``
    returns True for the same handle so the conflict surfaces.
    """
    _runtimes.append(runtime)
    logger.debug('Registered ManagedJobRuntime: %s', type(runtime).__name__)


def replace(old_cls: type, new_runtime: ManagedJobRuntime) -> None:
    """Replace the first instance of old_cls, preserving registration order.

    Append new_runtime when no instance is registered."""
    for i, r in enumerate(_runtimes):
        if isinstance(r, old_cls):
            _runtimes[i] = new_runtime
            logger.debug('Replaced ManagedJobRuntime: %s -> %s',
                         old_cls.__name__,
                         type(new_runtime).__name__)
            return
    _runtimes.append(new_runtime)


def is_registered() -> bool:
    """Whether any runtime is currently registered.

    Cheap synchronous check — async callers can guard
    ``asyncio.to_thread(runtime.X, ...)`` on this so they don't pay
    thread-pool overhead when no runtime is installed.
    """
    return bool(_runtimes)


def observes_recovery() -> bool:
    """Whether any registered runtime implements ``get_recovery_status``.

    Cheap synchronous check like ``is_registered``. When it is False, every
    ``get_recovery_status`` dispatch returns None, so callers can skip the
    dispatch and the work of preparing its ``previous`` cursor.
    """
    return any(
        getattr(r, 'get_recovery_status', None) is not None for r in _runtimes)


def _is_runtime_candidate(handle) -> bool:
    """Skip Ray-backed handles before evaluating runtime ownership."""
    if handle is None:
        return False
    metadata = getattr(handle, 'provision_runtime_metadata', None)
    has_ray = getattr(metadata, 'has_ray', True)
    return not has_ray


def _claimants(handle) -> List[ManagedJobRuntime]:
    """Return explicit owners followed by runtimes without an owns method."""
    explicit = []
    fallback = []
    failures = []
    for r in _runtimes:
        owns = getattr(r, 'owns', None)
        if owns is None:
            fallback.append(r)
            continue
        try:
            if owns(handle):
                explicit.append(r)
        except Exception as e:  # pylint: disable=broad-except
            failures.append((type(r).__name__, f'{type(e).__name__}: {e}'))
    if failures:
        _warn_ownership(tuple(failures))
        if not explicit:
            raise RuntimeError(f'Runtime ownership unavailable: {failures}')
    if len(explicit) > 1:
        _warn_conflict(tuple(type(r).__qualname__ for r in explicit))
    return explicit + fallback


@functools.lru_cache(maxsize=64)
def _warn_ownership(failures):
    logger.warning('Runtime ownership checks failed: %s', failures)


@functools.lru_cache(maxsize=64)
def _warn_conflict(owners):
    logger.warning(
        'Multiple ManagedJobRuntime instances claimed the same '
        'handle: %s. Dispatch uses registration order.', owners)


# Module-level dispatch. Each function returns ``None`` when no
# runtime claims the handle, so callers fall through to their default.


def get_job_status(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
    cluster_name: str,
    returncode: Optional[int] = None,
    job_id: Optional[int] = None,
) -> Optional[Tuple[Optional['job_lib.JobStatus'], Optional[str]]]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        if job_id is None:
            result = r.get_job_status(handle,
                                      cluster_name,
                                      returncode=returncode)
        elif _accepts_keyword(r.get_job_status, 'job_id'):
            result = r.get_job_status(handle,
                                      cluster_name,
                                      returncode=returncode,
                                      job_id=job_id)
        else:
            # A legacy hook would report the latest job on this cluster.
            continue
        if result is not None:
            return result
    return None


def get_job_submitted_at(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
    cluster_name: str,
) -> Optional[float]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        result = r.get_job_submitted_at(handle, cluster_name)
        if result is not None:
            return result
    return None


def get_job_ended_at(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
    cluster_name: str,
) -> Optional[float]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        result = r.get_job_ended_at(handle, cluster_name)
        if result is not None:
            return result
    return None


def get_exit_codes(
    handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
) -> Optional[List[int]]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        result = r.get_exit_codes(handle)
        if result is not None:
            return result
    return None


def download_logs(
    handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
    job_id: int,
    task_id: Optional[int],
) -> Optional[str]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        result = r.download_logs(handle, job_id, task_id)
        if result is not None:
            return result
    return None


def on_before_recovery(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
    backend: 'backends.CloudVmRayBackend',
    job_id: int,
    task_id: Optional[int],
    exit_codes: Optional[List[int]] = None,
    job_id_on_pool_cluster: Optional[int] = None,
) -> None:
    # This hook fires for Ray-backed handles too, and ``handle`` may be
    # None when the cluster is already unreachable. Runtimes self-filter
    # inside the hook.
    for r in _runtimes:
        # Defensive: a runtime registered by an older plugin build may not
        # implement this hook. Skip rather than crash on version skew.
        hook = getattr(r, 'on_before_recovery', None)
        if hook is None:
            continue
        try:
            hook(  # pylint: disable=not-callable
                handle,
                backend,
                job_id,
                task_id,
                exit_codes=exit_codes,
                job_id_on_pool_cluster=job_id_on_pool_cluster)
        except Exception:  # pylint: disable=broad-except
            logger.exception('Recovery hook failed for %s', type(r).__name__)


def tail_logs(
    handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
    *,
    backend: 'backends.CloudVmRayBackend',
    job_id: int,
    task_id: Optional[int],
    job_id_on_cluster: Optional[int],
    worker: Optional[int] = None,
    follow: bool,
    tail: Optional[int],
    tail_offset: Optional[int] = None,
) -> Optional[int]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        result = r.tail_logs(
            handle,
            backend=backend,
            job_id=job_id,
            task_id=task_id,
            job_id_on_cluster=job_id_on_cluster,
            worker=worker,
            follow=follow,
            tail=tail,
            tail_offset=tail_offset,
        )
        if result is not None:
            return result
    return None


def tail_managed_job_logs(
    *,
    job_id: int,
    task_id: Optional[int],
    follow: bool,
    tail: Optional[int],
    tail_offset: Optional[int] = None,
) -> Optional[int]:
    """Dispatch job-ID log readers in registration order."""
    for runtime in _runtimes:
        hook = getattr(runtime, 'tail_managed_job_logs', None)
        if hook is None:
            continue
        result = hook(job_id=job_id,
                      task_id=task_id,
                      follow=follow,
                      tail=tail,
                      tail_offset=tail_offset)
        if result is not None:
            return result
    return None


def job_group_envs(
    tasks: List['task_lib.Task'],
    job_id: int,
) -> Optional[Dict[str, str]]:
    # No handle here — JobGroup envs are runtime-agnostic; iterate
    # all runtimes and return the first non-None.
    for r in _runtimes:
        result = r.job_group_envs(tasks, job_id)
        if result is not None:
            return result
    return None


def k8s_dns_addresses_for_task(
    task: 'task_lib.Task',
    job_id: int,
) -> Optional[List[str]]:
    # No handle here — DNS lookup is task-shaped; iterate all runtimes.
    for r in _runtimes:
        result = r.k8s_dns_addresses_for_task(task, job_id)
        if result is not None:
            return result
    return None


def k8s_dns_addresses_for_handle(
    handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
) -> Optional[List[str]]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        result = r.k8s_dns_addresses_for_handle(handle)
        if result is not None:
            return result
    return None


def cost_units(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
) -> Optional[int]:
    if not _is_runtime_candidate(handle):
        return None
    for r in _claimants(handle):
        hook = getattr(r, 'cost_units', None)
        if hook is None:
            continue
        result = hook(handle)
        if result is not None:
            return result
    return None
