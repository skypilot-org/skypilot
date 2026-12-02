"""Tests for Kubernetes pod health issue detection."""
import datetime
from typing import Optional
from unittest import mock

import pytest

from sky.adaptors import kubernetes
from sky.provision.kubernetes import instance as k8s_instance
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as k8s_utils
from sky.provision.kubernetes.instance import _check_nodes_health
from sky.provision.kubernetes.instance import _get_pod_health_issues

pytestmark = pytest.mark.usefixtures('kube_reads_via_client')


def _make_condition(type_: str,
                    status: str,
                    reason: str = '',
                    message: str = ''):
    """Create a mock pod condition."""
    cond = mock.MagicMock()
    cond.type = type_
    cond.status = status
    cond.reason = reason
    cond.message = message
    return cond


def _make_container_status(ready: bool,
                           waiting_reason: Optional[str] = None,
                           terminated_exit_code: Optional[int] = None,
                           last_terminated_exit_code: Optional[int] = None,
                           last_terminated_reason: Optional[str] = None,
                           name: str = 'ray-node'):
    """Create a mock container status."""
    cs = mock.MagicMock()
    cs.name = name
    cs.ready = ready

    if waiting_reason is not None:
        cs.state.waiting.reason = waiting_reason
        cs.state.terminated = None
    elif terminated_exit_code is not None:
        cs.state.terminated.exit_code = terminated_exit_code
        cs.state.terminated.reason = f'exit({terminated_exit_code})'
        cs.state.waiting = None
    else:
        cs.state.waiting = None
        cs.state.terminated = None

    # Default: no previous termination. MagicMock would otherwise auto-create
    # a truthy last_state.terminated and confuse the prior-termination check.
    if last_terminated_exit_code is not None:
        cs.last_state.terminated.exit_code = last_terminated_exit_code
        cs.last_state.terminated.reason = last_terminated_reason
    else:
        cs.last_state.terminated = None
    return cs


def _make_pod(conditions, container_statuses=None):
    """Create a mock pod object."""
    pod = mock.MagicMock()
    pod.status.conditions = conditions
    pod.status.container_statuses = container_statuses or []
    return pod


