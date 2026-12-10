"""Tests for the Fluence provider."""

import copy
import csv
import io
import json
from typing import Any, Dict
from unittest import mock

import pytest

from sky import clouds
from sky import exceptions
from sky.adaptors import fluence as fluence_adaptor
from sky.catalog.data_fetchers import fetch_fluence
from sky.clouds import fluence as fluence_cloud
from sky.provision import common
from sky.provision.fluence import instance as fluence_instance
from sky.provision.fluence import utils
from sky.utils import status_lib

INSTANCE_TYPE = 'nvidia-h100-80gb-sxm-8x-128vcpu-1024gb'


def _offer(offer_id: str = 'offer-1',
           model: str = 'h100',
           vram: int = 80,
           interface: str = 'sxm',
           count: int = 8,
           vcpu: int = 128,
           memory: int = 1024,
           price: str = '16.0000',
           region: str = 'US-1',
           status: str = 'available',
           os_images=None,
           disk=None,
           vendor: str = 'nvidia') -> Dict[str, Any]:
    return {
        'id': offer_id,
        'hardware': {
            'gpu': {
                'vendor': vendor,
                'model': model,
                'vramGib': vram,
                'interface': interface,
                'count': count,
            },
            'vcpu': vcpu,
            'memoryGib': memory,
        },
        'region': {
            'label': region
        },
        'price': {
            'perHour': price
        },
        'availability': {
            'status': status
        },
        'osImages': ['ubuntu-24.04', 'ubuntu-24.04-cuda12.9']
                    if os_images is None else os_images,
        'capabilities': {
            'disk': disk
        },
    }


def _instance(instance_id: str = 'i-1',
              status: str = 'running',
              head: bool = True,
              host: str = '203.0.113.7',
              port: int = 22,
              user: str = 'ubuntu',
              failure=None) -> Dict[str, Any]:
    return {
        'id': instance_id,
        'status': status,
        'statusDetail': 'ready',
        'isTerminal': status in ('ended', 'failed'),
        'failure': failure,
        'labels': {
            'skypilot-cluster': 'c1',
            'skypilot-node': 'head' if head else 'worker',
        },
        'connection': {
            'kind': 'ssh',
            'host': host,
            'port': port,
            'user': user,
        },
    }


def _config(**node_config) -> common.ProvisionConfig:
    base = {
        'InstanceType': INSTANCE_TYPE,
        'DiskSize': 256,
        'ImageId': None,
        'PublicKey': 'ssh-ed25519 AAAA test',
    }
    base.update(node_config)
    return common.ProvisionConfig(provider_config={},
                                  authentication_config={},
                                  docker_config={},
                                  node_config=base,
                                  count=1,
                                  tags={},
                                  resume_stopped_nodes=False,
                                  ports_to_open_on_launch=None)


# ---------------------------------------------------------------- utils


def test_instance_type_round_trip():
    instance_type = utils.make_instance_type('NVIDIA', 'H100', 80, 'SXM', 8,
                                             128, 1024)
    assert instance_type == INSTANCE_TYPE
    shape = utils.parse_instance_type(instance_type)
    assert shape == utils.FluenceShape('nvidia', 'h100', 80, 'sxm', 8, 128,
                                       1024)


def test_instance_type_with_undeclared_interface():
    offer = _offer(model='rtxa6000',
                   vram=48,
                   interface=None,
                   count=1,
                   vcpu=8,
                   memory=64)
    instance_type = utils.instance_type_from_offer(offer)
    assert instance_type == 'nvidia-rtxa6000-48gb-undeclared-1x-8vcpu-64gb'
    assert utils.parse_instance_type(instance_type).interface == 'undeclared'


@pytest.mark.parametrize('bad', ['', 'h100', 'nvidia-h100-80gb', 'a-b-c-d'])
def test_parse_instance_type_rejects_garbage(bad):
    with pytest.raises(ValueError, match='Invalid Fluence instance type'):
        utils.parse_instance_type(bad)


# -------------------------------------------------------------- fetcher


