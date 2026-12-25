"""Strategies to handle launching/recovery/termination of managed job clusters.

In the YAML file, the user can specify the strategy to use for managed jobs.

resources:
    job_recovery: EAGER_NEXT_REGION
"""
import asyncio
import concurrent.futures
import contextlib
import logging
import os
import re
import time
import traceback
import typing
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Tuple

from sky import backends
from sky import dag as dag_lib
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.backends import backend_utils
from sky.client import sdk
from sky.jobs import file_content_utils
from sky.jobs import runtime as managed_job_runtime
from sky.jobs import scheduler
from sky.jobs import state
from sky.jobs import utils as managed_job_utils
from sky.metrics import utils as metrics_utils
from sky.provision import observation as provision_observation
from sky.serve import serve_utils
from sky.server import common as server_common
from sky.server import constants as server_constants
from sky.server.requests import request_names
from sky.server.requests import requests as requests_lib
from sky.skylet import constants
from sky.skylet import job_lib
from sky.usage import usage_lib
from sky.utils import common_utils
from sky.utils import context_utils
from sky.utils import controller_utils
from sky.utils import dag_utils
from sky.utils import env_options
from sky.utils import instance_links as instance_links_utils
from sky.utils import registry
from sky.utils import status_lib
from sky.utils import ux_utils

if typing.TYPE_CHECKING:
    from sky import resources
    from sky import task as task_lib

logger = sky_logging.init_logger(__name__)

# Launch failures before the launch asks for resources. These fail the job with
# FAILED_PRECHECKS when raise_on_failure is True; recovery fails the job only on
# TERMINAL_PRECHECK_FAILURES and retries the rest.
PRECHECK_FAILURES = (
    exceptions.InvalidClusterNameError,
    exceptions.NoCloudAccessError,
    exceptions.ResourcesMismatchError,
    exceptions.StorageSpecError,
    exceptions.StorageError,
    exceptions.VolumeNotReadyError,
    exceptions.QueueNotAllowedError,
)

# The precheck failures that fail the job even when raise_on_failure is False,
# as in recovery: the task spec or the user's access is wrong, so no retry
# will succeed. Recovery keeps retrying the others, which can clear on their
# own (a failed upload, expired cloud credentials, a volume not ready yet).
TERMINAL_PRECHECK_FAILURES = (
    exceptions.InvalidClusterNameError,
    exceptions.ResourcesMismatchError,
    exceptions.StorageSpecError,
    exceptions.QueueNotAllowedError,
)

# Waiting time for job from INIT/PENDING to RUNNING
# 10 * JOB_STARTED_STATUS_CHECK_GAP_SECONDS = 10 * 5 = 50 seconds
MAX_JOB_CHECKING_RETRY = 10

# Minutes to job cluster autodown. This should be significantly larger than
# managed_job_utils.JOB_STATUS_CHECK_GAP_SECONDS, to avoid tearing down the
# cluster before its status can be updated by the job controller.
_AUTODOWN_MINUTES = 10


def keep_minutes_after_error(task: 'task_lib.Task') -> int:
    """Minutes to keep a failed task's cluster alive (0 = terminate now).

    Reads ``job.keep_minutes_after_error`` from the task's ``job:`` section.
    The value is validated at submission (see ``Task.validate_job``); an
    invalid value here (e.g. from a job submitted by an older client) is
    treated as unset rather than failing the job at cleanup time.
    """
    keep_minutes = task.job.get('keep_minutes_after_error')
    if (isinstance(keep_minutes, bool) or not isinstance(keep_minutes, int) or
            keep_minutes < 0):
        if keep_minutes is not None:
            logger.warning(
                'Ignoring invalid job.keep_minutes_after_error '
                f'{keep_minutes!r}; terminating the cluster immediately.')
        return 0
    return keep_minutes


def autodown_minutes(task: 'task_lib.Task') -> int:
    """Idle autodown minutes for a cluster kept after a failure.

    Clusters launch with the plain ``_AUTODOWN_MINUTES`` leak guard.
    Only once a task has failed and its cluster is kept for the
    ``job.keep_minutes_after_error`` debugging window does the
    controller extend the idle autodown to this value: the cluster
    goes idle as soon as the job exits, so the plain base window
    would autodown it mid-window. Adding the retention keeps the
    fallback bounded (retention + base window) if the controller
    dies during the window. Extending at launch instead would also
    keep a successful job-group member's cluster idling (and billing)
    until the group cleanup, long past the base window.
    """
    return _AUTODOWN_MINUTES + keep_minutes_after_error(task)


# Substrings (case-insensitive) that identify an out-of-memory failure in a
# launch/setup exception message. The Kubernetes command runner enriches exec
# failures with the pod's termination reason (see
# kubernetes_utils.diagnose_terminated_pod), so 'OOMKilled' reliably appears
# here when a managed-job pod is OOM-killed during cluster/runtime setup.
_OOM_FAILURE_SIGNATURES = ('oomkilled', 'out of memory', 'out-of-memory')


def _is_oom_failure(exception: Exception) -> bool:
    """Whether `exception` indicates an out-of-memory pod termination."""
    message = common_utils.format_exception(exception)
    # The container's own output follows the marker; it is the workload's
    # text, not a termination reason.
    message = message.split(constants.CONTAINER_OUTPUT_MARKER, 1)[0].lower()
    return any(sig in message for sig in _OOM_FAILURE_SIGNATURES)


ENV_VARS_TO_CLEAR = [
    skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
    constants.USER_ID_ENV_VAR,
    constants.USER_ENV_VAR,
    env_options.Options.SHOW_DEBUG_INFO.env_key,
    # If this is set, get_server_url() returns a non-local URL and
    # api_start refuses to start a local server. Always start local here.
    constants.SKY_API_SERVER_URL_ENV_VAR,
    # If this is set, api_start refuses to start a local server even when the
    # server URL is local (check_local_api_server_enabled_or_raise). The
    # controller always needs to start a local server here, so clear it too.
    env_options.Options.DISABLE_LOCAL_API_SERVER.env_key,
]

# Interval to poll the status of the underlying sky.launch request while
# streaming its logs, to detect that the request has been parked (WAITING).
_LAUNCH_REQUEST_STATUS_POLL_SECONDS = 30
# Poll backoff bounds while the job is parked waiting for its launch request
# to resume. The launch request resumes and completes on the API server
# independently of this poll, so the poll interval only affects how quickly
# the job re-acquires a launch slot and proceeds to job submission.
_PARKED_POLL_INITIAL_BACKOFF_SECONDS = 15
_PARKED_POLL_MAX_BACKOFF_FACTOR = 8
# Consecutive polls where a parked request is not found before concluding it
# is gone (a single empty response can be transient, e.g. the API server is
# briefly unreachable or mid-restart).
_PARKED_POLL_MAX_CONSECUTIVE_MISSING = 3
# Consecutive failed polls of a parked request before giving up on waiting
# for it (e.g. the API server is persistently unreachable). Unlike
# _PARKED_POLL_MAX_CONSECUTIVE_MISSING, this does NOT fall back to a fresh
# launch attempt - see _wait_for_parked_request.
_PARKED_POLL_MAX_CONSECUTIVE_ERRORS = 8

# Request statuses considered "still live" on the API server. Used to decide,
# on reattach, whether a carried stream that already failed can be replaced
# with a fresh one (request still live) or whether the request's outcome is
# already decided (request terminal or unknown) - see _launch's reattach
# path.
_LIVE_REQUEST_STATUS_VALUES = frozenset(
    s.value for s in requests_lib.RequestStatus.active_statuses())

# Name of the inner sky.launch requests in the API server's request table.
_LAUNCH_REQUEST_NAME = (server_constants.REQUEST_NAME_PREFIX +
                        request_names.RequestName.CLUSTER_LAUNCH.value)
# Tries at looking up the live launch requests for a cluster before a launch
# attempt gives up on this round (see _find_live_launch_request). The lookup
# runs right when the API server may be restarting or overloaded, so a single
# failure is common and says little.
_LIVE_LAUNCH_LOOKUP_ATTEMPTS = 4
_LIVE_LAUNCH_LOOKUP_INITIAL_BACKOFF_SECONDS = 5
# A re-attached launch request that is still live gets a new log stream when
# its stream fails, at once. A stream that fails within this long counts as a
# quick failure; after this many quick failures in a row (e.g. while the API
# server replicas restart) the attempt backs off instead of reopening.
_QUICK_STREAM_FAILURE_SECONDS = 60
_MAX_QUICK_STREAM_FAILURES = 3

# The blocking sync-SDK log stream of each inner launch request runs in a
# worker thread. Deliberately NOT asyncio.to_thread's default executor: a
# parked job keeps its stream attached across the park (the blocking stream
# cannot be interrupted from outside, and does not need to be), so the number
# of concurrent stream threads is bounded by the number of jobs with an
# in-flight launch request (up to MAX_JOBS_PER_WORKER per controller
# process), not by LAUNCHES_PER_WORKER - more than enough to exhaust the
# small default executor and stall every other to_thread call in the
# controller. The small headroom covers a vanished request's dying stream
# briefly overlapping its replacement.
_LAUNCH_STREAM_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=controller_utils.MAX_JOBS_PER_WORKER + 8,
    thread_name_prefix='launch-request-stream')

# Kinds for the launch-retry paths that carry no exception to classify. Spelled
# without a colon so they are exempt from the metric's open-family cap.
_KIND_RESOURCES_UNAVAILABLE = 'resources_unavailable'
_KIND_SPOT_PRICE_ABOVE_CAP = 'spot_price_above_cap'
_KIND_INFRA_UNREACHABLE = 'infra_unreachable'
_KIND_JOB_SUBMIT_FAILED = 'job_submit_failed'
_KIND_POOL_NO_CLUSTER = 'pool_no_cluster'
_KIND_LAUNCH_LOOKUP_FAILED = 'launch_lookup_failed'
_KIND_LAUNCH_STREAM_FAILED = 'launch_stream_failed'

# Why _wait_until_job_starts_on_cluster gave up. Without these the whole
# family is one opaque bucket: the loop swallows three different exceptions
# and leaves two non-exception ways out, and by the time the caller sees None
# they are indistinguishable.
#
# A reason is the whole suffix, separator included, because the separator is
# what decides how the metric treats it: the cap reads any colon as "open
# family". These three are fixed at compile time, so they join with '_' and
# cost nothing from a budget meant for names that can actually grow; the
# exception-derived reasons join with ':' because they are open and should be
# capped. Keeping the separator in the value is what stops the caller
# reintroducing a colon by concatenating, which is how it was got wrong once.
#
# So the composed codes are, exactly:
#   launch_retry:job_submit_failed_cluster_preempted
#   launch_retry:job_submit_failed_status_transient
#   launch_retry:job_submit_failed_checks_exhausted
#   launch_retry:job_submit_failed:<kind>     e.g. ...:kubernetes:ApiException
_SUBMIT_CLUSTER_PREEMPTED = '_cluster_preempted'
_SUBMIT_STATUS_TRANSIENT = '_status_transient'
_SUBMIT_CHECKS_EXHAUSTED = '_checks_exhausted'

# job_events.code values. The retry prefix keeps the kinds in one namespace so
# an inventory can select them with a single LIKE. The kind may itself contain
# a colon (`kubernetes:ApiException`), so recover it by splitting once, not by
# taking the last field.
_CODE_LAUNCH_RETRY_PREFIX = 'launch_retry:'
_CODE_LAUNCH_PARKED = 'launch_parked'

# A leading token shaped like an exception class, in the message of a bare
# Exception. See _error_kind for why this is parsed and why it is this narrow.
_OPAQUE_CLASS = re.compile(r'^([A-Z][A-Za-z0-9_]*(?:Error|Exception)):')


