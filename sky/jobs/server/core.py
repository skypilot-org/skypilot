"""SDK functions for managed jobs."""
import contextlib
import copy
import datetime
import inspect
import ipaddress
import os
import pathlib
import re
import shlex
import sys
import tempfile
import time
import typing
from typing import Any, Dict, List, NoReturn, Optional, Set, Tuple, Union
from urllib import parse as urlparse
import uuid

import colorama
from pydantic import SecretStr as _SecretStr

from sky import backends
from sky import clouds
from sky import core
from sky import exceptions
from sky import execution
from sky import global_user_state
from sky import optimizer as optimizer_lib
from sky import provision as provision_lib
from sky import sky_logging
from sky import skypilot_config
from sky import task as task_lib
from sky.adaptors import common as adaptors_common
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.catalog import common as service_catalog_common
from sky.dag import DEFAULT_EXECUTION
from sky.data import data_utils
from sky.data import storage as storage_lib
from sky.jobs import constants as managed_job_constants
from sky.jobs import file_content_utils
from sky.jobs import runner as managed_job_runner
from sky.jobs import state as managed_job_state
from sky.jobs import utils as managed_job_utils
from sky.metrics import utils as metrics_lib
from sky.provision import common as provision_common
from sky.schemas.api import responses
from sky.serve import serve_state
from sky.serve import serve_utils
from sky.serve.server import impl
from sky.server import common as server_common
from sky.server import plugin_hooks
from sky.server.requests import request_names
from sky.skylet import constants as skylet_constants
from sky.usage import usage_lib
from sky.utils import admin_policy_utils
from sky.utils import common
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import context as context_lib
from sky.utils import controller_utils
from sky.utils import dag_utils
from sky.utils import infra_utils
from sky.utils import message_utils
from sky.utils import registry
from sky.utils import rich_utils
from sky.utils import status_lib
from sky.utils import subprocess_utils
from sky.utils import timeline
from sky.utils import ux_utils
from sky.workspaces import constants as workspace_constants
from sky.workspaces import core as workspaces_core

if typing.TYPE_CHECKING:
    from google.protobuf import json_format

    import sky
    from sky import resources
    from sky.schemas.generated import managed_jobsv1_pb2
else:
    json_format = adaptors_common.LazyImport('google.protobuf.json_format')

    managed_jobsv1_pb2 = adaptors_common.LazyImport(
        'sky.schemas.generated.managed_jobsv1_pb2')

logger = sky_logging.init_logger(__name__)

_MANAGED_JOB_FIELDS_FOR_QUEUE_KUBERNETES = [
    'job_id',
    'task_id',
    'workspace',
    'job_name',
    'task_name',
    'resources',
    'submitted_at',
    'end_at',
    'job_duration',
    'recovery_count',
    'status',
    'pool',
    'current_cluster_name',
    'job_id_on_pool_cluster',
    'start_at',
    'infra',
    'cloud',
    'region',
    'zone',
    'cluster_resources',
    'schedule_state',
    'details',
    'failure_reason',
    'metadata',
    'user_name',
    'user_hash',
]

_MANAGED_JOB_FIELDS_FOR_WAIT = [
    'job_id',
    'job_name',
    'task_id',
    'task_name',
    'status',
]


def _warn_file_mounts_rolling_update(dag: 'sky.Dag') -> None:
    """Warn if local file mounts or workdir may be lost during rolling update.

    When rolling update is enabled with consolidation mode but no jobs bucket
    is configured, local file mounts and workdirs are stored locally on the API
    server pod and will be lost during a rolling update.
    """
    # If rolling update is not enabled, don't warn.
    if os.environ.get(skylet_constants.SKYPILOT_ROLLING_UPDATE_ENABLED) is None:
        return

    # If persistent storage is enabled (via Helm storage.enabled=true or by
    # default for local deployments), file mounts are persisted and will
    # survive rolling updates. Default to True if not explicitly set to False.
    storage_enabled_str = os.environ.get(
        skylet_constants.SKYPILOT_API_SERVER_STORAGE_ENABLED, 'true')
    if storage_enabled_str.lower() == 'true':
        return

    # If consolidation mode is not enabled, don't warn.
    if not managed_job_utils.is_consolidation_mode():
        return

    # If a jobs bucket is configured, don't warn.
    if skypilot_config.get_nested(('jobs', 'bucket'), None) is not None:
        return

    # Check if any task has local file_mounts (not cloud store URLs) or workdir
    has_local_file_mounts = False
    has_local_workdir = False
    for task_ in dag.tasks:
        if task_.file_mounts:
            for src in task_.file_mounts.values():
                if not data_utils.is_cloud_store_url(src):
                    has_local_file_mounts = True
                    break
        if task_.workdir and isinstance(task_.workdir, str):
            has_local_workdir = True
            break
        if has_local_file_mounts:
            break

    if not has_local_file_mounts and not has_local_workdir:
        return

    logger.warning(
        f'{colorama.Fore.YELLOW}WARNING: Local file mounts or workdir detected '
        'with rolling update enabled for API server. To persist files'
        ' across API server restarts/update, use buckets, volumes, or git '
        'for your file mounts; or, configure a bucket in your SkyPilot config '
        'under `jobs.bucket`; or, enable persistent storage in Helm with '
        '`storage.enabled=true`. See: https://docs.skypilot.co/en/latest/'
        'reference/kubernetes/kubernetes-deployment.html'
        f'{colorama.Style.RESET_ALL}')


def _upload_files_to_controller(dag: 'sky.Dag') -> Dict[str, str]:
    """Upload files to the controller.

    In consolidation mode, we still need to upload files to the controller as
    we should keep a separate workdir for each jobs. Assuming two jobs using
    the same workdir, if there are some modifications to the workdir after job 1
    is submitted, on recovery of job 1, the modifications should not be applied.
    """
    local_to_controller_file_mounts: Dict[str, str] = {}

    # Check if user has explicitly configured a bucket for jobs.
    # If so, we should use cloud storage even in consolidation mode to persist
    # files across rolling updates and pod restarts.
    has_explicit_bucket = skypilot_config.get_nested(('jobs', 'bucket'),
                                                     None) is not None
    storage_clouds = (
        storage_lib.get_cached_enabled_storage_cloud_names_or_refresh())
    force_disable_cloud_bucket = skypilot_config.get_nested(
        ('jobs', 'force_disable_cloud_bucket'), False)
    # Use cloud storage if:
    # 1. Not in consolidation mode, OR
    # 2. In consolidation mode BUT user has explicit bucket configured
    # AND storage clouds are available AND cloud bucket is not force-disabled
    if ((not managed_job_utils.is_consolidation_mode() or has_explicit_bucket)
            and storage_clouds and not force_disable_cloud_bucket):
        for task_ in dag.tasks:
            controller_utils.maybe_translate_local_file_mounts_and_sync_up(
                task_, task_type='jobs')
    else:
        # We do not have any cloud storage available, so fall back to
        # local file-mount staging.
        # Note: we can't easily hack sync_storage_mounts() to upload
        # directly to the controller, because the controller may not
        # even be up yet.
        consolidation = managed_job_utils.is_consolidation_mode()
        for task_ in dag.tasks:
            if task_.storage_mounts and not storage_clouds:
                # Technically, we could convert COPY storage_mounts that
                # have a local source and do not specify `store`, but we
                # will not do that for now. Only plain file_mounts are
                # supported.
                raise exceptions.NotSupportedError(
                    'Cloud-based file_mounts are specified, but no cloud '
                    'storage is available. Please specify local '
                    'file_mounts only.')

            if consolidation:
                # Controller and job cluster share the API server host, so
                # there is no cluster hop and the filemounts are already
                # resolved on this host, skip two hop.
                continue

            local_to_controller_file_mounts.update(
                controller_utils.translate_local_file_mounts_to_two_hop(task_))

    return local_to_controller_file_mounts


def _job_ids_to_str(job_ids: Optional[List[int]]) -> str:
    return managed_job_utils.format_job_ids_as_ranges(job_ids)


def _runner_accepts(method: Any, keyword: str) -> bool:
    """Whether a runner method takes ``keyword`` (or ``**kwargs``)."""
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        # Signature not available (a C callable, a mock without a spec).
        # Assume the current protocol so the request is not silently dropped.
        return True
    return keyword in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


class _DefaultManagedJobRunner:
    """Default implementation — codegen + run_on_head on the controller.

    Registered at module import. Plugins override by calling
    ``sky.jobs.runner.register()`` with their own implementation.
    """

    def fetch_managed_job_table(
        self,
        *,
        handle: 'backends.CloudVmRayResourceHandle',
        backend: 'backends.CloudVmRayBackend',
        skip_finished: bool,
        accessible_workspaces: List[str],
        job_ids: Optional[List[int]],
        include_tree: bool,
        workspace_match: Optional[str],
        name_match: Optional[str],
        pool_match: Optional[str],
        infra_match: Optional[str],
        page: Optional[int],
        limit: Optional[int],
        # Default so a caller on the previous protocol still works.
        after_job_id: Optional[int] = None,
        user_hashes: Optional[List[Optional[str]]],
        statuses: Optional[List[str]],
        fields: Optional[List[str]],
        sort_by: Optional[str],
        sort_order: Optional[str],
        submitted_after: Optional[float],
        submitted_before: Optional[float],
        # Default so a caller on the previous protocol still works.
        include_counts: bool = True,
    ) -> Tuple[List[Dict[str, Any]], Optional[int],
               'managed_job_utils.ManagedJobQueueResultType', Optional[int],
               Optional[Dict[str, int]], Optional[List[str]]]:
        """Fetch the managed jobs table from the jobs controller.

        Returns:
            A tuple of (jobs, total, result_type, total_no_filter,
            status_counts, infra_options):
              jobs: The paginated managed job records matching the filters.
              total: Total jobs matching the filters (before pagination).
              result_type: DICT when the controller returned a dict with
                  aggregate counts, LIST for legacy flat-list payloads.
              total_no_filter: Total jobs without any filters applied.
              status_counts: Mapping of job status -> count across all jobs
                  matching the filters.
              infra_options: The distinct `--infra` specs the filters select,
                  for the dashboard's Infra filter to offer. Empty from a
                  controller that predates the field.
            Without include_counts, total, total_no_filter, status_counts
            and infra_options may be None.
        """
        with metrics_lib.time_it('jobs.queue.generate_code', group='jobs'):
            # By name: the parameter list is long enough that inserting one
            # in the middle would silently shift every argument after it.
            code = managed_job_utils.ManagedJobCodeGen.get_job_table(
                skip_finished=skip_finished,
                accessible_workspaces=accessible_workspaces,
                job_ids=job_ids,
                include_tree=include_tree,
                workspace_match=workspace_match,
                name_match=name_match,
                pool_match=pool_match,
                infra_match=infra_match,
                page=page,
                limit=limit,
                after_job_id=after_job_id,
                user_hashes=user_hashes,
                statuses=statuses,
                fields=fields,
                sort_by=sort_by,
                sort_order=sort_order,
                submitted_after=submitted_after,
                submitted_before=submitted_before,
                include_counts=include_counts)
        with metrics_lib.time_it('jobs.queue.run_on_head', group='jobs'):
            returncode, job_table_payload, stderr = backend.run_on_head(
                handle,
                code,
                require_outputs=True,
                stream_logs=False,
                separate_stderr=True)

        if returncode != 0:
            output = job_table_payload + stderr
            refusals = (
                (managed_job_utils.INFRA_FILTER_UNSUPPORTED_MARKER,
                 managed_job_utils.INFRA_FILTER_UNSUPPORTED_MESSAGE,
                 exceptions.NotSupportedError),
                (managed_job_utils.INCLUDE_TREE_UNSUPPORTED_MARKER,
                 managed_job_utils.INCLUDE_TREE_UNSUPPORTED_MESSAGE,
                 exceptions.NotSupportedError),
                (managed_job_utils.QUEUE_CURSOR_UNSUPPORTED_MARKER,
                 managed_job_utils.QUEUE_CURSOR_UNSUPPORTED_MESSAGE,
                 exceptions.QueueCursorNotSupportedError),
            )
            for marker, default_message, error_class in refusals:
                if marker not in output:
                    continue
                # The controller refused the infra filter, the include_tree
                # request or the cursor because it predates it. Show the
                # controller's own message instead of a traceback.
                detail = output.partition(f'{marker}: ')[2].splitlines()
                with ux_utils.print_exception_no_traceback():
                    raise error_class(
                        detail[0].strip() if detail else default_message)
            logger.error(output)
            raise RuntimeError('Failed to fetch managed jobs with returncode: '
                               f'{returncode}.\n{output}')

        with metrics_lib.time_it('jobs.queue.load_job_queue', group='jobs'):
            (jobs, total, result_type, total_no_filter, status_counts,
             infra_options
            ) = managed_job_utils.load_managed_job_queue(job_table_payload)
        return (jobs, total, result_type, total_no_filter, status_counts,
                infra_options)

    def cancel_managed_jobs(
        self,
        *,
        handle: 'backends.CloudVmRayResourceHandle',
        backend: 'backends.CloudVmRayBackend',
        all_users: bool,
        all: bool,  # pylint: disable=redefined-builtin
        job_ids: Optional[List[int]],
        name: Optional[str],
        pool: Optional[str],
        graceful: bool,
        graceful_timeout: Optional[int],
    ) -> str:
        # Single codegen that embeds the dispatcher (``cancel_managed_jobs``)
        # via ``inspect.getsource`` — keeps the variant selection in one place.
        code = managed_job_utils.ManagedJobCodeGen.cancel_managed_jobs(
            name=name,
            job_ids=job_ids,
            pool=pool,
            all=all,
            all_users=all_users,
            graceful=graceful,
            graceful_timeout=graceful_timeout,
        )
        # The stderr is redirected to stdout.
        returncode, stdout, stderr = backend.run_on_head(handle,
                                                         code,
                                                         require_outputs=True,
                                                         stream_logs=False)
        try:
            subprocess_utils.handle_returncode(returncode, code,
                                               'Failed to cancel managed job',
                                               stdout + stderr)
        except exceptions.CommandError as e:
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(e.error_msg) from e
        return stdout

    def events(
        self,
        *,
        job_id: int,
        task_id: Optional[int],
        task: Optional[Union[str, int]],
        limit: Optional[int],
        include_cluster_events: bool,
    ) -> List[Dict[str, Any]]:
        return _job_events(job_id=job_id,
                           task_id=task_id,
                           task=task,
                           limit=limit,
                           include_cluster_events=include_cluster_events)

    def tail_managed_job_logs(
        self,
        *,
        handle: 'backends.CloudVmRayResourceHandle',
        backend: 'backends.CloudVmRayBackend',
        job_id: Optional[int],
        job_name: Optional[str],
        follow: bool,
        controller: bool,
        tail: Optional[int],
        tail_offset: Optional[int] = None,
        task: Optional[Union[str, int]],
    ) -> int:
        return backend.tail_managed_job_logs(handle,
                                             job_id=job_id,
                                             job_name=job_name,
                                             follow=follow,
                                             controller=controller,
                                             tail=tail,
                                             tail_offset=tail_offset,
                                             task=task)


