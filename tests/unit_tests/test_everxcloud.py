"""Tests for the EverXCloud cloud provider."""
import os
from unittest import mock

import pytest

from sky import clouds
from sky.catalog.data_fetchers import fetch_everxcloud
from sky.clouds import everxcloud as everxcloud_cloud
from sky.provision.everxcloud import instance as evx_instance
from sky.provision.everxcloud import utils as evx_utils
from sky.utils import status_lib

_SLICE = 'rtx-pro-6000-96gb-mig-1g-24gb'


def _offer(offer_id, price, **kwargs):
    offer = {
        'id': offer_id,
        'gpu_model': _SLICE,
        'gpu_count': 1,
        'region': 'sg',
        'hourly_price_micro': price,
        'currency': 'USD',
        'availability': 'available',
        'interruptible': False,
        'template_ids': ['ubuntu-cuda', 'pytorch'],
    }
    offer.update(kwargs)
    return offer


# ---------------------------------------------------------------- instance type
def test_instance_type_round_trip():
    itype = evx_utils.make_instance_type(_SLICE, 1)
    assert itype == f'{_SLICE}_1x'
    assert evx_utils.parse_instance_type(itype) == (_SLICE, 1)
    assert evx_utils.parse_instance_type('b300-288gb_8x') == ('b300-288gb', 8)


def test_parse_instance_type_rejects_garbage():
    with pytest.raises(ValueError):
        evx_utils.parse_instance_type('not-an-instance-type')


# ---------------------------------------------------------------- offer choice
def test_select_offer_picks_cheapest_available():
    offers = [
        _offer('a', 600000),
        _offer('b', 450000),
        _offer('c', 300000, availability='sold_out'),
        _offer('d', 200000, interruptible=True),
        _offer('e', 100000, currency='EUR'),
        _offer('f', 100000, region='us'),
        _offer('g', 100000, gpu_count=2),
    ]
    chosen = evx_utils.select_offer(offers,
                                    gpu_model=_SLICE,
                                    gpu_count=1,
                                    region='sg',
                                    use_spot=False,
                                    template_id='ubuntu-cuda')
    assert chosen['id'] == 'b'


def test_select_offer_spot_and_template_filters():
    offers = [
        _offer('a', 450000, template_ids=['pytorch']),
        _offer('b', 270000, interruptible=True),
    ]
    assert evx_utils.select_offer(offers,
                                  gpu_model=_SLICE,
                                  gpu_count=1,
                                  region='sg',
                                  use_spot=False,
                                  template_id='ubuntu-cuda') is None
    chosen = evx_utils.select_offer(offers,
                                    gpu_model=_SLICE,
                                    gpu_count=1,
                                    region='sg',
                                    use_spot=True,
                                    template_id='ubuntu-cuda')
    assert chosen['id'] == 'b'


def test_select_offer_without_template_constraint():
    offers = [_offer('a', 450000, template_ids=[])]
    chosen = evx_utils.select_offer(offers,
                                    gpu_model=_SLICE,
                                    gpu_count=1,
                                    region='sg',
                                    use_spot=False,
                                    template_id=None)
    assert chosen['id'] == 'a'


# -------------------------------------------------------------- state mapping
@pytest.mark.parametrize('state,expected', [
    ('requested', status_lib.ClusterStatus.INIT),
    ('provisioning', status_lib.ClusterStatus.INIT),
    ('booting', status_lib.ClusterStatus.INIT),
    ('running', status_lib.ClusterStatus.UP),
    ('stopped', status_lib.ClusterStatus.STOPPED),
    ('terminating', None),
    ('terminated', None),
    ('failed', None),
    ('preempted', None),
])
def test_status_mapping(state, expected):
    assert evx_instance.STATUS_MAP[state] == expected


# ------------------------------------------------------------------- API client
def test_api_key_from_env_then_file(tmp_path, monkeypatch):
    key_file = tmp_path / 'api_key'
    key_file.write_text('file-key\n')
    monkeypatch.setattr(evx_utils, 'API_KEY_PATH', str(key_file))
    monkeypatch.delenv(evx_utils.API_KEY_ENV_VAR, raising=False)
    assert evx_utils.read_api_key() == 'file-key'
    monkeypatch.setenv(evx_utils.API_KEY_ENV_VAR, 'env-key')
    assert evx_utils.read_api_key() == 'env-key'


