"""Opt-in managed task results on dedicated Kueue Pod groups."""
import datetime
import functools
import time
from typing import Any, Dict, Optional, Tuple

from sky import clouds
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import kubernetes
from sky.backends import cloud_vm_ray_backend
from sky.jobs import state
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils

logger = sky_logging.init_logger(__name__)

_CONDITION = 'skypilot.co/JobFinished'
_FINALIZER = 'skypilot.co/retain-job-outcome'
_GROUP_LABEL = 'kueue.x-k8s.io/pod-group-name'
_WORKLOADS: Dict[str, Any] = dict(group='kueue.x-k8s.io',
                                  version='v1beta2',
                                  plural='workloads',
                                  _request_timeout=kubernetes.API_TIMEOUT)
_REASONS = {
    state.ManagedJobStatus.SUCCEEDED: 'Succeeded',
    state.ManagedJobStatus.FAILED: 'Failed',
    state.ManagedJobStatus.FAILED_SETUP: 'Failed',
}


@functools.lru_cache(maxsize=1)
def targets() -> Dict[Tuple[str, str], int]:
    """Read once at controller startup, before restoring per-job configs."""
    result = {}
    for item in skypilot_config.get_nested(('jobs', 'kueue_workload_retention'),
                                           []):
        key = (item['context'], item['namespace'])
        if key in result:
            logger.warning(
                f'Ignoring duplicate Kueue retention entry for {key}')
            continue
        result[key] = item['seconds']
    return result


def _preconditions(meta: Dict[str, Any]) -> Dict[str, str]:
    return {key: meta[key] for key in ('uid', 'resourceVersion')}


def _publish(context: Optional[str], namespace: str, name: str, job_id: int,
             task_id: int, reason: str, end_time: float) -> None:
    pods = reads.core_api(context, consistency=reads.FRESH).list_namespaced_pod(
        namespace,
        label_selector=f'{_GROUP_LABEL}={name}',
        _request_timeout=kubernetes.API_TIMEOUT).items
    if not pods:
        return
    for pod in pods:
        annotations = pod.metadata.annotations or {}
        if annotations.get('skypilot-managed-job-id') != str(job_id):
            return
    pod_uids = {p.metadata.uid for p in pods}
    reader = reads.custom_objects_api(context, consistency=reads.FRESH)
    api = kubernetes.custom_objects_api(context)
    target = dict(_WORKLOADS, namespace=namespace, name=name)
    result = dict(type=_CONDITION,
                  status='True',
                  reason=reason,
                  message=f'SkyPilot job {job_id}, task {task_id}',
                  lastTransitionTime=datetime.datetime.fromtimestamp(
                      end_time, datetime.timezone.utc).isoformat())
    for attempt in range(3):
        # The controller must be able to list Workloads to release the
        # finalizer, even after a restart. Verify that permission here.
        items = reader.list_namespaced_custom_object(
            **_WORKLOADS,
            namespace=namespace,
            field_selector=f'metadata.name={name}')['items']
        if len(items) != 1:
            return
        workload = items[0]
        meta = workload['metadata']
        owners = meta.get('ownerReferences', [])
        # Pod group names can be reused across recovery attempts.
        if meta.get('deletionTimestamp'):
            return
        if any(o['kind'] != 'Pod' or o['apiVersion'] != 'v1' for o in owners):
            return
        if {o['uid'] for o in owners} != pod_uids:
            return
        conditions = workload.get('status', {}).get('conditions', [])
        try:
            # Never write Kueue's Finished. It describes the Pod group and
            # can release quota before the Pods have stopped.
            existing = next((c for c in conditions if c['type'] == _CONDITION),
                            None)
            if existing and any(
                    existing.get(k) != v for k, v in result.items()):
                logger.warning(
                    f'Conflicting SkyPilot result on {namespace}/{name}')
                return
            if not existing:
                updated = api.patch_namespaced_custom_object_status(
                    **target,
                    body={
                        'metadata': _preconditions(meta),
                        'status': {
                            'conditions': [*conditions, result]
                        }
                    })
                meta = updated['metadata']
            finalizers = meta.get('finalizers', [])
            if _FINALIZER not in finalizers:
                api.patch_namespaced_custom_object(
                    **target,
                    body={
                        'metadata': {
                            **_preconditions(meta),
                            'labels': {
                                _FINALIZER: 'true'
                            },
                            'annotations': {
                                'skypilot.co/managed-job-id': str(job_id),
                                'skypilot.co/managed-task-id': str(task_id)
                            },
                            'finalizers': [*finalizers, _FINALIZER],
                        }
                    })
            return
        except kubernetes.api_exception() as e:
            if e.status != 409 or attempt == 2:
                raise


