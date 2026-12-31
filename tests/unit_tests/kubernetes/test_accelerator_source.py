"""Tests for accelerators listed by a registered AcceleratorSource."""
import collections
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from sky import exceptions
from sky.catalog import kubernetes_catalog
from sky.clouds import kubernetes
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.utils import plugin_extensions
from sky.utils.plugin_extensions import NodeAccelerator

_CONTEXT = 'test-ctx'
_MIG_STRATEGY_LABEL = 'nvidia.com/mig.strategy'
_PRODUCT_LABEL = 'nvidia.com/gpu.product'
_MIG_PRODUCT = 'NVIDIA-A100-SXM4-80GB'
_MIG_FRACTIONS = {'1g.10gb': 0.125, '2g.20gb': 0.25, '3g.40gb': 0.5}


def _node(name: str, labels: Dict[str, str],
          resources: Dict[str, str]) -> kubernetes_utils.V1Node:
    status = {'cpu': '8', 'memory': '32Gi', **resources}
    return kubernetes_utils.V1Node.from_dict({
        'metadata': {
            'name': name,
            'labels': labels
        },
        'spec': {},
        'status': {
            'capacity': status,
            'allocatable': status,
            'conditions': [{
                'type': 'Ready',
                'status': 'True'
            }],
        },
    })


def _pod(node: str, requests: Dict[str, str]) -> kubernetes_utils.V1Pod:
    return kubernetes_utils.V1Pod.from_dict({
        'metadata': {
            'name': f'pod-{node}',
            'namespace': 'default'
        },
        'status': {
            'phase': 'Running'
        },
        'spec': {
            'nodeName': node,
            'containers': [{
                'resources': {
                    'requests': requests
                }
            }],
        },
    })


def _list_parts(context: str, labels: Dict[str, str], capacity: Dict[str, str],
                allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
    """Lists 'A100-80GB-MIG-<profile>' for resources nvidia.com/mig-<profile>
    on a node with the mixed MIG strategy."""
    del context
    if labels.get(_MIG_STRATEGY_LABEL) != 'mixed':
        return None
    accelerators = []
    for key in sorted(capacity):
        if not key.startswith('nvidia.com/mig-'):
            continue
        profile = key[len('nvidia.com/mig-'):]
        accelerators.append(
            NodeAccelerator(name=f'A100-80GB-MIG-{profile}',
                            resource_key=key,
                            capacity=int(capacity[key]),
                            allocatable=int(allocatable[key]),
                            label_key=_PRODUCT_LABEL,
                            label_value=labels[_PRODUCT_LABEL],
                            parent='A100-80GB',
                            fraction=_MIG_FRACTIONS[profile]))
    return accelerators


@pytest.fixture
def source():
    plugin_extensions.AcceleratorSource.register(_list_parts)
    yield
    plugin_extensions.AcceleratorSource.unregister()


_NODES = [
    _node('mig-node', {
        _MIG_STRATEGY_LABEL: 'mixed',
        _PRODUCT_LABEL: _MIG_PRODUCT
    }, {
        'nvidia.com/mig-2g.20gb': '4',
        'nvidia.com/mig-3g.40gb': '2',
        'nvidia.com/mig-1g.10gb': '0',
    }),
    _node('whole-node', {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'},
          {'nvidia.com/gpu': '8'}),
]


@pytest.mark.parametrize('acc_type,acc_count,expected', [
    ('A100-80GB-MIG-3g.40gb', 2,
     ('A100-80GB-MIG-3g.40gb', 'nvidia.com/mig-3g.40gb', 2)),
    ('a100-80gb-mig-2g.20gb', 1,
     ('A100-80GB-MIG-2g.20gb', 'nvidia.com/mig-2g.20gb', 1)),
    ('A100-80GB', 0.25, ('A100-80GB-MIG-2g.20gb', 'nvidia.com/mig-2g.20gb', 1)),
    ('A100-80GB', 0.3, ('A100-80GB-MIG-3g.40gb', 'nvidia.com/mig-3g.40gb', 1)),
    ('A100-80GB', 0.75, None),
    ('A100-80GB-MIG-1g.10gb', 1, None),
    ('A100-80GB', 1, None),
    ('H100', 0.5, None),
    ('H100', 1, None),
])
def test_resolve_accelerator_request(source, acc_type, acc_count, expected):
    del source
    request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                           acc_type,
                                                           acc_count,
                                                           nodes=_NODES)
    if expected is None:
        assert request is None
        return
    assert (request.name, request.resource_key, request.count) == expected
    assert request.label_key == _PRODUCT_LABEL
    assert request.label_values == [_MIG_PRODUCT]


def test_resolve_accelerator_request_without_source():
    assert kubernetes_utils.resolve_accelerator_request(
        _CONTEXT, 'A100-80GB-MIG-3g.40gb', 1, nodes=_NODES) is None


@pytest.mark.parametrize('registered', [False, True])
def test_from_resources_fractional_count(registered):
    if registered:
        plugin_extensions.AcceleratorSource.register(_list_parts)
    try:
        instance_type = kubernetes_utils.KubernetesInstanceType.from_resources(
            2, 8, 0.25, 'A100-80GB')
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    expected_count = 0.25 if registered else 1
    assert instance_type.name == f'2CPU--8GB--A100-80GB:{expected_count}'
    parsed = kubernetes_utils.KubernetesInstanceType.from_instance_type(
        instance_type.name)
    assert parsed.accelerator_count == expected_count
    assert parsed.accelerator_type == 'A100-80GB'


def test_filter_nodes_by_accelerator(source):
    del source
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=_NODES):
        result = kubernetes_utils._filter_nodes_by_accelerator(
            _CONTEXT, _NODES, 'A100-80GB-MIG-3g.40gb', 2)
        assert [n.metadata.name for n in result.candidate_nodes] == ['mig-node']
        result = kubernetes_utils._filter_nodes_by_accelerator(
            _CONTEXT, _NODES, 'A100-80GB-MIG-3g.40gb', 3)
        assert [n.metadata.name for n in result.labeled_nodes] == ['mig-node']
        assert not result.candidate_nodes


