"""Executor for the requests.

We start limited number of workers for long-running requests, and
significantly more workers for short-running requests. This is to optimize the
resource usage and the latency of the requests.

* Long-running requests are those requests that can take a long time to finish
and more resources are needed, such as cluster launching, starting, job
submission, managed job submission, etc.

* Short-running requests are those requests that can be done quickly, and
require a quick response, such as status check, job status check, etc.

With more short-running workers, we can serve more short-running requests in
parallel, and reduce the latency.

The number of the workers is determined by the system resources.

See the [README.md](../README.md) for detailed architecture of the executor.
"""
import asyncio
import concurrent.futures
import contextlib
import dataclasses
import enum
import functools
import inspect
import multiprocessing
import os
import queue as queue_lib
import re
import signal
import sys
import threading
import time
import typing
from typing import (Any, Awaitable, Callable, ContextManager, Dict, Generator,
                    List, Optional, Set, TextIO, Tuple)

import psutil
import setproctitle

from sky import exceptions
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import kubernetes as kubernetes_adaptor
from sky.metrics import utils as metrics_utils
from sky.schemas.api import responses
from sky.server import caller_usage
from sky.server import clean_env as clean_env_module
from sky.server import common as server_common
from sky.server import config as server_config
from sky.server import constants as server_constants
from sky.server import daemons
from sky.server import metrics as metrics_lib
from sky.server import plugin_hooks
from sky.server import plugins
from sky.server import versions
from sky.server.auth import loopback
from sky.server.requests import event_loop
from sky.server.requests import heavy_requests
from sky.server.requests import idempotency
from sky.server.requests import payloads
from sky.server.requests import preconditions
from sky.server.requests import process
from sky.server.requests import request_names
from sky.server.requests import requests as api_requests
from sky.server.requests import threads
from sky.server.requests import workspace_access
from sky.server.requests.queues import base as queue_base
from sky.skylet import constants
from sky.usage import constants as usage_constants
from sky.users import permission
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import context
from sky.utils import context_utils
from sky.utils import env_options
from sky.utils import locks
from sky.utils import subprocess_utils
from sky.utils import tempstore
from sky.utils import timeline
from sky.utils.db import db_utils
from sky.workspaces import constants as workspace_constants
from sky.workspaces import core as workspaces_core

if typing.TYPE_CHECKING:
    import types

# pylint: disable=ungrouped-imports
if sys.version_info >= (3, 10):
    from typing import ParamSpec
else:
    from typing_extensions import ParamSpec

P = ParamSpec('P')
logger = sky_logging.init_logger(__name__)

# On macOS, the default start method for multiprocessing is 'fork', which
# can cause issues with certain types of resources, including those used in
# the QueueManager in mp_queue.py.
# The 'spawn' start method is generally more compatible across different
# platforms, including macOS. This remains the default start method for the
# queue-manager process and any other multiprocessing use; executor worker
# pools may use a different start method, see _get_executor_mp_context().
multiprocessing.set_start_method('spawn', force=True)

# Start method used for executor worker processes only. Defaults to the global
# 'spawn' method above (no behavior change). 'spawn' re-imports the whole sky
# package in every new worker, costing several CPU-seconds per process; when
# many workers start at once (e.g. a burst of long requests filling the pool)
# these concurrent cold imports can saturate the CPU. Setting this to
# 'forkserver' makes workers fork from a server process that has sky (and
# plugins) pre-imported, so worker startup is nearly free and the imported
# pages are shared copy-on-write. Opt-in via env var while the forkserver path
# is being validated.
EXECUTOR_START_METHOD_ENV = 'SKYPILOT_API_SERVER_EXECUTOR_START_METHOD'
# Module preloaded into the forkserver; see _forkserver_preload.py.
_FORKSERVER_PRELOAD = ['sky.server.requests._forkserver_preload']
# 'fork' is not allowed: the API server is multithreaded, so a forked worker
# could inherit a lock whose owner thread does not exist in the worker.
_EXECUTOR_START_METHODS = ('spawn', 'forkserver')
# How long to wait for the fork server to finish its preload.
_FORKSERVER_READY_TIMEOUT_SECONDS = 30
_FORKSERVER_READY_POLL_SECONDS = 0.2


def _noop() -> None:
    pass


def _forkserver_ready(ctx: Any, cancel_event: threading.Event) -> bool:
    """Wait until the fork server can fork workers, by forking one process.

    ``Process.start()`` blocks with no timeout until the preload is done, and
    a worker pool calls it with the pool lock held. So call this before the
    pool exists. Returns False if the fork server fails, is not ready in
    _FORKSERVER_READY_TIMEOUT_SECONDS, or cancel_event is set.
    """
    finished = threading.Event()
    errors: List[Exception] = []

    def _probe() -> None:
        try:
            proc = ctx.Process(target=_noop, daemon=True)
            proc.start()
        except Exception as e:  # pylint: disable=broad-except
            errors.append(e)
            return
        finally:
            finished.set()
        # The fork is all that is needed; skip the rest of the child's startup.
        proc.kill()
        proc.join()

    threading.Thread(target=_probe, name='forkserver-probe',
                     daemon=True).start()
    deadline = time.monotonic() + _FORKSERVER_READY_TIMEOUT_SECONDS
    while not finished.wait(_FORKSERVER_READY_POLL_SECONDS):
        if cancel_event.is_set():
            return False
        if time.monotonic() > deadline:
            logger.warning('The fork server was not ready in '
                           f'{_FORKSERVER_READY_TIMEOUT_SECONDS}s; falling '
                           'back to \'spawn\' for executor workers.')
            return False
    if errors:
        logger.warning('The fork server failed to start; falling back to '
                       '\'spawn\' for executor workers: '
                       f'{common_utils.format_exception(errors[0])}')
        return False
    return True


def _get_executor_mp_context(
        cancel_event: threading.Event) -> multiprocessing.context.BaseContext:
    """Build the multiprocessing context for executor worker pools.

    Honors EXECUTOR_START_METHOD_ENV; falls back to the process-wide default
    ('spawn') so the behavior is unchanged unless explicitly opted in. With
    'forkserver', blocks until the fork server is ready; setting cancel_event
    ends the wait.
    """
    method = os.environ.get(EXECUTOR_START_METHOD_ENV, 'spawn').strip().lower()
    supported = [
        m for m in _EXECUTOR_START_METHODS
        if m in multiprocessing.get_all_start_methods()
    ]
    if method not in supported:
        logger.warning(
            'Unsupported executor start method %r (supported on this '
            'platform: %s); falling back to %r.', method, supported, 'spawn')
        method = 'spawn'
    ctx = multiprocessing.get_context(method)
    if method == 'forkserver':
        # Preload sky (and plugins) into the fork server so forked workers
        # inherit them instead of re-importing on every start.
        ctx.set_forkserver_preload(_FORKSERVER_PRELOAD)
        if not _forkserver_ready(ctx, cancel_event):
            ctx = multiprocessing.get_context('spawn')
    return ctx


# An upper limit of max threads for request execution per server process that
# unlikely to be reached to allow higher concurrency while still prevent the
# server process become overloaded.
_REQUEST_THREADS_LIMIT = 128

# Limit for the auth executor. Sized against the sync DB connection pool, not
# against a request rate: these threads do DB lookups, so a worker cannot have
# more of them doing useful work than it has connections, and the rest would
# just queue inside the pool. The ceiling is single-digit per worker today, so
# this leaves several times the headroom needed while staying far below the
# point where the sheer number of threads in one process starts slowing its
# request handling down.
_AUTH_THREADS_LIMIT = 32
# Auth lookups that may wait for a free auth thread; the next one gets a 503.
_AUTH_QUEUED_LIMIT = 4 * _AUTH_THREADS_LIMIT
# Threads each executor starts when the server process starts; the rest start
# on demand and are kept for reuse.
_REQUEST_THREADS_WARM = 16
_AUTH_THREADS_WARM = 8

# Max length of the retry reason in a request's backoff status message; the
# reason comes from the exception message, so truncate to keep it readable.
_RETRY_STATUS_MSG_REASON_MAX_LEN = 200

# How long a request worker waits before polling its empty queue again.
_IDLE_POLL_SECONDS = 0.1
# Heavy requests take seconds to minutes, so their queue is polled less often.
_HEAVY_IDLE_POLL_SECONDS = 1.0
# How long the heavy worker waits after requeueing a request whose user already
# runs a heavy request of the same name.
_HEAVY_USER_BUSY_BACKOFF_SECONDS = 1.0

# Backoff after a failed worker turn, so a persistent error (e.g. the queue
# manager died) does not spin the worker or flood the log.
_WORKER_BACKOFF_INITIAL_SECONDS = 0.1
_WORKER_BACKOFF_MAX_FACTOR = 50
# Backoff adds jitter after its own cap, so the wait is capped here as well.
_WORKER_BACKOFF_MAX_SECONDS = (_WORKER_BACKOFF_INITIAL_SECONDS *
                               _WORKER_BACKOFF_MAX_FACTOR)

_REQUEST_THREAD_EXECUTOR_LOCK = threading.Lock()
# A dedicated thread pool executor for synced requests execution in coroutine to
# avoid:
# 1. blocking the event loop;
# 2. exhausting the default thread pool executor of event loop;
_REQUEST_THREAD_EXECUTOR: Optional[threads.OnDemandThreadExecutor] = None
# How often a request running in coroutine checks whether it was cancelled.
_COROUTINE_CANCEL_CHECK_INTERVAL_SECONDS = 0.5

# Keeps in-process request tasks alive until they finish.
_in_process_tasks: Set[asyncio.Task] = set()
# Per server process; keeps most of the request thread executor for log
# streaming and auth lookups, which have no queue to fall back to.
_MAX_IN_PROCESS_REQUESTS = 16


class ExecutionMode(enum.Enum):
    """How the API server process that schedules a request executes it."""
    # Write the request row and queue the request for a worker process.
    QUEUE = 'queue'
    # Write the request row and run the request in this process's request
    # thread executor; queue it when this process is at capacity.
    IN_PROCESS = 'in_process'
    # The execution policy handled the request and answers the client; no
    # request row is written, so its request ID cannot be fetched, and a
    # request sent again with the same idempotency key is handled again.
    HANDLED = 'handled'


@dataclasses.dataclass
class RequestToSchedule:
    """A request that is about to be scheduled.

    request_body is already stamped with the caller's identity. An execution
    policy may replace func, e.g. to wrap the entrypoint; the replacement is
    what runs and what the request row records.
    """
    request_id: str
    # With the 'sky.' prefix.
    request_name: str
    request_body: payloads.RequestBody
    # The user the request runs as.
    user_id: str
    func: Callable[..., Any]
    schedule_type: api_requests.ScheduleType
    request_cluster_name: Optional[str]
    ignore_return_value: bool


ExecutionPolicy = Callable[[RequestToSchedule], Awaitable[ExecutionMode]]

_execution_policy: Optional[ExecutionPolicy] = None


def set_execution_policy(policy: Optional[ExecutionPolicy]) -> None:
    """Sets how this API server process executes the requests it schedules.

    schedule_request_async awaits the policy in the context of the HTTP
    request, before the request row is written, for every request that has no
    precondition and is not retryable. Exceptions raised by the policy
    propagate to the caller. Without a policy, every request is queued.

    Must be called in every API server process that schedules requests, e.g.
    from a plugin's install().
    """
    global _execution_policy
    _execution_policy = policy


_sync_call_max_limit: Optional[int] = None


def set_sync_calls(max_limit: Optional[int]) -> None:
    """Advertises in /api/health that this process answers sync calls.

    Clients then send server_constants.SYNC_CALL_HEADER, and a request with a
    `limit` argument is answered in the response only when the limit is at most
    max_limit. None stops advertising. Must be called in every API server
    process that answers sync calls, e.g. from a plugin's install().
    """
    global _sync_call_max_limit
    _sync_call_max_limit = max_limit


def get_sync_call_max_limit() -> Optional[int]:
    """The max_limit set by set_sync_calls, or None."""
    return _sync_call_max_limit


def run_request_inline(
        request: RequestToSchedule,
        executor: concurrent.futures.Executor) -> 'asyncio.Task[Any]':
    """Runs a request's entrypoint in a thread of executor.

    The entrypoint runs under the request's env and config overrides, as an
    in-process request does, but nothing is recorded: no request row and no
    log file. Cancelling the returned task cancels the request's context,
    which the entrypoint observes at its next cancellation check.

    Returns:
        A task with the entrypoint's return value, or what it raised.
    """
    # A task of its own keeps the request's context out of the caller's.
    return asyncio.create_task(_run_request_inline(request, executor))


