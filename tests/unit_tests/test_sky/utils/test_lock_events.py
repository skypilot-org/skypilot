"""Unit tests for sky.utils.lock_events."""
from unittest import mock

import filelock

from sky.utils import lock_events


def test_file_lock_decorator_makes_a_lock_per_call(tmp_path):
    """filelock refuses a lock object that a forked process inherited."""
    path = tmp_path / 'test.lock'

    @lock_events.FileLockEvent(path, timeout=5)
    def is_free():
        other = filelock.FileLock(path, timeout=0)
        try:
            with other:
                return True
        except filelock.Timeout:
            return False

    with mock.patch.object(lock_events.filelock,
                           'FileLock',
                           wraps=filelock.FileLock) as make_lock:
        assert not is_free()
        assert not is_free()
    assert make_lock.call_args_list.count(mock.call(path, 5)) == 2
    with filelock.FileLock(path, timeout=0):
        pass


def test_distributed_lock_decorator_makes_a_lock_per_call():
    with mock.patch.object(lock_events.locks, 'get_lock') as get_lock:

        @lock_events.DistributedLockEvent('test', timeout=5)
        def decorated():
            return 'result'

        get_lock.reset_mock()
        assert decorated() == 'result'
        assert decorated() == 'result'
        assert get_lock.call_args_list == [mock.call('test', 5)] * 2