class TestGetPodHealthIssues:
    """Tests for _get_pod_health_issues."""

    def test_healthy_pod_returns_none(self):
        pod = _make_pod(
            conditions=[_make_condition('Ready', 'True')],
            container_statuses=[_make_container_status(ready=True)],
        )
        assert _get_pod_health_issues(pod) is None

    def test_ready_false_returns_reason(self):
        pod = _make_pod(
            conditions=[
                _make_condition('Ready', 'False', reason='ContainersNotReady')
            ],
            container_statuses=[_make_container_status(ready=False)],
        )
        result = _get_pod_health_issues(pod)
        assert result is not None
        assert 'ContainersNotReady' in result

    def test_crashloopbackoff(self):
        pod = _make_pod(
            conditions=[
                _make_condition('Ready', 'False', reason='ContainersNotReady')
            ],
            container_statuses=[
                _make_container_status(ready=False,
                                       waiting_reason='CrashLoopBackOff'),
            ],
        )
        result = _get_pod_health_issues(pod)
        assert result is not None
        assert 'CrashLoopBackOff' in result

    def test_image_pull_backoff(self):
        pod = _make_pod(
            conditions=[
                _make_condition('Ready', 'False', reason='ContainersNotReady')
            ],
            container_statuses=[
                _make_container_status(ready=False,
                                       waiting_reason='ImagePullBackOff'),
            ],
        )
        result = _get_pod_health_issues(pod)
        assert result is not None
        assert 'ImagePullBackOff' in result

    def test_container_terminated_nonzero(self):
        pod = _make_pod(
            conditions=[
                _make_condition('Ready', 'False', reason='ContainersNotReady')
            ],
            container_statuses=[
                _make_container_status(ready=False, terminated_exit_code=137),
            ],
        )
        result = _get_pod_health_issues(pod)
        assert result is not None
        assert '137' in result

    def test_no_conditions_returns_none(self):
        pod = _make_pod(conditions=None)
        assert _get_pod_health_issues(pod) is None

    def test_ready_true_but_container_waiting(self):
        pod = _make_pod(
            conditions=[_make_condition('Ready', 'True')],
            container_statuses=[
                _make_container_status(ready=False,
                                       waiting_reason='ContainerCreating'),
            ],
        )
        assert _get_pod_health_issues(pod) is None

    def test_restarting_after_oom_surfaces_last_state(self):
        # Container OOMKilled, now restarting (waiting) -> surface the prior
        # OOM that the current waiting state alone does not explain.
        pod = _make_pod(
            conditions=[
                _make_condition('Ready', 'False', reason='ContainersNotReady')
            ],
            container_statuses=[
                _make_container_status(ready=False,
                                       waiting_reason='CrashLoopBackOff',
                                       last_terminated_exit_code=137,
                                       last_terminated_reason='OOMKilled'),
            ],
        )
        result = _get_pod_health_issues(pod)
        assert result is not None
        assert 'CrashLoopBackOff' in result
        assert 'OOMKilled' in result
        assert '137' in result

    def test_running_again_after_oom_surfaces_last_state(self):
        # Container restarted after OOM and is running but not yet ready, with
        # no current waiting/terminated reason -- the OOM lives only in
        # last_state and must still be surfaced.
        pod = _make_pod(
            conditions=[
                _make_condition('Ready', 'False', reason='ContainersNotReady')
            ],
            container_statuses=[
                _make_container_status(ready=False,
                                       last_terminated_exit_code=137,
                                       last_terminated_reason='OOMKilled'),
            ],
        )
        result = _get_pod_health_issues(pod)
        assert result is not None
        assert 'OOMKilled (exit code 137)' in result

    def test_ready_pod_with_prior_oom_returns_none(self):
        # A fully-recovered (Ready=True) pod must not surface a stale prior OOM.
        pod = _make_pod(
            conditions=[_make_condition('Ready', 'True')],
            container_statuses=[
                _make_container_status(ready=True,
                                       last_terminated_exit_code=137,
                                       last_terminated_reason='OOMKilled'),
            ],
        )
        assert _get_pod_health_issues(pod) is None


def _make_node_info(is_ready: bool, is_cordoned: bool = False):
    """Create a mock KubernetesNodeInfo."""
    info = mock.MagicMock()
    info.is_ready = is_ready
    info.is_cordoned = is_cordoned
    return info


def _make_nodes_info(node_dict):
    """Create a mock KubernetesNodesInfo from {name: (ready, cordoned)}."""
    info = mock.MagicMock()
    info.node_info_dict = {
        name: _make_node_info(ready, cordoned)
        for name, (ready, cordoned) in node_dict.items()
    }
    return info


def _make_k8s_node(name: str, ready: bool):
    """Create a mock k8s V1Node for read_node fallback."""
    node = mock.MagicMock()
    node.metadata.name = name
    node.spec.unschedulable = False
    cond = mock.MagicMock()
    cond.type = 'Ready'
    cond.status = 'True' if ready else 'False'
    node.status.conditions = [cond]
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


def _forbidden_api(*args, **kwargs):  # pylint: disable=unused-argument
    """A core API whose node reads are denied (no RBAC on nodes)."""
    api = mock.MagicMock()
    api.read_node.side_effect = kubernetes.api_exception()(status=403)
    return api