async def _run_request_inline(request: RequestToSchedule,
                              executor: concurrent.futures.Executor) -> Any:
    ctx = context.initialize()
    try:
        return await context_utils.to_thread_with_executor(
            executor, _execute_with_config_override, request.func,
            request.request_body, request.request_id, request.request_name,
            _caller_of(request.user_id,
                       request.request_body), caller_usage.KIND_SYNC,
            **request.request_body.to_kwargs())
    finally:
        ctx.cancel()


def _has_in_process_capacity() -> bool:
    if len(_in_process_tasks) >= _MAX_IN_PROCESS_REQUESTS:
        return False
    try:
        get_request_thread_executor().check_available()
    except exceptions.ConcurrentWorkerExhaustedError:
        return False
    return True


def get_request_thread_executor() -> threads.OnDemandThreadExecutor:
    """Lazy init and return the request thread executor for current process."""
    global _REQUEST_THREAD_EXECUTOR
    if _REQUEST_THREAD_EXECUTOR is not None:
        return _REQUEST_THREAD_EXECUTOR
    with _REQUEST_THREAD_EXECUTOR_LOCK:
        if _REQUEST_THREAD_EXECUTOR is None:
            _REQUEST_THREAD_EXECUTOR = threads.OnDemandThreadExecutor(
                name='request_thread_executor',
                max_workers=_REQUEST_THREADS_LIMIT)
        return _REQUEST_THREAD_EXECUTOR


_AUTH_THREAD_EXECUTOR_LOCK = threading.Lock()
# A separate pool for the short DB lookups that authentication middleware runs
# on every request. Kept apart from _REQUEST_THREAD_EXECUTOR because the two
# have very different lifetimes: a worker in the request executor can be held
# for the whole life of a streaming request (e.g. `sky jobs logs` on a queued
# job runs for as long as the job does), while these lookups take under a
# millisecond. Sharing one pool means enough concurrent streams starve
# authentication, and every request fails with 503 -- including requests that
# have nothing to do with streaming. Separate pools keep that failure confined
# to the streaming endpoints.
_AUTH_THREAD_EXECUTOR: Optional[threads.OnDemandThreadExecutor] = None


def get_auth_thread_executor() -> threads.OnDemandThreadExecutor:
    """Lazy init and return the auth thread executor for current process.

    For short, latency-sensitive work on the request hot path -- primarily the
    DB lookups done by authentication middleware. A lookup that finds every
    thread busy waits for one, up to _AUTH_QUEUED_LIMIT of them; callers bound
    the wait with a deadline. Do not
    submit long-running or streaming work here; that belongs in
    ``get_request_thread_executor()``.
    """
    global _AUTH_THREAD_EXECUTOR
    if _AUTH_THREAD_EXECUTOR is not None:
        return _AUTH_THREAD_EXECUTOR
    with _AUTH_THREAD_EXECUTOR_LOCK:
        if _AUTH_THREAD_EXECUTOR is None:
            _AUTH_THREAD_EXECUTOR = threads.OnDemandThreadExecutor(
                name='auth_thread_executor',
                max_workers=_AUTH_THREADS_LIMIT,
                max_queued=_AUTH_QUEUED_LIMIT)
        return _AUTH_THREAD_EXECUTOR


def warm_thread_executors() -> None:
    """Starts the warm threads of the request and auth executors.

    Thread start waits for the GIL, so call this off the event loop.
    """
    get_request_thread_executor().prestart(_REQUEST_THREADS_WARM)
    get_auth_thread_executor().prestart(_AUTH_THREADS_WARM)


class RequestQueue:
    """The queue for the requests.

    Wraps a QueueBackend instance. The elements in the queue are tuples of
    (request_id, ignore_return_value, retryable).
    """

    def __init__(self, queue_backend_impl: queue_base.QueueBackend) -> None:
        self._backend = queue_backend_impl

    def put(self, request: Tuple[str, bool, bool]) -> None:
        """Put a request to the queue.

        Args:
            request: A tuple of request_id, ignore_return_value, and retryable.
        """
        self._backend.put(request)

    async def put_async(self, request: Tuple[str, bool, bool]) -> None:
        """Put a request to the queue, async.

        Args:
            request: A tuple of request_id, ignore_return_value, and retryable.
        """
        await self._backend.put_async(request)

    def get(self) -> Optional[Tuple[str, bool, bool]]:
        """Get a request from the queue.

        It is non-blocking if the queue is empty, and returns None.

        Returns:
            A tuple of request_id, ignore_return_value, and retryable.
        """
        return self._backend.get()

    def __len__(self) -> int:
        """Get the length of the queue."""
        return self._backend.qsize()


# The active queue factory, set during start().
_queue_factory: Optional[queue_base.QueueBackendFactory] = None


@functools.lru_cache(maxsize=1)
def eager_workers_enabled() -> bool:
    """Whether executor pools start all their workers at boot (warm start).

    True when SKYPILOT_EAGER_EXECUTOR_WORKERS is set, unless the state DB is
    Postgres without a connection pooler: then every started worker keeps its
    own DB connections, which could exhaust the database. Cached per process.
    """
    if not env_options.Options.EAGER_EXECUTOR_WORKERS.get():
        return False
    if (os.environ.get(constants.ENV_VAR_DB_CONNECTION_URI) and
            not db_utils.pooler_configured()):
        logger.warning(
            f'{env_options.Options.EAGER_EXECUTOR_WORKERS.env_key} is set, '
            'but the Postgres state DB is not behind a connection pooler '
            f'({constants.ENV_VAR_DB_POOL_HOSTPORT} or '
            f'{constants.ENV_VAR_DB_POOL_CONNECTION_URI}); executor workers '
            'will start on demand.')
        return False
    if not env_options.Options.MEMORY_AWARE_WORKER_SIZING.get():
        logger.warning(
            f'{env_options.Options.EAGER_EXECUTOR_WORKERS.env_key} starts '
            'every executor worker, but '
            f'{env_options.Options.MEMORY_AWARE_WORKER_SIZING.env_key} is off, '
            'so the pools may not fit in memory once all workers are up.')
    return True


def executor_initializer(proc_group: str,
                         clean_env: Optional[Dict[str, str]] = None):
    setproctitle.setproctitle(f'SkyPilot:executor:{proc_group}:'
                              f'{multiprocessing.current_process().pid}')
    # Same rationale as in sky.server.uvicorn.Server.run: reap this
    # executor's prometheus multiproc files when it exits. Must run before
    # anything (plugins included) writes a live gauge in this process.
    metrics_lib.register_multiproc_cleanup_atexit()
    # Load plugins for executor process.
    plugins.load_plugins(
        plugins.ExtensionContext(context=plugins.PluginContext.EXECUTOR))
    # The main API server process captures its env at startup and forwards
    # it via initargs (see RequestWorker.run). Adopt that snapshot directly
    # so the worker doesn't depend on its own spawn-time os.environ, which
    # for a lazy-spawned burst worker could reflect a coroutine-path
    # request mid-pollution in the main process.
    if clean_env is not None:
        clean_env_module.set_clean_server_env(clean_env)
    # Executor never stops, unless the whole process is killed.
    threading.Thread(target=metrics_lib.process_monitor,
                     args=(f'worker:{proc_group}', threading.Event()),
                     daemon=True).start()


def _request_is_gone_or_cancelled(request_id: str) -> bool:
    """Cancellation check passed to ``ContinueCondition.wait()``.

    A request cancelled (or gone) while paused must not be re-queued.
    """
    request = api_requests.get_request(request_id, fields=['status'])
    return (request is None or
            request.status == api_requests.RequestStatus.CANCELLED)


def _waiting_status_msg(reason: str, retry_suffix: str) -> str:
    """Format a parked request's status message from a reason.

    Single source of formatting for both the message written when the request
    parks and the refreshes a continue condition pushes while it stays parked,
    so the two cannot drift.
    """
    # status_msg is a single-line field, so strip color and collapse
    # whitespace; the reason comes from an exception message or a live probe,
    # so truncate to keep it readable.
    reason = ' '.join(common_utils.remove_color(reason).split())
    if len(reason) > _RETRY_STATUS_MSG_REASON_MAX_LEN:
        reason = reason[:_RETRY_STATUS_MSG_REASON_MAX_LEN].rstrip() + '...'
    return (f'{reason} ({retry_suffix})'
            if reason else retry_suffix.capitalize())


def _refresh_waiting_status_msg(request_id: str, retry_suffix: str,
                                reason: str) -> None:
    """Re-write a still-parked request's status message with a fresh reason.

    Only touches a request that is still WAITING: the wait runs concurrently
    with cancellation and with the resume that follows it, and a late refresh
    must not resurrect a parked message on a request that has moved on.
    """
    with api_requests.update_request(request_id) as request_task:
        if (request_task is None or
                request_task.status != api_requests.RequestStatus.WAITING):
            return
        request_task.status_msg = _waiting_status_msg(reason, retry_suffix)


def _condition_wait_kwargs(wait_fn: Callable, *, is_cancelled: Callable,
                           fallback_wait_seconds: float,
                           update_status_msg: Callable) -> Dict[str, Any]:
    """Build the kwargs for a wait, tolerating an older signature.

    The continue-condition contract is duck-typed (see
    ``continue_condition.ContinueCondition``), and implementations live in
    separately versioned packages, so ``update_status_msg`` is passed only to
    a wait that accepts it rather than raising TypeError on one that does not.

    The probe reads the signature, so a wait wrapped by a decorator that
    neither ``functools.wraps`` it nor declares ``**kwargs`` is treated as not
    accepting the callback: the wait still runs, it just never reports a
    reason.
    """
    kwargs: Dict[str, Any] = {
        'is_cancelled': is_cancelled,
        'fallback_wait_seconds': fallback_wait_seconds,
    }
    parameters = inspect.signature(wait_fn).parameters
    if ('update_status_msg' in parameters or
            any(parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values())):
        kwargs['update_status_msg'] = update_status_msg
    return kwargs


def _wait_for_continue_condition(
        condition: Any, *, is_cancelled: Callable[[], bool],
        fallback_wait_seconds: float,
        update_status_msg: Callable[[str], None]) -> bool:
    """Run a continue condition's wait in the calling thread."""
    kwargs = _condition_wait_kwargs(condition.wait,
                                    is_cancelled=is_cancelled,
                                    fallback_wait_seconds=fallback_wait_seconds,
                                    update_status_msg=update_status_msg)
    return condition.wait(**kwargs)


def _async_condition_wait(condition: Any) -> Optional[Callable]:
    """The condition's ``wait_async`` coroutine function, if it has one.

    Only a real coroutine function opts a condition into the shared waiter
    loop: a plain callable that happens to be named ``wait_async`` cannot be
    awaited, and silently degrading it to the fallback wait would discard the
    condition's actual policy in ``wait()``.
    """
    wait_async = getattr(condition, 'wait_async', None)
    return wait_async if inspect.iscoroutinefunction(wait_async) else None


