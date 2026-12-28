"""A non-admin's config cannot upload the API server's cloud credentials
where the server's own `<cloud>.remote_identity` does not.

Drives the real config layers (server file, client override, task override,
admin policy output). Each refusal is paired with an accepted arm that
differs in one thing, so a test cannot pass by refusing everything.
"""
from unittest import mock

import pytest

from sky import clouds
from sky import exceptions
from sky import resources
from sky import skypilot_config
from sky.backends import backend_utils
from sky.provision.modal import modal_utils
from sky.serve.server import impl as serve_impl
from sky.skylet import constants
from sky.users import permission
from sky.utils import common_utils
from sky.utils import yaml_utils

_LC = 'LOCAL_CREDENTIALS'
_SA = 'SERVICE_ACCOUNT'
_NO_UPLOAD = 'NO_UPLOAD'
_CTX = 'test-context'


def _ri(cloud, identity):
    return {cloud: {'remote_identity': identity}}


@pytest.fixture
def server_config(tmp_path, monkeypatch):
    """Loads `config` as the server's own config for the test."""

    def load(config):
        path = tmp_path / 'config.yaml'
        path.write_text(yaml_utils.dump_yaml_str(config))
        monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                           raising=False)
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', str(path))
        monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                            str(tmp_path / 'nonexistent.yaml'))
        monkeypatch.setattr(skypilot_config, '_global_config_context',
                            skypilot_config.ConfigContext())
        skypilot_config.reload_config()

    yield load
    monkeypatch.undo()
    skypilot_config.reload_config()


@pytest.fixture
def caller(monkeypatch):
    """Sets whether the user behind the request is an admin, on the server."""

    def set_admin(is_admin):
        monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, '1')
        monkeypatch.delenv(constants.OVERRIDE_CONSOLIDATION_MODE, raising=False)
        monkeypatch.delenv(constants.IS_SKYPILOT_SERVE_CONTROLLER,
                           raising=False)
        monkeypatch.setattr(common_utils, 'get_current_user',
                            lambda: mock.MagicMock(id='u'))
        monkeypatch.setattr(permission, 'is_admin', lambda user_id: is_admin)

    return set_admin


def _policy(changes):
    """The admin policy's output: the current config with `changes`."""
    config = skypilot_config.to_dict()
    for cloud, values in changes.items():
        config.setdefault(cloud, {}).update(values)
    return skypilot_config.replace_skypilot_config(config)


class _CredentialsChosen(Exception):
    pass


def _launch(cloud,
            region,
            client_config=None,
            task_config=None,
            policy=None,
            workspace=None,
            launched_by_controller=False):
    """Runs write_cluster_config up to the credential upload; returns the
    clouds whose credentials stay on the server."""
    to_provision = mock.MagicMock()
    to_provision.cloud = cloud
    to_provision.kubernetes_identity = None
    to_provision.region = region
    to_provision.cluster_config_overrides = task_config or {}
    to_provision.make_deploy_variables.return_value = {}
    excluded = []

    def capture(excluded_clouds):
        excluded.append(excluded_clouds)
        raise _CredentialsChosen()

    def run():
        with pytest.raises(_CredentialsChosen):
            backend_utils.write_cluster_config(
                to_provision=to_provision,
                num_nodes=1,
                cluster_config_template='aws-ray.yml.j2',
                cluster_name='c-1',
                local_wheel_path=mock.MagicMock(),
                wheel_hash='h',
                region=clouds.Region(name=region),
                zones=None,
                dryrun=True,
                launched_by_controller=launched_by_controller)

    with mock.patch('sky.check.get_cloud_credential_file_mounts',
                    side_effect=capture), \
            skypilot_config.local_active_workspace_ctx(
                workspace or constants.SKYPILOT_DEFAULT_WORKSPACE), \
            skypilot_config.override_skypilot_config(client_config):
        if policy is None:
            run()
        else:
            with _policy(policy):
                run()
    return excluded[0]


def _uploads(cloud, excluded):
    return not clouds.cloud_in_iterable(cloud, excluded)


_ON_GCP = dict(cloud=clouds.GCP(), region='us-central1')


