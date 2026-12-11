"""Tests for Kubernetes adaptor."""

import concurrent.futures
import gc
import http.server
import logging
import os
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sky import skypilot_config
from sky.adaptors import kubernetes
from sky.server import common as server_common
from sky.utils import annotations


def _clear_refresh_interval_cache():
    """Clear the refresh interval env parse cache so tests can change the env."""
    kubernetes._get_kubeconfig_refresh_interval_seconds.cache_clear()  # pylint: disable=protected-access


@pytest.mark.parametrize(
    'ctor_name, api_func',
    [
        ('CoreV1Api', kubernetes.core_api),
        ('StorageV1Api', kubernetes.storage_api),
        ('RbacAuthorizationV1Api', kubernetes.auth_api),
        ('NetworkingV1Api', kubernetes.networking_api),
        ('CustomObjectsApi', kubernetes.custom_objects_api),
        ('AppsV1Api', kubernetes.apps_api),
        ('BatchV1Api', kubernetes.batch_api),
        ('CustomObjectsApi', kubernetes.custom_resources_api),
    ],
)
def test_typed_clients_cleanup(monkeypatch, ctor_name, api_func):
    """Verify typed client api_client.close() is called on GC."""
    api_client_mock = MagicMock()
    monkeypatch.setattr(kubernetes,
                        '_get_api_client',
                        lambda context=None: api_client_mock)
    monkeypatch.setattr(
        kubernetes.kubernetes.client,
        ctor_name,
        lambda api_client=None: SimpleNamespace(api_client=api_client),
    )
    obj = api_func()
    del obj
    annotations.clear_request_level_cache()
    gc.collect()

    assert api_client_mock.close.call_count == 1


def test_api_client_cleanup(monkeypatch):
    """Verify ApiClient.close() is called on GC."""
    instances = []

    class FakeApiClient:

        def __init__(self):
            self.close = MagicMock()
            instances.append(self)

    # Mock _get_api_client to return a FakeApiClient instance
    monkeypatch.setattr(kubernetes,
                        '_get_api_client',
                        lambda context=None: FakeApiClient())
    # Also mock the ApiClient class so isinstance checks work
    monkeypatch.setattr(kubernetes.kubernetes.client, 'ApiClient',
                        FakeApiClient)

    client = kubernetes.api_client()
    del client
    annotations.clear_request_level_cache()
    gc.collect()

    assert len(instances) == 1
    assert instances[0].close.call_count == 1


def test_watch_cleanup(monkeypatch):
    """Verify Watch.stop() and underlying api_client.close() are called."""
    api_client_mock = MagicMock()
    monkeypatch.setattr(kubernetes,
                        '_get_api_client',
                        lambda context=None: api_client_mock)

    class FakeWatch:

        def __init__(self, return_type=None):
            self._raw_return_type = return_type

    monkeypatch.setattr(kubernetes.kubernetes.watch, 'Watch', FakeWatch)

    w = kubernetes.watch()
    # Keep a handle to the underlying watch object so we can assert its
    # _api_client.close() was called on GC.
    underlying = w._client
    del w
    annotations.clear_request_level_cache()
    gc.collect()

    assert underlying._api_client.close.call_count == 1