def _consolidated_launch(
    controller: controller_utils.Controllers,
    controller_task: 'sky.Task',
    job_ids: List[int],
) -> Tuple[List[int], backends.ResourceHandle]:
    local_handle = backend_utils.is_controller_accessible(controller=controller,
                                                          stopped_message='')
    backend = backend_utils.get_backend_from_handle(local_handle)
    assert isinstance(backend, backends.CloudVmRayBackend)
    with sky_logging.silent():
        backend.sync_file_mounts(handle=local_handle,
                                 all_file_mounts=controller_task.file_mounts,
                                 storage_mounts=controller_task.storage_mounts)
    run_script = controller_task.run
    assert isinstance(run_script, str)
    # Manually add the env variables to the run script.
    # Originally this is done in ray jobs submission but now
    # we have to do it manually because there is no ray
    # runtime on the API server.
    env_cmds = [f'export {k}={v!r}' for k, v in controller_task.envs.items()]
    run_script = '\n'.join(env_cmds + [run_script])
    # Dump script for high availability recovery.
    assert job_ids is not None, 'job_ids not set'
    log_dir = os.path.expanduser(
        os.path.join(skylet_constants.SKY_LOGS_DIRECTORY, 'managed_jobs'))
    os.makedirs(log_dir, exist_ok=True)
    job_ids_str = _job_ids_to_str(job_ids)
    # Name the log by the id span, not the full list: concurrent batch
    # launches interleave ids, and the list can pass the 255-byte limit.
    # No two requests share an id, so the span's first id keeps it unique.
    first_id, last_id = min(job_ids), max(job_ids)
    log_name = (str(first_id)
                if first_id == last_id else f'{first_id}-{last_id}')
    log_path = os.path.join(log_dir, f'submit-job-{log_name}.log')
    # The span may cover other requests' ids; record this request's own.
    # The runner appends to the log.
    with open(log_path, 'a', encoding='utf-8') as f:
        f.write(f'Job IDs: {job_ids_str}\n')
    # LocalProcessCommandRunner (used for consolidation-mode spawns) sets
    # a clean server env on the subprocess by default to keep per-request
    # env pollution from leaking into the long-lived controller process
    # tree. See LocalProcessCommandRunner.run for details.
    #
    # Surface the script's exit code so that a failure here marks the
    # `jobs.launch` request as FAILED. Without this, a non-zero exit from the
    # scheduler script (e.g. unreachable controller DB, interpreter mismatch,
    # OOM mid-`scheduler_set_waiting`) is silently dropped — leaving a
    # PENDING+INACTIVE job row while the user is told the launch succeeded.
    returncode = backend.run_on_head(local_handle,
                                     run_script,
                                     log_path=log_path)
    if returncode != 0:
        _cancel_failed_submission(job_ids, returncode, log_path)
    ux_utils.starting_message(f'Job submitted, ID: {job_ids_str}')
    return job_ids, local_handle


def _cancel_failed_submission(job_ids: List[int], returncode: int,
                              log_path: str) -> None:
    """Cancels the jobs whose submission script failed, then raises.

    The request is about to fail, so none of its jobs may run. A job whose
    script failed before scheduler_set_waiting committed stays
    PENDING+INACTIVE, which nothing ever picks up; after the commit, a
    controller may claim the job at any moment. Cancel them the way `sky jobs
    cancel` does: an unclaimed job is cancelled in the database, and the
    controller of a claimed one is signalled to cancel it and tear down
    anything it launched.

    Raises:
        exceptions.CommandError: always.
    """
    job_ids_str = _job_ids_to_str(job_ids)
    request_id = (common_utils.get_current_request_id()
                  if common_utils.is_in_request_context() else None)
    cancel_request_info = managed_job_utils.CancelRequestInfo(
        request_id=request_id,
        note=(f'because the job submission failed (exit code {returncode}). '
              f'Submission log: {log_path}'))
    try:
        # cancel_jobs_by_id skips jobs outside the workspace it is given, and
        # launch runs this under the default workspace, so pass each job's
        # own.
        job_ids_by_workspace: Dict[str, List[int]] = {}
        for job_id in job_ids:
            workspace = managed_job_state.get_workspace(job_id)
            job_ids_by_workspace.setdefault(workspace, []).append(job_id)
        for workspace, workspace_job_ids in job_ids_by_workspace.items():
            result = managed_job_utils.cancel_jobs_by_id(
                workspace_job_ids,
                current_workspace=workspace,
                cancel_request_info=cancel_request_info)
            logger.debug(
                f'Cancelling the jobs of a failed submission: {result}')
        error_msg = (f'Managed job submission failed; cancelled job(s) '
                     f'{job_ids_str}, so it is safe to retry.')
    except Exception as e:  # pylint: disable=broad-except
        # The DB may be the reason the script failed in the first place.
        logger.warning(f'Failed to cancel job(s) {job_ids_str} after their '
                       f'submission failed: '
                       f'{common_utils.format_exception(e)}')
        cancel_ids = ' '.join(str(job_id) for job_id in job_ids)
        error_msg = (f'Managed job submission failed, and cancelling job(s) '
                     f'{job_ids_str} failed too, so they may still run. Check '
                     '`sky jobs queue` before retrying, and cancel them with '
                     f'`sky jobs cancel {cancel_ids}` if needed.')
    error_msg += f' Submission log: {log_path}'
    raise exceptions.CommandError(
        returncode=returncode,
        command=f'sky.jobs.scheduler[job_ids={job_ids_str}]',
        error_msg=error_msg,
        detailed_reason='')


def _maybe_submit_job_locally(
        prefix: str,
        dag: 'sky.Dag',
        num_jobs: int,
        file_mounts_blob_id: Optional[str] = None,
        parent_job_id: Optional[int] = None,
        parent_task_id: Optional[int] = None,
        root_job_id: Optional[int] = None,
        depends_on: Optional[List[int]] = None) -> Optional[List[int]]:
    """Submit the managed job locally if in consolidation mode.

    In normal mode the managed job submission is done in the ray job submission.
    For consolidation mode, we need to manually submit it. Check the following
    function for the normal mode submission:
    sky/backends/cloud_vm_ray_backend.py::CloudVmRayBackend,
    _exec_code_on_head::_maybe_add_managed_job_code
    """
    if not managed_job_utils.is_consolidation_mode():
        return None

    # Create local directory for the managed job.
    pathlib.Path(prefix).expanduser().mkdir(parents=True, exist_ok=True)
    job_ids = []
    pool = dag.pool
    pool_hash = None
    if pool is not None:
        pool_hash = serve_state.get_service_hash(pool)
        if pool_hash is None:  # Taken down since _launch checked it.
            _raise_pool_refused(pool, False, None)
    submission_request_id = (common_utils.get_current_request_id()
                             if common_utils.is_in_request_context() else None)
    for _ in range(num_jobs):
        # TODO(tian): We should have a separate name for each job when
        # submitting multiple jobs. Current blocker is that we are sharing
        # the same dag object for all jobs. Maybe we can do copy.copy() for
        # each job and then give it a unique name (e.g. append job id after
        # the task name). The name of the dag also needs to be aligned with
        # the task name.
        # Execution mode: 'parallel' for job groups, 'serial' for pipelines and
        # single jobs
        execution_mode = (dag.execution.value
                          if dag.execution else DEFAULT_EXECUTION.value)
        # Detect batch coordinator jobs (ds.map()) via task metadata.
        is_batch = any(
            t.metadata.get('batch_coordinator', False) for t in dag.tasks)
        assert dag.name is not None, 'dag must have a name'
        # Read the resolver-set thread-local directly. `force_user_workspace`
        # would drop back to the literal 'default' for users who never set
        # `active_workspace` server-side, which breaks users without
        # access to the 'default' workspace.
        # A dynamic task gets its ordinal within the root's tree here, from
        # the counter on the root's row (race-free without a lock of ours).
        dynamic_task_index = (
            managed_job_state.next_dynamic_task_index(root_job_id)
            if root_job_id is not None else None)
        consolidation_mode_job_id = (
            managed_job_state.set_job_info_without_job_id(
                dag.name,
                workspace=skypilot_config.get_active_workspace(),
                entrypoint=common_utils.get_current_command(),
                pool=pool,
                pool_hash=pool_hash,
                user_hash=common_utils.get_user_hash(),
                execution=execution_mode,
                is_batch=is_batch,
                file_mounts_blob_id=file_mounts_blob_id,
                parent_job_id=parent_job_id,
                parent_task_id=parent_task_id,
                root_job_id=root_job_id,
                dynamic_task_index=dynamic_task_index,
                submission_request_id=submission_request_id))
        if depends_on:
            managed_job_state.set_job_dependencies(consolidation_mode_job_id,
                                                   depends_on)
        for task_id, task in enumerate(dag.tasks):
            resources_str = backend_utils.get_task_resources_str(
                task, is_managed_job=True)
            # For job groups, determine which tasks are primary vs auxiliary.
            # For non-job-groups (single jobs, pipelines),
            # is_primary_in_job_group is None for all tasks.
            is_primary_in_job_group: Optional[bool] = None
            if dag.is_job_group():
                is_primary_in_job_group = (dag.primary_tasks is None or
                                           task.name in dag.primary_tasks)
            assert task.name is not None, 'task must have a name'
            # A job group's tasks all start waiting now; so does task 0 of
            # anything. A pipeline's later tasks are waiting on the task before
            # them, not on us, so their origin is written at the handoff. A job
            # with dependencies waits on them; the controller writes its origin
            # once they have succeeded.
            eligible_at = (time.time() if
                           (task_id == 0 or dag.is_job_group()) and
                           not depends_on else None)
            managed_job_state.set_pending(consolidation_mode_job_id, task_id,
                                          task.name, resources_str,
                                          task.metadata_json,
                                          is_primary_in_job_group, eligible_at)
        job_ids.append(consolidation_mode_job_id)
    return job_ids


def _ensure_controller_up(
    controller: controller_utils.Controllers,
    task_resources: Optional[List['resources.Resources']] = None
) -> 'cloud_vm_ray_backend.CloudVmRayResourceHandle':
    """Ensure the jobs controller is up before proceeding.

    If the controller is not accessible, provision it (bring up the cluster)
    without launching a job. This avoids creating a cluster job ID that would
    interfere with the ID space from the controller's perspective.

    Args:
        controller: The controller type to ensure is up.
        task_resources: Optional list of task resources. If provided, the
            controller will be launched on the same cloud as the tasks.
    """
    controller_name = controller.value.cluster_name
    logger.info(f'{colorama.Fore.YELLOW}'
                f'Ensuring the jobs controller {controller_name} is up before'
                f' continuing job launch...{colorama.Style.RESET_ALL}')

    # Create a minimal task for provisioning the controller cluster
    # We only use this for its resources, not to execute a job
    # Use task_resources to determine which cloud to launch the controller.
    controller_resources_set = controller_utils.get_controller_resources(
        controller=controller,
        task_resources=task_resources if task_resources else [])

    # Use the jobs controller template to ensure cloud dependencies
    # are installed.
    dag_uuid = str(uuid.uuid4())

    vars_to_fill: Dict[str, Any] = {
        'dag_name': 'ensure_controller_up',
        'job_controller_indicator_file':
            managed_job_constants.JOB_CONTROLLER_INDICATOR_FILE,
        **controller_utils.controller_only_vars_to_fill(controller,),
    }

    yaml_path = os.path.join(managed_job_constants.JOBS_CONTROLLER_YAML_PREFIX,
                             f'ensure-controller-up-{dag_uuid}.yaml')

    # Fill the template to create the controller task YAML for provisioning.
    common_utils.fill_template(
        managed_job_constants.JOBS_CONTROLLER_PROVISION_TEMPLATE,
        vars_to_fill,
        output_path=yaml_path)

    # Create task from the template-generated YAML.
    controller_task = task_lib.Task.from_yaml(yaml_path)
    controller_task.set_resources(controller_resources_set)

    with skypilot_config.local_active_workspace_ctx(
            skylet_constants.SKYPILOT_DEFAULT_WORKSPACE):
        with common.with_server_user():
            # Only provision the controller, don't execute a job.
            # Job controller is not placed in kueue, as the
            # controller pod is considered a "system" pod
            # and is not subject to queue limits or preemption.
            with skypilot_config.remove_queue_name_from_config():
                _, _ = execution.launch(
                    task=controller_task,
                    cluster_name=controller_name,
                    retry_until_up=True,
                    stream_logs=False,
                    _request_name=request_names.AdminPolicyRequestName.
                    JOBS_LAUNCH_CONTROLLER,
                    _disable_controller_check=True,
                    fast=True)

    # Verify the controller is now accessible
    handle = backend_utils.is_controller_accessible(controller=controller,
                                                    stopped_message='')
    return handle


def _submit_remotely(controller: controller_utils.Controllers,
                     dag: 'sky.Dag',
                     pool: Optional[str] = None,
                     num_jobs: int = 1) -> List[int]:
    # Ensure the controller is up before trying to create job IDs
    # Use the same cloud as the tasks for the controller
    task_resources = None
    for task in dag.tasks:
        if task.resources:
            task_resources = list(task.resources)
            break
    local_handle = _ensure_controller_up(controller,
                                         task_resources=task_resources)
    backend = backend_utils.get_backend_from_handle(local_handle)
    assert isinstance(backend, backends.CloudVmRayBackend)

    # `_ensure_controller_up` has already entered AND exited its own
    # `local_active_workspace_ctx`, so the thread-local here is the
    # outer (resolver-set) workspace. See the consolidation-mode
    # counterpart in `_maybe_submit_job_locally` for why
    # `force_user_workspace` is not used.
    workspace = skypilot_config.get_active_workspace()
    entrypoint = common_utils.get_current_command()
    pool_hash = serve_state.get_service_hash(pool) if pool else None
    user_hash = common_utils.get_user_hash()

    # Prepare task data
    task_ids = []
    task_names = []
    metadata_jsons = []
    is_primary_in_job_groups = []
    for task_id, task in enumerate(dag.tasks):
        task_ids.append(task_id)
        assert task.name is not None, 'task name is not set'
        task_names.append(task.name)
        assert task.metadata_json is not None, 'task metadata is not set'
        metadata_jsons.append(task.metadata_json)
        if dag.is_job_group():
            is_primary_in_job_group = (dag.primary_tasks is None or
                                       task.name in dag.primary_tasks)
            is_primary_in_job_groups.append(is_primary_in_job_group)
        else:
            is_primary_in_job_groups.append(False)

    # Use the same resources_str for all tasks
    resources_str = backend_utils.get_task_resources_str(dag.tasks[0],
                                                         is_managed_job=True)

    assert dag.name is not None, 'dag name is not set'
    execution_mode = (dag.execution.value
                      if dag.execution else DEFAULT_EXECUTION.value)
    # Detect batch coordinator jobs (ds.map()) via task metadata.
    is_batch = any(
        t.metadata.get('batch_coordinator', False) for t in dag.tasks)
    try:
        job_ids = backend.set_job_info_without_job_id(
            handle=local_handle,
            name=dag.name,
            workspace=workspace,
            entrypoint=entrypoint,
            pool=pool,
            pool_hash=pool_hash,
            user_hash=user_hash,
            task_ids=task_ids,
            task_names=task_names,
            resources_str=resources_str,
            metadata_jsons=metadata_jsons,
            num_jobs=num_jobs,
            execution=execution_mode,
            is_primary_in_job_groups=(is_primary_in_job_groups),
            is_batch=is_batch)
    except exceptions.PoolRefusedError as e:
        _raise_pool_refused(pool or '', e.exists, e.workspace)
    return job_ids