class RequestWorker:
    """A worker that polls requests from the queue and runs them.

    The worker can run at least `garanteed_parallelism` requests in parallel.
    If there are more resources available, it can spin up extra workers up to
    `garanteed_parallelism + burstable_parallelism`.
    """

    # The type of queue this worker works on.
    schedule_type: api_requests.ScheduleType
    # The least number of requests that this worker can run in parallel.
    garanteed_parallelism: int
    # The extra number of requests that this worker can run in parallel
    # if there are available CPU/memory resources.
    burstable_parallelism: int = 0

    def __init__(self, schedule_type: api_requests.ScheduleType,
                 config: server_config.WorkerConfig) -> None:
        self.schedule_type = schedule_type
        self.garanteed_parallelism = config.garanteed_parallelism
        self.burstable_parallelism = config.burstable_parallelism
        self.num_db_connections_per_worker = (
            config.num_db_connections_per_worker)
        self._thread: Optional[threading.Thread] = None
        self._cancel_event = threading.Event()
        # Locks of heavy requests that finished. A lock is released by the
        # thread that acquired it, since file locks are held per thread.
        self._finished_user_locks: queue_lib.SimpleQueue = (
            queue_lib.SimpleQueue())
        self._reset_backoff()

    def _reset_backoff(self) -> None:
        self._backoff = common_utils.Backoff(
            initial_backoff=_WORKER_BACKOFF_INITIAL_SECONDS,
            max_backoff_factor=_WORKER_BACKOFF_MAX_FACTOR)

    def __str__(self) -> str:
        return f'Worker(schedule_type={self.schedule_type.value})'

    def run_in_background(self) -> None:
        # Thread dispatcher is sufficient for current scale, refer to
        # tests/load_tests/test_queue_dispatcher.py for more details.
        # Use daemon thread for automatic cleanup.
        thread = threading.Thread(target=self.run, daemon=True)
        thread.start()
        self._thread = thread

    def cancel(self) -> None:
        if self._thread is not None:
            self._cancel_event.set()
            self._thread.join()

    def _executors_gauge(self) -> Any:
        if self.schedule_type == api_requests.ScheduleType.LONG:
            return metrics_utils.SKY_APISERVER_LONG_EXECUTORS
        if self.schedule_type == api_requests.ScheduleType.SHORT:
            return metrics_utils.SKY_APISERVER_SHORT_EXECUTORS
        return metrics_utils.SKY_APISERVER_HEAVY_EXECUTORS

    def _release_user_lock(self, lock: locks.DistributedLock) -> None:
        try:
            lock.release()
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'[{self}] Failed to release {lock.lock_id}: '
                         f'{common_utils.format_exception(e)}')

    def _release_finished_user_locks(self) -> None:
        while True:
            try:
                lock = self._finished_user_locks.get_nowait()
            except queue_lib.Empty:
                return
            self._release_user_lock(lock)

    def _lock_user(
            self, user_id: str,
            request_name: str) -> Tuple[bool, Optional[locks.DistributedLock]]:
        """Locks the user's heavy requests of a name.

        Returns:
            Whether the request may run, and the lock it holds. A request runs
            without the lock when the lock fails for another reason than
            being held: the pool still bounds it, and requeueing it would
            retry for as long as the failure lasts.
        """
        lock_id = heavy_requests.user_lock_id(user_id, request_name)
        try:
            lock = locks.get_lock(lock_id)
            lock.acquire(blocking=False)
        except locks.LockTimeout:
            return False, None
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'[{self}] Running without lock {lock_id}: '
                           f'{common_utils.format_exception(e)}')
            return True, None
        return True, lock

    def process_request(self, executor: process.BurstableExecutor,
                        queue: RequestQueue) -> None:
        heavy = self.schedule_type == api_requests.ScheduleType.HEAVY
        if heavy:
            self._release_finished_user_locks()
        user_lock: Optional[locks.DistributedLock] = None
        failed = False
        try:
            request_element = queue.get()
            if request_element is None:
                time.sleep(
                    _HEAVY_IDLE_POLL_SECONDS if heavy else _IDLE_POLL_SECONDS)
                self._reset_backoff()
                return
            request_id, ignore_return_value, _ = request_element
            fields = ['status', 'created_at']
            if heavy:
                fields += ['user_id', 'name']
            request = api_requests.get_request(request_id, fields=fields)
            assert request is not None, f'Request with ID {request_id} is None'
            if request.status == api_requests.RequestStatus.CANCELLED:
                self._reset_backoff()
                return
            # Identifies the row this run starts from; see handle_task_result.
            created_at = request.created_at
            if heavy:
                may_run, user_lock = self._lock_user(request.user_id,
                                                     request.name)
                if not may_run:
                    queue.put(request_element)
                    time.sleep(_HEAVY_USER_BUSY_BACKOFF_SECONDS)
                    return
            del request
            logger.info(f'[{self}] Submitting request: {request_id}')
            # Start additional process to run the request, so that it can be
            # cancelled when requested by a user.
            # TODO(zhwu): since the executor is reusing the request process,
            # multiple requests can share the same process pid, which may cause
            # issues with SkyPilot core functions if they rely on the exit of
            # the process, such as subprocess_daemon.py.
            fut = executor.submit_until_success(
                _request_execution_wrapper, request_id, ignore_return_value,
                self.num_db_connections_per_worker)
            # Decrement the free executor count when a request starts
            if metrics_utils.METRICS_ENABLED:
                self._executors_gauge().dec()
            # Monitor the result of the request execution.
            try:
                threading.Thread(target=self.handle_task_result,
                                 args=(fut, request_element, user_lock,
                                       created_at),
                                 daemon=True).start()
            except Exception:  # pylint: disable=broad-except
                # handle_task_result owns the matching increment, so a thread
                # that never starts would leak the slot for the lifetime of
                # the process.
                self._mark_executor_free()
                raise
            # handle_task_result hands the lock back once the request ends.
            user_lock = None

            logger.info(f'[{self}] Submitted request: {request_id}')
            self._reset_backoff()
        except (Exception, SystemExit) as e:  # pylint: disable=broad-except
            # Catch any other exceptions to avoid crashing the worker process.
            logger.error(
                f'[{self}] Error processing request: '
                f'{request_id if "request_id" in locals() else ""} '
                f'{common_utils.format_exception(e, use_bracket=True)}')
            failed = True
        finally:
            if user_lock is not None:
                self._release_user_lock(user_lock)
        if failed:
            # Back off after the user lock is released. Waiting on the cancel
            # event keeps cancel() from being delayed.
            self._cancel_event.wait(
                min(self._backoff.current_backoff(),
                    _WORKER_BACKOFF_MAX_SECONDS))

    def _mark_executor_free(self) -> None:
        """Increment the free-executor gauge for this worker's schedule type.

        Called the instant the worker process is released (i.e. the future
        completes), so the gauge stays accurate even while a retry/pause wait
        is still running in this monitor thread.
        """
        if not metrics_utils.METRICS_ENABLED:
            return
        self._executors_gauge().inc()

    def handle_task_result(self,
                           fut: concurrent.futures.Future,
                           request_element: Tuple[str, bool, bool],
                           user_lock: Optional[locks.DistributedLock] = None,
                           created_at: Optional[float] = None) -> None:
        """Record the outcome of a request run.

        Args:
            fut: The future of the run.
            request_element: The queue element the run was started from.
            user_lock: The user lock the run holds, if any.
            created_at: ``created_at`` of the request row when the run was
                started. If the pool breaks, the request is failed and
                re-queued only while its row still has this value.
        """
        try:
            try:
                fut.result()
            finally:
                # The worker process is released the instant the future
                # completes, before any retry/pause wait below. Account for it
                # here so the free-executor gauge reflects the idle process
                # during the wait, instead of staying decremented until the
                # request finishes or reschedules.
                self._mark_executor_free()
                if user_lock is not None:
                    self._finished_user_locks.put(user_lock)
        except concurrent.futures.process.BrokenProcessPool as e:
            # Happens when the worker process dies unexpectedly, e.g. OOM
            # killed.
            request_id, _, retryable = request_element
            # Ensure the request status; a cancelled request stays cancelled.
            # Another server sharing the request table may have taken over
            # the request and created its row again (e.g. an internal daemon
            # handed over during a rolling update). Failing or re-queueing
            # that row would hit the other server's run, so leave it alone.
            failed = api_requests.set_request_failed_if_active(
                request_id, e, created_at=created_at)
            logger.error(
                f'Request {request_id} failed to get processed '
                f'{common_utils.format_exception(e, use_bracket=True)}')
            if retryable and failed:
                # If the request is retryable and disrupted by broken
                # process pool, reschedule it immediately to get it
                # retried in the new process pool.
                queue = _get_queue(self.schedule_type)
                queue.put(request_element)
        except exceptions.ExecutionRetryableError as e:
            request_id, _, _ = request_element
            # Clamp to avoid ValueError from time.sleep() on a negative wait.
            retry_wait_seconds = max(0, e.retry_wait_seconds)
            # A pause (ExecutionPausedError) may carry a continue condition that
            # owns how to wait for the resume signal; without one, fall back to
            # a fixed backoff. Either way the wait runs in this monitor thread,
            # not an executor worker.
            condition = getattr(e, 'continue_condition', None)
            retry_suffix = ('waiting to resume' if condition is not None else
                            f'retrying in {retry_wait_seconds}s')
            # Surface why we are retrying, not just the wait time.
            status_msg = _waiting_status_msg(str(e), retry_suffix)
            # Set request to WAITING status for visibility
            with api_requests.update_request(request_id) as request_task:
                assert request_task is not None, request_id
                request_task.status = api_requests.RequestStatus.WAITING
                request_task.status_msg = status_msg
            if condition is not None:
                wait_async = _async_condition_wait(condition)
                if wait_async is not None:
                    # An async-capable condition waits as a coroutine on the
                    # shared request event loop; this monitor thread ends here
                    # instead of blocking for the length of the pause.
                    event_loop.run(
                        self._wait_async_and_reschedule(wait_async,
                                                        request_element,
                                                        retry_wait_seconds,
                                                        retry_suffix))
                    return
            try:
                if condition is not None:
                    should_reschedule = _wait_for_continue_condition(
                        condition,
                        is_cancelled=lambda: _request_is_gone_or_cancelled(
                            request_id),
                        fallback_wait_seconds=retry_wait_seconds,
                        update_status_msg=functools.partial(
                            _refresh_waiting_status_msg, request_id,
                            retry_suffix))
                else:
                    time.sleep(retry_wait_seconds)
                    should_reschedule = True
            except Exception as wait_err:  # pylint: disable=broad-except
                logger.error(
                    f'Continue-condition wait failed for {request_id}: '
                    f'{common_utils.format_exception(wait_err)}')
                time.sleep(retry_wait_seconds)
                should_reschedule = True
            if should_reschedule:
                # Reschedule the request.
                queue = _get_queue(self.schedule_type)
                queue.put(request_element)
                logger.info(f'Rescheduled request {request_id} for retry')

    async def _wait_async_and_reschedule(self, wait_async: Callable,
                                         request_element: Tuple[str, bool,
                                                                bool],
                                         retry_wait_seconds: float,
                                         retry_suffix: str) -> None:
        """Drive a condition's ``wait_async`` and requeue on resume.

        Same policy as the thread path in ``handle_task_result``: a failing
        wait falls back to one fixed backoff and reschedules, a False verdict
        drops the request. Runs on the shared waiter loop, so everything
        blocking — the DB access behind the callbacks, the queue put — must
        go through the loop's thread pool.
        """
        request_id, _, _ = request_element
        loop = asyncio.get_running_loop()

        async def is_cancelled() -> bool:
            return await loop.run_in_executor(None,
                                              _request_is_gone_or_cancelled,
                                              request_id)

        async def update_status_msg(reason: str) -> None:
            await loop.run_in_executor(None, _refresh_waiting_status_msg,
                                       request_id, retry_suffix, reason)

        try:
            try:
                kwargs = _condition_wait_kwargs(
                    wait_async,
                    is_cancelled=is_cancelled,
                    fallback_wait_seconds=retry_wait_seconds,
                    update_status_msg=update_status_msg)
                should_reschedule = await wait_async(**kwargs)
            except Exception as wait_err:  # pylint: disable=broad-except
                logger.error(
                    f'Continue-condition wait failed for {request_id}: '
                    f'{common_utils.format_exception(wait_err)}')
                await asyncio.sleep(retry_wait_seconds)
                should_reschedule = True
            if should_reschedule:
                queue = _get_queue(self.schedule_type)
                await loop.run_in_executor(None, queue.put, request_element)
                logger.info(f'Rescheduled request {request_id} for retry')
        except Exception as e:  # pylint: disable=broad-except
            # Nothing reads this coroutine's future; an exception escaping
            # here would otherwise vanish, with the request left parked.
            logger.error(
                f'Continue-condition handling failed for {request_id}: '
                f'{common_utils.format_exception(e, use_bracket=True)}')

    def run(self) -> None:
        # Handle the SIGTERM signal to abort the executor process gracefully.
        proc_group = f'{self.schedule_type.value}'
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _sigterm_handler)
            setproctitle.setproctitle(f'SkyPilot:worker:{proc_group}')
        queue = _get_queue(self.schedule_type)

        # Use concurrent.futures.ProcessPoolExecutor instead of
        # multiprocessing.Pool because the former is more efficient with the
        # support of lazy creation of worker processes.
        # We use executor instead of individual multiprocessing.Process to avoid
        # the overhead of forking a new process for each request, which can be
        # about 1s delay.
        try:
            # Pass the main process's clean env snapshot so workers (incl.
            # lazy-spawned burst workers) record the same pre-pollution env
            # regardless of when they spawn.
            executor = process.BurstableExecutor(
                garanteed_workers=self.garanteed_parallelism,
                burst_workers=self.burstable_parallelism,
                mp_context=_get_executor_mp_context(self._cancel_event),
                warm_start=eager_workers_enabled(),
                name=proc_group,
                sigterm_handler=_gated_sigterm_handler,
                initializer=executor_initializer,
                initargs=(proc_group, clean_env_module.get_clean_server_env()))
            # Initialize the appropriate gauge for the number of free executors
            total_executors = (self.garanteed_parallelism +
                               self.burstable_parallelism)
            if metrics_utils.METRICS_ENABLED:
                self._executors_gauge().set(total_executors)
            while not self._cancel_event.is_set():
                self.process_request(executor, queue)
        # TODO(aylei): better to distinct between KeyboardInterrupt and SIGTERM.
        except KeyboardInterrupt:
            pass
        finally:
            # In most cases, here we receive either ctrl-c in foreground
            # execution or SIGTERM on server exiting. Gracefully exit the
            # worker process and the executor.
            # TODO(aylei): worker may also be killed by system daemons like
            # OOM killer, crash the API server or recreate the worker process
            # to avoid broken state in such cases.
            logger.info(f'[{self}] Worker process interrupted')
            executor.shutdown()