def test_kubeconfig_refresh_interval_refreshes_client(monkeypatch):
    """When SKYPILOT_KUBECONFIG_REFRESH_INTERVAL_SECONDS is set and interval
    has elapsed, the next API call refreshes the client and closes the old one.
    """
    api_clients = []

    def track_get_api_client(context=None):
        mock_client = MagicMock()
        api_clients.append(mock_client)
        return mock_client

    def make_mock_core_api(api_client=None):
        # Explicit client object so getattr(self._client, 'list_namespaced_pod') always works.
        client = SimpleNamespace(api_client=api_client)
        client.list_namespaced_pod = MagicMock(return_value=MagicMock())
        return client

    monkeypatch.setattr(kubernetes, '_get_api_client', track_get_api_client)
    monkeypatch.setattr(kubernetes.kubernetes.client, 'CoreV1Api',
                        make_mock_core_api)

    monkeypatch.setenv(kubernetes.KUBECONFIG_REFRESH_INTERVAL_ENV_VAR, '1')
    _clear_refresh_interval_cache()

    # Time 0 when wrapper is created (mark refreshed), then 10 when we call
    # method so interval has elapsed.
    time_values = iter([0.0, 10.0, 10.0, 10.0])
    monkeypatch.setattr(time, 'time', lambda: next(time_values, 10.0))

    annotations.clear_request_level_cache()
    api = kubernetes.core_api()
    assert len(api_clients) == 1

    api.list_namespaced_pod(namespace='default')

    assert len(api_clients) == 2, 'Refresh should have created a second client'
    assert api_clients[0].close.call_count == 1, (
        'Old client should be closed when refresh runs')


def test_kubeconfig_refresh_interval_no_refresh_when_interval_not_elapsed(
        monkeypatch):
    """When interval has not elapsed, no refresh runs (single client)."""
    api_clients = []

    def track_get_api_client(context=None):
        mock_client = MagicMock()
        api_clients.append(mock_client)
        return mock_client

    def make_mock_core_api(api_client=None):
        client = SimpleNamespace(api_client=api_client)
        client.list_namespaced_pod = MagicMock(return_value=MagicMock())
        return client

    monkeypatch.setattr(kubernetes, '_get_api_client', track_get_api_client)
    monkeypatch.setattr(kubernetes.kubernetes.client, 'CoreV1Api',
                        make_mock_core_api)

    monkeypatch.setenv(kubernetes.KUBECONFIG_REFRESH_INTERVAL_ENV_VAR, '10')
    _clear_refresh_interval_cache()

    # Time 0 at creation, then 5 when we call method (5 < 10, no refresh).
    time_values = iter([0.0, 5.0, 5.0])
    monkeypatch.setattr(time, 'time', lambda: next(time_values, 5.0))

    annotations.clear_request_level_cache()
    api = kubernetes.core_api()
    assert len(api_clients) == 1

    api.list_namespaced_pod(namespace='default')

    assert len(api_clients) == 1
    assert api_clients[0].close.call_count == 0


def test_kubeconfig_refresh_interval_disabled_when_unset(monkeypatch):
    """When env var is unset, interval refresh is disabled."""
    monkeypatch.delenv(kubernetes.KUBECONFIG_REFRESH_INTERVAL_ENV_VAR,
                       raising=False)
    _clear_refresh_interval_cache()

    interval = kubernetes._get_kubeconfig_refresh_interval_seconds()  # pylint: disable=protected-access
    assert interval == 0.0


def test_kubeconfig_refresh_interval_invalid_value_disables_refresh(
        monkeypatch):
    """Invalid env value disables refresh and returns 0."""
    monkeypatch.setenv(kubernetes.KUBECONFIG_REFRESH_INTERVAL_ENV_VAR,
                       'not-a-number')
    _clear_refresh_interval_cache()

    interval = kubernetes._get_kubeconfig_refresh_interval_seconds()  # pylint: disable=protected-access
    assert interval == 0.0


def _create_test_kubeconfig(num_contexts):
    """Create a temporary kubeconfig with multiple contexts."""
    clusters = '\n'.join(f'- cluster:\n'
                         f'    server: https://cluster-{i}.example.com\n'
                         f'  name: cluster-{i}' for i in range(num_contexts))

    contexts = '\n'.join(f'- context:\n'
                         f'    cluster: cluster-{i}\n'
                         f'    user: user-{i}\n'
                         f'  name: context-{i}' for i in range(num_contexts))

    users = '\n'.join(f'- name: user-{i}\n'
                      f'  user: {{}}' for i in range(num_contexts))

    kubeconfig = (f'apiVersion: v1\n'
                  f'kind: Config\n'
                  f'clusters:\n'
                  f'{clusters}\n'
                  f'contexts:\n'
                  f'{contexts}\n'
                  f'current-context: context-0\n'
                  f'users:\n'
                  f'{users}\n')
    fd, path = tempfile.mkstemp(suffix='.yaml')
    os.write(fd, kubeconfig.encode())
    os.close(fd)
    return path