def _raise_pool_refused(pool: str, exists: bool,
                        pool_workspace: Optional[str]) -> NoReturn:
    """Words a pool refusal. A pool in a workspace the caller cannot read is
    reported as not found, as listings leave it out."""
    not_found = ValueError(f'Pool {pool!r} not found.')
    try:
        pool_workspace = (skypilot_config.resolve_workspace_ref(pool_workspace)
                          if exists and pool_workspace else None)
    except ValueError:  # Two workspaces share this name.
        pool_workspace = None
    readable, writable = workspaces_core.get_workspace_access_sets()
    active_workspace = skypilot_config.get_active_workspace()
    # The request's stacktrace goes to the client, so each raise drops the
    # chained refusal, which names the workspace.
    with ux_utils.print_exception_no_traceback():
        if pool_workspace is None or pool_workspace not in readable:
            raise not_found from None
        pool_name = skypilot_config.get_workspace_name(pool_workspace)
        if pool_workspace == active_workspace:
            # Only a hand-edited controller config gets here.
            raise ValueError(
                f'Pool {pool!r} records workspace {pool_name!r} in a form the '
                'jobs controller does not match. Re-create the pool.') from None
        active_name = skypilot_config.get_workspace_name(active_workspace)
        if pool_workspace in writable:
            raise ValueError(
                f'Pool {pool!r} is in workspace {pool_name!r}, not the active '
                f'workspace {active_name!r}. Switch to workspace '
                f'{pool_name!r} to use it.') from None
        raise ValueError(f'Pool {pool!r} is in workspace {pool_name!r}, which '
                         'is read-only for you.') from None


def _client_set_workspace() -> bool:
    """Whether the request named a workspace itself.

    The executor resolves an unset workspace to the user's preferred one and
    sets it as the thread-local context before the handler runs, so the
    context alone cannot tell "the client said default" from "nothing was
    said". The merged config still can: the client's override only carries
    ``active_workspace`` when it was set.
    """
    return skypilot_config.get_nested(keys=('active_workspace',),
                                      default_value=None) is not None


def _check_job_group_attachment(
    parent_job_id: Optional[int], parent_task_id: Optional[int],
    job_group_explicit: bool
) -> Tuple[Optional[int], Optional[int], Optional[int], Optional[str]]:
    """Validate, and possibly drop, a dynamic job group attachment.

    Attachments are recorded in consolidation mode only, where the
    managed-jobs state lives on the API server and the parent can be checked.
    With a remote jobs controller (OSS local API server) dynamic job groups
    are not supported: an explicit request errors, the in-job-group default
    is dropped with a log so a watcher's nested launch keeps working as a
    top-level job, as it did before.

    Returns ``(parent_job_id, parent_task_id, root_job_id, workspace)``: the
    ids to record (all None when nothing is to be recorded; the root comes
    from the parent's row, which is authoritative for the tree) and the
    workspace the launch must run in when it did not name one itself, i.e.
    the parent's (None when the request already runs in it).

    Raises:
        ValueError: parent_task_id without parent_job_id; or the parent does
            not exist, is not a job group or part of one, is no longer
            running (finished, or being cancelled), or is in a different
            workspace than the one the request named.
        exceptions.NotSupportedError: explicit attachment with a remote jobs
            controller.
    """
    if parent_job_id is None:
        if parent_task_id is not None:
            with ux_utils.print_exception_no_traceback():
                raise ValueError('parent_task_id requires parent_job_id.')
        return None, None, None, None
    if not managed_job_utils.is_consolidation_mode():
        if job_group_explicit:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.NotSupportedError(
                    'Attaching a job to a job group requires the API server '
                    'to run managed jobs in consolidation mode (a remote API '
                    'server). This server uses a separate jobs controller.')
        logger.info(f'Not attaching to job group {parent_job_id}: dynamic '
                    'job groups are not supported with a separate jobs '
                    'controller (non-consolidation mode). Launching as a '
                    'top-level job.')
        return None, None, None, None
    parent = managed_job_state.get_job_info_row(parent_job_id)
    status = managed_job_state.get_status(parent_job_id)
    if parent is None or status is None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'Cannot attach to job {parent_job_id}: no such '
                             'managed job.')
    # The target is a job group, or a job already inside one (a dynamic task
    # launching its own). A plain job's own nested launches stay top-level
    # (the controller gives its tasks no tree marker), so letting an outside
    # launch root a tree at it would leave that tree inconsistent: cancel it
    # and one child goes, the other does not.
    if not parent.is_job_group and parent.root_job_id is None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'Cannot attach to job {parent_job_id}: it is not '
                             'a job group. Pass a job group\'s id or name.')
    # Only a job that is still running accepts new tasks. A finished one
    # has nothing left to sweep them, and a cancel in flight would orphan
    # them, so both are refused rather than special-cased.
    if (status.is_terminal() or
            status == managed_job_state.ManagedJobStatus.CANCELLING):
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'Cannot attach to job {parent_job_id}: it is '
                             f'{status.value}; only a running job group '
                             'accepts new tasks.')
    # A nested launch carries no workspace of its own: the controller sets
    # the job and root ids on the task, not the workspace, so the request
    # arrives unset and resolves to the user's preferred workspace. It must
    # run where its group runs, so the parent's workspace is adopted unless
    # the request named one, in which case a mismatch is an error (same
    # rule as cancel; a row from before workspaces existed counts as the
    # default workspace, which JobInfoRow resolves).
    workspace: Optional[str] = None
    active_workspace = skypilot_config.get_active_workspace()
    if parent.workspace != active_workspace:
        if _client_set_workspace():
            parent_label = workspaces_core.workspace_label_for_caller(
                parent.workspace)
            active_name = skypilot_config.get_workspace_name(active_workspace)
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Cannot attach to job {parent_job_id}: it is in '
                    f'workspace {parent_label!r}, not the requested '
                    f'workspace {active_name!r}.')
        # The executor authorized the caller for the workspace the request
        # resolved to, not for this one. Switching workspaces is a launch
        # there, so it needs the same write access a `--workspace` launch
        # would; a group id is not a capability.
        workspaces_core.check_workspace_permission(
            common_utils.get_current_user(),
            parent.workspace,
            action=workspace_constants.WORKSPACE_ACTION_WRITE)
        workspace = parent.workspace
    return parent_job_id, parent_task_id, parent.tree_root_job_id, workspace


def _check_job_dependencies(depends_on: Optional[List[int]]) -> List[int]:
    """Validate the jobs a launch depends on; returns them deduplicated.

    Raises:
        exceptions.NotSupportedError: dependencies with a separate jobs
            controller (non-consolidation mode).
        ValueError: a dependency does not exist, is in another workspace than
            the launch, or has already ended without succeeding.
    """
    if not depends_on:
        return []
    if not managed_job_utils.is_consolidation_mode():
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                'Job dependencies require the API server to run managed jobs '
                'in consolidation mode (a remote API server). This server '
                'uses a separate jobs controller.')
    dependencies = sorted(set(depends_on))
    active_workspace = skypilot_config.get_active_workspace()
    for dependency in dependencies:
        row = managed_job_state.get_job_info_row(dependency)
        status = managed_job_state.get_status(dependency)
        if row is None or status is None:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'Cannot depend on job {dependency}: no such '
                                 'managed job.')
        if row.workspace != active_workspace:
            row_label = workspaces_core.workspace_label_for_caller(
                row.workspace)
            active_name = skypilot_config.get_workspace_name(active_workspace)
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Cannot depend on job {dependency}: it is in workspace '
                    f'{row_label!r}, not {active_name!r}.')
        if status.is_terminal():
            succeeded, outcome = managed_job_state.get_job_outcome(dependency)
            if not succeeded:
                outcome_str = outcome.value if outcome is not None else None
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(f'Cannot depend on job {dependency}: it '
                                     f'ended as {outcome_str}.')
    return dependencies


def _create_job_api_token(creator_user_id: str, job_name: Optional[str],
                          dag_uuid: str) -> Tuple[str, str]:
    """Create a service account token for a managed job with api_server_access.

    Issues a token as the original user so nested jobs have the same
    identity and permissions as the launching user.

    Returns:
        A tuple of (token_string, token_id).
    """
    # Lazy imports to avoid circular dependencies and keep import time low.
    # pylint: disable=import-outside-toplevel
    from sky.users.token_service import token_service

    token_name = (f'{managed_job_constants.MANAGED_JOB_TOKEN_NAME_PREFIX}'
                  f'{job_name or "unnamed"}-{dag_uuid[:8]}')

    token_data = token_service.create_token(
        creator_user_id=creator_user_id,
        service_account_user_id=creator_user_id,
        token_name=token_name,
        expires_in_days=managed_job_constants.MANAGED_JOB_TOKEN_TTL_DAYS)

    global_user_state.add_service_account_token(
        token_id=token_data['token_id'],
        token_name=token_name,
        token_hash=token_data['token_hash'],
        creator_user_hash=creator_user_id,
        service_account_user_id=creator_user_id,
        expires_at=token_data['expires_at'])

    return token_data['token'], token_data['token_id']


