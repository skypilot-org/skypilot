"""Tests for Slurm cloud implementation."""

import itertools
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
from unittest.mock import call
from unittest.mock import patch
import unittest.mock as mock

import jsonschema
import pytest

from sky import clouds
from sky import exceptions
from sky import models
from sky import optimizer
from sky import resources as resources_lib
from sky import skypilot_config
from sky.adaptors import slurm
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.catalog import slurm_catalog
from sky.clouds import slurm as slurm_cloud
from sky.provision import common
from sky.provision.slurm import instance as slurm_instance
from sky.provision.slurm import utils as slurm_utils
from sky.skylet import constants
from sky.utils import config_utils
from sky.utils import resources_utils
from sky.utils import schemas
from sky.utils import yaml_utils

# Before any test patches it: some tests run the real check on a mocked client.
_REAL_RELEASE_IF_REQUEST_KEPT = slurm_instance._release_if_request_kept


class TestStopFeatureSupport:
    """Tests dynamic stop/autostop support for Slurm resources."""

    @pytest.mark.parametrize(
        'image_id,pyxis_enabled,stop_supported',
        [
            ('ubuntu:24.04', True, True),
            ('ubuntu:24.04', False, False),
            (None, True, False),
        ],
    )
    def test_requires_container_and_pyxis(self, image_id, pyxis_enabled,
                                          stop_supported):
        resources = mock.MagicMock()
        resources.region = 'my-cluster'
        resources.extract_docker_image.return_value = image_id

        with patch('sky.clouds.slurm.slurm_utils.check_pyxis_enabled',
                   return_value=pyxis_enabled), \
             patch('sky.clouds.slurm.slurm_utils.check_fuse_enabled',
                   return_value=False):
            unsupported = slurm_cloud.Slurm._unsupported_features_for_resources(
                resources)

        assert ((clouds.CloudImplementationFeatures.STOP
                 not in unsupported) == stop_supported)
        # Autostop gates on the same container + Pyxis conditions as stop.
        assert ((clouds.CloudImplementationFeatures.AUTOSTOP
                 not in unsupported) == stop_supported)

    def test_autostop_is_dynamic_not_statically_unsupported(self):
        assert (clouds.CloudImplementationFeatures.AUTOSTOP
                in slurm_cloud.Slurm._DYNAMICALLY_CHECKED_FEATURES)


class TestGetSubmitUser:

    @pytest.mark.parametrize('cluster_scoped', [False, True])
    def test_mapped_user_with_plus(self, cluster_scoped):
        mapping = {'alice@example.com': 'alice+lab'}
        cluster_config = {'username_map': mapping} if cluster_scoped else {}
        global_mapping = {} if cluster_scoped else mapping
        config = {
            'slurm': {
                'submit_as_user': True,
                'username_map': global_mapping,
                'cluster_configs': {
                    'my-cluster': cluster_config
                },
            }
        }
        jsonschema.validate(config, schemas.get_config_schema())
        nested = {
            ('slurm', 'username_map'): global_mapping,
            ('slurm', 'cluster_configs', 'my-cluster'): cluster_config,
        }
        with patch.object(skypilot_config, 'get_nested',
                          side_effect=lambda keys, **_: nested[keys]), \
             patch.object(skypilot_config, 'get_effective_region_config',
                          return_value=True), \
             patch('sky.provision.slurm.utils.common_utils.get_current_user',
                   return_value=models.User(id='human',
                                            name='alice@example.com')):
            assert slurm_utils.get_submit_user('my-cluster') == 'alice+lab'

    def test_config_is_server_managed(self):
        key = ('slurm', 'submit_as_user')
        assert key in constants.SKIPPED_CLIENT_OVERRIDE_KEYS

    @pytest.mark.parametrize('user_name,expected', [
        ('alice@example.com', 'alice'),
        ('alice', 'alice'),
        ('alice.ml@example.com', 'alice.ml'),
        ('alice+ml@example.com', 'alice+ml'),
    ])
    @patch('sky.provision.slurm.utils.common_utils.get_current_user')
    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config')
    def test_enabled(self, mock_get_config, mock_get_user, user_name, expected):
        mock_get_config.return_value = True
        mock_get_user.return_value = models.User(id='human', name=user_name)

        assert slurm_utils.get_submit_user('my-cluster') == expected
        mock_get_config.assert_called_once_with(cloud='slurm',
                                                region='my-cluster',
                                                keys=('submit_as_user',),
                                                default_value=False)

    @patch('sky.provision.slurm.utils.common_utils.get_current_user')
    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config')
    def test_disabled(self, mock_get_config, mock_get_user):
        mock_get_config.return_value = False

        assert slurm_utils.get_submit_user('my-cluster') is None
        mock_get_user.assert_not_called()

    @pytest.mark.parametrize('user_name', [
        '@example.com',
        'Alice@example.com',
        'alice;ml@example.com',
        '-alice@example.com',
    ])
    @patch('sky.provision.slurm.utils.common_utils.get_current_user')
    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config',
           return_value=True)
    def test_invalid_unix_user_rejected(self, _mock_get_config, mock_get_user,
                                        user_name):
        mock_get_user.return_value = models.User(id='human', name=user_name)

        with pytest.raises(ValueError, match='valid Unix user'):
            slurm_utils.get_submit_user('my-cluster')


class TestSlurmClientSubmitUser:

    @patch('sky.adaptors.slurm.command_runner.SlurmLoginNodeCommandRunner')
    def test_passes_submit_user_to_login_runner(self, mock_runner_class):
        runner = mock_runner_class.return_value
        runner.run.return_value = (0, '', '')
        runner.get_remote_home_dir.return_value = '/home/alice'

        client = slurm.SlurmClient(ssh_host='login.example.com',
                                   ssh_port=22,
                                   ssh_user='ubuntu',
                                   ssh_key='/root/.ssh/key',
                                   slurm_user='alice')

        assert client.get_remote_home_dir() == '/home/alice'
        mock_runner_class.assert_called_once_with(('login.example.com', 22),
                                                  'ubuntu',
                                                  '/root/.ssh/key',
                                                  ssh_proxy_command=None,
                                                  ssh_proxy_jump=None,
                                                  enable_interactive_auth=True,
                                                  disable_identities_only=True,
                                                  slurm_user='alice')


class TestCheckComputeCredentials:
    """The credential check must not impersonate the submit user.

    Sites that enable submit_as_user commonly grant passwordless sudo for
    the submission commands only (sbatch/srun/scancel/squeue), so an
    impersonated read-only probe (sinfo) is denied — and a failed check
    disables the cluster for every consumer of the enabled-clouds cache.
    The check's probes carry no identity requirement, so they run as the
    SSH user (slurm_user=None).
    """

    @patch('sky.clouds.slurm.skypilot_config.get_effective_region_config',
           return_value=None)
    @patch('sky.clouds.slurm.slurm_utils.get_identities_only',
           return_value=True)
    @patch('sky.clouds.slurm.slurm_utils.get_identity_file',
           return_value='/root/.ssh/key')
    @patch('sky.clouds.slurm.Slurm.existing_allowed_clusters',
           return_value=['restricted'])
    @patch('sky.clouds.slurm.slurm_utils.get_slurm_ssh_config')
    @patch('sky.clouds.slurm.slurm.SlurmClient')
    def test_check_runs_as_ssh_user_under_restricted_sudo(
            self, mock_client_class, mock_get_ssh_config, *_mocks):
        mock_get_ssh_config.return_value.lookup.return_value = {
            'hostname': 'login.example.com',
            'port': 22,
            'user': 'svc',
        }

        def make_client(*args, **kwargs):
            del args  # unused
            client = mock.MagicMock()
            if kwargs.get('slurm_user') is not None:
                # Restricted-sudo cluster: any impersonated command is
                # denied, exactly what the check must not depend on.
                client.info.side_effect = RuntimeError(
                    'sudo: a password is required')
            else:
                client.info.return_value = 'PARTITION AVAIL NODES'
                client.get_env.return_value = {'HOME': '/home/svc'}
                client.check_dir_shared_fs.return_value = 'nfs'
            return client

        mock_client_class.side_effect = make_client

        success, ctx2text = slurm_cloud.Slurm._check_compute_credentials()

        assert success
        assert 'enabled' in ctx2text['restricted']
        assert mock_client_class.call_args.kwargs['slurm_user'] is None


class TestSubmitUserDeployVariables:

    @staticmethod
    def _make_deploy_variables(submit_user,
                               ssh_user='root',
                               volume_mounts=None,
                               image_id=None,
                               config_container_mounts=None):
        cloud = slurm_cloud.Slurm()
        resources = mock.MagicMock(unsafe=True)
        resources.zone = 'gpu'
        resources.instance_type = '4CPU--16GB'
        resources.assert_launchable.return_value = resources
        resources.extract_docker_image.return_value = image_id
        resources.cluster_config_overrides = {}

        region = mock.MagicMock()
        region.name = 'my-cluster'
        zone = mock.MagicMock()
        zone.name = 'gpu'
        ssh_config = mock.MagicMock()
        ssh_config.lookup.return_value = {
            'hostname': 'login.example.com',
            'port': '22',
            'user': ssh_user,
            'identityfile': ['/root/.ssh/id_ed25519'],
        }

        def _get_nested(keys, default_value=None, **_):
            if (keys == ('slurm', 'cluster_configs', 'my-cluster',
                         'container_mounts') and
                    config_container_mounts is not None):
                return config_container_mounts
            return default_value

        with patch('sky.clouds.slurm.slurm_utils.get_slurm_ssh_config',
                   return_value=ssh_config), \
             patch('sky.clouds.slurm.slurm_utils.get_submit_user',
                   return_value=submit_user), \
             patch('sky.clouds.slurm.slurm_utils.get_partitions',
                   return_value=['gpu']), \
             patch('sky.clouds.slurm.skypilot_config.get_nested',
                   side_effect=_get_nested), \
             patch('sky.clouds.slurm.skypilot_config.'
                   'get_effective_region_config', return_value=None), \
             patch('sky.clouds.slurm.slurm.SlurmClient'), \
             patch('sky.clouds.slurm.slurm_utils.resolve_sky_base_dir',
                   return_value='/home/testuser'):
            return cloud.make_deploy_resources_variables(
                resources=resources,
                cluster_name=mock.MagicMock(),
                region=region,
                zones=[zone],
                num_nodes=1,
                volume_mounts=volume_mounts)

    def test_new_clusters_get_distinct_snapshot_ids(self):
        first = self._make_deploy_variables('alice')['snapshot_id']
        second = self._make_deploy_variables('alice')['snapshot_id']
        assert re.fullmatch(r'[0-9a-f]{32}', first)
        assert re.fullmatch(r'[0-9a-f]{32}', second)
        assert first != second

    @pytest.mark.parametrize('snapshot_id', [None, 'a' * 32])
    def test_restart_preserves_snapshot_location(self, snapshot_id):
        provider = {'sky_base_dir': '/home/alice'}
        if snapshot_id is not None:
            provider['snapshot_id'] = snapshot_id
        new_provider = dict(provider, snapshot_id='b' * 32)
        restored = backend_utils._replace_yaml_dicts(
            yaml_utils.dump_yaml_str({'provider': new_provider}),
            yaml_utils.dump_yaml_str({'provider': provider}),
            backend_utils._RAY_YAML_KEYS_TO_RESTORE_FOR_BACK_COMPATIBILITY,
            backend_utils._RAY_YAML_KEYS_TO_RESTORE_EXCEPTIONS)
        assert yaml_utils.safe_load(restored)['provider'] == provider

    def test_submit_user_persisted(self):
        deploy_vars = self._make_deploy_variables('alice')

        assert deploy_vars['slurm_user'] == 'alice'

    def test_sky_base_dir_persisted(self):
        deploy_vars = self._make_deploy_variables('alice')

        assert deploy_vars['sky_base_dir'] == '/home/testuser'

    def test_disabled_keeps_default(self):
        deploy_vars = self._make_deploy_variables(None, ssh_user='ubuntu')

        assert deploy_vars['slurm_user'] is None

    def test_submit_user_allows_passwordless_sudo_transport(self):
        deploy_vars = self._make_deploy_variables('alice', ssh_user='ubuntu')

        assert deploy_vars['ssh_user'] == 'ubuntu'
        assert deploy_vars['slurm_user'] == 'alice'

    def test_volume_mounts_serialized(self):
        mount = mock.MagicMock()
        mount.volume_config.config = {'host_path': '/host/data'}
        mount.to_yaml_config.return_value = {
            'path': '/data',
            'volume_name': '',
            'volume_config': {
                'config': {
                    'host_path': '/host/data',
                    'mode': 'ro',
                },
            },
            'is_ephemeral': False,
        }

        deploy_vars = self._make_deploy_variables(None,
                                                  volume_mounts=[mount],
                                                  image_id='ubuntu:22.04')

        assert deploy_vars['slurm_volume_mounts'] == [
            mount.to_yaml_config.return_value
        ]

    @pytest.mark.parametrize(
        'config,image_id,error',
        [
            ({}, 'ubuntu:22.04', r"only supports inline host_path.*'/mnt'"),
            ({
                'host_path': '/host/data'
            }, None, 'require a container image'),
        ],
    )
    def test_volume_mounts_validate_slurm_support(self, config, image_id,
                                                  error):
        mount = mock.MagicMock()
        mount.path = '/mnt'
        mount.volume_config.config = config

        with pytest.raises(ValueError, match=error):
            self._make_deploy_variables(None,
                                        volume_mounts=[mount],
                                        image_id=image_id)

    def test_config_container_mounts_serialized(self):
        deploy_vars = self._make_deploy_variables(
            None,
            image_id='ubuntu:22.04',
            config_container_mounts={
                '/blob': '/data/blob',
                '/scratch': {
                    'host_path': '/nvme/$SLURM_JOB_ID',
                    'mode': 'rw',
                },
            })

        mounts = {
            m['path']: m['volume_config']['config']
            for m in deploy_vars['slurm_volume_mounts']
        }
        assert mounts == {
            '/blob': {
                'host_path': '/data/blob',
                'mode': 'ro',
            },
            '/scratch': {
                'host_path': '/nvme/$SLURM_JOB_ID',
                'mode': 'rw',
            },
        }

    def test_config_container_mounts_yield_to_task_volume(self):
        mount = mock.MagicMock()
        mount.path = '/data'
        mount.volume_config.config = {'host_path': '/host/data'}
        mount.to_yaml_config.return_value = {
            'path': '/data',
            'volume_config': {
                'config': {
                    'host_path': '/host/data',
                    'mode': 'ro',
                },
            },
        }

        deploy_vars = self._make_deploy_variables(
            None,
            volume_mounts=[mount],
            image_id='ubuntu:22.04',
            config_container_mounts={'/data': '/config/data'})

        assert deploy_vars['slurm_volume_mounts'] == [
            mount.to_yaml_config.return_value
        ]

    def test_config_container_mounts_skipped_without_image(self):
        deploy_vars = self._make_deploy_variables(
            None, config_container_mounts={'/blob': '/data/blob'})

        assert deploy_vars['slurm_volume_mounts'] == []


