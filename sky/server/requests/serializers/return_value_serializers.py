"""Version-aware serializers for request return values.

These serializers run at encode() time when remote_api_version is available,
to handle backward compatibility for old clients.

The existing encoders.py handles object -> dict conversion at set_return_value()
time. This module handles dict -> JSON string serialization at encode() time,
with version-aware field filtering for backward compatibility.
"""
import base64
import binascii
from typing import Any, Callable, Dict, List

import orjson

from sky.server import constants as server_constants
from sky.server import versions

handlers: Dict[str, Callable[[Any], str]] = {}


def register_serializer(*names: str):
    """Decorator to register a version-aware serializer."""

    def decorator(func):
        for name in names:
            if name != server_constants.DEFAULT_HANDLER_NAME:
                name = server_constants.REQUEST_NAME_PREFIX + name
            if name in handlers:
                raise ValueError(f'Serializer {name} already registered: '
                                 f'{handlers[name]}')
            handlers[name] = func
        return func

    return decorator


def get_serializer(name: str) -> Callable[[Any], str]:
    """Get the serializer for a request name."""
    return handlers.get(name, handlers[server_constants.DEFAULT_HANDLER_NAME])


@register_serializer(server_constants.DEFAULT_HANDLER_NAME)
def default_serializer(return_value: Any) -> str:
    """The default serializer."""
    return orjson.dumps(return_value).decode('utf-8')


@register_serializer('kubernetes_node_info')
def serialize_kubernetes_node_info(return_value: Dict[str, Any]) -> str:
    """Serialize kubernetes node info with version compatibility.

    The is_ready field was added in API version 25. Remove it for old clients
    that don't recognize it.
    The cpu_count, memory_gb, cpu_free, and memory_free_gb fields were added
    in API version 26. Remove them for old clients that don't recognize them.
    """
    remote_api_version = versions.get_remote_api_version()
    if (return_value and remote_api_version is not None):
        for node_info in return_value.get('node_info_dict', {}).values():
            if remote_api_version < 25:
                # Remove is_ready field for old clients that don't recognize it
                node_info.pop('is_ready', None)
            if remote_api_version < 26:
                # Remove cpu_count, memory_gb, cpu_free, and
                # memory_free_gb fields for old clients that don't
                # recognize them
                node_info.pop('cpu_count', None)
                node_info.pop('memory_gb', None)
                node_info.pop('cpu_free', None)
                node_info.pop('memory_free_gb', None)
            if remote_api_version < 28:
                # Remove is_cordoned and taints fields for old clients that
                # don't recognize them
                node_info.pop('is_cordoned', None)
                node_info.pop('taints', None)
    return orjson.dumps(return_value).decode('utf-8')


def _needs_autostopping_compat() -> bool:
    """Check if the client predates API version 29 (AUTOSTOPPING).

    Before API version 29, AUTOSTOPPING did not exist and clusters being
    autostopped were set to INIT during status refresh. Old clients crash
    with ValueError if they receive the unknown status string.
    """
    remote_api_version = versions.get_remote_api_version()
    return remote_api_version is not None and remote_api_version < 29


def _needs_runcrate_compat() -> bool:
    """Check if the client predates Runcrate cloud support."""
    remote_api_version = versions.get_remote_api_version()
    return (remote_api_version is not None and
            remote_api_version < server_constants.MIN_RUNCRATE_API_VERSION)


def _is_runcrate_pickled(encoded_blob: Any) -> bool:
    """Returns True if a pickled blob references sky.clouds.runcrate."""
    if not isinstance(encoded_blob, str):
        return False
    try:
        raw = base64.b64decode(encoded_blob, validate=True)
    except (binascii.Error, ValueError):
        return False
    return b'sky.clouds.runcrate' in raw


def _strip_runcrate_handle(encoded_handle: Any) -> Any:
    """Returns None if a pickled handle references sky.clouds.runcrate."""
    if _is_runcrate_pickled(encoded_handle):
        return None
    return encoded_handle


@register_serializer('status')
def serialize_status(return_value: Any) -> str:
    """Serialize cluster status with backward compat for old clients."""
    if return_value is not None:
        autostopping_compat = _needs_autostopping_compat()
        runcrate_compat = _needs_runcrate_compat()
        if autostopping_compat or runcrate_compat:
            serialized = []
            for cluster in return_value:
                cluster_copy = dict(cluster)
                if (autostopping_compat and
                        cluster_copy.get('status') == 'AUTOSTOPPING'):
                    cluster_copy['status'] = 'INIT'
                if runcrate_compat and 'handle' in cluster_copy:
                    cluster_copy['handle'] = _strip_runcrate_handle(
                        cluster_copy['handle'])
                serialized.append(cluster_copy)
            return orjson.dumps(serialized).decode('utf-8')
    return orjson.dumps(return_value).decode('utf-8')