def test_accelerator_names():
    assert fetch_fluence.accelerator_name('a100', 40) == 'A100'
    assert fetch_fluence.accelerator_name('a100', 80) == 'A100-80GB'
    assert fetch_fluence.accelerator_name('v100', 16) == 'V100'
    assert fetch_fluence.accelerator_name('v100', 32) == 'V100-32GB'
    assert fetch_fluence.accelerator_name('h100', 80) == 'H100'
    assert fetch_fluence.accelerator_name('rtxa6000', 48) == 'RTXA6000'
    assert fetch_fluence.accelerator_name('unheard-of', 8) is None


def test_offers_to_rows_keeps_cheapest_per_type_and_region():
    offers = [
        _offer('a', price='18.0000'),
        _offer('b', price='16.5000'),
        _offer('c', price='17.0000', region='FI-5'),
    ]
    rows = fetch_fluence.offers_to_rows(offers)
    assert [(r[0], r[7], r[8]) for r in rows] == [
        (INSTANCE_TYPE, 'FI-5', 17.0),
        (INSTANCE_TYPE, 'US-1', 16.5),
    ]
    row = rows[1]
    assert row[2:6] == [128.0, 1024.0, 'H100', 8.0]
    gpu_info = json.loads(row[6])
    assert gpu_info['Gpus'][0] == {
        'Name': 'H100',
        'Count': 8,
        'MemoryInfo': {
            'SizeInMiB': 80 * 1024
        },
    }
    assert gpu_info['TotalGpuMemoryInMiB'] == 8 * 80 * 1024


def test_offers_to_rows_skips_unusable_offers():
    offers = [
        _offer('sold-out', status='sold_out'),
        _offer('amd', vendor='amd', model='mi300x', vram=192),
        _offer('unknown-model', model='mystery'),
        {
            'id': 'broken'
        },
    ]
    assert fetch_fluence.offers_to_rows(offers) == []


def test_create_catalog_writes_csv_and_keeps_old_one_when_empty(tmp_path):
    out = tmp_path / 'fluence' / 'vms.csv'
    with mock.patch.object(fetch_fluence,
                           'fetch_offers',
                           return_value=[_offer()]):
        fetch_fluence.create_catalog(str(out))
    reader = list(csv.DictReader(io.StringIO(out.read_text())))
    assert reader[0]['InstanceType'] == INSTANCE_TYPE
    assert reader[0]['UpstreamCloudId'] == INSTANCE_TYPE
    assert reader[0]['Region'] == 'US-1'
    assert reader[0]['AcceleratorName'] == 'H100'
    assert reader[0]['SpotPrice'] == ''

    before = out.read_text()
    with mock.patch.object(fetch_fluence, 'fetch_offers', return_value=[]):
        fetch_fluence.create_catalog(str(out))
    assert out.read_text() == before


# ---------------------------------------------------------------- cloud


def test_cloud_basics():
    cloud = fluence_cloud.Fluence()
    assert cloud.name == 'fluence'
    assert cloud._REPR == 'Fluence'
    assert cloud._MAX_CLUSTER_NAME_LEN_LIMIT == 25


def test_zones_are_rejected():
    with pytest.raises(ValueError, match='does not support zones'):
        fluence_cloud.Fluence().validate_region_zone('US-1', 'zone-1')


def test_unsupported_features():
    unsupported = fluence_cloud.Fluence._CLOUD_UNSUPPORTED_FEATURES
    for feature in (clouds.CloudImplementationFeatures.STOP,
                    clouds.CloudImplementationFeatures.MULTI_NODE,
                    clouds.CloudImplementationFeatures.SPOT_INSTANCE,
                    clouds.CloudImplementationFeatures.OPEN_PORTS):
        assert feature in unsupported
    assert clouds.CloudImplementationFeatures.IMAGE_ID not in unsupported


def test_credentials_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv('FLUENCE_API_KEY', 'key-from-env')
    ok, error = fluence_cloud.Fluence.check_credentials(
        clouds.CloudCapability.COMPUTE)
    assert ok and error is None


def test_credentials_from_file(monkeypatch, tmp_path):
    monkeypatch.delenv('FLUENCE_API_KEY', raising=False)
    key_file = tmp_path / 'api_key'
    key_file.write_text('key-from-file\n')
    monkeypatch.setattr(fluence_adaptor, 'API_KEY_PATH', str(key_file))
    assert fluence_adaptor.get_fluence_configuration() == (True, None)
    assert fluence_adaptor._read_api_key() == 'key-from-file'