class TestLaunch:

    @pytest.mark.parametrize('identity,uploads', [(_LC, True),
                                                  ('no_upload', False)])
    def test_hotaisle_remote_identity(self, server_config, caller, monkeypatch,
                                      tmp_path, identity, uploads):
        monkeypatch.setenv('HOME', str(tmp_path))
        for key in ('HOTAISLE_API_TOKEN', 'HOTAISLE_TEAM', 'HOTAISLE_ENDPOINT'):
            monkeypatch.delenv(key, raising=False)
        token = tmp_path / '.hotaisle' / 'token'
        token.parent.mkdir()
        token.write_text('test-token')
        server_config(_ri('hotaisle', identity))
        caller(False)
        cloud = clouds.HotAisle()
        assert _uploads(cloud, _launch(cloud, 'global')) is uploads
        assert _uploads(cloud, _launch(**_ON_GCP)) is uploads
        res = resources.Resources(cloud=cloud)
        for feature in (clouds.CloudImplementationFeatures.AUTOSTOP,
                        clouds.CloudImplementationFeatures.AUTODOWN):
            if uploads:
                cloud.check_features_are_supported(res, {feature})
            else:
                with pytest.raises(exceptions.NotSupportedError,
                                   match='head node'):
                    cloud.check_features_are_supported(res, {feature})

    def test_another_clouds_no_upload_holds(self, server_config, caller):
        server_config(_ri('aws', _NO_UPLOAD))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs,
                           match=r'for AWS .*`aws.remote_identity`'):
            _launch(**_ON_GCP, client_config=_ri('aws', _LC))
        assert not _uploads(clouds.AWS(), _launch(**_ON_GCP))

    def test_an_admin_can_undo_it(self, server_config, caller):
        server_config(_ri('aws', _NO_UPLOAD))
        caller(True)
        assert _uploads(clouds.AWS(),
                        _launch(**_ON_GCP, client_config=_ri('aws', _LC)))

    @pytest.mark.parametrize('controller_env', [
        constants.IS_SKYPILOT_SERVE_CONTROLLER,
        constants.OVERRIDE_CONSOLIDATION_MODE
    ])
    def test_a_controllers_own_server_is_not_checked(self, server_config,
                                                     caller, monkeypatch,
                                                     controller_env):
        # A dedicated controller's server: the job was checked at submit.
        # A consolidated controller's launches reach the main server instead,
        # where their job's config reads as the server's (see test_executor).
        server_config(_ri('aws', _NO_UPLOAD))
        caller(False)
        monkeypatch.setenv(controller_env, 'false')
        assert _uploads(clouds.AWS(),
                        _launch(**_ON_GCP, client_config=_ri('aws', _LC)))

    def test_the_launch_clouds_identity_holds(self, server_config, caller):
        server_config(_ri('gcp', _SA))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for GCP'):
            _launch(**_ON_GCP, client_config=_ri('gcp', _LC))
        assert not _uploads(clouds.GCP(), _launch(**_ON_GCP))

    def test_a_non_admin_may_tighten(self, server_config, caller):
        server_config({})
        caller(False)
        assert _uploads(clouds.GCP(), _launch(**_ON_GCP))
        assert not _uploads(
            clouds.GCP(),
            _launch(**_ON_GCP, client_config=_ri('gcp', _NO_UPLOAD)))

    def test_a_task_override_cannot_loosen(self, server_config, caller):
        server_config(_ri('azure', _SA))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for Azure'):
            _launch(cloud=clouds.Azure(),
                    region='eastus',
                    task_config=_ri('azure', _LC))
        assert not _uploads(clouds.Azure(),
                            _launch(cloud=clouds.Azure(), region='eastus'))

    def test_a_controllers_launch_is_not_checked(self, server_config, caller):
        # Checked when its job or service was submitted, not again here.
        server_config(_ri('azure', _SA))
        caller(False)
        assert _uploads(
            clouds.Azure(),
            _launch(cloud=clouds.Azure(),
                    region='eastus',
                    task_config=_ri('azure', _LC),
                    launched_by_controller=True))

    def test_the_shared_kubeconfig_is_not_loosened_by_one_of_two(
            self, server_config, caller):
        # SSH's default uploads the kubeconfig anyway.
        server_config(_ri('kubernetes', _NO_UPLOAD))
        caller(False)
        excluded = _launch(**_ON_GCP, client_config=_ri('kubernetes', _LC))
        assert clouds.Kubernetes.uploads_kubeconfig(excluded)

    def test_an_option_in_lower_case_counts(self, server_config, caller):
        server_config(_ri('aws', 'no_upload'))
        caller(False)
        assert not _uploads(clouds.AWS(), _launch(**_ON_GCP))
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _launch(**_ON_GCP, client_config=_ri('aws', 'local_credentials'))

    @pytest.mark.parametrize('client_config',
                             [None, {
                                 'aws': {
                                     'labels': {
                                         'team': 'a'
                                     }
                                 }
                             }],
                             ids=['no-client-config', 'client-config'])
    def test_admin_policy_output_is_not_the_servers(self, server_config, caller,
                                                    client_config):
        server_config(_ri('aws', _NO_UPLOAD))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _launch(**_ON_GCP,
                    client_config=client_config,
                    policy=_ri('aws', _LC))
        caller(True)
        assert _uploads(
            clouds.AWS(),
            _launch(**_ON_GCP,
                    client_config=client_config,
                    policy=_ri('aws', _LC)))

    def test_the_returned_identity_is_canonical(self, server_config):
        server_config({})
        with skypilot_config.override_skypilot_config(
                _ri('aws', 'local_credentials')):
            identity, excluded = backend_utils._credential_upload_identity(  # pylint: disable=protected-access
                clouds.AWS(),
                clouds.Region(name='us-east-1'),
                'c-1',
                mock.MagicMock(cluster_config_overrides={}),
                server_only=False)
        assert identity == _LC
        assert _uploads(clouds.AWS(), excluded)

    _WORKSPACES = {
        'aws': {
            'remote_identity': _NO_UPLOAD
        },
        'workspaces': {
            'ws-a': {
                'aws': {
                    'remote_identity': _NO_UPLOAD
                }
            },
            'ws-b': {
                'aws': {
                    'remote_identity': _LC
                }
            },
        },
    }

    def test_a_workspace_value_is_the_servers(self, server_config, caller):
        server_config(self._WORKSPACES)
        caller(False)
        # The workspace's NO_UPLOAD beats the client's top-level value.
        assert not _uploads(
            clouds.AWS(),
            _launch(**_ON_GCP, client_config=_ri('aws', _LC), workspace='ws-a'))
        # And its LOCAL_CREDENTIALS is the admin's choice, not a loosening.
        assert _uploads(clouds.AWS(), _launch(**_ON_GCP, workspace='ws-b'))


