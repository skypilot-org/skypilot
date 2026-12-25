"""Controller: handles scheduling and the life cycle of a managed job.
"""
import asyncio
import contextlib
import enum
import io
import json
import os
import pathlib
import random
import resource
import shutil
import sys
import threading
import time
import traceback
import typing
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import dotenv

import sky
from sky import core
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.batch import coordinator as batch_coordinator
from sky.data import data_utils
from sky.jobs import cancel_signal
from sky.jobs import constants as jobs_constants
from sky.jobs import file_content_utils
from sky.jobs import job_group_networking
from sky.jobs import log_gc
from sky.jobs import recovery_strategy
from sky.jobs import runtime as managed_job_runtime
from sky.jobs import state as managed_job_state
from sky.jobs import utils as managed_job_utils
from sky.metrics import utils as metrics_lib
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.server import plugins
from sky.skylet import constants
from sky.skylet import job_lib
from sky.skylet import runtime_utils
from sky.usage import usage_lib
from sky.utils import cloud_api_retries
from sky.utils import common_utils
from sky.utils import context
from sky.utils import context_utils
from sky.utils import controller_utils
from sky.utils import dag_utils
from sky.utils import log_links
from sky.utils import log_utils
from sky.utils import resources_utils
from sky.utils import status_lib
from sky.utils import ux_utils
from sky.utils.db import retries as db_retries
from sky.utils.plugin_extensions import ExternalClusterFailure
from sky.utils.plugin_extensions import ExternalFailureSource

if typing.TYPE_CHECKING:
    import psutil

    from sky import backends
    from sky import task as task_lib
    from sky.schemas.generated import jobsv1_pb2
else:
    psutil = adaptors_common.LazyImport('psutil')
    jobsv1_pb2 = adaptors_common.LazyImport('sky.schemas.generated.jobsv1_pb2')

logger = sky_logging.init_logger('sky.jobs.controller')

_background_tasks: Set[asyncio.Task] = set()
_background_tasks_lock: asyncio.Lock = asyncio.Lock()

# Live external-link polling cadence/cap. A matching URL is printed early in a
# run, so we attempt extraction roughly once a minute and give up after a
# bounded number of tries; the terminal-state log scan is the guarantee. This
# bounds SSH round-trips on non-gRPC clusters (one job-queue read per attempt).
_LIVE_LINK_POLL_EVERY = 4  # ~1 attempt per 4 status polls (~60s)
_LIVE_LINK_MAX_ATTEMPTS = 30  # give up live updates after ~30 attempts

# Random spread of each status-check gap in the monitor loop, as a fraction of
# JOB_STATUS_CHECK_GAP_SECONDS. Without it, monitor loops that start together
# (e.g. every job resumed after a controller restart) check their jobs at the
# same moment in every cycle. The checks then compete for the same CPU and
# database connections and finish together, so the loops never drift apart.
_STATUS_CHECK_GAP_JITTER = 0.2


def _status_check_gap_seconds(first_check: bool) -> float:
    """Returns how long the monitor loop waits before a job status check.

    The first check of a loop waits a random part of one full gap, so loops
    that start together are spread out within one cycle. Later checks wait
    JOB_STATUS_CHECK_GAP_SECONDS on average, +/- _STATUS_CHECK_GAP_JITTER, so
    they stay spread out.
    """
    gap = managed_job_utils.JOB_STATUS_CHECK_GAP_SECONDS
    if first_check:
        return random.uniform(0, gap)
    return gap * random.uniform(1 - _STATUS_CHECK_GAP_JITTER,
                                1 + _STATUS_CHECK_GAP_JITTER)


def _user_teardown_in_progress(cluster_name: str) -> bool:
    """Whether the user is stopping or tearing down the cluster.

    True when a status event since the cluster's last launch, and inside the
    window, is the user's down/stop. A flush longer than the window, or a failed
    down/stop, falls back to cancelling the job when the window ends.
    """
    try:
        record = global_user_state.get_cluster_from_name(
            cluster_name, include_user_info=False, summary_response=True)
        if record is None:
            # Already torn down: the next poll recovers.
            return True
        # Not only the latest event: status refreshes write "All nodes up"
        # after the user's event while the graceful cancel runs.
        events = global_user_state.get_cluster_events(
            cluster_name=cluster_name,
            cluster_hash=None,
            event_type=global_user_state.ClusterEventType.STATUS_CHANGE,
            include_timestamps=True,
            limit=_USER_TEARDOWN_EVENTS_TO_SCAN)
    except Exception as e:  # pylint: disable=broad-except
        # E.g. the row went away mid-read. Poll again rather than cancel.
        logger.warning(f'Failed to read the status events of {cluster_name}: '
                       f'{e}. Checking again on the next poll.')
        return True
    since = max(
        record.get('launched_at') or 0,
        time.time() - _USER_TEARDOWN_WINDOW_SECONDS)
    prefixes = (global_user_state.user_action_event_prefix('terminated'),
                global_user_state.user_action_event_prefix('stopped'))
    return any(
        int(e['transitioned_at']) >= since and
        str(e['reason']).startswith(prefixes) for e in events)


# One network check per controller process per status-check gap. Every
# monitor loop checks the network before it polls its job, so a process that
# monitors thousands of jobs makes thousands of HTTPS requests per gap, all to
# the same destination, where one answer serves every loop.
# _network_check_ok_at is the time.monotonic() of the last check that
# succeeded; only a success is reused by loops that check later.
# _network_check_in_flight is the check running now, if any. Loops that find
# no recent success wait for it instead of starting their own and get its
# result, success or failure, so during an outage each loop retries on its own
# jittered timer rather than queueing behind one failing check after another.
# A success releases every waiting loop at once, and after an outage that is
# every loop in the process, so a loop that waited spreads itself out before
# it polls (see check_network_connection).
# The check task is created inside the event loop: this module is imported
# before asyncio.run() creates the controller's loop, and on Python 3.9 an
# asyncio primitive binds to the current loop when it is constructed.
_network_check_in_flight: Optional['asyncio.Task[None]'] = None
_network_check_ok_at: Optional[float] = None


def _network_check_is_fresh() -> bool:
    """Whether the last successful network check can stand in for a new one.

    A check is reused for the shortest gap a loop sleeps between two polls,
    JOB_STATUS_CHECK_GAP_SECONDS minus its jitter, so a process with a single
    loop still checks the network before every poll, exactly as before. The
    gap is read on every call, as _status_check_gap_seconds reads it.
    """
    if _network_check_ok_at is None:
        return False
    max_age = (managed_job_utils.JOB_STATUS_CHECK_GAP_SECONDS *
               (1 - _STATUS_CHECK_GAP_JITTER))
    return time.monotonic() - _network_check_ok_at < max_age


async def _run_network_check() -> None:
    global _network_check_in_flight, _network_check_ok_at
    try:
        await backend_utils.async_check_network_connection()
        _network_check_ok_at = time.monotonic()
    finally:
        _network_check_in_flight = None


def _retrieve_network_check_result(task: 'asyncio.Task[None]') -> None:
    # Every waiter may have been cancelled before the check finished; reading
    # the exception here keeps asyncio from logging it as never retrieved.
    if not task.cancelled():
        task.exception()


async def check_network_connection() -> None:
    """Checks the network connection, reusing a recent successful check.

    Raises exceptions.NetworkError when the check fails. Loops that find no
    recent success share the check in flight instead of each starting their
    own, and all get its result: when it succeeds they return, and when it
    fails each of them raises NetworkError and retries on its own timer. A
    failure is not reused by loops that check after it finished.

    A loop that waited on a check another loop started returns after a random
    delay of up to as long as it waited (at most the reuse window). Without
    it, the loops released by one success would all poll their jobs at the
    same moment: after an outage, every loop of the process. A loop that waited
    for a healthy check is delayed by at most that check's duration.

    A recovery strategy that owns its monitor loop
    (StrategyExecutor.monitor_task) should check the network through this
    function as well, so that its loops share the process's check.

    Returns at once, without sending a request, when
    jobs.status_check.network_check is false (see
    controller_utils.jobs_network_check_enabled). On a network that blocks
    the check it always fails, and a loop that requires it never polls its
    job. With it off, a poll that fails on a network error is handled like
    any other failed poll: it is retried within the jobs.status_check budgets
    before the job is recovered.
    """
    global _network_check_in_flight
    if not controller_utils.jobs_network_check_enabled():
        return
    if _network_check_is_fresh():
        return
    check = _network_check_in_flight
    started_here = check is None
    if check is None:
        check = asyncio.create_task(_run_network_check())
        check.add_done_callback(_retrieve_network_check_result)
        _network_check_in_flight = check
    waiting_since = time.monotonic()
    # Shielded: a loop cancelled while it waits (its job was cancelled) must
    # not cancel the check that other loops are waiting on.
    await asyncio.shield(check)
    if not started_here:
        reuse_window = (managed_job_utils.JOB_STATUS_CHECK_GAP_SECONDS *
                        (1 - _STATUS_CHECK_GAP_JITTER))
        waited = time.monotonic() - waiting_since
        await asyncio.sleep(random.uniform(0, min(waited, reuse_window)))


# How often each controller process checks its jobs' deadlines
# (job.wait_for_scheduling_timeout).
_DEADLINE_CHECK_INTERVAL_SECONDS = 30
# How many overdue jobs one deadline check cancels; later checks take the rest.
# Each cancel is a cluster teardown, so as many as a process launches at once.
_DEADLINE_CANCELS_PER_CHECK = controller_utils.LAUNCHES_PER_WORKER

# Attempts at deleting a finished job's ephemeral storage, and the first wait
# between them (it grows ~1.6x per attempt, with jitter: about 15, 24 and 38 s).
# A failed delete marks the job FAILED_CONTROLLER, while the usual causes, a
# credential fetch or network call timing out, clear within seconds.
_STORAGE_TEARDOWN_ATTEMPTS = 4
_STORAGE_TEARDOWN_INITIAL_BACKOFF_SECONDS = 15
# How long cleanup retries cancelling a finished pool job on its worker, counted
# as the sum of the waits between attempts, and the first of those waits (it
# grows ~1.6x per attempt, with jitter that compounds). The waits stop once
# they add up to at least this, so the retries always span a pod's default
# 30 s termination grace period, during which a worker that is being preempted
# can still read as UP or INIT.
_POOL_CANCEL_RETRY_SECONDS = 60
_POOL_CANCEL_INITIAL_BACKOFF_SECONDS = 5


def _pool_worker_may_run_jobs(
        cluster_name: str, handle: Optional['backends.ResourceHandle']) -> bool:
    """Returns whether a pool worker that is not UP may still run jobs.

    A worker reads INIT both when it has no running node (e.g. its pod is
    Pending, or Failed after an eviction) and when a node is running but the
    SkyPilot runtime health check on it failed. Only the cloud's view of the
    nodes tells these apart. A job can still run on a running node, and the
    pool keeps a worker whose next status check passes, so a running node
    means the job may still be running. If the cloud cannot be queried, a
    node may be running.
    """
    if not isinstance(handle, cloud_vm_ray_backend.CloudVmRayResourceHandle):
        return True
    try:
        node_statuses = backend_utils.query_cluster_node_statuses_from_cloud(
            handle)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to query the nodes of pool worker '
                       f'{cluster_name} from the cloud: '
                       f'{common_utils.format_exception(e)}')
        return True
    return any(status == status_lib.ClusterStatus.UP
               for status, _ in node_statuses.values())


def _cancel_pool_submission(cluster_name: str, job_id_on_pool_cluster: int,
                            job_id: int) -> None:
    """Cancels a pool job's submission on its worker during cleanup.

    Cancelling is idempotent: a submission already in a terminal state is left
    as is, so a failed cancel is retried.

    A cancel can fail because the worker is going away while cleanup runs,
    e.g. its pod is preempted or deleted. After each failed cancel, the
    worker's status is read from the cloud:
    - Gone (no record left) or STOPPED: nothing of the job can still be
      running there, and the pool recycles the worker, so this counts as
      cleaned up at once.
    - UP: the job may still be running there, so the cancel is retried.
    - INIT (or another status that is not UP): the cancel is retried too.
      INIT can mean the pod is gone or has exited (e.g. evicted, it stays
      Failed until it is deleted), but also that the pod is running and its
      runtime health check failed, e.g. on the same Kubernetes API error that
      failed the cancel. After the last attempt, such a worker counts as
      cleaned up only if the cloud reports none of its nodes running (see
      _pool_worker_may_run_jobs); the pool recycles a worker that is not UP.
    The cleanup fails if, after the last attempt, the worker is still UP, its
    status cannot be read, or a node of a worker that is not UP may still be
    running.

    Raises:
        Exception: the last cancel error, if every attempt failed and, after
            the last one, the worker was still UP, its status could not be
            read, or a node of it may still be running.
    """
    backoff = common_utils.Backoff(_POOL_CANCEL_INITIAL_BACKOFF_SECONDS)
    waited_seconds = 0.0
    attempt = 0
    while True:
        attempt += 1
        last_attempt = waited_seconds >= _POOL_CANCEL_RETRY_SECONDS
        try:
            core.cancel(cluster_name=cluster_name,
                        job_ids=[job_id_on_pool_cluster],
                        _try_cancel_if_cluster_is_init=True)
            return
        except exceptions.ClusterDoesNotExist:
            # The pool worker's record is already gone: the pool was torn down
            # while the job was still bound to it, or a status refresh
            # elsewhere (the pool's probe, the API server's periodic refresh)
            # found the pod gone and deleted the record, e.g. between two of
            # our attempts. There is nothing to cancel.
            logger.info(f'Pool worker {cluster_name} no longer exists; '
                        'skipping cancellation of the pool submission of '
                        f'job {job_id}.')
            return
        except Exception as e:  # pylint: disable=broad-except
            cancel_error = e

        # core.cancel() above checked the worker against its cached status.
        # For a pool worker (not spot, no autostop) that cache is not
        # refreshed, so it can still say UP after the pod is gone. Force a
        # refresh from the cloud. If no pod is left, the refresh deletes the
        # worker's record and returns None, and we return below without
        # another cancel.
        worker_status: Optional[status_lib.ClusterStatus] = None
        worker_handle: Optional['backends.ResourceHandle'] = None
        status_known = False
        try:
            worker_status, worker_handle = (
                backend_utils.refresh_cluster_status_handle(
                    cluster_name,
                    force_refresh_statuses=set(status_lib.ClusterStatus)))
            status_known = True
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to refresh the status of pool worker '
                           f'{cluster_name}: '
                           f'{common_utils.format_exception(e)}')
        if not status_known:
            status_str = 'unknown'
        elif worker_status is None:
            status_str = 'gone'
        else:
            status_str = worker_status.value
        cancel_error_str = common_utils.format_exception(cancel_error)
        if status_known and worker_status in (None,
                                              status_lib.ClusterStatus.STOPPED):
            logger.info(
                f'Cancelling the pool submission of job {job_id} on worker '
                f'{cluster_name} failed, but the worker is {status_str}, e.g. '
                'its pod was preempted or deleted. Nothing of the job is left '
                'running there, and the pool recycles the worker; treating it '
                f'as cleaned up. Cancel error: {cancel_error_str}')
            return
        worker_up = worker_status in (status_lib.ClusterStatus.UP,
                                      status_lib.ClusterStatus.AUTOSTOPPING)
        if last_attempt:
            if (status_known and not worker_up and
                    not _pool_worker_may_run_jobs(cluster_name, worker_handle)):
                logger.warning(
                    f'Cancelling the pool submission of job {job_id} on '
                    f'worker {cluster_name} failed on every attempt, and the '
                    f'worker is still {status_str} with no node running, e.g. '
                    'its pod was evicted and stays Failed until it is '
                    'deleted. The pool recycles a worker that is not UP; '
                    'treating it as cleaned up. Last cancel error: '
                    f'{cancel_error_str}')
                return
            raise cancel_error
        logger.warning(
            f'Failed to cancel the pool submission of job {job_id} on worker '
            f'{cluster_name} (attempt {attempt}, worker status: '
            f'{status_str}): {cancel_error_str}. Retrying.')
        delay = backoff.current_backoff()
        waited_seconds += delay
        time.sleep(delay)


# How long a job group cancel waits for a SUCCEEDED member to finish its event
# callback and log copy, which have no timeout of their own.
_SUCCEEDED_MEMBER_WAIT_SECONDS = 60

# `sky down/stop --graceful` cancels the cluster's jobs, then flushes uploads
# before teardown. A job cancelled within this window after the user's down or
# stop event is left to it; the cluster then goes away and is recovered.
_USER_TEARDOWN_WINDOW_SECONDS = 30 * 60
_USER_TEARDOWN_EVENTS_TO_SCAN = 20


async def create_background_task(coro: typing.Coroutine) -> asyncio.Task:
    """Create a background task and add it to the set of background tasks.

    Main reason we do this is since tasks are only held as a weak reference in
    the executor, we need to keep a strong reference to the task to avoid it
    being garbage collected.

    Args:
        coro: The coroutine to create a task for.

    Returns:
        The created task.
    """
    async with _background_tasks_lock:
        task = asyncio.create_task(coro)
        _background_tasks.add(task)
        # TODO(cooperc): Discard needs a lock?
        task.add_done_callback(_background_tasks.discard)
    return task


def _cluster_cost_units(cluster_name: str) -> int:
    """The cost units of a job running on this cluster, or the full cost.

    Reads the cluster's handle and asks the runtime that owns it. Blocking
    (database reads), so async callers run it in a thread.
    """
    handle = global_user_state.get_handle_from_cluster_name(cluster_name)
    return _job_cost_units(managed_job_runtime.cost_units(handle))


def _job_cost_units(units: Optional[int]) -> int:
    """A runtime-reported job cost, or the full cost if it reported none.

    A cost above the full cost, or one that is not a positive integer, is
    ignored: a runtime can only make a job count for less than a full job.
    """
    if units is None:
        return controller_utils.JOB_COST_UNITS
    if (isinstance(units, bool) or not isinstance(units, int) or
            not 1 <= units <= controller_utils.JOB_COST_UNITS):
        logger.warning(f'Ignoring job cost {units!r} reported by a runtime: '
                       'not an integer from 1 to '
                       f'{controller_utils.JOB_COST_UNITS}.')
        return controller_utils.JOB_COST_UNITS
    return units


def _get_dag(job_id: int) -> 'sky.Dag':
    """Parse a fresh Dag from the job's stored YAML.

    Deliberately not cached: the controller mutates the in-memory task
    objects while running the job (e.g. StrategyExecutor.make strips
    job_recovery from the task's resources), so every caller must get its
    own freshly parsed DAG rather than a shared mutable object.
    """
    dag_content = file_content_utils.get_job_dag_content(job_id)
    if dag_content is None:
        raise RuntimeError('Managed job DAG YAML content is unavailable for '
                           f'job {job_id}. This can happen if the job was '
                           'submitted before file migration completed or if '
                           'the submission failed to persist the DAG. Please '
                           're-submit the job.')

    # Auto-detect YAML type (JobGroup or chain DAG) and parse accordingly
    dag = dag_utils.load_dag_from_yaml_str(dag_content)
    assert dag.name is not None, dag
    return dag


def _add_k8s_annotations(task: 'sky.Task', job_id: int) -> None:
    """Adds Kubernetes pod config annotations to the task resources.

    This function is a NOP for non-Kubernetes resources, as
    the kubernetes specific config is not used when launching
    a cluster on other clouds.
    """
    # Pass only the annotations we are adding: Resources.copy() overlays this
    # on top of the resource's existing overrides, so passing the whole config
    # would merge it with itself. That is not a no-op -- it duplicates every
    # list without a patch merge key (e.g. tolerations) and trips the
    # imagePullSecrets merge branch.
    annotations_override = {
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'annotations': {
                        'skypilot-managed-job-id': str(job_id),
                        'skypilot-managed-job-name': str(task.name),
                    }
                }
            }
        }
    }
    resource_type = type(task.resources)
    new_resources_list: List['sky.Resources'] = [
        original_resource.copy(_cluster_config_overrides=annotations_override)
        for original_resource in task.resources
    ]

    # Set the new resources back to the task
    task.set_resources(resource_type(new_resources_list))


def _task_uses_kubernetes(task: 'sky.Task') -> bool:
    """Whether any of the task's resources target Kubernetes.

    JobGroup tasks are pinned to a single cloud by the optimizer before
    reaching the controller, so checking all resource candidates is
    equivalent to checking the pinned cloud. In-group networking (hostname
    discovery) is only supported on Kubernetes.
    """
    for res in task.resources:
        if res.cloud is not None and str(res.cloud).lower() == 'kubernetes':
            return True
    return False


def _deadline_specs(task: 'sky.Task') -> Dict[str, Optional[int]]:
    """The task's deadlines in seconds (None if unset), for its specs.

    ControllerManager.deadline_loop reads them back from the DB, so a
    deadline survives controller restarts.
    """
    wait_seconds = None
    wait_timeout = task.job.get('wait_for_scheduling_timeout')
    if wait_timeout is not None:
        wait_seconds = resources_utils.parse_positive_duration_seconds(
            wait_timeout, 'job.wait_for_scheduling_timeout')
    return {'wait_for_scheduling_timeout_seconds': wait_seconds}


def _keep_minutes_after_error(task: 'sky.Task') -> int:
    """Minutes to keep a failed task's cluster alive (0 = terminate now).

    Delegates to ``recovery_strategy.keep_minutes_after_error``.
    """
    return recovery_strategy.keep_minutes_after_error(task)


def _extend_retention_autodown(cluster_name: str,
                               idle_minutes: int) -> Optional[str]:
    """Extend a retained cluster's idle autodown; return its identity.

    Runs in a worker thread. The cluster launched with only the base
    autodown leak guard, so a successful job-group member idles no
    longer than that; once a failure keeps the cluster for debugging,
    the guard must cover the retention window instead of cutting it
    short. Best-effort: if extending fails, the controller's own
    teardown still ends the window, but the cluster may autodown
    first.

    Returns the cluster's ``cluster_hash`` (``None`` if its record is
    gone or unreadable), so a deferred teardown can tell the retained
    cluster apart from a same-named replacement launched later.
    """
    try:
        record = global_user_state.get_cluster_from_name(
            cluster_name, include_user_info=False, summary_response=True)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to look up cluster {cluster_name} to '
                       f'extend its autodown for the '
                       f'job.keep_minutes_after_error window: {e}')
        return None
    if record is None:
        return None
    # Pin the cluster's recorded workspace, as terminate_cluster does:
    # this runs in the controller daemon, whose active workspace may
    # not be the cluster's.
    workspace = record.get('workspace')
    workspace_ctx: contextlib.AbstractContextManager = (
        skypilot_config.local_active_workspace_ctx(workspace)
        if workspace else contextlib.nullcontext())
    try:
        with workspace_ctx:
            core.autostop(cluster_name, idle_minutes, down=True)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to extend autodown of cluster '
                       f'{cluster_name} to {idle_minutes} idle minutes '
                       f'for the job.keep_minutes_after_error window; '
                       f'it may autodown before the window ends: {e}')
    return record.get('cluster_hash')


def _build_task_specs(
    executor: 'recovery_strategy.StrategyExecutor',) -> Dict[str, Any]:
    """Merge base and strategy-specific task specs with collision detection."""
    base_specs: Dict[str, Any] = {
        'max_restarts_on_errors': executor.max_restarts_on_errors,
        'recover_on_exit_codes': executor.recover_on_exit_codes,
    }
    # The executor's DAG holds exactly the one task it runs.
    base_specs.update(_deadline_specs(executor.dag.tasks[0]))
    strategy_specs = executor.task_specs()
    overlap = set(base_specs) & set(strategy_specs)
    if overlap:
        raise ValueError(f'Strategy task_specs() conflicts with base spec '
                         f'keys: {overlap}')
    base_specs.update(strategy_specs)
    return base_specs


def _format_duration(seconds: float) -> str:
    """E.g. 7200 -> '2h', 5430 -> '1h 30m 30s', as in `sky jobs queue`."""
    return log_utils.readable_time_duration(0, seconds, absolute=True)


class _DeadlineBreach(typing.NamedTuple):
    """A task that exceeded one of its deadlines."""
    kind: managed_job_state.DeadlineKind
    # The deadline, in seconds.
    limit_seconds: int
    # Short human-readable reason naming the deadline.
    reason: str


def _deadline_breach(specs: Dict[str, Any], task_row: Dict[str, Any],
                     now: float) -> Optional[_DeadlineBreach]:
    """Return the deadline a task has exceeded, or None.

    Decides from the task's persisted specs and timestamps only, so any
    controller process evaluating it gets the same answer.

    Args:
        specs: The task's persisted specs (see _build_task_specs).
        task_row: The task's row: 'status', 'submitted_at' and 'start_at'.
        now: Current time, as epoch seconds.
    """
    status = task_row['status']
    if (status.is_terminal() or
            status == managed_job_state.ManagedJobStatus.CANCELLING):
        return None
    # start_at is written once, on the first start, so the timeout covers
    # only the wait before it.
    wait_timeout = specs.get('wait_for_scheduling_timeout_seconds')
    submitted_at = task_row['submitted_at']
    if (wait_timeout is not None and task_row['start_at'] is None and
            submitted_at is not None):
        waited = now - submitted_at
        if waited >= wait_timeout:
            return _DeadlineBreach(
                kind=managed_job_state.DeadlineKind.WAIT_FOR_SCHEDULING_TIMEOUT,
                limit_seconds=wait_timeout,
                reason=('task did not start within '
                        'job.wait_for_scheduling_timeout='
                        f'{_format_duration(wait_timeout)} (waited '
                        f'{_format_duration(waited)})'))
    return None


def _has_pending_cancel_signal(job_id: int) -> bool:
    """Whether a user cancel signal awaits ControllerManager.cancel_job()."""
    return cancel_signal.exists(job_id)


def _download_logs_from_named_cluster(controller: 'JobController',
                                      task_id: Optional[int], cluster_name: str,
                                      job_id_on_cluster: Optional[int]) -> bool:
    """Downloads a task's logs from its cluster, found by name.

    The lookup has no workspace filter, matching
    `managed_job_utils.terminate_cluster`. A filtered lookup
    (`backend_utils.get_clusters`) only sees the clusters that the job's user
    can read in this process, so it can miss a live cluster that teardown
    then deletes, and the logs are lost.

    Runs in a worker thread: the download is pinned to the cluster's recorded
    workspace, which is thread-local.

    Returns:
        False if the cluster has no record, so no download was attempted.
    """
    record = global_user_state.get_cluster_from_name(cluster_name,
                                                     include_user_info=False,
                                                     summary_response=True)
    if record is None:
        return False
    workspace = record.get('workspace')
    workspace_ctx: contextlib.AbstractContextManager = (
        skypilot_config.local_active_workspace_ctx(workspace)
        if workspace else contextlib.nullcontext())
    with workspace_ctx:
        controller.download_log_and_stream(task_id, record.get('handle'),
                                           job_id_on_cluster)
    return True


