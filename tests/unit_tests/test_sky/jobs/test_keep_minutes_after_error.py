"""Unit tests for job.keep_minutes_after_error of managed jobs.

The task YAML's ``job:`` block can set ``keep_minutes_after_error`` to keep
a failed job's cluster alive for that many minutes (for SSH debugging)
before the controller terminates it. These tests cover the config path
(schema, validation, YAML round trip), the controller's wait, and the
client refusing to submit it to an older API server.
"""
import asyncio

import pytest

from sky import dag as dag_lib
from sky import exceptions
from sky import task as task_lib
from sky.jobs import controller as controller_module
from sky.jobs import recovery_strategy
from sky.jobs.client import sdk as jobs_sdk
from sky.server import constants as server_constants
from sky.utils import dag_utils

_FIELD = 'keep_minutes_after_error'


def test_job_block_yaml_round_trip():
    task = task_lib.Task.from_yaml_config({
        'run': 'echo hi',
        'job': {
            _FIELD: 60
        },
    })
    task.validate()
    config = task.to_yaml_config()
    assert config['job'] == {_FIELD: 60}
    assert task_lib.Task.from_yaml_config(config).job == {_FIELD: 60}
    # Set through the Python SDK.
    sdk_task = task_lib.Task(run='echo hi', job={_FIELD: 30})
    sdk_task.validate()
    assert task_lib.Task.from_yaml_config(sdk_task.to_yaml_config()).job == {
        _FIELD: 30
    }


def test_unset_and_zero_are_allowed():
    task_lib.Task(run='echo hi').validate()
    task_lib.Task(run='echo hi', job={_FIELD: 0}).validate()


@pytest.mark.parametrize('value', [-1, 1.5, '60', True])
def test_invalid_values_rejected(value):
    task = task_lib.Task(run='echo hi', job={_FIELD: value})
    with pytest.raises(ValueError):
        task.validate()
    with pytest.raises(ValueError):
        task_lib.Task.from_yaml_config({
            'run': 'echo hi',
            'job': {
                _FIELD: value
            },
        })


def test_survives_dag_yaml_round_trip():
    dag = dag_utils.load_chain_dag_from_yaml_str(
        'name: train\n'
        'job:\n'
        '  keep_minutes_after_error: 45\n'
        'run: echo hi\n')
    assert dag.tasks[0].job == {_FIELD: 45}
    loaded = dag_utils.load_chain_dag_from_yaml_str(
        dag_utils.dump_chain_dag_to_yaml_str(dag))
    assert loaded.tasks[0].job == {_FIELD: 45}


@pytest.mark.parametrize(
    'job,expected',
    [
        ({}, 0),
        ({
            _FIELD: 0
        }, 0),
        ({
            _FIELD: 60
        }, 60),
        # Invalid values (e.g. from an older client) are treated as unset.
        ({
            _FIELD: -5
        }, 0),
        ({
            _FIELD: '60'
        }, 0),
        ({
            _FIELD: True
        }, 0),
    ])
def test_keep_minutes_after_error_helper(job, expected):
    task = task_lib.Task(run='echo hi', job=job)
    assert controller_module._keep_minutes_after_error(task) == expected


def _make_controller(pool=None):
    controller = controller_module.JobController.__new__(
        controller_module.JobController)
    controller._job_id = 1
    controller._pool = pool
    return controller


def _mock_extend_autodown(monkeypatch, cluster_hash='hash-1'):
    """Stub the autodown extension; return its (cluster, minutes) calls."""
    calls = []

    def fake_extend(cluster_name, idle_minutes):
        calls.append((cluster_name, idle_minutes))
        return cluster_hash

    monkeypatch.setattr(controller_module, '_extend_retention_autodown',
                        fake_extend)
    return calls


def _mock_cluster_record(monkeypatch, record):
    monkeypatch.setattr(controller_module.global_user_state,
                        'get_cluster_from_name', lambda *args, **kwargs: record)


def test_keep_cluster_waits_configured_minutes(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fake_sleep)
    extend_calls = _mock_extend_autodown(monkeypatch)
    controller = _make_controller()
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})
    asyncio.run(controller._keep_cluster_after_error(0, task, 'cluster-1'))
    assert sleeps == [60 * 60]
    # The failure extends the idle autodown past the base leak guard
    # so it cannot cut the debugging window short.
    assert extend_calls == [('cluster-1',
                             recovery_strategy._AUTODOWN_MINUTES + 60)]


