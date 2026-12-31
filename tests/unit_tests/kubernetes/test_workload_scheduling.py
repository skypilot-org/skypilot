"""Tests for Kubernetes workload-aware scheduling support."""
import copy

from kubernetes import client
import pytest

from sky import exceptions
from sky import global_user_state
from sky.adaptors import kubernetes
from sky.provision.kubernetes import config as config_lib
from sky.provision.kubernetes import instance
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.provision.kubernetes import workload_scheduling

CLUSTER = 'my-cluster-abc'
PROVIDER_CONFIG = {'workload_aware_scheduling': True}
RACK = 'topology.kubernetes.io/rack'


class FakeApiException(Exception):

    def __init__(self, status):
        super().__init__(status)
        self.status = status


class FakeSchedulingApi:
    """Workloads and PodGroups, served as the 1.37 API server does."""

    def __init__(self):
        self.objects = {}
        self.calls = []
        self.status = None  # Fails every request with this status.
        self.denied = set()  # Verbs that fail with a 403.
        self.topology_gate = True
        # How many reads a deleted PodGroup's finalizer survives.
        self.finalizer_reads = 0
        self.uid = 0

    def _check(self, args, plural, verb):
        assert args == ('scheduling.k8s.io', 'v1beta1', 'ns')
        assert plural in ('workloads', 'podgroups')
        if self.status is not None:
            raise FakeApiException(self.status)
        if verb in self.denied:
            raise FakeApiException(403)

    def create_namespaced_custom_object(self, group, version, namespace, plural,
                                        body, **kwargs):
        del kwargs
        self._check((group, version, namespace), plural, 'create')
        key = (plural, body['metadata']['name'])
        if key in self.objects:
            raise FakeApiException(409)
        body = copy.deepcopy(body)
        self.uid += 1
        body['metadata']['uid'] = f'uid-{self.uid}'
        if plural == 'podgroups':
            body['spec'].setdefault('priorityClassName', 'cluster-default')
            specs = [body['spec']]
        else:
            specs = body['spec']['podGroupTemplates']
        for spec in specs:
            if not self.topology_gate:
                spec.pop('schedulingConstraints', None)
        self.objects[key] = body
        self.calls.append(('create', plural))
        return copy.deepcopy(body)

    def get_namespaced_custom_object(self, group, version, namespace, plural,
                                     name, **kwargs):
        del kwargs
        self._check((group, version, namespace), plural, 'get')
        obj = self.objects.get((plural, name))
        if obj is None:
            raise FakeApiException(404)
        if 'deletionTimestamp' in obj['metadata']:
            if self.finalizer_reads == 0:
                del self.objects[(plural, name)]
                raise FakeApiException(404)
            self.finalizer_reads -= 1
        return copy.deepcopy(obj)

    def delete_namespaced_custom_object(self, group, version, namespace, plural,
                                        name, **kwargs):
        del kwargs
        self._check((group, version, namespace), plural, 'delete')
        if (plural, name) not in self.objects:
            raise FakeApiException(404)
        self.calls.append(('delete', plural))
        if plural == 'podgroups' and self.finalizer_reads:
            self.objects[(plural, name)]['metadata']['deletionTimestamp'] = 'x'
        else:
            del self.objects[(plural, name)]

    def patch_namespaced_custom_object(self, group, version, namespace, plural,
                                       name, body, **kwargs):
        del kwargs
        self._check((group, version, namespace), plural, 'patch')
        # A JSON merge patch, which replaces lists.
        self.objects[(plural, name)]['spec'].update(copy.deepcopy(body['spec']))
        self.calls.append(('patch', plural))

    def spec(self, plural):
        return self.objects[(plural, CLUSTER)]['spec']


@pytest.fixture
def api(monkeypatch):
    fake = FakeSchedulingApi()
    monkeypatch.setattr(kubernetes, 'custom_objects_api', lambda context: fake)
    monkeypatch.setattr(reads, 'custom_objects_api',
                        lambda context, consistency: fake)
    monkeypatch.setattr(kubernetes, 'api_exception', lambda: FakeApiException)
    monkeypatch.setattr(workload_scheduling.time, 'sleep', lambda _: None)
    return fake


