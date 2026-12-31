"""Unit tests for the SkyPilot API server."""

import argparse
import asyncio
import contextlib
import json
import os
import pathlib
import threading
import time
from typing import List
from unittest import mock
import zipfile

import fastapi
from fastapi import testclient
import filelock
import prometheus_client as prom
import pytest
import sqlalchemy
from sqlalchemy.ext import asyncio as sqlalchemy_asyncio
from starlette import datastructures as starlette_datastructures
import uvicorn

from sky import core
from sky import models
from sky.jobs import state as managed_job_state
from sky.schemas.api import responses as api_responses
from sky.server import common as server_common
from sky.server import constants as server_constants
from sky.server import server
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.skylet import constants
from sky.users import token_service
from sky.utils import common_utils
from sky.utils import config_utils


@mock.patch('uvicorn.run')
@mock.patch('sky.server.requests.executor.start')
@mock.patch('sky.utils.common_utils.get_cpu_count')
def test_deploy_flag_sets_workers_to_cpu_count(mock_get_cpu_count,
                                               mock_executor_start,
                                               mock_uvicorn_run):
    """Test that --deploy flag sets workers to CPU count."""
    # Setup
    mock_get_cpu_count.return_value = 8
    mock_executor_start.return_value = []

    # Create mock args with deploy=True
    test_args = argparse.Namespace(host='127.0.0.1', port=46580, deploy=True)

    # Call the main block with mocked args
    with mock.patch('argparse.ArgumentParser.parse_args',
                    return_value=test_args):
        with mock.patch('sky.server.requests.requests.reset_db_and_logs'):
            with mock.patch('sky.usage.usage_lib.maybe_show_privacy_policy'):
                # Execute the main block code directly
                num_workers = None
                if test_args.deploy:
                    num_workers = mock_get_cpu_count()

                workers = []
                try:
                    workers = mock_executor_start(test_args.deploy)
                    uvicorn.run('sky.server.server:app',
                                host=test_args.host,
                                port=test_args.port,
                                workers=num_workers)
                except Exception:
                    pass
                finally:
                    for worker in workers:
                        worker.terminate()

    # Verify that uvicorn.run was called with the correct number of workers
    mock_uvicorn_run.assert_called_once()
    call_args = mock_uvicorn_run.call_args[1]
    assert call_args['workers'] == 8
    assert call_args['host'] == '127.0.0.1'
    assert call_args['port'] == 46580


@mock.patch('uvicorn.run')
@mock.patch('sky.server.requests.executor.start')
def test_no_deploy_flag_uses_default_workers(mock_executor_start,
                                             mock_uvicorn_run):
    """Test that without --deploy flag, workers is None (default)."""
    # Setup
    mock_executor_start.return_value = []

    # Create mock args with deploy=False
    test_args = argparse.Namespace(host='127.0.0.1', port=46580, deploy=False)

    # Call the main block with mocked args
    with mock.patch('argparse.ArgumentParser.parse_args',
                    return_value=test_args):
        with mock.patch('sky.server.requests.requests.reset_db_and_logs'):
            with mock.patch('sky.usage.usage_lib.maybe_show_privacy_policy'):
                # Execute the main block code directly
                num_workers = None
                if test_args.deploy:
                    num_workers = common_utils.get_cpu_count()

                workers = []
                try:
                    workers = mock_executor_start(test_args.deploy)
                    uvicorn.run('sky.server.server:app',
                                host=test_args.host,
                                port=test_args.port,
                                workers=num_workers)
                except Exception:
                    pass
                finally:
                    for worker in workers:
                        worker.terminate()

    # Verify that uvicorn.run was called with workers=None
    mock_uvicorn_run.assert_called_once()
    call_args = mock_uvicorn_run.call_args[1]
    assert call_args['workers'] is None
    assert call_args['host'] == '127.0.0.1'
    assert call_args['port'] == 46580


# Server-side apply always names the workspace the request runs in.
_SERVER_APPLIED_CONFIG = config_utils.Config({'active_workspace': 'default'})


@pytest.mark.asyncio
async def test_validate_keeps_the_shared_log_handler():
    """`/validate` runs in a thread of the API server process.

    That process serves other requests, so the env/config override must not
    rebuild the process-wide log handler at this client's log level
    (sync_refresh=True); otherwise a `SKYPILOT_DEBUG=1` validate leaves the
    handler at DEBUG and later requests in the process, such as the
    in-process `sky jobs logs` stream, carry the server's debug lines.
    """
    mock_dag = mock.MagicMock()
    mock_validate_body = mock.MagicMock()
    mock_validate_body.dag = 'test_dag_yaml'
    mock_validate_body.request_options = {}
    mock_validate_body.env_vars = {'SKYPILOT_DEBUG': '1'}
    mock_request = mock.MagicMock()
    mock_request.state.auth_user = models.User(id='alice', name='alice')

    with mock.patch('sky.server.server.executor.override_request_env_and_config',
                    return_value=contextlib.nullcontext()) as mock_override, \
         mock.patch('sky.server.server.dag_utils.load_chain_dag_from_yaml_str',
                   return_value=mock_dag), \
         mock.patch('sky.server.server.admin_policy_utils.apply',
                   return_value=(mock_dag, _SERVER_APPLIED_CONFIG)), \
         mock.patch.object(mock_dag, 'validate'):
        await server.validate(mock_validate_body, mock_request)

    mock_override.assert_called_once()
    assert mock_override.call_args.kwargs.get('sync_refresh') is True


@pytest.mark.asyncio
async def test_validate():
    """Test the validate endpoint."""
    mock_dag = mock.MagicMock()
    mock_validate_body = mock.MagicMock()
    mock_validate_body.dag = 'test_dag_yaml'
    mock_validate_body.request_options = {}
    mock_validate_body.env_vars = {}
    mock_request = mock.MagicMock()
    mock_request.state.auth_user = models.User(id='alice', name='alice')

    with mock.patch('sky.server.server.executor.override_request_env_and_config',
                    return_value=contextlib.nullcontext()), \
         mock.patch('sky.server.server.dag_utils.load_chain_dag_from_yaml_str',
                   return_value=mock_dag), \
         mock.patch('sky.server.server.admin_policy_utils.apply',
                   return_value=(mock_dag, _SERVER_APPLIED_CONFIG)), \
         mock.patch.object(mock_dag, 'validate') as mock_validate:
        # Call validate endpoint
        await server.validate(mock_validate_body, mock_request)
        # Verify validate was called with correct args
        mock_validate.assert_called_once_with(skip_file_mounts=True,
                                              skip_workdir=True)

    error_msg = 'Invalid DAG'
    with mock.patch('sky.server.server.executor.override_request_env_and_config',
                    return_value=contextlib.nullcontext()), \
         mock.patch('sky.server.server.dag_utils.load_chain_dag_from_yaml_str',
                   return_value=mock_dag), \
         mock.patch('sky.server.server.admin_policy_utils.apply',
                   return_value=(mock_dag, _SERVER_APPLIED_CONFIG)), \
         mock.patch.object(mock_dag, 'validate',
                          side_effect=ValueError(error_msg)):
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.validate(mock_validate_body, mock_request)
        assert exc_info.value.status_code == 400
        assert error_msg in str(exc_info.value.detail)

    # Create an event to track when validation completes
    validation_complete = asyncio.Event()

    def slow_validate(*args, **kwargs):
        # Simulate slow validation
        time.sleep(0.1)
        validation_complete.set()

    with mock.patch('sky.server.server.executor.override_request_env_and_config',
                    return_value=contextlib.nullcontext()), \
         mock.patch('sky.server.server.dag_utils.load_chain_dag_from_yaml_str',
                   return_value=mock_dag), \
         mock.patch('sky.server.server.admin_policy_utils.apply',
                   return_value=(mock_dag, _SERVER_APPLIED_CONFIG)), \
         mock.patch.object(mock_dag, 'validate',
                          side_effect=slow_validate):
        # Start validation in background
        validation_task = asyncio.create_task(
            server.validate(mock_validate_body, mock_request))

        # Check that validation hasn't completed immediately
        assert not validation_complete.is_set()

        # Wait for validation to complete
        await validation_task
        assert validation_complete.is_set()


@pytest.mark.asyncio
async def test_logs():
    """Test the logs endpoint."""
    mock_cluster_job_body = mock.MagicMock()
    mock_cluster_job_body.cluster_name = 'test-cluster'
    background_tasks = fastapi.BackgroundTasks()

    # Create an event to track when logs streaming starts
    streaming_started = threading.Event()

    # Mock the stream_response function
    def mock_stream_response(*args, **kwargs):
        streaming_started.set()
        return fastapi.responses.StreamingResponse(
            content=iter([]),  # Empty iterator for testing
            media_type='text/plain')

    def slow_execute(*args, **kwargs):
        # Simulate slow execution
        task = asyncio.create_task(asyncio.sleep(0.1))
        return executor.CoroutineTask(task)

    with mock.patch('sky.server.requests.executor.prepare_request_async') as mock_prepare_async, \
         mock.patch('sky.server.requests.executor.execute_request_in_coroutine',
                   side_effect=slow_execute) as mock_execute, \
         mock.patch('sky.server.stream_utils.stream_response',
                   side_effect=mock_stream_response) as mock_stream:

        # Mock prepare_request to return a request task
        mock_request_task = mock.MagicMock()
        mock_request_task.log_path = '/tmp/test.log'
        mock_prepare_async.return_value = mock_request_task

        # Start logs endpoint in background
        logs_task = asyncio.create_task(
            server.logs(mock.MagicMock(), mock_cluster_job_body,
                        background_tasks))

        # Execute should be run in background and does not block streaming start
        streaming_started.wait(timeout=0.1)

        # Verify the response was created
        response = await logs_task
        assert isinstance(response, fastapi.responses.StreamingResponse)
        assert response.media_type == 'text/plain'
        await background_tasks()

        # Verify the executor calls
        mock_prepare_async.assert_called_once()
        mock_execute.assert_called_once_with(mock_request_task)
        mock_stream.assert_called_once_with(mock.ANY,
                                            mock_request_task.log_path,
                                            mock.ANY,
                                            polling_interval=1,
                                            kill_request_on_disconnect=False,
                                            discard_log_after_stream=True)


@mock.patch('sky.utils.context_utils.hijack_sys_attrs')
@mock.patch('asyncio.run')
def test_server_run_uses_uvloop(mock_asyncio_run, mock_hijack_sys_attrs):
    """Test that Server.run uses uvloop event loop policy."""
    from sky.server.uvicorn import Server

    threads_before = set(threading.enumerate())

    config = uvicorn.Config(app='sky.server.server:app',
                            host='127.0.0.1',
                            port=8000)
    server_instance = Server(config)
    original_setup = config.setup_event_loop

    uvloop_policy_set = False
    uvloop_available = True

    def setup_and_check():
        # Save previous event loop policy
        previous_policy = asyncio.get_event_loop_policy()
        try:
            # Call original setup to configure event loop
            original_setup()
            # Check if uvloop policy is now set
            nonlocal uvloop_policy_set, uvloop_available
            try:
                import uvloop
                policy = asyncio.get_event_loop_policy()
                uvloop_policy_set = isinstance(policy, uvloop.EventLoopPolicy)
            except ImportError:
                # uvloop not available
                uvloop_available = False
        finally:
            # Restore previous event loop policy
            # This is needed because other tests/fixtures running on the same
            # pytest worker may not work with the uvicorn event loop policy,
            # such as _seed_test_jobs in test_managed_jobs_service.py
            asyncio.set_event_loop_policy(previous_policy)

    with mock.patch.object(config,
                           'setup_event_loop',
                           side_effect=setup_and_check):
        # Call server.run
        server_instance.run()

    mock_asyncio_run.assert_called_once()
    # A leak is a thread run() started that is still alive. Comparing counts
    # instead would also fail when a thread left by an earlier test on this
    # worker (e.g., an idle anyio worker from a TestClient request) exits
    # meanwhile, which is not a leak.
    leaked = set(threading.enumerate()) - threads_before
    assert not leaked, f'Server.run() leaked threads: {leaked}'

    # Check uvloop policy was set (if uvloop is available)
    if uvloop_available:
        assert uvloop_policy_set, (
            "Expected uvloop event loop policy to be set when uvloop "
            "is available")
    else:
        pytest.skip("uvloop not available, skipping uvloop policy check")


@pytest.mark.asyncio
@pytest.mark.parametrize('auth_user,func', [
    (models.User(id='alice-id', name='alice'), core.get_workspace_contexts),
    (None, core.get_all_contexts),
])
async def test_all_contexts_scopes_authenticated_users(auth_user, func):
    # get_all_contexts lists every SSH node pool, allowed or not.
    request = mock.MagicMock()
    request.state.auth_user = auth_user
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.all_contexts(request)

    _, kwargs = mock_schedule.call_args
    assert kwargs['func'] is func


