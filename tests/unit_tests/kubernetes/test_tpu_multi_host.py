"""Tests for multi-host GKE TPU slices on Kubernetes."""
import pickle
from types import SimpleNamespace
from unittest import mock

import pytest

from sky import clouds
from sky import resources as resources_lib
from sky.backends import cloud_vm_ray_backend
from sky.backends import task_codegen
from sky.provision import common as provision_common
from sky.provision.kubernetes import instance as k8s_instance
from sky.provision.kubernetes import utils as kubernetes_utils

pytestmark = pytest.mark.usefixtures('kube_reads_via_client')

_FMT = kubernetes_utils.GKELabelFormatter


@pytest.mark.parametrize(
    'accelerator,count,multi_host,expected',
    [
        # Sizes with a single-host VM stay single-host by default.
        ('tpu-v6e-1', 1, None, None),
        ('tpu-v6e-4', 1, None, None),
        ('tpu-v6e-8', 1, None, None),
        ('tpu-v6e-slice', 8, None, None),
        # accelerator_args.multi_host picks the two-VM 2x4 slice for 8 chips.
        ('tpu-v6e-8', 1, True, ('2x4', 2)),
        ('tpu-v6e-slice', 8, True, ('2x4', 2)),
        # No multi-host slice of 4 chips exists.
        ('tpu-v6e-4', 1, True, None),
        # 16 chips and up exist only as multi-host slices.
        ('tpu-v6e-16', 1, None, ('4x4', 4)),
        ('tpu-v6e-slice', 32, None, ('4x8', 8)),
        ('tpu-v6e-64', 1, None, ('8x8', 16)),
        ('tpu-v6e-128', 1, None, ('8x16', 32)),
        ('tpu-v6e-256', 1, None, ('16x16', 64)),
        ('tpu-v6e-512', 1, None, None),
        ('H100', 8, True, None),
        (None, None, True, None),
    ])
def test_get_tpu_multi_host_shape(accelerator, count, multi_host, expected):
    shape = kubernetes_utils.get_tpu_multi_host_shape(accelerator, count,
                                                      multi_host)
    if expected is None:
        assert shape is None
    else:
        assert shape is not None
        assert shape.accelerator == 'tpu-v6e-slice'
        assert shape.chips_per_vm == 4
        assert (shape.topology, shape.vms_per_slice) == expected


def _validate(**kwargs):
    r = resources_lib.Resources(**kwargs)
    r.validate()
    return r


_MULTI_HOST = {'multi_host': True}


@pytest.mark.parametrize('kwargs', [
    dict(accelerators='tpu-v6e-8'),
    dict(accelerators='tpu-v6e-8:1'),
    dict(accelerators='tpu-v6e-slice:8'),
    dict(accelerators='tpu-v6e-8', infra='k8s'),
])
def test_multi_host_accepted(kwargs):
    r = _validate(accelerator_args=dict(_MULTI_HOST), **kwargs)
    # A GCP TPU name resolves to Kubernetes, the only cloud with the flag,
    # and gets no GCP runtime_version.
    assert isinstance(r.cloud, clouds.Kubernetes)
    assert r.accelerator_args == _MULTI_HOST
    assert kubernetes_utils.tpu_vms_per_slice(r) == 2


@pytest.mark.parametrize('kwargs', [
    dict(accelerators='tpu-v6e-8', accelerator_args={'multi_host': False}),
    dict(accelerators='tpu-v6e-8:2', accelerator_args=_MULTI_HOST),
    dict(accelerators='tpu-v6e-4', accelerator_args=_MULTI_HOST),
    dict(accelerators='tpu-v6e-16', accelerator_args=_MULTI_HOST),
    dict(accelerators='H100:8', accelerator_args=_MULTI_HOST),
    dict(accelerator_args=_MULTI_HOST),
    dict(accelerators='tpu-v6e-8', accelerator_args=_MULTI_HOST, infra='gcp'),
])
def test_multi_host_rejected(kwargs):
    kwargs['accelerator_args'] = dict(kwargs['accelerator_args'])
    with pytest.raises(ValueError, match='accelerator_args.multi_host'):
        _validate(**kwargs)