def _stream_task_logs_to_controller_log() -> bool:
    """Whether finished task logs are copied into the controller log."""
    return skypilot_config.get_nested(
        ('jobs', 'controller', 'stream_task_logs_to_controller_log'), True)


def _precheck_failure_reason(e: exceptions.ProvisionPrechecksError) -> str:
    return '; '.join(
        common_utils.format_exception(reason, use_bracket=True)
        for reason in e.reasons)


def _user_job_failure_reason(job_id: int) -> str:
    """Failure reason for a failed user job, pointing at the log that holds
    the task output."""
    if _stream_task_logs_to_controller_log():
        return ('To see the details, run: '
                f'sky jobs logs --controller {job_id}')
    return f'To see the details, run: sky jobs logs {job_id}'


# How many times to retry the emergency-recovery bookkeeping when it fails
# with something other than a transient database error. A database outage
# is retried for as long as it lasts (each individual DB call inside the
# bookkeeping additionally retries it via sky.utils.db.retries); an error
# of any other kind that recurs this many times is taken to be
# deterministic, and only then do we fall back to failing the job.
_EMERGENCY_BOOKKEEPING_ROUNDS = 5


def _runtime_infra(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle']
) -> Dict[str, Optional[str]]:
    """Cloud, region and zone recorded with a runtime's placement."""
    resources = getattr(handle, 'launched_resources', None)
    cloud = getattr(resources, 'cloud', None)
    return {
        'cloud': str(cloud) if cloud is not None else None,
        'region': getattr(resources, 'region', None),
        'zone': getattr(resources, 'zone', None),
    }


def _task_cluster_num_nodes(
    task: 'sky.Task',
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'] = None
) -> int:
    """Number of cluster nodes the task runs on.

    Usually task.num_nodes. Each task node of a multi-host TPU slice on
    Kubernetes is one slice with one cluster node (pod) per VM, so a
    single-node task there still spans several cluster nodes. Uses the
    handle's launched resources when given, else the task's requested
    resources (the largest slice among them).
    """
    launched_resources = getattr(handle, 'launched_resources', None)
    if launched_resources is not None:
        vms_per_slice = kubernetes_utils.tpu_vms_per_slice(launched_resources)
    else:
        vms_per_slice = max(
            (kubernetes_utils.tpu_vms_per_slice(r) for r in task.resources),
            default=1)
    return task.num_nodes * vms_per_slice


class _TaskRunAction(enum.Enum):
    """What the controller should do with a task when (re)entering run()."""
    # The task already finished in a previous controller incarnation.
    SKIP = 'skip'
    # The task was mid-flight when the previous controller died.
    RESUME = 'resume'
    # The task has not started yet.
    FRESH = 'fresh'


def _task_run_action(
    task_status: Optional['managed_job_state.ManagedJobStatus']
) -> _TaskRunAction:
    """Classify a task for JobController.run()'s sequential task loop.

    Keyed on the task's OWN status, not on the job's aggregate "latest
    non-terminal task" status: for a pipeline whose earlier task already
    SUCCEEDED while a later task is still PENDING, the aggregate status is
    PENDING, which would otherwise make the controller treat the finished
    earlier task as a fresh start and re-issue STARTING for it. STARTING can
    only be set on a task that is still PENDING with a NULL end_at, so that
    update matches no rows and raises; run()'s cleanup then cancels the
    still-PENDING later task, tearing down an otherwise healthy pipeline.

    A task that fell back to PENDING for a launch retry backoff is correctly
    classified as FRESH: it is still PENDING with a NULL end_at, so
    re-issuing STARTING for it is exactly right.

    Args:
        task_status: The task's own persisted status, or None if the task
            has no row yet (e.g. a pipeline task that hasn't been reached).

    Returns:
        The action the controller should take for this task.
    """
    if task_status is None or (task_status
                               == managed_job_state.ManagedJobStatus.PENDING):
        return _TaskRunAction.FRESH
    if task_status.is_terminal():
        return _TaskRunAction.SKIP
    # STARTING/RUNNING/RECOVERING/CANCELLING/... : the task was mid-flight
    # when the previous controller incarnation died.
    return _TaskRunAction.RESUME


