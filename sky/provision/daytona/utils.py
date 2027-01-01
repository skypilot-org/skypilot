"""Daytona API client helpers for the SkyPilot provisioner.

Daytona (https://www.daytona.io) runs sandboxes: isolated cloud
environments with per-second billing. This module wraps the small subset
of the Daytona REST API that SkyPilot needs: creating sandboxes, listing
them by label, deleting them, and issuing SSH access tokens.

Authentication uses an API key from the ``DAYTONA_API_KEY`` environment
variable or the ``~/.daytona/api_key`` file. SSH access to a sandbox uses
short-lived tokens issued per sandbox and consumed as the SSH username
against the ``ssh.app.daytona.io`` gateway; no SSH key registration with
the cloud is required.
"""

import functools
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from sky import catalog
from sky import sky_logging
from sky.utils import status_lib

logger = sky_logging.init_logger(__name__)

DEFAULT_API_URL = 'https://app.daytona.io/api'
ENV_API_KEY = 'DAYTONA_API_KEY'
ENV_API_URL = 'DAYTONA_API_URL'
CREDENTIALS_PATH = '~/.daytona/api_key'

SSH_GATEWAY_HOST = 'ssh.app.daytona.io'
SSH_GATEWAY_PORT = 22
# SSH access tokens double as the SSH username. One day is the longest expiry
# the API accepts; instance.get_command_runners() renews the token of a cluster
# that lives longer.
SSH_TOKEN_EXPIRES_MINUTES = 24 * 60

# Label used to associate sandboxes with a SkyPilot cluster.
CLUSTER_LABEL = 'skypilot-cluster'

# Default sandbox image. Sandboxes are created through the dynamic image
# build path (`buildInfo` with a `FROM <image>` Dockerfile): it is the
# create mode that allows custom vCPU/memory/disk resources, which are
# required so that provisioned sandboxes match the catalog's priced
# shapes. Builds are cached per image, so subsequent launches are fast.
DEFAULT_IMAGE = 'daytonaio/sandbox:latest'
# The packages that SkyPilot needs on a cluster. The default image has them.
_IMAGE_SYSTEM_PACKAGES = ('sudo', 'rsync', 'curl', 'procps', 'patch', 'lsof')

_TIMEOUT = 60
_LAUNCH_TIMEOUT = 20 * 60  # GPU sandboxes may wait for capacity.
_POLL_INTERVAL = 5
# How long to wait for a sandbox to show up in the list, and to finish a state
# change that blocks its deletion. Both normally take a few seconds.
_SETTLE_TIMEOUT = 60
_SETTLE_POLL_INTERVAL = 1


