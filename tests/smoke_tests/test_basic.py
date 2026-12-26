# Smoke tests for SkyPilot for basic functionality
# Default options are set in pyproject.toml
# Example usage:
# Run all tests except for AWS and Lambda Cloud
# > pytest tests/smoke_tests/test_basic.py
#
# Terminate failed clusters after test finishes
# > pytest tests/smoke_tests/test_basic.py --terminate-on-failure
#
# Re-run last failed tests
# > pytest --lf
#
# Run one of the smoke tests
# > pytest tests/smoke_tests/test_basic.py::test_minimal
#
# Only run test for AWS + generic tests
# > pytest tests/smoke_tests/test_basic.py --aws
#
# Change cloud for generic tests to aws
# > pytest tests/smoke_tests/test_basic.py --generic-cloud aws

import copy
import fcntl
import json
import os
import pathlib
import re
import shlex
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import textwrap
import threading
import time
from typing import Dict, Generator, Optional

import psutil
import pytest
from smoke_tests import smoke_tests_utils

import sky
from sky import skypilot_config
from sky.provision.slurm import utils as slurm_utils
from sky.skylet import constants
from sky.skylet import events
from sky.utils import common_utils
from sky.utils import yaml_utils


# ---------- Dry run: 2 Tasks in a chain. ----------
@pytest.mark.no_vast  #requires GCP and AWS set up
@pytest.mark.no_fluidstack  #requires GCP and AWS set up
@pytest.mark.no_hyperbolic  #requires GCP and AWS set up
@pytest.mark.no_shadeform  #requires GCP and AWS set up
@pytest.mark.no_seeweb  #requires GCP and AWS set up
def test_example_app():
    test = smoke_tests_utils.Test(
        'example_app',
        ['python examples/example_app.py'],
    )
    smoke_tests_utils.run_one_test(test)


# ---------- A minimal task ----------
def test_minimal(generic_cloud: str):
    disk_size_param, validate_launch_output = smoke_tests_utils.get_disk_size_and_validate_launch_output(
        generic_cloud)
    name = smoke_tests_utils.get_cluster_name()
    # Ensure the raylet process has the correct file descriptor limit.
    check_raylet_cmd = smoke_tests_utils.get_check_raylet_nofile_limit_cmd(name)
    if generic_cloud == 'slurm':
        # No raylet on Slurm, but keep the `sky exec` so this step still
        # creates a job and the job IDs asserted below stay in sync.
        check_raylet_cmd = f'sky exec {name} true'
    test = smoke_tests_utils.Test(
        'minimal',
        [
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {disk_size_param} tests/test_yamls/minimal.yaml) && {validate_launch_output}',
            # Output validation done.
            f'sky logs {name} 1 --status',
            f'sky logs {name} --status | grep "Job 1: SUCCEEDED"',  # Equivalent.
            # Test launch output again on existing cluster
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {disk_size_param} tests/test_yamls/minimal.yaml) && {validate_launch_output}',
            f'sky logs {name} 2 --status',
            f'sky logs {name} --status | grep "Job 2: SUCCEEDED"',  # Equivalent.
            # Check the logs downloading
            f'log_path=$(sky logs {name} 1 --sync-down | grep "Job 1 logs:" | sed -E "s/^.*Job 1 logs: (.*)\\x1b\\[0m/\\1/g") && echo "$log_path" '
            # We need to explicitly expand the log path as it starts with ~, and linux does not automatically
            # expand it when having it in a variable.
            '  && expanded_log_path=$(eval echo "$log_path") && echo "$expanded_log_path" '
            '  && test -f $expanded_log_path/run.log',
            check_raylet_cmd,
            f'sky logs {name} 3 --status',  # Ensure the job succeeded.
            # Install jq for the next test.
            f'sky exec {name} \'sudo apt-get update && sudo apt-get install -y jq\'',
            # Check the cluster info
            f'sky exec {name} \'echo "$SKYPILOT_CLUSTER_INFO" | jq .cluster_name | grep {name}\'',
            f'sky logs {name} 5 --status',  # Ensure the job succeeded.
            f'sky exec {name} \'echo "$SKYPILOT_CLUSTER_INFO" | jq .cloud | grep -i {generic_cloud}\'',
            f'sky logs {name} 6 --status',  # Ensure the job succeeded.
            # Check SKYPILOT_USER is set
            f'sky exec {name} \'[[ ! -z "$SKYPILOT_USER" ]] && echo "SKYPILOT_USER=$SKYPILOT_USER"\'',
            f'sky logs {name} 7 --status',  # Ensure the job succeeded.
            # Test '-c' for exec
            f'sky exec -c {name} echo',
            f'sky logs {name} 8 --status',
            f'sky exec echo -c {name}',
            f'sky logs {name} 9 --status',
            f'sky exec -c {name} echo hi test',
            f'sky logs {name} 10 | grep "hi test"',
            f'sky exec {name} && exit 1 || true',
            f'sky exec -c {name} && exit 1 || true',
            f's=$(sky cost-report --all) && echo $s && echo $s | grep {name} && echo $s | grep "Total Cost"',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


def test_refresh_during_launch(generic_cloud: str):
    name1 = smoke_tests_utils.get_cluster_name()
    name2 = name1 + '-2'
    test = smoke_tests_utils.Test(
        'refresh_during_launch',
        [
            # Launch one cluster.
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name1} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            # Launch another cluster asynchronously.
            f'SKYPILOT_DEBUG=0 sky launch -y --async -c {name2} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            # Refresh the cluster while the cluster is launching.
            'sky status --refresh',
            'sky status --refresh',
            'sky status --refresh',
            'sky status --refresh',
            'sky status --refresh',
            'sky status --refresh',
            'sky status --refresh',
            'sky status --refresh',
        ],
        f'sky down -y {name1} {name2}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.aws
def test_minimal_arm64(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'minimal_arm',
        [
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} --instance-type m6g.large tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            # Output validation done.
            f'sky logs {name} 1 --status',
            f'sky logs {name} --status | grep "Job 1: SUCCEEDED"',  # Equivalent.
            # Test launch output again on existing cluster
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} --instance-type m6g.large tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 2 --status',
            f'sky logs {name} --status | grep "Job 2: SUCCEEDED"',  # Equivalent.
            # Check the logs downloading
            f'log_path=$(sky logs {name} 1 --sync-down | grep "Job 1 logs:" | sed -E "s/^.*Job 1 logs: (.*)\\x1b\\[0m/\\1/g") && echo "$log_path" '
            # We need to explicitly expand the log path as it starts with ~, and linux does not automatically
            # expand it when having it in a variable.
            '  && expanded_log_path=$(eval echo "$log_path") && echo "$expanded_log_path" '
            '  && test -f $expanded_log_path/run.log',
            # Ensure the raylet process has the correct file descriptor limit.
            smoke_tests_utils.get_check_raylet_nofile_limit_cmd(name),
            f'sky logs {name} 3 --status',  # Ensure the job succeeded.
            # Install jq for the next test.
            f'sky exec {name} \'sudo apt-get update && sudo apt-get install -y jq\'',
            # Check the cluster info
            f'sky exec {name} \'echo "$SKYPILOT_CLUSTER_INFO" | jq .cluster_name | grep {name}\'',
            f'sky logs {name} 5 --status',  # Ensure the job succeeded.
            f'sky exec {name} \'echo "$SKYPILOT_CLUSTER_INFO" | jq .cloud | grep -i {generic_cloud}\'',
            f'sky logs {name} 6 --status',  # Ensure the job succeeded.
            # Test '-c' for exec
            f'sky exec -c {name} echo',
            f'sky logs {name} 7 --status',
            f'sky exec echo -c {name}',
            f'sky logs {name} 8 --status',
            f'sky exec -c {name} echo hi test',
            f'sky logs {name} 9 | grep "hi test"',
            f'sky exec {name} && exit 1 || true',
            f'sky exec -c {name} && exit 1 || true',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Clamp the nofile limit on low-soft-limit containers ----------
@pytest.mark.kubernetes
def test_kubernetes_nofile_limit_clamp():
    """The raylet must not be left with a low soft nofile limit.

    Kubernetes containers commonly start with 1024:524288 nofile limits
    (systemd's default, which containerd 2.0+ inherits), and the hard limit
    cannot be raised inside the container (no CAP_SYS_RESOURCE). On such
    clusters an unclamped raise fails and the raylet runs out of file
    descriptors while starting many workers at once.

    Test clusters' containers start with a high soft limit, so the shape is
    recreated with `kubernetes.post_provision_runcmd`, which runs at the top
    of the pod entrypoint before SkyPilot raises the limit: lower the limits
    to 1024:4096, then assert the raylet ends up at exactly 4096:4096.
    Asserting the hard limit proves the runcmd applied, so the test cannot
    pass vacuously on a cluster whose native soft limit is already high.
    """
    name = smoke_tests_utils.get_cluster_name()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as config:
        config.write(
            textwrap.dedent("""\
                kubernetes:
                  post_provision_runcmd:
                    - ulimit -Sn 1024 && ulimit -Hn 4096
                """))
        config.flush()
        check_raylet_clamped = shlex.quote(
            'pid=$(pgrep -f "raylet/raylet --raylet_socket_name"); '
            'soft=$(prlimit --nofile --pid=$pid --noheadings --output=SOFT); '
            'hard=$(prlimit --nofile --pid=$pid --noheadings --output=HARD); '
            'echo "raylet nofile: soft=$soft hard=$hard (want 4096 4096)"; '
            '[ "$soft" = 4096 ] && [ "$hard" = 4096 ]')
        # What actually breaks without the clamp: a job process (forked by the
        # raylet, inheriting its limits) needing more fds than the container's
        # 1024 default soft limit.
        open_2000_fds = shlex.quote(
            'python3 -c "import os; '
            'fds = [os.open(os.devnull, os.O_RDONLY) for _ in range(2000)]; '
            'print(\'opened\', len(fds), \'fds\')"')
        test = smoke_tests_utils.Test(
            'kubernetes_nofile_limit_clamp',
            [
                f'sky launch -y -c {name} --infra kubernetes '
                f'{smoke_tests_utils.LOW_RESOURCE_ARG} --config {config.name} '
                'tests/test_yamls/minimal.yaml',
                f'sky logs {name} 1 --status',
                f'sky exec {name} {check_raylet_clamped}',
                f'sky logs {name} 2 --status',
                f'sky exec {name} {open_2000_fds}',
                f'sky logs {name} 3 --status',
            ],
            f'sky down -y {name}',
            smoke_tests_utils.get_timeout('kubernetes'),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- A minimal task with git repository workdir ----------
def test_minimal_with_git_workdir(generic_cloud: str):
    disk_size_param, validate_launch_output = smoke_tests_utils.get_disk_size_and_validate_launch_output(
        generic_cloud)
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'minimal_with_git_workdir',
        [
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --git-url https://github.com/skypilot-org/skypilot.git --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {disk_size_param} tests/test_yamls/minimal.yaml) && {validate_launch_output}',
            # Output validation done.
            f'sky logs {name} 1 --status',
            f'sky logs {name} --status | grep "Job 1: SUCCEEDED"',  # Equivalent.
            # Check the current branch
            f'sky exec {name} \'git status | grep master || exit 1\'',
            # Checkout to releases/0.10.0
            f'SKYPILOT_DEBUG=0 sky launch -y -c {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref releases/0.10.0 --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {disk_size_param} tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "releases/0\.10\.0" || exit 1\'',
            # Checkout to default branch
            f'SKYPILOT_DEBUG=0 sky launch -y -c {name} --git-url https://github.com/skypilot-org/skypilot.git --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {disk_size_param} tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep master || exit 1\'',
            # Checkout to releases/0.10.0
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref releases/0.10.0 tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "releases/0\.10\.0" || exit 1\'',
            # Checkout to tag v0.10.0
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref v0.10.0 tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "v0\.10\.0" || exit 1\'',
            # Checkout to commit 41c25f40
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref 41c25f40 tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "41c25f40" || exit 1\'',
            # Checkout to default branch
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep master || exit 1\'',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_runpod
def test_minimal_with_git_workdir_docker(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'minimal_with_git_workdir',
        [
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --image-id docker:ubuntu:20.04 --git-url https://github.com/skypilot-org/skypilot.git --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            # Output validation done.
            f'sky logs {name} 1 --status',
            f'sky logs {name} --status | grep "Job 1: SUCCEEDED"',  # Equivalent.
            # Check the current branch
            f'sky exec {name} \'git status | grep master || exit 1\'',
            # Checkout to releases/0.10.0
            f'SKYPILOT_DEBUG=0 sky launch -y -c {name} --image-id docker:ubuntu:20.04 --git-url https://github.com/skypilot-org/skypilot.git --git-ref releases/0.10.0 --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "releases/0\.10\.0" || exit 1\'',
            # Checkout to default branch
            f'SKYPILOT_DEBUG=0 sky launch -y -c {name} --image-id docker:ubuntu:20.04 --git-url https://github.com/skypilot-org/skypilot.git --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep master || exit 1\'',
            # Checkout to releases/0.10.0
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref releases/0.10.0 tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "releases/0\.10\.0" || exit 1\'',
            # Checkout to tag v0.10.0
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref v0.10.0 tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "v0\.10\.0" || exit 1\'',
            # Checkout to commit 41c25f40
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git --git-ref 41c25f40 tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep "41c25f40" || exit 1\'',
            # Checkout to default branch
            f'sky exec {name} --git-url https://github.com/skypilot-org/skypilot.git tests/test_yamls/minimal.yaml',
            # Check the current branch
            f'sky exec {name} \'git status | grep master || exit 1\'',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Test fast launch ----------
def test_launch_fast(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()

    test = smoke_tests_utils.Test(
        'test_launch_fast',
        [
            # First launch to create the cluster
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} --fast {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 1 --status',

            # Second launch to test fast launch - should not reprovision
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --fast tests/test_yamls/minimal.yaml) && '
            ' echo "$s" && '
            # Validate that cluster was not re-launched.
            '! echo "$s" | grep -A 1 "Launching on" | grep "is up." && '
            # Validate that setup was not re-run.
            '! echo "$s" | grep -A 1 "Running setup on" | grep "running setup" && '
            # Validate that the task ran and finished.
            'echo "$s" | grep -A 1 "task run finish" | grep "Job finished (status: SUCCEEDED)"',
            f'sky logs {name} 2 --status',
            f'sky status -r {name} | grep UP',
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_launch_fast_with_autostop_hook(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    # Azure takes ~ 7m15s (435s) to autostop a VM, so here we use 600 to ensure
    # the VM is stopped.
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    special_str = f'hook-executed-{time.time()}'
    # Use a long-running hook to ensure we can catch the AUTOSTOPPING state
    hook_duration = 60  # seconds

    # Load the existing minimal.yaml and add resources section with autostop hook
    minimal_yaml_path = 'tests/test_yamls/minimal.yaml'
    yaml_config = yaml_utils.read_yaml(minimal_yaml_path)
    yaml_config['resources'] = {
        'autostop': {
            'idle_minutes': 1,
            'hook': f'echo {special_str} && sleep {hook_duration} && echo "Hook completed"'
        }
    }

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as f:
        yaml_utils.dump_yaml(f.name, yaml_config)
        f.flush()

        test = smoke_tests_utils.Test(
            'test_launch_fast_with_autostop_hook',
            [
                # First launch to create the cluster with a short autostop and a hook from YAML
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} --fast {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name}) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
                f'sky logs {name} 1 --status',
                f'sky status -r {name} | grep UP',

                # Wait until cluster enters AUTOSTOPPING state (after idle_minutes + hook starts)
                # The long-running hook ensures we can catch the AUTOSTOPPING state
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.AUTOSTOPPING],
                    timeout=autostop_timeout),

                # Ensure cluster eventually stops after hook completes
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.STOPPED],
                    timeout=autostop_timeout),
                # Even the cluster is stopped, cloud platform may take a while to
                # delete the VM.
                # FIXME(aylei): this can be flaky, sleep longer for now.
                f'sleep 60',

                # Launch again. Do full output validation - we expect the cluster to re-launch
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --fast tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
                f'sky logs {name} 2 --status',
                f'sky status -r {name} | grep UP',

                # Verify the hook was executed by checking the stop-event
                # hook log and skylet logs. The legacy `autostop.hook` YAML
                # field routes to `events: [stop]` when `autostop.down` is
                # false (the default), so the log lives at
                # ~/.sky/hooks/stop.log and is read via `--hook stop`.
                f'hook_log_output=$(sky logs {name} --hook stop --no-follow) && echo "$hook_log_output" | grep "{special_str}"',
                f'hook_log_output=$(sky logs {name} --hook stop --no-follow) && echo "$hook_log_output" | grep "Hook completed"',
                f'skylet_log_output=$(sky exec {name} "cat ~/{constants.SKYLET_LOG_FILE}") && echo "$skylet_log_output" | grep "Stop hook executed successfully"',
            ],
            f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud) +
            autostop_timeout,
        )
        smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_autostop_hook_timeout(generic_cloud: str):
    """Test that autostop hook timeout works correctly.

    This verifies that when a hook exceeds its timeout:
    1. The hook is terminated
    2. The cluster still transitions to STOPPED state
    3. The timeout error is logged
    """
    name = smoke_tests_utils.get_cluster_name()
    # Azure takes ~ 7m15s (435s) to autostop a VM, so here we use 600 to ensure
    # the VM is stopped.
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    # Use a timeout longer than the polling interval (10s) to ensure
    # AUTOSTOPPING state is visible during status polling, but shorter than
    # hook_duration to verify the timeout actually triggers.
    hook_timeout = 30  # seconds
    hook_duration = 120  # seconds (longer than timeout)

    # Load the existing minimal.yaml and add resources section with autostop hook
    minimal_yaml_path = 'tests/test_yamls/minimal.yaml'
    yaml_config = yaml_utils.read_yaml(minimal_yaml_path)
    yaml_config['resources'] = {
        'autostop': {
            'idle_minutes': 1,
            'hook': f'echo "Hook started" && sleep {hook_duration}',
            'hook_timeout': hook_timeout
        }
    }

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as f:
        yaml_utils.dump_yaml(f.name, yaml_config)
        f.flush()

        test = smoke_tests_utils.Test(
            'test_autostop_hook_timeout',
            [
                # Launch the cluster with a short autostop and a hook that will timeout
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} --fast {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name}) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
                f'sky logs {name} 1 --status',
                f'sky status -r {name} | grep UP',

                # Wait until cluster enters AUTOSTOPPING state
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.AUTOSTOPPING],
                    timeout=autostop_timeout),

                # Cluster should still stop despite hook timeout.
                # Use shorter timeout: hook_timeout + buffer for stop operation.
                # This also verifies the hook was actually terminated by timeout
                # (not waiting for the full hook_duration of 60s).
                # Azure needs longer buffer (~7min) for VM stop operation.
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.STOPPED],
                    timeout=autostop_timeout),

                # Launch again to check logs. Use simple validation since
                # restarting a just-stopped cluster may show warnings about
                # instance still being in STOPPING state, which breaks the
                # standard VALIDATE_LAUNCH_OUTPUT grep patterns.
                f'sky launch -y -c {name} --fast tests/test_yamls/minimal.yaml',
                f'sky status -r {name} | grep UP',

                # Verify hook started but timed out by checking skylet logs
                f'skylet_log_output=$(sky exec {name} "cat ~/{constants.SKYLET_LOG_FILE}") && echo "$skylet_log_output" | grep "timed out"',
            ],
            f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud) +
            autostop_timeout,
        )
        smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_autostop_with_docker_image(generic_cloud: str):
    """Test that autostop works with Docker image clusters.

    When using image_id: docker:<image>, the container entrypoint holds
    /dev/pts/0. This should not prevent autostop from triggering.
    """
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250

    test = smoke_tests_utils.Test(
        'test_autostop_with_docker_image',
        [
            # Launch a Docker cluster with 1-min autostop (default: jobs_and_ssh)
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} -i 1 '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} --image-id docker:ubuntu:22.04 '
            f'tests/test_yamls/minimal.yaml) && '
            f'{smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 1 --status',
            f'sky status -r {name} | grep UP',

            # Verify the cluster autostops despite Docker's entrypoint PTY
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud) + autostop_timeout,
    )
    smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_autostop_ssh_alive_after_stop_start(generic_cloud: str):
    """Active SSH must prevent autostop after `sky stop` + `sky start`.

    Regression test for https://github.com/skypilot-org/skypilot/issues/9524.
    psutil's get_terminal_map() is module-globally memoized; if skylet's
    first StopEvent tick after `sky start` runs with no SSH attached,
    the cache freezes empty and any later SSH session is invisible. The
    cluster then autostops despite an active interactive session even
    when wait_for=jobs_and_ssh.
    """
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    test = smoke_tests_utils.Test(
        'test_autostop_ssh_alive_after_stop_start',
        [
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'tests/test_yamls/minimal.yaml) && '
            f'{smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 1 --status',
            f'sky status -r {name} | grep UP',

            # The #9524 trigger: stop, then start. Crucially, do not SSH
            # during `sky start` so /dev/pts/ is empty when skylet's first
            # StopEvent tick fires (~60s after boot) and primes the
            # buggy cache.
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
            f'sky start -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout(generic_cloud)),

            # Arm autostop FIRST so StopEvent ticks actually call
            # has_active_ssh_sessions() (otherwise they early-exit on
            # boot_time mismatch and never touch psutil's terminal-map
            # cache). idle_minutes=3 leaves a buffer past the assertion
            # at T+270s so the post-SSH race cannot trigger a legit
            # autostop before we kill SSH.
            f'sky autostop -y {name} -i 3',
            f'sky status | grep {name} | grep "3m"',

            # Now wait 90s with NO SSH so skylet's first 1-2
            # StopEvent ticks call has_active_ssh_sessions() while
            # /dev/pts/ is empty, priming the buggy psutil cache as empty.
            'sleep 90',

            # Background a `-tt` SSH that holds a remote PTY past the
            # idle window. With the bug, every later tick still sees no
            # PTY (stale cache) -> at ~T_arm+180s idle hits 3 min and
            # the cluster autostops despite the active SSH. Assertion
            # at T_arm+90+180=T_arm+270s catches the STOPPED state.
            # With the fix, every tick re-globs /dev/pts/, sees the SSH
            # PTY, resets last_active, and the cluster stays UP.
            f'ssh -tt {name} "sleep 300" </dev/null '
            f'>/tmp/sky-9524-ssh.out 2>&1 & '
            f'SSH_PID=$!; sleep 180; '
            f's=$(sky status -r {name}); echo "$s"; '
            f'echo "$s" | grep {name} | grep UP; rc=$?; '
            f'kill $SSH_PID 2>/dev/null; '
            f'wait $SSH_PID 2>/dev/null; exit $rc',

            # SSH closed; cluster eventually autostops normally.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud) +
        2 * autostop_timeout,
    )
    smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_autostop_ssh_alive_after_stop_start_with_docker_image(
        generic_cloud: str):
    """#9524 regression test on a Docker-image cluster.

    Same scenario as test_autostop_ssh_alive_after_stop_start, but the
    cluster runs `image_id: docker:ubuntu:22.04`. The container's
    entrypoint holds a PTY (see test_autostop_with_docker_image), which
    must NOT be misclassified as an active SSH session, while a real
    SSH session opened after `sky stop` + `sky start` MUST be detected.
    """
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    test = smoke_tests_utils.Test(
        'test_autostop_ssh_alive_after_stop_start_with_docker_image',
        [
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'--image-id docker:ubuntu:22.04 '
            f'tests/test_yamls/minimal.yaml) && '
            f'{smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 1 --status',
            f'sky status -r {name} | grep UP',
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
            f'sky start -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout(generic_cloud)),
            # See test_autostop_ssh_alive_after_stop_start for the
            # rationale of this ordering: arm autostop FIRST, then
            # sleep 90s with no SSH so the buggy psutil cache locks
            # empty before SSH starts.
            f'sky autostop -y {name} -i 3',
            f'sky status | grep {name} | grep "3m"',
            'sleep 90',
            f'ssh -tt {name} "sleep 300" </dev/null '
            f'>/tmp/sky-9524-ssh.out 2>&1 & '
            f'SSH_PID=$!; sleep 180; '
            f's=$(sky status -r {name}); echo "$s"; '
            f'echo "$s" | grep {name} | grep UP; rc=$?; '
            f'kill $SSH_PID 2>/dev/null; '
            f'wait $SSH_PID 2>/dev/null; exit $rc',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud) +
        2 * autostop_timeout,
    )
    smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_launch_waits_for_autostopping(generic_cloud: str):
    """Test that launch waits for autostopping to complete.

    This verifies that a new launch request waits for the autostop process
    (including hook execution) to complete, and then restarts the cluster.
    """
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    # Use a shorter hook since we now wait for it to complete
    hook_duration = 30

    # Load the existing minimal.yaml and add resources section with autostop hook
    minimal_yaml_path = 'tests/test_yamls/minimal.yaml'
    yaml_config = yaml_utils.read_yaml(minimal_yaml_path)
    yaml_config['resources'] = {
        'autostop': {
            'idle_minutes': 1,
            'hook': f'echo "Hook running" && sleep {hook_duration}'
        }
    }

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as f:
        yaml_utils.dump_yaml(f.name, yaml_config)
        f.flush()

        test = smoke_tests_utils.Test(
            'test_launch_waits_for_autostopping',
            [
                # Launch cluster
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name}) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
                f'sky status -r {name} | grep UP',

                # Wait until cluster enters AUTOSTOPPING state
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.AUTOSTOPPING],
                    timeout=autostop_timeout),

                # Launch while autostopping - should wait for autostop to
                # complete, then restart. Use script to capture terminal output
                # including spinner messages (which use ANSI escape codes).
                f'SCRIPT_OUT=$(mktemp) && script -q "$SCRIPT_OUT" -c "SKYPILOT_DEBUG=0 sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} \'echo after_autostop\'" && '
                'grep -a "Waiting for autostop to complete" "$SCRIPT_OUT" && rm -f "$SCRIPT_OUT"',

                # Verify cluster is UP and job ran
                f'sky logs {name} 2 --status',
                f'sky status -r {name} | grep UP',
            ],
            f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud) +
            autostop_timeout + hook_duration,
        )
        smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_stop_on_autostopping(generic_cloud: str):
    """Test stopping a cluster while it is autostopping."""
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    hook_duration = 300

    minimal_yaml_path = 'tests/test_yamls/minimal.yaml'
    yaml_config = yaml_utils.read_yaml(minimal_yaml_path)
    yaml_config['resources'] = {
        'autostop': {
            'idle_minutes': 1,
            'hook': f'echo "Hook running" && sleep {hook_duration}'
        }
    }

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as f:
        yaml_utils.dump_yaml(f.name, yaml_config)
        f.flush()

        test = smoke_tests_utils.Test(
            'test_stop_on_autostopping',
            [
                # Launch cluster
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name}) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
                f'sky status -r {name} | grep UP',

                # Wait until cluster enters AUTOSTOPPING state
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.AUTOSTOPPING],
                    timeout=autostop_timeout),

                # Stop the cluster manually
                f'sky stop -y {name}',

                # Verify cluster is STOPPED
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.STOPPED],
                    timeout=autostop_timeout),
            ],
            f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud) +
            autostop_timeout,
        )
        smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_autostopping_behaviors(generic_cloud: str):
    """Test various behaviors on AUTOSTOPPING cluster.

    This test verifies:
    1. Endpoint access (sky status --endpoint) works on AUTOSTOPPING cluster
    2. SSH access still works (for debugging/intervention)
    3. Task submission (sky exec) is rejected on AUTOSTOPPING cluster
    """
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    # Hook needs to be long enough for tests to complete, but shorter than
    # autostop_timeout so we can wait for STOPPED status
    hook_duration = 120

    minimal_yaml_path = 'tests/test_yamls/minimal.yaml'
    yaml_config = yaml_utils.read_yaml(minimal_yaml_path)
    yaml_config['resources'] = {
        'autostop': {
            'idle_minutes': 1,
            'hook': f'echo "Hook running" && sleep {hook_duration}'
        }
    }

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as f:
        yaml_utils.dump_yaml(f.name, yaml_config)
        f.flush()

        test = smoke_tests_utils.Test(
            'test_autostopping_behaviors',
            [
                # Launch cluster with a port for endpoint testing
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} '
                f'{smoke_tests_utils.LOW_RESOURCE_ARG} {f.name} --ports 8080) && '
                f'{smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
                f'sky status -r {name} | grep UP',

                # Wait until cluster enters AUTOSTOPPING state
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.AUTOSTOPPING],
                    timeout=autostop_timeout),

                # Test 1: sky status --endpoint should work on AUTOSTOPPING cluster
                f'sky status {name} --endpoint 8080',

                # Test 2: SSH access should still work (for debugging/intervention)
                f's=$(ssh {name} "echo ssh_works" 2>&1) && echo "$s" | grep "ssh_works"',

                # Test 3: sky exec should be rejected on AUTOSTOPPING cluster
                # Verify the error message contains the specific rejection text
                f's=$(sky exec {name} "echo test" 2>&1); '
                f'echo "$s" | grep "Please wait for autostop to complete" || exit 1',

                # Verify cluster is still in AUTOSTOPPING state after tests
                f'sky status -r {name} | grep AUTOSTOPPING',

                # Wait for hook to complete and cluster to STOP
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.STOPPED],
                    timeout=autostop_timeout),
            ],
            f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud) +
            autostop_timeout,
        )
        smoke_tests_utils.run_one_test(test)