class JobController:
    """Controls the lifecycle of a single managed job.

    This controller executes the chain DAG recorded for the job by:
    - Loading the DAG and preparing per-task environment variables so each task
      has a stable global job identifier across recoveries.
    - Launching the task on the configured backend (``CloudVmRayBackend``),
      optionally via a pool.
    - Persisting state transitions to the managed jobs state store
      (e.g., STARTING → RUNNING → SUCCEEDED/FAILED/CANCELLED).
    - Monitoring execution, downloading/streaming logs, detecting failures or
      preemptions, and invoking recovery through
      ``recovery_strategy.StrategyExecutor``.
    - Cleaning up clusters and ephemeral resources when tasks finish.

    Concurrency and coordination:
    - Runs inside an ``asyncio`` event loop.
    - Shares a ``starting`` set, guarded by ``starting_lock`` and signaled via
      ``starting_signal``, to throttle concurrent launches across jobs that the
      top-level ``Controller`` manages.

    Key attributes:
    - ``_job_id``: Integer identifier of this managed job.
    - ``_dag`` / ``_dag_name``: The job definition and metadata loaded from the
      database-backed job YAML.
    - ``_backend``: Backend used to launch and manage clusters.
    - ``_pool``: Optional pool name if using a pool.
    - ``starting`` / ``starting_lock`` / ``starting_signal``: Shared scheduler
      coordination primitives. ``starting_lock`` must be used for accessing
      ``starting_signal`` and ``starting``
    - ``_strategy_executor``: Recovery/launch strategy executor (created per
      task).
    """

    # Whether this job is the top-level job of its tree (not itself launched
    # from another job). Only the root sweeps the jobs launched under it when
    # it finishes; a dynamic member finishing leaves its own children to the
    # root's lifecycle. Set in _load_dag; the class default keeps controllers
    # built without __init__ (tests) from sweeping anything.
    _is_tree_root: bool = False
    # Set once the jobs launched from this job (dynamic job group members)
    # have been swept, so the job-group sweep and run()'s completion backstop
    # don't signal them twice. Class default for the same reason.
    _dynamic_members_swept: bool = False
    # Shared map of job cost units (see __init__). Class default for the same
    # reason: controllers built without __init__ count no costs.
    _job_costs: Optional[Dict[int, int]] = None
    # job.keep_minutes_after_error retention deadlines (cluster name ->
    # event-loop time) and their scheduled teardown tasks, for job-group
    # members whose clusters are not torn down by their own monitor.
    # Class defaults for the same reason; lazily created per instance by
    # _retention_state().
    _retention_deadlines: Optional[Dict[str, float]] = None
    _retention_teardown_tasks: Optional[Dict[str, 'asyncio.Task']] = None

    def __init__(
        self,
        job_id: int,
        starting: Set[int],
        starting_lock: asyncio.Lock,
        starting_signal: asyncio.Condition,
        pool: Optional[str] = None,
        rank: Optional[int] = None,
        job_costs: Optional[Dict[int, int]] = None,
    ) -> None:
        """Initialize a ``JobsController``.

        Args:
            job_id: Integer ID of the managed job.
            starting: Shared set of job IDs currently in the STARTING phase,
                used to limit concurrent launches.
            starting_lock: ``asyncio.Lock`` guarding access to the shared
                scheduler state (e.g., the ``starting`` set).
            starting_signal: ``asyncio.Condition`` used to notify when a job
                exits STARTING so more jobs can be admitted.
            pool: Optional pool name. When provided, the job is
                submitted to the pool rather than launching a dedicated
                cluster.
            rank: Optional rank of the job that can be used to partition
                workloads.
            job_costs: Shared map from job ID to the cost units the job counts
                for against its controller process's job cap, guarded by
                ``starting_lock``. This job updates its entry once its cluster
                is up. None when nothing counts costs (tests).
        """

        self.starting = starting
        self._job_costs = job_costs
        self.starting_lock = starting_lock
        self.starting_signal = starting_signal
        # Armed by _handle_unexpected_error; slept at the top of the next
        # retry attempt in run() (inside its `try`, so that a task.cancel()
        # during the sleep is handled by the normal cancellation path).
        self._emergency_backoff_seconds: Optional[float] = None
        # The task running run(); set when run() starts.
        self._run_task: Optional[asyncio.Task] = None
        self._retention_deadlines = {}
        self._retention_teardown_tasks = {}

        logger.info('Initializing JobsController for job_id=%s', job_id)

        self._job_id = job_id
        self._backend = cloud_vm_ray_backend.CloudVmRayBackend()
        self._pool = pool
        self._rank = rank
        logger.info(f'Rank for job {self._job_id}: {self._rank}')

    def _cancel_run_task(self) -> None:
        """Cancel run() the way `sky jobs cancel` does, from a task monitor.

        Only acts for a job-group member, whose monitor is a child task. In
        run()'s own task a self-cancel would stay pending and interrupt the
        cleanup awaits in run()'s finally; the caller's raise is enough there.
        """
        if (self._run_task is not None and
                self._run_task is not asyncio.current_task()):
            self._run_task.cancel()

    async def load_dag(self) -> None:
        """Load the job's DAG off the event loop; must run before run()."""
        await asyncio.to_thread(self._load_dag)

    @property
    def loaded_dag(self) -> Optional['sky.Dag']:
        """The DAG load_dag last parsed, or None if it never ran.

        Cleanup falls back to it when the stored YAML can no longer be read
        (the job's record is gone): it still names the job's clusters.
        """
        return getattr(self, '_dag', None)

    @property
    def pool_submission(self) -> Tuple[Optional[str], Optional[int]]:
        """(pool worker, job ID on it) of the current pool submission.

        The in-memory copy of what get_pool_submit_info reads from the job's
        record, for cleanup when that record is gone. (None, None) for a
        job that is not on a pool or has not been submitted.
        """
        executor = getattr(self, '_strategy_executor', None)
        if self._pool is None or executor is None:
            return None, None
        return executor.cluster_name, executor.job_id_on_pool_cluster

    def _load_dag(self) -> None:
        """(Re)load the job's DAG and set up per-task environment variables.

        Called at init and again before each emergency-recovery retry. Each
        call parses a fresh DAG: parts of the job loop mutate the in-memory
        task objects (e.g. StrategyExecutor.make strips job_recovery from
        the task's resources), so a retry must start from a freshly parsed
        DAG rather than the state the failed attempt left behind.
        """
        self._dag = _get_dag(self._job_id)
        self._dag_name = self._dag.name
        logger.info(f'Loaded DAG: {self._dag}')

        # pylint: disable=line-too-long
        # Add a unique identifier to the task environment variables, so that
        # the user can have the same id for multiple recoveries.
        #   Example value: sky-2022-10-04-22-46-52-467694_my-spot-name_spot_id-17-0
        job_id_env_vars = []
        for i, task in enumerate(self._dag.tasks):
            if len(self._dag.tasks) <= 1:
                task_name = self._dag_name
            else:
                assert task.name is not None, task
                task_name = task.name
                # This is guaranteed by the jobs.launch API, where we fill in
                # the task.name with
                # dag_utils.maybe_infer_and_fill_dag_and_task_names.
                assert task_name is not None, self._dag
                task_name = f'{self._dag_name}_{task_name}'

            job_id_env_var = common_utils.get_global_job_id(
                self._backend.run_timestamp,
                f'{task_name}',
                str(self._job_id),
                task_id=i,
                is_managed_job=True)
            job_id_env_vars.append(job_id_env_var)

        # SKYPILOT_ROOT_JOB_ID marks a task as part of a job tree and names
        # the tree's top-level job: a job group's tasks get the group's own
        # id, a dynamic member's tasks get the member's root. A plain
        # top-level job gets none, so its nested launches stay top-level as
        # they always have. The SDK attaches a launch to the tree exactly
        # when the variable is present, so this is the one place that
        # decides which jobs' children join a group.
        own_row = managed_job_state.get_job_info_row(self._job_id)
        # The row exists: _get_dag above read the DAG out of it.
        assert own_row is not None, self._job_id
        in_job_tree = (self._dag.is_job_group() or
                       own_row.root_job_id is not None)
        root_job_id = own_row.tree_root_job_id if in_job_tree else None
        self._is_tree_root = own_row.root_job_id is None

        for i, task in enumerate(self._dag.tasks):
            task_envs = task.envs or {}
            task_envs[constants.TASK_ID_ENV_VAR] = job_id_env_vars[i]
            task_envs[constants.TASK_ID_LIST_ENV_VAR] = '\n'.join(
                job_id_env_vars)
            task_envs[constants.MANAGED_JOB_ID_ENV_VAR] = str(self._job_id)
            if root_job_id is not None:
                task_envs[constants.ROOT_JOB_ID_ENV_VAR] = str(root_job_id)
            else:
                # The controller owns this marker both ways: a value the
                # user put in the task YAML must not make a plain job's
                # nested launches attach to some other job.
                task_envs.pop(constants.ROOT_JOB_ID_ENV_VAR, None)
            # Add SKYPILOT_JOB_RANK if it's set in the context or os.environ
            # (os.environ may be hijacked to use ContextualEnviron which includes context overrides)
            if self._rank is not None:
                task_envs['SKYPILOT_JOB_RANK'] = str(self._rank)
            else:
                task_envs['SKYPILOT_JOB_RANK'] = '0'
            task.update_envs(task_envs)

    def download_log_and_stream(
        self,
        task_id: Optional[int],
        handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle'],
        job_id_on_pool_cluster: Optional[int],
    ) -> None:
        """Downloads and streams the logs of the current job with given task ID.

        We do not stream the logs from the cluster directly, as the
        download and stream should be faster, and more robust against
        preemptions or ssh disconnection during the streaming.

        When a logging agent forwards the job's logs to an external store AND a
        log reader is registered to stream them back, that external store is the
        durable copy, so we skip pulling the logs back to the controller
        entirely; ``sky jobs logs`` streams them on demand (from the cluster
        while it is alive, then from the external store once it is gone). If the
        logs are forwarded but there is no reader to read them back (e.g. a
        write-only logging store), we still keep the local copy so ``sky jobs
        logs`` can serve a finished job's logs.

        A registered ``LogDeliverySource`` may report that this cluster's logs
        were not delivered; we then keep the local copy instead of skipping
        it.
        """
        in_store, undelivered_reason = managed_job_utils.logs_in_external_store(
            handle)
        if in_store:
            logger.info(
                f'Logging agent and log reader are configured for job '
                f'{self._job_id}; logs are forwarded to the external store '
                'and read back on demand. Skipping downloading and '
                'streaming the logs to the controller.')
            return
        if undelivered_reason is not None:
            logger.warning(
                f'Logs of job {self._job_id} are not confirmed to have reached '
                f'the external log store ({undelivered_reason}); keeping a '
                'copy on the controller so they stay readable.')
        if handle is None:
            logger.info(f'Cluster for job {self._job_id} is not found. '
                        'Skipping downloading and streaming the logs.')
            return

        managed_job_logs_dir = os.path.join(constants.SKY_LOGS_DIRECTORY,
                                            'managed_jobs',
                                            f'job-id-{self._job_id}')

        def _persist_local_log_file(local_log_file: str) -> None:
            # Persist the log path for the current task so it can be accessed
            # after the job finishes. Do this as early as possible -- right
            # after the log is synced down, before the (potentially minutes-
            # long for multi-GB logs) re-stream into the controller log --
            # so the dashboard can serve the job's logs immediately instead
            # of showing "already in terminal state" until the re-stream
            # completes.
            managed_job_state.set_local_log_file(self._job_id, task_id,
                                                 local_log_file)
            # Scan the complete downloaded log for external links and persist
            # them. The full log on local disk is the definitive source, so a
            # link surfaces even if the user never streamed it.
            self._extract_and_store_log_links(task_id, local_log_file)

        log_file = None
        if managed_job_runtime.is_registered():
            log_file = managed_job_runtime.download_logs(
                handle, self._job_id, task_id)
            if log_file is not None:
                _persist_local_log_file(log_file)
        if log_file is None:
            log_file = controller_utils.download_and_stream_job_log(
                self._backend,
                handle,
                managed_job_logs_dir,
                job_ids=[str(job_id_on_pool_cluster)]
                if job_id_on_pool_cluster is not None else None,
                on_downloaded=_persist_local_log_file,
                stream_to_console=_stream_task_logs_to_controller_log())
        if log_file is None:
            logger.warning(
                f'No log file was downloaded for job {self._job_id}, '
                f'task {task_id}')

        logger.info(f'\n== End of logs (ID: {self._job_id}) ==')

    def _extract_and_store_log_links(self, task_id: Optional[int],
                                     local_log_file: str) -> None:
        """Scan a downloaded job log for external links and persist them.

        Runs once per downloaded log (on every terminal-state and on-demand
        download). Matching against the live ``dashboard.external_links`` config
        happens here, in one place; the result is merged into ``spot.links``,
        which the dashboard renders. Best-effort: never let it break the log
        download path.
        """
        if task_id is None:
            return
        try:
            patterns = log_links.get_patterns()
            if not patterns:
                return
            if not local_log_file or not os.path.exists(local_log_file):
                return
            with open(local_log_file, 'r', encoding='utf-8',
                      errors='replace') as f:
                links = log_links.extract_links_from_lines(f, patterns)
            if links:
                managed_job_state.update_links(self._job_id, task_id, links)
                logger.debug(f'Extracted external links from log: {links}')
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                'Failed to extract external links from log file '
                f'{local_log_file}: {common_utils.format_exception(e)}')

    async def _update_live_log_links(self, task_id: Optional[int],
                                     cluster_name: Optional[str],
                                     job_id_on_pool_cluster: Optional[int],
                                     found_labels: Set[str]) -> bool:
        """Best-effort: surface external links from a running job's logs.

        Reads candidate URLs harvested by the worker's skylet from job metadata
        and matches them against the configured patterns here (one matcher, live
        config), merging matches into ``spot.links``. The terminal-state scan is
        the definitive backstop, so this only makes links appear sooner; any
        failure is swallowed.

        Returns True when there is nothing left to do (every configured pattern
        has matched, or none are configured), so the caller can stop polling.
        """
        if task_id is None or cluster_name is None:
            return True
        try:
            patterns = log_links.get_patterns()
            if not patterns:
                return True
            if len(found_labels) >= len(patterns):
                return True
            handle = await asyncio.to_thread(
                global_user_state.get_handle_from_cluster_name, cluster_name)
            if handle is None:
                return False
            job_ids = ([job_id_on_pool_cluster]
                       if job_id_on_pool_cluster is not None else None)
            metadata_by_job = await asyncio.to_thread(
                self._backend.get_job_metadata, handle, job_ids)
            candidates: List[str] = []
            for meta in metadata_by_job.values():
                urls = meta.get(log_links.EXTRACTED_URLS_METADATA_KEY)
                if isinstance(urls, list):
                    candidates.extend(urls)
            if candidates:
                new_links = {
                    label: url
                    for label, url in log_links.match_links(
                        candidates, patterns).items()
                    if label not in found_labels
                }
                if new_links:
                    await managed_job_state.update_links_async(
                        self._job_id, task_id, new_links)
                    found_labels.update(new_links.keys())
            return len(found_labels) >= len(patterns)
        except Exception as e:  # pylint: disable=broad-except
            logger.debug('Failed to update live external links: '
                         f'{common_utils.format_exception(e)}')
            return False

    async def _cleanup_cluster(self, cluster_name: Optional[str]) -> None:
        if cluster_name is None:
            return
        if self._pool is None:
            await asyncio.to_thread(managed_job_utils.terminate_cluster,
                                    cluster_name)

    def _retention_state(
            self) -> typing.Tuple[Dict[str, float], Dict[str, asyncio.Task]]:
        """Retention deadlines and teardown tasks, created on first use."""
        if not isinstance(self._retention_deadlines, dict):
            self._retention_deadlines = {}
        if not isinstance(self._retention_teardown_tasks, dict):
            self._retention_teardown_tasks = {}
        return self._retention_deadlines, self._retention_teardown_tasks

    def _retention_seconds_left(self, cluster_name: str) -> float:
        """Seconds until a cluster's debugging window ends (<= 0: over)."""
        deadlines, _ = self._retention_state()
        deadline = deadlines.get(cluster_name)
        if deadline is None:
            return 0.0
        return deadline - asyncio.get_running_loop().time()

    async def _teardown_retained_cluster(
            self,
            task_id: int,
            cluster_name: str,
            delay_seconds: float,
            cluster_hash: Optional[str] = None) -> None:
        """Terminate a retained cluster once its debugging window ends.

        The cluster is resolved by name at the deadline, so verify it
        is still the retained one: if it was torn down meanwhile (the
        job was cancelled, or the user ran ``sky down``) and a new
        cluster was launched under the same name, that replacement is
        not this job's to delete. A ``cluster_hash`` of ``None`` (the
        record was unreadable when retention started) falls back to
        terminating by name.
        """
        try:
            await asyncio.sleep(delay_seconds)
            if cluster_hash is not None:
                try:
                    record = await asyncio.to_thread(
                        global_user_state.get_cluster_from_name,
                        cluster_name,
                        include_user_info=False,
                        summary_response=True)
                except Exception as e:  # pylint: disable=broad-except
                    logger.warning(
                        f'Failed to verify cluster {cluster_name} before '
                        f'its job.keep_minutes_after_error teardown; '
                        f'skipping it rather than risk terminating a '
                        f'same-named replacement: {e}')
                    return
                if record is None:
                    logger.info(f'Cluster {cluster_name} is already gone; its '
                                f'job.keep_minutes_after_error teardown is a '
                                f'no-op.')
                    return
                if record.get('cluster_hash') != cluster_hash:
                    logger.warning(
                        f'Cluster {cluster_name} was replaced during its '
                        f'job.keep_minutes_after_error window; not '
                        f'terminating the replacement.')
                    return
            logger.info(
                f'job.keep_minutes_after_error window elapsed for job '
                f'{self._job_id} (task: {task_id}); terminating cluster '
                f'{cluster_name}.')
            await self._cleanup_cluster(cluster_name)
        finally:
            deadlines, teardown_tasks = self._retention_state()
            # Only clear the entry this teardown owns: a newer
            # retention for the same cluster may have replaced it.
            if teardown_tasks.get(cluster_name) is asyncio.current_task():
                teardown_tasks.pop(cluster_name, None)
                deadlines.pop(cluster_name, None)

    async def _cancel_retention_teardowns(self) -> None:
        """Revoke every scheduled retention teardown.

        Called as the controller run ends (user cancel included): the
        job's clusters are torn down by the final cleanup right after,
        so a teardown still sleeping until its retention deadline
        would only fire later, by name, against whatever cluster then
        holds that name.
        """
        deadlines, teardown_tasks = self._retention_state()
        pending = [task for task in teardown_tasks.values() if not task.done()]
        deadlines.clear()
        teardown_tasks.clear()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _keep_cluster_after_error(self,
                                        task_id: int,
                                        task: 'sky.Task',
                                        cluster_name: str,
                                        *,
                                        defer_teardown: bool = False) -> None:
        """Keep a failed task's cluster alive for debugging, if configured.

        With ``job.keep_minutes_after_error`` set, keep the cluster for
        that long. The task is already marked FAILED, so the job shows
        its final state while the cluster is still reachable over SSH.
        Pool jobs share their cluster with other jobs and never
        terminate it, so there is nothing to keep. A user who is done
        debugging can run ``sky down <cluster>`` at any time, after
        which the eventual termination is a no-op (and a same-named
        replacement cluster is left alone).

        By default this waits out the window before returning, so the
        caller's cleanup terminates the cluster only afterwards;
        cancelling the wait (e.g. the controller shutting down) ends it
        early and cleanup proceeds as usual.

        With ``defer_teardown`` (job-group members, whose clusters the
        group cleans up), record the retention deadline and schedule an
        independent teardown at that deadline, then return at once:
        sleeping here would hold up the member's completion (delaying
        auxiliary termination), while the group's end-of-run cleanup
        could come long after the window, and auxiliary cleanup could
        cut it short. Group and auxiliary cleanup consult the recorded
        deadline instead (see ``_cleanup_job_group_clusters`` and
        ``_terminate_auxiliary_jobs``).
        """
        keep_minutes = _keep_minutes_after_error(task)
        if keep_minutes <= 0 or self._pool is not None:
            return
        logger.info(
            f'Keeping cluster {cluster_name} alive for {keep_minutes} '
            f'minute(s) after the failure of job {self._job_id} '
            f'(task: {task_id}) for debugging '
            '(job.keep_minutes_after_error). SSH into it with '
            f'`sky ssh {cluster_name}`; it will be terminated afterwards. '
            'Run `sky down '
            f'{cluster_name}` to terminate it sooner.')
        # Only now, on failure, extend the cluster's idle autodown
        # past the base leak guard so it cannot cut the window short.
        # Doing it at launch would keep successful job-group members
        # idling (and billing) until the group cleanup.
        cluster_hash = await asyncio.to_thread(
            _extend_retention_autodown, cluster_name,
            recovery_strategy.autodown_minutes(task))
        if defer_teardown:
            deadlines, teardown_tasks = self._retention_state()
            previous_teardown = teardown_tasks.get(cluster_name)
            deadlines[cluster_name] = (asyncio.get_running_loop().time() +
                                       keep_minutes * 60)
            teardown_tasks[cluster_name] = asyncio.create_task(
                self._teardown_retained_cluster(task_id,
                                                cluster_name,
                                                keep_minutes * 60,
                                                cluster_hash=cluster_hash),
                name=f'retention-teardown-{cluster_name}')
            if previous_teardown is not None and not previous_teardown.done():
                # Superseded by the teardown above; its finally must
                # not clear the new entry (it checks ownership).
                previous_teardown.cancel()
            return
        await asyncio.sleep(keep_minutes * 60)
        logger.info(f'job.keep_minutes_after_error window elapsed for job '
                    f'{self._job_id} (task: {task_id}); terminating cluster '
                    f'{cluster_name}.')

    async def _get_cluster_job_exit_codes(
        self, job_id: Optional[int],
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle'
    ) -> Optional[list]:
        """Retrieve exit codes from the remote cluster.

        Args:
            job_id: The job ID on the remote cluster.
            handle: The handle to the cluster.

        Returns:
            List of exit codes, or None if not available.
        """
        if managed_job_runtime.is_registered():
            exit_codes = managed_job_runtime.get_exit_codes(handle)
            if exit_codes is not None:
                return exit_codes
        try:
            # Try gRPC first if enabled
            if handle.is_grpc_enabled_with_flag:
                try:
                    request = jobsv1_pb2.GetJobExitCodesRequest()
                    if job_id is not None:
                        request.job_id = job_id

                    response = await asyncio.to_thread(
                        backend_utils.invoke_skylet_with_retries,
                        lambda: cloud_vm_ray_backend.SkyletClient(
                            handle.get_grpc_channel()).get_job_exit_codes(
                                request))

                    return list(
                        response.exit_codes) if response.exit_codes else None
                except exceptions.SkyletMethodNotImplementedError:
                    pass  # Fall back to legacy SSH-based method

            # Legacy SSH-based method
            code = job_lib.JobLibCodeGen.get_job_exit_codes(job_id)
            returncode, stdout, stderr = await asyncio.to_thread(
                self._backend.run_on_head,
                handle,
                code,
                stream_logs=False,
                require_outputs=True,
                separate_stderr=True)

            if returncode != 0:
                logger.debug(f'Failed to retrieve exit codes: {stderr}')
                return None

            return json.loads(stdout.strip())
        except Exception as e:  # pylint: disable=broad-except
            logger.debug(f'Failed to retrieve job exit codes: {e}')
            return None

    async def _pool_task_never_got_worker(
            self, task_status: Optional['managed_job_state.ManagedJobStatus']
    ) -> bool:
        """Whether a resumed pool task stopped before any worker was picked."""
        if self._pool is None or task_status not in (
                managed_job_state.ManagedJobStatus.STARTING,
                managed_job_state.ManagedJobStatus.RECOVERING):
            return False
        cluster_name, _ = await managed_job_state.get_pool_submit_info_async(
            self._job_id)
        return cluster_name is None

    async def _count_in_full(self) -> None:
        """Count this job at the full cost until a launch reports another."""
        if self._job_costs is None:
            return
        async with self.starting_lock:
            if self._job_id in self._job_costs:
                self._job_costs[self._job_id] = controller_utils.JOB_COST_UNITS

    async def _update_cost_units(self, cluster_name: str) -> None:
        """Count this job at the cost its runtime reports for its cluster.

        A job counts in full while it launches, a pipeline's next task
        launches, or a recovery relaunches it (_count_in_full); once the
        launch brings its cluster up, or if it already had one when this
        process claimed it, it counts at that cluster's cost. A lower cost
        lets this process claim more jobs; a higher one holds off new claims
        until the process is back under its cap. Pools and job groups keep
        the full cost: their clusters are shared or several.
        """
        if (self._job_costs is None or self._pool is not None or
                self._dag.is_job_group() or
                not managed_job_runtime.is_registered()):
            return
        try:
            units = await asyncio.to_thread(_cluster_cost_units, cluster_name)
        except Exception as e:  # pylint: disable=broad-except
            # Keep the current cost; it is a capacity estimate, not a reason
            # to fail the job.
            logger.warning(
                f'Failed to get the cost of job {self._job_id} on '
                f'{cluster_name}: {common_utils.format_exception(e)}')
            return
        async with self.starting_lock:
            if self._job_costs.get(self._job_id, units) != units:
                logger.info(f'Job {self._job_id} now counts for {units} of '
                            f'{controller_utils.JOB_COST_UNITS} cost units.')
                self._job_costs[self._job_id] = units

    async def _run_one_task(self, task_id: int, task: 'sky.Task') -> bool:
        """Busy loop monitoring cluster status and handling recovery.

        When the task is successfully completed, this function returns True,
        and will terminate the cluster before returning.

        If the user program fails, i.e. the task is set to FAILED or
        FAILED_SETUP, this function will return False.
        In other cases, the function will raise exceptions.
        All the failure cases will rely on the caller to clean up the spot
        cluster(s) and storages.

        Returns:
            True if the job is successfully completed; False otherwise.

        Raises:
            exceptions.ProvisionPrechecksError: This will be raised when the
                underlying `sky.launch` fails due to precheck errors only.
                I.e., none of the failover exceptions, if
                any, is due to resources unavailability. This exception
                includes the following cases:
                1. The optimizer cannot find a feasible solution.
                2. Precheck errors: invalid cluster name, failure in getting
                cloud user identity, or unsupported feature.
                It is also raised when preparing the task spec fails, which is
                deterministic and so must not be retried.
            exceptions.ManagedJobReachedMaxRetriesError: This will be raised
                when all prechecks passed but the maximum number of retries is
                reached for `sky.launch`. The failure of `sky.launch` can be
                due to:
                1. Any of the underlying failover exceptions is due to resources
                unavailability.
                2. The cluster is preempted or failed before the job is
                submitted.
                3. Any unexpected error happens during the `sky.launch`.
            exceptions.PoolDoesNotExistError: This will be raised when the
                pool the job is bound to no longer exists (e.g. the pool was
                deleted while the job was running or recovering). This is
                unrecoverable for the job.
        Other exceptions may be raised depending on the backend.
        """
        try:
            _add_k8s_annotations(task, self._job_id)
        except Exception as e:
            # Preparing the task spec reads only the task and the job id, so a
            # failure here is deterministic and retrying cannot fix it. Report
            # it as a precheck failure instead of letting the job loop's
            # catch-all spend the emergency-recovery budget on it. This runs
            # before the resume classification below, so a resumed task lands
            # here too; its cluster is still torn down by the caller.
            raise exceptions.ProvisionPrechecksError(reasons=[e]) from e
        logger.info(
            f'Starting task {task_id} ({task.name}) for job {self._job_id}')

        # Classify this task from its OWN persisted status, not the job's
        # aggregate "latest non-terminal task" status: in a pipeline where an
        # earlier task already SUCCEEDED while this task is still PENDING,
        # the aggregate status would be PENDING, which would otherwise make
        # us treat this already-finished task as a fresh start.
        task_status = await managed_job_state.get_job_status_with_task_id_async(
            job_id=self._job_id, task_id=task_id)
        action = _task_run_action(task_status)
        if action == _TaskRunAction.SKIP:
            assert task_status is not None
            logger.info(f'Task {task_id} ({task.name}) has already been '
                        f'executed ({task_status.value}). Skipping...')
            # Propagate whether the task actually succeeded (rather than
            # unconditionally returning True), so that a pipeline stops if an
            # earlier task ended in a terminal-but-not-successful state.
            return task_status == managed_job_state.ManagedJobStatus.SUCCEEDED
        is_resume = action == _TaskRunAction.RESUME
        if is_resume:
            logger.info(f'Resuming task {task_id} from previous execution')

        callback_func = managed_job_utils.event_callback_func(
            job_id=self._job_id, task_id=task_id, task=task)

        if task.metadata.get('batch_coordinator'):
            return await self._run_batch_coordinator_task(task_id,
                                                          task,
                                                          callback_func,
                                                          is_resume=is_resume)

        if task.run is None:
            logger.info(f'Skip running task {task_id} ({task.name}) due to its '
                        'run commands being empty.')
            # Call set_started first to initialize columns in the state table,
            # including start_at and last_recovery_at to avoid issues for
            # uninitialized columns.
            await managed_job_state.set_started_async(
                job_id=self._job_id,
                task_id=task_id,
                start_time=time.time(),
                callback_func=callback_func)
            await managed_job_state.set_succeeded_async(
                job_id=self._job_id,
                task_id=task_id,
                end_time=time.time(),
                callback_func=callback_func)
            logger.info(f'Empty task {task_id} marked as succeeded immediately')
            return True

        usage_lib.messages.usage.update_task_id(task_id)
        task_id_env_var = task.envs[constants.TASK_ID_ENV_VAR]
        assert task.name is not None, task
        # Set the cluster name to None if the job is submitted
        # to a pool. This will be updated when we later calls the `launch`
        # or `recover` function from the strategy executor.
        cluster_name = managed_job_utils.generate_managed_job_cluster_name(
            task.name, self._job_id) if self._pool is None else None
        file_mounts_blob_id = await asyncio.to_thread(
            managed_job_state.get_file_mounts_blob_id, self._job_id)
        self._strategy_executor = recovery_strategy.StrategyExecutor.make(
            cluster_name,
            self._backend,
            task,
            self._job_id,
            task_id,
            self._pool,
            self.starting,
            self.starting_lock,
            self.starting_signal,
            file_mounts_blob_id=file_mounts_blob_id)
        if not is_resume:
            submitted_at = time.time()
            if task_id == 0:
                submitted_at = backend_utils.get_timestamp_from_run_timestamp(
                    self._backend.run_timestamp)

            resources_str = backend_utils.get_task_resources_str(
                task, is_managed_job=True)

            # Get full_resources_json using get_resource_config which handles
            # heterogeneous resource configurations (any_of/ordered).
            full_resources_json = None
            if task.resources:
                full_resources_json = task.get_resource_config()

            await managed_job_state.set_starting_async(
                self._job_id,
                task_id,
                self._backend.run_timestamp,
                submitted_at,
                resources_str=resources_str,
                specs=_build_task_specs(self._strategy_executor),
                callback_func=callback_func,
                full_resources_json=full_resources_json)
            logger.info(f'Submitted managed job {self._job_id} '
                        f'(task: {task_id}, name: {task.name!r}); '
                        f'{constants.TASK_ID_ENV_VAR}: {task_id_env_var}')
        elif await self._pool_task_never_got_worker(task_status):
            # Nothing reaches a pool worker before one is picked for the job,
            # so launch the task as a fresh one instead of recovering it.
            logger.info(f'Task {task_id} was waiting for a pool worker; '
                        'launching it again.')
            await managed_job_state.set_restarting_async(self._job_id,
                                                         task_id,
                                                         recovering=False)
            is_resume = False

        logger.info('Started monitoring.')

        # Launch the task's cluster, unless resuming from a controller failure.
        # A resumed task that was mid-launch first tries to continue that
        # launch; if it cannot, it is recovered below.
        remote_job_submitted_at = time.time()
        # The status a resumed task's launch was continued from, if it was.
        resumed_launch_from: Optional['managed_job_state.ManagedJobStatus'] = (
            None)
        if not is_resume:
            launch_start = time.time()
            # A pipeline's next task has no cluster yet: until its launch
            # brings one up, the job costs what any launching job costs, not
            # what the previous task's cluster cost.
            await self._count_in_full()

            # Run the launch in a separate thread to avoid blocking the event
            # loop. The scheduler functions used internally already have their
            # own file locks.
            remote_job_submitted_at = await self._strategy_executor.launch()

            launch_time = time.time() - launch_start
            logger.info(f'Cluster launch completed in {launch_time:.2f}s')
            assert remote_job_submitted_at is not None, remote_job_submitted_at
        elif self._pool is None and task_status in (
                managed_job_state.ManagedJobStatus.STARTING,
                managed_job_state.ManagedJobStatus.RECOVERING):
            # The previous controller (or attempt) stopped while the task was
            # launching. Its launch request may still be live on the API
            # server (running, or parked waiting to resume): re-attach to it
            # rather than let forced recovery tear the cluster down and launch
            # again (see StrategyExecutor.resume_launch).
            await self._count_in_full()
            resumed_at = await self._strategy_executor.resume_launch(recovery=(
                task_status == managed_job_state.ManagedJobStatus.RECOVERING))
            if resumed_at is not None:
                remote_job_submitted_at = resumed_at
                resumed_launch_from = task_status
        job_id_on_pool_cluster: Optional[int] = None
        if self._pool:
            # Update the cluster name when using pool.
            cluster_name, job_id_on_pool_cluster = (
                await
                managed_job_state.get_pool_submit_info_async(self._job_id))
            # A resumed task's executor is fresh and holds no submission;
            # keep its copy in step with the record, which cleanup falls
            # back to if the record goes away (pool_submission).
            if cluster_name is not None:
                self._strategy_executor.cluster_name = cluster_name
            if job_id_on_pool_cluster is not None:
                self._strategy_executor.job_id_on_pool_cluster = (
                    job_id_on_pool_cluster)
        if cluster_name is None:
            # Check if we have been cancelled here, in the case where a user
            # quickly cancels the job we want to gracefully handle it here,
            # otherwise we will end up in the FAILED_CONTROLLER state.
            logger.info(f'Cluster name is None for job {self._job_id}, '
                        f'task {task_id}. Checking if we have been '
                        'cancelled.')
            status = await (managed_job_state.get_job_status_with_task_id_async(
                job_id=self._job_id, task_id=task_id))
            logger.debug(f'Status for job {self._job_id}, task {task_id}:'
                         f'{status}')
            if status in (managed_job_state.ManagedJobStatus.CANCELLING,
                          managed_job_state.ManagedJobStatus.CANCELLED):
                logger.info(f'Job {self._job_id}, task {task_id} has '
                            'been quickly cancelled.')
                raise asyncio.CancelledError()
        assert cluster_name is not None, (cluster_name, job_id_on_pool_cluster)

        if not is_resume or resumed_launch_from is not None:
            # Launched, or its launch continued: record the job as running.
            if (resumed_launch_from ==
                    managed_job_state.ManagedJobStatus.RECOVERING):
                await managed_job_state.set_recovered_async(
                    self._job_id,
                    task_id,
                    recovered_time=remote_job_submitted_at,
                    callback_func=callback_func)
            else:
                await managed_job_state.set_started_async(
                    job_id=self._job_id,
                    task_id=task_id,
                    start_time=remote_job_submitted_at,
                    callback_func=callback_func)

        async with self.starting_lock:
            try:
                self.starting.remove(self._job_id)
                # its fine if we notify again, better to wake someone up
                # and have them go to sleep again, then have some stuck
                # sleeping.
                # ps. this shouldn't actually happen because if its been
                # removed from the set then we would get a key error.
                self.starting_signal.notify()
            except KeyError:
                pass

        await self._update_cost_units(cluster_name)

        # NOTE: if we are resuming from a controller failure, we only keep
        # monitoring if the job is in RUNNING state. For all other cases,
        # we will directly transit to recovering since we have no idea what
        # the cluster status is.
        # Handle resume logic before starting the monitoring loop.
        # If resuming from a controller failure, check the previous state
        # and determine if we need to force recovery. A task whose launch was
        # continued above has just been recorded as running, like a fresh one.
        force_transit_to_recovering = False
        emergency_reattach = False
        if is_resume and resumed_launch_from is None:
            prev_status = await (
                managed_job_state.get_job_status_with_task_id_async(
                    job_id=self._job_id, task_id=task_id))

            if prev_status is not None:
                if prev_status.is_terminal():
                    logger.info(f'Task {task_id} already in terminal state: '
                                f'{prev_status}')
                    return (prev_status ==
                            managed_job_state.ManagedJobStatus.SUCCEEDED)
                if prev_status == managed_job_state.ManagedJobStatus.CANCELLING:
                    # If the controller is down when cancelling the job,
                    # we re-raise the error to run the `_cleanup` function
                    # again to clean up any remaining resources.
                    logger.info(f'Task {task_id} was being cancelled, '
                                're-raising cancellation')
                    raise asyncio.CancelledError()
            if prev_status != managed_job_state.ManagedJobStatus.RUNNING:
                # Force recovery (cleanup + relaunch): the task was mid-launch
                # or mid-recovery when the previous attempt stopped (a
                # controller restart, or an emergency retry), and its launch
                # could not be continued above, so whatever is on the cluster
                # may be half-submitted and cannot be trusted.
                # A RUNNING task is not forced: the monitor loop re-attaches,
                # and its own job and cluster checks decide whether a
                # relaunch is needed, so neither a restart nor a
                # controller-side error restarts a healthy workload.
                force_transit_to_recovering = True
            else:
                # An emergency that kept this task's cluster recorded itself
                # as an EMERGENCY-sourced job event (status unchanged). The
                # monitor loop closes that episode with a re-attached event
                # once the job answers. Read from the events, not controller
                # memory, so a controller restart during the backoff closes
                # it too. One DB read on a path that already needs the DB
                # (the status read above): a failure here escapes like any
                # other and is retried by emergency recovery.
                emergency_reattach = await (
                    managed_job_state.has_open_emergency_episode_async(
                        self._job_id, task_id))
                if emergency_reattach:
                    logger.info(f'Task {task_id} kept its cluster through an '
                                'emergency; re-attaching to the job.')

        if is_resume:
            # Also after a continued launch: the executor is fresh, and
            # on_resume loads the task's persisted state for monitoring.
            await self._strategy_executor.on_resume(cluster_name)

        logger.info('Started monitoring.')
        # TODO(kevin): If StrategyExecutor grew pluggable detection methods
        # (check_status, get_recovery_targets), this two-path dispatch could
        # become a single generic monitor loop on the controller. See the
        # TODO on StrategyExecutor.monitor_task().
        result = await self._strategy_executor.monitor_task(
            task_id=task_id,
            task=task,
            cluster_name=cluster_name,
            job_id_on_pool_cluster=job_id_on_pool_cluster,
            callback_func=callback_func,
            cleanup_cluster_on_success=True,
            force_transit_to_recovering=force_transit_to_recovering,
            emergency_reattach=emergency_reattach,
        )
        if result is not None:
            return result
        return await self._monitor_one_task(
            task_id=task_id,
            task=task,
            cluster_name=cluster_name,
            executor=self._strategy_executor,
            job_id_on_pool_cluster=job_id_on_pool_cluster,
            callback_func=callback_func,
            cleanup_cluster_on_success=True,
            force_transit_to_recovering=force_transit_to_recovering,
            emergency_reattach=emergency_reattach,
        )

    async def _run_batch_coordinator_task(
        self,
        task_id: int,
        task: 'sky.Task',
        callback_func: typing.Callable,
        is_resume: bool = False,
    ) -> bool:
        """Run the BatchCoordinator inline on the controller.

        The coordinator is lightweight orchestration (count items, split
        batches, dispatch via ``sdk.exec()``).  Running it here avoids
        provisioning a separate CPU cluster.

        When ``is_resume=True``, the coordinator reloads persisted batch
        state from the DB and resumes dispatch from where it left off.
        """
        if is_resume:
            # Check if the previous run already reached a terminal status.
            # Look up this task's own status rather than the job's aggregate
            # "latest non-terminal task" status, so a batch task in a
            # pipeline is classified from its own state, not a sibling
            # task's.
            prev_status = await (
                managed_job_state.get_job_status_with_task_id_async(
                    job_id=self._job_id, task_id=task_id))
            if (prev_status is not None and prev_status.is_terminal()):
                logger.info(f'Batch task {task_id} already in terminal status '
                            f'{prev_status.value}, skipping.')
                return prev_status == (
                    managed_job_state.ManagedJobStatus.SUCCEEDED)
            if prev_status == managed_job_state.ManagedJobStatus.CANCELLING:
                raise asyncio.CancelledError(
                    'Batch coordinator resuming into CANCELLING state')
            if prev_status == managed_job_state.ManagedJobStatus.RECOVERING:
                # An emergency recovery (or a controller restart resuming an
                # interrupted emergency) marked the coordinator RECOVERING.
                # The coordinator runs inline and finishes via
                # set_succeeded_async, which only transitions from
                # RUNNING/WINDING_DOWN — so a RECOVERING row would make a
                # fully successful run end FAILED. Restore RUNNING first,
                # completing the episode. count_recovery=False: a controller
                # error is not a failure recovery (and an emergency episode
                # carries no failure credit anyway, so it would not count).
                logger.info(f'Batch task {task_id} resuming from RECOVERING; '
                            'restoring RUNNING before re-running the '
                            'coordinator.')
                await managed_job_state.set_recovered_async(
                    self._job_id,
                    task_id,
                    recovered_time=time.time(),
                    callback_func=callback_func,
                    count_recovery=False)
            elif prev_status in (
                    managed_job_state.ManagedJobStatus.RUNNING,
                    managed_job_state.ManagedJobStatus.WINDING_DOWN):
                # An emergency on a running coordinator keeps it as is and
                # records itself as an EMERGENCY-sourced event. The
                # coordinator runs inline, so re-running it is the
                # re-attach: close the episode now.
                if await managed_job_state.has_open_emergency_episode_async(
                        self._job_id, task_id):
                    await managed_job_state.record_emergency_reattached_async(
                        self._job_id, task_id)

        metadata = task.metadata

        coordinator = batch_coordinator.BatchCoordinator(
            dataset_path=metadata['batch_dataset_path'],
            output_path=metadata['batch_output_path'],
            batch_size=metadata['batch_size'],
            pool_name=metadata['batch_pool_name'],
            serialized_fn=metadata['batch_serialized_fn'],
            activate_env=metadata.get('batch_activate_env', ''),
            job_id=self._job_id,
            is_resume=is_resume,
            input_format_dict=metadata['batch_input_format'],
            output_formats_dict=metadata['batch_output_formats'],
        )

        if not is_resume:
            submitted_at = backend_utils.get_timestamp_from_run_timestamp(
                self._backend.run_timestamp) if task_id == 0 else time.time()

            await managed_job_state.set_starting_async(
                self._job_id,
                task_id,
                self._backend.run_timestamp,
                submitted_at,
                resources_str='-',
                specs={
                    'max_restarts_on_errors': 0,
                    'recover_on_exit_codes': []
                },
                callback_func=callback_func)
            await managed_job_state.set_started_async(
                job_id=self._job_id,
                task_id=task_id,
                start_time=time.time(),
                callback_func=callback_func)

        try:
            await asyncio.to_thread(coordinator.run)
            await managed_job_state.set_succeeded_async(
                job_id=self._job_id,
                task_id=task_id,
                end_time=time.time(),
                callback_func=callback_func)
            return True
        except asyncio.CancelledError:
            coordinator.cancel()
            raise
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Batch coordinator failed: {e}', exc_info=True)
            await managed_job_state.set_failed_async(
                job_id=self._job_id,
                task_id=task_id,
                failure_type=managed_job_state.ManagedJobStatus.FAILED,
                failure_reason=str(e),
                callback_func=callback_func)
            return False

    async def _monitor_one_task(
        self,
        task_id: int,
        task: 'sky.Task',
        cluster_name: str,
        executor: 'recovery_strategy.StrategyExecutor',
        job_id_on_pool_cluster: Optional[int] = None,
        callback_func: Optional[typing.Callable] = None,
        cleanup_cluster_on_success: bool = True,
        force_transit_to_recovering: bool = False,
        on_recovery: Optional[typing.Callable[[], typing.Coroutine]] = None,
        emergency_reattach: bool = False,
        is_job_group_member: bool = False,
    ) -> bool:
        """Monitor a single task until completion with recovery support.

        This is the core monitoring loop shared by both single-task execution
        and JobGroup parallel execution. It handles:
        - Periodic job status checks with transient error handling
        - Success/failure detection with exit code-based restart logic
        - External failure detection
        - Preemption detection and recovery

        Args:
            task_id: Task ID.
            task: The task to monitor.
            cluster_name: Name of the cluster running the task.
            executor: Recovery strategy executor for handling preemptions.
            job_id_on_pool_cluster: Job ID on the cluster (for pools).
            callback_func: Callback function for state updates.
            cleanup_cluster_on_success: Whether to clean up cluster on success.
            force_transit_to_recovering: If True, force recovery on first
                iteration (used when resuming from controller failure).
            on_recovery: Optional async callback called after recovery.
                Used by JobGroups to re-setup networking.
            emergency_reattach: The task kept its cluster through an
                emergency (its latest job event is EMERGENCY-sourced); the
                loop records the re-attach once the job answers.
            is_job_group_member: Whether the task is a job-group member.
                Its cluster is cleaned up by the group, so a
                job.keep_minutes_after_error window is scheduled as an
                independent teardown instead of slept through here.

        Returns:
            True if the task succeeded, False otherwise.
        """
        # Collapses the periodic job-status poll results in the controller log,
        # so that they do not bury the loglines that are useful for debugging
        # this task. Owned here, outside the loop, so that the last status the
        # controller observed is logged even when the loop exits by raising
        # (e.g. the job is cancelled, or the controller is torn down) rather
        # than by observing a terminal status.
        status_logger = managed_job_utils.JobStatusLogger()
        try:
            return await self._monitor_one_task_impl(
                task_id=task_id,
                task=task,
                cluster_name=cluster_name,
                executor=executor,
                job_id_on_pool_cluster=job_id_on_pool_cluster,
                callback_func=callback_func,
                cleanup_cluster_on_success=cleanup_cluster_on_success,
                force_transit_to_recovering=force_transit_to_recovering,
                on_recovery=on_recovery,
                emergency_reattach=emergency_reattach,
                is_job_group_member=is_job_group_member,
                status_logger=status_logger,
            )
        finally:
            status_logger.flush()

    async def _monitor_one_task_impl(
        self,
        task_id: int,
        task: 'sky.Task',
        cluster_name: str,
        executor: 'recovery_strategy.StrategyExecutor',
        status_logger: managed_job_utils.JobStatusLogger,
        job_id_on_pool_cluster: Optional[int] = None,
        callback_func: Optional[typing.Callable] = None,
        cleanup_cluster_on_success: bool = True,
        force_transit_to_recovering: bool = False,
        on_recovery: Optional[typing.Callable[[], typing.Coroutine]] = None,
        emergency_reattach: bool = False,
        is_job_group_member: bool = False,
    ) -> bool:
        """Body of the monitoring loop; see _monitor_one_task for the contract.

        Args:
            status_logger: Collapses the periodic job-status poll results.
                Flushed by _monitor_one_task once the loop exits.
        """
        if callback_func is None:
            callback_func = managed_job_utils.event_callback_func(
                job_id=self._job_id, task_id=task_id, task=task)

        status_check_window = managed_job_utils.TransientStatusCheckWindow()
        # External-link labels already surfaced for this task, so we stop
        # polling the worker's metadata once every pattern has matched.
        live_link_labels: Set[str] = set()
        live_link_done = False
        live_link_attempts = 0
        live_link_poll_counter = 0
        first_status_check = True
        # The last runtime observation persisted for this task, which the
        # runtime receives as `previous`. It is read from the database before
        # the first dispatch and again after each recovery, whose relaunch
        # may persist observations of its own (see
        # provisioning_observation_target). Between those points this loop is
        # the only writer, and observe_runtime_async returns the cursor as
        # persisted after each observation.
        runtime_cursor: Optional[managed_job_runtime.RuntimeCursor] = None
        runtime_cursor_stale = True

        async def _record_reattach_if_pending() -> None:
            """Close the kept-cluster emergency episode, once.

            Called wherever the loop decides the job is alive and keeps
            polling, so the decision is the loop's own; a job that finishes
            or needs recovery instead is closed by the terminal or
            RECOVERING event the loop writes for it.
            """
            nonlocal emergency_reattach
            if not emergency_reattach:
                return
            await managed_job_state.record_emergency_reattached_async(
                self._job_id, task_id)
            emergency_reattach = False

        while True:
            # Get job status (skip on first iteration if forcing recovery)
            job_status = None
            transient_job_check_error_reason = None
            # Per-node exit codes of the failed run, populated only when
            # recovery is triggered by a job failure (not an infra-level
            # failure like preemption). Reset each iteration so a stale
            # value never leaks into the on_before_recovery hook.
            exit_codes: Optional[List[int]] = None

            if not force_transit_to_recovering:
                await asyncio.sleep(
                    _status_check_gap_seconds(first_check=first_status_check))
                first_status_check = False

                # Check the network connection to avoid false alarm for job
                # failure. Network glitch was observed even in the VM.
                try:
                    await check_network_connection()
                except exceptions.NetworkError:
                    logger.info(
                        'Network is not available. Retrying again in about '
                        f'{managed_job_utils.JOB_STATUS_CHECK_GAP_SECONDS} '
                        'seconds. If this network blocks outbound HTTPS to '
                        'the public addresses the check uses, set '
                        'jobs.status_check.network_check: false in the API '
                        'server config (applies to jobs submitted after it is '
                        'set).')
                    continue

            # A runtime observation can preserve a viable allocation even when
            # recovery is forced. Without one, forced recovery skips the job
            # status check and leaves job_status=None for recovery below.
            runtime_recovery = None
            runtime_handle = None
            runtime_error = None
            if managed_job_runtime.is_registered():
                runtime_handle = await asyncio.to_thread(
                    global_user_state.get_handle_from_cluster_name,
                    cluster_name)
                if managed_job_runtime.observes_recovery():
                    try:
                        if runtime_cursor_stale:
                            runtime_cursor = await (
                                managed_job_state.get_runtime_cursor_async(
                                    self._job_id, task_id))
                            runtime_cursor_stale = False
                        runtime_recovery = await asyncio.to_thread(
                            managed_job_runtime.get_recovery_status,
                            runtime_handle,
                            cluster_name,
                            job_id=self._job_id,
                            task_id=task_id,
                            task=task,
                            previous=runtime_cursor)
                    except Exception as exc:  # pylint: disable=broad-except
                        runtime_error = common_utils.format_exception(exc)
                        transient_job_check_error_reason = runtime_error
            if runtime_recovery is not None:
                job_status = runtime_recovery.job_status
                status_logger.log('No job found.' if job_status is None else
                                  f'Job status: {job_status}')
                transient_job_check_error_reason = (
                    runtime_recovery.reason or 'Runtime job status unavailable'
                    if job_status is None and
                    not runtime_recovery.should_relaunch else None)
            elif not force_transit_to_recovering and runtime_error is None:
                # NOTE: we do not check cluster status first because race
                # condition can occur, i.e. cluster can be down during the job
                # status check.
                # A failed status fetch leaves job_status=None; the checks
                # below distinguish transient errors from recovery conditions.
                try:
                    job_status, transient_job_check_error_reason = (
                        await managed_job_utils.get_job_status(
                            self._backend,
                            cluster_name,
                            job_id=job_id_on_pool_cluster,
                            status_logger=status_logger,
                            handle=runtime_handle,
                        ))
                except exceptions.FetchClusterInfoError as fetch_e:
                    status_logger.reset()
                    logger.info(
                        'Failed to fetch the job status. Start recovery.\n'
                        f'Exception: {common_utils.format_exception(fetch_e)}\n'
                        f'Traceback: {traceback.format_exc()}')
                    # Fall through to recovery logic below

            if not force_transit_to_recovering:
                # While the job is running, surface external links harvested
                # from its logs (best-effort; the terminal-state scan is the
                # guarantee). Throttled and capped so a job that never prints a
                # matching URL does not trigger a job-queue read on every poll
                # (which is an SSH round-trip on non-gRPC clusters).
                if (job_status is not None and not job_status.is_terminal() and
                        not live_link_done and
                        live_link_attempts < _LIVE_LINK_MAX_ATTEMPTS):
                    live_link_poll_counter += 1
                    if live_link_poll_counter % _LIVE_LINK_POLL_EVERY == 1:
                        live_link_attempts += 1
                        live_link_done = await self._update_live_log_links(
                            task_id, cluster_name, job_id_on_pool_cluster,
                            live_link_labels)

            # When job status check fails, we need to retry to avoid false alarm
            # for job failure, as it could be a transient error for
            # communication issue.
            if transient_job_check_error_reason is not None:
                # Pin the last status the controller did observe before the
                # errors start, and log the status in full once the fetches
                # recover, instead of collapsing it into the pre-error run.
                status_logger.reset()
                logger.info(
                    'Potential transient error when fetching the job '
                    f'status. Reason: {transient_job_check_error_reason}.\n'
                    'Check cluster status to determine if the job is '
                    'preempted or failed.')
                status_check_window.record_failure()
            elif job_status is not None and not job_status.is_terminal():
                # Only a live job resets the window. "No transient error" also
                # covers a skipped probe and a terminal status, and resetting
                # on those re-opens it every round, so no budget ever expires.
                status_check_window.reset()

            if runtime_error is not None:
                if status_check_window.exhausted:
                    raise RuntimeError(
                        'Failed to observe runtime after '
                        f'{status_check_window.summary()}: {runtime_error}')
                await asyncio.sleep(status_check_window.next_backoff())
                continue

            if runtime_recovery is not None:
                job_status = runtime_recovery.job_status
                phase = runtime_recovery.phase
                runtime_cursor = await managed_job_state.observe_runtime_async(
                    self._job_id,
                    task_id,
                    runtime_recovery,
                    callback_func=callback_func,
                    infra=_runtime_infra(runtime_handle))
                # No cursor came back (for example from a wrapper that drops
                # the return value): read it from the database before the
                # next dispatch rather than pass a stale one.
                runtime_cursor_stale = runtime_cursor is None
                if phase == managed_job_runtime.RuntimePhase.NEEDS_REPLACEMENT:
                    job_status = None
                elif job_status == job_lib.JobStatus.CANCELLED:
                    logger.info(f'Task {task_id} was cancelled by its runtime. '
                                'Cleaning up the managed job.')
                    self._cancel_run_task()
                    raise asyncio.CancelledError()
                elif phase != managed_job_runtime.RuntimePhase.TERMINATED:
                    if phase == managed_job_runtime.RuntimePhase.UNAVAILABLE:
                        if status_check_window.exhausted:
                            raise RuntimeError(
                                'Failed to fetch runtime job status after '
                                f'{status_check_window.summary()}: '
                                f'{transient_job_check_error_reason}')
                        backoff_time = status_check_window.next_backoff()
                        logger.info(
                            'Runtime job status unavailable. Retrying in '
                            f'{backoff_time:.1f} seconds...')
                        await asyncio.sleep(backoff_time)
                    else:
                        # The runtime answered with a live job.
                        await _record_reattach_if_pending()
                    force_transit_to_recovering = False
                    continue

            # Handle success
            if job_status == job_lib.JobStatus.SUCCEEDED:
                logger.info(f'Task {task_id} succeeded! '
                            'Getting end time and cleaning up')
                success_end_time = await asyncio.to_thread(
                    managed_job_utils.try_to_get_job_end_time, self._backend,
                    cluster_name, job_id_on_pool_cluster)

                # The job is done. Set the job to SUCCEEDED first before start
                # downloading and streaming the logs to make it more responsive.
                await managed_job_state.set_succeeded_async(
                    self._job_id,
                    task_id,
                    end_time=success_end_time,
                    callback_func=callback_func)
                logger.info(
                    f'Managed job {self._job_id} (task: {task_id}) SUCCEEDED. '
                    f'Cleaning up the cluster {cluster_name}.')

                try:
                    logger.info(f'Downloading logs on cluster {cluster_name} '
                                f'and job id {job_id_on_pool_cluster}.')
                    # Best effort to download and stream the logs.
                    found = await asyncio.to_thread(
                        _download_logs_from_named_cluster, self, task_id,
                        cluster_name, job_id_on_pool_cluster)
                    if not found:
                        logger.warning(
                            f'Cluster {cluster_name} not found for job '
                            f'{self._job_id}, task {task_id}. Skipping log '
                            'download.')
                except Exception as e:  # pylint: disable=broad-except
                    # We don't want to crash here, so just log and continue.
                    logger.warning(
                        f'Failed to download and stream logs: '
                        f'{common_utils.format_exception(e)}',
                        exc_info=True)

                if cleanup_cluster_on_success:
                    # Only clean up the cluster, not the storages, because tasks
                    # may share storages.
                    await self._cleanup_cluster(cluster_name)
                return True

            # For single-node jobs, non-terminated job_status indicates a
            # healthy cluster. We can safely continue monitoring.
            # For multi-node jobs, since the job may not be set to FAILED
            # immediately (depending on user program) when only some of the
            # nodes are preempted or failed, need to check the actual cluster
            # status. This counts cluster nodes, not task nodes: one task
            # node of a multi-host TPU slice spans several cluster nodes.
            if (job_status is not None and not job_status.is_terminal() and
                    _task_cluster_num_nodes(task, runtime_handle) == 1):
                await _record_reattach_if_pending()
                continue

            if job_status in job_lib.JobStatus.user_code_failure_states():
                # Add a grace period before the check of preemption to avoid
                # false alarm for job failure.
                await asyncio.sleep(5)

            # Pull the actual cluster status from the cloud provider to
            # determine whether the cluster is preempted or failed.
            # NOTE: Some failures may not be reflected in the cluster status
            # depending on the cloud, which can also cause failure of the job.
            # Plugins can report such failures via ExternalFailureSource.
            # TODO(cooperc): do we need to add this to asyncio thread?
            # A transient provider-API error (e.g. an HTTP 503 from the
            # Kubernetes API server) during this refresh raises
            # ClusterStatusFetchingError. Retry it a few times so a momentary
            # blip is absorbed transparently; if it still fails, fall through
            # to the transient-error handling below and retry on the next
            # iteration rather than escalating to run()'s unexpected-error
            # handling (emergency recovery), which would tear down and
            # relaunch a healthy cluster.
            # Refresh may remove a terminated cluster from local state. Keep
            # its identity available to the recovery log-capture hook.
            recovery_handle = runtime_handle
            try:
                if runtime_recovery is not None:
                    handle = runtime_handle
                    cluster_status = (None if runtime_recovery.should_relaunch
                                      else status_lib.ClusterStatus.UP)
                else:
                    (cluster_status, handle) = await asyncio.to_thread(
                        cloud_api_retries.with_cloud_api_retries,
                        lambda: backend_utils.refresh_cluster_status_handle(
                            cluster_name,
                            force_refresh_statuses=set(status_lib.ClusterStatus
                                                      )))
            except exceptions.ClusterStatusFetchingError as e:
                # The refresh kept failing after retries. Treat it as a
                # transient condition and back off, reusing the transient
                # job-status-check window. Sharing the window (rather than
                # keeping a separate one for this handler) is deliberate: a
                # non-terminal job status resets it, so while the probe keeps
                # observing a live job -- a direct positive liveness signal --
                # the loop keeps retrying instead of escalating. Restarting a
                # demonstrably running job is exactly the false alarm this
                # handler exists to prevent, and recovery could not relaunch
                # anyway while the provider API is unreachable. Only while the
                # probe keeps saying the job is alive, though: anything else,
                # including a skipped probe, lets this handler's failures
                # accumulate until the budgets are exhausted and the error is
                # re-raised, escalating to emergency recovery.
                status_logger.reset()
                status_check_window.record_failure()
                if status_check_window.exhausted:
                    logger.error('Failed to refresh cluster status after '
                                 f'{status_check_window.summary()}: '
                                 f'{common_utils.format_exception(e)}')
                    raise
                backoff_time = status_check_window.next_backoff()
                logger.info(
                    'Failed to refresh cluster status, likely due to a '
                    'transient provider API error. Retrying to avoid a false '
                    f'alarm for job failure. Retrying in {backoff_time:.1f} '
                    f'seconds: {common_utils.format_exception(e)}')
                await asyncio.sleep(backoff_time)
                continue

            external_failures: Optional[List[ExternalClusterFailure]] = None
            cluster_event_reason = (runtime_recovery.reason
                                    if runtime_recovery is not None else None)
            # Set when recovery is triggered by the user job exiting non-zero
            # (cluster still UP), so the RECOVERING job event can say what
            # actually happened instead of the generic preemption copy.
            user_job_failure_reason: Optional[str] = None
            if cluster_status != status_lib.ClusterStatus.UP:
                # The cluster is (partially) preempted or failed. It can be
                # down, INIT or STOPPED, based on the interruption behavior of
                # the cloud. Spot recovery is needed (will be done later in the
                # code).
                cluster_status_str = ('' if cluster_status is None else
                                      f' (status: {cluster_status.value})')
                # Pin the last job status observed before the preemption, and
                # log the post-recovery status in full even if it matches.
                status_logger.reset()
                logger.info(
                    f'Cluster is preempted or failed{cluster_status_str}. '
                    'Recovering...')

                # Fetch and log cluster events to provide context on why the
                # cluster entered INIT/non-UP state.
                try:
                    try:
                        events = await asyncio.to_thread(
                            global_user_state.get_cluster_events,
                            cluster_name=cluster_name,
                            cluster_hash=None,
                            event_type=global_user_state.ClusterEventType.
                            STATUS_CHANGE,
                            include_timestamps=True,
                            limit=5)
                    except ValueError:
                        # The cluster record is gone (torn down, autodowned
                        # or removed by a status refresh), so the name no
                        # longer resolves to a cluster hash. The events
                        # outlive the record; read them by name, newest
                        # first, and keep the oldest-first order the log
                        # and the reason below expect.
                        events = list(
                            reversed(await asyncio.to_thread(
                                global_user_state.get_cluster_events_by_name,
                                cluster_name, [
                                    global_user_state.ClusterEventType.
                                    STATUS_CHANGE
                                ],
                                limit=5)))
                    if events:
                        event_strs = []
                        for event in events:
                            # Need cast due to dictionary semantics
                            transitioned_at = int(event['transitioned_at'])
                            timestamp = time.strftime(
                                '%Y-%m-%d %H:%M:%S',
                                time.localtime(transitioned_at))
                            event_strs.append(
                                f'  {timestamp}: {event["reason"]}')
                        events_str = '\n'.join(event_strs)
                        logger.info(f'Recent cluster events:\n{events_str}')
                        if cluster_event_reason is None:
                            cluster_event_reason = str(events[-1]['reason'])
                except Exception as e:  # pylint: disable=broad-except
                    logger.debug('Failed to fetch cluster events: '
                                 f'{common_utils.format_exception(e)}')

                if ExternalFailureSource.is_registered():
                    cluster_failures = await asyncio.to_thread(
                        ExternalFailureSource.get, cluster_name=cluster_name)
                    if cluster_failures:
                        logger.info(
                            f'Detected cluster failures: {cluster_failures}')
                        external_failures = (
                            ExternalClusterFailure.from_failure_list(
                                cluster_failures))
            else:
                # Cluster is UP
                if job_status is not None and not job_status.is_terminal():
                    # The multi-node job is still running, continue monitoring.
                    await _record_reattach_if_pending()
                    continue
                elif (job_status
                      in job_lib.JobStatus.user_code_failure_states() or
                      job_status == job_lib.JobStatus.FAILED_DRIVER):
                    # The user code has probably crashed, fail immediately.
                    logger.info(
                        f'Task {task_id} failed with status: {job_status}')
                    end_time = await asyncio.to_thread(
                        managed_job_utils.try_to_get_job_end_time,
                        self._backend, cluster_name, job_id_on_pool_cluster)
                    logger.info(
                        f'The user job failed ({job_status}). Please check the '
                        'logs below.\n'
                        f'== Logs of the user job (ID: {self._job_id}) ==\n')

                    try:
                        await asyncio.to_thread(self.download_log_and_stream,
                                                task_id, handle,
                                                job_id_on_pool_cluster)
                    except Exception as e:  # pylint: disable=broad-except
                        # We don't want to crash here, so just log and continue.
                        logger.warning(
                            f'Failed to download and stream logs: '
                            f'{common_utils.format_exception(e)}',
                            exc_info=True)

                    failure_reason = _user_job_failure_reason(self._job_id)

                    managed_job_status = (
                        managed_job_state.ManagedJobStatus.FAILED)
                    if job_status == job_lib.JobStatus.FAILED_SETUP:
                        managed_job_status = (
                            managed_job_state.ManagedJobStatus.FAILED_SETUP)
                    elif job_status == job_lib.JobStatus.FAILED_DRIVER:
                        # FAILED_DRIVER means the user job's driver process on
                        # the remote cluster died, most commonly because the
                        # user workload ran the node out of memory (e.g. a Ray
                        # OutOfMemoryError). This is a failure of the user
                        # workload, not of the jobs controller, so we classify
                        # it as FAILED (not FAILED_CONTROLLER) to avoid firing
                        # spurious controller-failure alerts. Like any other
                        # user-job failure, whether it is retried is decided by
                        # should_restart_on_failure() below (i.e. by
                        # max_restarts_on_errors / recover_on_exit_codes), which
                        # defaults to no retry -- appropriate here since an OOM
                        # is deterministic and would likely recur on recovery.
                        managed_job_status = (
                            managed_job_state.ManagedJobStatus.FAILED)
                        failure_reason = (
                            'The job driver on the remote cluster failed. This '
                            'can be caused by the job taking too much memory '
                            'or other resources. Try adding more memory, CPU, '
                            f'or disk in your job definition. {failure_reason}')

                    # Retrieve exit codes from the failed job
                    assert handle is not None, (
                        'Handle should not be None when cluster is UP', handle)
                    exit_codes = await self._get_cluster_job_exit_codes(
                        job_id_on_pool_cluster, handle)

                    # Human-readable description of the non-zero exit, used
                    # in the RECOVERING event when the job is restarted and
                    # in failure_reason when it is not.
                    exit_code_desc: Optional[str] = None
                    if exit_codes:
                        if len(exit_codes) == 1:
                            exit_code_desc = ('Job exited with exit code '
                                              f'{exit_codes[0]}')
                        else:
                            exit_code_desc = ('Job exited with exit codes '
                                              f'{exit_codes}')

                    if managed_job_runtime.is_registered():
                        # Runtime retries since launch count toward the
                        # max_restarts_on_errors budget.
                        executor.runtime_restart_cnt_on_failure = await (
                            managed_job_state.get_runtime_user_restarts_async(
                                self._job_id, task_id))
                    should_restart_on_failure = (
                        not (runtime_recovery is not None and
                             runtime_recovery.handles_user_retries) and
                        executor.should_restart_on_failure(
                            exit_codes=exit_codes))
                    if should_restart_on_failure:
                        max_restarts = executor.max_restarts_on_errors
                        exit_code_msg = (
                            '(Retry the job as '
                            f'max_restarts_on_errors is set to {max_restarts}. '
                            f'[{executor.restart_cnt_on_failure}'
                            f'/{max_restarts}])')
                        restart_detail = (
                            f'restart {executor.restart_cnt_on_failure} of '
                            f'{max_restarts} on errors')
                        if exit_codes and executor.recover_on_exit_codes:
                            recover_codes = executor.recover_on_exit_codes
                            matching_codes = [
                                c for c in exit_codes if c in recover_codes
                            ]
                            if matching_codes:
                                exit_code_msg = (
                                    f'(Exit code(s) {matching_codes} matched '
                                    'recover_on_exit_codes '
                                    f'[{recover_codes}])')
                                restart_detail = (
                                    f'exit code(s) {matching_codes} matched '
                                    f'recover_on_exit_codes {recover_codes}')
                        logger.info(
                            'User program crashed '
                            f'({managed_job_status.value}). {exit_code_msg}')
                        # The cluster is UP; recovery is happening because
                        # the user job exited non-zero. Record that on the
                        # RECOVERING event (with the exit code and a log
                        # pointer) instead of the generic "Cluster preempted
                        # or failed" copy, which would be misleading here.
                        if exit_code_desc is not None:
                            failure_desc = exit_code_desc
                        else:
                            # job_status is non-None here: this branch is
                            # only entered for user-code-failure statuses.
                            assert job_status is not None
                            failure_desc = f'Job failed ({job_status.value})'
                        user_job_failure_reason = (
                            f'{failure_desc}. Restarting the job '
                            f'({restart_detail}). To see the job error '
                            'output, run: sky jobs logs '
                            f'--controller {self._job_id}')
                        # Fall through to recovery
                    else:
                        # failure_reason feeds the dashboard details column,
                        # the CLI queue, and the FAILED job event; state that
                        # the user program failed (with the exit code when
                        # the fetch above succeeded), not just where the
                        # logs are.
                        terminal_desc = exit_code_desc
                        if terminal_desc is None:
                            # job_status is non-None here: this branch is
                            # only entered for user-code-failure statuses.
                            assert job_status is not None
                            terminal_desc = f'Job failed ({job_status.value})'
                        failure_reason = (
                            f'{terminal_desc} (user program failure). '
                            f'{failure_reason}')
                        logger.info(
                            f'Task {task_id} failed and will not be retried')
                        await managed_job_state.set_failed_async(
                            self._job_id,
                            task_id,
                            failure_type=managed_job_status,
                            failure_reason=failure_reason,
                            end_time=end_time,
                            callback_func=callback_func)
                        # The cluster is still UP here; keep it for the
                        # configured debugging window before the caller's
                        # cleanup terminates it.
                        await self._keep_cluster_after_error(
                            task_id,
                            task,
                            cluster_name,
                            defer_teardown=is_job_group_member)
                        return False

                elif (job_status == job_lib.JobStatus.CANCELLED and
                      await asyncio.to_thread(_user_teardown_in_progress,
                                              cluster_name)):
                    # `sky down/stop --graceful` is flushing uploads: keep
                    # watching; the cluster then goes away and is recovered.
                    logger.info(f'Task {task_id}: the user is stopping or '
                                f'tearing down {cluster_name}. Waiting.')
                    continue
                elif job_status == job_lib.JobStatus.CANCELLED:
                    # CANCELLED comes from a cancel request on the cluster;
                    # this controller's own cancels never target this job.
                    reason = ('The job was cancelled on its cluster, outside '
                              'the managed jobs controller.')
                    logger.info(f'Task {task_id}: {reason} Cancelling the '
                                'managed job.')
                    try:
                        await managed_job_state.add_job_event_async(
                            self._job_id, task_id,
                            managed_job_state.ManagedJobStatus.CANCELLING,
                            reason)
                    except Exception as e:  # pylint: disable=broad-except
                        # The cancel must not depend on the audit row.
                        logger.warning(f'Task {task_id}: failed to record the '
                                       f'cancel event: {e}')
                    self._cancel_run_task()
                    raise asyncio.CancelledError()
                elif job_status is not None:
                    # Some unknown new state that we do not handle.
                    logger.error(f'Unknown job status: {job_status}')
                    failure_reason = (
                        f'Unknown job status {job_status}. To see the details, '
                        f'run: sky jobs logs --controller {self._job_id}')
                    await managed_job_state.set_failed_async(
                        self._job_id,
                        task_id,
                        failure_type=managed_job_state.ManagedJobStatus.
                        FAILED_CONTROLLER,
                        failure_reason=failure_reason,
                        callback_func=callback_func)
                    return False
                else:
                    # job_status is None but cluster is UP - transient error
                    # Although the cluster is healthy, we fail to access the
                    # job status. Try to recover the job (will not restart the
                    # cluster, if the cluster is healthy).
                    if transient_job_check_error_reason is not None:
                        assert status_check_window.active, (
                            transient_job_check_error_reason)
                        if not status_check_window.exhausted:
                            backoff_time = status_check_window.next_backoff()
                            logger.info(
                                'Failed to fetch the job status while the '
                                'cluster is healthy. Retrying to avoid a '
                                'false alarm for job failure. Retrying in '
                                f'{backoff_time:.1f} seconds...')
                            await asyncio.sleep(backoff_time)
                            continue
                        else:
                            logger.info(
                                'Failed to fetch the job status after '
                                f'{status_check_window.summary()}. Try to '
                                'recover the job by restarting the '
                                'job/cluster.')
                    else:
                        logger.info(
                            'Failed to fetch the job status due to '
                            'unrecoverable error. Try to recover the job by'
                            ' restarting the job/cluster.')

            # Before tearing down or relaunching, give the runtime a chance
            # to capture the about-to-be-lost run's logs. Side-effecting
            # and best-effort: a failure here must never block recovery.
            if managed_job_runtime.is_registered():
                try:
                    await asyncio.to_thread(
                        managed_job_runtime.on_before_recovery,
                        handle if handle is not None else recovery_handle,
                        self._backend, self._job_id, task_id, exit_codes,
                        job_id_on_pool_cluster)
                except Exception as e:  # pylint: disable=broad-except
                    logger.warning('on_before_recovery hook failed (continuing '
                                   f'recovery): {e}')

            # When the handle is None, the cluster should be cleaned up already.
            if handle is not None:
                resources = handle.launched_resources
                assert resources is not None, handle
                # If we are forcing to transit to recovering, we need to clean
                # up the cluster as it is possible that we already submitted the
                # job to the worker cluster, but state is not updated yet. In
                # this case, it is possible that we will double-submit the job
                # to the worker cluster. So we always clean up the cluster here.
                # TODO(tian,cooperc): We can check if there is a running job on
                # the worker cluster, and if so, we can skip the cleanup.
                # Challenge: race condition when the worker cluster thought it
                # does not have a running job yet but later the job is launched.
                if (resources.need_cleanup_after_preemption_or_failure() or
                        force_transit_to_recovering or
                    (runtime_recovery is not None and
                     runtime_recovery.should_relaunch)):
                    # Some spot resource (e.g., Spot TPU VM) may need to be
                    # cleaned up after preemption, as running launch again on
                    # those clusters again may fail.
                    logger.info('Cleaning up the preempted or failed cluster'
                                '...')
                    await self._cleanup_cluster(cluster_name)

            # Try to recover the managed jobs, when the cluster is preempted or
            # failed or the job status is failed to be fetched.
            logger.info(f'Starting recovery for task {task_id}, '
                        f'it is currently {job_status}')
            # A re-attach that never saw the job answer ends here: the
            # recovery below records its own events.
            emergency_reattach = False
            # How to announce this recovery. The forced first post-resume
            # iteration derives it from the task's current status:
            # - RECOVERING: a recovery episode is already open (an
            #   interrupted preemption recovery, or an emergency retry whose
            #   exception handler already announced it with the specific
            #   reason) — re-announcing would only emit a duplicate, less
            #   informative event, and would overwrite the episode's
            #   failure credit (spot.recovering_from_failure).
            # - STARTING: the task never reached RUNNING; keep it STARTING
            #   through the relaunch (it is starting, not recovering) — no
            #   RECOVERING event at all.
            # - anything else: this recovery exists only because the
            #   controller restarted — open a RESTART-sourced episode.
            # Any later (non-forced) recovery in this loop is a real
            # preemption/failure. In all cases the cleanup + recover() run.
            keep_starting = False
            if force_transit_to_recovering:
                cur_status = await (
                    managed_job_state.get_job_status_with_task_id_async(
                        job_id=self._job_id, task_id=task_id))
                keep_starting = (
                    cur_status == managed_job_state.ManagedJobStatus.STARTING)
                already_recovering = (
                    cur_status == managed_job_state.ManagedJobStatus.RECOVERING)
                if not (keep_starting or already_recovering):
                    await managed_job_state.set_recovering_async(
                        job_id=self._job_id,
                        task_id=task_id,
                        force_transit_to_recovering=True,
                        callback_func=callback_func,
                        external_failures=external_failures,
                        cluster_event_reason=cluster_event_reason,
                        user_job_failure_reason=user_job_failure_reason,
                        recovery_source=managed_job_state.RecoverySource.
                        RESTART,
                    )
            else:
                await managed_job_state.set_recovering_async(
                    job_id=self._job_id,
                    task_id=task_id,
                    force_transit_to_recovering=(runtime_recovery is not None),
                    callback_func=callback_func,
                    external_failures=external_failures,
                    cluster_event_reason=cluster_event_reason,
                    user_job_failure_reason=user_job_failure_reason,
                    recovery_source=managed_job_state.RecoverySource.FAILURE,
                )

            # On a forced (emergency / controller-restart) recovery of a pool
            # job, the previous submission may still be running on the shared
            # pool cluster: recover() resubmits via sdk.exec and overwrites
            # job_id_on_pool_cluster without cancelling the old one, which
            # would run two copies of the user code concurrently against the
            # same outputs. Cancel the stale submission first (best-effort,
            # mirrors task_cleanup). Only on the forced path — a normal
            # preemption recovery's old submission is gone with its cluster,
            # and _try_cancel_jobs already no-ops for pools.
            if (force_transit_to_recovering and self._pool is not None and
                    job_id_on_pool_cluster is not None):
                logger.info('Cancelling stale pool submission '
                            f'{job_id_on_pool_cluster} on {cluster_name} '
                            'before the forced relaunch.')
                try:
                    await asyncio.to_thread(core.cancel,
                                            cluster_name=cluster_name,
                                            job_ids=[job_id_on_pool_cluster],
                                            _try_cancel_if_cluster_is_init=True)
                except Exception as e:  # pylint: disable=broad-except
                    logger.warning(
                        'Failed to cancel the stale pool submission before '
                        'the forced relaunch (continuing; the duplicate may '
                        'run to completion): '
                        f'{common_utils.format_exception(e)}')

            # A relaunch launches, or waits for resources, like any launching
            # job: count the job in full until the new cluster reports its cost.
            await self._count_in_full()
            recovered_time = await executor.recover()
            # The relaunch may have persisted runtime observations of its own.
            runtime_cursor_stale = True

            # Update cluster_name for pools after recovery
            if self._pool is not None:
                pool_cluster_name, job_id_on_pool_cluster = (
                    await
                    managed_job_state.get_pool_submit_info_async(self._job_id))
                assert pool_cluster_name is not None
                cluster_name = pool_cluster_name
            # The relaunch may have landed on a different kind of cluster.
            await self._update_cost_units(cluster_name)

            if keep_starting:
                # The task stayed STARTING (kept-starting resume). Reaching
                # RUNNING is its first start -> set_started. If the relaunch
                # itself had to retry, set_restarting_async will have moved it
                # to RECOVERING; complete via set_recovered but don't count it
                # toward recovery_count — a launch retry is not a recovery
                # (fresh launches that retry don't count either).
                cur_status = await (
                    managed_job_state.get_job_status_with_task_id_async(
                        job_id=self._job_id, task_id=task_id))
                if (cur_status == managed_job_state.ManagedJobStatus.RECOVERING
                   ):
                    await managed_job_state.set_recovered_async(
                        self._job_id,
                        task_id,
                        recovered_time=recovered_time,
                        callback_func=callback_func,
                        count_recovery=False)
                else:
                    await managed_job_state.set_started_async(
                        self._job_id,
                        task_id,
                        start_time=recovered_time,
                        callback_func=callback_func)
            else:
                await managed_job_state.set_recovered_async(
                    self._job_id,
                    task_id,
                    recovered_time=recovered_time,
                    callback_func=callback_func)

            # Call recovery callback if provided
            if on_recovery is not None:
                try:
                    await on_recovery()
                except exceptions.ClusterSetUpError as e:
                    # Job Groups: in-group networking could not be
                    # re-established on this task's own nodes after its
                    # recovery. Without it the relaunched task would only
                    # stall at its networking wait and fail minutes later
                    # with a generic message; fail the task now with the
                    # actual reason instead. Raising here would instead be
                    # swallowed into the Phase 4 monitor results with no
                    # terminal state set for this task, which run()'s
                    # finally would then mislabel as CANCELLED.
                    failure_reason = common_utils.format_exception(e)
                    logger.error(failure_reason)
                    await managed_job_state.set_failed_async(
                        self._job_id,
                        task_id,
                        failure_type=managed_job_state.ManagedJobStatus.
                        FAILED_SETUP,
                        failure_reason=failure_reason,
                        callback_func=callback_func)
                    return False

            logger.info(f'Task {task.name} recovered, continuing monitoring')

            # Recovery relaunches the cluster, so any pending
            # status-fetch-failure window belongs to the previous cluster and
            # must not carry over. If it did, the first status-fetch failure
            # after recovery would measure `elapsed` from before the recovery,
            # exceed the window's budgets immediately, and trigger another
            # recovery with no retries. One transient control-plane error
            # would then become an unbounded recovery loop.
            status_check_window.reset()

            # Reset force flag after first recovery
            force_transit_to_recovering = False

    async def _prepare_job_group_task_for_launch(
        self,
        task: 'sky.Task',
        task_id: int,
        job_group_name: str,
        other_job_names: List[str],
        set_starting: bool = True,
    ) -> Tuple[str, recovery_strategy.StrategyExecutor]:
        """Prepare a JobGroup task for launch.

        This function:
        1. Injects a wait script to ensure networking is ready
        2. Creates the recovery strategy executor
        3. Sets task state to STARTING (only when ``set_starting`` is True)

        Args:
            task: Task to prepare.
            task_id: Task ID.
            job_group_name: JobGroup name.
            other_job_names: Other task names in the group (to wait for).
            set_starting: Whether to transition the task to STARTING. Must be
                False when resuming a task the controller was already running
                before a restart: such a task is past PENDING, so the guarded
                PENDING->STARTING update in set_starting matches no rows and
                raises, wrongly failing the whole group as FAILED_CONTROLLER.
                Mirrors the single-task path, which only sets STARTING when
                ``not is_resume``.

        Returns:
            Tuple of (cluster_name, executor). cluster_name is always
            deterministic for JobGroups (no pool support).
        """
        task_name = task.name
        assert task_name is not None, f'Task {task_id} must have a name'

        # In-group networking machinery is only set up when the group
        # requires it (inter_connection enabled, the default) and the task
        # runs on Kubernetes — the only infra with in-group networking
        # support. Otherwise no wait/updater is injected: the task starts
        # immediately and peers are not reachable by hostname.
        if (self._dag.inter_connection_enabled() and
                _task_uses_kubernetes(task)):
            # Inject wait script to ensure networking is ready before task
            # runs. We inject this into task.run (not task.setup) because:
            # - setup runs during cluster provisioning (Phase 1)
            # - DNS mappings file is written in Phase 3 (after clusters are
            #   UP)
            # - If we block in setup, it times out before Phase 3 can run
            wait_script = (
                job_group_networking.generate_wait_for_networking_script(
                    job_group_name, other_job_names))
            # When non-empty, this prelude is prepended to the task's run
            # section to start the JobGroup DNS updater from there. Phase 3
            # below does the same delivery via SSH for tasks not covered
            # here.
            inline_networking_setup_script = (
                job_group_networking.generate_inline_networking_setup_script(
                    job_group_name, self._dag.tasks, self._job_id))
            run_prefixes = [
                script for script in (inline_networking_setup_script,
                                      wait_script) if script
            ]
            if run_prefixes:
                current_run = task.run or ''
                task.run = '\n\n'.join(run_prefixes + [current_run])

        # JobGroups don't support pools, so cluster name is always deterministic
        cluster_name = managed_job_utils.generate_managed_job_cluster_name(
            task_name, self._job_id)

        file_mounts_blob_id = await asyncio.to_thread(
            managed_job_state.get_file_mounts_blob_id, self._job_id)
        executor = recovery_strategy.StrategyExecutor.make(
            cluster_name,
            self._backend,
            task,
            self._job_id,
            task_id,
            None,
            self.starting,
            self.starting_lock,
            self.starting_signal,
            file_mounts_blob_id=file_mounts_blob_id)

        # Only transition to STARTING for a fresh launch. A resumed task is
        # already past PENDING, so set_starting's guarded PENDING->STARTING
        # update would match no rows and raise, wrongly failing the task as
        # FAILED_CONTROLLER. The monitor loop drives state for resumed tasks
        # via force_transit_to_recovering instead.
        if set_starting:
            callback_func = managed_job_utils.event_callback_func(
                job_id=self._job_id, task_id=task_id, task=task)
            resources_str = backend_utils.get_task_resources_str(
                task, is_managed_job=True)
            await managed_job_state.set_starting_async(
                self._job_id,
                task_id,
                self._backend.run_timestamp,
                time.time(),
                resources_str=resources_str,
                specs=_build_task_specs(executor),
                callback_func=callback_func)

        return cluster_name, executor

    async def _monitor_job_group_task(
        self,
        task_id: int,
        task: 'sky.Task',
        cluster_name: str,
        executor: recovery_strategy.StrategyExecutor,
        job_group_name: str,
        all_tasks_handles: List[Tuple['sky.Task', typing.Any]],
        force_transit_to_recovering: bool = False,
        emergency_reattach: bool = False,
    ) -> bool:
        """Monitor a single task in a JobGroup until completion.

        Wraps _monitor_one_task with JobGroup-specific recovery callback
        for re-setting up networking after recovery. ``emergency_reattach``
        is passed through: the member closes the group's emergency episode
        for itself once it answers.

        Args:
            task_id: Task ID.
            task: The task to monitor.
            cluster_name: Name of the cluster running the task.
            executor: Recovery strategy executor.
            job_group_name: Name of the JobGroup.
            all_tasks_handles: List of (task, handle) tuples for all tasks.
            force_transit_to_recovering: If True, force recovery on first
                iteration (used when resuming from controller failure).

        Returns:
            True if task succeeded, False otherwise.
        """

        async def on_recovery() -> None:
            """Re-setup networking after recovery (new node may have new IP).

            Unlike Phase 3, we do NOT skip tasks that inline the DNS
            mapping — a recovered peer may have a new IP, so every
            task's /etc/hosts needs refreshing.
            """
            if not self._dag.inter_connection_enabled():
                return

            async def _fetch_handle(t: 'sky.Task') -> typing.Any:
                t_name = t.name
                assert t_name is not None
                # JobGroups don't support pools, cluster name is deterministic
                t_cluster = managed_job_utils.generate_managed_job_cluster_name(
                    t_name, self._job_id)
                return await asyncio.to_thread(
                    global_user_state.get_handle_from_cluster_name, t_cluster)

            # Independent DB reads; fetched in parallel, mirroring the
            # Phase 2 handle sync.
            group_tasks = [t for t, _ in all_tasks_handles]
            handles = await asyncio.gather(
                *(_fetch_handle(t) for t in group_tasks))
            updated_handles = list(zip(group_tasks, handles))

            failed_nodes = await (
                job_group_networking.setup_job_group_networking(
                    job_group_name, updated_handles))
            if not failed_nodes:
                return
            # Only failures on the recovered task's own nodes are fatal:
            # its fresh pod has no DNS updater or readiness marker, so
            # without this setup its networking wait would stall and fail
            # the task minutes later with a generic message. Failures on
            # peer nodes are not: a healthy peer's running updater
            # short-circuits the re-push (it never fails), so a peer
            # failure means the peer is unreachable -- typically because
            # it was preempted at the same time and its own recovery,
            # which re-runs this setup, owns fixing it.
            own_failures = [f for f in failed_nodes if f.task_name == task.name]
            failed_desc = '; '.join(
                f'{f.node_label}: {f.reason}' for f in failed_nodes)
            if own_failures and (job_group_networking.dns_addresses_for_task(
                    task, self._job_id) is not None):
                # The recovered task delivers its own networking: its
                # relaunched task.run prelude starts the updater and its
                # networking wait enforces the outcome. The controller
                # push is a best-effort top-up for such tasks in every
                # phase (Phase 3 skips them entirely), so its failure
                # must not be fatal here either -- the prelude may well
                # have succeeded.
                logger.error(
                    'Controller networking push after recovery of '
                    f'self-delivering task {task.name!r} failed on node(s): '
                    f'[{failed_desc}]. Not failing the task: its run '
                    'prelude starts the updater and its networking wait '
                    'enforces the outcome.')
                return
            if not own_failures:
                logger.error(
                    'Networking re-setup after recovery of task '
                    f'{task.name!r} failed on peer node(s): [{failed_desc}]. '
                    'Not failing the task: unreachable peers are usually '
                    'themselves mid-recovery, which re-runs this setup.')
                return
            raise exceptions.ClusterSetUpError(
                'Failed to re-establish in-group networking for Job Group '
                f'{job_group_name!r} after recovery of task {task.name!r}; '
                f'failed node(s): [{failed_desc}]')

        # Mirror the dispatch in `_run_one_task`: give the recovery
        # strategy first refusal at owning the per-task monitor loop so
        # both code paths behave consistently. Strategies that return
        # None fall through to `_monitor_one_task` below unchanged.
        try:
            result = await executor.monitor_task(
                task_id=task_id,
                task=task,
                cluster_name=cluster_name,
                job_id_on_pool_cluster=None,
                cleanup_cluster_on_success=False,  # JobGroup cleans up at end
                force_transit_to_recovering=force_transit_to_recovering,
                on_recovery=on_recovery,
                emergency_reattach=emergency_reattach,
            )
            if result is not None:
                return result
            return await self._monitor_one_task(
                task_id=task_id,
                task=task,
                cluster_name=cluster_name,
                executor=executor,
                job_id_on_pool_cluster=None,
                cleanup_cluster_on_success=False,  # JobGroup cleans up at end
                force_transit_to_recovering=force_transit_to_recovering,
                on_recovery=on_recovery,
                emergency_reattach=emergency_reattach,
                is_job_group_member=True,
            )
        except exceptions.ProvisionPrechecksError as e:
            # A recovery that cannot succeed. The group only records a
            # member's exception, so fail the member here.
            logger.error(f'Provision prechecks failed for task {task_id}')
            await self._update_failed_task_state(
                task_id, managed_job_state.ManagedJobStatus.FAILED_PRECHECKS,
                _precheck_failure_reason(e))
            return False

    async def _run_job_group(self) -> bool:
        """Run a JobGroup with parallel execution.

        Phases:
        1. Launch clusters (all on same infrastructure)
        2. Barrier sync - wait for all clusters to be ready
        3. Set up networking (/etc/hosts injection)
        4. Monitor all jobs in parallel with recovery support

        Returns:
            True if all jobs succeeded, False otherwise.
        """
        job_group_name = self._dag.name
        assert job_group_name is not None, 'JobGroup name must be set'
        assert self._pool is None, 'JobGroups do not support pools'
        tasks = self._dag.tasks
        logger.info(f'Starting Job Group "{job_group_name}" with '
                    f'{len(tasks)} jobs: {[t.name for t in tasks]}')

        # Inject JobGroup environment variables into all tasks
        runtime_envs: Dict[str, str] = {}
        if managed_job_runtime.is_registered():
            extra_envs = await asyncio.to_thread(
                managed_job_runtime.job_group_envs, tasks, self._job_id)
            if extra_envs:
                runtime_envs = extra_envs
        for task in tasks:
            task_envs = task.envs or {}
            task_envs[jobs_constants.SKYPILOT_JOBGROUP_NAME_ENV_VAR] = (
                job_group_name)
            task_envs.update(runtime_envs)
            task.update_envs(task_envs)

        # Collect task statuses and determine which tasks need launch vs resume.
        # For JobGroups, all tasks run in parallel. Each task's action is
        # determined by its own status:
        #   - None/PENDING: fresh launch
        #   - Terminal: skip (already done)
        #   - RUNNING: resume monitoring without forced recovery
        #   - Other non-terminal: resume with forced recovery
        # Key: task_id, Value: (task_status, force_transit_to_recovering)
        task_resume_info: Dict[int, Tuple[
            Optional[managed_job_state.ManagedJobStatus], bool]] = {}
        # RUNNING members whose latest job event is the group's emergency
        # (job-level, EMERGENCY-sourced): their monitor loop closes it for
        # them once they answer.
        emergency_reattach_info: Dict[int, bool] = {}

        for task_id, task in enumerate(tasks):
            task_status = await (
                managed_job_state.get_job_status_with_task_id_async(
                    job_id=self._job_id, task_id=task_id))

            if task_status is None or task_status == (
                    managed_job_state.ManagedJobStatus.PENDING):
                # Fresh launch
                task_resume_info[task_id] = (None, False)
            elif task_status.is_terminal():
                # Task already completed - no need to monitor
                task_resume_info[task_id] = (task_status, False)
                logger.info(f'Task {task_id} ({task.name}) already in '
                            f'terminal state: {task_status}')
            elif task_status == managed_job_state.ManagedJobStatus.CANCELLING:
                # Job was being cancelled when controller went down
                logger.info('Job Group was being cancelled, '
                            're-raising cancellation')
                raise asyncio.CancelledError()
            elif task_status == managed_job_state.ManagedJobStatus.RUNNING:
                # Task was running - resume monitoring without forced recovery
                task_resume_info[task_id] = (task_status, False)
                emergency_reattach_info[task_id] = await (
                    managed_job_state.has_open_emergency_episode_async(
                        self._job_id, task_id))
                note = (' (re-attaching after an emergency)'
                        if emergency_reattach_info[task_id] else '')
                logger.info(f'Task {task_id} ({task.name}) was RUNNING, '
                            f'resuming monitoring{note}')
            else:
                # Task was in non-RUNNING, non-terminal state - force recovery
                task_resume_info[task_id] = (task_status, True)
                logger.info(f'Task {task_id} ({task.name}) was in '
                            f'{task_status}, will force recovery')

        def is_terminal(task_id: int) -> bool:
            """Check if task is in terminal state."""
            status, _ = task_resume_info[task_id]
            return status is not None and status.is_terminal()

        def needs_launch(task_id: int) -> bool:
            """Check if task needs fresh launch (None or PENDING)."""
            status, _ = task_resume_info[task_id]
            return (status is None or
                    status == managed_job_state.ManagedJobStatus.PENDING)

        # Check if all tasks are already in terminal state
        if all(is_terminal(tid) for tid in range(len(tasks))):
            logger.info('All tasks already in terminal state')
            all_succeeded = all(task_resume_info[tid][0] ==
                                managed_job_state.ManagedJobStatus.SUCCEEDED
                                for tid in range(len(tasks)))
            return all_succeeded

        # Phase 1: Launch clusters for tasks that need launching
        launch_start = time.time()
        cluster_names: List[Optional[str]] = []
        strategy_executors: List[recovery_strategy.StrategyExecutor] = []
        tasks_to_launch = [
            tid for tid in range(len(tasks)) if needs_launch(tid)
        ]

        try:
            # Prepare all tasks (create executors and set STARTING state)
            for task_id, task in enumerate(tasks):
                if is_terminal(task_id):
                    cluster_names.append(None)
                    strategy_executors.append(None)  # type: ignore[arg-type]
                    continue

                # Get list of other job names (excluding current task).
                # Job-group tasks are always named (filled by
                # dag_utils.maybe_infer_and_fill_dag_and_task_names).
                other_job_names = [
                    t.name
                    for t in tasks
                    if t.name is not None and t.name != task.name
                ]
                # Only set STARTING for fresh launches (None/PENDING). Resumed
                # tasks (STARTING/RUNNING/RECOVERING) are already past PENDING;
                # re-issuing STARTING would fail the group as FAILED_CONTROLLER.
                name, executor = await self._prepare_job_group_task_for_launch(
                    task,
                    task_id,
                    job_group_name,
                    other_job_names,
                    set_starting=needs_launch(task_id))
                cluster_names.append(name)
                strategy_executors.append(executor)

            # Only launch tasks that need launching
            if tasks_to_launch:
                logger.info(f'Phase 1: Launching clusters for tasks '
                            f'{tasks_to_launch}...')
                # Each launch gets its own SkyPilotContext copy so that
                # the env-var pop/restore in _launch() doesn't race
                # across concurrent tasks sharing the same context.
                launch_coros = []
                for task_id in tasks_to_launch:
                    executor = strategy_executors[task_id]
                    if executor is not None:
                        launch_coros.append(
                            context.contextual_async(executor.launch)())

                if launch_coros:
                    results = await asyncio.gather(*launch_coros,
                                                   return_exceptions=True)
                    for result in results:
                        if isinstance(result, Exception):
                            raise result
                    logger.info(f'Clusters launched in '
                                f'{time.time()-launch_start:.2f}s')
            else:
                logger.info('Phase 1: Skipping launch - resuming from '
                            'previous execution')

        except Exception as e:
            logger.error(f'Failed to launch clusters: {e}')
            await self._cleanup_job_group_clusters(cluster_names)
            raise

        # Phase 2: Barrier sync - collect handles and set RUNNING state
        logger.info('Phase 2: Waiting for all clusters to be ready...')

        async def sync_task_state(
            task_id: int, task: 'task_lib.Task', cluster_name: str,
            is_resuming: bool
        ) -> 'cloud_vm_ray_backend.CloudVmRayResourceHandle':
            """Sync state for a single task (parallel execution).

            JobGroups don't support pools, so cluster_name is always
            deterministic and provided by the caller.
            """
            handle = await asyncio.to_thread(
                global_user_state.get_handle_from_cluster_name, cluster_name)

            # Only set STARTED state if not resuming (already started before)
            if not is_resuming:
                callback_func = managed_job_utils.event_callback_func(
                    job_id=self._job_id, task_id=task_id, task=task)
                await managed_job_state.set_started_async(
                    job_id=self._job_id,
                    task_id=task_id,
                    start_time=time.time(),
                    callback_func=callback_func)

            return handle

        # Execute all state syncs in parallel (only for non-terminal tasks)
        sync_coros = []
        sync_task_ids = []
        for task_id, task in enumerate(tasks):
            if is_terminal(task_id):
                continue
            # Task is resuming if it has a status (i.e., was already started)
            task_is_resuming = task_resume_info[task_id][0] is not None
            # JobGroups always have deterministic cluster names
            task_cluster_name = cluster_names[task_id]
            assert task_cluster_name is not None, (
                f'cluster_name should be set for non-terminal task {task_id}')
            sync_coros.append(
                sync_task_state(task_id, task, task_cluster_name,
                                task_is_resuming))
            sync_task_ids.append(task_id)

        handles: List[
            Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle']] = [
                None
            ] * len(tasks)
        sync_results = await asyncio.gather(*sync_coros, return_exceptions=True)
        # Partition results in one pass: successes fill their task's
        # handle slot, failures are collected for attribution.
        failed_syncs = []
        for i, sync_result in enumerate(sync_results):
            task_id = sync_task_ids[i]
            if isinstance(sync_result, BaseException):
                failed_syncs.append((task_id, sync_result))
            else:
                handles[task_id] = sync_result
        if failed_syncs:
            for failed_task_id, sync_error in failed_syncs:
                error_str = (common_utils.format_exception(sync_error)
                             if isinstance(sync_error, Exception) else
                             repr(sync_error))
                logger.error(f'Failed to sync state for task {failed_task_id} '
                             f'({tasks[failed_task_id].name}, cluster '
                             f'{cluster_names[failed_task_id]}): {error_str}')
            # Deliberately no cluster teardown here: a sync failure is a
            # controller/DB-side error, and the retry (emergency recovery)
            # must reconcile against the live clusters — their handles and
            # in-group networking survive for the resumed monitors. Tearing
            # down pairs only with a terminal error (see Phase 3 below):
            # paired with a retryable one, re-entry finds RUNNING/STARTING
            # rows it will not relaunch via Phase 1 and an empty handle
            # list that disables the on-recovery networking re-push.
            # Raise a real error over a stray cancellation (cancellation
            # must reach run()'s cancel handling untouched); the original
            # exception type must propagate for run() to classify it.
            raise next(
                (err for _, err in failed_syncs if isinstance(err, Exception)),
                failed_syncs[0][1])

        # All tasks have started (fresh or resumed): free the launch slot
        # start_job reserved, as _run_one_task does after set_started. Groups
        # bypass scheduled_launch, so nothing else frees it before job end.
        await self._release_launch_slot()

        # Phase 3: Set up networking
        # Build list of (task, handle) for non-terminal tasks with valid
        # handles. Skip tasks that inline the DNS mapping — they already
        # start the DNS updater from task.run. Built unconditionally: the
        # per-task monitors take this list for their on-recovery
        # networking refresh (which itself no-ops when networking is off).
        tasks_handles: List[Tuple[
            'sky.Task', 'cloud_vm_ray_backend.CloudVmRayResourceHandle']] = []
        for tid, task in enumerate(tasks):
            task_handle = handles[tid]
            if task_handle is None:
                continue
            if (job_group_networking.dns_addresses_for_task(task, self._job_id)
                    is not None):
                continue
            tasks_handles.append((task, task_handle))

        if not self._dag.inter_connection_enabled():
            logger.info('Phase 3: Skipping Job Group networking setup '
                        '(inter_connection disabled).')
        else:
            logger.info('Phase 3: Setting up Job Group networking...')
            if tasks_handles:
                failed_nodes = await (
                    job_group_networking.setup_job_group_networking(
                        job_group_name, tasks_handles))
                if failed_nodes:
                    # This group requires in-group networking
                    # (inter_connection enabled): without it, every task
                    # would stall at its networking wait and fail anyway.
                    # Fail fast and clean up instead. Phase 2/3 run outside
                    # the Phase 1 and Phase 4 try blocks, so clean up here
                    # before raising to avoid leaking clusters.
                    # ClusterSetUpError (not a generic error) so run()
                    # marks the job terminal (FAILED_SETUP): a generic
                    # error would trigger emergency recovery, which
                    # resumes in place against the clusters just cleaned
                    # up here (Phase 2 already marked tasks RUNNING, so
                    # the resume would skip Phase 1 relaunch).
                    logger.error('Job Group networking setup failed and '
                                 'inter_connection is enabled; failing the '
                                 'job group.')
                    await self._cleanup_job_group_clusters(cluster_names)
                    failed_desc = '; '.join(
                        f'{f.node_label}: {f.reason}' for f in failed_nodes)
                    raise exceptions.ClusterSetUpError(
                        f'Failed to set up in-group networking for Job Group '
                        f'{job_group_name!r} on node(s): [{failed_desc}]. '
                        'This job group requires inter-task connectivity '
                        '(inter_connection is enabled). If tasks in this job '
                        'group do not need to reach each other by hostname, '
                        'set \'inter_connection: false\' in the job group '
                        'header.')

        logger.info('Job Group setup complete, all jobs are running')

        # Phase 4: Monitor all jobs in parallel with primary/auxiliary support
        logger.info('Phase 4: Monitoring all jobs...')

        # Determine primary vs auxiliary jobs
        primary_job_names = self._dag.primary_tasks
        if not primary_job_names:
            # All jobs are primary (traditional behavior)
            primary_task_ids: Set[int] = set(range(len(tasks)))
            auxiliary_task_ids: Set[int] = set()
        else:
            primary_task_ids = {
                tid for tid, t in enumerate(tasks)
                if t.name in primary_job_names
            }
            auxiliary_task_ids = set(range(len(tasks))) - primary_task_ids

        if auxiliary_task_ids:
            logger.info(
                f'Primary jobs: {[tasks[tid].name for tid in primary_task_ids]}'
            )
            logger.info(f'Auxiliary jobs: '
                        f'{[tasks[tid].name for tid in auxiliary_task_ids]}')

        # Create asyncio.Task objects for all non-terminal tasks
        # Maps task_id -> asyncio.Task
        monitor_async_tasks: Dict[int, asyncio.Task] = {}
        for task_id, task in enumerate(tasks):
            if is_terminal(task_id):
                continue

            _, force_recovery = task_resume_info[task_id]
            task_handle = handles[task_id]
            executor = strategy_executors[task_id]
            cluster_name = cluster_names[task_id]
            assert cluster_name is not None
            assert executor is not None
            coro = self._monitor_job_group_task(
                task_id,
                task,
                cluster_name,
                executor,
                job_group_name,
                tasks_handles,
                force_recovery,
                emergency_reattach=emergency_reattach_info.get(task_id, False))
            monitor_async_tasks[task_id] = asyncio.create_task(
                coro, name=f'monitor_{task.name}')

        # Track results: task_id -> success (True/False/Exception)
        task_results: Dict[int, typing.Union[bool, Exception]] = {}
        # Track remaining primary task IDs (non-terminal ones)
        remaining_primary = primary_task_ids - {
            tid for tid in range(len(tasks)) if is_terminal(tid)
        }
        # Reverse mapping: asyncio.Task -> task_id for efficient lookup
        async_task_to_id: Dict[asyncio.Task, int] = {
            at: tid for tid, at in monitor_async_tasks.items()
        }

        def primary_task_succeeded(tid: int) -> bool:
            # For terminal tasks, check their status; for others, the result.
            if is_terminal(tid):
                return (task_resume_info[tid][0] ==
                        managed_job_state.ManagedJobStatus.SUCCEEDED)
            return task_results.get(tid, True) is True

        async def on_all_primaries_done() -> None:
            """Everything that happens once the last primary task is done.

            The declared auxiliaries are terminated first (after their
            termination_delay if every primary succeeded). Only then are the
            jobs launched from this group swept: by that point no member of
            the group is alive to launch another, so one pass catches
            everything, including what a watcher launched during its delay,
            and those launches got the same grace period the watcher did.
            Sweeping before the auxiliaries are gone would race with exactly
            those launches.
            """
            all_primary_succeeded = all(
                primary_task_succeeded(tid) for tid in primary_task_ids)
            if monitor_async_tasks:
                await self._terminate_auxiliary_jobs(tasks, monitor_async_tasks,
                                                     cluster_names,
                                                     all_primary_succeeded)
            await self._cancel_dynamic_members(
                f'with job group {self._job_id}: all primary tasks '
                f'{"finished" if all_primary_succeeded else "ended (a primary task failed)"}'  # pylint: disable=line-too-long
            )

        try:
            if (primary_task_ids and not remaining_primary and
                    monitor_async_tasks):
                # Every primary task had already finished before this
                # controller (re)started, e.g. a restart after the trainer
                # succeeded while the watcher was still running. The loop
                # below only reaches the primaries-done path when a live
                # primary completes, which can never happen here, so it would
                # wait on the auxiliaries forever. Do the primaries-done work
                # now instead. (An auxiliary's termination_delay restarts from
                # zero here; when the primaries finished is not recorded.)
                logger.info('All primary jobs had already completed before '
                            'this controller started; terminating auxiliary '
                            'jobs')
                await on_all_primaries_done()
                # The terminated auxiliaries' monitors are already done, so
                # there is nothing left to wait on; the loop below is skipped.
                monitor_async_tasks.clear()

            # Monitor with primary/auxiliary termination logic
            while monitor_async_tasks:
                # Wait for any task to complete
                done, _ = await asyncio.wait(
                    monitor_async_tasks.values(),
                    return_when=asyncio.FIRST_COMPLETED)

                for completed_task in done:
                    completed_task_id = async_task_to_id[completed_task]

                    # Remove from monitoring
                    del monitor_async_tasks[completed_task_id]
                    del async_task_to_id[completed_task]

                    # Get result
                    try:
                        task_result: typing.Union[bool, Exception] = (
                            completed_task.result())
                        task_results[completed_task_id] = task_result
                        if task_result:
                            logger.info(
                                f'Job {tasks[completed_task_id].name} succeeded'
                            )
                        else:
                            logger.info(
                                f'Job {tasks[completed_task_id].name} failed')
                    except asyncio.CancelledError:
                        # Task was cancelled (auxiliary job termination)
                        task_results[completed_task_id] = False
                        task_name = tasks[completed_task_id].name
                        logger.info(f'Job {task_name} was terminated')
                    except Exception as e:  # pylint: disable=broad-except
                        # TODO: avoid broad except
                        task_results[completed_task_id] = e
                        logger.error(
                            f'Job {tasks[completed_task_id].name} failed with '
                            f'exception: {e}')

                    # If this was a primary task, check if all primary done
                    if completed_task_id in remaining_primary:
                        remaining_primary.discard(completed_task_id)

                        if not remaining_primary:
                            # That was the last primary. Sweep and terminate
                            # the auxiliaries; their cancelled monitors come
                            # back through asyncio.wait on the next iteration
                            # and are recorded as terminated there.
                            logger.info('All primary jobs completed')
                            await on_all_primaries_done()

        except asyncio.CancelledError:
            # The managed job is being cancelled. Stop the member monitors so
            # none outlives the job and recovers a cluster cleanup tears down.
            # A SUCCEEDED member may still be copying its logs: give it a
            # bounded wait. Other statuses can be written while it keeps going.
            try:
                statuses = dict(
                    await managed_job_state.get_all_task_ids_statuses_async(
                        self._job_id))
            except asyncio.CancelledError:
                # A second cancel: stop every monitor.
                statuses = {}
            except Exception:  # pylint: disable=broad-except
                # A DB error: stop every monitor.
                statuses = {}
            spared = []
            for task_id, async_task in monitor_async_tasks.items():
                if (statuses.get(task_id) ==
                        managed_job_state.ManagedJobStatus.SUCCEEDED):
                    spared.append(async_task)
                else:
                    async_task.cancel()
            try:
                if spared:
                    await asyncio.wait(spared,
                                       timeout=_SUCCEEDED_MEMBER_WAIT_SECONDS)
            finally:
                # Only the spared ones: a cancelled monitor may still be
                # cancelling its launch request, which must not be cut.
                for async_task in spared:
                    async_task.cancel()
                await asyncio.gather(*monitor_async_tasks.values(),
                                     return_exceptions=True)
            raise
        except Exception as e:
            logger.error(f'Monitoring failed: {e}')
            # Cancel all remaining tasks
            for task_id, async_task in monitor_async_tasks.items():
                async_task.cancel()
            await self._cleanup_job_group_clusters(cluster_names)
            raise

        # Check results (include terminal tasks)
        all_succeeded = True
        for task_id, task in enumerate(tasks):
            if is_terminal(task_id):
                # Terminal task - check if it succeeded
                task_status = task_resume_info[task_id][0]
                if task_status != managed_job_state.ManagedJobStatus.SUCCEEDED:
                    all_succeeded = False
                continue

            # Check the result for this task
            check_result = task_results.get(task_id)
            if isinstance(check_result, Exception):
                logger.error(
                    f'Job {task.name} monitoring failed: {check_result}')
                all_succeeded = False
            elif check_result is not True:
                all_succeeded = False

        await self._cleanup_job_group_clusters(cluster_names)
        return all_succeeded

    async def _terminate_auxiliary_jobs(self, tasks: List['task_lib.Task'],
                                        monitor_async_tasks: Dict[int,
                                                                  asyncio.Task],
                                        cluster_names: List[Optional[str]],
                                        all_primary_succeeded: bool) -> None:
        """Terminate auxiliary jobs after all primary jobs complete.

        Args:
            tasks: List of all tasks in the job group.
            monitor_async_tasks: Dict mapping task_id to asyncio.Task for
                remaining (auxiliary) jobs.
            cluster_names: List of cluster names for each task.
            all_primary_succeeded: Whether all primary jobs succeeded. If True,
                use configured termination delays. If False, terminate
                immediately.
        """
        if not monitor_async_tasks:
            return

        async def terminate_one(task_id: int, async_task: asyncio.Task,
                                delay_secs: int) -> None:
            """Terminate a single auxiliary job after optional delay."""
            task_name = tasks[task_id].name
            if delay_secs > 0:
                logger.info(f'Waiting {delay_secs}s before terminating '
                            f'auxiliary job {task_name}...')
                await asyncio.sleep(delay_secs)

            logger.info(f'Terminating auxiliary job {task_name}')

            # Cancel the monitoring task
            async_task.cancel()
            try:
                await async_task
            except asyncio.CancelledError:
                pass

            # Set the task status to cancelled
            callback_func = managed_job_utils.event_callback_func(
                job_id=self._job_id, task_id=task_id, task=tasks[task_id])
            await managed_job_state.set_cancelling_async(
                job_id=self._job_id, callback_func=callback_func)

            # Clean up the cluster, unless it already failed and is
            # being kept for its job.keep_minutes_after_error window:
            # its scheduled teardown owns it, and the group cleanup
            # waits for that deadline.
            cluster_name = cluster_names[task_id]
            # Read the deadline map directly: controllers built without
            # __init__ (tests) may not have it yet.
            deadlines = getattr(self, '_retention_deadlines', None)
            deadline = (deadlines.get(cluster_name)
                        if isinstance(deadlines, dict) and
                        cluster_name is not None else None)
            if deadline is not None and (deadline >
                                         asyncio.get_running_loop().time()):
                logger.info(
                    f'Keeping failed auxiliary cluster {cluster_name} '
                    'until its job.keep_minutes_after_error window ends')
            elif cluster_name is not None:
                try:
                    await self._cleanup_cluster(cluster_name)
                except Exception as e:  # pylint: disable=broad-except
                    logger.warning(
                        f'Failed to cleanup cluster for {task_name}: {e}')

            await managed_job_state.set_cancelled_async(
                job_id=self._job_id, callback_func=callback_func)

        # Build termination coroutines with appropriate delays
        termination_coros = []
        for task_id, async_task in list(monitor_async_tasks.items()):
            if all_primary_succeeded:
                # Job-group tasks are always named.
                task_name = tasks[task_id].name
                assert task_name is not None, tasks[task_id]
                delay_secs = self._dag.get_termination_delay_secs(task_name)
            else:
                # Primary job failed - terminate immediately
                delay_secs = 0
            termination_coros.append(
                terminate_one(task_id, async_task, delay_secs))

        # Run all terminations in parallel
        await asyncio.gather(*termination_coros, return_exceptions=True)

    async def _cleanup_job_group_clusters(
            self, cluster_names: typing.List[typing.Optional[str]]) -> None:
        """Clean up all clusters in a JobGroup, in parallel.

        Best-effort per cluster: one cluster's failure must not skip the
        others' teardown, so failures are logged and swallowed.

        A cluster kept for its job.keep_minutes_after_error window is
        torn down by its scheduled teardown at the retention deadline,
        which may be before or after the rest of the group finishes;
        wait for it here so the job does not finalize (and the final
        cleanup tear the cluster down) before the window ends. The
        trailing _cleanup_cluster is an idempotent backstop.
        """

        async def cleanup_one(cluster_name: str) -> None:
            try:
                teardown_tasks = getattr(self, '_retention_teardown_tasks',
                                         None)
                teardown = (teardown_tasks.get(cluster_name) if isinstance(
                    teardown_tasks, dict) else None)
                if teardown is not None and not teardown.done():
                    logger.info(
                        f'Waiting for the job.keep_minutes_after_error '
                        f'window of cluster {cluster_name} to end before '
                        'cleaning it up')
                    await asyncio.gather(teardown, return_exceptions=True)
                    if not teardown.cancelled(
                    ) and teardown.exception() is None:
                        # The scheduled teardown already terminated it.
                        return
                await self._cleanup_cluster(cluster_name)
            except Exception as e:  # pylint: disable=broad-except
                logger.warning(f'Failed to cleanup {cluster_name}: {e}')

        await asyncio.gather(*(cleanup_one(cluster_name)
                               for cluster_name in cluster_names
                               if cluster_name is not None))

    async def run(self):
        """Run controller logic and handle exceptions.

        Unexpected errors do not immediately fail the job: the body runs in
        a retry loop, and _handle_unexpected_error decides per error whether
        to retry managing the job in place (emergency recovery, bounded by a
        per-job budget with exponential backoff) or fail the job as before.
        """
        logger.info(f'Starting JobsController run for job {self._job_id}')
        self._run_task = asyncio.current_task()
        task_id = 0
        cancelled = False

        try:
            attempt_done = False
            while not attempt_done:
                try:
                    if self._emergency_backoff_seconds is not None:
                        backoff = self._emergency_backoff_seconds
                        self._emergency_backoff_seconds = None
                        logger.info(
                            f'Sleeping {backoff:.0f}s (jittered) before '
                            'emergency recovery attempt for job '
                            f'{self._job_id}')
                        await asyncio.sleep(backoff)

                    # The scheduler claims a job only once every job it
                    # depends on is DONE. If any of them did not succeed, the
                    # job does not run: its tasks are cancelled in the finally
                    # below, with this reason.
                    unsucceeded = await (
                        managed_job_state.get_unsucceeded_dependencies_async(
                            self._job_id))
                    if unsucceeded:
                        failure_reason = 'Dependency did not succeed: ' + (
                            ', '.join(
                                f'job {dependency} '
                                f'({status.value if status else "not found"})'
                                for dependency, status in unsucceeded))
                        logger.info(failure_reason)
                        await (managed_job_state.
                               set_pending_tasks_failure_reason_async(
                                   self._job_id, failure_reason))
                        return
                    # The moment the last dependency ended is when the tasks
                    # that start first could first have started.
                    dependencies_finished_at = await (
                        managed_job_state.get_dependencies_finished_at_async(
                            self._job_id))
                    if dependencies_finished_at is not None:
                        first_task_ids = (range(len(self._dag.tasks))
                                          if self._dag.is_job_group() else [0])
                        for first_task_id in first_task_ids:
                            await managed_job_state.set_eligible_at_async(
                                self._job_id, first_task_id,
                                dependencies_finished_at)

                    succeeded = True

                    # Check if this is a JobGroup (parallel execution)
                    if self._dag.is_job_group():
                        logger.info(
                            f'Running as Job Group with {len(self._dag.tasks)} '
                            f'parallel jobs')
                        succeeded = await self._run_job_group()
                    else:
                        # Traditional chain DAG: serial execution
                        for task_id, task in enumerate(self._dag.tasks):
                            logger.info(f'Processing task {task_id}/'
                                        f'{len(self._dag.tasks)-1}: '
                                        f'{task.name}')
                            task_start = time.time()
                            if task_id > 0:
                                # The task before this one has just finished,
                                # so this is the moment this task could first
                                # have started -- the origin its startup
                                # breakdown is measured from. Written once: a
                                # controller that restarts mid-pipeline
                                # re-enters here, and the first value is the
                                # true one.
                                await (managed_job_state.set_eligible_at_async(
                                    self._job_id, task_id, task_start))
                            succeeded = await self._run_one_task(task_id, task)
                            task_time = time.time() - task_start
                            logger.info(
                                f'Task {task_id} completed in {task_time:.2f}s '
                                f'with success={succeeded}')

                            if not succeeded:
                                logger.info(f'Task {task_id} failed, '
                                            'stopping execution')
                                break
                    attempt_done = True

                except exceptions.ProvisionPrechecksError as e:
                    # Please refer to the docstring of self._run for the cases
                    # when this exception can occur.
                    logger.error(f'Provision prechecks failed for '
                                 f'task {task_id}')
                    failure_reason = _precheck_failure_reason(e)
                    logger.error(failure_reason)
                    await self._update_failed_task_state(
                        task_id,
                        managed_job_state.ManagedJobStatus.FAILED_PRECHECKS,
                        failure_reason)
                    attempt_done = True
                except exceptions.ManagedJobReachedMaxRetriesError as e:
                    # Please refer to the docstring of self._run for the cases
                    # when this exception can occur.
                    logger.error(
                        f'Managed job reached max retries for task {task_id}')
                    failure_reason = common_utils.format_exception(e)
                    logger.error(failure_reason)
                    # The managed job should be marked as FAILED_NO_RESOURCE,
                    # as the managed job may be able to launch next time.
                    await self._update_failed_task_state(
                        task_id,
                        managed_job_state.ManagedJobStatus.FAILED_NO_RESOURCE,
                        failure_reason)
                    attempt_done = True
                except exceptions.PoolDoesNotExistError as e:
                    # The pool was deleted while the job was still bound to
                    # it. The job can never launch into the pool again, so
                    # mark it terminal with a clear reason instead of
                    # retrying the launch forever.
                    logger.error(f'Pool no longer exists for task {task_id}')
                    failure_reason = common_utils.format_exception(e)
                    logger.error(failure_reason)
                    await self._update_failed_task_state(
                        task_id,
                        managed_job_state.ManagedJobStatus.FAILED_NO_RESOURCE,
                        failure_reason)
                    attempt_done = True
                except exceptions.ClusterSetUpError as e:
                    # Raised by the launch path for a non-retryable setup
                    # failure, e.g. the job's pod was OOMKilled during
                    # cluster/runtime setup. The failure is deterministic, so
                    # we mark the job terminal (rather than retrying forever)
                    # and surface the reason to the CLI/dashboard.
                    logger.error(f'Cluster setup failed for task {task_id}')
                    failure_reason = common_utils.format_exception(
                        e, use_bracket=True)
                    logger.error(failure_reason)
                    await self._update_failed_task_state(
                        task_id,
                        managed_job_state.ManagedJobStatus.FAILED_SETUP,
                        failure_reason)
                    attempt_done = True
                except asyncio.CancelledError:  # pylint: disable=try-except-raise
                    # have this here to avoid getting caught by the general
                    # except block below.
                    cancelled = True
                    raise
                except (Exception, SystemExit) as e:  # pylint: disable=broad-except
                    logger.error(f'Unexpected error in JobsController run for '
                                 f'task {task_id}')
                    with ux_utils.enable_traceback():
                        logger.error(traceback.format_exc())
                    msg = ('Unexpected error occurred: ' +
                           common_utils.format_exception(e, use_bracket=True))
                    logger.error(msg)
                    try:
                        failure_note = (await self._handle_unexpected_error(e))
                    except asyncio.CancelledError:
                        # The user cancelled the job while we were doing the
                        # emergency-recovery bookkeeping. Mark cancelled so
                        # the finally below leaves the CANCELLED transition
                        # to run_job_loop, which runs it after cleanup.
                        cancelled = True
                        raise
                    if failure_note is None:
                        # Emergency recovery: retry managing the job in place.
                        continue
                    msg = f'{msg} {failure_note}'
                    await self._update_failed_task_state(
                        task_id,
                        managed_job_state.ManagedJobStatus.FAILED_CONTROLLER,
                        msg)
                    attempt_done = True
        finally:
            # Revoke any retention teardown still sleeping until its
            # deadline: on a user cancel (and every other exit) the
            # final cleanup tears the clusters down right after this
            # run, so a leftover teardown would only fire later, by
            # name, against a possible same-named replacement. On a
            # natural group finish the teardown has already run (the
            # group cleanup waits for it), so this is a no-op there.
            await self._cancel_retention_teardowns()
            callback_func = managed_job_utils.event_callback_func(
                job_id=self._job_id,
                task_id=task_id,
                task=self._dag.tasks[task_id])
            # 1. This job's tasks that have not ended go CANCELLING: on a
            #    natural finish that is the tasks that never ran; on a user
            #    cancel it includes the running one. From this write on, the
            #    insert guard (state._check_parent_accepts_attachment)
            #    refuses to attach a new job under this one.
            await managed_job_state.set_cancelling_async(
                job_id=self._job_id, callback_func=callback_func)
            # 2. Then the jobs launched under this one. After the write, so
            #    that a child which committed before it is found here and a
            #    child arriving after it is refused there; nothing lands in
            #    between. A natural finish sweeps only from a tree root (the
            #    group's lifecycle owns its dynamic tasks; a dynamic task
            #    finishing leaves its children to the root); a user cancel
            #    takes the subtree of whatever node was cancelled.
            if cancelled:
                note = f'with job {self._job_id}: it was cancelled'
            else:
                note = f'with job {self._job_id}: it finished'
            await self._cancel_dynamic_members(note, on_cancel=cancelled)
            # 3. On a natural finish the not-yet-run tasks can go CANCELLED
            #    right away (nothing to clean up). On a user cancel the
            #    running task's resources are torn down first, and
            #    run_job_loop writes CANCELLED after that.
            if not cancelled:
                await managed_job_state.set_cancelled_async(
                    job_id=self._job_id, callback_func=callback_func)

    async def _cancel_dynamic_members(self,
                                      note: str,
                                      *,
                                      on_cancel: bool = False) -> None:
        """Cancel the jobs launched under this job.

        On its own completion only a tree root sweeps. Lifetime is owned by
        the root: when the top-level job finishes (its primaries for a job
        group, the job itself otherwise) everything launched under it, at
        any depth, is swept. A dynamic member finishing sweeps nothing; its
        children stay under the root.

        On a user cancel (``on_cancel``) any node takes its own subtree,
        root or not: that is what cancelling a job means, and this is the
        pass that catches a child whose row landed after the request-time
        expansion (see run()).

        Idempotent per controller: the job-group primaries-done sweep and
        run()'s completion backstop may both reach here. Best-effort: a
        failure to sweep must never change this job's own final state.
        """
        if not on_cancel and not self._is_tree_root:
            return
        if self._dynamic_members_swept:
            return
        try:
            msg = await asyncio.to_thread(
                managed_job_utils.cancel_descendant_jobs, self._job_id, note)
        except Exception as e:  # pylint: disable=broad-except
            # Not marked swept: run()'s backstop (or the cancel pass) gets
            # one more try. A repeat is harmless, a miss is not.
            logger.warning(
                'Failed to cancel jobs launched from job '
                f'{self._job_id}: {common_utils.format_exception(e)}')
            return
        # Marked only once a sweep has fully run. A sweep interrupted by a
        # cancel (CancelledError from the await) leaves the flag clear, so
        # the cancel-time pass that follows the CANCELLING write still
        # expands the tree; a child that landed during the interrupted
        # sweep is caught there.
        self._dynamic_members_swept = True
        if msg != 'No job to cancel.':
            logger.info(f'Cancelling jobs launched from job {self._job_id}: '
                        f'{msg}')

    async def _handle_unexpected_error(
            self, error: Union[Exception, SystemExit]) -> Optional[str]:
        """Decide how to handle an unexpected error in the job loop.

        Runs the emergency-recovery bookkeeping with an outer retry layer
        (each DB call inside additionally retries transient errors). A
        transient database error is retried for as long as the outage
        lasts; any other error gets _EMERGENCY_BOOKKEEPING_ROUNDS rounds; a
        job whose record is gone gets none. Only then do we give up and
        fail the job — we never trade a known-bad state for an unknown one.

        Returns None to retry managing the job in place (emergency
        recovery). Returns a failure note (appended to the failure_reason)
        to fail the job (FAILED_CONTROLLER) instead.

        Raises only asyncio.CancelledError (user cancellation must reach
        run()'s cancel handling).
        """
        # Per escaped error, reset the memoized episode state: the attempt
        # number is computed once and reused across the outer-retry rounds
        # (so a re-run cannot double-spend the budget), and the emergency
        # event is emitted once (so a re-run cannot append a duplicate).
        self._emergency_attempt: Optional[int] = None
        self._emergency_event_emitted = False
        backoff = common_utils.Backoff(initial_backoff=10, max_backoff_factor=5)
        round_idx = 0
        failed_rounds = 0
        while True:
            round_idx += 1
            try:
                return await self._attempt_emergency_recovery(error)
            except asyncio.CancelledError:  # pylint: disable=try-except-raise
                raise
            except exceptions.ManagedJobRecordMissingError as e:
                # Nothing can be recorded for a job with no record, and no
                # retry can change that.
                logger.error('Emergency recovery bookkeeping found no record '
                             f'for job {self._job_id}; giving up: '
                             f'{common_utils.format_exception(e)}')
                return ('(Also, emergency recovery was attempted but the '
                        'job record is gone.)')
            except Exception as bookkeeping_error:  # pylint: disable=broad-except
                detail = common_utils.format_exception(bookkeeping_error)
                if db_retries.is_transient(bookkeeping_error):
                    # A database outage: nothing can be recorded until it
                    # ends, and nothing else can run either, so keep
                    # retrying for as long as it lasts.
                    outcome = 'database unavailable'
                else:
                    failed_rounds += 1
                    if failed_rounds >= _EMERGENCY_BOOKKEEPING_ROUNDS:
                        logger.error('Emergency recovery bookkeeping failed '
                                     f'{failed_rounds} times; giving up: '
                                     f'{detail}')
                        break
                    outcome = (f'failed ({failed_rounds}/'
                               f'{_EMERGENCY_BOOKKEEPING_ROUNDS})')
                delay = backoff.current_backoff()
                logger.warning(f'Emergency recovery bookkeeping: {outcome} '
                               f'(round {round_idx}; retrying in '
                               f'{delay:.0f}s): {detail}')
                await asyncio.sleep(delay)
        return ('(Also, emergency recovery was attempted but its '
                'bookkeeping failed repeatedly.)')

    async def _release_launch_slot(self) -> None:
        """Free this job's shared launching slot.

        Used once a job group has started, and before the emergency backoff.

        The launching slots are the in-memory ``starting`` set
        (LAUNCHES_PER_WORKER per worker). A job added at start_job time (or,
        for pool jobs, never removed by scheduled_launch since it yields
        without touching the set) would otherwise hold its slot for the
        whole emergency backoff — up to ~3h — starving new-job admission and
        other jobs' recovery launches on this worker. Discard it here; the
        retry re-adds it via scheduled_launch when it actually relaunches.
        Idempotent: the job may already be absent (past its first launch).
        """
        async with self.starting_lock:
            self.starting.discard(self._job_id)
            self.starting_signal.notify()

    async def _emergency_before_teardown_hook(self, task_id: int,
                                              cluster_name: str) -> None:
        """Let the runtime snapshot the about-to-be-lost run before teardown.

        Mirrors the on_before_recovery call on the normal recovery path
        (_monitor_one_task): the emergency path tears the cluster down here,
        before the retry's forced recovery runs, so without this call the
        runtime's log-capture hook would only ever see an
        already-terminated cluster. Best-effort — a hook failure must never
        block recovery.
        """
        if not managed_job_runtime.is_registered():
            return
        try:
            handle = await asyncio.to_thread(
                global_user_state.get_handle_from_cluster_name, cluster_name)
            job_id_on_pool_cluster = None
            if self._pool is not None:
                _, job_id_on_pool_cluster = (
                    await
                    managed_job_state.get_pool_submit_info_async(self._job_id))
            await asyncio.to_thread(managed_job_runtime.on_before_recovery,
                                    handle, self._backend, self._job_id,
                                    task_id, None, job_id_on_pool_cluster)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning('on_before_recovery hook failed before the '
                           'emergency teardown (continuing recovery): '
                           f'{common_utils.format_exception(e)}')

    async def _emergency_bookkeeping_job_group(self, error: Union[Exception,
                                                                  SystemExit],
                                               attempt: int,
                                               max_attempts: int) -> bool:
        """Group-shape pre-retry bookkeeping.

        Returns True to retry the job loop immediately (no backoff): the
        group is being cancelled or every member is terminal, so the resume
        logic owns completion. Returns False to proceed to the backoff.
        """
        # Policy: no per-member surgery — reconcile on re-entry instead,
        # exactly like a controller restart (_run_job_group's resume
        # classification judges each member from its own status; a member
        # whose cluster actually died fails its first monitor probe and
        # recovers normally). The considered alternative is generalizing
        # the single-task policy to all N live members: mark each
        # RECOVERING and tear its cluster down (symmetric reset). Rejected
        # as the default because the error is evidence about the
        # controller, not about any member — a reset's cost scales with N
        # while its justification does not — and because neither a
        # controller restart nor a real preemption of one member restarts
        # the group; an internal error should not be more destructive than
        # infrastructure failure. The symmetric reset is a two-line policy
        # flip here if experience disagrees.
        # The attempt is recorded as one job-level event (task_id None):
        # no member changes status, so there is no member transition to
        # hang it on, and one row per attempt is what alerting expects.
        # Each member's resume closes it from its own first answer
        # (_run_job_group reads it as the member's latest event).
        # TODO(ishan): once gang admission for job groups lands, a group
        # whose admission barrier is still open should take the symmetric
        # reset (tear down all, reset to PENDING): mid-startup there is no
        # progress to protect and startup is all-or-nothing.
        id_statuses = await managed_job_state.get_all_task_ids_statuses_async(
            self._job_id)
        statuses = [task_status for _, task_status in id_statuses]
        any_cancelling = any(
            task_status == managed_job_state.ManagedJobStatus.CANCELLING
            for task_status in statuses)
        # Guarded on every member having a row: a missing row must never
        # count toward "all terminal".
        all_terminal = (len(statuses) == len(self._dag.tasks) and all(
            task_status.is_terminal() for task_status in statuses))
        if any_cancelling or all_terminal:
            # Mirror the single-task fast path below: cancellation and
            # terminal completion are owned by the resume logic, so
            # retry the job loop immediately (no backoff) to let it
            # complete (re-raising CancelledError or finishing the
            # terminal tasks cleanly).
            logger.info(f'Job Group {self._job_id} is cancelling or terminal; '
                        'retrying the job loop to let it complete.')
            return True
        if not self._emergency_event_emitted:
            # Emit once per escaped error, so an outer-retry re-run does not
            # append a duplicate. The status is the group's: RUNNING if any
            # member runs, else the first member still in flight.
            group_status = next(
                (s for s in statuses
                 if s == managed_job_state.ManagedJobStatus.RUNNING),
                next((s for s in statuses if not s.is_terminal()),
                     managed_job_state.ManagedJobStatus.RUNNING))
            reason = (f'Unexpected controller error (emergency recovery '
                      f'attempt {attempt}/{max_attempts}); the job group\'s '
                      'members keep their status and their clusters and the '
                      'controller re-attaches to each after the backoff: ' +
                      common_utils.format_exception(error, use_bracket=True))
            await managed_job_state.add_job_event_async(
                self._job_id,
                None,
                group_status,
                reason,
                recovery_source=managed_job_state.RecoverySource.EMERGENCY)
            self._emergency_event_emitted = True
        logger.info(f'=== Emergency recovery: keeping job group {self._job_id} '
                    'as is ===')
        return False

    async def _emergency_bookkeeping_latest_task(self, error: Union[Exception,
                                                                    SystemExit],
                                                 attempt: int,
                                                 max_attempts: int) -> bool:
        """Single-job / chain-pipeline pre-retry bookkeeping.

        Exactly one task can be mid-flight in these shapes, so operate on
        the latest task, by its status:

        - RUNNING: keep the task RUNNING and leave its cluster alone. The
          error is evidence about the controller, not about the workload.
          The retry re-attaches to the cluster the way a controller restart
          does, and the monitor loop's own checks decide whether the job is
          still alive; it relaunches only when the cluster fails them. The
          emergency is still recorded on a job event (recovery_source=
          EMERGENCY) so alerting and metrics see the episode.
        - STARTING / RECOVERING (and any other non-terminal status): mark
          it RECOVERING (recovery_source=EMERGENCY) and tear its cluster
          down early. The task never reached RUNNING, or was already
          relaunching, so whatever is on the cluster cannot be trusted and
          the retry force-relaunches it; do not leave the doomed cluster
          running through a backoff of up to 30 minutes.
        - PENDING: untouched; the retry relaunches it fresh.

        Returns True to retry the job loop immediately (no backoff): the
        task is CANCELLING or terminal, so the resume logic owns completion.
        Returns False to proceed to the backoff.
        """
        # 2. Determine the latest task and its status. The latest task is
        # the only one that can be mid-flight for single jobs and chain
        # DAGs (job groups take the branch above).
        task_id, cur_status = (
            await
            managed_job_state.get_latest_task_id_status_async(self._job_id))
        if task_id is None:
            task_id = 0

        if cur_status == managed_job_state.ManagedJobStatus.PENDING:
            # The task never initialized (set_starting_async has not run).
            # Do not mark it RECOVERING — that would make the retry treat it
            # as a resume and skip initialization forever. Leave it PENDING;
            # the retry relaunches it fresh (is_resume=False). There is no
            # cluster to tear down yet. Fall through to the backoff so a
            # PENDING-phase error is bounded and paced like any episode.
            logger.info(f'Job {self._job_id} task {task_id} is PENDING; '
                        'relaunching fresh after the emergency backoff.')
        elif (cur_status in (managed_job_state.ManagedJobStatus.RUNNING,
                             managed_job_state.ManagedJobStatus.WINDING_DOWN)
              and attempt < max_attempts):
            # The job is running on its cluster. Keep it that way: tearing
            # the cluster down here would restart a healthy workload for
            # every controller-side error (a database outage, a bug in the
            # monitor loop), costing the job its progress since its last
            # checkpoint and its GPUs, and the relaunch can preempt other
            # jobs. The retry resumes the task as a controller restart would
            # (_run_one_task: a RUNNING task re-attaches without forced
            # recovery) and the monitor loop's job and cluster checks decide
            # whether a relaunch is needed.
            #
            # The last attempt of an episode takes the relaunch path below
            # instead: an error that recurs on every re-attach can be tied
            # to the cluster or handle the controller keeps re-reading, and
            # one relaunch is the only thing that can clear it before the
            # budget runs out and the job fails.
            if not self._emergency_event_emitted:
                reason = (
                    f'Unexpected controller error (emergency recovery '
                    f'attempt {attempt}/{max_attempts}); the job keeps '
                    'running on its cluster and the controller re-attaches '
                    'after the backoff: ' +
                    common_utils.format_exception(error, use_bracket=True))
                recorded = await (
                    managed_job_state.record_emergency_kept_running_async(
                        self._job_id, task_id, reason=reason))
                if not recorded:
                    # The task stopped running since we looked (cancelled,
                    # or finished by another writer). Those paths own the
                    # task now; retry the job loop immediately so the
                    # resume logic completes it.
                    logger.info(f'Job {self._job_id} task {task_id} is no '
                                'longer running; retrying the job loop to '
                                'let it complete.')
                    return True
                self._emergency_event_emitted = True
            logger.info(f'Job {self._job_id} task {task_id} is '
                        f'{cur_status.value}; keeping its cluster. The retry '
                        're-attaches and checks the job before deciding '
                        'whether to relaunch.')
        else:
            # Mark the latest task RECOVERING (recovery_source=EMERGENCY on
            # the event). Emit the event only once per escaped error, so an
            # outer-retry re-run does not append a duplicate.
            reason = (
                f'Unexpected controller error (emergency recovery attempt '
                f'{attempt}/{max_attempts}): ' +
                common_utils.format_exception(error, use_bracket=True))
            emit_event = not self._emergency_event_emitted
            applied = await managed_job_state.set_emergency_recovering_async(
                self._job_id,
                task_id,
                reason=reason,
                callback_func=managed_job_utils.event_callback_func(
                    job_id=self._job_id,
                    task_id=task_id,
                    task=self._dag.tasks[task_id]),
                emit_event=emit_event)
            if applied and emit_event:
                self._emergency_event_emitted = True
            if not applied:
                # The task is CANCELLING or already terminal — those paths
                # own the task now. Retry the job loop immediately (no
                # backoff): the resume logic completes the cancellation
                # (re-raising CancelledError) or finishes the terminal task
                # cleanly.
                logger.info(f'Job {self._job_id} task {task_id} is cancelling '
                            'or terminal; retrying the job loop to let it '
                            'complete.')
                return True

            # 3. Tear down the task's cluster now (best-effort) instead of
            # leaving it to the retry's forced recovery: the retry relaunches
            # a non-RUNNING task from scratch, so the cluster is doomed
            # anyway — don't leave it running (and billing) through a backoff
            # that can be up to 30 minutes. terminate_cluster is idempotent
            # and the retry's forced recovery runs the same cleanup again, so a
            # failure here only delays the teardown. Pool jobs keep their
            # shared cluster (no dedicated cluster to tear down) — the
            # retry's forced recovery cancels the stale pool submission and
            # runs the hook, so nothing to do here.
            task_name = self._dag.tasks[task_id].name
            if self._pool is None and task_name is not None:
                cluster_name = (
                    managed_job_utils.generate_managed_job_cluster_name(
                        task_name, self._job_id))
                # Give the runtime a chance to snapshot the run's logs before
                # we tear the cluster down.
                await self._emergency_before_teardown_hook(
                    task_id, cluster_name)
                try:
                    await self._cleanup_cluster(cluster_name)
                except Exception as cleanup_error:  # pylint: disable=broad-except
                    logger.warning(
                        'Best-effort cluster teardown before the emergency '
                        'backoff failed; the retry will clean up instead: '
                        f'{common_utils.format_exception(cleanup_error)}')
        return False

    async def _attempt_emergency_recovery(
            self, error: Union[Exception, SystemExit]) -> Optional[str]:
        """One round of the emergency-recovery bookkeeping.

        Sequence: spend one unit of the bounded retry budget (once per
        escaped error, memoized), free the launching slot, run the
        shape-specific bookkeeping (a RUNNING task keeps its status and its
        cluster and only records the emergency on a job event; a STARTING
        or RECOVERING task is marked RECOVERING with recovery_source=
        EMERGENCY and has its cluster torn down after a runtime log-capture
        hook; a PENDING task is left untouched so the retry relaunches it
        fresh), and reset any stuck launch-adjacent schedule state. Every
        step is idempotent so that the outer retry in
        _handle_unexpected_error can safely re-run the whole sequence after
        a transient failure without double-spending the budget or
        duplicating the emergency event.

        Returns None to retry managing the job in place, or a failure note
        to fail the job (budget exhausted).

        May raise on DB errors (handled by the caller's retry layer).
        """
        # 1. Spend one unit of the retry budget. The attempt number is
        # computed once per escaped error (memoized on self) and reused
        # across the outer-retry rounds: re-reading the budget each round
        # would re-read the just-incremented count and double-spend. The
        # count is written as an absolute value, so re-running this round
        # with the same attempt is idempotent.
        now = time.time()
        max_attempts = jobs_constants.EMERGENCY_RECOVERY_MAX_ATTEMPTS
        if self._emergency_attempt is None:
            count, last_at = (
                await managed_job_state.get_emergency_recovery_budget_async(
                    self._job_id))
            if (last_at is not None and now - last_at >
                    jobs_constants.EMERGENCY_RECOVERY_RESET_WINDOW_SECONDS):
                # The previous emergency was long ago; start a new episode.
                count = 0
            attempt = count + 1
            if attempt > max_attempts:
                logger.error(
                    'Emergency recovery budget exhausted for job '
                    f'{self._job_id} ({count}/{max_attempts} attempts used). '
                    'Failing the job.')
                return (f'(Emergency recovery was attempted {count} times; '
                        'giving up.)')
            self._emergency_attempt = attempt
        attempt = self._emergency_attempt
        await managed_job_state.record_emergency_recovery_attempt_async(
            self._job_id, attempt, now)

        # Free the launching slot for the whole backoff (see helper).
        await self._release_launch_slot()

        # 2./3. Shape-specific bookkeeping (see each helper's docstring).
        if self._dag.is_job_group():
            fast_retry = await self._emergency_bookkeeping_job_group(
                error, attempt, max_attempts)
        else:
            fast_retry = await self._emergency_bookkeeping_latest_task(
                error, attempt, max_attempts)
        if fast_retry:
            # Cancellation and terminal completion are owned by the resume
            # logic; retry the job loop immediately so it can complete
            # (re-raising CancelledError or finishing terminal tasks).
            await self.load_dag()
            return None

        # 4. If the error escaped mid-launch, the job may be stuck in a
        # launch-adjacent schedule state (LAUNCHING / ALIVE_WAITING /
        # ALIVE_BACKOFF); reset it to ALIVE so it neither holds launch
        # accounting nor blocks lower-priority jobs' scheduling during the
        # backoff. The retry re-enters LAUNCHING cleanly when it launches.
        await (managed_job_state.
               normalize_schedule_state_for_emergency_retry_async(self._job_id))

        # The retry must start from a freshly loaded DAG: the failed attempt
        # may have left the in-memory task objects mutated (see _load_dag).
        await self.load_dag()

        nominal_backoff = min(
            jobs_constants.EMERGENCY_RECOVERY_BACKOFF_BASE_SECONDS *
            2**(attempt - 1),
            jobs_constants.EMERGENCY_RECOVERY_BACKOFF_CAP_SECONDS)
        # Jitter +/-50% around the nominal backoff (so the average is still the
        # nominal value): a systemic incident tends to push many jobs into
        # emergency recovery at the same instant, and a deterministic backoff
        # would resynchronize their retries into DB-load waves. The retry's
        # bookkeeping is all DB writes, so spreading the waves matters most on
        # the shared DB in consolidation mode.
        self._emergency_backoff_seconds = nominal_backoff * random.uniform(
            0.5, 1.5)
        logger.info(
            f'Emergency recovery attempt {attempt}/{max_attempts} for job '
            f'{self._job_id}: retrying the job loop in '
            f'{self._emergency_backoff_seconds:.0f}s '
            f'(nominal {nominal_backoff:.0f}s, jittered +/-50%).')
        return None

    async def _update_failed_task_state(
            self, task_id: int,
            failure_type: managed_job_state.ManagedJobStatus,
            failure_reason: str):
        """Update the state of the failed task."""
        logger.info(f'Updating failed task state: task_id={task_id}, '
                    f'failure_type={failure_type}')
        await managed_job_state.set_failed_async(
            self._job_id,
            task_id=task_id,
            failure_type=failure_type,
            failure_reason=failure_reason,
            callback_func=managed_job_utils.event_callback_func(
                job_id=self._job_id,
                task_id=task_id,
                task=self._dag.tasks[task_id]))


