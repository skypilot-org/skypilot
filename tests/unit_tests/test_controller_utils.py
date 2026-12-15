"""Test the controller_utils module."""
import contextlib
import importlib
import io
import multiprocessing
import os
import shlex
from typing import Any, Dict, Set
from unittest import mock

from packaging import requirements
import pytest

from sky import clouds
from sky import exceptions
from sky import resources as resources_lib
from sky import skypilot_config
from sky import task as task_lib
from sky.data import storage as storage_lib
from sky.jobs import constants as managed_job_constants
from sky.serve import constants as serve_constants
from sky.skylet import constants
from sky.skylet import log_lib
from sky.utils import common
from sky.utils import config_utils
from sky.utils import controller_utils
from sky.utils import registry
from sky.utils import yaml_utils

_DEFAULT_AUTOSTOP = {
    'down': False,
    'idle_minutes': 10,
}


@pytest.mark.parametrize(
    ('controller_type', 'custom_controller_resources_config', 'expected'), [
        ('jobs', {}, {
            'cpus': '4+',
            'memory': '4x',
            'disk_size': 50,
            'autostop': _DEFAULT_AUTOSTOP,
        }),
        ('jobs', {
            'cpus': '8+',
            'disk_size': 100,
        }, {
            'cpus': '8+',
            'memory': '4x',
            'disk_size': 100,
            'autostop': _DEFAULT_AUTOSTOP,
        }),
        ('serve', {}, {
            'cpus': '4+',
            'autostop': _DEFAULT_AUTOSTOP,
        }),
        ('serve', {
            'memory': '32+',
        }, {
            'cpus': '4+',
            'memory': '32+',
            'autostop': _DEFAULT_AUTOSTOP,
        }),
    ])
def test_get_controller_resources(controller_type: str,
                                  custom_controller_resources_config: Dict[str,
                                                                           Any],
                                  expected: Dict[str, Any], monkeypatch,
                                  enable_all_clouds):

    def get_custom_controller_resources(keys, default):
        if keys == (controller_type, 'controller', 'resources'):
            return custom_controller_resources_config
        else:
            return default

    monkeypatch.setattr('sky.skypilot_config.loaded', lambda: True)
    monkeypatch.setattr('sky.skypilot_config.get_nested',
                        get_custom_controller_resources)
    monkeypatch.setattr('sky.global_user_state.get_handle_from_cluster_name',
                        lambda _: None)

    controller_resources = list(
        controller_utils.get_controller_resources(
            controller=controller_utils.Controllers.from_type(controller_type),
            task_resources=[]))[0]
    controller_resources_config = controller_resources.to_yaml_config()
    for k, v in expected.items():
        assert controller_resources_config.get(k) == v, (
            controller_type, custom_controller_resources_config, expected,
            controller_resources_config, k, v)


def _check_controller_resources(
        controller_resources: Set[resources_lib.Resources],
        expected_infra_list: Set[str],
        default_controller_resources: Dict[str, Any]) -> None:
    """Helper function to check that the controller resources match the
    expected combinations."""
    for r in controller_resources:
        config = r.to_yaml_config()
        infra = config.pop('infra')
        assert infra in expected_infra_list
        expected_infra_list.remove(infra)
        assert config == default_controller_resources, config
    assert not expected_infra_list


