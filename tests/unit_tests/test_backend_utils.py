import contextlib
import os
import pathlib
from unittest import mock

import pytest

from sky import backends
from sky import check as sky_check
from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import skypilot_config
from sky.backends import backend_utils
from sky.exceptions import ClusterNotUpError
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.resources import Resources
from sky.skylet import constants
from sky.utils import common
from sky.utils import common_utils
from sky.utils import status_lib
from sky.utils import yaml_utils
from sky.utils.db import db_utils


@pytest.fixture(autouse=True)
def _restore_environ():
    """Some tests point ENV_VAR_SKYPILOT_CONFIG at a test YAML; without this
    it leaks into later tests in the same worker."""
    with mock.patch.dict(os.environ):
        yield


# Set env var to test config file.
@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
@mock.patch('sky.catalog.instance_type_exists', return_value=True)
@mock.patch('sky.catalog.get_accelerators_from_instance_type',
            return_value={'fake-acc': 2})
@mock.patch('sky.catalog.get_image_id_from_tag', return_value='fake-image')
@mock.patch.object(clouds.aws, 'DEFAULT_SECURITY_GROUP_NAME', 'fake-default-sg')
@mock.patch('sky.check.get_cloud_credential_file_mounts',
            return_value='~/.aws/credentials')
@mock.patch('sky.catalog.get_arch_from_instance_type', return_value='fake-arch')
@mock.patch('sky.backends.backend_utils._get_yaml_path_from_cluster_name',
            return_value='/tmp/fake/path')
@mock.patch('sky.backends.backend_utils._deterministic_cluster_yaml_hash',
            return_value='fake-hash')
@mock.patch('sky.utils.common_utils.fill_template')
def test_write_cluster_config_w_remote_identity(mock_fill_template,
                                                *mocks) -> None:
    os.environ[
        skypilot_config.
        ENV_VAR_SKYPILOT_CONFIG] = './tests/test_yamls/test_aws_config.yaml'
    skypilot_config.reload_config()

    cloud = clouds.AWS()

    region = clouds.Region(name='fake-region')
    zones = [clouds.Zone(name='fake-zone')]
    resource = Resources(cloud=cloud, instance_type='fake-type: 3')

    cluster_config_template = 'aws-ray.yml.j2'

    # test default
    backend_utils.write_cluster_config(
        to_provision=resource,
        num_nodes=2,
        cluster_config_template=cluster_config_template,
        cluster_name="display",
        local_wheel_path=pathlib.Path('/tmp/fake'),
        wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
        region=region,
        zones=zones,
        dryrun=True,
        keep_launch_fields_in_existing_config=True)

    expected_subset = {
        'instance_type': 'fake-type: 3',
        'custom_resources': '{"fake-acc":2}',
        'region': 'fake-region',
        'zones': 'fake-zone',
        'image_id': 'fake-image',
        'security_group': 'fake-default-sg',
        'security_group_managed_by_skypilot': 'true',
        'vpc_name': 'fake-vpc',
        'remote_identity': 'LOCAL_CREDENTIALS',  # remote identity
        'sky_local_path': '/tmp/fake',
        'sky_wheel_hash': 'b1bd84059bc0342f7843fcbe04ab563e',
    }

    mock_fill_template.assert_called_once()
    assert mock_fill_template.call_args[0][
        0] == cluster_config_template, "config template incorrect"
    assert mock_fill_template.call_args[0][1].items() >= expected_subset.items(
    ), "config fill values incorrect"

    # test using cluster matches regex, top
    mock_fill_template.reset_mock()
    expected_subset.update({
        'security_group': 'fake-1-sg',
        'security_group_managed_by_skypilot': 'false',
        'remote_identity': 'fake1-skypilot-role'
    })
    backend_utils.write_cluster_config(
        to_provision=resource,
        num_nodes=2,
        cluster_config_template=cluster_config_template,
        cluster_name="sky-serve-fake1-1234",
        local_wheel_path=pathlib.Path('/tmp/fake'),
        wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
        region=region,
        zones=zones,
        dryrun=True,
        keep_launch_fields_in_existing_config=True)

    mock_fill_template.assert_called_once()
    assert (mock_fill_template.call_args[0][0] == cluster_config_template,
            "config template incorrect")
    assert (mock_fill_template.call_args[0][1].items() >=
            expected_subset.items(), "config fill values incorrect")

    # test using cluster matches regex, middle
    mock_fill_template.reset_mock()
    expected_subset.update({
        'security_group': 'fake-2-sg',
        'security_group_managed_by_skypilot': 'false',
        'remote_identity': 'fake2-skypilot-role'
    })
    backend_utils.write_cluster_config(
        to_provision=resource,
        num_nodes=2,
        cluster_config_template=cluster_config_template,
        cluster_name="sky-serve-fake2-1234",
        local_wheel_path=pathlib.Path('/tmp/fake'),
        wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
        region=region,
        zones=zones,
        dryrun=True,
        keep_launch_fields_in_existing_config=True)

    mock_fill_template.assert_called_once()
    assert (mock_fill_template.call_args[0][0] == cluster_config_template,
            "config template incorrect")
    assert (mock_fill_template.call_args[0][1].items() >=
            expected_subset.items(), "config fill values incorrect")


@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
@mock.patch('sky.catalog.instance_type_exists', return_value=True)
@mock.patch('sky.catalog.get_accelerators_from_instance_type',
            return_value={'fake-acc': 2})
@mock.patch('sky.catalog.get_image_id_from_tag', return_value='fake-image')
@mock.patch('sky.catalog.get_arch_from_instance_type', return_value='fake-arch')
@mock.patch('sky.backends.backend_utils._get_yaml_path_from_cluster_name',
            return_value='/tmp/fake/path')
