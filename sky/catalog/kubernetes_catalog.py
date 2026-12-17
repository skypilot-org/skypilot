"""Kubernetes Catalog.

Kubernetes does not require a catalog of instances, but we need an image catalog
mapping SkyPilot image tags to corresponding container image tags.
"""
import collections
import contextvars
import re
import typing
from typing import Dict, List, Optional, Set, Tuple

from sky import check as sky_check
from sky import clouds as sky_clouds
from sky import exceptions
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.adaptors import kubernetes
from sky.catalog import CloudFilter
from sky.catalog import common
from sky.catalog import config as catalog_config
from sky.clouds import cloud
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.utils import plugin_extensions
from sky.utils import subprocess_utils

if typing.TYPE_CHECKING:
    import pandas as pd
else:
    pd = adaptors_common.LazyImport('pandas')

logger = sky_logging.init_logger(__name__)

_PULL_FREQUENCY_HOURS = 7

# We keep pull_frequency_hours so we can remotely update the default image paths
_image_df = common.read_catalog('kubernetes/images.csv',
                                pull_frequency_hours=_PULL_FREQUENCY_HOURS)
# TODO(romilb): Refactor implementation of common service catalog functions from
#   clouds/kubernetes.py to kubernetes_catalog.py


def get_image_id_from_tag(tag: str, region: Optional[str]) -> Optional[str]:
    """Returns the image id from the tag."""
    global _image_df
    image_id = common.get_image_id_from_tag_impl(_image_df, tag, region)
    if image_id is None:
        # Refresh the image catalog and try again, if the image tag is not
        # found.
        logger.debug('Refreshing the image catalog and trying again.')
        _image_df = common.read_catalog('kubernetes/images.csv',
                                        pull_frequency_hours=0)
        image_id = common.get_image_id_from_tag_impl(_image_df, tag, region)
    return image_id


def is_image_tag_valid(tag: str, region: Optional[str]) -> bool:
    """Returns whether the image tag is valid."""
    return common.is_image_tag_valid_impl(_image_df, tag, region)


def list_accelerators(
        gpus_only: bool,
        name_filter: Optional[str],
        region_filter: Optional[str],
        quantity_filter: Optional[int],
        case_sensitive: bool = True,
        all_regions: bool = False,
        require_price: bool = True) -> Dict[str, List[common.InstanceTypeInfo]]:
    # TODO(romilb): We should consider putting a lru_cache() with TTL to
    #   avoid multiple calls to kubernetes API in a short period of time (e.g.,
    #   from the optimizer).
    return _list_accelerators(gpus_only,
                              name_filter,
                              region_filter,
                              quantity_filter,
                              case_sensitive,
                              all_regions,
                              require_price,
                              realtime=False)[0]


def list_accelerators_realtime(
    gpus_only: bool,
    name_filter: Optional[str],
    region_filter: Optional[str],
    quantity_filter: Optional[int],
    case_sensitive: bool = True,
    all_regions: bool = False,
    require_price: bool = True
) -> Tuple[Dict[str, List[common.InstanceTypeInfo]], Dict[str, int], Dict[str,
                                                                          int]]:
    return _list_accelerators(gpus_only,
                              name_filter,
                              region_filter,
                              quantity_filter,
                              case_sensitive,
                              all_regions,
                              require_price,
                              realtime=True)


