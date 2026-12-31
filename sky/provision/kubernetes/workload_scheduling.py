"""Kubernetes workload-aware scheduling support, for Kubernetes 1.37+.

When kubernetes.workload_aware_scheduling.enabled is set, each cluster gets a
scheduling.k8s.io Workload and a PodGroup made from its template, so the
default Kubernetes scheduler schedules the cluster's pods as a gang.

The API server serves these APIs only with the GenericWorkload feature gate and
the scheduling.k8s.io/v1beta1 API enabled; both are off by default in 1.37.
"""
import time
from typing import Any, Dict, Optional

from sky import exceptions
from sky import sky_logging
from sky.adaptors import kubernetes
from sky.provision import constants as provision_constants
from sky.provision.kubernetes import config as config_lib
from sky.provision.kubernetes import reads

logger = sky_logging.init_logger(__name__)

# Marks the pods of a gang. Older Kubernetes clients drop spec.schedulingGroup
# when reading a pod, so it cannot be relied on for that.
POD_GROUP_ANNOTATION = 'skypilot-pod-group'

SCHEDULING_API = ('scheduling.k8s.io', 'v1beta1')
WORKLOADS = 'workloads'
POD_GROUPS = 'podgroups'
_API_VERSION = '/'.join(SCHEDULING_API)
_TEMPLATE_NAME = 'cluster'

_DELETION_TIMEOUT_SECONDS = 60
_DELETION_POLL_SECONDS = 1


def uses_workload_scheduling(provider_config: Dict[str, Any]) -> bool:
    return bool(provider_config.get('workload_aware_scheduling'))


def add_to_pod_spec(pod_spec: Dict[str, Any], name: str) -> None:
    """Makes the pod a member of the PodGroup."""
    pod_spec['spec']['schedulingGroup'] = {'podGroupName': name}
    pod_spec['metadata'].setdefault('annotations',
                                    {})[POD_GROUP_ANNOTATION] = name


def _group_spec(provider_config: Dict[str, Any], node_config: Dict[str, Any],
                count: int) -> Dict[str, Any]:
    """The fields a PodGroup shares with the template it is made from."""
    spec: Dict[str, Any] = {
        'schedulingPolicy': {
            'gang': {
                'minCount': count
            }
        },
        # A cluster does not survive losing a node, so the scheduler should
        # preempt all of its pods or none.
        'disruptionMode': {
            'all': {}
        },
    }
    # Taken from the pod, which pod_config can change: the scheduler rejects a
    # PodGroup whose priority differs from its pods'.
    priority_class = node_config['spec'].get('priorityClassName')
    if priority_class:
        spec['priorityClassName'] = priority_class
    topology_key = provider_config.get('workload_topology_key')
    if topology_key is not None:
        spec['schedulingConstraints'] = {'topology': [{'key': topology_key}]}
    return spec


def ensure_pod_group(context: Optional[str], namespace: str, name: str,
                     provider_config: Dict[str, Any], node_config: Dict[str,
                                                                        Any],
                     count: int, has_live_pods: bool) -> bool:
    """Creates the cluster's Workload and PodGroup, or resizes existing ones.

    Returns:
        Whether new pods should join the PodGroup. False for a running cluster
        launched without one: its pods cannot join, so a gang that counts them
        would never be complete.

    Raises:
        exceptions.ProvisionUnsupportedError: The context does not support the
            APIs or the topology constraint, SkyPilot may not use them, or the
            running cluster has a different priority class or topology.
    """
    group_spec = _group_spec(provider_config, node_config, count)
    try:
        if has_live_pods:
            return _update_pod_group(context, namespace, name, group_spec)
        # Left over from an incomplete teardown, or still being torn down. Its
        # status and most of its spec cannot be changed.
        delete_pod_group(context, namespace, name)
        _wait_for_deletion(context, namespace, name)
        _create_pod_group(context, namespace, name,
                          node_config['metadata'].get('labels', {}), group_spec)
        return True
    except kubernetes.api_exception() as e:
        if e.status == 403:
            raise exceptions.ProvisionUnsupportedError(
                f'SkyPilot needs permission to get, create, patch and delete '
                f'workloads and podgroups in {SCHEDULING_API[0]} in namespace '
                f'{namespace!r} of context {context!r}.') from e
        raise


def _create_pod_group(context: Optional[str], namespace: str, name: str,
                      labels: Dict[str, str], group_spec: Dict[str,
                                                               Any]) -> None:
    metadata = {
        'name': name,
        'labels': {
            **labels,
            provision_constants.TAG_SKYPILOT_CLUSTER_NAME: name,
        },
    }
    try:
        workload = _create(
            context, namespace, WORKLOADS, {
                'apiVersion': _API_VERSION,
                'kind': 'Workload',
                'metadata': metadata,
                'spec': {
                    'podGroupTemplates': [{
                        'name': _TEMPLATE_NAME,
                        **group_spec
                    }]
                },
            })
    except kubernetes.api_exception() as e:
        if e.status == 404:
            raise exceptions.ProvisionUnsupportedError(
                f'Context {context!r} does not serve the {_API_VERSION} '
                f'Workload API, or namespace {namespace!r} does not exist. '
                'Workload-aware scheduling needs Kubernetes 1.37 or later with '
                'the GenericWorkload feature gate and the '
                f'{_API_VERSION} API enabled.') from e
        raise
    # The API server silently drops the constraint when its gate is off.
    template = workload['spec']['podGroupTemplates'][0]
    if ('schedulingConstraints' in group_spec and
            not template.get('schedulingConstraints')):
        delete_pod_group(context, namespace, name)
        raise exceptions.ProvisionUnsupportedError(
            f'Context {context!r} does not support '
            'kubernetes.workload_aware_scheduling.topology_key. It needs the '
            'TopologyAwareWorkloadScheduling feature gate.')
    _create(
        context,
        namespace,
        POD_GROUPS,
        {
            'apiVersion': _API_VERSION,
            'kind': 'PodGroup',
            'metadata': {
                **metadata,
                # Deleting the Workload by hand also removes the PodGroup.
                'ownerReferences': [{
                    'apiVersion': _API_VERSION,
                    'kind': 'Workload',
                    'name': name,
                    'uid': workload['metadata']['uid'],
                }],
            },
            'spec': {
                'workloadRef': {
                    'workloadName': name,
                    'templateName': _TEMPLATE_NAME,
                },
                **group_spec,
            },
        })