@mock.patch('sky.utils.common_utils.fill_template')
def test_write_cluster_config_w_post_provision_runcmd_aws(
        mock_fill_template, *mocks):
    os.environ[
        skypilot_config.
        ENV_VAR_SKYPILOT_CONFIG] = './tests/test_yamls/test_aws_config_runcmd.yaml'
    skypilot_config.reload_config()

    cloud = clouds.AWS()
    region = clouds.Region(name='fake-region')
    zones = [clouds.Zone(name='fake-zone')]
    resource = Resources(cloud=cloud, instance_type='fake-type: 3')
    cluster_config_template = 'aws-ray.yml.j2'

    backend_utils.write_cluster_config(
        to_provision=resource,
        num_nodes=2,
        cluster_config_template=cluster_config_template,
        cluster_name="display",
        local_wheel_path=pathlib.Path('/tmp/fake'),
        wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
        region=region,
        zones=zones,
        dryrun=True,
        keep_launch_fields_in_existing_config=True)

    expected_runcmd = [
        'echo "hello world!"',
        ['ls', '-l', '/'],
    ]
    mock_fill_template.assert_called_once()
    assert mock_fill_template.call_args[0][
        0] == cluster_config_template, "config template incorrect"
    assert mock_fill_template.call_args[0][1][
        'runcmd'] == expected_runcmd, "runcmd not passed correctly"
    # VM clouds create the default user Python environment.
    assert (constants.SKY_USER_ENV_CREATION_COMMANDS
            in mock_fill_template.call_args[0][1]['uv_installation_commands'])


@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
@mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
            return_value=[])
@mock.patch('sky.utils.common_utils.fill_template',
            wraps=common_utils.fill_template)
def test_write_cluster_config_w_post_provision_runcmd_kubernetes(
        mock_fill_template, *mocks):
    os.environ[
        skypilot_config.
        ENV_VAR_SKYPILOT_CONFIG] = './tests/test_yamls/test_k8s_config_runcmd.yaml'
    skypilot_config.reload_config()

    cloud = clouds.Kubernetes()
    region = clouds.Region(name='fake-context')
    resource = Resources(cloud=cloud, instance_type='4CPU--16GB')
    cluster_config_template = 'kubernetes-ray.yml.j2'
    backend_utils.write_cluster_config(
        to_provision=resource,
        num_nodes=2,
        cluster_config_template=cluster_config_template,
        cluster_name="display",
        local_wheel_path=pathlib.Path('/tmp/fake'),
        wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
        region=region,
        dryrun=True,
        keep_launch_fields_in_existing_config=True)
    expected_runcmd = ['echo "hello world!"']
    mock_fill_template.assert_called_once()
    assert mock_fill_template.call_args[0][
        0] == cluster_config_template, "config template incorrect"
    assert mock_fill_template.call_args[0][1][
        'runcmd'] == expected_runcmd, "runcmd not passed correctly"
    # Kubernetes images already ship the default user Python environment.
    assert (
        constants.SKY_USER_ENV_CREATION_COMMANDS
        not in mock_fill_template.call_args[0][1]['uv_installation_commands'])


@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
# No pod-config hooks, which could add their own tolerations: the test pins
# what core merges in.
@mock.patch.object(kubernetes_utils, '_POD_CONFIG_HOOKS', [])
@mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
            return_value=[])
@mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_keys',
            return_value=['skypilot.co/accelerator'])
@mock.patch('sky.provision.kubernetes.utils.get_spot_label',
            return_value=('cloud.google.com/gke-spot', 'true'))
@mock.patch('sky.utils.common_utils.fill_template',
            wraps=common_utils.fill_template)
def test_write_cluster_config_merges_pod_fields_kubernetes(
        mock_fill_template, *mocks):
    """Pod fields computed in Python reach the pod in the cluster YAML."""
    os.environ[
        skypilot_config.
        ENV_VAR_SKYPILOT_CONFIG] = './tests/test_yamls/test_k8s_config_runcmd.yaml'
    skypilot_config.reload_config()

    config_dict = backend_utils.write_cluster_config(
        to_provision=Resources(cloud=clouds.Kubernetes(),
                               instance_type='4CPU--16GB',
                               use_spot=True),
        num_nodes=1,
        cluster_config_template='kubernetes-ray.yml.j2',
        cluster_name="display",
        local_wheel_path=pathlib.Path('/tmp/fake'),
        wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
        region=clouds.Region(name='fake-context'),
        dryrun=True,
        keep_launch_fields_in_existing_config=True)

    pod_spec = yaml_utils.read_yaml(
        config_dict['ray']
    )['available_node_types']['ray_head_default']['node_config']['spec']
    # A CPU-only pod prefers nodes without accelerators.
    assert pod_spec['affinity'][
        'nodeAffinity'] == kubernetes_utils.get_node_affinity(
            None, None, ['skypilot.co/accelerator'])
    # A spot pod is pinned to spot nodes and tolerates their taint.
    assert pod_spec['nodeSelector'] == {'cloud.google.com/gke-spot': 'true'}
    assert pod_spec['tolerations'] == [
        kubernetes_utils.get_spot_toleration('cloud.google.com/gke-spot',
                                             'true')
    ]
    # They get there through the merge, not as a template variable.
    assert 'pod_fields' not in mock_fill_template.call_args[0][1]


