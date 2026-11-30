"""SDK functions for managed jobs."""
import dataclasses
import json
import os
import pathlib
import threading
import typing
from typing import (Any, Dict, Iterator, List, Literal, Optional, Sequence, Set,
                    Tuple, Union)
import zlib

import click

from sky import exceptions
from sky import sky_logging
from sky.backends import backend_utils
from sky.client import common as client_common
from sky.client import sdk
from sky.jobs import constants as managed_job_constants
from sky.schemas.api import responses
from sky.serve.client import impl
from sky.server import common as server_common
from sky.server import constants as server_constants
from sky.server import rest
from sky.server import versions
from sky.server.requests import payloads
from sky.server.requests import request_names
from sky.skylet import constants
from sky.usage import usage_lib
from sky.utils import admin_policy_utils
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import context
from sky.utils import dag_utils
from sky.utils import rich_utils
from sky.utils import ux_utils

if typing.TYPE_CHECKING:
    import io

    import sky
    from sky import backends
    from sky.serve import serve_utils

logger = sky_logging.init_logger(__name__)


class _AutoJobGroup:
    """Sentinel for ``launch(job_group=...)``: attach to the surrounding job
    group when launched from inside one, otherwise launch a top-level job."""

    def __repr__(self) -> str:
        return 'AUTO_JOB_GROUP'


AUTO_JOB_GROUP = _AutoJobGroup()


@dataclasses.dataclass(frozen=True)
class _JobGroupAttachment:
    """Where a new managed job attaches, as resolved from ``job_group``.

    All ids None: launch a top-level job. ``auto`` is True when the values
    came from the in-job-group default (the env the controller set on this
    task) rather than from an explicit ``job_group`` argument. It only
    matters when the server is too old to record an attachment: an automatic
    one is dropped with a debug log, an explicit one is an error.
    """
    parent_job_id: Optional[int] = None
    parent_task_id: Optional[int] = None
    auto: bool = False

    @property
    def attaches(self) -> bool:
        return self.parent_job_id is not None


def _resolve_job_group(
    requested_job_group: Union[int, str, None, _AutoJobGroup]
) -> _JobGroupAttachment:
    """Turn the ``job_group`` argument into a ``_JobGroupAttachment``.

    Resolution failures (an id with no record, a name matching zero or
    several running jobs) raise here. Whether the server can accept the
    attachment is the caller's check.

    - ``AUTO_JOB_GROUP``: attach when running inside a job that is part of
      a tree, which the controller marks by setting ``SKYPILOT_ROOT_JOB_ID``
      on the task (a job group's tasks, and a dynamic member's tasks; never a
      plain top-level job, whose nested launches keep today's behavior). The
      parent is ``SKYPILOT_MANAGED_JOB_ID`` and the launching task index the
      ``-<task_id>`` suffix of ``SKYPILOT_TASK_ID``. The tree's root is the
      server's to work out from the parent's row.
    - ``None``: never attach.
    - ``int``: attach to that managed job (the server validates it).
    - ``str``: a managed job name, resolved to exactly one running job in the
      workspace (or a decimal job id).
    """
    if requested_job_group is None:
        return _JobGroupAttachment()
    if isinstance(requested_job_group, _AutoJobGroup):
        parent_str = os.environ.get(constants.MANAGED_JOB_ID_ENV_VAR, '')
        root_str = os.environ.get(constants.ROOT_JOB_ID_ENV_VAR, '')
        if not parent_str.isdigit() or not root_str.isdigit():
            # Not inside a managed job, or inside one that is not part of a
            # tree (no root marker): launch top-level.
            return _JobGroupAttachment(auto=True)
        parent_job_id = int(parent_str)
        parent_task_id: Optional[int] = None
        task_id_str = os.environ.get(constants.TASK_ID_ENV_VAR, '')
        # Format: <timestamp>_<name>_<job_id>-<task_id>; the task suffix is
        # only present for managed jobs (see common_utils.get_global_job_id).
        suffix = task_id_str.rsplit('-', 1)[-1] if '-' in task_id_str else ''
        if suffix.isdigit():
            parent_task_id = int(suffix)
        return _JobGroupAttachment(parent_job_id=parent_job_id,
                                   parent_task_id=parent_task_id,
                                   auto=True)
    if isinstance(requested_job_group, bool):
        raise ValueError('job_group must be a job id, a job name, None or '
                         'AUTO_JOB_GROUP.')
    if isinstance(requested_job_group, int) or requested_job_group.isdigit():
        # A job id (int, or a decimal string from the CLI). Nothing to look
        # up: the server validates the job and works out its tree.
        return _JobGroupAttachment(parent_job_id=int(requested_job_group))
    if isinstance(requested_job_group, str):
        # A job name. Ask the server for running jobs whose name contains it
        # (the only name filter the queue has), then require exactly one
        # exact match: names are not unique across a job's lifetime. Every
        # user's jobs count: the server's rule for attaching is the
        # workspace, not the user, and a teammate's group is a valid target.
        request_id = queue_v2(refresh=False,
                              skip_finished=True,
                              all_users=True,
                              name_match=requested_job_group,
                              fields=['job_id', 'job_name'],
                              include_counts=False)
        jobs, _, _, _ = sdk.get(request_id)
        matching: Set[int] = set()
        for record in jobs:
            if (record.job_name == requested_job_group and
                    record.job_id is not None):
                matching.add(record.job_id)
        if not matching:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'No running managed job named '
                                 f'{requested_job_group!r} to attach to. Pass '
                                 'the job id instead.')
        if len(matching) > 1:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'{len(matching)} running managed jobs are '
                                 f'named {requested_job_group!r} '
                                 f'({sorted(matching)}). Pass the job id '
                                 'instead.')
        (matched_job_id,) = matching
        return _JobGroupAttachment(parent_job_id=matched_job_id)
    raise ValueError(f'Unsupported job_group value: {requested_job_group!r}')