def test_api_key_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(evx_utils, 'API_KEY_PATH', str(tmp_path / 'nope'))
    monkeypatch.delenv(evx_utils.API_KEY_ENV_VAR, raising=False)
    assert evx_utils.read_api_key() is None


def _response(status=200, payload=None):
    resp = mock.Mock()
    resp.status_code = status
    resp.json.return_value = payload if payload is not None else {}
    resp.text = ''
    return resp


def test_request_sets_user_agent_and_idempotency_on_writes():
    client = evx_utils.EverXCloudClient(api_key='k')
    with mock.patch.object(evx_utils.requests,
                           'request',
                           return_value=_response(202, {
                               'success': True,
                               'data': {
                                   'id': 'i-1'
                               }
                           })) as req:
        data = client.create_instance({'offer_id': 'o'}, idempotency_key='abc')
    assert data == {'id': 'i-1'}
    kwargs = req.call_args.kwargs
    assert kwargs['headers']['User-Agent'].startswith('skypilot/')
    assert kwargs['headers']['Idempotency-Key'] == 'abc'
    assert kwargs['headers']['Authorization'] == 'Bearer k'


def test_request_get_has_no_idempotency_key():
    client = evx_utils.EverXCloudClient(api_key='k')
    with mock.patch.object(evx_utils.requests,
                           'request',
                           return_value=_response(200, {
                               'success': True,
                               'data': {
                                   'id': 'i-1'
                               }
                           })) as req:
        client.get_instance('i-1')
    assert 'Idempotency-Key' not in req.call_args.kwargs['headers']


def test_error_envelope_raises_with_code():
    client = evx_utils.EverXCloudClient(api_key='k')
    body = {
        'success': False,
        'error': {
            'code': 'offer_unavailable',
            'message': 'gone',
            'request_id': 'r1'
        }
    }
    with mock.patch.object(evx_utils.requests,
                           'request',
                           return_value=_response(409, body)):
        with pytest.raises(evx_utils.EverXCloudError) as exc:
            client.create_instance({'offer_id': 'o'})
    assert exc.value.code == 'offer_unavailable'
    assert exc.value.status == 409
    assert 'gone' in str(exc.value)
    assert 'Bearer' not in str(exc.value)


def test_list_instances_passes_name_prefix_and_filters_client_side():
    client = evx_utils.EverXCloudClient(api_key='k')
    page = {
        'success': True,
        'data': [{
            'id': '1',
            'name': 'sky-a-1234-head'
        }, {
            'id': '2',
            'name': 'sky-ab-1234-head'
        }],
        'meta': {
            'next_cursor': None
        }
    }
    with mock.patch.object(evx_utils.requests,
                           'request',
                           return_value=_response(200, page)) as req:
        found = client.list_instances_by_name_prefix('sky-a-1234')
    assert req.call_args.kwargs['params']['name_prefix'] == 'sky-a-1234'
    assert [i['id'] for i in found] == ['1']


# ------------------------------------------------------------------ provisioner
def _config(region='sg', template=None, use_spot=False, **extra):
    from sky.provision import common
    node_config = {
        'InstanceType': evx_utils.make_instance_type(_SLICE, 1),
        'ImageId': template,
        'Preemptible': use_spot,
    }
    node_config.update(extra)
    return common.ProvisionConfig(provider_config={'region': region},
                                  authentication_config={'ssh_key_id': 'key-1'},
                                  docker_config={},
                                  node_config=node_config,
                                  count=1,
                                  tags={},
                                  resume_stopped_nodes=False,
                                  ports_to_open_on_launch=None)


