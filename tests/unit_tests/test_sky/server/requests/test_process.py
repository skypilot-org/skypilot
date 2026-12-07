"""Unit tests for sky/server/requests/process.py."""
from concurrent.futures import Future
import concurrent.futures.process
import multiprocessing
import os
import signal
import sys
import threading
import time
import unittest.mock

import prometheus_client
import psutil
import pytest

from sky.metrics import utils as metrics_utils
from sky.server.requests import process as requests_process
from sky.server.requests.process import BurstableExecutor
from sky.server.requests.process import DisposableExecutor
from sky.server.requests.process import PoolExecutor


def dummy_task(sleep_time=0.1):
    """A dummy task that sleeps for a given time."""
    time.sleep(sleep_time)
    return True


def failing_task():
    """A task that raises an exception."""
    raise ValueError('Task failed')


def killed_task():
    """A task whose process is killed before it returns."""
    os.kill(os.getpid(), signal.SIGKILL)


def none_task():
    return None


def verify_workers_cleanup(executor):
    """Verify workers to be cleaned up.

    Args:
        executor: The DisposableExecutor instance

    Returns:
        bool: True if workers are cleaned up, False if timeout
    """
    with executor._lock:
        if len(executor.workers) == 0:
            return True


def wait_for_futures(futures, timeout=20):
    """Wait for futures to complete.

    Args:
        futures: List of futures to wait for
        timeout: Maximum time to wait in seconds

    Returns:
        bool: True if all futures completed, False if timeout
    """
    start_time = time.time()
    try:
        for future in futures:
            remaining = max(0, timeout - (time.time() - start_time))
            future.result(timeout=remaining)
        return True
    except TimeoutError:
        return False


def test_pool_executor():
    """Test PoolExecutor functionality."""
    executor = PoolExecutor(max_workers=2)
    futures = []
    try:
        # Test submit and has_idle_workers
        assert executor.has_idle_workers()
        future = executor.submit(dummy_task, sleep_time=0.1)
        futures.append(future)
        assert isinstance(future, Future)

        # Test multiple tasks
        for _ in range(2):
            futures.append(executor.submit(dummy_task, sleep_time=0.1))
        # Should have no idle workers when both are running
        assert not executor.has_idle_workers()

        # Wait for all futures to complete before shutdown
        assert wait_for_futures(futures), "Tasks did not complete in time"
        assert all(f.done() for f in futures), "Not all tasks completed"
        assert all(f.result() for f in futures), "Some tasks failed"

        # Should have idle workers after completion
        assert executor.has_idle_workers()
    finally:
        # Wait a bit to ensure all tasks are truly done
        time.sleep(0.1)
        executor.shutdown()


def test_disposable_executor():
    """Test DisposableExecutor functionality."""
    executor = DisposableExecutor(max_workers=2)
    try:
        futs = []
        # Test submit and has_idle_workers
        assert executor.has_idle_workers()
        futs.append(executor.submit(dummy_task))

        # Test multiple tasks
        futs.append(executor.submit(dummy_task))
        assert not executor.has_idle_workers()  # No idle workers when full

        concurrent.futures.wait(futs)
        assert verify_workers_cleanup(executor), "Workers not cleaned up"
        assert executor.has_idle_workers()  # Should have idle workers now

        # Test with failing task
        failed_fut = executor.submit(failing_task)
        concurrent.futures.wait([failed_fut])
        assert verify_workers_cleanup(
            executor), "Failed task worker not cleaned up"
        assert executor.has_idle_workers()  # Worker should be cleaned up
    finally:
        executor.shutdown()


def test_burstable_executor():
    """Test BurstableExecutor functionality."""
    executor = BurstableExecutor(garanteed_workers=1, burst_workers=1)
    try:
        # Submit tasks that should go to guaranteed pool first
        executor.submit_until_success(dummy_task)
        # Submit another task that should go to burst pool
        executor.submit_until_success(dummy_task)
        # Submit one more task that should wait and go to guaranteed pool
        executor.submit_until_success(dummy_task)
        # Wait for tasks to complete
        time.sleep(0.3)
    finally:
        executor.shutdown()


def test_burstable_executor_no_guaranteed():
    """Test BurstableExecutor with only burst workers."""
    executor = BurstableExecutor(garanteed_workers=0, burst_workers=1)
    try:
        # Should use burst pool
        executor.submit_until_success(dummy_task)
        time.sleep(0.2)
        # Should be able to submit another task after first one completes
        executor.submit_until_success(dummy_task)
    finally:
        executor.shutdown()


def test_burstable_executor_no_burst():
    """Test BurstableExecutor with only guaranteed workers."""
    executor = BurstableExecutor(garanteed_workers=1, burst_workers=0)
    try:
        # Should use guaranteed pool
        executor.submit_until_success(dummy_task)
        # Should queue to guaranteed pool even when busy
        executor.submit_until_success(dummy_task)
    finally:
        executor.shutdown()


def test_burstable_executor_pool_recovery():
    """Test BurstableExecutor recovery from BrokenProcessPool exception."""

    executor = BurstableExecutor(garanteed_workers=1, burst_workers=0)

    try:
        # Store reference to original executor
        original_executor = executor._executor
        submit_call_count = 0

        # Mock the PoolExecutor.submit method at class level to control
        # behavior across all instances
        original_submit = PoolExecutor.submit

        def mock_submit(self, fn, *args, **kwargs):
            nonlocal submit_call_count
            submit_call_count += 1
            if submit_call_count == 1:
                # First call raises BrokenProcessPool to simulate pool failure
                raise concurrent.futures.process.BrokenProcessPool(
                    "Simulated process pool failure")
            else:
                # Subsequent calls should work normally
                # Call the original submit method
                return original_submit(self, fn, *args, **kwargs)

        with unittest.mock.patch.object(PoolExecutor, 'submit',
                                        new=mock_submit):
            # This should trigger the pool recovery logic in
            # _submit_to_guaranteed_pool
            future = executor.submit_until_success(dummy_task)
            # Recovery replaces the guaranteed pool with a brand-new
            # ProcessPoolExecutor, so this future's task runs on a worker
            # that must be spawned from scratch (fork/spawn + ``import sky``
            # in the child). That cold start can take several seconds under
            # CI load, so use a generous timeout to keep the test
            # deterministic while still catching genuine hangs.
            result = future.result(timeout=60.0)

            # Verify the task completed successfully despite initial failure
            assert result is True

            # Verify that submit was called at least twice
            # (initial failure + successful retry)
            assert submit_call_count >= 2

            # Verify that a new executor was created after the failure
            assert executor._executor is not original_executor

    finally:
        executor.shutdown()


def test_disposable_executor_fails_a_killed_worker():
    executor = DisposableExecutor(max_workers=1)
    try:
        killed = executor.submit(killed_task)
        with pytest.raises(concurrent.futures.process.BrokenProcessPool):
            killed.result(timeout=30)
        assert executor.submit(none_task).result(timeout=30) is None
    finally:
        executor.shutdown()


def get_pid():
    """Returns the pid of the worker that ran the task."""
    return os.getpid()


def record_init(log_path, seconds):
    """Initializer that sleeps `seconds` and logs when it ran (monotonic
    clock, which is shared by all processes on Linux and macOS)."""
    start = time.monotonic()
    time.sleep(seconds)
    with open(log_path, 'a', encoding='utf-8') as f:
        f.write(f'{start} {time.monotonic()}\n')


def die_in_init():
    """Initializer that kills the worker before it reports ready."""
    os._exit(1)


