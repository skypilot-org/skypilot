"""Tests for Kubernetes provision."""

import asyncio
import copy
import datetime
import inspect
import json
import pickle
import re
import threading
import time
from typing import Dict, Optional
from unittest import mock

from kubernetes import client as k8s_client
import pydantic
import pytest
import urllib3

from sky import clouds
from sky import exceptions as sky_exceptions
from sky import resources
from sky.adaptors import kubernetes
from sky.backends import cloud_vm_ray_backend
from sky.provision import common as provision_common
from sky.provision.kubernetes import config as config_lib
from sky.provision.kubernetes import constants as k8s_constants
from sky.provision.kubernetes import instance
from sky.provision.kubernetes import kai
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.provision.kubernetes import workload_scheduling
from sky.provision.kubernetes.instance import logger
from sky.utils import subprocess_utils
from sky.utils import volume as volume_utils
from sky.utils.db import db_utils

# Client v37+ uses Pydantic models for request and response validation.
# Only Pydantic client models have the model_validate method.
_PYDANTIC_CLIENT = hasattr(k8s_client.V1Pod, 'model_validate')

pytestmark = pytest.mark.usefixtures('kube_reads_via_client')


def _remove_colorama_escape_codes(error_output):
    return [re.sub(r'\x1b\[[0-9;]*m', '', line) for line in error_output]


def _make_provision_config(count):
    """A minimal ProvisionConfig sufficient to drive _create_pods."""
    return provision_common.ProvisionConfig(
        provider_config={'timeout': 10},
        authentication_config={},
        docker_config={},
        node_config={
            'metadata': {
                'labels': {}
            },
            'spec': {
                'containers': [{}]
            },
        },
        count=count,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )


def _fake_pod(name):
    pod = mock.MagicMock()
    pod.metadata.name = name
    pod.status.phase = 'Pending'
    return pod


def _patch_create_pods_k8s_boundary(monkeypatch, existing_pods, head_name):
    """Stub the Kubernetes-touching calls _create_pods makes.

    Leaves the to_start_count arithmetic and per-pod skip logic to run for
    real, so the idempotency contract is what's actually exercised.
    """

    def fake_filter_pods(namespace, context, tags, phases):
        # Only the Pending/Running query returns existing pods; the
        # Terminating and Failed/Succeeded cleanup queries return nothing.
        if 'Pending' in phases:
            return dict(existing_pods)
        return {}

    monkeypatch.setattr(kubernetes_utils, 'get_namespace_from_config',
                        lambda *a, **k: 'ns')
    monkeypatch.setattr(kubernetes_utils, 'get_context_from_config',
                        lambda *a, **k: 'ctx')
    monkeypatch.setattr(kubernetes_utils, 'filter_pods', fake_filter_pods)
    monkeypatch.setattr(instance, '_get_head_pod_name', lambda pods: head_name)
    monkeypatch.setattr(kubernetes_utils, 'check_nvidia_runtime_class',
                        lambda *a, **k: False)
    monkeypatch.setattr(instance, '_wait_for_pods_to_schedule',
                        lambda *a, **k: None)
    monkeypatch.setattr(instance, '_wait_for_pods_to_run', lambda *a, **k: None)
    monkeypatch.setattr(instance, 'is_high_availability_cluster_by_kubectl',
                        lambda *a, **k: False)


def test_create_pods_is_idempotent_when_all_pods_exist(monkeypatch):
    """Relaunching with all pods already present must create nothing.

    This pins the reattach-safety contract that lets a paused launch resume
    onto the pods it already created: _create_pods computes to_start_count == 0
    and issues no create_namespaced_pod calls, returning the existing head.
    """
    cluster_on_cloud = 'test-cluster-abc'
    head_name = f'{cluster_on_cloud}-head'
    existing = {
        head_name: _fake_pod(head_name),
        f'{cluster_on_cloud}-worker1': _fake_pod(f'{cluster_on_cloud}-worker1'),
    }
    _patch_create_pods_k8s_boundary(monkeypatch, existing, head_name)

    core_api = mock.MagicMock()
    monkeypatch.setattr(kubernetes, 'core_api', lambda *a, **k: core_api)

    # run_in_parallel drives the per-index create thread; run it inline so the
    # head/worker skip logic actually executes.
    monkeypatch.setattr(subprocess_utils, 'run_in_parallel',
                        lambda fn, items, *a, **k: [fn(i) for i in items])

    config = _make_provision_config(count=2)
    record = instance._create_pods('us', cluster_on_cloud, cluster_on_cloud,
                                   config)

    core_api.create_namespaced_pod.assert_not_called()
    assert record.created_instance_ids == []
    assert record.head_instance_id == head_name


def test_create_pods_raises_on_more_pods_than_requested(monkeypatch):
    """More running+pending pods than requested trips the leak guard."""
    cluster_on_cloud = 'test-cluster-xyz'
    head_name = f'{cluster_on_cloud}-head'
    existing = {
        head_name: _fake_pod(head_name),
        f'{cluster_on_cloud}-worker1': _fake_pod(f'{cluster_on_cloud}-worker1'),
        f'{cluster_on_cloud}-worker2': _fake_pod(f'{cluster_on_cloud}-worker2'),
    }
    _patch_create_pods_k8s_boundary(monkeypatch, existing, head_name)

    config = _make_provision_config(count=2)
    with pytest.raises(RuntimeError, match='resource leak'):
        instance._create_pods('us', cluster_on_cloud, cluster_on_cloud, config)


def _fake_stale_pod(name, phase, launch_request_id):
    pod = _fake_pod(name)
    pod.status.phase = phase
    pod.metadata.annotations = {
        instance._LAUNCH_REQUEST_ID_ANNOTATION: launch_request_id
    }
    return pod


def _patch_create_pods_with_stale_pod(monkeypatch, cluster_on_cloud, stale_pod,
                                      *, in_request_context):
    """_create_pods against an existing head and worker plus one stale pod."""
    head_name = f'{cluster_on_cloud}-head'
    existing = {
        head_name: _fake_pod(head_name),
        f'{cluster_on_cloud}-worker1': _fake_pod(f'{cluster_on_cloud}-worker1'),
    }
    _patch_create_pods_k8s_boundary(monkeypatch, existing, head_name)

    def fake_filter_pods(namespace, context, tags, phases):
        del namespace, context, tags  # unused
        if 'Pending' in phases:
            return dict(existing)
        if 'Failed' in phases:
            return {stale_pod.metadata.name: stale_pod}
        return {}

    monkeypatch.setattr(kubernetes_utils, 'filter_pods', fake_filter_pods)
    monkeypatch.setattr(instance.common_utils, 'is_in_request_context',
                        lambda: in_request_context)
    monkeypatch.setattr(instance.common_utils, 'get_current_request_id',
                        lambda: 'req-1')
    monkeypatch.setattr(instance, '_get_pod_termination_reason',
                        lambda pod, cluster_name: 'Evicted')
    monkeypatch.setattr(instance, '_condensed_pod_reason',
                        lambda pod: 'Evicted: low on ephemeral-storage')
    delete = mock.MagicMock()
    monkeypatch.setattr(kubernetes_utils, 'delete_k8s_resource_with_retry',
                        delete)
    monkeypatch.setattr(subprocess_utils, 'run_in_parallel',
                        lambda fn, items, *a, **k: [fn(i) for i in items])
    return delete


def test_create_pods_raises_for_a_pod_that_failed_while_parked(monkeypatch):
    """A parked launch resumes when one of its pods fails; the re-run must
    raise that failure instead of replacing the pod, or a pod that fails the
    same way every time loops the launch forever."""
    cluster_on_cloud = 'test-cluster-parked'
    stale = _fake_stale_pod(f'{cluster_on_cloud}-worker2', 'Failed', 'req-1')
    delete = _patch_create_pods_with_stale_pod(monkeypatch,
                                               cluster_on_cloud,
                                               stale,
                                               in_request_context=True)

    with pytest.raises(config_lib.KubernetesError,
                       match=(f'Pod {cluster_on_cloud}-worker2 failed: '
                              'Evicted: low on ephemeral-storage')):
        instance._create_pods('us', cluster_on_cloud, cluster_on_cloud,
                              _make_provision_config(count=2))
    delete.assert_not_called()


@pytest.mark.parametrize('phase,launch_request_id,in_request_context', [
    pytest.param('Failed', 'req-0', True, id='failed-in-an-earlier-launch'),
    pytest.param('Succeeded', 'req-1', True, id='succeeded'),
    pytest.param('Failed', 'req-1', False, id='no-request-context'),
])
def test_create_pods_replaces_a_stale_pod_from_elsewhere(
        monkeypatch, phase, launch_request_id, in_request_context):
    """Only a Failed pod this request parked on is its failure; any other
    stale pod is cleaned up as before."""
    cluster_on_cloud = 'test-cluster-stale'
    stale = _fake_stale_pod(f'{cluster_on_cloud}-worker2', phase,
                            launch_request_id)
    delete = _patch_create_pods_with_stale_pod(
        monkeypatch,
        cluster_on_cloud,
        stale,
        in_request_context=in_request_context)

    instance._create_pods('us', cluster_on_cloud, cluster_on_cloud,
                          _make_provision_config(count=2))
    delete.assert_called_once()


@pytest.fixture
def real_client(monkeypatch):
    """Use real generated APIs with mocked transport and provisioning boundaries."""
    _patch_create_pods_k8s_boundary(monkeypatch, {}, None)
    monkeypatch.setattr(kubernetes_utils, 'get_allowed_nodes_config',
                        lambda *a, **k: None)
    monkeypatch.setattr(kubernetes_utils, 'get_gpu_resource_key',
                        lambda *a, **k: 'nvidia.com/gpu')
    monkeypatch.setattr(instance.volume, 'check_pvc_usage_for_pod',
                        lambda *a, **k: None)
    monkeypatch.setattr(instance.volume, 'create_persistent_volume_claim',
                        lambda *a, **k: None)
    monkeypatch.setattr(subprocess_utils, 'run_in_parallel',
                        lambda fn, items, *a, **k: [fn(i) for i in items])
    with k8s_client.ApiClient() as api_client:
        send = mock.Mock(side_effect=AssertionError('Unexpected transport'))
        monkeypatch.setattr(api_client.rest_client, 'request', send)
        monkeypatch.setattr(kubernetes, 'core_api',
                            lambda *a, **k: k8s_client.CoreV1Api(api_client))
        monkeypatch.setattr(kubernetes, 'apps_api',
                            lambda *a, **k: k8s_client.AppsV1Api(api_client))
        yield send


def _quantity_config(
        volume_type: Optional[str] = None,
        deployment: bool = False) -> provision_common.ProvisionConfig:
    """Build a fresh provisioning config containing numeric quantities."""
    config = _make_provision_config(count=1)
    config.node_config['kind'] = 'Pod'  # As in kubernetes-ray.yml.j2.
    resource_requirements = {
        'requests': {
            'cpu': 0.5,
            'memory': '1Gi',
            'nvidia.com/gpu': 1
        },
        'limits': {
            'cpu': 2,
            'nvidia.com/gpu': 1
        },
    }
    config.node_config['spec']['containers'] = [{
        'name': 'main',
        'image': 'busybox',
        'resources': copy.deepcopy(resource_requirements),
        'ports': [{
            'containerPort': 8080
        }],
    }]
    config.node_config['spec']['initContainers'] = [{
        'name': 'init',
        'image': 'busybox',
        'resources': {
            'requests': {
                'cpu': 0.1
            }
        },
    }]
    config.node_config['spec']['overhead'] = {'cpu': 0.1}
    for field in ('containers', 'initContainers'):
        config.node_config['spec'][field][0]['env'] = [{
            'name': 'CPU_LIMIT',
            'valueFrom': {
                'resourceFieldRef': {
                    'resource': 'limits.cpu',
                    'divisor': 1
                }
            },
        }]
    if volume_type == 'ephemeral':
        config.node_config['spec']['volumes'] = [{
            'name': 'scratch',
            'ephemeral': {
                'volumeClaimTemplate': {
                    'spec': {
                        'accessModes': ['ReadWriteOnce'],
                        'resources': {
                            'requests': {
                                'storage': 1073741824
                            }
                        },
                    },
                },
            },
        }]
    elif volume_type == 'emptyDir':
        config.node_config['spec']['volumes'] = [{
            'name': 'scratch',
            'emptyDir': {
                'sizeLimit': 1073741824
            },
        }]
    elif volume_type in ('downwardAPI', 'projected'):
        source = {
            'downwardAPI': {
                'items': [{
                    'path': 'cpu',
                    'resourceFieldRef': {
                        'containerName': 'main',
                        'resource': 'limits.cpu',
                        'divisor': 1
                    },
                }]
            }
        }
        if volume_type == 'projected':
            source = {'projected': {'sources': [source]}}
        config.node_config['spec']['volumes'] = [dict(name='scratch', **source)]
    if volume_type is not None:
        config.node_config['spec']['containers'][0]['volumeMounts'] = [{
            'name': 'scratch',
            'mountPath': '/scratch',
        }]
    if deployment:
        config.node_config['deployment_spec'] = {
            'kind': 'Deployment',
            'metadata': {
                'name': 'test-deployment'
            },
            'spec': {
                'selector': {
                    'matchLabels': {
                        'app': 'test'
                    }
                },
                'template': {
                    'spec': {}
                }
            },
        }
        config.node_config['pvc_spec'] = {}
    return config


@pytest.mark.parametrize('deployment', [False, True])
@pytest.mark.parametrize(
    'volume_type', [None, 'ephemeral', 'emptyDir', 'downwardAPI', 'projected'])
def test_create_pods_normalizes_quantities_before_api_validation(
        real_client, deployment: bool, volume_type: Optional[str]) -> None:
    config = _quantity_config(volume_type, deployment)
    original = copy.deepcopy(config.node_config)
    send = real_client
    send.side_effect = RuntimeError('request reached transport')
    with pytest.raises(RuntimeError, match='request reached transport'):
        instance._create_pods('us', 'test', 'test', config)
    send.assert_called_once()
    body = send.call_args.kwargs['body']
    spec = body['spec']['template']['spec'] if deployment else body['spec']
    assert spec['containers'][0]['resources'] == {
        'requests': {
            'cpu': '0.5',
            'memory': '1Gi',
            'nvidia.com/gpu': '1'
        },
        'limits': {
            'cpu': '2',
            'nvidia.com/gpu': '1'
        },
    }
    assert spec['initContainers'][0]['resources']['requests']['cpu'] == '0.1'
    assert spec['containers'][0]['ports'][0]['containerPort'] == 8080
    assert spec['overhead'] == {'cpu': '0.1'}
    for field in ('containers', 'initContainers'):
        selector = spec[field][0]['env'][0]['valueFrom']['resourceFieldRef']
        assert selector['divisor'] == '1'
    if volume_type == 'ephemeral':
        claim_spec = spec['volumes'][0]['ephemeral']['volumeClaimTemplate'][
            'spec']
        assert claim_spec['resources']['requests']['storage'] == '1073741824'
    elif volume_type == 'emptyDir':
        assert spec['volumes'][0]['emptyDir']['sizeLimit'] == '1073741824'
    elif volume_type in ('downwardAPI', 'projected'):
        source = spec['volumes'][0]
        if volume_type == 'projected':
            source = source['projected']['sources'][0]
        selector = source['downwardAPI']['items'][0]['resourceFieldRef']
        assert selector['divisor'] == '1'
    # In particular, accelerator counts must stay numeric in stored configs:
    # _create_pods compares them to zero to select runtime classes/tolerations.
    assert config.node_config == original


@pytest.mark.parametrize('deployment', [False, True])
def test_create_pods_sends_the_scheduling_group(real_client, monkeypatch,
                                                deployment: bool) -> None:
    """The client must not drop spec.schedulingGroup from the request.

    Without it the pods would be scheduled one by one, with no error.
    """
    monkeypatch.setattr(workload_scheduling, 'ensure_pod_group',
                        lambda *a, **k: True)
    config = _quantity_config(deployment=deployment)
    config.provider_config['workload_aware_scheduling'] = True
    send = real_client
    send.side_effect = RuntimeError('request reached transport')
    with pytest.raises(RuntimeError, match='request reached transport'):
        instance._create_pods('us', 'test', 'test', config)
    body = send.call_args.kwargs['body']
    pod = body['spec']['template'] if deployment else body
    assert pod['spec']['schedulingGroup'] == {'podGroupName': 'test'}
    assert pod['metadata']['annotations']['skypilot-pod-group'] == 'test'


@pytest.mark.skipif(not _PYDANTIC_CLIENT,
                    reason='Legacy clients do not perform Pydantic validation.')
@pytest.mark.parametrize('deployment', [False, True])
@pytest.mark.parametrize('case', ['invalid_request', 'invalid_response'])
def test_create_pods_classifies_validation_errors(real_client, deployment,
                                                  case):
    config = _quantity_config(deployment=deployment)
    send = real_client
    if case == 'invalid_request':
        config.node_config['spec']['containers'][0]['ports'][0][
            'containerPort'] = 'not-a-port'
    else:
        # Valid HTTP response, but an invalid model field in its body.
        send.side_effect = None
        send.return_value = k8s_client.rest.RESTResponse(
            urllib3.HTTPResponse(body=b'{"metadata": {"name": []}}',
                                 status=201,
                                 headers={'Content-Type': 'application/json'}))
    original = copy.deepcopy(config.node_config)
    if case == 'invalid_request':
        kind = 'Deployment' if deployment else 'Pod'
        with pytest.raises(sky_exceptions.ProvisionUnsupportedError) as exc:
            instance._create_pods('us', 'test', 'test', config)
        # The path matches pod_config's layout for Pods and Deployments alike.
        assert str(exc.value) == (
            f'Invalid Kubernetes {kind} spec (check kubernetes.pod_config):\n'
            '  spec.containers[].ports[].containerPort: Input should be a '
            "valid integer (got 'not-a-port')")
        send.assert_not_called()
    else:
        with pytest.raises(pydantic.ValidationError, match='V1ObjectMeta'):
            instance._create_pods('us', 'test', 'test', config)
        send.assert_called_once()
    assert config.node_config == original


@pytest.mark.skipif(not _PYDANTIC_CLIENT,
                    reason='Legacy clients do not perform Pydantic validation.')
def test_validation_error_message_is_bounded():
    pod = {
        'kind': 'Pod',
        'spec': {
            'containers': [{
                'name': 'main',
                # A missing name reports its whole env var as the input, which
                # is not repeated in the message.
                'env': [{
                    'value': 'unnamed'
                }] + [{
                    'name': f'VAR{i}',
                    'value': i
                } for i in range(5)],
            }]
        }
    }
    with pytest.raises(sky_exceptions.ProvisionUnsupportedError) as exc:
        instance._validate_request_body(pod, k8s_client.V1Pod)
    assert str(exc.value) == (
        'Invalid Kubernetes Pod spec (check kubernetes.pod_config):\n'
        '  spec.containers[].env[].name: Field required\n'
        '  spec.containers[].env[].value: Input should be a valid string '
        '(got 0)\n'
        '  spec.containers[].env[].value: Input should be a valid string '
        '(got 1)\n'
        '  spec.containers[].env[].value: Input should be a valid string '
        '(got 2)\n'
        '  spec.containers[].env[].value: Input should be a valid string '
        '(got 3)\n'
        '  ... and 1 more')


@pytest.mark.skipif(not _PYDANTIC_CLIENT,
                    reason='Legacy clients do not perform Pydantic validation.')
def test_validation_error_without_kind():
    """`kind` is optional, so its absence must not mask the error."""
    pod = {'spec': {'containers': [{'name': 'main', 'env': [{'name': 'A'}]}]}}
    pod['spec']['containers'][0]['env'][0]['value'] = 1
    with pytest.raises(sky_exceptions.ProvisionUnsupportedError) as exc:
        instance._validate_request_body(pod, k8s_client.V1Pod)
    assert str(exc.value) == (
        'Invalid Kubernetes resource spec (check kubernetes.pod_config):\n'
        '  spec.containers[].env[].value: Input should be a valid string '
        '(got 1)')


@pytest.mark.parametrize('kai_queue', ['team-queue', None])
def test_create_pods_gangs_a_kai_cluster_only(monkeypatch, kai_queue):
    """A KAI cluster gets its PodGroup, sized once its pods are scheduled."""
    cluster_on_cloud = 'test-cluster-kai'
    head_name = f'{cluster_on_cloud}-head'
    existing = {head_name: _fake_pod(head_name)}
    _patch_create_pods_k8s_boundary(monkeypatch, existing, head_name)
    monkeypatch.setattr(subprocess_utils, 'run_in_parallel',
                        lambda fn, items, *a, **k: [fn(i) for i in items])
    calls = []
    monkeypatch.setattr(kai, 'ensure_pod_group', lambda *args: calls.append(
        ('gang',) + args))
    monkeypatch.setattr(instance, '_wait_for_pods_to_schedule',
                        lambda *a, **k: calls.append(('wait',)))
    monkeypatch.setattr(kai, 'set_gang_size', lambda *args: calls.append(
        ('size',) + args))
    config = _make_provision_config(count=1)
    if kai_queue is not None:
        config.provider_config['kai_queue'] = kai_queue

    instance._create_pods('us', cluster_on_cloud, cluster_on_cloud, config)

    if kai_queue is None:
        assert calls == [('wait',)]
    else:
        assert calls == [
            ('gang', 'ctx', 'ns', cluster_on_cloud, config.provider_config,
             config.node_config, 1),
            ('wait',),
            ('size', 'ctx', 'ns', cluster_on_cloud, 1),
        ]


@pytest.mark.parametrize('enabled,joins', [(True, True), (True, False),
                                           (False, False)])
def test_create_pods_joins_the_pod_group(monkeypatch, enabled, joins):
    """New pods reference the PodGroup only if the cluster has one."""
    cluster_on_cloud = 'test-cluster-was'
    _patch_create_pods_k8s_boundary(monkeypatch, {}, None)
    monkeypatch.setattr(subprocess_utils, 'run_in_parallel',
                        lambda fn, items, *a, **k: [fn(i) for i in items])
    monkeypatch.setattr(instance, '_check_pods_can_signal',
                        lambda *a, **k: None)
    monkeypatch.setattr(instance.volume, 'check_pvc_usage_for_pod',
                        lambda *a, **k: None)
    calls = []

    def ensure(*args, **kwargs):
        calls.append((args, kwargs))
        return joins

    monkeypatch.setattr(workload_scheduling, 'ensure_pod_group', ensure)
    created = []

    def create(namespace, pod_spec, context):
        del namespace, context
        created.append(pod_spec)
        pod = _fake_pod(pod_spec['metadata']['name'])
        pod.metadata.labels = pod_spec['metadata']['labels']
        return pod

    monkeypatch.setattr(instance, '_create_namespaced_pod_with_retries', create)
    config = _make_provision_config(count=2)
    if enabled:
        config.provider_config['workload_aware_scheduling'] = True

    instance._create_pods('us', cluster_on_cloud, cluster_on_cloud, config)

    assert calls == ([(('ctx', 'ns', cluster_on_cloud, config.provider_config,
                        config.node_config, 2), {
                            'has_live_pods': False
                        })] if enabled else [])
    assert len(created) == 2
    for pod_spec in created:
        assert pod_spec['spec'].get('schedulingGroup') == ({
            'podGroupName': cluster_on_cloud
        } if joins else None)


def test_inject_ephemeral_volumes():
    pod_spec = {
        'spec': {
            'containers': [{
                'name': 'ray-node',
                'volumeMounts': [{
                    'name': 'config',
                    'mountPath': '/etc/config',
                }],
            }],
            'volumes': [{
                'name': 'config',
                'configMap': {
                    'name': 'config',
                },
            }],
        },
    }
    volume_info = volume_utils.VolumeInfo(
        name='scratch',
        path='/scratch',
        volume_name_on_cloud='scratch-pvc',
        volume_id_on_cloud='pvc-id',
    )

    instance.inject_ephemeral_volumes(pod_spec, [volume_info])
    instance.inject_ephemeral_volumes(pod_spec, [volume_info])

    assert pod_spec['spec']['volumes'] == [
        {
            'name': 'config',
            'configMap': {
                'name': 'config',
            },
        },
        {
            'name': 'scratch',
            'persistentVolumeClaim': {
                'claimName': 'scratch-pvc',
            },
        },
    ]
    assert pod_spec['spec']['containers'][0]['volumeMounts'] == [
        {
            'name': 'config',
            'mountPath': '/etc/config',
        },
        {
            'name': 'scratch',
            'mountPath': '/scratch',
        },
    ]


def test_out_of_cpus(monkeypatch):
    """Test to check if the error message is correct when there is only CPU resource shortage."""

    error_message = '0/7 nodes are available: 3 Insufficient cpu, 4 node(s) didn\'t match Pod\'s node affinity/selector. preemption: 0/7 nodes are available: 3 No preemption victims found for incoming pod, 4 Preemption is not helpful for scheduling.'

    namespace = 'test-namespace'
    context = 'test-context'

    new_node = mock.MagicMock()
    new_node.metadata = mock.MagicMock()
    new_node.metadata.name = 'test-node'
    new_node.status = mock.MagicMock()
    new_node.status.phase = 'Pending'
    new_node.status.conditions = [mock.MagicMock()]
    new_node.status.conditions[0].type = 'Ready'
    new_node.status.conditions[0].status = 'False'
    new_node.status.conditions[0].reason = 'InsufficientCPU'
    new_node.status.conditions[0].message = error_message

    read_namespaced_pod_mock = mock.MagicMock()
    read_namespaced_pod_mock.status.phase = 'Pending'
    # Not being deleted. Set explicitly: an auto-created truthy MagicMock
    # attribute would make the lookup report the pod as deleted instead of
    # looking at why it is unschedulable.
    read_namespaced_pod_mock.metadata.deletion_timestamp = None
    read_namespaced_pod_mock.spec.node_selector = None

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_pod.return_value = read_namespaced_pod_mock

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    test_event = mock.MagicMock()
    test_event.metadata = mock.MagicMock()
    test_event.metadata.creation_timestamp = '2021-01-01T00:00:00Z'
    test_event.reason = 'FailedScheduling'
    test_event.message = error_message

    events_mock = mock.MagicMock()
    events_mock.items = [test_event]

    core_api_mock.list_namespaced_event.return_value = events_mock

    error_output = []

    def mock_warning(msg, *args, **kwargs):
        if args:
            msg = msg % args
        error_output.append(msg)

    monkeypatch.setattr(logger, 'error', mock_warning)

    with pytest.raises(config_lib.KubernetesError) as e:
        instance._raise_pod_scheduling_errors(namespace, context, [new_node])

    error_output = error_output[0].split('\n')
    error_output = _remove_colorama_escape_codes(error_output)

    assert error_output[0] == '⨯ Insufficient resource capacity on the cluster:'
    assert error_output[
        1] == '└── Cluster does not have sufficient CPUs for your request: Run \'kubectl get nodes -o custom-columns=NAME:.metadata.name,CPU:.status.allocatable.cpu\' to check the available CPUs on the node.'

    assert len(error_output) == 2


def test_out_of_gpus(monkeypatch):
    """Test to check if the error message is correct when there is only GPU resource shortage."""

    error_message = '0/7 nodes are available: 3 Insufficient nvidia.com/gpu, 4 node(s) didn\'t match Pod\'s node affinity/selector. preemption: 0/7 nodes are available: 3 No preemption victims found for incoming pod, 4 Preemption is not helpful for scheduling.'

    namespace = 'test-namespace'
    context = 'test-context'

    new_node = mock.MagicMock()
    new_node.metadata = mock.MagicMock()
    new_node.metadata.name = 'test-node'
    new_node.status = mock.MagicMock()
    new_node.status.phase = 'Pending'
    new_node.status.conditions = [mock.MagicMock()]
    new_node.status.conditions[0].type = 'Ready'
    new_node.status.conditions[0].status = 'False'
    new_node.status.conditions[0].reason = 'InsufficientCPU'
    new_node.status.conditions[0].message = error_message

    read_namespaced_pod_mock = mock.MagicMock()
    read_namespaced_pod_mock.status.phase = 'Pending'
    # Not being deleted. Set explicitly: an auto-created truthy MagicMock
    # attribute would make the lookup report the pod as deleted instead of
    # looking at why it is unschedulable.
    read_namespaced_pod_mock.metadata.deletion_timestamp = None
    read_namespaced_pod_mock.spec.node_selector = None

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_pod.return_value = read_namespaced_pod_mock

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    test_event = mock.MagicMock()
    test_event.metadata = mock.MagicMock()
    test_event.metadata.creation_timestamp = '2021-01-01T00:00:00Z'
    test_event.reason = 'FailedScheduling'
    test_event.message = error_message

    events_mock = mock.MagicMock()
    events_mock.items = [test_event]

    core_api_mock.list_namespaced_event.return_value = events_mock

    error_output = []

    def mock_warning(msg, *args, **kwargs):
        if args:
            msg = msg % args
        error_output.append(msg)

    monkeypatch.setattr(logger, 'error', mock_warning)

    with pytest.raises(config_lib.KubernetesError) as e:
        instance._raise_pod_scheduling_errors(namespace, context, [new_node])

    error_output = error_output[0].split('\n')
    # Remove any colorama escape codes
    error_output = _remove_colorama_escape_codes(error_output)

    assert error_output[0] == '⨯ Insufficient resource capacity on the cluster:'
    assert error_output[
        1] == '└── Cluster does not have sufficient GPUs for your request: Run \'sky gpus list --infra kubernetes\' to see the available GPUs.'

    assert len(error_output) == 2


def test_out_of_both_cpus_and_gpus(monkeypatch):
    error_message = '0/7 nodes are available: 3 Insufficient cpu, 3 Insufficient nvidia.com/gpu, 4 node(s) didn\'t match Pod\'s node affinity/selector. preemption: 0/7 nodes are available: 3 No preemption victims found for incoming pod, 4 Preemption is not helpful for scheduling.'

    namespace = 'test-namespace'
    context = 'test-context'

    new_node = mock.MagicMock()
    new_node.metadata = mock.MagicMock()
    new_node.metadata.name = 'test-node'
    new_node.status = mock.MagicMock()
    new_node.status.phase = 'Pending'
    new_node.status.conditions = [mock.MagicMock()]
    new_node.status.conditions[0].type = 'Ready'
    new_node.status.conditions[0].status = 'False'
    new_node.status.conditions[0].reason = 'InsufficientCPU'
    new_node.status.conditions[0].message = error_message

    read_namespaced_pod_mock = mock.MagicMock()
    read_namespaced_pod_mock.status.phase = 'Pending'
    # Not being deleted. Set explicitly: an auto-created truthy MagicMock
    # attribute would make the lookup report the pod as deleted instead of
    # looking at why it is unschedulable.
    read_namespaced_pod_mock.metadata.deletion_timestamp = None
    read_namespaced_pod_mock.spec.node_selector = None

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_pod.return_value = read_namespaced_pod_mock

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    test_event = mock.MagicMock()
    test_event.metadata = mock.MagicMock()
    test_event.metadata.creation_timestamp = '2021-01-01T00:00:00Z'
    test_event.reason = 'FailedScheduling'
    test_event.message = error_message

    events_mock = mock.MagicMock()
    events_mock.items = [test_event]

    core_api_mock.list_namespaced_event.return_value = events_mock

    error_output = []

    def mock_warning(msg, *args, **kwargs):
        if args:
            msg = msg % args
        error_output.append(msg)

    monkeypatch.setattr(logger, 'error', mock_warning)

    with pytest.raises(config_lib.KubernetesError) as e:
        instance._raise_pod_scheduling_errors(namespace, context, [new_node])

    error_output = error_output[0].split('\n')
    # Remove any colorama escape codes
    error_output = _remove_colorama_escape_codes(error_output)

    assert error_output[0] == '⨯ Insufficient resource capacity on the cluster:'
    assert error_output[
        1] == '├── Cluster does not have sufficient CPUs for your request: Run \'kubectl get nodes -o custom-columns=NAME:.metadata.name,CPU:.status.allocatable.cpu\' to check the available CPUs on the node.'
    assert error_output[
        2] == '└── Cluster does not have sufficient GPUs for your request: Run \'sky gpus list --infra kubernetes\' to see the available GPUs.'

    assert len(error_output) == 3


def test_out_of_gpus_and_node_selector_failed(monkeypatch):
    """Test to check if the error message is correct when there is GPU resource

    shortage and node selector failed to match.
    """

    error_message = '0/7 nodes are available: 3 Insufficient nvidia.com/gpu, 4 node(s) didn\'t match Pod\'s node affinity/selector. preemption: 0/7 nodes are available: 3 No preemption victims found for incoming pod, 4 Preemption is not helpful for scheduling.'

    namespace = 'test-namespace'
    context = 'test-context'

    new_node = mock.MagicMock()
    new_node.metadata = mock.MagicMock()
    new_node.metadata.name = 'test-node'
    new_node.status = mock.MagicMock()
    new_node.status.phase = 'Pending'
    new_node.status.conditions = [mock.MagicMock()]
    new_node.status.conditions[0].type = 'Ready'
    new_node.status.conditions[0].status = 'False'
    new_node.status.conditions[0].reason = 'InsufficientCPU'
    new_node.status.conditions[0].message = error_message

    read_namespaced_pod_mock = mock.MagicMock()
    read_namespaced_pod_mock.status.phase = 'Pending'
    # Not being deleted. Set explicitly: an auto-created truthy MagicMock
    # attribute would make the lookup report the pod as deleted instead of
    # looking at why it is unschedulable.
    read_namespaced_pod_mock.metadata.deletion_timestamp = None
    read_namespaced_pod_mock.spec.node_selector = {
        'cloud.google.com/gke-accelerator': 'nvidia-tesla-a100'
    }

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_pod.return_value = read_namespaced_pod_mock

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    test_event = mock.MagicMock()
    test_event.metadata = mock.MagicMock()
    test_event.metadata.creation_timestamp = '2021-01-01T00:00:00Z'
    test_event.reason = 'FailedScheduling'
    test_event.message = error_message

    events_mock = mock.MagicMock()
    events_mock.items = [test_event]

    core_api_mock.list_namespaced_event.return_value = events_mock

    error_output = []

    def mock_warning(msg, *args, **kwargs):
        if args:
            msg = msg % args
        error_output.append(msg)

    monkeypatch.setattr(logger, 'error', mock_warning)

    with pytest.raises(config_lib.KubernetesError) as e:
        instance._raise_pod_scheduling_errors(namespace, context, [new_node])

    error_output = error_output[0].split('\n')
    # Remove any colorama escape codes
    error_output = _remove_colorama_escape_codes(error_output)

    assert error_output[0] == '⨯ Insufficient resource capacity on the cluster:'
    assert error_output[
        1] == '└── Cluster does not have sufficient GPUs for your request: Run \'sky gpus list --infra kubernetes\' to see the available GPUs. Verify if any node matching label nvidia-tesla-a100 and sufficient resource nvidia.com/gpu is available in the cluster.'

    assert len(error_output) == 2


def test_out_of_memory(monkeypatch):
    """Test to check if the error message is correct when there is only CPU resource shortage."""

    error_message = '0/7 nodes are available: 3 Insufficient memory, 4 node(s) didn\'t match Pod\'s node affinity/selector. preemption: 0/7 nodes are available: 3 No preemption victims found for incoming pod, 4 Preemption is not helpful for scheduling.'

    namespace = 'test-namespace'
    context = 'test-context'

    new_node = mock.MagicMock()
    new_node.metadata = mock.MagicMock()
    new_node.metadata.name = 'test-node'
    new_node.status = mock.MagicMock()
    new_node.status.phase = 'Pending'
    new_node.status.conditions = [mock.MagicMock()]
    new_node.status.conditions[0].type = 'Ready'
    new_node.status.conditions[0].status = 'False'
    new_node.status.conditions[0].reason = 'InsufficientCPU'
    new_node.status.conditions[0].message = error_message

    read_namespaced_pod_mock = mock.MagicMock()
    read_namespaced_pod_mock.status.phase = 'Pending'
    # Not being deleted. Set explicitly: an auto-created truthy MagicMock
    # attribute would make the lookup report the pod as deleted instead of
    # looking at why it is unschedulable.
    read_namespaced_pod_mock.metadata.deletion_timestamp = None
    read_namespaced_pod_mock.spec.node_selector = None

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_pod.return_value = read_namespaced_pod_mock

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    test_event = mock.MagicMock()
    test_event.metadata = mock.MagicMock()
    test_event.metadata.creation_timestamp = '2021-01-01T00:00:00Z'
    test_event.reason = 'FailedScheduling'
    test_event.message = error_message

    events_mock = mock.MagicMock()
    events_mock.items = [test_event]

    core_api_mock.list_namespaced_event.return_value = events_mock

    error_output = []

    def mock_warning(msg, *args, **kwargs):
        if args:
            msg = msg % args
        error_output.append(msg)

    monkeypatch.setattr(logger, 'error', mock_warning)

    with pytest.raises(config_lib.KubernetesError) as e:
        instance._raise_pod_scheduling_errors(namespace, context, [new_node])

    error_output = error_output[0].split('\n')
    error_output = _remove_colorama_escape_codes(error_output)

    assert error_output[0] == '⨯ Insufficient resource capacity on the cluster:'
    assert error_output[
        1] == '└── Cluster does not have sufficient Memory for your request: Run \'kubectl get nodes -o custom-columns=NAME:.metadata.name,MEMORY:.status.allocatable.memory\' to check the available memory on the node.'

    assert len(error_output) == 2


