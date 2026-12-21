"""EverXCloud instance provisioning.

An EverXCloud instance is an unprivileged Docker container reached through a
regional SSH relay. Only single-node clusters are supported, and instances
cannot be stopped (only terminated).
"""
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sky import sky_logging
from sky.provision import common
from sky.provision.everxcloud import utils
from sky.utils import status_lib

POLL_INTERVAL = 5
# A MIG slice is usually running within a minute; bare-metal hosts can take
# several minutes to pull the image.
BOOT_TIMEOUT_SECONDS = 900
DOCKER_IMAGE_PREFIX = 'docker:'

logger = sky_logging.init_logger(__name__)

# EverXCloud instance state -> SkyPilot cluster status. None means the
# instance is gone (or going away) and must not be reported.
STATUS_MAP: Dict[str, Optional[status_lib.ClusterStatus]] = {
    'requested': status_lib.ClusterStatus.INIT,
    'provisioning': status_lib.ClusterStatus.INIT,
    'booting': status_lib.ClusterStatus.INIT,
    'rescue': status_lib.ClusterStatus.INIT,
    'running': status_lib.ClusterStatus.UP,
    'stopped': status_lib.ClusterStatus.STOPPED,
    'hibernated': status_lib.ClusterStatus.STOPPED,
    'terminating': None,
    'terminated': None,
    'failed': None,
    'preempted': None,
}


def _head_name(cluster_name_on_cloud: str) -> str:
    return f'{cluster_name_on_cloud}-head'


def _live_instances(cluster_name_on_cloud: str) -> List[Dict[str, Any]]:
    """The cluster's instances that have not been terminated."""
    head_name = _head_name(cluster_name_on_cloud)
    instances = utils.get_client().list_instances_by_name_prefix(
        f'{cluster_name_on_cloud}-')
    return [
        i for i in instances if i.get('name') == head_name and STATUS_MAP.get(
            i.get('state', ''), status_lib.ClusterStatus.INIT) is not None
    ]


def _launch_body(config: common.ProvisionConfig, offer: Dict[str, Any],
                 name: str) -> Dict[str, Any]:
    image_id = config.node_config.get('ImageId')
    body: Dict[str, Any] = {
        'offer_id': offer['id'],
        'expected_hourly_price_micro': offer['hourly_price_micro'],
        'currency': 'USD',
        'ssh_key_id': config.authentication_config['ssh_key_id'],
        'name': name,
    }
    if image_id and image_id.startswith(DOCKER_IMAGE_PREFIX):
        body['custom_image'] = image_id[len(DOCKER_IMAGE_PREFIX):]
    else:
        body['template_id'] = image_id or utils.DEFAULT_TEMPLATE_ID
    if offer.get('interruptible'):
        body['mode'] = 'interruptible'
    return body


def _wait_until_running(client: Any, instance_id: str) -> Dict[str, Any]:
    deadline = time.time() + BOOT_TIMEOUT_SECONDS
    while True:
        instance = client.get_instance(instance_id)
        state = instance.get('state')
        if state == 'running' and (instance.get('ssh') or {}).get('host'):
            return instance
        if state in ('failed', 'terminated', 'terminating', 'preempted'):
            reason = instance.get('failure_reason') or state
            raise RuntimeError(
                f'EverXCloud instance {instance_id} did not start: {reason}')
        if time.time() > deadline:
            raise RuntimeError(f'Timed out waiting for EverXCloud instance '
                               f'{instance_id} (state: {state}).')
        logger.info(f'Waiting for instance {instance_id} (state: {state}).')
        time.sleep(POLL_INTERVAL)