@register_serializer('status_kubernetes')
def serialize_status_kubernetes(return_value: Any) -> str:
    """Serialize kubernetes status with AUTOSTOPPING compat for old clients."""
    if return_value is not None and _needs_autostopping_compat():
        for cluster in return_value[0] + return_value[1]:
            if cluster['status'] == 'AUTOSTOPPING':
                cluster['status'] = 'INIT'
    return orjson.dumps(return_value).decode('utf-8')


@register_serializer('cost_report')
def serialize_cost_report(return_value: Any) -> str:
    """Serialize cost report with backward compat for old clients."""
    if return_value is not None:
        autostopping_compat = _needs_autostopping_compat()
        runcrate_compat = _needs_runcrate_compat()
        if autostopping_compat or runcrate_compat:
            serialized = []
            for cluster_report in return_value:
                if (runcrate_compat and
                        _is_runcrate_pickled(cluster_report.get('resources'))):
                    continue
                report_copy = dict(cluster_report)
                if (autostopping_compat and
                        report_copy.get('status') == 'AUTOSTOPPING'):
                    report_copy['status'] = 'INIT'
                serialized.append(report_copy)
            return orjson.dumps(serialized).decode('utf-8')
    return orjson.dumps(return_value).decode('utf-8')


@register_serializer('jobs.pool_status')
@register_serializer('serve.status')
def serialize_serve_status(return_value: Any) -> str:
    """Strip the bulky replica `handle` blob for new clients.

    Replicas carry a base64-pickled ``CloudVmRayResourceHandle`` (~8 KB
    each) that the dashboard/CLI never reads — they only need the small
    pre-computed ``infra`` / ``resources_str`` / ``resources_str_full``
    strings populated alongside it. For new clients (API_VERSION >=
    MIN_LAZY_REPLICA_HANDLE_API_VERSION) we replace the handle with
    ``None`` to keep the wire shape stable while cutting payload by ~99%
    for replica-heavy pools.

    Old clients still receive the full handle so SDK code that does
    ``record['replica_info'][i]['handle'].external_ips()`` keeps working.
    """
    remote_api_version = versions.get_remote_api_version()
    if return_value is not None and remote_api_version is not None:
        strip_all_handles = (
            remote_api_version >=
            server_constants.MIN_LAZY_REPLICA_HANDLE_API_VERSION)
        strip_runcrate = _needs_runcrate_compat()
        if strip_all_handles or strip_runcrate:
            serialized = []
            for service_status in return_value:
                service_copy = dict(service_status)
                if 'replica_info' in service_copy:
                    replicas = []
                    for replica_info in service_copy['replica_info']:
                        replica_copy = dict(replica_info)
                        if 'handle' in replica_copy:
                            if strip_all_handles:
                                replica_copy['handle'] = None
                            elif strip_runcrate:
                                replica_copy['handle'] = _strip_runcrate_handle(
                                    replica_copy['handle'])
                        replicas.append(replica_copy)
                    service_copy['replica_info'] = replicas
                serialized.append(service_copy)
            return orjson.dumps(serialized).decode('utf-8')
    return orjson.dumps(return_value).decode('utf-8')


def _needs_gpu_availability_compat() -> bool:
    """Check if the client builds RealtimeGpuAvailability from 4 fields."""
    remote_api_version = versions.get_remote_api_version()
    return (remote_api_version is not None and remote_api_version <
            server_constants.MIN_REALTIME_GPU_PARENT_API_VERSION)


@register_serializer('realtime_kubernetes_gpu_availability')
def serialize_realtime_kubernetes_gpu_availability(
        return_value: List[Any]) -> str:
    """Serialize Kubernetes GPU availability with version compatibility.

    The parent and fraction fields of each GPU were added in API version 77.
    Strip them for old clients that don't recognize them.
    """
    encoded = return_value
    if return_value and _needs_gpu_availability_compat():
        encoded = [[context, [gpu[:4]
                              for gpu in gpu_list]]
                   for context, gpu_list in return_value]
    return orjson.dumps(encoded).decode('utf-8')


@register_serializer('realtime_slurm_gpu_availability')
def serialize_realtime_slurm_gpu_availability(return_value: List[Any]) -> str:
    """Serialize Slurm GPU availability with version compatibility.

    The error field (3rd element) was added in API version 35. Strip it
    for old clients that don't recognize it.
    The parent and fraction fields of each GPU were added in API version 77.
    Strip them for old clients that don't recognize them.
    """
    if not return_value:
        return orjson.dumps(return_value).decode('utf-8')
    encoded = return_value
    if _needs_gpu_availability_compat():
        encoded = [[item[0], [gpu[:4]
                              for gpu in item[1]], *item[2:]]
                   for item in encoded]
    remote_api_version = versions.get_remote_api_version()
    if remote_api_version is not None and remote_api_version < 36:
        # Strip error field and filter out error entries for old clients.
        # Old servers never included failed clusters in the response.
        encoded = [
            item[:2] for item in encoded if len(item) < 3 or item[2] is None
        ]
    return orjson.dumps(encoded).decode('utf-8')