class TestCheckNodesHealth:
    """Tests for _check_nodes_health."""

    @pytest.fixture(autouse=True)
    def _read_nodes_through_core_api(self, monkeypatch):
        monkeypatch.setattr(reads, 'get_object', _get_node_via_read_node)

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_a_node_cache_does_not_hide_what_the_api_says(
            self, mock_nis_get, mock_core_api):
        """With the plugin's node cache registered, the result is the same as
        without it: the cache has no evicting taints and no deleted nodes."""
        mock_nis_get.return_value = _make_nodes_info({
            'node-1': (False, False),
            'node-2': (True, False),
        })
        not_ready = _make_k8s_node('node-1', ready=False)
        taint = mock.MagicMock(key='node.kubernetes.io/unreachable',
                               value=None,
                               effect='NoExecute',
                               time_added=None)
        not_ready.spec.taints = [taint]
        nodes = {'node-1': not_ready}

        def read_node(name, **kwargs):  # pylint: disable=unused-argument
            if name in nodes:
                return nodes[name]
            raise kubernetes.api_exception()(status=404)

        mock_core_api.return_value.read_node.side_effect = read_node
        assert _check_nodes_health('ctx', {'node-1', 'node-2'}) == {
            'node-1': 'NotReady (NoExecute taint '
                      'node.kubernetes.io/unreachable)',
            'node-2': 'deleted',
        }

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_the_cache_fills_in_only_nodes_the_api_could_not_read(
            self, mock_nis_get, mock_core_api):
        mock_nis_get.return_value = _make_nodes_info({
            'node-1': (False, False),
            'node-2': (False, False),
        })
        readable = _make_k8s_node('node-2', ready=False)
        readable.spec.taints = [
            mock.MagicMock(key='node.kubernetes.io/unreachable',
                           value=None,
                           effect='NoExecute',
                           time_added=None)
        ]

        def read_node(name, **kwargs):  # pylint: disable=unused-argument
            if name == 'node-2':
                return readable
            raise kubernetes.api_exception()(status=403)

        mock_core_api.return_value.read_node.side_effect = read_node
        assert _check_nodes_health('ctx', {'node-1', 'node-2'}) == {
            'node-1': 'NotReady',
            'node-2': 'NotReady (NoExecute taint '
                      'node.kubernetes.io/unreachable)',
        }

    @pytest.mark.parametrize('cached', [True, False])
    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_a_large_cluster_reads_a_bounded_number_of_nodes(
            self, mock_nis_get, mock_core_api, cached):
        """A cluster stuck INIT reads its nodes on every refresh: the API
        reads stay bounded, and past them only the node cache answers, as it
        does for a node within them the API could not read."""
        names = [f'node-{i:03d}' for i in range(128)]
        mock_nis_get.return_value = (_make_nodes_info(
            {n: (False, False) for n in names}) if cached else None)

        def read_node(name, **kwargs):  # pylint: disable=unused-argument
            if name == 'node-000':
                raise kubernetes.api_exception()(status=403)
            return _make_k8s_node(name, ready=False)

        mock_core_api.return_value.read_node.side_effect = read_node

        result = _check_nodes_health('ctx', set(names))

        read = sorted(
            c.args[0]
            for c in mock_core_api.return_value.read_node.call_args_list)
        assert read == names[:10]
        assert len(result) == (128 if cached else 9)
        assert ('node-000' in result) == cached
        assert all(result[n] == 'NotReady' for n in result)

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get',
                return_value=None)
    def test_a_node_that_fails_to_parse_does_not_lose_the_others(
            self, mock_nis_get, mock_core_api):  # pylint: disable=unused-argument
        nodes = {
            'node-1': object(),  # no spec / status
            'node-2': _make_k8s_node('node-2', ready=False),
        }
        mock_core_api.return_value.read_node.side_effect = (
            lambda name, **kw: nodes[name])
        assert _check_nodes_health('ctx', {'node-1', 'node-2'}) == {
            'node-2': 'NotReady'
        }

    @mock.patch('sky.adaptors.kubernetes.core_api', _forbidden_api)
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_node_info_source_detects_not_ready(self, mock_nis_get):
        mock_nis_get.return_value = _make_nodes_info({
            'node-1': (True, False),
            'node-2': (False, False),
        })
        result = _check_nodes_health('ctx', {'node-1', 'node-2'})
        assert 'node-2' in result
        assert 'NotReady' in result['node-2']
        assert 'node-1' not in result

    @mock.patch('sky.adaptors.kubernetes.core_api', _forbidden_api)
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_node_info_source_detects_cordoned(self, mock_nis_get):
        mock_nis_get.return_value = _make_nodes_info({
            'node-1': (True, True),
        })
        result = _check_nodes_health('ctx', {'node-1'})
        assert 'node-1' in result
        assert 'cordoned' in result['node-1']

    @mock.patch('sky.adaptors.kubernetes.core_api', _forbidden_api)
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_all_healthy_returns_empty(self, mock_nis_get):
        mock_nis_get.return_value = _make_nodes_info({
            'node-1': (True, False),
            'node-2': (True, False),
        })
        result = _check_nodes_health('ctx', {'node-1', 'node-2'})
        assert not result

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get',
                return_value=None)
    def test_fallback_to_k8s_api(self, mock_nis_get, mock_core_api):  # pylint: disable=unused-argument
        # Use a function for side_effect since run_in_parallel
        # may call read_node in any order.
        node_map = {
            'node-1': _make_k8s_node('node-1', ready=True),
            'node-2': _make_k8s_node('node-2', ready=False),
        }
        mock_core_api.return_value.read_node.side_effect = (
            lambda name, **kw: node_map[name])
        result = _check_nodes_health('ctx', {'node-1', 'node-2'})
        assert 'node-2' in result
        assert 'NotReady' in result['node-2']
        assert 'node-1' not in result

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get',
                return_value=None)
    def test_fallback_when_not_registered(self, mock_nis_get, mock_core_api):  # pylint: disable=unused-argument
        mock_core_api.return_value.read_node.return_value = _make_k8s_node(
            'node-1', ready=False)
        result = _check_nodes_health('ctx', {'node-1'})
        assert 'node-1' in result

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get',
                return_value=None)
    def test_fallback_read_node_exception_is_swallowed(
            self,
            mock_nis_get,  # pylint: disable=unused-argument
            mock_core_api):
        mock_core_api.return_value.read_node.side_effect = Exception('timeout')
        result = _check_nodes_health('ctx', {'node-1'})
        assert not result

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get',
                return_value=None)
    def test_fallback_detects_cordoned_node(self, mock_nis_get, mock_core_api):  # pylint: disable=unused-argument
        """K8s API fallback detects cordoned (unschedulable) nodes."""
        node = _make_k8s_node('node-1', ready=True)
        node.spec.unschedulable = True
        mock_core_api.return_value.read_node.return_value = node
        result = _check_nodes_health('ctx', {'node-1'})
        assert 'node-1' in result
        assert 'cordoned' in result['node-1']

    @mock.patch('sky.adaptors.kubernetes.core_api', _forbidden_api)
    @mock.patch('sky.utils.plugin_extensions.NodeInfoSource.get')
    def test_filters_to_requested_nodes(self, mock_nis_get):
        mock_nis_get.return_value = _make_nodes_info({
            'node-1': (False, False),
            'node-2': (False, False),
            'node-3': (True, False),
        })
        result = _check_nodes_health('ctx', {'node-1'})
        assert 'node-1' in result
        assert 'node-2' not in result