@pytest.mark.parametrize(('controller_type', 'default_controller_resources'), [
    ('jobs', {
        **managed_job_constants.CONTROLLER_RESOURCES,
        'autostop': _DEFAULT_AUTOSTOP,
    }),
    ('serve', {
        **serve_constants.CONTROLLER_RESOURCES,
        'autostop': _DEFAULT_AUTOSTOP,
    }),
])
def test_get_controller_resources_with_task_resources(
        controller_type: str, default_controller_resources: Dict[str, Any],
        enable_all_clouds):

    # 1. All resources has cloud specified. All of them
    # could host controllers. Return a set, each item has
    # one cloud specified plus the default resources.
    all_clouds = {'aws', 'gcp', 'azure'}
    expected_infra_set = all_clouds
    controller_resources = controller_utils.get_controller_resources(
        controller=controller_utils.Controllers.from_type(controller_type),
        task_resources=[resources_lib.Resources(infra=c) for c in all_clouds])
    _check_controller_resources(controller_resources, expected_infra_set,
                                default_controller_resources)

    # 2. All resources has cloud specified. Some of them
    # could NOT host controllers. Return a set, only
    # containing those could host controllers.
    all_clouds = {
        'aws', 'gcp', 'azure', 'fluidstack', 'kubernetes', 'lambda', 'runpod'
    }

    def _could_host_controllers(cloud_str: str) -> bool:
        cloud = registry.CLOUD_REGISTRY.from_str(cloud_str)
        try:
            cloud.check_features_are_supported(
                resources_lib.Resources(),
                {clouds.CloudImplementationFeatures.HOST_CONTROLLERS})
        except exceptions.NotSupportedError:
            return False
        return True

    expected_infra_set = {c for c in all_clouds if _could_host_controllers(c)}
    controller_resources = controller_utils.get_controller_resources(
        controller=controller_utils.Controllers.from_type(controller_type),
        task_resources=[resources_lib.Resources(infra=c) for c in all_clouds])
    _check_controller_resources(controller_resources, expected_infra_set,
                                default_controller_resources)

    # 3. Some resources does not have cloud specified.
    # Return the default resources.
    controller_resources = controller_utils.get_controller_resources(
        controller=controller_utils.Controllers.from_type(controller_type),
        task_resources=[
            resources_lib.Resources(accelerators='L4'),
            resources_lib.Resources(infra='runpod', accelerators='A40'),
        ])
    assert len(controller_resources) == 1
    config = list(controller_resources)[0].to_yaml_config()
    assert config == default_controller_resources, config

    # 4. All resources have clouds, regions, and zones specified.
    # Return a set of controller resources for all combinations of clouds,
    # regions, and zones. Each combination should contain the default resources
    # along with the cloud, region, and zone.
    all_cloud_regions_zones = [
        resources_lib.Resources(cloud=clouds.AWS(),
                                region='us-east-1',
                                zone='us-east-1a'),
        resources_lib.Resources(cloud=clouds.AWS(),
                                region='ap-south-1',
                                zone='ap-south-1b'),
        resources_lib.Resources(cloud=clouds.GCP(),
                                region='us-central1',
                                zone='us-central1-a'),
        resources_lib.Resources(cloud=clouds.GCP(),
                                region='europe-west1',
                                zone='europe-west1-b'),
    ]
    expected_infra_set = {
        'aws/us-east-1/us-east-1a',
        'aws/ap-south-1/ap-south-1b',
        'gcp/us-central1/us-central1-a',
        'gcp/europe-west1/europe-west1-b',
    }
    controller_resources = controller_utils.get_controller_resources(
        controller=controller_utils.Controllers.from_type(controller_type),
        task_resources=all_cloud_regions_zones)
    _check_controller_resources(controller_resources, expected_infra_set,
                                default_controller_resources)

    # 5. Clouds and regions are specified, but zones are partially specified.
    # Return a set containing combinations where the zone is None when not all
    # zones are specified in the input for the given region. The default
    # resources should be returned along with the cloud and region, and the
    # zone (if specified).
    controller_resources = controller_utils.get_controller_resources(
        controller=controller_utils.Controllers.from_type(controller_type),
        task_resources=[
            resources_lib.Resources(infra='aws/us-west-2'),
            resources_lib.Resources(infra='aws/us-west-2/us-west-2b'),
            resources_lib.Resources(infra='gcp/us-central1/us-central1-a')
        ])
    expected_infra_set = {
        'aws/us-west-2',
        'gcp/us-central1/us-central1-a',
    }
    _check_controller_resources(controller_resources, expected_infra_set,
                                default_controller_resources)

    # 6. Mixed case: Some resources have clouds and regions or zones, others do
    # not. For clouds where regions or zones are not specified in the input,
    # return None for those fields. The default resources should be returned
    # along with the cloud, region (if specified), and zone (if specified).
    controller_resources = controller_utils.get_controller_resources(
        controller=controller_utils.Controllers.from_type(controller_type),
        task_resources=[
            resources_lib.Resources(cloud=clouds.GCP(), region='europe-west1'),
            resources_lib.Resources(cloud=clouds.GCP()),
            resources_lib.Resources(cloud=clouds.AWS(),
                                    region='eu-north-1',
                                    zone='eu-north-1a'),
            resources_lib.Resources(cloud=clouds.AWS(), region='eu-north-1'),
            resources_lib.Resources(cloud=clouds.AWS(), region='ap-south-1'),
            resources_lib.Resources(cloud=clouds.Azure()),
        ])
    expected_infra_set = {
        'aws/eu-north-1',
        'aws/ap-south-1',
        'gcp',
        'azure',
    }
    _check_controller_resources(controller_resources, expected_infra_set,
                                default_controller_resources)


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_empty_clouds(
        controller_type: str, monkeypatch):
    """Test that the function works correctly with no enabled clouds."""

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return []

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should have at least uv installation and python packages
    assert len(commands) >= 3
    # Check that uv installation is included
    assert any('uv' in cmd for cmd in commands)
    # Should end with "done" message
    assert 'done.' in commands[-1]


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_aws_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only AWS enabled."""

    mock_aws = mock.Mock(spec=clouds.AWS)
    mock_aws.canonical_name.return_value = 'aws'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_aws]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include AWS dependencies
    combined_commands = ' '.join(commands)
    assert 'awscli' in combined_commands or 'boto3' in combined_commands


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_gcp_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only GCP enabled."""

    mock_gcp = mock.Mock(spec=clouds.GCP)
    mock_gcp.canonical_name.return_value = 'gcp'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_gcp]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    # Mock the GCP installation command
    mock_gcp_install_cmd = 'mock_gcp_install'
    monkeypatch.setattr(
        'sky.utils.controller_utils.gcp.GOOGLE_SDK_INSTALLATION_COMMAND',
        mock_gcp_install_cmd)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include GCP SDK installation
    combined_commands = ' '.join(commands)
    assert 'GCP SDK' in combined_commands
    assert mock_gcp_install_cmd in combined_commands


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_azure_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only Azure enabled."""

    mock_azure = mock.Mock(spec=clouds.Azure)
    mock_azure.canonical_name.return_value = 'azure'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_azure]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    # Mock dependencies. Must match the AZURE_CLI value in
    # extras_require['azure'], since the code removes it from that list.
    monkeypatch.setattr('sky.utils.controller_utils.dependencies.AZURE_CLI',
                        'azure-cli>=2.65.0,<2.87.0')

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include azure-cli installation
    combined_commands = ' '.join(commands)
    assert 'azure-cli' in combined_commands


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_kubernetes_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only Kubernetes enabled."""

    mock_k8s = mock.Mock(spec=clouds.Kubernetes)
    mock_k8s.canonical_name.return_value = 'kubernetes'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_k8s]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include Kubernetes dependencies
    combined_commands = ' '.join(commands)
    assert 'Kubernetes' in combined_commands
    assert 'kubectl' in combined_commands


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_mixed_clouds(
        controller_type: str, monkeypatch):
    """Test dependencies installation with multiple clouds enabled."""

    mock_aws = mock.Mock(spec=clouds.AWS)
    mock_aws.canonical_name.return_value = 'aws'

    mock_gcp = mock.Mock(spec=clouds.GCP)
    mock_gcp.canonical_name.return_value = 'gcp'

    mock_k8s = mock.Mock(spec=clouds.Kubernetes)
    mock_k8s.canonical_name.return_value = 'kubernetes'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_aws, mock_gcp, mock_k8s]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    def mock_cloud_in_iterable(cloud, enabled_clouds):
        # Mock that Kubernetes is in the enabled clouds
        return isinstance(cloud, clouds.Kubernetes)

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)
    monkeypatch.setattr('sky.utils.controller_utils.clouds.cloud_in_iterable',
                        mock_cloud_in_iterable)

    # Mock the GCP installation command
    mock_gcp_install_cmd = 'mock_gcp_install'
    monkeypatch.setattr(
        'sky.utils.controller_utils.gcp.GOOGLE_SDK_INSTALLATION_COMMAND',
        mock_gcp_install_cmd)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include dependencies for all clouds
    combined_commands = ' '.join(commands)
    assert 'GCP SDK' in combined_commands
    assert 'Kubernetes' in combined_commands
    assert 'kubectl' in combined_commands
    # Should also include GKE auth plugin since both GCP and K8s are enabled
    assert 'gke-gcloud-auth-plugin' in combined_commands


