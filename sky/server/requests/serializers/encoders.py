"""Encoders for the REST API return values."""
# TODO: we should evaluate that if we can move our return values to
# pydantic models, so we can take advantage of model_dump_json of pydantic,
# instead of implementing our own handlers.
import base64
import dataclasses
import io
import pickle
import typing
from typing import Any, Dict, List, Optional, Tuple, Union

from sky import clouds as clouds_lib
from sky import models
from sky.catalog import common
from sky.schemas.api import responses
from sky.server import constants as server_constants
from sky.utils import registry
from sky.utils import serialize_utils

if typing.TYPE_CHECKING:
    from sky import backends
    from sky.provision.kubernetes import utils as kubernetes_utils

handlers: Dict[str, Any] = {}


class _HotAislePickler(pickle.Pickler):
    """Resolve Hot Aisle on the client without requiring its provider module."""

    def reducer_override(self, obj: Any) -> Any:
        if obj is registry.CLOUD_REGISTRY:
            # Pickle the global by name, not the server's registered providers.
            return 'CLOUD_REGISTRY'
        if isinstance(obj, clouds_lib.HotAisle):
            # Unlike from_str(), dict.get() lets older clients display an
            # unknown provider without importing its module.
            fallback = clouds_lib.DummyCloud()
            # Cloud.__repr__ on the old client reads this instance state.
            vars(fallback)['_REPR'] = str(obj)
            return registry.CLOUD_REGISTRY.get, (obj.canonical_name(), fallback)
        return NotImplemented


def pickle_and_encode(obj: Any) -> str:
    try:
        # Apply backwards compatibility processing at the lowest level
        # to catch any handles that might have bypassed the encoders
        obj = serialize_utils.prepare_handle_for_backwards_compatibility(obj)
        resources = getattr(obj, 'launched_resources', obj)
        if isinstance(getattr(resources, 'cloud', None), clouds_lib.HotAisle):
            buffer = io.BytesIO()
            _HotAislePickler(buffer).dump(obj)
            return base64.b64encode(buffer.getbuffer()).decode('utf-8')
        return base64.b64encode(pickle.dumps(obj)).decode('utf-8')
    except TypeError as e:
        raise ValueError(f'Failed to pickle object: {obj}') from e


def encode_handle(handle: Any) -> Any:
    """Encode a ResourceHandle for the REST API response.

    Plugin extension point — do not inline into callers.
    """
    return pickle_and_encode(handle)


def encode_resources(resources: Any) -> Any:
    """Encode a Resources object for the REST API response.

    Plugin extension point — do not inline into callers.
    """
    return pickle_and_encode(resources)


def register_encoder(*names: str):
    """Decorator to register an encoder."""

    def decorator(func):
        for name in names:
            if name != server_constants.DEFAULT_HANDLER_NAME:
                name = server_constants.REQUEST_NAME_PREFIX + name
            handlers[name] = func
        return func

    return decorator


def get_encoder(name: str):
    """Get the encoder for a request name."""
    return handlers.get(name, handlers[server_constants.DEFAULT_HANDLER_NAME])


@register_encoder(server_constants.DEFAULT_HANDLER_NAME)
def default_encoder(return_value: Any) -> Any:
    """The default encoder."""
    return return_value


@register_encoder('status')
def encode_status(
        clusters: List[responses.StatusResponse]) -> List[Dict[str, Any]]:
    response = []
    for cluster in clusters:
        response_cluster = cluster.model_dump(exclude_none=True)
        # These default setting is needed because last_use and status_updated_at
        # used to be not optional.
        # TODO(syang): remove this after v0.12.0
        if 'last_use' not in response_cluster:
            response_cluster['last_use'] = ''
        if 'status_updated_at' not in response_cluster:
            response_cluster['status_updated_at'] = 0
        # Ensure labels is always included, defaulting to empty dict if None
        # This is needed because exclude_none=True would exclude None labels
        if 'labels' not in response_cluster or response_cluster.get(
                'labels') is None:
            response_cluster['labels'] = {}
        response_cluster['status'] = cluster['status'].value
        response_cluster['handle'] = encode_handle(cluster['handle'])
        # TODO (syang) We still need to return this field for backwards
        # compatibility.
        # Remove this field at or after v0.12.0
        response_cluster['storage_mounts_metadata'] = pickle_and_encode(
            None)  # Always returns None.
        response.append(response_cluster)
    return response


