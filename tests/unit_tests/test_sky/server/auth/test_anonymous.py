"""Identity-less requests on an external proxy deployment get the default role.

Covers the mode detection, the middleware that flags such requests, the role
and membership cap in the permission service, and the API-process handlers
that scope by the anonymous principal.
"""
import asyncio
import contextlib
import contextvars
import os
import unittest.mock as mock

import casbin
import fastapi
from fastapi import testclient
import pytest
import starlette.middleware
import starlette.websockets

from sky import exceptions
from sky import models
from sky.backends import backend_utils
from sky.server import constants as server_constants
from sky.server import download_utils
from sky.server import middleware_utils
from sky.server import server
from sky.server.auth import anonymous
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.server.requests import requests as requests_lib
from sky.server.requests import role_filter
from sky.skylet import constants
from sky.users import permission
from sky.users import rbac
from sky.users import server as users_server
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import context

_MODEL_PATH = os.path.join(os.path.dirname(permission.__file__), 'model.conf')
_ALICE_REQ = 'a1111111-1111-4111-8111-111111111111'
_BOB_REQ = 'b2222222-2222-4222-8222-222222222222'

# --- Mode detection ---------------------------------------------------------


@pytest.fixture
def server_yaml(monkeypatch):
    """Sets the raw server.yaml `auth.external_proxy` section."""
    for var in (constants.ENV_VAR_ENABLE_BASIC_AUTH,
                server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR,
                constants.ENV_VAR_SERVER_AUTH_USER_HEADER):
        monkeypatch.delenv(var, raising=False)
    anonymous.external_proxy_mode.cache_clear()

    def set_section(section):
        config = {} if section is None else {
            'auth': {
                'external_proxy': section
            }
        }
        monkeypatch.setattr(anonymous.server_config, 'load_server_config',
                            lambda: config_utils.Config.from_dict(config))
        anonymous.external_proxy_mode.cache_clear()

    yield set_section
    anonymous.external_proxy_mode.cache_clear()


@pytest.mark.parametrize('section,env,expected', [
    ({
        'enabled': True
    }, None, True),
    ({
        'enabled': True,
        'header_name': 'x-amzn-oidc-data',
        'header_format': 'jwt'
    }, None, True),
    ({
        'enabled': False
    }, None, False),
    (None, None, False),
    (None, (constants.ENV_VAR_ENABLE_BASIC_AUTH, 'true'), False),
    (None, (server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR, 'true'), False),
    (None, (constants.ENV_VAR_SERVER_AUTH_USER_HEADER, 'X-User'), False),
])
def test_external_proxy_mode_needs_explicit_true(server_yaml, monkeypatch,
                                                 section, env, expected):
    # Unset means external proxy auth is on by default, but that is also what a
    # server deployed without any auth looks like.
    if env is not None:
        monkeypatch.setenv(*env)
    server_yaml(section)
    assert anonymous.external_proxy_mode() is expected


# --- Permission service over an in-memory policy ----------------------------


@pytest.fixture
def service(monkeypatch):
    """An in-memory policy: admin-id is admin, bob a private-ws member."""
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, '1')
    svc = permission.PermissionService()
    svc.enforcer = casbin.SyncedEnforcer(_MODEL_PATH)
    svc.enforcer.add_grouping_policy('admin-id', 'admin')
    svc.enforcer.add_grouping_policy('bob', 'user')
    for path in ('/users/create', '/users/delete', '/users/batch_update'):
        svc.enforcer.add_policy('user', path, 'POST')
    svc.enforcer.add_policy('*', 'public-ws', '*')
    svc.enforcer.add_policy('bob', 'private-ws', '*')
    svc._viewer_allowlist = [('/users/role', 'GET')]
    monkeypatch.setattr(svc, '_load_policy_no_lock', lambda *a, **k: None)
    monkeypatch.setattr(permission, 'permission_service', svc)
    monkeypatch.setattr(permission.workspaces_utils,
                        'get_read_only_workspace_names', set)
    # The anonymous role when `rbac.default_role` is unset.
    monkeypatch.setattr(rbac, 'configured_default_role', lambda: None)
    return svc


def _cap(user_id, role):
    common_utils.set_request_context(client_entrypoint=None,
                                     client_command=None,
                                     using_remote_api_server=True,
                                     user=models.User(id=user_id, name=user_id),
                                     request_id='req',
                                     anonymous_role=role)


