"""Unit tests for sky.server.requests.payloads module."""
import copy
import json
import pickle
from typing import Optional
from unittest import mock

import pydantic
import pytest

from sky import skypilot_config
from sky.server import constants as server_constants
from sky.server.requests import payloads
from sky.skylet import constants
from sky.usage import usage_lib


@pytest.mark.parametrize('api_version', [
    None,
    server_constants.MIN_JOBS_STATUS_CHECK_INTERVAL_API_VERSION - 1,
    server_constants.MIN_JOBS_STATUS_CHECK_INTERVAL_API_VERSION,
    server_constants.MIN_JOBS_STATUS_CHECK_INTERVAL_API_VERSION + 1,
])
@pytest.mark.parametrize('other_settings', [{}, {'min_retries': 10}])
def test_status_check_interval_override_api_compatibility(
        monkeypatch, api_version, other_settings):
    config = {
        'jobs': {
            'status_check': {
                'interval_seconds': 2.5,
                **other_settings
            }
        }
    }
    original = copy.deepcopy(config)
    warning = mock.Mock()
    monkeypatch.setattr(payloads.annotations, 'is_on_api_server', False)
    monkeypatch.setattr(payloads.versions, 'get_remote_api_version',
                        lambda: api_version)
    monkeypatch.setattr(payloads.logger, 'warning', warning)

    with skypilot_config.override_skypilot_config(config):
        loaded_config = skypilot_config.to_dict()
        body = payloads.RequestBody()
        outgoing = json.loads(
            body.model_dump_json())['override_skypilot_config']
        supported = (
            api_version is not None and api_version >=
            server_constants.MIN_JOBS_STATUS_CHECK_INTERVAL_API_VERSION)
        expected = dict(original['jobs']['status_check'])
        if supported:
            warning.assert_not_called()
        else:
            expected.pop('interval_seconds')
            warning.assert_called_once()
            warning_message = warning.call_args.args[0]
            assert 'jobs.status_check.interval_seconds' in warning_message
            assert 'server default' in warning_message
        assert outgoing['jobs']['status_check'] == expected
        assert skypilot_config.to_dict() == loaded_config
    assert config == original

    # An empty status_check override must preserve server-side defaults.
    with skypilot_config.override_skypilot_config(
        {'jobs': {
            'status_check': {
                'min_retries': 7
            }
        }}):
        with skypilot_config.override_skypilot_config(outgoing):
            assert skypilot_config.get_nested(
                ('jobs', 'status_check', 'min_retries'),
                default_value=None) == other_settings.get('min_retries', 7)


def test_status_check_interval_absent_does_not_check_api_version(monkeypatch):
    monkeypatch.setattr(payloads.annotations, 'is_on_api_server', False)
    get_version = mock.Mock()
    warning = mock.Mock()
    monkeypatch.setattr(payloads.versions, 'get_remote_api_version',
                        get_version)
    monkeypatch.setattr(payloads.logger, 'warning', warning)
    with skypilot_config.override_skypilot_config(
        {'jobs': {
            'status_check': {
                'min_retries': 5
            }
        }}):
        payloads.get_override_skypilot_config_from_client()
    get_version.assert_not_called()
    warning.assert_not_called()


def test_status_check_interval_override_on_api_server(monkeypatch):
    monkeypatch.setattr(payloads.annotations, 'is_on_api_server', True)
    get_version = mock.Mock()
    monkeypatch.setattr(payloads.versions, 'get_remote_api_version',
                        get_version)
    assert payloads.get_override_skypilot_config_from_client() == {}
    get_version.assert_not_called()


