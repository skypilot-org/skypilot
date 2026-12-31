"""SDK functions for cluster/job management."""
import itertools
import json
import shlex
import typing
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

import colorama

from sky import admin_policy
from sky import backends
from sky import catalog
from sky import clouds
from sky import dag as dag_lib
from sky import data
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import optimizer
from sky import sky_logging
from sky import skypilot_config
from sky import task as task_lib
from sky.adaptors import common as adaptors_common
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.backends import task_codegen
from sky.catalog import kubernetes_catalog
from sky.clouds import cloud as sky_cloud
from sky.jobs.server import core as managed_jobs_core
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.schemas.api import responses
from sky.server.requests import request_names
from sky.server.requests.serializers import encoders
from sky.skylet import autostop_lib
from sky.skylet import constants
from sky.skylet import job_lib
from sky.usage import usage_lib
from sky.utils import admin_policy_utils
from sky.utils import common
from sky.utils import common_utils
from sky.utils import context_utils
from sky.utils import controller_utils
from sky.utils import debug_utils
from sky.utils import log_links
from sky.utils import resources_utils
from sky.utils import rich_utils
from sky.utils import status_lib
from sky.utils import subprocess_utils
from sky.utils import ux_utils
from sky.utils.kubernetes import kubernetes_deploy_utils
from sky.workspaces import constants as workspace_constants
from sky.workspaces import core as workspaces_core
from sky.workspaces import visibility

if typing.TYPE_CHECKING:
    from sky import resources as resources_lib
    from sky.schemas.generated import jobsv1_pb2
else:
    jobsv1_pb2 = adaptors_common.LazyImport('sky.schemas.generated.jobsv1_pb2')

logger = sky_logging.init_logger(__name__)

# History records cost_report processes at a time.
_COST_REPORT_CHUNK_SIZE = 256

# ======================
# = Cluster Management =
# ======================


@usage_lib.entrypoint
def optimize(
    dag: 'dag_lib.Dag',
    minimize: common.OptimizeTarget = common.OptimizeTarget.COST,
    blocked_resources: Optional[List['resources_lib.Resources']] = None,
    quiet: bool = False,
    request_options: Optional[admin_policy.RequestOptions] = None
) -> 'dag_lib.Dag':
    """Finds the best execution plan for the given DAG.

    Args:
        dag: the DAG to optimize.
        minimize: whether to minimize cost or time.
        blocked_resources: a list of resources that should not be used.
        quiet: whether to suppress logging.
        request_options: Request options used in enforcing admin policies.
            This is only required when a admin policy is in use,
            see: https://docs.skypilot.co/en/latest/cloud-setup/policy.html
    Returns:
        The optimized DAG.

    Raises:
        exceptions.ResourcesUnavailableError: if no resources are available
            for a task.
        exceptions.NoCloudAccessError: if no public clouds are enabled.
    """
    # TODO: We apply the admin policy only on the first DAG optimization which
    # is shown on `sky launch`. The optimizer is also invoked during failover,
    # but we do not apply the admin policy there. We should apply the admin
    # policy in the optimizer, but that will require some refactoring.
    with admin_policy_utils.apply_and_use_config_in_current_request(
            dag,
            request_name=request_names.AdminPolicyRequestName.OPTIMIZE,
            request_options=request_options) as dag:
        dag.resolve_and_validate_volumes()
        # Use job group optimizer for job groups to properly handle
        # co-location constraints and show the combined optimizer table
        if dag.is_job_group():
            return optimizer.Optimizer.optimize_job_group(
                dag=dag,
                minimize=minimize,
                blocked_resources=blocked_resources,
                quiet=quiet)
        return optimizer.Optimizer.optimize(dag=dag,
                                            minimize=minimize,
                                            blocked_resources=blocked_resources,
                                            quiet=quiet)


@usage_lib.entrypoint
def status(
    cluster_names: Optional[Union[str, List[str]]] = None,
    refresh: common.StatusRefreshMode = common.StatusRefreshMode.NONE,
    all_users: bool = False,
    include_credentials: bool = False,
    summary_response: bool = False,
    include_handle: bool = True,
    limit: Optional[int] = None,
    after_launched_at: Optional[int] = None,
    after_name: Optional[str] = None,
) -> List[responses.StatusResponse]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Gets cluster statuses.

    If cluster_names is given, return those clusters. Otherwise, return all
    clusters.

    Each returned value has the following fields:

    .. code-block:: python

        {
            'name': (str) cluster name,
            'launched_at': (int) timestamp of last launch on this cluster,
            'handle': (ResourceHandle) an internal handle to the cluster,
            'last_use': (str) the last command/entrypoint that affected this
              cluster,
            'status': (sky.ClusterStatus) cluster status,
            'autostop': (int) idle time before autostop,
            'to_down': (bool) whether autodown is used instead of autostop,
            'metadata': (dict) metadata of the cluster,
            'user_hash': (str) user hash of the cluster owner,
            'user_name': (str) user name of the cluster owner,
            'resources_str': (str) the resource string representation of the
              cluster,
        }

    Each cluster can have one of the following statuses:

    - ``INIT``: The cluster may be live or down. It can happen in the following
      cases:

      - Ongoing provisioning or runtime setup. (A ``sky.launch()`` has started
        but has not completed.)
      - Or, the cluster is in an abnormal state, e.g., some cluster nodes are
        down, or the SkyPilot runtime is unhealthy. (To recover the cluster,
        try ``sky launch`` again on it.)

    - ``UP``: Provisioning and runtime setup have succeeded and the cluster is
      live.  (The most recent ``sky.launch()`` has completed successfully.)

    - ``STOPPED``: The cluster is stopped and the storage is persisted. Use
      ``sky.start()`` to restart the cluster.

    Autostop column:

    - The autostop column indicates how long the cluster will be autostopped
      after minutes of idling (no jobs running). If ``to_down`` is True, the
      cluster will be autodowned, rather than autostopped.

    Getting up-to-date cluster statuses:

    - In normal cases where clusters are entirely managed by SkyPilot (i.e., no
      manual operations in cloud consoles) and no autostopping is used, the
      table returned by this command will accurately reflect the cluster
      statuses.

    - In cases where the clusters are changed outside of SkyPilot (e.g., manual
      operations in cloud consoles; unmanaged spot clusters getting preempted)
      or for autostop-enabled clusters, use ``refresh=True`` to query the
      latest cluster statuses from the cloud providers.

    Args:
        cluster_names: a list of cluster names to query. If not
            provided, all clusters will be queried.
        refresh: whether to query the latest cluster statuses from the cloud
            provider(s).
        include_credentials: whether to fetch ssh credentials for cluster
            (credentials field in responses.StatusResponse)
        limit: return at most this many clusters, newest launch first.
        after_launched_at, after_name: the ``launched_at`` and ``name`` of the
            last cluster of the previous page; return the clusters after it.

    Returns:
        A list of dicts, with each dict containing the information of a
        cluster. If a cluster is found to be terminated or not found, it will
        be omitted from the returned list.
    """
    if (after_launched_at is None) != (after_name is None):
        raise ValueError('after_launched_at and after_name go together.')
    common_utils.check_page(limit, after_name is not None)
    clusters = backend_utils.get_clusters(
        refresh=refresh,
        cluster_names=cluster_names,
        all_users=all_users,
        include_credentials=include_credentials,
        summary_response=summary_response,
        include_handle=include_handle,
        limit=limit,
        after=(None if after_name is None else
               (typing.cast(int, after_launched_at), after_name)))

    status_responses = []
    workspaces = skypilot_config.get_nested(('workspaces',), {})
    for cluster in clusters:
        if cluster.get('workspace') is not None:
            cluster['workspace_name'] = skypilot_config.get_workspace_name(
                cluster['workspace'], workspaces)
        try:
            status_responses.append(
                responses.StatusResponse.model_validate(cluster))
        except Exception as e:  # pylint: disable=broad-except
            logger.warning('Failed to validate status responses for cluster '
                           f'{cluster.get("name")}: {e}')
    return status_responses


def status_kubernetes(
) -> Tuple[List['kubernetes_utils.KubernetesSkyPilotClusterInfoPayload'],
           List['kubernetes_utils.KubernetesSkyPilotClusterInfoPayload'],
           List[responses.ManagedJobRecord], Optional[str]]:
    """Gets all SkyPilot clusters and jobs in the Kubernetes cluster.

    Managed jobs and services are also included in the clusters returned.
    The caller must parse the controllers to identify which clusters are run
    as managed jobs or services.
