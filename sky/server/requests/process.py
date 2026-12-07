"""ProcessPoolExecutor with additional supports for skypilot."""
import atexit
import concurrent.futures
import concurrent.futures.process
import functools
import inspect
import logging
import multiprocessing
import os
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional, Set, Tuple

import psutil

from sky import exceptions
from sky.metrics import utils as metrics_utils
from sky.server import container_memory
from sky.utils import atomic
from sky.utils import common_utils
from sky.utils import subprocess_utils

logger = logging.getLogger(__name__)

# Maximum number of workers that warm start starts at the same time. Starting a
# worker imports SkyPilot (CPU and memory) and runs plugin initializers (some
# connect to the database), so starting them a few at a time avoids a spike.
_WARM_START_MAX_STARTING = 2
_WARM_START_POLL_SECONDS = 0.1
# If no worker becomes ready for this long, warm start gives up and the
# remaining workers start on demand.
_WARM_START_STALL_SECONDS = 120
# How long shutdown waits for the warm-start thread to stop.
_WARM_START_JOIN_SECONDS = 10
# How long to wait for a broken pool's workers to exit, so their exit codes can
# tell a start-up failure from a crash while serving.
_BROKEN_POOL_JOIN_SECONDS = 5

# Warm start stops starting workers this many percentage points below the
# memory high mark, to leave room for the workers it started to grow.
_WARM_START_MEMORY_MARGIN_PERCENT = 10
# How often a pool under memory pressure retires one idle worker.
_MEMORY_CHECK_SECONDS = 2.0
# Once memory is above the high mark, it counts as high until it drops this
# many percentage points below the mark, so the pools do not flap around it.
MEMORY_RESUME_MARGIN_PERCENT = 5
# How long a reading of the container's memory is reused.
_MEMORY_READING_TTL_SECONDS = 1.0
# How long shutdown waits for the memory check thread to stop.
_MEMORY_CHECK_JOIN_SECONDS = 5
# How long a worker that exits on purpose waits for its exit hooks. The pool
# handles no other result meanwhile.
_PLANNED_EXIT_CLEANUP_SECONDS = 1
# How long a pool waits before trying again to start a worker that failed to
# start, doubling after each failure up to _SPAWN_RETRY_MAX_SECONDS.
_SPAWN_RETRY_SECONDS = 5
_SPAWN_RETRY_MAX_SECONDS = 60

# Status a worker sends on the start-up pipe after its initializer, followed by
# its pid.
_STARTED = b'r'
_START_FAILED = b'f'


def _send_start_signal(conn, status: bytes) -> None:
    """Sends a start-up status to the parent.

    A single small pipe write is atomic and needs no lock, so a worker that
    dies at any point cannot leave the parent blocked.
    """
    try:
        conn.send_bytes(status + str(os.getpid()).encode())
    except OSError:
        pass  # The parent closed its end, e.g. it is shutting down.


def _parse_start_signal(message: bytes) -> Tuple[bytes, int]:
    """Returns the status and pid of a start-up message (pid 0 if unreadable).
    """
    try:
        pid = int(message[1:] or 0)
    except ValueError:
        pid = 0
    return message[:1], pid


def _run_initializer(ready_conn, initializer: Optional[Callable],
                     initargs: Tuple) -> None:
    """Runs the worker's initializer and tells the parent if it succeeded."""
    try:
        if initializer is not None:
            initializer(*initargs)
    except BaseException:
        _send_start_signal(ready_conn, _START_FAILED)
        raise
    _warn_if_sigterm_handled()
    _send_start_signal(ready_conn, _STARTED)


def _warn_if_sigterm_handled() -> None:
    """Warns if worker start-up installed a SIGTERM handler.

    A worker stopped by the stdlib while starting exits with -SIGTERM, which is
    how it is told apart from a worker that failed to start. A SIGTERM handler
    installed during start-up (e.g. by a plugin) would change that exit code.
    """
    if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        logger.warning(
            'An executor worker initializer installed a SIGTERM handler; '
            'workers stopped while starting may be counted as start failures.')


def _count_start_failure(pool: str, reason: str) -> None:
    """Counts a worker that failed to start. Never raises: callers include
    shutdown, which must still stop the workers."""
    try:
        metrics_utils.SKY_APISERVER_EXECUTOR_WORKER_START_FAILURES_TOTAL.labels(
            pool=pool, reason=reason).inc()
    except Exception:  # pylint: disable=broad-except
        logger.exception(f'[{pool}] Failed to count a worker start failure.')


_memory_lock = threading.Lock()
# (time.monotonic() of the reading, the reading).
_memory_reading: Tuple[float, Optional[float]] = (float('-inf'), None)
# Set once a failure to read memory has been logged.
_memory_read_failed = False


@functools.lru_cache(maxsize=1)
def _server_memory_bytes() -> float:
    """The memory the API server sizes its worker pools for: its cgroup
    limit, the machine's memory, or SKYPILOT_POD_MEMORY_*_LIMIT."""
    return common_utils.get_mem_size_gb() * 1024**3


