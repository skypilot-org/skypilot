"""How requests are authenticated, as counted by the metrics middleware.

A header that cannot be used leaves the request with no identity;
`AnonymousRequestMiddleware`, not part of this stack, decides whether that is a
401. These tests drive requests through the real middleware stack, in the
server's order, and read the counters the alerts are built on.
"""
import os
import subprocess
import sys
import time
import types
from unittest import mock

import fastapi
from fastapi import responses
from fastapi import testclient
import jwt as pyjwt
import prometheus_client as prom
import pytest

from sky.server import config as server_config
from sky.server import constants as server_constants
from sky.server import metrics
from sky.server import server
from sky.skylet import constants

_HEADER = 'x-amzn-oidc-data'
_AUTH_TOTAL = 'sky_apiserver_request_auth_total'
_UNUSABLE_TOTAL = 'sky_apiserver_auth_proxy_header_unusable_total'
_INTERNAL_TOKEN = 'b' * 32
_INTERNAL_HEADERS = {
    server_constants.INTERNAL_AUTH_HEADER.lower(): _INTERNAL_TOKEN
}


def _value(name, labels):
    return prom.REGISTRY.get_sample_value(name, labels) or 0.0


def _snapshot():
    sources = {
        source: _value(_AUTH_TOTAL, {'source': source})
        for source in ('proxy_header', 'oauth2_proxy', 'bearer', 'basic',
                       'other', 'loopback', 'none')
    }
    reasons = {
        reason: _value(_UNUSABLE_TOTAL, {'reason': reason})
        for reason in ('jwt_decode_error', 'jwt_claim_missing', 'empty')
    }
    return sources, reasons


def _delta(before):
    after = _snapshot()
    return ({
        k: v - before[0][k] for k, v in after[0].items() if v != before[0][k]
    }, {k: v - before[1][k] for k, v in after[1].items() if v != before[1][k]})


def _alb_token(claims) -> str:
    """An ALB-shaped token: base64url segments that keep their padding."""
    token = pyjwt.encode(claims, 'secret', algorithm='HS256')
    return '.'.join(seg + '=' * (-len(seg) % 4) for seg in token.split('.'))


@pytest.fixture
def client():
    """The server's auth middlewares and the metrics middleware, same order."""
    proxy_config = server_config.ExternalProxyConfig(enabled=True,
                                                     header_name=_HEADER,
                                                     header_format='jwt',
                                                     jwt_identity_claim='email')
    app = fastapi.FastAPI()

    @app.get('/api/status')
    async def status(request: fastapi.Request):  # pylint: disable=unused-variable
        return {
            'unusable': getattr(request.state, 'auth_proxy_header_unusable',
                                None)
        }

    @app.get('/api/health')
    async def health():  # pylint: disable=unused-variable
        return {}

    # Stand-ins for the plugin's inner middlewares: one authenticates without
    # tagging itself, the others answer the request themselves.
    @app.middleware('http')
    async def plugin_like(request, call_next):  # pylint: disable=unused-variable
        mode = request.headers.get('x-test-plugin')
        if mode == 'session' and request.state.auth_user is None:
            request.state.auth_user = mock.Mock(name='session-user')
        elif mode == 'reject':
            return responses.JSONResponse({'detail': 'no'}, status_code=401)
        elif mode == 'redirect':
            return responses.RedirectResponse('/login', status_code=302)
        return await call_next(request)

    # add_middleware puts the last one added outermost, as in server.py.
    app.add_middleware(server.ImpersonationMiddleware)
    app.add_middleware(server.AuthProxyMiddleware)
    app.add_middleware(server.BearerTokenMiddleware)
    app.add_middleware(server.InitializeRequestAuthUserMiddleware)
    app.add_middleware(metrics.PrometheusMiddleware)

    with mock.patch.object(server.server_config,
                           'load_external_proxy_config',
                           return_value=proxy_config), \
            mock.patch.object(server.global_user_state,
                              'add_or_update_user',
                              return_value=False), \
            mock.patch.object(server.db_lookup,
                              'ensure_role_for_authenticated_user',
                              new=mock.AsyncMock(return_value=None)), \
            mock.patch.dict(os.environ,
                            {constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS: 'true'}):
        yield testclient.TestClient(app)


def test_padded_alb_token_is_header_identified(client):
    before = _snapshot()
    token = _alb_token({'email': 'alice@example.com'})
    assert client.get('/api/status', headers={
        _HEADER: token
    }).status_code == 200
    assert _delta(before) == ({'proxy_header': 1}, {})


