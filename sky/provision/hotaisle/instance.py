"""Hot Aisle instance provisioning."""

import time
from typing import Any, Dict, List, Optional, Tuple

from sky import sky_logging
from sky.catalog import hotaisle_catalog
from sky.provision import common
from sky.provision.hotaisle import hotaisle_utils as utils
from sky.utils import common_utils
from sky.utils import status_lib
from sky.utils import ux_utils

POLL_INTERVAL = 5
_CLUSTER_MARKER = 'skypilot-cluster'

logger = sky_logging.init_logger(__name__)


def _description(cluster_name_on_cloud: str, role: str) -> str:
    return f'{_CLUSTER_MARKER}:{cluster_name_on_cloud}:{role}'


def _description_role(description: Optional[str],
                      cluster_name_on_cloud: str) -> Optional[str]:
    if description is None:
        return None
    prefix = f'{_CLUSTER_MARKER}:{cluster_name_on_cloud}:'
    if not description.startswith(prefix):
        return None
    return description[len(prefix):]


def _get_ssh_access(vm: Dict[str, Any]) -> Dict[str, Any]:
    return vm.get('ssh_access') or {
        'ip_address': vm.get('ip_address'),
        'port': 22,
    }


def _filter_instances(
        cluster_name_on_cloud: str,
        status_filters: Optional[List[str]] = None
) -> Dict[str, Dict[str, Any]]:
    client = utils.HotAisleClient()
    instances: Dict[str, Dict[str, Any]] = {}
    for vm in client.list_virtual_machines():
        name = vm['name']
        role = _description_role(vm.get('description'), cluster_name_on_cloud)
        if role is None:
            continue
        try:
            state = client.get_virtual_machine_state(name)
        except utils.HotAisleAPIError as e:
            if e.code == 404:
                continue
            raise
        if status_filters is not None and state not in status_filters:
            continue
        vm['state'] = state
        vm['skypilot_role'] = role
        instances[name] = vm
    return instances


def _get_head_instance_id(
        instances: Dict[str, Dict[str, Any]]) -> Optional[str]:
    head_instance_id = None
    for inst_id, inst in instances.items():
        if inst.get('skypilot_role') == 'head':
            if head_instance_id is not None:
                raise RuntimeError('Multiple Hot Aisle head VMs found for '
                                   'this SkyPilot cluster.')
            head_instance_id = inst_id
    return head_instance_id


def _status_to_skypilot(state: str) -> Optional['status_lib.ClusterStatus']:
    state = state.lower()
    if state == 'running':
        return status_lib.ClusterStatus.UP
    if state in ('shut off', 'shutoff', 'stopped', 'off', 'paused'):
        return status_lib.ClusterStatus.STOPPED
    if state in ('deleted', 'terminated'):
        return None
    if state in ('provisioning', 'creating', 'starting', 'building'):
        return status_lib.ClusterStatus.INIT
    return status_lib.ClusterStatus.INIT


def _wait_for_state(cluster_name_on_cloud: str, count: int,
                    target_state: str) -> None:
    while True:
        instances = _filter_instances(cluster_name_on_cloud)
        if len(instances) < count:
            states = [inst.get('state') for inst in instances.values()]
            raise RuntimeError(
                f'Expected {count} Hot Aisle VMs for cluster '
                f'{cluster_name_on_cloud}, found {len(instances)} with '
                f'states {states}.')
        ready_instances = [
            inst for inst in instances.values()
            if inst.get('state') == target_state
        ]
        if len(ready_instances) >= count:
            return
        states = [inst.get('state') for inst in instances.values()]
        logger.info('Waiting for Hot Aisle VMs to be ready: '
                    f'({len(ready_instances)}/{count}). States: {states}')
        time.sleep(POLL_INTERVAL)


def _provision_vm(client: utils.HotAisleClient, specs: Dict[str, Any],
                  description: str) -> str:
    vm_name = client.provision_virtual_machine(specs)['name']
    try:
        client.update_virtual_machine(vm_name, description)
    except Exception as tag_error:  # pylint: disable=broad-except
        # Cluster teardown cannot discover a VM without its description.
        try:
            client.delete_virtual_machine(vm_name, force=True)
        except Exception as cleanup_error:  # pylint: disable=broad-except
            raise common.StopFailoverError(
                f'Failed to tag Hot Aisle VM {vm_name}: '
                f'{common_utils.format_exception(tag_error)}. '
                'Automatic deletion also failed: '
                f'{common_utils.format_exception(cleanup_error)}. '
                f'Please manually delete VM {vm_name} in Hot Aisle.'
            ) from cleanup_error
        raise
    return vm_name