class DaytonaError(Exception):
    """Raised when a Daytona API call fails."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        # The HTTP status of the response. None if there was no response.
        self.status_code = status_code


def get_credentials_path() -> str:
    return CREDENTIALS_PATH


def get_api_key() -> str:
    """Returns the Daytona API key from the env var or credentials file."""
    api_key = os.environ.get(ENV_API_KEY)
    if api_key:
        return api_key.strip()
    path = os.path.expanduser(CREDENTIALS_PATH)
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            api_key = f.read().strip()
        if api_key:
            return api_key
    raise DaytonaError(
        f'Daytona API key not found. Set {ENV_API_KEY} or create '
        f'{CREDENTIALS_PATH}.')


def get_api_url() -> str:
    return os.environ.get(ENV_API_URL, DEFAULT_API_URL).rstrip('/')


def _headers() -> Dict[str, str]:
    return {
        'Authorization': f'Bearer {get_api_key()}',
        'Content-Type': 'application/json',
    }


def _request(method: str,
             path: str,
             params: Optional[Dict[str, Any]] = None,
             body: Optional[Dict[str, Any]] = None,
             timeout: int = _TIMEOUT) -> Any:
    url = f'{get_api_url()}{path}'
    try:
        response = requests.request(method,
                                    url,
                                    headers=_headers(),
                                    params=params,
                                    json=body,
                                    timeout=timeout)
    except requests.exceptions.RequestException as e:
        raise DaytonaError(f'Daytona API request failed: {method} '
                           f'{path}: {e}') from e
    if response.status_code >= 400:
        raise DaytonaError(
            f'Daytona API error {response.status_code} on {method} {path}: '
            f'{response.text[:300]}',
            status_code=response.status_code)
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


def to_cluster_status(
        state: Optional[str]) -> Optional['status_lib.ClusterStatus']:
    """Maps a Daytona sandbox state to a SkyPilot cluster status."""
    if state is None:
        return None
    state = state.lower()
    if state in ('started',):
        return status_lib.ClusterStatus.UP
    # Some states (e.g. forking, pausing, paused, resuming) only occur for
    # VM sandboxes, which this provisioner never creates; they are mapped
    # defensively in case they ever appear on a listed sandbox.
    if state in ('creating', 'restoring', 'pulling_snapshot', 'starting',
                 'unknown', 'pending_build', 'building_snapshot', 'resizing',
                 'snapshotting', 'forking', 'resuming'):
        return status_lib.ClusterStatus.INIT
    if state in ('stopped', 'stopping', 'archiving', 'archived', 'pausing',
                 'paused'):
        return status_lib.ClusterStatus.STOPPED
    if state in ('error', 'build_failed'):
        return status_lib.ClusterStatus.INIT
    if state in ('destroyed', 'destroying', 'deleted'):
        return None
    logger.debug(f'Unrecognized Daytona sandbox state: {state}')
    return status_lib.ClusterStatus.INIT


@functools.lru_cache(maxsize=1)
def _get_organization_id() -> str:
    """Resolves the organization ID of the configured API key."""
    data = _request('GET', '/api-keys/current')
    organization_id = data.get('organizationId')
    if not organization_id:
        raise DaytonaError(
            f'API key response is missing organizationId: {data}')
    return organization_id


def check_gpu_capacity(daytona_gpu: str, count: int, use_spot: bool) -> None:
    """Fails fast when the GPU fleet lacks capacity for the request.

    Without this check, a sandbox create for an exhausted GPU type waits
    for capacity to free up; failing fast instead lets SkyPilot fail over
    to other clouds immediately. Errors from the capacity endpoint itself
    are ignored: the create call remains the source of truth.
    """
    tier = 'availableSpot' if use_spot else 'availableOnDemand'
    try:
        organization_id = _get_organization_id()
        data = _request('GET', f'/organizations/{organization_id}/gpu-capacity')
        capacity_rows = data.get('capacity', [])
    except DaytonaError as e:
        logger.debug(f'GPU capacity check skipped: {e}')
        return
    for row in capacity_rows:
        if row.get('gpuType') != daytona_gpu:
            continue
        available = row.get(tier) or 0
        if available >= count:
            return
        raise DaytonaError(
            f'Insufficient Daytona capacity for {count}x {daytona_gpu} '
            f'({("spot" if use_spot else "on-demand")}): {available} '
            'GPU(s) currently available.')
    # The GPU type has no row in the capacity response. Fail open: the
    # check is advisory, and the create API is the authority on whether
    # the type is launchable.
    logger.debug(f'GPU type {daytona_gpu} not present in the capacity '
                 'response; proceeding to sandbox creation.')


def list_cluster_sandboxes(cluster_name_on_cloud: str) -> List[Dict[str, Any]]:
    """Lists sandboxes labeled with the given SkyPilot cluster name.

    Follows the list endpoint's cursor-based pagination until exhausted.

    The list endpoint is eventually consistent: for a few seconds, it misses a
    new sandbox and shows the old state of a changed one. So only the IDs are
    taken from it, and each sandbox is then read by ID.
    """
    labels = json.dumps({CLUSTER_LABEL: cluster_name_on_cloud})
    sandboxes = []
    cursor: Optional[str] = None
    while True:
        params: Dict[str, Any] = {'labels': labels}
        if cursor is not None:
            params['cursor'] = cursor
        data = _request('GET', '/sandbox', params=params)
        if isinstance(data, dict):
            items = data.get('items', [])
            cursor = data.get('nextCursor')
        else:
            items = data or []
            cursor = None
        for item in items:
            item_labels = item.get('labels') or {}
            # Defensive client-side filter in case the API ignores the query.
            if item_labels.get(CLUSTER_LABEL) != cluster_name_on_cloud:
                continue
            sandbox = get_sandbox(item['id'])
            if sandbox is not None:
                sandboxes.append(sandbox)
        if not cursor:
            return sandboxes


def get_sandbox(sandbox_id: str) -> Optional[Dict[str, Any]]:
    """Returns a sandbox by ID, or None if it does not exist (anymore)."""
    try:
        return _request('GET', f'/sandbox/{sandbox_id}')
    except DaytonaError as e:
        if e.status_code == 404:
            return None
        raise


def _catalog_shape(instance_type: str) -> Tuple[int, int]:
    """Returns the (vCPUs, memory GiB) of a GPU instance type."""
    cpus, memory = catalog.get_vcpus_mem_from_instance_type(instance_type,
                                                            clouds='daytona')
    if cpus is None or memory is None:
        raise DaytonaError(f'Unknown Daytona instance type: {instance_type}')
    return int(cpus), int(memory)


def _instance_type_to_create_body(instance_type: str,
                                  use_spot: bool) -> Dict[str, Any]:
    """Builds the sandbox create request body for an instance type.

    GPU instance types are named `<count>x-<GPU>` (e.g. `2x-H100`), CPU
    instance types `cpu-<vcpus>x-<mem>gb` (e.g. `cpu-4x-16gb`), matching
    the generated catalog.
    """
    body: Dict[str, Any] = {}
    if instance_type.startswith('cpu-'):
        if use_spot:
            raise DaytonaError(
                'Spot is only supported for GPU sandboxes on Daytona.')
        parts = instance_type[len('cpu-'):].split('-')
        cpus = int(parts[0].rstrip('x'))
        memory = int(parts[1].rstrip('gb'))
        body.update({'cpu': cpus, 'memory': memory})
        return body

    # GPU instance types are `<count>x-<Daytona GPU type>`; the vCPU and
    # memory shape comes from the catalog row so the provisioned sandbox
    # matches the priced one.
    count_str, daytona_gpu = instance_type.split('x-', maxsplit=1)
    gpu_count = int(count_str)
    cpus, memory = _catalog_shape(instance_type)
    body.update({
        'gpu': gpu_count,
        'gpuType': [daytona_gpu],
        'cpu': cpus,
        'memory': memory,
    })
    if use_spot:
        body['spot'] = True
    return body


def _dockerfile(image_id: Optional[str]) -> str:
    """Returns the Dockerfile that the sandbox image is built from.

    As on other clouds, a custom image has to be based on Debian or Ubuntu.
    """
    if image_id is None:
        return f'FROM {DEFAULT_IMAGE}'
    return (f'FROM {image_id}\n'
            'USER root\n'
            'RUN apt-get update && DEBIAN_FRONTEND=noninteractive '
            f'apt-get install -y {" ".join(_IMAGE_SYSTEM_PACKAGES)}\n')


def launch_sandbox(
    cluster_name_on_cloud: str,
    instance_type: str,
    region: str,
    use_spot: bool,
    disk_size: Optional[int] = None,
    image_id: Optional[str] = None,
) -> str:
    """Creates a sandbox for the cluster and returns its ID.

    The sandbox is labeled with the cluster name so that subsequent
    provisioner calls can find it. Auto-stop is disabled: SkyPilot manages
    the sandbox lifecycle (Daytona GPU sandboxes are deleted on stop).
    """
    body = _instance_type_to_create_body(instance_type, use_spot)
    is_gpu = 'gpu' in body
    if is_gpu:
        check_gpu_capacity(body['gpuType'][0], body['gpu'], use_spot)
    body['labels'] = {CLUSTER_LABEL: cluster_name_on_cloud}
    body['autoStopInterval'] = 0
    # GPU sandboxes must be ephemeral (deleted on stop); the create API
    # rejects them otherwise. SkyPilot never stops Daytona clusters (the
    # STOP feature is declared unsupported), so this only affects how the
    # platform would treat a stop, not SkyPilot's lifecycle.
    body['autoDeleteInterval'] = 0 if is_gpu else -1
    if disk_size is not None:
        if is_gpu:
            # GPU sandboxes support up to 512 GiB disk per GPU.
            body['disk'] = disk_size
        else:
            # CPU sandboxes accept any disk size up to a tier-dependent
            # per-sandbox cap (e.g. 10 GiB), which is below SkyPilot's
            # default disk_size. Apply explicitly requested sizes and let
            # the create API reject over-cap values with its own clear
            # quota error; when the size is SkyPilot's default (i.e. the
            # user did not ask for it), use the platform default instead.
            # Imported lazily to avoid a circular import
            # (sky.resources -> sky.clouds -> sky.provision.daytona).
            from sky import resources  # pylint: disable=import-outside-toplevel
            if disk_size != resources.DEFAULT_DISK_SIZE_GB:
                body['disk'] = disk_size
            else:
                logger.debug(
                    'Skipping default disk size for Daytona CPU sandbox; '
                    'using the platform default.')
    body['buildInfo'] = {'dockerfileContent': _dockerfile(image_id)}
    if instance_type.startswith('cpu-') and region:
        # CPU sandboxes run in shared regions (e.g. us, eu). GPU sandboxes
        # run in the Earth region and ignore the target.
        body['target'] = region
    logger.debug(f'Creating Daytona sandbox: {body}')
    data = _request('POST', '/sandbox', body=body, timeout=_LAUNCH_TIMEOUT)
    sandbox_id = data.get('id')
    if not sandbox_id:
        raise DaytonaError(f'Sandbox creation returned no id: {data}')
    return sandbox_id


def wait_for_sandbox_started(sandbox_id: str,
                             timeout: int = _LAUNCH_TIMEOUT) -> None:
    """Waits until the sandbox reaches the `started` state."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        sandbox = get_sandbox(sandbox_id)
        if sandbox is None:
            raise DaytonaError(f'Sandbox {sandbox_id} no longer exists.')
        state = (sandbox.get('state') or '').lower()
        if state == 'started':
            return
        if state in ('error', 'build_failed', 'destroyed', 'deleted'):
            reason = sandbox.get('errorReason')
            raise DaytonaError(
                f'Sandbox {sandbox_id} entered state {state!r}: {reason}')
        time.sleep(_POLL_INTERVAL)
    raise DaytonaError(
        f'Sandbox {sandbox_id} did not start within {timeout} seconds.')


