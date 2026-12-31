# Smoke tests for SkyPilot for sky launched cluster and cluster job
# Default options are set in pyproject.toml
# Example usage:
# Run all tests except for AWS and Lambda Cloud
# > pytest tests/smoke_tests/test_cluster_job.py
#
# Terminate failed clusters after test finishes
# > pytest tests/smoke_tests/test_cluster_job.py --terminate-on-failure
#
# Re-run last failed tests
# > pytest --lf
#
# Run one of the smoke tests
# > pytest tests/smoke_tests/test_cluster_job.py::test_job_queue
#
# Only run test for AWS + generic tests
# > pytest tests/smoke_tests/test_cluster_job.py --aws
#
# Change cloud for generic tests to aws
# > pytest tests/smoke_tests/test_cluster_job.py --generic-cloud aws

import os
import pathlib
import secrets
import shlex
import tempfile
import textwrap
from typing import Callable, Dict, List, Optional

import jinja2
from passlib import context as passlib_context
import pytest
from smoke_tests import smoke_tests_utils
from smoke_tests.docker import docker_utils
import yaml

import sky
from sky import AWS
from sky import Azure
from sky import GCP
from sky import skypilot_config
from sky.skylet import constants
from sky.utils import common_utils
from sky.utils import resources_utils


# ---------- Modal. ----------
@pytest.mark.modal
def test_modal_basic():
    name = smoke_tests_utils.get_cluster_name()
    resources = smoke_tests_utils.LOW_RESOURCE_ARG
    test = smoke_tests_utils.Test(
        'modal_basic',
        [
            f'sky launch -y -c {name} --infra modal {resources} '
            '-- echo modal-launch',
            f'sky exec {name} -- echo modal-exec',
            f's=$(sky status {name}); echo "$s"; echo "$s" | grep UP',
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Job Queue. ----------
@pytest.mark.no_vast  # Vast has low availability of T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not have T4 GPUs
@pytest.mark.no_fluidstack  # FluidStack DC has low availability of T4 GPUs
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not have T4 gpus
@pytest.mark.no_ibm  # IBM Cloud does not have T4 gpus. run test_ibm_job_queue instead
@pytest.mark.no_scp  # SCP does not have T4 gpus. Run test_scp_job_queue instead
@pytest.mark.no_paperspace  # Paperspace does not have T4 gpus.
@pytest.mark.no_oci  # OCI does not have T4 gpus
@pytest.mark.no_hyperbolic  # Hyperbolic has low availability of T4 GPUs
@pytest.mark.no_seeweb  # Seeweb does not support T4 GPUs
@pytest.mark.no_slurm  # Slurm does not support allocating fractional GPUs in a job. Run test_job_queue_multi_gpu instead
@pytest.mark.resource_heavy
@pytest.mark.parametrize('accelerator', [{'do': 'H100', 'nebius': 'H100'}])
def test_job_queue(generic_cloud: str, accelerator: Dict[str, str]):
    if generic_cloud in ('kubernetes', 'slurm'):
        accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud)
    else:
        accelerator = accelerator.get(generic_cloud, 'T4')
    if not accelerator:
        pytest.skip(f'No available GPUs for {generic_cloud}')
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'job_queue',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus {accelerator} examples/job_queue/cluster.yaml',
            f'sky exec {name} -n {name}-1 -d --gpus {accelerator}:0.5 examples/job_queue/job.yaml',
            f'sky exec {name} -n {name}-2 -d --gpus {accelerator}:0.5 examples/job_queue/job.yaml',
            f'sky exec {name} -n {name}-3 -d --gpus {accelerator}:0.5 examples/job_queue/job.yaml',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-1 | grep RUNNING',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-2 | grep RUNNING',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep PENDING',
            f'sky cancel -y {name} 2',
            'sleep 5',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep RUNNING',
            f'sky cancel -y {name} 3',
            f'sky exec {name} --gpus {accelerator}:0.2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky exec {name} --gpus {accelerator}:1 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky logs {name} 4 --status',
            f'sky logs {name} 5 --status',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Job Queue with Docker. ----------
@pytest.mark.no_fluidstack  # FluidStack does not support docker for now
@pytest.mark.no_lambda_cloud  # Doesn't support Lambda Cloud for now
@pytest.mark.no_ibm  # Doesn't support IBM Cloud for now
@pytest.mark.no_vast  # Vast has low availability of T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not have T4 GPUs
@pytest.mark.no_paperspace  # Paperspace doesn't have T4 GPUs
@pytest.mark.no_scp  # Doesn't support SCP for now
@pytest.mark.no_oci  # Doesn't support OCI for now
@pytest.mark.no_kubernetes  # Doesn't support Kubernetes for now
@pytest.mark.no_hyperbolic  # Doesn't support Hyperbolic for now
@pytest.mark.no_seeweb  # Seeweb does not support Docker images
@pytest.mark.parametrize('accelerator', [{'do': 'H100', 'nebius': 'H100'}])
@pytest.mark.parametrize(
    'image_id',
    [
        'docker:nvidia/cuda:11.8.0-devel-ubuntu18.04',
        'docker:ubuntu:18.04',
        # Test a pinned miniconda image on a supported Debian release
        # (bookworm), with python 3.13 installed by default.
        'docker:continuumio/miniconda3:25.3.1-1',
        # Test python>=3.12 where SkyPilot should automatically create a separate
        # conda env for runtime with python 3.10.
        'docker:continuumio/miniconda3:latest',
        # Axolotl image is a good example custom image that has its conda path
        # set in PATH with dockerfile and uses python>=3.12. It could test:
        #  1. we handle the env var set in dockerfile correctly
        #  2. python>=3.12 works with SkyPilot runtime.
        'docker:winglian/axolotl:main-latest'
    ])
def test_job_queue_with_docker(generic_cloud: str, image_id: str,
                               accelerator: Dict[str, str]):
    accelerator = accelerator.get(generic_cloud, 'T4')
    name = smoke_tests_utils.get_cluster_name() + image_id[len('docker:'):][:4]
    total_timeout_minutes = 40 if generic_cloud == 'azure' else 15
    time_to_sleep = 300 if generic_cloud == 'azure' else 200
    # Nebius support Cuda >= 12.0
    if (image_id == 'docker:nvidia/cuda:11.8.0-devel-ubuntu18.04' and
            generic_cloud == 'nebius'):
        image_id = 'docker:nvidia/cuda:12.1.0-devel-ubuntu18.04'

    test = smoke_tests_utils.Test(
        'job_queue_with_docker',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus {accelerator} --image-id {image_id} examples/job_queue/cluster_docker.yaml',
            f'sky exec {name} -n {name}-1 -d --gpus {accelerator}:0.5 --image-id {image_id} --env TIME_TO_SLEEP={time_to_sleep*2} examples/job_queue/job_docker.yaml',
            f'sky exec {name} -n {name}-2 -d --gpus {accelerator}:0.5 --image-id {image_id} --env TIME_TO_SLEEP={time_to_sleep} examples/job_queue/job_docker.yaml',
            f'sky exec {name} -n {name}-3 -d --gpus {accelerator}:0.5 --image-id {image_id} --env TIME_TO_SLEEP={time_to_sleep} examples/job_queue/job_docker.yaml',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-1 | grep RUNNING',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-2 | grep RUNNING',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep PENDING',
            f'sky cancel -y {name} 2',
            'sleep 5',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep RUNNING',
            f'sky cancel -y {name} 3',
            # Make sure the GPU is still visible to the container.
            f'sky exec {name} --image-id {image_id} nvidia-smi | grep -i "{accelerator}"',
            f'sky logs {name} 4 --status',
            f'sky stop -y {name}',
            # Make sure the job status preserve after stop and start the
            # cluster. This is also a test for the docker container to be
            # preserved after stop and start.
            f'sky start -y {name}',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-1 | grep FAILED',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-2 | grep CANCELLED',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep CANCELLED',
            f'sky exec {name} --gpus {accelerator}:0.2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky exec {name} --gpus {accelerator}:1 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky logs {name} 5 --status',
            f'sky logs {name} 6 --status',
            # Make sure it is still visible after an stop & start cycle.
            f'sky exec {name} --image-id {image_id} nvidia-smi | grep -i "{accelerator}"',
            f'sky logs {name} 7 --status'
        ],
        f'sky down -y {name}',
        timeout=total_timeout_minutes * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.lambda_cloud
def test_lambda_job_queue():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'lambda_job_queue',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.LAMBDA_TYPE} examples/job_queue/cluster.yaml',
            f'sky exec {name} -n {name}-1 --gpus {smoke_tests_utils.LAMBDA_GPU_TYPE}:0.5 -d examples/job_queue/job.yaml',
            f'sky exec {name} -n {name}-2 --gpus {smoke_tests_utils.LAMBDA_GPU_TYPE}:0.5 -d examples/job_queue/job.yaml',
            f'sky exec {name} -n {name}-3 --gpus {smoke_tests_utils.LAMBDA_GPU_TYPE}:0.5 -d examples/job_queue/job.yaml',
            f'sky queue {name} | grep {name}-1 | grep RUNNING',
            f'sky queue {name} | grep {name}-2 | grep RUNNING',
            f'sky queue {name} | grep {name}-3 | grep PENDING',
            f'sky cancel -y {name} 2',
            'sleep 5',
            f'sky queue {name} | grep {name}-3 | grep RUNNING',
            f'sky cancel -y {name} 3',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.ibm
def test_ibm_job_queue():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'ibm_job_queue',
        [
            f'sky launch -y -c {name} --infra ibm --gpus v100',
            f'sky exec {name} -n {name}-1 --infra ibm -d examples/job_queue/job_ibm.yaml',
            f'sky exec {name} -n {name}-2 --infra ibm -d examples/job_queue/job_ibm.yaml',
            f'sky exec {name} -n {name}-3 --infra ibm -d examples/job_queue/job_ibm.yaml',
            f'sky queue {name} | grep {name}-1 | grep RUNNING',
            f'sky queue {name} | grep {name}-2 | grep RUNNING',
            f'sky queue {name} | grep {name}-3 | grep PENDING',
            f'sky cancel -y {name} 2',
            'sleep 5',
            f'sky queue {name} | grep {name}-3 | grep RUNNING',
            f'sky cancel -y {name} 3',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.scp
def test_scp_job_queue():
    name = smoke_tests_utils.get_cluster_name()
    num_of_gpu_launch = 1
    num_of_gpu_exec = 0.5
    test = smoke_tests_utils.Test(
        'SCP_job_queue',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.SCP_TYPE} {smoke_tests_utils.SCP_GPU_V100}:{num_of_gpu_launch} examples/job_queue/cluster.yaml',
            f'sky exec {name} -n {name}-1 {smoke_tests_utils.SCP_GPU_V100}:{num_of_gpu_exec} -d examples/job_queue/job.yaml',
            f'sky exec {name} -n {name}-2 {smoke_tests_utils.SCP_GPU_V100}:{num_of_gpu_exec} -d examples/job_queue/job.yaml',
            f'sky exec {name} -n {name}-3 {smoke_tests_utils.SCP_GPU_V100}:{num_of_gpu_exec} -d examples/job_queue/job.yaml',
            f'sky queue {name} | grep {name}-1 | grep RUNNING',
            f'sky queue {name} | grep {name}-2 | grep RUNNING',
            f'sky queue {name} | grep {name}-3 | grep PENDING',
            f'sky cancel -y {name} 2',
            'sleep 5',
            f'sky queue {name} | grep {name}-3 | grep RUNNING',
            f'sky cancel -y {name} 3',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Vast has low availability of T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not have T4 GPUs
@pytest.mark.no_fluidstack  # FluidStack DC has low availability of T4 GPUs
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not have T4 gpus
@pytest.mark.no_ibm  # IBM Cloud does not have T4 gpus. run test_ibm_job_queue_multinode instead
@pytest.mark.no_paperspace  # Paperspace does not have T4 gpus.
@pytest.mark.no_scp  # SCP does not have T4 gpus.
@pytest.mark.no_oci  # OCI Cloud does not have T4 gpus.
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support multi-node
@pytest.mark.no_slurm  # Slurm does not support allocating fractional GPUs in a job. Run test_job_queue_multi_gpu instead
@pytest.mark.parametrize('accelerator', [{'do': 'H100', 'nebius': 'H100'}])
def test_job_queue_multinode(generic_cloud: str, accelerator: Dict[str, str]):
    if generic_cloud in ('kubernetes', 'slurm'):
        accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud)
    else:
        accelerator = accelerator.get(generic_cloud, 'T4')
    if not accelerator:
        pytest.skip(f'No available GPUs for {generic_cloud}')
    name = smoke_tests_utils.get_cluster_name()
    total_timeout_minutes = 30 if generic_cloud == 'azure' else 15
    test = smoke_tests_utils.Test(
        'job_queue_multinode',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus {accelerator} examples/job_queue/cluster_multinode.yaml',
            f'sky exec {name} -n {name}-1 -d --gpus {accelerator}:0.5 examples/job_queue/job_multinode.yaml',
            f'sky exec {name} -n {name}-2 -d --gpus {accelerator}:0.5 examples/job_queue/job_multinode.yaml',
            f'sky launch -c {name} -n {name}-3 -d --gpus {accelerator}:0.5 examples/job_queue/job_multinode.yaml',
            f's=$(sky queue {name}) && echo "$s" && (echo "$s" | grep {name}-1 | grep RUNNING)',
            f's=$(sky queue {name}) && echo "$s" && (echo "$s" | grep {name}-2 | grep RUNNING)',
            f's=$(sky queue {name}) && echo "$s" && (echo "$s" | grep {name}-3 | grep PENDING)',
            'sleep 90',
            f'sky cancel -y {name} 1',
            'sleep 5',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep SETTING_UP',
            f'sky cancel -y {name} 1 2 3',
            f'sky launch -c {name} -n {name}-4 -d --gpus {accelerator} examples/job_queue/job_multinode.yaml',
            # Test the job status is correctly set to SETTING_UP, during the setup is running,
            # and the job can be cancelled during the setup.
            'sleep 5',
            f's=$(sky queue {name}) && echo "$s" && (echo "$s" | grep {name}-4 | grep SETTING_UP)',
            f'sky cancel -y {name} 4',
            f's=$(sky queue {name}) && echo "$s" && (echo "$s" | grep {name}-4 | grep CANCELLED)',
            f'sky exec {name} --gpus {accelerator}:0.2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky exec {name} --gpus {accelerator}:0.2 --num-nodes 2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky exec {name} --gpus {accelerator}:1 --num-nodes 2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky logs {name} 5 --status',
            f'sky logs {name} 6 --status',
            f'sky logs {name} 7 --status',
        ],
        f'sky down -y {name}',
        timeout=total_timeout_minutes * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_job_queue_multi_gpu(generic_cloud: str):
    accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud,
                                                       count=4)
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'job_queue_multi_gpu',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} --cpus 16 --gpus {accelerator}:4 examples/job_queue/cluster.yaml',
            # Submit job 1 with 1 GPU
            f'sky exec {name} -n {name}-1 -d --gpus {accelerator}:1 "[[ \\$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1; num_devices=\\$(echo \\$CUDA_VISIBLE_DEVICES | tr \',\' \'\\n\' | wc -l); [[ \\$num_devices -eq 1 ]] || exit 1; sleep 30"',
            # Submit job 2 with 2 GPUs
            f'sky exec {name} -n {name}-2 -d --gpus {accelerator}:2 "[[ \\$SKYPILOT_NUM_GPUS_PER_NODE -eq 2 ]] || exit 1; num_devices=\\$(echo \\$CUDA_VISIBLE_DEVICES | tr \',\' \'\\n\' | wc -l); [[ \\$num_devices -eq 2 ]] || exit 1; sleep 30"',
            # Submit job 3 with 4 GPUs - should be blocked until the first two jobs complete
            f'sky exec {name} -n {name}-3 -d --gpus {accelerator}:4 "[[ \\$SKYPILOT_NUM_GPUS_PER_NODE -eq 4 ]] || exit 1; num_devices=\\$(echo \\$CUDA_VISIBLE_DEVICES | tr \',\' \'\\n\' | wc -l); [[ \\$num_devices -eq 4 ]] || exit 1"',
            # First two jobs should be running, and job 3 should be pending.
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-1 | grep RUNNING',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-2 | grep RUNNING',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-3 | grep PENDING',
            'sleep 60',
            # Verify all jobs succeed.
            f'sky logs {name} 1 --status && sky logs {name} 1',
            f'sky logs {name} 2 --status && sky logs {name} 2',
            f'sky logs {name} 3 --status && sky logs {name} 3',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast
@pytest.mark.no_shadeform
@pytest.mark.no_fluidstack
@pytest.mark.no_lambda_cloud
@pytest.mark.no_ibm
@pytest.mark.no_scp
@pytest.mark.no_paperspace
@pytest.mark.no_oci
@pytest.mark.no_hyperbolic
@pytest.mark.no_seeweb
@pytest.mark.parametrize('accelerator', [{'do': 'H100', 'nebius': 'H100'}])
def test_exec_gpu_visibility(generic_cloud: str, accelerator: Dict[str, str]):
    """Test that exec without --gpus hides GPUs, with --gpus exposes them."""
    if generic_cloud in ('kubernetes', 'slurm'):
        accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud,
                                                           count=1)
    else:
        accelerator = accelerator.get(generic_cloud, 'T4')
    if not accelerator:
        pytest.skip(f'No available GPUs for {generic_cloud}')
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'exec_gpu_visibility',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} --gpus {accelerator}:1 -- sleep 1',
            # Without --gpus: CUDA_VISIBLE_DEVICES should be empty
            f'sky exec {name} -- "echo CUDA_VISIBLE_DEVICES=\\$CUDA_VISIBLE_DEVICES"',
            f's=$(sky logs {name} 2); echo "$s" && echo "$s" | grep "CUDA_VISIBLE_DEVICES=$"',
            # With --gpus: CUDA_VISIBLE_DEVICES should be non-empty
            f'sky exec {name} --gpus {accelerator}:1 -- "echo CUDA_VISIBLE_DEVICES=\\$CUDA_VISIBLE_DEVICES"',
            f's=$(sky logs {name} 3); echo "$s" && echo "$s" | grep "CUDA_VISIBLE_DEVICES=[0-9]"',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_fluidstack  # No FluidStack VM has 8 CPUs