def test_sentinel_is_not_a_valid_user_hash():
    assert not common_utils.is_valid_user_hash(rbac.ANONYMOUS_SUBJECT)
    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: rbac.ANONYMOUS_SUBJECT,
            constants.USER_ENV_VAR: 'anonymous',
        })
    with pytest.raises(exceptions.InvalidUserIdError):
        executor.stamp_request_body(body, auth_user=None)


def test_anonymous_subject_has_default_role_and_public_workspaces(service):
    assert service.get_user_roles(rbac.ANONYMOUS_SUBJECT) == ['user']
    assert not permission.is_admin(rbac.ANONYMOUS_SUBJECT)
    assert service.get_accessible_workspace_names(
        rbac.ANONYMOUS_SUBJECT, {'public-ws', 'private-ws'}) == {'public-ws'}


def test_claimed_admin_id_is_capped(service):
    claimed = 'admin-id'
    assert permission.is_admin(claimed)
    _cap(claimed, 'user')
    assert service.get_user_roles(claimed) == ['user']
    assert service.roles_in_memory(claimed) == ['user']
    assert not permission.caller_is_admin()
    assert service.check_endpoint_permission(claimed, '/users/create', 'POST')
    # Another admin in the same request is not capped.
    service.enforcer.add_grouping_policy('other-admin', 'admin')
    assert service.get_user_roles('other-admin') == ['admin']
    assert permission.is_admin('other-admin')
    # The next request, not held to a role, is not capped.
    _cap(claimed, None)
    assert permission.caller_is_admin()


def test_set_current_user_caps_the_claimed_id(service):
    """For sync handlers, which set the user without a request context."""
    before = common_utils.get_role_cap()

    def run():
        context.initialize()
        claimed = models.User(id='admin-id', name='admin-id')
        common_utils.set_current_user(claimed, anonymous_role='user')
        assert service.get_user_roles('admin-id') == ['user']
        # Restoring the same user (e.g. `common.with_server_user`) keeps it.
        common_utils.set_current_user(claimed)
        assert service.get_user_roles('admin-id') == ['user']
        assert not permission.caller_is_admin()
        # Another id is not capped.
        service.enforcer.add_grouping_policy('other-admin', 'admin')
        assert service.get_user_roles('other-admin') == ['admin']

    contextvars.copy_context().run(run)
    assert common_utils.get_role_cap() == before


def test_set_current_user_refuses_a_global_cap():
    """Without a request context the cap would be process-global."""
    before = common_utils.get_role_cap()

    def run():
        assert context.get() is None
        claimed = models.User(id='admin-id', name='admin-id')
        with pytest.raises(RuntimeError):
            common_utils.set_current_user(claimed, anonymous_role='user')
        assert common_utils.get_role_cap() == before

    contextvars.copy_context().run(run)


def test_claimed_member_id_loses_private_workspace(service):
    assert service.check_workspace_permission('bob', 'private-ws')
    _cap('bob', 'user')
    assert not service.check_workspace_permission('bob', 'private-ws')
    assert service.check_workspace_permission('bob', 'public-ws')
    assert service.get_accessible_workspace_names(
        'bob', {'public-ws', 'private-ws'}) == {'public-ws'}


def test_admin_anonymous_role_keeps_every_workspace(service):
    _cap('bob', 'admin')
    assert permission.caller_is_admin()
    assert service.check_workspace_permission('bob', 'private-ws')


def test_caller_is_viewer_reads_the_cap(service, monkeypatch):
    monkeypatch.setenv(constants.USER_ID_ENV_VAR, 'admin-id')
    assert not backend_utils._caller_is_viewer()
    _cap('admin-id', 'viewer')
    assert backend_utils._caller_is_viewer()


# --- The middleware ---------------------------------------------------------


def _request(path='/users', method='GET', state=None, client='10.0.0.5'):
    return fastapi.Request({
        'type': 'http',
        'method': method,
        'path': path,
        'headers': [],
        'query_string': b'',
        'client': (client, 1234),
        'state': {
            'auth_user': None
        } if state is None else state,
    })


async def _ok(request):
    del request
    return fastapi.responses.JSONResponse({'message': 'success'})


@pytest.fixture
def proxy_mode(monkeypatch):
    monkeypatch.setattr(anonymous, 'external_proxy_mode', lambda: True)


