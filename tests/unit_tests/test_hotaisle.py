"""Tests for Hot Aisle provider helpers."""

import json
from unittest import mock

import pytest
import sqlalchemy
import yaml

import sky
from sky import backends
from sky import core
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.catalog import hotaisle_catalog
from sky.provision import common
from sky.provision.hotaisle import hotaisle_utils
from sky.provision.hotaisle import instance as hotaisle_instance
from sky.utils import common_utils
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


def test_hotaisle_padded_credentials(monkeypatch, inventory):
    seen = []
    monkeypatch.setenv('HOTAISLE_API_TOKEN', '  test-token\n')
    monkeypatch.setenv('HOTAISLE_TEAM', ' team-a ')
    monkeypatch.setenv('HOTAISLE_ENDPOINT', ' https://example.test/api/ ')

    def record(client):
        seen.append((client.headers, client.endpoint, client.get_team()))

    def available(client):
        record(client)
        return inventory

    monkeypatch.setattr(hotaisle_utils.HotAisleClient, 'get_user', record)
    monkeypatch.setattr(hotaisle_utils.HotAisleClient,
                        'list_available_virtual_machines', available)
    assert sky.clouds.HotAisle._check_compute_credentials() == (True, None)
    assert hotaisle_catalog.get_default_instance_type() is not None
    monkeypatch.setenv('HOTAISLE_TEAM', ' team-b ')
    assert hotaisle_catalog.get_default_instance_type() is not None
    assert seen == [({
        'Authorization': 'Token test-token'
    }, 'https://example.test/api/', team)
                    for team in ('team-a', 'team-a', 'team-b')]


@pytest.mark.parametrize('dryrun', [True, False])
def test_hotaisle_render_does_not_record_deployment(inventory, dryrun):
    instance_type = hotaisle_catalog.get_default_instance_type()
    res = sky.Resources(infra='hotaisle/global', instance_type=instance_type)
    variables = res.cloud.make_deploy_resources_variables(
        res, None, sky.clouds.Region('global'), None, 1, dryrun=dryrun)
    assert json.loads(variables['hotaisle_spec']) == inventory[0]['Specs']
    inventory.clear()
    hotaisle_catalog._load_catalog.cache_clear()
    assert not hotaisle_catalog.instance_type_exists(instance_type)


@pytest.mark.parametrize('removed', [True, False])
def test_hotaisle_restart_after_last_allocation(inventory, removed, monkeypatch,
                                                tmp_path):
    specs = inventory[0]['Specs']
    instance_type = hotaisle_catalog.get_default_instance_type()
    resources = sky.Resources(infra='hotaisle/global',
                              instance_type=instance_type)
    resources.validate()

    def deploy_config(res):
        return res.cloud.make_deploy_resources_variables(
            res, None, sky.clouds.Region('global'), None, 1)

    original = deploy_config(resources)
    path = tmp_path / 'cluster.yaml'
    variables = dict(original,
                     num_nodes=1,
                     credentials={},
                     ssh_private_key='test-key')
    common_utils.fill_template('hotaisle-ray.yml.j2', variables, str(path))
    cluster = yaml.safe_load(path.read_text())
    assert cluster['file_mounts']['~/.ssh/sky-cluster-key'] == 'test-key'
    node = cluster['available_node_types'][cluster['head_node_type']]
    config = common.ProvisionConfig(provider_config=cluster['provider'],
                                    authentication_config=cluster['auth'],
                                    docker_config={},
                                    node_config=node['node_config'],
                                    count=1,
                                    tags={},
                                    resume_stopped_nodes=True,
                                    ports_to_open_on_launch=None)
    vms = []

    def provision(self, requested):
        assert requested == specs
        vm = {'name': 'new-vm'}
        vms.append(vm)
        return vm

    client = hotaisle_utils.HotAisleClient
    monkeypatch.setattr(client, 'list_virtual_machines', lambda self: vms)
    monkeypatch.setattr(client, 'provision_virtual_machine', provision)
    monkeypatch.setattr(
        client, 'update_virtual_machine',
        lambda self, name, desc: vms[0].update(description=desc))
    monkeypatch.setattr(client, 'get_virtual_machine_state',
                        lambda self, name: 'running')
    if removed:
        inventory.clear()
    else:
        inventory[0].update(Quantity=0, OnDemandPrice=None)
    hotaisle_catalog._load_catalog.cache_clear()

    record = hotaisle_instance.run_instances('global', 'test', 'test', config)
    assert record.created_instance_ids == ['new-vm']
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