class TestServerConfigPin:

    @pytest.mark.parametrize('replace', [
        skypilot_config.replace_skypilot_config,
        skypilot_config.replace_skypilot_config_in_process
    ],
                             ids=['replace', 'in-process'])
    def test_a_replaced_config_is_not_the_servers(self, server_config, replace):
        server_config(_ri('aws', _NO_UPLOAD))
        ctx = skypilot_config._get_config_context()  # pylint: disable=protected-access
        original = ctx.config
        replaced = skypilot_config.to_dict()
        replaced['aws']['remote_identity'] = _LC
        with replace(replaced):
            assert ctx.server_config is original
            with replace({**replaced, 'allowed_clouds': ['aws']}):
                assert ctx.server_config is original
            assert skypilot_config.get_server_workspace_region_config(
                cloud='aws', keys=('remote_identity',)) == _NO_UPLOAD
            with skypilot_config.override_skypilot_config(_ri('gcp', _SA)):
                assert ctx.server_config is original
        assert ctx.server_config is None
        with pytest.raises(ValueError):
            with replace(replaced):
                raise ValueError()
        assert ctx.server_config is None


def _task(cloud=None, task_config=None):
    resources = mock.MagicMock()
    resources.cloud = cloud
    resources.region = None
    resources.kubernetes_identity = None
    resources.cluster_config_overrides = task_config or {}
    task = mock.MagicMock()
    task.resources = [resources]
    return task


def _submit(task, client_config=None, policy=None, any_cloud=False):
    with mock.patch.object(clouds.Kubernetes,
                           'existing_allowed_contexts',
                           return_value=[_CTX]), \
            mock.patch.object(clouds.SSH, 'existing_allowed_contexts',
                              return_value=[]), \
            skypilot_config.override_skypilot_config(client_config):
        config = None
        if policy is not None:
            config = skypilot_config.to_dict()
            for cloud, values in policy.items():
                config.setdefault(cloud, {}).update(values)
        backend_utils.check_request_keeps_server_credentials(
            [task], config, any_cloud=any_cloud)


