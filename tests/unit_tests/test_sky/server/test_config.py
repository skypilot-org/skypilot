import base64
import contextlib
import hashlib
import json
import logging
import os
import tempfile
from unittest import mock

import jwt as pyjwt
import pytest

from sky.server import config
from sky.server import daemons
from sky.skylet import constants as skylet_constants
from sky.utils import annotations
from sky.utils import controller_utils


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=8)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=4)
def test_compute_server_config_on_minimal_deployment(cpu_count, mem_size_gb):
    # Test deployment mode
    c = config.compute_server_config(deploy=True)
    assert c.num_server_workers == 4
    assert c.long_worker_config.garanteed_parallelism == 8
    assert c.long_worker_config.burstable_parallelism == 0
    assert c.short_worker_config.garanteed_parallelism == 9
    assert c.short_worker_config.burstable_parallelism == 0
    assert c.queue_backend == config.QueueBackend.MULTIPROCESSING


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=784)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=196)
def test_compute_server_config_on_large_deployment(cpu_count, mem_size_gb):
    # Test local mode with low resources
    c = config.compute_server_config(deploy=True)
    assert c.num_server_workers == 196
    assert c.long_worker_config.garanteed_parallelism == 392
    assert c.long_worker_config.burstable_parallelism == 0
    assert c.short_worker_config.garanteed_parallelism == 2084
    assert c.short_worker_config.burstable_parallelism == 0
    assert c.queue_backend == config.QueueBackend.MULTIPROCESSING


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=16)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=4)
def test_compute_server_config(cpu_count, mem_size_gb):
    # Test deployment mode
    c = config.compute_server_config(deploy=True)
    assert c.num_server_workers == 4
    assert c.long_worker_config.garanteed_parallelism == 8
    assert c.long_worker_config.burstable_parallelism == 0
    assert c.short_worker_config.garanteed_parallelism == 36
    assert c.short_worker_config.burstable_parallelism == 0
    assert c.queue_backend == config.QueueBackend.MULTIPROCESSING

    # Test local mode with normal resources
    c = config.compute_server_config(deploy=False)
    assert c.num_server_workers == 1
    assert c.long_worker_config.garanteed_parallelism == 4
    assert c.long_worker_config.burstable_parallelism == 1024
    assert c.short_worker_config.garanteed_parallelism == 41
    assert c.short_worker_config.burstable_parallelism == 1024
    assert c.queue_backend == config.QueueBackend.LOCAL


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=1)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=1)
def test_compute_server_config_low_resources(cpu_count, mem_size_gb):
    # Test local mode with low resources
    c = config.compute_server_config(deploy=False)
    assert c.num_server_workers == 1
    assert c.long_worker_config.garanteed_parallelism == 0
    assert c.long_worker_config.burstable_parallelism == 1024
    assert c.short_worker_config.garanteed_parallelism == 0
    assert c.short_worker_config.burstable_parallelism == 1024
    assert c.queue_backend == config.QueueBackend.LOCAL

    # Test deploymen mode with low resources
    c = config.compute_server_config(deploy=True)
    assert c.num_server_workers == 1
    assert c.long_worker_config.garanteed_parallelism == 1
    assert c.long_worker_config.burstable_parallelism == 0
    assert c.short_worker_config.garanteed_parallelism == 5
    assert c.short_worker_config.burstable_parallelism == 0
    assert c.queue_backend == config.QueueBackend.MULTIPROCESSING


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
@mock.patch('sky.utils.env_options.Options.RUNNING_IN_BUILDKITE.get',
            return_value=False)
def test_compute_server_config_pool(cpu_count, mem_size_gb, buildkite_mock):
    reserved_memory_mb = float(
        controller_utils.MAXIMUM_CONTROLLER_RESERVED_MEMORY_MB)

    # Test deployment mode with reserved memory
    c = config.compute_server_config(deploy=True,
                                     reserved_memory_mb=reserved_memory_mb)
    assert c.num_server_workers == 12
    assert c.long_worker_config.garanteed_parallelism == 24
    assert c.long_worker_config.burstable_parallelism == 0
    assert c.short_worker_config.garanteed_parallelism == 114
    assert c.short_worker_config.burstable_parallelism == 0
    assert c.queue_backend == config.QueueBackend.MULTIPROCESSING

    assert controller_utils._get_number_of_services(pool=True) == 5
    assert controller_utils._get_request_parallelism(pool=True) == 40


def _memory_aware_sizing():
    """Enable SKYPILOT_MEMORY_AWARE_WORKER_SIZING."""
    from sky.utils import env_options
    return mock.patch.dict(
        os.environ,
        {env_options.Options.MEMORY_AWARE_WORKER_SIZING.env_key: 'true'})


