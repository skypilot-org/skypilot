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


@pytest.mark.parametrize('job,expected', [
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


def test_keep_cluster_waits_configured_minutes(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(controller_module.asyncio, 'sleep', fake_sleep)
    controller = _make_controller()
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})
    asyncio.run(controller._keep_cluster_after_error(0, task, 'cluster-1'))
    assert sleeps == [60 * 60]


@pytest.mark.parametrize('job,pool', [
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
    controller = _make_controller(pool=pool)
    task = task_lib.Task(run='echo hi', job=job)
    asyncio.run(controller._keep_cluster_after_error(0, task, 'cluster-1'))


def test_client_refuses_old_api_server(monkeypatch):
    task = task_lib.Task(run='echo hi', job={_FIELD: 60})
    monkeypatch.setattr(
        jobs_sdk.versions, 'get_remote_api_version',
        lambda: server_constants.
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