@annotations.lru_cache(scope='global', maxsize=None)
def _get_queue(schedule_type: api_requests.ScheduleType) -> RequestQueue:
    factory = _queue_factory
    if factory is None:
        factory = queue_base.get_queue_backend_factory()
    assert factory is not None
    return RequestQueue(factory.create_queue(schedule_type.value))


# Request names where a non-explicit workspace pick is worth surfacing
# at INFO level (i.e. visible in the streamed CLI output, not just debug
# logs). Resource-creating commands record the resolved workspace into
# durable state (cluster.workspace / job_info.workspace) — users care
# which workspace that ended up being. Read-only commands resolve the
# same way under the hood but the log line would just be noise.
#
# To extend coverage to other resource-creating verbs (e.g. SERVE_UP),
# add the request_name here.
_RESOURCE_CREATING_REQUEST_NAMES_FOR_RESOLUTION_LOG = {
    server_constants.REQUEST_NAME_PREFIX +
    request_names.RequestName.CLUSTER_LAUNCH.value,
    server_constants.REQUEST_NAME_PREFIX +
    request_names.RequestName.JOBS_LAUNCH.value,
}

# Reads that prepare a write (`sky launch`, `sky volumes apply`, ...). A user
# who has not chosen among several workspaces is told so here, not after
# confirming a plan made for a workspace they did not choose. Other reads use
# the first workspace by name.
_LAUNCH_PREP_REQUEST_NAMES = {
    request_names.AdminPolicyRequestName.VALIDATE.value,
    server_constants.REQUEST_NAME_PREFIX +
    request_names.RequestName.OPTIMIZE.value,
}

# Sources we DON'T announce, even on a resource-creating request:
#   EXPLICIT          — the user already named the workspace; repeating
#                       it in the log is noise.
#   DEFAULT_FALLBACK  — landing on 'default' is the pre-existing implicit
#                       behavior; surfacing it on every launch for every
#                       single-default user would clutter output for the
#                       common case while telling them nothing new.
# PREFERRED / SINGLE_MEMBERSHIP are the cases worth surfacing — the user
# may not realize where the resource landed.
_SILENT_WORKSPACE_RESOLUTION_SOURCES = {
    workspace_constants.WORKSPACE_SOURCE_EXPLICIT,
    workspace_constants.WORKSPACE_SOURCE_DEFAULT_FALLBACK,
}


def _should_apply_workspace_resolver(is_daemon: bool,
                                     client_api_version: Optional[int]) -> bool:
    """Returns True iff the per-user workspace resolver should run for
    this request. Three gates, in order:

      (a) skip daemons / system-user requests — the system user is admin
          and would land on 'default' via the default-fallback step
          anyway; the resolver would add a DB read + permission check per
          daemon tick (thousands per hour) for zero behavioral change.
      (b) skip when the client API version is below the version that
          added /users/me/workspace + WorkspaceAmbiguousError handling —
          old clients wouldn't know how to interpret the new error
          format, so preserve the legacy permission-denied path that
          they already handle. The version travels on the RequestBody
          itself (`client_api_version` field) so it is available in the
          worker process; `versions.get_remote_api_version()` returns
          None in workers because the underlying ContextVar set by
          APIVersionMiddleware does not propagate across process
          boundaries.
      (c) skip when active_workspace was explicitly set on the wire
          (anywhere in the merged config) — respect explicit user intent;
          preferred MUST be ignored when the user names a workspace.
    """
    if is_daemon:
        return False
    if (client_api_version is None or client_api_version <
            server_constants.MIN_PREFERRED_WORKSPACE_API_VERSION):
        return False
    return not skypilot_config.is_active_workspace_set()


# Server-only environment variables that are SKYPILOT_-prefixed (so they would
# otherwise pass the SKYPILOT_ allowlist in _sanitize_request_env_vars) but must
# never be taken from a client request. Each is either derived by the server
# itself or names a server-side path/connection the client has no business
# setting.
_REQUEST_ENV_VARS_DENYLIST = frozenset({
    constants.ENV_VAR_DB_CONNECTION_URI,
    constants.ENV_VAR_DB_POOL_CONNECTION_URI,
    constants.ENV_VAR_DB_POOL_HOSTPORT,
    constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS,
    timeline.TIMELINE_FILE_PATH_ENV_VAR,
    kubernetes_adaptor.IN_CLUSTER_CONTEXT_NAME_ENV_VAR,
})

# The only env vars honored from a request that is not a trusted local one:
# identity, usage attribution and this request's own logging. Every other var
# configures the server itself and must come from the server.
_REMOTE_REQUEST_ENV_VARS = frozenset({
    constants.USER_ID_ENV_VAR,
    constants.USER_ENV_VAR,
    constants.CLIENT_USER_HASH_ENV_VAR,
    'SKYPILOT_CLIENT_TYPE',
    usage_constants.USAGE_RUN_ID_ENV_VAR,
    'SKYPILOT_IS_FROM_DASHBOARD',
    env_options.Options.DISABLE_LOGGING.env_key,
    env_options.Options.MINIMIZE_LOGGING.env_key,
    env_options.Options.SUPPRESS_SENSITIVE_LOG.env_key,
    env_options.Options.SHOW_DEBUG_INFO.env_key,
})