def test_get_cloud_dependencies_installation_commands_ibm_jobs_only(
        monkeypatch):
    """Test that IBM dependencies are only included for jobs controller."""

    mock_ibm = mock.Mock(spec=clouds.IBM)
    mock_ibm.canonical_name.return_value = 'ibm'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_ibm]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    # Test with jobs controller - should include IBM deps
    jobs_controller = controller_utils.Controllers.JOBS_CONTROLLER
    jobs_commands = controller_utils._get_cloud_dependencies_installation_commands(
        jobs_controller)

    # Test with serve controller - should not include IBM deps
    serve_controller = controller_utils.Controllers.SKY_SERVE_CONTROLLER
    serve_commands = controller_utils._get_cloud_dependencies_installation_commands(
        serve_controller)

    # Both should have same number of commands since IBM deps are filtered
    # based on controller type in the function itself
    assert len(jobs_commands) == len(serve_commands)


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_cloudflare_storage(
        controller_type: str, monkeypatch):
    """Test dependencies installation with Cloudflare storage enabled."""

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return []

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return ['cloudflare']

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Cloudflare dependencies include AWS dependencies
    assert any('awscli' in cmd or 'boto3' in cmd for cmd in commands)


def test_get_cloud_dependencies_installation_commands_command_structure(
        monkeypatch):
    """Test the structure and format of generated commands."""

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return []

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.JOBS_CONTROLLER
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Test command structure
    assert len(commands) >= 3  # At least uv, python packages, and done message

    # First command should be uv installation
    assert 'uv' in commands[0]
    assert constants.SKY_UV_INSTALL_CMD in commands[0]

    # Python packages command should use uv pip
    python_cmd = next(
        (cmd for cmd in commands if 'cloud python packages' in cmd), None)
    assert python_cmd is not None
    assert constants.SKY_UV_PIP_CMD in python_cmd

    # Last command should be the "done" message
    assert 'done.' in commands[-1]

    # All commands except the last should contain step numbering
    for cmd in commands[:-1]:
        assert '[' in cmd and ']' in cmd  # Step numbering format

    # Check that step numbers are properly replaced
    for i, cmd in enumerate(commands[:-1], 1):
        if 'echo -en' in cmd:
            # Check that <step> and <total> placeholders are replaced
            assert '<step>' not in cmd
            assert '<total>' not in cmd


def _packages_passed_to_uv(commands):
    """The arguments the shell hands to `uv pip install` for cloud packages."""
    [command] = [c for c in commands if 'cloud python packages' in c]
    words = shlex.split(command)
    start = words.index('pip') + 2
    assert words[start - 1] == 'install', words
    return words[start:words.index('>', start)]


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_cloud_packages_keep_their_environment_markers(controller_type):
    """Packages with a double-quoted marker reach uv unchanged.

    Modal's and Hugging Face's requirements carry python_version markers.
    Wrapping them in "..." for the shell stripped the marker's quotes, and uv
    then rejected the whole install, so the controller got no cloud packages.
    """
    mock_modal = mock.Mock(spec=clouds.Modal)
    mock_modal.canonical_name.return_value = 'modal'

    with mock.patch(
            'sky.utils.controller_utils.sky_check.'
            'get_cached_enabled_clouds_or_refresh',
            return_value=[mock_modal]), mock.patch(
                'sky.utils.controller_utils.storage_lib.'
                'get_cached_enabled_storage_cloud_names_or_refresh',
                return_value=['huggingface']):
        commands = (
            controller_utils._get_cloud_dependencies_installation_commands(
                controller_utils.Controllers.from_type(controller_type)))

    packages = _packages_passed_to_uv(commands)
    marked = [p for p in packages if ';' in p]
    assert set(marked) >= {
        'modal>=1.6.0; python_version>="3.10"',
        'huggingface_hub>=1.5; python_version>="3.10"',
        'huggingface_hub>=1.5,<1.9; python_version<"3.10"',
    }
    for package in packages:
        requirements.Requirement(package)  # Raises if uv could not parse it.


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_vast_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only Vast enabled."""

    mock_vast = mock.Mock(spec=clouds.Vast)
    mock_vast.canonical_name.return_value = 'vast'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_vast]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include Vast dependencies
    combined_commands = ' '.join(commands)
    assert 'Vast' in combined_commands
    assert 'vastai_sdk' in combined_commands


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_nebius_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only Nebius enabled."""

    mock_nebius = mock.Mock(spec=clouds.Nebius)
    mock_nebius.canonical_name.return_value = 'nebius'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_nebius]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include Nebius dependencies
    combined_commands = ' '.join(commands)
    assert 'Nebius' in combined_commands
    assert 'nebius profile create' in combined_commands


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_get_cloud_dependencies_installation_commands_cudo_only(
        controller_type: str, monkeypatch):
    """Test dependencies installation with only Cudo enabled."""

    mock_cudo = mock.Mock(spec=clouds.Cudo)
    mock_cudo.canonical_name.return_value = 'cudo'

    def mock_get_cached_enabled_clouds_or_refresh(cloud_capability):
        return [mock_cudo]

    def mock_get_cached_enabled_storage_cloud_names_or_refresh():
        return []

    monkeypatch.setattr(
        'sky.utils.controller_utils.sky_check.get_cached_enabled_clouds_or_refresh',
        mock_get_cached_enabled_clouds_or_refresh)
    monkeypatch.setattr(
        'sky.utils.controller_utils.storage_lib.get_cached_enabled_storage_cloud_names_or_refresh',
        mock_get_cached_enabled_storage_cloud_names_or_refresh)

    controller = controller_utils.Controllers.from_type(controller_type)
    commands = controller_utils._get_cloud_dependencies_installation_commands(
        controller)

    # Should include Cudo dependencies
    combined_commands = ' '.join(commands)
    assert 'cudoctl' in combined_commands