all_clusters, unmanaged_clusters, all_jobs, context
    Returns:
        A tuple containing:
        - all_clusters: List of KubernetesSkyPilotClusterInfoPayload with info
            for all clusters, including managed jobs, services and controllers.
        - unmanaged_clusters: List of KubernetesSkyPilotClusterInfoPayload with
            info for all clusters excluding managed jobs and services.
            Controllers are included.
        - all_jobs: List of managed jobs from all controllers. Each entry is a
            dictionary job info, see jobs.queue_from_kubernetes_pod for details.
        - context: Kubernetes context used to fetch the cluster information.
    """
    context = kubernetes_utils.get_current_kube_config_context_name()
    try:
        pods = kubernetes_utils.get_skypilot_pods(context)
    except exceptions.ResourcesUnavailableError as e:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Failed to get SkyPilot pods from '
                             f'Kubernetes: {str(e)}') from e
    all_clusters, jobs_controllers, _ = (kubernetes_utils.process_skypilot_pods(
        pods, context))
    all_jobs = []
    with rich_utils.safe_status(
            ux_utils.spinner_message(
                '[bold cyan]Checking in-progress managed jobs[/]')) as spinner:
        for i, job_controller_info in enumerate(jobs_controllers):
            user = job_controller_info.user
            pod = job_controller_info.pods[0]
            status_message = '[bold cyan]Checking managed jobs controller'
            if len(jobs_controllers) > 1:
                status_message += f's ({i + 1}/{len(jobs_controllers)})'
            spinner.update(f'{status_message}[/]')
            try:
                job_list = managed_jobs_core.queue_from_kubernetes_pod(
                    pod.metadata.name, context=context)
            except RuntimeError as e:
                logger.warning('Failed to get managed jobs from controller '
                               f'{pod.metadata.name}: {str(e)}')
                job_list = []
            # Add user field to jobs
            for job in job_list:
                job['user'] = user
            all_jobs.extend(job_list)
    # Reconcile cluster state between managed jobs and clusters:
    # To maintain a clear separation between regular SkyPilot clusters
    # and those from managed jobs, we need to exclude the latter from
    # the main cluster list.
    # We do this by reconstructing managed job cluster names from each
    # job's name and ID. We then use this set to filter out managed
    # clusters from the main cluster list. This is necessary because there
    # are no identifiers distinguishing clusters from managed jobs from
    # regular clusters.
    managed_job_cluster_names = set()
    for job in all_jobs:
        # Managed job cluster name is <job_name>-<job_id>
        managed_cluster_name = f'{job["job_name"]}-{job["job_id"]}'
        managed_job_cluster_names.add(managed_cluster_name)
    unmanaged_clusters = [
        c for c in all_clusters
        if c.cluster_name not in managed_job_cluster_names
    ]
    all_clusters = [
        kubernetes_utils.KubernetesSkyPilotClusterInfoPayload.from_cluster(c)
        for c in all_clusters
    ]
    unmanaged_clusters = [
        kubernetes_utils.KubernetesSkyPilotClusterInfoPayload.from_cluster(c)
        for c in unmanaged_clusters
    ]
    all_jobs = [responses.ManagedJobRecord(**job) for job in all_jobs]
    return all_clusters, unmanaged_clusters, all_jobs, context


@typing.overload
def get_cluster_events(
    cluster_name: Optional[str] = ...,
    cluster_hash: Optional[str] = ...,
    event_type: str = ...,
    include_timestamps: Literal[False] = ...,
    limit: Optional[int] = ...,
) -> List[str]:
    ...


@typing.overload
def get_cluster_events(
    cluster_name: Optional[str] = ...,
    cluster_hash: Optional[str] = ...,
    event_type: str = ...,
    include_timestamps: Literal[True] = ...,
    limit: Optional[int] = ...,
) -> List[Dict[str, Union[str, int]]]:
    ...


@typing.overload
def get_cluster_events(
    cluster_name: Optional[str] = ...,
    cluster_hash: Optional[str] = ...,
    event_type: str = ...,
    include_timestamps: bool = ...,
    limit: Optional[int] = ...,
) -> Union[List[str], List[Dict[str, Union[str, int]]]]:
    ...


def get_cluster_events(
    cluster_name: Optional[str] = None,
    cluster_hash: Optional[str] = None,
    event_type: str = 'STATUS_CHANGE',
    include_timestamps: bool = False,
    limit: Optional[int] = None
) -> Union[List[str], List[Dict[str, Union[str, int]]]]:
    """Get events for a cluster.

    Args:
        cluster_name: Name of the cluster. Cannot be specified if cluster_hash
            is specified.
        cluster_hash: Hash of the cluster. Cannot be specified if cluster_name
            is specified.
        event_type: Type of events to retrieve (e.g. 'STATUS_CHANGE' or
            'DEBUG'). Multiple types may be requested as a comma-separated
            string (e.g. 'STATUS_CHANGE,LAUNCH_PROGRESS'); the results are
            merged and ordered by timestamp.
        include_timestamps: If True, returns list of dicts with 'reason' and
            'transitioned_at' fields. If False, returns list of reason strings.
        limit: If specified, returns at most this many events (most recent).
            If None, returns all events.

    Returns:
        If include_timestamps is False: List of event reason strings.
        If include_timestamps is True: List of dicts with 'reason' and
            'transitioned_at' (unix timestamp) fields.
        Events are ordered from oldest to newest.
    """
    event_type_enums = []
    for event_type_str in event_type.split(','):
        name = event_type_str.strip()
        if not name:
            continue
        try:
            event_type_enums.append(global_user_state.ClusterEventType(name))
        except ValueError:
            # A name this server does not know is dropped, not fatal. The
            # callers are dashboards shipped separately from the server, so a
            # newer one routinely asks for a type an older server has no rows
            # of -- and raising there fails the whole request, taking the
            # types it *could* have answered with it. Dropping degrades to
            # "no rows of that type", which is also the truth.
            logger.debug(f'Ignoring unknown cluster event type {name!r}.')
    if not event_type_enums:
        # Nothing valid at all is still an error rather than a silent empty
        # answer: an empty type list translates to `type IN ()`, i.e. no
        # events, which a caller would read as "this cluster has no history".
        raise ValueError(f'No valid cluster event type in {event_type!r}.')
    workspaces_filter = workspaces_core.get_readable_workspace_names()
    if workspaces_filter is not None:
        # Events are readable iff the cluster's history is. A denied caller
        # gets the same answer as for a cluster that does not exist.
        cluster_hash, workspace = (
            global_user_state.get_cluster_history_workspace(
                cluster_hash, cluster_name))
        if workspace not in workspaces_filter:
            if cluster_name is not None:
                raise ValueError(f'Hash for cluster {cluster_name} not found.')
            return []
        # Read the hash that was checked, in case the name is reused meanwhile.
        cluster_name = None
    return global_user_state.get_cluster_events(
        cluster_name=cluster_name,
        cluster_hash=cluster_hash,
        event_type=event_type_enums,
        include_timestamps=include_timestamps,
        limit=limit)


def endpoints(cluster: str,
              port: Optional[Union[int, str]] = None) -> Dict[int, str]:
    """Gets the endpoint for a given cluster and port number (endpoint).

    Args:
        cluster: The name of the cluster.
        port: The port number to get the endpoint for. If None, endpoints
            for all ports are returned..

    Returns: A dictionary of port numbers to endpoints. If port is None,
        the dictionary will contain all ports:endpoints exposed on the cluster.

    Raises:
    ValueError: if the cluster is not UP or the endpoint is not exposed.
        RuntimeError: if the cluster has no ports to be exposed or no endpoints
            are exposed yet.
    """
    with rich_utils.safe_status(
            ux_utils.spinner_message(
                f'Fetching endpoints for cluster {cluster}')):
        result = backend_utils.get_endpoints(cluster=cluster, port=port)
        return result


@usage_lib.entrypoint
def cost_report(days: Optional[int] = None,
                dashboard_summary_response: bool = False,
                cluster_hashes: Optional[List[str]] = None,
                cluster_names: Optional[List[str]] = None,
                exclude_managed_clusters: bool = False) -> List[Dict[str, Any]]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Get all cluster cost reports, including those that have been downed.

    Each returned value has the following fields:

    .. code-block:: python

        {
            'name': (str) cluster name,
            'launched_at': (int) timestamp of last launch on this cluster,
            'duration': (int) total seconds that cluster was up and running,
            'last_use': (str) the last command/entrypoint that affected this
            'num_nodes': (int) number of nodes launched for cluster,
            'resources': (resources.Resources) type of resource launched,
            'cluster_hash': (str) unique hash identifying cluster,
            'usage_intervals': (List[Tuple[int, int]]) cluster usage times,
            'total_cost': (float) cost given resources and usage intervals,
            'cloud': (str) cloud of the cluster,
            'region': (str) region of the cluster,
            'zone': (str) zone of the cluster, if any,
            'cpus': (str) number of vCPUs of the cluster,
            'memory': (str) memory of the cluster,
            'accelerators': (str) accelerators of the cluster,
            'resources_str': (str) resources string of the cluster,
            'resources_str_full': (str) full resources string of the cluster,
        }

    The estimated cost column indicates price for the cluster based on the type
    of resources being used and the duration of use up until the call to
    status. This means if the cluster is UP, successive calls to report will
    show increasing price. The estimated cost is calculated based on the local
    cache of the cluster status, and may not be accurate for the cluster with
    autostop/use_spot set or terminated/stopped on the cloud console.

    Args:
        days: Number of days to look back from now. Active clusters are always
            included. Historical clusters are only included if they were last
            used within the past 'days' days. Defaults to 30 days.
        dashboard_summary_response: If True, return an abbreviated payload
            suitable for dashboard list views. Has no effect when
            cluster_hashes or cluster_names is provided (filtered queries
            always return the full record).
        cluster_hashes: If provided, only include clusters whose hash is in
            this list.
        cluster_names: If provided, only include clusters whose name is in
            this list. When both cluster_hashes and cluster_names are
            provided, rows matching either are returned (logical OR). Note
            that a single cluster name may map to multiple history records
            when the name is reused across launches.
        exclude_managed_clusters: If True, exclude clusters launched by a
            controller (managed jobs and services). Used by the dashboard so
            that clusters backing managed jobs do not show up in the cluster
            history view.

    Returns:
        A list of dicts, with each dict containing the cost information of a
        cluster. 'resources' is already encoded for the API response, and
        sky.cost_report decodes it back to a resources.Resources.
    """
    if days is None:
        days = constants.COST_REPORT_DEFAULT_DAYS

    abbreviate_response = (dashboard_summary_response and
                           cluster_hashes is None and cluster_names is None)

    history = iter(
        global_user_state.iter_clusters_from_history(
            days=days,
            abbreviate_response=abbreviate_response,
            cluster_hashes=cluster_hashes,
            cluster_names=cluster_names,
            exclude_managed_clusters=exclude_managed_clusters,
            workspaces_filter=workspaces_core.get_readable_workspace_names()))

    def _process_cluster_report(
            cluster_report: Dict[str, Any]) -> Dict[str, Any]:
        """Process cluster report by calculating cost and adding fields."""
        # Make a copy to avoid modifying the original
        report = cluster_report.copy()

        def get_total_cost(cluster_report: dict) -> float:
            duration = cluster_report['duration']
            launched_resources = cluster_report['resources']
            # launched_resources describes one task node (one slice for a
            # multi-host TPU slice on Kubernetes, which has a pod per VM).
            launched_nodes = kubernetes_utils.num_task_nodes(
                cluster_report['num_nodes'], launched_resources)

            cost = (launched_resources.get_cost(duration) * launched_nodes)
            return cost

        try:
            report['total_cost'] = get_total_cost(report)
        except Exception as e:  # pylint: disable=broad-except
            # Ok to skip the total cost as this is just for display purposes.
            logger.warning(f'Failed to get total cost for cluster '
                           f'{report["name"]}: {str(e)}')
            report['total_cost'] = 0.0

        return report

    # Records are processed a chunk at a time, and each one's resources are
    # encoded for the response as soon as its fields are derived, so only one
    # chunk of unpickled resources is alive at a time.
    cluster_reports: List[Dict[str, Any]] = []
    while True:
        chunk = list(itertools.islice(history, _COST_REPORT_CHUNK_SIZE))
        if not chunk:
            break
        if not abbreviate_response:
            # Process clusters in parallel
            chunk = subprocess_utils.run_in_parallel(_process_cluster_report,
                                                     chunk)
        for report in chunk:
            _update_record_with_resources(report, dashboard_summary_response)
            if dashboard_summary_response:
                report.pop('usage_intervals')
                report.pop('user_hash')
                report.pop('resources')
            else:
                report['resources'] = encoders.encode_resources(
                    report['resources'])
        cluster_reports.extend(chunk)
    logger.debug(
        f'{len(cluster_reports)} clusters found from history with {days} days.')
    return cluster_reports