def _use_config(tmp_path, cloud: str, config: str = '') -> None:
    """Allows only queue team-a in the default workspace, plus `config`."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        f'workspaces: {{default: {{{cloud}: {{quota: '
        f'{{allowed_queues: [team-a]}}}}}}}}\n{config}',
        encoding='utf-8')
    os.environ[skypilot_config.ENV_VAR_SKYPILOT_CONFIG] = str(config_path)
    skypilot_config.reload_config()


@pytest.mark.parametrize(
    'config,task_config,allowed',
    [
        # The queue can come from config the user sends with the request,
        ('kubernetes: {quota: {queue: team-b}}', None, False),
        ('kubernetes: {kueue: {local_queue_name: team-b}}', None, False),
        # or from a label the task sets on the pod.
        ('', {
            'kubernetes': {
                'custom_metadata': {
                    'labels': {
                        'kueue.x-k8s.io/queue-name': 'team-b'
                    }
                }
            }
        }, False),
        ('kubernetes: {quota: {queue: team-a}}', None, True),
        ('', None, True),
    ])
@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
@mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
            return_value=[])
def test_write_cluster_config_checks_final_queue_kubernetes(
        _, tmp_path, config, task_config, allowed):
    """The queue a pod ends up in must be allowed, however it was set."""
    _use_config(tmp_path, 'kubernetes', config)
    with (contextlib.nullcontext()
          if allowed else pytest.raises(exceptions.PermissionDeniedError,
                                        match="Queue 'team-b' is not allowed")):
        backend_utils.write_cluster_config(
            to_provision=Resources(cloud=clouds.Kubernetes(),
                                   instance_type='4CPU--16GB',
                                   _cluster_config_overrides=task_config),
            num_nodes=1,
            cluster_config_template='kubernetes-ray.yml.j2',
            cluster_name='display',
            local_wheel_path=pathlib.Path('/tmp/fake'),
            wheel_hash='b1bd84059bc0342f7843fcbe04ab563e',
            region=clouds.Region(name='fake-context'),
            dryrun=True,
            keep_launch_fields_in_existing_config=True)


@pytest.mark.parametrize('sbatch_options,allowed', [
    ({
        'qos': 'team-b'
    }, False),
    ({
        'q': 'team-b'
    }, False),
    ({
        'qos': 'team-a'
    }, True),
])
@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
def test_write_cluster_config_checks_final_queue_slurm(tmp_path, sbatch_options,
                                                       allowed):
    """The QoS a Slurm job ends up with must be allowed."""
    _use_config(tmp_path, 'slurm')
    resources = mock.MagicMock(cloud=clouds.Slurm())
    resources.make_deploy_variables.return_value = {
        'sbatch_options': sbatch_options
    }
    # Stop right after the check; the rest needs a real Slurm cluster.
    with mock.patch.object(
            skypilot_config,
            'get_effective_region_config',
            side_effect=StopIteration), pytest.raises(
                StopIteration if allowed else exceptions.PermissionDeniedError):
        backend_utils.write_cluster_config(
            to_provision=resources,
            num_nodes=1,
            cluster_config_template='slurm-ray.yml.j2',
            cluster_name='display',
            local_wheel_path=pathlib.Path('/tmp/fake'),
            wheel_hash='fake',
            region=clouds.Region(name='fake-cluster'),
            dryrun=True)


@mock.patch.object(skypilot_config, '_global_config_context',
                   skypilot_config.ConfigContext())
def test_aws_template_applies_labels_to_volume_tags() -> None:
    template_path = pathlib.Path('sky/templates/aws-ray.yml.j2')
    template = template_path.read_text(encoding='utf-8')

    expected_block = """        - ResourceType: volume
          Tags:
            - Key: skypilot-user
              Value: {{ user }}
            {%- for label_key, label_value in labels.items() %}
            - Key: {{ label_key }}
              Value: {{ label_value|tojson }}
            {%- endfor %}"""

    assert expected_block in template


def test_get_clusters_launch_refresh(monkeypatch):
    # verifies that `get_clusters` works when one cluster is launching
    # and other is not.
    # https://github.com/skypilot-org/skypilot/pull/7624

    def _mock_cluster(launch, postfix=''):
        cluster_name = 'launch-cluster' if launch else 'up-cluster'
        cluster_name += postfix
        handle = mock.MagicMock()
        handle.cluster_name_on_cloud = f'{cluster_name}-cloud'
        handle.launched_nodes = 1
        handle.launched_resources = None

        if launch:
            status = status_lib.ClusterStatus.INIT
        else:
            status = status_lib.ClusterStatus.UP

        return {
            'name': cluster_name,
            'launched_at': '0',
            'handle': handle,
            'last_use': 'sky launch',
            'status': status,
            'autostop': 0,
            'to_down': False,
            'cluster_hash': '00000',
            'cluster_ever_up': not launch,
            'status_updated_at': 0,
            'user_hash': '00000',
            'user_name': 'pilot',
            'workspace': 'default',
            'is_managed': False,
            'nodes': 0,
        }

    def get_clusters_mock(*args, **kwargs):
        return [
            _mock_cluster(False),
            _mock_cluster(True),
            _mock_cluster(True, 'None')
        ]

    def get_readable_resources_repr(handle, simplified_only):
        return ('', None) if simplified_only else ('', '')

    def ssh_credentials_from_handles(handles):
        return []

    def refresh_cluster(cluster_name, force_refresh_statuses, include_user_info,
                        summary_response):
        if cluster_name == 'up-cluster':
            return _mock_cluster(False)
        elif cluster_name == 'launch-cluster':
            return _mock_cluster(True)
        else:
            return None

    def get_request_tasks(*args, **kwargs):
        magic_mock = mock.MagicMock()
        magic_mock.cluster_name = 'launch-cluster'
        return [magic_mock]

    monkeypatch.setattr('sky.global_user_state.get_clusters', get_clusters_mock)
    monkeypatch.setattr('sky.utils.resources_utils.get_readable_resources_repr',
                        get_readable_resources_repr)
    monkeypatch.setattr(
        'sky.backends.backend_utils.ssh_credentials_from_handles',
        ssh_credentials_from_handles)
    monkeypatch.setattr('sky.backends.backend_utils._refresh_cluster',
                        refresh_cluster)
    monkeypatch.setattr('sky.server.requests.requests.get_request_tasks',
                        get_request_tasks)

    assert len(
        backend_utils.get_clusters(refresh=common.StatusRefreshMode.FORCE)) == 2


def test_get_clusters_credentials_only_for_caller_clusters(
        monkeypatch, tmp_path):
    key_paths = {}
    for user_hash in ('alice', 'bob'):
        key_path = tmp_path / f'{user_hash}-key'
        key_path.write_text(f'{user_hash}-private-key')
        key_paths[user_hash] = str(key_path)

    def _mock_cluster(user_hash):
        handle = mock.MagicMock()
        handle.cluster_name_on_cloud = f'{user_hash}-cluster-cloud'
        handle.launched_nodes = 1
        handle.launched_resources = None
        handle.ssh_private_key = key_paths[user_hash]
        return {
            'name': f'{user_hash}-cluster',
            'launched_at': '0',
            'handle': handle,
            'last_use': 'sky launch',
            'status': status_lib.ClusterStatus.UP,
            'autostop': 0,
            'to_down': False,
            'cluster_hash': '00000',
            'cluster_ever_up': True,
            'status_updated_at': 0,
            'user_hash': user_hash,
            'user_name': user_hash,
            'workspace': 'default',
            'is_managed': False,
        }

    def ssh_credentials_from_handles(handles):
        return [{
            'ssh_user': 'sky',
            'ssh_private_key': handle.ssh_private_key
        } for handle in handles]

    monkeypatch.setattr(
        'sky.global_user_state.get_clusters',
        lambda *args, **kwargs: [_mock_cluster('alice'),
                                 _mock_cluster('bob')])
    monkeypatch.setattr(
        'sky.utils.resources_utils.get_readable_resources_repr',
        lambda handle, simplified_only: ('', None)
        if simplified_only else ('', ''))
    monkeypatch.setattr(
        'sky.backends.backend_utils.ssh_credentials_from_handles',
        ssh_credentials_from_handles)
    monkeypatch.setattr('sky.utils.common_utils.get_current_user',
                        lambda: models.User(id='alice', name='alice'))

    records = backend_utils.get_clusters(refresh=common.StatusRefreshMode.NONE,
                                         all_users=True,
                                         include_credentials=True)

    records_by_name = {record['name']: record for record in records}
    assert records_by_name['alice-cluster']['credentials'] == {
        'ssh_user': 'sky',
        'ssh_private_key': key_paths['alice'],
        'ssh_private_key_content': 'alice-private-key',
    }
    assert 'credentials' not in records_by_name['bob-cluster']


def test_kubeconfig_upload_with_kubernetes_exclusion():
    """Tests kubeconfig upload behavior with Kubernetes/SSH cloud exclusion.

    This is a regression test for a bug where kubeconfig was uploaded even when
    `remote_identity: SERVICE_ACCOUNT` was set for a Kubernetes cluster. This
    happened because `SSH` inherits from `Kubernetes` and was not being
    explicitly excluded, causing it to upload the kubeconfig.
    """
    # Mock get_credential_file_mounts on Kubernetes to return kubeconfig.
    # SSH inherits from Kubernetes, so it will also return kubeconfig.
    kubeconfig_mounts = {'~/.kube/config': '~/.kube/config'}

    with mock.patch.object(clouds.Kubernetes,
                           'get_credential_file_mounts',
                           return_value=kubeconfig_mounts):
        # 1. Test the buggy behavior: only Kubernetes is excluded.
        # SSH is not excluded, and since it inherits from Kubernetes, it will
        # upload the kubeconfig via the (mocked) inherited method.
        excluded_clouds_buggy = {clouds.Kubernetes()}

        # Mock os.path functions for the credential collection loop
        with mock.patch('os.path.exists', return_value=True), \
             mock.patch('os.path.expanduser', side_effect=lambda x: x), \
             mock.patch('os.path.realpath', side_effect=lambda x: x):
            credentials_buggy = sky_check.get_cloud_credential_file_mounts(
                excluded_clouds_buggy)

        assert '~/.kube/config' in credentials_buggy, (
            'Kubeconfig should be uploaded when only Kubernetes is excluded. '
            'This demonstrates the buggy behavior that the fix in '
            'write_cluster_config() is meant to prevent.')

        # 2. Test the correct behavior: both Kubernetes and SSH are excluded.
        # Kubeconfig should not be in the returned credentials.
        excluded_clouds_fixed = {clouds.Kubernetes(), clouds.SSH()}

        with mock.patch('os.path.exists', return_value=True), \
             mock.patch('os.path.expanduser', side_effect=lambda x: x), \
             mock.patch('os.path.realpath', side_effect=lambda x: x):
            credentials_fixed = sky_check.get_cloud_credential_file_mounts(
                excluded_clouds_fixed)

        assert '~/.kube/config' not in credentials_fixed, (
            'Kubeconfig should not be uploaded when both Kubernetes and SSH '
            'are excluded.')


@mock.patch('sky.backends.backend_utils.get_backend_from_handle')
@mock.patch('sky.backends.backend_utils.refresh_cluster_status_handle')
def test_check_cluster_available_accepts_autostopping(mock_refresh,
                                                      mock_get_backend):
    """Verify check_cluster_available accepts AUTOSTOPPING status."""
    # Mock AUTOSTOPPING cluster
    mock_handle = mock.MagicMock()
    mock_refresh.return_value = (status_lib.ClusterStatus.AUTOSTOPPING,
                                 mock_handle)
    mock_get_backend.return_value = mock.MagicMock()

    # Should not raise ClusterNotUpError for AUTOSTOPPING
    result = backend_utils.check_cluster_available(
        'test-cluster',
        operation='test_operation',
        check_cloud_vm_ray_backend=False)
    assert result == mock_handle


@mock.patch('sky.backends.backend_utils.get_backend_from_handle')
@mock.patch('sky.backends.backend_utils.refresh_cluster_status_handle')
def test_check_cluster_available_rejects_init(mock_refresh, mock_get_backend):
    """Verify check_cluster_available rejects INIT status."""
    mock_handle = mock.MagicMock()
    mock_refresh.return_value = (status_lib.ClusterStatus.INIT, mock_handle)
    mock_get_backend.return_value = mock.MagicMock()

    # Should raise ClusterNotUpError for INIT
    try:
        backend_utils.check_cluster_available('test-cluster',
                                              operation='test_operation',
                                              check_cloud_vm_ray_backend=False)
        assert False, 'Expected ClusterNotUpError to be raised'
    except ClusterNotUpError:
        pass


def _k8s_owner_check_record(owner_identity):
    launchable = mock.MagicMock()
    launchable.cloud = clouds.Kubernetes()
    # `unsafe=True` so the `assert_launchable` attribute (which MagicMock
    # would otherwise guard as a misspelled assert method) is mockable.
    launched_resources = mock.MagicMock(unsafe=True)
    launched_resources.assert_launchable.return_value = launchable

    handle = mock.MagicMock()
    # Make `isinstance(handle, CloudVmRayResourceHandle)` pass without the
    # attribute restrictions that `spec=` imposes (launched_resources is set
    # in __init__, not on the class).
    handle.__class__ = backends.CloudVmRayResourceHandle
    handle.launched_resources = launched_resources
    # No cluster yaml: a cluster without a recorded context.
    handle.cluster_yaml = None
    return {
        'handle': handle,
        'workspace': 'default',
        'owner': owner_identity,
    }


def test_check_owner_identity_k8s_ignores_name_scope(monkeypatch):
    """A pre-scoping owner should still match the current scoped identity.

    Regression: a Kubernetes cluster whose owner was recorded before the
    kubeconfig `__sky__<context>` name-scoping convention existed must keep
    matching the current (scoped) identity instead of raising an owner
    mismatch, and the stored owner should self-heal to the scoped identity.
    """
    # Identity string shape is `<cluster>_<user>_<namespace>`. The scoped
    # variant appends `__sky__<context>` to the cluster and user names.
    old_identity = 'kube-cluster_kube-user_default'
    scoped_identity = ('kube-cluster__sky__my-context_'
                       'kube-user__sky__my-context_default')

    record = _k8s_owner_check_record([old_identity])

    # CI runs unit tests with SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK=1, which would
    # short-circuit the check before our logic runs; ensure it is enabled here.
    monkeypatch.delenv('SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK', raising=False)

    patched = {}

    def fake_set_owner(cluster_name, identity):
        patched['cluster_name'] = cluster_name
        patched['identity'] = identity

    monkeypatch.setattr('sky.skypilot_config.get_active_workspace',
                        lambda: 'default')
    monkeypatch.setattr('sky.global_user_state.set_owner_identity_for_cluster',
                        fake_set_owner)
    monkeypatch.setattr(clouds.Kubernetes, 'get_user_identities',
                        classmethod(lambda cls: [[scoped_identity]]))

    # Should not raise despite the stored owner predating name scoping.
    backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
        'my-cluster', record)

    # The stale, pre-scoping owner should self-heal to the scoped identity.
    assert patched['cluster_name'] == 'my-cluster'
    assert patched['identity'] == [scoped_identity]


def test_check_owner_identity_k8s_name_scope_underscored_context(monkeypatch):
    """Scope stripping must work when the context name contains underscores.

    Default GKE contexts look like `gke_<project>_<zone>_<cluster>`, so the
    scope suffix itself carries underscores. A naive `__sky__[^_]*` strip would
    only remove up to the first underscore of the context and still report a
    mismatch. The cluster/user names here are underscore-free so the test
    isolates the underscored-context case.
    """
    ctx = 'gke_my-project_us-central1-a_my-cluster'
    old_identity = 'kube-cluster_kube-user_default'
    scoped_identity = f'kube-cluster__sky__{ctx}_kube-user__sky__{ctx}_default'

    record = _k8s_owner_check_record([old_identity])

    # CI runs unit tests with SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK=1, which would
    # short-circuit the check before our logic runs; ensure it is enabled here.
    monkeypatch.delenv('SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK', raising=False)

    patched = {}

    def fake_set_owner(cluster_name, identity):
        patched['cluster_name'] = cluster_name
        patched['identity'] = identity

    monkeypatch.setattr('sky.skypilot_config.get_active_workspace',
                        lambda: 'default')
    monkeypatch.setattr('sky.global_user_state.set_owner_identity_for_cluster',
                        fake_set_owner)
    monkeypatch.setattr(clouds.Kubernetes, 'get_user_identities',
                        classmethod(lambda cls: [[scoped_identity]]))

    backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
        'my-cluster', record)

    assert patched['identity'] == [scoped_identity]


def test_check_owner_identity_k8s_scope_does_not_overmatch(monkeypatch):
    """Stripping scope suffixes must not let a different identity match."""
    owner_identity = ['ctx-a_user-a_default']
    # Different cluster/user; normalizing the scope suffix still leaves it
    # distinct from the stored owner.
    other_scoped = 'ctx-b__sky__ctx-b_user-b__sky__ctx-b_default'

    record = _k8s_owner_check_record(owner_identity)

    # CI runs unit tests with SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK=1, which would
    # short-circuit the check before our logic runs; ensure it is enabled here.
    monkeypatch.delenv('SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK', raising=False)

    monkeypatch.setattr('sky.skypilot_config.get_active_workspace',
                        lambda: 'default')
    monkeypatch.setattr('sky.global_user_state.set_owner_identity_for_cluster',
                        lambda *a, **k: None)
    monkeypatch.setattr(clouds.Kubernetes, 'get_user_identities',
                        classmethod(lambda cls: [[other_scoped]]))

    with pytest.raises(exceptions.ClusterOwnerIdentityMismatchError):
        backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
            'my-cluster', record)


def _patch_k8s_target(monkeypatch, provider_config, contexts, current_uid):
    # CI runs unit tests with SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK=1, which would
    # short-circuit the check before our logic runs; ensure it is enabled here.
    monkeypatch.delenv('SKYPILOT_SKIP_CLOUD_IDENTITY_CHECK', raising=False)
    monkeypatch.setattr('sky.skypilot_config.get_active_workspace',
                        lambda: 'default')
    set_owner = mock.MagicMock()
    monkeypatch.setattr('sky.global_user_state.set_owner_identity_for_cluster',
                        set_owner)
    monkeypatch.setattr('sky.global_user_state.get_cluster_yaml_dict',
                        lambda _: {'provider': provider_config})
    # The kubeconfig entry names behind the context differ from the ones the
    # owner was recorded with (e.g. the context was re-created with other
    # credentials).
    monkeypatch.setattr(clouds.Kubernetes, 'get_user_identities',
                        classmethod(lambda cls: [['other_names_default']]))
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_all_kube_context_names',
        lambda: contexts)
    get_uid = mock.MagicMock(return_value=current_uid)
    monkeypatch.setattr('sky.provision.kubernetes.utils.get_cluster_uid',
                        get_uid)
    return set_owner, get_uid


@pytest.mark.parametrize(
    'recorded_uid,current_uid',
    [
        ('uid-a', 'uid-a'),
        # Launched before the cluster UID was recorded.
        (None, 'uid-a'),
        # kube-system unreadable through the context.
        ('uid-a', None),
    ])
def test_check_owner_identity_k8s_same_context_passes(monkeypatch, recorded_uid,
                                                      current_uid):
    """The recorded context reaching the same cluster is enough to pass."""
    provider_config = {'context': 'my-ctx'}
    if recorded_uid is not None:
        provider_config['cluster_uid'] = recorded_uid
    set_owner, get_uid = _patch_k8s_target(monkeypatch, provider_config,
                                           ['other-ctx', 'my-ctx'], current_uid)
    record = _k8s_owner_check_record(['ctx-a_user-a_default'])
    record['handle'].cluster_yaml = 'my-cluster.yml'

    backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
        'my-cluster', record)

    # The owner keeps its recorded value so older versions still accept it.
    set_owner.assert_not_called()
    if recorded_uid is None:
        get_uid.assert_not_called()
    else:
        get_uid.assert_called_once_with('my-ctx')


def test_check_owner_identity_k8s_context_points_at_other_cluster(monkeypatch):
    _patch_k8s_target(monkeypatch, {
        'context': 'my-ctx',
        'cluster_uid': 'uid-a'
    }, ['my-ctx'], 'uid-b')
    record = _k8s_owner_check_record(['ctx-a_user-a_default'])
    record['handle'].cluster_yaml = 'my-cluster.yml'

    with pytest.raises(
            exceptions.ClusterOwnerIdentityMismatchError,
            match='different Kubernetes cluster.*--purge my-cluster'):
        backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
            'my-cluster', record)


def test_check_owner_identity_k8s_context_missing(monkeypatch):
    _, get_uid = _patch_k8s_target(monkeypatch, {
        'context': 'my-ctx',
        'cluster_uid': 'uid-a'
    }, ['other-ctx'], 'uid-a')
    record = _k8s_owner_check_record(['ctx-a_user-a_default'])
    record['handle'].cluster_yaml = 'my-cluster.yml'

    with pytest.raises(exceptions.ClusterOwnerIdentityMismatchError,
                       match='not available.*--purge my-cluster'):
        backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
            'my-cluster', record)
    get_uid.assert_not_called()


def test_check_owner_identity_k8s_without_any_context_skips(monkeypatch):
    """No Kubernetes credentials at all leaves nothing to check against."""
    _, get_uid = _patch_k8s_target(monkeypatch, {
        'context': 'my-ctx',
        'cluster_uid': 'uid-a'
    }, [], 'uid-b')
    record = _k8s_owner_check_record(['ctx-a_user-a_default'])
    record['handle'].cluster_yaml = 'my-cluster.yml'

    backend_utils._check_owner_identity_with_record(  # pylint: disable=protected-access
        'my-cluster', record)
    get_uid.assert_not_called()


@mock.patch('sky.backends.backend_utils.refresh_cluster_status_handle')
def test_is_controller_accessible_accepts_autostopping(mock_refresh):
    """Verify is_controller_accessible accepts AUTOSTOPPING status."""
    from sky.utils import controller_utils

    mock_handle = mock.MagicMock()
    mock_handle.head_ip = '1.2.3.4'
    mock_refresh.return_value = (status_lib.ClusterStatus.AUTOSTOPPING,
                                 mock_handle)

    # Should not raise for AUTOSTOPPING controller
    result = backend_utils.is_controller_accessible(
        controller_utils.Controllers.JOBS_CONTROLLER,
        stopped_message='Test stopped',
        exit_if_not_accessible=False)
    assert result == mock_handle


def test_replace_yaml_dicts_restores_new_nested_field_for_legacy_cluster():
    """Restarting a cluster created before a nested provider field was added.

    Regression test for the Nebius `KeyError: 'security_group'` seen when
    restarting a STOPPED cluster after upgrading to a version that added
    `provider.security_group`. The old (stored) yaml's `provider` block is
    restored wholesale and lacks `security_group`, so reverting the
    `('provider', 'security_group', 'GroupName')` exception must not assume
    the intermediate key exists.
    """
    new_yaml = ('cluster_name: c\n'
                'provider:\n'
                '  type: external\n'
                '  region: r\n'
                '  security_group:\n'
                '    GroupName: new-name\n'
                '    ManagedBySkyPilot: true\n'
                'auth: {ssh_user: ubuntu}\n'
                'node_config: {InstanceType: t}\n')
    # Old yaml predates the security_group feature: no such key under provider.
    old_yaml = ('cluster_name: c\n'
                'provider:\n'
                '  type: external\n'
                '  region: r\n'
                'auth: {ssh_user: ubuntu}\n'
                'node_config: {InstanceType: t}\n')

    out = backend_utils._replace_yaml_dicts(
        new_yaml, old_yaml,
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_FOR_BACK_COMPATIBILITY,
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_EXCEPTIONS)
    result = yaml_utils.read_yaml_str(out)
    # The new GroupName is applied even though the restored provider block
    # had no security_group; no KeyError is raised.
    assert result['provider']['security_group']['GroupName'] == 'new-name'


@pytest.mark.parametrize('new_uid,old_uid,expected', [
    ('uid-new', None, 'uid-new'),
    (None, 'uid-old', 'uid-old'),
    ('uid-new', 'uid-old', 'uid-new'),
])
def test_replace_yaml_dicts_records_cluster_uid_on_relaunch(
        new_uid, old_uid, expected):
    """A relaunch records a freshly read UID and keeps one it cannot read."""

    def _yaml(uid):
        lines = [
            'cluster_name: c', 'provider:', '  type: external',
            '  context: ctx-a'
        ]
        if uid is not None:
            lines.append(f'  cluster_uid: {uid}')
        return '\n'.join(lines) + '\n'

    out = backend_utils._replace_yaml_dicts(  # pylint: disable=protected-access
        _yaml(new_uid),
        _yaml(old_uid),
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_FOR_BACK_COMPATIBILITY,  # pylint: disable=protected-access
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_EXCEPTIONS)  # pylint: disable=protected-access
    assert yaml_utils.read_yaml_str(out)['provider']['cluster_uid'] == expected


def test_replace_yaml_dicts_preserves_old_subfield_on_restart():
    """Existing cluster restart keeps old sibling subfields, takes new GroupName."""
    new_yaml = ('cluster_name: c\n'
                'provider:\n'
                '  type: external\n'
                '  region: r\n'
                '  security_group:\n'
                '    GroupName: new-name\n'
                '    ManagedBySkyPilot: true\n'
                'auth: {ssh_user: ubuntu}\n'
                'node_config: {InstanceType: t}\n')
    old_yaml = ('cluster_name: c\n'
                'provider:\n'
                '  type: external\n'
                '  region: r\n'
                '  security_group:\n'
                '    GroupName: old-name\n'
                '    ManagedBySkyPilot: false\n'
                'auth: {ssh_user: ubuntu}\n'
                'node_config: {InstanceType: t}\n')

    out = backend_utils._replace_yaml_dicts(
        new_yaml, old_yaml,
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_FOR_BACK_COMPATIBILITY,
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_EXCEPTIONS)
    sg = yaml_utils.read_yaml_str(out)['provider']['security_group']
    # GroupName is an exception -> taken from new yaml.
    assert sg['GroupName'] == 'new-name'
    # ManagedBySkyPilot is not an exception -> restored from old yaml.
    assert sg['ManagedBySkyPilot'] is False


def test_replace_yaml_dicts_restores_new_nested_field_when_old_is_null():
    """Old yaml has the intermediate key present but null (e.g. `key:`).

    `dict.setdefault(key, {})` would return the existing None here, so the
    revert must explicitly treat a non-dict intermediate as absent and
    rebuild the path rather than crashing.
    """
    new_yaml = ('cluster_name: c\n'
                'provider:\n'
                '  type: external\n'
                '  region: r\n'
                '  security_group:\n'
                '    GroupName: new-name\n'
                '    ManagedBySkyPilot: true\n'
                'auth: {ssh_user: ubuntu}\n'
                'node_config: {InstanceType: t}\n')
    # `security_group:` with no value parses to None.
    old_yaml = ('cluster_name: c\n'
                'provider:\n'
                '  type: external\n'
                '  region: r\n'
                '  security_group:\n'
                'auth: {ssh_user: ubuntu}\n'
                'node_config: {InstanceType: t}\n')

    out = backend_utils._replace_yaml_dicts(
        new_yaml, old_yaml,
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_FOR_BACK_COMPATIBILITY,
        backend_utils._RAY_YAML_KEYS_TO_RESTORE_EXCEPTIONS)
    result = yaml_utils.read_yaml_str(out)
    assert result['provider']['security_group']['GroupName'] == 'new-name'


def test_make_safe_symlink_command_default_uses_sudo():
    """By default the privileged steps are prefixed with sudo."""
    cmd = backend_utils.FileMountHelper.make_safe_symlink_command(
        source='/etc/config', target='/home/user/.sky/etc/config')
    assert 'sudo mkdir -p /etc' in cmd
    assert 'sudo ln -s /home/user/.sky/etc/config /etc/config' in cmd


def test_make_safe_symlink_command_empty_sudo_cmd_omits_sudo():
    """Passing sudo_cmd='' drops the prefix so the command does not depend on
    a sudo binary (e.g. a container already running as root)."""
    cmd = backend_utils.FileMountHelper.make_safe_symlink_command(
        source='/etc/config', target='/home/user/.sky/etc/config', sudo_cmd='')
    assert 'sudo' not in cmd
    assert cmd.startswith('mkdir -p /etc')
    assert 'ln -s /home/user/.sky/etc/config /etc/config' in cmd


def test_make_safe_symlink_command_leaves_target_unquoted():
    """The target is interpolated unquoted so a leading ~ still expands to
    $HOME at runtime -- the wrapped file-mount dir starts with ~/."""
    cmd = backend_utils.FileMountHelper.make_safe_symlink_command(
        source='/etc/config', target='~/.sky/file_mounts/etc/config')
    assert 'ln -s ~/.sky/file_mounts/etc/config /etc/config' in cmd
    assert "'~/.sky/file_mounts/etc/config'" not in cmd


def test_path_size_megabytes_does_not_expand_shell_syntax_in_path(
        tmp_path, monkeypatch):
    """The path can be a file mount source uploaded by the user, so `$(...)`
    in its name must not run in the API server's shell."""
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "d'$(touch injected)'"
    path.mkdir()
    backend_utils.path_size_megabytes(str(path))
    assert not (tmp_path / 'injected').exists()


