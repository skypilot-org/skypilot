"""Requests without an identity on an external proxy server get 401.

Only with server.yaml `auth.external_proxy.enabled: true`. The opt-out env
var, servers without that setting, authenticated requests, internal requests,
/api/health and the CLI login poll keep the legacy behavior. A header that
cannot be read gets 401 in all of these but the exempt paths.
"""

import types

import fastapi.testclient
import jwt
import pytest
import starlette.websockets

from sky.server import config as server_config
from sky.server import constants as server_constants
from sky.server import server
from sky.skylet import constants as skylet_constants
from sky.utils import config_utils

_INTERNAL_TOKEN = 'b' * 32


def _async_return(value):

    async def _call(*args, **kwargs):
        del args, kwargs
        return value

    return _call


def _set_server_yaml(monkeypatch, external_proxy):
    data = {} if external_proxy is None else {
        'auth': {
            'external_proxy': external_proxy
        }
    }
    monkeypatch.setattr(server_config, 'load_server_config',
                        lambda: config_utils.Config.from_dict(data))
    server_config.rejects_anonymous_requests.cache_clear()
    server_config.load_external_proxy_config.cache_clear()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(server_constants.EXTERNAL_PROXY_ALLOW_ANONYMOUS_ENV_VAR,
                       raising=False)
    monkeypatch.delenv(server_constants.TRUSTED_PROXY_SECRET_ENV_VAR,
                       raising=False)
    yield
    server_config.rejects_anonymous_requests.cache_clear()
    server_config.load_external_proxy_config.cache_clear()


@pytest.fixture
def client():
    return fastapi.testclient.TestClient(server.app)


@pytest.fixture
def explicit_proxy(monkeypatch):
    _set_server_yaml(monkeypatch, {'enabled': True})


def _role(client, **kwargs):
    return client.get('/users/role', **kwargs)


@pytest.mark.parametrize('external_proxy', [None, {'enabled': False}])
def test_legacy_without_explicit_external_proxy(client, monkeypatch,
                                                external_proxy):
    _set_server_yaml(monkeypatch, external_proxy)
    response = _role(client)
    assert response.status_code == 200
    assert response.json()['role'] == 'admin'


def test_anonymous_rejected(client, explicit_proxy):
    response = _role(client)
    assert response.status_code == 401
    assert response.headers['Cache-Control'] == 'no-store'


def test_anonymous_post_rejected(client, explicit_proxy):
    response = client.post('/users/create',
                           json={
                               'username': 'eve',
                               'password': 'x'
                           })
    assert response.status_code == 401


@pytest.mark.parametrize('value', ['true', '1', ' TRUE '])
def test_env_opt_out_keeps_legacy(client, monkeypatch, explicit_proxy, value):
    monkeypatch.setenv(server_constants.EXTERNAL_PROXY_ALLOW_ANONYMOUS_ENV_VAR,
                       value)
    response = _role(client)
    assert response.status_code == 200
    assert response.json()['role'] == 'admin'


def test_env_other_value_still_rejects(client, monkeypatch, explicit_proxy):
    monkeypatch.setenv(server_constants.EXTERNAL_PROXY_ALLOW_ANONYMOUS_ENV_VAR,
                       'false')
    assert _role(client).status_code == 401


_JWT_HEADER = 'x-amzn-oidc-data'
_JWT_CONFIG = {
    'header_name': _JWT_HEADER,
    'header_format': 'jwt',
    'jwt_identity_claim': 'email',
}


async def _gate(headers, path='/users/role'):
    """The gate's verdict after the proxy header middleware's extraction."""
    request = fastapi.Request({
        'type': 'http',
        'method': 'GET',
        'path': path,
        'root_path': '',
        'headers': [(k.encode(), v.encode()) for k, v in headers.items()],
        'query_string': b'',
        'scheme': 'http',
        'server': ('testserver', 80),
        'client': ('10.0.0.1', 5678),
        'state': {},
    })
    request.state.auth_user = server._extract_user_from_header(
        request,
        server_config.load_external_proxy_config(),
        count_unusable=True)
    middleware = server.AnonymousRequestMiddleware(app=None).middleware
    response = await middleware.on_request(request)
    return None if response is None else response.status_code


@pytest.mark.asyncio
@pytest.mark.parametrize('external_proxy,opt_out', [
    ({
        'enabled': True,
        **_JWT_CONFIG
    }, True),
    (_JWT_CONFIG, False),
],
                         ids=['opt-out', 'enabled-not-set'])