def _update_record_with_resources(
        record: Dict[str, Any],
        dashboard_summary_response: bool = False) -> None:
    """Add resource fields for dashboard compatibility."""
    if record is None:
        return
    resources = record.get('resources')
    if resources is None:
        return
    if not dashboard_summary_response:
        fields = ['cloud', 'region', 'zone', 'cpus', 'memory', 'accelerators']
    else:
        # The dashboard builds the Infra cell as `cloud (zone-or-region)` for
        # both live and terminated clusters, so the abbreviated payload needs
        # the location fields but not the resource size fields.
        fields = ['cloud', 'region', 'zone']
    for field in fields:
        try:
            value = getattr(resources, field)
            # A None zone/region (zone-less clouds, legacy records) must not
            # become the string 'None' in the payload.
            record[field] = str(value) if value is not None else None
        except Exception as e:  # pylint: disable=broad-except
            # Ok to skip the fields as this is just for display
            # purposes.
            logger.debug(f'Failed to get resources.{field} for cluster '
                         f'{record["name"]}: {str(e)}')
            record[field] = None

    # Add resources_str and resources_str_full for dashboard
    # compatibility
    num_nodes = record.get('num_nodes', 1)
    try:
        resource_str_simple, resource_str_full = (
            resources_utils.format_resource(resources, simplified_only=False))
        record['resources_str'] = f'{num_nodes}x{resource_str_simple}'
        record['resources_str_full'] = f'{num_nodes}x{resource_str_full}'
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to get resources_str for cluster '
                     f'{record["name"]}: {str(e)}')
        for field in fields:
            record[field] = None
        record['resources_str'] = '-'
        record['resources_str_full'] = '-'


def _start(
    cluster_name: str,
    idle_minutes_to_autostop: Optional[int] = None,
    wait_for: Optional[autostop_lib.AutostopWaitFor] = (
        autostop_lib.DEFAULT_AUTOSTOP_WAIT_FOR),
    retry_until_up: bool = False,
    down: bool = False,  # pylint: disable=redefined-outer-name
    force: bool = False,
) -> backends.CloudVmRayResourceHandle:

    cluster_status, handle = backend_utils.refresh_cluster_status_handle(
        cluster_name)
    if handle is None:
        raise exceptions.ClusterDoesNotExist(
            f'Cluster {cluster_name!r} does not exist.')
    if not force and cluster_status == status_lib.ClusterStatus.UP:
        sky_logging.print(f'Cluster {cluster_name!r} is already up.')
        return handle
    assert force or cluster_status in (
        status_lib.ClusterStatus.INIT,
        status_lib.ClusterStatus.STOPPED), cluster_status

    backend = backend_utils.get_backend_from_handle(handle)
    if not isinstance(backend, backends.CloudVmRayBackend):
        raise exceptions.NotSupportedError(
            f'Starting cluster {cluster_name!r} with backend {backend.NAME} '
            'is not supported.')

    hook: Optional[str] = None
    hook_timeout: Optional[int] = None
    restore_autostop = False
    controller = controller_utils.Controllers.from_name(cluster_name)
    if controller is not None:
        if down or idle_minutes_to_autostop:
            arguments = []
            if down:
                arguments.append('`down`')
            if idle_minutes_to_autostop is not None:
                arguments.append('`idle_minutes_to_autostop`')
            arguments_str = ' and '.join(arguments) + ' argument'
            if len(arguments) > 1:
                arguments_str += 's'
            raise ValueError(
                'Passing per-request autostop/down settings is currently not '
                'supported when starting SkyPilot controllers. To '
                f'fix: omit the {arguments_str} to use the '
                f'default autostop settings from config.')

        # Get the autostop resources, from which we extract the correct autostop
        # config.
        controller_resources = controller_utils.get_controller_resources(
            controller, [])
        # All resources should have the same autostop config.
        controller_resource = list(controller_resources)[0]
        controller_autostop_config = controller_resource.autostop_config
        if (controller_autostop_config is not None and
                controller_autostop_config.enabled):
            idle_minutes_to_autostop = controller_autostop_config.idle_minutes
            down = controller_autostop_config.down
            wait_for = controller_autostop_config.wait_for
            # `controller_resource.hooks` is populated only when the user
            # wrote the legacy `autostop.hook` field under
            # `*.controller.resources` in ~/.sky/config.yaml (master-compat
            # surface — the new `hooks:` form is rejected at schema time
            # by _get_controller_schema). Resources.from_yaml_config
            # routes the legacy field into _hooks with events=[stop] or
            # events=[down] depending on autostop.down.
            #
            # Pull it back out into the pre-v7 wire fields
            # (`hook` / `hook_timeout`) so non-consolidated controllers
            # running an older skylet (< SKYLET_LIB_VERSION 7) — i.e.
            # controllers that haven't been re-launched since the client
            # upgrade — still receive the hook via the legacy
            # SetAutostop fields. AutostopCodeGen.set_autostop dual-emits
            # both `hook` and `hooks`, so v7+ skylets get it via either
            # path; this loop only matters for the v<7 case.
            #
            # TODO(zpoint): remove after v0.15.0 — aligned with the
            # autostop.hook removal already pinned at v0.15.0 in
            # sky/utils/schemas.py:_AUTOSTOP_SCHEMA.
            legacy_event = ('down'
                            if controller_autostop_config.down else 'stop')
            for entry in (controller_resource.hooks or []):
                if legacy_event in entry.get('events', []):
                    hook = entry['run']
                    hook_timeout = entry.get('timeout')
                    break
    else:
        # For non-controller clusters, restore autostop configuration from
        # database if not explicitly provided.
        if idle_minutes_to_autostop is None:
            cluster_record = global_user_state.get_cluster_from_name(
                cluster_name, include_user_info=False, summary_response=True)
            if cluster_record is not None:
                stored_autostop = cluster_record.get('autostop', -1)
                stored_to_down = cluster_record.get('to_down', False)
                # Restore autostop if it was previously set (autostop > 0)
                if stored_autostop > 0:
                    logger.warning(f'Restoring cluster {cluster_name!r} with '
                                   f'autostop set to {stored_autostop} minutes'
                                   f'. To turn off autostop, run: '
                                   f'`sky autostop {cluster_name} --cancel`')
                    idle_minutes_to_autostop = stored_autostop
                    restore_autostop = True
                    # Only restore 'down' if it was explicitly set and we're
                    # restoring autostop
                    if stored_to_down:
                        down = stored_to_down
                elif stored_autostop == 0:
                    logger.warning(
                        f'Autostop was previously set to 0 minutes '
                        f'for cluster {cluster_name!r} so it will '
                        'not be restored. To turn on autostop, run: '
                        f'`sky autostop {cluster_name} -i <minutes>`')

    usage_lib.record_cluster_name_for_current_operation(cluster_name)

    # As in sky launch, validate an explicit timer against the upcoming
    # credential upload before resuming any billable VMs.
    if (not restore_autostop and idle_minutes_to_autostop is not None and
            idle_minutes_to_autostop >= 0 and
            isinstance(handle.launched_resources.cloud, clouds.HotAisle)):
        feature = (clouds.CloudImplementationFeatures.AUTODOWN
                   if down else clouds.CloudImplementationFeatures.AUTOSTOP)
        backend.register_info(requested_features={feature})

    with dag_lib.Dag():
        dummy_task = task_lib.Task().set_resources(handle.launched_resources)
        # num_nodes counts task nodes: one per slice for a multi-host TPU
        # slice on Kubernetes, whose cluster has one node per VM.
        dummy_task.num_nodes = kubernetes_utils.num_task_nodes(
            handle.launched_nodes, handle.launched_resources)
    (handle, _) = backend.provision(dummy_task,
                                    to_provision=handle.launched_resources,
                                    dryrun=False,
                                    stream_logs=True,
                                    cluster_name=cluster_name,
                                    retry_until_up=retry_until_up)
    storage_mounts = backend.get_storage_mounts_metadata(handle.cluster_name)
    # Passing all_file_mounts as None ensures the local source set in Storage
    # to not redundantly sync source to the bucket.
    backend.sync_file_mounts(handle=handle,
                             all_file_mounts=None,
                             storage_mounts=storage_mounts)
    if (restore_autostop and
            isinstance(handle.launched_resources.cloud, clouds.HotAisle) and
            handle.launched_resources.remote_identity_none_at_launch):
        # Don't trust stale files left on a resumed VM. Clear the old timer
        # on the head and in the cluster record.
        logger.warning(
            f'Cluster {cluster_name!r} is running without automatic shutdown. '
            'The saved timer could not be restored because matching Hot Aisle '
            'credentials were not uploaded. Use '
            f'`sky stop {cluster_name}` or `sky down {cluster_name}` manually.')
        idle_minutes_to_autostop = -1
        down = False
    if idle_minutes_to_autostop is not None:
        # For controller clusters, hook comes from controller_autostop_config.
        # For regular clusters, hook is None so it will be inherited from the
        # existing config on the remote cluster.
        hooks_list: Optional[List[Dict[str, Any]]] = None
        if controller is not None and controller_resources:
            # pylint: disable=unsubscriptable-object
            hooks_list = list(controller_resources)[0].hooks
        elif handle.launched_resources is not None:
            hooks_list = handle.launched_resources.hooks
        backend.set_autostop(handle,
                             idle_minutes_to_autostop,
                             wait_for,
                             down,
                             hook=hook,
                             hook_timeout=hook_timeout,
                             hooks=hooks_list)
    return handle