class _PicklableHandle:
    launched_resources = None
    cluster_name_on_cloud = 'on-cloud'
    launched_nodes = 1


@pytest.mark.parametrize('include_managed', [False, True])
def test_glob_does_not_report_hidden_managed_clusters_as_missing(
        monkeypatch, tmp_path, include_managed):
    monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY, str(tmp_path))
    # Debug mode shows managed clusters too.
    monkeypatch.delenv('SKYPILOT_DEBUG', raising=False)
    monkeypatch.setattr(
        global_user_state, '_db_manager',
        db_utils.DatabaseManager('state',
                                 global_user_state.create_table,
                                 post_init_fn=lambda _: global_user_state.
                                 _sqlite_supports_returning()))
    for name, is_managed in (('web-1', False), ('web-job-7', True)):
        global_user_state.add_or_update_cluster(
            cluster_name=name,
            cluster_handle=_PicklableHandle(),
            requested_resources=set(),
            ready=True,
            is_managed=is_managed)
    monkeypatch.setattr('sky.workspaces.core.get_accessible_workspace_names',
                        lambda **kwargs: {constants.SKYPILOT_DEFAULT_WORKSPACE})
    monkeypatch.setattr(
        'sky.utils.resources_utils.get_readable_resources_repr',
        lambda handle, simplified_only: ('', None)
        if simplified_only else ('', ''))
    info = mock.MagicMock()
    monkeypatch.setattr(backend_utils.logger, 'info', info)

    records = backend_utils.get_clusters(refresh=common.StatusRefreshMode.NONE,
                                         cluster_names=['web-*'],
                                         all_users=True,
                                         _include_is_managed=include_managed)

    expected = {'web-1', 'web-job-7'} if include_managed else {'web-1'}
    assert {record['name'] for record in records} == expected
    assert not any('not found' in str(call) for call in info.call_args_list)