def test_credentials_missing(monkeypatch, tmp_path):
    monkeypatch.delenv('FLUENCE_API_KEY', raising=False)
    monkeypatch.setattr(fluence_adaptor, 'API_KEY_PATH',
                        str(tmp_path / 'missing'))
    ok, error = fluence_adaptor.get_fluence_configuration()
    assert not ok
    assert 'FLUENCE_API_KEY' in error


def test_credential_file_mount(monkeypatch, tmp_path):
    key_file = tmp_path / 'api_key'
    key_file.write_text('k')
    monkeypatch.setattr(fluence_cloud.Fluence, 'CREDENTIALS_PATH',
                        str(key_file))
    mounts = fluence_cloud.Fluence().get_credential_file_mounts()
    assert mounts == {str(key_file): fluence_adaptor.API_KEY_PATH}


# -------------------------------------------------------------- adaptor


def _response(status: int, body: Dict[str, Any]) -> mock.Mock:
    response = mock.Mock()
    response.status_code = status
    response.json.return_value = body
    response.text = json.dumps(body)
    return response


def test_client_sends_api_key_and_paginates():
    pages = [
        _response(200, {
            'items': [1, 2],
            'pagination': {
                'totalPages': 2
            }
        }),
        _response(200, {
            'items': [3],
            'pagination': {
                'totalPages': 2
            }
        }),
    ]
    with mock.patch('requests.request', side_effect=pages) as request:
        client = fluence_adaptor.FluenceClient(api_key='k',
                                               base_url='https://x.test')
        assert client.list_offers(workload='vm') == [1, 2, 3]
    first = request.call_args_list[0]
    assert first.args == ('GET', 'https://x.test/v3/gpu/offers')
    assert first.kwargs['headers']['X-API-KEY'] == 'k'
    assert first.kwargs['params']['page'] == 1
    assert request.call_args_list[1].kwargs['params']['page'] == 2


def test_client_raises_api_errors():
    body = {'code': 'no_offer_matches', 'error': 'nothing', 'details': []}
    with mock.patch('requests.request', return_value=_response(404, body)):
        client = fluence_adaptor.FluenceClient(api_key='k')
        with pytest.raises(fluence_adaptor.FluenceAPIError) as e:
            client.get_instance('x')
    assert e.value.code == 'no_offer_matches'
    assert e.value.status_code == 404


def test_client_retries_rate_limits():
    answers = [
        _response(429, {
            'code': 'rate_limited',
            'error': 'slow down'
        }),
        _response(200, {'id': 'ok'}),
    ]
    with mock.patch('requests.request', side_effect=answers), \
            mock.patch('time.sleep'):
        client = fluence_adaptor.FluenceClient(api_key='k')
        assert client.get_instance('x') == {'id': 'ok'}


# ------------------------------------------------------------ provision


@pytest.fixture
def client():
    fake = mock.MagicMock()
    fake.list_instances.return_value = []
    with mock.patch.object(fluence_instance, '_client', return_value=fake), \
            mock.patch('time.sleep'):
        yield fake


def test_run_instances_creates_and_waits(client):
    client.list_offers.return_value = [
        _offer('cheap', price='15.0000'),
    ]
    client.create_instance.return_value = {'id': 'i-1', 'status': 'pending'}
    client.get_instance.side_effect = [
        _instance(status='provisioning'),
        _instance(status='running'),
    ]
    record = fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    assert record.head_instance_id == 'i-1'
    assert record.created_instance_ids == ['i-1']
    assert record.provider_name == 'fluence'

    body, key = client.create_instance.call_args.args
    assert key.startswith('skypilot-')
    assert body['name'] == 'c1'
    assert body['labels'] == {'skypilot-cluster': 'c1', 'skypilot-node': 'head'}
    requirements = body['requirements']
    assert requirements['offerId'] == 'cheap'
    assert requirements['maxPricePerHour'] == '15.0000'
    assert requirements['gpu'] == {
        'vendor': 'nvidia',
        'model': 'h100',
        'count': 8,
        'vramGib': 80,
        'interface': 'sxm',
    }
    # The newest image with CUDA drivers, and the public key inline.
    assert body['vm'] == {
        'sshKey': 'ssh-ed25519 AAAA test',
        'osImage': 'ubuntu-24.04-cuda12.9',
    }
    filters = client.list_offers.call_args.kwargs
    assert filters['regionLabel'] == 'US-1'
    assert filters['gpuModel'] == 'h100'