async def _dispatch(request):
    middleware = server.AnonymousRoleMiddleware(app=mock.Mock())
    return await middleware.dispatch(request, _ok)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'path,method,role,status',
    [
        ('/users/create', 'POST', 'user', 403),
        ('/users/delete', 'POST', 'user', 403),
        ('/users/batch_update', 'POST', 'user', 403),
        ('/users', 'GET', 'user', 200),
        ('/users/create', 'POST', 'admin', 200),
        # Viewer goes through its allowlist: a bare enforce allows /launch.
        ('/launch', 'POST', 'viewer', 403),
        ('/users/role', 'GET', 'viewer', 200),
        # Same skips as RBACMiddleware, but the request is still flagged.
        ('/api/get', 'GET', 'viewer', 200),
    ])
async def test_anonymous_request_is_checked_as_role(service, proxy_mode,
                                                    monkeypatch, path, method,
                                                    role, status):
    monkeypatch.setattr(rbac, 'configured_default_role', lambda: role)
    request = _request(path, method)
    response = await _dispatch(request)
    assert response.status_code == status
    assert request.state.anonymous_role == role
    assert anonymous.get_request_anonymous_role() == role
    if status == 403:
        assert getattr(request.state, middleware_utils.REJECT_REASON_STATE_KEY,
                       None) == middleware_utils.REJECT_REASON_FORBIDDEN


@pytest.mark.asyncio
async def test_authenticated_request_is_not_flagged(service, proxy_mode):
    request = _request('/users/create',
                       'POST',
                       state={'auth_user': models.User(id='bob', name='bob')})
    response = await _dispatch(request)
    assert response.status_code == 200
    assert request.state.anonymous_role is None
    assert anonymous.get_request_anonymous_role() is None


@pytest.mark.asyncio
async def test_internal_request_is_not_flagged(service, proxy_mode,
                                               monkeypatch):
    monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, 'tok')
    request = fastapi.Request({
        'type': 'http',
        'method': 'POST',
        'path': '/users/create',
        'headers': [(server_constants.INTERNAL_AUTH_HEADER.lower().encode(),
                     b'tok')],
        'query_string': b'',
        'client': ('127.0.0.1', 1234),
        'state': {
            'auth_user': None
        },
    })
    response = await _dispatch(request)
    assert response.status_code == 200
    assert request.state.anonymous_role is None


@pytest.mark.asyncio
async def test_other_modes_stay_unscoped(service, monkeypatch):
    monkeypatch.setattr(anonymous, 'external_proxy_mode', lambda: False)
    request = _request('/users/create', 'POST')
    response = await _dispatch(request)
    assert response.status_code == 200
    assert request.state.anonymous_role is None
    assert anonymous.principal(request) is None


def test_middleware_is_innermost_after_plugins():
    # Plugins append theirs to user_middleware before the stack is built.
    assert server.app.user_middleware[-1].cls is server.AnonymousRoleMiddleware


def test_identity_set_by_an_inner_plugin_middleware_is_seen(proxy_mode):

    class PluginAuth(middleware_utils.ASGIMiddleware):

        async def on_request(self, request):
            request.state.auth_user = models.User(id='bob', name='bob')

    app = fastapi.FastAPI()

    @app.get('/whoami')
    async def whoami(request: fastapi.Request):
        return {'role': request.state.anonymous_role}

    app.add_middleware(server.InitializeRequestAuthUserMiddleware)
    # As in server.py: plugins append, then the anonymous layer is appended.
    app.user_middleware.append(starlette.middleware.Middleware(PluginAuth))
    app.user_middleware.append(
        starlette.middleware.Middleware(server.AnonymousRoleMiddleware))
    assert testclient.TestClient(app).get('/whoami').json() == {'role': None}


# --- API-process handlers ---------------------------------------------------


def _anonymous_request(role='user'):
    return _request(state={'auth_user': None, 'anonymous_role': role})


def test_principal():
    assert anonymous.principal(_anonymous_request()) is anonymous.ANONYMOUS_USER
    assert anonymous.principal(_request()) is None
    bob = models.User(id='bob', name='bob')
    assert anonymous.principal(_request(state={'auth_user': bob})) is bob


def test_users_role_reports_the_anonymous_role():
    assert users_server.get_current_user_role(_anonymous_request()) == {
        'id': '',
        'name': '',
        'role': 'user'
    }
    assert users_server.get_current_user_role(_request())['role'] == 'admin'


