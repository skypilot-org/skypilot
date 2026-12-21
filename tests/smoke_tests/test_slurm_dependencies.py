"""Slurm dependencies between SkyPilot cluster allocations."""
import os
import subprocess
import sys
import time

import pytest
from smoke_tests import smoke_tests_utils
import yaml

import sky
from sky.provision.slurm import utils as slurm_utils


@pytest.mark.slurm
@pytest.mark.no_remote_server
@pytest.mark.parametrize('num_nodes', [1, 2])
@pytest.mark.parametrize('exit_code', [0, 7])
@pytest.mark.parametrize('container', [False, True],
                         ids=['no-container', 'container'])
def test_slurm_afterok(tmp_path, num_nodes: int, exit_code: int,
                       container: bool):
    """The second sky launch depends on the first allocation's task result."""
    name = smoke_tests_utils.get_cluster_name()
    first, second = f'{name}-a', f'{name}-b'
    cluster = os.environ.get('SLURM_CLUSTER')
    if cluster is None:
        clusters = slurm_utils.get_all_slurm_cluster_names()
        if len(clusters) != 1:
            pytest.skip(
                'Set SLURM_CLUSTER when multiple clusters are configured.')
        cluster = clusters[0]
    cli = [sys.executable, '-c', 'from sky.cli import cli; cli()']
    image_args = ['--image-id', 'docker:ubuntu:22.04'] if container else []
    ssh = [
        'ssh', '-F',
        os.path.expanduser(slurm_utils.DEFAULT_SLURM_PATH), '-o',
        'BatchMode=yes', cluster
    ]

    def run(args):
        result = subprocess.run(args,
                                capture_output=True,
                                text=True,
                                timeout=600,
                                check=False)
        print(result.stdout, result.stderr, flush=True)
        return result

    def queue():
        result = run(ssh + ['squeue --noheader --format="%i|%T|%r|%E|%j"'])
        assert result.returncode == 0
        return [line.split('|') for line in result.stdout.splitlines()]

    launch = None
    try:
        # Keep the completed task's allocation alive until its dependent is
        # confirmed pending, so admission timing cannot bypass the assertion.
        result = run(cli + [
            'launch', '-y', '-c', first, '--infra', f'slurm/{cluster}',
            '--cpus', '1', '--num-nodes',
            str(num_nodes)
        ] + image_args + ['--', f'exit {exit_code}'])
        assert result.returncode == (0 if exit_code == 0 else 100)
        records = sky.get(sky.status(cluster_names=[first]))
        assert len(records) == 1
        cloud_name = records[0]['handle'].cluster_name_on_cloud
        allocations = [row[0] for row in queue() if row[4] == cloud_name]
        assert len(allocations) == 1, allocations
        allocation = allocations[0]
        assert allocation.isdigit(), allocation
        task = tmp_path / 'dependent.yaml'
        task.write_text(
            yaml.safe_dump({
                'resources': {
                    'infra': f'slurm/{cluster}',
                    'cpus': 1
                },
                'config': {
                    'slurm': {
                        'sbatch_options': {
                            'dependency': f'afterok:{allocation}',
                            'kill-on-invalid-dep': 'yes',
                        }
                    }
                },
                'run': 'echo AFTEROK_DEPENDENT_RAN',
            }))
        with (tmp_path / 'dependent.log').open('w+') as log:
            launch = subprocess.Popen(cli +
                                      ['launch', '-y', '-c', second,
                                       str(task)] + image_args,
                                      stdout=log,
                                      stderr=subprocess.STDOUT)
            deadline = time.monotonic() + 180
            dependent = None
            while True:
                assert launch.poll() is None, 'Dependent launch exited early'
                dependents = [
                    row for row in queue()
                    if row[3].split('(')[0] == f'afterok:{allocation}'
                ]
                if dependents:
                    assert len(dependents) == 1, dependents
                    dependent = dependents[0]
                    if dependent[1:3] == ['PENDING', 'Dependency']:
                        break
                    # The dependent is submitted held (reason JobHeldUser)
                    # and only then released; after the release the reason
                    # stays None until the next slurmctld scheduling cycle
                    # sets it to Dependency. Both states are transient, so
                    # keep polling instead of failing.
                    assert dependent[1] == 'PENDING' and dependent[2] in (
                        'JobHeldUser', 'None'), dependent
                if dependent is None:
                    timeout_message = 'Dependent was not submitted'
                else:
                    timeout_message = (
                        'Dependent was found but never became pending with '
                        f'reason Dependency; last seen row: {dependent}')
                assert time.monotonic() < deadline, timeout_message
                time.sleep(2)
            result = run(cli + ['down', '-y', first])
            assert result.returncode == 0
            launch.wait(timeout=600)
            log.seek(0)
            output = log.read()
            print(output, flush=True)
            if exit_code == 0:
                assert launch.returncode == 0, output
                result = run(cli + ['logs', second, '1', '--no-follow'])
                assert result.returncode == 0
                assert 'AFTEROK_DEPENDENT_RAN' in result.stdout
            else:
                assert launch.returncode != 0, output
                # Query the controller so accounting need not be enabled.
                result = run(ssh + [f'scontrol -o show job {dependent[0]}'])
                assert result.returncode == 0
                fields = dict(
                    field.split('=', 1)
                    for field in result.stdout.split()
                    if '=' in field)
                assert fields['JobId'] == dependent[0], fields
                assert fields['JobState'] == 'CANCELLED', fields
                assert fields['Reason'] == 'DependencyNeverSatisfied', fields
                assert fields['NodeList'] in ('', '(null)'), fields

    finally:
        if launch is not None and launch.poll() is None:
            launch.terminate()
            launch.wait(timeout=30)
        result = run(cli + ['down', '-y', first, second])
        assert result.returncode == 0