class TestSubmitUserTemplate:

    @pytest.mark.parametrize(
        'slurm_user,transport_user,image_id,expected_ssh_user', [
            ('alice', 'root', None, 'alice'),
            ('alice', 'root', 'ubuntu:22.04', 'root'),
            (None, 'ubuntu', None, 'ubuntu'),
        ])
    def test_persists_submit_user(self, tmp_path, slurm_user, transport_user,
                                  image_id, expected_ssh_user):
        from sky.utils import common_utils
        from sky.utils import yaml_utils

        output_path = tmp_path / 'cluster.yaml'
        common_utils.fill_template(
            'slurm-ray.yml.j2', {
                'slurm_user': slurm_user,
                'ssh_user': transport_user,
                'image_id': image_id,
                'cluster_name_on_cloud': 'test-cluster',
                'num_nodes': 1,
                'slurm_cluster': 'my-cluster',
                'slurm_partition': 'gpu',
                'provision_timeout': 120,
                'sky_base_dir': '/fsx/alice',
                'snapshot_id': 'a' * 32,
                'ssh_hostname': 'login.example.com',
                'ssh_port': 22,
                'slurm_private_key': '/root/.ssh/key',
                'slurm_proxy_command': None,
                'slurm_proxy_jump': None,
                'slurm_identities_only': True,
                'ssh_private_key': '/tmp/sky-key',
                'instance_type': '4CPU--16GB',
                'disk_size': 256,
                'cpus': 4,
                'memory': 16,
                'accelerator_type': None,
                'accelerator_count': 0,
                'sbatch_options': {},
                'slurm_volume_mounts': [{
                    'path': '/data',
                    'volume_name': '',
                    'volume_config': {
                        'config': {
                            'host_path': '/host/data',
                            'mode': 'ro',
                        },
                    },
                    'is_ephemeral': False,
                }],
                'sky_ray_yaml_remote_path': '/tmp/ray.yaml',
                'sky_ray_yaml_local_path': '/tmp/ray.yaml',
                'sky_remote_path': '/tmp/sky',
                'sky_wheel_hash': 'wheel.whl',
                'sky_local_path': '/tmp/sky.whl',
                'credentials': {},
                'initial_setup_commands': [],
                'slurm_sshd_host_key_filename': 'skypilot_host_key',
                'slurm_cluster_name_env_var': 'SKYPILOT_CLUSTER_NAME',
                'setup_sky_dirs_commands': '',
                'conda_installation_commands': '',
                'uv_installation_commands': '',
                'skypilot_wheel_installation_commands': '',
                'copy_skypilot_templates_commands': '',
            }, str(output_path))

        config = yaml_utils.read_yaml(str(output_path))
        if slurm_user is None:
            assert 'slurm_user' not in config['provider']
        else:
            assert config['provider']['slurm_user'] == slurm_user
        assert config['provider']['ssh']['user'] == transport_user
        assert config['provider']['sky_base_dir'] == '/fsx/alice'
        assert config['provider']['snapshot_id'] == 'a' * 32
        if image_id is None:
            assert 'container_image' not in config['provider']
        else:
            assert config['provider']['container_image'] == image_id
        assert config['auth']['ssh_user'] == expected_ssh_user
        assert config['available_node_types']['ray_head_default'][
            'node_config']['volume_mounts'][0]['path'] == '/data'


class TestCheckInstanceFits:
    """Test slurm_utils.check_instance_fits()."""

    node_4cpu_16gb = slurm.NodeInfo(node='node1',
                                    state='idle',
                                    gres='(null)',
                                    cpus=4,
                                    memory_gb=16,
                                    partition='dev*')

    node_2cpu_8gb = slurm.NodeInfo(node='node1',
                                   state='idle',
                                   gres='(null)',
                                   cpus=2,
                                   memory_gb=8,
                                   partition='dev*')

    node_gpu_a10g = slurm.NodeInfo(node='node1',
                                   state='idle',
                                   gres='gpu:a10g:8',
                                   cpus=192,
                                   memory_gb=786,
                                   partition='gpus')

    node_2cpu_8gb_cpus = slurm.NodeInfo(node='node2',
                                        state='idle',
                                        gres='(null)',
                                        cpus=2,
                                        memory_gb=8,
                                        partition='dev*')

    @pytest.mark.parametrize(
        'nodes,instance_type,partition,expected_fits,reason_contains',
        [
            # No accelerators - fits
            ([node_4cpu_16gb], '2CPU--8GB', None, True, None),
            # No accelerators - insufficient resources
            ([node_2cpu_8gb], '4CPU--16GB', None, False, 'Max found: 2 CPUs'),
            # GPU - fits
            ([node_gpu_a10g], '64CPU--256GB--a10g:4', None, True, None),
            # GPU - type not available
            ([node_gpu_a10g
             ], '64CPU--256GB--h100:4', None, False, 'No GPU nodes matching'),
            # Partition filtering with default partition (*) handling
            ([node_2cpu_8gb_cpus], '1CPU--4GB', 'dev', True, None),
            # Resource exists but in different partition
            ([node_2cpu_8gb_cpus
             ], '2CPU--8GB', 'different_partition', False, 'No nodes found'),
        ])
    @patch('sky.provision.slurm.utils.kv_cache.get_cache_entry',
           return_value=None)
    @patch('sky.provision.slurm.utils.get_cluster_default_partition')
    @patch('sky.provision.slurm.utils.slurm.SlurmClient')
    @patch('sky.provision.slurm.utils.SSHConfig.from_path')
    def test_check_instance_fits(self, mock_ssh_config, mock_slurm_client,
                                 mock_default_partition, mock_kv_cache, nodes,
                                 instance_type, partition, expected_fits,
                                 reason_contains):
        """Test various scenarios for instance fitting."""
        mock_default_partition.return_value = 'dev'
        mock_ssh_config_obj = mock.MagicMock()
        mock_ssh_config_obj.lookup.return_value = {
            'hostname': '10.0.0.1',
            'port': '22',
            'user': 'slurm',
            'identityfile': ['/home/user/.ssh/id_rsa'],
        }
        mock_ssh_config.return_value = mock_ssh_config_obj

        mock_slurm_client_instance = mock.MagicMock()
        mock_slurm_client_instance.info_nodes.return_value = nodes
        mock_slurm_client.return_value = mock_slurm_client_instance

        kwargs = {'cluster': 'hyperpod', 'instance_type': instance_type}
        if partition:
            kwargs['partition'] = partition

        fits, reason = slurm_utils.check_instance_fits(**kwargs)

        assert fits is expected_fits
        if reason_contains:
            assert reason_contains in reason
        else:
            assert reason is None


class TestRegionsWithOfferingPartitionMap:
    """Test configured partition validation against live partitions."""

    @patch('sky.clouds.slurm.slurm_utils.lookup_gpu_partition_map',
           new=mock.Mock(return_value=['configured-gpu']))
    @patch('sky.clouds.slurm.slurm_utils.get_partitions',
           new=mock.Mock(return_value=['live-gpu', 'cpu']))
    @patch.object(slurm_cloud.Slurm,
                  'existing_allowed_clusters',
                  new=mock.Mock(return_value=['cluster-a']))
    def test_fixed_region_partition_mismatch_returns_no_regions(self):
        regions = slurm_cloud.Slurm.regions_with_offering(
            instance_type='64CPU--256GB--H100:1',
            accelerators=None,
            use_spot=False,
            region='cluster-a',
            zone=None)

        assert regions == []

    @patch('sky.clouds.slurm.slurm_utils.lookup_gpu_partition_map',
           new=mock.Mock(return_value=['configured-gpu']))
    @patch('sky.clouds.slurm.slurm_utils.get_partitions',
           new=mock.Mock(return_value=['live-gpu', 'cpu']))
    @patch.object(slurm_cloud.Slurm,
                  'existing_allowed_clusters',
                  new=mock.Mock(return_value=['cluster-a']))
    def test_fixed_region_partition_mismatch_surfaces_hint(self):
        """The diagnostic must flow through the FeasibleResources hint, not
        an exception, so other any_of/ordered candidates stay eligible."""
        resources = mock.MagicMock(unsafe=True)
        resources.instance_type = '64CPU--256GB--H100:1'
        resources.region = 'cluster-a'
        resources.zone = None
        resources.use_spot = False
        resources.is_launchable.return_value = True
        resources.get_required_cloud_features.return_value = set()

        feasible = slurm_cloud.Slurm()._get_feasible_launchable_resources(
            resources)

        assert feasible.resources_list == []
        assert re.search(
            r"gpu_partition_map.*'H100'.*'cluster-a'.*cpu.*live-gpu",
            feasible.hint)

    @patch('sky.clouds.slurm.slurm_utils.check_instance_fits',
           new=mock.Mock(return_value=(True, None)))
    @patch('sky.clouds.slurm.slurm_utils.lookup_gpu_partition_map',
           new=mock.Mock(return_value=['gpu']))
    @patch('sky.clouds.slurm.slurm_utils.get_partitions',
           new=mock.Mock(side_effect=lambda cluster: {
               'cluster-a': ['cpu'],
               'cluster-b': ['gpu'],
           }[cluster]))
    @patch.object(slurm_cloud.Slurm,
                  'existing_allowed_clusters',
                  new=mock.Mock(return_value=['cluster-a', 'cluster-b']))
    def test_unspecified_region_continues_after_partition_mismatch(self):
        regions = slurm_cloud.Slurm.regions_with_offering(
            instance_type='64CPU--256GB--H100:1',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None)

        assert [region.name for region in regions] == ['cluster-b']


class TestPartitionSets:

    @pytest.fixture(autouse=True)
    def _inventory(self, monkeypatch):
        monkeypatch.setattr(slurm_cloud.Slurm, 'existing_allowed_clusters',
                            mock.Mock(return_value=['cluster-a']))
        monkeypatch.setattr(slurm_cloud.Slurm, 'check_features_are_supported',
                            mock.Mock())
        monkeypatch.setattr(slurm_utils, 'get_all_slurm_cluster_names',
                            lambda: ['cluster-a'])
        monkeypatch.setattr(slurm_utils, 'get_partitions',
                            lambda _: ['cpu-a', 'cpu-b', 'gpu'])
        monkeypatch.setattr(slurm_utils, 'lookup_cpu_partition',
                            lambda _: 'cpu-a')
        monkeypatch.setattr(slurm_utils, 'lookup_gpu_partition_map',
                            lambda *_: ['gpu'])
        monkeypatch.setattr(slurm_utils, 'check_instance_fits', lambda *_:
                            (True, None))

    @pytest.mark.parametrize('zone,expected', [
        (None, 'cpu-b,cpu-a'),
        ('cpu-b,cpu-a', 'cpu-b,cpu-a'),
        ('cpu-b', 'cpu-b'),
    ])
    def test_resource_partition_set_survives_backend(self, zone, expected):
        resource = resources_lib.Resources(
            cloud=slurm_cloud.Slurm(),
            region='cluster-a',
            zone=zone,
            instance_type='8CPU--32GB',
            _cluster_config_overrides={
                'slurm': {
                    'cpu_partition': 'cpu-b,cpu-a'
                }
            })
        provisioner = object.__new__(cloud_vm_ray_backend.RetryingVmProvisioner)
        offered = list(
            provisioner._yield_zones(resource, 1, 'test', None, False))
        assert [[zone.name for zone in zones] for zones in offered
               ] == [[expected]]

    def test_joint_request_fits_assigned_member_only(self):
        requested = resources_lib.Resources(cloud=slurm_cloud.Slurm(),
                                            region='cluster-a',
                                            zone='cpu-a,cpu-b')
        assert requested.less_demanding_than(requested.copy(zone='cpu-b'))
        assert not requested.less_demanding_than(requested.copy(zone='gpu'))

    @pytest.mark.parametrize('instance_type,expected', [
        ('8CPU--32GB', 'cpu-a'),
        ('8CPU--32GB--H100:1', 'gpu'),
    ])
    def test_single_cpu_and_gpu_selection_unchanged(self, instance_type,
                                                    expected):
        regions = slurm_cloud.Slurm.regions_with_offering(
            instance_type, None, False, 'cluster-a', None)
        assert [z.name for z in regions[0].zones] == [expected]

    def test_explicit_set_and_membership_validation(self, monkeypatch):
        monkeypatch.setattr(slurm_utils, 'lookup_cpu_partition', lambda _: None)
        cloud = slurm_cloud.Slurm()
        assert cloud.validate_region_zone('cluster-a',
                                          'cpu-a,cpu-b') == ('cluster-a',
                                                             'cpu-a,cpu-b')
        with pytest.raises(ValueError, match='not found'):
            cloud.validate_region_zone('cluster-a', 'cpu-a,unknown')
        regions = cloud.regions_with_offering('8CPU--32GB', None, False,
                                              'cluster-a', 'cpu-a,cpu-b')
        assert [z.name for z in regions[0].zones] == ['cpu-a,cpu-b']

    @pytest.mark.parametrize('selection', [
        '',
        ',cpu-a',
        'cpu-a,',
        'cpu-a,,cpu-b',
        'cpu-a,cpu-a',
        ' cpu-a',
        'cpu-a, cpu-b',
    ])
    def test_malformed_selection_rejected_at_cloud_boundary(self, selection):
        with pytest.raises(ValueError,
                           match='Invalid Slurm partition selection'):
            slurm_cloud.Slurm().validate_region_zone('cluster-a', selection)

    def test_conservative_price_until_assigned(self, monkeypatch):
        monkeypatch.setattr(
            slurm_catalog, 'get_hourly_cost',
            lambda _instance, _spot, _region, zone: {
                'cpu-a': 1.0,
                'cpu-b': 2.0
            }[zone])
        cloud = slurm_cloud.Slurm()
        assert cloud.instance_type_to_hourly_cost('8CPU--32GB', False,
                                                  'cluster-a',
                                                  'cpu-a,cpu-b') == 2.0
        assert cloud.instance_type_to_hourly_cost('8CPU--32GB', False,
                                                  'cluster-a', 'cpu-a') == 1.0

    @pytest.mark.parametrize('conflict',
                             [None, 'account', 'time', 'image_id', 'task'])
    def test_joint_deploy_settings_and_task_overrides(self, monkeypatch,
                                                      conflict):
        config = config_utils.Config({
            'cluster_configs': {
                'cluster-a': {
                    'partition_configs': {
                        'cpu-a': {
                            'sbatch_options': {
                                'account': 'cpu',
                                'time': '1:00:00'
                            }
                        },
                        'cpu-b': {
                            'sbatch_options': {
                                'account':
                                    ('other' if conflict in ('account',
                                                             'task') else 'cpu'
                                    ),
                                'time': ('2:00:00' if conflict
                                         in ('time', 'task') else '1:00:00'),
                            }
                        },
                    }
                }
            }
        })
        monkeypatch.setattr(skypilot_config, 'get_workspace_cloud',
                            lambda _: config)
        for name in ('get_effective_region_config', 'get_effective_queue_name',
                     'get_effective_slurm_account', 'get_nested'):
            monkeypatch.setattr(skypilot_config, name,
                                lambda *_args, **_kwargs: None)
        ssh = mock.Mock()
        ssh.lookup.return_value = {
            'hostname': 'login',
            'user': 'test',
            'identityfile': ['/key']
        }
        monkeypatch.setattr(slurm_utils, 'get_slurm_ssh_config', lambda: ssh)
        monkeypatch.setattr(slurm_utils, 'get_submit_user', lambda _: None)
        monkeypatch.setattr(slurm_utils, 'resolve_sky_base_dir',
                            lambda *_: '/shared/sky')
        monkeypatch.setattr(slurm, 'SlurmClient', mock.Mock())
        resource = mock.MagicMock(unsafe=True)
        resource.instance_type = '8CPU--32GB'
        resource.zone = 'cpu-a,cpu-b'
        resource.assert_launchable.return_value = resource
        resource.extract_docker_image.side_effect = ([
            'image-a', 'image-b'
        ] if conflict == 'image_id' else ['image-a', 'image-a'])
        resource.cluster_config_overrides = ({
            'slurm': {
                'sbatch_options': {
                    'account': 'task',
                    't': '30'
                }
            }
        } if conflict == 'task' else {})
        args = (resource, mock.Mock(), clouds.Region('cluster-a'),
                [clouds.Zone('cpu-a,cpu-b')], 1)
        if conflict in ('account', 'time', 'image_id'):
            with pytest.raises(ValueError,
                               match='incompatible deployment settings'):
                slurm_cloud.Slurm().make_deploy_resources_variables(*args)
        else:
            variables = slurm_cloud.Slurm().make_deploy_resources_variables(
                *args)
            assert variables['slurm_partition'] == 'cpu-a,cpu-b'
            assert variables['image_id'] == 'image-a'
            assert variables['snapshot_id']
            if conflict == 'task':
                assert variables['sbatch_options'] == {
                    'account': 'task',
                    'time': '30'
                }

    def test_joint_gpu_submission_is_not_silently_changed(self):
        resource = mock.Mock(instance_type='8CPU--32GB--H100:1')
        with pytest.raises(ValueError, match='only for CPU jobs'):
            slurm_cloud.Slurm().make_deploy_resources_variables(
                resource, mock.Mock(), clouds.Region('cluster-a'),
                [clouds.Zone('gpu,cpu-a')], 1)