def hang_until(marker, seconds):
    """Initializer that hangs until `marker` exists (at most `seconds`)."""
    deadline = time.monotonic() + seconds
    while not os.path.exists(marker) and time.monotonic() < deadline:
        time.sleep(0.05)


def gated_start(gate_dir, seconds):
    """Initializer that signals it is starting, then waits until the test
    releases this worker by pid (at most `seconds`)."""
    pid = os.getpid()
    open(os.path.join(gate_dir, f'started.{pid}'), 'w',
         encoding='utf-8').close()
    release = os.path.join(gate_dir, f'go.{pid}')
    deadline = time.monotonic() + seconds
    while not os.path.exists(release) and time.monotonic() < deadline:
        time.sleep(0.05)


def _gated_pids(gate_dir, prefix):
    return {
        int(name.split('.', 1)[1])
        for name in os.listdir(gate_dir)
        if name.startswith(prefix + '.')
    }


def _release_one_at_a_time(executor, gate_dir, total, after_release=None):
    """Releases gated workers one by one, checking at every step that no more
    than _WARM_START_MAX_STARTING workers are starting at once. Calls
    after_release() after each release, before the next check."""
    cap = requests_process._WARM_START_MAX_STARTING
    released = set()
    while len(released) < total:
        expected = min(cap, total - len(released))

        def waiting():
            return _gated_pids(gate_dir, 'started') - released

        assert _wait_until(lambda: len(waiting()) == expected)
        # Over several warm-start polls, no worker beyond the cap starts.
        assert not _wait_until(
            lambda: len(executor._processes) > len(released) + cap, timeout=0.5)
        pid = min(waiting())
        open(os.path.join(gate_dir, f'go.{pid}'), 'w', encoding='utf-8').close()
        released.add(pid)
        # Count the worker as released only once it is ready; until then it
        # is still starting and the next check would allow one too many.
        assert _wait_until(lambda: executor.drain_start_signals() >= 0 and
                           executor._ready_count >= len(released))
        if after_release is not None:
            after_release()


def block_until(path, seconds):
    """Task that keeps its worker busy until `path` exists (at most
    `seconds`). Returns whether it saw `path`, i.e. did not time out."""
    deadline = time.monotonic() + seconds
    while not os.path.exists(path) and time.monotonic() < deadline:
        time.sleep(0.05)
    return os.path.exists(path)


def busy_task(started_path, seconds):
    """Task that signals it is running, then sleeps `seconds`."""
    open(started_path, 'w', encoding='utf-8').close()
    time.sleep(seconds)
    return True


def first_fast_rest_slow(marker, seconds):
    """Initializer: the first worker starts at once and writes its pid to
    `marker`; every other worker sleeps `seconds` first."""
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        time.sleep(seconds)
        return
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)


def first_fast_rest_exit(marker, delay, how):
    """Initializer: the first worker starts at once and writes its pid to
    `marker`; every other worker waits `delay` seconds, then exits the way
    `how` says, before it is ready."""
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        time.sleep(delay)
        if how == 'exit1':
            os._exit(1)
        if how == 'exit0':
            os._exit(0)
        os.kill(os.getpid(), getattr(signal, how))
        time.sleep(60)  # The signal ends the process.
        return
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)


# Exit code of each way a worker exits in first_fast_rest_exit.
_SELF_EXIT_CODES = {
    'exit1': 1,
    'exit0': 0,
    'SIGSEGV': -signal.SIGSEGV,
    'SIGABRT': -signal.SIGABRT,
    'SIGKILL': -signal.SIGKILL,
}


def raise_in_init():
    """Initializer that fails the way a broken import or plugin would."""
    raise RuntimeError('start-up failed')


def _sample(name, **labels):
    return prometheus_client.REGISTRY.get_sample_value(name, labels) or 0.0


def _start_failures(pool, reason):
    return _sample('sky_apiserver_executor_worker_start_failures_total',
                   pool=pool,
                   reason=reason)


def _pool_broken(pool, phase):
    return _sample('sky_apiserver_executor_pool_broken_total',
                   pool=pool,
                   phase=phase)


