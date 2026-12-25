"""Tests for the Runcrate cloud."""

from typing import Any, Dict, List
from unittest import mock

import pytest

from sky import clouds
from sky import exceptions
from sky.catalog import runcrate_catalog
from sky.catalog.data_fetchers import fetch_runcrate
from sky.clouds import runcrate
from sky.provision import common
from sky.provision.runcrate import instance
from sky.provision.runcrate import utils
from sky.utils import resources_utils

_PUBLIC_KEY = ('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAID3bgGcXo6G9ASrOhrVAFnwNk'
               'xnl6tj49O31h85HRqut test')
# `ssh-keygen -lf` of _PUBLIC_KEY.
_FINGERPRINT = 'SHA256:IjTyQi8Fp5I8QGLnQdMjq9CJ5eD+oh9lGJNSsndCpJ0'


def _offer(**overrides: Any) -> Dict[str, Any]:
    offer = {
        'id': 'bold-tesla-a6000-3f7a',
        'gpu_type': 'A6000',
        'gpu_count': 1,
        'cpu_cores': 6,
        'memory_gb': 48,
        'storage_gb': 256,
        'region': 'us/midwest',
        'deployment_type': 'vm',
        'host_tier': 'datacenter',
        'port_mapped': False,
        'hourly_rate': 0.66,
    }
    offer.update(overrides)
    return offer


def _provision_config(count: int = 1) -> common.ProvisionConfig:
    return common.ProvisionConfig(
        provider_config={'region': 'us-midwest'},
        authentication_config={'ssh_key_id': 'key-1'},
        docker_config={},
        node_config={'InstanceType': '1x_A6000_6c_48g'},
        count=count,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )


class TestOffers:

    def test_instance_type_names_the_shape(self):
        assert utils.instance_type_name(_offer()) == '1x_A6000_6c_48g'
        assert utils.instance_type_name(
            _offer(gpu_type='A100_80G',
                   gpu_count=8,
                   cpu_cores=240,
                   memory_gb=1280)) == '8x_A100-80GB_240c_1280g'
        assert utils.instance_type_name(
            _offer(gpu_type='CPU', gpu_count=0, cpu_cores=8,
                   memory_gb=32)) == 'cpu_8c_32g'

    def test_unsupported_offers_are_left_out(self):
        assert utils.is_supported_offer(_offer())
        # SSH is not on port 22 behind a host's shared address.
        assert not utils.is_supported_offer(
            _offer(deployment_type='container', port_mapped=True))
        assert not utils.is_supported_offer(_offer(host_tier='community'))
        assert not utils.is_supported_offer(_offer(gpu_type='NEWGPU'))
        assert not utils.is_supported_offer(_offer(term_only=True))
        assert not utils.is_supported_offer(_offer(minimum_billed_minutes=60))

    def test_parse_instance_type_name_recovers_evicted_shapes(self):
        assert utils.parse_instance_type_name('1x_A6000_6c_48g') == ('A6000', 1,
                                                                     6.0, 48.0)
        assert utils.parse_instance_type_name('8x_H200-NVL_120c_1024g') == (
            'H200-NVL', 8, 120.0, 1024.0)
        assert utils.parse_instance_type_name('cpu_8c_32g') == (None, 0, 8.0,
                                                                32.0)
        assert utils.parse_instance_type_name('1x_UNKNOWN_6c_48g') is None

    def test_cluster_provider_name_disambiguates_colliding_names(self):
        n1 = utils.cluster_provider_name('train_a', 'train-a-1234')
        n2 = utils.cluster_provider_name('train-a', 'train-a-1234')
        assert n1 != n2
        assert len(n1) <= 120
        assert len(n2) <= 120
        assert n1 == utils.cluster_provider_name('train_a', 'train-a-1234')

    def test_region_codes_never_contain_a_slash(self):
        assert utils.region_name('us/midwest') == 'us-midwest'
        assert utils.region_name('de/fra/2') == 'de-fra-2'
        assert utils.region_name('kansascity-usa-1') == 'kansascity-usa-1'

    def test_find_offer_picks_cheapest_of_type_in_region(self, monkeypatch):
        offers = [
            _offer(id='dear', hourly_rate=0.78),
            _offer(id='cheap', hourly_rate=0.66),
            _offer(id='other-region',
                   region='kansascity-usa-1',
                   hourly_rate=0.5),
            _offer(id='other-shape', memory_gb=24, hourly_rate=0.4),
            _offer(id='port-mapped', port_mapped=True, hourly_rate=0.1),
        ]
        monkeypatch.setattr(utils, '_request', lambda *a, **k: offers)
        assert utils.find_offer('1x_A6000_6c_48g',
                                'us-midwest')['id'] == 'cheap'
        assert utils.find_offer('1x_A6000_6c_48g', 'wichita-usa-1') is None

    def test_find_offer_keeps_to_cost_cap_and_disk_size(self, monkeypatch):
        offers = [
            _offer(id='cheap-small-disk', storage_gb=100, hourly_rate=0.5),
            _offer(id='mid', storage_gb=500, hourly_rate=0.66),
            _offer(id='dear', storage_gb=1000, hourly_rate=0.9),
        ]
        monkeypatch.setattr(utils, '_request', lambda *a, **k: offers)
        find = utils.find_offer
        assert find('1x_A6000_6c_48g', 'us-midwest')['id'] == 'cheap-small-disk'
        assert find('1x_A6000_6c_48g', 'us-midwest',
                    min_disk_gb=200)['id'] == 'mid'
        assert find('1x_A6000_6c_48g', 'us-midwest',
                    min_disk_gb=800)['id'] == 'dear'
        assert find('1x_A6000_6c_48g',
                    'us-midwest',
                    max_hourly_cost=0.8,
                    min_disk_gb=800) is None
        assert find('1x_A6000_6c_48g', 'us-midwest',
                    max_hourly_cost=0.4) is None