def test_hotaisle_automatic_teardown_needs_matching_files(
        monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    for key in ('HOTAISLE_API_TOKEN', 'HOTAISLE_ENDPOINT', 'HOTAISLE_TEAM'):
        monkeypatch.delenv(key, raising=False)
    token = tmp_path / '.hotaisle' / 'token'
    token.parent.mkdir()
    token.write_text('test-token\n')
    res = sky.Resources(cloud=sky.clouds.HotAisle())
    features = sky.clouds.CloudImplementationFeatures
    automatic = {features.AUTOSTOP, features.AUTODOWN}

    def blocked():
        return res.cloud._unsupported_features_for_resources(res).keys()

    assert not automatic.intersection(blocked())
    monkeypatch.setenv('HOTAISLE_TEAM', ' team-a ')
    assert automatic <= blocked()
    assert features.STOP not in blocked()
    config = token.with_name('config.json')
    config.write_text(json.dumps({'team': 'team-a', 'api_token': 'abc'}))
    monkeypatch.setenv('HOTAISLE_API_TOKEN', 'other-token')
    assert automatic <= blocked()
    monkeypatch.setenv('HOTAISLE_API_TOKEN', ' abc ')
    assert not automatic.intersection(blocked())
    monkeypatch.setenv('HOTAISLE_ENDPOINT', 'https://example.test/api')
    assert automatic <= blocked()


@pytest.mark.parametrize('down', [False, True])
@pytest.mark.parametrize('uploaded', [True, False])
def test_hotaisle_autostop_uses_launch_credentials(inventory, monkeypatch,
                                                   tmp_path, uploaded, down):
    config = tmp_path / '.hotaisle' / 'config.json'
    config.parent.mkdir()
    config.write_text(
        json.dumps({
            'api_token': 'test-token',
            'team': 'team-a',
            'endpoint': 'https://example.test/api',
        }))
    res = sky.Resources(
        infra='hotaisle/global',
        instance_type=hotaisle_catalog.get_default_instance_type())
    config.write_text(
        json.dumps({
            'api_token': 'test-token',
            'team': 'team-a',
            'endpoint': 'https://example.test/api',
        }))
    res = sky.Resources(
        infra='hotaisle/global',
        instance_type=hotaisle_catalog.get_default_instance_type())
    mounts = hotaisle_utils.get_credential_file_mounts() if uploaded else {}
    saved = {}
    monkeypatch.setattr(backend_utils.sky_check,
                        'get_cloud_credential_file_mounts', lambda _: mounts)
    monkeypatch.setattr(backend_utils, '_get_yaml_path_from_cluster_name',
                        lambda _: str(tmp_path / 'cluster.yaml'))
    monkeypatch.setattr(backend_utils.auth_utils, 'get_or_generate_keys',
                        lambda: ('test-key', 'test-key.pub'))
    monkeypatch.setattr(backend_utils, '_add_auth_to_cluster_config',
                        lambda *args: None)
    monkeypatch.setattr(backend_utils, '_optimize_file_mounts', lambda _: None)
    monkeypatch.setattr(backend_utils.global_user_state, 'set_cluster_yaml',
                        lambda name, data: saved.update(yaml.safe_load(data)))
    backend_utils.write_cluster_config(
        res,
        1,
        'hotaisle-ray.yml.j2',
        'ha-test',
        tmp_path,
        'wheel',
        sky.clouds.Region('global'),
        keep_launch_fields_in_existing_config=False)
    res.set_remote_identity_none_at_launch(
        saved['provider']['remote_identity_none'])

    # Local files disappear after a credentialed launch, or become available
    # after a launch that did not upload them. Neither changes the head.
    if uploaded:
        config.unlink()
    handle = mock.MagicMock(launched_resources=res.copy())
    backend = mock.MagicMock(spec=backends.CloudVmRayBackend)
    monkeypatch.setattr(backend_utils, 'check_cluster_available',
                        lambda *args, **kwargs: handle)
    monkeypatch.setattr(backend_utils, 'get_backend_from_handle',
                        lambda _: backend)
    if uploaded:
        core.autostop('ha-test', idle_minutes=5, down=down)
        args = backend.set_autostop.call_args.args
        assert args[1] == 5 and args[3] is down
    else:
        with pytest.raises(sky.exceptions.NotSupportedError, match='head node'):
            core.autostop('ha-test', idle_minutes=5, down=down)
        backend.set_autostop.assert_not_called()
        core.autostop('ha-test', idle_minutes=-1, down=down)
        assert backend.set_autostop.call_args.args[1] == -1


@pytest.mark.parametrize('down', [False, True])
@pytest.mark.parametrize('uploaded', [False, True])
def test_hotaisle_restore_timer_after_restart(inventory, monkeypatch, down,
                                              uploaded):
    res = sky.Resources(
        infra='hotaisle/global',
        instance_type=hotaisle_catalog.get_default_instance_type())
    res.set_remote_identity_none_at_launch(uploaded)
    handle = mock.MagicMock(launched_nodes=1, launched_resources=res)
    backend = mock.MagicMock(spec=backends.CloudVmRayBackend)
    monkeypatch.setattr(backend_utils, 'refresh_cluster_status_handle',
                        lambda _: (status_lib.ClusterStatus.STOPPED, handle))
    monkeypatch.setattr(backend_utils, 'get_backend_from_handle',
                        lambda _: backend)
    monkeypatch.setattr(core.global_user_state, 'get_cluster_from_name',
                        lambda *args, **kwargs: dict(autostop=10, to_down=down))
    restarted = mock.MagicMock(launched_resources=res.copy())
    restarted.launched_resources.set_remote_identity_none_at_launch(
        not uploaded)
    backend.provision.return_value = (restarted, False)
    with mock.patch.object(core.logger, 'warning') as warn:
        assert core._start('ha-test') is restarted
    args = backend.set_autostop.call_args.args
    assert args[0] is restarted
    if uploaded:
        assert args[1] == 10 and args[3] is down
    else:
        assert args[1] == -1 and not args[3]
        assert 'running without automatic shutdown' in warn.call_args.args[0]


@pytest.mark.parametrize('down', [False, True])
def test_hotaisle_restart_checks_new_upload_before_power_on(
        inventory, monkeypatch, tmp_path, down):
    res = sky.Resources(
        infra='hotaisle/global',
        instance_type=hotaisle_catalog.get_default_instance_type())
    res.set_remote_identity_none_at_launch(False)
    handle = mock.MagicMock(launched_nodes=1, launched_resources=res)
    backend = mock.MagicMock(spec=backends.CloudVmRayBackend)
    monkeypatch.setattr(backend_utils, 'refresh_cluster_status_handle',
                        lambda _: (status_lib.ClusterStatus.STOPPED, handle))
    monkeypatch.setattr(backend_utils, 'get_backend_from_handle',
                        lambda _: backend)
    provisioner_cls = cloud_vm_ray_backend.RetryingVmProvisioner
    config = provisioner_cls.ToProvisionConfig('ha-test',
                                               res,
                                               1,
                                               status_lib.ClusterStatus.STOPPED,
                                               handle,
                                               prev_cluster_ever_up=True,
                                               prev_config_hash=None)
    monkeypatch.setattr(sky.clouds.HotAisle, 'get_active_user_identity',
                        lambda self: ['team-a'])
    power_on = mock.Mock(return_value={'ray': 'cluster.yaml'})

    def provision(task, **kwargs):
        features = backend.register_info.call_args.kwargs['requested_features']
        provisioner = provisioner_cls(str(tmp_path),
                                      None,
                                      None,
                                      features,
                                      tmp_path,
                                      'wheel',
                                      extra_launch_context={})
        provisioner._retry_zones = power_on
        provisioner.provision_with_retries(task, config, False, False, False)
        return handle, False

    backend.provision.side_effect = provision
    # A prior upload cannot authorize an explicit timer on a new launch.
    with pytest.raises(sky.exceptions.ResourcesUnavailableError,
                       match='head node'):
        core._start('ha-test', idle_minutes_to_autostop=10, down=down)
    power_on.assert_not_called()
    assert res.remote_identity_none_at_launch is False

    # Conversely, adding matching files enables a previously uncredentialed
    # cluster to be relaunched with a timer.
    res.set_remote_identity_none_at_launch(True)
    config_path = tmp_path / '.hotaisle' / 'config.json'
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps({
            'api_token': 'test-token',
            'team': 'team-a',
            'endpoint': 'https://example.test/api',
        }))
    core._start('ha-test', idle_minutes_to_autostop=10, down=down)
    power_on.assert_called_once()
    assert res.remote_identity_none_at_launch is True
    assert backend.set_autostop.call_args.args[1] == 10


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