def _alive(proc):
    """Whether the process runs (a zombie, i.e. exited but not yet reaped,
    counts as gone). is_running() checks the start time, so a reused pid is
    not mistaken for it, and nothing is reaped behind its owner's back."""
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_until(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


requires_warm_start = pytest.mark.skipif(
    sys.version_info < (3, 11), reason='Warm start needs Python 3.11+.')


def test_pool_executor_lazy_by_default():
    """Without warm start, no worker starts until a task is submitted."""
    executor = PoolExecutor(max_workers=3)
    try:
        assert executor._warm_start_thread is None
        assert len(executor._processes) == 0
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_executor_warm_start_starts_all_workers():
    """Warm start starts every worker without any task being submitted."""
    executor = PoolExecutor(max_workers=4, warm_start=True)
    try:
        assert _wait_until(lambda: len(executor._processes) == 4)
        assert executor._warm_start_done.wait(60)
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_executor_serves_tasks_during_warm_start():
    """Ready workers run tasks while warm start is still starting others,
    and shutdown stops warm start and leaves no worker behind."""
    before = {p.pid for p in psutil.Process().children()}
    executor = PoolExecutor(max_workers=30, warm_start=True)
    try:
        pid = executor.submit(get_pid).result(timeout=30)
        assert pid in executor._processes
        assert executor._warm_start_thread.is_alive()
        assert len(executor._processes) < 30
    finally:
        executor.shutdown()
    assert not executor._warm_start_thread.is_alive()

    def new_workers():
        found = []
        for p in psutil.Process().children():
            if p.pid in before:
                continue
            try:
                if _alive(p) and ('resource_tracker' not in ' '.join(
                        p.cmdline())):
                    found.append(p)
            except psutil.Error:
                continue  # Exited while we looked: gone.
        return found

    assert _wait_until(lambda: not new_workers())


@requires_warm_start
def test_pool_executor_warm_start_caps_starting_workers(tmp_path):
    """Warm start never has more than _WARM_START_MAX_STARTING workers
    starting at once, at every step until the pool is full, and every
    worker runs the pool initializer."""
    gate_dir = str(tmp_path)
    executor = PoolExecutor(max_workers=5,
                            warm_start=True,
                            initializer=gated_start,
                            initargs=(gate_dir, 60))
    try:
        _release_one_at_a_time(executor, gate_dir, 5)
        assert executor._warm_start_done.wait(60)
        assert len(executor._processes) == 5
        assert executor._ready_count == 5
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_executor_warm_start_caps_workers_started_by_submits(tmp_path):
    """Tasks submitted during warm start wait for a ready worker instead of
    starting more workers, so the limit on workers starting at once holds at
    every step, including when every ready worker is busy."""
    gate_dir = str(tmp_path / 'gate')
    os.makedirs(gate_dir)
    finish = str(tmp_path / 'finish')
    executor = PoolExecutor(max_workers=6,
                            warm_start=True,
                            initializer=gated_start,
                            initargs=(gate_dir, 60))
    futures = []

    def submit_blocking_tasks():
        # More tasks than ready workers, so no submit finds an idle worker.
        futures.extend(
            executor.submit(block_until, finish, 300) for _ in range(2))

    try:
        assert _wait_until(lambda: len(executor._processes) >= 1)
        submit_blocking_tasks()
        _release_one_at_a_time(executor,
                               gate_dir,
                               6,
                               after_release=submit_blocking_tasks)
        open(finish, 'w', encoding='utf-8').close()
        assert all(f.result(timeout=60) for f in futures)
        assert executor._warm_start_done.wait(60)
        assert len(executor._processes) == 6
    finally:
        open(finish, 'w', encoding='utf-8').close()
        executor.shutdown()


@requires_warm_start
def test_pool_executor_warm_start_survives_worker_dying_in_init():
    """If a worker dies before it is ready, the pool breaks, but warm start
    and shutdown still finish instead of hanging."""
    executor = PoolExecutor(max_workers=4,
                            warm_start=True,
                            initializer=die_in_init)
    shutdown = threading.Thread(target=executor.shutdown)
    try:
        executor._warm_start_thread.join(timeout=30)
        assert not executor._warm_start_thread.is_alive()
        assert executor.broke_during_warm_start()
        shutdown.start()
        shutdown.join(timeout=30)
        assert not shutdown.is_alive()
    finally:
        if not shutdown.is_alive() and shutdown.ident is None:
            executor.shutdown()


@requires_warm_start
def test_pool_executor_warm_start_stops_when_workers_stall(
        tmp_path, monkeypatch):
    """If starting workers never become ready, warm start gives up."""
    monkeypatch.setattr(requests_process, '_WARM_START_STALL_SECONDS', 1)
    executor = PoolExecutor(max_workers=6,
                            warm_start=True,
                            initializer=record_init,
                            initargs=(str(tmp_path / 'init.log'), 60))
    try:
        executor._warm_start_thread.join(timeout=30)
        assert not executor._warm_start_thread.is_alive()
        assert executor._warm_start_end == 'stalled'
        started = len(executor._processes)
        assert started <= requests_process._WARM_START_MAX_STARTING
    finally:
        executor.shutdown()


class _FakeClock:
    """Stands in for the `time` module in process.py: monotonic() only moves
    when the test advances it; everything else is the real module."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


@requires_warm_start
def test_warm_start_progress_resets_the_stall_timer(tmp_path, monkeypatch):
    """Warm start only gives up after no worker became ready for the stall
    time, not after the stall time since it began."""
    clock = _FakeClock()
    monkeypatch.setattr(requests_process, 'time', clock)
    monkeypatch.setattr(requests_process, '_WARM_START_STALL_SECONDS', 10)
    gate_dir = str(tmp_path)
    executor = PoolExecutor(max_workers=3,
                            warm_start=True,
                            initializer=gated_start,
                            initargs=(gate_dir, 60))
    # Count warm start's polls, so the test can wait for it to check the
    # stall deadline at each new clock reading.
    polls = [0]
    stop_wait = executor._warm_start_stop.wait

    def counting_wait(timeout=None):
        polls[0] += 1
        return stop_wait(timeout)

    monkeypatch.setattr(executor._warm_start_stop, 'wait', counting_wait)
    try:
        # Warm start is polling, so it has recorded its start time.
        assert _wait_until(lambda: polls[0] >= 1)
        released = set()
        cap = requests_process._WARM_START_MAX_STARTING
        for _ in range(3):
            # Wait until warm start has started all the workers it may, so
            # its next polls cannot start one and skip the stall check.
            target = min(3, len(released) + cap)
            assert _wait_until(lambda: len(executor._processes) == target)
            # 8 s without progress each time: 24 s in all, more than the
            # stall time, but never 10 s without a worker becoming ready.
            clock.now += 8
            # Let warm start finish a full poll at the new time, including
            # its stall check, before this step's worker becomes ready.
            seen = polls[0]
            # (Stop waiting early if warm start has exited.)
            assert _wait_until(lambda: polls[0] >= seen + 2 or not executor.
                               _warm_start_thread.is_alive())
            assert executor._warm_start_end is None

            def waiting():
                return _gated_pids(gate_dir, 'started') - released

            assert _wait_until(lambda: waiting())
            pid = min(waiting())
            open(os.path.join(gate_dir, f'go.{pid}'), 'w',
                 encoding='utf-8').close()
            released.add(pid)
            # Let warm start itself see the worker become ready.
            assert _wait_until(lambda: executor._ready_count >= len(released))
        executor._warm_start_thread.join(timeout=30)
        assert executor._warm_start_end == 'done'
    finally:
        executor.shutdown()


def test_pool_executor_warm_start_off_with_fork():
    """Warm start is skipped with fork, and before Python 3.11."""
    executor = PoolExecutor(max_workers=2,
                            warm_start=True,
                            mp_context=multiprocessing.get_context('fork'))
    try:
        assert executor._warm_start_thread is None
    finally:
        executor.shutdown()


@requires_warm_start
def test_burstable_executor_rebuilt_pool_starts_workers_on_demand():
    """If a pool breaks after warm start, the break counts as "serving" and
    the new pool does not use warm start: it starts only the workers its
    tasks need."""
    before = _pool_broken('rebuild-test', 'serving')
    executor = BurstableExecutor(garanteed_workers=2,
                                 warm_start=True,
                                 name='rebuild-test')
    try:
        original = executor._executor
        assert original._warm_start_done.wait(60)
        os.kill(next(iter(original._processes)), signal.SIGKILL)
        assert _wait_until(lambda: original._broken)
        assert executor.submit_until_success(dummy_task).result(timeout=60)
        rebuilt = executor._executor
        assert rebuilt is not original
        assert rebuilt._warm_start_thread is None
        assert len(rebuilt._processes) == 1
        assert _pool_broken('rebuild-test', 'serving') == before + 1
    finally:
        executor.shutdown()


def test_pool_executor_counts_worker_start_errors():
    """A pool worker whose initializer raises is counted as a start failure."""
    before = _start_failures('pool-error-test', 'error')
    executor = PoolExecutor(max_workers=1,
                            name='pool-error-test',
                            initializer=raise_in_init)
    try:
        with pytest.raises(concurrent.futures.process.BrokenProcessPool):
            executor.submit(get_pid).result(timeout=60)
        executor.drain_start_signals()
        assert _start_failures('pool-error-test', 'error') == before + 1
    finally:
        executor.shutdown()


@pytest.mark.parametrize('initializer,reason', [(raise_in_init, 'error'),
                                                (die_in_init, 'died')])
def test_disposable_executor_counts_worker_start_failures(initializer, reason):
    """A one-off worker that fails to start is counted with the reason; a
    task that fails after start-up is not counted."""
    pool = f'disposable-{reason}-test'
    other = 'died' if reason == 'error' else 'error'
    before = _start_failures(pool, reason)
    other_before = _start_failures(pool, other)
    executor = DisposableExecutor(max_workers=1,
                                  initializer=initializer,
                                  name=pool)
    try:
        with pytest.raises(BaseException):
            executor.submit(get_pid).result(timeout=60)
        assert _wait_until(lambda: _start_failures(pool, reason) == before + 1)
        assert _wait_until(lambda: not executor.workers)
        # One failure, counted once, with one reason.
        assert _start_failures(pool, other) == other_before
    finally:
        executor.shutdown()

    healthy = DisposableExecutor(max_workers=1, name='disposable-ok-test')
    try:
        with pytest.raises(ValueError):
            healthy.submit(failing_task).result(timeout=60)
        # Wait until the worker is gone, i.e. its exit has been handled.
        assert _wait_until(lambda: not healthy.workers)
        assert _start_failures('disposable-ok-test', 'error') == 0
        assert _start_failures('disposable-ok-test', 'died') == 0
    finally:
        healthy.shutdown()


def test_disposable_worker_stopped_by_shutdown_is_not_a_start_failure(tmp_path):
    """A one-off worker that shutdown stops while it is starting is not
    counted as a failed start."""
    pool = 'disposable-shutdown-test'
    died_before = _start_failures(pool, 'died')
    error_before = _start_failures(pool, 'error')
    executor = DisposableExecutor(max_workers=1,
                                  initializer=hang_until,
                                  initargs=(str(tmp_path / 'never'), 60),
                                  name=pool)
    try:
        future = executor.submit(get_pid)
        assert _wait_until(lambda: executor.workers)
    finally:
        executor.shutdown()
    # The future is resolved only after the worker's exit has been counted.
    with pytest.raises(concurrent.futures.process.BrokenProcessPool):
        future.result(timeout=30)
    assert _start_failures(pool, 'died') == died_before
    assert _start_failures(pool, 'error') == error_before


@requires_warm_start
def test_start_error_during_warm_start_is_counted_once_as_error():
    """A worker whose initializer raises during warm start counts as an
    "error" start failure, not also as one that "died"."""
    pool = 'warm-error-test'
    warm_before = _pool_broken(pool, 'warm_start')
    error_before = _start_failures(pool, 'error')
    died_before = _start_failures(pool, 'died')
    # One worker, so exactly one start error.
    executor = BurstableExecutor(garanteed_workers=1,
                                 warm_start=True,
                                 name=pool,
                                 initializer=raise_in_init)
    try:
        assert _wait_until(
            lambda: _pool_broken(pool, 'warm_start') == warm_before + 1)
        assert _start_failures(pool, 'error') == error_before + 1
        assert _start_failures(pool, 'died') == died_before
    finally:
        executor.shutdown()


@requires_warm_start
def test_burstable_executor_counts_worker_killed_during_warm_start():
    """If workers die during warm start, the break counts as "warm_start"
    and as a worker that died while starting."""
    pool = 'warm-died-test'
    broken_before = _pool_broken(pool, 'warm_start')
    died_before = _start_failures(pool, 'died')
    executor = BurstableExecutor(garanteed_workers=2,
                                 warm_start=True,
                                 name=pool,
                                 initializer=die_in_init)
    try:
        assert _wait_until(lambda: executor._executor._broken)
        with executor._guaranteed_pool_lock:
            executor._record_broken_pool(executor._executor)
        assert _pool_broken(pool, 'warm_start') == broken_before + 1
        assert _start_failures(pool, 'died') == died_before + 1
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_break_after_warm_start_stalls_is_not_a_start_failure(
        tmp_path, monkeypatch):
    """After warm start gives up, a later break counts as "serving", and
    tasks queued during warm start get workers."""
    monkeypatch.setattr(requests_process, '_WARM_START_STALL_SECONDS', 1)
    executor = PoolExecutor(max_workers=3,
                            warm_start=True,
                            initializer=record_init,
                            initargs=(str(tmp_path / 'init.log'), 2.5))
    try:
        futures = [executor.submit(get_pid) for _ in range(3)]
        executor._warm_start_thread.join(timeout=30)
        assert executor._warm_start_end == 'stalled'
        # After warm start gave up, the queued tasks got workers: all three
        # start, not only the two warm start started.
        assert _wait_until(lambda: len(executor._processes) == 3)
        assert all(f.result(timeout=60) for f in futures)
        os.kill(next(iter(executor._processes)), signal.SIGKILL)
        assert _wait_until(lambda: executor._broken)
        executor.drain_start_signals()
        assert not executor.broke_during_warm_start()
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_executor_first_submit_starts_a_worker_during_warm_start(
        monkeypatch):
    """A task submitted before warm start has started any worker starts the
    first worker itself, and shutting down right after does not hang."""
    monkeypatch.setattr(requests_process, '_WARM_START_POLL_SECONDS', 5)
    executor = PoolExecutor(max_workers=3, warm_start=True)
    shutdown = threading.Thread(target=executor.shutdown)
    try:
        future = executor.submit(get_pid)
        assert len(executor._processes) == 1
        assert future.result(timeout=60) in executor._processes
        manager = executor._executor_manager_thread
        shutdown.start()
        shutdown.join(timeout=30)
        assert not shutdown.is_alive()
        # A manager thread left waiting for a worker would block interpreter
        # exit.
        manager.join(timeout=30)
        assert not manager.is_alive()
    finally:
        if shutdown.ident is None:
            executor.shutdown()


@requires_warm_start
def test_pool_executor_notices_fallback_worker_death_after_stall(
        tmp_path, monkeypatch):
    """A worker started after warm start gives up, that then dies, fails its
    task, even while the other workers are still stuck starting."""
    # No stall until the test is ready for it (read on every poll).
    monkeypatch.setattr(requests_process, '_WARM_START_STALL_SECONDS', 3600)
    marker = str(tmp_path / 'go')
    executor = PoolExecutor(max_workers=3,
                            warm_start=True,
                            initializer=hang_until,
                            initargs=(marker, 60))
    try:
        assert _wait_until(lambda: len(executor._processes) == 2)
        stuck = set(executor._processes)
        future = executor.submit(dummy_task, 30)
        # The task is queued during warm start, so only the fallback after
        # the stall starts a worker for it.
        assert executor._warm_start_running()
        assert len(executor._processes) == 2
        # Stall now; release the workers only after the stall, so the
        # fallback has to start the third one for the queued task.
        monkeypatch.setattr(requests_process, '_WARM_START_STALL_SECONDS', 0)
        executor._warm_start_thread.join(timeout=30)
        assert executor._warm_start_end == 'stalled'
        assert _wait_until(lambda: len(executor._processes) == 3)
        fallback = (set(executor._processes) - stuck).pop()
        open(marker, 'w', encoding='utf-8').close()
        os.kill(fallback, signal.SIGKILL)
        with pytest.raises(concurrent.futures.process.BrokenProcessPool):
            future.result(timeout=20)
    finally:
        executor.shutdown()


@requires_warm_start
def test_serving_crash_while_another_worker_starts_is_not_a_start_failure(
        tmp_path):
    """If a ready worker dies while another is still starting, it counts as
    a crash while serving, not as a start failure."""
    marker = str(tmp_path / 'first')
    executor = PoolExecutor(max_workers=2,
                            warm_start=True,
                            initializer=first_fast_rest_slow,
                            initargs=(marker, 30))
    try:
        assert _wait_until(lambda: executor.drain_start_signals(
        ) >= 0 and executor._ready_count == 1 and len(executor._processes) == 2)
        with open(marker, encoding='utf-8') as f:
            ready_pid = int(f.read())
        starting = executor._processes[(set(executor._processes) -
                                        {ready_pid}).pop()]
        os.kill(ready_pid, signal.SIGKILL)
        assert _wait_until(lambda: executor._broken)
        executor.wait_until_broken_handled(30)
        # The stdlib stopped the worker that was still starting; that is not
        # a start failure.
        assert starting.exitcode == -signal.SIGTERM
        executor.drain_start_signals()
        assert not executor.broke_during_warm_start()
    finally:
        executor.shutdown()


@requires_warm_start
def test_starting_worker_killed_while_another_is_ready_is_a_start_failure(
        tmp_path):
    """A worker killed before it is ready (e.g. out of memory) counts as a
    start failure, even if another worker is ready."""
    marker = str(tmp_path / 'first')
    executor = PoolExecutor(max_workers=2,
                            warm_start=True,
                            initializer=first_fast_rest_slow,
                            initargs=(marker, 30))
    try:
        assert _wait_until(lambda: executor.drain_start_signals(
        ) >= 0 and executor._ready_count == 1 and len(executor._processes) == 2)
        with open(marker, encoding='utf-8') as f:
            ready_pid = int(f.read())
        starting_pid = (set(executor._processes) - {ready_pid}).pop()
        os.kill(starting_pid, signal.SIGKILL)
        assert _wait_until(lambda: executor._broken)
        executor.wait_until_broken_handled(30)
        executor.drain_start_signals()
        assert executor.broke_during_warm_start()
    finally:
        executor.shutdown()


@requires_warm_start
@pytest.mark.parametrize('how', sorted(_SELF_EXIT_CODES))
def test_starting_worker_exiting_while_another_is_ready_is_a_start_failure(
        tmp_path, how):
    """A worker that exits on its own before it is ready (exit, crash, abort
    or kill) counts as a start failure, even if another worker is ready."""
    marker = str(tmp_path / 'first')
    executor = PoolExecutor(max_workers=2,
                            warm_start=True,
                            initializer=first_fast_rest_exit,
                            initargs=(marker, 3, how))
    try:
        assert _wait_until(lambda: executor.drain_start_signals(
        ) >= 0 and executor._ready_count == 1 and len(executor._processes) == 2)
        with open(marker, encoding='utf-8') as f:
            ready_pid = int(f.read())
        starting = executor._processes[(set(executor._processes) -
                                        {ready_pid}).pop()]
        assert _wait_until(lambda: executor._broken)
        executor.wait_until_broken_handled(30)
        assert starting.exitcode == _SELF_EXIT_CODES[how]
        assert executor.start_failures == 0  # Nothing was reported.
        assert executor.broke_during_warm_start()
    finally:
        executor.shutdown()


@requires_warm_start
def test_starting_worker_exit_while_another_is_ready_counts_as_warm_start_break(
        tmp_path):
    """If a starting worker exits while another is ready, the break counts
    as "warm_start" and as a worker that died while starting, not as
    "serving"; the new pool starts workers on demand."""
    pool = 'abort-while-ready-test'
    warm_before = _pool_broken(pool, 'warm_start')
    serving_before = _pool_broken(pool, 'serving')
    died_before = _start_failures(pool, 'died')
    marker = str(tmp_path / 'first')
    # Warm start or the next request records the break, whichever is first.
    with unittest.mock.patch.object(
            PoolExecutor,
            'wait_until_broken_handled',
            autospec=True,
            side_effect=PoolExecutor.wait_until_broken_handled) as wait:
        _check_abort_while_ready(pool, marker, wait, warm_before,
                                 serving_before, died_before)


def _check_abort_while_ready(pool, marker, wait, warm_before, serving_before,
                             died_before):
    executor = BurstableExecutor(garanteed_workers=2,
                                 warm_start=True,
                                 name=pool,
                                 initializer=first_fast_rest_exit,
                                 initargs=(marker, 3, 'exit1'))
    try:
        original = executor._executor
        assert _wait_until(lambda: original.drain_start_signals() >= 0 and
                           original._ready_count == 1)
        assert _wait_until(lambda: original._broken)
        executor.submit_until_success(dummy_task)
        # Telling what broke the pool needed the exit codes, once.
        assert wait.call_count == 1
        assert executor._executor is not original
        assert _pool_broken(pool, 'warm_start') == warm_before + 1
        assert _pool_broken(pool, 'serving') == serving_before
        assert _start_failures(pool, 'died') == died_before + 1
        assert executor._executor._warm_start_thread is None
    finally:
        executor.shutdown()


def test_pool_recovery_without_warm_start_does_not_wait():
    """Replacing a broken pool that did not use warm start does not wait for
    its workers to exit: their exit codes would not change the result."""
    pool = 'no-warm-start-recovery-test'
    serving_before = _pool_broken(pool, 'serving')
    executor = BurstableExecutor(garanteed_workers=1, name=pool)
    try:
        original = executor._executor
        pid = executor.submit_until_success(get_pid).result(timeout=60)
        os.kill(pid, signal.SIGKILL)
        assert _wait_until(lambda: original._broken)
        with unittest.mock.patch.object(PoolExecutor,
                                        'wait_until_broken_handled') as wait:
            assert executor.submit_until_success(get_pid).result(timeout=60)
        wait.assert_not_called()
        assert executor._executor is not original
        assert _pool_broken(pool, 'serving') == serving_before + 1
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_recovery_does_not_wait_when_no_worker_was_ready():
    """If a pool breaks during warm start before any worker is ready, warm
    start counts it as "warm_start" without waiting for exit codes, and the
    request that replaces the pool does not count it again."""
    pool = 'no-ready-recovery-test'
    warm_before = _pool_broken(pool, 'warm_start')
    # Patch before the pool exists: warm start may count the break first.
    with unittest.mock.patch.object(PoolExecutor,
                                    'wait_until_broken_handled') as wait:
        executor = BurstableExecutor(garanteed_workers=2,
                                     warm_start=True,
                                     name=pool,
                                     initializer=die_in_init)
        try:
            assert _wait_until(
                lambda: _pool_broken(pool, 'warm_start') == warm_before + 1)
            executor.submit_until_success(dummy_task)
            wait.assert_not_called()
            assert _pool_broken(pool, 'warm_start') == warm_before + 1
        finally:
            executor.shutdown()


def test_warns_when_start_up_installs_a_sigterm_handler():
    """Running a worker initializer that installs a SIGTERM handler logs a
    warning (it would make stopped workers look like start failures); one
    that does not, does not."""
    previous = signal.getsignal(signal.SIGTERM)
    conn = unittest.mock.Mock()
    try:
        with unittest.mock.patch.object(requests_process.logger,
                                        'warning') as warning:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            requests_process._run_initializer(conn, None, ())
            warning.assert_not_called()
            requests_process._run_initializer(conn, signal.signal,
                                              (signal.SIGTERM, lambda *_: None))
            warning.assert_called_once()
        assert conn.send_bytes.call_count == 2
    finally:
        signal.signal(signal.SIGTERM, previous)


@requires_warm_start
def test_workers_crashing_at_start_break_only_the_warm_started_pool():
    """If every worker dies while starting, only the warm-started pool
    breaks that way (counted once); the new pool does not use warm start,
    so the crash is not repeated for every worker."""
    pool = 'crash-loop-test'
    warm_before = _pool_broken(pool, 'warm_start')
    died_before = _start_failures(pool, 'died')
    executor = BurstableExecutor(garanteed_workers=2,
                                 warm_start=True,
                                 name=pool,
                                 initializer=die_in_init)
    try:
        original = executor._executor
        assert original._warm_start_thread is not None
        assert _wait_until(lambda: original._broken)
        # The submit finds the pool broken and replaces it.
        executor.submit_until_success(dummy_task)
        rebuilt = executor._executor
        assert rebuilt is not original
        assert rebuilt._warm_start_thread is None
        assert _pool_broken(pool, 'warm_start') == warm_before + 1
        assert _start_failures(pool, 'died') == died_before + 1
    finally:
        executor.shutdown()


@requires_warm_start
def test_serving_crash_is_counted_as_serving_break(tmp_path):
    """If a ready worker crashes while another is still starting, replacing
    the pool counts it as "serving", with no start failure."""
    pool = 'serving-crash-test'
    serving_before = _pool_broken(pool, 'serving')
    warm_before = _pool_broken(pool, 'warm_start')
    died_before = _start_failures(pool, 'died')
    error_before = _start_failures(pool, 'error')
    marker = str(tmp_path / 'first')
    executor = BurstableExecutor(garanteed_workers=2,
                                 warm_start=True,
                                 name=pool,
                                 initializer=first_fast_rest_slow,
                                 initargs=(marker, 30))
    try:
        original = executor._executor
        assert _wait_until(lambda: original.drain_start_signals(
        ) >= 0 and original._ready_count == 1 and len(original._processes) == 2)
        with open(marker, encoding='utf-8') as f:
            os.kill(int(f.read()), signal.SIGKILL)
        assert _wait_until(lambda: original._broken)
        executor.submit_until_success(dummy_task)
        assert executor._executor is not original
        assert _pool_broken(pool, 'serving') == serving_before + 1
        assert _pool_broken(pool, 'warm_start') == warm_before
        assert _start_failures(pool, 'died') == died_before
        assert _start_failures(pool, 'error') == error_before
    finally:
        executor.shutdown()


@requires_warm_start
def test_pool_break_at_boot_is_counted_without_a_request():
    """If every worker dies during warm start and no request ever reaches the
    pool, the break and the failed start are still counted, exactly once,
    even after a later request and shutdown."""
    pool = 'boot-break-test'
    warm_before = _pool_broken(pool, 'warm_start')
    died_before = _start_failures(pool, 'died')
    executor = BurstableExecutor(garanteed_workers=2,
                                 warm_start=True,
                                 name=pool,
                                 initializer=die_in_init)
    try:
        original = executor._executor
        # No request is sent: warm start notices the break and counts it.
        assert _wait_until(
            lambda: _pool_broken(pool, 'warm_start') == warm_before + 1 and
            _start_failures(pool, 'died') == died_before + 1)
        # A later request replaces the pool without counting the break again.
        executor.submit_until_success(dummy_task)
        assert executor._executor is not original
    finally:
        executor.shutdown()
    assert _pool_broken(pool, 'warm_start') == warm_before + 1
    assert _start_failures(pool, 'died') == died_before + 1


def test_shutdown_does_not_count_a_break_after_start_up():
    """Shutdown does not count a break that happened after start-up: stopping
    the server (e.g. Ctrl-C) can break the pool itself just before shutdown.
    A request that replaces the pool counts such breaks instead."""
    pool = 'shutdown-break-test'
    serving_before = _pool_broken(pool, 'serving')
    executor = BurstableExecutor(garanteed_workers=1, name=pool)
    try:
        pid = executor.submit_until_success(get_pid).result(timeout=60)
        os.kill(pid, signal.SIGKILL)
        assert _wait_until(lambda: executor._executor._broken)
    finally:
        executor.shutdown()
    assert _pool_broken(pool, 'serving') == serving_before


def test_shutdown_stops_workers_when_counting_a_break_fails(tmp_path):
    """If counting a broken pool raises, shutdown still stops a worker that
    is busy with a task."""
    executor = PoolExecutor(max_workers=1)
    proc = psutil.Process(executor.submit(get_pid).result(timeout=60))
    # Keep the worker busy, so only shutdown's kill can stop it.
    started = str(tmp_path / 'running')
    executor.submit(busy_task, started, 120)
    shut_down = False
    try:
        assert _wait_until(lambda: os.path.exists(started))
        with unittest.mock.patch.object(
                PoolExecutor,
                'record_break',
                side_effect=RuntimeError('metrics down')) as record_break:
            start = time.monotonic()
            shut_down = True
            executor.shutdown()
        assert record_break.called
        assert _wait_until(lambda: not _alive(proc), timeout=30)
        assert time.monotonic() - start < 30
    finally:
        if _alive(proc):
            proc.kill()
        if not shut_down:
            executor.shutdown()


def test_shutdown_stops_workers_when_counting_a_start_failure_fails(tmp_path):
    """If counting a failed start raises during shutdown, shutdown still
    stops a worker that is busy with a task."""
    pool = PoolExecutor(max_workers=1)
    proc = psutil.Process(pool.submit(get_pid).result(timeout=60))
    # Keep the worker busy, so only shutdown's kill can stop it.
    started = str(tmp_path / 'running')
    pool.submit(busy_task, started, 120)
    # A start failure waiting on the start-up pipe when shutdown reads it.
    ready_writer = pool._initargs[0]
    requests_process._send_start_signal(ready_writer,
                                        requests_process._START_FAILED)
    shut_down = False
    try:
        assert _wait_until(lambda: os.path.exists(started))
        with unittest.mock.patch.object(
                metrics_utils.
                SKY_APISERVER_EXECUTOR_WORKER_START_FAILURES_TOTAL,
                'labels',
                side_effect=OSError('metrics dir full')) as labels:
            start = time.monotonic()
            shut_down = True
            pool.shutdown()
        assert labels.called
        # The task sleeps 120 s, so only shutdown's kill can end it this soon.
        assert _wait_until(lambda: not _alive(proc), timeout=30)
        assert time.monotonic() - start < 30
    finally:
        if _alive(proc):
            proc.kill()
        if not shut_down:
            pool.shutdown()


@requires_warm_start
def test_boot_break_found_by_shutdown_counts_as_warm_start(
        tmp_path, monkeypatch):
    """If shutdown stops warm start before warm start sees that the pool
    broke, the break still counts as "warm_start", not "serving"."""
    pool = 'shutdown-boot-break-test'
    warm_before = _pool_broken(pool, 'warm_start')
    serving_before = _pool_broken(pool, 'serving')
    marker = str(tmp_path / 'first')
    executor = PoolExecutor(max_workers=2,
                            warm_start=True,
                            name=pool,
                            initializer=first_fast_rest_slow,
                            initargs=(marker, 30))
    try:
        assert _wait_until(lambda: executor.drain_start_signals(
        ) >= 0 and executor._ready_count == 1 and len(executor._processes) == 2)
        # Make warm start's next wait long, and wait until it is in it, so it
        # cannot see the break before shutdown stops it.
        in_long_wait = threading.Event()
        stop_wait = executor._warm_start_stop.wait

        def wait(timeout=None):
            if timeout == 60:
                in_long_wait.set()
            return stop_wait(timeout)

        monkeypatch.setattr(executor._warm_start_stop, 'wait', wait)
        monkeypatch.setattr(requests_process, '_WARM_START_POLL_SECONDS', 60)
        assert in_long_wait.wait(30)
        with open(marker, encoding='utf-8') as f:
            ready_pid = int(f.read())
        starting_pid = (set(executor._processes) - {ready_pid}).pop()
        os.kill(starting_pid, signal.SIGKILL)
        assert _wait_until(lambda: executor._broken)
        assert executor._warm_start_end is None  # Warm start has not seen it.
    finally:
        executor.shutdown()
    assert executor._warm_start_end == 'stopped'
    assert _pool_broken(pool, 'warm_start') == warm_before + 1
    assert _pool_broken(pool, 'serving') == serving_before


@requires_warm_start
def test_burstable_executor_warm_start_applies_to_guaranteed_pool():
    """Warm start applies to the first guaranteed pool (burst workers are
    one-off and never start ahead of a task)."""
    executor = BurstableExecutor(garanteed_workers=2,
                                 burst_workers=1,
                                 warm_start=True,
                                 name='warm-guaranteed-test')
    try:
        assert executor._executor._warm_start_thread is not None
        assert _wait_until(lambda: len(executor._executor._processes) == 2)
        assert executor._executor._warm_start_done.wait(60)
        assert executor._burst_executor.name == 'warm-guaranteed-test-burst'
    finally:
        executor.shutdown()


# Tests for workers that exit to free memory. They pass the spawn context
# explicitly: planned exits need a pool that starts workers on demand.
_SPAWN = multiprocessing.get_context('spawn')
_GIB = 1024**3


def _pool(max_workers, **kwargs):
    return PoolExecutor(max_workers=max_workers, mp_context=_SPAWN, **kwargs)


def pid_when_released(started_dir, release_file):
    """Reports that it started, then runs until release_file exists."""
    open(os.path.join(started_dir, str(os.getpid())), 'w').close()
    while not os.path.exists(release_file):
        time.sleep(0.02)
    return os.getpid()


def pid_leaving_a_thread_behind():
    """Leaves a non-daemon thread running, which a normal exit waits for."""
    threading.Thread(target=time.sleep, args=(3600,), daemon=False).start()
    return os.getpid()


def _count_calls(monkeypatch, obj, name, only_thread=None):
    """Wraps obj.name to count its calls (from only_thread, if given)."""
    calls = {'count': 0}
    original = getattr(obj, name)

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        thread = threading.current_thread()
        if only_thread is None or thread is only_thread():
            calls['count'] += 1
        return result

    monkeypatch.setattr(obj, name, wrapper)
    return calls


def _manager_thread(executor):
    return lambda: executor._executor_manager_thread


@pytest.fixture
def memory_reading(monkeypatch):
    """Sets what the pool reads as the container's memory, in percent."""
    reading = {'percent': None}
    monkeypatch.setattr(requests_process, 'memory_used_percent',
                        lambda: reading['percent'])
    monkeypatch.setattr(requests_process, '_MEMORY_CHECK_SECONDS', 0.05)
    return reading


@requires_warm_start
def test_worker_above_max_rss_exits_after_its_task():
    """A worker above the RSS cap returns its result, then exits; the pool
    does not break and the next task gets a fresh worker."""
    executor = _pool(2, max_worker_rss_bytes=1)
    try:
        first = executor.submit(os.getpid).result(timeout=60)
        assert _wait_until(lambda: first not in executor._processes)
        second = executor.submit(os.getpid).result(timeout=60)
        assert second != first
        assert not executor._broken
    finally:
        executor.shutdown()


@requires_warm_start
def test_worker_below_max_rss_is_kept():
    executor = _pool(1, max_worker_rss_bytes=64 * _GIB)
    try:
        pids = {executor.submit(os.getpid).result(timeout=60) for _ in range(3)}
        assert len(pids) == 1
    finally:
        executor.shutdown()


@requires_warm_start
def test_worker_exiting_after_a_failed_task_still_reports_the_error():
    executor = _pool(1, max_worker_rss_bytes=1)
    try:
        with pytest.raises(ValueError, match='Task failed'):
            executor.submit(failing_task).result(timeout=60)
        assert executor.submit(none_task).result(timeout=60) is None
        assert not executor._broken
    finally:
        executor.shutdown()


@requires_warm_start
def test_exited_worker_is_replaced_only_when_a_task_needs_it():
    """With no task waiting, a worker that exited is not replaced; the next
    task starts one."""
    executor = _pool(2, max_worker_rss_bytes=1)
    # After a worker exits, the manager thread calls one of these to replace
    # it (3.11 and 3.12, or 3.13+).
    replace_name = ('_replace_dead_worker' if hasattr(
        concurrent.futures.ProcessPoolExecutor, '_replace_dead_worker') else
                    '_adjust_process_count')
    with pytest.MonkeyPatch.context() as mp:
        replaced = _count_calls(mp,
                                executor,
                                replace_name,
                                only_thread=_manager_thread(executor))
        try:
            executor.submit(none_task).result(timeout=60)
            assert _wait_until(lambda: replaced['count'] == 1)
            assert len(executor._processes) == 0
            assert executor.submit(dummy_task, 0).result(timeout=60)
        finally:
            executor.shutdown()


@requires_warm_start
def test_tasks_waiting_while_workers_exit_all_run():
    """Every worker exits after one task; queued tasks still all run.

    The stdlib's idle-worker count can include a worker that exited
    (cpython gh-115634), which would leave tasks with no worker.
    """
    executor = _pool(2, max_worker_rss_bytes=1)
    try:
        futures = [executor.submit(os.getpid) for _ in range(6)]
        pids = [f.result(timeout=120) for f in futures]
        assert len(set(pids)) == 6
        assert not executor._broken
    finally:
        executor.shutdown()


@requires_warm_start
def test_idle_workers_stop_under_memory_pressure_down_to_one(
        memory_reading, monkeypatch):
    memory_reading['percent'] = 50
    executor = _pool(3, warm_start=True, memory_high_percent=80)
    try:
        assert executor._warm_start_done.wait(60)
        assert len(executor._processes) == 3
        checks = _count_calls(monkeypatch, executor, '_memory_above')
        memory_reading['percent'] = 90
        assert _wait_until(lambda: len(executor._processes) == 1)
        seen = checks['count']
        assert _wait_until(lambda: checks['count'] >= seen + 3)
        # The last idle worker is kept, and it runs the next task.
        assert len(executor._processes) == 1
        (pid,) = executor._processes
        assert executor.submit(os.getpid).result(timeout=60) == pid
        assert not executor._broken
    finally:
        executor.shutdown()


@requires_warm_start
def test_busy_workers_are_not_stopped_under_memory_pressure(
        memory_reading, monkeypatch, tmp_path):
    memory_reading['percent'] = 90
    executor = _pool(2, memory_high_percent=80)
    started = tmp_path / 'started'
    started.mkdir()
    release = tmp_path / 'release'
    try:
        futures = [
            executor.submit(pid_when_released, str(started), str(release))
            for _ in range(2)
        ]
        assert _wait_until(lambda: len(os.listdir(started)) == 2)
        pids = set(executor._processes)
        checks = _count_calls(monkeypatch, executor, '_memory_above')
        assert _wait_until(lambda: checks['count'] >= 3)
        assert set(executor._processes) == pids
        # No task was queued to stop one of them.
        assert len(executor._pending_work_items) == 2
        release.touch()
        assert {f.result(timeout=60) for f in futures} == pids
    finally:
        release.touch()
        executor.shutdown()


@requires_warm_start
def test_warm_start_stops_below_the_memory_high_mark(memory_reading):
    memory_reading['percent'] = 75  # Above the warm-start mark, 80 - 10.
    executor = _pool(3, warm_start=True, memory_high_percent=80)
    try:
        assert _wait_until(lambda: executor._warm_start_end == 'memory')
        assert len(executor._processes) == 0
        assert executor.submit(dummy_task, 0).result(timeout=60)
        assert len(executor._processes) == 1
    finally:
        executor.shutdown()


@requires_warm_start
def test_warm_start_memory_stop_waits_for_starting_workers(
        tmp_path, memory_reading):
    """Memory above the mark stops new worker starts, but warm start ends only
    once the workers already starting are ready, so that a start failure
    among them still counts as one."""
    gate_dir = str(tmp_path)
    cap = requests_process._WARM_START_MAX_STARTING
    executor = _pool(cap + 2,
                     warm_start=True,
                     memory_high_percent=80,
                     initializer=gated_start,
                     initargs=(gate_dir, 60))
    try:
        assert _wait_until(lambda: len(_gated_pids(gate_dir, 'started')) == cap)
        memory_reading['percent'] = 75  # Above the warm-start mark, 80 - 10.
        assert not _wait_until(lambda: len(executor._processes) > cap,
                               timeout=0.5)
        assert executor._warm_start_end is None
        for pid in _gated_pids(gate_dir, 'started'):
            open(os.path.join(gate_dir, f'go.{pid}'), 'w',
                 encoding='utf-8').close()
        assert _wait_until(lambda: executor._warm_start_end == 'memory')
        assert len(executor._processes) == cap
    finally:
        executor.shutdown()


def test_memory_recycling_off_with_fork():
    """Planned exits need a pool that starts workers on demand."""
    executor = PoolExecutor(max_workers=1,
                            max_worker_rss_bytes=1,
                            memory_high_percent=80,
                            mp_context=multiprocessing.get_context('fork'))
    try:
        assert not executor._memory_managed
        assert executor._memory_check_thread is None
    finally:
        executor.shutdown()


def test_memory_used_percent_reads_the_container(monkeypatch):
    monkeypatch.setattr(requests_process, '_memory_reading',
                        (float('-inf'), None))
    monkeypatch.setattr(requests_process, '_server_memory_bytes',
                        lambda: 8 * _GIB)
    read = unittest.mock.Mock(return_value=2 * _GIB)
    monkeypatch.setattr(requests_process.container_memory,
                        'read_unreclaimable_bytes', read)
    assert requests_process.memory_used_percent() == 25
    read.return_value = 6 * _GIB
    # Reused within a second.
    assert requests_process.memory_used_percent() == 25
    assert read.call_count == 1
    monkeypatch.setattr(requests_process, '_memory_reading',
                        (float('-inf'), None))
    read.return_value = None  # Not in a cgroup v2 container.
    assert requests_process.memory_used_percent() is None


class _CountingFuture(Future):
    """A future that counts how often done() was checked."""

    def __init__(self):
        super().__init__()
        self.checks = 0

    def done(self):
        self.checks += 1
        return super().done()


@requires_warm_start
def test_memory_check_stops_one_worker_at_a_time(memory_reading, monkeypatch):
    """The next idle worker is stopped only after the previous one exited,
    and stopping one is not counted as a running task."""
    memory_reading['percent'] = 90
    executor = _pool(3, memory_high_percent=80)
    pending = _CountingFuture()
    submit = unittest.mock.Mock(return_value=pending)
    try:
        # The memory check submits through the stdlib's submit, not
        # PoolExecutor.submit, which counts running tasks.
        monkeypatch.setattr(concurrent.futures.ProcessPoolExecutor, 'submit',
                            submit)
        with executor._shutdown_lock:
            # Three idle workers, as far as the memory check can tell.
            executor._processes.update({-1: None, -2: None, -3: None})
        assert _wait_until(lambda: submit.call_count == 1)
        assert _wait_until(lambda: pending.checks >= 3)
        assert submit.call_count == 1
        assert executor.running.get() == 0
        assert executor.has_idle_workers()
        pending.set_result(None)
        assert _wait_until(lambda: submit.call_count == 2)
        assert submit.call_args.args == (requests_process._retire_worker,)
    finally:
        executor._memory_check_stop.set()
        executor._memory_check_thread.join(5)
        with executor._shutdown_lock:
            executor._processes.clear()
        executor.shutdown()


@requires_warm_start
def test_failed_worker_start_after_an_exit_is_retried(monkeypatch):
    """A worker that fails to start when another exits does not stop the
    pool's manager thread; the start is retried and waiting tasks run."""
    monkeypatch.setattr(requests_process, '_SPAWN_RETRY_SECONDS', 0.1)
    executor = _pool(1, max_worker_rss_bytes=1)
    original = executor._spawn_process
    failures = {'count': 0}

    def spawn_failing_once_in_manager():
        manager = executor._executor_manager_thread
        if (threading.current_thread() is manager and failures['count'] == 0):
            failures['count'] += 1
            raise OSError('Too many open files')
        original()

    monkeypatch.setattr(executor, '_spawn_process',
                        spawn_failing_once_in_manager)
    try:
        futures = [executor.submit(os.getpid) for _ in range(2)]
        pids = [f.result(timeout=60) for f in futures]
        assert failures['count'] == 1
        assert pids[0] != pids[1]
        assert not executor._broken
        assert executor._executor_manager_thread.is_alive()
    finally:
        executor.shutdown()


@requires_warm_start
def test_worker_exiting_for_memory_does_not_wait_for_its_threads():
    """A worker that exits on purpose does not wait for threads its task left
    running, which would block the pool's manager thread."""
    executor = _pool(1, max_worker_rss_bytes=1)
    try:
        first = executor.submit(pid_leaving_a_thread_behind).result(timeout=60)
        # The manager thread handles this result only after the first worker
        # ended.
        assert executor.submit(os.getpid).result(timeout=60) != first
        assert _wait_until(lambda: not psutil.pid_exists(first))
    finally:
        executor.shutdown()


def test_failed_submit_is_not_counted_as_running():
    executor = _pool(1)
    executor.shutdown()
    with pytest.raises(RuntimeError):
        executor.submit(none_task)
    assert executor.running.get() == 0


def test_rss_read_error_keeps_the_worker():
    proc = unittest.mock.Mock()
    proc.memory_info.side_effect = psutil.AccessDenied()
    assert requests_process._exit_reason(none_task, 1, None, 1, proc) is None


def test_memory_read_error_means_memory_is_not_watched(monkeypatch):
    monkeypatch.setattr(requests_process, '_memory_reading',
                        (float('-inf'), None))
    monkeypatch.setattr(requests_process.container_memory,
                        'read_unreclaimable_bytes', lambda: 2 * _GIB)

    def invalid_limit():
        raise ValueError('invalid memory limit')

    monkeypatch.setattr(requests_process, '_server_memory_bytes', invalid_limit)
    assert requests_process.memory_used_percent() is None


@requires_warm_start
def test_memory_check_keeps_stopping_workers_until_memory_is_well_below(
        memory_reading):
    """Once memory went above the mark, idle workers keep stopping until it is
    5 points below the mark, the same as for taking requests."""
    memory_reading['percent'] = 50
    executor = _pool(3, warm_start=True, memory_high_percent=80)
    try:
        assert executor._warm_start_done.wait(60)
        memory_reading['percent'] = 82
        assert _wait_until(lambda: len(executor._processes) == 2)
        memory_reading['percent'] = 78  # Below the mark, not by 5 points.
        assert _wait_until(lambda: len(executor._processes) == 1)
    finally:
        executor.shutdown()


@requires_warm_start
def test_shutdown_cancels_a_pending_worker_start(monkeypatch):
    monkeypatch.setattr(requests_process, '_SPAWN_RETRY_SECONDS', 30)
    executor = _pool(1, max_worker_rss_bytes=1)
    with executor._shutdown_lock:
        executor._schedule_spawn_retry()
    retry = executor._spawn_retry
    executor.shutdown()
    assert executor._stopping
    retry.join(5)
    assert not retry.is_alive()


def test_worker_start_retries_back_off(monkeypatch):
    monkeypatch.setattr(requests_process, '_SPAWN_RETRY_SECONDS', 5)
    monkeypatch.setattr(requests_process, '_SPAWN_RETRY_MAX_SECONDS', 15)
    executor = _pool(1)
    timers = []

    class _Timer:

        def __init__(self, seconds, _):
            timers.append(seconds)
            self.daemon = False

        def start(self):
            pass

        def is_alive(self):
            return False

        def cancel(self):
            pass

    monkeypatch.setattr(requests_process.threading, 'Timer', _Timer)
    try:
        for _ in range(4):
            executor._schedule_spawn_retry()
        assert timers == [5, 10, 15, 15]
    finally:
        executor.shutdown()