@timeline.event
@usage_lib.entrypoint
def launch(
    task: Union['sky.Task', 'sky.Dag'],
    name: Optional[str] = None,
    pool: Optional[str] = None,
    num_jobs: Optional[int] = None,
    stream_logs: bool = True,
    file_mounts_blob_id: Optional[str] = None,
    parent_job_id: Optional[int] = None,
    parent_task_id: Optional[int] = None,
    job_group_explicit: bool = False,
    depends_on: Optional[List[int]] = None,
) -> Tuple[Optional[Union[int, List[int]]], Optional[backends.ResourceHandle]]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Launches a managed job.

    Please refer to sky.cli.job_launch for documentation.

    Args:
        task: sky.Task, or sky.Dag (experimental; 1-task only) to launch as a
          managed job.
        name: Name of the managed job.
        parent_job_id: Managed job to attach this job to as a dynamic member
          (it is shown under that job and cancelled with it). None for a
          top-level job.
        parent_task_id: Task within the parent that launched this job, when
          known. Recorded for display only.
        job_group_explicit: Whether the caller asked for the attachment (as
          opposed to the in-job-group default). Only matters where
          attachments are unsupported (non-consolidation mode): explicit
          errors, automatic launches top-level.
        depends_on: Managed jobs this job waits for. It starts once all of
          them succeed, and is cancelled if any of them ends otherwise. The
          launch fails if one of them has already ended without succeeding.

    Raises:
        ValueError: cluster does not exist. Or, the entrypoint is not a valid
            chain dag. Or, a job in depends_on cannot be depended on.
        sky.exceptions.NotSupportedError: the feature is not supported.
        sky.exceptions.CachedClusterUnavailable: cached jobs controller cluster
            is unavailable

    Returns:
      job_id: Optional[int]; the job ID of the submitted job. None if the
        backend is not CloudVmRayBackend, or no job is submitted to
        the cluster.
      handle: Optional[backends.ResourceHandle]; handle to the controller VM.
        None if dryrun.
    """
    parent_job_id, parent_task_id, root_job_id, workspace = (
        _check_job_group_attachment(parent_job_id, parent_task_id,
                                    job_group_explicit))
    # A launch attaching to a group runs in the group's workspace when it
    # did not name one (see _check_job_group_attachment): the row it writes,
    # the policies and the credentials it launches with all follow.
    workspace_ctx = (skypilot_config.local_active_workspace_ctx(workspace)
                     if workspace is not None else contextlib.nullcontext())
    with workspace_ctx:
        # An attached job stays in its group's workspace, whatever the policy.
        existing_resource = None
        if parent_job_id is not None:
            # _check_job_group_attachment above already rejected a missing one.
            parent = managed_job_state.get_job_info_row(parent_job_id)
            if parent is not None:
                existing_resource = (f'parent job {parent_job_id}',
                                     parent.workspace)
        # Always apply the policy again here, even though it might have been
        # applied in the CLI. This is to ensure that we apply the policy to the
        # final DAG and get the mutated config.
        dag, mutated_user_config = admin_policy_utils.apply(
            dag_utils.convert_entrypoint_to_dag(task),
            request_name=request_names.AdminPolicyRequestName.JOBS_LAUNCH,
            existing_resource=existing_resource)
        # The rest of the launch runs in the workspace the policy routed it
        # to; only the controller snapshot gets the rest of the mutated config.
        with admin_policy_utils.use_policy_workspace(
                mutated_user_config['active_workspace']):
            dependencies = _check_job_dependencies(depends_on)
            return _launch(task,
                           dag,
                           mutated_user_config,
                           name=name,
                           pool=pool,
                           num_jobs=num_jobs,
                           stream_logs=stream_logs,
                           file_mounts_blob_id=file_mounts_blob_id,
                           parent_job_id=parent_job_id,
                           parent_task_id=parent_task_id,
                           root_job_id=root_job_id,
                           depends_on=dependencies)


def _launch(
    task: Union['sky.Task', 'sky.Dag'],
    dag: 'sky.Dag',
    mutated_user_config: config_utils.Config,
    name: Optional[str],
    pool: Optional[str],
    num_jobs: Optional[int],
    stream_logs: bool,
    file_mounts_blob_id: Optional[str],
    parent_job_id: Optional[int],
    parent_task_id: Optional[int],
    root_job_id: Optional[int],
    depends_on: List[int],
) -> Tuple[Optional[Union[int, List[int]]], Optional[backends.ResourceHandle]]:
    """``launch`` after the attachment and dependencies are resolved and the
    admin policy is applied (``dag``, ``mutated_user_config``); ids are
    recorded as-is."""
    # using hasattr instead of isinstance to avoid importing sky
    if hasattr(task, 'metadata'):
        metadata = task.metadata
    else:
        # we are a Dag, not a Task
        if len(task.tasks) == 1:
            metadata = task.tasks[0].metadata
        else:
            # doesn't make sense to have a git commit since there might be
            # different metadatas for each task
            metadata = {}

    dag_uuid = str(uuid.uuid4().hex[:4])
    managed_job_utils.check_event_callbacks_allowed(dag)
    dag.resolve_and_validate_volumes()
    if not dag.is_chain() and not dag.is_job_group():
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Only single-task, chain DAG, or Job Group is '
                             f'allowed for job_launch. Dag: {dag}')
    if dag.is_job_group() and pool is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Job Groups do not support pools. Please remove '
                             'the --pool argument when launching a job group.')
    # A remote controller checks this when the job is submitted.
    if pool is not None and managed_job_utils.is_consolidation_mode():
        refusal = serve_utils.get_pool_refusal(
            pool, skypilot_config.get_active_workspace())
        if refusal is not None:
            _raise_pool_refused(pool, *refusal)
    dag.validate()
    # Every storage the tasks name is checked here, whichever branch of
    # _upload_files_to_controller runs: without a jobs bucket the tasks go
    # to the controller as they are, and the controller constructs their
    # storage outside any request, where there is no caller to check.
    for task_ in dag.tasks:
        for storage in (task_.storage_mounts or {}).values():
            storage.check_accessible()
    if pool is None:  # A pool job launches no cluster of its own.
        clouds.Kubernetes.check_request_keeps_server_identity()
        for task_ in dag.tasks:
            clouds.Kubernetes.check_task_keeps_server_identity(task_)
    # TODO(aylei): use consolidated job controller instead of performing
    # pre-mount operations when submitting jobs.
    dag.pre_mount_volumes()

    # Optimize JobGroup before sending to controller
    # This pre-determines cloud+region for all tasks, enabling parallel launch
    if dag.is_job_group():
        dag = optimizer_lib.Optimizer.optimize_job_group(dag)
        # Apply optimized cloud/region to task resources so they persist
        # through serialization. Without this, each task would be re-optimized
        # independently on the controller, potentially ending up on different
        # infrastructure.
        # TODO(zhwu): make the optimizer aware of multiple jobs directly during
        # the re-optimization, instead of independently.
        for task_ in dag.tasks:
            if task_.best_resources is not None:
                best_cloud = task_.best_resources.cloud
                best_region = task_.best_resources.region
                if best_cloud is not None or best_region is not None:
                    override_params: Dict[str, Any] = {}
                    if best_cloud is not None:
                        override_params['cloud'] = best_cloud
                    if best_region is not None:
                        override_params['region'] = best_region
                    task_.set_resources_override(override_params)

        # Post-optimization invariant: a group that still has in-group
        # networking enabled (inter_connection unset or true) was placed
        # by the same-infra path, which pins every job to one cloud (and
        # to Kubernetes: unset degrades to False in the optimizer when
        # placed elsewhere, and explicit true only ever gets Kubernetes
        # candidates). Heterogeneous placements only arise via
        # independent placement, which always carries
        # inter_connection == False.
        if dag.inter_connection is not False:
            best_clouds = {
                str(task_.best_resources.cloud)
                for task_ in dag.tasks
                if task_.best_resources is not None and
                task_.best_resources.cloud is not None
            }
            if (len(best_clouds) > 1 or not all(cloud.lower() == 'kubernetes'
                                                for cloud in best_clouds)):
                with ux_utils.print_exception_no_traceback():
                    raise RuntimeError(
                        f'Internal error: Job Group {dag.name!r} requires '
                        'in-group networking (inter_connection is enabled), '
                        'which is only supported on a single Kubernetes '
                        'cluster, but the optimizer placed it on '
                        f'{sorted(best_clouds)}. This is likely a SkyPilot '
                        'bug; please report it at '
                        'https://github.com/skypilot-org/skypilot/issues. '
                        'Set \'inter_connection: false\' '
                        'in the job group header if the jobs do not need '
                        'to reach each other by hostname.')

    # If there is a local postgres db, when the api server tries launching on
    # the remote jobs controller it will fail. therefore, we should remove this
    # before sending the config to the jobs controller.
    # TODO(luca) there are a lot of potential problems with postgres being sent
    # to the jobs controller. for example if the postgres is whitelisted to
    # only the API server, this will then break. the simple solution to that is
    # telling the user to add the jobs controller to the postgres whitelist.
    if not managed_job_utils.is_consolidation_mode():
        db_path = mutated_user_config.get('db', None)
        if db_path is not None:
            parsed = urlparse.urlparse(db_path)
            if ((parsed.hostname == 'localhost' or
                 ipaddress.ip_address(parsed.hostname).is_loopback)):
                mutated_user_config.pop('db', None)

    user_dag_str_user_specified = dag_utils.dump_dag_to_yaml_str(
        dag, use_user_specified_yaml=True)

    dag_utils.maybe_infer_and_fill_dag_and_task_names(dag)

    task_names = set()
    priority = None
    priority_class = None
    for task_ in dag.tasks:
        if task_.name in task_names:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Task name {task_.name!r} is duplicated in the DAG. '
                    'Either change task names to be unique, or specify the DAG '
                    'name only and comment out the task names (so that they '
                    'will be auto-generated) .')
        task_names.add(task_.name)

        # Check for priority in resources
        task_priority = None
        task_priority_class = None
        if task_.resources:
            # Convert set to list to access elements by index
            resources_list = list(task_.resources)
            # Take first resource's priority as reference
            task_priority = resources_list[0].priority
            task_priority_class = resources_list[0].priority_class

            # Check all other resources have same priority
            for resource in resources_list[1:]:
                if resource.priority != task_priority:
                    with ux_utils.print_exception_no_traceback():
                        raise ValueError(
                            f'Task {task_.name!r}: All resources must have the '
                            'same priority. Found priority '
                            f'{resource.priority} but expected {task_priority}.'
                        )
                if resource.priority_class != task_priority_class:
                    with ux_utils.print_exception_no_traceback():
                        raise ValueError(
                            f'Task {task_.name!r}: All resources must have the '
                            'same priority class. Found priority class '
                            f'{resource.priority_class} but expected '
                            f'{task_priority_class!r}.')

        if task_priority is not None:
            if (priority is not None and priority != task_priority):
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        'Multiple tasks in the DAG have different priorities. '
                        'Either specify a priority in only one task, or set '
                        'the same priority for each task.')
            priority = task_priority
        if task_priority_class is not None:
            priority_class = task_priority_class

    if priority is None:
        priority = skylet_constants.DEFAULT_PRIORITY

    if (priority < skylet_constants.MIN_PRIORITY or
            priority > skylet_constants.MAX_PRIORITY):
        raise ValueError(
            f'Priority must be between {skylet_constants.MIN_PRIORITY}'
            f' and {skylet_constants.MAX_PRIORITY}, got {priority}')

    dag_utils.fill_default_config_in_dag_for_job_launch(dag)

    with rich_utils.safe_status(
            ux_utils.spinner_message('Initializing managed job')):

        # Check whether cached jobs controller cluster is accessible
        cluster_name = (
            controller_utils.Controllers.JOBS_CONTROLLER.value.cluster_name)
        if global_user_state.cluster_with_name_exists(cluster_name):
            # there is a cached jobs controller cluster
            try:
                # TODO: do something with returned status?
                _, _ = backend_utils.refresh_cluster_status_handle(
                    cluster_name=cluster_name,
                    force_refresh_statuses=set(status_lib.ClusterStatus))
            except (exceptions.ClusterOwnerIdentityMismatchError,
                    exceptions.CloudUserIdentityError,
                    exceptions.ClusterStatusFetchingError) as e:
                # we weren't able to refresh the cluster for its status.
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.CachedClusterUnavailable(
                        f'Cached jobs controller cluster '
                        f'{cluster_name} cannot be refreshed. Please check if '
                        'the cluster is accessible. If the cluster was '
                        'removed, consider removing the cluster from SkyPilot '
                        f'with:\n\n`sky down {cluster_name} --purge`\n\n'
                        f'Reason: {common_utils.format_exception(e)}')

    # Warn if file mounts may be lost during rolling update
    _warn_file_mounts_rolling_update(dag)

    # Hooks receive the submitted paths before controller staging rewrites them.
    submitted_dag = None
    if plugin_hooks.has_managed_job_submitted_hooks():
        submitted_dag = copy.deepcopy(dag)
        submitted_dag.pool = pool
    local_to_controller_file_mounts = _upload_files_to_controller(dag)
    # The job row's blob id keeps the blob from the API server's GC for the
    # job's whole life. Once staging has rewritten every source to a cloud URL,
    # recovery reads the bucket and never the blob, so do not record it.
    recorded_file_mounts_blob_id = file_mounts_blob_id
    if (file_mounts_blob_id is not None and
            not server_common.dag_requires_local_file_mounts(dag)):
        recorded_file_mounts_blob_id = None
    controller = controller_utils.Controllers.JOBS_CONTROLLER
    controller_name = controller.value.cluster_name
    prefix = managed_job_constants.JOBS_TASK_YAML_PREFIX
    controller_resources = controller_utils.get_controller_resources(
        controller=controller,
        task_resources=sum([list(t.resources) for t in dag.tasks], []))

    num_jobs = num_jobs if num_jobs is not None else 1
    # We do this assignment after applying the admin policy, so that we don't
    # need to serialize the pool name in the dag. The dag object will be
    # preserved. See sky/admin_policy.py::MutatedUserRequest::decode.
    dag.pool = pool
    job_ids = _maybe_submit_job_locally(
        prefix,
        dag,
        num_jobs,
        file_mounts_blob_id=recorded_file_mounts_blob_id,
        parent_job_id=parent_job_id,
        parent_task_id=parent_task_id,
        root_job_id=root_job_id,
        depends_on=depends_on)
    is_consolidation_mode = job_ids is not None
    if not is_consolidation_mode:
        job_ids = _submit_remotely(controller, dag, pool, num_jobs)
    assert job_ids is not None, 'job_ids is not set'
    if submitted_dag is not None:
        plugin_hooks.fire_managed_job_submitted(job_ids, submitted_dag,
                                                file_mounts_blob_id,
                                                common_utils.get_user_hash())

    # This is only needed for non-consolidation mode. For consolidation
    # mode, the controller uses the same catalog as API server.
    modified_catalogs = {} if is_consolidation_mode else (
        service_catalog_common.get_modified_catalog_file_mounts())

    # Submit the job(s).
    # Create a single set of YAML files (not per-rank)
    remote_orig_user_yaml_path = (
        f'{prefix}/{dag.name}-{dag_uuid}.original_user_yaml')
    remote_user_yaml_path = (f'{prefix}/{dag.name}-{dag_uuid}.yaml')
    remote_user_config_path = (f'{prefix}/{dag.name}-{dag_uuid}.config_yaml')
    remote_env_file_path = (f'{prefix}/{dag.name}-{dag_uuid}.env')

    with tempfile.NamedTemporaryFile(
            prefix=f'managed-dag-{dag.name}-',
            mode='w',
    ) as f, tempfile.NamedTemporaryFile(
            prefix=f'managed-user-dag-{dag.name}-',
            mode='w',
    ) as original_user_yaml_path:
        original_user_yaml_path.write(user_dag_str_user_specified)
        original_user_yaml_path.flush()

        # Set the num_jobs env variable for each task.
        for task_ in dag.tasks:
            task_.update_envs({'SKYPILOT_NUM_JOBS': str(num_jobs)})

        # Inject API server credentials for tasks with api_server_access.
        # Create a single token for the entire DAG and reuse it across all
        # tasks that need API access, rather than creating one per task.
        # Note: the API server endpoint env var is injected client-side
        # (sky/jobs/client/sdk.py) where get_server_url() returns the
        # externally reachable endpoint.
        any_api_access = any(task_.api_server_access for task_ in dag.tasks)
        inject_token = any_api_access
        if inject_token:
            sa_enabled = os.environ.get(
                skylet_constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS,
                'false').lower()
            if sa_enabled != 'true':
                logger.debug('Skipping api_server_access token injection: '
                             'service accounts not enabled on the API server.')
                inject_token = False

            user_id = os.environ.get(skylet_constants.USER_ID_ENV_VAR)
            if inject_token and user_id is None:
                logger.debug('Skipping api_server_access token injection: '
                             'cannot determine user identity.')
                inject_token = False

        if inject_token:
            assert user_id is not None
            token, token_id = _create_job_api_token(
                creator_user_id=user_id,
                job_name=dag.name,
                dag_uuid=dag_uuid,
            )

            for task_ in dag.tasks:
                if task_.api_server_access:
                    task_._secrets[  # pylint: disable=protected-access
                        skylet_constants.
                        SERVICE_ACCOUNT_TOKEN_ENV_VAR] = _SecretStr(token)

            # Store the token ID so it can be cleaned up when the
            # job completes.
            for job_id in job_ids:
                managed_job_state.set_api_access_token_id(job_id, token_id)

        dag_utils.dump_dag_to_yaml(dag, f.name)

        vars_to_fill: Dict[str, Any] = {
            'remote_original_user_yaml_path': remote_orig_user_yaml_path,
            'original_user_dag_path': original_user_yaml_path.name,
            'remote_user_yaml_path': remote_user_yaml_path,
            'user_yaml_path': f.name,
            'local_to_controller_file_mounts':
                (local_to_controller_file_mounts),
            'jobs_controller': controller_name,
            'dag_name': dag.name,
            'remote_user_config_path': remote_user_config_path,
            'remote_env_file_path': remote_env_file_path,
            'modified_catalogs': modified_catalogs,
            'priority': priority,
            'priority_class': priority_class,
            'is_consolidation_mode': is_consolidation_mode,
            'jobs_scheduler_python_cmd':
                (shlex.quote(sys.executable)
                 if is_consolidation_mode else skylet_constants.SKY_PYTHON_CMD),
            'pool': pool,
            'job_controller_indicator_file':
                managed_job_constants.JOB_CONTROLLER_INDICATOR_FILE,
            'num_jobs': num_jobs,
            **controller_utils.shared_controller_vars_to_fill(
                controller,
                remote_user_config_path=remote_user_config_path,
                # TODO(aylei): the mutated config will not be updated
                # afterwards without recreate the controller. Need to
                # revisit this.
                local_user_config=mutated_user_config,
            ),
        }

        yaml_path = os.path.join(
            managed_job_constants.JOBS_CONTROLLER_YAML_PREFIX,
            f'{name}-{dag_uuid}.yaml')

        # Launch with the api server's user hash, so that sky status does
        # not show the owner of the controller as whatever user launched
        # it first.
        with common.with_server_user():
            # Always launch the controller in the default workspace.
            with skypilot_config.local_active_workspace_ctx(
                    skylet_constants.SKYPILOT_DEFAULT_WORKSPACE):
                job_controller_postfix = (' from jobs controller'
                                          if not is_consolidation_mode else '')
                managed_jobs_str = 'managed job'

                job_ids_str = _job_ids_to_str(job_ids)
                vars_to_fill['job_ids'] = job_ids
                # Create job_id_to_rank dictionary by sorting job IDs and
                # assigning ranks.
                sorted_job_ids = sorted(job_ids)
                job_id_to_rank = {
                    str(job_id): rank
                    for rank, job_id in enumerate(sorted_job_ids)
                }
                vars_to_fill['job_id_to_rank'] = job_id_to_rank
                if num_jobs is not None and num_jobs > 1:
                    managed_jobs_str = (
                        f'{num_jobs} managed jobs {job_ids_str}')
                logger.info(
                    f'{colorama.Fore.YELLOW}'
                    f'Launching {managed_jobs_str} {dag.name!r}'
                    f'{job_controller_postfix}...{colorama.Style.RESET_ALL}')

                common_utils.fill_template(
                    managed_job_constants.JOBS_CONTROLLER_TEMPLATE,
                    vars_to_fill,
                    output_path=yaml_path)
                logger.debug(f'Wrote controller yaml to path: {yaml_path}')
                controller_task = task_lib.Task.from_yaml(yaml_path)
                controller_task.set_resources(controller_resources)
                controller_task.managed_job_dag = dag
                # pylint: disable=protected-access
                controller_task._metadata = metadata

                # TODO(zhwu): the buckets need to be correctly handled for
                # a specific workspace. For example, if a job is launched in
                # workspace A, but the controller is in workspace B, the
                # intermediate bucket and newly created bucket should be in
                # workspace A.
                if is_consolidation_mode:
                    return _consolidated_launch(controller, controller_task,
                                                job_ids)
                else:
                    # TODO(lloyd-brown) The cluster should already be launched
                    # here so we should just be able to use exec, but we need
                    # to work through the logic and make sure there is no issue
                    # with say file mounts.

                    # Job controller is not placed in kueue, as the
                    # controller pod is considered a "system" pod
                    # and is not subject to queue limits or preemption.
                    with skypilot_config.remove_queue_name_from_config():
                        result = execution.launch(
                            task=controller_task,
                            cluster_name=controller_name,
                            stream_logs=stream_logs,
                            retry_until_up=True,
                            fast=True,
                            _request_name=request_names.AdminPolicyRequestName.
                            JOBS_LAUNCH_CONTROLLER,
                            _disable_controller_check=True)
                        return job_ids, result[1]


def queue_from_kubernetes_pod(
        pod_name: str,
        context: Optional[str] = None,
        skip_finished: bool = False) -> List[Dict[str, Any]]:
    """Gets the jobs queue from a specific controller pod.

    Args:
        pod_name (str): The name of the controller pod to query for jobs.
        context (Optional[str]): The Kubernetes context to use. If None, the
            current context is used.
        skip_finished (bool): If True, does not return finished jobs.

    Returns:
        [
            {
                'job_id': int,
                'job_name': str,
                'resources': str,
                'submitted_at': (float) timestamp of submission,
                'end_at': (float) timestamp of end,
                'duration': (float) duration in seconds,
                'recovery_count': (int) Number of retries,
                'status': (sky.jobs.ManagedJobStatus) of the job,
                'cluster_resources': (str) resources of the cluster,
                'region': (str) region of the cluster,
            }
        ]

    Raises:
        RuntimeError: If there's an error fetching the managed jobs.
    """
    # Create dummy cluster info to get the command runner.
    provider_config = {'context': context}
    instances = {
        pod_name: [
            provision_common.InstanceInfo(instance_id=pod_name,
                                          internal_ip='',
                                          external_ip='',
                                          tags={})
        ]
    }  # Internal IP is not required for Kubernetes
    cluster_info = provision_common.ClusterInfo(provider_name='kubernetes',
                                                head_instance_id=pod_name,
                                                provider_config=provider_config,
                                                instances=instances)
    managed_jobs_runner = provision_lib.get_command_runners(
        'kubernetes', cluster_info)[0]

    code = managed_job_utils.ManagedJobCodeGen.get_job_table(
        skip_finished=skip_finished,
        fields=_MANAGED_JOB_FIELDS_FOR_QUEUE_KUBERNETES)
    returncode, job_table_payload, stderr = managed_jobs_runner.run(
        code,
        require_outputs=True,
        separate_stderr=True,
        stream_logs=False,
    )
    try:
        subprocess_utils.handle_returncode(returncode,
                                           code,
                                           'Failed to fetch managed jobs',
                                           job_table_payload + stderr,
                                           stream_logs=False)
    except exceptions.CommandError as e:
        raise RuntimeError(str(e)) from e

    jobs, _, result_type, _, _, _ = managed_job_utils.load_managed_job_queue(
        job_table_payload)

    if result_type == managed_job_utils.ManagedJobQueueResultType.DICT:
        return jobs

    # Backward compatibility for old jobs controller without filtering
    # TODO(hailong): remove this after 0.12.0
    if skip_finished:
        # Filter out the finished jobs. If a multi-task job is partially
        # finished, we will include all its tasks.
        non_finished_tasks = list(
            filter(lambda job: not job['status'].is_terminal(), jobs))
        non_finished_job_ids = {job['job_id'] for job in non_finished_tasks}
        jobs = list(
            filter(lambda job: job['job_id'] in non_finished_job_ids, jobs))
    return jobs


def _maybe_restart_controller(
        refresh: bool, stopped_message: str, spinner_message: str
) -> 'cloud_vm_ray_backend.CloudVmRayResourceHandle':
    """Restart controller if refresh is True and it is stopped."""
    jobs_controller_type = controller_utils.Controllers.JOBS_CONTROLLER
    if refresh:
        stopped_message = ''
    try:
        handle = backend_utils.is_controller_accessible(
            controller=jobs_controller_type, stopped_message=stopped_message)
    except exceptions.ClusterNotUpError as e:
        if not refresh:
            raise
        handle = None
        controller_status = e.cluster_status

    if handle is not None:
        return handle

    logger.info(f'{colorama.Fore.YELLOW}'
                f'Restarting {jobs_controller_type.value.name}...'
                f'{colorama.Style.RESET_ALL}')

    rich_utils.force_update_status(
        ux_utils.spinner_message(f'{spinner_message} - restarting '
                                 'controller'))
    with skypilot_config.local_active_workspace_ctx(
            skylet_constants.SKYPILOT_DEFAULT_WORKSPACE):
        global_user_state.add_cluster_event(
            jobs_controller_type.value.cluster_name,
            status_lib.ClusterStatus.INIT, 'Jobs controller restarted.',
            global_user_state.ClusterEventType.STATUS_CHANGE)
        # Job controller is not placed in kueue, as the controller pod is
        # considered a "system" pod and is not subject to queue limits or
        # preemption.
        with skypilot_config.remove_queue_name_from_config():
            handle = core.start(
                cluster_name=jobs_controller_type.value.cluster_name)

    controller_status = status_lib.ClusterStatus.UP
    rich_utils.force_update_status(ux_utils.spinner_message(spinner_message))

    assert handle is not None, (controller_status, refresh)
    return handle


# For backwards compatibility
# TODO(lloyd): Remove before 0.13.0.
@usage_lib.entrypoint
def queue(refresh: bool,
          skip_finished: bool = False,
          all_users: bool = False,
          job_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Gets statuses of managed jobs.

    Please refer to sky.cli.job_queue for documentation.

    Returns:
        [
            {
                'job_id': int,
                'job_name': str,
                'resources': str,
                'submitted_at': (float) timestamp of submission,
                'end_at': (float) timestamp of end,
                'job_duration': (float) duration in seconds,
                'recovery_count': (int) Number of retries,
                'status': (sky.jobs.ManagedJobStatus) of the job,
                'cluster_resources': (str) resources of the cluster,
                'region': (str) region of the cluster,
                'user_name': (Optional[str]) job creator's user name,
                'user_hash': (str) job creator's user hash,
                'task_id': (int), set to 0 (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                'task_name': (str), same as job_name (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
            }
        ]
    Raises:
        sky.exceptions.ClusterNotUpError: the jobs controller is not up or
            does not exist.
        RuntimeError: if failed to get the managed jobs with ssh.
    """
    # The deprecated v1 queue body cannot request specific fields, so default
    # to the lightweight field set to avoid returning heavy fields (e.g. the
    # task YAML) for every job, which is expensive with many jobs.
    jobs, _, _, _, _ = queue_v2(
        refresh,
        skip_finished,
        all_users,
        job_ids,
        fields=list(managed_job_constants.DEFAULT_MANAGED_JOB_FIELDS),
        include_counts=False)

    return jobs