def memory_used_percent() -> Optional[float]:
    """The container's unreclaimable memory, as a percent of the server's.

    Unreclaimable memory leaves out page cache the kernel can drop (see
    sky/server/container_memory.py), and covers every process in the
    container, including those outside the executor pools. Readings are
    reused for a second. Returns None outside a cgroup v2 container.
    """
    global _memory_reading, _memory_read_failed
    with _memory_lock:
        read_at, percent = _memory_reading
        now = time.monotonic()
        if now - read_at < _MEMORY_READING_TTL_SECONDS:
            return percent
        try:
            used = container_memory.read_unreclaimable_bytes()
            total = _server_memory_bytes()
        except Exception:  # pylint: disable=broad-except
            # E.g. an invalid SKYPILOT_POD_MEMORY_GB_LIMIT. Memory is then not
            # watched, as outside a container.
            if not _memory_read_failed:
                _memory_read_failed = True
                logger.warning(
                    'Failed to read the server\'s memory; executor '
                    'pools will not react to memory pressure.',
                    exc_info=True)
            used, total = None, 0
        percent = None if used is None or total <= 0 else 100 * used / total
        _memory_reading = (now, percent)
        return percent


def _count_recycle(pool: str, reason: str) -> None:
    """Counts a worker that exits on purpose. Never raises: the worker must
    still exit."""
    try:
        metrics_utils.SKY_APISERVER_EXECUTOR_WORKER_RECYCLES_TOTAL.labels(
            pool=pool, reason=reason).inc()
    except Exception:  # pylint: disable=broad-except
        logger.exception(f'[{pool}] Failed to count a worker recycle.')


def _retire_worker() -> None:
    """A task that makes the worker running it exit after it.

    A pool under memory pressure submits it to stop one idle worker.
    """


def _exit_reason(fn: Callable, num_tasks: int, max_tasks: Optional[int],
                 max_rss_bytes: int, proc: psutil.Process) -> Optional[str]:
    """Why a worker should exit after the task it just ran, if it should."""
    if fn is _retire_worker:
        return 'memory_pressure'
    if max_tasks is not None and num_tasks >= max_tasks:
        return 'max_tasks'
    if max_rss_bytes > 0:
        try:
            rss = proc.memory_info().rss
        except Exception:  # pylint: disable=broad-except
            # Keep the worker: the task's result must still be sent.
            logger.warning('Failed to read the executor worker\'s RSS.',
                           exc_info=True)
            return None
        if rss > max_rss_bytes:
            logger.info(f'Executor worker {os.getpid()} exits after its task: '
                        f'RSS {rss // 2**20} MiB is above '
                        f'{max_rss_bytes // 2**20} MiB.')
            return 'rss'
    return None


@functools.lru_cache(maxsize=1)
def _stdlib_supports_planned_exits() -> bool:
    """Whether the stdlib pool has what _process_worker relies on: results
    that carry exit_pid (Python 3.11+)."""
    # pylint: disable=protected-access
    stdlib: Any = concurrent.futures.process
    try:
        params = inspect.signature(stdlib._sendback_result).parameters
    except (AttributeError, TypeError, ValueError):
        return False
    return ('exit_pid' in params and
            hasattr(stdlib, '_ExceptionWithTraceback') and
            hasattr(stdlib.ProcessPoolExecutor, '_spawn_process'))


def _process_worker(call_queue: Any, result_queue: Any,
                    initializer: Optional[Callable], initargs: Tuple,
                    max_tasks: Optional[int], max_rss_bytes: int,
                    pool_name: str) -> None:
    """The stdlib's worker loop, with planned exits for memory.

    Same as concurrent.futures.process._process_worker (Python 3.11 to
    3.13), except that the worker also exits after a task if its RSS is above
    max_rss_bytes or the task was _retire_worker. It exits the way a worker
    that reached max_tasks_per_child does: it sends its pid with the task's
    result, so the pool removes it without breaking, and a new worker starts
    when a task needs one. Freshly started, the new worker uses less memory.
    """
    # pylint: disable=protected-access
    # Typed as Any: the stubs follow the oldest supported Python, whose
    # _sendback_result has no exit_pid.
    stdlib: Any = concurrent.futures.process
    if initializer is not None:
        try:
            initializer(*initargs)
        except BaseException:  # pylint: disable=broad-except
            logger.critical('Exception in initializer:', exc_info=True)
            # The parent notices that the process stopped and marks the pool
            # broken.
            return
    proc = psutil.Process()
    num_tasks = 0
    while True:
        call_item = call_queue.get(block=True)
        if call_item is None:
            # Wake up the parent's manager thread.
            result_queue.put(os.getpid())
            return
        num_tasks += 1
        result = exception = None
        try:
            result = call_item.fn(*call_item.args, **call_item.kwargs)
        except BaseException as e:  # pylint: disable=broad-except
            exception = stdlib._ExceptionWithTraceback(e, e.__traceback__)
        reason = _exit_reason(call_item.fn, num_tasks, max_tasks, max_rss_bytes,
                              proc)
        exit_pid = None if reason is None else os.getpid()
        if exception is not None:
            stdlib._sendback_result(result_queue,
                                    call_item.work_id,
                                    exception=exception,
                                    exit_pid=exit_pid)
        else:
            stdlib._sendback_result(result_queue,
                                    call_item.work_id,
                                    result=result,
                                    exit_pid=exit_pid)
        # Free the task's arguments and result before waiting for the next.
        del call_item, result, exception
        if reason is not None:
            if reason != 'max_tasks':
                _count_recycle(pool_name, reason)
            _exit_worker()


def _run_exit_hooks() -> None:
    try:
        atexit._run_exitfuncs()  # pylint: disable=protected-access
    finally:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:  # pylint: disable=broad-except
                pass


def _exit_worker() -> None:
    """Ends a worker that exits on purpose, without waiting on what its tasks
    left behind.

    The pool's manager thread waits for the worker to end before it handles
    any other result. A normal exit would also wait for threads the tasks
    started and for child processes, so the worker runs its exit hooks (e.g.
    the metrics cleanup) for at most _PLANNED_EXIT_CLEANUP_SECONDS and then
    ends. Its result is already sent: the result queue writes synchronously.
    """
    cleanup = threading.Thread(target=_run_exit_hooks,
                               name='worker-exit-hooks',
                               daemon=True)
    cleanup.start()
    cleanup.join(_PLANNED_EXIT_CLEANUP_SECONDS)
    os._exit(0)  # pylint: disable=protected-access