def _make_full_pod(name: str,
                   phase: str,
                   node_name: str,
                   ready: bool = True,
                   waiting_reason: Optional[str] = None,
                   deletion_timestamp=None):
    """Create a pod object matching the Kubernetes API client format."""
    pod = mock.MagicMock()
    pod.metadata.name = name
    pod.metadata.deletion_timestamp = deletion_timestamp
    pod.metadata.labels = {}
    pod.status.phase = phase
    pod.spec.node_name = node_name

    ready_cond = _make_condition('Ready',
                                 'True' if ready else 'False',
                                 reason='' if ready else 'ContainersNotReady')
    pod.status.conditions = [ready_cond]
    pod.status.container_statuses = [
        _make_container_status(
            ready=ready,
            waiting_reason=waiting_reason if not ready else None,
        )
    ]
    return pod


class TestQueryInstancesHealthIntegration:
    """Integration tests for query_instances with pod health checks."""

    @mock.patch('sky.provision.kubernetes.instance.list_namespaced_pod')
    def test_running_unhealthy_pod_gets_reason(self, mock_list_pods):
        """query_instances sets reason for Running pods with Ready=False."""
        mock_list_pods.return_value = [
            _make_full_pod('head', 'Running', 'node-1', ready=True),
            _make_full_pod('worker-0', 'Running', 'node-2', ready=False),
        ]

        result = k8s_instance.query_instances(
            cluster_name='test-cluster',
            cluster_name_on_cloud='test-cluster',
            provider_config={
                'namespace': 'default',
                'context': 'test-ctx',
                'services': [],
            },
        )
        # Head pod should have no reason
        assert result['head'][1] is None
        # Worker pod should have pod-level health reason
        assert result['worker-0'][1] is not None
        assert 'ContainersNotReady' in result['worker-0'][1]

    @mock.patch('sky.provision.kubernetes.instance.list_namespaced_pod')
    def test_healthy_pods_no_reason(self, mock_list_pods):
        """All healthy pods should have None reason."""
        mock_list_pods.return_value = [
            _make_full_pod('head', 'Running', 'node-1', ready=True),
            _make_full_pod('worker-0', 'Running', 'node-2', ready=True),
        ]

        result = k8s_instance.query_instances(
            cluster_name='test-cluster',
            cluster_name_on_cloud='test-cluster',
            provider_config={
                'namespace': 'default',
                'context': 'test-ctx',
                'services': [],
            },
        )
        assert result['head'][1] is None
        assert result['worker-0'][1] is None

    @staticmethod
    def _being_deleted(pod):
        """Mark a pod as being deleted after a Kueue preemption."""
        started = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        pod.metadata.deletion_timestamp = started + datetime.timedelta(
            minutes=5)
        pod.status.start_time = started
        pod.status.reason = None
        preempted = _make_condition(
            'TerminationTarget',
            'True',
            reason='StoppedByKueue',
            message='Preempted to accommodate a workload')
        for condition in pod.status.conditions + [preempted]:
            condition.last_transition_time = started + datetime.timedelta(
                minutes=5)
        pod.status.conditions = pod.status.conditions + [preempted]
        return pod

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events',
                return_value=[])
    @mock.patch('sky.provision.kubernetes.instance.list_namespaced_pod')
    def test_running_pod_being_deleted_is_not_up(self, mock_list_pods,
                                                 mock_events, monkeypatch):
        """A pod being deleted still reports Running, but is not UP.

        A pod preempted or evicted keeps phase Running through its
        termination grace period. Reading it as UP made the jobs controller
        treat a job killed by the preemption as a user program failure.
        """
        del mock_events  # unused
        monkeypatch.setattr(k8s_instance.global_user_state, 'add_cluster_event',
                            lambda *a, **k: None)
        mock_list_pods.return_value = [
            self._being_deleted(
                _make_full_pod('head', 'Running', 'node-1', ready=True)),
            _make_full_pod('worker-0', 'Running', 'node-2', ready=True),
        ]

        result = k8s_instance.query_instances(
            cluster_name='test-cluster',
            cluster_name_on_cloud='test-cluster',
            provider_config={
                'namespace': 'default',
                'context': 'test-ctx',
                'services': [],
            },
        )
        head_status, head_reason = result['head']
        assert head_status == k8s_instance.status_lib.ClusterStatus.INIT
        assert 'Preempted by Kueue' in head_reason
        # A pod that is not being deleted is unaffected.
        assert result['worker-0'] == (k8s_instance.status_lib.ClusterStatus.UP,
                                      None)

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events',
                return_value=[])
    @mock.patch('sky.provision.kubernetes.instance.list_namespaced_pod')
    def test_pending_pod_being_deleted_stays_init(self, mock_list_pods,
                                                  mock_events, monkeypatch):
        del mock_events  # unused
        monkeypatch.setattr(k8s_instance.global_user_state, 'add_cluster_event',
                            lambda *a, **k: None)
        mock_list_pods.return_value = [
            self._being_deleted(
                _make_full_pod('head', 'Pending', 'node-1', ready=False)),
        ]

        result = k8s_instance.query_instances(
            cluster_name='test-cluster',
            cluster_name_on_cloud='test-cluster',
            provider_config={
                'namespace': 'default',
                'context': 'test-ctx',
                'services': [],
            },
        )
        assert result['head'][0] == k8s_instance.status_lib.ClusterStatus.INIT