def _error_kind(e: BaseException) -> str:
    """A bounded, structural name for an error out of the launch path.

    Not `type(e).__name__`: most errors here were raised on the API server and
    rebuilt by `exceptions.deserialize_exception`, which only resolves names
    from `builtins` and `sky/exceptions.py`. Anything else arrives either
    wrapped in `CloudError` (a Kubernetes ApiException, say) or as a bare
    `Exception`, so the plain class name collapses whole families together.
    """
    if isinstance(e, exceptions.CloudError):
        # wrap_exception kept the original class name in error_type.
        return f'{e.cloud_provider}:{e.error_type}'
    if type(e) is Exception:  # pylint: disable=unidiomatic-typecheck
        # Two different things arrive as a bare Exception and they are not
        # distinguishable: deserialize_exception's fallback, which prefixes
        # the message with the original class name, and a plain
        # `raise Exception(msg)`, whose message is untouched. Requiring a
        # class-shaped token keeps the second from minting label values like
        # 'Unauthorized' out of an arbitrary error string.
        match = _OPAQUE_CLASS.match(str(e))
        return f'opaque:{match.group(1)}' if match else 'opaque:unparsed'
    return type(e).__name__


def _consume_task_exception(task: 'asyncio.Future') -> None:
    """Consume a finished task's exception to avoid asyncio warnings."""
    if task.cancelled():
        return
    exc = task.exception()
    if isinstance(exc, Exception):
        logger.debug('Abandoned launch request stream task failed: '
                     f'{common_utils.format_exception(exc)}')


class _LaunchRequestParked(Exception):
    """The underlying launch request was parked to wait for a condition.

    Raised while supervising the inner sky.launch request when the request is
    set to WAITING by the API server, i.e. the launch is waiting on some
    external condition (e.g. a cluster lock held by another operation) and has
    yielded its executor worker. We mirror that at the job scheduling layer:
    exit the scheduled_launch context so the job releases its launch slot
    instead of holding it for the entire wait.

    Notably, this must not tear down the partially provisioned cluster: a
    parked launch keeps any resources it already has and will reuse them on
    resume.
    """

    def __init__(self, request_id: str, status_msg: Optional[str]):
        super().__init__(status_msg or 'Launch request is waiting to resume.')
        self.request_id = request_id
        self.status_msg = status_msg


class _LaunchLookupFailed(Exception):
    """Could not find out whether a launch request is live for the cluster.

    Not knowing is not the same as "none is live": launching now could put a
    second launch beside a live one, and tearing the cluster down would cancel
    it. The launch attempt backs off and looks again instead.
    """


class _LaunchStreamFailing(Exception):
    """A live launch request's log stream keeps failing.

    The request is fine (the server reports it live), but each new stream of
    it fails quickly, e.g. while the API server replicas restart. Reopening
    at once would keep loading the API server, so the launch attempt backs off
    and re-attaches later instead.
    """


