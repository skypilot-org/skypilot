"""Per-cluster image pull secret for private container registries.

When a task carries a docker login config (the SKYPILOT_DOCKER_USERNAME,
SKYPILOT_DOCKER_PASSWORD and SKYPILOT_DOCKER_SERVER variables), each cluster
gets a kubernetes.io/dockerconfigjson Secret in its namespace, and its pods
list that Secret in imagePullSecrets.
"""
import base64
import json
from typing import Any, Dict, Optional

from sky import sky_logging
from sky.adaptors import kubernetes
from sky.provision import constants as provision_constants
from sky.provision.kubernetes import config as config_lib
from sky.provision.kubernetes import reads

logger = sky_logging.init_logger(__name__)

PROVIDER_CONFIG_KEY = 'docker_login_config'

_SECRET_NAME_SUFFIX = '-registry-cred'
# The servers `docker login` accepts for Docker Hub. The kubelet looks up Docker
# Hub images under the legacy index URL, so that key is always written too.
_DOCKER_HUB_SERVERS = ('docker.io', 'index.docker.io', 'registry-1.docker.io')
_DOCKER_HUB_AUTH_KEY = 'https://index.docker.io/v1/'
_DOCKER_HUB_IMAGE_REGISTRY = 'docker.io'


def secret_name(cluster_name_on_cloud: str) -> str:
    return f'{cluster_name_on_cloud}{_SECRET_NAME_SUFFIX}'


def _registry_host(server: str) -> str:
    """The registry host of a login server, which may be given as a URL."""
    return server.strip().split('://', 1)[-1].split('/', 1)[0]


def _names_a_registry(image: str) -> bool:
    """Whether an image reference starts with a registry host.

    The rule container runtimes use: the part before the first slash is a
    host if it has a dot or a port, or is localhost.
    """
    first, slash, _ = image.partition('/')
    return bool(slash) and ('.' in first or ':' in first or
                            first == 'localhost')


def format_image(image: str, server: str) -> str:
    """Returns the image reference to pull, given the login server.

    As on VM clouds, an image given without its registry gets the login
    server's. The server may be a URL (Docker Hub's legacy login server is
    https://index.docker.io/v1/), of which an image reference only takes the
    host. Every name of Docker Hub becomes docker.io, so that a node set up to
    look for short image names elsewhere still pulls from Docker Hub.
    """
    host = _registry_host(server)
    if not host:
        return image
    if host in _DOCKER_HUB_SERVERS:
        if _names_a_registry(image):
            # Docker Hub under one of its names, or another registry: Docker
            # Hub has no path that would hold another registry's images.
            return image
        host = _DOCKER_HUB_IMAGE_REGISTRY
    if image.startswith(f'{host}/'):
        return image
    return f'{host}/{image}'


def _docker_config_json(login_config: Dict[str, str]) -> str:
    username = login_config['username']
    password = login_config['password']
    server = login_config['server'].strip()
    auth = base64.b64encode(f'{username}:{password}'.encode('utf-8')).decode()
    entry = {'username': username, 'password': password, 'auth': auth}
    auths = {server: entry}
    host = _registry_host(server)
    if host in _DOCKER_HUB_SERVERS:
        auths[_DOCKER_HUB_AUTH_KEY] = entry
    return json.dumps({'auths': auths})


def _secret_body(cluster_name_on_cloud: str, namespace: str,
                 login_config: Dict[str, str]) -> Dict[str, Any]:
    return {
        'apiVersion': 'v1',
        'kind': 'Secret',
        'metadata': {
            'name': secret_name(cluster_name_on_cloud),
            'namespace': namespace,
            'labels': {
                'parent': 'skypilot',
                provision_constants.TAG_SKYPILOT_CLUSTER_NAME:
                    (cluster_name_on_cloud),
            },
        },
        'type': 'kubernetes.io/dockerconfigjson',
        'stringData': {
            '.dockerconfigjson': _docker_config_json(login_config),
        },
    }