def wait_for_sandbox_listed(cluster_name_on_cloud: str,
                            sandbox_id: str,
                            timeout: int = _SETTLE_TIMEOUT) -> None:
    """Waits until list_cluster_sandboxes() finds a new sandbox.

    Every later operation on the cluster, including its termination, finds the
    sandbox that way.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        sandboxes = list_cluster_sandboxes(cluster_name_on_cloud)
        if any(sandbox['id'] == sandbox_id for sandbox in sandboxes):
            return
        time.sleep(_SETTLE_POLL_INTERVAL)
    raise DaytonaError(f'Sandbox {sandbox_id} did not show up in the sandbox '
                       f'list within {timeout} seconds.')


def delete_sandbox(sandbox_id: str, timeout: int = _SETTLE_TIMEOUT) -> None:
    """Deletes a sandbox. Safe to call on already-deleted sandboxes."""
    deadline = time.time() + timeout
    while True:
        try:
            _request('DELETE', f'/sandbox/{sandbox_id}')
            return
        except DaytonaError as e:
            if e.status_code == 404:
                return
            # 409: another state change is in progress, e.g. the sandbox is
            # still being created.
            if e.status_code != 409 or time.time() >= deadline:
                raise
        time.sleep(_SETTLE_POLL_INTERVAL)


def create_ssh_token(sandbox_id: str) -> Tuple[str, float]:
    """Issues an SSH access token for a sandbox.

    The token is used as the SSH username against the Daytona SSH gateway:
    `ssh <token>@ssh.app.daytona.io`.

    Returns:
        The token, and the Unix time when it expires.
    """
    expires_at = time.time() + SSH_TOKEN_EXPIRES_MINUTES * 60
    data = _request(
        'POST',
        f'/sandbox/{sandbox_id}/ssh-access',
        params={'expiresInMinutes': SSH_TOKEN_EXPIRES_MINUTES},
    )
    token = data.get('token')
    if not token:
        # Leave out the response: it repeats the token in `sshCommand`.
        raise DaytonaError('SSH access response has no token for sandbox '
                           f'{sandbox_id}.')
    # SkyPilot logs SSH usernames, but this one is a credential.
    sky_logging.register_sensitive_value(token)
    return token, expires_at