@pytest.fixture
def fake_client():
    client = mock.Mock()
    client.list_instances_by_name_prefix.return_value = []
    client.list_offers.return_value = [
        _offer('o-expensive', 620000),
        _offer('o-cheap', 450000)
    ]
    client.create_instance.return_value = {'id': 'inst-1', 'state': 'requested'}
    client.get_instance.return_value = {
        'id': 'inst-1',
        'name': 'sky-x-head',
        'state': 'running',
        'ssh': {
            'host': 'ssh-ap.everxcloud.ai',
            'port': 21047,
            'user': 'ubuntu'
        },
    }
    with mock.patch.object(evx_instance.utils,
                           'get_client',
                           return_value=client):
        with mock.patch.object(evx_instance, 'POLL_INTERVAL', 0):
            yield client


def test_run_instances_launches_cheapest_offer(fake_client):
    record = evx_instance.run_instances('sg', 'x', 'sky-x-1234', _config())
    body = fake_client.create_instance.call_args.args[0]
    assert body['offer_id'] == 'o-cheap'
    assert body['expected_hourly_price_micro'] == 450000
    assert body['currency'] == 'USD'
    assert body['template_id'] == 'ubuntu-cuda'
    assert body['ssh_key_id'] == 'key-1'
    assert body['name'] == 'sky-x-1234-head'
    assert 'custom_image' not in body
    assert record.head_instance_id == 'inst-1'
    assert record.created_instance_ids == ['inst-1']
    # The same intent must reuse its idempotency key.
    assert fake_client.create_instance.call_args.kwargs['idempotency_key']


def test_run_instances_custom_image(fake_client):
    evx_instance.run_instances('sg', 'x', 'sky-x-1234',
                               _config(template='docker:pytorch/pytorch:2'))
    body = fake_client.create_instance.call_args.args[0]
    assert body['custom_image'] == 'pytorch/pytorch:2'
    assert 'template_id' not in body


def test_run_instances_named_template(fake_client):
    evx_instance.run_instances('sg', 'x', 'sky-x-1234',
                               _config(template='pytorch'))
    body = fake_client.create_instance.call_args.args[0]
    assert body['template_id'] == 'pytorch'


def test_run_instances_no_offer_raises(fake_client):
    fake_client.list_offers.return_value = []
    with pytest.raises(evx_utils.EverXCloudError, match='No available offer'):
        evx_instance.run_instances('sg', 'x', 'sky-x-1234', _config())
    fake_client.create_instance.assert_not_called()


def test_run_instances_reuses_existing_head(fake_client):
    fake_client.list_instances_by_name_prefix.return_value = [{
        'id': 'inst-9',
        'name': 'sky-x-1234-head',
        'state': 'running'
    }]
    record = evx_instance.run_instances('sg', 'x', 'sky-x-1234', _config())
    assert record.head_instance_id == 'inst-9'
    assert record.created_instance_ids == []
    fake_client.create_instance.assert_not_called()


def test_run_instances_failed_boot_terminates(fake_client):
    fake_client.get_instance.return_value = {
        'id': 'inst-1',
        'state': 'failed',
        'failure_reason': 'image pull failed'
    }
    with pytest.raises(RuntimeError, match='image pull failed'):
        evx_instance.run_instances('sg', 'x', 'sky-x-1234', _config())
    fake_client.delete_instance.assert_called_once()
    assert fake_client.delete_instance.call_args.args[0] == 'inst-1'


def test_terminate_instances_deletes_live_instances(fake_client):
    fake_client.list_instances_by_name_prefix.return_value = [
        {
            'id': 'a',
            'name': 'sky-x-1234-head',
            'state': 'running'
        },
        {
            'id': 'b',
            'name': 'sky-x-1234-head',
            'state': 'terminated'
        },
    ]
    evx_instance.terminate_instances('sky-x-1234')
    deleted = [c.args[0] for c in fake_client.delete_instance.call_args_list]
    assert deleted == ['a']


def test_stop_is_not_supported():
    with pytest.raises(NotImplementedError):
        evx_instance.stop_instances('sky-x-1234')


