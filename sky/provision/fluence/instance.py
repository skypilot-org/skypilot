"""Fluence instance provisioning."""

import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sky import exceptions
from sky import sky_logging
from sky.adaptors import fluence as fluence_adaptor
from sky.provision import common
from sky.provision.fluence import utils
from sky.utils import status_lib
from sky.utils import ux_utils

logger = sky_logging.init_logger(__name__)

POLL_INTERVAL_SECONDS = 5
# Fluence reports a typical launch time of about a minute; allow far more.
MAX_WAIT_FOR_RUNNING_SECONDS = 15 * 60
MAX_WAIT_FOR_TERMINATION_SECONDS = 5 * 60
# How many offers to try before giving up, when the first ones have no
# capacity left.
MAX_OFFER_ATTEMPTS = 3

CLUSTER_LABEL = 'skypilot-cluster'
NODE_LABEL = 'skypilot-node'
HEAD_NODE = 'head'

# Instance statuses of the Fluence API.
_STATUS_MAP = {
    'pending': status_lib.ClusterStatus.INIT,
    'provisioning': status_lib.ClusterStatus.INIT,
    'running': status_lib.ClusterStatus.UP,
    'updating': status_lib.ClusterStatus.UP,
    # The instance is being deleted; treat it as gone.
    'terminating': None,
    'ended': None,
    'failed': None,
}
# The maximum length of an instance name in the Fluence API.
MAX_NAME_LENGTH = 25


def _client() -> fluence_adaptor.FluenceClient:
    return fluence_adaptor.FluenceClient()


def _cluster_instances(cluster_name_on_cloud: str,
                       live_only: bool = True) -> List[Dict[str, Any]]:
    """Returns the cluster's instances as Fluence reports them."""
    filters: Dict[str, Any] = {
        'workload': 'vm',
        'label': f'{CLUSTER_LABEL}={cluster_name_on_cloud}',
    }
    if live_only:
        filters['live'] = 'true'
    return _client().list_instances(**filters)


def _is_head(instance: Dict[str, Any]) -> bool:
    return (instance.get('labels') or {}).get(NODE_LABEL) == HEAD_NODE


def _failure_text(instance: Dict[str, Any]) -> str:
    failure = instance.get('failure')
    detail = instance.get('statusDetail', 'unknown')
    if failure:
        return f'{detail}: {failure}'
    return str(detail)


def _max_hourly_cost(node_config: Dict[str, Any]) -> Optional[float]:
    """The user's price limit for the instance, if there is one."""
    value = node_config.get('MaxHourlyCost')
    if value is None or str(value).strip() == '':
        return None
    return float(value)


def _find_offers(
        shape: utils.FluenceShape,
        region: str,
        client: fluence_adaptor.FluenceClient,
        max_hourly_cost: Optional[float] = None) -> List[Dict[str, Any]]:
    """Returns the offers that match the shape, cheapest first.

    Offers that cost more than max_hourly_cost are left out, so a price that
    went up since the catalog was built cannot push a launch past the limit.
    """
    offers = client.list_offers(workload='vm',
                                rentalType='on_demand',
                                gpuVendor=shape.vendor,
                                gpuModel=shape.model,
                                gpuVramGib=shape.vram_gib,
                                gpuCount=shape.gpu_count,
                                minVcpu=shape.vcpus,
                                minMemoryGib=shape.memory_gib,
                                regionLabel=region,
                                nodes=1,
                                sort='price',
                                order='asc')
    matching = []
    for offer in offers:
        gpu = offer['hardware']['gpu']
        if (gpu.get('interface') or 'undeclared').lower() != shape.interface:
            continue
        if offer['availability']['status'] == 'sold_out':
            continue
        if (max_hourly_cost is not None and
                float(offer['price']['perHour']) > max_hourly_cost):
            continue
        matching.append(offer)
    # Prefer offers with exactly the hardware of the instance type.
    matching.sort(
        key=lambda o: (o['hardware']['vcpu'] != shape.vcpus or o['hardware'][
            'memoryGib'] != shape.memory_gib, float(o['price']['perHour'])))
    return matching


def _pick_os_image(offer: Dict[str, Any], image_id: Optional[str]) -> str:
    """Chooses the OS image: the user's, else the newest CUDA image."""
    images = offer.get('osImages') or []
    if image_id:
        return image_id
    cuda_images = sorted((i for i in images if 'cuda' in i.lower()),
                         reverse=True)
    if cuda_images:
        return cuda_images[0]
    if images:
        return sorted(images, reverse=True)[0]
    # Let the API choose its default Ubuntu image.
    return ''


