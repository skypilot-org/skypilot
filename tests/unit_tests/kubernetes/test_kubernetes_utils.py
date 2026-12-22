"""Tests for Kubernetes utils.

"""

import collections
import copy
import datetime
import os
import re
import subprocess
import tempfile
from typing import Optional
import unittest
from unittest import mock
from unittest.mock import call
from unittest.mock import patch

import kubernetes
import pytest
import urllib3
import yaml

from sky import exceptions
from sky import models
from sky import skypilot_config
from sky.adaptors import kubernetes as kubernetes_adaptor
from sky.catalog import kubernetes_catalog
from sky.clouds import kubernetes as kubernetes_cloud
from sky.provision.kubernetes import api_errors
from sky.provision.kubernetes import constants as k8s_constants
from sky.provision.kubernetes import utils
from sky.skylet import constants
from sky.utils import annotations
from sky.utils import config_utils

pytestmark = pytest.mark.usefixtures('kube_reads_via_client')


# Test for exception on permanent errors like 401 (Unauthorized)
def test_get_kubernetes_nodes():
    with patch('sky.provision.kubernetes.utils.kubernetes.api_client'
              ) as mock_api_client:
        # Only call_api(), as before v37, so the read raises the 401 itself.
        mock_api_client.return_value = mock.Mock(spec=['call_api'])
        mock_api_client.return_value.call_api.side_effect = kubernetes.client.rest.ApiException(
            status=401)
        with pytest.raises(exceptions.KubeAPIUnreachableError):
            utils.get_kubernetes_nodes(context='test')


@pytest.fixture
def unreachable_checks(monkeypatch):
    checks = []
    monkeypatch.setattr(utils, '_CONTEXT_UNREACHABLE_CHECKS', checks)
    return checks


def _proxy_down(context):
    return 'proxy is down' if context == 'down' else None


def _api_call_recorder():
    calls = []

    @utils._retry_on_error()
    def list_things(*, context):
        calls.append(context)
        if context == 'flaky' and len(calls) == 1:
            raise kubernetes.client.rest.ApiException(status=503)
        return ['thing']

    return list_things, calls


def test_known_unreachable_context_fails_at_once(unreachable_checks):
    utils.register_context_unreachable_check(_proxy_down)
    list_things, calls = _api_call_recorder()
    with patch('sky.provision.kubernetes.utils.time.sleep') as mock_sleep:
        with pytest.raises(exceptions.KubeAPIUnreachableError,
                           match="'down' is unreachable: proxy is down"):
            list_things(context='down')
    assert calls == []
    mock_sleep.assert_not_called()


def test_call_without_context_is_attempted(unreachable_checks, monkeypatch):
    utils.register_context_unreachable_check(_proxy_down)
    monkeypatch.setattr(utils, 'get_current_kube_config_context_name',
                        lambda: 'down')
    list_things, calls = _api_call_recorder()
    assert list_things(context=None) == ['thing']
    assert calls == [None]


def test_other_contexts_are_still_retried(unreachable_checks):
    utils.register_context_unreachable_check(_proxy_down)
    list_things, calls = _api_call_recorder()
    with patch('sky.provision.kubernetes.utils.time.sleep') as mock_sleep:
        assert list_things(context='flaky') == ['thing']
    assert calls == ['flaky', 'flaky']
    mock_sleep.assert_called_once()


def test_failing_unreachable_check_is_skipped(unreachable_checks):

    def broken_check(context):
        raise RuntimeError('state unavailable')

    utils.register_context_unreachable_check(broken_check)
    list_things, calls = _api_call_recorder()
    assert list_things(context='down') == ['thing']
    assert calls == ['down']


def test_register_context_unreachable_check_is_idempotent(unreachable_checks):

    def check(context):
        return None

    utils.register_context_unreachable_check(check)
    utils.register_context_unreachable_check(check)
    assert unreachable_checks == [check]


_NODE_TIMEOUT = (r'^Timed out when trying to get node info from Kubernetes '
                 r'cluster\. Please check')
_NODE_FAILED = (r'^Failed to communicate with Kubernetes cluster when trying '
                r'to get node info: .*')


@pytest.mark.parametrize('reason,expected', [
    (urllib3.exceptions.SSLError(
        '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed'),
     _NODE_FAILED + 'CERTIFICATE_VERIFY_FAILED'),
    (urllib3.exceptions.NewConnectionError(
        None, 'Connection refused'), _NODE_FAILED + 'Connection refused'),
    (urllib3.exceptions.ConnectTimeoutError('connect timed out'),
     _NODE_TIMEOUT),
    (urllib3.exceptions.ReadTimeoutError(None, '/api/v1/nodes',
                                         'read timed out'), _NODE_TIMEOUT),
    (urllib3.exceptions.ProxyError(
        'Unable to connect to proxy',
        urllib3.exceptions.ConnectTimeoutError('connect timed out')),
     _NODE_TIMEOUT),
    (urllib3.exceptions.ProxyError(
        'Unable to connect to proxy',
        urllib3.exceptions.NewConnectionError(
            None, 'Connection refused')), _NODE_FAILED + 'Connection refused'),
    (None, _NODE_TIMEOUT),
])
def test_unreachable_message_names_the_cause(unreachable_checks, reason,
                                             expected):
    """Only a timeout reads as one; other connect failures show the cause."""

    @utils._retry_on_error(resource_type='node')
    def list_nodes(*, context):
        raise urllib3.exceptions.MaxRetryError(None, '/api/v1/nodes', reason)

    with patch('sky.provision.kubernetes.utils.time.sleep'):
        with pytest.raises(exceptions.KubeAPIUnreachableError) as e:
            list_nodes(context='ctx')
    assert re.search(expected, str(e.value)), str(e.value)


def test_proxy_error_without_original_error_is_not_a_timeout():
    """urllib3 before 1.25 does not set `ProxyError.original_error`."""
    proxy_error = urllib3.exceptions.ProxyError(
        'Cannot connect to proxy.',
        urllib3.exceptions.ConnectTimeoutError('connect timed out'))
    del proxy_error.original_error
    assert not api_errors.is_timeout(
        urllib3.exceptions.MaxRetryError(None, '/api/v1/nodes', proxy_error))


@pytest.mark.parametrize('reason,expected', [
    (urllib3.exceptions.SSLError(
        '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed'),
     r'^Failed to communicate with the cluster: .*CERTIFICATE_VERIFY_FAILED'),
    (urllib3.exceptions.ConnectTimeoutError('connect timed out'),
     r'^Failed to communicate with the cluster - timeout\.'),
])
def test_check_credentials_names_the_cause(monkeypatch, reason, expected):
    """`sky check` reports a TLS failure as itself, not as a timeout."""
    monkeypatch.setattr(utils, 'get_namespace', lambda **_: 'default')
    core = mock.MagicMock()
    core.list_namespaced_pod.side_effect = urllib3.exceptions.MaxRetryError(
        None, '/api/v1/namespaces/default/pods', reason)
    monkeypatch.setattr(utils.reads, 'core_api', lambda *_, **__: core)
    ok, message = utils.check_credentials('ctx')
    assert not ok
    assert re.search(expected, message), message


@pytest.mark.parametrize('reason,expected', [
    (urllib3.exceptions.SSLError(
        '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed'),
     r'^Kubernetes API request failed: .*CERTIFICATE_VERIFY_FAILED.*'
     r'Please check'),
    (urllib3.exceptions.ReadTimeoutError(None, '/api/v1/pods',
                                         'read timed out'),
     r'^Timed out trying to get SkyPilot pods from Kubernetes cluster\. '
     r'Please check'),
])
def test_get_skypilot_pods_names_the_cause(monkeypatch, reason, expected):
    core = mock.MagicMock()
    core.list_pod_for_all_namespaces.side_effect = (
        urllib3.exceptions.MaxRetryError(None, '/api/v1/pods', reason))
    monkeypatch.setattr(utils.reads, 'core_api', lambda *_, **__: core)
    with pytest.raises(exceptions.ResourcesUnavailableError) as e:
        utils.get_skypilot_pods(context='ctx')
    assert re.search(expected, str(e.value)), str(e.value)


@pytest.mark.parametrize('status,headers,expected', [
    (500, None, True),
    (503, None, True),
    (429, None, True),
    (403, {
        'CF-RAY': '98b8076cfae4058d-IAD'
    }, True),
    (401, None, False),
    (403, None, False),
    (404, None, False),
    (400, None, False),
    (None, None, False),
])
def test_is_transient_api_error(status, headers, expected):
    error = kubernetes.client.rest.ApiException(status=status)
    error.headers = headers
    assert utils.is_transient_api_error(error) is expected


def test_is_transient_api_error_other_errors():
    assert utils.is_transient_api_error(kubernetes_adaptor.max_retry_error()(
        None, '/api/v1/nodes')) is True
    assert utils.is_transient_api_error(
        kubernetes_adaptor.config_exception()('invalid kubeconfig')) is False
    assert utils.is_transient_api_error(None) is False
    assert utils.is_transient_api_error(TimeoutError('timed out')) is False


def test_check_instance_fits_raises_when_unreachable():
    """An unreachable API is not reported as the GPU being absent."""
    instance_type = utils.KubernetesInstanceType.from_resources(
        4, 16, 1, 'H100').name
    with patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
               return_value=[]), \
            patch('sky.provision.kubernetes.utils.'
                  'get_accelerator_label_key_values',
                  side_effect=exceptions.KubeAPIUnreachableError('Timed out')):
        with pytest.raises(exceptions.KubeAPIUnreachableError):
            utils.check_instance_fits('ctx', instance_type)


def test_get_kubernetes_node_info_capacity_vs_allocatable():
    """A device-plugin withdrawal must be visible in the node info.

    When the device plugin marks devices unhealthy (e.g. after an XID error),
    kubelet keeps them in status.capacity but drops them from
    status.allocatable. `total` must report the physical count with
    allocatable alongside — deriving total from allocatable would shrink the
    node's reported size in lockstep with the failure, hiding it — and
    `accelerators_available` must be measured against allocatable so
    withdrawn devices never count as free.
    """
    node = mock.MagicMock()
    node.metadata.name = 'degraded-node'
    node.metadata.labels = {'skypilot.co/accelerator': 'h100'}
    node.status.capacity = {'nvidia.com/gpu': '8'}
    node.status.allocatable = {'nvidia.com/gpu': '5'}
    node.is_ready.return_value = True
    node.is_cordoned.return_value = False
    node.get_taints.return_value = []

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[node]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({'degraded-node': 3}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                    return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()

    info = node_info.node_info_dict['degraded-node']
    assert info.total['accelerator_count'] == 8
    assert info.total['accelerator_allocatable'] == 5
    # 5 allocatable - 3 requested; the 3 withdrawn devices are not free.
    assert info.free['accelerators_available'] == 2


def test_get_kubernetes_node_info_available_clamped_at_zero():
    """Pods admitted before a withdrawal can hold more devices than remain
    allocatable; available must clamp at 0 rather than go negative (a -1
    would collide with the no-permission sentinel)."""
    node = mock.MagicMock()
    node.metadata.name = 'fully-withdrawn'
    node.metadata.labels = {'skypilot.co/accelerator': 'h100'}
    node.status.capacity = {'nvidia.com/gpu': '8'}
    node.status.allocatable = {'nvidia.com/gpu': '0'}
    node.is_ready.return_value = True
    node.is_cordoned.return_value = False
    node.get_taints.return_value = []

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[node]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({'fully-withdrawn': 3}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                    return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()

    info = node_info.node_info_dict['fully-withdrawn']
    assert info.total['accelerator_count'] == 8
    assert info.total['accelerator_allocatable'] == 0
    assert info.free['accelerators_available'] == 0


def test_get_kubernetes_node_info():
    """Tests get_kubernetes_node_info function."""
    # Mock node and pod objects
    mock_gpu_node_1 = mock.MagicMock()
    mock_gpu_node_1.metadata.name = 'node-1'
    mock_gpu_node_1.metadata.labels = {
        'skypilot.co/accelerator': 'a100-80gb',
        'cloud.google.com/gke-accelerator-count': '4'
    }
    mock_gpu_node_1.status.allocatable = {'nvidia.com/gpu': '4'}
    mock_gpu_node_1.is_ready.return_value = True
    mock_gpu_node_1.is_cordoned.return_value = False
    mock_gpu_node_1.get_taints.return_value = []

    mock_gpu_node_2 = mock.MagicMock()
    mock_gpu_node_2.metadata.name = 'node-2'
    mock_gpu_node_2.metadata.labels = {
        'skypilot.co/accelerator': 'tpu-v4-podslice',
        'cloud.google.com/gke-accelerator-count': '8',
        'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
        'cloud.google.com/gke-tpu-topology': '2x4'
    }
    mock_gpu_node_2.status.allocatable = {'google.com/tpu': '8'}
    mock_gpu_node_2.is_ready.return_value = True
    mock_gpu_node_2.is_cordoned.return_value = False
    mock_gpu_node_2.get_taints.return_value = []

    mock_pod_1 = mock.MagicMock()
    mock_pod_1.spec.node_name = 'node-1'
    mock_pod_1.status.phase = 'Running'
    mock_pod_1.spec.containers = [
        mock.MagicMock(resources=mock.MagicMock(
            requests={'nvidia.com/gpu': '2'}))
    ]

    mock_pod_2 = mock.MagicMock()
    mock_pod_2.spec.node_name = 'node-2'
    mock_pod_2.status.phase = 'Running'
    mock_pod_2.spec.containers = [
        mock.MagicMock(resources=mock.MagicMock(
            requests={'google.com/tpu': '4'}))
    ]

    # Test case 1: Normal operation with GPU and TPU nodes
    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_gpu_node_1, mock_gpu_node_2]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({mock_gpu_node_1.metadata.name: 2, mock_gpu_node_2.metadata.name: 4}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                    return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 2
        assert node_info.node_info_dict[
            'node-1'].accelerator_type == 'A100-80GB'
        assert node_info.node_info_dict['node-1'].total[
            'accelerator_count'] == 4
        assert node_info.node_info_dict['node-1'].free[
            'accelerators_available'] == 2
        assert node_info.node_info_dict['node-2'].accelerator_type == (
            'TPU-V4-PODSLICE')
        assert node_info.node_info_dict['node-2'].total[
            'accelerator_count'] == 8
        assert node_info.node_info_dict['node-2'].free[
            'accelerators_available'] == 4

    # Test case 2: No permission to list pods
    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_gpu_node_1, mock_gpu_node_2]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   side_effect=utils.kubernetes.kubernetes.client.ApiException(
                       status=403)):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 2
        assert node_info.node_info_dict['node-1'].free[
            'accelerators_available'] == -1
        assert node_info.node_info_dict['node-2'].free[
            'accelerators_available'] == -1

    # Test case 3: Multi-host TPU node
    mock_tpu_node_1 = mock.MagicMock()
    mock_tpu_node_1.metadata.name = 'node-3'
    mock_tpu_node_1.metadata.labels = {
        'skypilot.co/accelerator': 'tpu-v4-podslice',
        'cloud.google.com/gke-accelerator-count': '4',
        'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
        'cloud.google.com/gke-tpu-topology': '4x4',
        'cloud.google.com/gke-tpu-node-pool-type': 'multi-host'
    }
    mock_tpu_node_1.status.allocatable = {'google.com/tpu': '4'}
    mock_tpu_node_1.is_ready.return_value = True
    mock_tpu_node_1.is_cordoned.return_value = False
    mock_tpu_node_1.get_taints.return_value = []

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_gpu_node_1, mock_tpu_node_1]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=(collections.defaultdict(int, {mock_gpu_node_1.metadata.name: 2}), {})):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        # A VM of a multi-host TPU slice is not listed per node.
        assert len(node_info.node_info_dict) == 1
        assert 'node-3' not in node_info.node_info_dict
        assert 'multi-host TPU slices are not listed' in node_info.hint

    # Test case 4: Empty cluster
    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({}, {})):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 0
        assert node_info.hint == ''

    # Test case 5: CPU-only nodes
    mock_cpu_node_1 = mock.MagicMock()
    mock_cpu_node_1.metadata.name = 'node-4'
    mock_cpu_node_1.metadata.labels = {}
    mock_cpu_node_1.status.allocatable = {'cpu': '4', 'memory': '16Gi'}
    mock_cpu_node_1.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.1')
    ]
    mock_cpu_node_1.is_ready.return_value = True
    mock_cpu_node_1.is_cordoned.return_value = False
    mock_cpu_node_1.get_taints.return_value = []

    mock_cpu_node_2 = mock.MagicMock()
    mock_cpu_node_2.metadata.name = 'node-5'
    mock_cpu_node_2.metadata.labels = {}
    mock_cpu_node_2.status.allocatable = {'cpu': '8', 'memory': '32Gi'}
    mock_cpu_node_2.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.2')
    ]
    mock_cpu_node_2.is_ready.return_value = True
    mock_cpu_node_2.is_cordoned.return_value = False
    mock_cpu_node_2.get_taints.return_value = []

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_cpu_node_1, mock_cpu_node_2]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({}, {})) as mock_get_allocated_resources:
        node_info = utils.get_kubernetes_node_info()

        mock_get_allocated_resources.assert_called_once()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 2
        assert node_info.node_info_dict['node-4'].accelerator_type is None
        assert node_info.node_info_dict['node-4'].total[
            'accelerator_count'] == 0
        assert node_info.node_info_dict['node-4'].free[
            'accelerators_available'] == 0
        assert node_info.node_info_dict['node-5'].total[
            'accelerator_count'] == 0
        assert node_info.node_info_dict['node-5'].free[
            'accelerators_available'] == 0

    # Test case 6: Mixed CPU and GPU nodes
    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_cpu_node_1, mock_gpu_node_1]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({mock_gpu_node_1.metadata.name: 2}, {})) as mock_get_allocated_resources, \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()

        mock_get_allocated_resources.assert_called_once()
        assert len(node_info.node_info_dict) == 2
        # CPU node should have 0 accelerators
        assert node_info.node_info_dict['node-4'].total[
            'accelerator_count'] == 0
        assert node_info.node_info_dict['node-4'].free[
            'accelerators_available'] == 0
        # GPU node should have correct allocation
        assert node_info.node_info_dict['node-1'].total[
            'accelerator_count'] == 4
        assert node_info.node_info_dict['node-1'].free[
            'accelerators_available'] == 2

    # Test case 7: Cordoned node
    mock_cordoned_node = mock.MagicMock()
    mock_cordoned_node.metadata.name = 'node-cordoned'
    mock_cordoned_node.metadata.labels = {
        'skypilot.co/accelerator': 'a100-80gb',
        'cloud.google.com/gke-accelerator-count': '4'
    }
    mock_cordoned_node.status.allocatable = {'nvidia.com/gpu': '4'}
    mock_cordoned_node.status.capacity = {'cpu': '8', 'memory': '32Gi'}
    mock_cordoned_node.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.10')
    ]
    mock_cordoned_node.spec.unschedulable = True
    mock_cordoned_node.spec.taints = [
        mock.MagicMock(key='node.kubernetes.io/unschedulable',
                       value=None,
                       effect='NoSchedule')
    ]
    mock_cordoned_node.is_ready.return_value = True
    mock_cordoned_node.is_cordoned.return_value = True
    mock_cordoned_node.get_taints.return_value = []

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_cordoned_node]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({mock_cordoned_node.metadata.name: 2}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 1
        assert node_info.node_info_dict['node-cordoned'].is_cordoned is True
        assert node_info.node_info_dict['node-cordoned'].taints == []

    # Test case 8: Node with custom taints (no cordon)
    mock_tainted_node = mock.MagicMock()
    mock_tainted_node.metadata.name = 'node-tainted'
    mock_tainted_node.metadata.labels = {
        'skypilot.co/accelerator': 'v100',
        'cloud.google.com/gke-accelerator-count': '2'
    }
    mock_tainted_node.status.allocatable = {'nvidia.com/gpu': '2'}
    mock_tainted_node.status.capacity = {'cpu': '4', 'memory': '16Gi'}
    mock_tainted_node.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.11')
    ]
    mock_tainted_node.spec.unschedulable = False
    mock_tainted_node.spec.taints = [
        mock.MagicMock(key='dedicated', value='gpu', effect='NoSchedule'),
        mock.MagicMock(key='gpu-type', value='v100', effect='NoExecute')
    ]
    mock_tainted_node.is_ready.return_value = True
    mock_tainted_node.is_cordoned.return_value = False
    mock_tainted_node.get_taints.return_value = [{
        'key': 'dedicated',
        'value': 'gpu',
        'effect': 'NoSchedule'
    }, {
        'key': 'gpu-type',
        'value': 'v100',
        'effect': 'NoExecute'
    }]

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_tainted_node]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({mock_tainted_node.metadata.name: 1}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 1
        assert node_info.node_info_dict['node-tainted'].is_cordoned is False
        assert len(node_info.node_info_dict['node-tainted'].taints) == 2
        assert node_info.node_info_dict['node-tainted'].taints[0] == {
            'key': 'dedicated',
            'value': 'gpu',
            'effect': 'NoSchedule'
        }
        assert node_info.node_info_dict['node-tainted'].taints[1] == {
            'key': 'gpu-type',
            'value': 'v100',
            'effect': 'NoExecute'
        }

    # Test case 9: Cordoned node with additional custom taints
    mock_cordoned_and_tainted = mock.MagicMock()
    mock_cordoned_and_tainted.metadata.name = 'node-cordoned-and-tainted'
    mock_cordoned_and_tainted.metadata.labels = {
        'skypilot.co/accelerator': 't4',
        'cloud.google.com/gke-accelerator-count': '1'
    }
    mock_cordoned_and_tainted.status.allocatable = {'nvidia.com/gpu': '1'}
    mock_cordoned_and_tainted.status.capacity = {'cpu': '2', 'memory': '8Gi'}
    mock_cordoned_and_tainted.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.12')
    ]
    mock_cordoned_and_tainted.spec.unschedulable = True
    mock_cordoned_and_tainted.spec.taints = [
        mock.MagicMock(key='node.kubernetes.io/unschedulable',
                       value=None,
                       effect='NoSchedule'),
        mock.MagicMock(key='maintenance', value='true', effect='NoSchedule')
    ]
    mock_cordoned_and_tainted.is_ready.return_value = True
    mock_cordoned_and_tainted.is_cordoned.return_value = True
    mock_cordoned_and_tainted.get_taints.return_value = [{
        'key': 'maintenance',
        'value': 'true',
        'effect': 'NoSchedule'
    }]

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_cordoned_and_tainted]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({mock_cordoned_and_tainted.metadata.name: 0}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 1
        assert node_info.node_info_dict[
            'node-cordoned-and-tainted'].is_cordoned is True
        # Should only return non-cordon taints
        assert len(
            node_info.node_info_dict['node-cordoned-and-tainted'].taints) == 1
        assert node_info.node_info_dict['node-cordoned-and-tainted'].taints[
            0] == {
                'key': 'maintenance',
                'value': 'true',
                'effect': 'NoSchedule'
            }

    # Test case 10: CPU-only node with cordoned status
    mock_cpu_cordoned = mock.MagicMock()
    mock_cpu_cordoned.metadata.name = 'node-cpu-cordoned'
    mock_cpu_cordoned.metadata.labels = {}
    mock_cpu_cordoned.status.allocatable = {'cpu': '4', 'memory': '16Gi'}
    mock_cpu_cordoned.status.capacity = {'cpu': '4', 'memory': '16Gi'}
    mock_cpu_cordoned.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.13')
    ]
    mock_cpu_cordoned.spec.unschedulable = True
    mock_cpu_cordoned.spec.taints = [
        mock.MagicMock(key='node.kubernetes.io/unschedulable',
                       value=None,
                       effect='NoSchedule')
    ]
    mock_cpu_cordoned.is_ready.return_value = True
    mock_cpu_cordoned.is_cordoned.return_value = True
    mock_cpu_cordoned.get_taints.return_value = []

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_cpu_cordoned]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({}, {})):
        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 1
        assert node_info.node_info_dict['node-cpu-cordoned'].is_cordoned is True
        assert node_info.node_info_dict['node-cpu-cordoned'].taints == []
        assert node_info.node_info_dict['node-cpu-cordoned'].total[
            'accelerator_count'] == 0


def test_kube_context_names_are_parsed_again_only_on_change(
        tmp_path, monkeypatch):

    def kubeconfig(*names):
        return yaml.safe_dump({
            'apiVersion': 'v1',
            'kind': 'Config',
            'current-context': names[0],
            'clusters': [{
                'name': 'c',
                'cluster': {
                    'server': 'https://127.0.0.1:6443'
                }
            }],
            'users': [{
                'name': 'u',
                'user': {}
            }],
            'contexts': [{
                'name': n,
                'context': {
                    'cluster': 'c',
                    'user': 'u'
                }
            } for n in names],
        })

    first = tmp_path / 'a.yaml'
    first.write_text(kubeconfig('ctx-a'))
    monkeypatch.setenv('KUBECONFIG', str(first))
    monkeypatch.setattr(utils, 'is_incluster_config_available', lambda: False)
    parses = []
    config = utils.kubernetes.kubernetes.config
    real = config.list_kube_config_contexts
    monkeypatch.setattr(config, 'list_kube_config_contexts',
                        lambda path: parses.append(1) or real(path))

    assert utils.get_all_kube_context_names() == ['ctx-a']
    assert utils.get_all_kube_context_names() == ['ctx-a']
    assert len(parses) == 1
    # Rewritten in place.
    first.write_text(kubeconfig('ctx-a', 'ctx-b'))
    assert utils.get_all_kube_context_names() == ['ctx-a', 'ctx-b']
    # Replaced atomically, as uploads do.
    replacement = tmp_path / 'a.tmp'
    replacement.write_text(kubeconfig('ctx-c', 'ctx-d'))
    os.replace(replacement, first)
    assert utils.get_all_kube_context_names() == ['ctx-c', 'ctx-d']
    # Same size, mtime put back (as `cp -p` does), all in one timestamp tick.
    st = os.stat(first)
    first.write_text(kubeconfig('ctx-x', 'ctx-y'))
    assert os.stat(first).st_size == st.st_size
    os.utime(first, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert utils.get_all_kube_context_names() == ['ctx-x', 'ctx-y']
    # Another file on KUBECONFIG.
    second = tmp_path / 'b.yaml'
    second.write_text(kubeconfig('ctx-e'))
    monkeypatch.setenv('KUBECONFIG', f'{first}:{second}')
    assert utils.get_all_kube_context_names() == ['ctx-x', 'ctx-y', 'ctx-e']
    assert len(parses) == 5
    # The caller's list is its own.
    utils.get_all_kube_context_names().append('mutated')
    assert utils.get_all_kube_context_names() == ['ctx-x', 'ctx-y', 'ctx-e']


def _kubeconfig_with(*names):
    return yaml.safe_dump({
        'apiVersion': 'v1',
        'kind': 'Config',
        'current-context': names[0],
        'clusters': [{
            'name': 'c',
            'cluster': {
                'server': 'https://127.0.0.1:6443'
            }
        }],
        'users': [{
            'name': 'u',
            'user': {}
        }],
        'contexts': [{
            'name': n,
            'context': {
                'cluster': 'c',
                'user': 'u'
            }
        } for n in names],
    })


def _context_names():
    contexts, _ = kubernetes_adaptor.list_kube_config_contexts()
    return [c['name'] for c in contexts]


def test_kube_config_contexts_are_copies(tmp_path, monkeypatch):
    path = tmp_path / 'kubeconfig'
    path.write_text(_kubeconfig_with('ctx-a'))
    monkeypatch.setenv('KUBECONFIG', str(path))
    contexts, current = kubernetes_adaptor.list_kube_config_contexts()
    contexts[0]['context']['user'] = 'mutated'
    current['name'] = 'mutated'
    contexts, current = kubernetes_adaptor.list_kube_config_contexts()
    assert contexts[0]['context']['user'] == 'u'
    assert current['name'] == 'ctx-a'


@pytest.mark.parametrize('kubeconfig', [None, 'no-current-context'])
def test_unusable_kubeconfig_raises_on_every_call(tmp_path, monkeypatch,
                                                  kubeconfig):
    path = tmp_path / 'kubeconfig'
    if kubeconfig is not None:
        content = yaml.safe_load(_kubeconfig_with('ctx-a'))
        content['current-context'] = ''
        path.write_text(yaml.safe_dump(content))
    monkeypatch.setenv('KUBECONFIG', str(path))
    config = kubernetes.config
    real = config.list_kube_config_contexts
    parses = []
    monkeypatch.setattr(config, 'list_kube_config_contexts',
                        lambda p: parses.append(1) or real(p))
    raised = []
    for _ in range(2):
        with pytest.raises(config.config_exception.ConfigException) as e:
            kubernetes_adaptor.list_kube_config_contexts()
        raised.append(e.value)
    assert len(parses) == 1
    # A fresh exception each time, so tracebacks do not pile up on one.
    assert raised[0] is not raised[1]
    # The in-cluster fallback depends on the exception.
    monkeypatch.setattr(utils, 'is_incluster_config_available', lambda: True)
    monkeypatch.setattr(utils.kubernetes, 'in_cluster_context_name',
                        lambda: 'in-cluster')
    assert utils.get_current_kube_config_context_name() == 'in-cluster'


def test_current_context_is_not_parsed_per_request(tmp_path, monkeypatch):
    path = tmp_path / 'kubeconfig'
    path.write_text(_kubeconfig_with('ctx-a', 'ctx-b'))
    monkeypatch.setenv('KUBECONFIG', str(path))
    config = kubernetes.config
    real = config.list_kube_config_contexts
    parses = []
    monkeypatch.setattr(config, 'list_kube_config_contexts',
                        lambda p: parses.append(1) or real(p))
    for _ in range(3):
        # What a sync handler's config refresh does on every request.
        annotations.clear_request_level_cache()
        assert utils.get_current_kube_config_context_name() == 'ctx-a'
    assert len(parses) == 1


def test_cached_config_exception_keeps_nothing_alive(tmp_path, monkeypatch):
    monkeypatch.setenv('KUBECONFIG', str(tmp_path / 'missing'))
    config = kubernetes.config
    real = config.list_kube_config_contexts

    def parse_while_handling_another_error(path):
        try:
            raise ValueError('unrelated')
        except ValueError:
            return real(path)

    monkeypatch.setattr(config, 'list_kube_config_contexts',
                        parse_while_handling_another_error)
    with pytest.raises(config.config_exception.ConfigException):
        kubernetes_adaptor.list_kube_config_contexts()
    # pylint: disable-next=protected-access
    (cached,) = kubernetes_adaptor._contexts_cache.values()
    assert cached.__traceback__ is None
    assert cached.__context__ is None


@pytest.mark.parametrize('changed_to', ['a:b', 'a'])
def test_kubeconfig_env_change_after_fingerprint(tmp_path, monkeypatch,
                                                 changed_to):
    a = tmp_path / 'a.yaml'
    a.write_text(_kubeconfig_with('ctx-a'))
    b = tmp_path / 'b.yaml'
    b.write_text(_kubeconfig_with('ctx-b'))
    paths = {'a': str(a), 'a:b': f'{a}:{b}'}
    before = 'a' if changed_to == 'a:b' else 'a:b'
    monkeypatch.setenv('KUBECONFIG', paths[before])
    real = kubernetes_adaptor._fingerprint  # pylint: disable=protected-access

    def fingerprint_then_change_env(config_file):
        result = real(config_file)
        os.environ['KUBECONFIG'] = paths[changed_to]
        return result

    monkeypatch.setattr(kubernetes_adaptor, '_fingerprint',
                        fingerprint_then_change_env)
    _context_names()
    monkeypatch.setattr(kubernetes_adaptor, '_fingerprint', real)
    # Whatever was stored, each value of KUBECONFIG gets its own contexts.
    want = {'a': ['ctx-a'], 'a:b': ['ctx-a', 'ctx-b']}
    for key in (before, changed_to, before):
        monkeypatch.setenv('KUBECONFIG', paths[key])
        assert _context_names() == want[key]


def test_kubeconfig_rewritten_during_parse_then_reverted(tmp_path, monkeypatch):
    path = tmp_path / 'kubeconfig'
    path.write_text(_kubeconfig_with('ctx-a'))
    monkeypatch.setenv('KUBECONFIG', str(path))
    config = kubernetes.config
    real = config.list_kube_config_contexts

    def parse_a_rewrite(config_file):
        path.write_text(_kubeconfig_with('ctx-b'))
        return real(config_file)

    monkeypatch.setattr(config, 'list_kube_config_contexts', parse_a_rewrite)
    assert _context_names() == ['ctx-b']
    monkeypatch.setattr(config, 'list_kube_config_contexts', real)
    path.write_text(_kubeconfig_with('ctx-a'))
    assert _context_names() == ['ctx-a']


def test_in_cluster_context_name_is_checked_on_every_call(
        tmp_path, monkeypatch):
    path = tmp_path / 'kubeconfig'
    path.write_text(
        yaml.safe_dump({
            'apiVersion': 'v1',
            'kind': 'Config',
            'current-context': 'ctx-a',
            'clusters': [{
                'name': 'c',
                'cluster': {
                    'server': 'https://127.0.0.1:6443'
                }
            }],
            'users': [{
                'name': 'u',
                'user': {}
            }],
            'contexts': [{
                'name': 'ctx-a',
                'context': {
                    'cluster': 'c',
                    'user': 'u'
                }
            }],
        }))
    monkeypatch.setenv('KUBECONFIG', str(path))
    in_cluster = [True]
    monkeypatch.setattr(utils, 'is_incluster_config_available',
                        lambda: in_cluster[0])
    monkeypatch.setattr(utils.kubernetes, 'in_cluster_context_name',
                        lambda: 'in-cluster')
    # Appended to the caller's copy: never accumulates in the cache.
    assert utils.get_all_kube_context_names() == ['ctx-a', 'in-cluster']
    assert utils.get_all_kube_context_names() == ['ctx-a', 'in-cluster']
    in_cluster[0] = False
    assert utils.get_all_kube_context_names() == ['ctx-a']


def test_get_all_kube_context_names():
    """Tests get_all_kube_context_names function with KUBECONFIG env var."""
    mock_contexts = [{
        'name': 'context1'
    }, {
        'name': 'context2'
    }, {
        'name': 'context3'
    }]
    mock_current_context = {'name': 'context1'}

    with patch('sky.provision.kubernetes.utils.kubernetes.'
               'list_kube_config_contexts',
               return_value=(mock_contexts, mock_current_context)), \
         patch('sky.provision.kubernetes.utils.is_incluster_config_available',
               return_value=False):
        context_names = utils.get_all_kube_context_names()
        assert context_names == ['context1', 'context2', 'context3']

    with patch('sky.provision.kubernetes.utils.kubernetes.'
               'list_kube_config_contexts',
               return_value=(mock_contexts, mock_current_context)), \
         patch('sky.provision.kubernetes.utils.is_incluster_config_available',
               return_value=True), \
         patch('sky.provision.kubernetes.utils.kubernetes.'
               'in_cluster_context_name',
               return_value='in-cluster'):
        context_names = utils.get_all_kube_context_names()
        assert context_names == [
            'context1', 'context2', 'context3', 'in-cluster'
        ]

    with patch('sky.provision.kubernetes.utils.kubernetes.'
               'list_kube_config_contexts',
               side_effect=utils.kubernetes.kubernetes.config.
               config_exception.ConfigException()), \
         patch('sky.provision.kubernetes.utils.is_incluster_config_available',
               return_value=True), \
         patch('sky.provision.kubernetes.utils.kubernetes.'
               'in_cluster_context_name',
               return_value='in-cluster'):
        context_names = utils.get_all_kube_context_names()
        assert context_names == ['in-cluster']

    with patch('sky.provision.kubernetes.utils.kubernetes.'
               'list_kube_config_contexts',
               side_effect=utils.kubernetes.kubernetes.config.
               config_exception.ConfigException()), \
         patch('sky.provision.kubernetes.utils.is_incluster_config_available',
               return_value=False):
        context_names = utils.get_all_kube_context_names()
        assert context_names == []

    # Verify latest KUBECONFIG env var is used
    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml',
                                     delete=False) as f1, \
         tempfile.NamedTemporaryFile(mode='w', suffix='.yaml',
                                     delete=False) as f2:

        # Write different kubeconfig content to each file
        kubeconfig1_content = """
apiVersion: v1
kind: Config
contexts:
- name: old-context
  context:
    cluster: old-cluster
    user: old-user
current-context: old-context
clusters:
- name: old-cluster
  cluster:
    server: https://old-server
users:
- name: old-user
  user: {}
"""
        kubeconfig2_content = """
apiVersion: v1
kind: Config
contexts:
- name: new-context
  context:
    cluster: new-cluster
    user: new-user
current-context: new-context
clusters:
- name: new-cluster
  cluster:
    server: https://new-server
users:
- name: new-user
  user: {}
"""
        f1.write(kubeconfig1_content)
        f1.flush()
        f2.write(kubeconfig2_content)
        f2.flush()

        try:
            # Mock the kubernetes module to use actual file loading
            with patch(
                    'sky.provision.kubernetes.utils.'
                    'is_incluster_config_available',
                    return_value=False):

                # Set KUBECONFIG to first file
                with patch.dict(os.environ, {'KUBECONFIG': f1.name}):
                    # Mock the kubernetes.list_kube_config_contexts to read
                    # from the actual file
                    with patch('sky.provision.kubernetes.utils.kubernetes.'
                               'list_kube_config_contexts') as mock_list:
                        # Simulate reading from first kubeconfig
                        mock_list.return_value = ([{
                            'name': 'old-context'
                        }], {
                            'name': 'old-context'
                        })
                        context_names = utils.get_all_kube_context_names()
                        assert context_names == ['old-context']
                        # Verify the function was called (indicating it tried
                        # to read config)
                        mock_list.assert_called_once()

                # Change KUBECONFIG to second file
                with patch.dict(os.environ, {'KUBECONFIG': f2.name}):
                    with patch('sky.provision.kubernetes.utils.kubernetes.'
                               'list_kube_config_contexts') as mock_list:
                        # Simulate reading from second kubeconfig
                        mock_list.return_value = ([{
                            'name': 'new-context'
                        }], {
                            'name': 'new-context'
                        })
                        context_names = utils.get_all_kube_context_names()
                        assert context_names == ['new-context']
                        mock_list.assert_called_once()

        finally:
            # Clean up temporary files
            os.unlink(f1.name)
            os.unlink(f2.name)


