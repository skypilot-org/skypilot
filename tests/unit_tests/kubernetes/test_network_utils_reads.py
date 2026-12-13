"""Tests for the reads in sky/provision/kubernetes/network_utils.py."""
# pylint: disable=redefined-outer-name
from unittest import mock

import pytest

from sky.adaptors import kubernetes
from sky.provision.kubernetes import network_utils
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils


def _not_found():
    return kubernetes.api_exception()(status=404, reason='Not Found')


def _service(name, namespace='ns', status=None, **spec):
    return kubernetes_utils.k8s_object_converter('V1Service')({
        'metadata': {
            'name': name,
            'namespace': namespace
        },
        'spec': spec,
        'status': status or {
            'loadBalancer': {}
        },
    })


@pytest.fixture
def read_apis(monkeypatch):
    """Mock read APIs; made records (api, context, consistency) of each."""
    apis = mock.Mock(core_api=mock.MagicMock(),
                     networking_api=mock.MagicMock(),
                     made=[])
    for name in ('core_api', 'networking_api'):

        def make(context=None, *, consistency, name=name):
            apis.made.append((name, context, consistency))
            return getattr(apis, name)

        monkeypatch.setattr(reads, name, make)
    return apis


@pytest.mark.parametrize('exists', [False, True])
def test_create_or_replace_service(read_apis, monkeypatch, exists):
    if not exists:
        read_apis.core_api.read_namespaced_service.side_effect = _not_found()
    core = mock.MagicMock()
    monkeypatch.setattr(network_utils.kubernetes, 'core_api',
                        lambda context: core)

    network_utils.create_or_replace_namespaced_service('ns', 'ctx', 'svc',
                                                       {'spec': 1})

    assert core.replace_namespaced_service.called == exists
    assert core.create_namespaced_service.called == (not exists)
    assert read_apis.made == [('core_api', 'ctx', reads.FRESH)]


@pytest.mark.parametrize('exists', [False, True])
def test_create_or_replace_ingress(read_apis, monkeypatch, exists):
    if not exists:
        read_apis.networking_api.read_namespaced_ingress.side_effect = (
            _not_found())
    networking = mock.MagicMock()
    monkeypatch.setattr(network_utils.kubernetes, 'networking_api',
                        lambda context: networking)

    network_utils.create_or_replace_namespaced_ingress('ns', 'ctx', 'ing',
                                                       {'spec': 1})

    assert networking.replace_namespaced_ingress.called == exists
    assert networking.create_namespaced_ingress.called == (not exists)
    assert read_apis.made == [('networking_api', 'ctx', reads.FRESH)]


def test_create_or_replace_service_propagates_read_failure(
        read_apis, monkeypatch):
    read_apis.core_api.read_namespaced_service.side_effect = (
        kubernetes.api_exception()(status=500))
    core = mock.MagicMock()
    monkeypatch.setattr(network_utils.kubernetes, 'core_api',
                        lambda context: core)

    with pytest.raises(kubernetes.api_exception()):
        network_utils.create_or_replace_namespaced_service(
            'ns', 'ctx', 'svc', {})
    core.create_namespaced_service.assert_not_called()


def test_ingress_controller_exists(read_apis):
    nginx = mock.Mock()
    nginx.metadata.name = 'nginx'
    read_apis.networking_api.list_ingress_class.return_value.items = [nginx]

    assert network_utils.ingress_controller_exists('ctx')
    assert not network_utils.ingress_controller_exists('ctx', 'traefik')
    assert read_apis.made[0] == ('networking_api', 'ctx', reads.FRESH)


def test_ingress_external_ip_and_ports(read_apis):
    read_apis.core_api.list_namespaced_service.return_value.items = [
        _service('other', 'ingress-nginx'),
        _service('ingress-nginx-controller',
                 'ingress-nginx',
                 ports=[{
                     'name': 'http',
                     'port': 80,
                     'nodePort': 30080
                 }, {
                     'name': 'https',
                     'port': 443,
                     'nodePort': 30443
                 }])
    ]

    assert network_utils.get_ingress_external_ip_and_ports('ctx') == (
        'localhost', (30080, 30443))
    assert read_apis.made == [('core_api', 'ctx', reads.CACHED)]


def test_ingress_external_ip_without_controller(read_apis):
    read_apis.core_api.list_namespaced_service.return_value.items = []

    assert network_utils.get_ingress_external_ip_and_ports('ctx') == (None,
                                                                      None)


def test_loadbalancer_ip_polls_fresh_until_assigned(read_apis, monkeypatch):
    read_apis.core_api.read_namespaced_service.side_effect = [
        _service('svc'),
        _service('svc',
                 status={'loadBalancer': {
                     'ingress': [{
                         'ip': '1.2.3.4'
                     }]
                 }})
    ]
    monkeypatch.setattr(network_utils.time, 'sleep', lambda seconds: None)

    assert network_utils.get_loadbalancer_ip('ctx', 'ns', 'svc',
                                             timeout=60) == '1.2.3.4'
    assert read_apis.core_api.read_namespaced_service.call_count == 2
    assert read_apis.made == [('core_api', 'ctx', reads.FRESH)]


def test_pod_ip(read_apis):
    pod = read_apis.core_api.read_namespaced_pod.return_value
    pod.status.pod_ip = None
    assert network_utils.get_pod_ip('ctx', 'ns', 'pod') is None
    pod.status.pod_ip = '10.0.0.1'
    assert network_utils.get_pod_ip('ctx', 'ns', 'pod') == '10.0.0.1'
    assert read_apis.made[0] == ('core_api', 'ctx', reads.FRESH)