class TestLookupGpuPartitionMap:
    """Test slurm_utils.lookup_gpu_partition_map()."""

    @pytest.mark.parametrize(
        'gpu_partition_map,acc_type,expected',
        [
            # None map returns None
            (None, 'H100', None),
            # Exact match (string value -> list)
            ({
                'H100': 'h100-partition'
            }, 'H100', ['h100-partition']),
            # Case-insensitive match
            ({
                'h100': 'h100-partition'
            }, 'H100', ['h100-partition']),
            ({
                'H100': 'h100-partition'
            }, 'h100', ['h100-partition']),
            # Array value (passthrough)
            ({
                'H100': ['h100-train', 'h100-dev']
            }, 'H100', ['h100-train', 'h100-dev']),
            # Not found
            ({
                'H100': 'h100-partition'
            }, 'A100', None),
            # Empty map
            ({}, 'H100', None),
        ])
    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config')
    def test_lookup_gpu_partition_map(self, mock_get_effective,
                                      gpu_partition_map, acc_type, expected):
        mock_get_effective.return_value = gpu_partition_map
        result = slurm_utils.lookup_gpu_partition_map('my-cluster', acc_type)
        assert result == expected
        mock_get_effective.assert_called_once_with(cloud='slurm',
                                                   keys=('gpu_partition_map',),
                                                   region='my-cluster',
                                                   merge_dicts=True)


class TestLookupCpuPartition:
    """Test slurm_utils.lookup_cpu_partition()."""

    @pytest.mark.parametrize('config_value,expected', [
        (None, None),
        ('cpu-partition', 'cpu-partition'),
        ('batch', 'batch'),
    ])
    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config')
    def test_lookup_cpu_partition(self, mock_get_effective, config_value,
                                  expected):
        mock_get_effective.return_value = config_value
        result = slurm_utils.lookup_cpu_partition('my-cluster')
        assert result == expected
        mock_get_effective.assert_called_once_with(cloud='slurm',
                                                   keys=('cpu_partition',),
                                                   region='my-cluster',
                                                   default_value=None)


class TestCheckInstanceFitsWithGpuPartitionMap:
    """Test check_instance_fits with gpu_partition_map configured."""

    # Node with typeless GRES (gpu:8, no GPU type name)
    node_gpu_typeless = slurm.NodeInfo(node='gpu-node1',
                                       state='idle',
                                       gres='gpu:8',
                                       cpus=192,
                                       memory_gb=786,
                                       partition='h100')

    @pytest.mark.parametrize(
        'nodes,instance_type,partition,gpu_partition_map,'
        'expected_fits,reason_contains',
        [
            # GPU type in map, typeless GRES nodes -> should fit
            ([node_gpu_typeless], '64CPU--256GB--H100:4', 'h100', {
                'H100': 'h100'
            }, True, None),
            # GPU type in map but requesting too many GPUs -> should not fit
            ([node_gpu_typeless], '64CPU--256GB--H100:16', 'h100', {
                'H100': 'h100'
            }, False, 'gpu_partition_map'),
            # GPU type NOT in map -> falls back to normal resolution (fails
            # because gres is typeless)
            ([node_gpu_typeless], '64CPU--256GB--A100:4', 'h100', {
                'H100': 'h100'
            }, False, 'No GPU nodes matching'),
        ])
    @patch(
        'sky.provision.slurm.utils.skypilot_config.get_effective_region_config')
    @patch('sky.provision.slurm.utils.kv_cache.get_cache_entry',
           return_value=None)
    @patch('sky.provision.slurm.utils.get_cluster_default_partition')
    @patch('sky.provision.slurm.utils.slurm.SlurmClient')
    @patch('sky.provision.slurm.utils.SSHConfig.from_path')
    def test_check_instance_fits_with_map(
            self, mock_ssh_config, mock_slurm_client, mock_default_partition,
            mock_kv_cache, mock_get_effective, nodes, instance_type, partition,
            gpu_partition_map, expected_fits, reason_contains):
        """Test check_instance_fits with gpu_partition_map configured."""
        mock_default_partition.return_value = 'default'
        mock_ssh_config_obj = mock.MagicMock()
        mock_ssh_config_obj.lookup.return_value = {
            'hostname': '10.0.0.1',
            'port': '22',
            'user': 'slurm',
            'identityfile': ['/home/user/.ssh/id_rsa'],
        }
        mock_ssh_config.return_value = mock_ssh_config_obj

        mock_slurm_client_instance = mock.MagicMock()
        mock_slurm_client_instance.info_nodes.return_value = nodes
        mock_slurm_client.return_value = mock_slurm_client_instance

        mock_get_effective.return_value = gpu_partition_map

        fits, reason = slurm_utils.check_instance_fits(
            cluster='test-cluster',
            instance_type=instance_type,
            partition=partition)

        assert fits is expected_fits
        if reason_contains:
            assert reason_contains in reason
        else:
            assert reason is None


class TestGresDirectiveGeneration:
    """Test GRES directive generation in sbatch scripts."""

    def test_typed_gres(self):
        """Typed GRES: gpu:type:count."""
        accelerator_type = 'NVIDIA_H100_80GB_HBM3'
        accelerator_count = 4
        if accelerator_count > 0:
            if (accelerator_type is not None and
                    accelerator_type.upper() != 'NONE'):
                directive = (f'#SBATCH --gres=gpu:{accelerator_type}:'
                             f'{accelerator_count}')
            else:
                directive = f'#SBATCH --gres=gpu:{accelerator_count}'
        assert directive == '#SBATCH --gres=gpu:NVIDIA_H100_80GB_HBM3:4'

    def test_typeless_gres(self):
        """Typeless GRES: gpu:count (used with gpu_partition_map)."""
        accelerator_type = None
        accelerator_count = 2
        if accelerator_count > 0:
            if (accelerator_type is not None and
                    accelerator_type.upper() != 'NONE'):
                directive = (f'#SBATCH --gres=gpu:{accelerator_type}:'
                             f'{accelerator_count}')
            else:
                directive = f'#SBATCH --gres=gpu:{accelerator_count}'
        assert directive == '#SBATCH --gres=gpu:2'

    def test_no_gpu(self):
        """No GPU directive when count is 0."""
        accelerator_count = 0
        directive = ''
        if accelerator_count > 0:
            directive = f'#SBATCH --gres=gpu:{accelerator_count}'
        assert directive == ''


class TestSlurmGPUDefaults:
    """Test Slurm GPU default CPU and memory allocation.

    These tests verify that when GPU instances are requested without explicit
    CPU/memory specifications, Slurm allocates reasonable defaults matching
    Kubernetes behavior (4 CPUs and 16GB memory per GPU).
    """

    @pytest.mark.parametrize(
        'gpu_count,expected_cpus,expected_memory',
        [
            (1, 4, 16.0),  # 1 GPU: 4 CPUs, 16GB
            (2, 8, 32.0),  # 2 GPUs: 8 CPUs, 32GB
            (4, 16, 64.0),  # 4 GPUs: 16 CPUs, 64GB
            (8, 32, 128.0),  # 8 GPUs: 32 CPUs, 128GB
        ])
    @patch('sky.clouds.slurm.Slurm.regions_with_offering')
    def test_gpu_defaults_without_explicit_cpu_memory(self, mock_regions,
                                                      gpu_count, expected_cpus,
                                                      expected_memory):
        """Test GPU instances get correct default CPU and memory allocation."""
        mock_region = mock.MagicMock()
        mock_region.name = 'test-cluster'
        mock_regions.return_value = [mock_region]

        # Create resources with GPU but no explicit CPU/memory
        resources = resources_lib.Resources(
            cloud=slurm_cloud.Slurm(),
            accelerators={f'H200': gpu_count},
            # No cpus or memory specified - should use defaults
        )

        cloud = slurm_cloud.Slurm()
        feasible = cloud._get_feasible_launchable_resources(resources)

        assert len(feasible.resources_list) == 1
        resource = feasible.resources_list[0]

        instance_type = slurm_utils.SlurmInstanceType.from_instance_type(
            resource.instance_type)
        assert instance_type.cpus == expected_cpus
        assert instance_type.memory == expected_memory
        assert instance_type.accelerator_count == gpu_count
        assert instance_type.accelerator_type == 'H200'

    @pytest.mark.parametrize(
        'accelerators,cpus,memory,expected_cpus,expected_memory',
        [
            # Various GPU types with defaults
            ({
                'H200': 2
            }, None, None, 8, 32.0),
            ({
                'A100': 2
            }, None, None, 8, 32.0),
            ({
                'H100': 2
            }, None, None, 8, 32.0),
            ({
                'A10G': 2
            }, None, None, 8, 32.0),
            # Explicit CPU override (memory scales)
            ({
                'H200': 2
            }, '16', None, 16, 64.0),
            # Explicit memory override (CPU uses default)
            ({
                'H200': 1
            }, None, '32', 4, 32.0),
            # Both CPU and memory override
            ({
                'H200': 2
            }, '32', '64', 32, 64.0),
            # Memory with '+' suffix
            ({
                'H200': 1
            }, None, '32+', 4, 32.0),
            # CPU-only instance (basic defaults)
            (None, None, None, 2, 2.0),
        ])
    @patch('sky.clouds.slurm.Slurm.regions_with_offering')
    def test_resource_allocation_scenarios(self, mock_regions, accelerators,
                                           cpus, memory, expected_cpus,
                                           expected_memory):
        """Test various resource allocation scenarios including GPU types and overrides."""
        mock_region = mock.MagicMock()
        mock_region.name = 'test-cluster'
        mock_regions.return_value = [mock_region]

        kwargs = {'cloud': slurm_cloud.Slurm()}
        if accelerators:
            kwargs['accelerators'] = accelerators
        if cpus:
            kwargs['cpus'] = cpus
        if memory:
            kwargs['memory'] = memory

        resources = resources_lib.Resources(**kwargs)
        cloud = slurm_cloud.Slurm()
        feasible = cloud._get_feasible_launchable_resources(resources)

        resource = feasible.resources_list[0]
        instance_type = slurm_utils.SlurmInstanceType.from_instance_type(
            resource.instance_type)

        assert instance_type.cpus == expected_cpus
        assert instance_type.memory == expected_memory


class TestIsInsideSlurmCluster:
    """Test the two-layer Slurm marker resolution in slurm_utils."""

    def test_runtime_dir_marker_detects_container_shape(self, tmp_path,
                                                        monkeypatch):
        """Marker in the runtime dir is found through SKY_RUNTIME_DIR."""
        runtime_dir = tmp_path / 'rt'
        (runtime_dir / '.sky').mkdir(parents=True)
        monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY,
                           str(runtime_dir))
        monkeypatch.setenv('HOME', str(tmp_path / 'home-without-marker'))

        assert not slurm_utils.is_inside_slurm_cluster()
        (runtime_dir / '.sky' / slurm_utils.SLURM_MARKER_FILE).touch()
        assert slurm_utils.is_inside_slurm_cluster()

    def test_home_marker_fallback(self, tmp_path, monkeypatch):
        """Clusters without the runtime-dir marker still detect via HOME."""
        home = tmp_path / 'cluster-home'
        home.mkdir()
        monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY,
                           str(tmp_path / 'rt-without-marker'))
        monkeypatch.setenv('HOME', str(home))

        assert not slurm_utils.is_inside_slurm_cluster()
        (home / slurm_utils.SLURM_MARKER_FILE).touch()
        assert slurm_utils.is_inside_slurm_cluster()


class TestGRESGPUParsing:
    """Test slurm_utils.get_gpu_type_and_count."""

    @pytest.mark.parametrize(
        'gres_str,expected_type,expected_count',
        [
            # Standard formats
            ('gpu:H100:8', 'H100', 8),
            ('gpu:a10g:4', 'a10g', 4),
            ('gpu:nvidia_h100_80gb_hbm3:8', 'nvidia_h100_80gb_hbm3', 8),
            ('gpu:A100_sxm4_40gb:4', 'A100_sxm4_40gb', 4),
            # No type
            ('gpu:8', None, 8),
            ('gpu:1', None, 1),
            # With extra Slurm info
            ('gpu:H100:8(S:0-1)', 'H100', 8),
            ('gpu:8(S:0)', None, 8),
            # Embedded in larger GRES string
            ('nic:1,gpu:H100:2,license:1', 'H100', 2),
            # Different casings for 'gpu'
            ('GPU:V100:1', 'V100', 1),
            ('Gpu:8', None, 8),
            # No match
            ('(null)', None, 0),
            ('N/A', None, 0),
            ('nic:1', None, 0),
            ('gpu', None, 0),
            ('gpu:', None, 0),
            ('not_a_gpu:8', None, 0),
            ('mygpu:8', None, 0),
        ])
    def test_get_gpu_type_and_count(self, gres_str, expected_type,
                                    expected_count):
        """Test that the helper correctly parses various GRES strings."""
        gpu_type, gpu_count = slurm_utils.get_gpu_type_and_count(gres_str)
        assert gpu_type == expected_type
        assert gpu_count == expected_count


SBATCH_TESTDATA_DIR = Path(__file__).parent / 'testdata' / 'slurm_sbatch'


def assert_sbatch_matches_snapshot(test_name: str,
                                   generated_script: str) -> None:
    """Compare generated sbatch script against snapshot file.

    Args:
        test_name: Name of the test (used to find snapshot file)
        generated_script: The script generated by _create_virtual_instance

    If UPDATE_SNAPSHOT=1 env var is set, updates the snapshot file instead
    of comparing.
    """
    snapshot_path = SBATCH_TESTDATA_DIR / f'{test_name}.sh'

    if os.environ.get('UPDATE_SNAPSHOT') == '1':
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(generated_script)
        print(f'Updated snapshot: {snapshot_path}')
        return

    if not snapshot_path.exists():
        pytest.fail(f'Snapshot file not found: {snapshot_path}\n'
                    f'Run with UPDATE_SNAPSHOT=1 to create it.')

    expected = snapshot_path.read_text()

    if generated_script != expected:
        import difflib
        diff = difflib.unified_diff(
            expected.splitlines(keepends=True),
            generated_script.splitlines(keepends=True),
            fromfile=f'{test_name}.sh (expected)',
            tofile=f'{test_name}.sh (actual)',
        )
        diff_text = ''.join(diff)
        pytest.fail(
            f'Generated script does not match snapshot: {snapshot_path}\n\n'
            f'Diff:\n{diff_text}\n\n'
            f'Run with UPDATE_SNAPSHOT=1 to update the snapshot.')