async def test_unreadable_jwt_rejected_where_anonymous_is_allowed(
        monkeypatch, external_proxy, opt_out):
    _set_server_yaml(monkeypatch, external_proxy)
    if opt_out:
        monkeypatch.setenv(
            server_constants.EXTERNAL_PROXY_ALLOW_ANONYMOUS_ENV_VAR, 'true')
    for claims in ({'email': 5}, {'sub': 'no-email-claim'}):
        token = jwt.encode(claims, 'k' * 32, algorithm='HS256')
        assert await _gate({_JWT_HEADER: token}) == 401
    assert await _gate({_JWT_HEADER: 'not-a-jwt'}) == 401
    assert await _gate({_JWT_HEADER: 'not-a-jwt'}, path='/api/health') is None
    # No identity header, or an empty one, stays anonymous.
    assert await _gate({}) is None
    assert await _gate({_JWT_HEADER: ''}) is None
    token = jwt.encode({'email': 'alice@example.com'},
                       'k' * 32,
                       algorithm='HS256')
    assert await _gate({_JWT_HEADER: token}) is None


def test_authenticated_request_passes(client, monkeypatch, explicit_proxy):
    # A service account token: unlike the proxy header, its middleware keeps
    # no config from when the shared app's stack was first built.
    monkeypatch.setenv(server.constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS, 'true')
    service = server.token_service.token_service
    monkeypatch.setattr(service, 'secret_loaded', lambda: True)
    monkeypatch.setattr(
        service, 'verify_token', lambda token: {
            'sub': 'sa-123',
            'name': 'ci-bot',
            'token_id': 'tok-1'
        })
    monkeypatch.setattr(
        server.sa_token_cache, 'get', lambda token_hash: ({
            'token_id': 'tok-1',
            'expires_at': None,
            'last_used_at': 2**40,
        }, server.models.User(id='sa-123', name='ci-bot')))
    monkeypatch.setattr(server.permission.permission_service, 'get_user_roles',
                        lambda user_id: ['user'])
    monkeypatch.setattr(
        server.permission.permission_service, 'authorize_endpoint',
        lambda *args, **kwargs: server.permission.EndpointAuthorization(
            blocked=False, skip_workspace_check=False))
    response = _role(client, headers={'Authorization': 'Bearer sky_token'})
    assert response.status_code == 200, response.text
    assert response.json()['id'] == 'sa-123'


def test_health_unchanged(client, explicit_proxy):
    # Healthy for probes and clients alike, as before: not marked anonymous,
    # so a client behind a proxy that exempts /api/health is not told to log
    # in.
    for headers in ({}, {
            server_constants.API_VERSION_HEADER: str(
                server_constants.API_VERSION),
            server_constants.VERSION_HEADER: '1.0.0-dev0',
    }):
        response = client.get('/api/health', headers=headers)
        assert response.status_code == 200
        assert response.json()['status'] == 'healthy'


def test_login_poll_reachable(client, monkeypatch, explicit_proxy):
    monkeypatch.setattr(server.auth_sessions.auth_session_store, 'poll_session',
                        lambda code_verifier: None)
    response = client.get('/api/v1/auth/token',
                          params={'code_verifier': 'unknown'})
    assert response.status_code == 404


def test_internal_request_passes(monkeypatch, explicit_proxy):
    monkeypatch.setenv(skylet_constants.ENV_VAR_INTERNAL_AUTH_TOKEN,
                       _INTERNAL_TOKEN)
    monkeypatch.delenv(skylet_constants.ENV_VAR_SERVER_LOCAL_ONLY,
                       raising=False)
    client = fastapi.testclient.TestClient(server.app,
                                           client=('127.0.0.1', 50000))
    response = _role(
        client,
        headers={server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
    assert response.status_code == 200
    # Loopback alone is not trusted.
    assert _role(client).status_code == 401


def test_websocket_rejected(client, explicit_proxy):
    with pytest.raises(starlette.websockets.WebSocketDisconnect) as exc:
        with client.websocket_connect(
                '/kubernetes-pod-ssh-proxy?cluster_name=c') as ws:
            ws.receive_bytes()
    assert exc.value.code == 4401


@pytest.mark.asyncio
async def test_path_marked_anonymous_by_auth_middleware_passes(explicit_proxy):
    # e.g. a plugin's own unauthenticated route, marked by its auth middleware.
    middleware = server.AnonymousRequestMiddleware(app=None).middleware
    request = types.SimpleNamespace(
        state=types.SimpleNamespace(auth_user=None, anonymous_user=True),
        url=types.SimpleNamespace(path='/plugins/api/agent/heartbeat'),
        client=types.SimpleNamespace(host='10.0.0.1'),
        headers={})
    assert await middleware.on_request(request) is None
    request.state.anonymous_user = False
    response = await middleware.on_request(request)
    assert response.status_code == 401


def test_gate_is_innermost():
    # Innermost, inside every core auth middleware. (No plugins load here, so
    # this does not check that it is appended after them.)
    assert server.app.user_middleware[-1].cls is (
        server.AnonymousRequestMiddleware)