def ensure(context: Optional[str], namespace: str, cluster_name_on_cloud: str,
           provider_config: Dict[str, Any]) -> Optional[str]:
    """Creates or updates the cluster's image pull secret.

    Returns the Secret's name, or None if the cluster has no docker login
    config or the login has no password.
    """
    login_config = provider_config.get(PROVIDER_CONFIG_KEY)
    if not login_config:
        return None
    if not login_config.get('password'):
        # On VMs an empty password means "log in with the instance's cloud
        # identity" (ECR, Artifact Registry, ACR). Here the nodes pull the
        # image, with whatever identity they already have.
        logger.debug('Docker login has no password; not creating an image '
                     'pull secret.')
        return None
    name = secret_name(cluster_name_on_cloud)
    body = _secret_body(cluster_name_on_cloud, namespace, login_config)
    core_api = kubernetes.core_api(context)
    try:
        try:
            core_api.create_namespaced_secret(namespace, body)
            logger.debug(f'Created image pull secret {name!r}.')
        except kubernetes.api_exception() as e:
            if e.status != 409:
                raise
            # Relaunch of an existing cluster: the credential may have changed.
            core_api.replace_namespaced_secret(name, namespace, body)
            logger.debug(f'Updated image pull secret {name!r}.')
    except kubernetes.api_exception() as e:
        if e.status == 403:
            raise config_lib.KubernetesError(
                'Docker login credentials were given '
                '(SKYPILOT_DOCKER_USERNAME, SKYPILOT_DOCKER_PASSWORD, '
                'SKYPILOT_DOCKER_SERVER), but SkyPilot is not allowed to '
                f'create Secrets in namespace {namespace!r}. Grant create and '
                'update on secrets in that namespace, or ask your '
                'administrator to add an image pull secret through '
                'kubernetes.pod_config instead.') from e
        raise
    return name


def _service_account_pull_secrets(context: Optional[str], namespace: str,
                                  pod_spec: Dict[str, Any]) -> list:
    """The pull secrets the pod would inherit from its service account."""
    service_account = pod_spec['spec'].get('serviceAccountName') or 'default'
    try:
        account = reads.core_api(
            context, consistency=reads.FRESH).read_namespaced_service_account(
                service_account, namespace)
    except Exception as e:  # pylint: disable=broad-except
        # Not allowed to read it, or it does not exist yet. The task's own
        # image can still be pulled with its credential.
        logger.debug('Could not read the image pull secrets of service '
                     f'account {service_account!r} in namespace '
                     f'{namespace!r}: {e}')
        return []
    return [{
        'name': secret.name
    } for secret in account.image_pull_secrets or [] if secret.name]


def add_to_pod_spec(pod_spec: Dict[str, Any], name: str, context: Optional[str],
                    namespace: str) -> None:
    """Lists the Secret in the pod's imagePullSecrets, keeping existing ones.

    Kubernetes gives a pod its service account's pull secrets only when the
    pod lists none. Listing ours would end that, so a pod without any gets
    its service account's written out first.
    """
    pull_secrets = pod_spec['spec'].get('imagePullSecrets')
    if not pull_secrets:
        pull_secrets = _service_account_pull_secrets(context, namespace,
                                                     pod_spec)
        pod_spec['spec']['imagePullSecrets'] = pull_secrets
    if not any(s.get('name') == name for s in pull_secrets):
        pull_secrets.append({'name': name})


def delete(context: Optional[str], namespace: str, cluster_name_on_cloud: str,
           provider_config: Dict[str, Any]) -> None:
    """Deletes the cluster's image pull secret, if it has one.

    Never raises: a leftover Secret must not fail a teardown.
    """
    name = secret_name(cluster_name_on_cloud)
    try:
        kubernetes.core_api(context).delete_namespaced_secret(
            name, namespace, _request_timeout=config_lib.DELETION_TIMEOUT)
        logger.debug(f'Deleted image pull secret {name!r}.')
    except Exception as e:  # pylint: disable=broad-except
        if getattr(e, 'status', None) == 404:
            return
        # Every teardown gets here, including clusters that never had a
        # Secret, so only warn when one is expected to exist.
        log = (logger.warning
               if provider_config.get(PROVIDER_CONFIG_KEY) else logger.debug)
        log(f'Failed to delete image pull secret {name!r} in namespace '
            f'{namespace!r}: {e}')