def test_detect_gpu_label_formatter_invalid_label_skip():
    """Tests that on finding a matching label, the
    detect_gpu_label_formatter method will skip if
    the label value is invalid."""

    # this is an invalid GKE gpu label
    valid, _ = utils.GKELabelFormatter.validate_label_value('H100_NVLINK_80GB')
    assert not valid

    # make node mocks with incorrect labels, as shown in
    # https://github.com/skypilot-org/skypilot/issues/5628
    mock_node = mock.MagicMock()
    mock_node.metadata.name = 'node'
    mock_node.metadata.labels = {
        'cloud.google.com/gke-accelerator': 'H100_NVLINK_80GB',
        'gpu.nvidia.com/class': 'H100_NVLINK_80GB',
        'gpu.nvidia.com/count': '8',
        'gpu.nvidia.com/model': 'H100_NVLINK_80GB',
        'gpu.nvidia.com/vram': '81'
    }

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                    return_value=[mock_node]):
        lf, _ = utils.detect_gpu_label_formatter('whatever')
        assert lf is not None
        assert isinstance(lf, utils.CoreWeaveLabelFormatter)
        utils.detect_gpu_label_formatter.cache_clear()


@pytest.mark.parametrize('accelerator', ['RTX-PRO-6000', 'RTXPRO6000'])
def test_gke_label_formatter_rtx_pro_6000(accelerator):
    """RTX PRO 6000 is labeled nvidia-rtx-pro-6000 in GKE, not
    nvidia-tesla-rtx-pro-6000."""
    assert utils.GKELabelFormatter.get_label_values(accelerator) == [
        'nvidia-rtx-pro-6000'
    ]
    assert utils.GKELabelFormatter.get_accelerator_from_label_value(
        'nvidia-rtx-pro-6000') == 'RTX-PRO-6000'


@pytest.mark.parametrize('accelerator', ['H100-MEGA', 'H100-MEGA-80GB'])
def test_gke_label_formatter_h100_mega(accelerator):
    """H100-MEGA (the GCP catalog name) is labeled nvidia-h100-mega-80gb in
    GKE, and the label maps back to the catalog name."""
    assert utils.GKELabelFormatter.get_label_values(accelerator) == [
        'nvidia-h100-mega-80gb'
    ]
    assert utils.GKELabelFormatter.get_accelerator_from_label_value(
        'nvidia-h100-mega-80gb') == 'H100-MEGA'


@pytest.mark.parametrize('accelerator', ['RTX-PRO-6000', 'RTXPRO6000'])
def test_get_accelerator_label_key_values_gke_rtx_pro_6000(accelerator):
    """Without an autoscaler, both RTX PRO 6000 names find a GKE node
    labeled nvidia-rtx-pro-6000."""
    label_key = utils.GKELabelFormatter.GPU_LABEL_KEY
    node_labels = {'gpu-node': [(label_key, 'nvidia-rtx-pro-6000')]}
    with mock.patch('sky.skypilot_config.get_effective_region_config',
                    return_value=None), \
         mock.patch('sky.provision.kubernetes.utils.detect_accelerator_resource',
                    return_value=(True, set())), \
         mock.patch('sky.provision.kubernetes.utils.detect_gpu_label_formatter',
                    return_value=(utils.GKELabelFormatter(), node_labels)):
        assert utils.get_accelerator_label_key_values(
            'gke_project_us-central1_cluster', accelerator,
            1) == (label_key, ['nvidia-rtx-pro-6000'], None, None)


@pytest.mark.parametrize(
    'accelerator',
    ['RTXPRO-6000-BLACKWELL-SERVER-EDITION', 'RTXPRO6000', 'RTX-PRO-6000'])
def test_get_accelerator_label_key_values_gfd_rtx_pro_6000(accelerator):
    """All RTX PRO 6000 names find a GFD node labeled
    NVIDIA-RTX-PRO-6000-Blackwell-Server-Edition."""
    label_key = utils.GFDLabelFormatter.LABEL_KEY
    label_value = 'NVIDIA-RTX-PRO-6000-Blackwell-Server-Edition'
    node_labels = {'gpu-node': [(label_key, label_value)]}
    with mock.patch('sky.skypilot_config.get_effective_region_config',
                    return_value=None), \
         mock.patch('sky.provision.kubernetes.utils.detect_accelerator_resource',
                    return_value=(True, set())), \
         mock.patch('sky.provision.kubernetes.utils.detect_gpu_label_formatter',
                    return_value=(utils.GFDLabelFormatter(), node_labels)):
        assert utils.get_accelerator_label_key_values('eks-context',
                                                      accelerator,
                                                      1) == (label_key,
                                                             [label_value
                                                             ], None, None)


@pytest.mark.parametrize('accelerator', ['RTX-PRO-6000', 'RTXPRO6000'])
def test_gke_autoscaler_node_pool_rtx_pro_6000(accelerator):
    """A GKE autoscaling node pool of nvidia-rtx-pro-6000 GPUs, which may
    have no nodes yet, can create a node for both RTX PRO 6000 names."""
    node_pool = {
        'name': 'g4-pool',
        'config': {
            'machineType': 'g4-standard-48',
            'accelerators': [{
                'acceleratorType': 'nvidia-rtx-pro-6000',
                'acceleratorCount': '1'
            }]
        }
    }
    # pylint: disable=protected-access
    fits = utils.GKEAutoscaler._check_instance_fits_gke_autoscaler_node_pool
    with mock.patch('sky.clouds.GCP.get_vcpus_mem_from_instance_type',
                    return_value=(48, 180.0)):
        assert fits(f'4CPU--16GB--{accelerator}:1', node_pool)
        assert not fits(f'4CPU--16GB--{accelerator}:2', node_pool)


@pytest.mark.parametrize(
    'accelerator,count,expected',
    [
        # GKE label values carry no count in the name: the request's count
        # is kept.
        ('tpu-v6e-slice', 1, ('tpu-v6e-slice', 1)),
        ('tpu-v6e-slice', 4, ('tpu-v6e-slice', 4)),
        ('tpu-v6e-slice', 8, ('tpu-v6e-slice', 8)),
        ('tpu-v5-lite-podslice', 4, ('tpu-v5-lite-podslice', 4)),
        # GCP TPU names carry the chip count in the name, which wins.
        ('tpu-v6e-4', 1, ('tpu-v6e-slice', 4)),
        ('tpu-v6e-8', 1, ('tpu-v6e-slice', 8)),
        ('tpu-v5litepod-8', 1, ('tpu-v5-lite-podslice', 8)),
        ('tpu-v6e-8', None, ('tpu-v6e-slice', 8)),
    ])
def test_normalize_tpu_accelerator(accelerator, count, expected):
    assert utils.normalize_tpu_accelerator(accelerator, count) == expected


def _gke_tpu_node(name, topology, chips):
    node = mock.MagicMock()
    node.metadata.name = name
    node.metadata.labels = {
        'cloud.google.com/gke-tpu-accelerator': 'tpu-v6e-slice',
        'cloud.google.com/gke-tpu-topology': topology,
        'cloud.google.com/gke-accelerator-count': str(chips),
    }
    node.status.allocatable = {
        'cpu': '100',
        'memory': '400Gi',
        'google.com/tpu': str(chips),
    }
    node.status.capacity = dict(node.status.allocatable)
    node.is_ready.return_value = True
    node.is_cordoned.return_value = False
    node.spec.taints = []
    return node


@pytest.mark.parametrize('instance_type', [
    '4CPU--16GB--tpu-v6e-slice:4',
    '4CPU--16GB--tpu-v6e-4:1',
])
def test_check_instance_fits_tpu_chip_count(instance_type):
    """Both spellings of a 4-chip v6e request fit a 4-chip (2x2) node and
    not a 1-chip (1x1) one."""
    label = ('cloud.google.com/gke-tpu-accelerator', ['tpu-v6e-slice'], None,
             None)
    for nodes, expected in [
        ([_gke_tpu_node('n-2x2', '2x2', 4)], True),
        ([_gke_tpu_node('n-1x1', '1x1', 1)], False),
    ]:
        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=nodes), \
             mock.patch(
                 'sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                 return_value=label):
            fits, reason = utils.check_instance_fits('test-context',
                                                     instance_type)
        assert fits is expected, (instance_type, nodes[0].metadata.name, reason)


@pytest.mark.parametrize('instance_type', [
    '4CPU--16GB--tpu-v6e-slice:4',
    '4CPU--16GB--tpu-v6e-4:1',
])
def test_check_instance_fits_tpu_real_label_lookup(instance_type):
    """Without an autoscaler, the label lookup reads the nodes' GKE label
    (tpu-v6e-slice), so both spellings must match a 4-chip node. Only the
    cluster reads are mocked; the label lookup itself runs."""
    nodes = [_gke_tpu_node('n-2x2', '2x2', 4)]
    node_labels = {
        n.metadata.name: list(n.metadata.labels.items()) for n in nodes
    }
    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                    return_value=nodes), \
         mock.patch('sky.provision.kubernetes.utils.detect_accelerator_resource',
                    return_value=(True, {'google.com/tpu'})), \
         mock.patch('sky.provision.kubernetes.utils.detect_gpu_label_formatter',
                    return_value=(utils.GKELabelFormatter(), node_labels)), \
         mock.patch('sky.skypilot_config.get_effective_region_config',
                    return_value=None):
        fits, reason = utils.check_instance_fits('test-context', instance_type)
    assert fits is True, (instance_type, reason)


@pytest.mark.parametrize('accelerator', ['tpu-v6e-slice:4', 'tpu-v6e-4:1'])
def test_gke_autoscaler_node_pool_tpu_chip_count(accelerator):
    """A single-host 4-chip v6e node pool (ct6e-standard-4t) can create a
    node for both spellings of a 4-chip request, and not for 8 chips."""
    node_pool = {
        'name': 'v6e-2x2',
        'config': {
            'machineType': 'ct6e-standard-4t',
            'resourceLabels': {
                'goog-gke-tpu-node-pool-type': 'single-host',
                'goog-gke-accelerator-type': 'tpu-v6e-slice',
            },
        }
    }
    # pylint: disable=protected-access
    fits = utils.GKEAutoscaler._check_instance_fits_gke_autoscaler_node_pool
    with mock.patch('sky.clouds.GCP.get_vcpus_mem_from_instance_type',
                    return_value=(180, 720.0)):
        assert fits(f'4CPU--16GB--{accelerator}', node_pool)
        assert not fits('4CPU--16GB--tpu-v6e-slice:8', node_pool)


def test_detect_gpu_label_formatter_suppresses_warning_for_coreweave_format():
    """Tests that warnings are not logged when GKE label keys have
    CoreWeave-formatted values (e.g., cloud.google.com/gke-accelerator=H100_NVLINK_80GB).
    This happens on CoreWeave clusters where NFD sets GKE labels but with CoreWeave values.
    """
    warning_calls = []

    def mock_warning(*args, **kwargs):
        warning_calls.append(args[0] if args else '')

    mock_node = mock.MagicMock()
    mock_node.metadata.name = 'node'
    mock_node.metadata.labels = {
        # CoreWeave clusters may have cloud.google.com/gke-accelerator labels set by Node Feature
        # Discovery (NFD), but with CoreWeave formatted values, causing confusion.
        'cloud.google.com/gke-accelerator': 'H100_NVLINK_80GB',
        'gpu.nvidia.com/class': 'H100_NVLINK_80GB',
    }

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                    return_value=[mock_node]), \
         mock.patch('sky.provision.kubernetes.utils.logger.warning', side_effect=mock_warning):
        lf, _ = utils.detect_gpu_label_formatter('whatever')

        # Should detect CoreWeaveLabelFormatter
        assert lf is not None
        assert isinstance(lf, utils.CoreWeaveLabelFormatter)

        assert len(warning_calls) == 0, (
            f'Expected no warnings about GKE label with CoreWeave format, '
            f'but got: {warning_calls}')
        utils.detect_gpu_label_formatter.cache_clear()


def test_detect_gpu_label_formatter_logs_warning_with_no_valid_labels():
    """Tests that warnings ARE logged when there are no valid labels."""
    warning_calls = []

    def mock_warning(*args, **kwargs):
        warning_calls.append(args[0] if args else '')

    mock_node = mock.MagicMock()
    mock_node.metadata.name = 'node'
    mock_node.metadata.labels = {
        # Label with invalid value for GKE formatter
        'cloud.google.com/gke-accelerator': 'H200',
    }

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                    return_value=[mock_node]), \
         mock.patch('sky.provision.kubernetes.utils.logger.warning', side_effect=mock_warning):
        utils.detect_gpu_label_formatter.cache_clear()
        lf, _ = utils.detect_gpu_label_formatter('whatever')

        # Should not detect any formatter
        assert lf is None

        # SHOULD log warning about invalid GKE label value since no valid formatter found
        expected_warning = (
            'GPU label cloud.google.com/gke-accelerator matched for label '
            'formatter GKELabelFormatter, '
            'but has invalid value H200. '
            'Reason: Invalid accelerator name in GKE cluster: H200. '
            'Skipping...')
        assert expected_warning in warning_calls, (
            f'Expected warning not found. Expected: {expected_warning!r}\n'
            f'Got warnings: {warning_calls}')


def test_detect_gpu_label_formatter_ignores_empty_labels():
    """Tests that the detect_gpu_label_formatter method correctly ignores
    empty labels from CPU nodes and selects the appropriate formatter
    based on non-empty labels from GPU nodes."""

    # Mock CPU node with empty labels (typical CPU node configuration)
    mock_cpu_node = mock.MagicMock()
    mock_cpu_node.metadata.name = 'cpu-node'
    mock_cpu_node.metadata.labels = {
        'beta.kubernetes.io/arch': 'amd64',
        'beta.kubernetes.io/os': 'linux',
        'cloud.google.com/gke-accelerator': '',  # Empty GKE label
        'gpu.nvidia.com/class': '',  # Empty CoreWeave label
        'gpu.nvidia.com/count': '',
        'gpu.nvidia.com/model': '',
        'gpu.nvidia.com/vram': ''
    }

    # Mock GPU node with mixed labels (invalid GKE, valid CoreWeave)
    mock_gpu_node = mock.MagicMock()
    mock_gpu_node.metadata.name = 'gpu-node'
    mock_gpu_node.metadata.labels = {
        'cloud.google.com/gke-accelerator': 'H200',  # Invalid for GKE formatter
        'gpu.nvidia.com/class': 'H200',  # Valid for CoreWeave formatter
        'gpu.nvidia.com/count': '8',
        'gpu.nvidia.com/model': 'H200',
        'gpu.nvidia.com/vram': '143'
    }

    # Test when CPU node is returned first (Kube API is non-deterministic)
    nodes = [mock_cpu_node, mock_gpu_node]

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                    return_value=nodes):
        lf, _ = utils.detect_gpu_label_formatter('test-context')
        assert lf is not None
        assert isinstance(lf, utils.CoreWeaveLabelFormatter)
        utils.detect_gpu_label_formatter.cache_clear()

    # Test empty string variations
    mock_cpu_node_whitespace = mock.MagicMock()
    mock_cpu_node_whitespace.metadata.name = 'cpu-node-ws'
    mock_cpu_node_whitespace.metadata.labels = {
        'cloud.google.com/gke-accelerator': '   ',  # Whitespace only
        'gpu.nvidia.com/class': '\t\n',  # Whitespace only
    }

    nodes_with_whitespace = [mock_cpu_node_whitespace, mock_gpu_node]

    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                    return_value=nodes_with_whitespace):
        lf, _ = utils.detect_gpu_label_formatter('test-context')
        assert lf is not None
        assert isinstance(lf, utils.CoreWeaveLabelFormatter)
        utils.detect_gpu_label_formatter.cache_clear()


# pylint: disable=line-too-long
def test_heterogenous_gpu_detection():
    """Tests that a heterogenous gpu cluster with empty
    labels are correctly processed."""

    mock_node1 = mock.MagicMock()
    mock_node1.metadata.name = 'node1'
    mock_node1.metadata.labels = {
        'cloud.google.com/gke-accelerator': 'nvidia-h100-80gb',
        'gpu.nvidia.com/class': 'nvidia-h100-80gb',
        'gpu.nvidia.com/count': '2',
        'gpu.nvidia.com/model': 'nvidia-h100-80gb',
        'gpu.nvidia.com/vram': '81'
    }
    mock_node1.status.allocatable = {'nvidia.com/gpu': '2'}
    mock_node1.is_ready.return_value = True
    mock_node1.is_cordoned.return_value = False
    mock_node1.get_taints.return_value = []

    mock_node2 = mock.MagicMock()
    mock_node2.metadata.name = 'node2'
    mock_node2.metadata.labels = {'cloud.google.com/gke-accelerator': ''}
    mock_node2.is_ready.return_value = True
    mock_node2.is_cordoned.return_value = False
    mock_node2.get_taints.return_value = []

    mock_container1 = mock.MagicMock()
    mock_container1.resources.requests = 0

    mock_pod1 = mock.MagicMock()
    mock_pod1.spec.node_name = 'node1'
    mock_pod1.status.phase = 'Running'
    mock_pod1.spec.containers = [mock_container1]

    mock_container2 = mock.MagicMock()
    mock_container2.resources.requests = 0

    mock_pod2 = mock.MagicMock()
    mock_pod2.spec.node_name = 'node2'
    mock_pod2.status.phase = 'Running'
    mock_pod2.spec.containers = [mock_container2]

    with mock.patch('sky.clouds.cloud_in_iterable', return_value=True), \
         mock.patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name', return_value='doesntexist'), \
         mock.patch('sky.clouds.Kubernetes.existing_allowed_contexts', return_value=['doesntexist']), \
         mock.patch('sky.provision.kubernetes.utils.check_credentials', return_value=(True, None)), \
         mock.patch('sky.provision.kubernetes.utils.detect_accelerator_resource', return_value=(True, {'nvidia.com/gpu'})), \
         mock.patch('sky.provision.kubernetes.utils.detect_gpu_label_formatter', return_value=[utils.GKELabelFormatter(), None]), \
         mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes', return_value=[mock_node1, mock_node2]), \
         mock.patch('sky.provision.kubernetes.utils.get_allocated_resources_by_node', return_value=({mock_node1.metadata.name: 1, mock_node2.metadata.name: 0}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key', return_value='nvidia.com/gpu'):

        counts, capacity, available = kubernetes_catalog.list_accelerators_realtime(
            True, None, None, None)
        assert (set(counts.keys()) == set(capacity.keys()) == set(available.keys())), \
            (f'Keys of counts ({list(counts.keys())}), capacity ({list(capacity.keys())}), '
             f'and available ({list(available.keys())}) must be the same.')
        assert available == {'H100': 1}


def test_low_priority_pod_filtering():
    """Tests that low priority pods (e.g., CoreWeave HPC verification) are excluded from GPU allocation calculations."""
    # Mock node with 8 GPUs
    mock_node = mock.MagicMock()
    mock_node.metadata.name = 'gpu-node'
    mock_node.metadata.labels = {
        'skypilot.co/accelerator': 'h100-80gb',
        'cloud.google.com/gke-accelerator-count': '8'
    }
    mock_node.status.allocatable = {'nvidia.com/gpu': '8'}
    mock_node.status.addresses = [
        mock.MagicMock(type='InternalIP', address='10.0.0.1')
    ]
    mock_node.is_ready.return_value = True
    mock_node.is_cordoned.return_value = False
    mock_node.get_taints.return_value = []

    # Mock regular pod requesting 2 GPUs
    mock_regular_pod = mock.MagicMock()
    mock_regular_pod.spec.node_name = 'gpu-node'
    mock_regular_pod.status.phase = 'Running'
    mock_regular_pod.metadata.name = 'regular-workload-pod'
    mock_regular_pod.metadata.namespace = 'default'
    mock_regular_pod.spec.containers = [
        mock.MagicMock(resources=mock.MagicMock(
            requests={'nvidia.com/gpu': '2'}))
    ]

    # Mock low priority pod requesting 4 GPUs (should be excluded)
    mock_low_priority_pod = mock.MagicMock()
    mock_low_priority_pod.spec.node_name = 'gpu-node'
    mock_low_priority_pod.status.phase = 'Running'
    mock_low_priority_pod.metadata.name = 'hpc-verification-h100-80gb-test'
    mock_low_priority_pod.metadata.namespace = 'cw-hpc-verification'
    mock_low_priority_pod.spec.containers = [
        mock.MagicMock(resources=mock.MagicMock(
            requests={'nvidia.com/gpu': '4'}))
    ]

    # Test with low priority pod filtering
    with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=[mock_node]), \
         mock.patch('sky.provision.kubernetes.utils.'
                   'get_allocated_resources_by_node',
                   return_value=({mock_node.metadata.name: 2}, {})), \
         mock.patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                    return_value='nvidia.com/gpu'):

        node_info = utils.get_kubernetes_node_info()
        assert isinstance(node_info, models.KubernetesNodesInfo)
        assert len(node_info.node_info_dict) == 1
        # Should have 8 total GPUs, 2 allocated (regular pod only), 6 available
        # Low priority pod should be excluded from allocation calculations
        assert node_info.node_info_dict['gpu-node'].total[
            'accelerator_count'] == 8
        assert node_info.node_info_dict['gpu-node'].free[
            'accelerators_available'] == 6


def test_should_exclude_pod_from_gpu_allocation():
    """Tests the helper function that identifies pods to exclude from GPU allocation calculations."""
    # Test CoreWeave HPC verification pod (should be excluded)
    mock_hpc_pod = mock.MagicMock()
    mock_hpc_pod.metadata.namespace = 'cw-hpc-verification'

    # Test regular pod (should not be excluded)
    mock_regular_pod = mock.MagicMock()
    mock_regular_pod.metadata.namespace = 'default'

    # Test pod with different namespace (should not be excluded)
    mock_other_pod = mock.MagicMock()
    mock_other_pod.metadata.namespace = 'some-other-namespace'

    # CoreWeave HPC verification pod should be excluded
    assert utils.should_exclude_pod_from_gpu_allocation(mock_hpc_pod) == True

    # Regular pods should not be excluded
    assert utils.should_exclude_pod_from_gpu_allocation(
        mock_regular_pod) == False
    assert utils.should_exclude_pod_from_gpu_allocation(mock_other_pod) == False


class TestCheckPodConfig(unittest.TestCase):
    """Unit tests for check_pod_config."""

    # apiVersion: v1 and kind: Pod are not required, since
    # we are just validating the metadata and spec fields.
    MINIMAL_POD_BASE = '''
metadata:
  name: test-pod
spec:
  containers:
  - name: default-container
    image: alpine:latest'''

    def _check_pod_config(self,
                          yaml_string: str,
                          expected_is_valid: bool,
                          expected_error_msg: Optional[str] = None):
        """Helper method to test pod config validation.

        Args:
            yaml_string: YAML string to validate
            expected_is_valid: Expected validation result
            expected_error_msg: Expected error message (if any). If provided, checks that this string is contained in the error message.
        """
        pod_dict = yaml.safe_load(yaml_string)
        is_valid, error_msg = utils.check_pod_config(pod_dict)
        assert is_valid == expected_is_valid

        if expected_is_valid:
            assert error_msg is None
        else:
            assert error_msg is not None
            if expected_error_msg:
                assert expected_error_msg in error_msg

    def test_minimal_valid_pod(self):
        """Test with minimal valid pod configuration."""
        self._check_pod_config(self.MINIMAL_POD_BASE, True)

    def test_invalid_pod_spec_field_name(self):
        """Test with invalid pod spec field names."""
        # Potential user typo: volume instead of volumes
        invalid_pod_spec_field = f'''
{self.MINIMAL_POD_BASE}
  volume: some-value'''

        self._check_pod_config(
            invalid_pod_spec_field,
            False,
            expected_error_msg='Validation error in spec.volume: Unknown field')

    def test_invalid_container_spec_field_name(self):
        """Test with invalid container field names."""
        # Potential user typo: arg instead of args
        invalid_container_field = f'''
{self.MINIMAL_POD_BASE}
    arg: ['hello']'''

        self._check_pod_config(
            invalid_container_field,
            False,
            expected_error_msg=
            'Validation error in spec.containers.arg: Unknown field')

    def test_invalid_metadata_field_name(self):
        """Test with invalid metadata field names."""
        invalid_metadata_field = '''
metadata:
  name: invalid-metadata-pod
  invalidMetadataField: invalid-value
spec:
  containers:
  - name: container
    image: alpine:latest'''

        self._check_pod_config(
            invalid_metadata_field,
            False,
            expected_error_msg=
            'Validation error in metadata.invalidMetadataField: Unknown field')

    def test_missing_required_container_name(self):
        """Test with missing required container name."""
        # `name` is required by V1Container
        container_without_name = '''
spec:
  containers:
  - image: alpine:latest
'''

        self._check_pod_config(
            container_without_name,
            False,
            expected_error_msg='Validation error in spec.containers:')

    def test_missing_required_volume_name(self):
        """Test with missing required volume name."""
        # `name` is required by V1Volume
        volume_without_name = f'''
{self.MINIMAL_POD_BASE}
  volumes:
  - persistentVolumeClaim:
      claimName: my-pvc
'''

        self._check_pod_config(
            volume_without_name,
            False,
            expected_error_msg='Validation error in spec.volumes:')

    def test_missing_required_container_env_name(self):
        """Test with missing required container env name."""
        # `name` is required by V1EnvVar
        container_without_env_name = f'''
{self.MINIMAL_POD_BASE}
spec:
  containers:
  - name: default-container
    image: alpine:latest
    env:
    - value: some-value
'''

        self._check_pod_config(
            container_without_env_name,
            False,
            expected_error_msg='Validation error in spec.containers.env:')

    def test_missing_optional_container_image(self):
        """Test with missing optional container image."""
        # `image` is optional in V1Container
        container_without_image = '''
spec:
  containers:
  - name: test-container'''
        self._check_pod_config(container_without_image, True)

    def test_spec_without_containers(self):
        """Test with spec without containers."""
        spec_without_containers = '''
spec: {}'''

        self._check_pod_config(spec_without_containers,
                               False,
                               expected_error_msg='Validation error in spec:')

    def test_valid_field_invalid_type(self):
        """Test with valid field but invalid type.

        This won't be caught by the client-side validation, but will be
        caught later on by the Kubernetes API server in run_instances.
        """
        valid_field_invalid_type = f'''
{self.MINIMAL_POD_BASE}
    readinessProbe: hello
'''
        self._check_pod_config(valid_field_invalid_type, True)

    def test_comprehensive_pod_features(self):
        """Test pod with comprehensive Kubernetes features."""
        comprehensive_pod_config = '''
metadata:
  name: comprehensive-test-pod
  namespace: test-namespace
  labels:
    app: comprehensive-app
    version: v2.0
    tier: backend
  annotations:
    description: "Comprehensive pod testing all Kubernetes features"
    scheduler.alpha.kubernetes.io/critical-pod: ""
    container.apparmor.security.beta.kubernetes.io/gpu-container: runtime/default
    k8s.v1.cni.cncf.io/networks: macvlan-conf
spec:
  restartPolicy: OnFailure
  terminationGracePeriodSeconds: 60
  activeDeadlineSeconds: 3600
  priorityClassName: high-priority
  priority: 1000
  serviceAccountName: comprehensive-service-account
  automountServiceAccountToken: true
  hostNetwork: false
  hostPID: false
  hostIPC: false
  dnsPolicy: ClusterFirst
  enableServiceLinks: false
  shareProcessNamespace: false
  dnsConfig:
    nameservers:
    - 8.8.8.8
    - 8.8.4.4
    searches:
    - example.com
    - cluster.local
    options:
    - name: ndots
      value: "2"
  hostAliases:
  - ip: "192.168.1.100"
    hostnames:
    - "example.com"
  imagePullSecrets:
  - name: registry-secret-1
  - name: registry-secret-2
  securityContext:
    runAsUser: 1000
    runAsGroup: 3000
    runAsNonRoot: true
    fsGroup: 2000
    supplementalGroups: [4000, 5000]
    seLinuxOptions:
      level: "s0:c123,c456"
    sysctls:
    - name: net.core.somaxconn
      value: "1024"
  nodeSelector:
    kubernetes.io/arch: amd64
    node-type: gpu-enabled
  tolerations:
  - key: nvidia.com/gpu
    operator: Exists
    effect: NoSchedule
  - key: dedicated
    operator: Equal
    value: "true"
    effect: NoExecute
    tolerationSeconds: 300
  affinity:
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
        - matchExpressions:
          - key: kubernetes.io/arch
            operator: In
            values: ["amd64", "arm64"]
      preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        preference:
          matchExpressions:
          - key: node-type
            operator: In
            values: ["gpu-enabled"]
    podAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
      - labelSelector:
          matchLabels:
            app: database
        topologyKey: kubernetes.io/hostname
    podAntiAffinity:
      preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 50
        podAffinityTerm:
          labelSelector:
            matchLabels:
              app: web-server
          topologyKey: kubernetes.io/hostname
  topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app: comprehensive-app
  initContainers:
  - name: init-setup
    image: busybox:latest
    command: ['sh', '-c', 'echo "Initializing..." && sleep 5']
    securityContext:
      runAsUser: 1001
      allowPrivilegeEscalation: false
  - name: init-download
    image: curlimages/curl:latest
    command: ['curl', '-o', '/shared/config.json', 'https://example.com/config']
    volumeMounts:
    - name: shared-data
      mountPath: /shared
  containers:
  - name: gpu-app-container
    image: nvidia/cuda:11.8-devel-ubuntu20.04
    imagePullPolicy: Always
    workingDir: /app
    command: ["python", "/app/main.py"]
    args: ["-c", "/config/app.conf"]
    ports:
    - name: http
      containerPort: 8080
      protocol: TCP
    - name: metrics
      containerPort: 9090
      protocol: TCP
    resources:
      requests:
        nvidia.com/gpu: "2"
        cpu: "2"
        memory: "4Gi"
        ephemeral-storage: "10Gi"
        hugepages-2Mi: "1Gi"
      limits:
        nvidia.com/gpu: "2"
        cpu: "4"
        memory: "8Gi"
        ephemeral-storage: "20Gi"
        hugepages-2Mi: "1Gi"
    env:
    - name: CUDA_VISIBLE_DEVICES
      value: "0,1"
    - name: POD_NAME
      valueFrom:
        fieldRef:
          fieldPath: metadata.name
    - name: POD_NAMESPACE
      valueFrom:
        fieldRef:
          fieldPath: metadata.namespace
    - name: NODE_NAME
      valueFrom:
        fieldRef:
          fieldPath: spec.nodeName
    - name: CONFIG_VALUE
      valueFrom:
        configMapKeyRef:
          name: app-config
          key: config-key
          optional: true
    - name: SECRET_VALUE
      valueFrom:
        secretKeyRef:
          name: app-secrets
          key: secret-key
    - name: RESOURCE_LIMIT_CPU
      valueFrom:
        resourceFieldRef:
          resource: limits.cpu
    envFrom:
    - configMapRef:
        name: env-config
        optional: true
    - secretRef:
        name: env-secrets
    - prefix: DB_
      configMapRef:
        name: database-config
    securityContext:
      runAsUser: 1001
      runAsGroup: 3001
      runAsNonRoot: true
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        add: ["NET_ADMIN", "SYS_TIME"]
        drop: ["ALL"]
      seccompProfile:
        type: RuntimeDefault
      procMount: Default
    lifecycle:
      postStart:
        exec:
          command: ["/bin/sh", "-c", "echo 'Container started' > /var/log/startup.log"]
      preStop:
        httpGet:
          path: /shutdown
          port: 8080
          scheme: HTTP
    livenessProbe:
      httpGet:
        path: /health
        port: 8080
        httpHeaders:
        - name: Custom-Header
          value: health-check
      initialDelaySeconds: 30
      periodSeconds: 10
      timeoutSeconds: 5
      successThreshold: 1
      failureThreshold: 3
    readinessProbe:
      tcpSocket:
        port: 8080
      initialDelaySeconds: 5
      periodSeconds: 5
      timeoutSeconds: 3
      successThreshold: 1
      failureThreshold: 3
    startupProbe:
      exec:
        command: ["cat", "/tmp/healthy"]
      initialDelaySeconds: 10
      periodSeconds: 10
      timeoutSeconds: 1
      successThreshold: 1
      failureThreshold: 30
    volumeMounts:
    - name: pvc-volume
      mountPath: /data
    - name: config-volume
      mountPath: /config
      readOnly: true
    - name: secret-volume
      mountPath: /secrets
      readOnly: true
    - name: shared-data
      mountPath: /shared
    - name: empty-volume
      mountPath: /tmp-data
    - name: projected-volume
      mountPath: /projected
      subPath: configs
    - name: writable-volume
      mountPath: /writable
    volumeDevices:
    - name: block-volume
      devicePath: /dev/block-device
  - name: tpu-sidecar
    image: tensorflow/tensorflow:latest
    resources:
      requests:
        google.com/tpu: "1"
        cpu: "1"
        memory: "2Gi"
      limits:
        google.com/tpu: "1"
        cpu: "2"
        memory: "4Gi"
    volumeMounts:
    - name: log-volume
      mountPath: /var/log
  volumes:
  - name: pvc-volume
    persistentVolumeClaim:
      claimName: my-pvc
      readOnly: false
  - name: config-volume
    configMap:
      name: app-config
      defaultMode: 0644
      items:
      - key: config.yaml
        path: app-config.yaml
        mode: 0600
  - name: secret-volume
    secret:
      secretName: app-secrets
      defaultMode: 0400
  - name: host-volume
    hostPath:
      path: /host/data
      type: DirectoryOrCreate
  - name: empty-volume
    emptyDir:
      sizeLimit: "2Gi"
      medium: Memory
  - name: shared-data
    emptyDir: {}
  - name: log-volume
    emptyDir: {}
  - name: writable-volume
    emptyDir: {}
  - name: projected-volume
    projected:
      defaultMode: 0644
      sources:
      - configMap:
          name: config1
      - secret:
          name: secret1
      - serviceAccountToken:
          path: token
          expirationSeconds: 3600
  - name: block-volume
    persistentVolumeClaim:
      claimName: block-pvc
'''

        self._check_pod_config(comprehensive_pod_config, True)


def test_parse_cpu_or_gpu_resource_to_float():
    """Test parse_cpu_or_gpu_resource_to_float function."""
    # Test with millicore values (ending with 'm')
    assert utils.parse_cpu_or_gpu_resource_to_float('500m') == 0.5
    assert utils.parse_cpu_or_gpu_resource_to_float('1000m') == 1.0
    assert utils.parse_cpu_or_gpu_resource_to_float('250m') == 0.25
    assert utils.parse_cpu_or_gpu_resource_to_float('1m') == 0.001
    assert utils.parse_cpu_or_gpu_resource_to_float('0m') == 0.0

    # Test with whole number values (no 'm' suffix)
    assert utils.parse_cpu_or_gpu_resource_to_float('1') == 1.0
    assert utils.parse_cpu_or_gpu_resource_to_float('2') == 2.0
    assert utils.parse_cpu_or_gpu_resource_to_float('0') == 0.0
    assert utils.parse_cpu_or_gpu_resource_to_float('4.5') == 4.5
    assert utils.parse_cpu_or_gpu_resource_to_float('0.5') == 0.5

    # Test edge cases
    assert utils.parse_cpu_or_gpu_resource_to_float('') == 0.0  # Empty string


def test_parse_memory_resource_with_millibytes():
    """Test parse_memory_resource function with lowercase 'm' suffix.

    This test verifies that parse_memory_resource correctly handles memory
    values with lowercase 'm' suffix like '100m' = 0.1 bytes.
    Note: For memory, 'm' means milli (0.001 bytes), so 100m = 100 * 0.001 = 0.1 bytes.
    """
    # Test with lowercase 'm' suffix (millibytes)
    # 100m = 100 * 0.001 bytes = 0.1 bytes
    assert utils.parse_memory_resource('100m', unit='B') == 0.1

    # 1000m = 1000 * 0.001 bytes = 1.0 bytes
    assert utils.parse_memory_resource('1000m', unit='B') == 1.0

    # 500m = 500 * 0.001 bytes = 0.5 bytes
    assert utils.parse_memory_resource('500m', unit='B') == 0.5

    # Test conversion to GB: 100m = 0.1 bytes = 0.1 / (2^30) GB
    result = utils.parse_memory_resource('100m', unit='G')
    expected = 0.1 / (2**30)
    assert abs(result - expected) < 1e-15

    # Test with standard memory units (should work)
    assert utils.parse_memory_resource('1Gi', unit='G') == 1.0
    assert utils.parse_memory_resource('512Mi', unit='G') == 0.5
    assert utils.parse_memory_resource('1024Mi', unit='G') == 1.0

    # Test with bytes (no unit)
    assert utils.parse_memory_resource('1024', unit='K') == 1.0


def test_coreweave_autoscaler():
    """Test that CoreweaveAutoscaler is properly configured."""
    from sky.provision.kubernetes.utils import AUTOSCALER_TYPE_TO_AUTOSCALER
    from sky.provision.kubernetes.utils import CoreweaveAutoscaler
    from sky.provision.kubernetes.utils import CoreWeaveLabelFormatter
    from sky.utils import kubernetes_enums

    # Test that COREWEAVE autoscaler type is mapped correctly
    autoscaler_class = AUTOSCALER_TYPE_TO_AUTOSCALER.get(
        kubernetes_enums.KubernetesAutoscalerType.COREWEAVE)
    assert autoscaler_class is not None
    assert autoscaler_class == CoreweaveAutoscaler

    # Test that CoreweaveAutoscaler uses the correct label formatter
    assert CoreweaveAutoscaler.label_formatter == CoreWeaveLabelFormatter

    # Test that CoreweaveAutoscaler cannot query backend (like other simple autoscalers)
    assert CoreweaveAutoscaler.can_query_backend == False


