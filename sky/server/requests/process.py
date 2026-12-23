"""ProcessPoolExecutor with additional supports for skypilot."""
import concurrent.futures
import concurrent.futures.process
import logging
import multiprocessing
import os
import signal
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import weakref

from sky import exceptions
from sky.metrics import utils as metrics_utils
from sky.utils import atomic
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
# How long a worker of a broken pool has to exit after SIGTERM before it is
# killed. Idle workers ignore SIGTERM, and on Python 3.12+ the stdlib waits for
# every worker of a broken pool without a timeout, holding the pool's lock.
# Longer than the 10s a cancelled request gives each of its child processes.
_BROKEN_POOL_STOP_GRACE_SECONDS = 12
# How long to wait for a broken pool's workers to exit, so their exit codes can
# tell a start-up failure from a crash while serving.
_BROKEN_POOL_JOIN_SECONDS = _BROKEN_POOL_STOP_GRACE_SECONDS + 3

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


def _run_initializer(ready_conn,
                     initializer: Optional[Callable],
                     initargs: Tuple,
                     sigterm_handler: Optional[Callable] = None) -> None:
    """Runs the worker's initializer and tells the parent if it succeeded.

    ``sigterm_handler`` is installed after the initializer and before the
    worker reports it is ready, so every ready worker has it.
    """
    try:
        if initializer is not None:
            initializer(*initargs)
    except BaseException:
        _send_start_signal(ready_conn, _START_FAILED)
        raise
    _warn_if_sigterm_handled()
    if sigterm_handler is not None:
        signal.signal(signal.SIGTERM, sigterm_handler)
    _send_start_signal(ready_conn, _STARTED)


def _kill_quietly(process: multiprocessing.Process) -> None:
    try:
        # A no-op once the process has been reaped.
        process.kill()
    except (ValueError, OSError):
        pass  # Closed, or already gone.