@usage_lib.entrypoint
def start(
    cluster_name: str,
    idle_minutes_to_autostop: Optional[int] = None,
    wait_for: Optional[autostop_lib.AutostopWaitFor] = (
        autostop_lib.DEFAULT_AUTOSTOP_WAIT_FOR),
    retry_until_up: bool = False,
    down: bool = False,  # pylint: disable=redefined-outer-name
    force: bool = False,
) -> backends.CloudVmRayResourceHandle:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Restart a cluster.

    If a cluster is previously stopped (status is STOPPED) or failed in
    provisioning/runtime installation (status is INIT), this function will
    attempt to start the cluster.  In the latter case, provisioning and runtime
    installation will be retried.

    Auto-failover provisioning is not used when restarting a stopped
    cluster. It will be started on the same cloud, region, and zone that were
    chosen before.

    If a cluster is already in the UP status, this function has no effect.

    Args:
        cluster_name: name of the cluster to start.
        idle_minutes_to_autostop: automatically stop the cluster after this
            many minute of idleness, i.e., no running or pending jobs in the
            cluster's job queue. Idleness gets reset whenever setting-up/
            running/pending jobs are found in the job queue. Setting this
            flag is equivalent to running ``sky.launch()`` and then
            ``sky.autostop(idle_minutes=<minutes>)``. If not set, the
            cluster will not be autostopped.
        retry_until_up: whether to retry launching the cluster until it is
            up.
        down: Autodown the cluster: tear down the cluster after specified
            minutes of idle time after all jobs finish (successfully or
            abnormally). Requires ``idle_minutes_to_autostop`` to be set.
        force: whether to force start the cluster even if it is already up.
            Useful for upgrading SkyPilot runtime.

    Raises:
        ValueError: argument values are invalid: (1) if ``down`` is set to True
          but ``idle_minutes_to_autostop`` is None; (2) if the specified
          cluster is the managed jobs controller, and either
          ``idle_minutes_to_autostop`` is not None or ``down`` is True (omit
          them to use the default autostop settings).
        sky.exceptions.ClusterDoesNotExist: the specified cluster does not
          exist.
        sky.exceptions.NotSupportedError: if the cluster to restart was
          launched using a non-default backend that does not support this
          operation.
        sky.exceptions.ClusterOwnerIdentitiesMismatchError: if the cluster to
            restart was launched by a different user.
    """
    if down and idle_minutes_to_autostop is None:
        raise ValueError(
            '`idle_minutes_to_autostop` must be set if `down` is True.')
    return _start(cluster_name,
                  idle_minutes_to_autostop,
                  wait_for,
                  retry_until_up,
                  down,
                  force=force)


def _stop_not_supported_message(resources: 'resources_lib.Resources') -> str:
    if resources.use_spot:
        message = ('Stopping spot instances is currently not supported on '
                   f'{resources.cloud}')
    else:
        cloud_name = resources.cloud.display_name(
        ) if resources.cloud else resources.cloud
        message = ('Stopping is currently not supported for '
                   f'{cloud_name}')
    return message


def _graceful_job_cancel(handle: backends.ResourceHandle,
                         backend: backends.Backend,
                         cluster_name: str,
                         timeout: Optional[int] = None,
                         terminate: bool = True) -> None:
    """Stop jobs and flush rclone uploads on all nodes in parallel."""
    op = 'shutdown' if terminate else 'stop'
    if (not isinstance(handle, backends.CloudVmRayResourceHandle) or
            not isinstance(backend, backends.CloudVmRayBackend)):
        logger.warning(f'Graceful {op} only available for '
                       'CloudVmRayBackend. Skipping...')
        return

    # Kill all running jobs on the cluster
    logger.info(f'Graceful {op} enabled. Terminating user jobs on '
                f'{cluster_name}...')
    try:
        backend.cancel_jobs(handle, jobs=None, cancel_all=True)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to cancel jobs: {e}')

    # Flush rclone uploads on all nodes in parallel
    logger.info('Flushing MOUNT_CACHED uploads on all nodes of '
                f'{cluster_name!r}...')

    # Get the flush script
    flush_script = task_codegen.TaskCodeGen.get_rclone_flush_script()

    # Wrap with timeout if specified
    if timeout:
        flush_script = f'timeout {timeout} bash -c {shlex.quote(flush_script)}'

    try:
        runners = handle.get_command_runners()
    except Exception as e:  # pylint: disable=broad-except
        # Not every provisioner can produce command runners (e.g. a runtime
        # that offers no exec access into the instances). Skip the flush
        # instead of propagating, so the caller can still tear the cluster
        # down; otherwise its resources would be leaked.
        logger.warning('Skipping MOUNT_CACHED upload flush on '
                       f'{cluster_name!r}: failed to get command runners: {e}')
        return
    node_args = [(i, runner) for i, runner in enumerate(runners)]
    errors = []
    logger.debug(f'Waiting for uploads on {len(runners)} node(s)...')

    def run_flush_on_node(args):
        """Run flush script on a single node."""
        node_id, runner = args
        try:
            returncode, stdout, stderr = runner.run(
                flush_script,
                stream_logs=False,
                require_outputs=True,
            )
            return (node_id, returncode, stdout, stderr)
        except Exception as e:  # pylint: disable=broad-except
            return (node_id, -1, '', str(e))

    parallel_results = subprocess_utils.run_in_parallel(
        run_flush_on_node,
        node_args,
        num_threads=len(runners),
    )

    for node_id, returncode, _, stderr in parallel_results:
        if returncode == 0:
            logger.debug(f'Node {node_id}: uploads flushed successfully')
        elif returncode == 124:  # timeout exit code
            logger.warning(f'Node {node_id}: flush timed out after {timeout}s')
            errors.append(f'Node {node_id}: timeout')
        else:
            logger.warning(
                f'Node {node_id}: flush failed (rc={returncode}): {stderr}')
            errors.append(f'Node {node_id}: {stderr}')

    if errors:
        logger.warning(f'Some nodes had flush errors: {errors}')
    else:
        logger.debug(f'All MOUNT_CACHED uploads completed on {cluster_name!r}')


def _user_action_event_reason(action: str) -> str:
    """The cluster-event reason for a user-requested lifecycle action.

    Names the requesting user and the API request that carried the action
    when they are known, so the cluster's event log records who stopped or
    terminated a cluster -- the attribution the managed-job event log keeps
    for a cancellation. Falls back to the plain text when there is no request
    context to name (an in-process caller).
    """
    actor = common_utils.get_current_request_actor()
    prefix = global_user_state.user_action_event_prefix(action)
    if actor is None:
        return f'{prefix}.'
    return f'{prefix} {actor}.'


def user_initiated_down(cluster_name: str,
                        purge: bool = False,
                        graceful: bool = False,
                        graceful_timeout: Optional[int] = None) -> None:
    down(cluster_name, purge, graceful, graceful_timeout, user_initiated=True)


@usage_lib.entrypoint
def down(cluster_name: str,
         purge: bool = False,
         graceful: bool = False,
         graceful_timeout: Optional[int] = None,
         user_initiated: bool = False) -> None:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Tears down a cluster.

    Tearing down a cluster will delete all associated resources (all billing
    stops), and any data on the attached disks will be lost.  Accelerators
    (e.g., TPUs) that are part of the cluster will be deleted too.

    Args:
        cluster_name: name of the cluster to down.
        purge: (Advanced) Forcefully remove the cluster from SkyPilot's cluster
            table, even if the actual cluster termination failed on the cloud.
            WARNING: This flag should only be set sparingly in certain manual
            troubleshooting scenarios; with it set, it is the user's
            responsibility to ensure there are no leaked instances and related
            resources.
        graceful: Cancel the user's task but block until MOUNT_CACHED data is
            fully uploaded. This helps with preserving user data integrity.
        graceful_timeout: If not None, sets a timeout for the graceful option
            above (in seconds).

    Raises:
        sky.exceptions.ClusterDoesNotExist: the specified cluster does not
          exist.
        RuntimeError: failed to tear down the cluster.
        sky.exceptions.NotSupportedError: the specified cluster is the managed
          jobs controller.
    """
    handle = global_user_state.get_handle_from_cluster_name(cluster_name)
    if handle is None:
        raise exceptions.ClusterDoesNotExist(
            f'Cluster {cluster_name!r} does not exist.')

    if user_initiated:
        # Record the event before teardown, while the cluster row still exists
        # so its hash can be resolved (teardown deletes the row). There is no
        # TERMINATED cluster status, so new_status is None.
        global_user_state.add_cluster_event(
            cluster_name, None, _user_action_event_reason('terminated'),
            global_user_state.ClusterEventType.STATUS_CHANGE)

    backend = backend_utils.get_backend_from_handle(handle)

    if graceful:
        _graceful_job_cancel(handle,
                             backend,
                             cluster_name,
                             graceful_timeout,
                             terminate=True)

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    _maybe_run_down_hooks(handle, backend, cluster_name)
    backend.teardown(handle, terminate=True, purge=purge)


def _maybe_run_teardown_hooks(handle: 'backends.ResourceHandle',
                              backend: 'backends.Backend', cluster_name: str,
                              event: str) -> None:
    """Runs ``event`` lifecycle hooks on the head before teardown.

    Handles both ``down`` (``sky down``) and ``stop`` (``sky stop``)
    user-initiated teardowns. Best-effort: if the head is unreachable
    or running the hooks fails, we log a warning and proceed with
    teardown so users can never be stuck. Per-node exactly-once
    semantics are enforced on the head via the CAS in
    ``hook_executor.try_claim_teardown``.
    """
    # Only the VM/Ray backend is supported; other backends simply skip.
    if not isinstance(backend, cloud_vm_ray_backend.CloudVmRayBackend):
        return
    # Skip the head SSH entirely when the cluster has NO hooks declared.
    # The codegen exists to (a) run user-declared hooks and (b) claim
    # the per-event teardown slot so a later SIGTERM cannot fire a
    # competing preemption hook on what was an intentional teardown.
    # With no hooks at all, both are no-ops — there's nothing to run
    # and no preemption hook can race. SSH-ing the head anyway is pure
    # overhead and surfaces a misleading ``Failed to run <event> hook
    # on '<cluster>': . Proceeding with teardown.`` warning whenever
    # the head IP is transiently unreachable (already partway shut
    # down, stale cached handle, etc.) — for a user who never declared
    # a hook in their YAML.
    declared_hooks = getattr(getattr(handle, 'launched_resources', None),
                             'hooks', None)
    if not declared_hooks:
        return
    # Claim the event slot unconditionally — even if no hook declares
    # this event. For 'down', the claim blocks the SIGTERM handler
    # (kubelet's SIGTERM at K8s pod delete) from later claiming
    # 'preemption' and firing the preemption hook on what was
    # intentionally `sky down`. For 'stop', it blocks a racing
    # idle-timer fire on the head. `hook_executor.run(event, hooks)`
    # is a no-op when no matching hooks exist.
    codegen = ('from sky.skylet import autostop_lib, hook_executor\n'
               'hooks = autostop_lib.get_hooks() or []\n'
               f'if hook_executor.try_claim_teardown({event!r}):\n'
               f'    hook_executor.run({event!r}, hooks)\n')
    # Use SKY_PYTHON_CMD so the codegen sees the sky/ installation on the
    # remote — plain `python3` may point at a minimal system interpreter.
    cmd = f'{constants.SKY_PYTHON_CMD} -c {shlex.quote(codegen)}'
    try:
        with rich_utils.safe_status(
                ux_utils.spinner_message(
                    f'Running {event} hook on {cluster_name!r}')):
            backend.run_on_head(
                handle,
                cmd,
                stream_logs=False,
                require_outputs=False,
            )
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to run {event} hook on {cluster_name!r}: {e}. '
                       'Proceeding with teardown.')


