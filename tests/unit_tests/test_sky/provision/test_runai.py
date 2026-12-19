"""Tests for the Run:ai cloud and provisioner, against a fake REST API."""
import json
from pathlib import Path
from unittest import mock

import jinja2
import pytest

from sky import clouds
from sky import exceptions
from sky import resources as resources_lib
from sky.provision import common
from sky.provision.runai import instance
from sky.provision.runai import utils
from sky.server.requests.serializers import return_value_serializers as serializers
from sky.utils import status_lib

_PROJECTS = [{
    'id': '7',
    'name': 'proj',
    'clusterId': 'cluster-uuid',
    'resources': [{
        'nodePool': {
            'id': '1',
            'name': 'a100'
        }
    }],
}]


class _FakeApi:
    """Workloads become Running the first time they are listed."""

    def __init__(self, monkeypatch):
        self.workloads = {}
        self.created = []
        self.deleted = []
        monkeypatch.setattr(utils, 'request', self.request)
        monkeypatch.setattr(utils, 'load_config', lambda: {})
        monkeypatch.setattr(instance.time, 'sleep', lambda _: None)

    def add(self, name, phase, project='proj'):
        self.workloads[name] = {
            'id': f'id-{name}',
            'name': name,
            'phase': phase,
            'projectName': project,
        }

    def request(self, method, path, **kwargs):
        if path == '/api/v1/org-unit/projects':
            return {'projects': _PROJECTS}
        if path == '/api/v1/workloads':
            prefix = kwargs['params']['filterBy'][len('name=^'):]
            listed = [
                dict(w)
                for w in self.workloads.values()
                if w['name'].startswith(prefix)
            ]
            for name, w in list(self.workloads.items()):
                if w['phase'] == 'Creating':
                    w['phase'] = 'Running'
                elif w['phase'] == 'Deleting':
                    del self.workloads[name]
            return {'workloads': listed}
        if method == 'POST' and path == '/api/v1/workloads/workspaces':
            self.created.append(kwargs['json'])
            self.add(kwargs['json']['name'], 'Creating')
            return None
        if method == 'DELETE':
            name = path.rsplit('/', 1)[1][len('id-'):]
            self.deleted.append(name)
            self.workloads[name]['phase'] = 'Deleting'
            return None
        if path.endswith('/pods'):
            return {'pods': [{'ip': None}, {'ip': '10.0.0.5'}]}
        raise AssertionError((method, path))


def _config(count=2, **node_config):
    return common.ProvisionConfig(
        provider_config={'region': 'proj'},
        authentication_config={},
        docker_config={},
        node_config={
            'InstanceType': '8CPU--32GB--A100:2',
            'ImageId': 'ubuntu:22.04',
            'PublicKey': 'ssh-ed25519 AAAA',
            'Preemptible': False,
            **node_config
        },
        count=count,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )


def test_run_instances_creates_one_workspace_per_node(monkeypatch):
    api = _FakeApi(monkeypatch)
    record = instance.run_instances('proj', 'c', 'c-1234',
                                    _config(NodePool='a100', Preemptible=True))

    assert record.head_instance_id == 'c-1234-head'
    assert record.created_instance_ids == ['c-1234-head', 'c-1234-worker-1']
    body = api.created[0]
    assert (body['name'], body['projectId'],
            body['clusterId']) == ('c-1234-head', '7', 'cluster-uuid')
    spec = body['spec']
    assert spec['compute'] == {
        'cpuCoreRequest': 8.0,
        'cpuMemoryRequest': '32.0G',
        'largeShmRequest': True,
        'gpuDevicesRequest': 2,
    }
    assert spec['nodePools'] == ['a100']
    assert spec['preemptibility'] == 'preemptible'
    assert spec['exposedUrls'][0]['container'] == utils.SSH_WS_PORT
    # Kubernetes would expand $(...) inside the script's env value.
    assert '$(' not in spec['environmentVariables'][0]['value']

    # Launching again reuses the running workloads.
    record = instance.run_instances('proj', 'c', 'c-1234', _config())
    assert not record.created_instance_ids
    assert len(api.created) == 2


