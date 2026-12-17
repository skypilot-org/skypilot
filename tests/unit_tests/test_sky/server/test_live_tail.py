"""Tests for bounding the disk use of a live log tail."""
import asyncio
import errno
import os
import pathlib
import threading
import time
from unittest import mock

import fastapi
import pytest

from sky.server import constants as server_constants
from sky.server import live_tail
from sky.server import stream_utils
from sky.server.requests import log_provider
from sky.server.requests import requests as requests_lib
from sky.utils import context

_STEP = 1024**2
_LINE = 'x' * 1023 + '\n'


def _disk_bytes(path: pathlib.Path) -> int:
    return path.stat().st_blocks * 512


def _numbered_lines(first: int, count: int) -> str:
    return ''.join(f'{i:>1023}\n' for i in range(first, first + count))


def _punch_or_skip(path: pathlib.Path, length: int) -> None:
    try:
        live_tail._punch_hole(path, length)
    except OSError as e:
        if e.errno in (errno.EOPNOTSUPP, errno.ENOSYS):
            pytest.skip('no hole punching on this platform or filesystem')
        raise


@pytest.fixture(name='log_path')
def _log_path(tmp_path, monkeypatch) -> pathlib.Path:
    """The log of request ``rid``, on a filesystem that can punch holes."""
    probe = tmp_path / 'probe'
    probe.write_bytes(b'x' * 8192)
    _punch_or_skip(probe, 4096)
    monkeypatch.setattr(live_tail, 'RELEASE_STEP_BYTES', _STEP)
    monkeypatch.setattr(server_constants, 'REQUEST_LOG_PATH_PREFIX',
                        str(tmp_path))
    return tmp_path / 'rid.log'


@pytest.fixture(name='request_status', autouse=True)
def _request_status(monkeypatch):
    """The status the stream sees; RUNNING until a test changes it."""
    state = {'status': requests_lib.RequestStatus.RUNNING}

    async def get_request_status_async(request_id, include_msg=False):
        del request_id, include_msg
        return requests_lib.StatusWithMsg(state['status'], None)

    async def wait_for_request_to_start(*args, **kwargs):
        del args, kwargs
        for chunk in ():
            yield chunk

    monkeypatch.setattr(requests_lib, 'get_request_status_async',
                        get_request_status_async)
    monkeypatch.setattr(stream_utils, 'wait_for_request_to_start',
                        wait_for_request_to_start)
    return state


def _response(log_path: pathlib.Path, free_sent_log: bool):
    return stream_utils.stream_response_for_long_request(
        request_id='rid',
        logs_path=log_path,
        background_tasks=fastapi.BackgroundTasks(),
        kill_request_on_disconnect=False,
        free_sent_log=free_sent_log)


async def _read_until(body, length: int) -> str:
    text = ''
    async for chunk in body:
        text += chunk
        if len(text) >= length:
            return text
    return text


@pytest.mark.asyncio
async def test_an_open_tail_frees_what_it_sent(log_path):
    """A follower that stays open does not keep a copy of the job's log."""
    log_path.write_text(_numbered_lines(0, 8 * 1024))
    body = _response(log_path, free_sent_log=True).body_iterator

    first = await _read_until(body, 8 * _STEP)
    assert first == _numbered_lines(0, 8 * 1024)
    # The rest of the log arrives while the response is still open.
    with log_path.open('a') as f:
        f.write(_numbered_lines(8 * 1024, 4 * 1024))
    second = await _read_until(body, 4 * _STEP)
    assert second == _numbered_lines(8 * 1024, 4 * 1024)
    with log_path.open('a') as f:
        f.write('the end\n')
    assert await _read_until(body, 1) == 'the end\n'

    assert log_path.stat().st_size == 12 * _STEP + len('the end\n')
    assert _disk_bytes(log_path) <= 2 * _STEP
    await body.aclose()
    assert not log_path.exists()


@pytest.mark.asyncio
async def test_a_tail_that_ends_by_itself_frees_nothing(log_path):
    """A log download reads the same request log again, via /api/stream."""
    log_path.write_text(_numbered_lines(0, 8 * 1024))
    body = _response(log_path, free_sent_log=False).body_iterator

    await _read_until(body, 8 * _STEP)

    assert _disk_bytes(log_path) >= 8 * _STEP
    await body.aclose()


@pytest.mark.asyncio
async def test_a_small_log_is_not_touched(log_path):
    log_path.write_text(_LINE * 512)
    body = _response(log_path, free_sent_log=True).body_iterator

    with mock.patch.object(live_tail, '_punch_hole') as punch:
        await _read_until(body, 512 * 1024)
        with log_path.open('a') as f:
            f.write(_LINE)
        await _read_until(body, 1024)

    punch.assert_not_called()
    await body.aclose()


@pytest.mark.asyncio
async def test_the_log_streams_in_full_without_hole_punching(
        log_path, monkeypatch):
    log_path.write_text(_numbered_lines(0, 8 * 1024))
    attempts = []

    def unsupported(path, length):
        attempts.append((path, length))
        raise OSError(errno.EOPNOTSUPP, 'not supported')

    monkeypatch.setattr(live_tail, '_punch_hole', unsupported)
    body = _response(log_path, free_sent_log=True).body_iterator

    assert await _read_until(body, 8 * _STEP) == _numbered_lines(0, 8 * 1024)
    with log_path.open('a') as f:
        f.write(_numbered_lines(8 * 1024, 2 * 1024))
    assert await _read_until(body,
                             2 * _STEP) == _numbered_lines(8 * 1024, 2 * 1024)

    # It gives up after the first failure.
    assert len(attempts) == 1
    await body.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('tail', [None, 3])
