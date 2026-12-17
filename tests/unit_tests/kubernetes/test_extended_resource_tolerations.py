"""Tests for the tolerations of the extended resources a pod requests."""
from typing import Any, Dict, List

import pytest

from sky.provision.kubernetes import instance


def _toleration(key: str) -> Dict[str, str]:
    return {'key': key, 'operator': 'Exists', 'effect': 'NoSchedule'}


def _spec(*limits: Dict[str, Any],
          init: Any = None,
          field: str = 'limits') -> Dict[str, Any]:
    spec: Dict[str, Any] = {
        'containers': [{
            'name': f'c{i}',
            'resources': {
                field: lim
            }
        } for i, lim in enumerate(limits)]
    }
    if init is not None:
        spec['initContainers'] = [{'name': 'init', 'resources': init}]
    return spec


@pytest.mark.parametrize(
    'spec,existing,expected',
    [
        # A custom accelerator resource is tolerated.
        (_spec({'example.com/accel': 1
               }), [], [_toleration('example.com/accel')]),
        (_spec({'example.com/accel': '2'
               }), [], [_toleration('example.com/accel')]),
        # Requests count as well as limits.
        (_spec({'example.com/accel': 1},
               field='requests'), [], [_toleration('example.com/accel')]),
        # Plain resources have no domain prefix and are never tolerated.
        (_spec({
            'cpu': '4',
            'memory': '16G'
        }), [], []),
        # A zero request is not a request.
        (_spec({'example.com/accel': 0}), [], []),
        # Zero, with or without a unit, and invalid quantities are not
        # requests.
        (_spec({
            'example.com/a': '0m',
            'example.com/b': '0Gi',
            'example.com/c': 'abc'
        }), [], []),
        (_spec({'cpu': '1'}, {'rdma/ib': '0m'},
               init={'limits': {
                   'example.com/accel': '0'
               }}), [], []),
        # The TPU key keeps its own toleration, which matches GKE's taint
        # value.
        (_spec({'google.com/tpu': 4}), [], []),
        # A GPU key the pod already tolerates gets no second toleration...
        (_spec({
            'nvidia.com/gpu': 8,
            'aws.amazon.com/neuron': 1
        }),
         [_toleration('nvidia.com/gpu'),
          _toleration('aws.amazon.com/neuron')], []),
        # ...but one other than the context's default GPU key, which core
        # tolerates, does.
        (_spec({'nvidia.com/gpu': 1}), [_toleration('amd.com/gpu')
                                       ], [_toleration('nvidia.com/gpu')]),
        # A resource only a sidecar or an init container requests.
        (_spec({'cpu': '1'}, {'rdma/ib': 1}), [], [_toleration('rdma/ib')]),
        (_spec({'cpu': '1'}, init={'limits': {
            'example.com/accel': 1
        }}), [], [_toleration('example.com/accel')]),
        # Each requested extended resource gets one toleration, in a stable
        # order.
        (_spec({
            'example.com/b': 1,
            'example.com/a': 1
        }, {'example.com/a': 1}), [],
         [_toleration('example.com/a'),
          _toleration('example.com/b')]),
    ])
def test_extended_resource_tolerations(spec: Dict[str,
                                                  Any], existing: List[Any],
                                       expected: List[Dict[str, str]]):
    assert instance._extended_resource_tolerations(spec, existing) == expected


@pytest.mark.parametrize(
    'existing,added',
    [
        # Already tolerated: the same key, or every key, with Exists.
        ([_toleration('example.com/accel')], False),
        ([{
            'key': 'example.com/accel',
            'operator': 'Exists'
        }], False),
        ([{
            'operator': 'Exists'
        }], False),
        # Not tolerated for every NoSchedule taint of the key: another
        # effect, or a single value.
        ([{
            'key': 'example.com/accel',
            'operator': 'Exists',
            'effect': 'NoExecute'
        }], True),
        ([{
            'key': 'example.com/accel',
            'operator': 'Equal',
            'value': 'present',
            'effect': 'NoSchedule'
        }], True),
        ([_toleration('example.com/other')], True),
        (['not-a-dict'], True),
    ])
def test_extended_resource_tolerations_with_existing(existing: List[Any],
                                                     added: bool):
    tolerations = instance._extended_resource_tolerations(
        _spec({'example.com/accel': 1}), existing)
    assert tolerations == ([_toleration('example.com/accel')] if added else [])