def test_sum_requested_qty_by_node_and_key():
    qty = kubernetes_utils.sum_requested_qty_by_node_and_key([
        _pod('mig-node', {
            'cpu': '1',
            'nvidia.com/mig-2g.20gb': '3'
        }),
        _pod('whole-node', {'nvidia.com/gpu': '2'}),
    ])
    assert qty == {
        'mig-node': {
            'nvidia.com/mig-2g.20gb': 3
        },
        'whole-node': {
            'nvidia.com/gpu': 2
        },
    }


def _list_accelerators_in_context(nodes: List[kubernetes_utils.V1Node],
                                  pods: List[kubernetes_utils.V1Pod]):
    with mock.patch.object(kubernetes_utils,
                           'check_credentials',
                           return_value=(True, None)), \
        mock.patch.object(kubernetes_utils,
                          'detect_accelerator_resource',
                          return_value=(True, set())), \
        mock.patch.object(kubernetes_utils,
                          'get_kubernetes_nodes',
                          return_value=nodes), \
        mock.patch.object(kubernetes_utils,
                          'get_gpu_resource_key',
                          return_value='nvidia.com/gpu'), \
        mock.patch.object(kubernetes_utils,
                          'get_allocated_gpu_qty_by_node',
                          return_value=collections.defaultdict(int)), \
        mock.patch.object(kubernetes_utils,
                          'get_allocated_qty_by_node_and_key',
                          return_value=kubernetes_utils.
                          sum_requested_qty_by_node_and_key(pods)), \
        mock.patch.object(kubernetes_utils,
                          'get_configured_tolerations',
                          return_value=[]):
        return kubernetes_catalog._list_accelerators_in_context(
            _CONTEXT, None, None, False, True)


