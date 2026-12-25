"""REST API for managed jobs."""

import asyncio
import pathlib

import fastapi

from sky import sky_logging
from sky.jobs import utils as managed_jobs_utils
from sky.jobs.server import core
from sky.server import download_utils
from sky.server import log_pipe as log_pipe_lib
from sky.server import stream_utils
from sky.server.blob import blob_storage as bs
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.server.requests import request_names
from sky.server.requests import requests as api_requests
from sky.server.requests import role_filter
from sky.utils import common

logger = sky_logging.init_logger(__name__)

router = fastapi.APIRouter()


async def _is_consolidation_mode() -> bool:
    # A cold cache reads the DB, which must not block the event loop.
    return await asyncio.to_thread(managed_jobs_utils.is_consolidation_mode)


async def _controller_refresh_need_long(refresh: bool) -> bool:
    # refresh=True upgrades the request to LONG because it may restart the
    # controller. In consolidation mode the controller is the API server
    # itself and is_controller_accessible short-circuits, so refresh is a
    # no-op — keep SHORT to avoid unnecessary LONG scheduling.
    return refresh and not await _is_consolidation_mode()


@router.post('/launch')
async def launch(request: fastapi.Request,
                 jobs_launch_body: payloads.JobsLaunchBody) -> None:
    # In consolidation mode, the jobs controller will use sky.launch on the same
    # API server to launch the underlying job cluster. If you start run many
    # jobs.launch requests, some may be blocked for a long time by sky.launch
    # requests triggered by earlier jobs, which leads to confusing behavior as
    # the jobs.launch requests trickle though. Also, since we don't have to
    # actually launch a jobs controller sky cluster, the jobs.launch request is
    # much quicker in consolidation mode. So we avoid the issue by just using
    # the short executor instead - then jobs.launch will not be blocked by
    # sky.launch.
    consolidation_mode = await _is_consolidation_mode()
    if jobs_launch_body.depends_on and not consolidation_mode:
        raise fastapi.HTTPException(
            status_code=400,
            detail=('depends_on requires the API server to run managed jobs '
                    'in consolidation mode. This server uses a separate jobs '
                    'controller.'))
    schedule_type = (api_requests.ScheduleType.SHORT
                     if consolidation_mode else api_requests.ScheduleType.LONG)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_LAUNCH,
        request_body=jobs_launch_body,
        func=core.launch,
        schedule_type=schedule_type,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


# For backwards compatibility
# TODO(hailong): Remove before 0.12.0.
@router.post('/queue')
async def queue(
    request: fastapi.Request,
    jobs_queue_body: payloads.JobsQueueBody = fastapi.Depends(
        role_filter.force_viewer_jobs_queue_body),
) -> None:
    needs_long = await _controller_refresh_need_long(jobs_queue_body.refresh)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_QUEUE,
        request_body=jobs_queue_body,
        func=core.queue,
        schedule_type=(api_requests.ScheduleType.LONG
                       if needs_long else api_requests.ScheduleType.SHORT),
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


def _is_unbounded_full_listing(body: payloads.JobsQueueV2Body) -> bool:
    """Whether the request asks for every column of every user's jobs at once.

    With no field list the server returns every column, including each job's
    stored task YAML, which is repeated on every task row. With no job ids
    and no limit it does so for every matching job, and with all_users for
    every user's. On a server with many multi-task jobs such a response is
    tens of GiB, and building it can exhaust the API server's memory. Current
    clients send a field list unless they ask for specific job ids, and page
    their listings.
    """
    # An empty field list also returns every column (`get_managed_job_queue`
    # tests `if fields:`), so treat it like no field list.
    return (body.all_users and not body.fields and body.job_ids is None and
            body.limit is None)