def _uses_wait_for_scheduling_timeout(dag: 'sky.Dag') -> bool:
    """Whether any task of the DAG sets job.wait_for_scheduling_timeout."""
    return any(
        task_.job.get('wait_for_scheduling_timeout') is not None
        for task_ in dag.tasks)


@context.contextual
@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def launch(
    task: Union['sky.Task', 'sky.Dag'],
    name: Optional[str] = None,
    pool: Optional[str] = None,
    num_jobs: Optional[int] = None,
    job_group: Union[int, str, None, _AutoJobGroup] = AUTO_JOB_GROUP,
    depends_on: Optional[List[int]] = None,
    idempotency_key: Optional[str] = None,
    # Internal only:
    # pylint: disable=invalid-name
    _need_confirmation: bool = False,
) -> server_common.RequestId[Tuple[Optional[List[int]],
                                   Optional['backends.ResourceHandle']]]:
    """Launches a managed job.

    Please refer to sky.cli.job_launch for documentation.

    Args:
        task: sky.Task, or sky.Dag (experimental; 1-task only) to launch as a
            managed job.
        name: Name of the managed job.
        job_group: Managed job to attach this job to as a dynamic member: it
            is shown under that job and cancelled with it. Defaults to the
            surrounding job group when called from inside one (and to no
            attachment otherwise). Pass ``None`` to launch a top-level job
            even from inside a job group, or a job id / unique running job
            name to attach explicitly.
        depends_on: Managed job IDs this job waits for. It starts once all of
            them succeed, and is cancelled if any of them ends otherwise. The
            launch fails if one of them has already ended without succeeding.
            Requires an API server that runs managed jobs in consolidation
            mode.
        idempotency_key: A UUID naming this launch. Launching again with the
            same key and arguments, e.g. after losing the response, returns
            the request the first launch created instead of launching another
            job. Pass ``job_group`` as a job id rather than a name, so a
            retry resolves it to the same job.
        _need_confirmation: (Internal only) Whether to show a confirmation
            prompt before launching the job.

    Returns:
        The request ID of the launch request.

    Request Returns:
        job_ids (Optional[List[int]]]): Job IDs for the managed jobs
        controller_handle (Optional[ResourceHandle]): ResourceHandle of the
          controller

    Request Raises:
        ValueError: cluster does not exist. Or, the entrypoint is not a valid
          chain dag.
        sky.exceptions.NotSupportedError: the feature is not supported.
    """
    remote_api_version = versions.get_remote_api_version()
    if (pool is not None and
        (remote_api_version is None or remote_api_version < 12)):
        raise click.UsageError('Pools are not supported in your API server. '
                               'Please upgrade to a newer API server to use '
                               'pools.')
    if depends_on and (remote_api_version is None or remote_api_version <
                       server_constants.MIN_JOBS_DEPENDS_ON_API_VERSION):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                'depends_on is not supported by your API server. Please '
                'upgrade the API server.')
    dag = dag_utils.convert_entrypoint_to_dag(task)
    if (_uses_wait_for_scheduling_timeout(dag) and
        (remote_api_version is None or remote_api_version <
         server_constants.MIN_JOBS_WAIT_FOR_SCHEDULING_TIMEOUT_API_VERSION)):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                'job.wait_for_scheduling_timeout is not supported by your API '
                'server. Please upgrade the API server.')
    headers = client_common.idempotency_headers(idempotency_key)

    if name is not None:
        dag.name = name

    attachment = _resolve_job_group(job_group)
    server_supports_attach = (
        remote_api_version is not None and
        remote_api_version >= server_constants.MIN_JOBS_PARENT_LINK_API_VERSION)
    if attachment.attaches and not server_supports_attach:
        # The server cannot record the attachment, so either way the job
        # launches top-level. If the user asked for the attachment, stop and
        # say so rather than hand them an unattached job. If it came from
        # the in-job-group default, they asked for nothing: a top-level job
        # is exactly what an older client would have launched.
        if not attachment.auto:
            raise click.UsageError(
                'Attaching a job to a job group is not supported by your API '
                'server. Please upgrade to a newer API server.')
        logger.debug(
            'Not attaching to job group %s: API server version too '
            'old (need >= %s, got %s).', attachment.parent_job_id,
            server_constants.MIN_JOBS_PARENT_LINK_API_VERSION,
            remote_api_version)
        attachment = _JobGroupAttachment(auto=True)

    with admin_policy_utils.apply_and_use_config_in_current_request(
            dag,
            request_name=request_names.AdminPolicyRequestName.JOBS_LAUNCH,
            at_client_side=True) as dag:
        sdk.validate(dag)
        if _need_confirmation:
            job_identity = ('a managed job'
                            if num_jobs is None else f'{num_jobs} managed jobs')
            if pool is None:
                optimize_request_id = sdk.optimize(dag)
                sdk.stream_and_get(optimize_request_id)
            else:
                pool_status_request_id = pool_status(pool)
                pool_statuses = sdk.get(pool_status_request_id)
                if not pool_statuses:
                    raise click.UsageError(f'Pool {pool!r} not found.')
                # Show the job's requested resources, not the pool worker
                # resources
                job_resources_str = backend_utils.get_task_resources_str(
                    dag.tasks[0], is_managed_job=True)
                click.secho(
                    f'Use resources from pool {pool!r}: {job_resources_str}.',
                    fg='green')
            prompt = f'Launching {job_identity} {dag.name!r}. Proceed?'
            if prompt is not None:
                click.confirm(prompt,
                              default=True,
                              abort=True,
                              show_default=True)

        # Inject the client's API server endpoint for tasks with
        # api_server_access. Done client-side because get_server_url()
        # returns the externally reachable endpoint here, whereas
        # the server sees 127.0.0.1.
        any_api_access = any(t.api_server_access for t in dag.tasks)
        if any_api_access:
            remote_api_version = versions.get_remote_api_version()
            if (remote_api_version is not None and remote_api_version <
                    server_constants.MIN_API_ACCESS_API_VERSION):
                logger.debug(
                    'Skipping api_server_access injection: API server '
                    'version too old (need >= %s, got %s).',
                    server_constants.MIN_API_ACCESS_API_VERSION,
                    remote_api_version)
            else:
                endpoint = server_common.get_server_url()
                if server_common.is_api_server_local(endpoint):
                    logger.debug(
                        'Skipping api_server_access injection: '
                        'API server appears to be local (%s).', endpoint)
                else:
                    for task_ in dag.tasks:
                        if task_.api_server_access:
                            task_.update_envs({
                                constants.SKY_API_SERVER_URL_ENV_VAR: endpoint,
                            })

        dag, file_mounts_blob_id = (
            client_common.upload_mounts_to_api_server(dag))
        dag_str = dag_utils.dump_dag_to_yaml_str(dag)
        body = payloads.JobsLaunchBody(
            task=dag_str,
            name=name,
            pool=pool,
            num_jobs=num_jobs,
            file_mounts_blob_id=file_mounts_blob_id,
            parent_job_id=attachment.parent_job_id,
            parent_task_id=attachment.parent_task_id,
            job_group_explicit=attachment.attaches and not attachment.auto,
            depends_on=depends_on or None,
        )
        response = server_common.make_authenticated_request(
            'POST',
            '/jobs/launch',
            json=json.loads(body.model_dump_json()),
            headers=headers,
            timeout=(5, None))
        return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(18)