@pytest.mark.parametrize('kwargs', [{
    'role': 'admin'
}, {
    'password': 'new-password'
}])
def test_users_update_denied_for_anonymous(service, kwargs):
    body = payloads.UserUpdateBody(user_id='bob', **kwargs)
    with pytest.raises(fastapi.HTTPException) as e:
        users_server.user_update(_anonymous_request(), body)
    assert e.value.status_code == 403


def test_users_batch_update_denied_for_anonymous(service):
    body = payloads.UserBatchUpdateBody(user_ids=['bob'], role='admin')
    with pytest.raises(fastapi.HTTPException) as e:
        users_server.user_batch_update(_anonymous_request(), body)
    assert e.value.status_code == 403


def test_role_filter_for_anonymous(service):
    request = _anonymous_request()
    assert not role_filter.caller_is_admin(request)
    # Its requests belong to the ids its bodies declare: not scoped by id.
    assert role_filter.request_owner_scope(request) is None
    # Without ids, neither every user's requests nor a declared user's.
    for user_id in (None, 'bob'):
        body = payloads.RequestCancelBody(request_ids=None, user_id=user_id)
        with pytest.raises(fastapi.HTTPException) as e:
            role_filter.force_caller_scope_cancel_body(request, body)
        assert e.value.status_code == 403
    by_id = payloads.RequestCancelBody(request_ids=['abc', _BOB_REQ],
                                       user_id='bob')
    by_id = role_filter.force_caller_scope_cancel_body(request, by_id)
    assert by_id.request_ids == [_BOB_REQ]
    assert by_id.user_id is None


def test_role_filter_admin_anonymous_role(service, monkeypatch):
    monkeypatch.setattr(rbac, 'configured_default_role', lambda: 'admin')
    assert role_filter.caller_is_admin(_anonymous_request('admin'))


def test_role_filter_viewer_anonymous_role(service, monkeypatch):
    monkeypatch.setattr(rbac, 'configured_default_role', lambda: 'viewer')
    request = _anonymous_request('viewer')
    assert role_filter._is_viewer(request)
    with pytest.raises(fastapi.HTTPException):
        role_filter.force_caller_scope_cancel_body(
            request, payloads.RequestCancelBody(request_ids=['abc']))


@pytest.mark.asyncio
@pytest.mark.parametrize('dispatch_role,denied', [(None, False),
                                                  ('user', True)])
async def test_validate_runs_capped(service, monkeypatch, dispatch_role,
                                    denied):
    """In-process /validate: an admin-only policy denies a claimed admin id."""
    service.enforcer.add_policy('*', constants.SKYPILOT_DEFAULT_WORKSPACE, '*')
    monkeypatch.setattr(executor.global_user_state, 'add_or_update_user',
                        lambda user, **kwargs: (True, user))
    monkeypatch.setattr(executor, '_seed_role_if_missing',
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(server.dag_utils, 'load_dag_from_yaml_str',
                        lambda dag: mock.Mock())

    @contextlib.contextmanager
    def admin_only_policy(dag, **kwargs):
        del kwargs
        if not permission.caller_is_admin():
            raise exceptions.PermissionDeniedError('admin only')
        yield dag

    monkeypatch.setattr(server.admin_policy_utils,
                        'apply_and_use_config_in_current_request',
                        admin_only_policy)
    body = payloads.ValidateBody(dag='',
                                 request_options=None,
                                 env_vars={
                                     constants.USER_ID_ENV_VAR: 'admin-id',
                                     constants.USER_ENV_VAR: 'eve',
                                 })
    request = _request('/validate',
                       'POST',
                       state={
                           'auth_user': None,
                           'anonymous_role': dispatch_role,
                           'request_id': 'req-1'
                       })
    token = anonymous._request_anonymous_role.set(dispatch_role)
    try:
        if denied:
            with pytest.raises(fastapi.HTTPException) as e:
                await server.validate(body, request)
            assert e.value.status_code == 400
            assert 'admin only' in str(e.value.detail)
        else:
            await server.validate(body, request)
    finally:
        anonymous._request_anonymous_role.reset(token)


# --- The decision, for middlewares outside AnonymousRoleMiddleware ----------


@pytest.mark.parametrize('section,auth_user,internal,expected', [
    ({
        'enabled': True
    }, None, False, 'user'),
    ({
        'enabled': True
    }, models.User(id='bob', name='bob'), False, None),
    ({
        'enabled': True
    }, None, True, None),
    ({
        'enabled': False
    }, None, False, None),
    (None, None, False, None),
])
def test_role_for(server_yaml, monkeypatch, section, auth_user, internal,
                  expected):
    monkeypatch.setattr(rbac, 'configured_default_role', lambda: None)
    monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, 'tok')
    server_yaml(section)
    headers = [(server_constants.INTERNAL_AUTH_HEADER.lower().encode(),
                b'tok')] if internal else []
    request = fastapi.Request({
        'type': 'http',
        'method': 'GET',
        'path': '/users',
        'headers': headers,
        'query_string': b'',
        'client': ('127.0.0.1', 1234),
        'state': {
            'auth_user': auth_user
        },
    })
    assert anonymous.role_for(request) == expected