def _permanent_worker_memory_gb(c: 'config.ServerConfig') -> float:
    """Memory the permanent processes of a ServerConfig are budgeted to use."""
    # +1 for the parent process running the main event loop.
    return (
        (c.num_server_workers + 1) * config.server_worker_mem_gb() +
        c.long_worker_config.garanteed_parallelism * config.LONG_WORKER_MEM_GB +
        c.short_worker_config.garanteed_parallelism *
        config.SHORT_WORKER_MEM_GB)


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_memory_aware_sizing_reserves_server_workers(cpu_count, mem_size_gb):
    """Server worker memory comes out of the budget before the pools."""
    with _memory_aware_sizing():
        c = config.compute_server_config(deploy=True, quiet=True)
    # 13 resident server processes at 0.4GB = 5.2GB, of which the 2GB min-avail
    # reserve already covered part, so 3.2GB comes off the top.
    assert c.num_server_workers == 12
    assert c.long_worker_config.garanteed_parallelism == 24
    assert c.short_worker_config.garanteed_parallelism == 110
    assert _permanent_worker_memory_gb(c) <= 48


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_memory_aware_sizing_consolidation_mode(cpu_count, mem_size_gb):
    """In consolidation mode the in-process controllers are reserved for."""
    with _memory_aware_sizing(), \
         mock.patch.object(controller_utils, 'is_jobs_consolidation_mode',
                           return_value=True), \
         mock.patch.object(controller_utils, '_is_consolidation_mode',
                           return_value=True), \
         mock.patch('sky.jobs.utils.is_consolidation_mode', return_value=True):
        reserved_memory_mb = (
            controller_utils.compute_memory_reserved_for_controllers(
                reserve_extra_for_pool=True))
        c = config.compute_server_config(deploy=True,
                                         quiet=True,
                                         reserved_memory_mb=reserved_memory_mb)

    # 2GB of headroom, doubled for the pool controller, plus 30% of the rest.
    assert reserved_memory_mb == pytest.approx(4096 + 0.3 * (48 * 1024 - 4096))
    assert c.num_server_workers == 12
    assert c.long_worker_config.garanteed_parallelism == 24
    assert c.short_worker_config.garanteed_parallelism == 53
    committed_gb = _permanent_worker_memory_gb(c) + reserved_memory_mb / 1024
    assert committed_gb <= 48


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_memory_aware_sizing_off_by_default(cpu_count, mem_size_gb):
    """Without the env var, consolidation mode reserves nothing."""
    with mock.patch.object(controller_utils, 'is_jobs_consolidation_mode',
                           return_value=True), \
         mock.patch.object(controller_utils, '_is_consolidation_mode',
                           return_value=True):
        assert controller_utils.compute_memory_reserved_for_controllers(
            reserve_extra_for_pool=True) == 0.0


@pytest.mark.parametrize('gate_on', [False, True])
@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_controller_process_reserves_flat_headroom(cpu_count, mem_size_gb,
                                                   gate_on):
    """A local API server under a controller process keeps the flat headroom.

    _get_parallelism() sizes that machine assuming only the headroom was
    withheld, so the gate must not switch it to the scaling reservation.
    """
    env = {skylet_constants.OVERRIDE_CONSOLIDATION_MODE: 'true'}
    if gate_on:
        from sky.utils import env_options
        env[env_options.Options.MEMORY_AWARE_WORKER_SIZING.env_key] = 'true'
    with mock.patch.dict(os.environ, env):
        reserved = controller_utils.compute_memory_reserved_for_controllers(
            reserve_extra_for_pool=True)
    assert reserved == float(
        controller_utils.MAXIMUM_CONTROLLER_RESERVED_MEMORY_MB) * (
            1 + controller_utils.POOL_JOBS_RESOURCES_RATIO)


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_no_controller_reservation_outside_consolidation(
        cpu_count, mem_size_gb):
    """Outside consolidation mode the controllers cost the API server nothing."""
    with _memory_aware_sizing(), \
         mock.patch.object(controller_utils, 'is_jobs_consolidation_mode',
                           return_value=False), \
         mock.patch.object(controller_utils, '_is_consolidation_mode',
                           return_value=False):
        assert controller_utils.compute_memory_reserved_for_controllers(
            reserve_extra_for_pool=True) == 0.0


# Shapes big enough that the _MIN_LONG_WORKERS / _get_min_short_workers
# responsiveness floors do not override the memory budget.
@pytest.mark.parametrize('cpu_count,mem_size_gb', [(4, 8), (4, 16), (8, 32),
                                                   (12, 48), (24, 96),
                                                   (64, 128), (196, 784)])
def test_permanent_processes_fit_in_memory(cpu_count, mem_size_gb):
    """Server workers plus both executor pools must fit in the server memory."""
    with _memory_aware_sizing(), \
         mock.patch('sky.utils.common_utils.get_cpu_count',
                    return_value=cpu_count), \
         mock.patch('sky.utils.common_utils.get_mem_size_gb',
                    return_value=mem_size_gb), \
         mock.patch('sky.jobs.utils.is_consolidation_mode', return_value=False):
        c = config.compute_server_config(deploy=True, quiet=True)
    assert _permanent_worker_memory_gb(c) <= mem_size_gb