class PoolExecutor(concurrent.futures.ProcessPoolExecutor):
    """A custom ProcessPoolExecutor with additional supports for skypilot.

    The additional supports include:
    1. Disposable workers: support control whether the worker process should
       exit after complete a task.
    2. Idle check: support check if there are any idle workers.
    3. Proactive shutdown: SIGTERM worker processes when the executor is
       shutting down instead of indefinitely waiting.
    4. Warm start (opt-in): start all workers in the background at boot, a few
       at a time, instead of only when a task finds no idle worker.
    5. Memory (opt-in, Python 3.11+): a worker whose RSS is above
       max_worker_rss_bytes after a task exits and is replaced when a task
       needs a worker. With memory_high_percent, the pool also stops one idle
       worker (keeping one) every _MEMORY_CHECK_SECONDS while the container's
       memory is above that percent, and warm start stops
       _WARM_START_MEMORY_MARGIN_PERCENT points below it. Workers then start
       only when tasks outnumber them, so max_workers is a ceiling and memory
       decides how many run.
    """

    def __init__(self,
                 max_workers: int,
                 warm_start: bool = False,
                 name: str = 'guaranteed',
                 max_worker_rss_bytes: int = 0,
                 memory_high_percent: float = 0,
                 **kwargs):
        # Pool name used as a metric label, e.g. the request schedule type.
        self.name = name
        # Each worker reports on this pipe whether it started. Warm start uses
        # it to know when a worker is ready, and start failures are counted
        # from it.
        context = kwargs.get('mp_context') or multiprocessing.get_context()
        self._ready_reader: Any
        self._ready_reader, ready_writer = context.Pipe(duplex=False)
        self._ready_lock = threading.Lock()
        self._ready_count = 0
        # Pids of workers that reported they are ready.
        self._ready_pids: Set[int] = set()
        self.start_failures = 0
        kwargs['initargs'] = (ready_writer, kwargs.get('initializer'),
                              kwargs.get('initargs', ()))
        kwargs['initializer'] = _run_initializer
        super().__init__(max_workers=max_workers, **kwargs)
        self.max_workers: int = max_workers
        # The number of workers that are handling tasks, atomicity across
        # multiple threads is sufficient since the idleness check is
        # best-effort and does not affect the correctness.
        # E.g. the following case is totally fine:
        # 1. Thread 1 checks running == max_workers
        # 2. Thread 2 decrements running
        # 3. Thread 1 schedules the task to other pool even if the pool is
        #    currently idle.
        self.running: atomic.AtomicInt = atomic.AtomicInt(0)
        self._warm_start_stop = threading.Event()
        self._warm_start_thread: Optional[threading.Thread] = None
        # Set when warm start has started all workers and all are ready.
        self._warm_start_done = threading.Event()
        # Why the warm-start thread exited: done, stalled, stopped or broken.
        self._warm_start_end: Optional[str] = None
        # Number of workers started so far during warm start. Compared with the
        # ready count to tell if the pool broke while workers were starting.
        self._warm_start_started = 0
        # Set once this pool's break has been counted in the metrics.
        self._break_recorded = False
        self._break_lock = threading.Lock()
        self._max_worker_rss_bytes = max(max_worker_rss_bytes, 0)
        self._memory_high_percent = max(memory_high_percent, 0.0)
        # Planned exits need the worker loop above, which needs Python 3.11+
        # (the stdlib's exit_pid), and a pool that starts workers on demand.
        self._memory_managed = False
        if self._max_worker_rss_bytes or self._memory_high_percent:
            if (_stdlib_supports_planned_exits() and getattr(
                    self, '_safe_to_dynamically_spawn_children', False)):
                self._memory_managed = True
            else:
                logger.warning('Recycling executor workers for memory needs '
                               'Python 3.11+ and a non-fork start method; '
                               'workers will be kept until the server stops.')
        self._memory_check_stop = threading.Event()
        self._memory_check_thread: Optional[threading.Thread] = None
        # Retries starting workers after a failed start, under _shutdown_lock.
        self._spawn_retry: Optional[threading.Timer] = None
        self._spawn_retry_seconds = _SPAWN_RETRY_SECONDS
        # Set under _shutdown_lock by shutdown; no worker starts after it.
        self._stopping = False
        if self._memory_managed and self._memory_high_percent:
            self._memory_check_thread = threading.Thread(
                target=self._memory_check_loop,
                name='pool-memory-check',
                daemon=True)
            self._memory_check_thread.start()
        if warm_start:
            # Starting workers from another thread is only safe when the pool
            # does not fork (cpython gh-90622). The flag that tells us this and
            # _spawn_process both exist only on Python 3.11+.
            if getattr(self, '_safe_to_dynamically_spawn_children', False):
                self._warm_start_thread = threading.Thread(
                    target=self._warm_up, name='pool-warm-start', daemon=True)
                self._warm_start_thread.start()
            else:
                logger.warning('Executor warm start needs Python 3.11+ and a '
                               'non-fork start method; workers will start on '
                               'demand.')

    def _warm_up(self) -> None:
        """Starts all workers, at most _WARM_START_MAX_STARTING at a time.

        The pool lock is held only while starting each process, so ready
        workers can run tasks while the others start. If no worker becomes
        ready for _WARM_START_STALL_SECONDS, warm start gives up and the rest
        start on demand.
        """
        self._warm_up_loop()
        if self._warm_start_end == 'broken':
            # Count the break now: no request may reach this pool before the
            # server shuts down.
            self._record_break_safely()

    def _warm_up_loop(self) -> None:
        # ProcessPoolExecutor has no public API to add a worker, so this uses
        # its private state.
        # pylint: disable=protected-access
        pool: Any = self
        progress_at = time.monotonic()
        warm_start_memory_mark = (self._memory_high_percent -
                                  _WARM_START_MEMORY_MARGIN_PERCENT)
        ready_count = 0
        while not self._warm_start_stop.wait(_WARM_START_POLL_SECONDS):
            self.drain_start_signals()
            # Other threads read start-up messages too (_spawn_process), so
            # progress is any growth of the ready count.
            if self._ready_count > ready_count:
                ready_count = self._ready_count
                progress_at = time.monotonic()
            memory_full = self._memory_above(warm_start_memory_mark)
            with pool._shutdown_lock:
                # Workers that are ready and still running; in a memory-managed
                # pool, workers can exit during warm start.
                with self._ready_lock:
                    ready = len(self._ready_pids.intersection(pool._processes))
                if pool._broken:
                    self._warm_start_end = 'broken'
                    return
                if pool._shutdown_thread:
                    self._warm_start_end = 'stopped'
                    return
                started = len(pool._processes)
                self._warm_start_started = started
                if started >= self.max_workers:
                    # All workers are started; finish once all are ready.
                    if ready >= self.max_workers:
                        # Set under the lock, so a worker exit handled from now
                        # on starts its replacement itself.
                        self._warm_start_end = 'done'
                        if self._memory_managed:
                            # A worker may have exited while warm start ran.
                            self._start_workers_for_waiting_tasks()
                            pool._executor_manager_thread_wakeup.wakeup()
                        break
                elif memory_full:
                    # Start no more workers, but finish only once those
                    # already starting are ready, so that a start failure
                    # among them still counts as one.
                    if ready >= started:
                        self._warm_start_end = 'memory'
                        # Tasks submitted during warm start did not start any
                        # workers, so start workers for them now.
                        self._start_workers_for_waiting_tasks()
                        pool._executor_manager_thread_wakeup.wakeup()
                        logger.warning(
                            f'[{self.name}] Warm start stopped at {started} of '
                            f'{self.max_workers} workers: memory is above '
                            f'{warm_start_memory_mark:g}% of the server\'s '
                            'memory. The rest start on demand.')
                        return
                elif started - ready < _WARM_START_MAX_STARTING:
                    pool._start_executor_manager_thread()
                    pool._spawn_process()
                    self._warm_start_started = len(pool._processes)
                    # Wake the manager thread so it watches the new worker.
                    pool._executor_manager_thread_wakeup.wakeup()
                    continue
            if time.monotonic() - progress_at > _WARM_START_STALL_SECONDS:
                logger.warning(
                    f'Warm start stopped: no executor worker became ready in '
                    f'{_WARM_START_STALL_SECONDS}s ({ready} of '
                    f'{self.max_workers} ready). The rest start on demand.')
                with pool._shutdown_lock:
                    if pool._broken or pool._shutdown_thread:
                        self._warm_start_end = ('broken'
                                                if pool._broken else 'stopped')
                        return
                    self._warm_start_end = 'stalled'
                    # Tasks submitted during warm start did not start any
                    # workers, so start workers for them now.
                    missing = min(len(pool._pending_work_items),
                                  self.max_workers - len(pool._processes))
                    for _ in range(missing):
                        pool._spawn_process()
                    # Wake the manager thread so it watches the new workers.
                    pool._executor_manager_thread_wakeup.wakeup()
                return
        if self._warm_start_end != 'done':
            self._warm_start_end = 'stopped'
            return
        # pylint: enable=protected-access
        self._warm_start_done.set()
        logger.info(f'Warm start: {self.max_workers} workers started.')

    def record_break(self, only_warm_start: bool = False) -> None:
        """Counts this pool's break in the metrics, once.

        Called by whichever notices the break first: warm start, the submit
        that replaces the pool, or shutdown. Does nothing if the pool is not
        broken. With only_warm_start, counts the break only if it happened
        during warm start.
        """
        if not self._broken:  # pylint: disable=protected-access
            return
        with self._break_lock:
            if self._break_recorded:
                return
            # Read start-up errors that workers reported on the pipe.
            self.drain_start_signals()
            during_warm_start = self.broke_during_warm_start()
            if only_warm_start and not during_warm_start:
                return
            self._break_recorded = True
            if not during_warm_start:
                metrics_utils.SKY_APISERVER_EXECUTOR_POOL_BROKEN_TOTAL.labels(
                    pool=self.name, phase='serving').inc()
                return
            metrics_utils.SKY_APISERVER_EXECUTOR_POOL_BROKEN_TOTAL.labels(
                pool=self.name, phase='warm_start').inc()
            if self.start_failures == 0:
                # No start-up error was reported, so a worker exited while
                # starting.
                _count_start_failure(self.name, 'died')

    def _record_break_safely(self, only_warm_start: bool = False) -> None:
        """record_break, but logs errors instead of raising, for callers that
        must carry on (warm start, shutdown)."""
        try:
            self.record_break(only_warm_start=only_warm_start)
        except Exception:  # pylint: disable=broad-except
            logger.exception(f'[{self.name}] Failed to count a broken '
                             'executor pool.')

    def broke_during_warm_start(self) -> bool:
        """Whether the pool broke because a worker failed to start.

        Only true if warm start was running and one of these happened:
        - a worker's initializer raised an error;
        - no worker had become ready yet;
        - a worker that was not ready yet exited on its own (e.g. it was
          killed for using too much memory, or crashed).
        Otherwise a ready worker died, and it counts as a crash while serving.
        """
        # 'stopped' counts too: shutdown can stop warm start before it sees
        # that the pool broke.
        if self._warm_start_thread is None or self._warm_start_end not in (
                None, 'broken', 'stopped'):
            return False
        if self.start_failures > 0 or (self._ready_count == 0 and
                                       self._warm_start_started > 0):
            return True
        return self._starting_worker_died()

    def wait_until_broken_handled(self, timeout: float) -> None:
        """Waits until the stdlib has stopped all workers of this broken pool,
        so their exit codes are known."""
        pool: Any = self
        manager = pool._executor_manager_thread  # pylint: disable=protected-access
        if manager is not None and manager is not threading.current_thread():
            manager.join(timeout)
            if manager.is_alive():
                logger.warning(
                    f'[{self.name}] Workers of a broken executor pool did not '
                    f'exit within {timeout}s of being stopped.')

    def _starting_worker_died(self) -> bool:
        """Whether a worker that was not ready yet exited on its own.

        When a pool breaks, the stdlib stops the remaining workers with
        SIGTERM. A worker that is still starting has no SIGTERM handler (it
        installs one only when it runs a request), so it exits with -SIGTERM.
        Any other exit code from a worker that was not ready means it failed
        to start.
        """
        # Wait for the exit codes, and read any ready messages that workers
        # sent just before the break.
        self.wait_until_broken_handled(_BROKEN_POOL_JOIN_SECONDS)
        self.drain_start_signals()
        processes = self._processes  # pylint: disable=protected-access
        if not processes:
            return False
        with self._ready_lock:
            ready_pids = set(self._ready_pids)
        for process in list(processes.values()):
            if process.pid in ready_pids:
                continue
            try:
                exitcode = process.exitcode
            except ValueError:
                continue  # Already closed.
            if exitcode is not None and exitcode != -signal.SIGTERM:
                return True
        return False

    def drain_start_signals(self) -> int:
        """Reads start-up messages from workers and counts failed starts.

        Returns the number of workers that newly reported they are ready.
        """
        started = failed = 0
        with self._ready_lock:
            try:
                while self._ready_reader.poll():
                    status, pid = _parse_start_signal(
                        self._ready_reader.recv_bytes())
                    if status == _START_FAILED:
                        failed += 1
                    else:
                        started += 1
                        self._ready_pids.add(pid)
            except (EOFError, OSError):
                pass  # Closed by shutdown.
            self._ready_count += started
            self.start_failures += failed
        for _ in range(failed):
            _count_start_failure(self.name, 'error')
        return started

    def _warm_start_running(self) -> bool:
        # _warm_start_end is set (under the pool lock) when warm start gives
        # up, so later submits start workers normally.
        return (self._warm_start_thread is not None and
                self._warm_start_end is None and
                self._warm_start_thread.is_alive())

    def _adjust_process_count(self) -> None:
        """Starts a worker for a new task if none is idle (called by submit).

        While warm start is running, only warm start starts workers, so the
        limit on workers starting at the same time also applies to tasks. A
        task uses an idle worker if there is one, or waits for the next worker
        to become ready. Exception: if the pool has no workers yet, the task
        starts the first one, so it never waits on an empty pool.
        After warm start finishes or gives up, workers start on demand as
        usual.
        """
        pool: Any = self
        # pylint: disable=protected-access
        running = self._warm_start_running()
        if running and pool._processes:
            pool._idle_worker_semaphore.acquire(blocking=False)
            return
        if self._memory_managed:
            self._start_workers_for_waiting_tasks()
        else:
            super()._adjust_process_count()  # type: ignore[misc]
        if running:
            # Count this first worker as started by warm start.
            self._warm_start_started = len(pool._processes)

    def _replace_dead_worker(self) -> None:
        """Called by the stdlib (Python 3.13+) after a worker exited on purpose.

        The stdlib always starts a replacement. A memory-managed pool starts
        one only if a task is waiting for a worker; otherwise the next task
        that finds no idle worker starts it.
        """
        if not self._memory_managed:
            super()._replace_dead_worker()  # type: ignore[misc]
            return
        pool: Any = self
        # pylint: disable=protected-access
        if pool._shutdown_thread and not pool._pending_work_items:
            return
        self._start_workers_for_waiting_tasks()

    def _start_workers_for_waiting_tasks(self) -> None:
        """Starts workers until there is one per running or waiting task, up
        to max_workers. Call with the pool's _shutdown_lock held.

        Counts tasks instead of using the stdlib's idle-worker semaphore,
        which can still count a worker that exited (cpython gh-115634).
        """
        pool: Any = self
        # pylint: disable=protected-access
        if pool._processes is None or self._stopping:
            return  # Shut down.
        wanted = min(self.max_workers, self.running.get())
        try:
            while len(pool._processes) < wanted:
                pool._spawn_process()
        except Exception:  # pylint: disable=broad-except
            # Raising here would end the pool's manager thread (it calls this
            # when a worker exits) and leave the pool hung, so retry later.
            # Waiting tasks stay queued meanwhile.
            logger.exception(f'[{self.name}] Failed to start an executor '
                             'worker; retrying in '
                             f'{self._spawn_retry_seconds:g}s.')
            self._schedule_spawn_retry()
            return
        self._spawn_retry_seconds = _SPAWN_RETRY_SECONDS

    def _schedule_spawn_retry(self) -> None:
        """Call with the pool's _shutdown_lock held."""
        if self._spawn_retry is not None and self._spawn_retry.is_alive():
            return
        self._spawn_retry = threading.Timer(self._spawn_retry_seconds,
                                            self._retry_spawn)
        self._spawn_retry_seconds = min(self._spawn_retry_seconds * 2,
                                        _SPAWN_RETRY_MAX_SECONDS)
        self._spawn_retry.daemon = True
        self._spawn_retry.start()

    def _retry_spawn(self) -> None:
        pool: Any = self
        # pylint: disable=protected-access
        with pool._shutdown_lock:
            self._spawn_retry = None
            if pool._broken or pool._shutdown_thread:
                return
            self._start_workers_for_waiting_tasks()
            # Wake the manager thread so it watches the new workers.
            pool._executor_manager_thread_wakeup.wakeup()

    def _spawn_process(self) -> None:
        """Starts a worker; in a memory-managed pool, with _process_worker."""
        if not self._memory_managed:
            super()._spawn_process()  # type: ignore[misc]
            return
        pool: Any = self
        # pylint: disable=protected-access
        # Workers keep starting for as long as the server runs, so read their
        # start-up messages here: a full pipe would block new workers.
        self.drain_start_signals()
        with self._ready_lock:
            self._ready_pids.intersection_update(pool._processes)
        process = pool._mp_context.Process(
            target=_process_worker,
            args=(pool._call_queue, pool._result_queue, pool._initializer,
                  pool._initargs, pool._max_tasks_per_child,
                  self._max_worker_rss_bytes, self.name))
        process.start()
        pool._processes[process.pid] = process

    def _memory_above(self, percent: float) -> bool:
        """Whether the container's memory is at or above percent of the
        server's. False if the pool does not watch memory."""
        if not self._memory_managed or self._memory_high_percent <= 0:
            return False
        used = memory_used_percent()
        return used is not None and used >= percent

    def _memory_check_loop(self) -> None:
        """Stops one idle worker per check while memory is above the high
        mark, so the pool shrinks to the busy workers and one idle worker."""
        pool: Any = self
        retiring: Optional[concurrent.futures.Future] = None
        # Whether memory was above the mark at the last check; it then counts
        # as high down to MEMORY_RESUME_MARGIN_PERCENT below the mark, the
        # same as for taking requests.
        high = False
        while not self._memory_check_stop.wait(_MEMORY_CHECK_SECONDS):
            if retiring is not None and not retiring.done():
                continue
            retiring = None
            mark = self._memory_high_percent
            if high:
                mark -= MEMORY_RESUME_MARGIN_PERCENT
            high = self._memory_above(mark)
            if self._warm_start_running() or not high:
                continue
            # pylint: disable=protected-access
            with pool._shutdown_lock:
                if pool._broken or pool._shutdown_thread:
                    return
                idle = len(pool._processes) - self.running.get()
            # Keep one idle worker: the server still takes a request while it
            # runs none, and that request should not wait for a worker to
            # start.
            if idle <= 1:
                continue
            try:
                # Not through self.submit: a retire task is not counted as
                # running, so it never starts a worker or makes the pool look
                # busy.
                retiring = super().submit(_retire_worker)
            except (RuntimeError, concurrent.futures.process.BrokenProcessPool):
                return  # Shut down or broken; a replacement pool checks.
            logger.info(f'[{self.name}] Memory is above '
                        f'{self._memory_high_percent:g}% of the server\'s '
                        f'memory: stopping one of {idle} idle workers.')

    def submit(self, fn, /, *args, **kwargs) -> concurrent.futures.Future:
        """Submit a task for execution.

        If reuse_worker is False, wraps the function to exit after completion.
        """
        self.running.increment()
        try:
            future = super().submit(fn, *args, **kwargs)
        except BaseException:
            self.running.decrement()
            raise
        future.add_done_callback(lambda _: self.running.decrement())
        return future

    def has_idle_workers(self) -> bool:
        """Check if there are any idle workers."""
        return self.running.get() < self.max_workers

    def shutdown(self,
                 wait: bool = True,
                 *,
                 cancel_futures: bool = False) -> None:
        """Shutdown the executor."""
        # Here wait means wait for the proactive cancellation complete.
        # TODO(aylei): we may support wait=True in the future if needed.
        assert wait is True, 'wait=False is not supported'
        # Stop warm start and the memory check first, so no new worker starts
        # after we list them below.
        self._memory_check_stop.set()
        if self._memory_check_thread is not None:
            self._memory_check_thread.join(_MEMORY_CHECK_JOIN_SECONDS)
        with self._shutdown_lock:  # type: ignore[attr-defined]
            self._stopping = True
            spawn_retry = self._spawn_retry
        if spawn_retry is not None:
            spawn_retry.cancel()
        self._warm_start_stop.set()
        if self._warm_start_thread is not None:
            self._warm_start_thread.join(_WARM_START_JOIN_SECONDS)
            if self._warm_start_thread.is_alive():
                logger.warning('Warm start did not stop within '
                               f'{_WARM_START_JOIN_SECONDS}s; shutting down '
                               'the pool anyway.')
        # Count a boot-time break that no request noticed. Other breaks are
        # not counted here: stopping the server (e.g. Ctrl-C, which reaches
        # idle workers) can itself break the pool just before shutdown.
        # Ctrl-C during warm start still counts as a warm-start break: it
        # looks the same as workers failing to start.
        self._record_break_safely(only_warm_start=True)
        self.drain_start_signals()
        with self._ready_lock:
            self._ready_reader.close()
        executor_processes = list(self._processes.values())
        # Shutdown the executor so that executor process can exit once the
        # running task is finished or interrupted.
        super().shutdown(wait=False)
        # Proactively interrupt the running task to avoid indefinite waiting.
        subprocess_utils.run_in_parallel(
            subprocess_utils.kill_process_with_grace_period,
            executor_processes,
            num_threads=len(executor_processes))