# See cloud exclusion explanations in test_autostop
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_kubernetes
@pytest.mark.no_hyperbolic
@pytest.mark.no_shadeform
@pytest.mark.no_seeweb
def test_start_preserves_autostop(generic_cloud: str):
    """Test that sky start preserves the autostop setting from the database."""
    name = smoke_tests_utils.get_cluster_name()
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    test = smoke_tests_utils.Test(
        'test_start_preserves_autostop',
        [
            # Launch cluster with autostop of 1 minute
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} -i 1 {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 1 --status',
            f'sky status -r {name} | grep UP',
            # Verify autostop is set
            f'sky status | grep {name} | grep "1m"',

            # Wait for cluster to be STOPPED from autostop
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),

            # Start the cluster without explicitly setting autostop - it should preserve the previous setting
            f'sky start -y {name}',
            # Wait for cluster to be UP
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout(generic_cloud)),
            # Verify autostop is still set (preserved from database)
            f'sky status | grep {name} | grep "1m"',

            # Wait for cluster to be STOPPED again from autostop (proving it was preserved)
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud) +
        2 * autostop_timeout,
    )
    smoke_tests_utils.run_one_test(test)


# We override the AWS config to force the cluster to relaunch, so only run the
# test on AWS.
@pytest.mark.aws
def test_launch_fast_with_cluster_changes(generic_cloud: str, tmp_path):
    name = smoke_tests_utils.get_cluster_name()
    tmp_config_path = tmp_path / 'sky.yaml'
    test = smoke_tests_utils.Test(
        'test_launch_fast_with_cluster_changes',
        [
            # Initial launch
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra {generic_cloud} --fast {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 1 --status',

            # Launch again - setup and provisioning should be skipped
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --fast tests/test_yamls/minimal.yaml) && '
            ' echo "$s" && '
            # Validate that cluster was not re-launched.
            '! echo "$s" | grep -A 1 "Launching on" | grep "is up." && '
            # Validate that setup was not re-run.
            '! echo "$s" | grep -A 1 "Running setup on" | grep "running setup" && '
            f'sky logs {name} 2 --status',

            # Copy current config as a base.
            f'cp ${{{skypilot_config.ENV_VAR_GLOBAL_CONFIG}:-~/.sky/config.yaml}} {tmp_config_path} && '
            # Set config override. This should change the cluster yaml, forcing reprovision/setup
            f'echo "aws: {{ remote_identity: test }}" >> {tmp_config_path}',
            # Launch and do full output validation. Setup/provisioning should be run.
            f's=$(SKYPILOT_DEBUG=0 {skypilot_config.ENV_VAR_GLOBAL_CONFIG}={tmp_config_path} sky launch -y -c {name} --fast tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            f'sky logs {name} 3 --status',
            f'sky status -r {name} | grep UP',
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# ------------ Test stale job ------------
@pytest.mark.no_fluidstack  # FluidStack does not support stopping instances in SkyPilot implementation
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not support stopping instances
@pytest.mark.no_kubernetes  # Kubernetes does not support stopping instances
@pytest.mark.no_slurm  # Slurm does not support stopping instances
@pytest.mark.no_vast  # This requires port opening
@pytest.mark.no_hyperbolic  # Hyperbolic only supports one GPU type per instance
@pytest.mark.no_shadeform  #Shadeform does not support stopping instances in SkyPilot implementation
def test_stale_job(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'stale_job',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} "echo hi"',
            f'sky exec {name} -d "echo start; sleep 10000"',
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=100),
            f'sky start -y {name}',
            f'sky logs {name} 1 --status',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep FAILED_DRIVER',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast
@pytest.mark.no_shadeform
@pytest.mark.aws
def test_aws_stale_job_manual_restart():
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.AWS.max_cluster_name_length())
    region = 'us-east-2'
    test = smoke_tests_utils.Test(
        'aws_stale_job_manual_restart',
        [
            smoke_tests_utils.launch_cluster_for_cloud_cmd('aws', name),
            f'sky launch -y -c {name} --infra aws/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} "echo hi"',
            f'sky exec {name} -d "echo start; sleep 10000"',
            # Stop the cluster manually.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                cmd=
                (f'id={smoke_tests_utils.AWS_GET_INSTANCE_ID.format(region=region, name_on_cloud=name_on_cloud)} && '
                 f'aws ec2 stop-instances --region {region} '
                 f'--instance-ids $id')),
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=40),
            f'sky launch -c {name} -y "echo hi"',
            f'sky logs {name} 1 --status',
            f'sky logs {name} 3 --status',
            # Ensure the skylet updated the stale job status.
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_without_matching_job(
                cluster_name=name,
                job_status=[sky.JobStatus.FAILED_DRIVER],
                timeout=events.JobSchedulerEvent.EVENT_INTERVAL_SECONDS),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast
@pytest.mark.no_shadeform
@pytest.mark.aws
def test_aws_manual_restart_recovery():
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.AWS.max_cluster_name_length())
    region = 'us-east-2'
    test = smoke_tests_utils.Test(
        'test_aws_manual_restart_recovery',
        [
            smoke_tests_utils.launch_cluster_for_cloud_cmd(
                'aws', name, skip_remote_server_check=True),
            f'sky launch -y -c {name} --infra aws/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} "echo hi"',
            f'sky autostop {name} -y -i 1',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=180),
            # Restart the cluster manually.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                cmd=(
                    f'id=`aws ec2 describe-instances --region {region} --filters '
                    f'Name=tag:ray-cluster-name,Values={name_on_cloud} '
                    f'--query Reservations[].Instances[].InstanceId '
                    f'--output text` && '
                    # Wait for the instance to be stopped before restarting.
                    f'aws ec2 wait instance-stopped --region {region} '
                    f'--instance-ids $id && '
                    # Start the instance.
                    f'aws ec2 start-instances --region {region} '
                    f'--instance-ids $id && '
                    # Wait for the instance to be running.
                    f'aws ec2 wait instance-running --region {region} '
                    f'--instance-ids $id'),
                skip_remote_server_check=True),
            # Status refresh should time out, as the restarted
            # instance would get a new IP address.
            # We should see a warning message on how to recover
            # from this state.
            # Note: We retry this command because the background status refresh
            # daemon may cause lock contention, resulting in cached status being
            # returned instead of the expected warning message.
            (f'start_time=$SECONDS; '
             f'while true; do '
             f'if (( $SECONDS - $start_time > 120 )); then '
             f'  echo "Timeout after 120 seconds waiting for Failed getting cluster status message"; exit 1; '
             f'fi; '
             f's=$(sky status -r {name}); '
             f'echo "$s"; '
             f'if echo "$s" | grep -i "Failed getting cluster status" | grep -i "sky start" | grep -i "to recover from INIT status."; then '
             f'  echo "Got expected warning message"; break; '
             f'fi; '
             f'echo "Retrying sky status -r in 10 seconds..."; '
             f'sleep 10; '
             f'done'),
            # Recover the cluster.
            f'sky start -y {name}',
            # Wait for the cluster to be up.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=300),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(
                name, skip_remote_server_check=True)),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast
