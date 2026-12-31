"""Unit tests for sky.skylet.log_lib.tail_lines_from_end.

The seek-based tail reader is a hot path: it powers every dashboard
/jobs/logs request and is exercised at multi-GB log sizes by customers.
These tests pin the behavior against the reference deque-based reader
that was used pre-optimization, so any future regression that changes
which lines are returned is caught at unit-test time instead of on a
live customer log.
"""
# pylint: disable=redefined-outer-name
import collections
import os
import random
import tempfile

import pytest

from sky.skylet import job_lib
from sky.skylet import log_lib


def _write_lines(path: str, lines: list) -> None:
    with open(path, 'w', encoding='utf-8') as f:
        for line in lines:
            f.write(line)


def _deque_tail(path: str, tail: int, offset: int = 0) -> list:
    with open(path, 'r', encoding='utf-8') as f:
        full = list(collections.deque(f, maxlen=tail + offset))
    if offset >= len(full):
        return []
    if offset > 0:
        full = full[:-offset]
    return full[-tail:]


@pytest.fixture
def log_path():
    tf = tempfile.NamedTemporaryFile('w', delete=False, suffix='.log')
    tf.close()
    yield tf.name
    os.unlink(tf.name)


def test_tail_smaller_than_file(log_path):
    _write_lines(log_path, [f'line {i}\n' for i in range(1000)])
    lines, end_pos = log_lib.tail_lines_from_end(log_path, 200)
    assert len(lines) == 200
    assert lines[0].rstrip() == 'line 800'
    assert lines[-1].rstrip() == 'line 999'
    assert end_pos == os.path.getsize(log_path)


def test_tail_larger_than_file(log_path):
    _write_lines(log_path, [f'line {i}\n' for i in range(50)])
    lines, _ = log_lib.tail_lines_from_end(log_path, 5000)
    assert len(lines) == 50
    assert lines[0].rstrip() == 'line 0'


def test_offset_window(log_path):
    _write_lines(log_path, [f'line {i}\n' for i in range(1000)])
    lines, _ = log_lib.tail_lines_from_end(log_path, 200, offset=300)
    assert len(lines) == 200
    assert lines[0].rstrip() == 'line 500'
    assert lines[-1].rstrip() == 'line 699'


def test_offset_past_file_returns_empty(log_path):
    _write_lines(log_path, [f'line {i}\n' for i in range(100)])
    lines, _ = log_lib.tail_lines_from_end(log_path, 10, offset=1000)
    assert lines == []


def test_no_trailing_newline(log_path):
    content = [f'line {i}\n' for i in range(50)]
    content.append('line 50 (no trailing nl)')
    _write_lines(log_path, content)
    lines, _ = log_lib.tail_lines_from_end(log_path, 5)
    assert len(lines) == 5
    assert lines[-1] == 'line 50 (no trailing nl)'
    assert lines[-2].rstrip() == 'line 49'


def test_lines_span_multiple_blocks(log_path):
    # 200 KB lines force at least 3 backward reads at the 64 KB block size.
    content = [('x' * (200 * 1024)) + '\n' for _ in range(10)]
    _write_lines(log_path, content)
    lines, _ = log_lib.tail_lines_from_end(log_path, 3)
    assert len(lines) == 3
    for line in lines:
        assert line.rstrip().count('x') == 200 * 1024


@pytest.mark.parametrize('tail', [1, 200, 5000, 100_000])
@pytest.mark.parametrize('offset', [0, 1, 200, 5_000])
def test_matches_deque_reference(log_path, tail, offset):
    """Cross-check seek vs deque on a realistic-shaped log."""
    rng = random.Random(42)
    content = [
        f'{i:06d} ' + ('y' * rng.randint(20, 250)) + '\n' for i in range(50_000)
    ]
    _write_lines(log_path, content)
    expected = _deque_tail(log_path, tail, offset)
    actual, _ = log_lib.tail_lines_from_end(log_path, tail, offset)
    assert actual == expected


def test_empty_file(log_path):
    _write_lines(log_path, [])
    lines, end_pos = log_lib.tail_lines_from_end(log_path, 10)
    assert lines == []
    assert end_pos == 0