class TestCatalogFetcher:

    def test_one_row_per_type_and_region_at_cheapest_price(self):
        rows = fetch_runcrate.make_rows([
            _offer(hourly_rate=0.78, storage_gb=500),
            _offer(hourly_rate=0.66, storage_gb=256),
            _offer(region='kansascity-usa-1', hourly_rate=0.74, storage_gb=256),
            _offer(deployment_type='container',
                   port_mapped=True,
                   hourly_rate=0.1),
            _offer(gpu_type='CPU',
                   gpu_count=0,
                   cpu_cores=8,
                   memory_gb=32,
                   storage_gb=128,
                   hourly_rate=0.16),
        ])
        by_key = {(row[0], row[6]): row for row in rows}
        assert set(by_key) == {
            ('1x_A6000_6c_48g', 'kansascity-usa-1'),
            ('1x_A6000_6c_48g', 'us-midwest'),
            ('cpu_8c_32g', 'us-midwest'),
        }
        gpu_row = by_key[('1x_A6000_6c_48g', 'us-midwest')]
        assert gpu_row[1:6] == ['A6000', 1, 6.0, 48.0, 0.66]
        assert 'SizeInMiB' in gpu_row[7]
        assert gpu_row[9] == 500.0
        cpu_row = by_key[('cpu_8c_32g', 'us-midwest')]
        assert cpu_row[1:3] == ['', '']
        assert cpu_row[9] == 128.0


