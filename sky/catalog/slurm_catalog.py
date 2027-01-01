"""Slurm Catalog."""

import collections
import re
from typing import Dict, List, Optional, Set, Tuple

import colorama

from sky import check as sky_check
from sky import clouds as sky_clouds
from sky import sky_logging
from sky.catalog import common
from sky.clouds import cloud
from sky.provision.slurm import utils as slurm_utils
from sky.utils import resources_utils

logger = sky_logging.init_logger(__name__)

_DEFAULT_NUM_VCPUS = 2
_DEFAULT_MEMORY_CPU_RATIO = 1


def instance_type_exists(instance_type: str) -> bool:
    """Check if the given instance type is valid for Slurm."""
    return slurm_utils.SlurmInstanceType.is_valid_instance_type(instance_type)


def get_default_instance_type(
        cpus: Optional[str] = None,
        memory: Optional[str] = None,
        disk_tier: Optional[resources_utils.DiskTier] = None,
        local_disk: Optional[str] = None,
        region: Optional[str] = None,
        zone: Optional[str] = None,
        use_spot: bool = False,
        max_hourly_cost: Optional[float] = None) -> Optional[str]:
    # Delete unused parameters.
    del disk_tier, zone, local_disk, use_spot, max_hourly_cost

    # Slurm provisions resources via --cpus-per-task and --mem.
    instance_cpus = float(
        cpus.strip('+')) if cpus is not None else _DEFAULT_NUM_VCPUS
    if memory is not None:
        if memory.endswith('+'):
            instance_mem = float(memory[:-1])
        elif memory.endswith('x'):
            instance_mem = float(memory[:-1]) * instance_cpus
        else:
            instance_mem = float(memory)
    else:
        # User did not explicitly request memory. Check whether the cluster
        # tracks memory as a consumable resource (CR_CPU_Memory /
        # CR_Core_Memory). When memory is NOT tracked (CR_CPU / CR_Core),
        # requesting --mem can cause scheduling failures, especially when
        # admins set RealMemory=0. In that case we set memory to 0, which
        # translates to omitting --mem from the sbatch script (letting Slurm
        # use its default allocation).
        # Check which clusters do NOT track memory.
        no_mem_clusters: Dict[str, str] = {}  # cluster -> SelectTypeParams
        # Probe only clusters the caller may use.
        allowed = sky_clouds.Slurm.existing_allowed_clusters(silent=True)
        clusters_to_check = (allowed if region is None else
                             [c for c in allowed if c == region])
        for cluster in clusters_to_check:
            try:
                if not slurm_utils.is_memory_scheduling_enabled(cluster):
                    params = slurm_utils.get_select_type_parameters(
                        cluster) or 'unknown'
                    no_mem_clusters[cluster] = params
            except Exception as e:  # pylint: disable=broad-except
                logger.debug(f'Failed to check memory scheduling for cluster '
                             f'{cluster!r}: {e}')

        all_no_mem = (clusters_to_check and
                      len(no_mem_clusters) == len(clusters_to_check))
        if all_no_mem:
            details = ', '.join(
                f'{c} ({p})' for c, p in no_mem_clusters.items())
            logger.warning(
                f'{colorama.Fore.YELLOW}Some Slurm cluster(s) do not track '
                f'memory as a consumable resource: {details}. '
                f'--mem will be omitted from sbatch, and Slurm will use '
                f'its default allocation.'
                f'{colorama.Style.RESET_ALL}')
            instance_mem = 0
        else:
            instance_mem = instance_cpus * _DEFAULT_MEMORY_CPU_RATIO
    virtual_instance_type = slurm_utils.SlurmInstanceType(
        instance_cpus, instance_mem).name
    return virtual_instance_type


def list_accelerators(
        gpus_only: bool,
        name_filter: Optional[str],
        region_filter: Optional[str],
        quantity_filter: Optional[int],
        case_sensitive: bool = True,
        all_regions: bool = False,
        require_price: bool = True) -> Dict[str, List[common.InstanceTypeInfo]]:
    """List accelerators in Slurm clusters.

    Returns a dictionary mapping GPU type to a list of InstanceTypeInfo objects.
    """
    return list_accelerators_realtime(gpus_only, name_filter, region_filter,
                                      quantity_filter, case_sensitive,
                                      all_regions, require_price)[0]