class StrategyExecutor:
    """Handle the launching, recovery and termination of managed job clusters"""

    RETRY_INIT_GAP_SECONDS = 60
    # How long _launch keeps retrying while every attempt fails only because
    # the infra cannot be reached.
    UNREACHABLE_INFRA_TIMEOUT_SECONDS = 60 * 60

    def __init__(
        self,
        cluster_name: Optional[str],
        backend: 'backends.Backend',
        task: 'task_lib.Task',
        max_restarts_on_errors: int,
        job_id: int,
        task_id: int,
        pool: Optional[str],
        starting: Set[int],
        starting_lock: asyncio.Lock,
        starting_signal: asyncio.Condition,
        recover_on_exit_codes: Optional[List[int]] = None,
        file_mounts_blob_id: Optional[str] = None,
    ) -> None:
        """Initialize the strategy executor.

        Args:
            cluster_name: The name of the cluster.
            backend: The backend to use. Only CloudVMRayBackend is supported.
            task: The task to execute.
            max_restarts_on_errors: Maximum number of restarts on errors.
            job_id: The ID of the job.
            task_id: The ID of the task.
            starting: Set of job IDs that are currently starting.
            starting_lock: Lock to synchronize starting jobs.
            starting_signal: Condition to signal when a job can start.
            recover_on_exit_codes: List of exit codes that should trigger
                recovery regardless of max_restarts_on_errors limit.
            file_mounts_blob_id: If set, the content-addressed blob id
                associated with this job's uploaded file mounts. It is
                forwarded to the inner ``sdk.launch`` so that whichever API
                server process executes the launch can resolve the blob to
                its own extraction cache (critical when that process runs on
                a different host from the one that received the upload).
        """
        assert isinstance(backend, backends.CloudVmRayBackend), (
            'Only CloudVMRayBackend is supported.')
        self.dag = dag_lib.Dag()
        self.dag.add(task)
        # For jobs submitted to a pool, the cluster name might change after each
        # recovery. Initially this is set to an empty string to indicate that no
        # cluster is assigned yet, and in `_launch`, it will be set to one of
        # the cluster names in the pool.
        self.cluster_name = cluster_name
        self.backend = backend
        self.max_restarts_on_errors = max_restarts_on_errors
        self.recover_on_exit_codes = recover_on_exit_codes or []
        self.job_id = job_id
        self.task_id = task_id
        self.pool = pool
        self.restart_cnt_on_failure = 0
        self.runtime_restart_cnt_on_failure = 0
        self.job_id_on_pool_cluster: Optional[int] = None
        self.starting = starting
        self.starting_lock = starting_lock
        self.starting_signal = starting_signal
        self.file_mounts_blob_id = file_mounts_blob_id

    def set_strategy_config(self, config: dict) -> None:
        """Handle strategy-specific config from the job_recovery dict.

        Override in subclasses to accept custom parameters registered
        by plugins. Unknown keys are logged as warnings by default.

        Args:
            config: Remaining key-value pairs from the job_recovery dict
                after common keys (strategy, max_restarts_on_errors,
                recover_on_exit_codes) have been removed.
        """
        if config:
            logger.debug('Unused job_recovery config keys for strategy '
                         f'{type(self).__name__}: {list(config.keys())}')

    def extra_launch_context(self) -> Dict[str, Any]:
        """Return strategy-specific context for the launch pipeline.

        The returned dict is merged into ``_extra_launch_context``
        passed through ``sdk.launch()`` to the provisioner's
        ``template_override()``.
        """
        return {}

    def _observation_context(self) -> Dict[str, Any]:
        """Route provisioning-time runtime observations to this task."""
        target = state.provisioning_observation_target(self.job_id,
                                                       self.task_id)
        return {provision_observation.LAUNCH_CONTEXT_KEY: target}

    def task_specs(self) -> Dict[str, Any]:
        """Return strategy-specific keys for the persisted task specs.

        Merged into the ``specs`` dict written by
        ``set_starting_async()``. Must not collide with base spec keys.
        """
        return {}

    async def on_resume(self, cluster_name: str) -> None:  # pylint: disable=unused-argument
        """Called before monitoring an already-launched task on resume.

        Subclasses use this to rehydrate state from persisted handles.
        """
        self.runtime_restart_cnt_on_failure = (
            await state.get_runtime_user_restarts_async(self.job_id,
                                                        self.task_id))

    async def monitor_task(  # pylint: disable=unused-argument
        self,
        *,
        task_id: int,
        task: 'task_lib.Task',
        cluster_name: str,
        job_id_on_pool_cluster: Optional[int] = None,
        callback_func: Optional[Callable[..., Any]] = None,
        cleanup_cluster_on_success: bool = True,
        force_transit_to_recovering: bool = False,
        on_recovery: Optional[Callable[[], Coroutine[Any, Any, None]]] = None,
        emergency_reattach: bool = False,
    ) -> Optional[bool]:
        """Strategy-owned monitoring loop override.

        ``emergency_reattach``: the task kept its cluster through an
        emergency and its latest job event is EMERGENCY-sourced. A strategy
        that owns the loop must close that episode the way
        ``JobController._monitor_one_task`` does: call
        ``state.record_emergency_reattached_async`` once, on the first
        status poll the job answers with a non-terminal status.

        # TODO(kevin): The default monitor (JobController._monitor_one_task)
        # bakes in cluster-level detection logic (skylet polling, cluster
        # status refresh, ExternalFailureSource). If we refactor detection
        # into pluggable strategy methods (e.g. check_status() returning a
        # uniform result), the controller could own a single generic loop
        # and this override would be unnecessary.

        Contract for implementations: if the strategy owns the loop and
        invokes ``on_recovery`` (JobGroups pass their networking refresh
        here), it must handle ``exceptions.ClusterSetUpError`` from it the
        way ``JobController._monitor_one_task`` does: mark the task
        FAILED_SETUP with the exception message and return False. Letting
        it escape gets swallowed into the group's monitor results with no
        terminal state set for the task.

        A strategy that checks the network before each poll should call
        ``sky.jobs.controller.check_network_connection()`` rather than
        ``backend_utils.async_check_network_connection()``: it shares one
        check across every monitor loop in the controller process, where the
        latter sends one request per job per poll.

        Returns:
            None: fall back to OSS default monitor.
            True: task succeeded (strategy handled monitoring).
            False: task failed (strategy handled monitoring).
        """
        return None

    @classmethod
    def make(
        cls,
        cluster_name: Optional[str],
        backend: 'backends.Backend',
        task: 'task_lib.Task',
        job_id: int,
        task_id: int,
        pool: Optional[str],
        starting: Set[int],
        starting_lock: asyncio.Lock,
        starting_signal: asyncio.Condition,
        file_mounts_blob_id: Optional[str] = None,
    ) -> 'StrategyExecutor':
        """Create a strategy from a task."""

        # TODO(cooperc): Consider defaulting to FAILOVER if using k8s with a
        # single context, since there are not multiple clouds/regions to
        # failover through.
        resource_list = list(task.resources)
        # Copy to avoid mutating the original resources' job_recovery
        # dict, which would cause issues if make() is called more than
        # once on the same task.
        job_recovery = resource_list[0].job_recovery
        if isinstance(job_recovery, dict):
            job_recovery = dict(job_recovery)
        for resource in resource_list:
            if resource.job_recovery != job_recovery:
                raise ValueError(
                    'The job recovery strategy should be the same for all '
                    'resources.')
        # Remove the job_recovery field from the resources, as the strategy
        # will be handled by the strategy class.
        new_resources_list = [r.copy(job_recovery=None) for r in resource_list]
        # set the new_task_resources to be the same type (list or set) as the
        # original task.resources
        task.set_resources(type(task.resources)(new_resources_list))
        if isinstance(job_recovery, dict):
            name = job_recovery.pop(
                'strategy', registry.JOBS_RECOVERY_STRATEGY_REGISTRY.default)
            assert name is None or isinstance(name, str), (
                name, 'The job recovery strategy name must be a string or None')
            job_recovery_name: Optional[str] = name
            max_restarts_on_errors = job_recovery.pop('max_restarts_on_errors',
                                                      0)
            recover_exit_codes = job_recovery.pop('recover_on_exit_codes', None)
            # Normalize single integer to list
            recover_on_exit_codes: Optional[List[int]] = None
            if isinstance(recover_exit_codes, int):
                recover_on_exit_codes = [recover_exit_codes]
            elif isinstance(recover_exit_codes, list):
                recover_on_exit_codes = [
                    int(code) for code in recover_exit_codes
                ]
        else:
            job_recovery_name = job_recovery
            max_restarts_on_errors = 0
            recover_on_exit_codes = None
        # Remaining keys in the dict are strategy-specific config,
        # passed to the executor via set_strategy_config().
        strategy_config = dict(job_recovery) if isinstance(job_recovery,
                                                           dict) else {}

        job_recovery_strategy = (registry.JOBS_RECOVERY_STRATEGY_REGISTRY.
                                 from_str(job_recovery_name))
        assert job_recovery_strategy is not None, job_recovery_name
        executor = job_recovery_strategy(cluster_name, backend, task,
                                         max_restarts_on_errors, job_id,
                                         task_id, pool, starting, starting_lock,
                                         starting_signal, recover_on_exit_codes,
                                         file_mounts_blob_id)
        executor.set_strategy_config(strategy_config)
        return executor

    async def launch(self) -> float:
        """Launch the cluster for the first time.

        It can fail if resource is not available. Need to check the cluster
        status, after calling.

        Returns: The job's submit timestamp, on success (otherwise, an
            exception is raised).

        Raises: Please refer to the docstring of self._launch().
        """

        job_submit_at = await self._launch(max_retry=None)
        assert job_submit_at is not None
        return job_submit_at

    async def reattach_launch(self, recovery: bool) -> Optional[float]:
        """Re-attach to a launch request left live by a previous controller.

        For a task that was STARTING or RECOVERING when the previous
        controller process stopped: its launch request may still be live on
        the API server (running, or parked waiting to resume). Re-attaching
        to it avoids tearing the cluster down and launching it again.

        Args:
            recovery: Whether the task was RECOVERING rather than STARTING,
                i.e. which of the two to restore it to if the request parks.

        Returns:
            The job's submit timestamp if a live launch request was found and
            the job started on its cluster. None if there is no live launch
            request, or if it did not bring the job up; this never submits a
            new launch request, and the caller then recovers the task as it
            would without one.

        Raises:
            exceptions.ProvisionPrechecksError: if a starting task's launch
                was refused by every candidate's config.
        """
        if self.pool is not None:
            return None
        # Checked here too, so that a task with nothing to re-attach to does
        # not wait for a launch slot just to find that out.
        try:
            if await self._find_live_launch_request() is None:
                return None
        except Exception as e:  # pylint: disable=broad-except
            # Not knowing is not "none is live": the launch loop below keeps
            # looking, backing off, until a lookup succeeds.
            logger.warning('Failed to look up a live launch request for '
                           f'cluster {self.cluster_name}: '
                           f'{common_utils.format_exception(e)}')
        # max_retry=None: with reattach_only, the loop ends once no launch
        # request is live (a failed attempt with none left live tears the
        # cluster down first), so each retry adopts another live one.
        # narrowed: a recovering task's live request may be a narrowed
        # recovery step's; a starting task's is the full first launch.
        return await self._launch(max_retry=None,
                                  raise_on_failure=False,
                                  recovery=recovery,
                                  reattach_only=True,
                                  narrowed=recovery)

    async def resume_launch(self, recovery: bool) -> Optional[float]:
        """Continue the launch a resumed task was in, instead of recovering it.

        For a task that was STARTING or RECOVERING when the previous
        controller process stopped (or an emergency retry interrupted it).
        Recovering it would tear the cluster down first, in case a job was
        half-submitted to it, and launch again. That is not needed while the
        task's launch request is still live: re-attach to it
        (reattach_launch).

        Args:
            recovery: Whether the task was RECOVERING rather than STARTING.

        Returns:
            The job's submit timestamp, or None if no launch request is live;
            the caller then recovers the task as usual.
        """
        if self.pool is not None:
            return None
        job_submit_at = await self.reattach_launch(recovery)
        if job_submit_at is not None:
            logger.info('Re-attached to the live launch request of cluster '
                        f'{self.cluster_name}.')
        return job_submit_at

    async def recover(self) -> float:
        """Relaunch the cluster after failure and wait until job starts.

        When recover() is called the cluster should be in STOPPED status (i.e.
        partially down).

        Returns: The timestamp job started.
        """
        raise NotImplementedError

    async def _try_cancel_jobs(self):
        if self.cluster_name is None:
            return
        handle = await asyncio.to_thread(
            global_user_state.get_handle_from_cluster_name, self.cluster_name)
        if handle is None or self.pool is not None:
            return
        try:
            usage_lib.messages.usage.set_internal()
            # Note that `sky.cancel()` may not go through for a variety of
            # reasons:
            # (1) head node is preempted; or
            # (2) somehow user programs escape the cancel codepath's kill.
            # The latter is silent and is a TODO.
            #
            # For the former, an exception will be thrown, in which case we
            # fallback to terminate_cluster() in the except block below. This
            # is because in the event of recovery on the same set of remaining
            # worker nodes, we don't want to leave some old job processes
            # running.
            # TODO(zhwu): This is non-ideal and we should figure out another way
            # to reliably cancel those processes and not have to down the
            # remaining nodes first.
            #
            # In the case where the worker node is preempted, the `sky.cancel()`
            # should be functional with the `_try_cancel_if_cluster_is_init`
            # flag, i.e. it sends the cancel signal to the head node, which will
            # then kill the user process on remaining worker nodes.
            # Only cancel the corresponding job for pool.
            if self.pool is None:
                request_id = await asyncio.to_thread(
                    sdk.cancel,
                    cluster_name=self.cluster_name,
                    all=True,
                    _try_cancel_if_cluster_is_init=True,
                )
            else:
                request_id = await asyncio.to_thread(
                    sdk.cancel,
                    cluster_name=self.cluster_name,
                    job_ids=[self.job_id_on_pool_cluster],
                    _try_cancel_if_cluster_is_init=True,
                )
            logger.debug(f'sdk.cancel request ID: {request_id}')
            await asyncio.to_thread(
                sdk.get,
                request_id,
            )
        except Exception as e:  # pylint: disable=broad-except
            logger.info('Failed to cancel the job on the cluster. The cluster '
                        'might be already down or the head node is preempted.'
                        '\n  Detailed exception: '
                        f'{common_utils.format_exception(e)}\n'
                        'Terminating the cluster explicitly to ensure no '
                        'remaining job process interferes with recovery.')
            await asyncio.to_thread(self._cleanup_cluster)

    async def _wait_until_job_starts_on_cluster(
            self) -> Tuple[Optional[float], Optional[str]]:
        """Wait for MAX_JOB_CHECKING_RETRY times until job starts on the cluster

        Returns:
            (timestamp, reason). The timestamp of when the job is submitted,
            or None if it failed to submit -- in which case reason says why
            the last attempt gave up, so the caller can attribute the retry
            rather than record an opaque failure.
        """
        assert self.cluster_name is not None
        status = None
        reason: Optional[str] = None
        job_checking_retry_cnt = 0
        while job_checking_retry_cnt < MAX_JOB_CHECKING_RETRY:
            # Avoid the infinite loop, if any bug happens.
            job_checking_retry_cnt += 1
            runtime_status = None
            handle = None
            try:
                if managed_job_runtime.is_registered():
                    handle = await asyncio.to_thread(
                        global_user_state.get_handle_from_cluster_name,
                        self.cluster_name)
                    runtime_status = await asyncio.to_thread(
                        managed_job_runtime.get_job_status, handle,
                        self.cluster_name)
            except Exception as e:  # pylint: disable=broad-except
                reason = f':{_error_kind(e)}'
                logger.info('Unexpected exception during fetching job status: '
                            f'{common_utils.format_exception(e)}')
                continue
            # A submitted runtime job can requeue or finish before launch
            # returns. Its owner determines whether submission succeeded.
            if runtime_status is None:
                try:
                    cluster_status, _ = (await asyncio.to_thread(
                        backend_utils.refresh_cluster_status_handle,
                        self.cluster_name,
                        force_refresh_statuses=set(status_lib.ClusterStatus)))
                except Exception as e:  # pylint: disable=broad-except
                    # If any unexpected error happens, retry the job checking
                    # loop.
                    # TODO(zhwu): log the unexpected error to usage collection
                    # for future debugging.
                    reason = f':{_error_kind(e)}'
                    logger.info(f'Unexpected exception: {e}\nFailed to get the '
                                'refresh the cluster status. Retrying.')
                    continue
                if cluster_status not in (
                        status_lib.ClusterStatus.UP,
                        status_lib.ClusterStatus.AUTOSTOPPING):
                    # The cluster can be preempted before the job is
                    # launched.
                    # Break to let the retry launch kick in.
                    logger.info('The cluster is preempted before the job '
                                'is submitted.')
                    # TODO(zhwu): we should recover the preemption with the
                    # recovery strategy instead of the current while loop.
                    reason = _SUBMIT_CLUSTER_PREEMPTED
                    break
            try:
                if runtime_status is not None:
                    status, transient_error_reason = runtime_status
                else:
                    status, transient_error_reason = (
                        await managed_job_utils.get_job_status(
                            self.backend,
                            self.cluster_name,
                            job_id=self.job_id_on_pool_cluster,
                            handle=handle,
                            runtime_checked=True))
            except Exception as e:  # pylint: disable=broad-except
                transient_error_reason = common_utils.format_exception(e)
                # If any unexpected error happens, retry the job checking
                # loop.
                # Note: the CommandError is already handled in the
                # get_job_status, so it should not happen here.
                # TODO(zhwu): log the unexpected error to usage collection
                # for future debugging.
                reason = f':{_error_kind(e)}'
                logger.info('Unexpected exception during fetching job status: '
                            f'{common_utils.format_exception(e)}')
                continue
            if transient_error_reason is not None:
                reason = _SUBMIT_STATUS_TRANSIENT
                logger.info('Transient error when fetching the job status: '
                            f'{transient_error_reason}')
                continue
            # This poll came back clean, so an anomaly from an earlier one is
            # history rather than why the wait ends. Without this, a blip on
            # the first poll would be reported for a wait that actually timed
            # out with the job sitting in INIT.
            reason = None

            # Check the job status until it is not in initialized status
            if status is not None and status > job_lib.JobStatus.INIT:
                if managed_job_runtime.is_registered():
                    runtime_submitted_at = await asyncio.to_thread(
                        managed_job_runtime.get_job_submitted_at, handle,
                        self.cluster_name)
                    if runtime_submitted_at is not None:
                        return runtime_submitted_at, None
                try:
                    job_submitted_at = await asyncio.to_thread(
                        managed_job_utils.get_job_timestamp,
                        self.backend,
                        self.cluster_name,
                        self.job_id_on_pool_cluster,
                        get_end_time=False)
                    return job_submitted_at, None
                except Exception as e:  # pylint: disable=broad-except
                    # If we failed to get the job timestamp, we will retry
                    # job checking loop.
                    reason = f':{_error_kind(e)}'
                    logger.info(f'Unexpected Exception: {e}\nFailed to get '
                                'the job start timestamp. Retrying.')
                    continue
            # Wait for the job to be started
            await asyncio.sleep(
                managed_job_utils.JOB_STARTED_STATUS_CHECK_GAP_SECONDS)
        # Ran out of checks without any attempt saying why: distinct from the
        # reasons above, and from a NULL, which means a path was missed.
        return None, reason or _SUBMIT_CHECKS_EXHAUSTED

    def _cleanup_cluster(self) -> None:
        if self.cluster_name is None:
            return
        if self.pool is None:
            managed_job_utils.terminate_cluster(self.cluster_name)

    async def _refresh_priority_from_persisted_dag(self) -> None:
        """Re-read the persisted job DAG and apply any updated priority.

        A managed job's priority can be changed out of band after submission
        by rewriting the persisted DAG. The controller otherwise caches the
        DAG in memory for its lifetime, so without this refresh a recovery
        would relaunch at the original priority. Only the priority (and its
        optional priority class) is re-read here; the rest of the in-memory
        task — envs, file mounts, name — is preserved.
        """
        try:
            content = await asyncio.to_thread(
                file_content_utils.get_job_dag_content, self.job_id)
            if content is None:
                return
            fresh_dag = dag_utils.load_dag_from_yaml_str(content)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                f'Failed to re-read persisted DAG for job {self.job_id}; '
                f'keeping current priority: {e}')
            return
        if self.task_id >= len(fresh_dag.tasks) or not self.dag.tasks:
            return
        fresh_resources = list(fresh_dag.tasks[self.task_id].resources)
        if not fresh_resources:
            return
        # Priority is uniform across a task's resources; take the first.
        new_priority = fresh_resources[0].priority
        new_priority_class = fresh_resources[0].priority_class
        task = self.dag.tasks[0]
        changed = False
        new_resources = []
        for r in task.resources:
            if (r.priority != new_priority or
                    r.priority_class != new_priority_class):
                r = r.copy(priority=new_priority,
                           priority_class=new_priority_class)
                changed = True
            new_resources.append(r)
        if changed:
            # task.resources may be a list or a set; rebuild with the original
            # container type so the semantics are preserved (mirrors
            # Task.set_resources_override).
            task.set_resources(type(task.resources)(new_resources))
            logger.info(
                f'Refreshed priority for job {self.job_id} to {new_priority} '
                f'(priority_class={new_priority_class}) from persisted DAG.')

    async def _cancel_launch_request(self, request_id: str) -> None:
        """Cancel an inner launch/exec request of this job."""
        try:
            req = await asyncio.to_thread(sdk.api_cancel, request_id)
        except Exception as e:  # pylint: disable=broad-except
            # If we can't even submit the cancel (e.g. the API server is
            # unreachable), there is nothing more we can do here. This must
            # not raise: callers - notably the asyncio.CancelledError
            # handler in _launch - rely on this being best-effort, so that
            # an unrelated failure here does not replace the in-flight
            # cancellation.
            logger.error(f'Failed to cancel the request: {e}')
            return
        logger.debug(f'sdk.api_cancel request ID: {req}')
        try:
            await asyncio.to_thread(sdk.get, req)
        except Exception as e:  # pylint: disable=broad-except
            # we must still propagate the cancellation
            logger.error(f'Failed to cancel the request: {e}')

    async def _get_request_payload(self, request_id: str) -> Optional[Any]:
        """Fetch the status and status_msg of a request.

        Returns:
            The request payload (with status and status_msg fields), or None
            if the request is unknown to the API server.

        Raises:
            Exception: If the API server could not be reached.
        """
        request_payloads = await asyncio.to_thread(
            sdk.api_status,
            request_ids=[request_id],
            fields=['status', 'status_msg'])
        if not request_payloads:
            return None
        return request_payloads[0]

    async def _list_live_launch_requests(self) -> List[Any]:
        """List the live launch requests for this task's cluster, oldest first.

        Cluster names are unique per managed job task, so a live launch
        request for the cluster belongs to this task.

        Returns:
            The payloads (request_id, status, status_msg, created_at) of the
            PENDING, WAITING or RUNNING launch requests for the cluster.

        Raises:
            Exception: If the API server could not be reached.
        """
        assert self.cluster_name is not None
        request_payloads = await asyncio.to_thread(
            sdk.api_status,
            cluster_name=self.cluster_name,
            fields=[
                'request_id',
                'name',
                'cluster_name',
                'status',
                'status_msg',
                'created_at',
            ])

        def is_live_launch(payload: Any) -> bool:
            return (payload.name == _LAUNCH_REQUEST_NAME and
                    payload.cluster_name == self.cluster_name and
                    payload.status in _LIVE_REQUEST_STATUS_VALUES)

        return sorted(filter(is_live_launch, request_payloads),
                      key=lambda p: (p.created_at, p.request_id))

    async def _cancel_duplicate_launch_requests(
            self, kept: Any, live_requests: List[Any]) -> None:
        """Cancel the cluster's other live launch requests, best-effort.

        Only one launch request may run the task on the cluster; any other
        would run it again. The others are cancelled only while the kept
        request is parked or queued: such a request is run again if the API
        server process holding it goes away. A RUNNING request, by contrast,
        may be a leftover of an API server process that just died, which the
        server fails a little later; while the kept request is RUNNING, the
        others stay as its fallback. RUNNING duplicates are skipped for the
        same reason, and because right after an API server restart they are
        mostly parked requests being run again, which park again shortly.

        Callers check again on their next poll, which also retries a cancel
        that failed (e.g. timed out while the API server is overloaded).
        """
        if kept.status == requests_lib.RequestStatus.RUNNING.value:
            return
        for live_request in live_requests:
            if (live_request.request_id == kept.request_id or
                    live_request.status
                    == requests_lib.RequestStatus.RUNNING.value):
                continue
            logger.info(f'Cancelling launch request {live_request.request_id}'
                        f': launch request {kept.request_id} is also live for '
                        f'cluster {self.cluster_name}.')
            await self._cancel_launch_request(live_request.request_id)

    async def _find_live_launch_request(self) -> Optional[Any]:
        """Find a live launch request for this task's cluster, if any.

        A launch request outlives the controller process that submitted it:
        if the controller restarts while the request is parked (WAITING) or
        still running, the request carries on on the API server, but its id
        was only held in the old process's memory. Looking it up by cluster
        name lets the new controller re-attach to it instead of submitting a
        second launch beside it.

        Looking the request up, rather than persisting its id, leaves no
        window between sdk.launch returning and the id being written.

        If several launch requests are live (e.g. left by an older controller
        that launched again), the oldest, i.e. the original, is kept: it is
        the one that has waited longest for resources. Its status is not a
        better guide: right after an API server restart, the requests that
        were parked are run again and show RUNNING for a moment, and a
        RUNNING request may also be a leftover of a server process that died,
        which the server fails a little later. The others are cancelled as
        described in _cancel_duplicate_launch_requests.

        The lookup is retried a few times: it runs when the API server may be
        restarting or overloaded.

        Returns:
            The payload (request_id, status, status_msg) of the live launch
            request, or None if there is none.

        Raises:
            Exception: If the API server could not be reached.
        """
        live_requests = await self._retry_lookup(
            self._list_live_launch_requests,
            f'the live launch requests for cluster {self.cluster_name}')
        if not live_requests:
            return None
        kept = live_requests[0]
        logger.info(f'Found live launch request {kept.request_id} '
                    f'({kept.status}) for cluster {self.cluster_name}.')
        await self._cancel_duplicate_launch_requests(kept, live_requests)
        return kept

    async def _retry_lookup(self, lookup: Callable[[], Coroutine[Any, Any,
                                                                 Any]],
                            what: str) -> Any:
        """Run a request lookup, retrying a few times if it fails.

        Lookups here run when the API server may be restarting or
        overloaded, so a single failure is common and says little.

        Raises:
            Exception: The last failure, if every try failed.
        """
        backoff = common_utils.Backoff(
            _LIVE_LAUNCH_LOOKUP_INITIAL_BACKOFF_SECONDS)
        attempt = 0
        while True:
            attempt += 1
            try:
                return await lookup()
            except Exception as e:  # pylint: disable=broad-except
                if attempt >= _LIVE_LAUNCH_LOOKUP_ATTEMPTS:
                    raise
                logger.info(f'Failed to look up {what}; retrying: '
                            f'{common_utils.format_exception(e)}')
                await asyncio.sleep(backoff.current_backoff())

    async def _settle_failed_stream(self, request_id: str,
                                    stream_error: Exception) -> bool:
        """Decide what a launch request's failed log stream means.

        The stream can fail without the request failing: e.g. on a 502 or a
        connection error while the API server restarts. Treating that as a
        failed launch would cancel the request and tear the cluster down.
        Only the request's own status, as the server reports it, decides.

        Returns:
            True if the request is still live: re-attach with a new stream.
            False if it has succeeded.

        Raises:
            Exception: The request's own error if it failed (or was
                cancelled), or `stream_error` if the server does not know the
                request.
            _LaunchLookupFailed: If the request's status could not be read.
        """
        try:
            request_payload = await self._retry_lookup(
                lambda: self._get_request_payload(request_id),
                f'the status of launch request {request_id}')
        except Exception as e:
            raise _LaunchLookupFailed(common_utils.format_exception(e)) from e
        if request_payload is None:
            raise stream_error
        if request_payload.status in _LIVE_REQUEST_STATUS_VALUES:
            logger.info(f'Lost the log stream of launch request {request_id} '
                        f'({common_utils.format_exception(stream_error)}), '
                        f'which is still {request_payload.status}: '
                        're-attaching.')
            return True
        if request_payload.status == requests_lib.RequestStatus.SUCCEEDED.value:
            # Launched. Its result is not needed, so do not fetch it: that is
            # one more call, which can fail on a transient error (sdk.get does
            # not retry) and would be taken for the launch failing.
            return False
        # Failed or cancelled: its own error decides. This raises it.
        await asyncio.to_thread(
            sdk.get, typing.cast(server_common.RequestId, request_id))
        return False

    async def _other_launch_is_live(self) -> bool:
        """Whether a launch request is still live for this task's cluster.

        Asked after a launch attempt failed: a live launch request then owns
        the cluster (e.g. a duplicate kept as the fallback of a RUNNING
        request that turned out to be a leftover of a dead server process),
        and the next attempt adopts it instead of tearing the cluster down.
        The lookup is retried like the others (see _retry_lookup). Only if it
        keeps failing is the answer False, i.e. the cluster is torn down as it
        would be without this check.
        """
        if self.pool is not None:
            return False
        try:
            live_requests = await self._retry_lookup(
                self._list_live_launch_requests,
                f'the live launch requests for cluster {self.cluster_name}')
        except Exception as e:  # pylint: disable=broad-except
            logger.info('Failed to look up the live launch requests for '
                        f'cluster {self.cluster_name}: '
                        f'{common_utils.format_exception(e)}')
            return False
        if not live_requests:
            return False
        logger.info(f'Launch request {live_requests[0].request_id} is still '
                    f'live for cluster {self.cluster_name}; not tearing the '
                    'cluster down.')
        return True

    async def _cancel_remaining_launch_requests(
            self, launched_request_id: str) -> None:
        """Cancel live launch requests left for the cluster after a launch.

        Once a launch request has launched the cluster and run the task, any
        other live launch request for the cluster would run the task again.
        These are duplicates that were RUNNING, or whose cancel failed, while
        this job waited. Best-effort.
        """
        try:
            live_requests = await self._list_live_launch_requests()
        except Exception as e:  # pylint: disable=broad-except
            logger.warning('Failed to look up the live launch requests for '
                           f'cluster {self.cluster_name}: '
                           f'{common_utils.format_exception(e)}')
            return
        for live_request in live_requests:
            if live_request.request_id == launched_request_id:
                continue
            logger.info(f'Cancelling launch request {live_request.request_id}'
                        f': launch request {launched_request_id} already '
                        f'launched cluster {self.cluster_name}.')
            await self._cancel_launch_request(live_request.request_id)

    def _start_stream_task(self, request_id: str) -> 'asyncio.Future':
        """Start awaiting the inner launch request in a worker thread.

        Streams the launch request's logs into this controller's per-job log,
        relaying the encoded rich-status payloads so that `sky jobs launch` /
        `sky jobs logs` can re-render the provisioning spinner, matching the
        `sky launch` experience (see
        :func:`sky.utils.rich_utils.decode_rich_status`).

        The returned future completes with the request's result, or raises
        the request's own exception. Transient stream interruptions (e.g. an
        API server rolling restart or a connection reset) are retried
        transparently inside the SDK (see
        :func:`sky.server.rest.retry_transient_errors`).

        Uses context_utils.to_thread_with_executor (not
        loop.run_in_executor/asyncio.to_thread directly) so that the worker
        thread inherits a copy of this coroutine's contextvars context - in
        particular, the per-job log/stdout redirection is contextvars-based,
        and without it the request's log stream would bypass this job's log
        file and land in the shared controller log.
        """

        # A plain wrapper (rather than passing sdk.stream_and_get directly)
        # sidesteps a ParamSpec/@typing.overload interaction that mypy
        # cannot resolve through to_thread_with_executor.
        def _stream_and_get() -> Any:
            return sdk.stream_and_get(typing.cast(server_common.RequestId,
                                                  request_id),
                                      relay_rich_status=True)

        return context_utils.to_thread_with_executor(_LAUNCH_STREAM_EXECUTOR,
                                                     _stream_and_get)

    async def _await_launch_request(self, request_id: str,
                                    stream_task: 'asyncio.Future') -> None:
        """Wait for the inner launch request, detecting if it parks.

        While waiting on the request's log stream (started by
        _start_stream_task), periodically poll the request's status: if the
        API server has parked the request as WAITING (the request yielded its
        executor worker to wait for some external condition, e.g. a cluster
        lock), raise _LaunchRequestParked so that the caller can
        release this job's launch slot for the duration of the wait.

        The stream task is deliberately left running when parking: the
        blocking sync stream cannot be interrupted from outside, and it does
        not need to be - the caller carries it across the park and re-awaits
        it on resume. The server keeps the stream open (with heartbeats)
        while the request is WAITING, so the same stream picks up where it
        left off, with no reconnect and no replayed log lines.

        Raises:
            _LaunchRequestParked: The request was parked as WAITING.
            Exception: Any exception raised by the launch request itself.
        """
        while True:
            done, _ = await asyncio.wait(
                {stream_task}, timeout=_LAUNCH_REQUEST_STATUS_POLL_SECONDS)
            if done:
                # Surface the exception of the request, if any.
                stream_task.result()
                return
            try:
                request_payload = await self._get_request_payload(request_id)
            except Exception as e:  # pylint: disable=broad-except
                # Tolerate transient failures of the status poll - the
                # stream is still the authoritative wait.
                logger.debug('Failed to poll the status of launch '
                             f'request {request_id}: {e}')
                continue
            if request_payload is None:
                # Request unknown to the server. Keep waiting on the
                # stream, which will fail or complete on its own.
                continue
            if (request_payload.status ==
                    requests_lib.RequestStatus.WAITING.value):
                raise _LaunchRequestParked(request_id,
                                           request_payload.status_msg)

    async def _wait_for_parked_request(self, request_id: str) -> Optional[str]:
        """Wait until a parked launch request is no longer WAITING.

        The request resumes (and continues provisioning) on the API server on
        its own once the condition it is waiting for is met; this poll only
        determines when this job should re-acquire a launch slot and
        re-attach to the request.

        Each poll lists the cluster's live launch requests, so it also
        cancels any other launch request for the cluster (see
        _cancel_duplicate_launch_requests), and retries a cancel that failed
        on an earlier poll.

        Cancellation is handled by the caller (_launch), which cancels the
        outstanding parked request on asyncio.CancelledError.

        Returns:
            The request id to re-attach to, or None if the request has
            genuinely vanished from the API server (e.g. lost across a
            server restart), in which case a fresh launch attempt should be
            made.

        Raises:
            Exception: If the status poll persistently fails (e.g. the API
                server is unreachable, as opposed to reachable-but-unaware-
                of-the-request). This is deliberately NOT treated the same
                as "vanished": the old request may still be parked
                server-side and could resume once the server is reachable
                again, so falling back to a fresh launch here could
                double-launch on the same cluster. The caller propagates
                this with parked_request_id still set, so it is best-effort
                cancelled instead.
        """
        poll_backoff = common_utils.Backoff(
            _PARKED_POLL_INITIAL_BACKOFF_SECONDS,
            _PARKED_POLL_MAX_BACKOFF_FACTOR)
        consecutive_missing = 0
        consecutive_errors = 0
        while True:
            await asyncio.sleep(poll_backoff.current_backoff())
            try:
                live_requests = await self._list_live_launch_requests()
                request_payload = next(
                    (p for p in live_requests if p.request_id == request_id),
                    None)
                if request_payload is None:
                    # No longer live: finished, or unknown to the server.
                    request_payload = await self._get_request_payload(request_id
                                                                     )
            except Exception as e:  # pylint: disable=broad-except
                consecutive_errors += 1
                if consecutive_errors >= _PARKED_POLL_MAX_CONSECUTIVE_ERRORS:
                    # Do not fall back to the vanished-request path here -
                    # see the Raises section of the docstring above.
                    logger.warning(
                        'Repeatedly failed to poll the status of parked '
                        f'launch request {request_id}. Last error: {e}')
                    raise
                logger.debug('Failed to poll the status of parked launch '
                             f'request {request_id}: {e}')
                continue
            consecutive_errors = 0
            if request_payload is None:
                # A single empty response can be transient (e.g. the
                # controller-local API server is mid-restart) - require
                # multiple consecutive misses before concluding the request
                # is gone.
                consecutive_missing += 1
                if consecutive_missing >= _PARKED_POLL_MAX_CONSECUTIVE_MISSING:
                    logger.info(f'Parked launch request {request_id} no '
                                'longer exists on the API server. Will make '
                                'a new launch attempt.')
                    break
                continue
            consecutive_missing = 0
            if (request_payload.status !=
                    requests_lib.RequestStatus.WAITING.value):
                return request_id
            await self._cancel_duplicate_launch_requests(
                request_payload, live_requests)
        # The request is genuinely gone (the persistently-unreachable case
        # above raises instead of reaching here). Best-effort cancel the old
        # request so that it cannot resume concurrently with the fresh
        # launch attempt on the same cluster.
        with contextlib.suppress(Exception):
            await self._cancel_launch_request(request_id)
        return None

    async def _launch(self,
                      max_retry: Optional[int] = 3,
                      raise_on_failure: bool = True,
                      recovery: bool = False,
                      reattach_only: bool = False,
                      narrowed: bool = False) -> Optional[float]:
        """Implementation of launch().

        The function will wait until the job starts running, but will leave the
        handling for the preemption to the caller.

        Before submitting a new launch request, each attempt looks for a live
        launch request for the cluster (see _find_live_launch_request) and
        re-attaches to it instead. If the lookup fails, the attempt backs off
        without launching or tearing the cluster down. A failed attempt does
        not tear the cluster down while another launch request for it is
        live; the next attempt adopts that one.

        Args:
            max_retry: The maximum number of retries. If None, retry forever.
            raise_on_failure: Whether to raise an exception if the launch fails.
            reattach_only: Only re-attach to a live launch request; return
                None instead of submitting a new one. See reattach_launch().
            narrowed: Whether the launch searches less than the task's whole
                search space (a recovery step pinned to, or skipping, the
                last region). Only a launch that is not narrowed fails the
                job when every candidate refused the request itself.

        Returns:
            The job's submit timestamp, or None if failed to submit the job
            (either provisioning fails or any error happens in job submission)
            and raise_on_failure is False.

        Raises:
            non-exhaustive list of exceptions:
            exceptions.ProvisionPrechecksError: This will be raised when the
                underlying `sky.launch` fails due to precheck errors only.
                I.e., none of the failover exceptions, if
                any, is due to resources unavailability. This exception
                includes the following cases:
                1. The optimizer cannot find a feasible solution.
                2. Precheck errors: invalid cluster name, failure in getting
                cloud user identity, or unsupported feature.
                3. Every attempt for UNREACHABLE_INFRA_TIMEOUT_SECONDS failed
                with no capacity failure other than unreachable infra.
                4. Every candidate raised InvalidCloudConfigs or
                ProvisionUnsupportedError, e.g. an invalid Kubernetes
                pod_config.
                A TERMINAL_PRECHECK_FAILURES error raises it regardless of
                raise_on_failure, and so does case 4 when the launch is not
                narrowed, since recovery cannot fix it.
            exceptions.ManagedJobReachedMaxRetriesError: This will be raised
                when all prechecks passed but the maximum number of retries is
                reached for `sky.launch`. The failure of `sky.launch` can be
                due to:
                1. Any of the underlying failover exceptions is due to resources
                unavailability.
                2. The cluster is preempted before the job is submitted.
                3. Any unexpected error happens during the `sky.launch`.
            exceptions.PoolDoesNotExistError: This will be raised when the
                pool the job is bound to no longer exists. This is raised
                regardless of raise_on_failure, since the launch can never
                succeed and the job should be failed instead of retried.
        Other exceptions may be raised depending on the backend.
        """
        # On recovery, re-read the persisted DAG so an out-of-band priority
        # change takes effect on this relaunch (the controller caches the DAG
        # in memory for its lifetime).
        if recovery:
            await self._refresh_priority_from_persisted_dag()
        # TODO(zhwu): handle the failure during `preparing sky runtime`.
        retry_cnt = 0
        # Attempts that backed off without a launch failing (a failed lookup,
        # or a live request whose stream kept failing): they do not count
        # toward max_retry. They still count in retry_cnt, which also tells
        # the next attempt that it is a retry.
        uncounted_attempts = 0
        backoff = common_utils.Backoff(self.RETRY_INIT_GAP_SECONDS)
        # Request id (and its carried log-stream future) of a launch request
        # that was parked (WAITING) while we were waiting for it, to re-attach
        # to on the next attempt instead of submitting a new launch. Set by
        # the _LaunchRequestParked handler below; consumed by the inner
        # try/except once it takes ownership of the request. While set, the
        # asyncio.CancelledError handler below cancels the outstanding
        # request if the job is cancelled.
        parked_request_id: Optional[str] = None
        parked_stream_task: Optional['asyncio.Future'] = None
        parked_reason: Optional[str] = None
        # Whether this call adopted a launch request it did not submit; once
        # one launches the cluster, others still live are cancelled.
        adopted_live_request = False
        # A re-attached request whose stream failed while its status could
        # not be read: the next attempt re-attaches to it to learn its
        # outcome, rather than launching beside it.
        unsettled_request_id: Optional[str] = None
        # When the current run of attempts that failed only because the infra
        # could not be reached began.
        unreachable_since: Optional[float] = None
        while True:
            retry_cnt += 1
            # Why this attempt failed, for the backoff event below. Reset every
            # iteration: the write happens in the NoClusterLaunchedError
            # handler, by which point the exception is long gone, and a value
            # left over from the previous attempt would misreport this one.
            retry_code: Optional[str] = None
            retry_reason: Optional[str] = None
            # Whether this iteration is resuming from a park, i.e. the
            # top-of-loop block below runs and sets the task back to
            # PENDING. Reset every iteration; distinct from
            # reattach_request_id below, which is None when the parked
            # request has vanished even though the task was still set
            # PENDING for the wait.
            resuming_from_park = False
            # The stream future of this attempt's launch request; assigned in
            # the inner try below, referenced by the park handler.
            stream_task: Optional['asyncio.Future'] = None
            try:
                if parked_request_id is not None:
                    resuming_from_park = True
                    if parked_reason is not None:
                        # The task was STARTING/RECOVERING; set it back to
                        # PENDING (with the park reason) while we wait for
                        # the request to resume.
                        await state.set_backoff_pending_async(
                            self.job_id,
                            self.task_id,
                            reason=parked_reason,
                            code=_CODE_LAUNCH_PARKED)
                        parked_reason = None
                    resumed_request_id = await self._wait_for_parked_request(
                        parked_request_id)
                    if (resumed_request_id is None and
                            parked_stream_task is not None):
                        # The request vanished; its carried stream will fail
                        # or finish on its own - consume its result and make
                        # a fresh launch attempt.
                        parked_stream_task.add_done_callback(
                            _consume_task_exception)
                        parked_stream_task = None
                    parked_request_id = resumed_request_id
                async with scheduler.scheduled_launch(
                        self.job_id,
                        self.starting,
                        self.starting_lock,
                        self.starting_signal,
                ):
                    # Note: parked_request_id stays set until the inner
                    # try/except below takes ownership of the request, so
                    # that the outer asyncio.CancelledError handler can
                    # cancel the outstanding request if the job is cancelled
                    # in the meantime (e.g. while waiting for a launch slot
                    # above).
                    reattach_request_id = parked_request_id
                    reattach_stream_task = parked_stream_task
                    # The job state may have been PENDING during backoff or
                    # while the launch request was parked - update to STARTING
                    # or RECOVERING. Gate on resuming_from_park rather than
                    # reattach_request_id: even if the parked request
                    # vanished (reattach_request_id is None here), the
                    # top-of-loop block above already set the task PENDING
                    # while waiting, and it needs to be restored before the
                    # fresh launch attempt below.
                    # On the first attempt (when retry_cnt is 1 and we did
                    # not just resume from a park), we should already be in
                    # STARTING or RECOVERING.
                    if retry_cnt > 1 or resuming_from_park:
                        await state.set_restarting_async(
                            self.job_id, self.task_id, recovery)
                    try:
                        usage_lib.messages.usage.set_internal()
                        if self.pool is None:
                            assert self.cluster_name is not None
                            blob_id = self.file_mounts_blob_id

                            if reattach_request_id is None:
                                # sdk.launch will implicitly start the API
                                # server, but then the API server will inherit
                                # the current env vars/user, which we may not
                                # want.
                                # Instead, clear env vars here and call
                                # api_start explicitly.
                                vars_to_restore = {}
                                try:
                                    for env_var in ENV_VARS_TO_CLEAR:
                                        vars_to_restore[env_var] = (
                                            os.environ.pop(env_var, None))
                                        logger.debug('Cleared env var: '
                                                     f'{env_var}')
                                    logger.debug('Env vars for api_start: '
                                                 f'{os.environ}')
                                    if server_common.is_running_in_api_server():
                                        # Running inside the API server
                                        # (consolidation mode): the server is
                                        # this process's parent, so there is
                                        # nothing to start. Calling api_start
                                        # here is redundant: in-server, it
                                        # only probes health and raises if
                                        # the probe fails (see
                                        # check_server_healthy_or_start_fn).
                                        # The env-clearing above is a harmless
                                        # no-op without a fresh server to
                                        # inherit it; it is restored below.
                                        logger.debug(
                                            'Skipping local API server start; '
                                            'already running inside the API '
                                            'server.')
                                    else:
                                        await asyncio.to_thread(sdk.api_start)
                                        logger.info('API server started.')
                                finally:
                                    for env_var, value in (
                                            vars_to_restore.items()):
                                        if value is not None:
                                            logger.debug('Restored env var: '
                                                         f'{env_var}: {value}')
                                            os.environ[env_var] = value

                                # A launch request left live by a previous
                                # controller process (e.g. parked when it
                                # restarted) still owns the cluster: adopt it
                                # rather than launch a second time beside it.
                                try:
                                    live_request = (
                                        await self._find_live_launch_request())
                                except Exception as e:
                                    raise _LaunchLookupFailed(
                                        common_utils.format_exception(e)) from e
                                if live_request is not None:
                                    adopted_live_request = True
                                    unsettled_request_id = None
                                if live_request is None:
                                    if unsettled_request_id is not None:
                                        # No longer live: its outcome
                                        # decides, which a new stream of it
                                        # returns.
                                        logger.info(
                                            'Re-attaching to launch request '
                                            f'{unsettled_request_id} to '
                                            'learn its outcome.')
                                        reattach_request_id = (
                                            unsettled_request_id)
                                        unsettled_request_id = None
                                    elif reattach_only:
                                        return None
                                elif (live_request.status ==
                                      requests_lib.RequestStatus.WAITING.value):
                                    # Wait for it to resume the way a park
                                    # observed by this process does, without
                                    # holding the launch slot.
                                    raise _LaunchRequestParked(
                                        live_request.request_id,
                                        live_request.status_msg)
                                else:
                                    reattach_request_id = (
                                        live_request.request_id)

                            if reattach_request_id is None:
                                # The blob holds the original upload. Once
                                # submit has rewritten the task to cloud URLs,
                                # the retry reads the bucket and the local
                                # directory is unused.
                                if (blob_id is not None and not server_common.
                                        dag_requires_local_file_mounts(
                                            self.dag)):
                                    logger.info(
                                        'Skipping local file-mounts blob '
                                        f'{blob_id}: task sources are cloud '
                                        'URLs.')
                                    blob_id = None
                                # The controller may now run on a different
                                # host than the upload landed on (e.g. after
                                # an API server restart), so ensure blob
                                # extraction on the current host.
                                if blob_id is not None:
                                    await asyncio.to_thread(
                                        server_common.resolve_blob_dir, blob_id,
                                        common_utils.get_user_hash())

                            request_id: Optional[str] = None
                            try:
                                if reattach_request_id is None:
                                    extra_ctx = self.extra_launch_context()
                                    runtime_restarts = await (
                                        state.get_runtime_user_restarts_async(
                                            self.job_id, self.task_id))
                                    self.runtime_restart_cnt_on_failure = (
                                        runtime_restarts)
                                    extra_ctx.update(
                                        self._observation_context())
                                    extra_ctx['managed_job_recovery'] = {
                                        'max_restarts_on_errors': max(
                                            0, self.max_restarts_on_errors -
                                            self.restart_cnt_on_failure -
                                            runtime_restarts),
                                        'recover_on_exit_codes':
                                            self.recover_on_exit_codes,
                                    }
                                    request_id = await asyncio.to_thread(
                                        sdk.launch,
                                        self.dag,
                                        cluster_name=self.cluster_name,
                                        # We expect to tear down the cluster as
                                        # soon as the job is finished. However,
                                        # in case the controller dies, set
                                        # autodown to try and avoid a resource
                                        # leak. This is only the base window:
                                        # a cluster kept for a
                                        # job.keep_minutes_after_error
                                        # debugging window gets its autodown
                                        # extended when the failure happens
                                        # (see autodown_minutes), so a
                                        # successful job-group member does
                                        # not idle past the base window
                                        # waiting for the group cleanup.
                                        idle_minutes_to_autostop=(
                                            _AUTODOWN_MINUTES),
                                        down=True,
                                        _is_launched_by_jobs_controller=True,
                                        _file_mounts_blob_id=blob_id,
                                        _extra_launch_context=(
                                            extra_ctx if extra_ctx else None),
                                    )
                                    logger.debug('sdk.launch request ID: '
                                                 f'{request_id}')
                                    stream_task = self._start_stream_task(
                                        request_id)
                                else:
                                    request_id = reattach_request_id
                                    stream_task = reattach_stream_task
                                    # Ownership of the request transfers to
                                    # this try's CancelledError handler.
                                    parked_request_id = None
                                    parked_stream_task = None
                                    logger.info('Re-attaching to launch '
                                                f'request {request_id}.')
                                    if stream_task is None:
                                        # An adopted request (see
                                        # _find_live_launch_request) has no
                                        # stream to carry over. A fresh one
                                        # replays the request's log from the
                                        # start, and returns its outcome even
                                        # if it has finished since.
                                        stream_task = self._start_stream_task(
                                            request_id)
                                assert stream_task is not None
                                stream_started_at = time.monotonic()
                                quick_stream_failures = 0
                                while True:
                                    try:
                                        await self._await_launch_request(
                                            request_id, stream_task)
                                        break
                                    except _LaunchRequestParked:
                                        raise
                                    except Exception as e:  # pylint: disable=broad-except
                                        # The stream failed, which is not
                                        # necessarily the request failing:
                                        # the request's own status decides
                                        # (_settle_failed_stream). This also
                                        # covers a stream carried across a
                                        # park that failed during the park
                                        # (e.g. the API server was briefly
                                        # unreachable): awaiting it raises
                                        # its error at once. Only for a
                                        # request this attempt re-attached
                                        # to; the stream of a request it
                                        # submitted keeps the usual failure
                                        # handling.
                                        if reattach_request_id is None:
                                            raise
                                        assert request_id is not None
                                        try:
                                            still_live = (
                                                await
                                                self._settle_failed_stream(
                                                    request_id, e))
                                        except _LaunchLookupFailed:
                                            # Look again on the next attempt.
                                            unsettled_request_id = request_id
                                            raise
                                        if not still_live:
                                            break
                                        stream_seconds = (time.monotonic() -
                                                          stream_started_at)
                                        if (stream_seconds <
                                                _QUICK_STREAM_FAILURE_SECONDS):
                                            quick_stream_failures += 1
                                        else:
                                            quick_stream_failures = 0
                                        if (quick_stream_failures >=
                                                _MAX_QUICK_STREAM_FAILURES):
                                            # Re-attach on the next attempt,
                                            # after a backoff.
                                            unsettled_request_id = request_id
                                            raise _LaunchStreamFailing(
                                                common_utils.format_exception(
                                                    e)) from e
                                        stream_task = self._start_stream_task(
                                            request_id)
                                        stream_started_at = time.monotonic()
                            except asyncio.CancelledError:
                                if request_id:
                                    await self._cancel_launch_request(request_id
                                                                     )
                                if stream_task is not None:
                                    # The stream ends once the cancelled
                                    # request goes terminal; consume its
                                    # result to avoid asyncio warnings.
                                    stream_task.add_done_callback(
                                        _consume_task_exception)
                                raise
                            logger.info('Managed job cluster launched.')
                            if adopted_live_request:
                                assert request_id is not None
                                await self._cancel_remaining_launch_requests(
                                    request_id)
                        else:
                            # Get task resources from DAG for resource-aware
                            # scheduling.
                            task_resources = None
                            if self.dag.tasks:
                                task = self.dag.tasks[self.task_id]
                                task_resources = task.resources

                            self.cluster_name = await (asyncio.to_thread(
                                serve_utils.get_next_cluster_name, self.pool,
                                self.job_id, task_resources))
                            if self.cluster_name is None:
                                # Classified here rather than by the broad
                                # except below: that would call the commonest
                                # benign state in the system an unknown error,
                                # once a second per waiting pool job. Doing it
                                # by class instead would mislabel a real
                                # NoClusterLaunchedError from the provisioner.
                                retry_code = _KIND_POOL_NO_CLUSTER
                                raise exceptions.NoClusterLaunchedError(
                                    'No cluster name found in the pool.')
                            request_id = None
                            try:
                                request_id = await asyncio.to_thread(
                                    sdk.exec,
                                    self.dag,
                                    cluster_name=self.cluster_name,
                                )
                                logger.debug('sdk.exec request ID: '
                                             f'{request_id}')
                                job_id_on_pool_cluster, _ = (await
                                                             asyncio.to_thread(
                                                                 sdk.get,
                                                                 request_id))
                            except asyncio.CancelledError:
                                if request_id:
                                    await self._cancel_launch_request(request_id
                                                                     )
                                raise
                            assert job_id_on_pool_cluster is not None, (
                                self.cluster_name, self.job_id)
                            self.job_id_on_pool_cluster = job_id_on_pool_cluster
                            await state.set_job_id_on_pool_cluster_async(
                                self.job_id, job_id_on_pool_cluster)
                        logger.info('Managed job cluster launched.')
                    except _LaunchRequestParked:
                        # Not a launch failure - handled by the outer loop,
                        # which releases the launch slot while the request is
                        # parked. Notably, this must not fall through to the
                        # teardown/backoff path below: the parked launch keeps
                        # its partially provisioned resources.
                        raise
                    except _LaunchLookupFailed as e:
                        # Neither launch nor tear down without knowing whether
                        # a launch request is live: back off like a failed
                        # attempt, releasing the launch slot, but skip the
                        # teardown and the max_retry check, and look again on
                        # the next attempt.
                        logger.warning(
                            'Failed to look up the live launch requests for '
                            f'cluster {self.cluster_name}; retrying later: {e}')
                        retry_code = _KIND_LAUNCH_LOOKUP_FAILED
                        uncounted_attempts += 1
                        raise exceptions.NoClusterLaunchedError() from e
                    except _LaunchStreamFailing as e:
                        # The same, for a live request whose stream keeps
                        # failing: back off instead of reopening it in a
                        # tight loop, then re-attach to it.
                        logger.warning(
                            'The log stream of a live launch request for '
                            f'cluster {self.cluster_name} keeps failing; '
                            f're-attaching later: {e}')
                        retry_code = _KIND_LAUNCH_STREAM_FAILED
                        uncounted_attempts += 1
                        raise exceptions.NoClusterLaunchedError() from e
                    except exceptions.PoolDoesNotExistError as e:
                        # The pool was deleted while this job is still bound
                        # to it. Launching can never succeed, so propagate
                        # regardless of raise_on_failure to fail the job
                        # instead of retrying forever.
                        logger.error('The pool no longer exists: '
                                     f'{common_utils.format_exception(e)}')
                        raise
                    except PRECHECK_FAILURES as e:
                        logger.error('Failure happened before provisioning. '
                                     f'{common_utils.format_exception(e)}')
                        if raise_on_failure or isinstance(
                                e, TERMINAL_PRECHECK_FAILURES):
                            raise exceptions.ProvisionPrechecksError(
                                reasons=[e])
                        return None
                    except exceptions.ResourcesUnavailableError as e:
                        # This is raised when the launch fails due to prechecks
                        # or after failing over through all the candidates.
                        # Please refer to the docstring of `sky.launch` for more
                        # details of how the exception will be structured.
                        if not any(
                                isinstance(err,
                                           exceptions.ResourcesUnavailableError)
                                for err in e.failover_history):
                            # _launch() (this function) should fail/exit
                            # directly, if none of the failover reasons were
                            # because of resource unavailability or no failover
                            # was attempted (the optimizer cannot find feasible
                            # resources for requested resources), i.e.,
                            # e.failover_history is empty. Failing directly
                            # avoids the infinite loop of retrying the launch
                            # when, e.g., an invalid cluster name is used and
                            # --retry-until-up is specified.
                            reasons = (e.failover_history
                                       if e.failover_history else [e])
                            reasons_str = '; '.join(
                                common_utils.format_exception(err)
                                for err in reasons)
                            logger.error(
                                'Failure happened before provisioning. '
                                f'Failover reasons: {reasons_str}')
                            # Every candidate refused the request itself, so
                            # no retry can succeed. A narrowed launch returns,
                            # so that recovery goes on to the full search.
                            refused = bool(e.failover_history) and all(
                                isinstance(err, (
                                    exceptions.InvalidCloudConfigs,
                                    exceptions.ProvisionUnsupportedError))
                                for err in e.failover_history)
                            policy_rejected = any(
                                isinstance(err, exceptions.ProvisionPolicyError)
                                for err in reasons)
                            if raise_on_failure or (not narrowed and
                                                    (refused or
                                                     policy_rejected)):
                                raise exceptions.ProvisionPrechecksError(
                                    reasons)
                            return None
                        # Only the capacity-class entries say whether there
                        # is anything to wait for: a refused or unsupported
                        # candidate next to unreachable ones still times out.
                        capacity_errors = [
                            err for err in e.failover_history if isinstance(
                                err, exceptions.ResourcesUnavailableError)
                        ]
                        if all(
                                isinstance(err,
                                           exceptions.KubeAPIUnreachableError)
                                for err in capacity_errors):
                            retry_code = _KIND_INFRA_UNREACHABLE
                            if unreachable_since is None:
                                unreachable_since = time.monotonic()
                            elif (time.monotonic() - unreachable_since >=
                                  self.UNREACHABLE_INFRA_TIMEOUT_SECONDS):
                                timeout_minutes = (
                                    self.UNREACHABLE_INFRA_TIMEOUT_SECONDS //
                                    60)
                                unreachable_str = '; '.join(
                                    dict.fromkeys(
                                        str(err) for err in capacity_errors))
                                message = ('The infra stayed unreachable for '
                                           f'{timeout_minutes} minutes: '
                                           f'{unreachable_str}')
                                others = [
                                    err for err in e.failover_history
                                    if err not in capacity_errors
                                ]
                                if others:
                                    message += (
                                        '. The other candidates cannot '
                                        'launch: ' + '; '.join(
                                            common_utils.format_exception(err)
                                            for err in others))
                                reason = exceptions.ResourcesUnavailableError(
                                    message)
                                logger.error(
                                    'Giving up the launch: '
                                    f'{common_utils.format_exception(reason)}')
                                if raise_on_failure:
                                    raise exceptions.ProvisionPrechecksError(
                                        [reason])
                                return None
                        else:
                            retry_reason = exceptions.spot_price_retry_reason(
                                e.failover_history)
                            if retry_reason is not None:
                                retry_code = _KIND_SPOT_PRICE_ABOVE_CAP
                            else:
                                retry_code = _KIND_RESOURCES_UNAVAILABLE
                        logger.info('Failed to launch a cluster with error: '
                                    f'{common_utils.format_exception(e)})')
                    except Exception as e:  # pylint: disable=broad-except
                        # A pod OOM during cluster/runtime setup is
                        # deterministic (e.g. the requested memory is too
                        # low) -- retrying just OOMs again. Fail fast with a
                        # terminal error carrying the OOM reason instead of
                        # looping forever in the launch-retry path below. Other
                        # failures fall through and are recovered below.
                        if raise_on_failure and _is_oom_failure(e):
                            logger.error(
                                'Cluster setup failed due to out-of-memory: '
                                f'{common_utils.format_exception(e)}')
                            with ux_utils.print_exception_no_traceback():
                                raise exceptions.ClusterSetUpError(
                                    str(e)) from e
                        if retry_code is None:
                            # None unless a raise site above already said what
                            # this is (see the pool case), which is more
                            # precise than anything the class can tell us.
                            retry_code = _error_kind(e)
                        logger.info('Failed to launch a cluster with error: '
                                    f'{common_utils.format_exception(e)})')
                        with ux_utils.enable_traceback():
                            logger.info(
                                f'  Traceback: {traceback.format_exc()}')
                    else:  # No exception, the launch succeeds.
                        # At this point, a sky.launch() has succeeded. Cluster
                        # may be UP (no preemption since) or DOWN (newly
                        # preempted).
                        # Auto-populate instance links if cluster is on a real
                        # cloud
                        if self.cluster_name is not None and self.pool is None:
                            try:
                                handle = await asyncio.to_thread(
                                    global_user_state.
                                    get_handle_from_cluster_name,
                                    self.cluster_name)
                                if (handle is not None and hasattr(
                                        handle, 'cached_cluster_info') and
                                        handle.cached_cluster_info is not None):
                                    cluster_info = handle.cached_cluster_info
                                    # Instances are tagged with the name
                                    # on the cloud, not the display name.
                                    instance_links = (
                                        instance_links_utils.
                                        generate_instance_links(
                                            cluster_info,
                                            handle.cluster_name_on_cloud))
                                    if instance_links:
                                        # Store instance links directly in
                                        # database
                                        await state.update_links_async(
                                            self.job_id, self.task_id,
                                            instance_links)
                                        logger.debug(
                                            f'Auto-populated instance links: '
                                            f'{instance_links}')
                                    else:
                                        logger.debug('Failed to generate '
                                                     'instance links')
                                else:
                                    logger.debug(
                                        'Cluster handle not found or '
                                        'cached cluster info is None so'
                                        'not populating instance links')
                            except Exception as e:  # pylint: disable=broad-except
                                # Don't fail the launch if we can't generate
                                # links
                                logger.debug(
                                    'Failed to auto-populate instance links: '
                                    f'{e}')
                        else:
                            if self.pool:
                                logger.debug('Not populating instance links '
                                             'since the cluster is for a pool')
                            else:
                                logger.debug('Not populating instance links '
                                             'since the cluster name is None')
                        job_submitted_at, submit_reason = await (
                            self._wait_until_job_starts_on_cluster())
                        if job_submitted_at is not None:
                            return job_submitted_at
                        # The job fails to start on the cluster, retry the
                        # launch.
                        # TODO(zhwu): log the unexpected error to usage
                        # collection for future debugging.
                        # Attribute the give-up reason: the three swallowed
                        # exceptions and the two quiet exits above all reach
                        # here the same way, and only this tells them apart.
                        retry_code = (f'{_KIND_JOB_SUBMIT_FAILED}'
                                      f'{submit_reason}' if submit_reason else
                                      _KIND_JOB_SUBMIT_FAILED)
                        logger.info(
                            'Failed to successfully submit the job to the '
                            'launched cluster, due to unexpected submission '
                            'errors or the cluster being preempted during '
                            'job submission.')

                    # If we get here, the launch did not succeed. Tear down the
                    # cluster and retry, unless another launch request for the
                    # cluster is still live: it owns the cluster, and the next
                    # attempt adopts it.
                    if not await self._other_launch_is_live():
                        await asyncio.to_thread(self._cleanup_cluster)
                    if (max_retry is not None and
                            retry_cnt - uncounted_attempts >= max_retry):
                        # Retry forever if max_retry is None.
                        if raise_on_failure:
                            with ux_utils.print_exception_no_traceback():
                                raise (
                                    exceptions.ManagedJobReachedMaxRetriesError(
                                        'Resources unavailable: failed to '
                                        f'launch clusters after {max_retry} '
                                        'retries.'))
                        else:
                            return None

                    # Raise NoClusterLaunchedError to indicate that the job is
                    # in retry backoff. We will exit the scheduled_launch
                    # context so that the launch slot is released during the
                    # backoff. This allows other jobs to launch.
                    raise exceptions.NoClusterLaunchedError()

            except _LaunchRequestParked as e:
                # The underlying launch request yielded its executor worker
                # and is waiting to resume (e.g. waiting on a cluster lock).
                # Mirror it at this layer: we have exited the
                # scheduled_launch context above, releasing this job's launch
                # slot, so that other jobs (including higher-priority ones)
                # can launch while this job waits. This mirrors the
                # retry-backoff path below, except that:
                # - the cluster is NOT torn down: the parked launch keeps its
                #   partially provisioned resources, and
                # - we wait for the request to resume instead of sleeping a
                #   fixed backoff, and then re-attach to the same request.
                # The waiting itself happens at the top of the next loop
                # iteration: this handler must not await anything, since an
                # exception raised inside an except block (e.g. a
                # cancellation delivered at an await) would bypass the
                # sibling CancelledError handler below.
                retry_cnt -= 1  # Parking is not a failed launch attempt.
                parked_request_id = e.request_id
                # Carry the stream across the park: the blocking stream
                # cannot (and need not) be interrupted; it is re-awaited on
                # resume.
                parked_stream_task = stream_task
                parked_reason = 'Job is waiting to launch'
                if e.status_msg:
                    parked_reason = f'{parked_reason}: {e.status_msg}'
                logger.info(f'Launch request {e.request_id} is parked '
                            f'({e.status_msg}). Releasing the launch slot '
                            'while waiting for it to resume.')
                continue
            except asyncio.CancelledError:
                # The job was cancelled while an inner launch request from
                # the park path is still outstanding (parked, or resumed but
                # not yet re-attached - e.g. while waiting for a launch slot
                # above). These windows are outside the inner try/except that
                # covers the request while we are attached to it, so cancel
                # the request here.
                if parked_request_id is not None:
                    await self._cancel_launch_request(parked_request_id)
                if parked_stream_task is not None:
                    # The carried stream ends once the cancelled request goes
                    # terminal; consume its result to avoid asyncio warnings.
                    parked_stream_task.add_done_callback(
                        _consume_task_exception)
                raise
            except exceptions.NoClusterLaunchedError:
                if retry_code != _KIND_INFRA_UNREACHABLE:
                    unreachable_since = None
                # Update the status to PENDING during backoff.
                # retry_code is None only if a path reached here without
                # saying why; leave the column NULL and count nothing rather
                # than inventing a kind, so that case stays visible.
                code = (None if retry_code is None else
                        f'{_CODE_LAUNCH_RETRY_PREFIX}{retry_code}')
                reason_kwargs = ({} if retry_reason is None else {
                    'reason': retry_reason
                })
                await state.set_backoff_pending_async(self.job_id,
                                                      self.task_id,
                                                      code=code,
                                                      **reason_kwargs)
                if retry_code is not None:
                    metrics_utils.count_launch_retry(retry_code)
                # Calculate the backoff time and sleep.
                gap_seconds = (backoff.current_backoff()
                               if self.pool is None else 1)
                logger.info('Retrying to launch the cluster in '
                            f'{gap_seconds:.1f} seconds.')
                await asyncio.sleep(gap_seconds)
                continue
            except Exception:
                # Between the park handler above and the inner try/except
                # taking ownership of the request (parked_request_id = None),
                # several awaits run with the request still parked
                # (set_backoff_pending_async, scheduled_launch.__aenter__,
                # set_restarting_async) and can raise, e.g.
                # ManagedJobStatusError or a DB error. Unlike the
                # asyncio.CancelledError case above, this exception must
                # propagate unchanged - but without this handler it would
                # escape while the request is still parked (and possibly
                # about to resume) on the API server, unattended. Mirror the
                # CancelledError handler's cleanup, best-effort: a failure to
                # cancel here must not replace the original exception.
                if parked_request_id is not None:
                    with contextlib.suppress(Exception):
                        await self._cancel_launch_request(parked_request_id)
                    if parked_stream_task is not None:
                        # The carried stream ends once the cancelled request
                        # goes terminal (or on its own if the cancel above
                        # failed); consume its result to avoid asyncio
                        # warnings.
                        parked_stream_task.add_done_callback(
                            _consume_task_exception)
                raise
            else:
                # The inner loop should either return or throw
                # NoClusterLaunchedError.
                assert False, 'Unreachable'

    def should_restart_on_failure(self,
                                  exit_codes: Optional[List[int]] = None
                                 ) -> bool:
        """Increments counter & checks if job should be restarted on a failure.

        Args:
            exit_codes: List of exit codes from the failed job. If any exit code
                matches recover_on_exit_codes, recovery will be triggered
                regardless of max_restarts_on_errors limit.

        Returns:
            True if the job should be restarted, otherwise False.
        """
        # Check if any exit code matches the configured recover_on_exit_codes
        # This triggers recovery without incrementing the counter
        if exit_codes and self.recover_on_exit_codes:
            for exit_code in exit_codes:
                if exit_code in self.recover_on_exit_codes:
                    logger.info(f'Exit code {exit_code} matched '
                                'recover_on_exit_codes, triggering recovery')
                    return True

        # Otherwise, check the max_restarts_on_errors counter
        self.restart_cnt_on_failure += 1
        restart_count = (self.restart_cnt_on_failure +
                         self.runtime_restart_cnt_on_failure)
        if restart_count > self.max_restarts_on_errors:
            return False
        logger.info(f'Restart count {restart_count} '
                    'is less than max_restarts_on_errors, '
                    'restarting job')
        return True


