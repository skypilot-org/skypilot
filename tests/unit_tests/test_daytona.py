"""Tests for the Daytona cloud provider."""

import contextlib
import csv
import io
import json
import logging
import subprocess
import time
from types import SimpleNamespace
from unittest import mock

import pytest
import requests

from sky import clouds
from sky import provision
from sky import resources as resources_lib
from sky import sky_logging
from sky.catalog import common as catalog_common
from sky.catalog import daytona_catalog
from sky.catalog.data_fetchers import fetch_daytona
from sky.clouds import daytona
from sky.provision import common as provision_common
from sky.provision import logging as provision_logging
from sky.provision import provisioner
from sky.provision.daytona import instance as daytona_instance
from sky.provision.daytona import utils as daytona_utils
from sky.utils import resources_utils
from sky.utils import status_lib

# A part of the public pricing feed, plus two GPU types that do not exist.
_FEED = {
    'gpus': [
        {
            'type': 'B300',
            'onDemandPricePerHour': 7.1,
            'spotPricePerHour': 4.08
        },
        {
            'type': 'B200',
            'onDemandPricePerHour': 6.25,
            'spotPricePerHour': 3.59
        },
        {
            'type': 'MI355X',
            'onDemandPricePerHour': 6.2,
            'spotPricePerHour': 3.56
        },
        {
            'type': 'H100',
            'onDemandPricePerHour': 4.29,
            'spotPricePerHour': 2.47
        },
        {
            'type': 'RTX-PRO-6000',
            'onDemandPricePerHour': 3.03,
            'spotPricePerHour': 1.74
        },
        {
            'type': 'L40S',
            'onDemandPricePerHour': 1.99,
            'spotPricePerHour': 1.14
        },
        {
            'type': 'RTX-5090',
            'onDemandPricePerHour': 1.29,
            'spotPricePerHour': 0.74
        },
        {
            'type': 'RTX-4090',
            'onDemandPricePerHour': 0.99,
            'spotPricePerHour': 0.57
        },
        {
            'type': 'X9000',
            'onDemandPricePerHour': 1.0,
            'spotPricePerHour': 0.5,
            'vendor': 'nvidia',
            'memoryGiB': 64
        },
        {
            'type': 'MYSTERY-1',
            'onDemandPricePerHour': 1.0,
            'spotPricePerHour': 0.5
        },
    ],
    'resources': {
        'onDemand': {
            'vcpuPerHour': 0.0504,
            'memoryGiBPerHour': 0.0162,
            'diskGiBPerHour': 0.000108
        },
        'spot': {
            'vcpuPerHour': 0.03,
            'memoryGiBPerHour': 0.0093,
            'diskGiBPerHour': 0.000062
        },
    },
}


@pytest.fixture(scope='module')
def _catalog_path(tmp_path_factory):
    path = tmp_path_factory.mktemp('catalog') / 'daytona' / 'vms.csv'
    with mock.patch.object(fetch_daytona, 'fetch_pricing', return_value=_FEED):
        fetch_daytona.create_catalog(str(path))
    return path


@pytest.fixture(autouse=True)
def _use_generated_catalog(monkeypatch, _catalog_path):
    """Use a catalog made by the fetcher instead of the hosted one."""
    monkeypatch.setattr(
        daytona_catalog, '_df',
        catalog_common.LazyDataFrame(str(_catalog_path), lambda: False))


def _response(status_code, body=''):
    response = requests.Response()
    response.status_code = status_code
    response._content = body.encode()  # pylint: disable=protected-access
    return response


@pytest.fixture
def mock_api(monkeypatch):
    """The HTTP call of every Daytona API request, without any waiting."""
    monkeypatch.setenv('DAYTONA_API_KEY', 'dtn_test')
    monkeypatch.setattr(daytona_utils.time, 'sleep', lambda _: None)
    with mock.patch.object(daytona_utils.requests, 'request') as mock_request:
        yield mock_request