def list_accelerators_realtime(
    gpus_only: bool = True,
    name_filter: Optional[str] = None,
    region_filter: Optional[str] = None,
    quantity_filter: Optional[int] = None,
    case_sensitive: bool = True,
    all_regions: bool = False,
    require_price: bool = False,
) -> Tuple[Dict[str, List[common.InstanceTypeInfo]], Dict[str, int], Dict[str,
                                                                          int]]:
    """Fetches real-time accelerator information from the Slurm cluster.

    Uses the `get_slurm_node_info_list` helper function.

    Args:
        gpus_only: If True, only return GPU accelerators.
        name_filter: Regex filter for accelerator names (e.g., 'V100', 'gpu').
        region_filter: Optional filter for Slurm partitions.
        quantity_filter: Minimum number of accelerators required per node.
        case_sensitive: Whether name_filter is case-sensitive.
        all_regions: Unused in Slurm context.
        require_price: Unused in Slurm context.

    Returns:
        A tuple of three dictionaries:
        - qtys_map: Maps GPU type to set of InstanceTypeInfo objects for unique
          counts found per node.
        - total_capacity: Maps GPU type to total count across all nodes.
        - total_available: Maps GPU type to total free count across all nodes.
    """
    del gpus_only, all_regions, require_price

    enabled_clouds = sky_check.get_cached_enabled_clouds_or_refresh(
        cloud.CloudCapability.COMPUTE)
    if not sky_clouds.cloud_in_iterable(sky_clouds.Slurm(), enabled_clouds):
        return {}, {}, {}

    if region_filter is None:
        # Query the clusters the active workspace allows and aggregate results
        allowed_clusters = sky_clouds.Slurm.existing_allowed_clusters(
            silent=True)
        if not allowed_clusters:
            return {}, {}, {}
        clusters_to_query = allowed_clusters
    else:
        clusters_to_query = [region_filter]

    slurm_nodes_info = [
        info for cluster in clusters_to_query
        for info in slurm_utils.slurm_node_info(slurm_cluster_name=cluster)
    ]

    if not slurm_nodes_info:
        # Customize error message based on filters
        err_msg = 'No matching GPU nodes found in the Slurm cluster'
        filters_applied = []
        if name_filter:
            filters_applied.append(f'gpu_name={name_filter!r}')
        if quantity_filter:
            filters_applied.append(f'quantity>={quantity_filter}')
        if filters_applied:
            err_msg += f' with filters ({", ".join(filters_applied)})'
        err_msg += '.'
        logger.error(
            err_msg)  # Log as error as it indicates no usable resources found
        raise ValueError(err_msg)

    # Aggregate results into the required format
    qtys_map: Dict[str,
                   Set[common.InstanceTypeInfo]] = collections.defaultdict(set)
    total_capacity: Dict[str, int] = collections.defaultdict(int)
    total_available: Dict[str, int] = collections.defaultdict(int)

    # One entry per GPU type on each node. CPU-only nodes have no `gpus`, so
    # they contribute their (empty) top-level GPU fields.
    node_gpus = [(node_info, gpu)
                 for node_info in slurm_nodes_info
                 for gpu in node_info.get('gpus') or [node_info]]
    for node_info, gpu in node_gpus:
        gpu_type = gpu['gpu_type']
        node_total_gpus = gpu['total_gpus']
        node_free_gpus = gpu['free_gpus']
        partition = node_info['partition']

        # Apply name filter to the determined GPU type
        regex_flags = 0 if case_sensitive else re.IGNORECASE
        if name_filter:
            if gpu_type is None:
                continue
            if not re.match(name_filter, gpu_type, flags=regex_flags):
                continue

        # Apply quantity filter (GPUs of this type on node must meet this)
        if quantity_filter and node_total_gpus < quantity_filter:
            continue

        # Apply partition filter if specified
        # TODO(zhwu): when a node is in multiple partitions, the partition
        # mapping from node to partition does not work.
        # if partition_filter and partition != partition_filter:
        #     continue

        # Generate powers-of-2 GPU counts up to node_total_gpus,
        # plus the actual total if it is not a power of 2.
        if node_total_gpus > 0:
            pricing = _get_pricing(region=node_info['slurm_cluster_name'],
                                   zone=partition)
            per_accel = common.get_hourly_cost_from_pricing(
                pricing,
                cpus=0,
                memory=0,
                accelerator_name=gpu_type,
                accelerator_count=1,
            )
            counts = []
            count = 1
            while count <= node_total_gpus:
                counts.append(count)
                count *= 2
            if counts[-1] != node_total_gpus:
                counts.append(node_total_gpus)

            for cnt in counts:
                qtys_map[gpu_type].add(
                    common.InstanceTypeInfo(
                        instance_type=None,
                        accelerator_name=gpu_type,
                        accelerator_count=cnt,
                        cpu_count=node_info['vcpu_count'],
                        memory=node_info['memory_gb'],
                        price=per_accel * cnt,
                        region=partition,
                        cloud='slurm',
                        device_memory=0.0,
                        spot_price=per_accel * cnt,
                    ))

        total_capacity[gpu_type] += node_total_gpus
        total_available[gpu_type] += node_free_gpus

    if not total_capacity:
        err_msg = 'No matching GPU nodes found in the Slurm cluster'
        filters_applied = []
        if name_filter:
            filters_applied.append(f'gpu_name={name_filter!r}')
        if quantity_filter:
            filters_applied.append(f'quantity>={quantity_filter}')
        if filters_applied:
            err_msg += f' with filters ({", ".join(filters_applied)})'
        err_msg += '.'
        logger.error(err_msg)
        raise ValueError(err_msg)

    final_qtys_map = {
        gpu: sorted(instances, key=lambda x: x.accelerator_count)
        for gpu, instances in qtys_map.items()
    }

    logger.debug(f'Aggregated Slurm GPU Info: '
                 f'qtys={final_qtys_map}, '
                 f'capacity={dict(total_capacity)}, '
                 f'available={dict(total_available)}')

    return final_qtys_map, dict(total_capacity), dict(total_available)