def test_insufficient_resources_msg(monkeypatch):
    """Test to check if the error message is correct when there is only CPU resource shortage."""

    monkeypatch.setattr(
        cloud_vm_ray_backend.RetryingVmProvisioner,
        '__init__',
        lambda *args, **kwargs: None,
    )

    retrying_vm_prosioner = cloud_vm_ray_backend.RetryingVmProvisioner(
        log_dir=None,
        dag=None,
        optimize_target=None,
        requested_features=None,
        local_wheel_path=None,
        wheel_hash=None,
    )

    zone = "Test Zone"
    region = "Test Region"
    cloud = "Test Cloud"
    requested_resources = mock.MagicMock()
    insufficient_resources = mock.MagicMock()

    to_provision = mock.MagicMock()
    to_provision.zone = zone
    to_provision.region = region
    to_provision.cloud = cloud

    num_cpus = 10
    num_memory = 10
    requested_resources = resources.Resources(cpus=num_cpus, memory=num_memory)
    insufficient_resources = ["CPUs", "Memory"]

    ssh_cloud = mock.MagicMock()
    ssh_cloud.is_same_cloud = mock.MagicMock()
    ssh_cloud.is_same_cloud.return_value = False

    monkeypatch.setattr(clouds, 'SSH', lambda *args, **kwargs: ssh_cloud)

    kubernetes_cloud = mock.MagicMock()
    kubernetes_cloud.is_same_cloud = mock.MagicMock()
    kubernetes_cloud.is_same_cloud.return_value = True

    monkeypatch.setattr(clouds, 'Kubernetes',
                        lambda *args, **kwargs: kubernetes_cloud)

    requested_resources_str = f'{requested_resources}'
    assert (
        retrying_vm_prosioner._insufficient_resources_msg(
            to_provision, requested_resources, insufficient_resources) ==
        f'Failed to acquire resources (CPUs, Memory) in {zone} for {requested_resources_str}. '
    )

    assert (
        retrying_vm_prosioner._insufficient_resources_msg(
            to_provision, requested_resources, None) ==
        f'Failed to acquire resources in {zone} for {requested_resources_str}. '
    )

    to_provision.zone = None
    assert (
        retrying_vm_prosioner._insufficient_resources_msg(
            to_provision, requested_resources, insufficient_resources) ==
        f'Failed to acquire resources (CPUs, Memory) in context {region} for {requested_resources_str}. '
    )


def test_pod_termination_reason_start_error(monkeypatch):
    """Test _get_pod_termination_reason with StartError (like busybox).

    Pod is in Failed state with container terminated due to StartError.
    """
    import datetime

    now = datetime.datetime(2025, 1, 1, 0, 0, 0)

    pod = mock.MagicMock()
    pod.metadata.name = 'test-pod'
    pod.status.start_time = now
    pod.status.reason = None
    pod.status.message = None

    # Ready condition showing PodFailed
    ready_condition = mock.MagicMock()
    ready_condition.type = 'Ready'
    ready_condition.reason = 'PodFailed'
    ready_condition.message = ''
    ready_condition.last_transition_time = now

    pod.status.conditions = [ready_condition]

    # Container with StartError
    container_status = mock.MagicMock()
    container_status.name = 'ray-node'
    container_status.state.terminated = mock.MagicMock()
    container_status.state.terminated.exit_code = 128
    container_status.state.terminated.reason = 'StartError'
    container_status.state.terminated.finished_at = now

    pod.status.container_statuses = [container_status]

    monkeypatch.setattr('sky.provision.kubernetes.instance.global_user_state',
                        mock.MagicMock())

    reason = instance._get_pod_termination_reason(pod, 'test-cluster')

    expected = ('Terminated unexpectedly.\n'
                'Last known state: PodFailed.\n'
                'Container errors: StartError')
    assert reason == expected


def test_pod_termination_reason_kueue_preemption(monkeypatch):
    """Test _get_pod_termination_reason with Kueue preemption.

    Pod is being terminated by Kueue due to PodsReady timeout.
    Includes both the TerminationTarget condition (preemption) and
    Ready condition (container status), as seen in real API responses.
    """
    import datetime

    now = datetime.datetime(2025, 1, 1, 0, 0, 0)

    pod = mock.MagicMock()
    pod.metadata.name = 'test-pod'
    pod.status.start_time = now

    ready_condition = mock.MagicMock()
    ready_condition.type = 'Ready'
    ready_condition.reason = 'ContainersNotReady'
    ready_condition.message = 'containers with unready status: [ray-node]'
    ready_condition.last_transition_time = now

    # Taken from an actual Pod that got preempted by Kueue.
    termination_condition = mock.MagicMock()
    termination_condition.type = 'TerminationTarget'
    termination_condition.reason = 'WorkloadEvictedDueToPodsReadyTimeout'
    termination_condition.message = 'Exceeded the PodsReady timeout default/test-pod'
    termination_condition.last_transition_time = now

    pod.status.conditions = [ready_condition, termination_condition]

    # Container still creating (not terminated)
    container_status = mock.MagicMock()
    container_status.state.terminated = None
    pod.status.container_statuses = [container_status]

    monkeypatch.setattr('sky.provision.kubernetes.instance.global_user_state',
                        mock.MagicMock())

    reason = instance._get_pod_termination_reason(pod, 'test-cluster')

    expected = (
        'Preempted by Kueue: WorkloadEvictedDueToPodsReadyTimeout '
        '(Exceeded the PodsReady timeout default/test-pod).\n'
        'Last known state: ContainersNotReady (containers with unready status: [ray-node]).'
    )
    assert reason == expected


def test_pod_termination_reason_null_finished_at(monkeypatch):
    """Test _get_pod_termination_reason with null finished_at timestamp.

    When pods are in certain failed states (e.g., Unknown status due to
    ephemeral storage issues), terminated.finished_at can be None.
    This should not cause a TypeError.
    """
    import datetime

    now = datetime.datetime(2025, 1, 1, 0, 0, 0)

    pod = mock.MagicMock()
    pod.metadata.name = 'test-pod'
    pod.status.start_time = now
    pod.status.reason = None
    pod.status.message = None

    # Ready condition
    ready_condition = mock.MagicMock()
    ready_condition.type = 'Ready'
    ready_condition.reason = 'PodFailed'
    ready_condition.message = ''
    ready_condition.last_transition_time = now

    pod.status.conditions = [ready_condition]

    # Container with terminated state but null finished_at
    container_status = mock.MagicMock()
    container_status.name = 'ray-node'
    container_status.state.terminated = mock.MagicMock()
    container_status.state.terminated.exit_code = 137
    container_status.state.terminated.reason = 'Unknown'
    container_status.state.terminated.finished_at = None

    pod.status.container_statuses = [container_status]

    monkeypatch.setattr('sky.provision.kubernetes.instance.global_user_state',
                        mock.MagicMock())

    # Should not raise TypeError
    reason = instance._get_pod_termination_reason(pod, 'test-cluster')

    expected = ('Terminated unexpectedly.\n'
                'Last known state: PodFailed.\n'
                'Container errors: Unknown')
    assert reason == expected


def test_list_namespaced_pod_success(monkeypatch):
    """Test that list_namespaced_pod returns pods from the API response."""
    calls = []

    def list_objects(context, resource, *, convert, **kwargs):
        calls.append((context, resource, kwargs))
        return reads.ReadResult(items=[
            convert(item) for item in [{
                'metadata': {
                    'name': 'test-pod-1'
                },
                'status': {
                    'phase': 'Running'
                }
            }, {
                'metadata': {
                    'name': 'test-pod-2'
                },
                'status': {
                    'phase': 'Pending'
                }
            }]
        ],
                                resource_version='7',
                                staleness_seconds=0,
                                reason=reads.REASON_FRESH)

    monkeypatch.setattr(instance.reads, 'list_objects', list_objects)

    pods = instance.list_namespaced_pod(
        context='test-context',
        namespace='test-namespace',
        cluster_name_on_cloud='test-cluster',
        is_ssh=False,
        identity='Kubernetes cluster',
        label_selector='skypilot-cluster-name=test-cluster')

    assert calls == [('test-context', reads.PODS, {
        'namespace': 'test-namespace',
        'label_selector': 'skypilot-cluster-name=test-cluster',
        'consistency': reads.FRESH,
        'attempts': 1,
    })]
    assert len(pods) == 2
    assert pods[0].metadata.name == 'test-pod-1'
    assert pods[1].metadata.name == 'test-pod-2'
    assert pods[1].status.phase == 'Pending'


def test_query_instances_uses_correct_label_selector(monkeypatch):
    """Test that query_instances uses constants.TAG_SKYPILOT_CLUSTER_NAME."""
    from sky.provision import constants

    captured_label_selector = []

    def mock_list_namespaced_pod(context, namespace, cluster_name_on_cloud,
                                 is_ssh, identity, label_selector, **kwargs):
        captured_label_selector.append(label_selector)
        mock_pod = mock.MagicMock()
        mock_pod.metadata.name = 'test-pod'
        mock_pod.status.phase = 'Running'
        return [mock_pod]

    monkeypatch.setattr('sky.provision.kubernetes.instance.list_namespaced_pod',
                        mock_list_namespaced_pod)
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_namespace_from_config',
        lambda *args: 'default')
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_context_from_config',
        lambda *args: 'test-context')

    instance.query_instances(cluster_name='test-cluster',
                             cluster_name_on_cloud='test-cluster-on-cloud',
                             provider_config={'namespace': 'default'},
                             retry_if_missing=False)

    # Verify the label selector was constructed correctly
    expected_label = f'{constants.TAG_SKYPILOT_CLUSTER_NAME}=test-cluster-on-cloud'
    assert captured_label_selector[0] == expected_label


def test_query_instances_retry_if_missing(monkeypatch):
    """Test that query_instances retries when retry_if_missing=True and pods are empty."""
    call_count = [0]

    def mock_list_namespaced_pod(*args, **kwargs):
        call_count[0] += 1
        # Return empty on first call, non-empty on second
        if call_count[0] == 1:
            return []
        else:
            mock_pod = mock.MagicMock()
            mock_pod.metadata.name = 'test-pod'
            mock_pod.status.phase = 'Running'
            return [mock_pod]

    monkeypatch.setattr('sky.provision.kubernetes.instance.list_namespaced_pod',
                        mock_list_namespaced_pod)
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_namespace_from_config',
        lambda *args: 'default')
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_context_from_config',
        lambda *args: 'test-context')
    # Mock time.sleep to speed up test
    monkeypatch.setattr('time.sleep', lambda *args: None)

    result = instance.query_instances(
        cluster_name='test-cluster',
        cluster_name_on_cloud='test-cluster-on-cloud',
        provider_config={'namespace': 'default'},
        retry_if_missing=True)

    # Should have retried once
    assert call_count[0] == 2
    assert len(result) == 1


def test_query_instances_retry_exhausted(monkeypatch):
    """Test that query_instances stops after max retries and returns empty dict."""
    call_count = [0]

    def mock_list_namespaced_pod(*args, **kwargs):
        call_count[0] += 1
        # Always return empty to exhaust retries
        return []

    monkeypatch.setattr('sky.provision.kubernetes.instance.list_namespaced_pod',
                        mock_list_namespaced_pod)
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_namespace_from_config',
        lambda *args: 'default')
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_context_from_config',
        lambda *args: 'test-context')
    # Mock time.sleep to speed up test
    monkeypatch.setattr('time.sleep', lambda *args: None)

    result = instance.query_instances(
        cluster_name='test-cluster',
        cluster_name_on_cloud='test-cluster-on-cloud',
        provider_config={'namespace': 'default'},
        retry_if_missing=True)

    # Should have called 1 (initial) + _MAX_QUERY_INSTANCES_RETRIES times
    assert call_count[0] == 1 + instance._MAX_QUERY_INSTANCES_RETRIES
    # Should return empty dict when no pods found
    assert result == {}


def test_get_pvc_binding_status_no_volumes(monkeypatch):
    """Test _get_pvc_binding_status with no volumes."""
    pod = mock.MagicMock()
    pod.spec.volumes = None

    result = instance._get_pvc_binding_status('test-namespace', 'test-context',
                                              pod)
    assert result is None


def test_get_pvc_binding_status_no_pvc(monkeypatch):
    """Test _get_pvc_binding_status with volumes but no PVC."""
    pod = mock.MagicMock()
    volume = mock.MagicMock()
    volume.persistent_volume_claim = None
    pod.spec.volumes = [volume]

    result = instance._get_pvc_binding_status('test-namespace', 'test-context',
                                              pod)
    assert result is None


def test_get_pvc_binding_status_bound_pvc(monkeypatch):
    """Test _get_pvc_binding_status with a bound PVC."""
    pod = mock.MagicMock()
    pvc_claim = mock.MagicMock()
    pvc_claim.claim_name = 'test-pvc'
    volume = mock.MagicMock()
    volume.persistent_volume_claim = pvc_claim
    pod.spec.volumes = [volume]

    # Mock the PVC as bound
    pvc = mock.MagicMock()
    pvc.status.phase = 'Bound'

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_persistent_volume_claim.return_value = pvc

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    result = instance._get_pvc_binding_status('test-namespace', 'test-context',
                                              pod)
    assert result is None


def test_get_pvc_binding_status_pending_pvc(monkeypatch):
    """Test _get_pvc_binding_status with a pending PVC."""
    pod = mock.MagicMock()
    pvc_claim = mock.MagicMock()
    pvc_claim.claim_name = 'test-pvc'
    volume = mock.MagicMock()
    volume.persistent_volume_claim = pvc_claim
    pod.spec.volumes = [volume]

    # Mock the PVC as pending
    pvc = mock.MagicMock()
    pvc.status.phase = 'Pending'

    # Mock the events for the PVC
    pvc_event = mock.MagicMock()
    pvc_event.type = 'Warning'
    pvc_event.reason = 'ProvisioningFailed'
    pvc_event.message = 'storageclass does not support ReadWriteMany'
    pvc_events = mock.MagicMock()
    pvc_events.items = [pvc_event]

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_persistent_volume_claim.return_value = pvc
    core_api_mock.list_namespaced_event.return_value = pvc_events

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    result = instance._get_pvc_binding_status('test-namespace', 'test-context',
                                              pod)
    assert result is not None
    assert 'test-pvc' in result
    assert 'Pending' in result
    assert 'ProvisioningFailed' in result
    assert 'storageclass does not support ReadWriteMany' in result
    assert 'kubectl describe pvc' in result
    assert 'test-namespace' in result


def test_raise_pod_scheduling_errors_real_pod(monkeypatch):
    """Generated models must preserve the scheduler's failure reason."""
    pod = k8s_client.V1Pod(
        metadata=k8s_client.V1ObjectMeta(name='pending-pod'),
        spec=k8s_client.V1PodSpec(
            containers=[k8s_client.V1Container(name='main', image='busybox')]),
        status=k8s_client.V1PodStatus(phase='Pending'))
    event_message = '0/1 nodes are available: 1 Insufficient nvidia.com/gpu.'
    event = k8s_client.CoreV1Event(metadata=k8s_client.V1ObjectMeta(
        name='scheduling-event',
        creation_timestamp=datetime.datetime.now(datetime.timezone.utc)),
                                   involved_object=k8s_client.V1ObjectReference(
                                       name='pending-pod', kind='Pod'),
                                   reason='FailedScheduling',
                                   message=event_message)
    core_api = mock.Mock()
    core_api.read_namespaced_pod.return_value = pod
    core_api.list_namespaced_event.return_value = k8s_client.CoreV1EventList(
        items=[event])
    monkeypatch.setattr(kubernetes, 'core_api', lambda *a, **k: core_api)
    monkeypatch.setattr(kubernetes_utils, 'get_gpu_resource_key',
                        lambda *a, **k: 'nvidia.com/gpu')

    with pytest.raises(config_lib.KubernetesError,
                       match='Insufficient nvidia.com/gpu'):
        instance._raise_pod_scheduling_errors('default', 'test-context', [pod])

    assert core_api.list_namespaced_event.call_args.kwargs[
        'field_selector'] == (
            'involvedObject.name=pending-pod,involvedObject.kind=Pod')


def test_raise_pod_scheduling_errors_pvc_unbound(monkeypatch):
    """Test that _raise_pod_scheduling_errors surfaces PVC binding issues."""
    error_message = '0/3 nodes are available: 3 pod has unbound immediate PersistentVolumeClaims.'

    namespace = 'test-namespace'
    context = 'test-context'

    new_node = mock.MagicMock()
    new_node.metadata = mock.MagicMock()
    new_node.metadata.name = 'test-node'
    new_node.status = mock.MagicMock()
    new_node.status.phase = 'Pending'

    # Mock the pod with a PVC
    pvc_claim = mock.MagicMock()
    pvc_claim.claim_name = 'test-pvc'
    volume = mock.MagicMock()
    volume.persistent_volume_claim = pvc_claim

    read_namespaced_pod_mock = mock.MagicMock()
    read_namespaced_pod_mock.status.phase = 'Pending'
    # Not being deleted. Set explicitly: an auto-created truthy MagicMock
    # attribute would make the lookup report the pod as deleted instead of
    # looking at why it is unschedulable.
    read_namespaced_pod_mock.metadata.deletion_timestamp = None
    read_namespaced_pod_mock.spec.node_selector = None
    read_namespaced_pod_mock.spec.volumes = [volume]

    # Mock the PVC as pending
    pvc = mock.MagicMock()
    pvc.status.phase = 'Pending'

    # Mock the events for the PVC
    pvc_event = mock.MagicMock()
    pvc_event.type = 'Warning'
    pvc_event.reason = 'ProvisioningFailed'
    pvc_event.message = 'storageclass does not support ReadWriteMany'
    pvc_events = mock.MagicMock()
    pvc_events.items = [pvc_event]

    # Mock the pod scheduling event
    test_event = mock.MagicMock()
    test_event.metadata = mock.MagicMock()
    test_event.metadata.creation_timestamp = '2021-01-01T00:00:00Z'
    test_event.reason = 'FailedScheduling'
    test_event.message = error_message

    events_mock = mock.MagicMock()
    events_mock.items = [test_event]

    core_api_mock = mock.MagicMock()
    core_api_mock.read_namespaced_pod.return_value = read_namespaced_pod_mock
    core_api_mock.read_namespaced_persistent_volume_claim.return_value = pvc
    core_api_mock.list_namespaced_event.side_effect = [events_mock, pvc_events]

    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *args, **kwargs: core_api_mock)

    with pytest.raises(config_lib.KubernetesError) as exc_info:
        instance._raise_pod_scheduling_errors(namespace, context, [new_node])

    error_str = str(exc_info.value)
    # Verify that PVC binding issue is mentioned in the error
    assert 'PVC binding issue' in error_str or 'unbound' in error_str
    assert 'test-pvc' in error_str or 'PersistentVolumeClaims' in error_str


# ---------- RBAC 409 Conflict Handling Tests ----------


class FakeApiException(Exception):
    """A real exception that mimics kubernetes.client.rest.ApiException."""

    def __init__(self, status, reason='', body=''):
        super().__init__(status, reason, body)
        self.status = status
        self.reason = reason
        self.body = body


def _make_api_exception(status, reason='', body=''):
    """Create a fake Kubernetes ApiException with the given status code."""
    return FakeApiException(status, reason, body)


def _make_provider_config_for_rbac():
    """Return a minimal provider_config with all RBAC fields populated."""
    return {
        'autoscaler_service_account': {
            'metadata': {
                'name': 'skypilot-service-account',
                'namespace': 'default',
            },
        },
        'autoscaler_role': {
            'metadata': {
                'name': 'skypilot-service-account-role',
                'namespace': 'default',
            },
            'rules': [{
                'apiGroups': [''],
                'resources': ['pods'],
                'verbs': ['get', 'list'],
            }],
        },
        'autoscaler_role_binding': {
            'metadata': {
                'name': 'skypilot-service-account-role-binding',
                'namespace': 'default',
            },
            'roleRef': {
                'apiGroup': 'rbac.authorization.k8s.io',
                'kind': 'Role',
                'name': 'skypilot-service-account-role',
            },
            'subjects': [{
                'kind': 'ServiceAccount',
                'name': 'skypilot-service-account',
                'namespace': 'default',
            }],
        },
        'autoscaler_cluster_role': {
            'metadata': {
                'name': 'skypilot-service-account-cluster-role',
                'namespace': 'default',
            },
            'rules': [{
                'apiGroups': [''],
                'resources': ['nodes'],
                'verbs': ['get', 'list'],
            }],
        },
        'autoscaler_cluster_role_binding': {
            'metadata': {
                'name': 'skypilot-service-account-cluster-role-binding',
                'namespace': 'default',
            },
            'roleRef': {
                'apiGroup': 'rbac.authorization.k8s.io',
                'kind': 'ClusterRole',
                'name': 'skypilot-service-account-cluster-role',
            },
            'subjects': [{
                'kind': 'ServiceAccount',
                'name': 'skypilot-service-account',
                'namespace': 'default',
            }],
        },
    }


def _policy_rule(verbs, resources, groups=('',)):
    """A rule shaped like the API client returns, not a placeholder string."""
    return mock.Mock(api_groups=list(groups),
                     resources=list(resources),
                     verbs=list(verbs))


class TestRbac409ConflictHandling:
    """Tests that RBAC resource creation handles 409 Conflict gracefully.

    When two concurrent cluster launches both find RBAC resources missing
    and try to create them, the second one gets a 409 Conflict. The fix
    catches this, re-reads the resource, and falls through to compare/patch
    (upsert semantics).
    """

    @staticmethod
    def _make_existing_role(rules):
        """Create a mock existing role with the given rules."""
        existing = mock.MagicMock()
        existing.rules = rules
        return existing

    @staticmethod
    def _make_existing_binding(role_ref, subjects):
        """Create a mock existing binding with the given role_ref/subjects."""
        existing = mock.MagicMock()
        existing.role_ref = role_ref
        existing.subjects = subjects
        return existing

    def test_service_account_409_handled(self, monkeypatch):
        """Test 409 on create_namespaced_service_account re-reads and succeeds.
        """
        api_exc = _make_api_exception(409, 'Conflict')
        existing_sa = mock.MagicMock()

        core_api_mock = mock.MagicMock()
        # First list returns empty -> "not found", second list (after 409)
        # returns the concurrently-created resource.
        core_api_mock.list_namespaced_service_account.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_sa]),
        ]
        core_api_mock.create_namespaced_service_account.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *args, **kwargs: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        provider_config = _make_provider_config_for_rbac()
        # Should not raise
        config_lib._configure_autoscaler_service_account(
            'default', None, provider_config)

    def test_service_account_other_error_raised(self, monkeypatch):
        """Test that non-409 errors are still raised."""
        api_exc = _make_api_exception(500, 'Internal Server Error')

        core_api_mock = mock.MagicMock()
        core_api_mock.list_namespaced_service_account.return_value = (
            mock.MagicMock(items=[]))
        core_api_mock.create_namespaced_service_account.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *args, **kwargs: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: FakeApiException)

        provider_config = _make_provider_config_for_rbac()
        with pytest.raises(FakeApiException):
            config_lib._configure_autoscaler_service_account(
                'default', None, provider_config)

    def test_role_409_handled(self, monkeypatch):
        """Test 409 on create_namespaced_role re-reads and succeeds."""
        from sky.provision.kubernetes import utils as kubernetes_utils

        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        # Build the expected k8s role object so we can match its rules.
        new_role = kubernetes_utils.dict_to_k8s_object(
            provider_config['autoscaler_role'], 'V1Role')
        existing_role = self._make_existing_role(new_role.rules)

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_namespaced_role.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_role]),
        ]
        auth_api_mock.create_namespaced_role.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_role('default', None, provider_config,
                                              'autoscaler_role')
        # Rules match, so patch should NOT be called.
        auth_api_mock.patch_namespaced_role.assert_not_called()

    def test_role_409_then_patch(self, monkeypatch):
        """Test 409 on create_namespaced_role re-reads and patches when rules
        differ."""
        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        # Existing role has different rules than what we want.
        existing_role = self._make_existing_role(
            rules=[_policy_rule(['get'], ['pods'])])

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_namespaced_role.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_role]),
        ]
        auth_api_mock.create_namespaced_role.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_role('default', None, provider_config,
                                              'autoscaler_role')
        # Rules differ, so patch SHOULD be called.
        auth_api_mock.patch_namespaced_role.assert_called_once()

    def test_role_binding_409_handled(self, monkeypatch):
        """Test 409 on create_namespaced_role_binding re-reads and succeeds."""
        from sky.provision.kubernetes import utils as kubernetes_utils

        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        new_rb = kubernetes_utils.dict_to_k8s_object(
            provider_config['autoscaler_role_binding'], 'V1RoleBinding')
        existing_rb = self._make_existing_binding(new_rb.role_ref,
                                                  new_rb.subjects)

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_namespaced_role_binding.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_rb]),
        ]
        auth_api_mock.create_namespaced_role_binding.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_role_binding(
            'default', None, provider_config, 'autoscaler_role_binding')
        auth_api_mock.patch_namespaced_role_binding.assert_not_called()

    def test_role_binding_409_then_patch(self, monkeypatch):
        """Test 409 on create_namespaced_role_binding re-reads and patches when
        binding differs."""
        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        # Existing binding has different subjects.
        existing_rb = self._make_existing_binding(role_ref='stale-role-ref',
                                                  subjects=['stale-subject'])

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_namespaced_role_binding.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_rb]),
        ]
        auth_api_mock.create_namespaced_role_binding.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_role_binding(
            'default', None, provider_config, 'autoscaler_role_binding')
        auth_api_mock.patch_namespaced_role_binding.assert_called_once()

    def test_cluster_role_409_handled(self, monkeypatch):
        """Test 409 on create_cluster_role re-reads and succeeds."""
        from sky.provision.kubernetes import utils as kubernetes_utils

        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        new_cr = kubernetes_utils.dict_to_k8s_object(
            provider_config['autoscaler_cluster_role'], 'V1ClusterRole')
        existing_cr = self._make_existing_role(new_cr.rules)

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_cluster_role.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_cr]),
        ]
        auth_api_mock.create_cluster_role.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_cluster_role('default', None,
                                                      provider_config)
        auth_api_mock.patch_cluster_role.assert_not_called()

    def test_cluster_role_409_then_patch(self, monkeypatch):
        """Test 409 on create_cluster_role re-reads and patches when rules
        differ."""
        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        existing_cr = self._make_existing_role(
            rules=[_policy_rule(['get'], ['pods'])])

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_cluster_role.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_cr]),
        ]
        auth_api_mock.create_cluster_role.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_cluster_role('default', None,
                                                      provider_config)
        auth_api_mock.patch_cluster_role.assert_called_once()

    def test_cluster_role_binding_409_handled(self, monkeypatch):
        """Test 409 on create_cluster_role_binding re-reads and succeeds."""
        from sky.provision.kubernetes import utils as kubernetes_utils

        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        new_binding = kubernetes_utils.dict_to_k8s_object(
            provider_config['autoscaler_cluster_role_binding'],
            'V1ClusterRoleBinding')
        existing_binding = self._make_existing_binding(new_binding.role_ref,
                                                       new_binding.subjects)

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_cluster_role_binding.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_binding]),
        ]
        auth_api_mock.create_cluster_role_binding.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_cluster_role_binding(
            'default', None, provider_config)
        auth_api_mock.patch_cluster_role_binding.assert_not_called()

    def test_cluster_role_binding_409_then_patch(self, monkeypatch):
        """Test 409 on create_cluster_role_binding re-reads and patches when
        binding differs."""
        api_exc = _make_api_exception(409, 'Conflict')
        provider_config = _make_provider_config_for_rbac()

        existing_binding = self._make_existing_binding(
            role_ref='stale-role-ref', subjects=['stale-subject'])

        auth_api_mock = mock.MagicMock()
        auth_api_mock.list_cluster_role_binding.side_effect = [
            mock.MagicMock(items=[]),
            mock.MagicMock(items=[existing_binding]),
        ]
        auth_api_mock.create_cluster_role_binding.side_effect = api_exc

        monkeypatch.setattr('sky.adaptors.kubernetes.auth_api',
                            lambda *args, **kwargs: auth_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *args, **kwargs: type(api_exc))

        config_lib._configure_autoscaler_cluster_role_binding(
            'default', None, provider_config)
        auth_api_mock.patch_cluster_role_binding.assert_called_once()


class TestRuntimeClassOverride:
    """Tests for runtimeClassName override behavior in GPU pod specs.

    When nvidia runtime exists and GPU pods are requested, SkyPilot
    auto-sets runtimeClassName to 'nvidia'. pod_config should be able
    to override or remove this setting.
    """

    @staticmethod
    def _apply_runtime_class_logic(pod_spec, nvidia_runtime_exists,
                                   needs_gpus_nvidia):
        """Replicates the runtimeClassName logic from _create_pods."""
        if nvidia_runtime_exists and needs_gpus_nvidia:
            if 'runtimeClassName' not in pod_spec['spec']:
                pod_spec['spec']['runtimeClassName'] = 'nvidia'
            elif not pod_spec['spec']['runtimeClassName']:
                del pod_spec['spec']['runtimeClassName']

    def test_default_sets_nvidia_runtime(self):
        """No runtimeClassName in pod_config -> auto-set to 'nvidia'."""
        pod_spec = {'spec': {'containers': [{}]}}
        self._apply_runtime_class_logic(pod_spec,
                                        nvidia_runtime_exists=True,
                                        needs_gpus_nvidia=True)
        assert pod_spec['spec']['runtimeClassName'] == 'nvidia'

    def test_pod_config_overrides_runtime(self):
        """pod_config sets a custom runtimeClassName -> respected."""
        pod_spec = {'spec': {'containers': [{}], 'runtimeClassName': 'custom'}}
        self._apply_runtime_class_logic(pod_spec,
                                        nvidia_runtime_exists=True,
                                        needs_gpus_nvidia=True)
        assert pod_spec['spec']['runtimeClassName'] == 'custom'

    def test_pod_config_null_removes_runtime(self):
        """pod_config sets runtimeClassName to None -> field removed."""
        pod_spec = {'spec': {'containers': [{}], 'runtimeClassName': None}}
        self._apply_runtime_class_logic(pod_spec,
                                        nvidia_runtime_exists=True,
                                        needs_gpus_nvidia=True)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_pod_config_empty_string_removes_runtime(self):
        """pod_config sets runtimeClassName to '' -> field removed."""
        pod_spec = {'spec': {'containers': [{}], 'runtimeClassName': ''}}
        self._apply_runtime_class_logic(pod_spec,
                                        nvidia_runtime_exists=True,
                                        needs_gpus_nvidia=True)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_no_nvidia_runtime_no_change(self):
        """nvidia runtime doesn't exist -> no runtimeClassName set."""
        pod_spec = {'spec': {'containers': [{}]}}
        self._apply_runtime_class_logic(pod_spec,
                                        nvidia_runtime_exists=False,
                                        needs_gpus_nvidia=True)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_no_gpu_no_change(self):
        """No GPU requested -> no runtimeClassName set."""
        pod_spec = {'spec': {'containers': [{}]}}
        self._apply_runtime_class_logic(pod_spec,
                                        nvidia_runtime_exists=True,
                                        needs_gpus_nvidia=False)
        assert 'runtimeClassName' not in pod_spec['spec']


