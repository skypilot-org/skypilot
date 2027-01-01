"""Tests for the Slurm catalog."""

from unittest import mock

from sky import clouds
from sky.catalog import slurm_catalog


def _node(name, gpus):
    first = gpus[0] if gpus else {
        'gpu_type': None,
        'total_gpus': 0,
        'free_gpus': 0
    }
    return {
        'node_name': name,
        'slurm_cluster_name': 'cluster1',
        'partition': 'main',
        'vcpu_count': 64,
        'memory_gb': 512.0,
        **first,
        'gpus': gpus,
    }


def _gpu(gpu_type, total, free):
    return {'gpu_type': gpu_type, 'total_gpus': total, 'free_gpus': free}


def _list(nodes, **kwargs):
    with mock.patch.object(slurm_catalog.sky_check,
                           'get_cached_enabled_clouds_or_refresh',
                           return_value=[clouds.Slurm()]), \
         mock.patch.object(slurm_catalog.slurm_utils, 'slurm_node_info',
                           return_value=nodes):
        qtys, total, free = slurm_catalog.list_accelerators_realtime(
            region_filter='cluster1', **kwargs)
    counts = {
        gpu: [info.accelerator_count for info in infos
             ] for gpu, infos in qtys.items()
    }
    return counts, total, free


def test_mixed_gpu_types_on_node():
    """Every GPU type on a node is listed. See #11828."""
    nodes = [
        _node('n1', [_gpu('A100', 4, 3), _gpu('T4', 2, 0)]),
        _node('n2', [_gpu('T4', 1, 1)]),
    ]
    counts, total, free = _list(nodes)
    assert counts.keys() == {'A100', 'T4'}
    assert set(counts['A100']) == {1, 2, 4}
    assert set(counts['T4']) == {1, 2}
    assert total == {'A100': 4, 'T4': 3}
    assert free == {'A100': 3, 'T4': 1}


def test_filters_apply_to_each_gpu_type():
    nodes = [_node('n1', [_gpu('A100', 4, 3), _gpu('T4', 2, 0)])]
    assert _list(nodes, name_filter='T4')[1] == {'T4': 2}
    # The node has 6 GPUs, but only 4 of one type.
    assert _list(nodes, quantity_filter=3)[1] == {'A100': 4}


def test_same_gpu_name_twice_on_node():
    """Capacity is summed, but one request cannot span two GRES types."""
    nodes = [_node('n1', [_gpu('A100', 1, 1), _gpu('A100', 2, 1)])]
    counts, total, free = _list(nodes)
    assert set(counts['A100']) == {1, 2}
    assert total == {'A100': 3}
    assert free == {'A100': 2}


def test_cpu_only_cluster():
    counts, total, _ = _list([_node('n1', [])])
    assert not counts
    assert sum(total.values()) == 0