def _disk_gib(offer: Dict[str, Any], requested: Optional[int]) -> Optional[int]:
    """The disk size to ask for, or None to keep the offer's own disk."""
    disk = (offer.get('capabilities') or {}).get('disk')
    if not requested or not disk:
        return None
    min_gib = disk.get('minGib', requested)
    max_gib = disk.get('maxGib', requested)
    step = max(int(disk.get('stepGib') or 1), 1)
    size = min(max(requested, min_gib), max_gib)
    # Round up to the step.
    size = min_gib + -(-(size - min_gib) // step) * step
    return min(size, max_gib)


def _create_instance(
    client: fluence_adaptor.FluenceClient,
    offer: Dict[str, Any],
    shape: utils.FluenceShape,
    cluster_name_on_cloud: str,
    node_config: Dict[str, Any],
) -> Dict[str, Any]:
    vm: Dict[str, Any] = {'sshKey': node_config['PublicKey'].strip()}
    os_image = _pick_os_image(offer, node_config.get('ImageId'))
    if os_image:
        vm['osImage'] = os_image
    disk_gib = _disk_gib(offer, node_config.get('DiskSize'))
    if disk_gib is not None:
        vm['diskGib'] = disk_gib
    body = {
        'name': cluster_name_on_cloud[:MAX_NAME_LENGTH],
        'requirements': {
            'workload': 'vm',
            'rentalType': 'on_demand',
            'gpu': {
                'vendor': shape.vendor,
                'model': shape.model,
                'count': shape.gpu_count,
                'vramGib': shape.vram_gib,
                'interface': shape.interface,
            },
            'offerId': offer['id'],
            'maxPricePerHour': offer['price']['perHour'],
        },
        'vm': vm,
        'labels': {
            CLUSTER_LABEL: cluster_name_on_cloud,
            NODE_LABEL: HEAD_NODE,
        },
    }
    return client.create_instance(body, f'skypilot-{uuid.uuid4()}')


def _wait_for_running(client: fluence_adaptor.FluenceClient,
                      instance_id: str) -> Dict[str, Any]:
    """Waits until the instance runs; raises if it ends or times out."""
    deadline = time.time() + MAX_WAIT_FOR_RUNNING_SECONDS
    while time.time() < deadline:
        instance = client.get_instance(instance_id)
        status = instance['status']
        if status == 'running':
            return instance
        if instance.get('isTerminal') or status == 'terminating':
            raise exceptions.ResourcesUnavailableError(
                f'Fluence instance {instance_id} ended before it ran '
                f'({_failure_text(instance)}).')
        logger.info(f'Waiting for Fluence instance {instance_id}: {status}.')
        time.sleep(POLL_INTERVAL_SECONDS)
    # Do not leave an instance that may bill behind.
    try:
        client.delete_instance(instance_id)
    except fluence_adaptor.FluenceAPIError as e:
        logger.warning(f'Could not delete instance {instance_id}: {e}')
    raise exceptions.ResourcesUnavailableError(
        f'Timed out waiting for Fluence instance {instance_id} to run.')


def run_instances(
    region: str,
    cluster_name: str,
    cluster_name_on_cloud: str,
    config: common.ProvisionConfig,
) -> common.ProvisionRecord:
    """Runs instances for the given cluster."""
    del cluster_name  # unused
    if config.count > 1:
        raise ValueError('Fluence supports one node per cluster, but '
                         f'{config.count} nodes were requested.')
    client = _client()

    existing = _cluster_instances(cluster_name_on_cloud)
    running = [i for i in existing if i['status'] != 'terminating']
    if running:
        head = next((i for i in running if _is_head(i)), running[0])
        logger.info(f'Cluster {cluster_name_on_cloud} already has an instance, '
                    'no need to start another.')
        if head['status'] != 'running':
            _wait_for_running(client, head['id'])
        return common.ProvisionRecord(provider_name='fluence',
                                      cluster_name=cluster_name_on_cloud,
                                      region=region,
                                      zone=None,
                                      head_instance_id=head['id'],
                                      resumed_instance_ids=[],
                                      created_instance_ids=[])

    instance_type = config.node_config['InstanceType']
    shape = utils.parse_instance_type(instance_type)
    try:
        max_hourly_cost = _max_hourly_cost(config.node_config)
        offers = _find_offers(shape, region, client, max_hourly_cost)
        if not offers:
            limit = ('' if max_hourly_cost is None else
                     f' at or under ${max_hourly_cost}/hr')
            raise exceptions.ResourcesUnavailableError(
                f'No Fluence offer for {instance_type} is available in '
                f'{region}{limit}.')
        last_error: Optional[Exception] = None
        for offer in offers[:MAX_OFFER_ATTEMPTS]:
            try:
                instance = _create_instance(client, offer, shape,
                                            cluster_name_on_cloud,
                                            config.node_config)
                instance_id = instance['id']
                logger.info(f'Launched Fluence instance {instance_id}.')
                _wait_for_running(client, instance_id)
                return common.ProvisionRecord(
                    provider_name='fluence',
                    cluster_name=cluster_name_on_cloud,
                    region=region,
                    zone=None,
                    head_instance_id=instance_id,
                    resumed_instance_ids=[],
                    created_instance_ids=[instance_id])
            except fluence_adaptor.FluenceAPIError as e:
                # Authentication, balance and similar errors do not depend on
                # the offer, so trying another one cannot help.
                if e.code not in ('no_offer_matches', 'offer_not_found',
                                  'provider_unavailable', 'creation_disabled',
                                  'rate_limited'):
                    raise
                logger.warning(f'Fluence offer {offer["id"]} refused: {e}')
                last_error = e
            except exceptions.ResourcesUnavailableError as e:
                logger.warning(f'Fluence offer {offer["id"]} failed: {e}')
                last_error = e
        raise exceptions.ResourcesUnavailableError(
            f'Could not launch {instance_type} on Fluence in {region}. '
            f'Last error: {last_error}') from last_error
    except fluence_adaptor.FluenceAPIError as e:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.ResourcesUnavailableError(
                f'Failed to launch {instance_type} on Fluence in {region}: '
                f'{e}') from e


def wait_instances(
    region: str,
    cluster_name_on_cloud: str,
    state: Optional[status_lib.ClusterStatus],
) -> None:
    # Waiting for the instance to run is already done in run_instances.
    del region, cluster_name_on_cloud, state


def stop_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    raise NotImplementedError()


def terminate_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    """See sky/provision/__init__.py"""
    del provider_config  # unused
    client = _client()
    instances = [
        i for i in _cluster_instances(cluster_name_on_cloud)
        if not (worker_only and _is_head(i))
    ]
    if not instances:
        logger.info(f'No Fluence instances found for {cluster_name_on_cloud}.')
        return
    for instance in instances:
        if instance['status'] == 'terminating':
            continue
        try:
            client.delete_instance(instance['id'])
        except fluence_adaptor.FluenceAPIError as e:
            if e.code == 'instance_not_found':
                continue
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(
                    f'Failed to terminate Fluence instance {instance["id"]}: '
                    f'{e}') from e
        logger.info(f'Terminating Fluence instance {instance["id"]}.')

    deadline = time.time() + MAX_WAIT_FOR_TERMINATION_SECONDS
    while time.time() < deadline:
        remaining = [
            i for i in _cluster_instances(cluster_name_on_cloud)
            if not (worker_only and _is_head(i))
        ]
        if not remaining:
            logger.info('All Fluence instances have been terminated.')
            return
        time.sleep(POLL_INTERVAL_SECONDS)
    logger.warning(f'Timed out waiting for the instances of '
                   f'{cluster_name_on_cloud} to terminate.')


def get_cluster_info(
    region: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
) -> common.ClusterInfo:
    del region  # unused
    instances: Dict[str, List[common.InstanceInfo]] = {}
    head_instance_id = None
    ssh_user = None
    for instance in _cluster_instances(cluster_name_on_cloud):
        if instance['status'] != 'running':
            continue
        connection = instance.get('connection') or {}
        host = connection.get('host')
        if not host:
            continue
        instance_id = instance['id']
        instances[instance_id] = [
            common.InstanceInfo(instance_id=instance_id,
                                internal_ip='NOT_SUPPORTED',
                                external_ip=host,
                                ssh_port=int(connection.get('port') or 22),
                                tags={'provider': 'fluence'})
        ]
        if _is_head(instance):
            head_instance_id = instance_id
            ssh_user = connection.get('user')
    return common.ClusterInfo(instances=instances,
                              head_instance_id=head_instance_id,
                              provider_name='fluence',
                              provider_config=provider_config,
                              ssh_user=ssh_user)


def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional['status_lib.ClusterStatus'], Optional[str]]]:
    """See sky/provision/__init__.py"""
    assert provider_config is not None, (cluster_name_on_cloud, provider_config)
    del cluster_name, retry_if_missing  # unused
    statuses: Dict[str, Tuple[Optional[status_lib.ClusterStatus],
                              Optional[str]]] = {}
    for instance in _cluster_instances(cluster_name_on_cloud,
                                       live_only=non_terminated_only):
        # A status that the API adds later counts as INIT, not as gone.
        status = _STATUS_MAP.get(instance['status'],
                                 status_lib.ClusterStatus.INIT)
        if non_terminated_only and status is None:
            continue
        reason = (_failure_text(instance) if instance.get('failure') else None)
        statuses[instance['id']] = (status, reason)
    return statuses


def cleanup_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    del cluster_name_on_cloud, ports, provider_config  # Unused.
