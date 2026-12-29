"""Unit tests for sky.server.memory_breakdown."""
import ctypes
import os
import sys
import sysconfig
import types
from unittest import mock

import pytest

from sky.server import memory_breakdown as mb

MiB = 1024 * 1024

# /proc/self/status of a python3.13 process (Linux 6.8).
PROC_STATUS = """\
Name:	python3.13
Umask:	0002
State:	R (running)
Tgid:	2813967
Ngid:	0
Pid:	2813967
PPid:	2813960
TracerPid:	0
Uid:	1000	1000	1000	1000
Gid:	1000	1000	1000	1000
FDSize:	64
Groups:	100 1000
NStgid:	2813967
NSpid:	2813967
NSpgid:	2813967
NSsid:	2813960
Kthread:	0
VmPeak:	   36652 kB
VmSize:	   35624 kB
VmLck:	       0 kB
VmPin:	       0 kB
VmHWM:	   10692 kB
VmRSS:	   10692 kB
RssAnon:	    2960 kB
RssFile:	    7732 kB
RssShmem:	       0 kB
VmData:	    4592 kB
VmStk:	     152 kB
VmExe:	   23444 kB
VmLib:	       0 kB
VmPTE:	      96 kB
VmSwap:	       0 kB
HugetlbPages:	       0 kB
CoreDumping:	0
THP_enabled:	1
untag_mask:	0xffffffffffffffff
Threads:	1
SigQ:	1/257032
SigPnd:	0000000000000000
ShdPnd:	0000000000000000
SigBlk:	0000000000000000
SigIgn:	0000000001001000
SigCgt:	0000000000000002
CapInh:	0000000000000000
CapPrm:	0000000000000000
CapEff:	0000000000000000
CapBnd:	00000000a80425fb
CapAmb:	0000000000000000
NoNewPrivs:	0
Seccomp:	0
Seccomp_filters:	0
Speculation_Store_Bypass:	vulnerable
SpeculationIndirectBranch:	always enabled
Cpus_allowed:	ffff
Cpus_allowed_list:	0-15
Mems_allowed:	00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000000,00000001
Mems_allowed_list:	0
voluntary_ctxt_switches:	4
nonvoluntary_ctxt_switches:	0
x86_Thread_features:
x86_Thread_features_locked:
"""

# _PyObject_DebugMallocStats() output of CPython 3.13.15, captured through the
# sampler's own fmemopen() path.
PYMALLOC_STATS_3_13 = """\
Small block threshold = 512, in 32 size classes.

class   size   num pools   blocks in use  avail blocks
-----   ----   ---------   -------------  ------------
    0     16           1              83           938
    1     32           2             804           216
    2     48          13            4117           303
    3     64          27            6865            20
    4     80          23            4573           119
    5     96           4             630            50
    6    112           3             386            49
    7    128           4             455            53
    8    144           2             134            92
    9    160          10             999            21
   10    176           1              91             1
   11    192           1              60            25
   12    208           4             290            22
   13    224           4             207            81
   14    240           2             122            14
   15    256           3             145            44
   16    272           2             106            14
   17    288           2              91            21
   18    304           1              52             1
   19    320           2              76            26
   20    336           2              55            41
   21    352           2              59            33
   22    368           1              41             3
   23    384           1              30            12
   24    400           4             154             6
   25    416           1              23            16
   26    432           1              22            15
   27    448           1              15            21
   28    464           1              23            12
   29    480           1              24            10
   30    496           1              17            15
   31    512           1              25             6

# arenas allocated total           =                    3
# arenas reclaimed                 =                    0
# arenas highwater mark            =                    3
# arenas allocated current         =                    3
3 arenas * 1048576 bytes/arena     =            3,145,728

# bytes in allocated blocks        =            1,863,424
# bytes in available blocks        =              218,672
63 unused pools * 16384 bytes      =            1,032,192
# bytes lost to pool headers       =                6,144
# bytes lost to quantization       =                8,912
# bytes lost to arena alignment    =               16,384
Total                              =            3,145,728

arena map counts
# arena map mid nodes              =                    1
# arena map bot nodes              =                    1

# bytes lost to arena map root     =              262,144
# bytes lost to arena map mid      =              262,144
# bytes lost to arena map bot      =              131,072
Total                              =              655,360
"""

# The summary part of the same output on CPython 3.10.21.
PYMALLOC_STATS_3_10_SUMMARY = """\
# arenas allocated total           =                    2
# arenas reclaimed                 =                    0
# arenas highwater mark            =                    2
# arenas allocated current         =                    2
2 arenas * 1048576 bytes/arena     =            2,097,152

# bytes in allocated blocks        =            1,595,920
# bytes in available blocks        =              306,272
9 unused pools * 16384 bytes       =              147,456
# bytes lost to pool headers       =                5,616
# bytes lost to quantization       =                9,120
# bytes lost to arena alignment    =               32,768
Total                              =            2,097,152

arena map counts
# arena map mid nodes              =                    1
# arena map bot nodes              =                    1

# bytes lost to arena map root     =                8,192
# bytes lost to arena map mid      =                8,192
# bytes lost to arena map bot      =                2,048
Total                              =               18,432
"""