def _explicit_counts(**counts):
    """Set the explicit worker/controller count env vars."""
    names = {
        'long': skylet_constants.ENV_VAR_SERVER_LONG_WORKERS,
        'short': skylet_constants.ENV_VAR_SERVER_SHORT_WORKERS,
        'controllers': skylet_constants.ENV_VAR_SERVER_JOBS_CONTROLLERS,
    }
    return mock.patch.dict(os.environ,
                           {names[k]: str(v) for k, v in counts.items()})


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_explicit_worker_counts_override_derived(cpu_count, mem_size_gb):
    """Explicit counts replace the derived ones in both deployment modes."""
    with _explicit_counts(long=10, short=40):
        deployed = config.compute_server_config(deploy=True, quiet=True)
        local = config.compute_server_config(deploy=False, quiet=True)
    assert deployed.long_worker_config.garanteed_parallelism == 10
    assert deployed.short_worker_config.garanteed_parallelism == 40
    # Local mode caps derived long workers at _MAX_LONG_WORKERS_LOCAL; an
    # explicit count is not capped.
    assert local.long_worker_config.garanteed_parallelism == 10
    assert local.short_worker_config.garanteed_parallelism == 40
    assert local.long_worker_config.burstable_parallelism == 1024


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_explicit_long_workers_feed_short_derivation(cpu_count, mem_size_gb):
    """Pinning only the long pool re-derives the short pool from the rest."""
    derived = config.compute_server_config(deploy=True, quiet=True)
    with _explicit_counts(long=4):
        c = config.compute_server_config(deploy=True, quiet=True)
    assert c.long_worker_config.garanteed_parallelism == 4
    assert (c.short_worker_config.garanteed_parallelism ==
            config._max_short_worker_parallism(48, 4))
    assert (c.short_worker_config.garanteed_parallelism >
            derived.short_worker_config.garanteed_parallelism)


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=1)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=1)
def test_explicit_worker_counts_survive_low_resource_mode(
        cpu_count, mem_size_gb):
    """Low-resource local mode zeroes only the pools that were not pinned."""
    with _explicit_counts(long=2):
        c = config.compute_server_config(deploy=False, quiet=True)
    assert c.long_worker_config.garanteed_parallelism == 2
    assert c.short_worker_config.garanteed_parallelism == 0


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_blank_explicit_worker_count_is_unset(cpu_count, mem_size_gb):
    derived = config.compute_server_config(deploy=True, quiet=True)
    with _explicit_counts(long='  ', short=''):
        c = config.compute_server_config(deploy=True, quiet=True)
    assert c.long_worker_config.garanteed_parallelism == (
        derived.long_worker_config.garanteed_parallelism)
    assert c.short_worker_config.garanteed_parallelism == (
        derived.short_worker_config.garanteed_parallelism)


@pytest.mark.parametrize('value,message', [
    ('abc', 'not an integer'),
    ('1.5', 'not an integer'),
    ('0', 'at least 1'),
    ('-3', 'at least 1'),
])
def test_invalid_explicit_long_workers_rejected(value, message):
    with _explicit_counts(long=value), pytest.raises(ValueError, match=message):
        config.compute_server_config(deploy=True, quiet=True)


def test_explicit_short_workers_below_daemon_floor_rejected_at_startup():
    """The short pool may not be pinned below the internal daemons' need."""
    floor = config._min_pinned_short_workers()
    with _explicit_counts(short=floor - 1), pytest.raises(ValueError,
                                                          match='at least'):
        config.validate_explicit_worker_counts()
    with _explicit_counts(short=floor):
        config.validate_explicit_worker_counts()
        c = config.compute_server_config(deploy=True, quiet=True)
    assert c.short_worker_config.garanteed_parallelism == floor


def test_pinned_short_floor_counts_disabled_daemons():
    """A daemon disabled at startup can be enabled later by live config."""
    all_daemons = config._min_pinned_short_workers()
    with mock.patch.object(config,
                           '_get_min_short_workers',
                           return_value=all_daemons - 1), \
         _explicit_counts(short=all_daemons - 1), \
         pytest.raises(ValueError, match='at least'):
        config.validate_explicit_worker_counts()


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_daemons_enabled_after_startup_leave_an_idle_short_worker(
        cpu_count, mem_size_gb):
    """Live config enables every daemon after startup on a pinned pool."""
    pinned = config._min_pinned_short_workers()
    with mock.patch.object(controller_utils, 'is_jobs_consolidation_mode',
                           return_value=True), \
         mock.patch.object(controller_utils, '_is_consolidation_mode',
                           return_value=True), \
         mock.patch('sky.jobs.utils.is_consolidation_mode', return_value=True), \
         _explicit_counts(short=pinned):
        config.validate_explicit_worker_counts()
        with mock.patch.object(config,
                               '_get_min_short_workers',
                               return_value=config._MIN_IDLE_SHORT_WORKERS +
                               len(daemons.INTERNAL_REQUEST_DAEMONS)):
            # The derived controller count re-runs compute_server_config().
            annotations.clear_request_level_cache()
            c = config.compute_server_config(deploy=True, quiet=True)
            controllers = controller_utils.get_number_of_jobs_controllers()
    annotations.clear_request_level_cache()
    short = c.short_worker_config.garanteed_parallelism
    assert short == pinned
    assert short - len(daemons.INTERNAL_REQUEST_DAEMONS) >= 1
    assert controllers >= 1


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_short_floor_computed_only_when_needed(cpu_count, mem_size_gb):
    """The floor walks the daemon skip checks, some of which log."""
    with mock.patch.object(config,
                           '_get_min_short_workers',
                           wraps=config._get_min_short_workers) as floor:
        config.validate_explicit_worker_counts()
        assert floor.call_count == 0
        config.compute_server_config(deploy=True, quiet=True)
        assert floor.call_count == 1
        with _explicit_counts(short=40):
            config.validate_explicit_worker_counts()
            config.compute_server_config(deploy=True, quiet=True)
        assert floor.call_count == 1


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_explicit_jobs_controllers_override(cpu_count, mem_size_gb):
    with _explicit_counts(controllers=5):
        assert controller_utils.get_number_of_jobs_controllers() == 5
    for bad in ('0', str(controller_utils.MAX_CONTROLLERS + 1), 'many'):
        with _explicit_counts(controllers=bad), pytest.raises(ValueError):
            controller_utils.get_number_of_jobs_controllers()
    with _explicit_counts(controllers=controller_utils.MAX_CONTROLLERS):
        assert (controller_utils.get_number_of_jobs_controllers() ==
                controller_utils.MAX_CONTROLLERS)


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_explicit_worker_counts_flow_into_controller_budget(
        cpu_count, mem_size_gb):
    """Smaller pinned pools leave the derived controller count more memory."""
    with _memory_aware_sizing(), \
         mock.patch.object(controller_utils, 'is_jobs_consolidation_mode',
                           return_value=True), \
         mock.patch.object(controller_utils, '_is_consolidation_mode',
                           return_value=True), \
         mock.patch('sky.jobs.utils.is_consolidation_mode', return_value=True):
        # _get_parallelism is request-cached; each count needs a fresh read.
        annotations.clear_request_level_cache()
        derived = controller_utils.get_number_of_jobs_controllers()
        with _explicit_counts(long=8, short=20):
            annotations.clear_request_level_cache()
            pinned = controller_utils.get_number_of_jobs_controllers()
    annotations.clear_request_level_cache()
    # 48 GB: derived pools (24 long, 53 short) leave room for 17 controllers;
    # pinned pools (8 long, 20 short) leave room for 37.
    assert (derived, pinned) == (17, 37)


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=16)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=4)
def test_worker_mem_estimates_resize_derived_pools(cpu_count, mem_size_gb):
    # 16 GB less the 2 GB reserve leaves 14 GB. Long at 2 GB: 14 * 0.6 / 2 = 4
    # long; short at 0.5 GB: (14 - 4 * 2) / 0.5 = 12.
    with mock.patch.dict(
            os.environ, {
                skylet_constants.ENV_VAR_SERVER_LONG_WORKER_MEM_GB: '2',
                skylet_constants.ENV_VAR_SERVER_SHORT_WORKER_MEM_GB: '0.5',
            }):
        c = config.compute_server_config(deploy=True, quiet=True)
    assert c.long_worker_config.garanteed_parallelism == 4
    assert c.short_worker_config.garanteed_parallelism == 12