def _ensure(count=2, live=False, topology=None, priority=None):
    provider_config = dict(PROVIDER_CONFIG)
    if topology is not None:
        provider_config['workload_topology_key'] = topology
    node_config = {'metadata': {'labels': {'team': 'a'}}, 'spec': {}}
    if priority is not None:
        node_config['spec']['priorityClassName'] = priority
    return workload_scheduling.ensure_pod_group('ctx',
                                                'ns',
                                                CLUSTER,
                                                provider_config,
                                                node_config,
                                                count,
                                                has_live_pods=live)


def test_creates_a_workload_and_its_pod_group(api):
    assert _ensure(count=3, topology=RACK, priority='high')

    group = {
        'schedulingPolicy': {
            'gang': {
                'minCount': 3
            }
        },
        'disruptionMode': {
            'all': {}
        },
        'priorityClassName': 'high',
        'schedulingConstraints': {
            'topology': [{
                'key': RACK
            }]
        },
    }
    assert api.spec('workloads') == {
        'podGroupTemplates': [{
            'name': 'cluster',
            **group
        }]
    }
    assert api.spec('podgroups') == {
        'workloadRef': {
            'workloadName': CLUSTER,
            'templateName': 'cluster'
        },
        **group
    }
    for plural in ('workloads', 'podgroups'):
        assert api.objects[(plural, CLUSTER)]['metadata']['labels'] == {
            'team': 'a',
            'skypilot-cluster-name': CLUSTER
        }
    owner, = api.objects[('podgroups', CLUSTER)]['metadata']['ownerReferences']
    assert (owner['kind'], owner['uid']) == ('Workload', 'uid-1')


def test_replaces_a_leftover_once_its_finalizer_is_gone(api):
    _ensure(count=2)
    api.finalizer_reads = 3
    assert _ensure(count=4)
    assert api.finalizer_reads == 0
    assert api.spec('podgroups')['schedulingPolicy']['gang']['minCount'] == 4


def test_gives_up_on_a_leftover_that_is_never_deleted(api, monkeypatch):
    _ensure()
    api.finalizer_reads = 10**6
    monkeypatch.setattr(workload_scheduling, '_DELETION_TIMEOUT_SECONDS', 0)
    with pytest.raises(config_lib.KubernetesError, match='was not deleted'):
        _ensure()


def test_running_cluster_keeps_its_group_and_is_resized(api):
    _ensure(count=2)
    template = api.spec('workloads')['podGroupTemplates'][0]
    template['serverDefault'] = 'kept'
    api.calls.clear()

    assert _ensure(count=4, live=True)

    assert api.calls == [('patch', 'workloads'), ('patch', 'podgroups')]
    template = api.spec('workloads')['podGroupTemplates'][0]
    assert template['serverDefault'] == 'kept'
    for spec in (template, api.spec('podgroups')):
        assert spec['schedulingPolicy'] == {'gang': {'minCount': 4}}


def test_running_cluster_without_a_group_stays_without(api):
    assert not _ensure(live=True)
    assert not api.objects


@pytest.mark.parametrize('change,field', [
    ({
        'priority': 'high'
    }, 'priorityClassName'),
    ({
        'topology': RACK
    }, 'schedulingConstraints'),
])
def test_running_cluster_cannot_change_immutable_fields(api, change, field):
    _ensure()
    with pytest.raises(exceptions.ProvisionUnsupportedError, match=field):
        _ensure(live=True, **change)


@pytest.mark.parametrize('live', [True, False])
@pytest.mark.parametrize('status,error', [(404, 'Kubernetes 1.37 or later'),
                                          (403, 'needs permission')])
def test_unusable_api(api, status, error, live):
    api.status = status
    if live and status == 404:
        # A running cluster is left alone when the API is not served.
        assert not _ensure(live=True)
        return
    with pytest.raises(exceptions.ProvisionUnsupportedError, match=error):
        _ensure(live=live)


def test_dropped_topology_constraint_is_an_error(api):
    api.topology_gate = False
    with pytest.raises(exceptions.ProvisionUnsupportedError,
                       match='TopologyAwareWorkloadScheduling'):
        _ensure(topology=RACK)
    assert not api.objects


