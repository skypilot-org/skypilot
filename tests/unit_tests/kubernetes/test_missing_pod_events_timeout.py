"""A missing pod's events lookup against an API server that does not answer.

These tests send real requests through the Kubernetes client, so they check
the timeout the lookup is sent with, and not only that a raised error is
handled.
"""
import http.server
import json
import os
import tempfile
import threading
import time
from typing import List

import pytest

from sky.adaptors import kubernetes
from sky.provision.kubernetes import instance

# Longer than the client timeout used here, so that only the client can end a
# request before the test does.
_SERVER_DELAY_SECONDS = 60
_CONTEXT = 'slow-events-context'


class _SlowEventsHandler(http.server.BaseHTTPRequestHandler):
    """Answers like an API server whose events list runs past its own
    request timeout: a 504, after _SERVER_DELAY_SECONDS or when the test
    ends."""
    protocol_version = 'HTTP/1.1'
    release = threading.Event()
    paths: List[str] = []

    def do_GET(self):  # pylint: disable=invalid-name
        cls = type(self)
        cls.paths.append(self.path)
        cls.release.wait(_SERVER_DELAY_SECONDS)
        body = json.dumps({
            'kind': 'Status',
            'apiVersion': 'v1',
            'status': 'Failure',
            'message': 'Timeout: request did not complete within the '
                       'allotted timeout',
            'reason': 'Timeout',
            'code': 504,
        }).encode()
        try:
            self.send_response(504)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # The client closed the connection when its timeout fired.
            pass

    def log_message(self, *args):  # pylint: disable=arguments-differ
        del args


@pytest.fixture(name='slow_api_server')
def _slow_api_server(monkeypatch):
    """A kubeconfig context whose API server never answers an events list in
    time. Yields the paths the server was asked for."""
    _SlowEventsHandler.release.clear()
    _SlowEventsHandler.paths = []
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0),
                                             _SlowEventsHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    kubeconfig = (f'apiVersion: v1\n'
                  f'kind: Config\n'
                  f'clusters:\n'
                  f'- cluster:\n'
                  f'    server: http://127.0.0.1:{server.server_address[1]}\n'
                  f'  name: slow\n'
                  f'contexts:\n'
                  f'- context:\n'
                  f'    cluster: slow\n'
                  f'    user: slow\n'
                  f'  name: {_CONTEXT}\n'
                  f'current-context: {_CONTEXT}\n'
                  f'users:\n'
                  f'- name: slow\n'
                  f'  user:\n'
                  f'    token: test-token\n')
    fd, config_file = tempfile.mkstemp(suffix='.yaml')
    os.write(fd, kubeconfig.encode())
    os.close(fd)
    monkeypatch.setattr(kubernetes, '_get_config_file', lambda: config_file)
    try:
        yield _SlowEventsHandler.paths
    finally:
        _SlowEventsHandler.release.set()
        server.shutdown()
        server.server_close()
        os.unlink(config_file)


def test_missing_pod_lookup_ends_on_the_client_timeout(slow_api_server,
                                                       monkeypatch):
    """The pods are reported missing once the client's timeout fires.

    A status check used to wait for the API server's own request timeout (60 s
    by default) and then fail, so a managed job whose pod was preempted was
    not recovered while listing the namespace's events kept timing out. Only
    the first missing pod is looked up: the second would time out the same
    way.
    """
    # Each request is sent with this timeout. The client retries a timed-out
    # request a few times before it gives up.
    monkeypatch.setattr(kubernetes, 'API_TIMEOUT', 1)

    start = time.monotonic()
    reasons = instance._get_missing_pod_reasons(  # pylint: disable=protected-access
        _CONTEXT, 'default', 'test-cluster',
        ['test-cluster-head', 'test-cluster-worker1'])
    elapsed = time.monotonic() - start

    assert reasons == {'test-cluster-head': None, 'test-cluster-worker1': None}
    assert slow_api_server, 'the events were never requested'
    assert all(
        path.startswith('/api/v1/namespaces/default/events?') and
        'test-cluster-head' in path and 'test-cluster-worker1' not in path
        for path in slow_api_server), slow_api_server
    assert elapsed < 15, (f'the lookups took {elapsed:.1f}s for '
                          f'{len(slow_api_server)} requests')