class TestRequests:

    def _response(self, status: int, data: Any = None):
        response = mock.Mock()
        response.status_code = status
        response.content = b'{}'
        response.headers = {}
        response.json.return_value = ({
            'data': data
        } if status < 400 else {
            'error': {
                'code': 'x',
                'message': 'boom'
            }
        })
        return response

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        monkeypatch.setattr(utils, 'read_api_key', lambda: 'rc_live_test')
        monkeypatch.setattr(utils.time, 'sleep', lambda _: None)

    def test_get_is_retried_after_a_server_error(self, monkeypatch):
        calls = [self._response(502), self._response(200, ['ok'])]
        monkeypatch.setattr(utils.requests, 'request',
                            lambda *a, **k: calls.pop(0))
        assert utils._request('GET', '/instances') == ['ok']

    def test_post_is_never_retried_after_a_server_error(self, monkeypatch):
        request = mock.Mock(side_effect=[self._response(503)])
        monkeypatch.setattr(utils.requests, 'request', request)
        with pytest.raises(utils.RuncrateError) as e:
            utils._request('POST', '/instances', body={})
        assert e.value.status_code == 503
        assert request.call_count == 1

    def test_rate_limit_is_retried_for_post(self, monkeypatch):
        calls = [self._response(429), self._response(201, {'id': 'i-1'})]
        monkeypatch.setattr(utils.requests, 'request',
                            lambda *a, **k: calls.pop(0))
        assert utils._request('POST', '/instances', body={}) == {'id': 'i-1'}

    def test_delete_instance_raises_on_paid_window_202(self, monkeypatch):
        resp = self._response(
            202, {
                'id': 'i-1',
                'ended': False,
                'code': 'PAID_WINDOW',
                'paid_until': '2026-12-21T12:00:00Z',
                'ends_at': '2026-12-21T12:00:00Z',
                'message': 'Instance stays up until minimum window ends',
            })
        monkeypatch.setattr(utils.requests, 'request', lambda *a, **k: resp)
        with pytest.raises(utils.RuncrateError,
                           match='2026-12-21T12:00:00Z') as e:
            utils.delete_instance('i-1')
        assert e.value.status_code == 202
        assert e.value.code == 'PAID_WINDOW'

    def test_delete_instance_succeeds_on_204_and_404(self, monkeypatch):
        resp_204 = mock.Mock(status_code=204, content=b'', headers={})
        monkeypatch.setattr(utils.requests, 'request', lambda *a, **k: resp_204)
        utils.delete_instance('i-1')
        monkeypatch.setattr(utils.requests, 'request',
                            lambda *a, **k: self._response(404))
        utils.delete_instance('i-1')


class TestSshKeys:

    def test_fingerprint_matches_ssh_keygen(self):
        assert utils._fingerprint(_PUBLIC_KEY) == _FINGERPRINT

    def test_existing_key_is_reused(self, monkeypatch):
        request = mock.Mock(return_value=[{
            'id': 'key-1',
            'name': 'mine',
            'fingerprint': _FINGERPRINT
        }])
        monkeypatch.setattr(utils, '_request', request)
        assert utils.get_or_add_ssh_key(_PUBLIC_KEY, 'skypilot-x') == 'key-1'
        request.assert_called_once_with('GET', '/ssh-keys')

    def test_taken_name_adds_key_under_another_name(self, monkeypatch):

        def request(method, path, params=None, body=None):
            del path, params
            if method == 'GET':
                return []
            if body['name'] == 'skypilot-x':
                raise utils.RuncrateError('taken', status_code=409)
            return {'id': 'key-2', 'name': body['name']}

        monkeypatch.setattr(utils, '_request', request)
        assert utils.get_or_add_ssh_key(_PUBLIC_KEY, 'skypilot-x') == 'key-2'


