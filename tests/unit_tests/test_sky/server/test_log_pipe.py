"""Tests for streaming a log tail without storing it."""
import asyncio
import gc
import os
import pathlib
import threading
import time
from unittest import mock

import fastapi
import pytest

from sky.jobs.client import sdk as jobs_sdk
from sky.jobs.server import server as jobs_server
from sky.serve.server import server as serve_server
from sky.server import log_pipe as log_pipe_lib
from sky.server import server
from sky.server import stream_utils
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.server.requests import requests as requests_lib
from sky.utils import context


def _lines(count: int) -> str:
    # With characters of 3 bytes: a full pipe can split one.
    return ''.join(f'{i:█>340}xyz\n' for i in range(count))


def _print_in_thread(pipe: log_pipe_lib.LogPipe, text: str) -> threading.Thread:
    thread = threading.Thread(
        target=lambda: print(text, end='', file=writer, flush=True),
        daemon=True)
    writer = pipe.writer
    thread.start()
    return thread


@pytest.fixture(name='request_status', autouse=True)
def _request_status(monkeypatch):
    """The status the stream sees; RUNNING until a test changes it."""
    state = {'status': requests_lib.RequestStatus.RUNNING, 'on_read': None}

    async def get_request_status_async(request_id, include_msg=False):
        del request_id, include_msg
        if state['on_read'] is not None:
            state['on_read']()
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


def _response_body(log_path: pathlib.Path, pipe: log_pipe_lib.LogPipe):
    return stream_utils.stream_response_for_long_request(
        request_id='rid',
        logs_path=log_path,
        background_tasks=fastapi.BackgroundTasks(),
        kill_request_on_disconnect=False,
        log_pipe=pipe).body_iterator


async def _read_until(body, length: int) -> str:
    text = ''
    async for chunk in body:
        text += chunk
        if len(text) >= length:
            break
    return text


@pytest.mark.asyncio
async def test_a_response_streams_the_pipe(tmp_path, request_status):
    """More than a pipe holds, so the writer has to wait for the reader."""
    pipe = log_pipe_lib.LogPipe()
    body = _response_body(tmp_path / 'rid.log', pipe)
    text = _lines(4 * 1024)

    thread = _print_in_thread(pipe, text)
    assert await _read_until(body, len(text)) == text
    thread.join(timeout=5)
    # The response is still open, and the tail goes on.
    _print_in_thread(pipe, 'more\n')
    assert await _read_until(body, 1) == 'more\n'

    request_status['status'] = requests_lib.RequestStatus.SUCCEEDED
    assert await _read_until(body, 1) == ''


@pytest.mark.asyncio
async def test_a_slow_client_makes_the_tail_wait(tmp_path):
    pipe = log_pipe_lib.LogPipe()
    body = _response_body(tmp_path / 'rid.log', pipe)
    text = _lines(1024)

    thread = _print_in_thread(pipe, text)
    await asyncio.sleep(0.3)
    assert thread.is_alive()
    assert await _read_until(body, len(text)) == text
    thread.join(timeout=5)
    assert not thread.is_alive()
    await body.aclose()


@pytest.mark.asyncio
async def test_a_disconnect_releases_a_waiting_tail(tmp_path):
    pipe = log_pipe_lib.LogPipe()
    body = _response_body(tmp_path / 'rid.log', pipe)
    thread = _print_in_thread(pipe, _lines(1024))
    await body.__anext__()

    await body.aclose()

    thread.join(timeout=5)
    assert not thread.is_alive()
    # Until it is stopped, the tail can go on printing.
    print('dropped', file=pipe.writer, flush=True)


def test_a_canceled_tail_stops_waiting(monkeypatch):
    """The response may never have started, so nothing closes the pipe."""
    monkeypatch.setattr(log_pipe_lib, '_CANCEL_CHECK_INTERVAL_SECONDS', 0.05)
    pipe = log_pipe_lib.LogPipe()
    canceled = threading.Event()
    pipe.writer.is_canceled = canceled.is_set
    thread = _print_in_thread(pipe, _lines(1024))
    thread.join(timeout=0.3)
    assert thread.is_alive()

    canceled.set()

    thread.join(timeout=5)
    assert not thread.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize('use_pipe', [True, False])
async def test_output_written_just_before_the_end_is_streamed(
        tmp_path, request_status, use_pipe):
    """It arrives after the last read, and before the status check."""
    log_path = tmp_path / 'rid.log'
    log_path.touch()
    pipe = log_pipe_lib.LogPipe() if use_pipe else None

    def finish():
        if request_status['status'] == requests_lib.RequestStatus.RUNNING:
            if pipe is not None:
                print('last line\nno newline',
                      end='',
                      file=pipe.writer,
                      flush=True)
            else:
                log_path.write_text('last line\nno newline')
            request_status['status'] = requests_lib.RequestStatus.SUCCEEDED

    request_status['on_read'] = finish
    body = _response_body(log_path, pipe)

    assert await _read_until(body, 10**6) == 'last line\nno newline'