def run_instances(region: str, cluster_name: str, cluster_name_on_cloud: str,
                  config: common.ProvisionConfig) -> common.ProvisionRecord:
    """Launches the head instance on the cheapest matching offer."""
    del cluster_name  # unused
    if config.count != 1:
        raise RuntimeError('EverXCloud supports single-node clusters only.')
    client = utils.get_client()

    existing = _live_instances(cluster_name_on_cloud)
    if existing:
        head_id = existing[0]['id']
        logger.info(f'Cluster {cluster_name_on_cloud} already has an '
                    f'instance ({head_id}).')
        _wait_until_running(client, head_id)
        return common.ProvisionRecord(provider_name='everxcloud',
                                      cluster_name=cluster_name_on_cloud,
                                      region=region,
                                      zone=None,
                                      head_instance_id=head_id,
                                      resumed_instance_ids=[],
                                      created_instance_ids=[])

    gpu_model, gpu_count = utils.parse_instance_type(
        config.node_config['InstanceType'])
    use_spot = bool(config.node_config.get('Preemptible'))
    image_id = config.node_config.get('ImageId')
    template_id = None
    if not (image_id and image_id.startswith(DOCKER_IMAGE_PREFIX)):
        template_id = image_id or utils.DEFAULT_TEMPLATE_ID

    max_hourly_price_micro = config.node_config.get('MaxHourlyPriceMicro')
    min_disk_gb = config.node_config.get('MinDiskGB')

    # Offers form a live marketplace: ids and prices change, so the offer is
    # chosen at launch time.
    offers = client.list_offers(gpu_model, gpu_count, region)
    offer = utils.select_offer(offers,
                               gpu_model=gpu_model,
                               gpu_count=gpu_count,
                               region=region,
                               use_spot=use_spot,
                               template_id=template_id,
                               max_hourly_price_micro=max_hourly_price_micro,
                               min_disk_gb=min_disk_gb)
    if offer is None:
        constraints = ''
        if max_hourly_price_micro is not None:
            constraints += (f' at or below '
                            f'${max_hourly_price_micro / 1e6:.2f}/h')
        if min_disk_gb is not None:
            constraints += f' with at least {min_disk_gb} GB of disk'
        raise utils.EverXCloudError(
            f'No available offer for {gpu_model} x{gpu_count} in region '
            f'{region}{constraints}.',
            code='no_offer')
    logger.info(f'Launching {gpu_model} x{gpu_count} in {region} at '
                f'${offer["hourly_price_micro"] / 1e6:.2f}/h.')

    body = _launch_body(config, offer, _head_name(cluster_name_on_cloud))
    created = client.create_instance(body, idempotency_key=str(uuid.uuid4()))
    instance_id = created['id']
    try:
        _wait_until_running(client, instance_id)
    except Exception:
        # Do not leave a billed instance behind.
        client.delete_instance(instance_id)
        raise
    return common.ProvisionRecord(provider_name='everxcloud',
                                  cluster_name=cluster_name_on_cloud,
                                  region=region,
                                  zone=None,
                                  head_instance_id=instance_id,
                                  resumed_instance_ids=[],
                                  created_instance_ids=[instance_id])


def wait_instances(region: str, cluster_name_on_cloud: str,
                   state: Optional[status_lib.ClusterStatus]) -> None:
    del region, cluster_name_on_cloud, state  # run_instances waits.


def stop_instances(cluster_name_on_cloud: str,
                   provider_config: Optional[Dict[str, Any]] = None,
                   worker_only: bool = False) -> None:
    del cluster_name_on_cloud, provider_config, worker_only  # unused
    raise NotImplementedError('Stopping instances is not supported on '
                              'EverXCloud; use `sky down`.')


def terminate_instances(cluster_name_on_cloud: str,
                        provider_config: Optional[Dict[str, Any]] = None,
                        worker_only: bool = False) -> None:
    """Terminates the cluster's instance (DELETE is idempotent)."""
    del provider_config
    if worker_only:
        return  # Single node: the head is the only instance.
    client = utils.get_client()
    for instance in _live_instances(cluster_name_on_cloud):
        logger.debug(f'Terminating EverXCloud instance {instance["id"]}.')
        client.delete_instance(instance['id'])


def get_cluster_info(
        region: str,
        cluster_name_on_cloud: str,
        provider_config: Optional[Dict[str, Any]] = None) -> common.ClusterInfo:
    del region, provider_config  # unused
    instances: Dict[str, List[common.InstanceInfo]] = {}
    head_instance_id = None
    ssh_user = None
    for instance in _live_instances(cluster_name_on_cloud):
        ssh = instance.get('ssh') or {}
        if instance.get('state') != 'running' or not ssh.get('host'):
            continue
        instance_id = instance['id']
        instances[instance_id] = [
            common.InstanceInfo(
                instance_id=instance_id,
                # The container is only reachable through the SSH relay.
                internal_ip='127.0.0.1',
                external_ip=ssh['host'],
                ssh_port=int(ssh['port']),
                tags={},
                node_name=instance.get('name'),
            )
        ]
        head_instance_id = instance_id
        ssh_user = ssh.get('user')
    return common.ClusterInfo(instances=instances,
                              head_instance_id=head_instance_id,
                              provider_name='everxcloud',
                              ssh_user=ssh_user)


def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional[status_lib.ClusterStatus], Optional[str]]]:
    del cluster_name, provider_config, retry_if_missing  # unused
    head_name = _head_name(cluster_name_on_cloud)
    result: Dict[str, Tuple[Optional[status_lib.ClusterStatus],
                            Optional[str]]] = {}
    for instance in utils.get_client().list_instances_by_name_prefix(
            f'{cluster_name_on_cloud}-'):
        if instance.get('name') != head_name:
            continue
        status = STATUS_MAP.get(instance.get('state', ''),
                                status_lib.ClusterStatus.INIT)
        if status is None and non_terminated_only:
            continue
        result[instance['id']] = (status, instance.get('failure_reason'))
    return result


def open_ports(cluster_name_on_cloud: str,
               ports: List[str],
               provider_config: Optional[Dict[str, Any]] = None) -> None:
    del cluster_name_on_cloud, ports, provider_config  # unused
    raise NotImplementedError(
        'EverXCloud only exposes the SSH port (22); opening ports is not '
        'supported.')


def cleanup_ports(cluster_name_on_cloud: str,
                  ports: List[str],
                  provider_config: Optional[Dict[str, Any]] = None) -> None:
    del cluster_name_on_cloud, ports, provider_config  # unused