class TestProvisioner:

    def test_only_this_clusters_instances_are_matched(self, monkeypatch):
        monkeypatch.setattr(
            utils,
            'list_instances',
            lambda _: [
                {
                    'id': 'mine',
                    'name': 'sky-a-1234-head',
                    'status': 'running'
                },
                # Same prefix, different cluster.
                {
                    'id': 'theirs',
                    'name': 'sky-a-1234-head-2-head',
                    'status': 'running'
                },
            ])
        deleted: List[str] = []
        monkeypatch.setattr(utils, 'delete_instance', deleted.append)
        instance.terminate_instances('sky-a-1234')
        assert deleted == ['mine']

    def test_no_offer_raises_for_failover(self, monkeypatch):
        monkeypatch.setattr(utils, 'list_instances', lambda _: [])
        monkeypatch.setattr(utils, 'find_offer', lambda *_: None)
        create = mock.Mock()
        monkeypatch.setattr(utils, 'create_instance', create)
        with pytest.raises(utils.RuncrateError):
            instance.run_instances('us-midwest', 'c', 'c-1234',
                                   _provision_config())
        create.assert_not_called()

    def test_cost_cap_and_disk_size_reach_the_offer_choice(self, monkeypatch):
        monkeypatch.setattr(utils, 'list_instances', lambda _: [])
        find = mock.Mock(return_value=None)
        monkeypatch.setattr(utils, 'find_offer', find)
        config = _provision_config()
        config.node_config.update({'MaxHourlyCost': 0.4, 'DiskSize': 500})
        with pytest.raises(utils.RuncrateError, match='under \\$0.4/h'):
            instance.run_instances('us-midwest', 'c', 'c-1234', config)
        find.assert_called_once_with('1x_A6000_6c_48g', 'us-midwest', 0.4, 500)

    @pytest.mark.parametrize('specified,expected', [(False, None), (True, 500)])
    def test_deploy_variables_carry_only_a_requested_disk_size(
            self, specified, expected):
        cloud = runcrate.Runcrate()
        # unsafe: Mock refuses attributes named assert_*.
        resources = mock.Mock(unsafe=True,
                              instance_type='1x_A6000_6c_48g',
                              max_hourly_cost=0.4,
                              disk_size=500,
                              disk_size_specified=specified)
        resources.assert_launchable.return_value = resources
        with mock.patch.object(cloud,
                               'get_accelerators_from_instance_type',
                               return_value={'A6000': 1}):
            variables = cloud.make_deploy_resources_variables(
                resources, None, clouds.Region('us-midwest'), None, 1)
        assert variables['max_hourly_cost'] == 0.4
        assert variables['disk_size'] == expected

    def test_failed_launch_is_terminated_and_raised(self, monkeypatch):
        monkeypatch.setattr(utils, 'list_instances', lambda _: [])
        monkeypatch.setattr(utils, 'find_offer', lambda *_: _offer())
        monkeypatch.setattr(utils, 'create_instance', lambda *_: {'id': 'i-1'})
        monkeypatch.setattr(utils, 'get_instance_status',
                            lambda _: {'status': 'error'})
        deleted: List[str] = []
        monkeypatch.setattr(utils, 'delete_instance', deleted.append)
        with pytest.raises(utils.RuncrateError):
            instance.run_instances('us-midwest', 'c', 'c-1234',
                                   _provision_config())
        assert deleted == ['i-1']

    def test_launch_returns_once_running(self, monkeypatch):
        monkeypatch.setattr(utils, 'list_instances', lambda _: [])
        monkeypatch.setattr(utils, 'find_offer', lambda *_: _offer())
        create = mock.Mock(return_value={'id': 'i-1'})
        monkeypatch.setattr(utils, 'create_instance', create)
        statuses = [{
            'status': 'starting'
        }, {
            'status': 'running',
            'ip': '1.2.3.4'
        }]
        monkeypatch.setattr(utils, 'get_instance_status',
                            lambda _: statuses.pop(0))
        monkeypatch.setattr(instance.time, 'sleep', lambda _: None)
        record = instance.run_instances('us-midwest', 'c', 'c-1234',
                                        _provision_config())
        create.assert_called_once_with('c-1234-head', 'bold-tesla-a6000-3f7a',
                                       'key-1')
        assert record.head_instance_id == 'i-1'
        assert record.created_instance_ids == ['i-1']

    def test_open_ports_is_unsupported(self):
        assert (clouds.CloudImplementationFeatures.OPEN_PORTS
                in runcrate.Runcrate._CLOUD_UNSUPPORTED_FEATURES)
        with pytest.raises(NotImplementedError):
            instance.open_ports('c-1234', ['8080'])

    def test_colliding_display_names_use_distinct_vms(self, monkeypatch):
        created: Dict[str, Dict[str, Any]] = {}

        def list_instances(prefix: str):
            return [inst for inst in created.values() if prefix in inst['name']]

        def create_instance(name: str, offer_id: str, ssh_key_id: str):
            del offer_id, ssh_key_id
            inst_id = f'id-{len(created) + 1}'
            created[inst_id] = {
                'id': inst_id,
                'name': name,
                'status': 'running',
                'ip': '1.2.3.4',
            }
            return created[inst_id]

        def delete_instance(inst_id: str):
            created.pop(inst_id, None)

        monkeypatch.setattr(utils, 'list_instances', list_instances)
        monkeypatch.setattr(utils, 'find_offer', lambda *_: _offer())
        monkeypatch.setattr(utils, 'create_instance', create_instance)
        monkeypatch.setattr(utils, 'get_instance_status', lambda i: created[i])
        monkeypatch.setattr(utils, 'delete_instance', delete_instance)

        name_a = utils.cluster_provider_name('train_a', 'train-a-1234')
        name_b = utils.cluster_provider_name('train-a', 'train-a-1234')
        cfg_a = _provision_config()
        cfg_a.provider_config['cluster_name'] = name_a
        cfg_b = _provision_config()
        cfg_b.provider_config['cluster_name'] = name_b

        rec_a = instance.run_instances('us-midwest', 'train_a', 'train-a-1234',
                                       cfg_a)
        rec_b = instance.run_instances('us-midwest', 'train-a', 'train-a-1234',
                                       cfg_b)
        assert rec_a.head_instance_id != rec_b.head_instance_id
        assert len(created) == 2

        instance.terminate_instances('train-a-1234', cfg_b.provider_config)
        assert rec_b.head_instance_id not in created
        assert rec_a.head_instance_id in created

    def test_evicted_shape_resolves_accelerators_and_vcpus(self, monkeypatch):
        monkeypatch.setattr(
            runcrate.catalog,
            'get_accelerators_from_instance_type',
            mock.Mock(side_effect=ValueError('evicted')),
        )
        monkeypatch.setattr(
            runcrate.catalog,
            'get_vcpus_mem_from_instance_type',
            mock.Mock(side_effect=ValueError('evicted')),
        )
        assert runcrate.Runcrate.get_accelerators_from_instance_type(
            '1x_A6000_6c_48g') == {
                'A6000': 1
            }
        assert runcrate.Runcrate.get_accelerators_from_instance_type(
            'cpu_8c_32g') is None
        assert runcrate.Runcrate.get_vcpus_mem_from_instance_type(
            '1x_A6000_6c_48g') == (6.0, 48.0)

    def test_disk_size_filters_shapes_before_ranking(self, monkeypatch):
        import pandas as pd  # pylint: disable=import-outside-toplevel

        df = pd.DataFrame([
            {
                'InstanceType': 'cpu_8c_32g',
                'AcceleratorName': '',
                'AcceleratorCount': float('nan'),
                'vCPUs': 8.0,
                'MemoryGiB': 32.0,
                'Price': 0.10,
                'Region': 'us-midwest',
                'GpuInfo': '',
                'SpotPrice': float('nan'),
                'StorageGiB': 100.0,
            },
            {
                'InstanceType': 'cpu_8c_64g',
                'AcceleratorName': '',
                'AcceleratorCount': float('nan'),
                'vCPUs': 8.0,
                'MemoryGiB': 64.0,
                'Price': 0.25,
                'Region': 'us-midwest',
                'GpuInfo': '',
                'SpotPrice': float('nan'),
                'StorageGiB': 500.0,
            },
        ])
        monkeypatch.setattr(runcrate_catalog, '_df', df)
        assert runcrate_catalog.get_default_instance_type(
            cpus='8', min_disk_gb=500) == 'cpu_8c_64g'
        assert runcrate_catalog.get_default_instance_type(
            cpus='8', min_disk_gb=None) == 'cpu_8c_32g'
        assert runcrate_catalog.get_default_instance_type(
            cpus='8', min_disk_gb=1000) is None

    def test_make_deploy_variables_includes_provider_cluster_name(self):
        cloud = runcrate.Runcrate()
        resources = mock.Mock(unsafe=True,
                              instance_type='1x_A6000_6c_48g',
                              max_hourly_cost=None,
                              disk_size=256,
                              disk_size_specified=False)
        resources.assert_launchable.return_value = resources
        cname = resources_utils.ClusterName('train_a', 'train-a-1234')
        with mock.patch.object(cloud,
                               'get_accelerators_from_instance_type',
                               return_value={'A6000': 1}):
            variables = cloud.make_deploy_resources_variables(
                resources, cname, clouds.Region('us-midwest'), None, 1)
        assert variables['runcrate_cluster_name'] == (
            utils.cluster_provider_name('train_a', 'train-a-1234'))