class TestGetPodTerminationReason:
    """Tests for _get_pod_termination_reason (Failed-phase path)."""

    def _make_terminated_pod(self, *, reason=None, message=None):
        pod = mock.MagicMock()
        pod.metadata.name = 'p'
        pod.status.start_time = datetime.datetime(2026,
                                                  1,
                                                  1,
                                                  tzinfo=datetime.timezone.utc)
        pod.status.conditions = []
        pod.status.container_statuses = []
        pod.status.reason = reason
        pod.status.message = message
        return pod

    def test_evicted_ephemeral_storage_surfaced(self, monkeypatch):
        # Ephemeral-storage eviction is recorded only at the pod level.
        monkeypatch.setattr(k8s_instance.global_user_state, 'add_cluster_event',
                            lambda *a, **k: None)
        pod = self._make_terminated_pod(
            reason='Evicted',
            message='Pod ephemeral local storage usage exceeds the total '
            'limit of containers 1Gi.')
        result = k8s_instance._get_pod_termination_reason(pod, 'cluster')
        assert 'Evicted' in result
        assert 'ephemeral' in result

    def test_no_pod_reason_keeps_default(self, monkeypatch):
        monkeypatch.setattr(k8s_instance.global_user_state, 'add_cluster_event',
                            lambda *a, **k: None)
        pod = self._make_terminated_pod(reason=None, message=None)
        result = k8s_instance._get_pod_termination_reason(pod, 'cluster')
        assert 'Terminated unexpectedly' in result

    def test_none_conditions_does_not_raise(self, monkeypatch):
        # status.conditions is nullable in the Kubernetes API and is often
        # None for pods in Failed/Unknown phase (e.g. after a node becomes
        # unreachable). It must not raise TypeError.
        monkeypatch.setattr(k8s_instance.global_user_state, 'add_cluster_event',
                            lambda *a, **k: None)
        pod = self._make_terminated_pod(reason=None, message=None)
        pod.status.conditions = None
        result = k8s_instance._get_pod_termination_reason(pod, 'cluster')
        assert 'Terminated unexpectedly' in result