def test_run_instances_replaces_stale_and_ignores_other_clusters(monkeypatch):
    api = _FakeApi(monkeypatch)
    api.add('c-1234-head', 'Failed')
    api.add('c-1234-headless', 'Running')
    api.add('c-1234-worker-1', 'Running', project='other')

    record = instance.run_instances('proj', 'c', 'c-1234', _config(count=1))

    assert api.deleted == ['c-1234-head']
    assert record.created_instance_ids == ['c-1234-head']
    assert 'nodePools' not in api.created[0]['spec']


def test_run_instances_times_out_on_stuck_deletion(monkeypatch):
    api = _FakeApi(monkeypatch)
    monkeypatch.setattr(utils, 'load_config', lambda: {'provision_timeout': -1})
    api.add('c-head', 'Deleting')
    with pytest.raises(RuntimeError, match='to be deleted'):
        instance.run_instances('proj', 'c', 'c', _config(1))


def test_run_instances_raises_on_failed_workload(monkeypatch):
    api = _FakeApi(monkeypatch)
    create = api.request

    def request(method, path, **kwargs):
        result = create(method, path, **kwargs)
        if method == 'POST':
            api.workloads['c-1234-head'].update(phase='Failed',
                                                phaseMessage='ImagePullBackOff')
        return result

    monkeypatch.setattr(utils, 'request', request)
    with pytest.raises(RuntimeError, match='ImagePullBackOff'):
        instance.run_instances('proj', 'c', 'c-1234', _config(count=1))


def test_query_terminate_and_cluster_info(monkeypatch):
    api = _FakeApi(monkeypatch)
    api.add('c-1234-worker-1', 'Pending')
    api.add('c-1234-head', 'Running')
    api.add('c-1234-worker-2', 'Stopped')
    api.add('c-1234-worker-3', 'Deleting')
    provider_config = {'region': 'proj'}

    statuses = instance.query_instances('c', 'c-1234', provider_config)
    assert statuses == {
        'c-1234-head': (status_lib.ClusterStatus.UP, None),
        'c-1234-worker-1': (status_lib.ClusterStatus.INIT, None),
        'c-1234-worker-2':
            (status_lib.ClusterStatus.INIT, 'Workload is Stopped.'),
    }

    api.add('c-1234-worker-1', 'Running')
    info = instance.get_cluster_info('proj', 'c-1234', provider_config)
    assert info.head_instance_id == 'c-1234-head'
    assert list(info.instances) == ['c-1234-head', 'c-1234-worker-1']
    head = info.get_head_instance()
    assert (head.internal_ip, head.external_ip) == ('10.0.0.5', 'c-1234-head')

    instance.terminate_instances('c-1234', provider_config, worker_only=True)
    assert api.deleted == ['c-1234-worker-1', 'c-1234-worker-2']
    instance.terminate_instances('c-1234', provider_config)
    assert api.deleted[-1] == 'c-1234-head'


@pytest.mark.parametrize('workload, expected', [
    ({
        'externalConnections': [{
            'containerPort': 8888,
            'url': 'https://a/jupyter'
        }, {
            'containerPort': utils.SSH_WS_PORT,
            'url': 'https://a/ssh'
        }]
    }, 'wss://a/ssh'),
    ({
        'urls': ['proj-w.cluster.example.com']
    }, 'wss://proj-w.cluster.example.com'),
    ({
        'urls': ['http://a/b']
    }, 'ws://a/b'),
    ({}, None),
])
def test_ssh_url(workload, expected):
    assert utils.ssh_url(workload) == expected


