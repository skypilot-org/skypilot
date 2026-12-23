"""The client's version string reaches the executor request context."""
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


def test_sync_handler_hook_reports_dashboard_client_version(monkeypatch):
    """A callback fired from a synchronous HTTP handler (such as a role
    update) sees the client version APIVersionMiddleware recorded for the
    request, and none when the request sent no version headers."""
    monkeypatch.setattr(context, '_CONTEXT',
                        contextvars.ContextVar('sky_context', default=None))
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})

    app = fastapi.FastAPI()

    @app.post('/change')
    def change() -> None:
        # Synchronous, so it runs on the threadpool like the role handlers.
        plugin_hooks.fire_access_changes([
            plugin_hooks.AccessChange(subject_id='u1',
                                      kind='role',
                                      before=['admin'],
                                      after=['user'])
        ])

    app.add_middleware(api_server.APIVersionMiddleware)

    seen = []
    monkeypatch.setattr(
        plugin_hooks, '_ACCESS_CHANGE_HOOKS', {
            'test': lambda changes, ctx: seen.append(
                common_utils.get_current_client_version())
        })

    client = fastapi.testclient.TestClient(app)
    response = client.post('/change',
                           headers={
                               server_constants.API_VERSION_HEADER: str(
                                   server_constants.API_VERSION),
                               server_constants.VERSION_HEADER: 'dashboard;',
                           })
    assert response.status_code == 200, response.text
    assert seen == ['dashboard;']

    # A request without the version headers reports no client version.
    seen.clear()
    response = client.post('/change')
    assert response.status_code == 200, response.text
    assert seen == [None]


class _SeedsRoleBeforeDispatch:
    """Fires an access change before the endpoint is dispatched, as the auth
    proxy middlewares do when they seed a new user's first role."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            plugin_hooks.fire_access_changes([
                plugin_hooks.AccessChange(subject_id='new-user',
                                          kind='role',
                                          before=[],
                                          after=['user'])
            ])
        await self.app(scope, receive, send)


def test_hook_before_dispatch_sees_the_request_path(monkeypatch):
    """A change fired by a middleware before the endpoint is dispatched still
    names the path the request arrived on."""
    monkeypatch.setattr(context, '_CONTEXT',
                        contextvars.ContextVar('sky_context', default=None))
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})

    app = fastapi.FastAPI()

    @app.get('/api/health')
    async def health() -> dict:
        return {}

    app.add_middleware(_SeedsRoleBeforeDispatch)
    # Outermost, as in the server.
    app.add_middleware(api_server.RequestIDMiddleware)

    seen = []
    monkeypatch.setattr(
        plugin_hooks, '_ACCESS_CHANGE_HOOKS', {
            'test': lambda changes, ctx: seen.append(
                (ctx.request_id is not None, ctx.request_path))
        })

    response = fastapi.testclient.TestClient(app).get('/api/health')
    assert response.status_code == 200, response.text
    assert seen == [(True, '/api/health')]