# Usage-attribution values have a fixed shape from every real client (uuid4,
# 8-hex hash, short client tag). A remote value that does not fit is dropped
# rather than forwarded, so no later shell or template sink ever sees it.
_REMOTE_REQUEST_ENV_VALUE_CHECKS: Dict[str, Callable[[str], bool]] = {
    usage_constants.USAGE_RUN_ID_ENV_VAR: lambda v: re.fullmatch(
        r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', v) is not None,
    constants.CLIENT_USER_HASH_ENV_VAR: common_utils.is_valid_user_hash,
    'SKYPILOT_CLIENT_TYPE': lambda v: re.fullmatch(
        r'[A-Za-z0-9][A-Za-z0-9._-]{0,31}', v) is not None,
}


def _sanitize_request_env_vars(env_vars: Dict[str, str],
                               from_loopback: bool) -> Dict[str, str]:
    """Filter client-supplied request env vars down to a safe allowlist.

    request_body.env_vars is sent by the client and, on any reachable server,
    is untrusted input. It is overlaid onto the server process's os.environ
    (and thus inherited by every subprocess a request spawns), so an unfiltered
    overlay lets a client inject arbitrary environment into the server. Notably
    KUBECONFIG would let a client point the server at a kubeconfig whose exec
    credential plugin runs an arbitrary command on the server.

    Mirror what the client legitimately sends (see
    payloads.request_body_env_vars) rather than trying to enumerate every bad
    key:

    - SKYPILOT_-prefixed task/user vars are kept, except SKYPILOT_SERVER_-
      prefixed vars (server-only) and the explicit _REQUEST_ENV_VARS_DENYLIST.
    - Credential overrides (payloads.EXTERNAL_LOCAL_ENV_VARS, e.g. KUBECONFIG)
      are kept only on a server that is not reachable by other parties, i.e. a
      loopback `sky api start` where client and server are the same user. On a
      deployed or network-reachable server they are dropped.
    - Everything else is dropped.

    That is for a trusted local request: the server's own process tree, or a
    loopback caller of a local-only server. Any other request keeps
    only _REMOTE_REQUEST_ENV_VARS: config paths such as SKYPILOT_CONFIG and
    any other server setting must come from the server, not from a client.
    """
    if not from_loopback:
        allowed = {
            k: v for k, v in env_vars.items() if k in _REMOTE_REQUEST_ENV_VARS
        }
        # Defense in depth: these values (identity, usage attribution) flow into
        # the controller launch script, including the controller task's YAML
        # `envs:` block, which already escapes them via the sky_yaml_scalar
        # filter. Reject a value carrying a control or line-break character here
        # too, as a second layer, rather than forward it.
        for k, v in allowed.items():
            if isinstance(
                    v, str) and common_utils.contains_control_or_line_break(v):
                raise ValueError(
                    f'Request environment variable {k!r} contains a control '
                    'character and will not be forwarded to the server.')
        return {
            k: v
            for k, v in allowed.items()
            if k not in _REMOTE_REQUEST_ENV_VALUE_CHECKS or
            (isinstance(v, str) and _REMOTE_REQUEST_ENV_VALUE_CHECKS[k](v))
        }
    # On a loopback single-user server the client and server are the same
    # user, so credential overrides are same-user and allowed; on a deployed or
    # non-loopback server they are not. Reuse the trust boundary the server
    # already applies to file-mount sources.
    enforce = server_common.should_enforce_mount_containment()
    allow_local_credentials = not enforce
    sanitized: Dict[str, str] = {}
    for key, value in env_vars.items():
        if key in payloads.EXTERNAL_LOCAL_ENV_VARS:
            if allow_local_credentials:
                sanitized[key] = value
            continue
        if key.startswith(constants.SKYPILOT_SERVER_ENV_VAR_PREFIX):
            continue
        if key in _REQUEST_ENV_VARS_DENYLIST:
            continue
        if key.startswith(constants.SKYPILOT_ENV_VAR_PREFIX):
            sanitized[key] = value
    return sanitized


def _independent_workspace(request_body: payloads.RequestBody) -> str:
    """The workspace a workspace-independent request runs in: the
    `active_workspace` the server wrote into its config overrides when it
    stamped the request (`stamp_request_body`), if it still exists, else the
    default."""
    chosen = (request_body.override_skypilot_config or
              {}).get('active_workspace')
    if chosen and chosen in (skypilot_config.get_nested(
        ('workspaces',), default_value={}) or {}):
        return chosen
    return constants.SKYPILOT_DEFAULT_WORKSPACE


@contextlib.contextmanager
def override_request_env_and_config(
        request_body: payloads.RequestBody,
        request_id: str,
        request_name: str,
        sync_refresh: bool = False) -> Generator[None, None, None]:
    """Override the environment and SkyPilot config for a request.

    Args:
        sync_refresh: The request runs in a thread of a process shared with
            other requests; see annotations.clear_request_level_cache.
    """
    # Daemons run AS the server, not as any client. Their persisted
    # request_body.env_vars came from whichever pod first scheduled them,
    # which may be a previous deployment generation with stale downward-API
    # values (e.g. SKYPILOT_POD_MEMORY_BYTES_LIMIT, SKYPILOT_APISERVER_UUID).
    # Overlaying those would clobber the current pod's actual values. So
    # for daemons, skip the env overlay and use the current process's
    # os.environ.
    is_daemon = daemons.is_daemon_request_id(request_id)
    # Stamped server-side as True or False on every request a current server
    # dispatches. None means the body predates this field, i.e. it was
    # persisted by an older server and is being retried/resumed across an
    # upgrade; keep its pre-upgrade behavior (loopback, no remote filtering) so
    # an in-flight controller launch does not lose SKYPILOT_CONFIG. An older
    # server applied no filtering at all, so this adds no exposure the upgrade
    # did not already have.
    from_loopback = getattr(request_body, 'from_loopback', None) is not False
    original_env = os.environ.copy()
    # Auth already holds the user's row and role; see stamp_request_body.
    authenticated = getattr(request_body, 'authenticated', False)
    need_role_seed = False
    try:
        if is_daemon:
            # The SkyPilot system user is already upserted at scheduling
            # time by prepare_request_async when is_skypilot_system=True,
            # so no add_or_update_user round-trip is needed per tick.
            user = models.User(id=constants.SKYPILOT_SYSTEM_USER_ID,
                               name=constants.SKYPILOT_SYSTEM_USER_ID,
                               user_type=models.UserType.SYSTEM.value)
            # Daemons always run in-process on the server, regardless of
            # what the persisted body recorded.
            using_remote_api_server = False
        else:
            # Unset SKYPILOT_DEBUG by default, to avoid the value set on the
            # API server affecting client requests. If set on the client
            # side, it will be overridden by the request body.
            os.environ.pop('SKYPILOT_DEBUG', None)
            # Overlay only the environment variables a client may legitimately
            # set on the server. request_body.env_vars arrives over the wire
            # and is attacker-controlled on a reachable server, so filter it to
            # an allowlist (see _sanitize_request_env_vars) rather than
            # denylisting known-bad keys. This drops the db connection strings,
            # the auth DB deadline, the timeline path and the in-cluster
            # context name (all server-side settings the client must not set),
            # all SKYPILOT_SERVER_-prefixed vars, credential overrides such as
            # KUBECONFIG on a reachable server, and any other key, before they
            # can reach os.environ and the subprocesses launched from it.
            request_body.env_vars = _sanitize_request_env_vars(
                request_body.env_vars, from_loopback)
            os.environ.update(request_body.env_vars)
            # Note: may be overridden by AuthProxyMiddleware.
            # TODO(zhwu): we need to make the entire request a context
            # available to the entire request execution, so that we can
            # access info like user through the execution.
            # No user_type: this is the only writer of a type-NULL user, which
            # `permission.seed_new_user_role` reads as never authenticated.
            user = models.User(
                id=request_body.env_vars[constants.USER_ID_ENV_VAR],
                name=request_body.env_vars[constants.USER_ENV_VAR])
            if not authenticated:
                # Client-asserted identity: it may rename only rows no login
                # created; a logged-in user's row keeps its name.
                _, user = global_user_state.add_or_update_user(
                    user, return_user=True, allow_rename=True)
                need_role_seed = True
            using_remote_api_server = request_body.using_remote_api_server

        # Force color to be enabled.
        os.environ['CLICOLOR_FORCE'] = '1'
        server_common.reload_for_new_request(
            client_entrypoint=request_body.entrypoint,
            client_command=request_body.entrypoint_command,
            using_remote_api_server=using_remote_api_server,
            user=user,
            request_id=request_id,
            sync_refresh=sync_refresh,
            request_name=request_name,
            client_version=getattr(request_body, 'client_version', None),
            request_path=getattr(request_body, 'request_path', None),
            resume_state=getattr(request_body, 'resume_state', None))
        if need_role_seed:
            # After the request context is installed, so the emitted
            # access-change context carries this request's id and name rather
            # than the previous request's on a reused worker.
            _seed_role_if_missing(user.id, actor=user.name or user.id)
        logger.debug(
            f'override path: {request_body.override_skypilot_config_path}')
        # A new request: forget any workspace left on this (reused) thread.
        skypilot_config.clear_active_workspace()
        override_config = request_body.override_skypilot_config
        independent = (getattr(
            request_body, 'workspace_access',
            None) == workspace_constants.WORKSPACE_ACTION_NONE)
        workspace = (_independent_workspace(request_body)
                     if independent else None)
        if independent:
            # The workspace the server wrote at stamping, or the default if it
            # has since been deleted.
            override_config = dict(override_config or {})
            override_config['active_workspace'] = workspace
        with skypilot_config.override_skypilot_config(
                override_config,
                request_body.override_skypilot_config_path,
                from_loopback=from_loopback):
            # Skip permission check for sky.workspaces.get request
            # as it is used to determine which workspaces the user
            # has access to.
            if request_name == 'sky.workspaces.get':
                logger.debug(f'{request_id} skipping workspace check for '
                             f'{request_name}')
                yield
            elif independent:
                # Delegated admin work (see `workspace_access`): no workspace
                # check, and it runs in the workspace the server wrote.
                logger.debug(f'{request_id} {request_name} is workspace-'
                             f'independent; running in {workspace}')
                assert workspace is not None
                with skypilot_config.local_active_workspace_ctx(workspace):
                    yield
            else:
                # If the client did not explicitly set active_workspace,
                # resolve it from the user's memberships (preferred ->
                # default if accessible -> single-membership) instead of
                # always landing on the bare 'default' literal. Explicit
                # intent (any value, including 'default') is passed through
                # unchanged. See _should_apply_workspace_resolver for the
                # exact gate conditions (daemon skip, client API version,
                # explicit-intent respect).
                workspace_ctx: contextlib.AbstractContextManager = (
                    contextlib.nullcontext())
                # Read the client's API version from the request body, not
                # from versions.get_remote_api_version() — the ContextVar
                # the latter reads is set by APIVersionMiddleware in the
                # FastAPI async context but does not propagate into worker
                # processes (BurstableExecutor = ProcessPoolExecutor).
                client_api_version = getattr(request_body, 'client_api_version',
                                             None)
                # The access level this request needs on the active workspace,
                # classified at the API boundary from the dispatched endpoint
                # and stamped onto the body (see
                # sky.server.requests.workspace_access). Reads only need
                # 'read', which lets a user whose only accessible workspaces
                # are read-only still list/view them; anything not declared
                # read-only needs 'write'. An unstamped body (internal daemon
                # tick, or a body persisted by an older server) falls back to
                # 'write'.
                ws_action = (getattr(request_body, 'workspace_access', None) or
                             workspace_constants.WORKSPACE_ACTION_WRITE)
                if _should_apply_workspace_resolver(is_daemon,
                                                    client_api_version):
                    if authenticated:
                        # The resolver reads the preferred workspace.
                        user = global_user_state.get_user(user.id) or user
                    resolution = workspaces_core.resolve_workspace_for_user(
                        user,
                        action=ws_action,
                        pick_for_read=(request_name
                                       not in _LAUNCH_PREP_REQUEST_NAMES))
                    workspace_ctx = (skypilot_config.local_active_workspace_ctx(
                        resolution.workspace))
                    ws_label = skypilot_config.workspace_label(
                        resolution.workspace)
                    logger.debug(f'{request_id} resolved workspace {ws_label} '
                                 f'from {resolution.source} for user '
                                 f'{user.name}')
                    # For resource-creating commands, surface the
                    # resolver's pick at INFO level so the user sees
                    # which workspace their cluster / job actually
                    # landed in. Two filters compose:
                    #   - request_name whitelist (resource-creating verbs)
                    #   - source NOT in the silent set (EXPLICIT /
                    #     DEFAULT_FALLBACK) — EXPLICIT repeats what the
                    #     user just said; DEFAULT_FALLBACK is the silent
                    #     pre-existing behavior. Only PREFERRED /
                    #     SINGLE_MEMBERSHIP are worth surfacing.
                    if (request_name in
                            _RESOURCE_CREATING_REQUEST_NAMES_FOR_RESOLUTION_LOG
                            and resolution.source
                            not in _SILENT_WORKSPACE_RESOLUTION_SOURCES):
                        workspace_name = skypilot_config.get_workspace_name(
                            resolution.workspace)
                        logger.info(f'Using workspace {workspace_name!r} '
                                    f'(source: {resolution.source}).')
                with workspace_ctx:
                    try:
                        # Reject requests that the user does not have
                        # permission to access.
                        # Name the workspace as the user sent it, not by the
                        # id it resolved to.
                        override = request_body.override_skypilot_config or {}
                        workspace_ref = override.get('active_workspace')
                        workspaces_core.reject_request_for_unauthorized_workspace(  # pylint: disable=line-too-long
                            user,
                            ws_action,
                            workspace_ref=workspace_ref)
                    except exceptions.PermissionDeniedError as e:
                        logger.debug(
                            f'{request_id} permission denied to workspace: '
                            f'{skypilot_config.get_active_workspace()}: {e}')
                        raise e
                    logger.debug(f'{request_id} permission granted to '
                                 f'{request_name} request')
                    yield
    finally:
        # The request is over: forget its identity, so that code running
        # later in this (reused) process or thread, e.g. a background thread
        # the request started, is not attributed to it.
        common_utils.clear_request_identity()
        # We need to call the save_timeline() since atexit will not be
        # triggered as multiple requests can be sharing the same process.
        timeline.save_timeline()
        # Restore the original environment variables, so that a new request
        # won't be affected by the previous request, e.g. SKYPILOT_DEBUG
        # setting, etc. This is necessary as our executor is reusing the
        # same process for multiple requests. The daemon path also relies
        # on this: daemons mutate os.environ from inside the with block
        # (e.g. setting SKYPILOT_DISABLE_LOGGING in
        # InternalRequestDaemon.run_event), and that mutation must not
        # leak to whichever request the worker handles next.
        os.environ.clear()
        os.environ.update(original_env)


def _sigterm_handler(signum: int, frame: Optional['types.FrameType']) -> None:
    raise KeyboardInterrupt


# Set by _request_execution_wrapper; read by _gated_sigterm_handler.
_in_request_execution: bool = False


def _gated_sigterm_handler(signum: int,
                           frame: Optional['types.FrameType']) -> None:
    """Raise KeyboardInterrupt only while actively executing a request.

    SIGTERM landing on an idle worker (blocked in
    concurrent.futures._process_worker's call_queue.get) would escape
    _process_worker unhandled and break the entire pool. Swallow it; the
    cancellation path already targets the worker by pid, so a stray SIGTERM
    on an idle worker just means we lost the race with the request finishing.
    """
    del signum, frame
    if _in_request_execution:
        raise KeyboardInterrupt
    # logger isn't async-signal-safe (re-entrant lock); use os.write.
    try:
        os.write(2, b'SIGTERM received while worker idle; ignored.\n')
    except Exception:  # pylint: disable=broad-except
        pass


def _maybe_observe_request_pending(request: api_requests.Request) -> None:
    """Observe creation -> first-execution-start time, once per request.

    Must be called before the caller flips the request to RUNNING. PENDING
    means the request never started executing before: the retry/pause
    requeue path is the only writer of WAITING, so a WAITING request here
    is a re-execution (e.g. retry_until_up), not the first start. pid
    cannot discriminate this, since the ExecutionRetryableError handler
    clears it before requeueing. Observing only the first start also means
    retry backoff after that start can never re-inflate the histogram
    (see #9988).
    """
    if request.status != api_requests.RequestStatus.PENDING:
        return
    metrics_utils.observe_request_pending(request.name,
                                          request.schedule_type.value,
                                          time.time() - request.created_at)


def _seed_role_if_missing(user_id: str, actor: Optional[str] = None) -> None:
    """Give the request's user a role if they do not have one yet.

    The auth middlewares seed a role when they first see a user, but a request
    that reaches the server without authentication creates the user here. One
    such server is the API server on a jobs controller, which sees the job's
    user first on the request that launches the job's cluster. Without a role
    the user fails every workspace check except `default`, so the job retries
    forever.

    Best-effort: `role_seed_missing` can be wrong on a worker whose policy copy
    is stale, and the seed takes the distributed policy lock, which can time
    out. A skipped or failed seed must not fail a request that would succeed
    without it; the workspace check that follows decides as before.
    """
    service = permission.permission_service
    if not (service.role_seed_missing(user_id) and
            service.claim_role_seed_attempt(user_id)):
        return
    try:
        with plugin_hooks.access_change_context('unauthenticated_seed',
                                                actor=actor,
                                                actor_id=user_id):
            permission.seed_new_user_role(user_id)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to seed a role for user {user_id}: '
                       f'{common_utils.format_exception(e)}')


