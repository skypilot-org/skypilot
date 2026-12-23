"""Tests for the per-cluster image pull secret."""
import base64
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from sky import dag as dag_lib
from sky import execution
from sky import resources as resources_lib
from sky import task as task_lib
from sky.clouds import kubernetes as kubernetes_cloud
from sky.provision import common
from sky.provision import docker_utils
from sky.provision.kubernetes import config as config_lib
from sky.provision.kubernetes import instance
from sky.provision.kubernetes import registry_secret
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.server import plugins
from sky.skylet import constants
from sky.utils import resources_utils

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
        # Service account name -> names of its image pull secrets.
        self.service_accounts = {}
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

    def read_namespaced_service_account(self, name, namespace):
        del namespace
        self._check('read_service_account')
        if name not in self.service_accounts:
            raise FakeApiException(404)
        return SimpleNamespace(image_pull_secrets=[
            SimpleNamespace(name=n) for n in self.service_accounts[name]
        ])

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
    monkeypatch.setattr(
        registry_secret, 'reads',
        SimpleNamespace(core_api=lambda context, consistency: fake,
                        FRESH=object()))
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
    pod_spec = {'spec': {'imagePullSecrets': [{'name': 'common'}]}}

    registry_secret.add_to_pod_spec(pod_spec, SECRET, CONTEXT, NAMESPACE)
    # A relaunch runs this again on the same spec.
    registry_secret.add_to_pod_spec(pod_spec, SECRET, CONTEXT, NAMESPACE)

    assert pod_spec['spec']['imagePullSecrets'] == [{
        'name': 'common'
    }, {
        'name': SECRET
    }]
    # The pod already lists its own, so it inherits none to carry over.
    assert 'read_service_account' not in api.calls


def test_pull_secret_is_added_to_a_pod_without_any(api):
    del api
    pod_spec = {'spec': {}}

    registry_secret.add_to_pod_spec(pod_spec, SECRET, CONTEXT, NAMESPACE)

    assert pod_spec['spec']['imagePullSecrets'] == [{'name': SECRET}]


@pytest.mark.parametrize('pod_service_account,account',
                         [('workload', 'workload'), (None, 'default')])
def test_pull_secrets_of_the_service_account_are_kept(api, pod_service_account,
                                                      account):
    # Kubernetes only hands a pod its service account's pull secrets when the
    # pod lists none, so listing ours must not lose them.
    api.service_accounts[account] = ['sidecars']
    pod_spec = {'spec': {}}
    if pod_service_account is not None:
        pod_spec['spec']['serviceAccountName'] = pod_service_account

    registry_secret.add_to_pod_spec(pod_spec, SECRET, CONTEXT, NAMESPACE)

    assert pod_spec['spec']['imagePullSecrets'] == [{
        'name': 'sidecars'
    }, {
        'name': SECRET
    }]


def test_unreadable_service_account_still_gets_the_pull_secret(api):
    api.forbidden.add('read_service_account')
    pod_spec = {'spec': {'serviceAccountName': 'workload'}}

    registry_secret.add_to_pod_spec(pod_spec, SECRET, CONTEXT, NAMESPACE)

    assert pod_spec['spec']['imagePullSecrets'] == [{'name': SECRET}]


@pytest.mark.parametrize(
    'image,server,expected',
    [
        # The registry is added when the image leaves it out, as on VMs.
        ('team/image:v1', 'registry.example.com',
         'registry.example.com/team/image:v1'),
        ('registry.example.com/team/image:v1', 'registry.example.com',
         'registry.example.com/team/image:v1'),
        # A login URL is not part of an image reference.
        ('team/image:v1', 'https://registry.example.com/v2/',
         'registry.example.com/team/image:v1'),
        # Docker Hub is docker.io in an image, whichever way the login
        # names it, and an image that already names it is left alone.
        ('team/private:v1', 'https://index.docker.io/v1/',
         'docker.io/team/private:v1'),
        ('team/private:v1', 'docker.io', 'docker.io/team/private:v1'),
        ('docker.io/team/private:v1', 'docker.io', 'docker.io/team/private:v1'),
        ('index.docker.io/team/private:v1', 'docker.io',
         'index.docker.io/team/private:v1'),
        ('ubuntu:22.04', 'docker.io', 'docker.io/ubuntu:22.04'),
        # An image at another registry is not moved to Docker Hub.
        ('ghcr.io/team/image:v1', 'docker.io', 'ghcr.io/team/image:v1'),
        ('localhost:5000/image', 'docker.io', 'localhost:5000/image'),
    ])
def test_image_reference_for_a_login_server(image, server, expected):
    assert registry_secret.format_image(image, server) == expected


@pytest.mark.parametrize(
    'image_id,expected',
    [
        ('docker:team/image:v1', 'registry.example.com/team/image:v1'),
        # The `docker` key of image_id is the image to run, too.
        ({
            'docker': 'team/image:v1'
        }, 'registry.example.com/team/image:v1'),
    ])
