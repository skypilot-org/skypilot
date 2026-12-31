"""A non-admin runs only in the Kubernetes namespace the server resolves.

Neither a remote client's config nor a volume's `config.namespace` may name
another one. The namespace is what separates workspaces on a shared context.
"""
import contextlib
import textwrap
from unittest import mock

import fastapi
from fastapi.testclient import TestClient
import pytest

import sky
from sky import admin_policy
from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import provision
from sky import skypilot_config
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.server.requests import executor
from sky.server.requests import request_names
from sky.skylet import constants
from sky.users import permission
from sky.utils import admin_policy_utils
from sky.volumes.server import core
from sky.volumes.server import server

_ALICE = models.User(id='alice-id', name='alice')
_ADMIN = models.User(id='admin-id', name='admin')


@pytest.fixture
def server_config(monkeypatch, tmp_path):
    """Loads a server config; `kubeconfig-ns` is the kubeconfig's namespace."""
    monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, raising=False)
    monkeypatch.setattr(kubernetes_utils,
                        'get_kube_config_context_namespace',
                        lambda context=None: 'kubeconfig-ns')
    path = tmp_path / 'config.yaml'
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', str(path))

    def load(text):
        path.write_text(textwrap.dedent(text))
        skypilot_config.reload_config()

    load("""\
        kubernetes:
          namespace: server-ns
          context_configs:
            ctx2:
              namespace: server-ctx2-ns
        workspaces:
          default: {}
          pinned:
            kubernetes:
              namespace: pinned-ns
        """)
    yield load
    monkeypatch.undo()
    skypilot_config.reload_config()


def _global(namespace):
    return {'kubernetes': {'namespace': namespace}}


def _per_context(context, namespace):
    return {
        'kubernetes': {
            'context_configs': {
                context: {
                    'namespace': namespace
                }
            }
        }
    }


# --- the client config ------------------------------------------------------


@pytest.mark.parametrize('client, context, server_value', [
    (_global('ns-b'), 'ctx1', 'server-ns'),
    (_global('ns-b'), 'ctx2', 'server-ctx2-ns'),
    (_per_context('ctx1', 'ns-b'), 'ctx1', 'server-ns'),
    (_per_context('ctx2', 'ns-b'), 'ctx2', 'server-ctx2-ns'),
])
def test_a_remote_clients_namespace_is_ignored(server_config, client, context,
                                               server_value):
    with mock.patch.object(skypilot_config.logger, 'warning') as warning:
        with skypilot_config.override_skypilot_config(client,
                                                      from_loopback=False):
            assert kubernetes_utils.get_namespace(context) == server_value
    assert 'namespace' in warning.call_args[0][0]


def test_a_remote_clients_namespace_is_ignored_when_the_server_sets_none(
        server_config):
    server_config('kubernetes:\n  provision_timeout: 7\n')
    for client in (_global('ns-b'), _per_context('ctx1', 'ns-b')):
        with skypilot_config.override_skypilot_config(client,
                                                      from_loopback=False):
            assert kubernetes_utils.get_namespace('ctx1') == 'kubeconfig-ns'


@pytest.mark.parametrize(
    'client', [_global('ns-b'), _per_context('ctx1', 'ns-b')])
def test_a_trusted_local_request_keeps_its_namespace(server_config, client):
    with skypilot_config.override_skypilot_config(client, from_loopback=True):
        assert kubernetes_utils.get_namespace('ctx1') == 'ns-b'


def test_only_the_namespace_is_dropped_and_an_equal_one_is_silent(
        server_config):
    client = _global('server-ns')
    client['kubernetes']['provision_timeout'] = 99
    with mock.patch.object(skypilot_config.logger, 'warning') as warning:
        with skypilot_config.override_skypilot_config(client,
                                                      from_loopback=False):
            assert kubernetes_utils.get_namespace('ctx1') == 'server-ns'
            assert skypilot_config.get_nested(
                ('kubernetes', 'provision_timeout'), None) == 99
    warning.assert_not_called()