def test_multi_host_round_trip():
    r = resources_lib.Resources(accelerators='tpu-v6e-8',
                                accelerator_args=dict(_MULTI_HOST))
    config = r.to_yaml_config()
    assert config['accelerator_args'] == _MULTI_HOST
    parsed = list(resources_lib.Resources.from_yaml_config(config))[0]
    assert parsed.accelerator_args == _MULTI_HOST
    assert isinstance(parsed.cloud, clouds.Kubernetes)
    assert r.copy().accelerator_args == _MULTI_HOST
    assert pickle.loads(pickle.dumps(r)).accelerator_args == _MULTI_HOST


def test_multi_host_and_single_host_clusters_do_not_match():
    multi = resources_lib.Resources(infra='k8s/ctx',
                                    accelerators='tpu-v6e-8',
                                    accelerator_args=dict(_MULTI_HOST))
    single = resources_lib.Resources(infra='k8s/ctx', accelerators='tpu-v6e-8')
    assert not single.less_demanding_than(multi)
    assert not multi.less_demanding_than(single)
    assert multi.less_demanding_than(multi.copy())


def test_cpu_only_request_fits_multi_host_cluster():
    multi = resources_lib.Resources(infra='k8s/ctx',
                                    accelerators='tpu-v6e-8',
                                    accelerator_args=dict(_MULTI_HOST))
    cpu_only = resources_lib.Resources(infra='k8s/ctx')
    assert cpu_only.less_demanding_than(multi)


def _multi_host_handle(launched_nodes):
    handle = mock.MagicMock()
    handle.launched_nodes = launched_nodes
    handle.launched_resources = resources_lib.Resources(
        infra='k8s/ctx',
        accelerators='tpu-v6e-8',
        accelerator_args={'multi_host': True})
    return handle


@pytest.mark.parametrize('slices', [2, 3])
def test_resize_multi_host_counts_pods_per_slice(slices):
    # Two 2-VM slices are four cluster nodes. Resizing to two or three slices
    # is not a scale-down, so no worker is terminated.
    backend = cloud_vm_ray_backend.CloudVmRayBackend()
    backend.run_on_head = mock.MagicMock()
    handle = _multi_host_handle(4)
    physical_nodes = slices * kubernetes_utils.tpu_vms_per_slice(
        handle.launched_resources)
    with mock.patch.object(cloud_vm_ray_backend.provision_lib,
                           'terminate_instances') as terminate:
        backend._handle_resize_pre_provision(handle, physical_nodes, 'c')
    backend.run_on_head.assert_not_called()
    terminate.assert_not_called()


@pytest.mark.parametrize(
    'kwargs,expected',
    [
        (dict(accelerators='tpu-v6e-16', infra='k8s'), 4),
        (dict(accelerators='tpu-v6e-8', infra='k8s'), 1),
        (dict(accelerators='tpu-v6e-16'), 1),  # GCP TPU VM slice: one node.
        (dict(accelerators='H100:8', infra='k8s'), 1),
        (dict(infra='k8s'), 1),
    ])
def test_tpu_vms_per_slice(kwargs, expected):
    assert kubernetes_utils.tpu_vms_per_slice(
        resources_lib.Resources(**kwargs)) == expected


@pytest.mark.parametrize('kwargs,launched_nodes,expected', [
    (dict(accelerators='tpu-v6e-16', infra='k8s'), 8, 2),
    (dict(accelerators='tpu-v6e-8',
          infra='k8s',
          accelerator_args={'multi_host': True}), 2, 1),
    (dict(accelerators='tpu-v6e-8', infra='k8s'), 2, 2),
    (dict(accelerators='H100:8', infra='k8s'), 3, 3),
])
def test_num_task_nodes(kwargs, launched_nodes, expected):
    r = resources_lib.Resources(**kwargs)
    assert kubernetes_utils.num_task_nodes(launched_nodes, r) == expected
    assert kubernetes_utils.num_task_nodes(launched_nodes,
                                           None) == (launched_nodes)
    handle = cloud_vm_ray_backend.CloudVmRayResourceHandle.__new__(
        cloud_vm_ray_backend.CloudVmRayResourceHandle)
    handle.launched_nodes = launched_nodes
    handle.launched_resources = r
    assert handle.launched_task_nodes == expected


