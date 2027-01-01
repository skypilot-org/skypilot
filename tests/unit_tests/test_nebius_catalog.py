"""Tests for the Nebius personalized pricing catalog cache."""

# pylint: disable=protected-access
import logging
import threading
from unittest import mock

import jsonschema
import pandas as pd
import pytest

from sky import clouds
from sky import exceptions
from sky import resources as resources_lib
from sky import skypilot_config
from sky import task
from sky.backends import cloud_vm_ray_backend
from sky.catalog import nebius_catalog
from sky.provision.nebius import utils
from sky.utils import config_utils
from sky.utils import resources_utils
from sky.utils import schemas
from sky.utils import status_lib


def _catalog(price: float) -> pd.DataFrame:
    return pd.DataFrame([{
        'InstanceType': 'test-instance',
        'Region': 'eu-north1',
        'Price': price,
    }])


@pytest.fixture(autouse=True)
def _reset_personal_catalog_cache():
    nebius_catalog._personal_catalogs.clear()
    nebius_catalog._personal_catalog_locks.clear()
    yield
    nebius_catalog._personal_catalogs.clear()
    nebius_catalog._personal_catalog_locks.clear()


def test_personal_catalog_failure_is_cached():
    clock = [1000.0]
    static_df = _catalog(1.0)

    def slow_failed_fetch():
        # Simulate a request that takes longer than the retry interval.
        clock[0] += nebius_catalog._PERSONAL_PRICING_RETRY_SECONDS + 1
        raise RuntimeError('Nebius is unavailable')

    fetch = mock.Mock(side_effect=slow_failed_fetch)

    with mock.patch.object(nebius_catalog, '_static_df', static_df), \
         mock.patch.object(nebius_catalog.skypilot_config,
                           'get_nested',
                           return_value=True), \
         mock.patch('sky.adaptors.nebius.get_tenant_id',
                    return_value='tenant-a'), \
         mock.patch.object(nebius_catalog.time,
                           'time',
                           side_effect=lambda: clock[0]), \
         mock.patch.object(nebius_catalog, '_fetch_user_catalog', fetch), \
         mock.patch.object(nebius_catalog, 'logger'):
        assert nebius_catalog._get_df() is static_df

        # The retry interval starts when the slow failure finishes, so an
        # immediate lookup must use the failure cache.
        assert nebius_catalog._get_df() is static_df
        assert fetch.call_count == 1

        clock[0] += nebius_catalog._PERSONAL_PRICING_RETRY_SECONDS - 1
        assert nebius_catalog._get_df() is static_df
        assert fetch.call_count == 1

        clock[0] += 2
        assert nebius_catalog._get_df() is static_df
        assert fetch.call_count == 2


def test_personal_catalog_expires_and_stale_catalog_is_used_on_failure():
    clock = [1000.0]
    static_df = _catalog(1.0)
    personal_df = _catalog(0.5)
    static_df.attrs['catalog_updated_at'] = 100
    personal_df.attrs['catalog_updated_at'] = 900
    refreshed_df = _catalog(0.25)
    fetch = mock.Mock(side_effect=[
        personal_df,
        RuntimeError('Nebius is unavailable'),
        refreshed_df,
    ])

    with mock.patch.object(nebius_catalog, '_static_df', static_df), \
         mock.patch.object(nebius_catalog.skypilot_config,
                           'get_nested',
                           return_value=True), \
         mock.patch('sky.adaptors.nebius.get_tenant_id',
                    return_value='tenant-a'), \
         mock.patch.object(nebius_catalog.time,
                           'time',
                           side_effect=lambda: clock[0]), \
         mock.patch.object(nebius_catalog.os.path,
                           'getmtime',
                           side_effect=lambda _: clock[0]), \
         mock.patch.object(nebius_catalog, '_fetch_user_catalog', fetch), \
         mock.patch.object(nebius_catalog, 'logger'):
        result = nebius_catalog._get_df()
        assert result.iloc[0]['Price'] == 0.5
        assert fetch.call_count == 1

        clock[0] += nebius_catalog._PULL_FREQUENCY_HOURS * 3600 + 1
        result = nebius_catalog._get_df()
        assert result.iloc[0]['Price'] == 0.5
        assert result.iloc[0]['CatalogUpdatedAt'] == 900
        assert fetch.call_count == 2

        # The failed refresh is cached and serves stale personalized pricing.
        assert nebius_catalog._get_df() is result
        assert fetch.call_count == 2

        clock[0] += nebius_catalog._PERSONAL_PRICING_RETRY_SECONDS + 1
        result = nebius_catalog._get_df()
        assert result.iloc[0]['Price'] == 0.25
        assert fetch.call_count == 3