@pytest.mark.parametrize('ssh', [{
    'namespace': 'ns-b'
}, {
    'context_configs': {
        'pool1': {
            'namespace': 'ns-b'
        }
    }
}])
def test_ssh_takes_no_namespace_at_all(server_config, ssh):
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='namespace'):
        with skypilot_config.override_skypilot_config({'ssh': ssh},
                                                      from_loopback=False):
            pass


@pytest.mark.parametrize(
    'overrides',
    [_global('ns-b'), _per_context('ctx1', 'ns-b')])
def test_a_task_cannot_carry_a_namespace(server_config, monkeypatch, overrides):
    """A task's `config:` is merged without filtering; the schema refuses it."""
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')
    with pytest.raises(ValueError, match='config override'):
        sky.Resources.from_yaml_config({
            'infra': 'k8s',
            '_cluster_config_overrides': overrides
        })


class _NamespacePolicy(admin_policy.AdminPolicy):

    @classmethod
    def validate_and_mutate(cls, user_request):
        config = user_request.skypilot_config
        config.set_nested(('kubernetes', 'namespace'), 'policy-ns')
        return admin_policy.MutatedUserRequest(user_request.task, config)


def test_a_server_policys_namespace_still_applies(server_config, monkeypatch):
    server_config('admin_policy: some.Policy\n')
    monkeypatch.setattr(admin_policy_utils, '_get_policy_impl',
                        lambda *a, **k: _NamespacePolicy())
    with skypilot_config.override_skypilot_config(_global('ns-b'),
                                                  from_loopback=False):
        with admin_policy_utils.apply_and_use_config_in_current_request(
                sky.Task(run='echo hi'),
                request_name=request_names.AdminPolicyRequestName.CLUSTER_LAUNCH
        ):
            assert kubernetes_utils.get_namespace('ctx1') == 'policy-ns'


# --- a volume's config.namespace --------------------------------------------


@pytest.fixture
def as_user(monkeypatch):
    """Runs as a user of the API server; only `admin-id` is an admin."""
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')
    monkeypatch.delenv(constants.OVERRIDE_CONSOLIDATION_MODE, raising=False)
    monkeypatch.delenv(constants.IS_SKYPILOT_SERVE_CONTROLLER, raising=False)
    monkeypatch.setattr(
        permission.permission_service, 'get_user_roles',
        lambda user_id: ['admin'] if user_id == 'admin-id' else ['user'])

    def switch(user):
        monkeypatch.setattr('sky.utils.common_utils.get_current_user',
                            lambda: user)

    switch(_ALICE)
    return switch


