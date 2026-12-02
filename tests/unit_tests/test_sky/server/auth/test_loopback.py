import ipaddress
import os
import pathlib
import re
import unittest.mock as mock

import fastapi
import pytest
from starlette.datastructures import Headers

from sky.server import constants as server_constants
from sky.server.auth import loopback
from sky.server.auth.loopback import _is_loopback_ip
from sky.server.auth.loopback import _is_loopback_peer
from sky.skylet import constants

_TOKEN = 'internal-token'


class TestLoopbackDetection:
    """Test cases for loopback detection functionality."""

    def test_is_loopback_ip_ipv4(self):
        """Test IPv4 loopback detection."""
        assert _is_loopback_ip('127.0.0.1')
        assert _is_loopback_ip('127.0.0.2')  # Any 127.x.x.x is loopback
        assert not _is_loopback_ip('1.1.1.1')
        assert not _is_loopback_ip('192.168.1.1')
        assert not _is_loopback_ip('10.0.0.1')

    def test_is_loopback_ip_ipv6(self):
        """Test IPv6 loopback detection."""
        assert _is_loopback_ip('::1')
        assert not _is_loopback_ip('::2')
        assert not _is_loopback_ip('2001:db8::1')

    def test_is_loopback_ip_ipv4_mapped(self, monkeypatch):
        """IPv4 peers on a dual-stack socket count as loopback."""
        # Pin the older stdlib behavior (mapped loopback is not loopback), so
        # the test catches a revert on newer patch releases too.
        monkeypatch.setattr(ipaddress.IPv6Address, 'is_loopback',
                            property(lambda self: self._ip == 1))
        assert _is_loopback_ip('::ffff:127.0.0.1')
        assert not _is_loopback_ip('::ffff:10.0.0.1')
        assert _is_loopback_ip('::1')

    def test_is_loopback_ip_invalid(self):
        """Test handling of invalid IP addresses."""
        assert not _is_loopback_ip('invalid-ip')
        assert not _is_loopback_ip('')
        assert not _is_loopback_ip('999.999.999.999')

    def test_is_loopback_peer_client_host(self):
        """Test loopback detection via direct client IP."""
        # Mock request with loopback client
        request = mock.Mock(spec=fastapi.Request)
        request.client = mock.Mock()
        request.client.host = '127.0.0.1'
        request.headers = Headers({})

        assert _is_loopback_peer(request)

        # Mock request with non-loopback client
        request.client.host = '192.168.1.100'
        assert not _is_loopback_peer(request)

    def test_is_loopback_peer_rejects_proxy_headers(self):
        """Test that requests with proxy headers are rejected (security)."""
        request = mock.Mock(spec=fastapi.Request)
        request.client = mock.Mock()
        request.client.host = '127.0.0.1'

        # Even with loopback client, should reject if proxy headers present
        request.headers = Headers({'X-Forwarded-For': '127.0.0.1, 192.168.1.1'})
        assert not _is_loopback_peer(request)

        # Different proxy header
        request.headers = Headers({'X-Real-IP': '1.2.3.4'})
        assert not _is_loopback_peer(request)

    @pytest.mark.parametrize("headers_dict", [
        {
            'X-Forwarded-Proto': 'https'
        },
        {
            'Forwarded': 'for=127.0.0.1'
        },
        {
            'X-Client-IP': '127.0.0.1'
        },
        {
            'X-Forwarded-Host': 'example.com'
        },
    ])
    def test_is_loopback_peer_rejects_all_proxy_traffic(self, headers_dict):
        """Test that any proxy headers cause rejection (security feature)."""
        request = mock.Mock(spec=fastapi.Request)
        request.client = mock.Mock()
        request.client.host = '127.0.0.1'

        request.headers = Headers(headers_dict)

        assert not _is_loopback_peer(
            request), f"Should reject request with proxy headers {headers_dict}"

    @pytest.mark.parametrize("headers_dict", [
        {
            'x-forwarded-for': '203.0.113.1'
        },
        {
            'X-Forwarded-For': '203.0.113.1'
        },
        {
            'X-FORWARDED-FOR': '203.0.113.1'
        },
        {
            'x-real-ip': '203.0.113.1'
        },
        {
            'X-Real-IP': '203.0.113.1'
        },
    ])
    def test_is_loopback_peer_case_insensitive_headers(self, headers_dict):
        """Test that proxy header detection is case-insensitive."""
        request = mock.Mock(spec=fastapi.Request)
        request.client = mock.Mock()
        request.client.host = '127.0.0.1'

        request.headers = Headers(headers_dict)
        assert not _is_loopback_peer(
            request), f"Should reject request with headers {headers_dict}"

    def test_is_loopback_peer_no_client(self):
        """Test loopback detection when client is None."""
        request = mock.Mock(spec=fastapi.Request)
        request.client = None
        request.headers = Headers({})

        assert not _is_loopback_peer(request)