# The same call in a free-threaded CPython 3.13 build, which uses mimalloc.
MIMALLOC_STATS_3_13T = """\
Small block threshold = 16384, in 73 size classes.
Medium block threshold = 131072
Large object max size = 16777216
    Allocated Blocks: 0
    Allocated Bytes: 0
    Allocated Bytes w/ Overhead: 0
    Bytes Reserved: 0
    Bytes Committed: 0
"""

# ── parsers ─────────────────────────────────────────────────────────


def test_parse_proc_status_reads_the_rss_split_in_bytes():
    assert mb.parse_proc_status(PROC_STATUS) == {
        mb.KIND_RSS_ANON: 2960 * 1024,
        mb.KIND_RSS_FILE: 7732 * 1024,
        mb.KIND_RSS_SHMEM: 0,
    }


def test_parse_proc_status_kinds_add_up_to_vmrss():
    values = mb.parse_proc_status(PROC_STATUS)
    assert sum(values.values()) == 10692 * 1024  # VmRSS


def test_parse_proc_status_skips_missing_and_malformed_fields():
    text = 'VmRSS:\t   10692 kB\nRssAnon:\t garbage kB\nRssFile:\t    7732 kB\n'
    assert mb.parse_proc_status(text) == {mb.KIND_RSS_FILE: 7732 * 1024}
    assert not mb.parse_proc_status('')


def test_parse_pymalloc_stats_3_13():
    assert mb.parse_pymalloc_stats(PYMALLOC_STATS_3_13) == {
        mb.KIND_PYMALLOC_ARENA: 3_145_728,
        mb.KIND_PYMALLOC_BLOCK: 1_863_424,
    }


def test_parse_pymalloc_stats_3_10():
    assert mb.parse_pymalloc_stats(PYMALLOC_STATS_3_10_SUMMARY) == {
        mb.KIND_PYMALLOC_ARENA: 2_097_152,
        mb.KIND_PYMALLOC_BLOCK: 1_595_920,
    }


def test_parse_pymalloc_stats_skips_missing_values():
    # Free-threaded builds print mimalloc statistics; PYTHONMALLOC=malloc
    # prints nothing.
    assert not mb.parse_pymalloc_stats(MIMALLOC_STATS_3_13T)
    assert not mb.parse_pymalloc_stats('')
    arena_line_only = '\n'.join(line for line in PYMALLOC_STATS_3_13.split('\n')
                                if 'allocated blocks' not in line)
    assert mb.parse_pymalloc_stats(arena_line_only) == {
        mb.KIND_PYMALLOC_ARENA: 3_145_728
    }


# ── allocator selection ─────────────────────────────────────────────

_MALLCTL = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
                            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t)


def _fake_mallctl(stats, calls, fail=()):
    """A C-callable stand-in for jemalloc's mallctl()."""

    def mallctl(name, oldp, oldlenp, newp, newlen):
        del oldlenp, newlen
        calls.append(name)
        if name in fail:
            return 2  # ENOENT
        if name == b'epoch':
            assert newp, 'the epoch must be written to refresh the stats'
            return 0
        ctypes.c_size_t.from_address(oldp).value = stats[name]
        return 0

    return _MALLCTL(mallctl)


def _fake_mallinfo2(**fields):

    def mallinfo2():
        return types.SimpleNamespace(**fields)

    return mallinfo2


def test_jemalloc_is_used_when_mallctl_resolves():
    calls = []
    process = types.SimpleNamespace(
        mallctl=_fake_mallctl(
            {
                b'stats.allocated': 300 * MiB,
                b'stats.metadata': 20 * MiB,
                b'stats.resident': 420 * MiB
            }, calls),
        # Still resolvable with jemalloc preloaded; must not be used.
        mallinfo2=mock.Mock(side_effect=AssertionError('glibc called')))
    allocator, read = mb.detect_allocator(process)
    assert allocator == mb.ALLOCATOR_JEMALLOC
    # jemalloc's metadata is not freed memory.
    assert read() == {
        mb.KIND_MALLOC_ALLOCATED: 300 * MiB,
        mb.KIND_MALLOC_FREE: 100 * MiB,
    }
    assert calls[0] == b'epoch'
    process.mallinfo2.assert_not_called()