def record_outcome(cluster_name: str, job_id: int, task_id: int,
                   end_time: float) -> None:
    """A publication failure must not prevent normal cluster teardown."""
    try:
        if not targets():
            return
        handle = global_user_state.get_handle_from_cluster_name(cluster_name)
        if not isinstance(handle,
                          cloud_vm_ray_backend.CloudVmRayResourceHandle):
            return
        if not isinstance(handle.launched_resources.cloud, clouds.Kubernetes):
            return
        provider = global_user_state.get_cluster_yaml_dict(
            handle.cluster_yaml)['provider']
        namespace = kubernetes_utils.get_namespace_from_config(provider)
        if targets().get((provider['context'], namespace), 0) <= 0:
            return
        context = kubernetes_utils.get_control_context_from_config(provider)
        if (provider.get('cluster_uid') and
                kubernetes_utils.get_cluster_uid(context) !=
                provider['cluster_uid']):
            return
        # A concurrent cancellation may have won the terminal state update.
        status = state.get_job_status_with_task_id(job_id, task_id)
        if status is not None and status in _REASONS:
            _publish(context, namespace, handle.cluster_name_on_cloud, job_id,
                     task_id, _REASONS[status], end_time)
    except Exception:  # pylint: disable=broad-except
        logger.warning(f'Could not retain Kueue Workload for {cluster_name}',
                       exc_info=True)


def _release_expired(context_name: str, namespace: str, seconds: int) -> None:
    """Use the Workload as the durable record across controller restarts."""
    context = kubernetes_utils.get_control_context_from_config(
        {'context': context_name})
    reader = reads.custom_objects_api(context, consistency=reads.FRESH)
    items = reader.list_namespaced_custom_object(
        **_WORKLOADS, namespace=namespace, label_selector=f'{_FINALIZER}=true')
    for workload in items['items']:
        meta = workload['metadata']
        finalizers = meta.get('finalizers', [])
        if _FINALIZER not in finalizers:
            continue
        deleted = meta.get('deletionTimestamp')
        if seconds > 0:
            if not deleted:
                continue
            start = datetime.datetime.fromisoformat(
                deleted.replace('Z', '+00:00')).timestamp()
            if time.time() < start + seconds:
                continue
        try:
            kubernetes.custom_objects_api(
                context).patch_namespaced_custom_object(
                    **_WORKLOADS,
                    namespace=namespace,
                    name=meta['name'],
                    body={
                        'metadata': {
                            **_preconditions(meta),
                            'labels': {
                                _FINALIZER: None
                            },
                            'finalizers': [
                                f for f in finalizers if f != _FINALIZER
                            ],
                        }
                    })
        except kubernetes.api_exception() as e:
            if e.status not in (404, 409):
                logger.warning(f'Could not release {meta["name"]}: {e.reason}')


def reconcile_loop() -> None:
    """Run in the elected jobs garbage collector, outside the job loop."""
    while True:
        for target, seconds in targets().items():
            try:
                _release_expired(*target, seconds)
            except Exception:  # pylint: disable=broad-except
                logger.warning(f'Could not scan Kueue Workloads in {target}',
                               exc_info=True)
        time.sleep(5)