@registry.JOBS_RECOVERY_STRATEGY_REGISTRY.type_register(name='FAILOVER',
                                                        default=False)
class FailoverStrategyExecutor(StrategyExecutor):
    """Failover strategy: wait in same region and failover after timeout."""

    _MAX_RETRY_CNT = 240  # Retry for 4 hours.

    def __init__(
        self,
        cluster_name: Optional[str],
        backend: 'backends.Backend',
        task: 'task_lib.Task',
        max_restarts_on_errors: int,
        job_id: int,
        task_id: int,
        pool: Optional[str],
        starting: Set[int],
        starting_lock: asyncio.Lock,
        starting_signal: asyncio.Condition,
        recover_on_exit_codes: Optional[List[int]] = None,
        file_mounts_blob_id: Optional[str] = None,
    ) -> None:
        super().__init__(cluster_name, backend, task, max_restarts_on_errors,
                         job_id, task_id, pool, starting, starting_lock,
                         starting_signal, recover_on_exit_codes,
                         file_mounts_blob_id)
        # Note down the cloud/region of the launched cluster, so that we can
        # first retry in the same cloud/region. (Inside recover() we may not
        # rely on cluster handle, as it can be None if the cluster is
        # preempted.)
        self._launched_resources: Optional['resources.Resources'] = None

    async def _launch(self,
                      max_retry: Optional[int] = 3,
                      raise_on_failure: bool = True,
                      recovery: bool = False,
                      reattach_only: bool = False,
                      narrowed: bool = False) -> Optional[float]:
        job_submitted_at = await super()._launch(max_retry, raise_on_failure,
                                                 recovery, reattach_only,
                                                 narrowed)
        if job_submitted_at is not None and self.cluster_name is not None:
            # Only record the cloud/region if the launch is successful.
            handle = await asyncio.to_thread(
                global_user_state.get_handle_from_cluster_name,
                self.cluster_name)
            assert isinstance(handle, backends.CloudVmRayResourceHandle), (
                'Cluster should be launched.', handle)
            launched_resources = handle.launched_resources
            self._launched_resources = launched_resources

            # Persist infra info to database for sorting/filtering
            if launched_resources is not None:
                cloud = str(launched_resources.cloud
                           ) if launched_resources.cloud else None
                # Get current node names for lineage tracking
                current_names = None
                if handle.cached_cluster_info is not None:
                    current_names = (
                        handle.cached_cluster_info.get_node_names())
                await asyncio.to_thread(
                    state.set_job_infra,
                    self.job_id,
                    cloud=cloud,
                    region=launched_resources.region,
                    zone=launched_resources.zone,
                    current_node_names=current_names,
                    cluster_name_on_cloud=handle.cluster_name_on_cloud,
                    task_id=self.task_id,
                    accelerators=launched_resources.accelerators,
                    accelerators_set=True,
                )
        else:
            self._launched_resources = None
        return job_submitted_at

    async def recover(self) -> float:
        # 1. Cancel the jobs and launch the cluster with the STOPPED status,
        #    so that it will try on the current region first until timeout.
        # 2. Tear down the cluster, if the step 1 failed to launch the cluster.
        # 3. Launch the cluster with no cloud/region constraint or respect the
        #    original user specification.

        # Step 1
        await self._try_cancel_jobs()

        while True:
            # Add region constraint to the task, to retry on the same region
            # first (if valid).
            if self._launched_resources is not None:
                task = self.dag.tasks[0]
                original_resources = task.resources
                launched_cloud = self._launched_resources.cloud
                launched_region = self._launched_resources.region
                new_resources = self._launched_resources.copy(
                    cloud=launched_cloud, region=launched_region, zone=None)
                task.set_resources({new_resources})
                # Not using self.launch to avoid the retry until up logic.
                job_submitted_at = await self._launch(raise_on_failure=False,
                                                      recovery=True,
                                                      narrowed=True)
                # Restore the original dag, i.e. reset the region constraint.
                task.set_resources(original_resources)
                if job_submitted_at is not None:
                    return job_submitted_at

            # Step 2
            logger.debug('Terminating unhealthy cluster and reset cloud '
                         'region.')
            await asyncio.to_thread(self._cleanup_cluster)

            # Step 3
            logger.debug('Relaunch the cluster  without constraining to prior '
                         'cloud/region.')
            # Not using self.launch to avoid the retry until up logic.
            job_submitted_at = await self._launch(max_retry=self._MAX_RETRY_CNT,
                                                  raise_on_failure=False,
                                                  recovery=True)
            if job_submitted_at is None:
                # Failed to launch the cluster.
                gap_seconds = self.RETRY_INIT_GAP_SECONDS
                logger.info('Retrying to recover the cluster in '
                            f'{gap_seconds:.1f} seconds.')
                await asyncio.sleep(gap_seconds)
                continue

            return job_submitted_at