def test_slow_tenant_fetch_does_not_block_other_tenant_cache_hit():
    static_df = _catalog(1.0)
    tenant_b_df = _catalog(0.4)
    nebius_catalog._personal_catalogs[
        'tenant-b'] = nebius_catalog._PersonalCatalogEntry(
            df=tenant_b_df, expires_at=float('inf'))

    fetch_started = threading.Event()
    allow_fetch = threading.Event()
    tenant_b_done = threading.Event()
    results = {}
    errors = []

    def get_tenant_id():
        return threading.current_thread().name

    def fetch_catalog():
        fetch_started.set()
        assert allow_fetch.wait(timeout=5)
        return _catalog(0.5)

    def get_catalog(key: str):
        try:
            results[key] = nebius_catalog._get_df()
        except Exception as e:  # pylint: disable=broad-except
            errors.append(e)
        finally:
            if key == 'tenant-b':
                tenant_b_done.set()

    with mock.patch.object(nebius_catalog, '_static_df', static_df), \
         mock.patch.object(nebius_catalog.skypilot_config,
                           'get_nested',
                           return_value=True), \
         mock.patch('sky.adaptors.nebius.get_tenant_id',
                    side_effect=get_tenant_id), \
         mock.patch.object(nebius_catalog, '_fetch_user_catalog',
                           side_effect=fetch_catalog), \
         mock.patch.object(nebius_catalog.os.path,
                           'getmtime',
                           return_value=1000.0):
        tenant_a_thread = threading.Thread(target=get_catalog,
                                           args=('tenant-a',),
                                           name='tenant-a')
        tenant_b_thread = threading.Thread(target=get_catalog,
                                           args=('tenant-b',),
                                           name='tenant-b')
        tenant_a_thread.start()
        try:
            assert fetch_started.wait(timeout=2)
            tenant_b_thread.start()
            assert tenant_b_done.wait(timeout=2)
        finally:
            allow_fetch.set()
            tenant_a_thread.join(timeout=5)
            if tenant_b_thread.ident is not None:
                tenant_b_thread.join(timeout=5)

    assert not errors
    assert results['tenant-b'] is tenant_b_df
    assert results['tenant-a'].iloc[0]['Price'] == 0.5


def test_personal_catalog_fetch_failure_is_quiet():
    """A failing personal pricing fetch must not log at WARNING or above.

    The fetch hits an external API mid `sky launch`; failures fall back to
    the static catalog and must not pollute user-facing CLI output.
    """
    static_df = _catalog(1.0)
    fetch = mock.Mock(side_effect=RuntimeError(
        'RequestError INVALID_ARGUMENT: unresolved sku'))

    records = []

    class _CaptureHandler(logging.Handler):

        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _CaptureHandler(level=logging.DEBUG)
    logger = nebius_catalog.logger
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        with mock.patch.object(nebius_catalog, '_static_df', static_df), \
             mock.patch.object(nebius_catalog.skypilot_config,
                               'get_nested',
                               return_value=True), \
             mock.patch('sky.adaptors.nebius.get_tenant_id',
                        return_value='tenant-a'), \
             mock.patch.object(nebius_catalog, '_fetch_user_catalog', fetch):
            assert nebius_catalog._get_df() is static_df
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)

    assert fetch.call_count == 1
    loud_records = [r for r in records if r.levelno >= logging.WARNING]
    assert not loud_records, [r.getMessage() for r in loud_records]
    # The failure is still recorded at debug level for diagnostics.
    assert any(
        'Failed to fetch personal pricing' in r.getMessage() for r in records)


@pytest.mark.parametrize('pricing', [
    {
        'fallback': 'on_demand'
    },
    {
        'policies': ['pricingpolicy-id']
    },
    {
        'policies': {
            'eu-north1': {
                'gpu-h100-sxm': ''
            }
        }
    },
])
def test_invalid_spot_pricing(pricing):
    config = {'nebius': {'spot_pricing': pricing}}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(config, schemas.get_config_schema())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({'config': config}, schemas.get_task_schema())