@pytest.mark.parametrize(
    'job,pool',
    [
        ({}, None),
        ({
            _FIELD: 0
        }, None),
        # Pool clusters are shared and never terminated by the job.
        ({
            _FIELD: 60
        }, 'my-pool'),
    ])
def test_keep_cluster_no_wait(monkeypatch, job, pool):

    async def fail_sleep(seconds):  # pylint: disable=unused-argument
        raise AssertionError('should not wait')

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fail_sleep)
    extend_calls = _mock_extend_autodown(monkeypatch)
    controller = _make_controller(pool=pool)
    task = task_lib.Task(run='echo hi', job=job)
    asyncio.run(controller._keep_cluster_after_error(0, task, 'cluster-1'))
    assert extend_calls == []


def test_client_refuses_old_api_server(monkeypatch):
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})
    monkeypatch.setattr(
        jobs_sdk.versions, 'get_remote_api_version', lambda: server_constants.
        MIN_JOBS_KEEP_MINUTES_AFTER_ERROR_API_VERSION - 1)
    raw_launch = jobs_sdk.launch
    while hasattr(raw_launch, '__wrapped__'):
        raw_launch = raw_launch.__wrapped__
    with pytest.raises(exceptions.NotSupportedError,
                       match='keep_minutes_after_error'):
        raw_launch(task)


def test_client_uses_keep_minutes_after_error():
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})
    with dag_lib.Dag() as dag:
        dag.add(task)
    assert jobs_sdk._uses_keep_minutes_after_error(dag)
    plain = task_lib.Task(run='echo hi')
    with dag_lib.Dag() as plain_dag:
        plain_dag.add(plain)
    assert not jobs_sdk._uses_keep_minutes_after_error(plain_dag)


def test_autodown_covers_retention_window():
    # Clusters launch with only the base idle autodown leak guard, so
    # a successful job-group member does not idle (and bill) until the
    # group cleanup. On failure the controller extends the autodown
    # to this value (see test_keep_cluster_waits_configured_minutes),
    # so it must not fire during the debugging window, which starts
    # when the cluster goes idle after the failure.
    def autodown(job):
        task = task_lib.Task(run='echo hi', job=job)
        return recovery_strategy.autodown_minutes(task)

    assert autodown({}) == recovery_strategy._AUTODOWN_MINUTES
    assert autodown({_FIELD: 0}) == recovery_strategy._AUTODOWN_MINUTES
    assert autodown({_FIELD: 60}) == recovery_strategy._AUTODOWN_MINUTES + 60
    # Invalid values fall back to the plain leak guard.
    assert autodown({_FIELD: '60'}) == recovery_strategy._AUTODOWN_MINUTES


def test_keep_cluster_deferred_teardown_for_job_group(monkeypatch):
    # A job-group member's monitor must not sleep through the window
    # (that would delay the group's completion logic); instead an
    # independent teardown is scheduled at the retention deadline.
    sleeps = []
    cleaned = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    async def fake_cleanup(cluster_name):
        cleaned.append(cluster_name)

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fake_sleep)
    _mock_extend_autodown(monkeypatch)
    _mock_cluster_record(monkeypatch, {'cluster_hash': 'hash-1'})
    controller = _make_controller()
    controller._cleanup_cluster = fake_cleanup
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})

    async def run():
        await controller._keep_cluster_after_error(0,
                                                   task,
                                                   'cluster-1',
                                                   defer_teardown=True)
        # The monitor returned without waiting; teardown is scheduled.
        assert not sleeps
        assert controller._retention_seconds_left('cluster-1') > 0
        _, teardown_tasks = controller._retention_state()
        await teardown_tasks['cluster-1']

    asyncio.run(run())
    assert sleeps == [60 * 60]
    assert cleaned == ['cluster-1']
    deadlines, teardown_tasks = controller._retention_state()
    assert deadlines == {}
    assert teardown_tasks == {}


def test_job_group_cleanup_waits_for_retention_deadline(monkeypatch):
    # Group cleanup must neither cut the window short nor leave the
    # cluster up past it: it waits for the scheduled teardown.
    cleaned = []
    release = {}
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):  # pylint: disable=unused-argument
        await release['event'].wait()

    async def fake_cleanup(cluster_name):
        cleaned.append(cluster_name)

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fake_sleep)
    _mock_extend_autodown(monkeypatch)
    _mock_cluster_record(monkeypatch, {'cluster_hash': 'hash-1'})
    controller = _make_controller()
    controller._cleanup_cluster = fake_cleanup
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})

    async def run():
        release['event'] = asyncio.Event()
        await controller._keep_cluster_after_error(0,
                                                   task,
                                                   'cluster-1',
                                                   defer_teardown=True)
        cleanup = asyncio.create_task(
            controller._cleanup_job_group_clusters(['cluster-1', 'cluster-2']))
        await real_sleep(0)
        await real_sleep(0)
        await real_sleep(0)
        # The retained cluster is untouched; the other is cleaned up.
        assert cleaned == ['cluster-2']
        assert not cleanup.done()
        release['event'].set()
        await cleanup

    asyncio.run(run())
    assert sorted(cleaned) == ['cluster-1', 'cluster-2']