@registry.JOBS_RECOVERY_STRATEGY_REGISTRY.type_register(
    name='EAGER_NEXT_REGION', default=True)
class EagerFailoverStrategyExecutor(FailoverStrategyExecutor):
    """Eager failover strategy.

    This strategy is an extension of the FAILOVER strategy. Instead of waiting
    in the same region when the preemption happens, it immediately terminates
    the cluster and relaunches it in a different region. This is based on the
    observation that the preemption is likely to happen again shortly in the
    same region, so trying other regions first is more likely to get a longer
    running cluster.

    Example: Assume the user has access to 3 regions, R1, R2, R3, in that price
    order. Then the following are some possible event sequences:

        R1Z1 (preempted) -> R2 (success)

        R1Z1 (preempted) -> R2 (failed to launch) -> R3 (success)

        R1Z1 (preempted) -> R2 (failed to launch) -> R3 (failed to launch)
                                                  -> R1Z2 (success)

        R1Z1 (preempted) -> R2 (failed to launch) -> R3 (failed to launch)
                                                  -> R1Z1 (success)
    """

    async def recover(self) -> float:
        # 1. Terminate the current cluster
        # 2. Launch again by explicitly blocking the previously launched region
        # (this will failover through the entire search space except the
        # previously launched region)
        # 3. (If step 2 failed) Retry forever: Launch again with no blocked
        # locations (this will failover through the entire search space)
        #
        # The entire search space is defined by the original task request,
        # task.resources.

        # Step 1
        logger.debug('Terminating unhealthy cluster and reset cloud region.')
        await asyncio.to_thread(self._cleanup_cluster)

        # Step 2
        logger.debug('Relaunch the cluster skipping the previously launched '
                     'cloud/region.')
        if self._launched_resources is not None:
            task = self.dag.tasks[0]
            requested_resources = self._launched_resources
            if (requested_resources.region is None and
                    requested_resources.zone is None):
                # Optimization: We only block the previously launched region,
                # if the requested resources does not specify a region or zone,
                # because, otherwise, we will spend unnecessary time for
                # skipping the only specified region/zone.
                launched_cloud = self._launched_resources.cloud
                launched_region = self._launched_resources.region
                task.blocked_resources = {
                    requested_resources.copy(cloud=launched_cloud,
                                             region=launched_region)
                }
                # Not using self.launch to avoid the retry until up logic.
                job_submitted_at = await self._launch(raise_on_failure=False,
                                                      recovery=True,
                                                      narrowed=True)
                task.blocked_resources = None
                if job_submitted_at is not None:
                    return job_submitted_at

        while True:
            # Step 3
            logger.debug('Relaunch the cluster without constraining to prior '
                         'cloud/region.')
            # Not using self.launch to avoid the retry until up logic.
            job_submitted_at = await self._launch(max_retry=self._MAX_RETRY_CNT,
                                                  raise_on_failure=False,
                                                  recovery=True)
            if job_submitted_at is None:
                # Failed to launch the cluster.
                gap_seconds = self.RETRY_INIT_GAP_SECONDS
                logger.info('Retrying to recover the cluster in '
                            f'{gap_seconds:.1f} seconds.')
                await asyncio.sleep(gap_seconds)
                continue

            return job_submitted_at


def _get_logger_file(file_logger: logging.Logger) -> Optional[str]:
    """Gets the file path that the logger writes to."""
    for handler in file_logger.handlers:
        if isinstance(handler, logging.FileHandler):
            return handler.baseFilename
    return None