def test_cost_report_counts_slices():
    from sky.utils.cli_utils import status_utils
    resources = resources_lib.Resources(infra='k8s/ctx',
                                        accelerators='tpu-v6e-8',
                                        accelerator_args={'multi_host': True})
    record = {'num_nodes': 4, 'resources': resources}
    assert status_utils._get_resources_for_cost_report(record).startswith('2x ')


def test_start_provisions_task_nodes_not_pods():
    """sky start rebuilds a task from the handle. Its num_nodes counts
    slices, so the fit check and provisioning do not multiply by the VMs per
    slice twice."""
    from sky import core
    from sky.utils import status_lib
    handle = cloud_vm_ray_backend.CloudVmRayResourceHandle.__new__(
        cloud_vm_ray_backend.CloudVmRayResourceHandle)
    handle.launched_nodes = 4
    handle.launched_resources = resources_lib.Resources(
        infra='k8s/ctx',
        accelerators='tpu-v6e-8',
        accelerator_args={'multi_host': True})
    backend = mock.MagicMock(spec=cloud_vm_ray_backend.CloudVmRayBackend)
    backend.provision.side_effect = RuntimeError('reached provision')
    with mock.patch.object(core.backend_utils,
                           'refresh_cluster_status_handle',
                           return_value=(status_lib.ClusterStatus.INIT,
                                         handle)), \
            mock.patch.object(core.backend_utils,
                              'get_backend_from_handle',
                              return_value=backend), \
            mock.patch.object(core.global_user_state,
                              'get_cluster_from_name',
                              return_value=None), \
            pytest.raises(RuntimeError, match='reached provision'):
        core._start('my-tpu-cluster')  # pylint: disable=protected-access
    dummy_task = backend.provision.call_args.args[0]
    assert dummy_task.num_nodes == 2


def test_pod_fields_multi_host_slice():
    fields = kubernetes_utils.get_pod_fields(
        acc_label_key=_FMT.TPU_LABEL_KEY,
        acc_label_values=['tpu-v6e-slice'],
        avoid_label_keys=None,
        topology_label_key=_FMT.TPU_TOPOLOGY_LABEL_KEY,
        topology_label_value='2x4',
        spot_label_key=None,
        spot_label_value=None,
        enable_flex_start=False,
        tpu_chips_per_vm=4)
    spec = fields['spec']
    assert spec['nodeSelector'] == {
        _FMT.TPU_TOPOLOGY_LABEL_KEY: '2x4',
        _FMT.ACCELERATOR_COUNT_LABEL_KEY: '4',
    }
    # Slice placement is per pod (see _add_tpu_slice_placement).
    assert 'podAffinity' not in spec['affinity']
    # Node affinity for the accelerator type is still there.
    assert 'nodeAffinity' in spec['affinity']


def _node(labels, ready=True):
    node = mock.MagicMock()
    node.metadata.labels = labels
    node.is_ready.return_value = ready
    node.status.capacity = {'cpu': '180', 'memory': '700Gi'}
    node.status.allocatable = node.status.capacity
    return node


def _tpu_labels(topology, chips):
    return {
        _FMT.TPU_LABEL_KEY: 'tpu-v6e-slice',
        _FMT.TPU_TOPOLOGY_LABEL_KEY: topology,
        _FMT.ACCELERATOR_COUNT_LABEL_KEY: str(chips),
    }


def test_check_instance_fits_multi_host():
    shape = kubernetes_utils.get_tpu_multi_host_shape('tpu-v6e-8', 1, True)
    single_8 = _node(_tpu_labels('2x4', 8))
    multi_vm = _node(_tpu_labels('2x4', 4))
    # An 8-chip single-host VM is not a VM of a multi-host 2x4 slice.
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=[single_8]):
        fits, reason = kubernetes_utils.check_instance_fits(
            'ctx', '16CPU--64GB--tpu-v6e-8:1', tpu_multi_host_shape=shape)
    assert not fits and 'multi-host' in reason
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=[single_8, multi_vm]):
        fits, reason = kubernetes_utils.check_instance_fits(
            'ctx', '16CPU--64GB--tpu-v6e-8:1', tpu_multi_host_shape=shape)
    assert fits, reason