@usage_lib.entrypoint
def queue_v2_api(
    refresh: bool,
    skip_finished: bool = False,
    all_users: bool = False,
    job_ids: Optional[List[int]] = None,
    user_match: Optional[str] = None,
    workspace_match: Optional[str] = None,
    name_match: Optional[str] = None,
    pool_match: Optional[str] = None,
    infra_match: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    statuses: Optional[List[str]] = None,
    fields: Optional[List[str]] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    submitted_after: Optional[float] = None,
    submitted_before: Optional[float] = None,
    include_tree: bool = False,
    after_job_id: Optional[int] = None,
    include_counts: bool = True,
) -> Tuple[List[responses.ManagedJobRecord], Optional[int], Optional[Dict[
        str, int]], Optional[int], Optional[List[str]]]:
    """Gets statuses of managed jobs and parse the
    jobs to responses.ManagedJobRecord."""
    jobs, total, status_counts, total_no_filter, infra_options = queue_v2(
        refresh=refresh,
        skip_finished=skip_finished,
        all_users=all_users,
        job_ids=job_ids,
        include_tree=include_tree,
        user_match=user_match,
        workspace_match=workspace_match,
        name_match=name_match,
        pool_match=pool_match,
        infra_match=infra_match,
        page=page,
        limit=limit,
        after_job_id=after_job_id,
        statuses=statuses,
        fields=fields,
        sort_by=sort_by,
        sort_order=sort_order,
        submitted_after=submitted_after,
        submitted_before=submitted_before,
        include_counts=include_counts)
    if fields:
        # The queue records carry every known column (None for the ones the
        # query didn't select). Callers that pass ``fields`` have declared
        # exactly what they read, so drop the other keys here; the response
        # encoder's exclude_unset then leaves them out of the payload
        # entirely. On wide job tables the key/None overhead otherwise
        # dominates the response size (~1.4KB per job — tens of MB at tens
        # of thousands of jobs). ``job_id``, ``task_id`` and ``status`` are
        # always kept: the server force-selects them (see _update_fields)
        # and clients key records on them.
        keep = set(fields) | {'job_id', 'task_id', 'status'}
        jobs = [{k: v for k, v in job.items() if k in keep} for job in jobs]
    workspaces = skypilot_config.get_nested(('workspaces',), {})
    for job in jobs:
        if job.get('workspace') is not None:
            job['workspace_name'] = skypilot_config.get_workspace_name(
                job['workspace'], workspaces)
    return ([responses.ManagedJobRecord(**job) for job in jobs], total,
            status_counts, total_no_filter, infra_options)


