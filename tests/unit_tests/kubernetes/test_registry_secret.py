"""Tests for the per-cluster image pull secret."""
import base64
import json
from types import SimpleNamespace

import pytest

from sky import task as task_lib
from sky.provision import common
from sky.provision.kubernetes import config as config_lib
from sky.provision.kubernetes import instance
from sky.provision.kubernetes import registry_secret
from sky.skylet import constants

CONTEXT = 'ctx'
NAMESPACE = 'ns'
CLUSTER = 'c-1234'
SECRET = 'c-1234-registry-cred'
LOGIN = {
    'username': 'robot',
    'password': 'p@ss:word',
    'server': 'registry.example.com'
}


class FakeApiException(Exception):

    def __init__(self, status):
        super().__init__(status)
        self.status = status


class FakeCoreApi:

    def __init__(self):
        self.secrets = {}
        self.calls = []
        # Verbs that are refused with 403.
        self.forbidden = set()

    def _check(self, verb):
        self.calls.append(verb)
        if verb in self.forbidden:
            raise FakeApiException(403)

    def create_namespaced_secret(self, namespace, body):
        self._check('create')
        key = (namespace, body['metadata']['name'])
        if key in self.secrets:
            raise FakeApiException(409)
        self.secrets[key] = body

    def replace_namespaced_secret(self, name, namespace, body):
        self._check('replace')
        self.secrets[(namespace, name)] = body

    def delete_namespaced_secret(self, name, namespace, **kwargs):
        del kwargs
        self._check('delete')
        if (namespace, name) not in self.secrets:
            raise FakeApiException(404)
        del self.secrets[(namespace, name)]


@pytest.fixture
def api(monkeypatch):
    fake = FakeCoreApi()
    monkeypatch.setattr(
        registry_secret, 'kubernetes',
        SimpleNamespace(core_api=lambda context: fake,
                        api_exception=lambda: FakeApiException))
    return fake


def _auths(api):
    body = api.secrets[(NAMESPACE, SECRET)]
    assert body['type'] == 'kubernetes.io/dockerconfigjson'
    return json.loads(body['stringData']['.dockerconfigjson'])['auths']


def _provider_config(login=None):
    config = {'context': CONTEXT, 'namespace': NAMESPACE}
    if login is not None:
        config['docker_login_config'] = login
    return config


def test_no_login_config_creates_nothing(api):
    assert registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER,
                                  _provider_config()) is None
    assert not api.calls


def test_login_without_a_password_creates_nothing(api):
    # Left to the identity the nodes already pull with.
    assert registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER,
                                  _provider_config({
                                      **LOGIN, 'password': ''
                                  })) is None
    assert not api.calls


def test_ensure_creates_a_docker_config_secret_for_the_cluster(api):
    name = registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER,
                                  _provider_config(LOGIN))

    assert name == SECRET
    auths = _auths(api)
    assert list(auths) == ['registry.example.com']
    entry = auths['registry.example.com']
    assert (entry['username'], entry['password']) == ('robot', 'p@ss:word')
    assert base64.b64decode(entry['auth']).decode() == 'robot:p@ss:word'
    labels = api.secrets[(NAMESPACE, SECRET)]['metadata']['labels']
    assert labels['skypilot-cluster-name'] == CLUSTER


@pytest.mark.parametrize('server', ['docker.io', 'https://index.docker.io/v1/'])
def test_docker_hub_login_is_stored_under_the_key_the_kubelet_reads(
        api, server):
    registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER,
                           _provider_config({
                               **LOGIN, 'server': server
                           }))

    assert 'https://index.docker.io/v1/' in _auths(api)


def test_relaunch_replaces_the_credential(api):
    registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER, _provider_config(LOGIN))
    registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER,
                           _provider_config({
                               **LOGIN, 'password': 'rotated'
                           }))

    assert api.calls == ['create', 'create', 'replace']
    assert _auths(api)['registry.example.com']['password'] == 'rotated'


def test_missing_permission_names_what_to_grant(api):
    api.forbidden.add('create')

    with pytest.raises(config_lib.KubernetesError) as e:
        registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER,
                               _provider_config(LOGIN))

    assert 'secrets' in str(e.value) and NAMESPACE in str(e.value)
    assert LOGIN['password'] not in str(e.value)