class TestSbatchOptionsPrecedence:
    """Test 4-level sbatch_options merge in make_deploy_resources_variables.

    Priority order (lowest to highest):
      1. ~/.sky/config.yaml  slurm.sbatch_options              (global)
      2. ~/.sky/config.yaml  slurm.cluster_configs.<c>.sbatch_options (cluster)
      3. ~/.sky/config.yaml  slurm.cluster_configs.<c>.partition_configs.<p>.sbatch_options (partition)
      4. Task YAML           config.slurm.sbatch_options        (task-level)

    Uses real config loading by writing to a tmp YAML file and reloading.
    """

    FAKE_SSH_CONFIG = {
        'hostname': '10.0.0.1',
        'port': '22',
        'user': 'slurm',
        'identityfile': ['/home/user/.ssh/id_rsa'],
    }

    def _load_config_and_get_sbatch_options(self,
                                            tmp_path,
                                            skypilot_config_dict,
                                            cluster_config_overrides=None):
        """Write config to tmp file, reload, and call make_deploy_resources_variables."""
        from sky.utils import yaml_utils

        # Write config dict to a tmp YAML file.
        config_path = tmp_path / 'config.yaml'
        config_path.write_text(yaml_utils.dump_yaml_str(skypilot_config_dict))

        # Point config loading at our tmp file and reload.
        saved_global = skypilot_config._GLOBAL_CONFIG_PATH
        saved_project = skypilot_config._PROJECT_CONFIG_PATH
        saved_ctx = skypilot_config._global_config_context
        try:
            skypilot_config._GLOBAL_CONFIG_PATH = str(config_path)
            skypilot_config._PROJECT_CONFIG_PATH = str(tmp_path /
                                                       'nonexistent.yaml')
            skypilot_config._global_config_context = (
                skypilot_config.ConfigContext())
            skypilot_config.reload_config()

            cloud = slurm_cloud.Slurm()

            mock_resources = mock.MagicMock(unsafe=True)
            mock_resources.zone = 'gpu'
            mock_resources.instance_type = '4CPU--16GB'
            mock_resources.assert_launchable.return_value = mock_resources
            mock_resources.extract_docker_image.return_value = None
            mock_resources.cluster_config_overrides = (cluster_config_overrides
                                                       or {})

            region = mock.MagicMock()
            region.name = 'mycluster'
            zone_mock = mock.MagicMock()
            zone_mock.name = 'gpu'

            mock_ssh_config = mock.MagicMock()
            mock_ssh_config.lookup.return_value = self.FAKE_SSH_CONFIG

            with patch(
                    'sky.clouds.slurm.slurm_utils.get_slurm_ssh_config',
                    return_value=mock_ssh_config), \
                 patch(
                    'sky.clouds.slurm.slurm_utils.get_partitions',
                    return_value=['gpu', 'cpu']), \
                 patch(
                    'sky.clouds.slurm.slurm_utils.resolve_gres_gpu_type',
                    side_effect=lambda cluster, t, count=1, partition=None: t), \
                 patch('sky.clouds.slurm.slurm.SlurmClient'), \
                 patch(
                    'sky.clouds.slurm.slurm_utils.resolve_sky_base_dir',
                    return_value='/home/slurm'):
                deploy_vars = cloud.make_deploy_resources_variables(
                    resources=mock_resources,
                    cluster_name=mock.MagicMock(),
                    region=region,
                    zones=[zone_mock],
                    num_nodes=1,
                )
            return deploy_vars['sbatch_options']
        finally:
            skypilot_config._GLOBAL_CONFIG_PATH = saved_global
            skypilot_config._PROJECT_CONFIG_PATH = saved_project
            skypilot_config._global_config_context = saved_ctx

    @pytest.mark.parametrize('options', [
        {
            'time': 0
        },
        {
            't': 0
        },
        {
            'time': 0,
            't': 30
        },
    ])
    def test_task_zero_time_overrides_defaults_and_aliases(
            self, tmp_path, options):
        result = self._load_config_and_get_sbatch_options(
            tmp_path, {'slurm': {
                'sbatch_options': {
                    'time': '1:00:00'
                }
            }},
            cluster_config_overrides={'slurm': {
                'sbatch_options': options
            }})
        assert result == {'time': 0}

    def test_global_only(self, tmp_path):
        """Level 1: Only global sbatch_options set."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path, {
                'slurm': {
                    'sbatch_options': {
                        'account': 'research',
                        'qos': 'normal',
                    },
                },
            })
        assert result == {'account': 'research', 'qos': 'normal'}

    def test_cluster_overrides_global(self, tmp_path):
        """Level 2 overrides level 1 for same key; new keys are merged."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path, {
                'slurm': {
                    'sbatch_options': {
                        'account': 'global-account',
                        'qos': 'normal',
                    },
                    'cluster_configs': {
                        'mycluster': {
                            'sbatch_options': {
                                'account': 'cluster-account',
                                'constraint': 'skylake',
                            },
                        },
                    },
                },
            })
        assert result == {
            'account': 'cluster-account',
            'qos': 'normal',
            'constraint': 'skylake',
        }

    def test_workspace_cluster_overrides_global(self, tmp_path):
        with skypilot_config.local_active_workspace_ctx('research'):
            result = self._load_config_and_get_sbatch_options(
                tmp_path, {
                    'slurm': {
                        'cluster_configs': {
                            'mycluster': {
                                'sbatch_options': {
                                    'account': 'global-account',
                                    'constraint': 'skylake',
                                },
                            },
                        },
                    },
                    'workspaces': {
                        'research': {
                            'slurm': {
                                'cluster_configs': {
                                    'mycluster': {
                                        'sbatch_options': {
                                            'account': 'workspace-account',
                                            'qos': 'workspace-qos',
                                        },
                                    },
                                },
                            },
                        },
                    },
                })
        assert result == {
            'account': 'workspace-account',
            'qos': 'workspace-qos',
            'constraint': 'skylake',
        }

    def test_partition_overrides_cluster_and_global(self, tmp_path):
        """Level 3 overrides levels 1 and 2 for same key."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path, {
                'slurm': {
                    'sbatch_options': {
                        'account': 'global-account',
                        'qos': 'normal',
                    },
                    'cluster_configs': {
                        'mycluster': {
                            'sbatch_options': {
                                'account': 'cluster-account',
                            },
                            'partition_configs': {
                                'gpu': {
                                    'sbatch_options': {
                                        'account': 'partition-account',
                                        'exclusive': True,
                                    },
                                },
                            },
                        },
                    },
                },
            })
        assert result == {
            'account': 'partition-account',
            'qos': 'normal',
            'exclusive': True,
        }

    def test_task_overrides_all(self, tmp_path):
        """Level 4 (task YAML) overrides all config.yaml levels."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path,
            skypilot_config_dict={
                'slurm': {
                    'sbatch_options': {
                        'account': 'global-account',
                        'qos': 'normal',
                    },
                    'cluster_configs': {
                        'mycluster': {
                            'sbatch_options': {
                                'account': 'cluster-account',
                            },
                            'partition_configs': {
                                'gpu': {
                                    'sbatch_options': {
                                        'account': 'partition-account',
                                        'exclusive': True,
                                    },
                                },
                            },
                        },
                    },
                },
            },
            cluster_config_overrides={
                'slurm': {
                    'sbatch_options': {
                        'account': 'task-account',
                        'nice': 100,
                    },
                },
            },
        )
        assert result == {
            'account': 'task-account',
            'qos': 'normal',
            'exclusive': True,
            'nice': 100,
        }

    def test_task_only(self, tmp_path):
        """Level 4 alone, no config.yaml sbatch_options at all."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path,
            skypilot_config_dict={},
            cluster_config_overrides={
                'slurm': {
                    'sbatch_options': {
                        'account': 'task-only',
                    },
                },
            },
        )
        assert result == {'account': 'task-only'}

    def test_no_sbatch_options(self, tmp_path):
        """No sbatch_options at any level."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path, skypilot_config_dict={})
        assert result == {}

    def test_task_cluster_specific_override(self, tmp_path):
        """Task YAML with cluster-specific sbatch_options."""
        result = self._load_config_and_get_sbatch_options(
            tmp_path,
            skypilot_config_dict={
                'slurm': {
                    'sbatch_options': {
                        'account': 'global-account',
                    },
                },
            },
            cluster_config_overrides={
                'slurm': {
                    'cluster_configs': {
                        'mycluster': {
                            'sbatch_options': {
                                'account': 'task-cluster-account',
                            },
                        },
                    },
                },
            },
        )
        assert result == {'account': 'task-cluster-account'}


class TestSlurmProvisionTimeout:
    """Test conditional provision timeout logic in make_deploy_resources_variables.

    When auto-selecting across partitions (no zone specified), timeout is 600s
    to enable failover. When user specifies a partition, timeout is -1
    (unlimited). Config overrides always take precedence.
    """

    FAKE_SSH_CONFIG = {
        'hostname': '10.0.0.1',
        'port': '22',
        'user': 'slurm',
        'identityfile': ['/home/user/.ssh/id_rsa'],
    }

    def _make_deploy_vars(self, zone, config_return):
        """Call make_deploy_resources_variables with mocked resources."""
        cloud = slurm_cloud.Slurm()

        mock_resources = mock.MagicMock(unsafe=True)
        mock_resources.zone = zone
        mock_resources.instance_type = '4CPU--16GB'
        mock_resources.assert_launchable.return_value = mock_resources
        mock_resources.extract_docker_image.return_value = None

        region = mock.MagicMock()
        region.name = 'test-cluster'
        zones_list = [mock.MagicMock(name=zone)] if zone else None

        mock_ssh_config = mock.MagicMock()
        mock_ssh_config.lookup.return_value = self.FAKE_SSH_CONFIG

        with patch('sky.clouds.slurm.skypilot_config.get_effective_region_config',
                   return_value=config_return) as mock_config, \
             patch('sky.clouds.slurm.slurm_utils.get_slurm_ssh_config',
                   return_value=mock_ssh_config), \
             patch('sky.clouds.slurm.slurm_utils.get_partitions',
                   return_value=['default', 'gpu', 'cpu']), \
             patch('sky.clouds.slurm.slurm_utils.get_submit_user',
                   return_value=None), \
             patch('sky.clouds.slurm.slurm_utils.resolve_gres_gpu_type',
                   side_effect=lambda cluster, t, count=1, partition=None: t), \
             patch('sky.clouds.slurm.slurm.SlurmClient'), \
             patch('sky.clouds.slurm.slurm_utils.resolve_sky_base_dir',
                   return_value='/home/slurm'):
            deploy_vars = cloud.make_deploy_resources_variables(
                resources=mock_resources,
                cluster_name=mock.MagicMock(),
                region=region,
                zones=zones_list,
                num_nodes=1,
            )
        return deploy_vars, mock_config

    @pytest.mark.parametrize('zone,config_return,expected_timeout', [
        (None, None, 120),
        ('gpu', None, 86400),
        (None, 1800, 1800),
        ('gpu', 30, 30),
    ])
    def test_provision_timeout(self, zone, config_return, expected_timeout):
        """Test provision_timeout matches expected value."""
        deploy_vars, mock_config = self._make_deploy_vars(zone, config_return)
        assert deploy_vars['provision_timeout'] == expected_timeout
        mock_config.assert_any_call(cloud='slurm',
                                    region='test-cluster',
                                    keys=('provision_timeout',),
                                    default_value=None)