class TestWaitForPodsToScheduleAutoscaleTimeout:
    """Tests for the autoscaler-aware timeout extension in
    _wait_for_pods_to_schedule.

    The production bug: when an autoscaler is configured, node scale-up can
    take 10+ minutes, but the default provision_timeout (10s) is tuned for
    normal scheduling latency. Tests verify that once autoscaling is
    detected, the deadline is extended from the detection moment.
    """

    class _FakeClock:
        """Deterministic clock that advances only when sleep() is called.

        Replaces time.time()/time.sleep() in the instance module so the
        while loop in _wait_for_pods_to_schedule is driven by simulated
        time rather than wall-clock time.
        """

        def __init__(self):
            self.now = 0.0

        def time(self):
            return self.now

        def sleep(self, secs):
            self.now += secs

    @staticmethod
    def _make_node(name: str, cluster_name_on_cloud: str):
        """Build a mock new_node (used to derive expected pod names)."""
        from sky.provision import constants as prov_constants
        node = mock.MagicMock()
        node.metadata.name = name
        node.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud
        }
        return node

    @staticmethod
    def _make_pending_pod(name: str, cluster_name_on_cloud: str):
        """Build a pod that is Pending and not yet bound by the scheduler.

        This represents a pod that has not yet been scheduled — no
        spec.node_name and no PodScheduled=True condition — so the loop
        should keep waiting for it (and eventually time out).
        """
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud
        }
        pod.status.phase = 'Pending'
        pod.status.container_statuses = None
        # The scheduler has not bound this pod: no node assignment and no
        # PodScheduled=True condition. Set explicitly so the MagicMock does
        # not auto-create truthy attributes that _pod_is_scheduled would
        # misread as "bound". Similarly, no scheduling gates — an
        # auto-created truthy attribute would make the wait loop treat the
        # pod as queue-gated.
        pod.spec.node_name = None
        pod.spec.scheduling_gates = None
        pod.status.conditions = []
        # Not being deleted. Set explicitly: an auto-created truthy
        # MagicMock attribute would make the wait loop treat the pod as
        # deleted and fail the launch fast.
        pod.metadata.deletion_timestamp = None
        return pod

    def _setup(self, monkeypatch, autoscaler_type, autoscale_detected):
        """Wire up all mocks. Returns (clock, raise_errors_mock)."""

        # 1. Config lookup — return the autoscaler type when asked.
        def mock_config(cloud, region, keys, default_value=None, **kwargs):
            if keys == ('autoscaler',):
                return autoscaler_type
            return default_value

        monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                            mock_config)

        # 2. k8s core API — always return the same pending pod.
        cluster_name_on_cloud = 'my-cluster'
        pod = self._make_pending_pod('pod-0', cluster_name_on_cloud)
        pods_list = mock.MagicMock()
        pods_list.items = [pod]
        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.return_value = pods_list
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        # 3. Autoscale detection — return caller-supplied flag.
        monkeypatch.setattr(instance, '_cluster_had_autoscale_event',
                            lambda *a, **kw: autoscale_detected)
        monkeypatch.setattr(instance, '_cluster_maybe_autoscaling',
                            lambda *a, **kw: autoscale_detected)

        # 4. Replace the slow error-surfacing path with a simple marker
        #    so we can cheaply detect that the timeout path fired.
        raise_errors = mock.MagicMock(
            side_effect=config_lib.KubernetesError('simulated-timeout'))
        monkeypatch.setattr(instance, '_raise_pod_scheduling_errors',
                            raise_errors)

        # 5. Deterministic clock — advances only via sleep().
        clock = self._FakeClock()
        monkeypatch.setattr(instance.time, 'time', clock.time)
        monkeypatch.setattr(instance.time, 'sleep', clock.sleep)

        # 6. No-op spinner update to avoid rich_utils side effects.
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)

        return clock, raise_errors, cluster_name_on_cloud

    def test_timeout_fires_without_autoscaler(self, monkeypatch):
        """Without any autoscaler configured, the original timeout is
        enforced — the function should exit the loop and raise once the
        user-specified timeout elapses."""
        _, raise_errors, cluster_name_on_cloud = self._setup(
            monkeypatch, autoscaler_type=None, autoscale_detected=False)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError,
                           match='simulated-timeout'):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert raise_errors.called, (
            'Without autoscaler, timeout=5s must trigger the error path.')

    def test_autoscale_detection_extends_deadline(self, monkeypatch):
        """When autoscaling is detected, the deadline is extended from the
        detection moment by _AUTOSCALE_DETECTED_TIMEOUT_SECONDS. A short
        user timeout alone would exit in seconds, but the extension keeps
        the loop alive for much longer."""
        clock, raise_errors, cluster_name_on_cloud = self._setup(
            monkeypatch, autoscaler_type='gke', autoscale_detected=True)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,  # far shorter than the 900s extension
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        # The loop sleeps 1s per iteration via the fake clock. If the
        # extension did NOT apply we would exit after ~5s of simulated
        # time. It must run for at least the extension window instead.
        assert clock.now >= instance._AUTOSCALE_DETECTED_TIMEOUT_SECONDS, (
            f'Expected simulated time >= '
            f'{instance._AUTOSCALE_DETECTED_TIMEOUT_SECONDS}s after '
            f'autoscale detection, but got {clock.now}s — the extension '
            f'did not take effect.')
        assert raise_errors.called

    def test_autoscale_extension_does_not_shorten_user_timeout(
            self, monkeypatch):
        """If the user set a provision_timeout longer than the extension
        window, their value must still be honored (max of the two)."""
        clock, _, cluster_name_on_cloud = self._setup(monkeypatch,
                                                      autoscaler_type='gke',
                                                      autoscale_detected=True)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        long_timeout = instance._AUTOSCALE_DETECTED_TIMEOUT_SECONDS + 600
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=long_timeout,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        # The function should run at least until the longer user timeout
        # elapses, even though the extension window expired earlier.
        assert clock.now >= long_timeout, (
            f'User-specified timeout of {long_timeout}s must not be '
            f'shortened by the autoscale extension; loop ran for only '
            f'{clock.now}s.')

    def test_karpenter_heuristic_does_not_extend_deadline(self, monkeypatch):
        """Karpenter does not emit TriggeredScaleUp; the code falls back
        to heuristic FailedScheduling detection. That signal is NOT
        reliable enough (same event fires for oversized requests,
        taints, PVC binding errors, etc.) to extend the deadline by
        15 min, so the heuristic path must only update the spinner
        message and leave the deadline alone.

        The autoscaler-configured initial minimum timeout still applies,
        but nothing beyond that.
        """
        clock, _, cluster_name_on_cloud = self._setup(
            monkeypatch, autoscaler_type='karpenter', autoscale_detected=True)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        # Initial timeout is bumped to the autoscaler minimum (60s), but
        # the 15 min extension must NOT apply under the heuristic path.
        assert clock.now >= instance._AUTOSCALE_INITIAL_MIN_TIMEOUT_SECONDS, (
            f'Expected at least the autoscaler initial minimum '
            f'({instance._AUTOSCALE_INITIAL_MIN_TIMEOUT_SECONDS}s) of '
            f'waiting, got {clock.now}s.')
        assert clock.now < instance._AUTOSCALE_DETECTED_TIMEOUT_SECONDS, (
            f'Heuristic FailedScheduling detection must NOT extend the '
            f'deadline by the full 15 min window, but loop ran for '
            f'{clock.now}s.')

    def test_autoscaler_configured_bumps_short_timeout_to_minimum(
            self, monkeypatch):
        """The default provision_timeout (10s) is shorter than the
        Cluster Autoscaler scan interval (~10s), so with a vanilla
        config the loop would exit before any TriggeredScaleUp could
        be emitted. When an autoscaler is configured, the initial
        timeout must be bumped to at least
        _AUTOSCALE_INITIAL_MIN_TIMEOUT_SECONDS so detection has a
        chance to run."""
        clock, _, cluster_name_on_cloud = self._setup(monkeypatch,
                                                      autoscaler_type='gke',
                                                      autoscale_detected=False)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=10,  # default; shorter than CA scan interval
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        # No detection → no 15 min extension. But the initial timeout
        # must have been bumped to the autoscaler minimum, so the loop
        # should run for at least that long.
        assert clock.now >= instance._AUTOSCALE_INITIAL_MIN_TIMEOUT_SECONDS, (
            f'Autoscaler-configured timeout should be bumped to >= '
            f'{instance._AUTOSCALE_INITIAL_MIN_TIMEOUT_SECONDS}s, but '
            f'loop ran only {clock.now}s.')
        assert clock.now < instance._AUTOSCALE_DETECTED_TIMEOUT_SECONDS, (
            f'No TriggeredScaleUp detected → 15 min extension must not '
            f'apply, but loop ran for {clock.now}s.')

    def test_no_autoscaler_does_not_bump_timeout(self, monkeypatch):
        """Without an autoscaler configured, the initial-minimum bump
        must NOT apply — a user who explicitly sets a short timeout on
        a non-autoscaling cluster expects it to be honored."""
        clock, _, cluster_name_on_cloud = self._setup(monkeypatch,
                                                      autoscaler_type=None,
                                                      autoscale_detected=False)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        # Without autoscaler, the 5s timeout must be honored (not bumped
        # to the 60s autoscaler minimum). Loop should exit shortly after
        # 5s — generously below the autoscaler minimum.
        assert clock.now < instance._AUTOSCALE_INITIAL_MIN_TIMEOUT_SECONDS, (
            f'No autoscaler configured → short user timeout must not be '
            f'bumped, but loop ran for {clock.now}s.')

    def test_emits_launch_progress_on_autoscale_detection(self, monkeypatch):
        """When the autoscaler is detected, exactly one LAUNCH_PROGRESS event
        must be emitted with the spinner's status text."""
        _, raise_errors, cluster_name_on_cloud = self._setup(
            monkeypatch,
            autoscaler_type='gke',
            autoscale_detected=True,
        )

        add_event = mock.MagicMock()
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            add_event)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError,
                           match='simulated-timeout'):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        # The autoscaler branch latches once — exactly one LAUNCH_PROGRESS emit.
        launch_progress_calls = [
            call for call in add_event.call_args_list
            if call.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        assert len(launch_progress_calls) == 1
        kwargs = launch_progress_calls[0].kwargs
        assert kwargs['reason'].startswith('Launching (')
        assert kwargs['nop_if_duplicate'] is True


class TestWaitForPodsToScheduleQueueGating:
    """Tests for scheduling-gate (queue admission, e.g. Kueue) handling in
    _wait_for_pods_to_schedule.

    The production bug: provision_timeout applied to the whole wait,
    including time pods spent held by Kueue's admission scheduling gate. Any
    explicitly configured provision_timeout (e.g. 30s) therefore silently
    capped queue waits, tearing down every job whose quota was not free
    within the timeout — defeating the point of queueing. The fix pauses
    the provisioning clock while pods are gated: provision_timeout starts
    at admission, and the gated wait is bounded by
    _QUEUE_ADMISSION_TIMEOUT_SECONDS instead.
    """

    _FakeClock = TestWaitForPodsToScheduleAutoscaleTimeout._FakeClock
    _make_node = staticmethod(
        TestWaitForPodsToScheduleAutoscaleTimeout._make_node)
    _make_pending_pod = staticmethod(
        TestWaitForPodsToScheduleAutoscaleTimeout._make_pending_pod)

    @staticmethod
    def _add_gate(pod):
        """Mark a pod as held by Kueue's admission scheduling gate."""
        gate = mock.MagicMock()
        gate.name = 'kueue.x-k8s.io/admission'
        pod.spec.scheduling_gates = [gate]
        return pod

    def _setup(self, monkeypatch, pod_timeline, admission_timeout=None):
        """Wire up mocks; pods are served according to *pod_timeline*, a
        list of (since_simulated_time, pod) — the pod with the largest
        `since` <= now is returned by the k8s API mock. If
        *admission_timeout* is given, it is served as the
        kubernetes.kueue.admission_timeout config value."""

        def mock_config(cloud, region, keys, default_value=None, **kwargs):
            del cloud, region, kwargs  # unused; no autoscaler
            if (keys == ('kueue', 'admission_timeout') and
                    admission_timeout is not None):
                return admission_timeout
            return default_value

        monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                            mock_config)

        clock = self._FakeClock()
        monkeypatch.setattr(instance.time, 'time', clock.time)
        monkeypatch.setattr(instance.time, 'sleep', clock.sleep)

        def list_pods(namespace, label_selector=None, **kwargs):
            del namespace, label_selector, kwargs  # unused
            current = pod_timeline[0][1]
            for since, pod in pod_timeline:
                if clock.now >= since:
                    current = pod
            result = mock.MagicMock()
            result.items = [current]
            return result

        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.side_effect = list_pods
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        raise_errors = mock.MagicMock(
            side_effect=config_lib.KubernetesError('simulated-timeout'))
        monkeypatch.setattr(instance, '_raise_pod_scheduling_errors',
                            raise_errors)

        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        add_event = mock.MagicMock()
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            add_event)
        return clock, raise_errors, add_event

    def test_gated_wait_does_not_burn_provision_timeout(self, monkeypatch):
        """A pod held by a scheduling gate for far longer than
        provision_timeout must not time out; once admitted and scheduled,
        the launch succeeds. Exactly one LAUNCH_PROGRESS event is emitted
        for the queue wait."""
        cluster = 'my-cluster'
        gated = self._add_gate(self._make_pending_pod('pod-0', cluster))
        scheduled = self._make_pending_pod('pod-0', cluster)
        scheduled.status.phase = 'Running'
        clock, raise_errors, add_event = self._setup(monkeypatch,
                                                     pod_timeline=[(0.0, gated),
                                                                   (100.0,
                                                                    scheduled)])

        node = self._make_node('pod-0', cluster)
        import datetime  # pylint: disable=import-outside-toplevel

        # timeout=5 would have failed the launch at t=5 under the old
        # behavior; with the gated wait excluded it must succeed.
        instance._wait_for_pods_to_schedule(
            namespace='ns',
            context='test-context',
            new_nodes=[node],
            timeout=5,
            cluster_name='cn',
            create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert clock.now >= 100.0, (
            f'Expected the loop to wait out the 100s gated phase, but it '
            f'exited at {clock.now}s.')
        assert not raise_errors.called
        queue_events = [
            call for call in add_event.call_args_list
            if 'queue admission' in call.kwargs.get('reason', '')
        ]
        assert len(queue_events) == 1

    def test_admission_is_recorded_as_launch_progress(self, monkeypatch):
        """Once the gates come off, a LAUNCH_PROGRESS event records the
        admission. The serve/pool controller surfaces a replica's latest
        LAUNCH_PROGRESS event as its status detail, so without this event an
        admitted replica would keep reading 'waiting for queue admission'
        until it is scheduled."""
        cluster = 'my-cluster'
        gated = self._add_gate(self._make_pending_pod('pod-0', cluster))
        ungated = self._make_pending_pod('pod-0', cluster)
        scheduled = self._make_pending_pod('pod-0', cluster)
        scheduled.status.phase = 'Running'
        _, _, add_event = self._setup(monkeypatch,
                                      pod_timeline=[(0.0, gated),
                                                    (20.0, ungated),
                                                    (40.0, scheduled)])

        node = self._make_node('pod-0', cluster)
        import datetime  # pylint: disable=import-outside-toplevel

        instance._wait_for_pods_to_schedule(
            namespace='ns',
            context='test-context',
            new_nodes=[node],
            timeout=60,
            cluster_name='cn',
            create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        reasons = [
            call.kwargs.get('reason', '') for call in add_event.call_args_list
        ]
        queue_idx = [
            i for i, r in enumerate(reasons)
            if 'waiting for queue admission' in r
        ]
        admitted_idx = [
            i for i, r in enumerate(reasons) if 'admitted by queue' in r
        ]
        assert len(queue_idx) == 1 and len(admitted_idx) == 1, reasons
        assert queue_idx[0] < admitted_idx[0], reasons

    def test_spinner_message_updates_while_gated(self, monkeypatch):
        """The per-poll spinner update must keep running while pods are
        gated. The gated branch sets a status message once, on entry; the
        admission wait after it can last hours, so skipping the per-poll
        update would freeze the spinner on that static message for the
        whole queue wait."""
        cluster = 'my-cluster'
        gated = self._add_gate(self._make_pending_pod('pod-0', cluster))
        scheduled = self._make_pending_pod('pod-0', cluster)
        scheduled.status.phase = 'Running'
        clock, _, _ = self._setup(monkeypatch,
                                  pod_timeline=[(0.0, gated),
                                                (30.0, scheduled)])
        update_spinner = mock.MagicMock()
        monkeypatch.setattr(instance, '_update_spinner_message', update_spinner)

        node = self._make_node('pod-0', cluster)
        import datetime  # pylint: disable=import-outside-toplevel

        instance._wait_for_pods_to_schedule(
            namespace='ns',
            context='test-context',
            new_nodes=[node],
            timeout=5,
            cluster_name='cn',
            create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert clock.now >= 30.0
        # Any call at all can only have come from the gated phase: the pod
        # is Running (hence scheduled) from t=30 on, so the loop returns on
        # that poll without reaching the post-gate spinner update.
        assert update_spinner.call_count > 0, (
            'Expected the spinner to keep updating during the 30s gated '
            'phase, but _update_spinner_message was never called.')

    def test_provision_clock_starts_at_admission(self, monkeypatch):
        """Once pods are admitted (gates removed), provision_timeout applies
        from the admission moment — an unschedulable pod then times out at
        gated_time + timeout, not at timeout."""
        cluster = 'my-cluster'
        gated = self._add_gate(self._make_pending_pod('pod-0', cluster))
        ungated = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors, _ = self._setup(monkeypatch,
                                             pod_timeline=[(0.0, gated),
                                                           (50.0, ungated)])

        node = self._make_node('pod-0', cluster)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError,
                           match='simulated-timeout'):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert clock.now >= 55.0, (
            f'provision_timeout must start at admission (t=50) and expire '
            f'at t>=55, but the loop exited at {clock.now}s.')
        assert raise_errors.called

    def test_admission_timeout_from_cluster_yaml_wins(self, monkeypatch):
        """The provider config carries the admission timeout resolved at
        launch time (task config overrides, workspace scope); when present
        it takes precedence over the request config lookup."""
        cluster = 'my-cluster'
        gated = self._add_gate(self._make_pending_pod('pod-0', cluster))
        # Request config would allow a long wait; the cluster YAML bounds it
        # to 20s.
        clock, _, _ = self._setup(monkeypatch,
                                  pod_timeline=[(0.0, gated)],
                                  admission_timeout=10_000)

        node = self._make_node('pod-0', cluster)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError, match='queue admission'):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc),
                admission_timeout=20)

        assert 20.0 <= clock.now < 100.0, (
            f'Expected the 20s cluster-YAML bound to apply, but the loop '
            f'exited at {clock.now}s.')

    def test_admission_wait_is_bounded(self, monkeypatch):
        """A pod gated forever fails with a queue-admission error once the
        admission timeout elapses — bounded, not infinite. The bound is the
        kubernetes.kueue.admission_timeout config value (default
        _QUEUE_ADMISSION_TIMEOUT_SECONDS)."""
        cluster = 'my-cluster'
        gated = self._add_gate(self._make_pending_pod('pod-0', cluster))
        clock, raise_errors, _ = self._setup(monkeypatch,
                                             pod_timeline=[(0.0, gated)],
                                             admission_timeout=30)

        node = self._make_node('pod-0', cluster)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError,
                           match='scheduling gates'):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=5,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert clock.now >= 30, (
            f'Expected the gated wait to run until the admission bound '
            f'(30s), but the loop exited at {clock.now}s.')
        # The queue-specific error path is taken, not the generic
        # scheduling-error path (gated pods have no scheduler events).
        assert not raise_errors.called


class TestWaitForPodsToScheduleTransportErrors:
    """Transport failures of the pod poll must not wedge or kill the wait.

    The production bug: the poll's list_namespaced_pod call had no request
    timeout, so a connection silently dropped mid-response (e.g. by a NAT/LB
    idle limit) blocked the call — and with it the whole launch — forever.
    The poll is now bounded by _POD_POLL_REQUEST_TIMEOUT; a transport error
    is treated as a missed tick and retried, and only a failure streak
    lasting _POD_POLL_TRANSPORT_ERROR_GRACE_SECONDS surfaces as an error.
    """

    _FakeClock = TestWaitForPodsToScheduleAutoscaleTimeout._FakeClock
    _make_node = staticmethod(
        TestWaitForPodsToScheduleAutoscaleTimeout._make_node)
    _make_pending_pod = staticmethod(
        TestWaitForPodsToScheduleAutoscaleTimeout._make_pending_pod)

    def _setup(self, monkeypatch, list_side_effect):

        def mock_config(cloud, region, keys, default_value=None, **kwargs):
            del cloud, region, keys, kwargs  # unused; no autoscaler
            return default_value

        monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                            mock_config)

        clock = self._FakeClock()
        monkeypatch.setattr(instance.time, 'time', clock.time)
        monkeypatch.setattr(instance.time, 'sleep', clock.sleep)

        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.side_effect = list_side_effect
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr(
            instance, '_raise_pod_scheduling_errors',
            mock.MagicMock(
                side_effect=config_lib.KubernetesError('sched-errors')))
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())
        return clock, core_api

    @staticmethod
    def _read_timeout():
        return urllib3.exceptions.ReadTimeoutError(None, 'url',
                                                   'Read timed out.')

    def _wait(self, timeout=60):
        node = self._make_node('pod-0', 'my-cluster')
        instance._wait_for_pods_to_schedule(
            namespace='ns',
            context='test-context',
            new_nodes=[node],
            timeout=timeout,
            cluster_name='cn',
            create_pods_start=datetime.datetime.now(datetime.timezone.utc))

    def _scheduled_pod(self):
        pod = self._make_pending_pod('pod-0', 'my-cluster')
        pod.status.phase = 'Running'
        return pod

    def _flaky_list(self, failures, error_factory):
        """A list mock failing ``failures`` times, then serving a scheduled
        pod. Asserts every poll is bounded by _POD_POLL_REQUEST_TIMEOUT."""
        scheduled = self._scheduled_pod()
        state = {'n': 0}

        def list_pods(namespace, label_selector=None, **kwargs):
            del namespace, label_selector  # unused
            assert kwargs.get('_request_timeout') == (
                instance._POD_POLL_REQUEST_TIMEOUT)
            state['n'] += 1
            if state['n'] <= failures:
                raise error_factory()
            result = mock.MagicMock()
            result.items = [scheduled]
            return result

        return list_pods

    def test_transient_transport_error_is_retried(self, monkeypatch):
        """A couple of timed-out polls are missed ticks, not a failure."""
        _, core_api = self._setup(monkeypatch,
                                  self._flaky_list(2, self._read_timeout))
        self._wait()
        assert core_api.list_namespaced_pod.call_count == 3

    def test_wrapped_ssl_error_is_retried(self, monkeypatch):
        """The kubernetes client wraps urllib3 SSLError into
        ApiException(status=0); it must be retried like any other transport
        error, while ApiExceptions with a real HTTP status still raise."""
        _, core_api = self._setup(
            monkeypatch,
            self._flaky_list(
                2, lambda: kubernetes.api_exception()
                (status=0, reason='TLS blip')))
        self._wait()
        assert core_api.list_namespaced_pod.call_count == 3

    def test_api_error_response_is_not_retried(self, monkeypatch):
        """An HTTP error response (e.g. 403) is not a transport failure and
        must fail fast, unchanged."""
        self._setup(
            monkeypatch,
            self._flaky_list(
                1, lambda: kubernetes.api_exception()
                (status=403, reason='Forbidden')))
        with pytest.raises(kubernetes.api_exception()):
            self._wait()

    def test_persistent_transport_errors_raise(self, monkeypatch):
        """A persistently unreachable API server surfaces as an error once
        the failure streak outlasts the grace window, instead of retrying
        silently forever."""
        clock, core_api = self._setup(
            monkeypatch, self._flaky_list(10**9, self._read_timeout))

        with pytest.raises(config_lib.KubernetesError,
                           match='Lost connectivity'):
            # Timeout far larger than the grace window, so the raise comes
            # from the transport-error budget, not the deadline.
            self._wait(timeout=10**6)

        assert clock.now >= instance._POD_POLL_TRANSPORT_ERROR_GRACE_SECONDS
        # Each missed poll costs ~1s of (fake) sleep, so the streak is
        # roughly one attempt per second of the grace window.
        assert core_api.list_namespaced_pod.call_count > 2


class TestWaitForPodsToScheduleBoundPod:
    """Tests that _wait_for_pods_to_schedule treats a pod as scheduled once
    the kube-scheduler has bound it to a node, even before the kubelet has
    populated status.container_statuses.

    Regression: the previous implementation decided a pod was scheduled by
    checking ``container_statuses is not None``. container_statuses is
    populated by the kubelet only after it picks the pod up and starts the
    sandbox, which can lag the scheduler binding when the control plane is
    slow to propagate the binding to the kubelet. At the provision_timeout
    deadline a fully bound pod (PodScheduled True / spec.node_name set) could
    still have container_statuses == None and be wrongly reported as out of
    resources. The function must instead hand off to _wait_for_pods_to_run.
    """

    @staticmethod
    def _make_node(name: str, cluster_name_on_cloud: str):
        from sky.provision import constants as prov_constants
        node = mock.MagicMock()
        node.metadata.name = name
        node.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud
        }
        return node

    @staticmethod
    def _make_bound_pending_pod(name: str,
                                cluster_name_on_cloud: str,
                                node_name=None,
                                pod_scheduled_condition: bool = False):
        """A Pending pod that the scheduler has bound but the kubelet has not
        yet picked up: container_statuses / host_ip / start_time are still
        None. Binding is expressed via spec.node_name and/or a PodScheduled
        condition.
        """
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud
        }
        pod.status.phase = 'Pending'
        # The kubelet has not populated any of these yet.
        pod.status.container_statuses = None
        pod.status.host_ip = None
        pod.status.start_time = None
        # No scheduling gates — an auto-created truthy MagicMock attribute
        # would make the wait loop treat the pod as queue-gated.
        pod.spec.scheduling_gates = None
        # The scheduler has bound the pod.
        pod.spec.node_name = node_name
        if pod_scheduled_condition:
            cond = mock.MagicMock()
            cond.type = 'PodScheduled'
            cond.status = 'True'
            pod.status.conditions = [cond]
        else:
            pod.status.conditions = []
        # Not being deleted — see _make_pending_pod.
        pod.metadata.deletion_timestamp = None
        return pod

    @staticmethod
    def _make_unbound_pending_pod(name: str, cluster_name_on_cloud: str):
        """A Pending pod the scheduler has NOT bound: no node_name and no
        PodScheduled=True condition. This pod is genuinely unschedulable and
        must keep the loop waiting until the timeout.
        """
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud
        }
        pod.status.phase = 'Pending'
        pod.status.container_statuses = None
        pod.status.host_ip = None
        pod.status.start_time = None
        pod.spec.node_name = None
        # No scheduling gates — an auto-created truthy MagicMock attribute
        # would make the wait loop treat the pod as queue-gated.
        pod.spec.scheduling_gates = None
        pod.status.conditions = []
        # Not being deleted — see _make_pending_pod.
        pod.metadata.deletion_timestamp = None
        return pod

    @staticmethod
    def _wire_common_mocks(monkeypatch, pod, autoscaler_type=None):
        """Mock config lookup, core_api, autoscale detection and the
        error-surfacing path. Returns the raise_errors marker mock."""

        def mock_config(cloud, region, keys, default_value=None, **kwargs):
            if keys == ('autoscaler',):
                return autoscaler_type
            return default_value

        monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                            mock_config)

        pods_list = mock.MagicMock()
        pods_list.items = [pod]
        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.return_value = pods_list
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        monkeypatch.setattr(instance, '_cluster_had_autoscale_event',
                            lambda *a, **kw: False)
        monkeypatch.setattr(instance, '_cluster_maybe_autoscaling',
                            lambda *a, **kw: False)

        raise_errors = mock.MagicMock(
            side_effect=config_lib.KubernetesError('simulated-timeout'))
        monkeypatch.setattr(instance, '_raise_pod_scheduling_errors',
                            raise_errors)
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        return raise_errors

    @pytest.mark.parametrize('node_name, pod_scheduled_condition', [
        ('node-1', False),
        (None, True),
        ('node-1', True),
    ])
    def test_bound_pending_pod_without_container_statuses_returns(
            self, monkeypatch, node_name, pod_scheduled_condition):
        """The regression case: a bound but not-yet-picked-up pod (no
        container_statuses / host_ip) must be treated as scheduled, so the
        function returns promptly without raising — handing off to
        _wait_for_pods_to_run."""
        cluster_name_on_cloud = 'my-cluster'
        pod = self._make_bound_pending_pod(
            'pod-0',
            cluster_name_on_cloud,
            node_name=node_name,
            pod_scheduled_condition=pod_scheduled_condition)
        raise_errors = self._wire_common_mocks(monkeypatch, pod)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        # A positive timeout; the function must return well before it without
        # raising because the pod is bound.
        instance._wait_for_pods_to_schedule(
            namespace='ns',
            context='test-context',
            new_nodes=[node],
            timeout=30,
            cluster_name='cn',
            create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert not raise_errors.called, (
            'A bound pod (scheduler placed it) must not trigger the '
            'out-of-resources error path even though the kubelet has not '
            'populated container_statuses yet.')

    def test_unbound_pending_pod_times_out_and_raises(self, monkeypatch):
        """A genuinely unschedulable pod (no node_name, no PodScheduled=True)
        must keep the loop waiting and eventually raise once the timeout
        elapses."""
        cluster_name_on_cloud = 'my-cluster'
        pod = self._make_unbound_pending_pod('pod-0', cluster_name_on_cloud)
        # No autoscaler configured, so the timeout is not bumped to the
        # autoscaler minimum and stays at the tiny value below.
        raise_errors = self._wire_common_mocks(monkeypatch,
                                               pod,
                                               autoscaler_type=None)

        node = self._make_node('pod-0', cluster_name_on_cloud)
        import datetime  # pylint: disable=import-outside-toplevel

        with pytest.raises(config_lib.KubernetesError,
                           match='simulated-timeout'):
            instance._wait_for_pods_to_schedule(
                namespace='ns',
                context='test-context',
                new_nodes=[node],
                timeout=1,
                cluster_name='cn',
                create_pods_start=datetime.datetime.now(datetime.timezone.utc))

        assert raise_errors.called, (
            'An unbound (unschedulable) pod must drive the timeout/error '
            'path.')


# When the simulated launches below created their pods. Pod events are timed
# relative to it, so that the "events from before this launch" filter is
# exercised rather than bypassed.
_PODS_CREATED_AT = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)


def _make_deleted_pod_event(reason, message, type_='Normal', at=0):
    """A pod event, shaped like what _get_pod_events returns.

    *at* is seconds relative to _PODS_CREATED_AT; a negative value is an event
    left behind by whatever held the same pod name before this launch.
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
    event.metadata.creation_timestamp = (_PODS_CREATED_AT +
                                         datetime.timedelta(seconds=at))
    return event


class TestWaitForPodsToScheduleDeletedPods:
    """Failing fast when a pod SkyPilot created disappears while the launch
    is still waiting for it to be scheduled.

    The production bug: a pod deleted mid-provision by an external actor -- a
    queue controller evicting the workload, preemption, a node failure, an
    operator, a plain `kubectl delete` -- was indistinguishable from "not
    visible yet", so the wait kept retrying until provision_timeout, which is
    24h when a queue-admission controller is configured. The reason lookup
    that runs after the timeout then read the pod, got a 404, and reported
    "An error occurred while trying to fetch the reason for pod scheduling
    failure", masking the cause entirely.
    """

    _FakeClock = TestWaitForPodsToScheduleAutoscaleTimeout._FakeClock
    _make_node = staticmethod(
        TestWaitForPodsToScheduleAutoscaleTimeout._make_node)
    _make_pending_pod = staticmethod(
        TestWaitForPodsToScheduleAutoscaleTimeout._make_pending_pod)

    # Long enough that the fail-fast path is the only thing that can end
    # these waits; the real-world value is 24h with queueing configured.
    _LONG_TIMEOUT = 900

    _make_event = staticmethod(_make_deleted_pod_event)

    @classmethod
    def _make_terminating_pod(cls,
                              name,
                              cluster_name_on_cloud,
                              *,
                              reason,
                              message,
                              condition_type='TerminationTarget'):
        """A pod that is still listed but is on its way out.

        This is what Kueue leaves behind for the moment between the eviction
        and the pod actually going away: a TerminationTarget condition naming
        the eviction, and a deletion timestamp. Still Pending, so there are
        no container statuses and the condition is all there is.
        """
        at = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
        pod = cls._make_pending_pod(name, cluster_name_on_cloud)
        condition = mock.MagicMock()
        condition.type = condition_type
        condition.reason = reason
        condition.message = message
        condition.last_transition_time = at
        pod.status.conditions = [condition]
        pod.status.start_time = at
        pod.status.container_statuses = None
        pod.status.reason = None
        pod.metadata.deletion_timestamp = at
        return pod

    def _setup(self,
               monkeypatch,
               pod_timeline,
               pod_events=(),
               patch_raise_errors=True,
               read_pod_error=None):
        """Wire up mocks.

        *pod_timeline* is a list of (since_simulated_time, pod): the entry
        with the largest `since` <= now is what the k8s API mock lists, and a
        pod of None means the pod is not listed at all. *pod_events* is what
        _get_pod_events returns for the pod. *patch_raise_errors* replaces the
        post-timeout path with a marker; pass False to exercise the real one,
        with *read_pod_error* as what its pod read raises.
        """

        def mock_config(cloud, region, keys, default_value=None, **kwargs):
            del cloud, region, keys, kwargs  # unused; no autoscaler, no queue
            return default_value

        monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                            mock_config)

        clock = self._FakeClock()
        monkeypatch.setattr(instance.time, 'time', clock.time)
        monkeypatch.setattr(instance.time, 'sleep', clock.sleep)

        def list_pods(namespace, label_selector=None, **kwargs):
            del namespace, label_selector, kwargs  # unused
            current = pod_timeline[0][1]
            for since, pod in pod_timeline:
                if clock.now >= since:
                    current = pod
            result = mock.MagicMock()
            result.items = [] if current is None else [current]
            return result

        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.side_effect = list_pods
        if read_pod_error is not None:
            core_api.read_namespaced_pod.side_effect = read_pod_error
            monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                                lambda: FakeApiException)
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr(instance, '_get_pod_events',
                            lambda *a, **kw: list(pod_events))

        raise_errors = None
        if patch_raise_errors:
            # The post-timeout path is exactly what the fix exists to avoid;
            # make it recognisable in the raised message if it fires anyway.
            raise_errors = mock.MagicMock(
                side_effect=config_lib.KubernetesError('simulated-timeout'))
            monkeypatch.setattr(instance, '_raise_pod_scheduling_errors',
                                raise_errors)
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance, 'global_user_state', mock.MagicMock())
        return clock, raise_errors

    @staticmethod
    def _assert_failed_after_the_grace_window(clock, deleted_at=1.0):
        """The wait ended one grace window after the pod went missing.

        The poll interval puts the failure a fraction of a second late; what
        matters is that it is the grace window that ended the wait and not
        the provision timeout, which is two orders of magnitude further out.
        """
        expected = deleted_at + instance._MISSING_POD_GRACE_SECONDS
        assert expected <= clock.now <= expected + 1.0, clock.now

    def _wait(self, node, timeout=None):
        instance._wait_for_pods_to_schedule(
            namespace='ns',
            context='test-context',
            new_nodes=[node],
            timeout=self._LONG_TIMEOUT if timeout is None else timeout,
            cluster_name='cn',
            create_pods_start=_PODS_CREATED_AT)

    def test_vanished_pod_fails_fast_with_the_event_reason(self, monkeypatch):
        """The incident shape: the pod is listed on the first poll and missing
        from the second on, with a Kueue eviction recorded in its events. The
        wait must end about _MISSING_POD_GRACE_SECONDS later -- not at the
        900s provision_timeout -- and name the pod and the eviction."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(
            monkeypatch,
            pod_timeline=[(0.0, present), (1.0, None)],
            pod_events=[
                # Newest first, as _get_pod_events returns them. The kubelet's
                # generic Killing is the newest event but says nothing about
                # who deleted the pod, so the older Kueue 'Stopped' must win.
                self._make_event('Killing',
                                 'Stopping container ray-node',
                                 at=12),
                self._make_event('Stopped',
                                 'Exceeded the PodsReady timeout default/wl',
                                 at=10),
                self._make_event('Scheduled',
                                 'Successfully assigned ns/pod-0 to node-1',
                                 at=1),
            ])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called, (
            'The launch must fail on the missing pod, not by falling through '
            'to the provision_timeout error path.')
        assert 'pod-0' in message
        assert 'Stopped by Kueue' in message
        assert 'Exceeded the PodsReady timeout default/wl' in message
        assert 'sky logs --provision cn' in message
        # The pod went missing at t=1, one grace window before the failure.
        self._assert_failed_after_the_grace_window(clock)
        assert clock.now < self._LONG_TIMEOUT
        # Pinned rather than derived from the constant, because the value is
        # the point: the window is insurance against a bad poll and a reason
        # that has not been recorded yet, and a user watching a launch has to
        # see it fail. See _MISSING_POD_GRACE_SECONDS.
        assert instance._MISSING_POD_GRACE_SECONDS == 10
        assert clock.now <= 11.5, clock.now

    def test_a_brief_gap_in_the_pod_list_is_tolerated(self, monkeypatch):
        """A pod missing for less than the grace window -- a stale list read
        rather than a deletion -- must not fail the launch."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        back = self._make_pending_pod('pod-0', cluster)
        back.spec.node_name = 'node-1'
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (1.0, None),
                                                        (6.0, back)])

        node = self._make_node('pod-0', cluster)
        self._wait(node)

        assert not raise_errors.called
        assert clock.now < instance._MISSING_POD_GRACE_SECONDS, (
            'The wait must return as soon as the pod is back and bound.')

    def test_terminating_pod_fails_fast_with_its_condition(self, monkeypatch):
        """A pod that is still listed but carries a deletion timestamp is
        just as lost -- and the condition its deleter left on it is the best
        reason available, better than anything in the events."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        terminating = self._make_terminating_pod(
            'pod-0',
            cluster,
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl')
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (1.0, terminating)])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'pod-0' in message
        assert ('Preempted by Kueue: WorkloadEvictedDueToPodsReadyTimeout'
                in message)
        assert 'Exceeded the PodsReady timeout default/wl' in message
        assert 'no cause could be derived' not in message
        # A pod deleted while it was still Pending never reported a Ready
        # condition, so the helper's 'Last known state: Unknown.' says
        # nothing and has no business in a launch error.
        assert 'Last known state' not in message
        self._assert_failed_after_the_grace_window(clock)

    def test_a_queue_eviction_does_not_trip_the_node_pressure_hint(
            self, monkeypatch):
        """The eviction error must not pick up a remediation it contradicts.

        `_format_provision_failure_blocks` appends the
        KUBERNETES_FAILURE_HINTS hint whose token the failure reason names.
        The eviction reason a queue controller writes,
        `WorkloadEvictedDueToPodsReadyTimeout`, contains 'Evicted', and while
        that matched as a bare substring the launch ended with "The pod was
        evicted by the node under resource pressure. To fix: Increase the
        relevant request (`resources.memory` or `resources.disk_size`)" --
        which does nothing for a workload a queue evicted.
        """
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        terminating = self._make_terminating_pod(
            'pod-0',
            cluster,
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl')
        self._setup(monkeypatch,
                    pod_timeline=[(0.0, present), (1.0, terminating)])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert 'WorkloadEvictedDueToPodsReadyTimeout' in message
        assert kubernetes_utils.match_kubernetes_failure_hint(message) is None

    def test_a_node_pressure_eviction_still_carries_its_hint(self, monkeypatch):
        """The other direction: a pod the kubelet really did evict for disk
        pressure must still reach the user with the remediation for it."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        self._setup(monkeypatch,
                    pod_timeline=[(0.0, present), (1.0, None)],
                    pod_events=[
                        self._make_event(
                            'Evicted',
                            'The node was low on resource: ephemeral-storage.',
                            type_='Warning',
                            at=10),
                    ])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert 'ephemeral-storage' in message
        hint = kubernetes_utils.match_kubernetes_failure_hint(message)
        assert hint is not None
        assert 'resources.disk_size' in hint

    def test_vanished_pod_without_events_says_so(self, monkeypatch):
        """With nothing to go on, say only what was established -- that no
        cause could be derived -- and name the plausible culprits, including
        a second launch mapping to the same pod name."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (1.0, None)],
                                          pod_events=[])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'pod-0' in message
        assert 'no cause could be derived from its events' in message
        assert 'deleted by another controller or user' in message
        assert 'same pod name' in message
        assert 'sky logs --provision cn' in message
        self._assert_failed_after_the_grace_window(clock)

    def test_scheduling_error_lookup_survives_a_deleted_pod(self, monkeypatch):
        """Belt and braces for the timeout firing during the grace window:
        the reason lookup that follows a timeout reads the pod, and a 404
        there used to be wrapped into 'An error occurred while trying to
        fetch the reason for pod scheduling failure', hiding the deletion."""
        core_api = mock.MagicMock()
        core_api.read_namespaced_pod.side_effect = _make_api_exception(
            404, 'Not Found')
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda: FakeApiException)
        monkeypatch.setattr(
            instance, '_get_pod_events', lambda *a, **kw: [
                self._make_event('Stopped',
                                 'Exceeded the PodsReady timeout default/wl')
            ])
        monkeypatch.setattr(instance, 'global_user_state', mock.MagicMock())

        node = self._make_node('pod-0', 'my-cluster')
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            instance._raise_pod_scheduling_errors('ns',
                                                  'test-context', [node],
                                                  cluster_name='cn')

        message = str(exc_info.value)
        assert 'pod-0' in message
        assert 'deleted while SkyPilot was waiting' in message
        assert 'Exceeded the PodsReady timeout default/wl' in message
        assert 'An error occurred while trying to fetch the reason' not in (
            message)
        assert 'Timed out while waiting for nodes to start' not in message

    def test_scheduling_error_lookup_still_raises_other_api_errors(
            self, monkeypatch):
        """Only a 404 means the pod was deleted; every other API error keeps
        its existing behaviour (and its existing wrapper at the call site)."""
        core_api = mock.MagicMock()
        core_api.read_namespaced_pod.side_effect = _make_api_exception(
            500, 'Internal Server Error')
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda: FakeApiException)

        node = self._make_node('pod-0', 'my-cluster')
        with pytest.raises(FakeApiException):
            instance._raise_pod_scheduling_errors('ns',
                                                  'test-context', [node],
                                                  cluster_name='cn')

    def test_a_scheduling_complaint_is_not_reported_as_the_cause(
            self, monkeypatch):
        """A pod that was waiting for capacity always carries the scheduler's
        FailedScheduling complaint. It says why the pod had not been placed --
        the state we were already waiting on -- and nothing about why somebody
        then deleted it, so it must not take the place of the cause, and the
        error must still point at the actors that delete pods."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(
            monkeypatch,
            pod_timeline=[(0.0, present), (1.0, None)],
            pod_events=[
                self._make_event('FailedScheduling',
                                 '0/1 nodes are available: 1 Insufficient cpu.',
                                 type_='Warning',
                                 at=5),
            ])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'no cause could be derived from its events' in message
        assert 'deleted by another controller or user' in message
        assert 'same pod name' in message
        # Still offered, but as the last thing said about the pod rather than
        # as the reason it was deleted.
        assert 'last entry before it disappeared' in message
        assert 'FailedScheduling: 0/1 nodes are available' in message
        self._assert_failed_after_the_grace_window(clock)

    def test_a_kill_event_is_not_reported_as_the_cause(self, monkeypatch):
        """The kubelet emits 'Killing' for every pod deletion, including the
        ones nothing explains. Reporting it as the cause would answer "why was
        my pod deleted?" with "because it was deleted"."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(
            monkeypatch,
            pod_timeline=[(0.0, present), (1.0, None)],
            pod_events=[
                self._make_event('Killing', 'Stopping container ray-node',
                                 at=5),
                self._make_event('Scheduled',
                                 'Successfully assigned ns/pod-0 to node-1',
                                 at=1),
            ])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'no cause could be derived from its events' in message
        assert 'deleted by another controller or user' in message
        assert 'Killing: Stopping container ray-node' in message
        self._assert_failed_after_the_grace_window(clock)

    def test_events_of_a_previous_pod_of_the_same_name_are_ignored(
            self, monkeypatch):
        """Pod names are a function of the cluster name and Kubernetes keeps
        events for an hour, so a relaunch inherits the events of the pod it
        replaces. The eviction that removed the previous incarnation is not
        the reason this one was deleted."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(
            monkeypatch,
            pod_timeline=[(0.0, present), (1.0, None)],
            pod_events=[
                self._make_event('FailedScheduling',
                                 '0/1 nodes are available: 1 Insufficient cpu.',
                                 type_='Warning',
                                 at=5),
                self._make_event('Killing',
                                 'Stopping container ray-node',
                                 at=-1790),
                self._make_event('Stopped',
                                 'Exceeded the PodsReady timeout default/old',
                                 at=-1800),
            ])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'Stopped by Kueue' not in message
        assert 'default/old' not in message
        assert 'no cause could be derived from its events' in message
        self._assert_failed_after_the_grace_window(clock)

    def test_the_grace_window_restarts_when_the_pod_comes_back(
            self, monkeypatch):
        """The window is insurance against a bad poll, so it belongs to the
        current absence: a pod that is listed again and then disappears for
        good gets the whole window from the second disappearance, and says so
        once per absence rather than once per poll."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        back = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (1.0, None),
                                                        (6.0, back),
                                                        (12.0, None)],
                                          pod_events=[])

        logged = []

        def capture_info(msg, *args, **kwargs):
            del kwargs  # unused
            logged.append(msg % args if args else msg)

        monkeypatch.setattr(logger, 'info', capture_info)

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError):
            self._wait(node)

        assert not raise_errors.called
        # One grace window after the second disappearance at t=12, not after
        # the first at t=1.
        self._assert_failed_after_the_grace_window(clock, deleted_at=12.0)
        missing_lines = [
            line for line in logged if 'are missing or being deleted' in line
        ]
        assert len(missing_lines) == 2, missing_lines

    def test_a_condition_seen_before_the_pod_vanished_survives(
            self, monkeypatch):
        """A pod is only briefly visible as Terminating -- often for a single
        reconcile -- and its conditions go with it. The cause an API-initiated
        eviction wrote there is the only record it leaves, so what the poll
        that caught it saw has to outlive the pod."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        terminating = self._make_terminating_pod(
            'pod-0',
            cluster,
            reason='EvictionByEvictionAPI',
            message='Eviction API: evicting',
            condition_type='DisruptionTarget')
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (1.0, terminating),
                                                        (3.0, None)],
                                          pod_events=[])

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'Disrupted: EvictionByEvictionAPI' in message
        assert 'Eviction API: evicting' in message
        assert 'no cause could be derived' not in message
        self._assert_failed_after_the_grace_window(clock)

    def test_a_failed_lookup_still_reports_the_deletion(self, monkeypatch):
        """Going after the cause needs the API server, which may be exactly
        what is broken. What the user needs to hear is that their pod was
        deleted, so a failure there must not escape in place of the launch
        failure -- there is no wrapper above this path to turn it back into
        one -- and must not stop the launch failing either."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (1.0, None)])

        def explode(*args, **kwargs):
            del args, kwargs  # unused
            raise urllib3.exceptions.ReadTimeoutError(None, '/api', 'timed out')

        monkeypatch.setattr(instance, '_get_pod_events', explode)

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        assert not raise_errors.called
        assert 'pod-0' in message
        assert 'were deleted while SkyPilot was waiting' in message
        # Nothing was read, so nothing is claimed about what the events hold:
        # a broken lookup and a deletion nobody left a reason for send the
        # user to different places.
        assert 'the cause could not be looked up' in message
        assert 'timed out' in message
        assert 'no cause could be derived' not in message
        self._assert_failed_after_the_grace_window(clock)

    def test_a_timeout_during_the_grace_window_reports_the_deletion(
            self, monkeypatch):
        """The deadline can still fire while the grace window is running --
        the whole point of the 404 handling in _raise_pod_scheduling_errors.
        Drive the real post-timeout path and check what comes out of the wait
        is the deletion, not the wrapper the 404 used to produce."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        clock, raise_errors = self._setup(
            monkeypatch,
            pod_timeline=[(0.0, present), (895.0, None)],
            pod_events=[
                self._make_event('Stopped',
                                 'Exceeded the PodsReady timeout default/wl',
                                 at=890),
            ],
            patch_raise_errors=False,
            read_pod_error=_make_api_exception(404, 'Not Found'))
        assert raise_errors is None

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        # The grace window (from t=895) had not elapsed at the deadline.
        assert 900.0 <= clock.now <= 901.0, clock.now
        assert 'pod-0' in message
        assert 'deleted while SkyPilot was waiting' in message
        assert 'Stopped by Kueue' in message
        assert 'Exceeded the PodsReady timeout default/wl' in message
        assert 'An error occurred while trying to fetch the reason' not in (
            message)
        assert 'Timed out while waiting for nodes to start' not in message

    def test_a_timeout_during_the_grace_window_keeps_the_condition(
            self, monkeypatch):
        """The same deadline, for a pod whose only explanation was on the
        object. An API-initiated eviction writes a DisruptionTarget condition
        and deletes the pod without leaving a pod event that names it, so if
        the post-timeout lookup -- which can only get a 404 by then -- does
        not get what the wait saw, the cause is lost in exactly the window
        the cache exists for."""
        cluster = 'my-cluster'
        present = self._make_pending_pod('pod-0', cluster)
        terminating = self._make_terminating_pod(
            'pod-0',
            cluster,
            reason='EvictionByEvictionAPI',
            message='Eviction API: evicting',
            condition_type='DisruptionTarget')
        clock, raise_errors = self._setup(monkeypatch,
                                          pod_timeline=[(0.0, present),
                                                        (895.0, terminating),
                                                        (897.0, None)],
                                          pod_events=[],
                                          patch_raise_errors=False,
                                          read_pod_error=_make_api_exception(
                                              404, 'Not Found'))
        assert raise_errors is None

        node = self._make_node('pod-0', cluster)
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._wait(node)

        message = str(exc_info.value)
        # The grace window (from t=895) had not elapsed at the deadline.
        assert 900.0 <= clock.now <= 901.0, clock.now
        assert 'pod-0' in message
        assert 'deleted while SkyPilot was waiting' in message
        assert 'Disrupted: EvictionByEvictionAPI' in message
        assert 'Eviction API: evicting' in message
        assert 'no cause could be derived' not in message
        assert 'An error occurred while trying to fetch the reason' not in (
            message)

    def test_scheduling_error_lookup_reports_a_terminating_pod(
            self, monkeypatch):
        """The same window, one moment earlier: the pod still reads back, but
        with a deletion timestamp on it. It is just as lost -- it will never
        be scheduled -- and the condition on it says why, which 'Pod status:
        Pending' never would."""
        core_api = mock.MagicMock()
        core_api.read_namespaced_pod.return_value = self._make_terminating_pod(
            'pod-0',
            'my-cluster',
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl')
        core_api.list_namespaced_event.return_value = mock.MagicMock(items=[])
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda: FakeApiException)
        monkeypatch.setattr(instance, '_get_pod_events', lambda *a, **kw: [])
        monkeypatch.setattr(instance, 'global_user_state', mock.MagicMock())

        node = self._make_node('pod-0', 'my-cluster')
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            instance._raise_pod_scheduling_errors('ns',
                                                  'test-context', [node],
                                                  cluster_name='cn')

        message = str(exc_info.value)
        assert 'pod-0' in message
        assert 'deleted while SkyPilot was waiting' in message
        assert ('Preempted by Kueue: WorkloadEvictedDueToPodsReadyTimeout'
                in message)
        assert 'Timed out while waiting for nodes to start' not in message