def _controller_config(consolidated, user_config, monkeypatch):
    """The config a jobs controller gets for `user_config`."""
    monkeypatch.setattr(
        'sky.utils.controller_utils._get_cloud_dependencies_installation_commands',
        lambda controller: [])
    monkeypatch.setattr('sky.utils.controller_utils.is_jobs_consolidation_mode',
                        lambda: consolidated)
    controller = controller_utils.Controllers.from_type('jobs')
    result = controller_utils.shared_controller_vars_to_fill(
        controller, '/remote/path/to/config', user_config)
    saved_config = yaml_utils.read_yaml(result['local_user_config_path'])
    os.unlink(result['local_user_config_path'])
    return saved_config


@pytest.mark.parametrize('consolidated', [False, True])
def test_controller_config_workspace_names(consolidated: bool, monkeypatch):
    """A dedicated controller (maybe an older wheel) gets no workspace names.
    A consolidated one (same version as the server) keeps them, so its config
    matches the server's. Both hold the active workspace as its id."""
    saved_config = _controller_config(
        consolidated, {
            'active_workspace': 'team-a',
            'workspaces': {
                'team-a': {
                    'name': 'proj-a',
                    'private': False
                }
            },
        }, monkeypatch)

    expected = {'private': False}
    if consolidated:
        expected['name'] = 'proj-a'
    assert saved_config['workspaces'] == {'team-a': expected}
    assert saved_config['active_workspace'] == 'team-a'
    assert 'active_workspace_id' not in saved_config


@pytest.mark.parametrize('consolidated', [False, True])
def test_controller_config_pins_id_for_policy_set_name(consolidated: bool,
                                                       monkeypatch):
    """An admin policy may set `active_workspace` to a name; the controller
    gets the id in either mode."""
    saved_config = _controller_config(
        consolidated, {
            'active_workspace': 'proj-a',
            'workspaces': {
                'ws-0123456789ab': {
                    'name': 'proj-a'
                },
                'team-b': {}
            },
        }, monkeypatch)

    assert saved_config['active_workspace'] == 'ws-0123456789ab'


@pytest.mark.parametrize('consolidated', [False, True])
def test_controller_config_keeps_an_id_over_a_clashing_name(
        consolidated: bool, monkeypatch):
    """A hand edit named another workspace after the active workspace's id;
    the replayed config still holds that id."""
    saved_config = _controller_config(
        consolidated, {
            'active_workspace': 'team-a',
            'workspaces': {
                'team-a': {
                    'name': 'archive'
                },
                'ws-0123456789ab': {
                    'name': 'team-a'
                }
            },
        }, monkeypatch)

    assert saved_config['active_workspace'] == 'team-a'
    with skypilot_config.replace_skypilot_config_in_process(
            config_utils.Config(saved_config)):
        assert skypilot_config.get_active_workspace() == 'team-a'


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_shared_controller_vars_to_fill(controller_type: str, monkeypatch):
    """Test that api_server config is removed from user config sent to controller."""
    from sky.utils import yaml_utils

    def mock_get_cloud_dependencies_installation_commands(controller):
        return ['echo "Installing dependencies"']

    monkeypatch.setattr(
        'sky.utils.controller_utils._get_cloud_dependencies_installation_commands',
        mock_get_cloud_dependencies_installation_commands)

    controller = controller_utils.Controllers.from_type(controller_type)

    user_config = {
        'api_server': {
            'endpoint': 'http://example.com:8080',
            'service_account_token': 'sky_test_token_123'
        },
        'admin_policy': '/path/to/admin/policy',
        'allowed_contexts': ['context1', 'context2'],
        'jobs': {
            'controller': {
                'resources': {
                    'cpus': '8+'
                }
            }
        }
    }

    result = controller_utils.shared_controller_vars_to_fill(
        controller, '/remote/path/to/config', user_config.copy())

    local_config_path = result['local_user_config_path']
    assert local_config_path is not None

    saved_config = yaml_utils.read_yaml(local_config_path)

    # Verify that api_server, admin_policy, and allowed_contexts are removed
    assert 'api_server' not in saved_config
    assert 'admin_policy' not in saved_config
    assert 'allowed_contexts' not in saved_config

    # Verify that other config is preserved
    assert 'jobs' in saved_config
    assert saved_config['jobs']['controller']['resources']['cpus'] == '8+'

    os.unlink(local_config_path)


# ---------------------------------------------------------------------------
# Tests for the SKYPILOT_CONFIG env / file_mount consistency fix.
#
# Bug: previously, the SKYPILOT_CONFIG env var on the controller was set
# whenever `skypilot_config.loaded()` was True (i.e. the API server itself
# had any config). But the file that env var pointed to was only file_mount'd
# when `local_user_config` was non-empty. If admin_policy returned an empty
# dict (or no admin_policy was set and the API server's config happened to
# load from an empty file), the env var would point to a path that was
# never created — controller process would FileNotFoundError on startup.
#
# Fix: gate the env var on the same condition that gates the file_mount —
# `local_user_config_path is not None`. These tests pin that contract.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_skypilot_config_env_set_when_local_config_present(
        controller_type: str, monkeypatch):
    from sky import skypilot_config

    monkeypatch.setattr(
        'sky.utils.controller_utils._get_cloud_dependencies_installation_commands',
        lambda controller: [])

    controller = controller_utils.Controllers.from_type(controller_type)
    user_config = {'jobs': {'controller': {'resources': {'cpus': '8+'}}}}

    result = controller_utils.shared_controller_vars_to_fill(
        controller, '/remote/path/config.yaml', user_config.copy())

    # local_user_config non-empty → tempfile written, file_mount populated.
    assert result['local_user_config_path'] is not None
    # And SKYPILOT_CONFIG env points to the file_mount target on the
    # controller side.
    env_vars = result['controller_envs']
    assert env_vars[skypilot_config.ENV_VAR_SKYPILOT_CONFIG] == (
        '/remote/path/config.yaml')

    os.unlink(result['local_user_config_path'])


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_skypilot_config_env_NOT_set_when_local_config_empty(
        controller_type: str, monkeypatch):
    """Regression test: even if the API server's own config is loaded
    (skypilot_config.loaded() is True), if the config we're passing to the
    controller is empty, we MUST NOT set SKYPILOT_CONFIG — otherwise the
    controller process tries to read a non-existent file and crashes."""
    from sky import skypilot_config

    monkeypatch.setattr(
        'sky.utils.controller_utils._get_cloud_dependencies_installation_commands',
        lambda controller: [])
    # Force the API server's own skypilot_config to look "loaded" — this
    # used to be the gating condition and would incorrectly set the env
    # even when the controller-side config is empty.
    monkeypatch.setattr('sky.skypilot_config.loaded', lambda: True)

    controller = controller_utils.Controllers.from_type(controller_type)

    result = controller_utils.shared_controller_vars_to_fill(
        controller, '/remote/path/config.yaml', {})

    # Empty local_user_config → no tempfile, no file_mount.
    assert result['local_user_config_path'] is None
    # And critically: no SKYPILOT_CONFIG env on the controller (which would
    # otherwise point at a path that file_mounts won't materialize).
    env_vars = result['controller_envs']
    assert skypilot_config.ENV_VAR_SKYPILOT_CONFIG not in env_vars


