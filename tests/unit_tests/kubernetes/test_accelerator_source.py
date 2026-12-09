"""Tests for accelerators listed by a registered AcceleratorSource."""
import collections
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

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


def test_list_accelerators_in_context(source):
    del source
    pods = [_pod('mig-node', {'nvidia.com/mig-2g.20gb': '3'})]
    with mock.patch.object(kubernetes_utils,
                           'check_credentials',
                           return_value=(True, None)), \
        mock.patch.object(kubernetes_utils,
                          'detect_accelerator_resource',
                          return_value=(True, set())), \
        mock.patch.object(kubernetes_utils,
                          'get_kubernetes_nodes',
                          return_value=_NODES), \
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
        infos, capacity, available = (
            kubernetes_catalog._list_accelerators_in_context(
                _CONTEXT, None, None, False, True))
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
                              'check_credentials',
                              return_value=(True, None)), \
            mock.patch.object(kubernetes_utils,
                              'get_kubernetes_nodes',
                              return_value=_NODES):
            assert kubernetes_catalog.list_accelerator_parents() == expected
    finally:
        if registered:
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


def _list_whole(context: str, labels: Dict[str, str], capacity: Dict[str, str],
                allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
    """Lists the whole 'H100-80GB' GPUs of nodes that have no parts."""
    del context
    product = labels.get('nvidia.com/gpu.product')
    if product is None:
        return None
    return [
        NodeAccelerator(name='H100-80GB',
                        resource_key='nvidia.com/gpu',
                        capacity=int(capacity['nvidia.com/gpu']),
                        allocatable=int(allocatable['nvidia.com/gpu']),
                        label_key='nvidia.com/gpu.product',
                        label_value=product)
    ]


@pytest.fixture
def whole_source():
    plugin_extensions.AcceleratorSource.register(_list_whole)
    yield
    plugin_extensions.AcceleratorSource.unregister()


@pytest.mark.parametrize('acc_type,expected', [
    ('H100-80GB', 'H100-80GB'),
    ('h100', 'H100-80GB'),
    ('H100-80GB-MIG-2g.20gb', None),
])
def test_resolve_does_not_serve_longer_name_with_shorter(
        whole_source, acc_type, expected):
    del whole_source
    request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                           acc_type,
                                                           1,
                                                           nodes=_NODES[1:])
    assert (request.name if request else None) == expected


def test_filter_nodes_skips_source_nodes_in_default_path(whole_source):
    del whole_source
    # The default path pairs 'H100-80GB-MIG-2g.20gb' with the node's GFD
    # label by prefix.
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=_NODES[1:]), mock.patch.object(
                               kubernetes_utils,
                               'get_accelerator_label_key_values',
                               return_value=('nvidia.com/gpu.product',
                                             ['NVIDIA-H100-80GB-HBM3'
                                             ], None, None)):
        result = kubernetes_utils._filter_nodes_by_accelerator(
            _CONTEXT, _NODES[1:], 'H100-80GB-MIG-2g.20gb', 1)
    assert not result.labeled_nodes
    assert not result.candidate_nodes


@pytest.mark.parametrize('acc_count,expected_count', [(0.5, 1), (1.5, 2)])
def test_resolve_fractional_count_without_parts_requests_whole(
        whole_source, acc_count, expected_count):
    del whole_source
    request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                           'H100',
                                                           acc_count,
                                                           nodes=_NODES[1:])
    assert request is not None
    assert (request.name, request.resource_key,
            request.count) == ('H100-80GB', 'nvidia.com/gpu', expected_count)
    assert request.fraction is None


def _list_by_product(context: str, labels: Dict[str, str], capacity: Dict[str,
                                                                          str],
                     allocatable: Dict[str, str]) -> List[NodeAccelerator]:
    """Lists the node's GPUs under the name in the 'test/name' label."""
    del context, capacity
    return [
        NodeAccelerator(name=labels['test/name'],
                        resource_key='nvidia.com/gpu',
                        capacity=int(allocatable['nvidia.com/gpu']),
                        allocatable=int(allocatable['nvidia.com/gpu']),
                        label_key='nvidia.com/gpu.product',
                        label_value=labels['nvidia.com/gpu.product'])
    ]


def test_resolve_prefers_group_with_a_fitting_node():
    nodes = [
        _node(f'h100-{i}', {
            'test/name': 'H100',
            'nvidia.com/gpu.product': 'NVIDIA-H100'
        }, {'nvidia.com/gpu': '4'}) for i in range(3)
    ] + [
        _node(
            'h100-80gb', {
                'test/name': 'H100-80GB',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            }, {'nvidia.com/gpu': '8'})
    ]
    plugin_extensions.AcceleratorSource.register(_list_by_product)
    try:
        request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                               'H100',
                                                               8,
                                                               nodes=nodes)
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    assert request is not None
    assert request.name == 'H100-80GB'
    assert request.label_values == ['NVIDIA-H100-80GB-HBM3']


