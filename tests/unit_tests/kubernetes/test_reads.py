"""Tests for sky.provision.kubernetes.reads."""
# pylint: disable=redefined-outer-name
from concurrent import futures
import io
import json
import threading
from unittest import mock
from urllib import parse

import pytest

from sky import exceptions
from sky.adaptors import kubernetes
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.utils import plugin_extensions
from sky.utils.plugin_extensions import cluster_state_source

_POD_LIST = {
    'kind': 'PodList',
    'apiVersion': 'v1',
    'metadata': {
        'resourceVersion': '42'
    },
    'items': [{
        'metadata': {
            'name': 'a',
            'namespace': 'ns'
        },
        'spec': {
            'priority': 1.5
        }
    }, {
        'metadata': {
            'name': 'b',
            'namespace': 'ns'
        }
    }],
}


class _Response(io.BytesIO):
    """A urllib3 response read with _preload_content=False."""

    @property
    def data(self):
        return self.read()

    def release_conn(self):
        pass


class _ApiClient:
    """Answers GETs with the given bodies or exceptions, in order."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []
        self.contexts = []

    def call_api(self, path, method, **kwargs):
        self.calls.append((path, method, kwargs))
        answer = self.answers.pop(0) if len(self.answers) > 1 else (
            self.answers[0])
        if isinstance(answer, Exception):
            raise answer
        return _Response(json.dumps(answer).encode())


def _api_error(status):
    return kubernetes.api_exception()(status=status, reason='test')


@pytest.fixture
def api(monkeypatch):
    """Installs a fake API client; returns a function that sets its answers."""
    clients = {}

    def install(*answers):
        clients['client'] = _ApiClient(*answers)
        return clients['client']

    def api_client(context=None):
        clients['client'].contexts.append(context)
        return clients['client']

    monkeypatch.setattr(reads.kubernetes, 'api_client', api_client)
    monkeypatch.setattr(kubernetes_utils, '_CONTEXT_UNREACHABLE_CHECKS', [])
    monkeypatch.setattr(kubernetes_utils, '_CONTEXT_CALL_OBSERVERS', [])
    monkeypatch.setattr(plugin_extensions.ClusterStateSource, '_provider_func',
                        None)
    return install


@pytest.fixture
def metrics(monkeypatch):
    recorded = mock.Mock()
    monkeypatch.setattr(reads, 'metrics_utils', recorded)
    return recorded


@pytest.mark.parametrize('resource,namespace,name,path', [
    (reads.NODES, None, None, '/api/v1/nodes'),
    (reads.NODES, None, 'n1', '/api/v1/nodes/n1'),
    (reads.PODS, None, None, '/api/v1/pods'),
    (reads.PODS, 'ns', None, '/api/v1/namespaces/ns/pods'),
    (reads.PODS, 'ns', 'p', '/api/v1/namespaces/ns/pods/p'),
    (reads.Resource('kueue.x-k8s.io', 'v1beta2', 'localqueues', True), 'ns',
     None, '/apis/kueue.x-k8s.io/v1beta2/namespaces/ns/localqueues'),
])
def test_resource_path(resource, namespace, name, path):
    assert resource.path(namespace, name) == path


def test_list_reads_the_api_server_without_a_source(api, metrics):
    client = api(_POD_LIST)

    result = reads.list_objects('ctx',
                                reads.PODS,
                                namespace='ns',
                                label_selector='app=web',
                                field_selector='status.phase=Running')

    assert result.items == _POD_LIST['items']
    assert result.resource_version == '42'
    assert result.source == reads.SOURCE_DIRECT
    assert result.staleness_seconds == 0
    assert result.reason == reads.REASON_NO_SOURCE
    path, method, kwargs = client.calls[0]
    assert (path, method) == ('/api/v1/namespaces/ns/pods', 'GET')
    assert kwargs['query_params'] == [('labelSelector', 'app=web'),
                                      ('fieldSelector', 'status.phase=Running')]
    assert kwargs['_preload_content'] is False
    assert kwargs['_request_timeout'] == kubernetes.API_TIMEOUT
    metrics.count_kube_read.assert_called_once_with('ctx', 'pods',
                                                    reads.SOURCE_DIRECT,
                                                    reads.REASON_NO_SOURCE)
    metrics.observe_kube_read_api_call.assert_called_once_with(
        'pods', 'ok', mock.ANY)


def test_cached_read_is_served_by_the_source(api, metrics):
    client = api(_POD_LIST)
    queries = []

    def provider(query):
        queries.append(query)
        return plugin_extensions.CachedObjects(items=[{
            'metadata': {
                'name': 'cached'
            }
        }],
                                               resource_version='7',
                                               staleness_seconds=12.5)

    plugin_extensions.ClusterStateSource.register(provider)

    result = reads.list_objects('ctx',
                                reads.PODS,
                                namespace='ns',
                                label_selector='app=web',
                                consistency=reads.Cached(max_age=30))

    assert result.items == [{'metadata': {'name': 'cached'}}]
    assert result.resource_version == '7'
    assert result.source == reads.SOURCE_CACHE
    assert result.staleness_seconds == 12.5
    assert result.reason is None
    assert not client.calls
    assert queries == [
        plugin_extensions.ObjectQuery(context='ctx',
                                      group='',
                                      version='v1',
                                      resource='pods',
                                      namespace='ns',
                                      name=None,
                                      label_selector='app=web',
                                      field_selector=None,
                                      max_staleness_seconds=30)
    ]
    metrics.count_kube_read.assert_called_once_with('ctx', 'pods',
                                                    reads.SOURCE_CACHE, '')
    metrics.observe_kube_read_staleness.assert_called_once_with('pods', 12.5)


def test_cached_reads_share_in_flight_source_calls(api, monkeypatch):
    api(_POD_LIST)
    plugin_extensions.ClusterStateSource.register(
        lambda query: plugin_extensions.CachedObjects(
            items=[], resource_version='1', staleness_seconds=0))
    keys = []
    in_flight = reads._IN_FLIGHT  # pylint: disable=protected-access

    class _Recording:

        def do(self, key, fn):
            keys.append(key)
            return in_flight.do(key, fn)

    monkeypatch.setattr(reads, '_IN_FLIGHT', _Recording())

    result = reads.list_objects('ctx', reads.PODS, namespace='ns')

    assert result.source == reads.SOURCE_CACHE
    assert keys == [
        plugin_extensions.ObjectQuery(context='ctx',
                                      group='',
                                      version='v1',
                                      resource='pods',
                                      namespace='ns',
                                      name=None,
                                      label_selector=None,
                                      field_selector=None,
                                      max_staleness_seconds=60)
    ]


def test_default_consistency_accepts_a_minute_of_watch_failure(api):
    api(_POD_LIST)
    queries = []
    plugin_extensions.ClusterStateSource.register(lambda query: queries.append(
        query) or plugin_extensions.Refusal(cluster_state_source.WATCH_FAILING))

    reads.list_objects('ctx', reads.NODES)

    assert queries[0].max_staleness_seconds == 60


@pytest.mark.parametrize('reason', [
    cluster_state_source.CONTEXT_NOT_REGISTERED,
    cluster_state_source.RESOURCE_NOT_CACHED,
    cluster_state_source.UNSUPPORTED_SELECTOR,
    cluster_state_source.WATCH_FAILING,
    cluster_state_source.ERROR,
])
def test_refused_read_goes_to_the_api_server(api, metrics, reason):
    client = api(_POD_LIST)
    plugin_extensions.ClusterStateSource.register(
        lambda query: plugin_extensions.Refusal(reason, 'details'))

    result = reads.list_objects('ctx', reads.PODS)

    assert result.source == reads.SOURCE_DIRECT
    assert result.reason == reason
    assert len(result.items) == 2
    assert len(client.calls) == 1
    metrics.count_kube_read.assert_called_once_with('ctx', 'pods',
                                                    reads.SOURCE_DIRECT, reason)


def test_failing_source_counts_as_an_error_refusal(api):
    api(_POD_LIST)

    def provider(query):
        raise RuntimeError('boom')

    plugin_extensions.ClusterStateSource.register(provider)

    result = reads.list_objects('ctx', reads.PODS)

    assert result.source == reads.SOURCE_DIRECT
    assert result.reason == cluster_state_source.ERROR


def test_fresh_read_does_not_ask_the_source(api):
    client = api(_POD_LIST)
    provider = mock.Mock()
    plugin_extensions.ClusterStateSource.register(provider)

    result = reads.list_objects('ctx', reads.PODS, consistency=reads.FRESH)

    provider.assert_not_called()
    assert result.reason == reads.REASON_FRESH
    assert len(client.calls) == 1


def test_get_object(api):
    pod = {'metadata': {'name': 'p', 'namespace': 'ns', 'resourceVersion': '9'}}
    client = api(pod)

    result = reads.get_object('ctx', reads.PODS, 'p', namespace='ns')

    assert result.items == [pod]
    assert result.resource_version == '9'
    assert client.calls[0][0] == '/api/v1/namespaces/ns/pods/p'


def test_get_missing_object_returns_no_items(api, metrics):
    api(_api_error(404))

    result = reads.get_object('ctx', reads.NODES, 'gone')

    assert not result.items
    assert result.resource_version == ''
    metrics.observe_kube_read_api_call.assert_called_once_with(
        'nodes', 'ok', mock.ANY)


def test_get_from_the_source_passes_the_name(api):
    api(_POD_LIST)
    queries = []

    def provider(query):
        queries.append(query)
        return plugin_extensions.CachedObjects(items=[],
                                               resource_version='42',
                                               staleness_seconds=0)

    plugin_extensions.ClusterStateSource.register(provider)

    result = reads.get_object('ctx', reads.PODS, 'p', namespace='ns')

    assert not result.items
    assert result.resource_version == ''
    assert result.source == reads.SOURCE_CACHE
    assert (queries[0].namespace, queries[0].name) == ('ns', 'p')


def test_get_from_the_source_reports_the_object_version(api):
    api(_POD_LIST)
    node = {'metadata': {'name': 'n1', 'resourceVersion': '7'}}
    plugin_extensions.ClusterStateSource.register(
        lambda query: plugin_extensions.CachedObjects(
            items=[node], resource_version='42', staleness_seconds=0))

    result = reads.get_object('ctx', reads.NODES, 'n1')

    assert result.items == [node]
    assert result.resource_version == '7'


def test_unnamed_context_reads_the_default_api_server(api, metrics):
    client = api(_POD_LIST)
    provider = mock.Mock()
    plugin_extensions.ClusterStateSource.register(provider)

    result = reads.list_objects(None, reads.PODS)

    provider.assert_not_called()
    assert client.contexts == [None]
    assert result.reason == reads.REASON_UNNAMED_CONTEXT
    metrics.count_kube_read.assert_called_once_with(
        '', 'pods', reads.SOURCE_DIRECT, reads.REASON_UNNAMED_CONTEXT)


def test_list_of_an_unserved_resource_raises(api):
    api(_api_error(404))
    queues = reads.Resource('kueue.x-k8s.io', 'v1beta2', 'localqueues', True)

    with pytest.raises(exceptions.KubernetesResourceNotServedError):
        reads.list_objects('ctx', queues)


def test_core_list_404_reports_the_status(api):
    api(_api_error(404))

    with pytest.raises(exceptions.KubeAPIUnreachableError) as raised:
        reads.list_objects('ctx', reads.PODS, namespace='ns')

    assert reads.http_status(raised.value) == 404


def test_list_of_a_core_resource_answering_404_is_unreachable(api):
    api(_api_error(404))

    with pytest.raises(exceptions.KubeAPIUnreachableError):
        reads.list_objects('ctx', reads.NODES)


def test_api_errors_name_the_resource(api, monkeypatch):
    monkeypatch.setattr(kubernetes_utils.time, 'sleep', lambda seconds: None)
    api(_api_error(500))

    with pytest.raises(exceptions.KubeAPIUnreachableError,
                       match='(?s)node info.*kubectl get nodes --context ctx'):
        reads.list_objects('ctx', reads.NODES)


def test_a_body_cut_off_mid_read_is_retried(api, monkeypatch):
    monkeypatch.setattr(kubernetes_utils.time, 'sleep', lambda seconds: None)
    client = api(_POD_LIST)

    class _CutOff(_Response):

        def read(self, *args, **kwargs):
            raise kubernetes.urllib3.exceptions.ProtocolError(
                'Connection broken')

    calls = []

    def call_api(path, method, **kwargs):
        del method, kwargs
        calls.append(path)
        return _CutOff(b'')

    monkeypatch.setattr(client, 'call_api', call_api)

    with pytest.raises(exceptions.KubeAPIUnreachableError):
        reads.list_objects('ctx', reads.PODS)
    assert len(calls) == kubernetes_utils.DEFAULT_MAX_RETRIES


def test_an_interrupted_attempt_is_observed_as_failed(api, monkeypatch):
    client = api(_POD_LIST)
    observed = []
    kubernetes_utils.register_context_call_observer(
        lambda context, error, duration: observed.append(error))
    monkeypatch.setattr(client, 'call_api',
                        mock.Mock(side_effect=KeyboardInterrupt))

    with pytest.raises(KeyboardInterrupt):
        reads.list_objects('ctx', reads.PODS)
    assert isinstance(observed[0], KeyboardInterrupt)


def test_reads_under_different_kubeconfigs_are_not_shared(api, monkeypatch):
    api(_POD_LIST)
    keys = []
    in_flight = reads._IN_FLIGHT  # pylint: disable=protected-access

    class _Recording:

        def do(self, key, fn, copy_result=None):
            keys.append(key)
            return in_flight.do(key, fn, copy_result)

    monkeypatch.setattr(reads, '_IN_FLIGHT', _Recording())
    for kubeconfig in ('/a/config', '/b/config'):
        monkeypatch.setenv('KUBECONFIG', kubeconfig)
        reads.list_objects('ctx', reads.PODS, consistency=reads.FRESH)

    assert keys[0] != keys[1]


def test_namespace_rules(api):
    api(_POD_LIST)
    with pytest.raises(ValueError):
        reads.list_objects('ctx', reads.NODES, namespace='ns')
    with pytest.raises(ValueError):
        reads.get_object('ctx', reads.PODS, 'p')


def test_known_unreachable_context_fails_fast(api):
    client = api(_POD_LIST)
    observer = mock.Mock()
    kubernetes_utils.register_context_call_observer(observer)
    kubernetes_utils.register_context_unreachable_check(
        lambda context: 'agent disconnected' if context == 'down' else None)

    with pytest.raises(exceptions.KubeAPIUnreachableError,
                       match='agent disconnected'):
        reads.list_objects('down', reads.PODS)

    assert not client.calls
    observer.assert_not_called()


def test_context_call_observer_sees_every_attempt(api, monkeypatch):
    server_error = _api_error(500)
    api(server_error, _POD_LIST)
    monkeypatch.setattr(kubernetes_utils.time, 'sleep', lambda seconds: None)
    observer = mock.Mock()
    kubernetes_utils.register_context_call_observer(observer)
    kubernetes_utils.register_context_call_observer(observer)

    reads.list_objects('ctx', reads.PODS)

    assert [c.args[:2] for c in observer.call_args_list] == [('ctx',
                                                              server_error),
                                                             ('ctx', None)]


def test_forbidden_read_raises_unreachable(api):
    api(_api_error(403))

    with pytest.raises(exceptions.KubeAPIUnreachableError):
        reads.list_objects('ctx', reads.PODS)


def test_failing_observer_does_not_fail_the_read(api):
    api(_POD_LIST)

    def observer(context, error, duration):
        raise RuntimeError('boom')

    kubernetes_utils.register_context_call_observer(observer)

    assert len(reads.list_objects('ctx', reads.PODS).items) == 2


def test_in_flight_shares_one_call(monkeypatch):
    in_flight = reads._InFlight()  # pylint: disable=protected-access
    entered = threading.Event()
    follower_waiting = threading.Event()
    release = threading.Event()
    calls = []

    class _Future(futures.Future):

        def result(self, timeout=None):
            follower_waiting.set()
            return super().result(timeout)

    monkeypatch.setattr(reads, 'futures', mock.Mock(Future=_Future))

    def fn():
        calls.append(1)
        entered.set()
        release.wait(timeout=10)
        return 'body'

    results = []
    leader = threading.Thread(
        target=lambda: results.append(in_flight.do('key', fn)))
    leader.start()
    assert entered.wait(timeout=10)
    follower = threading.Thread(
        target=lambda: results.append(in_flight.do('key', fn)))
    follower.start()
    assert follower_waiting.wait(timeout=10)
    release.set()
    leader.join(timeout=10)
    follower.join(timeout=10)

    assert calls == [1]
    assert results == ['body', 'body']
    assert in_flight.do('key', lambda: 'next') == 'next'


def test_in_flight_shares_the_error():
    in_flight = reads._InFlight()  # pylint: disable=protected-access

    def fn():
        raise RuntimeError('boom')

    with pytest.raises(RuntimeError, match='boom'):
        in_flight.do('key', fn)
    assert in_flight.do('key', lambda: 'next') == 'next'


def test_limit_and_timeout_reach_the_api_server(api):
    client = api(_POD_LIST)

    reads.list_objects('ctx',
                       reads.PODS,
                       namespace='ns',
                       consistency=reads.FRESH,
                       timeout=(5, 30),
                       limit=1)

    _, _, kwargs = client.calls[0]
    assert kwargs['query_params'] == [('limit', '1')]
    assert kwargs['_request_timeout'] == (5, 30)


def test_cached_list_is_cut_to_the_limit(api):
    client = api(_POD_LIST)
    plugin_extensions.ClusterStateSource.register(
        lambda query: plugin_extensions.CachedObjects(items=[{
            'metadata': {
                'name': name
            }
        } for name in 'abc'],
                                                      resource_version='7',
                                                      staleness_seconds=0))

    result = reads.list_objects('ctx', reads.PODS, limit=2)

    assert [item['metadata']['name'] for item in result.items] == ['a', 'b']
    assert not client.calls


@pytest.mark.parametrize('answer,status', [
    (_api_error(403), 403),
    (_api_error(500), 500),
    (kubernetes.max_retry_error()(None, '/api/v1/pods'), None),
])
def test_http_status_of_a_failed_read(api, answer, status):
    api(answer)

    with pytest.raises(exceptions.KubeAPIUnreachableError) as raised:
        reads.list_objects('ctx', reads.PODS, attempts=1)

    assert reads.http_status(raised.value) == status


def test_http_status_of_a_known_unreachable_context(api):
    api(_POD_LIST)
    kubernetes_utils.register_context_unreachable_check(lambda context: 'down')

    with pytest.raises(exceptions.KubeAPIUnreachableError) as raised:
        reads.list_objects('ctx', reads.PODS)

    assert reads.http_status(raised.value) is None


def test_subresource_is_read_from_the_api_server(api, metrics):
    client = api({'metadata': {'name': 'd', 'resourceVersion': '3'}})
    queries = []
    plugin_extensions.ClusterStateSource.register(queries.append)

    result = reads.get_object('ctx',
                              reads.DEPLOYMENTS,
                              'd',
                              namespace='ns',
                              subresource='status')

    assert result.reason == reads.REASON_SUBRESOURCE
    assert not queries
    path, _, _ = client.calls[0]
    assert path == '/apis/apps/v1/namespaces/ns/deployments/d/status'


def test_object_converter_rejects_an_unknown_model():
    with pytest.raises(ValueError, match='V1Event'):
        kubernetes_utils.k8s_object_converter('V1Event')


def test_object_converter_is_shared_per_type():
    convert = kubernetes_utils.k8s_object_converter('V1ConfigMap')

    config_map = convert({'metadata': {'name': 'cm'}, 'data': {'k': 'v'}})

    assert convert is kubernetes_utils.k8s_object_converter('V1ConfigMap')
    assert (config_map.metadata.name, config_map.data) == ('cm', {'k': 'v'})


_TYPED_POD_LIST = {
    'metadata': {
        'resourceVersion': '42'
    },
    'items': [{
        'metadata': {
            'name': 'a',
            'namespace': 'ns'
        },
        'spec': {
            'containers': [{
                'name': 'c'
            }],
            'priority': 1
        }
    }, {
        'metadata': {
            'name': 'b',
            'namespace': 'ns'
        }
    }],
}


def _cache(*items, resource_version='7'):
    plugin_extensions.ClusterStateSource.register(
        lambda query: plugin_extensions.CachedObjects(items=list(items),
                                                      resource_version=
                                                      resource_version,
                                                      staleness_seconds=0))


def _not_found_body(message):
    error = _api_error(404)
    error.body = json.dumps({'kind': 'Status', 'message': message})
    return error


def test_read_api_lists_like_the_client(api):
    client = api(_TYPED_POD_LIST)

    pods = reads.core_api('ctx', consistency=reads.FRESH).list_namespaced_pod(
        'ns',
        label_selector='app=web',
        field_selector='spec.nodeName=n',
        limit=5)

    assert isinstance(pods, kubernetes.kubernetes.client.V1PodList)
    assert [pod.metadata.name for pod in pods.items] == ['a', 'b']
    assert pods.items[0].spec.priority == 1
    assert pods.metadata.resource_version == '42'
    path, _, kwargs = client.calls[0]
    assert path == '/api/v1/namespaces/ns/pods'
    assert kwargs['query_params'] == [('labelSelector', 'app=web'),
                                      ('fieldSelector', 'spec.nodeName=n'),
                                      ('limit', '5')]
    assert kwargs['_request_timeout'] == reads.LONG_READ_TIMEOUT


@pytest.mark.parametrize('read,path', [
    (lambda core: core.list_pod_for_all_namespaces(), '/api/v1/pods'),
    (lambda core: core.list_node(), '/api/v1/nodes'),
])
def test_read_api_lists_every_namespace_and_cluster_scope(api, read, path):
    client = api(_TYPED_POD_LIST)

    read(reads.core_api('ctx', consistency=reads.FRESH))

    assert client.calls[0][0] == path


def test_read_api_reads_one_object(api):
    # v37 client models require a Deployment's spec, which the API server
    # always returns.
    client = api({
        'metadata': {
            'name': 'd',
            'resourceVersion': '3'
        },
        'spec': {
            'selector': {},
            'template': {}
        }
    })

    deployment = reads.apps_api(
        'ctx', consistency=reads.FRESH).read_namespaced_deployment_status(
            'd', 'ns', _request_timeout=9)

    assert isinstance(deployment, kubernetes.kubernetes.client.V1Deployment)
    assert deployment.metadata.name == 'd'
    path, _, kwargs = client.calls[0]
    assert path == '/apis/apps/v1/namespaces/ns/deployments/d/status'
    assert kwargs['_request_timeout'] == 9


def test_read_api_defaults_to_the_long_read_timeout(api):
    client = api({'metadata': {'name': 'n'}})

    reads.core_api('ctx', consistency=reads.FRESH).read_node('n')

    assert client.calls[0][0] == '/api/v1/nodes/n'
    assert client.calls[0][2]['_request_timeout'] == reads.LONG_READ_TIMEOUT


def test_read_api_raises_the_api_servers_404(api):
    error = _not_found_body('pods "p" not found')
    api(error)

    with pytest.raises(kubernetes.api_exception()) as raised:
        reads.core_api('ctx',
                       consistency=reads.FRESH).read_namespaced_pod('p', 'ns')

    assert raised.value is error


def test_read_api_raises_404_for_an_object_the_cache_lacks(api):
    client = api(_POD_LIST)
    _cache()

    with pytest.raises(kubernetes.api_exception()) as raised:
        reads.core_api('ctx',
                       consistency=reads.CACHED).read_namespaced_pod('p', 'ns')

    assert raised.value.status == 404
    status = json.loads(raised.value.body)
    assert (status['reason'], status['details']['name']) == ('NotFound', 'p')
    assert not client.calls


def test_read_api_converts_cached_objects(api):
    api(_POD_LIST)
    _cache({'metadata': {'name': 'cached'}})

    pods = reads.core_api('ctx',
                          consistency=reads.CACHED).list_namespaced_pod('ns')

    assert [pod.metadata.name for pod in pods.items] == ['cached']
    assert pods.metadata.resource_version == '7'


@pytest.mark.parametrize('status', [403, 500])
def test_read_api_raises_what_the_api_server_answered(api, status):
    error = _api_error(status)
    client = api(error)

    with pytest.raises(kubernetes.api_exception()) as raised:
        reads.core_api('ctx', consistency=reads.FRESH).list_node()

    assert raised.value is error
    assert len(client.calls) == 1


def test_read_api_raises_the_transport_error(api):
    error = kubernetes.max_retry_error()(None, '/api/v1/nodes', reason='down')
    api(error)

    with pytest.raises(kubernetes.max_retry_error()) as raised:
        reads.core_api('ctx', consistency=reads.FRESH).list_node()

    assert raised.value is error


def test_read_api_fails_fast_on_a_known_unreachable_context(api):
    client = api(_POD_LIST)
    kubernetes_utils.register_context_unreachable_check(
        lambda context: 'agent disconnected')

    with pytest.raises(exceptions.KubeAPIUnreachableError):
        reads.core_api('ctx', consistency=reads.FRESH).list_node()

    assert not client.calls


@pytest.mark.parametrize('method', [
    'list_pod', 'read_node_for_all_namespaces', 'list_namespaced_node',
    'read_namespaced_node', 'read_pod', 'create_namespaced_pod',
    'list_namespaced_pod_for_all_namespaces', 'list_namespaced_widget',
    '_kinds_cache', 'read_namespaced_limit_range_status'
])
def test_read_api_has_only_the_clients_reads(method):
    with pytest.raises(AttributeError):
        getattr(reads.core_api('ctx', consistency=reads.FRESH), method)


def test_read_api_rejects_arguments_it_does_not_apply(api):
    api(_POD_LIST)

    with pytest.raises(TypeError, match='watch'):
        reads.core_api('ctx', consistency=reads.FRESH).list_node(watch=True)


def test_custom_objects_read_api_returns_json(api):
    client = api({
        'metadata': {
            'resourceVersion': '5'
        },
        'items': [{
            'metadata': {
                'name': 'q'
            }
        }]
    })

    queues = reads.custom_objects_api(
        'ctx', consistency=reads.FRESH).list_namespaced_custom_object(
            'kueue.x-k8s.io', 'v1beta1', 'ns', 'localqueues')

    assert queues == {
        'apiVersion': 'kueue.x-k8s.io/v1beta1',
        'items': [{
            'metadata': {
                'name': 'q'
            }
        }],
        'metadata': {
            'resourceVersion': '5'
        },
    }
    assert client.calls[0][0] == (
        '/apis/kueue.x-k8s.io/v1beta1/namespaces/ns/localqueues')


def test_custom_objects_read_api_gets_one_object(api):
    client = api({'metadata': {'name': 'cq'}})

    queue = reads.custom_objects_api(
        'ctx', consistency=reads.FRESH).get_cluster_custom_object(
            'kueue.x-k8s.io', 'v1beta1', 'clusterqueues', 'cq')

    assert queue == {'metadata': {'name': 'cq'}}
    assert client.calls[0][0] == (
        '/apis/kueue.x-k8s.io/v1beta1/clusterqueues/cq')


def test_custom_objects_read_api_raises_404_for_an_unserved_type(api):
    error = _not_found_body('the server could not find the requested resource')
    api(error)

    with pytest.raises(kubernetes.api_exception()) as raised:
        reads.custom_objects_api(
            'ctx', consistency=reads.FRESH).list_cluster_custom_object(
                'kueue.x-k8s.io', 'v1beta1', 'clusterqueues')

    assert raised.value is error


def test_custom_objects_read_api_copies_cached_objects(api):
    api(_POD_LIST)
    cached = {'metadata': {'name': 'cq', 'labels': {'a': 'b'}}}
    _cache(cached)

    queues = reads.custom_objects_api(
        'ctx', consistency=reads.CACHED).list_cluster_custom_object(
            'kueue.x-k8s.io', 'v1beta1', 'clusterqueues')
    queues['items'][0]['metadata']['labels']['a'] = 'changed'

    assert cached['metadata']['labels'] == {'a': 'b'}


def test_in_flight_gives_each_follower_its_own_copy(monkeypatch):
    # pylint: disable=protected-access
    in_flight = reads._InFlight()
    entered = threading.Event()
    follower_waiting = threading.Event()
    release = threading.Event()

    class _Future(futures.Future):

        def result(self, timeout=None):
            follower_waiting.set()
            return super().result(timeout)

    monkeypatch.setattr(reads, 'futures', mock.Mock(Future=_Future))

    def fn():
        entered.set()
        release.wait(timeout=10)
        return ([{'name': 'a'}], '1', '')

    def run(role):
        results[role] = in_flight.do('key', fn, copy_result=reads._copy_items)

    results = {}
    leader = threading.Thread(target=run, args=('leader',))
    leader.start()
    assert entered.wait(timeout=10)
    follower = threading.Thread(target=run, args=('follower',))
    follower.start()
    assert follower_waiting.wait(timeout=10)
    release.set()
    leader.join(timeout=10)
    follower.join(timeout=10)

    assert results['leader'] == results['follower'] == ([{
        'name': 'a'
    }], '1', '')
    assert results['leader'][0][0] is not results['follower'][0][0]


def test_every_read_api_model_exists():
    models = kubernetes.kubernetes.client.models
    # pylint: disable=protected-access
    tables = [
        reads._CORE_KINDS, reads._APPS_KINDS, reads._BATCH_KINDS,
        reads._POLICY_KINDS, reads._AUTOSCALING_KINDS, reads._NETWORKING_KINDS,
        reads._STORAGE_KINDS, reads._NODE_KINDS, reads._AUTH_KINDS,
        reads._DISCOVERY_KINDS, reads._APIEXTENSIONS_KINDS,
        reads._SCHEDULING_KINDS
    ]
    for table in tables:
        for kind in table.values():
            assert hasattr(models, kind.model), kind.model
            assert hasattr(models, f'{kind.model}List'), kind.model


def test_read_api_pages_through_the_api_server(api):
    first = dict(_TYPED_POD_LIST,
                 metadata={
                     'resourceVersion': '42',
                     'continue': 'next'
                 })
    client = api(first, _TYPED_POD_LIST)
    queries = []
    plugin_extensions.ClusterStateSource.register(queries.append)
    core = reads.core_api('ctx', consistency=reads.CACHED)

    page = core.list_pod_for_all_namespaces(limit=2, _continue='start')
    last = core.list_pod_for_all_namespaces(limit=2,
                                            _continue=page.metadata._continue)

    assert page.metadata._continue == 'next'
    assert last.metadata._continue is None
    assert [kwargs['query_params'] for _, _, kwargs in client.calls] == [
        [('limit', '2'), ('continue', 'start')],
        [('limit', '2'), ('continue', 'next')],
    ]
    assert not queries


def test_custom_objects_read_api_returns_the_continue_token(api):
    api({'metadata': {'resourceVersion': '5', 'continue': 'next'}, 'items': []})

    queues = reads.custom_objects_api(
        'ctx',
        consistency=reads.FRESH).list_cluster_custom_object('kueue.x-k8s.io',
                                                            'v1beta1',
                                                            'clusterqueues',
                                                            limit=1)

    assert queues['metadata'] == {'resourceVersion': '5', 'continue': 'next'}


def test_read_api_starts_paging_at_the_api_server(api):
    client = api(
        dict(_TYPED_POD_LIST,
             metadata={
                 'resourceVersion': '42',
                 'continue': 'next'
             }))

    page = reads.core_api(
        'ctx', consistency=reads.FRESH).list_pod_for_all_namespaces(limit=2)

    assert page.metadata._continue == 'next'
    assert client.calls[0][2]['query_params'] == [('limit', '2')]


def test_in_flight_settles_followers_when_a_copy_fails(monkeypatch):
    # pylint: disable=protected-access
    in_flight = reads._InFlight()
    entered = threading.Event()
    follower_waiting = threading.Event()
    release = threading.Event()

    class _Future(futures.Future):

        def result(self, timeout=None):
            follower_waiting.set()
            return super().result(timeout)

    monkeypatch.setattr(reads, 'futures', mock.Mock(Future=_Future))

    def fn():
        entered.set()
        release.wait(timeout=10)
        return 'result'

    def copy_result(result):
        raise RuntimeError('cannot copy')

    errors = {}

    def run(role):
        try:
            in_flight.do('key', fn, copy_result=copy_result)
        except RuntimeError as e:
            errors[role] = e

    leader = threading.Thread(target=run, args=('leader',))
    leader.start()
    assert entered.wait(timeout=10)
    follower = threading.Thread(target=run, args=('follower',))
    follower.start()
    assert follower_waiting.wait(timeout=10)
    release.set()
    leader.join(timeout=10)
    follower.join(timeout=10)

    assert not follower.is_alive()
    assert set(errors) == {'leader', 'follower'}


class _PoolManager:
    """Stands in for urllib3 under a real ApiClient: answers each request with
    the given status and body, and records the request."""

    def __init__(self, status, body):
        self.status = status
        self.body = body
        self.requests = []
        self.responses = []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        response = kubernetes.urllib3.HTTPResponse(
            body=io.BytesIO(json.dumps(self.body).encode()),
            status=self.status,
            reason='test',
            headers={'Content-Type': 'application/json'},
            preload_content=False)
        response.release_conn = mock.Mock()
        self.responses.append(response)
        return response


@pytest.fixture
def real_api(api, monkeypatch):
    """Sends reads through the installed client's ApiClient, stubbing only the
    urllib3 layer, so a change in how the client sends requests fails here.

    Returns a function that sets the status and body every request gets.
    """
    api(None)  # Only for the fixture's other patches.
    client = kubernetes.kubernetes.client.ApiClient(
        kubernetes.kubernetes.client.Configuration())
    monkeypatch.setattr(reads.kubernetes,
                        'api_client',
                        lambda context=None: client)

    def install(status, body):
        client.rest_client.pool_manager = _PoolManager(status, body)
        return client.rest_client.pool_manager

    return install


def _sent_query(url, kwargs):
    """The query parameters of a request, wherever the client put them."""
    sent = parse.parse_qsl(parse.urlsplit(url).query)
    # Clients before v37 pass the query to urllib3 separately.
    sent.extend(kwargs.get('fields') or [])
    return sent


def test_real_client_list(real_api):
    pool = real_api(200, _POD_LIST)

    result = reads.list_objects('ctx',
                                reads.PODS,
                                namespace='ns',
                                label_selector='app=web')

    assert result.items == _POD_LIST['items']
    assert result.resource_version == '42'
    method, url, kwargs = pool.requests[0]
    assert method == 'GET'
    assert parse.urlsplit(url).path == '/api/v1/namespaces/ns/pods'
    assert _sent_query(url, kwargs) == [('labelSelector', 'app=web')]
    assert kwargs['headers']['Accept'] == 'application/json'
    assert kwargs['preload_content'] is False
    pool.responses[0].release_conn.assert_called_once()


def test_real_client_404_raises_the_api_servers_error(real_api):
    status = {'kind': 'Status', 'message': 'pods "p" not found'}
    real_api(404, status)

    assert not reads.get_object('ctx', reads.PODS, 'p', namespace='ns').items
    with pytest.raises(kubernetes.api_exception()) as raised:
        reads.core_api('ctx',
                       consistency=reads.FRESH).read_namespaced_pod('p', 'ns')

    assert raised.value.status == 404
    assert json.loads(raised.value.body) == status


def test_real_client_error_status(real_api):
    real_api(500, {'kind': 'Status', 'message': 'boom'})

    with pytest.raises(exceptions.KubeAPIUnreachableError) as raised:
        reads.list_objects('ctx', reads.PODS, attempts=1)

    assert reads.http_status(raised.value) == 500