class TestCredentials:

    def test_missing_api_key_disables_runcrate(self, monkeypatch, tmp_path):
        monkeypatch.setattr(utils, 'CREDENTIALS_PATH',
                            str(tmp_path / 'api_key'))
        valid, hint = runcrate.Runcrate.check_credentials(
            clouds.CloudCapability.COMPUTE)
        assert not valid
        assert 'api_key' in hint

    def test_rejected_api_key_disables_runcrate(self, monkeypatch, tmp_path):
        key_path = tmp_path / 'api_key'
        key_path.write_text('rc_live_revoked')
        monkeypatch.setattr(utils, 'CREDENTIALS_PATH', str(key_path))

        def list_ssh_keys():
            raise utils.RuncrateError('Invalid API key', status_code=401)

        monkeypatch.setattr(utils, 'list_ssh_keys', list_ssh_keys)
        valid, hint = runcrate.Runcrate.check_credentials(
            clouds.CloudCapability.COMPUTE)
        assert not valid
        assert 'Invalid API key' in hint

    def test_credential_file_mounts_is_empty(self):
        assert runcrate.Runcrate().get_credential_file_mounts() == {}
        assert (clouds.CloudImplementationFeatures.AUTODOWN
                in runcrate.Runcrate._CLOUD_UNSUPPORTED_FEATURES)

    def test_user_identities_tracks_environment_across_key_rotations(
            self, monkeypatch):
        monkeypatch.setattr(utils, '_ENV_ID_CACHE', {})
        active_key = {'val': 'rc_live_dev_key_1'}
        monkeypatch.setattr(utils, 'read_api_key', lambda: active_key['val'])

        def fake_request(method, path, params=None, body=None):
            del method, params, body
            if path == '/environments':
                return [{'id': 'env-dev'}, {'id': 'env-staging'}]
            if active_key['val'].startswith('rc_live_dev'):
                if path == '/environments/env-dev':
                    return {'id': 'env-dev'}
                raise utils.RuncrateError('Not found', status_code=404)
            if path == '/environments/env-staging':
                return {'id': 'env-staging'}
            raise utils.RuncrateError('Not found', status_code=404)

        monkeypatch.setattr(utils, '_request', fake_request)
        id_dev_1 = runcrate.Runcrate.get_user_identities()
        assert id_dev_1 == [['runcrate-env:env-dev']]
        # Rotating keys in the same environment preserves the identity.
        active_key['val'] = 'rc_live_dev_key_2'
        assert runcrate.Runcrate.get_user_identities() == id_dev_1
        # Switching to another environment produces a different identity.
        active_key['val'] = 'rc_live_staging_key_1'
        assert runcrate.Runcrate.get_user_identities() == [[
            'runcrate-env:env-staging'
        ]]

    def test_user_identities_raises_cloud_user_identity_error(
            self, monkeypatch):
        monkeypatch.setattr(utils, '_ENV_ID_CACHE', {})
        monkeypatch.setattr(
            utils, 'read_api_key',
            mock.Mock(side_effect=utils.RuncrateError('missing key')))
        with pytest.raises(exceptions.CloudUserIdentityError):
            runcrate.Runcrate.get_user_identities()