def test_pull_secret_stacks_with_the_administrators(api):
    del api
    pod_spec = {'spec': {'imagePullSecrets': [{'name': 'common'}]}}

    registry_secret.add_to_pod_spec(pod_spec, SECRET)
    # A relaunch runs this again on the same spec.
    registry_secret.add_to_pod_spec(pod_spec, SECRET)

    assert pod_spec['spec']['imagePullSecrets'] == [{
        'name': 'common'
    }, {
        'name': SECRET
    }]


def test_pull_secret_is_added_to_a_pod_without_any(api):
    del api
    pod_spec = {'spec': {}}

    registry_secret.add_to_pod_spec(pod_spec, SECRET)

    assert pod_spec['spec']['imagePullSecrets'] == [{'name': SECRET}]


def test_cleanup_deletes_the_secret(api, monkeypatch):
    monkeypatch.setattr(instance, '_delete_cluster_services',
                        lambda *args: None)
    registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER, _provider_config(LOGIN))

    instance.cleanup_cluster_resources(CLUSTER, _provider_config(LOGIN))

    assert not api.secrets


@pytest.mark.parametrize('worker_only', [False, True])
def test_terminate_deletes_the_secret_only_with_the_whole_cluster(
        api, monkeypatch, worker_only):
    monkeypatch.setattr(instance, '_delete_cluster_services',
                        lambda *args: None)
    monkeypatch.setattr(instance.kubernetes_utils, 'filter_pods',
                        lambda *args: {})
    monkeypatch.setattr(instance, 'is_high_availability_cluster_by_kubectl',
                        lambda *args: False)
    registry_secret.ensure(CONTEXT, NAMESPACE, CLUSTER, _provider_config(LOGIN))

    instance.terminate_instances(CLUSTER,
                                 _provider_config(LOGIN),
                                 worker_only=worker_only)

    assert bool(api.secrets) == worker_only


@pytest.mark.parametrize('verb_forbidden', [False, True])
def test_teardown_of_a_cluster_without_a_secret_does_not_fail(
        api, verb_forbidden):
    # A cluster launched before this feature, or one that never had a login.
    if verb_forbidden:
        api.forbidden.add('delete')

    registry_secret.delete(CONTEXT, NAMESPACE, CLUSTER, _provider_config())

    assert api.calls == ['delete']


def test_password_is_redacted_from_the_logged_provision_config():
    config = common.ProvisionConfig(provider_config=_provider_config(LOGIN),
                                    authentication_config={},
                                    docker_config={},
                                    node_config={},
                                    count=1,
                                    tags={},
                                    resume_stopped_nodes=False,
                                    ports_to_open_on_launch=None)

    redacted = config.get_redacted_config()

    assert LOGIN['password'] not in json.dumps(redacted)
    assert redacted['provider_config']['docker_login_config'][
        'username'] == 'robot'


def test_managed_secrets_given_as_secrets_become_the_docker_login(monkeypatch):
    # pylint: disable=import-outside-toplevel
    from sky import dag as dag_lib
    from sky import execution
    from sky.server import plugins

    class Provider(plugins.ManagedSecretsProvider):

        async def resolve(self, secret_refs, user_hash, workspace):
            del secret_refs, user_hash, workspace
            return plugins.ResolvedSecrets(
                env_vars={'PLAIN': 'visible'},
                secrets={
                    constants.DOCKER_USERNAME_ENV_VAR: 'robot',
                    constants.DOCKER_PASSWORD_ENV_VAR: 'p@ss:word',
                    constants.DOCKER_SERVER_ENV_VAR: 'registry.example.com',
                })

    ctx = plugins.ExtensionContext()
    ctx.register_managed_secrets_provider(Provider())
    monkeypatch.setattr(plugins, 'get_extension_context', lambda: ctx)
    task = task_lib.Task.from_yaml_config({
        'resources': {
            'image_id': 'docker:team/image:v1'
        },
        'secrets': ['secrets:my-registry'],
        'run': 'true',
    })
    dag = dag_lib.Dag()
    dag.add(task)

    execution._resolve_managed_secrets(dag)  # pylint: disable=protected-access

    assert task.envs == {'PLAIN': 'visible'}
    login = list(task.resources)[0].docker_login_config
    assert (login.username, login.password,
            login.server) == ('robot', 'p@ss:word', 'registry.example.com')
    # The displayed task config carries no password.
    redacted = json.dumps(task.to_yaml_config(use_user_specified_yaml=True),
                          default=str)
    assert 'p@ss:word' not in redacted
    # Held as a secret, so it is redacted like one the user wrote inline.
    assert constants.DOCKER_PASSWORD_ENV_VAR in task.secrets
    assert constants.DOCKER_PASSWORD_ENV_VAR not in task.envs