@pytest.mark.asyncio
async def test_middleware_decides_with_role_for(service, monkeypatch):
    monkeypatch.setattr(anonymous, 'role_for', lambda request: 'viewer')
    request = _request('/api/get')
    await _dispatch(request)
    assert request.state.anonymous_role == 'viewer'


# --- WebSocket handshakes go through the middleware -------------------------


def test_websocket_handshake_is_held_to_the_role(service, proxy_mode):
    service.enforcer.add_policy('user', '/blocked-ws', 'GET')
    app = fastapi.FastAPI()

    async def report(websocket: fastapi.WebSocket):
        await websocket.accept()
        await websocket.send_json({
            'role': anonymous.anonymous_role(websocket),
            'anonymous': anonymous.principal(websocket) is
                         anonymous.ANONYMOUS_USER,
        })
        await websocket.close()

    app.add_api_websocket_route('/ws', report)
    app.add_api_websocket_route('/blocked-ws', report)
    app.add_middleware(server.InitializeRequestAuthUserMiddleware)
    app.user_middleware.append(
        starlette.middleware.Middleware(server.AnonymousRoleMiddleware))
    client = testclient.TestClient(app)
    with client.websocket_connect('/ws') as websocket:
        assert websocket.receive_json() == {'role': 'user', 'anonymous': True}
    with pytest.raises(starlette.websockets.WebSocketDisconnect):
        with client.websocket_connect('/blocked-ws') as websocket:
            websocket.receive_json()


# --- Request objects: a capability for anonymous, unchanged otherwise -------

# server.yaml per arm: anonymous, and the two baselines that stay unscoped.
_MODES = {
    'anonymous': {
        'enabled': True
    },
    'no_server_yaml': None,
    'ingress_basic_auth': {
        'enabled': False
    },
}


@pytest.fixture(params=list(_MODES))
def mode(request, server_yaml, service):
    del service  # The anonymous role's permissions, in memory.
    server_yaml(_MODES[request.param])
    return request.param


def _entrypoint():
    pass


@pytest.fixture
def request_db(tmp_path, monkeypatch):
    """alice's running request, then bob's finished one with a result."""
    logs = tmp_path / 'logs'
    logs.mkdir()
    monkeypatch.setattr('sky.server.constants.API_SERVER_REQUEST_DB_PATH',
                        str(tmp_path / 'requests.db'))
    monkeypatch.setattr('sky.server.constants.REQUEST_LOG_PATH_PREFIX',
                        str(logs))
    requests_lib._DB = None

    def _row(request_id, user_id, status, created_at):
        return requests_lib.Request(request_id=request_id,
                                    name='sky.test',
                                    entrypoint=_entrypoint,
                                    request_body=payloads.RequestBody(),
                                    status=status,
                                    created_at=created_at,
                                    user_id=user_id)

    bob = _row(_BOB_REQ, 'bob', requests_lib.RequestStatus.SUCCEEDED, 2.0)
    bob.set_return_value('bob-secret')

    async def _seed():
        await requests_lib.create_if_not_exists_async(
            _row(_ALICE_REQ, 'alice', requests_lib.RequestStatus.RUNNING, 1.0))
        await requests_lib.create_if_not_exists_async(bob)

    asyncio.new_event_loop().run_until_complete(_seed())
    yield
    requests_lib._DB = None


def _get(path, **params):
    return testclient.TestClient(server.app).get(path, params=params)


def test_api_status_listing(request_db, mode):
    response = _get('/api/status', all_status=True)
    assert response.status_code == 200
    if mode == 'anonymous':
        assert response.json() == []
    else:
        assert {_ALICE_REQ, _BOB_REQ
               } <= {r['request_id'] for r in response.json()}