@router.post('/queue/v2')
async def queue_v2(
    request: fastapi.Request,
    jobs_queue_body_v2: payloads.JobsQueueV2Body = fastapi.Depends(
        role_filter.force_viewer_jobs_queue_v2_body),
) -> None:
    if _is_unbounded_full_listing(jobs_queue_body_v2):
        raise fastapi.HTTPException(
            status_code=400,
            detail=('Listing all users\' managed jobs with every field '
                    'requires job IDs or a limit. Pass a field list, job IDs '
                    'or a limit, or upgrade the SkyPilot client.'))
    needs_long = await _controller_refresh_need_long(jobs_queue_body_v2.refresh)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_QUEUE_V2,
        request_body=jobs_queue_body_v2,
        func=core.queue_v2_api,
        schedule_type=(api_requests.ScheduleType.LONG
                       if needs_long else api_requests.ScheduleType.SHORT),
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/wait')
async def wait(request: fastapi.Request,
               jobs_wait_body: payloads.JobsWaitBody) -> None:
    executor.check_request_thread_executor_available()
    request_task = await executor.prepare_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_WAIT,
        request_body=jobs_wait_body,
        func=core.wait,
        schedule_type=api_requests.ScheduleType.LONG,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )
    executor.execute_request_in_coroutine(request_task)


@router.post('/cancel')
async def cancel(request: fastapi.Request,
                 jobs_cancel_body: payloads.JobsCancelBody) -> None:
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_CANCEL,
        request_body=jobs_cancel_body,
        func=core.cancel,
        schedule_type=api_requests.ScheduleType.SHORT,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/logs')
async def logs(
    request: fastapi.Request,
    background_tasks: fastapi.BackgroundTasks,
    jobs_logs_body: payloads.JobsLogsBody = fastapi.Depends(
        role_filter.force_viewer_jobs_logs_body),
) -> fastapi.responses.StreamingResponse:
    schedule_type = api_requests.ScheduleType.SHORT
    if await _controller_refresh_need_long(jobs_logs_body.refresh):
        # When refresh is specified, the job controller might be restarted,
        # which takes longer time to finish. We schedule it to long executor.
        schedule_type = api_requests.ScheduleType.LONG
    if schedule_type == api_requests.ScheduleType.SHORT:
        executor.check_request_thread_executor_available()
    request_task = await executor.prepare_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_LOGS,
        request_body=jobs_logs_body,
        func=core.tail_logs,
        schedule_type=schedule_type,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )
    kill_request_on_disconnect = False
    log_pipe = None
    if schedule_type == api_requests.ScheduleType.SHORT:
        # `sky jobs logs --sync-down` (jobs.client.sdk.download_logs_streaming)
        # ignores this response and reads the request log through /api/stream,
        # so its request log has to be stored. It neither follows nor sets a
        # tail. `sky jobs logs --no-follow` sends the same from a client that
        # does not set response_only yet.
        maybe_sync_down = (not jobs_logs_body.response_only and
                           not jobs_logs_body.follow and
                           jobs_logs_body.tail is None)
        if not maybe_sync_down:
            log_pipe = log_pipe_lib.LogPipe()
        # For short request, run in the coroutine to avoid blocking
        # short workers.
        task = executor.execute_request_in_coroutine(request_task,
                                                     log_pipe=log_pipe)
        # Cancel the coroutine after the request is done or client disconnects
        background_tasks.add_task(task.cancel)
    else:
        await executor.schedule_prepared_request(request_task)
        # When runs in long executor process, we should kill the request on
        # disconnect to cancel the running routine.
        kill_request_on_disconnect = True

    return stream_utils.stream_response_for_long_request(
        request_id=request_task.request_id,
        logs_path=request_task.log_path,
        background_tasks=background_tasks,
        kill_request_on_disconnect=kill_request_on_disconnect,
        log_pipe=log_pipe,
    )