def test_combine_pod_config_fields_ssh_cloud():
    """Test combine_pod_config_fields with SSH cloud and context handling."""
    from sky import clouds
    from sky.utils import config_utils

    # Create a basic cluster YAML object
    cluster_yaml_obj = {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'containers': [{
                            'name': 'ray',
                            'image': 'rayproject/ray:nightly'
                        }]
                    }
                }
            }
        }
    }

    # Test 1: SSH cloud without context
    ssh_cloud = clouds.SSH()
    cluster_config_overrides = {}

    with patch('sky.skypilot_config.get_effective_region_config',
               return_value={}):
        result = utils.combine_pod_config_fields(cluster_yaml_obj,
                                                 cluster_config_overrides,
                                                 cloud=ssh_cloud)
        assert result is not None
        assert 'available_node_types' in result

    # Test 2: SSH cloud with context (should strip "ssh-" prefix)
    ssh_context = 'ssh-my-cluster'
    pod_config_for_context = {
        'spec': {
            'imagePullSecrets': [{
                'name': 'my-secret'
            }]
        }
    }

    with patch('sky.skypilot_config.get_effective_region_config'
              ) as mock_get_config:

        def _side_effect_ssh(cloud, region, keys, default_value):
            if keys == ('pod_config',):
                return pod_config_for_context
            return default_value

        mock_get_config.side_effect = _side_effect_ssh
        result = utils.combine_pod_config_fields(cluster_yaml_obj,
                                                 cluster_config_overrides,
                                                 cloud=ssh_cloud,
                                                 context=ssh_context)

        # Verify that get_effective_region_config was called with 'ssh' cloud
        # and context without the "ssh-" prefix for pod_config.
        assert mock_get_config.call_count == 1
        mock_get_config.assert_has_calls([
            call(cloud='ssh',
                 region='my-cluster',
                 keys=('pod_config',),
                 default_value={}),
        ],
                                         any_order=False)

        # Verify the pod config was merged
        node_config = result['available_node_types']['ray_head_default'][
            'node_config']
        assert 'imagePullSecrets' in node_config['spec']
        assert node_config['spec']['imagePullSecrets'][0]['name'] == 'my-secret'

    # Test 3: SSH cloud with context that doesn't start with "ssh-" should raise assertion
    invalid_context = 'my-cluster'
    with pytest.raises(AssertionError,
                       match='SSH context must start with "ssh-"'):
        utils.combine_pod_config_fields(cluster_yaml_obj,
                                        cluster_config_overrides,
                                        cloud=ssh_cloud,
                                        context=invalid_context)


def test_combine_pod_config_fields_kubernetes_cloud():
    """Test combine_pod_config_fields with Kubernetes cloud."""
    from sky import clouds

    # Create a basic cluster YAML object
    cluster_yaml_obj = {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'containers': [{
                            'name': 'ray',
                            'image': 'rayproject/ray:nightly'
                        }]
                    }
                }
            }
        }
    }

    # Test with Kubernetes cloud and context
    k8s_cloud = clouds.Kubernetes()
    k8s_context = 'my-k8s-cluster'
    cluster_config_overrides = {}
    pod_config_for_context = {'spec': {'nodeSelector': {'gpu': 'true'}}}

    with patch('sky.skypilot_config.get_effective_region_config'
              ) as mock_get_config:

        def _side_effect_k8s(cloud, region, keys, default_value):
            if keys == ('pod_config',):
                return pod_config_for_context
            return default_value

        mock_get_config.side_effect = _side_effect_k8s
        result = utils.combine_pod_config_fields(cluster_yaml_obj,
                                                 cluster_config_overrides,
                                                 cloud=k8s_cloud,
                                                 context=k8s_context)

        # Verify that get_effective_region_config was called with 'kubernetes'
        # cloud and the context as-is for pod_config.
        assert mock_get_config.call_count == 1
        mock_get_config.assert_has_calls([
            call(cloud='kubernetes',
                 region=k8s_context,
                 keys=('pod_config',),
                 default_value={}),
        ],
                                         any_order=False)

        # Verify the pod config was merged
        node_config = result['available_node_types']['ray_head_default'][
            'node_config']
        assert 'nodeSelector' in node_config['spec']
        assert node_config['spec']['nodeSelector']['gpu'] == 'true'


@pytest.fixture
def pod_config_hooks(monkeypatch):
    hooks = []
    monkeypatch.setattr(utils, '_POD_CONFIG_HOOKS', hooks)
    return hooks


def _cluster_yaml_with_pod():
    return {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'containers': [{
                            'name': 'ray',
                            'image': 'rayproject/ray:nightly'
                        }]
                    }
                }
            }
        }
    }


def _combine_with_user_pod_config(cluster_yaml_obj, cluster_config_overrides,
                                  context):
    user_pod_config = {'spec': {'nodeSelector': {'gpu': 'true'}}}

    def _side_effect(cloud, region, keys, default_value):
        if keys == ('pod_config',):
            return copy.deepcopy(user_pod_config)
        return default_value

    with patch('sky.skypilot_config.get_effective_region_config',
               side_effect=_side_effect):
        return utils.combine_pod_config_fields(cluster_yaml_obj,
                                               cluster_config_overrides,
                                               context=context)


def test_pod_config_hook_edits_merged_config(pod_config_hooks):
    seen = []

    def add_toleration(cluster_yaml_obj, cluster_config_overrides, context):
        spec = cluster_yaml_obj['available_node_types']['ray_head_default'][
            'node_config']['spec']
        # The user's pod_config is merged before hooks run.
        seen.append(
            (dict(spec['nodeSelector']), cluster_config_overrides, context))
        spec.setdefault('tolerations', []).append({
            'key': 'example.com/taint',
            'operator': 'Exists'
        })

    utils.register_pod_config_hook(add_toleration)
    cluster_yaml_obj = _cluster_yaml_with_pod()
    overrides = {'kubernetes': {'pod_config': {}}}
    result = _combine_with_user_pod_config(cluster_yaml_obj, overrides,
                                           'my-context')

    assert seen == [({'gpu': 'true'}, overrides, 'my-context')]
    spec = result['available_node_types']['ray_head_default']['node_config'][
        'spec']
    assert spec['tolerations'] == [{
        'key': 'example.com/taint',
        'operator': 'Exists'
    }]
    # The input is left as it was.
    assert cluster_yaml_obj == _cluster_yaml_with_pod()


def test_pod_config_hooks_run_in_registration_order(pod_config_hooks):
    order = []
    utils.register_pod_config_hook(lambda *args: order.append('first'))
    utils.register_pod_config_hook(lambda *args: order.append('second'))
    _combine_with_user_pod_config(_cluster_yaml_with_pod(), {}, None)
    assert order == ['first', 'second']


def test_register_pod_config_hook_is_idempotent(pod_config_hooks):

    def hook(cluster_yaml_obj, cluster_config_overrides, context):
        pass

    utils.register_pod_config_hook(hook)
    utils.register_pod_config_hook(hook)
    assert pod_config_hooks == [hook]


def test_ssh_cloud_uses_ssh_config_for_provision_timeout():
    """Test that SSH cloud uses 'ssh' cloud name for provision_timeout config lookup."""
    from sky import clouds
    from sky.utils import config_utils

    # Create SSH and Kubernetes cloud instances
    ssh_cloud = clouds.SSH()
    k8s_cloud = clouds.Kubernetes()

    # Verify that _REPR is set correctly
    assert ssh_cloud._REPR == 'SSH'
    assert k8s_cloud._REPR == 'Kubernetes'

    # Create a config dictionary with both ssh and kubernetes provision_timeout
    config_dict = {
        'ssh': {
            'provision_timeout': 7200,
            'context_configs': {
                'my-cluster': {
                    'provision_timeout': 9000
                }
            }
        },
        'kubernetes': {
            'provision_timeout': 3600,
            'context_configs': {
                'k8s-cluster': {
                    'provision_timeout': 5400
                }
            }
        }
    }

    # Test SSH cloud retrieves from 'ssh' config
    ssh_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region=None,
        keys=('provision_timeout',),
        default_value=600)
    assert ssh_timeout == 7200

    # Test SSH cloud retrieves context-specific timeout
    ssh_context_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region='my-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert ssh_context_timeout == 9000

    # Test Kubernetes cloud retrieves from 'kubernetes' config
    k8s_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region=None,
        keys=('provision_timeout',),
        default_value=600)
    assert k8s_timeout == 3600

    # Test Kubernetes cloud retrieves context-specific timeout
    k8s_context_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region='k8s-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert k8s_context_timeout == 5400


def test_ssh_cloud_context_stripping():
    """Test that SSH cloud contexts have 'ssh-' prefix stripped when looking up config."""
    from sky import clouds
    from sky.utils import config_utils

    ssh_cloud = clouds.SSH()

    # SSH contexts are prefixed with 'ssh-', but the config uses the name without prefix
    ssh_context = 'ssh-my-cluster'
    expected_config_key = 'my-cluster'

    config_dict = {
        'ssh': {
            'context_configs': {
                'my-cluster': {  # Config uses name without 'ssh-' prefix
                    'provision_timeout': 9000,
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'team': 'ml'
                            }
                        }
                    }
                }
            }
        }
    }

    # When combine_pod_config_fields receives 'ssh-my-cluster' context,
    # it should strip the 'ssh-' prefix and look up 'my-cluster' in the config
    timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region=expected_config_key,  # Uses stripped name
        keys=('provision_timeout',),
        default_value=600)
    assert timeout == 9000

    pod_config = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region=expected_config_key,
        keys=('pod_config',),
        default_value={})
    assert pod_config == {'metadata': {'labels': {'team': 'ml'}}}


def test_ssh_config_does_not_leak_to_kubernetes():
    """Test that SSH pod_config does not leak to Kubernetes cloud."""
    from sky import clouds
    from sky.utils import config_utils

    # Config with both SSH and Kubernetes sections
    config_dict = {
        'ssh': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'source': 'ssh-config',
                        'ssh-only': 'true'
                    }
                }
            },
            'provision_timeout': 7200
        },
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'source': 'kubernetes-config',
                        'k8s-only': 'true'
                    }
                }
            },
            'provision_timeout': 3600
        }
    }

    # Kubernetes cloud should ONLY get kubernetes config
    k8s_pod_config = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region=None,
        keys=('pod_config',),
        default_value={})

    # Verify it got kubernetes config, NOT ssh config
    assert k8s_pod_config['metadata']['labels']['source'] == 'kubernetes-config'
    assert 'k8s-only' in k8s_pod_config['metadata']['labels']
    assert 'ssh-only' not in k8s_pod_config['metadata']['labels'], \
        "SSH config should NOT leak to Kubernetes"

    # Kubernetes provision_timeout should be from kubernetes config
    k8s_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region=None,
        keys=('provision_timeout',),
        default_value=600)
    assert k8s_timeout == 3600, "Should get Kubernetes timeout, not SSH timeout"


def test_kubernetes_config_does_not_leak_to_ssh():
    """Test that Kubernetes pod_config does not leak to SSH cloud."""
    from sky import clouds
    from sky.utils import config_utils

    # Config with both SSH and Kubernetes sections
    config_dict = {
        'ssh': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'source': 'ssh-config',
                        'ssh-only': 'true'
                    }
                }
            },
            'provision_timeout': 7200
        },
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'source': 'kubernetes-config',
                        'k8s-only': 'true'
                    }
                }
            },
            'provision_timeout': 3600
        }
    }

    # SSH cloud should ONLY get ssh config
    ssh_pod_config = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region=None,
        keys=('pod_config',),
        default_value={})

    # Verify it got ssh config, NOT kubernetes config
    assert ssh_pod_config['metadata']['labels']['source'] == 'ssh-config'
    assert 'ssh-only' in ssh_pod_config['metadata']['labels']
    assert 'k8s-only' not in ssh_pod_config['metadata']['labels'], \
        "Kubernetes config should NOT leak to SSH"

    # SSH provision_timeout should be from ssh config
    ssh_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region=None,
        keys=('provision_timeout',),
        default_value=600)
    assert ssh_timeout == 7200, "Should get SSH timeout, not Kubernetes timeout"


def test_ssh_and_kubernetes_context_configs_isolated():
    """Test that SSH and Kubernetes context configs are completely isolated."""
    from sky import clouds
    from sky.utils import config_utils

    # Config with context_configs for both clouds
    config_dict = {
        'ssh': {
            'context_configs': {
                'my-cluster': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'from': 'ssh-context-config'
                            }
                        }
                    },
                    'provision_timeout': 9000
                }
            }
        },
        'kubernetes': {
            'context_configs': {
                'my-cluster': {  # Same context name as SSH
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'from': 'k8s-context-config'
                            }
                        }
                    },
                    'provision_timeout': 5400
                }
            }
        }
    }

    # SSH should only get SSH context config
    ssh_pod_config = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region='my-cluster',
        keys=('pod_config',),
        default_value={})
    assert ssh_pod_config['metadata']['labels']['from'] == 'ssh-context-config', \
        "SSH should get SSH context config"
    assert ssh_pod_config['metadata']['labels']['from'] != 'k8s-context-config', \
        "SSH should NOT get Kubernetes context config (no leakage)"

    ssh_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region='my-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert ssh_timeout == 9000, \
        "SSH should get SSH provision_timeout"
    assert ssh_timeout != 5400, \
        "SSH should NOT get Kubernetes provision_timeout (no leakage)"

    # Kubernetes should only get Kubernetes context config
    k8s_pod_config = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region='my-cluster',
        keys=('pod_config',),
        default_value={})
    assert k8s_pod_config['metadata']['labels']['from'] == 'k8s-context-config', \
        "Kubernetes should get Kubernetes context config"
    assert k8s_pod_config['metadata']['labels']['from'] != 'ssh-context-config', \
        "Kubernetes should NOT get SSH context config (no leakage)"

    k8s_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region='my-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert k8s_timeout == 5400, \
        "Kubernetes should get Kubernetes provision_timeout"
    assert k8s_timeout != 9000, \
        "Kubernetes should NOT get SSH provision_timeout (no leakage)"


def test_context_configs_no_leakage_between_ssh_and_kubernetes():
    """Test that context_configs with same context name don't leak across clouds.

    This is a critical test ensuring that when both SSH and Kubernetes have
    context_configs for the same context name (e.g., 'my-cluster'), they are
    completely isolated and don't leak into each other.
    """
    from sky.utils import config_utils

    # Both SSH and Kubernetes have context_configs for 'my-cluster'
    # with DIFFERENT values that should NOT leak
    config_dict = {
        'ssh': {
            'context_configs': {
                'my-cluster': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'cloud': 'ssh',
                                'ssh-only-label': 'ssh-value'
                            }
                        }
                    },
                    'provision_timeout': 7200
                }
            }
        },
        'kubernetes': {
            'context_configs': {
                'my-cluster': {  # SAME context name!
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'cloud': 'kubernetes',
                                'k8s-only-label': 'k8s-value'
                            }
                        }
                    },
                    'provision_timeout': 3600
                }
            }
        }
    }

    # Test SSH lookup for 'my-cluster'
    ssh_result = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region='my-cluster',
        keys=('pod_config',),
        default_value={})

    # SSH should have SSH labels
    assert ssh_result['metadata']['labels']['cloud'] == 'ssh'
    assert 'ssh-only-label' in ssh_result['metadata']['labels']
    assert ssh_result['metadata']['labels']['ssh-only-label'] == 'ssh-value'

    # SSH should NOT have Kubernetes labels (no leakage)
    assert 'k8s-only-label' not in ssh_result['metadata']['labels'], \
        "Kubernetes labels should NOT leak into SSH context_configs"
    assert ssh_result['metadata']['labels']['cloud'] != 'kubernetes', \
        "Kubernetes cloud label should NOT leak into SSH context_configs"

    # Test Kubernetes lookup for 'my-cluster'
    k8s_result = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region='my-cluster',
        keys=('pod_config',),
        default_value={})

    # Kubernetes should have Kubernetes labels
    assert k8s_result['metadata']['labels']['cloud'] == 'kubernetes'
    assert 'k8s-only-label' in k8s_result['metadata']['labels']
    assert k8s_result['metadata']['labels']['k8s-only-label'] == 'k8s-value'

    # Kubernetes should NOT have SSH labels (no leakage)
    assert 'ssh-only-label' not in k8s_result['metadata']['labels'], \
        "SSH labels should NOT leak into Kubernetes context_configs"
    assert k8s_result['metadata']['labels']['cloud'] != 'ssh', \
        "SSH cloud label should NOT leak into Kubernetes context_configs"

    # Test provision_timeout isolation
    ssh_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='ssh',
        region='my-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert ssh_timeout == 7200, "SSH should get SSH timeout"
    assert ssh_timeout != 3600, "SSH should NOT get Kubernetes timeout"

    k8s_timeout = config_utils.get_cloud_config_value_from_dict(
        dict_config=config_dict,
        cloud='kubernetes',
        region='my-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert k8s_timeout == 3600, "Kubernetes should get Kubernetes timeout"
    assert k8s_timeout != 7200, "Kubernetes should NOT get SSH timeout"


def test_combine_pod_config_fields_ssh_and_kubernetes_isolation():
    """Test that combine_pod_config_fields maintains isolation between SSH and Kubernetes."""
    from unittest.mock import patch

    from sky import clouds

    # Create basic cluster YAML
    cluster_yaml_obj = {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'containers': [{
                            'name': 'ray',
                            'image': 'rayproject/ray:nightly'
                        }]
                    }
                }
            }
        }
    }

    # SSH cloud with SSH context
    ssh_cloud = clouds.SSH()
    ssh_context = 'ssh-test-cluster'

    # Kubernetes cloud with regular context
    k8s_cloud = clouds.Kubernetes()
    k8s_context = 'k8s-test-cluster'

    # Mock config that has DIFFERENT pod_configs for SSH vs Kubernetes
    ssh_pod_config = {'spec': {'nodeSelector': {'ssh-node': 'true'}}}
    k8s_pod_config = {'spec': {'nodeSelector': {'k8s-node': 'true'}}}

    # Test SSH cloud gets SSH config
    with patch('sky.skypilot_config.get_effective_region_config'
              ) as mock_get_config:

        def _side_effect_isolation_ssh(cloud, region, keys, default_value):
            if keys == ('pod_config',):
                return ssh_pod_config
            return default_value

        mock_get_config.side_effect = _side_effect_isolation_ssh

        result = utils.combine_pod_config_fields(cluster_yaml_obj, {},
                                                 cloud=ssh_cloud,
                                                 context=ssh_context)

        # Verify SSH pod config was used
        node_config = result['available_node_types']['ray_head_default'][
            'node_config']
        assert 'nodeSelector' in node_config['spec']
        assert node_config['spec']['nodeSelector']['ssh-node'] == 'true'
        assert 'k8s-node' not in node_config['spec']['nodeSelector'], \
            "Kubernetes config leaked to SSH!"

        # Verify get_effective_region_config was called with 'ssh'
        assert mock_get_config.call_count == 1
        mock_get_config.assert_has_calls([
            call(cloud='ssh',
                 region='test-cluster',
                 keys=('pod_config',),
                 default_value={}),
        ],
                                         any_order=False)

    # Test Kubernetes cloud gets Kubernetes config
    with patch('sky.skypilot_config.get_effective_region_config'
              ) as mock_get_config:

        def _side_effect_isolation_k8s(cloud, region, keys, default_value):
            if keys == ('pod_config',):
                return k8s_pod_config
            return default_value

        mock_get_config.side_effect = _side_effect_isolation_k8s

        result = utils.combine_pod_config_fields(cluster_yaml_obj, {},
                                                 cloud=k8s_cloud,
                                                 context=k8s_context)

        # Verify Kubernetes pod config was used
        node_config = result['available_node_types']['ray_head_default'][
            'node_config']
        assert 'nodeSelector' in node_config['spec']
        assert node_config['spec']['nodeSelector']['k8s-node'] == 'true'
        assert 'ssh-node' not in node_config['spec']['nodeSelector'], \
            "SSH config leaked to Kubernetes!"

        # Verify get_effective_region_config was called with 'kubernetes'
        assert mock_get_config.call_count == 1
        mock_get_config.assert_has_calls([
            call(cloud='kubernetes',
                 region=k8s_context,
                 keys=('pod_config',),
                 default_value={}),
        ],
                                         any_order=False)


def test_hardcoded_kubernetes_functions_not_used_during_ssh_provisioning():
    """Test that functions hardcoding cloud='kubernetes' would fail
    for SSH if called."""

    from unittest.mock import patch

    from sky.utils import config_utils

    # Setup: Config with DIFFERENT custom_metadata for SSH vs Kubernetes
    config_dict = {
        'ssh': {
            'custom_metadata': {
                'metadata': {
                    'labels': {
                        'source': 'ssh-config'
                    }
                }
            }
        },
        'kubernetes': {
            'custom_metadata': {
                'metadata': {
                    'labels': {
                        'source': 'k8s-config'
                    }
                }
            }
        }
    }

    # Simulate what would happen if merge_custom_metadata was called
    # during SSH provisioning with an SSH context
    ssh_context = 'ssh-my-cluster'

    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        # Mock to return based on cloud parameter
        def get_config_side_effect(cloud,
                                   region,
                                   keys,
                                   default_value=None,
                                   override_configs=None):
            if cloud == 'kubernetes' and keys == ('custom_metadata',):
                return config_dict['kubernetes']['custom_metadata']
            elif cloud == 'ssh' and keys == ('custom_metadata',):
                return config_dict['ssh']['custom_metadata']
            return default_value

        mock_get.side_effect = get_config_side_effect

        # Call merge_custom_metadata with SSH context
        original_metadata = {}

        # This currently calls get_effective_region_config with cloud='ssh'
        utils.merge_custom_metadata(original_metadata, context=ssh_context)

        # Verify it was called with 'ssh'
        calls = mock_get.call_args_list
        custom_metadata_calls = [
            c for c in calls if c[1].get('keys') == ('custom_metadata',)
        ]

        assert len(custom_metadata_calls) >= 1
        assert custom_metadata_calls[0][1]['cloud'] == 'ssh', \
            "custom_metadata should use SSH cloud"


def test_combine_pod_config_fields_and_metadata_uses_correct_cloud():
    """Test that combine_pod_config_fields_and_metadata uses correct cloud for both parts.

    This function calls:
    1. combine_pod_config_fields
    2. combine_metadata_fields

    This test verifies that both configs are handled properly by their respective clouds.
    """
    from unittest.mock import patch

    from sky import clouds

    cluster_yaml = {
        'provider': {
            'autoscaler_service_account': {
                'metadata': {}
            },
            'autoscaler_role': {
                'metadata': {}
            },
            'autoscaler_role_binding': {
                'metadata': {}
            },
            'services': []
        },
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'containers': [{
                            'name': 'ray'
                        }]
                    },
                    'metadata': {}
                }
            }
        }
    }

    ssh_cloud = clouds.SSH()
    ssh_context = 'ssh-test-cluster'

    with patch('sky.skypilot_config.get_effective_region_config'
              ) as mock_get_config:
        config_calls = []

        def track_calls(cloud,
                        region,
                        keys,
                        default_value=None,
                        override_configs=None):
            config_calls.append({'cloud': cloud, 'keys': keys})
            return default_value or {}

        mock_get_config.side_effect = track_calls

        # Call the combined function
        result = utils.combine_pod_config_fields_and_metadata(
            cluster_yaml, {}, cloud=ssh_cloud, context=ssh_context)

        # Check calls to get_effective_region_config
        pod_config_calls = [
            c for c in config_calls if c['keys'] == ('pod_config',)
        ]
        custom_metadata_calls = [
            c for c in config_calls if c['keys'] == ('custom_metadata',)
        ]

        # pod_config should use 'ssh'
        assert len(pod_config_calls) >= 1
        assert pod_config_calls[0]['cloud'] == 'ssh', \
            "pod_config should use SSH cloud"

        # custom_metadata should use 'ssh'
        assert len(custom_metadata_calls) >= 1
        assert custom_metadata_calls[0]['cloud'] == 'ssh', \
            "custom_metadata should use SSH cloud"


@pytest.mark.parametrize('unsorted_pod_names, expected_sorted_pod_names', [
    ([
        'test-cluster-worker10', 'test-cluster-worker2', 'test-cluster-head',
        'test-cluster-worker1', 'test-cluster-worker3'
    ], [
        'test-cluster-head', 'test-cluster-worker1', 'test-cluster-worker2',
        'test-cluster-worker3', 'test-cluster-worker10'
    ]),
    ([
        'test-cluster-worker1', 'test-cluster-worker20', 'test-cluster-head',
        'test-cluster-worker3', 'test-cluster-worker2'
    ], [
        'test-cluster-head', 'test-cluster-worker1', 'test-cluster-worker2',
        'test-cluster-worker3', 'test-cluster-worker20'
    ]),
    ([
        'test-cluster-worker1', 'test-cluster-worker2', 'test-cluster-head',
        'test-cluster-worker3', 'test-cluster-worker4'
    ], [
        'test-cluster-head', 'test-cluster-worker1', 'test-cluster-worker2',
        'test-cluster-worker3', 'test-cluster-worker4'
    ]),
    ([
        'test-cluster-head', 'test-cluster-worker1', 'test-cluster-worker2',
        'test-cluster-worker3', 'test-cluster-worker4'
    ], [
        'test-cluster-head', 'test-cluster-worker1', 'test-cluster-worker2',
        'test-cluster-worker3', 'test-cluster-worker4'
    ]),
    ([
        'my-worker-head', 'my-worker-worker1', 'my-worker-worker2',
        'my-worker-worker3', 'my-worker-worker4'
    ], [
        'my-worker-head', 'my-worker-worker1', 'my-worker-worker2',
        'my-worker-worker3', 'my-worker-worker4'
    ]),
    ([
        'my-worker-head', 'my-worker-worker1', 'extra-pod', 'my-worker-worker2',
        'my-worker-worker3', 'my-worker-worker4'
    ], [
        'my-worker-head', 'my-worker-worker1', 'my-worker-worker2',
        'my-worker-worker3', 'my-worker-worker4', 'extra-pod'
    ]),
])
def test_filter_pods_sorts_by_name(unsorted_pod_names,
                                   expected_sorted_pod_names):
    """Test that filter_pods returns pods sorted correctly"""
    mock_pod_list = mock.MagicMock()
    mock_pod_list.items = []
    for pod_name in unsorted_pod_names:
        mock_pod = mock.MagicMock()
        mock_pod.metadata.name = pod_name
        mock_pod.metadata.deletion_timestamp = None
        mock_pod_list.items.append(mock_pod)

    with patch('sky.provision.kubernetes.utils.kubernetes.core_api'
              ) as mock_core_api:
        mock_core_api.return_value.list_namespaced_pod.return_value = mock_pod_list

        result = utils.filter_pods(namespace='test-namespace',
                                   context='test-context',
                                   tag_filters={'test-label': 'test-value'})

        # Verify the pods are returned in sorted order
        pod_names = list(result.keys())
        assert pod_names == expected_sorted_pod_names


class TestCheckInstanceFits:
    """Tests for check_instance_fits function."""

    def _create_mock_node(self,
                          name: str,
                          cpu_capacity: str,
                          memory_capacity: str,
                          is_ready: bool = True,
                          labels: Optional[dict] = None,
                          gpu_allocatable: Optional[str] = None,
                          ephemeral_storage_capacity: Optional[str] = None):
        """Helper to create mock Kubernetes node."""
        mock_node = mock.MagicMock()
        mock_node.metadata.name = name
        mock_node.metadata.labels = labels or {}
        mock_node.status.capacity = {
            'cpu': cpu_capacity,
            'memory': memory_capacity
        }
        mock_node.status.allocatable = {
            'cpu': cpu_capacity,
            'memory': memory_capacity
        }
        if ephemeral_storage_capacity is not None:
            mock_node.status.capacity[
                'ephemeral-storage'] = ephemeral_storage_capacity
        if gpu_allocatable is not None:
            mock_node.status.allocatable['nvidia.com/gpu'] = gpu_allocatable
        mock_node.is_ready.return_value = is_ready
        return mock_node

    def test_cpu_instance_fits_on_cluster(self):
        """Test CPU-only instance that fits on the cluster."""
        mock_node = self._create_mock_node(name='cpu-node-1',
                                           cpu_capacity='16',
                                           memory_capacity='64Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB')
            assert fits is True
            assert reason is None

    def test_cpu_instance_does_not_fit_insufficient_cpu(self):
        """Test CPU-only instance that doesn't fit due to insufficient CPU."""
        mock_node = self._create_mock_node(name='small-node',
                                           cpu_capacity='2',
                                           memory_capacity='64Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--8GB')
            assert fits is False
            assert reason is not None
            assert 'CPU' in reason

    def test_cpu_instance_does_not_fit_insufficient_memory(self):
        """Test CPU-only instance that doesn't fit due to insufficient memory."""
        mock_node = self._create_mock_node(name='low-memory-node',
                                           cpu_capacity='16',
                                           memory_capacity='8Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB')
            assert fits is False
            assert reason is not None
            assert 'memory' in reason.lower()

    def test_cpu_instance_no_ready_nodes(self):
        """Test CPU-only instance when no nodes are ready."""
        mock_node = self._create_mock_node(name='not-ready-node',
                                           cpu_capacity='16',
                                           memory_capacity='64Gi',
                                           is_ready=False)

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB')
            assert fits is False
            assert reason is not None
            assert 'No ready nodes' in reason

    def test_cpu_instance_fits_with_ephemeral_storage(self):
        """Test instance fits when ephemeral storage requirement is met."""
        mock_node = self._create_mock_node(name='cpu-node-1',
                                           cpu_capacity='16',
                                           memory_capacity='64Gi',
                                           ephemeral_storage_capacity='200Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB',
                                                     ephemeral_storage_gb=100)
            assert fits is True
            assert reason is None

    def test_cpu_instance_does_not_fit_insufficient_ephemeral_storage(self):
        """Test instance does not fit due to insufficient ephemeral storage."""
        mock_node = self._create_mock_node(name='cpu-node-1',
                                           cpu_capacity='16',
                                           memory_capacity='64Gi',
                                           ephemeral_storage_capacity='50Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB',
                                                     ephemeral_storage_gb=100)
            assert fits is False
            assert reason is not None
            assert 'ephemeral storage' in reason.lower()

    def test_cpu_instance_missing_ephemeral_storage_capacity(self):
        """Test instance does not fit when node reports no ephemeral storage."""
        mock_node = self._create_mock_node(name='cpu-node-1',
                                           cpu_capacity='16',
                                           memory_capacity='64Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB',
                                                     ephemeral_storage_gb=100)
            assert fits is False
            assert reason is not None
            assert 'ephemeral storage' in reason.lower()

    def test_gpu_instance_fits_on_cluster(self):
        """Test GPU instance that fits on the cluster."""
        mock_node = self._create_mock_node(
            name='gpu-node-1',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-accelerator': 'nvidia-tesla-v100',
            },
            gpu_allocatable='4')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-accelerator',
                                   ['nvidia-tesla-v100'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.get_node_accelerator_count',
                       return_value=4):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '8CPU--32GB--V100:2')
            assert fits is True
            assert reason is None

    def test_gpu_instance_gpu_type_not_available(self):
        """Test GPU instance when GPU type is not available on cluster."""
        mock_node = self._create_mock_node(name='cpu-node',
                                           cpu_capacity='32',
                                           memory_capacity='128Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       side_effect=exceptions.ResourcesUnavailableError('A100 not found')):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '8CPU--32GB--A100:1')
            assert fits is False
            assert reason is not None
            assert 'A100 not found' in reason

    def test_gpu_instance_no_ready_gpu_nodes(self):
        """Test GPU instance when no ready GPU nodes are available."""
        mock_node = self._create_mock_node(
            name='gpu-node-not-ready',
            cpu_capacity='32',
            memory_capacity='128Gi',
            is_ready=False,
            labels={
                'cloud.google.com/gke-accelerator': 'nvidia-tesla-v100',
            },
            gpu_allocatable='4')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-accelerator',
                                   ['nvidia-tesla-v100'], None, None)):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '8CPU--32GB--V100:2')
            assert fits is False
            assert reason is not None
            assert 'No ready GPU nodes' in reason

    def test_gpu_instance_insufficient_gpu_count(self):
        """Test GPU instance when nodes don't have enough GPUs."""
        mock_node = self._create_mock_node(
            name='gpu-node-1',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-accelerator': 'nvidia-tesla-v100',
            },
            gpu_allocatable='2')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-accelerator',
                                   ['nvidia-tesla-v100'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.get_node_accelerator_count',
                       return_value=2):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '8CPU--32GB--V100:4')
            assert fits is False
            assert reason is not None
            assert 'No GPU nodes found with' in reason

    def test_gpu_instance_insufficient_cpu_on_gpu_node(self):
        """Test GPU instance when GPU nodes don't have enough CPU."""
        mock_node = self._create_mock_node(
            name='gpu-node-low-cpu',
            cpu_capacity='4',  # Only 4 CPUs
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-accelerator': 'nvidia-tesla-v100',
            },
            gpu_allocatable='4')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-accelerator',
                                   ['nvidia-tesla-v100'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.get_node_accelerator_count',
                       return_value=4):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '8CPU--32GB--V100:2')
            assert fits is False
            assert reason is not None
            assert 'CPUs' in reason

    def test_multiple_nodes_one_fits(self):
        """Test that instance fits when at least one node has sufficient resources."""
        small_node = self._create_mock_node(name='small-node',
                                            cpu_capacity='4',
                                            memory_capacity='16Gi')
        large_node = self._create_mock_node(name='large-node',
                                            cpu_capacity='32',
                                            memory_capacity='128Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[small_node, large_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '16CPU--64GB')
            assert fits is True
            assert reason is None

    def test_empty_cluster(self):
        """Test when cluster has no nodes."""
        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '4CPU--16GB')
            assert fits is False
            assert reason is not None
            assert 'No ready nodes' in reason

    def test_tpu_instance_fits(self):
        """Test TPU instance that fits on the cluster."""
        mock_node = self._create_mock_node(
            name='tpu-node-1',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-accelerator': 'tpu-v4-podslice',
                'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
                'cloud.google.com/gke-accelerator-count': '8',
                'cloud.google.com/gke-tpu-topology': '2x4'
            })
        mock_node.status.allocatable['google.com/tpu'] = '8'

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-tpu-accelerator',
                                   ['tpu-v4-podslice'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.is_tpu_on_gke',
                       return_value=True), \
             mock.patch('sky.provision.kubernetes.utils.normalize_tpu_accelerator_name',
                       return_value=('tpu-v4-podslice', 8)), \
             mock.patch('sky.provision.kubernetes.utils.is_multi_host_tpu',
                       return_value=False):
            fits, reason = utils.check_instance_fits(
                'test-context', '8CPU--32GB--tpu-v4-podslice:8')
            assert fits is True
            assert reason is None

    def test_context_none(self):
        """Test with None context."""
        mock_node = self._create_mock_node(name='node-1',
                                           cpu_capacity='16',
                                           memory_capacity='64Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits(None, '4CPU--16GB')
            assert fits is True
            assert reason is None

    def test_millicore_cpu_capacity(self):
        """Test node with millicore CPU capacity."""
        mock_node = self._create_mock_node(
            name='millicore-node',
            cpu_capacity='4000m',  # 4 CPUs in millicore
            memory_capacity='64Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            # Requesting 2 CPUs should fit on a 4 CPU node
            fits, reason = utils.check_instance_fits('test-context',
                                                     '2CPU--16GB')
            assert fits is True
            assert reason is None

    def test_fractional_cpu_instance(self):
        """Test instance with fractional CPU request."""
        mock_node = self._create_mock_node(name='node-1',
                                           cpu_capacity='4',
                                           memory_capacity='16Gi')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=[mock_node]):
            fits, reason = utils.check_instance_fits('test-context',
                                                     '0.5CPU--2GB')
            assert fits is True
            assert reason is None

    def test_tpu_multi_host_skipped(self):
        """Test that multi-host TPU nodes are skipped.

        When a TPU node is a multi-host configuration, it should be skipped
        during the check, and if no single-host TPU nodes match, the check fails.
        """
        # Multi-host TPU node that should be skipped
        mock_multi_host_node = self._create_mock_node(
            name='tpu-multi-host-node',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
                'cloud.google.com/gke-accelerator-count': '8',
                'cloud.google.com/gke-tpu-topology': '4x4',
                'cloud.google.com/gke-tpu-node-pool-type': 'multi-host'
            })
        mock_multi_host_node.status.allocatable['google.com/tpu'] = '8'

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_multi_host_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-tpu-accelerator',
                                   ['tpu-v4-podslice'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.is_tpu_on_gke',
                       return_value=True), \
             mock.patch('sky.provision.kubernetes.utils.normalize_tpu_accelerator_name',
                       return_value=('tpu-v4-podslice', 8)), \
             mock.patch('sky.provision.kubernetes.utils.is_multi_host_tpu',
                       return_value=True):
            fits, reason = utils.check_instance_fits(
                'test-context', '8CPU--32GB--tpu-v4-podslice:8')
            # Should fail because multi-host TPU is skipped and no other TPU found
            assert fits is False
            assert reason is not None
            assert 'Requested TPU type was not found' in reason

    def test_tpu_chip_count_mismatch(self):
        """Test TPU instance with mismatched chip count.

        When TPU type matches but chip count doesn't match, the function
        returns a list of available TPU configurations.
        """
        # TPU node with 4 chips, but we request 8
        mock_tpu_node = self._create_mock_node(
            name='tpu-node-4chip',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
                'cloud.google.com/gke-accelerator-count': '4',
                'cloud.google.com/gke-tpu-topology': '2x2'
            })
        mock_tpu_node.status.allocatable['google.com/tpu'] = '4'

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_tpu_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-tpu-accelerator',
                                   ['tpu-v4-podslice'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.is_tpu_on_gke',
                       return_value=True), \
             mock.patch('sky.provision.kubernetes.utils.normalize_tpu_accelerator_name',
                       return_value=('tpu-v4-podslice', 8)), \
             mock.patch('sky.provision.kubernetes.utils.is_multi_host_tpu',
                       return_value=False):
            fits, reason = utils.check_instance_fits(
                'test-context', '8CPU--32GB--tpu-v4-podslice:8')
            assert fits is False
            assert reason is not None
            # Should mention available TPU types
            assert 'tpu-v4-podslice:4' in reason
            assert 'Requested TPU type was not found' in reason

    def test_gpu_label_values_none(self):
        """Test when get_accelerator_label_key_values returns None for values.

        When gpu_label_values is None, it should be converted to empty list,
        resulting in no matching GPU nodes found.
        """
        mock_node = self._create_mock_node(
            name='gpu-node',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-accelerator': 'nvidia-tesla-v100',
            },
            gpu_allocatable='4')

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-accelerator',
                                   None, None, None)):  # None for gpu_label_values
            fits, reason = utils.check_instance_fits('test-context',
                                                     '8CPU--32GB--V100:2')
            assert fits is False
            assert reason is not None
            assert 'No ready GPU nodes found' in reason

    def test_tpu_fits_returns_with_reason(self):
        """Test TPU instance that fits.

        This tests the path where check_tpu_fits returns True with reason=None.
        """
        mock_tpu_node = self._create_mock_node(
            name='tpu-node-1',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
                'cloud.google.com/gke-accelerator-count': '8',
                'cloud.google.com/gke-tpu-topology': '2x4'
            })
        mock_tpu_node.status.allocatable['google.com/tpu'] = '8'

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_tpu_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-tpu-accelerator',
                                   ['tpu-v4-podslice'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.is_tpu_on_gke',
                       return_value=True), \
             mock.patch('sky.provision.kubernetes.utils.normalize_tpu_accelerator_name',
                       return_value=('tpu-v4-podslice', 8)), \
             mock.patch('sky.provision.kubernetes.utils.is_multi_host_tpu',
                       return_value=False):
            fits, reason = utils.check_instance_fits(
                'test-context', '8CPU--32GB--tpu-v4-podslice:8')
            assert fits is True
            assert reason is None

    def test_tpu_does_not_fit(self):
        """Test TPU instance that doesn't fit.

        When check_tpu_fits returns (False, reason_string), it should return False and the reason.
        """
        # TPU node with different chip count
        mock_tpu_node = self._create_mock_node(
            name='tpu-node-4chip',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={
                'cloud.google.com/gke-tpu-accelerator': 'tpu-v4-podslice',
                'cloud.google.com/gke-accelerator-count': '4',
                'cloud.google.com/gke-tpu-topology': '2x2'
            })
        mock_tpu_node.status.allocatable['google.com/tpu'] = '4'

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                       return_value=[mock_tpu_node]), \
             mock.patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values',
                       return_value=('cloud.google.com/gke-tpu-accelerator',
                                   ['tpu-v4-podslice'], None, None)), \
             mock.patch('sky.provision.kubernetes.utils.is_tpu_on_gke',
                       return_value=True), \
             mock.patch('sky.provision.kubernetes.utils.normalize_tpu_accelerator_name',
                       return_value=('tpu-v4-podslice', 8)), \
             mock.patch('sky.provision.kubernetes.utils.is_multi_host_tpu',
                       return_value=False):
            fits, reason = utils.check_instance_fits(
                'test-context', '8CPU--32GB--tpu-v4-podslice:8')
            assert fits is False
            assert reason is not None
            assert 'Requested TPU type was not found' in reason

    def test_gpu_instance_mixed_sku_ignores_larger_other_gpu_node(self):
        """Larger nodes of another GPU SKU cannot satisfy CPU/mem or GPU count."""
        a100_node = self._create_mock_node(
            name='a100-node',
            cpu_capacity='128',
            memory_capacity='1024Gi',
            labels={'skypilot.co/accelerator': 'a100'},
            gpu_allocatable='8')
        h100_node = self._create_mock_node(
            name='h100-node',
            cpu_capacity='32',
            memory_capacity='128Gi',
            labels={'skypilot.co/accelerator': 'h100'},
            gpu_allocatable='4')

        with mock.patch(
                'sky.provision.kubernetes.utils.get_kubernetes_nodes',
                return_value=[a100_node, h100_node]), mock.patch(
                    'sky.provision.kubernetes.utils.'
                    'get_accelerator_label_key_values',
                    return_value=('skypilot.co/accelerator', ['h100'], None,
                                  None)
                ), mock.patch(
                    'sky.provision.kubernetes.utils.get_node_accelerator_count',
                    side_effect=lambda _ctx, alloc: int(
                        alloc.get('nvidia.com/gpu', 0))):
            # A100 node has 128 CPUs / 1024Gi, but H100 node only has 32 / 128Gi.
            fits, reason = utils.check_instance_fits('test-context',
                                                     '64CPU--256GB--H100:4')
            assert fits is False
            assert reason is not None
            assert 'GPU nodes with H100 do not have enough CPU' in reason

            # A100 node has 8 GPUs, but H100 node only has 4 GPUs.
            fits, reason = utils.check_instance_fits('test-context',
                                                     '16CPU--64GB--H100:8')
            assert fits is False
            assert reason is not None
            assert 'No GPU nodes found with 8 or more GPUs.' in reason