def _maybe_run_down_hooks(handle: 'backends.ResourceHandle',
                          backend: 'backends.Backend',
                          cluster_name: str) -> None:
    """Runs ``down`` lifecycle hooks on the head before teardown."""
    _maybe_run_teardown_hooks(handle, backend, cluster_name, event='down')


def _maybe_run_stop_hooks(handle: 'backends.ResourceHandle',
                          backend: 'backends.Backend',
                          cluster_name: str) -> None:
    """Runs ``stop`` lifecycle hooks on the head before stop.

    Fires on user-initiated ``sky stop``. The idle-timer-driven stop
    path (``events.StopEvent``) fires the ``stop`` event independently
    on the head with no client involvement, so this codegen only runs
    for the user-command path.
    """
    _maybe_run_teardown_hooks(handle, backend, cluster_name, event='stop')


@usage_lib.entrypoint
def stop(cluster_name: str,
         purge: bool = False,
         graceful: bool = False,
         graceful_timeout: Optional[int] = None) -> None:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Stops a cluster.

    Data on attached disks is not lost when a cluster is stopped.  Billing for
    the instances will stop, while the disks will still be charged.  Those
    disks will be reattached when restarting the cluster.

    Currently, spot instance clusters cannot be stopped (except for GCP, which
    does allow disk contents to be preserved when stopping spot VMs).

    Args:
        cluster_name: name of the cluster to stop.
        purge: (Advanced) Forcefully mark the cluster as stopped in SkyPilot's
            cluster table, even if the actual cluster stop operation failed on
            the cloud. WARNING: This flag should only be set sparingly in
            certain manual troubleshooting scenarios; with it set, it is the
            user's responsibility to ensure there are no leaked instances and
            related resources.
        graceful: Cancel the user's task but block until MOUNT_CACHED data is
            fully uploaded. This helps with preserving user data integrity.
        graceful_timeout: If not None, sets a timeout for the graceful option
            above (in seconds).

    Raises:
        sky.exceptions.ClusterDoesNotExist: the specified cluster does not
          exist.
        RuntimeError: failed to stop the cluster.
        sky.exceptions.NotSupportedError: if the specified cluster is a spot
          cluster, or a TPU VM Pod cluster, or the managed jobs controller.
    """
    if controller_utils.Controllers.from_name(cluster_name) is not None:
        raise exceptions.NotSupportedError(
            f'Stopping SkyPilot controller {cluster_name!r} '
            f'is not supported.')
    handle = global_user_state.get_handle_from_cluster_name(cluster_name)
    if handle is None:
        raise exceptions.ClusterDoesNotExist(
            f'Cluster {cluster_name!r} does not exist.')

    backend = backend_utils.get_backend_from_handle(handle)

    if isinstance(backend, backends.CloudVmRayBackend):
        assert isinstance(handle, backends.CloudVmRayResourceHandle), handle
        # Check cloud supports stopping instances
        cloud = handle.launched_resources.cloud
        assert cloud is not None, handle
        try:
            cloud.check_features_are_supported(
                handle.launched_resources,
                {clouds.CloudImplementationFeatures.STOP})
        except exceptions.NotSupportedError as e:
            raise exceptions.NotSupportedError(
                f'{colorama.Fore.YELLOW}Stopping cluster '
                f'{cluster_name!r}... skipped.{colorama.Style.RESET_ALL}\n'
                f'  {_stop_not_supported_message(handle.launched_resources)}.\n'
                '  To terminate the cluster instead, run: '
                f'{colorama.Style.BRIGHT}sky down {cluster_name}') from e

    # After the check: a stop the cloud does not support never started.
    global_user_state.add_cluster_event(
        cluster_name, status_lib.ClusterStatus.STOPPED,
        _user_action_event_reason('stopped'),
        global_user_state.ClusterEventType.STATUS_CHANGE)

    if graceful:
        _graceful_job_cancel(handle,
                             backend,
                             cluster_name,
                             graceful_timeout,
                             terminate=False)

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    _maybe_run_stop_hooks(handle, backend, cluster_name)
    backend.teardown(handle, terminate=False, purge=purge)


@usage_lib.entrypoint
def autostop(
    cluster_name: str,
    idle_minutes: int,
    wait_for: Optional[
        autostop_lib.AutostopWaitFor] = autostop_lib.DEFAULT_AUTOSTOP_WAIT_FOR,
    down: bool = False,  # pylint: disable=redefined-outer-name
    hook: Optional[str] = None,
    hook_timeout: Optional[int] = None,
) -> None:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Schedules an autostop/autodown for a cluster.

    Autostop/autodown will automatically stop or teardown a cluster when it
    becomes idle for a specified duration.  Idleness means there are no
    in-progress (pending/running) jobs in a cluster's job queue.

    Idleness time of a cluster is reset to zero, whenever:

    - A job is submitted (``sky.launch()`` or ``sky.exec()``).

    - The cluster has restarted.

    - An autostop is set when there is no active setting. (Namely, either
      there's never any autostop setting set, or the previous autostop setting
      was canceled.) This is useful for restarting the autostop timer.

    Example: say a cluster without any autostop set has been idle for 1 hour,
    then an autostop of 30 minutes is set. The cluster will not be immediately
    autostopped. Instead, the idleness timer only starts counting after the
    autostop setting was set.

    When multiple autostop settings are specified for the same cluster, the
    last setting takes precedence.

    Args:
        cluster_name: name of the cluster.
        idle_minutes: the number of minutes of idleness (no pending/running
          jobs) after which the cluster will be stopped automatically. Setting
          to a negative number cancels any autostop/autodown setting.
        down: if true, use autodown (tear down the cluster; non-restartable),
          rather than autostop (restartable).
        hook: optional script to execute on the remote cluster before autostop.
          The script runs before the cluster is stopped or torn down. If the
          hook fails, autostop will still proceed but a warning will be logged.
        hook_timeout: timeout in seconds for hook execution. If None, uses
          DEFAULT_HOOK_TIMEOUT_SECONDS (3600 = 1 hour). The hook will
          be terminated if it exceeds this timeout.

    Raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend or the cluster is TPU VM Pod.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
    """
    is_cancel = idle_minutes < 0
    verb = 'Cancelling' if is_cancel else 'Scheduling'
    option_str = 'down' if down else 'stop'
    if is_cancel:
        option_str = '{stop,down}'
    operation = f'{verb} auto{option_str}'
    if controller_utils.Controllers.from_name(cluster_name) is not None:
        raise exceptions.NotSupportedError(
            f'{operation} SkyPilot controller {cluster_name!r} '
            f'is not supported.')
    handle = backend_utils.check_cluster_available(
        cluster_name,
        operation=operation,
    )
    backend = backend_utils.get_backend_from_handle(handle)

    resources = handle.launched_resources.assert_launchable()
    # Check cloud supports stopping spot instances
    cloud = resources.cloud

    if not isinstance(backend, backends.CloudVmRayBackend):
        raise exceptions.NotSupportedError(
            f'{operation} cluster {cluster_name!r} with backend '
            f'{backend.__class__.__name__!r} is not supported.')

    # Check if autostop/autodown is required and supported
    if not is_cancel:
        try:
            if down:
                cloud.check_features_are_supported(
                    resources, {clouds.CloudImplementationFeatures.AUTODOWN})
            else:
                cloud.check_features_are_supported(
                    resources, {clouds.CloudImplementationFeatures.STOP})
                cloud.check_features_are_supported(
                    resources, {clouds.CloudImplementationFeatures.AUTOSTOP})
        except exceptions.NotSupportedError as e:
            raise exceptions.NotSupportedError(
                f'{colorama.Fore.YELLOW}{operation} on cluster '
                f'{cluster_name!r}...skipped.{colorama.Style.RESET_ALL}\n'
                f'  {e}') from e

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    hooks_list = (handle.launched_resources.hooks
                  if handle.launched_resources is not None else None)
    backend.set_autostop(handle,
                         idle_minutes,
                         wait_for,
                         down,
                         hook=hook,
                         hook_timeout=hook_timeout,
                         hooks=hooks_list)


# ==================
# = Job Management =
# ==================


def _annotate_job_links(jobs: List[Dict[str, Any]]) -> None:
    """Compute each job's external links from its harvested-URL metadata.

    Matching against the configured dashboard.external_links patterns happens
    here, server-side, in one place. URLs are harvested into job metadata by the
    cluster's skylet, so a link is surfaced even if no one streamed the logs.
    """
    patterns = log_links.get_patterns()
    for job in jobs:
        meta = job.get('metadata') or {}
        urls = meta.get(log_links.EXTRACTED_URLS_METADATA_KEY)
        job['links'] = (log_links.match_links(urls, patterns)
                        if patterns and isinstance(urls, list) else {})