def test_list_accelerators_in_context(source):
    del source
    pods = [_pod('mig-node', {'nvidia.com/mig-2g.20gb': '3'})]
    infos, capacity, available = _list_accelerators_in_context(_NODES, pods)
    qtys: Dict[str, Any] = {}
    for info in infos:
        qtys.setdefault(info.accelerator_name,
                        set()).add(info.accelerator_count)
    assert qtys == {
        'A100-80GB-MIG-2g.20gb': {1, 2, 4},
        'A100-80GB-MIG-3g.40gb': {1, 2},
        'H100-80GB': {1, 2, 4, 8},
    }
    assert capacity == {
        'A100-80GB-MIG-2g.20gb': 4,
        'A100-80GB-MIG-3g.40gb': 2,
        'H100-80GB': 8
    }
    assert available == {
        'A100-80GB-MIG-2g.20gb': 1,
        'A100-80GB-MIG-3g.40gb': 2,
        'H100-80GB': 8
    }


@pytest.mark.parametrize('registered,expected', [(True, {'A100-80GB'}),
                                                 (False, set())])
def test_list_accelerator_parents(registered, expected):
    if registered:
        plugin_extensions.AcceleratorSource.register(_list_parts)
    try:
        with mock.patch.object(kubernetes_catalog,
                               '_kubernetes_enabled',
                               return_value=True), \
            mock.patch.object(kubernetes.Kubernetes,
                              'existing_allowed_contexts',
                              return_value=[_CONTEXT]), \
            mock.patch.object(kubernetes_utils,
                              'known_unreachable_reason',
                              return_value=None), \
            mock.patch.object(kubernetes_utils,
                              'get_kubernetes_nodes',
                              return_value=_NODES):
            assert kubernetes_catalog.list_accelerator_parents() == expected
    finally:
        if registered:
            plugin_extensions.AcceleratorSource.unregister()


# The Kubernetes client loader raises ValueError for a context whose
# kubeconfig entry cannot be loaded.
@pytest.mark.parametrize('error', [
    exceptions.KubeAPIUnreachableError('unreachable'),
    ValueError('bad kubeconfig')
])
def test_list_accelerator_parents_skips_context_with_failed_node_read(error):
    bad_context = 'bad-context'

    def _get_nodes(*, context, consistency):
        del consistency
        if context == bad_context:
            raise error
        return _NODES

    plugin_extensions.AcceleratorSource.register(_list_parts)
    try:
        with mock.patch.object(kubernetes_catalog,
                               '_kubernetes_enabled',
                               return_value=True), \
            mock.patch.object(kubernetes.Kubernetes,
                              'existing_allowed_contexts',
                              return_value=[bad_context, _CONTEXT]), \
            mock.patch.object(kubernetes_utils,
                              'known_unreachable_reason',
                              return_value=None), \
            mock.patch.object(kubernetes_utils,
                              'check_credentials') as check, \
            mock.patch.object(kubernetes_utils,
                              'get_kubernetes_nodes',
                              side_effect=_get_nodes):
            assert kubernetes_catalog.list_accelerator_parents() == {
                'A100-80GB'
            }
        check.assert_not_called()
    finally:
        plugin_extensions.AcceleratorSource.unregister()


@pytest.mark.parametrize('registered,expected', [(True, {
    'A100-80GB-MIG-2g.20gb': ('A100-80GB', 0.25),
    'A100-80GB-MIG-3g.40gb': ('A100-80GB', 0.5),
}), (False, {})])
def test_list_accelerator_parts(registered, expected):
    if registered:
        plugin_extensions.AcceleratorSource.register(_list_parts)
    try:
        with mock.patch.object(kubernetes_utils,
                               'get_kubernetes_nodes',
                               return_value=_NODES):
            assert kubernetes_catalog.list_accelerator_parts(
                _CONTEXT) == expected
    finally:
        if registered:
            plugin_extensions.AcceleratorSource.unregister()