def test_check_instance_fits_multi_host_not_ready_ignored():
    shape = kubernetes_utils.get_tpu_multi_host_shape('tpu-v6e-8', 1, True)
    not_ready_vm = _node(_tpu_labels('2x4', 4), ready=False)
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=[not_ready_vm]):
        fits, reason = kubernetes_utils.check_instance_fits(
            'ctx', '16CPU--64GB--tpu-v6e-8:1', tpu_multi_host_shape=shape)
    assert not fits and reason is not None
    assert 'No ready nodes of a multi-host' in reason


def test_check_instance_fits_multi_host_insufficient_cpu_mem():
    shape = kubernetes_utils.get_tpu_multi_host_shape('tpu-v6e-8', 1, True)
    multi_vm = _node(_tpu_labels('2x4', 4))
    # Unrelated node has plenty of CPU, but is not part of the requested slice.
    large_single_vm = _node(_tpu_labels('2x4', 8))
    large_single_vm.status.capacity = {'cpu': '512', 'memory': '2048Gi'}
    with mock.patch.object(kubernetes_utils,
                           'get_kubernetes_nodes',
                           return_value=[multi_vm, large_single_vm]):
        fits, reason = kubernetes_utils.check_instance_fits(
            'ctx', '256CPU--64GB--tpu-v6e-8:1', tpu_multi_host_shape=shape)
    assert not fits and reason is not None
    assert '2x4' in reason and 'CPU' in reason


def _node_pool(topology, machine_type, multi_host=True):
    return {
        'name': 'pool',
        'config': {
            'machineType': machine_type,
            'resourceLabels': {
                'goog-gke-tpu-node-pool-type': 'multi-host'
                                               if multi_host else 'single-host',
                'goog-gke-accelerator-type': 'tpu-v6e-slice',
            },
        },
        'placementPolicy': {
            'tpuTopology': topology
        } if topology else {},
    }


def test_gke_autoscaler_node_pool_is_tpu_slice():
    gke = kubernetes_utils.GKEAutoscaler
    shape_8 = kubernetes_utils.get_tpu_multi_host_shape('tpu-v6e-8', 1, True)
    shape_16 = kubernetes_utils.get_tpu_multi_host_shape('tpu-v6e-16', 1, None)
    pool_2x4 = _node_pool('2x4', 'ct6e-standard-4t')
    assert gke._node_pool_is_tpu_slice(pool_2x4, shape_8)
    assert not gke._node_pool_is_tpu_slice(pool_2x4, shape_16)
    assert gke._node_pool_is_tpu_slice(_node_pool('4x4', 'ct6e-standard-4t'),
                                       shape_16)
    # A single-host 8-chip pool is not a 2x4 multi-host slice.
    assert not gke._node_pool_is_tpu_slice(
        _node_pool(None, 'ct6e-standard-8t', multi_host=False), shape_8)
    # The instance-type check routes multi-host requests to that check.
    assert gke._check_instance_fits_gke_autoscaler_node_pool(
        '16CPU--64GB--tpu-v6e-8:1', pool_2x4, shape_8)
    assert not gke._check_instance_fits_gke_autoscaler_node_pool(
        '16CPU--64GB--tpu-v6e-8:1', pool_2x4)


def _pod(name, node_name, ip, topology='2x4', chips='4'):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels={'skypilot-cluster': 'c'}),
        spec=SimpleNamespace(node_name=node_name,
                             node_selector={
                                 _FMT.TPU_TOPOLOGY_LABEL_KEY: topology,
                                 _FMT.ACCELERATOR_COUNT_LABEL_KEY: chips,
                             }),
        status=SimpleNamespace(pod_ip=ip))