class TestV1Node(unittest.TestCase):
    """Tests for V1Node dataclass and its methods."""

    def _create_v1node(self,
                       name: str = 'test-node',
                       labels: Optional[dict] = None,
                       conditions: Optional[list] = None,
                       unschedulable: bool = False,
                       taints: Optional[list] = None) -> utils.V1Node:
        """Helper to create a V1Node for testing."""
        if labels is None:
            labels = {}
        if conditions is None:
            conditions = []
        if taints is None:
            taints = []

        return utils.V1Node(metadata=utils.V1ObjectMeta(name=name,
                                                        labels=labels),
                            status=utils.V1NodeStatus(
                                allocatable={
                                    'cpu': '4',
                                    'memory': '16Gi'
                                },
                                capacity={
                                    'cpu': '4',
                                    'memory': '16Gi'
                                },
                                addresses=[
                                    utils.V1NodeAddress(type='InternalIP',
                                                        address='10.0.0.1')
                                ],
                                conditions=[
                                    utils.V1NodeCondition(type=c['type'],
                                                          status=c['status'])
                                    for c in conditions
                                ]),
                            spec=utils.V1NodeSpec(unschedulable=unschedulable,
                                                  taints=[
                                                      utils.V1Taint(
                                                          key=t['key'],
                                                          effect=t['effect'],
                                                          value=t.get('value'))
                                                      for t in taints
                                                  ]))

    def test_is_ready_true(self):
        """Test is_ready returns True when node has Ready condition with status True."""
        node = self._create_v1node(conditions=[{
            'type': 'Ready',
            'status': 'True'
        }])
        assert node.is_ready() is True

    def test_is_ready_false(self):
        """Test is_ready returns False when node has Ready condition with status False."""
        node = self._create_v1node(conditions=[{
            'type': 'Ready',
            'status': 'False'
        }])
        assert node.is_ready() is False

    def test_is_ready_no_condition(self):
        """Test is_ready returns False when node has no Ready condition."""
        node = self._create_v1node(conditions=[{
            'type': 'DiskPressure',
            'status': 'False'
        }])
        assert node.is_ready() is False

    def test_is_ready_unknown_status(self):
        """Test is_ready returns False when Ready condition has Unknown status."""
        node = self._create_v1node(conditions=[{
            'type': 'Ready',
            'status': 'Unknown'
        }])
        assert node.is_ready() is False

    def test_is_cordoned_true(self):
        """Test is_cordoned returns True when unschedulable is True."""
        node = self._create_v1node(unschedulable=True)
        assert node.is_cordoned() is True

    def test_is_cordoned_false(self):
        """Test is_cordoned returns False when unschedulable is False."""
        node = self._create_v1node(unschedulable=False)
        assert node.is_cordoned() is False

    def test_get_taints_all(self):
        """Test get_taints returns all taints by default."""
        node = self._create_v1node(taints=[
            {
                'key': 'nvidia.com/gpu',
                'effect': 'NoSchedule',
                'value': 'true'
            },
            {
                'key': 'dedicated',
                'effect': 'NoExecute',
                'value': 'gpu'
            },
        ])
        taints = node.get_taints()
        assert len(taints) == 2
        assert taints[0]['key'] == 'nvidia.com/gpu'
        assert taints[1]['key'] == 'dedicated'

    def test_get_taints_exclude_cordon(self):
        """Test get_taints excludes cordon taint when exclude_cordon=True."""
        node = self._create_v1node(taints=[
            {
                'key': 'node.kubernetes.io/unschedulable',
                'effect': 'NoSchedule'
            },
            {
                'key': 'dedicated',
                'effect': 'NoSchedule',
                'value': 'gpu'
            },
        ])
        taints = node.get_taints(exclude_cordon=True)
        assert len(taints) == 1
        assert taints[0]['key'] == 'dedicated'

    def test_get_taints_exclude_not_ready_noschedule(self):
        """Test get_taints excludes not ready taint with NoSchedule effect."""
        node = self._create_v1node(taints=[
            {
                'key': 'node.kubernetes.io/unreachable',
                'effect': 'NoSchedule'
            },
            {
                'key': 'dedicated',
                'effect': 'NoSchedule',
                'value': 'gpu'
            },
        ])
        taints = node.get_taints(exclude_not_ready=True)
        assert len(taints) == 1
        assert taints[0]['key'] == 'dedicated'

    def test_get_taints_exclude_not_ready_noexecute(self):
        """Test get_taints excludes not ready taint with NoExecute effect."""
        node = self._create_v1node(taints=[
            {
                'key': 'node.kubernetes.io/unreachable',
                'effect': 'NoExecute'
            },
            {
                'key': 'dedicated',
                'effect': 'NoSchedule',
                'value': 'gpu'
            },
        ])
        taints = node.get_taints(exclude_not_ready=True)
        assert len(taints) == 1
        assert taints[0]['key'] == 'dedicated'

    def test_get_taints_exclude_not_ready_keeps_other_effects(self):
        """Test get_taints keeps unreachable taint with other effects."""
        node = self._create_v1node(taints=[
            {
                'key': 'node.kubernetes.io/unreachable',
                'effect': 'PreferNoSchedule'
            },
            {
                'key': 'dedicated',
                'effect': 'NoSchedule',
                'value': 'gpu'
            },
        ])
        taints = node.get_taints(exclude_not_ready=True)
        assert len(taints) == 2
        keys = [t['key'] for t in taints]
        assert 'node.kubernetes.io/unreachable' in keys

    def test_get_taints_exclude_effects(self):
        """Test get_taints excludes taints with specified effects."""
        node = self._create_v1node(taints=[
            {
                'key': 'nvidia.com/gpu',
                'effect': 'NoSchedule'
            },
            {
                'key': 'dedicated',
                'effect': 'PreferNoSchedule'
            },
            {
                'key': 'critical',
                'effect': 'NoExecute'
            },
        ])
        taints = node.get_taints(exclude_effects=['PreferNoSchedule'])
        assert len(taints) == 2
        effects = [t['effect'] for t in taints]
        assert 'PreferNoSchedule' not in effects

    def test_get_taints_exclude_keys(self):
        """Test get_taints excludes taints with specified keys."""
        node = self._create_v1node(taints=[
            {
                'key': 'nvidia.com/gpu',
                'effect': 'NoSchedule'
            },
            {
                'key': 'dedicated',
                'effect': 'NoSchedule'
            },
        ])
        taints = node.get_taints(exclude_keys=['nvidia.com/gpu'])
        assert len(taints) == 1
        assert taints[0]['key'] == 'dedicated'

    def test_get_taints_empty(self):
        """Test get_taints returns empty list when node has no taints."""
        node = self._create_v1node(taints=[])
        taints = node.get_taints()
        assert len(taints) == 0


class TestGetHandledTaintKeys(unittest.TestCase):
    """Tests for get_handled_taint_keys function."""

    def test_default_keys(self):
        """Test that default keys include TPU and GPU resource keys."""
        with mock.patch.dict(os.environ, {}, clear=True):
            # Remove CUSTOM_GPU_RESOURCE_KEY if it exists
            if 'CUSTOM_GPU_RESOURCE_KEY' in os.environ:
                del os.environ['CUSTOM_GPU_RESOURCE_KEY']
            keys = utils.get_handled_taint_keys()
            assert utils.TPU_RESOURCE_KEY in keys
            assert 'nvidia.com/gpu' in keys
            assert 'amd.com/gpu' in keys

    def test_custom_key_included(self):
        """Test that custom GPU resource key is included when env var is set."""
        with mock.patch.dict(os.environ,
                             {'CUSTOM_GPU_RESOURCE_KEY': 'custom.io/gpu'}):
            keys = utils.get_handled_taint_keys()
            assert 'custom.io/gpu' in keys
            assert utils.TPU_RESOURCE_KEY in keys
            assert 'nvidia.com/gpu' in keys


class TestAllowedNodesFiltering:
    """Tests for _filter_allowed_nodes() discovery filtering."""

    def _create_node(self,
                     name: str,
                     labels: Optional[dict] = None,
                     internal_ip: Optional[str] = None,
                     external_ip: Optional[str] = None) -> utils.V1Node:
        """Helper to create a V1Node with addresses for filtering tests."""
        addresses = []
        if internal_ip:
            addresses.append(
                utils.V1NodeAddress(type='InternalIP', address=internal_ip))
        if external_ip:
            addresses.append(
                utils.V1NodeAddress(type='ExternalIP', address=external_ip))
        return utils.V1Node(
            metadata=utils.V1ObjectMeta(name=name, labels=labels or {}),
            status=utils.V1NodeStatus(
                allocatable={
                    'cpu': '4',
                    'memory': '16Gi'
                },
                capacity={
                    'cpu': '4',
                    'memory': '16Gi'
                },
                addresses=addresses,
                conditions=[utils.V1NodeCondition(type='Ready',
                                                  status='True')]),
            spec=utils.V1NodeSpec(unschedulable=False, taints=[]))

    def _make_nodes(self):
        """Create a standard set of test nodes."""
        return [
            self._create_node('gpu-node-1',
                              labels={
                                  'pool': 'gpu',
                                  'team': 'research'
                              },
                              internal_ip='10.0.1.1'),
            self._create_node('gpu-node-2',
                              labels={
                                  'pool': 'gpu',
                                  'team': 'platform'
                              },
                              internal_ip='10.0.1.2'),
            self._create_node('cpu-node-1',
                              labels={
                                  'pool': 'cpu',
                                  'team': 'research'
                              },
                              internal_ip='10.0.2.1'),
            self._create_node('cpu-node-2',
                              labels={
                                  'pool': 'cpu',
                                  'team': 'platform'
                              },
                              internal_ip='10.0.2.2',
                              external_ip='203.0.113.5'),
        ]

    def test_filter_no_config(self):
        """No allowed_nodes config returns all nodes."""
        nodes = self._make_nodes()
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=None):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert len(result) == 4

    def test_filter_empty_config(self):
        """allowed_nodes: {} returns all nodes."""
        nodes = self._make_nodes()
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value={}):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert len(result) == 4

    def test_filter_label_selector_single(self):
        """Single label matches nodes with that label."""
        nodes = self._make_nodes()
        config = {'label_selector': {'pool': 'gpu'}}
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert sorted(
            n.metadata.name for n in result) == ['gpu-node-1', 'gpu-node-2']

    def test_filter_label_selector_multiple_or(self):
        """Multiple labels are OR'd: pool=gpu OR team=research."""
        nodes = self._make_nodes()
        config = {'label_selector': {'pool': 'gpu', 'team': 'research'}}
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        # gpu-node-1 (pool=gpu), gpu-node-2 (pool=gpu), cpu-node-1 (team=research)
        assert sorted(n.metadata.name for n in result) == [
            'cpu-node-1', 'gpu-node-1', 'gpu-node-2'
        ]

    def test_filter_names(self):
        """Names list matches by node name."""
        nodes = self._make_nodes()
        config = {'names': ['gpu-node-1', 'cpu-node-2']}
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert sorted(
            n.metadata.name for n in result) == ['cpu-node-2', 'gpu-node-1']

    def test_filter_ips_internal(self):
        """IPs match against InternalIP addresses."""
        nodes = self._make_nodes()
        config = {'ips': ['10.0.1.1', '10.0.2.2']}
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert sorted(
            n.metadata.name for n in result) == ['cpu-node-2', 'gpu-node-1']

    def test_filter_ips_external(self):
        """IPs match against ExternalIP addresses."""
        nodes = self._make_nodes()
        config = {'ips': ['203.0.113.5']}
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert [n.metadata.name for n in result] == ['cpu-node-2']

    def test_filter_combined_or(self):
        """Labels + names + IPs all OR'd together."""
        nodes = self._make_nodes()
        # pool=gpu -> gpu-node-1, gpu-node-2
        # names=[cpu-node-1]
        # ips=[10.0.2.2] -> cpu-node-2
        config = {
            'label_selector': {
                'pool': 'gpu'
            },
            'names': ['cpu-node-1'],
            'ips': ['10.0.2.2'],
        }
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert sorted(n.metadata.name for n in result) == [
            'cpu-node-1', 'cpu-node-2', 'gpu-node-1', 'gpu-node-2'
        ]

    def test_filter_no_matches(self):
        """Config set but nothing matches returns empty list."""
        nodes = self._make_nodes()
        config = {'label_selector': {'pool': 'nonexistent'}}
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        assert not result

    def test_filter_no_duplicates(self):
        """Node matching multiple criteria is only included once."""
        nodes = self._make_nodes()
        # gpu-node-1 matches both label and name
        config = {
            'label_selector': {
                'pool': 'gpu'
            },
            'names': ['gpu-node-1'],
        }
        with mock.patch('sky.skypilot_config.get_effective_region_config',
                        return_value=config):
            result = utils._filter_allowed_nodes(nodes, context='test')
        names = [n.metadata.name for n in result]
        assert names.count('gpu-node-1') == 1
        assert sorted(names) == ['gpu-node-1', 'gpu-node-2']


class TestAllowedNodesScheduling:
    """Tests for allowed_nodes scheduling enforcement (nodeAffinity injection).

    These test the logic that injects nodeAffinity constraints into pod specs
    to ensure pods only land on allowed nodes. Pod specs are modeled after
    what the kubernetes-ray.yml.j2 template actually generates.
    """

    def _make_pod_spec_gpu(self):
        """A GPU workload pod spec as generated by the template.

        The template produces:
        - requiredDuringScheduling with GPU label matchExpression
        - podAffinity for GPU binpacking (co-locate on same node)
        - GPU resource limits
        """
        return {
            'metadata': {
                'labels': {}
            },
            'spec': {
                'containers': [{
                    'resources': {
                        'limits': {
                            'nvidia.com/gpu': '1'
                        }
                    }
                }],
                'affinity': {
                    'nodeAffinity': {
                        'requiredDuringSchedulingIgnoredDuringExecution': {
                            'nodeSelectorTerms': [{
                                'matchExpressions': [{
                                    'key': 'cloud.google.com/gke-accelerator',
                                    'operator': 'In',
                                    'values': ['nvidia-a100'],
                                }]
                            }]
                        }
                    },
                    'podAffinity': {
                        'preferredDuringSchedulingIgnoredDuringExecution': [{
                            'weight': 1,
                            'podAffinityTerm': {
                                'labelSelector': {
                                    'matchExpressions': [{
                                        'key': 'skypilot-binpack',
                                        'operator': 'In',
                                        'values': ['gpu'],
                                    }]
                                },
                                'topologyKey': 'kubernetes.io/hostname',
                            },
                        }]
                    },
                },
            },
        }

    def _make_pod_spec_cpu_on_gpu_cluster(self):
        """A CPU-only workload on a cluster that has GPUs.

        The template produces:
        - NO requiredDuringScheduling (no GPU constraint)
        - preferredDuringScheduling to AVOID GPU nodes (DoesNotExist)
        - NO podAffinity (no binpacking needed)
        - CPU-only resource limits
        """
        return {
            'metadata': {
                'labels': {}
            },
            'spec': {
                'containers': [{
                    'resources': {
                        'limits': {
                            'cpu': '4',
                            'memory': '8Gi'
                        }
                    }
                }],
                'affinity': {
                    'nodeAffinity': {
                        'preferredDuringSchedulingIgnoredDuringExecution': [{
                            'weight': 1,
                            'preference': {
                                'matchExpressions': [{
                                    'key': 'cloud.google.com/gke-accelerator',
                                    'operator': 'DoesNotExist',
                                }]
                            },
                        }]
                    }
                },
            },
        }

    def _make_pod_spec_cpu_no_gpus_in_cluster(self):
        """A CPU-only workload on a cluster with no GPUs at all.

        The template produces NO affinity block at all when there are no
        GPU labels to avoid and no GPUs to require.
        """
        return {
            'metadata': {
                'labels': {}
            },
            'spec': {
                'containers': [{
                    'resources': {
                        'limits': {
                            'cpu': '4',
                            'memory': '8Gi'
                        }
                    }
                }],
            },
        }

    def _make_filtered_nodes(self):
        """Create mock filtered nodes with kubernetes.io/hostname labels."""
        nodes = []
        for name, hostname, ip in [
            ('node-a', 'node-a', '10.0.1.1'),
            ('node-b', 'node-b', '10.0.1.2'),
        ]:
            nodes.append(
                utils.V1Node(metadata=utils.V1ObjectMeta(
                    name=name,
                    labels={
                        'kubernetes.io/hostname': hostname,
                        'pool': 'gpu'
                    }),
                             status=utils.V1NodeStatus(
                                 allocatable={
                                     'cpu': '4',
                                     'memory': '16Gi'
                                 },
                                 capacity={
                                     'cpu': '4',
                                     'memory': '16Gi'
                                 },
                                 addresses=[
                                     utils.V1NodeAddress(type='InternalIP',
                                                         address=ip)
                                 ],
                                 conditions=[
                                     utils.V1NodeCondition(type='Ready',
                                                           status='True')
                                 ]),
                             spec=utils.V1NodeSpec(unschedulable=False,
                                                   taints=[])))
        return nodes

    # Shared sub-expressions used in expected outputs.
    _GPU_EXPR = {
        'key': 'cloud.google.com/gke-accelerator',
        'operator': 'In',
        'values': ['nvidia-a100'],
    }
    _HOSTNAME_EXPR = {
        'key': 'kubernetes.io/hostname',
        'operator': 'In',
        'values': ['node-a', 'node-b'],
    }
    _POD_AFFINITY = {
        'podAffinity': {
            'preferredDuringSchedulingIgnoredDuringExecution': [{
                'weight': 1,
                'podAffinityTerm': {
                    'labelSelector': {
                        'matchExpressions': [{
                            'key': 'skypilot-binpack',
                            'operator': 'In',
                            'values': ['gpu'],
                        }]
                    },
                    'topologyKey': 'kubernetes.io/hostname',
                },
            }]
        }
    }
    _PREFERRED_AVOID_GPU = {
        'preferredDuringSchedulingIgnoredDuringExecution': [{
            'weight': 1,
            'preference': {
                'matchExpressions': [{
                    'key': 'cloud.google.com/gke-accelerator',
                    'operator': 'DoesNotExist',
                }]
            },
        }]
    }

    def test_scheduling_labels_only_gpu_workload(self):
        """Label-only config + GPU pod: cross-product with existing GPU term."""
        pod_spec = self._make_pod_spec_gpu()
        config = {'label_selector': {'pool': 'gpu', 'team': 'research'}}

        result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
            pod_spec['spec']),
                                                     config,
                                                     context='test')

        assert result == {
            'containers': [{
                'resources': {
                    'limits': {
                        'nvidia.com/gpu': '1'
                    }
                }
            }],
            'affinity': {
                'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [
                            {
                                'matchExpressions': [
                                    self._GPU_EXPR,
                                    {
                                        'key': 'pool',
                                        'operator': 'In',
                                        'values': ['gpu']
                                    },
                                ]
                            },
                            {
                                'matchExpressions': [
                                    self._GPU_EXPR,
                                    {
                                        'key': 'team',
                                        'operator': 'In',
                                        'values': ['research']
                                    },
                                ]
                            },
                        ]
                    }
                },
                **self._POD_AFFINITY,
            },
        }

    def test_scheduling_labels_only_cpu_on_gpu_cluster(self):
        """Label-only config + CPU pod on GPU cluster."""
        pod_spec = self._make_pod_spec_cpu_on_gpu_cluster()
        config = {'label_selector': {'pool': 'gpu', 'team': 'research'}}

        result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
            pod_spec['spec']),
                                                     config,
                                                     context='test')

        assert result == {
            'containers': [{
                'resources': {
                    'limits': {
                        'cpu': '4',
                        'memory': '8Gi'
                    }
                }
            }],
            'affinity': {
                'nodeAffinity': {
                    **self._PREFERRED_AVOID_GPU,
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [
                            {
                                'matchExpressions': [{
                                    'key': 'pool',
                                    'operator': 'In',
                                    'values': ['gpu']
                                },]
                            },
                            {
                                'matchExpressions': [{
                                    'key': 'team',
                                    'operator': 'In',
                                    'values': ['research']
                                },]
                            },
                        ]
                    },
                },
            },
        }

    def test_scheduling_labels_only_cpu_no_gpus(self):
        """Label-only config + CPU pod on cluster with no GPUs."""
        pod_spec = self._make_pod_spec_cpu_no_gpus_in_cluster()
        config = {'label_selector': {'pool': 'cpu'}}

        result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
            pod_spec['spec']),
                                                     config,
                                                     context='test')

        assert result == {
            'containers': [{
                'resources': {
                    'limits': {
                        'cpu': '4',
                        'memory': '8Gi'
                    }
                }
            }],
            'affinity': {
                'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [{
                            'matchExpressions': [{
                                'key': 'pool',
                                'operator': 'In',
                                'values': ['cpu']
                            },]
                        },]
                    },
                },
            },
        }

    def test_scheduling_with_names_gpu_workload(self):
        """Names config + GPU pod: hostname added to existing GPU term."""
        pod_spec = self._make_pod_spec_gpu()
        config = {'names': ['node-a', 'node-b']}
        filtered_nodes = self._make_filtered_nodes()

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=filtered_nodes):
            result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
                pod_spec['spec']),
                                                         config,
                                                         context='test')

        assert result == {
            'containers': [{
                'resources': {
                    'limits': {
                        'nvidia.com/gpu': '1'
                    }
                }
            }],
            'affinity': {
                'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [{
                            'matchExpressions': [
                                self._GPU_EXPR,
                                self._HOSTNAME_EXPR,
                            ]
                        }]
                    }
                },
                **self._POD_AFFINITY,
            },
        }

    def test_scheduling_with_ips_cpu_on_gpu_cluster(self):
        """IPs config + CPU pod on GPU cluster: hostname term created."""
        pod_spec = self._make_pod_spec_cpu_on_gpu_cluster()
        config = {'ips': ['10.0.1.1', '10.0.1.2']}
        filtered_nodes = self._make_filtered_nodes()

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=filtered_nodes):
            result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
                pod_spec['spec']),
                                                         config,
                                                         context='test')

        assert result == {
            'containers': [{
                'resources': {
                    'limits': {
                        'cpu': '4',
                        'memory': '8Gi'
                    }
                }
            }],
            'affinity': {
                'nodeAffinity': {
                    **self._PREFERRED_AVOID_GPU,
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [{
                            'matchExpressions': [self._HOSTNAME_EXPR]
                        }]
                    },
                },
            },
        }

    def test_scheduling_labels_and_names_gpu_workload(self):
        """Labels + names combined with GPU pod.

        Labels produce dynamic terms, names produce a hostname term
        (only for the named node). All are cross-producted with the
        existing GPU term.
        """
        pod_spec = self._make_pod_spec_gpu()
        config = {
            'label_selector': {
                'pool': 'gpu'
            },
            'names': ['node-a'],
        }
        filtered_nodes = self._make_filtered_nodes()

        with mock.patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                        return_value=filtered_nodes):
            result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
                pod_spec['spec']),
                                                         config,
                                                         context='test')

        assert result == {
            'containers': [{
                'resources': {
                    'limits': {
                        'nvidia.com/gpu': '1'
                    }
                }
            }],
            'affinity': {
                'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [
                            # Label term: GPU AND pool=gpu (dynamic)
                            {
                                'matchExpressions': [
                                    self._GPU_EXPR,
                                    {
                                        'key': 'pool',
                                        'operator': 'In',
                                        'values': ['gpu']
                                    },
                                ]
                            },
                            # Hostname term: GPU AND hostname=node-a
                            # (only node-a, not node-b, because names
                            # only listed node-a)
                            {
                                'matchExpressions': [
                                    self._GPU_EXPR,
                                    {
                                        'key': 'kubernetes.io/hostname',
                                        'operator': 'In',
                                        'values': ['node-a'],
                                    },
                                ]
                            },
                        ]
                    }
                },
                **self._POD_AFFINITY,
            },
        }

    def test_scheduling_no_config(self):
        """No allowed_nodes config leaves affinity unchanged."""
        pod_spec = self._make_pod_spec_gpu()
        original = copy.deepcopy(pod_spec['spec'])

        result = utils.inject_allowed_nodes_affinity(copy.deepcopy(
            pod_spec['spec']),
                                                     None,
                                                     context='test')

        assert result == original


# ---------------------------------------------------------------------------
# Tests for kubernetes.enable_docker shorthand config
# ---------------------------------------------------------------------------

_BASE_CLUSTER_YAML = {
    'provider': {
        'type': 'external',
        'module': 'sky.provision.kubernetes',
        'namespace': 'default',
    },
    'available_node_types': {
        'ray_head_default': {
            'node_config': {
                'metadata': {
                    'name': 'test-cluster-head',
                    'namespace': 'default',
                    'labels': {},
                },
                'spec': {
                    'containers': [{
                        'name': 'ray-node',
                        'image': 'skypilot:latest',
                    }],
                },
            }
        }
    },
}


class TestDockerSidecarDefaults(unittest.TestCase):
    """Tests for DOCKER_SIDECAR_DEFAULTS."""

    def test_defaults_returns_valid_dind(self):
        defaults = utils.DOCKER_SIDECAR_DEFAULTS[utils.DockerMode.ALL]
        assert isinstance(defaults, utils.DockerSidecarDefaults)
        assert defaults.image
        assert defaults.cli_image
        assert defaults.cache_vol_name
        assert defaults.cache_mount

    def test_defaults_returns_valid_buildkit(self):
        defaults = utils.DOCKER_SIDECAR_DEFAULTS[utils.DockerMode.BUILD]
        assert isinstance(defaults, utils.DockerSidecarDefaults)
        assert defaults.cli_image
        assert defaults.cache_mount == '/home/user/.local/share/buildkit'

    def test_defaults_unknown_mode_raises(self):
        with self.assertRaises(ValueError):
            utils.DockerMode('unknown')


class TestNormalizeEnableDockerConfig(unittest.TestCase):
    """Tests for normalize_enable_docker_config()."""

    # ---- disabled / None ----

    def test_none_returns_none(self):
        assert utils.normalize_enable_docker_config(None) is None

    def test_false_returns_none(self):
        assert utils.normalize_enable_docker_config(False) is None

    # ---- simple bool / string ----

    def test_true_returns_all(self):
        result = utils.normalize_enable_docker_config(True)
        assert result == utils.DockerConfig(mode=utils.DockerMode.ALL)

    def test_string_all_returns_all(self):
        result = utils.normalize_enable_docker_config('ALL')
        assert result == utils.DockerConfig(mode=utils.DockerMode.ALL)

    def test_string_build_returns_build(self):
        result = utils.normalize_enable_docker_config('BUILD')
        assert result == utils.DockerConfig(mode=utils.DockerMode.BUILD)

    # ---- dict form ----

    def test_dict_mode_all(self):
        result = utils.normalize_enable_docker_config({'mode': 'ALL'})
        assert result == utils.DockerConfig(mode=utils.DockerMode.ALL)

    def test_dict_mode_build(self):
        result = utils.normalize_enable_docker_config({'mode': 'BUILD'})
        assert result == utils.DockerConfig(mode=utils.DockerMode.BUILD)

    def test_dict_with_cache_volume(self):
        result = utils.normalize_enable_docker_config({
            'mode': 'ALL',
            'cache_volume': 'my-cache',
        })
        assert result == utils.DockerConfig(mode=utils.DockerMode.ALL,
                                            cache_volume='my-cache')

    def test_dict_build_with_cache_volume(self):
        result = utils.normalize_enable_docker_config({
            'mode': 'BUILD',
            'cache_volume': 'bk-cache',
        })
        assert result == utils.DockerConfig(mode=utils.DockerMode.BUILD,
                                            cache_volume='bk-cache')

    # ---- edge cases ----

    def test_empty_dict_returns_none(self):
        """Empty dict (e.g. from config default_value) is treated as disabled."""
        assert utils.normalize_enable_docker_config({}) is None

    def test_dict_without_mode_key_returns_none(self):
        """Dict missing 'mode' key is treated as disabled."""
        assert utils.normalize_enable_docker_config({'cache_volume': 'vol'
                                                    }) is None

    def test_invalid_type_raises(self):
        with self.assertRaises(ValueError) as ctx:
            utils.normalize_enable_docker_config(42)
        assert 'Invalid enable_docker value' in str(ctx.exception)

    def test_invalid_string_raises(self):
        with self.assertRaises(ValueError) as ctx:
            utils.normalize_enable_docker_config('abcd')
        assert 'Invalid enable_docker value' in str(ctx.exception)


class TestCombinePodConfigFieldsWithEnableDocker(unittest.TestCase):
    """Tests for combine_pod_config_fields() after docker sidecar refactor.

    Docker sidecar injection is now handled by the Jinja2 template
    (kubernetes-ray.yml.j2), not by combine_pod_config_fields().  These tests
    verify that combine_pod_config_fields() no longer injects docker sidecars,
    and that pod_config merging still works correctly when sidecars are
    already present in the rendered template.
    """

    def _base_yaml(self):
        import copy
        return copy.deepcopy(_BASE_CLUSTER_YAML)

    def _base_yaml_with_dind(self):
        """Simulate a template-rendered YAML that already has a dind sidecar."""
        import copy
        yaml_obj = copy.deepcopy(_BASE_CLUSTER_YAML)
        node_cfg = yaml_obj['available_node_types']['ray_head_default'][
            'node_config']
        node_cfg['spec']['containers'].append({
            'name': 'dind',
            'image': 'docker:29.3-dind',
            'securityContext': {
                'privileged': True
            },
        })
        node_cfg['spec']['volumes'] = [{'name': 'docker-sock', 'emptyDir': {}}]
        yaml_obj['provider']['docker_config'] = {
            'mode': 'ALL',
            'cache_volume': None,
        }
        return yaml_obj

    def test_combine_does_not_inject_docker_sidecars(self):
        """combine_pod_config_fields no longer injects docker sidecars."""
        cluster_yaml = self._base_yaml()

        def mock_get_config(cloud, region, keys, default_value=None):
            return default_value

        with patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=mock_get_config):
            from sky import clouds as sky_clouds
            result = utils.combine_pod_config_fields(
                cluster_yaml,
                cluster_config_overrides={},
                cloud=sky_clouds.Kubernetes(),
                context='test-ctx')

        node_cfg = result['available_node_types']['ray_head_default'][
            'node_config']
        container_names = [c['name'] for c in node_cfg['spec']['containers']]
        assert 'dind' not in container_names
        assert 'buildkitd' not in container_names

    def test_pod_config_can_override_template_rendered_dind(self):
        """pod_config merging can override dind container from template."""
        cluster_yaml = self._base_yaml_with_dind()

        def mock_get_config(cloud, region, keys, default_value=None):
            if keys == ('pod_config',):
                return {
                    'spec': {
                        'containers': [{
                            'name': 'dind',
                            'image': 'docker:custom-image',
                        }]
                    }
                }
            return default_value

        with patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=mock_get_config):
            from sky import clouds as sky_clouds
            result = utils.combine_pod_config_fields(
                cluster_yaml,
                cluster_config_overrides={},
                cloud=sky_clouds.Kubernetes(),
                context='test-ctx')

        node_cfg = result['available_node_types']['ray_head_default'][
            'node_config']
        dind = next(
            c for c in node_cfg['spec']['containers'] if c['name'] == 'dind')
        assert dind['image'] == 'docker:custom-image'

    def test_pod_config_can_add_extra_sidecar(self):
        """pod_config merging can add an extra container alongside dind."""
        cluster_yaml = self._base_yaml_with_dind()

        def mock_get_config(cloud, region, keys, default_value=None):
            if keys == ('pod_config',):
                return {
                    'spec': {
                        'containers': [{
                            'name': 'my-sidecar',
                            'image': 'busybox:latest',
                        }]
                    }
                }
            return default_value

        with patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=mock_get_config):
            from sky import clouds as sky_clouds
            result = utils.combine_pod_config_fields(
                cluster_yaml,
                cluster_config_overrides={},
                cloud=sky_clouds.Kubernetes(),
                context='test-ctx')

        node_cfg = result['available_node_types']['ray_head_default'][
            'node_config']
        container_names = [c['name'] for c in node_cfg['spec']['containers']]
        assert 'dind' in container_names
        assert 'my-sidecar' in container_names
        assert 'ray-node' in container_names