@router.post('/download_logs')
async def download_logs(
    request: fastapi.Request,
    jobs_download_logs_body: payloads.JobsDownloadLogsBody = fastapi.Depends(
        role_filter.force_viewer_jobs_download_logs_body),
) -> None:
    user_hash = download_utils.owner_user_id(request,
                                             jobs_download_logs_body.user_hash)
    logs_dir_on_api_server = pathlib.Path(
        bs.get_blob_storage().download_tmp_dir(user_hash))
    logs_dir_on_api_server.expanduser().mkdir(parents=True, exist_ok=True)
    # We should reuse the original request body, so that the env vars, such as
    # user hash, are kept the same.
    jobs_download_logs_body.local_dir = str(logs_dir_on_api_server)
    needs_long = await _controller_refresh_need_long(
        jobs_download_logs_body.refresh)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_DOWNLOAD_LOGS,
        request_body=jobs_download_logs_body,
        func=core.download_logs,
        schedule_type=(api_requests.ScheduleType.LONG
                       if needs_long else api_requests.ScheduleType.SHORT),
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/pool_apply')
async def pool_apply(request: fastapi.Request,
                     jobs_pool_apply_body: payloads.JobsPoolApplyBody) -> None:
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_POOL_APPLY,
        request_body=jobs_pool_apply_body,
        func=core.pool_apply,
        schedule_type=api_requests.ScheduleType.LONG,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/pool_down')
async def pool_down(request: fastapi.Request,
                    jobs_pool_down_body: payloads.JobsPoolDownBody) -> None:
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_POOL_DOWN,
        request_body=jobs_pool_down_body,
        func=core.pool_down,
        schedule_type=api_requests.ScheduleType.SHORT,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/pool_status')
async def pool_status(
        request: fastapi.Request,
        jobs_pool_status_body: payloads.JobsPoolStatusBody) -> None:
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_POOL_STATUS,
        request_body=jobs_pool_status_body,
        func=core.pool_status,
        schedule_type=api_requests.ScheduleType.SHORT,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/pool_logs')
async def pool_tail_logs(
    request: fastapi.Request, log_body: payloads.JobsPoolLogsBody,
    background_tasks: fastapi.BackgroundTasks
) -> fastapi.responses.StreamingResponse:
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_POOL_LOGS,
        request_body=log_body,
        func=core.pool_tail_logs,
        schedule_type=api_requests.ScheduleType.SHORT,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )

    request_task = await api_requests.get_request_async(
        request.state.request_id, fields=['request_id'])

    return stream_utils.stream_response_for_long_request(
        request_id=request_task.request_id,
        # req.log_path is derived from request_id,
        # so it's ok to just grab the request_id in the above query.
        logs_path=request_task.log_path,
        background_tasks=background_tasks,
        kill_request_on_disconnect=True,
    )


@router.post('/pool_sync-down-logs')
async def pool_download_logs(
    request: fastapi.Request,
    download_logs_body: payloads.JobsPoolDownloadLogsBody,
) -> None:
    user_hash = download_utils.owner_user_id(request,
                                             download_logs_body.user_hash)
    timestamp = sky_logging.get_run_timestamp()
    logs_dir_on_api_server = (
        pathlib.Path(bs.get_blob_storage().download_tmp_dir(user_hash)) /
        'pool' / f'{download_logs_body.pool_name}_{timestamp}')
    logs_dir_on_api_server.expanduser().mkdir(parents=True, exist_ok=True)
    # We should reuse the original request body, so that the env vars, such as
    # user hash, are kept the same.
    download_logs_body.local_dir = str(logs_dir_on_api_server)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_POOL_SYNC_DOWN_LOGS,
        request_body=download_logs_body,
        func=core.pool_sync_down_logs,
        schedule_type=api_requests.ScheduleType.SHORT,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )


@router.post('/events')
async def events(request: fastapi.Request,
                 body: payloads.GetJobEventsBody) -> None:
    """Gets task events for a managed job."""
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.JOBS_EVENTS,
        request_body=body,
        func=core.get_job_events,
        schedule_type=api_requests.ScheduleType.SHORT,
        request_cluster_name=common.JOB_CONTROLLER_NAME,
        auth_user=request.state.auth_user,
    )