# Define the worker function outside of the class to avoid pickling self
def _disposable_worker(fn, initializer, initargs, result_queue, args, kwargs,
                       ready_conn):
    """The worker function that is used to run the task.

    Args:
        fn: The function to run.
        initializer: The initializer function to run before running the task.
        initargs: The arguments to pass to the initializer function.
        result_queue: The queue to put the result and exception into.
        args: The arguments to pass to the function.
        kwargs: The keyword arguments to pass to the function.
        ready_conn: Where the worker reports whether its initializer ran.
    """
    try:
        _run_initializer(ready_conn, initializer, initargs)
        result = fn(*args, **kwargs)
        result_queue.put(result)
    except BaseException as e:  # pylint: disable=broad-except
        result_queue.put(e)


class DisposableExecutor:
    """A simple wrapper that creates a new process for each task.

    This is a workaround for Python 3.10 since `max_tasks_per_child` of
    ProcessPoolExecutor was introduced in 3.11. There is no way to control
    the worker lifetime in 3.10.
    Ref: https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.ProcessPoolExecutor # pylint: disable=line-too-long
    TODO(aylei): use the official `max_tasks_per_child` when upgrade to 3.11
    """

    def __init__(self,
                 max_workers: Optional[int] = None,
                 initializer: Optional[Callable] = None,
                 initargs: Tuple = (),
                 name: str = 'burst'):
        # Name used as a metric label, e.g. the request schedule type.
        self.name = name
        self.max_workers: Optional[int] = max_workers
        self.workers: Dict[int, multiprocessing.Process] = {}
        self._shutdown: bool = False
        self._lock: threading.Lock = threading.Lock()
        self._initializer: Optional[Callable] = initializer
        self._initargs: Tuple = initargs

    def _monitor_worker(self, process: multiprocessing.Process,
                        future: concurrent.futures.Future,
                        result_queue: multiprocessing.Queue,
                        ready_reader: Any) -> None:
        """Monitor the worker process and cleanup when it's done."""
        try:
            process.join()
            # Free the worker's slot before setting the result, so a caller that
            # submits again right after getting the result finds a free slot.
            self._remove_worker(process)
            self._count_start_failure(ready_reader)
            if not future.cancelled():
                try:
                    # Get result from the queue if process completed
                    if not result_queue.empty():
                        result = result_queue.get(block=False)
                        if isinstance(result, BaseException):
                            future.set_exception(result)
                        else:
                            future.set_result(result)
                    else:
                        # The worker puts a result or an exception unless it
                        # was killed.
                        future.set_exception(
                            concurrent.futures.process.BrokenProcessPool(
                                f'Worker process {process.pid} exited with '
                                f'code {process.exitcode} without a result.'))
                except (multiprocessing.TimeoutError, BrokenPipeError,
                        EOFError) as e:
                    future.set_exception(e)
        finally:
            ready_reader.close()
            self._remove_worker(process)

    def _remove_worker(self, process: multiprocessing.Process) -> None:
        if process.pid:
            with self._lock:
                self.workers.pop(process.pid, None)

    def _count_start_failure(self, ready_reader: Any) -> None:
        """Counts a worker that exited before it finished starting."""
        if self._shutdown:
            return  # Stopped by shutdown; not a start failure.
        try:
            message = ready_reader.recv_bytes() if ready_reader.poll() else None
        except (EOFError, OSError):
            message = None
        if message is None:
            _count_start_failure(self.name, 'died')
        elif _parse_start_signal(message)[0] == _START_FAILED:
            _count_start_failure(self.name, 'error')

    def submit(self, fn, *args, **kwargs) -> concurrent.futures.Future:
        """Submit a task for execution and return a Future."""
        future: concurrent.futures.Future = concurrent.futures.Future()

        if self._shutdown:
            raise RuntimeError('Cannot submit task after executor is shutdown')

        with self._lock:
            if (self.max_workers is not None and
                    len(self.workers) >= self.max_workers):
                raise exceptions.ExecutionPoolFullError(
                    'Maximum workers reached')

        result_queue: multiprocessing.Queue = multiprocessing.Queue()
        ready_reader, ready_writer = multiprocessing.Pipe(duplex=False)
        process = multiprocessing.Process(target=_disposable_worker,
                                          args=(fn, self._initializer,
                                                self._initargs, result_queue,
                                                args, kwargs, ready_writer))
        process.daemon = True
        process.start()
        ready_writer.close()

        with self._lock:
            pid = process.pid or 0
            if pid == 0:
                raise RuntimeError('Failed to start process')
            self.workers[pid] = process

        # Start monitor thread to cleanup the worker process when it's done
        monitor_thread = threading.Thread(target=self._monitor_worker,
                                          args=(process, future, result_queue,
                                                ready_reader),
                                          daemon=True)
        monitor_thread.start()

        return future

    def has_idle_workers(self) -> bool:
        """Check if there are any idle workers."""
        if self.max_workers is None:
            return True
        with self._lock:
            return len(self.workers) < self.max_workers

    def shutdown(self):
        """Shutdown the executor."""
        with self._lock:
            self._shutdown = True
        subprocess_utils.run_in_parallel(
            subprocess_utils.kill_process_with_grace_period,
            list(self.workers.values()),  # Convert dict values to list
            num_threads=len(self.workers))