@pytest.mark.parametrize(
    'api_func',
    [
        kubernetes.core_api,
        kubernetes.storage_api,
        kubernetes.auth_api,
        kubernetes.networking_api,
        kubernetes.custom_objects_api,
        kubernetes.apps_api,
        kubernetes.batch_api,
        kubernetes.custom_resources_api,
    ],
)
def test_concurrent_context_isolation(monkeypatch, api_func):
    """Verify concurrent API calls with different contexts get isolated clients.

    This is a regression test for a race condition where the old implementation
    would:
    1. Call _load_config(context) which modified global
       kubernetes.client.configuration
    2. Create an API client that used that global config

    If two threads interleaved:
    - Thread A: _load_config('context-a')
    - Thread B: _load_config('context-b')  # overwrites global config
    - Thread A: CoreV1Api()  # incorrectly uses context-b!

    The fix uses new_client_from_config() which returns an ApiClient with an
    isolated Configuration object, avoiding global state.
    """
    num_contexts = 10
    iterations = 5
    contexts = [f'context-{i}' for i in range(num_contexts)]
    expected_hosts = {
        f'context-{i}': f'https://cluster-{i}.example.com'
        for i in range(num_contexts)
    }

    config_file = _create_test_kubeconfig(num_contexts)
    try:
        monkeypatch.setattr(kubernetes, '_get_config_file', lambda: config_file)

        original_get_api_client = kubernetes._get_api_client  # pylint: disable=protected-access

        def slow_get_api_client(context=None):
            assert (context is not None)
            client = original_get_api_client(context)
            time.sleep(0.001)
            return client

        monkeypatch.setattr(kubernetes, '_get_api_client', slow_get_api_client)

        for iteration in range(iterations):
            annotations.clear_request_level_cache()

            def get_api_for_context(ctx):
                api = api_func(ctx)
                # pylint: disable=protected-access
                return (ctx, api._client.api_client.configuration.host)

            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=num_contexts) as executor:
                futures = [
                    executor.submit(get_api_for_context, ctx)
                    for ctx in contexts
                ]
                results = [f.result() for f in futures]

            for requested_ctx, actual_host in results:
                expected_host = expected_hosts[requested_ctx]
                assert actual_host == expected_host, (
                    f'Iteration {iteration}: Host mismatch for '
                    f'{requested_ctx}: expected {expected_host}, '
                    f'got {actual_host}. Race condition detected.')
    finally:
        os.unlink(config_file)


def test_get_api_client_requests_gzip(monkeypatch):
    """The API client advertises gzip so the server compresses responses.

    Requesting ``Accept-Encoding: gzip`` lets the API server compress large
    LIST responses (e.g. nodes/pods on big clusters); urllib3 transparently
    decompresses them. This substantially cuts transfer time on high-latency
    or low-bandwidth connections to the API server.
    """
    config_file = _create_test_kubeconfig(num_contexts=1)
    try:
        monkeypatch.setattr(kubernetes, '_get_config_file', lambda: config_file)
        client = kubernetes._get_api_client('context-0')  # pylint: disable=protected-access
        assert client.default_headers.get('Accept-Encoding') == 'gzip'
    finally:
        os.unlink(config_file)


class _SlowKeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    peak = 0
    active = 0
    lock = threading.Lock()

    def do_GET(self):  # pylint: disable=invalid-name
        cls = type(self)
        with cls.lock:
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
        time.sleep(0.2)
        with cls.lock:
            cls.active -= 1
        self.send_response(200)
        self.send_header('Content-Length', '2')
        self.end_headers()
        self.wfile.write(b'{}')

    def log_message(self, *args):  # pylint: disable=arguments-differ
        del args


