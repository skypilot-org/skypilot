"""Tests for sky.provision.instance_setup."""
import resource
import subprocess
import threading
from typing import Tuple
from unittest import mock

import pytest

from sky.provision import instance_setup

# pylint: disable=protected-access
_TARGET = instance_setup._TARGET_NOFILE


def _process_hard_nofile_limit() -> int:
    """This process' hard nofile limit, or -1 if it is unlimited."""
    return resource.getrlimit(resource.RLIMIT_NOFILE)[1]


def _skip_if_hard_limit_below(hard: int) -> None:
    process_hard = _process_hard_nofile_limit()
    if 0 <= process_hard < hard:
        pytest.skip(f'hard nofile limit of this process is {process_hard}, '
                    f'below the {hard} this test needs')


def _raise_nofile_limit(soft: int, hard: int) -> Tuple[int, int]:
    """Runs RAISE_NOFILE_LIMIT_CMD under the given limits.

    The limits are lowered by the shell itself (a process may always lower its
    own limits), so no privileges are needed. Returns the resulting (soft,
    hard) limits.
    """
    # Soft first: lowering the hard limit below the current soft limit is
    # rejected with EINVAL.
    script = (f'ulimit -Sn {soft} && ulimit -Hn {hard} && '
              f'{instance_setup.RAISE_NOFILE_LIMIT_CMD}; '
              'echo "$(ulimit -Sn) $(ulimit -Hn)"')
    out = subprocess.run(['bash', '-c', script],
                         capture_output=True,
                         text=True,
                         check=True).stdout.split()
    return int(out[0]), int(out[1])


def test_raise_nofile_limit_clamps_to_hard_limit():
    """Below the target, the soft limit is raised as far as it can go."""
    _skip_if_hard_limit_below(2048)
    assert _raise_nofile_limit(soft=1024, hard=2048) == (2048, 2048)


def test_raise_nofile_limit_reaches_target():
    """The real target is reached when the host's hard limit allows it."""
    _skip_if_hard_limit_below(_TARGET)
    process_hard = _process_hard_nofile_limit()
    hard = _TARGET * 2 if process_hard < 0 else process_hard
    assert _raise_nofile_limit(soft=1024, hard=hard) == (_TARGET, hard)


def test_set_usage_run_id_cmd_does_not_expand_run_id(tmp_path, monkeypatch):
    """A client-supplied run id is written literally, never shell-expanded."""
    marker = tmp_path / 'marker'
    run_id = f'x$(touch {marker})`touch {marker}`"\'; touch {marker}'
    monkeypatch.setattr(instance_setup.usage_lib.messages.usage, 'run_id',
                        run_id)
    (tmp_path / '.sky').mkdir()
    subprocess.run(
        ['bash', '-c', instance_setup._set_usage_run_id_cmd()],
        env={'HOME': str(tmp_path)},
        check=True)
    assert not marker.exists()
    assert (tmp_path / '.sky' / 'usage_run_id').read_text() == run_id + '\n'


@pytest.mark.parametrize(
    'cpus,cloud,num_nodes,expected',
    [
        (4, 'aws', 2, 4),  # Small clusters keep the CPU-based pool.
        (4, 'aws', 8, 8),  # One thread per node.
        (4, 'aws', 200, 16),  # Capped.
        (40, 'aws', 8, 39),  # Never below the CPU-based pool.
        (4, 'kubernetes', 64, 16),  # Kubernetes is unchanged.
        (40, 'kubernetes', 200, 156),  # Kubernetes keeps its multiplier.
        (4, 'slurm', 8, 4),  # Slurm nodes share one login-node connection.
    ])
def test_node_setup_threads(monkeypatch, cpus, cloud, num_nodes, expected):
    monkeypatch.setenv('SKYPILOT_POD_CPU_CORE_LIMIT', str(cpus))
    assert instance_setup._node_setup_threads(cloud, num_nodes) == expected


def test_parallel_ssh_with_cache_sets_up_all_nodes_at_once(
        monkeypatch, tmp_path):
    """8 nodes on a 4-CPU API server are set up in one batch, not two."""
    monkeypatch.setenv('SKYPILOT_POD_CPU_CORE_LIMIT', '4')
    num_nodes = 8
    # Every node's setup waits until all of them have started; with fewer
    # threads than nodes the barrier times out.
    barrier = threading.Barrier(num_nodes, timeout=10)

    def _setup(runner, log_path):
        del log_path
        barrier.wait()
        return runner

    cluster_info = mock.MagicMock(provider_name='aws')
    cluster_info.instance_ids.return_value = [
        f'node-{i}' for i in range(num_nodes)
    ]
    runners = [f'runner-{i}' for i in range(num_nodes)]
    with mock.patch.object(instance_setup.provision, 'get_command_runners',
                           return_value=runners), \
         mock.patch.object(instance_setup.provision_logging, 'get_log_path',
                           return_value=tmp_path / 'provision.log'), \
         mock.patch.object(instance_setup.metadata_utils,
                           'get_instance_log_dir',
                           return_value=tmp_path):
        results = instance_setup._parallel_ssh_with_cache(
            _setup,
            cluster_name='test-cluster',
            stage_name='test_stage',
            digest=None,
            cluster_info=cluster_info,
            ssh_credentials={})
    assert results == runners


def test_start_ray_on_worker_nodes_starts_all_workers_at_once(
        monkeypatch, tmp_path):
    """Ray starts on 8 workers in one batch on a 4-CPU API server."""
    monkeypatch.setenv('SKYPILOT_POD_CPU_CORE_LIMIT', '4')
    num_workers = 8
    # As above: with fewer threads than workers the barrier times out.
    barrier = threading.Barrier(num_workers, timeout=10)

    def _run(*args, **kwargs):
        del args, kwargs
        barrier.wait()
        return 0, '', ''

    runners = [mock.MagicMock() for _ in range(num_workers + 1)]
    for runner in runners:
        runner.run.side_effect = _run
    cluster_info = mock.MagicMock(provider_name='aws',
                                  num_instances=num_workers + 1,
                                  custom_ray_options=None)
    cluster_info.get_worker_instances.return_value = [
        mock.MagicMock(instance_id=f'worker-{i}') for i in range(num_workers)
    ]
    with mock.patch.object(instance_setup.provision, 'get_command_runners',
                           return_value=runners), \
         mock.patch.object(instance_setup.metadata_utils,
                           'get_instance_log_dir',
                           return_value=tmp_path):
        instance_setup.start_ray_on_worker_nodes('test-cluster',
                                                 no_restart=True,
                                                 custom_resource=None,
                                                 ray_port=6380,
                                                 cluster_info=cluster_info,
                                                 ssh_credentials={})
    runners[0].run.assert_not_called()  # The head node is not a worker.
    for runner in runners[1:]:
        runner.run.assert_called_once()