def test_get_cluster_info_uses_relay(fake_client):
    fake_client.list_instances_by_name_prefix.return_value = [{
        'id': 'inst-1',
        'name': 'sky-x-1234-head',
        'state': 'running',
        'ssh': {
            'host': 'ssh-ap.everxcloud.ai',
            'port': 21047,
            'user': 'ubuntu'
        },
    }]
    info = evx_instance.get_cluster_info('sg', 'sky-x-1234')
    assert info.head_instance_id == 'inst-1'
    head = info.get_head_instance()
    assert head.external_ip == 'ssh-ap.everxcloud.ai'
    assert head.ssh_port == 21047
    assert info.ssh_user == 'ubuntu'


def test_query_instances_maps_states(fake_client):
    fake_client.list_instances_by_name_prefix.return_value = [
        {
            'id': 'a',
            'name': 'sky-x-1234-head',
            'state': 'booting'
        },
        {
            'id': 'b',
            'name': 'sky-x-1234-head',
            'state': 'terminated'
        },
    ]
    result = evx_instance.query_instances('x', 'sky-x-1234')
    assert result == {'a': (status_lib.ClusterStatus.INIT, None)}


# ---------------------------------------------------------------- SSH key setup
def test_ensure_ssh_key_reuses_existing(fake_client):
    fake_client.list_ssh_keys.return_value = [{
        'id': 'k1',
        'public_key': 'ssh-ed25519 AAA comment'
    }]
    assert evx_utils.ensure_ssh_key('ssh-ed25519 AAA other',
                                    client=fake_client) == 'k1'
    fake_client.create_ssh_key.assert_not_called()


def test_ensure_ssh_key_registers_new(fake_client):
    fake_client.list_ssh_keys.return_value = []
    fake_client.create_ssh_key.return_value = {'id': 'k2'}
    assert evx_utils.ensure_ssh_key('ssh-ed25519 BBB',
                                    client=fake_client) == 'k2'
    assert fake_client.create_ssh_key.call_args.args[1] == 'ssh-ed25519 BBB'


# ------------------------------------------------------------------ cloud class
def test_cloud_basics():
    cloud = everxcloud_cloud.EverXCloud()
    assert str(cloud) == 'EverXCloud'
    assert cloud.canonical_name() == 'everxcloud'
    feats = cloud._CLOUD_UNSUPPORTED_FEATURES
    assert clouds.CloudImplementationFeatures.STOP in feats
    assert clouds.CloudImplementationFeatures.MULTI_NODE in feats
    assert clouds.CloudImplementationFeatures.SPOT_INSTANCE in feats
    for reason in feats.values():
        assert isinstance(reason, str)


def test_cluster_name_leaves_room_for_suffix():
    # '<name>-head' must fit in the 60 character instance name limit.
    limit = everxcloud_cloud.EverXCloud._max_cluster_name_length()
    assert limit + len('-head') <= 60


def test_check_credentials_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(evx_utils, 'API_KEY_PATH', str(tmp_path / 'nope'))
    monkeypatch.delenv(evx_utils.API_KEY_ENV_VAR, raising=False)
    ok, msg = everxcloud_cloud.EverXCloud._check_compute_credentials()
    assert not ok
    assert 'EVERXCLOUD_API_KEY' in msg
    assert '~/.everxcloud/api_key' in msg


def test_check_credentials_valid(monkeypatch):
    monkeypatch.setenv(evx_utils.API_KEY_ENV_VAR, 'sk_live_x')
    with mock.patch.object(evx_utils.EverXCloudClient,
                           'verify_credentials',
                           return_value=None):
        ok, msg = everxcloud_cloud.EverXCloud._check_compute_credentials()
    assert ok and msg is None


def test_check_credentials_rejected(monkeypatch):
    monkeypatch.setenv(evx_utils.API_KEY_ENV_VAR, 'sk_live_bad')
    err = evx_utils.EverXCloudError('invalid api key',
                                    code='unauthorized',
                                    status=401)
    with mock.patch.object(evx_utils.EverXCloudClient,
                           'verify_credentials',
                           side_effect=err):
        ok, msg = everxcloud_cloud.EverXCloud._check_compute_credentials()
    assert not ok
    assert 'invalid api key' in msg
    assert 'sk_live_bad' not in msg