def _run_controller_cluster_name_refresh_test(controller_type: str):
    """Helper function to run in subprocess to avoid module pollution."""
    import importlib
    from unittest import mock

    from sky.utils import common
    from sky.utils import controller_utils

    stale_hash = 'def456'
    with mock.patch('sky.utils.common_utils.get_user_hash',
                    return_value=stale_hash):
        # Reload modules to simulate server startup.
        importlib.reload(common)
        importlib.reload(controller_utils)

        controller = controller_utils.Controllers.from_type(controller_type)
        prefix = (common.JOB_CONTROLLER_PREFIX if controller_type == 'jobs' else
                  common.SKY_SERVE_CONTROLLER_PREFIX)

        # cluster_name should contain the stale hash at this point.
        expected_stale_name = f'{prefix}{stale_hash}'
        assert controller.value.cluster_name == expected_stale_name, (
            f'Expected {expected_stale_name}, got {controller.value.cluster_name}'
        )

        # Simulate server startup: _init_or_restore_server_user_hash reads
        # the correct hash from db, writes to disk, and calls
        # refresh_server_id().
        correct_hash = 'abc123'
        with mock.patch('sky.utils.common_utils.get_user_hash',
                        return_value=correct_hash):
            common.refresh_server_id()

            # cluster_name should now return the updated value.
            expected_correct_name = f'{prefix}{correct_hash}'
            assert controller.value.cluster_name == expected_correct_name, (
                f'Expected {expected_correct_name}, got {controller.value.cluster_name}'
            )


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_controller_cluster_name_refresh(controller_type: str):
    """Test controller cluster name is evaluated dynamically, not only at import time.

    Scenario:
    1. At module import: user_hash on disk is "stale" (e.g., def456)
    2. Server startup: reads correct hash from db (e.g., abc123), writes to disk,
       calls refresh_server_id()
    3. cluster_name property should return the updated value, not the stale one
    """
    # Run in subprocess to avoid module pollution from importlib.reload().
    proc = multiprocessing.Process(
        target=_run_controller_cluster_name_refresh_test,
        args=(controller_type,))
    proc.start()
    proc.join()
    assert proc.exitcode == 0, f'Subprocess test failed with exit code {proc.exitcode}'


def _run_controller_cluster_name_client_side_test(controller_type: str):
    """Helper function to run in subprocess to avoid module pollution."""
    import importlib
    from unittest import mock

    from sky.utils import common
    from sky.utils import controller_utils

    client_hash = 'def456'
    with mock.patch('sky.utils.common_utils.get_user_hash',
                    return_value=client_hash):
        # Reload modules to get the mock hash.
        importlib.reload(common)
        importlib.reload(controller_utils)

        controller = controller_utils.Controllers.from_type(controller_type)
        prefix = (common.JOB_CONTROLLER_PREFIX if controller_type == 'jobs' else
                  common.SKY_SERVE_CONTROLLER_PREFIX)

        # Initially, cluster_name uses client's hash.
        expected_client_name = f'{prefix}{client_hash}'
        assert controller.value.cluster_name == expected_client_name
        assert controller.value._cluster_name_from_server is None

        # Server has a different hash - client receives the actual controller
        # name.
        server_hash = 'abc123'
        actual_controller_name = f'{prefix}{server_hash}'

        # Client calls from_name() with the server-provided name.
        # This happens when client receives cluster info from server.
        controller = controller_utils.Controllers.from_name(
            actual_controller_name, expect_exact_match=False)

        # Should have the server-provided name set.
        assert controller.value.cluster_name == actual_controller_name, (
            f'Expected {actual_controller_name}, got {controller.value.cluster_name}'
        )

        # Clean up.
        controller.value._cluster_name_from_server = None


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_controller_cluster_name_client_side(controller_type: str):
    """Test client-side cluster name caching when receiving name from server.

    Runs in subprocess to avoid module pollution from importlib.reload().

    This test verifies client-side behavior where the client may not know
    the exact controller name (because it doesn't have the server's user hash).
    When from_name() is called with the actual controller name from the server,
    it should save it using set_cluster_name_from_server().
    """
    # Run in subprocess to avoid module pollution from importlib.reload().
    proc = multiprocessing.Process(
        target=_run_controller_cluster_name_client_side_test,
        args=(controller_type,))
    proc.start()
    proc.join()
    assert proc.exitcode == 0, f'Subprocess test failed with exit code {proc.exitcode}'


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_controller_envs_forward_usage_run_id(controller_type: str,
                                              monkeypatch):
    """The client's usage run id is forwarded into controller_envs.

    Regression test for the consolidation-mode bug where a single
    controller process serves many jobs and so cannot rely on its own
    usage_lib.messages.usage singleton to identify which client run a
    worker cluster's heartbeat belongs to.
    """
    from sky.usage import constants as usage_constants

    def mock_get_cloud_dependencies_installation_commands(controller):
        return ['echo "Installing dependencies"']

    monkeypatch.setattr(
        'sky.utils.controller_utils._get_cloud_dependencies_installation_commands',
        mock_get_cloud_dependencies_installation_commands)
    monkeypatch.setenv(usage_constants.USAGE_RUN_ID_ENV_VAR, 'client-run-xyz')

    controller = controller_utils.Controllers.from_type(controller_type)
    result = controller_utils.shared_controller_vars_to_fill(
        controller, '/remote/path/to/config', {})

    envs = result['controller_envs']
    assert envs.get(usage_constants.USAGE_RUN_ID_ENV_VAR) == 'client-run-xyz'

    if 'local_user_config_path' in result and result['local_user_config_path']:
        os.unlink(result['local_user_config_path'])