class TestDaytonaCredentials:
    """Credential resolution and checking."""

    def test_check_credentials_missing(self, monkeypatch, tmp_path):
        fake_path = tmp_path / 'api_key'
        monkeypatch.setattr(daytona_utils, 'CREDENTIALS_PATH', str(fake_path))
        monkeypatch.setattr(daytona.Daytona, 'get_credentials_path',
                            classmethod(lambda cls: str(fake_path)))
        monkeypatch.delenv('DAYTONA_API_KEY', raising=False)

        valid, msg = daytona.Daytona.check_credentials(
            clouds.CloudCapability.COMPUTE)

        assert not valid
        assert 'Daytona API key not found' in msg

    def test_check_credentials_from_env(self, monkeypatch, tmp_path):
        fake_path = tmp_path / 'api_key'
        monkeypatch.setattr(daytona.Daytona, 'get_credentials_path',
                            classmethod(lambda cls: str(fake_path)))
        monkeypatch.setenv('DAYTONA_API_KEY', 'dtn_test')

        valid, msg = daytona.Daytona.check_credentials(
            clouds.CloudCapability.COMPUTE)

        assert valid
        assert msg is None

    def test_check_credentials_from_file(self, monkeypatch, tmp_path):
        cred_path = tmp_path / 'api_key'
        cred_path.write_text('dtn_test')
        monkeypatch.setattr(daytona.Daytona, 'get_credentials_path',
                            classmethod(lambda cls: str(cred_path)))
        monkeypatch.delenv('DAYTONA_API_KEY', raising=False)

        valid, msg = daytona.Daytona.check_credentials(
            clouds.CloudCapability.COMPUTE)

        assert valid
        assert msg is None

    def test_get_api_key_prefers_env(self, monkeypatch, tmp_path):
        cred_path = tmp_path / 'api_key'
        cred_path.write_text('dtn_file')
        monkeypatch.setattr(daytona_utils, 'CREDENTIALS_PATH', str(cred_path))
        monkeypatch.setenv('DAYTONA_API_KEY', 'dtn_env')

        assert daytona_utils.get_api_key() == 'dtn_env'

    def test_get_api_key_missing_raises(self, monkeypatch, tmp_path):
        monkeypatch.setattr(daytona_utils, 'CREDENTIALS_PATH',
                            str(tmp_path / 'missing'))
        monkeypatch.delenv('DAYTONA_API_KEY', raising=False)

        with pytest.raises(daytona_utils.DaytonaError):
            daytona_utils.get_api_key()


class TestDaytonaStatusMapping:
    """Sandbox state to SkyPilot cluster status mapping."""

    @pytest.mark.parametrize('state,expected', [
        ('started', status_lib.ClusterStatus.UP),
        ('creating', status_lib.ClusterStatus.INIT),
        ('pulling_snapshot', status_lib.ClusterStatus.INIT),
        ('error', status_lib.ClusterStatus.INIT),
        ('stopped', status_lib.ClusterStatus.STOPPED),
        ('stopping', status_lib.ClusterStatus.STOPPED),
        ('archived', status_lib.ClusterStatus.STOPPED),
        ('destroyed', None),
        ('deleted', None),
        (None, None),
    ])
    def test_to_cluster_status(self, state, expected):
        assert daytona_utils.to_cluster_status(state) == expected


class TestDaytonaInstanceTypes:
    """Instance type parsing into sandbox create request bodies."""

    def test_gpu_instance_type(self):
        body = daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
            '2x-H100', use_spot=False)
        assert body == {
            'gpu': 2,
            'gpuType': ['H100'],
            'cpu': 16,
            'memory': 200,
        }

    def test_gpu_instance_type_spot(self):
        body = daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
            '1x-MI355X', use_spot=True)
        assert body['spot'] is True
        assert body['gpuType'] == ['MI355X']

    def test_instance_type_carries_daytona_gpu_type(self):
        body = daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
            '1x-RTX-PRO-6000',
            use_spot=False)
        assert body['gpuType'] == ['RTX-PRO-6000']

    def test_gpu_shape_comes_from_catalog(self):
        body = daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
            '4x-RTX-4090', use_spot=False)
        assert body['cpu'] == 32
        assert body['memory'] == 200  # 50 GiB per consumer GPU.

    def test_new_feed_gpu_needs_no_provisioner_change(self):
        body = daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
            '1x-L40S', use_spot=False)
        assert body == {'gpu': 1, 'gpuType': ['L40S'], 'cpu': 8, 'memory': 100}

    def test_cpu_instance_type(self):
        body = daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
            'cpu-4x-16gb', use_spot=False)
        assert body == {'cpu': 4, 'memory': 16}

    def test_cpu_instance_type_spot_rejected(self):
        with pytest.raises(daytona_utils.DaytonaError):
            daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
                'cpu-4x-16gb',
                use_spot=True)

    def test_unknown_gpu_rejected(self):
        with pytest.raises(ValueError, match='No instance type 1x-B400 found'):
            daytona_utils._instance_type_to_create_body(  # pylint: disable=protected-access
                '1x-B400', use_spot=False)