@pytest.mark.parametrize('env_var', [
    skylet_constants.ENV_VAR_SERVER_LONG_WORKER_MEM_GB,
    skylet_constants.ENV_VAR_SERVER_SHORT_WORKER_MEM_GB,
    skylet_constants.ENV_VAR_SERVER_HEAVY_WORKER_MEM_GB,
])
def test_invalid_worker_mem_estimate_rejected(env_var):
    with mock.patch.dict(os.environ, {env_var: '0'}):
        with pytest.raises(ValueError, match=env_var):
            config._max_short_worker_parallism(16, 4, 1)
        # Rejected at startup even when the pools are pinned and never read it.
        with _explicit_counts(long=2, short=config._min_pinned_short_workers()):
            with pytest.raises(ValueError, match=env_var):
                config.validate_explicit_worker_counts()


def _size_pools(mem_gb, cpus, deploy=True, quiet=True, check=True, **env):
    """Sizes the pools of a pod with ``mem_gb`` GB and ``cpus`` CPUs."""
    with mock.patch('sky.utils.common_utils.get_mem_size_gb',
                    return_value=mem_gb), \
         mock.patch('sky.utils.common_utils.get_cpu_count',
                    return_value=cpus), \
         mock.patch.dict(os.environ, {
             f'SKYPILOT_SERVER_{k.upper()}': str(v) for k, v in env.items()
         }):
        c = config.compute_server_config(deploy=deploy,
                                         quiet=quiet,
                                         check_min_pools_fit=check)
    return c.long_worker_config.garanteed_parallelism


# (pod GB, CPUs, env, long workers given the short pool's minimum `floor`).
@pytest.mark.parametrize('mem_gb,cpus,env,expected_long', [
    (16, 4, {}, lambda floor: 8),
    (8, 2, {
        'short_worker_mem_gb': 1
    }, lambda floor: int((6 - floor) / 0.4)),
    (8, 2, {
        'heavy_workers': 2
    }, lambda floor: int((2 - floor * 0.3) / 0.4)),
    (8, 2, {
        'long_workers': 2,
        'short_worker_mem_gb': 1
    }, lambda floor: 2),
    (4, 2, {}, lambda floor: 1),
])
def test_long_pool_leaves_room_for_minimum_pools(mem_gb, cpus, env,
                                                 expected_long):
    floor = config._get_min_short_workers()
    assert _size_pools(mem_gb, cpus, **env) == expected_long(floor)


@pytest.mark.parametrize('env', [
    {
        'short_worker_mem_gb': 4
    },
    {
        'long_worker_mem_gb': 13
    },
    {
        'heavy_worker_mem_gb': 8,
        'heavy_workers': 2
    },
    {
        'long_workers': 2,
        'short_worker_mem_gb': 4
    },
])
def test_overridden_estimates_that_do_not_fit_are_refused(env):
    with pytest.raises(ValueError, match='GB more memory'):
        _size_pools(16, 4, **env)


def test_minimum_pools_that_fit_exactly_are_accepted():
    # 0.4 + 5 * 1.12 is 6.000000000000001 in floating point.
    with mock.patch.object(config, '_get_min_short_workers', return_value=5):
        assert _size_pools(8, 2, short_worker_mem_gb=1.12) == 1


def test_pinned_long_pool_counted_in_fit_check():
    """Eight pinned long workers fit with the built-in short estimate only."""
    assert _size_pools(8, 2, long_workers=8) == 8
    with pytest.raises(ValueError, match='^8 long'):
        _size_pools(8, 2, long_workers=8, short_worker_mem_gb=0.7)