def test_list_accelerator_parts_prefers_fraction():
    nodes = [
        _node('single-node', {_MIG_STRATEGY_LABEL: 'single'},
              {'nvidia.com/gpu': '7'}),
        _node('mixed-node', {_MIG_STRATEGY_LABEL: 'mixed'},
              {'nvidia.com/mig-1g.10gb': '2'}),
    ]

    def list_slices(context: str, labels: Dict[str, str], capacity: Dict[str,
                                                                         str],
                    allocatable: Dict[str, str]) -> List[NodeAccelerator]:
        del context, allocatable
        mixed = labels[_MIG_STRATEGY_LABEL] == 'mixed'
        key = 'nvidia.com/mig-1g.10gb' if mixed else 'nvidia.com/gpu'
        return [
            NodeAccelerator(name='H100-80GB-MIG-1g.10gb',
                            resource_key=key,
                            capacity=int(capacity[key]),
                            allocatable=int(capacity[key]),
                            label_key=_PRODUCT_LABEL,
                            label_value='',
                            parent='H100-80GB',
                            fraction=0.125 if mixed else None)
        ]

    plugin_extensions.AcceleratorSource.register(list_slices)
    try:
        with mock.patch.object(kubernetes_utils,
                               'get_kubernetes_nodes',
                               return_value=nodes):
            assert kubernetes_catalog.list_accelerator_parts(_CONTEXT) == {
                'H100-80GB-MIG-1g.10gb': ('H100-80GB', 0.125)
            }
    finally:
        plugin_extensions.AcceleratorSource.unregister()


@pytest.mark.parametrize('acc_type,acc_count,share', [
    ('A100-80GB', 0.25, 0.25),
    ('A100-80GB-MIG-3g.40gb', 2, 1.0),
    ('H100', 2, 2),
])
def test_accelerator_share(source, acc_type, acc_count, share):
    del source
    with mock.patch.object(kubernetes.Kubernetes,
                           'existing_allowed_contexts',
                           return_value=[_CONTEXT]), \
            mock.patch.object(kubernetes_utils, 'get_kubernetes_nodes',
                              return_value=_NODES):
        assert kubernetes.Kubernetes._accelerator_share(acc_type,
                                                        acc_count) == share