class TestGetPodDeletionReason:
    """The one explanation for a deleted pod, whether or not its object still
    exists.

    The scheduling wait and the post-timeout reason lookup both call this
    function. The run-phase wait and the status refresh share its event
    derivation (kubernetes_utils.reason_from_pod_events) from inside
    _get_pod_missing_reason, keeping their own entry point and its
    de-duplication gate.
    """

    _make_event = staticmethod(_make_deleted_pod_event)

    @staticmethod
    def _setup(monkeypatch, pod_events):
        events = mock.MagicMock(side_effect=lambda *a, **kw: list(pod_events))
        monkeypatch.setattr(instance, '_get_pod_events', events)
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: mock.MagicMock())
        gus = mock.MagicMock()
        gus.get_cluster_events.return_value = []
        monkeypatch.setattr(instance, 'global_user_state', gus)
        return events, gus

    def test_an_informative_object_answers_without_the_events(
            self, monkeypatch):
        """A pod caught on its way out carries the condition its deleter
        wrote, which is better than anything the events hold -- and reads
        exactly like the run-phase failure for the same pod."""
        events, gus = self._setup(monkeypatch, [
            self._make_event('Killing', 'Stopping container ray-node', at=5),
        ])
        pod = TestWaitForPodsToScheduleDeletedPods._make_terminating_pod(
            'pod-0',
            'my-cluster',
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl')

        assert instance._get_pod_deletion_reason(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            pod_name='pod-0',
            pod=pod) == ('Preempted by Kueue: '
                         'WorkloadEvictedDueToPodsReadyTimeout '
                         '(Exceeded the PodsReady timeout default/wl)')
        assert not events.called
        # The full reason still reaches `sky logs --provision`, as it does
        # when the run-phase wait finds the same pod.
        assert gus.add_cluster_event.called

    def test_the_reason_reads_the_same_as_the_status_refresh(self, monkeypatch):
        """The text is the first line of what _get_pod_termination_reason
        says about the pod, which is what the status refresh reports for it
        too -- so the launch error and `sky status` say the same thing. For a
        pod carrying its deleter's condition that is also, to the character,
        what the condensed pod status says, so this case reads exactly as it
        did before the two were unified."""
        events, _ = self._setup(monkeypatch, [])
        pod = TestWaitForPodsToScheduleDeletedPods._make_terminating_pod(
            'pod-0',
            'my-cluster',
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl')
        expected = ('Preempted by Kueue: WorkloadEvictedDueToPodsReadyTimeout '
                    '(Exceeded the PodsReady timeout default/wl)')

        status_refresh_text = instance._get_pod_termination_reason(
            pod, 'cn').split('\n')[0].rstrip('.')
        assert status_refresh_text == expected
        assert kubernetes_utils.get_condensed_pod_reason(pod) == expected
        assert instance._get_pod_deletion_reason(context='ctx',
                                                 namespace='ns',
                                                 cluster_name='cn',
                                                 pod_name='pod-0',
                                                 pod=pod) == expected
        assert not events.called

    def test_the_termination_reason_is_passed_through(self, monkeypatch):
        """_get_pod_termination_reason is the one place the text about a
        terminated pod is written, so whatever it says is what the launch
        error says."""
        events, _ = self._setup(monkeypatch, [])

        def reworded(pod, cluster_name):
            del pod, cluster_name  # unused
            return ('Preempted by Kueue: reworded.\n'
                    'Last known state: Unknown.')

        monkeypatch.setattr(instance, '_get_pod_termination_reason', reworded)
        pod = TestWaitForPodsToScheduleDeletedPods._make_terminating_pod(
            'pod-0',
            'my-cluster',
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl')

        assert instance._get_pod_deletion_reason(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            pod_name='pod-0',
            pod=pod) == 'Preempted by Kueue: reworded'
        assert not events.called

    def test_a_message_that_spans_lines_comes_through_whole(self, monkeypatch):
        """The reason carries a message copied straight off the pod, and
        nothing stops whoever wrote the condition from writing more than one
        line. Cutting at the first newline would end the reason inside the
        parenthesis the message opened."""
        events, _ = self._setup(monkeypatch, [])
        pod = TestWaitForPodsToScheduleDeletedPods._make_terminating_pod(
            'pod-0',
            'my-cluster',
            reason='WorkloadEvictedDueToPodsReadyTimeout',
            message='Exceeded the PodsReady timeout default/wl\nand gave up')

        reason = instance._get_pod_deletion_reason(context='ctx',
                                                   namespace='ns',
                                                   cluster_name='cn',
                                                   pod_name='pod-0',
                                                   pod=pod)
        assert reason == ('Preempted by Kueue: '
                          'WorkloadEvictedDueToPodsReadyTimeout '
                          '(Exceeded the PodsReady timeout default/wl '
                          'and gave up)')
        assert '\n' not in reason
        assert reason.count('(') == reason.count(')')
        assert not events.called

    def test_a_container_failure_answers_when_the_termination_does_not(
            self, monkeypatch):
        """Nothing deleted this pod on purpose: its container was killed for
        running out of memory, which only the container statuses know about."""
        events, _ = self._setup(monkeypatch, [])
        at = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
        pod = TestWaitForPodsToScheduleDeletedPods._make_pending_pod(
            'pod-0', 'my-cluster')
        pod.status.conditions = []
        pod.status.start_time = at
        pod.status.reason = None
        pod.metadata.deletion_timestamp = at
        # The container is not in the pod spec, so the OOM is not reported
        # as a node-level one; that distinction is covered in
        # test_kubernetes_utils.
        pod.spec.containers = []
        container = mock.MagicMock()
        container.name = 'ray-node'
        container.state.waiting = None
        container.state.terminated.exit_code = 137
        container.state.terminated.reason = 'OOMKilled'
        container.state.terminated.finished_at = at
        container.last_state.terminated = None
        pod.status.container_statuses = [container]

        assert instance._get_pod_termination_reason(
            pod, 'cn').startswith('Terminated unexpectedly')
        assert instance._get_pod_deletion_reason(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            pod_name='pod-0',
            pod=pod) == 'OOMKilled (exit code 137)'
        assert not events.called

    def test_an_uninformative_object_falls_through_to_the_events(
            self, monkeypatch):
        """A pod deleted while it was still Pending has no container statuses
        and, unless its deleter left a condition, nothing on the object says
        more than "it was deleted" -- which the caller knew already."""
        self._setup(monkeypatch, [
            self._make_event(
                'Stopped', 'Exceeded the PodsReady timeout default/wl', at=10),
        ])
        pod = TestWaitForPodsToScheduleDeletedPods._make_pending_pod(
            'pod-0', 'my-cluster')
        pod.status.reason = None
        pod.metadata.deletion_timestamp = _PODS_CREATED_AT

        assert instance._get_pod_deletion_reason(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            pod_name='pod-0',
            pod=pod) == ('Stopped by Kueue: Exceeded the PodsReady timeout '
                         'default/wl')

    def test_without_an_object_the_events_answer(self, monkeypatch):
        self._setup(monkeypatch, [
            self._make_event('Killing', 'Stopping container ray-node', at=12),
            self._make_event(
                'Stopped', 'Exceeded the PodsReady timeout default/wl', at=10),
        ])
        assert instance._get_pod_deletion_reason(
            context='ctx', namespace='ns', cluster_name='cn',
            pod_name='pod-0') == ('Stopped by Kueue: Exceeded the PodsReady '
                                  'timeout default/wl')

    def test_events_from_before_the_pod_are_not_evidence(self, monkeypatch):
        """Pod names are a function of the cluster name and Kubernetes keeps
        events for an hour, so what removed a previous pod of the same name is
        still on file."""
        self._setup(monkeypatch, [
            self._make_event('Stopped',
                             'Exceeded the PodsReady timeout default/old',
                             at=-1800),
        ])
        assert instance._get_pod_deletion_reason(context='ctx',
                                                 namespace='ns',
                                                 cluster_name='cn',
                                                 pod_name='pod-0',
                                                 since=_PODS_CREATED_AT) is None

    def test_without_a_cluster_nothing_is_recorded(self, monkeypatch):
        """Callers that have no cluster to record the events against still
        get the reason."""
        _, gus = self._setup(monkeypatch, [
            self._make_event('Evicted',
                             'The node was low on resource: ephemeral-storage',
                             type_='Warning',
                             at=10),
        ])
        assert instance._get_pod_deletion_reason(
            context='ctx', namespace='ns', cluster_name=None,
            pod_name='pod-0') == ('Evicted: The node was low on resource: '
                                  'ephemeral-storage')
        assert not gus.add_cluster_event.called

    def test_a_failed_lookup_is_not_raised(self, monkeypatch):
        """It runs on a launch that is already failing; the deletion is what
        the user needs to hear, not a transport error from the lookup."""

        def explode(*args, **kwargs):
            del args, kwargs  # unused
            raise urllib3.exceptions.ReadTimeoutError(None, '/api', 'timed out')

        self._setup(monkeypatch, [])
        monkeypatch.setattr(instance, '_get_pod_events', explode)
        assert instance._get_pod_deletion_reason(
            context='ctx', namespace='ns', cluster_name='cn',
            pod_name='pod-0') is None


class TestPodEventsSince:
    """Where a pod's own event history starts, which bounds what may be read
    as evidence about it."""

    @staticmethod
    def _make_node(name, created_at):
        node = mock.MagicMock()
        node.metadata.name = name
        node.metadata.creation_timestamp = created_at
        return node

    def test_a_reused_pod_is_bounded_by_its_own_creation(self):
        """Relaunching a cluster that is still INIT reuses the pod an earlier
        request created, and that pod's events -- older than this launch --
        are exactly the ones that explain it."""
        created_at = _PODS_CREATED_AT - datetime.timedelta(seconds=1800)
        since = instance._pod_events_since(
            [self._make_node('pod-0', created_at)], _PODS_CREATED_AT)
        assert since == {'pod-0': created_at}

    def test_an_unstamped_object_falls_back_to_the_launch(self):
        since = instance._pod_events_since([self._make_node('pod-0', None)],
                                           _PODS_CREATED_AT)
        assert since == {'pod-0': _PODS_CREATED_AT}

    def test_a_naive_timestamp_is_read_as_utc(self):
        naive = datetime.datetime(2025, 1, 1)
        since = instance._pod_events_since([self._make_node('pod-0', naive)],
                                           None)
        assert since == {'pod-0': _PODS_CREATED_AT}


class TestPodFailureReasonFromEvents:
    """The status-refresh path's event fallback, which now recognises every
    deletion cause rather than only a kubelet eviction."""

    _make_event = staticmethod(_make_deleted_pod_event)

    def test_a_queue_eviction_is_reported(self, monkeypatch):
        monkeypatch.setattr(
            instance, '_get_pod_events', lambda *a, **kw: [
                self._make_event('Stopped',
                                 'Exceeded the PodsReady timeout default/wl')
            ])
        assert instance._get_pod_failure_reason_from_events(
            'ctx', 'ns',
            'pod-0') == ('Stopped by Kueue: Exceeded the PodsReady timeout '
                         'default/wl')

    def test_a_kubelet_eviction_reads_as_it_always_did(self, monkeypatch):
        monkeypatch.setattr(
            instance, '_get_pod_events', lambda *a, **kw: [
                self._make_event('Evicted',
                                 'The node was low on resource: memory.',
                                 type_='Warning')
            ])
        assert instance._get_pod_failure_reason_from_events(
            'ctx', 'ns',
            'pod-0') == 'Evicted: The node was low on resource: memory.'

    def test_a_pod_with_nothing_to_say_reports_nothing(self, monkeypatch):
        monkeypatch.setattr(
            instance, '_get_pod_events', lambda *a, **kw:
            [self._make_event('Scheduled', 'Successfully assigned ns/p to n')])
        assert instance._get_pod_failure_reason_from_events(
            'ctx', 'ns', 'pod-0') is None


class TestGetPodMissingReason:
    """The reason a status refresh and _wait_for_pods_to_run report for a pod
    that is no longer listed."""

    _make_event = staticmethod(_make_deleted_pod_event)

    @staticmethod
    def _setup(monkeypatch, pod_events, duplicate_events=False):
        monkeypatch.setattr(instance, '_get_pod_events',
                            lambda *a, **kw: list(pod_events))
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: mock.MagicMock())
        gus = mock.MagicMock()
        if duplicate_events:
            gus.add_cluster_event.side_effect = (
                db_utils.UniqueConstraintViolationError('duplicate'))
        # No node-level cause recorded for the cluster.
        gus.get_cluster_events.return_value = []
        monkeypatch.setattr(instance, 'global_user_state', gus)
        return gus

    def test_an_eviction_in_the_pods_events_is_reported(self, monkeypatch):
        self._setup(monkeypatch, [
            self._make_event('Stopped',
                             'Exceeded the PodsReady timeout default/wl')
        ])
        assert instance._get_pod_missing_reason(
            'ctx', 'ns', 'cn', 'pod-0',
            True) == ('Stopped by Kueue: Exceeded the PodsReady timeout '
                      'default/wl')

    def test_events_that_were_all_seen_before_report_nothing(self, monkeypatch):
        """A status refresh runs on a loop; re-reporting the same failure on
        every pass is what the de-duplication is there to prevent."""
        self._setup(monkeypatch, [
            self._make_event('Stopped',
                             'Exceeded the PodsReady timeout default/wl')
        ],
                    duplicate_events=True)
        assert instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0',
                                                True) is None

    @staticmethod
    def _keyed_store(gus, recorded_before=()):
        """add_cluster_event that rejects a repeated (reason, second) key,
        as the cluster_events table does."""
        keys = set(recorded_before)
        recorded = []

        def add(cluster_name, status, reason, event_type, **kwargs):
            del cluster_name, status, event_type
            key = (reason, kwargs['transitioned_at'])
            if key in keys:
                raise db_utils.UniqueConstraintViolationError('duplicate')
            keys.add(key)
            recorded.append(reason)

        gus.add_cluster_event.side_effect = add
        return recorded

    def test_identical_events_in_one_second_do_not_stop_the_walk(
            self, monkeypatch):
        """Kueue emits the same event twice in one second; the walk must
        still reach the older event that explains the deletion."""
        done = 'Workload ns/wl is declared finished'
        gus = self._setup(monkeypatch, [
            self._make_event('FinishedWorkload', done, at=30),
            self._make_event('FinishedWorkload', done, at=28),
            self._make_event('FinishedWorkload', done, at=28),
            self._make_event('Stopped', 'Exceeded the PodsReady timeout', at=0),
        ])
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            f'[kubernetes pod pod-0] FinishedWorkload {done}',
            f'[kubernetes pod pod-0] FinishedWorkload {done}',
            '[kubernetes pod pod-0] Stopped Exceeded the PodsReady timeout',
        ]

    def test_identical_node_events_in_one_second_do_not_stop_the_walk(
            self, monkeypatch):
        gus = self._setup(monkeypatch, [
            self._make_event('Scheduled',
                             'Successfully assigned ns/pod-0 to n1')
        ])
        not_ready = self._make_event('NodeNotReady',
                                     'Node n1 is not ready',
                                     at=20)
        api = mock.MagicMock()
        api.list_namespaced_event.return_value.items = [
            not_ready, not_ready,
            self._make_event('DeletingNode', 'Deleting node n1', at=0)
        ]
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded[-1] == ('[kubernetes node n1] DeletingNode Deleting '
                                'node n1')

    def test_an_earlier_walks_node_event_stops_the_node_walk(self, monkeypatch):
        gus = self._setup(monkeypatch, [
            self._make_event('Scheduled',
                             'Successfully assigned ns/pod-0 to n1')
        ])
        seen_before = self._make_event('NodeNotReady',
                                       'Node n1 is not ready',
                                       at=10)
        api = mock.MagicMock()
        api.list_namespaced_event.return_value.items = [
            self._make_event('DeletingNode', 'Deleting node n1', at=20),
            seen_before,
            self._make_event('RegisteredNode', 'Node n1 registered', at=0)
        ]
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        recorded = self._keyed_store(
            gus, [('[kubernetes node n1] NodeNotReady Node n1 is not ready',
                   int(seen_before.metadata.creation_timestamp.timestamp()))])
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            '[kubernetes pod pod-0] Scheduled Successfully assigned ns/pod-0 '
            'to n1', '[kubernetes node n1] DeletingNode Deleting node n1'
        ]

    def test_a_same_named_predecessors_events_are_not_recorded(
            self, monkeypatch):
        """A relaunch reuses the pod name; the previous pod's events are
        still listed for about an hour and must not land on this cluster."""
        gus = self._setup(monkeypatch, [
            self._make_event('Killing', 'Stopping container', at=400),
            self._make_event(
                'Scheduled', 'Successfully assigned ns/pod-0 to new', at=310),
            self._make_event(
                'Stopped', 'Exceeded the PodsReady timeout', at=100),
            self._make_event(
                'Scheduled', 'Successfully assigned ns/pod-0 to old', at=0),
        ])
        provisioned = _PODS_CREATED_AT + datetime.timedelta(seconds=300)
        gus.get_cluster_events.side_effect = (
            lambda *a, include_timestamps=False, **kw: [{
                'reason': 'Provisioning',
                'transitioned_at': int(provisioned.timestamp())
            }] if include_timestamps else [])
        api = mock.MagicMock()
        api.list_namespaced_event.return_value.items = []
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            '[kubernetes pod pod-0] Killing Stopping container',
            '[kubernetes pod pod-0] Scheduled Successfully assigned ns/pod-0 '
            'to new'
        ]
        # The node is the current pod's, not the predecessor's.
        assert 'involvedObject.name=new' in (
            api.list_namespaced_event.call_args.kwargs['field_selector'])

    @staticmethod
    def _provisioned_at(gus, seconds):
        provisioned = _PODS_CREATED_AT + datetime.timedelta(seconds=seconds)
        gus.get_cluster_events.side_effect = (
            lambda *a, include_timestamps=False, **kw: [{
                'reason': 'Provisioning',
                'transitioned_at': int(provisioned.timestamp())
            }] if include_timestamps else [])

    def _pod_event(self, reason, message, at, uid):
        event = self._make_event(reason, message, at=at)
        event.involved_object.uid = uid
        return event

    def test_a_predecessor_inside_the_skew_allowance_is_not_recorded(
            self, monkeypatch):
        """A recovery relaunches right after a preemption, so the previous
        pod's last events fall inside the clock-skew allowance."""
        gus = self._setup(monkeypatch, [
            self._pod_event('Started', 'Started container', 320, 'new'),
            self._pod_event('Stopped', 'Exceeded the PodsReady timeout', 270,
                            'old'),
        ])
        self._provisioned_at(gus, 300)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == ['[kubernetes pod pod-0] Started Started container']

    def test_a_late_event_of_the_predecessor_does_not_hide_the_current_pod(
            self, monkeypatch):
        """A kubelet reconnecting after a force-delete can post an event for
        the old pod after the current pod's own events."""
        gus = self._setup(monkeypatch, [
            self._pod_event('Killing', 'Stopping container', 330, 'old'),
            self._pod_event('Started', 'Started container', 320, 'new'),
            self._pod_event('Scheduled',
                            'Successfully assigned ns/pod-0 to new', 310,
                            'new'),
            self._pod_event('Stopped', 'Exceeded the PodsReady timeout', 270,
                            'old'),
        ])
        self._provisioned_at(gus, 300)
        api = mock.MagicMock()
        api.list_namespaced_event.return_value.items = []
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            '[kubernetes pod pod-0] Started Started container',
            '[kubernetes pod pod-0] Scheduled Successfully assigned ns/pod-0 '
            'to new'
        ]
        assert 'involvedObject.name=new' in (
            api.list_namespaced_event.call_args.kwargs['field_selector'])

    def test_a_late_event_of_the_predecessor_between_the_current_pods(
            self, monkeypatch):
        """The old pod's other events are past the bound, so the late one is
        all that is left of it."""
        gus = self._setup(monkeypatch, [
            self._pod_event('Started', 'Started container', 320, 'new'),
            self._pod_event('Killing', 'Stopping container', 315, 'old'),
            self._pod_event('Scheduled',
                            'Successfully assigned ns/pod-0 to new', 310,
                            'new'),
        ])
        self._provisioned_at(gus, 300)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            '[kubernetes pod pod-0] Started Started container',
            '[kubernetes pod pod-0] Scheduled Successfully assigned ns/pod-0 '
            'to new'
        ]

    def test_an_unscheduled_pod_is_not_mistaken_for_its_predecessor(
            self, monkeypatch):
        """The predecessor was scheduled inside the clock-skew allowance; the
        current pod was deleted before it was scheduled."""
        gus = self._setup(monkeypatch, [
            self._pod_event('Stopped', 'Exceeded the PodsReady timeout', 320,
                            'new'),
            self._pod_event('Scheduled',
                            'Successfully assigned ns/pod-0 to old', 270,
                            'old'),
        ])
        self._provisioned_at(gus, 300)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            '[kubernetes pod pod-0] Stopped Exceeded the PodsReady timeout'
        ]

    def test_the_bound_is_the_clusters_first_status_event(self, monkeypatch):
        gus = self._setup(
            monkeypatch,
            [self._make_event('Killing', 'Stopping container', at=350)])
        gus.get_cluster_events.side_effect = (
            lambda *a, include_timestamps=False, **kw: [{
                'reason': reason,
                'transitioned_at': int((_PODS_CREATED_AT + datetime.timedelta(
                    seconds=at)).timestamp())
            } for reason, at in (('Provisioning', 300), ('Up', 500))]
            if include_timestamps else [])
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == ['[kubernetes pod pod-0] Killing Stopping container']

    def test_a_cluster_without_a_record_is_not_bounded(self, monkeypatch):
        gus = self._setup(
            monkeypatch,
            [self._make_event('Killing', 'Stopping container', at=0)])

        def events(*a, include_timestamps=False, **kw):
            if include_timestamps:
                raise ValueError('Hash for cluster cn not found.')
            return []

        gus.get_cluster_events.side_effect = events
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == ['[kubernetes pod pod-0] Killing Stopping container']

    def test_node_events_before_the_launch_are_not_recorded(self, monkeypatch):
        gus = self._setup(monkeypatch, [
            self._make_event(
                'Scheduled', 'Successfully assigned ns/pod-0 to n1', at=310)
        ])
        self._provisioned_at(gus, 300)
        api = mock.MagicMock()
        api.list_namespaced_event.return_value.items = [
            self._make_event('DeletingNode', 'Deleting node n1', at=0)
        ]
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        recorded = self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == [
            '[kubernetes pod pod-0] Scheduled Successfully assigned ns/pod-0 '
            'to n1'
        ]

    def test_only_the_current_launchs_events_are_returned(self, monkeypatch):
        """The caller derives the deletion reason from what is returned."""
        current = self._make_event('Killing', 'Stopping container', at=400)
        gus = self._setup(monkeypatch, [
            current,
            self._make_event('Stopped', 'Exceeded the PodsReady timeout', at=0),
        ])
        self._provisioned_at(gus, 300)
        self._keyed_store(gus)
        events, _ = instance._record_pod_missing_events('ctx', 'ns', 'cn',
                                                        'pod-0', True)
        assert events == [current]

    def test_a_predecessors_node_is_not_read_for_an_unscheduled_pod(
            self, monkeypatch):
        gus = self._setup(monkeypatch, [
            self._make_event(
                'FailedScheduling', '0/1 nodes are available', at=310),
            self._make_event(
                'Scheduled', 'Successfully assigned ns/pod-0 to old', at=0),
        ])
        provisioned = _PODS_CREATED_AT + datetime.timedelta(seconds=300)
        gus.get_cluster_events.side_effect = (
            lambda *a, include_timestamps=False, **kw: [{
                'reason': 'Provisioning',
                'transitioned_at': int(provisioned.timestamp())
            }] if include_timestamps else [])
        api = mock.MagicMock()
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        self._keyed_store(gus)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        api.list_namespaced_event.assert_not_called()

    def test_an_event_recorded_by_an_earlier_walk_stops_it(self, monkeypatch):
        stopped = self._make_event('Stopped',
                                   'Exceeded the PodsReady timeout',
                                   at=10)
        gus = self._setup(monkeypatch, [
            self._make_event('Killing', 'Stopping container', at=20), stopped,
            self._make_event('Started', 'Started container', at=0)
        ])
        recorded = self._keyed_store(
            gus,
            [('[kubernetes pod pod-0] Stopped Exceeded the PodsReady '
              'timeout', int(stopped.metadata.creation_timestamp.timestamp()))])
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0', True)
        assert recorded == ['[kubernetes pod pod-0] Killing Stopping container']

    def test_a_scheduling_complaint_is_not_a_missing_reason(self, monkeypatch):
        """Anything this returns is treated as an identified cause by the
        status refresh, which records it against the cluster."""
        self._setup(monkeypatch, [
            self._make_event('FailedScheduling',
                             '0/1 nodes are available: 1 Insufficient cpu.',
                             type_='Warning')
        ])
        assert instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-0',
                                                True) is None

    @pytest.mark.parametrize(
        'make_error',
        [
            # What an API server answers when listing the events of a large
            # namespace runs past its own request timeout.
            lambda: kubernetes.api_exception()
            (status=504, reason='Gateway Timeout'),
            # What the client raises when its own timeout fires first.
            lambda: urllib3.exceptions.MaxRetryError(
                None, '/api/v1/namespaces/ns/events',
                urllib3.exceptions.ReadTimeoutError(None, None,
                                                    'Read timed out.')),
        ],
        ids=['server_timeout', 'client_timeout'])
    def test_a_failed_events_lookup_reports_no_reason(self, monkeypatch,
                                                      make_error):
        """The events only explain why the pod went away; failing to read
        them must not fail the caller, which still has to learn that the pod
        is gone."""
        gus = self._setup(monkeypatch, [])

        def fail(*args, **kwargs):
            del args, kwargs
            raise make_error()

        monkeypatch.setattr(instance, '_get_pod_events', fail)
        assert instance._get_missing_pod_reasons('ctx', 'ns', 'cn',
                                                 ['pod-0']) == {
                                                     'pod-0': None
                                                 }
        gus.add_cluster_event.assert_not_called()

    def test_lookups_stop_after_the_first_failure(self, monkeypatch):
        """Every lookup lists events in the same namespace, so after one
        fails the rest are skipped instead of each waiting for its own
        timeout. Reasons found before the failure are kept."""
        self._setup(monkeypatch, [
            self._make_event(
                'Stopped', 'Exceeded the PodsReady timeout default/wl', at=20),
        ])
        looked_up = []
        real_get_pod_events = instance._get_pod_events

        def fail_after_the_first(context, namespace, pod_name):
            looked_up.append(pod_name)
            if len(looked_up) > 1:
                raise kubernetes.api_exception()(status=504,
                                                 reason='Gateway Timeout')
            return real_get_pod_events(context, namespace, pod_name)

        monkeypatch.setattr(instance, '_get_pod_events', fail_after_the_first)
        assert instance._get_missing_pod_reasons(
            'ctx', 'ns', 'cn', ['pod-0', 'pod-1', 'pod-2', 'pod-3']) == {
                'pod-0': ('Stopped by Kueue: Exceeded the PodsReady timeout '
                          'default/wl'),
                'pod-1': None,
                'pod-2': None,
                'pod-3': None,
            }
        assert looked_up == ['pod-0', 'pod-1']

    def test_a_failed_node_lookup_keeps_the_pods_own_reason(self, monkeypatch):
        gus = self._setup(monkeypatch, [
            self._make_event(
                'Stopped', 'Exceeded the PodsReady timeout default/wl', at=20),
            self._make_event(
                'Scheduled', 'Successfully assigned ns/pod-0 to n1', at=10),
        ])
        api = mock.MagicMock()
        api.list_namespaced_event.side_effect = kubernetes.api_exception()(
            status=504, reason='Gateway Timeout')
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        recorded = self._keyed_store(gus)
        assert instance._get_pod_missing_reason(
            'ctx', 'ns', 'cn', 'pod-0',
            True) == ('Stopped by Kueue: Exceeded the PodsReady timeout '
                      'default/wl')
        api.list_namespaced_event.assert_called_once()
        assert recorded == [
            '[kubernetes pod pod-0] Stopped Exceeded the PodsReady timeout '
            'default/wl',
            '[kubernetes pod pod-0] Scheduled Successfully assigned ns/pod-0 '
            'to n1',
        ]

    def _setup_scheduled_pods_with_failing_node_lookups(self, monkeypatch):
        """Each pod's own events read fine and name a node of its own; every
        listing of a node's events times out."""
        gus = self._setup(monkeypatch, [])
        looked_up = []

        def get_pod_events(context, namespace, pod_name):
            del context, namespace
            looked_up.append(pod_name)
            return [
                self._make_event('Stopped',
                                 'Exceeded the PodsReady timeout default/wl',
                                 at=20),
                self._make_event('Scheduled',
                                 f'Successfully assigned ns/{pod_name} to '
                                 f'node-of-{pod_name}',
                                 at=10),
            ]

        monkeypatch.setattr(instance, '_get_pod_events', get_pod_events)
        api = mock.MagicMock()
        api.list_namespaced_event.side_effect = kubernetes.api_exception()(
            status=504, reason='Gateway Timeout')
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: api)
        return gus, api, looked_up

    def test_node_lookups_stop_after_the_first_failure(self, monkeypatch):
        """The node lookups list events in the same namespace too, so after
        one fails the remaining pods' nodes are not looked up. Each pod's own
        events are still read and recorded, and give its reason."""
        gus, api, looked_up = (
            self._setup_scheduled_pods_with_failing_node_lookups(monkeypatch))
        recorded = self._keyed_store(gus)
        pod_names = ['pod-0', 'pod-1', 'pod-2']
        stopped = 'Stopped by Kueue: Exceeded the PodsReady timeout default/wl'
        assert instance._get_missing_pod_reasons(
            'ctx', 'ns', 'cn',
            pod_names) == {name: stopped for name in pod_names}
        assert looked_up == pod_names
        api.list_namespaced_event.assert_called_once()
        assert api.list_namespaced_event.call_args.kwargs['field_selector'] == (
            'involvedObject.kind=Node,involvedObject.name=node-of-pod-0')
        assert recorded == [
            line for name in pod_names for line in (
                f'[kubernetes pod {name}] Stopped Exceeded the PodsReady '
                'timeout default/wl',
                f'[kubernetes pod {name}] Scheduled Successfully assigned '
                f'ns/{name} to node-of-{name}',
            )
        ]

    def test_a_failed_node_lookup_affects_only_its_own_call(self, monkeypatch):
        """A later status refresh tries the node lookup again, and a lookup
        made outside _get_missing_pod_reasons is not affected at all."""
        _, api, _ = self._setup_scheduled_pods_with_failing_node_lookups(
            monkeypatch)
        for _ in range(2):
            instance._get_missing_pod_reasons('ctx', 'ns', 'cn',
                                              ['pod-0', 'pod-1'])
        assert api.list_namespaced_event.call_count == 2
        assert instance._missing_pod_lookup_pass.get() is None
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-2', True)
        instance._get_pod_missing_reason('ctx', 'ns', 'cn', 'pod-3', False)
        assert api.list_namespaced_event.call_count == 4


@pytest.mark.parametrize('pod_names', [
    ['test-cluster-head'],
    ['test-cluster-head', 'test-cluster-worker1', 'test-cluster-worker2'],
],
                         ids=['one_pod', 'three_pods'])
