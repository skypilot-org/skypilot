"""User interfaces with managed jobs.

NOTE: whenever an API change is made in this file, we need to bump the
jobs.constants.MANAGED_JOBS_VERSION and handle the API change in the
ManagedJobCodeGen.
"""
import asyncio
import collections
import concurrent.futures
import contextlib
import dataclasses
from datetime import datetime
import enum
import json
import os
import pathlib
import re
import shlex
import textwrap
import time
import traceback
import typing
from typing import (Any, Callable, Dict, Iterable, Iterator, List, Literal,
                    Optional, Set, TextIO, Tuple, Union)

import colorama
import filelock

from sky import backends
from sky import exceptions
from sky import global_user_state
from sky import logs
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.dag import DagExecution
from sky.dag import DEFAULT_EXECUTION
from sky.jobs import cancel_signal
from sky.jobs import constants as managed_job_constants
from sky.jobs import runtime as managed_job_runtime
from sky.jobs import scheduler
from sky.jobs import state as managed_job_state
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.schemas.api import responses
from sky.server.requests import requests as requests_lib
from sky.skylet import constants
from sky.skylet import job_lib
from sky.skylet import log_lib
from sky.skylet import runtime_utils
from sky.usage import usage_lib
from sky.utils import annotations
from sky.utils import common as common_lib
from sky.utils import common_utils
from sky.utils import context as context_lib
from sky.utils import context_utils
from sky.utils import controller_utils
from sky.utils import debug_dump_helpers
from sky.utils import infra_utils
from sky.utils import log_utils
from sky.utils import message_utils
from sky.utils import resources_utils
from sky.utils import rich_utils
from sky.utils import subprocess_utils
from sky.utils import ux_utils
from sky.utils.plugin_extensions import LogDeliverySource

if typing.TYPE_CHECKING:
    from google.protobuf import descriptor
    from google.protobuf import json_format
    import grpc
    import psutil
    import sqlalchemy

    import sky
    from sky import dag as dag_lib
    from sky.schemas.generated import jobsv1_pb2
    from sky.schemas.generated import managed_jobsv1_pb2
else:
    json_format = adaptors_common.LazyImport('google.protobuf.json_format')
    descriptor = adaptors_common.LazyImport('google.protobuf.descriptor')
    psutil = adaptors_common.LazyImport('psutil')
    grpc = adaptors_common.LazyImport('grpc')
    jobsv1_pb2 = adaptors_common.LazyImport('sky.schemas.generated.jobsv1_pb2')
    managed_jobsv1_pb2 = adaptors_common.LazyImport(
        'sky.schemas.generated.managed_jobsv1_pb2')

logger = sky_logging.init_logger(__name__)

# Controller checks its job's status every this many seconds.
# This is a tradeoff between the latency and the resource usage.
JOB_STATUS_CHECK_GAP_SECONDS = 15

# Controller checks if its job has started every this many seconds.
JOB_STARTED_STATUS_CHECK_GAP_SECONDS = 5

_LOG_STREAM_CHECK_CONTROLLER_GAP_SECONDS = 5

# While a managed job is provisioning, we poll the jobs controller log this
# often to relay the cluster-launch spinner messages (e.g. "Preparing SkyPilot
# runtime (1/3)") to the user. This is faster than JOB_STATUS_CHECK_GAP_SECONDS
# so the spinner feels responsive without polling the job-status DB as often.
_PROVISION_LOG_POLL_GAP_SECONDS = 1

_JOB_STATUS_FETCH_TIMEOUT_SECONDS = 30

# Defaults for the transient status-check window; see
# TransientStatusCheckWindow for why both a time and a retry budget are
# needed. Both are overridable under `jobs.status_check` in
# ~/.sky/config.yaml.
JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS = 60
JOB_STATUS_FETCH_MIN_RETRIES = 5

# Pattern matching the "From controller <UUID>" line that the controller
# emits at job-claim time (see sky/jobs/controller.py: run_job). Used by
# the debug-dump manifest to scope controller_system/*.log files to the
# controllers that actually ran the requested jobs. HA recovery causes
# the per-job log (opened in append mode at sky/utils/context.py:146) to
# receive a fresh "From controller …" line each time a new controller
# picks up the job — and that line can land arbitrarily far into the
# file after hours of intervening status-check output, so we scan the
# whole file rather than just the head.
_CONTROLLER_UUID_LOG_RE = re.compile(
    r'From controller ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-'
    r'[0-9a-f]{4}-[0-9a-f]{12})')

_JOB_WAITING_STATUS_MESSAGE = ux_utils.spinner_message(
    'Waiting for task to start[/]'
    '{status_str}. It may take a few minutes.{provision_str}\n'
    '  [dim]View controller logs: sky jobs logs --controller {job_id}')
_JOB_CANCELLED_MESSAGE = (
    ux_utils.spinner_message('Waiting for task status to be updated.') +
    ' It may take a minute.')

# The maximum time to wait for the managed job status to transition to terminal
# state, after the job finished. This is a safeguard to avoid the case where
# the managed job status fails to be updated and keep the `sky jobs logs`
# blocking for a long time. This should be significantly longer than the
# JOB_STATUS_CHECK_GAP_SECONDS to avoid timing out before the controller can
# update the state.
_FINAL_JOB_STATUS_WAIT_TIMEOUT_SECONDS = 120

# A launch request marked ended may still be unwinding in its worker process.
_SUBMISSION_END_GRACE_SECONDS = 120
# A launch request missing from this API server's request store may be running
# on another API server whose request store is not shared with this one.
_SUBMISSION_UNSEEN_REQUEST_TIMEOUT_SECONDS = 3600

# Terminal task statuses for which the controller downloads the task's logs
# from its cluster and records their local path.
_STATUSES_WITH_PERSISTED_LOGS = (
    managed_job_state.ManagedJobStatus.SUCCEEDED,
    managed_job_state.ManagedJobStatus.FAILED,
    managed_job_state.ManagedJobStatus.FAILED_SETUP,
)
# The maximum time a followed tail that never saw its job RUNNING waits for the
# controller to persist the job's logs, before printing what it can find.
_PERSISTED_LOG_WAIT_TIMEOUT_SECONDS = 30

# Content written to the jobs cancel signal file.
_JOBS_GRACEFUL_CANCEL_SIGNAL = 'graceful'

# How many jobs the consolidation-mode recovery sweep resets before pausing.
# Small enough that one batch's DB work is a short burst rather than a long
# hold on a pooled connection, large enough that the fixed per-batch cost
# stays negligible next to the per-job work it replaces.
_RECOVERY_SWEEP_BATCH_SIZE = 100

# Multiple of a batch's own duration to pause for before the next batch. 1.0
# caps the sweep at half the DB throughput it could take; see
# _throttle_recovery_sweep.
_RECOVERY_SWEEP_PAUSE_RATIO = 1.0

# Ceiling on one inter-batch pause. Without it, a single pathologically slow
# batch (e.g. one that sat in a connection queue) would stall the rest of the
# sweep for just as long, and recovery gates controller startup.
_RECOVERY_SWEEP_MAX_PAUSE_SECONDS = 5.0

# The response fields for managed jobs that require cluster handle
_CLUSTER_HANDLE_FIELDS = [
    'cluster_resources',
    'cluster_resources_full',
    'cloud',
    'region',
    'zone',
    'infra',
    'accelerators',
    'cluster_name_on_cloud',
    'labels',
    # Network endpoint information (extracted from cluster handle)
    'internal_external_ips',
    'internal_services',
]

# The response fields for managed jobs that are not stored in the database
# These fields will be mapped to the DB fields in the `_update_fields`.
_NON_DB_FIELDS = _CLUSTER_HANDLE_FIELDS + [
    'user_yaml',
    'user_name',
    'details',
    # is_job_group is derived from execution column (execution == 'parallel')
    'is_job_group',
    # From the job_dependencies table.
    'depends_on',
]


class ManagedJobQueueResultType(enum.Enum):
    """The type of the managed job queue result."""
    DICT = 'DICT'
    LIST = 'LIST'


class UserSignal(enum.Enum):
    """The signal to be sent to the user."""
    CANCEL = 'CANCEL'
    # NOTE: We can have more communication signals here if needed
    # in the future.


# ====== internal functions ======
def terminate_cluster(
    cluster_name: str,
    max_retry: int = 6,
    graceful: bool = False,
    graceful_timeout: Optional[int] = None,
) -> None:
    """Terminate the cluster."""
    from sky import core  # pylint: disable=import-outside-toplevel

    # Pin the active workspace to the cluster's recorded workspace before
    # calling `core.down`. Controller-side callers (cancel and recovery
    # teardown paths) run in the system/daemon process, without this pin
    # `skypilot_config.get_active_workspace()` falls back to the default
    # workspace and the owner-identity check at
    # `backend_utils._check_owner_identity_with_record` fails for any
    # cluster whose recorded workspace is not 'default'.
    # DB lookup once outside the loop — cluster workspace is immutable.
    # `None` when the cluster row is already gone: `core.down` will then
    # raise `ClusterDoesNotExist` immediately and we return — no
    # workspace to pin in that case.
    record = global_user_state.get_cluster_from_name(cluster_name)
    cluster_workspace = record.get('workspace') if record else None

    retry_cnt = 0
    # In some cases, e.g. botocore.exceptions.NoCredentialsError due to AWS
    # metadata service throttling, the failed sky.down attempt can take 10-11
    # seconds. In this case, we need the backoff to significantly reduce the
    # rate of requests - that is, significantly increase the time between
    # requests. We set the initial backoff to 15 seconds, so that once it grows
    # exponentially it will quickly dominate the 10-11 seconds that we already
    # see between requests. We set the max backoff very high, since it's
    # generally much more important to eventually succeed than to fail fast.
    backoff = common_utils.Backoff(
        initial_backoff=15,
        # 1.6 ** 5 = 10.48576 < 20, so we won't hit this with default max_retry
        max_backoff_factor=20)
    while True:
        try:
            usage_lib.messages.usage.set_internal()
            # Construct the ctx inside the loop: `local_active_workspace_ctx`
            # is a `@contextlib.contextmanager` generator and cannot be
            # re-entered — reusing one instance across retries raises
            # `RuntimeError` from the spent generator and masks the real
            # failure.
            workspace_ctx: contextlib.AbstractContextManager = (
                skypilot_config.local_active_workspace_ctx(cluster_workspace)
                if cluster_workspace else contextlib.nullcontext())
            with workspace_ctx:
                core.down(cluster_name,
                          graceful=graceful,
                          graceful_timeout=graceful_timeout)
            return
        except exceptions.ClusterDoesNotExist:
            # The cluster is already down.
            logger.debug(f'The cluster {cluster_name} is already down.')
            return
        except Exception as e:  # pylint: disable=broad-except
            retry_cnt += 1
            if retry_cnt >= max_retry:
                raise RuntimeError(
                    f'Failed to terminate the cluster {cluster_name}.') from e
            logger.error(
                f'Failed to terminate the cluster {cluster_name}. Retrying.'
                f'Details: {common_utils.format_exception(e)}')
            with ux_utils.enable_traceback():
                logger.error(f'  Traceback: {traceback.format_exc()}')
            time.sleep(backoff.current_backoff())


def setup_consolidation_mode_on_startup(deploy: bool) -> None:
    """Set up consolidation mode signal file on API server startup.

    Must be called AFTER global_user_state DB is initialized and
    server user hash is restored, so we can query for existing controller
    clusters.

    For explicit config (True/False): touches or removes signal file.
    For unset config (None):
      - in local mode (deploy=False): default to disabled
      - in deploy mode: default to enabled if no existing controller clusters
        found in DB, otherwise disabled (to continue using existing controller)
    """
    config_value = skypilot_config.get_nested(
        ('jobs', 'controller', 'consolidation_mode'), default_value=None)
    signal_file = pathlib.Path(
        managed_job_constants.JOBS_CONSOLIDATION_RELOADED_SIGNAL_FILE
    ).expanduser()

    if config_value is not None:
        assert isinstance(config_value, bool), config_value
        enabled = config_value
    else:
        # config_value is None — not explicitly set
        if deploy:
            # Deploy mode, config not set: auto-enable unless controllers exist
            existing = global_user_state.get_cluster_names_start_with(
                common_lib.JOB_CONTROLLER_PREFIX)
            if existing:
                logger.info(
                    'Found existing jobs controller cluster(s): '
                    f'{existing}. Not auto-enabling consolidation mode.')
                enabled = False
            else:
                logger.info('Auto-enabling jobs consolidation mode for deploy '
                            'mode server.')
                enabled = True
        else:
            # Local API server: don't auto-enable
            enabled = False

    controller_utils.warn_jobs_consolidation_mode_intent(enabled)

    if enabled:
        signal_file.touch()
    elif signal_file.exists():
        signal_file.unlink()


def get_max_launching_jobs_per_user() -> Optional[int]:
    """The most claimed, not yet running jobs a user may hold, or None.

    Read from ``jobs.max_launching_jobs_per_user``. Unset (the default) means
    no limit. See managed_job_state.get_waiting_job_async.
    """
    return skypilot_config.get_nested(('jobs', 'max_launching_jobs_per_user'),
                                      None)


# Whether to use consolidation mode or not. When this is enabled, the managed
# jobs controller will not be running on a separate cluster, but locally on the
# API Server. Under the hood, we submit the job monitoring logic as processes
# directly in the API Server.
# Thin wrapper around controller_utils.is_jobs_consolidation_mode — the helper
# owns the signal-file read, the config-vs-signal restart warning, and the
# jobs validator call. See controller_utils for the full contract.
# INVARIANT: serve_utils.is_consolidation_mode(pool=True) routes through the
# same helper, so pool and managed-jobs readers cannot diverge.
@annotations.lru_cache(scope='request', maxsize=1)
def is_consolidation_mode() -> bool:
    return controller_utils.is_jobs_consolidation_mode()


_MANAGED_JOB_TOKEN_NAME_RE = re.compile(
    f'^{re.escape(managed_job_constants.MANAGED_JOB_TOKEN_NAME_PREFIX)}'
    r'.+-[0-9a-f]{8}$')


def cleanup_expired_api_access_tokens() -> int:
    """Delete expired managed-job API access tokens.

    Scans the service_account_tokens table for any token whose name starts
    with the managed-job prefix and whose expires_at is in the past, then
    requires the name to also end with the 8-hex-char dag_uuid suffix
    produced by _create_job_api_token. Matching tokens are deleted.

    Driving the sweep off the name shape means tokens that leaked due to
    a controller crash mid-cleanup, or that were issued by older code
    paths, are still reaped once their TTL passes.

    Limitation: a user could in principle create a custom service-account
    token whose name happens to match `managed-job-<anything>-<8 hex>` and
    let it expire. The daemon would treat such a token as a leaked
    managed-job token and remove it once expired. The prefix + 8-hex-char
    suffix combination makes accidental collisions unlikely in practice,
    but custom token names should avoid this shape if expired tokens are
    meant to be retained for audit.

    Returns the number of tokens removed.
    """
    now = int(time.time())
    prefix = managed_job_constants.MANAGED_JOB_TOKEN_NAME_PREFIX
    expired = (
        global_user_state.get_expired_service_account_tokens_by_name_prefix(
            prefix, now))
    removed = 0
    for token in expired:
        token_name = token.get('token_name') or ''
        if not _MANAGED_JOB_TOKEN_NAME_RE.match(token_name):
            # Prefix matched but the suffix does not look like a managed-job
            # dag_uuid; leave it alone to avoid touching user-created tokens
            # that happen to share the prefix.
            continue
        token_id = token['token_id']
        try:
            global_user_state.delete_service_account_token(token_id)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                f'Failed to delete expired managed-job token {token_id}: {e}')
            continue
        removed += 1
        logger.info(f'Cleaned up expired managed-job API access token '
                    f'{token_id} ({token_name})')
    return removed


def ha_recovery_for_consolidation_mode(
        still_leader: Optional[Callable[[], bool]] = None) -> None:
    """Recovery logic for consolidation mode.

    Naming quirk: this path is historically called "HA recovery" because it
    originally only applied to controllers deployed in HA mode (a k8s
    deployment that auto-restarts). It now runs on any controller process
    restart (e.g. a normal API-server upgrade/rollout); the recovery source
    recorded for recoveries it forces is RecoverySource.RESTART.

    This should only be called from the managed-job-status-refresh-daemon, due
    so that we have correct ordering recovery -> controller start -> job status
    updates. This also should ensure correct operation during a rolling update.

    Args:
        still_leader: re-checked while the controller pool starts, which spans
            tens of seconds, and again before scanning jobs; recovery returns
            early once it is False, leaving the jobs to the new leader.
    """
    # No setup recovery is needed in consolidation mode, as the API server
    # already has all runtime installed. Directly start jobs recovery here.
    # Refers to sky/templates/kubernetes-ray.yml.j2 for more details.
    scheduler.maybe_start_controllers(still_owned=still_leader)
    if still_leader is not None and not still_leader():
        return
    with open(constants.HA_PERSISTENT_RECOVERY_LOG_PATH.format('jobs_'),
              'a',
              encoding='utf-8') as f:
        start = time.time()
        f.write(f'Starting HA recovery at {datetime.now()}\n')

        # Only jobs whose schedule_state says a controller should be running
        # can need recovery, so ask the DB for exactly those instead of
        # reading the whole jobs history and filtering in Python.
        candidates = managed_job_state.get_jobs_needing_recovery_check()
        orphaned = [
            job for job in candidates if not _controller_still_running(job, f)
        ]
        f.write(f'{len(candidates)} job(s) to check, '
                f'{len(orphaned)} without a live controller\n')

        recovered = 0
        batch_seconds = 0.0
        batches = _batched(orphaned, _RECOVERY_SWEEP_BATCH_SIZE)
        for batch_index, batch in enumerate(batches):
            if batch_index > 0:
                # Pause between batches, not after the last one: recovery
                # gates controller startup, so the final pause would be pure
                # added latency with no batch left to protect.
                _throttle_recovery_sweep(batch_seconds, f)
            batch_start = time.time()
            # Each reset is a compare-and-swap against the row read above: if
            # a controller claimed the job since then (or the job moved on to
            # another state), the reset must not apply, or it would orphan the
            # job right after the claim and leave two controllers running it.
            # Whoever changed the row owns the job now, so a lost race is not
            # retried.
            reset_ids = managed_job_state.reset_jobs_for_recovery_batch(batch)
            recovered += len(reset_ids)
            if reset_ids:
                f.write(f'Reset job(s) {reset_ids} for recovery\n')
            reset_id_set = set(reset_ids)
            changed_ids = sorted(job['job_id']
                                 for job in batch
                                 if job['job_id'] not in reset_id_set)
            if changed_ids:
                message = (f'Skipped recovery of job(s) {changed_ids}: their '
                           'controller ownership or schedule state changed '
                           'since they were read.')
                logger.info(message)
                f.write(f'{message}\n')
            # Flush per batch: this file is how an operator watches a sweep
            # that is still in progress, and a sweep that pauses between
            # batches can be in progress for a while.
            f.flush()
            batch_seconds = time.time() - batch_start

        message = f'Recovered {recovered} job(s)'
        logger.info(message)
        f.write(f'{message}\n')
        f.write(f'HA recovery completed at {datetime.now()}\n')
        f.write(f'Total recovery time: {time.time() - start} seconds\n')


def _controller_still_running(job: Dict[str, Any], log_file: TextIO) -> bool:
    """Whether the job's recorded controller process is still alive here.

    In consolidation mode it is possible that only the API server process was
    restarted and the controller process was not; then there is nothing to do
    and the controller keeps running. In most cases the controller process is
    also stopped -- either by a pod restart in the k8s API server, or by
    `sky api stop`, which stops controllers.

    TODO(cooperc): Make sure we cannot have a controller process running
    across API server restarts for consistency.
    """
    job_id = job['job_id']
    controller_pid = job['controller_pid']
    if controller_pid is None:
        return False
    try:
        # Note: We provide the legacy job id to the controller_process_alive
        # just in case, but we shouldn't have a running legacy job controller
        # process at this point.
        if controller_process_alive(
                managed_job_state.ControllerPidRecord(
                    pid=controller_pid,
                    started_at=job.get('controller_pid_started_at')), job_id):
            message = (f'Controller pid {controller_pid} for job {job_id} is '
                       'still running. Skipping recovery.\n')
            logger.debug(message)
            log_file.write(message)
            return True
    except Exception:  # pylint: disable=broad-except
        # controller_process_alive may raise if psutil fails; we should not
        # crash the recovery logic because of this.
        message = (f'Error checking controller pid {controller_pid} for job '
                   f'{job_id}\n')
        logger.warning(message, exc_info=True)
        log_file.write(message)
    return False


def _throttle_recovery_sweep(batch_seconds: float, log_file: TextIO) -> None:
    """Pause between recovery batches, in proportion to the last batch's cost.

    The sweep shares its DB with the heartbeats and lease renewals that decide
    whether this process keeps the leader role. Pushing a large sweep through
    at full speed can starve those, cost the lease, and hand the sweep to
    another process that starts it over -- so the sweep must leave headroom.

    How much headroom is needed depends on how loaded the DB already is, and
    the time a batch just took is the cheapest available measure of that: it
    is the end-to-end cost of this sweep's own statements, connection wait
    included, so it rises exactly when the DB is the contended resource. Wait
    that long again (capped) before the next batch, which holds the sweep to
    at most half of the throughput it could take and makes it back off further
    the slower the DB gets, without a separate probe to interpret.
    """
    pause = min(batch_seconds * _RECOVERY_SWEEP_PAUSE_RATIO,
                _RECOVERY_SWEEP_MAX_PAUSE_SECONDS)
    if pause <= 0:
        return
    log_file.write(f'Batch took {batch_seconds:.2f}s; pausing {pause:.2f}s\n')
    time.sleep(pause)