@register_encoder('launch', 'exec', 'jobs.launch')
def encode_launch(
    job_id_handle: Tuple[Optional[int], Optional['backends.ResourceHandle']]
) -> Dict[str, Any]:
    job_id, handle = job_id_handle
    return {
        'job_id': job_id,
        'handle': encode_handle(handle),
    }


@register_encoder('start')
def encode_start(resource_handle: 'backends.CloudVmRayResourceHandle') -> str:
    return encode_handle(resource_handle)


@register_encoder('queue')
def encode_queue(
    jobs: List[responses.ClusterJobRecord],) -> List[Dict[str, Any]]:
    response = []
    for job in jobs:
        response_job = job.model_dump()
        response_job['status'] = job['status'].value
        response.append(response_job)
    return response


@register_encoder('status_kubernetes')
def encode_status_kubernetes(
    return_value: Tuple[
        List['kubernetes_utils.KubernetesSkyPilotClusterInfoPayload'],
        List['kubernetes_utils.KubernetesSkyPilotClusterInfoPayload'],
        List[responses.ManagedJobRecord], Optional[str]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]],
           Optional[str]]:
    all_clusters, unmanaged_clusters, all_jobs, context = return_value
    encoded_all_clusters = []
    encoded_unmanaged_clusters = []
    for cluster in all_clusters:
        encoded_cluster = dataclasses.asdict(cluster)
        encoded_cluster['status'] = encoded_cluster['status'].value
        encoded_all_clusters.append(encoded_cluster)
    for cluster in unmanaged_clusters:
        encoded_cluster = dataclasses.asdict(cluster)
        encoded_cluster['status'] = encoded_cluster['status'].value
        encoded_unmanaged_clusters.append(encoded_cluster)
    all_jobs = [job.model_dump(by_alias=True) for job in all_jobs]
    return encoded_all_clusters, encoded_unmanaged_clusters, all_jobs, context


@register_encoder('jobs.queue')
def encode_jobs_queue(jobs: List[dict],) -> List[Dict[str, Any]]:
    for job in jobs:
        job['status'] = getattr(job['status'], 'value', job['status'])
    return jobs


@register_encoder('jobs.queue_v2')
def encode_jobs_queue_v2(
        jobs_or_tuple) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
    # Support returning either a plain jobs list or a (jobs, total) tuple.
    # In a tuple the counts are None when the request skipped them.
    status_counts: Optional[Dict[str, int]] = {}
    # The 4-tuple is still accepted: a plugin runner pinned to the older
    # signature returns one, and it simply carries no infra options.
    infra_options: Optional[List[str]] = []
    if isinstance(jobs_or_tuple, tuple):
        if len(jobs_or_tuple) == 2:
            jobs, total = jobs_or_tuple
            total_no_filter = total
        elif len(jobs_or_tuple) == 4:
            jobs, total, status_counts, total_no_filter = jobs_or_tuple
        elif len(jobs_or_tuple) == 5:
            (jobs, total, status_counts, total_no_filter,
             infra_options) = jobs_or_tuple
        else:
            raise ValueError(f'Invalid jobs tuple: {jobs_or_tuple}')
    else:
        jobs = jobs_or_tuple
    # exclude_unset: fields the server never populated (because the request's
    # ``fields`` filter excluded them) are omitted from the payload instead of
    # being emitted as explicit nulls. Requests without a ``fields`` filter
    # populate every field, so their responses are unchanged.
    jobs_dict = [
        job.model_dump(by_alias=True, exclude_unset=True) for job in jobs
    ]
    for job in jobs_dict:
        job['status'] = job['status'].value
    if not isinstance(jobs_or_tuple, tuple):
        return jobs_dict
    return {
        'jobs': jobs_dict,
        'total': total,
        'total_no_filter': total_no_filter,
        'status_counts': status_counts,
        'infra_options': infra_options,
    }