def test_request_body_env_vars_includes_expected_keys(monkeypatch):
    monkeypatch.setattr(usage_lib.messages.usage, 'run_id', 'run-id')

    server_env = f'{constants.SKYPILOT_SERVER_ENV_VAR_PREFIX}BAR'
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       '/tmp/config.yaml')
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG,
                       '/tmp/global.yaml')
    monkeypatch.setenv(skypilot_config.ENV_VAR_PROJECT_CONFIG,
                       '/tmp/project.yaml')
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, 'db-uri')
    monkeypatch.setenv(constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS, '1000000')
    monkeypatch.setenv(constants.IMPERSONATE_USER_ENV_VAR, 'alice')
    monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, 'secret')
    # A consolidated controller's launches must reach the main server without
    # these, or it would treat the job owner as an admin.
    controller_envs = [
        constants.OVERRIDE_CONSOLIDATION_MODE,
        constants.IS_SKYPILOT_SERVE_CONTROLLER
    ]
    for env in controller_envs:
        monkeypatch.setenv(env, 'true')

    monkeypatch.setattr(payloads.common, 'is_api_server_local', lambda: True)
    local_env = payloads.request_body_env_vars()
    assert server_env not in local_env
    assert constants.ENV_VAR_INTERNAL_AUTH_TOKEN not in local_env
    assert local_env[
        skypilot_config.ENV_VAR_SKYPILOT_CONFIG] == '/tmp/config.yaml'
    assert constants.ENV_VAR_DB_CONNECTION_URI not in local_env
    # Server-side setting: the server derives the timeouts on its own users
    # upsert from it, so a client must never supply it.
    assert constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS not in local_env
    # Client-only: applies to this client's own requests, via a header.
    assert constants.IMPERSONATE_USER_ENV_VAR not in local_env
    assert skypilot_config.ENV_VAR_GLOBAL_CONFIG not in local_env
    assert skypilot_config.ENV_VAR_PROJECT_CONFIG not in local_env
    assert not set(controller_envs) & set(local_env)

    monkeypatch.setattr(payloads.common, 'is_api_server_local', lambda: False)
    remote_env = payloads.request_body_env_vars()
    assert 'AWS_PROFILE' not in remote_env
    assert skypilot_config.ENV_VAR_SKYPILOT_CONFIG not in remote_env
    assert skypilot_config.ENV_VAR_GLOBAL_CONFIG not in remote_env
    assert skypilot_config.ENV_VAR_PROJECT_CONFIG not in remote_env
    assert constants.CLIENT_USER_HASH_ENV_VAR not in remote_env
    assert constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS not in remote_env
    assert constants.IMPERSONATE_USER_ENV_VAR not in remote_env
    assert constants.ENV_VAR_INTERNAL_AUTH_TOKEN not in remote_env


def test_request_body_env_vars_client_user_hash_with_basic_auth(monkeypatch):
    """client user hash env var is included when basic auth is enabled."""
    monkeypatch.setattr(usage_lib.messages.usage, 'run_id', 'run-id')
    monkeypatch.setattr(payloads.common, 'is_api_server_local', lambda: True)
    monkeypatch.setattr(payloads.common, 'basic_auth_enabled', True)
    monkeypatch.setattr(payloads.common, 'client_user_hash', 'abcd1234')

    env_vars = payloads.request_body_env_vars()
    assert env_vars[constants.CLIENT_USER_HASH_ENV_VAR] == 'abcd1234'


def test_request_body_env_vars_client_user_hash_none_with_basic_auth(
        monkeypatch):
    """client user hash env var is skipped when basic auth is enabled but hash is None."""
    monkeypatch.setattr(usage_lib.messages.usage, 'run_id', 'run-id')
    monkeypatch.setattr(payloads.common, 'is_api_server_local', lambda: True)
    monkeypatch.setattr(payloads.common, 'basic_auth_enabled', True)
    monkeypatch.setattr(payloads.common, 'client_user_hash', None)

    env_vars = payloads.request_body_env_vars()
    assert constants.CLIENT_USER_HASH_ENV_VAR not in env_vars


def test_create_debug_dump_body_overall_deadline_threads_through():
    """overall_deadline must survive to_kwargs so the executor forwards it to
    core.create_debug_dump; omitting it stays None (back-compat)."""
    kwargs = payloads.CreateDebugDumpBody(
        managed_job_ids=[37], overall_deadline=1234567890.0).to_kwargs()
    assert kwargs['overall_deadline'] == 1234567890.0
    assert kwargs['managed_job_ids'] == [37]

    # Omitted -> None, i.e. unchanged (no-deadline) behavior.
    default_kwargs = payloads.CreateDebugDumpBody(
        managed_job_ids=[37]).to_kwargs()
    assert default_kwargs['overall_deadline'] is None