@annotations.client_api
def queue_v2(
    refresh: bool,
    skip_finished: bool = False,
    all_users: bool = False,
    job_ids: Optional[List[int]] = None,
    limit: Optional[int] = None,
    fields: Optional[
        Sequence[str]] = managed_job_constants.DEFAULT_MANAGED_JOB_FIELDS,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    statuses: Optional[List[str]] = None,
    submitted_after: Optional[float] = None,
    submitted_before: Optional[float] = None,
    infra_match: Optional[str] = None,
    name_match: Optional[str] = None,
    include_tree: bool = False,
    include_counts: bool = True,
) -> server_common.RequestId[Tuple[List[responses.ManagedJobRecord],
                                   Optional[int], Optional[Dict[
                                       str, int]], Optional[int]]]:
    """Gets statuses of managed jobs.

    Please refer to sky.cli.job_queue for documentation.

    Args:
        refresh: Whether to restart the jobs controller if it is stopped.
        skip_finished: Whether to skip finished jobs.
        all_users: Whether to show all users' jobs.
        job_ids: IDs of the managed jobs to show.
        limit: Number of jobs to show.
        fields: Fields to get for the managed jobs. Defaults to a lightweight
            set of fields (see
            ``sky.jobs.constants.DEFAULT_MANAGED_JOB_FIELDS``) that excludes
            heavy fields such as the task YAML. Pass ``fields=None`` to fetch
            every field (larger payload).
        sort_by: Field to sort by (e.g., 'job_id', 'name', 'submitted_at').
        sort_order: Sort direction ('asc' or 'desc').
        statuses: Only return jobs whose status is in this list.
        submitted_after: Only show jobs submitted at or after this epoch time
            (seconds).
        submitted_before: Only show jobs submitted at or before this epoch
            time (seconds).
        infra_match: Only show jobs on this infra, as an ``--infra`` spec:
            ``cloud``, ``cloud/region`` or ``cloud/region/zone``, with ``*``
            for any component (e.g. ``k8s/my-context``, ``aws/us-east-1``).
        include_tree: With ``job_ids``, also return the rest of each job's
            tree: the jobs launched under it (a job group's dynamic tasks),
            at any depth. Ids from the same tree return that tree once.
            Requires an API server of version
            ``MIN_JOBS_INCLUDE_TREE_API_VERSION`` or newer.
        include_counts: Whether to also return the total, the status counts
            and the total before filters. Each reads every matching job on
            the server, so pass ``False`` when only the jobs are needed; they
            are then ``None``. An API server older than
            ``MIN_JOBS_QUEUE_INCLUDE_COUNTS_API_VERSION`` returns them
            anyway.

    Returns:
        The request ID of the queue request.

    Request Returns:
        job_records (List[responses.ManagedJobRecord]): A list of dicts, with each dict
          containing the information of a job.

          .. code-block:: python

            [
              {
                'job_id': (int) job id,
                'job_name': (str) job name,
                'resources': (str) resources of the job,
                'submitted_at': (float) timestamp of submission,
                'end_at': (float) timestamp of end,
                'job_duration': (float) duration in seconds,
                'recovery_count': (int) Number of retries,
                'status': (sky.jobs.ManagedJobStatus) of the job,
                'cluster_resources': (str) resources of the cluster,
                'region': (str) region of the cluster,
                'task_id': (int), set to 0 (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                'task_name': (str), same as job_name (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                'internal_external_ips': (List[Tuple[str, str]]) List of (internal_ip, external_ip) tuples for all nodes, # pylint: disable=line-too-long
                'internal_services': (Dict[str, str]) K8s DNS entries, which maps Pod name to internal service (only for K8s), # pylint: disable=line-too-long
              }
            ]
        total (Optional[int]): Total number of jobs after filter,
        status_counts (Optional[Dict[str, int]]): Status counts after filter,
        total_no_filter (Optional[int]): Total number of jobs before filter,
          each ``None`` when ``include_counts`` is ``False``.

    Request Raises:
        sky.exceptions.ClusterNotUpError: the jobs controller is not up or
          does not exist.
        RuntimeError: if failed to get the managed jobs with ssh.
    """
    # Filter out fields not supported by older servers.
    # Maps minimum API version -> fields introduced in that version.
    version_to_fields = {
        31: {'is_primary_in_job_group'},
        49: {'batch_total_batches', 'batch_completed_batches'},
        60: {'root_job_id', 'parent_job_id', 'parent_task_id'},
        server_constants.MIN_JOBS_DYNAMIC_TASK_INDEX_API_VERSION: {
            'dynamic_task_index'
        },
        server_constants.MIN_JOBS_DEPENDS_ON_API_VERSION: {'depends_on'},
    }
    if fields is not None:
        remote_api_version = versions.get_remote_api_version()
        for min_version, new_fields in version_to_fields.items():
            if remote_api_version is None or remote_api_version < min_version:
                fields = [f for f in fields if f not in new_fields]

    remote_api_version = versions.get_remote_api_version()
    if ((submitted_after is not None or submitted_before is not None) and
            remote_api_version is not None and remote_api_version <
            server_constants.MIN_JOBS_SUBMITTED_AT_FILTER_API_VERSION):
        logger.warning(
            'Filtering managed jobs by submission time is not supported in '
            'your API server; the server will ignore it and show all jobs. '
            'Please upgrade the API server to enable it.')
    if (infra_match is not None and remote_api_version is not None and
            remote_api_version <
            server_constants.MIN_JOBS_INFRA_FILTER_API_VERSION):
        # An error, not a warning like the window filter above: a server that
        # drops this field answers with jobs on other infra, which reads as a
        # filtered list and is not one.
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                'Filtering managed jobs by infra is not supported by your API '
                'server. Please upgrade the API server to enable it.')
    if (include_tree and remote_api_version is not None and remote_api_version <
            server_constants.MIN_JOBS_INCLUDE_TREE_API_VERSION):
        # Same reason: an old server ignores the field and returns only the
        # requested jobs' rows, and the caller cannot tell.
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                'Loading a managed job together with the jobs launched under '
                'it (include_tree) is not supported by your API server. '
                'Please upgrade the API server to enable it.')

    body = payloads.JobsQueueV2Body(
        refresh=refresh,
        skip_finished=skip_finished,
        all_users=all_users,
        job_ids=job_ids,
        include_tree=include_tree,
        limit=limit,
        fields=list(fields) if fields is not None else None,
        sort_by=sort_by,
        sort_order=sort_order,
        statuses=statuses,
        submitted_after=submitted_after,
        submitted_before=submitted_before,
        infra_match=infra_match,
        # Server-side substring match on the job name (the dashboard's
        # search box uses the same filter).
        name_match=name_match,
        include_counts=include_counts,
    )
    page_size = _queue_page_size(body)
    if page_size is not None:
        paged_request_id = _queue_in_pages(body, page_size)
        if paged_request_id is not None:
            return paged_request_id
    return _send_queue_v2(body)