def test_api_status_listing_admin_anonymous_role(request_db, server_yaml,
                                                 service, monkeypatch):
    del service
    server_yaml(_MODES['anonymous'])
    monkeypatch.setattr(rbac, 'configured_default_role', lambda: 'admin')
    response = _get('/api/status', all_status=True)
    assert response.status_code == 200
    assert {_ALICE_REQ, _BOB_REQ} <= {r['request_id'] for r in response.json()}


def test_api_status_by_id(request_db, mode):
    response = _get('/api/status',
                    request_ids=[_BOB_REQ, _ALICE_REQ[:8]],
                    all_status=True,
                    fields=['request_id', 'return_value'])
    assert response.status_code == 200
    ids = [r['request_id'] for r in response.json()]
    assert ids == ([_BOB_REQ]
                   if mode == 'anonymous' else [_BOB_REQ, _ALICE_REQ])
    # Display columns only, whatever `fields` asks for.
    assert 'bob-secret' not in response.text


def test_api_get(request_db, mode):
    # Whoever holds the full id gets the result.
    response = _get('/api/get', request_id=_BOB_REQ)
    assert response.status_code == 200
    assert 'bob-secret' in response.text
    prefix = _get('/api/get', request_id=_BOB_REQ[:8])
    assert prefix.status_code == (404 if mode == 'anonymous' else 200)


def test_api_stream(request_db, mode, monkeypatch):

    class _Logs:

        def log_stream(self, request_id, **kwargs):
            del kwargs

            async def _stream():
                yield f'logs of {request_id}'

            return _stream()

    monkeypatch.setattr(server.log_provider, 'get_log_provider', _Logs)
    header = server_constants.STREAM_REQUEST_HEADER
    latest = _get('/api/stream', format='plain')
    if mode == 'anonymous':
        assert latest.status_code == 404
    else:
        assert latest.status_code == 200
        assert latest.headers[header] == _BOB_REQ
    prefix = _get('/api/stream', request_id=_ALICE_REQ[:8], format='plain')
    if mode == 'anonymous':
        assert prefix.status_code == 404
    else:
        assert prefix.text == f'logs of {_ALICE_REQ}'
    full = _get('/api/stream', request_id=_ALICE_REQ, format='plain')
    assert full.text == f'logs of {_ALICE_REQ}'


def test_api_request_completion(request_db, mode):
    response = _get('/api/completion/api_request', incomplete='')
    assert response.status_code == 200
    if mode == 'anonymous':
        assert response.json() == []
    else:
        assert {_ALICE_REQ, _BOB_REQ} <= set(response.json())


def _decided_request():
    """A request with the flag AnonymousRoleMiddleware would set."""
    request = _request(state={'auth_user': None})
    request.state.anonymous_role = anonymous.role_for(request)
    return request


def test_api_cancel_body(mode):
    request = _decided_request()
    body = role_filter.force_caller_scope_cancel_body(
        request,
        payloads.RequestCancelBody(request_ids=[_BOB_REQ, _ALICE_REQ[:8]],
                                   user_id='alice'))
    assert body.user_id is None
    assert body.request_ids == ([_BOB_REQ] if mode == 'anonymous' else
                                [_BOB_REQ, _ALICE_REQ[:8]])
    every_user = payloads.RequestCancelBody(request_ids=None, user_id=None)
    if mode == 'anonymous':
        with pytest.raises(fastapi.HTTPException) as e:
            role_filter.force_caller_scope_cancel_body(request, every_user)
        assert e.value.status_code == 403
    else:
        assert role_filter.force_caller_scope_cancel_body(
            request, every_user).user_id is None


# --- Per-user upload/download dirs -------------------------------------------


@pytest.mark.parametrize('user_type', [t.value for t in models.UserType])
def test_owner_user_id_refuses_authenticated_users(mode, monkeypatch,
                                                   user_type):
    rows = {
        'alice': models.User(id='alice', name='alice', user_type=user_type),
        'cli-hash': models.User(id='cli-hash', name='cli'),
    }
    monkeypatch.setattr(download_utils.global_user_state, 'get_user', rows.get)
    request = _decided_request()

    def owner(user_hash):
        return asyncio.run(download_utils.owner_user_id(request, user_hash))

    # Ids that no authenticated user owns keep working.
    assert owner('cli-hash') == 'cli-hash'
    assert owner('unknown') == 'unknown'
    if mode == 'anonymous':
        with pytest.raises(fastapi.HTTPException) as e:
            owner('alice')
        assert e.value.status_code == 403
    else:
        assert owner('alice') == 'alice'