class TestInjectDockerCacheVolume(unittest.TestCase):
    """Tests for inject_docker_cache_volume()."""

    _DIND_CFG = utils.DockerConfig(mode=utils.DockerMode.ALL)
    _BUILDKIT_CFG = utils.DockerConfig(mode=utils.DockerMode.BUILD)

    def _make_pod_spec(self,
                       ctr_name='dind',
                       existing_mounts=None,
                       existing_volumes=None):
        """Build a minimal pod spec with one sidecar container."""
        ctr = {'name': ctr_name}
        if existing_mounts is not None:
            ctr['volumeMounts'] = existing_mounts
        spec: dict = {
            'metadata': {
                'name': 'test-pod'
            },
            'spec': {
                'containers': [
                    {
                        'name': 'ray-node'
                    },
                    ctr,
                ],
            },
        }
        if existing_volumes is not None:
            spec['spec']['volumes'] = existing_volumes
        return spec

    # ---- DinD: emptyDir (no PVC) ----

    def test_dind_no_pvc_adds_emptydir(self):
        pod = self._make_pod_spec(ctr_name='dind')
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name=None,
                                         context='ctx',
                                         namespace='ns')

        vols = pod['spec']['volumes']
        assert len(vols) == 1
        assert vols[0]['name'] == 'dind-storage'
        assert vols[0]['emptyDir'] == {}

        dind_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'dind')
        assert len(dind_ctr['volumeMounts']) == 1
        assert dind_ctr['volumeMounts'][0]['mountPath'] == '/var/lib/docker'
        assert 'subPath' not in dind_ctr['volumeMounts'][0]

    # ---- BuildKit: emptyDir (no PVC) ----

    def test_buildkit_no_pvc_adds_emptydir(self):
        pod = self._make_pod_spec(ctr_name='buildkitd')
        utils.inject_docker_cache_volume(pod,
                                         self._BUILDKIT_CFG,
                                         pvc_name=None,
                                         context='ctx',
                                         namespace='ns')

        vols = pod['spec']['volumes']
        assert len(vols) == 1
        assert vols[0]['name'] == 'buildkit-cache'
        assert vols[0]['emptyDir'] == {}

        bk_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'buildkitd')
        assert bk_ctr['volumeMounts'][0]['mountPath'] == (
            '/home/user/.local/share/buildkit')

    # ---- DinD: PVC with subPath ----

    def test_dind_pvc_adds_volume_and_subpath(self):
        pod = self._make_pod_spec(ctr_name='dind')
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name='my-pvc',
                                         context='ctx',
                                         namespace='ns')

        vols = pod['spec']['volumes']
        assert len(vols) == 1
        assert vols[0]['persistentVolumeClaim']['claimName'] == 'my-pvc'

        dind_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'dind')
        vm = dind_ctr['volumeMounts'][0]
        assert vm['mountPath'] == '/var/lib/docker'
        assert vm['subPath'].startswith('var_lib_docker_')
        assert len(vm['subPath']) == len('var_lib_docker_') + 12

    def test_dind_pvc_no_fsgroup(self):
        """DinD runs privileged — no fsGroup needed."""
        pod = self._make_pod_spec(ctr_name='dind')
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name='my-pvc',
                                         context='ctx',
                                         namespace='ns')

        assert 'securityContext' not in pod['spec']

    # ---- BuildKit: PVC with subPath + fsGroup ----

    def test_buildkit_pvc_adds_volume_and_fsgroup(self):
        pod = self._make_pod_spec(ctr_name='buildkitd')
        utils.inject_docker_cache_volume(pod,
                                         self._BUILDKIT_CFG,
                                         pvc_name='my-pvc',
                                         context='ctx',
                                         namespace='ns')

        vols = pod['spec']['volumes']
        assert vols[0]['persistentVolumeClaim']['claimName'] == 'my-pvc'

        bk_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'buildkitd')
        vm = bk_ctr['volumeMounts'][0]
        assert vm['mountPath'] == '/home/user/.local/share/buildkit'
        assert vm['subPath'].startswith('buildkit_cache_')

        sec = pod['spec']['securityContext']
        assert sec['fsGroup'] == 1000
        assert sec['fsGroupChangePolicy'] == 'OnRootMismatch'

    def test_buildkit_pvc_preserves_existing_fsgroup(self):
        """If user already set fsGroup, don't override it."""
        pod = self._make_pod_spec(ctr_name='buildkitd')
        pod['spec']['securityContext'] = {'fsGroup': 2000}
        utils.inject_docker_cache_volume(pod,
                                         self._BUILDKIT_CFG,
                                         pvc_name='my-pvc',
                                         context='ctx',
                                         namespace='ns')

        assert pod['spec']['securityContext']['fsGroup'] == 2000

    # ---- subPath hashing ----

    def test_subpath_varies_by_pod_name(self):
        pod1 = self._make_pod_spec(ctr_name='dind')
        pod1['metadata']['name'] = 'pod-1'
        pod2 = self._make_pod_spec(ctr_name='dind')
        pod2['metadata']['name'] = 'pod-2'

        utils.inject_docker_cache_volume(pod1,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context='ctx',
                                         namespace='ns')
        utils.inject_docker_cache_volume(pod2,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context='ctx',
                                         namespace='ns')

        sp1 = pod1['spec']['containers'][1]['volumeMounts'][0]['subPath']
        sp2 = pod2['spec']['containers'][1]['volumeMounts'][0]['subPath']
        assert sp1 != sp2

    def test_subpath_varies_by_context_and_namespace(self):
        pod_a = self._make_pod_spec(ctr_name='dind')
        pod_b = self._make_pod_spec(ctr_name='dind')

        utils.inject_docker_cache_volume(pod_a,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context='ctx-a',
                                         namespace='ns')
        utils.inject_docker_cache_volume(pod_b,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context='ctx-b',
                                         namespace='ns')

        sp_a = pod_a['spec']['containers'][1]['volumeMounts'][0]['subPath']
        sp_b = pod_b['spec']['containers'][1]['volumeMounts'][0]['subPath']
        assert sp_a != sp_b

    # ---- User-provided mount: no-op ----

    def test_noop_when_user_already_mounted_cache_path(self):
        """If user already has a volumeMount at the cache path, skip."""
        existing = [{'name': 'user-vol', 'mountPath': '/var/lib/docker'}]
        pod = self._make_pod_spec(ctr_name='dind', existing_mounts=existing)
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context='ctx',
                                         namespace='ns')

        # No new volumes or mounts added.
        assert 'volumes' not in pod['spec']
        dind_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'dind')
        assert len(dind_ctr['volumeMounts']) == 1
        assert dind_ctr['volumeMounts'][0]['name'] == 'user-vol'

    # ---- Duplicate PVC reuse ----

    def test_reuses_existing_pvc_volume_entry(self):
        """If the same PVC is already in spec.volumes, reuse it."""
        existing_vols = [{
            'name': 'task-data',
            'persistentVolumeClaim': {
                'claimName': 'shared-pvc'
            },
        }]
        pod = self._make_pod_spec(ctr_name='dind',
                                  existing_volumes=existing_vols)
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name='shared-pvc',
                                         context='ctx',
                                         namespace='ns')

        # Should NOT add a second volume entry.
        assert len(pod['spec']['volumes']) == 1
        assert pod['spec']['volumes'][0]['name'] == 'task-data'

        # The volumeMount should reference the existing volume name.
        dind_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'dind')
        assert dind_ctr['volumeMounts'][0]['name'] == 'task-data'

    def test_adds_new_volume_when_pvc_differs(self):
        """Different PVC -> new volume entry added."""
        existing_vols = [{
            'name': 'other-vol',
            'persistentVolumeClaim': {
                'claimName': 'other-pvc'
            },
        }]
        pod = self._make_pod_spec(ctr_name='dind',
                                  existing_volumes=existing_vols)
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name='cache-pvc',
                                         context='ctx',
                                         namespace='ns')

        assert len(pod['spec']['volumes']) == 2
        pvc_names = [
            v.get('persistentVolumeClaim', {}).get('claimName')
            for v in pod['spec']['volumes']
        ]
        assert 'cache-pvc' in pvc_names

    # ---- context=None ----

    def test_pvc_subpath_with_none_context(self):
        """context=None should not crash; subPath uses empty string."""
        pod = self._make_pod_spec(ctr_name='dind')
        utils.inject_docker_cache_volume(pod,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context=None,
                                         namespace='ns')

        dind_ctr = next(
            c for c in pod['spec']['containers'] if c['name'] == 'dind')
        vm = dind_ctr['volumeMounts'][0]
        assert vm['subPath'].startswith('var_lib_docker_')
        # Verify a different context produces a different subPath.
        pod2 = self._make_pod_spec(ctr_name='dind')
        utils.inject_docker_cache_volume(pod2,
                                         self._DIND_CFG,
                                         pvc_name='pvc',
                                         context='real-ctx',
                                         namespace='ns')
        vm2 = next(c for c in pod2['spec']['containers']
                   if c['name'] == 'dind')['volumeMounts'][0]
        assert vm['subPath'] != vm2['subPath']


def _make_node(cpu_cap: str,
               mem_cap: str,
               cpu_alloc: str,
               mem_alloc: str,
               ready: bool = True,
               labels: Optional[dict] = None,
               gpu_allocatable: Optional[str] = None,
               unschedulable: bool = False,
               name: str = 'node') -> utils.V1Node:
    """Helper to build a V1Node for adjust_resources_to_allocatable tests."""
    allocatable = {
        'cpu': cpu_alloc,
        'memory': mem_alloc,
    }
    if gpu_allocatable is not None:
        allocatable['nvidia.com/gpu'] = gpu_allocatable
    return utils.V1Node(
        metadata=utils.V1ObjectMeta(name=name, labels=labels or {}),
        status=utils.V1NodeStatus(
            capacity={
                'cpu': cpu_cap,
                'memory': mem_cap
            },
            allocatable=allocatable,
            addresses=[],
            conditions=[
                utils.V1NodeCondition(type='Ready',
                                      status='True' if ready else 'False')
            ],
        ),
        spec=utils.V1NodeSpec(unschedulable=unschedulable, taints=[]),
    )