class TestProvisionTimeoutPassthrough:
    """Test that provision_timeout from provider_config is used in
    _create_virtual_instance."""

    @pytest.fixture(autouse=True)
    def held_job_check(self):
        """Stub the held-job verification, which test_held_job_check.py
        covers on its own; these tests are about the script and launch flow.
        A test that needs the real check sets it as the stub's side effect.
        """
        with patch('sky.provision.slurm.instance._release_if_request_kept'
                  ) as check:
            yield check

    @pytest.mark.parametrize('slurm_config,expected_intervals', [
        ({}, (5, 60)),
        ({
            'poll_interval': 120
        }, (120, 120)),
        ({
            'max_poll_interval': 2
        }, (2, 2)),
        ({
            'poll_interval': 30,
            'max_poll_interval': 10
        }, (10, 10)),
        ({
            'poll_interval': 10,
            'max_poll_interval': 300
        }, (10, 300)),
    ])
    @patch('sky.provision.slurm.instance.skypilot_config.'
           'get_effective_region_config')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_default_timeout_passthrough(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes, mock_get_config,
            slurm_config, expected_intervals):
        """When provider_config has provision_timeout (default 120s),
        _wait_for_job_nodes receives that value, along with the polling
        intervals resolved from the current config."""
        mock_get_config.side_effect = (
            lambda cloud, region, keys, default_value: slurm_config.get(
                keys[0], default_value))
        from sky.adaptors.slurm import SlurmPartition
        from sky.provision import common

        mock_get_partition_info.return_value = SlurmPartition(name='gpu',
                                                              is_default=False,
                                                              maxtime=7 * 24 *
                                                              60 * 60,
                                                              default_time=None)
        mock_get_proctrack_type.return_value = 'cgroup'

        mock_client = mock.MagicMock()
        mock_client.query_jobs.return_value = []
        mock_client.get_job_nodes.return_value = (['node1'], {
            'node1': '10.0.0.5'
        })
        mock_slurm_client.return_value = mock_client

        mock_runner = mock.MagicMock()
        mock_runner.command_as_user.side_effect = shlex.join
        mock_runner.run.side_effect = lambda cmd, **kwargs: (
            (44, '', '')
            if slurm_instance.SNAPSHOT_MANIFEST_FILENAME in cmd else
            (0, '', ''))
        mock_runner.get_remote_home_dir.return_value = '/home/testuser'
        mock_ssh_runner.return_value = mock_runner

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 120,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 2,
                'memory': 8,
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        slurm_instance._create_virtual_instance(
            region='us-west-2',
            cluster_name='test-timeout',
            cluster_name_on_cloud='test-timeout',
            config=config,
        )

        mock_wait_for_job_nodes.assert_called_once_with(mock_client, mock.ANY,
                                                        120, 'gpu', mock.ANY,
                                                        *expected_intervals)
        # get_job_nodes should be called without wait params
        mock_client.get_job_nodes.assert_called_once_with(mock.ANY)

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_job_is_submitted_held_and_verified_first(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes, held_job_check):
        """The job is submitted held and verified before anything waits on
        its allocation."""
        mock_get_partition_info.return_value = slurm.SlurmPartition(
            name='gpu',
            is_default=False,
            maxtime=7 * 24 * 60 * 60,
            default_time=None)
        mock_get_proctrack_type.return_value = 'cgroup'

        mock_client = mock.MagicMock()
        mock_client.query_jobs.return_value = []
        mock_client.get_job_nodes.return_value = (['node1'], {
            'node1': '10.0.0.5'
        })
        mock_slurm_client.return_value = mock_client

        mock_runner = mock.MagicMock()
        mock_runner.command_as_user.side_effect = shlex.join
        mock_runner.run.side_effect = lambda cmd, **kwargs: (
            (44, '', '')
            if slurm_instance.SNAPSHOT_MANIFEST_FILENAME in cmd else
            (0, '', ''))
        mock_runner.get_remote_home_dir.return_value = '/home/testuser'
        mock_ssh_runner.return_value = mock_runner

        held_job_check.side_effect = (
            lambda *args: mock_wait_for_job_nodes.assert_not_called())

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 120,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 2,
                'memory': 8,
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        slurm_instance._create_virtual_instance(
            region='us-west-2',
            cluster_name='test-held',
            cluster_name_on_cloud='test-held',
            config=config,
        )

        mock_client.submit_job.assert_called_once_with('gpu',
                                                       'test-held',
                                                       mock.ANY,
                                                       hold=True)
        held_job_check.assert_called_once_with(
            mock_client, mock_client.submit_job.return_value, 'test-held',
            'gpu', 2, 1, 8, {})
        mock_wait_for_job_nodes.assert_called_once()

    @staticmethod
    def _reuse_config():
        return common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 120,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 2,
                'memory': 8,
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

    @staticmethod
    def _reuse_mocks(mock_ssh_runner, mock_slurm_client,
                     mock_get_partition_info, mock_get_proctrack_type,
                     existing_jobs, job_fields):
        mock_get_partition_info.return_value = slurm.SlurmPartition(
            name='gpu',
            is_default=False,
            maxtime=7 * 24 * 60 * 60,
            default_time=None)
        mock_get_proctrack_type.return_value = 'cgroup'

        mock_client = mock.MagicMock()
        mock_client.query_jobs.side_effect = (
            lambda name, states: []
            if states == ['completing'] else list(existing_jobs))
        if isinstance(job_fields, Exception):
            mock_client.get_job_fields.side_effect = job_fields
        else:
            mock_client.get_job_fields.return_value = job_fields
        mock_client.submit_job.return_value = '78'
        mock_client.get_job_nodes.return_value = (['node1'], {
            'node1': '10.0.0.5'
        })
        mock_slurm_client.return_value = mock_client

        mock_runner = mock.MagicMock()
        mock_runner.command_as_user.side_effect = shlex.join
        mock_runner.run.side_effect = lambda cmd, **kwargs: (
            (44, '', '')
            if slurm_instance.SNAPSHOT_MANIFEST_FILENAME in cmd else
            (0, '', ''))
        mock_runner.get_remote_home_dir.return_value = '/home/testuser'
        mock_ssh_runner.return_value = mock_runner
        return mock_client, mock_runner

    # A job left under SkyPilot's submission hold: priority 0, user hold.
    _LEFT_HELD_FIELDS = {
        'JobId': '77',
        'JobState': 'PENDING',
        'Reason': 'JobHeldUser',
        'Priority': '0',
        'NumNodes': '1-1',
        'CPUs/Task': '2',
    }

    def _launch(self, config=None):
        return slurm_instance._create_virtual_instance(
            region='us-west-2',
            cluster_name='test-held',
            cluster_name_on_cloud='test-held',
            config=config or self._reuse_config(),
        )

    @pytest.mark.parametrize('reason', ['JobHeldUser', 'BadConstraints'])
    @patch('sky.provision.slurm.instance._wait_for_job_ready')
    @patch('sky.provision.slurm.instance._record_nodes_allocated')
    @patch('sky.provision.slurm.instance._record_allocation')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_reused_job_left_held_is_cancelled_and_resubmitted(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_record_allocation, mock_record_nodes_allocated,
            mock_wait_for_job_ready, held_job_check, reason):
        """A job an earlier launch left held never ran. It is cancelled and,
        once Slurm no longer lists it, a new job is submitted held, checked
        and waited for, batch script readiness included, in the same
        attempt."""
        del mock_record_nodes_allocated
        mock_client, mock_runner = self._reuse_mocks(
            mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, ['77'],
            dict(self._LEFT_HELD_FIELDS, Reason=reason))
        active = ['77']
        mock_client.query_jobs.side_effect = (
            lambda name, states: []
            if states == ['completing'] else list(active))
        mock_client.cancel_job.side_effect = active.remove

        record = self._launch()

        mock_client.cancel_job.assert_called_once_with('77')
        mock_client.release_job.assert_not_called()
        mock_client.submit_job.assert_called_once_with('gpu',
                                                       'test-held',
                                                       mock.ANY,
                                                       hold=True)
        held_job_check.assert_called_once_with(mock_client, '78', 'test-held',
                                               'gpu', 2, 1, 8, {})
        mock_record_allocation.assert_called_once_with('test-held',
                                                       'test-slurm', '78')
        mock_wait_for_job_nodes.assert_called_once_with(mock_client, '78', 120,
                                                        'gpu', mock.ANY, 5, 60)
        mock_wait_for_job_ready.assert_called_once_with(
            mock_runner, mock_client, '78',
            '/home/testuser/.sky_clusters/test-held/.sky_sbatch_ready',
            '/home/testuser/.sky_provision/slurm-78.out')
        assert record.created_instance_ids == [
            slurm_utils.instance_id('78', 'node1')
        ]

    @pytest.mark.parametrize('cancel_fails', [True, False])
    @patch('sky.provision.slurm.instance.time.sleep')
    @patch('sky.provision.slurm.instance.time.time')
    @patch('sky.provision.slurm.instance._wait_for_job_ready')
    @patch('sky.provision.slurm.instance._record_allocation')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_reused_job_left_held_that_stays_is_retryable(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_record_allocation, mock_wait_for_job_ready, mock_time,
            mock_sleep, held_job_check, cancel_fails):
        """If that job cannot be cancelled, or Slurm still lists it after the
        termination timeout, no job with the same name is submitted beside
        it: the attempt fails retryably, saying what to run."""
        del mock_sleep
        mock_client, _ = self._reuse_mocks(mock_ssh_runner, mock_slurm_client,
                                           mock_get_partition_info,
                                           mock_get_proctrack_type, ['77'],
                                           dict(self._LEFT_HELD_FIELDS))
        if cancel_fails:
            mock_client.cancel_job.side_effect = RuntimeError('ssh down')
        timeout = slurm_instance._JOB_TERMINATION_TIMEOUT_SECONDS
        # Every clock read is a second later.
        mock_time.side_effect = itertools.count()

        with pytest.raises(RuntimeError) as e:
            self._launch()

        assert not isinstance(e.value, exceptions.ProvisionUnsupportedError)
        message = str(e.value)
        assert 'Slurm job 77' in message
        assert 'left held by an earlier launch' in message
        if cancel_fails:
            assert 'could not be cancelled and is still held' in message
            assert 'scancel 77' in message
        else:
            assert f'still lists it {timeout}s later' in message
            assert 'squeue -j 77' in message
        mock_client.cancel_job.assert_called_once_with('77')
        held_job_check.assert_not_called()
        mock_client.release_job.assert_not_called()
        mock_client.submit_job.assert_not_called()
        mock_record_allocation.assert_not_called()
        mock_wait_for_job_nodes.assert_not_called()
        mock_wait_for_job_ready.assert_not_called()

    @pytest.mark.parametrize('job_fields', [
        {
            'JobState': 'RUNNING',
            'Reason': 'None'
        },
        {
            'JobState': 'CONFIGURING',
            'Reason': 'None'
        },
        {
            'JobState': 'PENDING',
            'Reason': 'Resources'
        },
        {
            'JobState': 'PENDING',
            'Reason': 'JobHeldAdmin'
        },
        RuntimeError('ssh down'),
    ])
    @patch('sky.provision.slurm.instance._wait_for_job_ready')
    @patch('sky.provision.slurm.instance._record_nodes_allocated')
    @patch('sky.provision.slurm.instance._record_allocation')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_reused_job_not_left_held_is_waited_on_as_before(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_record_allocation, mock_record_nodes_allocated,
            mock_wait_for_job_ready, held_job_check, job_fields):
        """Any other reused job is waited on for nodes only, as before."""
        del mock_record_allocation, mock_record_nodes_allocated
        mock_client, _ = self._reuse_mocks(mock_ssh_runner, mock_slurm_client,
                                           mock_get_partition_info,
                                           mock_get_proctrack_type, ['77'],
                                           job_fields)

        record = self._launch()

        held_job_check.assert_not_called()
        mock_client.release_job.assert_not_called()
        mock_client.cancel_job.assert_not_called()
        mock_client.submit_job.assert_not_called()
        mock_ssh_runner.assert_not_called()
        mock_wait_for_job_nodes.assert_called_once_with(mock_client, '77', 120,
                                                        'gpu', mock.ANY, 5, 60)
        mock_wait_for_job_ready.assert_not_called()
        assert record.head_instance_id == slurm_utils.instance_id('77', 'node1')
        assert record.created_instance_ids == []

    @pytest.mark.parametrize('partition', ['gpu', 'cpu-a,cpu-b'])
    @patch('sky.provision.slurm.instance._wait_for_job_ready')
    @patch('sky.provision.slurm.instance._record_nodes_allocated')
    @patch('sky.provision.slurm.instance._record_allocation')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_new_job_with_changed_shape_is_refused_before_any_wait(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_record_allocation, mock_record_nodes_allocated,
            mock_wait_for_job_ready, held_job_check, partition, monkeypatch):
        """A new job whose shape Slurm changed is cancelled and the refusal
        reaches the caller; nothing is recorded or waited on."""
        held_job_check.side_effect = _REAL_RELEASE_IF_REQUEST_KEPT
        mock_client, _ = self._reuse_mocks(
            mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, [],
            dict(self._LEFT_HELD_FIELDS, **{
                'JobId': '78',
                'CPUs/Task': '4'
            }))

        config = self._reuse_config()
        config.provider_config['partition'] = partition
        monkeypatch.setattr(
            slurm_utils, 'get_partition_infos', lambda _: {
                name: slurm.SlurmPartition(name, False, 3600, None)
                for name in ('cpu-a', 'cpu-b')
            })

        with pytest.raises(exceptions.ProvisionUnsupportedError) as e:
            self._launch(config)

        assert '4 CPUs per task instead of the 2 requested' in str(e.value)
        assert 'Slurm job 78 was cancelled before it started.' in str(e.value)
        assert f'on partition {partition!r}' in str(e.value)
        mock_client.submit_job.assert_called_once_with(partition,
                                                       'test-held',
                                                       mock.ANY,
                                                       hold=True)
        mock_client.cancel_job.assert_called_once_with('78')
        mock_client.release_job.assert_not_called()
        mock_record_allocation.assert_not_called()
        mock_record_nodes_allocated.assert_not_called()
        mock_wait_for_job_nodes.assert_not_called()
        mock_wait_for_job_ready.assert_not_called()
        mock_client.get_allocated_partition.assert_not_called()

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_explicit_timeout_passthrough(self, mock_ssh_runner,
                                          mock_slurm_client,
                                          mock_get_partition_info,
                                          mock_get_proctrack_type,
                                          mock_wait_for_job_nodes):
        """When provider_config has provision_timeout, it passes through."""
        from sky.adaptors.slurm import SlurmPartition
        from sky.provision import common

        mock_get_partition_info.return_value = SlurmPartition(name='gpu',
                                                              is_default=False,
                                                              maxtime=7 * 24 *
                                                              60 * 60,
                                                              default_time=None)
        mock_get_proctrack_type.return_value = 'cgroup'

        mock_client = mock.MagicMock()
        mock_client.query_jobs.return_value = []
        mock_client.get_job_nodes.return_value = (['node1'], {
            'node1': '10.0.0.5'
        })
        mock_slurm_client.return_value = mock_client

        mock_runner = mock.MagicMock()
        mock_runner.command_as_user.side_effect = shlex.join
        mock_runner.run.side_effect = lambda cmd, **kwargs: (
            (44, '', '')
            if slurm_instance.SNAPSHOT_MANIFEST_FILENAME in cmd else
            (0, '', ''))
        mock_runner.get_remote_home_dir.return_value = '/home/testuser'
        mock_ssh_runner.return_value = mock_runner

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 120,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 2,
                'memory': 8,
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        slurm_instance._create_virtual_instance(
            region='us-west-2',
            cluster_name='test-timeout-explicit',
            cluster_name_on_cloud='test-timeout-explicit',
            config=config,
        )

        # provision_timeout=120 should be passed to _wait_for_job_nodes
        mock_wait_for_job_nodes.assert_called_once_with(mock_client, mock.ANY,
                                                        120, 'gpu', mock.ANY, 5,
                                                        60)
        # get_job_nodes should be called without wait params
        mock_client.get_job_nodes.assert_called_once_with(mock.ANY)