class TestDaytonaCatalogFetcher:
    """Catalog generation from the public pricing feed."""

    @pytest.fixture
    def rows(self, _catalog_path):
        with open(_catalog_path, encoding='utf-8') as f:
            return {row['InstanceType']: row for row in csv.DictReader(f)}

    def test_every_feed_gpu_with_known_specs_is_cataloged(self, rows):
        accs = {row['AcceleratorName'] for row in rows.values()}
        assert {'B300', 'B200', 'RTXPRO6000', 'L40S', 'RTX5090', 'X9000'
               } <= accs
        assert '1x-MYSTERY-1' not in rows  # No specs: skipped, not guessed.
        assert all(f'{n}x-B200' in rows for n in range(1, 9))

    def test_rows_use_daytona_type_and_feed_prices(self, rows):
        row = rows['2x-RTX-PRO-6000']
        assert row['AcceleratorName'] == 'RTXPRO6000'
        assert (int(row['vCPUs']), int(row['MemoryGiB'])) == (16, 200)
        assert float(row['Price']) == round(
            2 * 3.03 + 16 * 0.0504 + 200 * 0.0162, 6)
        assert float(row['SpotPrice']) == round(
            2 * 1.74 + 16 * 0.03 + 200 * 0.0093, 6)

    def test_memory_shape_follows_gpu_memory(self, rows):
        assert int(rows['1x-RTX-5090']['MemoryGiB']) == 50
        assert int(rows['1x-L40S']['MemoryGiB']) == 100
        assert int(rows['1x-X9000']['MemoryGiB']) == 100
        assert '\'Manufacturer\': \'NVIDIA\'' in rows['1x-X9000']['GpuInfo']

    @pytest.mark.parametrize('feed,key', [
        ({}, 'gpus'),
        ({
            'gpus': [],
            'resources': _FEED['resources']
        }, 'gpus'),
        ({
            'gpus': {},
            'resources': _FEED['resources']
        }, 'gpus'),
        ({
            'gpus': _FEED['gpus']
        }, 'resources'),
        ({
            'gpus': _FEED['gpus'],
            'resources': []
        }, 'resources'),
    ])
    def test_incomplete_feed_is_rejected(self, feed, key):
        with mock.patch.object(fetch_daytona.requests,
                               'get',
                               return_value=_response(200, json.dumps(feed))):
            with pytest.raises(ValueError, match=f'\'{key}\' should be'):
                fetch_daytona.fetch_pricing()


class TestDaytonaCapacityCheck:
    """Fail-fast GPU capacity checking."""

    _CAPACITY = {
        'capacity': [{
            'gpuType': 'H100',
            'availableOnDemand': 3,
            'availableSpot': 0
        },]
    }

    @mock.patch.object(daytona_utils, '_request')
    @mock.patch.object(daytona_utils,
                       '_get_organization_id',
                       return_value='org-1')
    def test_sufficient_capacity_passes(self, mock_org, mock_request):
        mock_request.return_value = self._CAPACITY
        daytona_utils.check_gpu_capacity('H100', 2, use_spot=False)

    @mock.patch.object(daytona_utils, '_request')
    @mock.patch.object(daytona_utils,
                       '_get_organization_id',
                       return_value='org-1')
    def test_insufficient_capacity_raises(self, mock_org, mock_request):
        mock_request.return_value = self._CAPACITY
        with pytest.raises(daytona_utils.DaytonaError, match='Insufficient'):
            daytona_utils.check_gpu_capacity('H100', 4, use_spot=False)

    @mock.patch.object(daytona_utils, '_request')
    @mock.patch.object(daytona_utils,
                       '_get_organization_id',
                       return_value='org-1')
    def test_zero_spot_capacity_raises(self, mock_org, mock_request):
        mock_request.return_value = self._CAPACITY
        with pytest.raises(daytona_utils.DaytonaError, match='Insufficient'):
            daytona_utils.check_gpu_capacity('H100', 1, use_spot=True)

    @mock.patch.object(daytona_utils, '_request')
    @mock.patch.object(daytona_utils,
                       '_get_organization_id',
                       return_value='org-1')
    def test_absent_type_fails_open(self, mock_org, mock_request):
        # A missing capacity row is advisory-only: creation proceeds and
        # the create API decides.
        mock_request.return_value = self._CAPACITY
        daytona_utils.check_gpu_capacity('B300', 1, use_spot=False)

    @mock.patch.object(daytona_utils,
                       '_get_organization_id',
                       side_effect=daytona_utils.DaytonaError('down'))
    def test_capacity_endpoint_failure_is_ignored(self, mock_org):
        # The create call remains the source of truth.
        daytona_utils.check_gpu_capacity('H100', 1, use_spot=False)


