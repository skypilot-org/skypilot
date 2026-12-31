"""Utilities for the Python garbage collector."""
import contextlib
import gc
import threading
from typing import Iterator

_lock = threading.Lock()
# Threads currently inside pause_collection().
_pause_holders = 0
# Whether the first holder turned automatic collection off, and so whether the
# last one to leave turns it back on.
_disabled_by_pause = False


@contextlib.contextmanager
def pause_collection() -> Iterator[None]:
    """Turns off automatic cyclic garbage collection for the duration.

    Automatic collection is triggered by allocation counts. Building a large
    number of objects that all stay referenced keeps triggering it: each full
    collection walks every live tracked object while holding the GIL, so it
    stops every thread in the process, takes longer as the live set grows,
    and frees nothing that is still referenced. Reference counting keeps
    freeing everything that is not part of a cycle while collection is off;
    cyclic garbage from any thread waits for the first collection after it.

    The collector switch is process-wide, so overlapping pauses in different
    threads share one: collection stays off until the last of them exits,
    including on an exception, and is turned back on only if it was on when
    the first of them entered.
    """
    global _pause_holders, _disabled_by_pause
    with _lock:
        if _pause_holders == 0:
            _disabled_by_pause = gc.isenabled()
            gc.disable()
        _pause_holders += 1
    try:
        yield
    finally:
        with _lock:
            _pause_holders -= 1
            if _pause_holders == 0 and _disabled_by_pause:
                _disabled_by_pause = False
                gc.enable()