class TestSubmit:
    """jobs launch / serve up: the controller cannot tell the layers apart,
    so the request is checked when it is submitted."""

    @pytest.mark.parametrize('is_admin', [False, True])
    def test_another_clouds_no_upload_holds(self, server_config, caller,
                                            is_admin):
        server_config(_ri('aws', _NO_UPLOAD))
        caller(is_admin)
        _submit(_task(clouds.GCP()))
        if is_admin:
            _submit(_task(clouds.GCP()), client_config=_ri('aws', _LC))
        else:
            with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
                _submit(_task(clouds.GCP()), client_config=_ri('aws', _LC))

    def test_a_task_override_on_the_launch_cloud(self, server_config, caller):
        server_config(_ri('azure', _SA))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for Azure'):
            _submit(_task(clouds.Azure(), _ri('azure', _LC)))
        # Pinned elsewhere, Azure is not the launch cloud.
        _submit(_task(clouds.GCP(), _ri('azure', _LC)))

    def test_modal_counts_as_an_aws_cluster(self, server_config, caller):
        # Its S3 mounts copy the AWS credentials into a Modal Secret, which a
        # dedicated controller would allow.
        server_config(_ri('aws', _SA))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _submit(_task(clouds.Modal()), client_config=_ri('aws', _LC))
        _submit(_task(clouds.GCP()), client_config=_ri('aws', _LC))

    def test_a_service_is_checked_for_every_cloud(self, server_config, caller):
        # An update can move it to AWS, but keeps the config sent at `up`.
        server_config(_ri('aws', _SA))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _submit(_task(clouds.GCP()),
                    client_config=_ri('aws', _LC),
                    any_cloud=True)
        # The task's own overrides travel with its cloud, and are re-checked.
        _submit(_task(clouds.GCP(), _ri('aws', _LC)), any_cloud=True)
        # It cannot move to a cloud the server does not allow.
        server_config({**_ri('aws', _SA), 'allowed_clouds': ['gcp']})
        _submit(_task(clouds.GCP()),
                client_config=_ri('aws', _LC),
                any_cloud=True)
        # Moved to Modal, its S3 mounts would get the AWS credentials.
        server_config({**_ri('aws', _SA), 'allowed_clouds': ['gcp', 'modal']})
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _submit(_task(clouds.GCP()),
                    client_config=_ri('aws', _LC),
                    any_cloud=True)
        # A job cannot move, so its pinned cloud is all that counts.
        _submit(_task(clouds.GCP()), client_config=_ri('aws', _LC))

    @pytest.mark.parametrize('allowed_clouds', [None, ['aws', 'gcp', 'modal']])
    # `serve up` checks the admin policy's output, a config of its own.
    @pytest.mark.parametrize('policy', [None, {}])
    def test_a_service_cannot_move_to_a_disabled_cloud(self, server_config,
                                                       caller, allowed_clouds,
                                                       policy):
        caller(False)
        config = {
            **_ri('aws', _SA),
            'active_workspace': 'ws-a',
            'workspaces': {
                'ws-a': {
                    'aws': {
                        'disabled': True
                    }
                }
            },
        }
        if allowed_clouds is not None:
            config['allowed_clouds'] = allowed_clouds
        # Modal is still on, and its S3 mounts would get the AWS credentials.
        server_config(config)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _submit(_task(clouds.GCP()),
                    client_config=_ri('aws', _LC),
                    policy=policy,
                    any_cloud=True)
        config['workspaces']['ws-a']['modal'] = {'disabled': True}
        server_config(config)
        _submit(_task(clouds.GCP()),
                client_config=_ri('aws', _LC),
                policy=policy,
                any_cloud=True)

    def test_a_task_override_of_no_upload_is_not_refused(
            self, server_config, caller):
        # Launch keeps a plain NO_UPLOAD whatever the task says.
        server_config(_ri('azure', _NO_UPLOAD))
        caller(False)
        _submit(_task(clouds.Azure(), _ri('azure', _LC)))

    def test_a_cluster_name_list_may_fall_back(self, server_config, caller):
        server_config(_ri('aws', [{'*': 'role-a'}]))
        caller(False)
        # An unmatched cluster name gets the default, LOCAL_CREDENTIALS.
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _submit(_task(), client_config=_ri('aws', [{'dev-*': 'role-b'}]))
        _submit(_task(),
                client_config=_ri('aws', [{
                    'dev-*': 'role-b'
                }, {
                    '*': 'role-a'
                }]))

    def test_a_non_admin_may_tighten(self, server_config, caller):
        server_config({})
        caller(False)
        _submit(_task(), client_config=_ri('gcp', _NO_UPLOAD))

    def test_admin_policy_output_is_checked(self, server_config, caller):
        server_config(_ri('aws', _NO_UPLOAD))
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='for AWS'):
            _submit(_task(clouds.GCP()), policy=_ri('aws', _LC))
        _submit(_task(clouds.GCP()), policy={'aws': {'labels': {'team': 'a'}}})

    def test_admin_policy_output_is_checked_for_the_kubeconfig(
            self, server_config, caller):
        server_config({
            **_ri('kubernetes', _NO_UPLOAD),
            **_ri('ssh', _NO_UPLOAD)
        })
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='kubeconfig'):
            _submit(_task(clouds.GCP()), policy=_ri('kubernetes', _LC))
        _submit(_task(clouds.GCP()))

    @pytest.mark.parametrize('config', [
        _ri('aws', [{
            'sky-serve-controller-*': 'role-x'
        }, {
            'my-cluster': 'role-y'
        }]),
        _ri('gcp', _SA),
        {
            **_ri('aws', 'role-a'),
            **_ri('azure', _SA),
            **_ri('gcp', _NO_UPLOAD),
            **_ri('nebius', _SA),
        },
    ],
                             ids=['aws-list', 'gcp-sa', 'several'])
    def test_the_servers_own_config_is_not_refused(self, server_config, caller,
                                                   config):
        server_config(config)
        caller(False)
        _submit(_task())

    def test_kubernetes_in_lower_case(self, server_config, caller):
        server_config({})
        caller(False)
        with pytest.raises(exceptions.InvalidCloudConfigs, match='kubeconfig'):
            _submit(_task(),
                    client_config=_ri('kubernetes', 'local_credentials'))

    def test_the_servers_lower_case_no_upload_holds(self, server_config,
                                                    caller):
        server_config({
            **_ri('kubernetes', 'no_upload'),
            **_ri('ssh', 'no_upload')
        })
        caller(False)
        # SSH's NO_UPLOAD is the one that keeps the shared kubeconfig off.
        with pytest.raises(exceptions.InvalidCloudConfigs, match='kubeconfig'):
            _submit(_task(clouds.AWS()), client_config=_ri('ssh', _SA))
        _submit(_task(clouds.AWS()))