class TestDaytonaProvisioning:
    """Provisioner behavior with a mocked Daytona API."""

    def test_run_instances_rejects_multi_node(self):
        config = mock.MagicMock()
        config.count = 2
        with pytest.raises(daytona_utils.DaytonaError):
            daytona_instance.run_instances('earth', 'cluster', 'cluster-abcd',
                                           config)

    @mock.patch.object(daytona_utils, 'wait_for_sandbox_listed')
    @mock.patch.object(daytona_utils, 'wait_for_sandbox_started')
    @mock.patch.object(daytona_utils, 'launch_sandbox', return_value='sbx-1')
    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes', return_value=[])
    def test_run_instances_creates_sandbox(self, mock_list, mock_launch,
                                           mock_wait, mock_wait_listed):
        config = mock.MagicMock()
        config.count = 1
        config.node_config = {
            'InstanceType': '1x-H100',
            'DiskSize': 256,
            'ImageId': '',
            'Preemptible': False,
        }
        record = daytona_instance.run_instances('earth', 'cluster',
                                                'cluster-abcd', config)
        assert record.head_instance_id == 'sbx-1'
        assert record.created_instance_ids == ['sbx-1']
        mock_launch.assert_called_once_with(
            cluster_name_on_cloud='cluster-abcd',
            instance_type='1x-H100',
            region='earth',
            use_spot=False,
            disk_size=256,
            image_id=None,
        )
        mock_wait.assert_called_once_with('sbx-1')
        mock_wait_listed.assert_called_once_with('cluster-abcd', 'sbx-1')

    @pytest.mark.parametrize(
        'failing_step', ['wait_for_sandbox_started', 'wait_for_sandbox_listed'])
    @mock.patch.object(daytona_utils, 'delete_sandbox')
    @mock.patch.object(daytona_utils, 'launch_sandbox', return_value='sbx-1')
    # terminate_instances() would not find the sandbox.
    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes', return_value=[])
    def test_run_instances_deletes_sandbox_that_failed(self, mock_list,
                                                       mock_launch, mock_delete,
                                                       monkeypatch,
                                                       failing_step):
        monkeypatch.setattr(daytona_utils, 'wait_for_sandbox_started',
                            mock.Mock())
        monkeypatch.setattr(
            daytona_utils, failing_step,
            mock.Mock(side_effect=daytona_utils.DaytonaError('build_failed')))
        config = mock.MagicMock()
        config.count = 1
        config.node_config = {'InstanceType': 'cpu-2x-8gb'}
        with pytest.raises(daytona_utils.DaytonaError, match='build_failed'):
            daytona_instance.run_instances('us', 'cluster', 'cluster-abcd',
                                           config)
        mock_delete.assert_called_once_with('sbx-1')

    @mock.patch.object(daytona_utils, 'wait_for_sandbox_started')
    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes')
    def test_run_instances_reuses_existing(self, mock_list, mock_wait):
        mock_list.return_value = [{'id': 'sbx-1', 'state': 'started'}]
        config = mock.MagicMock()
        config.count = 1
        record = daytona_instance.run_instances('earth', 'cluster',
                                                'cluster-abcd', config)
        assert record.head_instance_id == 'sbx-1'
        assert not record.created_instance_ids

    @mock.patch.object(daytona_utils,
                       'create_ssh_token',
                       return_value=('token-123', 1000.0))
    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes')
    def test_get_cluster_info_uses_token_as_ssh_user(self, mock_list,
                                                     mock_token):
        mock_list.return_value = [{'id': 'sbx-1', 'state': 'started'}]
        info = daytona_instance.get_cluster_info('earth', 'cluster-abcd')
        assert info.head_instance_id == 'sbx-1'
        assert info.ssh_user == 'token-123'
        instance = info.instances['sbx-1'][0]
        assert instance.external_ip == daytona_utils.SSH_GATEWAY_HOST
        assert instance.ssh_port == daytona_utils.SSH_GATEWAY_PORT

    @mock.patch.object(daytona_utils, 'delete_sandbox')
    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes')
    def test_terminate_instances(self, mock_list, mock_delete):
        mock_list.return_value = [
            {
                'id': 'sbx-1',
                'state': 'started'
            },
            {
                'id': 'sbx-2',
                'state': 'error'
            },
        ]
        daytona_instance.terminate_instances('cluster-abcd')
        assert mock_delete.call_count == 2

    def test_stop_instances_unsupported(self):
        with pytest.raises(NotImplementedError):
            daytona_instance.stop_instances('cluster-abcd')

    def test_open_ports_unsupported(self):
        with pytest.raises(NotImplementedError):
            daytona_instance.open_ports('cluster-abcd', ['8080'])

    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes')
    def test_query_instances(self, mock_list):
        mock_list.return_value = [
            {
                'id': 'sbx-1',
                'state': 'started',
                'errorReason': None
            },
            {
                'id': 'sbx-2',
                'state': 'destroyed',
                'errorReason': None
            },
        ]
        statuses = daytona_instance.query_instances('cluster', 'cluster-abcd')
        assert statuses == {'sbx-1': (status_lib.ClusterStatus.UP, None)}