class ControllerManager:
    """Main loop for a job controller process.

    Many jobs will be handled by this, each by a single JobController.
    """

    def __init__(self, controller_uuid: str) -> None:
        self._controller_uuid = controller_uuid
        # Global state for active jobs
        self.job_tasks: Dict[int, asyncio.Task] = {}
        self.starting: Set[int] = set()
        # Cost units of each job this process claimed whose job loop has not
        # finished; see _claimed_load. Must hold _job_tasks_lock when
        # accessing (JobController receives it as starting_lock).
        self.job_costs: Dict[int, int] = {}

        # Lock for synchronizing access to global state dictionary
        # Must always hold _job_tasks_lock when accessing the _starting_signal.
        self._job_tasks_lock = asyncio.Lock()
        # We signal whenever a job leaves the api server launching state. Feel
        # free to signal as much as you want to be safe from leaks (if you
        # do not signal enough there may be some jobs forever waiting to
        # launch).
        self._starting_signal = asyncio.Condition(lock=self._job_tasks_lock)

        # Store graceful cancel info per job, keyed by job_id.
        # Populated by cancel_job() and consumed by run_job().
        self._cancel_info: Dict[int, Tuple[bool, Optional[int]]] = {}
        self._cancel_info_lock = asyncio.Lock()

        # Jobs this process has cancelled for exceeding a deadline, so the
        # deadline loop does not cancel them again while they tear down.
        # Must hold _job_tasks_lock when accessing.
        self._deadline_cancelled: Set[int] = set()

        self._pid = os.getpid()
        self._pid_started_at = psutil.Process(self._pid).create_time()

    async def _cleanup(self,
                       job_id: int,
                       pool: Optional[str] = None,
                       graceful: bool = False,
                       graceful_timeout: Optional[int] = None,
                       fallback_dag: Optional['sky.Dag'] = None,
                       fallback_pool_submission: Tuple[Optional[str],
                                                       Optional[int]] = (None,
                                                                         None)):
        """Clean up the cluster(s) and storages.

        (1) Clean up the succeeded task(s)' ephemeral storage. The storage has
            to be cleaned up after the whole job is finished, as the tasks
            may share the same storage.
        (2) Clean up the cluster(s) that are not cleaned up yet, which can
            happen when the task failed or cancelled. At most one cluster
            should be left when reaching here, as we currently only support
            chain DAGs, and only one task is executed at a time.

        fallback_dag is used when the job's stored DAG YAML cannot be read
        (its record is gone), so the clusters it names are still torn down;
        fallback_pool_submission likewise stands in for the pool submission
        that record held. A pool submission that is unknown either way is
        reported as a cleanup failure rather than skipped.
        """
        record_gone = False
        # Cleanup the HA recovery script first as it is possible that some error
        # was raised when we construct the task object (e.g.,
        # sky.exceptions.ResourcesUnavailableError).
        await managed_job_state.remove_ha_recovery_script_async(job_id)

        def task_cleanup(task: 'sky.Task', job_id: int):
            assert task.name is not None, task
            error = None
            # Named by the except handler below, which also catches errors
            # raised before a pool job's worker is known.
            cluster_name: Optional[str] = None

            try:
                if task.metadata.get('batch_coordinator'):
                    # Batch coordinator tasks run inline on the controller
                    # — no separate cluster was provisioned, so skip
                    # cluster termination.
                    logger.info('Batch coordinator task — skipping cluster '
                                'termination.')
                elif pool is None:
                    cluster_name = (
                        managed_job_utils.generate_managed_job_cluster_name(
                            task.name, job_id))
                    managed_job_utils.terminate_cluster(
                        cluster_name,
                        graceful=graceful,
                        graceful_timeout=graceful_timeout)
                    status = core.status(cluster_names=[cluster_name],
                                         all_users=True)
                    assert (len(status) == 0 or
                            status[0]['status'] == sky.ClusterStatus.STOPPED), (
                                f'{cluster_name} is not down: {status}')
                    logger.info(f'{cluster_name} is down')
                else:
                    pool_cluster_name, job_id_on_pool_cluster = (
                        managed_job_state.get_pool_submit_info(job_id))
                    if record_gone and pool_cluster_name is None:
                        # The record that held the submission is gone; use
                        # the controller's copy, and never report a pool-side
                        # job we cannot find as cancelled.
                        pool_cluster_name, job_id_on_pool_cluster = (
                            fallback_pool_submission)
                        if pool_cluster_name is None:
                            raise RuntimeError(
                                f'The pool submission of job {job_id} is '
                                'unknown: its record is gone. A job may still '
                                f'be running on a worker of pool {pool!r}.')
                    if pool_cluster_name is not None:
                        cluster_name = pool_cluster_name
                        if job_id_on_pool_cluster is not None:
                            _cancel_pool_submission(cluster_name,
                                                    job_id_on_pool_cluster,
                                                    job_id)
            except Exception as e:  # pylint: disable=broad-except
                error = e
                logger.warning(
                    f'Failed to terminate cluster {cluster_name}: {e}')
                # we continue to try cleaning up whatever else we can.
            # Clean up Storages with persistent=False.
            # TODO(zhwu): this assumes the specific backend.
            backend = cloud_vm_ray_backend.CloudVmRayBackend()
            # Need to re-construct storage object in the controller process
            # because when SkyPilot API server machine sends the yaml config to
            # the controller machine, only storage metadata is sent, not the
            # storage object itself.
            # Only construct the storages that teardown_ephemeral_storage()
            # below will actually delete (persistent=False). Constructing a
            # persistent storage here is not just unnecessary, it is harmful:
            # construct() auto-creates missing buckets, so if the user deletes
            # their bucket right after the job finishes (`sky storage delete`),
            # this cleanup would silently re-create and leak it.
            # Each mount on its own: one that cannot be constructed must not
            # keep the others from being torn down.
            for storage in task.storage_mounts.values():
                if storage.persistent:
                    continue
                try:
                    storage.construct()
                except (exceptions.StorageSpecError,
                        exceptions.StorageError) as e:
                    logger.warning(
                        'Failed to construct storage object for teardown: '
                        f'{e}\nThis may happen because storage construction '
                        'already failed during launch, storage was deleted '
                        'externally, credentials expired/changed, or network '
                        'connectivity issues.')
            try:
                # Deleting again is safe: a store already removed is skipped.
                common_utils.retry(
                    backend.teardown_ephemeral_storage,
                    max_retries=_STORAGE_TEARDOWN_ATTEMPTS,
                    initial_backoff=_STORAGE_TEARDOWN_INITIAL_BACKOFF_SECONDS)(
                        task)
            except Exception as e:  # pylint: disable=broad-except
                error = e
                logger.warning(f'Failed to teardown ephemeral storage: {e}')
                # we continue to try cleaning up whatever else we can.

            # Clean up any files mounted from the local disk, such as two-hop
            # file mounts for non-consolidation mode.
            # For consolidation mode, the file_mounts are shared across
            # workloads and the lifecycle will be managed by API server.
            if not managed_job_utils.is_consolidation_mode():
                for file_mount in (task.file_mounts or {}).values():
                    try:
                        # Skip if we are using cloud storage as the source.
                        if data_utils.is_cloud_store_url(file_mount):
                            continue
                        path = os.path.expanduser(file_mount)
                        if os.path.isdir(path):
                            shutil.rmtree(path)
                        else:
                            os.remove(path)
                    except Exception as e:  # pylint: disable=broad-except
                        logger.warning(
                            f'Failed to clean up file mount {file_mount}: {e}')

            if error is not None:
                raise error

        try:
            dag = await asyncio.to_thread(_get_dag, job_id)
        except RuntimeError as e:
            # _get_dag raises RuntimeError when the stored YAML is gone,
            # e.g. the job's record was deleted while the controller ran.
            # The DAG the controller loaded at start still names the job's
            # clusters: tear those down rather than leak them. A transient
            # DB error is not a RuntimeError and is retried by the caller.
            if fallback_dag is None:
                raise
            logger.warning(f'Cannot reload the DAG of job {job_id} '
                           f'({common_utils.format_exception(e)}); cleaning '
                           'up with the DAG loaded at controller start.')
            dag = fallback_dag
            record_gone = True
        error = None
        for task in dag.tasks:
            # most things in this function are blocking
            try:
                await asyncio.to_thread(task_cleanup, task, job_id)
            except Exception as e:  # pylint: disable=broad-except
                error = e

        # Clean up API server access token if one was created for this job.
        def _cleanup_api_server_access_token(job_id: int):
            token_id = managed_job_state.get_api_access_token_id(job_id)
            if token_id is not None:
                global_user_state.delete_service_account_token(token_id)
                logger.info(f'Revoked API server access token for job {job_id}')

        try:
            await asyncio.to_thread(_cleanup_api_server_access_token, job_id)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning('Failed to revoke API server access token for '
                           f'job {job_id}: {e}')

        if error is not None:
            # we only raise the last error that occurred, but its fine to lose
            # some data here.
            raise error

    async def _download_log_from_cluster(
            self,
            controller: JobController,
            job_id: int,
            task_id: int,
            cluster_name: str,
            job_id_on_cluster: Optional[int] = None) -> None:
        """Download logs for a single task from its cluster.

        Looks up the cluster by name (without a workspace filter) and
        downloads logs via the controller's download_log_and_stream method.
        Skips gracefully if the cluster is not found.
        """
        found = await asyncio.to_thread(_download_logs_from_named_cluster,
                                        controller, task_id, cluster_name,
                                        job_id_on_cluster)
        if not found:
            logger.info(f'Cluster {cluster_name} not found for job {job_id}, '
                        f'task {task_id}. Skipping log download.')

    async def _download_logs_for_cancelled_job(self, controller: JobController,
                                               job_id: int, task_ids: List[int],
                                               dag: 'sky.Dag',
                                               pool: Optional[str]) -> None:
        """Download logs for a cancelled job before cleanup.

        This ensures that logs remain accessible after job cancellation,
        using the same code path as successful/failed jobs by calling the
        JobController's download_log_and_stream method.

        The download is best-effort - if a cluster is already down or
        unreachable, we skip gracefully. For job groups, multiple tasks
        may have been running simultaneously, so we download logs for all
        of them.

        Args:
            controller: The JobController instance for this job.
            job_id: The managed job ID.
            task_ids: The task IDs that were actively running (need log
                download). For single tasks and pipelines this is typically
                one ID; for job groups it can be multiple.
            dag: The DAG for the job (used to get task names for cluster
                name generation).
            pool: Optional pool name if using a pool.
        """
        logger.info(f'Downloading logs for cancelled job {job_id}, '
                    f'task_ids {task_ids}')

        if pool is not None:
            # Pool jobs are single-task; job groups don't support pools.
            cluster_name, job_id_on_pool_cluster = (
                await managed_job_state.get_pool_submit_info_async(job_id))

            if cluster_name is None:
                logger.info(f'No cluster found for job {job_id}. '
                            'Skipping log download.')
                return

            await self._download_log_from_cluster(controller, job_id,
                                                  task_ids[0], cluster_name,
                                                  job_id_on_pool_cluster)
            return

        # Non-pool path: download logs for each active task.
        for task_id in task_ids:
            try:
                task = dag.tasks[task_id]
                assert task.name is not None, task
                cluster_name = (
                    managed_job_utils.generate_managed_job_cluster_name(
                        task.name, job_id))
                await self._download_log_from_cluster(controller, job_id,
                                                      task_id, cluster_name)
            except Exception as e:  # pylint: disable=broad-except
                logger.warning(
                    f'Failed to download logs for job {job_id}, '
                    f'task {task_id}: {common_utils.format_exception(e)}')

    # Use context.contextual to enable per-job output redirection and env var
    # isolation.
    @context.contextual_async
    async def run_job_loop(self,
                           job_id: int,
                           log_file: str,
                           pool: Optional[str] = None):
        """Background task that runs the job loop."""
        ctx = context.get()
        assert ctx is not None, 'Context is not initialized'
        ctx.redirect_log(pathlib.Path(log_file))

        logger.info(f'Starting job loop for {job_id}')
        logger.info(f'  log_file={log_file}')
        logger.info(f'  pool={pool}')
        logger.info(f'From controller {self._controller_uuid}')
        logger.info(f'  pid={self._pid}')

        job_rank = None
        env_content = await asyncio.to_thread(
            file_content_utils.get_job_env_content, job_id)
        if env_content:
            try:
                env_vars = dotenv.dotenv_values(stream=io.StringIO(env_content))
                logger.info('Loading %d environment variables for job %s',
                            len(env_vars), job_id)
                if ctx is not None:
                    for key, value in env_vars.items():
                        if value is not None:
                            ctx.override_envs({key: value})
                            logger.debug('Set environment variable: %s=%s', key,
                                         value)

                    # Restore config file if needed
                    await asyncio.to_thread(
                        file_content_utils.restore_job_config_file, job_id)

                    await asyncio.to_thread(skypilot_config.reload_config)

                    # Set SKYPILOT_JOB_RANK from job_id_to_rank mapping if
                    # available
                    if ('SKYPILOT_JOB_ID_TO_RANK' in env_vars and
                            env_vars['SKYPILOT_JOB_ID_TO_RANK']):
                        try:
                            job_id_to_rank = (json.loads(
                                env_vars['SKYPILOT_JOB_ID_TO_RANK']))
                            logger.debug(
                                f'Loaded job_id_to_rank map: {job_id_to_rank}')
                            job_rank = job_id_to_rank.get(str(job_id))
                        except json.JSONDecodeError as e:
                            logger.warning(
                                'Failed to parse SKYPILOT_JOB_ID_TO_RANK for '
                                'job %s: %s', job_id, e)
                    else:
                        logger.debug(
                            'SKYPILOT_JOB_ID_TO_RANK not found in environment '
                            'variables')
                else:  # pragma: no cover - defensive
                    logger.error('Context is None, cannot set environment '
                                 'variables')
            except Exception as e:  # pylint: disable=broad-except
                logger.error(
                    'Failed to load environment variables for job %s: '
                    '%s', job_id, e)

        # Install a fresh per-job usage MessageCollection so the run id and
        # other identity fields reflect the per-job env we just loaded into
        # ``ctx``. Without this, in consolidation mode the controller
        # subprocess inherits a MessageCollection that was created at
        # module import time (when class-body decorators like
        # ``@usage_lib.messages.usage.update_runtime('provision')`` in
        # ``sky/backends/backend.py`` first accessed the proxy) and bound
        # the run id to whoever first spawned the controller; subsequent
        # JobController coroutines would all share that one MC instead of
        # their own per-job state. The override is scoped to this
        # coroutine's contextvars Context.
        usage_lib.install_fresh_messages_for_current_context()

        cancelling = False
        graceful, graceful_timeout = False, None
        controller: Optional[JobController] = None
        try:
            controller = JobController(job_id,
                                       self.starting,
                                       self._job_tasks_lock,
                                       self._starting_signal,
                                       pool,
                                       job_rank,
                                       job_costs=self.job_costs)
            await controller.load_dag()

            async with self._job_tasks_lock:
                if job_id in self.job_tasks:
                    logger.error(f'Job {job_id} already exists in job_tasks')
                    raise ValueError(f'Job {job_id} already exists')

                # Create the task and store it
                # This function should return instantly and run the job loop in
                # the background.
                task = asyncio.create_task(controller.run())
                self.job_tasks[job_id] = task
            await task
        except asyncio.CancelledError:
            logger.info(f'Job {job_id} was cancelled')

            async with self._cancel_info_lock:
                cancel_info = self._cancel_info.pop(job_id, None)
            if cancel_info is not None:
                graceful, graceful_timeout = cancel_info
                logger.debug(f'Job {job_id} graceful cancel: '
                             f'graceful={graceful}, timeout={graceful_timeout}')

            dag = await asyncio.to_thread(_get_dag, job_id)

            # Query all task statuses BEFORE set_cancelling_async changes
            # them. At this point, statuses accurately reflect which tasks
            # were actually started vs still pending.
            id_statuses = await (
                managed_job_state.get_all_task_ids_statuses_async(job_id))

            # The "latest" non-terminal task - needed for
            # set_cancelling_async callback and set_cancelled_async later.
            task_id, _ = (
                managed_job_state.get_latest_task_id_from_statuses(id_statuses))
            assert task_id is not None, job_id
            logger.info(f'Cancelling managed job, job_id: {job_id}, '
                        f'task_id: {task_id}')

            # Tasks that were actually started (have clusters with logs to
            # download). PENDING tasks never had a cluster; terminal tasks
            # already had logs downloaded via the normal path.
            # - Pipeline: only the currently-running task is active; later
            #   tasks are still PENDING.
            # - Job group: all tasks that haven't already finished are
            #   active (they run in parallel).
            active_task_ids = [
                tid for tid, status in id_statuses
                if not status.is_terminal() and
                status != managed_job_state.ManagedJobStatus.PENDING
            ]

            await managed_job_state.set_cancelling_async(
                job_id=job_id,
                callback_func=managed_job_utils.event_callback_func(
                    job_id=job_id, task_id=task_id, task=dag.tasks[task_id]))

            # Download logs before cleanup so they remain accessible after
            # cancellation. This is best-effort - if the cluster is already
            # down, we skip gracefully.
            if active_task_ids:
                try:
                    # A cancel can only land at an await point, all of which
                    # are after the controller is constructed.
                    assert controller is not None
                    await self._download_logs_for_cancelled_job(
                        controller, job_id, active_task_ids, dag, pool)
                except Exception as e:  # pylint: disable=broad-except
                    logger.warning(
                        f'Failed to download logs for cancelled job '
                        f'{job_id}: {common_utils.format_exception(e)}')

            cancelling = True
            raise
        except Exception as e:
            logger.error(f'Unexpected error in job loop for {job_id}: '
                         f'{common_utils.format_exception(e)}')
            raise
        finally:
            deadline = (time.monotonic() +
                        jobs_constants.JOB_FINALIZE_DB_RETRY_BUDGET_SECONDS)

            async def finalize_step(coro_fn):
                return await db_retries.with_db_retries_async(
                    coro_fn,
                    max_retries=None,
                    initial_backoff=jobs_constants.
                    JOB_FINALIZE_DB_RETRY_BACKOFF_BASE_SECONDS,
                    max_backoff=jobs_constants.
                    JOB_FINALIZE_DB_RETRY_BACKOFF_CAP_SECONDS,
                    deadline=deadline)

            try:
                fallback_dag = (controller.loaded_dag
                                if controller is not None else None)
                fallback_pool_submission = (controller.pool_submission
                                            if controller is not None else
                                            (None, None))
                await finalize_step(lambda _: self._cleanup(
                    job_id,
                    pool=pool,
                    graceful=graceful,
                    graceful_timeout=graceful_timeout,
                    fallback_dag=fallback_dag,
                    fallback_pool_submission=fallback_pool_submission))
                logger.info(f'Cluster of managed job {job_id} has been cleaned '
                            'up.')
            except Exception as e:  # pylint: disable=broad-except
                failure_reason = (
                    'Failed to clean up, resources may have leaked: '
                    f'{common_utils.format_exception(e)}. Please check '
                    'whether the job\'s cluster and storage still exist.')
                await finalize_step(
                    lambda _: managed_job_state.set_failed_async(
                        job_id,
                        task_id=None,
                        failure_type=managed_job_state.ManagedJobStatus.
                        FAILED_CONTROLLER,
                        failure_reason=failure_reason,
                        override_terminal=True))

            callback_func = None
            if cancelling:
                # Since it's set with cancelling
                assert task_id is not None, job_id
                callback_func = managed_job_utils.event_callback_func(
                    job_id=job_id, task_id=task_id, task=dag.tasks[task_id])
            # Write the final task status (CANCELLED if cancelling;
            # FAILED_CONTROLLER if the controller exited abnormally with the
            # job still non-terminal) and schedule_state=DONE in a single
            # transaction. If they were separate writes, dying between them
            # would strand the job terminal-but-not-DONE, and the recovery
            # machinery would relaunch a controller for it on every pass.
            await finalize_step(
                lambda _: managed_job_state.finalize_job_done_async(
                    job_id, cancelling=cancelling, callback_func=callback_func))

            async with self._job_tasks_lock:
                try:
                    # just in case we were cancelled or some other error
                    # occurred during launch
                    self.starting.remove(job_id)
                    # its fine if we notify again, better to wake someone up
                    # and have them go to sleep again, then have some stuck
                    # sleeping.
                    self._starting_signal.notify()
                except KeyError:
                    pass

            # Remove the job from the job_tasks dictionary.
            async with self._job_tasks_lock:
                if job_id in self.job_tasks:
                    del self.job_tasks[job_id]

    async def start_job(
        self,
        job_id: int,
        pool: Optional[str] = None,
    ):
        """Start a new job.

        Args:
            job_id: The ID of the job to start.
        """
        # Create log file path for job output redirection
        log_dir = runtime_utils.expanduser(
            jobs_constants.JOBS_CONTROLLER_LOGS_DIR)
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, f'{job_id}.log')

        logger.info(f'Starting job {job_id} with log_file={log_file}')

        cost_units = await self._claimed_cost_units(job_id, pool)
        async with self._job_tasks_lock:
            self.starting.add(job_id)
            self.job_costs[job_id] = cost_units
        task = await create_background_task(
            self.run_job_loop(job_id, log_file, pool))
        # Release the cost however the job loop ends, including when it fails
        # before the job is added to job_tasks.
        task.add_done_callback(lambda _: self.job_costs.pop(job_id, None))

        logger.info(f'Job {job_id} started successfully')

    async def cancel_job(self):
        """Cancel an existing job."""
        while True:
            # The signal directory may be on a network filesystem, where a
            # call can take seconds. Every call on it runs in a thread of its
            # own pool (see cancel_signal.in_thread), so it cannot stall the
            # jobs of this process and does not wait for their blocking calls.
            cancels = await cancel_signal.in_thread(
                os.listdir, jobs_constants.CONSOLIDATED_SIGNAL_PATH)
            for cancel in cancels:
                if not cancel.isdigit():
                    # Not a signal: other files live in this directory too.
                    continue
                async with self._job_tasks_lock:
                    job_id = int(cancel)
                    if job_id in self.job_tasks:
                        task = self.job_tasks[job_id]
                        content = await cancel_signal.in_thread(
                            cancel_signal.take, job_id)
                        if content is None:
                            # The signal is gone since the directory was
                            # listed.
                            continue
                        logger.info(f'Cancelling job {job_id}')

                        # Parse and store graceful cancel info before
                        # cancelling the task.
                        graceful, graceful_timeout = managed_job_utils.parse_job_cancel_file(  # pylint: disable=line-too-long
                            content)
                        async with self._cancel_info_lock:
                            self._cancel_info[job_id] = (graceful,
                                                         graceful_timeout)
                        task.cancel()
                        logger.info(f'Job {job_id} cancelled successfully')
            await asyncio.sleep(15)

    async def deadline_loop(self):
        """Cancel the jobs of this process that exceed a deadline.

        This is a loop of its own, not a check in the per-job monitor loop:
        a job's coroutine blocks inside the strategy executor's launch() and
        recover() for as long as they retry, which is exactly while
        job.wait_for_scheduling_timeout matters.

        Deadlines and clocks are read from the DB, so a process that adopts
        an overdue job after a restart cancels it on its first check.
        """
        logger.info(f'Starting deadline loop for pid {self._pid}...')
        while True:
            try:
                await self._check_deadlines(time.time())
            except Exception as e:  # pylint: disable=broad-except
                logger.error('Failed to check managed job deadlines: '
                             f'{common_utils.format_exception(e)}')
            await asyncio.sleep(_DEADLINE_CHECK_INTERVAL_SECONDS)

    async def _check_deadlines(self, now: float) -> None:
        """One pass of deadline_loop over the jobs this process runs."""
        async with self._job_tasks_lock:
            # Forget jobs that have left this process.
            self._deadline_cancelled &= set(self.job_tasks)
            job_ids = [
                job_id for job_id, task in self.job_tasks.items()
                if not task.done() and job_id not in self._deadline_cancelled
            ]
        if not job_ids:
            return
        rows_by_job = await (
            managed_job_state.get_unfinished_task_deadline_rows_async(job_ids))
        overdue: List[Tuple[float, int, int, _DeadlineBreach]] = []
        for job_id in job_ids:
            rows = rows_by_job.get(job_id)
            if not rows:
                continue
            try:
                if any(row['status'] ==
                       managed_job_state.ManagedJobStatus.CANCELLING
                       for row in rows):
                    # Already being cancelled (e.g. by the user).
                    continue
                for row in rows:
                    # Each task is held to its own deadlines; the first one
                    # that is exceeded cancels the whole job.
                    breach = _deadline_breach(row['specs'], row, now)
                    if breach is not None:
                        deadline = row['submitted_at'] + breach.limit_seconds
                        overdue.append(
                            (deadline, job_id, row['task_id'], breach))
                        break
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Failed to check the deadlines of job {job_id}: '
                             f'{common_utils.format_exception(e)}')
        # Earliest deadline first, then by job ID, so a job left for a later
        # check is ahead of any that become overdue after it.
        overdue.sort(key=lambda item: item[:2])
        cancelled = 0
        for i, (_, job_id, task_id, breach) in enumerate(overdue):
            if cancelled >= _DEADLINE_CANCELS_PER_CHECK:
                logger.info(f'{len(overdue) - i} overdue job(s) left for the '
                            'next deadline check.')
                break
            try:
                if await self._cancel_for_deadline(job_id, task_id, breach,
                                                   now):
                    cancelled += 1
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Failed to cancel job {job_id} for its deadline: '
                             f'{common_utils.format_exception(e)}')

    async def _cancel_for_deadline(self, job_id: int, task_id: int,
                                   breach: _DeadlineBreach, now: float) -> bool:
        """Cancel a job that exceeded a deadline, as cancel_job() would.

        The reason is recorded only if the deadline still holds in the DB
        (see set_deadline_exceeded_async), so a task that started after its
        row was read is not cancelled. A pending user cancel takes
        precedence, so its graceful settings apply.

        Returns:
            Whether the job was cancelled.
        """
        if not await self._can_cancel_for_deadline(job_id):
            return False
        reason = breach.reason
        logger.info(f'Cancelling job {job_id}: {reason}')
        # Recorded like a cancel request (see CancelRequestInfo), so the
        # queue's details column and the event log show why the job ended.
        event_reason = managed_job_utils.CancelRequestInfo(
            note=f'by the jobs controller: {reason}').event_reason()
        assert event_reason is not None
        recorded = await managed_job_state.set_deadline_exceeded_async(
            job_id,
            task_id,
            kind=breach.kind,
            limit_seconds=breach.limit_seconds,
            now=now,
            failure_reason=f'Cancelled: {reason}',
            event_reason=event_reason)
        if not recorded:
            logger.info(f'Job {job_id} started, finished or is being '
                        'cancelled; not cancelling it for its deadline.')
            return False
        async with self._job_tasks_lock:
            task = self.job_tasks.get(job_id)
            if task is None or task.done():
                return False
            async with self._cancel_info_lock:
                if job_id in self._cancel_info:
                    # A cancel signal arrived meanwhile and already cancelled
                    # the task.
                    return False
                if await cancel_signal.in_thread(_has_pending_cancel_signal,
                                                 job_id):
                    # A user cancel arrived while the reason was recorded.
                    # cancel_job() holds _job_tasks_lock while it applies a
                    # signal, so it cannot be halfway through one here.
                    logger.info(f'Job {job_id} has a pending cancel request; '
                                'leaving it to that request.')
                    return False
                # A deadline is a hard limit: not graceful.
                self._cancel_info[job_id] = (False, None)
            task.cancel()
            self._deadline_cancelled.add(job_id)
            return True

    async def _can_cancel_for_deadline(self, job_id: int) -> bool:
        """Whether the job runs here and no cancel is applied or pending."""
        async with self._job_tasks_lock:
            task = self.job_tasks.get(job_id)
            if task is None or task.done():
                return False
            async with self._cancel_info_lock:
                if job_id in self._cancel_info:
                    return False
            if await cancel_signal.in_thread(_has_pending_cancel_signal,
                                             job_id):
                logger.debug(f'Job {job_id} has a pending cancel request; not '
                             'cancelling it for its deadline.')
                return False
            return True

    async def _claimed_cost_units(self, job_id: int,
                                  pool: Optional[str]) -> int:
        """The cost units a job counts for from the moment it is claimed.

        A job claimed again, for example after a controller restart, may
        already have its cluster up. It counts at that cluster's cost at once,
        rather than in full until it resumes, so this process keeps claiming
        while its jobs come back. Any other job counts in full until a launch
        brings its cluster up (JobController._update_cost_units). Pool jobs
        always count in full.
        """
        full = controller_utils.JOB_COST_UNITS
        if pool is not None or not managed_job_runtime.is_registered():
            return full
        try:
            task_name = await managed_job_state.get_launched_task_name_async(
                job_id)
            if task_name is None:
                return full
            cluster_name = managed_job_utils.generate_managed_job_cluster_name(
                task_name, job_id)
            return await asyncio.to_thread(_cluster_cost_units, cluster_name)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to get the cost of claimed job {job_id}: '
                           f'{common_utils.format_exception(e)}')
            return full

    def _claimed_load(self) -> Tuple[int, int]:
        """The (jobs, cost units) this process holds against its job cap.

        Caller must hold _job_tasks_lock. Counts every job this process claimed,
        including one claimed but not added to job_tasks yet (its loop reads
        its env file and loads its DAG first). A job whose task is done is not
        counted while its loop cleans up.
        """
        jobs = units = 0
        for job_id in self.job_costs.keys() | self.job_tasks.keys():
            task = self.job_tasks.get(job_id)
            if task is not None and task.done():
                continue
            jobs += 1
            units += self.job_costs.get(job_id, controller_utils.JOB_COST_UNITS)
        return jobs, units

    async def monitor_loop(self):
        """Monitor the job loop."""
        logger.info(f'Starting monitor loop for pid {self._pid}...')
        pid_str = str(self._pid)

        while True:
            async with self._job_tasks_lock:
                running_jobs, running_units = self._claimed_load()

            async with self._job_tasks_lock:
                starting_count = len(self.starting)

            # Report per-process metrics.
            if metrics_lib.METRICS_ENABLED:
                metrics_lib.SKY_MANAGED_JOBS_CONTROLLER_STARTING_COUNT.labels(
                    pid=pid_str).set(starting_count)
                metrics_lib.SKY_MANAGED_JOBS_CONTROLLER_RUNNING_COUNT.labels(
                    pid=pid_str).set(running_jobs)
                metrics_lib.SKY_MANAGED_JOBS_CONTROLLER_COST_UNITS.labels(
                    pid=pid_str).set(running_units)
                metrics_lib.SKY_MANAGED_JOBS_LIMIT_LAUNCHES_PER_WORKER.labels(
                    pid=pid_str).set(controller_utils.LAUNCHES_PER_WORKER)

            if starting_count >= controller_utils.LAUNCHES_PER_WORKER:
                # launching a job takes around 1 minute, so lets wait half that
                # time
                await asyncio.sleep(30)
                continue

            # Normally, 200 jobs can run on each controller. But if we have a
            # ton of controllers, we need to limit the number of jobs that can
            # run on each controller, to achieve a total of 2000 jobs across all
            # controllers. That share is counted in cost units, so cheaper jobs
            # can run more of them, up to 200 jobs on this controller.
            max_jobs = min(controller_utils.MAX_JOBS_PER_WORKER,
                           (controller_utils.MAX_TOTAL_RUNNING_JOBS //
                            controller_utils.get_number_of_jobs_controllers()))
            max_units = max_jobs * controller_utils.JOB_COST_UNITS

            if metrics_lib.METRICS_ENABLED:
                metrics_lib.SKY_MANAGED_JOBS_CONTROLLER_MAX_JOBS.labels(
                    pid=pid_str).set(max_jobs)
                metrics_lib.SKY_MANAGED_JOBS_CONTROLLER_MAX_COST_UNITS.labels(
                    pid=pid_str).set(max_units)

            # Claim while under the cap, whatever the next job costs: the claim
            # order stays strictly by priority, and the cap is exceeded by
            # less than one full job.
            if (running_jobs >= controller_utils.MAX_JOBS_PER_WORKER or
                    running_units >= max_units):
                logger.info('Too many jobs running, waiting for 60 seconds')
                await asyncio.sleep(60)
                continue

            # Check if there are any jobs that are waiting to launch
            try:
                waiting_job = await managed_job_state.get_waiting_job_async(
                    pid=self._pid,
                    pid_started_at=self._pid_started_at,
                    max_launching_jobs_per_user=(
                        managed_job_utils.get_max_launching_jobs_per_user()))
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Failed to get waiting job: {e}')
                await asyncio.sleep(5)
                continue

            if waiting_job is None:
                logger.info('No waiting job, waiting for 10 seconds')
                await asyncio.sleep(10)
                continue

            logger.info(f'Claiming job {waiting_job["job_id"]}')
            job_id = waiting_job['job_id']
            pool = waiting_job.get('pool', None)

            if await cancel_signal.in_thread(cancel_signal.exists, job_id):
                status = await managed_job_state.get_status_async(job_id)
                if status == managed_job_state.ManagedJobStatus.PENDING:
                    logger.info(f'Job {job_id} cancelled')
                    await cancel_signal.in_thread(cancel_signal.remove, job_id)
                    await managed_job_state.set_cancelling_async(
                        job_id=job_id,
                        callback_func=managed_job_utils.event_callback_func(
                            job_id=job_id, task_id=None, task=None))
                    await managed_job_state.set_cancelled_async(
                        job_id=job_id,
                        callback_func=managed_job_utils.event_callback_func(
                            job_id=job_id, task_id=None, task=None))
                    continue

            await self.start_job(job_id, pool)


