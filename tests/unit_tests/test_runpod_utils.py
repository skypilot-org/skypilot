"""Unit tests for sky.provision.runpod.utils."""
from unittest import mock

from sky.provision.runpod import utils

# A RUNNING pod as returned by the v2 API with its port mappings missing.
_V2_POD_WITHOUT_PORTS = {
    'id': 'b811mqyg4mutl2',
    'name': 'tml-serve-f7495664-head',
    'status': 'RUNNING',
    'gpu': {
        'vcpuCount': 9
    },
    'ssh': {
        'direct': None,
        'proxy': {
            'host': 'ssh.runpod.io',
            'port': 22
        }
    },
    'runtime': {
        'ports': None
    },
}

# The same pod's ports as reported by the GraphQL API.
_GRAPHQL_POD = {
    'id': 'b811mqyg4mutl2',
    'runtime': {
        'ports': [
            {
                'ip': '63.141.33.138',
                'isIpPublic': True,
                'privatePort': 22,
                'publicPort': 22084,
                'type': 'tcp'
            },
            {
                'ip': '100.65.40.240',
                'isIpPublic': False,
                'privatePort': 6380,
                'publicPort': 60138,
                'type': 'http'
            },
            {
                'ip': '63.141.33.138',
                'isIpPublic': True,
                'privatePort': 8000,
                'publicPort': 22085,
                'type': 'tcp'
            },
        ]
    },
}


def _mock_sdk(run_graphql_query):
    return mock.patch.object(utils, '_run_graphql_query', run_graphql_query)


def test_parse_pod_falls_back_to_graphql_ports():
    query = mock.MagicMock(return_value={'data': {'pod': _GRAPHQL_POD}})
    with _mock_sdk(query):
        info = utils._parse_pod(_V2_POD_WITHOUT_PORTS)
    query.assert_called_once()
    assert 'podId: "b811mqyg4mutl2"' in query.call_args[0][0]
    assert info['external_ip'] == '63.141.33.138'
    assert info['ssh_port'] == 22084
    # Only public TCP ports are endpoints; the private HTTP port is skipped.
    assert info['port2endpoint'] == {
        22: {
            'host': '63.141.33.138',
            'port': 22084
        },
        8000: {
            'host': '63.141.33.138',
            'port': 22085
        },
    }


def test_parse_pod_uses_v2_ports_without_graphql():
    pod = dict(_V2_POD_WITHOUT_PORTS,
               runtime={
                   'ports': [{
                       'ip': '1.2.3.4',
                       'private': 22,
                       'public': 10022,
                       'type': 'tcp'
                   }]
               })
    query = mock.MagicMock()
    with _mock_sdk(query):
        info = utils._parse_pod(pod)
    query.assert_not_called()
    assert info['external_ip'] == '1.2.3.4'
    assert info['ssh_port'] == 10022


def test_parse_pod_not_running_skips_graphql():
    pod = dict(_V2_POD_WITHOUT_PORTS, status='CREATED')
    query = mock.MagicMock()
    with _mock_sdk(query):
        info = utils._parse_pod(pod)
    query.assert_not_called()
    assert 'external_ip' not in info
    assert info['port2endpoint'] == {}


def test_parse_pod_graphql_failure_keeps_waiting():
    query = mock.MagicMock(side_effect=RuntimeError('network down'))
    with _mock_sdk(query):
        info = utils._parse_pod(_V2_POD_WITHOUT_PORTS)
    assert 'external_ip' not in info
    assert info['port2endpoint'] == {}


def test_parse_pod_graphql_ports_not_assigned_yet():
    query = mock.MagicMock(return_value={'data': {'pod': {'runtime': None}}})
    with _mock_sdk(query):
        info = utils._parse_pod(_V2_POD_WITHOUT_PORTS)
    assert 'external_ip' not in info
    assert info['port2endpoint'] == {}


def test_run_graphql_query_imports_graphql_module(monkeypatch):
    # runpod SDK 2.x only exposes ``runpod.api.graphql`` after an explicit
    # import, and its ``get_pod`` reads the v2 API instead of GraphQL.
    graphql = mock.MagicMock()
    graphql.run_graphql_query.return_value = {'data': {'pod': None}}
    imported = []

    def _import_module(name):
        imported.append(name)
        return graphql

    monkeypatch.setattr(utils.importlib, 'import_module', _import_module)
    monkeypatch.setattr(utils.runpod, '_get_api_key', lambda: 'test-key')
    assert utils._run_graphql_query('query { x }') == {'data': {'pod': None}}
    assert imported == ['runpod.api.graphql']
    graphql.run_graphql_query.assert_called_once_with('query { x }',
                                                      api_key='test-key')
