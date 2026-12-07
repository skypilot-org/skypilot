"""Where a process's resident memory goes.

When a request worker's RSS is well above a fresh worker's, the extra memory
can be loaded code, Python objects, C-extension buffers, or memory that was
freed but that the allocator did not return to the OS. RSS alone cannot tell
these apart. sample() splits it into these kinds, in bytes:

- rss_anon, rss_file, rss_shmem: RssAnon, RssFile and RssShmem from
  /proc/self/status. They add up to the process's RSS. rss_file is file-backed
  pages: loaded code (the interpreter, shared libraries, extension modules)
  and other mapped files. rss_anon is private memory: everything below, plus
  thread stacks, interpreter static data and other anonymous mappings.
  rss_shmem is shared memory (shm segments, shared anonymous mappings).
- pymalloc_arena: CPython's arenas for small objects (512 bytes or less)
  that are currently allocated. CPython maps arenas itself, outside malloc.
  Pools that were never used in an arena are not resident, so this is an
  upper bound on the arenas' share of rss_anon.
- pymalloc_block: bytes in pymalloc blocks allocated to live objects. The
  rest of pymalloc_arena is free blocks, empty pools and overhead.
- malloc_allocated: bytes in live malloc allocations: Python objects larger
  than 512 bytes, C-extension buffers, interpreter internals.
  jemalloc: stats.allocated. glibc: mallinfo2() uordblks + hblkhd, which
  includes chunk headers.
- malloc_free: memory that was freed but that the malloc allocator has not
  returned to the OS. jemalloc: stats.resident - stats.metadata -
  stats.allocated, that is the free parts of partially used pages plus
  dirty pages not purged yet. jemalloc's own metadata is left out: it counts
  all of it as resident, and with its default of 4 arenas per CPU much of it
  is never touched (measured on a 16-CPU host: 5.1 MiB counted, of which at
  least 2.5 MiB was not resident). glibc: mallinfo2() fordblks, the free
  chunks in the heap; glibc still counts chunks whose pages malloc_trim()
  already returned, so this is an upper bound.

Pages that were allocated but never written (for example by calloc from
fresh memory) are not resident, so the pymalloc and malloc kinds can exceed
their share of rss_anon.

The malloc kinds come from jemalloc's mallctl() when jemalloc is the process
allocator (for example preloaded with LD_PRELOAD), and from glibc's
mallinfo2() (glibc 2.33 and later) otherwise. The allocator is detected once
per process. Linux only: sample() returns None elsewhere.

Everything here is best effort. A kind that cannot be read is left out of
the result, and the reason is logged once at debug level. Nothing writes to
the process's stdout or stderr: the pymalloc statistics are printed into a
private memory buffer, not to file descriptor 2, which request workers
redirect to each request's log file.
"""
import ctypes
import re
import sys
import sysconfig
import threading
from typing import Any, Callable, Dict, Optional, Set, Tuple

from sky import sky_logging

logger = sky_logging.init_logger(__name__)

KIND_RSS_ANON = 'rss_anon'
KIND_RSS_FILE = 'rss_file'
KIND_RSS_SHMEM = 'rss_shmem'
KIND_PYMALLOC_ARENA = 'pymalloc_arena'
KIND_PYMALLOC_BLOCK = 'pymalloc_block'
KIND_MALLOC_ALLOCATED = 'malloc_allocated'
KIND_MALLOC_FREE = 'malloc_free'

ALLOCATOR_JEMALLOC = 'jemalloc'
ALLOCATOR_GLIBC = 'glibc'
# No supported allocator statistics: no malloc kinds are reported.
ALLOCATOR_NONE = 'none'

_PROC_STATUS_PATH = '/proc/self/status'
_PROC_STATUS_FIELDS = {
    'RssAnon': KIND_RSS_ANON,
    'RssFile': KIND_RSS_FILE,
    'RssShmem': KIND_RSS_SHMEM,
}

# Lines of CPython's pymalloc statistics (_PyObject_DebugMallocStats, also
# printed by sys._debugmallocstats()), the same in 3.10 to 3.14:
#   15 arenas * 1048576 bytes/arena    =           15,728,640
#   # bytes in allocated blocks        =           14,260,704
_PYMALLOC_ARENA_RE = re.compile(
    r'^\d+ arenas \* \d+ bytes/arena\s*=\s*([\d,]+)\s*$', re.MULTILINE)