def test_glibc_mallinfo2_without_jemalloc():
    process = types.SimpleNamespace(mallinfo2=_fake_mallinfo2(
        uordblks=200 * MiB, hblkhd=40 * MiB, fordblks=90 * MiB))
    allocator, read = mb.detect_allocator(process)
    assert allocator == mb.ALLOCATOR_GLIBC
    assert read() == {
        mb.KIND_MALLOC_ALLOCATED: 240 * MiB,
        mb.KIND_MALLOC_FREE: 90 * MiB,
    }


@pytest.mark.parametrize('symbol', ['tc_malloc', 'mi_malloc'])
def test_other_allocator_is_not_read_as_glibc(symbol):
    process = types.SimpleNamespace(mallinfo2=mock.Mock(
        side_effect=AssertionError('glibc called')))
    setattr(process, symbol, object())
    assert mb.detect_allocator(process) == (mb.ALLOCATOR_NONE, None)


def test_no_allocator_statistics():
    # musl, or glibc older than 2.33.
    assert mb.detect_allocator(types.SimpleNamespace()) == (mb.ALLOCATOR_NONE,
                                                            None)


# ── the sampler ─────────────────────────────────────────────────────


def _sampler_for(process):
    cdll = mock.Mock(return_value=process)
    return mb.MemoryBreakdownSampler(cdll=cdll), cdll


def test_sampler_detects_the_allocator_once(monkeypatch):
    monkeypatch.setattr(mb.sys, 'platform', 'linux')
    calls = []
    process = types.SimpleNamespace(mallctl=_fake_mallctl(
        {
            b'stats.allocated': 1,
            b'stats.metadata': 0,
            b'stats.resident': 3
        }, calls))
    sampler, cdll = _sampler_for(process)
    for _ in range(3):
        allocator, values = sampler.sample()
        assert allocator == mb.ALLOCATOR_JEMALLOC
        assert values[mb.KIND_MALLOC_FREE] == 2
    cdll.assert_called_once_with(None)
    assert calls.count(b'epoch') == 3


def test_sampler_leaves_out_kinds_it_cannot_read(monkeypatch):
    monkeypatch.setattr(mb.sys, 'platform', 'linux')
    process = types.SimpleNamespace(
        mallctl=_fake_mallctl({}, [], fail=(b'epoch',)))
    sampler, _ = _sampler_for(process)
    monkeypatch.setattr(mb, '_PROC_STATUS_PATH', '/nonexistent/status')
    allocator, values = sampler.sample()
    assert allocator == mb.ALLOCATOR_JEMALLOC
    assert not set(values) & {
        mb.KIND_MALLOC_ALLOCATED, mb.KIND_MALLOC_FREE, mb.KIND_RSS_ANON
    }


def test_sampler_survives_a_failing_symbol_lookup(monkeypatch):
    monkeypatch.setattr(mb.sys, 'platform', 'linux')
    sampler = mb.MemoryBreakdownSampler(cdll=mock.Mock(
        side_effect=OSError('no dlopen')))
    allocator, values = sampler.sample()
    assert allocator == mb.ALLOCATOR_NONE
    assert not set(values) & {mb.KIND_MALLOC_ALLOCATED, mb.KIND_PYMALLOC_ARENA}


def test_sampler_returns_none_off_linux(monkeypatch):
    monkeypatch.setattr(mb.sys, 'platform', 'darwin')
    sampler, cdll = _sampler_for(types.SimpleNamespace())
    assert sampler.sample() is None
    cdll.assert_not_called()


def _uses_pymalloc() -> bool:
    """Whether this interpreter allocates small objects with pymalloc.

    Not in a free-threaded build (mimalloc), nor with PYTHONMALLOC=malloc or
    malloc_debug.
    """
    return (bool(sysconfig.get_config_var('WITH_PYMALLOC')) and
            not sysconfig.get_config_var('Py_GIL_DISABLED') and
            os.environ.get('PYTHONMALLOC') not in ('malloc', 'malloc_debug'))


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux only')
def test_real_sample_reads_this_process_without_touching_stderr(capfd):
    """The pymalloc statistics go to a private buffer: nothing reaches file
    descriptor 2, which request workers redirect to a request's log file."""
    _, values = mb.MemoryBreakdownSampler().sample()
    assert capfd.readouterr().err == ''
    assert values[mb.KIND_RSS_ANON] > 0
    assert values[mb.KIND_RSS_FILE] > 0
    if not _uses_pymalloc():
        return
    # The pymalloc kinds are parsed from the text that a private CPython
    # function prints. If a new CPython changes that text, this fails instead
    # of letting the kinds disappear from the metric.
    assert mb.KIND_PYMALLOC_ARENA in values, (
        'pymalloc statistics not parsed: did the output of '
        '_PyObject_DebugMallocStats change?')
    assert mb.KIND_PYMALLOC_BLOCK in values
    assert 0 < values[mb.KIND_PYMALLOC_BLOCK] <= values[mb.KIND_PYMALLOC_ARENA]