def _list_accelerators(
    gpus_only: bool,
    name_filter: Optional[str],
    region_filter: Optional[str],
    quantity_filter: Optional[int],
    case_sensitive: bool = True,
    all_regions: bool = False,
    require_price: bool = True,
    realtime: bool = False
) -> Tuple[Dict[str, List[common.InstanceTypeInfo]], Dict[str, int], Dict[str,
                                                                          int]]:
    """List accelerators in the Kubernetes clusters.

    When ``region_filter`` is None, all Kubernetes contexts allowed by the
    active workspace (falling back to the in-cluster context when no kubeconfig
    context is available) are queried, like the table output of
    ``sky gpus list --infra k8s``. Otherwise, only the context named by
    ``region_filter`` is queried. See list_accelerators_in_contexts() for the
    returned values.
    """
    # Every context is listed regardless of all_regions: see
    # list_accelerators_in_contexts().
    del all_regions, require_price  # Unused.
    # Listing the contexts needs the Kubernetes python client: check that
    # Kubernetes is enabled first.
    if not _kubernetes_enabled():
        return {}, {}, {}
    if region_filter is not None:
        contexts = [region_filter]
    else:
        # List accelerators from all contexts allowed by the active workspace,
        # never falling back to a context it does not allow. The in-cluster
        # context is included by existing_allowed_contexts() when there is no
        # kubeconfig context to fall back to (e.g., running in a pod).
        contexts = [
            context
            for context in sky_clouds.Kubernetes.existing_allowed_contexts(
                silent=True)
            if context is not None
        ]
    return list_accelerators_in_contexts(contexts,
                                         gpus_only=gpus_only,
                                         name_filter=name_filter,
                                         quantity_filter=quantity_filter,
                                         case_sensitive=case_sensitive,
                                         realtime=realtime)


def list_accelerator_parents() -> Set[str]:
    """Returns the parent names of the accelerators the registered
    AcceleratorSource lists in the allowed Kubernetes contexts.

    A source may list only the parts of an accelerator, e.g., the MIG slices
    of a GPU whose every unit is partitioned, so list_accelerators() lists the
    parts but not the accelerator. A context known to be unreachable, or whose
    nodes cannot be read, is skipped, as in list_accelerators_in_contexts().
    The node reads are request-cached, so after list_accelerators() in the
    same request this sends no Kubernetes API requests.
    """
    if not plugin_extensions.AcceleratorSource.is_registered():
        return set()
    if not _kubernetes_enabled():
        return set()
    parents: Set[str] = set()
    for context in sky_clouds.Kubernetes.existing_allowed_contexts(silent=True):
        if context is None:
            continue
        if kubernetes_utils.known_unreachable_reason(context) is not None:
            continue
        try:
            parts = list_accelerator_parts(context)
        except (kubernetes.max_retry_error(), kubernetes.api_exception(),
                kubernetes.config_exception(),
                exceptions.KubeAPIUnreachableError, ValueError) as e:
            logger.debug(f'Skipping Kubernetes context {context!r}: failed to '
                         f'read nodes: {e}')
            continue
        parents.update(parent for parent, _ in parts.values())
    return parents


def list_accelerator_parts(
        context: str) -> Dict[str, Tuple[str, Optional[float]]]:
    """Returns the parent and fraction of each accelerator the registered
    AcceleratorSource lists as a part of another accelerator in a context.

    Returns:
        A dict from accelerator name to (parent, fraction), e.g.,
        {'H100-MIG-2g.20gb': ('H100', 0.25)}.
    """
    if not plugin_extensions.AcceleratorSource.is_registered():
        return {}
    parts: Dict[str, Tuple[str, Optional[float]]] = {}
    for name, acc in _list_accelerator_parts(context).items():
        assert acc.parent is not None
        parts[name] = (acc.parent, acc.fraction)
    return parts


def _list_accelerator_parts(
        context: str) -> Dict[str, plugin_extensions.NodeAccelerator]:
    """Returns the accelerators with a parent the registered
    AcceleratorSource lists on the nodes of a context, by name."""
    parts: Dict[str, plugin_extensions.NodeAccelerator] = {}
    for node in kubernetes_utils.get_kubernetes_nodes(context=context,
                                                      consistency=reads.CACHED):
        for acc in kubernetes_utils.get_node_accelerators(context, node) or []:
            if acc.parent is None or (acc.capacity <= 0 and
                                      acc.allocatable <= 0):
                continue
            # A part listed with a fraction on one node and without on
            # another is shown with its fraction.
            if acc.name not in parts or parts[acc.name].fraction is None:
                parts[acc.name] = acc
    return parts


