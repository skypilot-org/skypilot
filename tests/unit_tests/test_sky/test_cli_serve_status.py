"""Tests for the full replica output flags of ``sky serve status``."""
import re
from unittest import mock

from click.testing import CliRunner
import pytest

from sky.client.cli import command
from sky.serve import serve_state


@pytest.fixture(name='service_record')
def make_service_record():
    return {
        'name': 'my-service',
        'active_versions': [1],
        'uptime': 0,
        'status': serve_state.ServiceStatus.READY,
        'endpoint': 'http://service:8080',
        'policy': 'fixed',
        'requested_resources_str': 'CPU:1',
        'load_balancing_policy': 'round_robin',
        'replica_info': [{
            'replica_id': replica_id,
            'version': 1,
            'endpoint': f'http://replica-{replica_id}:8080',
            'launched_at': 0,
            'status': serve_state.ReplicaStatus.READY,
            'infra': 'mock',
            'resources_str': 'CPU:1',
            'resources_str_full': 'CPU:1',
        } for replica_id in range(1, 12)],
    }


@pytest.fixture(name='serve_request')
def mock_serve_request(service_record):
    with mock.patch.object(command.serve_lib, 'status',
                           return_value='request-id') as status, \
         mock.patch.object(command.sdk, 'get', return_value=[service_record]):
        yield status


@pytest.mark.parametrize('args,show_all', [
    ([], False),
    (['--all'], True),
    (['-a'], True),
    (['--verbose'], True),
    (['-v'], True),
    (['--all', '--verbose'], True),
])
def test_replica_output(args, show_all, serve_request):
    result = CliRunner().invoke(command.serve_status, args)
    assert result.exit_code == 0, result.output
    serve_request.assert_called_once_with(None)
    assert ('http://replica-11:8080' in result.output) == show_all
    assert ('use --all' in result.output) != show_all


@pytest.mark.parametrize('args', [[], ['--all']])
def test_ready_replicas_are_prioritized_before_truncation(
        args, service_record, serve_request):
    replicas = service_record['replica_info']
    for replica in replicas:
        replica['status'] = serve_state.ReplicaStatus.STARTING
    for index in (1, 8, 10):
        replicas[index]['status'] = serve_state.ReplicaStatus.READY
    del replicas[8]['version']  # Older server record.
    replicas[3]['version'] = replicas[10]['version'] = 2

    result = CliRunner().invoke(command.serve_status, args)

    assert result.exit_code == 0, result.output
    serve_request.assert_called_once_with(None)
    ids = [
        int(i) for i in re.findall(r'http://replica-(\d+):8080', result.output)
    ]
    assert ids == [11, 2, 9, 4, 1, 3, 5, 6, 7, 8] + ([10] if args else [])


def test_service_replica_order_preserves_service_groups(service_record,
                                                        serve_request):
    first = service_record['replica_info'][0]
    first['status'] = serve_state.ReplicaStatus.STARTING
    service_record['replica_info'] = [first]
    other_service = dict(service_record,
                         name='other-service',
                         replica_info=[
                             dict(first,
                                  status=serve_state.ReplicaStatus.READY,
                                  replica_id=2,
                                  endpoint='http://replica-2:8080'),
                         ])

    with mock.patch.object(command.sdk,
                           'get',
                           return_value=[service_record, other_service]):
        result = CliRunner().invoke(command.serve_status, ['--all'])

    assert result.exit_code == 0, result.output
    serve_request.assert_called_once_with(None)
    assert result.output.index('http://replica-1:8080') < result.output.index(
        'http://replica-2:8080')


@pytest.mark.parametrize('flag', ['--all', '-a'])
def test_all_preserves_service_selection(flag, serve_request):
    result = CliRunner().invoke(command.serve_status, ['my-service', flag])
    assert result.exit_code == 0, result.output
    serve_request.assert_called_once_with(('my-service',))
    assert 'http://replica-11:8080' in result.output


def test_all_preserves_endpoint_output(serve_request):
    result = CliRunner().invoke(command.serve_status,
                                ['my-service', '--all', '--endpoint'])
    assert result.exit_code == 0, result.output
    serve_request.assert_called_once_with(('my-service',))
    assert result.output.strip() == 'http://service:8080'


def test_help_documents_all(serve_request):
    result = CliRunner().invoke(command.serve_status, ['--help'])
    assert result.exit_code == 0, result.output
    assert '-a, --all' in result.output
    assert 'Show all replicas.' in result.output
    serve_request.assert_not_called()