def _kill_after_grace_when_broken(pool: 'PoolExecutor',
                                  process: multiprocessing.Process) -> None:
    """Makes ``process.terminate()`` also kill it after a grace period if the
    pool is broken.

    Only the stdlib calls terminate() on its own when a pool breaks; a running
    request still gets SIGTERM first so it can clean up.
    """
    pool_ref = weakref.ref(pool)
    sigterm = process.terminate

    def terminate() -> None:
        sigterm()
        current = pool_ref()
        if current is not None and current._broken:  # pylint: disable=protected-access
            current._kill_after_grace(process)  # pylint: disable=protected-access

    process.terminate = terminate  # type: ignore[method-assign]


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
    """

    def __init__(self,
                 max_workers: int,
                 warm_start: bool = False,
                 name: str = 'guaranteed',
                 sigterm_handler: Optional[Callable] = None,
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
        # Workers of this broken pool to kill, each with the time its grace
        # period ends. One timer serves them all, armed for the earliest.
        self._grace_kill_lock = threading.Lock()
        self._grace_kill_deadlines: Dict[multiprocessing.Process, float] = {}
        self._grace_kill_timer: Optional[threading.Timer] = None
        # Each worker installs sigterm_handler once it is ready, so a worker
        # that has not run a task yet handles SIGTERM like one that has. Not on
        # Python < 3.11: without _spawn_process, workers of a broken pool are
        # not killed after a grace period (see _kill_after_grace_when_broken).
        if not hasattr(concurrent.futures.ProcessPoolExecutor,
                       '_spawn_process'):
            sigterm_handler = None
        kwargs['initargs'] = (ready_writer, kwargs.get('initializer'),
                              kwargs.get('initargs', ()), sigterm_handler)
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
        while not self._warm_start_stop.wait(_WARM_START_POLL_SECONDS):
            if self.drain_start_signals():
                progress_at = time.monotonic()
            ready = self._ready_count
            with pool._shutdown_lock:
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
                        break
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
        if self._warm_start_stop.is_set():
            self._warm_start_end = 'stopped'
            return
        # pylint: enable=protected-access
        self._warm_start_end = 'done'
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
        installs one only once it is ready), so it exits with -SIGTERM.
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

    def _kill_after_grace(self, process: multiprocessing.Process) -> None:
        """Kills process once its grace period ends, or now if no timer can
        start.

        Called from the stdlib's cleanup of a broken pool, once per worker and
        possibly more than once each, so it must not raise. The grace period
        starts at the first call for a worker.
        """
        with self._grace_kill_lock:
            self._grace_kill_deadlines.setdefault(
                process,
                time.monotonic() + _BROKEN_POOL_STOP_GRACE_SECONDS)
            if self._grace_kill_timer is not None:
                return
            due = self._arm_grace_kill_timer_locked()
        for target in due:
            _kill_quietly(target)

    def _kill_grace_targets(self) -> None:
        """Kills the workers whose grace period has ended; the timer is armed
        again for the rest."""
        with self._grace_kill_lock:
            self._grace_kill_timer = None
            now = time.monotonic()
            due = [
                process
                for process, deadline in self._grace_kill_deadlines.items()
                if deadline <= now
            ]
            for process in due:
                del self._grace_kill_deadlines[process]
            if self._grace_kill_deadlines:
                due += self._arm_grace_kill_timer_locked()
        for target in due:
            _kill_quietly(target)

    def _arm_grace_kill_timer_locked(self) -> List[multiprocessing.Process]:
        """Starts the timer for the earliest deadline. If it cannot start,
        returns every waiting worker so the caller kills them now."""
        delay = max(0.0,
                    min(self._grace_kill_deadlines.values()) - time.monotonic())
        timer = threading.Timer(delay, self._kill_grace_targets)
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError as e:  # e.g. the host's thread limit.
            logger.warning('Could not start the timer that stops the workers '
                           f'of a broken pool ({e}); killing them now.')
            due = list(self._grace_kill_deadlines)
            self._grace_kill_deadlines.clear()
            return due
        self._grace_kill_timer = timer
        return []

    def _spawn_process(self) -> None:
        before = set(self._processes)
        super()._spawn_process()  # type: ignore[misc]
        for pid in set(self._processes) - before:
            _kill_after_grace_when_broken(self, self._processes[pid])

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
        super()._adjust_process_count()  # type: ignore[misc]
        if running:
            # Count this first worker as started by warm start.
            self._warm_start_started = len(pool._processes)

    def submit(self, fn, /, *args, **kwargs) -> concurrent.futures.Future:
        """Submit a task for execution.

        If reuse_worker is False, wraps the function to exit after completion.
        """
        self.running.increment()
        future = super().submit(fn, *args, **kwargs)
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
        # Stop warm start first, so no new worker starts after we list them
        # below.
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

    def __init__(
            self,
            max_workers: Optional[int] = None,
            initializer: Optional[Callable] = None,
            initargs: Tuple = (),
            name: str = 'burst',
            mp_context: Optional[multiprocessing.context.BaseContext] = None):
        # Name used as a metric label, e.g. the request schedule type.
        self.name = name
        self.max_workers: Optional[int] = max_workers
        self.workers: Dict[int, multiprocessing.Process] = {}
        self._shutdown: bool = False
        self._lock: threading.Lock = threading.Lock()
        self._initializer: Optional[Callable] = initializer
        self._initargs: Tuple = initargs
        # Context used to create worker processes and their result queues.
        # Falls back to the module-level default (the process-wide start
        # method) when not provided.
        self._mp_context: multiprocessing.context.BaseContext = (
            mp_context
            if mp_context is not None else multiprocessing.get_context())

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

        result_queue: multiprocessing.Queue = self._mp_context.Queue()
        ready_reader, ready_writer = self._mp_context.Pipe(duplex=False)
        # BaseContext.Process is provided by every concrete context but the
        # typeshed stub only declares it on the subclasses.
        process = self._mp_context.Process(  # type: ignore[attr-defined]
            target=_disposable_worker,
            args=(fn, self._initializer, self._initargs, result_queue, args,
                  kwargs, ready_writer))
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

    def __init__(
            self,
            garanteed_workers: int,
            burst_workers: int = 0,
            warm_start: bool = False,
            name: str = 'guaranteed',
            sigterm_handler: Optional[Callable] = None,
            mp_context: Optional[multiprocessing.context.BaseContext] = None,
            **kwargs):
        # Name used as a metric label, e.g. the request schedule type.
        self._name = name
        self._mp_context = mp_context
        if garanteed_workers > 0:
            self._guaranteed_workers = garanteed_workers
            self._guaranteed_pool_kwargs = dict(kwargs,
                                                name=name,
                                                sigterm_handler=sigterm_handler)
            self._guaranteed_pool_lock = threading.Lock()
            # Only the first guaranteed pool uses warm start. A pool rebuilt
            # after a worker died starts workers on demand, so a crash does not
            # start all workers again while the old pool's workers are still
            # exiting. Burst workers are always one-off.
            self._executor = PoolExecutor(max_workers=garanteed_workers,
                                          mp_context=mp_context,
                                          warm_start=warm_start,
                                          **self._guaranteed_pool_kwargs)
        if burst_workers > 0:
            # Give burst workers their own label when there is a guaranteed
            # pool too.
            burst_name = f'{name}-burst' if garanteed_workers > 0 else name
            self._burst_executor = DisposableExecutor(max_workers=burst_workers,
                                                      mp_context=mp_context,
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
                    mp_context=self._mp_context,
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