class TestAdjustResourcesToAllocatable:
    """Tests for adjust_resources_to_allocatable."""

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_dryrun_returns_original(self, mock_nodes):
        """Dryrun should return original values without querying nodes."""
        result = utils.adjust_resources_to_allocatable(4.0,
                                                       16.0,
                                                       'ctx',
                                                       dryrun=True)
        assert result == (4.0, 16.0)
        mock_nodes.assert_not_called()

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_larger_node_skips_clamping(self, mock_nodes):
        """If a node has strictly more CPU and memory, no clamping."""
        mock_nodes.return_value = [
            _make_node('16', '64Gi', '15900m', '62Gi'),
        ]
        result = utils.adjust_resources_to_allocatable(4.0, 16.0, 'ctx')
        assert result == (4.0, 16.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_exact_match_clamps(self, mock_nodes):
        """Exact capacity match should clamp to allocatable."""
        mock_nodes.return_value = [
            _make_node('8', '32Gi', '7910m', '28Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        assert cpus < 8.0
        assert mem < 32.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_no_matching_nodes_returns_original(self, mock_nodes):
        """If no nodes match the request, return original values."""
        mock_nodes.return_value = [
            _make_node('16', '64Gi', '15900m', '62Gi'),
            _make_node('32', '128Gi', '31900m', '126Gi'),
        ]
        # Request 4 CPU / 16G — neither node has exact match,
        # and both are larger so we get early return anyway.
        result = utils.adjust_resources_to_allocatable(4.0, 16.0, 'ctx')
        assert result == (4.0, 16.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_multiple_exact_nodes_takes_minimum(self, mock_nodes):
        """Min allocatable across matching nodes should be used."""
        mock_nodes.return_value = [
            _make_node('8', '32Gi', '7910m', '28Gi'),
            _make_node('8', '32Gi', '7800m', '27Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        # Should use the node with less allocatable resources.
        cpus2, mem2 = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        assert cpus == cpus2
        assert mem == mem2

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_independent_cpu_mem_matching(self, mock_nodes):
        """CPU and memory are matched independently."""
        # Node A: exact CPU match only (mem is larger)
        # Node B: exact mem match only (cpu is larger)
        mock_nodes.return_value = [
            _make_node('8', '64Gi', '7910m', '62Gi'),
            _make_node('16', '32Gi', '15900m', '28Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        # CPU should be clamped (from node A), memory should be clamped
        # (from node B).
        assert cpus < 8.0
        assert mem < 32.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_not_ready_nodes_ignored(self, mock_nodes):
        """Not-ready nodes should not affect clamping."""
        mock_nodes.return_value = [
            _make_node('8', '32Gi', '4000m', '16Gi', ready=False),
            _make_node('16', '64Gi', '15900m', '62Gi'),
        ]
        # The not-ready node has exact CPU match but should be ignored.
        # The ready node is strictly larger, so no clamping.
        result = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        assert result == (8.0, 32.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_larger_node_one_dimension_only(self, mock_nodes):
        """A node larger in only one dimension should not skip clamping."""
        # Node has more CPU but exact memory — not strictly larger in both.
        mock_nodes.return_value = [
            _make_node('16', '32Gi', '15900m', '28Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        # CPU doesn't match (16 != 8), memory matches exactly.
        # Memory should be clamped.
        assert cpus == 8.0
        assert mem < 32.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_heterogeneous_cluster_with_larger_node(self, mock_nodes):
        """Heterogeneous cluster: larger node exists, no clamping."""
        mock_nodes.return_value = [
            _make_node('4', '16Gi', '3900m', '14Gi'),
            _make_node('8', '32Gi', '7910m', '28Gi'),
        ]
        result = utils.adjust_resources_to_allocatable(4.0, 16.0, 'ctx')
        assert result == (4.0, 16.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_cordoned_larger_node_does_not_skip_clamping(self, mock_nodes):
        """A larger cordoned node must not vouch for the request fitting."""
        mock_nodes.return_value = [
            _make_node('128', '1024Gi', '127.96', '1000Gi', name='exact'),
            _make_node('192',
                       '1536Gi',
                       '191.96',
                       '1500Gi',
                       unschedulable=True,
                       name='cordoned'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(128.0, 1024.0, 'ctx')
        assert cpus < 128.0
        assert mem < 1024.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_cordoned_exact_match_node_still_clamps(self, mock_nodes):
        """A cordoned node cannot prove the pod fits, but its
        capacity-to-allocatable overhead still informs the clamp."""
        mock_nodes.return_value = [
            _make_node('128',
                       '1024Gi',
                       '127.96',
                       '1000Gi',
                       unschedulable=True,
                       name='cordoned'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(128.0, 1024.0, 'ctx')
        assert cpus < 128.0
        assert mem < 1024.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_allocatable_capacity_gap_clamps(self, mock_nodes):
        """A request falling between a node's allocatable and capacity
        must clamp: the node is nominally bigger than the request, but
        the pod cannot fit within allocatable."""
        mock_nodes.return_value = [
            _make_node('128', '1024Gi', '120', '950Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(125.0, 960.0, 'ctx')
        # 120 - 128 * 0.1 = 107.2
        assert cpus == pytest.approx(107.2)
        # 950 - 1024 * 0.05 = 898.8
        assert mem == pytest.approx(898.8)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_allocatable_gap_clamps_per_resource(self, mock_nodes):
        """In the gap, each resource clamps independently: a resource
        that already fits within allocatable is left unchanged."""
        mock_nodes.return_value = [
            _make_node('128', '1024Gi', '120', '950Gi'),
        ]
        # CPU is in the gap (120 < 125 < 128); memory fits within
        # allocatable (900 < 950).
        cpus, mem = utils.adjust_resources_to_allocatable(125.0, 900.0, 'ctx')
        assert cpus == pytest.approx(107.2)
        assert mem == 900.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_fitting_larger_node_skips_clamping(self, mock_nodes):
        """A node whose allocatable fits the request returns it
        unchanged, even if another node cannot fit it."""
        mock_nodes.return_value = [
            _make_node('8', '32Gi', '7.91', '28Gi'),
            _make_node('128', '1024Gi', '120', '950Gi'),
        ]
        result = utils.adjust_resources_to_allocatable(4.0, 16.0, 'ctx')
        assert result == (4.0, 16.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_exact_allocatable_fit_still_clamps(self, mock_nodes):
        """A request exactly matching allocatable must clamp: a zero-slack
        fit leaves no room for the system daemon pods allocatable does not
        account for. This preserves the unconditional exact-match clamp
        for nodes where allocatable equals capacity (no kubelet
        reservations configured)."""
        mock_nodes.return_value = [
            # No kubelet reservations: allocatable == capacity.
            _make_node('8', '32Gi', '8', '32Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        assert cpus == pytest.approx(8 - 8 * 0.1)
        assert mem == pytest.approx(32 - 32 * 0.05)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_clamp_output_has_milli_precision(self, mock_nodes):
        """Clamped values must carry at most three decimal places:
        Kubernetes quantities support milli precision, and floating
        point subtraction artifacts (127.96 - 12.8 = 115.15999...)
        must not leak into the pod spec."""
        mock_nodes.return_value = [
            _make_node('128', '1024Gi', '127.96', '1000Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(128.0, 1024.0, 'ctx')
        assert cpus == 115.16
        assert mem == 948.8

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_nonpositive_clamp_is_not_contributed(self, mock_nodes):
        """A node so heavily reserved that the headroom alone consumes
        its allocatable cannot host anything: its clamp would not be
        positive, so it must not inform the clamp -- and must not abort
        the launch via the positivity assert."""
        mock_nodes.return_value = [
            # CPU allocatable below the 10% capacity headroom.
            _make_node('8', '32Gi', '500m', '28Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        # No valid CPU clamp contributor: the request passes through so
        # it can fail over, while memory still clamps.
        assert cpus == 8.0
        assert mem == pytest.approx(28 - 32 * 0.05)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_small_shortfall_clamps(self, mock_nodes):
        """A shortfall smaller than the comparison tolerance must still
        clamp: the pod strictly does not fit, and passing through would
        leave it certainly unschedulable."""
        mock_nodes.return_value = [
            _make_node('8', '32Gi', '7995m', '31.99Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        assert cpus == pytest.approx(7.995 - 8 * 0.1)
        assert mem < 32.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_request_beyond_capacity_not_clamped(self, mock_nodes):
        """A resource no node is big enough to host is never clamped:
        shrinking it cannot make the pod schedulable, and the original
        request must be allowed to fail over."""
        mock_nodes.return_value = [
            _make_node('128', '1024Gi', '120', '950Gi'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(200.0, 900.0, 'ctx')
        assert cpus == 200.0
        # Memory fits within allocatable, so it is left unchanged too.
        assert mem == 900.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_node_too_small_in_one_dimension_does_not_contribute(
            self, mock_nodes):
        """A node whose capacity cannot accommodate the request in both
        dimensions can never host the pod, so it must not inform the
        clamp even for the dimension it does fit."""
        mock_nodes.return_value = [
            # Exact CPU match with heavy overhead, but memory capacity
            # far below the request: not a target.
            _make_node('8', '1Gi', '4000m', '900Mi', name='small-mem'),
            _make_node('8', '32Gi', '7910m', '28Gi', name='exact'),
        ]
        cpus, mem = utils.adjust_resources_to_allocatable(8.0, 32.0, 'ctx')
        # Clamp comes only from the exact node: 7.91 - 8 * 0.1 = 7.11.
        # Had the small-memory node contributed, CPU would be 4 - 0.8.
        assert cpus == pytest.approx(7.11)
        assert mem == pytest.approx(28 - 32 * 0.05)


class TestAdjustResourcesToAllocatableAccelerators:
    """Accelerator-aware node filtering in adjust_resources_to_allocatable."""

    @staticmethod
    def _patch_gpu_labels(label_values):
        return patch(
            'sky.provision.kubernetes.utils.'
            'get_accelerator_label_key_values',
            return_value=('accelerator', label_values, None, None))

    @staticmethod
    def _patch_gpu_resource_key():
        return patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                     return_value='nvidia.com/gpu')

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gpu_request_clamps_despite_larger_cpu_only_nodes(self, mock_nodes):
        """The SKY-8269 scenario: larger CPU-only nodes must not bypass the
        clamp for a GPU request."""
        mock_nodes.return_value = [
            _make_node('128',
                       '1024Gi',
                       '127.96',
                       '1000Gi',
                       labels={'accelerator': 'H100'},
                       gpu_allocatable='8',
                       name='h100-node'),
            _make_node('192', '1536Gi', '191.96', '1500Gi', name='cpu-node'),
        ]
        with self._patch_gpu_labels(['H100']), self._patch_gpu_resource_key():
            cpus, mem = utils.adjust_resources_to_allocatable(
                128.0,
                1024.0,
                'ctx',
                accelerator_type='H100',
                accelerator_count=8)
        # 127.96 - 128 * 0.1 = 115.16
        assert cpus < 128.0
        assert mem < 1024.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gpu_request_skips_clamping_when_matching_node_is_larger(
            self, mock_nodes):
        """A larger node with the requested GPU still skips clamping."""
        mock_nodes.return_value = [
            _make_node('192',
                       '1536Gi',
                       '191.96',
                       '1500Gi',
                       labels={'accelerator': 'H100'},
                       gpu_allocatable='8',
                       name='big-h100-node'),
        ]
        with self._patch_gpu_labels(['H100']), self._patch_gpu_resource_key():
            result = utils.adjust_resources_to_allocatable(
                128.0,
                1024.0,
                'ctx',
                accelerator_type='H100',
                accelerator_count=8)
        assert result == (128.0, 1024.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gpu_node_allocatable_gap_clamps(self, mock_nodes):
        """Regression test: the GPU node matches memory exactly but
        exceeds the CPU request only in total capacity, with allocatable
        CPU below it. The request must clamp even though no candidate
        node has exactly-matching CPU capacity -- pre-fix, only a
        foreign CPU-only node exactly matching the CPU request could
        accidentally supply that clamp."""
        mock_nodes.return_value = [
            _make_node('10',
                       '32Gi',
                       '7910m',
                       '30Gi',
                       labels={'accelerator': 'H100'},
                       gpu_allocatable='8',
                       name='h100-node'),
            # CPU-only node exactly matching the CPU request: excluded
            # by the accelerator filter, it must not inform the clamp.
            _make_node('8', '64Gi', '7910m', '62Gi', name='cpu-node'),
        ]
        with self._patch_gpu_labels(['H100']), self._patch_gpu_resource_key():
            cpus, mem = utils.adjust_resources_to_allocatable(
                8.0, 32.0, 'ctx', accelerator_type='H100', accelerator_count=8)
        # 7.91 - 10 * 0.1 = 6.91
        assert cpus == pytest.approx(6.91)
        # 30 - 32 * 0.05 = 28.4
        assert mem == pytest.approx(28.4)
        # The clamped pod fits within the GPU node's allocatable.
        assert cpus <= 7.91
        assert mem <= 30.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gpu_request_ignores_other_gpu_skus(self, mock_nodes):
        """Mixed GPU SKUs: larger nodes of a different GPU type must not
        bypass clamping."""
        mock_nodes.return_value = [
            _make_node('128',
                       '1024Gi',
                       '127.96',
                       '1000Gi',
                       labels={'accelerator': 'H100'},
                       gpu_allocatable='8',
                       name='h100-node'),
            _make_node('192',
                       '1536Gi',
                       '191.96',
                       '1500Gi',
                       labels={'accelerator': 'B200'},
                       gpu_allocatable='8',
                       name='b200-node'),
        ]
        with self._patch_gpu_labels(['H100']), self._patch_gpu_resource_key():
            cpus, mem = utils.adjust_resources_to_allocatable(
                128.0,
                1024.0,
                'ctx',
                accelerator_type='H100',
                accelerator_count=8)
        assert cpus < 128.0
        assert mem < 1024.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gpu_count_excludes_nodes_with_fewer_gpus(self, mock_nodes):
        """Nodes with the right GPU type but too few GPUs are excluded."""
        mock_nodes.return_value = [
            _make_node('128',
                       '1024Gi',
                       '127.96',
                       '1000Gi',
                       labels={'accelerator': 'H100'},
                       gpu_allocatable='2',
                       name='small-h100-node'),
        ]
        with self._patch_gpu_labels(['H100']), self._patch_gpu_resource_key():
            # No node can host 8 GPUs, so there is nothing to base a clamp
            # on and the request is returned unchanged.
            result = utils.adjust_resources_to_allocatable(
                128.0,
                1024.0,
                'ctx',
                accelerator_type='H100',
                accelerator_count=8)
        assert result == (128.0, 1024.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gpu_request_unavailable_accelerator_returns_original(
            self, mock_nodes):
        """If the accelerator is not on the cluster at all, no clamping."""
        mock_nodes.return_value = [
            _make_node('128', '1024Gi', '127.96', '1000Gi', name='cpu-node'),
        ]
        with patch(
                'sky.provision.kubernetes.utils.'
                'get_accelerator_label_key_values',
                side_effect=exceptions.ResourcesUnavailableError('not found')):
            result = utils.adjust_resources_to_allocatable(
                128.0,
                1024.0,
                'ctx',
                accelerator_type='H100',
                accelerator_count=8)
        assert result == (128.0, 1024.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_tpu_single_host_exact_chip_count(self, mock_nodes):
        """A single-host TPU request only matches nodes with exactly the
        requested chip count, never VMs of a multi-host slice."""
        tpu_labels = {
            'cloud.google.com/gke-tpu-accelerator': 'tpu-v6e-slice',
        }
        mock_nodes.return_value = [
            # Single-host 4-chip VM: exact match for the request.
            _make_node('100',
                       '400Gi',
                       '99.9',
                       '390Gi',
                       labels={
                           **tpu_labels,
                           'cloud.google.com/gke-tpu-topology': '2x2',
                           'cloud.google.com/gke-accelerator-count': '4',
                       },
                       name='tpu-4chip'),
            # Single-host 8-chip VM: larger, but wrong chip count.
            _make_node('200',
                       '800Gi',
                       '199.9',
                       '790Gi',
                       labels={
                           **tpu_labels,
                           'cloud.google.com/gke-tpu-topology': '2x4',
                           'cloud.google.com/gke-accelerator-count': '8',
                       },
                       name='tpu-8chip'),
            # VM of a multi-host 2x4 slice: right chip count, wrong kind.
            _make_node('200',
                       '800Gi',
                       '199.9',
                       '790Gi',
                       labels={
                           **tpu_labels,
                           'cloud.google.com/gke-tpu-topology': '2x4',
                           'cloud.google.com/gke-accelerator-count': '4',
                       },
                       name='tpu-slice-vm'),
        ]
        with patch(
                'sky.provision.kubernetes.utils.'
                'get_accelerator_label_key_values',
                return_value=('cloud.google.com/gke-tpu-accelerator',
                              ['tpu-v6e-slice'
                              ], 'cloud.google.com/gke-tpu-topology', '2x2')):
            cpus, mem = utils.adjust_resources_to_allocatable(
                100.0,
                400.0,
                'ctx',
                accelerator_type='tpu-v6e-slice',
                accelerator_count=4)
        # Only the 4-chip single-host VM is a candidate; the larger nodes
        # must not bypass clamping.
        assert cpus < 100.0
        assert mem < 400.0

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_tpu_multi_host_shape_filters_slice_vms(self, mock_nodes):
        """A multi-host slice request matches only the slice's VMs."""
        tpu_labels = {
            'cloud.google.com/gke-tpu-accelerator': 'tpu-v6e-slice',
        }
        mock_nodes.return_value = [
            # VM of the requested 2x4 slice: exact CPU/memory match.
            _make_node('100',
                       '400Gi',
                       '99.9',
                       '390Gi',
                       labels={
                           **tpu_labels,
                           'cloud.google.com/gke-tpu-topology': '2x4',
                           'cloud.google.com/gke-accelerator-count': '4',
                       },
                       name='tpu-slice-vm'),
            # Single-host 8-chip VM: larger, but not part of a 2x4 slice
            # of 4-chip VMs... it is single-host because chips == topology.
            _make_node('200',
                       '800Gi',
                       '199.9',
                       '790Gi',
                       labels={
                           **tpu_labels,
                           'cloud.google.com/gke-tpu-topology': '2x4',
                           'cloud.google.com/gke-accelerator-count': '8',
                       },
                       name='tpu-8chip'),
        ]
        shape = utils.TPUMultiHostShape(accelerator='tpu-v6e-slice',
                                        chips_in_slice=8,
                                        topology='2x4',
                                        chips_per_vm=4)
        cpus, mem = utils.adjust_resources_to_allocatable(
            100.0,
            400.0,
            'ctx',
            accelerator_type='tpu-v6e-slice',
            accelerator_count=8,
            tpu_multi_host_shape=shape)
        assert cpus < 100.0
        assert mem < 400.0


class TestGetNamespace:
    """Tests for `get_namespace`: config resolution + kubeconfig fallback."""

    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.skypilot_config'
           '.get_effective_namespace')
    def test_returns_config_value_when_set(self, mock_effective,
                                           mock_kubeconfig):
        """When config has a value, kubeconfig fallback is not consulted."""
        mock_effective.return_value = 'team-a'
        result = utils.get_namespace(context='shared-ctx',
                                     workspace='workspaceA')
        assert result == 'team-a'
        mock_effective.assert_called_once_with(
            cloud='kubernetes',
            region='shared-ctx',
            workspace='workspaceA',
            override_configs=None,
        )
        mock_kubeconfig.assert_not_called()

    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.skypilot_config'
           '.get_effective_namespace')
    def test_falls_back_to_kubeconfig_when_unset(self, mock_effective,
                                                 mock_kubeconfig):
        """No config value → kubeconfig context's default namespace."""
        mock_effective.return_value = None
        mock_kubeconfig.return_value = 'kubeconfig-default-ns'
        result = utils.get_namespace(context='shared-ctx')
        assert result == 'kubeconfig-default-ns'
        mock_kubeconfig.assert_called_once_with('shared-ctx')

    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.skypilot_config'
           '.get_effective_namespace')
    def test_passes_override_configs_through(self, mock_effective,
                                             mock_kubeconfig):
        """`override_configs` are forwarded to the resolver verbatim."""
        mock_effective.return_value = 'override-ns'
        overrides = {'kubernetes': {'namespace': 'override-ns'}}
        result = utils.get_namespace(context='shared-ctx',
                                     workspace='workspaceA',
                                     override_configs=overrides)
        assert result == 'override-ns'
        mock_effective.assert_called_once_with(
            cloud='kubernetes',
            region='shared-ctx',
            workspace='workspaceA',
            override_configs=overrides,
        )
        mock_kubeconfig.assert_not_called()

    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.skypilot_config'
           '.get_effective_namespace')
    def test_context_none_propagates_to_kubeconfig_fallback(
            self, mock_effective, mock_kubeconfig):
        """`context=None` propagates to the kubeconfig current-context fallback."""
        mock_effective.return_value = None
        mock_kubeconfig.return_value = 'current-ctx-default'
        result = utils.get_namespace()
        assert result == 'current-ctx-default'
        mock_kubeconfig.assert_called_once_with(None)

    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.skypilot_config'
           '.get_effective_namespace')
    def test_forwards_explicit_cloud(self, mock_effective, mock_kubeconfig):
        """Explicit `cloud` arg is forwarded to the resolver.

        Callers reused across cloud classes (e.g. Kubernetes and SSH node
        pools) need to scope namespace lookups to their own cloud key so
        configuration set under one cloud does not bleed into another.
        """
        mock_effective.return_value = None
        mock_kubeconfig.return_value = 'kubeconfig-default'
        result = utils.get_namespace(context='ssh-cluster', cloud='ssh')
        assert result == 'kubeconfig-default'
        mock_effective.assert_called_once_with(
            cloud='ssh',
            region='ssh-cluster',
            workspace=None,
            override_configs=None,
        )


class TestCheckCredentials:
    """Tests for `check_credentials`: probe namespace resolution.

    The probe ``list_namespaced_pod`` was historically issued against
    the raw kubeconfig context default. With workspace- and cloud-level
    namespace overrides supported, the probe must use the resolved
    namespace so users with RBAC only on their workspace's namespace
    are not falsely reported as broken by ``sky check``.
    """

    def _patch_common(self):
        """Patch the side-effects `check_credentials` triggers besides the probe.

        Returns the active-context patches so individual tests can
        configure them; everything else is short-circuited.
        """
        patches = [
            patch('sky.provision.kubernetes.utils.kubernetes.core_api'),
            patch('sky.provision.kubernetes.utils.get_kubernetes_nodes'),
            patch('sky.provision.kubernetes.utils.get_kubeconfig_paths',
                  return_value=['~/.kube/config']),
        ]
        return [p.start() for p in patches], patches

    def _stop(self, patches):
        for p in patches:
            p.stop()

    @patch('sky.provision.kubernetes.utils.get_namespace')
    def test_probes_workspace_resolved_namespace(self, mock_get_namespace):
        """Probe uses the workspace/cloud-resolved namespace, not kubeconfig.

        With ``kubernetes.namespace: team-a`` configured, the
        ``list_namespaced_pod`` call must target ``team-a`` so users
        without RBAC on the kubeconfig default are not falsely reported
        as broken by ``sky check``.
        """
        mocks, patches = self._patch_common()
        mock_core_api = mocks[0]
        try:
            mock_get_namespace.return_value = 'team-a'

            ok, reason = utils.check_credentials(context='shared-ctx')

            assert ok is True
            assert reason is None
            mock_get_namespace.assert_called_once_with(context='shared-ctx',
                                                       cloud='kubernetes')
            mock_core_api.return_value.list_namespaced_pod.assert_called_once()
            args, _ = (mock_core_api.return_value.list_namespaced_pod.call_args)
            assert args[0] == 'team-a'
        finally:
            self._stop(patches)

    @patch('sky.provision.kubernetes.utils.get_namespace')
    def test_falls_back_to_kubeconfig_default_when_unconfigured(
            self, mock_get_namespace):
        """When no namespace override is set the kubeconfig default is used.

        Pinned to preserve pre-feature behaviour: a user without any
        workspace or global ``kubernetes.namespace`` should see the
        same probe target as before.
        """
        mocks, patches = self._patch_common()
        mock_core_api = mocks[0]
        try:
            mock_get_namespace.return_value = 'kubeconfig-default'

            ok, _ = utils.check_credentials(context='shared-ctx')

            assert ok is True
            args, _ = (mock_core_api.return_value.list_namespaced_pod.call_args)
            assert args[0] == 'kubeconfig-default'
        finally:
            self._stop(patches)

    @patch('sky.provision.kubernetes.utils.get_namespace')
    def test_forwards_explicit_cloud(self, mock_get_namespace):
        """`cloud` arg is forwarded to `get_namespace`.

        Required so that the SSH path's credential check resolves
        under ``ssh.*`` and a global ``kubernetes.namespace`` setting
        does not bleed into SSH ``sky check`` results.
        """
        mocks, patches = self._patch_common()
        try:
            mock_get_namespace.return_value = 'kubeconfig-default'

            utils.check_credentials(context='ssh-cluster', cloud='ssh')

            mock_get_namespace.assert_called_once_with(context='ssh-cluster',
                                                       cloud='ssh')
        finally:
            self._stop(patches)


# ----------------------------------------------------------------------------
# Taint toleration tests (kubernetes.pod_config.spec.tolerations)
# ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    'taint,tolerations,expected',
    [
        # 1. Exact Equal match (the customer's case).
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'operator': 'Equal',
            'value': 'research',
            'effect': 'NoSchedule'
        }], True),
        # 2. Value mismatch under Equal.
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'operator': 'Equal',
            'value': 'staging',
            'effect': 'NoSchedule'
        }], False),
        # 3. Exists ignores value.
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'operator': 'Exists',
            'effect': 'NoSchedule'
        }], True),
        # 4. Empty effect on toleration matches all effects.
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'operator': 'Equal',
            'value': 'research'
        }], True),
        # 5. Effect mismatch.
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoExecute'
        }, [{
            'key': 'workload_pool',
            'operator': 'Equal',
            'value': 'research',
            'effect': 'NoSchedule'
        }], False),
        # 6. Empty key + Exists is a universal wildcard.
        ({
            'key': 'whatever',
            'value': 'any',
            'effect': 'NoSchedule'
        }, [{
            'operator': 'Exists'
        }], True),
        # 7. Wildcard restricted to a specific effect.
        ({
            'key': 'whatever',
            'value': 'any',
            'effect': 'NoSchedule'
        }, [{
            'operator': 'Exists',
            'effect': 'NoExecute'
        }], False),
        # 8. Default operator (Equal) when unspecified.
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }], True),
        # 9. Taint with no value, toleration with empty-string value.
        ({
            'key': 'workload_pool',
            'value': None,
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'operator': 'Equal',
            'value': '',
            'effect': 'NoSchedule'
        }], True),
        # 10. Taint with no value, toleration with explicit non-empty value.
        ({
            'key': 'workload_pool',
            'value': None,
            'effect': 'NoSchedule'
        }, [{
            'key': 'workload_pool',
            'operator': 'Equal',
            'value': 'research',
            'effect': 'NoSchedule'
        }], False),
        # 11. Any-of-list match (second toleration matches).
        ({
            'key': 'a',
            'value': 'b',
            'effect': 'NoSchedule'
        }, [
            {
                'key': 'a',
                'value': 'c',
                'effect': 'NoSchedule'
            },
            {
                'key': 'a',
                'value': 'b',
                'effect': 'NoSchedule'
            },
        ], True),
        # 12. Empty toleration list never matches.
        ({
            'key': 'a',
            'value': 'b',
            'effect': 'NoSchedule'
        }, [], False),
        # 13. Malformed (non-dict) toleration entries are skipped, not errors.
        ({
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule'
        }, [
            'not-a-dict',
            None,
            {
                'key': 'workload_pool',
                'value': 'research',
                'effect': 'NoSchedule'
            },
        ], True),
        # 14. Empty-key Equal is invalid (only Exists is valid with empty
        # key), so it must not match.
        ({
            'key': 'a',
            'value': 'b',
            'effect': 'NoSchedule'
        }, [{
            'operator': 'Equal',
            'value': 'b',
            'effect': 'NoSchedule'
        }], False),
    ])
def test_taint_is_tolerated(taint, tolerations, expected):
    assert utils.taint_is_tolerated(taint, tolerations) is expected


def test_get_configured_tolerations_global_only():
    """When only a global toleration is configured, it's returned."""
    global_tols = [{
        'key': 'workload_pool',
        'operator': 'Equal',
        'value': 'research',
        'effect': 'NoSchedule',
    }]
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {'spec': {'tolerations': global_tols}}
        result = utils.get_configured_tolerations(context='ctx-a')
        assert result == global_tols
        # Goes through resolve_effective_pod_config, which fetches the whole
        # pod_config dict (so the K8s dict-merge fires for per-context
        # overrides) with default_value={}.
        mock_get.assert_called_once_with(cloud='kubernetes',
                                         region='ctx-a',
                                         keys=('pod_config',),
                                         default_value={})


def test_get_configured_tolerations_none_configured():
    """No tolerations configured → None (preserves today's wire shape).

    Returning None ensures downstream get_taints(tolerations=None) skips
    the tolerated decoration entirely, so users without configured
    tolerations see byte-identical taint dicts to today.
    """
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = None
        result = utils.get_configured_tolerations(context='ctx-a')
        assert result is None


def test_get_configured_tolerations_defensive_against_garbage():
    """Non-dict spec / non-list tolerations / non-dict entries — all
    defaulted away without crashing the caller.

    `resolve_effective_pod_config` is typed to return `Dict[str, Any]`
    so we don't defend against the top-level `pod_config` itself being
    non-dict; only against malformed nested values.
    """
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        # spec isn't a dict.
        mock_get.return_value = {'spec': 'garbage'}
        assert utils.get_configured_tolerations(context='ctx-a') is None
        # tolerations isn't a list.
        mock_get.return_value = {'spec': {'tolerations': 'garbage'}}
        assert utils.get_configured_tolerations(context='ctx-a') is None
        # List with non-dict entries gets filtered.
        mock_get.return_value = {
            'spec': {
                'tolerations': [
                    {
                        'key': 'a',
                        'operator': 'Exists'
                    },
                    'garbage-string',
                    None,
                    42,
                ],
            },
        }
        result = utils.get_configured_tolerations(context='ctx-a')
        assert result == [{'key': 'a', 'operator': 'Exists'}]


def test_get_configured_tolerations_empty_list_preserved():
    """Explicit empty list in config → empty list (not None).

    Distinguishes "I'm setting an empty list" from "I didn't set anything".
    """
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {'spec': {'tolerations': []}}
        result = utils.get_configured_tolerations(context='ctx-a')
        assert result == []


def test_get_configured_tolerations_fetches_pod_config_dict():
    """Fetches `('pod_config',)` (the whole dict) — NOT
    `('pod_config', 'spec', 'tolerations')` directly.

    Fetching the leaf list bypasses the K8s-specific dict merge in
    `get_cloud_config_value_from_dict`, letting a per-context
    `tolerations` list clobber the global one. Fetching the dict
    triggers `merge_k8s_configs`, which appends list elements — matching
    what `resolve_effective_pod_config` does for the actual pod spec.
    """
    captured_keys = []

    def fake_get(cloud, region, keys, default_value):
        captured_keys.append(keys)
        return default_value

    with patch('sky.skypilot_config.get_effective_region_config',
               side_effect=fake_get):
        utils.get_configured_tolerations(context='ctx-a')
        assert ('pod_config',) in captured_keys, (
            f'Expected pod_config dict to be fetched (so the merge fires), '
            f'got: {captured_keys}')


def test_get_configured_tolerations_ssh_context_uses_ssh_namespace():
    """An `ssh-<pool>` context must be read under the `ssh.*` config
    namespace with the `ssh-` prefix stripped before applying
    `context_configs.<pool>` overrides — matching the SSH branch of
    `resolve_effective_pod_config`. The Kubernetes branch (cloud=None)
    would read the wrong namespace AND skip the prefix-stripping, so an
    `ssh-cluster1`-scoped toleration would be missed and a global
    `kubernetes.pod_config` toleration would leak onto SSH node health.
    """
    captured = []

    def fake_get(cloud, region, keys, default_value):
        captured.append((cloud, region))
        return default_value

    with patch('sky.skypilot_config.get_effective_region_config',
               side_effect=fake_get):
        utils.get_configured_tolerations(context='ssh-cluster1')
        # Expect (cloud='ssh', region='cluster1') — NOT
        # (cloud='kubernetes', region='ssh-cluster1').
        assert ('ssh', 'cluster1') in captured, (
            f'Expected SSH namespace + stripped prefix; got {captured}')


def test_get_configured_tolerations_extracts_from_pod_config_dict():
    """Merged pod_config dict → extract spec.tolerations."""
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {
            'metadata': {
                'labels': {
                    'team': 'research'
                }
            },
            'spec': {
                'tolerations': [
                    {
                        'key': 'global-key',
                        'operator': 'Exists'
                    },
                    {
                        'key': 'context-key',
                        'operator': 'Equal',
                        'value': 'v',
                        'effect': 'NoSchedule'
                    },
                ],
            },
        }
        result = utils.get_configured_tolerations(context='ctx-a')
        assert result == [
            {
                'key': 'global-key',
                'operator': 'Exists'
            },
            {
                'key': 'context-key',
                'operator': 'Equal',
                'value': 'v',
                'effect': 'NoSchedule'
            },
        ]


@pytest.mark.parametrize(
    'case_id,taint_value,tol_value,expected',
    [
        # YAML-parsed int taint/toleration values must still match via
        # str(). Without coercion, `value: 123` (unquoted YAML → int)
        # would not match a K8s taint value of '123' (str).
        ('yaml-int', '123', 123, True),
        # YAML-parsed bool: `value: true` → Python True must match a
        # taint string 'true' (lowercase). K8s stores taint values as
        # whatever Go's YAML serializer emits, which is always lowercase
        # for booleans. Without the bool-lowercase coercion, Python's
        # `str(True)` would yield 'True' and silently mismatch.
        ('yaml-bool', 'true', True, True),
        # Falsy YAML-int (`value: 0`) survives coercion. Regression for
        # the `str(x or '')` idiom which silently collapses 0 → ''.
        ('yaml-int-zero', '0', 0, True),
        # Falsy YAML-bool (`value: false`) — same regression risk as
        # int-zero, plus the same lowercase requirement as `yaml-bool`.
        ('yaml-bool-false', 'false', False, True),
        # Defensive: a Python-cased 'True'/'False' string on the K8s
        # side must NOT match a Python-bool toleration. The lowercase
        # coercion is strict; mismatches against 'True'/'False' don't
        # accidentally pass.
        ('python-cased-bool-no-match', 'True', True, False),
        ('python-cased-bool-false-no-match', 'False', False, False),
        # Inverse collapse: taint has value='' and toleration has
        # value=0. Must NOT match (toleration's 0 → '0' ≠ taint's '').
        ('inverse-collapse', '', 0, False),
    ],
    ids=lambda v: v if isinstance(v, str) else repr(v))
def test_taint_is_tolerated_str_coercion(case_id, taint_value, tol_value,
                                         expected):
    """YAML-parsed non-string taint/toleration values must coerce to str
    before comparison. Guards against the `str(x or '')` idiom which
    silently collapses falsy values (`0`, `False`) to `''`."""
    del case_id  # for pytest id only
    taint = {'key': 'foo', 'value': taint_value, 'effect': 'NoSchedule'}
    tolerations = [{
        'key': 'foo',
        'operator': 'Equal',
        'value': tol_value,
        'effect': 'NoSchedule',
    }]
    assert utils.taint_is_tolerated(taint, tolerations) is expected


@pytest.mark.parametrize('taints,expected', [
    (None, False),
    ([], False),
    ([{
        'key': 'a',
        'effect': 'NoSchedule'
    }], True),
    ([{
        'key': 'a',
        'effect': 'NoSchedule',
        'tolerated': True
    }], False),
    ([{
        'key': 'a',
        'effect': 'NoSchedule',
        'tolerated': False
    }], True),
    ([{
        'key': 'a',
        'effect': 'NoSchedule',
        'tolerated': True
    }, {
        'key': 'b',
        'effect': 'NoSchedule'
    }], True),
])
def test_has_untolerated_taint(taints, expected):
    """The shared predicate used by catalog / get_kubernetes_node_info /
    sky-show-gpus aggregation.

    A missing `tolerated` key counts as un-tolerated (backwards-compat
    with servers that don't decorate the field), and an empty/None list
    is never un-tolerated.
    """
    assert utils.has_untolerated_taint(taints) is expected


def _make_v1node_with_taints(taints):
    """Helper to build a V1Node with the supplied taints."""
    return utils.V1Node.from_dict({
        'metadata': {
            'name': 'worker-1',
            'labels': {},
        },
        'status': {
            'allocatable': {},
            'capacity': {},
            'addresses': [],
            'conditions': [{
                'type': 'Ready',
                'status': 'True',
            }],
        },
        'spec': {
            'unschedulable': False,
            'taints': taints,
        },
    })


def test_v1node_get_taints_tolerations_none_is_backward_compatible():
    """tolerations=None: dicts have no 'tolerated' key (identical to today)."""
    node = _make_v1node_with_taints([{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
    }])
    out = node.get_taints()
    assert out == [{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
    }]
    # And explicit None matches.
    assert node.get_taints(tolerations=None) == out


def test_v1node_get_taints_tolerations_empty_marks_all_false():
    """tolerations=[]: every retained taint gets tolerated=False."""
    node = _make_v1node_with_taints([{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
    }])
    out = node.get_taints(tolerations=[])
    assert out == [{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
        'tolerated': False,
    }]


def test_v1node_get_taints_tolerations_matches_user_taint():
    """A matching configured toleration sets tolerated=True."""
    node = _make_v1node_with_taints([{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
    }])
    tols = [{
        'key': 'workload_pool',
        'operator': 'Equal',
        'value': 'research',
        'effect': 'NoSchedule',
    }]
    out = node.get_taints(tolerations=tols)
    assert out == [{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
        'tolerated': True,
    }]


def test_v1node_get_taints_exclude_filters_still_apply_with_tolerations():
    """exclude_* filters drop taints regardless of tolerations.

    A tolerated handled-key taint is still dropped by exclude_keys, so it
    doesn't appear in the output. The non-excluded taint comes through
    with tolerated=True from the user toleration.
    """
    node = _make_v1node_with_taints([
        {
            'key': 'nvidia.com/gpu',
            'effect': 'NoSchedule',
        },
        {
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule',
        },
    ])
    tols = [{
        # Wildcard toleration that would otherwise mark every taint
        # tolerated.
        'operator': 'Exists',
    }]
    out = node.get_taints(
        exclude_keys=['nvidia.com/gpu'],
        tolerations=tols,
    )
    assert out == [{
        'key': 'workload_pool',
        'value': 'research',
        'effect': 'NoSchedule',
        'tolerated': True,
    }]


def test_v1node_get_taints_mixed_tolerated_and_untolerated():
    """Mixed taints get individual tolerated flags."""
    node = _make_v1node_with_taints([
        {
            'key': 'workload_pool',
            'value': 'research',
            'effect': 'NoSchedule',
        },
        {
            'key': 'dangerous',
            'value': 'true',
            'effect': 'NoSchedule',
        },
    ])
    tols = [{
        'key': 'workload_pool',
        'operator': 'Equal',
        'value': 'research',
        'effect': 'NoSchedule',
    }]
    out = node.get_taints(tolerations=tols)
    by_key = {t['key']: t['tolerated'] for t in out}
    assert by_key == {'workload_pool': True, 'dangerous': False}


# ---------------------------------------------------------------------------
# Pod termination reason / OOM diagnosis helpers
# (get_condensed_pod_reason, pod_terminated_abnormally,
#  diagnose_terminated_pod)
# ---------------------------------------------------------------------------


def _make_container_status(*,
                           terminated_reason=None,
                           terminated_exit_code=None,
                           last_terminated_reason=None,
                           last_terminated_exit_code=None,
                           waiting_reason=None,
                           waiting_message=None):
    """Build a V1ContainerStatus with the given current/last/waiting state."""
    state = kubernetes.client.V1ContainerState()
    if terminated_reason is not None or terminated_exit_code is not None:
        state.terminated = kubernetes.client.V1ContainerStateTerminated(
            exit_code=terminated_exit_code or 0, reason=terminated_reason)
    if waiting_reason is not None:
        state.waiting = kubernetes.client.V1ContainerStateWaiting(
            reason=waiting_reason, message=waiting_message)
    last_state = kubernetes.client.V1ContainerState()
    if last_terminated_reason is not None or last_terminated_exit_code is not None:
        last_state.terminated = kubernetes.client.V1ContainerStateTerminated(
            exit_code=last_terminated_exit_code or 0,
            reason=last_terminated_reason)
    return kubernetes.client.V1ContainerStatus(name='c',
                                               image='img',
                                               image_id='',
                                               ready=False,
                                               restart_count=0,
                                               state=state,
                                               last_state=last_state)


def _make_pod(*,
              phase=None,
              conditions=None,
              container_statuses=None,
              reason=None,
              message=None):
    return kubernetes.client.V1Pod(
        metadata=kubernetes.client.V1ObjectMeta(name='mypod'),
        status=kubernetes.client.V1PodStatus(
            phase=phase,
            conditions=conditions,
            container_statuses=container_statuses,
            reason=reason,
            message=message))


def test_get_condensed_pod_reason_oomkilled():
    pod = _make_pod(phase='Failed',
                    container_statuses=[
                        _make_container_status(terminated_reason='OOMKilled',
                                               terminated_exit_code=137)
                    ])
    assert utils.get_condensed_pod_reason(pod) == 'OOMKilled (exit code 137)'


def test_get_condensed_pod_reason_uses_last_state():
    # OOMKilled recorded only in last_state (e.g. mid-restart).
    pod = _make_pod(phase='Running',
                    container_statuses=[
                        _make_container_status(
                            last_terminated_reason='OOMKilled',
                            last_terminated_exit_code=137)
                    ])
    assert utils.get_condensed_pod_reason(pod) == 'OOMKilled (exit code 137)'


def test_get_condensed_pod_reason_no_reason_has_exit_code():
    pod = _make_pod(
        phase='Failed',
        container_statuses=[_make_container_status(terminated_exit_code=1)])
    assert utils.get_condensed_pod_reason(pod) == 'Terminated with exit code 1'


def test_get_condensed_pod_reason_kueue_preemption_wins():
    cond = kubernetes.client.V1PodCondition(type='TerminationTarget',
                                            status='True',
                                            reason='Preempted',
                                            message='by higher priority')
    pod = _make_pod(phase='Failed',
                    conditions=[cond],
                    container_statuses=[
                        _make_container_status(terminated_reason='OOMKilled',
                                               terminated_exit_code=137)
                    ])
    assert utils.get_condensed_pod_reason(pod) == (
        'Preempted by Kueue: Preempted (by higher priority)')


def test_get_condensed_pod_reason_fallback():
    pod = _make_pod(phase='Failed', container_statuses=[])
    assert utils.get_condensed_pod_reason(pod) == 'Terminated unexpectedly'


def test_get_condensed_pod_reason_evicted_ephemeral():
    # Ephemeral-storage eviction is recorded at the pod level, not in
    # container statuses.
    pod = _make_pod(
        phase='Failed',
        reason='Evicted',
        message='Pod ephemeral local storage usage exceeds the total limit '
        'of containers 1Gi.',
        container_statuses=[])
    reason = utils.get_condensed_pod_reason(pod)
    assert reason.startswith('Evicted: ')
    assert 'ephemeral' in reason


def test_get_condensed_pod_reason_oomkilled_not_masked_by_pod_reason():
    # Container OOMKilled (no pod-level reason set) still wins.
    pod = _make_pod(phase='Failed',
                    container_statuses=[
                        _make_container_status(terminated_reason='OOMKilled',
                                               terminated_exit_code=137)
                    ])
    assert utils.get_condensed_pod_reason(pod) == 'OOMKilled (exit code 137)'


def test_get_condensed_pod_reason_status_none():
    # A pod with no status (e.g. not yet scheduled) must not crash.
    pod = kubernetes.client.V1Pod(status=None)
    assert utils.get_condensed_pod_reason(pod) == 'Terminated unexpectedly'


def test_pod_terminated_abnormally_failed_phase():
    assert utils.pod_terminated_abnormally(_make_pod(phase='Failed')) is True


def test_pod_terminated_abnormally_nonzero_container_exit():
    pod = _make_pod(phase='Running',
                    container_statuses=[
                        _make_container_status(terminated_reason='OOMKilled',
                                               terminated_exit_code=137)
                    ])
    assert utils.pod_terminated_abnormally(pod) is True


def test_pod_terminated_abnormally_crashloopbackoff():
    pod = _make_pod(
        phase='Running',
        container_statuses=[
            _make_container_status(waiting_reason='CrashLoopBackOff')
        ])
    assert utils.pod_terminated_abnormally(pod) is True


def test_pod_terminated_abnormally_clean_success():
    pod = _make_pod(phase='Succeeded',
                    container_statuses=[
                        _make_container_status(terminated_reason='Completed',
                                               terminated_exit_code=0)
                    ])
    assert utils.pod_terminated_abnormally(pod) is False


def test_pod_terminated_abnormally_status_none():
    # A pod with no status must not crash and is not considered abnormal.
    pod = kubernetes.client.V1Pod(status=None)
    assert utils.pod_terminated_abnormally(pod) is False


def _patch_read_pod(monkeypatch, pod=None, side_effect=None):
    core_api = mock.MagicMock()
    if side_effect is not None:
        core_api.read_namespaced_pod.side_effect = side_effect
    else:
        core_api.read_namespaced_pod.return_value = pod
    monkeypatch.setattr(utils.kubernetes, 'core_api', lambda context: core_api)
    return core_api


def test_diagnose_terminated_pod_oom_includes_reason_and_hint(monkeypatch):
    pod = _make_pod(phase='Failed',
                    container_statuses=[
                        _make_container_status(terminated_reason='OOMKilled',
                                               terminated_exit_code=137)
                    ])
    _patch_read_pod(monkeypatch, pod=pod)
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg is not None
    assert 'OOMKilled (exit code 137)' in msg
    assert 'mypod' in msg
    assert 'Hint:' in msg
    assert 'ran out of memory' in msg


def test_diagnose_terminated_pod_healthy_returns_none(monkeypatch):
    pod = _make_pod(phase='Running',
                    container_statuses=[_make_container_status()])
    _patch_read_pod(monkeypatch, pod=pod)
    assert utils.diagnose_terminated_pod('ctx', 'ns', 'mypod') is None


def test_diagnose_terminated_pod_read_error_returns_none(monkeypatch):
    _patch_read_pod(monkeypatch, side_effect=RuntimeError('api down'))
    assert utils.diagnose_terminated_pod('ctx', 'ns', 'mypod') is None


def test_diagnose_terminated_pod_non_oom_has_no_hint(monkeypatch):
    pod = _make_pod(phase='Failed',
                    container_statuses=[
                        _make_container_status(terminated_reason='Error',
                                               terminated_exit_code=1)
                    ])
    _patch_read_pod(monkeypatch, pod=pod)
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg is not None
    assert 'Error (exit code 1)' in msg
    assert 'Hint:' not in msg


# The shape a host port clash leaves in the container log: a traceback whose
# last frame is the explanation the user needs.
_CLASH_LOG = """+ python -m sky.provision.kubernetes.host_network_probe --mode head
Traceback (most recent call last):
  File "/opt/sky/host_network_probe.py", line 170, in _verify_free
    sock.bind(('0.0.0.0', port))
OSError: [Errno 98] Address already in use

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "/opt/sky/host_network_probe.py", line 174, in _verify_free
    raise RuntimeError(
RuntimeError: Assigned host port 33499 (gcs) is already in use on this node.
Launching again assigns a different block and usually succeeds.
This node's ephemeral port range is 32768-60999, which covers port 33499.
"""


def _error_pod(**status_kwargs):
    return _make_pod(
        phase='Failed',
        container_statuses=[_make_container_status(**status_kwargs)])


def test_diagnose_self_exit_surfaces_the_exception_not_the_traceback(
        monkeypatch):
    """The clash message was only reachable through kubectl logs."""
    core_api = _patch_read_pod(monkeypatch,
                               pod=_error_pod(terminated_reason='Error',
                                              terminated_exit_code=1))
    core_api.read_namespaced_pod_log.return_value = _CLASH_LOG
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert 'Error (exit code 1)' in msg
    assert 'Assigned host port 33499 (gcs) is already in use' in msg
    # Recovery's OOM classifier stops at this marker; the pair must agree.
    assert constants.CONTAINER_OUTPUT_MARKER in msg
    assert 'which covers port 33499' in msg
    # From the last exception on, not the chained one above it.
    assert 'OSError' not in msg
    assert 'Traceback' not in msg
    assert core_api.read_namespaced_pod_log.call_args.kwargs['previous'] is False


def test_diagnose_self_exit_without_a_traceback_keeps_the_last_lines(
        monkeypatch):
    core_api = _patch_read_pod(monkeypatch,
                               pod=_error_pod(terminated_reason='Error',
                                              terminated_exit_code=2))
    core_api.read_namespaced_pod_log.return_value = '\n'.join(
        f'line {i}' for i in range(30)) + '\n'
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert 'line 29' in msg and 'line 20' in msg
    assert 'line 19' not in msg


def test_diagnose_a_restarted_container_reads_the_previous_run(monkeypatch):
    core_api = _patch_read_pod(monkeypatch,
                               pod=_error_pod(last_terminated_reason='Error',
                                              last_terminated_exit_code=1))
    core_api.read_namespaced_pod_log.return_value = _CLASH_LOG
    utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert core_api.read_namespaced_pod_log.call_args.kwargs['previous'] is True


def test_diagnose_oom_does_not_read_the_log(monkeypatch):
    """Killed from outside: the container's output does not say why."""
    core_api = _patch_read_pod(monkeypatch,
                               pod=_error_pod(terminated_reason='OOMKilled',
                                              terminated_exit_code=137))
    utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    core_api.read_namespaced_pod_log.assert_not_called()


def test_diagnose_log_read_failure_keeps_the_reason(monkeypatch):
    """The log is extra context; losing it must not lose the reason."""
    core_api = _patch_read_pod(monkeypatch,
                               pod=_error_pod(terminated_reason='Error',
                                              terminated_exit_code=1))
    core_api.read_namespaced_pod_log.side_effect = RuntimeError('forbidden')
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg == 'Pod mypod terminated: Error (exit code 1).'


def test_diagnose_terminated_pod_evicted_ephemeral(monkeypatch):
    pod = _make_pod(
        phase='Failed',
        reason='Evicted',
        message='Pod ephemeral local storage usage exceeds the total limit '
        'of containers 1Gi.',
        container_statuses=[])
    _patch_read_pod(monkeypatch, pod=pod)
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg is not None
    assert 'Evicted' in msg
    assert 'ephemeral' in msg
    assert 'Hint:' in msg


def test_match_kubernetes_failure_hint_oom():
    assert 'ran out of memory' in utils.match_kubernetes_failure_hint(
        'OOMKilled (exit code 137)')


def test_match_kubernetes_failure_hint_multi_substring():
    # ErrImagePull is one of two substrings mapped to the image hint.
    assert 'image tag' in utils.match_kubernetes_failure_hint('ErrImagePull')


def test_match_kubernetes_failure_hint_no_match_returns_none():
    assert utils.match_kubernetes_failure_hint('SomeUnknownReason') is None


def test_match_kubernetes_failure_hint_ephemeral_precedes_evicted():
    # An ephemeral-storage eviction reason contains both substrings; the more
    # specific 'ephemeral' hint must win.
    hint = utils.match_kubernetes_failure_hint(
        'Evicted: Pod ephemeral local storage usage exceeds the total limit')
    assert hint is not None
    assert 'ephemeral' in hint


def test_match_kubernetes_failure_hint_generic_eviction():
    # A non-ephemeral eviction falls to the general eviction hint.
    hint = utils.match_kubernetes_failure_hint(
        'Evicted: The node was low on resource: memory')
    assert hint is not None
    assert hint.startswith(
        'The pod was evicted by the node under resource pressure.')


def test_match_kubernetes_failure_hint_ignores_a_token_inside_a_longer_word():
    """A queue controller's eviction must not trip the node-pressure hint.

    A queue admission controller that evicts an admitted workload names the
    eviction `WorkloadEvictedDueToPodsReadyTimeout`, which contains 'Evicted'
    as part of a camelCase identifier. Matched as a substring, the provision
    failure told the user to increase `resources.memory` / `resources.disk_size`
    -- advice that cannot fix a workload a queue evicted.
    """
    pod_names = ['sky-cluster-head']
    cluster = 'sky-cluster'
    reason = (f'Pod(s) {pod_names} of cluster {cluster!r} were deleted while '
              'SkyPilot was waiting for them to be scheduled: '
              'sky-cluster-head: Preempted by Kueue: '
              'WorkloadEvictedDueToPodsReadyTimeout (Exceeded the PodsReady '
              'timeout default/sky-cluster).')
    assert utils.match_kubernetes_failure_hint(reason) is None


def test_reason_matches_failure_token_word_boundaries():
    # Named as a word of its own, whatever punctuation surrounds it.
    assert utils.reason_matches_failure_token('Evicted: low on memory',
                                              'Evicted')
    assert utils.reason_matches_failure_token('pod-0 (Evicted)', 'Evicted')
    assert utils.reason_matches_failure_token('Evicted', 'Evicted')
    # Buried in a longer word: not this failure.
    assert not utils.reason_matches_failure_token(
        'WorkloadEvictedDueToPodsReadyTimeout', 'Evicted')
    assert not utils.reason_matches_failure_token('PodEvicted', 'Evicted')
    assert not utils.reason_matches_failure_token('Evicted2', 'Evicted')
    # Only alphanumeric edges are anchored, so a multi-word marker wrapped in
    # punctuation still matches.
    assert utils.reason_matches_failure_token(
        f'OOMKilled (exit code 137, {utils.NO_MEMORY_LIMIT_MARKER})',
        utils.NO_MEMORY_LIMIT_MARKER)


# ---------------------------------------------------------------------------
#  Deriving a reason from a pod's own events (reason_from_pod_events,
#  last_pod_event_context), which outlive the pod they describe.
# ---------------------------------------------------------------------------

_POD_CREATED_AT = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)


def _make_pod_event(reason, message, type_='Normal', at=0):
    """A pod event, shaped like what the API server returns.

    *at* is seconds relative to _POD_CREATED_AT; a negative value is an event
    left behind by whatever held the same pod name before this pod.
    """
    event = mock.MagicMock()
    event.reason = reason
    event.message = message
    event.type = type_
    # event_last_observed prefers these over the creation timestamp; leaving
    # them as auto-created MagicMocks would make the event read as undated.
    event.series = None
    event.last_timestamp = None
    event.event_time = None
    event.metadata.creation_timestamp = (_POD_CREATED_AT +
                                         datetime.timedelta(seconds=at))
    return event


def test_a_deletion_cause_outranks_a_newer_generic_event():
    """The informative event is usually not the last one: the kubelet's
    Killing follows whatever actually caused the deletion."""
    events = [
        _make_pod_event('Killing', 'Stopping container ray-node', at=12),
        _make_pod_event('Stopped',
                        'Exceeded the PodsReady timeout default/wl',
                        at=10),
    ]
    assert utils.reason_from_pod_events(events) == (
        'Stopped by Kueue: Exceeded the PodsReady timeout default/wl')


def test_events_that_do_not_name_a_deletion_cause_do_not_count():
    """Callers report whatever comes back as an identified cause, so the
    scheduler's complaint and the kubelet's kill notice must not."""
    assert utils.reason_from_pod_events([
        _make_pod_event('FailedScheduling',
                        '0/1 nodes are available: 1 Insufficient cpu.',
                        type_='Warning',
                        at=5),
        _make_pod_event('Scheduled', 'Successfully assigned ns/p to n'),
    ]) is None
    assert utils.reason_from_pod_events(
        [_make_pod_event('Killing', 'Stopping container ray-node')]) is None
    assert utils.reason_from_pod_events([]) is None


def test_a_reason_reads_like_a_pod_status_reason():
    """The shape is '<Reason>: <message>', the same as what
    get_condensed_pod_reason produces, so the two are interchangeable in a
    failure message. The kubelet is not the only thing that emits Evicted --
    node autoscalers emit it for every pod they drain -- so the message is
    left to name the actor."""
    assert utils.reason_from_pod_events([
        _make_pod_event('Evicted',
                        'The node was low on resource: ephemeral-storage',
                        type_='Warning')
    ]) == 'Evicted: The node was low on resource: ephemeral-storage'
    # 'Stopped' alone reads like the user stopped something, so that one
    # reason is reported with its actor.
    assert utils.reason_from_pod_events([_make_pod_event('Stopped', '')
                                        ]) == 'Stopped by Kueue'


def test_events_from_before_the_pod_are_not_evidence():
    """An event older than the pod describes whatever held its name before
    it."""
    old = [
        _make_pod_event('Stopped',
                        'Exceeded the PodsReady timeout default/old',
                        at=-1800)
    ]
    assert utils.reason_from_pod_events(old, _POD_CREATED_AT) is None
    # Without a creation time to compare against, nothing is filtered.
    assert utils.reason_from_pod_events(old) is not None
    # Clock skew between this process and the API server that stamps the
    # events must not throw away the pod's own events.
    recent = [
        _make_pod_event('Stopped',
                        'Exceeded the PodsReady timeout default/wl',
                        at=-5)
    ]
    assert utils.reason_from_pod_events(recent, _POD_CREATED_AT) is not None


def test_an_undated_event_is_not_assumed_to_be_stale():
    event = _make_pod_event('Stopped', 'Exceeded the PodsReady timeout')
    event.metadata.creation_timestamp = None
    assert utils.reason_from_pod_events([event], _POD_CREATED_AT) is not None


def test_the_last_event_is_offered_as_context():
    """Not as a cause -- see the tests above -- but it is still the last thing
    anything said about the pod."""
    assert utils.last_pod_event_context([
        _make_pod_event('Scheduled', 'Successfully assigned ns/p to n', at=6),
        _make_pod_event('FailedScheduling',
                        '0/1 nodes are available',
                        type_='Warning',
                        at=5),
    ]) == 'FailedScheduling: 0/1 nodes are available'
    assert utils.last_pod_event_context(
        [_make_pod_event('Killing', 'Stopping container ray-node',
                         at=5)]) == 'Killing: Stopping container ray-node'
    assert utils.last_pod_event_context([
        _make_pod_event('Scheduled', 'Successfully assigned ns/p to n')
    ]) is None


def _patch_pod_events(monkeypatch, core_api, events):
    core_api.list_namespaced_event.return_value = mock.MagicMock(items=events)
    monkeypatch.setattr(utils.kubernetes, 'core_api', lambda context: core_api)


def test_diagnose_terminated_pod_deleted_pod_reports_its_events(monkeypatch):
    """The runtime-setup path shares the gap this change is about: a pod that
    something else deleted reads back as a 404, and the diagnosis used to
    return nothing at all. Its events outlive it and say who did it."""
    core_api = _patch_read_pod(monkeypatch,
                               side_effect=kubernetes.client.rest.ApiException(
                                   status=404, reason='Not Found'))
    _patch_pod_events(monkeypatch, core_api, [
        _make_pod_event('Stopped', 'Exceeded the PodsReady timeout default/wl')
    ])
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg == ('Pod mypod was deleted: Stopped by Kueue: Exceeded the '
                   'PodsReady timeout default/wl.')


def test_diagnose_terminated_pod_deleted_pod_keeps_its_hint(monkeypatch):
    core_api = _patch_read_pod(monkeypatch,
                               side_effect=kubernetes.client.rest.ApiException(
                                   status=404, reason='Not Found'))
    _patch_pod_events(monkeypatch, core_api, [
        _make_pod_event('Evicted',
                        'The node was low on resource: ephemeral-storage.',
                        type_='Warning')
    ])
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg is not None
    assert 'was deleted: Evicted' in msg
    assert 'Hint:' in msg
    assert 'resources.disk_size' in msg


def test_diagnose_terminated_pod_deleted_pod_with_nothing_to_say(monkeypatch):
    """Every `sky down` leaves a pod that reads back as a 404; only one whose
    events name a cause is worth reporting."""
    core_api = _patch_read_pod(monkeypatch,
                               side_effect=kubernetes.client.rest.ApiException(
                                   status=404, reason='Not Found'))
    _patch_pod_events(monkeypatch, core_api,
                      [_make_pod_event('Killing', 'Stopping container ray')])
    assert utils.diagnose_terminated_pod('ctx', 'ns', 'mypod') is None


def test_diagnose_terminated_pod_other_api_error_returns_none(monkeypatch):
    _patch_read_pod(monkeypatch,
                    side_effect=kubernetes.client.rest.ApiException(
                        status=500, reason='Internal Server Error'))
    assert utils.diagnose_terminated_pod('ctx', 'ns', 'mypod') is None


def test_get_failure_hint_reasons_flattens_table():
    reasons = utils.get_failure_hint_reasons()
    # Every reason with a hint must report as a specific cause; otherwise each
    # reason has a match_kubernetes_failure_hint hit.
    for reason in reasons:
        assert utils.match_kubernetes_failure_hint(reason) is not None
    assert 'OOMKilled' in reasons and 'Evicted' in reasons


def test_diagnose_terminated_pod_substitutes_dashboard_url_token(monkeypatch):
    # A matched hint containing {dashboard_url} is rendered with a generic
    # phrase, since this module can't resolve the real URL.
    pod = _make_pod(phase='Failed',
                    container_statuses=[
                        _make_container_status(
                            terminated_reason='Insufficient memory',
                            terminated_exit_code=1)
                    ])
    _patch_read_pod(monkeypatch, pod=pod)
    msg = utils.diagnose_terminated_pod('ctx', 'ns', 'mypod')
    assert msg is not None
    assert '{dashboard_url}' not in msg
    assert 'the SkyPilot dashboard infra page' in msg


def test_get_spot_label_karpenter():
    """use_spot on a Karpenter context maps to karpenter.sh/capacity-type."""
    kat = utils.kubernetes_enums.KubernetesAutoscalerType
    with mock.patch.object(utils, 'get_kubernetes_nodes', return_value=[]), \
         mock.patch.object(utils, 'get_autoscaler_type',
                           return_value=kat.KARPENTER):
        assert utils.get_spot_label('ctx') == ('karpenter.sh/capacity-type',
                                               'spot')


def test_get_spot_label_gke_unchanged():
    """GKE spot label is unchanged by the Karpenter addition."""
    kat = utils.kubernetes_enums.KubernetesAutoscalerType
    with mock.patch.object(utils, 'get_kubernetes_nodes', return_value=[]), \
         mock.patch.object(utils, 'get_autoscaler_type',
                           return_value=kat.GKE):
        assert utils.get_spot_label('ctx') == ('cloud.google.com/gke-spot',
                                               'true')


def test_get_spot_label_none_without_known_autoscaler():
    """No autoscaler (or one without a known spot label) -> no spot label."""
    with mock.patch.object(utils, 'get_kubernetes_nodes', return_value=[]), \
         mock.patch.object(utils, 'get_autoscaler_type', return_value=None):
        assert utils.get_spot_label('ctx') == (None, None)


def test_match_kubernetes_failure_hint_text_realistic_eviction_reason():
    """The display helper maps a real kubelet eviction reason to the hint.

    Uses the full reason string as it appears in the abnormal->INIT cluster
    event (see backend_utils._update_cluster_status), exercising the display
    (`_text`) variant end to end. The reason contains both 'ephemeral' and
    'Evicted'; the 'ephemeral' entry must win, so the resolved hint points at
    `resources.disk_size`.
    """
    reason = ('Evicted: The node was low on resource: ephemeral-storage. '
              'Threshold quantity: 380764701840, available: 13249836Ki. '
              'Container ray-node was using 4943246992Ki, request is 0, has '
              'larger consumption of ephemeral-storage.')
    hint = utils.match_kubernetes_failure_hint_text(reason)
    assert hint is not None
    assert 'resources.disk_size' in hint


def test_get_node_accelerator_count_neuron():
    """AWS Neuron count is read from the aws.amazon.com/neuron resource key."""
    with unittest.mock.patch(
            'sky.provision.kubernetes.utils.get_gpu_resource_key',
            return_value='nvidia.com/gpu'):
        # Neuron node: count from the Neuron resource key.
        assert utils.get_node_accelerator_count(
            None, {'aws.amazon.com/neuron': '16'}) == 16
        # GPU / TPU paths unchanged.
        assert utils.get_node_accelerator_count(None,
                                                {'nvidia.com/gpu': '8'}) == 8
        assert utils.get_node_accelerator_count(None,
                                                {'google.com/tpu': '4'}) == 4
        # No accelerator -> 0.
        assert utils.get_node_accelerator_count(None, {'cpu': '4'}) == 0


def test_get_node_accelerator_count_multiple_families_no_crash():
    """A node advertising multiple accelerator families must not crash the
    caller (e.g. sky status/show-gpus); it warns and returns the first family
    found (GPU > TPU > Neuron)."""
    with unittest.mock.patch(
            'sky.provision.kubernetes.utils.get_gpu_resource_key',
            return_value='nvidia.com/gpu'):
        # GPU + Neuron on the same node -> GPU wins, no exception.
        assert utils.get_node_accelerator_count(None, {
            'nvidia.com/gpu': '8',
            'aws.amazon.com/neuron': '16',
        }) == 8


def test_get_handled_taint_keys_includes_neuron():
    assert utils.NEURON_RESOURCE_KEY in utils.get_handled_taint_keys()


class TestGetNodeAffinity:
    """Tests for utils.get_node_affinity."""

    def test_none_when_no_terms(self):
        """No accelerator key and no avoid keys -> no affinity."""
        assert utils.get_node_affinity(None, None, None) is None

    def test_none_when_key_without_values(self):
        """A key with None values does not produce a required term."""
        assert utils.get_node_affinity('skypilot.co/accelerator', None,
                                       None) is None

    def test_required_term_single_value(self):
        affinity = utils.get_node_affinity('skypilot.co/accelerator', ['H100'],
                                           None)
        assert affinity == {
            'requiredDuringSchedulingIgnoredDuringExecution': {
                'nodeSelectorTerms': [{
                    'matchExpressions': [{
                        'key': 'skypilot.co/accelerator',
                        'operator': 'In',
                        'values': ['H100'],
                    }],
                }],
            },
        }

    def test_required_term_multiple_values(self):
        affinity = utils.get_node_affinity('skypilot.co/accelerator',
                                           ['A100', 'A100-80GB'], None)
        assert affinity == {
            'requiredDuringSchedulingIgnoredDuringExecution': {
                'nodeSelectorTerms': [{
                    'matchExpressions': [{
                        'key': 'skypilot.co/accelerator',
                        'operator': 'In',
                        'values': ['A100', 'A100-80GB'],
                    }],
                }],
            },
        }

    def test_preferred_term_only(self):
        """CPU-only: avoid keys steer away from accelerator nodes."""
        affinity = utils.get_node_affinity(
            None, None, ['nvidia.com/gpu.present', 'gke-tpu-accelerator'])
        assert affinity == {
            'preferredDuringSchedulingIgnoredDuringExecution': [{
                'weight': 1,
                'preference': {
                    'matchExpressions': [
                        {
                            'key': 'nvidia.com/gpu.present',
                            'operator': 'DoesNotExist',
                        },
                        {
                            'key': 'gke-tpu-accelerator',
                            'operator': 'DoesNotExist',
                        },
                    ],
                },
            }],
        }

    def test_both_terms(self):
        affinity = utils.get_node_affinity('skypilot.co/accelerator', ['H100'],
                                           ['some-other-key'])
        assert affinity is not None
        assert set(affinity.keys()) == {
            'requiredDuringSchedulingIgnoredDuringExecution',
            'preferredDuringSchedulingIgnoredDuringExecution',
        }


def _pod_fields(acc_label_key=None,
                acc_label_values=None,
                avoid_label_keys=None,
                topology_label_key=None,
                topology_label_value=None,
                spot_label_key=None,
                spot_label_value=None,
                enable_flex_start=False):
    return utils.get_pod_fields(acc_label_key=acc_label_key,
                                acc_label_values=acc_label_values,
                                avoid_label_keys=avoid_label_keys,
                                topology_label_key=topology_label_key,
                                topology_label_value=topology_label_value,
                                spot_label_key=spot_label_key,
                                spot_label_value=spot_label_value,
                                enable_flex_start=enable_flex_start)


class TestGetNodeSelector:
    """Tests for utils.get_node_selector."""

    def test_none_when_no_entries(self):
        assert utils.get_node_selector(None, None, None, None, False) is None

    def test_none_when_key_without_value(self):
        """A key with a None value does not produce an entry."""
        assert utils.get_node_selector('cloud.google.com/gke-tpu-topology',
                                       None, 'cloud.google.com/gke-spot', None,
                                       False) is None

    def test_topology_only(self):
        assert utils.get_node_selector(
            'cloud.google.com/gke-tpu-topology', '2x2', None, None, False) == {
                'cloud.google.com/gke-tpu-topology': '2x2',
            }

    def test_spot_only(self):
        assert utils.get_node_selector(None, None, 'cloud.google.com/gke-spot',
                                       'true', False) == {
                                           'cloud.google.com/gke-spot': 'true',
                                       }

    def test_flex_start_only(self):
        assert utils.get_node_selector(None, None, None, None, True) == {
            'cloud.google.com/gke-flex-start': 'true',
        }

    def test_all_entries(self):
        assert utils.get_node_selector(
            'cloud.google.com/gke-tpu-topology', '2x2',
            'cloud.google.com/gke-spot', 'true', True) == {
                'cloud.google.com/gke-tpu-topology': '2x2',
                'cloud.google.com/gke-spot': 'true',
                'cloud.google.com/gke-flex-start': 'true',
            }


class TestGetSpotToleration:
    """Tests for utils.get_spot_toleration."""

    def test_none_without_a_spot_label(self):
        assert utils.get_spot_toleration(None, None) is None
        assert utils.get_spot_toleration('cloud.google.com/gke-spot',
                                         None) is None

    def test_tolerates_the_spot_taint(self):
        assert utils.get_spot_toleration(
            'karpenter.sh/capacity-type', 'spot') == {
                'key': 'karpenter.sh/capacity-type',
                'operator': 'Equal',
                'value': 'spot',
                'effect': 'NoSchedule',
            }


class TestPodFields:
    """Tests for utils.get_pod_fields and utils.combine_pod_fields."""

    @staticmethod
    def _cluster_yaml(pod_spec):
        return {
            'available_node_types': {
                'ray_head_default': {
                    'node_config': {
                        'spec': pod_spec
                    }
                }
            }
        }

    @staticmethod
    def _pod_spec(cluster_yaml):
        return cluster_yaml['available_node_types']['ray_head_default'][
            'node_config']['spec']

    def test_empty_when_no_field_applies(self):
        assert _pod_fields() == {}

    def test_node_affinity_is_a_pod_spec_field(self):
        pod_fields = _pod_fields('skypilot.co/accelerator', ['H100'],
                                 ['some-other-key'])
        assert pod_fields == {
            'spec': {
                'affinity': {
                    'nodeAffinity': utils.get_node_affinity(
                        'skypilot.co/accelerator', ['H100'], ['some-other-key'])
                }
            }
        }

    def test_combine_keeps_what_the_template_rendered(self):
        """The merge adds to an affinity the template already rendered."""
        pod_affinity = {
            'preferredDuringSchedulingIgnoredDuringExecution': [{
                'weight': 1
            }]
        }
        cluster_yaml = self._cluster_yaml({
            'containers': [{
                'name': 'ray-node'
            }],
            'affinity': {
                'podAffinity': pod_affinity
            },
        })
        pod_fields = _pod_fields('skypilot.co/accelerator', ['H100'])

        combined = utils.combine_pod_fields(cluster_yaml, pod_fields)

        assert self._pod_spec(combined) == {
            'containers': [{
                'name': 'ray-node'
            }],
            'affinity': {
                'podAffinity': pod_affinity,
                'nodeAffinity': pod_fields['spec']['affinity']['nodeAffinity'],
            },
        }

    def test_combine_adds_an_affinity_the_template_did_not_render(self):
        cluster_yaml = self._cluster_yaml(
            {'containers': [{
                'name': 'ray-node'
            }]})
        pod_fields = _pod_fields(avoid_label_keys=['some-other-key'])

        combined = utils.combine_pod_fields(cluster_yaml, pod_fields)

        assert self._pod_spec(
            combined)['affinity'] == pod_fields['spec']['affinity']

    def test_combine_leaves_its_inputs_untouched(self):
        cluster_yaml = self._cluster_yaml(
            {'containers': [{
                'name': 'ray-node'
            }]})
        pod_fields = _pod_fields('skypilot.co/accelerator', ['H100'])
        expected_pod_fields = copy.deepcopy(pod_fields)

        combined = utils.combine_pod_fields(cluster_yaml, pod_fields)
        self._pod_spec(combined)['affinity']['nodeAffinity'].clear()

        assert 'affinity' not in self._pod_spec(cluster_yaml)
        assert pod_fields == expected_pod_fields

    def test_spot_pins_and_tolerates(self):
        """A spot request gives the pod the spot node selector and the
        toleration for the taint those nodes carry."""
        pod_fields = _pod_fields(spot_label_key='cloud.google.com/gke-spot',
                                 spot_label_value='true')
        assert pod_fields == {
            'spec': {
                'nodeSelector': {
                    'cloud.google.com/gke-spot': 'true'
                },
                'tolerations': [{
                    'key': 'cloud.google.com/gke-spot',
                    'operator': 'Equal',
                    'value': 'true',
                    'effect': 'NoSchedule',
                }],
            }
        }

    def test_every_field_together(self):
        pod_fields = _pod_fields(
            acc_label_key='cloud.google.com/gke-tpu-accelerator',
            acc_label_values=['tpu-v5-lite-podslice'],
            topology_label_key='cloud.google.com/gke-tpu-topology',
            topology_label_value='2x4',
            spot_label_key='cloud.google.com/gke-spot',
            spot_label_value='true',
            enable_flex_start=True)
        assert pod_fields['spec'] == {
            'nodeSelector': {
                'cloud.google.com/gke-tpu-topology': '2x4',
                'cloud.google.com/gke-spot': 'true',
                'cloud.google.com/gke-flex-start': 'true',
            },
            'affinity': {
                'nodeAffinity': utils.get_node_affinity(
                    'cloud.google.com/gke-tpu-accelerator',
                    ['tpu-v5-lite-podslice'], None)
            },
            'tolerations': [
                utils.get_spot_toleration('cloud.google.com/gke-spot', 'true')
            ],
        }

    def test_combine_appends_the_user_tolerations_after(self):
        """The spot toleration is in place before the user's pod_config is
        merged, so merge_k8s_configs appends the user's tolerations to it."""
        from sky.utils import config_utils

        cluster_yaml = self._cluster_yaml(
            {'containers': [{
                'name': 'ray-node'
            }]})
        pod_fields = _pod_fields(spot_label_key='cloud.google.com/gke-spot',
                                 spot_label_value='true')
        combined = utils.combine_pod_fields(cluster_yaml, pod_fields)
        user_toleration = {'key': 'dedicated', 'operator': 'Exists'}
        config_utils.merge_k8s_configs(self._pod_spec(combined),
                                       {'tolerations': [user_toleration]})

        assert self._pod_spec(combined)['tolerations'] == [
            utils.get_spot_toleration('cloud.google.com/gke-spot', 'true'),
            user_toleration,
        ]


def _make_pod_with_spec(*,
                        container_name='c',
                        memory_limit=None,
                        container_statuses=None,
                        phase='Failed'):
    """A pod whose spec declares `container_name`, optionally with a limit."""
    limits = {'memory': memory_limit} if memory_limit is not None else None
    container = kubernetes.client.V1Container(
        name=container_name,
        resources=kubernetes.client.V1ResourceRequirements(
            requests={'memory': '2Gi'}, limits=limits))
    return kubernetes.client.V1Pod(
        spec=kubernetes.client.V1PodSpec(containers=[container]),
        status=kubernetes.client.V1PodStatus(
            phase=phase, container_statuses=container_statuses))


def test_is_unbounded_oom_only_when_limit_absent():
    unbounded = _make_pod_with_spec()
    bounded = _make_pod_with_spec(memory_limit='4Gi')
    assert utils.is_unbounded_oom('OOMKilled', unbounded, 'c')
    # A container that OOMed against its own limit is not a node-level OOM.
    assert not utils.is_unbounded_oom('OOMKilled', bounded, 'c')
    # Only OOM kills are classified.
    assert not utils.is_unbounded_oom('Error', unbounded, 'c')


def test_is_unbounded_oom_false_when_container_not_in_spec():
    # We cannot confirm the container was unbounded, so we must not claim it
    # was: a confidently wrong node-level hint is worse than the generic one.
    pod = _make_pod_with_spec(container_name='other')
    assert not utils.is_unbounded_oom('OOMKilled', pod, 'c')
    assert utils.annotate_oom_reason('OOMKilled', pod, 'c') == 'OOMKilled'


def test_annotate_oom_reason_tags_only_unbounded():
    assert utils.annotate_oom_reason(
        'OOMKilled', _make_pod_with_spec(),
        'c') == f'OOMKilled ({utils.NO_MEMORY_LIMIT_MARKER})'
    assert utils.annotate_oom_reason('OOMKilled',
                                     _make_pod_with_spec(memory_limit='4Gi'),
                                     'c') == 'OOMKilled'
    assert utils.annotate_oom_reason('Evicted', _make_pod_with_spec(),
                                     'c') == 'Evicted'


def test_get_condensed_pod_reason_marks_unbounded_oom():
    pod = _make_pod_with_spec(container_statuses=[
        _make_container_status(terminated_reason='OOMKilled',
                               terminated_exit_code=137)
    ])
    assert utils.get_condensed_pod_reason(pod) == (
        f'OOMKilled (exit code 137, {utils.NO_MEMORY_LIMIT_MARKER})')


def test_get_condensed_pod_reason_bounded_oom_unchanged():
    # With a limit set the message must stay exactly as it was.
    pod = _make_pod_with_spec(memory_limit='4Gi',
                              container_statuses=[
                                  _make_container_status(
                                      terminated_reason='OOMKilled',
                                      terminated_exit_code=137)
                              ])
    assert utils.get_condensed_pod_reason(pod) == 'OOMKilled (exit code 137)'


def test_unbounded_oom_hint_recommends_set_pod_resource_limits():
    hint = utils.match_kubernetes_failure_hint(
        f'OOMKilled (exit code 137, {utils.NO_MEMORY_LIMIT_MARKER})')
    assert hint is not None
    assert 'set_pod_resource_limits' in hint
    # The hint must link the docs section, not just name the config.
    assert utils.SET_POD_RESOURCE_LIMITS_DOC_URL in hint
    assert '#kubernetes-set-pod-resource-limits' in (
        utils.SET_POD_RESOURCE_LIMITS_DOC_URL)


def test_unbounded_oom_hint_precedes_plain_oomkilled():
    # The unbounded reason contains 'OOMKilled' too, so ordering decides which
    # hint wins; the node-level one is the specific (and correct) advice.
    unbounded = utils.match_kubernetes_failure_hint(
        f'OOMKilled (exit code 137, {utils.NO_MEMORY_LIMIT_MARKER})')
    bounded = utils.match_kubernetes_failure_hint('OOMKilled (exit code 137)')
    assert unbounded != bounded
    assert 'no memory limit' in unbounded
    assert bounded.startswith('The container ran out of memory.')


# ---------------------------------------------------------------------------
# Control vs. execution context
# ---------------------------------------------------------------------------
# The two are the same string for every cluster today. What these tests pin is
# the shape that keeps it that way -- the fallback, and the in-cluster
# handling -- so that the day a provisioner records a real placement, the
# blast radius is one accessor and everything here still holds.

_EXECUTION_KEY = k8s_constants.PROVIDER_EXECUTION_CONTEXT_KEY


def test_control_and_execution_context_agree_by_default():
    provider_config = {'context': 'ctx-a'}
    assert utils.get_control_context_from_config(provider_config) == 'ctx-a'
    assert utils.get_execution_context_from_config(provider_config) == 'ctx-a'


def test_execution_context_falls_back_to_control_context():
    """Every cluster provisioned before the key existed must still resolve."""
    provider_config = {'context': 'ctx-a'}
    assert _EXECUTION_KEY not in provider_config
    assert utils.get_execution_context_from_config(provider_config) == 'ctx-a'


def test_recorded_execution_context_wins():
    """The one behaviour that matters once placements can differ: the
    execution reader follows the recorded placement, and the control reader
    keeps addressing the cluster the objects were submitted to."""
    provider_config = {'context': 'ctx-manager', _EXECUTION_KEY: 'ctx-worker'}
    assert utils.get_execution_context_from_config(
        provider_config) == 'ctx-worker'
    assert utils.get_control_context_from_config(
        provider_config) == 'ctx-manager'


def test_in_cluster_execution_context_resolves_to_none():
    """A recorded in-cluster context has to be mapped to None just as
    `provider.context` is -- it is not a kubeconfig entry, and passing it to
    the client would defeat in-cluster auth."""
    provider_config = {
        'context': 'ctx-a',
        _EXECUTION_KEY: kubernetes_adaptor.in_cluster_context_name(),
    }
    assert utils.get_execution_context_from_config(provider_config) is None


def test_in_cluster_control_context_resolves_to_none():
    provider_config = {'context': kubernetes_adaptor.in_cluster_context_name()}
    assert utils.get_control_context_from_config(provider_config) is None
    # ... and the fallback inherits that, rather than the raw name.
    assert utils.get_execution_context_from_config(provider_config) is None


def test_set_execution_context_records_alongside_the_control_context():
    provider_config = {'context': 'ctx-a'}
    utils.set_execution_context_in_config(provider_config, 'ctx-worker')
    assert provider_config[_EXECUTION_KEY] == 'ctx-worker'
    # `provider.context` is untouched: teardown, status and resource cleanup
    # all read it and must keep pointing at the submitting cluster.
    assert provider_config['context'] == 'ctx-a'


def test_set_execution_context_ignores_none():
    """Nothing to record for a cluster with no context: leaving the key out
    keeps the fallback in charge rather than pinning a null placement."""
    provider_config = {'context': 'ctx-a'}
    utils.set_execution_context_in_config(provider_config, None)
    assert _EXECUTION_KEY not in provider_config
    assert utils.get_execution_context_from_config(provider_config) == 'ctx-a'


def _namespace_with_uid(uid):
    namespace = mock.MagicMock()
    namespace.metadata.uid = uid
    return namespace


def test_get_cluster_uid_caches_reads(monkeypatch):
    monkeypatch.setattr(utils, '_cluster_uid_cache', {})
    core = mock.MagicMock()
    core.read_namespace.return_value = _namespace_with_uid('uid-a')
    with patch('sky.provision.kubernetes.utils.kubernetes.core_api',
               return_value=core) as mock_core_api:
        assert utils.get_cluster_uid('ctx-a') == 'uid-a'
        assert utils.get_cluster_uid('ctx-a') == 'uid-a'
        assert core.read_namespace.call_count == 1
        mock_core_api.assert_called_once_with('ctx-a')
        core.read_namespace.assert_called_with('kube-system',
                                               _request_timeout=mock.ANY)

        # An uncached read refreshes the cache for later reads.
        core.read_namespace.return_value = _namespace_with_uid('uid-b')
        assert utils.get_cluster_uid('ctx-a', use_cache=False) == 'uid-b'
        assert utils.get_cluster_uid('ctx-a') == 'uid-b'
        assert core.read_namespace.call_count == 2


def test_get_cluster_uid_failure_is_none_and_retried(monkeypatch):
    monkeypatch.setattr(utils, '_cluster_uid_cache', {})
    core = mock.MagicMock()
    core.read_namespace.side_effect = kubernetes.client.rest.ApiException(
        status=403)
    with patch('sky.provision.kubernetes.utils.kubernetes.core_api',
               return_value=core):
        assert utils.get_cluster_uid('ctx-a') is None
        # Failures are cached for a shorter time than successful reads.
        expiry = utils._cluster_uid_cache['ctx-a'][2]  # pylint: disable=protected-access
        with patch('sky.provision.kubernetes.utils.time.monotonic',
                   return_value=expiry + 1):
            core.read_namespace.side_effect = None
            core.read_namespace.return_value = _namespace_with_uid('uid-a')
            assert utils.get_cluster_uid('ctx-a') == 'uid-a'


def test_get_cluster_uid_in_cluster_never_falls_back_to_kubeconfig(monkeypatch):
    """None would fall back to the kubeconfig current-context."""
    monkeypatch.setattr(utils, '_cluster_uid_cache', {})
    core = mock.MagicMock()
    core.read_namespace.return_value = _namespace_with_uid('uid-a')
    in_cluster = kubernetes_adaptor.in_cluster_context_name()
    with patch('sky.provision.kubernetes.utils.kubernetes.core_api',
               return_value=core) as mock_core_api:
        assert utils.get_cluster_uid(in_cluster) == 'uid-a'
        mock_core_api.assert_called_once_with(in_cluster)


def test_get_cluster_uid_rereads_after_kubeconfig_changes(
        monkeypatch, tmp_path):
    """A rewritten kubeconfig may point the context at another cluster."""
    monkeypatch.setattr(utils, '_cluster_uid_cache', {})
    kubeconfig = tmp_path / 'config'
    kubeconfig.write_text('a')
    monkeypatch.setenv('KUBECONFIG', str(kubeconfig))
    core = mock.MagicMock()
    core.read_namespace.return_value = _namespace_with_uid('uid-a')
    with patch('sky.provision.kubernetes.utils.kubernetes.core_api',
               return_value=core):
        assert utils.get_cluster_uid('ctx-a') == 'uid-a'
        assert utils.get_cluster_uid('ctx-a') == 'uid-a'
        assert core.read_namespace.call_count == 1

        core.read_namespace.return_value = _namespace_with_uid('uid-b')
        replacement = tmp_path / 'config.new'
        replacement.write_text('bb')
        os.replace(replacement, kubeconfig)
        assert utils.get_cluster_uid('ctx-a') == 'uid-b'
        assert core.read_namespace.call_count == 2


# ---------------------------------------------------------------------------
# GHSA-4p22: a task-supplied kubernetes.pod_config override must not be able
# to turn a task pod into a privileged / host-escape pod. The API server
# merges the untrusted override into the pod it creates with its own
# credentials, so dangerous fields have to be rejected at the chokepoint
# (resolve_effective_pod_config) BEFORE the merge — and only on the
# task-supplied override, never on the trusted server-global pod_config
# (SkyPilot itself legitimately emits privileged / hostPath for its own
# FUSE daemonset and volumes feature).
# ---------------------------------------------------------------------------


def _attack_override(spec_extra: dict) -> dict:
    """A cluster_config_overrides carrying a hostile pod_config fragment."""
    return {'kubernetes': {'pod_config': {'spec': spec_extra}}}


@pytest.mark.parametrize(
    'spec_extra,expect_field',
    [
        # nodeName: pin the pod onto an arbitrary node, bypassing the scheduler.
        ({
            'nodeName': 'victim-control-plane'
        }, 'nodeName'),
        # host namespaces: share the host's process/network/IPC namespace.
        ({
            'hostPID': True
        }, 'hostPID'),
        ({
            'hostNetwork': True
        }, 'hostNetwork'),
        ({
            'hostIPC': True
        }, 'hostIPC'),
        # hostPath: mount the node's filesystem (e.g. path: '/') into the pod.
        ({
            'volumes': [{
                'name': 'host',
                'hostPath': {
                    'path': '/'
                }
            }]
        }, 'hostPath'),
        # privileged container: disables most container security mechanisms.
        ({
            'containers': [{
                'name': 'ray',
                'securityContext': {
                    'privileged': True
                }
            }]
        }, 'privileged'),
        # allowPrivilegeEscalation on an init container.
        ({
            'initContainers': [{
                'name': 'init',
                'securityContext': {
                    'allowPrivilegeEscalation': True
                }
            }]
        }, 'allowPrivilegeEscalation'),
        # capabilities.add on the main container.
        ({
            'containers': [{
                'name': 'ray',
                'securityContext': {
                    'capabilities': {
                        'add': ['SYS_ADMIN']
                    }
                }
            }]
        }, 'capabilities'),
        # runAsUser: 0 on the container securityContext.
        ({
            'containers': [{
                'name': 'ray',
                'securityContext': {
                    'runAsUser': 0
                }
            }]
        }, 'runAsUser'),
        # runAsUser: 0 on the pod-level securityContext.
        ({
            'securityContext': {
                'runAsUser': 0
            }
        }, 'runAsUser'),
        # --- Sink B via pod_config: borrow a ServiceAccount identity. ---
        # serviceAccountName attaches an arbitrary account (e.g. the API
        # server's own skypilot-api-sa) to the pod.
        ({
            'serviceAccountName': 'skypilot-api-sa'
        }, 'serviceAccountName'),
        # serviceAccount is the deprecated alias of serviceAccountName.
        ({
            'serviceAccount': 'skypilot-api-sa'
        }, 'serviceAccount'),
        # Re-mounting the token for whatever account the pod runs as.
        ({
            'automountServiceAccountToken': True
        }, 'automountServiceAccountToken'),
        # Projecting a serviceAccountToken into a volume.
        ({
            'volumes': [{
                'name': 'tok',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token'
                        }
                    }]
                }
            }]
        }, 'serviceAccountToken'),
    ])
def test_task_pod_config_rejects_privilege_escalation(spec_extra, expect_field):
    """A hostile task pod_config override must raise, not silently merge.

    Revert-check: on unfixed master these fields pass through
    resolve_effective_pod_config untouched (no raise), so every parametrized
    case fails. Once the reject-at-chokepoint fix lands, they all pass.
    """
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {}  # empty server-global config
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match=expect_field):
            utils.resolve_effective_pod_config(_attack_override(spec_extra))


def test_task_pod_config_allows_benign_override():
    """A benign per-task override (tolerations/resources) must still pass.

    Guards against the validator being over-broad and breaking the legitimate,
    documented pod_config feature.
    """
    benign = _attack_override({
        'tolerations': [{
            'key': 'nvidia.com/gpu',
            'operator': 'Exists'
        }],
        'containers': [{
            'name': 'ray',
            'resources': {
                'requests': {
                    'nvidia.com/gpu': '1'
                }
            }
        }],
    })
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {}
        merged = utils.resolve_effective_pod_config(benign)
        # The benign fields survive into the merged config unchanged.
        assert merged['spec']['tolerations'][0]['key'] == 'nvidia.com/gpu'
        assert merged['spec']['containers'][0]['resources']['requests'][
            'nvidia.com/gpu'] == '1'


def test_server_global_pod_config_with_dangerous_fields_is_allowed():
    """The trusted server-global pod_config is NOT subject to the check.

    SkyPilot admins legitimately set privileged / hostPath / nodeName in the
    server-global kubernetes.pod_config (FUSE daemonset, volumes feature,
    node pinning). The reject must apply only to the untrusted task override,
    so a global config carrying these fields with an EMPTY override passes.
    The server-only read returns the same config: nothing was layered on top.
    """
    dangerous = {
        'spec': {
            'nodeName': 'admin-pinned-node',
            'volumes': [{
                'name': 'host',
                'hostPath': {
                    'path': '/var/lib'
                }
            }],
            'containers': [{
                'name': 'ray',
                'securityContext': {
                    'privileged': True
                }
            }],
        }
    }
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get, \
         patch('sky.skypilot_config.get_server_region_config') as mock_server:
        mock_get.return_value = dangerous
        mock_server.return_value = dangerous
        # Empty task override → nothing untrusted to reject.
        merged = utils.resolve_effective_pod_config({})
        assert merged['spec']['nodeName'] == 'admin-pinned-node'
        assert merged['spec']['containers'][0]['securityContext'][
            'privileged'] is True


def test_task_pod_config_allows_baseline_capabilities():
    """IPC_LOCK (RDMA/InfiniBand, see examples/nebius_infiniband) and the
    PSS-baseline capabilities must still be addable per task."""
    benign = _attack_override({
        'containers': [{
            'name': 'ray',
            'securityContext': {
                'capabilities': {
                    'add': ['IPC_LOCK', 'AUDIT_WRITE']
                }
            }
        }],
    })
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {}
        merged = utils.resolve_effective_pod_config(benign)
        assert merged['spec']['containers'][0]['securityContext'][
            'capabilities']['add'] == ['IPC_LOCK', 'AUDIT_WRITE']


def test_task_pod_config_rejects_dangerous_capability():
    """A node-reaching capability (e.g. NET_ADMIN) is still rejected."""
    attack = _attack_override({
        'containers': [{
            'name': 'ray',
            'securityContext': {
                'capabilities': {
                    'add': ['IPC_LOCK', 'NET_ADMIN']
                }
            }
        }],
    })
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get:
        mock_get.return_value = {}
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='NET_ADMIN'):
            utils.resolve_effective_pod_config(attack)