def _batched(items: List[Dict[str, Any]],
             size: int) -> Iterator[List[Dict[str, Any]]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


class JobStatusLogger:
    """Logs job-status poll results, collapsing consecutive identical ones.

    The controller polls the status of its job every
    JOB_STATUS_CHECK_GAP_SECONDS and logs the result, which for a long-running
    job is the same on almost every poll. Logging every one of them dominates
    the controller log and pushes the loglines that are actually useful for
    debugging the job (recovery reasons, transient cloud API errors,
    cluster-fetch failures, user-job exit codes) far out of the visible window
    of the log viewer. So for each run of identical results we keep:

    - the first occurrence, logged as-is;
    - the last occurrence, logged when the run ends, carrying how long the
      status was unchanged and over how many checks, so that the time the
      status was last observed stays recoverable from the log. A run ends when
      the status changes, when the caller is about to log something interesting
      (``reset``), or when the polling loop exits (``flush``);
    - nothing in between. A periodic reminder that the status is still the
      same would add lines without adding information; the two kept lines
      already bound the run at both ends.

    One instance tracks one polling loop; it is not thread-safe.
    """

    def __init__(self) -> None:
        # Message of the current run of identical results, None if no run is
        # in progress.
        self._message: Optional[str] = None
        self._first_seen = 0.
        self._last_seen = 0.
        self._count = 0
        # Whether the tail of the current run has already been logged, so that
        # flushing twice (e.g. reset() and then the polling loop exiting) does
        # not repeat it.
        self._tail_logged = False

    def log(self, message: str) -> None:
        """Logs a poll result, collapsing it if it repeats the previous one."""
        now = time.time()
        if message != self._message:
            self.flush()
            self._message = message
            self._first_seen = now
            self._last_seen = now
            self._count = 1
            self._tail_logged = False
            logger.info(message)
            return
        self._count += 1
        self._last_seen = now
        self._tail_logged = False

    def flush(self) -> None:
        """Logs the last observation of the current run, if not logged yet."""
        if self._message is None or self._tail_logged:
            return
        if self._count == 1:
            # The run's only observation was already logged in full.
            return
        duration = log_utils.readable_time_duration(self._first_seen,
                                                    self._last_seen,
                                                    absolute=True)
        logger.info(f'{self._message} (unchanged for {duration}, '
                    f'{self._count} checks)')
        self._tail_logged = True

    def reset(self) -> None:
        """Flushes and forgets the current run.

        The next poll result is then logged in full even if it is identical to
        the last one. Callers use this after something noteworthy happened
        (e.g. a recovery), so that the status observed afterwards is visible in
        the log instead of being collapsed into the previous run.
        """
        self.flush()
        self._message = None


class TransientStatusCheckWindow:
    """Tracks a run of consecutive transient job-status-check failures.

    The controller polls its job's status every
    JOB_STATUS_CHECK_GAP_SECONDS. A check can fail for reasons that say
    nothing about whether the job is alive: a transport error on the way to
    the cluster, or a provider API error while refreshing cluster status. To
    avoid tearing down a healthy job on such a blip, the controller retries
    before escalating to recovery -- which cancels the job and relaunches it.

    A run is only treated as the job being unhealthy once *both* budgets are
    exhausted: at least ``min_elapsed_seconds`` have passed since the first
    failure in the run, *and* at least ``min_retries`` retries have been
    made. Requiring both is deliberate, because either alone is unreliable:

    - Elapsed time alone: a single status-check round can itself take far
      longer than the time budget, because the cluster-status refresh that
      runs before recovery does its own retried probes of the cluster. The
      budget can therefore be fully consumed within the round that opened
      the window, and the job is torn down without ever being retried --
      the retry exists on paper only.
    - Retry count alone: a burst of failures that each return immediately
      (a connection error, say) can exhaust a retry count in a couple of
      seconds, long before a transient condition has had a chance to clear.

    A successful status check ends the run; see ``reset()``.
    """

    def __init__(self,
                 min_elapsed_seconds: Optional[float] = None,
                 min_retries: Optional[int] = None) -> None:
        if min_elapsed_seconds is None:
            min_elapsed_seconds = skypilot_config.get_nested(
                ('jobs', 'status_check', 'min_elapsed_seconds'),
                JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS)
        if min_retries is None:
            min_retries = skypilot_config.get_nested(
                ('jobs', 'status_check', 'min_retries'),
                JOB_STATUS_FETCH_MIN_RETRIES)
        self._min_elapsed_seconds = min_elapsed_seconds
        self._min_retries = min_retries
        self._start_time: Optional[float] = None
        self._retries = 0
        self._backoff: Optional[common_utils.Backoff] = None

    def record_failure(self) -> None:
        """Opens the run if it is not already open."""
        if self._start_time is None:
            self._start_time = time.time()
            self._backoff = common_utils.Backoff(initial_backoff=1,
                                                 max_backoff_factor=5)

    def reset(self) -> None:
        """Ends the run, e.g. after a successful check or after a recovery."""
        self._start_time = None
        self._retries = 0
        self._backoff = None

    @property
    def active(self) -> bool:
        return self._start_time is not None

    @property
    def elapsed(self) -> float:
        """Seconds since the first failure in the current run."""
        if self._start_time is None:
            return 0.0
        return time.time() - self._start_time

    @property
    def retries(self) -> int:
        """Retries made in the current run."""
        return self._retries

    @property
    def exhausted(self) -> bool:
        """Whether both budgets are spent, i.e. the job looks unhealthy."""
        return (self.elapsed >= self._min_elapsed_seconds and
                self._retries >= self._min_retries)

    def next_backoff(self) -> float:
        """Records a retry and returns how long to wait before making it."""
        assert self._backoff is not None, (
            'record_failure() must be called before next_backoff()')
        self._retries += 1
        backoff_time = self._backoff.current_backoff()
        remaining = self._min_elapsed_seconds - self.elapsed
        if remaining > 0:
            # Do not sleep past the time budget: the retry budget may already
            # be satisfied, in which case the run should be re-evaluated as
            # soon as the time budget expires.
            return min(backoff_time, remaining)
        return backoff_time

    def summary(self) -> str:
        """Human-readable description of what has been spent so far."""
        return (f'{self.elapsed:.1f} seconds and {self._retries} '
                f'{"retry" if self._retries == 1 else "retries"}')


async def get_job_status(
    backend: 'backends.CloudVmRayBackend',
    cluster_name: str,
    job_id: Optional[int],
    status_logger: Optional[JobStatusLogger] = None,
    *,
    handle: Optional['backends.CloudVmRayResourceHandle'] = None,
    runtime_checked: bool = False,
) -> Tuple[Optional['job_lib.JobStatus'], Optional[str]]:
    """Check the status of the job running on a managed job cluster.

    It can be None, INIT, RUNNING, SUCCEEDED, FAILED, FAILED_DRIVER,
    FAILED_SETUP or CANCELLED.

    Args:
        status_logger: If provided, the result is logged through it, so that
            consecutive identical results are collapsed into one logline. If
            None, every result is logged.
        handle: Reuse the caller's cluster handle when available.
        runtime_checked: The caller already asked the runtime for job status.

    Returns:
        job_status: The status of the job.
        transient_error_reason: None if successful or fatal error; otherwise,
            the detailed reason for the transient error.
    """
    # TODO(zhwu, cooperc): Make this get job status aware of cluster status, so
    # that it can exit retry early if the cluster is down.
    # TODO(luca) make this async
    if handle is None:
        handle = await asyncio.to_thread(
            global_user_state.get_handle_from_cluster_name, cluster_name)

    def _log(message: str) -> None:
        if status_logger is not None:
            status_logger.log(message)
        else:
            logger.info(message)

    def _log_job_status(status: Optional['job_lib.JobStatus']) -> None:
        _log('No job found.' if status is None else f'Job status: {status}')

    if not runtime_checked and managed_job_runtime.is_registered():
        result = await asyncio.to_thread(managed_job_runtime.get_job_status,
                                         handle, cluster_name)
        if result is not None:
            status, _ = result
            _log_job_status(status)
            return result

    if handle is None:
        # This can happen if the cluster was preempted and background status
        # refresh already noticed and cleaned it up.
        _log(f'Cluster {cluster_name} not found.')
        return None, None
    assert isinstance(handle, backends.CloudVmRayResourceHandle), handle
    job_ids = None if job_id is None else [job_id]
    try:
        statuses = await asyncio.wait_for(
            asyncio.to_thread(backend.get_job_status,
                              handle,
                              job_ids=job_ids,
                              stream_logs=False),
            timeout=_JOB_STATUS_FETCH_TIMEOUT_SECONDS)
        status = list(statuses.values())[0]
        _log_job_status(status)
        return status, None
    except (exceptions.CommandError, exceptions.CommandFailureException,
            grpc.RpcError, grpc.FutureTimeoutError, ValueError, TypeError,
            asyncio.TimeoutError) as e:
        # Note: Each of these exceptions has some additional conditions to
        # limit how we handle it and whether or not we catch it.
        potential_transient_error_reason = None
        if isinstance(e, exceptions.CommandError):
            returncode = e.returncode
            potential_transient_error_reason = (f'Returncode: {returncode}. '
                                                f'{e.detailed_reason}')
        elif isinstance(e, exceptions.CommandFailureException):
            # Note: this should come after the CommandError handler, as this is
            # the supertype of CommandError
            potential_transient_error_reason = (f'Command {e.failure}. '
                                                f'{e.detailed_reason}')
        elif isinstance(e, grpc.RpcError):
            potential_transient_error_reason = e.details()
        elif isinstance(e, grpc.FutureTimeoutError):
            potential_transient_error_reason = 'grpc timeout'
        elif isinstance(e, asyncio.TimeoutError):
            potential_transient_error_reason = (
                'Job status check timed out after '
                f'{_JOB_STATUS_FETCH_TIMEOUT_SECONDS}s')
        # TODO(cooperc): Gracefully handle these exceptions in the backend.
        elif isinstance(e, ValueError):
            # If the cluster yaml is deleted in the middle of getting the
            # SSH credentials, we could see this. See
            # sky/global_user_state.py get_cluster_yaml_dict.
            if re.search(r'Cluster yaml .* not found', str(e)):
                potential_transient_error_reason = 'Cluster yaml was deleted'
            else:
                raise
        elif isinstance(e, TypeError):
            # We will grab the SSH credentials from the cluster yaml, but if
            # handle.cluster_yaml is None, we will just return an empty dict
            # for the credentials. See
            # backend_utils.ssh_credential_from_yaml. Then, the credentials
            # are passed as kwargs to SSHCommandRunner.__init__ - see
            # cloud_vm_ray_backend.get_command_runners. So we can hit this
            # TypeError if the cluster yaml is removed from the handle right
            # when we pull it before the cluster is fully deleted.
            error_msg_to_check = (
                'SSHCommandRunner.__init__() missing 2 required positional '
                'arguments: \'ssh_user\' and \'ssh_private_key\'')
            if str(e) == error_msg_to_check:
                potential_transient_error_reason = ('SSH credentials were '
                                                    'already cleaned up')
            else:
                raise
        return None, potential_transient_error_reason


def controller_process_alive(record: managed_job_state.ControllerPidRecord,
                             legacy_job_id: Optional[int] = None,
                             quiet: bool = True) -> bool:
    """Check if the controller process is alive.

    If legacy_job_id is provided, this will also return True for a legacy
    single-job controller process with that job id, based on the cmdline. This
    is how the old check worked before #7051.
    """
    try:
        process = psutil.Process(record.pid)

        if process.status() == psutil.STATUS_ZOMBIE:
            # A dead-but-unreaped controller (e.g. SIGKILLed or OOM-killed
            # before its parent waited on it) will never run again, but
            # psutil.Process.is_running() returns True for zombies - so
            # without this check a zombified controller's jobs would look
            # healthy forever and never be recovered. The pid cannot be
            # reused while the zombie exists, so acting on it is safe.
            if not quiet:
                logger.debug(f'Controller process {record.pid} is a zombie.')
            return False

        if record.started_at is not None:
            if process.create_time() != record.started_at:
                if not quiet:
                    logger.debug(f'Controller process {record.pid} has started '
                                 f'at {record.started_at} but process has '
                                 f'started at {process.create_time()}')
                return False
        else:
            # If we can't check the create_time try to check the cmdline instead
            cmd_str = ' '.join(process.cmdline())
            # pylint: disable=line-too-long
            # Pre-#7051 cmdline: /path/to/python -u -m sky.jobs.controller <dag.yaml_path> --job-id <job_id>
            # Post-#7051 cmdline: /path/to/python -u -msky.jobs.controller
            # pylint: enable=line-too-long
            if ('-m sky.jobs.controller' not in cmd_str and
                    '-msky.jobs.controller' not in cmd_str):
                if not quiet:
                    logger.debug(f'Process {record.pid} is not a controller '
                                 'process - missing "-m sky.jobs.controller" '
                                 f'from cmdline: {cmd_str}')
                return False
            if (legacy_job_id is not None and '--job-id' in cmd_str and
                    f'--job-id {legacy_job_id}' not in cmd_str):
                if not quiet:
                    logger.debug(f'Controller process {record.pid} has the '
                                 f'wrong --job-id (expected {legacy_job_id}) '
                                 f'in cmdline: {cmd_str}')
                return False

            # On linux, psutil.Process(pid) will return a valid process object
            # even if the pid is actually a thread ID within the process. This
            # hugely inflates the number of valid-looking pids, increasing the
            # chance that we will falsely believe a controller is alive. The pid
            # file should never contain thread IDs, just process IDs. We can
            # check this with psutil.pid_exists(pid), which is false for TIDs.
            # See pid_exists in psutil/_pslinux.py
            if not psutil.pid_exists(record.pid):
                if not quiet:
                    logger.debug(
                        f'Controller process {record.pid} is not a valid '
                        'process id.')
                return False

        return process.is_running()

    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess,
            OSError) as e:
        if not quiet:
            logger.debug(f'Controller process {record.pid} is not running: {e}')
        return False


def _interrupted_submission_reason(
        job_id: int, created_at: Optional[float],
        requests: Dict[str, Optional['requests_lib.Request']]) -> Optional[str]:
    """Why an INACTIVE job can no longer reach the scheduler, else None.

    Only the request that created the job moves it from INACTIVE to WAITING,
    so once that request has ended the job stays INACTIVE for good.

    Args:
        job_id: The INACTIVE job.
        created_at: When the job's first task row was written.
        requests: Requests already looked up in this pass, by id; the jobs of
            one launch share a request. Filled in as a side effect.
    """
    request_id = managed_job_state.get_submission_request_id(job_id)
    if request_id is None:
        return None
    if request_id not in requests:
        requests[request_id] = requests_lib.get_request(
            request_id, fields=['status', 'finished_at'])
    request = requests[request_id]
    now = time.time()
    if request is None:
        if (created_at is None or
                now - created_at < _SUBMISSION_UNSEEN_REQUEST_TIMEOUT_SECONDS):
            return None
    elif (request.status in requests_lib.RequestStatus.active_statuses() or
          (request.finished_at is not None and
           now - request.finished_at < _SUBMISSION_END_GRACE_SECONDS)):
        return None
    ended = ('no longer exists'
             if request is None else f'ended as {request.status.value}')
    return (f'The job was never submitted: its launch request {request_id} '
            f'{ended} before the job reached the scheduler. Launch the job '
            'again.')


def update_managed_jobs_statuses(job_id: Optional[int] = None):
    """Update managed job status if the controller process failed abnormally.

    Check the status of the controller process. If it is not running, it must
    have exited abnormally. A non-terminal job whose controller process died
    is requeued (reset to WAITING) so that a fresh controller can claim it
    and resume it from the DB, up to the job's recovery budget (shared with
    the controller's in-place emergency retries); once the budget is
    exhausted, the job is failed as FAILED_CONTROLLER. `end_at` will be set
    to the current timestamp for the job when the latter happens, which could
    be not accurate based on the frequency this function is called.

    Note: we expect that job_id, if provided, refers to a nonterminal job or a
    job that has not completed its cleanup (schedule state not DONE).
    """
    # This signal file suggests that the controller is recovering from a
    # failure. See sky/templates/kubernetes-ray.yml.j2 for more details.
    # When restarting the controller processes, we don't want this event to
    # set the job status to FAILED_CONTROLLER.
    # TODO(tian): Change this to restart the controller process. For now we
    # disabled it when recovering because we want to avoid caveats of infinite
    # restart of last controller process that fully occupied the controller VM.
    if os.path.exists(
            os.path.expanduser(
                constants.PERSISTENT_RUN_RESTARTING_SIGNAL_FILE)):
        return

    def _cleanup_job_clusters(job_id: int) -> Optional[str]:
        """Clean up clusters for a job. Returns error message if any.

        This function should not throw any exception. If it fails, it will
        capture the error message, and log/return it.
        """
        error_msg = None
        tasks = managed_job_state.get_managed_job_tasks(job_id)
        for task in tasks:
            pool = task.get('pool', None)
            cluster_name: Optional[str] = None
            if pool is None:
                task_name = task['job_name']
                cluster_name = generate_managed_job_cluster_name(
                    task_name, job_id)
            else:
                cluster_name, _ = (
                    managed_job_state.get_pool_submit_info(job_id))
            if cluster_name is None:
                continue
            handle = global_user_state.get_handle_from_cluster_name(
                cluster_name)
            if handle is not None:
                try:
                    if pool is None:
                        terminate_cluster(cluster_name)
                except Exception as e:  # pylint: disable=broad-except
                    error_msg = (
                        f'Failed to terminate cluster {cluster_name}: '
                        f'{common_utils.format_exception(e, use_bracket=True)}')
                    logger.exception(error_msg, exc_info=e)
        return error_msg

    # Get jobs that need checking (non-terminal or not DONE)
    job_ids = managed_job_state.get_jobs_to_check_status(job_id)
    if not job_ids:
        # job_id is already terminal, or if job_id is None, there are no jobs
        # that need to be checked.
        return
    submission_requests: Dict[str, Optional['requests_lib.Request']] = {}

    for job_id in job_ids:
        assert job_id is not None
        tasks = managed_job_state.get_managed_job_tasks(job_id)
        # Note: controller_pid and schedule_state are in the job_info table
        # which is joined to the spot table, so all tasks with the same job_id
        # will have the same value for these columns. This is what lets us just
        # take tasks[0]['controller_pid'] and tasks[0]['schedule_state'].
        schedule_state = tasks[0]['schedule_state']

        # Handle jobs with schedule state (non-legacy jobs):
        pid = tasks[0]['controller_pid']
        pid_started_at = tasks[0].get('controller_pid_started_at')
        if schedule_state == managed_job_state.ManagedJobScheduleState.DONE:
            # There are two cases where we could get a job that is DONE.
            # 1. At query time (get_jobs_to_check_status), the job was not yet
            #    DONE, but since then (before get_managed_job_tasks is called)
            #    it has hit a terminal status, marked itself done, and exited.
            #    This is fine.
            # 2. The job is DONE, but in a non-terminal status. This is
            #    unexpected. For instance, the task status is RUNNING, but the
            #    job schedule_state is DONE.
            if all(task['status'].is_terminal() for task in tasks):
                # Turns out this job is fine, even though it got pulled by
                # get_jobs_to_check_status. Probably case #1 above.
                continue

            logger.error(f'Job {job_id} has DONE schedule state, but some '
                         f'tasks are not terminal. Task statuses: '
                         f'{", ".join(task["status"].value for task in tasks)}')
            failure_reason = ('Inconsistent internal job state. This is a bug.')
        elif pid is None:
            # Non-legacy job and controller process has not yet started.
            controller_status = job_lib.get_status(job_id)
            if controller_status == job_lib.JobStatus.FAILED_SETUP:
                # We should fail the case where the controller status is
                # FAILED_SETUP, as it is due to the failure of dependency setup
                # on the controller.
                # TODO(cooperc): We should also handle the case where controller
                # status is FAILED_DRIVER or FAILED.
                logger.error('Failed to setup the cloud dependencies for '
                             'the managed job.')
            elif (schedule_state ==
                  managed_job_state.ManagedJobScheduleState.INACTIVE):
                interrupted = _interrupted_submission_reason(
                    job_id, tasks[0]['created_at'], submission_requests)
                if interrupted is not None:
                    logger.error(f'Job {job_id}: {interrupted}')
                    managed_job_state.set_failed(
                        job_id,
                        task_id=None,
                        failure_type=managed_job_state.ManagedJobStatus.
                        FAILED_CONTROLLER,
                        failure_reason=interrupted)
                    scheduler.job_done(job_id, idempotent=True)
                continue
            elif (schedule_state ==
                  managed_job_state.ManagedJobScheduleState.WAITING):
                # It is expected that the controller hasn't been started yet.
                continue
            elif (schedule_state ==
                  managed_job_state.ManagedJobScheduleState.LAUNCHING):
                # This is unlikely but technically possible. There's a brief
                # period between marking job as scheduled (LAUNCHING) and
                # actually launching the controller process and writing the pid
                # back to the table.
                # TODO(cooperc): Find a way to detect if we get stuck in this
                # state.
                logger.info(f'Job {job_id} is in {schedule_state.value} state, '
                            'but controller process hasn\'t started yet.')
                continue

            logger.error(f'Expected to find a controller pid for state '
                         f'{schedule_state.value} but found none.')
            failure_reason = f'No controller pid set for {schedule_state.value}'
        else:
            logger.debug(f'Checking controller pid {pid}')
            if controller_process_alive(
                    managed_job_state.ControllerPidRecord(
                        pid=pid, started_at=pid_started_at), job_id):
                # The controller is still running, so this job is fine.
                continue

            # Double check job is not already DONE before marking as failed, to
            # avoid the race where the controller marked itself as DONE and
            # exited between the state check and the pid check. Since the job
            # controller process will mark itself DONE _before_ exiting, if it
            # has exited and it's still not DONE now, it is abnormal.
            if (managed_job_state.get_job_schedule_state(job_id) ==
                    managed_job_state.ManagedJobScheduleState.DONE):
                # Never mind, the job is DONE now. This is fine.
                continue

            logger.error(f'Controller process for {job_id} seems to be dead.')

            if all(task['status'].is_terminal() for task in tasks):
                # The controller already wrote a terminal status but died
                # before finishing its cleanup and marking the job DONE.
                # Preserve the terminal outcome (e.g. SUCCEEDED) and converge
                # the remaining bookkeeping (job_done) only after cleanup
                # succeeds. If cleanup fails, leave this row alone: since the
                # job is not DONE and its recorded controller pid is dead,
                # get_jobs_to_check_status will return it again on every
                # future sweep, and this branch will retry the cleanup. These
                # retries are bounded by the same emergency-recovery budget
                # shared with requeues and in-place retries; once it is
                # exhausted, the job escalates to FAILED_CONTROLLER below,
                # which doubles as the resources-may-have-leaked signal. A
                # job must never be marked DONE without a successful cleanup,
                # and its own terminal status must never be overridden
                # except via that escalation.
                logger.info(
                    f'Job {job_id} is already terminal '
                    f'({", ".join(task["status"].value for task in tasks)}); '
                    'cleaning up after the dead controller process.')
                cleanup_error = _cleanup_job_clusters(job_id)
                if cleanup_error is None:
                    scheduler.job_done(job_id, idempotent=True)
                    continue
                failure_note = (
                    managed_job_state.charge_terminal_cleanup_attempt(job_id))
                if failure_note is None:
                    logger.error(
                        f'Cleanup of job {job_id}\'s cluster(s) failed after '
                        f'its controller process died: {cleanup_error}. '
                        'Will retry on the next status refresh; the job is '
                        'not marked done until its resources are cleaned '
                        'up.')
                    continue
                statuses_str = ', '.join(task['status'].value for task in tasks)
                failure_reason = (
                    'cluster cleanup failed repeatedly after the '
                    f'controller process died and {failure_note}: '
                    f'{cleanup_error}. Resources may have leaked; please '
                    'verify the job\'s cluster(s) are terminated. The job '
                    f'itself had already finished (status: {statuses_str})')
            else:
                # The controller process died with the job still in flight
                # (e.g. OOM-killed or crashed). The job itself may well be
                # fine, so requeue it for a fresh controller to claim and
                # resume from the DB, instead of failing it. This shares the
                # emergency-recovery budget with the controller's in-place
                # retries, so a job whose controller keeps dying eventually
                # escapes to FAILED_CONTROLLER below.
                failure_note = managed_job_state.try_requeue_job_for_recovery(
                    job_id, pid, pid_started_at)
                if failure_note is None:
                    # Requeued (or our observation went stale) - nothing
                    # further to do this sweep.
                    continue
                failure_reason = (
                    f'Controller process is dead and {failure_note}')

        # At this point, either pid is None or process is dead.

        # The controller process for this managed job is not running: it must
        # have exited abnormally, and we should set the job status to
        # FAILED_CONTROLLER.
        logger.error(f'Controller process for job {job_id} has exited '
                     'abnormally. Setting the job status to FAILED_CONTROLLER.')

        # Cleanup clusters and capture any errors.
        cleanup_error = _cleanup_job_clusters(job_id)
        cleanup_error_msg = ''
        if cleanup_error:
            cleanup_error_msg = f'Also, cleanup failed: {cleanup_error}. '

        # Set all tasks to FAILED_CONTROLLER, regardless of current status.
        # Jobs that already reached a terminal status on their own are
        # handled above (status preserved once cleanup succeeds, retried
        # otherwise), so this call only overrides non-terminal statuses -
        # except for the rare race where another janitor invocation
        # terminalized the job concurrently, in which case both invocations
        # write FAILED_CONTROLLER anyway. It is also intentionally overridden
        # when the terminal-cleanup retry budget (charged above via
        # charge_terminal_cleanup_attempt) is exhausted: at that point we
        # give up preserving the original terminal status in favor of
        # surfacing the resources-may-have-leaked signal.
        # Note: 2+ invocations of update_managed_jobs_statuses could be running
        # at the same time, so this could override the FAILED_CONTROLLER status
        # set by another invocation of update_managed_jobs_statuses. That should
        # be okay. The only difference could be that one process failed to clean
        # up the cluster while the other succeeds. No matter which
        # failure_reason ends up in the database, the outcome is acceptable.
        # We assume that no other code path outside the controller process will
        # update the job status.
        managed_job_state.set_failed(
            job_id,
            task_id=None,
            failure_type=managed_job_state.ManagedJobStatus.FAILED_CONTROLLER,
            failure_reason=
            f'Controller process has exited abnormally ({failure_reason}). '
            f'{cleanup_error_msg}'
            f'For more details, run: sky jobs logs --controller {job_id}',
            override_terminal=True)

        scheduler.job_done(job_id, idempotent=True)


def get_job_timestamp(backend: 'backends.CloudVmRayBackend', cluster_name: str,
                      job_id: Optional[int], get_end_time: bool) -> float:
    """Get the submitted/ended time of the job."""
    handle = global_user_state.get_handle_from_cluster_name(cluster_name)
    assert handle is not None, (
        f'handle for cluster {cluster_name!r} should not be None')
    if handle.is_grpc_enabled_with_flag:
        try:
            if get_end_time:
                end_ts_request = jobsv1_pb2.GetJobEndedTimestampRequest(
                    job_id=job_id)
                end_ts_response = backend_utils.invoke_skylet_with_retries(
                    lambda: cloud_vm_ray_backend.SkyletClient(
                        handle.get_grpc_channel()).get_job_ended_timestamp(
                            end_ts_request))
                return end_ts_response.timestamp
            else:
                submit_ts_request = jobsv1_pb2.GetJobSubmittedTimestampRequest(
                    job_id=job_id)
                submit_ts_response = backend_utils.invoke_skylet_with_retries(
                    lambda: cloud_vm_ray_backend.SkyletClient(
                        handle.get_grpc_channel()).get_job_submitted_timestamp(
                            submit_ts_request))
                return submit_ts_response.timestamp
        except exceptions.SkyletMethodNotImplementedError:
            pass

    code = (job_lib.JobLibCodeGen.get_job_submitted_or_ended_timestamp_payload(
        job_id=job_id, get_ended_time=get_end_time))
    returncode, stdout, stderr = backend.run_on_head(handle,
                                                     code,
                                                     stream_logs=False,
                                                     require_outputs=True)
    subprocess_utils.handle_returncode(returncode, code,
                                       'Failed to get job time.',
                                       stdout + stderr)
    stdout = message_utils.decode_payload(stdout)
    return float(stdout)


def try_to_get_job_end_time(backend: 'backends.CloudVmRayBackend',
                            cluster_name: str, job_id: Optional[int]) -> float:
    """Try to get the end time of the job.

    If the job is preempted or we can't connect to the instance for whatever
    reason, fall back to the current time.
    """
    if managed_job_runtime.is_registered():
        handle = global_user_state.get_handle_from_cluster_name(cluster_name)
        runtime_ended_at = managed_job_runtime.get_job_ended_at(
            handle, cluster_name)
        if runtime_ended_at is not None:
            return runtime_ended_at
    try:
        return get_job_timestamp(backend,
                                 cluster_name,
                                 job_id=job_id,
                                 get_end_time=True)
    except exceptions.CommandError as e:
        # Any failure of the end-time probe means the instance is unreachable
        # or gone. An SSH connection failure surfaces as returncode 255, but
        # the instance can also disappear between the job-status check and this
        # fetch - e.g. on Kubernetes the pod may be deleted on preemption or
        # teardown, which fails with returncode 1 and a "pods ... not found"
        # error. This read is best-effort, so fall back to the current time
        # instead of crashing the controller.
        logger.warning(
            f'Failed to get the end time from instance {cluster_name} '
            f'(returncode={e.returncode}); assuming the instance was '
            f'preempted or torn down. stderr: {e.detailed_reason}')
        return time.time()
    except (grpc.RpcError, grpc.FutureTimeoutError) as e:
        if (isinstance(e, grpc.RpcError) and e.code() in [
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED,
        ]) or isinstance(e, grpc.FutureTimeoutError):
            # Failed to connect - probably the instance was preempted since the
            # job completed. We shouldn't crash here, so just log and use the
            # current time.
            logger.info(f'Failed to connect to the instance {cluster_name} '
                        'since the job completed. Assuming the instance '
                        'was preempted.')
            return time.time()
        else:
            raise


# The jobs controller records the setting once at start, before it enters any
# job's context: inside a job's context, the config is that job's snapshot from
# submission time, which would keep an old `true` alive after an administrator
# turned callbacks off. A consolidation-mode controller restarts with the
# server; a controller on its own cluster always allows callbacks (see
# event_callbacks_allowed).
_controller_event_callbacks_allowed: Optional[bool] = None

_EVENT_CALLBACK_DEPRECATION_MESSAGE = (
    'Managed job `event_callback` is deprecated and will be removed in a '
    'future release.')


def record_controller_event_callback_policy() -> None:
    """Called by the jobs controller at start, outside any job context."""
    global _controller_event_callbacks_allowed
    _controller_event_callbacks_allowed = event_callbacks_allowed()
    logger.info('Managed job event callbacks allowed: '
                f'{_controller_event_callbacks_allowed}')


def event_callbacks_allowed() -> bool:
    """Whether managed-job event callbacks (`event_callback`) may run.

    `event_callback` is deprecated. It is off by default and an API server
    administrator can opt in with `jobs.allow_event_callback: true` in the
    server config.

    In the API server, and in the jobs controllers it runs (consolidation
    mode), this is ``jobs.allow_event_callback`` from the server config
    (default: off). Those controllers restart with the server, so they always
    see its current setting.

    A jobs controller on its own cluster always allows callbacks. The API
    server already checked each of its jobs when it was submitted, and the
    controller's own copy of the config is from when the controller was
    created, so it may not match the server's current setting.
    """
    # Same check as sky.server.common.is_running_in_api_server: the API server
    # and the controllers it spawns have this variable; a controller on its
    # own cluster does not.
    if os.environ.get(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
        return True
    return bool(
        skypilot_config.get_nested(('jobs', 'allow_event_callback'), False))


def check_event_callbacks_allowed(dag: 'sky.Dag') -> None:
    """Checks a managed job submission that sets `event_callback`.

    Rejects the job when event callbacks are not enabled on the API server,
    and logs a deprecation warning when they are.
    """
    if not any(task.event_callback for task in dag.tasks):
        return
    if not event_callbacks_allowed():
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                f'{_EVENT_CALLBACK_DEPRECATION_MESSAGE} It is disabled on '
                'this API server. An administrator can enable it by setting '
                '`jobs.allow_event_callback: true` in the API server config.')
    logger.warning(_EVENT_CALLBACK_DEPRECATION_MESSAGE)