class TestCreateVirtualInstance:
    """Test slurm_instance._create_virtual_instance() script generation."""

    @pytest.fixture(autouse=True)
    def held_job_check(self):
        """Stub the held-job verification, which test_held_job_check.py
        covers on its own; these tests are about the script and launch flow.
        """
        with patch('sky.provision.slurm.instance._release_if_request_kept'
                  ) as check:
            yield check

    def _setup_mocks(self, mock_ssh_runner, mock_slurm_client,
                     mock_get_partition_info, partition_name):
        """Configure standard mocks for _create_virtual_instance tests."""
        from sky.adaptors.slurm import SlurmPartition

        mock_get_partition_info.return_value = SlurmPartition(
            name=partition_name,
            is_default=False,
            maxtime=7 * 24 * 60 * 60,
            default_time=None)

        mock_client = mock.MagicMock()
        mock_client.query_jobs.return_value = []
        mock_client.get_job_nodes.return_value = (['node1'], {
            'node1': '10.0.0.5'
        })
        mock_slurm_client.return_value = mock_client

        mock_runner = mock.MagicMock()
        mock_runner.command_as_user.side_effect = shlex.join
        mock_runner.run.side_effect = lambda cmd, **kwargs: (
            (44, '', '')
            if slurm_instance.SNAPSHOT_MANIFEST_FILENAME in cmd else
            (0, '', ''))
        mock_runner.get_remote_home_dir.return_value = '/home/testuser'
        mock_ssh_runner.return_value = mock_runner

    @pytest.mark.parametrize('container', [False, True])
    @pytest.mark.parametrize('previously_up', [False, True])
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_snapshot_permission_denied_on_launch(self, mock_ssh_runner,
                                                  mock_slurm_client,
                                                  mock_get_partition_info,
                                                  mock_get_proctrack_type,
                                                  mock_wait_for_job_nodes,
                                                  previously_up, container):
        del mock_wait_for_job_nodes
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'
        config = self._make_non_container_config(2)
        config.prev_cluster_ever_up = previously_up
        if container:
            config.node_config['image_id'] = 'ubuntu:24.04'
        runner = mock_ssh_runner.return_value
        runner.run.side_effect = lambda cmd, **kwargs: (
            (2, '', 'sudo: a password is required')
            if isinstance(cmd, str) and '.sky_snapshots/' in cmd else
            (0, '', ''))

        if previously_up:
            with pytest.raises(exceptions.CommandError):
                self._run_and_capture_script('test-cluster', config)
            mock_slurm_client.return_value.submit_job.assert_not_called()
        else:
            script = self._run_and_capture_script('test-cluster', config)
            mock_slurm_client.return_value.submit_job.assert_called_once()
            if container:
                assert '--container-image=ubuntu:24.04' in script
            assert 'rank0.sqsh' not in script
            assert not any('.sky_snapshots/' in str(call.args[0])
                           for call in runner.run.call_args_list)

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_configuring_allocation_is_reused(self, mock_ssh_runner,
                                              mock_slurm_client,
                                              mock_get_partition_info,
                                              mock_get_proctrack_type,
                                              mock_wait_for_job_nodes):
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'
        client = mock_slurm_client.return_value
        client.query_jobs.side_effect = (lambda name, states: ['42']
                                         if 'configuring' in states else [])

        record = slurm_instance._create_virtual_instance(
            region='us-west-2',
            cluster_name='test-cluster',
            cluster_name_on_cloud='test-cluster',
            config=self._make_non_container_config(2),
        )

        client.submit_job.assert_not_called()
        mock_wait_for_job_nodes.assert_called_once()
        assert record.head_instance_id == slurm_utils.instance_id('42', 'node1')

    @pytest.mark.parametrize('existing_job', [False, True])
    @pytest.mark.parametrize('partition', ['cpus', 'cpu-a,cpu-b'])
    @patch('sky.provision.slurm.instance._wait_for_job_ready')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_record_reports_allocated_partition(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_wait_for_job_ready, existing_job, partition, monkeypatch,
            held_job_check):
        del mock_wait_for_job_ready
        held_job_check.side_effect = _REAL_RELEASE_IF_REQUEST_KEPT
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'
        client = mock_slurm_client.return_value
        client.query_jobs.side_effect = (
            lambda name, states: ['42']
            if existing_job and 'running' in states else [])
        client.submit_job.return_value = '42'
        client.get_allocated_partition.return_value = 'cpu-b'
        client.get_job_fields.return_value = {
            'JobState': 'RUNNING' if existing_job else 'PENDING',
            'Reason': 'None' if existing_job else 'JobHeldUser',
            'CPUs/Task': '2',
            'NumNodes': '1',
        }

        def wait_for_nodes(*_args):
            if existing_job:
                client.release_job.assert_not_called()
            else:
                client.release_job.assert_called_once_with('42')
            client.get_allocated_partition.assert_not_called()

        mock_wait_for_job_nodes.side_effect = wait_for_nodes
        inventory = {
            name: slurm.SlurmPartition(name, False, 3600, None)
            for name in ('cpu-a', 'cpu-b')
        }
        monkeypatch.setattr(slurm_utils, 'get_partition_infos',
                            lambda _: inventory)
        config = self._make_non_container_config(2)
        config.provider_config['partition'] = partition
        if existing_job:
            # A resumed allocation must survive changed partition defaults.
            inventory['cpu-b'] = slurm.SlurmPartition('cpu-b', False, 7200,
                                                      None)

        record = slurm_instance._create_virtual_instance(
            region='us-west-2',
            cluster_name='test-cluster',
            cluster_name_on_cloud='test-cluster',
            config=config,
        )

        if existing_job:
            client.submit_job.assert_not_called()
        else:
            client.submit_job.assert_called_once_with(partition,
                                                      'test-cluster',
                                                      mock.ANY,
                                                      hold=True)
        if ',' in partition:
            client.get_allocated_partition.assert_called_once_with('42')
        else:
            client.get_allocated_partition.assert_not_called()
        assert record.zone == ('cpu-b' if ',' in partition else partition)

    @pytest.mark.parametrize('state', ['CONFIGURING', 'RUNNING'])
    def test_partition_lookup_uses_submit_user_command(self, state):
        client = object.__new__(slurm.SlurmClient)
        client._runner = mock.Mock()
        client._runner.run.return_value = (0, f'{state}|cpu-b,cpu-a', '')
        assert client.get_allocated_partition('42') == 'cpu-b'
        assert client._runner.run.call_args.args[0] == [
            'squeue', '-h', '--jobs', '42', '-o', '%T|%P'
        ]

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_corrupt_snapshot_blocks_restart(self, mock_ssh_runner,
                                             mock_slurm_client,
                                             mock_get_partition_info,
                                             mock_get_proctrack_type,
                                             mock_wait_for_job_nodes):
        del mock_wait_for_job_nodes
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'
        mock_ssh_runner.return_value.run.return_value = (0, '{', '')
        mock_ssh_runner.return_value.run.side_effect = None
        config = self._make_non_container_config(2)
        config.prev_cluster_ever_up = True
        with pytest.raises(RuntimeError, match='not valid JSON'):
            self._run_and_capture_script('test-cluster', config)
        mock_slurm_client.return_value.submit_job.assert_not_called()

    @pytest.mark.parametrize('old_image', ['ubuntu:24.04', 'debian:12'])
    @patch('sky.provision.slurm.instance._read_snapshot_manifest')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_fresh_launch_ignores_readable_orphan(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_read_manifest, old_image):
        del mock_wait_for_job_nodes
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'
        mock_read_manifest.return_value = {
            'version': slurm_instance.SNAPSHOT_MANIFEST_VERSION,
            'generation': 'a' * 32,
            'image_id': old_image,
            'has_job_db': True,
            'nodes': ['old-node'],
        }
        config = self._make_non_container_config(2)
        config.node_config['image_id'] = 'ubuntu:24.04'
        config.provider_config['snapshot_id'] = 'b' * 32

        script = self._run_and_capture_script('test-cluster', config)

        mock_read_manifest.assert_not_called()
        mock_slurm_client.return_value.submit_job.assert_called_once()
        assert '--container-image=ubuntu:24.04' in script
        assert 'rank0.sqsh' not in script
        assert 'cp -f ' not in script
        assert f'/test-cluster/{"b" * 32}/manifest.json' in script

    @pytest.mark.parametrize('cached', [False, True])
    def test_generated_term_handler_preserves_exit_code(self, tmp_path, cached):
        script = (SBATCH_TESTDATA_DIR / 'basic.sh').read_text()
        start = script.index('terminate() {')
        end = script.index('trap terminate TERM', start)
        handler = script[start:end]
        # Substitute only the runtime path; execute the generated shell body.
        runtime = re.search(r'export SKY_RUNTIME_DIR=(\S+)', handler).group(1)
        handler = handler.replace(runtime, str(tmp_path))
        state = tmp_path / '.sky'
        state.mkdir()
        with sqlite3.connect(state / 'jobs.db') as conn:
            conn.execute('CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, '
                         'status TEXT, exit_codes TEXT)')
            conn.execute("INSERT INTO jobs VALUES (1, 'FAILED', '143')")
        cache = Path(str(tmp_path) + '.exitcode.123')
        stale_cache = Path(str(tmp_path) + '.exitcode.122')
        stale_cache.write_text('0\n')
        if cached:
            cache.write_text('143\n')
            (state / 'jobs.db').unlink()
        try:
            result = subprocess.run(['bash', '-c', handler + '\nterminate'],
                                    env={
                                        **os.environ, 'SLURM_JOB_ID': '123'
                                    },
                                    capture_output=True,
                                    text=True,
                                    check=False)
            assert result.returncode == 143
            assert result.stderr == ''
        finally:
            cache.unlink(missing_ok=True)
            stale_cache.unlink()

    @pytest.mark.parametrize('exit_code', [0, 7])
    def test_container_exit_cleanup_preserves_result_during_term(
            self, tmp_path, exit_code):
        script = (SBATCH_TESTDATA_DIR / 'containers.sh').read_text()
        start = script.index('cleanup() {')
        end = script.index('# Create sky home directory', start)
        handlers = script[start:end]
        handlers = handlers.replace('/tmp/test-cluster', str(tmp_path / 'run'))
        handlers = handlers.replace('/home/testuser', str(tmp_path / 'home'))
        cache = tmp_path / 'run.exitcode.123'
        cache.write_text(f'{exit_code}\n')
        # Deliver the batch TERM after cleanup has removed the task state.
        stub = f"""
srun() {{
    command rm -f {cache}
    kill -TERM $$
}}
"""
        result = subprocess.run(['bash', '-c', stub + handlers + '\nexit 143'],
                                env={
                                    **os.environ, 'SLURM_JOB_ID': '123'
                                },
                                capture_output=True,
                                text=True,
                                check=False)
        assert result.returncode == exit_code, result.stderr

    @pytest.mark.parametrize('remove_rc', [0, 1])
    def test_container_launch_removes_stale_container_first(
            self, tmp_path, remove_rc):
        script = (SBATCH_TESTDATA_DIR / 'containers.sh').read_text()
        start = script.index("srun --overlap --unbuffered --nodes=1 "
                             "--ntasks-per-node=1 bash -c 'while")
        end = script.index('CONTAINER_PIDS+=("$!")', start)
        launch = script[start:end]
        log = tmp_path / 'calls.log'
        fake_bin = tmp_path / 'bin'
        fake_bin.mkdir()
        (fake_bin / 'enroot').write_text(
            '#!/bin/bash\n'
            'case "$1" in\n'
            '  list) echo pyxis_test-cluster ;;\n'
            f'  remove) echo "remove $3" >> {log}; exit {remove_rc} ;;\n'
            'esac\n')
        os.chmod(fake_bin / 'enroot', 0o755)
        stub = f"""
srun() {{
    case "$*" in
        *--container-name=*) echo create >> {log} ;;
        *) bash -c "${{@: -1}}" ;;
    esac
}}
"""
        result = subprocess.run(
            ['bash', '-c', stub + launch + '\nwait'],
            env={
                **os.environ, 'PATH': f'{fake_bin}:{os.environ["PATH"]}'
            },
            capture_output=True,
            text=True,
            check=False)
        calls = log.read_text().splitlines()
        if remove_rc == 0:
            assert result.returncode == 0, result.stderr
            assert calls == ['remove pyxis_test-cluster', 'create']
        else:
            assert result.returncode == 1
            assert calls == ['remove pyxis_test-cluster']
            assert 'Failed to remove stale container' in result.stderr

    def _run_and_capture_script(self, cluster_name, config) -> str:
        """Run _create_virtual_instance and capture the generated script."""
        written_script = None

        def capture_write(content):
            nonlocal written_script
            written_script = content

        with patch('tempfile.NamedTemporaryFile') as mock_tempfile:
            mock_file = mock.MagicMock()
            mock_file.__enter__.return_value = mock_file
            mock_file.write.side_effect = capture_write
            mock_tempfile.return_value = mock_file

            slurm_instance._create_virtual_instance(
                region='us-west-2',
                cluster_name=cluster_name,
                cluster_name_on_cloud=cluster_name,
                config=config,
            )

        assert written_script is not None, 'Script was not written'
        assert isinstance(written_script, str)
        return written_script

    @staticmethod
    def _make_non_container_config(cpus):
        from sky.provision import common

        return common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'root',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'cpus',
                'provision_timeout': 300,
                'slurm_user': 'alice',
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': cpus,
                'memory': 8,
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_container_script_format(self, mock_ssh_runner, mock_slurm_client,
                                     mock_get_partition_info,
                                     mock_get_proctrack_type,
                                     mock_wait_for_job_nodes):
        """Test that sbatch provision script for containers is correct."""
        from sky.provision import common

        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'gpu')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 300,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 4,
                'memory': 16,
                'accelerator_type': 'A100',
                'accelerator_count': 2,
                'image_id': 'nvcr.io/nvidia/pytorch:24.01-py3',
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        written_script = self._run_and_capture_script('test-cluster', config)
        assert_sbatch_matches_snapshot('containers', written_script)

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_restore_cleans_leftover_shared_state(self, mock_ssh_runner,
                                                  mock_slurm_client,
                                                  mock_get_partition_info,
                                                  mock_get_proctrack_type,
                                                  mock_wait_for_job_nodes):
        """A restore empties the shared home before runtime setup runs."""
        from sky.provision import common

        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'gpu')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 300,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 4,
                'memory': 16,
                'image_id': 'nvcr.io/nvidia/pytorch:24.01-py3',
            },
            count=1,
            tags={},
            resume_stopped_nodes=True,
            ports_to_open_on_launch=None,
        )
        config.prev_cluster_ever_up = True
        manifest = {
            'version': slurm_instance.SNAPSHOT_MANIFEST_VERSION,
            'generation': '0123456789abcdef0123456789abcdef',
            'image_id': 'nvcr.io/nvidia/pytorch:24.01-py3',
            'created_at': 1234.5,
            'has_job_db': False,
            'nodes': ['node1'],
        }
        cleanup_script = slurm_instance._remove_shared_state_script(
            '/home/testuser/.sky_clusters/test-cluster', preserve_logs=True)
        submitted = {}

        def check_submit(partition, cluster_name, tgt_path, hold=False):
            del partition, cluster_name, tgt_path
            submitted['cleanup_seen'] = any(
                call.args[0] == cleanup_script
                for call in mock_ssh_runner.return_value.run.call_args_list)
            return '5576'

        mock_slurm_client.return_value.submit_job.side_effect = check_submit

        with patch('tempfile.NamedTemporaryFile') as mock_tempfile:
            mock_file = mock.MagicMock()
            mock_file.__enter__.return_value = mock_file
            mock_tempfile.return_value = mock_file
            with patch.object(slurm_instance,
                              '_read_snapshot_manifest',
                              return_value=manifest):
                slurm_instance._create_virtual_instance(
                    region='us-west-2',
                    cluster_name='test-cluster',
                    cluster_name_on_cloud='test-cluster',
                    config=config,
                )

        run_commands = [
            call.args[0]
            for call in mock_ssh_runner.return_value.run.call_args_list
        ]
        assert cleanup_script in run_commands
        # The cleanup must precede the sbatch submission: afterwards the
        # sbatch writes control files into the home, which the cleanup
        # must not delete.
        assert submitted['cleanup_seen'] is True

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_fresh_launch_keeps_shared_state(self, mock_ssh_runner,
                                             mock_slurm_client,
                                             mock_get_partition_info,
                                             mock_get_proctrack_type,
                                             mock_wait_for_job_nodes):
        """Without a snapshot, the shared home is not cleaned at provision."""
        from sky.provision import common

        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'gpu')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 300,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 4,
                'memory': 16,
                'image_id': 'nvcr.io/nvidia/pytorch:24.01-py3',
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        with patch('tempfile.NamedTemporaryFile') as mock_tempfile:
            mock_file = mock.MagicMock()
            mock_file.__enter__.return_value = mock_file
            mock_tempfile.return_value = mock_file
            slurm_instance._create_virtual_instance(
                region='us-west-2',
                cluster_name='test-cluster',
                cluster_name_on_cloud='test-cluster',
                config=config,
            )

        cleanup_script = slurm_instance._remove_shared_state_script(
            '/home/testuser/.sky_clusters/test-cluster', preserve_logs=True)
        run_commands = [
            call.args[0]
            for call in mock_ssh_runner.return_value.run.call_args_list
        ]
        assert cleanup_script not in run_commands

        config.node_config['volume_mounts'] = [
            {
                'path': '/data',
                'volume_name': '',
                'volume_config': {
                    'config': {
                        'host_path': '/host/data',
                        'mode': 'ro',
                    },
                },
                'is_ephemeral': False,
            },
            {
                'path': '/scratch',
                'volume_name': '',
                'volume_config': {
                    'config': {
                        'host_path': '/nvme/$SLURM_JOB_ID',
                        'mode': 'rw',
                    },
                },
                'is_ephemeral': False,
            },
            {
                # No 'mode': must fail closed to read-only.
                'path': '/models',
                'volume_name': '',
                'volume_config': {
                    'config': {
                        'host_path': '/host/models',
                    },
                },
                'is_ephemeral': False,
            },
        ]
        mounted_script = self._run_and_capture_script('test-cluster-mounted',
                                                      config)
        assert ('--container-mounts="/home/testuser:/home/testuser,'
                '/tmp/ccache_$(id -u):/var/cache/ccache,'
                '/tmp/test-cluster-mounted/.sky:/tmp/test-cluster-mounted/.sky,'
                '/host/data:/data:ro,/nvme/$SLURM_JOB_ID:/scratch,'
                '/host/models:/models:ro"' in mounted_script)

    @pytest.mark.parametrize('snapshot_id', [None, 'b' * 32])
    @patch('sky.provision.slurm.instance._validate_snapshot_files')
    @patch('sky.provision.slurm.instance._read_snapshot_manifest')
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_multi_node_snapshot_restore_script(
            self, mock_ssh_runner, mock_slurm_client, mock_get_partition_info,
            mock_get_proctrack_type, mock_wait_for_job_nodes,
            mock_read_manifest, mock_validate_files, snapshot_id):
        from sky.provision import common

        del mock_wait_for_job_nodes
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'gpu')
        mock_get_proctrack_type.return_value = 'cgroup'
        cluster_name = 'test-cluster-restore'
        snapshot_dir = (
            f'/home/testuser/{slurm_instance.SNAPSHOT_DIRECTORY_NAME}'
            f'/{cluster_name}')
        if snapshot_id is not None:
            snapshot_dir += f'/{snapshot_id}'
        generation = '0123456789abcdef0123456789abcdef'
        generation_dir = slurm_instance._snapshot_generation_dir(
            snapshot_dir, generation)
        mock_read_manifest.return_value = {
            'version': slurm_instance.SNAPSHOT_MANIFEST_VERSION,
            'generation': generation,
            'image_id': 'ubuntu:24.04',
            'created_at': 1234.5,
            'has_job_db': True,
            'nodes': ['old-node-0', 'old-node-1'],
        }
        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 300,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 4,
                'memory': 16,
                'image_id': 'ubuntu:24.04',
            },
            count=2,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        config.prev_cluster_ever_up = True
        if snapshot_id is not None:
            config.provider_config['snapshot_id'] = snapshot_id
        script = self._run_and_capture_script(cluster_name, config)

        mock_validate_files.assert_called_once()
        assert ('mapfile -t SKY_NODES < <(scontrol show hostnames '
                '"$(squeue -h --jobs "$SLURM_JOB_ID" -o %N)")') in script
        assert '-w "${SKY_NODES[0]}"' in script
        assert '-w "${SKY_NODES[1]}"' in script
        assert f'--container-image={generation_dir}/rank0.sqsh' in script
        assert f'--container-image={generation_dir}/rank1.sqsh' in script
        assert script.count('--job-name=sky-container-keeper') == 2
        assert 'apt-get update' not in script
        assert 'echo \'alias sudo=""\' >> ~/.bashrc' not in script
        stale_cleanup = 'enroot remove -f "$candidate"'
        assert stale_cleanup in script
        assert script.index(stale_cleanup) < script.index(
            f'--container-image={generation_dir}/rank0.sqsh')
        restore_job_db = f'cp -f {generation_dir}/jobs.db'
        assert restore_job_db in script
        assert script.index(restore_job_db) < script.index(
            f'--container-image={generation_dir}/rank0.sqsh')
        assert script.count('CONTAINER_PIDS+=("$!")') == 2
        readiness_check = 'done < <(enroot list -f)'
        assert readiness_check in script
        assert ('job_target="pyxis_${SLURM_JOB_ID}_"'
                'test-cluster-restore' in script)
        assert script.index(readiness_check) > script.index(
            f'--container-image={generation_dir}/rank1.sqsh')
        assert script.index(readiness_check) < script.index(
            'touch /home/testuser/.sky_clusters/'
            'test-cluster-restore/.sky_sbatch_ready')
        consume_snapshot = f'rm -rf -- {snapshot_dir}'
        ready_signal = ('touch /home/testuser/.sky_clusters/'
                        'test-cluster-restore/.sky_sbatch_ready')
        assert script.index(readiness_check) < script.index(consume_snapshot)
        assert script.index(consume_snapshot) < script.index(ready_signal)

    @pytest.mark.parametrize('path', [
        '/host/data,other',
        '/host/data:/other',
        '/host/data with-space',
        '/host/"data"',
        '/host/`id`',
        '/host/$(id)',
        '/host/${HOME}',
        '/host/data\nmalicious',
        'relative/path',
    ])
    def test_container_mount_rejects_unsafe_paths(self, path):
        with pytest.raises(ValueError, match='Invalid Pyxis container mount'):
            slurm_instance._validate_pyxis_mount_path(path, 'source')

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_non_container_script_format(self, mock_ssh_runner,
                                         mock_slurm_client,
                                         mock_get_partition_info,
                                         mock_get_proctrack_type,
                                         mock_wait_for_job_nodes):
        """Test that sbatch provision script without containers is correct."""
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = self._make_non_container_config(cpus=2)
        written_script = self._run_and_capture_script(
            'test-cluster-no-container', config)

        assert_sbatch_matches_snapshot('basic', written_script)
        assert mock_slurm_client.call_args.kwargs['slurm_user'] == 'alice'
        assert mock_ssh_runner.call_args.kwargs['slurm_user'] == 'alice'

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_fractional_cpus_are_rounded_up(self, mock_ssh_runner,
                                            mock_slurm_client,
                                            mock_get_partition_info,
                                            mock_get_proctrack_type,
                                            mock_wait_for_job_nodes):
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = self._make_non_container_config(cpus=1.5)
        written_script = self._run_and_capture_script(
            'test-cluster-fractional-cpus', config)

        assert '#SBATCH --cpus-per-task=2' in written_script

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_skylet_keeper_block_non_container(self, mock_ssh_runner,
                                               mock_slurm_client,
                                               mock_get_partition_info,
                                               mock_get_proctrack_type,
                                               mock_wait_for_job_nodes):
        """Keeper step precedes the final anchor and runs the start spec."""
        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = self._make_non_container_config(cpus=2)
        script = self._run_and_capture_script('test-keeper', config)

        keeper_idx = script.index('( while true; do SKY_HEAD_NODE=')
        anchor_idx = script.rindex('sleep infinity\n')
        # The keeper is backgrounded before the allocation-lifetime anchor.
        assert keeper_idx < anchor_idx
        keeper_line = script[keeper_idx:script.index('\n', keeper_idx)]
        assert ('srun --overlap --jobid=$SLURM_JOB_ID --nodes=1 --ntasks=1 '
                '--job-name=sky-skylet-keeper --nodelist=$SKY_HEAD_NODE'
               ) in keeper_line
        # Outer retry loop: the batch script restarts the step itself.
        assert keeper_line.endswith('sleep 5; done ) &')
        # Head node is resolved in-script from the allocation.
        # The head node is resolved inside the retry loop, like get_job_nodes().
        assert ('SKY_HEAD_NODE=$(scontrol show hostnames '
                '"$(squeue -h --jobs "$SLURM_JOB_ID" -o %N)" | head -n1); '
                '[ -n "$SKY_HEAD_NODE" ] && srun') in keeper_line
        # The loop runs the start spec from the runtime dir, foreground.
        assert constants.SKYLET_START_FILE in keeper_line
        assert 'while true; do' in keeper_line
        # The keeper sets HOME; attempt_skylet may write the spec
        # in-container where HOME is /root.
        assert ('HOME=/home/testuser/.sky_clusters/test-keeper bash'
                in keeper_line)
        # Non-container keeper must not attach to a pyxis container.
        assert '--container-name' not in keeper_line

    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_skylet_keeper_block_container(self, mock_ssh_runner,
                                           mock_slurm_client,
                                           mock_get_partition_info,
                                           mock_get_proctrack_type,
                                           mock_wait_for_job_nodes):
        """Container keeper stays host-side: no container attach args."""
        from sky.provision import common

        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'gpu')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'gpu',
                'provision_timeout': 300,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 4,
                'memory': 16,
                'image_id': 'nvcr.io/nvidia/pytorch:24.01-py3',
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )
        script = self._run_and_capture_script('test-keeper-ctr', config)

        keeper_idx = script.index('( while true; do SKY_HEAD_NODE=')
        anchor_idx = script.rindex('\nwait -n "${CONTAINER_PIDS[@]}"\n')
        assert keeper_idx < anchor_idx
        keeper_line = script[keeper_idx:script.index('\n', keeper_idx)]
        assert ('srun --overlap --jobid=$SLURM_JOB_ID --nodes=1 --ntasks=1 '
                '--job-name=sky-skylet-keeper --nodelist=$SKY_HEAD_NODE'
               ) in keeper_line
        # The keeper never attaches the container: Slurm CLIs are host-only.
        assert '--container-name' not in keeper_line
        assert '--container-remap-root' not in keeper_line
        assert constants.SKYLET_START_FILE in keeper_line
        # The keeper sets the host-correct HOME when running the spec.
        assert ('HOME=/home/testuser/.sky_clusters/test-keeper-ctr bash'
                in keeper_line)
        # Outer retry loop: the batch script restarts the step itself.
        assert keeper_line.endswith('sleep 5; done ) &')

    @pytest.mark.parametrize('memory_gb,expected_mem_mb', [
        (0.5, 512),
        (1.5, 1536),
        (8, 8192),
        (16, 16384),
        (0.25, 256),
    ])
    @patch('sky.provision.slurm.instance._wait_for_job_nodes')
    @patch('sky.provision.slurm.instance.slurm_utils.get_proctrack_type')
    @patch('sky.provision.slurm.instance.slurm_utils.get_partition_info')
    @patch('sky.provision.slurm.instance.slurm.SlurmClient')
    @patch('sky.provision.slurm.instance.command_runner.'
           'SlurmLoginNodeCommandRunner')
    def test_fractional_memory_converted_to_mb(self, mock_ssh_runner,
                                               mock_slurm_client,
                                               mock_get_partition_info,
                                               mock_get_proctrack_type,
                                               mock_wait_for_job_nodes,
                                               memory_gb, expected_mem_mb):
        """Test that fractional GB memory is correctly converted to MB."""
        from sky.provision import common

        self._setup_mocks(mock_ssh_runner, mock_slurm_client,
                          mock_get_partition_info, 'cpus')
        mock_get_proctrack_type.return_value = 'cgroup'

        config = common.ProvisionConfig(
            provider_config={
                'ssh': {
                    'hostname': 'login.example.com',
                    'port': '22',
                    'user': 'testuser',
                    'private_key': '/path/to/key',
                },
                'cluster': 'test-slurm',
                'partition': 'cpus',
                'provision_timeout': 300,
                'sky_base_dir': '/home/testuser',
            },
            authentication_config={},
            docker_config={},
            node_config={
                'cpus': 2,
                'memory': memory_gb,
            },
            count=1,
            tags={},
            resume_stopped_nodes=False,
            ports_to_open_on_launch=None,
        )

        written_script = self._run_and_capture_script('test-cluster-frac-mem',
                                                      config)
        assert f'#SBATCH --mem={expected_mem_mb}M' in written_script