def test_cloud_resources(monkeypatch):
    monkeypatch.setattr(utils, 'list_projects', lambda: _PROJECTS)
    cloud = clouds.RunAI()
    cloud._node_pools.cache_clear()  # pylint: disable=protected-access

    feasible = cloud.get_feasible_launchable_resources(resources_lib.Resources(
        cloud=cloud, accelerators='A100:2'),
                                                       num_nodes=1)
    assert [r.instance_type for r in feasible.resources_list
           ] == ['8CPU--32GB--A100:2']
    feasible = cloud.get_feasible_launchable_resources(resources_lib.Resources(
        cloud=cloud, cpus='4+', memory='10'),
                                                       num_nodes=1)
    assert [r.instance_type for r in feasible.resources_list] == ['4CPU--10GB']
    feasible = cloud.get_feasible_launchable_resources(resources_lib.Resources(
        cloud=cloud, accelerators='A100:2', memory='2x'),
                                                       num_nodes=1)
    assert [r.instance_type for r in feasible.resources_list
           ] == ['8CPU--16GB--A100:2']
    # The GPU model is not checked, so only an explicit choice gets Run:ai.
    feasible = cloud.get_feasible_launchable_resources(
        resources_lib.Resources(accelerators='A100:2'), num_nodes=1)
    assert not feasible.resources_list

    assert cloud.validate_region_zone('proj', 'a100') == ('proj', 'a100')
    with pytest.raises(ValueError, match='Available projects'):
        cloud.validate_region_zone('nope', None)
    with pytest.raises(ValueError, match='Available node pools'):
        cloud.validate_region_zone('proj', 'nope')
    assert [
        r.name for r in cloud.regions_with_offering(
            '2CPU--8GB', None, False, region=None, zone='a100')
    ] == ['proj']
    assert not cloud.regions_with_offering(
        '2CPU--8GB', None, False, region='proj', zone='nope')


def test_no_regions_without_config(monkeypatch, tmp_path):
    monkeypatch.setattr(utils, 'CONFIG_PATH', str(tmp_path / 'missing.yaml'))
    clouds.RunAI._node_pools.cache_clear()  # pylint: disable=protected-access
    assert clouds.RunAI.regions_with_offering('2CPU--8GB', None, False, None,
                                              None) == []
    with pytest.raises(ValueError, match='Failed to list'):
        clouds.RunAI().validate_region_zone('proj', None)


@pytest.mark.parametrize('method,attempts', [('GET', 12), ('POST', 1),
                                             ('DELETE', 1)])
def test_ambiguous_reset(monkeypatch, method, attempts):
    calls = []

    def reset(*args, **kwargs):
        calls.append(args)
        raise utils.requests.ConnectionError()

    monkeypatch.setattr(utils.requests, 'request', reset)
    monkeypatch.setattr(utils.time, 'sleep', lambda _: None)
    with pytest.raises(utils.requests.ConnectionError):
        utils._send(method, 'https://example.invalid/workspaces')
    assert len(calls) == attempts


def test_rejected_token_refreshed_once(monkeypatch):
    token = mock.Mock(return_value='test')
    monkeypatch.setattr(utils, 'load_config',
                        lambda: {'base_url': 'https://example.invalid'})
    monkeypatch.setattr(utils, '_token', token)
    monkeypatch.setattr(
        utils, '_send',
        mock.Mock(side_effect=[
            mock.Mock(status_code=401),
            mock.Mock(status_code=200, content=b'')
        ]))
    utils.request('GET', '/projects')
    assert [call.kwargs['refresh'] for call in token.call_args_list
           ] == [False, True]


def test_private_pull_by_repository(monkeypatch):
    api = _FakeApi(monkeypatch)
    repo = 'registry.example:5000/lab/train'
    monkeypatch.setattr(
        utils, 'load_config', lambda: {
            'image_pull_credentials': {
                repo: 'lab-pull'
            },
            'runtime_python_downloads': [repo],
        })
    instance.run_instances(
        'proj', 'c', 'c-1234',
        _config(count=1, ImageId=repo + '@sha256:' + 'a' * 64))
    spec = api.created[0]['spec']
    assert spec['imagePullSecrets'] == [{
        'name': 'lab-pull',
        'userCredential': True
    }]
    assert 'UV_PYTHON_DOWNLOADS=automatic' in spec['environmentVariables'][0][
        'value']


