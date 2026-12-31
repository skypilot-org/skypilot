"""Unit tests for the metrics system."""

import asyncio
import base64
import os
import socket
import threading
import time
import types
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch
import urllib.request

import fastapi
from prometheus_client import CollectorRegistry
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client import core as prom_core
from prometheus_client import generate_latest
from prometheus_client import multiprocess
from prometheus_client import values as prom_values
import prometheus_client as prom
import pytest

from sky import skypilot_config
from sky.metrics import utils as metrics_utils
from sky.server import metrics
from sky.server import middleware_utils
from sky.server.server import BasicAuthMiddleware
from sky.utils import context


@pytest.fixture(autouse=True)
def _isolate_context():
    """Reset the SkyPilotContext ContextVar between tests.

    context.initialize() from an earlier test in the same xdist worker leaks
    the SkyPilotContext into this module. skypilot_config then resolves reads
    against that context's deepcopied snapshot instead of the process-global
    config, so a reload performed off-thread is invisible to the reader and
    test_federation_refresh_reload_is_visible_on_the_loop sees the start-up
    namespace. Mirrors the fixture in test_skylet_grpc_cancellable.py.
    """
    # pylint: disable=protected-access
    token = context._CONTEXT.set(None)
    try:
        yield
    finally:
        context._CONTEXT.reset(token)


def test_get_status_code_group():
    """Test status code grouping"""
    assert metrics._get_status_code_group(200) == "2xx"
    assert metrics._get_status_code_group(201) == "2xx"
    assert metrics._get_status_code_group(299) == "2xx"

    assert metrics._get_status_code_group(400) == "4xx"
    assert metrics._get_status_code_group(404) == "4xx"
    assert metrics._get_status_code_group(499) == "4xx"

    assert metrics._get_status_code_group(500) == "5xx"
    assert metrics._get_status_code_group(503) == "5xx"
    assert metrics._get_status_code_group(599) == "5xx"


def test_is_streaming_api():
    assert metrics._is_streaming_api("/api/v1/logs") is True
    assert metrics._is_streaming_api("/api/v1/logs/") is True
    assert metrics._is_streaming_api("/logs") is True
    assert metrics._is_streaming_api("/logs/") is True

    assert metrics._is_streaming_api("/api/stream") is True
    assert metrics._is_streaming_api("/api/stream/") is True
    assert metrics._is_streaming_api("/v1/api/stream") is True

    assert metrics._is_streaming_api("/api/v1/status") is False
    assert metrics._is_streaming_api("/health") is False
    assert metrics._is_streaming_api("/api/v1/jobs") is False
    assert metrics._is_streaming_api("/metrics") is False


@pytest.mark.asyncio
async def test_metrics_endpoint_without_multiprocess():
    """Test metrics endpoint in single process mode."""
    with patch.dict(os.environ, {}, clear=False):
        # Remove PROMETHEUS_MULTIPROC_DIR if it exists
        if 'PROMETHEUS_MULTIPROC_DIR' in os.environ:
            del os.environ['PROMETHEUS_MULTIPROC_DIR']

        with patch('sky.server.metrics.generate_latest') as mock_gen:
            mock_gen.return_value = b"# HELP test_metric Test metric\n"

            response = metrics.metrics()

            assert isinstance(response, fastapi.Response)
            assert response.media_type == CONTENT_TYPE_LATEST
            assert response.headers['Cache-Control'] == 'no-cache'
            assert b"# HELP test_metric Test metric" in response.body
            mock_gen.assert_called_once()


def test_register_multiproc_cleanup_atexit_noop_without_env_var():
    """No atexit registration in single-process / unit-test mode."""
    with patch.dict(os.environ, {}, clear=False), \
         patch.object(metrics, '_multiproc_cleanup_registered', False), \
         patch('sky.server.metrics.atexit.register') as mock_register:
        if 'PROMETHEUS_MULTIPROC_DIR' in os.environ:
            del os.environ['PROMETHEUS_MULTIPROC_DIR']
        metrics.register_multiproc_cleanup_atexit()
        mock_register.assert_not_called()