def _update_pod_group(context: Optional[str], namespace: str, name: str,
                      group_spec: Dict[str, Any]) -> bool:
    """Resizes the gang of a running cluster; False if it has none."""
    if _get(context, namespace, POD_GROUPS, name) is None:
        logger.debug(f'Cluster {name} runs without a PodGroup; its new pods '
                     'are scheduled individually.')
        return False
    workload = _get(context, namespace, WORKLOADS, name)
    if workload is not None:
        # Compared with the Workload, not the PodGroup, which the API server
        # gives the default PriorityClass when none is requested.
        templates = workload['spec']['podGroupTemplates']
        changed = [
            field for field in ('priorityClassName', 'schedulingConstraints')
            if (templates[0].get(field) or None) != group_spec.get(field)
        ]
        if changed:
            raise exceptions.ProvisionUnsupportedError(
                f'Cannot change the PodGroup\'s {", ".join(changed)} of a '
                'running cluster. Run `sky down` first.')
        if templates[0]['schedulingPolicy'] != group_spec['schedulingPolicy']:
            # A merge patch replaces the whole list, so send back what the API
            # server returned with only the size changed.
            templates[0]['schedulingPolicy'] = group_spec['schedulingPolicy']
            _patch(context, namespace, WORKLOADS, name,
                   {'podGroupTemplates': templates})
    # Before any pod is created. The scheduler never evicts running pods for
    # being fewer than minCount, but it holds new ones until the gang, running
    # pods included, is complete.
    _patch(context, namespace, POD_GROUPS, name,
           {'schedulingPolicy': group_spec['schedulingPolicy']})
    return True


def delete_pod_group(context: Optional[str], namespace: str, name: str) -> None:
    """Deletes the PodGroup and its Workload.

    Kubernetes keeps a deleted PodGroup until the last of its pods is gone, so
    this does not have to wait for them.
    """
    for plural in (POD_GROUPS, WORKLOADS):
        try:
            kubernetes.custom_objects_api(
                context).delete_namespaced_custom_object(
                    *SCHEDULING_API,
                    namespace,
                    plural,
                    name,
                    _request_timeout=config_lib.DELETION_TIMEOUT)
        except kubernetes.api_exception() as e:
            if e.status != 404:
                raise


def cleanup_pod_group(context: Optional[str], namespace: str,
                      name: str) -> None:
    """Deletes the PodGroup and its Workload, if this cluster has them.

    Unlike delete_pod_group(), tolerates a denied delete when there is nothing
    to delete. ensure_pod_group() deletes before it creates, so a launch that
    may not delete these objects did not create any, and failing its cleanup
    would hide the error that lets it fail over to another context.
    """
    try:
        delete_pod_group(context, namespace, name)
    except kubernetes.api_exception() as e:
        if e.status != 403:
            raise
        try:
            exists = any(
                _get(context, namespace, plural, name) is not None
                for plural in (POD_GROUPS, WORKLOADS))
        except kubernetes.api_exception() as get_error:
            if get_error.status != 403:
                raise
            # Only a cluster launched before the permissions were revoked can
            # have left something behind.
            logger.warning(
                f'No permission to delete or get PodGroup and Workload '
                f'{name!r} in namespace {namespace!r} of context {context!r}. '
                'If they exist, delete them manually.')
            return
        if exists:
            raise


def _wait_for_deletion(context: Optional[str], namespace: str,
                       name: str) -> None:
    deadline = time.time() + _DELETION_TIMEOUT_SECONDS
    while any(
            _get(context, namespace, plural, name) is not None
            for plural in (POD_GROUPS, WORKLOADS)):
        if time.time() > deadline:
            raise config_lib.KubernetesError(
                f'PodGroup {name!r} of an earlier launch was not deleted '
                f'within {_DELETION_TIMEOUT_SECONDS} seconds.')
        time.sleep(_DELETION_POLL_SECONDS)


def _get(context: Optional[str], namespace: str, plural: str,
         name: str) -> Optional[Dict[str, Any]]:
    try:
        return reads.custom_objects_api(
            context, consistency=reads.FRESH).get_namespaced_custom_object(
                *SCHEDULING_API,
                namespace,
                plural,
                name,
                _request_timeout=kubernetes.API_TIMEOUT)
    except kubernetes.api_exception() as e:
        if e.status == 404:
            return None
        raise


def _create(context: Optional[str], namespace: str, plural: str,
            body: Dict[str, Any]) -> Dict[str, Any]:
    return kubernetes.custom_objects_api(
        context).create_namespaced_custom_object(
            *SCHEDULING_API,
            namespace,
            plural,
            body,
            _request_timeout=kubernetes.API_TIMEOUT)


def _patch(context: Optional[str], namespace: str, plural: str, name: str,
           spec: Dict[str, Any]) -> None:
    kubernetes.custom_objects_api(context).patch_namespaced_custom_object(
        *SCHEDULING_API,
        namespace,
        plural,
        name,
        body={'spec': spec},
        _request_timeout=kubernetes.API_TIMEOUT)