def test_pod_image_is_the_requested_one_at_the_login_server(image_id, expected):
    resources = resources_lib.Resources(
        infra=f'kubernetes/{CONTEXT}',
        instance_type='2CPU--4GB',
        image_id=image_id,
        _docker_login_config=docker_utils.DockerLoginConfig(**LOGIN))
    resources.assert_launchable = lambda: resources
    region = mock.MagicMock()
    region.name = CONTEXT
    port_mode = mock.MagicMock()
    port_mode.value = 'portforward'
    net = kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE
    # Only cluster and network introspection is mocked.
    with mock.patch.object(kubernetes_utils, 'get_kubernetes_nodes',
                           return_value=[]), \
            mock.patch.object(kubernetes_utils,
                              'get_current_kube_config_context_name',
                              return_value=CONTEXT), \
            mock.patch.object(kubernetes_utils,
                              'get_kube_config_context_namespace',
                              return_value='default'), \
            mock.patch.object(kubernetes_utils, 'get_accelerator_label_keys',
                              return_value=[]), \
            mock.patch.object(kubernetes_utils, 'is_kubeconfig_exec_auth',
                              return_value=(False, None)), \
            mock.patch('sky.provision.kubernetes.network_utils.get_port_mode',
                       return_value=port_mode), \
            mock.patch.object(kubernetes_cloud.Kubernetes,
                              '_detect_network_type',
                              return_value=(net, None)):
        deploy_vars = kubernetes_cloud.Kubernetes(
        ).make_deploy_resources_variables(
            resources=resources,
            cluster_name=resources_utils.ClusterName(display_name='c',
                                                     name_on_cloud='c-1'),
            region=region,
            zones=None,
            num_nodes=1,
            dryrun=False)

    assert deploy_vars['image_id'] == expected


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


class _ImageLoginProvider(plugins.ManagedSecretsProvider):
    """A provider that knows the login for every image it is asked about."""

    def __init__(self):
        self.asked = []

    async def resolve(self, secret_refs, user_hash, workspace):
        del user_hash, workspace
        return plugins.ResolvedSecrets(
            secrets={
                constants.DOCKER_USERNAME_ENV_VAR: 'named',
                constants.DOCKER_PASSWORD_ENV_VAR: 'named-pw',
                constants.DOCKER_SERVER_ENV_VAR: 'named.example.com',
            } if any(ref.name == 'my-registry' for ref in secret_refs) else {})

    async def resolve_image_login(self, images, user_hash, workspace):
        del user_hash, workspace
        self.asked.append(images)
        return plugins.ResolvedSecrets(
            secrets={
                constants.DOCKER_USERNAME_ENV_VAR: 'robot',
                constants.DOCKER_PASSWORD_ENV_VAR: 'p@ss:word',
                constants.DOCKER_SERVER_ENV_VAR: 'registry.example.com',
            })


def _resolve(monkeypatch, provider, task_config):
    ctx = plugins.ExtensionContext()
    ctx.register_managed_secrets_provider(provider)
    monkeypatch.setattr(plugins, 'get_extension_context', lambda: ctx)
    task = task_lib.Task.from_yaml_config(task_config)
    dag = dag_lib.Dag()
    dag.add(task)
    execution._resolve_managed_secrets(dag)  # pylint: disable=protected-access
    return task


def test_provider_supplies_the_login_for_a_task_image(monkeypatch):
    provider = _ImageLoginProvider()
    task = _resolve(
        monkeypatch, provider, {
            'resources': {
                'image_id': 'docker:registry.example.com/team/image:v1'
            },
            'run': 'true',
        })

    assert provider.asked == [['registry.example.com/team/image:v1']]
    login = list(task.resources)[0].docker_login_config
    assert (login.username, login.password,
            login.server) == ('robot', 'p@ss:word', 'registry.example.com')
    assert constants.DOCKER_PASSWORD_ENV_VAR in task.secrets
    assert constants.DOCKER_PASSWORD_ENV_VAR not in task.envs


def test_provider_is_asked_about_every_candidate_image(monkeypatch):
    provider = _ImageLoginProvider()
    _resolve(
        monkeypatch, provider, {
            'resources': {
                'any_of': [{
                    'image_id': 'docker:registry.example.com/b:v1'
                }, {
                    'image_id': 'docker:registry.example.com/a:v1'
                }]
            },
            'run': 'true',
        })

    assert provider.asked == [[
        'registry.example.com/a:v1', 'registry.example.com/b:v1'
    ]]


@pytest.mark.parametrize(
    'task_config',
    [
        # No container image.
        {
            'run': 'true'
        },
        # One candidate does not run in a container image.
        {
            'resources': {
                'any_of': [{
                    'image_id': 'docker:registry.example.com/a:v1'
                }, {
                    'cpus': 2
                }]
            },
            'run': 'true',
        },
        # The task brings its own login.
        {
            'resources': {
                'image_id': 'docker:team/image:v1'
            },
            'envs': {
                constants.DOCKER_USERNAME_ENV_VAR: 'me',
                constants.DOCKER_PASSWORD_ENV_VAR: 'mine',
                constants.DOCKER_SERVER_ENV_VAR: 'own.example.com',
            },
            'run': 'true',
        },
        # A referenced secret already resolved to a login.
        {
            'resources': {
                'image_id': 'docker:team/image:v1'
            },
            'secrets': ['secrets:my-registry'],
            'run': 'true',
        },
    ])
def test_provider_is_not_asked_for_an_image_login(monkeypatch, task_config):
    provider = _ImageLoginProvider()
    task = _resolve(monkeypatch, provider, task_config)

    assert not provider.asked
    for resources in task.resources:
        login = resources.docker_login_config
        assert login is None or login.username != 'robot'


def test_provider_without_image_logins_leaves_the_task_alone(monkeypatch):

    class Provider(plugins.ManagedSecretsProvider):

        async def resolve(self, secret_refs, user_hash, workspace):
            raise AssertionError('no secret is referenced')

    task = _resolve(monkeypatch, Provider(), {
        'resources': {
            'image_id': 'docker:team/image:v1'
        },
        'run': 'true',
    })

    assert list(task.resources)[0].docker_login_config is None
    assert not task.secrets