def test_query_instances_reports_a_pod_missing_when_its_events_time_out(
        monkeypatch, pod_names):
    """A missing pod is reported as gone even when its events cannot be read.

    The status check raised instead, so a managed job whose pod was preempted
    was never recovered for as long as the events lookup kept timing out.
    With several missing pods only the first is looked up: the others would
    time out the same way, each after its own timeout.
    """
    monkeypatch.setattr(instance, 'list_namespaced_pod', lambda *a, **kw: [])
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_namespace_from_config',
        lambda *args: 'default')
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_control_context_from_config',
        lambda *args: 'test-context')
    looked_up = []

    def time_out(context, namespace, pod_name):
        del context, namespace
        looked_up.append(pod_name)
        raise kubernetes.api_exception()(status=504, reason='Gateway Timeout')

    monkeypatch.setattr(instance, '_get_pod_events', time_out)
    provider_config = {
        'namespace': 'default',
        'services': [{
            'spec': {
                'selector': {
                    'component': name
                }
            }
        } for name in pod_names],
    }

    assert instance.query_instances(
        cluster_name='test-cluster',
        cluster_name_on_cloud='test-cluster-on-cloud',
        provider_config=provider_config,
        non_terminated_only=False) == {
            name: (None, None) for name in pod_names
        }
    assert looked_up == ['test-cluster-head']
    assert instance.query_instances(
        cluster_name='test-cluster',
        cluster_name_on_cloud='test-cluster-on-cloud',
        provider_config=provider_config) == {}
    assert looked_up == ['test-cluster-head', 'test-cluster-head']


# ---------------------------------------------------------------------------
# Helpers and tests for _condensed_pod_reason()
# ---------------------------------------------------------------------------


def _make_mock_pod(phase='Failed',
                   deletion_timestamp=None,
                   conditions=None,
                   container_statuses=None,
                   init_container_statuses=None):
    """Helper to build a mock pod with the given status fields."""
    pod = mock.MagicMock()
    pod.metadata.name = 'test-pod'
    pod.metadata.deletion_timestamp = deletion_timestamp
    pod.status.phase = phase
    pod.status.start_time = None
    pod.status.conditions = conditions or []
    pod.status.container_statuses = container_statuses or []
    pod.status.init_container_statuses = init_container_statuses or []
    # A real pod has no pod-level kubelet reason unless evicted/preempted;
    # leave it unset so condition/container-derived reasons are exercised.
    pod.status.reason = None
    pod.status.message = None
    return pod


def _make_condition(type_,
                    reason,
                    message='',
                    status='True',
                    last_transition_time=None):
    cond = mock.MagicMock()
    cond.type = type_
    cond.reason = reason
    cond.message = message
    cond.status = status
    cond.last_transition_time = last_transition_time
    return cond


def _make_container_status(name='main',
                           terminated_reason=None,
                           terminated_exit_code=None,
                           terminated_finished_at=None,
                           waiting_reason=None,
                           waiting_message=None):
    cs = mock.MagicMock()
    cs.name = name
    cs.state.terminated = None
    cs.state.waiting = None
    if terminated_reason is not None:
        cs.state.terminated = mock.MagicMock()
        cs.state.terminated.reason = terminated_reason
        cs.state.terminated.exit_code = terminated_exit_code or 1
        cs.state.terminated.finished_at = terminated_finished_at
        cs.state.terminated.message = None
    if waiting_reason is not None:
        cs.state.waiting = mock.MagicMock()
        cs.state.waiting.reason = waiting_reason
        cs.state.waiting.message = waiting_message
    return cs


class TestCondensedPodReason:
    """Tests for _condensed_pod_reason()."""

    def test_oom_killed(self):
        container = _make_container_status(terminated_reason='OOMKilled',
                                           terminated_exit_code=137)
        pod = _make_mock_pod(conditions=[_make_condition('Ready', 'False')],
                             container_statuses=[container])
        result = instance._condensed_pod_reason(pod)
        assert 'OOMKilled' in result
        assert '137' in result

    def test_kueue_preemption(self):
        conditions = [
            _make_condition('Ready', 'False'),
            _make_condition('TerminationTarget', 'PreemptedByWorkloadPriority',
                            'Higher priority workload scheduled'),
        ]
        pod = _make_mock_pod(conditions=conditions)
        result = instance._condensed_pod_reason(pod)
        assert 'Preempted by Kueue' in result
        assert 'PreemptedByWorkloadPriority' in result

    def test_disruption(self):
        conditions = [
            _make_condition('Ready', 'False'),
            _make_condition('DisruptionTarget', 'EvictionByKueue',
                            'Preempted to accommodate a higher priority'),
        ]
        pod = _make_mock_pod(conditions=conditions)
        result = instance._condensed_pod_reason(pod)
        assert 'Disrupted' in result

    def test_image_pull_backoff_from_waiting(self):
        container = _make_container_status(
            waiting_reason='ImagePullBackOff',
            waiting_message='Back-off pulling image "nvcr.io/foo:bad"')
        pod = _make_mock_pod(phase='Failed',
                             conditions=[_make_condition('Ready', 'False')],
                             container_statuses=[container])
        result = instance._condensed_pod_reason(pod)
        assert 'ImagePullBackOff' in result
        assert 'nvcr.io/foo:bad' in result

    def test_crash_loop_from_terminated(self):
        container = _make_container_status(terminated_reason='Error',
                                           terminated_exit_code=1)
        pod = _make_mock_pod(conditions=[_make_condition('Ready', 'False')],
                             container_statuses=[container])
        result = instance._condensed_pod_reason(pod)
        assert 'Error' in result
        assert 'exit code 1' in result

    def test_terminated_no_reason(self):
        """When terminated.reason is None, should show exit code cleanly."""
        container = mock.MagicMock()
        container.state.waiting = None
        container.state.terminated = mock.MagicMock()
        container.state.terminated.reason = None
        container.state.terminated.exit_code = 137
        pod = _make_mock_pod(conditions=[_make_condition('Ready', 'False')],
                             container_statuses=[container])
        result = instance._condensed_pod_reason(pod)
        assert result == 'Terminated with exit code 137'

    def test_unknown_fallback(self):
        pod = _make_mock_pod(conditions=[_make_condition('Ready', 'False')],
                             container_statuses=[])
        result = instance._condensed_pod_reason(pod)
        assert 'Terminated unexpectedly' in result


class TestInsufficientResourcesMsg:
    """Tests for _insufficient_resources_msg with last_error_reason."""

    def _make_provisioner(self):
        provisioner = cloud_vm_ray_backend.RetryingVmProvisioner.__new__(
            cloud_vm_ray_backend.RetryingVmProvisioner)
        return provisioner

    def test_includes_error_reason_for_k8s(self):
        provisioner = self._make_provisioner()
        k8s_resource = mock.MagicMock()
        k8s_resource.zone = None
        k8s_resource.region = 'my-context'
        k8s_resource.cloud = clouds.Kubernetes()
        requested = {k8s_resource}

        msg = provisioner._insufficient_resources_msg(
            k8s_resource,
            requested,
            None,
            last_error_reason='OOMKilled (exit code 137)')
        assert 'OOMKilled (exit code 137)' in msg
        assert 'my-context' in msg

    def test_no_error_reason_falls_back(self):
        provisioner = self._make_provisioner()
        k8s_resource = mock.MagicMock()
        k8s_resource.zone = None
        k8s_resource.region = 'my-context'
        k8s_resource.cloud = clouds.Kubernetes()
        requested = {k8s_resource}

        msg = provisioner._insufficient_resources_msg(k8s_resource,
                                                      requested,
                                                      None,
                                                      last_error_reason=None)
        assert 'Failed to acquire resources' in msg
        assert 'my-context' in msg
        assert 'OOMKilled' not in msg


@pytest.fixture()
def mock_format_resource(monkeypatch):
    """Mock format_resource to avoid needing real Resources objects."""
    monkeypatch.setattr(
        'sky.backends.cloud_vm_ray_backend.resources_utils.format_resource',
        lambda resource, simplified_only=False:
        ('H100:1, cpus=4, mem=16', None))


class TestProvisionFailureBlocks:
    """Tests for _format_provision_failure_blocks."""

    def _make_k8s_resource(self,
                           infra_str='Kubernetes (in-cluster)',
                           region='in-cluster'):
        resource = mock.MagicMock()
        resource.infra.formatted_str.return_value = infra_str
        resource.cloud = clouds.Kubernetes()
        resource.region = region
        return resource

    def _make_aws_resource(self, infra_str='AWS (us-east-1)'):
        resource = mock.MagicMock()
        resource.infra.formatted_str.return_value = infra_str
        resource.cloud = clouds.AWS()
        return resource

    def test_single_failure_block(self, mock_format_resource):
        resource = self._make_k8s_resource()
        exc = sky_exceptions.ResourcesUnavailableError(
            'Failed to acquire resources in context in-cluster. '
            'Reason: OOMKilled (exit code 137)')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert '\u2717 Kubernetes (in-cluster)' in result
        assert 'OOMKilled' in result

    def test_hint_for_image_pull(self, mock_format_resource):
        resource = self._make_k8s_resource()
        exc = sky_exceptions.ResourcesUnavailableError(
            'Reason: ImagePullBackOff: nvcr.io/foo:bad - manifest unknown')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert 'Hint:' in result
        assert 'image' in result.lower() or 'registry' in result.lower()

    def test_hint_for_oom(self, mock_format_resource):
        resource = self._make_k8s_resource()
        exc = sky_exceptions.ResourcesUnavailableError(
            'Reason: OOMKilled (exit code 137)')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert 'Hint:' in result
        assert 'memory' in result.lower()

    def test_hint_for_insufficient_includes_url_and_kubectl(
            self, mock_format_resource, monkeypatch):
        """Insufficient hint links the dashboard infra page scoped to the
        failing context and also mentions `kubectl describe nodes`."""
        monkeypatch.setattr(
            'sky.backends.cloud_vm_ray_backend.server_common.get_server_url',
            lambda: 'http://api.example.com')
        resource = self._make_k8s_resource(region='my-cluster-context')
        exc = sky_exceptions.ResourcesUnavailableError(
            'Reason: Insufficient nvidia.com/gpu')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert 'Hint:' in result
        assert 'kubectl describe nodes' in result
        assert ('http://api.example.com/dashboard/infra/my-cluster-context'
                in result)

    def test_hint_falls_back_when_url_resolution_fails(self,
                                                       mock_format_resource,
                                                       monkeypatch):
        """If get_server_url raises, the hint should still render (with a
        generic fallback) rather than crash the failure-rendering path."""

        def _boom():
            raise RuntimeError('no api server endpoint configured')

        monkeypatch.setattr(
            'sky.backends.cloud_vm_ray_backend.server_common.get_server_url',
            _boom)
        resource = self._make_k8s_resource(region='my-cluster-context')
        exc = sky_exceptions.ResourcesUnavailableError(
            'Reason: Insufficient nvidia.com/gpu')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert 'Hint:' in result
        assert 'kubectl describe nodes' in result
        # Generic fallback text used when URL resolution fails.
        assert 'SkyPilot dashboard infra page' in result
        # Placeholder must not leak through.
        assert '{dashboard_url}' not in result

    def test_no_hint_for_unknown_k8s_failure(self, mock_format_resource):
        """K8s block with no recognized failure substring gets no hint."""
        resource = self._make_k8s_resource()
        exc = sky_exceptions.ResourcesUnavailableError(
            'Some unrecognized cluster failure.')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert 'Hint:' not in result

    def test_no_hint_for_non_k8s_cloud(self, mock_format_resource):
        """Hints don't fire for non-k8s clouds even if substring matches.

        Prevents AWS messages like 'InsufficientInstanceCapacity' from
        triggering the k8s insufficient-resources hint.
        """
        resource = self._make_aws_resource()
        exc = sky_exceptions.ResourcesUnavailableError(
            'InsufficientInstanceCapacity: no A100 capacity in us-east-1.')
        result = cloud_vm_ray_backend._format_provision_failure_blocks(
            {resource: exc})
        assert 'Hint:' not in result
        assert 'dashboard' not in result

    def test_multiple_failures_mixed_clouds(self, mock_format_resource):
        r1 = self._make_k8s_resource()
        r2 = self._make_aws_resource()
        exc1 = sky_exceptions.ResourcesUnavailableError(
            'Reason: OOMKilled (exit code 137)')
        exc2 = sky_exceptions.ResourcesUnavailableError(
            'No capacity in us-east-1.')
        result = cloud_vm_ray_backend._format_provision_failure_blocks({
            r1: exc1,
            r2: exc2
        })
        assert '\u2717 Kubernetes (in-cluster)' in result
        assert '\u2717 AWS (us-east-1)' in result
        # K8s block has the OOM hint
        assert 'memory' in result.lower()


class TestFullPipeline:
    """Integration test: KubernetesError message → retry loop → block output."""

    def test_oom_reason_reaches_block_output(self, mock_format_resource):
        """Verify OOMKilled flows from exception through to block rendering."""
        k8s_error = config_lib.KubernetesError(
            'Pod test-pod failed: OOMKilled (exit code 137). '
            'Run `sky logs --provision test-cluster` for more details.')
        last_error_reason = str(k8s_error)

        backend = cloud_vm_ray_backend.RetryingVmProvisioner.__new__(
            cloud_vm_ray_backend.RetryingVmProvisioner)
        k8s_resource = mock.MagicMock()
        k8s_resource.zone = None
        k8s_resource.region = 'my-context'
        k8s_resource.cloud = clouds.Kubernetes()
        msg = backend._insufficient_resources_msg(
            k8s_resource, {k8s_resource},
            None,
            last_error_reason=last_error_reason)

        exc = sky_exceptions.ResourcesUnavailableError(msg)
        blocks = cloud_vm_ray_backend._format_provision_failure_blocks(
            {k8s_resource: exc})
        assert 'OOMKilled' in blocks
        assert 'exit code 137' in blocks
        assert 'Hint:' in blocks
        assert 'memory' in blocks.lower()

    def test_image_pull_reason_reaches_block_output(self, mock_format_resource):
        """Verify ImagePullBackOff flows end-to-end."""
        k8s_error = config_lib.KubernetesError(
            'Pod test-pod failed: ImagePullBackOff: '
            'Back-off pulling image "nvcr.io/nvidia/pytorch:bad-tag". '
            'Run `sky logs --provision test-cluster` for more details.')
        last_error_reason = str(k8s_error)

        backend = cloud_vm_ray_backend.RetryingVmProvisioner.__new__(
            cloud_vm_ray_backend.RetryingVmProvisioner)
        k8s_resource = mock.MagicMock()
        k8s_resource.zone = None
        k8s_resource.region = 'my-context'
        k8s_resource.cloud = clouds.Kubernetes()
        msg = backend._insufficient_resources_msg(
            k8s_resource, {k8s_resource},
            None,
            last_error_reason=last_error_reason)

        exc = sky_exceptions.ResourcesUnavailableError(msg)
        blocks = cloud_vm_ray_backend._format_provision_failure_blocks(
            {k8s_resource: exc})
        assert 'ImagePullBackOff' in blocks
        assert 'nvcr.io/nvidia/pytorch:bad-tag' in blocks
        assert 'Hint:' in blocks
        assert 'image' in blocks.lower() or 'registry' in blocks.lower()


class TestWaitForPodsToRunLaunchProgressEmit:
    """Tests for the LAUNCH_PROGRESS emit added to _wait_for_pods_to_run."""

    @staticmethod
    def _make_pod(name: str, cluster_name_on_cloud: str):
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud,
        }
        # status_text branch in the production code only checks
        # phase / container_statuses via _inspect_pod_status, which we
        # mock below — so attribute values here can be loose.
        pod.status.phase = 'Pending'
        pod.status.container_statuses = None
        return pod

    def _setup(self, monkeypatch, inspect_results_per_iter):
        """Drive the loop with a scripted sequence of _inspect_pod_status
        return values. Each entry of inspect_results_per_iter is the list
        the parallel-map returns for that iteration (one tuple per pod)."""
        cluster_name_on_cloud = 'my-cluster'
        pod = self._make_pod('pod-0', cluster_name_on_cloud)
        pods_list = mock.MagicMock()
        pods_list.items = [pod]
        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.return_value = pods_list
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        results_iter = iter(inspect_results_per_iter)
        monkeypatch.setattr(
            'sky.utils.subprocess_utils.run_in_parallel',
            lambda fn, items, n: next(results_iter),
        )

        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)

        add_event = mock.MagicMock()
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            add_event)
        return pod, add_event

    def test_emit_on_stage_change_dedup_on_no_change(self, monkeypatch):
        """First iteration: pulling → emit. Second iteration: still pulling
        → no emit (same status_text). Third iteration: all running → loop
        exits."""
        pod, add_event = self._setup(monkeypatch, [
            [(False, 'Pulling')],
            [(False, 'Pulling')],
            [(True, None)],
        ])

        instance._wait_for_pods_to_run(
            namespace='ns',
            context='ctx',
            cluster_name='cn',
            new_pods=[pod],
        )

        lp_calls = [
            c for c in add_event.call_args_list if c.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        assert len(lp_calls) == 1
        assert lp_calls[0].kwargs['reason'] == (
            'Launching (1 pod(s) pending due to Pulling)')
        assert lp_calls[0].kwargs['nop_if_duplicate'] is True

    def test_no_emit_when_pending_reasons_empty(self, monkeypatch):
        """When _inspect_pod_status returns no pending reason but is_running
        is False, status_text is the bare 'Launching' — useless tooltip.
        No emit must happen for that iteration."""
        pod, add_event = self._setup(monkeypatch, [
            [(False, None)],
            [(True, None)],
        ])

        instance._wait_for_pods_to_run(
            namespace='ns',
            context='ctx',
            cluster_name='cn',
            new_pods=[pod],
        )

        lp_calls = [
            c for c in add_event.call_args_list if c.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        assert lp_calls == []


class TestUnmaskCrashloopbackoffReason:
    """Tests for _unmask_crashloopbackoff_reason: surfaces last_state.terminated.reason
    when a container is in CrashLoopBackOff, else returns None."""

    @staticmethod
    def _cs(*, waiting=None, last_terminated=None):
        """Build a V1ContainerStatus-shaped mock."""
        cs = mock.MagicMock()
        cs.state = mock.MagicMock()
        cs.state.waiting = waiting
        cs.last_state = mock.MagicMock()
        cs.last_state.terminated = last_terminated
        return cs

    def test_returns_none_when_state_waiting_is_none(self):
        cs = self._cs(waiting=None)
        assert instance._unmask_crashloopbackoff_reason(cs) is None

    def test_returns_none_when_waiting_reason_is_not_crashloop(self):
        cs = self._cs(waiting=mock.MagicMock(reason='ImagePullBackOff'))
        assert instance._unmask_crashloopbackoff_reason(cs) is None

    def test_returns_none_when_last_state_terminated_is_none(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='CrashLoopBackOff'),
            last_terminated=None,
        )
        assert instance._unmask_crashloopbackoff_reason(cs) is None

    def test_returns_none_when_last_terminated_reason_is_empty(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='CrashLoopBackOff'),
            last_terminated=mock.MagicMock(reason='', exit_code=137),
        )
        assert instance._unmask_crashloopbackoff_reason(cs) is None

    def test_returns_last_terminated_reason_when_crashloop_and_present(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='CrashLoopBackOff'),
            last_terminated=mock.MagicMock(reason='OOMKilled', exit_code=137),
        )
        assert instance._unmask_crashloopbackoff_reason(cs) == 'OOMKilled'

    def test_returns_error_for_non_oom_crashloop(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='CrashLoopBackOff'),
            last_terminated=mock.MagicMock(reason='Error', exit_code=1),
        )
        assert instance._unmask_crashloopbackoff_reason(cs) == 'Error'


class TestGetPodPendingReasonFromContainerStatus:
    """Tier-1 sweep over pod.status.container_statuses. Per-container first-match
    wins; iterates state.waiting (skipping ContainerCreating/PodInitializing),
    then state.terminated, then last_state.terminated."""

    @staticmethod
    def _cs(*,
            waiting=None,
            terminated=None,
            last_terminated=None,
            running=False,
            ready=False):
        """Build a V1ContainerStatus-shaped mock."""
        cs = mock.MagicMock()
        cs.ready = ready
        cs.state = mock.MagicMock()
        cs.state.waiting = waiting
        cs.state.terminated = terminated
        cs.state.running = mock.MagicMock() if running else None
        cs.last_state = mock.MagicMock()
        cs.last_state.terminated = last_terminated
        return cs

    @staticmethod
    def _pod(container_statuses):
        pod = mock.MagicMock()
        pod.status = mock.MagicMock()
        pod.status.container_statuses = container_statuses
        return pod

    def test_healthy_returns_none(self):
        cs = self._cs(running=True, ready=True)
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) is None

    def test_waiting_image_pull_back_off(self):
        cs = self._cs(waiting=mock.MagicMock(reason='ImagePullBackOff',
                                             message='Back-off pulling image'))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) == 'ImagePullBackOff'

    def test_waiting_container_creating_returns_none(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='ContainerCreating', message=''))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) is None

    def test_waiting_pod_initializing_returns_none(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='PodInitializing', message=''))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) is None

    def test_crashloopbackoff_unmasks_oomkilled(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='CrashLoopBackOff',
                                   message='back-off 5m0s'),
            last_terminated=mock.MagicMock(reason='OOMKilled', exit_code=137),
        )
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) == 'OOMKilled'

    def test_crashloopbackoff_without_last_state_falls_back(self):
        cs = self._cs(
            waiting=mock.MagicMock(reason='CrashLoopBackOff',
                                   message='back-off 5m0s'),
            last_terminated=None,
        )
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) == 'CrashLoopBackOff'

    def test_terminated_non_zero_exit(self):
        cs = self._cs(terminated=mock.MagicMock(reason='Error', exit_code=1))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) == 'Error'

    def test_terminated_non_zero_exit_no_reason(self):
        cs = self._cs(terminated=mock.MagicMock(reason=None, exit_code=139))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) == 'Terminated'

    def test_last_state_terminated_with_running_current(self):
        # Race-window case: container restarted, current state Running, but
        # last_state.terminated carries the OOM signal.
        cs = self._cs(
            running=True,
            last_terminated=mock.MagicMock(reason='OOMKilled', exit_code=137),
        )
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) == 'OOMKilled'

    def test_last_state_terminated_completed_clean_exit_returns_none(self):
        # Negative test: a cleanly-completed previous exit must NOT be
        # surfaced as a pending reason.
        cs = self._cs(
            running=True,
            last_terminated=mock.MagicMock(reason='Completed', exit_code=0),
        )
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([cs])) is None

    def test_multi_container_returns_earliest_status_array_match(self):
        # Walks pod.status.container_statuses in native array order
        # (= pod-manifest spec order per k8s API).
        healthy = self._cs(running=True, ready=True)
        bad = self._cs(
            waiting=mock.MagicMock(reason='ImagePullBackOff', message=''))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([healthy, bad])) == 'ImagePullBackOff'

    def test_transient_waiting_with_prior_oom_beats_later_container(self):
        # Container A is in transient ContainerCreating but has a prior
        # OOMKilled in last_state -- checks 2/3 still run on A and surface the
        # OOM, before B's ImagePullBackOff is ever consulted. Pins the choice
        # documented in _get_pod_pending_reason_from_container_status's
        # docstring.
        a = self._cs(
            waiting=mock.MagicMock(reason='ContainerCreating', message=''),
            last_terminated=mock.MagicMock(reason='OOMKilled', exit_code=137),
        )
        b = self._cs(
            waiting=mock.MagicMock(reason='ImagePullBackOff', message=''))
        assert instance._get_pod_pending_reason_from_container_status(
            self._pod([a, b])) == 'OOMKilled'

    def test_no_container_statuses_returns_none(self):
        pod = self._pod(None)
        assert instance._get_pod_pending_reason_from_container_status(
            pod) is None

    def test_empty_container_statuses_returns_none(self):
        pod = self._pod([])
        assert instance._get_pod_pending_reason_from_container_status(
            pod) is None