@metrics_lib.time_me
def queue_v2(
    refresh: bool,
    skip_finished: bool = False,
    all_users: bool = False,
    job_ids: Optional[List[int]] = None,
    user_match: Optional[str] = None,
    workspace_match: Optional[str] = None,
    name_match: Optional[str] = None,
    pool_match: Optional[str] = None,
    infra_match: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    statuses: Optional[List[str]] = None,
    fields: Optional[List[str]] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    submitted_after: Optional[float] = None,
    submitted_before: Optional[float] = None,
    include_tree: bool = False,
    after_job_id: Optional[int] = None,
    include_counts: bool = True,
) -> Tuple[List[Dict[str, Any]], Optional[int], Optional[Dict[str, int]],
           Optional[int], Optional[List[str]]]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Gets statuses of managed jobs with filtering.

    Please refer to sky.cli.job_queue for documentation.

    Returns:
        jobs: List[Dict[str, Any]]
            [
                {
                    'job_id': int,
                    'job_name': str,
                    'resources': str,
                    'submitted_at': (float) timestamp of submission,
                    'end_at': (float) timestamp of end,
                    'job_duration': (float) duration in seconds,
                    'recovery_count': (int) Number of retries,
                    'status': (sky.jobs.ManagedJobStatus) of the job,
                    'cluster_resources': (str) resources of the cluster,
                    'region': (str) region of the cluster,
                    'user_name': (Optional[str]) job creator's user name,
                    'user_hash': (str) job creator's user hash,
                    'task_id': (int), set to 0 (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                    'task_name': (str), same as job_name (except in pipelines, which may have multiple tasks), # pylint: disable=line-too-long
                }
            ]
        total: int, total number of jobs after filter
        status_counts: Dict[str, int], status counts after filter
        total_no_filter: int, total number of jobs before filter
        infra_options: List[str], the distinct `--infra` specs the other
            filters select, for the dashboard's Infra filter to offer. Empty
            when the jobs controller predates the field, which is not an
            error: the caller falls back to the rows it has.
        Without include_counts, total, status_counts, total_no_filter and
        infra_options are not computed and may be None.
    Raises:
        sky.exceptions.ClusterNotUpError: the jobs controller is not up or
            does not exist.
        RuntimeError: if failed to get the managed jobs with ssh.
    """
    if infra_match is not None:
        # Parse here so a malformed spec is rejected against the input the
        # caller typed, rather than surfacing from the controller wrapped in a
        # remote traceback. The parsed value is discarded: the controller
        # filters on the spec itself.
        infra_utils.InfraInfo.from_str(infra_match)
    managed_job_utils.check_queue_cursor(after_job_id, page, limit, sort_by)
    if limit is not None:
        if limit < 1:
            raise ValueError(f'Limit must be at least 1, got {limit}')
        if page is None:
            page = 1
        if page < 1:
            raise ValueError(f'Page must be at least 1, got {page}')
    else:
        if page is not None:
            raise ValueError('Limit must be specified when page is specified')

    if include_tree:
        # The tree lookup takes job ids and nothing else. Whether a filter
        # should test the named jobs, their roots, or every row of the tree
        # is undecided, so the combination is refused rather than
        # answered one way. Visibility (workspace access, all_users) still
        # applies; it is not a filter the caller chose.
        if job_ids is None:
            raise ValueError('include_tree requires job_ids.')
        if page is not None or limit is not None:
            raise ValueError('include_tree cannot be combined with pagination.')
        extras = {
            'skip_finished': skip_finished or None,
            'user_match': user_match,
            'workspace_match': workspace_match,
            'name_match': name_match,
            'pool_match': pool_match,
            'infra_match': infra_match,
            'statuses': statuses,
            'submitted_after': submitted_after,
            'submitted_before': submitted_before,
        }
        given = sorted(k for k, v in extras.items() if v is not None)
        if given:
            raise ValueError('include_tree cannot be combined with filters; '
                             f'got {", ".join(given)}.')
    with metrics_lib.time_it('jobs.queue.restart_controller', group='jobs'):
        handle = _maybe_restart_controller(refresh,
                                           stopped_message='No in-progress '
                                           'managed jobs.',
                                           spinner_message='Checking '
                                           'managed jobs')
    backend = backend_utils.get_backend_from_handle(handle)
    assert isinstance(backend, backends.CloudVmRayBackend)
    no_jobs: Tuple[List[Dict[str, Any]], Optional[int],
                   Optional[Dict[str, int]], Optional[int],
                   Optional[List[str]]] = (([], 0, {}, 0,
                                            []) if include_counts else
                                           ([], None, None, None, None))

    user_hashes: Optional[List[Optional[str]]] = None
    show_jobs_without_user_hash = False
    if not all_users:
        user_hashes = [common_utils.get_user_hash()]
        # For backwards compatibility, we show jobs that do not have a
        # user_hash. TODO(cooperc): Remove before 0.12.0.
        user_hashes.append(None)
        show_jobs_without_user_hash = True
    elif user_match is not None:
        users = global_user_state.get_user_by_name_match(user_match)
        if not users:
            return no_jobs
        user_hashes = [user.id for user in users]

    # Visibility, not usability: read-only workspaces' jobs must be listed. See
    # the same call in backend_utils for clusters.
    accessible_workspaces = list(
        workspaces_core.get_accessible_workspace_names(
            action=workspace_constants.WORKSPACE_ACTION_READ))
    if workspace_match is not None:
        # The filter is typed against workspace names, while the controller
        # stores ids.
        accessible_workspaces = workspaces_core.filter_workspace_ids_by_name(
            accessible_workspaces, workspace_match)
        workspace_match = None
        # Controllers older than MANAGED_JOBS_VERSION 12 read an empty list as
        # no workspace filter at all.
        if not accessible_workspaces:
            return no_jobs

    if handle.is_grpc_enabled_with_flag:
        try:
            # The controller may be older than this server (it only picks up
            # new skylet code on the next launch). When the request names a
            # field some controller versions lack, ask its version first and
            # drop the fields it does not know, or it rejects the whole
            # request. Skipped otherwise: one round trip, not two.
            if managed_job_utils.queue_fields_need_controller_version(fields):
                version_response = backend_utils.invoke_skylet_with_retries(
                    lambda: cloud_vm_ray_backend.SkyletClient(
                        handle.get_grpc_channel(
                        )).get_managed_job_controller_version(
                            managed_jobsv1_pb2.GetVersionRequest()))
                fields = managed_job_utils.fields_for_controller(
                    fields, version_response.controller_version)
            request = managed_jobsv1_pb2.GetJobTableRequest(
                skip_finished=skip_finished,
                accessible_workspaces=(managed_jobsv1_pb2.Workspaces(
                    workspaces=accessible_workspaces)),
                job_ids=managed_jobsv1_pb2.JobIds(
                    ids=job_ids) if job_ids is not None else None,
                include_tree=include_tree,
                workspace_match=workspace_match,
                name_match=name_match,
                pool_match=pool_match,
                infra_match=infra_match,
                page=page,
                limit=limit,
                after_job_id=after_job_id,
                include_counts=include_counts,
                # Remove None from user_hashes, as the gRPC server uses the
                # show_jobs_without_user_hash flag instead.
                user_hashes=managed_jobsv1_pb2.UserHashes(hashes=[
                    user_hash for user_hash in user_hashes
                    if user_hash is not None
                ]) if user_hashes is not None else None,
                statuses=managed_jobsv1_pb2.Statuses(
                    statuses=statuses) if statuses is not None else None,
                fields=managed_jobsv1_pb2.Fields(
                    fields=fields) if fields is not None else None,
                show_jobs_without_user_hash=show_jobs_without_user_hash,
                sort_by=sort_by,
                sort_order=sort_order,
                submitted_after=submitted_after,
                submitted_before=submitted_before,
            )
            response = backend_utils.invoke_skylet_with_retries(
                lambda: cloud_vm_ray_backend.SkyletClient(
                    handle.get_grpc_channel()).get_managed_job_table(request))
            if infra_match is not None and not response.infra_match_applied:
                # A field an old server does not know is dropped silently, and
                # the rows it returns are on every infra. Refuse the answer
                # rather than pass it off as filtered.
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.NotSupportedError(
                        managed_job_utils.INFRA_FILTER_UNSUPPORTED_MESSAGE)
            if include_tree and not response.include_tree_applied:
                # Same for include_tree: an old controller ignores the field
                # and returns only the requested jobs' rows.
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.NotSupportedError(
                        managed_job_utils.INCLUDE_TREE_UNSUPPORTED_MESSAGE)
            if after_job_id is not None and not response.after_job_id_applied:
                # Same for the cursor: an old controller returns the first
                # page again.
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.QueueCursorNotSupportedError(
                        managed_job_utils.QUEUE_CURSOR_UNSUPPORTED_MESSAGE)
            jobs = managed_job_utils.decode_managed_job_protos(response.jobs)
            if not include_counts:
                # The response holds zeros for the counts it did not compute.
                return jobs, None, None, None, None
            return (jobs, response.total, dict(response.status_counts),
                    response.total_no_filter, list(response.infra_options))
        except exceptions.SkyletMethodNotImplementedError:
            pass

    runner = managed_job_runner.current()
    # A runner registered by a plugin may predate `include_tree`. Passing the
    # keyword to it would raise TypeError on every queue request, not only the
    # ones asking for a tree. Pass the keyword only to a runner that takes it.
    # If the runner does not take it and a tree was asked for, refuse the
    # request the way an old controller does.
    # Only consolidation mode records dependencies, and a separate jobs
    # controller may be too old to know the field.
    if (fields is not None and 'depends_on' in fields and
            not managed_job_utils.is_consolidation_mode()):
        fields = [field for field in fields if field != 'depends_on']
    protocol_kwargs: Dict[str, Any] = {}
    if _runner_accepts(runner.fetch_managed_job_table, 'include_tree'):
        protocol_kwargs['include_tree'] = include_tree
    elif include_tree:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                managed_job_utils.INCLUDE_TREE_UNSUPPORTED_MESSAGE)
    # Same for the cursor.
    if _runner_accepts(runner.fetch_managed_job_table, 'after_job_id'):
        protocol_kwargs['after_job_id'] = after_job_id
    elif after_job_id is not None:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.QueueCursorNotSupportedError(
                managed_job_utils.QUEUE_CURSOR_UNSUPPORTED_MESSAGE)
    # A runner that predates include_counts computes the counts anyway.
    if _runner_accepts(runner.fetch_managed_job_table, 'include_counts'):
        protocol_kwargs['include_counts'] = include_counts
    fetched = runner.fetch_managed_job_table(
        handle=handle,
        backend=backend,
        skip_finished=skip_finished,
        accessible_workspaces=accessible_workspaces,
        job_ids=job_ids,
        workspace_match=workspace_match,
        name_match=name_match,
        pool_match=pool_match,
        infra_match=infra_match,
        page=page,
        limit=limit,
        user_hashes=user_hashes,
        statuses=statuses,
        fields=fields,
        sort_by=sort_by,
        sort_order=sort_order,
        submitted_after=submitted_after,
        submitted_before=submitted_before,
        **protocol_kwargs,
    )
    # A runner registered out of tree may still be on the five-value signature
    # that predates the infra options. That costs the dashboard its option list
    # -- it falls back to the rows it has -- and nothing else, so take it
    # rather than fail the whole queue.
    infra_options: Optional[List[str]] = []
    if len(fetched) == 5:
        jobs, total, result_type, total_no_filter, status_counts = fetched
    else:
        (jobs, total, result_type, total_no_filter, status_counts,
         infra_options) = fetched

    if result_type == managed_job_utils.ManagedJobQueueResultType.DICT:
        return jobs, total, status_counts, total_no_filter, infra_options

    # Backward compatibility for old jobs controller without filtering
    # TODO(hailong): remove this after 0.12.0
    with metrics_lib.time_it('jobs.queue.filter_and_process', group='jobs'):
        if not all_users:

            def user_hash_matches_or_missing(job: Dict[str, Any]) -> bool:
                user_hash = job.get('user_hash', None)
                if user_hash is None:
                    # For backwards compatibility, we show jobs that do not have
                    # a user_hash. TODO(cooperc): Remove before 0.12.0.
                    return True
                return user_hash == common_utils.get_user_hash()

            jobs = list(filter(user_hash_matches_or_missing, jobs))

        jobs = list(
            filter(
                lambda job: job.get('workspace', skylet_constants.
                                    SKYPILOT_DEFAULT_WORKSPACE) in
                accessible_workspaces, jobs))

        if skip_finished:
            # Filter out the finished jobs. If a multi-task job is partially
            # finished, we will include all its tasks.
            non_finished_tasks = list(
                filter(lambda job: not job['status'].is_terminal(), jobs))
            non_finished_job_ids = {job['job_id'] for job in non_finished_tasks}
            jobs = list(
                filter(lambda job: job['job_id'] in non_finished_job_ids, jobs))

        if job_ids:
            jobs = [job for job in jobs if job['job_id'] in job_ids]

        filtered_jobs, total, status_counts = managed_job_utils.filter_jobs(
            jobs,
            workspace_match,
            name_match,
            pool_match,
            page=page,
            limit=limit,
            user_match=user_match,
            enable_user_match=True,
            statuses=statuses,
        )
    # A LIST payload comes from a controller that filters nothing itself, so
    # it carries no option list either; the caller falls back to its rows.
    return filtered_jobs, total, status_counts, total_no_filter, infra_options


# Matches a generated restart suffix, e.g. the '-rerun-1a2b3c' in
# 'train-rerun-1a2b3c', so restarting a restart does not stack suffixes.
_RERUN_SUFFIX_RE = re.compile(r'-rerun-[0-9a-f]{6}$')


def _generate_rerun_name(original_name: str) -> str:
    """Returns '<original-name>-rerun-<random hex>' for a restarted job.

    The random suffix keeps concurrent restarts of the same job from picking
    the same name, so outputs keyed on the job name never collide.
    """
    base = _RERUN_SUFFIX_RE.sub('', original_name)
    return f'{base}-rerun-{uuid.uuid4().hex[:6]}'


def _resolve_job_to_restart(
        job_id: Optional[int],
        job_name: Optional[str]) -> List[responses.ManagedJobRecord]:
    """Returns the task records of the single job named by id or name."""
    # Metadata only: the job's spec, which holds its secrets, is read
    # separately by _get_job_spec() and never goes through the queue.
    fields = [
        'job_id', 'task_id', 'job_name', 'status', 'pool', 'workspace',
        'user_hash'
    ]
    if job_id is not None:
        # All users: the caller may restart a job they can see but did not
        # submit (the dashboard lists every user's jobs). Workspace access is
        # still enforced by the queue. refresh=True starts a stopped jobs
        # controller, as `sky jobs launch` does.
        records, _, _, _, _ = queue_v2_api(refresh=True,
                                           all_users=True,
                                           job_ids=[job_id],
                                           fields=fields)
        if not records:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'Managed job {job_id} not found.')
        return records
    assert job_name is not None
    # By name, only the caller's own jobs: another user's job of the same
    # name must not be picked, nor make the name ambiguous.
    records, _, _, _, _ = queue_v2_api(refresh=True,
                                       all_users=False,
                                       name_match=job_name,
                                       fields=fields)
    # name_match is a substring match; restart needs the exact name.
    records = [r for r in records if r.job_name == job_name]
    job_ids = sorted({r.job_id for r in records if r.job_id is not None})
    if not job_ids:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'Managed job {job_name!r} not found.')
    if len(job_ids) > 1:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                f'Multiple managed jobs are named {job_name!r} (IDs: '
                f'{", ".join(map(str, job_ids))}). Restart one by ID instead.')
    return [r for r in records if r.job_id == job_ids[0]]


def _get_job_spec(job_id: int) -> Optional[str]:
    """Returns the DAG YAML a managed job was submitted with, or None.

    The spec holds the job's secrets, so it is read here, for one job, and
    never exposed through the queue. The caller must already have resolved
    the job through the queue, which enforces workspace access.
    """
    if managed_job_utils.is_consolidation_mode():
        return file_content_utils.get_job_dag_content(job_id)

    # The controller is up: _resolve_job_to_restart() started it if needed.
    handle = _maybe_restart_controller(refresh=True,
                                       stopped_message='',
                                       spinner_message='Reading job spec')
    if handle.is_grpc_enabled_with_flag:
        try:
            response = backend_utils.invoke_skylet_with_retries(
                lambda: cloud_vm_ray_backend.SkyletClient(
                    handle.get_grpc_channel()).get_managed_job_spec(
                        managed_jobsv1_pb2.GetJobSpecRequest(job_id=job_id)))
            return (response.dag_yaml
                    if response.HasField('dag_yaml') else None)
        except exceptions.SkyletMethodNotImplementedError:
            # A controller older than this server has no GetJobSpec yet; it
            # picks up new skylet code on its next launch. Read the spec with
            # generated code instead.
            pass

    backend = backend_utils.get_backend_from_handle(handle)
    assert isinstance(backend, backends.CloudVmRayBackend)
    code = managed_job_utils.ManagedJobCodeGen.get_job_spec(job_id)
    returncode, stdout, stderr = backend.run_on_head(handle,
                                                     code,
                                                     require_outputs=True,
                                                     stream_logs=False,
                                                     separate_stderr=True)
    if returncode != 0:
        logger.debug(f'Failed to read the spec of managed job {job_id}: '
                     f'{stderr}')
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                'The jobs controller runs a SkyPilot version that cannot read '
                f'the spec of managed job {job_id}. It is upgraded on the next '
                '`sky jobs launch`; retry the restart after that.')
    return message_utils.decode_payload(stdout)


def _assert_restartable(dag: 'sky.Dag', job_id: int) -> None:
    """Rejects jobs whose local files can no longer be re-mounted.

    A restart re-submits the compiled DAG. A local workdir or local
    file_mounts were copied for that one run, and the copy is removed when
    the job finishes, so the DAG points at files that are gone:

    - Uploaded to cloud storage (a temporary bucket, or a per-run path under
      `jobs.bucket`): a non-persistent storage mount.
    - Staged on a separate jobs controller when no storage cloud is enabled
      (two-hop): a file mount from a controller path.
    - Kept on the API server in consolidation mode: a local workdir or file
      mount from the uploaded blob, which is reclaimed once the job is done.

    Jobs that use a git workdir, cloud bucket file mounts or persistent
    storage restart cleanly.
    """
    for task in dag.tasks:
        staged = []
        if isinstance(task.workdir, str):
            staged.append('the workdir')
        staged += [
            repr(dst)
            for dst, src in (task.file_mounts or {}).items()
            if not data_utils.is_cloud_store_url(src)
        ]
        staged += [
            repr(dst)
            for dst, storage in (task.storage_mounts or {}).items()
            if storage is not None and not storage.persistent
        ]
        if staged:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.NotSupportedError(
                    f'Managed job {job_id} cannot be restarted: its local '
                    f'files (mounted at {", ".join(staged)}) were copied for '
                    'that run only and removed when it finished. Restart '
                    'works for jobs that use a git workdir, cloud bucket file '
                    'mounts or persistent storage. Launch the job again from '
                    'its source directory with `sky jobs launch`.')


def _resources_override_from_wire(
        resources_override: Dict[str, Any]) -> Dict[str, Any]:
    """Turns a JSON resources override back into Resources.copy() kwargs."""
    override = dict(resources_override)
    if override.get('cloud') is not None:
        override['cloud'] = registry.CLOUD_REGISTRY.from_str(override['cloud'])
    if override.get('ports') is not None:
        override['ports'] = tuple(override['ports'])
    return override


@usage_lib.entrypoint
def restart(
    job_id: Optional[int] = None,
    job_name: Optional[str] = None,
    name: Optional[str] = None,
    pool: Optional[str] = None,
    resources_override: Optional[Dict[str, Any]] = None,
    env_overrides: Optional[List[Tuple[str, str]]] = None,
    secrets_overrides: Optional[List[Tuple[str, str]]] = None,
    num_nodes: Optional[int] = None,
) -> Tuple[Optional[Union[int, List[int]]], Optional[backends.ResourceHandle]]:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Launches a finished managed job again, as a new managed job.

    Behaves like running `sky jobs launch` again with the job's YAML and
    flags: the stored spec goes through launch() as a new job, with the same
    admin policy, permission checks and validation. A git workdir is cloned
    at the ref the job named (a branch resolves to its current head, as on
    a new launch). Overrides are applied on top, as for `sky jobs launch`.
    Jobs whose local workdir or file mounts were uploaded for that run
    cannot be restarted: the upload is removed when the job finishes.

    Like `sky jobs cancel`, it needs write access to the workspace the job
    ran in, also when the new job goes to another workspace. A job with
    secrets can only be restarted by its owner. Envs are not secret: they
    are carried over for whoever restarts the job, so put credentials in
    secrets. A member of a job group is restarted on its own, as a
    standalone job.

    Args:
        job_id: ID of the managed job to restart. Exactly one of job_id and
            job_name must be set.
        job_name: Name of the managed job to restart; must match one job.
        name: Name of the new job. Defaults to
            ``<original-name>-rerun-<random suffix>``.
        pool: Pool to submit to. Defaults to the original job's pool.
        resources_override: Resource fields to override, as accepted by
            ``Resources.copy()`` (with ``cloud`` as a string). Single-task
            jobs only.
        env_overrides: Environment variables to set on every task.
        secrets_overrides: Secrets to set on every task.
        num_nodes: Number of nodes for the task. Single-task jobs only.

    Returns:
        Same as :func:`launch`: the new job ID(s) and the controller handle.

    Raises:
        ValueError: the job does not exist, is ambiguous, is not finished, or
            an override does not apply to it.
        sky.exceptions.NotSupportedError: the job cannot be restarted.
    """
    if (job_id is None) == (job_name is None):
        raise ValueError('Specify exactly one of job_id and job_name.')
    records = _resolve_job_to_restart(job_id, job_name)
    job_id = records[0].job_id
    assert job_id is not None

    # Every task must be done: restarting a job that still runs would leave
    # two copies running side by side.
    for record in records:
        status = record.status
        if isinstance(status, str):
            status = managed_job_state.ManagedJobStatus(status)
        if status is None or not status.is_terminal():
            status_str = status.value if status is not None else 'unknown'
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Managed job {job_id} is still {status_str}. Only '
                    'finished jobs can be restarted; cancel it first with '
                    f'`sky jobs cancel {job_id}`.')

    # Acting on a job needs write access to the workspace it ran in, as
    # `sky jobs cancel` does; seeing it (read access) is not enough. This holds
    # with `--workspace` too: the executor only authorized the workspace the
    # new job goes to. Checked before the spec, with its envs, is read.
    original_workspace = (records[0].workspace or
                          skylet_constants.SKYPILOT_DEFAULT_WORKSPACE)
    if original_workspace != skypilot_config.get_active_workspace():
        label = workspaces_core.workspace_label_for_caller(original_workspace)
        try:
            workspaces_core.check_workspace_permission(
                common_utils.get_current_user(),
                original_workspace,
                action=workspace_constants.WORKSPACE_ACTION_WRITE,
                workspace_ref=label)
        except exceptions.PermissionDeniedError as e:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.PermissionDeniedError(
                    f'Managed job {job_id} ran in workspace {label!r}. '
                    'Restarting it needs write access to that workspace, as '
                    f'cancelling it does: {e}') from e

    dag_yaml = _get_job_spec(job_id)
    if not dag_yaml:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.NotSupportedError(
                f'The spec of managed job {job_id} is not available, so it '
                'cannot be restarted. Launch it again with `sky jobs launch`.')

    dag = dag_utils.load_dag_from_yaml_str(dag_yaml)
    _assert_restartable(dag, job_id)

    for task_ in dag.tasks:
        # The original launch minted an API token for the job and revoked it
        # when the job finished; drop it so launch() mints a fresh one.
        task_._secrets.pop(  # pylint: disable=protected-access
            skylet_constants.SERVICE_ACCOUNT_TOKEN_ENV_VAR, None)
    # The stored secrets belong to the job's owner. Seeing a job (a viewer of
    # its workspace) must not let anyone else run with them, in whichever
    # workspace the new job goes. Jobs without secrets carry nothing a viewer
    # cannot already read from the job's YAML.
    owner = records[0].user_hash
    if (owner != common_utils.get_user_hash() and
            any(task_.secrets for task_ in dag.tasks)):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.PermissionDeniedError(
                f'Managed job {job_id} has secrets that belong to its owner, '
                'so only its owner can restart it. Launch it yourself with '
                '`sky jobs launch` and your own secrets instead.')

    for task_ in dag.tasks:
        task_.update_envs(env_overrides or [])
        task_.update_secrets(secrets_overrides or [])

    if resources_override or num_nodes is not None:
        if len(dag.tasks) > 1:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Managed job {job_id} has {len(dag.tasks)} tasks; '
                    'resource and --num-nodes overrides only apply to '
                    'single-task jobs. Only --env and --secret can be '
                    'overridden.')
        task_ = dag.tasks[0]
        if resources_override:
            task_.set_resources_override(
                _resources_override_from_wire(resources_override))
        if num_nodes is not None:
            task_.num_nodes = num_nodes

    original_name = records[0].job_name or dag.name or f'job-{job_id}'
    if name is None:
        name = _generate_rerun_name(original_name)
    # launch() only fills in a missing DAG name; it does not rename.
    dag.name = name
    if len(dag.tasks) == 1:
        dag.tasks[0].name = name
    if pool is None:
        pool = records[0].pool

    # The new job runs where the original ran unless the request named a
    # workspace (the executor authorized that one; the original workspace was
    # checked above).
    workspace_ctx: Any = contextlib.nullcontext()
    if (original_workspace != skypilot_config.get_active_workspace() and
            not _client_set_workspace()):
        workspace_ctx = skypilot_config.local_active_workspace_ctx(
            original_workspace)

    logger.info(f'Restarting managed job {job_id} ({original_name!r}) as '
                f'{name!r}.')
    with workspace_ctx:
        return launch(dag, name=name, pool=pool)