class BurstableExecutor:
    """An multiprocessing executor that supports bursting worker processes."""

    # _executor is a PoolExecutor that is used to run guaranteed requests.
    _executor: Optional[PoolExecutor] = None
    # _burst_executor is a ProcessPoolExecutor that is used to run burst
    # requests.
    _burst_executor: Optional[DisposableExecutor] = None

    def __init__(self,
                 garanteed_workers: int,
                 burst_workers: int = 0,
                 warm_start: bool = False,
                 name: str = 'guaranteed',
                 max_worker_rss_bytes: int = 0,
                 memory_high_percent: float = 0,
                 **kwargs):
        # Name used as a metric label, e.g. the request schedule type.
        self._name = name
        if garanteed_workers > 0:
            self._guaranteed_workers = garanteed_workers
            # Burst workers run one task each, so only the guaranteed pool
            # recycles workers for memory.
            self._guaranteed_pool_kwargs = dict(
                kwargs,
                name=name,
                max_worker_rss_bytes=max_worker_rss_bytes,
                memory_high_percent=memory_high_percent)
            self._guaranteed_pool_lock = threading.Lock()
            # Only the first guaranteed pool uses warm start. A pool rebuilt
            # after a worker died starts workers on demand, so a crash does not
            # start all workers again while the old pool's workers are still
            # exiting. Burst workers are always one-off.
            self._executor = PoolExecutor(max_workers=garanteed_workers,
                                          warm_start=warm_start,
                                          **self._guaranteed_pool_kwargs)
        if burst_workers > 0:
            # Give burst workers their own label when there is a guaranteed
            # pool too.
            burst_name = f'{name}-burst' if garanteed_workers > 0 else name
            self._burst_executor = DisposableExecutor(max_workers=burst_workers,
                                                      name=burst_name,
                                                      **kwargs)

    def submit_until_success(self, fn, *args,
                             **kwargs) -> concurrent.futures.Future:
        """Submit a task for execution until success.

        Prioritizes submitting to the guaranteed pool. If no idle workers
        are available in the guaranteed pool, it will submit to the burst
        pool. If the burst pool is full, it will retry the whole process until
        the task is submitted successfully.
        TODO(aylei): this is coupled with executor.RequestWorker since we
        know the worker is dedicated to request scheduling and it either
        blocks on request polling or request submitting. So it is no harm
        to make submit blocking here. But for general cases, we need an
        internal queue to decouple submit and run.
        """

        while True:
            if self._executor is not None and self._executor.has_idle_workers():
                return self._submit_to_guaranteed_pool(fn, *args, **kwargs)
            if (self._burst_executor is not None and
                    self._burst_executor.has_idle_workers()):
                try:
                    fut = self._burst_executor.submit(fn, *args, **kwargs)
                    return fut
                except exceptions.ExecutionPoolFullError:
                    # The burst pool is full, try the next candidate.
                    pass
            if self._executor is not None:
                # No idle workers in either pool, still queue the request
                # to the guaranteed pool to keep behavior consistent.
                return self._submit_to_guaranteed_pool(fn, *args, **kwargs)
            logger.debug('No guaranteed pool set and the burst pool is full, '
                         'retry later.')
            time.sleep(0.1)

    def _submit_to_guaranteed_pool(self, fn, *args,
                                   **kwargs) -> concurrent.futures.Future:
        """Submit to the guaranteed pool with retry.

        The concurrent.futures.ProcessPoolExecutor will terminate all child
        processes and reject new tasks if any of the child process died, e.g.
        OOM killed. So when the pool is broken, we have to rebuild a new pool
        to execute tasks.

        Alternatives considered:
        - multiprocessing.Pool: individual process failure does not affect the
            pool, but it lacks of lazy-init support and does not handle process
            failure gracefully.
        - inherit from concurrent.futures.ProcessPoolExecutor: If a child
            process dies when executing a task, we have to set an exception
            in the Future object of the task. But there is a race condition
            that the child process may dies exactly after get the task from
            queue so there is no (obviously) safe way to record process PID
            to task mapping in the current architecture of
            ProcessPoolExecutor. It is more feasible to implement a custom
            ProcessPoolExecutor with an new architecture.
        - a custom ProcessPoolExecutor: non-trivial to implement, keep for
            future improvement as BrokenProcessPool is not expected to be
            a common case, i.e. it usually indicates there a bug elsewhere
            when this happens.
        """
        with self._guaranteed_pool_lock:
            assert self._executor is not None
            try:
                return self._executor.submit(fn, *args, **kwargs)
            except concurrent.futures.process.BrokenProcessPool as e:
                logger.warning('The guaranteed pool is broken, '
                               f'replacing the pool and retrying. Error: {e}')
                broken_pool = self._executor
                self._record_broken_pool(broken_pool)
                threading.Thread(target=broken_pool.shutdown,
                                 daemon=True).start()
                self._executor = PoolExecutor(
                    max_workers=self._guaranteed_workers,
                    **self._guaranteed_pool_kwargs)
        return self._submit_to_guaranteed_pool(fn, *args, **kwargs)

    def _record_broken_pool(self, broken_pool: PoolExecutor) -> None:
        """Counts a broken pool in the metrics, unless warm start or a
        previous call already did. Call with _guaranteed_pool_lock held."""
        broken_pool.record_break()

    def shutdown(self) -> None:
        """Shutdown the executor."""

        if self._burst_executor is not None:
            self._burst_executor.shutdown()
        if self._executor is not None:
            self._executor.shutdown(wait=True)