def test_create_debug_dump_body_ignores_unknown_field():
    """Version-skew guard: a newer caller (e.g. a plugin built against a newer
    OSS) may pass a field this model doesn't define yet. BasePayload's
    extra='ignore' must drop it silently -- construct + JSON round-trip must
    not raise -- so a new plugin against an old OSS degrades to a no-op rather
    than crashing every dump.
    """
    body = payloads.CreateDebugDumpBody(
        managed_job_ids=[37], some_future_field_old_oss_lacks='ignored')
    assert not hasattr(body, 'some_future_field_old_oss_lacks')
    assert 'some_future_field_old_oss_lacks' not in body.to_kwargs()
    # The path the request actually takes across replicas: serialize -> store
    # -> reload. Must survive without the unknown field tripping validation.
    reloaded = payloads.CreateDebugDumpBody.model_validate_json(
        body.model_dump_json())
    assert reloaded.managed_job_ids == [37]


def test_no_request_body_can_choose_the_kubernetes_identity():
    """execution.launch kwargs that decide a pod's service account stay
    in-process only: skipping the controller-name check (the controller
    account is picked by that prefix), or naming the account outright."""
    in_process_only = ('disable_controller_check', 'kubernetes_identity')
    for obj in vars(payloads).values():
        if isinstance(obj, type) and issubclass(obj, payloads.BasePayload):
            for field in in_process_only:
                assert field not in obj.model_fields, (obj, field)


def test_launch_body_drops_disable_controller_check(monkeypatch):
    """An old client (or a hand-written request) still sending the field."""
    monkeypatch.setattr(payloads.common, 'process_mounts_in_task_on_api_server',
                        lambda *args, **kwargs: 'dag')
    body = payloads.LaunchBody(task='task-yaml',
                               cluster_name='sky-jobs-controller-attacker',
                               disable_controller_check=True)
    kwargs = body.to_kwargs()
    assert kwargs['cluster_name'] == 'sky-jobs-controller-attacker'
    assert '_disable_controller_check' not in kwargs
    assert 'disable_controller_check' not in kwargs


def test_client_cannot_set_the_resume_state():
    """The server may unpickle the resume state, so no input can carry it."""
    sent = {'_resume_state': 'evil', 'resume_state': 'evil'}
    bodies = [
        payloads.RequestBody(**sent),
        payloads.RequestBody.model_validate(sent),
        payloads.RequestBody.model_validate_json(json.dumps(sent)),
    ]
    assert [body.resume_state for body in bodies] == [None] * 3
    for obj in vars(payloads).values():
        if isinstance(obj, type) and issubclass(obj, payloads.RequestBody):
            assert not set(sent) & set(obj.model_fields), obj
            # With `allow`, undeclared input would be kept on the body.
            assert obj.model_config.get('extra') == 'ignore', obj


def test_resume_state_is_not_an_argument_of_the_entrypoint():
    body = payloads.RequestBody()
    body.set_resume_state('state')
    assert body.to_kwargs() == {}


class _BodyBeforeResumeState(pydantic.BaseModel):
    x: int = 0


class _BodyWithResumeState(_BodyBeforeResumeState):
    _resume_state: Optional[str] = pydantic.PrivateAttr(default=None)
    resume_state = payloads.RequestBody.resume_state
    set_resume_state = payloads.RequestBody.set_resume_state


# Both versions pickle the body under the same class path.
_BodyBeforeResumeState.__qualname__ = '_Body'
_BodyWithResumeState.__qualname__ = '_Body'


def test_resume_state_across_server_versions(monkeypatch):
    """Servers with and without the attribute read each other's bodies."""

    def run_as(cls, func, *args):
        monkeypatch.setitem(globals(), '_Body', cls)
        return func(*args)

    old, new = _BodyBeforeResumeState, _BodyWithResumeState
    from_old = run_as(new, pickle.loads, run_as(old, pickle.dumps, old(x=1)))
    assert from_old.x == 1
    assert from_old.resume_state is None

    from_old.set_resume_state('state')
    # An older server reads the body and writes it back.
    on_old = run_as(old, pickle.loads, run_as(new, pickle.dumps, from_old))
    assert on_old.model_dump() == {'x': 1}
    back = run_as(new, pickle.loads, run_as(old, pickle.dumps, on_old))
    assert back.resume_state == 'state'
