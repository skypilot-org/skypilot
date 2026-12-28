"""Tests for Hot Aisle provider helpers."""

import json

import pytest
import sqlalchemy

import sky
from sky.catalog import hotaisle_catalog
from sky.provision.hotaisle import hotaisle_utils
from sky.provision.hotaisle import instance as hotaisle_instance
from sky.utils import status_lib
from sky.utils.db import kv_cache


def test_hotaisle_catalog_row_from_available_vm():
    vm_type = {
        'Quantity': 2,
        'OnDemandPrice': 1234,
        'Specs': {
            'cpu_cores': 16,
            'ram_capacity': 64 * 1024**3,
            'disk_capacity': 200 * 1024**3,
            'gpus': [{
                'count': 4,
                'manufacturer': 'AMD',
                'model': 'MI300X',
            }],
        },
    }

    row = hotaisle_catalog._row_from_available_vm(vm_type)

    assert row['InstanceType'].startswith('ha-c16-m64-d200-g4xmi300x-')
    assert row['AcceleratorName'] == 'MI300X'
    assert row['AcceleratorCount'] == 4
    assert row['vCPUs'] == 16
    assert row['MemoryGiB'] == 64
    assert row['Price'] == 12.34
    assert row['Region'] == 'global'
    assert '"cpu_cores": 16' in row['Spec']