def _list_single_slice(
        context: str, labels: Dict[str, str], capacity: Dict[str, str],
        allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
    """Lists the 'H100-80GB-MIG-1g.10gb' slices of nodes with the single MIG
    strategy, which the node advertises as nvidia.com/gpu."""
    del context
    if labels.get(_MIG_STRATEGY_LABEL) != 'single':
        return None
    return [
        NodeAccelerator(name='H100-80GB-MIG-1g.10gb',
                        resource_key='nvidia.com/gpu',
                        capacity=int(capacity['nvidia.com/gpu']),
                        allocatable=int(allocatable['nvidia.com/gpu']),
                        label_key=_PRODUCT_LABEL,
                        label_value=labels[_PRODUCT_LABEL],
                        parent='H100-80GB',
                        fraction=0.125)
    ]


def _list_mig(context: str, labels: Dict[str, str], capacity: Dict[str, str],
              allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
    if labels.get(_MIG_STRATEGY_LABEL) == 'single':
        return _list_single_slice(context, labels, capacity, allocatable)
    return _list_parts(context, labels, capacity, allocatable)


@pytest.fixture
def mig_source():
    plugin_extensions.AcceleratorSource.register(_list_mig)
    with mock.patch.object(kubernetes_utils,
                           'get_gpu_resource_key',
                           return_value='nvidia.com/gpu'):
        yield
    plugin_extensions.AcceleratorSource.unregister()


_MIXED_NODE = _node('mixed-node', {
    _MIG_STRATEGY_LABEL: 'mixed',
    _PRODUCT_LABEL: _MIG_PRODUCT
}, {
    'nvidia.com/gpu': '4',
    'nvidia.com/mig-3g.40gb': '2'
})
_SINGLE_NODE = _node(
    'single-node', {
        _MIG_STRATEGY_LABEL: 'single',
        _PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3-MIG-1g.10gb'
    }, {'nvidia.com/gpu': '7'})


@pytest.mark.parametrize('acc_type,acc_count,label_value,expected', [
    ('A100-80GB', 4, _MIG_PRODUCT, ['mixed-node']),
    ('A100', 4, _MIG_PRODUCT, ['mixed-node']),
    ('A100-80GB-MIG-1g.10gb', 1, _MIG_PRODUCT, []),
    ('H100', 1, 'NVIDIA-H100-80GB-HBM3-MIG-1g.10gb', ['single-node']),
])
def test_filter_nodes_in_default_path(mig_source, acc_type, acc_count,
                                      label_value, expected):
    del mig_source
    nodes = [_MIXED_NODE, _SINGLE_NODE]
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=nodes), mock.patch.object(
                               kubernetes_utils,
                               'get_accelerator_label_key_values',
                               return_value=(_PRODUCT_LABEL, [label_value],
                                             None, None)):
        result = kubernetes_utils._filter_nodes_by_accelerator(
            _CONTEXT, nodes, acc_type, acc_count)
    assert [n.metadata.name for n in result.candidate_nodes] == expected


def _default_label_values(nodes: List[kubernetes_utils.V1Node], acc_type: str,
                          acc_count: int):
    with mock.patch.object(
            kubernetes_utils, 'get_kubernetes_nodes',
            return_value=nodes), mock.patch.object(
                kubernetes_utils,
                'detect_accelerator_resource',
                return_value=(True, {'nvidia.com/gpu'})), mock.patch.object(
                    kubernetes_utils,
                    'detect_gpu_label_formatter',
                    return_value=kubernetes_utils.
                    detect_gpu_label_formatter_from_nodes(nodes)):
        return kubernetes_utils.get_accelerator_label_key_values(
            _CONTEXT, acc_type, acc_count)


@pytest.mark.parametrize('nodes,acc_type,label_value', [
    ([_MIXED_NODE], 'A100', _MIG_PRODUCT),
    ([_SINGLE_NODE], 'H100-80GB', 'NVIDIA-H100-80GB-HBM3-MIG-1g.10gb'),
])
def test_default_label_values(mig_source, nodes, acc_type, label_value):
    del mig_source
    assert _default_label_values(nodes, acc_type,
                                 1) == (_PRODUCT_LABEL, [label_value], None,
                                        None)


def test_default_label_values_do_not_serve_part_with_whole(mig_source):
    del mig_source
    with pytest.raises(exceptions.ResourcesUnavailableError):
        _default_label_values([_MIXED_NODE], 'A100-80GB-MIG-1g.10gb', 1)


def test_list_accelerators_counts_whole_gpus_of_source_nodes(mig_source):
    del mig_source
    mixed_node = _node('mixed-node', {
        _MIG_STRATEGY_LABEL: 'mixed',
        _PRODUCT_LABEL: _MIG_PRODUCT
    }, {
        'nvidia.com/gpu': '4',
        'nvidia.com/mig-3g.40gb': '2'
    })
    # The device plugin keeps counting the GPUs split into slices.
    mixed_node.status.capacity = {
        **mixed_node.status.capacity, 'nvidia.com/gpu': '8'
    }
    infos, capacity, _ = _list_accelerators_in_context(
        [mixed_node, _SINGLE_NODE], [])
    assert {(info.accelerator_name, info.accelerator_count)
            for info in infos
            if info.accelerator_name == 'A100-80GB'} == {('A100-80GB', 1),
                                                         ('A100-80GB', 2),
                                                         ('A100-80GB', 4)}
    assert capacity == {
        'A100-80GB': 4,
        'A100-80GB-MIG-3g.40gb': 2,
        'H100-80GB': 7,
        'H100-80GB-MIG-1g.10gb': 7,
    }


def _list_equal_fraction_parts(
        context: str, labels: Dict[str, str], capacity: Dict[str, str],
        allocatable: Dict[str, str]) -> List[NodeAccelerator]:
    """Lists 1g.20gb and 2g.20gb slices, which are both a quarter of an H100's
    memory, with 1 and 2 compute units."""
    del context, labels
    return [
        NodeAccelerator(name=f'H100-80GB-MIG-{profile}',
                        resource_key=f'nvidia.com/mig-{profile}',
                        capacity=int(capacity[f'nvidia.com/mig-{profile}']),
                        allocatable=int(
                            allocatable[f'nvidia.com/mig-{profile}']),
                        label_key=_PRODUCT_LABEL,
                        label_value='NVIDIA-H100-80GB-HBM3',
                        parent='H100-80GB',
                        fraction=0.25,
                        compute_units=units)
        for profile, units in (('1g.20gb', 1), ('2g.20gb', 2))
    ]


@pytest.mark.parametrize('one_g,two_g', [('1', '3'), ('3', '3'), ('4', '3')])
def test_resolve_prefers_part_with_fewest_compute_units(one_g, two_g):
    nodes = [
        _node('h100', {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'}, {
            'nvidia.com/mig-1g.20gb': one_g,
            'nvidia.com/mig-2g.20gb': two_g,
        })
    ]
    plugin_extensions.AcceleratorSource.register(_list_equal_fraction_parts)
    try:
        request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                               'H100',
                                                               0.25,
                                                               nodes=nodes)
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    assert request is not None
    assert request.resource_key == 'nvidia.com/mig-1g.20gb'