def _utc(unix: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(unix, datetime.timezone.utc)


def _make_pod_event(reason: str = 'Pulling',
                    event_type: str = 'Normal',
                    message: str = '',
                    last_observed: Optional[int] = None,
                    series=None,
                    last_timestamp=None,
                    event_time=None,
                    creation_timestamp=None):
    """A mock pod event.

    `last_observed` is the sugar for the usual case: a unix timestamp on
    last_timestamp, None for an event with no timestamp at all. The individual
    timestamp fields are for exercising the precedence between them.
    """
    if last_observed is not None:
        last_timestamp = _utc(last_observed)
    ev = mock.MagicMock()
    ev.reason = reason
    ev.type = event_type
    ev.message = message
    ev.series = series
    ev.last_timestamp = last_timestamp
    ev.event_time = event_time
    ev.metadata.creation_timestamp = creation_timestamp
    return ev


class TestEventLastObserved:
    """The last-observed time of an event, which is what says whether the
    condition behind it is still happening."""

    @pytest.mark.parametrize(
        'fields,expected',
        [
            # Kubernetes folds a repeated event back into the original object,
            # so the fields that move outrank the one pinned to the first
            # occurrence. The events.k8s.io path records the repeat in a
            # series instead of on last_timestamp.
            pytest.param(
                {
                    'series': mock.MagicMock(last_observed_time=_utc(3000)),
                    'last_timestamp': _utc(2000),
                    'creation_timestamp': _utc(1000),
                },
                3000,
                id='series-beats-last-timestamp'),
            pytest.param(
                {
                    'last_timestamp': _utc(2000),
                    'creation_timestamp': _utc(1000),
                },
                2000,
                id='last-timestamp-beats-creation'),
            pytest.param(
                {
                    'event_time': _utc(2000),
                    'creation_timestamp': _utc(1000),
                },
                2000,
                id='event-time-beats-creation'),
            pytest.param({'creation_timestamp': _utc(1000)},
                         1000,
                         id='creation-is-the-last-resort'),
            pytest.param({}, None, id='undated'),
            # A field the API server left as a string, or a bare mock: an
            # undatable event must be reported as such, not compared.
            pytest.param({'last_timestamp': '2026-01-01T00:00:00Z'},
                         None,
                         id='not-a-datetime'),
        ])
    def test_precedence(self, fields, expected):
        assert kubernetes_utils.event_last_observed(
            _make_pod_event(**fields)) == expected

    def test_naive_timestamp_is_read_as_utc(self):
        """Not as local time, which would shift it by the host's offset and
        misorder it against a tz-aware sibling event."""
        naive = datetime.datetime(2026, 1, 1, 0, 0, 0)
        assert kubernetes_utils.event_last_observed(
            _make_pod_event(last_timestamp=naive)) == naive.replace(
                tzinfo=datetime.timezone.utc).timestamp()


class TestGetPodPendingReasonTieredEventFilter:
    """Two-pass scan: Warning events first, then a small allow-list of slow
    Normal events -- except where the Warning is demonstrably stale."""

    # (reason, type, message) of the two events the cross-tier choice is
    # between. The code does not branch on the reason, so one of each is
    # enough to pin the tiering down.
    _WARNING = ('FailedMount', 'Warning', 'Unable to attach or mount volumes')
    _NORMAL = ('Pulling', 'Normal', 'Pulling image "foo:bar"')
    _SCHEDULED = ('Scheduled', 'Normal', 'Successfully assigned ns/p to node-1')

    _event = staticmethod(_make_pod_event)

    def _patch_events(self, monkeypatch, events):
        monkeypatch.setattr(instance, '_get_pod_events',
                            lambda *a, **kw: events)

    @staticmethod
    def _expected(event_spec):
        """The (reason, message) _get_pod_pending_reason returns for a spec."""
        return event_spec[0], event_spec[2]

    def test_no_events_returns_none(self, monkeypatch):
        self._patch_events(monkeypatch, [])
        assert instance._get_pod_pending_reason('ctx', 'ns', 'pod-0') is None

    @pytest.mark.parametrize('warning_at,normal_at,warning_wins', [
        pytest.param(None, None, True, id='both-undated'),
        pytest.param(2000, 1000, True, id='warning-is-newer'),
        pytest.param(1000, 1000, True, id='same-instant'),
        pytest.param(None, 2000, True, id='warning-undated'),
        pytest.param(1000, None, True, id='normal-undated'),
        pytest.param(1000, 2000, False, id='normal-is-newer'),
    ])
    def test_cross_tier_recency(self, monkeypatch, warning_at, normal_at,
                                warning_wins):
        """A Warning is the more truthful pending reason -- a FailedScheduling
        beats a Pulling from a doomed retry -- right up until the Normal
        overtakes it, at which point the Warning describes a condition the pod
        has already moved past: a mount the kubelet retried successfully, say,
        before the image pull now under way. Only a Warning that can be *shown*
        to be older loses, so an undated event on either side keeps it.

        The Normal is first in the list (newest by creation order) throughout,
        so this also pins down that list position does not decide the choice.
        """
        self._patch_events(monkeypatch, [
            self._event(*self._NORMAL, last_observed=normal_at),
            self._event(*self._WARNING, last_observed=warning_at),
        ])
        assert instance._get_pod_pending_reason(
            'ctx', 'ns', 'p') == self._expected(
                self._WARNING if warning_wins else self._NORMAL)

    @pytest.mark.parametrize('bind_at,warning_survives', [
        pytest.param(2000, False, id='warning-predates-the-bind'),
        pytest.param(None, True, id='bind-no-longer-in-the-event-window'),
    ])
    def test_warning_predating_the_bind_is_dropped(self, monkeypatch, bind_at,
                                                   warning_survives):
        """Everything this function observes happens after the pod was bound,
        so a Warning older than the bind cannot describe it -- the pod that
        waited on an autoscaler carries its FailedScheduling for the event TTL
        even with no Normal event to overtake it (image already cached, a slow
        volume attach that emits nothing yet). Once the Scheduled event itself
        ages out of the window, every pre-bind Warning has aged out ahead of
        it and there is nothing left to demote.
        """
        stale = ('FailedScheduling', 'Warning', 'insufficient cpu')
        events = [self._event(*stale, last_observed=1000)]
        if bind_at is not None:
            events.insert(0, self._event(*self._SCHEDULED,
                                         last_observed=bind_at))
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason(
            'ctx', 'ns',
            'p') == (self._expected(stale) if warning_survives else None)

    def test_a_pre_bind_warning_does_not_hide_a_live_one(self, monkeypatch):
        """Dropping the stale Warning must fall through to the next Warning,
        not abandon the tier -- and the kubelet's own warnings, which all
        postdate the bind, must survive the check."""
        self._patch_events(monkeypatch, [
            self._event(*self._WARNING, last_observed=3000),
            self._event(*self._SCHEDULED, last_observed=2000),
            self._event('FailedScheduling',
                        'Warning',
                        'insufficient cpu',
                        last_observed=1000),
        ])
        assert instance._get_pod_pending_reason(
            'ctx', 'ns', 'p') == self._expected(self._WARNING)

    def test_allow_listed_normal_returned_when_no_warning(self, monkeypatch):
        events = [self._event('Pulling', 'Normal', 'Pulling image "foo:bar"')]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason(
            'ctx', 'ns', 'p') == ('Pulling', 'Pulling image "foo:bar"')

    def test_non_allow_listed_normal_returns_none(self, monkeypatch):
        # SuccessfulAttachVolume is the canonical false-positive we're killing.
        events = [
            self._event('SuccessfulAttachVolume', 'Normal',
                        'AttachVolume.Attach succeeded for volume "x"'),
            self._event('Pulled', 'Normal', 'Successfully pulled image'),
            self._event('Created', 'Normal', 'Created container ray-head'),
        ]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason('ctx', 'ns', 'p') is None

    def test_provisioning_normal_returned(self, monkeypatch):
        events = [
            self._event('Provisioning', 'Normal',
                        'External provisioner is provisioning volume')
        ]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason('ctx', 'ns', 'p') == (
            'Provisioning',
            'External provisioner is provisioning volume',
        )

    def test_wait_for_first_consumer_normal_returned(self, monkeypatch):
        events = [
            self._event('WaitForFirstConsumer', 'Normal',
                        'waiting for first consumer to be created'),
        ]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason('ctx', 'ns', 'p') == (
            'WaitForFirstConsumer',
            'waiting for first consumer to be created',
        )

    def test_warning_returns_first_in_newest_first_order(self, monkeypatch):
        # When multiple Warnings, return newest (index 0 in our list).
        events = [
            self._event('FailedScheduling', 'Warning', 'newer'),
            self._event('FailedMount', 'Warning', 'older'),
        ]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason('ctx', 'ns',
                                                'p') == ('FailedScheduling',
                                                         'newer')

    def test_empty_message_returns_empty_string_not_none(self, monkeypatch):
        # Preserve the today-behavior of event.message or '' for the second
        # tuple element.
        events = [self._event('FailedScheduling', 'Warning', '')]
        self._patch_events(monkeypatch, events)
        result = instance._get_pod_pending_reason('ctx', 'ns', 'p')
        assert result == ('FailedScheduling', '')

    @pytest.mark.parametrize('warning_at,expect_warning', [
        pytest.param(3000, True, id='live-warning-answers'),
        pytest.param(1000, False, id='warning-overtaken-by-the-normal'),
        pytest.param(None, False, id='no-warning-at-all'),
    ])
    def test_warnings_only_withholds_the_normal_tier(self, monkeypatch,
                                                     warning_at,
                                                     expect_warning):
        """warnings_only answers the narrower question its caller is asking --
        is the pod actively failing? -- so an allow-listed Normal yields None
        rather than the reason the caller already has. The tiering still runs
        in full: a Warning the Normal has overtaken must not be resurrected
        just because the Normal is being withheld.
        """
        events = [self._event(*self._NORMAL, last_observed=2000)]
        if warning_at is not None:
            events.append(self._event(*self._WARNING, last_observed=warning_at))
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason(
            'ctx', 'ns', 'p', warnings_only=True) == (self._expected(
                self._WARNING) if expect_warning else None)

    def test_events_fetch_failure_returns_none(self, monkeypatch):

        def raise_for_events(*a, **kw):
            raise Exception('kube API down')

        monkeypatch.setattr(instance, '_get_pod_events', raise_for_events)
        assert instance._get_pod_pending_reason('ctx', 'ns', 'p') is None

    def test_stale_kueue_warning_does_not_mask_pulling(self, monkeypatch):
        # Kueue's pod reconciler emits ErrWorkloadCompose while the pod group
        # is still being created, and leaves the event on the pod after the
        # group is composed. Without the ignore-list it outranks Pulling for
        # the event's whole TTL, so every multi-node Kueue launch reports
        # "pending due to ErrWorkloadCompose" while it is merely pulling.
        events = [
            self._event('Pulling', 'Normal', 'Pulling image "foo:bar"'),
            self._event(
                'ErrWorkloadCompose', 'Warning',
                "'sky-abc' group has fewer runnable pods than "
                'expected'),
        ]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason(
            'ctx', 'ns', 'p') == ('Pulling', 'Pulling image "foo:bar"')

    def test_stale_kueue_warning_yields_to_a_real_warning(self, monkeypatch):
        # Ignoring ErrWorkloadCompose must not swallow a genuine Warning that
        # is older than it.
        events = [
            self._event('ErrWorkloadCompose', 'Warning', 'newer but stale'),
            self._event('FailedScheduling', 'Warning',
                        '0/3 nodes are available: insufficient cpu.'),
        ]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason('ctx', 'ns', 'p') == (
            'FailedScheduling',
            '0/3 nodes are available: insufficient cpu.',
        )

    def test_only_ignored_warning_returns_none(self, monkeypatch):
        # Nothing truthful left to report -- better no reason than a stale one.
        events = [self._event('ErrWorkloadCompose', 'Warning', 'stale')]
        self._patch_events(monkeypatch, events)
        assert instance._get_pod_pending_reason('ctx', 'ns', 'p') is None


class TestInspectPodStatusTierIntegration:
    """End-to-end behavior of _inspect_pod_status with the new tier-1 helper.

    These tests exercise the closure indirectly by driving _wait_for_pods_to_run
    with scripted pod objects. They lock in:
    - Running-but-not-all-running pods now surface a pending reason instead of
      returning (False, None).
    - The Pending-raise path enriches the message via _unmask_crashloopbackoff_reason.
    """

    @staticmethod
    def _make_pod(*,
                  name='pod-0',
                  phase,
                  container_statuses,
                  cluster_name_on_cloud='cn-on-cloud'):
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.deletion_timestamp = None
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud,
        }
        pod.status.phase = phase
        pod.status.container_statuses = container_statuses
        return pod

    @staticmethod
    def _cs(*,
            waiting=None,
            terminated=None,
            last_terminated=None,
            running=False,
            ready=False):
        cs = mock.MagicMock()
        cs.ready = ready
        cs.state.waiting = waiting
        cs.state.terminated = terminated
        cs.state.running = mock.MagicMock() if running else None
        cs.last_state.terminated = last_terminated
        return cs

    def _drive_one_iteration(self, monkeypatch, pod, then_running=True):
        """Drive _wait_for_pods_to_run one iteration. Patches the API
        list-pods call and the parallel-map. Returns the captured
        add_cluster_event mock so tests can assert on emits.

        If `then_running` is True, the second iteration returns an all-Running
        pod so the loop exits cleanly.
        """
        # Second iteration: all containers running, all pods running → exit.
        healthy_pod = self._make_pod(
            phase='Running',
            container_statuses=[self._cs(running=True, ready=True)],
            name=pod.metadata.name,
        )
        core_api = mock.MagicMock()
        call_count = {'n': 0}

        def _list_pods(*a, **kw):
            call_count['n'] += 1
            return mock.MagicMock(
                items=[pod if call_count['n'] == 1 else healthy_pod])

        core_api.list_namespaced_pod.side_effect = _list_pods
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        # _inspect_pod_status is the function passed to run_in_parallel.
        # We let the real function run by invoking fn(pod) inside our patch.
        def _run_in_parallel(fn, items, n):
            return [fn(p) for p in items]

        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            _run_in_parallel)

        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)

        add_event = mock.MagicMock()
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            add_event)

        instance._wait_for_pods_to_run(
            namespace='ns',
            context='ctx',
            cluster_name='cn',
            new_pods=[pod],
        )
        return add_event

    def test_running_pod_with_crashloopbackoff_emits_oomkilled(
            self, monkeypatch):
        """phase=Running, container in CrashLoopBackOff + last_state OOMKilled.
        Today this returns (False, None) and no LAUNCH_PROGRESS row is emitted.
        After: emits a LAUNCH_PROGRESS row whose reason contains 'OOMKilled'."""
        pod = self._make_pod(
            phase='Running',
            container_statuses=[
                self._cs(
                    waiting=mock.MagicMock(reason='CrashLoopBackOff',
                                           message='back-off 5m0s'),
                    last_terminated=mock.MagicMock(reason='OOMKilled',
                                                   exit_code=137),
                )
            ],
        )
        add_event = self._drive_one_iteration(monkeypatch, pod)
        lp_calls = [
            c for c in add_event.call_args_list if c.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        assert len(lp_calls) == 1
        assert 'OOMKilled' in lp_calls[0].kwargs['reason']
        assert 'CrashLoopBackOff' not in lp_calls[0].kwargs['reason']

    def test_pending_pod_with_crashloopbackoff_raises_enriched(
            self, monkeypatch):
        """phase=Pending, container in CrashLoopBackOff. Today raises
        'CrashLoopBackOff: <msg>'. After: raises 'OOMKilled: <msg>'
        (msg preserved). The bare 'CrashLoopBackOff' substring must NOT
        appear because kubelet's waiting.message text is lowercased
        'back-off Xs restarting failed container=...'."""
        pod = self._make_pod(
            phase='Pending',
            container_statuses=[
                self._cs(
                    waiting=mock.MagicMock(
                        reason='CrashLoopBackOff',
                        message='back-off 5m0s restarting failed '
                        'container=ray pod=foo',
                    ),
                    last_terminated=mock.MagicMock(reason='OOMKilled',
                                                   exit_code=137),
                )
            ],
        )
        with pytest.raises(config_lib.KubernetesError) as excinfo:
            self._drive_one_iteration(monkeypatch, pod, then_running=False)
        err = str(excinfo.value)
        assert 'OOMKilled' in err
        assert 'back-off 5m0s' in err
        assert 'CrashLoopBackOff' not in err

    def test_pending_pod_with_image_pull_back_off_raises_preserves_message(
            self, monkeypatch):
        """phase=Pending, ImagePullBackOff. Today raises 'ImagePullBackOff: <msg>'
        and the message body (e.g. registry URL) is the critical debug info.
        Verify it's preserved unchanged after the refactor."""
        pod = self._make_pod(
            phase='Pending',
            container_statuses=[
                self._cs(waiting=mock.MagicMock(
                    reason='ImagePullBackOff',
                    message='Back-off pulling image "registry.example/foo:bar": '
                    'connection refused',
                ))
            ],
        )
        with pytest.raises(config_lib.KubernetesError) as excinfo:
            self._drive_one_iteration(monkeypatch, pod, then_running=False)
        err = str(excinfo.value)
        assert err.startswith('ImagePullBackOff:')
        assert 'connection refused' in err
        assert 'registry.example/foo:bar' in err

    def test_pending_pod_container_creating_does_not_raise(self, monkeypatch):
        """phase=Pending, ContainerCreating: tier-1 returns None, tier-2/3
        consulted, no raise. Smoke check that the happy in-flight case still
        loops. With no container-status reason and no event, the pending reason
        defaults to 'container creation' so the spinner shows useful detail."""
        pod = self._make_pod(
            phase='Pending',
            container_statuses=[
                self._cs(waiting=mock.MagicMock(reason='ContainerCreating',
                                                message=''))
            ],
        )
        # No events → tier-2 and tier-3 also return None.
        monkeypatch.setattr(instance, '_get_pod_events', lambda *a, **kw: [])
        add_event = self._drive_one_iteration(monkeypatch, pod)
        lp_calls = [
            c for c in add_event.call_args_list if c.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        # The reason defaults to 'container creation', so a LAUNCH_PROGRESS row
        # is emitted with the enriched 'Launching (...)' status text.
        assert len(lp_calls) == 1
        assert ('Launching (1 pod(s) pending due to container creation)'
                in lp_calls[0].kwargs['reason'])

    def test_pending_pod_bound_no_container_statuses_defaults_reason(
            self, monkeypatch):
        """A freshly-bound pod the kubelet has not picked up yet sits Pending
        with container_statuses == None, host_ip == None, and no events. The
        pending reason must default to 'container creation' so the spinner shows
        'Launching (1 pod(s) pending due to container creation)' instead of a
        bare 'Launching' during the kubelet-pickup window. We assert on the
        LAUNCH_PROGRESS reason, whose value is the spinner status text."""
        pod = self._make_pod(
            phase='Pending',
            container_statuses=None,
        )
        pod.status.host_ip = None
        # No events → tier-2 and tier-3 return None, so the default kicks in.
        monkeypatch.setattr(instance, '_get_pod_events', lambda *a, **kw: [])
        add_event = self._drive_one_iteration(monkeypatch, pod)
        lp_calls = [
            c for c in add_event.call_args_list if c.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        assert len(lp_calls) == 1
        assert ('Launching (1 pod(s) pending due to container creation)'
                in lp_calls[0].kwargs['reason'])

    def test_pending_pod_not_scheduled_does_not_default_reason(
            self, monkeypatch):
        """A Pending pod the scheduler has NOT bound yet (no spec.node_name,
        no PodScheduled=True) with no determinable reason must NOT be labeled
        'container creation' -- it is still waiting for capacity, not creating
        a container. _inspect_pod_status returns (False, None), so no
        LAUNCH_PROGRESS row is emitted and the spinner stays a bare
        'Launching'."""
        pod = self._make_pod(
            phase='Pending',
            container_statuses=None,
        )
        pod.status.host_ip = None
        # Not bound: no node assignment and no PodScheduled=True condition.
        pod.spec.node_name = None
        pod.status.conditions = []
        # No events → tier-2 and tier-3 return None.
        monkeypatch.setattr(instance, '_get_pod_events', lambda *a, **kw: [])
        add_event = self._drive_one_iteration(monkeypatch, pod)
        lp_calls = [
            c for c in add_event.call_args_list if c.kwargs.get('event_type') is
            instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        ]
        assert not lp_calls


class TestWaitForPodsToRunMountFailureEscalation:
    """A sustained FailedMount/FailedAttachVolume pending reason must escalate
    to a KubernetesError once _MOUNT_FAILURE_TIMEOUT_SECONDS elapses, instead
    of spinning in _wait_for_pods_to_run forever. Transient mount failures
    (which the kubelet retries and resolves) must NOT raise, and the timer
    must reset when the pod's pending reason moves on.
    """

    _MOUNT_MSG = ('MountVolume.MountDevice failed for volume "csi-fss-123" : '
                  'rpc error: code = DeadlineExceeded desc = context deadline '
                  'exceeded')

    @staticmethod
    def _make_pod(*, phase, running=False, name='pod-0'):
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.deletion_timestamp = None
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: 'cn-on-cloud',
        }
        pod.status.phase = phase
        cs = mock.MagicMock()
        cs.ready = running
        cs.state.waiting = (None if running else mock.MagicMock(
            reason='ContainerCreating', message=None))
        cs.state.terminated = None
        cs.state.running = mock.MagicMock() if running else None
        cs.last_state.terminated = None
        pod.status.container_statuses = [cs]
        return pod

    def _run_wait(self,
                  monkeypatch,
                  *,
                  pending_reasons,
                  clock_step=301.0,
                  healthy_after=None):
        """Drive _wait_for_pods_to_run with a scripted pending reason per
        iteration (the last entry repeats). The fake clock advances by
        `clock_step` seconds at each end-of-iteration sleep. If
        `healthy_after` is set, that iteration (0-based) lists an all-Running
        pod so the loop exits cleanly.
        """
        pending_pod = self._make_pod(phase='Pending')
        healthy_pod = self._make_pod(phase='Running', running=True)
        iteration = {'n': -1}

        core_api = mock.MagicMock()

        def _list_pods(*args, **kwargs):
            iteration['n'] += 1
            if healthy_after is not None and iteration['n'] >= healthy_after:
                return mock.MagicMock(items=[healthy_pod])
            return mock.MagicMock(items=[pending_pod])

        core_api.list_namespaced_pod.side_effect = _list_pods
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        def _pending_reason(context, namespace, pod_name):
            del context, namespace, pod_name  # unused
            idx = min(max(iteration['n'], 0), len(pending_reasons) - 1)
            reason = pending_reasons[idx]
            if reason is None:
                return None
            if reason in instance._MOUNT_FAILURE_EVENT_REASONS:
                return reason, self._MOUNT_MSG
            return reason, ''

        monkeypatch.setattr(instance, '_get_pod_pending_reason',
                            _pending_reason)

        clock = {'t': 1000.0}
        monkeypatch.setattr(instance.time, 'time', lambda: clock['t'])

        def _sleep(seconds):
            del seconds  # unused
            clock['t'] += clock_step

        monkeypatch.setattr(instance.time, 'sleep', _sleep)
        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            lambda fn, items, n: [fn(p) for p in items])
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        instance._wait_for_pods_to_run(namespace='ns',
                                       context='ctx',
                                       cluster_name='cn',
                                       new_pods=[pending_pod])

    @pytest.mark.parametrize('reason', ['FailedMount', 'FailedAttachVolume'])
    def test_sustained_mount_failure_raises_with_event_message(
            self, monkeypatch, reason):
        """Mount failure persisting past the deadline raises, and the error
        carries both the event reason (for the failure-hint table) and the
        kubelet's full event message."""
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._run_wait(monkeypatch, pending_reasons=[reason])
        msg = str(exc_info.value)
        assert reason in msg
        assert 'DeadlineExceeded' in msg
        assert 'pod-0' in msg

    def test_transient_mount_failure_does_not_raise(self, monkeypatch):
        """A FailedMount that resolves before the deadline (kubelet retry
        succeeded, pod goes Running) must not raise."""
        self._run_wait(monkeypatch,
                       pending_reasons=['FailedMount'],
                       healthy_after=2)

    def test_timer_resets_when_pending_reason_moves_on(self, monkeypatch):
        """FailedMount -> Pulling -> FailedMount: the deadline is measured
        from the most recent onset, not the first. Total elapsed exceeds the
        deadline, but no single sustained window does -- must not raise."""
        self._run_wait(monkeypatch,
                       pending_reasons=[
                           'FailedMount', 'Pulling', 'FailedMount',
                           'FailedMount'
                       ],
                       healthy_after=4)

    def test_mount_failure_error_matches_failure_hint(self):
        """The raised message must trip the KUBERNETES_FAILURE_HINTS entry so
        provision-failure formatting appends the remediation hint."""
        message = ('Pod pod-0 has failed to attach or mount volumes for over '
                   f'10 minutes: FailedMount: {self._MOUNT_MSG}')
        hint = kubernetes_utils.match_kubernetes_failure_hint(message)
        assert hint is not None
        assert 'kubectl describe pod' in hint


class TestStallExemptionHelpers:
    """The pure predicates behind the no-progress deadline."""

    @pytest.mark.parametrize('reason', [
        'Pulling',
        'Provisioning',
        'WaitForFirstConsumer',
        'container creation',
        "init container 'setup' running (1/2)",
        "init container 'setup' starting (1/2)",
    ])
    def test_exempt_reasons(self, reason):
        assert instance._reason_is_exempt_from_stall(reason)

    @pytest.mark.parametrize('reason', [
        None,
        'FailedMount',
        'FailedAttachVolume',
        'FailedCreatePodSandBox',
        'CrashLoopBackOff',
        'OOMKilled',
    ])
    def test_non_exempt_reasons(self, reason):
        assert not instance._reason_is_exempt_from_stall(reason)

    def test_synthetic_reasons_stay_in_sync_with_the_exemption(self):
        """The exemption matches on the literals _inspect_pod_status builds, so
        both sides must come from the same constants."""
        assert (instance._CONTAINER_CREATION_REASON
                in instance._STALL_EXEMPT_PENDING_REASONS)
        assert instance._PENDING_REASON_NORMAL_EVENT_ALLOWLIST.issubset(
            instance._STALL_EXEMPT_PENDING_REASONS)

    def test_mount_failures_keep_their_own_window(self):
        assert (instance._stall_timeout_seconds('FailedMount') ==
                instance._MOUNT_FAILURE_TIMEOUT_SECONDS)
        assert (instance._stall_timeout_seconds('FailedCreatePodSandBox') ==
                instance._POD_RUN_STALL_TIMEOUT_SECONDS)
        assert (instance._stall_timeout_seconds(None) ==
                instance._POD_RUN_STALL_TIMEOUT_SECONDS)


class TestWaitForPodsToRunStallEscalation:
    """A pod that keeps reporting the same non-exempt condition must escalate
    to a KubernetesError once the no-progress deadline elapses, instead of
    spinning in _wait_for_pods_to_run forever. Reasons that can legitimately
    persist unchanged for a long time (image pull, volume provisioning, a
    running init container, plain container creation) must never escalate,
    however long they last.
    """

    _EVENT_MSG = 'failed to create pod network sandbox: plugin not initialized'

    @staticmethod
    def _make_pending_pod(*, name='pod-0', init=None):
        """A scheduled pod whose container is still waiting.

        `init` selects the init phase the pod reports, mirroring the three
        states _check_init_containers distinguishes: 'running' (an init
        container is doing its own work), 'starting' (the kubelet has not
        started it yet) and 'done' (they have all terminated successfully and
        the kubelet is creating the main containers, which it keeps reporting
        as PodInitializing). None reports plain ContainerCreating.
        """
        from sky.provision import constants as prov_constants
        assert init in (None, 'running', 'starting', 'done'), init
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.deletion_timestamp = None
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: 'cn-on-cloud',
        }
        pod.status.phase = 'Pending'
        cs = mock.MagicMock()
        cs.state.waiting = mock.MagicMock(
            reason='PodInitializing' if init else 'ContainerCreating',
            message=None)
        cs.state.terminated = None
        cs.state.running = None
        cs.last_state.terminated = None
        pod.status.container_statuses = [cs]
        if init:
            init_status = mock.MagicMock()
            init_status.name = 'setup'
            init_status.state.waiting = None
            init_status.state.running = None
            init_status.state.terminated = None
            if init == 'starting':
                init_status.state.waiting = mock.MagicMock(
                    reason='ContainerCreating', message=None)
            elif init == 'running':
                init_status.state.running = mock.MagicMock()
            else:
                init_status.state.terminated = mock.MagicMock(exit_code=0,
                                                              message=None)
            pod.status.init_container_statuses = [init_status]
        return pod

    @staticmethod
    def _make_running_pod(*, name='pod-0', all_containers_running=True):
        """A Running pod. With all_containers_running=False one container has
        exited cleanly (e.g. a sidecar), which is the case that produces a
        pending reason of None: not running, and nothing to report.
        """
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.deletion_timestamp = None
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: 'cn-on-cloud',
        }
        pod.status.phase = 'Running'
        cs = mock.MagicMock()
        cs.state.waiting = None
        cs.state.running = (mock.MagicMock()
                            if all_containers_running else None)
        cs.state.terminated = (None if all_containers_running else
                               mock.MagicMock(exit_code=0, reason='Completed'))
        cs.last_state.terminated = None
        pod.status.container_statuses = [cs]
        return pod

    def _run_wait(self,
                  monkeypatch,
                  *,
                  pod,
                  pending_reasons=(None,),
                  pod_events=None,
                  clock_step=301.0,
                  healthy_after=None,
                  max_iterations=500):
        """Drive _wait_for_pods_to_run against a single pod, with a scripted
        event-derived pending reason per iteration (the last entry repeats).
        The fake clock advances by `clock_step` at each end-of-iteration sleep.
        If `healthy_after` is set, that iteration (0-based) lists an
        all-Running pod so the loop exits cleanly.

        The loop is expected to either exit or raise within `max_iterations`;
        past that the harness fails the test rather than hanging, so a
        regression that makes the wait unbounded again shows up as a failure
        and not as a stuck CI job.

        Pass `pod_events` instead of `pending_reasons` to drive the real
        _get_pod_pending_reason off a fixed event list, so the tiering between
        Warning and Normal events is exercised end to end rather than stubbed.
        """
        healthy_pod = self._make_running_pod()
        iteration = {'n': -1}

        core_api = mock.MagicMock()

        def _list_pods(*args, **kwargs):
            iteration['n'] += 1
            if iteration['n'] > max_iterations:
                raise AssertionError(
                    f'_wait_for_pods_to_run did not terminate within '
                    f'{max_iterations} iterations '
                    f'({max_iterations * clock_step / 3600:.1f} simulated '
                    'hours)')
            if healthy_after is not None and iteration['n'] >= healthy_after:
                return mock.MagicMock(items=[healthy_pod])
            return mock.MagicMock(items=[pod])

        core_api.list_namespaced_pod.side_effect = _list_pods
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        if pod_events is not None:
            monkeypatch.setattr(instance, '_get_pod_events',
                                lambda *a, **kw: pod_events)
        else:

            def _pending_reason(context,
                                namespace,
                                pod_name,
                                warnings_only=False):
                del context, namespace, pod_name  # unused
                idx = min(max(iteration['n'], 0), len(pending_reasons) - 1)
                reason = pending_reasons[idx]
                if reason is None:
                    return None
                if (warnings_only and reason
                        in instance._PENDING_REASON_NORMAL_EVENT_ALLOWLIST):
                    # Stand in for the real tiering: a caller asking only
                    # whether the pod is actively failing gets nothing back
                    # from an allow-listed Normal event.
                    return None
                return reason, self._EVENT_MSG

            monkeypatch.setattr(instance, '_get_pod_pending_reason',
                                _pending_reason)

        clock = {'t': 1000.0}
        monkeypatch.setattr(instance.time, 'time', lambda: clock['t'])

        def _sleep(seconds):
            del seconds  # unused
            clock['t'] += clock_step

        monkeypatch.setattr(instance.time, 'sleep', _sleep)
        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            lambda fn, items, n: [fn(p) for p in items])
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        instance._wait_for_pods_to_run(namespace='ns',
                                       context='ctx',
                                       cluster_name='cn',
                                       new_pods=[pod])

    def test_sustained_warning_reason_raises(self, monkeypatch):
        """A kubelet Warning that leaves the container in ContainerCreating
        (here: pod sandbox creation failing) must escalate, carrying both the
        reason and the event message."""
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._run_wait(monkeypatch,
                           pod=self._make_pending_pod(),
                           pending_reasons=['FailedCreatePodSandBox'])
        msg = str(exc_info.value)
        assert 'FailedCreatePodSandBox' in msg
        assert self._EVENT_MSG in msg
        assert 'pod-0' in msg

    @pytest.mark.parametrize(
        'reason', ['Pulling', 'Provisioning', 'WaitForFirstConsumer'])
    def test_legitimately_slow_reasons_never_raise(self, monkeypatch, reason):
        """A large image pull or a slow volume provision holds the same reason
        for its whole duration and must not be failed. 200 iterations at 301s
        each is ~16 hours of it."""
        self._run_wait(monkeypatch,
                       pod=self._make_pending_pod(),
                       pending_reasons=[reason],
                       healthy_after=200)

    def test_container_creation_never_raises(self, monkeypatch):
        """'container creation' is the no-event fallback, and is also what a
        pod reports once its 'Pulling' event has aged out of the event window
        — so it must not be failed either."""
        self._run_wait(monkeypatch,
                       pod=self._make_pending_pod(),
                       pending_reasons=[None],
                       healthy_after=200)

    @pytest.mark.parametrize('init', ['running', 'starting'])
    def test_init_container_in_flight_never_raises(self, monkeypatch, init):
        """An init container may run arbitrarily long user work, and one the
        kubelet has not started yet is most often pulling an image of its
        own."""
        self._run_wait(monkeypatch,
                       pod=self._make_pending_pod(init=init),
                       pending_reasons=[None],
                       healthy_after=200)

    @pytest.mark.parametrize('pending_reason', [
        pytest.param(None, id='no-event-falls-back-to-container-creation'),
        pytest.param('Pulling', id='live-pulling-event'),
    ])
    def test_main_container_pull_after_init_never_raises(
            self, monkeypatch, pending_reason):
        """PodInitializing with every init container already terminated
        successfully is not a stuck pod. Whenever a pod has init containers the
        kubelet reports its main containers as PodInitializing, not
        ContainerCreating, for the whole of their own image pull, so this state
        gets the ContainerCreating handling: a live 'Pulling' event or the
        'container creation' fallback, both exempt, for however long the pull
        takes (200 iterations at 301s is ~16 simulated hours). It used to carry
        its own non-exempt reason and fail the launch after 10 minutes, which
        cut off every main image that took longer than that to pull.
        """
        self._run_wait(monkeypatch,
                       pod=self._make_pending_pod(init='done'),
                       pending_reasons=[pending_reason],
                       healthy_after=200)

    def test_a_live_warning_bounds_the_main_container_after_init(
            self, monkeypatch):
        """What the exemption gives up on a quiet pod it keeps for a failing
        one: a kubelet Warning that leaves the main containers in
        PodInitializing after init (here: a sandbox that cannot be created)
        reaches the events tier and escalates exactly as it does for a pod
        without init containers.
        """
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._run_wait(monkeypatch,
                           pod=self._make_pending_pod(init='done'),
                           pending_reasons=['FailedCreatePodSandBox'])
        msg = str(exc_info.value)
        assert 'FailedCreatePodSandBox' in msg
        assert self._EVENT_MSG in msg
        assert 'pod-0' in msg

    @pytest.mark.parametrize('warning_at,escalates', [
        pytest.param(3000, True, id='live-warning-bounds-the-wait'),
        pytest.param(1000, False, id='pre-bind-warning-leaves-it-exempt'),
    ])
    def test_a_live_warning_bounds_an_init_container_that_cannot_start(
            self, monkeypatch, warning_at, escalates):
        """An init container the kubelet cannot start looks exactly like one it
        is slowly starting -- both are 'starting', which is exempt -- and the
        difference is only in the events. Driven through the *real*
        _get_pod_pending_reason: a live Warning must take over the reason and
        bring the deadline with it, while one the pod has already moved past
        must leave the exemption in place for the whole (~16 simulated hour)
        wait.
        """
        events = [
            _make_pod_event('FailedCreatePodSandBox',
                            'Warning',
                            self._EVENT_MSG,
                            last_observed=warning_at),
            _make_pod_event('Scheduled',
                            'Normal',
                            'Successfully assigned ns/pod-0 to node-1',
                            last_observed=2000),
        ]

        def run():
            self._run_wait(monkeypatch,
                           pod=self._make_pending_pod(init='starting'),
                           pod_events=events,
                           healthy_after=None if escalates else 200)

        if not escalates:
            run()
            return
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            run()
        msg = str(exc_info.value)
        assert 'FailedCreatePodSandBox' in msg
        assert self._EVENT_MSG in msg

    def test_no_reason_at_all_raises(self, monkeypatch):
        """A pod that is neither running nor able to say why is the pure
        'infinite Launching spinner' case: no pending reason means no spinner
        detail and no error, forever."""
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._run_wait(
                monkeypatch,
                pod=self._make_running_pod(all_containers_running=False),
                pending_reasons=[None])
        msg = str(exc_info.value)
        assert 'reports no reason why' in msg
        assert 'pod-0' in msg

    @pytest.mark.parametrize('warning_reason,warning_at,escalates', [
        pytest.param('FailedScheduling', 1000, False, id='stale-scheduling'),
        pytest.param('FailedMount', 1000, False, id='stale-mount'),
        pytest.param('FailedCreatePodSandBox', 3000, True, id='live-sandbox'),
    ])
    def test_the_pull_and_the_warning_decide_the_launch_together(
            self, monkeypatch, warning_reason, warning_at, escalates):
        """The same two events, in both orders, driven through the *real*
        _get_pod_pending_reason rather than a stub -- so the tiering and the
        deadline are covered as one.

        Kubernetes keeps events for ~1h, so a pod that waited on the autoscaler
        or whose mount the kubelet retried successfully still carries that
        Warning while it pulls. A stale Warning never changes, so counting it
        would fail a launch that was making progress the whole time; 200
        iterations at 301s is ~16 simulated hours of pulling. A Warning newer
        than the pull, on the other hand, is the pod's live condition and must
        still fail the launch.
        """
        events = [
            _make_pod_event('Pulling',
                            'Normal',
                            'Pulling image "foo:bar"',
                            last_observed=2000),
            _make_pod_event(warning_reason,
                            'Warning',
                            self._EVENT_MSG,
                            last_observed=warning_at),
        ]

        def run():
            self._run_wait(monkeypatch,
                           pod=self._make_pending_pod(),
                           pod_events=events,
                           healthy_after=None if escalates else 200)

        if not escalates:
            run()
            return
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            run()
        assert warning_reason in str(exc_info.value)
        assert self._EVENT_MSG in str(exc_info.value)

    def test_timer_resets_when_reason_changes(self, monkeypatch):
        """Two different non-exempt reasons in sequence: the deadline is
        measured from the most recent onset, so neither window is long enough
        to raise even though the total elapsed time exceeds the deadline."""
        self._run_wait(monkeypatch,
                       pod=self._make_pending_pod(),
                       pending_reasons=[
                           'FailedCreatePodSandBox', 'FailedCreatePodSandBox',
                           'FailedCreatePodContainer'
                       ],
                       healthy_after=3)

    def test_stall_error_picks_up_the_failure_hint(self):
        """A stall whose reason names a known cause must still trip
        KUBERNETES_FAILURE_HINTS, since the hint match is a substring test on
        the message."""
        message = ('Pod pod-0 has been stuck on the same condition for over '
                   '10 minutes: OOMKilled: killed')
        hint = kubernetes_utils.match_kubernetes_failure_hint(message)
        assert hint is not None
        assert 'ran out of memory' in hint


class TestWaitForPodsToRunMissingPodDiagnosis:
    """When pods vanish while waiting for them to run, the raised error must
    carry whatever the events said, not just the generic sentence.
    """

    def _run(self, monkeypatch, *, missing_reason):
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = 'pod-0'
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: 'cn-on-cloud',
        }

        core_api = mock.MagicMock()
        # The pod is never returned by the list call -- it is missing.
        core_api.list_namespaced_pod.return_value = mock.MagicMock(items=[])
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr(instance, '_get_pod_missing_reason',
                            lambda *a, **kw: missing_reason)
        monkeypatch.setattr(instance.time, 'sleep', lambda seconds: None)
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        with pytest.raises(config_lib.KubernetesError) as exc_info:
            instance._wait_for_pods_to_run(namespace='ns',
                                           context='ctx',
                                           cluster_name='cn',
                                           new_pods=[pod])
        return str(exc_info.value)

    def test_reason_is_surfaced(self, monkeypatch):
        msg = self._run(monkeypatch,
                        missing_reason='pod was evicted by taint manager')
        assert 'pod-0: pod was evicted by taint manager' in msg
        assert 'sky logs --provision cn' in msg

    def test_absence_of_a_reason_is_explained(self, monkeypatch):
        """Name the pod and say a cause could not be *derived*, rather than
        implying it ran and died -- and without asserting one the code never
        established. _get_pod_missing_reason returns None in three situations
        and only one of them is 'the pod had no events': it also returns None
        when the events were all seen on an earlier pass, and when they name
        no cause it recognises (the common case -- Scheduled/Pulled/Created/
        Killing)."""
        msg = self._run(monkeypatch, missing_reason=None)
        assert "['pod-0']" in msg
        assert 'no cause could be derived from their events' in msg
        assert 'may have been deleted' in msg
        assert 'no events were found' not in msg
        assert 'was likely deleted' not in msg


class TestCheckInitContainersEnrichedRaise:
    """Tests the enriched raise message in _check_init_containers when an
    init container is in CrashLoopBackOff."""

    @staticmethod
    def _make_init_status(*,
                          waiting=None,
                          terminated=None,
                          last_terminated=None):
        s = mock.MagicMock()
        s.state.waiting = waiting
        s.state.terminated = terminated
        s.last_state.terminated = last_terminated
        return s

    @staticmethod
    def _make_pod(init_container_statuses, name='pod-0'):
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.status.init_container_statuses = init_container_statuses
        return pod

    def test_init_crashloopbackoff_unmasks_oomkilled(self, monkeypatch):
        # We drive _wait_for_pods_to_run with a pod whose main container is
        # in waiting.reason='PodInitializing', which causes _inspect_pod_status
        # to call _check_init_containers, which then raises the enriched error.
        init_cs = self._make_init_status(
            waiting=mock.MagicMock(
                reason='CrashLoopBackOff',
                message='back-off 5m0s restarting failed container=init pod=foo',
            ),
            last_terminated=mock.MagicMock(reason='OOMKilled', exit_code=137),
        )
        pod = self._make_pod([init_cs])
        pod.status.phase = 'Pending'
        pod.metadata.deletion_timestamp = None
        from sky.provision import constants as prov_constants
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: 'cn-on-cloud',
        }
        # Main container in PodInitializing so we dispatch to _check_init_containers.
        main_cs = mock.MagicMock()
        main_cs.state.waiting = mock.MagicMock(reason='PodInitializing',
                                               message='')
        main_cs.state.terminated = None
        main_cs.state.running = None
        main_cs.last_state.terminated = None
        pod.status.container_statuses = [main_cs]

        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.return_value = mock.MagicMock(items=[pod])
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            lambda fn, items, n: [fn(p) for p in items])
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        with pytest.raises(config_lib.KubernetesError) as excinfo:
            instance._wait_for_pods_to_run(
                namespace='ns',
                context='ctx',
                cluster_name='cn',
                new_pods=[pod],
            )

        err = str(excinfo.value)
        assert 'Failed to create init container' in err
        assert 'OOMKilled' in err
        assert 'CrashLoopBackOff' not in err
        assert 'back-off 5m0s' in err  # waiting.message body preserved

    def test_init_other_waiting_reason_unchanged(self, monkeypatch):
        """Non-CrashLoopBackOff init failure: raise message format matches
        today (no unmask)."""
        init_cs = self._make_init_status(waiting=mock.MagicMock(
            reason='ImagePullBackOff',
            message='Back-off pulling image "init-img:bad"',
        ),)
        pod = self._make_pod([init_cs])
        pod.status.phase = 'Pending'
        pod.metadata.deletion_timestamp = None
        from sky.provision import constants as prov_constants
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: 'cn-on-cloud',
        }
        main_cs = mock.MagicMock()
        main_cs.state.waiting = mock.MagicMock(reason='PodInitializing',
                                               message='')
        main_cs.state.terminated = None
        main_cs.state.running = None
        main_cs.last_state.terminated = None
        pod.status.container_statuses = [main_cs]

        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.return_value = mock.MagicMock(items=[pod])
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            lambda fn, items, n: [fn(p) for p in items])
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        with pytest.raises(config_lib.KubernetesError) as excinfo:
            instance._wait_for_pods_to_run(
                namespace='ns',
                context='ctx',
                cluster_name='cn',
                new_pods=[pod],
            )

        err = str(excinfo.value)
        assert 'Failed to create init container' in err
        assert 'ImagePullBackOff' in err
        assert 'init-img:bad' in err


# ---------------------------------------------------------------------------
# Tests for _inspect_pod_status init container pending reason reporting
# ---------------------------------------------------------------------------


def _make_init_status_with_name(name='init-copy-home',
                                running=False,
                                terminated_exit_code=None,
                                waiting_reason=None,
                                waiting_message=None):
    """Build a mock init container status with an explicit name."""
    cs = mock.MagicMock()
    cs.name = name
    cs.state.running = mock.MagicMock() if running else None
    cs.state.terminated = None
    cs.state.waiting = None
    if terminated_exit_code is not None:
        cs.state.terminated = mock.MagicMock()
        cs.state.terminated.exit_code = terminated_exit_code
        cs.state.terminated.message = None
    if waiting_reason is not None:
        cs.state.waiting = mock.MagicMock()
        cs.state.waiting.reason = waiting_reason
        cs.state.waiting.message = waiting_message
    return cs


class TestInspectPodStatusInitContainerReason:
    """Tests that _inspect_pod_status reports init container running
    instead of the stale 'Pulling' event reason."""

    @staticmethod
    def _make_pod(name='test-pod', cluster_name_on_cloud='test-cluster'):
        from sky.provision import constants as prov_constants
        pod = mock.MagicMock()
        pod.metadata.name = name
        pod.metadata.deletion_timestamp = None
        pod.metadata.labels = {
            prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud,
        }
        return pod

    def _run_wait(self, monkeypatch, pod_sequence):
        """Run _wait_for_pods_to_run with a sequence of pod states.

        Each entry in pod_sequence is a callable that configures the pod
        for that iteration. The last entry must make the pod Running.
        Returns the list of (is_running, reason) tuples from each
        iteration and captured log messages.
        """
        cluster_name_on_cloud = 'test-cluster'
        pod = self._make_pod(cluster_name_on_cloud=cluster_name_on_cloud)

        iteration = [0]
        results = []

        def configure_and_list(*_args, **_kwargs):
            if iteration[0] < len(pod_sequence):
                pod_sequence[iteration[0]](pod)
            pods_list = mock.MagicMock()
            pods_list.items = [pod]
            return pods_list

        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.side_effect = configure_and_list
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        def passthrough_parallel(fn, items, n):
            r = [fn(item) for item in items]
            results.append(r)
            iteration[0] += 1
            return r

        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            passthrough_parallel)
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        log_messages = []

        def capture_debug(msg, *args, **kwargs):
            log_messages.append(msg % args if args else msg)

        monkeypatch.setattr(logger, 'debug', capture_debug)

        instance._wait_for_pods_to_run(
            namespace='ns',
            context='ctx',
            cluster_name='cn',
            new_pods=[pod],
        )
        return results, log_messages

    @staticmethod
    def _make_running_container_status():
        cs = mock.MagicMock()
        cs.state.running = True
        cs.state.waiting = None
        cs.state.terminated = None
        cs.last_state.terminated = None
        return cs

    def test_pulling_image_reason_during_actual_pull(self, monkeypatch):
        """While containers are in ContainerCreating, the event-based
        'Pulling' reason (with image name) should be reported."""
        monkeypatch.setattr(
            instance, '_get_pod_pending_reason', lambda *a, **kw:
            ('Pulling', 'Pulling image "us-docker.pkg.dev/foo:v1"'))

        def pending_creating(pod):
            pod.status.phase = 'Pending'
            cs = _make_container_status(waiting_reason='ContainerCreating')
            cs.state = mock.MagicMock()
            cs.state.waiting = mock.MagicMock()
            cs.state.waiting.reason = 'ContainerCreating'
            cs.state.terminated = None
            cs.last_state.terminated = None
            pod.status.container_statuses = [cs]
            pod.status.init_container_statuses = []

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        results, log_msgs = self._run_wait(monkeypatch,
                                           [pending_creating, running])

        assert results[0] == [(False, 'Pulling')]
        pull_logs = [m for m in log_msgs if 'Pulling' in m]
        assert any('us-docker.pkg.dev/foo:v1' in m for m in pull_logs)

    def test_pod_initializing_overrides_pulling_reason(self, monkeypatch):
        """When containers show PodInitializing with a running init
        container, the reason must reflect the init container name."""
        monkeypatch.setattr(
            instance, '_get_pod_pending_reason', lambda *a, **kw:
            ('Pulling', 'Pulling image "us-docker.pkg.dev/foo:v1"'))

        def pending_init(pod):
            pod.status.phase = 'Pending'
            cs = mock.MagicMock()
            cs.state = mock.MagicMock()
            cs.state.waiting = mock.MagicMock()
            cs.state.waiting.reason = 'PodInitializing'
            cs.state.terminated = None
            cs.last_state.terminated = None
            pod.status.container_statuses = [cs]
            pod.status.init_container_statuses = [
                _make_init_status_with_name(name='init-copy-home',
                                            running=True),
            ]

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        results, log_msgs = self._run_wait(monkeypatch, [pending_init, running])

        assert results[0] == [(False,
                               "init container 'init-copy-home' running (1/1)")]
        init_logs = [m for m in log_msgs if 'init container' in m]
        assert len(init_logs) >= 1
        assert "'init-copy-home'" in init_logs[0]
        assert '(1/1)' in init_logs[0]
        assert 'Pulling' not in init_logs[0]

    @staticmethod
    def _pod_initializing_with(init_statuses):
        """A Pending pod whose main container reports PodInitializing."""

        def apply(pod):
            pod.status.phase = 'Pending'
            cs = mock.MagicMock()
            cs.state = mock.MagicMock()
            cs.state.waiting = mock.MagicMock()
            cs.state.waiting.reason = 'PodInitializing'
            cs.state.terminated = None
            cs.last_state.terminated = None
            pod.status.container_statuses = [cs]
            pod.status.init_container_statuses = init_statuses

        return apply

    @pytest.mark.parametrize('make_init_statuses,expected_reason,exempt', [
        pytest.param(lambda: [
            _make_init_status_with_name(name='init-copy-home',
                                        terminated_exit_code=0),
        ],
                     'container creation',
                     True,
                     id='init-done-main-containers-being-created'),
        pytest.param(lambda: [
            _make_init_status_with_name(name='init-setup-ssh',
                                        terminated_exit_code=0),
            _make_init_status_with_name(name='init-copy-home',
                                        waiting_reason='ContainerCreating'),
        ],
                     "init container 'init-copy-home' starting (2/2)",
                     True,
                     id='being-created'),
        pytest.param(lambda: [
            _make_init_status_with_name(name='init-setup-ssh',
                                        terminated_exit_code=0),
            _make_init_status_with_name(name='init-copy-home',
                                        waiting_reason='PodInitializing'),
        ],
                     "init container 'init-copy-home' starting (2/2)",
                     True,
                     id='being-created-reported-as-podinitializing'),
        pytest.param(lambda: [
            _make_init_status_with_name(name='init-copy-home',
                                        waiting_reason='ContainerCreating'),
            _make_init_status_with_name(name='init-sidecar', running=True),
        ],
                     "init container 'init-sidecar' running (2/2)",
                     True,
                     id='running-outranks-being-created'),
    ])
    def test_init_phase_states_are_distinguished(self, monkeypatch,
                                                 make_init_statuses,
                                                 expected_reason, exempt):
        """_check_init_containers reports three different things: an init
        container running (arbitrary user work), one the kubelet is still
        creating (most often pulling an image of its own), and neither -- the
        init phase is over and the kubelet is creating the main containers,
        which it keeps reporting as PodInitializing for their own image pull.
        The first two get an init-container label; the last falls through to
        the ContainerCreating handling and, with no event to consult here, the
        'container creation' fallback. All three are exempt from the
        no-progress deadline.
        """
        monkeypatch.setattr(instance, '_get_pod_pending_reason',
                            lambda *a, **kw: None)

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        results, _ = self._run_wait(
            monkeypatch,
            [self._pod_initializing_with(make_init_statuses()), running])
        assert results[0] == [(False, expected_reason)]
        assert instance._reason_is_exempt_from_stall(expected_reason) is exempt

    @pytest.mark.parametrize('init_state,events,expected_reason', [
        pytest.param('starting', [
            ('FailedCreatePodSandBox', 'Warning', 'plugin not initialized',
             3000),
        ],
                     'FailedCreatePodSandBox',
                     id='live-warning-replaces-the-assumption'),
        pytest.param('starting', [
            ('FailedScheduling', 'Warning', 'insufficient cpu', 1000),
        ],
                     "init container 'init-copy-home' starting (1/1)",
                     id='pre-bind-warning-does-not'),
        pytest.param('starting', [
            ('Pulling', 'Normal', 'Pulling image "foo:bar"', 3000),
        ],
                     "init container 'init-copy-home' starting (1/1)",
                     id='allow-listed-normal-is-not-consulted'),
        pytest.param('running', [
            ('FailedCreatePodSandBox', 'Warning', 'plugin not initialized',
             3000),
        ],
                     "init container 'init-copy-home' running (1/1)",
                     id='a-running-init-container-outranks-a-live-warning'),
    ])
    def test_a_live_warning_replaces_the_starting_assumption(
            self, monkeypatch, init_state, events, expected_reason):
        """'starting' says only that the kubelet has not started the container
        yet; that this is legitimately slow work -- and so stall-exempt -- is an
        assumption, and the same state is what a pod shows when the kubelet
        cannot start it at all. So a live Warning replaces it, since it is both
        truer and bounded by the no-progress deadline.

        Only the assumption gives way: a Warning the pod has already moved past
        does not displace it, an allow-listed Normal is not consulted (exempt
        either way, and the init label names the container being waited on), and
        an init container the kubelet reports as *running* is not an assumption
        at all.
        """
        pod_events = [
            _make_pod_event(reason, event_type, message, last_observed=at)
            for reason, event_type, message, at in events
        ] + [
            _make_pod_event('Scheduled',
                            'Normal',
                            'Successfully assigned ns/p to node-1',
                            last_observed=2000)
        ]
        monkeypatch.setattr(instance, '_get_pod_events',
                            lambda *a, **kw: pod_events)

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        init_status = _make_init_status_with_name(
            name='init-copy-home',
            running=init_state == 'running',
            waiting_reason=('ContainerCreating'
                            if init_state == 'starting' else None))
        results, _ = self._run_wait(
            monkeypatch, [self._pod_initializing_with([init_status]), running])
        assert results[0] == [(False, expected_reason)]

    def test_a_running_init_container_does_not_read_the_events(
            self, monkeypatch):
        """The events lookup is skipped outright, not just outranked: a pod
        whose init container is running needs no event to explain it, and each
        poll of every pod would otherwise cost an extra API call."""
        calls = []

        def _events(*args, **kwargs):
            calls.append(args)
            return []

        monkeypatch.setattr(instance, '_get_pod_events', _events)

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        init_status = _make_init_status_with_name(name='init-copy-home',
                                                  running=True)
        self._run_wait(monkeypatch,
                       [self._pod_initializing_with([init_status]), running])
        assert not calls

    def test_pod_initializing_multiple_init_containers(self, monkeypatch):
        """With multiple init containers, report the currently running one."""
        monkeypatch.setattr(instance, '_get_pod_pending_reason',
                            lambda *a, **kw: None)

        def pending_init(pod):
            pod.status.phase = 'Pending'
            cs = mock.MagicMock()
            cs.state = mock.MagicMock()
            cs.state.waiting = mock.MagicMock()
            cs.state.waiting.reason = 'PodInitializing'
            cs.state.terminated = None
            cs.last_state.terminated = None
            pod.status.container_statuses = [cs]
            pod.status.init_container_statuses = [
                _make_init_status_with_name(name='init-setup-ssh',
                                            terminated_exit_code=0),
                _make_init_status_with_name(name='init-copy-home',
                                            running=True),
            ]

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        results, _ = self._run_wait(monkeypatch, [pending_init, running])
        assert results[0] == [(False,
                               "init container 'init-copy-home' running (2/2)")]

    def test_log_message_includes_image_during_pull(self, monkeypatch):
        """The provision log must include the image name during actual pull."""
        monkeypatch.setattr(
            instance, '_get_pod_pending_reason', lambda *a, **kw:
            ('Pulling', 'Pulling image "registry.io/myimg:latest"'))

        def pending_creating(pod):
            pod.status.phase = 'Pending'
            cs = mock.MagicMock()
            cs.state = mock.MagicMock()
            cs.state.waiting = mock.MagicMock()
            cs.state.waiting.reason = 'ContainerCreating'
            cs.state.terminated = None
            cs.last_state.terminated = None
            pod.status.container_statuses = [cs]
            pod.status.init_container_statuses = []

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        _, log_msgs = self._run_wait(monkeypatch, [pending_creating, running])
        pending_logs = [m for m in log_msgs if 'is pending' in m]
        assert len(pending_logs) == 1
        assert 'Pulling' in pending_logs[0]
        assert 'registry.io/myimg:latest' in pending_logs[0]

    def test_log_message_no_image_during_init(self, monkeypatch):
        """The provision log must NOT include stale image pull info
        when the pod is actually waiting for init containers."""
        monkeypatch.setattr(
            instance, '_get_pod_pending_reason', lambda *a, **kw:
            ('Pulling', 'Pulling image "us-docker.pkg.dev/foo:v1"'))

        def pending_init(pod):
            pod.status.phase = 'Pending'
            cs = mock.MagicMock()
            cs.state = mock.MagicMock()
            cs.state.waiting = mock.MagicMock()
            cs.state.waiting.reason = 'PodInitializing'
            cs.state.terminated = None
            cs.last_state.terminated = None
            pod.status.container_statuses = [cs]
            pod.status.init_container_statuses = [
                _make_init_status_with_name(name='init-copy-home',
                                            running=True),
            ]

        def running(pod):
            pod.status.phase = 'Running'
            pod.status.container_statuses = [
                self._make_running_container_status()
            ]

        _, log_msgs = self._run_wait(monkeypatch, [pending_init, running])
        pending_logs = [m for m in log_msgs if 'is pending' in m]
        assert len(pending_logs) == 1
        assert 'init container' in pending_logs[0]
        assert 'Pulling image' not in pending_logs[0]


