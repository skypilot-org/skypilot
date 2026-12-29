"""Unit tests for sky.metrics.value_lock."""
import os
import subprocess
import sys
import threading
import time
import types
from unittest import mock

from prometheus_client import multiprocess
from prometheus_client import values as prom_values
import prometheus_client as prom
import pytest

from sky.metrics import value_lock

_THREADS = 8


def _shared_lock(value_class):
    """The lock that all values of a multiprocess value class share."""
    inc = value_class.inc
    return inc.__closure__[inc.__code__.co_freevars.index('lock')].cell_contents


def _another_thread_can_take(lock) -> bool:
    """Whether the lock behind the _SpinLocks is free. `lock` is that lock."""
    taken = []

    def take():
        if lock.acquire(blocking=False):
            lock.release()
            taken.append(True)

    thread = threading.Thread(target=take)
    thread.start()
    thread.join()
    return bool(taken)


def _run_in_threads(target):
    threads = [threading.Thread(target=target) for _ in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


@pytest.fixture
def multiprocess_values(tmp_path, monkeypatch):
    """Real multiprocess values, with the lock prometheus_client gives them."""
    monkeypatch.setenv('PROMETHEUS_MULTIPROC_DIR', str(tmp_path))
    value_class = prom_values.MultiProcessValue()
    monkeypatch.setattr(prom_values, 'ValueClass', value_class)
    return value_class


def test_spin_lock_excludes_while_waiters_retry():
    """Each thread gives up the GIL between its read and its write, so the
    other threads find the lock held and retry. No update may be lost."""
    lock = value_lock._SpinLock()  # pylint: disable=protected-access
    rounds = 200
    total = [0]

    def add():
        for _ in range(rounds):
            with lock:
                seen = total[0]
                time.sleep(0)
                total[0] = seen + 1

    _run_in_threads(add)
    assert total[0] == _THREADS * rounds


def test_spin_lock_is_released_when_the_body_raises():
    # pylint: disable=protected-access
    with pytest.raises(RuntimeError):
        with value_lock._SpinLock():
            assert not _another_thread_can_take(value_lock._LOCK)
            raise RuntimeError('boom')
    assert _another_thread_can_take(value_lock._LOCK)


def test_spin_lock_is_released_when_entering_is_interrupted_after_the_take(
        monkeypatch):
    """A signal handler can raise in __enter__ right after the lock is taken,
    and `with` does not call __exit__ then."""
    # pylint: disable=protected-access
    lock = value_lock._LOCK

    class _InterruptedAfterTheTake:

        def acquire(self, blocking):
            assert lock.acquire(blocking=blocking)
            raise KeyboardInterrupt

        def release(self):
            lock.release()

    monkeypatch.setattr(value_lock, '_LOCK', _InterruptedAfterTheTake())
    with pytest.raises(KeyboardInterrupt):
        with value_lock._SpinLock():
            pass
    released = _another_thread_can_take(lock)
    if not released:
        # The lock is the process's: left held, it would hang the tests that
        # update metrics after this one.
        lock.release()
    assert released


def test_spin_lock_release_is_not_python():
    """No signal handler can run inside a C method, so none can raise between
    the end of a `with` body and the release."""
    # pylint: disable=protected-access
    assert isinstance(value_lock._SpinLock.__exit__, types.BuiltinMethodType)


# Updates one multiprocess counter in a loop. A timer raises KeyboardInterrupt
# in that loop at a random moment, which is what the SIGTERM handler of a
# request worker does when the request is cancelled. After every interrupt an
# update from another thread has to complete.
_INTERRUPTED_UPDATES = """
import os
import random
import signal
import threading

import prometheus_client as prom

import sky.metrics  # Installs the lock.

counter = prom.Counter('sky_test_value_lock_interrupted', 'Test.',
                       registry=None)


def handler(signum, frame):
    raise KeyboardInterrupt


signal.signal(signal.SIGALRM, handler)
interrupts = 0
for _ in range({rounds}):
    try:
        signal.setitimer(signal.ITIMER_REAL, random.uniform(2e-5, 3e-4))
        while True:
            counter.inc()
    except KeyboardInterrupt:
        interrupts += 1
    update = threading.Thread(target=counter.inc, daemon=True)
    update.start()
    update.join(5)
    if update.is_alive():
        print(f'held after interrupt {{interrupts}}', flush=True)
        os._exit(1)
print(f'interrupts={{interrupts}}')
"""


@pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason='Before Python 3.10 a signal handler can run between a `with` body '
    'and its __exit__, which leaves threading.Lock held as well.')
def test_a_signal_that_interrupts_an_update_leaves_the_lock_free(tmp_path):
    rounds = 2000
    env = dict(os.environ, PROMETHEUS_MULTIPROC_DIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, '-c',
         _INTERRUPTED_UPDATES.format(rounds=rounds)],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == f'interrupts={rounds}'


def test_install_replaces_the_lock_and_updates_still_land(
        tmp_path, multiprocess_values):
    assert not isinstance(_shared_lock(multiprocess_values),
                          value_lock._SpinLock)  # pylint: disable=protected-access

    value_lock.install()

    installed = _shared_lock(multiprocess_values)
    # pylint: disable=protected-access
    assert isinstance(installed, value_lock._SpinLock)
    counter = prom.Counter('sky_test_value_lock', 'Test.', registry=None)
    increments = 2000
    _run_in_threads(lambda: [counter.inc() for _ in range(increments)])
    registry = prom.CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
    assert (registry.get_sample_value('sky_test_value_lock_total') == _THREADS *
            increments)

    value_lock.install()
    assert _shared_lock(multiprocess_values) is installed


def test_install_does_nothing_outside_multiprocess_mode(monkeypatch):
    monkeypatch.setattr(prom_values, 'ValueClass', prom_values.MutexValue)
    with mock.patch.object(value_lock.logger, 'warning') as warning:
        value_lock.install()
    warning.assert_not_called()
    counter = prom.Counter('sky_test_value_lock_single', 'Test.', registry=None)
    counter.inc()
    # pylint: disable=protected-access
    assert counter._value.get() == 1


def test_install_warns_when_the_lock_is_not_where_it_expects(monkeypatch):

    class _ValuesWithoutTheSharedLock:
        _multiprocess = True

        def inc(self, amount):
            del amount

    monkeypatch.setattr(prom_values, 'ValueClass', _ValuesWithoutTheSharedLock)
    with mock.patch.object(value_lock.logger, 'warning') as warning:
        value_lock.install()
    warning.assert_called_once()
    assert 'does not keep its lock' in warning.call_args[0][0]


def test_importing_sky_metrics_installs_the_lock_in_multiprocess_mode(tmp_path):
    """A server process has PROMETHEUS_MULTIPROC_DIR set before it starts."""
    env = dict(os.environ, PROMETHEUS_MULTIPROC_DIR=str(tmp_path))
    program = ('import sky.metrics\n'
               'from prometheus_client import values\n'
               'inc = values.ValueClass.inc\n'
               'lock = inc.__closure__['
               'inc.__code__.co_freevars.index("lock")].cell_contents\n'
               'print(type(lock).__name__)\n')
    result = subprocess.run([sys.executable, '-c', program],
                            env=env,
                            capture_output=True,
                            text=True,
                            check=True)
    assert result.stdout.splitlines()[-1] == '_SpinLock'
