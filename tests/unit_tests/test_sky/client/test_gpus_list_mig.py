"""Unit tests for MIG per-node GPU utilization formatting in sky gpus list."""

from sky import models
from sky.client.cli import command


def test_format_node_gpu_utilization_whole_gpu():
    node = models.KubernetesNodeInfo(
        name='gpu-node-1',
        accelerator_type='H100',
        total={'accelerator_count': 8},
        free={'accelerators_available': 3},
    )
    assert command._format_node_gpu_utilization(node) == '3 of 8 free'


def test_format_node_gpu_utilization_mixed_mig_only():
    node = models.KubernetesNodeInfo(
        name='mig-node-1',
        accelerator_type='RTXPRO-6000-BLACKWELL-SERVER-EDITION',
        total={
            'accelerator_count': 1,
            'accelerator_allocatable': 0,
            'nvidia.com/mig-1g.24gb': 2,
            'nvidia.com/mig-2g.48gb': 1,
        },
        free={
            'accelerators_available': 0,
            'nvidia.com/mig-1g.24gb': 2,
            'nvidia.com/mig-2g.48gb': 1,
        },
    )
    assert (command._format_node_gpu_utilization(node) ==
            '2/2 1g.24gb, 1/1 2g.48gb free')


def test_format_node_gpu_utilization_hybrid_whole_and_mig():
    node = models.KubernetesNodeInfo(
        name='hybrid-node-1',
        accelerator_type='H100',
        total={
            'accelerator_count': 2,
            'accelerator_allocatable': 1,
            'nvidia.com/mig-3g.40gb': 2,
        },
        free={
            'accelerators_available': 1,
            'nvidia.com/mig-3g.40gb': 1,
        },
    )
    assert (command._format_node_gpu_utilization(node) ==
            '1/1 whole, 1/2 3g.40gb free')


def test_format_node_gpu_utilization_no_permissions():
    node = models.KubernetesNodeInfo(
        name='mig-node-2',
        accelerator_type='H100',
        total={
            'accelerator_count': 1,
            'accelerator_allocatable': 0,
            'nvidia.com/mig-1g.10gb': 7,
        },
        free={
            'accelerators_available': -1,
            'nvidia.com/mig-1g.10gb': -1,
        },
    )
    assert (command._format_node_gpu_utilization(node) ==
            '<no permissions>/7 1g.10gb free')