class TestGetPendingJobCount:
    """Test SlurmClient.get_pending_job_count()."""

    @patch('sky.adaptors.slurm.SlurmClient._run_slurm_cmd')
    def test_basic_count(self, mock_run):
        """Test counting pending jobs in a partition."""
        mock_run.return_value = (0, '100\n101\n102\n', '')
        client = slurm.SlurmClient(is_inside_slurm_cluster=True)
        count = client.get_pending_job_count('gpu')
        assert count == 3

    @patch('sky.adaptors.slurm.SlurmClient._run_slurm_cmd')
    def test_exclude_own_job(self, mock_run):
        """Test excluding our own job from the count."""
        mock_run.return_value = (0, '100\n101\n102\n', '')
        client = slurm.SlurmClient(is_inside_slurm_cluster=True)
        count = client.get_pending_job_count('gpu', exclude_job_id='101')
        assert count == 2

    @patch('sky.adaptors.slurm.SlurmClient._run_slurm_cmd')
    def test_empty_queue(self, mock_run):
        """Test empty pending queue returns 0."""
        mock_run.return_value = (0, '', '')
        client = slurm.SlurmClient(is_inside_slurm_cluster=True)
        count = client.get_pending_job_count('gpu')
        assert count == 0

    @patch('sky.adaptors.slurm.SlurmClient._run_slurm_cmd')
    def test_command_failure(self, mock_run):
        """Test that command failure returns -1."""
        mock_run.return_value = (1, '', 'error')
        client = slurm.SlurmClient(is_inside_slurm_cluster=True)
        count = client.get_pending_job_count('gpu')
        assert count == -1

    @patch('sky.adaptors.slurm.SlurmClient._run_slurm_cmd')
    def test_only_own_job(self, mock_run):
        """Test that excluding our own job from single-entry queue returns 0."""
        mock_run.return_value = (0, '100\n', '')
        client = slurm.SlurmClient(is_inside_slurm_cluster=True)
        count = client.get_pending_job_count('gpu', exclude_job_id='100')
        assert count == 0


class TestOnPendingMessage:
    """Test the _on_pending callback message formatting."""

    @pytest.mark.parametrize('reason,pending_count,expected', [
        ('Resources', 12, 'Launching (pending: Resources, 12 others pending)'),
        ('Priority', 1, 'Launching (pending: Priority, 1 other pending)'),
        ('Resources', 0, 'Launching (pending: Resources)'),
        (None, 5, 'Launching (5 others pending)'),
        (None, None, 'Launching'),
        (None, 0, 'Launching'),
        ('Priority', None, 'Launching (pending: Priority)'),
    ])
    def test_on_pending_message_format(self, reason, pending_count, expected):
        """Test _on_pending callback formats messages correctly."""
        parts = []
        if reason:
            parts.append(f'pending: {reason}')
        if pending_count is not None and pending_count > 0:
            word = 'other' if pending_count == 1 else 'others'
            parts.append(f'{pending_count} {word} pending')
        if parts:
            msg = f'Launching ({", ".join(parts)})'
        else:
            msg = 'Launching'

        assert msg == expected


class TestHelperPathFunctions:
    """Test path helper functions in sky/provision/slurm/instance.py."""

    @pytest.mark.parametrize('base_dir,job_id,expected', [
        ('/home/user', '123', '/home/user/.sky_provision/slurm-123.out'),
        ('/fsx/ubuntu', '456', '/fsx/ubuntu/.sky_provision/slurm-456.out'),
        ('/home/user', '%j', '/home/user/.sky_provision/slurm-%j.out'),
    ])
    def test_sbatch_log_path(self, base_dir, job_id, expected):
        assert slurm_instance._sbatch_log_path(base_dir, job_id) == expected

    @pytest.mark.parametrize('base_dir,cluster,expected', [
        ('/home/user', 'my-cluster', '/home/user/.sky_clusters/my-cluster'),
        ('/fsx/ubuntu', 'test-abc123', '/fsx/ubuntu/.sky_clusters/test-abc123'),
    ])
    def test_sky_cluster_home_dir(self, base_dir, cluster, expected):
        assert slurm_instance._sky_cluster_home_dir(base_dir,
                                                    cluster) == expected

    @pytest.mark.parametrize('base_dir,cluster,expected', [
        ('/home/user', 'my-cluster', '/home/user/.sky_provision/my-cluster.sh'),
        ('~', 'my-cluster', '~/.sky_provision/my-cluster.sh'),
    ])
    def test_sbatch_provision_script_path(self, base_dir, cluster, expected):
        assert slurm_instance._sbatch_provision_script_path(base_dir,
                                                            cluster) == expected

    @pytest.mark.parametrize('tmpdir,cluster,expected', [
        (None, 'my-cluster', '/tmp/my-cluster'),
        ('/scratch/tmp', 'my-cluster', '/scratch/tmp/my-cluster'),
    ])
    def test_skypilot_runtime_dir(self, tmpdir, cluster, expected):
        assert slurm_instance._skypilot_runtime_dir(tmpdir, cluster) == expected