def _request_execution_wrapper(request_id: str,
                               ignore_return_value: bool,
                               num_db_connections_per_worker: int = 0) -> None:
    """Wrapper for a request execution.

    It wraps the execution of a request to:
    1. Deserialize the request from the request database and serialize the
       return value/exception in the request database;
    2. Update the request status based on the execution result;
    3. Redirect the stdout and stderr of the execution to log file;
    4. Handle the SIGTERM signal to abort the request gracefully.
    5. Maintain the lifecycle of the temp dir used by the request.
    """
    pid = multiprocessing.current_process().pid
    proc = psutil.Process(pid)
    rss_begin = proc.memory_info().rss
    db_utils.set_max_connections(num_db_connections_per_worker)
    # Handle the SIGTERM signal to abort the request processing gracefully.
    # Only set up signal handlers in the main thread, as signal.signal() raises
    # ValueError if called from a non-main thread (e.g., in tests).
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _gated_sigterm_handler)

    logger.info(f'Running request {request_id} with pid {pid}')

    original_stdout = original_stderr = None

    def _save_current_output() -> None:
        """Save the current stdout and stderr file descriptors."""
        nonlocal original_stdout, original_stderr
        original_stdout = os.dup(sys.stdout.fileno())
        original_stderr = os.dup(sys.stderr.fileno())

    def _redirect_output(file: TextIO) -> None:
        """Redirect stdout and stderr to the log file."""
        # Get the file descriptor from the file object
        fd = file.fileno()
        # Copy this fd to stdout and stderr
        os.dup2(fd, sys.stdout.fileno())
        os.dup2(fd, sys.stderr.fileno())

    def _restore_output() -> None:
        """Restore stdout and stderr to their original file descriptors."""
        nonlocal original_stdout, original_stderr
        if original_stdout is not None:
            os.dup2(original_stdout, sys.stdout.fileno())
            os.close(original_stdout)
            original_stdout = None

        if original_stderr is not None:
            os.dup2(original_stderr, sys.stderr.fileno())
            os.close(original_stderr)
            original_stderr = None

    request_name = None
    # A heavy request runs in a process of its own, which exits afterwards.
    one_request_process = False
    # Set _in_request_execution inside the try so `finally` always clears it,
    # even if a SIGTERM lands before any wrapper code runs.
    global _in_request_execution  # pylint: disable=global-statement
    try:
        _in_request_execution = True
        # As soon as the request is updated with the executor PID, we can
        # receive SIGTERM from cancellation. So, we update the request inside
        # the try block to ensure we have the KeyboardInterrupt handling.
        with api_requests.update_request(request_id) as request_task:
            assert request_task is not None, request_id
            if (request_task.status
                    not in api_requests.RequestStatus.executable_statuses()):
                logger.warning(
                    f'Request is already {request_task.status.value}, '
                    f'skipping execution')
                return
            log_path = request_task.log_path
            _maybe_observe_request_pending(request_task)
            request_task.pid = pid
            request_task.status = api_requests.RequestStatus.RUNNING
            # Clear any leftover retry-backoff message now that we are running.
            request_task.status_msg = None
            func = request_task.entrypoint
            request_name = request_task.name
            one_request_process = (
                request_task.schedule_type == api_requests.ScheduleType.HEAVY)

        # Store copies of the original stdout and stderr file descriptors
        # We do this in two steps because we should make sure to restore the
        # original values even if we are cancelled or fail during the redirect.
        _save_current_output()

        # Append to the log file instead of overwriting it since there might be
        # logs from previous retries.
        with log_path.open('a', encoding='utf-8') as f:
            # Redirect the stdout/stderr before overriding the environment and
            # config, as there can be some logs during override that needs to be
            # captured in the log file.
            _redirect_output(f)

            # Skip debug logging for daemon requests since the daemon
            # requests has its own log level config and we don't want to
            # duplicate the daemon logs.
            debug_log_ctx = (contextlib.nullcontext()
                             if daemons.is_daemon_request_id(request_id) else
                             sky_logging.add_debug_log_handler(request_id))
            with debug_log_ctx, \
                override_request_env_and_config(
                    request_task.request_body, request_id, request_name), \
                tempstore.tempdir():
                if sky_logging.will_log(logger, sky_logging.DEBUG):
                    config = skypilot_config.to_dict()
                    logger.debug(f'request config: \n'
                                 f'{config_utils.dump_redacted_yaml(config)}')
                (metrics_utils.SKY_APISERVER_PROCESS_EXECUTION_START_TOTAL.
                 labels(request=request_name, pid=pid).inc())
                caller = _caller_of(request_task.user_id,
                                    request_task.request_body)
                with metrics_utils.time_it(name=request_name,
                                           group='request_execution'), \
                    _caller_execution(request_id, caller, request_name,
                                      request_task.schedule_type.value):
                    return_value = func(**request_task.request_body.to_kwargs())
                f.flush()
    except KeyboardInterrupt:
        logger.info(f'Request {request_id} cancelled by user')
        # Kill all children processes related to this request.
        # Each executor handles a single request, so we can safely kill all
        # children processes related to this request.
        # This is required as python does not pass the KeyboardInterrupt to the
        # threads that are not main thread.
        subprocess_utils.kill_children_processes()
        return
    except exceptions.ExecutionRetryableError as e:
        logger.error(e)
        logger.info(e.hint)
        with api_requests.update_request(request_id) as request_task:
            assert request_task is not None, request_id
            # Retried request will undergo rescheduling and a new execution,
            # clear the pid of the request.
            request_task.pid = None
            if not isinstance(e, exceptions.ExecutionPausedError):
                # A retry is a new attempt, not the rest of a paused one.
                request_task.request_body.set_resume_state(None)
            elif e.resume_state is not None:
                request_task.request_body.set_resume_state(e.resume_state)
        # Yield control to the scheduler for uniform handling of retries.
        _restore_output()
        raise
    except (Exception, SystemExit) as e:  # pylint: disable=broad-except
        api_requests.set_request_failed(request_id, e)
        # Manually reset the original stdout and stderr file descriptors early
        # so that the "Request xxxx failed due to ..." log message will be
        # written to the original stdout and stderr file descriptors.
        _restore_output()
        logger.error(f'Request {request_id} failed due to '
                     f'{common_utils.format_exception(e)}')
        return
    else:
        try:
            stored = api_requests.set_request_succeeded(
                request_id, return_value if not ignore_return_value else None)
            caller_usage.record_stored_bytes(caller, request_name, stored)
        except Exception as e:  # pylint: disable=broad-except
            # A database error can hold the whole result as a statement
            # parameter, so only the driver's message is recorded.
            reason = str(getattr(e, 'orig', None) or e)[:1000]
            api_requests.set_request_failed(
                request_id,
                RuntimeError(
                    f'Failed to store the result of request {request_id}: '
                    f'{reason}'))
            _restore_output()
            logger.error(f'Request {request_id} failed to store its result: '
                         f'{reason}')
            return
        # Manually reset the original stdout and stderr file descriptors early
        # so that the "Request xxxx failed due to ..." log message will be
        # written to the original stdout and stderr file descriptors.
        _restore_output()
        logger.info(f'Request {request_id} finished')
    finally:
        _in_request_execution = False
        _restore_output()
        try:
            # Capture the peak RSS while the request's result is still
            # referenced.
            peak_rss = max(proc.memory_info().rss, metrics_lib.latest_rss_bytes)
            # Unreference the request's payload and result before
            # release_memory() so that their memory can be returned too.
            return_value = request_task = None
            # Clear request level cache to release all memory used by the
            # request.
            annotations.clear_request_level_cache()
            if not one_request_process:
                _maybe_release_memory(proc)
            if request_name is not None:
                _record_memory_metrics(request_name, proc, rss_begin, peak_rss,
                                       one_request_process)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Failed to record memory metrics: '
                         f'{common_utils.format_exception(e)}')


# RSS of this process right after its last release_memory(), None before the
# first one.
_rss_after_release: Optional[int] = None


@functools.lru_cache(maxsize=1)
def _release_memory_threshold_bytes() -> int:
    env_var = constants.ENV_VAR_SERVER_RELEASE_MEMORY_THRESHOLD_MB
    value = os.environ.get(env_var)
    threshold_mb: float = constants.DEFAULT_RELEASE_MEMORY_THRESHOLD_MB
    if value is not None:
        try:
            threshold_mb = max(float(value), 0)
        except ValueError:
            logger.warning(f'Ignoring invalid {env_var}={value!r}, using '
                           f'{threshold_mb} MB.')
    return int(threshold_mb * 1024 * 1024)


def _maybe_release_memory(proc: psutil.Process) -> None:
    """Releases memory if RSS grew by the threshold since the last release."""
    global _rss_after_release
    threshold = _release_memory_threshold_bytes()
    if (threshold > 0 and _rss_after_release is not None and
            proc.memory_info().rss - _rss_after_release < threshold):
        metrics_utils.SKY_APISERVER_MEMORY_RELEASES_TOTAL.labels(
            result='skipped').inc()
        return
    with metrics_utils.time_it(name='release_memory', group='internal'):
        common_utils.release_memory()
    _rss_after_release = proc.memory_info().rss
    metrics_utils.SKY_APISERVER_MEMORY_RELEASES_TOTAL.labels(
        result='released').inc()


_first_request = True


def _record_memory_metrics(request_name: str,
                           proc: psutil.Process,
                           rss_begin: int,
                           peak_rss: int,
                           one_request_process: bool = False) -> None:
    """Record the memory metrics for a request.

    A process that runs one request records its peak, which includes loading
    the sky core modules, and no RSS increment, which it returns on exit.
    """
    if one_request_process:
        metrics_utils.SKY_APISERVER_REQUEST_MEMORY_USAGE_BYTES.labels(
            name=request_name).observe(max(peak_rss - rss_begin, 0))
        return
    # Do not record full memory delta for the first request as it
    # will loads the sky core modules and make the memory usage
    # estimation inaccurate.
    global _first_request
    if _first_request:
        _first_request = False
        return
    rss_end = proc.memory_info().rss

    # Answer "how much RSS this request contributed?"
    metrics_utils.SKY_APISERVER_REQUEST_RSS_INCR_BYTES.labels(
        name=request_name).observe(max(rss_end - rss_begin, 0))
    # Estimate the memory usage by the request by capturing the
    # peak memory delta during the request execution.
    metrics_utils.SKY_APISERVER_REQUEST_MEMORY_USAGE_BYTES.labels(
        name=request_name).observe(max(peak_rss - rss_begin, 0))


class CoroutineTask:
    """Wrapper of a background task runs in coroutine"""

    def __init__(self, task: asyncio.Task):
        self.task = task

    async def cancel(self):
        try:
            self.task.cancel()
            await self.task
        except asyncio.CancelledError:
            pass


def check_request_thread_executor_available() -> None:
    """Check if the request thread executor is available.

    This is a best effort check to hint the client to retry other server
    processes when there is no avaiable thread worker in current one. But
    a request may pass this check and still cannot get worker on execution
    time due to race condition. In this case, the client will see a failed
    request instead of retry.

    TODO(aylei): this can be refined with a refactor of our coroutine
    execution flow.
    """
    get_request_thread_executor().check_available()


def execute_request_in_coroutine(
        request: api_requests.Request) -> CoroutineTask:
    """Execute a request in current event loop.

    Args:
        request: The request to execute.

    Returns:
        A CoroutineTask handle to operate the background task.
    """
    task = asyncio.create_task(_execute_request_coroutine(request))
    return CoroutineTask(task)


def _execute_with_config_override(func: Callable,
                                  request_body: payloads.RequestBody,
                                  request_id: str, request_name: str,
                                  caller: caller_usage.Caller, kind: str,
                                  **kwargs) -> Any:
    """Execute a function with env and config override inside a thread."""
    # Override the environment and config within this thread's context,
    # which gets copied when we call to_thread.
    with override_request_env_and_config(request_body,
                                         request_id,
                                         request_name,
                                         sync_refresh=True):
        with metrics_utils.time_it(name=request_name,
                                   group='request_execution'), \
            _caller_execution(request_id, caller, request_name, kind):
            return func(**kwargs)


def _caller_of(user_id: str,
               request_body: payloads.RequestBody) -> caller_usage.Caller:
    impersonator_id = getattr(request_body, 'impersonator_id', None)
    if impersonator_id:
        return caller_usage.caller_of(impersonator_id,
                                      request_body.impersonator_name)
    return caller_usage.caller_of(
        user_id, request_body.env_vars.get(constants.USER_ENV_VAR))


def _caller_execution(request_id: str, caller: caller_usage.Caller,
                      request_name: str, kind: str) -> ContextManager[None]:
    # A daemon request runs for the life of the server.
    if daemons.is_daemon_request_id(request_id):
        return contextlib.nullcontext()
    return caller_usage.executing(caller, request_name, kind)