def test_heavy_estimate_ignored_without_heavy_workers():
    """With no heavy workers, the heavy estimate does not turn a warning into a
    refusal."""
    assert _size_pools(3.8, 1, heavy_worker_mem_gb=3) == 1


def test_minimum_pools_checked_only_at_startup():
    """Other callers, such as the jobs scheduler, size pools without raising."""
    assert _size_pools(16, 4, check=False, short_worker_mem_gb=4) == 1


def test_minimum_pools_not_refused_without_overridden_estimates():
    with mock.patch.object(config.logger, 'warning') as warning:
        assert _size_pools(4, 1, heavy_workers=2, quiet=False) == 1
    assert 'GB more memory' in warning.call_args[0][0]


def test_pinned_short_pool_or_local_server_not_rebudgeted_or_refused():
    pinned = config._min_pinned_short_workers()
    assert _size_pools(16, 4, short_workers=pinned, short_worker_mem_gb=4) == 8
    # 2 GB usable gives 2 long workers, though only 1 fits beside the minimum.
    assert _size_pools(4, 2, deploy=False) == 2
    assert _size_pools(16, 4, deploy=False, short_worker_mem_gb=4) == 4


def test_parallel_size_long():
    # Test with insufficient memory
    cpu_count = 4
    mem_size_gb = 2
    expected = 1
    assert config._max_long_worker_parallism(cpu_count, mem_size_gb) == expected

    # Test with sufficient memory
    cpu_count = 4
    mem_size_gb = 12.5
    expected = 8
    assert config._max_long_worker_parallism(cpu_count, mem_size_gb) == expected

    # Test with limited memory
    cpu_count = 4
    mem_size_gb = 2.7
    expected = 1
    assert config._max_long_worker_parallism(cpu_count, mem_size_gb) == expected


def test_parallel_size_short():
    # Test with insufficient memory
    blocking_size = 1
    mem_size_gb = 2
    expected = 5
    assert config._max_short_worker_parallism(mem_size_gb,
                                              blocking_size) == expected

    # Test with sufficient memory
    blocking_size = 8
    mem_size_gb = 12.5
    expected = 24
    assert config._max_short_worker_parallism(mem_size_gb,
                                              blocking_size) == expected

    # Test with limited memory
    blocking_size = 1
    mem_size_gb = 3
    expected = 5
    assert config._max_short_worker_parallism(mem_size_gb,
                                              blocking_size) == expected


class TestExternalProxyConfig:
    """Test cases for ExternalProxyConfig dataclass."""

    def test_default_values(self):
        """Test default configuration values."""
        proxy_config = config.ExternalProxyConfig()
        assert proxy_config.enabled is False
        assert proxy_config.header_name == 'X-Auth-Request-Email'
        assert proxy_config.header_format == 'plaintext'
        assert proxy_config.jwt_identity_claim == 'sub'
        assert proxy_config.groups_header_name is None

    def test_custom_values(self):
        """Test custom configuration values."""
        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='x-amzn-oidc-data',
            header_format='jwt',
            jwt_identity_claim='email',
        )
        assert proxy_config.enabled is True
        assert proxy_config.header_name == 'x-amzn-oidc-data'
        assert proxy_config.header_format == 'jwt'
        assert proxy_config.jwt_identity_claim == 'email'


class TestLoadServerConfig:
    """Test cases for load_server_config function."""

    def test_load_empty_config(self):
        """Test loading when no config file exists."""
        with mock.patch.object(config, 'SERVER_CONFIG_PATH',
                               '/nonexistent/path'):
            server_config = config.load_server_config()

        assert server_config == {}

    def test_load_config_from_file(self):
        """Test loading configuration from file."""
        yaml_content = """
auth:
  external_proxy:
    enabled: true
    header_name: x-custom
    groups_header_name: X-Auth-Request-Groups
"""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml',
                                         delete=False) as f:
            f.write(yaml_content)
            f.flush()
            temp_path = f.name

        try:
            with mock.patch.object(config, 'SERVER_CONFIG_PATH', temp_path):
                server_config = config.load_server_config()

            assert server_config.get_nested(
                ('auth', 'external_proxy', 'enabled'), False) is True
            assert server_config.get_nested(
                ('auth', 'external_proxy', 'header_name'), None) == 'x-custom'
            assert server_config.get_nested(
                ('auth', 'external_proxy', 'groups_header_name'),
                None) == 'X-Auth-Request-Groups'
        finally:
            os.unlink(temp_path)


def _mock_server_config(config_dict):
    """Helper to create a mock for load_server_config."""
    from sky.utils import config_utils
    return config_utils.Config.from_dict(
        config_dict) if config_dict else config_utils.Config()