def test_resolve_skips_fewest_compute_units_without_allocatable():
    node = _node('h100', {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'}, {
        'nvidia.com/mig-1g.20gb': '4',
        'nvidia.com/mig-2g.20gb': '3',
    })
    node.status.allocatable = {
        **node.status.allocatable, 'nvidia.com/mig-1g.20gb': '0'
    }
    plugin_extensions.AcceleratorSource.register(_list_equal_fraction_parts)
    try:
        request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                               'H100',
                                                               0.25,
                                                               nodes=[node])
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    assert request is not None
    assert request.resource_key == 'nvidia.com/mig-2g.20gb'


_SMALL_SLICE_NODE = _node('small-slice-node', {
    _MIG_STRATEGY_LABEL: 'mixed',
    _PRODUCT_LABEL: _MIG_PRODUCT
}, {
    'nvidia.com/gpu': '4',
    'nvidia.com/mig-1g.10gb': '7'
})


@pytest.mark.parametrize('acc_count,unserved', [(0.125, False), (0.25, True),
                                                (1, False), (1.5, False)])
def test_is_unserved_request(mig_source, acc_count, unserved):
    del mig_source
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=[_SMALL_SLICE_NODE]):
        assert kubernetes_utils.is_unserved_request(_CONTEXT, 'A100-80GB',
                                                    acc_count) == unserved


def test_is_unserved_request_without_source():
    assert not kubernetes_utils.is_unserved_request(_CONTEXT, 'A100-80GB', 0.25)


_WHOLE_H100_NODE = _node('whole-node',
                         {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'},
                         {'nvidia.com/gpu': '2'})


@pytest.fixture
def claiming_mig_source():
    plugin_extensions.AcceleratorSource.register(_list_mig,
                                                 lambda name: '-MIG-' in name)
    with mock.patch.object(kubernetes_utils,
                           'get_gpu_resource_key',
                           return_value='nvidia.com/gpu'):
        yield
    plugin_extensions.AcceleratorSource.unregister()


@pytest.mark.parametrize('acc_type,unserved', [
    ('A100-80GB-MIG-7g.80gb', True),
    ('A100-80GB-MIG-1g.10gb', False),
    ('A100-80GB', False),
])
def test_is_unserved_request_for_claimed_name(claiming_mig_source, acc_type,
                                              unserved):
    del claiming_mig_source
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=[_SMALL_SLICE_NODE]):
        assert kubernetes_utils.is_unserved_request(_CONTEXT, acc_type,
                                                    1) == unserved


def test_filter_nodes_does_not_serve_claimed_name_with_whole_gpu(
        claiming_mig_source):
    del claiming_mig_source
    nodes = [_SMALL_SLICE_NODE, _WHOLE_H100_NODE]
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=nodes):
        with pytest.raises(exceptions.ResourcesUnavailableError):
            kubernetes_utils._filter_nodes_by_accelerator(
                _CONTEXT, nodes, 'H100-80GB-MIG-7g.80gb', 1)


@pytest.mark.parametrize(
    'nodes',
    [[_WHOLE_H100_NODE, _SINGLE_NODE], [_SINGLE_NODE, _WHOLE_H100_NODE]])