def _make_event(reason, message, at=None):
    """Create a mock kubelet pod event.

    *at* is when the event was observed; leaving it out makes an undated
    event, which is what a MagicMock with no timestamps reads as.
    """
    e = mock.MagicMock()
    e.reason = reason
    e.message = message
    if at is not None:
        # The reader prefers these over the creation timestamp; leaving them
        # as auto-created MagicMocks would make the event read as undated.
        e.series = None
        e.last_timestamp = None
        e.event_time = None
        e.metadata.creation_timestamp = at
    return e


class TestGetPodFailureReasonFromEvents:
    """Tests for _get_pod_failure_reason_from_events."""

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_evicted_event_surfaced(self, mock_events):
        mock_events.return_value = [
            _make_event(
                'Evicted', 'Pod ephemeral local storage usage exceeds '
                'the total limit of containers 1Gi.'),
            _make_event('Scheduled', 'Successfully assigned default/p to n'),
        ]
        result = k8s_instance._get_pod_failure_reason_from_events(
            'ctx', 'ns', 'p')
        assert result is not None
        assert result.startswith('Evicted: ')
        assert 'ephemeral' in result

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_no_failure_event_returns_none(self, mock_events):
        mock_events.return_value = [
            _make_event('Scheduled', 'Successfully assigned default/p to n'),
            _make_event('Pulled', 'Container image already present'),
        ]
        assert k8s_instance._get_pod_failure_reason_from_events(
            'ctx', 'ns', 'p') is None

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events',
                side_effect=Exception('api down'))
    def test_event_lookup_error_returns_none(self, mock_events):
        assert k8s_instance._get_pod_failure_reason_from_events(
            'ctx', 'ns', 'p') is None


class TestQueryInstancesEventEnrichment:
    """query_instances recovers an eviction reason from events."""

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    @mock.patch('sky.provision.kubernetes.instance.list_namespaced_pod')
    def test_running_not_ready_pod_recovers_eviction(self, mock_list,
                                                     mock_events):
        # Pod still reports Running + not-ready; the eviction lives only in the
        # event.
        mock_list.return_value = [
            _make_full_pod('worker-0', 'Running', 'node-1', ready=False),
        ]
        mock_events.return_value = [
            _make_event(
                'Evicted', 'Pod ephemeral local storage usage exceeds '
                'the total limit of containers 1Gi.'),
        ]
        result = k8s_instance.query_instances(
            cluster_name='c',
            cluster_name_on_cloud='c',
            provider_config={
                'namespace': 'default',
                'context': 'ctx',
                'services': [],
            },
        )
        reason = result['worker-0'][1]
        assert 'Evicted' in reason
        assert 'ephemeral' in reason

    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    @mock.patch('sky.provision.kubernetes.instance.list_namespaced_pod')
    def test_healthy_pod_skips_event_lookup(self, mock_list, mock_events):
        mock_list.return_value = [
            _make_full_pod('worker-0', 'Running', 'node-1', ready=True),
        ]
        result = k8s_instance.query_instances(
            cluster_name='c',
            cluster_name_on_cloud='c',
            provider_config={
                'namespace': 'default',
                'context': 'ctx',
                'services': [],
            },
        )
        assert result['worker-0'][1] is None
        # Healthy pods must not incur an extra events API call.
        mock_events.assert_not_called()


