"""Smoke tests for the admin opt-in kubernetes.allow_task_escalations.

Task-supplied pod_config may not escalate (runAsUser 0, hostPath, extra
capabilities, ...) unless the API server's own config opts in to that shape.
These tests restart the local API server with and without the opt-in.
"""
import os
import tempfile
import textwrap

import pytest
from smoke_tests import smoke_tests_utils

import sky

# A read-only host path prefix of our own, so the test creates nothing under
# a real system directory of the node.
_RO_PREFIX = '/tmp/sky-smoke-allow-ro'

_OPT_IN = {
    'allow_task_escalations': {
        'run_as_user_zero': True,
        'capabilities': ['SYS_PTRACE'],
        'host_path_prefixes': [_RO_PREFIX],
    }
}


def _task_yaml(body: str) -> str:
    with tempfile.NamedTemporaryFile(prefix='task_',
                                     suffix='.yaml',
                                     delete=False,
                                     mode='w') as f:
        f.write(textwrap.dedent(body))
        return f.name


# runAsUser 0, an extra capability, and a read-only hostPath mount under the
# allowed prefix; the run step checks all three inside the pod.
_ESCALATED_TASK = f"""\
    config:
      kubernetes:
        pod_config:
          spec:
            containers:
              - name: ray-node
                securityContext:
                  runAsUser: 0
                  capabilities:
                    add: [SYS_PTRACE]
                volumeMounts:
                  - name: ro-host
                    mountPath: /ro-host
                    readOnly: true
            volumes:
              - name: ro-host
                hostPath:
                  path: {_RO_PREFIX}
                  type: DirectoryOrCreate
    run: |
      test "$(id -u)" = 0
      if touch /ro-host/planted 2>/dev/null; then echo HOST_PATH_WRITABLE; exit 1; fi
      echo escalated-task-ok
    """

# The same volume, mounted read-write: a task could plant a symlink under
# the prefix for the next task, so it is refused even with the opt-in.
_READ_WRITE_TASK = f"""\
    config:
      kubernetes:
        pod_config:
          spec:
            containers:
              - name: ray-node
                volumeMounts:
                  - name: ro-host
                    mountPath: /ro-host
                    readOnly: false
            volumes:
              - name: ro-host
                hostPath:
                  path: {_RO_PREFIX}
                  type: DirectoryOrCreate
    run: echo SHOULD_NOT_RUN
    """


@pytest.mark.kubernetes
@pytest.mark.no_remote_server
@pytest.mark.no_dependency  # Restarts the API server.
def test_kubernetes_allow_task_escalations():
    """A shape the admin opted in to launches; others stay refused."""
    name = smoke_tests_utils.get_cluster_name()
    escalated = _task_yaml(_ESCALATED_TASK)
    read_write = _task_yaml(_READ_WRITE_TASK)
    restart, restore, cleanup = (
        smoke_tests_utils.restart_api_server_with_kubernetes_config(_OPT_IN))
    launch = (f'sky launch -y --infra kubernetes '
              f'{smoke_tests_utils.LOW_RESOURCE_ARG}')
    test = smoke_tests_utils.Test(
        'kubernetes_allow_task_escalations',
        [
            # Without the opt-in the same task is refused.
            f's=$({launch} -c {name}-off {escalated} 2>&1); echo "$s"; '
            'echo "$s" | grep "allow_task_escalations" && '
            '! echo "$s" | grep escalated-task-ok',
            restart,
            f's=$({launch} -c {name} {escalated} 2>&1); echo "$s"; '
            'echo "$s" | grep escalated-task-ok',
            # A read-write mount of the read-only prefix is refused.
            f's=$({launch} -c {name}-rw {read_write} 2>&1); echo "$s"; '
            'echo "$s" | grep "read-write" && '
            '! echo "$s" | grep SHOULD_NOT_RUN',
            # The opt-in does not reopen anything it does not name.
            f's=$({launch} -c {name}-sa --config '
            'kubernetes.pod_config.spec.hostPID=true echo hi 2>&1); '
            'echo "$s"; echo "$s" | grep "hostPID"',
        ],
        (f'sky down -y {name} {name}-off {name}-rw {name}-sa; {restore}'),
        timeout=20 * 60)
    try:
        smoke_tests_utils.run_one_test(test)
        cleanup()
    finally:
        os.unlink(escalated)
        os.unlink(read_write)


@pytest.mark.kubernetes
@pytest.mark.managed_jobs
@pytest.mark.no_remote_server
@pytest.mark.no_dependency  # Restarts the API server.
def test_managed_jobs_allow_task_escalations_after_submit():
    """A job submitted before the admin opts in runs once the admin does.

    The job's launches are refused, so it stays PENDING and retries. In
    consolidation mode the controller reads the server's current config, so
    the retry after the opt-in launches it. A dedicated controller only has
    the job's submit-time config, so there the job is resubmitted.
    """
    name = smoke_tests_utils.get_cluster_name()
    task = _task_yaml(_ESCALATED_TASK)
    restart, restore, cleanup = (
        smoke_tests_utils.restart_api_server_with_kubernetes_config(_OPT_IN))
    submit = (f'sky jobs launch -n {name} --infra kubernetes '
              f'{smoke_tests_utils.LOW_RESOURCE_ARG} -y -d {task}')
    wait_pending = (
        smoke_tests_utils.
        get_cmd_wait_until_managed_job_status_contains_matching_job_name(
            job_name=name,
            job_status=[sky.ManagedJobStatus.PENDING],
            timeout=300))
    wait_succeeded = (
        smoke_tests_utils.
        get_cmd_wait_until_managed_job_status_contains_matching_job_name(
            job_name=name,
            job_status=[sky.ManagedJobStatus.SUCCEEDED],
            timeout=900))
    show_controller = (f'sky jobs logs --controller -n {name} --no-follow | '
                       'tail -40')
    if smoke_tests_utils.server_side_is_consolidation_mode():
        after_opt_in = restart
    else:
        after_opt_in = (f'{restart} && sky jobs cancel -y -n {name} && '
                        f'{submit}')
    test = smoke_tests_utils.Test(
        'managed_jobs_allow_task_escalations_after_submit',
        [
            submit,
            wait_pending,
            # The controller's launch is refused by the task check, and it
            # retries. A dedicated controller first has to come up itself.
            'for i in $(seq 1 60); do '
            f'{show_controller} | grep -q "allow_task_escalations" && break; '
            'sleep 10; done; '
            f'{show_controller} | grep "allow_task_escalations"',
            after_opt_in,
            f'( {wait_succeeded} ) || {{ {show_controller}; false; }}',
        ],
        f'sky jobs cancel -y -n {name}; {restore}',
        env=smoke_tests_utils.LOW_CONTROLLER_RESOURCE_ENV,
        timeout=30 * 60)
    try:
        smoke_tests_utils.run_one_test(test)
        cleanup()
    finally:
        os.unlink(task)