_PYMALLOC_BLOCK_RE = re.compile(
    r'^# bytes in allocated blocks\s*=\s*([\d,]+)\s*$', re.MULTILINE)
# The pymalloc statistics are about 3 KB.
_PYMALLOC_STATS_BUFFER_BYTES = 64 * 1024

# Symbols of allocators that replace malloc but have no statistics reader
# here. With one of them loaded, glibc's mallinfo2() would describe glibc's
# own, unused heap.
_OTHER_ALLOCATOR_SYMBOLS = ('tc_malloc', 'mi_malloc')

_MALLCTL_ARGTYPES = [
    ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_size_t
]


class _Mallinfo2(ctypes.Structure):
    """glibc's struct mallinfo2."""
    _fields_ = [(name, ctypes.c_size_t) for name in (
        'arena',
        'ordblks',
        'smblks',
        'hblks',
        'hblkhd',
        'usmblks',
        'fsmblks',
        'uordblks',
        'fordblks',
        'keepcost',
    )]


def parse_proc_status(text: str) -> Dict[str, int]:
    """The rss_* kinds, in bytes, from the text of /proc/<pid>/status."""
    result = {}
    for line in text.splitlines():
        key, sep, value = line.partition(':')
        kind = _PROC_STATUS_FIELDS.get(key)
        if kind is None or not sep:
            continue
        parts = value.split()
        if len(parts) == 2 and parts[1] == 'kB' and parts[0].isdigit():
            result[kind] = int(parts[0]) * 1024
    return result


def parse_pymalloc_stats(text: str) -> Dict[str, int]:
    """The pymalloc_* kinds, in bytes, from CPython's pymalloc statistics.

    A value whose line is missing is left out.
    """
    result = {}
    for kind, pattern in ((KIND_PYMALLOC_ARENA, _PYMALLOC_ARENA_RE),
                          (KIND_PYMALLOC_BLOCK, _PYMALLOC_BLOCK_RE)):
        match = pattern.search(text)
        if match is not None:
            result[kind] = int(match.group(1).replace(',', ''))
    return result


def _jemalloc_reader(mallctl: Any) -> Callable[[], Dict[str, int]]:
    mallctl.argtypes = _MALLCTL_ARGTYPES
    mallctl.restype = ctypes.c_int

    def read_size(name: bytes) -> int:
        value = ctypes.c_size_t(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        rc = mallctl(name, ctypes.byref(value), ctypes.byref(size), None, 0)
        if rc != 0:
            raise OSError(rc, f'mallctl({name.decode()}) failed')
        return value.value

    def read() -> Dict[str, int]:
        # jemalloc refreshes its statistics only when the epoch is written.
        epoch = ctypes.c_uint64(1)
        size = ctypes.c_size_t(ctypes.sizeof(epoch))
        rc = mallctl(b'epoch', ctypes.byref(epoch), ctypes.byref(size),
                     ctypes.byref(epoch), size)
        if rc != 0:
            raise OSError(rc, 'mallctl(epoch) failed')
        allocated = read_size(b'stats.allocated')
        metadata = read_size(b'stats.metadata')
        resident = read_size(b'stats.resident')
        return {
            KIND_MALLOC_ALLOCATED: allocated,
            KIND_MALLOC_FREE: max(resident - metadata - allocated, 0),
        }

    return read


def _glibc_reader(mallinfo2: Any) -> Callable[[], Dict[str, int]]:
    mallinfo2.argtypes = []
    mallinfo2.restype = _Mallinfo2

    def read() -> Dict[str, int]:
        info = mallinfo2()
        return {
            KIND_MALLOC_ALLOCATED: info.uordblks + info.hblkhd,
            KIND_MALLOC_FREE: info.fordblks,
        }

    return read


def detect_allocator(
        process: Any) -> Tuple[str, Optional[Callable[[], Dict[str, int]]]]:
    """The process allocator's name and a reader of its malloc kinds.

    `process` is the process's global symbol namespace, ctypes.CDLL(None).
    jemalloc is checked first: with it preloaded, glibc's mallinfo2() still
    resolves but describes glibc's own, unused heap.
    """
    mallctl = getattr(process, 'mallctl', None)
    if mallctl is not None:
        return ALLOCATOR_JEMALLOC, _jemalloc_reader(mallctl)
    if any(
            getattr(process, symbol, None) is not None
            for symbol in _OTHER_ALLOCATOR_SYMBOLS):
        return ALLOCATOR_NONE, None
    mallinfo2 = getattr(process, 'mallinfo2', None)
    if mallinfo2 is not None:
        return ALLOCATOR_GLIBC, _glibc_reader(mallinfo2)
    return ALLOCATOR_NONE, None


def _pymalloc_stats_reader(process: Any) -> Optional[Callable[[], str]]:
    """A function that returns CPython's pymalloc statistics as text.

    None when they cannot be read: in a free-threaded build, which uses
    mimalloc instead of pymalloc, or when the interpreter does not export
    _PyObject_DebugMallocStats.
    """
    if sysconfig.get_config_var('Py_GIL_DISABLED'):
        return None
    # ctypes.pythonapi holds the GIL during the call, which pymalloc needs.
    print_stats = getattr(ctypes.pythonapi, '_PyObject_DebugMallocStats', None)
    fmemopen = getattr(process, 'fmemopen', None)
    fclose = getattr(process, 'fclose', None)
    if print_stats is None or fmemopen is None or fclose is None:
        return None
    print_stats.argtypes = [ctypes.c_void_p]
    print_stats.restype = ctypes.c_int
    fmemopen.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p]
    fmemopen.restype = ctypes.c_void_p
    fclose.argtypes = [ctypes.c_void_p]
    fclose.restype = ctypes.c_int

    def read() -> str:
        buffer = ctypes.create_string_buffer(_PYMALLOC_STATS_BUFFER_BYTES)
        stream = fmemopen(buffer, len(buffer), b'w')
        if not stream:
            raise OSError('fmemopen failed')
        try:
            # Returns 0, printing nothing, when pymalloc is not in use
            # (PYTHONMALLOC=malloc).
            print_stats(stream)
        finally:
            fclose(stream)
        return buffer.value.decode('utf-8', errors='replace')

    return read