async def _execute_request_coroutine(
        request: api_requests.Request,
        ignore_return_value: bool = False,
        on_executor_exhausted: Optional[Callable[[], Awaitable[None]]] = None):
    """Execute a request in current event loop.

    Similar to _request_execution_wrapper, but executed as coroutine in current
    event loop. This is designed for executing tasks that are not CPU
    intensive, e.g. sky logs.

    Args:
        request: The request to execute.
        ignore_return_value: If True, the return value is not stored.
        on_executor_exhausted: Called instead of failing the request when the
            request thread executor has no free thread.
    """
    context.initialize()
    ctx = context.get()
    assert ctx is not None, 'Context is not initialized'
    request_id = request.request_id
    status = api_requests.RequestStatus
    claim = asyncio.ensure_future(
        api_requests.transition_request_status_async(
            request_id, status.executable_statuses(), status.RUNNING))
    try:
        claimed = await asyncio.shield(claim)
    except asyncio.CancelledError:
        # The claim may still commit RUNNING; let it settle first.
        await asyncio.wait({claim})
        await api_requests.set_request_cancelled_async(request_id)
        return
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to start request {request_id}: '
                     f'{common_utils.format_exception(e)}')
        await api_requests.set_request_failed_async(request_id, e)
        return
    if not claimed:
        logger.info(f'Request {request_id} is no longer executable, skipping')
        return
    logger.info(f'Executing request {request_id} in coroutine')
    func = request.entrypoint
    request_body = request.request_body
    caller = _caller_of(request.user_id, request_body)
    _maybe_observe_request_pending(request)
    # Redirect stdout and stderr to the request log path.
    original_output = ctx.redirect_log(request.log_path)
    try:
        fut: asyncio.Future = context_utils.to_thread_with_executor(
            get_request_thread_executor(), _execute_with_config_override, func,
            request_body, request_id, request.name, caller,
            request.schedule_type.value, **request_body.to_kwargs())
    except Exception as e:  # pylint: disable=broad-except
        ctx.redirect_log(original_output)
        if (on_executor_exhausted is not None and
                isinstance(e, exceptions.ConcurrentWorkerExhaustedError)):
            try:
                # Hand the request back to the queue unclaimed.
                await api_requests.transition_request_status_async(
                    request_id, [status.RUNNING], status.PENDING)
                await on_executor_exhausted()
            except (Exception, asyncio.CancelledError):  # pylint: disable=broad-except
                # The fallback logs and records its own failure.
                pass
            return
        await api_requests.set_request_failed_async(request_id, e)
        logger.error(f'Failed to run request {request_id} due to '
                     f'{common_utils.format_exception(e)}')
        return

    try:
        while True:
            done, _ = await asyncio.wait(
                {fut}, timeout=_COROUTINE_CANCEL_CHECK_INTERVAL_SECONDS)
            if done:
                break
            req_status = await api_requests.get_request_status_async(request_id)
            if req_status is None:
                raise RuntimeError('Request not found')
            if req_status.status == api_requests.RequestStatus.CANCELLED:
                return
        try:
            result = await fut
            stored = await api_requests.set_request_succeeded_async(
                request, None if ignore_return_value else result)
            caller_usage.record_stored_bytes(caller, request.name, stored)
        except asyncio.CancelledError:
            # The task is cancelled by ctx.cancel(), where the status
            # should already be set to CANCELLED.
            pass
        except Exception as e:  # pylint: disable=broad-except
            ctx.redirect_log(original_output)
            await api_requests.set_request_failed_async(request_id, e)
            logger.error(f'Request {request_id} failed due to '
                         f'{common_utils.format_exception(e)}')
    except asyncio.CancelledError:
        # Current coroutine is cancelled due to client disconnect, set the
        # request status for consistency.
        await api_requests.set_request_cancelled_async(request_id)
    # pylint: disable=broad-except
    except (Exception, KeyboardInterrupt, SystemExit) as e:
        # Handle any other error
        ctx.redirect_log(original_output)
        await api_requests.set_request_failed_async(request_id, e)
        logger.error(f'Request {request_id} interrupted due to '
                     f'unhandled exception: {common_utils.format_exception(e)}')
        raise
    finally:
        # Always cancel the context to kill potentially running background
        # routine.
        ctx.cancel()


def stamp_request_body(request_body: payloads.RequestBody,
                       auth_user: Optional[models.User],
                       is_skypilot_system: bool = False,
                       active_workspace: Optional[str] = None,
                       skip_workspace_check: bool = False) -> str:
    """Stamps the caller's identity, client API version and workspace access
    onto the request body. Returns the id of the user the request runs as."""
    if auth_user is not None:
        assert auth_user.name is not None
        # Use the authenticated user identity as the single source of truth
        # if present.
        user_id = auth_user.id
        # Set user identity for executors.
        request_body.env_vars[constants.USER_ID_ENV_VAR] = user_id
        request_body.env_vars[constants.USER_ENV_VAR] = auth_user.name
        # The middleware that set `auth_user` ensured its users row and role.
        request_body.authenticated = True
    else:
        request_body.authenticated = False
        # Fallback to legacy environment variable based identity if no
        # authentication is set.
        user_id = request_body.env_vars.get(constants.USER_ID_ENV_VAR, '')
        # This identity comes straight from the client and is stored as the
        # owner of any cluster the request creates, so reject a malformed one
        # here. A well-formed id is an invariant elsewhere in the codebase
        # (controller_utils asserts it), and an id that does not round-trip to
        # a real user leaves clusters that the owner filter in get_clusters()
        # can never associate back with anyone. See #9621. The SDK's
        # get_user_hash() only ever returns a valid id, so this guards
        # non-SDK callers of the API.
        # Skipped for system requests, whose id is replaced below anyway.
        if (not is_skypilot_system and
                not common_utils.is_valid_user_hash(user_id)):
            raise exceptions.InvalidUserIdError(
                f'Invalid user id: {user_id!r}.')
    if is_skypilot_system:
        user_id = constants.SKYPILOT_SYSTEM_USER_ID
        system_user = models.User(id=user_id,
                                  name=user_id,
                                  user_type=models.UserType.SYSTEM.value)
        global_user_state.add_or_update_user(system_user, allow_rename=True)
    # Capture the client's API version from the FastAPI dispatch context
    # into the request body so it survives the process boundary into the
    # worker that runs the request. APIVersionMiddleware set the
    # ContextVar from the X-SkyPilot-API-Version header; reading it here
    # (still in the async dispatch process) and stamping the body is the
    # one place where header -> body translation happens, so neither the
    # Python SDK nor the dashboard need their own stamping logic. Old
    # clients (no header) yield None, which the worker-side gate treats
    # as "skip the workspace resolver".
    request_body.client_api_version = versions.get_remote_api_version()
    # Likewise carry the client version string across the process boundary so
    # the worker can tell which client surface sent the request.
    request_body.client_version = versions.get_remote_version()
    # Likewise carry the route the request came in through, so code running in
    # the worker (e.g. access-change observers) can name it. None when no
    # endpoint was dispatched (e.g. an internal caller).
    endpoint = workspace_access.get_request_endpoint()
    request_body.request_path = endpoint[0] if endpoint is not None else None
    # Same reason as above: classify the access level this request needs on the
    # caller's active workspace here, while the dispatched endpoint is still
    # visible, and stamp it so the worker can enforce it. Overwrite
    # unconditionally — a client-supplied value must never be trusted.
    # Whether the caller may skip the workspace check is decided before
    # (`_may_skip_workspace_check`, the caller check on the auth executor); a
    # client-asserted id never may.
    request_body.workspace_access = workspace_access.for_current_request(
        skip_workspace_check and auth_user is not None)
    # A workspace-independent request runs in the workspace the scheduling
    # code chose for its target, or the default: the server writes the
    # request's `active_workspace` last, so a client cannot pick it.
    if (request_body.workspace_access ==
            workspace_constants.WORKSPACE_ACTION_NONE):
        overrides = dict(request_body.override_skypilot_config or {})
        overrides['active_workspace'] = (active_workspace or
                                         constants.SKYPILOT_DEFAULT_WORKSPACE)
        request_body.override_skypilot_config = overrides
    # Same again for whether this is a trusted local request; it decides which
    # client env vars and config overrides the worker honors.
    request_body.from_loopback = loopback.get_request_from_loopback()
    impersonator = caller_usage.impersonator()
    request_body.impersonator_id = impersonator.id if impersonator else None
    request_body.impersonator_name = impersonator.name if impersonator else None
    # Persist only the env the worker will apply: the row is kept in the DB
    # and may hold the server's own env (bodies built on the server).
    request_body.env_vars = _sanitize_request_env_vars(
        request_body.env_vars, request_body.from_loopback)
    return user_id


async def _may_skip_workspace_check(auth_user: Optional[models.User]) -> bool:
    """Whether this request skips the workspace check: the caller is
    authenticated, the endpoint is admin work an admin may delegate, and the
    caller is an admin or holds the permission naming it
    (`PermissionService.may_skip_workspace_check`).

    Whether the endpoint is delegated is decided on the event loop from a
    per-route cache (the RBAC middleware has already initialized the
    permission service, so this does no database work). Only for delegated
    endpoints does the caller matter. The RBAC middleware normally decided
    that already, with the same authorizer answers it let the request through
    on (`workspace_access.recorded_skip_decision`); otherwise the caller is
    checked here, like the RBAC check, on the auth executor under the auth
    deadline. Anything but a timely True keeps the workspace check.
    """
    if auth_user is None:
        return False
    endpoint = workspace_access.get_request_endpoint()
    if endpoint is None:
        return False
    path, method = endpoint
    service = permission.permission_service
    try:
        if not service.is_workspace_independent_endpoint(path, method):
            return False
        found, skip = workspace_access.recorded_skip_decision(
            auth_user.id, path, method)
        if found:
            return skip is True
        return await asyncio.wait_for(
            context_utils.to_thread_with_executor(
                get_auth_thread_executor(), service.may_skip_workspace_check,
                auth_user.id, path, method),
            timeout=db_utils.get_auth_db_timeout_seconds()) is True
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Could not decide whether {method} {path} skips the '
                       f'workspace check; keeping it: {e}')
        return False


async def _stamp_request_body_async(request_body: payloads.RequestBody,
                                    auth_user: Optional[models.User],
                                    is_skypilot_system: bool,
                                    active_workspace: Optional[str]) -> str:
    """`stamp_request_body` for the scheduling paths: decides first, off the
    event loop, whether the request may skip the workspace check."""
    skip = await _may_skip_workspace_check(auth_user)
    return stamp_request_body(request_body, auth_user, is_skypilot_system,
                              active_workspace, skip)


async def prepare_request_async(
    request_id: str,
    request_name: request_names.RequestName,
    request_body: payloads.RequestBody,
    func: Callable[P, Any],
    request_cluster_name: Optional[str] = None,
    schedule_type: api_requests.ScheduleType = (api_requests.ScheduleType.LONG),
    is_skypilot_system: bool = False,
    auth_user: Optional[models.User] = None,
    active_workspace: Optional[str] = None,
) -> api_requests.Request:
    """Prepare a request for execution.

    ``active_workspace``: see `schedule_request_async`.

    Raises:
        exceptions.IdempotencyKeyError: The HTTP request carries an
            idempotency key, which only schedule_request_async honors.
    """
    idempotency.refuse_key(request_name)
    caller_usage.mark_request_scheduled()
    user_id = await _stamp_request_body_async(request_body, auth_user,
                                              is_skypilot_system,
                                              active_workspace)
    return await _create_request_async(request_id, request_name, request_body,
                                       func, request_cluster_name,
                                       schedule_type, user_id)


async def _create_request_async(request_id: str,
                                request_name: request_names.RequestName,
                                request_body: payloads.RequestBody,
                                func: Callable[..., Any],
                                request_cluster_name: Optional[str],
                                schedule_type: api_requests.ScheduleType,
                                user_id: str) -> api_requests.Request:
    """Writes the row and log file of a request whose body is stamped."""
    request = api_requests.Request(
        request_id=request_id,
        name=server_constants.REQUEST_NAME_PREFIX + request_name,
        entrypoint=func,
        request_body=request_body,
        status=api_requests.RequestStatus.PENDING,
        created_at=time.time(),
        schedule_type=schedule_type,
        user_id=user_id,
        cluster_name=request_cluster_name,
        file_mounts_blob_id=getattr(request_body, 'file_mounts_blob_id', None),
    )

    if not await api_requests.create_if_not_exists_async(request):
        raise exceptions.RequestAlreadyExistsError(
            f'Request {request_id} already exists.')

    request.log_path.touch()
    return request