@pytest.mark.parametrize('header_value,reason', [
    ('not-a-jwt', 'jwt_decode_error'),
    (_alb_token({'sub': 'no-email-claim'}), 'jwt_claim_missing'),
    (_alb_token({'email': 5}), 'jwt_claim_missing'),
    (_alb_token({'email': ['alice@example.com']}), 'jwt_claim_missing'),
    ('', 'empty'),
])
def test_unusable_header_proceeds_without_identity_and_is_counted(
        client, header_value, reason):
    before = _snapshot()
    response = client.get('/api/status', headers={_HEADER: header_value})
    assert response.status_code == 200
    # An empty header counts as an absent one.
    assert response.json() == {'unusable': reason != 'empty'}
    assert _delta(before) == ({'none': 1}, {reason: 1})


def test_no_header_is_none_but_not_unusable(client):
    before = _snapshot()
    assert client.get('/api/status').status_code == 200
    assert _delta(before) == ({'none': 1}, {})


def test_header_next_to_a_bearer_identity_is_not_unusable(client):
    """An outer middleware's identity wins and the header is ignored, so a
    bad header there is not a failure of the configured auth."""
    before = _snapshot()
    row = {'expires_at': None, 'last_used_at': int(time.time())}
    user_info = types.SimpleNamespace(name='sa')
    with mock.patch('sky.users.token_service.token_service') as tks, \
            mock.patch.object(server.sa_token_cache, 'get',
                              return_value=(row, user_info)):
        tks.secret_loaded.return_value = True
        tks.verify_token.return_value = {
            'sub': 'sa-1',
            'name': 'sa',
            'token_id': 'tok-1'
        }
        response = client.get('/api/status',
                              headers={
                                  'Authorization': 'Bearer sky_token',
                                  _HEADER: 'not-a-jwt'
                              })
    assert response.status_code == 200
    assert _delta(before) == ({'bearer': 1}, {})


def test_impersonated_request_keeps_the_callers_source(client):
    """The service account authenticated the request; acting as another
    user does not change how."""
    before = _snapshot()
    row = {'expires_at': None, 'last_used_at': int(time.time())}
    caller = types.SimpleNamespace(name='sa')
    target = types.SimpleNamespace(id='u-2', name='bob')
    with mock.patch('sky.users.token_service.token_service') as tks, \
            mock.patch.object(server.sa_token_cache, 'get',
                              return_value=(row, caller)), \
            mock.patch.object(server.impersonation, 'precheck'), \
            mock.patch.object(server.impersonation, 'check',
                              return_value=target) as check:
        tks.secret_loaded.return_value = True
        tks.verify_token.return_value = {
            'sub': 'sa-1',
            'name': 'sa',
            'token_id': 'tok-1'
        }
        response = client.get(
            '/api/status',
            headers={
                'Authorization': 'Bearer sky_token',
                server_constants.IMPERSONATE_USER_HEADER: 'bob'
            })
    assert response.status_code == 200
    check.assert_called_once()  # the impersonation really happened
    assert _delta(before) == ({'bearer': 1}, {})


def test_middleware_rejections_are_not_counted(client):
    """401s and login redirects did not proceed; they are rejections."""
    before = _snapshot()
    with mock.patch('sky.users.token_service.token_service') as tks:
        tks.secret_loaded.return_value = True
        tks.verify_token.return_value = None
        assert client.get('/api/status',
                          headers={
                              'Authorization': 'Bearer sky_revoked'
                          }).status_code == 401
    assert client.get('/api/status', headers={
        'x-test-plugin': 'reject'
    }).status_code == 401
    assert client.get('/api/status',
                      headers={
                          'x-test-plugin': 'redirect'
                      },
                      follow_redirects=False).status_code == 302
    assert _delta(before) == ({}, {})


def test_unmatched_route_is_not_counted(client):
    before = _snapshot()
    assert client.get('/api/no-such-route').status_code == 404
    assert _delta(before) == ({}, {})


def test_failure_to_count_an_unusable_header_does_not_fail_the_request(client):
    with mock.patch.object(
            server.metrics_utils,
            'SKY_APISERVER_AUTH_PROXY_HEADER_UNUSABLE_TOTAL') as counter:
        counter.labels.side_effect = ValueError('bad label')
        response = client.get('/api/status', headers={_HEADER: 'not-a-jwt'})
    counter.labels.assert_called_once_with(reason='jwt_decode_error')
    assert response.status_code == 200