def _kubernetes_enabled() -> bool:
    enabled_clouds = sky_check.get_cached_enabled_clouds_or_refresh(
        cloud.CloudCapability.COMPUTE)
    return sky_clouds.cloud_in_iterable(sky_clouds.Kubernetes(), enabled_clouds)


def list_accelerators_in_contexts(
    contexts: List[str],
    gpus_only: bool,
    name_filter: Optional[str],
    quantity_filter: Optional[int],
    case_sensitive: bool = True,
    realtime: bool = False
) -> Tuple[Dict[str, List[common.InstanceTypeInfo]], Dict[str, int], Dict[str,
                                                                          int]]:
    """Lists the accelerators of the given Kubernetes contexts and merges them.

    The callers decide which contexts to list: the Kubernetes catalog lists
    the allowed Kubernetes contexts, and the SSH catalog its allowed SSH Node
    Pool contexts.

    Each context is a separate pool of GPUs, so each keeps its own entries
    (their ``region`` is the context), as the table output of ``sky gpus
    list`` and the Slurm catalog (one entry per partition) do. Contexts offering
    the same GPU and quantity are not merged into one entry, whether or not
    ``--all-regions`` is set (#9267).

    A context known to be unreachable, or whose credentials are invalid, is
    skipped, so one unreachable cluster does not abort the listing of the
    others.

    If realtime is True, the function will query the clusters to fetch
    real-time GPU usage, which is returned in total_accelerators_available.
    Note that this may require an expensive list_pod_for_all_namespaces call,
    which requires cluster-wide pod read permissions.

    If the user does not have sufficient permissions to list pods in all
    namespaces, the function will return free GPUs as -1.

    If realtime is True and a NodeInfoSource snapshot provider serves a
    context, that context's nodes and pods are read from its snapshot instead
    of the Kubernetes API.

    Returns:
        A tuple of three dictionaries:
        - qtys_map: Dict mapping accelerator names to lists of InstanceTypeInfo
            objects with quantity information, one per context offering it.
        - total_accelerators_capacity: Dict mapping accelerator names to their
            total capacity across all queried contexts.
        - total_accelerators_available: Dict mapping accelerator names to their
            current availability across all queried contexts. Returns -1 for
            each accelerator if realtime=False or if insufficient permissions.
    """
    # TODO(romilb): This should be refactored to use get_kubernetes_node_info()
    #   function from kubernetes_utils.

    # First check if Kubernetes is enabled. This ensures k8s python client is
    # installed. Do not put any k8s-specific logic before this check.
    if not _kubernetes_enabled():
        return {}, {}, {}

    # Skip contexts known to be unreachable without waiting for them to time
    # out, as the table output does (core.realtime_kubernetes_gpu_availability).
    reachable_contexts = []
    for context in contexts:
        reason = kubernetes_utils.known_unreachable_reason(context)
        if reason is None:
            reachable_contexts.append(context)
        else:
            logger.debug(
                f'Skipping unreachable Kubernetes context {context!r}: '
                f'{reason}')
    if not reachable_contexts:
        return {}, {}, {}

    # Query the contexts in parallel, like the table output's realtime
    # availability path: each context needs credential checks and API calls,
    # and exec-based auth (e.g., on EKS/GKE) can take seconds per context.
    # Pool threads start without the request's config context, active
    # workspace and catalog fallback flag (thread-local), so carry them over;
    # each thread needs its own context copy.
    workspace = skypilot_config.get_active_workspace()
    use_default_catalog = catalog_config.get_use_default_catalog_if_failed()
    request_context = contextvars.copy_context()

    def _list_in_context(context: str):

        def _run():
            with skypilot_config.local_active_workspace_ctx(
                    workspace
            ), catalog_config.set_use_default_catalog_if_failed(
                    use_default_catalog):
                return _list_accelerators_in_context(
                    context=context,
                    name_filter=name_filter,
                    quantity_filter=quantity_filter,
                    case_sensitive=case_sensitive,
                    realtime=realtime)

        return request_context.copy().run(_run)

    per_context_results = subprocess_utils.run_in_parallel(
        _list_in_context, reachable_contexts)

    result = []
    total_accelerators_capacity: Dict[str, int] = {}
    total_accelerators_available: Dict[str, int] = {}
    for context_result, capacity, available in per_context_results:
        result.extend(context_result)
        for accelerator_name, count in capacity.items():
            total_accelerators_capacity[accelerator_name] = (
                total_accelerators_capacity.get(accelerator_name, 0) + count)
        for accelerator_name, count in available.items():
            if (count == -1 or
                    total_accelerators_available.get(accelerator_name) == -1):
                # -1 (unknown) dominates: if the availability cannot be
                # determined in one context, do not report the partial sum
                # from the other contexts as if it were the total.
                total_accelerators_available[accelerator_name] = -1
            else:
                total_accelerators_available[accelerator_name] = (
                    total_accelerators_available.get(accelerator_name, 0) +
                    count)

    df = pd.DataFrame(result,
                      columns=[
                          'Cloud', 'InstanceType', 'AcceleratorName',
                          'AcceleratorCount', 'vCPUs', 'DeviceMemoryGiB',
                          'MemoryGiB', 'Price', 'SpotPrice', 'Region'
                      ])
    df['GpuInfo'] = True
    # all_regions=True keeps one entry per context (the Region column): without
    # it, list_accelerators_impl keeps only the cheapest region of entries that
    # differ only in region, as for a cloud's interchangeable regions.
    qtys_map = common.list_accelerators_impl('Kubernetes',
                                             df,
                                             gpus_only,
                                             name_filter,
                                             region_filter=None,
                                             quantity_filter=quantity_filter,
                                             case_sensitive=case_sensitive,
                                             all_regions=True)
    return qtys_map, total_accelerators_capacity, total_accelerators_available