class TestConfigureRuntimeClass:
    """Tests for _configure_runtime_class.

    A falsy runtimeClassName (e.g. '' or None from a
    kubernetes.pod_config override) means the user explicitly disabled
    the runtime class. It must be stripped from ALL pods: the
    Kubernetes API rejects an empty string with 'resource name may not
    be empty', so leaving it on CPU-only pods breaks their creation.
    """

    def _pod_spec(self, runtime_class_name=...):
        spec = {'containers': [{'name': 'c'}]}
        if runtime_class_name is not ...:
            spec['runtimeClassName'] = runtime_class_name
        return {'spec': spec}

    def test_cpu_pod_empty_string_override_is_stripped(self):
        pod_spec = self._pod_spec(runtime_class_name='')
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=True,
                                          needs_gpus_nvidia=False)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_cpu_pod_none_override_is_stripped(self):
        pod_spec = self._pod_spec(runtime_class_name=None)
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=False,
                                          needs_gpus_nvidia=False)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_gpu_pod_falsy_override_not_replaced_with_nvidia(self):
        pod_spec = self._pod_spec(runtime_class_name='')
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=True,
                                          needs_gpus_nvidia=True)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_gpu_pod_gets_nvidia_when_runtime_exists(self):
        pod_spec = self._pod_spec()
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=True,
                                          needs_gpus_nvidia=True)
        assert pod_spec['spec']['runtimeClassName'] == 'nvidia'

    def test_gpu_pod_unchanged_when_runtime_missing(self):
        pod_spec = self._pod_spec()
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=False,
                                          needs_gpus_nvidia=True)
        assert 'runtimeClassName' not in pod_spec['spec']

    def test_user_custom_runtime_class_is_preserved(self):
        pod_spec = self._pod_spec(runtime_class_name='sysbox-runc')
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=True,
                                          needs_gpus_nvidia=True)
        assert pod_spec['spec']['runtimeClassName'] == 'sysbox-runc'

    def test_cpu_pod_custom_runtime_class_is_preserved(self):
        pod_spec = self._pod_spec(runtime_class_name='sysbox-runc')
        instance._configure_runtime_class(pod_spec,
                                          nvidia_runtime_exists=True,
                                          needs_gpus_nvidia=False)
        assert pod_spec['spec']['runtimeClassName'] == 'sysbox-runc'


# ---------- Pod creation 409 "object is being deleted" handling ----------


class TestCreatePodFinalizerHandling:
    """Recovery path for the 409 ``object is being deleted`` error:

    ``_create_namespaced_pod_with_retries`` force-removes the terminating pod
    (strip Kueue finalizer + force-delete grace=0), then recreates it.
    """

    _DELETING_MSG = ('object is being deleted: pods "t-reco-head" already '
                     'exists')

    def _conflict_exc(self):
        return _make_api_exception(409,
                                   'Conflict',
                                   body=json.dumps(
                                       {'message': self._DELETING_MSG}))

    def test_strips_kueue_finalizer_then_recreates(self, monkeypatch):
        """Kueue case: strip the finalizer, force-delete (grace 0), recreate."""
        conflict = self._conflict_exc()
        created_pod = mock.MagicMock()
        created_pod.metadata.name = 't-reco-head'

        stuck_pod = mock.MagicMock()
        stuck_pod.metadata.finalizers = [
            'kueue.x-k8s.io/managed', 'example.com/other'
        ]

        core_api_mock = mock.MagicMock()
        # 1: initial create 409s; 2: create after force-removing the old pod
        # succeeds.
        core_api_mock.create_namespaced_pod.side_effect = [
            conflict, created_pod
        ]
        core_api_mock.read_namespaced_pod.return_value = stuck_pod

        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **k: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *a, **k: FakeApiException)

        pod_spec = {
            'metadata': {
                'name': 't-reco-head'
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }
        result = instance._create_namespaced_pod_with_retries(
            'default', pod_spec, None)

        assert result is created_pod
        # JSON patch (list body), not strategic-merge (which no-ops on the
        # finalizers list); keeps the unrelated finalizer, drops only Kueue's.
        patch_call = core_api_mock.patch_namespaced_pod.call_args
        assert patch_call.args[2] == [{
            'op': 'replace',
            'path': '/metadata/finalizers',
            'value': ['example.com/other']
        }]
        # Removing the finalizer alone leaves the pod lingering for its grace
        # period, so it must also be force-deleted (grace 0) before recreating.
        assert any(
            c.kwargs.get('grace_period_seconds') == 0
            for c in core_api_mock.delete_namespaced_pod.call_args_list)
        assert core_api_mock.create_namespaced_pod.call_count == 2

    def test_force_delete_without_finalizer_then_recreates(self, monkeypatch):
        """Non-Kueue case: no finalizer to strip; force-delete (grace 0) then

        recreate. The pod is read (to check finalizers) but never patched.
        """
        conflict = self._conflict_exc()
        created_pod = mock.MagicMock()
        created_pod.metadata.name = 't-reco-head'

        plain_pod = mock.MagicMock()
        plain_pod.metadata.finalizers = None

        core_api_mock = mock.MagicMock()
        core_api_mock.create_namespaced_pod.side_effect = [
            conflict, created_pod
        ]
        core_api_mock.read_namespaced_pod.return_value = plain_pod

        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **k: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *a, **k: FakeApiException)

        pod_spec = {
            'metadata': {
                'name': 't-reco-head'
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }
        result = instance._create_namespaced_pod_with_retries(
            'default', pod_spec, None)

        assert result is created_pod
        # No Kueue finalizer, so no patch; still force-deleted (grace 0).
        core_api_mock.patch_namespaced_pod.assert_not_called()
        assert any(
            c.kwargs.get('grace_period_seconds') == 0
            for c in core_api_mock.delete_namespaced_pod.call_args_list)
        assert core_api_mock.create_namespaced_pod.call_count == 2

    def test_pod_gc_d_between_read_and_patch(self, monkeypatch):
        """If the pod is GC'd between read and finalizer-patch, the 404 on the

        patch is the success state (pod gone) — return (skipping the redundant
        force-delete) and let the caller recreate, rather than raising.
        """
        conflict = self._conflict_exc()
        not_found = _make_api_exception(404, 'Not Found')
        created_pod = mock.MagicMock()
        created_pod.metadata.name = 't-reco-head'

        stuck_pod = mock.MagicMock()
        stuck_pod.metadata.finalizers = ['kueue.x-k8s.io/managed']

        core_api_mock = mock.MagicMock()
        core_api_mock.create_namespaced_pod.side_effect = [
            conflict, created_pod
        ]
        core_api_mock.read_namespaced_pod.return_value = stuck_pod
        core_api_mock.patch_namespaced_pod.side_effect = not_found

        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **k: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *a, **k: FakeApiException)

        pod_spec = {
            'metadata': {
                'name': 't-reco-head'
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }
        result = instance._create_namespaced_pod_with_retries(
            'default', pod_spec, None)

        assert result is created_pod
        # 404 on patch => pod already gone => skip force-delete, just recreate.
        core_api_mock.delete_namespaced_pod.assert_not_called()
        assert core_api_mock.create_namespaced_pod.call_count == 2

    def test_asserts_pod_is_terminating(self, monkeypatch):
        """The helper is only valid for a terminating pod; if the read returns a

        live pod (no deletionTimestamp), the precondition assert fires rather
        than force-deleting a healthy pod.
        """
        conflict = self._conflict_exc()
        live_pod = mock.MagicMock()
        live_pod.metadata.deletion_timestamp = None  # not terminating

        core_api_mock = mock.MagicMock()
        core_api_mock.create_namespaced_pod.side_effect = conflict
        core_api_mock.read_namespaced_pod.return_value = live_pod

        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **k: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *a, **k: FakeApiException)

        pod_spec = {
            'metadata': {
                'name': 't-reco-head'
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }
        with pytest.raises(AssertionError):
            instance._create_namespaced_pod_with_retries(
                'default', pod_spec, None)
        # Must not have touched the live pod.
        core_api_mock.patch_namespaced_pod.assert_not_called()
        core_api_mock.delete_namespaced_pod.assert_not_called()


# ---------- Pod creation 500 "failed calling webhook" handling ----------


class TestCreatePodWebhookUnavailable:
    """An admission webhook that cannot be called is retried, then raised as a
    KubernetesError naming the webhook instead of a raw ApiException."""

    _WEBHOOK_MSG = (
        'Internal error occurred: failed calling webhook "mpod.kb.io": '
        'failed to call webhook: Post "https://kueue-webhook-service.'
        'kueue-system.svc:443/mutate--v1-pod?timeout=10s": no endpoints '
        'available for service "kueue-webhook-service"')

    @staticmethod
    def _api_exc(message):
        return _make_api_exception(500,
                                   'Internal Server Error',
                                   body=json.dumps({'message': message}))

    @staticmethod
    def _patch(monkeypatch, create_side_effect):
        core_api_mock = mock.MagicMock()
        core_api_mock.create_namespaced_pod.side_effect = create_side_effect
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **k: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *a, **k: FakeApiException)
        clock = [1000.0]
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        monkeypatch.setattr(instance.time, 'time', lambda: clock[0])
        monkeypatch.setattr(instance.time, 'sleep', fake_sleep)
        return core_api_mock, sleeps

    @staticmethod
    def _create():
        pod_spec = {
            'metadata': {
                'name': 'c-head'
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }
        return instance._create_namespaced_pod_with_retries(
            'default', pod_spec, 'ctx-a')

    def test_retries_until_webhook_recovers(self, monkeypatch):
        created_pod = mock.MagicMock()
        core_api_mock, sleeps = self._patch(monkeypatch, [
            self._api_exc(self._WEBHOOK_MSG),
            self._api_exc(self._WEBHOOK_MSG), created_pod
        ])

        assert self._create() is created_pod
        assert core_api_mock.create_namespaced_pod.call_count == 3
        assert len(sleeps) == 2

    def test_raises_kubernetes_error_naming_webhook(self, monkeypatch):
        core_api_mock, sleeps = self._patch(monkeypatch,
                                            self._api_exc(self._WEBHOOK_MSG))

        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._create()

        message = str(exc_info.value)
        assert 'admission webhook \'mpod.kb.io\'' in message
        assert 'context \'ctx-a\'' in message
        assert 'not a lack of resources' in message
        assert 'no endpoints available' in message
        assert exc_info.value.insufficent_resources is None
        assert core_api_mock.create_namespaced_pod.call_count > 2
        assert sum(sleeps) == pytest.approx(
            instance._WEBHOOK_UNAVAILABLE_RETRY_SECONDS)

    def test_reason_reaches_block_output(self, monkeypatch,
                                         mock_format_resource):
        """The failover loop keeps str(KubernetesError) as the reason; it must
        name the webhook in the summary and carry no capacity hint."""
        self._patch(monkeypatch, self._api_exc(self._WEBHOOK_MSG))
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._create()

        backend = cloud_vm_ray_backend.RetryingVmProvisioner.__new__(
            cloud_vm_ray_backend.RetryingVmProvisioner)
        k8s_resource = mock.MagicMock()
        k8s_resource.zone = None
        k8s_resource.region = 'ctx-a'
        k8s_resource.cloud = clouds.Kubernetes()
        msg = backend._insufficient_resources_msg(k8s_resource, {k8s_resource},
                                                  None,
                                                  last_error_reason=str(
                                                      exc_info.value))
        blocks = cloud_vm_ray_backend._format_provision_failure_blocks(
            {k8s_resource: sky_exceptions.ResourcesUnavailableError(msg)})

        assert 'Reason: Pod creation in context \'ctx-a\'' in blocks
        assert 'mpod.kb.io' in blocks
        assert 'Hint:' not in blocks

    def test_final_attempt_at_the_deadline(self, monkeypatch):
        """A webhook that recovers in the last backoff interval is still
        reached: the last sleep is cut short to land on the deadline."""
        created_pod = mock.MagicMock()
        clock_start = 1000.0
        deadline = clock_start + instance._WEBHOOK_UNAVAILABLE_RETRY_SECONDS

        def create(*args, **kwargs):
            del args, kwargs  # Unused.
            if instance.time.time() < deadline:
                raise self._api_exc(self._WEBHOOK_MSG)
            return created_pod

        core_api_mock, sleeps = self._patch(monkeypatch, create)

        assert self._create() is created_pod
        assert sum(sleeps) == pytest.approx(
            instance._WEBHOOK_UNAVAILABLE_RETRY_SECONDS)
        assert core_api_mock.create_namespaced_pod.call_count == len(sleeps) + 1

    def test_other_500_is_not_retried(self, monkeypatch):
        core_api_mock, sleeps = self._patch(
            monkeypatch, self._api_exc('etcdserver: request timed out'))

        with pytest.raises(FakeApiException):
            self._create()

        assert core_api_mock.create_namespaced_pod.call_count == 1
        assert not sleeps

    @pytest.mark.parametrize('first_error', [
        (422, 'Unprocessable Entity', 'Pod "c-head" is invalid: '
         'FieldValueForbidden: AppArmorProfile: nil'),
        (409, 'Conflict',
         'object is being deleted: pods "c-head" already exists'),
    ],
                             ids=['apparmor-422', 'terminating-409'])
    def test_second_attempt_retries_webhook(self, monkeypatch, first_error):
        """The create after the AppArmor 422 or 409 handling also retries
        while the webhook cannot be called."""
        status, reason, message = first_error
        created_pod = mock.MagicMock()
        core_api_mock, sleeps = self._patch(monkeypatch, [
            _make_api_exception(
                status, reason, body=json.dumps({'message': message})),
            self._api_exc(self._WEBHOOK_MSG), created_pod
        ])
        core_api_mock.read_namespaced_pod.return_value.metadata.finalizers = (
            None)
        pod_spec = {
            'metadata': {
                'name': 'c-head',
                'annotations': {
                    'container.apparmor.security.beta.kubernetes.io/'
                    f'{k8s_constants.RAY_NODE_CONTAINER_NAME}': 'unconfined'
                },
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            },
        }

        assert instance._create_namespaced_pod_with_retries(
            'default', pod_spec, 'ctx-a') is created_pod
        assert core_api_mock.create_namespaced_pod.call_count == 3
        assert len(sleeps) == 1


_LAUNCHED = datetime.datetime(2026, 10, 1, tzinfo=datetime.timezone.utc)


def _fake_taint(key, value=None, effect='NoExecute', time_added=None):
    taint = mock.Mock()
    taint.key = key
    taint.value = value
    taint.effect = effect
    taint.time_added = time_added
    return taint


def _fake_node(ready=True, unschedulable=False, taints=None):
    node = mock.Mock()
    condition = mock.Mock()
    condition.type = 'Ready'
    condition.status = 'True' if ready else 'False'
    node.status.conditions = [condition]
    node.spec.unschedulable = unschedulable
    node.spec.taints = taints or []
    return node


def _get_node_via_read_node(context, resource, name, **kwargs):
    """reads.get_object() answered by the faked core_api().read_node()."""
    del kwargs
    assert resource == reads.NODES
    try:
        items = [kubernetes.core_api(context).read_node(name)]
    except kubernetes.api_exception() as e:
        if e.status != 404:
            raise
        items = []
    return reads.ReadResult(items=items,
                            resource_version='',
                            staleness_seconds=0,
                            reason=None)


def _core_api_reading(nodes, pod_events=None):
    """A core API serving `nodes` (name -> node or exception to raise) and
    `pod_events` (pod name -> events, newest first)."""

    def _read_node(name, **kwargs):
        del kwargs
        value = nodes[name]
        if isinstance(value, Exception):
            raise value
        return value

    def _list_events(namespace, field_selector, **kwargs):
        del namespace, kwargs
        pod_name = field_selector.rsplit('=', 1)[1]
        return mock.Mock(items=(pod_events or {}).get(pod_name, []))

    core_api = mock.Mock()
    core_api.read_node.side_effect = _read_node
    core_api.list_namespaced_event.side_effect = _list_events
    return core_api


class TestCreatePodInvalidSpec:
    """A pod spec the API server rejects as invalid (422, reason Invalid) is
    raised as ProvisionUnsupportedError: the same spec is rejected the same
    way on every attempt, so a caller waiting for capacity must not retry it.
    Every other rejection keeps its current handling."""

    _INVALID_MSG = ('Pod "c-head" is invalid: [spec.volumes[4].name: '
                    'Duplicate value: "dshm", spec.containers[0].volumeMounts'
                    '[3].mountPath: Invalid value: "/dev/shm": must be unique]')

    @staticmethod
    def _status(code, reason, message):
        return _make_api_exception(code,
                                   reason,
                                   body=json.dumps({
                                       'kind': 'Status',
                                       'status': 'Failure',
                                       'message': message,
                                       'reason': reason,
                                       'code': code,
                                   }))

    @staticmethod
    def _patch(monkeypatch, create_side_effect):
        core_api_mock = mock.MagicMock()
        core_api_mock.create_namespaced_pod.side_effect = create_side_effect
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **k: core_api_mock)
        monkeypatch.setattr('sky.adaptors.kubernetes.api_exception',
                            lambda *a, **k: FakeApiException)
        monkeypatch.setattr(instance.time, 'sleep', lambda seconds: None)
        return core_api_mock

    @staticmethod
    def _create():
        pod_spec = {
            'metadata': {
                'name': 'c-head',
                'annotations': {}
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }
        return instance._create_namespaced_pod_with_retries(
            'default', pod_spec, 'ctx-a')

    def test_invalid_spec_raises_provision_unsupported(self, monkeypatch):
        rejection = self._status(422, 'Invalid', self._INVALID_MSG)
        core_api_mock = self._patch(monkeypatch, rejection)

        with pytest.raises(
                sky_exceptions.ProvisionUnsupportedError) as exc_info:
            self._create()

        message = str(exc_info.value)
        assert 'context \'ctx-a\'' in message
        assert 'Duplicate value: "dshm"' in message
        assert exc_info.value.__cause__ is rejection
        # Not a capacity failure: a managed job reading the failover history
        # stops instead of retrying.
        assert not isinstance(exc_info.value,
                              sky_exceptions.ResourcesUnavailableError)
        assert core_api_mock.create_namespaced_pod.call_count == 1

    @pytest.mark.parametrize('code,reason,message', [
        (403, 'Forbidden', 'pods "c-head" is forbidden: exceeded quota: '
         'team, requested: pods=1, used: pods=4, limited: pods=4'),
        (400, 'BadRequest', 'admission webhook "validate.example.com" '
         'denied the request: missing label'),
        (422, 'Invalid', 'admission webhook "validate.example.com" '
         'denied the request: spec.priorityClassName: Invalid value'),
        (422, '', 'something without a reason'),
        (500, 'InternalError', 'etcdserver: request timed out'),
    ],
                             ids=[
                                 'quota-403', 'webhook-400', 'webhook-422',
                                 'no-reason-422', 'other-500'
                             ])
    def test_other_rejections_are_unchanged(self, monkeypatch, code, reason,
                                            message):
        """Quota, webhook denials and anything else stay raw ApiExceptions,
        which failover reports as unavailable resources and retries."""
        self._patch(monkeypatch, self._status(code, reason, message))

        with pytest.raises(FakeApiException):
            self._create()

    def test_unparsable_body_is_unchanged(self, monkeypatch):
        self._patch(
            monkeypatch,
            _make_api_exception(422, 'Unprocessable Entity', body='not json'))

        with pytest.raises(FakeApiException):
            self._create()

    def test_apparmor_fallback_still_applies(self, monkeypatch):
        """The AppArmor 422 is worked around, not reported as invalid."""
        created_pod = mock.MagicMock()
        apparmor = self._status(
            422, 'Invalid', 'Pod "c-head" is invalid: FieldValueForbidden: '
            'AppArmorProfile: nil')
        core_api_mock = self._patch(monkeypatch, [apparmor, created_pod])
        pod_spec = {
            'metadata': {
                'name': 'c-head',
                'annotations': {
                    'container.apparmor.security.beta.kubernetes.io/'
                    f'{instance.k8s_constants.RAY_NODE_CONTAINER_NAME}': 'unconfined'
                }
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }

        assert instance._create_namespaced_pod_with_retries(
            'default', pod_spec, 'ctx-a') is created_pod
        assert core_api_mock.create_namespaced_pod.call_count == 2

    def test_invalid_after_apparmor_fallback(self, monkeypatch):
        """The create retried without the AppArmor annotation is classified
        too."""
        apparmor = self._status(
            422, 'Invalid', 'Pod "c-head" is invalid: FieldValueForbidden: '
            'AppArmorProfile: nil')
        invalid = self._status(422, 'Invalid', self._INVALID_MSG)
        self._patch(monkeypatch, [apparmor, invalid])
        pod_spec = {
            'metadata': {
                'name': 'c-head',
                'annotations': {
                    'container.apparmor.security.beta.kubernetes.io/'
                    f'{instance.k8s_constants.RAY_NODE_CONTAINER_NAME}': 'unconfined'
                }
            },
            'spec': {
                'containers': [{
                    'name': 'main'
                }]
            }
        }

        with pytest.raises(sky_exceptions.ProvisionUnsupportedError):
            instance._create_namespaced_pod_with_retries(
                'default', pod_spec, 'ctx-a')


class TestGetMissingNodeReason:
    """Tests for explaining a lost node from current Kubernetes node state."""

    def _reason(self, nodes, **kwargs):
        """nodes: dict of node name -> fake node, or an Exception to raise."""
        with mock.patch.object(instance.kubernetes,
                               'core_api',
                               return_value=_core_api_reading(nodes)), \
                mock.patch.object(reads, 'get_object',
                                  _get_node_via_read_node):
            return instance.get_missing_node_reason(list(nodes),
                                                    {'context': 'ctx'},
                                                    **kwargs)

    @staticmethod
    def _not_found():
        exc = kubernetes.api_exception()(status=404, reason='Not Found')
        return exc

    def test_no_node_names_returns_none(self):
        assert instance.get_missing_node_reason([], {'context': 'ctx'}) is None
        assert instance.get_missing_node_reason([None, ''],
                                                {'context': 'ctx'}) is None

    def test_healthy_nodes_return_none(self):
        assert self._reason({'node-1': _fake_node()}) is None

    def test_deleted_node_reported(self):
        assert self._reason({'node-1': self._not_found()
                            }) == 'node node-1 no longer exists'

    def test_not_ready_node_reported(self):
        assert self._reason({'node-1': _fake_node(ready=False)
                            }) == 'node node-1 is NotReady'

    def test_cordoned_node_reported(self):
        assert self._reason({'node-1': _fake_node(unschedulable=True)
                            }) == 'node node-1 is cordoned'

    def test_not_ready_takes_precedence_over_cordoned(self):
        assert self._reason({
            'node-1': _fake_node(ready=False, unschedulable=True)
        }) == 'node node-1 is NotReady'

    def test_healthy_nodes_omitted_from_multi_node_result(self):
        assert self._reason({
            'node-1': _fake_node(),
            'node-2': self._not_found(),
        }) == 'node node-2 no longer exists'

    def test_multiple_bad_nodes_joined(self):
        assert self._reason({
            'node-1': self._not_found(),
            'node-2': _fake_node(ready=False),
        }) == 'node node-1 no longer exists; node node-2 is NotReady'

    def test_duplicate_node_names_reported_once(self):
        # Several pods on one node yield the same name more than once.
        assert self._reason({'node-1': self._not_found()
                            }) == 'node node-1 no longer exists'

    def test_non_404_api_error_is_swallowed(self):
        # A transient API error must not be reported as a node problem.
        err = kubernetes.api_exception()(status=500, reason='Server Error')
        assert self._reason({'node-1': err}) is None

    def test_unexpected_error_is_swallowed(self):
        assert self._reason({'node-1': RuntimeError('boom')}) is None

    def test_taints_ignored_without_tolerations(self):
        node = _fake_node(taints=[_fake_taint('t', 'x')])
        assert self._reason({'node-1': node}) is None

    def test_untolerated_new_noexecute_taint_reported(self):
        node = _fake_node(taints=[
            _fake_taint(
                't', 'x', time_added=_LAUNCHED + datetime.timedelta(hours=1)),
            _fake_taint('no-value'),
            _fake_taint('soft', 'x', effect='NoSchedule'),
        ])
        assert self._reason({'node-1': node}, tolerations=[],
                            since=_LAUNCHED) == (
                                'node node-1 has NoExecute taint t=x, no-value')

    def test_tolerated_taint_not_reported(self):
        node = _fake_node(taints=[_fake_taint('pool', 'ml')])
        tolerations = [{
            'key': 'pool',
            'operator': 'Equal',
            'value': 'ml',
            'effect': 'NoExecute'
        }]
        assert self._reason(
            {'node-1': node}, tolerations=tolerations, since=_LAUNCHED) is None

    def test_toleration_seconds_only_delays_eviction(self):
        node = _fake_node(taints=[_fake_taint('pool', 'ml')])
        tolerations = [{
            'key': 'pool',
            'operator': 'Exists',
            'effect': 'NoExecute',
            'tolerationSeconds': 300
        }]
        assert self._reason(
            {'node-1': node}, tolerations=tolerations,
            since=_LAUNCHED) == ('node node-1 has NoExecute taint pool=ml')

    def test_taint_within_clock_skew_of_the_launch_reported(self):
        node = _fake_node(taints=[
            _fake_taint(
                't', 'x', time_added=_LAUNCHED - datetime.timedelta(seconds=30))
        ])
        assert self._reason(
            {'node-1': node}, tolerations=[],
            since=_LAUNCHED) == ('node node-1 has NoExecute taint t=x')

    def test_taint_older_than_the_launch_not_reported(self):
        node = _fake_node(taints=[
            _fake_taint(
                't', 'x', time_added=_LAUNCHED - datetime.timedelta(hours=1))
        ])
        assert self._reason({'node-1': node}, tolerations=[],
                            since=_LAUNCHED) is None

    def test_not_ready_takes_precedence_over_taint(self):
        node = _fake_node(ready=False, taints=[_fake_taint('t', 'x')])
        assert self._reason({'node-1': node}, tolerations=[],
                            since=_LAUNCHED) == 'node node-1 is NotReady'


def _event(reason,
           message='',
           reporting_component=None,
           source=None,
           pod='c-head'):
    event = mock.Mock()
    event.involved_object.name = pod
    event.reason = reason
    event.message = message
    event.reporting_component = reporting_component
    event.source = mock.Mock(component=source)
    event.last_timestamp = _LAUNCHED + datetime.timedelta(hours=2)
    event.event_time = None
    event.metadata.creation_timestamp = event.last_timestamp
    return event


class TestGetClusterTerminationCause:
    """Who removed a cluster's pods, actor first."""

    def _cause(self, nodes, events=None, pods=None, events_by_pod=None):
        """events: the head pod's events, newest first. pods: pod -> node,
        by default the head pod on each node in turn (one pod per node)."""
        if pods is None:
            names = ['c-head'] + [f'c-worker{i}' for i in range(1, len(nodes))]
            pods = dict(zip(names, nodes))
        core_api = _core_api_reading(nodes, events_by_pod or
                                     {'c-head': events or []})
        with mock.patch.object(instance.kubernetes,
                               'core_api',
                               return_value=core_api), \
                mock.patch.object(reads, 'get_object',
                                  _get_node_via_read_node):
            return instance.get_cluster_termination_cause({'context': 'ctx'},
                                                          pods,
                                                          tolerations=[],
                                                          since=_LAUNCHED)

    def test_taint_eviction_names_the_taint(self):
        node = _fake_node(taints=[_fake_taint('skypilot.co/syslog-error', 'x')])
        assert self._cause({'node-1': node}, [
            _event('TaintManagerEviction', 'Marking for deletion Pod ns/c-head')
        ]) == ('Pod evicted by Kubernetes: NoExecute taint '
               'skypilot.co/syslog-error=x on node node-1.')

    def test_a_cancelled_taint_eviction_is_not_a_cause(self):
        # The head tolerated a taint for a while and the taint was lifted;
        # the worker was really evicted by a taint on its own node.
        nodes = {
            'node-1': _fake_node(),
            'node-2': _fake_node(taints=[_fake_taint('t', 'x')]),
        }
        assert self._cause(
            nodes,
            pods={
                'c-head': 'node-1',
                'c-worker1': 'node-2'
            },
            events_by_pod={
                'c-head': [
                    _event('TaintManagerEviction',
                           'Cancelling deletion of Pod ns/c-head')
                ],
                'c-worker1': [
                    _event('TaintManagerEviction',
                           'Marking for deletion Pod ns/c-worker1',
                           pod='c-worker1')
                ],
            }) == ('Pods evicted by Kubernetes: NoExecute taint t=x on node '
                   'node-2.')

    def test_only_a_cancelled_taint_eviction_is_no_cause(self):
        assert self._cause({'node-1': _fake_node()}, [
            _event('TaintManagerEviction',
                   'Cancelling deletion of Pod ns/c-head')
        ]) is None

    def test_taint_eviction_after_the_taint_was_lifted(self):
        assert self._cause(
            {'node-1': _fake_node()}, [_event('TaintManagerEviction')],
            pods={
                'c-head': 'node-1',
                'c-worker1': 'node-1'
            }) == ('Pods evicted by Kubernetes: NoExecute taint on '
                   'node node-1 (since removed).')

    def test_taint_eviction_does_not_claim_removal_when_unread(self):
        err = kubernetes.api_exception()(status=500, reason='Server Error')
        assert self._cause(
            {'node-1': err},
            [_event('TaintManagerEviction')
            ]) == ('Pod evicted by Kubernetes: NoExecute taint on '
                   'node node-1.')

    def test_deleting_node(self):
        not_found = kubernetes.api_exception()(status=404, reason='Not Found')
        assert self._cause({
            'node-1': not_found,
            'node-2': _fake_node()
        }, [_event('DeletingNode', 'Deleting node node-1')
           ]) == ('Node node-1 deleted in Kubernetes; pods lost.')

    def test_node_not_ready(self):
        assert self._cause({'node-1': _fake_node(ready=False)},
                           [_event('NodeNotReady', 'Node is not ready')
                           ]) == ('Node node-1 became NotReady; pods lost.')

    def test_node_not_ready_then_deleted(self):
        not_found = kubernetes.api_exception()(status=404, reason='Not Found')
        assert self._cause(
            {'node-1': not_found},
            [_event('NodeNotReady', 'Node is not ready')
            ]) == ('Node node-1 deleted in Kubernetes; pods lost.')

    def test_eviction_names_whoever_reported_it(self):
        assert self._cause({'node-1': _fake_node()}, [
            _event('Evicted',
                   'Evicted pod: Consolidating node',
                   reporting_component='karpenter')
        ]) == 'Pod evicted by karpenter: Evicted pod: Consolidating node.'
        assert self._cause({'node-1': _fake_node()}, [
            _event('Evicted',
                   'The node was low on resource: memory.',
                   source='kubelet')
        ]) == 'Pod evicted by kubelet: The node was low on resource: memory.'

    def test_eviction_without_a_reporter_names_no_one(self):
        assert self._cause(
            {'node-1': _fake_node()},
            [_event('Evicted', 'drained')]) == 'Pod evicted: drained.'

    @pytest.mark.parametrize('reason,expected', [
        ('Preempted', 'Pod preempted by Kubernetes scheduler: m.'),
        ('Stopped', 'Pod stopped by Kueue: m.'),
        ('ExcessPodDeleted', 'Pod deleted by Kueue (excess pod in group): m.'),
    ])
    def test_queue_and_scheduler_actors(self, reason, expected):
        assert self._cause({'node-1': _fake_node()},
                           [_event(reason, 'm')]) == expected

    def test_highest_ranked_event_wins(self):
        assert self._cause({'node-1': _fake_node()}, [
            _event('Evicted', 'drained'),
            _event('Stopped', 'quota'),
            _event('Killing', 'Stopping container'),
        ]) == 'Pod stopped by Kueue: quota.'

    def test_node_state_alone(self):
        not_found = kubernetes.api_exception()(status=404, reason='Not Found')
        assert self._cause({
            'node-1': not_found
        }) == ('Node node-1 deleted in Kubernetes; pods lost.')
        node = _fake_node(taints=[_fake_taint('t', 'x')])
        assert self._cause({
            'node-1': node
        }) == ('Node node-1 has NoExecute taint t=x; pods lost.')

    def test_taint_eviction_from_a_not_ready_node_names_its_taint(self):
        # The node lifecycle controller taints an unreachable node and evicts
        # its pods; the node is still NotReady and tainted at refresh time.
        node = _fake_node(
            ready=False, taints=[_fake_taint('node.kubernetes.io/unreachable')])
        assert self._cause(
            {'node-1': node},
            [_event('TaintManagerEviction')
            ]) == ('Pod evicted by Kubernetes: NoExecute taint '
                   'node.kubernetes.io/unreachable on node node-1.')

    def test_taint_eviction_from_a_not_ready_node_without_its_taint(self):
        assert self._cause(
            {'node-1': _fake_node(ready=False)},
            [_event('TaintManagerEviction')
            ]) == ('Pod evicted by Kubernetes: NoExecute taint on '
                   'node node-1, which is NotReady.')

    def test_taint_eviction_from_a_deleted_node(self):
        not_found = kubernetes.api_exception()(status=404, reason='Not Found')
        assert self._cause(
            {'node-1': not_found},
            [_event('TaintManagerEviction')
            ]) == ('Pod evicted by Kubernetes: NoExecute taint on '
                   'node node-1 (node since deleted).')

    def test_taint_on_another_node_is_not_blamed(self):
        # The head pod's node recovered; a worker node carries an unrelated
        # taint. The evicted pod's own node is the one explained.
        tainted = _fake_node(taints=[_fake_taint('other', 'x')])
        assert self._cause({
            'node-1': _fake_node(),
            'node-2': tainted
        }, [_event('TaintManagerEviction')
           ]) == ('Pods evicted by Kubernetes: NoExecute taint on node node-1 '
                  '(since removed).')

    def test_recovered_node_alone_is_named(self):
        assert self._cause({
            'node-1': _fake_node(),
            'node-2': _fake_node()
        }, [_event('NodeNotReady', 'Node is not ready')
           ]) == ('Node node-1 became NotReady; pods lost.')

    def test_most_decisive_event_across_pods_wins(self):
        assert self._cause(
            {
                'node-1': _fake_node(),
                'node-2': _fake_node()
            },
            events_by_pod={
                'c-head': [_event('NodeNotReady', 'Node is not ready')],
                'c-worker1': [_event('Preempted', 'by p', pod='c-worker1')],
            }) == 'Pods preempted by Kubernetes scheduler: by p.'

    def test_cordon_alone_is_not_a_cause(self):
        assert self._cause({'node-1': _fake_node(unschedulable=True)}) is None

    def test_nothing_says(self):
        assert self._cause({'node-1': _fake_node()},
                           [_event('Killing', 'Stopping container')]) is None


def _cluster_info_with(provider_config):
    """A ClusterInfo with one head pod, enough to drive get_command_runners."""
    return provision_common.ClusterInfo(
        instances={
            'pod-head': [
                provision_common.InstanceInfo(instance_id='pod-head',
                                              internal_ip='10.0.0.1',
                                              external_ip=None,
                                              tags={})
            ]
        },
        head_instance_id='pod-head',
        provider_name='kubernetes',
        provider_config=provider_config,
    )


def test_command_runners_target_the_execution_context():
    """`kubectl exec` has to reach the pod that is actually running, so a
    recorded placement -- not the context the cluster was submitted to --
    is what the runners address."""
    runners = instance.get_command_runners(
        _cluster_info_with({
            'context': 'ctx-manager',
            'namespace': 'ns',
            k8s_constants.PROVIDER_EXECUTION_CONTEXT_KEY: 'ctx-worker',
        }))
    assert [r.context for r in runners] == ['ctx-worker']


def test_command_runners_fall_back_to_the_submitting_context():
    """With nothing recorded -- every cluster today -- the runners address
    the context the cluster was provisioned against, exactly as before."""
    runners = instance.get_command_runners(
        _cluster_info_with({
            'context': 'ctx-a',
            'namespace': 'ns',
        }))
    assert [r.context for r in runners] == ['ctx-a']


def _mock_core_api(monkeypatch):
    """Point instance.py's core_api() at one mock, and skip sleeps."""
    api = mock.MagicMock()
    monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                        lambda *a, **kw: api)
    monkeypatch.setattr('time.sleep', lambda *args: None)
    return api


def _not_found():
    return kubernetes.api_exception()(status=404)


@pytest.mark.parametrize(('resource_claims', 'expected'), [
    ([mock.MagicMock()], True),
    ([], False),
    (None, False),
])
def test_pod_has_resource_claims(resource_claims, expected):
    pod = mock.MagicMock()
    pod.spec.resource_claims = resource_claims
    assert instance._pod_has_resource_claims(pod) is expected


def test_pod_has_resource_claims_without_dra_aware_client():
    """Older kubernetes clients do not model spec.resourceClaims at all."""
    pod = mock.MagicMock()
    del pod.spec.resource_claims
    assert instance._pod_has_resource_claims(pod) is False


def test_delete_pod_force_deletes_pod_without_claims(monkeypatch):
    api = _mock_core_api(monkeypatch)

    instance._delete_pod('default', 'ctx', 'pod', graceful=False)

    api.delete_namespaced_pod.assert_called_once()
    assert api.delete_namespaced_pod.call_args.kwargs[
        'grace_period_seconds'] == 0
    # No point waiting for a pod we just removed from the API server.
    api.read_namespaced_pod.assert_not_called()


def test_delete_pod_graceful_waits_for_pod_to_go_away(monkeypatch):
    api = _mock_core_api(monkeypatch)
    # Still there for the first two polls, gone on the third.
    api.read_namespaced_pod.side_effect = [
        mock.MagicMock(), mock.MagicMock(),
        _not_found()
    ]

    instance._delete_pod('default', 'ctx', 'pod', graceful=True)

    # Deleted with the pod's own terminationGracePeriodSeconds, i.e. without
    # overriding the grace period to 0.
    api.delete_namespaced_pod.assert_called_once()
    assert ('grace_period_seconds'
            not in api.delete_namespaced_pod.call_args.kwargs)
    assert api.read_namespaced_pod.call_count == 3


def test_delete_pod_graceful_force_deletes_on_timeout(monkeypatch):
    api = _mock_core_api(monkeypatch)
    monkeypatch.setattr(instance, '_TIMEOUT_FOR_POD_TERMINATION', 0)

    instance._delete_pod('default', 'ctx', 'pod', graceful=True)

    assert api.delete_namespaced_pod.call_count == 2
    first, second = api.delete_namespaced_pod.call_args_list
    assert 'grace_period_seconds' not in first.kwargs
    assert second.kwargs['grace_period_seconds'] == 0


def test_delete_pod_graceful_keeps_polling_through_transient_errors(
        monkeypatch):
    api = _mock_core_api(monkeypatch)
    api.read_namespaced_pod.side_effect = [
        kubernetes.api_exception()(status=500),
        _not_found(),
    ]

    instance._delete_pod('default', 'ctx', 'pod', graceful=True)

    # A 500 must not be mistaken for "gone" nor escalate to a force delete.
    assert api.read_namespaced_pod.call_count == 2
    api.delete_namespaced_pod.assert_called_once()


@pytest.mark.parametrize(('has_resource_claims', 'expected_graceful'), [
    (True, True),
    (False, False),
])
def test_terminate_node_passes_claim_state_to_delete(monkeypatch,
                                                     has_resource_claims,
                                                     expected_graceful):
    monkeypatch.setattr(instance, '_delete_services', lambda *a, **kw: None)
    recorded = {}
    monkeypatch.setattr(
        instance, '_delete_pod',
        lambda *a, **kw: recorded.update(graceful=kw['graceful']))

    instance._terminate_node('default',
                             'ctx',
                             'pod',
                             has_resource_claims=has_resource_claims)

    assert recorded['graceful'] is expected_graceful


def _make_pod_obj(name: str, is_head: bool = False, has_claims: bool = True):
    pod = mock.MagicMock()
    pod.metadata.name = name
    pod.metadata.labels = {'ray-node-type': 'head' if is_head else 'worker'}
    pod.spec.resource_claims = [mock.MagicMock()] if has_claims else []
    return pod


def _setup_terminate_instances_mocks(monkeypatch, pods_dict):
    api = _mock_core_api(monkeypatch)
    monkeypatch.setattr(instance.kubernetes_utils, 'filter_pods',
                        lambda *a, **kw: pods_dict)
    monkeypatch.setattr(instance, 'is_high_availability_cluster_by_kubectl',
                        lambda *a, **kw: False)
    monkeypatch.setattr(instance, '_delete_services', lambda *a, **kw: None)
    monkeypatch.setattr(instance, '_delete_cluster_services',
                        lambda *a, **kw: None)
    monkeypatch.setattr(instance.registry_secret, 'delete',
                        lambda *a, **kw: None)
    return api


def test_terminate_instances_issues_all_graceful_deletes_before_waiting(
        monkeypatch):
    """All pods must receive DELETE before waiting, even when pods > threads.

    Simulates a pod-group finalizer (e.g. Kueue) that keeps every pod alive
    until all pods in the group have been deleted.
    """
    pod_names = [f'cluster-pod-{i}' for i in range(5)]
    pods_dict = {
        name: _make_pod_obj(name, is_head=(i == 0), has_claims=True)
        for i, name in enumerate(pod_names)
    }
    api = _setup_terminate_instances_mocks(monkeypatch, pods_dict)
    monkeypatch.setattr(instance, '_NUM_THREADS', 2)

    deleted = set()
    events = []

    def _delete_namespaced_pod(name, namespace, **kwargs):
        del namespace
        grace = kwargs.get('grace_period_seconds')
        events.append(('delete', name, grace))
        if grace is None:
            deleted.add(name)

    def _list_namespaced_pod(namespace, label_selector, **kwargs):
        del namespace, label_selector, kwargs
        events.append(('list', len(deleted)))
        # Simulate pod-group finalizer: pods only disappear once every pod in
        # the group has been sent a graceful DELETE.
        if deleted == set(pod_names):
            return mock.MagicMock(items=[])
        return mock.MagicMock(items=list(pods_dict.values()))

    api.delete_namespaced_pod.side_effect = _delete_namespaced_pod
    api.list_namespaced_pod.side_effect = _list_namespaced_pod

    instance.terminate_instances('cluster', {
        'context': 'ctx',
        'namespace': 'default',
    })

    # All 5 graceful deletes land before the first wait poll, and none are
    # force-deleted.
    assert sorted(events[:5]) == [('delete', name, None) for name in pod_names]
    assert events[5:] == [('list', 5)]
    api.read_namespaced_pod.assert_not_called()


def test_terminate_instances_force_deletes_only_remaining_pods_on_timeout(
        monkeypatch):
    pods_dict = {
        f'cluster-pod-{i}': _make_pod_obj(f'cluster-pod-{i}',
                                          is_head=(i == 0),
                                          has_claims=True) for i in range(3)
    }
    api = _setup_terminate_instances_mocks(monkeypatch, pods_dict)
    # One poll sees pod-0 gone and pod-1/pod-2 still present; next check times
    # out without waiting on wall-clock time.
    monkeypatch.setattr(
        'time.sleep', lambda *args: monkeypatch.setattr(
            instance, '_TIMEOUT_FOR_POD_TERMINATION', 0))
    api.list_namespaced_pod.return_value = mock.MagicMock(
        items=[pods_dict['cluster-pod-1'], pods_dict['cluster-pod-2']])

    instance.terminate_instances('cluster', {
        'context': 'ctx',
        'namespace': 'default',
    })

    graceful_calls = [
        c.kwargs['name']
        for c in api.delete_namespaced_pod.call_args_list
        if 'grace_period_seconds' not in c.kwargs
    ]
    force_calls = [
        c.kwargs['name']
        for c in api.delete_namespaced_pod.call_args_list
        if c.kwargs.get('grace_period_seconds') == 0
    ]
    assert sorted(graceful_calls) == [
        'cluster-pod-0', 'cluster-pod-1', 'cluster-pod-2'
    ]
    assert sorted(force_calls) == ['cluster-pod-1', 'cluster-pod-2']


def test_terminate_instances_wait_keeps_polling_through_transient_errors(
        monkeypatch):
    pods_dict = {
        'cluster-pod-0': _make_pod_obj('cluster-pod-0',
                                       is_head=True,
                                       has_claims=True),
    }
    api = _setup_terminate_instances_mocks(monkeypatch, pods_dict)
    api.list_namespaced_pod.side_effect = [
        kubernetes.api_exception()(status=500),
        mock.MagicMock(items=[]),
    ]

    instance.terminate_instances('cluster', {
        'context': 'ctx',
        'namespace': 'default',
    })

    assert api.list_namespaced_pod.call_count == 2
    api.delete_namespaced_pod.assert_called_once()
    assert ('grace_period_seconds'
            not in api.delete_namespaced_pod.call_args.kwargs)


def test_terminate_instances_worker_only_ignores_head_during_wait(monkeypatch):
    head = _make_pod_obj('cluster-head', is_head=True, has_claims=True)
    worker = _make_pod_obj('cluster-worker', is_head=False, has_claims=True)
    pods_dict = {'cluster-head': head, 'cluster-worker': worker}
    api = _setup_terminate_instances_mocks(monkeypatch, pods_dict)
    # Head stays alive; worker is gone on first poll.
    api.list_namespaced_pod.return_value = mock.MagicMock(items=[head])

    instance.terminate_instances(
        'cluster',
        {
            'context': 'ctx',
            'namespace': 'default',
        },
        worker_only=True,
    )

    api.delete_namespaced_pod.assert_called_once()
    assert api.delete_namespaced_pod.call_args.kwargs[
        'name'] == 'cluster-worker'
    assert ('grace_period_seconds'
            not in api.delete_namespaced_pod.call_args.kwargs)
    api.list_namespaced_pod.assert_called_once()


def test_terminate_instances_without_claims_skips_wait_poll(monkeypatch):
    pods_dict = {
        'cluster-head': _make_pod_obj('cluster-head',
                                      is_head=True,
                                      has_claims=False),
    }
    api = _setup_terminate_instances_mocks(monkeypatch, pods_dict)

    instance.terminate_instances('cluster', {
        'context': 'ctx',
        'namespace': 'default',
    })

    api.delete_namespaced_pod.assert_called_once()
    assert api.delete_namespaced_pod.call_args.kwargs[
        'grace_period_seconds'] == 0
    api.list_namespaced_pod.assert_not_called()


def test_terminate_instances_partial_failure_cleans_up_deleted_pods(
        monkeypatch):
    """If one pod fails in Phase 1, already-deleted pods still get Phase 2."""
    pods_dict = {
        'cluster-pod-0': _make_pod_obj('cluster-pod-0',
                                       is_head=True,
                                       has_claims=True),
        'cluster-pod-1': _make_pod_obj('cluster-pod-1',
                                       is_head=False,
                                       has_claims=True),
    }
    api = _setup_terminate_instances_mocks(monkeypatch, pods_dict)
    monkeypatch.setattr(
        'time.sleep', lambda *args: monkeypatch.setattr(
            instance, '_TIMEOUT_FOR_POD_TERMINATION', 0))

    def _delete_namespaced_pod(name, namespace, **kwargs):
        del namespace
        if name == 'cluster-pod-1' and 'grace_period_seconds' not in kwargs:
            raise kubernetes.api_exception()(status=500, reason='boom')

    api.delete_namespaced_pod.side_effect = _delete_namespaced_pod
    api.list_namespaced_pod.return_value = mock.MagicMock(
        items=[pods_dict['cluster-pod-0']])

    with pytest.raises(kubernetes.api_exception()):
        instance.terminate_instances('cluster', {
            'context': 'ctx',
            'namespace': 'default',
        })

    # Phase 2 still waited and force-deleted pod-0 (whose graceful delete
    # succeeded), without touching pod-1 (whose graceful delete failed).
    force_calls = [
        c.kwargs['name']
        for c in api.delete_namespaced_pod.call_args_list
        if c.kwargs.get('grace_period_seconds') == 0
    ]
    assert force_calls == ['cluster-pod-0']


@pytest.mark.parametrize('message,expected', [
    ('Cancelling deletion of Pod ns/p', None),
    ('Marking for deletion Pod ns/p', 'pod was evicted by taint manager'),
])
def test_missing_pod_reason_from_cluster_events_taint_eviction(
        monkeypatch, message, expected):
    monkeypatch.setattr(
        instance.global_user_state, 'get_cluster_events', lambda *args, **
        kwargs: [f'[kubernetes pod p] TaintManagerEviction {message}'])
    assert instance._derive_missing_pod_reason_from_cluster_events(
        'c') == expected


def _make_startup_pod(*,
                      phase='Pending',
                      running=False,
                      name='pod-0',
                      cluster_name_on_cloud='cn-on-cloud'):
    """A pod for the park tests."""
    from sky.provision import constants as prov_constants
    pod = mock.MagicMock()
    pod.metadata.name = name
    pod.metadata.deletion_timestamp = None
    pod.metadata.labels = {
        prov_constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud,
    }
    pod.metadata.annotations = {}
    pod.status.phase = phase
    cs = mock.MagicMock()
    cs.ready = running
    cs.state.waiting = (None if running else mock.MagicMock(
        reason='ContainerCreating', message=None))
    cs.state.terminated = None
    cs.state.running = mock.MagicMock() if running else None
    cs.last_state.terminated = None
    pod.status.container_statuses = [cs]
    pod.status.conditions = []
    return pod


_SERVER_ENV_WITHOUT_KUBECONFIG: Dict[str, str] = {}


class TestSlowPodStartupPark:
    """The WAITING park for pods that are scheduled but still starting.

    A pod bound to a node and pulling a large image can take 30+ minutes.
    Blocking in _wait_for_pods_to_run for that whole time holds an executor
    worker, which caps the server's launch throughput at
    (long workers / provisioning time) no matter how much cluster capacity is
    free. Parking releases the worker and lets the scheduler resume the launch
    once the pods are up.
    """

    def _run_wait(self,
                  monkeypatch,
                  *,
                  pending_reasons,
                  clock_step=61.0,
                  healthy_after=None,
                  in_request_context=True,
                  request_kubeconfig=None,
                  server_env=_SERVER_ENV_WITHOUT_KUBECONFIG,
                  core_api=None):
        """Drive _wait_for_pods_to_run with a scripted pending reason per
        iteration (the last entry repeats), on a fake clock that advances by
        `clock_step` at every sleep. If `healthy_after` is set, that iteration
        (0-based) lists an all-Running pod so the loop exits cleanly.
        """
        pending_pod = _make_startup_pod()
        healthy_pod = _make_startup_pod(phase='Running', running=True)
        iteration = {'n': -1}

        if core_api is None:
            core_api = mock.MagicMock()

        def _list_pods(*args, **kwargs):
            iteration['n'] += 1
            if healthy_after is not None and iteration['n'] >= healthy_after:
                return mock.MagicMock(items=[healthy_pod])
            return mock.MagicMock(items=[pending_pod])

        core_api.list_namespaced_pod.side_effect = _list_pods
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)

        def _pending_reason(context, namespace, pod_name, warnings_only=False):
            del context, namespace, pod_name, warnings_only  # unused
            idx = min(max(iteration['n'], 0), len(pending_reasons) - 1)
            reason = pending_reasons[idx]
            return None if reason is None else (reason, '')

        monkeypatch.setattr(instance, '_get_pod_pending_reason',
                            _pending_reason)
        monkeypatch.setattr(instance.clean_env_module, 'get_clean_server_env',
                            lambda: server_env)
        if request_kubeconfig is None:
            monkeypatch.delenv('KUBECONFIG', raising=False)
        else:
            monkeypatch.setenv('KUBECONFIG', request_kubeconfig)
        monkeypatch.setattr(instance.common_utils, 'is_in_request_context',
                            lambda: in_request_context)
        monkeypatch.setattr(instance.common_utils, 'get_current_request_id',
                            lambda: 'req-1')

        clock = {'t': 1000.0}
        monkeypatch.setattr(instance.time, 'time', lambda: clock['t'])

        def _sleep(seconds):
            del seconds  # unused
            clock['t'] += clock_step

        monkeypatch.setattr(instance.time, 'sleep', _sleep)
        monkeypatch.setattr('sky.utils.subprocess_utils.run_in_parallel',
                            lambda fn, items, n: [fn(p) for p in items])
        monkeypatch.setattr('sky.utils.rich_utils.force_update_status',
                            lambda *a, **kw: None)
        monkeypatch.setattr(instance.global_user_state, 'add_cluster_event',
                            mock.MagicMock())

        instance._wait_for_pods_to_run(namespace='ns',
                                       context='ctx',
                                       cluster_name='cn',
                                       new_pods=[pending_pod])

    @pytest.mark.parametrize('reason', [
        'Pulling', 'container creation', 'Provisioning', 'WaitForFirstConsumer'
    ])
    def test_parks_after_grace_window_on_stall_exempt_reason(
            self, monkeypatch, reason):
        """A stall-exempt reason held past the grace window releases the
        worker, with a condition that knows how to resume."""
        with pytest.raises(sky_exceptions.ExecutionPausedError) as exc_info:
            self._run_wait(monkeypatch, pending_reasons=[reason])
        err = exc_info.value
        assert reason in str(err)
        condition = err.continue_condition
        assert isinstance(condition, instance.PodsRunningCondition)
        assert condition.pod_names == ['pod-0']
        assert condition.cluster_name_on_cloud == 'cn-on-cloud'
        # The scheduler shows str(err) when the launch parks; the condition
        # reports only reasons that differ from it.
        assert condition.reason == str(err)

    def test_does_not_park_before_grace_window(self, monkeypatch):
        """A pod that starts quickly must not pay a park/resume round trip."""
        self._run_wait(monkeypatch,
                       pending_reasons=['Pulling'],
                       clock_step=5.0,
                       healthy_after=3)

    def test_grace_window_resets_when_a_pod_stops_being_exempt(
            self, monkeypatch):
        """The window measures an unbroken stretch: a reason that lapses out
        of the exempt set and back restarts it, so no park fires here."""
        self._run_wait(monkeypatch,
                       pending_reasons=[
                           'Pulling', 'FailedCreatePodSandBox', 'Pulling', None
                       ],
                       clock_step=40.0,
                       healthy_after=4)

    def test_non_exempt_reason_never_parks_and_still_hits_stall_deadline(
            self, monkeypatch):
        """Parking on a non-exempt reason would reset the in-memory stall
        clock on every re-run, so those stay in-process and fail instead."""
        with pytest.raises(config_lib.KubernetesError) as exc_info:
            self._run_wait(monkeypatch,
                           pending_reasons=['FailedMount'],
                           clock_step=301.0)
        assert 'FailedMount' in str(exc_info.value)

    def test_does_not_park_without_a_request_context(self, monkeypatch):
        """No scheduler to hand the pause to (a client, or an in-process
        launch): blocking is the only option."""
        self._run_wait(monkeypatch,
                       pending_reasons=['Pulling'],
                       in_request_context=False,
                       healthy_after=5)

    def test_parks_when_the_request_uses_the_servers_kubeconfig(
            self, monkeypatch):
        with pytest.raises(sky_exceptions.ExecutionPausedError):
            self._run_wait(monkeypatch,
                           pending_reasons=['Pulling'],
                           request_kubeconfig='/srv/kubeconfig',
                           server_env={'KUBECONFIG': '/srv/kubeconfig'})

    def test_does_not_park_when_the_request_overrides_kubeconfig(
            self, monkeypatch):
        """A loopback client may run its launch against its own KUBECONFIG; the
        parked wait would poll with the server's and not find the context."""
        self._run_wait(monkeypatch,
                       pending_reasons=['Pulling'],
                       request_kubeconfig='/client/kubeconfig',
                       server_env={'KUBECONFIG': '/srv/kubeconfig'},
                       healthy_after=5)

    def test_does_not_park_without_the_server_env_snapshot(self, monkeypatch):
        self._run_wait(monkeypatch,
                       pending_reasons=['Pulling'],
                       server_env=None,
                       healthy_after=5)

    def test_marks_the_pods_with_the_launch_request_before_parking(
            self, monkeypatch):
        """The re-run tells a pod that failed while parked from a stale one
        by this mark."""
        core_api = mock.MagicMock()
        with pytest.raises(sky_exceptions.ExecutionPausedError):
            self._run_wait(monkeypatch,
                           pending_reasons=['Pulling'],
                           core_api=core_api)
        core_api.patch_namespaced_pod.assert_called_once()
        args, _ = core_api.patch_namespaced_pod.call_args
        assert args[:2] == ('pod-0', 'ns')
        assert args[2] == {
            'metadata': {
                'annotations': {
                    instance._LAUNCH_REQUEST_ID_ANNOTATION: 'req-1'
                }
            }
        }

    def test_does_not_park_when_the_pods_cannot_be_marked(self, monkeypatch):
        """Unmarked, a pod that fails while parked would be replaced by the
        re-run, so the launch keeps waiting in-process; a mark the API server
        refuses is tried once per wait, not on every poll."""
        core_api = mock.MagicMock()
        core_api.patch_namespaced_pod.side_effect = k8s_client.ApiException(
            status=403, reason='Forbidden')
        self._run_wait(monkeypatch,
                       pending_reasons=['Pulling'],
                       core_api=core_api,
                       healthy_after=5)
        core_api.patch_namespaced_pod.assert_called_once()

    def test_parks_on_a_later_poll_after_a_transport_error(self, monkeypatch):
        """One timed-out mark must not hold the worker for the whole pull."""
        core_api = mock.MagicMock()
        core_api.patch_namespaced_pod.side_effect = [
            urllib3.exceptions.ReadTimeoutError(None, '/api', 'timed out'),
            None,
        ]
        with pytest.raises(sky_exceptions.ExecutionPausedError):
            self._run_wait(monkeypatch,
                           pending_reasons=['Pulling'],
                           core_api=core_api,
                           healthy_after=10)
        assert core_api.patch_namespaced_pod.call_count == 2