class TestGetEnv:
    """Test SlurmClient.get_env() parsing."""

    def test_submit_user_path_variables(self):
        client = slurm.SlurmClient('host', 22, 'login', slurm_user='alice')
        with mock.patch.object(
                client,
                '_run_slurm_cmd',
                return_value=
            (0, 'HOME=/home/login\nUSER=login\nLOGNAME=login\nSCRATCH=/fsx\n',
             '')), mock.patch.object(client,
                                     'get_remote_home_dir',
                                     return_value='/home/alice'):
            assert client.get_env() == {
                'HOME': '/home/alice',
                'USER': 'alice',
                'LOGNAME': 'alice',
                'SCRATCH': '/fsx',
            }

    @pytest.mark.parametrize('env_failure', [None, 'returncode', 'exception'])
    @pytest.mark.parametrize('home_failure', [False, True])
    def test_best_effort_submit_user_env(self, env_failure, home_failure,
                                         caplog, monkeypatch):
        monkeypatch.setattr(slurm.logger, 'handlers', [caplog.handler])
        client = slurm.SlurmClient('host', 22, 'login', slurm_user='alice')
        with mock.patch.object(client, '_run_slurm_cmd') as run, \
                mock.patch.object(client, 'get_remote_home_dir') as home:
            run.return_value = (0,
                                'HOME=/home/login\nUSER=login\nSCRATCH=/fsx\n',
                                '')
            if env_failure == 'returncode':
                run.return_value = (1, 'HOME=/home/login\n', 'env denied')
            elif env_failure == 'exception':
                run.side_effect = OSError('env connection failed')
            home.return_value = '/home/alice'
            if home_failure:
                home.side_effect = ValueError('home lookup failed')

            env = client.get_env()

        expected = {'USER': 'alice', 'LOGNAME': 'alice'}
        if env_failure is None:
            expected['SCRATCH'] = '/fsx'
        if not home_failure:
            expected['HOME'] = '/home/alice'
        assert env == expected
        home.assert_called_once_with()
        assert ('Failed to fetch remote env from host'
                in caplog.text) == (env_failure is not None)
        if env_failure == 'returncode':
            assert 'exit code 1' in caplog.text
            assert 'env denied' in caplog.text
        elif env_failure == 'exception':
            assert 'env connection failed' in caplog.text
        assert ('omitting HOME from path expansion'
                in caplog.text) == home_failure
        if home_failure:
            assert "Slurm user 'alice'" in caplog.text
            assert 'home lookup failed' in caplog.text

    def test_command_exception_without_submit_user(self, caplog, monkeypatch):
        monkeypatch.setattr(slurm.logger, 'handlers', [caplog.handler])
        client = slurm.SlurmClient('host', 22, 'login')
        with mock.patch.object(client, '_run_slurm_cmd',
                               side_effect=OSError('connection failed')), \
                mock.patch.object(client, 'get_remote_home_dir') as home:
            assert client.get_env() == {}
        home.assert_not_called()
        assert 'Failed to fetch remote env from host' in caplog.text

    def test_parses_env_output(self):
        client = mock.MagicMock(spec=slurm.SlurmClient)
        client.slurm_user = None
        client._run_slurm_cmd.return_value = (
            0, 'HOME=/home/ubuntu\nUSER=ubuntu\n', '')
        # Call the real method with the mocked client
        env = slurm.SlurmClient.get_env(client)
        assert env == {'HOME': '/home/ubuntu', 'USER': 'ubuntu'}

    def test_handles_values_with_equals(self):
        client = mock.MagicMock(spec=slurm.SlurmClient)
        client.slurm_user = None
        client._run_slurm_cmd.return_value = (0,
                                              'PATH=/usr/bin:/bin\nFOO=a=b\n',
                                              '')
        env = slurm.SlurmClient.get_env(client)
        assert env['PATH'] == '/usr/bin:/bin'
        assert env['FOO'] == 'a=b'

    def test_command_failure_returns_empty(self):
        client = mock.MagicMock(spec=slurm.SlurmClient)
        client.slurm_user = None
        client.ssh_host = 'host'
        client._run_slurm_cmd.return_value = (1, '', 'Connection refused')
        env = slurm.SlurmClient.get_env(client)
        assert env == {}


class TestExpandPathVars:
    """Test expand_path_vars with Python-side variable expansion."""

    REMOTE_ENV = {'USER': 'ubuntu', 'HOME': '/home/ubuntu'}

    def test_expands_dollar_var(self):
        result = slurm_utils.expand_path_vars('/fsx/$USER', self.REMOTE_ENV)
        assert result == '/fsx/ubuntu'

    def test_expands_braced_var(self):
        result = slurm_utils.expand_path_vars('/fsx/${USER}', self.REMOTE_ENV)
        assert result == '/fsx/ubuntu'

    def test_expands_multiple_vars(self):
        result = slurm_utils.expand_path_vars('$HOME/$USER', self.REMOTE_ENV)
        assert result == '/home/ubuntu/ubuntu'

    def test_unknown_var_left_unchanged(self):
        result = slurm_utils.expand_path_vars('/fsx/$UNKNOWN', self.REMOTE_ENV)
        assert result == '/fsx/$UNKNOWN'

    def test_no_vars_passthrough(self):
        result = slurm_utils.expand_path_vars('/fsx/ubuntu', self.REMOTE_ENV)
        assert result == '/fsx/ubuntu'

    def test_injection_not_expanded(self):
        # Even if someone puts shell metacharacters in config,
        # they are never sent to a shell — just literal string replacement.
        result = slurm_utils.expand_path_vars('/home/; rm -rf /',
                                              self.REMOTE_ENV)
        assert result == '/home/; rm -rf /'


class TestResolveSkyBaseDir:
    """Tests initial Slurm cluster state directory resolution."""

    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config',
           return_value='/fsx/$USER')
    def test_resolves_configured_workdir(self, mock_get_config):
        client = mock.MagicMock(spec=slurm.SlurmClient)
        client.get_env.return_value = {'USER': 'alice'}

        result = slurm_utils.resolve_sky_base_dir('my-cluster', client)

        assert result == '/fsx/alice'
        mock_get_config.assert_called_once_with(cloud='slurm',
                                                region='my-cluster',
                                                keys=('workdir',),
                                                default_value=None)
        client.get_remote_home_dir.assert_not_called()

    @patch('sky.provision.slurm.utils.skypilot_config.'
           'get_effective_region_config',
           return_value=None)
    def test_uses_remote_home_without_workdir(self, mock_get_config):
        client = mock.MagicMock(spec=slurm.SlurmClient)
        client.get_remote_home_dir.return_value = '/home/alice'

        result = slurm_utils.resolve_sky_base_dir('my-cluster', client)

        assert result == '/home/alice'
        mock_get_config.assert_called_once()
        client.get_env.assert_not_called()


class TestSlurmQuotaConfig:
    """`slurm.quota.{queue,account}` land in sbatch_options as qos/account."""

    def _sbatch_options(self, tmp_path, config, overrides=None):
        # pylint: disable=protected-access
        return TestSbatchOptionsPrecedence(
        )._load_config_and_get_sbatch_options(
            tmp_path, config, cluster_config_overrides=overrides)

    def test_queue_sets_qos(self, tmp_path):
        result = self._sbatch_options(tmp_path, {
            'slurm': {
                'quota': {
                    'queue': 'normal'
                },
            },
        })
        assert result == {'qos': 'normal'}

    def test_account_sets_account(self, tmp_path):
        result = self._sbatch_options(tmp_path, {
            'slurm': {
                'quota': {
                    'queue': 'high',
                    'account': 'pre-training'
                },
            },
        })
        assert result == {'qos': 'high', 'account': 'pre-training'}

    def test_quota_wins_over_sbatch_options_at_any_scope(self, tmp_path):
        """A cloud-level `quota.queue` beats a partition-level sbatch qos.

        Short-form spellings are dropped so the job never carries two
        directives for the same option.
        """
        result = self._sbatch_options(
            tmp_path, {
                'slurm': {
                    'quota': {
                        'queue': 'quota-qos',
                        'account': 'quota-account',
                    },
                    'sbatch_options': {
                        'A': 'short-account',
                        'constraint': 'skylake',
                    },
                    'cluster_configs': {
                        'mycluster': {
                            'partition_configs': {
                                'gpu': {
                                    'sbatch_options': {
                                        'qos': 'partition-qos',
                                        'q': 'short-qos',
                                    },
                                },
                            },
                        },
                    },
                },
            })
        assert result == {
            'qos': 'quota-qos',
            'account': 'quota-account',
            'constraint': 'skylake',
        }

    def test_sbatch_options_kept_without_quota(self, tmp_path):
        result = self._sbatch_options(
            tmp_path, {
                'slurm': {
                    'sbatch_options': {
                        'qos': 'sbatch-qos',
                        'account': 'sbatch-account',
                    },
                },
            })
        assert result == {'qos': 'sbatch-qos', 'account': 'sbatch-account'}

    def test_workspace_routes_to_its_queue(self, tmp_path):
        """A workspace pin outranks every global scope, partition included."""
        config = {
            'slurm': {
                'quota': {
                    'queue': 'global-qos'
                },
                'cluster_configs': {
                    'mycluster': {
                        'partition_configs': {
                            'gpu': {
                                'quota': {
                                    'queue': 'global-partition-qos',
                                    'account': 'global-partition-account',
                                },
                            },
                        },
                    },
                },
            },
            'workspaces': {
                'pre-training': {
                    'slurm': {
                        'quota': {
                            'queue': 'pretraining-qos',
                            'account': 'pre-training',
                        },
                    },
                },
                'other': {},
            },
        }
        with skypilot_config.local_active_workspace_ctx('pre-training'):
            result = self._sbatch_options(tmp_path, config)
        assert result == {'qos': 'pretraining-qos', 'account': 'pre-training'}

        with skypilot_config.local_active_workspace_ctx('other'):
            result = self._sbatch_options(tmp_path, config)
        assert result == {
            'qos': 'global-partition-qos',
            'account': 'global-partition-account',
        }

    def test_task_override_at_partition_scope(self, tmp_path):
        result = self._sbatch_options(
            tmp_path, {
                'slurm': {
                    'cluster_configs': {
                        'mycluster': {
                            'partition_configs': {
                                'gpu': {
                                    'quota': {
                                        'queue': 'server-qos'
                                    },
                                },
                            },
                        },
                    },
                },
            },
            overrides={
                'slurm': {
                    'cluster_configs': {
                        'mycluster': {
                            'partition_configs': {
                                'gpu': {
                                    'quota': {
                                        'queue': 'task-qos'
                                    },
                                },
                            },
                        },
                    },
                },
            })
        assert result == {'qos': 'task-qos'}

    def test_task_override_at_cloud_scope(self, tmp_path):
        result = self._sbatch_options(tmp_path, {'slurm': {}},
                                      overrides={
                                          'slurm': {
                                              'quota': {
                                                  'queue': 'task-qos',
                                                  'account': 'task-account',
                                              },
                                          },
                                      })
        assert result == {'qos': 'task-qos', 'account': 'task-account'}


class TestNamesLimitedToAllowedClusters:
    """Errors, hints and probes must stay within allowed_clusters, so a
    caller never learns about clusters outside it."""

    @pytest.fixture(autouse=True)
    def _clusters(self):
        with patch('sky.provision.slurm.utils.get_all_slurm_cluster_names',
                   return_value=['cl-a', 'cl-b']), \
             patch('sky.skypilot_config.get_workspace_cloud',
                   return_value={'allowed_clusters': ['cl-a']}), \
             patch('sky.provision.slurm.utils.get_partitions',
                   return_value=['secret-part']) as get_partitions, \
             patch('sky.provision.slurm.utils.is_memory_scheduling_enabled',
                   return_value=True) as probe:
            self.get_partitions = get_partitions
            self.probe = probe
            yield

    def _probed(self):
        return [c.args[0] for c in self.probe.call_args_list]

    def test_unknown_cluster_lists_only_allowed(self):
        with pytest.raises(ValueError) as e:
            slurm_cloud.Slurm().validate_region_zone('typo-cl', None)
        assert 'cl-a' in str(e.value)
        assert 'cl-b' not in str(e.value)

    def test_partitions_not_probed_for_cluster_outside_allowed(self):
        # Existing clusters there must still load, so this does not raise.
        assert slurm_cloud.Slurm().validate_region_zone(
            'cl-b', 'typo-part') == ('cl-b', 'typo-part')
        self.get_partitions.assert_not_called()

    def test_partitions_listed_for_allowed_cluster(self):
        with pytest.raises(ValueError) as e:
            slurm_cloud.Slurm().validate_region_zone('cl-a', 'typo-part')
        assert 'secret-part' in str(e.value)

    @pytest.mark.parametrize('region,shown', [('cl-a', True), ('cl-b', False)])
    def test_gpu_partition_map_hint_only_for_allowed(self, region, shown):
        itype = slurm_utils.SlurmInstanceType(4, 16, 1, 'H100').name
        with patch('sky.provision.slurm.utils.lookup_gpu_partition_map',
                   return_value=['h100-part']):
            hint = slurm_cloud.Slurm._gpu_partition_map_hint(itype, region)
        assert ('secret-part' in (hint or '')) == shown

    def test_memory_hint_probes_only_allowed(self):
        with patch('sky.provision.slurm.utils.get_slurm_nodes_info',
                   return_value=[]):
            slurm_cloud.Slurm._get_memory_hint(mock.MagicMock(memory='8'))
        assert self._probed() == ['cl-a']

    @pytest.mark.parametrize('region,probed', [(None, ['cl-a']),
                                               ('cl-a', ['cl-a']),
                                               ('cl-b', [])])
    def test_default_instance_type_probes_only_allowed(self, region, probed):
        slurm_catalog.get_default_instance_type(region=region)
        assert self._probed() == probed


def test_memory_hint_names_clusters_in_sorted_order():
    # With allowed_clusters unset or 'all', the allowed list is built from a
    # set and its order varies between processes; the hint must not.
    with patch.object(slurm_cloud.Slurm,
                      'existing_allowed_clusters',
                      return_value=['cl-c', 'cl-a', 'cl-b']), \
         patch('sky.provision.slurm.utils.is_memory_scheduling_enabled',
               return_value=False):
        hint = slurm_cloud.Slurm._get_memory_hint(mock.MagicMock(memory='8'))
    assert "Cluster 'cl-a'" in hint


class TestRefusedPartitionFailover:
    """A refused partition is filtered out on re-optimization.

    Slurm's partitions are its zones and optimize_by_zone() is True, so the
    optimizer makes one candidate per partition. Failover blocks the refused
    candidate (pinned to its partition), and the optimizer's own filter then
    leaves the next partition. This drives those two real pieces; the full
    optimizer needs a catalog and cluster access.
    """

    def test_refused_partition_is_filtered_and_the_next_one_remains(self):
        region = clouds.Region('mycluster')
        region.set_zones([clouds.Zone('a'), clouds.Zone('b')])
        with patch.object(slurm_cloud.Slurm,
                          'validate_region_zone',
                          side_effect=lambda region, zone: (region, zone)), \
                patch.object(slurm_cloud.Slurm, 'regions_with_offering',
                             return_value=[region]):
            requested = resources_lib.Resources(infra='slurm/mycluster',
                                                instance_type='4CPU--16GB')
            candidates = resources_utils.make_launchables_for_valid_region_zones(
                requested)
            assert [c.zone for c in candidates] == ['a', 'b']
            # What failover blocks when partition a refuses: that candidate.
            refused = candidates[0]
            remaining = optimizer._filter_out_blocked_launchable_resources(  # pylint: disable=protected-access
                candidates, {refused})
        assert [c.zone for c in remaining] == ['b']