def _write_bytes(path: str, data: bytes) -> None:
    with open(path, 'wb') as f:
        f.write(data)


@pytest.mark.parametrize('tail', [1, 7, 5000])
@pytest.mark.parametrize('offset', [0, 3, 4000])
def test_mixed_line_breaks_match_splitlines(log_path, tail, offset):
    """``\\n``, ``\\r`` and ``\\r\\n`` each end one line."""
    rng = random.Random(7)
    parts = []
    for i in range(20_000):
        parts.append(f'{i:05d}' + 'p' * rng.randint(0, 40))
        parts.append(rng.choice(['\n', '\r', '\r\n']))
    data = ''.join(parts).encode()
    _write_bytes(log_path, data)
    expected = data.decode().splitlines(keepends=True)
    if offset > 0:
        expected = expected[:-offset]
    actual, _ = log_lib.tail_lines_from_end(log_path, tail, offset)
    assert actual == expected[-tail:]


def test_crlf_split_across_blocks_is_one_break(log_path):
    block = log_lib._TAIL_BLOCK_SIZE  # pylint: disable=protected-access
    # The last two blocks are b'w...wx\r' and b'\ny...y\n'.
    split_line = b'w' * (block - 2) + b'x\r\n'
    last_line = b'y' * (block - 2) + b'\n'
    _write_bytes(log_path, b'head\n' * 100 + split_line + last_line)
    lines, _ = log_lib.tail_lines_from_end(log_path, 2)
    assert lines == [split_line.decode(), last_line.decode()]


class _CountingFile:
    """Binary file wrapper that records how many bytes were read."""

    def __init__(self, f, reads: list):
        self._f = f
        self._reads = reads

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._f.close()

    def seek(self, *args):
        return self._f.seek(*args)

    def tell(self):
        return self._f.tell()

    def read(self, size=-1):
        out = self._f.read(size)
        self._reads.append(len(out))
        return out


def test_carriage_return_progress_reads_one_block(log_path, monkeypatch):
    _write_bytes(log_path, b'start\n' + b'step\r' * 100_000)
    reads: list = []
    monkeypatch.setattr(
        log_lib,
        'open',
        lambda *args, **kwargs: _CountingFile(open(*args, **kwargs), reads),
        raising=False)
    lines, _ = log_lib.tail_lines_from_end(log_path, 10)
    assert lines == ['step\r'] * 10
    assert sum(reads) < 2 * log_lib._TAIL_BLOCK_SIZE  # pylint: disable=protected-access


@pytest.mark.parametrize('block_size', [1, 2, 7])
@pytest.mark.parametrize('last_line', ['', 'no break at EOF'])
def test_small_blocks_match_splitlines(log_path, monkeypatch, block_size,
                                       last_line):
    """Block boundaries fall everywhere, including inside ``\\r\\n``."""
    monkeypatch.setattr(log_lib, '_TAIL_BLOCK_SIZE', block_size)
    rng = random.Random(block_size)
    parts = []
    for _ in range(300):
        parts.append('x' * rng.randint(0, 5))
        parts.append(rng.choice(['\n', '\r', '\r\n']))
    data = (''.join(parts) + last_line).encode()
    _write_bytes(log_path, data)
    expected = data.decode().splitlines(keepends=True)
    for tail in [1, 2, 5, 50, 1000]:
        for offset in [0, 1, 3, 100, 299, 300, 400]:
            actual, _ = log_lib.tail_lines_from_end(log_path, tail, offset)
            kept = expected[:-offset] if offset > 0 else expected
            assert actual == kept[-tail:], (tail, offset)


def test_read_stops_at_max_bytes(log_path, monkeypatch):
    block = log_lib._TAIL_BLOCK_SIZE  # pylint: disable=protected-access
    monkeypatch.setattr(log_lib, '_TAIL_MAX_BYTES', 4 * block)
    data = b'old\n' * 10 + b'z' * (20 * block) + b'\nlast line\n'
    _write_bytes(log_path, data)
    lines, end_pos = log_lib.tail_lines_from_end(log_path, 5)
    assert lines == ['last line\n']
    assert end_pos == len(data)