def test_tag_tpu_multi_host_workers_groups_by_node_pool():
    """Pods are grouped into slices by the node pool they run on, not by
    their index: the scheduler picks which pool each pod lands on."""
    pods = {
        'c-head': _pod('c-head', 'gke-tpu-b-2', '10.0.0.4'),
        'c-worker1': _pod('c-worker1', 'gke-tpu-a-1', '10.0.0.1'),
        'c-worker2': _pod('c-worker2', 'gke-tpu-b-1', '10.0.0.3'),
        'c-worker3': _pod('c-worker3', 'gke-tpu-a-2', '10.0.0.2'),
    }
    node_pools = {
        'gke-tpu-a-1': 'pool-a',
        'gke-tpu-a-2': 'pool-a',
        'gke-tpu-b-1': 'pool-b',
        'gke-tpu-b-2': 'pool-b',
    }
    infos = {
        name: [mock.MagicMock(tags=dict(p.metadata.labels))]
        for name, p in pods.items()
    }
    core_api = mock.MagicMock()
    core_api.list_node.return_value = SimpleNamespace(items=[
        SimpleNamespace(metadata=SimpleNamespace(
            name=name, labels={'cloud.google.com/gke-nodepool': pool}))
        for name, pool in node_pools.items()
    ])
    with mock.patch.object(k8s_instance.kubernetes,
                           'core_api',
                           return_value=core_api):
        k8s_instance._tag_tpu_multi_host_workers('c', 'ctx', pods, infos)
    # One list call for all pods, not one read per pod.
    core_api.list_node.assert_called_once()
    assert core_api.list_node.call_args.kwargs['label_selector'] == (
        f'{_FMT.TPU_TOPOLOGY_LABEL_KEY} in (2x4)')
    core_api.read_node.assert_not_called()

    def env(name):
        return kubernetes_utils.tpu_worker_env_vars(infos[name][0].tags)

    assert env('c-worker1') == {
        'TPU_WORKER_ID': '0',
        'TPU_WORKER_HOSTNAMES': '10.0.0.1,10.0.0.2',
        'TPU_PROCESS_ADDRESSES': '10.0.0.1:8471,10.0.0.2:8471',
        'TPU_NAME': 'c-pool-a',
    }
    assert env('c-worker3')['TPU_WORKER_ID'] == '1'
    assert env('c-worker2') == {
        'TPU_WORKER_ID': '0',
        'TPU_WORKER_HOSTNAMES': '10.0.0.3,10.0.0.4',
        'TPU_PROCESS_ADDRESSES': '10.0.0.3:8471,10.0.0.4:8471',
        'TPU_NAME': 'c-pool-b',
    }
    assert env('c-head')['TPU_WORKER_ID'] == '1'
    # The pod's own labels are left untouched.
    assert kubernetes_utils.TPU_WORKER_ID_TAG not in pods[
        'c-head'].metadata.labels


def test_tag_tpu_multi_host_workers_skips_single_host_pods():
    pods = {'c-head': _pod('c-head', 'n1', '10.0.0.1', '2x4', '8')}
    infos = {'c-head': [mock.MagicMock(tags={})]}
    with mock.patch.object(k8s_instance.kubernetes, 'core_api') as core_api:
        k8s_instance._tag_tpu_multi_host_workers('c', 'ctx', pods, infos)
    core_api.assert_not_called()
    assert kubernetes_utils.tpu_worker_env_vars(infos['c-head'][0].tags) == {}


def test_ray_codegen_adds_per_ip_env_vars():
    codegen = task_codegen.RayCodeGen()
    codegen.add_prologue(job_id=1)
    codegen.add_setup(2, {'CPU': 1},
                      stable_cluster_internal_ips=['10.0.0.1', '10.0.0.2'],
                      env_vars={},
                      log_dir='/tmp/log')
    codegen.set_per_ip_env_vars({'10.0.0.2': {'TPU_WORKER_ID': '1'}})
    codegen.add_task(2,
                     bash_script='echo hi',
                     task_name='t',
                     resources_dict={'CPU': 1},
                     log_dir='/tmp/log')
    codegen.add_epilogue()
    code = codegen.build()
    assert ("sky_env_vars_dict.update({'10.0.0.2': {'TPU_WORKER_ID': '1'}}"
            ".get(ip, {}))") in code