class MemoryBreakdownSampler:
    """Samples this process's memory breakdown. Safe to call from any thread.

    The allocator and the symbols it uses are looked up on the first sample,
    once per process.
    """

    def __init__(self, cdll: Callable[[Optional[str]], Any] = ctypes.CDLL):
        self._cdll = cdll
        self._lock = threading.Lock()
        self._initialized = False
        self._allocator = ALLOCATOR_NONE
        self._malloc_reader: Optional[Callable[[], Dict[str, int]]] = None
        self._pymalloc_reader: Optional[Callable[[], str]] = None
        self._logged: Set[str] = set()

    def _log_once(self, key: str, message: str) -> None:
        if key in self._logged:
            return
        self._logged.add(key)
        logger.debug(message)

    def _initialize(self) -> None:
        self._initialized = True
        try:
            process = self._cdll(None)
        except Exception as e:  # pylint: disable=broad-except
            self._log_once('init', f'Memory breakdown: no symbol lookup: {e}')
            return
        try:
            self._allocator, self._malloc_reader = detect_allocator(process)
        except Exception as e:  # pylint: disable=broad-except
            self._log_once('allocator',
                           f'Memory breakdown: allocator detection: {e}')
        try:
            self._pymalloc_reader = _pymalloc_stats_reader(process)
        except Exception as e:  # pylint: disable=broad-except
            self._log_once('pymalloc_init',
                           f'Memory breakdown: pymalloc statistics: {e}')

    def sample(self) -> Optional[Tuple[str, Dict[str, int]]]:
        """Returns (allocator, {kind: bytes}), or None off Linux.

        Kinds that could not be read are left out.
        """
        if not sys.platform.startswith('linux'):
            return None
        with self._lock:
            if not self._initialized:
                self._initialize()
            values: Dict[str, int] = {}
            try:
                with open(_PROC_STATUS_PATH, 'r', encoding='utf-8') as f:
                    values.update(parse_proc_status(f.read()))
            except Exception as e:  # pylint: disable=broad-except
                self._log_once('rss', f'Memory breakdown: {e}')
            if self._pymalloc_reader is not None:
                try:
                    values.update(parse_pymalloc_stats(self._pymalloc_reader()))
                except Exception as e:  # pylint: disable=broad-except
                    self._log_once('pymalloc', f'Memory breakdown: {e}')
            if self._malloc_reader is not None:
                try:
                    values.update(self._malloc_reader())
                except Exception as e:  # pylint: disable=broad-except
                    self._log_once('malloc', f'Memory breakdown: {e}')
            return self._allocator, values


SAMPLER = MemoryBreakdownSampler()