def _get_pricing(region: Optional[str], zone: Optional[str] = None) -> Dict:
    """Resolve the pricing dict for a Slurm cluster/partition from config.

    Each level is deep-merged into the previous so that partial overrides
    inherit unset keys from the parent level:

        cloud-level  <  cluster-level  <  partition-level

    For example, a cluster that only overrides ``accelerators.A100`` still
    inherits ``cpu`` and ``memory`` rates from the cloud-level default.
    """
    paths: List[Tuple[str, ...]] = [('slurm', 'pricing')]
    if region is not None:
        paths.append(('slurm', 'cluster_configs', region, 'pricing'))
    if region is not None and zone is not None:
        paths.append(('slurm', 'cluster_configs', region, 'partition_configs',
                      zone, 'pricing'))
    return common.resolve_pricing_config(*paths)


def get_hourly_cost(instance_type: str,
                    use_spot: bool,
                    region: Optional[str] = None,
                    zone: Optional[str] = None) -> float:
    """Returns the hourly cost for a Slurm virtual instance type.

    Pricing is read from the ``slurm.pricing`` section of
    ``~/.sky/config.yaml``.
    """
    del use_spot  # Slurm has no spot pricing.
    instance = slurm_utils.SlurmInstanceType.from_instance_type(instance_type)
    return common.get_hourly_cost_from_pricing(
        _get_pricing(region, zone),
        cpus=instance.cpus,
        memory=instance.memory,
        accelerator_name=instance.accelerator_type,
        accelerator_count=instance.accelerator_count,
    )


def validate_region_zone(
    region_name: Optional[str],
    zone_name: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    return (region_name, zone_name)