class TestDaytonaCloudFeatures:
    """Cloud feature declarations."""

    def test_unsupported_features(self):
        features = daytona.Daytona._CLOUD_UNSUPPORTED_FEATURES  # pylint: disable=protected-access
        assert clouds.CloudImplementationFeatures.STOP in features
        assert clouds.CloudImplementationFeatures.MULTI_NODE in features
        assert clouds.CloudImplementationFeatures.OPEN_PORTS in features
        # Custom docker images are supported.
        assert (clouds.CloudImplementationFeatures.IMAGE_ID not in features)
        # Spot GPU sandboxes are supported.
        assert (clouds.CloudImplementationFeatures.SPOT_INSTANCE
                not in features)

    def test_repr(self):
        assert repr(daytona.Daytona()) == 'Daytona'


class TestDaytonaLaunchBody:
    """Disk and image handling in the sandbox create request."""

    def _launch_body(self, instance_type, disk_size, image_id=None):
        captured = {}

        def fake_request(method, path, params=None, body=None, timeout=None):
            del method, path, params, timeout
            captured.update(body)
            return {'id': 'sbx-1'}

        with mock.patch.object(daytona_utils, '_request', fake_request), \
                mock.patch.object(daytona_utils, 'check_gpu_capacity'):
            daytona_utils.launch_sandbox(
                cluster_name_on_cloud='c-1',
                instance_type=instance_type,
                region='us',
                use_spot=False,
                disk_size=disk_size,
                image_id=image_id,
            )
        return captured

    def test_gpu_disk_passthrough(self):
        body = self._launch_body('1x-H100', 256)
        assert body['disk'] == 256

    def test_cpu_explicit_disk_applied(self):
        body = self._launch_body('cpu-2x-8gb', 8)
        assert body['disk'] == 8

    def test_cpu_default_disk_omitted(self):
        body = self._launch_body('cpu-2x-8gb',
                                 resources_lib.DEFAULT_DISK_SIZE_GB)
        assert 'disk' not in body

    def test_default_image(self):
        body = self._launch_body('cpu-2x-8gb', 8)
        assert body['buildInfo'] == {
            'dockerfileContent': f'FROM {daytona_utils.DEFAULT_IMAGE}'
        }

    def test_custom_image_gets_the_tools_that_skypilot_needs(self):
        body = self._launch_body('cpu-2x-8gb', 8, image_id='ubuntu:22.04')
        base, user, install = body['buildInfo']['dockerfileContent'].split(
            '\n', 2)
        assert (base, user) == ('FROM ubuntu:22.04', 'USER root')
        assert 'apt-get install -y' in install
        assert 'rsync' in install