class TestLoadExternalProxyConfig:
    """Test cases for load_external_proxy_config function.

    These tests mock load_server_config directly to avoid race conditions
    in parallel test execution. Environment variables are mocked without
    clear=True to avoid affecting other parallel tests.
    """

    def setup_method(self):
        """Clear the lru_cache before each test."""
        config.load_external_proxy_config.cache_clear()

    def teardown_method(self):
        """Clear the lru_cache after each test."""
        config.load_external_proxy_config.cache_clear()

    def test_load_from_server_yaml(self):
        """Test loading configuration from server.yaml file."""
        mock_config = _mock_server_config({
            'auth': {
                'external_proxy': {
                    'enabled': True,
                    'header_name': 'x-amzn-oidc-data',
                    'header_format': 'jwt',
                    'jwt_identity_claim': 'email',
                    'groups_header_name': 'x-auth-request-groups',
                }
            }
        })
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        assert proxy_config.enabled is True
        assert proxy_config.header_name == 'x-amzn-oidc-data'
        assert proxy_config.header_format == 'jwt'
        assert proxy_config.jwt_identity_claim == 'email'
        assert proxy_config.groups_header_name == 'x-auth-request-groups'

    def test_load_from_server_yaml_disabled(self):
        """Test loading disabled configuration from server.yaml."""
        mock_config = _mock_server_config(
            {'auth': {
                'external_proxy': {
                    'enabled': False,
                }
            }})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        assert proxy_config.enabled is False

    def test_default_enabled_when_no_config_and_no_builtin_auth(self):
        """Test that external proxy is enabled by default for backward compat.

        When no config file exists and no built-in auth is enabled, external
        proxy auth should be enabled to support legacy ingress oauth2-proxy.
        """
        mock_config = _mock_server_config({})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Enabled by default for backward compatibility
        assert proxy_config.enabled is True

    def test_default_disabled_when_basic_auth_enabled(self):
        """Test that external proxy is disabled when basic auth is enabled."""
        mock_config = _mock_server_config({})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': 'true',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Disabled because built-in basic auth is enabled
        assert proxy_config.enabled is False

    def test_default_disabled_when_oauth2_proxy_on_server_enabled(self):
        """Test that external proxy is disabled when oauth2-proxy on server."""
        mock_config = _mock_server_config({})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': 'true',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Disabled because oauth2-proxy on API server is enabled
        assert proxy_config.enabled is False

    def test_explicit_enabled_overrides_builtin_auth_check(self):
        """Test that explicit enabled=true overrides built-in auth check."""
        mock_config = _mock_server_config(
            {'auth': {
                'external_proxy': {
                    'enabled': True,
                }
            }})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            # Even with basic auth enabled, explicit config takes precedence
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': 'true',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        assert proxy_config.enabled is True

    def test_explicit_disabled_when_no_builtin_auth(self):
        """Test that explicit enabled=false is respected."""
        mock_config = _mock_server_config(
            {'auth': {
                'external_proxy': {
                    'enabled': False,
                }
            }})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Explicit false is respected even without built-in auth
        assert proxy_config.enabled is False

    def test_legacy_env_var_overrides_header_name(self):
        """Test that legacy env var overrides header_name from config."""
        mock_config = _mock_server_config({
            'auth': {
                'external_proxy': {
                    'enabled': True,
                    'header_name': 'x-from-yaml',
                    'header_format': 'plaintext',
                }
            }
        })
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': 'X-From-Env',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Legacy env var should override header_name
        assert proxy_config.header_name == 'X-From-Env'

    def test_legacy_env_var_with_jwt_format_raises_error(self):
        """Test that legacy env var with JWT format raises ValueError."""
        mock_config = _mock_server_config({
            'auth': {
                'external_proxy': {
                    'enabled': True,
                    'header_name': 'x-amzn-oidc-data',
                    'header_format': 'jwt',
                }
            }
        })
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': 'X-From-Env',
                    }):
                with pytest.raises(ValueError) as exc_info:
                    config.load_external_proxy_config()

        assert 'header_format is "jwt"' in str(exc_info.value)
        assert 'SKYPILOT_AUTH_USER_HEADER' in str(exc_info.value)

    def test_empty_server_yaml_defaults_to_enabled(self):
        """Test that empty server.yaml defaults to enabled for backward compat.

        When server.yaml exists but doesn't set enabled, and no built-in auth
        is active, external proxy should be enabled for backward compatibility
        with legacy ingress oauth2-proxy setups.
        """
        mock_config = _mock_server_config({})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Enabled by default for backward compatibility
        assert proxy_config.enabled is True

    def test_empty_server_yaml_disabled_when_basic_auth(self):
        """Test that empty server.yaml with basic auth returns disabled.

        When server.yaml exists but doesn't set enabled, and built-in basic
        auth is active, external proxy should be disabled.
        """
        mock_config = _mock_server_config({})
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': 'true',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Disabled because built-in basic auth is enabled
        assert proxy_config.enabled is False

    def test_partial_server_yaml_uses_defaults_for_missing(self):
        """Test that partial config uses defaults for missing fields."""
        mock_config = _mock_server_config({
            'auth': {
                'external_proxy': {
                    'enabled': True,
                    'header_name': 'x-custom-header',
                }
            }
        })
        with mock.patch('sky.server.config.load_server_config',
                        return_value=mock_config):
            with mock.patch.dict(
                    os.environ, {
                        'ENABLE_BASIC_AUTH': '',
                        'SKYPILOT_AUTH_OAUTH2_PROXY_ENABLED': '',
                        'SKYPILOT_AUTH_USER_HEADER': '',
                    }):
                proxy_config = config.load_external_proxy_config()

        # Custom value from yaml
        assert proxy_config.header_name == 'x-custom-header'
        assert proxy_config.enabled is True
        # Defaults for missing fields
        assert proxy_config.header_format == 'plaintext'
        assert proxy_config.jwt_identity_claim == 'sub'


