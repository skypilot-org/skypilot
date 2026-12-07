"""Contract tests: dedicated app head gets run: rank 0 via node:<ip>.

With ``head_node_cpus`` / ``head_node_memory``, SkyPilot provisions workers
plus one CPU-only head. Sky system Ray on the head advertises ``num-cpus=0``,
so the job placement group covers workers only. App head mode pins ``run:``
rank 0 onto the head with ``node:<ip>`` + ``num_cpus=0``, and assigns worker
ranks 1..N — so user Ray (``start_cluster``) and drivers land on the sized
head pod, not on a full worker.
"""

import pytest

from sky.backends import task_codegen


def _generate_app_head_code(*,
                           num_workers: int,
                           resources_dict: dict,
                           run_cmd: str = 'echo run') -> str:
    """Return RayCodeGen output for a dedicated-app-head multi-node job.

    Args:
        num_workers: Worker count (``num_nodes``); head is +1 IP.
        resources_dict: Ray resources for worker PG / tasks.
        run_cmd: Bash run command embedded in the generated script.

    Returns:
        Full generated driver script from ``RayCodeGen.build()``.
    """
    codegen = task_codegen.RayCodeGen()
    codegen.add_prologue(job_id=42)
    # Head first, then workers — matches ClusterInfo / stable IP order.
    ips = [f'10.0.0.{i}' for i in range(1, num_workers + 2)]
    env = {'SKYPILOT_TASK_ID': 'sky-test-app-head'}
    codegen.add_setup(
        num_workers,
        resources_dict=dict(resources_dict),
        stable_cluster_internal_ips=ips,
        env_vars=env,
        log_dir='/sky/logs',
        setup_cmd='echo setup',
        dedicated_app_head=True,
    )
    codegen.add_task(
        num_workers,
        bash_script=run_cmd,
        task_name='run_task',
        resources_dict=dict(resources_dict),
        log_dir='/sky/logs/tasks',
        env_vars=env,
    )
    codegen.add_epilogue()
    return codegen.build()


def test_app_head_codegen_rank0_uses_head_ip_and_node_pin():
    code = _generate_app_head_code(num_workers=2,
                                   resources_dict={'CPU': 4.0})
    assert "app_head_ip = '10.0.0.1'" in code
    assert 'job_ip_rank_list = [app_head_ip] + worker_ip_rank_list' in code
    assert 'num_cpus=0' in code
    assert '"node:10.0.0.1"' in code or "'node:10.0.0.1'" in code
    # Worker PG still STRICT_SPREAD with worker count bundles.
    assert 'STRICT_SPREAD' in code
    # Head task uses app_head_ip; workers use gang map.
    assert 'ip = app_head_ip' in code
    assert 'gang_scheduling_id_to_ip[0]' in code
    assert 'gang_scheduling_id_to_ip[1]' in code


def test_app_head_codegen_rejects_ip_count_mismatch():
    codegen = task_codegen.RayCodeGen()
    codegen.add_prologue(job_id=1)
    with pytest.raises(ValueError, match='num_nodes \\+ 1'):
        codegen.add_setup(
            2,
            resources_dict={'CPU': 2.0},
            stable_cluster_internal_ips=['10.0.0.1', '10.0.0.2'],
            env_vars={},
            log_dir='/sky/logs',
            dedicated_app_head=True,
        )


def test_homogeneous_codegen_unchanged_without_app_head():
    """Regression: no dedicated head ⇒ no app_head_ip rank list."""
    codegen = task_codegen.RayCodeGen()
    codegen.add_prologue(job_id=7)
    ips = ['10.0.0.1', '10.0.0.2']
    codegen.add_setup(
        2,
        resources_dict={'CPU': 2.0},
        stable_cluster_internal_ips=ips,
        env_vars={},
        log_dir='/sky/logs',
        setup_cmd=None,
        dedicated_app_head=False,
    )
    codegen.add_task(2,
                     bash_script='echo run',
                     task_name='t',
                     resources_dict={'CPU': 2.0},
                     log_dir='/sky/logs/tasks')
    codegen.add_epilogue()
    code = codegen.build()
    assert 'app_head_ip' not in code
    assert 'worker_ip_rank_list' not in code