def test_api_client_keeps_at_most_pool_maxsize_idle_connections(monkeypatch):
    """Connections opened for a burst do not stay open after it.

    A process that keeps one client for its whole life (e.g. a jobs
    controller) would otherwise hold every connection it opened at peak
    concurrency open and idle.
    """
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0),
                                             _SlowKeepAliveHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_address[1]}'
    config_file = _create_test_kubeconfig(num_contexts=1)
    try:
        monkeypatch.setattr(kubernetes, '_get_config_file', lambda: config_file)
        client = kubernetes._get_api_client('context-0')  # pylint: disable=protected-access
        assert (client.configuration.connection_pool_maxsize ==
                kubernetes.CONNECTION_POOL_MAXSIZE)
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
            # Through urllib3: RESTClientObject.GET() is gone in v37.
            pool_manager = client.rest_client.pool_manager
            list(
                executor.map(lambda _: pool_manager.request('GET', url),
                             range(16)))
        assert _SlowKeepAliveHandler.peak > kubernetes.CONNECTION_POOL_MAXSIZE
        pool = client.rest_client.pool_manager.connection_from_url(url)
        kept = [conn for conn in list(pool.pool.queue) if conn is not None]
        assert len(kept) <= kubernetes.CONNECTION_POOL_MAXSIZE
    finally:
        server.shutdown()
        os.unlink(config_file)


def test_in_cluster_api_client_uses_pool_maxsize(monkeypatch):
    monkeypatch.setenv('KUBERNETES_SERVICE_HOST', 'kubernetes.default.svc')
    monkeypatch.setenv('KUBERNETES_SERVICE_PORT', '443')
    monkeypatch.setattr(kubernetes.kubernetes.config, 'load_incluster_config',
                        lambda config: None)
    client = kubernetes._get_api_client(None)  # pylint: disable=protected-access
    assert (client.configuration.connection_pool_maxsize ==
            kubernetes.CONNECTION_POOL_MAXSIZE)


def test_urllib3_log_suppression_survives_client_construction(monkeypatch):
    """API getters suppress urllib3 warnings with rare setLevel() calls.

    Two regression targets:
    - kubernetes.client.Configuration.__init__ resets the urllib3 logger to
      WARNING on every client construction (its `debug` property setter), so
      the adaptor must re-assert the level *after* constructing a client, not
      just once per process.
    - Pre-Python-3.13 fork deadlock
      (https://github.com/python/cpython/pull/109462): Logger.setLevel()
      AND logging.getLogger() both acquire logging's process-wide lock, so
      the adaptor must call neither on every API call — setLevel() only
      when a client construction reset the level, and getLogger() only at
      decoration time.
    """
    api_client_mock = MagicMock()
    urllib3_logger = logging.getLogger('urllib3')

    def stomping_get_api_client(context=None):
        # Mimic kubernetes.client.Configuration.__init__, which resets the
        # urllib3 logger to WARNING (via the `debug` property setter) every
        # time a client is constructed.
        urllib3_logger.setLevel(logging.WARNING)
        return api_client_mock

    monkeypatch.setattr(kubernetes, '_get_api_client', stomping_get_api_client)
    monkeypatch.setattr(
        kubernetes.kubernetes.client,
        'CoreV1Api',
        lambda api_client=None: SimpleNamespace(api_client=api_client),
    )
    monkeypatch.setattr(
        kubernetes.kubernetes.client,
        'BatchV1Api',
        lambda api_client=None: SimpleNamespace(api_client=api_client),
    )

    original_level = urllib3_logger.level
    original_set_level = urllib3_logger.setLevel
    original_set_level(logging.NOTSET)

    set_level_calls = []

    def counting_set_level(level):
        set_level_calls.append(level)
        original_set_level(level)

    monkeypatch.setattr(urllib3_logger, 'setLevel', counting_set_level)

    # logging.getLogger() also acquires logging's process-wide lock on
    # Python < 3.13, so API calls must not resolve the urllib3 logger anew
    # each time — the adaptor resolves it once at decoration time.
    real_get_logger = logging.getLogger
    resolved_names = []

    def counting_get_logger(name=None):
        resolved_names.append(name)
        return real_get_logger(name)

    monkeypatch.setattr(logging, 'getLogger', counting_get_logger)

    try:
        annotations.clear_request_level_cache()
        kubernetes.core_api()
        assert 'urllib3' not in resolved_names

        # Despite the construction-time reset to WARNING, warnings must be
        # suppressed on the child loggers urllib3 actually emits through
        # (e.g. urllib3.connectionpool retry warnings), which inherit the
        # parent's effective level.
        child_logger = logging.getLogger('urllib3.connectionpool')
        assert not child_logger.isEnabledFor(logging.WARNING)
        assert child_logger.isEnabledFor(logging.ERROR)

        # First getter call: one reset from client construction, one
        # re-assert from the adaptor.
        assert set_level_calls == [logging.WARNING, logging.ERROR]

        # Cached getter calls construct no client, so the level is
        # untouched and no setLevel() runs at all.
        kubernetes.core_api()
        assert set_level_calls == [logging.WARNING, logging.ERROR]

        # A different API getter constructs a new client (new reset), which
        # must be re-asserted again.
        kubernetes.batch_api()
        assert set_level_calls == [
            logging.WARNING, logging.ERROR, logging.WARNING, logging.ERROR
        ]
        assert not child_logger.isEnabledFor(logging.WARNING)
    finally:
        annotations.clear_request_level_cache()
        original_set_level(original_level)