@pytest.mark.no_shadeform
@pytest.mark.gcp
def test_gcp_stale_job_manual_restart():
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.GCP.max_cluster_name_length())
    zone = 'us-central1-a'
    query_cmd = (f'gcloud compute instances list --filter='
                 f'"(labels.ray-cluster-name={name_on_cloud})" '
                 f'--zones={zone} --format="value(name)"')
    stop_cmd = (f'gcloud compute instances stop --zone={zone}'
                f' --quiet $({query_cmd})')
    test = smoke_tests_utils.Test(
        'gcp_stale_job_manual_restart',
        [
            smoke_tests_utils.launch_cluster_for_cloud_cmd('gcp', name),
            f'sky launch -y -c {name} --infra gcp/*/us-central1-a {smoke_tests_utils.LOW_RESOURCE_ARG} "echo hi"',
            f'sky exec {name} -d "echo start; sleep 10000"',
            # Stop the cluster manually.
            smoke_tests_utils.run_cloud_cmd_on_cluster(name, cmd=stop_cmd),
            'sleep 40',
            f'sky launch -c {name} -y "echo hi"',
            f'sky logs {name} 1 --status',
            f'sky logs {name} 3 --status',
            # Ensure the skylet updated the stale job status.
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_without_matching_job(
                cluster_name=name,
                job_status=[sky.JobStatus.FAILED_DRIVER],
                timeout=events.JobSchedulerEvent.EVENT_INTERVAL_SECONDS)
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Check Sky's environment variables; workdir. ----------
@pytest.mark.no_fluidstack  # Requires amazon S3
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support num_nodes > 1 yet.
def test_env_check(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    total_timeout_minutes = 25 if generic_cloud == 'azure' else 15
    test = smoke_tests_utils.Test(
        'env_check',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} examples/env_check.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            # Test with only setup.
            f'sky launch -y -c {name} tests/test_yamls/test_only_setup.yaml',
            f'sky logs {name} 2 --status',
            f'sky logs {name} 2 | grep "hello world"',
        ],
        f'sky down -y {name}',
        timeout=total_timeout_minutes * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- CLI logs ----------
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet.
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic only supports one GPU type per instance
@pytest.mark.no_seeweb  # Seeweb does not support num_nodes > 1 yet.
def test_cli_logs(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    num_nodes = 2
    timestamp = time.time()
    test = smoke_tests_utils.Test('cli_logs', [
        f'sky launch -y -c {name} --infra {generic_cloud} --num-nodes {num_nodes} {smoke_tests_utils.LOW_RESOURCE_ARG} "echo {timestamp} 1"',
        f'sky exec {name} "echo {timestamp} 2"',
        f'sky exec {name} "echo {timestamp} 3"',
        f'sky exec {name} "echo {timestamp} 4"',
        f'sky logs {name} 2 --status',
        f'sky logs {name} 3 4 --sync-down',
        f'sky logs {name} * --sync-down',
        f'sky logs {name} 1 | grep "{timestamp} 1"',
        f'sky logs {name} | grep "{timestamp} 4"',
    ], f'sky down -y {name}')
    smoke_tests_utils.run_one_test(test)


# ---------- CLI logs: streaming edge cases ----------
# Exercises `sky logs <cluster> <job>` (i.e. streaming mode, not
# `--status`) against two patterns that show up routinely in ML training
# output but that prior smoke tests never covered:
#
#   1. A single log line far larger than any reasonable fixed-size scanner
#      buffer. JSON configs, dataset summaries, tensor dumps, tokenizer
#      vocabularies, and image-mode progress snapshots all easily clear
#      256 KB on one line.
#
#   2. `\r`-only progress-bar updates (tqdm / keras / rich.progress). The
#      server emits a single log "line" (server-side split is on `\n`),
#      but the client has to recognise `\r` as an in-place terminator or
#      the progress frames look hung until the bar is replaced by a
#      `\n`-terminated summary line.
#
# Clients implementing the streaming read with a fixed-size line buffer
# (e.g. Go's ``bufio.Scanner``, default 64 KB, or a hand-bounded 256 KB)
# will silently truncate or fail on case (1); clients that split only
# on `\n` will visually hang on case (2). Python's reference SDK uses
# ``iter_content`` + ``str.splitlines`` which has neither limitation, so
# historically this gap never surfaced in the OSS smoke tests.
@pytest.mark.no_hyperbolic
def test_cli_logs_streaming_long_line(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    # wc -L prints the length of the single longest line in the stream.
    # test -ge 300000 confirms the full 300 KB line survived streaming end
    # to end; grep on the bracket markers confirms the lines around it
    # weren't dropped in the process.
    test = smoke_tests_utils.Test(
        'cli_logs_streaming_long_line',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'tests/test_yamls/long_log_line.yaml',
            f'sky logs {name} 1 --status',
            f'out=$(sky logs {name} 1) && '
            f'echo "$out" | grep -q "LONG_LOG_LINE_START" && '
            f'echo "$out" | grep -q "LONG_LOG_LINE_END" && '
            f'longest=$(echo "$out" | awk \'{{ print length($0) }}\' '
            f'| sort -rn | head -1) && '
            f'test "$longest" -ge 300000',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_hyperbolic
def test_cli_logs_streaming_progress_bar(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'cli_logs_streaming_progress_bar',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'tests/test_yamls/cr_progress_bar.yaml',
            f'sky logs {name} 1 --status',
            # Every frame must reach the client (the server writes them
            # all into the log file; the client has to render them).
            f'out=$(sky logs {name} 1) && '
            f'for i in 0 1 2 3 4; do '
            f'echo "$out" | grep -q "progress-frame-$i" || exit 1; '
            f'done && '
            # And the final \n-terminated summary line comes through.
            f'echo "$out" | grep -q "PROGRESS_BAR_DONE"',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_hyperbolic
def test_cli_logs_streaming_realtime(generic_cloud: str):
    """Confirm `sky logs` is actually streaming, not buffering until exit.

    Submits a job that prints six STREAM_TICK_* lines five seconds apart
    (`python3 -u` to defeat OS-level pipe buffering), then immediately
    starts `sky logs` against it and timestamps each line as it arrives
    at the client (`while read line` instead of `awk` because `awk`
    block-buffers its stdin and would mask the very property we are
    testing). The receive timestamps of the first and last STREAM_TICK
    lines must be at least 15 seconds apart — anything smaller means
    the entire job's output landed in one burst at the end, i.e. some
    component along the path (job runner, server, or client) is buffering.

    Why this matters: the existing log smoke tests all run
    `sky logs --status` or capture output with `$(sky logs ...)` after
    the job has already finished, so they can't tell the difference
    between a real streaming pipeline and one that simply hands the
    full log file over once the job exits. A regression that breaks
    incremental streaming (e.g. a too-large server-side flush buffer)
    would look identical to the user when running `sky logs <cluster>
    <job>` mid-run — no errors, just dead air for the entire job
    runtime.
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'cli_logs_streaming_realtime',
        [
            # Provision the cluster with a no-op so the streaming job
            # below doesn't pay provisioning latency on the timing-sensitive
            # path.
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} -- "true"',
            # Submit the streaming job detached and capture its job id from
            # the submit output, then start `sky logs` immediately so we
            # are reading while the job is still running.
            f'submit_out=$(sky exec -d {name} '
            f'tests/test_yamls/streaming_logs.yaml 2>&1) && '
            f'echo "$submit_out" && '
            f'job_id=$(echo "$submit_out" | grep -oE '
            f'"Job submitted, ID: [0-9]+" | awk \'{{print $4}}\') && '
            f'sky logs {name} "$job_id" 2>&1 | '
            f'while IFS= read -r line; do '
            f'printf "%d %s\\n" "$(date +%s)" "$line"; '
            f'done > /tmp/sky-logs-streaming-timing.log && '
            f'cat /tmp/sky-logs-streaming-timing.log && '
            f'ticks=$(grep STREAM_TICK '
            f'/tmp/sky-logs-streaming-timing.log | awk \'{{print $1}}\') && '
            f'first=$(echo "$ticks" | head -1) && '
            f'last=$(echo "$ticks" | tail -1) && '
            f'spread=$((last - first)) && '
            f'echo "tick spread = $spread s" && '
            f'test "$spread" -ge 15',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.scp
def test_scp_logs():
    name = smoke_tests_utils.get_cluster_name()
    timestamp = time.time()
    test = smoke_tests_utils.Test(
        'SCP_cli_logs',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.SCP_TYPE} "echo {timestamp} 1"',
            f'sky exec {name} "echo {timestamp} 2"',
            f'sky exec {name} "echo {timestamp} 3"',
            f'sky exec {name} "echo {timestamp} 4"',
            f'sky logs {name} 2 --status',
            f'sky logs {name} 3 4 --sync-down',
            f'sky logs {name} * --sync-down',
            f'sky logs {name} 1 | grep "{timestamp} 1"',
            f'sky logs {name} | grep "{timestamp} 4"',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ------- Testing the core API --------
# Most of the core APIs have been tested in the CLI tests.
# These tests are for testing the return value of the APIs not fully used in CLI.
def test_core_api_sky_launch_exec(generic_cloud: str):
    with smoke_tests_utils.override_sky_config():
        # We need to override the sky api endpoint env if --remote-server is
        # specified, so we can run the test on the remote server.
        name = smoke_tests_utils.get_cluster_name()
        task = sky.Task(run="whoami")
        task.set_resources(
            sky.Resources(infra=generic_cloud,
                          **smoke_tests_utils.LOW_RESOURCE_PARAM))
        try:
            job_id, handle = sky.get(sky.launch(task, cluster_name=name))
            assert job_id == 1
            assert handle is not None
            assert handle.cluster_name == name
            assert str(handle.launched_resources.cloud).lower(
            ) == generic_cloud.lower()
            job_id_exec, handle_exec = sky.get(sky.exec(task,
                                                        cluster_name=name))
            assert job_id_exec == 2
            assert handle_exec is not None
            assert handle_exec.cluster_name == name
            assert str(handle_exec.launched_resources.cloud).lower(
            ) == generic_cloud.lower()
            # For dummy task (i.e. task.run is None), the job won't be submitted.
            dummy_task = sky.Task()
            job_id_dummy, _ = sky.get(sky.exec(dummy_task, cluster_name=name))
            assert job_id_dummy is None
            # Check the cluster status from the dashboard
            cluster_exist = False
            status_request_id = (
                smoke_tests_utils.get_dashboard_cluster_status_request_id())
            status_response = (
                smoke_tests_utils.get_response_from_request_id_dashboard(
                    status_request_id))
            for cluster in status_response:
                if cluster['name'] == name:
                    cluster_exist = True
                    break
            assert cluster_exist, status_response
        finally:
            sky.get(sky.down(name))


def test_cluster_labels_in_status(generic_cloud: str):
    """Test that labels in cluster YAML are stored and returned in status."""
    from sky.client import sdk
    from sky.utils.common import StatusRefreshMode

    name = smoke_tests_utils.get_cluster_name()
    expected_labels = {'test-label': 'test-value', 'project': 'smoke-test'}

    def check_labels_in_status():
        """Check that labels are present in the cluster status."""
        # Get the cluster status using SDK
        status_request_id = sdk.status([name],
                                       refresh=StatusRefreshMode.NONE,
                                       all_users=True)
        cluster_records = sdk.stream_and_get(status_request_id)

        # Find our cluster in the status
        cluster_record = None
        for cluster in cluster_records:
            if cluster.get('name') == name:
                cluster_record = cluster
                break

        assert cluster_record is not None, f'Cluster {name} not found in status'
        assert 'labels' in cluster_record, (
            'labels field missing from cluster record')
        assert cluster_record['labels'] is not None, 'labels field is None'
        assert cluster_record['labels'] == expected_labels, (
            f'Expected labels {expected_labels}, '
            f'got {cluster_record["labels"]}')

    # Create YAML with labels
    yaml_content = textwrap.dedent("""\
        resources:
          cpus: 2+
          labels:
            test-label: test-value
            project: smoke-test

        run: |
          echo "Hello from labeled cluster"
          sleep 5
        """)

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(yaml_content)
        f.flush()
        yaml_path = f.name

        test = smoke_tests_utils.Test(
            'cluster_labels_in_status',
            [
                f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {yaml_path}',
                smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                    cluster_name=name,
                    cluster_status=[sky.ClusterStatus.UP],
                    timeout=600),
                lambda: check_labels_in_status(),
            ],
            teardown=f'sky down -y {name}',
            env=smoke_tests_utils.LOW_CONTROLLER_RESOURCE_ENV,
            timeout=15 * 60,
        )
        smoke_tests_utils.run_one_test(test)


def test_cluster_job_spec(generic_cloud: str):
    """Each cluster job's task YAML and entrypoint are recorded and returned.

    Covers a YAML `sky launch` (job 1), a YAML `sky exec` with `--env`,
    `--name` and `--num-nodes` overrides (job 2) and an inline `sky exec`
    command (job 3), that the recorded YAML carries the overrides and has
    secrets redacted, and that the specs are dropped with the cluster on
    `sky down`. The file asks for 2 nodes and both submissions override it to
    1, so the cluster stays a single node.
    """
    from sky.client import sdk

    name = smoke_tests_utils.get_cluster_name()
    marker = f'spec-marker-{name}'
    override_marker = f'override-{name}'
    inline_marker = f'inline-{name}'
    renamed = f'renamed-{name}'
    secret_value = f'secret-{name}'

    def get_spec(job_id: int):
        return sdk.stream_and_get(sdk.cluster_job_spec(name, job_id))

    def check_specs():
        expected = {
            1: ('sky launch', marker),
            2: ('sky exec', override_marker),
            3: ('sky exec', inline_marker),
        }
        for job_id, (command, yaml_text) in expected.items():
            spec = get_spec(job_id)
            assert spec is not None, f'No spec recorded for job {job_id}'
            assert spec['entrypoint'].startswith(command), spec
            assert name in spec['entrypoint'], spec
            assert yaml_text in spec['task_yaml'], spec
            assert secret_value not in spec['task_yaml'], (
                f'Secret leaked into the recorded YAML of job {job_id}: '
                f'{spec["task_yaml"]}')
        assert get_spec(4) is None, 'Spec returned for a job that never ran'

        # `--num-nodes 1` on a file asking for 2, and `--name` on job 2.
        for job_id in (1, 2):
            recorded = yaml_utils.safe_load(get_spec(job_id)['task_yaml'])
            assert recorded['num_nodes'] == 1, (job_id, recorded)
        assert yaml_utils.safe_load(get_spec(2)['task_yaml'])['name'] == renamed

    def check_specs_dropped():
        assert get_spec(1) is None, 'Spec outlived the terminated cluster'

    yaml_content = textwrap.dedent(f"""\
        name: spec-file-name

        resources:
          cpus: 2+

        num_nodes: 2

        envs:
          SPEC_MARKER: {marker}

        secrets:
          SPEC_SECRET: {secret_value}

        run: |
          echo "$SPEC_MARKER"
        """)

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(yaml_content)
        f.flush()
        yaml_path = f.name

        test = smoke_tests_utils.Test(
            'cluster_job_spec',
            [
                f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --num-nodes 1 {yaml_path}',
                f'sky exec {name} --env SPEC_MARKER={override_marker} --name {renamed} --num-nodes 1 {yaml_path}',
                f'sky exec {name} "echo {inline_marker}"',
                lambda: check_specs(),
                f'sky down -y {name}',
                lambda: check_specs_dropped(),
            ],
            teardown=f'sky down -y {name}',
            env=smoke_tests_utils.LOW_CONTROLLER_RESOURCE_ENV,
            timeout=15 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# The sky launch CLI has some additional checks to make sure the cluster is up/
# restarted. However, the core API doesn't have these; make sure it still works
@pytest.mark.no_kubernetes
def test_core_api_sky_launch_fast(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    try:
        task = sky.Task(run="whoami").set_resources(
            sky.Resources(infra=generic_cloud,
                          **smoke_tests_utils.LOW_RESOURCE_PARAM))
        sky.launch(task,
                   cluster_name=name,
                   idle_minutes_to_autostop=1,
                   fast=True)
        # Sleep to let the cluster autostop
        smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
            cluster_name=name,
            cluster_status=[sky.ClusterStatus.STOPPED],
            timeout=120)
        # Run it again - should work with fast=True
        sky.launch(task,
                   cluster_name=name,
                   idle_minutes_to_autostop=1,
                   fast=True)
    finally:
        sky.down(name)


@pytest.mark.no_hyperbolic  # Hyperbolic does not support autostop and host controllers
@pytest.mark.no_seeweb  # Seeweb does not support host controllers
def test_jobs_launch_and_logs(generic_cloud: str):
    # The first `with` is to override the sky api endpoint env if --remote-server
    # is specified, so the test knows it's running on the remote server, thats
    # part of our test suite. The sky api endpoint has cache and is_api_server_local()
    # could be already cached before the first line of this test, so we need to
    # override and invalidate the cache in the first `with`.
    # The second `with` is to override the skypilot config to use the low
    # controller resource in the memory, thats part of the SDK support.
    with smoke_tests_utils.override_sky_config():
        # Use the context manager
        with skypilot_config.override_skypilot_config(
                smoke_tests_utils.LOW_CONTROLLER_RESOURCE_OVERRIDE_CONFIG):
            name = smoke_tests_utils.get_cluster_name()
            task = sky.Task(run="echo start job; sleep 30; echo end job")
            task.set_resources(
                sky.Resources(infra=generic_cloud,
                              **smoke_tests_utils.LOW_RESOURCE_PARAM))
            job_ids, handle = sky.stream_and_get(
                sky.jobs.launch(task, name=name))
            assert len(job_ids) == 1
            job_id = job_ids[0]
            assert handle is not None
            # Check the job status from the dashboard
            queue_request_id = (
                smoke_tests_utils.get_dashboard_jobs_queue_request_id())
            queue_response = (
                smoke_tests_utils.get_response_from_request_id_dashboard(
                    queue_request_id))
            # queue_v2 decoder returns (jobs, total, status_counts,
            # total_no_filter); legacy queue returned a plain list.
            jobs = queue_response[0] if isinstance(queue_response,
                                                   tuple) else queue_response
            job_exist = any(job.job_id == job_id for job in jobs)
            assert job_exist
            try:
                with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as f:
                    sky.jobs.tail_logs(job_id=job_id, output_stream=f)
                    f.seek(0)
                    content = f.read()
                    assert content.count('start job') == 1
                    assert content.count('end job') == 1
            finally:
                sky.jobs.cancel(job_ids=[job_id])


# ---------- Testing YAML Specs ----------
# Our sky storage requires credentials to check the bucket existence when
# loading a task from the yaml file, so we cannot make it a unit test.
class TestYamlSpecs:
    # TODO(zhwu): Add test for `to_yaml_config` for the Storage object.
    #  We should not use `examples/storage_demo.yaml` here, since it requires
    #  users to ensure bucket names to not exist and/or be unique.
    _TEST_YAML_PATHS = [
        'examples/minimal.yaml', 'examples/managed_job.yaml',
        'examples/using_file_mounts.yaml', 'examples/resnet_app.yaml',
        'examples/multi_hostname.yaml'
    ]

    def _is_dict_subset(self, d1, d2):
        """Check if d1 is the subset of d2."""
        for k, v in d1.items():
            if k not in d2:
                if isinstance(v, list) or isinstance(v, dict):
                    assert len(v) == 0, (k, v)
                else:
                    assert False, (k, v)
            elif isinstance(v, dict):
                assert isinstance(d2[k], dict), (k, v, d2)
                self._is_dict_subset(v, d2[k])
            elif isinstance(v, str):
                if k == 'accelerators':
                    resources = sky.Resources()
                    resources._set_accelerators(v, None)
                    assert resources.accelerators == d2[k], (k, v, d2)
                else:
                    assert v.lower() == d2[k].lower(), (k, v, d2[k])
            else:
                assert v == d2[k], (k, v, d2[k])

    def _check_equivalent(self, yaml_path):
        """Check if the yaml is equivalent after load and dump again."""
        origin_task_config = yaml_utils.read_yaml(yaml_path)

        task = sky.Task.from_yaml(yaml_path)
        new_task_config = task.to_yaml_config()
        # d1 <= d2
        print(origin_task_config, new_task_config)
        self._is_dict_subset(origin_task_config, new_task_config)

    def test_load_dump_yaml_config_equivalent(self):
        """Test if the yaml config is equivalent after load and dump again."""
        pathlib.Path('~/datasets').expanduser().mkdir(exist_ok=True)
        pathlib.Path('~/tmpfile').expanduser().touch()
        pathlib.Path('~/.ssh').expanduser().mkdir(exist_ok=True)
        pathlib.Path('~/.ssh/id_rsa.pub').expanduser().touch()
        pathlib.Path('~/tmp-workdir').expanduser().mkdir(exist_ok=True)
        pathlib.Path('~/Downloads/tpu').expanduser().mkdir(parents=True,
                                                           exist_ok=True)
        for yaml_path in self._TEST_YAML_PATHS:
            self._check_equivalent(yaml_path)


# ---------- Testing Multiple Accelerators ----------
@pytest.mark.no_vast  # Vast has low availability for K80 GPUs
@pytest.mark.no_shadeform  # Shadeform does not support K80 GPUs
@pytest.mark.no_fluidstack  # Fluidstack does not support K80 gpus for now
@pytest.mark.no_paperspace  # Paperspace does not support K80 gpus
@pytest.mark.no_nebius  # Nebius does not support K80s
@pytest.mark.no_hyperbolic  # Hyperbolic only supports one GPU type per instance
@pytest.mark.no_seeweb  # Seeweb does not support K80s
def test_multiple_accelerators_ordered():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'multiple-accelerators-ordered',
        [
            f'sky launch -y -c {name} tests/test_yamls/test_multiple_accelerators_ordered.yaml | grep "Using user-specified accelerators list"',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Vast has low availability for T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not support T4 GPUs
@pytest.mark.no_fluidstack  # Fluidstack has low availability for T4 GPUs
@pytest.mark.no_paperspace  # Paperspace does not support T4 GPUs
@pytest.mark.no_nebius  # Nebius does not support T4 GPUs
@pytest.mark.no_hyperbolic  # Hyperbolic only supports one GPU type per instance
@pytest.mark.no_seeweb  # Seeweb does not support T4
def test_multiple_accelerators_ordered_with_default():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'multiple-accelerators-ordered',
        [
            f'sky launch -y -c {name} tests/test_yamls/test_multiple_accelerators_ordered_with_default.yaml | grep "Using user-specified accelerators list"',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky status {name} | grep spot',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Vast has low availability for T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not support T4 GPUs
@pytest.mark.no_fluidstack  # Fluidstack has low availability for T4 GPUs
@pytest.mark.no_paperspace  # Paperspace does not support T4 GPUs
@pytest.mark.no_nebius  # Nebius does not support T4 GPUs
@pytest.mark.no_hyperbolic  # Hyperbolic only supports one GPU type per instance
@pytest.mark.no_seeweb  # Seeweb does not support T4
def test_multiple_accelerators_unordered():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'multiple-accelerators-unordered',
        [
            f'sky launch -y -c {name} tests/test_yamls/test_multiple_accelerators_unordered.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Vast has low availability for T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not support T4 GPUs
@pytest.mark.no_fluidstack  # Fluidstack has low availability for T4 GPUs
@pytest.mark.no_paperspace  # Paperspace does not support T4 GPUs
@pytest.mark.no_nebius  # Nebius does not support T4 GPUs
@pytest.mark.no_hyperbolic  # Hyperbolic only supports one GPU type per instance
@pytest.mark.no_seeweb  # Seeweb does not support T4
def test_multiple_accelerators_unordered_with_default():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'multiple-accelerators-unordered-with-default',
        [
            f'sky launch -y -c {name} tests/test_yamls/test_multiple_accelerators_unordered_with_default.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky status {name} | grep spot',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Requires other clouds to be enabled
@pytest.mark.no_fluidstack  # Requires other clouds to be enabled
@pytest.mark.no_hyperbolic  # Requires other clouds to be enabled
@pytest.mark.no_shadeform  # Requires other clouds to be enabled
@pytest.mark.no_seeweb  # Requires other clouds to be enabled
def test_multiple_resources():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'multiple-resources',
        [
            f'sky launch -y -c {name} tests/test_yamls/test_multiple_resources.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.fixture(scope='session')
def unreachable_context():
    """Setup the kubernetes context for the test.

    This fixture will copy the kubeconfig file and inject an unreachable context
    to it. So this must be session scoped that the kubeconfig is modified before
    the local API server starts.
    """
    if smoke_tests_utils.is_non_docker_remote_api_server():
        yield
        return
    # Get kubeconfig path from environment variable or use default
    kubeconfig_path = os.environ.get('KUBECONFIG',
                                     os.path.expanduser('~/.kube/config'))
    if not os.path.exists(kubeconfig_path):
        yield
        return
    import shutil

    # Create a temp kubeconfig
    temp_kubeconfig = tempfile.NamedTemporaryFile(delete=False, suffix='.yaml')
    shutil.copy(kubeconfig_path, temp_kubeconfig.name)
    original_kubeconfig = os.environ.get('KUBECONFIG')
    os.environ['KUBECONFIG'] = temp_kubeconfig.name

    free_port = common_utils.find_free_port(30000)
    unreachable_name = '_unreachable_context_'
    subprocess.run(
        'kubectl config set-cluster unreachable-cluster '
        f'--server=https://127.0.0.1:{free_port} && '
        'kubectl config set-credentials unreachable-user '
        '--token="aQo=" && '
        'kubectl config set-context ' + unreachable_name + ' '
        '--cluster=unreachable-cluster --user=unreachable-user && '
        # Restart the API server to pick up kubeconfig change
        # TODO(aylei): There is a implicit API server restart before starting
        # smoke tests in CI pipeline. We should move that to fixture to make
        # the test coherent.
        # Run sky check after restart to populate the enabled clouds cache
        # synchronously, avoiding race with the background on-boot check.
        'sky api stop || true && sky api start && sky check kubernetes',
        shell=True,
        check=True)

    yield unreachable_name

    # Clean up
    if original_kubeconfig:
        os.environ['KUBECONFIG'] = original_kubeconfig
    else:
        os.environ.pop('KUBECONFIG', None)
    os.unlink(temp_kubeconfig.name)


@pytest.mark.kubernetes
@pytest.mark.no_dependency
def test_kubernetes_context_failover(unreachable_context):
    """Test if the kubernetes context failover works.

    This test requires two kubernetes clusters:
    - kind-skypilot: the local cluster with mock labels for 8 H100 GPUs.
    - another accessible cluster: with enough CPUs
    To start the first cluster, run:
      sky local up
      # Add mock label for accelerator
      kubectl label node --overwrite skypilot-control-plane skypilot.co/accelerator=h100 --context kind-skypilot
      # Patch accelerator capacity
      kubectl patch node skypilot-control-plane --subresource=status -p '{"status": {"capacity": {"nvidia.com/gpu": "8"}}}' --context kind-skypilot
      # Add a new namespace to test the handling of namespaces
      kubectl create namespace test-namespace --context kind-skypilot
      # Set the namespace to test-namespace
      kubectl config set-context kind-skypilot --namespace=test-namespace --context kind-skypilot
    """
    if smoke_tests_utils.is_non_docker_remote_api_server():
        pytest.skip('Skipping test because the Kubernetes configs and '
                    'credentials are located on the remote API server '
                    'and not the machine where the test is running')

    # Get context that is not kind-skypilot
    contexts = subprocess.check_output('kubectl config get-contexts -o name',
                                       shell=True).decode('utf-8').split('\n')
    assert unreachable_context in contexts, (
        'unreachable_context should be initialized in the fixture')
    context = [
        context for context in contexts
        if (context != 'kind-skypilot' and context != unreachable_context)
    ][0]
    # Test unreachable context and non-existing context do not break failover
    config = textwrap.dedent(f"""\
    kubernetes:
      allowed_contexts:
        - {context}
        - {unreachable_context}
        - _nonexist_
        - kind-skypilot
    """)
    with tempfile.NamedTemporaryFile(delete=True) as f:
        f.write(config.encode('utf-8'))
        f.flush()
        name = smoke_tests_utils.get_cluster_name()
        test = smoke_tests_utils.Test(
            'kubernetes-context-failover',
            [
                # Check if kind-skypilot is provisioned with H100 annotations already
                'NODE_INFO=$(kubectl get nodes -o yaml --context kind-skypilot) && '
                'echo "$NODE_INFO" | grep nvidia.com/gpu | grep 8 && '
                'echo "$NODE_INFO" | grep skypilot.co/accelerator | grep h100 || '
                '{ echo "kind-skypilot does not exist '
                'or does not have mock labels for GPUs. Check the instructions in '
                'tests/test_smoke.py::test_kubernetes_context_failover." && exit 1; }',
                # Check namespace for kind-skypilot is test-namespace
                'kubectl get namespaces --context kind-skypilot | grep test-namespace || '
                '{ echo "Should set the namespace to test-namespace for kind-skypilot. Check the instructions in '
                'tests/test_smoke.py::test_kubernetes_context_failover." && exit 1; }',
                'output=$(sky gpus list --infra kubernetes/kind-skypilot) && echo "$output" && echo "$output" | grep H100 | grep "1, 2, 4, 8"',
                # Get contexts and set current context to the other cluster that is not kind-skypilot
                f'kubectl config use-context {context}',
                # H100 should not be in the current context
                f'output=$(sky gpus list --infra kubernetes/{context}) && echo "$output" && ! echo "$output" | grep H100',
                # H100 should be displayed as long as it is available in one of the contexts
                'output=$(sky gpus list --infra kubernetes) && echo "$output" && echo "$output" | grep H100',
                f'sky launch -y -c {name}-1 --cpus 1 --infra kubernetes echo hi',
                f'sky logs {name}-1 --status',
                # It should be launched not on kind-skypilot
                f'sky status -v {name}-1 | grep "{context}"',
                f'! sky exec {name}-1 ls /home/sky/.kube',
                f"sky logs {name}-1 2 | grep \"'/home/sky/.kube': No such file or directory\"",
                # Test failure for launching H100 on other cluster
                f'sky launch -y -c {name}-2 --gpus H100 --cpus 1 --infra kubernetes/{context} echo hi && exit 1 || true',
                # Test failover
                f'sky launch -y -c {name}-3 --gpus H100 --cpus 1 --infra kubernetes echo hi',
                f'sky logs {name}-3 --status',
                f'! sky exec {name}-3 ls /home/sky/.kube',
                f"sky logs {name}-3 2 | grep \"'/home/sky/.kube': No such file or directory\"",
                # Test pods
                f'kubectl get pods --context kind-skypilot | grep "{name}-3"',
                # It should be launched on kind-skypilot
                f'sky status -v {name}-3 | grep "kind-skypilot"',
                # Should be 7 free GPUs
                f'output=$(sky gpus list --infra kubernetes/kind-skypilot) && echo "$output" && echo "$output" | grep H100 | grep "  7"',
                # Remove the line with "kind-skypilot"
                f'sed -i "/kind-skypilot/d" {f.name}',
                f'export KUBECONFIG={f.name}',
                # Test failure for launching on unreachable context
                f'kubectl config use-context {unreachable_context}',
                f'sky launch -y -c {name}-4 --gpus H100 --cpus 1 --infra kubernetes/{unreachable_context} echo hi && exit 1 || true',
                # Test failover from unreachable context
                f'sky launch -y -c {name}-5 --cpus 1 --infra kubernetes echo hi',
                f'! sky exec {name}-5 ls /home/sky/.kube',
                f"sky logs {name}-5 2 | grep \"'/home/sky/.kube': No such file or directory\"",
                # switch back to kind-skypilot where GPU cluster is launched
                f'kubectl config use-context kind-skypilot',
                # test if sky status-kubernetes shows H100
                f'sky status-kubernetes | grep H100 || '
                '{ echo "sky status-kubernetes does not show H100." && exit 1; }',
            ],
            f'sky down -y {name}-1 {name}-3 {name}-5',
            env={
                skypilot_config.ENV_VAR_GLOBAL_CONFIG: f.name,
                constants.SKY_API_SERVER_URL_ENV_VAR:
                    sky.server.common.get_server_url()
            },
        )
        # A remote API server ignores allowed_contexts in a client's config,
        # so set it on the server for the duration of the test.
        original_server_config = None
        if smoke_tests_utils.is_docker_remote_api_server():
            original_server_config = smoke_tests_utils.get_api_server_config()
            server_config = copy.deepcopy(original_server_config)
            server_config.setdefault('kubernetes', {})['allowed_contexts'] = [
                context, unreachable_context, '_nonexist_', 'kind-skypilot'
            ]
            smoke_tests_utils.update_api_server_config(server_config)
        try:
            smoke_tests_utils.run_one_test(test)
        finally:
            if original_server_config is not None:
                smoke_tests_utils.update_api_server_config(
                    original_server_config)


@pytest.mark.kubernetes
@pytest.mark.no_remote_server
@pytest.mark.no_dependency
def test_debug_dump_unreachable_context_fast_fail(unreachable_context):
    """Debug dump must fast-fail on a dead kube context.

    With an unreachable context in allowed_contexts, the dump must (a)
    complete within a hard wall-clock ceiling -- without fast-fail each dead
    context stacked unbounded probe/exec timeouts -- and (b) still contain
    the live cluster's data plus an explicit reachable:false marker for
    the dead context, so fast-failing never silently drops resources.

    The cluster-on-a-dead-context path (skylet-log and managed-jobs
    gating) can't be built in CI -- a launch on a dead context fails -- and
    is pinned by unit tests instead (test_debug_utils.py).

    Marked no_remote_server: the fixture injects the dead context into the
    kubeconfig on the machine running the test, but against a remote API
    server the kubeconfig the server reads lives elsewhere, so the injected
    context never reaches existing_allowed_contexts() and no marker is dumped.
    """
    if unreachable_context is None:
        pytest.skip('No kubeconfig available to inject the dead context into')

    live_context = subprocess.check_output('kubectl config current-context',
                                           shell=True).decode('utf-8').strip()
    config = textwrap.dedent(f"""\
    kubernetes:
      allowed_contexts:
        - {live_context}
        - {unreachable_context}
    """)
    name = smoke_tests_utils.get_cluster_name()
    dump_prefix = f'/tmp/{name}-dump'
    with tempfile.NamedTemporaryFile(delete=True) as f:
        f.write(config.encode('utf-8'))
        f.flush()
        test = smoke_tests_utils.Test(
            'debug_dump_unreachable_context_fast_fail',
            [
                f'sky launch -y -c {name} --cpus 1 '
                f'--infra kubernetes/{live_context} echo hi',
                # The ceiling. Generous for a healthy dump (typically well
                # under a minute here); far below what unbounded kubectl /
                # credential-probe timeouts against the dead context stack
                # up to. Asserted via $SECONDS rather than GNU timeout so
                # the step also runs on macOS dev machines; a fully hung
                # dump is still bounded by the Test-level timeout.
                f'start=$SECONDS && sky debug-dump --recent-minutes 5 '
                f'--output {dump_prefix}.zip && '
                'elapsed=$((SECONDS - start)) && '
                'echo "dump took ${elapsed}s" && [ "$elapsed" -lt 300 ]',
                f'test -f {dump_prefix}.zip',
                f'unzip -o {dump_prefix}.zip -d {dump_prefix}',
                # Live cluster data is intact.
                f'test -f {dump_prefix}/debug_dump_*/clusters/{name}/'
                'cluster_info.json',
                # The dead context is present and explicitly marked
                # unreachable rather than silently missing.
                f'grep -r \'"reachable": false\' '
                f'{dump_prefix}/debug_dump_*/kubernetes_contexts/',
            ],
            f'sky down -y {name}; rm -rf {dump_prefix} {dump_prefix}.zip',
            env={
                skypilot_config.ENV_VAR_GLOBAL_CONFIG: f.name,
                constants.SKY_API_SERVER_URL_ENV_VAR:
                    sky.server.common.get_server_url()
            },
            timeout=15 * 60,
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_launch_image_pull_back_off():
    """The launch error message for an unresolvable image must contain the
    Kubernetes failure reason (ImagePullBackOff or ErrImagePull), not the
    bare CrashLoopBackOff text from an older code path.

    Regression test for the truthful-launching-reason refactor in
    _inspect_pod_status / _get_pod_pending_reason."""
    name = smoke_tests_utils.get_cluster_name() + '-pull-fail'
    image = 'nonexistent-registry.invalid/sky/missing:bad-tag'
    test = smoke_tests_utils.Test(
        'launch_image_pull_back_off',
        [
            # Launch into Kubernetes with an unresolvable image. We expect
            # the launch to fail and stderr to contain the kubelet's pull
            # failure reason. `|| true` lets us capture the failure exit
            # code without aborting the script; we grep its stderr next.
            f'OUT=$(sky launch -y -c {name} --infra kubernetes '
            f'--image-id docker:{image} '
            f'-- echo hi 2>&1) || true; '
            f'echo "$OUT" | grep -E "ImagePullBackOff|ErrImagePull" || '
            f'(echo "Expected ImagePullBackOff/ErrImagePull in launch '
            f'output; got:" && echo "$OUT" && exit 1)',
        ],
        teardown=f'sky down -y {name} || true',
        timeout=smoke_tests_utils.get_timeout('kubernetes'),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_launch_create_container_config_error():
    """The launch error for a pod referencing a non-existent ConfigMap/Secret
    must surface CreateContainerConfigError (or CreateContainerError on some
    k8s versions -- both indicate the same root cause)."""
    name = smoke_tests_utils.get_cluster_name() + '-cfg-err'
    yaml_body = textwrap.dedent("""\
        resources:
          cloud: kubernetes
          cpus: 1
        config:
          kubernetes:
            pod_config:
              spec:
                containers:
                  - name: ray-node
                    envFrom:
                      - secretRef:
                          name: this-secret-definitely-does-not-exist
        run: echo hi
        """)
    test = smoke_tests_utils.Test(
        'launch_create_container_config_error',
        [
            f'cat > /tmp/{name}.yaml <<\'EOF\'\n{yaml_body}EOF',
            f'OUT=$(sky launch -y -c {name} /tmp/{name}.yaml 2>&1) || true; '
            f'echo "$OUT" | grep -E "CreateContainer(Config)?Error" || '
            f'(echo "Expected CreateContainer(Config)?Error in launch '
            f'output; got:" && echo "$OUT" && exit 1)',
            f'rm -f /tmp/{name}.yaml',
        ],
        teardown=f'sky down -y {name} || true; rm -f /tmp/{name}.yaml',
        timeout=smoke_tests_utils.get_timeout('kubernetes'),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
@pytest.mark.no_remote_server
@pytest.mark.no_dependency  # Restarts the API server.
def test_kubernetes_paused_launch_tries_each_context_once():
    """A launch that pauses and then fails in every context ends.

    The init container outlasts the 60s after which a launch pauses for pods
    that are slow to start. The main image cannot be pulled, so the launch
    fails once it resumes, and fails over to the other context.
    """
    name = smoke_tests_utils.get_cluster_name()
    contexts = [f'{name}-ctx-a', f'{name}-ctx-b']
    # Two names for the current context.
    kubeconfig = json.loads(
        subprocess.check_output(
            'kubectl config view --raw --flatten --minify -o json', shell=True))
    context = kubeconfig['contexts'][0]['context']
    kubeconfig['contexts'] = [{'name': c, 'context': context} for c in contexts]
    kubeconfig['current-context'] = contexts[0]
    task_yaml = textwrap.dedent("""\
        resources:
          infra: kubernetes
          cpus: 1
          image_id: docker:nonexistent-registry.invalid/sky/missing:bad-tag
        config:
          kubernetes:
            pod_config:
              spec:
                initContainers:
                  - name: slow-init
                    image: busybox:1.36
                    command: ['sleep', '90']
        run: echo hi
        """)
    original_kubeconfig = os.environ.get('KUBECONFIG')
    restore_kubeconfig = ('unset KUBECONFIG' if original_kubeconfig is None else
                          f'export KUBECONFIG={original_kubeconfig}')
    with tempfile.TemporaryDirectory() as tmp_dir:
        kubeconfig_path = os.path.join(tmp_dir, 'kubeconfig')
        with open(kubeconfig_path, 'w', encoding='utf-8') as f:
            json.dump(kubeconfig, f)
        os.chmod(kubeconfig_path, 0o600)
        yaml_path = os.path.join(tmp_dir, 'task.yaml')
        with open(yaml_path, 'w', encoding='utf-8') as f:
            f.write(task_yaml)
        log_path = os.path.join(tmp_dir, 'launch.log')
        test = smoke_tests_utils.Test(
            'kubernetes-paused-launch-tries-each-context-once',
            [
                f'{smoke_tests_utils.SKY_API_RESTART} && sky check kubernetes',
                # `timeout` exits with 124 if the launch does not end.
                f'timeout 900 sky launch -y -c {name} {yaml_path} '
                f'> {log_path} 2>&1; rc=$?; cat {log_path}; '
                'echo "exit code: $rc"; [ $rc -ne 0 ] && [ $rc -ne 124 ]',
                # One pause per context.
                f'n=$(grep -c "Pods are scheduled and starting" {log_path}); '
                'echo "pauses: $n"; [ "$n" -eq 2 ]',
                # The error covers both contexts.
                f'grep "tried 2 infra" {log_path}',
            ],
            # The steps share a shell, so the restarted API server gets the
            # original kubeconfig.
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}', restore_kubeconfig,
                smoke_tests_utils.RESTORE_API_SERVER_CONFIG,
                'sky check kubernetes'),
            env={'KUBECONFIG': kubeconfig_path},
            config_dict={'kubernetes': {
                'allowed_contexts': contexts
            }},
            timeout=20 * 60,
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
@pytest.mark.no_dependency
def test_kubernetes_get_nodes():
    """Test the correctness of get_kubernetes_nodes,
    as we parse the JSON ourselves and not using the Kubernetes Python client deserializer.
    """
    if smoke_tests_utils.is_non_docker_remote_api_server():
        pytest.skip('Skipping test because the Kubernetes configs and '
                    'credentials are located on the remote API server '
                    'and not the machine where the test is running')
    from sky.adaptors import kubernetes
    from sky.provision.kubernetes import utils as kubernetes_utils

    nodes = kubernetes_utils.get_kubernetes_nodes(context=None)
    preloaded_nodes = kubernetes.core_api().list_node().items

    for node, preloaded_node in zip(nodes, preloaded_nodes):
        assert node.metadata.name == preloaded_node.metadata.name
        assert node.metadata.labels == preloaded_node.metadata.labels

        assert node.status.allocatable == preloaded_node.status.allocatable
        assert node.status.capacity == preloaded_node.status.capacity
        node_addresses = [{
            'type': addr.type,
            'address': addr.address
        } for addr in node.status.addresses]
        preloaded_addresses = [{
            'type': addr.type,
            'address': addr.address
        } for addr in preloaded_node.status.addresses]
        assert node_addresses == preloaded_addresses


@pytest.mark.kubernetes
@pytest.mark.resource_heavy
@pytest.mark.no_dependency
def test_kubernetes_allowed_nodes():
    """Test that allowed_nodes config filters discovery and scheduling.

    This test requires a multi-node Kubernetes cluster (runs on EKS/GKE
    resource_heavy queue). It:
    1. Picks one node from the cluster as the "allowed" node
    2. Launches with allowed_nodes.names restricting to that node
    3. Verifies the pod landed on the allowed node
    """
    if smoke_tests_utils.is_non_docker_remote_api_server():
        pytest.skip('Skipping test because the Kubernetes configs and '
                    'credentials are located on the remote API server '
                    'and not the machine where the test is running')

    # Get node names directly from kubectl (independent of SkyPilot config,
    # which the test framework may override via SKYPILOT_GLOBAL_CONFIG).
    result = subprocess.run(
        ['kubectl', 'get', 'nodes', '-o', 'jsonpath={.items[*].metadata.name}'],
        capture_output=True,
        text=True,
        check=False)
    if result.returncode != 0:
        pytest.skip(f'kubectl failed: {result.stderr}')
    node_names = result.stdout.strip().split()
    if len(node_names) < 2:
        pytest.skip('Need at least 2 nodes for allowed_nodes test')

    allowed_node = node_names[0]
    name = smoke_tests_utils.get_cluster_name()

    test = smoke_tests_utils.Test(
        'kubernetes_allowed_nodes',
        [
            # Launch with the allowed_nodes config (config_dict is
            # automatically overlaid via override_sky_config and sent
            # to the API server with each request).
            f'sky launch -y -c {name}'
            f' --infra kubernetes --cpus 0.5 --memory 1'
            f' -- echo "hello from allowed node"',
            f'sky logs {name} 1 --status',
            # Verify the pod landed on the allowed node. We query by
            # the annotation (which has the exact cluster name, unlike
            # the label which includes a hash suffix) across all
            # namespaces.
            f'POD_NODE=$(kubectl get pods --all-namespaces -o'
            f' jsonpath=\'{{range .items[*]}}'
            f'{{.metadata.annotations.skypilot-cluster-name}}'
            f' {{.spec.nodeName}}{{\"\\n\"}}{{end}}\''
            f' | grep "^{name} " | awk \'{{print $2}}\') &&'
            f' echo "Pod landed on: $POD_NODE" &&'
            f' [ "$POD_NODE" = "{allowed_node}" ]',
        ],
        teardown=f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout('kubernetes'),
        # Use config_dict to overlay allowed_nodes into the active
        # config via the standard override_sky_config mechanism.
        config_dict={
            'kubernetes': {
                'allowed_nodes': {
                    'names': [allowed_node]
                }
            }
        },
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_aws
@pytest.mark.no_gcp
@pytest.mark.no_nebius
@pytest.mark.no_lambda_cloud
@pytest.mark.no_runpod
@pytest.mark.no_azure
def test_kubernetes_slurm_show_gpus(generic_cloud: str):
    assert generic_cloud in ('kubernetes', 'slurm')

    def _gpu_check(verbose: bool) -> str:
        verbose_flag = ' -v' if verbose else ''
        # NOTE: For now, -v is a NOP for Kubernetes.
        return (
            f's=$(SKYPILOT_DEBUG=0 sky gpus list --infra {generic_cloud}{verbose_flag}) && '
            'echo "$s" && '
            # Verify either:
            # 1. We have at least one GPU entry with utilization info
            #    Match pattern: "<GPU_TYPE>  <qty>  <X> of <Y> free"
            #    Example      :    H100   1, 2, 4, 8   16 of 16 free
            # OR
            # 2. The cluster has no GPUs, and the expected message is shown
            '(echo "$s" | grep -A 1 "REQUESTABLE_QTY_PER_NODE" | '
            'grep -E "^[A-Z0-9]+[[:space:]]+[0-9, ]+[[:space:]]+[0-9]+ of [0-9]+ free" || '
            'echo "$s" | grep "No GPUs found in")')

    test = smoke_tests_utils.Test(
        'kubernetes_show_gpus',
        [_gpu_check(verbose=False),
         _gpu_check(verbose=True)],
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_kubernetes
@pytest.mark.no_slurm
def test_gpus_list(generic_cloud: str):
    # Check that output contains GPU table headers and common GPU types
    check_cmd = ('echo "$s" && '
                 'echo "$s" | grep "COMMON_GPU" && '
                 'echo "$s" | grep "AVAILABLE_QUANTITIES" && '
                 'echo "$s" | grep -E "A100|H100|H200|L4|T4|B200"')
    test = smoke_tests_utils.Test(
        'gpus_list',
        [
            (f's=$(SKYPILOT_DEBUG=0 sky gpus list --infra {generic_cloud}) && '
             f'{check_cmd}'),
            (f's=$(SKYPILOT_DEBUG=0 sky gpus list --infra {generic_cloud} --all) && '
             f'{check_cmd}'),
        ],
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_seeweb  # Seeweb fails to provision resources
def test_launch_and_exec_async(generic_cloud: str):
    """Test if the launch and exec commands work correctly with --async."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'launch_and_exec_async',
        [
            f'sky launch -c {name} --infra {generic_cloud} -y --async',
            # Async exec.
            f'sky exec {name} echo --async',
            # Async exec and cancel immediately.
            (f's=$(sky exec {name} echo --async) && '
             'echo "$s" && '
             'cancel_cmd=$(echo "$s" | grep "To cancel the request" | '
             'sed -E "s/.*run: (sky api cancel .*).*/\\1/") && '
             'echo "Extracted cancel command: $cancel_cmd" && '
             '$cancel_cmd'),
            # Wait for cluster to be UP before sync exec.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=300),
            # Sync exec must succeed after command end.
            (
                f's=$(sky exec {name} echo) && echo "$s" && '
                'echo "===check exec output===" && '
                'job_id=$(echo "$s" | grep "Job submitted, ID:" | '
                'sed -E "s/.*Job submitted, ID: ([0-9]+).*/\\1/") && '
                f'sky logs {name} $job_id --status | grep "SUCCEEDED" && '
                # If job_id is 1, async_job_id will be 2, and vice versa.
                'async_job_id=$((3-job_id)) && '
                f'echo "===check async job===" && echo "Job ID: $async_job_id" && '
                # Wait async job to succeed.
                f'{smoke_tests_utils.get_cmd_wait_until_job_status_succeeded(name, "$async_job_id")}'
            ),
            # Cluster must be UP since the sync exec has been completed.
            f'sky status {name} | grep "UP"',
            # The cancelled job should not be scheduled, the job ID 3 is just
            # not exist.
            f'! sky logs {name} 3 --status | grep "SUCCEEDED"',
        ],
        teardown=f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud))
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_hyperbolic  # Hyperbolic fails to provision resources
@pytest.mark.no_kubernetes  # Kubernetes runs to UP state too fast
@pytest.mark.no_shadeform  # Shadeform instances can't be deleted immediately after launch
def test_cancel_launch_and_exec_async(generic_cloud: str):
    """Test if async launch and exec commands work correctly when cluster is shutdown"""
    name = smoke_tests_utils.get_cluster_name()

    wait_cmd = smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
        name, [sky.ClusterStatus.INIT], 30)
    # This test need cluster to be in INIT state, so that job will be cancelled,
    # so we need to reduce the waiting time for the cluster to avoid it goes to UP state
    wait_cmd = wait_cmd.replace('sleep 10', 'sleep 1')
    test = smoke_tests_utils.Test(
        'cancel_launch_and_exec_async', [
            f'sky launch -c {name} -y --infra {generic_cloud} --async',
            (f's=$(sky exec {name} echo --async) && '
             'echo "$s" && '
             'logs_cmd=$(echo "$s" | grep "Check logs with" | '
             'sed -E "s/.*with: (sky api logs .*).*/\\1/") && '
             'echo "Extracted logs command: $logs_cmd" && '
             f'{wait_cmd} && '
             f'sky down -y {name} && '
             'log_output=$(eval $logs_cmd || true) && '
             'echo "===logs===" && echo "$log_output" && '
             'echo "$log_output" | grep "cancelled"'),
        ],
        teardown=f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud))
    smoke_tests_utils.run_one_test(test)


# Regression: a launch interrupted after its pods are Running but before the
# SkyPilot runtime is set up leaves the DB with the bare pre-provision handle
# (no cached IPs). A status refresh must not promote such a cluster to UP:
# `sky exec`/ssh would fail with ClusterNotUpError and plain `sky start`
# would no-op ("already up"). It must stay INIT so `sky start` can recover it.
# Kubernetes-only: pods report Running long before runtime setup finishes,
# which is the window this race needs.
@pytest.mark.kubernetes
def test_status_refresh_keeps_interrupted_launch_init(generic_cloud: str):
    del generic_cloud  # Kubernetes-specific.
    name = smoke_tests_utils.get_cluster_name()
    req_file = f'/tmp/{name}.req'
    # Capture the async launch's request id so we can cancel it mid-flight.
    launch = (f'req=$(sky launch -c {name} --infra kubernetes '
              f'{smoke_tests_utils.LOW_RESOURCE_ARG} -y --async '
              f'| grep -oE \'request: [0-9a-f-]+\' | head -1 | '
              f'awk \'{{print $2}}\'); '
              f'echo "captured request id: $req"; test -n "$req"; '
              f'echo "$req" > {req_file}')
    # 'Pod is up.' is logged when provisioning finishes and runtime setup
    # starts; from here until the completed handle is persisted, the DB holds
    # the bare handle while the pod is Running.
    wait_runtime_setup = (
        f'req=$(cat {req_file}); start=$SECONDS; '
        f'until sky api logs "$req" --no-follow 2>&1 | '
        f'grep -q "Pod is up."; do '
        f'  if [ $((SECONDS - start)) -gt 480 ]; then '
        f'    echo "timed out waiting for runtime setup to start"; '
        f'    sky api status -a "$req"; exit 1; '
        f'  fi; '
        f'  sleep 2; '
        f'done; echo "runtime setup started"')
    # Interrupt the launch and wait for the worker to actually die, so the
    # per-cluster lock is released and the refresh below really evaluates
    # (instead of timing out on the lock and returning the cached record).
    cancel = (f'req=$(cat {req_file}); sky api cancel "$req" -y; '
              f'start=$SECONDS; '
              f'until sky api status -a "$req" | grep -qw CANCELLED; do '
              f'  if [ $((SECONDS - start)) -gt 120 ]; then '
              f'    echo "timed out waiting for cancellation"; '
              f'    sky api status -a "$req"; exit 1; '
              f'  fi; '
              f'  sleep 2; '
              f'done; echo "request cancelled"')
    test = smoke_tests_utils.Test(
        'status_refresh_keeps_interrupted_launch_init',
        [
            launch,
            wait_runtime_setup,
            cancel,
            # Force a refresh (same code path as the status refresh daemon):
            # the pod is Running but the handle has no cached IPs, so the
            # cluster must stay INIT. Pre-fix, the row shows UP here.
            f's=$(sky status -r {name}); echo "$s"; '
            f'echo "$s" | grep {name} | grep INIT',
            # INIT is recoverable with a plain `sky start` (the hint the CLI
            # gives for INIT clusters); a false UP is not, since `sky start`
            # no-ops on UP clusters.
            f'sky start -y {name}',
            f'sky status {name} | grep UP',
            f'sky exec {name} \'echo recovered\'',
            f'sky logs {name} 1 --status | grep SUCCEEDED',
            # Direct ssh exercises the ssh config that `sky status` writes,
            # which the bare handle used to break.
            f's=$(ssh {name} \'echo ssh_works\' 2>&1) && '
            f'echo "$s" | grep ssh_works',
        ],
        teardown=(f'req=$(cat {req_file} 2>/dev/null); '
                  f'sky api cancel "$req" -y 2>/dev/null || true; '
                  f'sky down -y {name} 2>/dev/null || true; '
                  f'rm -f {req_file}'),
        timeout=smoke_tests_utils.get_timeout('kubernetes'),
    )
    smoke_tests_utils.run_one_test(test)


# Regression: relaunching an existing cluster saves its INIT handle with the
# previous launch's IPs. If the relaunch is interrupted while the pod keeps
# running, a status refresh must still check Ray before marking the cluster
# UP; otherwise a cluster whose Ray is down shows UP, and plain `sky start`
# no-ops on it ("already up").
# Kubernetes-only: the pod stays Running through the interrupted relaunch.
@pytest.mark.kubernetes
def test_status_refresh_checks_ray_after_interrupted_relaunch(
        generic_cloud: str):
    del generic_cloud  # Kubernetes-specific.
    name = smoke_tests_utils.get_cluster_name()
    req_file = f'/tmp/{name}.req'
    launch_args = (f'-c {name} --infra kubernetes '
                   f'{smoke_tests_utils.LOW_RESOURCE_ARG} -y')
    # Capture the async relaunch's request id so we can cancel it mid-flight.
    relaunch = (f'req=$(sky launch {launch_args} --async '
                f'| grep -oE \'request: [0-9a-f-]+\' | head -1 | '
                f'awk \'{{print $2}}\'); '
                f'echo "captured request id: $req"; test -n "$req"; '
                f'echo "$req" > {req_file}')
    # 'Pod is up.' is logged after the relaunch has saved its INIT handle.
    wait_runtime_setup = (
        f'req=$(cat {req_file}); start=$SECONDS; '
        f'until sky api logs "$req" --no-follow 2>&1 | '
        f'grep -q "Pod is up."; do '
        f'  if [ $((SECONDS - start)) -gt 480 ]; then '
        f'    echo "timed out waiting for runtime setup to start"; '
        f'    sky api status -a "$req"; exit 1; '
        f'  fi; '
        f'  sleep 2; '
        f'done; echo "runtime setup started"')
    # Wait for the worker to actually die, so the per-cluster lock is released
    # and the refresh below really evaluates.
    cancel = (f'req=$(cat {req_file}); sky api cancel "$req" -y; '
              f'start=$SECONDS; '
              f'until sky api status -a "$req" | grep -qw CANCELLED; do '
              f'  if [ $((SECONDS - start)) -gt 120 ]; then '
              f'    echo "timed out waiting for cancellation"; '
              f'    sky api status -a "$req"; exit 1; '
              f'  fi; '
              f'  sleep 2; '
              f'done; echo "request cancelled"')
    test = smoke_tests_utils.Test(
        'status_refresh_checks_ray_after_interrupted_relaunch',
        [
            f'sky launch {launch_args}',
            relaunch,
            wait_runtime_setup,
            cancel,
            # Stop Ray while the relaunch's INIT handle is in the DB. Whether
            # the cancelled runtime setup got to restart Ray is timing-
            # dependent, so stop it explicitly.
            f'ssh {name} "skypilot-runtime/bin/ray stop"',
            # The pod is Running and the handle has the previous IPs, so only
            # the Ray check can keep the cluster INIT.
            f's=$(sky status -r {name}); echo "$s"; '
            f'echo "$s" | grep {name} | grep INIT',
            f'sky start -y {name}',
            f'sky status {name} | grep UP',
            f'sky exec {name} \'echo recovered\'',
            f'sky logs {name} 1 --status | grep SUCCEEDED',
        ],
        teardown=(f'req=$(cat {req_file} 2>/dev/null); '
                  f'sky api cancel "$req" -y 2>/dev/null || true; '
                  f'sky down -y {name} 2>/dev/null || true; '
                  f'rm -f {req_file}'),
        timeout=smoke_tests_utils.get_timeout('kubernetes'),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing Exit Codes for CLI commands ----------
def test_cli_exit_codes(generic_cloud: str):
    """Test that CLI commands properly return exit codes based on job success/failure."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'cli_exit_codes',
        [
            # Test successful job exit code (0)
            f'sky launch -y -c {name} --infra {generic_cloud} "echo success" && echo "Exit code: $?"',
            f'sky logs {name} 1 --status | grep SUCCEEDED',

            # Test that sky logs with successful job returns 0
            f'sky logs {name} 1 && echo "Exit code: $?"',

            # Test failed job exit code (100)
            f'sky exec {name} "exit 1" || echo "Command failed with code: $?" | grep "Command failed with code: 100"',
            f'sky logs {name} 2 --status | grep FAILED',
            f'sky logs {name} 2 || echo "Job logs exit code: $?" | grep "Job logs exit code: 100"',
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.lambda_cloud
def test_lambda_cloud_open_ports():
    """Test Lambda Cloud open ports functionality.

    It tests the functionality by opening both a single port and a port range,
    verifying that both types of rules are created successfully. It also tests
    that consecutive individual ports are properly merged into a single range rule.
    """
    # Test ports and port ranges
    single_port = '12345'
    single_port_int = int(single_port)
    port_range = '5000-5010'
    port_range_start = 5000
    port_range_end = 5010

    # Consecutive ports that should be merged
    consecutive_ports = ['6000', '6001', '6002']
    consecutive_start = 6000
    consecutive_end = 6002

    # Store initial rules to avoid modifying rules that existed before the test
    initial_rules = []
    lambda_client = None

    from sky.provision.lambda_cloud import instance
    from sky.provision.lambda_cloud import lambda_utils

    try:
        # Initialize Lambda Cloud client
        lambda_client = lambda_utils.LambdaCloudClient()

        # Check if our test method exists - if not, test will be skipped
        if not hasattr(lambda_client, 'list_firewall_rules') or not hasattr(
                lambda_client, 'create_firewall_rule'):
            pytest.skip(
                'LambdaCloudClient doesn\'t have required firewall rule methods'
            )

        # Skip test for us-south-1 region where firewall rules are not supported
        if any('us-south-1' in str(rule)
               for rule in lambda_client.list_catalog().values()):
            # Check if our current region is us-south-1
            instances = lambda_client.list_instances()
            for inst in instances:
                if inst.get('region', {}).get('name') == 'us-south-1':
                    pytest.skip(
                        'Firewall rules not supported in us-south-1 region')

        # Get initial rules for debugging and tracking purposes
        initial_rules = lambda_client.list_firewall_rules()
        print(f'Initial firewall rules count: {len(initial_rules)}')

        # Print example rule structure for debugging
        if initial_rules:
            print(f'Example rule structure: {initial_rules[0]}')

        # 1. Test opening a single port
        print(f'Opening single port {single_port}')
        instance.open_ports('smoke-test-cluster', [single_port])
        print(f'Successfully called open_ports for single port {single_port}')

        # 2. Test opening a port range
        print(f'Opening port range {port_range}')
        instance.open_ports('smoke-test-cluster', [port_range])
        print(f'Successfully called open_ports for port range {port_range}')

        # 3. Test opening consecutive ports to verify merging
        print(f'Opening consecutive ports {", ".join(consecutive_ports)}')
        instance.open_ports('smoke-test-cluster', consecutive_ports)
        print('Successfully called open_ports for consecutive ports '
              f'{", ".join(consecutive_ports)}')

        # Verify rules were created by getting current rules
        current_rules = lambda_client.list_firewall_rules()
        print(f'Rules after adding our test ports: {len(current_rules)}')

        # Basic verification that rules were added
        # (should have at least as many rules as before)
        assert len(current_rules) >= len(
            initial_rules), 'No new rules were added'

        # 4. Verify consecutive ports were merged into a range
        merged_range_found = False
        for rule in current_rules:
            if (rule.get('protocol') == 'tcp' and rule.get('port_range') and
                    len(rule.get('port_range')) == 2 and
                    rule.get('port_range')[0] == consecutive_start and
                    rule.get('port_range')[1] == consecutive_end):

                # Check that it's our auto-generated rule
                description = rule.get('description', '')
                if 'SkyPilot auto-generated' in description:
                    merged_range_found = True
                    print('Found merged port range rule: TCP '
                          f'{consecutive_start}-{consecutive_end}')
                    break

        # Make sure port merging worked - now with a hard assertion
        assert merged_range_found, (
            f'Ports {consecutive_ports} were not merged into a single range '
            f'rule {consecutive_start}-{consecutive_end}. '
            'Port rule merging is not working as expected.')

    except Exception as e:
        import traceback
        print(f'Error in test: {e}')
        print(traceback.format_exc())
        pytest.fail(f'Error testing Lambda Cloud open_ports: {str(e)}')

    finally:
        # Clean up the test ports we created, being careful to preserve
        # pre-existing rules
        if lambda_client is None:
            print('Lambda client not initialized, skipping cleanup')
        elif not initial_rules:
            print('No initial rules were recorded, skipping cleanup for safety')
        else:
            try:
                # We need to clean up manually since instance.cleanup_ports
                # intentionally skips cleanup for Lambda Cloud (as firewall
                # rules are global to the account)

                # Get all current rules
                current_rules = lambda_client.list_firewall_rules()

                # Create a set of "fingerprints" for initial rules for faster
                # comparison.
                # Use a tuple of (protocol, source_network, port_range) as a
                # fingerprint.
                initial_rule_fingerprints = set()
                for rule in initial_rules:
                    # Convert port_range to a tuple so it can be hashed
                    port_range_tuple = tuple(rule.get(
                        'port_range', [])) if rule.get('port_range') else None
                    fingerprint = (rule.get('protocol'),
                                   rule.get('source_network'), port_range_tuple)
                    initial_rule_fingerprints.add(fingerprint)

                # Identify rules that match our test ports and weren't in the
                # initial set.
                rules_to_remove = []
                for rule in current_rules:
                    # Create fingerprint for this rule
                    port_range_tuple = tuple(rule.get(
                        'port_range', [])) if rule.get('port_range') else None
                    fingerprint = (rule.get('protocol'),
                                   rule.get('source_network'), port_range_tuple)

                    # Skip rules that existed before our test
                    if fingerprint in initial_rule_fingerprints:
                        continue

                    # Description check (all our rules should have SkyPilot in
                    # description).
                    description = rule.get('description', '')
                    if 'SkyPilot auto-generated' not in description:
                        continue

                    # Check if this rule matches our single test port
                    if (rule.get('protocol') == 'tcp' and
                            rule.get('port_range') and
                            len(rule.get('port_range')) == 2 and
                            rule.get('port_range')[0] == single_port_int and
                            rule.get('port_range')[1] == single_port_int):
                        rules_to_remove.append(rule)
                        print(f'Found test single port rule to clean up: '
                              f'TCP {single_port_int}')

                    # Check if this rule matches our port range
                    elif (rule.get('protocol') == 'tcp' and
                          rule.get('port_range') and
                          len(rule.get('port_range')) == 2 and
                          rule.get('port_range')[0] == port_range_start and
                          rule.get('port_range')[1] == port_range_end):
                        rules_to_remove.append(rule)
                        print(f'Found test port range rule to clean up: '
                              f'TCP {port_range_start}-{port_range_end}')

                    # Check if this rule matches our consecutive ports
                    # (either merged or individual)
                    elif (rule.get('protocol') == 'tcp' and
                          rule.get('port_range') and
                          len(rule.get('port_range')) == 2):
                        port_start = rule.get('port_range')[0]
                        port_end = rule.get('port_range')[1]

                        # Check if it's the merged range
                        if (port_start == consecutive_start and
                                port_end == consecutive_end):
                            rules_to_remove.append(rule)
                            print(
                                f'Found merged consecutive ports rule to clean up: '
                                f'TCP {consecutive_start}-{consecutive_end}')

                        # Check if it's an individual port from our consecutive
                        # range.
                        elif (port_start == port_end and consecutive_start <=
                              port_start <= consecutive_end):
                            rules_to_remove.append(rule)
                            print(f'Found individual consecutive port rule to '
                                  f'clean up: TCP {port_start}')

                if rules_to_remove:
                    print(f'Cleaning up {len(rules_to_remove)} test firewall '
                          'rule(s)')

                    # Build rule list without our test rules
                    api_rules = []
                    for rule in current_rules:
                        # Check if this rule should be removed
                        should_remove = False
                        for rule_to_remove in rules_to_remove:
                            if (rule.get('protocol')
                                    == rule_to_remove.get('protocol') and
                                    rule.get('source_network')
                                    == rule_to_remove.get('source_network') and
                                    rule.get('port_range')
                                    == rule_to_remove.get('port_range')):
                                should_remove = True
                                break

                        # Skip if this rule should be removed
                        if should_remove:
                            continue

                        if rule.get('protocol') and rule.get('source_network'):
                            api_rule = {
                                'protocol': rule.get('protocol'),
                                'source_network': rule.get('source_network'),
                                'description': rule.get('description', '')
                            }

                            # Add port_range for non-icmp protocols
                            if rule.get('protocol') != 'icmp' and rule.get(
                                    'port_range'):
                                api_rule['port_range'] = rule.get('port_range')

                            api_rules.append(api_rule)

                    # Update the rules without our test rule(s)
                    data = json.dumps({'data': api_rules})
                    lambda_utils._try_request_with_backoff(
                        'put',
                        f'{lambda_utils.API_ENDPOINT}/firewall-rules',
                        data=data,
                        headers=lambda_client.headers,
                    )
                    print('Cleanup completed successfully')
                else:
                    print('No matching new rules found to clean up')
            except Exception as e:
                print(f'Warning: Failed to clean up test firewall rule: {e}')
                # Don't fail the test if cleanup fails


@pytest.mark.nebius
# Smoke test verifies API integration; `list_security_rules` is the only
# way to introspect SG state, hence the protected-access exception here.
# pylint: disable=protected-access
def test_nebius_security_group_lifecycle():
    """Smoke test for Nebius security group helpers against the live API.

    Cheap (no VM launch) but exercises every code path that interacts with
    the Nebius VPC API. Catches API-contract bugs that the unit-test mocks
    miss because they mock at our own helper boundary instead of at
    `nebius.sync_call`. Specifically guards against:

    - `CreateSecurityRuleRequest.metadata.name` being empty (Nebius rejects
      with INVALID_ARGUMENT). Caught only by an end-to-end create call.
    - `DeleteSecurityGroupRequest` being issued while child rules still
      exist (Nebius rejects with FAILED_PRECONDITION:
      "cannot be deleted because it contains rules"). Verified by
      `delete_security_group` succeeding without manual rule cleanup.
    - `add_ingress_tcp_ports` packing rules >8 ports (Nebius caps
      `RuleIngress.destination_ports` at 8).

    Requires Nebius credentials. Run with `pytest --nebius ...`.
    """
    # pylint: disable=import-outside-toplevel
    import uuid

    from sky.provision import common as provision_common
    from sky.provision.nebius import config as nebius_config
    from sky.provision.nebius import instance as nebius_instance
    from sky.provision.nebius import utils as nebius_utils

    region = 'eu-north1'
    test_cluster = f'sg-smoke-{uuid.uuid4().hex[:6]}'
    project_id = nebius_utils.get_project_by_region(region)
    sg_name = nebius_utils.SECURITY_GROUP_TEMPLATE.format(test_cluster)
    print(f'Smoke cluster name: {test_cluster}')

    cfg = provision_common.ProvisionConfig(
        provider_config={
            'region': region,
            'use_internal_ips': False
        },
        authentication_config={},
        docker_config={},
        node_config={},
        count=1,
        tags={},
        resume_stopped_nodes=True,
        ports_to_open_on_launch=None,
    )

    sg_id = None
    try:
        # bootstrap_instances exercises: subnet -> network resolution,
        # SG create, default rule creation (4 rules, with the metadata.name
        # that the unit tests didn't enforce).
        cfg = nebius_config.bootstrap_instances(region, test_cluster, cfg)
        sg_id = cfg.provider_config['security_group']['GroupId']
        print(f'Created SG {sg_id}')

        rules = nebius_utils.list_security_rules(sg_id)
        assert len(rules) == 4, (
            f'expected 4 default rules (intra-cluster, ssh-22, ssh-10022, '
            f'egress-allow-all), got {len(rules)}')

        # Re-running bootstrap must be idempotent (no duplicate rules).
        nebius_config.bootstrap_instances(region, test_cluster, cfg)
        assert len(nebius_utils.list_security_rules(sg_id)) == 4, (
            'bootstrap_instances duplicated rules on second call')

        # open_ports adds a single batched rule for the user-declared ports.
        nebius_instance.open_ports(test_cluster, ['8080', '9000-9002'],
                                   provider_config={'region': region})
        rules = nebius_utils.list_security_rules(sg_id)
        assert len(rules) == 5, (
            f'expected 4 default + 1 user-port rule, got {len(rules)}')

        # Re-running open_ports must be idempotent.
        nebius_instance.open_ports(test_cluster, ['8080', '9000-9002'],
                                   provider_config={'region': region})
        assert len(nebius_utils.list_security_rules(sg_id)) == 5, (
            'open_ports duplicated rules on second call')

        # >8 ports must be batched across multiple rules (Nebius limit).
        many_ports = [str(p) for p in range(7000, 7020)]  # 20 ports
        nebius_instance.open_ports(test_cluster,
                                   many_ports,
                                   provider_config={'region': region})
        # 4 default + 1 (8080,9000-9002) + ceil(20/8)=3 = 8
        assert len(nebius_utils.list_security_rules(sg_id)) == 8, (
            f'expected 8 rules after adding 20 batched ports, got '
            f'{len(nebius_utils.list_security_rules(sg_id))}')

        # With no instances left in the cluster, cleanup_ports is the
        # post-teardown backstop that reaps the SkyPilot-managed SG (it only
        # leaves the SG in place while instances exist). This test never
        # launches a VM, so cleanup_ports must delete the SG here. This also
        # exercises delete_security_group's rule-drain-then-delete path
        # against the real Nebius "cannot delete with rules" precondition.
        nebius_instance.cleanup_ports(test_cluster, ['8080'],
                                      provider_config={'region': region})
        # SG deletion is async; poll until it disappears.
        for _ in range(30):
            if nebius_utils.get_security_group_by_name(project_id,
                                                       sg_name) is None:
                break
            time.sleep(2)
        else:
            raise AssertionError(
                f'cleanup_ports did not delete SG {sg_id} of a cluster '
                'with no instances.')

    finally:
        # Best-effort cleanup if the test failed before cleanup_ports reaped
        # the SG. Skip if it is already gone: delete_security_group lists
        # the SG's rules first, which fails on a deleted SG.
        if (sg_id is not None and nebius_utils.get_security_group_by_name(
                project_id, sg_name) is not None):
            print(f'Cleaning up SG {sg_id}')
            nebius_utils.delete_security_group(sg_id)
            time.sleep(2)
            assert nebius_utils.get_security_group_by_name(
                project_id, sg_name) is None, (
                    f'delete_security_group failed to remove {sg_id}; '
                    f'manual cleanup required.')


@pytest.mark.nebius
def test_nebius_byo_security_group_lifecycle():
    """End-to-end smoke for `nebius.security_group_name` (BYO SG), happy path.

    Bypasses `sky launch` (a separate
    `test_nebius_security_group_attached_and_enforced` covers the full
    launch). Verifies, against real Nebius:

      1. Empty BYO SG -> bootstrap raises ValueError. We deliberately do
         NOT seed default rules into a user-managed SG (diverges from AWS
         by design): silently adding SSH-from-anywhere would break the
         "BYO means you own the rule set" contract.
      2. Pre-seeded BYO SG -> bootstrap looks it up successfully and
         stashes the right ID in provider_config.
      3. Re-running bootstrap on a non-empty BYO SG does not mutate
         existing rules.
      4. terminate_instances with ManagedBySkyPilot=False does NOT delete
         the user's SG.
      5. Missing BYO SG -> ValueError naming the SG and config key.

    Wrong-network BYO is exercised by a separate test
    (`test_nebius_byo_security_group_wrong_network`) because that one
    requires creating + deleting a real Nebius network.

    Cheap: ~15-25s, no VM launch. Skipped by default; runs only with
    `pytest --nebius`.
    """
    # pylint: disable=import-outside-toplevel
    import uuid

    from sky.provision import common as provision_common
    from sky.provision.nebius import config as nebius_config
    from sky.provision.nebius import instance as nebius_instance
    from sky.provision.nebius import utils as nebius_utils

    region = 'eu-north1'
    test_cluster = f'byo-smoke-{uuid.uuid4().hex[:6]}'
    project_id = nebius_utils.get_project_by_region(region)
    subnet_id = nebius_utils.get_subnet_id(region, project_id)
    network_id = nebius_utils.get_network_id_from_subnet(subnet_id)

    byo_sg_name = f'byo-test-{uuid.uuid4().hex[:6]}'
    byo_sg_id = nebius_utils.get_or_create_security_group(
        project_id, byo_sg_name, network_id)
    print(f'Pre-created BYO SG: {byo_sg_id} ({byo_sg_name})')

    def _byo_provision_config(sg_name=byo_sg_name):
        return provision_common.ProvisionConfig(
            provider_config={
                'region': region,
                'use_internal_ips': False,
                'security_group': {
                    'GroupName': sg_name,
                    'ManagedBySkyPilot': False,
                },
            },
            authentication_config={},
            docker_config={},
            node_config={},
            count=1,
            tags={},
            resume_stopped_nodes=True,
            ports_to_open_on_launch=None,
        )

    try:
        # 1. Empty BYO SG -> ValueError.
        try:
            nebius_config.bootstrap_instances(region, test_cluster,
                                              _byo_provision_config())
            raise AssertionError(
                'bootstrap should have raised ValueError for empty BYO SG')
        except ValueError as e:
            assert 'no rules' in str(e), str(e)
            assert byo_sg_name in str(e), str(e)

        # Seed the SG so subsequent assertions exercise the
        # "BYO with rules -> use as-is" path.
        nebius_utils.ensure_default_sg_rules(byo_sg_id)
        rules = nebius_utils.list_security_rules(byo_sg_id)
        assert rules, 'pre-seeded SG should now have rules'

        # 2. Pre-seeded BYO SG: bootstrap resolves correctly.
        cfg = nebius_config.bootstrap_instances(region, test_cluster,
                                                _byo_provision_config())
        out = cfg.provider_config['security_group']
        assert out['GroupId'] == byo_sg_id
        assert out['ManagedBySkyPilot'] is False

        # 3. Re-running bootstrap on a non-empty BYO SG: no rule mutation.
        rules_before = nebius_utils.list_security_rules(byo_sg_id)
        nebius_config.bootstrap_instances(region, test_cluster,
                                          _byo_provision_config())
        rules_after = nebius_utils.list_security_rules(byo_sg_id)
        assert len(rules_after) == len(rules_before), (
            f'BYO SG rules should be unchanged; '
            f'got {len(rules_before)} -> {len(rules_after)}')

        # 4. terminate_instances with ManagedBySkyPilot=False MUST NOT
        # delete the user's SG. We exercise this by calling terminate
        # directly with no instances (filter returns empty), so the
        # only possible side-effect is SG deletion - which must skip.
        nebius_instance.terminate_instances(
            test_cluster,
            provider_config={
                'region': region,
                'security_group': {
                    'GroupName': byo_sg_name,
                    'ManagedBySkyPilot': False,
                },
            },
            worker_only=False,
        )
        still_there = nebius_utils.get_security_group_by_name(
            project_id, byo_sg_name)
        assert still_there == byo_sg_id, (
            f'BYO SG was deleted by terminate_instances despite '
            f'ManagedBySkyPilot=False; got {still_there}')

        # 5. Missing BYO SG: clear ValueError.
        try:
            nebius_config.bootstrap_instances(
                region, 'nope',
                _byo_provision_config('this-byo-sg-does-not-exist-zzz'))
            raise AssertionError(
                'bootstrap should have raised ValueError for missing BYO SG')
        except ValueError as e:
            assert 'this-byo-sg-does-not-exist-zzz' in str(e), str(e)
            assert 'nebius.security_group_name' in str(e), str(e)

    finally:
        print(f'Cleaning up BYO SG {byo_sg_id}')
        nebius_utils.delete_security_group(byo_sg_id)


@pytest.mark.nebius
def test_nebius_byo_security_group_wrong_network():
    """BYO SG that lives in a different Nebius network than the cluster's
    subnet must raise a clear, actionable ValueError before launch.

    Split out from the main BYO smoke because creating + deleting a real
    Nebius network is slow (~30-90s) and shouldn't slow the common-path
    smoke. Skipped by default; runs only with `pytest --nebius`.
    """
    # pylint: disable=import-outside-toplevel
    import uuid

    from sky.adaptors import nebius as nebius_adaptor
    from sky.provision import common as provision_common
    from sky.provision.nebius import config as nebius_config
    from sky.provision.nebius import utils as nebius_utils

    region = 'eu-north1'
    project_id = nebius_utils.get_project_by_region(region)
    subnet_id = nebius_utils.get_subnet_id(region, project_id)
    network_id = nebius_utils.get_network_id_from_subnet(subnet_id)

    vpc = nebius_adaptor.vpc()
    common_v1 = nebius_adaptor.nebius_common()
    net_service = vpc.NetworkServiceClient(nebius_adaptor.sdk())
    second_net_name = f'wrong-net-{uuid.uuid4().hex[:6]}'
    second_net = nebius_adaptor.sync_call(
        net_service.create(
            vpc.CreateNetworkRequest(metadata=common_v1.ResourceMetadata(
                parent_id=project_id, name=second_net_name),
                                     spec=vpc.NetworkSpec()))).resource_id

    wrong_sg_name = f'wrong-net-sg-{uuid.uuid4().hex[:6]}'
    wrong_sg_id = nebius_utils.get_or_create_security_group(
        project_id, wrong_sg_name, second_net)

    try:
        wrong_cfg = provision_common.ProvisionConfig(
            provider_config={
                'region': region,
                'use_internal_ips': False,
                'security_group': {
                    'GroupName': wrong_sg_name,
                    'ManagedBySkyPilot': False,
                },
            },
            authentication_config={},
            docker_config={},
            node_config={},
            count=1,
            tags={},
            resume_stopped_nodes=True,
            ports_to_open_on_launch=None,
        )
        try:
            nebius_config.bootstrap_instances(region, 'wrong-net-cluster',
                                              wrong_cfg)
            raise AssertionError(
                'bootstrap should have raised ValueError for wrong-network '
                'BYO SG')
        except ValueError as e:
            msg = str(e)
            assert wrong_sg_name in msg, msg
            assert network_id in msg, msg
            assert second_net in msg, msg
            assert 'remove `nebius.security_group_name`' in msg, msg
    finally:
        nebius_utils.delete_security_group(wrong_sg_id)
        nebius_adaptor.sync_call(
            net_service.delete(vpc.DeleteNetworkRequest(id=second_net)))


@pytest.mark.nebius
# pylint: disable=protected-access
def test_nebius_security_group_attached_and_enforced():
    """End-to-end CLI smoke: launch a real VM and verify the SG is
    actually attached + actually enforced by the Nebius VPC data plane.

    Complements `test_nebius_security_group_lifecycle` (SDK only) by
    going through the full sky launch path. Catches regressions where:
    - bootstrap_instances populates `node_config['SecurityGroupIds']`
      correctly but `run_instances` drops them on the way to
      `utils.launch()`.
    - The SG exists with correct rules but VPC enforcement isn't actually
      filtering external traffic to port 52365 (the CVE-2023-48022
      attack surface this PR is closing).

    Cheap: small CPU instance, ~3-5 min including teardown. Skipped by
    default; runs only with `pytest --nebius`.
    """
    # pylint: disable=import-outside-toplevel
    import socket as _socket

    from sky.provision.nebius import utils as nebius_utils

    name = smoke_tests_utils.get_cluster_name()
    region = 'eu-north1'

    def _verify_sg_attached_and_enforced():
        # `cluster_name_on_cloud` is `name` plus a user-hash suffix that
        # SkyPilot adds via `make_cluster_name_on_cloud`, so we can't
        # compute the SG name from `name` alone. Instead, find this
        # cluster's VMs by name-prefix and read the SG IDs directly off
        # their NICs (the field populated in `list_instances` from
        # `instance.spec.network_interfaces[0].security_groups`).
        project_id = nebius_utils.get_project_by_region(region)
        instances = nebius_utils.list_instances(project_id)
        cluster_instances = {
            i: info
            for i, info in instances.items()
            if info.get('name', '').startswith(name)
        }
        assert cluster_instances, (
            f'no instances found whose name starts with {name!r}; '
            f'all VM names in project: '
            f'{[i.get("name") for i in instances.values()]}')

        # Every VM in this cluster must have at least one SG attached.
        # Empty `security_group_ids` means bootstrap or run_instances
        # silently dropped them on the way to NetworkInterfaceSpec.
        # (Don't assert on the SG name — under BYO config
        # `nebius.security_group_name` the attached SG won't follow the
        # `sky-sg-{cluster}` template; the meaningful check is that *some*
        # SG is attached and that the external port-block below is real.)
        for inst_id, info in cluster_instances.items():
            assert info.get('security_group_ids'), (
                f'instance {inst_id} ({info.get("name")}) has NO '
                f'security groups attached; bootstrap or run_instances '
                f'did not wire SecurityGroupIds through to the NIC.')

        # Verify external port-block: pick the head node's public IP and
        # try TCP-connecting to 52365. Must fail (refused or timeout).
        head = next(
            iter(i for i in cluster_instances.values()
                 if i.get('name', '').endswith('-head')))
        head_ip = head.get('external_ip')
        assert head_ip, f'head has no external_ip: {head}'

        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        sock.settimeout(5)
        try:
            sock.connect((head_ip, 52365))
            sock.close()
            raise AssertionError(
                f'port 52365 (Ray dashboard agent) is REACHABLE on '
                f'{head_ip} — the SG is not enforcing the external '
                f'block. This is the CVE-2023-48022 attack surface.')
        except (_socket.timeout, ConnectionRefusedError, OSError):
            pass  # expected — connection refused / filtered
        finally:
            sock.close()

    test = smoke_tests_utils.Test(
        'nebius_sg_attached_and_enforced',
        [
            f'sky launch -y -c {name} --infra nebius '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'tests/test_yamls/minimal.yaml',
            f'sky logs {name} 1 --status',
            _verify_sg_attached_and_enforced,
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout('nebius'),
    )
    smoke_tests_utils.run_one_test(test)


def _nebius_sg_reap_checks(name: str, region: str, teardown: str):
    """Returns (record, verify) callables for the Nebius SG leak tests.

    `record` finds the cluster's SkyPilot-managed SG while the cluster is
    up; `verify` asserts it is gone after `teardown` (used in the failure
    message) has removed the cluster.
    """
    # pylint: disable=import-outside-toplevel
    from sky.provision.nebius import utils as nebius_utils

    # Populated by `_record_sg` while the cluster is up; consumed by
    # `_verify_sg_reaped` after the teardown.
    state: Dict[str, str] = {}

    def _record_sg():
        # `cluster_name_on_cloud` is `name` plus a user-hash suffix added
        # by `make_cluster_name_on_cloud`, so the SG name can't be
        # computed from `name` alone. Recover it from the head VM's name
        # instead: `utils.launch` names nodes
        # `<cluster_name_on_cloud>-<4-hex-uuid>-<node_type>`, so drop the
        # last two dash-separated segments.
        project_id = nebius_utils.get_project_by_region(region)
        instances = nebius_utils.list_instances(project_id)
        heads = [
            info for info in instances.values()
            if info.get('name', '').startswith(name) and
            info['name'].endswith('-head')
        ]
        assert len(heads) == 1, (
            f'expected exactly one head VM with name prefix {name!r}, '
            f'got {[h["name"] for h in heads]}; all VM names in project: '
            f'{[i.get("name") for i in instances.values()]}')
        cluster_name_on_cloud = heads[0]['name'].rsplit('-', 2)[0]
        sg_name = nebius_utils.SECURITY_GROUP_TEMPLATE.format(
            cluster_name_on_cloud)
        sg_id = nebius_utils.get_security_group_by_name(project_id, sg_name)
        assert sg_id is not None, (
            f'managed SG {sg_name!r} not found while the cluster is up; '
            f'cannot verify its post-teardown reaping. Head VM: '
            f'{heads[0]["name"]!r}, attached SGs: '
            f'{heads[0].get("security_group_ids")}')
        attached = heads[0].get('security_group_ids') or []
        assert sg_id in attached, (
            f'SG {sg_name!r} ({sg_id}) exists but is not attached to the '
            f'head VM (attached: {attached}); the name-derivation in this '
            f'test is probably stale vs. `utils.launch` naming.')
        state['project_id'] = project_id
        state['sg_name'] = sg_name

    def _verify_sg_reaped():
        assert state, '_record_sg did not run; nothing to verify.'
        # The SG delete is issued before the teardown completes, but Nebius
        # deletes are async; give the control plane a short window to
        # stop reporting the SG before declaring a leak.
        sg_id = None
        for _ in range(6):
            sg_id = nebius_utils.get_security_group_by_name(
                state['project_id'], state['sg_name'])
            if sg_id is None:
                return
            time.sleep(5)
        raise AssertionError(
            f'security group {state["sg_name"]!r} ({sg_id}) still exists '
            f'after {teardown}: the SG leaked. Each leak consumes one slot '
            f'of the per-network SG quota until launches fail with '
            f'vpc.network.max-security-groups-count.')

    return _record_sg, _verify_sg_reaped


@pytest.mark.nebius
def test_nebius_sg_reaped_after_down():
    """`sky down` must delete the cluster's SkyPilot-managed SG.

    Nebius instance deletion is async: DeleteInstance is accepted before
    the VM (and its NIC's SG attachment) is actually gone, and Nebius
    refuses to delete an SG that a NIC still references. Without the
    wait-for-termination in `terminate_instances`, teardowns orphan their
    `sky-sg-<cluster>` SG; leaks accumulate until the per-network SG
    quota is exhausted (`vpc.network.max-security-groups-count`) and all
    launches in the region fail.

    Launches a real 2-node cluster (multi-node covers the N-instance
    drain and widens the reap window), records the managed SG while the
    cluster is up, runs `sky down`, then asserts the SG is gone.

    Cheap: 2 small CPU instances, ~5 min including teardown. Skipped by
    default; runs only with `pytest --nebius`.
    """
    name = smoke_tests_utils.get_cluster_name()
    record_sg, verify_sg_reaped = _nebius_sg_reap_checks(
        name, 'eu-north1', '`sky down` returned')
    test = smoke_tests_utils.Test(
        'nebius_sg_reaped_after_down',
        [
            f'sky launch -y -c {name} --infra nebius --num-nodes 2 '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'tests/test_yamls/minimal.yaml',
            record_sg,
            f'sky down -y {name}',
            verify_sg_reaped,
        ],
        # Safety net for failures above; `sky down` on an already-downed
        # cluster is a no-op that exits 0.
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout('nebius'),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.nebius
def test_nebius_sg_reaped_after_autodown():
    """Autodown must not leak the cluster's SkyPilot-managed SG.

    On autodown the skylet runs `terminate_instances` on the head node
    itself, so the head VM is gone before its SG cleanup can run. The SG
    is instead reaped by `cleanup_ports` when the API server's status
    refresh finds the autodowned cluster gone (`post_teardown_cleanup`).

    Launches a 2-node cluster with `-i 1 --down`, records the managed SG,
    waits (with `sky status -r`) until the refresh removes the cluster,
    then asserts the SG is gone.

    Cheap: 2 small CPU instances, ~10 min including the idle wait.
    Skipped by default; runs only with `pytest --nebius`.
    """
    name = smoke_tests_utils.get_cluster_name()
    record_sg, verify_sg_reaped = _nebius_sg_reap_checks(
        name, 'eu-north1', 'autodown and the status refresh')
    timeout = smoke_tests_utils.get_timeout('nebius')
    test = smoke_tests_utils.Test(
        'nebius_sg_reaped_after_autodown',
        [
            f'sky launch -y -c {name} --infra nebius --num-nodes 2 '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} -i 1 --down '
            f'tests/test_yamls/minimal.yaml',
            record_sg,
            # The cluster downs itself once idle; the refresh in this wait
            # runs post_teardown_cleanup, which reaps the SG.
            smoke_tests_utils.get_cmd_wait_until_cluster_is_not_found(
                cluster_name=name, timeout=timeout),
            verify_sg_reaped,
        ],
        f'sky down -y {name}',
        timeout=timeout,
    )
    smoke_tests_utils.run_one_test(test)


def test_cli_output(generic_cloud: str):
    """Test that CLI commands properly stream output."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'cli_output',
        [
            ('s=$(sky check) && echo "$s" && echo "===Validating check output===" && '
             'echo "$s" | grep "Enabled infra"'),
            # Get the launch plan output before the prompting
            (
                f's=$(yes no | sky launch -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} || true) && '
                'echo "$s" && echo "===Validating launch plan===" && '
                'echo "$s" | grep "CHOSEN" && '
                # Match the border by pattern instead of taking the line right
                # after "Considered resources": debug log lines (e.g. from
                # catalog lookups on Nebius) can be interleaved in between.
                'border=$(echo "$s" | grep -A 30 "Considered resources" | grep -m1 -oE -- "-{20,}") && '
                '[ -n "$border" ] && '
                'echo $border && echo "===Table should have 3 borders===" && '
                # Strawman idea: validate the table has 3 borders to ensure it is completed.
                'echo "$s" | grep -- "$border" | wc -l | grep 3'),
        ])
    smoke_tests_utils.run_one_test(test)


@pytest.mark.aws
def test_sky_down_with_multiple_sgs():
    """Test that sky down works with multiple security groups.

    The goal is to ensure that when we run sky down we get the typical
    terminating output with no extra output. If the output changes please
    update the test.
    """
    name_one = smoke_tests_utils.get_cluster_name()
    vpc_one = "DO_NOT_DELETE"
    name_two = smoke_tests_utils.get_cluster_name() + '-2'
    vpc_two = "DO_NOT_DELETE_lloyd-airgapped-plus-gateway"

    validate_terminating_output = (
        f'printf "%s" "$s" && echo "\n===Validating terminating output===" && '
        # Ensure each terminating line is present.
        f'printf "%s" "$s" | grep "Terminating cluster {name_one}...done" && '
        f'printf "%s" "$s" | grep "Terminating cluster {name_two}...done" && '
        # Ensure the last line is present.
        f'printf "%s" "$s" | grep "Terminating 2 clusters" && '
        # Ensure there are 5 lines because multiple clusters are being down-ed.
        # The expected lines include operation header, two per-cluster lines,
        # Summary line, and succeeded/failed line. Note: when down-ing a single
        # cluster, 3 lines are printed.
        f'echo "$s" | sed "/^$/d" | wc -l | grep 5')

    test = smoke_tests_utils.Test(
        'sky_down_with_multiple_sgs',
        [
            # Launch cluster one.
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name_one} --infra aws/us-west-1 {smoke_tests_utils.LOW_RESOURCE_ARG} --config aws.vpc_name={vpc_one} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            # Launch cluster two.
            f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name_two} --infra aws/us-west-1 {smoke_tests_utils.LOW_RESOURCE_ARG} --config aws.vpc_name={vpc_two} tests/test_yamls/minimal.yaml) && {smoke_tests_utils.VALIDATE_LAUNCH_OUTPUT}',
            # Run sky down and validate the output.
            f's=$(SKYPILOT_DEBUG=0 sky down -y {name_one} {name_two} 2>&1) && {validate_terminating_output}',
        ],
        teardown=f'sky down -y {name_one} {name_two}',
        timeout=smoke_tests_utils.get_timeout('aws'),
    )
    smoke_tests_utils.run_one_test(test)