@pytest.fixture
def spot_catalog(monkeypatch):
    rows = [
        ('gpu-other_small', 'west', 1),
        ('gpu-other_small', 'north', 1),
        ('gpu-h100-sxm_small', 'west', 2),
        ('gpu-h100-sxm_small', 'north', 3),
        ('gpu-h100-sxm_large', 'north', 8),
        ('gpu-l40s-a_small', 'west', 1),
    ]
    df = pd.DataFrame(rows, columns=['InstanceType', 'Region', 'SpotPrice'])
    df['Price'] = df['SpotPrice'] * 2
    df['AcceleratorName'] = ['H100', 'H100', 'H100', 'H100', 'H100', 'L40S']
    df['AcceleratorCount'] = [1, 1, 1, 1, 8, 1]
    df['vCPUs'] = 16
    df['MemoryGiB'] = 200
    monkeypatch.setattr(nebius_catalog, '_get_df', lambda: df)
    policies = {'north': {'gpu-h100-sxm': 'pricingpolicy-default'}}
    pricing = dict(fallback='skip', policies=policies)
    config = config_utils.Config({'nebius': {'spot_pricing': pricing}})
    monkeypatch.setattr(skypilot_config, '_get_loaded_config', lambda: config)
    monkeypatch.setattr(utils, 'get_project_by_region', lambda _: 'project-id')


@pytest.mark.parametrize('accelerators', [None, 'H100:1', 'H100:8'])
def test_skip_filters_before_selecting_cheapest(spot_catalog, accelerators):
    cloud = clouds.Nebius()
    requested = resources_lib.Resources(cloud=cloud,
                                        use_spot=True,
                                        accelerators=accelerators)
    feasible = cloud._get_feasible_launchable_resources(requested)
    chosen = feasible.resources_list[0]
    assert chosen.instance_type == ('gpu-h100-sxm_large' if accelerators
                                    == 'H100:8' else 'gpu-h100-sxm_small')
    assert [r.name for r in chosen.get_valid_regions_for_launchable()
           ] == ['north']

    pinned = chosen.copy(region='west')
    rejected = cloud._get_feasible_launchable_resources(pinned)
    assert rejected.resources_list == []
    assert 'nebius.spot_pricing' in rejected.hint
    regular = pinned.copy(use_spot=False)
    assert cloud._get_feasible_launchable_resources(regular).resources_list


@pytest.mark.parametrize(
    'pricing',
    [
        None,
        # A skip rule for another platform in another region.
        dict(policies={'west': {
            'gpu-h100-sxm': 'skip'
        }}),
        dict(policies={'north': {
            'gpu-l40s-a': 'pricingpolicy-l40s'
        }},
             fallback='skip'),
    ])
def test_spot_pricing_does_not_pick_gpu_for_cpu_request(monkeypatch, pricing):
    # The default instance type is the cheapest preset by on-demand price, a
    # CPU one, which has no spot offer. A spot pricing rule must not turn
    # that infeasible request into a GPU launch.
    nan = float('nan')
    rows = [
        ('cpu-e2_2vcpu-8gb', 'north', 0.06, nan, None, nan, 2, 8),
        ('gpu-l40s-a_small', 'north', 1.5, 0.75, 'L40S', 1, 8, 32),
        ('gpu-h100-sxm_small', 'west', 4.0, 2.0, 'H100', 1, 16, 200),
    ]
    df = pd.DataFrame(rows,
                      columns=[
                          'InstanceType', 'Region', 'Price', 'SpotPrice',
                          'AcceleratorName', 'AcceleratorCount', 'vCPUs',
                          'MemoryGiB'
                      ])
    monkeypatch.setattr(nebius_catalog, '_get_df', lambda: df)
    config = {} if pricing is None else {'nebius': {'spot_pricing': pricing}}
    monkeypatch.setattr(skypilot_config, '_get_loaded_config',
                        lambda: config_utils.Config(config))
    cloud = clouds.Nebius()
    requested = resources_lib.Resources(cloud=cloud, use_spot=True, cpus='2+')
    feasible = cloud._get_feasible_launchable_resources(requested)
    chosen = feasible.resources_list[0]
    assert chosen.instance_type == 'cpu-e2_2vcpu-8gb'
    assert chosen.get_valid_regions_for_launchable() == []