def test_api_key_is_never_copied_to_the_cluster(tmp_path, monkeypatch):
    key_file = tmp_path / 'api_key'
    key_file.write_text('k')
    monkeypatch.setattr(evx_utils, 'API_KEY_PATH', str(key_file))
    assert everxcloud_cloud.EverXCloud().get_credential_file_mounts() == {}


# ---------------------------------------------------------------- sudo shim
def test_sudo_shim_is_a_passthrough_for_unprivileged_users(tmp_path):
    """The shim lets SkyPilot's `sudo ...` calls run as the current user."""
    import subprocess
    script = evx_utils.SUDO_SHIM_INSTALL_CMD.replace('~/.local/bin',
                                                     str(tmp_path / 'bin'))
    no_sudo = tmp_path / 'nosudo'
    no_sudo.mkdir()
    (no_sudo / 'sudo').write_text('#!/bin/sh\nexit 1\n')
    (no_sudo / 'sudo').chmod(0o755)
    env = dict(os.environ,
               HOME=str(tmp_path),
               PATH=f'{no_sudo}:{os.environ["PATH"]}')
    subprocess.run(['bash', '-c', script], check=True, env=env)
    shim = tmp_path / 'bin' / 'sudo'
    assert shim.exists() and os.access(shim, os.X_OK)
    out = subprocess.run([str(shim), '-n', '-H', 'echo', 'hello'],
                         check=True,
                         capture_output=True,
                         text=True,
                         env=env)
    assert out.stdout.strip() == 'hello'
    out = subprocess.run([str(shim), 'bash', '-c', 'echo $0 $1', 'a', 'b'],
                         check=True,
                         capture_output=True,
                         text=True,
                         env=env)
    assert out.stdout.strip() == 'a b'
    # Unprivileged failures stay failures (the shim never pretends success).
    assert subprocess.run([str(shim), 'false'], env=env).returncode == 1


def test_sudo_shim_not_installed_over_real_sudo(tmp_path):
    import subprocess
    script = evx_utils.SUDO_SHIM_INSTALL_CMD.replace('~/.local/bin',
                                                     str(tmp_path / 'bin'))
    fake_bin = tmp_path / 'realbin'
    fake_bin.mkdir()
    (fake_bin / 'sudo').write_text('#!/bin/sh\necho real\n')
    (fake_bin / 'sudo').chmod(0o755)
    env = dict(os.environ,
               HOME=str(tmp_path),
               PATH=f'{fake_bin}:{os.environ["PATH"]}')
    subprocess.run(['bash', '-c', script], check=True, env=env)
    assert not (tmp_path / 'bin' / 'sudo').exists()


# ---------------------------------------------------------------- catalog fetch
_PRICING = [
    {
        'gpu_model': _SLICE,
        'region': 'sg',
        'zone': 'asia_pacific',
        'from_hourly_price_micro': 450000,
        'vcpu_per_gpu': 7,
        'ram_gb_per_gpu': 14,
        'vram_gb': None,
    },
    {
        'gpu_model': 'b300-288gb',
        'region': 'us',
        'zone': 'us_east',
        'from_hourly_price_micro': 7700000,
        'vcpu_per_gpu': 32,
        'ram_gb_per_gpu': 388,
        'vram_gb': 288,
    },
    {  # No capacity data: skipped.
        'gpu_model': 'rtx-4090-24gb',
        'region': 'de',
        'from_hourly_price_micro': 350000,
        'vcpu_per_gpu': None,
        'ram_gb_per_gpu': None,
        'vram_gb': 24,
    },
]


@pytest.mark.parametrize('gpu_model,expected', [
    ('b300-288gb', 'B300'),
    ('rtx-pro-6000-96gb', 'RTXPRO6000'),
    ('rtx-4090-24gb', 'RTX4090'),
    ('rtx-pro-6000-96gb-mig-1g-24gb', 'RTXPRO6000-MIG-1g-24gb'),
    ('b300-288gb-mig-2g-67gb', 'B300-MIG-2g-67gb'),
])
def test_accelerator_name(gpu_model, expected):
    assert fetch_everxcloud.accelerator_name(gpu_model) == expected