async def main(controller_uuid: str):
    logger.info(f'Starting controller {controller_uuid}')

    context_utils.hijack_sys_attrs()

    plugins.load_plugins(
        plugins.ExtensionContext(context=plugins.PluginContext.CONTROLLER))

    # Before any job context: read the server's own setting, not a job's
    # submission-time config snapshot.
    managed_job_utils.record_controller_event_callback_policy()

    controller = ControllerManager(controller_uuid)

    # Will happen multiple times, who cares though
    os.makedirs(jobs_constants.CONSOLIDATED_SIGNAL_PATH, exist_ok=True)

    # Increase number of files we can open
    soft = None
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        logger.info(f'Current rlimits for NOFILE: soft={soft}, hard={hard}')
        logger.info(f'Increasing soft limit to {hard}')
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except OSError as e:
        logger.warning(f'Failed to increase number of files we can open: {e}\n'
                       f'Current soft limit: {soft}, hard limit: {hard}')

    # Will loop forever, do it in the background
    cancel_job_task = asyncio.create_task(controller.cancel_job())
    monitor_loop_task = asyncio.create_task(controller.monitor_loop())
    deadline_loop_task = asyncio.create_task(controller.deadline_loop())
    # Run the garbage collector in a dedicated daemon thread to avoid affecting
    # the main event loop.
    gc_thread = threading.Thread(target=log_gc.elect_for_log_gc, daemon=True)
    gc_thread.start()
    try:
        await asyncio.gather(cancel_job_task, monitor_loop_task,
                             deadline_loop_task)
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Controller server crashed: {e}')
        sys.exit(1)


if __name__ == '__main__':
    # This file is launched as `python -u -m sky.jobs.controller <uuid>`, so
    # runpy executes this module a second time under the name `__main__`,
    # in addition to the normal import as `sky.jobs.controller`. That means
    # every class and module-level function defined above (JobController,
    # etc.) exists as two distinct objects in this process: the `__main__`
    # copy and the imported-module copy. If we called the local `main()`
    # here, everything it constructs would resolve against the `__main__`
    # copy, so `mock.patch('sky.jobs.controller.JobController...')`,
    # `isinstance`, and `pickle` would silently operate on the wrong class.
    # Delegate to the imported module instead, so the process has a single
    # identity for these classes. The import must stay local to this
    # block -- at module scope it would be a self-import of this very file.
    from sky.jobs import controller as _controller
    asyncio.run(_controller.main(sys.argv[1]))