@pytest.mark.parametrize('fallback', ['price_taker', 'skip'])
def test_task_spot_pricing_overrides(spot_catalog, fallback):
    policies = {
        'west': {
            'gpu-h100-sxm': 'pricingpolicy-task',
            'gpu-l40s-a': 'price_taker',
            'gpu-other': 'skip',
        }
    }
    pricing = dict(policies=policies, fallback=fallback)
    workload = task.Task.from_yaml_config({
        'config': {
            'nebius': {
                'spot_pricing': pricing
            }
        },
        'resources': dict(cloud='nebius',
                          use_spot=True,
                          instance_type='gpu-h100-sxm_small'),
    })
    requested = next(iter(workload.resources))
    for region, instance_type, expected_rule in [
        ('north', 'gpu-h100-sxm_small', 'pricingpolicy-default'),
        ('west', 'gpu-h100-sxm_small', 'pricingpolicy-task'),
        ('west', 'gpu-l40s-a_small', 'price_taker'),
        ('west', 'gpu-other_small', 'skip'),
        ('north', 'gpu-other_small', fallback),
    ]:
        offer = requested.copy(region=region, instance_type=instance_type)
        feasible = offer.cloud._get_feasible_launchable_resources(offer)
        assert bool(feasible.resources_list) == (expected_rule != 'skip')
        variables = offer.cloud.make_deploy_resources_variables(
            offer, resources_utils.ClusterName('cluster', 'cluster'),
            clouds.Region(region), None, 1)
        assert variables['spot_pricing'] == expected_rule
    gpu_request = requested.copy(region='west',
                                 instance_type=None,
                                 accelerators='H100:1')
    feasible = gpu_request.cloud._get_feasible_launchable_resources(gpu_request)
    assert feasible.resources_list[0].instance_type == 'gpu-h100-sxm_small'
    regular = requested.copy(region='west',
                             instance_type='gpu-other_small',
                             use_spot=False)
    feasible = regular.cloud._get_feasible_launchable_resources(regular)
    assert feasible.resources_list


@pytest.mark.parametrize('previous_id,new_id', [(None, 'new'), ('old', 'new'),
                                                ('old', 'skip'), ('old', None),
                                                (None, None)])
def test_resize_uses_requested_spot_policy(spot_catalog, monkeypatch,
                                           previous_id, new_id):

    def resources(policy_id):
        overrides = {}
        if policy_id:
            overrides = {
                'nebius': {
                    'spot_pricing': {
                        'fallback': 'price_taker',
                        'policies': {
                            'west': {
                                'gpu-h100-sxm': policy_id
                            }
                        }
                    }
                }
            }
        return resources_lib.Resources(cloud=clouds.Nebius(),
                                       use_spot=True,
                                       region='west',
                                       instance_type='gpu-h100-sxm_small',
                                       _cluster_config_overrides=overrides)

    launched = resources(previous_id)
    handle = mock.Mock(launched_resources=launched, launched_nodes=1)
    record = dict(handle=handle,
                  status=status_lib.ClusterStatus.UP,
                  cluster_ever_up=True,
                  config_hash=None)
    backend = cloud_vm_ray_backend.CloudVmRayBackend()
    monkeypatch.setattr(cloud_vm_ray_backend.global_user_state,
                        'get_cluster_from_name', lambda *a, **kw: record)
    monkeypatch.setattr(cloud_vm_ray_backend.global_user_state,
                        'get_cluster_yaml_str', lambda *a: None)
    monkeypatch.setattr(cloud_vm_ray_backend.backend_utils,
                        'refresh_cluster_record', lambda *a, **kw: record)
    resize = mock.Mock()
    monkeypatch.setattr(backend, 'check_resources_fit_cluster', mock.Mock())
    monkeypatch.setattr(backend, '_handle_resize_pre_provision', resize)
    workload = task.Task(num_nodes=2, resources=resources(new_id))
    expected_id = new_id or previous_id
    if expected_id in (None, 'skip'):
        with pytest.raises(exceptions.ResourcesMismatchError,
                           match='set to skip'):
            backend._check_existing_cluster(workload,
                                            None,
                                            'cluster',
                                            resize=True)
        resize.assert_not_called()
        return
    plan = backend._check_existing_cluster(workload,
                                           None,
                                           'cluster',
                                           resize=True)
    variables = plan.resources.cloud.make_deploy_resources_variables(
        plan.resources, resources_utils.ClusterName('cluster', 'cluster'),
        clouds.Region('west'), None, 2)
    assert variables['spot_pricing'] == expected_id