class TestDaytonaImages:
    """Custom images."""

    @pytest.mark.parametrize('image_id,expected_us,expected_eu', [
        (None, '', ''),
        ('ubuntu:22.04', 'ubuntu:22.04', 'ubuntu:22.04'),
        ('docker:ubuntu:22.04', 'ubuntu:22.04', 'ubuntu:22.04'),
        ({
            'docker': 'ubuntu:22.04'
        }, 'ubuntu:22.04', 'ubuntu:22.04'),
        ({
            'us': 'ubuntu:22.04',
            'eu': 'debian:12'
        }, 'ubuntu:22.04', 'debian:12'),
        ({
            'us': 'docker:ubuntu:22.04',
            'eu': 'docker:debian:12'
        }, 'ubuntu:22.04', 'debian:12'),
    ])
    def test_image_reaches_the_sandbox(self, image_id, expected_us,
                                       expected_eu):
        resources = resources_lib.Resources(cloud=clouds.Daytona(),
                                            instance_type='cpu-2x-8gb',
                                            image_id=image_id)
        resources.validate()
        # The optimizer makes a candidate for each region, and does not
        # validate them again.
        images = {}
        for candidate in resources_utils.make_launchables_for_valid_region_zones(
                resources):
            variables = clouds.Daytona().make_deploy_resources_variables(
                candidate, resources_utils.ClusterName('c', 'c-abcd'),
                clouds.Region(candidate.region), None, 1)
            images[candidate.region] = variables['image_id']
        assert images == {'us': expected_us, 'eu': expected_eu}


class TestDaytonaSpotDefaults:
    """Spot requests must not select CPU shapes."""

    def test_no_default_instance_type_for_spot(self):
        assert daytona_catalog.get_default_instance_type(use_spot=True) is None


class TestDaytonaSandboxLookup:
    """The list endpoint lags behind; reads by ID are always current."""

    def _serve(self, mock_api, listed, by_id):
        """Serves the list, one entry per call, and the sandboxes by ID."""
        listed = iter(listed)

        def request(method, url, **kwargs):
            del kwargs
            assert method == 'GET'
            if url.endswith('/sandbox'):
                items = [{
                    'id': sandbox_id,
                    'state': state,
                    'labels': {
                        daytona_utils.CLUSTER_LABEL: 'cluster-abcd'
                    }
                } for sandbox_id, state in next(listed)]
                return _response(200, json.dumps({'items': items}))
            sandbox_id = url.rsplit('/', 1)[1]
            if sandbox_id not in by_id:
                return _response(404, 'not found')
            return _response(
                200, json.dumps({
                    'id': sandbox_id,
                    'state': by_id[sandbox_id]
                }))

        mock_api.side_effect = request

    def test_state_is_read_by_id(self, mock_api):
        # The list still shows one sandbox as creating that has started, and
        # another as started that was deleted.
        self._serve(mock_api, [[('new', 'creating'), ('deleted', 'started')]],
                    {'new': 'started'})
        assert daytona_utils.list_cluster_sandboxes('cluster-abcd') == [{
            'id': 'new',
            'state': 'started'
        }]

    def test_new_sandbox_is_awaited_in_the_list(self, mock_api):
        self._serve(mock_api, [[], [], [('new', 'creating')]],
                    {'new': 'started'})
        daytona_utils.wait_for_sandbox_listed('cluster-abcd', 'new')
        # Three times the list, then the sandbox by ID.
        assert mock_api.call_count == 4

    def test_sandbox_missing_from_the_list_is_an_error(self, mock_api):
        self._serve(mock_api, [[]], {'new': 'started'})
        with mock.patch.object(daytona_utils.time,
                               'time',
                               side_effect=[0.0, 1.0, 100.0]):
            with pytest.raises(daytona_utils.DaytonaError, match='show up'):
                daytona_utils.wait_for_sandbox_listed('cluster-abcd', 'new')

    def test_sandbox_that_disappears_while_starting(self, mock_api):
        self._serve(mock_api, [], {})
        with pytest.raises(daytona_utils.DaytonaError, match='no longer'):
            daytona_utils.wait_for_sandbox_started('gone')