def event_callback_func(
        job_id: int, task_id: Optional[int],
        task: Optional['sky.Task']) -> managed_job_state.AsyncCallbackType:
    """Run event callback for the task."""

    def callback_func(status: str):
        event_callback = task.event_callback if task else None
        if event_callback is None or task is None:
            return
        allowed = (_controller_event_callbacks_allowed
                   if _controller_event_callbacks_allowed is not None else
                   event_callbacks_allowed())
        if not allowed:
            # Covers jobs submitted before callbacks were disabled.
            logger.warning(
                f'Skipping the event callback of managed job {job_id} for '
                f'{status!r}: event callbacks are not enabled '
                '(`jobs.allow_event_callback`).')
            return
        event_callback = event_callback.strip()
        pool = managed_job_state.get_pool_from_job_id(job_id)
        if pool is not None:
            cluster_name, _ = (managed_job_state.get_pool_submit_info(job_id))
        else:
            cluster_name = generate_managed_job_cluster_name(
                task.name, job_id) if task.name else None
        logger.info(f'=== START: event callback for {status!r} ===')
        log_path = os.path.join(constants.SKY_LOGS_DIRECTORY,
                                'managed_job_event',
                                f'jobs-callback-{job_id}-{task_id}.log')
        env_vars = task.envs.copy() if task.envs else {}
        env_vars.update(
            dict(
                SKYPILOT_TASK_ID=str(
                    task.envs.get(constants.TASK_ID_ENV_VAR, 'N.A.')),
                SKYPILOT_TASK_IDS=str(
                    task.envs.get(constants.TASK_ID_LIST_ENV_VAR, 'N.A.')),
                TASK_ID=str(task_id),
                JOB_ID=str(job_id),
                JOB_STATUS=status,
                CLUSTER_NAME=cluster_name or '',
                TASK_NAME=task.name or '',
                # TODO(MaoZiming): Future event type Job or Spot.
                EVENT_TYPE='Spot'))
        result = log_lib.run_bash_command_with_log(bash_command=event_callback,
                                                   log_path=log_path,
                                                   env_vars=env_vars)
        logger.info(
            f'Bash:{event_callback},log_path:{log_path},result:{result}')
        logger.info(f'=== END: event callback for {status!r} ===')

    async def async_callback_func(status: str):
        return await asyncio.to_thread(callback_func, status)

    return async_callback_func


# ======== user functions ========


def _full_traceback() -> str:
    """Capture the full traceback, bypassing any tracebacklimit."""
    with ux_utils.enable_traceback():
        return traceback.format_exc()


@contextlib.contextmanager
def _catch_to_errors(errors: List[Dict[str, str]], component: str,
                     resource: str):
    """Catch exceptions and append to errors list with traceback."""
    try:
        yield
    except Exception as e:  # pylint: disable=broad-except
        errors.append({
            'component': component,
            'resource': resource,
            'error': str(e),
            'traceback': _full_traceback(),
        })


def collect_debug_dump_manifest(job_ids: List[int]) -> Dict[str, Any]:
    """Collect a debug dump manifest from the controller.

    This function runs ON the controller via CodeGen/SSH. It gathers small
    DB-derived data inline (as JSON strings) and returns remote file paths
    for large log files (to be rsynced by the caller).

    Returns:
        Dict with:
          'inline_data': list of {'relative_path': str, 'content': str}
          'file_paths': list of {'remote_path': str, 'relative_path': str}
          'errors': list of {'component': str, 'resource': str, 'error': str}
    """
    inline_data: List[Dict[str, str]] = []
    file_paths: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []

    # Collect per-job data in parallel
    with concurrent.futures.ThreadPoolExecutor() as executor:
        results = list(executor.map(_collect_job_debug_manifest, job_ids))

    # Merge results and collect cluster info for unique clusters
    seen_cluster_names: Set[str] = set()
    seen_controller_uuids: Set[str] = set()
    for job_id, (job_inline, job_files, job_errors, cluster_names,
                 controller_uuids) in zip(job_ids, results):
        inline_data.extend(job_inline)
        file_paths.extend(job_files)
        errors.extend(job_errors)
        seen_controller_uuids.update(controller_uuids)
        for cluster_name in cluster_names:
            if cluster_name not in seen_cluster_names:
                seen_cluster_names.add(cluster_name)
                job_prefix = f'managed_jobs/{job_id}'
                _collect_cluster_debug_manifest(cluster_name, job_prefix,
                                                inline_data, file_paths, errors)

    # Collect controller system log paths (shared, not per-job). Scope to
    # the controllers that actually ran the requested jobs — globbing the
    # whole directory would drag in thousands of unrelated controller
    # processes' logs.
    _collect_controller_system_log_paths(file_paths, errors,
                                         seen_controller_uuids)

    # Submission logs (submit-job-*.log): each records the "Started N
    # controllers" count for one submission (the controller over-count
    # signal), scoped to the requested jobs like the controller_system
    # logs above.
    _collect_controller_submit_log_paths(file_paths, errors, job_ids)

    return {
        'inline_data': inline_data,
        'file_paths': file_paths,
        'errors': errors,
    }


def _collect_job_debug_manifest(
    job_id: int,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[Dict[str, str]],
           List[str], Set[str]]:
    """Collect debug manifest entries for a single managed job.

    Returns:
        (inline_data, file_paths, errors, cluster_names, controller_uuids)
        for this job. ``cluster_names`` are the underlying cluster name(s)
        of the job's tasks (a multi-task pipeline launches one cluster per
        task). ``controller_uuids`` is the set of parent controller
        UUIDs that ran this job (empty if no <jobid>.log exists yet or the
        log doesn't contain the marker — e.g., the job never started).
    """
    inline_data: List[Dict[str, str]] = []
    file_paths: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []
    controller_uuids: Set[str] = set()
    job_prefix = f'managed_jobs/{job_id}'

    # 1. Controller log for this job (FILE — needs rsync). Also parse its
    # head for "From controller <UUID>" so the caller can scope the
    # shared controller_system/*.log set to only the controllers that
    # actually ran this job.
    with _catch_to_errors(errors, 'managed_jobs', f'{job_id}/controller_log'):
        controller_logs_dir = runtime_utils.expanduser_path(
            pathlib.Path(managed_job_constants.JOBS_CONTROLLER_LOGS_DIR))
        log_file = controller_logs_dir / f'{job_id}.log'
        if log_file.is_file():
            file_paths.append({
                'remote_path': str(log_file),
                'relative_path': f'{job_prefix}/{job_id}.log',
            })
            try:
                # Stream the file line by line: HA recovery appends a
                # fresh "From controller <UUID>" line after the prior
                # controller's entire output, which can be many MB into
                # the file. Bounded memory regardless of file size.
                with open(log_file, 'r', encoding='utf-8',
                          errors='replace') as f:
                    for line in f:
                        match = _CONTROLLER_UUID_LOG_RE.search(line)
                        if match is not None:
                            controller_uuids.add(match.group(1))
            except OSError:
                # File disappeared / unreadable between is_file() and open;
                # leave controller_uuids unchanged.
                pass

    # 2. Job info from DB (inline — small data)
    with _catch_to_errors(errors, 'managed_jobs', f'{job_id}/job_info'):
        tasks = managed_job_state.get_managed_job_tasks(job_id)
        if tasks:
            for t in tasks:
                debug_dump_helpers.redact_managed_job_record(t)
            inline_data.append({
                'relative_path': f'{job_prefix}/job_info.json',
                'content': json.dumps(tasks, indent=2, default=str),
            })

    # 3. Job events from DB (inline — small data)
    with _catch_to_errors(errors, 'managed_jobs', f'{job_id}/events'):
        events = managed_job_state.get_job_events(job_id, limit=1000)
        if events:
            serializable_events = []
            for e in events:
                serializable_events.append({
                    'spot_job_id': e.get('spot_job_id'),
                    'task_id': e.get('task_id'),
                    'new_status': str(e.get('new_status')),
                    'code': e.get('code'),
                    'reason': e.get('reason'),
                    'timestamp': str(e.get('timestamp')),
                })
            inline_data.append({
                'relative_path': f'{job_prefix}/job_events.json',
                'content': json.dumps(serializable_events,
                                      indent=2,
                                      default=str),
            })

    # 4. Job run logs (FILE — needs rsync)
    with _catch_to_errors(errors, 'managed_jobs', f'{job_id}/run_logs'):
        task_info = managed_job_state.get_all_task_ids_names_statuses_logs(
            job_id)
        for task_idx, (_, _, _, local_log_file, _) in enumerate(task_info):
            if local_log_file and os.path.exists(local_log_file):
                suffix = f'_task{task_idx}' if len(task_info) > 1 else ''
                file_paths.append({
                    'remote_path': str(pathlib.Path(local_log_file)),
                    'relative_path': f'{job_prefix}/run{suffix}.log',
                })

    # 5. Resolve cluster name(s) (cluster info collected in caller for
    # dedup). A pool job records its assigned worker; a non-pool job uses
    # a deterministic per-task cluster name (a multi-task pipeline
    # launches one cluster per task, so there can be several).
    cluster_names: List[str] = []
    with _catch_to_errors(errors, 'managed_jobs', f'{job_id}/cluster_info'):
        pool_cluster_name, _ = managed_job_state.get_pool_submit_info(job_id)
        if pool_cluster_name is not None:
            cluster_names.append(pool_cluster_name)
        else:
            # Fall back to the generated per-task names
            task_info = managed_job_state.get_all_task_ids_names_statuses_logs(
                job_id)
            for _, task_name, _, _, _ in task_info:
                cluster_names.append(
                    generate_managed_job_cluster_name(task_name, job_id))
            # De-duplicate while preserving order.
            cluster_names = list(dict.fromkeys(cluster_names))

    return inline_data, file_paths, errors, cluster_names, controller_uuids


def _collect_cluster_debug_manifest(cluster_name: str, job_prefix: str,
                                    inline_data: List[Dict[str, str]],
                                    file_paths: List[Dict[str, str]],
                                    errors: List[Dict[str, str]]) -> None:
    """Collect cluster info, history, events, and the provision log for a
    managed job's cluster.

    Cluster history and events outlive the cluster row, so this still
    produces data for terminated clusters (the normal state for a finished
    managed job's cluster).
    """
    cluster_prefix = f'{job_prefix}/clusters/{cluster_name}'

    with _catch_to_errors(errors, 'managed_jobs',
                          f'{cluster_name}/cluster_info'):
        for filename, content in debug_dump_helpers.get_cluster_dump_data(
                cluster_name):
            inline_data.append({
                'relative_path': f'{cluster_prefix}/{filename}',
                'content': json.dumps(content, indent=2, default=str),
            })

    # Provision log (FILE — needs rsync). The path is recorded in cluster
    # history, so this also works for terminated clusters.
    with _catch_to_errors(errors, 'managed_jobs',
                          f'{cluster_name}/provision_log'):
        provision_log_path = (
            global_user_state.get_cluster_history_provision_log_path(
                cluster_name))
        if provision_log_path:
            provision_log = pathlib.Path(provision_log_path).expanduser()
            if provision_log.is_file():
                file_paths.append({
                    'remote_path': str(provision_log),
                    'relative_path': f'{cluster_prefix}/provision.log',
                })


def _collect_controller_system_log_paths(file_paths: List[Dict[str, str]],
                                         errors: List[Dict[str, str]],
                                         relevant_uuids: Set[str]) -> None:
    """Collect controller system log file paths (controller_*.log files).

    Only the controllers whose UUIDs appear in ``relevant_uuids`` are
    included. UUIDs are sourced from "From controller <UUID>" lines in
    each requested job's <jobid>.log (see _collect_job_debug_manifest).
    If ``relevant_uuids`` is empty (no requested job has a log yet, or
    none of them recorded a controller marker), no controller_system
    files are included — we do not fall back to globbing.
    """
    if not relevant_uuids:
        return
    with _catch_to_errors(errors, 'managed_jobs', 'controller_system/logs'):
        controller_logs_dir = runtime_utils.expanduser_path(
            pathlib.Path(managed_job_constants.JOBS_CONTROLLER_LOGS_DIR))
        if not controller_logs_dir.exists():
            return
        for uuid_str in relevant_uuids:
            log_file = controller_logs_dir / f'controller_{uuid_str}.log'
            if log_file.is_file():
                file_paths.append({
                    'remote_path': str(log_file),
                    'relative_path': f'managed_jobs/controller_system/'
                                     f'{log_file.name}',
                })


def _parse_submit_log_job_ranges(job_ids_str: str) -> List[Tuple[int, int]]:
    """Parse a submit-job log filename's id portion into inclusive ranges.

    The id portion is a single id (``584``) or the submission's inclusive id
    span (``580-588``); logs written by older versions may hold a
    comma-separated list of either. Returned as (start, end) tuples. Ranges
    are kept intact rather than expanded into a set of ints -- a filename
    like ``submit-job-1-100000000.log`` would otherwise blow up memory.
    Raises ValueError on an unrecognized or inverted range so the caller can
    skip the file.
    """
    ranges: List[Tuple[int, int]] = []
    for token in job_ids_str.split(','):
        token = token.strip()
        if not token:
            continue
        if '-' in token:
            start_str, _, end_str = token.partition('-')
            start, end = int(start_str), int(end_str)
            if start > end:
                raise ValueError(f'Inverted range: {token!r}')
            ranges.append((start, end))
        else:
            val = int(token)
            ranges.append((val, val))
    return ranges


def _collect_controller_submit_log_paths(file_paths: List[Dict[str, str]],
                                         errors: List[Dict[str, str]],
                                         job_ids: List[int]) -> None:
    """Collect managed-job submission log file paths (submit-job-*.log).

    Each submission writes ``~/sky_logs/managed_jobs/submit-job-<ids>.log``
    (see sky.jobs.server.core), where ``<ids>`` is the span of the
    submission's job ids. The span of an interleaved batch also covers ids
    of concurrent submissions, so a dump may include their logs too. This
    per-submission log records the "Started N controllers" count -- the
    over-count signal that pins leaked controllers to a specific submission
    -- and is not reconstructable from the per-job ``<jobid>.log`` or
    ``job_info``.

    Consolidation mode only: ``submit-job-*.log`` is written solely by
    ``_consolidated_launch``. In non-consolidation mode the submission runs as a
    Ray job on the controller cluster and its output goes to
    ``~/sky_logs/managed_jobs/job-id-<N>/controller.log`` (what ``sky jobs logs
    --controller`` downloads), which this path does not collect -- so the glob
    below simply finds nothing. The over-count signal is not lost, though:
    ``maybe_start_controllers`` also runs in the controller skylet's
    reconciliation loop, logging "Started N controllers" to the controller
    cluster's ``skylet.log``, which the dump already collects.
    TODO(ishankaul1): also collect controller.log for non-consolidation mode.

    Scoped to ``job_ids``: we list ``submit-job-*.log`` but only collect
    submissions whose id span covers a requested job. Unlike
    _collect_controller_system_log_paths -- which builds exact
    ``controller_<uuid>.log`` paths from the relevant UUID set and never lists
    the directory -- a job id cannot be mapped back to its submission filename
    without listing: the job may have been submitted in a multi-job batch whose
    file is range-named (e.g. ``submit-job-580-588.log``). So the listing is
    unavoidable; what stays bounded is the expensive part -- the set of files
    rsynced -- not the directory scan.
    """
    requested = set(job_ids)
    if not requested:
        return
    prefix, suffix = 'submit-job-', '.log'
    with _catch_to_errors(errors, 'managed_jobs', 'controller_submit_logs'):
        submit_logs_dir = (
            pathlib.Path(constants.SKY_LOGS_DIRECTORY).expanduser() /
            'managed_jobs')
        if not submit_logs_dir.is_dir():
            return
        for log_file in submit_logs_dir.glob(f'{prefix}*{suffix}'):
            if not log_file.is_file():
                continue
            ids_str = log_file.name[len(prefix):-len(suffix)]
            try:
                submission_ranges = _parse_submit_log_job_ranges(ids_str)
            except ValueError:
                # The only writer is sky.jobs.server.core with a fixed format,
                # so an unparseable name is unexpected -- surface it rather than
                # silently guess which jobs the submission covered.
                logger.warning('Skipping submit-job log with unrecognized '
                               f'name: {log_file.name}')
                continue
            # Test if any requested job id is in the submission ranges.
            # Requests and submission ranges are likely small,
            # so nested check is likely OK.
            # TODO (ishankaul1) - Add a more efficient check if needed.
            if any(start <= req <= end
                   for start, end in submission_ranges
                   for req in requested):
                file_paths.append({
                    'remote_path': str(log_file),
                    'relative_path': f'managed_jobs/controller_submit_logs/'
                                     f'{log_file.name}',
                })


def generate_managed_job_cluster_name(task_name: str, job_id: int) -> str:
    """Generate managed job cluster name."""
    # Truncate the task name to 30 chars to avoid the cluster name being too
    # long after appending the job id, which will cause another truncation in
    # the underlying sky.launch, hiding the `job_id` in the cluster name.
    cluster_name = common_utils.make_cluster_name_on_cloud(
        task_name,
        managed_job_constants.JOBS_CLUSTER_NAME_PREFIX_LENGTH,
        add_user_hash=False)
    return f'{cluster_name}-{job_id}'


# Managed-job queue fields by the controller SKYLET_VERSION that introduced
# them. A remote controller older than that version has no such column and
# rejects a request naming it, so the server strips them before asking over
# gRPC (the legacy codegen path does the same on the controller itself, keyed
# on MANAGED_JOBS_VERSION).
_JOB_FIELDS_BY_MIN_CONTROLLER_VERSION = {
    41: frozenset({'root_job_id', 'parent_job_id', 'parent_task_id'}),
    42: frozenset({'dynamic_task_index'}),
}


def queue_fields_need_controller_version(fields: Optional[List[str]]) -> bool:
    """Whether ``fields`` names any queue field some controller versions lack,
    so the caller has to ask the controller's version before requesting them.
    ``None`` (all fields) is interpreted by the controller itself and needs no
    check."""
    if fields is None:
        return False
    return any(f in versioned
               for versioned in _JOB_FIELDS_BY_MIN_CONTROLLER_VERSION.values()
               for f in fields)


def fields_for_controller(
        fields: Optional[List[str]],
        controller_version: Optional[str]) -> Optional[List[str]]:
    """Drop queue fields a remote controller of ``controller_version`` (its
    SKYLET_VERSION string) does not know. Unknown/unparsable versions strip
    nothing, so a newer controller is never under-asked."""
    if fields is None or controller_version is None:
        return fields
    try:
        version = int(controller_version)
    except (TypeError, ValueError):
        return fields
    unsupported: set = set()
    for min_version, new_fields in _JOB_FIELDS_BY_MIN_CONTROLLER_VERSION.items(
    ):
        if version < min_version:
            unsupported |= new_fields
    if not unsupported:
        return fields
    return [f for f in fields if f not in unsupported]


@dataclasses.dataclass
class CancelRequestInfo:
    """Who asked for a cancellation, and under which API request.

    Recorded in the job's event log so the events table tells a
    user-requested cancel (and which user asked for it) apart from an
    internal one, e.g. a job group tearing down its auxiliary jobs.

    The fields are all optional because the identity is not always
    knowable: an old client/controller does not send it, and a cancel that
    does not originate from an API request has no requester at all.
    """
    user_hash: Optional[str] = None
    user_name: Optional[str] = None
    request_id: Optional[str] = None
    # Why SkyPilot itself cancelled the job, when no user asked for it (e.g.
    # a job group sweeping the jobs launched from it once its primary tasks
    # finished). Appended to the event reason.
    note: Optional[str] = None

    @classmethod
    def from_request_context(cls) -> Optional['CancelRequestInfo']:
        """Build from the ambient API request context, or None if there is none.

        Only a server-side request execution has a request context (see
        ``common_utils.set_request_context``). On a controller -- where the
        cancel arrives over gRPC or as generated code -- it is unset, and the
        requester has to be passed in explicitly instead.
        """
        if not common_utils.is_in_request_context():
            return None
        user = common_utils.get_current_user()
        return cls(user_hash=user.id,
                   user_name=user.name,
                   request_id=common_utils.get_current_request_id())

    def event_reason(self) -> Optional[str]:
        """The job-event reason for this cancel request.

        None when nothing identifying is known, so the caller can skip
        writing an event that would say nothing.
        """
        # The hash is the fallback identity: a user row (and so the display
        # name) may be missing on the controller side.
        who = self.user_name or self.user_hash
        if who is None and self.request_id is None and self.note is None:
            return None
        # The queue finds this event by its prefix to surface the requester
        # in the job's `details` (see
        # managed_job_state.get_cancel_request_reasons).
        prefix = managed_job_state.CANCEL_REQUESTED_EVENT_REASON_PREFIX
        if who is not None:
            reason = f'{prefix} by user {who}'
        else:
            reason = prefix
        if self.request_id is not None:
            reason += f' (request ID: {self.request_id})'
        if self.note is not None:
            reason += f' {self.note}'
        return reason


def _record_cancel_request_event(job_id: int, reason: Optional[str]) -> None:
    """Append the cancel-request event to a job's event log, best-effort.

    Written before the cancellation is acted on, so the events table
    attributes the request even if the job reaches a terminal state (or the
    signal write fails) immediately after. A failure to record must never
    fail the cancellation itself -- this is an audit trail, not state.
    """
    if reason is None:
        return
    try:
        managed_job_state.add_job_event(
            job_id, None, managed_job_state.ManagedJobStatus.CANCELLING, reason)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to record the cancel request event for job '
                       f'{job_id}: {common_utils.format_exception(e)}')


@dataclasses.dataclass(frozen=True)
class _LaunchedFrom:
    """The jobs launched under a set of requested jobs, at any depth.

    ``subtree_job_ids``: a FLAT list of every descendant of any requested
    id (children, grandchildren, ...), parents before children, with the
    requested ids themselves left out.

    Per id in that list, for the event log of a cascaded cancel:
    ``cancelled_with[id]``: the REQUESTED id whose subtree it is in (what the
    user actually cancelled); ``direct_parent_of[id]``: the ONE job that
    launched it. Neither is a children map.
    """
    subtree_job_ids: List[int]
    cancelled_with: Dict[int, int]
    direct_parent_of: Dict[int, int]


def _jobs_launched_from(job_ids: List[int]) -> _LaunchedFrom:
    """Every job launched under any of ``job_ids``, at any depth.

    One query fetches the parent edges of the whole tree(s) the ids belong
    to; the subtrees are then walked in memory, so depth never costs another
    round trip.
    """
    children_of: Dict[int, List[int]] = collections.defaultdict(list)
    for job_id, parent_job_id in managed_job_state.get_jobs_launched_from(
            job_ids):
        if parent_job_id is not None:
            children_of[parent_job_id].append(job_id)
    requested = set(job_ids)
    subtree_job_ids: List[int] = []
    cancelled_with: Dict[int, int] = {}
    direct_parent_of: Dict[int, int] = {}
    # (job, the requested id whose subtree we are walking)
    frontier = [(job_id, job_id) for job_id in job_ids]
    while frontier:
        next_frontier: List[Tuple[int, int]] = []
        for job_id, requested_root in frontier:
            for child in children_of.get(job_id, []):
                if child in requested or child in direct_parent_of:
                    continue
                direct_parent_of[child] = job_id
                cancelled_with[child] = requested_root
                subtree_job_ids.append(child)
                next_frontier.append((child, requested_root))
        frontier = next_frontier
    return _LaunchedFrom(subtree_job_ids, cancelled_with, direct_parent_of)