# ---------------------------------------------------------------------------
# GHSA-4p22, client-config vector: kubernetes.pod_config is not among the
# skipped client override keys, so on the API server the requester's client
# config is merged into the "server-global" pod_config the launch reads.
# The fix diffs the effective pod_config against the server's own
# (get_server_region_config) and rejects escalation fields the requester
# introduced or changed.
# ---------------------------------------------------------------------------


def test_client_config_pod_config_escalation_is_rejected():
    """An attack payload in the requester's client config must raise.

    Revert-check: on the previous commit the same payload in the client
    config (override_skypilot_config) merged as-is -- both Sink A and Sink B
    reopened through this vector.
    """
    attack = {
        'spec': {
            'hostPID': True,
            'serviceAccountName': 'skypilot-api-sa',
        }
    }
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get, \
         patch('sky.skypilot_config.get_server_region_config') as mock_server:
        mock_get.return_value = attack
        mock_server.return_value = {}
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='hostPID'):
            utils.resolve_effective_pod_config({})


def test_client_config_cannot_swap_server_pinned_fields():
    """The requester may not change a value the server's config pinned:
    the violation strings are value-qualified, so a swap still differs."""
    effective = {
        'spec': {
            'serviceAccountName': 'attacker-sa',
            'nodeName': 'victim-control-plane'
        }
    }
    server = {
        'spec': {
            'serviceAccountName': 'admin-pinned-sa',
            'nodeName': 'admin-pinned-node'
        }
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountName'):
        utils.check_client_pod_config_no_escalation(effective, server)
    with pytest.raises(exceptions.InvalidSkyPilotConfigError, match='nodeName'):
        utils.check_client_pod_config_no_escalation(effective, server)


def test_client_config_cannot_swap_hostpath_volume():
    """A requester may not redefine an admin's hostPath volume name with a
    different path: volumes patch-merge by name, and the violation string
    carries the whole hostPath dict, so path '/' under the admin's volume
    name still differs (GHSA-4p22 review round 2)."""
    effective = {
        'spec': {
            'volumes': [{
                'name': 'scratch',
                'hostPath': {
                    'path': '/'
                }
            }]
        }
    }
    server = {
        'spec': {
            'volumes': [{
                'name': 'scratch',
                'hostPath': {
                    'path': '/mnt/nvme'
                }
            }]
        }
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError, match='hostPath'):
        utils.check_client_pod_config_no_escalation(effective, server)


def test_client_config_cannot_swap_projected_token_volume():
    """Same shape for a projected serviceAccountToken volume: redefining an
    admin's volume name with a different projection must be refused."""
    effective = {
        'spec': {
            'volumes': [{
                'name': 'tok',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token',
                            'audience': 'attacker'
                        }
                    }]
                }
            }]
        }
    }
    server = {
        'spec': {
            'volumes': [{
                'name': 'tok',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token',
                            'audience': 'vault'
                        }
                    }]
                }
            }]
        }
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountToken'):
        utils.check_client_pod_config_no_escalation(effective, server)


def test_client_config_matching_server_fields_is_allowed():
    """A field the server's own config already sets, with the same value,
    is not an escalation by the requester."""
    same = {'spec': {'serviceAccountName': 'admin-pinned-sa', 'hostPID': True}}
    # Must not raise.
    utils.check_client_pod_config_no_escalation(same, same)


def test_check_request_pod_config_no_escalation_reads_both_layers():
    """The submit-time helper resolves the effective and server-only
    pod_config and enforces the same diff."""
    attack = {'spec': {'hostNetwork': True}}
    with patch('sky.skypilot_config.get_effective_region_config') as mock_get, \
         patch('sky.skypilot_config.get_server_region_config') as mock_server:
        mock_get.return_value = attack
        mock_server.return_value = {}
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='hostNetwork'):
            utils.check_request_pod_config_no_escalation('ctx')


# ---------------------------------------------------------------------------
# kubernetes.allow_task_escalations: the admin's opt-in that permits specific
# escalation shapes in task-supplied pod_config. Server-config only (a task
# override or client config can never widen it); every shape defaults to
# off; every field outside the named shapes stays rejected.
# ---------------------------------------------------------------------------


@pytest.fixture
def allowlist_server_config(tmp_path, monkeypatch):
    """Loads `config` as the process's own (server-side) config for a test.

    Same pattern as test_remote_identity_none's server_config: the file
    becomes the real loaded config, so get_server_region_config (which falls
    back to the loaded config off-request) sees it.
    """

    def load(config):
        path = tmp_path / 'config.yaml'
        path.write_text(yaml.safe_dump(config))
        monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                           raising=False)
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', str(path))
        monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                            str(tmp_path / 'nonexistent.yaml'))
        monkeypatch.setattr(skypilot_config, '_global_config_context',
                            skypilot_config.ConfigContext())
        skypilot_config.reload_config()

    yield load
    monkeypatch.undo()
    skypilot_config.reload_config()


_ALL_SHAPES_SPEC = {
    'containers': [{
        'name': 'ray',
        'securityContext': {
            'runAsUser': 0,
            'privileged': True,
            'capabilities': {
                'add': ['SYS_PTRACE', 'SYS_ADMIN', 'IPC_LOCK']
            },
        },
    }],
    'volumes': [
        {
            'name': 'nccl-topo',
            'hostPath': {
                'path': '/etc/nccl/topo.xml'
            }
        },
        {
            'name': 's3x',
            'hostPath': {
                'path': '/mnt/data'
            }
        },
        {
            'name': 'wif',
            'projected': {
                'sources': [{
                    'serviceAccountToken': {
                        'path': 'token',
                        'audience': 'iam.googleapis.com/pool/provider',
                    }
                }]
            }
        },
    ],
}

_FULL_ALLOWLIST = utils.TaskEscalationAllowlist(
    run_as_user_zero=True,
    privileged=True,
    host_path_prefixes=('/etc/nccl',),
    writable_host_path_prefixes=('/mnt/data',),
    capabilities=frozenset({'SYS_PTRACE', 'SYS_ADMIN'}),
    service_account_token_audiences=('iam.googleapis.com/pool/provider',))


def test_allowlist_parsing():
    """from_config: defaults, normalization, and invalid values."""
    assert utils.TaskEscalationAllowlist.from_config(None) == (
        utils.TaskEscalationAllowlist())
    assert utils.TaskEscalationAllowlist.from_config(
        {}) == (utils.TaskEscalationAllowlist())
    parsed = utils.TaskEscalationAllowlist.from_config({
        'run_as_user_zero': True,
        'capabilities': ['sys_ptrace'],
        'host_path_prefixes': ['/etc/nccl'],
    })
    assert parsed.run_as_user_zero is True
    assert parsed.capabilities == frozenset({'SYS_PTRACE'})
    with pytest.raises(ValueError, match='Invalid'):
        utils.TaskEscalationAllowlist.from_config('bogus')


def test_allowlist_parsing_drops_empty_strings():
    """Empty/blank entries are dropped, not honored: an empty audience would
    match a projection whose audience Kubernetes defaults to the API
    server's, and an empty prefix matches nothing anyway."""
    parsed = utils.TaskEscalationAllowlist.from_config({
        'service_account_token_audiences': ['', '  ', 'iam.example'],
        'host_path_prefixes': ['', '/etc/nccl'],
        'capabilities': ['', 'SYS_PTRACE'],
    })
    assert parsed.service_account_token_audiences == ('iam.example',)
    assert parsed.host_path_prefixes == ('/etc/nccl',)
    assert parsed.capabilities == frozenset({'SYS_PTRACE'})
    # An audience-less projection stays rejected even with junk in the list.
    no_audience = {
        'spec': {
            'volumes': [{
                'name': 'w',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token'
                        }
                    }]
                }
            }]
        }
    }
    assert utils.task_pod_config_escalation_violations(no_audience, parsed)


def test_allowlist_permits_the_admin_named_shapes():
    """Every shape the admin names is exempt; the whole workload-shaped
    spec passes with the allowlist and is fully rejected without it."""
    pod_config = {'spec': _ALL_SHAPES_SPEC}
    assert utils.task_pod_config_escalation_violations(pod_config)
    assert utils.task_pod_config_escalation_violations(pod_config,
                                                       _FULL_ALLOWLIST) == []
    # The task-level check raises without the allowlist, passes with it.
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='allow_task_escalations'):
        utils.check_task_pod_config_no_escalation(pod_config)
    utils.check_task_pod_config_no_escalation(pod_config, _FULL_ALLOWLIST)


def test_allowlist_host_path_prefixes_match_on_boundaries():
    """Prefix matching covers children of the prefix, not sibling paths."""
    allowlist = utils.TaskEscalationAllowlist(host_path_prefixes=('/etc/nccl',))
    assert utils.task_pod_config_escalation_violations(
        {
            'spec': {
                'volumes': [{
                    'name': 'v',
                    'hostPath': {
                        'path': '/etc/nccl/topo.xml'
                    }
                }]
            }
        }, allowlist) == []
    assert utils.task_pod_config_escalation_violations(
        {
            'spec': {
                'volumes': [{
                    'name': 'v',
                    'hostPath': {
                        'path': '/etc/nccl'
                    }
                }]
            }
        }, allowlist) == []
    for path in ('/etc/nccl2', '/', 'etc/nccl/relative', '/etc', '/etc/nccl/..',
                 '/etc/nccl/../../etc'):
        assert utils.task_pod_config_escalation_violations(
            {'spec': {
                'volumes': [{
                    'name': 'v',
                    'hostPath': {
                        'path': path
                    }
                }]
            }}, allowlist), path


def test_allowlist_capabilities_are_case_insensitive():
    allowlist = utils.TaskEscalationAllowlist(
        capabilities=frozenset({'SYS_PTRACE'}))
    assert utils.task_pod_config_escalation_violations(
        {
            'spec': {
                'containers': [{
                    'name': 'c',
                    'securityContext': {
                        'capabilities': {
                            'add': ['sys_ptrace']
                        }
                    }
                }]
            }
        }, allowlist) == []
    assert utils.task_pod_config_escalation_violations(
        {
            'spec': {
                'containers': [{
                    'name': 'c',
                    'securityContext': {
                        'capabilities': {
                            'add': ['NET_ADMIN']
                        }
                    }
                }]
            }
        }, allowlist)


def test_allowlist_projected_tokens_need_an_approved_audience():
    """An audience-scoped projected token for an admin-approved audience is
    exempt; one without an audience (targets the Kubernetes API) or with an
    unapproved audience stays rejected."""
    allowlist = utils.TaskEscalationAllowlist(
        service_account_token_audiences=('iam.googleapis.com/pool/provider',))
    approved = {
        'spec': {
            'volumes': [{
                'name': 'w',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token',
                            'audience': 'iam.googleapis.com/pool/provider',
                        }
                    }]
                }
            }]
        }
    }
    assert utils.task_pod_config_escalation_violations(approved,
                                                       allowlist) == []
    no_audience = {
        'spec': {
            'volumes': [{
                'name': 'w',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token'
                        }
                    }]
                }
            }]
        }
    }
    assert utils.task_pod_config_escalation_violations(no_audience, allowlist)
    other_audience = {
        'spec': {
            'volumes': [{
                'name': 'w',
                'projected': {
                    'sources': [{
                        'serviceAccountToken': {
                            'path': 'token',
                            'audience': 'kubernetes.default.svc',
                        }
                    }]
                }
            }]
        }
    }
    assert utils.task_pod_config_escalation_violations(other_audience,
                                                       allowlist)


def test_allowlist_does_not_open_any_other_field():
    """Fail-closed: with every allowlist shape on, the fields outside them
    stay rejected."""
    for spec in ({
            'nodeName': 'control-plane',
    }, {
            'hostPID': True,
    }, {
            'hostNetwork': True,
    }, {
            'serviceAccountName': 'skypilot-api-sa',
    }, {
            'automountServiceAccountToken': True,
    }, {
            'containers': [{
                'name': 'c',
                'securityContext': {
                    'capabilities': {
                        'add': ['NET_ADMIN']
                    }
                }
            }],
    }):
        assert utils.task_pod_config_escalation_violations(
            {'spec': spec}, _FULL_ALLOWLIST), spec


def test_allowlist_applies_to_the_client_config_layer():
    """The client-config diff uses the same allowlist: a requester-layered
    runAsUser: 0 passes when the admin opted in, is refused without it."""
    effective = {
        'spec': {
            'containers': [{
                'name': 'c',
                'securityContext': {
                    'runAsUser': 0
                }
            }]
        }
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='runAsUser'):
        utils.check_client_pod_config_no_escalation(effective, {})
    utils.check_client_pod_config_no_escalation(
        effective, {}, utils.TaskEscalationAllowlist(run_as_user_zero=True))


def test_task_escalation_allowlist_reads_server_config_only(
        allowlist_server_config):
    """get_task_escalation_allowlist reads the API server's own config, and
    a client config that carries the key cannot widen it (the key is
    client-stripped). Per-context values resolve through the real reader."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'context_configs': {
                'ctx-a': {
                    'allow_task_escalations': {
                        'run_as_user_zero': True
                    }
                },
            },
        },
    })
    allowlist = utils.get_task_escalation_allowlist('kubernetes', 'ctx-a')
    assert allowlist.run_as_user_zero is True
    assert allowlist.privileged is False
    client = {
        'kubernetes': {
            'allow_task_escalations': {
                'privileged': True
            },
        },
    }
    with skypilot_config.override_skypilot_config(client, from_loopback=False):
        # The client's key never reaches the server-only read.
        allowlist = utils.get_task_escalation_allowlist('kubernetes', 'ctx-a')
        assert allowlist.privileged is False
    # Another context: no allowlist configured there.
    assert utils.get_task_escalation_allowlist(
        'kubernetes', 'ctx-b') == utils.TaskEscalationAllowlist()
    # SSH node pools keep the default.
    assert utils.get_task_escalation_allowlist(
        'ssh', None) == utils.TaskEscalationAllowlist()


def test_allowlist_read_only_prefix_requires_read_only_mounts():
    """A volume under a read-only prefix must be mounted readOnly: a
    read-write mount would let a task plant a symlink under the prefix for
    the next task. writable_host_path_prefixes opts specific prefixes into
    read-write mounts."""
    read_only = utils.TaskEscalationAllowlist(host_path_prefixes=('/etc/nccl',))
    volume = {'name': 'nccl', 'hostPath': {'path': '/etc/nccl/topo.xml'}}
    # A mount that explicitly sets readOnly: false is refused at the layer.
    # One that merely OMITS readOnly is not decided here: the rendered
    # template may supply readOnly: true (merge_k8s_configs preserves
    # fields a patch omits), so the rendered check in
    # combine_pod_config_fields decides it — see the rendered tests below.
    read_write_mount = {
        'spec': {
            'volumes': [volume],
            'containers': [{
                'name': 'c',
                'volumeMounts': [{
                    'name': 'nccl',
                    'mountPath': '/nccl',
                    'readOnly': False
                }]
            }],
        }
    }
    assert utils.task_pod_config_escalation_violations(read_write_mount,
                                                       read_only)
    read_only_mount = {
        'spec': {
            'volumes': [volume],
            'containers': [{
                'name': 'c',
                'volumeMounts': [{
                    'name': 'nccl',
                    'mountPath': '/nccl',
                    'readOnly': True
                }]
            }],
        }
    }
    assert utils.task_pod_config_escalation_violations(read_only_mount,
                                                       read_only) == []
    # An unmounted volume exposes nothing.
    assert utils.task_pod_config_escalation_violations(
        {'spec': {
            'volumes': [volume]
        }}, read_only) == []
    writable = utils.TaskEscalationAllowlist(
        host_path_prefixes=('/etc/nccl',),
        writable_host_path_prefixes=('/etc/nccl',))
    assert utils.task_pod_config_escalation_violations(read_write_mount,
                                                       writable) == []


def test_allowlist_privileged_covers_allow_privilege_escalation():
    """Kubernetes treats allowPrivilegeEscalation as always true for a
    privileged container, so the privileged opt-in covers it; specs that set
    the two together are not half-refused."""
    allowlist = utils.TaskEscalationAllowlist(privileged=True)
    spec = {
        'spec': {
            'containers': [{
                'name': 'c',
                'securityContext': {
                    'privileged': True,
                    'allowPrivilegeEscalation': True
                }
            }],
        }
    }
    assert utils.task_pod_config_escalation_violations(spec, allowlist) == []
    # Without the opt-in both are still reported.
    both = utils.task_pod_config_escalation_violations(spec)
    assert any('privileged' in v for v in both)
    assert any('allowPrivilegeEscalation' in v for v in both)


def test_resolve_effective_pod_config_with_allowlist(allowlist_server_config):
    """End to end: with the admin's allowlist in the server config, a task
    override using the allowed shapes launches instead of refusing."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'context_configs': {
                'ctx-a': {
                    'allow_task_escalations': {
                        'run_as_user_zero': True,
                        'capabilities': ['SYS_PTRACE'],
                    },
                },
            },
        },
    })
    task = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'containers': [{
                        'name': 'c',
                        'securityContext': {
                            'runAsUser': 0,
                            'capabilities': {
                                'add': ['SYS_PTRACE']
                            },
                        },
                    }],
                },
            },
        },
    }
    merged = utils.resolve_effective_pod_config(task, context='ctx-a')
    assert merged['spec']['containers'][0]['securityContext']['runAsUser'] == 0
    # A field outside the allowlist still refuses.
    bad = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'volumes': [{
                        'name': 'v',
                        'hostPath': {
                            'path': '/'
                        }
                    }],
                },
            },
        },
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError, match='hostPath'):
        utils.resolve_effective_pod_config(bad, context='ctx-a')