def test_cancel_retention_teardowns_revokes_scheduled_teardown(monkeypatch):
    # Cancelling a running job group ends the controller run, whose
    # finally revokes scheduled teardowns: the final cleanup tears
    # the clusters down, and a teardown still sleeping until its
    # deadline must not fire later against a same-named replacement.
    cleaned = []
    release = {}
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):  # pylint: disable=unused-argument
        await release['event'].wait()

    async def fake_cleanup(cluster_name):
        cleaned.append(cluster_name)

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fake_sleep)
    _mock_extend_autodown(monkeypatch)
    _mock_cluster_record(monkeypatch, {'cluster_hash': 'hash-1'})
    controller = _make_controller()
    controller._cleanup_cluster = fake_cleanup
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})

    async def run():
        release['event'] = asyncio.Event()
        await controller._keep_cluster_after_error(0,
                                                   task,
                                                   'cluster-1',
                                                   defer_teardown=True)
        _, teardown_tasks = controller._retention_state()
        teardown = teardown_tasks['cluster-1']
        await real_sleep(0)
        await controller._cancel_retention_teardowns()
        assert teardown.cancelled()
        deadlines, teardown_tasks = controller._retention_state()
        assert deadlines == {}
        assert teardown_tasks == {}
        # Even once the deadline would have elapsed, nothing fires.
        release['event'].set()
        await real_sleep(0)

    asyncio.run(run())
    assert cleaned == []


@pytest.mark.parametrize('record', [None, {'cluster_hash': 'hash-2'}])
def test_deferred_teardown_skips_replacement_cluster(monkeypatch, record):
    # The retained cluster was torn down during the window (cancel or
    # `sky down`) and a new cluster took its name: the scheduled
    # teardown resolves by name, so it must verify the identity and
    # leave the replacement (or the already-gone cluster) alone.
    cleaned = []

    async def fake_sleep(seconds):  # pylint: disable=unused-argument
        return None

    async def fake_cleanup(cluster_name):
        cleaned.append(cluster_name)

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fake_sleep)
    _mock_extend_autodown(monkeypatch, cluster_hash='hash-1')
    _mock_cluster_record(monkeypatch, record)
    controller = _make_controller()
    controller._cleanup_cluster = fake_cleanup
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})

    async def run():
        await controller._keep_cluster_after_error(0,
                                                   task,
                                                   'cluster-1',
                                                   defer_teardown=True)
        _, teardown_tasks = controller._retention_state()
        await teardown_tasks['cluster-1']

    asyncio.run(run())
    assert cleaned == []
    deadlines, teardown_tasks = controller._retention_state()
    assert deadlines == {}
    assert teardown_tasks == {}


def test_extend_retention_autodown(monkeypatch):
    autostop_calls = []
    _mock_cluster_record(monkeypatch, {
        'cluster_hash': 'hash-1',
        'workspace': 'default',
    })
    monkeypatch.setattr(controller_module.core,
                        'autostop',
                        lambda name, minutes, down=False: autostop_calls.append(
                            (name, minutes, down)))
    assert controller_module._extend_retention_autodown('cluster-1',
                                                        70) == 'hash-1'
    assert autostop_calls == [('cluster-1', 70, True)]


def test_extend_retention_autodown_best_effort(monkeypatch):
    # A failed extension still returns the cluster identity for the
    # deferred teardown, and a gone cluster extends nothing.
    _mock_cluster_record(monkeypatch, {'cluster_hash': 'hash-1'})

    def fail_autostop(*args, **kwargs):  # pylint: disable=unused-argument
        raise RuntimeError('cluster not up')

    monkeypatch.setattr(controller_module.core, 'autostop', fail_autostop)
    assert controller_module._extend_retention_autodown('cluster-1',
                                                        70) == 'hash-1'
    _mock_cluster_record(monkeypatch, None)
    assert controller_module._extend_retention_autodown('cluster-1', 70) is None