async def schedule_request_async(request_id: str,
                                 request_name: request_names.RequestName,
                                 request_body: payloads.RequestBody,
                                 func: Callable[P, Any],
                                 request_cluster_name: Optional[str] = None,
                                 ignore_return_value: bool = False,
                                 schedule_type: api_requests.ScheduleType = (
                                     api_requests.ScheduleType.LONG),
                                 is_skypilot_system: bool = False,
                                 precondition: Optional[
                                     preconditions.Precondition] = None,
                                 retryable: bool = False,
                                 auth_user: Optional[models.User] = None,
                                 active_workspace: Optional[str] = None) -> str:
    """Schedule a request for execution.

    The request is queued for a worker process unless the execution policy
    (see set_execution_policy) runs it in this process.

    When the HTTP request carries an idempotency key, the request is recorded
    under the ID derived from it instead of request_id, and a request already
    recorded under that ID with the same payload is returned instead of being
    scheduled again (see sky.server.requests.idempotency).

    Args:
        request_id: ID of the request.
        request_name: Name of the request type, e.g. "sky.launch".
        request_body: The request body containing parameters and environment
            variables.
        func: The function to execute when the request is processed.
        request_cluster_name: The name of the cluster associated with this
            request, if any.
        ignore_return_value: If True, the return value of the function will be
            ignored.
        schedule_type: The type of scheduling to use for this request, refer to
            `api_requests.ScheduleType` for more details.
        is_skypilot_system: Denote whether the request is from SkyPilot system.
        precondition: If a precondition is provided, the request will only be
            scheduled for execution when the precondition is met (returns True).
            The precondition is waited asynchronously and does not block the
            caller. It is bound to the ID the request is recorded under.
        active_workspace: For a workspace-independent request (admin work on
            infrastructure, see `workspace_access`), the workspace to run it
            in: one that allows the infrastructure it acts on, e.g. from
            `sky.workspaces.visibility.workspace_allowing`. The server writes
            it as the request's `active_workspace`, over any client value.
            Ignored for any other request; None runs it in the default
            workspace.

    Returns:
        The ID the request is recorded under.

    Raises:
        exceptions.IdempotencyKeyError: The request does not accept the
            idempotency key it is sent with.
        exceptions.IdempotencyKeyConflictError: The idempotency key was
            withdrawn, or used with a different payload.
    """
    caller_usage.mark_request_scheduled()
    user_id = await _stamp_request_body_async(request_body, auth_user,
                                              is_skypilot_system,
                                              active_workspace)
    keyed_request_id = idempotency.request_id(request_name, user_id)
    if keyed_request_id is not None:
        request_id = keyed_request_id
        if precondition is not None:
            precondition.request_id = request_id
        # Checked before the execution policy, which must not run a request
        # that is already recorded.
        if idempotency.is_replay(
                await api_requests.get_request_async(request_id), request_body):
            return request_id
    if (schedule_type == api_requests.ScheduleType.SHORT and
            heavy_requests.enabled() and
            heavy_requests.is_heavy(request_name, request_body)):
        schedule_type = api_requests.ScheduleType.HEAVY
    mode = ExecutionMode.QUEUE
    if (_execution_policy is not None and precondition is None and
            not retryable):
        request = RequestToSchedule(
            request_id=request_id,
            request_name=server_constants.REQUEST_NAME_PREFIX + request_name,
            request_body=request_body,
            user_id=user_id,
            func=func,
            schedule_type=schedule_type,
            request_cluster_name=request_cluster_name,
            ignore_return_value=ignore_return_value)
        mode = await _execution_policy(request)
        if mode == ExecutionMode.HANDLED:
            return request_id
        func = request.func
    try:
        request_task = await _create_request_async(request_id, request_name,
                                                   request_body, func,
                                                   request_cluster_name,
                                                   schedule_type, user_id)
    except exceptions.RequestAlreadyExistsError:
        # A concurrent request with the same key, or its withdrawal, won the
        # insert.
        if keyed_request_id is None or not idempotency.is_replay(
                await api_requests.get_request_async(request_id), request_body):
            raise
        return request_id
    await schedule_prepared_request(request_task,
                                    ignore_return_value,
                                    precondition,
                                    retryable,
                                    in_process=mode == ExecutionMode.IN_PROCESS)
    return request_id


async def _create_or_get_request_async(
        request: api_requests.Request) -> api_requests.Request:
    """Records request unless one holds its ID; returns the one holding it."""
    while not await api_requests.create_if_not_exists_async(request):
        held = await api_requests.get_request_async(request.request_id)
        # None when the holder was deleted since the insert; insert again.
        if held is not None:
            return held
    return request


async def withdraw_request_async(
        request_name: request_names.RequestName,
        request_body: payloads.RequestBody, func: Callable[..., Any],
        auth_user: Optional[models.User]
) -> responses.RequestWithdrawalResponse:
    """Withdraw the idempotency key of the HTTP request.

    If no request holds the key's ID, records a CANCELLED placeholder under
    it, so a request sent with the key afterwards is refused and never
    queued.

    Args:
        request_name: The name of the keyed request, e.g. "jobs.launch".
        request_body: The body of the withdrawal.
        func: The entrypoint of the keyed request; the placeholder never runs.
        auth_user: The authenticated caller, if any.

    Returns:
        The request that holds the key's ID: the placeholder, or the keyed
        request recorded before the withdrawal, which is left unchanged.
        `withdrawn` tells them apart.

    Raises:
        exceptions.IdempotencyKeyError: The HTTP request carries no key, or
            request_name does not accept one.
    """
    user_id = await _stamp_request_body_async(request_body,
                                              auth_user,
                                              is_skypilot_system=False,
                                              active_workspace=None)
    request_id = idempotency.request_id(request_name, user_id)
    if request_id is None:
        raise exceptions.IdempotencyKeyError(
            f'A withdrawal needs the {server_constants.IDEMPOTENCY_KEY_HEADER} '
            'header.')
    now = time.time()
    placeholder = api_requests.Request(
        request_id=request_id,
        name=server_constants.REQUEST_NAME_PREFIX + request_name,
        entrypoint=func,
        request_body=request_body,
        status=api_requests.RequestStatus.CANCELLED,
        created_at=now,
        user_id=user_id,
        status_msg=idempotency.WITHDRAWN_STATUS_MSG,
        finished_at=now,
    )
    held = await _create_or_get_request_async(placeholder)
    return responses.RequestWithdrawalResponse(
        request_id=request_id,
        withdrawn=held.status_msg == idempotency.WITHDRAWN_STATUS_MSG,
        status=held.status.value)


async def schedule_internal_daemon_async(
        daemon: 'daemons.InternalRequestDaemon') -> None:
    """Submit an internal daemon's request to the executor.

    Idempotent under concurrent callers (multiple uvicorn workers in the
    same process; multiple API server instances sharing a request store):

    - First caller inserts a fresh PENDING row + enqueues onto the task
      queue.
    - Subsequent callers UPDATE `request_body` / `name` /
      `schedule_type` on the existing row (so the persisted env_vars
      reflect *this* process's `os.environ` rather than whatever the
      original creator captured) and skip the enqueue (the existing
      task_queue entry from the original creator remains in place).

    This replaces the previous "schedule_request_async → catch
    RequestAlreadyExistsError → log debug" pattern for daemon
    requests: the dedup contract is identical (exactly one concurrent
    caller wins the insert race and enqueues), but losing callers now
    actively refresh env-bearing columns on the existing row instead
    of leaving stale state in place.
    """
    request = api_requests.build_internal_daemon_request(daemon)
    inserted = await api_requests.create_or_refresh_internal_daemon_async(
        request)
    if inserted:
        await schedule_prepared_request(request, retryable=True)
    else:
        logger.debug(f'Internal daemon {daemon.id} row refreshed (existed); '
                     'enqueue skipped.')


async def schedule_prepared_request(request_task: api_requests.Request,
                                    ignore_return_value: bool = False,
                                    precondition: Optional[
                                        preconditions.Precondition] = None,
                                    retryable: bool = False,
                                    in_process: bool = False) -> None:
    """Enqueue a request to the request queue

    Args:
        request_task: The prepared request task to schedule.
        ignore_return_value: If True, the return value of the function will be
            ignored.
        precondition: If a precondition is provided, the request will only be
            scheduled for execution when the precondition is met (returns True).
            The precondition is waited asynchronously and does not block the
            caller.
        retryable: Whether the request should be retried if it fails.
        in_process: Run the request in this process's request thread executor
            instead of a worker process, unless the process is at capacity.
            Ignored for a request with a precondition or that is retryable.
    """

    async def enqueue():
        input_tuple = (request_task.request_id, ignore_return_value, retryable)
        logger.info(f'Queuing request: {request_task.request_id}')
        try:
            await _get_queue(request_task.schedule_type).put_async(input_tuple)
        except (Exception, asyncio.CancelledError) as e:  # pylint: disable=broad-except
            # A PENDING request that never made it onto the queue is
            # stranded: no worker will pick it up and nothing else moves it to
            # a terminal state, and a queue backend that recovers stale PENDING
            # rows would resurrect and execute it long after the caller saw
            # this error. If the put actually committed despite the error, the
            # request is either still unclaimed (the FAILED mark lands and the
            # row is discarded at dequeue) or already claimed by a worker (the
            # mark is skipped and the claimed run's outcome stands).
            logger.error(
                f'Failed to enqueue request {request_task.request_id}: '
                f'{common_utils.format_exception(e)}')
            await api_requests.set_request_failed_if_pending_async(
                request_task.request_id, e)
            raise

    if precondition is not None:
        # Schedule precondition wait as a background task so the caller
        # returns immediately.  The task reference is stored in a
        # module-level set to prevent garbage collection.
        task = asyncio.create_task(
            precondition.wait_async(on_condition_met=enqueue))
        preconditions.background_tasks.add(task)
        task.add_done_callback(preconditions.background_tasks.discard)
    elif in_process and not retryable and _has_in_process_capacity():
        task = asyncio.create_task(
            _execute_request_coroutine(request_task,
                                       ignore_return_value=ignore_return_value,
                                       on_executor_exhausted=enqueue))
        _in_process_tasks.add(task)
        task.add_done_callback(_in_process_tasks.discard)
    else:
        await enqueue()


def start(
    config: server_config.ServerConfig
) -> Tuple[Optional[multiprocessing.Process], List[RequestWorker]]:
    """Start the request workers.

    Request workers run in background, schedule the requests and delegate the
    request execution to executor processes.

    Returns:
        A tuple of the queue server process and the list of request worker
        threads.
    """
    global _queue_factory
    factory = queue_base.get_queue_backend_factory()
    # Use specified factory if any, and fallback to default impl
    if factory is not None:
        _queue_factory = factory
    elif config.queue_backend == server_config.QueueBackend.MULTIPROCESSING:
        _queue_factory = queue_base.MultiprocessingQueueFactory()
    elif config.queue_backend == server_config.QueueBackend.LOCAL:
        _queue_factory = queue_base.LocalQueueFactory()
    else:
        raise RuntimeError(f'Invalid queue backend: {config.queue_backend}')

    queue_server = _queue_factory.start()
    logger.info('Request queues created')

    workers = []
    # Start a worker for long requests.
    long_worker = RequestWorker(schedule_type=api_requests.ScheduleType.LONG,
                                config=config.long_worker_config)
    long_worker.run_in_background()
    workers.append(long_worker)

    # Start a worker for short requests.
    short_worker = RequestWorker(schedule_type=api_requests.ScheduleType.SHORT,
                                 config=config.short_worker_config)
    short_worker.run_in_background()
    workers.append(short_worker)

    # Start a worker for heavy requests. With the heavy pool disabled it still
    # runs one process at a time, for requests queued while it was enabled.
    heavy_config = dataclasses.replace(
        config.heavy_worker_config,
        burstable_parallelism=max(
            1, config.heavy_worker_config.burstable_parallelism))
    heavy_worker = RequestWorker(schedule_type=api_requests.ScheduleType.HEAVY,
                                 config=heavy_config)
    heavy_worker.run_in_background()
    workers.append(heavy_worker)
    return queue_server, workers