def _get_job_queue(handle: backends.CloudVmRayResourceHandle,
                   backend: backends.CloudVmRayBackend,
                   user_hash: Optional[str],
                   all_jobs: bool) -> List[Dict[str, Any]]:
    """Get the job queue from the cluster via gRPC or SSH fallback."""
    if handle.is_grpc_enabled_with_flag:
        try:
            request = jobsv1_pb2.GetJobQueueRequest(user_hash=user_hash,
                                                    all_jobs=all_jobs)
            response = backend_utils.invoke_skylet_with_retries(
                lambda: cloud_vm_ray_backend.SkyletClient(
                    handle.get_grpc_channel()).get_job_queue(request))
            jobs = []
            for job_info in response.jobs:
                job_dict = {
                    'job_id': job_info.job_id,
                    'job_name': job_info.job_name,
                    'submitted_at': job_info.submitted_at,
                    'status': job_lib.JobStatus.from_protobuf(job_info.status),
                    'run_timestamp': job_info.run_timestamp,
                    'start_at': job_info.start_at
                                if job_info.HasField('start_at') else None,
                    'end_at': job_info.end_at
                              if job_info.HasField('end_at') else None,
                    'resources': job_info.resources,
                    'log_path': job_info.log_path,
                    'user_hash': job_info.username,
                    'metadata': (json.loads(job_info.metadata)
                                 if job_info.metadata else {}),
                }
                # Copied from job_lib.load_job_queue.
                user = global_user_state.get_user(job_dict['user_hash'])
                job_dict['username'] = user.name if user is not None else None
                jobs.append(job_dict)
            _annotate_job_links(jobs)
            return jobs
        except exceptions.SKYLET_GRPC_FALLBACK_ERRORS as e:
            logger.debug(f'gRPC failed, falling back to SSH: {e}')

    code = job_lib.JobLibCodeGen.get_job_queue(user_hash, all_jobs)
    returncode, jobs_payload, stderr = backend.run_on_head(handle,
                                                           code,
                                                           require_outputs=True,
                                                           separate_stderr=True)
    subprocess_utils.handle_returncode(
        returncode,
        command=code,
        error_msg=f'Failed to get job queue on cluster '
        f'{handle.cluster_name}.',
        stderr=f'{jobs_payload + stderr}',
        stream_logs=True)
    jobs = job_lib.load_job_queue(jobs_payload)
    _annotate_job_links(jobs)
    return jobs


@usage_lib.entrypoint
def queue(cluster_name: str,
          skip_finished: bool = False,
          all_users: bool = False) -> List[responses.ClusterJobRecord]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Gets the job queue of a cluster.

    Please refer to the sky.cli.queue for the document.

    Returns:
        List[dict]:
        [
            {
                'job_id': (int) job id,
                'job_name': (str) job name,
                'username': (str) username,
                'user_hash': (str) user hash,
                'submitted_at': (int) timestamp of submitted,
                'start_at': (int) timestamp of started,
                'end_at': (int) timestamp of ended,
                'resources': (str) resources,
                'status': (job_lib.JobStatus) job status,
                'log_path': (str) log path,
            }
        ]
    raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
        exceptions.CommandError: if failed to get the job queue with ssh.
    """
    all_jobs = not skip_finished
    if all_users:
        user_hash = None
    else:
        user_hash = common_utils.get_current_user().id

    handle = backend_utils.check_cluster_available(
        cluster_name,
        operation='getting the job queue',
    )
    backend = backend_utils.get_backend_from_handle(handle)

    jobs = _get_job_queue(handle, backend, user_hash, all_jobs)
    return [responses.ClusterJobRecord.model_validate(job) for job in jobs]


@usage_lib.entrypoint
def cluster_job_spec(cluster_name: str,
                     job_id: int) -> Optional[Dict[str, Any]]:
    """Gets the task YAML and entrypoint a cluster job was submitted with.

    Read from the API server's database, so it does not need the cluster to
    be UP.

    Args:
        cluster_name: name of the cluster.
        job_id: id of the job on the cluster.

    Returns:
        A dict with 'task_yaml' (str) and 'entrypoint' (str), or None if the
        cluster does not exist or the job's spec was not recorded (e.g. it was
        submitted by an older API server version, or to a cluster launched by
        a jobs or serve controller).
    """
    cluster_hash = global_user_state.get_cluster_hash(cluster_name)
    if cluster_hash is None:
        return None
    return global_user_state.get_cluster_job_spec(cluster_hash, job_id)


@usage_lib.entrypoint
# pylint: disable=redefined-builtin
def cancel(
    cluster_name: str,
    all: bool = False,
    all_users: bool = False,
    job_ids: Optional[List[int]] = None,
    # pylint: disable=invalid-name
    # Internal only:
    _try_cancel_if_cluster_is_init: bool = False,
) -> None:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Cancels jobs on a cluster.

    Please refer to the sky.cli.cancel for the document.

    When none of `job_ids`, `all` and `all_users` is set, cancel the latest
    running job.

    Additional arguments:
        try_cancel_if_cluster_is_init: (bool) whether to try cancelling the job
            even if the cluster is not UP, but the head node is still alive.
            This is used by the jobs controller to cancel the job when the
            worker node is preempted in the spot cluster.

    Raises:
        ValueError: if arguments are invalid.
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the specified cluster is a
          controller that does not support this operation.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
    """
    controller_utils.check_cluster_name_not_controller(
        cluster_name, operation_str='Cancelling jobs')

    if all and job_ids is not None:
        raise exceptions.NotSupportedError(
            'Cannot specify both --all and job IDs.')

    # Check the status of the cluster.
    handle = None
    try:
        handle = backend_utils.check_cluster_available(
            cluster_name,
            operation='cancelling jobs',
        )
    except exceptions.ClusterNotUpError as e:
        if not _try_cancel_if_cluster_is_init:
            raise
        assert (e.handle is None or
                isinstance(e.handle, backends.CloudVmRayResourceHandle)), e
        if (e.handle is None or e.handle.head_ip is None):
            raise
        handle = e.handle
        # Even if the cluster is not UP, we can still try to cancel the job if
        # the head node is still alive. This is useful when a spot cluster's
        # worker node is preempted, but we can still cancel the job on the head
        # node.

    assert handle is not None, (
        f'handle for cluster {cluster_name!r} should not be None')

    backend = backend_utils.get_backend_from_handle(handle)
    user_hash: Optional[str] = common_utils.get_current_user().id

    if all_users:
        user_hash = None
        sky_logging.print(
            f'{colorama.Fore.YELLOW}'
            f'Cancelling all users\' jobs on cluster {cluster_name!r}...'
            f'{colorama.Style.RESET_ALL}')
    elif all:
        sky_logging.print(
            f'{colorama.Fore.YELLOW}'
            f'Cancelling all your jobs on cluster {cluster_name!r}...'
            f'{colorama.Style.RESET_ALL}')
    elif job_ids is not None:
        jobs_str = ', '.join(map(str, job_ids))
        sky_logging.print(
            f'{colorama.Fore.YELLOW}'
            f'Cancelling jobs ({jobs_str}) on cluster {cluster_name!r}...'
            f'{colorama.Style.RESET_ALL}')
    else:
        sky_logging.print(
            f'{colorama.Fore.YELLOW}'
            f'Cancelling latest running job on cluster {cluster_name!r}...'
            f'{colorama.Style.RESET_ALL}')

    backend.cancel_jobs(handle,
                        job_ids,
                        cancel_all=all or all_users,
                        user_hash=user_hash)


@usage_lib.entrypoint
def tail_logs(cluster_name: str,
              job_id: Optional[int],
              follow: bool = True,
              tail: int = 0) -> int:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Tails the logs of a job.

    Please refer to the sky.cli.tail_logs for the document.

    Raises:
        ValueError: if arguments are invalid or the cluster is not supported.
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.

    Returns:
        Return code based on success or failure of the job. 0 if success,
          100 if the job failed. Note: This is not the return code of the job
          script.

    """
    # Check the status of the cluster.
    try:
        handle = backend_utils.check_cluster_available(
            cluster_name,
            operation='tailing logs',
        )
    except (exceptions.ClusterNotUpError, exceptions.ClusterDoesNotExist):
        # The cluster is gone; if a log reader is registered, stream the logs
        # back from the external store instead.
        from sky import logs  # pylint: disable=import-outside-toplevel
        reader = logs.get_log_reader()
        if reader is not None:
            returncode = reader.read_cluster_job_logs(cluster_name,
                                                      job_id,
                                                      follow=follow,
                                                      tail=tail)
            if returncode is not None:
                return returncode
        raise
    backend = backend_utils.get_backend_from_handle(handle)

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    # Although tail_logs returns an int when require_outputs=False (default),
    # we need to check returnval as an int to avoid type checking errors.
    returnval = backend.tail_logs(handle, job_id, follow=follow, tail=tail)
    assert isinstance(returnval,
                      int), (f'returnval must be an int, but got {returnval}')
    return returnval


@usage_lib.entrypoint
def tail_hook_logs(cluster_name: str,
                   event: Optional[str] = None,
                   follow: bool = True,
                   tail: int = 0) -> int:
    """Tails per-event lifecycle-hook logs of a cluster.

    Args:
        cluster_name: name of the cluster.
        event: one of 'stop', 'preemption', 'down'. When ``None``,
            auto-selects whichever hook log exists on the cluster.
        follow: whether to follow the logs.
        tail: number of lines to display from the end of the log file.

    Raises:
        ValueError: if arguments are invalid or the cluster is not supported.
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.

    Returns:
        Return code 0 on success, non-zero on failure.
    """
    if event is not None and event not in constants.HOOK_EVENTS:
        raise ValueError(f'Invalid hook event {event!r}. Must be one of '
                         f'{list(constants.HOOK_EVENTS)}.')
    handle = backend_utils.check_cluster_available(
        cluster_name,
        operation='tailing hook logs',
    )
    backend = backend_utils.get_backend_from_handle(handle)

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    returnval = backend.tail_hook_logs(handle,
                                       event=event,
                                       follow=follow,
                                       tail=tail)
    return returnval


@usage_lib.entrypoint
def download_logs(
        cluster_name: str,
        job_ids: Optional[List[str]],
        local_dir: str = constants.SKY_LOGS_DIRECTORY) -> Dict[str, str]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Downloads the logs of jobs.

    Args:
        cluster_name: (str) name of the cluster.
        job_ids: (List[str]) job ids.
    Returns:
        Dict[str, str]: a mapping of job_id to local log path.
    Raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
    """
    # Check the status of the cluster.
    handle = backend_utils.check_cluster_available(
        cluster_name,
        operation='downloading logs',
    )
    backend = backend_utils.get_backend_from_handle(handle)
    assert isinstance(backend, backends.CloudVmRayBackend), backend

    if job_ids is not None and not job_ids:
        return {}

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    sky_logging.print(f'{colorama.Fore.YELLOW}'
                      'Syncing down logs to local...'
                      f'{colorama.Style.RESET_ALL}')
    local_log_dirs = backend.sync_down_logs(handle, job_ids, local_dir)
    return local_log_dirs