class TestDaytonaDelete:
    """A sandbox that is not deleted keeps billing, so it must not go
    unnoticed."""

    # The path of every request has the ID in it, and so has the error.
    _ID = '550e8404-e29b-41d4-a716-446655440000'

    @pytest.mark.parametrize('result', [
        _response(500, 'internal error'),
        _response(502, 'upstream returned 404'),
        _response(401, 'unauthorized'),
        requests.exceptions.ConnectionError('404'),
    ])
    def test_failure_is_raised(self, mock_api, result):
        mock_api.side_effect = [result]
        with pytest.raises(daytona_utils.DaytonaError):
            daytona_utils.delete_sandbox(self._ID)

    def test_missing_sandbox_is_deleted_already(self, mock_api):
        mock_api.side_effect = [_response(404, 'not found')]
        daytona_utils.delete_sandbox('sbx-1')

    def test_state_change_in_progress_is_retried(self, mock_api):
        mock_api.side_effect = [
            _response(409, 'Sandbox state change in progress'),
            _response(409, 'Sandbox state change in progress'),
            _response(200, '{}'),
        ]
        daytona_utils.delete_sandbox('sbx-1')
        assert mock_api.call_count == 3

    def test_endless_state_change_is_raised(self, mock_api):
        mock_api.return_value = _response(409,
                                          'Sandbox state change in progress')
        with pytest.raises(daytona_utils.DaytonaError) as e:
            daytona_utils.delete_sandbox('sbx-1', timeout=0)
        assert e.value.status_code == 409


_SSH_TOKEN = 'SshAccessTokenSshAccessTokenSshA'
_OLD_SSH_TOKEN = 'OldAccessTokenOldAccessTokenOldA'


@pytest.fixture
def _no_sensitive_values(monkeypatch):
    monkeypatch.setattr(sky_logging, '_sensitive_values', ())