def cancel_jobs_by_id(job_ids: Optional[List[int]],
                      all_users: bool = False,
                      current_workspace: Optional[str] = None,
                      user_hash: Optional[str] = None,
                      graceful: bool = False,
                      graceful_timeout: Optional[int] = None,
                      cancel_request_info: Optional[CancelRequestInfo] = None,
                      cancel_launched_from: bool = True) -> str:
    """Cancel jobs by id.

    If job_ids is None, cancel all of the user's jobs, or with all_users,
    every job in the current workspace.

    Args:
        cancel_request_info: who requested the cancellation, recorded in each
            job's event log. Defaults to the ambient API request context,
            which is only set when this runs in-process on the API server
            (consolidation mode); a remote controller gets it passed in.
        cancel_launched_from: also cancel every job launched under the given
            ids, at any depth (the default: cancelling a job takes its
            tree). False when the caller already holds the full list, e.g.
            the controller sweep.
    """
    if current_workspace is None:
        current_workspace = constants.SKYPILOT_DEFAULT_WORKSPACE
    if job_ids is None:
        # All users' jobs: only the active workspace's, so the reply never
        # lists ids from other workspaces. Own jobs keep the skipped hint.
        job_ids = managed_job_state.get_nonterminal_job_ids_by_name(
            None,
            user_hash,
            all_users,
            workspaces={current_workspace} if all_users else None)
    job_ids = list(set(job_ids))
    if not job_ids:
        return 'No job to cancel.'

    # Cancelling a job takes every job launched under it, at any depth: a
    # job launched from inside a managed job records that job as its parent
    # (dynamic job group members). The requested ids come first so the
    # result message leads with what the caller asked for. A parent that is
    # already terminal is skipped below like any other terminal job, but its
    # still-running descendants are cancelled all the same.
    requested_job_ids = set(job_ids)
    launched_from = _LaunchedFrom([], {}, {})
    if cancel_launched_from:
        # Expand only the requested jobs the caller may act on. Workspace is
        # the authorization boundary; a job outside it is reported below by
        # the id the caller supplied, and its tree must not be walked (the
        # walk would surface its descendants' ids in that report).
        expandable = [
            job_id for job_id in job_ids
            if managed_job_state.get_status(job_id) is not None and
            (current_workspace is None or
             managed_job_state.get_workspace(job_id) == current_workspace)
        ]
        if expandable:
            launched_from = _jobs_launched_from(expandable)
    descendant_job_ids = launched_from.subtree_job_ids
    job_ids = job_ids + descendant_job_ids

    if cancel_request_info is None:
        cancel_request_info = CancelRequestInfo.from_request_context()
    cancel_event_reason = (cancel_request_info.event_reason()
                           if cancel_request_info is not None else None)

    def _event_reason_for(job_id: int) -> Optional[str]:
        """The requester's reason, plus which job a descendant went down with.

        A cascaded cancel is always recorded, even when the requester is
        unknown: the child's event log must say the cancel came from an
        ancestor rather than look like a spontaneous CANCELLING. It names the
        job the caller actually cancelled and, when different, the job that
        launched this one.
        """
        if job_id in requested_job_ids:
            return cancel_event_reason
        base = (cancel_event_reason if cancel_event_reason is not None else
                managed_job_state.CANCEL_REQUESTED_EVENT_REASON_PREFIX)
        cancelled_job_id = launched_from.cancelled_with[job_id]
        launcher_job_id = launched_from.direct_parent_of[job_id]
        if launcher_job_id == cancelled_job_id:
            return f'{base} (cancelled with job {cancelled_job_id})'
        return (f'{base} (cancelled with job {cancelled_job_id}, launched '
                f'from job {launcher_job_id})')

    cancelled_job_ids: List[int] = []
    wrong_workspace_job_ids: List[int] = []
    for job_id in job_ids:
        # Check the status of the managed job status. If it is in
        # terminal state, we can safely skip it.
        job_status = managed_job_state.get_status(job_id)
        if job_status is None:
            logger.info(f'Job {job_id} not found. Skipped.')
            continue

        # Workspace isolation is a permission check and is independent of job
        # status: a job outside the caller's active workspace must not be acted
        # on (or have its state revealed) whether it is pending, running, or
        # already terminal. Enforce it first, before any status-based handling
        # (terminal skip / PENDING short-circuit / signal) below. Kept after the
        # existence check above because a missing job has no workspace to check.
        job_workspace = managed_job_state.get_workspace(job_id)
        if current_workspace is not None and job_workspace != current_workspace:
            wrong_workspace_job_ids.append(job_id)
            continue

        if job_status.is_terminal():
            logger.info(f'Job {job_id} is already in terminal state '
                        f'{job_status.value}. Skipped.')
            continue

        # Attribute the cancellation in the job's event log. Done here, once
        # the job is known to be cancellable and before any of the paths
        # below act on it, so the audit entry precedes the resulting
        # CANCELLING / CANCELLED events.
        _record_cancel_request_event(job_id, _event_reason_for(job_id))

        if job_status == managed_job_state.ManagedJobStatus.PENDING:
            # the "if PENDING" is a short circuit, this will be atomic.
            cancelled = managed_job_state.set_pending_cancelled(job_id)
            if cancelled:
                cancelled_job_ids.append(job_id)
                continue

        update_managed_jobs_statuses(job_id)

        if managed_job_state.is_legacy_controller_process(job_id):
            # The job is running on a legacy single-job controller process.
            # TODO(cooperc): Remove this handling for 0.13.0

            # Send the signal to the jobs controller.
            signal_file = (pathlib.Path(
                managed_job_constants.SIGNAL_FILE_PREFIX.format(job_id)))
            # Filelock is needed to prevent race condition between signal
            # check/removal and signal writing.
            with filelock.FileLock(str(signal_file) + '.lock'):
                with signal_file.open('w', encoding='utf-8') as f:
                    f.write(UserSignal.CANCEL.value)
                    f.flush()
            if graceful:
                logger.warning(f'Job {job_id} is on legacy controller, '
                               'graceful shutdown not supported.')
        else:
            # New controller process.
            content = ''
            if graceful:
                content = _JOBS_GRACEFUL_CANCEL_SIGNAL
                if graceful_timeout is not None:
                    content += f':{graceful_timeout}'
            try:
                cancel_signal.write(job_id, content)
            except OSError as e:
                logger.error(f'Failed to cancel job {job_id}: {e}')
                # Don't add it to the to be cancelled job ids
                continue

        cancelled_job_ids.append(job_id)

    wrong_workspace_job_str = ''
    if wrong_workspace_job_ids:
        plural = 's' if len(wrong_workspace_job_ids) > 1 else ''
        plural_verb = 'are' if len(wrong_workspace_job_ids) > 1 else 'is'
        wrong_workspace_job_str = (
            f' Job{plural} with ID{plural}'
            f' {", ".join(map(str, wrong_workspace_job_ids))} '
            f'{plural_verb} skipped as they are not in the active workspace '
            f'{current_workspace!r}. Check the workspace of the job with: '
            f'sky jobs queue')

    if not cancelled_job_ids:
        return f'No job to cancel.{wrong_workspace_job_str}'
    identity_str = f'Job with ID {cancelled_job_ids[0]} is'
    if len(cancelled_job_ids) > 1:
        cancelled_job_ids_str = ', '.join(map(str, cancelled_job_ids))
        identity_str = f'Jobs with IDs {cancelled_job_ids_str} are'

    cascade_str = ''
    cancelled_descendants = [
        job_id for job_id in cancelled_job_ids if job_id in descendant_job_ids
    ]
    if cancelled_descendants:
        plural = 's' if len(cancelled_descendants) > 1 else ''
        cascade_str = (f' This includes {len(cancelled_descendants)} job'
                       f'{plural} launched from the cancelled job'
                       f'{"s" if len(requested_job_ids) > 1 else ""}.')

    msg = (f'{identity_str} scheduled to be cancelled.{cascade_str}'
           f'{wrong_workspace_job_str}')
    return msg


def cancel_descendant_jobs(job_id: int, note: str) -> str:
    """Cancel every job launched (transitively) from ``job_id``, not the job.

    Used by the controller when a job's primary tasks have all finished:
    jobs launched from it are dynamic auxiliary members and are swept with
    the declared auxiliaries (no termination delay). ``note`` says why, for
    the descendants' event logs.
    """
    subtree_job_ids = _jobs_launched_from([job_id]).subtree_job_ids
    if not subtree_job_ids:
        return 'No job to cancel.'
    # The whole subtree is already in hand, so cancel_jobs_by_id must not
    # fetch and expand it again. Every swept job gets the same reason: it
    # went down because the root finished.
    return cancel_jobs_by_id(
        subtree_job_ids,
        current_workspace=managed_job_state.get_workspace(job_id),
        cancel_request_info=CancelRequestInfo(note=note),
        cancel_launched_from=False)


def cancel_job_by_name(
        job_name: str,
        current_workspace: Optional[str] = None,
        graceful: bool = False,
        graceful_timeout: Optional[int] = None,
        cancel_request_info: Optional[CancelRequestInfo] = None) -> str:
    """Cancel a job by name, looked up in the active workspace only."""
    if current_workspace is None:
        current_workspace = constants.SKYPILOT_DEFAULT_WORKSPACE
    job_ids = managed_job_state.get_nonterminal_job_ids_by_name(
        job_name, workspaces={current_workspace})
    if not job_ids:
        return f'No running job found with name {job_name!r}.'
    if len(job_ids) > 1:
        return (f'{colorama.Fore.RED}Multiple running jobs found '
                f'with name {job_name!r}.\n'
                f'Job IDs: {job_ids}{colorama.Style.RESET_ALL}')
    msg = cancel_jobs_by_id(job_ids,
                            current_workspace=current_workspace,
                            graceful=graceful,
                            graceful_timeout=graceful_timeout,
                            cancel_request_info=cancel_request_info)
    return f'{job_name!r} {msg}'


def cancel_jobs_by_pool(
        pool_name: str,
        current_workspace: Optional[str] = None,
        cancel_request_info: Optional[CancelRequestInfo] = None) -> str:
    """Cancel all jobs in a pool in the active workspace."""
    if current_workspace is None:
        current_workspace = constants.SKYPILOT_DEFAULT_WORKSPACE
    job_ids = managed_job_state.get_nonterminal_job_ids_by_pool(
        pool_name, workspaces={current_workspace})
    if not job_ids:
        return f'No running job found in pool {pool_name!r}.'
    return cancel_jobs_by_id(job_ids,
                             current_workspace=current_workspace,
                             cancel_request_info=cancel_request_info)


def cancel_managed_jobs(
    *,
    name: Optional[str] = None,
    job_ids: Optional[List[int]] = None,
    pool: Optional[str] = None,
    all: bool = False,  # pylint: disable=redefined-builtin
    all_users: bool = False,
    graceful: bool = False,
    graceful_timeout: Optional[int] = None,
    current_workspace: Optional[str] = None,
    user_hash: Optional[str] = None,
    cancel_request_info: Optional[CancelRequestInfo] = None,
) -> str:
    """Dispatch to the correct cancel variant based on selector args.

    One of ``job_ids``/``name``/``pool``/``all``/``all_users`` should be set.
    Precedence:

      - ``all_users`` or ``all`` or ``job_ids`` -> ``cancel_jobs_by_id``
      - ``name`` -> ``cancel_job_by_name``
      - ``pool`` -> ``cancel_jobs_by_pool``

    Single source of truth for the dispatch precedence. Direct callers
    (including plugins registering a custom ``ManagedJobRunner``) invoke
    this function; the codegen path
    (``ManagedJobCodeGen.cancel_managed_jobs``) also references it by
    name on controllers running ``MANAGED_JOBS_VERSION >= 19``.
    """
    if all_users or all or job_ids:
        return cancel_jobs_by_id(
            job_ids,
            all_users=all_users,
            current_workspace=current_workspace,
            user_hash=user_hash,
            graceful=graceful,
            graceful_timeout=graceful_timeout,
            cancel_request_info=cancel_request_info,
        )
    if name is not None:
        return cancel_job_by_name(
            name,
            current_workspace=current_workspace,
            graceful=graceful,
            graceful_timeout=graceful_timeout,
            cancel_request_info=cancel_request_info,
        )
    assert pool is not None, (job_ids, name, pool, all)
    return cancel_jobs_by_pool(
        pool,
        current_workspace=current_workspace,
        cancel_request_info=cancel_request_info,
    )


def controller_log_file_for_job(job_id: int,
                                create_if_not_exists: bool = False) -> str:
    log_dir = runtime_utils.expanduser(
        managed_job_constants.JOBS_CONTROLLER_LOGS_DIR)
    if create_if_not_exists:
        os.makedirs(log_dir, exist_ok=True)
    return os.path.join(log_dir, f'{job_id}.log')


def read_provision_status_from_log(
        log_path: str, pos: int,
        current_msg: Optional[str]) -> Tuple[int, Optional[str]]:
    """Reads rich-status spinner messages relayed into a controller log.

    The jobs controller relays the inner cluster-launch rich-status payloads
    into its per-job log (see ``recovery_strategy._launch``'s
    ``relay_rich_status=True``). This decodes any payloads appended since
    ``pos`` and returns the new read position together with the latest
    provisioning spinner message, so ``sky jobs launch`` / ``sky jobs logs``
    can show the same provisioning progress (e.g. "Preparing SkyPilot runtime
    (1/3)") that ``sky launch`` displays.

    Args:
        log_path: Path to the jobs controller log for the job.
        pos: Byte/character offset to resume reading from (0 on first call).
        current_msg: The previously returned spinner message.

    Returns:
        A tuple ``(new_pos, latest_msg)``. ``latest_msg`` is ``None`` if
        provisioning has not emitted a spinner yet, or if it has finished
        (an EXIT control clears the message).
    """
    msg = current_msg
    try:
        # If the log was truncated or recreated (e.g. controller recovery or a
        # job retry), the saved offset can be past the new EOF; restart from the
        # beginning so following doesn't get stuck reading nothing.
        if os.path.exists(log_path) and pos > os.path.getsize(log_path):
            pos = 0
            msg = None
        with open(log_path, 'r', encoding='utf-8') as f:
            f.seek(pos)
            while True:
                line_start = f.tell()
                line = f.readline()
                if line == '':
                    # EOF.
                    break
                if not line.endswith('\n'):
                    # Partial line still being written; re-read it next time.
                    f.seek(line_start)
                    break
                pos = f.tell()
                is_payload, decoded = message_utils.decode_payload(
                    line, raise_for_mismatch=False)
                if not is_payload:
                    continue
                control, encoded_status = rich_utils.Control.decode(decoded)
                if control in (rich_utils.Control.INIT,
                               rich_utils.Control.UPDATE):
                    # INIT/UPDATE carry the live spinner text.
                    msg = encoded_status
                elif control == rich_utils.Control.EXIT:
                    # The spinner is done.
                    msg = None
                # START/STOP only toggle the spinner's visibility and carry the
                # original (possibly stale) init message rather than the live
                # one: entering a nested status emits UPDATE(nested) then
                # START(original), so updating `msg` on START would revert the
                # headline to the stale text. Leave `msg` unchanged for both.
    except (OSError, ValueError):
        # Best-effort: the log may not exist yet (FileNotFoundError) or be
        # mid-write; never let log following break job-log streaming.
        pass
    return pos, msg


def _is_relayed_status_payload_line(line: str) -> bool:
    """Whether a controller-log line is a relayed rich-status payload.

    With ``relay_rich_status=True``, the jobs controller writes the inner
    cluster launch's encoded rich-status payloads into its per-job log to drive
    the provisioning spinner (see ``read_provision_status_from_log``). These
    encoded ``<sky-payload>`` lines are control-plane only and must be hidden
    from the human-readable ``sky jobs logs --controller`` output.
    """
    is_payload, _ = message_utils.decode_payload(line, raise_for_mismatch=False)
    return is_payload


def _provision_status_headline(provision_msg: str) -> Optional[str]:
    """Returns the blue headline of a provisioning spinner message.

    Provisioning messages from the cluster launch are built by
    ``ux_utils.spinner_message`` and look like
    ``[bold cyan]Preparing SkyPilot runtime (1/3)[/]  <dim log hint>``, where
    the trailing hint is colored with raw ANSI (colorama) codes rather than
    rich markup -- so the message does *not* end at the headline's ``[/]``. We
    keep only the ``[bold cyan]...[/]`` headline and drop the trailing hint, so
    the caller can show it as a secondary detail under the "Waiting for task to
    start" line. Returns ``None`` when the message has no ``[bold cyan]``
    headline, so the caller can show nothing rather than a raw/unstyled message.
    """
    open_tag = '[bold cyan]'
    start = provision_msg.find(open_tag)
    if start == -1:
        return None
    start += len(open_tag)
    # Walk the rich-markup tags after the opening tag, tracking nesting depth,
    # and stop at the ``[/]`` that closes this ``[bold cyan]``. This keeps any
    # nested markup (e.g. ``[bold]X[/]``) inside the headline intact -- instead
    # of truncating at the first ``[/]`` -- and ignores the trailing log hint
    # (which is ANSI-colored and contains no rich tags).
    depth = 1
    for match in re.finditer(r'\[[^\]]*\]', provision_msg[start:]):
        if match.group(0).startswith('[/'):
            depth -= 1
            if depth == 0:
                return provision_msg[start:start + match.start()]
        else:
            depth += 1
    return None


def _parked_launch_reason(job_id: int, task_id: Optional[int]) -> Optional[str]:
    """The status message of a parked cluster launch for this job, if any.

    A launch that parks (``exceptions.ExecutionPausedError``, e.g. waiting on
    a cluster lock) ends its rich status, so the
    provisioning headline relayed into the controller log goes away and the
    waiting line loses the one explanation it had. The parked request keeps
    carrying that explanation in its status message, so read it from there.

    The request being read is co-located in both topologies, which is not
    obvious: under consolidation the controller *is* the API server, and on a
    dedicated controller this code runs on the controller host (the log stream
    gets there via ``ManagedJobCodeGen.stream_logs`` + ``run_on_head``) while
    the controller submits its launches to its own local API server -- see
    ``recovery_strategy.ENV_VARS_TO_CLEAR``, which clears
    ``SKY_API_SERVER_URL_ENV_VAR`` precisely so that a local server is used
    there. So the launch request is in the store this reads, either way.

    Best-effort regardless: any failure (no requests database in this context,
    a schema difference, a concurrent write) returns None, which leaves the
    caller showing exactly what it showed before.
    """
    try:
        task_name = managed_job_state.get_task_name(job_id, task_id or 0)
        if task_name is None:
            return None
        cluster_name = generate_managed_job_cluster_name(task_name, job_id)
        parked = requests_lib.get_request_tasks(
            requests_lib.RequestTaskFilter(
                status=[requests_lib.RequestStatus.WAITING],
                cluster_names=[cluster_name],
                include_request_names=['sky.launch'],
                fields=['status_msg', 'created_at'],
                sort=True,
                limit=1,
            ))
        if not parked:
            return None
        return parked[0].status_msg or None
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Could not read the parked launch reason for job '
                     f'{job_id}: {e}')
        return None


def _live_headline(provision_msg: Optional[str]) -> Optional[str]:
    """The headline of a relayed cluster-launch status, if it has one."""
    if provision_msg is None:
        return None
    return _provision_status_headline(provision_msg)


def _waiting_line_detail(provision_msg: Optional[str],
                         parked_reason: Optional[str]) -> Optional[str]:
    """The detail line shown under "Waiting for task to start", if any.

    A live cluster-launch status wins: its headline is what the job is doing
    right now. When there is none the launch may have parked -- which ends its
    rich status, so nothing is relayed any more -- and then the parked request's
    own message is the only thing that still says what the job waits for.
    """
    headline = _live_headline(provision_msg)
    if headline is not None:
        return headline
    return parked_reason


def _wait_for_persisted_task_logs(job_id: int,
                                  task_id: Optional[int] = None) -> bool:
    """Waits for the controller to persist the logs of a finished job's tasks.

    The controller marks a task SUCCEEDED before it downloads the task's logs
    and records their local path, so a reader that sees SUCCEEDED can be ahead
    of the path. (For a failed task it records the path, if any, before the
    failed status.) Whether it keeps a local copy at all depends on the task's
    placement: it skips the copy only when the logs went to an external store
    that can read them back. Waits until every SUCCEEDED task that ran user
    code (only task_id, if given) has a local log path, the job's schedule
    state is DONE (the controller sets it after it handled the last task's
    logs, copy or not), or _PERSISTED_LOG_WAIT_TIMEOUT_SECONDS pass.

    Returns:
        False if no task of the job (or task_id, if given) ran user code, so
        there are no task logs to print; True otherwise.
    """
    submitted_task_ids = managed_job_state.get_submitted_task_ids(job_id)
    if task_id is not None:
        submitted_task_ids &= {task_id}
    if not submitted_task_ids:
        return False
    deadline = time.time() + _PERSISTED_LOG_WAIT_TIMEOUT_SECONDS
    while time.time() < deadline:
        context_utils.raise_if_canceled()
        task_info = managed_job_state.get_all_task_ids_names_statuses_logs(
            job_id)
        if all(log_file for task_id, _, task_status, log_file, _ in task_info
               if task_status == managed_job_state.ManagedJobStatus.SUCCEEDED
               and task_id in submitted_task_ids):
            return True
        if (managed_job_state.get_job_schedule_state(job_id) ==
                managed_job_state.ManagedJobScheduleState.DONE):
            return True
        time.sleep(1)
    return True


# How often a log-store follow re-reads the task's status.
_STORE_FOLLOW_STATUS_CHECK_SECONDS = 2
# How often to check whether the controller moved past a finished task, or
# brought a recovering task back.
_TASK_ADVANCE_POLL_SECONDS = 1


def _wait_for_task_recovery(job_id: int, task_id: int,
                            status_display: Any) -> bool:
    """Waits while a task recovers; returns whether it is RUNNING again.

    Returns False once the task is terminal or being cancelled.
    """
    status_display.update(
        ux_utils.spinner_message('Waiting for the task to recover'))
    status_display.start()
    try:
        while True:
            context_utils.raise_if_canceled()
            status = managed_job_state.get_job_status_with_task_id(
                job_id, task_id)
            if status == managed_job_state.ManagedJobStatus.RUNNING:
                return True
            if (status is None or status.is_terminal() or
                    status == managed_job_state.ManagedJobStatus.CANCELLING):
                return False
            time.sleep(_TASK_ADVANCE_POLL_SECONDS)
    finally:
        status_display.stop()


def logs_in_external_store(
    handle: Optional['cloud_vm_ray_backend.CloudVmRayResourceHandle']
) -> Tuple[bool, Optional[str]]:
    """Whether a cluster's logs are read back from the external log store.

    They are when a logging agent is configured for the cluster's placement,
    a log reader is registered, and no registered ``LogDeliverySource``
    reports them as undelivered.

    Returns:
        A tuple of whether the store holds the logs, and the source's reason
        when it reports them undelivered (None otherwise).
    """
    agent_cloud: Optional[str] = None
    agent_region: Optional[str] = None
    if handle is not None and handle.launched_resources is not None:
        launched = handle.launched_resources
        if launched.cloud is not None:
            agent_cloud = str(launched.cloud).lower()
        agent_region = launched.region
    if not (logs.is_logging_agent_configured(cloud=agent_cloud,
                                             region=agent_region) and
            logs.get_log_reader() is not None):
        return False, None
    if handle is None:
        return True, None
    reason = LogDeliverySource.undelivered_reason(
        cluster_name=handle.cluster_name,
        cluster_name_on_cloud=handle.cluster_name_on_cloud)
    return reason is None, reason


def _follow_from_log_store(
        job_id: int, task_id: int, task_name: Optional[str],
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
        tail: Optional[int], since: Optional[float]) -> Optional[float]:
    """Follows a running task's logs from the external log store.

    Returns None when the task cannot be followed from the store (its logs do
    not go to a store that can be read back, they are not confirmed to reach
    it, or the reader cannot follow this task) or the reader stops while the
    task is still RUNNING, so the caller streams from the cluster instead.
    Otherwise returns, once the task is no longer RUNNING and its logs were
    read, the time the task was first seen not RUNNING. A recovery may place
    the task's next attempt elsewhere, with its logs in another store, so the
    caller follows again from that time once the task is RUNNING again.
    """
    in_store, reason = logs_in_external_store(handle)
    if not in_store:
        if reason is not None:
            logger.debug(f'Not following job {job_id} task {task_id} from the '
                         f'external log store: {reason}')
        return None
    reader = logs.get_log_reader()
    if reader is None:
        return None

    last_check = 0.0
    left_running_at: Optional[float] = None

    def is_done() -> bool:
        nonlocal last_check, left_running_at
        context_utils.raise_if_canceled()
        if left_running_at is not None:
            return True
        now = time.monotonic()
        if now - last_check < _STORE_FOLLOW_STATUS_CHECK_SECONDS:
            return False
        last_check = now
        # Taken before the read, so a recovered attempt starts after it.
        checked_at = time.time()
        if (managed_job_state.get_job_status_with_task_id(job_id, task_id) !=
                managed_job_state.ManagedJobStatus.RUNNING):
            left_running_at = checked_at
        return left_running_at is not None

    try:
        returncode = reader.follow_managed_job_logs(
            job_id,
            task_id,
            task_name=task_name,
            cluster_name_on_cloud=handle.cluster_name_on_cloud,
            tail=tail or 0,
            since=since,
            is_done=is_done)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to follow job {job_id} logs from the external '
                     f'log store: {e}')
        # The reader may have printed part of the log already, and the
        # cluster stream cannot resume where it stopped.
        print(
            f'{colorama.Fore.YELLOW}Lost the connection to the external '
            f'log store ({e}); streaming from the cluster instead. Lines '
            f'already shown may repeat.{colorama.Style.RESET_ALL}',
            flush=True)
        return None
    if returncode is None:
        return None
    if left_running_at is None:
        # The reader stopped while the task still runs, possibly after
        # printing part of the log.
        print(
            f'{colorama.Fore.YELLOW}The external log store stopped streaming '
            'before the task finished; streaming from the cluster instead. '
            f'Lines already shown may repeat.{colorama.Style.RESET_ALL}',
            flush=True)
        return None
    return left_running_at


def stream_logs_by_id(
        job_id: int,
        follow: bool = True,
        tail: Optional[int] = None,
        tail_offset: Optional[int] = None,
        task: Optional[Union[str, int]] = None) -> Tuple[str, int]:
    """Stream logs by job id.

    Args:
        job_id: The job ID to stream logs for.
        follow: Whether to follow the logs.
        tail: Number of lines to tail from the end of the log file.
        tail_offset: Skip the last ``tail_offset`` lines before applying
            ``tail``. Used by the dashboard live-tail UI to fetch a window
            of older history without re-reading the whole file.
        task: Task identifier to view logs for a specific task in a JobGroup.
            If an int, it is treated as a task ID. If a str, it is treated as
            a task name. If None, logs for all tasks are shown.

    Returns:
        A tuple containing the log message and an exit code based on success or
        failure of the job. 0 if success, 100 if the job failed.
        See exceptions.JobExitCode for possible exit codes.
    """

    # The watchdog detects a dropped `kubectl exec` connection, which only
    # happens when this runs as a subprocess on the controller. Inside a
    # context we are in the API server, where a client disconnect arrives as
    # ctx.cancel() instead, and this thread's own loop has no exit condition:
    # it would outlive the request and accumulate one thread per tail call.
    if context_lib.get() is None:
        log_lib.start_orphan_watchdog()
    return _stream_logs_by_id(job_id,
                              follow=follow,
                              tail=tail,
                              tail_offset=tail_offset,
                              task=task)