def _send_queue_v2(
    body: payloads.JobsQueueV2Body
) -> server_common.RequestId[Tuple[List[responses.ManagedJobRecord],
                                   Optional[int], Optional[Dict[
                                       str, int]], Optional[int]]]:
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/queue/v2',
        json=json.loads(body.model_dump_json()),
        timeout=(5, None),
        sync_call=True)
    return server_common.get_request_id(response=response)


def _queue_page_size(body: payloads.JobsQueueV2Body) -> Optional[int]:
    """The page size to fetch the queue in, or None to fetch it in one call.

    Pages follow the default order, newest top-level job first. A refresh is
    not answered as a sync call, so it is not paged. An older server computes
    the counts and selects each page over every job, so its queue is not
    paged.
    """
    if (body.refresh or body.include_tree or
            body.sort_by not in (None, 'job_id', 'id') or
            body.sort_order == 'asc'):
        return None
    return client_common.sync_page_size(
        body.limit, server_constants.MIN_JOBS_QUEUE_INCLUDE_COUNTS_API_VERSION)


def _queue_in_pages(
    body: payloads.JobsQueueV2Body, page_size: int
) -> Optional[server_common.RequestId[Tuple[List[responses.ManagedJobRecord],
                                            Optional[int], Optional[Dict[
                                                str, int]], Optional[int]]]]:
    """Fetches the queue as sync calls of up to page_size top-level jobs.

    Only the first page asks for the counts; the result takes them from it.
    """
    if body.fields and 'root_job_id' not in body.fields:
        # Rows name their top-level job in root_job_id; the cursor needs it.
        body = body.model_copy(update={'fields': [*body.fields, 'root_job_id']})

    def send(after_job_id: Optional[int], size: int) -> server_common.RequestId:
        return _send_queue_v2(
            body.model_copy(
                update={
                    'limit': size,
                    'after_job_id': after_job_id,
                    'include_counts': (body.include_counts and
                                       after_job_id is None),
                }))

    def read_page(
            value: Any, after_job_id: Optional[int]
    ) -> Optional[Tuple[List[Any], int, Any]]:
        if not isinstance(value, dict) or 'jobs' not in value:
            return None
        jobs = value['jobs']
        roots = {
            job['job_id']
            if job.get('root_job_id') is None else job['root_job_id']
            for job in jobs
        }
        if (after_job_id is not None and roots and max(roots) >= after_job_id):
            return None
        return jobs, len(roots), min(roots) if roots else None

    return client_common.fetch_in_pages(send,
                                        page_size,
                                        read_page,
                                        lambda first_value, jobs: {
                                            **first_value, 'jobs': jobs
                                        },
                                        limit=body.limit)