def _write_kubeconfig(path, server):
    path.write_text(f"""apiVersion: v1
kind: Config
current-context: ctx
clusters:
- name: c
  cluster:
    server: {server}
users:
- name: u
  user:
    token: t
contexts:
- name: ctx
  context:
    cluster: c
    user: u
""")


def test_sync_refresh_keeps_clients_while_kubeconfig_is_unchanged(
        tmp_path, monkeypatch):
    """Rebuilding every client on each sync handler's refresh costs tens of ms."""
    path = tmp_path / 'kubeconfig'
    _write_kubeconfig(path, 'https://127.0.0.1:6443')
    monkeypatch.setenv('KUBECONFIG', str(path))
    monkeypatch.setattr(skypilot_config, 'safe_reload_config', lambda: None)
    monkeypatch.setattr(kubernetes, '_last_refresh_fingerprint', None)
    monkeypatch.setattr(kubernetes, '_clients_cleared_at', 0.0)
    # A clock of our own for the adaptor's max-age check only.
    clock = [1000.0]
    monkeypatch.setattr(
        kubernetes, 'time',
        SimpleNamespace(monotonic=lambda: clock[0],
                        time=time.time,
                        sleep=time.sleep))
    annotations.clear_request_level_cache()
    refresh = server_common.refresh_workspace_state_for_sync_handler
    try:
        # The first refresh has no fingerprint to compare with: it clears and
        # records one.
        refresh()
        first = kubernetes.core_api('ctx')
        refresh()
        assert kubernetes.core_api('ctx') is first
        refresh()
        assert kubernetes.core_api('ctx') is first
        # A rewritten kubeconfig (e.g. rotated credentials) gets a new client.
        _write_kubeconfig(path, 'https://127.0.0.2:6443')
        refresh()
        second = kubernetes.core_api('ctx')
        assert second is not first
        assert second.api_client.configuration.host == 'https://127.0.0.2:6443'
        # The cap counts from the last clear (the rewrite above), not from the
        # last refresh: keeping must not move it, or refreshes under 60 s
        # apart would keep a client forever.
        clock[0] += 30
        refresh()
        assert kubernetes.core_api('ctx') is second
        clock[0] += 31
        refresh()
        assert kubernetes.core_api('ctx') is not second
    finally:
        # A client built from the tmp kubeconfig must not outlive the test.
        annotations.clear_request_level_cache()