def test_launch_with_failing_setup(generic_cloud: str):
    """Test that failing setup outputs the right error message."""
    name = smoke_tests_utils.get_cluster_name()

    cluster_yaml = textwrap.dedent("""
    num_nodes: 3

    setup: |
        echo "Running setup."
        if [ "$SKYPILOT_SETUP_NODE_RANK" -eq 0 ]; then
            echo "I'm a bad worker, failing..."
            exit 1
        fi
        if [ "$SKYPILOT_SETUP_NODE_RANK" -eq 1 ]; then
            echo "I'm a good worker, passing..."
        fi
        if [ "$SKYPILOT_SETUP_NODE_RANK" -eq 2 ]; then
            echo "I'm a bad worker, failing..."
            exit 1
        fi

    run: |
        echo "Finished"
    """)

    validate_output = (
        f'printf "%s" "$s" && echo "\n===Validating terminating output===" && '
        f'printf "%s" "$s" | grep "See error logs above for more details." && '
        f'printf "%s" "$s" | grep "setup failed. Failed workers: (pid="')

    with tempfile.NamedTemporaryFile(delete=True) as f:
        f.write(cluster_yaml.encode('utf-8'))
        f.flush()

        test = smoke_tests_utils.Test(
            'launch_with_failing_setup',
            [
                f's=$(SKYPILOT_DEBUG=1 sky launch -c {name} -y --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name} | tee /dev/stderr) && {validate_output}'
            ],
            teardown=f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud),
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.no_remote_server
@pytest.mark.no_dependency
def test_loopback_access_with_basic_auth(generic_cloud: str):
    """Test that loopback access works."""
    server_config_content = textwrap.dedent(f"""\
        jobs:
            controller:
                consolidation_mode: true
    """)
    with tempfile.NamedTemporaryFile(prefix='server_config_',
                                     delete=False,
                                     mode='w') as f:
        f.write(server_config_content)
        server_config_path = f.name

    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'loopback_access',
        [
            # Without consolidation mode, loopback access should be allowed.
            f'export {constants.ENV_VAR_ENABLE_BASIC_AUTH}=true && {smoke_tests_utils.SKY_API_RESTART}',
            f's=$(SKYPILOT_DEBUG=0 sky status) && echo "$s" | grep "Clusters"',
            # With consolidation mode, loopback access should be allowed.
            f'export {constants.ENV_VAR_ENABLE_BASIC_AUTH}=true && export {skypilot_config.ENV_VAR_GLOBAL_CONFIG}={server_config_path} && {smoke_tests_utils.SKY_API_RESTART}',
            f's=$(SKYPILOT_DEBUG=0 sky status) && echo "$s" | grep "Clusters"',
            f'sky jobs launch -y -n {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} echo hi',
            smoke_tests_utils.
            get_cmd_wait_until_managed_job_status_contains_matching_job_name(
                job_name=f'{name}',
                job_status=[sky.ManagedJobStatus.SUCCEEDED],
                timeout=120),
            f'sky jobs logs --no-follow | grep "hi"',
        ],
        teardown=f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# TODO(aylei): this test should not be retried in buildkite, failure indicates a
