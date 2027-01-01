"""Daytona sandbox provisioning."""

import time
from typing import Any, Dict, List, Optional, Tuple

from sky import sky_logging
from sky.provision import common
from sky.provision.daytona import utils
from sky.utils import command_runner
from sky.utils import status_lib

PROVIDER_NAME = 'daytona'

# Tag of the head instance with the Unix time when the SSH access token in
# ClusterInfo.ssh_user expires.
_SSH_TOKEN_EXPIRES_AT_TAG = 'ssh_token_expires_at'
# Renew a token that expires sooner than this. It leaves time for the SSH
# config that `sky status` writes on the client, which has the token too.
_SSH_TOKEN_RENEWAL_SECONDS = 12 * 60 * 60

logger = sky_logging.init_logger(__name__)


def _non_terminated_sandboxes(
        cluster_name_on_cloud: str) -> Dict[str, Dict[str, Any]]:
    sandboxes = {}
    for sandbox in utils.list_cluster_sandboxes(cluster_name_on_cloud):
        status = utils.to_cluster_status(sandbox.get('state'))
        if status is None:
            continue
        sandboxes[sandbox['id']] = sandbox
    return sandboxes


def run_instances(
    region: str,
    cluster_name: str,
    cluster_name_on_cloud: str,
    config: common.ProvisionConfig,
) -> common.ProvisionRecord:
    """Provisions a sandbox for the cluster.

    Daytona clusters are single-node: one sandbox per cluster. If a
    sandbox labeled with the cluster name already exists, it is reused.
    """
    del cluster_name  # unused
    if config.count > 1:
        raise utils.DaytonaError('Daytona does not support multi-node clusters '
                                 f'(requested {config.count} nodes).')

    existing = _non_terminated_sandboxes(cluster_name_on_cloud)
    if existing:
        sandbox_id = next(iter(existing))
        logger.debug(f'Reusing existing sandbox {sandbox_id} for cluster '
                     f'{cluster_name_on_cloud}')
        utils.wait_for_sandbox_started(sandbox_id)
        return common.ProvisionRecord(
            provider_name=PROVIDER_NAME,
            cluster_name=cluster_name_on_cloud,
            region=region,
            zone=None,
            head_instance_id=sandbox_id,
            resumed_instance_ids=[],
            created_instance_ids=[],
        )

    node_config = config.node_config
    instance_type = node_config.get('InstanceType')
    if not instance_type:
        raise utils.DaytonaError('InstanceType is not set in node_config.')

    image_id = node_config.get('ImageId') or None
    disk_size = node_config.get('DiskSize')
    use_spot = bool(node_config.get('Preemptible', False))

    sandbox_id = utils.launch_sandbox(
        cluster_name_on_cloud=cluster_name_on_cloud,
        instance_type=instance_type,
        region=region,
        use_spot=use_spot,
        disk_size=disk_size,
        image_id=image_id,
    )
    logger.debug(f'Created sandbox {sandbox_id} for cluster '
                 f'{cluster_name_on_cloud}')
    try:
        utils.wait_for_sandbox_started(sandbox_id)
        utils.wait_for_sandbox_listed(cluster_name_on_cloud, sandbox_id)
    except Exception:
        # Do not leave this to terminate_instances(): it may not find a
        # sandbox this new, and the sandbox would keep running unnoticed.
        utils.delete_sandbox(sandbox_id)
        raise

    return common.ProvisionRecord(
        provider_name=PROVIDER_NAME,
        cluster_name=cluster_name_on_cloud,
        region=region,
        zone=None,
        head_instance_id=sandbox_id,
        resumed_instance_ids=[],
        created_instance_ids=[sandbox_id],
    )


def wait_instances(region: str, cluster_name_on_cloud: str,
                   state: Optional[status_lib.ClusterStatus]) -> None:
    """Waiting is handled in run_instances(); no-op."""
    del region, cluster_name_on_cloud, state  # unused


def terminate_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[dict] = None,
    worker_only: bool = False,
) -> None:
    """Deletes all sandboxes belonging to the cluster."""
    del provider_config, worker_only  # unused
    for sandbox in utils.list_cluster_sandboxes(cluster_name_on_cloud):
        sandbox_id = sandbox['id']
        logger.debug(f'Deleting sandbox {sandbox_id} for cluster '
                     f'{cluster_name_on_cloud}')
        utils.delete_sandbox(sandbox_id)


def stop_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    """Stopping is not supported: Daytona GPU sandboxes are deleted on
    stop, so SkyPilot treats Daytona clusters as non-stoppable."""
    raise NotImplementedError('stop_instances is not supported for Daytona.')