def _list_mixed_whole(
        context: str, labels: Dict[str, str], capacity: Dict[str, str],
        allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
    """Lists the whole 'H100-80GB' GPUs of nodes with the mixed MIG
    strategy."""
    del context
    if labels.get(_MIG_STRATEGY_LABEL) != 'mixed':
        return None
    return [
        NodeAccelerator(name='H100-80GB',
                        resource_key='nvidia.com/gpu',
                        capacity=int(capacity['nvidia.com/gpu']),
                        allocatable=int(allocatable['nvidia.com/gpu']),
                        label_key=_PRODUCT_LABEL,
                        label_value=labels[_PRODUCT_LABEL])
    ]


def _mixed_and_default_nodes(
        default_gpus: str) -> List[kubernetes_utils.V1Node]:
    return [
        _node('mixed-node', {
            _MIG_STRATEGY_LABEL: 'mixed',
            _PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'
        }, {'nvidia.com/gpu': '1'}),
        _node('default-node', {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'},
              {'nvidia.com/gpu': default_gpus}),
    ]


@pytest.fixture
def mixed_whole_source():
    plugin_extensions.AcceleratorSource.register(_list_mixed_whole)
    yield
    plugin_extensions.AcceleratorSource.unregister()


@pytest.mark.parametrize('acc_count,default_gpus,expected_count', [
    (1, '8', 1),
    (2, '8', None),
    (2, '1', 2),
])
def test_resolve_leaves_whole_request_to_default_nodes_that_fit(
        mixed_whole_source, acc_count, default_gpus, expected_count):
    del mixed_whole_source
    request = kubernetes_utils.resolve_accelerator_request(
        _CONTEXT,
        'H100',
        acc_count,
        nodes=_mixed_and_default_nodes(default_gpus))
    assert (request.count if request else None) == expected_count


def test_filter_nodes_falls_back_to_default_nodes(mixed_whole_source):
    del mixed_whole_source
    nodes = _mixed_and_default_nodes('8')
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=nodes), mock.patch.object(
                               kubernetes_utils,
                               'get_accelerator_label_key_values',
                               return_value=(_PRODUCT_LABEL,
                                             ['NVIDIA-H100-80GB-HBM3'
                                             ], None, None)):
        result = kubernetes_utils._filter_nodes_by_accelerator(
            _CONTEXT, nodes, 'H100', 2)
    assert [n.metadata.name for n in result.candidate_nodes] == ['default-node']


def test_resolve_keeps_whole_request_when_only_other_default_gpus_fit(
        mixed_whole_source):
    del mixed_whole_source
    nodes = [
        _mixed_and_default_nodes('8')[0],
        _node('a100-node', {_PRODUCT_LABEL: 'NVIDIA-A100-SXM4-80GB'},
              {'nvidia.com/gpu': '8'}),
    ]
    request = kubernetes_utils.resolve_accelerator_request(_CONTEXT,
                                                           'H100',
                                                           2,
                                                           nodes=nodes)
    assert request is not None
    assert request.count == 2
    assert request.label_values == ['NVIDIA-H100-80GB-HBM3']


@pytest.mark.parametrize('autoscaler,expected_count', [(None, 2),
                                                       ('karpenter', None)])
def test_resolve_leaves_whole_request_to_autoscaler(mixed_whole_source,
                                                    autoscaler, expected_count):
    del mixed_whole_source
    with mock.patch.object(kubernetes_utils.skypilot_config,
                           'get_effective_region_config',
                           return_value=autoscaler):
        request = kubernetes_utils.resolve_accelerator_request(
            _CONTEXT, 'H100', 2, nodes=_mixed_and_default_nodes('8')[:1])
    assert (request.count if request else None) == expected_count


def test_default_label_values_skip_source_nodes(mixed_whole_source):
    del mixed_whole_source
    nodes = [
        _mixed_and_default_nodes('8')[0],
        _node('default-node', {_PRODUCT_LABEL: 'NVIDIA-H100-NVL'},
              {'nvidia.com/gpu': '8'}),
    ]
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
        result = kubernetes_utils.get_accelerator_label_key_values(
            _CONTEXT, 'H100', 2)
    assert result == (_PRODUCT_LABEL, ['NVIDIA-H100-NVL'], None, None)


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


def test_resolve_does_not_leave_slice_request_to_default_nodes():
    nodes = [
        _node(
            'single-node', {
                _MIG_STRATEGY_LABEL: 'single',
                _PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3-MIG-1g.10gb'
            }, {'nvidia.com/gpu': '1'}),
        _node('default-node', {_PRODUCT_LABEL: 'NVIDIA-H100-80GB-HBM3'},
              {'nvidia.com/gpu': '8'}),
    ]
    plugin_extensions.AcceleratorSource.register(_list_single_slice)
    try:
        request = kubernetes_utils.resolve_accelerator_request(
            _CONTEXT, 'H100-80GB-MIG-1g.10gb', 2, nodes=nodes)
    finally:
        plugin_extensions.AcceleratorSource.unregister()
    assert request is not None
    assert request.name == 'H100-80GB-MIG-1g.10gb'
    assert request.count == 2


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