def test_register_multiproc_cleanup_atexit_registers_when_enabled(tmp_path):
    """Registers the exit cleanup and records this process's identity."""
    with patch.dict(os.environ, {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch.object(metrics, '_multiproc_cleanup_registered', False), \
         patch('sky.server.metrics.atexit.register') as mock_register, \
         patch('sky.server.metrics.os.getpid', return_value=4242), \
         patch('sky.server.metrics._process_identity', return_value='777'):
        metrics.register_multiproc_cleanup_atexit()
        mock_register.assert_called_once_with(metrics._forget_writer,
                                              str(tmp_path), 4242)
    assert (tmp_path / 'liveowner_4242').read_text() == '777'


def test_register_multiproc_cleanup_atexit_is_idempotent(tmp_path):
    """Repeated calls in the same process only register once."""
    with patch.dict(os.environ, {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch.object(metrics, '_multiproc_cleanup_registered', False), \
         patch('sky.server.metrics.atexit.register') as mock_register:
        metrics.register_multiproc_cleanup_atexit()
        metrics.register_multiproc_cleanup_atexit()
        metrics.register_multiproc_cleanup_atexit()
        assert mock_register.call_count == 1


# End-to-end coverage of the atexit hook. Spawns a real subprocess that
# writes a liveall gauge file, then exits — exercising the actual
# `multiprocess.mark_process_dead` path (not mocked). With the fix it
# reaps its own file; without it, the file leaks. Uses 'spawn' rather
# than 'fork' so the child does not inherit this test process's atexit
# handlers or already-imported registries.

_CHILD_SCRIPT = """
import os
from prometheus_client import Gauge
gauge = Gauge(
    '__test_atexit_liveall',
    'test',
    ['pid'],
    multiprocess_mode='liveall',
)
if os.environ.get('WITH_FIX'):
    from sky.server import metrics
    metrics.register_multiproc_cleanup_atexit()
gauge.labels(pid=str(os.getpid())).set(5.2)
# Write pid to a file rather than stdout — `import sky` logs to stdout
# on a cold subprocess (skypilot_config debug lines).
with open(os.environ['_PID_OUT'], 'w') as f:
    f.write(str(os.getpid()))
"""


def _spawn_writer(multiproc_dir: str, with_fix: bool) -> int:
    """Run the writer subprocess; return its pid."""
    import subprocess  # local — only the e2e tests need it
    import sys
    import tempfile
    env = os.environ.copy()
    env['PROMETHEUS_MULTIPROC_DIR'] = multiproc_dir
    pid_file = tempfile.NamedTemporaryFile(delete=False, suffix='.pid')
    pid_file.close()
    env['_PID_OUT'] = pid_file.name
    if with_fix:
        env['WITH_FIX'] = '1'
    else:
        env.pop('WITH_FIX', None)
    try:
        # Generous timeout: a cold `from sky.server import metrics` in a fresh
        # subprocess pulls in the full sky import chain (~20s on CI hardware).
        subprocess.run(
            [sys.executable, '-c', _CHILD_SCRIPT],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        with open(pid_file.name) as f:
            return int(f.read().strip())
    finally:
        os.unlink(pid_file.name)


def test_atexit_reaps_liveall_file_with_fix(tmp_path):
    pid = _spawn_writer(str(tmp_path), with_fix=True)
    leftover = sorted(os.listdir(tmp_path))
    assert f'gauge_liveall_{pid}.db' not in leftover, leftover


def test_without_fix_leaks_liveall_file(tmp_path):
    pid = _spawn_writer(str(tmp_path), with_fix=False)
    leftover = sorted(os.listdir(tmp_path))
    assert f'gauge_liveall_{pid}.db' in leftover, leftover


def _touch_live_gauge_files(directory, pid):
    """Write empty live-gauge files matching the prometheus_client schema."""
    for mode in ('liveall', 'livesum', 'livemax', 'livemin'):
        path = os.path.join(directory, f'gauge_{mode}_{pid}.db')
        with open(path, 'wb'):
            pass


def test_scan_multiproc_pids_only_returns_live_gauge_pids(tmp_path):
    """Pids derived from live-gauge files; aggregate files are ignored."""
    pid_with_live = 1234
    pid_aggregate_only = 5678
    _touch_live_gauge_files(str(tmp_path), pid_with_live)
    (tmp_path / f'counter_{pid_aggregate_only}.db').write_bytes(b'')
    (tmp_path / f'histogram_{pid_aggregate_only}.db').write_bytes(b'')
    (tmp_path / 'unrelated.txt').write_bytes(b'')

    pids = metrics._scan_multiproc_pids(str(tmp_path))
    assert pids == {pid_with_live}


def test_scan_multiproc_pids_missing_dir(tmp_path):
    """A nonexistent directory yields the empty set (no crash)."""
    pids = metrics._scan_multiproc_pids(str(tmp_path / 'does-not-exist'))
    assert pids == set()


def test_reap_stale_multiproc_files_noop_without_env(tmp_path):
    """No PROMETHEUS_MULTIPROC_DIR -> no work, no errors."""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop('PROMETHEUS_MULTIPROC_DIR', None)
        assert metrics._reap_stale_multiproc_files() == 0


def test_reap_stale_multiproc_files_removes_only_dead_pids(tmp_path):
    """Live pids stay; dead pids are reaped exactly once each.

    Dead pids are simulated via patching pid_exists rather than an
    out-of-range integer, to keep this test resilient on systems with a
    high pid_max.
    """
    dead_pid_a, dead_pid_b, live_pid = 991, 992, os.getpid()
    _touch_live_gauge_files(str(tmp_path), dead_pid_a)
    _touch_live_gauge_files(str(tmp_path), dead_pid_b)
    _touch_live_gauge_files(str(tmp_path), live_pid)

    def fake_pid_exists(pid):
        return pid == live_pid

    reaped_pids = []

    def fake_mark_dead(pid, path=None):
        del path
        reaped_pids.append(pid)
        for p in tmp_path.glob(f'gauge_live*_{pid}.db'):
            p.unlink()

    with patch.dict(os.environ,
                    {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch('sky.server.metrics.psutil.pid_exists',
               side_effect=fake_pid_exists), \
         patch('sky.server.metrics.multiprocess.mark_process_dead',
               side_effect=fake_mark_dead):
        reaped = metrics._reap_stale_multiproc_files()

    assert reaped == 2
    assert sorted(reaped_pids) == [dead_pid_a, dead_pid_b]
    # Live pid's files survive; dead pids' files were unlinked.
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert remaining == [
        f'gauge_liveall_{live_pid}.db',
        f'gauge_livemax_{live_pid}.db',
        f'gauge_livemin_{live_pid}.db',
        f'gauge_livesum_{live_pid}.db',
    ]


def _fake_process(tmp_path, open_files):
    """psutil.Process stand-in. open_files maps pid -> names of the files in
    tmp_path its holder has open, or None when it cannot be inspected."""

    def process(pid):
        names = open_files.get(pid, ())
        proc = MagicMock()
        if names is None:
            proc.open_files.side_effect = metrics.psutil.AccessDenied(pid)
        else:
            proc.open_files.return_value = [
                types.SimpleNamespace(path=os.path.realpath(tmp_path / name))
                for name in names
            ]
        return proc

    return process


def _reap_with(tmp_path, holders, open_files=None):
    """One reaper tick; holders maps pid -> identity of the process holding
    it (None for a zombie). Pids not in holders are free."""
    with patch.dict(os.environ,
                    {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch('sky.server.metrics.psutil.pid_exists',
               side_effect=lambda pid: pid in holders), \
         patch('sky.server.metrics._process_identity',
               side_effect=holders.get), \
         patch('sky.server.metrics.psutil.Process',
               side_effect=_fake_process(tmp_path, open_files or {})):
        return metrics._reap_stale_multiproc_files()


def _live_files(tmp_path, pid):
    return sorted(p.name for p in tmp_path.glob(f'gauge_live*_{pid}.db'))


def _register_as(tmp_path, pid, identity, open_files=()):
    """register_multiproc_cleanup_atexit() in a process with this pid that
    has the named files open."""
    with patch.dict(os.environ, {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch.object(metrics, '_multiproc_cleanup_registered', False), \
         patch('sky.server.metrics.atexit.register'), \
         patch('sky.server.metrics.os.getpid', return_value=pid), \
         patch('sky.server.metrics._process_identity', return_value=identity), \
         patch('sky.server.metrics.psutil.Process',
               side_effect=_fake_process(tmp_path, {pid: open_files})):
        metrics.register_multiproc_cleanup_atexit()


def test_reap_stale_multiproc_files_reaps_zombie_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _touch_live_gauge_files(str(tmp_path), 991)
    assert _reap_with(tmp_path, {991: None}) == 1
    assert not _live_files(tmp_path, 991)


def test_reap_stale_multiproc_files_reaps_reused_pid(tmp_path, monkeypatch):
    """A writer that did not register: the holder seen first is the writer."""
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _touch_live_gauge_files(str(tmp_path), 991)
    assert _reap_with(tmp_path, {991: '100'}) == 0
    assert _reap_with(tmp_path, {991: '100'}) == 0
    # The writer died and the kernel handed 991 to an unrelated process.
    assert _reap_with(tmp_path, {991: '500'}) == 1
    assert not _live_files(tmp_path, 991)
    assert metrics._live_gauge_writers == {}


def test_reap_stale_multiproc_files_keeps_writer_that_reused_pid(
        tmp_path, monkeypatch):
    """A new writer that got a dead writer's pid keeps its own files."""
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _register_as(tmp_path, 991, '100')
    _touch_live_gauge_files(str(tmp_path), 991)
    assert _reap_with(tmp_path, {991: '100'}) == 0
    # Writer 100 is SIGKILLed; writer 500 starts with the same pid before
    # the next sweep. It keeps the livesum file it opened at import, drops
    # the old writer's other files and writes its own.
    _register_as(tmp_path, 991, '500', open_files=['gauge_livesum_991.db'])
    assert _live_files(tmp_path, 991) == ['gauge_livesum_991.db']
    _touch_live_gauge_files(str(tmp_path), 991)
    assert _reap_with(tmp_path, {991: '500'}) == 0
    assert _reap_with(tmp_path, {991: '500'}) == 0
    assert len(_live_files(tmp_path, 991)) == 4


def test_register_keeps_a_live_gauge_opened_before_registration(
        tmp_path, monkeypatch):
    """Unlabeled gauges open this pid's livesum file at import, before the
    process registers. A dead writer's identity under the same pid must not
    make registration unlink it."""
    monkeypatch.setenv('PROMETHEUS_MULTIPROC_DIR', str(tmp_path))
    monkeypatch.setattr(prom_values, 'ValueClass',
                        prom_values.MultiProcessValue())
    gauge = prom.Gauge('sky_test_executors',
                       'Test.',
                       multiprocess_mode='livesum',
                       registry=None)
    (tmp_path / f'liveowner_{os.getpid()}').write_text('100')
    with patch.object(metrics, '_multiproc_cleanup_registered', False), \
         patch('sky.server.metrics.atexit.register'), \
         patch('sky.server.metrics._process_identity', return_value='500'):
        metrics.register_multiproc_cleanup_atexit()
    gauge.set(3)
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
    assert registry.get_sample_value('sky_test_executors') == 3


def test_reap_stale_multiproc_files_keeps_files_the_holder_has_open(
        tmp_path, monkeypatch):
    """A worker that got a dead writer's pid opens the pid's livesum file at
    import; a sweep before it registers keeps the files."""
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _register_as(tmp_path, 991, '100')
    _touch_live_gauge_files(str(tmp_path), 991)
    assert _reap_with(tmp_path, {991: '500'},
                      open_files={991: ['gauge_livesum_991.db']}) == 0
    assert len(_live_files(tmp_path, 991)) == 4
    # The holder's open files cannot be read.
    assert _reap_with(tmp_path, {991: '500'}, open_files={991: None}) == 0
    assert len(_live_files(tmp_path, 991)) == 4


def test_reap_stale_multiproc_files_reaps_pid_reused_before_first_sweep(
        tmp_path, monkeypatch):
    """A writer that died before the reaper ever saw it is still reaped
    when an unrelated process holds its pid."""
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _register_as(tmp_path, 991, '100')
    _touch_live_gauge_files(str(tmp_path), 991)
    assert _reap_with(tmp_path, {991: '500'}) == 1
    assert not _live_files(tmp_path, 991)
    assert not (tmp_path / 'liveowner_991').exists()


def test_reap_stale_multiproc_files_removes_identity_of_writer_without_files(
        tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _register_as(tmp_path, 991, '100')
    _register_as(tmp_path, 992, '200')
    _reap_with(tmp_path, {992: '200'})
    assert not (tmp_path / 'liveowner_991').exists()
    assert (tmp_path / 'liveowner_992').read_text() == '200'


def test_reap_stale_multiproc_files_forgets_pids_without_files(
        tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _touch_live_gauge_files(str(tmp_path), 991)
    _reap_with(tmp_path, {991: '100'})
    assert metrics._live_gauge_writers == {991: '100'}
    # The writer removed its own files at exit.
    for path in tmp_path.glob('gauge_live*_991.db'):
        path.unlink()
    _reap_with(tmp_path, {})
    assert metrics._live_gauge_writers == {}


def test_reap_stale_multiproc_files_swallows_per_pid_errors(tmp_path):
    """A failure on one pid does not stop the rest of the sweep."""
    pid_a, pid_b = 991, 992
    _touch_live_gauge_files(str(tmp_path), pid_a)
    _touch_live_gauge_files(str(tmp_path), pid_b)

    successes = []

    def flaky_mark_dead(pid, path=None):
        del path
        if pid == pid_a:
            raise OSError('boom')
        successes.append(pid)

    with patch.dict(os.environ,
                    {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch('sky.server.metrics.psutil.pid_exists', return_value=False), \
         patch('sky.server.metrics.multiprocess.mark_process_dead',
               side_effect=flaky_mark_dead):
        reaped = metrics._reap_stale_multiproc_files()

    assert reaped == 1
    assert successes == [pid_b]


def test_reap_stale_multiproc_files_keeps_unreadable_holder(
        tmp_path, monkeypatch):
    """A holder whose /proc entry cannot be read keeps its files, and the
    sweep goes on to the other pids."""
    monkeypatch.setattr(metrics, '_live_gauge_writers', {})
    _touch_live_gauge_files(str(tmp_path), 991)
    _touch_live_gauge_files(str(tmp_path), 992)
    proc_errors = {
        '/proc/991/stat': PermissionError(13, 'Permission denied'),
        '/proc/992/stat': FileNotFoundError(2, 'No such file or directory'),
    }

    def fake_open(path, *args, **kwargs):
        if path in proc_errors:
            raise proc_errors[path]
        return open(path, *args, **kwargs)

    with patch.dict(os.environ,
                    {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch.object(metrics, '_HAS_PROCFS', True), \
         patch.object(metrics, 'open', fake_open, create=True), \
         patch('sky.server.metrics.psutil.pid_exists', return_value=True):
        assert metrics._reap_stale_multiproc_files() == 1
    assert len(_live_files(tmp_path, 991)) == 4
    assert not _live_files(tmp_path, 992)


def test_process_identity_of_this_process_and_a_free_pid():
    identity = metrics._process_identity(os.getpid())
    assert identity
    assert metrics._process_identity(os.getpid()) == identity
    with patch('sky.server.metrics.psutil.Process',
               side_effect=metrics.psutil.NoSuchProcess(2**22 + 1)):
        assert metrics._process_identity(2**22 + 1) is None


@pytest.mark.asyncio
async def test_multiproc_reaper_daemon_returns_when_env_unset():
    """Daemon exits immediately if PROMETHEUS_MULTIPROC_DIR is unset."""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop('PROMETHEUS_MULTIPROC_DIR', None)
        # Should return without sleeping or scheduling another tick.
        await metrics.multiproc_reaper_daemon(interval_seconds=3600)


@pytest.mark.asyncio
async def test_multiproc_reaper_daemon_loops_and_cancels(tmp_path):
    """Daemon ticks, calls reap, and exits cleanly on cancellation."""
    import asyncio  # local to avoid touching module-level imports
    call_count = {'n': 0}

    def fake_reap():
        call_count['n'] += 1
        return 0

    with patch.dict(os.environ,
                    {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}), \
         patch('sky.server.metrics._reap_stale_multiproc_files',
               side_effect=fake_reap):
        task = asyncio.create_task(
            metrics.multiproc_reaper_daemon(interval_seconds=0))
        # The daemon reaps on a worker thread (asyncio.to_thread), so
        # yielding a fixed number of times races that thread getting
        # scheduled -- under load it loses. Wait for the first tick.
        deadline = time.time() + 10
        while call_count['n'] < 1 and time.time() < deadline:
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert call_count['n'] >= 1


@pytest.mark.asyncio
async def test_metrics_endpoint_with_multiprocess():
    """Test metrics endpoint in multiprocess mode."""
    with patch.dict(os.environ, {'PROMETHEUS_MULTIPROC_DIR': '/tmp/prom'}):
        with patch('sky.server.metrics.prom.CollectorRegistry') as \
                mock_registry, \
             patch('sky.server.metrics._get_multiproc_collector') as \
                mock_multiproc, \
             patch('sky.server.metrics.generate_latest') as mock_gen:

            mock_registry_instance = MagicMock()
            mock_registry.return_value = mock_registry_instance
            mock_gen.return_value = b"# HELP multiproc_metric Test\n"

            response = metrics.metrics()

            assert isinstance(response, fastapi.Response)
            mock_registry.assert_called_once()
            mock_registry_instance.register.assert_any_call(
                mock_multiproc.return_value)
            mock_gen.assert_called_once_with(mock_registry_instance)


def _http_request(path,
                  method='GET',
                  *,
                  reached_router=True,
                  state=None,
                  app=None,
                  headers=None) -> fastapi.Request:
    """A real Request on a minimal ASGI scope.

    `reached_router` models whether the request got past every middleware to
    the router: Starlette's router stamps `scope['router']` when it runs, and
    a request a middleware answered itself never gets there.
    """
    scope = {
        'type': 'http',
        'method': method,
        'path': path,
        'headers': [(k.lower().encode(), v.encode())
                    for k, v in (headers or {}).items()],
        'query_string': b'',
        'state': {} if state is None else state,
    }
    if reached_router:
        scope['router'] = object()
    if app is not None:
        scope['app'] = app
    return fastapi.Request(scope)


def _response(status_code: int) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    return response


async def _dispatch(middleware, request, call_next):
    """Drive the middleware's ASGI entry with `call_next` as the next layer.

    The next layer sends the status of whatever `call_next` returns, which is
    also what this returns.
    """
    result = None

    async def app(scope, receive, send):
        del scope, receive
        nonlocal result
        result = await call_next(request)
        await send({
            'type': 'http.response.start',
            'status': result.status_code,
            'headers': [],
        })
        await send({'type': 'http.response.body', 'body': b''})

    async def send(message):
        del message

    middleware.app = app
    await middleware(request.scope, request.receive, send)
    return result


@pytest.fixture
def prometheus_middleware():
    """Create PrometheusMiddleware instance for testing."""
    middleware = metrics.PrometheusMiddleware(app=MagicMock())

    # Clear metric values before each test
    metrics_utils.SKY_APISERVER_REQUESTS_TOTAL.clear()
    metrics_utils.SKY_APISERVER_REQUEST_DURATION_SECONDS.clear()
    metrics_utils.SKY_APISERVER_REQUEST_GET_DURATION_SECONDS.clear()
    metrics_utils.SKY_APISERVER_REQUEST_REJECTIONS_TOTAL.clear()

    return middleware


@pytest.mark.asyncio
async def test_middleware_successful_request(prometheus_middleware):
    """Test middleware with successful non-streaming request."""
    request = _http_request('/api/v1/status')
    response = _response(200)
    call_next = AsyncMock(return_value=response)

    start_time = time.time()
    result = await _dispatch(prometheus_middleware, request, call_next)
    end_time = time.time()

    assert result == response
    call_next.assert_called_once_with(request)

    # Check that request count was recorded
    total_requests = _get_metric_value('sky_apiserver_requests_total', {
        'path': '/api/v1/status',
        'method': 'GET',
        'status': '2xx'
    })
    assert total_requests == 1.0

    # Check that duration was recorded for non-streaming APIs
    duration_count = _get_metric_value(
        'sky_apiserver_request_duration_seconds_count', {
            'path': '/api/v1/status',
            'method': 'GET',
            'status': '2xx'
        })
    assert duration_count == 1.0

    # Check that the duration sum is reasonable
    duration_sum = _get_metric_value(
        'sky_apiserver_request_duration_seconds_sum', {
            'path': '/api/v1/status',
            'method': 'GET',
            'status': '2xx'
        })
    assert 0 <= duration_sum <= (end_time - start_time + 1)


@pytest.mark.asyncio
async def test_middleware_streaming_request(prometheus_middleware):
    """Test middleware with streaming API request."""
    request = _http_request('/api/v1/logs')
    response = _response(200)
    call_next = AsyncMock(return_value=response)

    result = await _dispatch(prometheus_middleware, request, call_next)

    assert result == response

    # Check that request count was recorded
    total_requests = _get_metric_value('sky_apiserver_requests_total', {
        'path': '/api/v1/logs',
        'method': 'GET',
        'status': '2xx'
    })
    assert total_requests == 1.0

    # Check that duration was NOT recorded for streaming APIs
    duration_count = _get_metric_value(
        'sky_apiserver_request_duration_seconds_count', {
            'path': '/api/v1/logs',
            'method': 'GET',
            'status': '2xx'
        })
    assert duration_count == 0.0


@pytest.mark.asyncio
async def test_middleware_exception_handling(prometheus_middleware):
    """Test middleware handles exceptions properly."""
    request = _http_request('/api/v1/failing', 'POST')
    call_next = AsyncMock(side_effect=Exception("Test error"))

    with pytest.raises(Exception, match="Test error"):
        await _dispatch(prometheus_middleware, request, call_next)

    # Check that 5xx metric was recorded even with exception
    total_requests = _get_metric_value('sky_apiserver_requests_total', {
        'path': '/api/v1/failing',
        'method': 'POST',
        'status': '5xx'
    })
    assert total_requests == 1.0


@pytest.mark.asyncio
async def test_middleware_different_status_codes(prometheus_middleware):
    """Test middleware with different HTTP status codes."""
    test_cases = [
        (404, "4xx"),
        (500, "5xx"),
        (201, "2xx"),
    ]

    for status_code, expected_group in test_cases:
        request = _http_request(f'/test/{status_code}')
        call_next = AsyncMock(return_value=_response(status_code))

        await _dispatch(prometheus_middleware, request, call_next)

        # Verify the correct status group was recorded
        total_requests = _get_metric_value(
            'sky_apiserver_requests_total', {
                'path': f'/test/{status_code}',
                'method': 'GET',
                'status': expected_group
            })
        assert total_requests == 1.0


# ─────────────────────────────────────────────────────────────────────────
# The metrics middleware is the outermost one, so it also sees the responses
# other middlewares produce. Their paths are bounded; everything that reached
# the router keeps the raw path as before.
# ─────────────────────────────────────────────────────────────────────────


def _app_with_routes() -> fastapi.FastAPI:
    app = fastapi.FastAPI()

    @app.get('/status')
    async def status():  # pylint: disable=unused-variable
        return {}

    @app.get('/api/get')
    async def api_get():  # pylint: disable=unused-variable
        return {}

    @app.get('/dashboard/{full_path:path}')
    async def dashboard(full_path: str):  # pylint: disable=unused-variable
        return {'path': full_path}

    return app


@pytest.mark.asyncio
async def test_duration_ends_when_the_response_starts(prometheus_middleware):
    """Time spent streaming the body is not part of the duration."""
    request = _http_request('/api/v1/status')

    async def app(scope, receive, send):
        del scope, receive
        await send({
            'type': 'http.response.start',
            'status': 200,
            'headers': []
        })
        await asyncio.sleep(0.5)
        await send({'type': 'http.response.body', 'body': b''})

    prometheus_middleware.app = app
    await prometheus_middleware(request.scope, request.receive, AsyncMock())

    labels = {'path': '/api/v1/status', 'method': 'GET', 'status': '2xx'}
    assert _get_metric_value('sky_apiserver_request_duration_seconds_count',
                             labels) == 1.0
    assert _get_metric_value('sky_apiserver_request_duration_seconds_sum',
                             labels) < 0.5


@pytest.mark.asyncio
async def test_an_app_returning_without_a_response_is_counted_as_500(
        prometheus_middleware):
    """The ASGI server answers such a request with a 500 itself."""
    request = _http_request('/api/v1/status')

    async def app(scope, receive, send):
        del scope, receive, send

    prometheus_middleware.app = app
    await prometheus_middleware(request.scope, request.receive, AsyncMock())

    assert _get_metric_value('sky_apiserver_requests_total', {
        'path': '/api/v1/status',
        'method': 'GET',
        'status': '5xx'
    }) == 1.0


@pytest.mark.asyncio
async def test_path_label_is_read_after_the_inner_layers_ran(
        prometheus_middleware):
    """Inner middlewares rewrite `scope['path']` in place (the internal
    dashboard prefix); the scope dict is shared down the stack, so reading it
    after `call_next` gives the path the router saw, as before the move."""
    request = _http_request('/internal/dashboard/status', reached_router=False)

    async def call_next(req):
        req.scope['path'] = '/status'
        req.scope['router'] = object()
        return _response(200)

    await _dispatch(prometheus_middleware, request, call_next)

    assert _get_metric_value('sky_apiserver_requests_total', {
        'path': '/status',
        'status': '2xx'
    }) == 1.0
    assert _get_metric_value('sky_apiserver_requests_total',
                             {'path': '/internal/dashboard/status'}) == 0.0


@pytest.mark.asyncio
async def test_a_404_from_the_router_keeps_the_raw_path(prometheus_middleware):
    request = _http_request('/no/such/route')
    await _dispatch(prometheus_middleware, request,
                    AsyncMock(return_value=_response(404)))
    assert _get_metric_value('sky_apiserver_requests_total', {
        'path': '/no/such/route',
        'status': '4xx'
    }) == 1.0


@pytest.mark.asyncio
async def test_a_middleware_rejection_keeps_a_registered_route_path(
        prometheus_middleware):
    """A 503 an auth middleware answered for `/status` lands in the same
    series as the successes of `/status`."""
    app = _app_with_routes()
    request = _http_request('/status', reached_router=False, app=app)
    await _dispatch(prometheus_middleware, request,
                    AsyncMock(return_value=_response(503)))
    assert _get_metric_value('sky_apiserver_requests_total', {
        'path': '/status',
        'status': '5xx'
    }) == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize('raw_path, label', [
    ('/wp-admin/setup.php', metrics.OTHER_PATH_LABEL),
    ('/.env', metrics.OTHER_PATH_LABEL),
    ('/api/no-such-endpoint', '/api/*'),
    ('/dashboard/_next/static/chunks/main.js', '/dashboard/*'),
    ('/internal/dashboard/clusters', '/internal/dashboard/*'),
    ('/plugins/api/foo/list', '/plugins/*'),
    ('/jobs/no-such-thing', '/jobs/*'),
    ('/users', '/users/*'),
])
async def test_a_middleware_rejection_on_an_unknown_path_is_bucketed(
        prometheus_middleware, raw_path, label):
    """Rejected requests' paths are chosen by unauthenticated clients, so
    anything that is not a registered route folds into a fixed prefix or
    `other`. The `<prefix>*` form keeps the prefix regexes dashboards use
    (`/api/.*`, `/dashboard/.*`) matching."""
    app = _app_with_routes()
    request = _http_request(raw_path, reached_router=False, app=app)
    await _dispatch(prometheus_middleware, request,
                    AsyncMock(return_value=_response(401)))
    assert _get_metric_value('sky_apiserver_requests_total', {
        'path': label,
        'status': '4xx'
    }) == 1.0
    assert _get_metric_value('sky_apiserver_requests_total',
                             {'path': raw_path}) == 0.0


@pytest.mark.asyncio
async def test_a_middleware_rejection_without_an_app_is_still_bounded(
        prometheus_middleware):
    """No app on the scope (bare ASGI callable): nothing to match against,
    so every rejected path folds into a prefix or `other`."""
    request = _http_request('/status', reached_router=False)
    await _dispatch(prometheus_middleware, request,
                    AsyncMock(return_value=_response(503)))
    assert _get_metric_value('sky_apiserver_requests_total', {
        'path': metrics.OTHER_PATH_LABEL,
        'status': '5xx'
    }) == 1.0


def test_unrouted_path_label():
    literal = frozenset(('/status', '/api/get'))
    label = metrics._unrouted_path_label
    assert label('/status', literal) == '/status'
    assert label('/api/get', literal) == '/api/get'
    assert label('/api/stream', literal) == '/api/*'
    assert label('/dashboard/clusters', literal) == '/dashboard/*'
    # A router's root route is the bare prefix.
    assert label('/workspaces', literal) == '/workspaces/*'
    assert label('/status/', literal) == metrics.OTHER_PATH_LABEL
    assert label('/wp-admin', literal) == metrics.OTHER_PATH_LABEL
    assert label('', literal) == metrics.OTHER_PATH_LABEL


def test_literal_route_paths_skip_parameterized_routes():
    paths = metrics._literal_route_paths(_app_with_routes())
    assert '/status' in paths
    assert '/api/get' in paths
    assert not any('{' in path for path in paths)
    assert metrics._literal_route_paths(None) == frozenset()
    assert metrics._literal_route_paths(MagicMock()) == frozenset()


def test_reached_router_uses_the_router_scope_key():
    assert metrics._reached_router(_http_request('/x', reached_router=True))
    assert not metrics._reached_router(_http_request('/x',
                                                     reached_router=False))


@pytest.mark.asyncio
async def test_a_stamped_rejection_is_counted_by_reason(prometheus_middleware):
    """The auth helpers stamp why they answered; the metrics middleware
    turns the stamp into `sky_apiserver_request_rejections_total`."""
    request = _http_request('/status', reached_router=False)
    middleware_utils.mark_rejection(
        request, middleware_utils.REJECT_REASON_AUTH_DB_TIMEOUT)
    await _dispatch(prometheus_middleware, request,
                    AsyncMock(return_value=_response(503)))
    collectors = [metrics_utils.SKY_APISERVER_REQUEST_REJECTIONS_TOTAL]
    assert _get_metric_value('sky_apiserver_request_rejections_total', {
        'reason': middleware_utils.REJECT_REASON_AUTH_DB_TIMEOUT,
        'status': '503',
        'kind': 'http'
    },
                             collectors=collectors) == 1.0


@pytest.mark.asyncio
async def test_an_unstamped_response_is_not_a_rejection(prometheus_middleware):
    request = _http_request('/status')
    await _dispatch(prometheus_middleware, request,
                    AsyncMock(return_value=_response(500)))
    collectors = [metrics_utils.SKY_APISERVER_REQUEST_REJECTIONS_TOTAL]
    assert _get_metric_value('sky_apiserver_request_rejections_total',
                             collectors=collectors) == 0.0


def test_get_user_label_with_auth_user():
    """Test _get_user_label with authenticated user."""
    request = MagicMock()
    request.state.auth_user = MagicMock()
    request.state.auth_user.name = 'alice@example.com'

    result = metrics._get_user_label(request)
    assert result == 'alice@example.com'


def test_get_user_label_anonymous():
    """Test _get_user_label with no auth_user."""
    request = MagicMock(spec=['state'])
    request.state = MagicMock(spec=[])  # No auth_user attribute

    result = metrics._get_user_label(request)
    assert result == 'anonymous'


def test_get_user_label_no_name():
    """Test _get_user_label when auth_user has no name."""
    request = MagicMock()
    request.state.auth_user = MagicMock()
    request.state.auth_user.name = None

    result = metrics._get_user_label(request)
    assert result == 'anonymous'


def test_get_user_label_empty_name():
    """Test _get_user_label when auth_user has empty name."""
    request = MagicMock()
    request.state.auth_user = MagicMock()
    request.state.auth_user.name = ''

    result = metrics._get_user_label(request)
    assert result == 'anonymous'


def _get_metric_value(metric_name, labels=None, collectors=None):
    """Helper function to get metric value from the prometheus registry.

    Args:
        metric_name: The metric name prefix to search for.
        labels: Optional dict of label key-value pairs to match.
        collectors: List of prometheus collectors to register. If None,
            registers the default request total and duration metrics.
    """
    if collectors is None:
        collectors = [
            metrics_utils.SKY_APISERVER_REQUESTS_TOTAL,
            metrics_utils.SKY_APISERVER_REQUEST_DURATION_SECONDS,
        ]
    registry = CollectorRegistry()
    for collector in collectors:
        registry.register(collector)

    output = generate_latest(registry).decode('utf-8')

    lines = output.split('\n')
    for line in lines:
        if line.startswith(metric_name):
            if labels:
                if all(f'{k}="{v}"' in line for k, v in labels.items()):
                    value = line.split()[-1]
                    try:
                        return float(value)
                    except ValueError:
                        continue
            else:
                value = line.split()[-1]
                try:
                    return float(value)
                except ValueError:
                    continue
    return 0.0


@pytest.fixture
def prometheus_middleware_user():
    """Create PrometheusMiddleware instance for user metrics testing."""
    return metrics.PrometheusMiddleware(app=MagicMock())


@pytest.mark.asyncio
async def test_middleware_records_user_metrics(prometheus_middleware_user):
    """Test that middleware records per-user metrics for authenticated user."""
    request = _http_request(
        '/api/v1/status',
        state={'auth_user': types.SimpleNamespace(name='alice@example.com')})
    call_next = AsyncMock(return_value=_response(200))

    await _dispatch(prometheus_middleware_user, request, call_next)

    # Check that user metric was recorded
    user_collectors = [metrics_utils.SKY_APISERVER_REQUESTS_BY_USER_TOTAL]
    user_requests = _get_metric_value('sky_apiserver_requests_by_user_total', {
        'user': 'alice@example.com',
        'method': 'GET',
        'status': '2xx'
    },
                                      collectors=user_collectors)
    assert user_requests == 1.0


@pytest.mark.asyncio
async def test_middleware_records_anonymous_user_metrics(
        prometheus_middleware_user):
    """Test that middleware records 'anonymous' for unauthenticated requests."""
    request = _http_request('/api/v1/status')  # No auth_user in the state.
    call_next = AsyncMock(return_value=_response(200))

    await _dispatch(prometheus_middleware_user, request, call_next)

    # Check that anonymous user metric was recorded
    user_collectors = [metrics_utils.SKY_APISERVER_REQUESTS_BY_USER_TOTAL]
    user_requests = _get_metric_value('sky_apiserver_requests_by_user_total', {
        'user': 'anonymous',
        'method': 'GET',
        'status': '2xx'
    },
                                      collectors=user_collectors)
    assert user_requests == 1.0


@pytest.mark.asyncio
async def test_middleware_user_metrics_with_basic_auth(
        prometheus_middleware_user):
    """E2E test: PrometheusMiddleware -> BasicAuthMiddleware chain records
    correct user label for basic auth.

    Verifies that when BasicAuthMiddleware (inside the metrics middleware, as
    in production) authenticates via Basic auth and sets
    request.state.auth_user, PrometheusMiddleware records the correct
    username in per-user metrics.
    """
    # Create request with Basic Auth header (bob:secret)
    request = _http_request(
        '/api/v1/clusters',
        'POST',
        headers={
            'authorization': 'Basic ' +
                             base64.b64encode(b'bob:secret').decode(),
        },
        state={'auth_user': None})  # As InitializeRequestAuthUserMiddleware

    # Final handler returning success
    async def final_handler(_req):
        return fastapi.responses.JSONResponse({'status': 'ok'})

    basic_auth_middleware = BasicAuthMiddleware(app=MagicMock())

    # Chain: Prometheus -> BasicAuth -> final_handler
    async def basic_auth_call_next(req):
        return await basic_auth_middleware.dispatch(req, final_handler)

    mock_user = MagicMock()
    mock_user.name = 'bob'
    mock_user.password = 'hashed'

    with patch('sky.global_user_state.get_user_by_name',
               return_value=[mock_user]), \
         patch('sky.server.common.crypt_ctx.verify', return_value=True), \
         patch('sky.server.auth.loopback.is_trusted_local_request',
               return_value=False), \
         patch('sky.jobs.utils.is_consolidation_mode', return_value=False):

        response = await _dispatch(prometheus_middleware_user, request,
                                   basic_auth_call_next)

    assert response.status_code == 200
    # BasicAuth should have set auth_user
    assert request.state.auth_user.name == 'bob'

    # PrometheusMiddleware should have recorded the correct user label
    user_collectors = [metrics_utils.SKY_APISERVER_REQUESTS_BY_USER_TOTAL]
    user_requests = _get_metric_value('sky_apiserver_requests_by_user_total', {
        'user': 'bob',
        'method': 'POST',
        'status': '2xx'
    },
                                      collectors=user_collectors)
    assert user_requests == 1.0


@pytest.mark.asyncio
async def test_middleware_user_metrics_with_basic_auth_rejection(
        prometheus_middleware_user):
    """A 401 BasicAuthMiddleware answers itself is counted, attributed, and
    recorded as anonymous."""
    request = _http_request('/api/v1/clusters',
                            'POST',
                            reached_router=False,
                            state={'auth_user': None})

    basic_auth_middleware = BasicAuthMiddleware(app=MagicMock())
    final_handler = AsyncMock()

    async def basic_auth_call_next(req):
        return await basic_auth_middleware.dispatch(req, final_handler)

    with patch('sky.server.auth.loopback.is_trusted_local_request',
               return_value=False), \
         patch('sky.jobs.utils.is_consolidation_mode', return_value=False):
        response = await _dispatch(prometheus_middleware_user, request,
                                   basic_auth_call_next)

    assert response.status_code == 401
    final_handler.assert_not_awaited()
    assert _get_metric_value(
        'sky_apiserver_requests_by_user_total', {
            'user': 'anonymous',
            'method': 'POST',
            'status': '4xx'
        },
        collectors=[metrics_utils.SKY_APISERVER_REQUESTS_BY_USER_TOTAL]) == 1.0
    assert _get_metric_value(
        'sky_apiserver_request_rejections_total', {
            'reason': middleware_utils.REJECT_REASON_UNAUTHORIZED,
            'status': '401',
            'kind': 'http'
        },
        collectors=[metrics_utils.SKY_APISERVER_REQUEST_REJECTIONS_TOTAL
                   ]) == 1.0


@pytest.mark.asyncio
async def test_middleware_records_api_get_duration_by_name(
        prometheus_middleware):
    """/api/get latency is recorded under the request name the handler stamps."""
    # The api_get handler stamps request.state.request_name once it knows which
    # request is being fetched.
    request = _http_request('/api/v1/api/get',
                            state={
                                'auth_user': None,
                                'request_name': 'status'
                            })
    call_next = AsyncMock(return_value=_response(200))

    await _dispatch(prometheus_middleware, request, call_next)

    get_collectors = [metrics_utils.SKY_APISERVER_REQUEST_GET_DURATION_SECONDS]
    duration_count = _get_metric_value(
        'sky_apiserver_request_get_duration_seconds_count', {
            'name': 'status',
            'status': '2xx'
        },
        collectors=get_collectors)
    assert duration_count == 1.0


@pytest.mark.asyncio
async def test_middleware_no_api_get_duration_without_name(
        prometheus_middleware):
    """No per-name /api/get series is recorded when the name is not stamped."""
    request = _http_request('/api/v1/status')  # No request_name / auth_user.
    call_next = AsyncMock(return_value=_response(200))

    await _dispatch(prometheus_middleware, request, call_next)

    # No per-name series recorded: every _count sample stays at 0.
    registry = CollectorRegistry()
    registry.register(metrics_utils.SKY_APISERVER_REQUEST_GET_DURATION_SECONDS)
    output = generate_latest(registry).decode('utf-8')
    for line in output.split('\n'):
        if line.startswith('sky_apiserver_request_get_duration_seconds_count'):
            assert float(line.split()[-1]) == 0.0


@pytest.fixture(autouse=True)
def cleanup_metrics():
    """Clean up metrics after each test to avoid interference."""
    yield
    # Clear all metrics after each test
    metrics_utils.SKY_APISERVER_REQUESTS_TOTAL.clear()
    metrics_utils.SKY_APISERVER_REQUEST_DURATION_SECONDS.clear()
    metrics_utils.SKY_APISERVER_REQUEST_GET_DURATION_SECONDS.clear()
    metrics_utils.SKY_APISERVER_REQUESTS_BY_USER_TOTAL.clear()
    metrics_utils.SKY_APISERVER_REQUEST_REJECTIONS_TOTAL.clear()


# ─────────────────────────────────────────────────────────────────────────
# WorkspaceUsageCollector tests
# ─────────────────────────────────────────────────────────────────────────


def _make_cluster_row(*,
                      workspace,
                      user_hash,
                      status_name,
                      cloud_str,
                      cpus='4',
                      memory='16',
                      disk_size=100,
                      accelerators=None,
                      launched_nodes=1,
                      cost_per_hour=2.5,
                      name='c',
                      is_managed=False):
    """Build a fake cluster dict matching the shape returned by
    global_user_state.get_clusters().

    Status is a stub object exposing .name; cloud is a stub whose str()
    returns ``cloud_str``; launched_resources is a MagicMock with the
    fields the collector reads.
    """

    class _StatusStub:

        def __init__(self, name):
            self.name = name

    class _CloudStub:

        def __init__(self, name):
            self._name = name

        def __str__(self):
            return self._name

    status_obj = _StatusStub(status_name)
    cloud_obj = _CloudStub(cloud_str)

    launched_resources = MagicMock()
    launched_resources.cloud = cloud_obj
    launched_resources.cpus = cpus
    launched_resources.memory = memory
    launched_resources.disk_size = disk_size
    launched_resources.accelerators = accelerators
    launched_resources.get_cost.return_value = cost_per_hour

    handle = MagicMock()
    handle.launched_resources = launched_resources
    handle.launched_nodes = launched_nodes

    return {
        'name': name,
        'workspace': workspace,
        'user_hash': user_hash,
        'user_name': 'whoever',
        'status': status_obj,
        'handle': handle,
        'is_managed': is_managed,
        'node_names': [],
    }


def _collect_to_dict(collector):
    """Run collector.collect() and return {metric_name: {labels_tuple: value}}."""
    out = {}
    for mf in collector.collect():
        for sample in mf.samples:
            # sample is a NamedTuple (name, labels, value, timestamp, exemplar)
            key = tuple(sorted(sample.labels.items()))
            out.setdefault(sample.name, {})[key] = sample.value
    return out


def test_workspace_usage_collector_counts_by_workspace_user_status_cloud():
    """Counts emit one row per (workspace, user, status, cloud) group."""
    clusters = [
        _make_cluster_row(workspace='ws-a',
                          user_hash='u1',
                          status_name='UP',
                          cloud_str='AWS'),
        _make_cluster_row(workspace='ws-a',
                          user_hash='u1',
                          status_name='UP',
                          cloud_str='AWS'),
        _make_cluster_row(workspace='ws-a',
                          user_hash='u2',
                          status_name='UP',
                          cloud_str='GCP'),
        _make_cluster_row(workspace='ws-b',
                          user_hash='u1',
                          status_name='STOPPED',
                          cloud_str='AWS'),
    ]
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    counts = samples['sky_clusters_count']
    # 2 clusters in ws-a/u1/UP/AWS, 1 in ws-a/u2/UP/GCP, 1 in ws-b/u1/STOPPED/AWS
    # All are kind="cluster" (name 'c', not managed/controller).
    assert counts[(('cloud', 'AWS'), ('kind', 'cluster'), ('status', 'UP'),
                   ('user', 'u1'), ('workspace', 'ws-a'))] == 2.0
    assert counts[(('cloud', 'GCP'), ('kind', 'cluster'), ('status', 'UP'),
                   ('user', 'u2'), ('workspace', 'ws-a'))] == 1.0
    assert counts[(('cloud', 'AWS'), ('kind', 'cluster'), ('status', 'STOPPED'),
                   ('user', 'u1'), ('workspace', 'ws-b'))] == 1.0


def test_workspace_usage_collector_gpus_only_for_up_clusters():
    """STOPPED clusters do not contribute to gpus_in_flight."""
    clusters = [
        # UP — counted
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          accelerators={'H100': 8},
                          launched_nodes=2),
        # STOPPED — excluded
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='STOPPED',
                          cloud_str='AWS',
                          accelerators={'H100': 8},
                          launched_nodes=2),
    ]
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    gpu_key = (('cloud', 'AWS'), ('gpu_type', 'H100'), ('kind', 'cluster'),
               ('user', 'u'), ('workspace', 'ws'))
    # 8 H100 × 2 nodes from the UP cluster only.
    assert samples['sky_clusters_gpus_in_flight'][gpu_key] == 16.0


def test_workspace_usage_collector_gpus_sum_over_nodes():
    """GPUs aggregate by gpu_type and multiply by launched_nodes."""
    clusters = [
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          accelerators={'H100': 8},
                          launched_nodes=4),
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          accelerators={'H100': 8},
                          launched_nodes=2),
    ]
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    gpu_key = (('cloud', 'AWS'), ('gpu_type', 'H100'), ('kind', 'cluster'),
               ('user', 'u'), ('workspace', 'ws'))
    # 8 H100 × (4 + 2) nodes = 48
    assert samples['sky_clusters_gpus_in_flight'][gpu_key] == 48.0


def test_workspace_usage_collector_counts_tpu_slices_once():
    """A multi-host TPU slice on Kubernetes has one pod per VM, while
    launched_resources describes the whole slice: count its chips once."""
    from sky import resources as resources_lib
    clusters = []
    for accelerators, kwargs, launched_nodes in [
        ('tpu-v6e-8', {
            'accelerator_args': {
                'multi_host': True
            }
        }, 2),
        ('tpu-v6e-16', {}, 8),
    ]:
        row = _make_cluster_row(workspace='ws',
                                user_hash='u',
                                status_name='UP',
                                cloud_str='Kubernetes',
                                launched_nodes=launched_nodes)
        row['handle'].launched_resources = resources_lib.Resources(
            infra='k8s/ctx', accelerators=accelerators, **kwargs)
        clusters.append(row)
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    gpus = {
        dict(key)['gpu_type']: value
        for key, value in samples['sky_clusters_gpus_in_flight'].items()
    }
    # One tpu-v6e-8 slice on 2 pods, and two tpu-v6e-16 slices on 8 pods.
    # The count is per slice, as for the same request on GCP.
    assert gpus == {'tpu-v6e-8': 1.0, 'tpu-v6e-16': 2.0}


def test_workspace_usage_collector_cpu_only_cluster_emits_no_gpu():
    """Clusters without accelerators emit no sky_clusters_gpus_in_flight row."""
    clusters = [
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          accelerators=None,
                          launched_nodes=1),
    ]
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    assert samples.get('sky_clusters_gpus_in_flight', {}) == {}


def test_workspace_usage_collector_null_labels_default():
    """Null workspace → 'default'; null user/cloud → empty string."""
    clusters = [
        _make_cluster_row(workspace=None,
                          user_hash=None,
                          status_name='UP',
                          cloud_str=''),
    ]
    # Override cloud to be None (the helper always sets one).
    clusters[0]['handle'].launched_resources.cloud = None
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    counts = samples['sky_clusters_count']
    # workspace defaulted to 'default'; user and cloud are empty.
    assert counts[(('cloud', ''), ('kind', 'cluster'), ('status', 'UP'),
                   ('user', ''), ('workspace', 'default'))] == 1.0


def test_workspace_usage_collector_kind_label():
    """Clusters are classified cluster / managed_job / controller."""
    clusters = [
        # Plain sky launch cluster.
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          name='my-cluster'),
        # Managed-job backing cluster.
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          name='managed-x',
                          is_managed=True),
    ]
    with patch('sky.global_user_state.get_clusters', return_value=clusters):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    counts = samples['sky_clusters_count']
    assert counts[(('cloud', 'AWS'), ('kind', 'cluster'), ('status', 'UP'),
                   ('user', 'u'), ('workspace', 'ws'))] == 1.0
    assert counts[(('cloud', 'AWS'), ('kind', 'managed_job'), ('status', 'UP'),
                   ('user', 'u'), ('workspace', 'ws'))] == 1.0


def test_workspace_usage_collector_kind_controller():
    """A controller cluster name classifies as kind='controller'."""
    clusters = [
        _make_cluster_row(workspace='ws',
                          user_hash='u',
                          status_name='UP',
                          cloud_str='AWS',
                          name='sky-jobs-controller-abc'),
    ]
    with patch('sky.global_user_state.get_clusters', return_value=clusters), \
         patch('sky.utils.controller_utils.Controllers.from_name',
               return_value=object()):
        collector = metrics.WorkspaceUsageCollector()
        samples = _collect_to_dict(collector)

    counts = samples['sky_clusters_count']
    assert counts[(('cloud', 'AWS'), ('kind', 'controller'), ('status', 'UP'),
                   ('user', 'u'), ('workspace', 'ws'))] == 1.0


def test_workspace_usage_collector_cache_ttl():
    """Within the cache TTL, _compute() is not called a second time."""
    with patch('sky.global_user_state.get_clusters',
               return_value=[]) as mock_get:
        collector = metrics.WorkspaceUsageCollector()
        # First scrape triggers compute.
        list(collector.collect())
        assert mock_get.call_count == 1
        # Immediate second scrape hits the cache.
        list(collector.collect())
        assert mock_get.call_count == 1


def test_managed_jobs_collector_advances_timestamp_on_failure():
    """A failing _refresh() must still advance _last_scrape_time so the
    broken query backs off for the cache TTL instead of retrying every
    scrape (retry-storm regression guard)."""
    with patch('sky.jobs.state.get_status_counts_by_workspace_user_cloud',
               side_effect=RuntimeError('db down')) as mock_q:
        collector = metrics.ManagedJobsCollector()
        list(collector.collect())
        assert mock_q.call_count == 1
        # Second immediate scrape must NOT re-query — timestamp advanced
        # even though the first refresh raised.
        list(collector.collect())
        assert mock_q.call_count == 1


# ─────────────────────────────────────────────────────────────────────────
# ManagedJobsCollector tests
# ─────────────────────────────────────────────────────────────────────────


def test_managed_jobs_collector_emits_workspace_user_status_cloud():
    """One series per (workspace, user, status, cloud) — includes both
    active and terminal statuses (the SQL helper no longer filters)."""
    rows = [
        # (workspace, user_hash, cloud, status, count)
        ('ws-a', 'u1', 'AWS', 'ManagedJobStatus.RUNNING', 3),
        ('ws-a', 'u1', 'GCP', 'ManagedJobStatus.RUNNING', 2),
        # Pre-cloud-assignment status — cloud is NULL in DB.
        ('ws-a', 'u1', None, 'ManagedJobStatus.PENDING', 1),
        # Terminal statuses are also included — operators want
        # success/failure visibility (FAR Slack item 3).
        ('ws-a', 'u1', 'AWS', 'ManagedJobStatus.SUCCEEDED', 12),
        ('ws-a', 'u1', 'AWS', 'ManagedJobStatus.FAILED', 2),
    ]
    with patch('sky.jobs.state.get_status_counts_by_workspace_user_cloud',
               return_value=rows):
        collector = metrics.ManagedJobsCollector()
        samples = _collect_to_dict(collector)

    counts = samples['sky_managed_jobs_count']
    # Active states.
    assert counts[(('cloud', 'AWS'), ('status', 'ManagedJobStatus.RUNNING'),
                   ('user', 'u1'), ('workspace', 'ws-a'))] == 3.0
    assert counts[(('cloud', 'GCP'), ('status', 'ManagedJobStatus.RUNNING'),
                   ('user', 'u1'), ('workspace', 'ws-a'))] == 2.0
    assert counts[(('cloud', ''), ('status', 'ManagedJobStatus.PENDING'),
                   ('user', 'u1'), ('workspace', 'ws-a'))] == 1.0
    # Terminal states surfaced too.
    assert counts[(('cloud', 'AWS'), ('status', 'ManagedJobStatus.SUCCEEDED'),
                   ('user', 'u1'), ('workspace', 'ws-a'))] == 12.0
    assert counts[(('cloud', 'AWS'), ('status', 'ManagedJobStatus.FAILED'),
                   ('user', 'u1'), ('workspace', 'ws-a'))] == 2.0


def test_managed_jobs_collector_handles_empty_db():
    with patch('sky.jobs.state.get_status_counts_by_workspace_user_cloud',
               return_value=[]):
        collector = metrics.ManagedJobsCollector()
        samples = _collect_to_dict(collector)
    # Metric family exists, just with no rows.
    assert samples.get('sky_managed_jobs_count', {}) == {}


def test_sqlite_db_size_collector_no_files(tmp_path, monkeypatch):
    """No SQLite files on disk (e.g. Postgres backend) -> no series."""
    monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))
    collector = metrics.SqliteDBSizeCollector()
    samples = _collect_to_dict(collector)
    assert samples.get('sky_apiserver_sqlite_db_size_bytes', {}) == {}


def test_sqlite_db_size_collector_reports_existing_dbs(tmp_path, monkeypatch):
    """Existing DB files are reported with WAL/SHM sidecars included."""
    monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))
    sky_dir = tmp_path / '.sky'
    (sky_dir / 'api_server').mkdir(parents=True)
    (sky_dir / 'state.db').write_bytes(b'x' * 100)
    # WAL/SHM sidecars count toward the db's footprint.
    (sky_dir / 'state.db-wal').write_bytes(b'x' * 40)
    (sky_dir / 'state.db-shm').write_bytes(b'x' * 10)
    (sky_dir / 'spot_jobs.db').write_bytes(b'x' * 7)
    (sky_dir / 'api_server' / 'requests.db').write_bytes(b'x' * 55)
    # A sidecar without its main file must not create a series.
    (sky_dir / 'config.db-wal').write_bytes(b'x' * 5)

    collector = metrics.SqliteDBSizeCollector()
    sizes = _collect_to_dict(collector)['sky_apiserver_sqlite_db_size_bytes']

    assert sizes == {
        (('db', 'state'),): 150.0,
        (('db', 'spot_jobs'),): 7.0,
        (('db', 'requests'),): 55.0,
    }


# ── ResilientCollector ──────────────────────────────────────────────


class _ControlledCollector:
    """Collector whose behavior on each collect() call is scripted.

    Script entries: ``'ok:<value>'`` yields a gauge with that value,
    ``'hang'`` blocks until ``release`` is set (then yields 0.0),
    ``'raise'`` raises. The last entry repeats for further calls.
    """

    def __init__(self, script):
        self._script = script
        self.calls = 0
        self.hang_started = threading.Event()
        self.release = threading.Event()

    def collect(self):
        action = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        value = 0.0
        if action == 'hang':
            self.hang_started.set()
            self.release.wait(timeout=30)
        elif action == 'raise':
            raise RuntimeError('scripted failure')
        else:
            value = float(action.split(':', 1)[1])
        family = prom_core.GaugeMetricFamily('test_resilient_gauge', 'test')
        family.add_metric([], value)
        yield family


def _wait_until(predicate, timeout=10.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _gauge_value(families):
    for family in families:
        for sample in family.samples:
            if sample.name == 'test_resilient_gauge':
                return sample.value
    return None


def test_resilient_collector_scrape_not_blocked_by_hung_refresh():
    wrapped = _ControlledCollector(['hang'])
    collector = metrics.ResilientCollector(wrapped, ttl_seconds=0)
    try:
        start = time.time()
        assert not list(collector.collect())
        assert time.time() - start < 5.0
        assert _wait_until(wrapped.hang_started.is_set)
        # Repeated scrapes while the refresh is hung neither block nor
        # stack additional refreshes (single in-flight).
        for _ in range(5):
            assert not list(collector.collect())
        assert wrapped.calls == 1
    finally:
        wrapped.release.set()
    # Once the hung refresh finally returns, its data is served.
    assert _wait_until(lambda: _gauge_value(collector.collect()) is not None)


def test_resilient_collector_serves_stale_snapshot_while_hung():
    wrapped = _ControlledCollector(['ok:1', 'hang'])
    collector = metrics.ResilientCollector(wrapped, ttl_seconds=0)
    try:
        list(collector.collect())  # Triggers the first (successful) refresh.
        assert _wait_until(lambda: collector.last_success_time() > 0)
        # This scrape serves the snapshot and triggers the hanging refresh.
        assert _gauge_value(collector.collect()) == 1.0
        assert _wait_until(wrapped.hang_started.is_set)
        # Stale-but-served while hung; last success does not advance.
        assert _gauge_value(collector.collect()) == 1.0
        assert wrapped.calls == 2
    finally:
        wrapped.release.set()


def test_resilient_collector_refresh_error_keeps_snapshot_and_retries():
    wrapped = _ControlledCollector(['ok:1', 'raise', 'ok:2'])
    collector = metrics.ResilientCollector(wrapped, ttl_seconds=0)
    list(collector.collect())
    assert _wait_until(lambda: collector.last_success_time() > 0)
    first_success = collector.last_success_time()
    list(collector.collect())  # Triggers the failing refresh.
    assert _wait_until(lambda: wrapped.calls == 2)
    # The failure left the old snapshot in place and did not advance the
    # success time. Checked before the next collect(): that one triggers
    # the recovering refresh, which may advance the success time at any
    # point after it.
    assert collector.last_success_time() == first_success
    assert _gauge_value(collector.collect()) == 1.0
    # The previous collect() already triggered the third (recovering)
    # refresh; the in-flight flag was not left stuck by the failure.
    assert _wait_until(lambda: _gauge_value(collector.collect()) == 2.0)


def test_resilient_collector_describe_never_calls_collect():

    class _NoDescribe:

        def __init__(self):
            self.collected = False

        def collect(self):
            self.collected = True
            yield prom_core.GaugeMetricFamily('x', 'x')

    wrapped = _NoDescribe()
    collector = metrics.ResilientCollector(wrapped)
    assert not list(collector.describe())
    assert not wrapped.collected
    # With a wrapped describe(), it is delegated.
    described = metrics.ResilientCollector(_ControlledCollector(['ok:1']))
    described._wrapped.describe = lambda: iter(
        [prom_core.GaugeMetricFamily('described', 'd')])
    assert [f.name for f in described.describe()] == ['described']


def test_collector_health_active_flips_on_staleness():
    wrapped = _ControlledCollector(['ok:1', 'hang'])
    collector = metrics.ResilientCollector(wrapped,
                                           ttl_seconds=0,
                                           max_staleness_seconds=0.2)
    health = metrics.CollectorHealthCollector()

    def health_samples():
        samples = {}
        for family in health.collect():
            for sample in family.samples:
                samples[sample.name] = sample.value
        return samples

    with patch.object(metrics, '_resilient_collectors', [collector]):
        try:
            # Never refreshed yet: inactive, zero timestamp.
            samples = health_samples()
            assert samples['sky_apiserver_metrics_collector_active'] == 0.0
            assert samples[
                'sky_apiserver_metrics_collector_last_success_timestamp_'
                'seconds'] == 0.0
            list(collector.collect())
            assert _wait_until(lambda: collector.last_success_time() > 0)
            samples = health_samples()
            assert samples['sky_apiserver_metrics_collector_active'] == 1.0
            # Trigger the hanging refresh and outwait max_staleness.
            list(collector.collect())
            assert _wait_until(wrapped.hang_started.is_set)
            assert _wait_until(lambda: health_samples()[
                'sky_apiserver_metrics_collector_active'] == 0.0)
        finally:
            wrapped.release.set()


def test_multiproc_collector_wrapped_once_and_shared(tmp_path):
    """The multiprocess merge is wrapped, and shared across scrapes."""
    with patch.object(metrics, '_multiproc_collector', None), \
         patch.object(metrics, '_resilient_collectors', []), \
         patch.dict(os.environ,
                    {'PROMETHEUS_MULTIPROC_DIR': str(tmp_path)}):
        first = metrics._get_multiproc_collector()
        second = metrics._get_multiproc_collector()

        assert first is second
        assert isinstance(first, metrics.ResilientCollector)
        assert isinstance(first._wrapped, multiprocess.MultiProcessCollector)
        assert metrics._resilient_collectors == [first]


def test_wrap_collector_dedupes_health_names():
    with patch.object(metrics, '_resilient_collectors', []):
        first = metrics._wrap_collector(_ControlledCollector(['ok:1']))
        second = metrics._wrap_collector(_ControlledCollector(['ok:1']))
        assert first.name == '_ControlledCollector'
        assert second.name == '_ControlledCollector-2'


def test_metrics_endpoint_responsive_with_hung_plugin_collector():
    """A plugin collector hung on its data source (e.g. DB outage) must
    not hang the /metrics scrape: the endpoint responds promptly and the
    health gauge reports the collector as inactive."""
    if 'PROMETHEUS_MULTIPROC_DIR' in os.environ:
        del os.environ['PROMETHEUS_MULTIPROC_DIR']
    hung = _ControlledCollector(['hang'])
    metrics.register_plugin_collector(hung)
    wrapper = metrics._plugin_collectors[-1]
    try:
        start = time.time()
        response = metrics.metrics()
        elapsed = time.time() - start
        assert response.status_code == 200
        assert elapsed < 10.0
        assert _wait_until(hung.hang_started.is_set)
        body = metrics.metrics().body.decode()
        assert ('sky_apiserver_metrics_collector_active'
                '{collector="_ControlledCollector"} 0.0') in body
    finally:
        hung.release.set()
        prom.REGISTRY.unregister(wrapper)
        metrics._plugin_collectors.remove(wrapper)
        metrics._resilient_collectors.remove(wrapper)


def _live_thread_named(name):
    for thread in threading.enumerate():
        if thread.name == name:
            return thread
    return None


def test_start_metrics_server_serves_from_its_own_thread(monkeypatch):
    """The metrics app must be served from a thread, hence an event loop,
    of its own.

    A sync endpoint is dispatched through the serving loop's *default*
    anyio thread limiter, so sharing a loop with the API server's
    background daemons makes a scrape queue behind however much
    ``anyio`` thread work they have outstanding -- enough to push it past
    the Prometheus scrape timeout and flap the target to ``up == 0``.
    Keeping the server on a private thread is what decouples them, so
    assert on the thread rather than only on the response.
    """
    monkeypatch.delenv('PROMETHEUS_MULTIPROC_DIR', raising=False)
    # Port 0: let the kernel pick, then read the bound port back, so the
    # test cannot lose a race for a hardcoded port.
    server = metrics.start_metrics_server('127.0.0.1', 0)
    try:
        assert _wait_until(lambda: server.started), 'server never started'
        thread = _live_thread_named('metrics-server')
        assert thread is not None, 'no dedicated metrics-server thread'
        assert thread is not threading.main_thread()

        port = server.servers[0].sockets[0].getsockname()[1]
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/metrics',
                                    timeout=30) as response:
            body = response.read()
            assert response.status == 200
            assert response.headers['content-type'] == CONTENT_TYPE_LATEST
        assert body  # the collectors produced something
    finally:
        metrics.stop_metrics_server()
    assert _wait_until(lambda: not thread.is_alive()), 'thread did not exit'


def test_stop_metrics_server_without_start_is_noop():
    """Shutdown runs unconditionally, including when metrics are disabled
    and no server was ever started."""
    saved = metrics._metrics_server
    metrics._metrics_server = None
    try:
        metrics.stop_metrics_server()
    finally:
        metrics._metrics_server = saved


def test_metrics_server_reports_a_bind_failure(monkeypatch):
    """A metrics server that never came up must say so.

    uvicorn answers an unbindable port with sys.exit(1), i.e. SystemExit,
    which is not an Exception and which threading.excepthook drops
    silently -- so the thread would just vanish and the scrape target
    would look down for no stated reason.
    """
    monkeypatch.delenv('PROMETHEUS_MULTIPROC_DIR', raising=False)
    blocker = socket.socket()
    blocker.bind(('127.0.0.1', 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    try:
        with patch.object(metrics, 'logger') as mock_logger:
            server = metrics.start_metrics_server('127.0.0.1', port)
            assert _wait_until(lambda: _live_thread_named('metrics-server') is
                               None), ('thread outlived the failed bind')
            assert not server.started
            assert mock_logger.error.called, 'bind failure was not reported'
    finally:
        blocker.close()


# ── multiprocess gauge modes ────────────────────────────────────────


def test_no_gauge_defaults_to_all_multiprocess_mode():
    """'all' keeps serving a dead process's last value forever.

    It also writes gauge_all_<pid>.db, which mark_process_dead() does not
    reclaim, so the directory /metrics merges grows with every process the
    server has ever spawned. Fleet-wide totals want 'livesum'; per-pid
    series want 'liveall'.
    """
    offenders = sorted(name for name, obj in vars(metrics_utils).items()
                       if isinstance(obj, prom.Gauge) and
                       getattr(obj, '_multiprocess_mode', None) == 'all')
    assert not offenders, (
        f'Gauges left on the default multiprocess_mode="all": {offenders}')


# ── nothing may block the loop that serves /metrics ─────────────────


def _slow_prologue(started, release, result=((), ()), timeout=30):
    """A federation refresh that blocks until released.

    `timeout` bounds the block so a test whose release lands after the
    measurement -- the inline control arm below cannot set it until the
    fetch it is blocking returns -- costs that long and not the default.
    """

    def prologue():
        started.set()
        release.wait(timeout)
        return (list(result[0]), list(result[1]))

    return prologue


def _single_gauge_value(gauge):
    """Value of an unlabelled gauge (_gauge_value is name-specific)."""
    for family in gauge.collect():
        for sample in family.samples:
            return sample.value
    return None


def test_federation_refresh_runs_off_the_event_loop():
    """The config reload / kubeconfig read must happen on another thread."""
    targets = metrics._FederationTargets()
    ran_on = []

    def prologue():
        ran_on.append(threading.current_thread())
        return (['ctx-a'], ['slurm-a'])

    with patch.object(targets, '_prologue', prologue):
        thread = targets.start_refresh_if_idle()
        assert thread is not None
        thread.join(timeout=10)

    assert ran_on, 'refresh never ran'
    assert ran_on[0] is not threading.main_thread(), (
        'the refresh ran on the thread driving the event loop')
    assert targets.snapshot()[0] == ['ctx-a']


def test_federation_scrape_does_not_wait_for_a_slow_refresh():
    """A refresh slower than the scrape interval must still leave the routes
    federating something.

    Both federation routes are scraped every 60s with a 45s timeout. If a
    scrape waited for the refresh, a refresh in that 45-60s band would be
    cancelled by Prometheus on every single scrape -- each one starting a
    fresh attempt that finishes just in time to be discarded -- so the
    routes would federate nothing for as long as it lasted, and the cached
    snapshot would never be reached because two scrapes never overlap.
    """
    targets = metrics._FederationTargets()
    started = threading.Event()
    release = threading.Event()

    # Prime a snapshot, the way server start-up does.
    with patch.object(targets, '_prologue', lambda: (['ctx-a'], [])):
        targets.start_refresh_if_idle().join(timeout=10)
    assert targets.snapshot() == (['ctx-a'], [])

    with patch.object(targets, '_prologue',
                      _slow_prologue(started, release, (['ctx-b'], []))):
        # A scrape asks for the slow refresh and must not wait for it.
        begin = time.monotonic()
        targets.start_refresh_if_idle()
        assert _wait_until(started.is_set), 'refresh never started'

        for _ in range(3):
            assert targets.snapshot() == ([
                'ctx-a'
            ], []), ('a scrape was served an empty list while a refresh was '
                     'in flight')
        elapsed = time.monotonic() - begin
        assert elapsed < 5.0, f'the scrape path waited {elapsed:.1f}s'
        release.set()
        assert _wait_until(lambda: targets.snapshot() == (['ctx-b'], []))


def test_federation_refresh_is_single_flight():
    """A scrape landing during a refresh must not start a second one.

    Otherwise a refresh hung on an unreachable database would add one stuck
    thread per scrape and eventually starve the executor the port-forwards
    run in.
    """
    targets = metrics._FederationTargets()
    started = threading.Event()
    release = threading.Event()
    prologue = _slow_prologue(started, release, (['fresh'], []))
    calls = []

    def counting_prologue():
        calls.append(1)
        return prologue()

    with patch.object(targets, '_prologue', counting_prologue):
        first = targets.start_refresh_if_idle()
        assert first is not None
        assert _wait_until(started.is_set), 'refresh never started'

        assert targets.start_refresh_if_idle() is None, (
            'a second refresh was started')
        assert len(calls) == 1

        release.set()
        first.join(timeout=10)
        assert len(calls) == 1
    assert targets.snapshot() == (['fresh'], [])


def test_federation_refresh_failure_keeps_the_previous_snapshot():
    """A failed refresh must release the guard and keep the last list.

    Publishing an empty snapshot instead would make every cluster's series
    vanish at once, which is worse than a stale list; the freshness gauge is
    what reports the staleness.
    """
    targets = metrics._FederationTargets()
    with patch.object(targets, '_prologue', lambda: (['ctx-a'], [])):
        targets.start_refresh_if_idle().join(timeout=10)

    def failing_prologue():
        raise RuntimeError('config database is unreachable')

    with patch.object(targets, '_prologue', failing_prologue):
        targets.start_refresh_if_idle().join(timeout=10)
        assert not targets._refreshing, 'the guard was not released'
        # A scrape landing now is still served the previous list.
        assert targets.snapshot() == (['ctx-a'],
                                      []), ('lost the previous snapshot')

    # And a later good refresh still gets through.
    with patch.object(targets, '_prologue', lambda: (['ctx-b'], [])):
        assert _wait_until(lambda: targets.start_refresh_if_idle() is not None)
        assert _wait_until(lambda: targets.snapshot() == (['ctx-b'], []))


def test_federation_refresh_publishes_its_freshness(monkeypatch):
    """A refresh that stops completing leaves the routes on a frozen list
    while the loop, /metrics and the scrape all stay healthy. The timestamp
    is the only thing that says so, so it must advance on success and not on
    failure."""
    monkeypatch.setattr(metrics_utils, 'METRICS_ENABLED', True)
    gauge = (metrics_utils.
             SKY_APISERVER_FEDERATION_TARGETS_LAST_SUCCESS_TIMESTAMP_SECONDS)
    targets = metrics._FederationTargets()

    before = time.time()
    with patch.object(targets, '_prologue', lambda: (['ctx'], [])):
        targets.start_refresh_if_idle().join(timeout=10)
    published = _single_gauge_value(gauge)
    assert published is not None and published >= before, (
        'success did not advance the timestamp')

    def failing_prologue():
        raise RuntimeError('config database is unreachable')

    with patch.object(targets, '_prologue', failing_prologue):
        targets.start_refresh_if_idle().join(timeout=10)
    assert _single_gauge_value(gauge) == published, (
        'a failed refresh advanced the freshness timestamp')


def test_federation_refresh_reload_is_visible_on_the_loop(
        monkeypatch, tmp_path):
    """The config the refresh loads must be the config the loop then reads.

    This is the assumption the whole off-thread design rests on, and nothing
    else in the suite exercises it: the other tests patch _prologue, so they
    never run the real reload. If a future change ran the refresh under a
    copied *and cloned* context (SkyPilotContext.copy() does deepcopy the
    config context), every one of them would stay green while
    _get_prometheus_target() and the Slurm URLs silently reverted to the
    start-up snapshot.
    """
    config = tmp_path / 'server-config.yaml'
    config.write_text('metrics:\n  prometheus:\n    namespace: sentinel-ns\n')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(config))
    try:
        targets = metrics._FederationTargets()
        # The real _prologue, hence the real reload_config(), on the thread.
        thread = targets.start_refresh_if_idle()
        assert thread is not None
        thread.join(timeout=30)
        assert not thread.is_alive(), 'refresh did not finish'

        # Read back from this thread, the way the routes do after the
        # refresh publishes.
        namespace, _, _ = metrics_utils._get_prometheus_target()
        assert namespace == 'sentinel-ns', (
            f'the loop thread sees {namespace!r}, not the config the refresh '
            f'loaded; the reload did not land where the loop reads it')
    finally:
        monkeypatch.undo()
        skypilot_config.reload_config()


@pytest.mark.parametrize('prologue_off_loop', [True, False])
def test_gpu_metrics_prologue_does_not_hold_off_the_metrics_scrape(
        monkeypatch, prologue_off_loop):
    """/metrics must answer while /gpu-metrics is stuck in its prologue.

    Both routes are served by one uvicorn worker on one event loop, so a
    synchronous call in the federation handler is not just that route's
    problem: while the loop is blocked, /metrics is not even read off the
    socket, and at 20s (the chart's scrape_timeout) the target flaps to
    up == 0 -- hiding exactly the outage the metrics are needed for.

    The prologue_off_loop=False arm is the control: it restores the
    pre-fix shape (prologue inline on the loop) and asserts the harness
    can actually see the blocking. Without it a passing test would prove
    nothing.
    """
    monkeypatch.delenv('PROMETHEUS_MULTIPROC_DIR', raising=False)
    block_seconds = 3.0
    started = threading.Event()
    release = threading.Event()
    prologue = _slow_prologue(started, release, timeout=block_seconds)

    targets = metrics._FEDERATION_TARGETS
    monkeypatch.setattr(targets, '_prologue', prologue)
    if not prologue_off_loop:

        def inline_snapshot():
            return targets._prologue()

        monkeypatch.setattr(targets, 'snapshot', inline_snapshot)
        monkeypatch.setattr(targets, 'start_refresh_if_idle', lambda: None)

    def fetch(port, path, timeout):
        with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}',
                                    timeout=timeout) as response:
            return response.status

    server = metrics.start_metrics_server('127.0.0.1', 0)
    federation = None
    try:
        assert _wait_until(lambda: server.started), 'server never started'
        port = server.servers[0].sockets[0].getsockname()[1]

        federation = threading.Thread(target=fetch,
                                      args=(port, '/gpu-metrics', 60),
                                      daemon=True)
        federation.start()
        assert _wait_until(started.is_set), 'prologue never started'

        begin = time.monotonic()
        assert fetch(port, '/metrics', 60) == 200
        elapsed = time.monotonic() - begin
    finally:
        release.set()
        if federation is not None:
            federation.join(timeout=60)
        metrics.stop_metrics_server()

    if prologue_off_loop:
        assert elapsed < block_seconds / 3, (
            f'/metrics took {elapsed:.2f}s while /gpu-metrics was in its '
            f'prologue')
    else:
        assert elapsed > block_seconds / 2, (
            f'/metrics answered in {elapsed:.2f}s with the prologue inline '
            f'on the loop; the harness cannot see blocking, so the other '
            f'arm proves nothing')


def test_metrics_loop_lag_has_its_own_metric(monkeypatch):
    """The metrics loop must not be blended into the request loops' series.

    sky_apiserver_event_loop_lag_seconds has no label to tell one loop from
    another and APIServerEventLoopLagHigh is keyed on it, so feeding a
    second loop into it would change what that alert means.
    """
    request_loops = metrics_utils.SKY_APISERVER_EVENT_LOOP_LAG_SECONDS
    metrics_loop = metrics_utils.SKY_APISERVER_METRICS_LOOP_LAG_SECONDS
    assert metrics_loop is not request_loops

    # The observer is gated on METRICS_ENABLED, which is off by default.
    monkeypatch.setattr(metrics_utils, 'METRICS_ENABLED', True)
    observe = metrics._metrics_loop_lag_observer()
    before = _histogram_count(request_loops)
    observe(0.25)

    samples = {
        sample.name: sample.value for metric in metrics_loop.collect()
        for sample in metric.samples
    }
    assert samples['sky_apiserver_metrics_loop_lag_seconds_count'] >= 1.0
    assert samples['sky_apiserver_metrics_loop_lag_seconds_sum'] >= 0.25
    assert _histogram_count(request_loops) == before, (
        'the metrics loop was recorded into the request loops\' series')


def _histogram_count(histogram):
    for metric in histogram.collect():
        for sample in metric.samples:
            if sample.name.endswith('_count'):
                return sample.value
    return 0.0


def test_federation_targets_leave_out_known_unreachable_contexts(monkeypatch):
    """A context a registered check names is neither federated nor probed for
    being the local cluster."""
    monkeypatch.setattr(
        metrics.kubernetes_utils, '_CONTEXT_UNREACHABLE_CHECKS',
        [lambda context: 'proxy is down' if context == 'down' else None])
    monkeypatch.setattr(metrics.skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(metrics.core, 'get_every_workspace_contexts',
                        lambda: ['up', 'down'])
    split = MagicMock(return_value=([], ['up']))
    monkeypatch.setattr(metrics.metrics_utils, 'split_local_remote_contexts',
                        split)
    monkeypatch.setattr(metrics.metrics_utils, 'get_slurm_metrics_clusters',
                        lambda: [])
    assert metrics._FederationTargets()._prologue() == (['up'], [])
    split.assert_called_once_with(['up'])


def test_process_monitor_reports_the_peak_rss_of_the_window(monkeypatch):
    """process_monitor reports the highest RSS seen in the current 30 s
    window, not only the latest 1 s sample, and starts over each window;
    the latest sample is kept separately."""
    mb = 1024 * 1024
    # RSS per 1 s sample: a spike at the second sample, then low again; the
    # last sample falls in a new 30 s window.
    samples = [300 * mb, 1800 * mb, 310 * mb, 305 * mb, 320 * mb]
    clock = {'now': 1000.0}
    stop = threading.Event()
    reported = []

    class FakeProcess:

        def memory_info(self):
            return types.SimpleNamespace(rss=samples[len(reported)])

        def cpu_times(self):
            return types.SimpleNamespace(user=0.0, system=0.0)

    def fake_sleep(_):
        reported.append((metrics.peak_rss_bytes, metrics.latest_rss_bytes))
        clock['now'] += 1 if len(reported) < len(samples) - 1 else 30
        if len(reported) == len(samples):
            stop.set()

    monkeypatch.setattr(metrics, 'peak_rss_bytes', 0)
    monkeypatch.setattr(metrics, 'latest_rss_bytes', 0)
    monkeypatch.setattr(metrics.psutil, 'Process', lambda pid: FakeProcess())
    monkeypatch.setattr(
        metrics, 'time',
        types.SimpleNamespace(time=lambda: clock['now'], sleep=fake_sleep))
    metrics.process_monitor('worker:test', stop)
    # The window peak keeps the spike; the latest sample does not.
    assert [peak for peak, _ in reported
           ] == [300 * mb, 1800 * mb, 1800 * mb, 1800 * mb, 320 * mb]
    assert [latest for _, latest in reported] == samples


def test_gpu_metrics_passes_the_snapshot_to_slurm_federation(monkeypatch):
    """The sibling filter reuses the snapshot instead of enumerating the
    Slurm clusters again on the event loop."""
    targets = metrics._FEDERATION_TARGETS
    monkeypatch.setattr(targets, 'snapshot', lambda: ([], ['c1', 'c2']))
    monkeypatch.setattr(targets, 'start_refresh_if_idle', lambda: None)
    fetch = AsyncMock(return_value='')
    monkeypatch.setattr(metrics.metrics_utils, 'get_metrics_for_slurm_cluster',
                        fetch)

    asyncio.run(metrics.gpu_metrics(_http_request('/gpu-metrics')))

    assert [c.args[0] for c in fetch.call_args_list] == ['c1', 'c2']
    assert all(
        c.kwargs['federated'] == ['c1', 'c2'] for c in fetch.call_args_list)


# ── memory breakdown ────────────────────────────────────────────────


def _clone_gauge(gauge):
    """A gauge like `gauge`, created under the current ValueClass."""
    # pylint: disable=protected-access
    return prom.Gauge(gauge._name,
                      gauge._documentation,
                      gauge._labelnames,
                      multiprocess_mode=gauge._multiprocess_mode,
                      registry=None)


def test_memory_breakdown_gauges_sum_over_live_processes(tmp_path, monkeypatch):
    """Without a pid label, each process's bytes and its 1 in the processes
    gauge are summed per type, and a dead process drops out."""
    monkeypatch.setenv('PROMETHEUS_MULTIPROC_DIR', str(tmp_path))
    current_pid = {'value': 1001}
    monkeypatch.setattr(
        prom_values, 'ValueClass',
        prom_values.MultiProcessValue(lambda: current_pid['value']))
    monkeypatch.setattr(
        metrics.metrics_utils, 'SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_BYTES',
        _clone_gauge(
            metrics_utils.SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_BYTES))
    monkeypatch.setattr(
        metrics.metrics_utils,
        'SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_PROCESSES',
        _clone_gauge(
            metrics_utils.SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_PROCESSES))
    mib = 1024 * 1024
    samples = {
        1001: ('worker:short', 'jemalloc', {
            'rss_anon': 400 * mib,
            'malloc_free': 50 * mib
        }),
        1002: ('worker:short', 'jemalloc', {
            'rss_anon': 900 * mib,
            'malloc_free': 300 * mib
        }),
        1003: ('server', 'jemalloc', {
            'rss_anon': 700 * mib
        }),
    }
    for pid, (process_type, allocator, values) in samples.items():
        current_pid['value'] = pid
        monkeypatch.setattr(metrics.memory_breakdown.SAMPLER,
                            'sample',
                            lambda a=allocator, v=values: (a, dict(v)))
        metrics._report_memory_breakdown(process_type)

    def value(name, **labels):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
        return registry.get_sample_value(
            f'sky_apiserver_process_memory_breakdown_{name}', labels)

    assert value('bytes', type='worker:short', kind='rss_anon') == 1300 * mib
    assert value('bytes', type='worker:short', kind='malloc_free') == 350 * mib
    assert value('processes', type='worker:short', allocator='jemalloc') == 2
    assert value('bytes', type='server', kind='rss_anon') == 700 * mib
    assert value('processes', type='server', allocator='jemalloc') == 1

    multiprocess.mark_process_dead(1002, str(tmp_path))
    assert value('bytes', type='worker:short', kind='rss_anon') == 400 * mib
    assert value('processes', type='worker:short', allocator='jemalloc') == 1


def test_memory_breakdown_gauges_have_no_pid_label():
    for gauge in (
            metrics_utils.SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_BYTES,
            metrics_utils.SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_PROCESSES):
        # pylint: disable=protected-access
        assert 'pid' not in gauge._labelnames
        assert gauge._multiprocess_mode == 'livesum'


def test_report_memory_breakdown_never_raises(monkeypatch):

    def broken_sample():
        raise RuntimeError('boom')

    monkeypatch.setattr(metrics.memory_breakdown.SAMPLER, 'sample',
                        broken_sample)
    metrics._report_memory_breakdown('worker:long')


@pytest.mark.parametrize('enabled', [True, False])
def test_process_monitor_samples_the_memory_breakdown_once_a_minute(
        monkeypatch, enabled):
    """The breakdown is sampled 5 s after start and then every 60 s, not at
    every 1 s RSS sample, and only with metrics enabled."""
    clock = {'now': 1000.0}
    stop = threading.Event()
    reported_at = []

    class FakeProcess:

        def memory_info(self):
            return types.SimpleNamespace(rss=1)

        def cpu_times(self):
            return types.SimpleNamespace(user=0.0, system=0.0)

    def fake_sleep(_):
        clock['now'] += 1
        if clock['now'] >= 1000 + 200:
            stop.set()

    monkeypatch.setattr(metrics.psutil, 'Process', lambda pid: FakeProcess())
    monkeypatch.setattr(
        metrics, 'time',
        types.SimpleNamespace(time=lambda: clock['now'], sleep=fake_sleep))
    monkeypatch.setattr(metrics.metrics_utils, 'METRICS_ENABLED', enabled)
    monkeypatch.setattr(
        metrics, '_report_memory_breakdown',
        lambda process_type: reported_at.append(clock['now'] - 1000))
    metrics.process_monitor('worker:short', stop)
    assert reported_at == ([5, 65, 125, 185] if enabled else [])