# Deprecated. Please use queue_v2 instead for better performance.
# In https://github.com/skypilot-org/skypilot/pull/7695, the `queue` function
# is updated to return new typed data for performance improvement if the API
# server supports it, which breaks the backward compatibility.
# In https://github.com/skypilot-org/skypilot/pull/8015, we revert the change
# and add a new function `queue_v2` to return the new typed data.
# TODO(lloyd): Remove version=1 support before 0.13.
@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def queue(
    refresh: bool,
    skip_finished: bool = False,
    all_users: bool = False,
    job_ids: Optional[List[int]] = None,
    version: int = 1,
) -> server_common.RequestId[Union[List[responses.ManagedJobRecord], Tuple[
        List[responses.ManagedJobRecord], int, Dict[str, int], int]]]:
    """Gets statuses of managed jobs.

    Deprecated. Please use queue_v2 instead for better performance.

    Please refer to sky.cli.job_queue for documentation.

    Args:
        refresh: Whether to restart the jobs controller if it is stopped.
        skip_finished: Whether to skip finished jobs.
        all_users: Whether to show all users' jobs.
        job_ids: IDs of the managed jobs to show.
        version: Queue API version to use. Must be 1 or 2.

    Returns:
        The request ID of the queue request.

    Request Returns:
        job_records (List[responses.ManagedJobRecord]): A list of dicts, with each dict
          containing the information of a job.

          .. code-block:: python

            [
              {
                'job_id': (int) job id,
                'job_name': (str) job name,
                'resources': (str) resources of the job,
                'submitted_at': (float) timestamp of submission,
                'end_at': (float) timestamp of end,
                'job_duration': (float) duration in seconds,
                'recovery_count': (int) Number of retries,
                'status': (sky.jobs.ManagedJobStatus) of the job,
                'cluster_resources': (str) resources of the cluster,
                'region': (str) region of the cluster,
                'task_id': (int), set to 0 (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                'task_name': (str), same as job_name (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                'internal_external_ips': (List[Tuple[str, str]]) List of (internal_ip, external_ip) tuples for all nodes, # pylint: disable=line-too-long
                'internal_services': (Dict[str, str]) K8s DNS entries, which maps Pod name to internal service (only for K8s), # pylint: disable=line-too-long
              }
            ]

    Request Raises:
        sky.exceptions.ClusterNotUpError: the jobs controller is not up or
          does not exist.
        RuntimeError: if failed to get the managed jobs with ssh.
    """
    if version not in (1, 2):
        raise ValueError(f'Invalid queue version: {version}. Must be 1 or 2.')

    if version == 2:
        return queue_v2(refresh=refresh,
                        skip_finished=skip_finished,
                        all_users=all_users,
                        job_ids=job_ids)

    logger.warning('sky.jobs.queue(version=1) is deprecated and will be '
                   'removed in v0.13. Use sky.jobs.queue(version=2) or '
                   'sky.jobs.queue_v2() instead.')

    body = payloads.JobsQueueBody(
        refresh=refresh,
        skip_finished=skip_finished,
        all_users=all_users,
        job_ids=job_ids,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/queue',
        json=json.loads(body.model_dump_json()),
        timeout=(5, None))
    return server_common.get_request_id(response=response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def cancel(
    name: Optional[str] = None,
    job_ids: Optional[Sequence[int]] = None,
    all: bool = False,  # pylint: disable=redefined-builtin
    all_users: bool = False,
    pool: Optional[str] = None,
    graceful: bool = False,
    graceful_timeout: Optional[int] = None,
    task: Optional[Union[str, int]] = None,
) -> server_common.RequestId[None]:
    """Cancels managed jobs.

    Please refer to sky.cli.job_cancel for documentation.

    Args:
        name: Name of the managed job to cancel.
        job_ids: IDs of the managed jobs to cancel.
        task: With exactly one job id, cancel only this dynamic task of it
            (a job launched from inside it), by the index shown in the queue
            (int) or by name (str). One of the job's declared tasks cannot be
            cancelled alone.
        all: Whether to cancel all managed jobs.
        all_users: Whether to cancel all managed jobs from all users.
        pool: Pool name to cancel.
        graceful: Cancel the user's task but block until MOUNT_CACHED data is
            fully uploaded. This helps with preserving user data integrity.
        graceful_timeout: If not None, sets a timeout for the graceful option
            above (in seconds).

    Returns:
        The request ID of the cancel request.

    Request Raises:
        sky.exceptions.ClusterNotUpError: the jobs controller is not up.
        RuntimeError: failed to cancel the job.
    """
    remote_api_version = versions.get_remote_api_version()
    if (pool is not None and
        (remote_api_version is None or remote_api_version < 12)):
        raise click.UsageError('Pools are not supported in your API server. '
                               'Please upgrade to a newer API server to use '
                               'pools.')
    if graceful and (remote_api_version is None or remote_api_version < 39):
        logger.warning('`--graceful` is ignored because the server does '
                       'not support it yet.')
    if graceful and pool is not None:
        logger.warning('Pools are not cleaned up after job cancel, so '
                       '`--graceful` is ignored.')
    if task is not None and (
            remote_api_version is None or remote_api_version <
            server_constants.MIN_JOBS_DYNAMIC_TASK_INDEX_API_VERSION):
        raise click.UsageError(
            'Cancelling one task of a job is not supported by your API '
            'server. Please upgrade to a newer API server.')
    body = payloads.JobsCancelBody(
        name=name,
        job_ids=job_ids,
        all=all,
        all_users=all_users,
        pool=pool,
        graceful=graceful,
        graceful_timeout=graceful_timeout,
        task=task,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/cancel',
        json=json.loads(body.model_dump_json()),
        timeout=(5, None))
    return server_common.get_request_id(response=response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(server_constants.MIN_JOBS_RESTART_API_VERSION)
def restart(
    job: Union[int, str],
    name: Optional[str] = None,
    pool: Optional[str] = None,
    resources_override: Optional[Dict[str, Any]] = None,
    env_overrides: Optional[List[Tuple[str, str]]] = None,
    secrets_overrides: Optional[List[Tuple[str, str]]] = None,
    num_nodes: Optional[int] = None,
) -> server_common.RequestId[Tuple[Optional[List[int]],
                                   Optional['backends.ResourceHandle']]]:
    """Launches a finished managed job again, as a new managed job.

    Please refer to sky.cli.jobs_launch (--restart) for documentation.

    Args:
        job: ID or name of the finished managed job to restart. A name must
            match exactly one job.
        name: Name of the new job. Defaults to
            ``<original-name>-rerun-<random suffix>``.
        pool: Pool to submit to. Defaults to the original job's pool.
        resources_override: Resource fields to override, e.g.
            ``{'accelerators': 'H100:8'}``. Single-task jobs only.
        env_overrides: Environment variables to set on every task.
        secrets_overrides: Secrets to set on every task.
        num_nodes: Number of nodes. Single-task jobs only.

    Returns:
        The request ID of the restart request.

    Request Returns:
        job_ids (Optional[List[int]]): Job IDs of the new managed job.
        controller_handle (Optional[ResourceHandle]): ResourceHandle of the
          controller.

    Request Raises:
        ValueError: the job does not exist, is ambiguous, or is not finished.
        sky.exceptions.NotSupportedError: the job cannot be restarted.
    """
    if resources_override and resources_override.get('cloud') is not None:
        # Cloud objects are not JSON; the server parses the name back.
        resources_override = dict(resources_override)
        resources_override['cloud'] = str(resources_override['cloud'])
    if isinstance(job, int) or (isinstance(job, str) and job.isdigit()):
        job_id, job_name = int(job), None
    else:
        job_id, job_name = None, job
    body = payloads.JobsRestartBody(
        job_id=job_id,
        job_name=job_name,
        name=name,
        pool=pool,
        resources_override=resources_override,
        env_overrides=env_overrides,
        secrets_overrides=secrets_overrides,
        num_nodes=num_nodes,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/restart',
        json=json.loads(body.model_dump_json()),
        timeout=(5, None))
    return server_common.get_request_id(response=response)


@typing.overload
def tail_logs(
    name: Optional[str] = None,
    job_id: Optional[int] = None,
    follow: bool = True,
    controller: bool = False,
    refresh: bool = False,
    tail: Optional[int] = None,
    tail_offset: Optional[int] = None,
    output_stream: Optional['io.TextIOBase'] = None,
    task: Optional[Union[str, int]] = None,
    *,  # keyword only separator
    preload_content: Literal[True] = True
) -> Optional[int]:
    ...


@typing.overload
def tail_logs(name: Optional[str] = None,
              job_id: Optional[int] = None,
              follow: bool = True,
              controller: bool = False,
              refresh: bool = False,
              tail: Optional[int] = None,
              tail_offset: Optional[int] = None,
              output_stream: None = None,
              task: Optional[Union[str, int]] = None,
              *,
              preload_content: Literal[False]) -> Iterator[Optional[str]]:
    ...


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@rest.retry_transient_errors()
@annotations.client_api
def tail_logs(
    name: Optional[str] = None,
    job_id: Optional[int] = None,
    follow: bool = True,
    controller: bool = False,
    refresh: bool = False,
    tail: Optional[int] = None,
    tail_offset: Optional[int] = None,
    output_stream: Optional['io.TextIOBase'] = None,
    task: Optional[Union[str, int]] = None,
    *,  # keyword only separator
    preload_content: bool = True
) -> Union[Optional[int], Iterator[Optional[str]]]:
    """Tails logs of managed jobs.

    You can provide either a job name or a job ID to tail logs. If both are not
    provided, the logs of the latest job will be shown.

    Args:
        name: Name of the managed job to tail logs.
        job_id: ID of the managed job to tail logs.
        follow: Whether to follow the logs.
        controller: Whether to tail logs from the jobs controller.
        refresh: Whether to restart the jobs controller if it is stopped.
        tail: Number of lines to tail from the end of the log file.
        output_stream: The stream to write the logs to. If None, print to the
            console. Cannot be used with preload_content=False.
        task: Task identifier to view logs for a specific task in a JobGroup.
            If an int, it is treated as a task ID. If a str, it is treated as
            a task name. If None, logs for all tasks are shown.
        preload_content: if False, returns an Iterator[str | None] containing
            the logs without the function blocking on the retrieval of the
            entire log. Iterator returns None when the log has been completely
            streamed. Default True. Cannot be used with output_stream.

    Returns:
        If preload_content is True:
            Exit code based on success or failure of the job. 0 if success,
            100 if the job failed. See exceptions.JobExitCode for possible exit
            codes.
            Will return None if follow is False
            (see note in sky/client/sdk.py::stream_response)
        If preload_content is False:
            Iterator[str | None] containing the logs without the function
            blocking on the retrieval of the entire log. Iterator returns None
            when the log has been completely streamed.

    Request Raises:
        ValueError: invalid arguments.
        sky.exceptions.ClusterNotUpError: the jobs controller is not up.
    """
    if tail is not None and tail <= 0:
        raise ValueError(
            f'tail must be None or a positive integer, got {tail}.')
    if tail_offset is not None and tail_offset < 0:
        raise ValueError(f'tail_offset must be None or a non-negative integer, '
                         f'got {tail_offset}.')
    if output_stream is not None and not preload_content:
        raise ValueError(
            'output_stream cannot be specified when preload_content is False')
    body = payloads.JobsLogsBody(
        name=name,
        job_id=job_id,
        follow=follow,
        controller=controller,
        refresh=refresh,
        tail=tail,
        tail_offset=tail_offset,
        task=task,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/logs',
        json=json.loads(body.model_dump_json()),
        stream=True,
        timeout=(5, None))
    request_id: server_common.RequestId[int] = server_common.get_request_id(
        response)
    if preload_content:
        # Log request is idempotent when tail is None or 0 (both stream from
        # the beginning), thus can resume previous streaming point on retry.
        return sdk.stream_response(request_id=request_id,
                                   response=response,
                                   output_stream=output_stream,
                                   resumable=(tail is None or tail == 0),
                                   get_result=follow)
    else:
        return rich_utils.decode_rich_status(response)


@context.contextual
@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(45)
@annotations.client_api
def wait(
    name: Optional[str] = None,
    job_id: Optional[int] = None,
    timeout: Optional[int] = None,
    poll_interval: int = 15,
    task: Optional[Union[str, int]] = None,
) -> server_common.RequestId[int]:
    """Waits for a managed job to reach a terminal state.

    Blocks until the specified managed job finishes (succeeds, fails, or is
    cancelled), or until the timeout is exceeded.

    You can provide either a job name or a job ID. If a name is provided and
    multiple jobs share that name, the most recent one is used.

    For JobGroups (jobs with multiple tasks), if ``task`` is specified, waits
    only for that specific task. Otherwise, waits until all tasks in the job
    are in a terminal state.

    Args:
        name: Name of the managed job to wait for.
        job_id: ID of the managed job to wait for.
        timeout: Maximum time to wait in seconds. None means wait forever.
        poll_interval: Time between status polls in seconds. Minimum 5,
            default 15.
        task: Task identifier to wait for a specific task in a JobGroup.
            If an int, it is treated as a task ID. If a str, it is treated
            as a task name. If None, waits for all tasks.

    Returns:
        The request ID of the wait request. The result is an exit code (int)
        based on the terminal job status. 0 if success, 100 if failed.
        See exceptions.JobExitCode for possible exit codes.

    Request Raises:
        ValueError: if arguments are invalid or job/task is not found.
        TimeoutError: if the timeout is exceeded before the job finishes.
    """
    body = payloads.JobsWaitBody(
        name=name,
        job_id=job_id,
        timeout=timeout,
        poll_interval=poll_interval,
        task=task,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/wait',
        json=json.loads(body.model_dump_json()),
        timeout=(5, None))
    return server_common.get_request_id(response=response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def download_logs_streaming(
    name: Optional[str],
    job_id: Optional[int],
    refresh: bool,
    controller: bool,
    local_dir: str = constants.SKY_LOGS_DIRECTORY,
) -> Optional[Dict[int, str]]:
    """Download a managed job's log via the streaming /api/stream path.

    Returns None when the server stream is empty (e.g. terminal job
    whose worker cluster is gone) — the caller should fall back to
    ``download_logs``.

    This dispatches the same /jobs/logs (tail=None, follow=False) path
    that the live-tail UI uses, then attaches to /api/stream with
    compress=gz so gzip framing saves bandwidth on the wire. The
    response is decompressed on the client and saved as a plain log
    file inside a per-job directory; the directory shape matches the
    legacy ``download_logs`` output (``<dir>/controller.log`` for
    ``--controller``, ``<dir>/run.log`` otherwise) so callers that
    walk the returned path with ``[ -d ]`` / ``cat <dir>/foo.log``
    keep working.

    Returns:
        ``{job_id: local_directory}``. The directory contains
        ``controller.log`` (controller mode) or ``run.log``
        (non-controller).
    """
    body = payloads.JobsLogsBody(
        name=name,
        job_id=job_id,
        follow=False,
        controller=controller,
        refresh=refresh,
        tail=None,
    )
    dispatch = server_common.make_authenticated_request(
        'POST',
        '/jobs/logs',
        json=json.loads(body.model_dump_json()),
        stream=True,
        timeout=(5, None))
    if not dispatch.ok:
        raise RuntimeError(
            f'Failed to dispatch /jobs/logs: HTTP {dispatch.status_code}')
    request_id = dispatch.headers.get(server_constants.STREAM_REQUEST_HEADER) \
        or dispatch.headers.get('X-SkyPilot-Request-ID')
    if not request_id:
        raise RuntimeError(
            '/jobs/logs response missing X-SkyPilot-Request-ID header')

    # Drain the dispatch body in a background thread. Cancelling/closing
    # would tell the API server the client disconnected and the running
    # tail_logs task would be cancelled, leaving /api/stream with only
    # a partial log. Reading and discarding keeps the request alive.
    def _drain() -> None:
        try:
            for _ in dispatch.iter_content(chunk_size=64 * 1024):
                pass
        except Exception:  # pylint: disable=broad-except
            pass

    threading.Thread(target=_drain, daemon=True).start()

    stream_url = (f'/api/stream?request_id={request_id}'
                  '&format=plain&compress=gz')
    stream_resp = server_common.make_authenticated_request('GET',
                                                           stream_url,
                                                           stream=True,
                                                           timeout=(5, None))
    if not stream_resp.ok:
        raise RuntimeError(
            f'Failed to attach to /api/stream: HTTP {stream_resp.status_code}')

    # Save into a per-job directory matching the legacy download_logs
    # shape (<dir>/controller.log or <dir>/run.log) so existing scripts
    # that grep <path>/controller.log keep working. Decompress on the
    # client when the server gzipped the stream — older API servers
    # without compress=gz support silently ignore the query param and
    # return text/plain, so sniff Content-Type and skip decompression
    # in that case.
    content_type = (stream_resp.headers.get('Content-Type') or '').lower()
    is_gzipped = content_type.startswith('application/gzip')
    decompressor = (zlib.decompressobj(16 +
                                       zlib.MAX_WBITS) if is_gzipped else None)
    log_type = 'controller' if controller else 'job'
    log_filename = 'controller.log' if controller else 'run.log'
    job_label = job_id if job_id is not None else (name or 'latest')
    job_dir = (pathlib.Path(local_dir).expanduser() / 'managed_jobs' /
               f'managed-{log_type}-{job_label}')
    job_dir.mkdir(parents=True, exist_ok=True)
    local_path = job_dir / log_filename

    bytes_written = 0
    with open(local_path, 'wb') as f:
        for chunk in stream_resp.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            out = decompressor.decompress(chunk) if decompressor else chunk
            if out:
                f.write(out)
                bytes_written += len(out)
        if decompressor is not None:
            tail_bytes = decompressor.flush()
            if tail_bytes:
                f.write(tail_bytes)
                bytes_written += len(tail_bytes)

    if bytes_written == 0:
        # Server sent nothing (e.g., terminal job, worker cluster gone) —
        # the underlying tail_logs has no source. Remove the empty file
        # + dir and return None so the caller falls back to sync-down.
        try:
            local_path.unlink()
            job_dir.rmdir()
        except OSError:
            pass
        return None

    key = int(job_id) if job_id is not None else 0
    return {key: str(job_dir)}


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def download_logs(
        name: Optional[str],
        job_id: Optional[int],
        refresh: bool,
        controller: bool,
        local_dir: str = constants.SKY_LOGS_DIRECTORY) -> Dict[int, str]:
    """Sync down logs of managed jobs.

    Please refer to sky.cli.job_logs for documentation.

    Args:
        name: Name of the managed job to sync down logs.
        job_id: ID of the managed job to sync down logs.
        refresh: Whether to restart the jobs controller if it is stopped.
        controller: Whether to sync down logs from the jobs controller.
        local_dir: Local directory to sync down logs.

    Returns:
        A dictionary mapping job ID to the local path.

    Request Raises:
        ValueError: invalid arguments.
        sky.exceptions.ClusterNotUpError: the jobs controller is not up.
    """

    body = payloads.JobsDownloadLogsBody(
        name=name,
        job_id=job_id,
        refresh=refresh,
        controller=controller,
        local_dir=local_dir,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/jobs/download_logs',
        json=json.loads(body.model_dump_json()),
        timeout=(5, None))
    request_id: server_common.RequestId[Dict[
        str, str]] = server_common.get_request_id(response)
    job_id_remote_path_dict = sdk.stream_and_get(request_id)
    remote2local_path_dict = client_common.download_logs_from_api_server(
        job_id_remote_path_dict.values())
    return {
        int(job_id): remote2local_path_dict[remote_path]
        for job_id, remote_path in job_id_remote_path_dict.items()
    }


spot_launch = common_utils.deprecated_function(
    launch,
    name='sky.jobs.launch',
    deprecated_name='spot_launch',
    removing_version='0.8.0',
    override_argument={'use_spot': True})
spot_queue = common_utils.deprecated_function(queue,
                                              name='sky.jobs.queue',
                                              deprecated_name='spot_queue',
                                              removing_version='0.8.0')
spot_cancel = common_utils.deprecated_function(cancel,
                                               name='sky.jobs.cancel',
                                               deprecated_name='spot_cancel',
                                               removing_version='0.8.0')
spot_tail_logs = common_utils.deprecated_function(
    tail_logs,
    name='sky.jobs.tail_logs',
    deprecated_name='spot_tail_logs',
    removing_version='0.8.0')


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def dashboard() -> None:
    """Starts a dashboard for managed jobs."""
    user_hash = common_utils.get_user_hash()
    api_server_url = server_common.get_server_url()
    params = f'user_hash={user_hash}'
    url = f'{api_server_url}/jobs/dashboard?{params}'
    logger.info(f'Opening dashboard in browser: {url}')
    common_utils.open_browser(url)


@context.contextual
@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(12)
@annotations.client_api
def pool_apply(
    task: Optional[Union['sky.Task', 'sky.Dag']],
    pool_name: str,
    mode: 'serve_utils.UpdateMode',
    workers: Optional[int] = None,
    # Internal only:
    # pylint: disable=invalid-name
    _need_confirmation: bool = False
) -> server_common.RequestId[None]:
    """Apply a config to a pool."""
    remote_api_version = versions.get_remote_api_version()
    if (workers is not None and
        (remote_api_version is None or remote_api_version < 19)):
        raise click.UsageError('Updating the number of workers in a pool is '
                               'not supported in your API server. Please '
                               'upgrade to a newer API server to use this '
                               'feature.')
    return impl.apply(task,
                      workers,
                      pool_name,
                      mode,
                      pool=True,
                      _need_confirmation=_need_confirmation)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(12)
@annotations.client_api
def pool_down(
    pool_names: Optional[Union[str, List[str]]],
    all: bool = False,  # pylint: disable=redefined-builtin
    purge: bool = False,
) -> server_common.RequestId[None]:
    """Delete a pool.

    Request Raises:
        sky.exceptions.PermissionDeniedError: if a named pool was created by
          another user; the caller's own named pools are handed to the
          controller first. A pattern from a non-admin skips other users'
          pools instead.
    """
    return impl.down(pool_names, all, purge, pool=True)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(12)
@annotations.client_api
def pool_status(
    pool_names: Optional[Union[str, List[str]]],
) -> server_common.RequestId[List[Dict[str, Any]]]:
    """Query a pool."""
    return impl.status(pool_names, pool=True)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@rest.retry_transient_errors()
@versions.minimal_api_version(16)
@annotations.client_api
def pool_tail_logs(pool_name: str,
                   target: Union[str, 'serve_utils.ServiceComponent'],
                   worker_id: Optional[int] = None,
                   follow: bool = True,
                   output_stream: Optional['io.TextIOBase'] = None,
                   tail: Optional[int] = None) -> None:
    """Tails logs of a pool."""
    return impl.tail_logs(pool_name,
                          target,
                          worker_id,
                          follow,
                          output_stream,
                          tail,
                          pool=True)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@rest.retry_transient_errors()
@versions.minimal_api_version(16)
@annotations.client_api
def pool_sync_down_logs(pool_name: str,
                        local_dir: str,
                        *,
                        targets: Optional[Union[
                            str, 'serve_utils.ServiceComponent', Sequence[Union[
                                str, 'serve_utils.ServiceComponent']]]] = None,
                        worker_ids: Optional[List[int]] = None,
                        tail: Optional[int] = None) -> None:
    """Sync down logs of a pool."""
    return impl.sync_down_logs(pool_name,
                               local_dir,
                               targets=targets,
                               replica_ids=worker_ids,
                               tail=tail,
                               pool=True)