def test_serve_up_checks_the_policy_output():
    """``_up`` passes the policy's output, not only the request's config."""
    dag = mock.Mock(tasks=['first', 'second'])
    mutated = {'aws': {'remote_identity': 'LOCAL_CREDENTIALS'}}

    class _Checked(Exception):
        pass

    with mock.patch.object(serve_impl.backend_utils,
                           'check_request_keeps_server_credentials',
                           side_effect=_Checked) as check:
        with pytest.raises(_Checked):
            serve_impl._up(dag, mutated, 'svc', False, None)  # pylint: disable=protected-access
    check.assert_called_once_with(['first'], mutated, any_cloud=True)


class TestModalS3Mount:
    """An S3 mount on Modal copies the API server's AWS keys into a Secret."""

    @pytest.fixture(autouse=True)
    def _has_credentials(self, monkeypatch):
        monkeypatch.setattr(modal_utils, '_has_aws_credentials', lambda: True)

    def _mount(self, client_config=None, workspace=None):
        with skypilot_config.local_active_workspace_ctx(
                workspace or constants.SKYPILOT_DEFAULT_WORKSPACE), \
                skypilot_config.override_skypilot_config(client_config):
            modal_utils._check_bucket_mount_credentials('S3')  # pylint: disable=protected-access

    def test_a_non_admin_cannot_loosen(self, server_config, caller):
        server_config(_ri('aws', _SA))
        caller(False)
        with pytest.raises(exceptions.ResourcesUnavailableError,
                           match='must not be copied'):
            self._mount(client_config=_ri('aws', _LC))

    def test_an_admin_can(self, server_config, caller):
        server_config(_ri('aws', _SA))
        caller(True)
        self._mount(client_config=_ri('aws', _LC))

    def test_the_default_allows_it(self, server_config, caller):
        server_config({})
        caller(False)
        self._mount()
        with pytest.raises(exceptions.ResourcesUnavailableError):
            self._mount(client_config=_ri('aws', _NO_UPLOAD))

    def test_the_workspace_value_counts(self, server_config, caller):
        server_config(TestLaunch._WORKSPACES)  # pylint: disable=protected-access
        caller(False)
        self._mount(workspace='ws-b')
        with pytest.raises(exceptions.ResourcesUnavailableError):
            self._mount(client_config=_ri('aws', _LC), workspace='ws-a')
