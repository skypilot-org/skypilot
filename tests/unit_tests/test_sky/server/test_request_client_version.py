"""The client's version string reaches the executor request context."""
import contextlib
import contextvars

import fastapi
import fastapi.testclient

from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.server import common as server_common
from sky.server import constants as server_constants
from sky.server import plugin_hooks
from sky.server import server as api_server
from sky.server import versions
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.users import server as users_server
from sky.utils import common_utils
from sky.utils import context


def test_stamp_request_body_captures_client_version(monkeypatch):
    monkeypatch.setattr(versions, 'get_remote_version', lambda: 'dashboard;')
    body = payloads.RequestBody()
    executor.stamp_request_body(body, models.User(id='u0', name='root'))
    assert body.client_version == 'dashboard;'
    assert 'client_version' not in body.to_kwargs()


def test_reload_for_new_request_forwards_client_version(monkeypatch):
    calls = {}
    monkeypatch.setattr(common_utils, 'set_request_context',
                        lambda **kwargs: calls.update(kwargs))
    monkeypatch.setattr(sky_logging, 'reload_logger', lambda: None)
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(server_common.annotations, 'clear_request_level_cache',
                        lambda **kwargs: None)
    monkeypatch.setattr(server_common.usage_lib.messages, 'reset',
                        lambda *args: None)
    server_common.reload_for_new_request(client_entrypoint='entry',
                                         client_command='cmd',
                                         using_remote_api_server=False,
                                         user=models.User(id='u0', name='root'),
                                         request_id='req-1',
                                         request_name='sky.workspaces.create',
                                         client_version='dashboard;')
    assert calls['request_name'] == 'sky.workspaces.create'
    assert calls['client_version'] == 'dashboard;'


def test_get_current_client_version_roundtrip():
    context.initialize()
    common_utils.set_request_context(None,
                                     None,
                                     False,
                                     models.User(id='u0', name='root'),
                                     'req-1',
                                     client_version='dashboard;')
    assert common_utils.get_current_client_version() == 'dashboard;'


def test_worker_client_version_wins_over_http_value(monkeypatch):
    """A worker-stamped client version takes precedence over the HTTP one."""
    monkeypatch.setattr(versions, 'get_remote_version', lambda: 'dashboard;')
    monkeypatch.setattr(context, '_CONTEXT',
                        contextvars.ContextVar('sky_context', default=None))
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})
    context.initialize()
    common_utils.set_request_context(None,
                                     None,
                                     False,
                                     models.User(id='u0', name='root'),
                                     'req-1',
                                     client_version='cli;')
    assert common_utils.get_current_client_version() == 'cli;'


def test_get_current_client_version_falls_back_to_http_value(monkeypatch):
    """Without a request context, the HTTP-scoped value is used; an absent
    header (recorded as 'unknown') yields None."""
    monkeypatch.setattr(context, '_CONTEXT',
                        contextvars.ContextVar('sky_context', default=None))
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})
    monkeypatch.setattr(versions, 'get_remote_version', lambda: 'dashboard;')
    assert common_utils.get_current_client_version() == 'dashboard;'
    monkeypatch.setattr(versions, 'get_remote_version', lambda: 'unknown')
    assert common_utils.get_current_client_version() is None


class _NoAuthUser:
    """Sets `request.state.auth_user` as the auth middlewares do."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            scope.setdefault('state', {})['auth_user'] = None
        await self.app(scope, receive, send)


def test_sync_role_update_reports_dashboard_client_version(monkeypatch):
    """A callback fired by a synchronous role update sees the request's
    client version, recorded by APIVersionMiddleware for the HTTP request."""
    monkeypatch.setattr(context, '_CONTEXT',
                        contextvars.ContextVar('sky_context', default=None))
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})

    app = fastapi.FastAPI()
    app.include_router(users_server.router, prefix='/users')
    app.add_middleware(api_server.APIVersionMiddleware)
    app.add_middleware(_NoAuthUser)

    monkeypatch.setattr(users_server.rbac, 'get_supported_roles',
                        lambda: ['admin', 'user', 'viewer'])
    user = models.User(id='u1', name='alice')
    monkeypatch.setattr(users_server.global_user_state, 'get_user',
                        lambda user_id: user)
    monkeypatch.setattr(users_server.permission.permission_service,
                        'get_user_roles', lambda user_id: ['admin'])
    monkeypatch.setattr(users_server.resource_checker,
                        'check_user_role_demotion',
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(users_server, '_user_lock',
                        lambda user_id: contextlib.nullcontext())

    def fake_update_role(user_id, role, existing_user_only=False):
        del existing_user_only
        plugin_hooks.fire_access_changes([
            plugin_hooks.AccessChange(subject_id=user_id,
                                      kind='role',
                                      before=['admin'],
                                      after=[role])
        ])
        return True

    monkeypatch.setattr(users_server.permission.permission_service,
                        'update_role', fake_update_role)

    seen = []
    monkeypatch.setattr(
        plugin_hooks, '_ACCESS_CHANGE_HOOKS', {
            'test': lambda changes, ctx: seen.append(
                common_utils.get_current_client_version())
        })

    client = fastapi.testclient.TestClient(app)
    response = client.post('/users/update',
                           json={
                               'user_id': 'u1',
                               'role': 'user'
                           },
                           headers={
                               server_constants.API_VERSION_HEADER: str(
                                   server_constants.API_VERSION),
                               server_constants.VERSION_HEADER: 'dashboard;',
                           })
    assert response.status_code == 200, response.text
    assert seen == ['dashboard;']

    # A request without the version headers reports no client version.
    seen.clear()
    response = client.post('/users/update',
                           json={
                               'user_id': 'u1',
                               'role': 'user'
                           })
    assert response.status_code == 200, response.text
    assert seen == [None]