def test_untagged_identity_is_other(client):
    before = _snapshot()
    assert client.get('/api/status', headers={
        'x-test-plugin': 'session'
    }).status_code == 200
    assert _delta(before) == ({'other': 1}, {})


def test_health_probe_is_not_counted_but_its_unusable_header_is(client):
    before = _snapshot()
    assert client.get('/api/health').status_code == 200
    assert client.get('/api/health', headers={
        _HEADER: 'not-a-jwt'
    }).status_code == 200
    assert _delta(before) == ({}, {'jwt_decode_error': 1})


@pytest.mark.parametrize('path', ['/api/status', '/api/health'])
def test_basic_auth_identity_is_basic(path):
    app = fastapi.FastAPI()

    @app.get(path)
    async def route():  # pylint: disable=unused-variable
        return {}

    app.add_middleware(server.BasicAuthMiddleware)
    app.add_middleware(server.InitializeRequestAuthUserMiddleware)
    app.add_middleware(metrics.PrometheusMiddleware)
    seen = {}

    @app.middleware('http')
    async def capture(request, call_next):  # pylint: disable=unused-variable
        response = await call_next(request)
        seen['source'] = request.state.auth_source
        return response

    user = types.SimpleNamespace(id='u-1', name='alice')
    before = _snapshot()
    with mock.patch.object(server, '_find_basic_auth_user', return_value=user):
        response = testclient.TestClient(app).get(path, auth=('alice', 'pw'))
    assert response.status_code == 200
    assert seen['source'] == 'basic'
    expected = {} if path == '/api/health' else {'basic': 1}
    assert _delta(before) == (expected, {})


def _bare_request(state, client_host='10.0.0.1', headers=None):
    scope = {
        'type': 'http',
        'method': 'GET',
        'path': '/api/status',
        'headers': [
            (k.encode(), v.encode()) for k, v in (headers or {}).items()
        ],
        'query_string': b'',
        'state': state,
        'client': (client_host, 1234),
    }
    return fastapi.Request(scope)


@pytest.mark.parametrize('state,client_host,headers,expected', [
    ({
        'auth_user': object(),
        'auth_source': 'bearer'
    }, '10.0.0.1', None, 'bearer'),
    ({
        'auth_user': object(),
        'auth_source': None
    }, '10.0.0.1', None, 'other'),
    ({
        'auth_user': None,
        'auth_source': None
    }, '127.0.0.1', _INTERNAL_HEADERS, 'loopback'),
    ({
        'auth_user': None,
        'auth_source': None
    }, '127.0.0.1', None, 'none'),
    ({
        'auth_user': None,
        'auth_source': None
    }, '127.0.0.1', {
        'x-forwarded-for': '1.2.3.4'
    }, 'none'),
    ({
        'auth_user': None,
        'auth_source': None
    }, '10.0.0.1', None, 'none'),
    ({}, '10.0.0.1', None, 'none'),
])
def test_get_auth_source_label(state, client_host, headers, expected,
                               monkeypatch):
    # Only a loopback peer with the internal token counts as loopback; one
    # without it (e.g., kubectl port-forward) is anonymous.
    monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, _INTERNAL_TOKEN)
    monkeypatch.delenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, raising=False)
    request = _bare_request(state, client_host, headers)
    # pylint: disable=protected-access
    assert metrics._get_auth_source_label(request) == expected


def test_every_label_value_is_exported_before_any_request():
    """increase() cannot see the first sample of a series that appears
    mid-window, so a fresh pod's first failure would be lost without these
    zeros. A new process, so no other test has created the series."""
    code = ('import prometheus_client as prom\n'
            'from sky.metrics import utils\n'
            'print(prom.generate_latest(prom.REGISTRY).decode())\n')
    out = subprocess.run([sys.executable, '-c', code],
                         check=True,
                         capture_output=True,
                         text=True).stdout
    for source in ('proxy_header', 'oauth2_proxy', 'bearer', 'basic', 'other',
                   'loopback', 'none'):
        assert f'{_AUTH_TOTAL}{{source="{source}"}} 0.0' in out
    for reason in ('jwt_decode_error', 'jwt_claim_missing', 'empty'):
        assert f'{_UNUSABLE_TOTAL}{{reason="{reason}"}} 0.0' in out