@pytest.mark.asyncio
async def test_waiting_for_output_does_not_spin(monkeypatch):
    pipe = log_pipe_lib.LogPipe()

    started = time.monotonic()
    await pipe.wait_readable(0.2)
    assert time.monotonic() - started >= 0.19

    # Output ends the wait.
    asyncio.get_running_loop().call_later(
        0.05, lambda: print('x', file=pipe.writer, flush=True))
    started = time.monotonic()
    await pipe.wait_readable(10)
    assert time.monotonic() - started < 5
    assert await pipe.read() == b'x\n'

    # A pipe whose writer is gone is always readable.
    pipe.writer.close()
    assert await pipe.read() == b''
    started = time.monotonic()
    await pipe.wait_readable(0.2)
    assert time.monotonic() - started >= 0.19


@pytest.mark.asyncio
async def test_a_cancel_that_coincides_with_output_is_not_lost(monkeypatch):
    """The client of a busy stream disconnects just as output arrives."""
    pipe = log_pipe_lib.LogPipe()
    loop = asyncio.get_running_loop()
    on_readable = []
    monkeypatch.setattr(loop, 'add_reader',
                        lambda fd, callback: on_readable.append(callback))
    monkeypatch.setattr(loop, 'remove_reader', lambda fd: None)

    async def stream():
        while True:
            await pipe.wait_readable(10)

    task = asyncio.create_task(stream())
    while not on_readable:
        await asyncio.sleep(0)

    on_readable[0]()
    loop.call_soon(task.cancel)

    await asyncio.wait({task}, timeout=1)
    assert task.cancelled()


def test_an_unused_pipe_leaks_no_file_descriptors():
    if not os.path.isdir('/proc/self/fd'):
        pytest.skip('needs /proc')
    gc.collect()
    before = len(os.listdir('/proc/self/fd'))
    for _ in range(20):
        log_pipe_lib.LogPipe()
    gc.collect()
    assert len(os.listdir('/proc/self/fd')) <= before


def test_the_writer_is_a_usable_output_stream():
    pipe = log_pipe_lib.LogPipe()
    writer = pipe.writer
    assert writer.writable() and not writer.isatty()
    assert writer.encoding == 'utf-8'
    assert writer.fileno() >= 0
    # Not encodable in UTF-8: must not fail the tail.
    assert writer.write('a\udcffb\n') == 4
    writer.flush()


@pytest.mark.asyncio
async def test_a_request_prints_to_the_pipe_and_not_to_its_log(
        tmp_path, monkeypatch):
    """The request log only says where the output went."""
    log_path = tmp_path / 'rid.log'
    pipe = log_pipe_lib.LogPipe()
    request = mock.MagicMock()
    request.request_id = 'rid'
    request.log_path = log_path
    # Not flushed, which is left to the executor.
    request.entrypoint = lambda **_: print('from the tail')
    request.request_body.to_kwargs.return_value = {}
    monkeypatch.setattr(executor.api_requests,
                        'transition_request_status_async',
                        mock.AsyncMock(return_value=True))
    monkeypatch.setattr(executor.api_requests, 'set_request_succeeded_async',
                        mock.AsyncMock(return_value=0))
    monkeypatch.setattr(executor, '_caller_of', mock.MagicMock())
    monkeypatch.setattr(executor, '_caller_execution', mock.MagicMock())
    monkeypatch.setattr(executor, '_maybe_observe_request_pending',
                        mock.MagicMock())
    monkeypatch.setattr(executor, 'override_request_env_and_config',
                        mock.MagicMock())
    monkeypatch.setattr(executor.caller_usage, 'record_stored_bytes',
                        mock.MagicMock())
    monkeypatch.setattr('sys.stdout', context.Stdout())

    await executor._execute_request_coroutine(request, log_pipe=pipe)

    assert await pipe.read() == b'from the tail\n'
    stored = log_path.read_text()
    assert 'not stored' in stored
    assert 'from the tail' not in stored


def test_a_nested_context_prints_to_the_same_pipe():
    """`@context.contextual` functions run in a copy of the context."""
    pipe = log_pipe_lib.LogPipe()
    stdout = context.Stdout()

    @context.contextual
    def nested():
        print('nested', file=stdout)

    @context.contextual
    def tail():
        ctx = context.get()
        ctx.redirect_to_pipe(pipe.writer)
        with ctx:
            print('before', file=stdout)
            nested()
            print('after', file=stdout)

    tail()

    assert asyncio.run(pipe.read()) == b'before\nnested\nafter\n'
    # Both writers are closed.
    asyncio.run(pipe.read())
    assert pipe._eof