@usage_lib.entrypoint
def job_status(cluster_name: str,
               job_ids: Optional[List[int]],
               stream_logs: bool = False
              ) -> Dict[Optional[int], Optional[job_lib.JobStatus]]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Get the status of jobs.

    Args:
        cluster_name: (str) name of the cluster.
        job_ids: (List[str]) job ids. If None, get the status of the last job.
    Returns:
        Dict[Optional[str], Optional[job_lib.JobStatus]]: A mapping of job_id to
        job statuses. The status will be None if the job does not exist.
        If job_ids is None and there is no job on the cluster, it will return
        {None: None}.
    Raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
    """
    # Check the status of the cluster.
    handle = backend_utils.check_cluster_available(
        cluster_name,
        operation='getting job status',
    )
    backend = backend_utils.get_backend_from_handle(handle)
    if not isinstance(backend, backends.CloudVmRayBackend):
        raise exceptions.NotSupportedError(
            f'Getting job status is not supported for cluster {cluster_name!r} '
            f'of type {backend.__class__.__name__!r}.')
    assert isinstance(handle, backends.CloudVmRayResourceHandle), handle

    if job_ids is not None and not job_ids:
        return {}

    sky_logging.print(f'{colorama.Fore.YELLOW}'
                      'Getting job status...'
                      f'{colorama.Style.RESET_ALL}')

    usage_lib.record_cluster_name_for_current_operation(cluster_name)
    statuses = backend.get_job_status(handle, job_ids, stream_logs=stream_logs)
    return statuses


# ======================
# = Storage Management =
# ======================
@usage_lib.entrypoint
def storage_ls(
        limit: Optional[int] = None,
        after_name: Optional[str] = None) -> List[responses.StorageRecord]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Gets the storages.

    Only storage in workspaces the calling user can read is returned, the
    same as for clusters, managed jobs and volumes.

    Args:
        limit: Return at most this many storages, by name.
        after_name: Return only storages named after this.

    Returns:
        List[responses.StorageRecord]: A list of storage records.
    """
    common_utils.check_page(limit, after_name is not None)
    # Visibility, not usability: a read-only workspace's storage is listed.
    # None (an admin) lists everything, storage in a workspace since removed
    # from the config included.
    storages = global_user_state.get_storage(
        workspaces_filter=workspaces_core.get_readable_workspace_names(),
        limit=limit,
        after_name=after_name)
    users = global_user_state.get_users({
        storage['user_hash']
        for storage in storages
        if storage['user_hash'] is not None
    })
    storage_records = []
    for storage in storages:
        user = users.get(storage['user_hash'])
        storage_records.append(
            responses.StorageRecord(
                name=storage['name'],
                launched_at=storage['launched_at'],
                store=list(storage.pop('handle').sky_stores.keys()),
                last_use=storage['last_use'],
                status=storage['status'],
                user_hash=storage['user_hash'],
                user_name=user.name if user is not None else None,
                workspace=storage['workspace'],
                workspace_name=skypilot_config.get_workspace_name(
                    storage['workspace']),
            ))
    return storage_records