def _k8s_cluster_yaml(account, bindings):
    """A Kubernetes cluster yaml whose pods run as `account`."""
    return yaml_utils.dump_yaml_str({
        'cluster_name': 'c',
        'provider': {
            'type': 'external',
            'namespace': 'ns',
            'autoscaler_service_account': {
                'metadata': {
                    'name': account
                }
            },
            **{
                key: {
                    'metadata': {
                        'name': name
                    }
                } for key, name in bindings.items()
            },
        },
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'serviceAccountName': account
                    }
                }
            }
        },
    })


_SA = 'skypilot-service-account'
_OLD_RBAC = {
    'autoscaler_role_binding': f'{_SA}-role-binding',
    'autoscaler_cluster_role_binding': f'{_SA}-cluster-role-binding',
}


@pytest.mark.parametrize(
    'cluster_name,new_account,expected',
    [
        # A workload relaunch renders the current RBAC, leaving out what the
        # current template leaves out.
        ('my-cluster', _SA, {
            'autoscaler_role_binding': f'{_SA}-workload-role-binding'
        }),
        # A controller keeps what it was launched with.
        ('sky-jobs-controller-1a2b3c4d', _SA, _OLD_RBAC),
        ('sky-serve-controller-1a2b3c4d', _SA, _OLD_RBAC),
        # The pods keep the old account; RBAC rendered for another one would
        # bind an account the cluster does not run as.
        ('my-cluster', 'my-sa', _OLD_RBAC),
    ])
def test_relaunch_takes_kubernetes_rbac_from_the_new_render(
        cluster_name, new_account, expected):
    old = _k8s_cluster_yaml(_SA, _OLD_RBAC)
    new = _k8s_cluster_yaml(
        new_account,
        {'autoscaler_role_binding': f'{new_account}-workload-role-binding'})
    out = yaml_utils.read_yaml_str(
        backend_utils._restore_existing_cluster_yaml(  # pylint: disable=protected-access
            cluster_name, new, old))
    provider = out['provider']
    assert {
        key: provider[key]['metadata']['name']
        for key in backend_utils._K8S_WORKLOAD_RBAC_KEYS_FROM_NEW_RENDER  # pylint: disable=protected-access
        if key in provider
    } == expected
    # The pod spec is still the old one.
    assert out['available_node_types']['ray_head_default']['node_config'][
        'spec']['serviceAccountName'] == _SA