def test_closing_does_not_close_the_fd_under_a_write():
    """A reused file descriptor would receive the rest of the output."""
    pipe = log_pipe_lib.LogPipe()
    fd = pipe.writer.fileno()
    waiting, resume = threading.Event(), threading.Event()

    def wait_for_space(_):
        waiting.set()
        resume.wait(5)

    pipe.writer._wait_for_space = wait_for_space
    thread = _print_in_thread(pipe, _lines(1024))
    assert waiting.wait(5)

    pipe.writer.close()
    os.fstat(fd)

    resume.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    with pytest.raises(ValueError):
        pipe.writer.fileno()
    # A closed writer still accepts output, and drops it.
    print('dropped', file=pipe.writer, flush=True)


async def _call_logs_endpoint(endpoint, body):
    """Returns the pipe the endpoint starts its tail with, if any."""
    task = mock.MagicMock()
    http_request = mock.MagicMock()
    http_request.headers = {}
    body_arg = {
        jobs_server.logs: 'jobs_logs_body',
        server.logs: 'cluster_job_body',
        serve_server.tail_logs: 'log_body',
    }[endpoint]
    with mock.patch.object(executor, 'prepare_request_async',
                           mock.AsyncMock()), \
         mock.patch.object(executor, 'schedule_prepared_request',
                           mock.AsyncMock()), \
         mock.patch.object(executor, 'check_request_thread_executor_available'), \
         mock.patch.object(server, '_reject_cluster_read_for_unauthorized',
                           mock.AsyncMock()), \
         mock.patch.object(executor, 'execute_request_in_coroutine',
                           return_value=task) as execute, \
         mock.patch.object(stream_utils, 'stream_response') as stream:
        await endpoint(request=http_request,
                       background_tasks=fastapi.BackgroundTasks(),
                       **{body_arg: body})
    read_from = stream.call_args.kwargs['log_pipe']
    if execute.called:
        assert execute.call_args.kwargs['log_pipe'] is read_from
    return read_from


@pytest.mark.asyncio
@pytest.mark.parametrize('fields,stored', [
    (dict(follow=True), False),
    (dict(follow=True, tail=100), False),
    (dict(follow=False, tail=100), False),
    (dict(follow=False, tail=0), False),
    (dict(follow=False, response_only=True), False),
    (dict(follow=False), True),
])
async def test_only_a_sync_down_stores_the_log_of_a_managed_job(fields, stored):
    """A sync-down reads the request log again, through /api/stream."""
    body = payloads.JobsLogsBody(job_id=1, env_vars={}, **fields)
    pipe = await _call_logs_endpoint(jobs_server.logs, body)
    assert (pipe is None) == stored


@pytest.mark.asyncio
async def test_a_tail_in_another_process_stores_its_log():
    body = payloads.JobsLogsBody(job_id=1, env_vars={}, refresh=True)
    with mock.patch.object(jobs_server, '_controller_refresh_need_long',
                           mock.AsyncMock(return_value=True)):
        assert await _call_logs_endpoint(jobs_server.logs, body) is None


@pytest.mark.parametrize('sync_down', [False, True])
def test_the_client_says_if_it_reads_only_the_response(sync_down, tmp_path):
    with mock.patch.object(jobs_sdk.server_common,
                           'make_authenticated_request') as request, \
         mock.patch.object(jobs_sdk.sdk, 'stream_response'), \
         mock.patch.object(jobs_sdk.server_common, 'get_request_id'), \
         mock.patch.object(jobs_sdk.server_common,
                           'check_server_healthy_or_start_fn'):
        request.return_value.iter_content.return_value = []
        request.return_value.headers = {'X-SkyPilot-Request-ID': 'rid'}
        if sync_down:
            jobs_sdk.download_logs_streaming(None, 1, False, False,
                                             str(tmp_path))
        else:
            jobs_sdk.tail_logs(job_id=1, follow=False)
    sent = payloads.JobsLogsBody(**request.call_args_list[0].kwargs['json'])
    assert sent.response_only != sync_down
    assert (sent.follow, sent.tail) == (False, None)
    # Not an argument of the function that tails the logs.
    assert 'response_only' not in sent.to_kwargs()


@pytest.mark.asyncio
@pytest.mark.parametrize('follow', [True, False])
async def test_cluster_and_service_logs_are_never_stored(follow):
    body = mock.MagicMock(follow=follow, tail=0)
    assert await _call_logs_endpoint(server.logs, body) is not None
    assert await _call_logs_endpoint(serve_server.tail_logs, body) is not None