def test_default_label_values_of_same_accelerator(mig_source, nodes):
    del mig_source
    _, values, _, _ = _default_label_values(nodes, 'H100', 3)
    assert sorted(values) == [
        'NVIDIA-H100-80GB-HBM3', 'NVIDIA-H100-80GB-HBM3-MIG-1g.10gb'
    ]


@pytest.mark.parametrize(
    'nodes',
    [[_WHOLE_H100_NODE, _SINGLE_NODE], [_SINGLE_NODE, _WHOLE_H100_NODE]])
def test_default_label_values_without_source_use_first_node(nodes):
    first_value = nodes[0].metadata.labels[_PRODUCT_LABEL]
    assert _default_label_values(nodes, 'H100',
                                 3) == (_PRODUCT_LABEL, [first_value], None,
                                        None)


def test_default_label_values_of_first_accelerator():
    nodes = [
        _node('a100-40gb', {_PRODUCT_LABEL: 'NVIDIA-A100-SXM4-40GB'},
              {'nvidia.com/gpu': '8'}),
        _node('a100-80gb', {_PRODUCT_LABEL: 'NVIDIA-A100-SXM4-80GB'},
              {'nvidia.com/gpu': '8'}),
    ]
    assert _default_label_values(nodes, 'A100',
                                 1) == (_PRODUCT_LABEL,
                                        ['NVIDIA-A100-SXM4-40GB'], None, None)


def test_filter_nodes_does_not_round_up_unserved_fraction(mig_source):
    del mig_source
    nodes = [_SMALL_SLICE_NODE]
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=nodes):
        with pytest.raises(exceptions.ResourcesUnavailableError):
            kubernetes_utils._filter_nodes_by_accelerator(
                _CONTEXT, nodes, 'A100-80GB', 0.25)


def test_resolve_rounds_up_named_count(source):
    del source
    request = kubernetes_utils.resolve_accelerator_request(
        _CONTEXT, 'A100-80GB-MIG-1g.10gb', 1.5, nodes=[_SMALL_SLICE_NODE])
    assert request is not None
    assert (request.resource_key, request.count) == ('nvidia.com/mig-1g.10gb',
                                                     2)


def _list_rtx_pro_6000(context: str, labels: Dict[str, str],
                       capacity: Dict[str, str],
                       allocatable: Dict[str, str]) -> List[NodeAccelerator]:
    del context, capacity, labels
    return [
        NodeAccelerator(
            name='RTXPRO6000',
            resource_key='nvidia.com/gpu',
            capacity=int(allocatable['nvidia.com/gpu']),
            allocatable=int(allocatable['nvidia.com/gpu']),
            label_key=_PRODUCT_LABEL,
            label_value='NVIDIA-RTX-PRO-6000-Blackwell-Server-Edition')
    ]


def test_resolve_matches_alias_of_listed_name():
    node = _node(
        'rtx', {_PRODUCT_LABEL: 'NVIDIA-RTX-PRO-6000-Blackwell-Server-Edition'},
        {'nvidia.com/gpu': '1'})
    plugin_extensions.AcceleratorSource.register(_list_rtx_pro_6000)
    try:
        request = kubernetes_utils.resolve_accelerator_request(
            _CONTEXT, 'RTXPRO-6000-BLACKWELL-SERVER-EDITION', 1, nodes=[node])
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    assert request is not None
    assert (request.name, request.count) == ('RTXPRO6000', 1)


_DEVICE_HOST_LABEL = 'kubernetes.io/hostname'