def _alb_style_token(claims: dict, padded: bool) -> str:
    """Build a JWT shaped like the AWS ALB ``x-amzn-oidc-data`` header.

    The signature is never verified on this path, so a fixed 64-byte value
    stands in for the ES256 ``r || s`` signature. 64 is not a multiple of 3,
    so that segment always ends in ``==`` when padded, which is what makes
    real ALB tokens fail strict compact-JWS decoding.
    """
    header = {
        'typ': 'JWT',
        'alg': 'ES256',
        'kid': '11111111-2222-3333-4444-555555555555',
        'iss': 'https://cognito-idp.us-east-1.amazonaws.com/us-east-1_x',
    }
    segments = [
        json.dumps(header, separators=(',', ':')).encode(),
        json.dumps(claims, separators=(',', ':')).encode(),
        b'\x01' * 64,
    ]
    encoded = [base64.urlsafe_b64encode(seg).decode() for seg in segments]
    if not padded:
        encoded = [seg.rstrip('=') for seg in encoded]
    return '.'.join(encoded)


@contextlib.contextmanager
def _capture_sky_logs(caplog, name: str, level: int):
    """Capture records from the non-propagating ``sky`` logger ``name``.

    ``sky_logging`` sets ``propagate = False`` on the ``sky`` logger, so the
    caplog handler on the root logger never sees these records on pytest
    < 9.1 (the version Python 3.9 resolves). Attach the handler to the
    emitting logger itself, as tests/unit_tests/test_sky/server/
    test_ssh_proxy_ws.py does.
    """
    emitter = logging.getLogger(name)
    with caplog.at_level(level, logger=name):
        emitter.addHandler(caplog.handler)
        try:
            yield caplog
        finally:
            emitter.removeHandler(caplog.handler)


class TestExtractIdentityFromJwt:
    """Test cases for JWT identity extraction in server.py."""

    def test_extract_email_from_valid_jwt(self):
        """Test extracting email claim from a valid JWT."""
        from sky.server.server import _extract_identity_from_jwt

        # Create a test JWT
        payload = {'email': 'test@example.com', 'sub': '12345'}
        token = pyjwt.encode(payload, 'secret', algorithm='HS256')

        result = _extract_identity_from_jwt(token, 'email')
        assert result == ('test@example.com', None)

    def test_extract_sub_from_valid_jwt(self):
        """Test extracting sub claim from a valid JWT."""
        from sky.server.server import _extract_identity_from_jwt

        payload = {'email': 'test@example.com', 'sub': '12345'}
        token = pyjwt.encode(payload, 'secret', algorithm='HS256')

        result = _extract_identity_from_jwt(token, 'sub')
        assert result == ('12345', None)

    def test_extract_missing_claim_returns_none(self):
        """A missing claim gives no identity, with the claim-missing reason."""
        from sky.server.server import _extract_identity_from_jwt

        payload = {'sub': '12345'}
        token = pyjwt.encode(payload, 'secret', algorithm='HS256')

        result = _extract_identity_from_jwt(token, 'email')
        assert result == (None, 'jwt_claim_missing')

    def test_invalid_jwt_returns_none(self):
        """Test that an invalid JWT returns None."""
        from sky.server.server import _extract_identity_from_jwt

        result = _extract_identity_from_jwt('not-a-valid-jwt', 'email')
        assert result == (None, 'jwt_decode_error')

    def test_empty_jwt_returns_none(self):
        """Test that an empty JWT returns None."""
        from sky.server.server import _extract_identity_from_jwt

        result = _extract_identity_from_jwt('', 'email')
        assert result == (None, 'jwt_decode_error')

    def test_padded_alb_style_jwt(self):
        """Segments padded with '=' (as the AWS ALB emits) still decode.

        PyJWT >= 2.14 rejects padded segments; the server strips the padding
        before decoding because this path never verifies the signature.
        """
        from sky.server.server import _extract_identity_from_jwt

        token = _alb_style_token({
            'sub': '12345',
            'email': 'test@example.com'
        },
                                 padded=True)
        # The fixture must carry the shape that trips strict decoders.
        assert token.rsplit('.', maxsplit=1)[-1].endswith('==')

        assert _extract_identity_from_jwt(token,
                                          'email') == ('test@example.com', None)
        assert _extract_identity_from_jwt(token, 'sub') == ('12345', None)

    def test_strip_jwt_padding_keeps_compact_tokens(self):
        """Stripping is a no-op on compact tokens and maps padded to compact."""
        from sky.server.server import _strip_jwt_padding

        compact = _alb_style_token({'email': 'test@example.com'}, padded=False)
        padded = _alb_style_token({'email': 'test@example.com'}, padded=True)
        assert _strip_jwt_padding(compact) == compact
        assert _strip_jwt_padding(padded) == compact

    def test_undecodable_jwt_logs_warning(self, caplog):
        """A header the server cannot decode is reported at WARNING."""
        from sky.server import server

        with _capture_sky_logs(caplog, server.logger.name, logging.WARNING):
            assert server._extract_identity_from_jwt(  # pylint: disable=protected-access
                'not-a-valid-jwt', 'email') == (None, 'jwt_decode_error')
        assert any('Failed to decode JWT from header' in record.getMessage()
                   for record in caplog.records)