class TestMiddlewareStampsLoopback:
    """APIVersionMiddleware must stamp from_loopback from the real peer, so the
    worker can filter a remote client's env/config. Deleting the stamp would
    make every request default to remote (False) and silently break the local
    server and controllers."""

    def _request(self, host, headers):
        from starlette.datastructures import Headers as H
        req = mock.Mock(spec=fastapi.Request)
        req.client = mock.Mock()
        req.client.host = host
        req.headers = H(headers)
        req.url = mock.Mock()
        req.url.path = '/check'
        req.method = 'POST'
        return req

    @pytest.mark.asyncio
    async def test_on_request_stamps_from_the_peer(self, monkeypatch):
        from sky.server import server as server_mod
        from sky.server.auth import loopback

        monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '1')

        # Avoid the version-header handling; we only assert the loopback stamp.
        monkeypatch.setattr(server_mod.versions,
                            'check_compatibility_at_server', lambda h: None)
        # APIVersionMiddleware is wrapped by @websocket_aware; the real
        # middleware (with on_request) is the inner `.middleware`.
        on_request = server_mod.APIVersionMiddleware(
            app=mock.Mock()).middleware.on_request

        await on_request(self._request('127.0.0.1', {}))
        assert loopback.get_request_from_loopback() is True

        # A loopback peer but with a forwarding header is treated as remote.
        await on_request(
            self._request('127.0.0.1', {'X-Forwarded-For': '1.2.3.4'}))
        assert loopback.get_request_from_loopback() is False

        await on_request(self._request('10.0.0.9', {}))
        assert loopback.get_request_from_loopback() is False

    @pytest.mark.asyncio
    async def test_on_request_stamp_on_a_deployed_server(self, monkeypatch):
        from sky.server import server as server_mod
        from sky.server.auth import loopback

        monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '0')
        monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, _TOKEN)
        monkeypatch.setattr(server_mod.versions,
                            'check_compatibility_at_server', lambda h: None)
        on_request = server_mod.APIVersionMiddleware(
            app=mock.Mock()).middleware.on_request

        # A same-host proxy or port-forward connects from loopback too.
        await on_request(self._request('127.0.0.1', {}))
        assert loopback.get_request_from_loopback() is False

        await on_request(
            self._request('127.0.0.1',
                          {server_constants.INTERNAL_AUTH_HEADER: _TOKEN}))
        assert loopback.get_request_from_loopback() is True


def _request(host, headers=None):
    request = mock.Mock(spec=fastapi.Request)
    if host is None:
        request.client = None
    else:
        request.client = mock.Mock()
        request.client.host = host
    request.headers = Headers(headers or {})
    return request


class TestIsInternalRequest:
    """The server's own token, from a loopback peer."""

    @pytest.fixture(autouse=True)
    def _token(self, monkeypatch):
        monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, _TOKEN)

    def test_right_token_from_loopback(self):
        assert loopback.is_internal_request(
            _request('127.0.0.1',
                     {server_constants.INTERNAL_AUTH_HEADER: _TOKEN}))

    @pytest.mark.parametrize(
        'host,headers',
        [
            ('10.0.0.5', {}),
            (None, {}),
            # Forwarded by a proxy: not the server's own process tree.
            ('127.0.0.1', {
                'X-Forwarded-For': '203.0.113.7'
            }),
        ])
    def test_right_token_from_elsewhere(self, host, headers):
        headers = {**headers, server_constants.INTERNAL_AUTH_HEADER: _TOKEN}
        assert not loopback.is_internal_request(_request(host, headers))

    # 127.0.0.6 is the Istio sidecar's source address.
    @pytest.mark.parametrize('host', ['127.0.0.1', '127.0.0.6', 'localhost'])
    def test_loopback_without_token(self, host):
        assert not loopback.is_internal_request(_request(host))

    @pytest.mark.parametrize('provided', ['wrong', ''])
    def test_wrong_or_empty_token(self, provided):
        assert not loopback.is_internal_request(
            _request('127.0.0.1',
                     {server_constants.INTERNAL_AUTH_HEADER: provided}))

    @pytest.mark.parametrize('server_token', [None, ''])
    def test_server_without_token(self, monkeypatch, server_token):
        if server_token is None:
            monkeypatch.delenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN)
        else:
            monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN,
                               server_token)
        # compare_digest(b'', b'') is True; an unset token must not match.
        assert not loopback.is_internal_request(
            _request('127.0.0.1', {server_constants.INTERNAL_AUTH_HEADER: ''}))