@pytest.mark.asyncio
@pytest.mark.parametrize('auth_user',
                         [models.User(id='alice-id', name='alice'), None])
async def test_dashboard_config_scopes_local_contexts_to_caller(
        monkeypatch, auth_user):
    seen = []
    monkeypatch.setattr(server, '_get_local_contexts',
                        lambda user: seen.append(user) or [])
    request = mock.MagicMock()
    request.state.auth_user = auth_user
    await server.dashboard_config(request)
    assert seen == [auth_user]


@pytest.mark.asyncio
async def test_enabled_clouds_respect_auth_user():
    """Test that enabled_clouds endpoint passes auth_user to schedule_request_async.

    After the refactor, auth_user is passed directly to the executor function
    which handles setting env_vars internally, rather than modifying env_vars
    before the call.
    """
    auth_user = models.User(id='auth-user-id', name='Auth User')
    request = mock.MagicMock()
    request.state = mock.MagicMock()
    request.state.request_id = 'request-id'
    request.state.auth_user = auth_user

    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.enabled_clouds(request, workspace='ws', expand=True)

    mock_schedule.assert_awaited_once()
    _, kwargs = mock_schedule.call_args
    # Verify auth_user is passed to schedule_request_async
    assert kwargs['auth_user'] == auth_user


@pytest.mark.asyncio
async def test_schedule_request_passes_auth_user():
    """Test that schedule_request_async receives auth_user from various endpoints."""
    from sky.server.requests import payloads

    auth_user = models.User(id='test-user-id', name='Test User')
    request = mock.MagicMock()
    request.state = mock.MagicMock()
    request.state.request_id = 'test-request-id'
    request.state.auth_user = auth_user

    # Test check endpoint
    check_body = payloads.CheckBody()
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.check(request, check_body)
        mock_schedule.assert_awaited_once()
        _, kwargs = mock_schedule.call_args
        assert kwargs['auth_user'] == auth_user

    # Test status endpoint
    status_body = payloads.StatusBody()
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.status(request, status_body)
        mock_schedule.assert_awaited_once()
        _, kwargs = mock_schedule.call_args
        assert kwargs['auth_user'] == auth_user

    # Test stop endpoint
    stop_body = payloads.StopOrDownBody(cluster_name='test-cluster')
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.stop(request, stop_body)
        mock_schedule.assert_awaited_once()
        _, kwargs = mock_schedule.call_args
        assert kwargs['auth_user'] == auth_user


@pytest.mark.asyncio
async def test_schedule_request_with_none_auth_user():
    """Test that endpoints work correctly when auth_user is None."""
    from sky.server.requests import payloads

    request = mock.MagicMock()
    request.state = mock.MagicMock()
    request.state.request_id = 'test-request-id'
    request.state.auth_user = None

    check_body = payloads.CheckBody()
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.check(request, check_body)
        mock_schedule.assert_awaited_once()
        _, kwargs = mock_schedule.call_args
        assert kwargs['auth_user'] is None


@pytest.mark.asyncio
async def test_prepare_request_passes_auth_user():
    """Test that prepare_request_async receives auth_user for streaming endpoints."""
    from sky.server.requests import payloads

    auth_user = models.User(id='test-user-id', name='Test User')
    request = mock.MagicMock()
    request.state = mock.MagicMock()
    request.state.request_id = 'test-request-id'
    request.state.auth_user = auth_user

    cluster_job_body = payloads.ClusterJobBody(cluster_name='test-cluster',
                                               job_id=1)
    background_tasks = fastapi.BackgroundTasks()

    mock_request_task = mock.MagicMock()
    mock_request_task.request_id = 'test-request-id'
    mock_request_task.log_path = '/tmp/test.log'

    with mock.patch('sky.server.requests.executor.prepare_request_async',
                    new_callable=mock.AsyncMock,
                    return_value=mock_request_task) as mock_prepare, \
         mock.patch('sky.server.requests.executor.execute_request_in_coroutine') as mock_execute, \
         mock.patch('sky.server.stream_utils.stream_response_for_long_request',
                    return_value=fastapi.responses.StreamingResponse(
                        content=iter([]),
                        media_type='text/plain')):
        mock_execute.return_value = executor.CoroutineTask(
            asyncio.create_task(asyncio.sleep(0)))

        await server.logs(request, cluster_job_body, background_tasks)

        mock_prepare.assert_awaited_once()
        _, kwargs = mock_prepare.call_args
        assert kwargs['auth_user'] == auth_user


@pytest.mark.asyncio
async def test_hook_logs_keeps_its_request_log(tmp_path, monkeypatch):
    """`/hook_logs` must not discard the request log it streams.

    Its client, ``sky.client.sdk.tail_hook_logs``, does not read the body
    this endpoint streams -- it re-reads the same log through
    ``/api/stream``. So a log discarded when the first response ends leaves
    that second read with nothing, and the hook output never reaches the
    user.

    ``stream_response_for_long_request`` is deliberately not mocked here: the
    default it applies is the whole point of the test, so the real streaming
    and log-discard path has to run. The log is placed where
    ``log_provider.discard_log`` would look for it (it resolves the path from
    the request id, not from ``log_path``), otherwise a discard would delete
    some other file and the assertion below could not fail.
    """
    from sky.server.requests import log_provider
    from sky.server.requests import payloads

    request_id = 'hook-logs-request-id'
    monkeypatch.setattr(server_constants, 'REQUEST_LOG_PATH_PREFIX',
                        str(tmp_path))
    log_path = log_provider.local_log_path(request_id,
                                           log_provider.RequestLogType.REQUEST)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text('hook-marker\nEVENT=stop\n')

    request = mock.MagicMock()
    request.state = mock.MagicMock()
    request.state.request_id = request_id
    request.state.auth_user = None

    request_task = mock.MagicMock()
    request_task.request_id = request_id
    request_task.log_path = log_path

    hook_logs_body = payloads.HookLogsBody(cluster_name='test-cluster',
                                           event='stop')
    background_tasks = fastapi.BackgroundTasks()

    async def _already_started(*args, **kwargs):
        """The request has left PENDING; yield nothing and return."""
        return
        yield ''  # pragma: no cover -- makes this an async generator

    with mock.patch('sky.server.requests.executor.prepare_request_async',
                    new_callable=mock.AsyncMock,
                    return_value=request_task), \
         mock.patch('sky.server.requests.executor.execute_request_in_coroutine'
                   ) as mock_execute, \
         mock.patch('sky.server.stream_utils.wait_for_request_to_start',
                    _already_started), \
         mock.patch('sky.server.requests.requests.get_request_status_async',
                    new_callable=mock.AsyncMock, return_value=None):
        mock_execute.return_value = executor.CoroutineTask(
            asyncio.create_task(asyncio.sleep(0)))

        response = await server.hook_logs(request, hook_logs_body,
                                          background_tasks)
        streamed = ''.join([chunk async for chunk in response.body_iterator])

    # The stream really ran -- without this the check below is vacuous.
    assert 'hook-marker' in streamed, streamed
    assert log_path.exists(), (
        'the /hook_logs request log was discarded when its response ended; '
        'sky.client.sdk.tail_hook_logs re-reads that log through /api/stream '
        'and would show the user nothing')


@pytest.mark.asyncio
async def test_launch_endpoint_passes_auth_user():
    """Test that launch endpoint passes auth_user to schedule_request_async."""
    auth_user = models.User(id='launch-user-id', name='Launch User')
    request = mock.MagicMock()
    request.state = mock.MagicMock()
    request.state.request_id = 'launch-request-id'
    request.state.auth_user = auth_user

    launch_body = payloads.LaunchBody(
        task='test_task_yaml',
        cluster_name='test-cluster',
    )

    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.launch(launch_body, request)
        mock_schedule.assert_awaited_once()
        args, kwargs = mock_schedule.call_args
        assert kwargs['auth_user'] == auth_user
        # request_id is passed as first positional argument
        assert args[0] == 'launch-request-id'


def _launch_request(client_host, headers=None):
    """A real request, so the loopback check runs unmocked."""
    request = fastapi.Request({
        'type': 'http',
        'client': (client_host, 12345),
        'headers': [(k.lower().encode(), v.encode())
                    for k, v in (headers or {}).items()],
    })
    request.state.request_id = 'launch-request-id'
    request.state.auth_user = None
    return request


_CONTROLLER_FIELDS = [
    {
        'is_launched_by_jobs_controller': True
    },
    {
        'is_launched_by_sky_serve_controller': True
    },
    {
        'extra_launch_context': {
            'managed_job_v1': {
                'min_nodes': 1
            }
        }
    },
    {
        'request_id': '11111111-1111-4111-8111-111111111111'
    },
]

_INTERNAL_TOKEN = 'internal-token'


@pytest.fixture
def deployed_server(monkeypatch):
    monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, _INTERNAL_TOKEN)
    monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '0')


@pytest.mark.asyncio
@pytest.mark.parametrize('fields', _CONTROLLER_FIELDS)
@pytest.mark.parametrize(
    'client_host,headers',
    [
        ('10.0.0.5', None),
        ('127.0.0.1', {
            'X-Forwarded-For': '203.0.113.7'
        }),
        # A same-host proxy, port-forward or sidecar on a deployed server.
        ('127.0.0.1', None),
        ('127.0.0.1', {
            server_constants.INTERNAL_AUTH_HEADER: 'wrong'
        }),
    ])
async def test_launch_rejects_controller_fields_from_remote(
        deployed_server, fields, client_host, headers):
    del deployed_server  # Used for its env.
    launch_body = payloads.LaunchBody(task='t', cluster_name='c', **fields)
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.launch(launch_body,
                                _launch_request(client_host, headers))
    assert exc_info.value.status_code == 403
    mock_schedule.assert_not_awaited()


async def _launch_with_controller_fields(request):
    launch_body = payloads.LaunchBody(task='t',
                                      cluster_name='c',
                                      is_launched_by_jobs_controller=True,
                                      is_launched_by_sky_serve_controller=True,
                                      extra_launch_context={'k': 'v'})
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.launch(launch_body, request)
    body = mock_schedule.call_args.kwargs['request_body']
    assert body.is_launched_by_jobs_controller
    assert body.is_launched_by_sky_serve_controller
    assert body.extra_launch_context == {'k': 'v'}