def test_lost_create_ack(monkeypatch):
    api = _FakeApi(monkeypatch)
    create = utils.create_workspace

    def lose_reply(body):
        create(body)
        raise utils.requests.ConnectionError()

    monkeypatch.setattr(utils, 'create_workspace', lose_reply)
    instance.run_instances('proj', 'c', 'c-1234', _config(count=1))
    assert len(api.created) == 1


def test_private_ghcr(monkeypatch):
    monkeypatch.setattr(
        utils, 'load_config',
        lambda: {'image_pull_credentials': {
            'ghcr.io/a/b': 'personal'
        }})
    for name in [
            'ghcr.io/a/b@sha256:abc', 'ghcr.io/a/b:dev',
            'ghcr.io/a/b-other:dev', 'ubuntu:22.04'
    ]:
        spec = instance._workspace_body(
            'test', _PROJECTS[0],
            _config(ImageId=name).node_config)['spec']
        assert spec.get('imagePullSecrets') == ([{
            'name': 'personal',
            'userCredential': True
        }] if name.startswith(('ghcr.io/a/b@', 'ghcr.io/a/b:')) else None)


def test_transient_read_failures(monkeypatch):
    monkeypatch.setattr(utils.time, 'sleep', lambda _: None)
    req = mock.Mock(side_effect=[utils.requests.ConnectionError()] * 6 + ['ok'])
    monkeypatch.setattr(utils.requests, 'request', req)
    assert utils._send('GET', 'https://test.invalid') == 'ok'


def test_runtime_downloads(monkeypatch):
    monkeypatch.setattr(utils, 'load_config',
                        lambda: {'runtime_python_downloads': ['ghcr.io/a/b']})
    for name in ['ghcr.io/a/b@sha256:abc', 'ubuntu:22.04']:
        spec = instance._workspace_body(
            'test', _PROJECTS[0],
            _config(ImageId=name).node_config)['spec']
        assert ('UV_PYTHON_DOWNLOADS=automatic'
                in spec['environmentVariables'][0]['value']
               ) == name.startswith('ghcr.io/')


def test_no_application_credentials_in_workloads():
    assert not clouds.RunAI().get_credential_file_mounts()


def test_empty_credentials_still_mount_cluster_key():
    path = Path(instance.__file__).parents[2] / 'templates/runai-ray.yml.j2'
    rendered = jinja2.Template(path.read_text(encoding='utf-8')).render(
        credentials={}, ssh_private_key='/cluster-key', num_nodes=2)
    assert rendered.count('"~/.ssh/sky-cluster-key": "/cluster-key"') == 1
    assert utils.CONFIG_PATH not in rendered


def test_runai_no_worker_autodown():
    cloud = clouds.RunAI()
    with pytest.raises(exceptions.NotSupportedError):
        cloud.check_features_are_supported(
            resources_lib.Resources(cloud=cloud),
            {clouds.CloudImplementationFeatures.AUTODOWN})


@pytest.mark.parametrize('memory,expected', [('4x', 32), ('4+', 4), ('4', 4)])
def test_explicit_cpu_memory(memory, expected):
    assert clouds.RunAI.get_default_instance_type(
        cpus='8', memory=memory) == f'8CPU--{expected}GB'


def test_mixed_status_compat(monkeypatch):
    records = [{
        'cloud': 'RunAI',
        'status': 'UP',
        'handle': 'new',
        'credentials': {}
    }, {
        'cloud': 'AWS',
        'status': 'UP',
        'handle': 'old'
    }]
    monkeypatch.setattr(serializers.versions, 'get_remote_api_version',
                        lambda: 77)
    compat = json.loads(serializers.serialize_status(records))
    assert compat[0]['handle'] is None and compat[0]['status'] == 'UP'
    assert compat[1] == records[1]
    monkeypatch.setattr(serializers.versions, 'get_remote_api_version',
                        lambda: 78)
    assert json.loads(
        serializers.serialize_status(records))[0]['handle'] == 'new'
