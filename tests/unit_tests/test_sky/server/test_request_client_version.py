"""The client's version string reaches the executor request context."""
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.server import common as server_common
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