class TestPodsRunningCondition:
    """What wakes a parked launch back up."""

    def _condition(self,
                   monkeypatch,
                   pods,
                   *,
                   reason='Pulling',
                   pod_names=('pod-0',)):
        core_api = mock.MagicMock()
        core_api.list_namespaced_pod.return_value = mock.MagicMock(items=pods)
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr(
            instance, '_get_pod_pending_reason', lambda *a, **kw: None
            if reason is None else (reason, ''))
        return instance.PodsRunningCondition(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            cluster_name_on_cloud='cn-on-cloud',
            pod_names=list(pod_names))

    def test_stays_parked_while_the_pods_are_still_starting(self, monkeypatch):
        condition = self._condition(monkeypatch, [_make_startup_pod()])
        assert condition._should_resume() == (
            False,
            'Pods are scheduled and starting (1 pod(s) pending due to Pulling).'
        )

    def test_resumes_once_every_pod_is_running(self, monkeypatch):
        condition = self._condition(
            monkeypatch, [_make_startup_pod(phase='Running', running=True)])
        assert condition._should_resume()[0] is True

    def test_stays_parked_while_any_pod_is_still_starting(self, monkeypatch):
        condition = self._condition(monkeypatch, [
            _make_startup_pod(name='pod-0', phase='Running', running=True),
            _make_startup_pod(name='pod-1'),
        ],
                                    pod_names=('pod-0', 'pod-1'))
        assert condition._should_resume()[0] is False

    def test_resumes_when_a_pod_is_missing(self, monkeypatch):
        """Evicted, deleted, or never observed: only the re-run can say."""
        condition = self._condition(monkeypatch, [])
        assert condition._should_resume()[0] is True

    def test_resumes_when_a_pod_has_failed(self, monkeypatch):
        failed = _make_startup_pod(phase='Failed')
        condition = self._condition(monkeypatch, [failed])
        monkeypatch.setattr(instance, '_get_pod_termination_reason',
                            lambda pod, cluster_name: 'OOMKilled')
        monkeypatch.setattr(instance, '_condensed_pod_reason',
                            lambda pod: 'OOMKilled')
        assert condition._should_resume()[0] is True

    def test_resumes_when_the_reason_stops_being_stall_exempt(
            self, monkeypatch):
        """The same-reason stall deadline cannot run while parked, so the pod
        has to go back in-process for it to apply."""
        condition = self._condition(monkeypatch, [_make_startup_pod()],
                                    reason='FailedMount')
        assert condition._should_resume()[0] is True

    def test_drops_a_request_cancelled_while_parked(self, monkeypatch):
        condition = self._condition(monkeypatch, [_make_startup_pod()])
        assert condition.wait(is_cancelled=lambda: True,
                              fallback_wait_seconds=1) is False

    def test_wait_returns_once_the_pods_are_up(self, monkeypatch):
        condition = self._condition(
            monkeypatch, [_make_startup_pod(phase='Running', running=True)])
        assert condition.wait(is_cancelled=lambda: False,
                              fallback_wait_seconds=1) is True

    def test_the_scheduler_prefers_the_async_driver(self, monkeypatch):
        """The scheduler only takes the coroutine path for a condition whose
        `wait_async` is a real coroutine function; a plain callable by that
        name falls back to the thread path and holds a monitor thread."""
        condition = self._condition(monkeypatch, [_make_startup_pod()])
        assert inspect.iscoroutinefunction(condition.wait_async)

    def test_wait_async_returns_once_the_pods_are_up(self, monkeypatch):
        condition = self._condition(
            monkeypatch, [_make_startup_pod(phase='Running', running=True)])

        async def _not_cancelled():
            return False

        assert asyncio.run(
            condition.wait_async(is_cancelled=_not_cancelled,
                                 fallback_wait_seconds=1)) is True

    def test_wait_async_drops_a_cancelled_request(self, monkeypatch):
        condition = self._condition(monkeypatch, [_make_startup_pod()])

        async def _cancelled():
            return True

        assert asyncio.run(
            condition.wait_async(is_cancelled=_cancelled,
                                 fallback_wait_seconds=1)) is False

    def test_wait_async_polls_off_the_event_loop(self, monkeypatch):
        """Every poll is a blocking Kubernetes read, so it must run in the
        loop's thread pool -- awaiting it on the shared waiter loop would
        stall every other parked request."""
        condition = self._condition(
            monkeypatch, [_make_startup_pod(phase='Running', running=True)])
        threads = []

        real_poll = condition._poll_once

        def _record(transport_error_since):
            threads.append(threading.current_thread())
            return real_poll(transport_error_since)

        monkeypatch.setattr(condition, '_poll_once', _record)

        async def _not_cancelled():
            return False

        async def _drive():
            loop_thread = threading.current_thread()
            result = await condition.wait_async(is_cancelled=_not_cancelled,
                                                fallback_wait_seconds=1)
            return result, loop_thread

        result, loop_thread = asyncio.run(_drive())
        assert result is True
        assert threads, 'the poll never ran'
        assert all(t is not loop_thread for t in threads), (
            'the blocking Kubernetes poll ran on the event loop')

    def test_both_drivers_share_one_poll_policy(self, monkeypatch):
        """The transport-error budget lives in `_poll_once`, so the thread and
        coroutine drivers cannot disagree about when a blip ends the park."""
        condition = self._condition(monkeypatch, [_make_startup_pod()])
        err = urllib3.exceptions.ReadTimeoutError(None, '/api', 'timed out')

        def _always_failing():
            raise err

        monkeypatch.setattr(condition, '_should_resume', _always_failing)
        # First failure only starts the budget; it does not resume.
        resume, _, since = condition._poll_once(None)
        assert resume is False and since is not None
        # Still inside the budget.
        resume, _, _ = condition._poll_once(time.time())
        assert resume is False
        # Past it, the launch is handed back.
        stale = time.time(
        ) - instance._POD_POLL_TRANSPORT_ERROR_GRACE_SECONDS - 1
        resume, _, _ = condition._poll_once(stale)
        assert resume is True

    def test_a_transport_blip_does_not_end_the_park(self, monkeypatch):
        """Re-running the launch on every API hiccup would defeat the park; a
        sustained outage still has to surface, via the re-run."""
        condition = self._condition(monkeypatch, [_make_startup_pod()])
        calls = {'n': 0}
        err = urllib3.exceptions.ReadTimeoutError(None, '/api', 'timed out')

        def _flaky():
            calls['n'] += 1
            if calls['n'] <= 3:
                raise err
            return True, None

        monkeypatch.setattr(condition, '_should_resume', _flaky)
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)
        assert condition.wait(is_cancelled=lambda: False,
                              fallback_wait_seconds=1) is True
        assert calls['n'] == 4

    def test_a_sustained_outage_hands_the_launch_back(self, monkeypatch):
        condition = self._condition(monkeypatch, [_make_startup_pod()])
        err = urllib3.exceptions.ReadTimeoutError(None, '/api', 'timed out')

        def _always_failing():
            raise err

        monkeypatch.setattr(condition, '_should_resume', _always_failing)
        clock = {'t': 0.0}
        monkeypatch.setattr(instance.time, 'time', lambda: clock['t'])
        monkeypatch.setattr(
            instance.time, 'sleep',
            lambda seconds: clock.__setitem__('t', clock['t'] + seconds))
        assert condition.wait(is_cancelled=lambda: False,
                              fallback_wait_seconds=1) is True
        assert clock['t'] >= instance._POD_POLL_TRANSPORT_ERROR_GRACE_SECONDS

    def _scripted_condition(self, monkeypatch, reasons):
        """A condition parked with reasons[0] whose pod reports `reasons` on
        successive polls and is running after the last one."""
        polls = {'n': 0}
        pending = _make_startup_pod()
        running = _make_startup_pod(phase='Running', running=True)
        core_api = mock.MagicMock()

        def _list_pods(*args, **kwargs):
            del args, kwargs  # unused
            polls['n'] += 1
            pod = pending if polls['n'] <= len(reasons) else running
            return mock.MagicMock(items=[pod])

        core_api.list_namespaced_pod.side_effect = _list_pods
        monkeypatch.setattr('sky.adaptors.kubernetes.core_api',
                            lambda *a, **kw: core_api)
        monkeypatch.setattr(instance, '_get_pod_pending_reason',
                            lambda *a, **kw: (reasons[polls['n'] - 1], ''))
        monkeypatch.setattr(instance.time, 'sleep', lambda *a, **kw: None)
        return instance.PodsRunningCondition(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            cluster_name_on_cloud='cn-on-cloud',
            pod_names=['pod-0'],
            poll_interval_seconds=0,
            reason=instance._parked_launch_reason({reasons[0]: 1}))

    _CREATING = ('Pods are scheduled and starting '
                 '(1 pod(s) pending due to container creation).')

    def test_reports_each_new_reason_while_parked(self, monkeypatch):
        """Pods move between stall-exempt reasons without resuming, so the
        parked request's status message has to follow them instead of
        keeping the reason it parked with."""
        condition = self._scripted_condition(
            monkeypatch,
            ['Pulling', 'Pulling', 'container creation', 'container creation'])
        reported = []
        assert condition.wait(is_cancelled=lambda: False,
                              fallback_wait_seconds=1,
                              update_status_msg=reported.append) is True
        assert reported == [self._CREATING]

    def test_wait_async_reports_each_new_reason_while_parked(self, monkeypatch):
        condition = self._scripted_condition(
            monkeypatch,
            ['Pulling', 'Pulling', 'container creation', 'container creation'])
        reported = []

        async def _not_cancelled():
            return False

        async def _update(reason):
            reported.append(reason)

        assert asyncio.run(
            condition.wait_async(is_cancelled=_not_cancelled,
                                 fallback_wait_seconds=1,
                                 update_status_msg=_update)) is True
        assert reported == [self._CREATING]

    def test_a_failed_status_update_does_not_end_the_park(self, monkeypatch):
        """The message is best effort; a failed write is retried on the next
        poll rather than resuming the launch."""
        condition = self._scripted_condition(
            monkeypatch,
            ['Pulling', 'container creation', 'container creation'])
        attempts = []

        def _update(reason):
            attempts.append(reason)
            if len(attempts) == 1:
                raise RuntimeError('request DB unavailable')

        assert condition.wait(is_cancelled=lambda: False,
                              fallback_wait_seconds=1,
                              update_status_msg=_update) is True
        assert attempts == [self._CREATING, self._CREATING]

    def test_the_scheduler_passes_the_status_callback(self):
        """The scheduler passes update_status_msg only to a wait whose
        signature accepts it."""
        from sky.server.requests import executor
        condition = instance.PodsRunningCondition(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            cluster_name_on_cloud='cn-on-cloud',
            pod_names=['pod-0'])
        callback = mock.MagicMock()
        for wait_fn in (condition.wait, condition.wait_async):
            kwargs = executor._condition_wait_kwargs(wait_fn,
                                                     is_cancelled=lambda: False,
                                                     fallback_wait_seconds=1,
                                                     update_status_msg=callback)
            assert kwargs['update_status_msg'] is callback

    def test_survives_a_pickle_round_trip(self):
        """The condition crosses the worker/scheduler process boundary on the
        pausing exception."""
        condition = instance.PodsRunningCondition(
            context='ctx',
            namespace='ns',
            cluster_name='cn',
            cluster_name_on_cloud='cn-on-cloud',
            pod_names=['pod-0', 'pod-1'])
        restored = pickle.loads(pickle.dumps(condition))
        assert restored.pod_names == ['pod-0', 'pod-1']
        assert restored.namespace == 'ns'

    def test_an_older_pickle_gets_defaults_for_newer_attributes(self):
        """A rolling restart can leave a request parked by one version to be
        resumed by the next."""
        condition = instance.PodsRunningCondition.__new__(
            instance.PodsRunningCondition)
        condition.__setstate__({
            'context': 'ctx',
            'namespace': 'ns',
            'cluster_name': 'cn',
            'cluster_name_on_cloud': 'cn-on-cloud',
            'pod_names': ['pod-0'],
        })
        assert (condition.poll_interval_seconds ==
                instance._POD_RUN_PARK_POLL_INTERVAL_SECONDS)
        assert condition.reason is None