def test_catalog_rows():
    rows = fetch_everxcloud.build_rows(_PRICING)
    by_type = {r['InstanceType']: r for r in rows}
    slice_row = by_type[f'{_SLICE}_1x']
    assert slice_row['AcceleratorName'] == 'RTXPRO6000-MIG-1g-24gb'
    assert slice_row['AcceleratorCount'] == 1
    assert slice_row['Price'] == pytest.approx(0.45)
    assert slice_row['Region'] == 'sg'
    assert 'AvailabilityZone' not in slice_row
    assert slice_row['vCPUs'] == 7
    assert slice_row['MemoryGiB'] == 14
    # Slices are sold one at a time, full GPUs in powers of two.
    assert f'{_SLICE}_2x' not in by_type
    assert {'b300-288gb_1x', 'b300-288gb_2x', 'b300-288gb_4x', 'b300-288gb_8x'
           } <= set(by_type)
    b8 = by_type['b300-288gb_8x']
    assert b8['Price'] == pytest.approx(7.7 * 8)
    assert b8['vCPUs'] == 32 * 8
    assert not any(r['InstanceType'].startswith('rtx-4090') for r in rows)
    assert "'Name': 'B300'" in b8['GpuInfo']


# ------------------------------------------------- budget, disk and identity
def test_select_offer_respects_hourly_budget_and_disk():
    offers = [
        _offer('cheap-small', 450000, disk_gb=203),
        _offer('mid-big', 600000, disk_gb=600),
        _offer('pricey-big', 900000, disk_gb=1000),
    ]
    kwargs = dict(gpu_model=_SLICE,
                  gpu_count=1,
                  region='sg',
                  use_spot=False,
                  template_id=None)
    assert evx_utils.select_offer(offers, **kwargs)['id'] == 'cheap-small'
    assert evx_utils.select_offer(offers, min_disk_gb=500,
                                  **kwargs)['id'] == 'mid-big'
    assert evx_utils.select_offer(
        offers, min_disk_gb=500, max_hourly_price_micro=500000, **
        kwargs) is None
    # An offer without a known disk size never satisfies an explicit size.
    assert evx_utils.select_offer([_offer('x', 1)], min_disk_gb=1, **
                                  kwargs) is None


def test_run_instances_over_budget_raises_no_offer(fake_client):
    with pytest.raises(evx_utils.EverXCloudError) as e:
        evx_instance.run_instances('sg', 'x', 'sky-x-1234',
                                   _config(MaxHourlyPriceMicro=400000))
    assert e.value.code == 'no_offer'
    assert '$0.40/h' in str(e.value)
    fake_client.create_instance.assert_not_called()


def test_run_instances_within_budget_and_disk(fake_client):
    fake_client.list_offers.return_value = [
        _offer('o-cheap', 450000, disk_gb=100),
        _offer('o-roomy', 620000, disk_gb=500),
    ]
    evx_instance.run_instances(
        'sg', 'x', 'sky-x-1234',
        _config(MaxHourlyPriceMicro=650000, MinDiskGB=400))
    body = fake_client.create_instance.call_args.args[0]
    assert body['offer_id'] == 'o-roomy'
    assert body['expected_hourly_price_micro'] == 620000


def _deploy_vars(**resource_kwargs):
    from sky import resources as resources_lib
    from sky.utils import resources_utils
    cloud = everxcloud_cloud.EverXCloud()
    itype = evx_utils.make_instance_type(_SLICE, 1)
    res = resources_lib.Resources(infra='everxcloud/sg',
                                  instance_type=itype,
                                  **resource_kwargs)
    with mock.patch.object(everxcloud_cloud.EverXCloud,
                           'get_accelerators_from_instance_type',
                           return_value={'RTXPRO6000-MIG-1g-24gb': 1}), \
            mock.patch.object(everxcloud_cloud.EverXCloud,
                              'instance_type_exists',
                              return_value=True), \
            mock.patch.object(everxcloud_cloud.EverXCloud,
                              'validate_region_zone',
                              return_value=('sg', None)):
        return cloud.make_deploy_resources_variables(
            res, resources_utils.ClusterName('x', 'sky-x-1234'),
            clouds.Region('sg'), None, 1)


