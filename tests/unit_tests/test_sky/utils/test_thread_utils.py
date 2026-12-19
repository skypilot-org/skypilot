"""Unit tests for sky.utils.thread_utils module."""

import threading

from sky.utils import thread_utils


def test_thread_safe_dict_basic_operations():
    """Test basic dict operations on ThreadSafeDict."""
    d: thread_utils.ThreadSafeDict[str, int] = thread_utils.ThreadSafeDict(a=1,
                                                                           b=2)"
    assert len(d) == 2
    assert 'a' in d
    assert d['a'] == 1
    assert d.get('b') == 2
    assert d.get('missing') is None
    assert d.get('missing', 99) == 99

    d['c'] = 3
    assert len(d) == 3
    assert set(d.items()) == {('a', 1), ('b', 2), ('c', 3)}
    assert set(d.values()) == {1, 2, 3}

    assert d.pop('b') == 2
    assert d.pop('b') is None
    del d['c']
    assert list(d.items()) == [('a', 1)]
    assert list(d.values()) == [1]


def test_thread_safe_dict_items_returns_snapshot():
    """Mutating the dict while iterating over items() must not raise."""
    d: thread_utils.ThreadSafeDict[int, str] = thread_utils.ThreadSafeDict({
        0: 'v0',
        1: 'v1',
        2: 'v2'
    })
    seen = []
    for k, v in d.items():
        seen.append((k, v))
        d[k + 10] = f'new_{k}'
        d.pop(k)
    assert seen == [(0, 'v0'), (1, 'v1'), (2, 'v2')]
    assert len(d) == 3


def test_thread_safe_dict_values_returns_snapshot():
    """Mutating the dict while iterating over values() must not raise."""
    d: thread_utils.ThreadSafeDict[int, str] = thread_utils.ThreadSafeDict({
        0: 'v0',
        1: 'v1',
        2: 'v2'
    })
    seen = []
    for idx, v in enumerate(d.values()):
        seen.append(v)
        d[idx + 10] = f'new_{idx}'
        d.pop(idx)
    assert seen == ['v0', 'v1', 'v2']
    assert len(d) == 3


def test_thread_safe_dict_concurrent_iteration_and_mutation():
    """Concurrent items()/values() iteration and mutation must be safe."""
    d: thread_utils.ThreadSafeDict[int, int] = thread_utils.ThreadSafeDict()
    errors = []
    stop_event = threading.Event()

    def writer() -> None:
        try:
            for i in range(500):
                d[i] = i
                if i >= 10:
                    d.pop(i - 10)
        except Exception as e:  # pylint: disable=broad-except
            errors.append(e)
        finally:
            stop_event.set()

    def reader() -> None:
        try:
            while not stop_event.is_set():
                for _k, _v in d.items():
                    pass
                for _v in d.values():
                    pass
        except Exception as e:  # pylint: disable=broad-except
            errors.append(e)

    writer_thread = threading.Thread(target=writer)
    reader_threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in reader_threads:
        t.start()
    writer_thread.start()
    writer_thread.join()
    for t in reader_threads:
        t.join()

    assert not errors, f'Unexpected errors during concurrent access: {errors}'