@pytest.mark.asyncio
async def test_launch_accepts_preallocated_request_id_from_internal_caller(
        deployed_server):
    del deployed_server  # Used for its env.
    preallocated_id = '11111111-1111-4111-8111-111111111111'
    launch_body = payloads.LaunchBody(
        task='t',
        cluster_name='c',
        is_launched_by_sky_serve_controller=True,
        request_id=preallocated_id,
    )
    request = _launch_request(
        '127.0.0.1', {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.launch(launch_body, request)
    assert request.state.request_id == preallocated_id
    assert mock_schedule.call_args.args[0] == preallocated_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'bad_id',
    [
        'not-a-uuid',
        '',
        'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'.upper(),
        # Non-version-4 UUID must be rejected as well.
        '11111111-1111-1111-8111-111111111111',
    ])
async def test_launch_rejects_non_canonical_uuid4_request_id(
        deployed_server, bad_id):
    del deployed_server  # Used for its env.
    launch_body = payloads.LaunchBody(
        task='t',
        cluster_name='c',
        is_launched_by_sky_serve_controller=True,
        request_id=bad_id,
    )
    request = _launch_request(
        '127.0.0.1', {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.launch(launch_body, request)
    assert exc_info.value.status_code == 400
    mock_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_launch_returns_409_when_preallocated_request_id_already_exists(
        deployed_server):
    """A delayed POST /launch for a fenced UUID4 returns 409 Conflict."""
    del deployed_server  # Used for its env.
    preallocated_id = '11111111-1111-4111-8111-111111111111'
    launch_body = payloads.LaunchBody(
        task='t',
        cluster_name='c',
        is_launched_by_sky_serve_controller=True,
        request_id=preallocated_id,
    )
    request = _launch_request(
        '127.0.0.1', {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
    with mock.patch(
            'sky.server.server.executor.schedule_request_async',
            new_callable=mock.AsyncMock,
            side_effect=server.exceptions.RequestAlreadyExistsError('fenced')):
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.launch(launch_body, request)
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_api_cancel_fence_missing_inserts_tombstones_for_uuid4s(
        deployed_server):
    """Trusted local fence_missing tombstones missing canonical UUID4 IDs."""
    del deployed_server  # Used for its env.
    uuid_id = '22222222-2222-4222-8222-222222222222'
    cancel_body = payloads.RequestCancelBody(
        request_ids=[uuid_id, 'legacy-non-uuid'],
        fence_missing=True,
    )
    request = _launch_request(
        '127.0.0.1', {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
    created = []

    async def fake_create_if_not_exists(req):
        created.append(req)
        return True

    with mock.patch('sky.server.server.requests_lib.create_if_not_exists_async',
                    side_effect=fake_create_if_not_exists), \
         mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.api_cancel(request, cancel_body)

    assert len(created) == 1
    assert created[0].request_id == uuid_id
    assert created[0].status == server.requests_lib.RequestStatus.CANCELLED
    assert created[0].finished_at is not None
    assert 'fence_missing' not in cancel_body.to_kwargs()
    mock_schedule.assert_awaited_once()


@pytest.mark.asyncio
async def test_api_cancel_fence_missing_rejects_remote_caller(deployed_server):
    del deployed_server  # Used for its env.
    cancel_body = payloads.RequestCancelBody(
        request_ids=['22222222-2222-4222-8222-222222222222'],
        fence_missing=True,
    )
    request = _launch_request('10.0.0.5')
    with mock.patch('sky.server.server.requests_lib.create_if_not_exists_async',
                    new_callable=mock.AsyncMock) as mock_create, \
         mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.api_cancel(request, cancel_body)
    assert exc_info.value.status_code == 403
    mock_create.assert_not_awaited()
    mock_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_cancel_fence_missing_rejects_empty_request_ids(
        deployed_server):
    del deployed_server  # Used for its env.
    cancel_body = payloads.RequestCancelBody(
        request_ids=[],
        fence_missing=True,
    )
    request = _launch_request(
        '127.0.0.1', {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.api_cancel(request, cancel_body)
    assert exc_info.value.status_code == 400
    mock_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_launch_accepts_controller_fields_from_internal_caller(
        deployed_server):
    """Consolidation-mode controllers send the server's own token."""
    del deployed_server  # Used for its env.
    await _launch_with_controller_fields(
        _launch_request(
            '127.0.0.1',
            {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN}))


@pytest.mark.asyncio
async def test_launch_accepts_controller_fields_from_loopback_on_local_server(
        monkeypatch):
    """A controller's own local server (no --deploy, loopback bind) keeps
    trusting loopback callers, which send no token."""
    monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '1')
    await _launch_with_controller_fields(_launch_request('127.0.0.1'))


@pytest.mark.asyncio
async def test_launch_accepts_plain_remote_launch():
    launch_body = payloads.LaunchBody(task='t', cluster_name='c')
    with mock.patch('sky.server.server.executor.schedule_request_async',
                    new_callable=mock.AsyncMock) as mock_schedule:
        await server.launch(launch_body, _launch_request('10.0.0.5'))
    mock_schedule.assert_awaited_once()


# --- Tests for cleanup_unreferenced_file_mounts ---

# A deterministic 64-char hex string used as a blob ID in tests.
_BLOB_HEX = 'a' * 64


def _make_blobs_dir(tmp_path: pathlib.Path,
                    user: str = 'userA') -> pathlib.Path:
    """Create the blobs directory structure under *tmp_path* and return it."""
    blobs_dir = tmp_path / user / 'file_mounts' / 'blobs'
    blobs_dir.mkdir(parents=True)
    return blobs_dir


def _create_blob(blobs_dir: pathlib.Path, blob_id: str,
                 mtime: float) -> pathlib.Path:
    """Create a blob extraction directory with the given *mtime*."""
    extraction_dir = blobs_dir / blob_id
    extraction_dir.mkdir(parents=True, exist_ok=True)
    (extraction_dir / 'placeholder.txt').write_text('test')
    os.utime(extraction_dir, (mtime, mtime))
    return extraction_dir


def _mock_sleep_cancel():
    """Return a side_effect for asyncio.sleep that cancels after one call.

    The first call lets the ``while True`` body execute once, then raises
    ``asyncio.CancelledError`` to break out of the loop.
    """
    call_count = 0

    async def _side_effect(_delay):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First call: the sleep *before* the first cleanup iteration.
            # Return immediately so we proceed to the GC pass.
            return
        # Second call (next iteration) – break out.
        raise asyncio.CancelledError

    return _side_effect


@pytest.mark.asyncio
async def test_cleanup_blobs_no_blobs_dir(tmp_path):
    """clients_dir exists but has no blobs subdirectory – should be a no-op."""
    # Create a user directory without the blobs sub-tree.
    user_dir = tmp_path / 'userA'
    user_dir.mkdir()

    with mock.patch.object(server_common, 'API_SERVER_CLIENT_DIR',
                           pathlib.Path(tmp_path)), \
         mock.patch('sky.server.requests.requests'
                    '.get_active_file_mounts_blob_ids') as mock_get, \
         mock.patch('asyncio.sleep',
                    side_effect=_mock_sleep_cancel()):
        with pytest.raises(asyncio.CancelledError):
            await server.cleanup_unreferenced_file_mounts()

    # get_active_file_mounts_blob_ids is called unconditionally, but
    # no blobs are deleted because there is no blobs directory.
    mock_get.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_blobs_active_blob_not_deleted(tmp_path):
    """A blob referenced by an active request must NOT be deleted,
    even if its mtime is older than the grace period."""
    blobs_dir = _make_blobs_dir(tmp_path, user='userA')
    old_mtime = time.time() - 7200  # 2 hours ago
    blob_path = _create_blob(blobs_dir, _BLOB_HEX, old_mtime)

    with mock.patch.object(server_common, 'API_SERVER_CLIENT_DIR',
                           pathlib.Path(tmp_path)), \
         mock.patch('sky.server.requests.requests'
                    '.get_active_file_mounts_blob_ids',
                    return_value={_BLOB_HEX}), \
         mock.patch('asyncio.sleep',
                    side_effect=_mock_sleep_cancel()):
        with pytest.raises(asyncio.CancelledError):
            await server.cleanup_unreferenced_file_mounts()

    assert blob_path.exists(), 'Active blob should not be deleted'


@pytest.mark.asyncio
async def test_cleanup_blobs_unreferenced_old_blob_deleted(tmp_path):
    """An unreferenced blob older than the 1-hour grace period IS deleted."""
    blobs_dir = _make_blobs_dir(tmp_path, user='userA')
    old_mtime = time.time() - 7200  # 2 hours ago
    extraction_dir = _create_blob(blobs_dir, _BLOB_HEX, old_mtime)

    with mock.patch.object(server_common, 'API_SERVER_CLIENT_DIR',
                           pathlib.Path(tmp_path)), \
         mock.patch('sky.server.requests.requests'
                    '.get_active_file_mounts_blob_ids',
                    return_value=set()), \
         mock.patch('asyncio.sleep',
                    side_effect=_mock_sleep_cancel()):
        with pytest.raises(asyncio.CancelledError):
            await server.cleanup_unreferenced_file_mounts()

    assert not extraction_dir.exists(
    ), 'Unreferenced old blob should be deleted'


@pytest.mark.asyncio
async def test_cleanup_blobs_unreferenced_recent_blob_not_deleted(tmp_path):
    """An unreferenced blob within the grace period (recent) is NOT deleted."""
    blobs_dir = _make_blobs_dir(tmp_path, user='userA')
    recent_mtime = time.time() - 60  # 1 minute ago (well within grace)
    blob_path = _create_blob(blobs_dir, _BLOB_HEX, recent_mtime)

    with mock.patch.object(server_common, 'API_SERVER_CLIENT_DIR',
                           pathlib.Path(tmp_path)), \
         mock.patch('sky.server.requests.requests'
                    '.get_active_file_mounts_blob_ids',
                    return_value=set()), \
         mock.patch('asyncio.sleep',
                    side_effect=_mock_sleep_cancel()):
        with pytest.raises(asyncio.CancelledError):
            await server.cleanup_unreferenced_file_mounts()

    assert blob_path.exists(), (
        'Unreferenced but recent blob should not be deleted')


@pytest.mark.asyncio
async def test_cleanup_blobs_blob_of_live_service_not_deleted(tmp_path):
    """A blob that a service or pool still launches replicas from must NOT be
    deleted once the request that created the service has finished."""
    blobs_dir = _make_blobs_dir(tmp_path, user='userA')
    old_mtime = time.time() - 7200  # 2 hours ago
    blob_path = _create_blob(blobs_dir, _BLOB_HEX, old_mtime)

    with mock.patch.object(server_common, 'API_SERVER_CLIENT_DIR',
                           pathlib.Path(tmp_path)), \
         mock.patch('sky.server.requests.requests'
                    '.get_active_file_mounts_blob_ids',
                    return_value=set()), \
         mock.patch('sky.jobs.state.get_active_file_mounts_blob_ids',
                    return_value=set()), \
         mock.patch('sky.serve.serve_state.get_active_file_mounts_blob_ids',
                    return_value={_BLOB_HEX}), \
         mock.patch('asyncio.sleep',
                    side_effect=_mock_sleep_cancel()):
        with pytest.raises(asyncio.CancelledError):
            await server.cleanup_unreferenced_file_mounts()

    assert blob_path.exists(), 'Blob of a live service should not be deleted'


@pytest.fixture
def _jobs_db(tmp_path, monkeypatch):
    """An isolated SQLite managed-jobs DB (as in jobs/test_state.py)."""
    db_path = tmp_path / 'managed_jobs_testing.db'
    engine = sqlalchemy.create_engine(f'sqlite:///{db_path}')
    async_engine = sqlalchemy_asyncio.create_async_engine(
        f'sqlite+aiosqlite:///{db_path}', connect_args={'timeout': 30})

    @contextlib.contextmanager
    def _tmp_db_lock(_section: str):
        with filelock.FileLock(str(tmp_path / f'.{_section}.lock'), timeout=10):
            yield

    monkeypatch.setattr(managed_job_state.migration_utils, 'db_lock',
                        _tmp_db_lock)
    monkeypatch.setattr(managed_job_state._db_manager, '_engine', engine)
    monkeypatch.setattr(managed_job_state._db_manager, '_engine_async',
                        async_engine)
    managed_job_state.create_table(engine)
    yield engine


def _add_pending_job(blob_id):
    job_id = managed_job_state.set_job_info_without_job_id(
        name='j',
        workspace='default',
        entrypoint='sky jobs launch',
        pool=None,
        pool_hash=None,
        user_hash='userA',
        file_mounts_blob_id=blob_id)
    managed_job_state.set_pending(job_id, 0, 'task', 'r', '{}', None,
                                  time.time())


@pytest.mark.asyncio
async def test_cleanup_blobs_live_job_pins_only_the_blob_it_recorded(
        tmp_path, _jobs_db):
    """A live job whose sources were staged to a bucket records no blob, so its
    upload is reclaimed after the grace period. A live job that still reads
    its blob keeps it."""
    clients_dir = tmp_path / 'clients'
    blobs_dir = _make_blobs_dir(clients_dir, user='userA')
    old_mtime = time.time() - 7200  # 2 hours ago
    staged_blob_id = 'c' * 64
    read_blob = _create_blob(blobs_dir, _BLOB_HEX, old_mtime)
    staged_blob = _create_blob(blobs_dir, staged_blob_id, old_mtime)
    _add_pending_job(_BLOB_HEX)
    _add_pending_job(None)

    with mock.patch.object(server_common, 'API_SERVER_CLIENT_DIR',
                           clients_dir), \
         mock.patch('sky.server.requests.requests'
                    '.get_active_file_mounts_blob_ids',
                    return_value=set()), \
         mock.patch('sky.serve.serve_state.get_active_file_mounts_blob_ids',
                    return_value=set()), \
         mock.patch('asyncio.sleep',
                    side_effect=_mock_sleep_cancel()):
        with pytest.raises(asyncio.CancelledError):
            await server.cleanup_unreferenced_file_mounts()

    assert read_blob.exists(), 'Blob a live job reads should not be deleted'
    assert not staged_blob.exists(), (
        'Blob of a job staged to a bucket should be deleted')


# --- Tests for _resolve_dynamic_route ---

# A minimal routes manifest matching the real Next.js dashboard build output.
_TEST_ROUTES_MANIFEST = {
    'dynamicRoutes': [
        {
            'page': '/clusters/[cluster]',
            'regex': '^/clusters/([^/]+?)(?:/)?$'
        },
        {
            'page': '/clusters/[cluster]/[job]',
            'regex': '^/clusters/([^/]+?)/([^/]+?)(?:/)?$'
        },
        {
            'page': '/infra/[context]',
            'regex': '^/infra/([^/]+?)(?:/)?$'
        },
        {
            'page': '/jobs/pools/[pool]',
            'regex': '^/jobs/pools/([^/]+?)(?:/)?$'
        },
        {
            'page': '/jobs/[job]',
            'regex': '^/jobs/([^/]+?)(?:/)?$'
        },
        {
            'page': '/jobs/[job]/[task]',
            'regex': '^/jobs/([^/]+?)/([^/]+?)(?:/)?$'
        },
        {
            'page': '/plugins/[...slug]',
            'regex': '^/plugins/(.+?)(?:/)?$'
        },
        {
            'page': '/recipes/[recipe]',
            'regex': '^/recipes/([^/]+?)(?:/)?$'
        },
        {
            'page': '/volumes/[volume]',
            'regex': '^/volumes/([^/]+?)(?:/)?$'
        },
        {
            'page': '/workspaces/[name]',
            'regex': '^/workspaces/([^/]+?)(?:/)?$'
        },
        {
            'page': '/[...path]',
            'regex': '^/(.+?)(?:/)?$'
        },
    ]
}


def _build_dashboard_tree(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create a directory tree mimicking the Next.js dashboard build output."""
    d = tmp_path / 'dashboard'
    d.mkdir()
    # Write the routes manifest
    (d / 'routes-manifest.json').write_text(json.dumps(_TEST_ROUTES_MANIFEST))
    # Top-level files
    (d / 'index.html').write_text('')
    (d / '[...path].html').write_text('')
    # clusters
    (d / 'clusters').mkdir()
    (d / 'clusters' / '[cluster].html').write_text('')
    cluster_dynamic = d / 'clusters' / '[cluster]'
    cluster_dynamic.mkdir()
    (cluster_dynamic / '[job].html').write_text('')
    # infra
    (d / 'infra').mkdir()
    (d / 'infra' / '[context].html').write_text('')
    # jobs
    (d / 'jobs').mkdir()
    (d / 'jobs' / '[job].html').write_text('')
    job_dynamic = d / 'jobs' / '[job]'
    job_dynamic.mkdir()
    (job_dynamic / '[task].html').write_text('')
    pools = d / 'jobs' / 'pools'
    pools.mkdir()
    (pools / '[pool].html').write_text('')
    # plugins (catch-all)
    (d / 'plugins').mkdir()
    (d / 'plugins' / '[...slug].html').write_text('')
    # recipes
    (d / 'recipes').mkdir()
    (d / 'recipes' / '[recipe].html').write_text('')
    # volumes
    (d / 'volumes').mkdir()
    (d / 'volumes' / '[volume].html').write_text('')
    # workspaces
    (d / 'workspaces').mkdir()
    (d / 'workspaces' / '[name].html').write_text('')
    return d


class TestResolveDynamicRoute:
    """Tests for _resolve_dynamic_route using the routes manifest."""

    @pytest.fixture(autouse=True)
    def _clear_routes_cache(self):
        """Reset the cached dynamic routes between tests."""
        server._DYNAMIC_ROUTES = None
        yield
        server._DYNAMIC_ROUTES = None

    def test_single_dynamic_segment(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d),
                                                   'clusters/my-cluster')
        assert result is not None
        assert result.endswith('[cluster].html')

    def test_nested_dynamic_segments(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'jobs/123/456')
        assert result is not None
        assert result.endswith('[task].html')

    def test_literal_dir_over_dynamic(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'jobs/pools/my-pool')
        assert result is not None
        assert result.endswith('[pool].html')
        assert 'pools' in result

    def test_catchall_route(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'plugins/foo/bar')
        assert result is not None
        assert result.endswith('[...slug].html')

    def test_catchall_single_segment(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'plugins/foo')
        assert result is not None
        assert result.endswith('[...slug].html')

    def test_root_catchall_for_unknown_path(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'unknown/deep/path')
        assert result is not None
        assert result.endswith('[...path].html')

    def test_infra_dynamic(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'infra/k8s')
        assert result is not None
        assert result.endswith('[context].html')

    def test_volumes_dynamic(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'volumes/my-vol')
        assert result is not None
        assert result.endswith('[volume].html')

    def test_workspaces_dynamic(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'workspaces/my-ws')
        assert result is not None
        assert result.endswith('[name].html')

    def test_recipes_dynamic(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'recipes/my-recipe')
        assert result is not None
        assert result.endswith('[recipe].html')

    def test_nested_cluster_job(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(
                str(d), 'clusters/my-cluster/job-42')
        assert result is not None
        assert result.endswith('[job].html')

    def test_no_match_returns_none(self, tmp_path):
        d = tmp_path / 'empty'
        d.mkdir()
        # No manifest, no routes
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'anything')
        assert result is None

    def test_single_unknown_segment_uses_root_catchall(self, tmp_path):
        d = _build_dashboard_tree(tmp_path)
        with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
            result = server._resolve_dynamic_route(str(d), 'cron')
        assert result is not None
        assert result.endswith('[...path].html')


# --- Tests for serve_dashboard _next/ asset handling ---


@pytest.mark.asyncio
async def test_serve_dashboard_missing_next_asset_returns_404_no_store(
        tmp_path):
    """Missing _next/ asset 404s with Cache-Control: no-store, not index.html."""
    d = _build_dashboard_tree(tmp_path)
    request = mock.MagicMock(spec=fastapi.Request)

    with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)):
        with pytest.raises(fastapi.HTTPException) as exc_info:
            await server.serve_dashboard(
                request, full_path='_next/static/chunks/missing-abc123.js')

    assert exc_info.value.status_code == 404
    assert exc_info.value.headers.get('Cache-Control') == 'no-store'


@pytest.mark.asyncio
async def test_serve_dashboard_client_route_falls_back_to_index(tmp_path):
    """Client-side routes (no extension) fall through to index.html, not 404."""
    d = _build_dashboard_tree(tmp_path)
    request = mock.MagicMock(spec=fastapi.Request)

    with mock.patch.object(server_constants, 'DASHBOARD_DIR', str(d)), \
         mock.patch('sky.server.server._serve_html_with_nonce',
                    return_value=fastapi.responses.HTMLResponse(
                        content='<html/>', status_code=200)):
        response = await server.serve_dashboard(request, full_path='clusters')

    assert response.status_code == 200


def _api_get_dummy_entrypoint():
    """Module-level entrypoint so Request.encode() can pickle it."""
    pass


def test_api_get_endpoint_serializes_request_payload(monkeypatch):
    """/api/get returns a JSON-serialized RequestPayload over the wire.

    Guards the response serialization path: after removing the deprecated
    ORJSONResponse response_class, FastAPI must natively serialize the
    returned Pydantic RequestPayload model into valid JSON.
    """
    from fastapi.testclient import TestClient

    from sky.server.requests import payloads
    from sky.server.requests import requests as requests_lib

    created_at = 1234567890.0
    request = requests_lib.Request(
        request_id='test-req-123',
        name='test-request',
        entrypoint=_api_get_dummy_entrypoint,
        request_body=payloads.RequestBody(),
        status=requests_lib.RequestStatus.SUCCEEDED,
        created_at=created_at,
        user_id='user-123',
    )

    async def fake_expand(request_id, scope_user_id=None):
        return request_id

    async def fake_status(request_id, include_msg=False):
        return requests_lib.StatusWithMsg(
            status=requests_lib.RequestStatus.SUCCEEDED)

    async def fake_get_request(request_id):
        return request

    monkeypatch.setattr(server, 'get_expanded_request_id', fake_expand)
    monkeypatch.setattr(requests_lib, 'get_request_status_async', fake_status)
    monkeypatch.setattr(requests_lib, 'get_request_async', fake_get_request)

    client = TestClient(server.app)
    response = client.get('/api/get', params={'request_id': 'test-req-123'})

    assert response.status_code == 200
    data = response.json()
    assert data['request_id'] == 'test-req-123'
    assert data['name'] == 'test-request'
    assert data['status'] == 'SUCCEEDED'
    assert data['created_at'] == created_at
    assert data['user_id'] == 'user-123'


def _make_interrupted_request(with_error: bool):
    from sky import exceptions
    from sky.server.requests import payloads
    from sky.server.requests import requests as requests_lib

    request = requests_lib.Request(
        request_id='interrupted-req',
        name='test-request',
        entrypoint=_api_get_dummy_entrypoint,
        request_body=payloads.RequestBody(),
        status=requests_lib.RequestStatus.CANCELLED,
        created_at=1234567890.0,
        user_id='user-123',
        should_retry=True,
    )
    if with_error:
        request.set_error(
            exceptions.RequestInterruptedError(
                'Request was interrupted by an API server restart.'))
    return request


def _mount_api_get_request(monkeypatch, request):
    from sky.server.requests import requests as requests_lib

    async def fake_expand(request_id, scope_user_id=None):
        return request_id

    async def fake_status(request_id, include_msg=False):
        return requests_lib.StatusWithMsg(
            status=requests_lib.RequestStatus.CANCELLED)

    async def fake_get_request(request_id):
        return request

    monkeypatch.setattr(server, 'get_expanded_request_id', fake_expand)
    monkeypatch.setattr(requests_lib, 'get_request_status_async', fake_status)
    monkeypatch.setattr(requests_lib, 'get_request_async', fake_get_request)


def test_api_get_interrupted_request_returns_terminal_error(monkeypatch):
    """/api/get surfaces the stored error of an interrupted request.

    Interrupted requests are terminal (the server does not re-execute them
    after a restart), so /api/get must return the stored error instead of a
    retryable 503 -- otherwise clients keep polling /api/get forever while
    the request will never produce a result.
    """
    from fastapi.testclient import TestClient

    from sky import exceptions
    from sky.server.requests import payloads
    from sky.server.requests import requests as requests_lib

    request = _make_interrupted_request(with_error=True)
    _mount_api_get_request(monkeypatch, request)

    client = TestClient(server.app)
    response = client.get('/api/get', params={'request_id': 'interrupted-req'})

    assert response.status_code == 500
    # The client SDK decodes the detail payload and raises the error object;
    # verify it round-trips to RequestInterruptedError.
    payload = payloads.RequestPayload(**response.json()['detail'])
    decoded = requests_lib.Request.decode(payload)
    error = decoded.get_error()
    assert error is not None
    assert isinstance(error['object'], exceptions.RequestInterruptedError)


def test_api_get_interrupted_request_without_error_synthesizes_error(
        monkeypatch):
    """Interrupted rows without a stored error get a synthesized one.

    Rows written by servers that predate the stored-error behavior —
    including the draining side of the rolling update that ships it — carry
    bare should_retry. /api/get synthesizes the same terminal error at read
    time so those rows stop 503ing immediately on deploy.
    """
    from fastapi.testclient import TestClient

    from sky import exceptions
    from sky.server.requests import payloads
    from sky.server.requests import requests as requests_lib

    request = _make_interrupted_request(with_error=False)
    _mount_api_get_request(monkeypatch, request)

    client = TestClient(server.app)
    response = client.get('/api/get', params={'request_id': 'interrupted-req'})

    assert response.status_code == 500
    payload = payloads.RequestPayload(**response.json()['detail'])
    decoded = requests_lib.Request.decode(payload)
    error = decoded.get_error()
    assert error is not None
    assert isinstance(error['object'], exceptions.RequestInterruptedError)


@pytest.mark.parametrize('outcome', ['success', 'error', 'should_retry'])
def test_api_get_never_returns_request_body(monkeypatch, outcome):
    """A body built on the server holds the server's env; /api/get must not
    return it in any branch, and the client must still decode the reply."""
    from fastapi.testclient import TestClient

    from sky import exceptions
    from sky.server.requests import payloads
    from sky.server.requests import requests as requests_lib

    monkeypatch.setenv('SKYPILOT_UT_ENV_CANARY', 'server-canary')
    request = _make_interrupted_request(with_error=outcome == 'error')
    request.request_body = payloads.RequestBody()
    assert 'server-canary' in request.request_body.model_dump_json()
    if outcome == 'success':
        request.status = requests_lib.RequestStatus.SUCCEEDED
        request.should_retry = False
        request.set_return_value('result')
    _mount_api_get_request(monkeypatch, request)

    response = TestClient(server.app).get(
        '/api/get', params={'request_id': 'interrupted-req'})

    if outcome == 'success':
        assert response.status_code == 200
        payload = payloads.RequestPayload(**response.json())
    else:
        assert response.status_code == 500
        payload = payloads.RequestPayload(**response.json()['detail'])
    assert payload.request_body == server_constants.EMPTY_PICKLED_VALUE
    decoded = requests_lib.Request.decode(payload)
    assert decoded.request_body is None
    if outcome == 'success':
        assert decoded.get_return_value() == 'result'
    else:
        assert isinstance(decoded.get_error()['object'],
                          exceptions.RequestInterruptedError)
    # Response only: the stored request keeps its body.
    assert 'server-canary' in request.request_body.model_dump_json()


def test_dashboard_config_endpoint_serializes_external_links(monkeypatch):
    """/dashboard_config returns JSON-serialized dashboard settings.

    Guards the response serialization path after removing the deprecated
    ORJSONResponse response_class: FastAPI must natively serialize the
    returned dict into valid JSON.
    """
    from fastapi.testclient import TestClient

    from sky import skypilot_config

    monkeypatch.setattr(
        skypilot_config, 'get_nested', lambda keys, default: [{
            'label': 'Grafana',
            'regex': 'https://grafana.example.com/.*'
        }, {
            'label': 'Ray Dashboard',
            'url': 'https://ray.internal.example.com/dashboard/${cluster_name}'
        }, {
            'label': 'Malformed entry without regex or url',
        }])
    monkeypatch.setattr(server, '_get_local_contexts',
                        lambda user: ['kind-local-named'])

    client = TestClient(server.app)
    response = client.get('/dashboard_config')

    assert response.status_code == 200
    data = response.json()
    assert data == {
        'external_links': [{
            'label': 'Grafana',
            'regex': 'https://grafana.example.com/.*'
        }, {
            'label': 'Ray Dashboard',
            'url': 'https://ray.internal.example.com/dashboard/${cluster_name}'
        }],
        'local_contexts': ['kind-local-named'],
    }


def test_dashboard_config_endpoint_returns_context_display_names(monkeypatch):
    """/dashboard_config carries the configured context display names."""
    from fastapi.testclient import TestClient

    from sky import skypilot_config

    def _get_nested(keys, default):
        if tuple(keys) == ('kubernetes', 'context_configs'):
            return {
                'cluster-a1b2c3d4': {
                    'display_name': 'training-prod'
                },
                'cluster-without-name': {
                    'namespace': 'team-a'
                },
            }
        return default

    monkeypatch.setattr(skypilot_config, 'get_nested', _get_nested)
    monkeypatch.setattr(server, '_get_local_contexts', lambda user: [])

    client = TestClient(server.app)
    response = client.get('/dashboard_config')

    assert response.status_code == 200
    assert response.json() == {
        'external_links': [],
        'local_contexts': [],
        'context_display_names': {
            'cluster-a1b2c3d4': 'training-prod'
        },
    }


def test_dashboard_config_endpoint_sanitizes_scope(monkeypatch):
    """/dashboard_config passes through valid scopes and drops bad ones.

    Unknown scope values are filtered out and a scope with no valid values
    left (or of the wrong type) is omitted entirely, so the dashboard only
    ever sees recognized scopes.
    """
    from fastapi.testclient import TestClient

    from sky import skypilot_config

    monkeypatch.setattr(
        skypilot_config, 'get_nested', lambda keys, default: [{
            'label': 'Ray Dashboard',
            'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
            'scope': ['cluster'],
        }, {
            'label': 'Experiment Platform',
            'url': 'https://exp.internal.example.com/jobs/${job_id}',
            'scope': ['jobs', 'not-a-page'],
        }, {
            'label': 'Grafana',
            'regex': 'https://grafana.example.com/.*',
            'scope': ['not-a-page'],
        }, {
            'label': 'Wiki',
            'url': 'https://wiki.internal.example.com',
            'scope': 'cluster',
        }])
    monkeypatch.setattr(server, '_get_local_contexts', lambda user: [])

    client = TestClient(server.app)
    response = client.get('/dashboard_config')

    assert response.status_code == 200
    data = response.json()
    assert data['external_links'] == [{
        'label': 'Ray Dashboard',
        'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
        'scope': ['cluster'],
    }, {
        'label': 'Experiment Platform',
        'url': 'https://exp.internal.example.com/jobs/${job_id}',
        'scope': ['jobs'],
    }, {
        'label': 'Grafana',
        'regex': 'https://grafana.example.com/.*',
    }, {
        'label': 'Wiki',
        'url': 'https://wiki.internal.example.com',
    }]


def test_dashboard_config_endpoint_omits_local_contexts_on_failure(monkeypatch):
    """A broken local-context detection must not break /dashboard_config.

    The key is omitted (rather than returned as []) so the dashboard can
    distinguish "detection failed, use the in-cluster default" from
    "there are genuinely no local contexts".
    """
    from fastapi.testclient import TestClient

    from sky import skypilot_config

    monkeypatch.setattr(skypilot_config, 'get_nested',
                        lambda keys, default: default)

    def _boom(user):
        raise RuntimeError('kubeconfig exploded')

    monkeypatch.setattr(server, '_get_local_contexts', _boom)

    client = TestClient(server.app)
    response = client.get('/dashboard_config')

    assert response.status_code == 200
    data = response.json()
    assert data == {'external_links': []}
    assert 'local_contexts' not in data


# --- Tests for _prune_sky_logs (~/sky_logs GC) ---


def _touch_dir(path: pathlib.Path, mtime: float) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / 'provision.log').write_text('log')
    os.utime(path, (mtime, mtime))
    return path


def _touch_file(path: pathlib.Path, mtime: float) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('log')
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def _no_provision_log_paths(monkeypatch):
    monkeypatch.setattr(server.global_user_state,
                        'get_all_cluster_provision_log_paths', lambda: [])


def test_prune_sky_logs_removes_only_expired_provision_dirs(
        tmp_path, monkeypatch, _no_provision_log_paths):
    """Old sky-* dirs are pruned; fresh ones and non sky-* dirs are kept."""
    monkeypatch.setattr(constants, 'SKY_LOGS_DIRECTORY', str(tmp_path))
    now = 1_000_000.0
    old = _touch_dir(tmp_path / 'sky-2020-01-01-00-00-00-000000', now - 10_000)
    fresh = _touch_dir(tmp_path / 'sky-2020-01-02-00-00-00-000000', now - 100)
    job_dir = _touch_dir(tmp_path / '1-my-job', now - 10_000)
    api_dir = _touch_dir(tmp_path / 'api_server', now - 10_000)

    removed = server._prune_sky_logs(cutoff=now - 5_000)

    assert removed == 1
    assert not old.exists()
    assert fresh.exists()
    assert job_dir.exists()
    assert api_dir.exists()


def test_prune_sky_logs_keeps_live_cluster_provision_dirs(
        tmp_path, monkeypatch):
    """Expired dirs referenced by an existing cluster survive the sweep."""
    monkeypatch.setattr(constants, 'SKY_LOGS_DIRECTORY', str(tmp_path))
    now = 1_000_000.0
    live = _touch_dir(tmp_path / 'sky-2020-01-01-00-00-00-000000', now - 10_000)
    orphan = _touch_dir(tmp_path / 'sky-2020-01-01-11-11-11-111111',
                        now - 10_000)
    monkeypatch.setattr(server.global_user_state,
                        'get_all_cluster_provision_log_paths',
                        lambda: [str(live / 'provision.log')])

    removed = server._prune_sky_logs(cutoff=now - 5_000)

    assert removed == 1
    assert live.exists()
    assert not orphan.exists()


def test_prune_sky_logs_removes_expired_file_upload_logs(
        tmp_path, monkeypatch, _no_provision_log_paths):
    """Old ~/sky_logs/file_uploads/*.log files are pruned by mtime."""
    monkeypatch.setattr(constants, 'SKY_LOGS_DIRECTORY', str(tmp_path))
    now = 1_000_000.0
    old_log = _touch_file(tmp_path / 'file_uploads' / 'sky-old.log',
                          now - 10_000)
    fresh_log = _touch_file(tmp_path / 'file_uploads' / 'sky-fresh.log',
                            now - 100)

    removed = server._prune_sky_logs(cutoff=now - 5_000)

    assert removed == 1
    assert not old_log.exists()
    assert fresh_log.exists()


def test_prune_sky_logs_records_metrics(tmp_path, monkeypatch,
                                        _no_provision_log_paths):
    """A sweep publishes the entry population, its duration and what it removed.

    The entry gauge counts every top-level entry the scandir loop walks, not
    just the expired ones, since that population is what the sweep costs.
    """
    monkeypatch.setattr(constants, 'SKY_LOGS_DIRECTORY', str(tmp_path))
    monkeypatch.setattr(server.metrics_utils, 'METRICS_ENABLED', True)
    now = 1_000_000.0
    _touch_dir(tmp_path / 'sky-2020-01-01-00-00-00-000000', now - 10_000)
    _touch_dir(tmp_path / 'sky-2020-01-02-00-00-00-000000', now - 100)
    _touch_dir(tmp_path / 'api_server', now - 10_000)
    pid = {'pid': str(os.getpid())}
    pruned_before = prom.REGISTRY.get_sample_value(
        'sky_apiserver_sky_logs_pruned_entries_total') or 0.0

    removed = server._prune_sky_logs(cutoff=now - 5_000)

    assert removed == 1
    assert prom.REGISTRY.get_sample_value(
        'sky_apiserver_sky_logs_top_level_entries', pid) == 3
    assert prom.REGISTRY.get_sample_value(
        'sky_apiserver_sky_logs_pruned_entries_total') - pruned_before == 1
    assert prom.REGISTRY.get_sample_value(
        'sky_apiserver_sky_logs_prune_duration_seconds', pid) >= 0
    assert prom.REGISTRY.get_sample_value(
        'sky_apiserver_sky_logs_fs_used_bytes', pid) > 0


def test_prune_sky_logs_does_not_follow_symlinks(tmp_path, monkeypatch,
                                                 _no_provision_log_paths):
    """Symlinks are never traversed, so their targets are left untouched."""
    monkeypatch.setattr(constants, 'SKY_LOGS_DIRECTORY', str(tmp_path))
    now = 1_000_000.0
    outside = _touch_dir(tmp_path / 'outside' / 'target', now - 10_000)
    (tmp_path / 'sky-2020-01-01-00-00-00-000000').symlink_to(outside)
    outside_file = _touch_file(tmp_path / 'outside' / 'target.log',
                               now - 10_000)
    (tmp_path / 'file_uploads').mkdir()
    (tmp_path / 'file_uploads' / 'sky-link.log').symlink_to(outside_file)

    removed = server._prune_sky_logs(cutoff=now - 5_000)

    assert removed == 0
    assert outside.exists()
    assert outside_file.exists()


def test_prune_sky_logs_missing_dir_is_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, 'SKY_LOGS_DIRECTORY',
                        str(tmp_path / 'does-not-exist'))
    assert server._prune_sky_logs(cutoff=1_000_000.0) == 0


@pytest.mark.asyncio
async def test_cleanup_sky_logs_reads_reloaded_retention_in_to_thread(
        monkeypatch):
    """A config swap done by reload_config inside asyncio.to_thread must be
    visible to the subsequent get_nested on the loop thread.

    cleanup_sky_logs runs the blocking reload off-loop with
    `await asyncio.to_thread(skypilot_config.reload_config)` and then reads
    retention_hours back on the loop thread. This guards the cross-thread
    visibility the daemon relies on: a config swap performed in the
    to_thread worker must reach the on-loop get_nested, or the daemon would
    prune on a stale retention.

    The real reload_config's source I/O (file read / DB SELECT) is stubbed
    here to keep the unit test env/DB-free; its swap tail
    (_set_loaded_config, the mechanism the real reload uses) and the real
    get_nested read are exercised unchanged through the real cleanup_sky_logs
    + real asyncio.to_thread.
    """
    from sky import skypilot_config

    fresh_retention = 7
    # Stale value (2) so a successful reload is observable: if the swap never
    # reaches get_nested, the assertion below sees 2 instead of 7.
    stale = config_utils.Config()
    stale.set_nested(('api_server', 'logs_retention_hours'), 2)
    # Swap in the stale config through the real accessor and let monkeypatch
    # restore the original value at teardown: the loaded config is
    # process-global, and leaving a swapped value behind would leak into
    # later tests in this xdist worker (including when this test fails).
    loaded_context = skypilot_config._get_config_context()
    monkeypatch.setattr(loaded_context, 'config', stale)

    def fake_reload():
        # Mirrors the tail of the real _reload_config_as_server: build the
        # new config and swap it in with _set_loaded_config. Runs from inside
        # asyncio.to_thread, i.e. a worker thread.
        cfg = config_utils.Config()
        cfg.set_nested(('api_server', 'logs_retention_hours'), fresh_retention)
        skypilot_config._set_loaded_config(cfg)

    monkeypatch.setattr(server.skypilot_config, 'reload_config', fake_reload)

    observed_cutoffs = []

    def fake_prune(cutoff):
        observed_cutoffs.append(cutoff)
        return 0

    monkeypatch.setattr(server, '_prune_sky_logs', fake_prune)

    # asyncio.sleep is the while-True's last statement, outside the try/except,
    # so raising a BaseException here exits cleanup_sky_logs after exactly one
    # iteration; a BaseException subclass is chosen so the daemon's broad
    # `except Exception` cannot swallow it.
    class _StopLoop(BaseException):
        pass

    async def bail(_seconds):
        raise _StopLoop

    # No-op the daemon's startup jitter first: it awaits asyncio.sleep before
    # the loop, so the patched sleep below would otherwise raise _StopLoop
    # before a single iteration ran and the reload would never be exercised.
    async def _noop_jitter(*_args, **_kwargs):
        pass

    monkeypatch.setattr(server.asyncio_utils, 'sleep_startup_jitter',
                        _noop_jitter)
    monkeypatch.setattr(server.asyncio, 'sleep', bail)

    with pytest.raises(_StopLoop):
        await server.cleanup_sky_logs()

    # reload ran in a worker thread; get_nested ran on the loop thread.
    assert skypilot_config.get_nested(('api_server', 'logs_retention_hours'),
                                      -1) == fresh_retention
    assert len(observed_cutoffs) == 1
    expected_cutoff = time.time() - fresh_retention * 3600
    assert abs(observed_cutoffs[0] - expected_cutoff) < 2


# --- Tests for cleanup_clients_tmp (client tmp dir GC) ---


def _set_download_tmp_base(monkeypatch, base) -> None:
    storage = mock.Mock()
    storage.download_tmp_base_dir.return_value = base
    monkeypatch.setattr(server.bs, 'get_blob_storage', lambda: storage)


async def _run_one_cleanup_pass(monkeypatch, daemon) -> None:
    """Run a single pass of an hourly cleanup daemon, then stop it."""
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) > 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(server.asyncio, 'sleep', fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await daemon()


@pytest.mark.asyncio
async def test_cleanup_clients_tmp_removes_expired_dirs(tmp_path, monkeypatch):
    """Expired per-user entries go; fresh ones stay."""
    tmp_base = tmp_path / 'clients'
    _set_download_tmp_base(monkeypatch, str(tmp_base))
    now = time.time()
    logs = _touch_dir(tmp_base / 'user1' / 'sky_logs', now - 10_000)
    # Legacy task YAMLs live in a dir, so they go with the dir sweep.
    tasks = _touch_dir(tmp_base / 'user1' / 'tasks', now - 10_000)
    fresh = _touch_dir(tmp_base / 'user1' / 'file_mounts', now - 10)

    await _run_one_cleanup_pass(monkeypatch, server.cleanup_clients_tmp)

    assert not logs.exists()
    assert not tasks.exists()
    assert fresh.exists()


@pytest.mark.asyncio
async def test_cleanup_clients_tmp_removes_translated_yamls_of_any_age(
        tmp_path, monkeypatch):
    """*_translated.yaml is deprecated, so age does not matter."""
    tmp_base = tmp_path / 'clients'
    _set_download_tmp_base(monkeypatch, str(tmp_base))
    now = time.time()
    old = _touch_file(tmp_base / 'user1' / 'abc_translated.yaml', now - 10_000)
    fresh = _touch_file(tmp_base / 'user1' / 'def_translated.yaml', now)
    other = _touch_file(tmp_base / 'user1' / 'config.yaml', now - 10_000)

    await _run_one_cleanup_pass(monkeypatch, server.cleanup_clients_tmp)

    assert not old.exists()
    assert not fresh.exists()
    assert other.exists()


@pytest.mark.asyncio
async def test_cleanup_clients_tmp_noop_without_download_tmp_base(
        tmp_path, monkeypatch):
    """Backends sharing the persistent log dir need no cleanup."""
    _set_download_tmp_base(monkeypatch, None)
    kept = _touch_file(tmp_path / 'user1' / 'abc_translated.yaml',
                       time.time() - 10_000)

    await _run_one_cleanup_pass(monkeypatch, server.cleanup_clients_tmp)

    assert kept.exists()


class _FakeTask:
    """Minimal stand-in for a Request row (only the fields get_expanded uses)."""

    def __init__(self, request_id, user_id):
        self.request_id = request_id
        self.user_id = user_id


@pytest.mark.asyncio
async def test_get_expanded_request_id_scopes_to_owner(monkeypatch):
    all_tasks = [_FakeTask('abc-alice', 'alice'), _FakeTask('abc-bob', 'bob')]

    async def fake_prefix(prefix, fields=None):
        matched = [t for t in all_tasks if t.request_id.startswith(prefix)]
        return matched or None

    monkeypatch.setattr(server.requests_lib, 'get_requests_async_with_prefix',
                        fake_prefix)

    # Alice: uniqueness is decided over her own requests only -> resolves to
    # hers, NOT a 400 "multiple found" (which would be an existence oracle).
    assert await server.get_expanded_request_id(
        'abc', scope_user_id='alice') == 'abc-alice'

    # A prefix that only matches bob's request is a 404 for alice, identical
    # to a genuine miss (no 400 that would confirm the row exists).
    with pytest.raises(fastapi.HTTPException) as exc:
        await server.get_expanded_request_id('abc-bob', scope_user_id='alice')
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_get_expanded_request_id_admin_unscoped(monkeypatch):
    both = [_FakeTask('abc-alice', 'alice'), _FakeTask('abc-bob', 'bob')]

    async def fake_prefix(prefix, fields=None):
        return list(both)

    monkeypatch.setattr(server.requests_lib, 'get_requests_async_with_prefix',
                        fake_prefix)

    # Unscoped (admin / no-auth): the ambiguous prefix is a 400 as before.
    with pytest.raises(fastapi.HTTPException) as exc:
        await server.get_expanded_request_id('abc', scope_user_id=None)
    assert exc.value.status_code == 400


# --- Cross-user request-API access control (integration) --------------------


def _seed_request(rid, user_id, status=None):
    from sky.server.requests import payloads
    from sky.server.requests import requests as requests_lib
    return requests_lib.Request(request_id=rid,
                                name='sky.launch',
                                entrypoint=_api_get_dummy_entrypoint,
                                request_body=payloads.RequestBody(),
                                status=status or
                                requests_lib.RequestStatus.SUCCEEDED,
                                created_at=1234567890.0,
                                pid=None,
                                user_id=user_id)


@pytest.fixture()
def _request_authz_env(tmp_path, monkeypatch):
    """Isolated request DB seeded with alice's and bob's requests."""
    import asyncio

    from sky.server.requests import requests as requests_lib

    logs = tmp_path / 'logs'
    logs.mkdir()
    monkeypatch.setattr('sky.server.constants.API_SERVER_REQUEST_DB_PATH',
                        str(tmp_path / 'requests.db'))
    monkeypatch.setattr('sky.server.constants.REQUEST_LOG_PATH_PREFIX',
                        str(logs))
    requests_lib._DB = None

    async def _seed():
        await requests_lib.create_if_not_exists_async(
            _seed_request('alice-req-1', 'alice'))
        await requests_lib.create_if_not_exists_async(
            _seed_request('bob-req-1', 'bob'))

    asyncio.new_event_loop().run_until_complete(_seed())
    yield
    requests_lib._DB = None


def _scope_as(monkeypatch, scope):
    """Force request_owner_scope (the single chokepoint) to a given value."""
    monkeypatch.setattr(server.role_filter, 'request_owner_scope',
                        lambda request: scope)


def test_api_get_blocks_other_users_request(_request_authz_env, monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(server.app)

    # Alice can read her own request.
    _scope_as(monkeypatch, 'alice')
    assert client.get('/api/get', params={
        'request_id': 'alice-req-1'
    }).status_code == 200
    # Alice cannot read bob's — 404, identical to a genuine miss.
    assert client.get('/api/get', params={
        'request_id': 'bob-req-1'
    }).status_code == 404
    # Admin (unscoped) can read bob's.
    _scope_as(monkeypatch, None)
    assert client.get('/api/get', params={
        'request_id': 'bob-req-1'
    }).status_code == 200


def test_api_status_scopes_to_caller(_request_authz_env, monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(server.app)

    _scope_as(monkeypatch, 'alice')
    ids = {
        r['request_id']
        for r in client.get('/api/status', params={
            'all_status': True
        }).json()
    }
    assert 'alice-req-1' in ids
    assert 'bob-req-1' not in ids

    # The request_ids (prefix) branch also drops non-owned rows.
    body = client.get('/api/status',
                      params={
                          'request_ids': ['bob-req-1'],
                          'all_status': True
                      }).json()
    assert body == []

    # Admin sees everyone.
    _scope_as(monkeypatch, None)
    ids = {
        r['request_id']
        for r in client.get('/api/status', params={
            'all_status': True
        }).json()
    }
    assert {'alice-req-1', 'bob-req-1'} <= ids


def test_api_status_does_not_read_stored_results(_request_authz_env,
                                                 monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(server.app)
    _scope_as(monkeypatch, None)

    requested_fields = []
    list_tasks = server.requests_lib.get_request_tasks
    prefix_tasks = server.requests_lib.get_requests_async_with_prefix

    def _list_tasks(req_filter):
        requested_fields.append(req_filter.fields)
        return list_tasks(req_filter)

    async def _prefix_tasks(request_id_prefix, fields=None):
        requested_fields.append(fields)
        return await prefix_tasks(request_id_prefix, fields)

    monkeypatch.setattr(server.requests_lib, 'get_request_tasks', _list_tasks)
    monkeypatch.setattr(server.requests_lib, 'get_requests_async_with_prefix',
                        _prefix_tasks)

    listed = client.get('/api/status', params={'all_status': True})
    by_id = client.get('/api/status', params={'request_ids': ['alice-req-1']})

    assert listed.status_code == 200
    listed_ids = {r['request_id'] for r in listed.json()}
    assert {'alice-req-1', 'bob-req-1'} <= listed_ids
    assert [r['request_id'] for r in by_id.json()] == ['alice-req-1']
    assert len(requested_fields) == 2
    for fields in requested_fields:
        assert 'return_value' not in fields
        assert 'error' not in fields
        assert 'request_body' not in fields


def test_api_status_listing_matches_model_encoding(_request_authz_env,
                                                   monkeypatch):
    requests_lib = server.requests_lib
    running = _seed_request('carol-req-1', 'carol',
                            requests_lib.RequestStatus.RUNNING)
    running.cluster_name = 'c1'
    running.status_msg = 'Provisioning ✓'
    asyncio.new_event_loop().run_until_complete(
        requests_lib.create_if_not_exists_async(running))
    _scope_as(monkeypatch, None)

    fetched = []
    list_tasks = server.requests_lib.get_request_tasks

    def _list_tasks(req_filter):
        fetched[:] = list_tasks(req_filter)
        return list(fetched)

    monkeypatch.setattr(server.requests_lib, 'get_request_tasks', _list_tasks)

    reference = fastapi.FastAPI()

    @reference.get('/list', response_model=List[payloads.RequestPayload])
    def _list():
        return requests_lib.encode_requests(fetched)

    client = testclient.TestClient(server.app)
    reference_client = testclient.TestClient(reference)
    for params in (
        {},
        {
            'all_status': True
        },
        {
            'all_status': True,
            'cluster_name': 'c1'
        },
        {
            'all_status': True,
            'limit': 1
        },
        {
            'all_status': True,
            'fields': ['request_id', 'name', 'status', 'cluster_name']
        },
    ):
        listed = client.get('/api/status', params=params)
        assert listed.status_code == 200, params
        assert listed.headers['content-type'] == 'application/json'
        assert fetched, params
        assert listed.json() == reference_client.get('/list').json(), params


@pytest.mark.parametrize('scope', ['carol', None])
def test_api_status_never_returns_request_body(_request_authz_env, monkeypatch,
                                               scope):
    """Not even to the owner: a body built on the server holds its env."""
    monkeypatch.setenv('SKYPILOT_UT_ENV_CANARY', 'server-canary')
    row = _seed_request('carol-req-1', 'carol')
    assert 'server-canary' in row.request_body.model_dump_json()
    asyncio.new_event_loop().run_until_complete(
        server.requests_lib.create_if_not_exists_async(row))
    _scope_as(monkeypatch, scope)

    client = testclient.TestClient(server.app)
    for params in ({'all_status': True}, {'request_ids': ['carol-req-1']}):
        listed = client.get('/api/status', params=params)
        assert listed.status_code == 200, params
        assert 'server-canary' not in listed.text, params
        carol = [r for r in listed.json() if r['request_id'] == 'carol-req-1']
        assert len(carol) == 1, params
        assert carol[0]['request_body'] == 'null', params


def test_api_status_lists_off_event_loop(_request_authz_env, monkeypatch):
    client = testclient.TestClient(server.app)
    _scope_as(monkeypatch, None)

    on_loop = []
    encode = server.requests_lib.encode_requests

    def _encode(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return encode(*args, **kwargs)

    monkeypatch.setattr(server.requests_lib, 'encode_requests', _encode)

    listed = client.get('/api/status', params={'all_status': True})

    assert listed.status_code == 200
    assert on_loop == [False]


def test_api_completion_scopes_to_caller(_request_authz_env, monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(server.app)

    _scope_as(monkeypatch, 'alice')
    ids = client.get('/api/completion/api_request', params={
        'incomplete': ''
    }).json()
    assert 'alice-req-1' in ids
    assert 'bob-req-1' not in ids


def test_api_stream_log_path_admin_only(_request_authz_env, monkeypatch):
    from fastapi.testclient import TestClient
    client = TestClient(server.app)

    # Non-admin: log_path streaming is forbidden.
    _scope_as(monkeypatch, 'alice')
    assert client.get('/api/stream',
                      params={
                          'log_path': 'api_server/foo.log'
                      },
                      headers={
                          'user-agent': 'curl'
                      }).status_code == 403
    # Non-admin cannot stream another user's request either.
    assert client.get('/api/stream',
                      params={
                          'request_id': 'bob-req-1'
                      },
                      headers={
                          'user-agent': 'curl'
                      }).status_code == 404


class TestServerUserHashBootstrap:
    """The server user hash must not be clobbered by a racing replica.

    Replicas apply the hash locally after writing it, so an overwriting write
    leaves them disagreeing on the server id they have already applied.
    """

    def test_bootstrap_adopts_the_stored_hash(self):
        with mock.patch('sky.global_user_state.get_system_config',
                        return_value=None), \
                mock.patch('sky.global_user_state.get_or_set_system_config',
                           return_value='hash-from-the-other-replica') as m, \
                mock.patch('sky.global_user_state.set_system_config') as m_set, \
                mock.patch('sky.utils.common_utils.get_user_hash',
                           return_value='our-own-hash'), \
                mock.patch('sky.utils.common_utils.set_user_hash_locally') as m_apply, \
                mock.patch('sky.utils.common.refresh_server_id'):

            server._init_or_restore_server_user_hash()

            m.assert_called_once()
            # Never the overwriting variant.
            m_set.assert_not_called()
            # Applied locally: the winner's hash, not the one we generated.
            m_apply.assert_called_once_with('hash-from-the-other-replica')

    def test_existing_hash_is_reused_without_a_write(self):
        with mock.patch('sky.global_user_state.get_system_config',
                        return_value='existing-hash'), \
                mock.patch('sky.global_user_state.get_or_set_system_config') as m, \
                mock.patch('sky.utils.common_utils.set_user_hash_locally') as m_apply, \
                mock.patch('sky.utils.common.refresh_server_id'):

            server._init_or_restore_server_user_hash()

            m.assert_not_called()
            m_apply.assert_called_once_with('existing-hash')


class TestJwtSecretStartupBootstrap:
    """Pre-forking the secret is an optimisation, not a startup requirement.

    Workers still load it lazily, so a corrupt row must not crashloop the whole
    server and take the dashboard and every interactive user down with
    service-account auth.
    """

    def test_a_failed_bootstrap_does_not_abort_startup(self):
        """And says so. Swallowing it silently leaves service-account auth
        degraded with nothing pointing at the corrupt row.
        """
        with mock.patch('sky.users.token_service.token_service'
                       ) as mock_token_service, \
                mock.patch.object(server, 'logger') as mock_logger:
            mock_token_service.ensure_secret_loaded.side_effect = (
                token_service.JWTSecretUnavailableError('corrupt row'))

            server._bootstrap_jwt_secret()

            mock_token_service.ensure_secret_loaded.assert_called_once()
            mock_logger.error.assert_called_once()


def _write_part(path: pathlib.Path) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'data')
    return path


def test_publish_chunk_single_chunk_upload_has_nothing_to_wait_for(tmp_path):
    tmp = _write_part(tmp_path / 'upload.tmp.deadbeef.zip')
    final = tmp_path / 'upload.zip'

    assert server._publish_chunk(tmp, final, None, 1) == set()
    assert final.read_bytes() == b'data'
    assert not tmp.exists()


def test_publish_chunk_reports_chunks_not_published_yet(tmp_path):
    chunk_dir = tmp_path / 'staging'
    _write_part(chunk_dir / 'part0')
    # A concurrent writer's in-flight tmp file must not count as published.
    _write_part(chunk_dir / 'part2.tmp.deadbeef')
    tmp = _write_part(chunk_dir / 'part1.tmp.cafe1234')

    missing = server._publish_chunk(tmp, chunk_dir / 'part1', chunk_dir, 4)

    assert missing == {'part2', 'part3'}
    assert (chunk_dir / 'part1').read_bytes() == b'data'


def test_publish_chunk_last_chunk_completes_the_upload(tmp_path):
    chunk_dir = tmp_path / 'staging'
    _write_part(chunk_dir / 'part0')
    tmp = _write_part(chunk_dir / 'part1.tmp.cafe1234')

    assert server._publish_chunk(tmp, chunk_dir / 'part1', chunk_dir,
                                 2) == set()


class _FakeUploadRequest:
    """Minimal stand-in for the streaming request of an upload endpoint."""

    def __init__(self, payload: bytes = b'chunk'):
        self._payload = payload

    async def stream(self):
        yield self._payload


@pytest.mark.asyncio
async def test_receive_chunks_does_no_sync_fs_work_on_the_event_loop(
        tmp_path, monkeypatch):
    """The rename and the directory listing must not block the serving loop.

    Both are synchronous calls that can take seconds on a shared filesystem,
    and while either runs no other request on the same worker can proceed.
    """
    loop_thread = threading.get_ident()
    calls = []

    real_rename = os.rename
    real_scandir = os.scandir

    def tracking_rename(src, dst):
        if str(tmp_path) in str(src):
            calls.append(('rename', threading.get_ident()))
        return real_rename(src, dst)

    def tracking_scandir(path):
        if str(tmp_path) in str(path):
            calls.append(('scandir', threading.get_ident()))
        return real_scandir(path)

    monkeypatch.setattr(os, 'rename', tracking_rename)
    monkeypatch.setattr(os, 'scandir', tracking_scandir)

    result = await server._receive_and_assemble_chunks(
        base_dir=tmp_path,
        zip_name='upload',
        request=_FakeUploadRequest(),
        chunk_index=0,
        total_chunks=2,
        extract=False,
        assemble=False)

    # Chunk 1 has not arrived, so the client is told to keep going.
    assert result is not None
    assert result.status == api_responses.UploadStatus.UPLOADING.value
    assert {op for op, _ in calls} == {'rename', 'scandir'}
    assert [ident for _, ident in calls if ident == loop_thread] == []


@pytest.mark.asyncio
async def test_receive_chunks_skips_the_directory_listing_for_one_chunk(
        tmp_path, monkeypatch):
    """A single-chunk upload has nothing to wait for, so it must not list."""
    real_scandir = os.scandir
    listed = []

    def tracking_scandir(path):
        if str(tmp_path) in str(path):
            listed.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, 'scandir', tracking_scandir)

    result = await server._receive_and_assemble_chunks(
        base_dir=tmp_path,
        zip_name='upload',
        request=_FakeUploadRequest(),
        chunk_index=0,
        total_chunks=1,
        extract=False,
        assemble=False)

    assert result is None
    assert listed == []
    assert (tmp_path / 'upload.zip').read_bytes() == b'chunk'


def _chunks_for(total_bytes: int) -> int:
    """Chunk count a client would declare for an upload of *total_bytes*."""
    return -(-total_bytes // server_constants.UPLOAD_CHUNK_BYTES)


_CAP = 100 * 1000 * 1000 * 1000


@pytest.fixture
def upload_cap(monkeypatch):
    """The cap is off unless a deployment sets it."""
    monkeypatch.setenv(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR,
                       str(_CAP))
    return _CAP


@pytest.mark.asyncio
async def test_receive_chunks_rejects_a_chunk_group_over_the_total_cap(
        tmp_path, upload_cap):
    """The cap is checked from the declared chunk count, before any write.

    The upload and its extraction are not synchronous, so the space free at
    extraction time cannot be known here; the cap is absolute.
    """
    over_cap = _chunks_for(upload_cap) + 1

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server._receive_and_assemble_chunks(base_dir=tmp_path,
                                                  zip_name='upload',
                                                  request=_FakeUploadRequest(),
                                                  chunk_index=0,
                                                  total_chunks=over_cap,
                                                  extract=False,
                                                  assemble=False)

    assert exc_info.value.status_code == 413
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_receive_chunks_accepts_a_chunk_group_at_the_total_cap(
        tmp_path, upload_cap):
    at_cap = upload_cap // server_constants.UPLOAD_CHUNK_BYTES

    result = await server._receive_and_assemble_chunks(
        base_dir=tmp_path,
        zip_name='upload',
        request=_FakeUploadRequest(),
        chunk_index=0,
        total_chunks=at_cap,
        extract=False,
        assemble=False)

    assert result is not None
    assert result.status == api_responses.UploadStatus.UPLOADING.value


def _write_zip(path: pathlib.Path, member_bytes: int) -> None:
    with zipfile.ZipFile(path, 'w') as zipf:
        zipf.writestr('payload.bin', b'\0' * member_bytes)


def _room(headroom_bytes: int, allowance_bytes=None):
    """Room at a destination; an allowance means it is charged to us."""
    return server.local_disk.PathRoom(headroom_bytes=headroom_bytes,
                                      allowance_bytes=allowance_bytes)


@pytest.mark.asyncio
async def test_unzip_refuses_an_extraction_that_would_not_fit(
        tmp_path, monkeypatch):
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(1024))
    target = tmp_path / 'out'
    target.mkdir()

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server.unzip_file(zip_path, target)

    assert exc_info.value.status_code == 507
    assert list(target.iterdir()) == []
    # The zip is garbage once refused, and the existing cleanup removes it.
    assert not zip_path.exists()


@pytest.mark.asyncio
async def test_unzip_proceeds_when_the_extraction_fits(tmp_path, monkeypatch):
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(1024**3))
    target = tmp_path / 'out'
    target.mkdir()

    await server.unzip_file(zip_path, target)

    assert (target / 'payload.bin').stat().st_size == 4096


@pytest.mark.asyncio
async def test_unzip_makes_room_before_refusing(tmp_path, monkeypatch):
    """The local disk GC can free what an extraction needs."""
    headroom = [1024]
    asked = []

    def reclaim(needed_bytes):
        asked.append(needed_bytes)
        headroom[0] = 1024**3
        return needed_bytes

    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(headroom[0], 1024**3))
    monkeypatch.setattr(server.local_disk_gc, 'reclaim', reclaim)
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    target = tmp_path / 'out'
    target.mkdir()

    await server.unzip_file(zip_path, target)

    assert asked == [server._EXTRACT_BLOCK_BYTES - 1024]
    assert (target / 'payload.bin').stat().st_size == 4096


@pytest.mark.asyncio
async def test_unzip_refuses_when_reclaiming_frees_too_little(
        tmp_path, monkeypatch):
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(1024, 1024**3))
    monkeypatch.setattr(server.local_disk_gc, 'reclaim', lambda needed: 512)
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    target = tmp_path / 'out'
    target.mkdir()

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server.unzip_file(zip_path, target)

    assert exc_info.value.status_code == 507
    assert list(target.iterdir()) == []


@pytest.mark.asyncio
async def test_unzip_does_not_reclaim_for_a_destination_on_a_volume(
        tmp_path, monkeypatch):
    """Deleting local data would not give a volume more room."""
    reclaim = mock.Mock(return_value=1024**3)
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(1024))
    monkeypatch.setattr(server.local_disk_gc, 'reclaim', reclaim)
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    target = tmp_path / 'out'
    target.mkdir()

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server.unzip_file(zip_path, target)

    assert exc_info.value.status_code == 507
    reclaim.assert_not_called()


@pytest.mark.asyncio
async def test_unzip_reclaims_the_overage_too(tmp_path, monkeypatch):
    """Above the allowance, the extraction alone is not enough to free."""
    overage = 70 * 1024**2
    asked = []
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(-overage, 900 * 1024**2))
    monkeypatch.setattr(server.local_disk_gc, 'reclaim',
                        lambda needed: asked.append(needed) or 0)
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    target = tmp_path / 'out'
    target.mkdir()

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server.unzip_file(zip_path, target)

    assert exc_info.value.status_code == 507
    assert asked == [server._EXTRACT_BLOCK_BYTES + overage]


@pytest.mark.asyncio
async def test_unzip_refuses_more_than_the_allowance_without_reclaiming(
        tmp_path, monkeypatch):
    """No amount of room would admit it, so nothing is deleted."""
    reclaim = mock.Mock(return_value=1024**3)
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(1024, 2048))
    monkeypatch.setattr(server.local_disk_gc, 'reclaim', reclaim)
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    target = tmp_path / 'out'
    target.mkdir()

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server.unzip_file(zip_path, target)

    assert exc_info.value.status_code == 507
    assert 'allows for local data' in exc_info.value.detail
    reclaim.assert_not_called()
    assert list(target.iterdir()) == []


@pytest.mark.asyncio
async def test_unzip_proceeds_when_no_budget_is_declared(tmp_path, monkeypatch):
    """With no budget exposed there is nothing to check against."""
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    monkeypatch.setattr(server.local_disk, 'room_for_path', lambda path: None)
    target = tmp_path / 'out'
    target.mkdir()

    await server.unzip_file(zip_path, target)

    assert (target / 'payload.bin').stat().st_size == 4096


@pytest.mark.asyncio
async def test_receive_chunks_bounds_the_bytes_actually_streamed(
        tmp_path, monkeypatch):
    """A client may stream a chunk of any size, whatever it declared.

    The declared chunk count is only a claim, so the cap has to be
    enforced against the bytes that reach disk.
    """
    monkeypatch.setenv(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR, '8')

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server._receive_and_assemble_chunks(
            base_dir=tmp_path,
            zip_name='upload',
            request=_FakeUploadRequest(payload=b'0123456789'),
            chunk_index=0,
            total_chunks=1,
            extract=False,
            assemble=False)

    assert exc_info.value.status_code == 413
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_receive_chunks_counts_the_chunks_already_stored(
        tmp_path, monkeypatch):
    """The cap covers one upload's chunks together, not each in turn."""
    monkeypatch.setenv(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR, '8')
    chunk_dir = tmp_path / 'upload'
    chunk_dir.mkdir()
    (chunk_dir / 'part0').write_bytes(b'12345')

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server._receive_and_assemble_chunks(
            base_dir=tmp_path,
            zip_name='upload',
            request=_FakeUploadRequest(payload=b'6789'),
            chunk_index=1,
            total_chunks=2,
            extract=False,
            assemble=False)

    assert exc_info.value.status_code == 413
    # The refused chunk leaves nothing behind; part0 is untouched.
    assert [p.name for p in chunk_dir.iterdir()] == ['part0']


def test_on_disk_size_rounds_each_member_up_to_a_block():
    """Many tiny files cost far more than the sum of their sizes."""
    tiny = [zipfile.ZipInfo('f') for _ in range(1000)]
    for member in tiny:
        member.file_size = 1

    assert server._on_disk_bytes(tiny) == 1000 * server._EXTRACT_BLOCK_BYTES
    # An empty member still occupies a block.
    empty = zipfile.ZipInfo('d/')
    assert server._on_disk_bytes([empty]) == server._EXTRACT_BLOCK_BYTES


@pytest.mark.asyncio
async def test_unzip_refuses_an_archive_of_tiny_files_that_would_not_fit(
        tmp_path, monkeypatch):
    zip_path = tmp_path / 'upload.zip'
    with zipfile.ZipFile(zip_path, 'w') as zipf:
        for i in range(64):
            zipf.writestr(f'f{i}', b'x')
    target = tmp_path / 'out'
    target.mkdir()
    # Well above the 64 apparent bytes, well below the 64 blocks on disk.
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(16 * 1024))

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server.unzip_file(zip_path, target)

    assert exc_info.value.status_code == 507


@pytest.mark.asyncio
async def test_unzip_holds_its_space_while_it_writes(tmp_path, monkeypatch):
    """A concurrent extraction must measure against what is left."""
    held = []
    monkeypatch.setattr(server.local_disk, 'room_for_path',
                        lambda path: _room(1024**3))
    monkeypatch.setattr(server.local_disk, 'reserve',
                        lambda n: held.append(n) or contextlib.nullcontext())
    zip_path = tmp_path / 'upload.zip'
    _write_zip(zip_path, 4096)
    target = tmp_path / 'out'
    target.mkdir()

    await server.unzip_file(zip_path, target)

    assert held == [server._EXTRACT_BLOCK_BYTES]
    assert (target / 'payload.bin').stat().st_size == 4096


@pytest.mark.asyncio
async def test_receive_chunks_has_no_cap_unless_one_is_configured(
        tmp_path, monkeypatch):
    """The cap is opt-in, so an unset deployment uploads as before."""
    monkeypatch.delenv(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR,
                       raising=False)
    scanned = []
    real_scandir = os.scandir

    def tracking_scandir(path):
        scanned.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, 'scandir', tracking_scandir)

    result = await server._receive_and_assemble_chunks(
        base_dir=tmp_path,
        zip_name='upload',
        request=_FakeUploadRequest(payload=b'0123456789'),
        chunk_index=0,
        total_chunks=1,
        extract=False,
        assemble=False)

    assert result is None
    assert (tmp_path / 'upload.zip').read_bytes() == b'0123456789'
    # Nothing to enforce, so the stored-bytes scan is skipped too.
    assert scanned == []


@pytest.mark.parametrize('raw', ['', 'not-a-number', '0', '-1'])
def test_an_unusable_cap_means_no_cap(monkeypatch, raw):
    monkeypatch.setenv(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR, raw)
    assert server._max_upload_total_bytes() is None


def test_a_configured_cap_is_read_as_bytes(monkeypatch):
    monkeypatch.setenv(server_constants.MAX_UPLOAD_TOTAL_BYTES_ENV_VAR, '12345')
    assert server._max_upload_total_bytes() == 12345


_STORE_CAP = 200 * 1000 * 1000


@pytest.fixture
def store_cap(monkeypatch):
    """The store's cap is off unless a deployment sets it."""
    monkeypatch.setenv(server_constants.MAX_STORED_FILE_MOUNTS_BYTES_ENV_VAR,
                       str(_STORE_CAP))
    return _STORE_CAP


def _store_holding(monkeypatch, used_bytes):
    """Makes the store's filesystem report *used_bytes* in use."""
    monkeypatch.setattr(server.local_disk, 'used_for_path',
                        lambda path: used_bytes)


@pytest.mark.asyncio
async def test_a_chunk_is_refused_once_the_store_is_full(
        tmp_path, monkeypatch, store_cap):
    """The cap covers what the store holds, across uploads."""
    _store_holding(monkeypatch, store_cap)

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await server._admit_stored_file_mounts(tmp_path)

    assert exc_info.value.status_code == 507
    assert 'bucket' in exc_info.value.detail


@pytest.mark.asyncio
async def test_a_chunk_is_admitted_while_the_store_has_room(
        tmp_path, monkeypatch, store_cap):
    _store_holding(monkeypatch, store_cap - 1)

    await server._admit_stored_file_mounts(tmp_path)


@pytest.mark.asyncio
async def test_the_store_has_no_cap_unless_one_is_configured(
        tmp_path, monkeypatch):
    """The cap is opt-in, so an unset deployment uploads as before."""
    monkeypatch.delenv(server_constants.MAX_STORED_FILE_MOUNTS_BYTES_ENV_VAR,
                       raising=False)
    measured = []
    monkeypatch.setattr(server.local_disk, 'used_for_path',
                        lambda path: measured.append(path) or 0)

    await server._admit_stored_file_mounts(tmp_path)

    assert measured == []


@pytest.mark.asyncio
async def test_an_unmeasurable_store_is_not_enforced_against(
        tmp_path, monkeypatch, store_cap):
    """Refusing every upload is the wrong answer to not being able to tell."""
    _store_holding(monkeypatch, None)

    await server._admit_stored_file_mounts(tmp_path)


@pytest.mark.parametrize('raw', ['', 'not-a-number', '0', '-1'])
def test_an_unusable_store_cap_means_no_cap(monkeypatch, raw):
    monkeypatch.setenv(server_constants.MAX_STORED_FILE_MOUNTS_BYTES_ENV_VAR,
                       raw)
    assert server._max_stored_file_mounts_bytes() is None


def test_a_configured_store_cap_is_read_as_bytes(monkeypatch):
    monkeypatch.setenv(server_constants.MAX_STORED_FILE_MOUNTS_BYTES_ENV_VAR,
                       '12345')
    assert server._max_stored_file_mounts_bytes() == 12345


# --- Tests for the internal auth token ---


def test_init_internal_auth_reuses_the_stored_token(monkeypatch):
    for var in (constants.ENV_VAR_INTERNAL_AUTH_TOKEN,
                constants.ENV_VAR_INTERNAL_AUTH_PORT,
                constants.ENV_VAR_SERVER_LOCAL_ONLY):
        # Registers the var so monkeypatch restores it after the test.
        monkeypatch.setenv(var, '')
    stored = {}

    def fake_get_or_set(key, value):
        return stored.setdefault(key, value)

    monkeypatch.setattr(server.global_user_state, 'get_or_set_system_config',
                        fake_get_or_set)
    server._init_internal_auth(deploy=True, host='0.0.0.0', port=46580)
    first = os.environ[constants.ENV_VAR_INTERNAL_AUTH_TOKEN]
    assert len(first) >= 32
    assert os.environ[constants.ENV_VAR_INTERNAL_AUTH_PORT] == '46580'
    assert os.environ[constants.ENV_VAR_SERVER_LOCAL_ONLY] == '0'

    # A restart keeps the token, so controllers that outlived it still work.
    server._init_internal_auth(deploy=False, host='127.0.0.1', port=46581)
    assert os.environ[constants.ENV_VAR_INTERNAL_AUTH_TOKEN] == first
    assert os.environ[constants.ENV_VAR_SERVER_LOCAL_ONLY] == '1'


@pytest.mark.parametrize('deploy,host,env,warns', [
    (False, '127.0.0.1', {
        constants.ENV_VAR_ENABLE_BASIC_AUTH: 'true'
    }, True),
    (False, 'localhost', {
        server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR: 'true'
    }, True),
    (False, '127.0.0.1', {}, False),
    (False, '127.0.0.1', {
        constants.ENV_VAR_ENABLE_BASIC_AUTH: 'true',
        constants.SKYPILOT_DISABLE_BASIC_AUTH_MIDDLEWARE: 'true'
    }, True),
    (False, '127.0.0.1', {
        constants.SKYPILOT_DISABLE_BASIC_AUTH_MIDDLEWARE: 'true',
        server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR: 'true'
    }, True),
    (True, '0.0.0.0', {
        constants.ENV_VAR_ENABLE_BASIC_AUTH: 'true'
    }, False),
    (False, '0.0.0.0', {
        server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR: 'true'
    }, False),
])
def test_warn_if_auth_on_local_only(deploy, host, env, warns):
    with mock.patch.object(server.common, 'logger') as mock_logger:
        server.common.warn_if_auth_on_local_only(deploy, host, env)
    assert mock_logger.warning.called == warns


def test_init_internal_auth_runs_before_anything_is_spawned():
    """Workers, serve controllers and HA respawns get the env snapshot taken by
    capture_clean_server_env() or inherit it at spawn, and plugins start daemon
    processes while they load; the token must be in os.environ before all."""
    source = pathlib.Path(server.__file__).read_text(encoding='utf-8')
    init = source.index(
        '_init_internal_auth(cmd_args.deploy, cmd_args.host, cmd_args.port)')
    assert source.index('global_user_state.initialize_and_get_db()') < init
    assert init < source.index(
        'plugins.ExtensionContext(context=plugins.PluginContext.MAIN)')
    assert init < source.index('clean_env_module.capture_clean_server_env()')
    assert init < source.index('executor.start(config)')
    assert init < source.index('skyuvicorn.run(')


def _basic_auth_request(host, headers=None):
    request = mock.Mock(spec=fastapi.Request)
    request.client = mock.Mock()
    request.client.host = host
    request.headers = starlette_datastructures.Headers(headers or {})
    request.url = mock.Mock()
    request.url.path = '/users/role'
    request.state = mock.Mock()
    request.state.auth_user = None
    return request


@pytest.mark.asyncio
async def test_basic_auth_requires_credentials_from_loopback(monkeypatch):
    """On a deployed server a same-host proxy, port-forward or sidecar
    connects from loopback; that alone must not skip basic auth."""
    monkeypatch.setenv(constants.ENV_VAR_INTERNAL_AUTH_TOKEN, _INTERNAL_TOKEN)
    monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '0')
    on_request = server.BasicAuthMiddleware(
        app=mock.Mock()).middleware.on_request

    response = await on_request(_basic_auth_request('127.0.0.1'))
    assert response.status_code == 401

    response = await on_request(
        _basic_auth_request('127.0.0.1',
                            {server_constants.INTERNAL_AUTH_HEADER: 'wrong'}))
    assert response.status_code == 401

    assert await on_request(
        _basic_auth_request(
            '127.0.0.1',
            {server_constants.INTERNAL_AUTH_HEADER: _INTERNAL_TOKEN})) is None


@pytest.mark.asyncio
async def test_basic_auth_skipped_from_loopback_on_local_only_server(
        monkeypatch):
    """A laptop `sky api start` with basic auth keeps serving its own CLI."""
    monkeypatch.setenv(constants.ENV_VAR_SERVER_LOCAL_ONLY, '1')
    on_request = server.BasicAuthMiddleware(
        app=mock.Mock()).middleware.on_request

    assert await on_request(_basic_auth_request('127.0.0.1')) is None
    response = await on_request(_basic_auth_request('10.0.0.5'))
    assert response.status_code == 401