def _list_attached_devices(
        context: str, labels: Dict[str, str], capacity: Dict[str, str],
        allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
    """Lists 4 'XPU' devices, 1 of them in use, on nodes named device-*,
    which report the devices under no resource key."""
    del context, capacity, allocatable
    host = labels.get(_DEVICE_HOST_LABEL, '')
    if not host.startswith('device-'):
        return None
    return [
        NodeAccelerator(name='XPU',
                        resource_key='example.com/xpu',
                        capacity=4,
                        allocatable=3,
                        label_key=_DEVICE_HOST_LABEL,
                        label_value=host)
    ]


@pytest.fixture
def device_source():
    plugin_extensions.AcceleratorSource.register(_list_attached_devices)
    yield
    plugin_extensions.AcceleratorSource.unregister()


def _node_info(nodes: List[kubernetes_utils.V1Node],
               requested: Optional[Dict[str, Dict[str, int]]] = None,
               node_info_source: Any = None):
    with mock.patch.object(kubernetes_utils, 'get_kubernetes_nodes',
                           return_value=nodes), \
            mock.patch.object(kubernetes_utils,
                              'get_allocated_resources_by_node',
                              return_value=(collections.defaultdict(int),
                                            {})), \
            mock.patch.object(kubernetes_utils,
                              'get_allocated_qty_by_node_and_key',
                              return_value=requested or {}), \
            mock.patch.object(kubernetes_utils,
                              'get_current_kube_config_context_name',
                              return_value=_CONTEXT), \
            mock.patch.object(kubernetes_utils, 'get_allowed_nodes_config',
                              return_value=None), \
            mock.patch.object(kubernetes_utils, 'detect_gpu_label_formatter',
                              return_value=(None, None)):
        with mock.patch.object(plugin_extensions.NodeInfoSource,
                               '_provider_func', node_info_source):
            return kubernetes_utils._get_kubernetes_node_info(_CONTEXT)


def test_node_info_lists_source_accelerators(device_source):
    nodes = [
        _node('device-1', {_DEVICE_HOST_LABEL: 'device-1'}, {}),
        _node('cpu-1', {_DEVICE_HOST_LABEL: 'cpu-1'}, {}),
    ]
    info = _node_info(nodes, {'device-1': {'example.com/xpu': 1}})
    device = info.node_info_dict['device-1']
    assert device.accelerator_type == 'XPU'
    assert device.total == {
        'accelerator_count': 4,
        'accelerator_allocatable': 3
    }
    # 3 allocatable less 1 a pod requests by the source's resource key.
    assert device.free == {'accelerators_available': 2}
    assert device.cpu_count == 8.0
    cpu = info.node_info_dict['cpu-1']
    assert cpu.accelerator_type is None
    assert cpu.total['accelerator_count'] == 0


def test_node_info_reports_no_free_source_accelerators_on_cordoned_node(
        device_source):
    node = _node('device-1', {_DEVICE_HOST_LABEL: 'device-1'}, {})
    node.spec.unschedulable = True
    info = _node_info([node]).node_info_dict['device-1']
    assert info.total['accelerator_count'] == 4
    assert info.free == {'accelerators_available': 0}


def test_node_info_keeps_default_inventory_over_source(mig_source):
    """A node the default inventory counts accelerators on keeps them."""
    nodes = [
        _node('whole-node', {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'},
              {'nvidia.com/gpu': '8'})
    ]
    info = _node_info(nodes).node_info_dict['whole-node']
    assert info.total['accelerator_count'] == 8


def test_node_info_skips_failing_source():

    def _fail(*args):
        raise RuntimeError('source down')

    plugin_extensions.AcceleratorSource.register(_fail)
    try:
        info = _node_info([_node('device-1', {}, {})])
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    assert info.node_info_dict['device-1'].total['accelerator_count'] == 0


def test_node_info_from_node_info_source_lists_source_accelerators(
        device_source):
    """Node info a NodeInfoSource returns gets source accelerators too."""
    from sky import models  # pylint: disable=import-outside-toplevel
    provided = models.KubernetesNodesInfo(node_info_dict={
        'device-1': models.KubernetesNodeInfo(
            name='device-1',
            accelerator_type=None,
            total={
                'accelerator_count': 0,
                'accelerator_allocatable': 0
            },
            free={'accelerators_available': 0})
    },
                                          hint='')
    nodes = [_node('device-1', {_DEVICE_HOST_LABEL: 'device-1'}, {})]
    info = _node_info(nodes, node_info_source=lambda context: provided)
    device = info.node_info_dict['device-1']
    assert device.accelerator_type == 'XPU'
    assert device.free == {'accelerators_available': 3}