# ---------------------------------------------------------------------------
# serviceAccountName restating the server-assigned account: the pod template
# already renders serviceAccountName from the context's remote_identity, so
# a task (or client-config) pod_config naming exactly that account changes
# nothing and is accepted; every other value stays refused. The value the
# check compares against is resolved from the server's own config only --
# the same source get_task_escalation_allowlist reads -- so no task or
# client layer can make its own account name "match".
# ---------------------------------------------------------------------------


def _sa_task(service_account: str, key: str = 'serviceAccountName') -> dict:
    """A cluster_config_overrides restating `service_account` in pod_config."""
    return {'kubernetes': {'pod_config': {'spec': {key: service_account}}}}


@pytest.mark.parametrize(
    'kubernetes_config,context,expected',
    [
        # A fixed account, at the cloud level and per-context.
        ({
            'remote_identity': 'skypilot-agent'
        }, 'ctx-a', 'skypilot-agent'),
        ({
            'remote_identity': 'skypilot-agent'
        }, None, 'skypilot-agent'),
        # Per-context overrides the cloud-level value for that context.
        ({
            'remote_identity': 'other-sa',
            'context_configs': {
                'ctx-a': {
                    'remote_identity': 'ctx-sa'
                }
            }
        }, 'ctx-a', 'ctx-sa'),
        # A context the per-context config does not cover: cloud level.
        ({
            'remote_identity': 'other-sa',
            'context_configs': {
                'ctx-b': {
                    'remote_identity': 'ctx-sa'
                }
            }
        }, 'ctx-a', 'other-sa'),
        # A dict remote_identity matches context patterns (fnmatch).
        ({
            'remote_identity': {
                'ctx-*': 'glob-sa'
            }
        }, 'ctx-a', 'glob-sa'),
        # No pattern matches: the launch itself resolves no identity.
        ({
            'remote_identity': {
                'zzz-*': 'glob-sa'
            }
        }, 'ctx-a', None),
        # Every non-NONE enum (and unset, the SERVICE_ACCOUNT default)
        # renders the default SkyPilot account for a task pod.
        ({
            'remote_identity': 'SERVICE_ACCOUNT'
        }, 'ctx-a', utils.DEFAULT_SERVICE_ACCOUNT_NAME),
        ({
            'remote_identity': 'LOCAL_CREDENTIALS'
        }, 'ctx-a', utils.DEFAULT_SERVICE_ACCOUNT_NAME),
        ({
            'remote_identity': 'NO_UPLOAD'
        }, 'ctx-a', utils.DEFAULT_SERVICE_ACCOUNT_NAME),
        ({}, 'ctx-a', utils.DEFAULT_SERVICE_ACCOUNT_NAME),
        # NONE means no API identity at all: nothing to match.
        ({
            'remote_identity': 'NONE'
        }, 'ctx-a', None),
    ])
def test_server_assigned_service_account_resolution(kubernetes_config, context,
                                                    expected,
                                                    allowlist_server_config):
    """Kubernetes.server_assigned_service_account mirrors what the pod
    template renders for a task pod, from the server's config only."""
    allowlist_server_config({'kubernetes': kubernetes_config})
    assert (kubernetes_cloud.Kubernetes.server_assigned_service_account(context)
            == expected)


def test_task_pod_config_sa_matching_remote_identity_is_allowed(
        allowlist_server_config):
    """A task restating the exact account the context's remote_identity
    renders -- the deployment shape where task YAMLs repeat the
    server-assigned serviceAccountName -- passes the chokepoint; a different
    account name is still refused."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'skypilot-agent',
            'context_configs': {
                'ctx-b': {
                    'remote_identity': 'ctx-b-sa'
                },
            },
        },
    })
    # Global remote_identity, matching restatement.
    merged = utils.resolve_effective_pod_config(_sa_task('skypilot-agent'),
                                                context='ctx-a')
    # A restatement is a no-op: dropped, so the rendered account applies.
    assert 'serviceAccountName' not in merged.get('spec', {})
    # Per-context remote_identity, matching restatement.
    merged = utils.resolve_effective_pod_config(_sa_task('ctx-b-sa'),
                                                context='ctx-b')
    assert 'serviceAccountName' not in merged.get('spec', {})
    # The deprecated serviceAccount alias is treated the same way.
    merged = utils.resolve_effective_pod_config(_sa_task('skypilot-agent',
                                                         key='serviceAccount'),
                                                context='ctx-a')
    assert 'serviceAccount' not in merged.get('spec', {})
    # A different account name is refused on both keys, both contexts.
    for context in ('ctx-a', 'ctx-b'):
        for key in ('serviceAccountName', 'serviceAccount'):
            with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                               match=key):
                utils.resolve_effective_pod_config(_sa_task('attacker-sa',
                                                            key=key),
                                                   context=context)
    # The account another context renders does not transfer.
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountName'):
        utils.resolve_effective_pod_config(_sa_task('ctx-b-sa'),
                                           context='ctx-a')


def test_task_pod_config_sa_with_workspace_remote_identity(
        allowlist_server_config):
    """A workspace can set its own remote_identity, which is what pods
    launched from it get. A task in that workspace must not get through by
    restating the cloud-level account (assigned to other workspaces); only a
    name every server layer agrees on is exempt."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'global-sa',
        },
        'workspaces': {
            'team-a': {
                'kubernetes': {
                    'remote_identity': 'team-a-sa'
                }
            },
            'team-b': {
                'kubernetes': {
                    'remote_identity': 'global-sa'
                }
            },
        },
    })
    with skypilot_config.local_active_workspace_ctx('team-a'):
        assert kubernetes_cloud.Kubernetes.server_assigned_service_account(
            'ctx-a') is None
        for account in ('global-sa', 'team-a-sa'):
            with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                               match='serviceAccountName'):
                utils.resolve_effective_pod_config(_sa_task(account),
                                                   context='ctx-a')
    # A workspace that agrees with the cloud-level account keeps the
    # exemption, as does the default workspace.
    for workspace in ('team-b', 'default'):
        with skypilot_config.local_active_workspace_ctx(workspace):
            merged = utils.resolve_effective_pod_config(_sa_task('global-sa'),
                                                        context='ctx-a')
            assert 'serviceAccountName' not in merged.get('spec', {})


@pytest.mark.parametrize('remote_identity', [
    'SERVICE_ACCOUNT',
    'LOCAL_CREDENTIALS',
    'NO_UPLOAD',
])
def test_task_pod_config_sa_matching_default_sa_is_allowed(
        remote_identity, allowlist_server_config):
    """For an enum remote_identity the template renders SkyPilot's default
    account, so restating that name is allowed and any other is refused."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': remote_identity,
        },
    })
    merged = utils.resolve_effective_pod_config(_sa_task(
        utils.DEFAULT_SERVICE_ACCOUNT_NAME),
                                                context='ctx-a')
    assert 'serviceAccountName' not in merged.get('spec', {})
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountName'):
        utils.resolve_effective_pod_config(_sa_task('skypilot-agent'),
                                           context='ctx-a')


def test_task_pod_config_sa_with_remote_identity_none_stays_refused(
        allowlist_server_config):
    """`remote_identity: NONE` means no API identity at all: every identity
    key stays refused, including restating the default account name."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'NONE',
        },
    })
    for name in (utils.DEFAULT_SERVICE_ACCOUNT_NAME, 'skypilot-agent'):
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='serviceAccountName'):
            utils.resolve_effective_pod_config(_sa_task(name), context='ctx-a')


def test_task_cannot_set_remote_identity_to_make_sa_match(
        allowlist_server_config):
    """The compared value comes from the server's config only: a task that
    names a fixed account in its own remote_identity and then restates that
    name in pod_config is still refused (the launch-time
    _refuse_task_fixed_service_account refuses the remote_identity itself)."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
        },
    })
    task = {
        'kubernetes': {
            'remote_identity': 'attacker-sa',
            'pod_config': {
                'spec': {
                    'serviceAccountName': 'attacker-sa'
                },
            },
        },
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountName'):
        utils.resolve_effective_pod_config(task, context='ctx-a')


def test_client_config_cannot_set_remote_identity_to_make_sa_match(
        allowlist_server_config):
    """Same for the client-config layer: a requester's remote_identity (or
    pod_config) naming its own account cannot create a match."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
        },
    })
    client = {
        'kubernetes': {
            'remote_identity': 'attacker-sa',
            'pod_config': {
                'spec': {
                    'serviceAccountName': 'attacker-sa'
                },
            },
        },
    }
    with skypilot_config.override_skypilot_config(client, from_loopback=False):
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='serviceAccountName'):
            utils.resolve_effective_pod_config({}, context='ctx-a')
        # The submit-time client-config check refuses the same layer.
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='serviceAccountName'):
            utils.check_request_pod_config_no_escalation('ctx-a')


def test_client_config_sa_matching_remote_identity_is_allowed(
        allowlist_server_config):
    """A requester's client config restating the server-assigned account in
    its pod_config passes the client-config diff; a different name refuses."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'skypilot-agent',
        },
    })
    client = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'serviceAccountName': 'skypilot-agent'
                },
            },
        },
    }
    with skypilot_config.override_skypilot_config(client, from_loopback=False):
        # Must not raise, both through the launch-time chokepoint (where
        # the restatement is dropped as a no-op)...
        merged = utils.resolve_effective_pod_config({}, context='ctx-a')
        assert 'serviceAccountName' not in merged.get('spec', {})
        # ...and the submit-time client-config check.
        utils.check_request_pod_config_no_escalation('ctx-a')
    client['kubernetes']['pod_config']['spec']['serviceAccountName'] = (
        'attacker-sa')
    with skypilot_config.override_skypilot_config(client, from_loopback=False):
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='serviceAccountName'):
            utils.resolve_effective_pod_config({}, context='ctx-a')


@pytest.mark.parametrize('workspace_identity,allowed', [
    ('NO_UPLOAD', True),
    ('LOCAL_CREDENTIALS', True),
    ('SERVICE_ACCOUNT', True),
    ('NONE', False),
])
def test_sa_restatement_compares_rendered_accounts_across_workspace(
        allowlist_server_config, workspace_identity, allowed):
    """The server and workspace identities are compared as the accounts a
    task pod renders: every non-NONE mode renders the default account, so a
    workspace in another credential mode still accepts restating it."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
        },
        'workspaces': {
            'team-a': {
                'kubernetes': {
                    'remote_identity': workspace_identity
                }
            },
        },
    })
    with skypilot_config.local_active_workspace_ctx('team-a'):
        task = _sa_task(utils.DEFAULT_SERVICE_ACCOUNT_NAME)
        if allowed:
            merged = utils.resolve_effective_pod_config(task, context='ctx-a')
            assert 'serviceAccountName' not in merged.get('spec', {})
        else:
            with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                               match='serviceAccountName'):
                utils.resolve_effective_pod_config(task, context='ctx-a')


def test_sa_restatement_keeps_rendered_controller_account(
        allowlist_server_config):
    """A restatement never overrides the account the template renders: a
    controller pod (rendered with the controller account) keeps it when a
    client config restates the workload account."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
        },
    })
    cluster_yaml_obj = {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'spec': {
                        'serviceAccountName':
                            utils.CONTROLLER_SERVICE_ACCOUNT_NAME,
                        'containers': [{
                            'name': 'ray'
                        }],
                    }
                }
            }
        }
    }
    client = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'serviceAccountName': utils.DEFAULT_SERVICE_ACCOUNT_NAME
                },
            },
        },
    }
    with skypilot_config.override_skypilot_config(client, from_loopback=False):
        result = utils.combine_pod_config_fields(
            cluster_yaml_obj,
            _sa_task(utils.DEFAULT_SERVICE_ACCOUNT_NAME),
            cloud=kubernetes_cloud.Kubernetes(),
            context='ctx-a')
    spec = result['available_node_types']['ray_head_default']['node_config'][
        'spec']
    assert spec['serviceAccountName'] == utils.CONTROLLER_SERVICE_ACCOUNT_NAME


def test_sa_restatement_with_admin_pod_config_account(allowlist_server_config):
    """The server's own pod_config can pick the pod's account. Restating the
    remote_identity account is then refused when it differs (it would
    replace the admin's choice), and is a no-op when it is the same."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'skypilot-agent',
            'pod_config': {
                'spec': {
                    'serviceAccountName': 'restricted-sa'
                }
            },
        },
    })
    assert kubernetes_cloud.Kubernetes.server_assigned_service_account(
        'ctx-a') is None
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountName'):
        utils.resolve_effective_pod_config(_sa_task('skypilot-agent'),
                                           context='ctx-a')
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'skypilot-agent',
            'pod_config': {
                'spec': {
                    'serviceAccountName': 'skypilot-agent'
                }
            },
        },
    })
    merged = utils.resolve_effective_pod_config(_sa_task('skypilot-agent'),
                                                context='ctx-a')
    # The admin's own value stays.
    assert merged['spec']['serviceAccountName'] == 'skypilot-agent'


def test_sa_match_does_not_exempt_automount_or_none_guard(
        allowlist_server_config):
    """Restating the server-assigned account exempts only the name keys:
    automountServiceAccountToken stays refused, and the remote_identity:
    NONE guard (pod_spec_identity_conflicts) still lists every identity key."""
    spec = {
        'serviceAccountName': 'skypilot-agent',
        'automountServiceAccountToken': True,
    }
    # automountServiceAccountToken is refused even with a matching name.
    assert utils.task_pod_config_escalation_violations(
        {'spec': spec}, None,
        'skypilot-agent') == ['pod_config.spec.automountServiceAccountToken']
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='automountServiceAccountToken'):
        utils.check_task_pod_config_no_escalation({'spec': spec}, None,
                                                  'skypilot-agent')
    # The NONE guard shares _pod_spec_identity_key_conflicts without the
    # exemption: every identity key still conflicts there.
    assert utils.pod_spec_identity_conflicts(spec) == [
        "pod_config.spec.serviceAccountName='skypilot-agent'",
        'pod_config.spec.automountServiceAccountToken',
    ]


def test_sa_match_reads_server_config_after_submit_time_change(
        allowlist_server_config):
    """The compared value comes from the server's CURRENT config: removing
    the remote_identity turns a previously-matching restatement back into a
    refusal (a revocation reaches retrying jobs)."""
    config = {
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'remote_identity': 'skypilot-agent',
        },
    }
    allowlist_server_config(config)
    utils.resolve_effective_pod_config(_sa_task('skypilot-agent'),
                                       context='ctx-a')
    del config['kubernetes']['remote_identity']
    allowlist_server_config(config)
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='serviceAccountName'):
        utils.resolve_effective_pod_config(_sa_task('skypilot-agent'),
                                           context='ctx-a')


# ---------------------------------------------------------------------------
# GHSA-4p22 Sink B (remote_identity): a task-supplied
# kubernetes.remote_identity must not name an arbitrary ServiceAccount (e.g.
# the API server's own skypilot-api-sa) and run the pod under that identity.
# Only an admin may pin a fixed account, in the trusted server-global config.
# Checked by Kubernetes._refuse_task_fixed_service_account, called at both
# submit time and launch time.
# ---------------------------------------------------------------------------


def _patch_identity(monkeypatch, *, effective, server):
    """Patch the two inputs _refuse_task_fixed_service_account reads.

    Patches the names as bound inside sky.clouds.kubernetes, so the exact
    references the code uses are replaced. `effective` is the remote_identity
    the untrusted layer resolves to; `server` is the trusted server/workspace
    value. The trust decision is server-vs-effective, independent of the
    caller's role (so it holds even where user management is off).
    """
    monkeypatch.setattr(kubernetes_cloud.skypilot_config,
                        'get_effective_workspace_region_config',
                        lambda **kwargs: effective)
    monkeypatch.setattr(kubernetes_cloud.Kubernetes, '_server_remote_identity',
                        classmethod(lambda cls, context: server))


def test_task_remote_identity_fixed_sa_is_rejected(monkeypatch):
    """A task override naming a fixed ServiceAccount must raise.

    Revert-check: on unfixed master a fixed name falls through the `else`
    branch of make_deploy_resources_variables ("operator-supplied account")
    with no owner check, so it is accepted.
    """
    _patch_identity(monkeypatch,
                    effective='skypilot-api-sa',
                    server='SERVICE_ACCOUNT')
    with pytest.raises(exceptions.InvalidCloudConfigs, match='skypilot-api-sa'):
        kubernetes_cloud.Kubernetes._refuse_task_fixed_service_account(
            'ctx', {'kubernetes': {
                'remote_identity': 'skypilot-api-sa'
            }})


@pytest.mark.parametrize(
    'enum_value', ['SERVICE_ACCOUNT', 'NONE', 'LOCAL_CREDENTIALS', 'NO_UPLOAD'])
def test_task_remote_identity_enum_is_allowed(monkeypatch, enum_value):
    """The safe enum identities may still be chosen per task (no regression)."""
    _patch_identity(monkeypatch, effective=enum_value, server='SERVICE_ACCOUNT')
    # Must not raise.
    kubernetes_cloud.Kubernetes._refuse_task_fixed_service_account(
        'ctx', {'kubernetes': {
            'remote_identity': enum_value
        }})


def test_override_cannot_swap_server_pinned_sa(monkeypatch):
    """An override may not change the account the server config pinned."""
    _patch_identity(monkeypatch,
                    effective='attacker-sa',
                    server='admin-pinned-sa')
    with pytest.raises(exceptions.InvalidCloudConfigs, match='attacker-sa'):
        kubernetes_cloud.Kubernetes._refuse_task_fixed_service_account(
            'ctx', {'kubernetes': {
                'remote_identity': 'attacker-sa'
            }})


def test_server_pinned_fixed_sa_is_allowed(monkeypatch):
    """The documented minimum-permissions hardening must keep working: when the
    admin pins `remote_identity: <sa>` in the API server's OWN config, a launch
    against it is not refused (no untrusted layer introduced the fixed name)."""
    _patch_identity(monkeypatch,
                    effective='skypilot-api-sa',
                    server='skypilot-api-sa')
    # Must not raise: server and effective agree, so no override introduced it.
    kubernetes_cloud.Kubernetes._refuse_task_fixed_service_account('ctx', {})


# ---------------------------------------------------------------------------
# GHSA-4p22, enable_docker: `kubernetes.enable_docker: true` (ALL) adds a
# privileged DinD sidecar (node-root equivalent through the docker socket).
# Only the server's own config may enable it; BUILD (rootless BuildKit,
# unprivileged) stays available to every task.
# ---------------------------------------------------------------------------


def _patch_docker(monkeypatch, *, effective, server):
    """Patch the two config reads _refuse_untrusted_enable_docker does."""
    monkeypatch.setattr(kubernetes_cloud.skypilot_config,
                        'get_effective_region_config',
                        lambda **kwargs: effective)
    monkeypatch.setattr(kubernetes_cloud.skypilot_config,
                        'get_server_region_config', lambda **kwargs: server)


def test_task_enable_docker_all_is_rejected(monkeypatch):
    """A task turning on privileged DinD must raise.

    Revert-check: on unfixed master `enable_docker: true` in a task renders
    the privileged dind sidecar with no owner check.
    """
    _patch_docker(monkeypatch, effective=True, server=None)
    with pytest.raises(exceptions.InvalidCloudConfigs, match='enable_docker'):
        kubernetes_cloud.Kubernetes._refuse_untrusted_enable_docker(
            'ctx', {'kubernetes': {
                'enable_docker': True
            }})


def test_task_enable_docker_cannot_upgrade_build_to_all(monkeypatch):
    """A task may not widen a server-pinned BUILD into privileged ALL."""
    _patch_docker(monkeypatch, effective='ALL', server='BUILD')
    with pytest.raises(exceptions.InvalidCloudConfigs, match='privileged'):
        kubernetes_cloud.Kubernetes._refuse_untrusted_enable_docker(
            'ctx', {'kubernetes': {
                'enable_docker': 'ALL'
            }})


@pytest.mark.parametrize('value', [False, None, 'BUILD', {'mode': 'BUILD'}])
def test_task_enable_docker_non_all_is_allowed(monkeypatch, value):
    """BUILD (rootless BuildKit) and disabled stay settable per task."""
    _patch_docker(monkeypatch, effective=value, server=None)
    # Must not raise.
    kubernetes_cloud.Kubernetes._refuse_untrusted_enable_docker(
        'ctx', {'kubernetes': {
            'enable_docker': value
        }})


def test_server_enabled_docker_all_is_allowed(monkeypatch):
    """An admin opting a context into privileged DinD keeps it working for
    every task there."""
    _patch_docker(monkeypatch, effective=True, server=True)
    # Must not raise.
    kubernetes_cloud.Kubernetes._refuse_untrusted_enable_docker('ctx', {})


def test_invalid_enable_docker_value_is_left_to_the_launch(monkeypatch):
    """An unparseable value is reported by the schema/launch, not here."""
    _patch_docker(monkeypatch, effective='bogus', server=None)
    # Must not raise.
    kubernetes_cloud.Kubernetes._refuse_untrusted_enable_docker(
        'ctx', {'kubernetes': {
            'enable_docker': 'bogus'
        }})


def _install_fake_kubectl(bin_dir) -> None:
    """Puts a `kubectl` on PATH that prints each argument on its own line."""
    fake = bin_dir / 'kubectl'
    fake.write_text(
        '#!/bin/sh\nfor arg in "$@"; do printf "%s\\n" "$arg"; done\n')
    fake.chmod(0o755)


@pytest.mark.parametrize('context', [
    'ctx;touch${IFS}{marker};#',
    'ctx$(touch {marker})',
    'ctx`touch {marker}`',
    'ctx && touch {marker}',
    'arn:aws:eks:us-east-1:123456789012:cluster/my cluster',
])
def test_get_kubeconfig_text_for_context_passes_context_verbatim(
        tmp_path, monkeypatch, context):
    """A context name reaches kubectl as one argument, never through a shell."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    _install_fake_kubectl(bin_dir)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    marker = tmp_path / 'marker'
    context = context.replace('{marker}', str(marker))

    try:
        text = utils._get_kubeconfig_text_for_context(context)
    finally:
        assert not marker.exists()
    assert text.splitlines() == [
        'config', 'view', '--minify', f'--context={context}'
    ]


def _write_script(path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


@pytest.mark.parametrize('context', [
    'ctx;touch {marker};#',
    'ctx$(touch {marker})',
    'ctx`touch {marker}`',
    "ctx'; touch {marker}; '",
    'arn:aws:eks:us-east-1:123456789012:cluster/my cluster',
])
def test_ssh_jump_proxy_command_passes_context_verbatim(tmp_path, monkeypatch,
                                                        context):
    """The ProxyCommand passes the context name to the proxy script as one
    argument, through both shells that run it: the one that runs the outer
    ssh command and the one ssh runs the ProxyCommand with."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    # A fake ssh that runs its ProxyCommand option the way ssh does.
    _write_script(
        bin_dir / 'ssh', '#!/bin/sh\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in ProxyCommand=*) exec /bin/sh -c "${arg#ProxyCommand=}";; esac\n'
        'done\n'
        'exit 1\n')
    proxy_script = tmp_path / 'proxy.sh'
    _write_script(
        proxy_script,
        '#!/bin/sh\nfor arg in "$@"; do printf "%s\\n" "$arg"; done\n')
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    marker = tmp_path / 'marker'
    context = context.replace('{marker}', str(marker))

    command = utils.construct_ssh_jump_command('key',
                                               '127.0.0.1',
                                               proxy_cmd_path=str(proxy_script),
                                               proxy_cmd_target_pod='pod',
                                               current_kube_context=context,
                                               current_kube_namespace='ns')
    try:
        proc = subprocess.run(['/bin/sh', '-c', command],
                              capture_output=True,
                              text=True,
                              check=False)
    finally:
        assert not marker.exists()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ['-c', context, '-n', 'ns', 'pod']


def test_ssh_jump_proxy_command_unchanged_for_plain_names(tmp_path):
    """Names without shell syntax give the same command as before quoting."""
    proxy_script = tmp_path / 'proxy.sh'
    _write_script(proxy_script, '#!/bin/sh\n')

    command = utils.construct_ssh_jump_command('key',
                                               '127.0.0.1',
                                               ssh_jump_user='sky',
                                               proxy_cmd_path=str(proxy_script),
                                               proxy_cmd_target_pod='pod',
                                               current_kube_context='my-ctx',
                                               current_kube_namespace='default',
                                               host_network=True)

    assert command == ('ssh -tt -i key -o StrictHostKeyChecking=no '
                       '-o UserKnownHostsFile=/dev/null -o IdentitiesOnly=yes '
                       r'-W \[%h\]:%p sky@127.0.0.1 '
                       f"-o ProxyCommand='{proxy_script} -c my-ctx "
                       "-n default -N pod'")


def test_get_kubeconfig_text_for_context_without_context(tmp_path, monkeypatch):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    _install_fake_kubectl(bin_dir)
    monkeypatch.setenv('PATH', str(bin_dir))

    text = utils._get_kubeconfig_text_for_context(None)

    assert text.splitlines() == ['config', 'view', '--minify']


def test_get_kubeconfig_text_for_context_kubectl_missing(tmp_path, monkeypatch):
    """A missing kubectl raises RuntimeError, as a failed kubectl run does."""
    empty_dir = tmp_path / 'empty'
    empty_dir.mkdir()
    monkeypatch.setenv('PATH', str(empty_dir))

    with pytest.raises(RuntimeError, match='Failed to get kubeconfig text'):
        utils._get_kubeconfig_text_for_context('ctx')


def _rendered_cluster_yaml(mount_read_only):
    """A minimal rendered pod template whose ray-node container mounts the
    `nccl` volume (read-only or not, per the argument)."""
    return {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'apiVersion': 'v1',
                    'kind': 'Pod',
                    'spec': {
                        'containers': [{
                            'name': 'ray-node',
                            'image': 'test-image',
                            'volumeMounts': [{
                                'name': 'nccl',
                                'mountPath': '/nccl',
                                'readOnly': mount_read_only,
                            }],
                        }],
                    },
                },
            },
        },
    }


def test_rendered_read_only_mount_inherits_from_the_template(
        allowlist_server_config):
    """A patch mount that omits readOnly inherits it from the rendered
    template (merge_k8s_configs preserves omitted fields): a server patch
    adjusting a template mount without restating readOnly, plus a task
    pointing the volume at another read-only-prefix path, renders
    read-only and must NOT be refused."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            # The server patch adjusts the mount without restating readOnly.
            'pod_config': {
                'spec': {
                    'containers': [{
                        'name': 'ray-node',
                        'volumeMounts': [{
                            'name': 'nccl',
                            'mountPath': '/nccl',
                            'subPath': 'topo',
                        }]
                    }]
                }
            },
            'context_configs': {
                'ctx-a': {
                    'allow_task_escalations': {
                        'host_path_prefixes': ['/etc/nccl']
                    }
                },
            },
        },
    })
    override = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'volumes': [{
                        'name': 'nccl',
                        'hostPath': {
                            'path': '/etc/nccl/topo.xml'
                        }
                    }]
                }
            }
        }
    }
    # The template supplies readOnly: true on the mount.
    combined = utils.combine_pod_config_fields(_rendered_cluster_yaml(True),
                                               override,
                                               context='ctx-a')
    merged_spec = combined['available_node_types']['ray_head_default'][
        'node_config']['spec']
    assert merged_spec['volumes'][0]['name'] == 'nccl'
    assert merged_spec['containers'][0]['volumeMounts'][0]['readOnly'] is True


def test_rendered_read_write_mount_of_read_only_prefix_refused(
        allowlist_server_config):
    """A volume under a read-only prefix whose rendered mount is
    read-write is refused at render time — the layer checks alone cannot
    see the merged outcome."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'context_configs': {
                'ctx-a': {
                    'allow_task_escalations': {
                        'host_path_prefixes': ['/etc/nccl']
                    }
                },
            },
        },
    })
    override = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'volumes': [{
                        'name': 'nccl',
                        'hostPath': {
                            'path': '/etc/nccl/topo.xml'
                        }
                    }],
                    'containers': [{
                        'name': 'ray-node',
                        'volumeMounts': [{
                            'name': 'nccl',
                            'mountPath': '/nccl'
                        }]
                    }],
                }
            }
        }
    }
    # The rendered template mounts it read-write (no inheritance).
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='read-write'):
        utils.combine_pod_config_fields(_rendered_cluster_yaml(False),
                                        override,
                                        context='ctx-a')


def _controller_launch(tmp_path, monkeypatch, server_config, snapshot):
    """Loads config the way a jobs controller's launch request does.

    `server_config` is the server's own ~/.sky/config.yaml (None: the file
    does not exist, as on a dedicated controller); `snapshot` is the job's
    shipped submit-time config, loaded through SKYPILOT_CONFIG with
    IS_SKYPILOT_SERVER set — internal config mode, which both consolidated
    and dedicated controllers run their launches in.
    """
    server_path = tmp_path / 'server-config.yaml'
    if server_config is not None:
        server_path.write_text(yaml.safe_dump(server_config))
    snapshot_path = tmp_path / 'job.config_yaml'
    snapshot_path.write_text(yaml.safe_dump(snapshot))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        str(server_path))
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        str(tmp_path / 'nonexistent.yaml'))
    monkeypatch.setattr(skypilot_config, '_global_config_context',
                        skypilot_config.ConfigContext())
    monkeypatch.setattr(skypilot_config, '_server_config_cache', None)
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, '1')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       str(snapshot_path))
    skypilot_config.reload_config()
    return utils.get_task_escalation_allowlist('kubernetes', 'ctx-a')


def _with_allowlist(**shapes):
    return {
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'context_configs': {
                'ctx-a': {
                    'allow_task_escalations': shapes
                }
            },
        }
    }


_WITHOUT_ALLOWLIST = {'kubernetes': {'allowed_contexts': ['ctx-a']}}


@pytest.mark.parametrize(
    'case,server_config,snapshot,expected',
    [
        # Consolidated controller, job submitted BEFORE the opt-in, admin has
        # since opted in: the retry must see the live opt-in.
        ('consolidated_opt_in_after_submit',
         _with_allowlist(run_as_user_zero=True), _WITHOUT_ALLOWLIST, True),
        # Consolidated controller, job submitted while the opt-in was on,
        # admin has since REVOKED it: the retry must be refused.
        ('consolidated_revoked_after_submit', _WITHOUT_ALLOWLIST,
         _with_allowlist(run_as_user_zero=True), False),
        # Dedicated controller (no server config file there), job submitted
        # after the opt-in: the shipped config carries it.
        ('dedicated_submitted_after_opt_in', None,
         _with_allowlist(run_as_user_zero=True), True),
        # Dedicated controller, submitted before the opt-in: needs a
        # resubmit (documented), since only the shipped config is reachable.
        ('dedicated_submitted_before_opt_in', None, _WITHOUT_ALLOWLIST, False),
    ])
def test_allowlist_on_controller_launches(tmp_path, monkeypatch, case,
                                          server_config, snapshot, expected):
    """Revert-checks: with the plain server-only read (get_server_region_
    config) the consolidated rows invert; with a config-MODE check the
    consolidated rows invert too (consolidated controllers also launch in
    internal mode). Only the config-SOURCE decision gets all four right."""
    del case
    try:
        allowlist = _controller_launch(tmp_path, monkeypatch, server_config,
                                       snapshot)
        assert allowlist.run_as_user_zero is expected
    finally:
        monkeypatch.undo()
        skypilot_config.reload_config()


def test_rendered_check_refuses_admin_volume_name_reuse(
        allowlist_server_config):
    """A task reusing the NAME of an admin volume that is mounted read-write,
    repointed at a read-only prefix, must not inherit the admin volume's
    trust: the rendered pod would mount /etc/nccl read-write."""
    admin_volume = {'name': 'data', 'emptyDir': {}}
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'pod_config': {
                'spec': {
                    'volumes': [admin_volume],
                    'containers': [{
                        'name': 'ray-node',
                        'volumeMounts': [{
                            'name': 'data',
                            'mountPath': '/data'
                        }]
                    }],
                }
            },
            'context_configs': {
                'ctx-a': {
                    'allow_task_escalations': {
                        'host_path_prefixes': ['/etc/nccl']
                    }
                }
            },
        },
    })
    override = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'volumes': [{
                        'name': 'data',
                        'emptyDir': None,
                        'hostPath': {
                            'path': '/etc/nccl'
                        }
                    }]
                }
            }
        }
    }
    base = {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'apiVersion': 'v1',
                    'kind': 'Pod',
                    'spec': {
                        'containers': [{
                            'name': 'ray-node',
                            'image': 'test-image'
                        }]
                    },
                }
            }
        }
    }
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='read-write'):
        utils.combine_pod_config_fields(base, override, context='ctx-a')
    # The admin's own, unchanged volume still renders fine.
    utils.combine_pod_config_fields(base, {}, context='ctx-a')


_CROSS_LAYER_ALLOW = utils.TaskEscalationAllowlist(
    host_path_prefixes=frozenset({'/etc/nccl'}))


def _nccl_volume(name='nccl', path='/etc/nccl'):
    return {'name': name, 'hostPath': {'path': path}}


def _mount(name='nccl', **extra):
    return {'name': name, 'mountPath': '/nccl', **extra}


def _spec(volumes=(), mounts=()):
    return {
        'spec': {
            'containers': [{
                'name': 'ray-node',
                'volumeMounts': list(mounts)
            }],
            'volumes': list(volumes)
        }
    }


def test_cross_layer_read_write_mount_is_refused():
    """The volume from one untrusted layer (client config) and its mount
    from another (task): neither layer alone has both, merged they mount a
    read-only prefix read-write."""
    merged = _spec([_nccl_volume()], [_mount()])
    assert utils.cross_layer_read_write_mount_violations(
        {}, merged, _CROSS_LAYER_ALLOW) == [
            'pod_config.spec.volumes[nccl].hostPath (read-write mount of a '
            'read-only prefix)'
        ]
    merged = _spec([_nccl_volume()], [_mount(readOnly=False)])
    assert utils.cross_layer_read_write_mount_violations({}, merged,
                                                         _CROSS_LAYER_ALLOW)


def test_cross_layer_read_only_and_admin_shapes_pass():
    # Mounted read-only: fine.
    assert not utils.cross_layer_read_write_mount_violations(
        {}, _spec([_nccl_volume()],
                  [_mount(readOnly=True)]), _CROSS_LAYER_ALLOW)
    # The admin's own volume (same name and hostPath in the server config).
    server = _spec([_nccl_volume()], [])
    assert not utils.cross_layer_read_write_mount_violations(
        server, _spec([_nccl_volume()], [_mount()]), _CROSS_LAYER_ALLOW)
    # The admin's own mount, verbatim (e.g. a subPath patch relying on the
    # template's readOnly), on a volume a task repointed: left to the
    # rendered check, which sees the template's readOnly.
    server = _spec([], [_mount(subPath='lib')])
    assert not utils.cross_layer_read_write_mount_violations(
        server, _spec([_nccl_volume()], [_mount(subPath='lib')]),
        _CROSS_LAYER_ALLOW)
    # A writable prefix.
    writable = utils.TaskEscalationAllowlist(
        host_path_prefixes=frozenset({'/etc/nccl'}),
        writable_host_path_prefixes=frozenset({'/etc/nccl'}))
    assert not utils.cross_layer_read_write_mount_violations(
        {}, _spec([_nccl_volume()], [_mount()]), writable)
    # No read-only prefixes configured: nothing to check.
    assert not utils.cross_layer_read_write_mount_violations(
        {}, _spec([_nccl_volume()],
                  [_mount()]), utils.TaskEscalationAllowlist())


def test_cross_layer_admin_volume_name_with_other_path_is_untrusted():
    server = _spec([_nccl_volume(path='/opt/data')], [])
    merged = _spec([_nccl_volume(path='/etc/nccl')], [_mount()])
    assert utils.cross_layer_read_write_mount_violations(
        server, merged, _CROSS_LAYER_ALLOW)


def test_submit_check_refuses_client_volume_with_task_mount(
        allowlist_server_config):
    """End to end on the API server: the client config (merged into the
    request's loaded config) carries the volume, the task override the
    mount without readOnly."""
    allowlist_server_config({
        'kubernetes': {
            'allowed_contexts': ['ctx-a'],
            'allow_task_escalations': {
                'host_path_prefixes': ['/etc/nccl']
            },
        },
    })
    client = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'volumes': [_nccl_volume()]
                }
            }
        }
    }
    task_override = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'containers': [{
                        'name': 'ray-node',
                        'volumeMounts': [_mount()]
                    }]
                }
            }
        }
    }
    with skypilot_config.override_skypilot_config(client):
        with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                           match='read-write mount of a read-only prefix'):
            utils.check_task_pod_config_no_cross_layer_rw_mounts(
                task_override, ['ctx-a'])
        ro_override = copy.deepcopy(task_override)
        ro_override['kubernetes']['pod_config']['spec']['containers'][0][
            'volumeMounts'][0]['readOnly'] = True
        utils.check_task_pod_config_no_cross_layer_rw_mounts(
            ro_override, ['ctx-a'])
