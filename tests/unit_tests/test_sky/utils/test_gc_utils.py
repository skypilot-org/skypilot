"""Unit tests for sky.utils.gc_utils."""
import gc
import threading

import pytest

from sky.utils import gc_utils

_WAIT_SECONDS = 10


@pytest.fixture(autouse=True)
def collection_enabled():
    """Starts each test with automatic collection on and restores it after."""
    was_enabled = gc.isenabled()
    gc.enable()
    yield
    if was_enabled:
        gc.enable()
    else:
        gc.disable()


def test_pause_turns_collection_off_and_back_on():
    with gc_utils.pause_collection():
        assert not gc.isenabled()
    assert gc.isenabled()


def test_nested_pauses_resume_when_the_outermost_exits():
    with gc_utils.pause_collection():
        with gc_utils.pause_collection():
            assert not gc.isenabled()
        assert not gc.isenabled()
    assert gc.isenabled()


def test_exception_resumes_collection():
    with pytest.raises(RuntimeError, match='listing failed'):
        with gc_utils.pause_collection():
            raise RuntimeError('listing failed')
    assert gc.isenabled()
    # The holder count was released too: a later pause still resumes.
    with gc_utils.pause_collection():
        assert not gc.isenabled()
    assert gc.isenabled()


def test_collection_already_off_stays_off():
    gc.disable()
    with gc_utils.pause_collection():
        with gc_utils.pause_collection():
            assert not gc.isenabled()
        assert not gc.isenabled()
    assert not gc.isenabled()
    # Once the owner turns collection back on, a later pause resumes it.
    gc.enable()
    with gc_utils.pause_collection():
        assert not gc.isenabled()
    assert gc.isenabled()


def test_overlapping_pauses_in_threads_resume_when_the_last_exits():
    """The first thread to pause exits while a second one is still paused."""
    first_paused = threading.Event()
    second_paused = threading.Event()
    first_resumed = threading.Event()
    seen = {}
    errors = []

    def first():
        try:
            with gc_utils.pause_collection():
                first_paused.set()
                assert second_paused.wait(_WAIT_SECONDS)
            seen['after_first_exit'] = gc.isenabled()
        except BaseException as e:  # pylint: disable=broad-except
            errors.append(e)
        finally:
            first_resumed.set()

    def second():
        try:
            assert first_paused.wait(_WAIT_SECONDS)
            with gc_utils.pause_collection():
                second_paused.set()
                assert first_resumed.wait(_WAIT_SECONDS)
                seen['inside_second'] = gc.isenabled()
        except BaseException as e:  # pylint: disable=broad-except
            errors.append(e)

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_WAIT_SECONDS)
        assert not thread.is_alive()
    assert not errors, errors
    assert seen == {'after_first_exit': False, 'inside_second': False}
    assert gc.isenabled()