def test_run_instances_truncates_the_name(client):
    client.list_offers.return_value = [_offer()]
    client.create_instance.return_value = {'id': 'i-1'}
    client.get_instance.return_value = _instance()
    fluence_instance.run_instances('US-1', 'c', 'x' * 40, _config())
    assert len(client.create_instance.call_args.args[0]['name']) == 25


def test_run_instances_uses_the_users_image(client):
    client.list_offers.return_value = [_offer()]
    client.create_instance.return_value = {'id': 'i-1'}
    client.get_instance.return_value = _instance()
    fluence_instance.run_instances('US-1', 'c1', 'c1',
                                   _config(ImageId='my-image'))
    assert client.create_instance.call_args.args[0]['vm'][
        'osImage'] == 'my-image'


def test_run_instances_sets_a_disk_size_the_offer_allows(client):
    disk = {'minGib': 100, 'maxGib': 1000, 'stepGib': 50}
    client.list_offers.return_value = [_offer(disk=disk)]
    client.create_instance.return_value = {'id': 'i-1'}
    client.get_instance.return_value = _instance()
    fluence_instance.run_instances('US-1', 'c1', 'c1', _config(DiskSize=270))
    assert client.create_instance.call_args.args[0]['vm']['diskGib'] == 300


def test_run_instances_skips_other_interfaces_and_sold_out(client):
    client.list_offers.return_value = [
        _offer('pcie', interface='pcie'),
        _offer('gone', status='sold_out'),
        _offer('good'),
    ]
    client.create_instance.return_value = {'id': 'i-1'}
    client.get_instance.return_value = _instance()
    fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    assert client.create_instance.call_args.args[0]['requirements'][
        'offerId'] == 'good'


def test_run_instances_prefers_the_exact_hardware(client):
    client.list_offers.return_value = [
        _offer('bigger', vcpu=256, price='15.0000'),
        _offer('exact', price='16.0000'),
    ]
    client.create_instance.return_value = {'id': 'i-1'}
    client.get_instance.return_value = _instance()
    fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    assert client.create_instance.call_args.args[0]['requirements'][
        'offerId'] == 'exact'


def test_run_instances_tries_the_next_offer_without_capacity(client):
    client.list_offers.return_value = [
        _offer('first', price='16.0000'),
        _offer('second', price='17.0000'),
    ]
    client.create_instance.side_effect = [
        fluence_adaptor.FluenceAPIError(409, 'no_offer_matches', 'gone'),
        {
            'id': 'i-2'
        },
    ]
    client.get_instance.return_value = _instance('i-2')
    record = fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    assert record.head_instance_id == 'i-2'
    offers_tried = [
        c.args[0]['requirements']['offerId']
        for c in client.create_instance.call_args_list
    ]
    assert offers_tried == ['first', 'second']


def test_run_instances_tries_the_next_offer_when_one_runs_out_of_stock(client):
    client.list_offers.return_value = [_offer('first'), _offer('second')]
    client.create_instance.side_effect = [{'id': 'i-1'}, {'id': 'i-2'}]
    client.get_instance.side_effect = [
        _instance('i-1', status='failed'),
        _instance('i-2'),
    ]
    record = fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    assert record.head_instance_id == 'i-2'


def test_run_instances_fails_when_every_offer_fails(client):
    client.list_offers.return_value = [_offer('only')]
    client.create_instance.side_effect = fluence_adaptor.FluenceAPIError(
        409, 'no_offer_matches', 'gone')
    with pytest.raises(exceptions.ResourcesUnavailableError):
        fluence_instance.run_instances('US-1', 'c1', 'c1', _config())


def test_run_instances_without_offers(client):
    client.list_offers.return_value = []
    with pytest.raises(exceptions.ResourcesUnavailableError,
                       match='No Fluence offer'):
        fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    client.create_instance.assert_not_called()


def test_run_instances_reports_authentication_errors(client):
    client.list_offers.return_value = [_offer()]
    client.create_instance.side_effect = fluence_adaptor.FluenceAPIError(
        401, 'unauthenticated', 'bad key')
    with pytest.raises(exceptions.ResourcesUnavailableError, match='bad key'):
        fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    # A bad key is not a reason to try other offers.
    assert client.create_instance.call_count == 1