def _stream_logs_by_id(job_id: int, follow: bool, tail: Optional[int],
                       tail_offset: Optional[int],
                       task: Optional[Union[str, int]]) -> Tuple[str, int]:
    """Body of stream_logs_by_id, without starting the orphan watchdog."""

    def should_keep_logging(status: managed_job_state.ManagedJobStatus) -> bool:
        # If we see CANCELLING, just exit - we could miss some job logs but the
        # job will be terminated momentarily anyway so we don't really care.
        return (not status.is_terminal() and
                status != managed_job_state.ManagedJobStatus.CANCELLING)

    def matches_task_filter(task_id: int, task_name: str,
                            task_filter: Optional[Union[str, int]]) -> bool:
        """Check if a task matches the task filter.

        If task_filter is an int, it is matched against task_id.
        If task_filter is a str, it is matched against task_name.
        """
        if task_filter is None:
            return True
        if isinstance(task_filter, int):
            return task_id == task_filter
        # task_filter is a str, match by task name
        return task_name == task_filter

    msg = _JOB_WAITING_STATUS_MESSAGE.format(status_str='',
                                             provision_str='',
                                             job_id=job_id)
    status_display = rich_utils.safe_status(msg)
    num_tasks = managed_job_state.get_num_tasks(job_id)

    # Check if job exists - if num_tasks is 0, the job doesn't exist
    if num_tasks == 0:
        return (f'Job {job_id} not found.', exceptions.JobExitCode.NOT_FOUND)

    # Resolve task filter to a specific task_id if provided
    # This is used for running jobs to stream logs from the correct task
    filtered_task_id: Optional[int] = None
    filtered_task_str: Optional[str] = None
    if task is not None:
        task_info = managed_job_state.get_all_task_ids_names_statuses_logs(
            job_id)
        for t_id, t_name, _, _, _ in task_info:
            if matches_task_filter(t_id, t_name, task):
                filtered_task_id = t_id
                filtered_task_str = (f'Task {t_name}({t_id})'
                                     if t_name else f'Task {t_id}')
                break
        if filtered_task_id is None:
            valid_range = f'0-{num_tasks - 1}' if num_tasks > 1 else '0'
            return (f'No task found matching {task!r} in job {job_id}. '
                    f'Valid task IDs are {valid_range}.',
                    exceptions.JobExitCode.NOT_FOUND)

    def status_to_follow() -> Optional[managed_job_state.ManagedJobStatus]:
        """The status that decides whether and where to stream logs.

        With a task filter, this is the task's own status, not the job's. In a
        job group a task can finish while other tasks keep the job RUNNING,
        and the finished task's cluster can be gone by then.
        """
        if filtered_task_id is None:
            return managed_job_state.get_status(job_id)
        return managed_job_state.get_job_status_with_task_id(
            job_id, filtered_task_id)

    def task_id_status_to_follow(
    ) -> Tuple[Optional[int], Optional[managed_job_state.ManagedJobStatus]]:
        """The task to stream, with its status_to_follow."""
        if filtered_task_id is None:
            return managed_job_state.get_latest_task_id_status(job_id)
        return filtered_task_id, status_to_follow()

    runtime_log_result = managed_job_runtime.tail_managed_job_logs(
        job_id=job_id,
        task_id=filtered_task_id,
        follow=follow,
        tail=tail,
        tail_offset=tail_offset)
    if runtime_log_result is not None:
        return '', runtime_log_result

    # Follow the jobs controller log during provisioning so the user sees the
    # same spinner messages that `sky launch` shows. The controller relays the
    # inner cluster-launch rich-status payloads into its per-job log (see
    # recovery_strategy._launch's relay_rich_status=True); here we decode them
    # to drive the single status spinner.
    controller_log_path = controller_log_file_for_job(job_id)
    provision_pos = 0
    provision_msg: Optional[str] = None

    def _latest_provision_status_msg() -> Optional[str]:
        nonlocal provision_pos, provision_msg
        provision_pos, provision_msg = read_provision_status_from_log(
            controller_log_path, provision_pos, provision_msg)
        return provision_msg

    # Whether this tail streamed any task's logs while the task ran, from
    # its cluster or from the log store.
    streamed_from_cluster = False
    # The task to resume following from the log store after it recovered,
    # and the time to resume at.
    resume_task_id: Optional[int] = None
    resume_at: Optional[float] = None
    with status_display:
        prev_msg = msg
        while (managed_job_status := status_to_follow()) is None:
            context_utils.raise_if_canceled()
            time.sleep(1)

        # Show hint about per-task filtering when there are multiple tasks
        if num_tasks > 1 and task is None:
            print(f'{colorama.Fore.CYAN}Hint: This job has {num_tasks} tasks. '
                  f'Use \'sky jobs logs {job_id} TASK\' to view logs for a '
                  f'specific task (TASK can be task ID or name).'
                  f'{colorama.Style.RESET_ALL}')

        if not should_keep_logging(managed_job_status):
            job_msg = ''
            if managed_job_status.is_failed():
                job_msg = ('\nFailure reason: '
                           f'{managed_job_state.get_failure_reason(job_id)}')
            log_file_ever_existed = False
            # Whether a task's logs went to an external store is a per-task,
            # write-time fact: the controller only skips persisting a local
            # copy (leaving local_log_file NULL) when a logging agent forwarded
            # the logs elsewhere (see download_log_and_stream). So we decide the
            # read source per task by the presence of a local file, NOT by the
            # current global logging-agent config -- this keeps read-back
            # working after the agent is disconnected or when serving from a
            # server whose config view differs. When there is no local copy we
            # stream from the registered log reader, mirroring core.tail_logs.
            log_reader = logs.get_log_reader()
            if filtered_task_id is not None and log_reader is None:
                # The task may have just finished while the job runs on. With
                # no log reader the controller's local copy is the only source,
                # so wait for it to record that copy.
                _wait_for_persisted_task_logs(job_id, filtered_task_id)
            task_info = managed_job_state.get_all_task_ids_names_statuses_logs(
                job_id)
            total_tasks = len(task_info)
            # Filter tasks if task filter is specified
            if task is not None:
                task_info = [
                    t for t in task_info
                    if matches_task_filter(t[0], t[1], task)
                ]
                if not task_info:
                    valid_range = (f'0-{total_tasks - 1}'
                                   if total_tasks > 1 else '0')
                    return (f'No task found matching {task!r} in job {job_id}. '
                            f'Valid task IDs are {valid_range}.',
                            exceptions.JobExitCode.NOT_FOUND)
            num_tasks = len(task_info)
            for (task_id, task_name, task_status, log_file,
                 logs_cleaned_at) in task_info:
                if log_file:
                    log_file_ever_existed = True
                    if logs_cleaned_at is not None:
                        ts_str = datetime.fromtimestamp(
                            logs_cleaned_at).strftime('%Y-%m-%d %H:%M:%S')
                        print(f'Task {task_name}({task_id}) log has been '
                              f'cleaned at {ts_str}.')
                        continue
                    task_str = (f'Task {task_name}({task_id})'
                                if task_name else f'Task {task_id}')
                    # Show task header when multiple tasks OR when filtering
                    if num_tasks > 1 or task is not None:
                        print(f'=== {task_str} ===')
                    log_path = os.path.expanduser(log_file)
                    if tail is not None:
                        assert tail > 0
                        # Backward-seek tail: O(tail × line) instead of
                        # scanning the whole file. The previous
                        # `collections.deque(f, maxlen=tail)` scanned every
                        # byte of the cached log, making dashboard log
                        # loading 10+ s for multi-GB cancelled jobs.
                        offset = max(tail_offset or 0, 0)
                        lines, _ = log_lib.tail_lines_from_end(
                            log_path, tail, offset)
                        # Apply the same start-stream-marker filter that
                        # log_lib.tail_logs_iter uses: when the marker
                        # appears in both the head of the file and the
                        # tail window (small log fully covered), filter
                        # so pre-marker boilerplate (Ray INFO lines etc.)
                        # is hidden.
                        with open(log_path, 'r', encoding='utf-8') as peek_f:
                            head_lines = log_lib._peek_head_lines(peek_f)  # type: ignore[attr-defined] # pylint: disable=protected-access
                        start_streaming = (
                            log_lib._should_stream_the_whole_tail_lines(  # type: ignore[attr-defined] # pylint: disable=protected-access
                                head_lines, lines,
                                log_lib.LOG_FILE_START_STREAMING_AT))
                        for line in lines:
                            if log_lib.LOG_FILE_START_STREAMING_AT in line:
                                start_streaming = True
                            if start_streaming:
                                print(line, end='', flush=True)
                    else:
                        with open(log_path, 'r', encoding='utf-8') as f:
                            start_streaming = False
                            for line in f:
                                if (log_lib.LOG_FILE_START_STREAMING_AT
                                        in line):
                                    start_streaming = True
                                if start_streaming:
                                    print(line, end='', flush=True)
                    # Show task finished message for multi-task or filtering
                    if num_tasks > 1 or task is not None:
                        # Add the "Task finished" message for terminal states
                        if task_status.is_terminal():
                            print(ux_utils.finishing_message(
                                f'{task_str} finished '
                                f'(status: {task_status.value}).'),
                                  flush=True)
                elif log_reader is not None:
                    # No local copy was persisted for this task, so its logs
                    # were forwarded to an external store. Stream them back for
                    # this task's ephemeral cluster; the cluster ran exactly one
                    # job, so read the latest indexed one (job_id=None).
                    returncode = None
                    try:
                        pool = managed_job_state.get_pool_from_job_id(job_id)
                        if pool is not None:
                            cluster_name, _ = (
                                managed_job_state.get_pool_submit_info(job_id))
                        else:
                            cluster_name = generate_managed_job_cluster_name(
                                task_name, job_id)
                        if cluster_name is None:
                            # A pool job that was never assigned a cluster has
                            # no logs to read back; fall through to the message.
                            continue
                        task_str = (f'Task {task_name}({task_id})'
                                    if task_name else f'Task {task_id}')
                        if num_tasks > 1 or task is not None:
                            print(f'=== {task_str} ===')
                        returncode = log_reader.read_cluster_job_logs(
                            cluster_name,
                            None,
                            follow=False,
                            tail=tail if tail is not None else 0)
                        if returncode is None:
                            # Not cluster-addressed: retry by managed-job
                            # identity (job_id, task_id). Readers without
                            # managed-job addressing return None again and we
                            # fall through to the terminal-state message.
                            returncode = log_reader.read_managed_job_logs(
                                job_id,
                                task_id,
                                task_name=task_name,
                                follow=False,
                                tail=tail if tail is not None else 0)
                    except Exception as e:  # pylint: disable=broad-except
                        # Surface the failure (streamed to the user via the
                        # request's stdout redirection) and fall through to the
                        # terminal-state message instead of crashing.
                        logger.warning(
                            'Failed to read logs for job %s task %s from the '
                            'external log store: %s', job_id, task_id, e)
                        continue
                    if returncode is None:
                        # No logs in the external store for this task; fall
                        # through to the terminal-state message below.
                        continue
                    log_file_ever_existed = True
                    if num_tasks > 1 or task is not None:
                        if task_status.is_terminal():
                            print(ux_utils.finishing_message(
                                f'{task_str} finished '
                                f'(status: {task_status.value}).'),
                                  flush=True)
            if log_file_ever_existed:
                # With a task filter, managed_job_status is the task's, and
                # the job may still be running.
                overall_job_status = (managed_job_status
                                      if filtered_task_id is None else
                                      managed_job_state.get_status(job_id))
                # Add the "Job finished" message for terminal states
                if (overall_job_status is not None and
                        overall_job_status.is_terminal()):
                    print(ux_utils.finishing_message(
                        f'Job finished (status: {overall_job_status.value}).'),
                          flush=True)
                return '', exceptions.JobExitCode.from_managed_job_status(
                    managed_job_status)
            if log_reader is not None:
                # An external log reader is registered but returned nothing for
                # this job: its logs were not persisted locally and are not (or
                # no longer) in the external store -- e.g. outside the store's
                # retention window, or never captured. When a logging agent is
                # in use, task-log retention is governed by the external store,
                # not by jobs.controller.task_logs_gc_retention_hours.
                return (
                    f'{colorama.Fore.YELLOW}'
                    f'No logs found for job {job_id} in the external log '
                    f'store. The logs may be outside the store\'s retention '
                    f'window or were never captured. For controller logs, '
                    f'run: sky jobs logs --controller {job_id}'
                    f'{colorama.Style.RESET_ALL}'
                    f'{job_msg}',
                    exceptions.JobExitCode.from_managed_job_status(
                        managed_job_status))
            subject = (f'Job {job_id}' if filtered_task_str is None else
                       f'{filtered_task_str} of job {job_id}')
            return (f'{colorama.Fore.YELLOW}'
                    f'{subject} is already in terminal state '
                    f'{managed_job_status.value}. For more details, run: '
                    f'sky jobs logs --controller {job_id}'
                    f'{colorama.Style.RESET_ALL}'
                    f'{job_msg}',
                    exceptions.JobExitCode.from_managed_job_status(
                        managed_job_status))
        # Batch coordinator jobs run inline on the controller — no
        # separate cluster is provisioned. Stream controller logs instead
        # of trying to find a worker cluster handle.
        if managed_job_state.is_batch_job(job_id):
            return stream_logs(job_id,
                               job_name=None,
                               controller=True,
                               follow=follow,
                               tail=tail,
                               tail_offset=tail_offset)

        backend = backends.CloudVmRayBackend()
        latest_task_id, managed_job_status = task_id_status_to_follow()

        # We wait for managed_job_status to be not None above. Once we see that
        # it's not None, we don't expect it to every become None again.
        assert managed_job_status is not None, (job_id, latest_task_id,
                                                managed_job_status)
        assert latest_task_id is not None, (job_id, latest_task_id)
        task_id = latest_task_id

        while should_keep_logging(managed_job_status):
            context_utils.raise_if_canceled()
            handle = None
            job_id_to_tail = None
            if task_id is not None:
                pool = managed_job_state.get_pool_from_job_id(job_id)
                if pool is not None:
                    cluster_name, job_id_to_tail = (
                        managed_job_state.get_pool_submit_info(job_id))
                else:
                    task_name = managed_job_state.get_task_name(job_id, task_id)
                    cluster_name = generate_managed_job_cluster_name(
                        task_name, job_id)
                if cluster_name is not None:
                    handle = global_user_state.get_handle_from_cluster_name(
                        cluster_name)

            # Check the handle: The cluster can be preempted and removed from
            # the table before the managed job state is updated by the
            # controller. In this case, we should skip the logging, and wait for
            # the next round of status check.
            if (handle is None or managed_job_status !=
                    managed_job_state.ManagedJobStatus.RUNNING):
                status_str = ''
                if (managed_job_status is not None and managed_job_status !=
                        managed_job_state.ManagedJobStatus.RUNNING):
                    status_str = f' (status: {managed_job_status.value})'
                logger.debug(
                    f'INFO: The log is not ready yet{status_str}. '
                    f'Waiting for {JOB_STATUS_CHECK_GAP_SECONDS} seconds.')
                # Looked up lazily below: a normally provisioning job has a
                # live headline and never needs it, and this runs once per
                # status check per streaming client.
                parked_reason: Optional[str] = None
                parked_reason_read = False
                # Poll the controller log frequently for provisioning spinner
                # updates, but only re-check the (more expensive) managed job
                # status every JOB_STATUS_CHECK_GAP_SECONDS.
                waited = 0.0
                while True:
                    context_utils.raise_if_canceled()
                    # Keep the "Waiting for task to start" context and append
                    # the live cluster-launch status, so it's clear the job is
                    # waiting on its cluster to be provisioned.
                    provision_msg = _latest_provision_status_msg()
                    if (_live_headline(provision_msg) is None and
                            not parked_reason_read):
                        # Nothing live to show: read the parked reason, once per
                        # status check rather than once per second like this
                        # loop.
                        parked_reason_read = True
                        parked_reason = _parked_launch_reason(job_id, task_id)
                    detail = _waiting_line_detail(provision_msg, parked_reason)
                    provision_str = ('' if detail is None else f'\n  {detail}')
                    msg = _JOB_WAITING_STATUS_MESSAGE.format(
                        status_str=status_str,
                        provision_str=provision_str,
                        job_id=job_id)
                    if msg != prev_msg:
                        status_display.update(msg)
                        prev_msg = msg
                    if waited >= JOB_STATUS_CHECK_GAP_SECONDS:
                        break
                    time.sleep(_PROVISION_LOG_POLL_GAP_SECONDS)
                    waited += _PROVISION_LOG_POLL_GAP_SECONDS
                latest_task_id, managed_job_status = task_id_status_to_follow()
                assert managed_job_status is not None, (job_id, latest_task_id,
                                                        managed_job_status)
                assert latest_task_id is not None, (job_id, latest_task_id)
                task_id = latest_task_id
                continue
            assert (managed_job_status ==
                    managed_job_state.ManagedJobStatus.RUNNING)
            assert isinstance(handle, backends.CloudVmRayResourceHandle), handle
            streamed_from_cluster = True
            status_display.stop()
            if follow and tail_offset is None and pool is None:
                since = resume_at if resume_task_id == task_id else None
                resume_task_id, resume_at = None, None
                left_running_at = _follow_from_log_store(
                    job_id, task_id, task_name, handle, tail, since)
                if left_running_at is not None:
                    if _wait_for_task_recovery(job_id, task_id, status_display):
                        # Look the cluster up again: the recovered attempt
                        # may run elsewhere and log to another store.
                        resume_task_id, resume_at = task_id, left_running_at
                        continue
                    if filtered_task_id is None and task_id < num_tasks - 1:
                        # Keep the finished task's last line above the display.
                        print()
                        status_display.update(
                            ux_utils.spinner_message(
                                f'Waiting for the next task: {task_id + 1}'))
                        status_display.start()
                    # The task finished. Wait for the controller to move on
                    # so the next round does not follow the same task again.
                    while True:
                        context_utils.raise_if_canceled()
                        latest_task_id, managed_job_status = (
                            task_id_status_to_follow())
                        assert managed_job_status is not None, job_id
                        if (latest_task_id != task_id or
                                not should_keep_logging(managed_job_status)):
                            break
                        time.sleep(_TASK_ADVANCE_POLL_SECONDS)
                    if (filtered_task_id is not None or
                            not should_keep_logging(managed_job_status)):
                        break
                    assert latest_task_id is not None, job_id
                    task_id = latest_task_id
                    continue
            returncode = None
            if managed_job_runtime.is_registered():
                returncode = managed_job_runtime.tail_logs(
                    handle,
                    backend=backend,
                    job_id=job_id,
                    task_id=task_id,
                    job_id_on_cluster=job_id_to_tail,
                    follow=follow,
                    tail=tail,
                    tail_offset=tail_offset)
            if returncode is None:
                # OSS default: stream via backend.tail_logs (skylet/SSH/gRPC).
                # require_outputs defaults to False, so the return is int
                # (not Tuple[int, str, str]).
                tail_param = tail if tail is not None else 0
                returncode = typing.cast(
                    int,
                    backend.tail_logs(handle,
                                      job_id=job_id_to_tail,
                                      managed_job_id=job_id,
                                      follow=follow,
                                      tail=tail_param,
                                      tail_offset=tail_offset))
            if returncode in [rc.value for rc in exceptions.JobExitCode]:
                # If the log tailing exits with a known exit code we can safely
                # break the loop because it indicates the tailing process
                # succeeded (even though the real job can be SUCCEEDED or
                # FAILED). We use the status in job queue to show the
                # information, as the ManagedJobStatus is not updated yet.
                job_status: Optional[job_lib.JobStatus] = None
                # handle being non-None implies cluster_name was set.
                assert cluster_name is not None, (job_id, task_id)
                if managed_job_runtime.is_registered():
                    runtime_result = managed_job_runtime.get_job_status(
                        handle, cluster_name, returncode=returncode)
                    if runtime_result is not None:
                        job_status, _ = runtime_result
                if job_status is None:
                    # OSS default: query skylet via backend.
                    job_statuses = backend.get_job_status(handle,
                                                          stream_logs=False)
                    job_status = list(job_statuses.values())[0]
                assert job_status is not None, 'No job found.'
                assert task_id is not None, job_id

                if job_status != job_lib.JobStatus.CANCELLED:
                    if not follow:
                        break

                    # Logs for retrying failed tasks.
                    if (job_status
                            in job_lib.JobStatus.user_code_failure_states()):
                        task_specs = managed_job_state.get_task_specs(
                            job_id, task_id)
                        if task_specs.get('max_restarts_on_errors', 0) == 0:
                            # We don't need to wait for the managed job status
                            # update, as the job is guaranteed to be in terminal
                            # state afterwards.
                            break
                        print()
                        status_display.update(
                            ux_utils.spinner_message(
                                'Waiting for next restart for the failed task'))
                        status_display.start()

                        def is_managed_job_status_updated(
                            status: Optional[managed_job_state.ManagedJobStatus]
                        ) -> bool:
                            """Check if local managed job status reflects remote
                            job failure.

                            Ensures synchronization between remote cluster
                            failure detection (JobStatus.FAILED) and controller
                            retry logic.
                            """
                            return (status !=
                                    managed_job_state.ManagedJobStatus.RUNNING)

                        while not is_managed_job_status_updated(
                                managed_job_status := status_to_follow()):
                            context_utils.raise_if_canceled()
                            time.sleep(JOB_STATUS_CHECK_GAP_SECONDS)
                        assert managed_job_status is not None, (
                            job_id, managed_job_status)
                        continue

                    if task_id == num_tasks - 1:
                        break

                    # If a task filter was specified, we're done with the
                    # specific task - don't wait for other tasks.
                    if filtered_task_id is not None:
                        break

                    # The log for the current job is finished. We need to
                    # wait until next job to be started.
                    logger.debug(
                        f'INFO: Log for the current task ({task_id}) '
                        'is finished. Waiting for the next task\'s log '
                        'to be started.')
                    # Add a newline to avoid the status display below
                    # removing the last line of the task output.
                    print()
                    status_display.update(
                        ux_utils.spinner_message(
                            f'Waiting for the next task: {task_id + 1}'))
                    status_display.start()
                    original_task_id = task_id
                    while True:
                        context_utils.raise_if_canceled()
                        latest_task_id, managed_job_status = (
                            task_id_status_to_follow())
                        if original_task_id != latest_task_id:
                            break
                        time.sleep(JOB_STATUS_CHECK_GAP_SECONDS)
                    assert managed_job_status is not None, (job_id,
                                                            latest_task_id,
                                                            managed_job_status)
                    assert latest_task_id is not None, (job_id, latest_task_id)
                    task_id = latest_task_id
                    continue

                # The job can be cancelled by the user or the controller (when
                # the cluster is partially preempted).
                logger.debug(
                    'INFO: Job is cancelled. Waiting for the status update in '
                    f'{JOB_STATUS_CHECK_GAP_SECONDS} seconds.')
            else:
                logger.debug(
                    f'INFO: (Log streaming) Got return code {returncode}. '
                    f'Retrying in {JOB_STATUS_CHECK_GAP_SECONDS} seconds.')
            # Finish early if the managed job status is already in terminal
            # state.
            managed_job_status = status_to_follow()
            assert managed_job_status is not None, job_id
            if not should_keep_logging(managed_job_status):
                break
            logger.info(f'{colorama.Fore.YELLOW}The job cluster is preempted '
                        f'or failed.{colorama.Style.RESET_ALL}')
            msg = _JOB_CANCELLED_MESSAGE
            status_display.update(msg)
            prev_msg = msg
            status_display.start()
            # If the tailing fails, it is likely that the cluster fails, so we
            # wait a while to make sure the managed job state is updated by the
            # controller, and check the managed job queue again.
            # Wait a bit longer than the controller, so as to make sure the
            # managed job state is updated.
            context_utils.raise_if_canceled()
            time.sleep(3 * JOB_STATUS_CHECK_GAP_SECONDS)
            managed_job_status = status_to_follow()
            assert managed_job_status is not None, (job_id, managed_job_status)

    # The managed_job_status may not be in terminal status yet, since the
    # controller has not updated the managed job state yet. We wait for a while,
    # until the managed job state is updated.
    wait_seconds = 0
    managed_job_status = status_to_follow()
    assert managed_job_status is not None, job_id
    while (should_keep_logging(managed_job_status) and follow and
           wait_seconds < _FINAL_JOB_STATUS_WAIT_TIMEOUT_SECONDS):
        context_utils.raise_if_canceled()
        time.sleep(1)
        wait_seconds += 1
        managed_job_status = status_to_follow()
        assert managed_job_status is not None, job_id

    if not follow and not managed_job_status.is_terminal():
        # The job is not in terminal state and we are not following,
        # just return.
        return '', exceptions.JobExitCode.SUCCEEDED
    if (follow and not streamed_from_cluster and
            managed_job_status in _STATUSES_WITH_PERSISTED_LOGS and
            not managed_job_state.is_batch_job(job_id) and
            _wait_for_persisted_task_logs(job_id)):
        # The job ran and finished between two of our status checks, so we
        # never saw it RUNNING and streamed nothing. A short job is RUNNING
        # only until the controller's next status check, which can come
        # sooner than ours. Print the logs the controller keeps for the
        # finished job instead, as `sky jobs logs` does for one. Its message
        # for logs it cannot find is dropped: a followed tail that streamed
        # nothing never printed one.
        _stream_logs_by_id(job_id,
                           follow=False,
                           tail=tail,
                           tail_offset=tail_offset,
                           task=task)
    finished = (f'Managed job finished: {job_id}' if filtered_task_str is None
                else f'{filtered_task_str} of managed job {job_id} finished')
    logger.info(
        ux_utils.finishing_message(
            f'{finished} (status: {managed_job_status.value}).'))
    return '', exceptions.JobExitCode.from_managed_job_status(
        managed_job_status)


