"""Bounds the disk a live log tail uses on the API server.

A log tail (``sky logs``, ``sky jobs logs``, ...) runs as a request: the tail
writes to the request's log file, and the HTTP response reads that file. The
file is deleted when the response ends, but a tail that follows a running job
can stay open for days, and until then the file is a second copy of the job's
whole log.

While such a response is open, this module keeps the file's disk use bounded:

- ``LiveTail.release`` frees the part of the file that the response has already
  sent. The file keeps its size and its offsets: the freed range becomes a
  hole, so neither the writer nor the reader has to know about it.
- ``wait_for_reader`` blocks the writer while the response is more than
  ``MAX_UNREAD_BYTES`` behind it, e.g. because the client reads slowly.

Both are best effort. On a platform or filesystem without hole punching the
file grows as it would without this module.
"""
import contextvars
import ctypes
import ctypes.util
import errno
import os
import pathlib
import sys
import threading
import time
from typing import BinaryIO, Callable, Dict, Optional

from sky import sky_logging

logger = sky_logging.init_logger(__name__)

# The tail's writer waits while the response has this much left to read.
MAX_UNREAD_BYTES = 1024**3
# Free the sent part in steps of this size. A log smaller than one step is
# never touched.
RELEASE_STEP_BYTES = 16 * 1024**2
# How often a waiting writer looks at the reader's progress.
_WAIT_INTERVAL_SECONDS = 0.1

# From linux/falloc.h.
_FALLOC_FL_KEEP_SIZE = 0x01
_FALLOC_FL_PUNCH_HOLE = 0x02

# Live tails by log path, for their writers. A tail and its response run in
# the same process, except for tails scheduled on an executor process, whose
# writer finds no entry here and never waits.
_live_tails: Dict[str, 'LiveTail'] = {}
_live_tails_lock = threading.Lock()

# The live tail of the response that runs in this context, for its reader.
# Any other reader of the same log, e.g. /api/stream, finds None: it must
# neither free the log nor make the writer wait for it.
_current: contextvars.ContextVar[Optional['LiveTail']] = contextvars.ContextVar(
    'sky_live_tail', default=None)


def _load_fallocate() -> Optional[Callable[..., int]]:
    if not sys.platform.startswith('linux'):
        return None
    try:
        libc = ctypes.CDLL(ctypes.util.find_library('c') or 'libc.so.6',
                           use_errno=True)
        fallocate = libc.fallocate64
    except (OSError, AttributeError):
        return None
    fallocate.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64
    ]
    fallocate.restype = ctypes.c_int
    return fallocate


_fallocate = _load_fallocate()


def _punch_hole(log_path: pathlib.Path, length: int) -> None:
    """Frees the blocks of the first ``length`` bytes of a file."""
    if _fallocate is None:
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP))
    fd = os.open(log_path, os.O_WRONLY)
    try:
        if _fallocate(fd, _FALLOC_FL_PUNCH_HOLE | _FALLOC_FL_KEEP_SIZE, 0,
                      length) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
    finally:
        os.close(fd)


class LiveTail:
    """The progress of one response through the log file of its tail."""

    def __init__(self, log_path: pathlib.Path) -> None:
        self._log_path = log_path
        # Bytes of the file the response has read, sent or not.
        self.read_bytes = 0
        self._released_bytes = 0
        self._can_release = True

    def should_release(self, sent_bytes: int) -> bool:
        return (self._can_release and
                sent_bytes - self._released_bytes >= RELEASE_STEP_BYTES)

    def release(self, sent_bytes: int) -> None:
        """Frees the first ``sent_bytes`` bytes of the log. Blocking."""
        try:
            _punch_hole(self._log_path, sent_bytes)
        except FileNotFoundError:
            # Deleted, e.g. by the requests GC: nothing is left to free.
            self._can_release = False
        except OSError as e:
            # Not supported here, and it will not be for the next step either.
            self._can_release = False
            logger.debug(f'Cannot free the sent part of {self._log_path}: {e}')
        else:
            self._released_bytes = sent_bytes


def start(log_path: pathlib.Path) -> None:
    """Makes the response in the current context a live tail."""
    tail = LiveTail(log_path)
    with _live_tails_lock:
        _live_tails[str(log_path)] = tail
    _current.set(tail)


def stop(log_path: pathlib.Path) -> None:
    """Ends a live tail. Its writer no longer waits."""
    with _live_tails_lock:
        _live_tails.pop(str(log_path), None)


def current() -> Optional[LiveTail]:
    return _current.get()


def stored_from(f: BinaryIO, offset: int = 0) -> int:
    """The first position at or after ``offset`` that was not freed.

    A freed part reads back as NUL bytes, and can be far larger than what the
    file takes on disk, so a reader must not read through it. Leaves the file
    at the returned position.
    """
    try:
        return f.seek(offset, os.SEEK_DATA)
    except (OSError, ValueError, AttributeError):
        # No data after offset (e.g. an empty file), or not supported here.
        return f.seek(offset)


def wait_for_reader(log_path: pathlib.Path, written_bytes: int,
                    is_canceled: Callable[[], bool]) -> None:
    """Blocks a tail's writer while its response is too far behind.

    Returns at once when ``log_path`` is not a live tail. Returns when the
    response catches up or ends, or when the tail is canceled.

    Args:
        log_path: The log the tail writes to.
        written_bytes: The size of the log.
        is_canceled: Whether the tail was canceled.
    """
    while not is_canceled():
        with _live_tails_lock:
            tail = _live_tails.get(str(log_path))
        if tail is None or written_bytes - tail.read_bytes <= MAX_UNREAD_BYTES:
            return
        time.sleep(_WAIT_INTERVAL_SECONDS)