def _list_accelerators_in_context(
    context: str,
    name_filter: Optional[str],
    quantity_filter: Optional[int],
    case_sensitive: bool,
    realtime: bool,
) -> Tuple[List[common.InstanceTypeInfo], Dict[str, int], Dict[str, int]]:
    """Lists the accelerators of a single Kubernetes context.

    A context with invalid credentials or no GPU labels is skipped (empty
    results), so that one bad or unreachable cluster does not abort the
    listing of the other contexts.

    Returns:
        A tuple of:
        - The InstanceTypeInfo entries found in the context, each with its
            ``region`` field set to the context it came from.
        - The total accelerator capacity in the context, and the current
            accelerator availability in the context, each keyed by accelerator
            name. The availability is -1 if it cannot be determined.
    """
    snapshot = (plugin_extensions.NodeInfoSource.get_snapshot(
        context, kubernetes_utils.get_node_snapshot_label_keys(context),
        plugin_extensions.AcceleratorSource.label_key_prefixes())
                if realtime else None)
    snapshot_inputs = (kubernetes_utils.read_node_snapshot(context, snapshot)
                       if snapshot is not None else None)
    allocated_qty_by_node: Dict[str, int] = collections.defaultdict(int)
    if snapshot_inputs is not None:
        nodes, gpu_resource_key, allocated_qty_by_node = snapshot_inputs
    else:
        # Verify that the credentials are still valid. A context whose
        # credentials fail is skipped, so one unreachable cluster does not
        # abort the listing of the other contexts.
        if not kubernetes_utils.check_credentials(context,
                                                  cloud='kubernetes')[0]:
            logger.debug(f'Skipping Kubernetes context {context!r}: invalid '
                         'credentials.')
            return [], {}, {}

        has_gpu = kubernetes_utils.detect_accelerator_resource(context)
        if not has_gpu:
            return [], {}, {}

        nodes = kubernetes_utils.get_kubernetes_nodes(context=context,
                                                      consistency=reads.CACHED)
        gpu_resource_key = kubernetes_utils.get_gpu_resource_key(context)

    lf, _ = kubernetes_utils.detect_gpu_label_formatter_from_nodes(nodes)
    has_accelerator_source = (
        plugin_extensions.AcceleratorSource.is_registered())
    if not lf and not has_accelerator_source:
        return [], {}, {}

    accelerators_qtys: Set[Tuple[str, int]] = set()
    keys = lf.get_label_keys() if lf else []

    # Check if any nodes have accelerators before fetching pods
    has_accelerator_nodes = False
    for node in nodes:
        for key in keys:
            if key in node.metadata.labels:
                has_accelerator_nodes = True
                break
        if has_accelerator_nodes:
            break

    has_accelerator_nodes = has_accelerator_nodes or has_accelerator_source

    # Only fetch pods if we have accelerator nodes and realtime is requested
    error_on_get_allocated_gpu_qty_by_node = False
    if snapshot_inputs is None and realtime and has_accelerator_nodes:
        # Get the allocated GPU quantity by each node
        try:
            allocated_qty_by_node = (
                kubernetes_utils.get_allocated_gpu_qty_by_node(
                    context=context, consistency=reads.CACHED))
        except kubernetes.api_exception() as e:
            if e.status == 403:
                logger.warning(
                    'Failed to get pods in the Kubernetes cluster '
                    '(forbidden). Please check if your account has '
                    'necessary permissions to list pods. Realtime GPU '
                    'availability information may be incorrect.')
                error_on_get_allocated_gpu_qty_by_node = True
            else:
                raise
    # Requested quantity of each resource key by node, for the accelerators an
    # AcceleratorSource lists.
    allocated_qty_by_node_and_key: Dict[str, Dict[str, int]] = {}
    if (has_accelerator_source and realtime and
            not error_on_get_allocated_gpu_qty_by_node):
        if snapshot is not None and snapshot_inputs is not None:
            allocated_qty_by_node_and_key = (
                kubernetes_utils.sum_requested_qty_by_node_and_key(
                    kubernetes_utils.V1Pod.from_dict(pod)
                    for pod in snapshot.pods))
        else:
            try:
                allocated_qty_by_node_and_key = (
                    kubernetes_utils.get_allocated_qty_by_node_and_key(
                        context=context, consistency=reads.CACHED))
            except kubernetes.api_exception() as e:
                if e.status == 403:
                    error_on_get_allocated_gpu_qty_by_node = True
                else:
                    raise

    # Total number of GPUs in the cluster
    total_accelerators_capacity: Dict[str, int] = {}
    # Total number of GPUs currently available in the cluster
    total_accelerators_available: Dict[str, int] = {}
    min_quantity_filter = quantity_filter if quantity_filter else 1

    configured_tolerations = kubernetes_utils.get_configured_tolerations(
        context)

    def _is_tainted(node, resource_key: Optional[str] = None) -> bool:
        """Whether a taint keeps pods off node.

        With resource_key, for a pod that requests that extended resource:
        the pod tolerates its NoSchedule taint (see
        provision.kubernetes.instance._extended_resource_tolerations).
        """
        node_taints = node.get_taints(
            exclude_cordon=True,
            exclude_not_ready=True,
            exclude_effects=['PreferNoSchedule'],
            exclude_keys=kubernetes_utils.get_handled_taint_keys(),
            tolerations=configured_tolerations)
        if resource_key is not None:
            node_taints = [
                taint for taint in node_taints
                if not (taint['key'] == resource_key and
                        taint['effect'] == 'NoSchedule')
            ]
        # A taint that is tolerated by the user's configured pod tolerations
        # does not make the node un-schedulable for the user's workloads.
        # Without configured tolerations, every retained taint has
        # `tolerated=False` so this is equivalent to `len(node_taints) > 0`.
        return kubernetes_utils.has_untolerated_taint(node_taints)

    # A multi-host TPU slice is one GKE node pool and is only usable whole:
    # its VMs count as free only when every VM of the pool is ready,
    # schedulable and idle.
    # A pool also counts as busy when fewer of its VMs are visible than the
    # slice has (a pool still scaling up, or allowed_nodes listing only some
    # of its VMs), or when a VM has fewer allocatable chips than it has (each
    # slice pod requests all chips of its VM).
    pool_key = kubernetes_utils.GKE_NODEPOOL_LABEL_KEY
    busy_slice_pools: Set[str] = set()
    pool_vms: Dict[str, int] = collections.defaultdict(int)
    pool_vms_needed: Dict[str, int] = {}
    for node in nodes:
        labels = node.metadata.labels or {}
        if not (kubernetes_utils.GKELabelFormatter.TPU_LABEL_KEY in labels and
                kubernetes_utils.is_multi_host_tpu(labels)):
            continue
        pool = labels.get(pool_key, '')
        pool_vms[pool] += 1
        formatter = kubernetes_utils.GKELabelFormatter
        pool_vms_needed[pool] = (
            kubernetes_utils.reduce_tpu_topology(
                labels[formatter.TPU_TOPOLOGY_LABEL_KEY]) //
            max(1, int(labels[formatter.ACCELERATOR_COUNT_LABEL_KEY])))
        allocatable_chips = kubernetes_utils.get_node_accelerator_count(
            context, node.status.allocatable, gpu_resource_key=gpu_resource_key)
        if (not node.is_ready() or node.is_cordoned() or _is_tainted(node) or
                allocated_qty_by_node.get(node.metadata.name, 0) > 0 or
                allocatable_chips < int(
                    labels[formatter.ACCELERATOR_COUNT_LABEL_KEY])):
            busy_slice_pools.add(pool)
    busy_slice_pools.update(pool for pool, needed in pool_vms_needed.items()
                            if pool_vms[pool] < needed)

    for node in nodes:
        # Check if node is ready
        node_is_ready = node.is_ready()
        node_is_cordoned = node.is_cordoned()
        node_is_tainted = _is_tainted(node)

        source_accelerators = kubernetes_utils.get_node_accelerators(
            context, node)
        if source_accelerators is not None:
            regex_flags = 0 if case_sensitive else re.IGNORECASE
            for acc in source_accelerators:
                if acc.capacity <= 0 and acc.allocatable <= 0:
                    continue
                if name_filter and not re.match(
                        name_filter, acc.name, flags=regex_flags):
                    continue
                acc_capacity = max(acc.capacity, acc.allocatable)
                count = 1
                while count <= acc_capacity:
                    accelerators_qtys.add((acc.name, count))
                    count *= 2
                accelerators_qtys.add((acc.name, acc_capacity))
                if acc_capacity >= min_quantity_filter:
                    total_accelerators_capacity[acc.name] = (
                        total_accelerators_capacity.get(acc.name, 0) +
                        min_quantity_filter *
                        (acc_capacity // min_quantity_filter))
                total_accelerators_available.setdefault(acc.name, 0)
                if (not node_is_ready or node_is_cordoned or
                        _is_tainted(node, acc.resource_key)):
                    continue
                if error_on_get_allocated_gpu_qty_by_node:
                    total_accelerators_available[acc.name] = -1
                    continue
                acc_available = acc.allocatable - (
                    allocated_qty_by_node_and_key.get(
                        node.metadata.name, {}).get(acc.resource_key, 0))
                quantized_availability = min_quantity_filter * (
                    acc_available // min_quantity_filter)
                if quantized_availability > 0:
                    total_accelerators_available[acc.name] += (
                        quantized_availability)
            # The default inventory still counts the node's allocatable
            # accelerators under the GPU resource key.
            if not kubernetes_utils.get_node_accelerator_count(
                    context,
                    node.status.allocatable,
                    gpu_resource_key=gpu_resource_key):
                continue

        for key in keys:
            if key in node.metadata.labels:
                assert lf is not None
                accelerator_name = lf.get_accelerator_from_label_value(
                    node.metadata.labels[key])

                # Heterogenous cluster may have some nodes with empty labels.
                if not accelerator_name:
                    continue

                # One VM of a multi-host TPU slice is requested as the whole
                # slice, so its requestable quantity is the slice's chips.
                # Slices of a shape SkyPilot cannot launch are skipped.
                multi_host_slice_chips = (
                    kubernetes_utils.launchable_tpu_slice_chips(
                        accelerator_name, node.metadata.labels))
                if (multi_host_slice_chips is None and
                        kubernetes_utils.is_multi_host_tpu(
                            node.metadata.labels)):
                    continue

                # Check if name_filter regex matches the accelerator_name
                regex_flags = 0 if case_sensitive else re.IGNORECASE
                if name_filter and not re.match(
                        name_filter, accelerator_name, flags=regex_flags):
                    continue

                # Generate the accelerator quantities
                accelerator_count = (
                    kubernetes_utils.get_node_accelerator_count(
                        context,
                        node.status.allocatable,
                        gpu_resource_key=gpu_resource_key))
                # Physical device count for the TOTAL column: capacity keeps
                # devices the device plugin has withdrawn from scheduling,
                # matching get_kubernetes_node_info's total so the show-gpus
                # summary and the per-node rows agree on degraded nodes. The
                # requestable-quantity ladder and availability stay
                # allocatable-based - only schedulable devices can be
                # requested.
                accelerator_capacity = max(
                    kubernetes_utils.get_node_accelerator_count(
                        context,
                        node.status.capacity,
                        gpu_resource_key=gpu_resource_key), accelerator_count)
                # On a node an AcceleratorSource lists accelerators for,
                # capacity also counts the devices split into parts.
                if source_accelerators is not None:
                    accelerator_capacity = accelerator_count

                # The quantity ladder describes the node's hardware shape
                # (what request sizes fit on it), so it derives from capacity
                # like the total: a node with every device temporarily
                # withdrawn still advertises its shape, with availability
                # (below) carrying the live signal. Otherwise such a node
                # contributes capacity but no quantities, rendering a blank
                # QTY column in `sky show-gpus`.
                if accelerator_capacity > 0:
                    # TPUs are counted in a different way compared to GPUs.
                    # Multi-node GPUs can be split into smaller units and be
                    # provisioned, but TPUs are considered as an atomic unit.
                    if multi_host_slice_chips is not None:
                        accelerators_qtys.add(
                            (accelerator_name, multi_host_slice_chips))
                    elif kubernetes_utils.is_tpu_on_gke(accelerator_name):
                        accelerators_qtys.add(
                            (accelerator_name, accelerator_capacity))
                    else:
                        count = 1
                        while count <= accelerator_capacity:
                            accelerators_qtys.add((accelerator_name, count))
                            count *= 2
                        # Add the accelerator count if it's not already in the
                        # set (e.g., if there's 12 GPUs, we should have qtys 1,
                        # 2, 4, 8, 12)
                        if accelerator_capacity not in accelerators_qtys:
                            accelerators_qtys.add(
                                (accelerator_name, accelerator_capacity))

                if multi_host_slice_chips is not None:
                    # Each VM adds its own chips. A slice only serves a request
                    # for exactly its size, so a quantity filter must match it.
                    if quantity_filter in (None, multi_host_slice_chips):
                        total_accelerators_capacity[accelerator_name] = (
                            total_accelerators_capacity.get(
                                accelerator_name, 0) + accelerator_capacity)
                elif accelerator_capacity >= min_quantity_filter:
                    quantized_count = (
                        min_quantity_filter *
                        (accelerator_capacity // min_quantity_filter))
                    if accelerator_name not in total_accelerators_capacity:
                        total_accelerators_capacity[
                            accelerator_name] = quantized_count
                    else:
                        total_accelerators_capacity[
                            accelerator_name] += quantized_count

                # Initialize the total_accelerators_available to make sure the
                # key exists in the dictionary.
                total_accelerators_available[accelerator_name] = (
                    total_accelerators_available.get(accelerator_name, 0))

                # Skip availability counting for not-ready, cordoned,
                # or tainted nodes
                if not node_is_ready or node_is_cordoned or node_is_tainted:
                    continue

                if error_on_get_allocated_gpu_qty_by_node:
                    # If we can't get the allocated GPU quantity by each node,
                    # we can't get the GPU usage.
                    total_accelerators_available[accelerator_name] = -1
                    continue

                allocated_qty = allocated_qty_by_node[node.metadata.name]
                accelerators_available = accelerator_count - allocated_qty

                if multi_host_slice_chips is not None:
                    # A slice VM's chips count as free only when its whole
                    # slice (node pool) is ready and idle.
                    pool = node.metadata.labels.get(pool_key, '')
                    if (quantity_filter in (None, multi_host_slice_chips) and
                            pool not in busy_slice_pools and
                            accelerators_available == accelerator_count and
                            accelerator_count > 0):
                        total_accelerators_available[accelerator_name] = (
                            total_accelerators_available.get(
                                accelerator_name, 0) + accelerator_count)
                elif accelerators_available >= min_quantity_filter:
                    quantized_availability = min_quantity_filter * (
                        accelerators_available // min_quantity_filter)
                    if quantized_availability > 0:
                        # only increment when quantized availability is positive
                        # to avoid assertion errors checking keyset sizes in
                        # core.py _realtime_kubernetes_gpu_availability_single
                        total_accelerators_available[accelerator_name] = (
                            total_accelerators_available.get(
                                accelerator_name, 0) + quantized_availability)

    pricing = _get_pricing(context)

    result = []
    for accelerator_name, accelerator_count in accelerators_qtys:
        # CPU/memory cost excluded: instance type is unknown at listing time.
        accel_price = common.get_hourly_cost_from_pricing(
            pricing,
            cpus=0,
            memory=0,
            accelerator_name=accelerator_name,
            accelerator_count=int(accelerator_count),
        )
        result.append(
            common.InstanceTypeInfo(cloud='Kubernetes',
                                    instance_type=None,
                                    accelerator_name=accelerator_name,
                                    accelerator_count=accelerator_count,
                                    cpu_count=None,
                                    device_memory=None,
                                    memory=None,
                                    price=accel_price,
                                    spot_price=accel_price,
                                    region=context))

    return result, total_accelerators_capacity, total_accelerators_available


def _get_pricing(region: Optional[str]) -> Dict:
    """Resolve the pricing dict for a Kubernetes context from config."""
    paths: List[Tuple[str, ...]] = [('kubernetes', 'pricing')]
    if region is not None:
        paths.append(('kubernetes', 'context_configs', region, 'pricing'))
    return common.resolve_pricing_config(*paths)


def get_hourly_cost(instance_type: str,
                    use_spot: bool,
                    region: Optional[str] = None,
                    zone: Optional[str] = None) -> float:
    """Returns the hourly cost for a Kubernetes virtual instance type.

    Pricing is read from the ``kubernetes.pricing`` section of
    ``~/.sky/config.yaml``.
    """
    del use_spot, zone  # K8s has no spot/zone pricing.
    instance = kubernetes_utils.KubernetesInstanceType.from_instance_type(
        instance_type)
    return common.get_hourly_cost_from_pricing(
        _get_pricing(region),
        cpus=instance.cpus,
        memory=instance.memory,
        accelerator_name=instance.accelerator_type,
        accelerator_count=instance.accelerator_count,
    )


def validate_region_zone(
    region_name: Optional[str],
    zone_name: Optional[str],
    clouds: CloudFilter = None  # pylint: disable=unused-argument
) -> Tuple[Optional[str], Optional[str]]:
    return (region_name, zone_name)