@pytest.mark.parametrize('controller_type', ['jobs', 'serve'])
def test_controller_envs_skip_unset_usage_run_id(controller_type: str,
                                                 monkeypatch):
    """When the client did not supply a run id, controller_envs omits it
    rather than forwarding an empty string."""
    from sky.usage import constants as usage_constants

    def mock_get_cloud_dependencies_installation_commands(controller):
        return ['echo "Installing dependencies"']

    monkeypatch.setattr(
        'sky.utils.controller_utils._get_cloud_dependencies_installation_commands',
        mock_get_cloud_dependencies_installation_commands)
    monkeypatch.delenv(usage_constants.USAGE_RUN_ID_ENV_VAR, raising=False)

    controller = controller_utils.Controllers.from_type(controller_type)
    result = controller_utils.shared_controller_vars_to_fill(
        controller, '/remote/path/to/config', {})

    envs = result['controller_envs']
    assert usage_constants.USAGE_RUN_ID_ENV_VAR not in envs

    if 'local_user_config_path' in result and result['local_user_config_path']:
        os.unlink(result['local_user_config_path'])


_JOBS_SIGNAL_CONST = (
    'sky.jobs.constants.JOBS_CONSOLIDATION_RELOADED_SIGNAL_FILE')


class TestIsJobsConsolidationMode:
    """Tests for controller_utils.is_jobs_consolidation_mode.

    Shared helper behind both sky/jobs/utils.py::is_consolidation_mode() and
    sky/serve/serve_utils.py::is_consolidation_mode(pool=True). Owns:
    - OVERRIDE_CONSOLIDATION_MODE env short-circuit.
    - Signal-file read (source of truth).
    - Config-vs-signal restart warning (server only).
    - Jobs validator call against intent (server only).
    - Optional extra_validator call (e.g. pool-specific warnings).
    """

    def setup_method(self):
        (controller_utils._effective_jobs_consolidation_with_warnings.
         cache_clear())

    def test_override_env_short_circuits_to_true(self, monkeypatch, tmp_path):
        """OVERRIDE_CONSOLIDATION_MODE forces True without reading signal file
        or config. Used inside the controller process itself."""
        monkeypatch.setenv('IS_SKYPILOT_JOB_CONTROLLER', '1')
        signal_file = tmp_path / 'signal'  # does not exist
        with mock.patch(_JOBS_SIGNAL_CONST, str(signal_file)), \
             mock.patch('sky.utils.controller_utils.skypilot_config'
                       ) as mock_config, \
             mock.patch('sky.utils.controller_utils.'
                        'warn_jobs_consolidation_mode_intent') as mock_validate:
            assert controller_utils.is_jobs_consolidation_mode() is True
            mock_config.get_nested.assert_not_called()
            mock_validate.assert_not_called()

    @pytest.mark.parametrize('signal_exists', [True, False])
    def test_without_server_env_reads_signal_only(self, monkeypatch,
                                                  signal_exists, tmp_path):
        """Without IS_SKYPILOT_SERVER, no config reads or validator calls.
        Matches the behavior for CLI-only callers and inside controllers."""
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)
        monkeypatch.delenv('IS_SKYPILOT_JOB_CONTROLLER', raising=False)
        signal_file = tmp_path / 'signal'
        if signal_exists:
            signal_file.touch()
        with mock.patch(_JOBS_SIGNAL_CONST, str(signal_file)), \
             mock.patch('sky.utils.controller_utils.skypilot_config'
                       ) as mock_config, \
             mock.patch('sky.utils.controller_utils.'
                        'warn_jobs_consolidation_mode_intent') as mock_validate:
            assert (controller_utils.is_jobs_consolidation_mode() is
                    signal_exists)
            mock_config.get_nested.assert_not_called()
            mock_validate.assert_not_called()

    @pytest.mark.parametrize(
        'signal_exists,config_value,expected_effective,expected_warn,'
        'expected_validator_arg',
        [
            # Deploy-mode auto-enable regression: signal on, config None.
            # Previously diverged between readers; now helper is the single
            # source of truth.
            (True, None, True, False, True),
            (False, None, False, False, False),
            # Config matches signal: no restart warning. Validator runs
            # against config (intent).
            (True, True, True, False, True),
            (False, False, False, False, False),
            # Config disagrees with signal: restart warning fires. Validator
            # runs against config (intent) so user sees warnings that apply
            # post-restart.
            (True, False, True, True, False),
            (False, True, False, True, True),
        ])
    def test_server_path_warns_and_validates(self, monkeypatch, tmp_path,
                                             signal_exists, config_value,
                                             expected_effective, expected_warn,
                                             expected_validator_arg):
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.delenv('IS_SKYPILOT_JOB_CONTROLLER', raising=False)
        signal_file = tmp_path / 'signal'
        if signal_exists:
            signal_file.touch()
        with mock.patch(_JOBS_SIGNAL_CONST, str(signal_file)), \
             mock.patch('sky.utils.controller_utils.skypilot_config'
                       ) as mock_config, \
             mock.patch(
                 'sky.utils.controller_utils.'
                 'warn_jobs_consolidation_mode_intent') as mock_validate, \
             mock.patch('sky.utils.controller_utils.logger') as mock_logger:
            mock_config.get_nested.return_value = config_value
            assert (controller_utils.is_jobs_consolidation_mode() is
                    expected_effective)
            mock_config.get_nested.assert_called_once_with(
                ('jobs', 'controller', 'consolidation_mode'),
                default_value=None)
            mock_validate.assert_called_once_with(expected_validator_arg)
            assert mock_logger.warning.called is expected_warn

    def test_extra_validator_called_with_arg(self, monkeypatch, tmp_path):
        """extra_validator receives the same intent arg as the jobs validator.
        Used by pool reader to warn about leftover pools."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.delenv('IS_SKYPILOT_JOB_CONTROLLER', raising=False)
        signal_file = tmp_path / 'signal'
        signal_file.touch()
        extra = mock.Mock()
        with mock.patch(_JOBS_SIGNAL_CONST, str(signal_file)), \
             mock.patch('sky.utils.controller_utils.skypilot_config'
                       ) as mock_config, \
             mock.patch('sky.utils.controller_utils.'
                        'warn_jobs_consolidation_mode_intent'):
            # Config False disagrees with signal-on — intent arg is False.
            mock_config.get_nested.return_value = False
            controller_utils.is_jobs_consolidation_mode(extra_validator=extra)
            extra.assert_called_once_with(False)

    def test_extra_validator_skipped_without_server_env(self, monkeypatch,
                                                        tmp_path):
        """extra_validator is only invoked when on the API server (intent
        arg is meaningful). Skip off-server to match jobs validator behavior."""
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)
        monkeypatch.delenv('IS_SKYPILOT_JOB_CONTROLLER', raising=False)
        signal_file = tmp_path / 'signal'
        extra = mock.Mock()
        with mock.patch(_JOBS_SIGNAL_CONST, str(signal_file)):
            controller_utils.is_jobs_consolidation_mode(extra_validator=extra)
            extra.assert_not_called()


# ---------------------------------------------------------------------------
# download_and_stream_job_log
# ---------------------------------------------------------------------------

_MARKER = log_lib.LOG_FILE_START_STREAMING_AT  # 'Waiting for task resources on '


def _backend_with_run_log(run_log_bytes: bytes, tmp_path):
    """Build a fake backend whose sync_down_logs yields a dir with run.log.

    Returns (backend, handle, local_dir). The run.log is written with raw
    bytes so tests control '\\r' vs '\\n' exactly.
    """
    synced_dir = os.path.join(str(tmp_path), 'synced')
    os.makedirs(synced_dir, exist_ok=True)
    with open(os.path.join(synced_dir, 'run.log'), 'wb') as f:
        f.write(run_log_bytes)
    backend = mock.MagicMock()
    backend.sync_down_logs.return_value = {'cluster': synced_dir}
    handle = mock.MagicMock()
    local_dir = os.path.join(str(tmp_path), 'managed_logs')
    return backend, handle, local_dir


def test_download_and_stream_job_log_persists_before_reprint(tmp_path):
    """on_downloaded must fire with the run.log path BEFORE the log is
    re-streamed into the controller log.

    The jobs controller uses this callback to persist local_log_file
    immediately so the dashboard can serve logs without waiting for the
    (potentially minutes-long) re-stream.
    """
    run_log = (b'boilerplate-before-marker\n' + _MARKER.encode() +
               b'42 nodes.\n'
               b'REPRINT-CONTENT-SENTINEL\n')
    backend, handle, local_dir = _backend_with_run_log(run_log, tmp_path)

    seen: Dict[str, Any] = {}
    captured = io.StringIO()

    def on_downloaded(path: str) -> None:
        seen['path'] = path
        # Snapshot what has been written to the controller log so far: the
        # re-stream must NOT have run yet at callback time.
        seen['stdout_at_callback'] = captured.getvalue()

    with contextlib.redirect_stdout(captured):
        result = controller_utils.download_and_stream_job_log(
            backend, handle, local_dir, on_downloaded=on_downloaded)

    out = captured.getvalue()
    # Callback fired with the synced run.log path, and that is the return val.
    assert seen.get('path') is not None
    assert seen['path'].endswith(os.path.join('synced', 'run.log'))
    assert result == seen['path']
    # Callback fired BEFORE the re-stream emitted the post-marker content.
    assert 'REPRINT-CONTENT-SENTINEL' not in seen['stdout_at_callback']
    # The re-stream did eventually emit the post-marker content...
    assert 'REPRINT-CONTENT-SENTINEL' in out
    # ...but filtered out the pre-marker boilerplate.
    assert 'boilerplate-before-marker' not in out


def test_download_and_stream_job_log_does_not_split_on_carriage_return(
        tmp_path):
    r"""Carriage-return progress output must not be split / translated.

    With the universal-newline default, every '\r' is treated as a line
    boundary, exploding a multi-GB log (e.g. `aws s3 cp` progress) into
    millions of lines and making the re-stream take minutes. The re-stream
    opens the log with newline='\n' so it splits only on '\n'.
    """
    # One real ('\n') line after the marker, holding 3 '\r' progress updates.
    run_log = (_MARKER.encode() + b'8 nodes.\n'
               b'prog-a\rprog-b\rprog-c\n')
    backend, handle, local_dir = _backend_with_run_log(run_log, tmp_path)

    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        controller_utils.download_and_stream_job_log(backend, handle, local_dir)
    out = captured.getvalue()

    # The carriage returns are preserved verbatim. Pre-fix (universal
    # newlines) this would have been emitted as 'prog-a\nprog-b\nprog-c\n'.
    assert 'prog-a\rprog-b\rprog-c\n' in out


def test_download_and_stream_job_log_stream_to_console_false(tmp_path):
    """With stream_to_console=False the log is synced and persisted but not
    copied into the controller log."""
    run_log = (_MARKER.encode() + b'1 nodes.\n'
               b'REPRINT-CONTENT-SENTINEL\n')
    backend, handle, local_dir = _backend_with_run_log(run_log, tmp_path)

    called = []
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        result = controller_utils.download_and_stream_job_log(
            backend,
            handle,
            local_dir,
            on_downloaded=called.append,
            stream_to_console=False)

    assert result is not None
    assert result.endswith(os.path.join('synced', 'run.log'))
    assert called == [result]
    assert 'REPRINT-CONTENT-SENTINEL' not in captured.getvalue()


def test_download_and_stream_job_log_no_logs_returns_none(tmp_path):
    """When sync_down_logs finds nothing, return None and never call back."""
    backend = mock.MagicMock()
    backend.sync_down_logs.return_value = {}
    handle = mock.MagicMock()
    local_dir = os.path.join(str(tmp_path), 'managed_logs')

    called = []
    result = controller_utils.download_and_stream_job_log(
        backend, handle, local_dir, on_downloaded=lambda p: called.append(p))

    assert result is None
    assert not called


def test_shared_bucket_prefix_scopes_workspace():
    """Shared-bucket keys include the workspace so IAM can enforce RBAC."""
    prefix = controller_utils._shared_bucket_workspace_prefix(None, 'team-a')
    assert prefix == 'workspaces/team-a'

    prefixed = controller_utils._shared_bucket_workspace_prefix(
        'custom/root', 'team_b1')
    assert prefixed == 'custom/root/workspaces/team_b1'

    trimmed = controller_utils._shared_bucket_workspace_prefix(
        'custom/root/', 'default')
    assert trimmed == 'custom/root/workspaces/default'


def test_shared_bucket_prefix_maps_legacy_workspace_names():
    """Workspaces that predate the name rule still get their own prefix.

    The segment is a slug plus a hash of the exact name, joined by '.', which
    no valid name contains, so it is one path segment that collides neither
    with a valid name nor with another legacy name.
    """
    segment = controller_utils._workspace_bucket_segment
    assert segment('Research') == 'research.979d6300'
    assert segment('RESEARCH') == 'research.dd7c11fb'
    # A path separator cannot widen the IAM prefix.
    assert segment('ml/prod') == 'ml-prod.c0f7bb6f'
    assert segment('ml.prod') == 'ml-prod.b348490e'
    assert segment('///') == 'ws.732c4e97'
    assert segment('A' * 60) == 'a' * 32 + '.' + segment('A' * 60)[-8:]

    assert controller_utils._shared_bucket_workspace_prefix(
        'custom/root', 'ml/prod') == 'custom/root/workspaces/ml-prod.c0f7bb6f'


def test_shared_bucket_prefix_keeps_valid_workspace_names():
    """Valid names are used as-is, so the layout for them never changes."""
    for name in ('default', 'team-a', 'team_b1', 'a', 'x' * 60):
        assert controller_utils._workspace_bucket_segment(name) == name


def test_shared_bucket_upload_paths_are_scoped_per_workspace(
        tmp_path, monkeypatch):
    """Workdir, directory, and file uploads use the active workspace prefix.

    Two workspaces sharing one bucket must not produce the same object keys.
    """
    workdir = tmp_path / 'workdir'
    workdir.mkdir()
    (workdir / 'main.py').write_text('print(1)\n')
    folder = tmp_path / 'folder'
    folder.mkdir()
    (folder / 'data.txt').write_text('data\n')
    one_file = tmp_path / 'one.txt'
    one_file.write_text('file\n')

    blob = mock.Mock()
    blob.file_mounts_tmp_dir.return_value = str(tmp_path / 'blob')
    monkeypatch.setattr(controller_utils.bs, 'get_blob_storage', lambda: blob)
    monkeypatch.setattr(controller_utils, '_generate_run_uuid',
                        lambda: 'run12345')

    def _bucket_only(keys, default_value, override_configs=None):
        del override_configs  # patched get_nested; only the jobs bucket is stubbed
        if keys == ('jobs', 'bucket'):
            return 'gs://file-mounts-bucket'
        return default_value

    monkeypatch.setattr(controller_utils.skypilot_config, 'get_nested',
                        _bucket_only)
    monkeypatch.setattr(controller_utils.storage_lib,
                        'get_cached_enabled_storage_cloud_names_or_refresh',
                        lambda: ['GCP'])

    class _RecordingStorage:
        """Stand-in that records the object key and skips the cloud upload."""

        def __init__(self, **kwargs):
            self.name = kwargs['name']
            self.source = kwargs['source']
            self.mode = kwargs['mode']
            self.persistent = kwargs['persistent']
            self.force_delete = False
            self.bucket_sub_path = kwargs['_bucket_sub_path']
            self.stores = {
                storage_lib.StoreType.GCS: mock.Mock(spec=storage_lib.GcsStore)
            }

    monkeypatch.setattr(controller_utils.storage_lib, 'Storage',
                        _RecordingStorage)

    paths_by_workspace = {}
    file_urls_by_workspace = {}
    for workspace in ('team-a', 'team-b'):
        task = task_lib.Task(
            workdir=str(workdir),
            file_mounts={
                '/remote/folder': str(folder),
                '/remote/one.txt': str(one_file),
            },
        )
        monkeypatch.setattr(task, 'sync_storage_mounts', lambda: None)
        with skypilot_config.local_active_workspace_ctx(workspace):
            controller_utils.maybe_translate_local_file_mounts_and_sync_up(
                task, 'jobs')
        mounts = task.storage_mounts
        paths_by_workspace[workspace] = {
            path: storage.bucket_sub_path for path, storage in mounts.items()
        }
        file_urls_by_workspace[workspace] = task.file_mounts['/remote/one.txt']

    run = 'job-run12345'
    for workspace, paths in paths_by_workspace.items():
        prefix = f'workspaces/{workspace}/{run}'
        assert paths[constants.SKY_REMOTE_WORKDIR] == f'{prefix}/workdir'
        assert paths['/remote/folder'] == f'{prefix}/local-file-mounts/0'
        tmp_dir = constants.FILE_MOUNTS_REMOTE_TMP_DIR.format('jobs')
        assert paths[tmp_dir] == f'{prefix}/tmp-files'
        assert file_urls_by_workspace[workspace] == (
            f'gs://file-mounts-bucket/{prefix}/tmp-files/file-0')

    assert paths_by_workspace['team-a'] != paths_by_workspace['team-b']


@pytest.mark.parametrize('name', [
    'sky-jobs-controller-attacker',
    'sky-serve-controller-attacker',
    'sky-jobs-controller-a_b',
])
def test_rejected_controller_name_does_not_replace_the_real_one(
        name, monkeypatch):
    """API-server workers are reused across requests: a rejected name must not
    become the controller name the next `jobs launch` in that worker uses."""
    controllers = (controller_utils.Controllers.JOBS_CONTROLLER,
                   controller_utils.Controllers.SKY_SERVE_CONTROLLER)
    for controller in controllers:
        # Restored on teardown even if the guard does overwrite it.
        monkeypatch.setattr(controller.value, '_cluster_name_from_server',
                            controller.value._cluster_name_from_server)
    real_names = [c.value.cluster_name for c in controllers]

    with pytest.raises(exceptions.NotSupportedError, match=name):
        controller_utils.check_cluster_name_not_controller(name)

    assert [c.value.cluster_name for c in controllers] == real_names