@usage_lib.entrypoint
# pylint: disable=redefined-builtin
def cancel(name: Optional[str] = None,
           job_ids: Optional[List[int]] = None,
           all: bool = False,
           all_users: bool = False,
           pool: Optional[str] = None,
           graceful: bool = False,
           graceful_timeout: Optional[int] = None,
           task: Optional[Union[str, int]] = None) -> None:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Cancels managed jobs.

    Please refer to sky.cli.job_cancel for documentation.

    Args:
        task: With exactly one job id, cancel only this dynamic task of it
            (a job launched from inside it, by the index shown in the queue
            or by name), and the jobs launched from that task in turn. One
            of the job's a task declared in the job\'s YAML cannot be cancelled
            alone; it goes with the job.

    Raises:
        sky.exceptions.ClusterNotUpError: the jobs controller is not up.
        RuntimeError: failed to cancel the job.
        ValueError: invalid arguments, or ``task`` names a declared task.
    """
    if task is not None:
        if (not job_ids or len(job_ids) != 1 or name is not None or
                pool is not None or all or all_users):
            with ux_utils.print_exception_no_traceback():
                raise ValueError('task requires exactly one job id and no '
                                 'name, pool, all or all_users.')
        if not managed_job_utils.is_consolidation_mode():
            with ux_utils.print_exception_no_traceback():
                raise exceptions.NotSupportedError(
                    'Cancelling one task of a job requires the API server '
                    'to run managed jobs in consolidation mode.')
        member_job_id, _ = _resolve_job_task(job_ids[0], task, for_cancel=True)
        job_ids = [member_job_id]
    with rich_utils.safe_status(
            ux_utils.spinner_message('Cancelling managed jobs')):
        job_ids = [] if job_ids is None else job_ids
        handle = backend_utils.is_controller_accessible(
            controller=controller_utils.Controllers.JOBS_CONTROLLER,
            stopped_message='All managed jobs should have finished.')

        job_id_str = ','.join(map(str, job_ids))
        if sum([
                bool(job_ids), name is not None, pool is not None, all or
                all_users
        ]) != 1:
            arguments = []
            arguments += [f'job_ids={job_id_str}'] if job_ids else []
            arguments += [f'name={name}'] if name is not None else []
            arguments += [f'pool={pool}'] if pool is not None else []
            arguments += ['all'] if all else []
            arguments += ['all_users'] if all_users else []
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    'Can only specify one of JOB_IDS, name, pool, or all/'
                    f'all_users. Provided {" ".join(arguments)!r}.')

        job_ids = None if (all_users or all) else job_ids

        backend = backend_utils.get_backend_from_handle(handle)
        assert isinstance(backend, backends.CloudVmRayBackend)

        use_legacy = not handle.is_grpc_enabled_with_flag

        if not use_legacy:
            current_workspace = skypilot_config.get_active_workspace()
            try:
                request = managed_jobsv1_pb2.CancelJobsRequest(
                    current_workspace=current_workspace,
                    graceful=graceful,
                    graceful_timeout=graceful_timeout)

                if all_users or all or job_ids:
                    request.all_users = all_users
                    if all:
                        request.user_hash = common_utils.get_user_hash()
                    if job_ids is not None:
                        request.job_ids.CopyFrom(
                            managed_jobsv1_pb2.JobIds(ids=job_ids))
                elif name is not None:
                    request.job_name = name
                else:
                    assert pool is not None, (job_ids, name, pool, all)
                    request.pool_name = pool

                response = backend_utils.invoke_skylet_with_retries(
                    lambda: cloud_vm_ray_backend.SkyletClient(
                        handle.get_grpc_channel()).cancel_managed_jobs(request))
                stdout = response.message
            except exceptions.SkyletMethodNotImplementedError:
                use_legacy = True

        if use_legacy:
            stdout = managed_job_runner.current().cancel_managed_jobs(
                handle=handle,
                backend=backend,
                all_users=all_users,
                all=all,
                job_ids=job_ids,
                name=name,
                pool=pool,
                graceful=graceful,
                graceful_timeout=graceful_timeout,
            )

        # The controller has no workspace names; show the name here.
        workspace = skypilot_config.get_active_workspace()
        workspace_name = skypilot_config.get_workspace_name(workspace)
        stdout = stdout.replace(f'active workspace {workspace!r}',
                                f'active workspace {workspace_name!r}')
        logger.info(stdout)
        if 'Multiple jobs found with name' in stdout:
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(
                    'Please specify the job ID instead of the job name.')


@usage_lib.entrypoint
def tail_logs(name: Optional[str],
              job_id: Optional[int],
              follow: bool,
              controller: bool,
              refresh: bool,
              tail: Optional[int] = None,
              tail_offset: Optional[int] = None,
              task: Optional[Union[str, int]] = None) -> int:
    # NOTE(dev): Keep the docstring consistent between the Python API and CLI.
    """Tail logs of managed jobs.

    Please refer to sky.cli.job_logs for documentation.

    Returns:
        Exit code based on success or failure of the job. 0 if success,
        100 if the job failed. See exceptions.JobExitCode for possible exit
        codes.

    Raises:
        ValueError: invalid arguments.
        sky.exceptions.ClusterNotUpError: the jobs controller is not up.
    """
    # A non-positive tail (0 or -1) is the established "all lines" sentinel
    # (e.g. `sky jobs logs --tail 0`, and the dashboard log-download button
    # which posts tail=0). Normalize it to None at this single server-side
    # entry point so downstream tailing -- the OSS backward-seek reader, which
    # asserts tail > 0, and any log-runtime plugin -- does not have to
    # special-case it. Without this, tail=0 reaches the backward-seek read and
    # raises AssertionError, producing an empty log download.
    if tail is not None and tail <= 0:
        tail = None
    # TODO(zhwu): Automatically restart the jobs controller
    if name is not None and job_id is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Cannot specify both name and job_id.')
    requested_job_id = job_id
    # `sky jobs logs 39 2`: task 2 may be a dynamic task (a job launched
    # from inside job 39, numbered on from its declared tasks); then it is that
    # job's log. Declared tasks resolve as before. Dynamic tasks exist in
    # consolidation mode only, where the state is on this server.
    if (task is not None and job_id is not None and
            managed_job_utils.is_consolidation_mode()):
        job_id, task = _resolve_job_task(job_id, task, for_cancel=False)

    jobs_controller_type = controller_utils.Controllers.JOBS_CONTROLLER
    job_name_or_id_str = ''
    if job_id is not None:
        job_name_or_id_str = str(job_id)
    elif name is not None:
        job_name_or_id_str = f'-n {name}'
    else:
        job_name_or_id_str = ''
    handle = _maybe_restart_controller(
        refresh,
        stopped_message=(
            f'{jobs_controller_type.value.name.capitalize()} is stopped. To '
            f'get the logs, run: {colorama.Style.BRIGHT}sky jobs logs '
            f'-r {job_name_or_id_str}{colorama.Style.RESET_ALL}'),
        spinner_message='Retrieving job logs')

    backend = backend_utils.get_backend_from_handle(handle)
    assert isinstance(backend, backends.CloudVmRayBackend), backend

    # Dedicated controllers are not checked: their job state is on the
    # controller, so a check would cost a queue round-trip per request.
    readable = (workspaces_core.get_readable_workspace_names()
                if managed_job_utils.is_consolidation_mode() else None)
    if readable is not None:
        if (requested_job_id is not None and requested_job_id != job_id and
                managed_job_state.get_workspace(requested_job_id)
                not in readable):
            # A dynamic task shares its parent's workspace; answering about
            # the parent id keeps the parent -> task job id mapping hidden.
            job_id = requested_job_id
        job_id, message, exit_code = _resolve_readable_tail_job_id(
            readable, job_id, name, controller)
        if job_id is None:
            ctx = context_lib.get()
            print(message,
                  file=ctx.output_stream(sys.stdout) if ctx else sys.stdout,
                  flush=True)
            return exit_code
        name = None

    return managed_job_runner.current().tail_managed_job_logs(
        handle=handle,
        backend=backend,
        job_id=job_id,
        job_name=name,
        follow=follow,
        controller=controller,
        tail=tail,
        tail_offset=tail_offset,
        task=task,
    )


def _resolve_readable_tail_job_id(
        readable: Set[str], job_id: Optional[int], name: Optional[str],
        controller: bool) -> Tuple[Optional[int], str, int]:
    """The job `stream_logs` would pick, among jobs in `readable` workspaces.

    Returns (job_id, '', 0), or (None, message, exit code) for the answer
    `stream_logs` gives when nothing (or more than one job) matches. Reads
    the local jobs DB only: a queue call here is a subprocess per log request
    under consolidation.
    """
    not_found = exceptions.JobExitCode.NOT_FOUND
    if job_id is not None:
        if managed_job_state.get_workspace(job_id) in readable:
            return job_id, '', 0
        return None, f'Job {job_id} not found.', not_found
    if name is None:
        job_id = managed_job_state.get_latest_job_id(workspaces=readable)
        if job_id is None:
            return None, 'No managed job found.', not_found
        return job_id, '', 0
    # An ambiguous name raises inside `stream_logs`, which the default runner
    # runs as `python -c`: the message lands in the stream and the code is 1.
    if controller:
        job_ids = managed_job_state.get_all_job_ids_by_name(name,
                                                            workspaces=readable)
        if not job_ids:
            return None, f'No managed job found with name {name!r}.', not_found
        if len(job_ids) > 1:
            job_ids_str = ', '.join(str(i) for i in job_ids)
            return None, (f'Multiple managed jobs found with name {name!r} '
                          f'(Job IDs: {job_ids_str}). Please specify the '
                          'job_id instead.'), 1
    else:
        job_ids = managed_job_state.get_nonterminal_job_ids_by_name(
            name, workspaces=readable)
        if not job_ids:
            return None, (f'No running managed job found with name '
                          f'{name!r}.'), not_found
        if len(job_ids) > 1:
            return None, f'Multiple running jobs found with name {name!r}.', 1
    return job_ids[0], '', 0


def _resolve_readable_sync_down_job_id(readable: Set[str],
                                       job_id: Optional[int],
                                       name: Optional[str],
                                       controller: bool) -> Optional[int]:
    """The job `sync_down_managed_job_logs` would pick, among `readable`.

    None when nothing matches, after logging what that function logs then.
    """
    if job_id is not None:
        if managed_job_state.get_workspace(job_id) in readable:
            return job_id
        job_ids = []
    else:
        job_ids = managed_job_state.get_all_job_ids_by_name(name,
                                                            workspaces=readable)
    if not job_ids:
        logger.info(f'{colorama.Fore.YELLOW}No matching job found'
                    f'{colorama.Style.RESET_ALL}')
        return None
    if len(job_ids) > 1:
        name_str = ''
        if name is not None:
            name_str = f'Multiple jobs IDs found under the name {name}. '
        controller_str = ' (controller)' if controller else ''
        logger.info(f'{colorama.Fore.YELLOW}{name_str}'
                    f'Downloading the latest job logs{controller_str}.'
                    f'{colorama.Style.RESET_ALL}')
    return job_ids[0]


def wait(name: Optional[str],
         job_id: Optional[int],
         timeout: Optional[int],
         poll_interval: int,
         task: Optional[Union[str, int]] = None) -> int:
    """Waits for a managed job to reach a terminal state.

    Polls the job status via queue_v2_api at the given interval until the job
    reaches a terminal state or the timeout is exceeded.

    For JobGroups (jobs with multiple tasks), if ``task`` is specified, waits
    only for that specific task. Otherwise, waits until all tasks in the job
    are in a terminal state. The returned exit code reflects the worst outcome
    across all tasks (i.e. if any task failed, returns FAILED).

    Args:
        name: Name of the managed job to wait for.
        job_id: ID of the managed job to wait for.
        timeout: Maximum time to wait in seconds. None means wait forever.
        poll_interval: Time between status polls in seconds.
        task: Task identifier for a specific task in a JobGroup. If an int,
            matched against task_id. If a str, matched against task_name.
            If None, waits for all tasks.

    Returns:
        Exit code based on the terminal job status. See
        exceptions.JobExitCode for possible values.

    Raises:
        ValueError: if neither or both name and job_id are provided, or if
            poll_interval < 5, or if the job/task is not found.
        TimeoutError: if the timeout is exceeded before the job finishes.
    """
    if name is not None and job_id is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Cannot specify both name and job_id.')
    if name is None and job_id is None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Must specify either name or job_id.')
    if poll_interval < 5:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'poll_interval must be at least 5 seconds, got '
                             f'{poll_interval}.')

    # Resolve name to job_id on the first call.
    if name is not None:
        records, _, _, _, _ = queue_v2_api(refresh=False,
                                           name_match=name,
                                           fields=_MANAGED_JOB_FIELDS_FOR_WAIT)
        matching = [r for r in records if r.job_name == name]
        if not matching:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'No managed job found with name {name!r}.')
        # If multiple jobs share the name, pick the latest (highest job_id).
        matching.sort(key=lambda r: r.job_id or 0, reverse=True)
        job_id = matching[0].job_id

    assert job_id is not None
    start_time = time.time()

    while True:
        records, _, _, _, _ = queue_v2_api(refresh=False,
                                           job_ids=[job_id],
                                           fields=_MANAGED_JOB_FIELDS_FOR_WAIT)
        if not records:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'Managed job {job_id} not found.')

        # Filter to the requested task if specified.
        if task is not None:
            if isinstance(task, int):
                filtered = [r for r in records if r.task_id == task]
            else:
                filtered = [r for r in records if r.task_name == task]
            if not filtered:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        f'No task matching {task!r} in job {job_id}.')
            records = filtered

        # Check if all relevant tasks are terminal.
        statuses = [r.status for r in records]
        if all(s is not None and s.is_terminal() for s in statuses):
            # Return the worst exit code across tasks: any failure dominates.
            worst = exceptions.JobExitCode.SUCCEEDED
            for s in statuses:
                code = exceptions.JobExitCode.from_managed_job_status(s)
                if code > worst:
                    worst = code
            return worst

        if timeout is not None:
            elapsed = time.time() - start_time
            if elapsed >= timeout:
                non_terminal = [
                    s for s in statuses if s is None or not s.is_terminal()
                ]
                status_str = ', '.join(
                    s.value if s else 'unknown' for s in non_terminal)
                with ux_utils.print_exception_no_traceback():
                    raise TimeoutError(
                        f'Timed out waiting for managed job {job_id} after '
                        f'{timeout} seconds. Non-terminal status(es): '
                        f'{status_str}.')

        time.sleep(poll_interval)


@usage_lib.entrypoint
def download_logs(
        name: Optional[str],
        job_id: Optional[int],
        refresh: bool,
        controller: bool,
        local_dir: str = skylet_constants.SKY_LOGS_DIRECTORY) -> Dict[str, str]:
    """Sync down logs of managed jobs.

    Please refer to sky.cli.job_logs for documentation.

    Returns:
        A dictionary mapping job ID to the local path.

    Raises:
        ValueError: invalid arguments.
        sky.exceptions.ClusterNotUpError: the jobs controller is not up.
    """
    if name is not None and job_id is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Cannot specify both name and job_id.')

    jobs_controller_type = controller_utils.Controllers.JOBS_CONTROLLER
    job_name_or_id_str = ''
    if job_id is not None:
        job_name_or_id_str = str(job_id)
    elif name is not None:
        job_name_or_id_str = f'-n {name}'
    else:
        job_name_or_id_str = ''
    handle = _maybe_restart_controller(
        refresh,
        stopped_message=(
            f'{jobs_controller_type.value.name.capitalize()} is stopped. To '
            f'get the logs, run: {colorama.Style.BRIGHT}sky jobs logs '
            f'-r --sync-down {job_name_or_id_str}{colorama.Style.RESET_ALL}'),
        spinner_message='Retrieving job logs')

    backend = backend_utils.get_backend_from_handle(handle)
    assert isinstance(backend, backends.CloudVmRayBackend), backend

    readable = (workspaces_core.get_readable_workspace_names()
                if managed_job_utils.is_consolidation_mode() else None)
    if readable is not None:
        job_id = _resolve_readable_sync_down_job_id(readable, job_id, name,
                                                    controller)
        if job_id is None:
            return {}
        name = None

    return backend.sync_down_managed_job_logs(handle,
                                              job_id=job_id,
                                              job_name=name,
                                              controller=controller,
                                              local_dir=local_dir)


@usage_lib.entrypoint
def pool_apply(
    task: 'sky.Task',
    pool_name: str,
    mode: serve_utils.UpdateMode = serve_utils.DEFAULT_UPDATE_MODE,
    workers: Optional[int] = None,
    file_mounts_blob_id: Optional[str] = None,
) -> None:
    """Apply a config to a pool."""
    return impl.apply(task,
                      workers,
                      pool_name,
                      mode,
                      pool=True,
                      file_mounts_blob_id=file_mounts_blob_id)


@usage_lib.entrypoint
# pylint: disable=redefined-builtin
def pool_down(
    pool_names: Optional[Union[str, List[str]]] = None,
    all: bool = False,
    purge: bool = False,
) -> None:
    """Delete a pool."""
    return impl.down(pool_names, all, purge, pool=True)


@usage_lib.entrypoint
def pool_status(
    pool_names: Optional[Union[str,
                               List[str]]] = None,) -> List[Dict[str, Any]]:
    """Query a pool."""
    return impl.status(pool_names, pool=True)


ServiceComponentOrStr = Union[str, serve_utils.ServiceComponent]


@usage_lib.entrypoint
def pool_tail_logs(
    pool_name: str,
    *,
    target: ServiceComponentOrStr,
    worker_id: Optional[int] = None,
    follow: bool = True,
    tail: Optional[int] = None,
) -> None:
    """Tail logs of a pool."""
    return impl.tail_logs(pool_name,
                          target=target,
                          replica_id=worker_id,
                          follow=follow,
                          tail=tail,
                          pool=True)


@usage_lib.entrypoint
def pool_sync_down_logs(
    pool_name: str,
    *,
    local_dir: str,
    targets: Union[ServiceComponentOrStr, List[ServiceComponentOrStr],
                   None] = None,
    worker_ids: Optional[List[int]] = None,
    tail: Optional[int] = None,
) -> str:
    """Sync down logs of a pool."""
    return impl.sync_down_logs(pool_name,
                               local_dir=local_dir,
                               targets=targets,
                               replica_ids=worker_ids,
                               tail=tail,
                               pool=True)


def _get_job_clusters(
        job_id: int,
        task_id: Optional[int] = None) -> List[Tuple[str, Optional[int]]]:
    """Reconstruct the underlying cluster name(s) for a managed job.

    Mirrors the derivation used by the controller (see ``jobs/controller.py``):
    a non-pool task's cluster is named deterministically from the *task* name
    (``task.name``) and the job id. The task name is the right key here: for a
    multi-task pipeline the job-level (DAG) name is shared across tasks, but
    each task launches its own cluster named from ``task.name``
    (``dag_utils`` sets ``task.name = f'{dag.name}-{task_id}'``). Pool tasks are
    skipped, since their cluster is shared across jobs and its events are not
    attributable to a single job.

    Returns de-duplicated ``(cluster_name, task_id)`` pairs (a multi-task
    pipeline uses one cluster per task), so a caller merging the clusters'
    events can attribute each one to the task that owns it.
    """
    clusters: List[Tuple[str, Optional[int]]] = []
    for task in managed_job_state.get_managed_job_tasks(job_id):
        if task_id is not None and task.get('task_id') != task_id:
            continue
        if task.get('pool') is not None:
            continue
        # 'task_name' is the per-task name (spot.task_name); 'job_name' is the
        # job-level/DAG name, which is shared across a pipeline's tasks and so
        # would reconstruct the wrong cluster name for multi-task jobs.
        task_name = task.get('task_name')
        if not task_name:
            continue
        clusters.append((managed_job_utils.generate_managed_job_cluster_name(
            task_name, job_id), task.get('task_id')))
    # De-duplicate while preserving order.
    return list(dict.fromkeys(clusters))


def _resolve_job_task(
        job_id: int, task: Union[str, int], *,
        for_cancel: bool) -> Tuple[int, Optional[Union[str, int]]]:
    """Resolve ``<job> <task>`` to the job to act on.

    A dynamic task (a job launched from inside ``job_id``, shown under it
    with an index that continues from its declared tasks) is addressed the same
    way as a declared task: ``sky jobs logs 39 2`` / ``sky jobs logs 39 eval-3``
    / ``sky jobs cancel 39 --task 2``. Declared tasks take precedence: an int
    below the declared task count or a str naming a declared task is that task.
    Anything else is looked up among the jobs launched under the root by
    index or name.

    Returns ``(job_id, task)`` to pass on: for a declared task, unchanged; for
    a dynamic task, its own job id and ``None`` (the whole member job).

    For logs, anything that is neither is also returned unchanged: the log
    reader on the controller path already answers an unknown task with
    ``No task found matching ...`` *in the stream*, which is what
    ``--no-follow`` and SDK callers with ``follow=False`` read (a server-side
    error raised before streaming would reach neither). Cancel has no stream,
    so it raises.

    Raises:
        ValueError: for cancel only: the job does not exist, nothing matches,
            or the task is a declared one (it shares the job's lifecycle and
            cannot be cancelled alone).
    """
    if isinstance(task, str) and task.isdigit():
        task = int(task)
    declared_tasks = managed_job_state.get_managed_job_tasks(job_id)
    if not declared_tasks:
        if not for_cancel:
            return job_id, task
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'No managed job with ID {job_id}.')
    is_declared = (any(t.get('task_id') == task for t in declared_tasks)
                   if isinstance(task, int) else any(
                       t.get('task_name') == task for t in declared_tasks))
    if is_declared:
        if for_cancel:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Task {task!r} of job {job_id} is not a dynamic task; '
                    f'it can only be cancelled together with the job '
                    f'(sky jobs cancel {job_id}).')
        return job_id, task
    member_job_id = managed_job_state.get_dynamic_task_job_id(job_id, task)
    if member_job_id is None:
        if not for_cancel:
            return job_id, task
        names = ', '.join(
            repr(t.get('task_name'))
            for t in declared_tasks
            if t.get('task_name'))
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                f'Job {job_id} has no task {task!r}: it is not one of its '
                f'declared tasks ({names}), and no dynamic task launched from '
                'inside it has that index or name.')
    return member_job_id, None


def _resolve_task_id(job_id: int, task: Union[str, int]) -> int:
    """Resolve a task name or id to a task id, the way `sky jobs logs` does.

    An int is taken as the id; a numeric string too, matching the CLI's
    documented behavior. Raises ValueError when nothing matches, so the
    caller does not silently get the whole job's events instead.
    """
    tasks = managed_job_state.get_managed_job_tasks(job_id)
    if not tasks:
        raise ValueError(f'Managed job {job_id} not found.')
    if isinstance(task, str) and task.isdigit():
        task = int(task)
    if isinstance(task, int):
        if any(t.get('task_id') == task for t in tasks):
            return task
        raise ValueError(f'Task {task} not found in managed job {job_id}.')
    for candidate in tasks:
        if candidate.get('task_name') == task:
            task_id = candidate.get('task_id')
            assert task_id is not None, candidate
            return task_id
    names = ', '.join(
        repr(t.get('task_name')) for t in tasks if t.get('task_name'))
    raise ValueError(f'Task {task!r} not found in managed job {job_id}. '
                     f'Tasks: {names}.')


@usage_lib.entrypoint
def get_job_events(
    job_id: int,
    task_id: Optional[int] = None,
    limit: Optional[int] = 10,
    include_cluster_events: bool = False,
    task: Optional[Union[str, int]] = None,
) -> List[Dict[str, Any]]:
    """Get task events for a managed job.

    Routed through the registered ``ManagedJobRunner``. The default
    implementation answers from the jobs database and the cluster's own
    events; see ``_job_events`` for the arguments and the row shape.
    """
    readable = workspaces_core.get_readable_workspace_names()
    if (readable is not None and
            managed_job_state.get_workspace(job_id) not in readable):
        # Answer as for a job that does not exist.
        if task is not None:
            raise ValueError(f'Managed job {job_id} not found.')
        return []
    runner = managed_job_runner.current()
    # A runner that predates this method: the plugins that register one are
    # distributed separately from the server, so an older one can be
    # installed against a newer OSS. Answer from the default rather than
    # failing the endpoint on an interface it never saw.
    if not hasattr(runner, 'events'):
        logger.debug(f'{type(runner).__name__} does not implement events(); '
                     'using the default')
        return _job_events(job_id=job_id,
                           task_id=task_id,
                           task=task,
                           limit=limit,
                           include_cluster_events=include_cluster_events)
    return runner.events(job_id=job_id,
                         task_id=task_id,
                         task=task,
                         limit=limit,
                         include_cluster_events=include_cluster_events)


def _job_events(
    *,
    job_id: int,
    task_id: Optional[int],
    task: Optional[Union[str, int]],
    limit: Optional[int],
    include_cluster_events: bool,
) -> List[Dict[str, Any]]:
    """Get task events for a managed job.

    Args:
        job_id: The job ID to get task events for.
        task_id: Optional task ID to filter by.
        task: Optional task name or id to filter by, resolved here. Takes
            precedence over task_id. A name that matches no task raises.
        limit: Optional limit on number of task events to return (default 10).
        include_cluster_events: When True, merge launch-progress events from
            the job's underlying cluster (e.g. image pulling) into the
            timeline so provisioning milestones between STARTING and RUNNING
            are visible.

    Returns:
        List of task event records, ordered newest first.
    """
    if task is not None:
        task_id = _resolve_task_id(job_id, task)
    events = managed_job_state.get_job_events(job_id=job_id,
                                              task_id=task_id,
                                              limit=limit)
    if not include_cluster_events:
        return events

    try:
        clusters = _get_job_clusters(job_id, task_id)
    except Exception as e:  # pylint: disable=broad-except
        # The merge is best-effort: never fail the job-events request because
        # the cluster name(s) could not be reconstructed.
        logger.debug(f'Failed to resolve cluster name(s) for job {job_id}: {e}')
        return events

    # STATUS_CHANGE carries the launch/setup milestone sequence (provisioning,
    # runtime setup, file-mount syncing, ...); LAUNCH_PROGRESS carries the
    # finer-grained sub-status (e.g. pods pending due to image pulling).
    event_types = [
        global_user_state.ClusterEventType.STATUS_CHANGE,
        global_user_state.ClusterEventType.LAUNCH_PROGRESS,
        # Boundaries that have been passed, with how long the phase they close
        # took.
        global_user_state.ClusterEventType.LAUNCH_MILESTONE,
    ]
    # (event, task_id) so each merged row keeps the task it belongs to.
    cluster_events: List[Tuple[Dict[str, Any], Optional[int]]] = []
    for cluster_name, cluster_task_id in clusters:
        try:
            cluster_events.extend(
                (event, cluster_task_id)
                for event in global_user_state.get_cluster_events_by_name(
                    cluster_name, event_types, limit=limit))
        except Exception as e:  # pylint: disable=broad-except
            # Best-effort: skip a cluster whose events cannot be read.
            logger.debug(f'Failed to read cluster events for job {job_id} '
                         f'(cluster {cluster_name!r}): {e}')

    # Match the timezone of the existing job-event timestamps so the merged
    # cluster events serialize consistently. Postgres returns tz-aware
    # datetimes while SQLite returns naive ones; mixing the two in one list
    # makes the client interpret some timestamps in the wrong timezone.
    # transitioned_at is a UTC epoch, so fromtimestamp(tz=...) yields the
    # correct instant in whichever timezone the job events use.
    tz = events[0]['timestamp'].tzinfo if events else None
    converted = [
        {
            'spot_job_id': job_id,
            'task_id': cluster_task_id,
            # These happen while the job is launching its cluster.
            'new_status': managed_job_state.ManagedJobStatus.STARTING,
            'code': None,
            'reason': cluster_event['reason'],
            'timestamp': datetime.datetime.fromtimestamp(
                cluster_event['transitioned_at'], tz=tz),
        } for cluster_event, cluster_task_id in cluster_events
    ]

    # Every event's 'timestamp' is a datetime (job events from the DB, cluster
    # events converted above). datetime.timestamp() gives a comparable epoch.
    def _newest_first(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return sorted(rows,
                      key=lambda event: event['timestamp'].timestamp(),
                      reverse=True)

    # Plain recency: the window is exactly the most recent `limit` rows of
    # the merged list. Reserving a share for the cluster side was tried and
    # dropped -- it made the window neither "the most recent N" nor reliably
    # inclusive (a job with ten recent transitions gave slots away to
    # provisioning rows from long ago, while a cluster row newer than every
    # job row could still lose to an older one). "Why has this not started"
    # is answered by the `details` column instead, which is guaranteed rather
    # than budget-dependent. `converted` is already bounded per cluster by
    # the same `limit`, so nothing runs away here.
    merged = _newest_first(events + converted)
    return merged if limit is None else merged[:limit]
