"""Tests for the tolerations of the extended resources a pod requests."""
import pytest

from sky.provision.kubernetes import instance


def _toleration(key: str):
    return {'key': key, 'operator': 'Exists', 'effect': 'NoSchedule'}


@pytest.mark.parametrize(
    'limits,existing,expected',
    [
        # A custom accelerator resource is tolerated.
        ({
            'example.com/accel': 1
        }, [], [_toleration('example.com/accel')]),
        ({
            'example.com/accel': '2'
        }, [], [_toleration('example.com/accel')]),
        # Plain resources have no domain prefix and are never tolerated.
        ({
            'cpu': '4',
            'memory': '16G'
        }, [], []),
        # A zero request is not a request.
        ({
            'example.com/accel': 0
        }, [], []),
        # A key an existing toleration names is not tolerated twice,
        # whatever that toleration's effect or operator.
        ({
            'nvidia.com/gpu': 8
        }, [_toleration('nvidia.com/gpu')], []),
        ({
            'example.com/accel': 1
        }, [{
            'key': 'example.com/accel',
            'operator': 'Equal',
            'value': 'present',
            'effect': 'NoSchedule'
        }], []),
        # Each requested extended resource gets its own toleration, in a
        # stable order.
        ({
            'example.com/b': 1,
            'example.com/a': 1,
            'cpu': '1'
        }, [], [_toleration('example.com/a'),
                _toleration('example.com/b')]),
    ])
def test_extended_resource_tolerations(limits, existing, expected):
    assert instance._extended_resource_tolerations(limits, existing) == expected


def test_extended_resource_tolerations_ignores_malformed_existing():
    assert instance._extended_resource_tolerations(
        {'example.com/accel': 1},
        ['not-a-dict']) == [_toleration('example.com/accel')]