_CLUSTER_LAUNCHED_AT = datetime.datetime(2025,
                                         1,
                                         1,
                                         tzinfo=datetime.timezone.utc)


class TestGetClusterFailureReasonFromEvents:
    """Tests for get_cluster_failure_reason_from_events."""

    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_returns_first_evicted(self, mock_events, mock_kutils):
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        # The derivation of a reason from pod events lives in
        # kubernetes_utils, which the mock above stands in for; let the real
        # one run, since it is what the result is being asserted on.
        mock_kutils.reason_from_pod_events.side_effect = (
            k8s_utils.reason_from_pod_events)
        mock_events.return_value = [
            _make_event(
                'Evicted', 'Pod ephemeral local storage usage '
                'exceeds the total limit of containers 2Gi.'),
        ]
        result = k8s_instance.get_cluster_failure_reason_from_events({},
                                                                     ['pod-0'])
        assert result is not None
        assert 'Evicted' in result
        assert 'ephemeral' in result

    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_none_when_no_failure_event(self, mock_events, mock_kutils):
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        # The derivation of a reason from pod events lives in
        # kubernetes_utils, which the mock above stands in for; let the real
        # one run, since it is what the result is being asserted on.
        mock_kutils.reason_from_pod_events.side_effect = (
            k8s_utils.reason_from_pod_events)
        mock_events.return_value = [_make_event('Scheduled', 'assigned')]
        assert k8s_instance.get_cluster_failure_reason_from_events(
            {}, ['pod-0', 'pod-1']) is None

    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_events_from_before_the_cluster_are_ignored(self, mock_events,
                                                        mock_kutils):
        """Pod names are a function of the cluster name and Kubernetes keeps
        events for an hour, so what deleted the pods of the cluster that held
        this name before is still on file. It says nothing about this one."""
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        mock_kutils.reason_from_pod_events.side_effect = (
            k8s_utils.reason_from_pod_events)
        mock_events.return_value = [
            _make_event('Stopped',
                        'Exceeded the PodsReady timeout default/old',
                        at=_CLUSTER_LAUNCHED_AT -
                        datetime.timedelta(minutes=30)),
        ]
        assert k8s_instance.get_cluster_failure_reason_from_events(
            {}, ['pod-0'], since=_CLUSTER_LAUNCHED_AT) is None

    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_events_from_after_the_launch_still_count(self, mock_events,
                                                      mock_kutils):
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        mock_kutils.reason_from_pod_events.side_effect = (
            k8s_utils.reason_from_pod_events)
        mock_events.return_value = [
            _make_event('Stopped',
                        'Exceeded the PodsReady timeout default/wl',
                        at=_CLUSTER_LAUNCHED_AT +
                        datetime.timedelta(minutes=5)),
        ]
        assert k8s_instance.get_cluster_failure_reason_from_events(
            {}, ['pod-0'],
            since=_CLUSTER_LAUNCHED_AT) == ('Stopped by Kueue: Exceeded the '
                                            'PodsReady timeout default/wl')

    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    @mock.patch('sky.provision.kubernetes.instance._get_pod_events')
    def test_without_a_bound_an_older_event_still_counts(
            self, mock_events, mock_kutils):
        """Callers that cannot work out when the cluster was launched get the
        unbounded lookup they had before."""
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        mock_kutils.reason_from_pod_events.side_effect = (
            k8s_utils.reason_from_pod_events)
        mock_events.return_value = [
            _make_event('Stopped',
                        'Exceeded the PodsReady timeout default/old',
                        at=_CLUSTER_LAUNCHED_AT -
                        datetime.timedelta(minutes=30)),
        ]
        assert k8s_instance.get_cluster_failure_reason_from_events(
            {}, ['pod-0'],
            since=None) == ('Stopped by Kueue: Exceeded the PodsReady '
                            'timeout default/old')