@pytest.fixture
def created(monkeypatch):
    """The VolumeConfigs that reach the cloud; the cloud side is stubbed."""
    configs = []

    def apply_volume(cloud, config):
        configs.append(config)
        return config

    monkeypatch.setattr(global_user_state, 'get_volume_by_name',
                        lambda name: None)
    monkeypatch.setattr(global_user_state, 'add_volume', mock.MagicMock())
    monkeypatch.setattr(core.filelock, 'FileLock',
                        lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(core, 'check_volume_infra_allowed', mock.MagicMock())
    monkeypatch.setattr(core, '_check_duplicate_backend_resource',
                        mock.MagicMock())
    monkeypatch.setattr(provision, 'apply_volume', apply_volume)
    monkeypatch.setattr(provision, 'get_all_volumes_state',
                        lambda cloud, configs: ({}, {}, set()))
    monkeypatch.setattr(clouds.Kubernetes, 'validate_region_zone',
                        lambda self, region, zone: (region, zone))
    return configs


def _apply(config, region='ctx1', **kwargs):
    core.volume_apply(name='vol',
                      volume_type='k8s-pvc',
                      cloud='kubernetes',
                      region=region,
                      zone=None,
                      size='1',
                      config=config,
                      **kwargs)


@pytest.mark.parametrize('use_existing', [False, True])
@pytest.mark.parametrize('workspace, namespace', [
    ('default', 'ns-b'),
    ('default', 'pinned-ns'),
    ('default', 'kubeconfig-ns'),
    ('default', ''),
    ('pinned', 'ns-b'),
    ('pinned', 'server-ns'),
])
def test_a_non_admin_cannot_name_another_namespace(server_config, as_user,
                                                   created, workspace,
                                                   namespace, use_existing):
    with skypilot_config.local_active_workspace_ctx(workspace):
        with pytest.raises(exceptions.PermissionDeniedError,
                           match='config.namespace'):
            _apply({'namespace': namespace}, use_existing=use_existing)
    assert not created


@pytest.mark.parametrize('workspace, config', [
    ('default', {}),
    ('default', {
        'namespace': None
    }),
    ('default', {
        'namespace': 'server-ns'
    }),
    ('pinned', {
        'namespace': 'pinned-ns'
    }),
])
def test_a_non_admin_may_name_the_namespace_the_server_resolves(
        server_config, as_user, created, workspace, config):
    with skypilot_config.local_active_workspace_ctx(workspace):
        _apply(config)
    assert len(created) == 1


def test_an_admin_may_name_any_namespace(server_config, as_user, created):
    as_user(_ADMIN)
    _apply({'namespace': 'ns-b'})
    assert created[0].config['namespace'] == 'ns-b'


def test_an_ephemeral_volume_follows_its_cluster(server_config, as_user,
                                                 created):
    _apply({'namespace': 'old-cluster-ns'}, is_ephemeral=True)
    assert created[0].config['namespace'] == 'old-cluster-ns'


def test_without_a_context_the_checked_one_is_used(server_config, as_user,
                                                   created, monkeypatch):
    """Checked on ctx1 but created on ctx2 would be a way around the check."""
    monkeypatch.setattr(kubernetes_utils,
                        'get_current_kube_config_context_name',
                        lambda: 'ctx-not-allowed')
    monkeypatch.setattr(clouds.Kubernetes, 'existing_allowed_contexts',
                        classmethod(lambda cls, silent=False: ['ctx2']))
    with pytest.raises(exceptions.PermissionDeniedError, match='ctx2'):
        _apply({'namespace': 'server-ns'}, region=None)
    _apply({'namespace': 'server-ctx2-ns'}, region=None)
    assert [c.region for c in created] == ['ctx2']


def test_only_kubernetes_volumes_are_checked(server_config, as_user):
    assert core.check_volume_namespace_allowed(
        'runpod', 'CA-MTL-1', {'namespace': 'ns-b'}) == 'CA-MTL-1'


@pytest.mark.parametrize('user, workspace, namespace, exists, status', [
    (_ALICE, 'default', 'ns-b', False, 400),
    (_ALICE, 'default', 'server-ns', False, 200),
    (_ALICE, 'default', 'ns-b', True, 200),
    (_ALICE, 'pinned', 'server-ns', False, 400),
    (_ALICE, 'pinned', 'pinned-ns', False, 200),
    (_ADMIN, 'default', 'ns-b', False, 200),
])
def test_validate_agrees_with_apply(server_config, as_user, created,
                                    monkeypatch, user, workspace, namespace,
                                    exists, status):
    """Re-applying an existing volume is a no-op, so both accept it."""
    as_user(user)
    monkeypatch.setattr(executor, 'stamp_request_body', mock.MagicMock())
    monkeypatch.setattr(
        executor, 'override_request_env_and_config',
        lambda *a, **k: skypilot_config.local_active_workspace_ctx(workspace))
    monkeypatch.setattr(global_user_state, 'get_volume_by_name',
                        lambda name: {'name': name} if exists else None)
    app = fastapi.FastAPI()
    app.include_router(server.router, prefix='/volumes')
    with mock.patch.object(fastapi.Request, 'state') as state:
        state.request_id = 'request-id'
        state.auth_user = user
        response = TestClient(app).post('/volumes/validate',
                                        json={
                                            'name': 'vol',
                                            'volume_type': 'k8s-pvc',
                                            'infra': 'k8s/ctx1',
                                            'size': '1Gi',
                                            'config': {
                                                'namespace': namespace
                                            },
                                        })
    assert response.status_code == status, response.text
    refused = contextlib.nullcontext()
    if status == 400:
        assert 'config.namespace' in response.text
        refused = pytest.raises(exceptions.PermissionDeniedError,
                                match='config.namespace')
    with skypilot_config.local_active_workspace_ctx(workspace), refused:
        _apply({'namespace': namespace})
    assert len(created) == (status == 200 and not exists)