def _encode_serve_status(
        service_statuses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for service_status in service_statuses:
        service_status['status'] = service_status['status'].value
        for replica_info in service_status.get('replica_info', []):
            replica_info['status'] = replica_info['status'].value
            replica_info['handle'] = encode_handle(replica_info['handle'])
    return service_statuses


@register_encoder('serve.status')
def encode_serve_status(
        service_statuses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return _encode_serve_status(service_statuses)


@register_encoder('jobs.pool_status')
def encode_jobs_pool_status(
        pool_statuses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return _encode_serve_status(pool_statuses)


@register_encoder('cost_report')
def encode_cost_report(
        cost_report: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # core.cost_report returns resources already encoded by encode_resources.
    for cluster_report in cost_report:
        if cluster_report['status'] is not None:
            cluster_report['status'] = cluster_report['status'].value
    return cost_report


@register_encoder('enabled_clouds')
def encode_enabled_clouds(clouds: List['clouds_lib.Cloud']) -> List[str]:
    enabled_clodus_list = [str(cloud) for cloud in clouds]
    return enabled_clodus_list


@register_encoder('storage_ls')
def encode_storage_ls(
        return_value: List[responses.StorageRecord]) -> List[Dict[str, Any]]:
    response_list = [storage_info.model_dump() for storage_info in return_value]
    for storage_info in response_list:
        storage_info['status'] = storage_info['status'].value
        storage_info['store'] = [store.value for store in storage_info['store']]
    return response_list


@register_encoder('volume_list')
def encode_volume_list(
        return_value: List[responses.VolumeRecord]) -> List[Dict[str, Any]]:
    return [volume_info.model_dump() for volume_info in return_value]


@register_encoder('job_status')
def encode_job_status(return_value: Dict[int, Any]) -> Dict[str, str]:
    for job_id in return_value.keys():
        if return_value[job_id] is not None:
            return_value[job_id] = return_value[job_id].value
    return {str(k): v for k, v in return_value.items()}


@register_encoder('kubernetes_node_info')
def encode_kubernetes_node_info(
        return_value: 'models.KubernetesNodesInfo') -> Dict[str, Any]:
    return return_value.to_dict()


@register_encoder('endpoints')
def encode_endpoints(return_value: Dict[int, str]) -> Dict[str, str]:
    return {str(k): v for k, v in return_value.items()}


@register_encoder('realtime_kubernetes_gpu_availability')
def encode_realtime_gpu_availability(
    return_value: List[Tuple[str,
                             List[Any]]]) -> List[Tuple[str, List[List[Any]]]]:
    # Convert RealtimeGpuAvailability namedtuples to lists
    # for JSON serialization.
    encoded = []
    for context, gpu_list in return_value:
        converted_gpu_list = []
        for gpu in gpu_list:
            assert isinstance(gpu, models.RealtimeGpuAvailability), (
                f'Expected RealtimeGpuAvailability, got {type(gpu)}')
            converted_gpu_list.append(list(gpu))
        encoded.append((context, converted_gpu_list))
    return encoded


@register_encoder('realtime_slurm_gpu_availability')
def encode_realtime_slurm_gpu_availability(
    return_value: List[Tuple[str, List[Any], Any]]
) -> List[Tuple[str, List[List[Any]], Any]]:
    # Convert RealtimeGpuAvailability namedtuples to lists
    # for JSON serialization.
    encoded = []
    for context, gpu_list, error in return_value:
        converted_gpu_list = []
        for gpu in gpu_list:
            assert isinstance(gpu, models.RealtimeGpuAvailability), (
                f'Expected RealtimeGpuAvailability, got {type(gpu)}')
            converted_gpu_list.append(list(gpu))
        encoded.append((context, converted_gpu_list, error))
    return encoded


@register_encoder('list_accelerators')
def encode_list_accelerators(
        return_value: Dict[str, List[Any]]) -> Dict[str, Any]:
    encoded: Dict[str, Any] = {}
    for accelerator_name, instances in return_value.items():
        # Convert InstanceTypeInfo namedtuples to lists for JSON serialization.
        converted_instances: List[Any] = []
        for instance in instances:
            assert isinstance(instance, common.InstanceTypeInfo), (
                f'Expected InstanceTypeInfo, got {type(instance)}')
            converted_instances.append(list(instance))
        encoded[accelerator_name] = converted_instances
    return encoded