@pytest.mark.usefixtures('_no_sensitive_values')
class TestDaytonaSshToken:
    """The SSH username is an access token that expires within a day."""

    def _cluster_info(self, expires_in):
        tags = {}
        if expires_in is not None:
            tags['ssh_token_expires_at'] = str(time.time() + expires_in)
        return provision_common.ClusterInfo(instances={
            'sbx-1': [
                provision_common.InstanceInfo(
                    instance_id='sbx-1',
                    internal_ip=daytona_utils.SSH_GATEWAY_HOST,
                    external_ip=daytona_utils.SSH_GATEWAY_HOST,
                    tags=tags)
            ]
        },
                                            head_instance_id='sbx-1',
                                            provider_name='daytona',
                                            ssh_user=_OLD_SSH_TOKEN)

    def _runners(self, cluster_info):
        return provision.get_command_runners('daytona',
                                             cluster_info,
                                             ssh_user=cluster_info.ssh_user,
                                             ssh_private_key=None)

    def test_token_is_requested_with_a_valid_expiry(self, mock_api):
        mock_api.return_value = _response(200,
                                          json.dumps({'token': _SSH_TOKEN}))
        token, expires_at = daytona_utils.create_ssh_token('sbx-1')
        assert token == _SSH_TOKEN
        # The API rejects more than 1440 minutes.
        assert mock_api.call_args.kwargs['params'] == {'expiresInMinutes': 1440}
        assert expires_at == pytest.approx(time.time() + 24 * 60 * 60, abs=60)

    def test_error_does_not_contain_the_token(self, mock_api):
        mock_api.return_value = _response(
            200,
            json.dumps({'sshCommand': f'ssh {_SSH_TOKEN}@ssh.app.daytona.io'}))
        with pytest.raises(daytona_utils.DaytonaError) as e:
            daytona_utils.create_ssh_token('sbx-1')
        assert _SSH_TOKEN not in str(e.value)

    def test_valid_token_is_reused(self, mock_api):
        cluster_info = self._cluster_info(expires_in=20 * 60 * 60)
        assert self._runners(cluster_info)[0].ssh_user == _OLD_SSH_TOKEN
        mock_api.assert_not_called()

    @pytest.mark.parametrize('expires_in', [60 * 60, -60, None])
    def test_expiring_token_is_renewed(self, mock_api, expires_in):
        mock_api.return_value = _response(200,
                                          json.dumps({'token': _SSH_TOKEN}))
        cluster_info = self._cluster_info(expires_in)
        runner = self._runners(cluster_info)[0]
        assert (runner.ssh_user, runner.ip,
                runner.port) == (_SSH_TOKEN, 'ssh.app.daytona.io', 22)
        # The handle keeps the new token and does not renew it again.
        assert cluster_info.ssh_user == _SSH_TOKEN
        assert self._runners(cluster_info)[0].ssh_user == _SSH_TOKEN
        assert mock_api.call_count == 1

    def test_failed_renewal_keeps_the_current_token(self, mock_api):
        mock_api.return_value = _response(500, 'internal error')
        cluster_info = self._cluster_info(expires_in=60 * 60)
        assert self._runners(cluster_info)[0].ssh_user == _OLD_SSH_TOKEN

    def test_no_runners_without_a_started_sandbox(self, mock_api):
        cluster_info = provision_common.ClusterInfo(instances={},
                                                    head_instance_id=None,
                                                    provider_name='daytona')
        assert not self._runners(cluster_info)
        mock_api.assert_not_called()

    def test_token_from_the_handle_is_not_logged(self):
        """E.g. `sky exec`, in a process that did not issue the token."""
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(sky_logging.FORMATTER)
        logger = logging.getLogger('sky.utils.command_runner')
        logger.addHandler(handler)
        try:
            runner = self._runners(self._cluster_info(20 * 60 * 60))[0]
            with mock.patch('sky.skylet.log_lib.run_with_log',
                            return_value=(0, '', '')) as mock_run:
                runner.rsync('/tmp/a', '/tmp/b', up=True)
        finally:
            logger.removeHandler(handler)
        assert _OLD_SSH_TOKEN in mock_run.call_args.args[0]
        assert 'Running rsync command' in stream.getvalue()
        assert _OLD_SSH_TOKEN not in stream.getvalue()

    @mock.patch.object(daytona_utils, 'list_cluster_sandboxes')
    def test_token_is_not_in_the_provision_log(self, mock_list, mock_api,
                                               monkeypatch, tmp_path):
        mock_list.return_value = [{'id': 'sbx-1', 'state': 'started'}]
        mock_api.return_value = _response(200,
                                          json.dumps({'token': _SSH_TOKEN}))
        monkeypatch.setattr(provisioner, 'global_user_state', mock.Mock())
        provisioner.global_user_state.get_cluster_yaml_dict.return_value = {}
        monkeypatch.setattr(
            provisioner.backend_utils, 'ssh_credential_from_yaml',
            lambda _, ssh_user: {
                'ssh_user': ssh_user,
                'ssh_private_key': '/key',
                'ssh_control_name': 'c'
            })
        monkeypatch.setattr(provisioner.rich_utils, 'safe_status',
                            lambda *_: contextlib.nullcontext(mock.Mock()))
        monkeypatch.setattr(provisioner.socket, 'create_connection',
                            mock.MagicMock())
        # The gateway is reachable, but SSH hangs until the deadline.
        socket = provisioner.socket.create_connection.return_value
        socket.__enter__.return_value.recv.return_value = b'SSH-2.0-Go'
        now = iter(range(0, 10000, 400))
        monkeypatch.setattr(
            provisioner, 'time',
            mock.Mock(time=lambda: next(now), sleep=lambda _: None))

        def hang(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs['timeout'])

        monkeypatch.setattr(provisioner.subprocess, 'run', hang)

        record = provision_common.ProvisionRecord('daytona', 'us', None, 'c',
                                                  'sbx-1', [], ['sbx-1'])
        with provision_logging.setup_provision_logging(str(tmp_path)):
            with pytest.raises(RuntimeError, match='Failed to SSH') as e:
                provisioner._post_provision_setup(  # pylint: disable=protected-access
                    SimpleNamespace(cloud=clouds.Daytona()),
                    resources_utils.ClusterName('c', 'c-abcd'), '/cluster.yaml',
                    record, None)

        log = (tmp_path / 'provision.log').read_text(encoding='utf-8')
        # Both places that have the SSH user in them were reached.
        assert '"ssh_user": "<redacted>"' in log
        assert '<redacted>@ssh.app.daytona.io' in log
        assert _SSH_TOKEN not in log
        assert '<redacted>@ssh.app.daytona.io' in str(e.value)
        assert _SSH_TOKEN not in str(e.value)