def _create_slice_pods(monkeypatch,
                       count,
                       node_selector,
                       labels=None,
                       provider_config=None):
    """Runs _create_pods for a new cluster and returns the created specs."""
    created = []
    monkeypatch.setattr(kubernetes_utils, 'get_namespace_from_config',
                        lambda *a, **k: 'ns')
    monkeypatch.setattr(kubernetes_utils, 'get_context_from_config',
                        lambda *a, **k: 'ctx')
    monkeypatch.setattr(kubernetes_utils, 'filter_pods', lambda *a, **k: {})
    monkeypatch.setattr(kubernetes_utils, 'check_nvidia_runtime_class',
                        lambda *a, **k: False)
    monkeypatch.setattr(k8s_instance, '_wait_for_pods_to_schedule',
                        lambda *a, **k: None)
    monkeypatch.setattr(k8s_instance, '_wait_for_pods_to_run',
                        lambda *a, **k: None)
    monkeypatch.setattr(k8s_instance, '_check_tpu_slices_in_one_node_pool',
                        lambda *a, **k: None)
    monkeypatch.setattr(k8s_instance, 'is_high_availability_cluster_by_kubectl',
                        lambda *a, **k: False)
    monkeypatch.setattr(k8s_instance.subprocess_utils, 'run_in_parallel',
                        lambda fn, items, *a, **k: [fn(i) for i in items])

    def fake_create(namespace, pod_spec, context):
        del namespace, context
        created.append(pod_spec)
        pod = mock.MagicMock()
        pod.metadata.name = pod_spec['metadata']['name']
        pod.metadata.labels = pod_spec['metadata']['labels']
        return pod

    monkeypatch.setattr(k8s_instance, '_create_namespaced_pod_with_retries',
                        fake_create)
    config = provision_common.ProvisionConfig(
        provider_config={
            'timeout': 10,
            **(provider_config or {})
        },
        authentication_config={},
        docker_config={},
        node_config={
            'metadata': {
                'labels': dict(labels or {})
            },
            'spec': {
                'containers': [{}],
                'nodeSelector': dict(node_selector),
            },
        },
        count=count,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )
    k8s_instance._create_pods('us', 'c', 'c', config)
    return {spec['metadata']['name']: spec for spec in created}


_SLICE_2X4 = {
    _FMT.TPU_TOPOLOGY_LABEL_KEY: '2x4',
    _FMT.ACCELERATOR_COUNT_LABEL_KEY: '4',
}


def _required(spec, kind):
    return spec['spec'].get('affinity', {}).get(kind, {}).get(
        'requiredDuringSchedulingIgnoredDuringExecution', [])


def test_create_pods_places_each_slice_in_its_own_node_pool(monkeypatch):
    """Without a queue, two 2x4 slices: each pod is labelled with its slice,
    must share a node pool with its slice and keep other slices out."""
    specs = _create_slice_pods(monkeypatch, 4, _SLICE_2X4)
    slices = {
        name: spec['metadata']['labels'][kubernetes_utils.TPU_SLICE_LABEL]
        for name, spec in specs.items()
    }
    assert slices == {
        'c-head': 'c-0',
        'c-worker1': 'c-0',
        'c-worker2': 'c-1',
        'c-worker3': 'c-1',
    }
    for name, spec in specs.items():
        slice_name = slices[name]
        assert _required(spec, 'podAffinity') == [{
            'labelSelector': {
                'matchLabels': {
                    kubernetes_utils.TPU_SLICE_LABEL: slice_name
                }
            },
            'topologyKey': 'cloud.google.com/gke-nodepool',
        }]
        assert _required(spec, 'podAntiAffinity') == [{
            # Other slices in any namespace, not only this pod's.
            'namespaceSelector': {},
            'labelSelector': {
                'matchExpressions': [{
                    'key': kubernetes_utils.TPU_SLICE_LABEL,
                    'operator': 'Exists',
                }, {
                    'key': kubernetes_utils.TPU_SLICE_LABEL,
                    'operator': 'NotIn',
                    'values': [slice_name],
                }]
            },
            'topologyKey': 'cloud.google.com/gke-nodepool',
        }]
        # The existing preferred spread across hosts is kept.
        assert spec['spec']['affinity']['podAntiAffinity'][
            'preferredDuringSchedulingIgnoredDuringExecution']