def run_instances(region: str, cluster_name: str, cluster_name_on_cloud: str,
                  config: common.ProvisionConfig) -> common.ProvisionRecord:
    """Runs instances for the given cluster."""
    del cluster_name, region
    client = utils.HotAisleClient()
    instances = _filter_instances(cluster_name_on_cloud)
    if len(instances) > config.count:
        raise RuntimeError(
            f'Cluster {cluster_name_on_cloud} already has {len(instances)} '
            f'VMs, but {config.count} are required.')

    head_instance_id = _get_head_instance_id(instances)
    if head_instance_id is None and instances:
        head_instance_id = next(iter(instances))
        logger.info(f'Promoting Hot Aisle VM {head_instance_id} to head.')
        client.update_virtual_machine(
            head_instance_id, _description(cluster_name_on_cloud, 'head'))
        instances[head_instance_id]['skypilot_role'] = 'head'

    resumed_instance_ids = []
    for inst_id, inst in instances.items():
        if inst.get('state') != 'running':
            logger.info(f'Starting Hot Aisle VM {inst_id}.')
            client.start_virtual_machine(inst_id)
            resumed_instance_ids.append(inst_id)

    created_instance_ids = []
    to_start_count = config.count - len(instances)
    if to_start_count < 0:
        raise RuntimeError(
            f'Cluster {cluster_name_on_cloud} already has {len(instances)} '
            f'VMs, but {config.count} are required.')

    specs = config.node_config['HotAisleSpec']
    for _ in range(to_start_count):
        role = 'head' if head_instance_id is None else 'worker'
        vm_name = _provision_vm(client, specs,
                                _description(cluster_name_on_cloud, role))
        logger.info(f'Provisioned Hot Aisle VM {vm_name}.')
        created_instance_ids.append(vm_name)
        if head_instance_id is None:
            head_instance_id = vm_name

    if head_instance_id is None:
        raise RuntimeError(f'Cluster {cluster_name_on_cloud} has no head VM.')
    _wait_for_state(cluster_name_on_cloud, config.count, 'running')
    if created_instance_ids and 'HotAislePrice' in config.node_config:
        hotaisle_catalog.record_deployment(client, specs,
                                           config.node_config['HotAislePrice'])
    return common.ProvisionRecord(provider_name='hotaisle',
                                  cluster_name=cluster_name_on_cloud,
                                  region='global',
                                  zone=None,
                                  head_instance_id=head_instance_id,
                                  resumed_instance_ids=resumed_instance_ids,
                                  created_instance_ids=created_instance_ids)


def wait_instances(region: str, cluster_name_on_cloud: str,
                   state: Optional[status_lib.ClusterStatus]) -> None:
    del region
    if state == status_lib.ClusterStatus.UP:
        count = len(_filter_instances(cluster_name_on_cloud))
        _wait_for_state(cluster_name_on_cloud, count, 'running')


def stop_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    del provider_config
    client = utils.HotAisleClient()
    instances = _filter_instances(cluster_name_on_cloud)
    for inst_id, inst in instances.items():
        if worker_only and inst.get('skypilot_role') == 'head':
            continue
        try:
            client.shutdown_virtual_machine(inst_id)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(
                    f'Failed to stop Hot Aisle VM {inst_id}: '
                    f'{common_utils.format_exception(e, use_bracket=False)}'
                ) from e


def terminate_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    del provider_config
    client = utils.HotAisleClient()
    instances = _filter_instances(cluster_name_on_cloud)
    for inst_id, inst in instances.items():
        if worker_only and inst.get('skypilot_role') == 'head':
            continue
        try:
            client.delete_virtual_machine(inst_id, force=True)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(
                    f'Failed to terminate Hot Aisle VM {inst_id}: '
                    f'{common_utils.format_exception(e, use_bracket=False)}'
                ) from e


def get_cluster_info(
        region: str,
        cluster_name_on_cloud: str,
        provider_config: Optional[Dict[str, Any]] = None) -> common.ClusterInfo:
    del region
    running_instances = _filter_instances(cluster_name_on_cloud, ['running'])
    instances: Dict[str, List[common.InstanceInfo]] = {}
    head_instance_id = None
    for instance_id, instance_info in running_instances.items():
        ssh_access = _get_ssh_access(instance_info)
        external_ip = ssh_access.get('ip_address') or ssh_access.get(
            'dns_name') or instance_info.get('ip_address')
        if external_ip is None:
            raise RuntimeError(
                f'Hot Aisle VM {instance_id} does not have SSH access info.')
        instances[instance_id] = [
            common.InstanceInfo(instance_id=instance_id,
                                internal_ip=instance_info.get('ip_address') or
                                external_ip,
                                external_ip=external_ip,
                                ssh_port=int(ssh_access.get('port', 22)),
                                tags={},
                                node_name=instance_id)
        ]
        if instance_info.get('skypilot_role') == 'head':
            head_instance_id = instance_id
    return common.ClusterInfo(instances=instances,
                              head_instance_id=head_instance_id,
                              custom_ray_options={'use_external_ip': True},
                              provider_name='hotaisle',
                              provider_config=provider_config)


def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional['status_lib.ClusterStatus'], Optional[str]]]:
    del cluster_name, provider_config, retry_if_missing
    instances = _filter_instances(cluster_name_on_cloud)
    statuses: Dict[str, Tuple[Optional['status_lib.ClusterStatus'],
                              Optional[str]]] = {}
    for inst_id, inst in instances.items():
        status = _status_to_skypilot(inst['state'])
        if non_terminated_only and status is None:
            continue
        if status == status_lib.ClusterStatus.INIT:
            logger.debug('Hot Aisle VM %s has raw state %s.', inst_id,
                         inst['state'])
        statuses[inst_id] = (status, None)
    return statuses


def cleanup_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    del cluster_name_on_cloud, ports, provider_config


def open_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    del cluster_name_on_cloud, provider_config
    logger.debug('Skip opening ports %s for Hot Aisle VMs.', ports)