@pytest.fixture
def inventory(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HOTAISLE_API_TOKEN', 'test-token')
    monkeypatch.setenv('HOTAISLE_TEAM', 'team-a')
    monkeypatch.setenv('HOTAISLE_ENDPOINT', 'https://example.test/api')
    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/cache.db')
    monkeypatch.setattr(kv_cache._db_manager, '_engine', engine)
    kv_cache.create_table(engine)
    vms = [{
        'Quantity': 1,
        'OnDemandPrice': 1234,
        'Specs': {
            'cpu_cores': 16,
            'ram_capacity': 64 * 1024**3,
            'disk_capacity': 200 * 1024**3,
            'gpus': [{
                'model': 'MI300X',
                'count': 4
            }],
        },
    }]
    monkeypatch.setattr(hotaisle_utils.HotAisleClient,
                        'list_available_virtual_machines', lambda self: vms)
    hotaisle_catalog._load_catalog.cache_clear()
    yield vms
    hotaisle_catalog._load_catalog.cache_clear()
    engine.dispose()


@pytest.mark.parametrize('removed', [True, False])
def test_hotaisle_restart_after_last_allocation(inventory, removed,
                                                monkeypatch):
    specs = inventory[0]['Specs']
    instance_type = hotaisle_catalog.get_default_instance_type()
    resources = sky.Resources(infra='hotaisle/global',
                              instance_type=instance_type)
    resources.validate()

    def deploy_config(res):
        return res.cloud.make_deploy_resources_variables(
            res, None, sky.clouds.Region('global'), None, 1)

    original = deploy_config(resources)
    if removed:
        inventory.clear()
    else:
        inventory[0].update(Quantity=0, OnDemandPrice=None)
    hotaisle_catalog._load_catalog.cache_clear()

    restarted = resources.copy()
    restarted.validate()
    assert restarted.get_cost(3600) == pytest.approx(12.34)
    assert restarted.accelerators == {'MI300X': 4}
    assert hotaisle_catalog.get_vcpus_mem_from_instance_type(instance_type) == (
        16, 64)
    assert deploy_config(restarted) == original
    assert json.loads(original['hotaisle_spec']) == specs
    assert hotaisle_catalog.get_default_instance_type() is None
    assert not hotaisle_catalog.get_region_zones_for_instance_type(
        instance_type, use_spot=False)
    assert not hotaisle_catalog.list_accelerators(True, None, None, None)

    monkeypatch.setenv('HOTAISLE_TEAM', 'team-b')
    inventory.clear()
    assert not hotaisle_catalog.instance_type_exists(instance_type)


def test_hotaisle_description_role():
    description = hotaisle_instance._description('cluster1', 'head')

    assert hotaisle_instance._description_role(description,
                                               'cluster1') == ('head')
    assert hotaisle_instance._description_role(description, 'cluster2') is None
    assert hotaisle_instance._description_role(None, 'cluster1') is None


def test_hotaisle_status_mapping():
    assert hotaisle_instance._status_to_skypilot('running') == (
        status_lib.ClusterStatus.UP)
    assert hotaisle_instance._status_to_skypilot('shut off') == (
        status_lib.ClusterStatus.STOPPED)
    assert hotaisle_instance._status_to_skypilot('deleted') is None
    assert hotaisle_instance._status_to_skypilot('starting') == (
        status_lib.ClusterStatus.INIT)


def test_hotaisle_credential_file_mounts(monkeypatch, tmp_path):
    token_path = tmp_path / '.hotaisle' / 'token'
    token_path.parent.mkdir()
    token_path.write_text('token')
    monkeypatch.setenv('HOME', str(tmp_path))

    mounts = hotaisle_utils.get_credential_file_mounts()

    assert mounts == {'~/.hotaisle/token': '~/.hotaisle/token'}


@pytest.fixture
def unconfigured_client(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('HOTAISLE_TEAM', raising=False)
    return hotaisle_utils.HotAisleClient(api_token='abc')


def test_hotaisle_selects_only_valid_team(monkeypatch, unconfigured_client):
    teams = [
        None, {}, {
            'handle': None
        }, {
            'handle': 42
        }, {
            'handle': ''
        }, {
            'handle': 'team-a'
        }
    ]
    monkeypatch.setattr(unconfigured_client, 'get_user',
                        lambda: {'teams': teams})

    assert unconfigured_client.get_team() == 'team-a'


@pytest.mark.parametrize('teams, message', [
    ([{
        'handle': None
    }], 'No Hot Aisle team'),
    ([{
        'handle': 'team-a'
    }, {
        'handle': 42
    }, {
        'handle': 'team-b'
    }], 'Available teams: team-a, team-b'),
])
def test_hotaisle_team_selection_errors(monkeypatch, unconfigured_client, teams,
                                        message):
    monkeypatch.setattr(unconfigured_client, 'get_user',
                        lambda: {'teams': teams})

    with pytest.raises(hotaisle_utils.HotAisleAPIError, match=message):
        unconfigured_client.get_team()


@pytest.mark.parametrize('source', ['argument', 'environment', 'config'])
def test_hotaisle_rejects_http_endpoint(monkeypatch, tmp_path, source):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('HOTAISLE_ENDPOINT', raising=False)
    endpoint = 'http://example.test/api'
    if source == 'environment':
        monkeypatch.setenv('HOTAISLE_ENDPOINT', endpoint)
    elif source == 'config':
        config = tmp_path / '.hotaisle' / 'config.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'endpoint': endpoint}))

    with pytest.raises(hotaisle_utils.HotAisleAPIError, match='HTTPS'):
        hotaisle_utils.HotAisleClient(
            api_token='abc',
            endpoint=endpoint if source == 'argument' else None)


def test_hotaisle_request_headers(monkeypatch):
    requests_seen = []

    class FakeResponse:

        ok = True
        status_code = 200

        def json(self):
            return {'ok': True}

    def fake_request(method, url, headers, timeout, **kwargs):
        del timeout
        requests_seen.append((method, url, headers, kwargs))
        return FakeResponse()

    monkeypatch.setattr(hotaisle_utils.requests, 'request', fake_request)
    client = hotaisle_utils.HotAisleClient(api_token='abc',
                                           endpoint='https://example.test/api',
                                           team='team-a')

    assert client.get_virtual_machine('vm 1') == {'ok': True}

    method, url, headers, kwargs = requests_seen[0]
    assert method == 'GET'
    assert url == (
        'https://example.test/api/teams/team-a/virtual_machines/vm%201/')
    assert headers == {'Authorization': 'Token abc'}
    assert kwargs == {}