class TestExtractUserFromHeader:
    """Test cases for user extraction from headers."""

    def test_extract_from_plaintext_header(self):
        """Test extracting user from plaintext header."""
        from sky.server.server import _extract_user_from_header

        request = mock.MagicMock()
        request.headers = {'X-Auth-Request-Email': 'user@example.com'}

        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='X-Auth-Request-Email',
            header_format='plaintext',
        )

        user = _extract_user_from_header(request, proxy_config)

        assert user is not None
        assert user.name == 'user@example.com'
        assert user.id is not None

    def test_extract_groups_only_from_configured_header(self):
        """Groups are only trusted when the proxy config names their header."""
        from sky.server.server import _extract_user_from_header

        request = mock.MagicMock()
        request.headers = {
            'X-Auth-Request-Email': 'user@example.com',
            'X-Auth-Request-Groups': 'vision, mlops',
        }
        request.scope = {
            'headers': [(b'x-auth-request-groups', b'vision, mlops')]
        }
        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='X-Auth-Request-Email',
            header_format='plaintext',
        )

        user = _extract_user_from_header(request, proxy_config)
        assert user is not None
        assert user.groups is None

        proxy_config.groups_header_name = 'X-Auth-Request-Groups'
        user = _extract_user_from_header(request, proxy_config)
        assert user is not None
        assert user.groups == ['vision', 'mlops']

    def test_extracts_utf8_groups_from_raw_header(self):
        from sky.server.server import _extract_user_from_header

        request = mock.MagicMock()
        request.headers = {'X-Auth-Request-Email': 'user@example.com'}
        request.scope = {
            'headers': [(b'x-auth-request-groups', 'Équipe'.encode('utf-8'))]
        }
        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='X-Auth-Request-Email',
            header_format='plaintext',
            groups_header_name='X-Auth-Request-Groups')

        user = _extract_user_from_header(request, proxy_config)

        assert user is not None
        assert user.groups == ['Équipe']

    def test_extract_from_jwt_header(self):
        """Test extracting user from JWT header."""
        from sky.server.server import _extract_user_from_header

        payload = {'email': 'jwt-user@example.com'}
        token = pyjwt.encode(payload, 'secret', algorithm='HS256')

        request = mock.MagicMock()
        request.headers = {'x-amzn-oidc-data': token}

        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='x-amzn-oidc-data',
            header_format='jwt',
            jwt_identity_claim='email',
        )

        user = _extract_user_from_header(request, proxy_config)

        assert user is not None
        assert user.name == 'jwt-user@example.com'

    def test_missing_header_returns_none(self):
        """Test that missing header returns None."""
        from sky.server.server import _extract_user_from_header

        request = mock.MagicMock()
        request.headers = {}

        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='X-Auth-Request-Email',
            header_format='plaintext',
        )

        user = _extract_user_from_header(request, proxy_config)

        assert user is None

    def test_invalid_jwt_in_header_returns_none(self):
        """Test that invalid JWT in header returns None."""
        from sky.server.server import _extract_user_from_header

        request = mock.MagicMock()
        request.headers = {'x-amzn-oidc-data': 'not-a-jwt'}

        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='x-amzn-oidc-data',
            header_format='jwt',
            jwt_identity_claim='email',
        )

        user = _extract_user_from_header(request, proxy_config)

        assert user is None

    def test_jwt_with_missing_claim_returns_none(self):
        """Test that JWT with missing claim returns None."""
        from sky.server.server import _extract_user_from_header

        payload = {'sub': '12345'}  # No email claim
        token = pyjwt.encode(payload, 'secret', algorithm='HS256')

        request = mock.MagicMock()
        request.headers = {'x-amzn-oidc-data': token}

        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='x-amzn-oidc-data',
            header_format='jwt',
            jwt_identity_claim='email',
        )

        user = _extract_user_from_header(request, proxy_config)

        assert user is None

    def test_extract_from_padded_jwt_header(self):
        """A padded ALB-style JWT header mints the same user as a compact."""
        from sky.server.server import _extract_user_from_header

        request = mock.MagicMock()
        request.headers = {
            'x-amzn-oidc-data': _alb_style_token(
                {'email': 'jwt-user@example.com'}, padded=True)
        }
        proxy_config = config.ExternalProxyConfig(
            enabled=True,
            header_name='x-amzn-oidc-data',
            header_format='jwt',
            jwt_identity_claim='email',
        )

        user = _extract_user_from_header(request, proxy_config)

        assert user is not None
        assert user.name == 'jwt-user@example.com'
        assert user.id == hashlib.md5(b'jwt-user@example.com').hexdigest()[:8]


@mock.patch('sky.utils.common_utils.get_mem_size_gb', return_value=48)
@mock.patch('sky.utils.common_utils.get_cpu_count', return_value=12)
def test_memory_aware_sizing_uses_server_worker_mem_override(
        cpu_count, mem_size_gb):
    """A larger server worker estimate leaves less memory for short workers."""
    with _memory_aware_sizing(), mock.patch.dict(
            os.environ,
        {skylet_constants.ENV_VAR_SERVER_UVICORN_WORKER_MEM_GB: '0.7'}):
        c = config.compute_server_config(deploy=True, quiet=True)
        committed_gb = _permanent_worker_memory_gb(c)
    # 13 resident server processes at 0.7GB = 9.1GB, less the 2GB min-avail
    # reserve, comes off the top.
    assert c.long_worker_config.garanteed_parallelism == 24
    assert c.short_worker_config.garanteed_parallelism == 97
    assert committed_gb <= 48


@pytest.mark.parametrize('raw', ['abc', '0', '-1', 'nan', 'inf'])
def test_server_worker_mem_override_rejects_invalid(raw):
    with mock.patch.dict(
            os.environ,
        {skylet_constants.ENV_VAR_SERVER_UVICORN_WORKER_MEM_GB: raw}):
        with pytest.raises(ValueError, match='UVICORN_WORKER_MEM_GB'):
            config.server_worker_mem_gb()