@pytest.mark.parametrize('labels,provider_config', [
    ({
        'kueue.x-k8s.io/queue-name': 'default-queue'
    }, None),
    (None, {
        'kai_queue': 'team-a'
    }),
])
def test_create_pods_with_a_queue_labels_slices_only(monkeypatch, labels,
                                                     provider_config):
    """A queue places whole slices and groups the pods in its own order, so
    the pods get no slice label and no required affinity."""
    if provider_config:
        monkeypatch.setattr(k8s_instance.kai, 'ensure_pod_group',
                            lambda *a, **k: None)
        monkeypatch.setattr(k8s_instance.kai, 'set_gang_size',
                            lambda *a, **k: None)
    specs = _create_slice_pods(monkeypatch,
                               4,
                               _SLICE_2X4,
                               labels=labels,
                               provider_config=provider_config)
    for spec in specs.values():
        assert kubernetes_utils.TPU_SLICE_LABEL not in spec['metadata'][
            'labels']
        assert not _required(spec, 'podAffinity')
        assert not _required(spec, 'podAntiAffinity')


def test_create_pods_single_host_tpu_gets_no_slice_placement(monkeypatch):
    specs = _create_slice_pods(monkeypatch, 2, {
        _FMT.TPU_TOPOLOGY_LABEL_KEY: '2x4',
        _FMT.ACCELERATOR_COUNT_LABEL_KEY: '8',
    })
    for spec in specs.values():
        assert kubernetes_utils.TPU_SLICE_LABEL not in spec['metadata'][
            'labels']
        assert not _required(spec, 'podAffinity')
        assert not _required(spec, 'podAntiAffinity')


def _check_slices(pods, node_pools):
    core_api = mock.MagicMock()
    core_api.list_node.return_value = SimpleNamespace(items=[
        SimpleNamespace(metadata=SimpleNamespace(
            name=name, labels={'cloud.google.com/gke-nodepool': pool}))
        for name, pool in node_pools.items()
    ])
    with mock.patch.object(k8s_instance.kubernetes_utils,
                           'filter_pods',
                           return_value=pods), \
            mock.patch.object(k8s_instance.kubernetes,
                              'core_api',
                              return_value=core_api):
        k8s_instance._check_tpu_slices_in_one_node_pool('ns', 'ctx', 'c')


def test_check_tpu_slices_passes_for_whole_slices():
    _check_slices(
        {
            'c-head': _pod('c-head', 'n-a-1', '10.0.0.1'),
            'c-worker1': _pod('c-worker1', 'n-a-2', '10.0.0.2'),
            'c-worker2': _pod('c-worker2', 'n-b-1', '10.0.0.3'),
            'c-worker3': _pod('c-worker3', 'n-b-2', '10.0.0.4'),
        }, {
            'n-a-1': 'pool-a',
            'n-a-2': 'pool-a',
            'n-b-1': 'pool-b',
            'n-b-2': 'pool-b',
        })


def test_check_tpu_slices_fails_when_a_slice_spans_node_pools():
    with pytest.raises(k8s_instance.config_lib.KubernetesError,
                       match="'pool-b' \\(1\\), 'pool-c' \\(1\\)"):
        _check_slices(
            {
                'c-head': _pod('c-head', 'n-a-1', '10.0.0.1'),
                'c-worker1': _pod('c-worker1', 'n-a-2', '10.0.0.2'),
                'c-worker2': _pod('c-worker2', 'n-b-1', '10.0.0.3'),
                'c-worker3': _pod('c-worker3', 'n-c-1', '10.0.0.4'),
            }, {
                'n-a-1': 'pool-a',
                'n-a-2': 'pool-a',
                'n-b-1': 'pool-b',
                'n-c-1': 'pool-c',
            })