def test_offset_lines_beyond_max_bytes(log_path, monkeypatch):
    block = log_lib._TAIL_BLOCK_SIZE  # pylint: disable=protected-access
    monkeypatch.setattr(log_lib, '_TAIL_MAX_BYTES', 16 * block)
    content = [f'{i:03d}' + 'x' * block + '\n' for i in range(100)]
    _write_lines(log_path, content)
    lines, _ = log_lib.tail_lines_from_end(log_path, 10, offset=40)
    assert lines == content[50:60]


@pytest.mark.parametrize('offset', [3, 1000, 15_000, 19_995, 20_000])
def test_offset_beyond_max_bytes_matches_splitlines(log_path, monkeypatch,
                                                    offset):
    block = log_lib._TAIL_BLOCK_SIZE  # pylint: disable=protected-access
    monkeypatch.setattr(log_lib, '_TAIL_MAX_BYTES', 2 * block)
    rng = random.Random(11)
    parts = []
    for i in range(20_000):
        parts.append(f'{i:05d}' + 'q' * rng.randint(0, 40))
        parts.append(rng.choice(['\n', '\r', '\r\n']))
    data = ''.join(parts).encode()
    _write_bytes(log_path, data)
    expected = data.decode().splitlines(keepends=True)[:-offset]
    actual, _ = log_lib.tail_lines_from_end(log_path, 10, offset)
    assert actual == expected[-10:]


@pytest.mark.parametrize('tail', [1, 3, 50])
def test_offset_pages_keep_other_separators(log_path, tail):
    """Only ``\\n``, ``\\r`` and ``\\r\\n`` end lines, in pages and offsets."""
    rng = random.Random(5)
    separators = [
        '\n', '\r', '\r\n', '\x0b', '\x0c', '\x1c', '\x85', '\u2028', '\u2029'
    ]
    text = 'one\ntwo\x0cthree\nfour\n' + ''.join(
        'w' * rng.randint(0, 6) + rng.choice(separators) for _ in range(3000))
    _write_bytes(log_path, text.encode())
    pages = []
    offset = 0
    while True:
        lines, _ = log_lib.tail_lines_from_end(log_path, tail, offset)
        if not lines:
            break
        assert len(lines) <= tail
        pages.insert(0, ''.join(lines))
        offset += len(lines)
    assert ''.join(pages) == text


def test_tail_logs_iter_separates_status_after_bare_cr(tmp_path, monkeypatch):
    """Terminal status must start on a new line after a bare ``\\r``."""
    log_dir = str(tmp_path)
    log_file = os.path.join(log_dir, 'run.log')
    _write_bytes(
        log_file,
        (f'{log_lib.LOG_FILE_START_STREAMING_AT}\n'
         'Download: 50%|##\rDownload: 100%|####\r').encode(),
    )
    monkeypatch.setattr(
        job_lib,
        'update_job_status',
        lambda job_ids, silent=True: [job_lib.JobStatus.SUCCEEDED],
    )
    output = ''.join(
        log_lib.tail_logs_iter(job_id=1, log_dir=log_dir, follow=False,
                               tail=10))
    assert 'Download: 100%|####\r\n' in output
    assert 'Job finished (status: SUCCEEDED).' in output


def test_tail_logs_iter_no_extra_newline_after_lf(tmp_path, monkeypatch):
    """LF-terminated output must not gain an extra blank line before status."""
    log_dir = str(tmp_path)
    log_file = os.path.join(log_dir, 'run.log')
    _write_bytes(
        log_file,
        (f'{log_lib.LOG_FILE_START_STREAMING_AT}\nDone\n').encode(),
    )
    monkeypatch.setattr(
        job_lib,
        'update_job_status',
        lambda job_ids, silent=True: [job_lib.JobStatus.SUCCEEDED],
    )
    chunks = list(
        log_lib.tail_logs_iter(job_id=1, log_dir=log_dir, follow=False,
                               tail=10))
    assert '\n' not in chunks
    assert chunks[-1].endswith('\n')
    assert 'Job finished (status: SUCCEEDED).' in chunks[-1]