@pytest.mark.no_lambda_cloud  # No Lambda Cloud VM has 8 CPUs
@pytest.mark.no_vast  # Vast doesn't guarantee exactly 8 CPUs, only at least.
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic
def test_large_job_queue(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    # For Slurm, by default it will bind to physical cores, which means that when using instance types with
    # simultaneous multithreading (SMT), we would only run half as many parallel tasks,
    # as each task will get 1 core = 2 vCPUs.
    # Plus slurm cant do fracttional CPUs, so we need to use more CPUs to ensure that we can run more tasks in parallel.
    # So we need to use more CPUs to ensure that we can run more tasks in parallel.
    # For other clouds, we use the default 8 CPUs.
    cpus = 8 if generic_cloud != 'slurm' else 16 * 2
    test = smoke_tests_utils.Test(
        'large_job_queue',
        [
            f'sky launch -y -c {name} --cpus {cpus} --infra {generic_cloud}',
            f'for i in `seq 1 75`; do sky exec {name} -n {name}-$i -d "echo $i; sleep 100000000"; done',
            f'sky cancel -y {name} 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16',
            'sleep 90',

            # Each job takes 0.5 CPU and the default VM has 8 CPUs, so there should be 8 / 0.5 = 16 jobs running.
            # Slurm is an exception here, where to get 16 parallel tasks running, we need an equal
            # amount of physical cores, not vCPUs. So assuming the instance type in our slurm custer
            # has two HW threads per core, we then need 16 * 2 = 32 physical cores.
            # The first 16 jobs are canceled, so there should be 75 - 32 = 43 jobs PENDING.
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep -v grep | grep PENDING | wc -l | grep 43',
            # Make sure the jobs are scheduled in FIFO order
            *[
                f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-{i} | grep CANCELLED'
                for i in range(1, 17)
            ],
            *[
                f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-{i} | grep RUNNING'
                for i in range(17, 33)
            ],
            *[
                f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-{i} | grep PENDING'
                for i in range(33, 75)
            ],
            f'sky cancel -y {name} 33 35 37 39 17 18 19',
            *[
                f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-{i} | grep CANCELLED'
                for i in range(33, 40, 2)
            ],
            'sleep 10',
            *[
                f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep {name}-{i} | grep RUNNING'
                for i in [34, 36, 38]
            ],
        ],
        f'sky down -y {name}',
        timeout=25 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_fluidstack  # No FluidStack VM has 8 CPUs
@pytest.mark.no_lambda_cloud  # No Lambda Cloud VM has 8 CPUs
@pytest.mark.no_vast  # No Vast Cloud VM has 8 CPUs
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic
@pytest.mark.resource_heavy
def test_fast_large_job_queue(generic_cloud: str):
    # This is to test the jobs can be scheduled quickly when there are many jobs in the queue.
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'fast_large_job_queue',
        [
            f'sky launch -y -c {name} --cpus 8 --infra {generic_cloud}',
            f'for i in `seq 1 32`; do sky exec {name} -n {name}-$i -d "echo $i"; done',
            'sleep 60',
            f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep -v grep | grep SUCCEEDED | wc -l | grep 32',
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.ibm
def test_ibm_job_queue_multinode():
    name = smoke_tests_utils.get_cluster_name()
    task_file = 'examples/job_queue/job_multinode_ibm.yaml'
    test = smoke_tests_utils.Test(
        'ibm_job_queue_multinode',
        [
            f'sky launch -y -c {name} --infra ibm --gpus v100 --num-nodes 2',
            f'sky exec {name} -n {name}-1 -d {task_file}',
            f'sky exec {name} -n {name}-2 -d {task_file}',
            f'sky launch -y -c {name} -n {name}-3 -d {task_file}',
            f's=$(sky queue {name}) && printf "$s" && (echo "$s" | grep {name}-1 | grep RUNNING)',
            f's=$(sky queue {name}) && printf "$s" && (echo "$s" | grep {name}-2 | grep RUNNING)',
            f's=$(sky queue {name}) && printf "$s" && (echo "$s" | grep {name}-3 | grep SETTING_UP)',
            'sleep 90',
            f's=$(sky queue {name}) && printf "$s" && (echo "$s" | grep {name}-3 | grep PENDING)',
            f'sky cancel -y {name} 1',
            'sleep 5',
            f'sky queue {name} | grep {name}-3 | grep RUNNING',
            f'sky cancel -y {name} 1 2 3',
            f'sky launch -c {name} -n {name}-4 -d {task_file}',
            # Test the job status is correctly set to SETTING_UP, during the setup is running,
            # and the job can be cancelled during the setup.
            f's=$(sky queue {name}) && printf "$s" && (echo "$s" | grep {name}-4 | grep SETTING_UP)',
            f'sky cancel -y {name} 4',
            f's=$(sky queue {name}) && printf "$s" && (echo "$s" | grep {name}-4 | grep CANCELLED)',
            f'sky exec {name} --gpus v100:0.2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky exec {name} --gpus v100:0.2 --num-nodes 2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky exec {name} --gpus v100:1 --num-nodes 2 "[[ \$SKYPILOT_NUM_GPUS_PER_NODE -eq 1 ]] || exit 1"',
            f'sky logs {name} 5 --status',
            f'sky logs {name} 6 --status',
            f'sky logs {name} 7 --status',
        ],
        f'sky down -y {name}',
        timeout=20 * 60,  # 20 mins
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Docker with preinstalled package. ----------
@pytest.mark.no_fluidstack  # Doesn't support Fluidstack for now
@pytest.mark.no_lambda_cloud  # Doesn't support Lambda Cloud for now
@pytest.mark.no_ibm  # Doesn't support IBM Cloud for now
@pytest.mark.no_scp  # Doesn't support SCP for now
@pytest.mark.no_oci  # Doesn't support OCI for now
@pytest.mark.no_kubernetes  # Doesn't support Kubernetes for now
@pytest.mark.no_hyperbolic  # Doesn't support Hyperbolic for now
@pytest.mark.no_shadeform  # Doesn't support Shadeform for now
@pytest.mark.no_seeweb  # Seeweb does not support Docker images
def test_docker_preinstalled_package(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'docker_with_preinstalled_package',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --image-id docker:nginx',
            f'sky exec {name} "nginx -V"',
            f'sky logs {name} 1 --status',
            f'sky exec {name} whoami | grep root',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
@pytest.mark.parametrize(
    'image,pkg_mgr,num_nodes',
    [
        # Both run 2 nodes so the worker-join /dev/tcp probe is exercised on a
        # non-Debian image. rockylinux:9 = community rebuild; redhat/ubi9 =
        # Red Hat's official UBI (the motivating family; ships the free ubi repos).
        ('rockylinux:9', 'dnf', 2),
        ('redhat/ubi9', 'dnf', 2),
    ])
def test_kubernetes_non_debian_image(image, pkg_mgr, num_nodes):
    """Non-Debian images boot on Kubernetes (pkg-manager-agnostic bootstrap).

    The per-node bootstrap detects the image's package manager (dnf here)
    rather than assuming Debian apt/dpkg, so RHEL-family images reach the
    SkyPilot runtime and run jobs. Regression test for the previously
    Debian-only bootstrap, which failed such images during setup with a
    misleading `container not found ("ray-node")`. The 2-node case also covers
    the worker-join /dev/tcp probe.

    All images are glibc-based; Alpine/musl is intentionally excluded (its
    conda/uv runtime is unrelated to this path, and Ray publishes no musl
    wheels). The zypper/openSUSE case was dropped after it proved flaky
    end-to-end; the zypper name mapping is covered by the map_pkg_names unit
    test instead.
    """
    # get_cluster_name() keys off the (shared) test function name, so the
    # parametrized cases would otherwise collide on one cluster name -- append a
    # per-image suffix (e.g. rockyl / ubi9) to keep each unique.
    name = (smoke_tests_utils.get_cluster_name() + '-' +
            image.split(':')[0].split('/')[-1][:6])
    test = smoke_tests_utils.Test(
        'kubernetes_non_debian_image',
        [
            # `sky launch` returns 0 only if the non-apt bootstrap installed the
            # prereqs and ray came up on the non-Debian image.
            # kubernetes.enable_docker is Debian-only by design (its bootstrap
            # installs the Docker CLI via apt and exits 1 otherwise), so a
            # server whose config enables it globally would fail these images
            # during bootstrap before reaching the code under test. This test
            # exercises the non-Debian runtime bootstrap, not Docker -- pin it
            # off for this launch.
            f'sky launch -y -c {name} --infra kubernetes '
            f'--config kubernetes.enable_docker=false '
            f'--num-nodes {num_nodes} {smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'--image-id docker:{image}',
            # Confirm it really ran on the non-Debian image (not a fallback):
            # the image's own package manager is present and apt-get is not.
            f'sky exec {name} '
            f'\'command -v {pkg_mgr} && ! command -v apt-get\'',
            f'sky logs {name} 1 --status',
            # The sshd MaxSessions/MaxStartups tuning must survive on an image
            # where the reload has no systemd AND no `service` command, which is
            # why this PR made that reload best-effort with a SIGHUP fallback.
            # Two assertions:
            #   1. the directives are appended to sshd_config, and
            #   2. `sshd -T` reports them. This is the load-bearing check:
            #      sshd_config is first-wins and RHEL-family images
            #      `Include /etc/ssh/sshd_config.d/*.conf` from line ~15, so an
            #      appended value can be silently shadowed by a drop-in, which
            #      grepping the file alone would not catch. `sshd -T` resolves
            #      includes and precedence.
            # Scope, deliberately: `sshd -T` RE-PARSES the config in a fresh
            # process, so this proves the config a starting/re-execing sshd will
            # use -- not that the already-running daemon reloaded. Asserting the
            # latter needs the live listener's own state, which has no portable
            # probe. `sshd -T` also needs root, which both images here are.
            f'sky exec {name} \''
            f'grep -q "^MaxSessions 200" /etc/ssh/sshd_config && '
            f'grep -q "^MaxStartups 150:30:200" /etc/ssh/sshd_config && '
            f'{{ sshd -T || /usr/sbin/sshd -T || /sbin/sshd -T; }} 2>/dev/null | '
            f'grep -qx "maxsessions 200"\'',
            f'sky logs {name} 2 --status',
        ],
        f'sky down -y {name}',
        # A from-scratch runtime bootstrap on a non-Debian base + image pull is
        # slower than the Debian happy path; give it headroom.
        timeout=25 * 60,
    )
    smoke_tests_utils.run_one_test(test)


def _large_run_task_yaml(path: str) -> None:
    """Write a 2-node task whose run script is deliberately large.

    The driver SkyPilot generates grows with the run script, and its size is
    what decides whether the driver can be inlined into the `kubectl exec`
    request. ~16 KB of inert comments puts it well past what a proxy in front of
    the Kubernetes API accepts, so the submit has to go through the upload path.
    """
    padding = '\n'.join('# ' + 'p' * 76 for _ in range(16 * 1024 // 79))
    task = {
        'num_nodes': 2,
        'resources': dict(smoke_tests_utils.LOW_RESOURCE_PARAM),
        'run': 'echo submitted-from-rank-$SKYPILOT_NODE_RANK\n' + padding +
               '\n',
    }
    with open(path, 'w', encoding='utf-8') as f:
        yaml.safe_dump(task, f)


@pytest.mark.kubernetes
def test_kubernetes_large_job_submit_uploads_driver():
    """A job whose driver is too big for the exec request URL still submits.

    `kubectl exec` carries its command as URL query parameters, so an inlined
    job driver travels in the request URI, percent-encoded. Proxies in front of
    the Kubernetes API cap that far below the OS command line limit, so SkyPilot
    sizes the inline/upload decision against the request URL for Kubernetes and
    uploads anything larger.

    This asserts the end result -- a large multi-node submit works and runs on
    every node -- rather than which path it took. Which path ran is only visible
    from inside the pod as the driver file's permissions, and that turned out
    not to be a stable signal: it depends on the image's umask, and a cluster
    has been observed writing 755 on every path. The sizing decision itself is
    pinned by the unit tests in tests/unit_tests/test_sky/utils/
    test_command_runner.py, which do fail when the fix is reverted.
    """
    if smoke_tests_utils.is_grpc_enabled_test():
        # With gRPC the driver rides in a QueueJobRequest and skylet writes it
        # server-side, so no request URL is involved and there is no size
        # decision to exercise.
        pytest.skip('Kubernetes exec URL sizing does not apply to the gRPC '
                    'submit path')
    name = smoke_tests_utils.get_cluster_name()
    task_yaml = os.path.join(tempfile.gettempdir(), f'{name}-large-run.yaml')
    _large_run_task_yaml(task_yaml)
    test = smoke_tests_utils.Test(
        'kubernetes_large_job_submit_uploads_driver',
        [
            f'sky launch -y -c {name} --infra kubernetes {task_yaml}',
            f'sky logs {name} 1 --status',
            f'sky logs {name} 1 | grep submitted-from-rank-0',
            f'sky logs {name} 1 | grep submitted-from-rank-1',
        ],
        f'sky down -y {name}; rm -f {task_yaml}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_docker_preinstalled_package_slurm_sqsh(generic_cloud: str):
    """Test local .sqsh container images on Slurm (both absolute and relative paths)."""
    name = smoke_tests_utils.get_cluster_name()
    name_rel = f'{name}-rel'

    # Parse "sky check slurm" output: "    ├── cluster: enabled" -> "cluster"
    # sed strips ANSI escape codes from colored output
    get_slurm_cluster = ("sky check slurm 2>&1 | "
                         "sed 's/\\x1b\\[[0-9;]*m//g' | "
                         "grep -E '(├──|└──)' | "
                         "grep 'enabled' | "
                         "head -1 | "
                         "awk -F': ' '{print $1}' | "
                         "awk '{print $NF}'")

    test = smoke_tests_utils.Test(
        'docker_preinstalled_sqsh',
        [
            # Get slurm cluster name and remote home directory
            f'SLURM_CLUSTER=$({get_slurm_cluster}) && '
            f'echo "Using Slurm cluster: $SLURM_CLUSTER" && '
            f'SLURM_HOME=$(ssh -F ~/.slurm/config $SLURM_CLUSTER "echo \\$HOME") && '
            f'echo "Remote home: $SLURM_HOME" && '
            # Import nginx image to create .sqsh file in ~/nginx+latest.sqsh
            f'ssh -F ~/.slurm/config $SLURM_CLUSTER "srun enroot import docker://nginx:latest" && '
            # Test 1: Absolute path - launch with full path to .sqsh
            f'sky launch -y -c {name} --infra slurm/$SLURM_CLUSTER '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'--image-id docker:$SLURM_HOME/nginx+latest.sqsh -- nginx -V',
            # Verify absolute path worked
            f'sky logs {name} 1 --status',
            f'sky exec {name} whoami | grep root',
            # Test 2: Relative path - must use ./ prefix for pyxis
            f'SLURM_CLUSTER=$({get_slurm_cluster}) && '
            f'sky launch -y -c {name_rel} --infra slurm/$SLURM_CLUSTER '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'--image-id docker:./nginx+latest.sqsh -- nginx -V',
            # Verify relative path worked
            f'sky logs {name_rel} 1 --status',
            f'sky exec {name} whoami | grep root',
        ],
        f'sky down -y {name} {name_rel}; '
        f'SLURM_CLUSTER=$({get_slurm_cluster}) && '
        f'ssh -F ~/.slurm/config $SLURM_CLUSTER "rm -f ~/nginx+latest.sqsh"',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_slurm_container_stop_start(generic_cloud: str):
    """A Slurm container keeps its state, job queue, and logs after restart."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'slurm_container_stop_start',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            '--image-id docker:ubuntu:24.04 -- '
            "'echo pre-stop-job-1; echo generation-1 > /snapshot_marker; "
            "apt-get update; apt-get install -y tree'",
            f'sky logs {name} 1 --status',
            f'sky exec {name} -- echo pre-stop-job-2',
            f'sky logs {name} 2 --status',
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=smoke_tests_utils.get_timeout('slurm')),
            f'sky start -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout('slurm')),
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_matching_job_id(
                cluster_name=name,
                job_id='1',
                job_status=[sky.JobStatus.SUCCEEDED],
                timeout=60),
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_matching_job_id(
                cluster_name=name,
                job_id='2',
                job_status=[sky.JobStatus.SUCCEEDED],
                timeout=60),
            f'logs="$(sky logs {name} 1 --no-follow)"; '
            'printf "%s\\n" "$logs"; '
            '[[ "$logs" == *pre-stop-job-1* ]]',
            f'logs="$(sky logs {name} 2 --no-follow)"; '
            'printf "%s\\n" "$logs"; '
            '[[ "$logs" == *pre-stop-job-2* ]]',
            f'sky exec {name} -- '
            "'test \"$(cat /snapshot_marker)\" = generation-1; "
            "dpkg -s tree'",
            f'sky logs {name} 3 --status',
            f'ssh {name} \'test "$(cat /snapshot_marker)" = generation-1\'',
            f'sky down -y {name}',
        ],
        f'sky down -y {name} || true',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_slurm_container_stop_start_multi_node(generic_cloud: str):
    """Each Slurm node restores the snapshot from its previous rank."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'slurm_container_stop_start_multi_node',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'--num-nodes 2 {smoke_tests_utils.LOW_RESOURCE_ARG} '
            '--image-id docker:ubuntu:24.04 -- '
            "'echo pre-stop-rank-$SKYPILOT_NODE_RANK; "
            "echo rank-$SKYPILOT_NODE_RANK > /snapshot_rank_marker'",
            f'sky logs {name} 1 --status',
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=smoke_tests_utils.get_timeout('slurm')),
            f'sky start -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout('slurm')),
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_matching_job_id(
                cluster_name=name,
                job_id='1',
                job_status=[sky.JobStatus.SUCCEEDED],
                timeout=60),
            f'logs="$(sky logs {name} 1 --no-follow)"; '
            'printf "%s\\n" "$logs"; '
            '[[ "$logs" == *pre-stop-rank-0* ]]; '
            '[[ "$logs" == *pre-stop-rank-1* ]]',
            f'sky exec {name} --num-nodes 2 -- '
            "'test \"$(cat /snapshot_rank_marker)\" = "
            "\"rank-$SKYPILOT_NODE_RANK\"; "
            "echo restored-rank-$SKYPILOT_NODE_RANK'",
            f'sky logs {name} 2 --status',
            f'ssh {name} '
            '\'test "$(cat /snapshot_rank_marker)" = rank-0\'',
            f'sky down -y {name}',
        ],
        f'sky down -y {name} || true',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_slurm_container_autostop(generic_cloud: str):
    """`-i 1` stops a container cluster with no client action.

    Skylet performs the same snapshot-and-release procedure as `sky stop`,
    and `sky start` afterwards restores the snapshot like a manual stop.
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'slurm_container_autostop',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} -i 1 '
            '--image-id docker:ubuntu:24.04 -- '
            '"echo pre-stop-job-1; echo generation-1 > /snapshot_marker"',
            f'sky logs {name} 1 --status',
            # The cluster stops itself once idle; the API server's refresh
            # converges the record to STOPPED.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=smoke_tests_utils.get_timeout('slurm')),
            f'sky start -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=smoke_tests_utils.get_timeout('slurm')),
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_matching_job_id(
                cluster_name=name,
                job_id='1',
                job_status=[sky.JobStatus.SUCCEEDED],
                timeout=60),
            f'logs="$(sky logs {name} 1 --no-follow)"; '
            'printf "%s\\n" "$logs"; '
            '[[ "$logs" == *pre-stop-job-1* ]]',
            f"sky exec {name} -- "
            "'test \"$(cat /snapshot_marker)\" = generation-1'",
            f'sky logs {name} 2 --status',
            # Autostop can be set and cleared on the running cluster.
            f'sky autostop -y {name} -i 20',
            f'status="$(sky status {name})"; printf "%s\\n" "$status"; '
            '[[ "$status" == *"20m"* ]]',
            f'sky autostop -y {name} --cancel',
            f'status="$(sky status {name})"; printf "%s\\n" "$status"; '
            '[[ "$status" != *"20m"* ]]',
            f'sky down -y {name}',
        ],
        f'sky down -y {name} || true',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.slurm
def test_slurm_container_autodown(generic_cloud: str):
    """`-i 1 --down` fully terminates the cluster and its snapshot."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'slurm_container_autodown',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} -i 1 --down '
            '--image-id docker:ubuntu:24.04 -- "echo down-job-1"',
            f'sky logs {name} 1 --status',
            # The cluster downs itself once idle; the refresh removes the
            # record and no snapshot is left behind.
            smoke_tests_utils.get_cmd_wait_until_cluster_is_not_found(
                cluster_name=name,
                timeout=smoke_tests_utils.get_timeout('slurm')),
            # A down leaves no snapshot to restore, so the cluster cannot
            # be started again.
            f'sky start -y {name} 2>&1 | '
            'grep -q "Cluster(s) not found"',
        ],
        f'sky down -y {name} || true',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Submitting multiple tasks to the same cluster. ----------
@pytest.mark.no_vast  # Vast has low availability of T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not have T4 GPUs
@pytest.mark.no_fluidstack  # FluidStack DC has low availability of T4 GPUs
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not have T4 gpus
@pytest.mark.no_paperspace  # Paperspace does not have T4 gpus
@pytest.mark.no_ibm  # IBM Cloud does not have T4 gpus
@pytest.mark.no_scp  # SCP does not have T4 gpus
@pytest.mark.no_oci  # OCI Cloud does not have T4 gpus
@pytest.mark.no_do  # DO does not have T4 gpus
@pytest.mark.no_nebius  # Nebius does not have T4 gpus
@pytest.mark.no_hyperbolic  # Hyperbolic has low availability of T4 GPUs
@pytest.mark.no_seeweb  # Seeweb does not have T4 gpus
@pytest.mark.resource_heavy
@pytest.mark.no_dependency  # Restarts the API server, which needs server dependencies.
def test_multi_echo(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    use_spot = True
    accelerator = 'T4'
    if generic_cloud in ('kubernetes', 'slurm'):
        # Slurm and Kubernetes do not support spot instances
        use_spot = False
        accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud)
        if not accelerator:
            pytest.fail(f'No GPUs available for {generic_cloud}.')

    # Determine timeout for 15 running jobs check: 2 min for remote server, single check for local
    is_remote = smoke_tests_utils.is_remote_server_test()

    # Wait loop to check for failures periodically
    wait_for_no_failures = (
        'start_time=$SECONDS; '
        'while true; do '
        's=$(sky queue {cluster_name}); '
        'echo "$s"; '
        'echo; '
        'echo; '
        'if echo "$s" | grep "FAILED"; then '
        '  echo "Found FAILED jobs, exiting"; '
        '  exit 1; '
        'fi; '
        'if (( $SECONDS - $start_time > 70 )); then '
        '  echo "No failures detected after 70 seconds, proceeding"; '
        '  break; '
        'fi; '
        'echo "Waiting and checking for failures..."; '
        'sleep 10; '
        'done').format(cluster_name=name)

    # Check for at least 15 RUNNING jobs
    # Remote server: while loop with 2 min timeout, wait if less than 15 running
    # Local server: single check, exit if less than 15 running
    if is_remote:
        wait_for_15_running = (
            'start_time=$SECONDS; '
            'while true; do '
            's=$(sky queue {cluster_name}); '
            'echo "$s"; '
            'echo; '
            'echo; '
            'running_count=$(echo "$s" | grep "RUNNING" | wc -l); '
            'echo "Current RUNNING jobs: $running_count"; '
            'if [ "$running_count" -eq 0 ]; then '
            '  echo "No running jobs found, exiting"; '
            '  exit 1; '
            'fi; '
            'if [ "$running_count" -ge 15 ]; then '
            '  echo "Found at least 15 RUNNING jobs, proceeding"; '
            '  break; '
            'fi; '
            'if (( $SECONDS - $start_time > 120 )); then '
            '  echo "Timeout after 120 seconds waiting for 15 RUNNING jobs"; '
            '  exit 1; '
            'fi; '
            'echo "Waiting for at least 15 RUNNING jobs (current: $running_count)..."; '
            'sleep 10; '
            'done').format(cluster_name=name)
    else:
        # Local server: single check only
        wait_for_15_running = (
            's=$(sky queue {cluster_name}); '
            'echo "$s"; '
            'echo; '
            'echo; '
            'running_count=$(echo "$s" | grep "RUNNING" | wc -l); '
            'echo "Current RUNNING jobs: $running_count"; '
            'if [ "$running_count" -lt 15 ]; then '
            '  echo "Found less than 15 RUNNING jobs ($running_count), exiting"; '
            '  exit 1; '
            'fi; '
            'echo "Found at least 15 RUNNING jobs, proceeding"; ').format(
                cluster_name=name)

    # Build commands list - skip API server restart for remote server tests
    restart = []
    auth_prefix = ''
    if not is_remote:
        # TODO(aylei): also test local API server after we have rate limit in local mode
        # Use deploy mode to avoid ulimited concurrency requests exhausts the CPU.
        # A --deploy server with auth on admits loopback callers only with
        # credentials, so bootstrap a basic-auth admin and send them. Random
        # per run: the server binds 0.0.0.0 and the account outlives the test,
        # and the bootstrap skips a user name that already exists.
        user = f'multiecho-{secrets.token_hex(4)}'
        password = secrets.token_hex(16)
        # Low rounds: the server verifies the hash on every request.
        pw_hash = passlib_context.CryptContext(['bcrypt'],
                                               bcrypt__rounds=4).hash(password)
        restart.append(
            f'export {constants.ENV_VAR_ENABLE_BASIC_AUTH}=true && '
            f'export {constants.SKYPILOT_INITIAL_BASIC_AUTH}=\'{user}:{pw_hash}\' && '
            'sky api stop && sky api start --deploy')
        auth_prefix = (f'export {constants.SKY_API_SERVER_URL_ENV_VAR}='
                       f'http://{user}:{password}@127.0.0.1:46580; ')

    commands = [
        f'python examples/multi_echo.py {name} {generic_cloud} {int(use_spot)} {accelerator}',
        wait_for_no_failures,
        # Make sure that our job scheduler is fast enough to have at least
        # 15 RUNNING jobs in parallel.
        wait_for_15_running,
        # Final check for failures
        f's=$(sky queue {name}); echo "$s"; echo; echo; echo "$s" | grep "FAILED" && exit 1 || true',
        # This is to make sure we can finish job 32 before the test timeout.
        f'until sky logs {name} 32 --status; do echo "Waiting for job 32 to finish..."; sleep 10; done',
    ] + [
        # Ensure jobs succeeded.
        smoke_tests_utils.
        get_cmd_wait_until_job_status_contains_matching_job_id(
            cluster_name=name,
            job_id=i + 1,
            job_status=[sky.JobStatus.SUCCEEDED],
            timeout=120) for i in range(32)
    ] + [
        # ssh record will only be created on cli command like sky status on client side.
        f'sky status {name}',
        # Ensure monitor/autoscaler didn't crash on the 'assert not
        # unfulfilled' error.  If process not found, grep->ssh returns 1.
        f'ssh {name} \'ps aux | grep "[/]"monitor.py\''
    ]

    test = smoke_tests_utils.Test(
        'multi_echo',
        restart + [auth_prefix + cmd for cmd in commands],
        # The teardown restarts a local-only server, which needs no credentials.
        (f'sky down -y {name}' if is_remote else
         f'{skypilot_config.ENV_VAR_GLOBAL_CONFIG}=${skypilot_config.ENV_VAR_GLOBAL_CONFIG}_ORIGINAL sky api stop && '
         f'{skypilot_config.ENV_VAR_GLOBAL_CONFIG}=${skypilot_config.ENV_VAR_GLOBAL_CONFIG}_ORIGINAL sky api start; '
         f'sky down -y {name}'),
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Task: 1 node training. ----------
@pytest.mark.no_vast  # Vast has low availability of T4 GPUs
@pytest.mark.no_shadeform  # Shadeform does not have T4 GPUs
@pytest.mark.no_fluidstack  # Fluidstack does not have T4 gpus for now
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not have V100 gpus
@pytest.mark.no_ibm  # IBM cloud currently doesn't provide public image with CUDA
@pytest.mark.no_scp  # SCP does not have T4 gpus. Run test_scp_huggingface instead.
@pytest.mark.no_hyperbolic  # Hyperbolic has low availability of T4 GPUs
@pytest.mark.no_seeweb  # Seeweb does not support T4 GPUs
@pytest.mark.resource_heavy
@pytest.mark.parametrize('accelerator', [{'do': 'H100', 'nebius': 'L40S'}])
def test_huggingface(generic_cloud: str, accelerator: Dict[str, str]):
    if generic_cloud in ('kubernetes', 'slurm'):
        accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud)
        if not accelerator:
            pytest.fail(f'No GPUs available for {generic_cloud}.')
    else:
        accelerator = accelerator.get(generic_cloud, 'T4')
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'huggingface_glue_imdb_app',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus {accelerator} examples/huggingface_glue_imdb_app.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky exec {name} --gpus {accelerator} examples/huggingface_glue_imdb_app.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.aws
def test_huggingface_arm64(generic_cloud: str):
    accelerator = 'T4g'
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'huggingface_glue_imdb_app_arm',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus {accelerator} examples/huggingface_glue_imdb_app_arm.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky exec {name} --gpus {accelerator} examples/huggingface_glue_imdb_app_arm.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.lambda_cloud
def test_lambda_huggingface(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'lambda_huggingface_glue_imdb_app',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.LAMBDA_TYPE} {smoke_tests_utils.LOW_RESOURCE_ARG} examples/huggingface_glue_imdb_app.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky exec {name} {smoke_tests_utils.LAMBDA_TYPE} examples/huggingface_glue_imdb_app.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.scp
def test_scp_huggingface(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    num_of_gpu_launch = 1
    test = smoke_tests_utils.Test(
        'SCP_huggingface_glue_imdb_app',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.SCP_TYPE} {smoke_tests_utils.SCP_GPU_V100}:{num_of_gpu_launch} examples/huggingface_glue_imdb_app.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky exec {name} {smoke_tests_utils.SCP_TYPE} {smoke_tests_utils.SCP_GPU_V100}:{num_of_gpu_launch} examples/huggingface_glue_imdb_app.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Inferentia. ----------
@pytest.mark.aws
def test_inferentia():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'test_inferentia',
        [
            f'sky launch -y -c {name} -t inf2.xlarge -- echo hi',
            f'sky exec {name} --gpus Inferentia2:1 echo hi',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- TPU VM. ----------
@pytest.mark.skip(reason='We are having trouble getting TPUs in GCP.')
@pytest.mark.gcp
@pytest.mark.tpu
def test_tpu_vm():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'tpu_vm_app',
        [
            f'sky launch -y -c {name} examples/tpu/tpuvm_mnist.yaml',
            f'sky logs {name} 1',  # Ensure the job finished.
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky stop -y {name}',
            f's=$(sky status {name} --refresh); echo "$s"; echo; echo; echo "$s"  | grep {name} | grep STOPPED',  # Ensure the cluster is STOPPED.
            # Use retry: guard against transient errors observed for
            # just-stopped TPU VMs (#962).
            f'sky start --retry-until-up -y {name}',
            f'sky exec {name} examples/tpu/tpuvm_mnist.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
            f'sky stop -y {name}',
        ],
        f'sky down -y {name}',
        timeout=30 * 60,  # can take 30 mins
    )
    smoke_tests_utils.run_one_test(test)


# ---------- TPU VM Pod. ----------
@pytest.mark.skip(reason='We are having trouble getting TPUs in GCP.')
@pytest.mark.gcp
@pytest.mark.tpu
def test_tpu_vm_pod():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'tpu_pod',
        [
            f'sky launch -y -c {name} examples/tpu/tpuvm_mnist.yaml --gpus tpu-v2-32 --use-spot --zone europe-west4-a',
            f'sky logs {name} 1',  # Ensure the job finished.
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=30 * 60,  # can take 30 mins
    )
    smoke_tests_utils.run_one_test(test)


# ---------- TPU Pod Slice on GKE. ----------
@pytest.mark.kubernetes
@pytest.mark.skip
def test_tpu_pod_slice_gke():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'tpu_pod_slice_gke',
        [
            f'sky launch -y -c {name} examples/tpu/tpuvm_mnist.yaml --cloud kubernetes --gpus tpu-v5-lite-podslice',
            f'sky logs {name} 1',  # Ensure the job finished.
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky exec {name} "conda activate flax; python -c \'import jax; print(jax.devices()[0].platform);\' | grep tpu || exit 1;"',  # Ensure TPU is reachable.
            f'sky logs {name} 2 --status'
        ],
        f'sky down -y {name}',
        timeout=30 * 60,  # can take 30 mins
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Simple apps. ----------
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support multi-node
def test_multi_hostname(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    total_timeout_minutes = 25 if generic_cloud == 'azure' else 15
    test = smoke_tests_utils.Test(
        'multi_hostname',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} examples/multi_hostname.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky logs {name} 1 | grep "My hostname:" | wc -l | grep 2',  # Ensure there are 2 hosts.
            f'sky exec {name} examples/multi_hostname.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud,
                                              total_timeout_minutes * 60),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support multi-node
def test_multi_node_failure(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'multi_node_failure',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/failed_worker_setup.yaml || [ $? -eq 100 ]',
            f'sky logs {name} 1 --status | grep FAILED_SETUP',  # Ensure the job setup failed.
            f'sky exec {name} tests/test_yamls/failed_worker_run.yaml || [ $? -eq 100 ]',
            f'sky logs {name} 2 --status | grep FAILED',  # Ensure the job failed.
            f'sky logs {name} 2 | grep "My hostname:" | wc -l | grep 2',  # Ensure there 2 of the hosts printed their hostname.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.parametrize('exit_code,job_status', [(1, 'FAILED'),
                                                  (0, 'SUCCEEDED')])
def test_escaped_output_holder(generic_cloud: str, exit_code: int,
                               job_status: str):
    """The job reports its command's exit code, not the escaped holder's."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        f'escaped_output_holder_exit_{exit_code}',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --env EXIT_CODE={exit_code} tests/test_yamls/escaped_output_holder.yaml || [ $? -eq 100 ]',
            f'sky logs {name} 1 --status | grep -w {job_status}',
            f'sky logs {name} 1 | grep "Terminating process"',
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support multi-node
def test_torchrun_one_rank_crash(generic_cloud: str):
    """A crash on one rank of a multi-node torchrun job fails the job.

    The crashed rank's multiprocessing helpers keep the job's output open,
    and the other node's ranks wait for it forever. Without the escaped
    writer reaper the job stays RUNNING until the test times out.
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'torchrun_one_rank_crash',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/torchrun_one_rank_crash.yaml || [ $? -eq 100 ]',
            f'sky logs {name} 1 --status | grep -w FAILED',
            f'sky logs {name} 1 | grep "Terminating process"',
        ],
        f'sky down -y {name}',
        timeout=smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- EFA. ----------
@pytest.mark.aws
def test_efa():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'efa',
        [
            # Use any_of with multiple EFA-capable instance types across all
            # AWS regions for better resource availability.
            f'sky launch -y -c {name} tests/smoke_tests/test_yamls/test_efa.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky logs {name} 1 | grep "Selected provider is efa, fabric is efa"',  # Ensure efa is enabled.
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on GCP. ----------
@pytest.mark.gcp
def test_gcp_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'gcp_http_server_with_custom_ports',
        [
            f'sky launch -y -d -c {name} --infra gcp {smoke_tests_utils.LOW_RESOURCE_ARG} examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 5); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 10; done; if [ "$success" = false ]; then exit 1; fi',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on AWS. ----------
@pytest.mark.aws
def test_aws_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'aws_http_server_with_custom_ports',
        [
            f'sky launch -y -d -c {name} --infra aws {smoke_tests_utils.LOW_RESOURCE_ARG} examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 5); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 10; done; if [ "$success" = false ]; then exit 1; fi'
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on Azure. ----------
@pytest.mark.azure
def test_azure_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'azure_http_server_with_custom_ports',
        [
            f'sky launch -y -d -c {name} --infra azure {smoke_tests_utils.LOW_RESOURCE_ARG} examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 5); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 10; done; if [ "$success" = false ]; then exit 1; fi'
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on Kubernetes. ----------
@pytest.mark.kubernetes
@pytest.mark.no_remote_server
def test_kubernetes_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'kubernetes_http_server_with_custom_ports',
        [
            f'sky launch -y -d -c {name} --infra kubernetes examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 100); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 5; done; if [ "$success" = false ]; then exit 1; fi'
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on Paperspace. ----------
@pytest.mark.paperspace
def test_paperspace_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'paperspace_http_server_with_custom_ports',
        [
            f'sky launch -y -d -c {name} --infra paperspace examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 5); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 10; done; if [ "$success" = false ]; then exit 1; fi',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on RunPod. ----------
@pytest.mark.runpod
def test_runpod_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'runpod_http_server_with_custom_ports',
        [
            # RunPod CPU instances have a maximum local disk size limit of 10x number of vCPUs.
            f'sky launch -y -d -c {name} --infra runpod --disk-size 20 examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 5); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 10; done; if [ "$success" = false ]; then exit 1; fi',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Web apps with custom ports on SCP. ----------
@pytest.mark.scp
def test_scp_http_server_with_custom_ports():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'scp_http_server_with_custom_ports',
        [
            f'sky launch -y -d -c {name} --cloud scp {smoke_tests_utils.LOW_RESOURCE_ARG} examples/http_server_with_custom_ports/task.yaml',
            f'until SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}; do sleep 10; done',
            # Retry a few times to avoid flakiness in ports being open.
            f'ip=$(SKYPILOT_DEBUG=0 sky status --endpoint 33828 {name}); success=false; for i in $(seq 1 5); do if curl $ip | grep "<h1>This is a demo HTML page.</h1>"; then success=true; break; fi; sleep 10; done; if [ "$success" = false ]; then exit 1; fi'
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Labels from task on AWS (instance_tags) ----------
@pytest.mark.aws
def test_task_labels_aws():
    if smoke_tests_utils.is_remote_server_test():
        pytest.skip('Skipping test_task_labels on remote server')
    name = smoke_tests_utils.get_cluster_name()
    template_str = pathlib.Path(
        'tests/test_yamls/test_labels.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    content = template.render(cloud='aws', region='us-east-1')
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(content)
        f.flush()
        file_path = f.name
        test = smoke_tests_utils.Test(
            'task_labels_aws',
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd('aws', name),
                f'sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} {file_path}',
                # Verify with aws cli that the tags are set.
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name, 'aws ec2 describe-instances '
                    '--query "Reservations[*].Instances[*].InstanceId" '
                    '--filters "Name=instance-state-name,Values=running" '
                    f'--filters "Name=tag:skypilot-cluster-name,Values={name}*" '
                    '--filters "Name=tag:inlinelabel1,Values=inlinevalue1" '
                    '--filters "Name=tag:inlinelabel2,Values=inlinevalue2" '
                    '--region us-east-1 --output text'),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Labels from task on GCP (labels) ----------
@pytest.mark.gcp
def test_task_labels_gcp():
    name = smoke_tests_utils.get_cluster_name()
    template_str = pathlib.Path(
        'tests/test_yamls/test_labels.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    content = template.render(cloud='gcp')
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(content)
        f.flush()
        file_path = f.name
        test = smoke_tests_utils.Test(
            'task_labels_gcp',
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd('gcp', name),
                f'sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} {file_path}',
                # Verify with gcloud cli that the tags are set
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    cmd=
                    (f'gcloud compute instances list --filter="name~\'^{name}\' AND '
                     'labels.inlinelabel1=\'inlinevalue1\' AND '
                     'labels.inlinelabel2=\'inlinevalue2\'" '
                     '--format="value(name)" | grep .')),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Remote identity on Azure ----------
@pytest.mark.azure
def test_azure_remote_identity():
    """Test Azure remote_identity with SERVICE_ACCOUNT and LOCAL_CREDENTIALS.

    Verifies that:
    1. With SERVICE_ACCOUNT, Azure credentials are not uploaded and the
       VM has a managed identity.
    2. With LOCAL_CREDENTIALS, Azure credentials are uploaded.
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'azure_remote_identity',
        [
            # Test SERVICE_ACCOUNT: credentials should NOT be uploaded
            f'sky launch -y -c {name} --cloud azure '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            'tests/test_yamls/test_azure_remote_identity_service_account.yaml',
            f'sky logs {name} 1 --status',
            f'sky down -y {name}',
            # Test LOCAL_CREDENTIALS: credentials should be uploaded
            f'sky launch -y -c {name} --cloud azure '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} '
            'tests/test_yamls/test_azure_remote_identity_local_creds.yaml',
            f'sky logs {name} 1 --status',
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Custom VNet on Azure ----------
@pytest.mark.azure
def test_azure_vpc_name():
    """Test Azure vpc_name with a custom VNet.

    Selects the second subnet of a custom VNet, verifies the VM's NIC,
    and checks that a nonexistent subnet fails without falling back.
    """
    name = smoke_tests_utils.get_cluster_name()
    vnet_name = f'sky-test-vnet-{name}'
    rg_name = f'sky-test-rg-{name}'
    region = 'eastus'
    template_str = pathlib.Path(
        'tests/test_yamls/test_azure_vpc.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    content = template.render(vpc_name=vnet_name,
                              region=region,
                              subnet_id='SUBNET_ID')
    invalid_name = f'{name}-invalid'
    with tempfile.TemporaryDirectory() as temp_dir:
        template_path = pathlib.Path(temp_dir) / 'template.yaml'
        template_path.write_text(content)
        file_path = pathlib.Path(temp_dir) / 'valid.yaml'
        invalid_path = pathlib.Path(temp_dir) / 'invalid.yaml'
        error_path = pathlib.Path(temp_dir) / 'invalid.log'
        test = smoke_tests_utils.Test(
            'azure_vpc_name',
            [
                # Launch cloud-cmd cluster for remote verification
                smoke_tests_utils.launch_cluster_for_cloud_cmd('azure', name),
                # Create a resource group and VNet for the test
                f'az group create -n {rg_name} -l {region}',
                f'az network vnet create -g {rg_name} -n {vnet_name} '
                f'--address-prefix 10.0.0.0/16 '
                f'--subnet-name default --subnet-prefix 10.0.0.0/24',
                f'az network vnet subnet create -g {rg_name} '
                f'--vnet-name {vnet_name} -n workers '
                '--address-prefixes 10.0.1.0/24',
                # Resolve the full ID from Azure for the task-level override.
                f'subnet_id=$(az network vnet subnet show -g {rg_name} '
                f'--vnet-name {vnet_name} -n workers --query id -o tsv) && '
                'test -n "$subnet_id" && '
                f'sed "s|SUBNET_ID|$subnet_id|g" {template_path} > {file_path} && '
                f'sed "s|SUBNET_ID|$subnet_id-missing|g" {template_path} > {invalid_path}',
                # Launch cluster using the second subnet of the custom VNet.
                f'sky launch -y -c {name} '
                f'{smoke_tests_utils.LOW_RESOURCE_ARG} {file_path}',
                # The VNet is unique to this test; require its second subnet.
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name, f'az network nic list '
                    f'--query "[?contains(ipConfigurations[0].subnet.id, '
                    f"'{vnet_name}'"
                    f')].ipConfigurations[0].subnet.id" --output tsv '
                    '| grep -E "/subnets/workers$"'),
                # Require the subnet error, not just any launch failure.
                f'if sky launch -y -c {invalid_name} '
                f'{smoke_tests_utils.LOW_RESOURCE_ARG} {invalid_path} '
                f'> {error_path} 2>&1; then cat {error_path}; exit 1; fi; '
                f'cat {error_path}; '
                f'grep -F "workers-missing" {error_path} && '
                f'grep -F "does not identify exactly one subnet" {error_path}',
            ],
            f'sky down -y {name} {invalid_name}; '
            f'az group delete -n {rg_name} -y --no-wait; '
            f'{smoke_tests_utils.down_cluster_for_cloud_cmd(name)}',
            timeout=25 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Labels from task on Azure (labels) ----------
@pytest.mark.azure
def test_task_labels_azure():
    name = smoke_tests_utils.get_cluster_name()
    template_str = pathlib.Path(
        'tests/test_yamls/test_labels.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    content = template.render(cloud='azure', region='eastus')
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(content)
        f.flush()
        file_path = f.name
        test = smoke_tests_utils.Test(
            'task_labels_azure',
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd('azure', name),
                f'sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} {file_path}',
                # Verify with az cli that the tags are set.
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name, 'az vm list '
                    f'--query "[?starts_with(name, \'{name}\') '
                    '&& tags.inlinelabel1==\'inlinevalue1\' '
                    '&& tags.inlinelabel2==\'inlinevalue2\'].name" '
                    '--output tsv | grep .'),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Labels from task on Kubernetes (labels) ----------
@pytest.mark.kubernetes
def test_task_labels_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    template_str = pathlib.Path(
        'tests/test_yamls/test_labels.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    content = template.render(cloud='kubernetes')
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(content)
        f.flush()
        file_path = f.name
        test = smoke_tests_utils.Test(
            'task_labels_kubernetes',
            [
                # Launch the cluster under test first; it may land on any
                # context on a multi-context API server.
                f'sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} {file_path}',
                # Pin the cloud-cmd helper to the context the target landed on
                # so its in-cluster kubectl can see the target's resources.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                # Verify with kubectl that the labels are set. Scope the
                # selector to this cluster's own pods: the namespace is shared
                # (other API servers and concurrent smoke runs land their pods
                # in it too), and `jsonpath={.items[*].metadata.name}` emits
                # every match space-joined on a single line, so an anchored
                # `grep '^<name>'` on that line only passes when this cluster's
                # pod happens to sort first among the matches. Ask the API
                # server for the intersection instead and just require a hit.
                # One `--selector` flag, not three: kubectl's `-l/--selector`
                # is a plain string flag, so repeating it silently keeps only
                # the last occurrence.
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name, 'kubectl get pods '
                    '--selector inlinelabel1=inlinevalue1,'
                    'inlinelabel2=inlinevalue2,'
                    f'skypilot-cluster-name={common_utils.make_cluster_name_on_cloud(name, sky.Kubernetes.max_cluster_name_length())} '
                    '-o jsonpath=\'{.items[*].metadata.name}\' | grep .')
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Services on Kubernetes ----------
@pytest.mark.kubernetes
def test_services_on_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    # The check runs from inside the cloud-cmd helper pod, which shares the
    # namespace with the cluster under test, so the helper's own Services must
    # be excluded. Resolve the helper by its *on-cloud* name instead of
    # matching a literal '-cloud-cmd' in the Service name: the helper's display
    # name '<name>-cloud-cmd' is longer than the budget left by Kubernetes'
    # 42-char cluster-name limit minus the user hash, so
    # make_cluster_name_on_cloud() truncates it to '<name>-clou-<hash>' and the
    # suffix never reaches the Service name. Only the pod *annotation* keeps
    # the full cluster name (labels have a length limit); Service labels carry
    # the truncated on-cloud name, which is what the exclusion must match.
    # With no helper (local API server) the command runs on the test driver and
    # there is nothing to exclude.
    resolve_helper = (
        'helper=$(kubectl get pods -o custom-columns='
        "':metadata.labels.skypilot-cluster-name"
        ",:metadata.annotations.skypilot-cluster-name' --no-headers | "
        'awk -v n=' + shlex.quote(f'{name}-cloud-cmd') +
        " '$2==n {print $1; exit}')")
    service_check = smoke_tests_utils.run_cloud_cmd_on_cluster(
        name, f'{resolve_helper}; '
        'if [ -n "$helper" ]; then '
        'services=$(kubectl get svc -l "skypilot-cluster-name!=$helper" '
        f'-o name | grep -F {name} || true); '
        'else '
        f'services=$(kubectl get svc -o name | grep -F {name} || true); '
        'fi; '
        'echo "[$services]"; '
        'if [ -n "$services" ]; then echo "services found"; exit 1; else echo "services not found"; fi'
    )
    test = smoke_tests_utils.Test(
        'services_on_kubernetes',
        [
            # Launch Kubernetes cluster with three nodes (may land on any
            # context on a multi-context API server).
            f'sky launch -y -c {name} --num-nodes 3 --cpus=0.1+ --infra kubernetes',
            # Pin the cloud-cmd helper to the context the target landed on so
            # its in-cluster kubectl can see the target's resources.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}', service_check,
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Pod Annotations on Kubernetes ----------
@pytest.mark.kubernetes
@pytest.mark.no_remote_identity_none  # Autodown.
def test_add_pod_annotations_for_autodown_with_launch():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'add_pod_annotations_for_autodown_with_launch',
        [
            # Launch Kubernetes cluster with two nodes, each being head node and worker node.
            # Autodown is set. It may land on any context on a multi-context
            # API server.
            f'sky launch -y -c {name} -i 10 --down --num-nodes 2 --cpus=1 --infra kubernetes',
            # Pin the cloud-cmd helper to the context the target landed on so
            # its in-cluster kubectl can see the target's resources.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            # Get names of the pods matching the cluster's
            # skypilot-cluster-name annotation (excludes cloud-cmd pods
            # whose annotation value is '{name}-cloud-cmd').
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod_1=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print \"pod/\"$1}}' | sed -n 1p) && "
                # Describe the first pod and check for annotations.
                'pod_tag=$(kubectl describe $pod_1); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/autodown && '
                'pod_tag=$(kubectl describe $pod_1); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/idle_minutes_to_autostop'
            ),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod_2=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print \"pod/\"$1}}' | sed -n 2p) && "
                # Describe the second pod and check for annotations.
                'pod_tag=$(kubectl describe $pod_2); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/autodown && '
                'pod_tag=$(kubectl describe $pod_2); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/idle_minutes_to_autostop'
            ),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
@pytest.mark.no_remote_identity_none  # Autodown.
def test_add_and_remove_pod_annotations_with_autostop():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'add_and_remove_pod_annotations_with_autostop',
        [
            # Launch Kubernetes cluster with two nodes, each being head node and
            # worker node. It may land on any context on a multi-context API
            # server.
            f'sky launch -y -c {name} --num-nodes 2 --cpus=1 --infra kubernetes',
            # Pin the cloud-cmd helper to the context the target landed on so
            # its in-cluster kubectl can see the target's resources.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            # Set autodown on the cluster with 'autostop' command.
            f'sky autostop -y {name} -i 20 --down',
            # Get names of the pods matching the cluster's
            # skypilot-cluster-name annotation.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod_1=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print \"pod/\"$1}}' | sed -n 1p) && "
                # Describe the first pod and check for annotations.
                'pod_tag=$(kubectl describe $pod_1); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/autodown && '
                'pod_tag=$(kubectl describe $pod_1); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/idle_minutes_to_autostop',
            ),
            # Describe the second pod and check for annotations.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod_2=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print \"pod/\"$1}}' | sed -n 2p) && "
                'pod_tag=$(kubectl describe $pod_2); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/autodown && '
                'pod_tag=$(kubectl describe $pod_2); echo "$pod_tag"; echo "$pod_tag" | grep -q skypilot.co/idle_minutes_to_autostop'
            ),
            # Cancel the set autodown to remove the annotations from the pods.
            f'sky autostop -y {name} --cancel',
            # Describe the first pod and check if annotations are removed.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod_1=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print \"pod/\"$1}}' | sed -n 1p) && "
                'pod_tag=$(kubectl describe $pod_1); echo "$pod_tag"; ! echo "$pod_tag" | grep -q skypilot.co/autodown && '
                'pod_tag=$(kubectl describe $pod_1); echo "$pod_tag"; ! echo "$pod_tag" | grep -q skypilot.co/idle_minutes_to_autostop',
            ),
            # Describe the second pod and check if annotations are removed.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod_2=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print \"pod/\"$1}}' | sed -n 2p) && "
                'pod_tag=$(kubectl describe $pod_2); echo "$pod_tag"; ! echo "$pod_tag" | grep -q skypilot.co/autodown && '
                'pod_tag=$(kubectl describe $pod_2); echo "$pod_tag"; ! echo "$pod_tag" | grep -q skypilot.co/idle_minutes_to_autostop',
            ),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Volumes on Kubernetes ----------
@pytest.mark.kubernetes
def test_volumes_on_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    # Volume names on the API server and PVC names in the cluster are both
    # shared namespaces, so every name here carries the run's id. With fixed
    # names a concurrent run adopts this run's volumes -- `sky volumes apply`
    # is idempotent by name -- and then deletes them in its own teardown.
    pvc0 = f'{name}-pvc0'
    pvc1 = f'{name}-pvc1'
    # existing0 is imported under its PVC's own name; existing1 is imported
    # under a different volume name, matched by its skypilot-name label.
    existing0 = f'{name}-existing0'
    existing1 = f'{name}-existing1'
    vol_existing1 = f'{name}-vol-existing1'
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    # A launch names the volume it creates for an inline `volumes:` entry after
    # the cluster, so matching on `{name}` alone would also match the volumes
    # above. The grep for this prefix after the first launch is what keeps it
    # honest: on a wrong prefix the delete check below would pass vacuously.
    ephemeral_prefix = f'{name_on_cloud}-'
    # The PVCs that must be gone once the volumes are deleted. SkyPilot labels
    # every PVC it creates with the volume it backs, and an inline one with its
    # cluster, so these select exactly this run's -- a name substring would also
    # match another run's PVCs.
    pvc_selectors = (f'"skypilot-name={pvc0}" "skypilot-name={pvc1}" '
                     f'"skypilot-cluster-name={name_on_cloud}"')
    list_deleted_pvcs = (f'for sel in {pvc_selectors}; do '
                         'kubectl get pvc --no-headers -l "$sel"; done')
    # Read before the deletes, so that the check after them cannot pass on a
    # selector that never matched anything in the first place.
    assert_pvcs_present = (
        f'for sel in {pvc_selectors}; do '
        'p=$(kubectl get pvc --no-headers -l "$sel"); echo "$sel -> $p"; '
        '[ -n "$p" ] || { echo "no PVC is labelled $sel"; exit 1; }; done')
    test = smoke_tests_utils.Test(
        'volumes_on_kubernetes',
        [
            smoke_tests_utils.launch_cluster_for_cloud_cmd('kubernetes', name),
            # No pre-emptive delete: the names are unique to this run, so there
            # is nothing stale to clear, and a delete here is what would make a
            # concurrent run destructive rather than merely confusing.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl create -f - <<EOF\n'
                f'apiVersion: v1\n'
                f'kind: PersistentVolumeClaim\n'
                f'metadata:\n'
                f'  name: {existing0}\n'
                f'spec:\n'
                f'  accessModes:\n'
                f'    - ReadWriteOnce\n'
                f'  resources:\n'
                f'    requests:\n'
                f'      storage: 1Gi\n'
                f'EOF',
            ),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl create -f - <<EOF\n'
                f'apiVersion: v1\n'
                f'kind: PersistentVolumeClaim\n'
                f'metadata:\n'
                f'  name: {existing1}\n'
                f'  labels:\n'
                f'    skypilot-name: {vol_existing1}\n'
                f'spec:\n'
                f'  accessModes:\n'
                f'    - ReadWriteOnce\n'
                f'  resources:\n'
                f'    requests:\n'
                f'      storage: 1Gi\n'
                f'EOF',
            ),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name, 'end=$((SECONDS+60)); '
                'while [ $SECONDS -lt $end ]; do '
                f'if kubectl get pvc {existing0}; then exit 0; fi; '
                'sleep 1; '
                'done; '
                f'echo "Timeout waiting for PVC {existing0} to appear"; '
                'kubectl get pvc; exit 1'),
            f'sky volumes apply -y -n {pvc0} --type k8s-pvc --size 2GB',
            f'sky volumes apply -y -n {existing0} --type k8s-pvc --size 2GB --use-existing',
            f'sky volumes apply -y -n {vol_existing1} --type k8s-pvc --size 2GB --use-existing',
            f'vols=$(sky volumes ls) && echo "$vols" && echo "$vols" | grep "{pvc0}" && echo "$vols" | grep "{existing0}" && echo "$vols" | grep "{vol_existing1}"',
            # `apply` only starts provisioning; launching before the claims
            # bind is refused with VolumeNotReadyError.
            smoke_tests_utils.get_cmd_wait_until_volume_is_ready(pvc0),
            smoke_tests_utils.get_cmd_wait_until_volume_is_ready(existing0),
            smoke_tests_utils.get_cmd_wait_until_volume_is_ready(vol_existing1),
            # Name filter and `-o json` end to end: exactly the named volume
            # comes back, and stdout is a parseable document. The streamed-log
            # case that `-o json` also has to survive is not reachable here --
            # without `-r` nothing refreshes, and the volume is READY by now so
            # a refresh would log nothing either -- so it is a unit test.
            # SKYPILOT_DEBUG=0 because this suite sets it to 1 for every
            # test (pyproject.toml) and SkyPilot logs to stdout by design, so
            # the JSON would arrive behind a wall of debug lines.
            f'vols=$(SKYPILOT_DEBUG=0 sky volumes ls {pvc0} -o json) && '
            'echo "$vols" && '
            'echo "$vols" | python3 -c \''
            'import json, sys; '
            'sys.exit(0 if [v["name"] for v in json.load(sys.stdin)] == '
            f'["{pvc0}"] else 1)\'',
            # The volume names the task YAML mounts are prefixed with
            # ${VOL_PREFIX}, which `volumes:` substitutes from the task envs.
            f'sky launch -y -c {name} --infra kubernetes --env VOL_PREFIX={name} tests/test_yamls/pvc_volume.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'vols=$(sky volumes ls) && echo "$vols" && echo "$vols" | grep "{ephemeral_prefix}"',
            # Test volume mounting warning on relaunch with new volume
            # Create a new volume pvc1
            f'sky volumes apply -y -n {pvc1} --type k8s-pvc --size 2GB',
            # pvc1 is mounted by the last launch below, so it has to bind
            # first; readiness does not make the relaunch mount it.
            smoke_tests_utils.get_cmd_wait_until_volume_is_ready(pvc1),
            # Launch with the new volume - should show warning that pvc1 and /mnt/data4 won't be mounted
            f's=$(sky launch -y -c {name} --infra kubernetes --env VOL_PREFIX={name} tests/test_yamls/pvc_volume_with_new.yaml 2>&1 | tee /dev/stderr) && echo "$s" | grep -i "WARNING: New ephemeral volume(s) with path /mnt/data4 and new volume(s) {pvc1} specified in task but not mounted"',
            f'sky logs {name} 2 --status',  # Ensure the second job succeeded.
            f'sky down -y {name}',
            f'sky launch -y -c {name} --infra kubernetes --env VOL_PREFIX={name} tests/test_yamls/pvc_volume_with_new.yaml --env HAVE_SUB_DIR=true --env NEW_LAUNCH=true',
            f'sky logs {name} 1 --status',  # Ensure the first job on the new cluster succeeded.
            smoke_tests_utils.run_cloud_cmd_on_cluster(name,
                                                       assert_pvcs_present),
            f'sky down -y {name} && sky volumes ls && sky volumes delete {pvc0} {existing0} {pvc1} {vol_existing1} -y',
            # Volume deletion is asynchronous, so poll until each deleted
            # volume disappears from `sky volumes ls` instead of checking once.
            smoke_tests_utils.get_cmd_wait_until_volume_is_not_found(pvc0),
            smoke_tests_utils.get_cmd_wait_until_volume_is_not_found(existing0),
            smoke_tests_utils.get_cmd_wait_until_volume_is_not_found(pvc1),
            smoke_tests_utils.get_cmd_wait_until_volume_is_not_found(
                vol_existing1),
            smoke_tests_utils.get_cmd_wait_until_volume_is_not_found(
                ephemeral_prefix, match_prefix=True),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                # PVC teardown for deleted volumes is asynchronous, so poll
                # until the PVCs backing the deleted volumes disappear before
                # asserting. The PVCs backing imported (use_existing) volumes
                # must be preserved.
                'end=$((SECONDS+120)); '
                'while [ $SECONDS -lt $end ]; do '
                f'left=$({list_deleted_pvcs}); '
                'if [ -z "$left" ]; then break; fi; '
                'echo "Waiting for PVCs of deleted volumes: $left"; '
                'sleep 5; '
                'done; '
                f'left=$({list_deleted_pvcs}); '
                'if [ -n "$left" ]; then '
                'echo "PVCs of deleted volumes still present: $left"; '
                'kubectl get pvc; exit 1; fi && '
                'echo "PVCs of deleted volumes are gone" && '
                f'kubectl get pvc {existing0} && '
                f'kubectl get pvc {existing1} && '
                'echo "PVCs of imported volumes preserved"',
            ),
        ],
        smoke_tests_utils.chain_teardown(
            'vols=$(sky volumes ls) && echo "$vols"',
            *[
                f'if echo "$vols" | grep -q "{vol}"; then '
                f'sky volumes delete {vol} -y; fi'
                for vol in [existing0, pvc0, pvc1, vol_existing1]
            ],
            # The imported PVCs outlive the volumes that wrapped them --
            # use_existing preserves the backing resource -- so nothing else
            # would ever delete them. `--wait=false` so a still-running test
            # cluster holding the claim does not stall the teardown.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name, f'kubectl delete pvc {existing0} {existing1} '
                f'--ignore-not-found --wait=false'),
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Enable Docker on Kubernetes ----------
@pytest.mark.kubernetes
@pytest.mark.parametrize(
    'yaml_file,case,uses_volumes,sidecar,cache_mount',
    [
        ('tests/test_yamls/test_enable_all_default.yaml', 'all', False, 'dind',
         '/var/lib/docker'),
        ('tests/test_yamls/test_enable_all_dv.yaml.j2', 'all-dv', True, 'dind',
         '/var/lib/docker'),
        ('tests/test_yamls/test_enable_build_default.yaml', 'build', False,
         'buildkitd', '/home/user/.local/share/buildkit'),
        ('tests/test_yamls/test_enable_build_dv.yaml.j2', 'build-dv', True,
         'buildkitd', '/home/user/.local/share/buildkit'),
    ],
)
def test_enable_docker_on_kubernetes(request, yaml_file, case, uses_volumes,
                                     sidecar, cache_mount):
    # Volume names are shared with any concurrent run, and get_cluster_name()
    # keys off the (shared) test function name -- so the case id goes into both
    # the cluster name and the volume names.
    name = f'{smoke_tests_utils.get_cluster_name()}-{case}'
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())

    # enable_docker ALL (privileged Docker-in-Docker) may only come from the
    # API server's own config (the enable_docker validation refuses it from
    # a task or client config), so the dind cases restart
    # the local server with it. BUILD (rootless BuildKit) stays on the task
    # path and needs no server-config change.
    restart_server: List[str] = []
    restore_server = ''
    cleanup_server: Optional[Callable[[], None]] = None
    if sidecar == 'dind':
        if smoke_tests_utils.is_remote_server_test():
            pytest.skip(
                'The dind cases need kubernetes.enable_docker: true in the '
                'API server\'s own config; a remote server\'s config cannot '
                'be changed at runtime.')
        if request.config.getoption('--dependency') != 'all':
            pytest.skip(
                'The dind cases restart the API server with '
                'kubernetes.enable_docker: true, which needs the server '
                'dependencies.')
        restart, restore_server, cleanup_server = (
            smoke_tests_utils.restart_api_server_with_kubernetes_config(
                {'enable_docker': True}))
        restart_server = [restart]

    volumes = [f'{name}-vol0', f'{name}-vol1'] if uses_volumes else []
    setup_cmds: List[str] = []
    for vol in volumes:
        setup_cmds.append(
            f'sky volumes apply -y -n {vol} --type k8s-pvc --size 2GB')
        # `apply` only starts provisioning; the launch below mounts the volume
        # and is refused with VolumeNotReadyError until the claim binds.
        setup_cmds.append(
            smoke_tests_utils.get_cmd_wait_until_volume_is_ready(vol))

    # kubectl exec into the sidecar to verify cache mount exists.
    # For _dv cases the mount is a PVC; for default cases it is an emptyDir.
    verify_mount_cmd = (
        f'kubectl exec {name_on_cloud}-head -c {sidecar} -- df -a '
        f'| grep {cache_mount}')

    # The _dv cases take their volume names from this run, through a template;
    # the default ones have nothing to fill in and are launched as they are.
    content = pathlib.Path(yaml_file).read_text()
    if volumes:
        content = jinja2.Template(content).render(mount_volume=volumes[0],
                                                  cache_volume=volumes[1])

    with tempfile.NamedTemporaryFile('w', suffix='.yaml') as f:
        f.write(content)
        f.flush()
        test_cmds: List[str] = [
            *restart_server,
            *setup_cmds,
            f'sky launch -y -c {name} --infra kubernetes {f.name}',
            f'sky logs {name} 1 --status',
            # Pin the cloud-cmd helper to the context the target landed on so
            # its in-cluster kubectl can see the target's resources.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            smoke_tests_utils.run_cloud_cmd_on_cluster(name, verify_mount_cmd),
        ]

        teardown_parts = [
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name),
        ]
        if restore_server:
            teardown_parts.append(restore_server)
        for vol in volumes:
            teardown_parts.append(f'sky volumes delete {vol} -y || true')
        teardown = smoke_tests_utils.chain_teardown(*teardown_parts)

        test = smoke_tests_utils.Test(
            'enable_docker_on_kubernetes',
            test_cmds,
            teardown,
        )
        smoke_tests_utils.run_one_test(test)
        if cleanup_server is not None:
            cleanup_server()


@pytest.mark.kubernetes
def test_volume_env_mount_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    pvc_name = f'{name}-pvc'
    mount_job_conf = textwrap.dedent(f"""
        name: {name}-job
        volumes:
          /mnt/test-data: ${{USERNAME}}-{pvc_name}
        run: |
          set -e
          df -h /mnt/test-data
          touch /mnt/test-data/test.txt
          ls -lart /mnt/test-data
          echo "Mounted volume"
    """)
    full_pvc_name = f'user-{pvc_name}'
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(mount_job_conf)
        f.flush()
        test = smoke_tests_utils.Test(
            'volume_env_mount_kubernetes',
            [
                f'sky volumes apply -y -n {full_pvc_name} --type k8s-pvc --size 2GB',
                # `apply` only starts provisioning; launching before the claim
                # binds is refused with VolumeNotReadyError.
                smoke_tests_utils.get_cmd_wait_until_volume_is_ready(
                    full_pvc_name),
                f's=$(sky jobs launch -y --infra kubernetes {f.name} --env USERNAME=user); echo "$s"; echo "$s" | grep "Job finished (status: SUCCEEDED)"',
            ],
            smoke_tests_utils.chain_teardown(
                # Cancel by name, never -a: on a shared remote API server all
                # concurrently running smoke tests submit jobs as the same
                # service-account user, so `-a` cancels *their* in-flight jobs
                # too (observed in CI: one such teardown killed an unrelated
                # job-group test's job mid-run).
                f'sky jobs cancel -y -n {name}-job || true',
                # The managed job's worker cluster is torn down in the
                # controller's `finally` block, and the controller only sets
                # schedule_state=DONE after that cleanup completes — so DONE
                # is a stronger guarantee than the per-task terminal status
                # (SUCCEEDED/CANCELLED/FAILED) and implies the PVC is no
                # longer in use. Wait for our job to reach DONE before
                # deleting the volume.
                f'for i in $(seq 1 60); do '
                f'sky jobs queue -v -a --format json 2>/dev/null | '
                f'python3 -c "'
                f'import json, sys; '
                f'jobs = json.load(sys.stdin); '
                f"m = [j for j in jobs if j.get('job_name') == '{name}-job']; "
                f"sys.exit(0 if (m and all(j.get('schedule_state') == 'DONE' for j in m)) else 1)"
                f'" && break; '
                f'sleep 5; '
                f'done',
                f'sky volumes delete {full_pvc_name} -y',
                f'(vol=$(sky volumes ls | grep "{full_pvc_name}"); '
                f'if [ -n "$vol" ]; then echo "{full_pvc_name} not deleted" '
                f'&& exit 1; else echo "{full_pvc_name} deleted"; fi)'),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- HostPath Volumes on Kubernetes ----------
@pytest.mark.kubernetes
def test_hostpath_volume_on_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    volume_name = f'{name}-hp'
    host_path = '/tmp/skypilot-hostpath-test'
    volume_yaml = textwrap.dedent(f"""\
        name: {volume_name}
        type: k8s-hostpath
        config:
          host_path: {host_path}
    """)
    task_yaml = textwrap.dedent(f"""\
        name: min
        resources:
          cpus: 0.1+
        volumes:
          /mnt/hostpath: {volume_name}

        run: |
          set -e
          echo "check hostpath volume"
          touch /mnt/hostpath/test.txt
          echo "hello from hostpath" > /mnt/hostpath/test.txt
          cat /mnt/hostpath/test.txt | grep "hello from hostpath"
          ls -lart /mnt/hostpath
          echo "hostpath volume check passed"
    """)
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as vol_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f:
        vol_f.write(volume_yaml)
        vol_f.flush()
        task_f.write(task_yaml)
        task_f.flush()
        test = smoke_tests_utils.Test(
            'hostpath_volume_on_kubernetes',
            [
                # Apply the hostpath volume
                f'sky volumes apply -y {vol_f.name}',
                f'vols=$(sky volumes ls) && echo "$vols" && echo "$vols" | grep {volume_name}',
                # Launch with hostpath volume and verify the job succeeds
                f'sky launch -y -c {name} --infra kubernetes {task_f.name}',
                f'sky logs {name} 1 --status',
                # Pin the cloud-cmd helper to the context the target landed on
                # so its in-cluster kubectl can see the target's resources.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                # Verify the pod spec contains the hostPath volume
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    f'pod=$(kubectl get pods -o '
                    f'custom-columns=NAME:.metadata.name,'
                    f'ANN:.metadata.annotations.skypilot-cluster-name '
                    f'--no-headers | '
                    f'awk -v n="{name}" \'$NF==n{{print $1}}\' | '
                    f'head -1) && '
                    f'echo "Found pod: $pod" && '
                    f'spec=$(kubectl get pod $pod -o yaml) && '
                    f'echo "$spec" | grep "hostPath" && '
                    f'echo "$spec" | grep "path: {host_path}"',
                ),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                f'sky volumes delete {volume_name} -y || true',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Auto-mount refuses a volume that is not ready ----------
@pytest.mark.kubernetes
# The unprovisionable-StorageClass fixture needs the agent's kubectl to have
# cluster-admin on the same cluster the API server schedules onto. A remote
# server's agent is a plain client with no kubeconfig, and routing the fixture
# through the cloud-cmd helper does not work either: the helper pod's kubectl
# runs as skypilot-service-account, whose ClusterRole has no storage.k8s.io
# verbs, so a cluster-scoped StorageClass write is Forbidden.
@pytest.mark.no_remote_server
def test_auto_mount_not_ready_on_kubernetes():
    """A volume whose storage cannot be provisioned must stop the launch.

    Without this, the volume is mounted anyway and the pod sits unschedulable
    with nothing pointing at the volume as the cause -- which is how it showed
    up in the field, as a job stuck in creating.

    The broken volume is on a class whose driver refuses the claim, bound
    Immediately so the refusal is recorded before any launch. It has to be a
    real rejection: a volume that is merely being provisioned is also not ready,
    and is deliberately not refused.
    """
    name = smoke_tests_utils.get_cluster_name()
    create_sc_cmd = smoke_tests_utils.create_rejecting_storage_class_cmd(
        name, binding_mode='Immediate')
    if create_sc_cmd is None:
        pytest.skip('No CSI driver on this cluster with a known way to refuse '
                    'a claim; see _REJECTED_BY_PROVISIONER.')
    broken_volume = f'{name}-broken'
    good_volume = f'{name}-hp'
    host_path = f'/tmp/skypilot-automount-{name}'
    broken_yaml = textwrap.dedent(f"""\
        name: {broken_volume}
        type: k8s-pvc
        size: 1Gi
        config:
          access_mode: ReadWriteMany
          storage_class_name: {smoke_tests_utils.rejecting_storage_class_name(name)}
    """)
    good_yaml = textwrap.dedent(f"""\
        name: {good_volume}
        type: k8s-hostpath
        config:
          host_path: {host_path}
    """)
    task_yaml = textwrap.dedent("""\
        resources:
          cpus: 0.1+
        run: |
          set -e
          test -d /mnt/auto
          touch /mnt/auto/probe
          echo auto mount ok
    """)
    broken_config = textwrap.dedent(f"""\
        kubernetes:
          auto_mounts:
            - volume_name: {broken_volume}
              mount_paths: [/mnt/auto]
    """)
    good_config = textwrap.dedent(f"""\
        kubernetes:
          auto_mounts:
            - volume_name: {good_volume}
              mount_paths: [/mnt/auto]
    """)
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as broken_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as good_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as broken_cfg_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as good_cfg_f:
        for handle, content in ((broken_f, broken_yaml), (good_f, good_yaml),
                                (task_f, task_yaml),
                                (broken_cfg_f, broken_config), (good_cfg_f,
                                                                good_config)):
            handle.write(content)
            handle.flush()
        test = smoke_tests_utils.Test(
            'auto_mount_not_ready_on_kubernetes',
            [
                create_sc_cmd,
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{broken_f.name}',
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{good_f.name}',
                # The driver's answer reaches the record on the status
                # refresh's schedule; until then the reason recorded is that the
                # volume is being provisioned, which is deliberately not
                # refused.
                smoke_tests_utils.wait_until_volume_is_rejected_cmd(
                    broken_volume),
                # Auto-mounting it must refuse the launch, name the volume, and
                # leave no cluster behind. Pinned to the same context as the
                # volumes: a multi-context server could otherwise land the
                # launch where neither volume exists.
                smoke_tests_utils.with_config(
                    f'! sky launch -y -c {name} '
                    f'{smoke_tests_utils.AGENT_K8S_INFRA} '
                    f'{task_f.name} > {name}-refused.log 2>&1; '
                    f'cat {name}-refused.log && '
                    f'grep -q "not ready" {name}-refused.log && '
                    f'grep -q "{broken_volume}" {name}-refused.log',
                    broken_cfg_f.name),
                # Refused before provisioning, so no cluster was recorded.
                f'! sky status 2>/dev/null | grep -q "{name}"',
                # A usable auto-mount volume still mounts, so the check is not
                # simply refusing everything.
                smoke_tests_utils.with_config(
                    f'sky launch -y -c {name} '
                    f'{smoke_tests_utils.AGENT_K8S_INFRA} '
                    f'{task_f.name}', good_cfg_f.name),
                f'sky logs {name} 1 --status',
                f'sky logs {name} 1 | grep "auto mount ok"',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                f'sky volumes delete {broken_volume} {good_volume} -y || true',
                smoke_tests_utils.delete_rejecting_storage_class_cmd(name),
                f'rm -f {name}-refused.log'),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- A volume declared on the task must be ready ----------
@pytest.mark.kubernetes
# See test_auto_mount_not_ready_on_kubernetes: the StorageClass fixture
# needs cluster-admin kubectl co-located with the API server.
@pytest.mark.no_remote_server
def test_volume_not_ready_on_kubernetes():
    """The reference behaviour the auto-mount check is modelled on.

    Worth locking down: the whole point of the auto-mount check is that the two
    ways of attaching a volume agree, so if this one ever stops refusing, they
    have silently diverged again.

    The volume is on a class whose driver refuses the claim, bound Immediately
    so the refusal lands before any launch. What makes a volume refusable is the
    reason recorded against it, not the not-ready flag alone -- being provisioned
    is also not-ready, and refusing that would fail launches over volumes that
    were about to work -- so the fixture has to produce a real rejection.
    """
    name = smoke_tests_utils.get_cluster_name()
    create_sc_cmd = smoke_tests_utils.create_rejecting_storage_class_cmd(
        name, binding_mode='Immediate')
    if create_sc_cmd is None:
        pytest.skip('No CSI driver on this cluster with a known way to refuse '
                    'a claim; see _REJECTED_BY_PROVISIONER.')
    volume_name = f'{name}-nr'
    volume_yaml = textwrap.dedent(f"""\
        name: {volume_name}
        type: k8s-pvc
        size: 1Gi
        config:
          access_mode: ReadWriteMany
          storage_class_name: {smoke_tests_utils.rejecting_storage_class_name(name)}
    """)
    task_yaml = textwrap.dedent(f"""\
        resources:
          cpus: 0.1+
        volumes:
          /mnt/data: {volume_name}
        run: echo should not run
    """)
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as vol_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f:
        vol_f.write(volume_yaml)
        vol_f.flush()
        task_f.write(task_yaml)
        task_f.flush()
        test = smoke_tests_utils.Test(
            'volume_not_ready_on_kubernetes',
            [
                create_sc_cmd,
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{vol_f.name}',
                # The driver's answer reaches the record on the status
                # refresh's schedule; until then the reason recorded is that the
                # volume is being provisioned, which is deliberately not
                # refused.
                smoke_tests_utils.wait_until_volume_is_rejected_cmd(volume_name
                                                                   ),
                f'! sky launch -y -c {name} {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{task_f.name} '
                f'> {name}-refused.log 2>&1; '
                f'cat {name}-refused.log && '
                f'grep -q "not ready" {name}-refused.log && '
                f'grep -q "{volume_name}" {name}-refused.log',
                # Refused before provisioning, so no cluster was recorded.
                f'! sky status 2>/dev/null | grep -q "{name}"',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                f'sky volumes delete {volume_name} -y || true',
                smoke_tests_utils.delete_rejecting_storage_class_cmd(name),
                f'rm -f {name}-refused.log'),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- A volume that cannot be judged before the launch ----------
@pytest.mark.kubernetes
# The auto-mount is set in the client config, and a remote server ignores a
# client's kubernetes.auto_mounts.
@pytest.mark.no_remote_server
def test_auto_mount_pending_volume_on_kubernetes():
    """A WaitForFirstConsumer claim, which no pre-launch check can catch.

    Such a claim is untouched until a pod needs it, so it is correctly READY
    when the launch starts and the launch is correctly allowed to proceed. That
    leaves the wait loop as the only place the problem can surface, which is
    what this covers: the launch has to name the volume it is waiting on rather
    than show a bare spinner, and it has to allow the volume the minutes a
    network filesystem takes to provision rather than the seconds a pod takes to
    schedule.
    """
    name = smoke_tests_utils.get_cluster_name()
    volume_name = f'{name}-wffc'
    volume_yaml = textwrap.dedent(f"""\
        name: {volume_name}
        type: k8s-pvc
        size: 1Gi
        config:
          access_mode: ReadWriteMany
          storage_class_name: {smoke_tests_utils.unprovisionable_storage_class_name(name)}
    """)
    task_yaml = textwrap.dedent("""\
        resources:
          cpus: 0.1+
        run: echo should not run
    """)
    config = textwrap.dedent(f"""\
        kubernetes:
          auto_mounts:
            - volume_name: {volume_name}
              mount_paths: [/mnt/auto]
    """)
    # Comfortably above the timeout an auto-mounted volume used to get (10-60s
    # for a single node) and below the one it gets now (180s).
    min_wait_seconds = 120
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as vol_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as cfg_f:
        for handle, content in ((vol_f, volume_yaml), (task_f, task_yaml),
                                (cfg_f, config)):
            handle.write(content)
            handle.flush()
        test = smoke_tests_utils.Test(
            'auto_mount_pending_volume_on_kubernetes',
            [
                smoke_tests_utils.create_unprovisionable_storage_class_cmd(
                    name, binding_mode='WaitForFirstConsumer'),
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{vol_f.name}',
                # Nothing has asked for the claim yet, so there is nothing
                # wrong with it to find. If this ever reports NOT_READY the
                # premise of the test is gone.
                f'vols=$(sky volumes ls) && echo "$vols" && '
                f'echo "$vols" | grep {volume_name} | grep READY',
                # What the launch names is the claim, whose name SkyPilot
                # derives from the volume's and truncates -- so read it off the
                # cluster rather than assuming it still contains the volume name.
                f'kubectl get pvc -A -l skypilot-name={volume_name} '
                f'-o jsonpath=\'{{.items[0].metadata.name}}\' '
                f'> {name}-pvc.txt && cat {name}-pvc.txt && '
                f'test -s {name}-pvc.txt',
                smoke_tests_utils.with_config(
                    f'start=$(date +%s); '
                    f'! sky launch -y -c {name} --infra kubernetes '
                    f'{task_f.name} > {name}-pending.log 2>&1; '
                    f'elapsed=$(( $(date +%s) - start )); '
                    f'cat {name}-pending.log && '
                    f'echo "launch took ${{elapsed}}s" && '
                    f'grep -q "$(cat {name}-pvc.txt)" {name}-pending.log && '
                    # The volume got the minutes a network filesystem needs,
                    # not the seconds a pod needs.
                    f'[ "$elapsed" -ge {min_wait_seconds} ]',
                    cfg_f.name),
                # The volume was named while the launch was still waiting, not
                # only in the error at the end.
                f'sky logs --provision {name} > {name}-provision.log 2>&1; '
                f'grep -q "waiting for volume" {name}-provision.log && '
                f'grep -q "$(cat {name}-pvc.txt)" {name}-provision.log',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                f'sky volumes delete {volume_name} -y || true',
                smoke_tests_utils.delete_unprovisionable_storage_class_cmd(
                    name), f'rm -f {name}-pending.log {name}-provision.log '
                f'{name}-pvc.txt'),
            timeout=15 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# ---------- A volume used before its rejection was recorded ----------
@pytest.mark.kubernetes
# See test_auto_mount_not_ready_on_kubernetes: the StorageClass fixture
# needs cluster-admin kubectl co-located with the API server.
@pytest.mark.no_remote_server
@pytest.mark.parametrize('attach_via', ['task', 'auto_mounts'])
def test_volume_used_before_its_rejection_is_recorded(attach_via):
    """A volume recorded as being provisioned must not refuse a launch.

    A class that binds Immediately provisions asynchronously, so a volume reads
    not-ready from the moment it is created until its backend finishes -- for a
    network filesystem, minutes. Refusing on that is what made creating one and
    using it two steps. Both checks now let it through, and they sit in different
    places: `VolumeMount.resolve` when the task is submitted, the readiness check
    on every launch. Hence both ways of attaching it.

    The class here has a provisioner that does not exist, which is what makes the
    recorded reason deterministic: nothing answers such a claim, so no failure
    event can appear to overwrite it. A class whose driver *refuses* the claim
    cannot be used -- whether the rejection reaches the record before the launch
    is a race between the driver and `volume_apply`'s own status read, and CI
    showed it landing on both sides.

    What stops the launch is then the wait loop running out of time, having named
    the claim throughout. That the launch got that far is the assertion: a
    refusal would have said the volume is not ready instead.
    """
    # Both cases would otherwise share this name -- get_cluster_name() keys off
    # the test function -- and with it the volume and the cluster-scoped storage
    # class, whenever the run does not serialize its Kubernetes tests.
    attach_id = attach_via.split('_')[0]
    name = f'{smoke_tests_utils.get_cluster_name()}-{attach_id}'
    volume_name = f'{name}-imm'
    volume_yaml = textwrap.dedent(f"""\
        name: {volume_name}
        type: k8s-pvc
        size: 1Gi
        config:
          access_mode: ReadWriteMany
          storage_class_name: {smoke_tests_utils.unprovisionable_storage_class_name(name)}
    """)
    attached_on_task = attach_via == 'task'
    task_yaml = textwrap.dedent(f"""\
        resources:
          cpus: 0.1+
        volumes:
          /mnt/data: {volume_name}
        run: echo should not run
    """) if attached_on_task else textwrap.dedent("""\
        resources:
          cpus: 0.1+
        run: echo should not run
    """)
    # The timeout is what ends this launch, so keep it short -- but long
    # enough for the wait loop to have reported the claim at least once.
    # Written as two whole blocks rather than assembled from pieces: dedent
    # strips the common indent, so a fragment ends up at the top level and the
    # auto_mounts entry is silently not configured at all.
    config = textwrap.dedent("""\
        kubernetes:
          provision_timeout: 120
    """) if attached_on_task else textwrap.dedent(f"""\
        kubernetes:
          provision_timeout: 120
          auto_mounts:
            - volume_name: {volume_name}
              mount_paths: [/mnt/auto]
    """)
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as vol_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as cfg_f:
        for handle, content in ((vol_f, volume_yaml), (task_f, task_yaml),
                                (cfg_f, config)):
            handle.write(content)
            handle.flush()
        test = smoke_tests_utils.Test(
            f'volume_used_before_its_rejection_is_recorded_{attach_via}',
            [
                smoke_tests_utils.create_unprovisionable_storage_class_cmd(
                    name),
                # Created without the config in scope, so this step cannot be
                # tripped up by the auto_mounts entry it is about to become.
                smoke_tests_utils.with_config(
                    f'sky volumes apply -y '
                    f'{smoke_tests_utils.AGENT_K8S_INFRA} {vol_f.name}',
                    '/dev/null'),
                # The premise: not-ready, and for the one reason that is not
                # grounds for refusing a launch. Deterministic here, since
                # nothing will ever answer this claim with a failure.
                f'vols=$(sky volumes ls) && echo "$vols" && '
                f'echo "$vols" | grep {volume_name} | grep NOT_READY && '
                f'echo "$vols" | grep {volume_name} | grep "still being"',
                # Allowed through, and stopped by the wait loop instead. Told
                # apart by the exception: both checks raise VolumeNotReadyError
                # when they refuse, and neither the wait loop nor the log line
                # the check writes when it lets a volume through can produce it.
                smoke_tests_utils.with_config(
                    f'! sky launch -y -c {name} --infra kubernetes '
                    f'{task_f.name} > {name}-imm.log 2>&1; '
                    f'cat {name}-imm.log && '
                    f'grep -q "PVC binding issue" {name}-imm.log && '
                    f'! grep -q "VolumeNotReadyError" {name}-imm.log',
                    cfg_f.name),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                f'sky volumes delete {volume_name} -y || true',
                smoke_tests_utils.delete_unprovisionable_storage_class_cmd(
                    name), f'rm -f {name}-imm.log'),
            timeout=20 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# ---------- A volume the storage backend refuses mid-launch ----------
@pytest.mark.kubernetes
# See test_auto_mount_not_ready_on_kubernetes: the StorageClass fixture
# needs cluster-admin kubectl co-located with the API server.
@pytest.mark.no_remote_server
def test_volume_refused_after_it_breaks_on_kubernetes():
    """The two things a rejected claim has to produce, in one launch each.

    A WaitForFirstConsumer claim is nothing to worry about until a pod asks for
    it, so the volume is correctly ready and the first launch is correctly
    allowed to proceed. Then the driver rejects it, and both halves of this PR's
    behaviour follow:

      1. the launch fails on what the driver said, in seconds, rather than
         holding the volume's minutes-long timeout open for an answer that has
         already arrived;
      2. the volume is now on record as unusable, and the next launch reads that
         record rather than the resolution its task arrived with -- which is
         what stops a managed job relaunching over it for hours.

    The two refusals are told apart by which component produces them: the wait
    loop reports the claim it is waiting on, the readiness check refuses the
    volume itself.
    """
    name = smoke_tests_utils.get_cluster_name()
    create_sc_cmd = smoke_tests_utils.create_rejecting_storage_class_cmd(name)
    if create_sc_cmd is None:
        pytest.skip('No CSI driver on this cluster with a known way to refuse '
                    'a claim; see _REJECTED_BY_PROVISIONER. A provisioner that '
                    'does not exist cannot stand in: nothing answers such a '
                    'claim, so it never reports a failure at all.')
    volume_name = f'{name}-rej'
    volume_yaml = textwrap.dedent(f"""\
        name: {volume_name}
        type: k8s-pvc
        size: 1Gi
        config:
          access_mode: ReadWriteMany
          storage_class_name: {smoke_tests_utils.rejecting_storage_class_name(name)}
    """)
    task_yaml = textwrap.dedent(f"""\
        resources:
          cpus: 0.1+
        volumes:
          /mnt/data: {volume_name}
        run: echo should not run
    """)
    # Comfortably under the timeout a ReadWriteMany volume gets (600s), so that
    # failing this fast can only be the driver's answer being acted on.
    max_seconds_to_fail = 300
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as vol_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f:
        vol_f.write(volume_yaml)
        vol_f.flush()
        task_f.write(task_yaml)
        task_f.flush()
        test = smoke_tests_utils.Test(
            'volume_refused_after_it_breaks_on_kubernetes',
            [
                create_sc_cmd,
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{vol_f.name}',
                # Nothing has asked for the claim, so the driver has not been
                # called and there is nothing wrong with it yet. If this ever
                # reports NOT_READY the premise is gone.
                f'vols=$(sky volumes ls) && echo "$vols" && '
                f'echo "$vols" | grep {volume_name} | grep READY',
                # First launch: allowed through, then fails on the rejection,
                # quoting it, well before the timeout would have expired.
                f'start=$(date +%s); '
                f'! sky launch -y -c {name} --infra kubernetes '
                f'{task_f.name} > {name}-first.log 2>&1; '
                f'elapsed=$(( $(date +%s) - start )); '
                f'cat {name}-first.log && '
                f'echo "launch took ${{elapsed}}s" && '
                f'grep -q "PVC binding issue" {name}-first.log && '
                f'grep -q "InvalidArgument" {name}-first.log && '
                f'[ "$elapsed" -lt {max_seconds_to_fail} ]',
                # The status refresh runs on its own schedule, so poll rather
                # than assume it has already happened. If it never flips, the
                # launch below would pass for the wrong reason.
                f'for i in $(seq 1 18); do '
                f'  vols=$(sky volumes ls); '
                f'  echo "$vols" | grep {volume_name} | grep -q NOT_READY '
                f'    && break; '
                f'  sleep 10; '
                f'done; echo "$vols" && '
                f'echo "$vols" | grep {volume_name} | grep NOT_READY',
                # Second launch: refused over the volume itself, without
                # waiting on a claim again.
                f'! sky launch -y -c {name} --infra kubernetes '
                f'{task_f.name} > {name}-second.log 2>&1; '
                f'cat {name}-second.log && '
                f'grep -q "not ready" {name}-second.log && '
                f'grep -q "{volume_name}" {name}-second.log && '
                f'! grep -q "waiting for volume" {name}-second.log',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                f'sky volumes delete {volume_name} -y || true',
                smoke_tests_utils.delete_rejecting_storage_class_cmd(name),
                f'rm -f {name}-first.log {name}-second.log'),
            timeout=20 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# ---------- An inline volume that cannot be provisioned ----------
@pytest.mark.kubernetes
# See test_auto_mount_not_ready_on_kubernetes: the StorageClass fixture
# needs cluster-admin kubectl co-located with the API server.
@pytest.mark.no_remote_server
@pytest.mark.parametrize('binding_mode', ['Immediate', 'WaitForFirstConsumer'])
def test_ephemeral_pending_volume_on_kubernetes(binding_mode):
    """An inline volume is created by the launch, so nothing can vet it first.

    A volume named on the task or auto-mounted is on record before the launch
    starts, and a broken one is refused there. An inline volume has no record
    to refuse over -- it is created a few seconds before the pods, as part of
    the launch it belongs to -- so the wait loop is the only thing standing
    between a broken one and the provision timeout expiring with nothing to
    show for it.

    Both binding modes are covered because they fail in different places. An
    Immediate claim is already being provisioned when the pods appear, so its
    events start before them; a WaitForFirstConsumer claim is not touched until
    the scheduler picks a node for a pod. That coverage rests on the suffix
    below: a StorageClass is cluster-scoped and named after the test, so without
    it -- whenever the run does not serialize its Kubernetes tests -- the case
    that creates the class last decides the binding mode both of them see.
    """
    mode_id = 'imm' if binding_mode == 'Immediate' else 'wffc'
    name = f'{smoke_tests_utils.get_cluster_name()}-{mode_id}'
    task_yaml = textwrap.dedent(f"""\
        resources:
          cpus: 0.1+
        volumes:
          /mnt/eph:
            size: 1Gi
            config:
              storage_class_name: {smoke_tests_utils.unprovisionable_storage_class_name(name)}
        run: echo should not run
    """)
    # Long enough for a pod to be scheduled and its claim to reach the
    # provisioner, which is what the WaitForFirstConsumer half is about.
    config = textwrap.dedent("""\
        kubernetes:
          provision_timeout: 120
    """)
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as cfg_f:
        for handle, content in ((task_f, task_yaml), (cfg_f, config)):
            handle.write(content)
            handle.flush()
        test = smoke_tests_utils.Test(
            f'ephemeral_pending_volume_{binding_mode.lower()}_on_kubernetes',
            [
                smoke_tests_utils.create_unprovisionable_storage_class_cmd(
                    name, binding_mode=binding_mode),
                smoke_tests_utils.with_config(
                    f'! sky launch -y -c {name} --infra kubernetes '
                    f'{task_f.name} > {name}-eph.log 2>&1; '
                    f'cat {name}-eph.log && '
                    f'grep -q "PVC binding issue" {name}-eph.log', cfg_f.name),
                # The claim is named, and named by the reason it is pending on
                # now rather than one it left behind minutes ago.
                f'sky logs --provision {name} > {name}-provision.log 2>&1; '
                f'grep -q "waiting for volume" {name}-provision.log && '
                f'grep -q "ExternalProvisioning" {name}-provision.log',
                # The failed launch takes the volume it created with it, rather
                # than leaving the user a record to clean up. A claim that never
                # bound is still a claim, and leaking one leaks the storage
                # behind it on a cluster where the class works.
                f'! sky volumes ls | grep -q {name}',
                # The API server only has to ask for the claim's deletion --
                # the pvc-protection finalizer clears on Kubernetes' own
                # schedule.
                f'for i in $(seq 1 12); do '
                f'  kubectl get pvc -A | grep -q {name} || break; '
                f'  sleep 5; '
                f'done; ! kubectl get pvc -A | grep -q {name}',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                smoke_tests_utils.delete_unprovisionable_storage_class_cmd(
                    name), f'rm -f {name}-eph.log {name}-provision.log'),
            timeout=15 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Every way of attaching a volume, at once ----------
@pytest.mark.kubernetes
# The RWX StorageClass lookup below reads the cluster with the agent's kubectl,
# which a remote server's agent does not have.
@pytest.mark.no_remote_server
def test_volume_mix_on_kubernetes():
    """The three ways a volume reaches a pod, in one launch.

    Each is injected by its own code path -- a task's `volumes:`, an inline
    volume created during provisioning, and the `auto_mounts` config -- and they
    have broken separately before. Mounting all three at once also covers what
    no single-volume test can: that they do not collide over mount paths or over
    the volume list handed to the template.
    """
    name = smoke_tests_utils.get_cluster_name()
    persistent_volume = f'{name}-p'
    auto_volume = f'{name}-a'
    host_path = f'/tmp/skypilot-volume-mix-{name}'
    rwx_storage_class = smoke_tests_utils.rwx_storage_class_name()
    if rwx_storage_class is not None:
        # auto_mounts only takes volumes that several pods can hold at once.
        auto_volume_kind = f'ReadWriteMany PVC on {rwx_storage_class}'
        auto_volume_yaml = textwrap.dedent(f"""\
            name: {auto_volume}
            type: k8s-pvc
            size: 1Gi
            config:
              access_mode: ReadWriteMany
              storage_class_name: {rwx_storage_class}
        """)
    else:
        # No RWX backend on this cluster. hostPath is the other volume type
        # auto_mounts accepts, and needs no storage to provision, so the rest
        # of the test still runs.
        auto_volume_kind = 'hostPath (no RWX StorageClass on this cluster)'
        auto_volume_yaml = textwrap.dedent(f"""\
            name: {auto_volume}
            type: k8s-hostpath
            config:
              host_path: {host_path}
        """)
    persistent_volume_yaml = textwrap.dedent(f"""\
        name: {persistent_volume}
        type: k8s-pvc
        size: 1Gi
        config:
          access_mode: ReadWriteOnce
    """)
    task_yaml = textwrap.dedent(f"""\
        resources:
          cpus: 0.1+
        volumes:
          /mnt/persist: {persistent_volume}
          /mnt/eph:
            size: 1Gi
        run: |
          set -e
          for d in /mnt/persist /mnt/eph /mnt/auto; do
            echo "$d ok" > $d/probe
            cat $d/probe
          done
          echo all three mounted
    """)
    config = textwrap.dedent(f"""\
        kubernetes:
          auto_mounts:
            - volume_name: {auto_volume}
              mount_paths: [/mnt/auto]
    """)
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as pers_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as auto_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as task_f, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as cfg_f:
        for handle, content in ((pers_f, persistent_volume_yaml),
                                (auto_f, auto_volume_yaml), (task_f, task_yaml),
                                (cfg_f, config)):
            handle.write(content)
            handle.flush()
        test = smoke_tests_utils.Test(
            'volume_mix_on_kubernetes',
            [
                # Which volume type the auto-mount leg used, so that a green run
                # says whether the RWX path was exercised.
                f'echo "auto-mount volume: {auto_volume_kind}"',
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{pers_f.name}',
                f'sky volumes apply -y {smoke_tests_utils.AGENT_K8S_INFRA} '
                f'{auto_f.name}',
                # An RWX class binds Immediately, so the volume above is
                # still being provisioned and cannot be mounted yet.
                smoke_tests_utils.get_cmd_wait_until_volume_is_ready(auto_volume
                                                                    ),
                smoke_tests_utils.get_cmd_wait_until_volume_is_ready(
                    persistent_volume),
                smoke_tests_utils.with_config(
                    f'sky launch -y -c {name} --infra kubernetes '
                    f'{task_f.name}', cfg_f.name),
                f'sky logs {name} 1 --status',
                f'sky logs {name} 1 | grep "all three mounted"',
                # The inline volume is recorded as ephemeral and the two the
                # user created are not. Its name is derived from the cluster's
                # and the mount path, so read it off the record rather than
                # reconstruct it.
                f'vols=$(sky volumes ls) && echo "$vols" && '
                f'echo "$vols" | grep {persistent_volume} | grep False && '
                f'echo "$vols" | grep {auto_volume} | grep False && '
                f'echo "$vols" | grep True | grep {name} '
                f'| awk \'{{print $1}}\' > {name}-eph.txt && '
                f'cat {name}-eph.txt && test -s {name}-eph.txt',
                # The written data outlives the pod that wrote it, for the
                # volume types where that is the point.
                f'sky exec {name} "cat /mnt/persist/probe /mnt/auto/probe"',
                f'sky logs {name} 2 --status',
                # Teardown takes the inline volume with it and leaves the two
                # the user created.
                f'sky down -y {name}',
                f'vols=$(sky volumes ls) && echo "$vols" && '
                f'echo "$vols" | grep {persistent_volume} && '
                f'echo "$vols" | grep {auto_volume} && '
                f'! echo "$vols" | grep -q "$(cat {name}-eph.txt)"',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                f'sky volumes delete {persistent_volume} {auto_volume} -y '
                f'|| true', f'rm -f {name}-eph.txt'),
            timeout=25 * 60,
        )
        smoke_tests_utils.run_one_test(test)


# ---------- A volume's recorded size follows its actual capacity ----------
@pytest.mark.kubernetes
# Creates and recreates the PVC with the agent's own kubectl, which a remote
# server's agent does not have.
@pytest.mark.no_remote_server
def test_volume_size_resync_on_kubernetes():
    """The recorded size has to follow the storage, not the original request.

    A volume's size is written once, when it is created or registered, so a
    volume whose backing storage changed afterwards kept advertising its
    original size forever -- in `sky volumes ls` and on the dashboard, which
    reads the same record.

    Expansion is how that happens in the wild, but it needs a StorageClass whose
    provisioner runs a resizer sidecar, which the CI clusters do not have: the
    request is accepted and then never carried out. Recreating the claim at a
    different size under the same name moves the same field (the PVC's
    status.capacity) and is read back by the same code, and it is a real
    scenario for a `use_existing` volume, whose PVC lifecycle SkyPilot does not
    own.
    """
    storage_class = smoke_tests_utils.rwx_storage_class_name()
    if storage_class is None:
        pytest.skip(
            'Needs a StorageClass that binds without a consumer. The default '
            'local-path class is WaitForFirstConsumer, so its claims stay '
            'Pending -- and a Pending claim reports no capacity to read back.')
    name = smoke_tests_utils.get_cluster_name()
    # `--use-existing` finds the PVC by the volume's own name.
    pvc = name

    def create_pvc(size: str) -> str:
        return (f'kubectl delete pvc {pvc} --ignore-not-found --wait=true && '
                f'kubectl create -f - <<EOF\n'
                f'apiVersion: v1\n'
                f'kind: PersistentVolumeClaim\n'
                f'metadata:\n'
                f'  name: {pvc}\n'
                f'spec:\n'
                f'  accessModes:\n'
                f'    - ReadWriteMany\n'
                f'  storageClassName: {storage_class}\n'
                f'  resources:\n'
                f'    requests:\n'
                f'      storage: {size}\n'
                f'EOF')

    def wait_for_capacity(size: str) -> str:
        # The size is only readable once the claim is bound; until then the
        # capacity field does not exist.
        return (f'start=$SECONDS; '
                f'while true; do '
                f'  cap=$(kubectl get pvc {pvc} '
                f'-o jsonpath="{{.status.capacity.storage}}" || true); '
                f'  echo "PVC capacity: $cap"; '
                f'  [ "$cap" = "{size}" ] && break; '
                f'  if (( $SECONDS - $start > 120 )); then '
                f'    echo "Timeout waiting for PVC {pvc} to report {size}"; '
                f'    kubectl describe pvc {pvc}; exit 1; '
                f'  fi; '
                f'  sleep 5; '
                f'done')

    def size_is(size: str, was: Optional[str] = None) -> str:
        # -w so the size cannot be matched by another column of the same row.
        cmd = (f'vols=$(sky volumes ls) && echo "$vols" && '
               f'echo "$vols" | grep {name} | grep -w "{size}"')
        if was is not None:
            # The old size has to be gone, not merely accompanied.
            cmd += f' && ! echo "$vols" | grep {name} | grep -qw "{was}"'
        return cmd

    test = smoke_tests_utils.Test(
        'volume_size_resync_on_kubernetes',
        [
            f'echo "StorageClass under test: {storage_class}"',
            create_pvc('2Gi'),
            wait_for_capacity('2Gi'),
            # No --size: the recorded size has to come from the claim, so that
            # the check below cannot pass on what the command line said.
            f'sky volumes apply -y -n {name} --type k8s-pvc '
            f'{smoke_tests_utils.AGENT_K8S_INFRA} --use-existing',
            size_is('2Gi'),
            # The storage changes behind SkyPilot's back.
            create_pvc('5Gi'),
            wait_for_capacity('5Gi'),
            # `ls --refresh` runs the same refresh the background daemon runs,
            # without waiting out its interval.
            f'sky volumes ls --refresh > /dev/null',
            size_is('5Gi', was='2Gi'),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky volumes delete {name} -y || true',
            f'kubectl delete pvc {pvc} --ignore-not-found'),
        timeout=10 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Container logs from task on Kubernetes ----------

_POD_COLUMNS = ('--no-headers -o custom-columns="NS:.metadata.namespace,'
                'NAME:.metadata.name,'
                'CLUSTER:.metadata.annotations.skypilot-cluster-name"')


def _set_cluster_pods(name):
    """Shell snippet setting `$all_pods` to the `NS NAME CLUSTER` rows.

    Rows are selected by an exact match on the `skypilot-cluster-name`
    annotation rather than a substring grep on the pod name, because a
    substring also matches the `-cloud-cmd` helper pod and any same-prefixed
    leftover from another run.

    `smoke_tests_utils.run_cloud_cmd_on_cluster` dispatches these commands to
    one of two places, and kubectl runs with a different identity in each:

    - against a local API server, the command runs verbatim on the test
      machine, against the local kubeconfig. That credential is typically
      cluster-wide, but its default namespace is whatever the kubeconfig
      context says, which need not be the namespace SkyPilot placed the pods
      in (a `kubernetes.namespace` override, or a workspace-scoped namespace).
      Only a cluster-scoped list is guaranteed to find them.

    - on a `--remote-server` run, the command goes through `sky exec` into the
      cloud-cmd pod, where kubectl authenticates as the least-privilege
      `skypilot-service-account`. That account has full access within its own
      namespace -- which is the namespace the cluster's pods are in, so a
      namespace-scoped list finds them -- but no cluster-scoped access to
      pods, so `kubectl get pods -A` is rejected outright::

        pods is forbidden: User
        "system:serviceaccount:<ns>:skypilot-service-account" cannot list
        resource "pods" in API group "" at the cluster scope

    So neither form works in both places: `-A` is the only one that reliably
    finds the pods in the first case, and the only one that is refused in the
    second. Hence namespace-scoped first, widening to `-A` only when that
    returned nothing. Errors are discarded on both attempts -- a denied or
    empty lookup just leaves `$all_pods` empty and the caller's retry loop
    tries again.
    """
    get = f'kubectl get pods -l skypilot-cluster-name {_POD_COLUMNS}'
    match = f'awk -v n="{name}" \'$3==n\''
    return (f'all_pods=$({get} 2>/dev/null | {match}); '
            f'if [ -z "$all_pods" ]; then '
            f'all_pods=$({get} -A 2>/dev/null | {match}); fi')


def _check_container_logs(name, logs, total_lines, count, timeout=60):
    """Check if the container logs contain the expected number of logging lines.

    Each line should be only one number in the given range and should show up
    count number of times. We skip the messages that we see in the job from
    running setup with set -x.

    This function includes a retry mechanism because there can be a small delay
    between job completion and when container logs become fully available via
    kubectl logs.
    """
    # The awk script checks if each number from 1 to total_lines appears
    # exactly 'count' times and that no other numbers are present.
    awk_check = f"""awk '
  /^[0-9]+$/ {{ counts[$0]++ }}
  END {{
    if (length(counts) != {total_lines}) {{
      exit 1
    }}
    for (i = 1; i <= {total_lines}; i++) {{
      if (counts[i] != {count}) {{
        exit 1
      }}
    }}
    exit 0
  }}'"""

    # Wrap in a retry loop with timeout
    output_cmd = f'''
start_time=$SECONDS
while true; do
    if (( $SECONDS - start_time > {timeout} )); then
        echo "Timeout after {timeout} seconds waiting for container logs"
        exit 1
    fi
    s=$({logs})
    if echo "$s" | {awk_check}; then
        echo "Container logs verified successfully"
        break
    fi
    echo "Waiting for container logs to be ready..."
    sleep 5
done
'''
    return smoke_tests_utils.run_cloud_cmd_on_cluster(
        name,
        output_cmd,
    )


@pytest.mark.kubernetes
def test_container_logs_multinode_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    task_yaml = 'tests/test_yamls/test_k8s_logs.yaml'
    # xargs -r -L1 (not plain xargs): kubectl logs takes exactly one pod, but
    # plain xargs concatenates every matching pod into a single invocation,
    # and -r skips the call entirely when nothing matched.
    head_logs = (
        f'{_set_cluster_pods(name)}; echo "$all_pods"; '
        'echo "$all_pods" | '
        # Exclude the cloud cmd execution pod.
        'grep -v "cloud-cmd" | '
        'grep head | '
        """ awk '{print "-n " $1 " " $2}' | xargs -r -L1 kubectl logs""")
    worker_logs = (
        f'{_set_cluster_pods(name)}; echo "$all_pods"; '
        'echo "$all_pods" | grep worker | '
        """ awk '{print "-n " $1 " " $2}' | xargs -r -L1 kubectl logs""")
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        test = smoke_tests_utils.Test(
            'container_logs_multinode_kubernetes',
            [
                f'sky launch -y -c {name} --infra kubernetes {task_yaml} --num-nodes 2',
                # Pin the cloud-cmd helper to the context the target landed on
                # so its in-cluster kubectl can see the target's resources.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                _check_container_logs(name, head_logs, 9, 1),
                _check_container_logs(name, worker_logs, 9, 1),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_container_logs_two_jobs_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    task_yaml = 'tests/test_yamls/test_k8s_logs.yaml'
    # xargs -r -L1 (not plain xargs): kubectl logs takes exactly one pod, but
    # plain xargs concatenates every matching pod into a single invocation,
    # and -r skips the call entirely when nothing matched.
    pod_logs = (
        f'{_set_cluster_pods(name)}; echo "$all_pods"; '
        'echo "$all_pods" | '
        # Exclude the cloud cmd execution pod.
        'grep -v "cloud-cmd" | '
        'grep head |'
        """ awk '{print "-n " $1 " " $2}' | xargs -r -L1 kubectl logs""")
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        test = smoke_tests_utils.Test(
            'test_container_logs_two_jobs_kubernetes',
            [
                f'sky launch -y -c {name} --infra kubernetes {task_yaml}',
                f'sky launch -y -c {name} --infra kubernetes {task_yaml}',
                # Pin the cloud-cmd helper to the context the target landed on
                # so its in-cluster kubectl can see the target's resources.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                _check_container_logs(name, pod_logs, 9, 2),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_container_logs_two_simultaneous_jobs_kubernetes():
    name = smoke_tests_utils.get_cluster_name()
    task_yaml = 'tests/test_yamls/test_k8s_logs.yaml '
    # xargs -r -L1 (not plain xargs): kubectl logs takes exactly one pod, but
    # plain xargs concatenates every matching pod into a single invocation,
    # and -r skips the call entirely when nothing matched.
    pod_logs = (
        f'{_set_cluster_pods(name)}; echo "$all_pods"; '
        'echo "$all_pods" | '
        # Exclude the cloud cmd execution pod.
        'grep -v "cloud-cmd" | '
        'grep head |'
        """ awk '{print "-n " $1 " " $2}' | xargs -r -L1 kubectl logs""")
    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        test = smoke_tests_utils.Test(
            'test_container_logs_two_simultaneous_jobs_kubernetes',
            [
                f'sky launch -y -c {name} --infra kubernetes',
                # Pin the cloud-cmd helper to the context the target landed on
                # so its in-cluster kubectl can see the target's resources.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                f'sky exec -c {name} -d {task_yaml}',
                f'sky exec -c {name} -d {task_yaml}',
                'sleep 30',
                _check_container_logs(name, pod_logs, 9, 2),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Task: n=2 nodes with setups. ----------
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not have V100 gpus
@pytest.mark.no_ibm  # IBM cloud currently doesn't provide public image with CUDA
@pytest.mark.no_do  # DO does not have V100 gpus
@pytest.mark.no_nebius  # Nebius does not have V100 gpus
@pytest.mark.no_hyperbolic  # Hyperbolic does not have V100 gpus
@pytest.mark.no_seeweb  # Seeweb does not have V100 gpus
@pytest.mark.skip(
    reason=
    'The resnet_distributed_tf_app is flaky, due to it failing to detect GPUs.')
def test_distributed_tf(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'resnet_distributed_tf_app',
        [
            # NOTE: running it twice will hang (sometimes?) - an app-level bug.
            f'python examples/resnet_distributed_tf_app.py {name} {generic_cloud}',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=25 * 60,  # 25 mins (it takes around ~19 mins)
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing GCP start and stop instances ----------
@pytest.mark.gcp
def test_gcp_start_stop():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'gcp-start-stop',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} examples/gcp_start_stop.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky exec {name} examples/gcp_start_stop.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
            # Ensure the raylet process has the correct file descriptor limit.
            smoke_tests_utils.get_check_raylet_nofile_limit_cmd(name),
            f'sky logs {name} 3 --status',  # Ensure the job succeeded.
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=40),
            f'sky start -y {name} -i 1',
            f'sky exec {name} examples/gcp_start_stop.yaml',
            f'sky logs {name} 4 --status',  # Ensure the job succeeded.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[
                    sky.ClusterStatus.STOPPED, sky.ClusterStatus.INIT
                ],
                timeout=200),
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing Azure start and stop instances ----------
@pytest.mark.azure
def test_azure_start_stop():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'azure-start-stop',
        [
            f'sky launch -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} examples/azure_start_stop.yaml',
            f'sky exec {name} examples/azure_start_stop.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            # Ensure the raylet process has the correct file descriptor limit.
            smoke_tests_utils.get_check_raylet_nofile_limit_cmd(name),
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
            f'sky stop -y {name}',
            f'sky start -y {name} -i 1',
            f'sky exec {name} examples/azure_start_stop.yaml',
            f'sky logs {name} 3 --status',  # Ensure the job succeeded.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[
                    sky.ClusterStatus.STOPPED, sky.ClusterStatus.INIT
                ],
                timeout=280) +
            f'|| {{ ssh {name} "cat ~/.sky/skylet.log"; exit 1; }}',
        ],
        f'sky down -y {name}',
        timeout=30 * 60,  # 30 mins
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing Autostopping ----------
@pytest.mark.no_fluidstack  # FluidStack does not support stopping in SkyPilot implementation
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not support stopping instances
@pytest.mark.no_ibm  # FIX(IBM) sporadically fails, as restarted workers stay uninitialized indefinitely
@pytest.mark.no_kubernetes  # Kubernetes does not autostop yet
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 and autostop yet
@pytest.mark.no_seeweb  # Seeweb does not support autostop
@pytest.mark.no_slurm  # Slurm does not support autostop yet
def test_autostop_wait_for_jobs(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    # Azure takes ~ 7m15s (435s) to autostop a VM, so here we use 600 to ensure
    # the VM is stopped.
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    # Launching and starting Azure clusters can take a long time too. e.g., restart
    # a stopped Azure cluster can take 7m. So we set the total timeout to 70m.
    total_timeout_minutes = 70 if generic_cloud == 'azure' else 20
    test = smoke_tests_utils.Test(
        'autostop_wait_for_jobs',
        [
            f'sky launch -y -d -c {name} --num-nodes 2 --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            f'sky autostop -y {name} -i 1 --wait-for jobs',

            # Ensure autostop is set.
            f'sky status | grep {name} | grep "1m"',

            # Ensure the cluster is not stopped early.
            'sleep 40',
            f's=$(sky status {name} --refresh); echo "$s"; echo; echo; echo "$s"  | grep {name} | grep UP',

            # Ensure the cluster is STOPPED.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),

            # Ensure the cluster is UP.
            # Change the autostop setting to be very high so we can test
            # resetting it.
            f'sky start -y {name} -i 500',
            f'sky status | grep {name} | grep "UP"',

            # Ensure the job succeeded.
            f'sky exec {name} tests/test_yamls/minimal.yaml',
            f'sky logs {name} 2 --status',

            # Test restarting the idleness timer via reset:
            f'sky autostop -y {name} -i 1 --wait-for jobs',  # Idleness starts counting.
            'sleep 40',  # Almost reached the threshold.
            f'sky autostop -y {name} -i 1 --wait-for jobs',  # Should restart the timer.
            'sleep 40',
            f's=$(sky status {name} --refresh); echo "$s"; echo; echo; echo "$s" | grep {name} | grep UP',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),

            # Test restarting the idleness timer via exec:
            # Change the autostop setting to be very high so we can test
            # resetting it.
            f'sky start -y {name} -i 500',
            f'sky status | grep {name} | grep "UP"',
            f'sky autostop -y {name} -i 1 --wait-for jobs',  # Idleness starts counting.
            'sleep 45',  # Almost reached the threshold.
            f'sky exec {name} echo hi',  # Should restart the timer.
            'sleep 45',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=total_timeout_minutes * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_fluidstack  # FluidStack does not support stopping in SkyPilot implementation
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not support stopping instances
@pytest.mark.no_ibm  # FIX(IBM) sporadically fails, as restarted workers stay uninitialized indefinitely
@pytest.mark.no_kubernetes  # Kubernetes does not autostop yet
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 and autostop yet
@pytest.mark.no_seeweb  # Seeweb does not support autostop
@pytest.mark.no_slurm  # Slurm does not support autostop yet
def test_autostop_wait_for_jobs_and_ssh(generic_cloud: str):
    """Test that autostop is prevented when SSH sessions are active."""
    name = smoke_tests_utils.get_cluster_name()
    # See test_autostop_wait_for_jobs() for explanation of autostop_timeout.
    autostop_timeout = 600 if generic_cloud == 'azure' else 250

    test = smoke_tests_utils.Test(
        'autostop_wait_for_jobs_and_ssh',
        [
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            # --wait-for jobs_and_ssh is the default, so we don't need to specify it here.
            f'sky autostop -y {name} -i 1',

            # Ensure autostop is set.
            f'sky status | grep {name} | grep "1m"',

            # Ensure the job succeeded.
            f'sky queue {name} | grep SUCCEEDED',

            # Start an interactive SSH session to keep the cluster active.
            # -tt forces a pseudo-terminal to be allocated.
            f'ssh -tt {name} "sleep 180"',

            # Ensure the cluster is still UP (autostop should be prevented by active SSH session).
            f's=$(sky status {name} --refresh); echo "$s"; echo; echo; echo "$s" | grep {name} | grep UP',

            # Now the cluster should autostop since no SSH sessions are active
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_fluidstack  # FluidStack does not support stopping in SkyPilot implementation
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not support stopping instances
@pytest.mark.no_ibm  # FIX(IBM) sporadically fails, as restarted workers stay uninitialized indefinitely
@pytest.mark.no_scp  # 180s does not enough
@pytest.mark.no_kubernetes  # Kubernetes does not autostop yet
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 and autostop yet
@pytest.mark.no_seeweb  # Seeweb does not support autostop
@pytest.mark.no_slurm  # Slurm does not support autostop yet
def test_autostop_wait_for_none(generic_cloud: str):
    """Test that autostop is prevented when hard stop is set."""
    name = smoke_tests_utils.get_cluster_name()
    # See test_autostop_wait_for_jobs() for explanation of autostop_timeout.
    autostop_timeout = 600 if generic_cloud == 'azure' else 250

    test = smoke_tests_utils.Test(
        'autostop_with_hard_stop',
        [
            # Launch a cluster with a long running job (1h).
            f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} sleep 3600 --async',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=180),

            # Set wait mode to none, so the cluster doesn't wait for the job to finish.
            f'sky autostop -y {name} -i 1 --wait-for none',
            f'sky status | grep {name} | grep "1m"',

            # The cluster should autostop.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


def _get_cancel_task_with_cloud(name, cloud, timeout=15 * 60):
    test = smoke_tests_utils.Test(
        f'{cloud}-cancel-task',
        [
            f'sky launch -c {name} examples/resnet_app.yaml --infra {cloud} -y -d',
            # Wait the job to be scheduled and finished setup.
            f'until sky queue {name} | grep "RUNNING"; do sleep 10; done',
            # Wait the setup and initialize before the GPU process starts.
            'sleep 120',
            f'sky exec {name} "nvidia-smi | grep python"',
            f'sky logs {name} 2 --status || {{ sky logs {name} --no-follow 1 && exit 1; }}',  # Ensure the job succeeded.
            f'sky cancel -y {name} 1',
            'sleep 60',
            # check if the python job is gone.
            f'sky exec {name} "! nvidia-smi | grep python"',
            f'sky logs {name} 3 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=timeout,
    )
    return test


# ---------- Testing `sky cancel` ----------
@pytest.mark.aws
def test_cancel_aws():
    name = smoke_tests_utils.get_cluster_name()
    test = _get_cancel_task_with_cloud(name, 'aws')
    smoke_tests_utils.run_one_test(test)


@pytest.mark.gcp
def test_cancel_gcp():
    name = smoke_tests_utils.get_cluster_name()
    test = _get_cancel_task_with_cloud(name, 'gcp')
    smoke_tests_utils.run_one_test(test)


@pytest.mark.azure
def test_cancel_azure():
    name = smoke_tests_utils.get_cluster_name()
    test = _get_cancel_task_with_cloud(name, 'azure', timeout=30 * 60)
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_fluidstack  # Fluidstack does not support V100 gpus for now
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not have V100 gpus
@pytest.mark.no_ibm  # IBM cloud currently doesn't provide public image with CUDA
@pytest.mark.no_paperspace  # Paperspace has `gnome-shell` on nvidia-smi
@pytest.mark.no_scp  # SCP does not have T4 gpus
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support num_nodes > 1 yet
@pytest.mark.resource_heavy
@pytest.mark.parametrize('accelerator', [{'do': 'H100', 'nebius': 'L40S'}])
def test_cancel_pytorch(generic_cloud: str, accelerator: Dict[str, str]):
    if generic_cloud in ('kubernetes', 'slurm'):
        accelerator = smoke_tests_utils.get_available_gpus(infra=generic_cloud)
        if not accelerator:
            pytest.fail(f'No GPUs available for {generic_cloud}.')
    else:
        accelerator = accelerator.get(generic_cloud, 'T4')
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'cancel-pytorch',
        [
            f'sky launch -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus {accelerator} examples/resnet_distributed_torch.yaml -y -d',
            # Wait until the setup finishes.
            smoke_tests_utils.
            get_cmd_wait_until_job_status_contains_matching_job_id(
                cluster_name=name,
                job_id='1',
                job_status=[sky.JobStatus.RUNNING, sky.JobStatus.SUCCEEDED],
                timeout=360),
            # Wait the GPU process to start.
            'sleep 90',
            f'sky exec {name} --num-nodes 2 \'s=$(nvidia-smi); echo "$s"; echo "$s" | grep python || '
            # When run inside container/k8s, nvidia-smi cannot show process ids.
            # See https://github.com/NVIDIA/nvidia-docker/issues/179
            # To work around, we check if GPU utilization is greater than 0.
            f'[ $(nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits) -gt 0 ]\'',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
            f'sky cancel -y {name} 1',
            'sleep 60',
            f'sky exec {name} --num-nodes 2 \'s=$(nvidia-smi); echo "$s"; (echo "$s" | grep "No running process") || '
            # Ensure Xorg is the only process running.
            '[ $(nvidia-smi | grep -A 10 Processes | grep -A 10 === | grep -v Xorg) -eq 2 ]\'',
            f'sky logs {name} 3 --status',  # Ensure the job succeeded.
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# can't use `_get_cancel_task_with_cloud()`, as command `nvidia-smi`
# requires a CUDA public image, which IBM doesn't offer
@pytest.mark.ibm
def test_cancel_ibm():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'ibm-cancel-task',
        [
            f'sky launch -y -c {name} --infra ibm examples/minimal.yaml',
            f'sky exec {name} -n {name}-1 -d  "while true; do echo \'Hello SkyPilot\'; sleep 2; done"',
            'sleep 20',
            f'sky queue {name} | grep {name}-1 | grep RUNNING',
            f'sky cancel -y {name} 2',
            f'sleep 5',
            f'sky queue {name} | grep {name}-1 | grep CANCELLED',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing use-spot option ----------
@pytest.mark.no_fluidstack  # FluidStack does not support spot instances
@pytest.mark.no_lambda_cloud  # Lambda Cloud does not support spot instances
@pytest.mark.no_paperspace  # Paperspace does not support spot instances
@pytest.mark.no_ibm  # IBM Cloud does not support spot instances
@pytest.mark.no_scp  # SCP does not support spot instances
@pytest.mark.no_kubernetes  # Kubernetes does not have a notion of spot instances
@pytest.mark.no_slurm  # Slurm does not have a notion of spot instances
@pytest.mark.no_nebius  # Nebius does not support non-GPU spot instances
@pytest.mark.no_hyperbolic  # Hyperbolic does not support spot instances
@pytest.mark.no_shadeform  # Shadeform does not support spot instances
@pytest.mark.no_seeweb  # Seeweb does not support spot instances
@pytest.mark.no_do
def test_use_spot(generic_cloud: str):
    """Test use-spot and sky exec."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'use-spot',
        [
            f'sky launch -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml --use-spot -y',
            f'sky logs {name} 1 --status',
            f'sky exec {name} echo hi',
            f'sky logs {name} 2 --status',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# Reads the head VM's spec through SkyPilot's nebius adaptor, the same
# GetInstance read the provisioner's start() check uses, and asserts the
# spot pricing opt-in. The nebius CLI's JSON output does not include the
# pricing field, so the SDK is used here.
_NEBIUS_PRICING_MODEL_CHECK = textwrap.dedent("""\
    import os
    from sky.adaptors import nebius
    service = nebius.compute().InstanceServiceClient(nebius.sdk())
    instance = nebius.sync_call(
        service.get_by_name(nebius.nebius_common().GetByNameRequest(
            parent_id=os.environ['PROJECT_ID'],
            name=os.environ['INSTANCE_NAME'])))
    instance = nebius.sync_call(
        service.get(nebius.compute().GetInstanceRequest(
            id=instance.metadata.id)))
    mode = instance.spec.which_field_in_oneof('pricing_model')
    print(f'{instance.metadata.id}: preemptible='
          f'{instance.spec.check_presence("preemptible")}, '
          f'pricing_model={mode}')
    assert mode == 'follows_spot_price', f'unexpected pricing_model: {mode}'
    """)


@pytest.mark.nebius
def test_use_spot_nebius_gpu():
    """Test Nebius GPU spot launch with explicit pricing opt-in verification.

    Spot on Nebius is GPU-only, so unlike test_use_spot (CPU, excluded for
    Nebius) this launches an L40S spot cluster. Verifies that:
    1. The cluster launches and the job succeeds with --use-spot
    2. The head VM's Nebius spec selects the price-taking spot pricing
       model (follows_spot_price)
    3. sky stop + sky start round-trips on the spot cluster (a restarted
       spot VM keeps its pricing opt-in, so start does not require manual
       migration)
    """
    name = smoke_tests_utils.get_cluster_name()
    # The provision log records the head VM's instance name and Nebius
    # project ("Creating instance <name> in project <id>.").
    check_pricing_model_cmd = (
        f'PROVISION_LINE=$(sky logs --provision {name} | '
        f'grep -oE \'Creating instance [^ .]+ in project [^ .]+\' | '
        f'head -1) && '
        f'INSTANCE_NAME=$(echo "$PROVISION_LINE" | awk \'{{print $3}}\') && '
        f'PROJECT_ID=$(echo "$PROVISION_LINE" | awk \'{{print $NF}}\') && '
        f'echo "Head instance: $INSTANCE_NAME in project $PROJECT_ID" && '
        f'INSTANCE_NAME="$INSTANCE_NAME" PROJECT_ID="$PROJECT_ID" '
        f'python -c {shlex.quote(_NEBIUS_PRICING_MODEL_CHECK)}')
    test = smoke_tests_utils.Test(
        'use-spot-nebius-gpu',
        [
            f'sky launch -y -c {name} --infra nebius --gpus L40S:1 '
            f'--use-spot \'echo hello from nebius spot\'',
            f'sky logs {name} 1 --status',
            check_pricing_model_cmd,
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                name, [sky.ClusterStatus.STOPPED], timeout=10 * 60),
            f'sky start -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                name, [sky.ClusterStatus.UP], timeout=15 * 60),
            f'sky exec {name} \'echo hello after spot restart\'',
            f'sky logs {name} 2 --status',
        ],
        f'sky down -y {name}',
        timeout=40 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.azure
def test_azure_spot_instance_verification():
    """Test Azure spot instance provisioning with explicit verification.
    This test verifies that when --use-spot is specified for Azure:
    1. The cluster launches successfully
    2. The instances are actually provisioned as spot instances
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'azure-spot-verification',
        [
            f'sky launch -c {name} --infra azure {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml --use-spot -y',
            f'sky logs {name} 1 --status', f'TARGET_VM_NAME="{name}"; '
            'VM_INFO=$(az vm list --query "[?contains(name, \'$TARGET_VM_NAME\')].{Name:name, ResourceGroup:resourceGroup}" -o tsv); '
            '[[ -z "$VM_INFO" ]] && exit 1; '
            'FULL_VM_NAME=$(echo "$VM_INFO" | awk \'{print $1}\'); '
            'RESOURCE_GROUP=$(echo "$VM_INFO" | awk \'{print $2}\'); '
            'VM_DETAILS=$(az vm list --resource-group "$RESOURCE_GROUP" '
            '--query "[?name==\'$FULL_VM_NAME\'].{Name:name, Location:location, Priority:priority}" -o table); '
            '[[ -z "$VM_DETAILS" ]] && exit 1; '
            'echo "VM Details:"; echo "$VM_DETAILS"; '
            'echo "$VM_DETAILS" | grep -qw "Spot" && exit 0 || exit 1'
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.gcp
def test_stop_gcp_spot():
    """Test GCP spot can be stopped, autostopped, restarted."""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'stop_gcp_spot',
        [
            f'sky launch -c {name} --infra gcp {smoke_tests_utils.LOW_RESOURCE_ARG} --use-spot -y -- touch myfile',
            # stop should go through:
            f'sky stop {name} -y',
            f'sky start {name} -y',
            f'sky exec {name} -- ls myfile',
            f'sky logs {name} 2 --status',
            f'sky autostop {name} -i0 -y',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=90),
            f'sky start {name} -y',
            f'sky exec {name} -- ls myfile',
            f'sky logs {name} 3 --status',
            # -i option at launch should go through:
            f'sky launch -c {name} -i0 -y',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=120),
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing env ----------
def test_inline_env(generic_cloud: str):
    """Test env"""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'test-inline-env',
        [
            f'sky launch -c {name} -y --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --env TEST_ENV="hello world" -- "([[ ! -z \\"\$TEST_ENV\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_IPS}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_RANK}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NUM_NODES}\\" ]]) || exit 1"',
            'sleep 20',
            f'sky logs {name} 1 --status',
            f'sky exec {name} --env TEST_ENV2="success" "([[ ! -z \\"\$TEST_ENV2\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_IPS}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_RANK}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NUM_NODES}\\" ]]) || exit 1"',
            f'sky logs {name} 2 --status',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing env file ----------
@pytest.mark.no_hyperbolic  # Hyperbolic fails to provision resources
def test_inline_env_file(generic_cloud: str):
    """Test env"""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'test-inline-env-file',
        [
            f'sky launch -c {name} -y --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} --env TEST_ENV="hello world" -- "([[ ! -z \\"\$TEST_ENV\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_IPS}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_RANK}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NUM_NODES}\\" ]]) || exit 1"',
            f'sky logs {name} 1 --status',
            f'sky exec {name} --env-file examples/sample_dotenv "([[ ! -z \\"\$TEST_ENV2\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_IPS}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NODE_RANK}\\" ]] && [[ ! -z \\"\${constants.SKYPILOT_NUM_NODES}\\" ]]) || exit 1"',
            f'sky logs {name} 2 --status',
        ],
        f'sky down -y {name}',
        smoke_tests_utils.get_timeout(generic_cloud),
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing custom image ----------
@pytest.mark.aws
def test_aws_custom_image():
    """Test AWS custom image"""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'test-aws-custom-image',
        [
            f'sky launch -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} --retry-until-up -y tests/test_yamls/test_custom_image.yaml --infra aws/us-east-2 --image-id ami-062ddd90fb6f8267a',  # Nvidia image
            f'sky logs {name} 1 --status',
        ],
        f'sky down -y {name}',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.aws
@pytest.mark.parametrize(
    'image_id',
    [
        'docker:verlai/verl:sgl055.latest',
        # 'docker:nvcr.io/nvidia/quantum/cuda-quantum:cu12-0.10.0',
    ])
def test_aws_custom_docker_image_with_motd(image_id):
    """Test AWS custom image with MOTD contamination"""
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'test-aws-custom-image',
        [
            f'sky launch -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} --retry-until-up -y tests/test_yamls/test_custom_image.yaml --infra aws --image-id {image_id}',
            f'sky logs {name} 1 --status',
        ],
        f'sky down -y {name}',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.resource_heavy
@pytest.mark.kubernetes
@pytest.mark.parametrize(
    'image_id',
    [
        'docker:nvidia/cuda:11.8.0-devel-ubuntu18.04',
        'docker:ubuntu:18.04',
        # Test a pinned miniconda image on a supported Debian release
        # (bookworm), with python 3.13 installed by default.
        'docker:continuumio/miniconda3:25.3.1-1',
        # Test python>=3.12 where SkyPilot should automatically create a separate
        # conda env for runtime with python 3.10.
        'docker:continuumio/miniconda3:latest',
        # Test image with custom MOTD that can potentially interfere with
        # SSH user/rsync path detection.
        'docker:nvcr.io/nvidia/quantum/cuda-quantum:cu12-0.10.0',
        # Verify the NeMo framework image works with SkyPilot. nemo has no
        # :latest tag, so update this tag periodically.
        'docker:nvcr.io/nvidia/nemo:26.04.00',
        # Test image with Python 3.12 site-packages as WORKDIR, which causes
        # import failures if CWD is not handled properly. When SkyPilot's Python
        # 3.10 venv runs, it finds Python 3.12 compiled packages (like rpds) in
        # CWD first, causing "ModuleNotFoundError: No module named 'rpds.rpds'".
        # Created with:
        # FROM python:3.12-slim
        # RUN pip install jsonschema
        # WORKDIR /usr/local/lib/python3.12/site-packages
        'docker:michaelvll/skypilot-custom-image-test-cases:py312-site-packages-workdir-v1'
    ])
def test_kubernetes_custom_image(image_id):
    """Test Kubernetes custom image"""
    accelerator = smoke_tests_utils.get_available_gpus()
    name = smoke_tests_utils.get_cluster_name()
    gpus_arg = f'{accelerator}:1' if accelerator else 'none'
    test = smoke_tests_utils.Test(
        'test-kubernetes-custom-image',
        [
            f'sky launch -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} --retry-until-up -y tests/test_yamls/test_custom_image.yaml --infra kubernetes/none --image-id {image_id} --gpus {gpus_arg}',
            f'sky logs {name} 1 --status',
            # Try exec to run again and check if the logs are printed
            f'sky exec {name} tests/test_yamls/test_custom_image.yaml --infra kubernetes/none --image-id {image_id} --gpus {gpus_arg} | grep "Hello 100"',
            # Make sure ssh is working with custom username
            f'ssh {name} echo hi | grep hi',
        ],
        f'sky down -y {name}',
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_pod_failure_detection():
    """Test that we detect pod failures and log useful details.

    We use busybox image because it doesn't have bash,
    so we know the pod must fail.
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'test-kubernetes-pod-failure-detection',
        [
            f'sky launch -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} -y --image-id docker:busybox:latest --infra kubernetes echo hi || true',
            # Check that the provision logs contain the expected error message.
            # busybox has no bash, so the container terminates with a non-zero
            # exit code while the pod is still Pending, which now fast-fails with
            # a "terminated with error while pod is still pending" message
            # carrying the StartError reason (instead of the old PodFailed path).
            f's=$(sky logs --provision {name}) && echo "==Validating error message==" && echo "$s" && echo "$s" | grep "terminated with error while pod is still pending" | grep "StartError"',
        ],
        f'sky down -y {name}',
        timeout=10 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
@pytest.mark.resource_heavy  # Not actually resource heavy, but can't reproduce on kind clusters.
@pytest.mark.no_auto_retry
def test_kubernetes_container_status_unknown_status_refresh():
    """Test sky status --refresh handles evicted pods without crashing.

    When pods are evicted due to ephemeral storage limits, containers may enter
    ContainerStatusUnknown state with terminated.finishedAt=null. This test
    verifies that SkyPilot handles evicted pods without erroring.

    Note: This test is inherently flaky, it may succeed even before the fix.
    Triggering ContainerStatusUnknown (where finishedAt is null) requires the kubelet
    to lose contact with the container runtime during eviction, which is racy. The pod
    may instead get a clean termination with finishedAt set.

    Regression test for #8674.
    """
    name = smoke_tests_utils.get_cluster_name()

    test = smoke_tests_utils.Test(
        'kubernetes_container_status_unknown_status_refresh',
        [
            # First, launch the cluster with an idle task so provisioning
            # completes fully (ray, skylet started) before pods get evicted.
            f'sky launch -y -c {name} --infra kubernetes --num-nodes 8 -- "echo cluster ready"',
            # Now trigger eviction via exec --detach-run on the running cluster.
            f'sky exec {name} --detach-run tests/test_yamls/test_k8s_ephemeral_storage_eviction.yaml',
            # Poll sky status --refresh, fail fast if error found.
            # Before the fix this logged: "Failed to query ... [TypeError]..."
            (f'for i in $(seq 1 20); do '
             f'echo "=== status refresh attempt $i ===" && '
             f'OUT=$(sky status {name} -v --refresh 2>&1) && '
             f'echo "$OUT" && '
             f'if echo "$OUT" | grep -q "TypeError"; then '
             f'echo "FAIL: TypeError found" && exit 1; fi && '
             f'if echo "$OUT" | grep -q "Failed to refresh status"; then '
             f'echo "FAIL: Refresh failed" && exit 1; fi; done'),
        ],
        f'sky down -y {name}',
        timeout=10 * 60,
    )
    smoke_tests_utils.run_one_test(test)


def _render_pending_volume_yaml(name: str) -> str:
    """A task yaml whose pod mounts a Secret that does not exist.

    The pod stays ContainerCreating with FailedMount events, which is what
    the pending-reason tests assert on. The hostPath volume this template
    used before is refused by the pod_config validation (a
    task pod_config may not mount host paths), so the mount failure now
    comes from a nonexistent Secret, which stays task-allowed. The secret
    name is unique per run: two runs may share the K8s cluster.
    """
    template_str = pathlib.Path(
        'tests/test_yamls/test_k8s_pending_volume.yaml.j2').read_text()
    return jinja2.Template(template_str).render(
        secret_name=f'does-not-exist-{name}')


@pytest.mark.kubernetes
def test_kubernetes_pod_pending_reason():
    """Ensure pending pod reasons are surfaced in provision logs."""
    name = smoke_tests_utils.get_cluster_name()
    task_yaml_content = _render_pending_volume_yaml(name)

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(task_yaml_content)
        f.flush()

        # This launch will be stuck in pending, so launch
        # in background and kill after timeout.
        launch_with_timeout_cmd = (
            f'sky launch -y -c {name} --infra kubernetes {f.name} & '
            f'LAUNCH_PID=$!; '
            f'sleep 60; '
            f'kill $LAUNCH_PID 2>/dev/null || true; '
            f'wait $LAUNCH_PID 2>/dev/null || true')

        test = smoke_tests_utils.Test(
            'kubernetes_pod_pending_reason',
            [
                launch_with_timeout_cmd,
                f's=$(sky logs --provision {name} --no-follow 2>&1); echo "$s"; echo; '
                f'echo "$s" | grep "is pending: FailedMount: MountVolume.SetUp failed for volume"'
            ],
            f'sky down -y {name}',
            timeout=10 * 60,
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_pod_failed_mount_escalation():
    """A persistent volume mount failure must FAIL provisioning (not hang
    forever in ContainerCreating), and the error must carry the kubelet
    FailedMount event message so the user can act on it."""
    name = smoke_tests_utils.get_cluster_name()
    task_yaml_content = _render_pending_volume_yaml(name)

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w') as f:
        f.write(task_yaml_content)
        f.flush()

        test = smoke_tests_utils.Test(
            'kubernetes_pod_failed_mount_escalation',
            [
                # Pin the launch to a single context: the bad mount
                # reproduces on every context, so on a multi-context API
                # server an unpinned launch would fail over context after
                # context — each attempt consuming the full mount-failure
                # deadline — and could not exit within the test timeout.
                # Launch the cloud-cmd helper and pin to the context it
                # lands on (all three steps are no-ops on a local
                # single-context server).
                smoke_tests_utils.launch_cluster_for_cloud_cmd(
                    'kubernetes', name),
                # Wait for the helper to be UP so its landed context is
                # resolvable.
                smoke_tests_utils.run_cloud_cmd_on_cluster(name, 'true'),
                smoke_tests_utils.resolve_cloud_cmd_k8s_context_cmd(name),
                # The launch must exit non-zero on its own (the
                # mount-failure deadline, ~10 min) — a hang here trips the
                # test timeout instead.
                f's=$(sky launch -y -c {name} '
                f'--infra {smoke_tests_utils.cloud_cmd_landed_k8s_infra(name)} '
                f'{f.name} '
                f'2>&1); ret=$?; echo "$s"; [ $ret -ne 0 ] || exit 1; '
                f'echo "$s" | grep "FailedMount" && '
                f'echo "$s" | grep "MountVolume.SetUp failed"',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
            timeout=25 * 60,
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_pod_failure_while_launch_paused():
    """A pod that fails while its launch is paused must fail the launch.

    A launch pauses once a scheduled pod has been starting for a minute, and
    resumes when the pod fails. The resumed launch must report that failure.
    If it replaces the pod instead, the new pod pauses and fails the same way
    and the launch never ends.
    """
    name = smoke_tests_utils.get_cluster_name()
    task_yaml = 'tests/test_yamls/test_k8s_pod_config_failing_init_container.yaml'
    test = smoke_tests_utils.Test(
        'kubernetes_pod_failure_while_launch_paused',
        [
            # Pin the launch to a single context: the pod fails on every
            # context, so an unpinned launch on a multi-context API server
            # would fail over instead of ending. All three steps are no-ops on
            # a local single-context server.
            smoke_tests_utils.launch_cluster_for_cloud_cmd('kubernetes', name),
            smoke_tests_utils.run_cloud_cmd_on_cluster(name, 'true'),
            smoke_tests_utils.resolve_cloud_cmd_k8s_context_cmd(name),
            # One attempt takes about 3 minutes. 124 is the exit code of
            # `timeout`: the launch was still going.
            f's=$(timeout 600 sky launch -y -c {name} '
            f'--infra {smoke_tests_utils.cloud_cmd_landed_k8s_infra(name)} '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml} 2>&1); ret=$?; '
            f'echo "$s"; echo "launch exit code: $ret"; '
            f'[ $ret -ne 124 ] || {{ echo "FAIL: the launch did not end"; exit 1; }}; '
            f'[ $ret -ne 0 ] || {{ echo "FAIL: the launch succeeded"; exit 1; }}; '
            # The launch paused, so the failure went through the resume path.
            f'echo "$s" | grep "Pods are scheduled and starting" || '
            f'{{ echo "FAIL: the launch never paused"; exit 1; }}',
            # The error names the pod that failed.
            f's=$(sky logs --provision {name} --no-follow 2>&1); echo "$s"; '
            f'echo "$s" | grep -E "Pod .*-head failed|Failed to run init container for pod"',
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


def _remove_image_from_kind_nodes_cmd(image: str) -> str:
    """Best-effort removal of `image` from the current kind cluster's nodes.

    A kind cluster that is reused across test runs keeps the image from the
    previous run. The pod still pulls (SkyPilot sets imagePullPolicy: Always),
    but with every layer cached the pull is only a manifest check that can
    finish in well under a second, between two polls of the provisioner, so
    the 'Pulling' pending reason is never logged. Removing the image first
    makes every run download it, which keeps the pods in 'Pulling' long
    enough to be seen. This is a no-op when the current context is not a
    kind cluster.
    """
    return ('ctx=$(kubectl config current-context 2>/dev/null); '
            'case "$ctx" in kind-*) '
            'for n in $(docker ps --format "{{.Names}}" --filter '
            '"label=io.x-k8s.kind.cluster=${ctx#kind-}" 2>/dev/null); do '
            f'docker exec "$n" crictl rmi docker.io/{image} >/dev/null 2>&1 '
            f'&& echo "Removed cached {image} from node $n"; '
            'done;; esac; true')


@pytest.mark.kubernetes
def test_kubernetes_pod_long_image_pull():
    """Ensure kubelet image pulling events are surfaced in provision logs."""
    name = smoke_tests_utils.get_cluster_name()
    # Use a large image, for example CUDA runtime.
    image = 'nvidia/cuda:13.0.1-runtime-ubuntu24.04'
    test = smoke_tests_utils.Test(
        'kubernetes_pod_long_image_pull',
        [
            _remove_image_from_kind_nodes_cmd(image),
            f'sky launch -y -c {name} --infra kubernetes --num-nodes 3 --image-id docker:{image}',
            f's=$(sky logs --provision {name} --no-follow 2>&1); echo "$s"; echo; '
            f'echo "$s" | grep "is pending: Pulling: Pulling image"'
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_task_clears_image_pull_secrets():
    """A task-level empty imagePullSecrets clears the server-side one.

    The server config sets an imagePullSecrets entry and the task config
    (tests/test_yamls/test_k8s_pod_config_image_pull_secrets.yaml) sets an
    empty list, so both sides of the pod_config merge carry the field. The
    launch used to fail outright in that case.

    The referenced secret does not exist: kubelet warns and falls back to an
    anonymous pull, which is enough for the public test image. If that ever
    turns flaky, create a dummy docker-registry secret instead.
    """
    name = smoke_tests_utils.get_cluster_name()
    task_yaml = 'tests/test_yamls/test_k8s_pod_config_image_pull_secrets.yaml'
    test = smoke_tests_utils.Test(
        'kubernetes_task_clears_image_pull_secrets',
        [
            f'sky launch -y -c {name} --infra kubernetes '
            f'{smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml}',
            f'sky logs {name} 1 --status',
            f'sky logs {name} 1 --no-follow | grep "image_pull_secrets_check: ok"',
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            # The task's empty list must win over the server config, so the
            # pod carries no imagePullSecrets at all.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f"pod=$(kubectl get pods -o custom-columns=NAME:.metadata.name,ANN:.metadata.annotations.skypilot-cluster-name --no-headers | awk -v n=\"{name}\" '$NF==n{{print $1}}' | sed -n 1p) && "
                'echo "pod=$pod" && test -n "$pod" && '
                'secrets=$(kubectl get pod $pod -o jsonpath="{.spec.imagePullSecrets}") && '
                'echo "imagePullSecrets=$secrets" && '
                '! echo "$secrets" | grep -q absent-regcred'),
        ],
        f'sky down -y {name}; '
        f'{smoke_tests_utils.down_cluster_for_cloud_cmd(name)}',
        timeout=25 * 60,
        config_dict={
            'kubernetes': {
                'pod_config': {
                    'spec': {
                        'imagePullSecrets': [{
                            'name': f'{name}-absent-regcred'
                        }]
                    }
                }
            }
        })
    smoke_tests_utils.run_one_test(test)


@pytest.mark.azure
def test_azure_start_stop_two_nodes():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'azure-start-stop-two-nodes',
        [
            f'sky launch --num-nodes=2 -y -c {name} {smoke_tests_utils.LOW_RESOURCE_ARG} examples/azure_start_stop.yaml',
            f'sky exec --num-nodes=2 {name} examples/azure_start_stop.yaml',
            f'sky logs {name} 1 --status',  # Ensure the job succeeded.
            f'sky stop -y {name}',
            f'sky start -y {name} -i 1',
            f'sky exec --num-nodes=2 {name} examples/azure_start_stop.yaml',
            f'sky logs {name} 2 --status',  # Ensure the job succeeded.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[
                    sky.ClusterStatus.INIT, sky.ClusterStatus.STOPPED
                ],
                timeout=235) +
            f'|| {{ ssh {name} "cat ~/.sky/skylet.log"; exit 1; }}'
        ],
        f'sky down -y {name}',
        timeout=30 * 60,  # 30 mins  (it takes around ~23 mins)
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing env for disk tier ----------
@pytest.mark.aws
@pytest.mark.no_seeweb  # Seeweb does not support custom disk tiers
def test_aws_disk_tier():

    def _get_aws_query_command(region: str, instance_id: str, field: str,
                               expected: str):
        return (f'aws ec2 describe-volumes --region {region} '
                f'--filters Name=attachment.instance-id,Values={instance_id} '
                f'--query Volumes[*].{field} | grep {expected} ; ')

    cluster_name = smoke_tests_utils.get_cluster_name()
    for disk_tier in list(resources_utils.DiskTier):
        specs = AWS._get_disk_specs(disk_tier)
        name = cluster_name + '-' + disk_tier.value
        name_on_cloud = common_utils.make_cluster_name_on_cloud(
            name, sky.AWS.max_cluster_name_length())
        region = 'us-east-2'
        test = smoke_tests_utils.Test(
            'aws-disk-tier-' + disk_tier.value,
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd('aws', name),
                f'sky launch -y -c {name} --infra aws/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} '
                f'--disk-tier {disk_tier.value} echo "hello sky"',
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    cmd=
                    (f'id=`aws ec2 describe-instances --region {region} --filters '
                     f'Name=tag:ray-cluster-name,Values={name_on_cloud} --query '
                     f'Reservations[].Instances[].InstanceId --output text`; ' +
                     _get_aws_query_command(region, '$id', 'VolumeType',
                                            specs['disk_tier']) +
                     ('' if specs['disk_tier']
                      == 'standard' else _get_aws_query_command(
                          region, '$id', 'Iops', specs['disk_iops'])) +
                     ('' if specs['disk_tier'] != 'gp3' else
                      _get_aws_query_command(region, '$id', 'Throughput',
                                             specs['disk_throughput'])))),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
            timeout=10 * 60,  # 10 mins  (it takes around ~6 mins)
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Volume tagging degrades instead of failing the launch ----------
# Needs a role that may launch EC2 instances but may not tag EBS volumes -- the
# minimal policy SkyPilot documented before volume tagging existed. Supplied by
# the environment so no account-specific identifier lives in the test.
_NO_VOLUME_TAG_ROLE_ENV = 'SKYPILOT_TEST_NO_VOLUME_TAG_ROLE_ARN'
_NO_VOLUME_TAG_PROFILE = 'sky-no-volume-tags'
_VOLUME_TAG_WARNING = 'Volumes will not be tagged'


def _volume_tags_cmd(region: str, name_on_cloud: str, must_be_tagged: bool,
                     label: str) -> str:
    """Reads the attached volume's tags back from EC2 and asserts on them."""
    if must_be_tagged:
        assertion = (f'if ! echo "$vtags" | grep -q ray-cluster-name; then '
                     f'echo "FAIL[{label}]: volume is not tagged"; exit 1; fi')
    else:
        assertion = (
            f'if echo "$vtags" | grep -q ray-cluster-name; then '
            f'echo "FAIL[{label}]: volume is tagged, but the credentials '
            f'cannot tag volumes"; exit 1; fi')
    return (
        f'id=$(aws ec2 describe-instances --region {region} --filters '
        f'Name=tag:ray-cluster-name,Values={name_on_cloud} '
        f'--query "Reservations[].Instances[].InstanceId" --output text); '
        f'echo "[{label}] instance: $id"; '
        f'if [ -z "$id" ]; then echo "FAIL[{label}]: no instance"; exit 1; fi; '
        # The instance must always be tagged: it is how SkyPilot finds the
        # cluster again, and it proves the launch really used these settings.
        f'itags=$(aws ec2 describe-instances --region {region} '
        f'--instance-ids $id --query "Reservations[].Instances[].Tags[]" '
        f'--output text); echo "[{label}] instance tags: $itags"; '
        f'if ! echo "$itags" | grep -q ray-cluster-name; then '
        f'echo "FAIL[{label}]: instance is not tagged"; exit 1; fi; '
        # Guard against a vacuous pass: the volume query must resolve.
        f'vols=$(aws ec2 describe-volumes --region {region} '
        f'--filters Name=attachment.instance-id,Values=$id '
        f'--query "Volumes[].VolumeId" --output text); '
        f'echo "[{label}] volumes: $vols"; '
        f'if [ -z "$vols" ]; then echo "FAIL[{label}]: no volume attached"; '
        f'exit 1; fi; '
        f'vtags=$(aws ec2 describe-volumes --region {region} '
        f'--filters Name=attachment.instance-id,Values=$id '
        f'--query "Volumes[].Tags[]" --output text); '
        f'echo "[{label}] volume tags: $vtags"; '
        f'{assertion}; echo "PASS[{label}]"')


@pytest.mark.aws
@pytest.mark.no_remote_server  # Restarts the API server to declare a workspace.
@pytest.mark.no_dependency  # Restarts the API server, which needs server dependencies.
def test_aws_volume_tagging_degrades_without_permission():
    """`sky launch` must survive credentials that cannot tag EBS volumes.

    AWS rejects the whole RunInstances call when the caller may not tag one of
    the resource types it names, so this is the difference between a warning
    and every EC2 launch failing.

    Launches twice in the same account: once on the default credentials, once
    through a workspace pinned to an AWS profile that cannot tag volumes. Both
    must come up; only the volume tags and the warning differ.
    """
    role_arn = os.environ.get(_NO_VOLUME_TAG_ROLE_ENV)
    if not role_arn:
        pytest.skip(f'{_NO_VOLUME_TAG_ROLE_ENV} is not set')

    name = smoke_tests_utils.get_cluster_name()
    region = 'us-east-2'
    allowed = f'{name}-ok'
    denied = f'{name}-no'
    enforced = f'{name}-en'
    allowed_on_cloud = common_utils.make_cluster_name_on_cloud(
        allowed, sky.AWS.max_cluster_name_length())
    denied_on_cloud = common_utils.make_cluster_name_on_cloud(
        denied, sky.AWS.max_cluster_name_length())

    # A profile backed by the restricted role. Session credentials are enough:
    # the launch only has to outlive the test.
    write_profile = (
        f'creds=$(aws sts assume-role --role-arn {role_arn} '
        f'--role-session-name sky-volume-tag-smoke '
        f'--query "Credentials.[AccessKeyId,SecretAccessKey,SessionToken]" '
        f'--output text); '
        f'aws configure set --profile {_NO_VOLUME_TAG_PROFILE} '
        f'aws_access_key_id "$(echo "$creds" | cut -f1)"; '
        f'aws configure set --profile {_NO_VOLUME_TAG_PROFILE} '
        f'aws_secret_access_key "$(echo "$creds" | cut -f2)"; '
        f'aws configure set --profile {_NO_VOLUME_TAG_PROFILE} '
        f'aws_session_token "$(echo "$creds" | cut -f3)"; '
        f'aws configure set --profile {_NO_VOLUME_TAG_PROFILE} '
        f'region {region}')

    # `profile` is only settable per workspace, and a workspace has to be
    # declared server-side, so the server is restarted with this config.
    server_config = textwrap.dedent(f"""\
        workspaces:
          default: {{}}
          no-volume-tags:
            aws:
              profile: {_NO_VOLUME_TAG_PROFILE}
    """)
    denied_client_config = 'active_workspace: no-volume-tags\n'
    # Same restricted workspace, but the tags are demanded rather than
    # attempted, so the launch has to fail instead of degrading.
    enforced_client_config = textwrap.dedent("""\
        active_workspace: no-volume-tags
        aws:
          enforce_tags:
            - volume
    """)

    with tempfile.NamedTemporaryFile('w', suffix='.yaml',
                                     delete=False) as server_f, \
         tempfile.NamedTemporaryFile('w', suffix='.yaml',
                                     delete=False) as denied_f, \
         tempfile.NamedTemporaryFile('w', suffix='.yaml',
                                     delete=False) as enforced_f:
        server_f.write(server_config)
        denied_f.write(denied_client_config)
        enforced_f.write(enforced_client_config)
        server_f.flush()
        denied_f.flush()
        enforced_f.flush()

        launch = (f'--infra aws/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} '
                  f'echo hi')
        test = smoke_tests_utils.Test(
            'aws_volume_tagging_degrades_without_permission',
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd('aws', name),
                write_profile,
                f'export {skypilot_config.ENV_VAR_GLOBAL_CONFIG}='
                f'{server_f.name} && {smoke_tests_utils.SKY_API_RESTART}',

                # 1. Default credentials: no warning, volumes tagged.
                f'sky launch -y -c {allowed} {launch} '
                f'> {allowed}.log 2>&1; cat {allowed}.log',
                f'! grep -q "{_VOLUME_TAG_WARNING}" {allowed}.log',
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    cmd=_volume_tags_cmd(region,
                                         allowed_on_cloud,
                                         must_be_tagged=True,
                                         label='default-creds')),

                # 2. A role that cannot tag volumes: warning, launch succeeds,
                #    volumes untagged.
                smoke_tests_utils.with_config(
                    f'sky launch -y -c {denied} {launch} '
                    f'> {denied}.log 2>&1; cat {denied}.log', denied_f.name),
                f'grep -q "{_VOLUME_TAG_WARNING}" {denied}.log',
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    cmd=_volume_tags_cmd(region,
                                         denied_on_cloud,
                                         must_be_tagged=False,
                                         label='restricted-creds')),

                # 3. Same role, but `aws.enforce_tags: [volume]`: the launch
                #    must fail rather than quietly produce untagged volumes,
                #    and say why.
                smoke_tests_utils.with_config(
                    f'! sky launch -y -c {enforced} {launch} '
                    f'> {enforced}.log 2>&1; cat {enforced}.log',
                    enforced_f.name),
                # The cause must reach the failure summary the user reads,
                # not just a log line: the headline is the generic "relax the
                # task's resource requirements", which cannot be acted on.
                f'grep -q "Reason: Volume tagging is required" {enforced}.log',
                f'grep -q "ec2:CreateTags" {enforced}.log',
                # Nothing may be left behind by a refused launch.
                f'! sky status 2>/dev/null | grep -q "{enforced}"',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {allowed}',
                # Torn down through the same workspace it was created in.
                # The restricted profile is a different AWS identity, and
                # SkyPilot refuses to operate on a cluster owned by another
                # one -- tearing this down on the default credentials fails
                # with ClusterOwnerIdentityMismatchError and leaks the VM.
                smoke_tests_utils.with_config(f'sky down -y {denied}',
                                              denied_f.name),
                # Should be a no-op -- the enforced launch is refused before
                # anything is created -- but never leave that to chance.
                smoke_tests_utils.with_config(f'sky down -y {enforced} || true',
                                              enforced_f.name),
                smoke_tests_utils.down_cluster_for_cloud_cmd(name),
                smoke_tests_utils.SKY_API_RESTART),
            timeout=30 * 60,
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.gcp
@pytest.mark.parametrize('instance_types',
                         [['n2-standard-2', 'n2-standard-64']])
def test_gcp_disk_tier(instance_types: List[str]):
    instance_type_low, instance_type_high = instance_types
    for disk_tier in list(resources_utils.DiskTier):
        # GCP._get_disk_type returns pd-extreme only for instance types with >= 64
        # CPUs. We must ensure the launched instance type matches what we pass to
        # GCP._get_disk_type.
        if disk_tier == resources_utils.DiskTier.BEST:
            instance_type = instance_type_high
        else:
            instance_type = instance_type_low

        disk_types = [GCP._get_disk_type(instance_type, disk_tier)]
        name = smoke_tests_utils.get_cluster_name() + '-' + disk_tier.value
        name_on_cloud = common_utils.make_cluster_name_on_cloud(
            name, sky.GCP.max_cluster_name_length())
        region = 'us-central1'
        instance_type_options = [f'--instance-type {instance_type}']
        if disk_tier == resources_utils.DiskTier.BEST:
            # Ultra disk tier requires n2 instance types to have more than 64 CPUs.
            # If using default instance type, it will only enable the high disk tier.
            # Test both scenarios: n2-standard-2 maps to HIGH, n2-standard-64 maps to ULTRA
            disk_types = [
                GCP._get_disk_type(instance_type_low,
                                   resources_utils.DiskTier.HIGH),
                GCP._get_disk_type(instance_type,
                                   resources_utils.DiskTier.ULTRA),
            ]
            instance_type_options = [
                f'--instance-type {instance_type_low}',
                f'--instance-type {instance_type}'
            ]
        for disk_type, instance_type_option in zip(disk_types,
                                                   instance_type_options):
            test = smoke_tests_utils.Test(
                'gcp-disk-tier-' + disk_tier.value,
                [
                    smoke_tests_utils.launch_cluster_for_cloud_cmd('gcp', name),
                    f'sky launch -y -c {name} --infra gcp/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} '
                    f'--disk-tier {disk_tier.value} {instance_type_option} ',
                    smoke_tests_utils.run_cloud_cmd_on_cluster(
                        name,
                        cmd=(f'name=`gcloud compute instances list --filter='
                             f'"labels.ray-cluster-name:{name_on_cloud}" '
                             '--format="value(name)"`; '
                             f'gcloud compute disks list --filter="name=$name" '
                             f'--format="value(type)" | grep {disk_type}'))
                ],
                smoke_tests_utils.chain_teardown(
                    f'sky down -y {name}',
                    smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
                timeout=6 * 60,  # 6 mins  (it takes around ~3 mins)
            )
            smoke_tests_utils.run_one_test(test)


@pytest.mark.azure
def test_azure_disk_tier():
    for disk_tier in list(resources_utils.DiskTier):
        if disk_tier == resources_utils.DiskTier.HIGH or disk_tier == resources_utils.DiskTier.ULTRA:
            # Azure does not support high and ultra disk tier.
            continue
        type = Azure._get_disk_type(disk_tier)
        name = smoke_tests_utils.get_cluster_name() + '-' + disk_tier.value
        name_on_cloud = common_utils.make_cluster_name_on_cloud(
            name, sky.Azure.max_cluster_name_length())
        region = 'eastus2'
        test = smoke_tests_utils.Test(
            'azure-disk-tier-' + disk_tier.value,
            [
                f'sky launch -y -c {name} --infra azure/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} '
                f'--disk-tier {disk_tier.value} echo "hello sky"',
                f'az resource list --tag ray-cluster-name={name_on_cloud} --query '
                f'"[?type==\'Microsoft.Compute/disks\'].sku.name" '
                f'--output tsv | grep {type}'
            ],
            f'sky down -y {name}',
            timeout=20 * 60,  # 20 mins  (it takes around ~12 mins)
        )
        smoke_tests_utils.run_one_test(test)


@pytest.mark.azure
def test_azure_best_tier_failover():
    type = Azure._get_disk_type(resources_utils.DiskTier.LOW)
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Azure.max_cluster_name_length())
    region = 'eastus2'
    test = smoke_tests_utils.Test(
        'azure-best-tier-failover',
        [
            f'sky launch -y -c {name} --infra azure/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} '
            f'--disk-tier best --instance-type Standard_D8_v5 echo "hello sky"',
            f'az resource list --tag ray-cluster-name={name_on_cloud} --query '
            f'"[?type==\'Microsoft.Compute/disks\'].sku.name" '
            f'--output tsv | grep {type}',
        ],
        f'sky down -y {name}',
        timeout=20 * 60,  # 20 mins  (it takes around ~12 mins)
    )
    smoke_tests_utils.run_one_test(test)


# ------ Testing Zero Quota Failover ------
@pytest.mark.aws
def test_aws_zero_quota_failover():

    name = smoke_tests_utils.get_cluster_name()
    region = smoke_tests_utils.get_aws_region_for_quota_failover()

    if not region:
        pytest.xfail(
            'Unable to test zero quota failover optimization — quotas '
            'for EC2 P4d (A100) instances were found on all AWS regions. Is '
            'this expected for your account?')
        return

    test = smoke_tests_utils.Test(
        'aws-zero-quota-failover',
        [
            f'sky launch -y -c {name} --infra aws/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus A100:8 --use-spot | grep "Found no quota"',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.gcp
def test_gcp_zero_quota_failover():

    name = smoke_tests_utils.get_cluster_name()
    region = smoke_tests_utils.get_gcp_region_for_quota_failover()

    if not region:
        pytest.xfail(
            'Unable to test zero quota failover optimization — quotas '
            'for A100-80GB GPUs were found on all GCP regions. Is this '
            'expected for your account?')
        return

    test = smoke_tests_utils.Test(
        'gcp-zero-quota-failover',
        [
            f'sky launch -y -c {name} --infra gcp/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} --gpus A100-80GB:1 --use-spot | grep "Found no quota"',
        ],
        f'sky down -y {name}',
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.no_hyperbolic  # Hyperbolic doesn't support host controller and auto-stop
def test_long_setup_run_script(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    with tempfile.NamedTemporaryFile('w', prefix='sky_app_',
                                     suffix='.yaml') as f:
        debug_command = (
            f'sky exec {name} "source ~/skypilot-runtime/bin/activate; '
            f'ray status --verbose; ray list tasks --detail; '
            f'find /home/sky/sky_logs -name "*.log" -type f -exec tail -f '
            f'{{}} +"')
        f.write(
            textwrap.dedent(""" \
            setup: |
              echo "start long setup"
            """))
        for i in range(1024 * 200):
            f.write(f'  echo {i}\n')
        f.write('  echo "end long setup"\n')
        f.write(
            textwrap.dedent(""" \
            run: |
              echo "run"
        """))
        for i in range(1024 * 200):
            f.write(f'  echo {i}\n')
        f.write('  echo "end run"\n')
        f.flush()

        test = smoke_tests_utils.Test(
            'long-setup-run-script',
            [
                f'sky launch -y -c {name} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name}',
                f'sky exec {name} "echo hello"',
                f'sky exec {name} {f.name}',
                f'sky logs {name} --status 1',
                f'sky logs {name} --status 2',
                f'sky logs {name} --status 3',
                f'sky down {name} -y',
                f'sky jobs launch -y -n {name} --cloud {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} {f.name}',
                f'sky jobs queue | grep {name} | grep SUCCEEDED',
            ],
            debug_command +
            f'; sky down -y {name}; sky jobs cancel -n {name} -y',
        )
        smoke_tests_utils.run_one_test(test)


# ---------- Test GCP network tier ----------
@pytest.mark.gcp
def test_gcp_network_tier():
    """Test GCP network tier functionality for standard tier."""
    network_tier = resources_utils.NetworkTier.STANDARD
    # Use n2-standard-4 instance type for testing
    instance_type = 'n2-standard-4'
    name = smoke_tests_utils.get_cluster_name() + '-' + network_tier.value
    region = 'us-central1'

    # For standard tier, verify basic network functionality
    verification_commands = [
        smoke_tests_utils.run_cloud_cmd_on_cluster(
            name, cmd='echo "Standard network tier verification"')
    ]

    test_commands = [
        smoke_tests_utils.launch_cluster_for_cloud_cmd('gcp', name),
        f'sky launch -y -c {name} --infra gcp/{region} {smoke_tests_utils.LOW_RESOURCE_ARG} '
        f'--network-tier {network_tier.value} --instance-type {instance_type} '
        f'echo "Testing network tier {network_tier.value}"',
    ] + verification_commands

    test = smoke_tests_utils.Test(
        f'gcp-network-tier-{network_tier.value}',
        test_commands,
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        timeout=10 * 60,  # 10 mins
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.gcp
def test_gcp_network_tier_with_gpu():
    """Test GCP network_tier=best with GPU to verify GPU Direct functionality."""
    name = smoke_tests_utils.get_cluster_name() + '-gpu-best'
    cmd = 'echo "LD_LIBRARY_PATH check for GPU workloads:" && echo $LD_LIBRARY_PATH && echo $LD_LIBRARY_PATH | grep -q "/usr/local/nvidia/lib64:/usr/local/tcpx/lib64" && echo "LD_LIBRARY_PATH contains required paths" || exit 1'
    test = smoke_tests_utils.Test(
        'gcp-network-tier-best-gpu',
        [
            smoke_tests_utils.launch_cluster_for_cloud_cmd('gcp', name),
            f'sky launch -y -c {name} --cloud gcp '
            f'--gpus H100:8 --network-tier best '
            f'--region asia-southeast1 '
            f'echo "Testing network tier best with GPU"',
            # Check if LD_LIBRARY_PATH contains the required NCCL and TCPX paths for GPU workloads
            f'sky exec {name} {shlex.quote(cmd)} && sky logs {name} --status'
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        timeout=35 * 60,  # 35 mins for GPU provisioning
    )
    smoke_tests_utils.run_one_test(test)


def test_remote_server_api_login():
    if not smoke_tests_utils.is_remote_server_test():
        pytest.skip('This test is only for remote server')

    endpoint = smoke_tests_utils.get_api_server_url()
    # Smoke tests run with SKYPILOT_GLOBAL_CONFIG pointing at a temp config, and
    # login writes the config file that is in effect, so assert on the path the
    # login process resolves rather than the default one.
    # $HOME rather than ~, since a tilde arriving from a parameter expansion is
    # not expanded again by the shell.
    config_path = (f'${{{skypilot_config.ENV_VAR_GLOBAL_CONFIG}:-'
                   '$HOME/.sky/config.yaml}')
    backup_path = f'{config_path}.backup_for_test_remote_server_api_login'

    test = smoke_tests_utils.Test(
        'remote-server-api-login',
        [
            # Backup existing config file if it exists
            f'if [ -f {config_path} ]; then cp {config_path} {backup_path}; fi',
            # Run sky api login
            f'unset {constants.SKY_API_SERVER_URL_ENV_VAR} && sky api login -e {endpoint}',
            # Echo the config file content to see what was written
            f'echo "Config file content after sky api login:" && cat {config_path}',
            # Verify the config file is updated with the endpoint
            f'grep -q "endpoint: {endpoint.rstrip("/")}" {config_path}',
            # Verify the api_server section exists
            f'grep -q "api_server:" {config_path}',
        ],
        # Restore original config file if backup exists
        f'if [ -f {backup_path} ]; then mv {backup_path} {config_path}; fi',
    )

    with pytest.MonkeyPatch().context() as m:
        m.setattr(docker_utils, 'get_api_server_endpoint_inside_docker',
                  lambda: 'http://255.255.255.255:41540')
        # Mock the environment config to return a non-existing endpoint.
        # The sky api login command should not read from environment config
        # when an explicit endpoint is provided as an argument.
        smoke_tests_utils.run_one_test(test, check_sky_status=False)


# ---------- Testing Autostopping ----------
@pytest.mark.no_fluidstack  # FluidStack does not support stopping in SkyPilot implementation
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_kubernetes  # Kubernetes does not autostop yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support autostop
@pytest.mark.no_slurm  # Slurm does not support autostop yet
def test_autostop_with_unhealthy_ray_cluster(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    # See test_autostop_wait_for_jobs() for explanation of autostop_timeout.
    autostop_timeout = 600 if generic_cloud == 'azure' else 250
    test = smoke_tests_utils.Test(
        'autostop_with_unhealthy_ray_cluster',
        [
            f'sky launch -y -d -c {name} --num-nodes 2 --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            f'sky autostop -y {name} -i 5',
            # Ensure autostop is set.
            f'sky status | grep {name} | grep "5m"',
            # Ensure the job succeeded.
            f'sky logs {name} 1 --status',
            # Stop the ray cluster, but leave the node running.
            # TODO(kevin): Find a better way to replicate the issue
            f'ssh {name} "skypilot-runtime/bin/ray stop"',
            # Ensure the cluster is not terminated early, and is in INIT,
            # because the ray cluster is stopped.
            'sleep 240',
            f's=$(sky status {name} --refresh); echo "$s"; echo; echo; echo "$s"  | grep {name} | grep INIT',
            # Ensure the cluster is STOPPED.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=autostop_timeout),
        ],
        f'sky down -y {name}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing Autodowning ----------
@pytest.mark.no_fluidstack  # FluidStack does not support stopping in SkyPilot implementation
@pytest.mark.no_vast  # Vast does not support num_nodes > 1 yet
@pytest.mark.no_hyperbolic  # Hyperbolic does not support num_nodes > 1 yet
@pytest.mark.no_shadeform  # Shadeform does not support num_nodes > 1 yet
@pytest.mark.no_seeweb  # Seeweb does not support autostop
@pytest.mark.no_remote_identity_none  # Autodown.
def test_autodown(generic_cloud: str):
    name = smoke_tests_utils.get_cluster_name()
    num_nodes = 2
    # Azure takes ~ 13m30s (810s) to autodown a VM, so here we use 900 to ensure
    # the VM is terminated.
    if generic_cloud == 'azure':
        autodown_timeout = 900
        total_timeout_minutes = 90
    elif generic_cloud == 'kubernetes':
        autodown_timeout = 300
        total_timeout_minutes = 30
    else:
        autodown_timeout = 240
        total_timeout_minutes = 20
    check_autostop_set = f's=$(sky status) && echo "$s" && echo "==check autostop set==" && echo "$s" | grep {name} | grep "1m (down)"'
    test = smoke_tests_utils.Test(
        'autodown',
        [
            f'sky launch -y -d -c {name} --num-nodes {num_nodes} --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            f'sky autostop -y {name} --down -i 1',
            check_autostop_set,
            # Ensure the cluster is not terminated early.
            'sleep 40',
            f's=$(sky status {name} --refresh); echo "$s"; echo; echo; echo "$s"  | grep {name} | grep UP',
            # Ensure the cluster is terminated.
            f'sleep {autodown_timeout}',
            f's=$(SKYPILOT_DEBUG=0 sky status {name} --refresh) && echo "$s" && {{ echo "$s" | grep {name} | grep "Autodowned cluster\|Cluster \'{name}\' not found"; }} || {{ echo "$s" | grep {name} && exit 1 || exit 0; }}',
            # Fails here with: E 11-25 21:23:59 sdk.py:389] RuntimeError: Failed to run setup commands on an instance. (exit code 1). Error: ===== stdout =====
            # E 11-25 21:23:59 sdk.py:389] srun: error: Slurm job 665 has expired
            f'sky launch -y -d -c {name} --infra {generic_cloud} --num-nodes {num_nodes} --down {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            f'sky status | grep {name} | grep UP',  # Ensure the cluster is UP.
            f'sky exec {name} --infra {generic_cloud} tests/test_yamls/minimal.yaml',
            check_autostop_set,
            f'sleep {autodown_timeout}',
            # Ensure the cluster is terminated.
            f's=$(SKYPILOT_DEBUG=0 sky status {name} --refresh) && echo "$s" && {{ echo "$s" | grep {name} | grep "Autodowned cluster\|Cluster \'{name}\' not found"; }} || {{ echo "$s" | grep {name} && exit 1 || exit 0; }}',
            f'sky launch -y -d -c {name} --infra {generic_cloud} --num-nodes {num_nodes} --down {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/minimal.yaml',
            f'sky autostop -y {name} --cancel',
            f'sleep {autodown_timeout}',
            # Ensure the cluster is still UP.
            f's=$(SKYPILOT_DEBUG=0 sky status {name} --refresh) && echo "$s" && echo "$s" | grep {name} | grep UP',
        ],
        f'sky down -y {name}',
        timeout=total_timeout_minutes * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.scp
def test_scp_autodown():
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'SCP_autodown',
        [
            f'sky launch -y -d -c {name} {smoke_tests_utils.SCP_TYPE} tests/test_yamls/minimal.yaml',
            f'sky autostop -y {name} --down -i 1',
            # Ensure autostop is set.
            f'sky status | grep {name} | grep "1m (down)"',
            # Ensure the cluster is not terminated early.
            'sleep 45',
            f'sky status --refresh | grep {name} | grep UP',
            # Ensure the cluster is terminated.
            'sleep 200',
            f's=$(SKYPILOT_DEBUG=0 sky status --refresh) && printf "$s" && {{ echo "$s" | grep {name} | grep "Autodowned cluster\|terminated on the cloud"; }} || {{ echo "$s" | grep {name} && exit 1 || exit 0; }}',
            f'sky launch -y -d -c {name} {smoke_tests_utils.SCP_TYPE} --down tests/test_yamls/minimal.yaml',
            f'sky status | grep {name} | grep UP',  # Ensure the cluster is UP.
            f'sky exec {name} {smoke_tests_utils.SCP_TYPE} tests/test_yamls/minimal.yaml',
            f'sky status | grep {name} | grep "1m (down)"',
            'sleep 200',
            # Ensure the cluster is terminated.
            f's=$(SKYPILOT_DEBUG=0 sky status --refresh) && printf "$s" && {{ echo "$s" | grep {name} | grep "Autodowned cluster\|terminated on the cloud"; }} || {{ echo "$s" | grep {name} && exit 1 || exit 0; }}',
            f'sky launch -y -d -c {name} {smoke_tests_utils.SCP_TYPE} --down tests/test_yamls/minimal.yaml',
            f'sky autostop -y {name} --cancel',
            'sleep 200',
            # Ensure the cluster is still UP.
            f's=$(SKYPILOT_DEBUG=0 sky status --refresh) && printf "$s" && echo "$s" | grep {name} | grep UP',
        ],
        f'sky down -y {name}',
        timeout=25 * 60,
    )
    smoke_tests_utils.run_one_test(test)


def _get_k8s_service_cleanup_check_cmd(name: str, name_on_cloud: str) -> str:
    """Returns the command to check that Kubernetes services are cleaned up."""
    return smoke_tests_utils.run_cloud_cmd_on_cluster(
        name,
        f'services=$(kubectl get svc -l skypilot-cluster-name={name_on_cloud} -o name || true); '
        'echo "Services: [$services]"; '
        'if [ -n "$services" ]; then echo "ERROR: services still exist"; exit 1; '
        'else echo "OK: services cleaned up"; fi')


# ---------- Testing Recovery on Kubernetes ----------
@pytest.mark.kubernetes
def test_kubernetes_recovery():
    """Test Kubernetes recovery."""
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    head = f'{name_on_cloud}-head'
    worker2 = f'{name_on_cloud}-worker2'
    worker3 = f'{name_on_cloud}-worker3'
    service_cleanup_check = _get_k8s_service_cleanup_check_cmd(
        name, name_on_cloud)
    test = smoke_tests_utils.Test(
        'kubernetes_pod_recovery',
        [
            # Launch the cluster under test first; it may land on any context.
            f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ --num-nodes 4 \'set -e;ps aux | grep -v "grep " | grep "ray/raylet/raylet"\'',
            # Resolve its context and pin the cloud-cmd cluster to the same
            # context so the cloud-cmd pod's in-cluster kubectl can see it.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            f'sky logs {name} --status 1',

            # Check launching again
            f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ --num-nodes 4 \'set -e;ps aux | grep -v "grep " | grep "ray/raylet/raylet"\'',
            f'sky logs {name} --status 2',

            # Delete head, worker-2 and worker-3
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl get pod -l ray-cluster-name={name_on_cloud} && kubectl delete pod --wait=false {head} {worker2} {worker3}'
            ),
            # Check launching again
            f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ --num-nodes 4 \'set -e;ps aux | grep -v "grep " | grep "ray/raylet/raylet"\'',
            f'sky logs {name} --status 1',

            # Check launching again
            f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ --num-nodes 4 \'set -e;ps aux | grep -v "grep " | grep "ray/raylet/raylet"\'',
            f'sky logs {name} --status 2',

            # Delete all Pods
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl get pod -l ray-cluster-name={name_on_cloud} && kubectl delete pod --wait=false -l ray-cluster-name={name_on_cloud}'
            ),
            # Check status
            f'sky status -r {name} --no-show-pools --no-show-services --no-show-managed-jobs',
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}', service_cleanup_check,
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        timeout=30 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_stale_pod_cleanup():
    """Test that sky start cleans up Failed pods before re-creating them.

    When a pod OOMKills, it enters the Failed phase but remains in the K8s
    API server. A subsequent sky start must delete the stale pod before
    creating a new one, otherwise it hits a 409 AlreadyExists error.

    Regression test for #9627.
    """
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    head_pod = f'{name_on_cloud}-head'
    test = smoke_tests_utils.Test(
        'kubernetes_stale_pod_cleanup',
        [
            # Launch a cluster with memory limits (2GB is enough to boot
            # but tight enough to OOM on a large allocation). It may land on
            # any context.
            f'sky launch -y -c {name} --infra kubernetes --cpus 1 --memory 2 '
            f'--config kubernetes.set_pod_resource_limits=true',
            # Pin the cloud-cmd helper to the context the target landed on so
            # its in-cluster kubectl can see the target's pod.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            # OOM the pod by writing 4GB to tmpfs, exceeding the 2GB limit.
            f'sky exec {name} -- dd if=/dev/zero of=/dev/shm/oom bs=1M count=4096 || true',
            # Wait for the pod to enter Failed phase.
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name, f'for i in $(seq 1 30); do '
                f'phase=$(kubectl get pod {head_pod} '
                f'-o jsonpath=\'{{.status.phase}}\'); '
                f'echo "attempt $i: phase=$phase"; '
                f'if [ "$phase" = "Failed" ]; then break; fi; '
                f'sleep 2; done && '
                f'test "$phase" = "Failed"'),
            # Refresh state and assert INIT before restart.
            f'sky status {name} -r | grep INIT',
            # sky start should clean up the Failed pod and succeed.
            f'sky start -y {name}',
        ],
        f'sky down -y {name}; '
        f'{smoke_tests_utils.down_cluster_for_cloud_cmd(name)}',
        timeout=15 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_sigterm_keepalive():
    """Test that worker pods survive SIGTERM (node drain) via keep-alive fix."""
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    worker1 = f'{name_on_cloud}-worker1'
    verify_two_pods_running = (
        f'count=$(kubectl get pod -l ray-cluster-name={name_on_cloud} '
        '--no-headers 2>/dev/null | grep -c Running || echo 0); '
        'if [ "$count" -ne 2 ]; then echo "Expected 2 Running pods, got $count"; exit 1; fi; '
        'echo "Both pods Running"')
    verify_worker_running = (
        f'status=$(kubectl get pod {worker1} -o jsonpath="{{.status.phase}}"); '
        'echo "Worker pod status: $status"; '
        'if [ "$status" != "Running" ]; then echo "ERROR: expected Running, got $status"; exit 1; fi'
    )
    test = smoke_tests_utils.Test(
        'kubernetes_sigterm_keepalive',
        [
            # Launch the cluster under test first; it may land on any context.
            (f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ '
             f'--num-nodes 2 -- "echo ready"'),
            f'sky logs {name} --status 1',
            # Pin the cloud-cmd helper to the context the target landed on so
            # its in-cluster kubectl can see the target's resources.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                verify_two_pods_running,
            ),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl exec {worker1} -- kill -TERM -1',
            ),
            'sleep 5',
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                verify_worker_running,
            ),
            f'sky down -y {name}',
        ],
        f'sky down -y {name}; {smoke_tests_utils.down_cluster_for_cloud_cmd(name)}',
        timeout=15 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_service_cleanup_on_down():
    """Test that Kubernetes services are cleaned up when running sky down
    after pods have been externally deleted."""
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    service_cleanup_check = _get_k8s_service_cleanup_check_cmd(
        name, name_on_cloud)
    test = smoke_tests_utils.Test(
        'kubernetes_service_cleanup_on_down',
        [
            # Launch the cluster under test first; it may land on any context.
            f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ --num-nodes 2 echo hello',
            # Resolve its context and pin the cloud-cmd cluster to the same
            # context so the cloud-cmd pod's in-cluster kubectl can see it.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            # Verify services exist
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'services=$(kubectl get svc -l skypilot-cluster-name={name_on_cloud} -o name); '
                'echo "Services before deletion: [$services]"; '
                'if [ -z "$services" ]; then echo "ERROR: no services found"; exit 1; fi'
            ),
            # Delete all pods externally (simulating external deletion)
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl delete pod -l ray-cluster-name={name_on_cloud} --wait'
            ),
            # Run sky down - this should clean up services even though pods are gone
            f'sky down -y {name}',
            # Verify services are cleaned up
            service_cleanup_check,
        ],
        f'{smoke_tests_utils.down_cluster_for_cloud_cmd(name)}',
        timeout=15 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_service_cleanup_on_status_refresh():
    """Test that Kubernetes services are cleaned up by the status refresh
    daemon after pods have been externally deleted."""
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    service_cleanup_check = _get_k8s_service_cleanup_check_cmd(
        name, name_on_cloud)
    test = smoke_tests_utils.Test(
        'kubernetes_service_cleanup_on_status_refresh',
        [
            # Launch the cluster under test first; it may land on any context.
            f'sky launch -y -c {name} --infra kubernetes --cpus 0.1+ --num-nodes 2 echo hello',
            # Resolve its context and pin the cloud-cmd cluster to the same
            # context so the cloud-cmd pod's in-cluster kubectl can see it.
            smoke_tests_utils.resolve_k8s_context_cmd(name),
            smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
            # Verify services exist
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'services=$(kubectl get svc -l skypilot-cluster-name={name_on_cloud} -o name); '
                'echo "Services before deletion: [$services]"; '
                'if [ -z "$services" ]; then echo "ERROR: no services found"; exit 1; fi'
            ),
            # Delete all pods externally (simulating external deletion)
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'kubectl delete pod -l ray-cluster-name={name_on_cloud} --wait'
            ),
            # Wait for status refresh to detect termination and clean up
            # The status refresh daemon runs periodically and should detect
            # that all pods are gone, triggering post_teardown_cleanup
            f'sleep 90',
            # Verify cluster is removed from sky status
            f'sky status {name} --no-show-pools --no-show-services --no-show-managed-jobs 2>&1 | grep -q "not found"',
            # Verify services are cleaned up
            service_cleanup_check,
        ],
        f'sky down -y {name} || true; {smoke_tests_utils.down_cluster_for_cloud_cmd(name)}',
        timeout=20 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing Kubernetes pod_config ----------
@pytest.mark.kubernetes
def test_kubernetes_pod_config_pvc():
    """Test Kubernetes pod_config with PVC volume mounts."""
    name = smoke_tests_utils.get_cluster_name()
    pvc_name = f'{name}-pvc'

    template_str = pathlib.Path(
        'tests/test_yamls/test_k8s_pod_config_pvc.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    task_yaml_content = template.render(pvc_name=pvc_name)

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as f:
        f.write(task_yaml_content)
        f.flush()
        task_yaml_path = f.name

        test = smoke_tests_utils.Test(
            'kubernetes_pod_config_pvc',
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd(
                    'kubernetes', name),
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name, f'kubectl create -f - <<EOF\n'
                    f'apiVersion: v1\n'
                    f'kind: PersistentVolumeClaim\n'
                    f'metadata:\n'
                    f'  name: {pvc_name}\n'
                    f'spec:\n'
                    f'  accessModes:\n'
                    f'    - ReadWriteOnce\n'
                    f'  resources:\n'
                    f'    requests:\n'
                    f'      storage: 1Gi\n'
                    f'EOF'),
                # Verify PVC was created
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name, f'kubectl get pvc {pvc_name} -oyaml'),
                f'sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml_path}',
                # Write to the volume
                f'sky exec {name} --infra kubernetes "ls -la /mnt/test-data/ && echo \'Hello\' > /mnt/test-data/hello.txt"',
                # Down and launch again
                f'sky down -y {name}',
                f'sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml_path}',
                # Read the volume from the new pod
                f'sky exec {name} --infra kubernetes "ls -la /mnt/test-data/ && cat /mnt/test-data/hello.txt"',
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    f'kubectl delete pvc {pvc_name} --ignore-not-found=true --wait=false || true'
                ),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
            timeout=10 * 60,
        )
        smoke_tests_utils.run_one_test(test)
        os.unlink(task_yaml_path)


# ---------- Testing Launching with Pending Pods on Kubernetes ----------
@pytest.mark.kubernetes
def test_launching_with_pending_pods():
    """Test Kubernetes launching with pending pods."""
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())
    head = f'{name_on_cloud}-head'
    test = smoke_tests_utils.Test(
        'kubernetes_pod_pending',
        [
            smoke_tests_utils.launch_cluster_for_cloud_cmd('kubernetes', name),
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name, f'kubectl create -f - <<EOF\n'
                f'apiVersion: v1\n'
                f'kind: Pod\n'
                f'metadata:\n'
                f'  name: {head}\n'
                f'  labels:\n'
                f'    parent: skypilot\n'
                f'    ray-node-type: head\n'
                f'    skypilot-head-node: "1"\n'
                f'    ray-cluster-name: {name_on_cloud}\n'
                f'    skypilot-cluster-name: {name_on_cloud}\n'
                f'spec:\n'
                f'  containers:\n'
                f'  - command:\n'
                f'    - /bin/sh\n'
                f'    - -c\n'
                f'    - sleep 365d\n'
                f'    image: us-docker.pkg.dev/sky-dev-465/skypilotk8s/skypilot:latest\n'
                f'    imagePullPolicy: IfNotPresent\n'
                f'    name: skypilot\n'
                f'  nodeSelector:\n'
                f'    test: test\n'
                f'EOF'),
            # Check Pod pending
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name, f'kubectl get pod {head} | grep "Pending"'),
            # The pending head pod above was created via the cloud-cmd helper,
            # i.e. on the helper's kubectl context. On a multi-context API
            # server the launch below could otherwise land on a *different*
            # context and never contend with that pod (it would then succeed
            # instead of timing out, failing this test). Pin the launch to the
            # helper's context so the two are co-located; on a local
            # single-context server this is a no-op (`--infra kubernetes`).
            smoke_tests_utils.resolve_cloud_cmd_k8s_context_cmd(name),
            # Pin provision_timeout: this test asserts on the *provisioning*
            # timeout path, but the effective default depends on the target
            # context's config. If a Kueue local queue is configured for that
            # context (`kueue.local_queue_name` / `quota.queue`),
            # Kubernetes._calculate_provision_timeout() returns 24 hours, and
            # the launch would wait on the pending pod far past this test's
            # per-command timeout instead of emitting the expected message.
            # 10s is what that same helper computes for a single node when no
            # queue is configured, i.e. this restores the timeout the test was
            # written against. The override lands at the cloud level, which
            # applies as long as the context does not set provision_timeout of
            # its own.
            f's=$(SKYPILOT_DEBUG=1 sky launch -y -c {name} --infra {smoke_tests_utils.cloud_cmd_landed_k8s_infra(name)} --config kubernetes.provision_timeout=10 --cpus 0.1+ \'echo hi\'); echo "$s"; echo; echo; echo "$s" | grep "Timed out while waiting for nodes to start"',
            # Check Pods have been deleted
            smoke_tests_utils.run_cloud_cmd_on_cluster(
                name,
                f'pod=$(kubectl get pod -l ray-cluster-name={name_on_cloud} | grep {head}); if [ -n "$pod" ]; then exit 1; fi'
            ),
        ],
        smoke_tests_utils.chain_teardown(
            f'sky down -y {name}',
            smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
        timeout=10 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_pod_config_change_detection():
    """Test that pod_config changes are detected and warning is shown."""
    name = smoke_tests_utils.get_cluster_name()

    template_str_1 = pathlib.Path(
        'tests/test_yamls/test_k8s_pod_config_env1.yaml.j2').read_text()
    template_1 = jinja2.Template(template_str_1)
    task_yaml_1_content = template_1.render()

    template_str_2 = pathlib.Path(
        'tests/test_yamls/test_k8s_pod_config_env2.yaml.j2').read_text()
    template_2 = jinja2.Template(template_str_2)
    task_yaml_2_content = template_2.render()

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w', delete=False) as f1, \
         tempfile.NamedTemporaryFile(suffix='.yaml', mode='w', delete=False) as f2:

        f1.write(task_yaml_1_content)
        f1.flush()
        task_yaml_1_path = f1.name

        f2.write(task_yaml_2_content)
        f2.flush()
        task_yaml_2_path = f2.name

        test = smoke_tests_utils.Test(
            'kubernetes_pod_config_change_detection',
            [
                smoke_tests_utils.launch_cluster_for_cloud_cmd(
                    'kubernetes', name),
                # Launch task with original pod_config
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml_1_path}); echo "$s"; echo; echo; echo "$s" | grep "TEST_VAR_1 = 1"',
                # Launch task with modified pod_config - should show warning
                # Verify the job succeeds despite the warning and check that environment variables are not updated
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml_2_path} 2>&1); echo "$s"; echo; echo; echo "$s" | grep "Task requires different pod config" && '
                f'echo "$s" | grep "TEST_VAR_1 = 1" && '
                f'echo "$s" | grep "TEST_VAR_2 ="',
                # Down and launch again to get the new pod_config
                f'sky down -y {name}',
                f's=$(SKYPILOT_DEBUG=0 sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml_2_path}); echo "$s"; echo; echo; echo "$s" | grep "TEST_VAR_1 = 2" && '
                f'echo "$s" | grep "TEST_VAR_2 = 2"',
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
            timeout=10 * 60,
        )
        smoke_tests_utils.run_one_test(test)
        os.unlink(task_yaml_1_path)
        os.unlink(task_yaml_2_path)


# ---------- Testing Kubernetes remote_identity override ----------
@pytest.mark.kubernetes
@pytest.mark.no_remote_identity_none  # Sets other identities on purpose.
def test_kubernetes_remote_identity_override():
    """Test that config.kubernetes.remote_identity can be overridden in task YAML.

    This test verifies that:
    1. With remote_identity: LOCAL_CREDENTIALS, kubeconfig is uploaded
    2. With remote_identity: NO_UPLOAD, kubeconfig is NOT uploaded

    This is important for users running SkyPilot from within a SkyPilot pod,
    where the auto-mounted service account should be used instead of uploading
    kubeconfig which may have exec auth or unreachable IPs.

    Fixes: https://github.com/skypilot-org/skypilot/issues/8321
    """
    name = smoke_tests_utils.get_cluster_name()

    test = smoke_tests_utils.Test(
        'kubernetes_remote_identity_override',
        [
            # First, launch with LOCAL_CREDENTIALS - kubeconfig should be uploaded
            f'sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/test_k8s_remote_identity_local_creds.yaml',
            f'sky logs {name} 1 --status',
            # Down the cluster
            f'sky down -y {name}',
            # Launch with NO_UPLOAD - kubeconfig should NOT be uploaded
            f'sky launch -y -c {name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} tests/test_yamls/test_k8s_remote_identity_no_upload.yaml',
            f'sky logs {name} 1 --status',
        ],
        f'sky down -y {name}',
        timeout=15 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Testing Kubernetes remote_identity: NONE ----------
_K8S_SA_TOKEN = '/var/run/secrets/kubernetes.io/serviceaccount/token'
_K8S_IDENTITY_NONE = '--config kubernetes.remote_identity=NONE'


@pytest.mark.kubernetes
def test_kubernetes_remote_identity_none():
    """With remote_identity: NONE the pod has no API token, and the cluster
    still launches, runs, takes exec/ssh/logs and tears down.

    Under --remote-identity-none the whole session is NONE, so the control
    (a token without NONE) is skipped.
    """
    name = smoke_tests_utils.get_cluster_name()
    launch = (f'sky launch -y --infra kubernetes '
              f'{smoke_tests_utils.LOW_RESOURCE_ARG}')
    commands = [
        f'{launch} -c {name} {_K8S_IDENTITY_NONE} "test ! -e {_K8S_SA_TOKEN}"',
        f'sky logs {name} 1 --status',
        f'sky exec {name} "test ! -e {_K8S_SA_TOKEN}"',
        f'sky logs {name} 2 --status',
        f'ssh {name} "test ! -e {_K8S_SA_TOKEN}"',
        f'sky queue {name}',
        f'sky down -y {name}',
    ]
    if not smoke_tests_utils.is_remote_identity_none_test():
        commands += [
            f'{launch} -c {name}-sa "test -e {_K8S_SA_TOKEN}"',
            f'sky logs {name}-sa 1 --status',
        ]
    test = smoke_tests_utils.Test(
        'kubernetes_remote_identity_none',
        commands,
        f'sky down -y {name} {name}-sa',
        timeout=15 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
def test_kubernetes_remote_identity_none_refusals():
    """NONE refuses what would need, or hand back, pod credentials: autodown,
    and a pod_config that mounts the token. Dryrun only, so no pods.

    The automount refusal is the pod_config validation: an
    ``automountServiceAccountToken`` in a client config may only come from
    the API server's own config, so it is refused with or without NONE, and
    under NONE it fires before the NONE-specific refusal.
    """
    name = smoke_tests_utils.get_cluster_name()
    launch = (f'sky launch -y -c {name} --infra kubernetes --dryrun '
              f'{smoke_tests_utils.LOW_RESOURCE_ARG}')
    autodown = f'{launch} --down -i 1 echo hi'
    automount = (f'{launch} --config '
                 'kubernetes.pod_config.spec.automountServiceAccountToken=true'
                 ' echo hi')
    automount_refused = ('s=$({cmd} 2>&1) && exit 1; echo "$s"; '
                         'echo "$s" | grep '
                         '"pod_config.spec.automountServiceAccountToken"')
    commands = [
        f's=$({autodown} {_K8S_IDENTITY_NONE} 2>&1) && exit 1; echo "$s"; '
        'echo "$s" | grep "Autodown needs the pod to delete itself"',
        automount_refused.format(cmd=f'{automount} {_K8S_IDENTITY_NONE}'),
    ]
    if not smoke_tests_utils.is_remote_identity_none_test():
        # Controls without NONE: autodown is accepted, but the automount
        # override is refused by the pod_config validation too (it used to
        # be accepted).
        commands += [autodown, automount_refused.format(cmd=automount)]
    test = smoke_tests_utils.Test(
        'kubernetes_remote_identity_none_refusals',
        commands,
        f'sky down -y {name}',
        timeout=10 * 60,
    )
    smoke_tests_utils.run_one_test(test)


@pytest.mark.kubernetes
@pytest.mark.no_remote_server
@pytest.mark.no_dependency  # Restarts the API server.
def test_kubernetes_allow_task_escalations():
    """A shape the admin opted in to launches; others stay refused."""
    name = smoke_tests_utils.get_cluster_name()
    escalated = smoke_tests_utils.write_task_yaml(
        smoke_tests_utils.ALLOW_ESCALATIONS_TASK)
    read_write = smoke_tests_utils.write_task_yaml(
        smoke_tests_utils.ALLOW_ESCALATIONS_RW_TASK)
    restart, restore, cleanup = (
        smoke_tests_utils.restart_api_server_with_kubernetes_config(
            smoke_tests_utils.ALLOW_ESCALATIONS_OPT_IN))
    launch = (f'sky launch -y --infra kubernetes '
              f'{smoke_tests_utils.LOW_RESOURCE_ARG}')
    ran = smoke_tests_utils.ALLOW_ESCALATIONS_TASK_RAN
    rw_ran = smoke_tests_utils.ALLOW_ESCALATIONS_RW_TASK_RAN

    def refused(cmd: str, reason: str, not_ran: str = '') -> str:
        # Debug logs echo the task and the config, so a refusal is the
        # command failing with the refusal text, and the task's computed
        # marker never appearing.
        check = f' && ! echo "$s" | grep {not_ran}' if not_ran else ''
        return (f'if s=$({cmd} 2>&1); then echo "$s"; '
                'echo "Expected a refusal, but the launch succeeded"; false; '
                f'else echo "$s"; echo "$s" | grep "{reason}"{check}; fi')

    test = smoke_tests_utils.Test(
        'kubernetes_allow_task_escalations',
        [
            # Without the opt-in the same task is refused.
            refused(f'{launch} -c {name}-off {escalated}',
                    'An admin can permit', ran),
            restart,
            f's=$({launch} -c {name} {escalated} 2>&1); echo "$s"; '
            f'echo "$s" | grep {ran}',
            # A read-write mount of the read-only prefix is refused.
            refused(f'{launch} -c {name}-rw {read_write}',
                    'read-write mount of a read-only prefix', rw_ran),
            # The opt-in does not reopen anything it does not name.
            refused(
                f'{launch} -c {name}-sa --config '
                'kubernetes.pod_config.spec.hostPID=true echo hi',
                'would let the task pod escalate.*hostPID'),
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
def test_kubernetes_pod_config_sidecar():
    """Test Kubernetes pod_config with sidecar container injection.

    This test verifies that SkyPilot correctly handles pods with multiple
    containers (sidecars) by:
    1. Launching a cluster with a sidecar container via pod_config
    2. Verifying the pod has both ray-node and sidecar containers
    3. Verifying sky exec commands run in the ray-node container
    4. Verifying the sidecar container is running
    """
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())

    template_str = pathlib.Path(
        'tests/test_yamls/test_k8s_pod_config_sidecar.yaml.j2').read_text()
    template = jinja2.Template(template_str)
    task_yaml_content = template.render()

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as f:
        f.write(task_yaml_content)
        f.flush()
        task_yaml_path = f.name

        test = smoke_tests_utils.Test(
            'kubernetes_pod_config_sidecar',
            [
                # Launch SkyPilot cluster with sidecar first; it may land on
                # any context on a multi-context API server.
                f'sky launch -y -c {name} --infra kubernetes '
                f'{smoke_tests_utils.LOW_RESOURCE_ARG} {task_yaml_path}',
                # Pin the cloud-cmd helper to the context the target landed on
                # so its in-cluster kubectl can see the target's resources.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                # Verify pod has 2 containers (ray-node and sidecar)
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    f'kubectl get pod -l skypilot-cluster-name={name_on_cloud} '
                    '-o jsonpath=\'{.items[0].spec.containers[*].name}\' | '
                    'grep -E "ray-node.*sidecar|sidecar.*ray-node"'),
                # Verify sky exec runs in ray-node container
                f'sky exec {name} "echo CONTAINER_CHECK: ray-node is working"',
                # Verify sidecar is running
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    f'kubectl logs -l skypilot-cluster-name={name_on_cloud} '
                    '-c sidecar --tail=5 | grep "sidecar running"'),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name)),
            timeout=10 * 60,
        )
        smoke_tests_utils.run_one_test(test)
        os.unlink(task_yaml_path)


# ---------- Testing Kubernetes set_pod_resource_limits ----------
@pytest.mark.kubernetes
def test_kubernetes_set_pod_resource_limits():
    """Test that set_pod_resource_limits config sets CPU/memory limits on pods.

    This test verifies that when kubernetes.set_pod_resource_limits is set to
    a numeric multiplier, the pod limits are set to requests * multiplier.
    """
    name = smoke_tests_utils.get_cluster_name()
    name_on_cloud = common_utils.make_cluster_name_on_cloud(
        name, sky.Kubernetes.max_cluster_name_length())

    # Config with set_pod_resource_limits with a 2x multiplier
    config = textwrap.dedent("""
    kubernetes:
        set_pod_resource_limits: 2.0
    """)

    with tempfile.NamedTemporaryFile(suffix='.yaml', mode='w',
                                     delete=False) as config_file:
        config_file.write(config)
        config_file.flush()
        config_path = config_file.name

        test = smoke_tests_utils.Test(
            'kubernetes_set_pod_resource_limits',
            [
                # Launch the cluster under test first; it may land on any
                # context. Using --cpus 2 --memory 2 so limits should be
                # 4 CPU, 4G memory with the 2x multiplier.
                f'sky launch -y -c {name} --infra kubernetes --cpus 2 --memory 2',
                # Resolve its context and pin the cloud-cmd cluster to the same
                # context so the cloud-cmd pod's in-cluster kubectl can see it.
                smoke_tests_utils.resolve_k8s_context_cmd(name),
                smoke_tests_utils.launch_cloud_cmd_on_landed_context(name),
                # Verify CPU limit is set (should be 4 with 2x multiplier)
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    f'kubectl get pod -l ray-cluster-name={name_on_cloud} '
                    '-o jsonpath=\'{.items[0].spec.containers[0].resources.limits.cpu}\' '
                    '| grep -E "^4"'),
                # Verify memory limit is set (should be 4G with 2x multiplier)
                smoke_tests_utils.run_cloud_cmd_on_cluster(
                    name,
                    f'kubectl get pod -l ray-cluster-name={name_on_cloud} '
                    '-o jsonpath=\'{.items[0].spec.containers[0].resources.limits.memory}\' '
                    '| grep -E "^4.*G"'),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name}',
                smoke_tests_utils.down_cluster_for_cloud_cmd(name),
                f'rm -f {config_path}'),
            timeout=10 * 60,
            env={
                skypilot_config.ENV_VAR_GLOBAL_CONFIG: config_path,
            },
        )
        smoke_tests_utils.run_one_test(test)


# ---------- SSH Proxy Performance Test ----------
@pytest.mark.kubernetes
@pytest.mark.no_remote_server
def test_kubernetes_ssh_proxy_performance():
    """Test Kubernetes SSH proxy performance with high load.

    This test launches a Kubernetes cluster and runs the SSH proxy benchmark
    to ensure that SSH latency remains low (< 0.01s) under high load conditions.
    """
    cluster_name = smoke_tests_utils.get_cluster_name()

    test = smoke_tests_utils.Test(
        'kubernetes_ssh_proxy_performance',
        [
            # Launch a minimal Kubernetes cluster for SSH proxy testing
            f'sky launch -y -c {cluster_name} --infra kubernetes {smoke_tests_utils.LOW_RESOURCE_ARG} echo "SSH proxy test cluster ready"',
            # Run the SSH proxy benchmark test and validate results using pipes
            f'python tests/load_tests/test_ssh_proxy.py -c {cluster_name} -p 20 -n 100 --size 1024 2>&1 | tee /dev/stderr | ( '
            f'OUTPUT=$(cat) && '
            f'echo "$OUTPUT" && '
            f'echo "Validating performance metrics..." && '
            f'CMD_OUT=$(echo "$OUTPUT" | sed -n \'/COMMAND EXECUTION/,/^$/p\') && '
            f'MEAN=$(echo "$CMD_OUT" | grep "Mean:" | awk \'{{print $2}}\' | sed \'s/s$//\') && '
            f'MEDIAN=$(echo "$CMD_OUT" | grep "Median:" | awk \'{{print $2}}\' | sed \'s/s$//\') && '
            f'STDDEV=$(echo "$CMD_OUT" | grep "Std Dev:" | awk \'{{print $3}}\' | sed \'s/s$//\') && '
            f'SUCCESS=$(echo "$CMD_OUT" | grep "Success rate:" | awk \'{{print $3}}\' | sed \'s/%$//\') && '
            f'echo "Mean: $MEAN, Median: $MEDIAN, Std Dev: $STDDEV, Success: $SUCCESS%" && '
            f'if [ "$(echo "$MEAN < 0.01" | bc -l)" -eq 1 ]; then echo "Mean latency OK: ${{MEAN}}s"; else echo "Mean latency too high: ${{MEAN}}s"; exit 1; fi && '
            f'if [ "$(echo "$MEDIAN < 0.01" | bc -l)" -eq 1 ]; then echo "Median latency OK: ${{MEDIAN}}s"; else echo "Median latency too high: ${{MEDIAN}}s"; exit 1; fi && '
            f'if [ "$(echo "$STDDEV < 0.02" | bc -l)" -eq 1 ]; then echo "Std Dev OK: ${{STDDEV}}s"; else echo "Std Dev too high: ${{STDDEV}}s"; exit 1; fi && '
            f'if [ "$SUCCESS" = "100.00" ] || [ "$SUCCESS" = "100" ]; then echo "Success rate OK: ${{SUCCESS}}%"; else echo "Success rate too low: ${{SUCCESS}}%"; exit 1; fi '
            f')',
        ],
        f'sky down -y {cluster_name}',
        timeout=15 * 60,  # 15 minutes timeout
    )
    smoke_tests_utils.run_one_test(test)


def test_cancel_logs_does_not_break_process_pool(generic_cloud: str):
    """Test that canceling sky logs doesn't break the process pool.

    Regression test for cascading BrokenProcessPool errors
    when coroutine requests (like sky logs) are cancelled.
    """
    name = smoke_tests_utils.get_cluster_name()
    test = smoke_tests_utils.Test(
        'cancel_logs_does_not_break_process_pool',
        [
            # Launch cluster 1 with long-running job, in detached mode.
            f'sky launch -c {name}-1 -y -d --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} \'for i in {{1..180}}; do echo $i; sleep 1; done\'',
            # Start sky logs in background, launch cluster 2 in background,
            # send SIGTERM to sky logs, then wait for launch to finish.
            f'sky logs {name}-1 & '
            f'LOGS_PID=$!; '
            f'sky launch -c {name}-2 -y --infra {generic_cloud} {smoke_tests_utils.LOW_RESOURCE_ARG} echo hi > /tmp/{name}-2.log 2>&1 & '
            f'LAUNCH_PID=$!; '
            'sleep 10; '
            f'echo "Killing logs PID: $LOGS_PID"; '
            f'kill -9 $LOGS_PID; '
            f'echo "Waiting for launch PID: $LAUNCH_PID"; '
            f'tail -f /tmp/{name}-2.log & '
            f'wait $LAUNCH_PID',
            # Verify launch succeeded
            f'cat /tmp/{name}-2.log | grep sky-cmd | grep hi',
            f'! cat /tmp/{name}-2.log | grep BrokenProcessPool',
        ],
        f'sky down -y {name}-1; sky down -y {name}-2; rm -f /tmp/{name}-*.log',
        timeout=10 * 60,
    )
    smoke_tests_utils.run_one_test(test)


# ---------- Cluster Resize ----------
def test_resize(generic_cloud: str):
    """Test cluster resize end to end: CLI validation (``--resize`` requires
    ``-c``, and ``--resize`` on a missing cluster warns and falls back to a
    normal launch), scale up, scale down, busy-worker rejection, and (on
    stop-capable clouds) resizing a STOPPED cluster.

    Not marked ``@pytest.mark.kubernetes`` so it runs on the selected
    ``generic_cloud``. The stopped-cluster scenario is skipped on Kubernetes,
    which does not support ``sky stop`` (see sky/clouds/kubernetes.py).
    """
    name = smoke_tests_utils.get_cluster_name()
    # Kubernetes cannot stop clusters, so the stopped-cluster resize scenario
    # only runs on stop-capable clouds (e.g. AWS/GCP). On those clouds a
    # `--resize` of a STOPPED cluster should restart AND resize it in one
    # operation: scale-up adds workers; scale-down skips the SSH job-queue
    # check (a stopped cluster has no running jobs) and then restarts at the
    # new size.
    stopped_resize_commands = []
    if generic_cloud != 'kubernetes':
        stopped_resize_commands = [
            # Stop the (now 1-node) cluster. Poll for STOPPED instead of
            # checking `sky status` output once: a background status refresh
            # that raced with the teardown (its per-cluster lock is
            # force-unlocked by `sky stop`) can transiently overwrite the
            # freshly-written STOPPED state with INIT/UNHEALTHY, which
            # self-corrects on the next refresh.
            f'sky stop -y {name}',
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.STOPPED],
                timeout=120),
            # --- Resize a STOPPED cluster: scale up (restarts + grows) ---
            f'sky launch -y -c {name} --resize --num-nodes 2',
            f's=$(sky status {name}) && echo "$s" && echo "$s" | grep "2x" && echo "$s" | grep UP',
            # Stop again, then resize down: stopped => no jobs => the SSH
            # job-queue check is skipped and the cluster restarts at 1 node.
            f'sky stop -y {name}',
            f'sky launch -y -c {name} --resize --num-nodes 1',
            f's=$(sky status {name}) && echo "$s" && echo "$s" | grep "1x" && echo "$s" | grep UP',
        ]
    test = smoke_tests_utils.Test(
        'resize',
        [
            # --- CLI validation (fail case): --resize requires -c ---
            'sky launch --resize --num-nodes 4 2>&1 && '
            'exit 1 || echo "Correctly rejected"',
            # --- Create via --resize on a non-existent cluster: the backend
            #     warns and falls back to a normal launch, creating the initial
            #     single-node cluster (success / fallback case). ---
            f'sky launch -y -c {name} --resize --infra {generic_cloud} '
            f'--cpus 2 --num-nodes 1',
            f's=$(sky status {name}) && echo "$s" && echo "$s" | grep {name} | grep UP',
            # --- Scale up ---
            f'sky launch -y -c {name} --resize --num-nodes 3',
            f's=$(sky status {name}) && echo "$s" && echo "$s" | grep "3x"',
            # --- No-op ---
            f'sky launch -y -c {name} --resize --num-nodes 3 2>&1 | '
            'grep "already has 3"',
            # --- Scale down (idle) ---
            f'sky launch -y -c {name} --resize --num-nodes 2',
            f's=$(sky status {name}) && echo "$s" && echo "$s" | grep "2x"',
            # The replaced workers stay listed in `ray status` long after
            # they are gone; a refresh must still find the cluster UP.
            smoke_tests_utils.get_cmd_wait_until_cluster_status_contains(
                cluster_name=name,
                cluster_status=[sky.ClusterStatus.UP],
                timeout=120),
            # --- Scale down rejected when job running ---
            f'sky exec {name} --num-nodes 2 -d -- sleep 300',
            'sleep 5',
            f'sky launch -y -c {name} --resize --num-nodes 1 2>&1 && '
            'exit 1 || echo "Correctly rejected"',
            # Cancel jobs, then scale down succeeds.
            f'sky cancel -y {name} -a',
            'sleep 5',
            f'sky launch -y -c {name} --resize --num-nodes 1',
            f's=$(sky status {name}) && echo "$s" && echo "$s" | grep "1x"',
        ] + stopped_resize_commands,
        f'sky down -y {name}',
        # Stop/start cycles on a real cloud (AWS/GCP) are much slower than the
        # Kubernetes-only path.
        timeout=(35 * 60 if generic_cloud != 'kubernetes' else 10 * 60),
    )
    smoke_tests_utils.run_one_test(test)