class TestGetClusterFailureReasonFromPods:
    """Tests for get_cluster_failure_reason_from_pods (durable last_state).

    The condensed-reason derivation itself (incl. OOMKilled recovered from a
    container's last_state) is covered in test_kubernetes_utils.py; here we
    cover this helper's control flow: read each pod, return the first that
    terminated abnormally, never raise on a per-pod read error.
    """

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    def test_returns_condensed_reason_for_abnormal_pod(self, mock_kutils,
                                                       mock_core_api):
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        mock_kutils.pod_terminated_abnormally.return_value = True
        mock_kutils.get_condensed_pod_reason.return_value = (
            'OOMKilled (exit code 137)')
        result = k8s_instance.get_cluster_failure_reason_from_pods({},
                                                                   ['pod-0'])
        assert result == 'pod-0 is not ready (OOMKilled (exit code 137))'

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    def test_none_when_no_pod_abnormal(self, mock_kutils, mock_core_api):
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        mock_kutils.pod_terminated_abnormally.return_value = False
        assert k8s_instance.get_cluster_failure_reason_from_pods(
            {}, ['pod-0', 'pod-1']) is None

    @mock.patch('sky.adaptors.kubernetes.core_api')
    @mock.patch('sky.provision.kubernetes.instance.kubernetes_utils')
    def test_skips_pod_read_errors(self, mock_kutils, mock_core_api):
        mock_kutils.get_namespace_from_config.return_value = 'ns'
        mock_kutils.get_execution_context_from_config.return_value = 'ctx'
        # First pod read raises; the second pod is abnormal.
        mock_core_api.return_value.read_namespaced_pod.side_effect = [
            Exception('boom'),
            mock.MagicMock(),
        ]
        mock_kutils.pod_terminated_abnormally.return_value = True
        mock_kutils.get_condensed_pod_reason.return_value = 'OOMKilled'
        result = k8s_instance.get_cluster_failure_reason_from_pods(
            {}, ['pod-0', 'pod-1'])
        assert result == 'pod-1 is not ready (OOMKilled)'


class TestPodReasonIdentifiesCause:
    """A per-pod reason either names the cause, or only says "it is sick".

    The distinction matters because a node that stops heartbeating leaves its
    pods' status stale: a refresh during the outage can only say "not ready",
    while a refresh after recovery names the real failure. Only the latter is
    worth superseding an already-recorded reason with.
    """

    def test_bare_not_ready_does_not_identify_a_cause(self):
        # kubelet never updated the pod, so the containers explain nothing.
        assert not k8s_instance.pod_reason_identifies_cause(
            'pod not ready (Unknown)')

    def test_not_ready_with_container_detail_identifies_a_cause(self):
        assert k8s_instance.pod_reason_identifies_cause(
            'pod not ready (PodFailed); OOMKilled (exit code 137)')

    def test_bare_termination_fallback_does_not_identify_a_cause(self):
        assert not k8s_instance.pod_reason_identifies_cause(
            'Terminated unexpectedly.\nLast known state: PodFailed.')

    def test_termination_with_container_errors_identifies_a_cause(self):
        # The fallback is only a *prefix* here -- the cause follows it, so a
        # naive substring test on the fallback would get this backwards.
        assert k8s_instance.pod_reason_identifies_cause(
            'Terminated unexpectedly.\nLast known state: PodFailed.\n'
            'Container errors: OOMKilled (no memory limit set)')

    def test_kubelet_pod_status_reason_identifies_a_cause(self):
        assert k8s_instance.pod_reason_identifies_cause(
            'Evicted: The node was low on resource: memory')

    def test_absent_reason_identifies_nothing(self):
        assert not k8s_instance.pod_reason_identifies_cause(None)
        assert not k8s_instance.pod_reason_identifies_cause('')