def stream_logs(job_id: Optional[int],
                job_name: Optional[str],
                controller: bool = False,
                follow: bool = True,
                tail: Optional[int] = None,
                tail_offset: Optional[int] = None,
                task: Optional[Union[str, int]] = None) -> Tuple[str, int]:
    """Stream logs by job id or job name.

    Args:
        job_id: The job ID to stream logs for.
        job_name: The job name to stream logs for.
        controller: Whether to stream controller logs.
        follow: Whether to follow the logs.
        tail: Number of lines to tail from the end of the log file.
        task: Task identifier to view logs for a specific task in a JobGroup.
            If an int, it is treated as a task ID. If a str, it is treated as
            a task name. If None, logs for all tasks are shown.

    Returns:
        A tuple containing the log message and the exit code based on success
        or failure of the job. 0 if success, 100 if the job failed.
        See exceptions.JobExitCode for possible exit codes.
    """
    if job_id is None and job_name is None:
        job_id = managed_job_state.get_latest_job_id()
        if job_id is None:
            return 'No managed job found.', exceptions.JobExitCode.NOT_FOUND

    if controller:
        if job_id is None:
            assert job_name is not None
            managed_jobs, _ = managed_job_state.get_managed_jobs_with_filters(
                name_match=job_name, fields=['job_id', 'job_name', 'status'])
            # We manually filter the jobs by name, instead of using
            # get_nonterminal_job_ids_by_name, as with `controller=True`, we
            # should be able to show the logs for jobs in terminal states.
            managed_job_ids: Set[int] = {
                job['job_id']
                for job in managed_jobs
                if job['job_name'] == job_name
            }
            if not managed_job_ids:
                return (f'No managed job found with name {job_name!r}.',
                        exceptions.JobExitCode.NOT_FOUND)
            if len(managed_job_ids) > 1:
                job_ids_str = ', '.join(
                    str(job_id) for job_id in managed_job_ids)
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        f'Multiple managed jobs found with name {job_name!r} '
                        f'(Job IDs: {job_ids_str}). Please specify the job_id '
                        'instead.')
            job_id = managed_job_ids.pop()
        assert job_id is not None, (job_id, job_name)

        controller_log_path = controller_log_file_for_job(job_id)
        job_status = None

        # Wait for the log file to be written
        while not os.path.exists(controller_log_path):
            context_utils.raise_if_canceled()
            if not follow:
                # Assume that the log file hasn't been written yet. Since we
                # aren't following, just return.
                return '', exceptions.JobExitCode.SUCCEEDED

            job_status = managed_job_state.get_status(job_id)
            if job_status is None:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(f'Job {job_id} not found.')
            if job_status.is_terminal():
                # Don't keep waiting. If the log file is not created by this
                # point, it never will be. This job may have been submitted
                # using an old version that did not create the log file, so this
                # is not considered an exceptional case.
                return '', exceptions.JobExitCode.from_managed_job_status(
                    job_status)

            time.sleep(log_lib.SKY_LOG_WAITING_GAP_SECONDS)

        # This code is based on log_lib.tail_logs. We can't use that code
        # exactly because state works differently between managed jobs and
        # normal jobs.
        offset_arg = (tail_offset
                      if tail_offset is not None and tail_offset > 0 else 0)
        # Phase 1: emit the historical window. For tail!=None we use a
        # backward-seek read so cost is O(tail) instead of O(file_size);
        # otherwise stream the whole file (this is the legacy `tail=None`
        # behavior used by `sky jobs logs --controller`).
        end_pos = 0
        if tail is not None:
            assert tail > 0
            tail_lines, end_pos = log_lib.tail_lines_from_end(
                controller_log_path, tail, offset_arg)
            for line in tail_lines:
                if _is_relayed_status_payload_line(line):
                    continue
                print(line, end='')
            print(end='', flush=True)
        else:
            with open(controller_log_path, 'r', newline='',
                      encoding='utf-8') as f:
                for line in f:
                    if _is_relayed_status_payload_line(line):
                        continue
                    print(line, end='')
                end_pos = f.tell()
                print(end='', flush=True)

        # Phase 2: optionally follow new bytes from where the tail read
        # stopped. Reopen so the prior file handle (which may have been
        # binary in the seek branch) doesn't leak.
        if follow:
            with open(controller_log_path, 'r', newline='',
                      encoding='utf-8') as f:
                f.seek(end_pos)
                while True:
                    context_utils.raise_if_canceled()
                    # Print all new lines, if there are any.
                    line = f.readline()
                    while line is not None and line != '':
                        if not _is_relayed_status_payload_line(line):
                            print(line, end='')
                        line = f.readline()

                    # Flush.
                    print(end='', flush=True)

                    # Check if the job if finished.
                    # TODO(cooperc): The controller can still be
                    # cleaning up if job is in a terminal status
                    # (e.g. SUCCEEDED). We want to follow those logs
                    # too. Use DONE instead?
                    job_status = managed_job_state.get_status(job_id)
                    assert job_status is not None, (job_id, job_name)
                    if job_status.is_terminal():
                        break

                    time.sleep(log_lib.SKY_LOG_TAILING_GAP_SECONDS)

                # Wait for final logs to be written.
                time.sleep(1 + log_lib.SKY_LOG_TAILING_GAP_SECONDS)

                # Print any remaining logs including incomplete line.
                remaining = f.read()
                if remaining:
                    print(''.join(
                        line for line in remaining.splitlines(keepends=True)
                        if not _is_relayed_status_payload_line(line)),
                          end='',
                          flush=True)

        if follow:
            return ux_utils.finishing_message(
                f'Job finished (status: {job_status}).'
            ), exceptions.JobExitCode.from_managed_job_status(job_status)

        return '', exceptions.JobExitCode.SUCCEEDED

    if job_id is None:
        assert job_name is not None
        job_ids = managed_job_state.get_nonterminal_job_ids_by_name(job_name)
        if not job_ids:
            return (f'No running managed job found with name {job_name!r}.',
                    exceptions.JobExitCode.NOT_FOUND)
        if len(job_ids) > 1:
            raise ValueError(
                f'Multiple running jobs found with name {job_name!r}.')
        job_id = job_ids[0]

    return stream_logs_by_id(job_id, follow, tail, tail_offset, task)


def dump_managed_job_queue(
    skip_finished: bool = False,
    accessible_workspaces: Optional[List[str]] = None,
    job_ids: Optional[List[int]] = None,
    workspace_match: Optional[str] = None,
    name_match: Optional[str] = None,
    pool_match: Optional[str] = None,
    infra_match: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    user_hashes: Optional[List[Optional[str]]] = None,
    statuses: Optional[List[str]] = None,
    fields: Optional[List[str]] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    submitted_after: Optional[float] = None,
    submitted_before: Optional[float] = None,
    include_tree: bool = False,
    after_job_id: Optional[int] = None,
    include_counts: bool = True,
) -> str:
    # Passed by name: this is called from generated code that pins the
    # arguments it knows about, and the parameter list has outgrown the point
    # where positional order is safe to extend.
    return message_utils.encode_payload(
        get_managed_job_queue(skip_finished=skip_finished,
                              accessible_workspaces=accessible_workspaces,
                              job_ids=job_ids,
                              include_tree=include_tree,
                              workspace_match=workspace_match,
                              name_match=name_match,
                              pool_match=pool_match,
                              infra_match=infra_match,
                              page=page,
                              limit=limit,
                              after_job_id=after_job_id,
                              user_hashes=user_hashes,
                              statuses=statuses,
                              fields=fields,
                              sort_by=sort_by,
                              sort_order=sort_order,
                              submitted_after=submitted_after,
                              submitted_before=submitted_before,
                              include_counts=include_counts))


def _update_fields(fields: List[str],) -> Tuple[List[str], bool]:
    """Update the fields list to include the necessary fields.

    Args:
        fields: The fields to update.

    It will:
    - Add the necessary dependent fields to the list.
    - Remove the fields that are not in the DB.
    - Determine if cluster handle is required.

    Returns:
        A tuple containing the updated fields and a boolean indicating if
        cluster handle is required.
    """
    cluster_handle_required = True
    if _cluster_handle_not_required(fields):
        cluster_handle_required = False
    # Copy the list to avoid modifying the original list
    new_fields = fields.copy()
    # status and job_id are always included
    if 'status' not in new_fields:
        new_fields.append('status')
    if 'job_id' not in new_fields:
        new_fields.append('job_id')
    # user_hash is required if user_name is present
    if 'user_name' in new_fields and 'user_hash' not in new_fields:
        new_fields.append('user_hash')
    if 'job_duration' in new_fields:
        if 'last_recovered_at' not in new_fields:
            new_fields.append('last_recovered_at')
        if 'end_at' not in new_fields:
            new_fields.append('end_at')
    if 'job_name' in new_fields and 'task_name' not in new_fields:
        new_fields.append('task_name')
    if 'details' in new_fields:
        if 'schedule_state' not in new_fields:
            new_fields.append('schedule_state')
        # Needed to tell whether the per-user launch limit holds a WAITING
        # job back.
        if 'user_hash' not in new_fields:
            new_fields.append('user_hash')
        if 'priority' not in new_fields:
            new_fields.append('priority')
        if 'failure_reason' not in new_fields:
            new_fields.append('failure_reason')
        # Needed to derive the cluster name of STARTING jobs for the
        # launch-progress reason lookup, key it per task, and ignore events
        # left by an earlier attempt. Selected even when the caller (e.g. the
        # dashboard) did not ask for them.
        if 'task_name' not in new_fields:
            new_fields.append('task_name')
        if 'pool' not in new_fields:
            new_fields.append('pool')
        if 'task_id' not in new_fields:
            new_fields.append('task_id')
        if 'last_recovered_at' not in new_fields:
            new_fields.append('last_recovered_at')
        if 'submitted_at' not in new_fields:
            new_fields.append('submitted_at')
    # The queue may show created_at as submitted_at; see
    # get_managed_job_queue.
    if 'submitted_at' in new_fields:
        for field in ('created_at', 'task_id', 'execution'):
            if field not in new_fields:
                new_fields.append(field)
    if 'user_yaml' in new_fields:
        if 'original_user_yaml_path' not in new_fields:
            new_fields.append('original_user_yaml_path')
        if 'original_user_yaml_content' not in new_fields:
            new_fields.append('original_user_yaml_content')
    # is_job_group is derived from execution column
    if 'is_job_group' in fields:
        if 'execution' not in new_fields:
            new_fields.append('execution')
    if cluster_handle_required:
        if 'task_name' not in new_fields:
            new_fields.append('task_name')
        if 'current_cluster_name' not in new_fields:
            new_fields.append('current_cluster_name')
    # Remove _NON_DB_FIELDS
    # These fields have been mapped to the DB fields in the above code, so we
    # don't need to include them in the updated fields.
    for field in _NON_DB_FIELDS:
        if field in new_fields:
            new_fields.remove(field)
    if cluster_handle_required:
        # When a job has reached a terminal state, its cluster handle is gone,
        # so infra/resources can no longer be read from the handle. Make sure
        # the last-cached infra ('cloud'/'region'/'zone'/
        # 'cluster_name_on_cloud'), accelerators, and the requested
        # 'resources' string are still selected from the DB so they can be
        # used as a fallback in get_managed_job_queue. These are real DB
        # columns (also in _NON_DB_FIELDS and were removed above, so
        # re-add them here).
        for field in ('cloud', 'region', 'zone', 'cluster_name_on_cloud',
                      'accelerators', 'resources'):
            if field not in new_fields:
                new_fields.append(field)
    return new_fields, cluster_handle_required


def _cluster_handle_not_required(fields: List[str]) -> bool:
    """Determine if cluster handle is not required.

    Args:
        fields: The fields to check if they contain any of the cluster handle
        fields.

    Returns:
        True if the fields do not contain any of the cluster handle fields,
        False otherwise.
    """
    return not any(field in fields for field in _CLUSTER_HANDLE_FIELDS)


def _get_launch_reasons_by_task(
        jobs: List[Dict[str, Any]]) -> Dict[Tuple[int, Optional[int]], str]:
    """{(job_id, task_id): latest LAUNCH_PROGRESS reason} for STARTING tasks.

    Keyed per task: in a job group each task launches its own cluster, and a
    RUNNING sibling must not inherit a STARTING task's reason. The cluster
    name is derived from the task name and job id the way the controller
    names it; pool tasks share a cluster and are skipped, as in the
    job-events merge.

    A managed job's cluster name is reused across recovery attempts, and
    launch-progress events are retained for days, so an event older than the
    current attempt is dropped rather than shown as the current reason (e.g.
    a stale image-pull reason after failover to a cloud that records no
    launch progress). Best-effort: never raises.
    """
    cluster_name_by_task: Dict[Tuple[int, Optional[int]], str] = {}
    attempt_start_by_task: Dict[Tuple[int, Optional[int]], float] = {}
    for job in jobs:
        if (job.get('status') !=
                managed_job_state.ManagedJobStatus.STARTING.value or
                job.get('pool') is not None or not job.get('task_name')):
            continue
        key = (job['job_id'], job.get('task_id'))
        cluster_name_by_task[key] = generate_managed_job_cluster_name(
            job['task_name'], job['job_id'])
        # last_recovered_at is 0/None before the first recovery; fall back to
        # submission time, and to 0 (no filtering) when neither is known.
        attempt_start = job.get('last_recovered_at') or job.get('submitted_at')
        attempt_start_by_task[key] = attempt_start or 0
    if not cluster_name_by_task:
        return {}
    try:
        events = global_user_state.get_latest_cluster_events(
            list(dict.fromkeys(cluster_name_by_task.values())),
            [global_user_state.ClusterEventType.LAUNCH_PROGRESS])
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to read launch-progress reasons: {e}')
        return {}
    reasons: Dict[Tuple[int, Optional[int]], str] = {}
    for key, name in cluster_name_by_task.items():
        event = events.get(name)
        if event is None:
            continue
        reason, transitioned_at = event
        if transitioned_at < attempt_start_by_task[key]:
            continue
        reasons[key] = reason
    return reasons


def _format_job_details(
        *,
        job: Dict[str, Any],
        highest_blocking_priority: int,
        launch_limit: Optional[int] = None,
        recovery_reason: Optional[str] = None,
        pending_reason: Optional[str] = None,
        cancel_reason: Optional[str] = None,
        launch_reason: Optional[str] = None,
        unfinished_dependencies: Optional[List[int]] = None) -> None:
    """Add details about schedule state / backoff / recovery / pending /
    who requested a cancellation / what a launch is waiting on / which jobs it
    depends on are still running.

    ``launch_limit`` is set when the per-user launch limit holds the job back
    (see managed_job_state.get_held_job_ids)."""
    if cancel_reason:
        # Surface who asked for the cancellation, and under which API
        # request, e.g. 'Cancellation requested by user alice (request ID:
        # ...)', so a CANCELLING/CANCELLED job's row and detail page answer
        # "who cancelled this?" without opening the event table. Checked
        # first: a job cancelled while in launch backoff or waiting to launch
        # keeps that schedule state until the controller finishes cleaning
        # up, and a job cancelled while recovering keeps the failure_reason
        # of the preemption it was recovering from. Neither is why the job
        # is ending; the cancel is.
        job['details'] = cancel_reason
        return

    state_details = None
    if job['schedule_state'] == 'ALIVE_BACKOFF':
        state_details = 'In backoff, waiting for resources'
        if (job['status'] == managed_job_state.ManagedJobStatus.PENDING.value
                and pending_reason
                == exceptions.SpotPriceAboveCapError.WAITING_REASON):
            state_details = pending_reason
    elif job['schedule_state'] == 'WAITING' and unfinished_dependencies:
        label = ('Dependency'
                 if len(unfinished_dependencies) == 1 else 'Dependencies')
        state_details = (
            f'{label}: {", ".join(str(d) for d in unfinished_dependencies)}')
    elif (job['schedule_state'] == 'WAITING' and launch_limit is not None and
          job.get('pool') is None):
        state_details = (f'Waiting: user already has {launch_limit} jobs '
                         'launching or waiting for resources')
    elif job['schedule_state'] in ('WAITING', 'ALIVE_WAITING'):
        priority = job.get('priority')
        if (priority is not None and priority < highest_blocking_priority):
            # Job is lower priority than some other blocking job.
            state_details = 'Waiting for higher priority jobs to launch'
        else:
            state_details = 'Waiting for other jobs to launch'

    if state_details and job['failure_reason']:
        job['details'] = f'{state_details} - {job["failure_reason"]}'
    elif state_details:
        job['details'] = state_details
    elif job['failure_reason']:
        job['details'] = f'Failure: {job["failure_reason"]}'
    elif recovery_reason and job['status'] == (
            managed_job_state.ManagedJobStatus.RECOVERING.value):
        # Surface why a job is recovering (e.g. an OOMKilled pod) so the
        # transient recovery cause is visible in the CLI and dashboard, not
        # just the controller logs. The reason (e.g. from
        # _get_pod_termination_reason) may be multi-line; collapse whitespace
        # so it renders as a single line in the details column.
        flattened = ' '.join(recovery_reason.split())
        detail = f'Recovering: {flattened}'
        # Append an actionable remediation hint when the cause is a known
        # Kubernetes pod failure (e.g. OOMKilled -> raise resources.memory).
        # Guarded on the job's cloud (job['cloud'] is str(cloud), exactly
        # 'Kubernetes') so a non-k8s reason that happens to contain a matched
        # word (e.g. 'Insufficient') is not mis-hinted.
        if str(job.get('cloud', '')).lower() == 'kubernetes':
            hint = kubernetes_utils.match_kubernetes_failure_hint_text(
                flattened)
            if hint is not None:
                detail += f' ({hint})'
        job['details'] = detail
    elif pending_reason and job['status'] == (
            managed_job_state.ManagedJobStatus.PENDING.value):
        # Surface why a job is still PENDING (e.g. it was submitted to the
        # controller queue or is in launch backoff) so the reason is visible
        # in the job details view, not just the event table. Collapse
        # whitespace so a multi-line reason renders on a single line in the
        # details column.
        job['details'] = ' '.join(pending_reason.split())
    elif launch_reason:
        # Surface what the job's cluster is waiting on while STARTING (e.g. a
        # Slurm squeue pending reason or a Kubernetes image pull), taken from
        # the cluster's latest LAUNCH_PROGRESS event.
        job['details'] = ' '.join(launch_reason.split())
    else:
        job['details'] = None


def _populate_job_records_from_handles(
        jobs_with_handle: List[Dict[str, Any]]) -> None:
    """Populate the job records from the handles."""
    for job_with_handle in jobs_with_handle:
        _populate_job_record_from_handle(
            job=job_with_handle['job'],
            cluster_name=job_with_handle['cluster_name'],
            handle=job_with_handle['handle'])


def _populate_job_record_from_handle(
        *, job: Dict[str, Any], cluster_name: str,
        handle: 'backends.CloudVmRayResourceHandle') -> None:
    """Populate the job record from the handle."""
    del cluster_name
    resources_str_simple, resources_str_full = (
        resources_utils.get_readable_resources_repr(handle,
                                                    simplified_only=False))
    assert resources_str_full is not None
    job['cluster_resources'] = resources_str_simple
    job['cluster_resources_full'] = resources_str_full
    job['cloud'] = str(handle.launched_resources.cloud)
    job['region'] = handle.launched_resources.region
    job['zone'] = handle.launched_resources.zone
    job['infra'] = infra_utils.InfraInfo(
        str(handle.launched_resources.cloud), handle.launched_resources.region,
        handle.launched_resources.zone).formatted_str()
    job['accelerators'] = handle.launched_resources.accelerators
    job['labels'] = handle.launched_resources.labels
    job['cluster_name_on_cloud'] = handle.cluster_name_on_cloud
    # Network endpoint information
    job['internal_external_ips'] = handle.stable_internal_external_ips
    # Extract internal_svc entries if available
    internal_services = None
    if handle.cached_cluster_info is not None:
        internal_services = {}
        for instance_id, instance_infos in (
                handle.cached_cluster_info.instances.items()):
            for info in instance_infos:
                if info.internal_svc is not None:
                    internal_services[instance_id] = info.internal_svc
    job['internal_services'] = internal_services


def _reject_tree_lookup_extras(job_ids, workspace_match, name_match, pool_match,
                               infra_match, statuses, skip_finished,
                               submitted_after, submitted_before, page,
                               limit) -> None:
    """The tree lookup takes job ids and nothing else.

    Whether a filter should test the named jobs, their roots, or every row
    of the tree is undecided, so a request that combines them is
    refused instead of answered one way. Pagination is refused for the same
    reason. Visibility (accessible_workspaces, user_hashes) is not a filter
    the caller chose and still applies. ``core.queue_v2`` runs the same check
    on the API server; this one covers callers that reach the controller
    function directly.
    """
    if job_ids is None:
        raise ValueError('include_tree requires job_ids.')
    if page is not None or limit is not None:
        raise ValueError('include_tree cannot be combined with pagination.')
    extras = {
        'workspace_match': workspace_match,
        'name_match': name_match,
        'pool_match': pool_match,
        'infra_match': infra_match,
        'statuses': statuses,
        'submitted_after': submitted_after,
        'submitted_before': submitted_before,
    }
    if skip_finished:
        extras['skip_finished'] = True
    given = sorted(k for k, v in extras.items() if v is not None)
    if given:
        raise ValueError('include_tree cannot be combined with filters; '
                         f'got {", ".join(given)}.')


def check_queue_cursor(after_job_id: Optional[int], page: Optional[int],
                       limit: Optional[int], sort_by: Optional[str]) -> None:
    """Raises ValueError when the queue cannot be paged by `after_job_id`.

    The cursor is the last top-level job of the previous page in job id
    order, so it needs a page size, no page number past the first, and the
    job id order.
    """
    if after_job_id is None:
        return
    if limit is None:
        raise ValueError('after_job_id requires limit.')
    if page not in (None, 1):
        raise ValueError('after_job_id cannot be combined with page.')
    if sort_by not in (None, 'job_id', 'id'):
        raise ValueError('after_job_id requires sorting by job id, got '
                         f'sort_by={sort_by!r}.')


def get_managed_job_queue(
    skip_finished: bool = False,
    accessible_workspaces: Optional[List[str]] = None,
    job_ids: Optional[List[int]] = None,
    workspace_match: Optional[str] = None,
    name_match: Optional[str] = None,
    pool_match: Optional[str] = None,
    infra_match: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    user_hashes: Optional[List[Optional[str]]] = None,
    statuses: Optional[List[str]] = None,
    fields: Optional[List[str]] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    submitted_after: Optional[float] = None,
    submitted_before: Optional[float] = None,
    status_expr: Optional['sqlalchemy.ColumnElement'] = None,
    include_tree: bool = False,
    after_job_id: Optional[int] = None,
    include_counts: bool = True,
) -> Dict[str, Any]:
    """Get the managed job queue.

    Args:
        skip_finished: Whether to skip finished jobs.
        accessible_workspaces: The accessible workspaces.
        job_ids: The job ids.
        workspace_match: The workspace name to match.
        name_match: The job name to match.
        pool_match: The pool name to match.
        infra_match: The `--infra` spec to match (`cloud`, `cloud/region` or
            `cloud/region/zone`, with `*` for any component).
        page: The page number.
        limit: The limit number.
        user_hashes: The user hashes.
        statuses: The statuses.
        fields: The fields to include in the response.
        sort_by: The field to sort by.
        sort_order: The sort order ('asc' or 'desc').
        submitted_after: Only include jobs submitted at or after this epoch
            time (seconds).
        submitted_before: Only include jobs submitted at or before this epoch
            time (seconds).
        include_tree: With job_ids, also return the rest of each job's tree:
            the jobs launched under it, at any depth. The ids are resolved to
            their tree roots first, so ids from the same tree return that
            tree once. The total and the status counts cover the trees.
        after_job_id: With limit, the page of top-level jobs after this one
            in job id order. The total and the status counts ignore it.
        include_counts: Whether to compute total, total_no_filter,
            status_counts and infra_options. Each reads every matching job;
            without it they are None and a page costs only its own rows.

    Returns:
        A dictionary containing the managed job queue.
    """
    check_queue_cursor(after_job_id, page, limit, sort_by)
    if after_job_id is not None and page is None:
        page = 1
    tree_root_ids: Optional[List[int]] = None
    if include_tree:
        _reject_tree_lookup_extras(job_ids, workspace_match, name_match,
                                   pool_match, infra_match, statuses,
                                   skip_finished, submitted_after,
                                   submitted_before, page, limit)
        # Resolve once. The three state queries below take the roots and do
        # not resolve ids themselves.
        assert job_ids is not None  # _reject_tree_lookup_extras checked.
        tree_root_ids = managed_job_state.get_tree_root_ids(job_ids)
        job_ids = None
    cluster_handle_required = True
    updated_fields = None
    # The caller only need to specify the fields in the
    # `class ManagedJobRecord` in `response.py`, and the `_update_fields`
    # function will add the necessary dependent fields to the list, for
    # example, if the caller specifies `['user_name']`, the `_update_fields`
    # function will add `['user_hash']` to the list.
    if fields:
        updated_fields, cluster_handle_required = _update_fields(fields)

    total_no_filter: Optional[int] = None
    infra_options: Optional[List[str]] = None
    status_counts: Optional[Dict[str, int]] = None
    if include_counts:
        total_no_filter = managed_job_state.get_managed_jobs_total()

        # The values the dashboard's Infra filter offers. Computed over the
        # same set the counts are, and without `infra_match`, so picking one
        # option does not hide the others. See
        # `get_infra_options_with_filters`.
        infra_options = managed_job_state.get_infra_options_with_filters(
            job_ids=job_ids,
            tree_root_ids=tree_root_ids,
            accessible_workspaces=accessible_workspaces,
            workspace_match=workspace_match,
            name_match=name_match,
            pool_match=pool_match,
            user_hashes=user_hashes,
            skip_finished=skip_finished,
            submitted_after=submitted_after,
            submitted_before=submitted_before,
        )

        status_counts = managed_job_state.get_status_count_with_filters(
            fields=fields,
            job_ids=job_ids,
            tree_root_ids=tree_root_ids,
            accessible_workspaces=accessible_workspaces,
            workspace_match=workspace_match,
            name_match=name_match,
            pool_match=pool_match,
            infra_match=infra_match,
            user_hashes=user_hashes,
            skip_finished=skip_finished,
            submitted_after=submitted_after,
            submitted_before=submitted_before,
            status_expr=status_expr,
        )

    jobs, total = managed_job_state.get_managed_jobs_with_filters(
        fields=updated_fields,
        job_ids=job_ids,
        tree_root_ids=tree_root_ids,
        accessible_workspaces=accessible_workspaces,
        workspace_match=workspace_match,
        name_match=name_match,
        pool_match=pool_match,
        infra_match=infra_match,
        user_hashes=user_hashes,
        statuses=statuses,
        skip_finished=skip_finished,
        submitted_after=submitted_after,
        submitted_before=submitted_before,
        page=page,
        limit=limit,
        after_job_id=after_job_id,
        sort_by=sort_by,
        sort_order=sort_order,
        status_expr=status_expr,
        count_total=include_counts,
    )

    if cluster_handle_required:
        # Fetch the cluster name to handle map for managed clusters only.
        cluster_name_to_handle = (
            global_user_state.get_cluster_name_to_handle_map(is_managed=True))

    highest_blocking_priority = constants.MIN_PRIORITY
    max_launching_jobs_per_user = get_max_launching_jobs_per_user()
    held_job_ids: Set[int] = set()
    if not fields or 'details' in fields:
        # Figure out what the highest priority blocking job is. We need to know
        # in order to determine if other jobs are blocked by a higher priority
        # job, or just by the limited controller resources.
        highest_blocking_priority = (
            managed_job_state.get_managed_jobs_highest_priority(
                max_launching_jobs_per_user=max_launching_jobs_per_user))
        if max_launching_jobs_per_user is not None:
            held_job_ids = managed_job_state.get_held_job_ids(
                max_launching_jobs_per_user)

    jobs_with_handle = []
    for job in jobs:
        if not fields or 'job_duration' in fields:
            end_at = job['end_at']
            if end_at is None:
                end_at = time.time()

            job_submitted_at = job['last_recovered_at'] - job['job_duration']
            if job['status'] == managed_job_state.ManagedJobStatus.RECOVERING:
                # When job is recovering, the duration is exact
                # job['job_duration']
                job_duration = job['job_duration']
            elif job_submitted_at > 0:
                job_duration = end_at - job_submitted_at
            else:
                # When job_start_at <= 0, that means the last_recovered_at
                # is not set yet, i.e. the job is not started.
                job_duration = 0
            job['job_duration'] = job_duration
        job['status'] = job['status'].value
        if not fields or 'schedule_state' in fields:
            job['schedule_state'] = job['schedule_state'].value
        else:
            job['schedule_state'] = None

        if cluster_handle_required:
            cluster_name = job.get('current_cluster_name', None)
            if cluster_name is None:
                cluster_name = generate_managed_job_cluster_name(
                    job['task_name'], job['job_id'])
            handle = cluster_name_to_handle.get(
                cluster_name, None) if cluster_name is not None else None
            if isinstance(handle, backends.CloudVmRayResourceHandle):
                jobs_with_handle.append({
                    'job': job,
                    'handle': handle,
                    'cluster_name': cluster_name,
                })
            else:
                # The cluster handle is no longer available (e.g. the job has
                # reached a terminal state and its cluster has been torn down),
                # so infra/resources can no longer be read from the live
                # handle. Fall back to the last-cached infra
                # ('cloud'/'region'/'zone'/'cluster_name_on_cloud', persisted
                # on each successful launch/recovery via set_job_infra) and
                # the requested resources string from the jobs DB, so the
                # dashboard/CLI can still show where the job last ran instead
                # of a bare '-', and Telemetry can keep filtering Grafana.
                cloud = job.get('cloud')
                region = job.get('region')
                zone = job.get('zone')
                # formatted_str() returns '-' when cloud is None/empty (e.g.
                # legacy jobs without persisted infra).
                job['infra'] = infra_utils.InfraInfo(cloud, region,
                                                     zone).formatted_str()
                job['cloud'] = cloud if cloud else '-'
                job['region'] = region if region else '-'
                job['zone'] = zone if zone else '-'
                # The launched cluster resources string is not persisted, so
                # fall back to the requested resources string from the DB.
                # Only do so if the job was actually launched at least once
                # (i.e. the infra was persisted); otherwise (e.g. PENDING
                # jobs, or jobs that failed before launching) showing the
                # requested resources as the launched resources is
                # misleading.
                cached_resources = job.get('resources') if cloud else None
                job['cluster_resources'] = (cached_resources
                                            if cached_resources else '-')
                job['cluster_resources_full'] = (cached_resources
                                                 if cached_resources else '-')
                # Keep spot.cluster_name_on_cloud and spot.accelerators from
                # the DB (written by set_job_infra) so finished jobs can still
                # open Telemetry with the right GPU panels. Only clear
                # handle-only fields that are not persisted.
                job['labels'] = None
                job['internal_services'] = None
                job['internal_external_ips'] = None

    _populate_job_records_from_handles(jobs_with_handle)

    # Batch-fetch the reason a job is recovering (e.g. an OOMKilled pod) or
    # still pending (e.g. submitted to the queue or in launch backoff), so it
    # can be surfaced in `details`. Both were previously only visible in the
    # event table. Scoped to the (small, transient) RECOVERING/PENDING subsets
    # and fetched together in one query to stay off the per-job path and avoid
    # an extra DB round trip. `job['status']` is already stringified above.
    recovery_reasons: Dict[int, str] = {}
    pending_reasons: Dict[int, str] = {}
    cancel_reasons: Dict[int, str] = {}
    launch_reasons: Dict[Tuple[int, Optional[int]], str] = {}
    unfinished_dependencies: Dict[int, List[int]] = {}
    dependencies: Dict[int, List[int]] = {}
    if not fields or 'depends_on' in fields:
        dependencies = managed_job_state.get_jobs_dependencies(
            list({job['job_id'] for job in jobs}))
    if not fields or 'details' in fields:
        recovering_job_ids = [
            job['job_id'] for job in jobs if job['status'] ==
            managed_job_state.ManagedJobStatus.RECOVERING.value
        ]
        pending_job_ids = [
            job['job_id']
            for job in jobs
            if job['status'] == managed_job_state.ManagedJobStatus.PENDING.value
        ]
        # Keyed by job id, not by task: in a job group every task shares the
        # id, so a RECOVERING task's reason reaches its STARTING sibling's row
        # too. `_format_job_details` therefore applies these two only to a row
        # that is itself in that status -- the maps are built from rows in that
        # status, so nothing else could have been meant by them. The
        # cancellation below is deliberately not guarded that way: cancelling
        # a job cancels every task in it, so it is the right answer on a
        # sibling's row as well, and it is checked first for that reason.
        recovery_reasons, pending_reasons = (
            managed_job_state.get_latest_recovery_and_pending_reasons(
                recovering_job_ids, pending_job_ids))
        # Who requested the cancellation of each cancelled job (the
        # attributed CANCELLING event written when the cancel request was
        # handled), so the requester and request ID are visible in `details`
        # rather than only in the event table.
        cancelled_job_ids = list({
            job['job_id'] for job in jobs if job['status'] in (
                managed_job_state.ManagedJobStatus.CANCELLING.value,
                managed_job_state.ManagedJobStatus.CANCELLED.value)
        })
        cancel_reasons = managed_job_state.get_cancel_request_reasons(
            cancelled_job_ids)
        # STARTING jobs: the latest launch-progress event of the cluster being
        # provisioned (e.g. 'Launching (pending: QOSGrpGRES)' on Slurm), so
        # `details` answers why the job has not started yet.
        launch_reasons = _get_launch_reasons_by_task(jobs)
        unfinished_dependencies = (
            managed_job_state.get_unfinished_dependencies(
                list({
                    job['job_id']
                    for job in jobs
                    if job['schedule_state'] == 'WAITING'
                })))

    for job in jobs:
        if not fields or 'details' in fields:
            _format_job_details(
                job=job,
                highest_blocking_priority=highest_blocking_priority,
                launch_limit=(max_launching_jobs_per_user
                              if job['job_id'] in held_job_ids else None),
                recovery_reason=recovery_reasons.get(job['job_id']),
                pending_reason=pending_reasons.get(job['job_id']),
                cancel_reason=cancel_reasons.get(job['job_id']),
                launch_reason=launch_reasons.get(
                    (job['job_id'], job.get('task_id'))),
                unfinished_dependencies=unfinished_dependencies.get(
                    job['job_id']))

        # Derive is_job_group from execution column
        job['is_job_group'] = (
            job.get('execution') == DagExecution.PARALLEL.value)
        if not fields or 'depends_on' in fields:
            job['depends_on'] = dependencies.get(job['job_id'])

        # The submitted_at column is when the task began launching (NULL
        # while the job waits for a controller), which the launch-reason
        # lookup above still needs. Task 0 and every task of a job group
        # start waiting when the user submits the job, so show that
        # instead. A pipeline's later tasks wait on the task before them,
        # not on a controller, so they keep their launch time.
        if job['created_at'] is not None and (job['task_id'] == 0 or
                                              job['is_job_group']):
            job['submitted_at'] = job['created_at']

    return {
        'jobs': jobs,
        'total': total,
        'total_no_filter': total_no_filter,
        'status_counts': status_counts,
        'infra_options': infra_options,
    }