async def test_another_reader_skips_the_freed_part(log_path, request_status,
                                                   tail):
    """It must neither send nor buffer the hole, which can be huge."""
    log_path.write_text(_numbered_lines(0, 4 * 1024))
    # Not on a line boundary: lines are 1 KiB, blocks 4 KiB.
    log_path.write_text('head\n' + log_path.read_text())
    _punch_or_skip(log_path, 3 * _STEP)
    request_status['status'] = requests_lib.RequestStatus.SUCCEEDED

    text = ''.join([
        chunk async for chunk in stream_utils.log_streamer(
            'rid', log_path, tail=tail, polling_interval=0)
    ])

    assert '\0' not in text
    notice, _, rest = text.partition('\n')
    assert 'no longer stored' in notice
    lines = [int(line) for line in rest.splitlines()]
    assert lines[-1] == 4 * 1024 - 1
    assert lines == list(range(lines[0], 4 * 1024))
    assert len(lines) == (3 if tail else 1024)


@pytest.mark.asyncio
async def test_a_reader_that_is_overtaken_skips_the_freed_part(
        log_path, request_status):
    log_path.write_text(_numbered_lines(0, 4 * 1024))
    request_status['status'] = requests_lib.RequestStatus.SUCCEEDED
    stream = stream_utils.log_streamer('rid', log_path, polling_interval=0)

    text = await stream.__anext__()
    _punch_or_skip(log_path, 3 * _STEP)
    text += ''.join([chunk async for chunk in stream])

    assert '\0' not in text
    before, _, after = text.partition('[SkyPilot] The earlier part')
    assert before and int(before.splitlines()[-1]) < 3 * 1024
    assert [int(line) for line in after.splitlines()[1:]][-1] == 4 * 1024 - 1


@pytest.mark.asyncio
async def test_only_the_tails_own_response_frees_the_log(log_path):
    """A reader attached through /api/stream does not."""
    log_path.write_text(_numbered_lines(0, 4 * 1024))
    body = _response(log_path, free_sent_log=True).body_iterator
    await body.__anext__()
    before = _disk_bytes(log_path)

    async def attached_reader():
        stream = stream_utils.log_streamer('rid', log_path, follow=False)
        return ''.join([chunk async for chunk in stream])

    # A request handler runs in its own task, hence in its own context.
    loop = asyncio.get_running_loop()
    live = live_tail.current()
    live_tail._current.set(None)
    text = await loop.create_task(attached_reader())
    live_tail._current.set(live)

    assert text == _numbered_lines(0, 4 * 1024)
    assert _disk_bytes(log_path) == before
    await body.aclose()


def _wait_in_thread(log_path, written_bytes, canceled):
    thread = threading.Thread(target=live_tail.wait_for_reader,
                              args=(log_path, written_bytes, canceled.is_set),
                              daemon=True)
    thread.start()
    return thread


@pytest.mark.parametrize('ends_by', ['reader', 'stop', 'cancel'])
def test_a_writer_waits_for_a_slow_reader(tmp_path, monkeypatch, ends_by):
    monkeypatch.setattr(live_tail, 'MAX_UNREAD_BYTES', 100)
    log_path = tmp_path / 'rid.log'
    canceled = threading.Event()
    live_tail.start(log_path)
    tail = live_tail.current()
    try:
        tail.read_bytes = 50
        thread = _wait_in_thread(log_path, 151, canceled)
        thread.join(timeout=0.5)
        assert thread.is_alive()

        if ends_by == 'reader':
            tail.read_bytes = 51
        elif ends_by == 'stop':
            live_tail.stop(log_path)
        else:
            canceled.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
    finally:
        live_tail.stop(log_path)
        live_tail._current.set(None)


def test_a_writer_without_a_live_tail_does_not_wait(tmp_path):
    started = time.monotonic()
    live_tail.wait_for_reader(tmp_path / 'rid.log', 10 * 1024**4, lambda: False)
    assert time.monotonic() - started < 1


def test_redirected_output_reports_the_log_size(tmp_path, monkeypatch):
    monkeypatch.setattr(context._ObservedFile, '_REPORT_EVERY_CHARS', 100)
    log_path = tmp_path / 'rid.log'
    log_path.write_text('from a previous retry\n')
    sizes = []
    ctx = context.SkyPilotContext()
    ctx.redirect_log(log_path, after_write=sizes.append)
    stream = ctx.output_stream(None)

    for _ in range(25):
        print('123456789', file=stream)

    previous = len('from a previous retry\n')
    assert sizes == [previous + 100, previous + 200]
    assert stream.fileno() >= 0
    ctx.redirect_log(None)
    assert log_path.stat().st_size == previous + 250


def test_a_copy_leaves_out_the_freed_part(log_path, tmp_path):
    """A debug dump must not give the hole its full size back."""
    log_path.write_text(_numbered_lines(0, 4 * 1024))
    _punch_or_skip(log_path, 3 * _STEP)
    dest = tmp_path / 'copy.log'

    assert log_provider.LocalLogProvider().copy_log_file(
        'rid', log_provider.RequestLogType.REQUEST, dest)

    assert dest.read_text() == _numbered_lines(3 * 1024, 1024)


def test_an_untouched_log_is_copied_in_full(log_path, tmp_path):
    log_path.write_text('hello\n')
    os.utime(log_path, (1, 1))
    dest = tmp_path / 'copy.log'

    assert log_provider.LocalLogProvider().copy_log_file(
        'rid', log_provider.RequestLogType.REQUEST, dest)

    assert dest.read_text() == 'hello\n'
    assert dest.stat().st_mtime == 1