def test_run_instances_deletes_an_instance_that_never_runs(client):
    client.list_offers.return_value = [_offer()]
    client.create_instance.return_value = {'id': 'i-1'}
    client.get_instance.return_value = _instance(status='provisioning')
    clock = iter([0, 0, 10**6, 10**6, 10**6, 10**6])
    with mock.patch('time.time', side_effect=lambda: next(clock)):
        with pytest.raises(exceptions.ResourcesUnavailableError):
            fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    client.delete_instance.assert_called_once_with('i-1')


def test_run_instances_reuses_an_existing_instance(client):
    client.list_instances.return_value = [_instance('i-9')]
    record = fluence_instance.run_instances('US-1', 'c1', 'c1', _config())
    assert record.head_instance_id == 'i-9'
    assert record.created_instance_ids == []
    client.create_instance.assert_not_called()


def test_run_instances_rejects_multiple_nodes(client):
    config = _config()
    config.count = 2
    with pytest.raises(ValueError, match='one node'):
        fluence_instance.run_instances('US-1', 'c1', 'c1', config)


def test_get_cluster_info(client):
    client.list_instances.return_value = [
        _instance('i-1', port=2222, user='root'),
        _instance('i-2', status='provisioning', head=False),
    ]
    info = fluence_instance.get_cluster_info('US-1', 'c1', {'region': 'US-1'})
    assert info.head_instance_id == 'i-1'
    assert list(info.instances) == ['i-1']
    node = info.instances['i-1'][0]
    assert node.external_ip == '203.0.113.7'
    assert node.ssh_port == 2222
    assert info.ssh_user == 'root'
    assert info.provider_name == 'fluence'


def test_query_instances(client):
    client.list_instances.return_value = [
        _instance('up', status='running'),
        _instance('init', status='provisioning'),
        _instance('gone', status='terminating'),
        _instance('future', status='some-new-status'),
    ]
    statuses = fluence_instance.query_instances('c1', {'region': 'US-1'})
    assert statuses == {
        'up': (status_lib.ClusterStatus.UP, None),
        'init': (status_lib.ClusterStatus.INIT, None),
        'future': (status_lib.ClusterStatus.INIT, None),
    }
    filters = client.list_instances.call_args.kwargs
    assert filters['label'] == 'skypilot-cluster=c1'
    assert filters['live'] == 'true'


def test_query_instances_includes_ended_ones_on_request(client):
    client.list_instances.return_value = [_instance('done', status='ended')]
    statuses = fluence_instance.query_instances('c1', {},
                                                non_terminated_only=False)
    assert statuses == {'done': (None, None)}
    assert 'live' not in client.list_instances.call_args.kwargs


def test_terminate_instances(client):
    client.list_instances.side_effect = [
        [_instance('i-1')],
        [_instance('i-1', status='terminating')],
        [],
    ]
    fluence_instance.terminate_instances('c1')
    client.delete_instance.assert_called_once_with('i-1')


def test_terminate_instances_is_idempotent(client):
    fluence_instance.terminate_instances('c1')
    client.delete_instance.assert_not_called()


def test_terminate_ignores_instances_that_are_already_gone(client):
    client.list_instances.side_effect = [[_instance('i-1')], []]
    client.delete_instance.side_effect = fluence_adaptor.FluenceAPIError(
        404, 'instance_not_found', 'gone')
    fluence_instance.terminate_instances('c1')


def test_terminate_worker_only_keeps_the_head(client):
    client.list_instances.return_value = [_instance('i-1')]
    fluence_instance.terminate_instances('c1', worker_only=True)
    client.delete_instance.assert_not_called()


def test_stop_is_not_supported():
    with pytest.raises(NotImplementedError):
        fluence_instance.stop_instances('c1')


def test_default_template_variables_do_not_mutate_features():
    before = copy.copy(fluence_cloud.Fluence._CLOUD_UNSUPPORTED_FEATURES)
    fluence_cloud.Fluence._unsupported_features_for_resources(
        mock.Mock()).clear()
    assert fluence_cloud.Fluence._CLOUD_UNSUPPORTED_FEATURES == before