# concurrency issue in our code.
def test_launch_and_cancel_race_condition(generic_cloud: str):
    """Test that launch and cancel race condition is handled correctly."""
    name = smoke_tests_utils.get_cluster_name()

    threads = []
    exceptions = []

    def launch_and_cancel(idx: int):
        try:
            cluster_name = f'{name}-{idx}'

            # Create a minimal task
            task = sky.Task(run='sleep 120')
            task.set_resources(
                sky.Resources(infra=generic_cloud,
                              **smoke_tests_utils.LOW_RESOURCE_PARAM))

            # Launch async
            request_id = sky.launch(task, cluster_name=cluster_name)

            # Cancel immediately
            cancelled_request_ids = sky.get(
                sky.api_cancel(request_ids=[request_id]))
            assert len(cancelled_request_ids) == 1, \
                f'Expected to cancel 1 request, got {len(cancelled_request_ids)}'
            assert cancelled_request_ids[0] == request_id, \
                f'Expected to cancel request {request_id}, got {cancelled_request_ids[0]}'

            # Clean up
            sky.down(cluster_name)
        except Exception as e:  # pylint: disable=broad-except
            exceptions.append((idx, e))

    def run_parallel_launch_and_cancel() -> Generator[str, None, None]:
        yield 'Running 20 parallel launch and cancel operations using SDK'
        # Run multiple launch and cancel in parallel to introduce request queuing.
        # This can trigger race conditions more frequently.
        for i in range(20):
            thread = threading.Thread(target=launch_and_cancel,
                                      args=(i,),
                                      daemon=True)
            threads.append(thread)
            thread.start()

        # Wait for all threads to complete
        for thread in threads:
            thread.join()

        # Check for exceptions
        if exceptions:
            raise Exception(
                f'Exceptions occurred in {len(exceptions)} threads: {exceptions}'
            )

    test = smoke_tests_utils.Test(
        'launch_and_cancel_race_condition',
        [
            run_parallel_launch_and_cancel,
            # Sleep shortly, so that if there is any leaked cluster it can be shown in sky status.
            'sleep 10',
            # Verify the cluster(s) are not created.
            f'sky status "{name}*" | grep "not found"',
        ],
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_remote_server  # This case need to check the local process status
def test_cancel_logs_request(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    proxy_command_pattern = '[s]sh -tt'
    if generic_cloud == 'kubernetes':
        proxy_command_pattern = '[k]ubectl exec'
    test = smoke_tests_utils.Test(
        'cancel_logs_request',
        [
            f'sky launch -c {name} --cloud {generic_cloud} \'for i in {{1..102400}}; do echo "Repeat $i"; sleep 1; done\' -y {smoke_tests_utils.LOW_RESOURCE_ARG} --async',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout(generic_cloud)),
            f'sky logs {name} & pid=$!; sleep 30; kill -s TERM $pid || true; wait $pid || true',
            # After cancelling the logs request, all the exec proxy process should be killed
            f'sleep 10; ps aux | grep "{proxy_command_pattern}"; ! pgrep -f "{proxy_command_pattern}"'
        ],
        f'sky down -y {name} || true',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_interrupted_logs_follow_leaves_no_remote_tail():
    """An interrupted `sky logs` follow must not leave its tail in the pod.

    `kubectl exec -i` sends the remote command no signal when the exec session
    ends, so the follow-mode `tail_logs` used to keep running in the head pod
    until the job finished. A normal follow must still print every line.
    """
    name = smoke_tests_utils.get_cluster_name()
    # The [t] keeps the pattern from matching this command's own shell.
    count_remote_tails = (f'ssh {name} \'ps -eo args | '
                          f'grep -c "[t]ail_logs.*follow=True"\' || true')
    test = smoke_tests_utils.Test(
        'interrupted_logs_follow_leaves_no_remote_tail',
        [
            f'sky launch -y -c {name} --infra kubernetes '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} -d '
            '\'for i in $(seq 1 100000); do echo "tick $i"; sleep 2; done\'',
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_matching_job_id(
                cluster_name=name,
                job_id='1',
                job_status=[sky.JobStatus.RUNNING],
                timeout=300),
            # Follow is the default; SIGINT is what Ctrl-C sends.
            f'(timeout --signal=INT 20 sky logs {name} 1 || true) | '
            'grep "tick"',
            # The remote tail checks for a closed stdin every 5 seconds.
            f'sleep 20; n=$({count_remote_tails}); '
            'echo "remote tail processes left: $n"; [ "$n" -eq 0 ]',
            f'sky cancel -y {name} 1',
            f'sky exec -d {name} '
            '\'for i in $(seq 1 15); do echo "line $i of 15"; sleep 1; done\'',
            f'out=$(sky logs {name} 2) && echo "$out" && '
            'for i in $(seq 1 15); do '
            'echo "$out" | grep -q "line $i of 15" || exit 1; done',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_aws
@pytest.mark.no_gcp
@pytest.mark.no_nebius
@pytest.mark.no_lambda_cloud
@pytest.mark.no_runpod
@pytest.mark.no_azure
@pytest.mark.parametrize('image_id', [None, 'docker:ubuntu:24.04'])
def test_kubernetes_slurm_ssh_proxy_connection(generic_cloud: str,
                                               image_id: Optional[str]):
    """Test Kubernetes/Slurm SSH proxy connection.
    """
    cluster_name = smoke_tests_utils.get_cluster_name()
    image_id_arg = ''
    if image_id:
        image_id_arg = f'--image-id {image_id}'

    test = smoke_tests_utils.Test(
        'kubernetes_ssh_proxy_connection',
        [
            # Launch a minimal Kubernetes/Slurm cluster for SSH proxy testing
            f'sky launch -y -c {cluster_name} --infra {generic_cloud} {image_id_arg} {smoke_tests_utils.LOW_RESOURCE_ARG} echo "SSH test cluster ready"',
            # Run an SSH command on the cluster.
            f'ssh {cluster_name} echo "SSH command executed"',
        ],
        f'sky down -y {cluster_name}',
        timeout=15 * 60,  # 15 minutes timeout
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
@pytest.mark.no_remote_server
@pytest.mark.no_dependency
def test_slurm_submit_as_authenticated_user():
    """Submit a Slurm allocation as the authenticated user's Unix account."""
    configured_cluster = os.environ.get('SLURM_CLUSTER')
    cluster_names = slurm_utils.get_all_slurm_cluster_names()
    if configured_cluster is None:
        if len(cluster_names) != 1:
            pytest.skip('Set SLURM_CLUSTER when multiple Slurm clusters are '
                        'configured.')
        slurm_cluster = cluster_names[0]
    else:
        matching_clusters = [
            cluster for cluster in cluster_names
            if cluster == configured_cluster or
            cluster.endswith(f'-{configured_cluster}')
        ]
        if not matching_clusters:
            pytest.skip(f'Slurm cluster {configured_cluster!r} is not '
                        'configured in ~/.slurm/config.')
        assert len(matching_clusters) == 1, matching_clusters
        slurm_cluster = matching_clusters[0]

    ssh_config = slurm_utils.get_slurm_ssh_config()
    transport_user = ssh_config.lookup(slurm_cluster)['user']
    assert transport_user != 'ci', (
        'The test must use a distinct SSH transport user, but the configured '
        f'user for {slurm_cluster!r} is already ci.')

    slurm_config_path = os.path.expanduser(slurm_utils.DEFAULT_SLURM_PATH)
    user_check = subprocess.run(
        ['ssh', '-F', slurm_config_path, slurm_cluster, 'getent passwd ci'],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if user_check.returncode != 0:
        pytest.skip(f'Unix user ci is not configured on {slurm_cluster!r}.')
    print(f'Using Slurm cluster {slurm_cluster!r}: '
          f'transport user={transport_user!r}, submit user=\'ci\'')

    name = smoke_tests_utils.get_cluster_name()
    user_id = 'ci-smoke-test'
    name_on_cloud = f'{name}-{user_id}'
    ssh_squeue = shlex.join([
        'ssh', '-F', slurm_config_path, slurm_cluster,
        f'squeue --noheader --name={name_on_cloud} --format=%u'
    ])
    test = smoke_tests_utils.Test(
        'slurm_submit_as_authenticated_user',
        [
            smoke_tests_utils.SKY_API_RESTART,
            'sky check slurm',
            f'sky launch -y -c {name} --infra slurm/{slurm_cluster} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} -- '
            "'test \"$(id -un)\" = ci && echo SLURM_SUBMIT_USER_OK'",
            f'owner=$({ssh_squeue}); '
            'echo "Slurm allocation owner: $owner"; test "$owner" = ci',
            f'logs="$(sky logs {name} 1)"; printf "%s\\n" "$logs"; '
            '[[ "$logs" == *SLURM_SUBMIT_USER_OK* ]]',
        ],
        teardown=(f'sky down -y {name} || true; '
                  f'unset {constants.USER_ENV_VAR} '
                  f'{constants.USER_ID_ENV_VAR}; '
                  f'export {skypilot_config.ENV_VAR_GLOBAL_CONFIG}= && '
                  f'{smoke_tests_utils.SKY_API_RESTART}'),
        timeout=smoke_tests_utils.get_timeout('slurm'),
        env={
            constants.USER_ENV_VAR: 'ci@example.com',
            constants.USER_ID_ENV_VAR: user_id,
        },
        config_dict={
            'slurm': {
                'allowed_clusters': [slurm_cluster],
                'submit_as_user': True,
            },
        },
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_slurm_ssh_agent_auth(generic_cloud: str):
    """Test Slurm SSH authentication via ssh-agent (no IdentityFile in config).

    This tests the fix for IdentitiesOnly=yes preventing ssh-agent fallback.
    The test temporarily removes IdentityFile from ~/.slurm/config and relies
    on ssh-agent for authentication.
    """
    name = smoke_tests_utils.get_cluster_name()

    agent_env_file = f'/tmp/sky_test_ssh_agent_env_{name}'
    backup_config = f'/tmp/sky_test_slurm_config_backup_{name}'

    # Helper to source agent env at start of each command
    source_agent = f'[ -f {agent_env_file} ] && source {agent_env_file};'

    test = smoke_tests_utils.Test(
        'slurm_ssh_agent_auth',
        [
            # Backup config, extract keys, remove IdentityFile lines, start ssh-agent
            f'''
            set -e
            SLURM_CONFIG=~/.slurm/config

            # Backup original config
            cp "$SLURM_CONFIG" {backup_config}
            echo "Backed up config to {backup_config}"

            # Extract unique IdentityFile paths
            IDENTITY_FILES=$(grep -i "^[[:space:]]*IdentityFile" "$SLURM_CONFIG" | awk '{{print $2}}' | sort -u)
            echo "Found identity files: $IDENTITY_FILES"

            # Remove all IdentityFile lines (macOS-compatible)
            grep -v -i "^[[:space:]]*IdentityFile" "$SLURM_CONFIG" > "$SLURM_CONFIG.new" || true
            mv "$SLURM_CONFIG.new" "$SLURM_CONFIG"
            echo "Removed IdentityFile lines from config"
            cat "$SLURM_CONFIG"

            # Start ssh-agent and save env vars
            eval "$(ssh-agent -s)"
            echo "export SSH_AUTH_SOCK=$SSH_AUTH_SOCK" > {agent_env_file}
            echo "export SSH_AGENT_PID=$SSH_AGENT_PID" >> {agent_env_file}

            # Add keys to agent
            for key in $IDENTITY_FILES; do
                expanded_key=$(eval echo "$key")
                if [ -f "$expanded_key" ]; then
                    ssh-add "$expanded_key" 2>/dev/null && echo "Added key: $expanded_key" || true
                fi
            done
            ssh-add -l
            ''',
            f'{source_agent} sky check slurm 2>&1 | tee /dev/stderr | grep -E "(├──|└──)" | grep -v "disabled"',
            f'{source_agent} sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} -- echo "SSH agent auth works"',
            f'{source_agent} sky logs {name} 1 --status',
            f'{source_agent} ssh {name} whoami',
            f'{source_agent} sky status {name} -r | grep UP',
        ],
        # Cleanup: restore config, kill ssh-agent, down cluster
        f'''
        # Restore original config
        [ -f {backup_config} ] && cp {backup_config} ~/.slurm/config && rm -f {backup_config}

        # Kill ssh-agent
        [ -f {agent_env_file} ] && source {agent_env_file} && kill $SSH_AGENT_PID 2>/dev/null || true
        rm -f {agent_env_file}

        # Down the cluster
        sky down -y {name} 2>/dev/null || true
        ''',
    )
    smoke_tests_utils.run_one_test(test)


# Only checks for processes in local machine, so skip remote server test.
# TODO(kevin): Add metrics for number of open SSH tunnels and refactor this test to use it.
@pytest.mark.no_remote_server
@pytest.mark.no_slurm  # Slurm does not support gRPC skylet yet
def test_no_ssh_tunnel_process_leak_after_teardown(generic_cloud: str):
    """Test that no SSH tunnel process leaks after teardown."""
    cluster_name = smoke_tests_utils.get_cluster_name()
    grep_ssh_tunnel_proc = f'ps aux | grep -E "ssh|port-forward" | grep 46590 | grep "{cluster_name if generic_cloud == "kubernetes" else "$IP"}" | grep -v grep'

    test = smoke_tests_utils.Test(
        'no_ssh_tunnel_process_leak_after_teardown',
        [
            # TODO(kevin): remove SKYPILOT_ENABLE_GRPC=1 after it becomes the default.
            f'SKYPILOT_ENABLE_GRPC=1 sky launch -y -c {cluster_name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} echo hi',
            f'IP=$(sky status --ip {cluster_name}) && echo "=== Before ===" && {grep_ssh_tunnel_proc} || exit 1 && '
            f'SKYPILOT_DEBUG=0 sky down -y {cluster_name} && '
            # Should not find any ssh tunnel process after teardown. If found, exit with error.
            f'echo "=== After ===" && ! {grep_ssh_tunnel_proc} && echo "No SSH tunnel process found"',
        ],
        f'sky down -y {cluster_name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


def _find_skylet_tunnel_process(cluster_name: str) -> psutil.Process:
    """Returns the local kubectl port-forward process to the cluster's skylet."""
    remote_port_suffix = f':{constants.SKYLET_GRPC_PORT}'
    candidates = []
    for proc in psutil.process_iter(['name', 'cmdline', 'create_time']):
        cmdline = proc.info['cmdline'] or []
        if (proc.info['name'] == 'kubectl' and 'port-forward' in cmdline and
                any(cluster_name in arg for arg in cmdline) and
                any(arg.endswith(remote_port_suffix) for arg in cmdline)):
            candidates.append(proc)
    assert candidates, (
        f'No kubectl port-forward to port {constants.SKYLET_GRPC_PORT} found '
        f'for cluster {cluster_name}')
    return max(candidates, key=lambda p: p.info['create_time'])


def _queued_stdout_bytes(pid: int) -> int:
    """Returns the bytes waiting to be read in a process's stdout pipe.

    Opening /proc/<pid>/fd/1 yields another reader on the same pipe, and
    FIONREAD reports its queued bytes without consuming them. Linux only.
    """
    fd = os.open(f'/proc/{pid}/fd/1', os.O_RDONLY | os.O_NONBLOCK)
    try:
        mode = os.fstat(fd).st_mode
        assert stat.S_ISFIFO(mode), f'stdout of process {pid} is not a pipe'
        buf = fcntl.ioctl(fd, termios.FIONREAD, struct.pack('i', 0))
        return struct.unpack('i', buf)[0]
    finally:
        os.close(fd)


# Only inspects processes on the local machine, so skip remote server test.
@pytest.mark.kubernetes
@pytest.mark.no_remote_server
def test_kubernetes_skylet_tunnel_survives_many_connections():
    """The skylet gRPC tunnel keeps forwarding after many local connections.

    kubectl port-forward prints a line to stdout for every accepted local
    connection before forwarding it. The API server must keep reading that
    output, or kubectl blocks once the pipe is full: local TCP connects still
    succeed, but no bytes reach the skylet and every gRPC call times out.
    """
    name = smoke_tests_utils.get_cluster_name()
    # Each connection prints ~30 bytes, so this writes well past a 64 KiB
    # pipe buffer.
    num_connections = 3000
    max_queued_bytes = 4096

    def hammer_tunnel() -> Generator[str, None, None]:
        proc = _find_skylet_tunnel_process(name)
        local_port = None
        for arg in proc.info['cmdline']:
            match = re.fullmatch(rf'(\d+):{constants.SKYLET_GRPC_PORT}', arg)
            if match:
                local_port = int(match.group(1))
        assert local_port is not None, proc.info['cmdline']
        yield f'Tunnel process {proc.pid} listens on port {local_port}'

        measure = sys.platform.startswith('linux')
        if measure:
            yield (f'Queued stdout bytes before: '
                   f'{_queued_stdout_bytes(proc.pid)}')
        for _ in range(num_connections):
            with socket.create_connection(('127.0.0.1', local_port), timeout=5):
                pass
        yield f'Opened and closed {num_connections} connections'
        # Let kubectl finish handling the accepted connections.
        time.sleep(5)
        assert proc.is_running(), 'tunnel process exited'
        if measure:
            queued = _queued_stdout_bytes(proc.pid)
            yield f'Queued stdout bytes after: {queued}'
            assert queued < max_queued_bytes, (
                f'{queued} bytes are queued in the tunnel stdout pipe')

    test = smoke_tests_utils.Test(
        'kubernetes_skylet_tunnel_survives_many_connections',
        [
            f'sky launch -y -c {name} --infra kubernetes '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} echo hi',
            f'sky logs {name} 1 --status',
            hammer_tunnel,
            # Skylet calls through a wedged tunnel hang until their gRPC
            # deadline, so bound how long these calls may take.
            f'timeout 60 sky queue {name}',
            f'timeout 60 sky logs {name} 1 --status',
        ],
        f'sky down -y {name}',
        # TODO(kevin): remove SKYPILOT_ENABLE_GRPC=1 after it becomes the default.
        env={'SKYPILOT_ENABLE_GRPC': '1'},
        timeout=smoke_tests_utils.get_timeout('kubernetes'),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.gcp
def test_cluster_setup_num_gpus():
    """Test that the number of GPUs is set correctly in the setup script."""

    setup_yaml = textwrap.dedent(f"""
    resources:
        accelerators: {{L4:2}}

    setup: |
        if [[ "$SKYPILOT_SETUP_NUM_GPUS_PER_NODE" != "2" ]]; then
            exit 1
        fi

    run: |
        echo "Done."
    """)

    with tempfile.NamedTemporaryFile(delete=True) as f:
        f.write(setup_yaml.encode('utf-8'))
        f.flush()
        name = smoke_tests_utils.get_cluster_name()

        test = smoke_tests_utils.Test(
            'test_cluster_setup_num_gpus',
            [
                f's=$(sky launch -y -c {name} {f.name} -y); echo "$s"; echo; echo; echo "$s" | grep "Job finished (status: SUCCEEDED)"',
            ],
            timeout=smoke_tests_utils.get_timeout('gcp'),
            teardown=f'sky down -y {name}',
        )
        smoke_tests_utils.run_one_test(test)


def test_cancel_job_reliability(generic_cloud: str):
    """Test that sky cancel properly terminates running jobs."""
    name = smoke_tests_utils.get_cluster_name()

    # Create a temporary YAML file with a long-running sleep command
    cancel_test_yaml = textwrap.dedent("""
    run: |
        sleep 10000
    """)

    # Helper function to check process count with timeout
    def check_process_count(expected_lines: int, timeout: int = 30) -> str:
        """Check that ps aux | grep 'sleep 10000' shows expected number of lines.

        Note: ps aux | grep includes the grep process itself, so:
        - 3 lines = sleep process + grep process + ssh process to check the process count
        - 2 line = grep process (sleep is gone) + ssh process to check the process count

        Returns a command that will check the process count with retries.
        """
        return (
            f'for i in $(seq 1 {timeout}); do '
            f'  s=$(ssh {name} "ps aux | grep \'sleep 10000\'" 2>/dev/null); '
            f'  count=$(echo "$s" | wc -l || echo 0); '
            f'  if [ "$count" -eq {expected_lines} ]; then '
            f'    echo "Found {expected_lines} line(s) as expected"; '
            f'    exit 0; '
            f'  fi; '
            f'  echo "Waiting for {expected_lines} line(s), found $count, attempt $i/{timeout}"; '
            f'  echo "Output was: $s"; '
            f'  sleep 1; '
            f'done; '
            f'echo "ERROR: Expected {expected_lines} line(s) but found $count"; '
            f'exit 1')

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml') as f:
        f.write(cancel_test_yaml)
        f.flush()

        disk_size_param, _ = smoke_tests_utils.get_disk_size_and_validate_launch_output(
            generic_cloud)

        # Build commands for the test
        commands = [
            # Launch the cluster
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {disk_size_param} {f.name} -d',
            check_process_count(3, timeout=30),
            f'sky cancel {name} 1 -y',
            check_process_count(2, timeout=30),
        ]

        num_iterations = 10
        # Run the cancel test num_iterations times
        # Note: Job 1 is from the cluster launch, so exec jobs start at job 2
        for iteration in range(1, num_iterations):
            job_num = iteration + 1  # Job 1 is from cluster launch
            commands.extend([
                # Launch a new job with the sleep command
                f'sky exec {name} --infra {generic_cloud} {f.name} -d',
                # Check that we see 3 lines (sleep process + grep process itself + ssh process to check the process count)
                check_process_count(3, timeout=30),
                # Cancel the job
                f'sky cancel {name} {job_num} -y',
                # Check that we now see only 2 lines (grep process + ssh process to check the process count)
                check_process_count(2, timeout=30),
            ])

        test = smoke_tests_utils.Test(
            'test_cancel_job_reliability',
            commands,
            f'sky down -y {name}',
            timeout=smoke_tests_utils.get_timeout(generic_cloud) *
            2,  # Longer timeout for 10 iterations
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.aws
def test_docker_pass_redacted(generic_cloud: str):
    fake_token = 'dckr_pat_fakefakefake'
    cluster_yaml = textwrap.dedent(f"""
    name: test_docker_pass

    resources:
      cloud: {generic_cloud}
      region: us-west-1
      image_id: docker:lab3522/ubuntu:latest
      cpus: 2+
      memory: 4GB+

    secrets:
      SKYPILOT_DOCKER_USERNAME: lab3522
      SKYPILOT_DOCKER_PASSWORD: {fake_token}
      SKYPILOT_DOCKER_SERVER: docker.io

    run: echo "Test completed"
    """)
    with tempfile.NamedTemporaryFile(delete=True) as f:
        f.write(cluster_yaml.encode('utf-8'))
        f.flush()
        name = smoke_tests_utils.get_cluster_name()
        test = smoke_tests_utils.Test(
            'test_docker_pass_redacted',
            [
                # Make sure the docker password is not in the output.
                f's=$(sky launch -y -c {name} {f.name} -y 2>&1); echo "$s"; ! echo "$s" | grep -q "{fake_token}"',
            ],
            timeout=smoke_tests_utils.get_timeout(generic_cloud),
            teardown=f'sky down -y {name}',
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
@pytest.mark.no_auto_retry
def test_slurm_multi_node_proctrack():
    """Test Slurm multi-node against proctrack/cgroup behaviour."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'slurm_multi_node_proctrack',
        [
            f'sky launch -y -c {name} --infra slurm --num-nodes 2 tests/test_yamls/slurm_bg_proc.yaml',
            f'sky logs {name} 1 --status',
            f'sky logs {name} 1 | grep "SUCCESS"',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout('slurm'),
    )
    smoke_tests_utils.run_one_test(test)


def test_node_names_single_node(generic_cloud: str):
    """Test that node_names is populated for a single-node cluster."""
    name = smoke_tests_utils.get_cluster_name()
    task = sky.Task(run='echo hello')
    task.set_resources(
        sky.Resources(infra=generic_cloud,
                      **smoke_tests_utils.LOW_RESOURCE_PARAM))
    try:
        sky.get(sky.launch(task, cluster_name=name))
        # Verify node_names is populated
        clusters = sky.get(sky.status())
        cluster = [c for c in clusters if c['name'] == name][0]
        node_names = cluster['node_names']
        assert node_names, f'node_names should not be empty, got: {node_names}'
        print(f'node_names: {node_names}')
    finally:
        sky.get(sky.down(name))


def test_node_names_multi_node(generic_cloud: str):
    """Test that node_names contains multiple nodes for a multi-node cluster."""
    name = smoke_tests_utils.get_cluster_name()
    task = sky.Task(run='echo hello', num_nodes=2)
    task.set_resources(
        sky.Resources(infra=generic_cloud,
                      **smoke_tests_utils.LOW_RESOURCE_PARAM))
    try:
        sky.get(sky.launch(task, cluster_name=name))
        # Verify node_names contains multiple nodes
        clusters = sky.get(sky.status())
        cluster = [c for c in clusters if c['name'] == name][0]
        node_names = cluster['node_names']
        assert node_names, f'node_names should not be empty, got: {node_names}'
        nodes = node_names.split(',')
        assert len(nodes) >= 2, f'Expected 2+ nodes, got {len(nodes)}: {nodes}'
        print(f'node_names: {node_names} ({len(nodes)} nodes)')
    finally:
        sky.get(sky.down(name))