@usage_lib.entrypoint
def storage_delete(name: str) -> None:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Deletes a storage.

    The workspace is the authorization boundary, as for clusters: storage in
    a workspace the caller cannot read is reported as missing, and storage
    in one the caller can only read cannot be deleted.

    Raises:
        ValueError: If the storage does not exist.
        exceptions.PermissionDeniedError: If the caller cannot write to the
            storage's workspace.
    """
    record = global_user_state.get_storage_by_name(name)
    readable_workspaces = workspaces_core.get_readable_workspace_names()
    if record is None or (readable_workspaces is not None and
                          record['workspace'] not in readable_workspaces):
        raise ValueError(f'Storage name {name!r} not found.')
    workspaces_core.check_workspace_permission(common_utils.get_current_user(),
                                               record['workspace'])
    storage_object = data.Storage.from_handle(record['handle'])
    storage_object.delete()


# ===================
# = Catalog Observe =
# ===================
@usage_lib.entrypoint
def enabled_clouds(workspace: Optional[str] = None,
                   expand: bool = False,
                   workspace_ref: Optional[str] = None) -> List[str]:
    if workspace is None:
        workspace = skypilot_config.get_active_workspace()
    else:
        # A read: this only reports which clouds/contexts the workspace has
        # enabled, so read access is the right level. Requiring write would
        # deny a workspace the caller can legitimately see (read-only
        # visibility for non-members).
        workspaces_core.check_workspace_permission(
            common_utils.get_current_user(),
            workspace,
            action=workspace_constants.WORKSPACE_ACTION_READ,
            workspace_ref=workspace_ref)
    cached_clouds = global_user_state.get_cached_enabled_clouds(
        sky_cloud.CloudCapability.COMPUTE, workspace=workspace)
    return _enabled_infras(workspace, cached_clouds, expand)


def _enabled_infras(workspace: str, cached_clouds: List['clouds.Cloud'],
                    expand: bool) -> List[str]:
    """Names `workspace`'s enabled clouds; no permission check.

    The caller must have checked that the user can read `workspace`.
    """
    if not expand:
        return [cloud.canonical_name() for cloud in cached_clouds]
    with skypilot_config.local_active_workspace_ctx(workspace):
        enabled_ssh_infras = []
        enabled_k8s_infras = []
        enabled_slurm_infras = []
        enabled_cloud_infras = []
        for cloud in cached_clouds:
            cloud_infra = cloud.expand_infras()
            if isinstance(cloud, clouds.SSH):
                enabled_ssh_infras.extend(cloud_infra)
            elif isinstance(cloud, clouds.Kubernetes):
                enabled_k8s_infras.extend(cloud_infra)
            elif isinstance(cloud, clouds.Slurm):
                enabled_slurm_infras.extend(cloud_infra)
            else:
                enabled_cloud_infras.extend(cloud_infra)
        # We do not sort slurm infras alphabetically because the
        # default partition should appear first.
        # Ordering of slurm infras is enforced in Slurm implementation.
        all_infras = sorted(enabled_ssh_infras) + sorted(
            enabled_k8s_infras) + enabled_slurm_infras + sorted(
                enabled_cloud_infras)
        return all_infras


@usage_lib.entrypoint
def enabled_clouds_for_request(workspace: Optional[str] = None,
                               expand: bool = False) -> List[str]:
    """`GET /enabled_clouds`: `workspace` is an id or a name."""
    if workspace is None:
        return enabled_clouds(expand=expand)
    return enabled_clouds(
        workspace=skypilot_config.resolve_workspace_ref(workspace),
        expand=expand,
        workspace_ref=workspace)


@usage_lib.entrypoint
def enabled_clouds_batch(workspaces: Optional[List[str]] = None,
                         expand: bool = False) -> Dict[str, List[str]]:
    """Returns enabled clouds for multiple workspaces in a single call.

    Args:
        workspaces: List of workspace names to query. None queries every
            workspace visible to the caller.
        expand: Whether to expand Kubernetes and SSH to list of resource pools.

    Returns:
        A dict mapping each workspace name to its list of enabled clouds/infras.
        Workspaces the caller is not authorized to access are silently omitted.
    """
    accessible = set(
        workspaces_core.workspaces_for_user(
            common_utils.get_current_user().id).keys())
    if workspaces is None:
        allowed = list(accessible)
    else:
        allowed = [ws for ws in workspaces if ws in accessible]
    # `accessible` covers the READ check `enabled_clouds` runs per workspace
    # (it may be narrower: it does not follow casbin role links). Repeating
    # that check, and its per-call config copies, made the batch O(N^2).
    cached = global_user_state.get_cached_enabled_clouds_batch(
        sky_cloud.CloudCapability.COMPUTE, allowed)
    if not expand:
        return {ws: _enabled_infras(ws, cached[ws], False) for ws in allowed}
    # Pool threads must see the request's config, not the server's.
    with context_utils.ContextPropagatingThreadPool() as executor:
        futures = {
            ws: executor.submit(_enabled_infras, ws, cached[ws], True)
            for ws in allowed
        }
        return {ws: future.result() for ws, future in futures.items()}


@usage_lib.entrypoint
def realtime_kubernetes_gpu_availability(
    context: Optional[str] = None,
    name_filter: Optional[str] = None,
    quantity_filter: Optional[int] = None,
    is_ssh: Optional[bool] = None
) -> List[Tuple[str, List[models.RealtimeGpuAvailability]]]:
    """Gets the real-time Kubernetes GPU availability.

    Returns:
        A list of tuples, where each tuple contains:
        - context (str): The Kubernetes context.
        - availability_list (List[models.RealtimeGpuAvailability]): A list
            of RealtimeGpuAvailability objects for that context.
        Contexts without matching GPUs are left out, so the list is empty
        when no queried context has one.

    Raises:
        ValueError: If every queried context is known to be unreachable.
    """
    if context is None:
        # Include contexts from both Kubernetes and SSH clouds
        kubernetes_contexts = clouds.Kubernetes.existing_allowed_contexts()
        ssh_contexts = clouds.SSH.existing_allowed_contexts()
        if is_ssh is None:
            context_list = kubernetes_contexts + ssh_contexts
        elif is_ssh:
            context_list = ssh_contexts
        else:
            context_list = kubernetes_contexts
    else:
        if not is_ssh:
            # The context may be given by its display name. For a caller
            # the API server scopes, it is a context name already (see
            # server._resolve_context_display_name) and is returned as is.
            context = clouds.Kubernetes.resolve_context(context)
        context_list = [context]
    unreachable: Dict[Optional[str], str] = {}
    for ctx in context_list:
        reason = kubernetes_utils.known_unreachable_reason(ctx)
        if reason is not None:
            unreachable[ctx] = reason
    context_list = [ctx for ctx in context_list if ctx not in unreachable]
    if unreachable:
        skipped = ', '.join(
            f'{ctx!r} ({reason})' for ctx, reason in unreachable.items())
        logger.debug(f'Skipping unreachable Kubernetes contexts: {skipped}')
    if not context_list and unreachable:
        raise ValueError(' '.join(
            f'Kubernetes context {ctx!r} is unreachable: {reason}.'
            for ctx, reason in unreachable.items()))

    def _realtime_kubernetes_gpu_availability_single(
        context: Optional[str] = None,
        name_filter: Optional[str] = None,
        quantity_filter: Optional[int] = None
    ) -> List[models.RealtimeGpuAvailability]:
        counts, capacity, available = catalog.list_accelerator_realtime(
            gpus_only=True,
            clouds='ssh' if is_ssh else 'kubernetes',
            name_filter=name_filter,
            region_filter=context,
            quantity_filter=quantity_filter,
            case_sensitive=False)

        all_keys = set(counts.keys()) | set(capacity.keys()) | set(
            available.keys())
        counts = {key: counts.get(key, []) for key in all_keys}
        capacity = {key: capacity.get(key, 0) for key in all_keys}
        available = {key: available.get(key, 0) for key in all_keys}

        # A context the catalog skipped, e.g., for invalid credentials, has no
        # counts, and its nodes are not read.
        parts = (kubernetes_catalog.list_accelerator_parts(context)
                 if context is not None and counts else {})

        realtime_gpu_availability_list: List[
            models.RealtimeGpuAvailability] = []

        for gpu, _ in sorted(counts.items()):
            parent, fraction = parts.get(gpu, (None, None))
            realtime_gpu_availability_list.append(
                models.RealtimeGpuAvailability(
                    gpu,
                    counts.pop(gpu),
                    capacity[gpu],
                    available[gpu],
                    parent,
                    fraction,
                ))
        return realtime_gpu_availability_list

    availability_lists: List[Tuple[str,
                                   List[models.RealtimeGpuAvailability]]] = []
    parallel_queried = subprocess_utils.run_in_parallel(
        lambda ctx: _realtime_kubernetes_gpu_availability_single(
            context=ctx,
            name_filter=name_filter,
            quantity_filter=quantity_filter), context_list)

    cloud_identity = 'ssh' if is_ssh else 'kubernetes'
    for ctx, queried in zip(context_list, parallel_queried):
        if len(queried) == 0:
            # don't add gpu results for clusters that don't have any
            logger.debug(f'No gpus found in {cloud_identity} cluster {ctx}')
            continue
        availability_lists.append((ctx, queried))
    return availability_lists


def realtime_slurm_gpu_availability(
    slurm_cluster_name: Optional[str] = None,
    name_filter: Optional[str] = None,
    quantity_filter: Optional[int] = None,
    env_vars: Optional[Dict[str, str]] = None,
    **kwargs,
) -> List[Tuple[str, List[models.RealtimeGpuAvailability], Optional[str]]]:
    """Gets Slurm real-time GPU availability grouped by partition.

    This function calls the Slurm backend to fetch GPU info.

    Args:
        slurm_cluster_name: Optional Slurm cluster name to filter by.
        name_filter: Optional name filter for GPUs.
        quantity_filter: Optional quantity filter for GPUs.
        env_vars: Environment variables (may be needed for backend).
        kwargs: Additional keyword arguments.

    Returns:
        A list of tuples, where each tuple contains:
        - partition_name (str): The name of the Slurm partition.
        - availability_list (List[models.RealtimeGpuAvailability]): A list
            of RealtimeGpuAvailability objects for that partition.
        Example structure:
        [
            ('gpu_partition_1', [
                RealtimeGpuAvailability(gpu='V100', counts=[4, 8],
                                        capacity=16, available=10),
                RealtimeGpuAvailability(gpu='A100', counts=[8],
                                        capacity=8, available=0),
            ]),
            ('gpu_partition_2', [
                RealtimeGpuAvailability(gpu='V100', counts=[4],
                                        capacity=4, available=4),
            ])
        ]

    Raises:
        ValueError: If Slurm is not configured or no matching GPUs are found.
        exceptions.NotSupportedError: If Slurm is not enabled or configured.
    """
    del env_vars, kwargs  # Currently unused

    if slurm_cluster_name is None:
        slurm_cluster_names = clouds.Slurm.existing_allowed_clusters()
    else:
        slurm_cluster_names = [slurm_cluster_name]

    # Optional: Check if Slurm is enabled first
    # enabled = global_user_state.get_enabled_clouds(
    #     capability=sky_cloud.CloudCapability.COMPUTE)
    # if not clouds.Slurm() in enabled:
    #    raise exceptions.NotSupportedError(
    #       "Slurm is not enabled. Run 'sky check' to enable it.")

    def realtime_slurm_gpu_availability_single(
        slurm_cluster_name: str,
    ) -> Tuple[List[models.RealtimeGpuAvailability], Optional[str]]:
        try:
            # This function now returns aggregated data per GPU type:
            # Tuple[Dict[str, List[InstanceTypeInfo]], Dict[str, int],
            # Dict[str, int]]
            # (qtys_map, total_capacity, total_available)
            accelerator_counts, total_capacity, total_available = (
                catalog.list_accelerator_realtime(
                    gpus_only=True,  # Ensure we only query for GPUs
                    name_filter=name_filter,
                    # Pass None for region_filter here; filtering happens
                    # inside if needed, but we want all partitions returned
                    # for grouping.
                    region_filter=slurm_cluster_name,
                    quantity_filter=quantity_filter,
                    clouds='slurm',
                    case_sensitive=False,
                ))
        except ValueError as e:
            # No GPUs found matching the filters for this cluster
            logger.debug(f'No matching GPUs in Slurm cluster '
                         f'{slurm_cluster_name!r}: '
                         f'{common_utils.format_exception(e)}')
            return [], None
        except Exception as e:  # pylint: disable=broad-except
            logger.debug(
                f'Error querying Slurm cluster {slurm_cluster_name!r}: '
                f'{common_utils.format_exception(e, use_bracket=True)}')
            return [], (f'Could not query Slurm cluster for info: '
                        f'{common_utils.format_exception(e)}')

        # --- Format the output ---
        realtime_gpu_availability_list: List[
            models.RealtimeGpuAvailability] = []
        for gpu_type, _ in sorted(accelerator_counts.items()):
            realtime_gpu_availability_list.append(
                models.RealtimeGpuAvailability(
                    gpu_type,
                    accelerator_counts.pop(gpu_type),
                    total_capacity[gpu_type],
                    total_available[gpu_type],
                ))
        return realtime_gpu_availability_list, None

    parallel_queried = subprocess_utils.run_in_parallel(
        realtime_slurm_gpu_availability_single, slurm_cluster_names)
    availability_lists: List[Tuple[str, List[models.RealtimeGpuAvailability],
                                   Optional[str]]] = []
    for name, (queried, error) in zip(slurm_cluster_names, parallel_queried):
        if len(queried) == 0 and error is None:
            logger.debug(f'No gpus found in Slurm cluster {name}')
            continue
        availability_lists.append((name, queried, error))
    return availability_lists


# =================
# = Local Cluster =
# =================
@usage_lib.entrypoint
def local_up(gpus: bool,
             name: Optional[str] = None,
             port_start: Optional[int] = None,
             num_nodes: int = 1) -> None:
    """Creates a local cluster."""
    kubernetes_deploy_utils.deploy_local_cluster(name, port_start, gpus,
                                                 num_nodes)


def local_down(name: Optional[str] = None) -> None:
    """Tears down the Kubernetes cluster started by local_up."""
    kubernetes_deploy_utils.teardown_local_cluster(name)


def kubernetes_node_info(
        context: Optional[str] = None) -> models.KubernetesNodesInfo:
    """Gets the node info of a Kubernetes context.

    The context can be given by its name or by its display name. For a caller
    the API server scopes, it is a context name already (see
    server._resolve_context_display_name) and is returned as is.
    """
    if context is not None:
        context = clouds.Kubernetes.resolve_context(context)
    return kubernetes_utils.get_kubernetes_node_info(context)


def get_all_contexts() -> List[str]:
    """Get all available contexts from Kubernetes and SSH clouds.

    Returns:
        List[str]: A list of all available context names.
    """
    kube_contexts = clouds.Kubernetes.existing_allowed_contexts()
    ssh_contexts = clouds.SSH.get_ssh_node_pool_contexts()
    # Ensure ssh_contexts are prefixed appropriately if not already
    # For now, assuming get_ssh_node_pool_contexts already returns them
    # in the desired format (e.g., 'ssh-my-cluster')
    return sorted(list(set(kube_contexts + ssh_contexts)))


def get_every_workspace_contexts() -> List[str]:
    """``get_all_contexts`` plus contexts that only other workspaces allow.

    For server-side readers that run without a request workspace, such as the
    metrics federation. It names contexts the caller's workspaces may not
    allow: do not return it to a user as is.
    """
    workspaces = set(
        skypilot_config.get_nested(('workspaces',), default_value={}) or {})
    workspaces.add(constants.SKYPILOT_DEFAULT_WORKSPACE)
    return sorted(
        set(get_all_contexts()) |
        visibility.visible_for_workspaces(workspaces, 'kubernetes'))


def get_workspace_contexts() -> List[str]:
    """Kubernetes and SSH node pool contexts of the workspaces the user reads.

    Unlike ``get_all_contexts``, contexts that only other workspaces allow are
    left out, so this is safe to return to any user.
    """
    workspaces = list(
        workspaces_core.workspaces_for_user(common_utils.get_current_user().id))
    return sorted(
        visibility.visible_for_workspaces(workspaces, 'kubernetes') |
        visibility.visible_for_workspaces(workspaces, 'ssh'))


def create_debug_dump(request_ids: Optional[List[str]] = None,
                      cluster_names: Optional[List[str]] = None,
                      managed_job_ids: Optional[List[int]] = None,
                      recent_minutes: Optional[float] = None,
                      client_info: Optional[Dict[str, Any]] = None,
                      overall_deadline: Optional[float] = None) -> str:
    """Create a debug dump for troubleshooting.

    Args:
        request_ids: List of request IDs or prefixes to include in the dump.
        cluster_names: List of cluster names to include in the dump.
        managed_job_ids: List of managed job IDs to include in the dump.
        recent_minutes: If specified, include all resources active within
            this many minutes.
        client_info: Optional client-side info to include in the dump.
        overall_deadline: Optional absolute wall-clock (time.time()) instant to
            stop the whole collection by; when reached, collection stops early
            and a partial dump is returned. Passing an absolute deadline lets an
            out-of-process caller charge already-elapsed time (e.g. executor
            queue wait) against the budget rather than ignoring it. None means
            no deadline.

    Returns:
        Path to the created zip file on the server.

    Raises:
        ValueError: If no resources are specified.
    """
    if (not request_ids and not cluster_names and not managed_job_ids and
            recent_minutes is None):
        raise ValueError('At least one of request_ids, cluster_names, '
                         'managed_job_ids, or recent_minutes must be provided.')

    debug_dump_path = debug_utils.create_debug_dump(
        request_ids=request_ids,
        cluster_names=cluster_names,
        managed_job_ids=managed_job_ids,
        recent_minutes=recent_minutes,
        client_info=client_info,
        overall_deadline=overall_deadline)
    logger.info('Debug dump created')
    logger.debug(f'Debug dump path on API server: {debug_dump_path}')
    return str(debug_dump_path)