def get_cluster_info(
    region: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
) -> common.ClusterInfo:
    """Returns cluster info with SSH connection details.

    Daytona SSH uses per-sandbox access tokens as the SSH username against
    the shared SSH gateway. A fresh token is issued on each call and
    returned via `ClusterInfo.ssh_user`, which overrides the static
    `auth.ssh_user` from the cluster YAML.
    """
    del region  # unused
    instances: Dict[str, List[common.InstanceInfo]] = {}
    head_instance_id = None
    ssh_user = None

    for sandbox_id, sandbox in _non_terminated_sandboxes(
            cluster_name_on_cloud).items():
        state = (sandbox.get('state') or '').lower()
        if state != 'started':
            logger.debug(f'Skipping sandbox {sandbox_id} in state {state!r}')
            continue
        tags = {}
        if head_instance_id is None:
            head_instance_id = sandbox_id
            ssh_user, expires_at = utils.create_ssh_token(sandbox_id)
            tags[_SSH_TOKEN_EXPIRES_AT_TAG] = str(expires_at)
        instances[sandbox_id] = [
            common.InstanceInfo(
                instance_id=sandbox_id,
                internal_ip=utils.SSH_GATEWAY_HOST,
                external_ip=utils.SSH_GATEWAY_HOST,
                ssh_port=utils.SSH_GATEWAY_PORT,
                tags=tags,
            )
        ]

    return common.ClusterInfo(
        instances=instances,
        head_instance_id=head_instance_id,
        provider_name=PROVIDER_NAME,
        provider_config=provider_config,
        ssh_user=ssh_user,
    )


def get_command_runners(
    cluster_info: common.ClusterInfo,
    **credentials: Any,
) -> List[command_runner.CommandRunner]:
    """Returns the SSH runners, after renewing the access token if needed.

    An access token lasts for a day at most, while the backend keeps
    `cluster_info` in the cluster handle for as long as the cluster exists. So
    the token is renewed in place: the next status refresh saves the handle.
    """
    head = cluster_info.get_head_instance()
    if head is not None:
        expires_at = float(head.tags.get(_SSH_TOKEN_EXPIRES_AT_TAG, 0))
        if expires_at - time.time() < _SSH_TOKEN_RENEWAL_SECONDS:
            try:
                cluster_info.ssh_user, expires_at = utils.create_ssh_token(
                    head.instance_id)
                head.tags[_SSH_TOKEN_EXPIRES_AT_TAG] = str(expires_at)
            except utils.DaytonaError as e:
                # The current token may still work.
                logger.warning('Failed to renew the SSH access token of '
                               f'sandbox {head.instance_id}: {e}')
    if cluster_info.ssh_user is not None:
        # Usually read from the handle and not issued in this process.
        sky_logging.register_sensitive_value(cluster_info.ssh_user)
        credentials = {**credentials, 'ssh_user': cluster_info.ssh_user}
    return command_runner.SSHCommandRunner.make_runner_list(
        node_list=zip(cluster_info.get_feasible_ips(),
                      cluster_info.get_ssh_ports()),
        **credentials,
    )


def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[dict] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional['status_lib.ClusterStatus'], Optional[str]]]:
    """Returns the statuses of the cluster's sandboxes."""
    del cluster_name, provider_config, retry_if_missing  # unused
    statuses: Dict[str, Tuple[Optional['status_lib.ClusterStatus'],
                              Optional[str]]] = {}
    for sandbox in utils.list_cluster_sandboxes(cluster_name_on_cloud):
        status = utils.to_cluster_status(sandbox.get('state'))
        if non_terminated_only and status is None:
            continue
        statuses[sandbox['id']] = (status, sandbox.get('errorReason'))
    return statuses


def open_ports(
    cluster_name_on_cloud: str,
    ports: list,
    provider_config: Optional[dict] = None,
) -> None:
    """Opening ports is not supported for Daytona."""
    raise NotImplementedError('open_ports is not supported for Daytona.')


def cleanup_ports(
    cluster_name_on_cloud: str,
    provider_config: Optional[dict] = None,
    ports: Optional[list] = None,
) -> None:
    """Cleanup ports. Not supported for Daytona."""
    raise NotImplementedError('cleanup_ports is not supported for Daytona.')


def cleanup_custom_multi_network(
    cluster_name_on_cloud: str,
    provider_config: Dict[str, Any],
    failover: bool = False,
) -> None:
    """Cleanup custom multi-network. Not supported for Daytona."""
    raise NotImplementedError(
        'cleanup_custom_multi_network is not supported for Daytona.')