@pytest.mark.parametrize('enabled', [True, False])
def test_cleanup_deletes_both_objects(api, monkeypatch, enabled):
    _ensure()
    monkeypatch.setattr(instance, '_delete_cluster_services',
                        lambda *a, **k: None)
    monkeypatch.setattr(instance.registry_secret, 'delete',
                        lambda *a, **k: None)
    instance.cleanup_cluster_resources(CLUSTER, {
        'namespace': 'ns',
        'context': 'ctx',
        'workload_aware_scheduling': enabled,
    })
    assert bool(api.objects) != enabled


def _cleanup(monkeypatch):
    monkeypatch.setattr(instance, '_delete_cluster_services',
                        lambda *a, **k: None)
    monkeypatch.setattr(instance.registry_secret, 'delete',
                        lambda *a, **k: None)
    instance.cleanup_cluster_resources(CLUSTER, {
        'namespace': 'ns',
        'context': 'ctx',
        'workload_aware_scheduling': True,
    })


@pytest.mark.parametrize('denied', [{'delete'}, {'delete', 'get'}])
def test_cleanup_after_a_denied_launch_does_not_raise(api, monkeypatch, denied):
    """Raising would hide the error that lets the launch fail over."""
    api.denied = denied
    with pytest.raises(exceptions.ProvisionUnsupportedError):
        _ensure()
    _cleanup(monkeypatch)
    assert not api.objects


@pytest.mark.parametrize('remaining', ['workloads', 'podgroups'])
def test_cleanup_reports_objects_it_may_not_delete(api, monkeypatch, remaining):
    _ensure()
    api.objects = {
        key: obj for key, obj in api.objects.items() if key[0] == remaining
    }
    api.denied = {'delete'}
    with pytest.raises(FakeApiException) as e:
        _cleanup(monkeypatch)
    assert e.value.status == 403


def test_priority_class_from_pod_config_reaches_the_pod_group(api):
    """The scheduler refuses a PodGroup whose priority is not its pods'."""
    cluster_yaml = {
        'available_node_types': {
            'ray_head_default': {
                'node_config': {
                    'metadata': {},
                    'spec': {
                        'priorityClassName': 'from-resources',
                        'containers': [{}],
                    },
                }
            }
        }
    }
    overrides = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'priorityClassName': 'from-pod-config'
                }
            }
        }
    }
    merged = kubernetes_utils.combine_pod_config_fields(cluster_yaml, overrides)
    node_config = merged['available_node_types']['ray_head_default'][
        'node_config']

    assert workload_scheduling.ensure_pod_group('ctx',
                                                'ns',
                                                CLUSTER,
                                                PROVIDER_CONFIG,
                                                node_config,
                                                2,
                                                has_live_pods=False)

    assert node_config['spec']['priorityClassName'] == 'from-pod-config'
    assert api.spec('podgroups')['priorityClassName'] == 'from-pod-config'
    template = api.spec('workloads')['podGroupTemplates'][0]
    assert template['priorityClassName'] == 'from-pod-config'


def test_gang_preemption_is_reported(monkeypatch):
    """A preempted pod says so. The condition is the one 1.37 writes."""
    monkeypatch.setattr(global_user_state, 'add_cluster_event',
                        lambda *a, **k: None)
    pod = client.V1Pod(
        metadata=client.V1ObjectMeta(name=f'{CLUSTER}-head'),
        spec=client.V1PodSpec(containers=[client.V1Container(name='ray-node')],
                              node_name='node-1'),
        status=client.V1PodStatus(
            phase='Running',
            conditions=[
                client.V1PodCondition(
                    type='DisruptionTarget',
                    status='True',
                    reason='PreemptionByScheduler',
                    message='default-scheduler: preempting to accommodate a '
                    'higher priority podgroup')
            ]))
    expected = ('Disrupted: PreemptionByScheduler (default-scheduler: '
                'preempting to accommodate a higher priority podgroup) on '
                'node node-1')
    assert kubernetes_utils.get_condensed_pod_reason(pod) == expected
    assert instance._get_pod_termination_reason(
        pod, 'my-cluster').startswith(f'{expected}.')