def test_deploy_vars_carry_budget_and_explicit_disk():
    variables = _deploy_vars(disk_size=500)
    assert variables['min_disk_gb'] == 500
    assert variables['max_hourly_cost_micro'] is None


def test_deploy_vars_budget_keeps_exact_price():
    # 2.01 * 1e6 is 2009999.99... in floating point: truncating it would
    # reject an offer priced exactly at the inclusive $2.01 limit.
    variables = _deploy_vars(max_hourly_cost=2.01)
    assert variables['max_hourly_cost_micro'] == 2_010_000


def test_debug_dump_redacts_api_key():
    from sky.utils import debug_dump_helpers
    assert 'EVERXCLOUD_API_KEY' in debug_dump_helpers.SENSITIVE_ENV_VARS


def test_deploy_vars_ignore_default_disk():
    variables = _deploy_vars()
    assert variables['min_disk_gb'] is None


def test_user_identity_is_the_organization(monkeypatch):
    monkeypatch.setenv(evx_utils.API_KEY_ENV_VAR, 'sk_live_x')
    with mock.patch.object(evx_utils.EverXCloudClient,
                           '_request',
                           return_value={'organization_id': 'org-1'}) as req:
        assert everxcloud_cloud.EverXCloud.get_user_identities() == [['org-1']]
    assert req.call_args.args == ('GET', '/v1/me')


def test_user_identity_without_key(tmp_path, monkeypatch):
    monkeypatch.setattr(evx_utils, 'API_KEY_PATH', str(tmp_path / 'nope'))
    monkeypatch.delenv(evx_utils.API_KEY_ENV_VAR, raising=False)
    assert everxcloud_cloud.EverXCloud.get_user_identities() is None


def test_user_identity_error(monkeypatch):
    from sky import exceptions
    monkeypatch.setenv(evx_utils.API_KEY_ENV_VAR, 'sk_live_x')
    err = evx_utils.EverXCloudError('boom', status=500)
    with mock.patch.object(evx_utils.EverXCloudClient,
                           '_request',
                           side_effect=err):
        with pytest.raises(exceptions.CloudUserIdentityError):
            everxcloud_cloud.EverXCloud.get_user_identities()


def test_api_key_is_forwarded_to_a_local_api_server():
    from sky.server.requests import payloads
    assert evx_utils.API_KEY_ENV_VAR in payloads.EXTERNAL_LOCAL_ENV_VARS


# --------------------------------------------------- unpublished catalog
def test_unreachable_catalog_reads_as_empty():
    import requests

    from sky.catalog import everxcloud_catalog
    lazy = mock.Mock()
    lazy._load_df.side_effect = requests.exceptions.HTTPError('404')
    wrapped = everxcloud_catalog._CatalogOrEmpty(lazy)
    with mock.patch.object(everxcloud_catalog, '_df', wrapped):
        assert everxcloud_catalog.list_accelerators(gpus_only=True,
                                                    name_filter=None,
                                                    region_filter=None,
                                                    quantity_filter=None) == {}
        assert not everxcloud_catalog.instance_type_exists(f'{_SLICE}_1x')
    # Retried on the next call, not cached as empty.
    assert lazy._load_df.call_count >= 2


def test_zones_are_rejected_without_reading_the_catalog():
    from sky.catalog import everxcloud_catalog
    lazy = mock.Mock()
    wrapped = everxcloud_catalog._CatalogOrEmpty(lazy)
    with mock.patch.object(everxcloud_catalog, '_df', wrapped):
        with pytest.raises(ValueError, match='does not support zones'):
            everxcloud_catalog.validate_region_zone(None, 'us-west2-a')
        with pytest.raises(ValueError, match='does not support zones'):
            everxcloud_catalog.get_hourly_cost(f'{_SLICE}_1x', zone='sg-a')
    lazy._load_df.assert_not_called()