class TestIsTrustedLocalRequest:

    @pytest.fixture(autouse=True)
    def _token(self, monkeypatch):
        monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, _TOKEN)

    def test_loopback_on_local_only_server(self, monkeypatch):
        monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '1')
        assert loopback.is_trusted_local_request(_request('127.0.0.1'))
        assert not loopback.is_trusted_local_request(_request('10.0.0.5'))
        assert not loopback.is_trusted_local_request(
            _request('127.0.0.1', {'X-Forwarded-For': '203.0.113.7'}))

    @pytest.mark.parametrize('local_only', ['0', None])
    def test_loopback_on_reachable_server(self, monkeypatch, local_only):
        # A same-host proxy, port-forward or sidecar connects from loopback.
        if local_only is None:
            monkeypatch.delenv(constants.ENV_VAR_SERVER_LOCAL_ONLY,
                               raising=False)
        else:
            monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, local_only)
        assert not loopback.is_trusted_local_request(_request('127.0.0.1'))
        assert loopback.is_trusted_local_request(
            _request('127.0.0.1',
                     {server_constants.INTERNAL_AUTH_HEADER: _TOKEN}))

    def test_alias(self):
        assert loopback.is_loopback_request is loopback.is_trusted_local_request


@pytest.mark.parametrize('deploy,host,local_only', [
    (False, '127.0.0.1', '1'),
    (False, 'localhost', '1'),
    (False, '0.0.0.0', '0'),
    (True, '127.0.0.1', '0'),
])
def test_local_only_ignores_containment_override(monkeypatch, deploy, host,
                                                 local_only):
    """Opting out of mount containment must not make a reachable server
    trust loopback callers."""
    from sky.server import server as server_mod
    for var in (constants.ENV_VAR_INTERNAL_AUTH_TOKEN,
                constants.ENV_VAR_INTERNAL_AUTH_PORT,
                constants.ENV_VAR_SERVER_LOCAL_ONLY):
        monkeypatch.setenv(var, '')
    monkeypatch.setenv(constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT, '0')
    monkeypatch.setattr(server_mod.global_user_state,
                        'get_or_set_system_config', lambda key, value: value)
    server_mod._init_internal_auth(deploy, host, 46580)
    assert os.environ[constants.ENV_VAR_SERVER_LOCAL_ONLY] == local_only


# Reads of the TCP peer address. Who is calling is decided in loopback.py only:
# a loopback peer is not proof of anything (see _is_loopback_peer).
_PEER_READ = re.compile(r'\b(request|websocket)\.client\b|'
                        r'scope\[[\'"]client[\'"]\]|'
                        r'scope\.get\([\'"]client[\'"]|'
                        r'\b_is_loopback_(ip|peer)\b')
# (file, stripped line) pairs that read the peer for logging only.
_PEER_READ_ALLOWLIST = {
    ('sky/server/server.py',
     'peer = request.client.host if request.client else None'),
}


def test_peer_address_is_read_only_in_loopback_module():
    sky_root = pathlib.Path(loopback.__file__).resolve().parents[2]
    repo_root = sky_root.parent
    offenders = []
    for path in sorted(sky_root.rglob('*.py')):
        rel = path.relative_to(repo_root).as_posix()
        if rel == 'sky/server/auth/loopback.py':
            continue
        for lineno, line in enumerate(
                path.read_text(encoding='utf-8').splitlines(), 1):
            if (_PEER_READ.search(line) and
                (rel, line.strip()) not in _PEER_READ_ALLOWLIST):
                offenders.append(f'{rel}:{lineno}: {line.strip()}')
    assert not offenders, (
        'Decide trust through sky.server.auth.loopback, not the peer '
        'address:\n' + '\n'.join(offenders))