def filter_jobs(
    jobs: List[Dict[str, Any]],
    workspace_match: Optional[str],
    name_match: Optional[str],
    pool_match: Optional[str],
    page: Optional[int],
    limit: Optional[int],
    user_match: Optional[str] = None,
    enable_user_match: bool = False,
    statuses: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], int, Dict[str, int]]:
    """Filter jobs based on the given criteria.

    Args:
        jobs: List of jobs to filter.
        workspace_match: Workspace name to filter.
        name_match: Job name to filter.
        pool_match: Pool name to filter.
        page: Page to filter.
        limit: Limit to filter.
        user_match: User name to filter.
        enable_user_match: Whether to enable user match.
        statuses: Statuses to filter.

    Returns:
        List of filtered jobs
        Total number of jobs
        Dictionary of status counts
    """

    # TODO(hailong): refactor the whole function including the
    # `dump_managed_job_queue()` to use DB filtering.

    def _pattern_matches(job: Dict[str, Any], key: str,
                         pattern: Optional[str]) -> bool:
        if pattern is None:
            return True
        if key not in job:
            return False
        value = job[key]
        if not value:
            return False
        return pattern in str(value)

    def _handle_page_and_limit(
        result: List[Dict[str, Any]],
        page: Optional[int],
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        if page is None and limit is None:
            return result
        assert page is not None and limit is not None, (page, limit)
        # page starts from 1
        start = (page - 1) * limit
        end = min(start + limit, len(result))
        return result[start:end]

    status_counts: Dict[str, int] = collections.defaultdict(int)
    result = []
    checks = [
        ('workspace', workspace_match),
        ('job_name', name_match),
        ('pool', pool_match),
    ]
    if enable_user_match:
        checks.append(('user_name', user_match))

    for job in jobs:
        if not all(
                _pattern_matches(job, key, pattern) for key, pattern in checks):
            continue
        status_counts[job['status'].value] += 1
        if statuses:
            if job['status'].value not in statuses:
                continue
        result.append(job)

    total = len(result)

    return _handle_page_and_limit(result, page, limit), total, status_counts


def load_managed_job_queue(
    payload: str
) -> Tuple[List[Dict[str, Any]], int, ManagedJobQueueResultType, int, Dict[
        str, int], List[str]]:
    """Load job queue from json string."""
    result = message_utils.decode_payload(payload)
    result_type = ManagedJobQueueResultType.DICT
    status_counts: Dict[str, int] = {}
    # Absent from a controller that predates the field, which is not an error:
    # the caller falls back to deriving the options from the rows it has.
    infra_options: List[str] = []
    if isinstance(result, dict):
        jobs: List[Dict[str, Any]] = result['jobs']
        total: int = result['total']
        status_counts = result.get('status_counts', {})
        total_no_filter: int = result.get('total_no_filter', total)
        infra_options = result.get('infra_options', [])
    else:
        jobs = result
        total = len(jobs)
        total_no_filter = total
        result_type = ManagedJobQueueResultType.LIST

    all_users = global_user_state.get_all_users()
    all_users_map = {user.id: user.name for user in all_users}
    for job in jobs:
        job['status'] = managed_job_state.ManagedJobStatus(job['status'])
        if 'user_hash' in job and job['user_hash'] is not None:
            # Skip jobs that do not have user_hash info.
            # TODO(cooperc): Remove check before 0.12.0.
            job['user_name'] = all_users_map.get(job['user_hash'])
    return jobs, total, result_type, total_no_filter, status_counts, \
        infra_options


def _get_job_status_from_tasks(
    job_tasks: Union[List[responses.ManagedJobRecord], List[Dict[str, Any]]]
) -> Tuple[managed_job_state.ManagedJobStatus, int]:
    """Get the current task status and the current task id for a job.

    For job groups with primary/auxiliary tasks, the job status is determined
    only by the primary tasks. If all primary tasks succeed, the job is
    considered successful even if auxiliary tasks were cancelled.
    """
    # Filter to only primary tasks for status determination.
    # is_primary_in_job_group: True/False for job groups, None for non-groups.
    # For non-job-groups (None), all tasks count for status.
    # For job groups, only tasks with is_primary_in_job_group=True count.
    primary_job_tasks = [
        t for t in job_tasks
        if t.get('is_primary_in_job_group') is None or  # Non-job-group
        t.get('is_primary_in_job_group') is True  # Primary task in job group
    ]
    # Use primary tasks for status; fall back to all tasks if none match
    job_tasks_for_status: Union[List[responses.ManagedJobRecord],
                                List[Dict[str, Any]]] = (primary_job_tasks
                                                         if primary_job_tasks
                                                         else job_tasks)

    managed_task_status = managed_job_state.ManagedJobStatus.SUCCEEDED
    current_task_id = 0
    for task in job_tasks_for_status:
        task_status = task['status']
        # Handle both enum and string status values
        if isinstance(task_status, str):
            task_status = managed_job_state.ManagedJobStatus(task_status)
        managed_task_status = task_status
        current_task_id = task['task_id']

        # Use the first non-succeeded status.
        if managed_task_status != managed_job_state.ManagedJobStatus.SUCCEEDED:
            # TODO(zhwu): we should not blindly use the first non-
            # succeeded as the status could be changed to PENDING
            # when going from one task to the next one, which can be
            # confusing.
            break
    return managed_task_status, current_task_id


def format_job_ids_as_ranges(job_ids: Optional[List[int]]) -> str:
    """Formats job IDs as a compact comma-separated list of ranges.

    Contiguous IDs are collapsed into ``start-end`` ranges, e.g.
    ``[1, 2, 3, 5, 6]`` becomes ``'1-3,5-6'``. This keeps the output readable
    when many jobs are submitted at once (e.g. ``sky jobs launch --num-jobs``).
    Returns an empty string for empty input.
    """
    if not job_ids:
        return ''

    if len(job_ids) == 1:
        return str(job_ids[0])

    job_ids = sorted(job_ids)
    ranges = []
    start = prev = job_ids[0]

    for n in job_ids[1:]:
        if n == prev + 1:
            prev = n
            continue
        ranges.append(f'{start}-{prev}' if start != prev else str(start))
        start = prev = n

    # append last range
    ranges.append(f'{start}-{prev}' if start != prev else str(start))
    return ','.join(ranges)


@typing.overload
def format_job_table(
    tasks: List[Dict[str, Any]],
    show_all: bool,
    show_user: bool,
    return_rows: Literal[False] = False,
    pool_status: Optional[List[Dict[str, Any]]] = None,
    max_jobs: Optional[int] = None,
    job_status_counts: Optional[Dict[str, int]] = None,
) -> str:
    ...


@typing.overload
def format_job_table(
    tasks: List[Dict[str, Any]],
    show_all: bool,
    show_user: bool,
    return_rows: Literal[True],
    pool_status: Optional[List[Dict[str, Any]]] = None,
    max_jobs: Optional[int] = None,
    job_status_counts: Optional[Dict[str, int]] = None,
) -> List[List[str]]:
    ...


def format_job_table(
    tasks: List[Dict[str, Any]],
    show_all: bool,
    show_user: bool,
    return_rows: bool = False,
    pool_status: Optional[List[Dict[str, Any]]] = None,
    max_jobs: Optional[int] = None,
    job_status_counts: Optional[Dict[str, int]] = None,
) -> Union[str, List[List[str]]]:
    """Returns managed jobs as a formatted string.

    Args:
        jobs: A list of managed jobs.
        show_all: Whether to show all columns.
        max_jobs: The maximum number of jobs to show in the table. A job
          counts once with all of its rows (its tasks, and the jobs launched
          under it), so the table never shows part of a job.
        return_rows: If True, return the rows as a list of strings instead of
          all rows concatenated into a single string.
        pool_status: List of pool status dictionaries with replica_info.
        job_status_counts: The counts of each job status.

    Returns: A formatted string of managed jobs, if not `return_rows`; otherwise
      a list of "rows" (each of which is a list of str).
    """
    jobs = collections.defaultdict(list)
    # Check if the tasks have user information from kubernetes.
    # This is only used for sky status-kubernetes.
    tasks_have_k8s_user = any([task.get('user') for task in tasks])
    if max_jobs and tasks_have_k8s_user:
        raise ValueError('max_jobs is not supported when tasks have user info.')

    # A job launched from inside another managed job (a dynamic job group
    # member) is shown under the top-level job of its tree, like that job's
    # declared tasks. Only when the root is in this listing, though: a member
    # whose root was filtered out (or is gone) is shown as its own job.
    listed_job_ids = {task['job_id'] for task in tasks}

    def group_job_id(task) -> int:
        root_job_id = task.get('root_job_id')
        if root_job_id is not None and root_job_id in listed_job_ids:
            return root_job_id
        return task['job_id']

    def get_hash(task):
        if tasks_have_k8s_user:
            return (task['user'], group_job_id(task))
        return group_job_id(task)

    def _get_job_id_to_worker_map(
            pool_status: Optional[List[Dict[str, Any]]]) -> Dict[int, int]:
        """Create a mapping from job_id to worker replica_id.

        Jobs that appear on multiple workers (e.g. batch coordinators
        that orchestrate across the whole pool) are excluded — they
        should not display a single ``(worker=N)`` annotation.

        Args:
            pool_status: List of pool status dictionaries with replica_info.

        Returns:
            Dictionary mapping job_id to replica_id (worker ID).
        """
        job_to_worker: Dict[int, int] = {}
        multi_worker_jobs: Set[int] = set()
        if pool_status is None:
            return job_to_worker
        for pool in pool_status:
            replica_info = pool.get('replica_info', [])
            for replica in replica_info:
                used_by = replica.get('used_by')
                if used_by is not None:
                    for job_id in used_by:
                        if job_id in job_to_worker:
                            multi_worker_jobs.add(job_id)
                        job_to_worker[job_id] = replica.get('replica_id')
        for job_id in multi_worker_jobs:
            del job_to_worker[job_id]
        return job_to_worker

    # Create mapping from job_id to worker replica_id
    job_to_worker = _get_job_id_to_worker_map(pool_status)

    for task in tasks:
        # The tasks within the same job_id are already sorted
        # by the task_id.
        jobs[get_hash(task)].append(task)

    workspaces = set()
    for job_tasks in jobs.values():
        workspaces.add(job_tasks[0].get('workspace',
                                        constants.SKYPILOT_DEFAULT_WORKSPACE))

    show_workspace = len(workspaces) > 1 or show_all

    user_cols: List[str] = []
    if show_user:
        user_cols = ['USER']
        if show_all:
            user_cols.append('USER_ID')

    def _fmt_batch_progress(task_or_tasks) -> str:
        """Format batch progress as 'completed/total' or '-' if not a batch."""
        if isinstance(task_or_tasks, list):
            t = task_or_tasks[0]
        else:
            t = task_or_tasks
        total = t.get('batch_total_batches')
        if not total:
            return '-'
        status = t.get('status')
        if (isinstance(status, managed_job_state.ManagedJobStatus) and
                status == managed_job_state.ManagedJobStatus.WINDING_DOWN):
            return 'Winding down'
        completed = t.get('batch_completed_batches') or 0
        pct = int(completed * 100 / total)
        return f'{pct}% {completed}/{total}'

    columns = [
        'ID',
        'TASK',
        *(['WORKSPACE'] if show_workspace else []),
        'NAME',
        *user_cols,
        'REQUESTED',
        'SUBMITTED',
        'TOT. DURATION',
        'JOB DURATION',
        '#RECOVERIES',
        'STATUS',
        'PROGRESS',
        'POOL',
    ]
    if show_all:
        # TODO: move SCHED. STATE to a separate flag (e.g. --debug)
        columns += [
            'WORKER_CLUSTER',
            'WORKER_JOB_ID',
            'STARTED',
            'INFRA',
            'RESOURCES',
            'SCHED. STATE',
            'DETAILS',
            'GIT_COMMIT',
        ]
    if tasks_have_k8s_user:
        columns.insert(0, 'USER')
    job_table = log_utils.create_table(columns)

    status_counts: Dict[str, int] = collections.defaultdict(int)
    if job_status_counts:
        for status_value, count in job_status_counts.items():
            status = managed_job_state.ManagedJobStatus(status_value)
            if not status.is_terminal():
                status_counts[status_value] = count
    else:
        for task in tasks:
            if not task['status'].is_terminal():
                status_counts[task['status'].value] += 1

    all_tasks = tasks
    if max_jobs is not None:
        # Keep the first `max_jobs` jobs (trees), with every row of each.
        # Cutting rows instead would drop the tail of a job: since a job's
        # dynamic members (newer, higher ids) come before its declared-task
        # rows, a
        # group with more members than the budget would lose its declared-task
        # rows
        # and be rendered from the members alone, under a member's name and
        # status.
        kept_hashes: Dict[Any, None] = {}
        all_tasks = []
        for task in tasks:
            task_hash = get_hash(task)
            if task_hash not in kept_hashes:
                if len(kept_hashes) >= max_jobs:
                    continue
                kept_hashes[task_hash] = None
            all_tasks.append(task)
    jobs = collections.defaultdict(list)
    for task in all_tasks:
        # The tasks within the same job_id are already sorted
        # by the task_id.
        jobs[get_hash(task)].append(task)

    def generate_details(details: Optional[str],
                         failure_reason: Optional[str]) -> str:
        if details is not None:
            return details
        if failure_reason is not None:
            return f'Failure: {failure_reason}'
        return '-'

    def get_user_column_values(task: Dict[str, Any]) -> List[str]:
        user_values: List[str] = []
        if show_user:
            user_name = '-'  # default value

            task_user_name = task.get('user_name', None)
            task_user_hash = task.get('user_hash', None)
            if task_user_name is not None:
                user_name = task_user_name
            elif task_user_hash is not None:
                # Fallback to the user hash if we are somehow missing the name.
                user_name = task_user_hash

            user_values = [user_name]

            if show_all:
                user_values.append(
                    task_user_hash if task_user_hash is not None else '-')

        return user_values

    for job_hash, group_tasks in jobs.items():
        group_id = job_hash[1] if tasks_have_k8s_user else job_hash
        # The top-level job's declared tasks, and the jobs launched under it
        # (dynamic members, each with its own job id). The group row
        # aggregates the former only: a dynamic member never changes the
        # group's status, duration or recovery count.
        job_tasks = [t for t in group_tasks if t['job_id'] == group_id]
        member_tasks = [t for t in group_tasks if t['job_id'] != group_id]
        if not job_tasks:
            # Should not happen (the root is listed by construction of
            # group_job_id); render the members as their own jobs.
            job_tasks, member_tasks = member_tasks, []
        if show_all:
            schedule_state = job_tasks[0]['schedule_state']
        workspace = (job_tasks[0].get('workspace_name') or job_tasks[0].get(
            'workspace', constants.SKYPILOT_DEFAULT_WORKSPACE))

        if len(job_tasks) > 1:
            # Aggregate the tasks into a new row in the table.
            job_name = job_tasks[0]['job_name']
            job_duration = 0
            submitted_at = None
            end_at: Optional[int] = 0
            recovery_cnt = 0
            managed_job_status, current_task_id = _get_job_status_from_tasks(
                job_tasks)
            for task in job_tasks:
                job_duration += task['job_duration']
                if task['submitted_at'] is not None:
                    if (submitted_at is None or
                            submitted_at > task['submitted_at']):
                        submitted_at = task['submitted_at']
                if task['end_at'] is not None:
                    if end_at is not None and end_at < task['end_at']:
                        end_at = task['end_at']
                else:
                    end_at = None
                recovery_cnt += task['recovery_count']

            job_duration = log_utils.readable_time_duration(0,
                                                            job_duration,
                                                            absolute=True)
            submitted = log_utils.readable_time_duration(submitted_at)
            total_duration = log_utils.readable_time_duration(submitted_at,
                                                              end_at,
                                                              absolute=True)

            status_str = managed_job_status.colored_str()
            if not managed_job_status.is_terminal():
                status_str += f' (task: {current_task_id})'

            user_values = get_user_column_values(job_tasks[0])

            pool = job_tasks[0].get('pool')
            if pool is None:
                pool = '-'

            # Add worker information if job is assigned to a worker
            job_id = job_hash[1] if tasks_have_k8s_user else job_hash
            # job_id is now always an integer, use it to look up worker
            if job_id in job_to_worker and pool != '-':
                pool = f'{pool} (worker={job_to_worker[job_id]})'

            job_values = [
                job_id,
                '',
                *([''] if show_workspace else []),
                job_name,
                *user_values,
                '-',
                submitted,
                total_duration,
                job_duration,
                recovery_cnt,
                status_str,
                _fmt_batch_progress(job_tasks),
                pool,
            ]
            if show_all:
                details = job_tasks[current_task_id].get('details')
                failure_reason = job_tasks[current_task_id]['failure_reason']
                job_values.extend([
                    '-',
                    '-',
                    '-',
                    '-',
                    '-',
                    job_tasks[0]['schedule_state'],
                    generate_details(details, failure_reason),
                    job_tasks[0].get('metadata', {}).get('git_commit', '-'),
                ])
            if tasks_have_k8s_user:
                job_values.insert(0, job_tasks[0].get('user', '-'))
            job_table.add_row(job_values)

        # Check if this is a job group with auxiliary tasks.
        # is_primary_in_job_group: True/False for job groups, None otherwise.
        # We show [P] markers only for job groups that have auxiliary tasks.
        has_auxiliary_tasks = any(
            t.get('is_primary_in_job_group') is False for t in job_tasks)

        # How many rows each dynamic member has, so a multi-task member
        # shows its task ids and a single-task one shows '-', like top-level
        # jobs do.
        member_row_counts = collections.Counter(
            t['job_id'] for t in member_tasks)

        for task in job_tasks + member_tasks:
            is_member = task['job_id'] != group_id
            # The job['job_duration'] is already calculated in
            # dump_managed_job_queue().
            job_duration = log_utils.readable_time_duration(
                0, task['job_duration'], absolute=True)
            submitted = log_utils.readable_time_duration(task['submitted_at'])
            user_values = get_user_column_values(task)
            task_workspace = ('-'
                              if len(job_tasks) > 1 or is_member else workspace)
            pool = task.get('pool')
            if pool is None:
                pool = '-'

            # Add worker information if task is assigned to a worker
            task_job_id = task['job_id']
            if task_job_id in job_to_worker and pool != '-':
                pool = f'{pool} (worker={job_to_worker[task_job_id]})'

            # Add [P] marker for primary tasks in job groups with auxiliaries
            task_name = task['task_name']
            if (not is_member and has_auxiliary_tasks and
                    task.get('is_primary_in_job_group')):
                task_name = f'{task_name} [P]'

            if is_member:
                # A dynamic task (a job launched from this group) reads like
                # one of the group's tasks: its index numbers on from the
                # declared tasks, and `sky jobs logs <group> <index>` / `sky
                # jobs
                # cancel <group> --task <index>` address it. A multi-task
                # member shows `<index>.<task id>`. The member's own job id
                # is shown with -v; rows from before the index existed
                # always show it, in place of the index.
                dynamic_index = task.get('dynamic_task_index')
                if dynamic_index is None:
                    id_cell: Any = f' \u21B3 {task["job_id"]}'
                    task_cell: Any = (task['task_id']
                                      if member_row_counts[task['job_id']] > 1
                                      else '-')
                else:
                    id_cell = (f' \u21B3 {task["job_id"]}'
                               if show_all else ' \u21B3')
                    task_cell = (f'{dynamic_index}.{task["task_id"]}'
                                 if member_row_counts[task['job_id']] > 1 else
                                 dynamic_index)
            else:
                id_cell = task['job_id'] if len(job_tasks) == 1 else ' \u21B3'
                task_cell = task['task_id'] if len(job_tasks) > 1 else '-'

            values = [
                id_cell,
                task_cell,
                *([task_workspace] if show_workspace else []),
                task_name,
                *user_values,
                task['resources'],
                # SUBMITTED
                submitted if submitted != '-' else submitted,
                # TOT. DURATION
                log_utils.readable_time_duration(task['submitted_at'],
                                                 task['end_at'],
                                                 absolute=True),
                job_duration,
                task['recovery_count'],
                task['status'].colored_str(),
                _fmt_batch_progress(task),
                pool,
            ]
            if show_all:
                # schedule_state is only set at the job level, so if we have
                # more than one task, only display on the aggregated row.
                schedule_state = (task['schedule_state']
                                  if len(job_tasks) == 1 and not is_member else
                                  '-')
                infra_str = task.get('infra')
                if infra_str is None:
                    cloud = task.get('cloud')
                    if cloud is None:
                        # Backward compatibility for old jobs controller without
                        # cloud info returned, we parse it from the cluster
                        # resources
                        # TODO(zhwu): remove this after 0.12.0
                        cloud = task['cluster_resources'].split('(')[0].split(
                            'x')[-1]
                        task['cluster_resources'] = task[
                            'cluster_resources'].replace(f'{cloud}(',
                                                         '(').replace(
                                                             'x ', 'x')
                    region = task['region']
                    zone = task.get('zone')
                    if cloud == '-':
                        cloud = None
                    if region == '-':
                        region = None
                    if zone == '-':
                        zone = None
                    infra_str = infra_utils.InfraInfo(cloud, region,
                                                      zone).formatted_str()
                infra_str = _infra_str_with_region_display_name(task, infra_str)
                values.extend([
                    task.get('current_cluster_name', '-'),
                    task.get('job_id_on_pool_cluster', '-'),
                    # STARTED
                    log_utils.readable_time_duration(task['start_at']),
                    infra_str,
                    task['cluster_resources'],
                    schedule_state,
                    generate_details(task.get('details'),
                                     task['failure_reason']),
                ])

                values.append(task.get('metadata', {}).get('git_commit', '-'))
            if tasks_have_k8s_user:
                values.insert(0, task.get('user', '-'))
            job_table.add_row(values)

        if len(job_tasks) > 1:
            # Add a row to separate the aggregated job from the next job.
            job_table.add_row([''] * len(columns))
    status_str = ', '.join([
        f'{count} {status}' for status, count in sorted(status_counts.items())
    ])
    if status_str:
        status_str = f'In progress tasks: {status_str}'
    else:
        status_str = 'No in-progress managed jobs.'
    output = status_str
    if str(job_table):
        output += f'\n{job_table}'
    if return_rows:
        return job_table.rows
    return output


def _infra_str_with_region_display_name(task: Dict[str, Any],
                                        infra_str: str) -> str:
    """Returns the INFRA cell of a task, with the region's display name.

    The API server sets `region_display_name` for a task on a Kubernetes
    context that has one configured. The infra string built by the jobs
    controller, which does not see that config, is then rebuilt with it, the
    way `sky status` shows it. Without it (e.g. from an older API server),
    the given infra string is returned as is.
    """
    display_name = task.get('region_display_name')
    cloud = task.get('cloud')
    region = task.get('region')
    if not display_name or not cloud or not region or '-' in (cloud, region):
        return infra_str
    zone = task.get('zone')
    if zone == '-':
        zone = None
    return infra_utils.InfraInfo(cloud, region, zone).formatted_str(
        display_name=display_name,
        display_name_ambiguous=bool(task.get('region_display_name_ambiguous')))


def decode_managed_job_protos(
    job_protos: Iterable['managed_jobsv1_pb2.ManagedJobInfo']
) -> List[Dict[str, Any]]:
    """Decode job protos to dicts. Similar to load_managed_job_queue."""
    user_hash_to_user = global_user_state.get_users(
        set(job.user_hash for job in job_protos if job.user_hash))

    jobs = []
    for job_proto in job_protos:
        job_dict = _job_proto_to_dict(job_proto)
        user_hash = job_dict.get('user_hash', None)
        if user_hash is not None:
            # Skip jobs that do not have user_hash info.
            # TODO(cooperc): Remove check before 0.12.0.
            user = user_hash_to_user.get(user_hash, None)
            job_dict['user_name'] = user.name if user is not None else None
        jobs.append(job_dict)
    return jobs


def _job_proto_to_dict(
        job_proto: 'managed_jobsv1_pb2.ManagedJobInfo') -> Dict[str, Any]:
    job_dict = json_format.MessageToDict(
        job_proto,
        always_print_fields_with_no_presence=True,
        # Our API returns fields in snake_case.
        preserving_proto_field_name=True,
        use_integers_for_enums=True)
    for field in job_proto.DESCRIPTOR.fields:
        # Ensure optional fields are present with None values for
        # backwards compatibility with older clients.
        if field.has_presence and field.name not in job_dict:
            job_dict[field.name] = None
        # json_format.MessageToDict is meant for encoding to JSON,
        # and Protobuf encodes int64 as decimal strings in JSON,
        # so we need to convert them back to ints.
        # https://protobuf.dev/programming-guides/json/#field-representation
        if (field.type == descriptor.FieldDescriptor.TYPE_INT64 and
                job_dict.get(field.name) is not None):
            job_dict[field.name] = int(job_dict[field.name])
    job_dict['status'] = managed_job_state.ManagedJobStatus.from_protobuf(
        job_dict['status'])
    # For backwards compatibility, convert schedule_state to a string,
    # as we don't have the logic to handle it in our request
    # encoder/decoder, unlike status.
    schedule_state_enum = (
        managed_job_state.ManagedJobScheduleState.from_protobuf(
            job_dict['schedule_state']))
    job_dict['schedule_state'] = (schedule_state_enum.value
                                  if schedule_state_enum is not None else None)
    # Convert internal_external_ips from list of dicts to list of tuples
    # MessageToDict converts IpPair messages to dicts like
    # {"internal_ip": "...", "external_ip": "..."}, but ManagedJobRecord
    # expects a list of (internal_ip, external_ip) tuples.
    if 'internal_external_ips' in job_dict:
        ip_pairs = job_dict['internal_external_ips']
        if ip_pairs:
            job_dict['internal_external_ips'] = [
                (ip_pair.get('internal_ip', ''), ip_pair.get('external_ip', ''))
                for ip_pair in ip_pairs
            ]
        else:
            job_dict['internal_external_ips'] = None
    # Convert empty internal_services dict to None for consistency
    if 'internal_services' in job_dict and not job_dict['internal_services']:
        job_dict['internal_services'] = None
    return job_dict


def parse_job_cancel_file(content: str) -> Tuple[bool, Optional[int]]:
    """Parse the job cancel signal file to check if graceful cancel is enabled.

    Args:
        content: content of the signal file, if any.

    Returns:
        A tuple of whether graceful cancel is enabled, and cancel timeout if
        present.
    """
    graceful, graceful_timeout = False, None
    if content and content.startswith(_JOBS_GRACEFUL_CANCEL_SIGNAL):
        graceful = True
        if ':' in content:
            try:
                graceful_timeout = int(content.split(':')[1])
            except (ValueError, IndexError):
                logger.warning('Incorrect graceful signal contents. Got: '
                               f'{content}. Ignoring timeout...')
    return graceful, graceful_timeout


# Raised by the controller-side guard below when an infra filter reaches a
# controller too old to apply it. The API server matches on this to turn the
# generic non-zero exit into a clean, user-facing error.
INFRA_FILTER_UNSUPPORTED_MARKER = 'SKYPILOT_INFRA_FILTER_UNSUPPORTED'

# What the user is told when the filter reaches a controller too old to apply
# it. Deliberately says nothing about versions: the number a controller runs is
# not something a user can act on. What they can act on is that the controller
# upgrades itself the next time a managed job is launched on it.
INFRA_FILTER_UNSUPPORTED_MESSAGE = (
    'The jobs controller does not support filtering managed jobs by infra. '
    'Launching your next managed job updates the controller automatically; '
    'try this filter again after that.')

# The managed jobs version that first accepted `infra_match`.
INFRA_FILTER_MANAGED_JOBS_VERSION = 24

# Same for `include_tree`. A controller that predates it would ignore the
# flag and return only the requested jobs' rows, and the caller could not
# tell that the tree is missing. The generated code raises with this marker
# instead.
INCLUDE_TREE_UNSUPPORTED_MARKER = 'SKYPILOT_INCLUDE_TREE_UNSUPPORTED'
INCLUDE_TREE_UNSUPPORTED_MESSAGE = (
    'The jobs controller does not support loading a managed job together '
    'with the jobs launched under it. Launching your next managed job '
    'updates the controller automatically; try again after that.')
# The managed jobs version that first accepted `include_tree`.
INCLUDE_TREE_MANAGED_JOBS_VERSION = 27

# Same for `after_job_id`: a controller that predates it would return the
# first page again.
QUEUE_CURSOR_UNSUPPORTED_MARKER = 'SKYPILOT_QUEUE_CURSOR_UNSUPPORTED'
QUEUE_CURSOR_UNSUPPORTED_MESSAGE = (
    'The jobs controller does not support paging managed jobs by job id. '
    'Launching your next managed job updates the controller automatically; '
    'try again after that.')
# The managed jobs version that first accepted `after_job_id`.
QUEUE_CURSOR_MANAGED_JOBS_VERSION = 28
# The managed jobs version that first accepted `include_counts`.
QUEUE_COUNTS_MANAGED_JOBS_VERSION = 30


class ManagedJobCodeGen:
    """Code generator for managed job utility functions.

    Usage:

      >> codegen = ManagedJobCodeGen.show_jobs(...)
    """
    _PREFIX = textwrap.dedent("""\
        import sys
        from sky.jobs import utils
        from sky.jobs import state as managed_job_state
        from sky.jobs import constants as managed_job_constants

        managed_job_version = managed_job_constants.MANAGED_JOBS_VERSION

        # Plugins are only loaded for managed jobs version 13 and above.
        # Context-aware loading (PluginContext) was introduced in version 20.
        if managed_job_version >= 20:
            from sky import sky_logging as _sky_logging
            from sky.server import plugins
            # Suppress logging during plugin loading to prevent installation
            # logs from leaking into codegen output.
            with _sky_logging.silent():
                plugins.load_plugins(plugins.ExtensionContext(
                    context=plugins.PluginContext.CONTROLLER))
        elif managed_job_version >= 13:
            from sky import sky_logging as _sky_logging
            from sky.server import plugins
            with _sky_logging.silent():
                plugins.load_plugins(plugins.ExtensionContext())
        """)

    @classmethod
    def get_job_table(
        cls,
        skip_finished: bool = False,
        accessible_workspaces: Optional[List[str]] = None,
        job_ids: Optional[List[int]] = None,
        workspace_match: Optional[str] = None,
        name_match: Optional[str] = None,
        pool_match: Optional[str] = None,
        infra_match: Optional[str] = None,
        page: Optional[int] = None,
        limit: Optional[int] = None,
        user_hashes: Optional[List[Optional[str]]] = None,
        statuses: Optional[List[str]] = None,
        fields: Optional[List[str]] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        submitted_after: Optional[float] = None,
        submitted_before: Optional[float] = None,
        include_tree: bool = False,
        after_job_id: Optional[int] = None,
        include_counts: bool = True,
    ) -> str:
        marker = INFRA_FILTER_UNSUPPORTED_MARKER
        message = INFRA_FILTER_UNSUPPORTED_MESSAGE
        infra_version = INFRA_FILTER_MANAGED_JOBS_VERSION
        tree_marker = INCLUDE_TREE_UNSUPPORTED_MARKER
        tree_message = INCLUDE_TREE_UNSUPPORTED_MESSAGE
        tree_version = INCLUDE_TREE_MANAGED_JOBS_VERSION
        cursor_marker = QUEUE_CURSOR_UNSUPPORTED_MARKER
        cursor_message = QUEUE_CURSOR_UNSUPPORTED_MESSAGE
        cursor_version = QUEUE_CURSOR_MANAGED_JOBS_VERSION
        counts_version = QUEUE_COUNTS_MANAGED_JOBS_VERSION
        code = textwrap.dedent(f"""\
        # An infra filter a controller cannot apply must be an error, not a
        # silently wider answer: unlike every other filter here, dropping it
        # returns jobs on *other* infra -- a result that looks right and is
        # wrong. Checked on the controller, which is what knows its version.
        _infra_match = {infra_match!r}
        if _infra_match is not None and managed_job_version < {infra_version}:
            raise RuntimeError('{marker}: {message}')
        # Same for include_tree: an old controller would ignore it and return
        # only the requested jobs' rows.
        _include_tree = {include_tree!r}
        if _include_tree and managed_job_version < {tree_version}:
            raise RuntimeError('{tree_marker}: {tree_message}')
        # Same for after_job_id: an old controller would return the first
        # page again.
        _after_job_id = {after_job_id!r}
        if (_after_job_id is not None and
                managed_job_version < {cursor_version}):
            raise RuntimeError('{cursor_marker}: {cursor_message}')
        # Filter out is_primary_in_job_group for older controllers (< 15)
        _fields = {fields!r}
        if managed_job_version < 15 and _fields is not None:
            _fields = [f for f in _fields if f != 'is_primary_in_job_group']
        # Filter out batch fields for older controllers (< 18)
        _BATCH_FIELDS = {{'is_batch', 'batch_total_batches', 'batch_completed_batches'}}
        if managed_job_version < 18 and _fields is not None:
            _fields = [f for f in _fields if f not in _BATCH_FIELDS]
        # Filter out parent-link fields for older controllers (< 25)
        _PARENT_FIELDS = {{'root_job_id', 'parent_job_id', 'parent_task_id'}}
        if managed_job_version < 25 and _fields is not None:
            _fields = [f for f in _fields if f not in _PARENT_FIELDS]
        # Filter out the dynamic task index for older controllers (< 26)
        if managed_job_version < 26 and _fields is not None:
            _fields = [f for f in _fields if f != 'dynamic_task_index']
        if managed_job_version < 9:
            # For backward compatibility, since filtering is not supported
            # before #6652.
            # TODO(hailong): Remove compatibility before 0.12.0
            job_table = utils.dump_managed_job_queue()
        elif managed_job_version < 10:
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r})
        elif managed_job_version < 12:
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r},
                                statuses={statuses!r})
        elif managed_job_version < 14:
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r},
                                statuses={statuses!r},
                                fields=_fields)
        elif managed_job_version < 22:
            job_table = utils.dump_managed_job_queue(

                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r},
                                statuses={statuses!r},
                                fields=_fields,
                                sort_by={sort_by!r},
                                sort_order={sort_order!r})
        elif managed_job_version < {infra_version}:
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r},
                                statuses={statuses!r},
                                fields=_fields,
                                sort_by={sort_by!r},
                                sort_order={sort_order!r},
                                submitted_after={submitted_after!r},
                                submitted_before={submitted_before!r})
        elif managed_job_version < {tree_version}:
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                infra_match={infra_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r},
                                statuses={statuses!r},
                                fields=_fields,
                                sort_by={sort_by!r},
                                sort_order={sort_order!r},
                                submitted_after={submitted_after!r},
                                submitted_before={submitted_before!r})
        elif managed_job_version < {cursor_version}:
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                include_tree=_include_tree,
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                infra_match={infra_match!r},
                                page={page!r},
                                limit={limit!r},
                                user_hashes={user_hashes!r},
                                statuses={statuses!r},
                                fields=_fields,
                                sort_by={sort_by!r},
                                sort_order={sort_order!r},
                                submitted_after={submitted_after!r},
                                submitted_before={submitted_before!r})
        else:
            # An older controller computes the counts whatever was asked.
            _counts = ({{'include_counts': {include_counts!r}}}
                       if managed_job_version >= {counts_version} else {{}})
            job_table = utils.dump_managed_job_queue(
                                skip_finished={skip_finished},
                                accessible_workspaces={accessible_workspaces!r},
                                job_ids={job_ids!r},
                                include_tree=_include_tree,
                                workspace_match={workspace_match!r},
                                name_match={name_match!r},
                                pool_match={pool_match!r},
                                infra_match={infra_match!r},
                                page={page!r},
                                limit={limit!r},
                                after_job_id=_after_job_id,
                                user_hashes={user_hashes!r},
                                statuses={statuses!r},
                                fields=_fields,
                                sort_by={sort_by!r},
                                sort_order={sort_order!r},
                                submitted_after={submitted_after!r},
                                submitted_before={submitted_before!r},
                                **_counts)
        print(job_table, flush=True)
        """)
        return cls._build(code)

    @classmethod
    def cancel_managed_jobs(
        cls,
        *,
        name: Optional[str] = None,
        job_ids: Optional[List[int]] = None,
        pool: Optional[str] = None,
        all: bool = False,  # pylint: disable=redefined-builtin
        all_users: bool = False,
        graceful: bool = False,
        graceful_timeout: Optional[int] = None,
    ) -> str:
        """Unified cancel codegen.

        On controllers running ``MANAGED_JOBS_VERSION >= 19``, emits a
        single call to ``utils.cancel_managed_jobs`` — the one dispatch
        function that direct callers also use. On older controllers
        (``< 19``) that don't have the dispatcher, falls back to a
        targeted call to the underlying ``utils.cancel_jobs_by_id`` /
        ``cancel_job_by_name`` / ``cancel_jobs_by_pool`` chosen
        client-side based on the selector args.

        The cancel requester (``cancel_request_info``) is only passed to
        controllers running ``MANAGED_JOBS_VERSION >= 23``; older ones don't
        have the parameter, and simply record an unattributed cancel.
        """
        active_workspace = skypilot_config.get_active_workspace()
        # This runs on the API server, inside the request that asked for the
        # cancellation, so the requester comes from the ambient context; the
        # controller executing the generated code has no such context.
        cancel_request_info = CancelRequestInfo.from_request_context()

        # ``user_hash`` is intentionally omitted below — the controller runs
        # the generated code under ``_build()``, which exports
        # ``USER_ID_ENV_VAR`` to the caller's hash. The dispatcher defaults
        # ``user_hash=None``, and ``state.get_nonterminal_job_ids_by_name``
        # falls back to ``common_utils.get_user_hash()`` (reading the env
        # var) when ``user_hash`` is None — matching the old per-variant
        # codegens, which also never passed it.

        # Client-side pick of which legacy variant to emit for controllers
        # running ``managed_job_version < 19``. Each variant preserves the
        # per-version gating that its dedicated codegen method used before
        # we consolidated everything into ``cancel_managed_jobs``: older
        # controllers predate args like ``current_workspace``/``graceful``
        # and must not receive them. Lines are at column 0 here; the final
        # assembly indents them by 4 spaces so they nest under
        # ``if managed_job_version < 19:`` in the generated code.
        if all_users or all or job_ids:
            legacy_call_lines = [
                'if managed_job_version < 2:',
                # #4787: all_users not supported.
                f'    msg = utils.cancel_jobs_by_id({job_ids!r})',
                'elif managed_job_version < 4:',
                # #5660: current_workspace not supported.
                f'    msg = utils.cancel_jobs_by_id({job_ids!r}, '
                f'all_users={all_users!r})',
                'elif managed_job_version < 16:',
                # graceful/graceful_timeout not supported.
                f'    msg = utils.cancel_jobs_by_id({job_ids!r}, '
                f'all_users={all_users!r}, '
                f'current_workspace={active_workspace!r})',
                'else:',
                f'    msg = utils.cancel_jobs_by_id({job_ids!r}, '
                f'all_users={all_users!r}, '
                f'current_workspace={active_workspace!r}, '
                f'graceful={graceful!r}, '
                f'graceful_timeout={graceful_timeout!r})',
            ]
        elif name is not None:
            legacy_call_lines = [
                'if managed_job_version < 4:',
                # #5660: current_workspace not supported.
                f'    msg = utils.cancel_job_by_name({name!r})',
                'elif managed_job_version < 16:',
                # graceful/graceful_timeout not supported.
                f'    msg = utils.cancel_job_by_name({name!r}, '
                f'{active_workspace!r})',
                'else:',
                f'    msg = utils.cancel_job_by_name({name!r}, '
                f'{active_workspace!r}, '
                f'graceful={graceful!r}, '
                f'graceful_timeout={graceful_timeout!r})',
            ]
        else:
            assert pool is not None, (job_ids, name, pool, all)
            # cancel_jobs_by_pool had no historical version gating.
            legacy_call_lines = [
                f'msg = utils.cancel_jobs_by_pool({pool!r}, '
                f'{active_workspace!r})',
            ]

        legacy_block = '\n'.join(f'    {line}' for line in legacy_call_lines)
        dispatch_args = (f'        name={name!r},\n'
                         f'        job_ids={job_ids!r},\n'
                         f'        pool={pool!r},\n'
                         f'        all={all!r},\n'
                         f'        all_users={all_users!r},\n'
                         f'        graceful={graceful!r},\n'
                         f'        graceful_timeout={graceful_timeout!r},\n'
                         f'        current_workspace={active_workspace!r},\n')
        requester_arg = ''
        if cancel_request_info is not None:
            requester_arg = (
                f'        cancel_request_info=utils.CancelRequestInfo(\n'
                f'            user_hash={cancel_request_info.user_hash!r},\n'
                f'            user_name={cancel_request_info.user_name!r},\n'
                f'            request_id={cancel_request_info.request_id!r},\n'
                f'        ),\n')
        code = (f'if managed_job_version < 19:\n'
                f'{legacy_block}\n'
                f'elif managed_job_version < 23:\n'
                f'    msg = utils.cancel_managed_jobs(\n'
                f'{dispatch_args}'
                f'    )\n'
                f'else:\n'
                f'    msg = utils.cancel_managed_jobs(\n'
                f'{dispatch_args}'
                f'{requester_arg}'
                f'    )\n'
                f'print(msg, end="", flush=True)\n')
        return cls._build(code)

    @classmethod
    def get_version_and_job_table(cls) -> str:
        """Generate code to get controller version and raw job table."""
        code = textwrap.dedent("""\
        from sky.skylet import constants as controller_constants

        # Get controller version
        controller_version = controller_constants.SKYLET_VERSION
        print(f"controller_version:{controller_version}", flush=True)

        # Get and print raw job table (load_managed_job_queue can parse this directly)
        job_table = utils.dump_managed_job_queue()
        print(job_table, flush=True)
        """)
        return cls._build(code)

    @classmethod
    def get_version(cls) -> str:
        """Generate code to get controller version."""
        code = textwrap.dedent("""\
        from sky.skylet import constants as controller_constants

        # Get controller version
        controller_version = controller_constants.SKYLET_VERSION
        print(f"controller_version:{controller_version}", flush=True)
        """)
        return cls._build(code)

    @classmethod
    def get_all_job_ids_by_name(cls, job_name: Optional[str]) -> str:
        code = textwrap.dedent(f"""\
        from sky.utils import message_utils
        job_id = managed_job_state.get_all_job_ids_by_name({job_name!r})
        print(message_utils.encode_payload(job_id), end="", flush=True)
        """)
        return cls._build(code)

    @classmethod
    def get_debug_dump_manifest(cls, job_ids: List[int]) -> str:
        code = textwrap.dedent(f"""\
        from sky.utils import message_utils
        if managed_job_version >= 17:
            result = utils.collect_debug_dump_manifest({job_ids!r})
            print(message_utils.encode_payload(result), end="", flush=True)
        else:
            print(message_utils.encode_payload({{
                'inline_data': [], 'file_paths': [], 'errors': [
                {{'component': 'managed_jobs', 'resource': 'debug_dump',
                  'error': 'Controller version too old (requires >= 17)'}}
            ]}}), end="", flush=True)
        """)
        return cls._build(code)

    @classmethod
    def stream_logs(cls,
                    job_name: Optional[str],
                    job_id: Optional[int],
                    follow: bool = True,
                    controller: bool = False,
                    tail: Optional[int] = None,
                    tail_offset: Optional[int] = None,
                    task: Optional[Union[str, int]] = None) -> str:
        code = textwrap.dedent(f"""\
        if managed_job_version < 6:
            # Versions before 6 did not support tail parameter
            result = utils.stream_logs(job_id={job_id!r}, job_name={job_name!r},
                                    follow={follow}, controller={controller})
        elif managed_job_version < 15:
            # Versions before 15 did not support task parameter
            result = utils.stream_logs(job_id={job_id!r}, job_name={job_name!r},
                                    follow={follow}, controller={controller}, tail={tail!r})
        elif managed_job_version < 21:
            # Versions before 21 did not support tail_offset parameter
            result = utils.stream_logs(job_id={job_id!r}, job_name={job_name!r},
                                    follow={follow}, controller={controller}, tail={tail!r},
                                    task={task!r})
        else:
            result = utils.stream_logs(job_id={job_id!r}, job_name={job_name!r},
                                    follow={follow}, controller={controller}, tail={tail!r},
                                    tail_offset={tail_offset!r}, task={task!r})
        if managed_job_version < 3:
            # Versions 2 and older did not return a retcode, so we just print
            # the result.
            # TODO: Remove compatibility before 0.12.0
            print(result, flush=True)
        else:
            msg, retcode = result
            print(msg, flush=True)
            sys.exit(retcode)
        """)
        return cls._build(code)

    @classmethod
    def set_pending(cls,
                    job_id: int,
                    managed_job_dag: 'dag_lib.Dag',
                    workspace: str,
                    entrypoint: str,
                    user_hash: Optional[str] = None) -> str:
        dag_name = managed_job_dag.name
        pool = managed_job_dag.pool
        # Execution mode: 'parallel' for job groups, 'serial' for pipelines and
        # single jobs
        execution = (managed_job_dag.execution.value
                     if managed_job_dag.execution else DEFAULT_EXECUTION.value)
        # Add the managed job to queue table.
        code = textwrap.dedent(f"""\
            set_job_info_kwargs = {{'workspace': {workspace!r}}}
            if managed_job_version < 4:
                set_job_info_kwargs = {{}}
            if managed_job_version >= 5:
                set_job_info_kwargs['entrypoint'] = {entrypoint!r}
            if managed_job_version >= 8:
                from sky.serve import serve_state
                pool_hash = None
                if {pool!r} != None:
                    pool_hash = serve_state.get_service_hash({pool!r})
                set_job_info_kwargs['pool'] = {pool!r}
                set_job_info_kwargs['pool_hash'] = pool_hash
            if managed_job_version >= 11:
                set_job_info_kwargs['user_hash'] = {user_hash!r}
            if managed_job_version >= 15:
                set_job_info_kwargs['execution'] = {execution!r}
            managed_job_state.set_job_info(
                {job_id}, {dag_name!r}, **set_job_info_kwargs)
            """)
        for task_id, task in enumerate(managed_job_dag.tasks):
            resources_str = backend_utils.get_task_resources_str(
                task, is_managed_job=True)
            # For job groups, determine which tasks are primary vs auxiliary.
            # For non-job-groups, is_primary_in_job_group=None for all tasks.
            is_primary_in_job_group: Optional[bool] = None
            if managed_job_dag.is_job_group():
                is_primary_in_job_group = (
                    managed_job_dag.primary_tasks is None or
                    task.name in managed_job_dag.primary_tasks)
            code += textwrap.dedent(f"""\
                if managed_job_version < 7:
                    managed_job_state.set_pending({job_id}, {task_id},
                                    {task.name!r}, {resources_str!r})
                elif managed_job_version < 15:
                    managed_job_state.set_pending({job_id}, {task_id},
                                    {task.name!r}, {resources_str!r},
                                    {task.metadata_json!r})
                else:
                    managed_job_state.set_pending({job_id}, {task_id},
                                    {task.name!r}, {resources_str!r},
                                    {task.metadata_json!r},
                                    {is_primary_in_job_group!r})
                """)
        return cls._build(code)

    @classmethod
    def _build(cls, code: str) -> str:
        generated_code = cls._PREFIX + '\n' + code
        # Use the local user id to make sure the operation goes to the correct
        # user.
        return (
            f'export {constants.USER_ID_ENV_VAR}='
            f'"{common_utils.get_user_hash()}"; '
            f'{constants.SKY_PYTHON_CMD} -u -c {shlex.quote(generated_code)}')
