"""Unit tests for sky.server.requests.executor module."""
import asyncio
import concurrent.futures
import contextvars
import functools
import gc
import json
import multiprocessing
import os
import pathlib
import pickle
import queue as queue_lib
import subprocess
import sys
import textwrap
import threading
import time
from typing import Dict, List, Optional
from unittest import mock
import uuid
import weakref

import prometheus_client as prom
import pytest

from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import resources
from sky import sky_logging
from sky import skypilot_config
from sky.backends import cloud_vm_ray_backend
from sky.metrics import utils as metrics_utils
from sky.server import caller_usage
from sky.server import common as server_common
from sky.server import config as server_config
from sky.server import constants as server_constants
from sky.server import daemons as server_daemons
from sky.server import plugin_hooks
from sky.server.auth import loopback
from sky.server.requests import continue_condition as continue_condition_lib
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.server.requests import preconditions
from sky.server.requests import process
from sky.server.requests import requests as requests_lib
from sky.server.requests import threads
from sky.server.requests import workspace_access
from sky.skylet import constants
from sky.usage import constants as usage_constants
from sky.utils import common_utils
from sky.utils import context
from sky.utils import context_utils
from sky.utils import status_lib
from sky.utils import timeline
from sky.utils.db import db_utils
from sky.workspaces import constants as workspace_constants


@pytest.fixture()
def isolated_database(tmp_path):
    """Create an isolated DB and logs directory per-test."""
    temp_db_path = tmp_path / 'requests.db'
    temp_log_path = tmp_path / 'logs'
    temp_log_path.mkdir()

    with mock.patch('sky.server.constants.API_SERVER_REQUEST_DB_PATH',
                    str(temp_db_path)):
        with mock.patch('sky.server.constants.REQUEST_LOG_PATH_PREFIX',
                        str(temp_log_path)):
            requests_lib._DB = None
            yield
            requests_lib._DB = None


@pytest.fixture()
def isolated_config_env(monkeypatch):
    """Use the config sources selected by each test."""
    for name in (skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                 skypilot_config.ENV_VAR_GLOBAL_CONFIG,
                 skypilot_config.ENV_VAR_PROJECT_CONFIG):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def mock_skypilot_config(tmp_path, isolated_config_env):
    config_content = """
aws:
  labels:
    key: value
  vpc_name: skypilot-vpc
"""
    config_file = tmp_path / 'config.yaml'
    config_file.write_text(config_content)

    with mock.patch('sky.skypilot_config._GLOBAL_CONFIG_PATH',
                    str(config_file)):
        skypilot_config.reload_config()
        yield str(config_file)
        # Reload config again to restore original state
        skypilot_config.reload_config()


@pytest.fixture()
def mock_global_user_state():
    mock_user = mock.Mock()
    mock_user.id = 'test-user-id'
    mock_user.name = 'test-user'

    def mock_add_or_update_user(user,
                                allow_duplicate_name=True,
                                return_user=False,
                                allow_rename=False):
        if return_user:
            return True, mock_user
        return True

    with mock.patch('sky.global_user_state.add_or_update_user',
                    side_effect=mock_add_or_update_user), \
         mock.patch('sky.global_user_state.get_user') as mock_get_user:
        mock_get_user.return_value = mock_user
        yield


@pytest.fixture()
def hijacked_sys_attrs():
    """Hijack os.environ and sys.stdout/stderr to be context-aware."""
    # Save original values
    original_environ = os.environ
    original_stdout = __import__('sys').stdout
    original_stderr = __import__('sys').stderr

    # Hijack
    context_utils.hijack_sys_attrs()

    yield

    # Restore (for test isolation)
    import sys
    setattr(os, 'environ', original_environ)
    setattr(sys, 'stdout', original_stdout)
    setattr(sys, 'stderr', original_stderr)


def dummy_entrypoint(*args, **kwargs):
    """Dummy entrypoint function for testing."""
    time.sleep(2)
    return 'success'


@pytest.mark.asyncio
async def test_execute_request_coroutine_ctx_cancelled_on_cancellation(
        isolated_database):
    """Test that context is always cancelled when execute_request_coroutine
    is cancelled."""
    # Create a mock request
    request = requests_lib.Request(
        request_id='test-request-id',
        name='test-request-name',
        status=requests_lib.RequestStatus.PENDING,
        created_at=time.time(),
        user_id='test-user-id',
        entrypoint=dummy_entrypoint,
        request_body=payloads.RequestBody(),
    )
    await requests_lib.create_if_not_exists_async(request)

    # Mock the context and its methods
    mock_ctx = mock.Mock()
    mock_ctx.is_canceled.return_value = False

    with mock.patch('sky.utils.context.initialize'), \
         mock.patch('sky.utils.context.get', return_value=mock_ctx):

        task = executor.execute_request_in_coroutine(request)

        await asyncio.sleep(0.1)
        task.cancel()
        await task.task
        # Verify the context is actually cancelled
        mock_ctx.cancel.assert_called()


CALLED_FLAG = [False]


def dummy_entrypoint(called_flag):
    CALLED_FLAG[0] = True
    return 'ok'


@pytest.mark.asyncio
async def test_api_cancel_race_condition(isolated_database):
    """Cancel before execution: wrapper must no-op and not run entrypoint."""
    CALLED_FLAG[0] = False
    req = requests_lib.Request(request_id='race-cancel-before',
                               name='test-request',
                               entrypoint=dummy_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')

    assert await requests_lib.create_if_not_exists_async(req) is True

    # Cancel the request before the executor starts.
    cancelled = await requests_lib.kill_request_async('race-cancel-before')
    assert cancelled is True

    # Execute wrapper should detect CANCELLED and return immediately.
    executor._request_execution_wrapper('race-cancel-before',
                                        ignore_return_value=False)

    # Verify entrypoint was not invoked and status remains CANCELLED.
    assert CALLED_FLAG[0] is False
    updated = requests_lib.get_request('race-cancel-before')
    assert updated is not None
    assert updated.status == requests_lib.RequestStatus.CANCELLED


def _make_pending_request(request_id: str) -> requests_lib.Request:
    return requests_lib.Request(request_id=request_id,
                                name='test-request',
                                entrypoint=dummy_entrypoint,
                                request_body=payloads.RequestBody(),
                                status=requests_lib.RequestStatus.PENDING,
                                created_at=0.0,
                                user_id='test-user')


@pytest.mark.asyncio
async def test_enqueue_failure_marks_request_failed(isolated_database):
    """A failed queue put must leave the request FAILED, not PENDING."""
    req = _make_pending_request('enqueue-fails')
    assert await requests_lib.create_if_not_exists_async(req) is True

    queue = mock.Mock()
    queue.put_async = mock.AsyncMock(side_effect=RuntimeError('put failed'))
    with mock.patch.object(executor, '_get_queue', return_value=queue):
        with pytest.raises(RuntimeError, match='put failed'):
            await executor.schedule_prepared_request(req)

    updated = requests_lib.get_request('enqueue-fails')
    assert updated is not None
    assert updated.status == requests_lib.RequestStatus.FAILED
    error = updated.get_error()
    assert error is not None
    assert 'put failed' in str(error['object'])


@pytest.mark.asyncio
async def test_enqueue_cancellation_marks_request_failed(isolated_database):
    """A cancelled queue put must not strand the request in PENDING."""
    req = _make_pending_request('enqueue-cancelled')
    assert await requests_lib.create_if_not_exists_async(req) is True

    queue = mock.Mock()
    queue.put_async = mock.AsyncMock(side_effect=asyncio.CancelledError())
    with mock.patch.object(executor, '_get_queue', return_value=queue):
        with pytest.raises(asyncio.CancelledError):
            await executor.schedule_prepared_request(req)

    updated = requests_lib.get_request('enqueue-cancelled')
    assert updated is not None
    assert updated.status == requests_lib.RequestStatus.FAILED


@pytest.mark.parametrize('claimed_status', [
    requests_lib.RequestStatus.RUNNING,
    requests_lib.RequestStatus.WAITING,
])
@pytest.mark.asyncio
async def test_enqueue_failure_does_not_clobber_claimed_request(
        isolated_database, claimed_status):
    """A row claimed by a worker before the failure mark is left untouched.

    The queue put may commit and still raise (e.g. a timeout racing the
    commit); a worker can then dequeue and claim the request -- and even park
    it WAITING for a retry -- before the failure path runs. The failure mark
    must not overwrite the claimed run.
    """
    req = _make_pending_request('enqueue-claimed')
    assert await requests_lib.create_if_not_exists_async(req) is True

    async def claim_then_fail(input_tuple):
        del input_tuple
        with requests_lib.update_request('enqueue-claimed') as claimed:
            assert claimed is not None
            claimed.status = claimed_status
        raise RuntimeError('put failed after commit')

    queue = mock.Mock()
    queue.put_async = mock.AsyncMock(side_effect=claim_then_fail)
    with mock.patch.object(executor, '_get_queue', return_value=queue):
        with pytest.raises(RuntimeError, match='put failed after commit'):
            await executor.schedule_prepared_request(req)

    updated = requests_lib.get_request('enqueue-claimed')
    assert updated is not None
    assert updated.status == claimed_status


class _AlwaysMetPrecondition(preconditions.Precondition):

    async def check(self):
        return True, None


@pytest.mark.asyncio
async def test_enqueue_failure_with_precondition_marks_request_failed(
        isolated_database):
    """The terminal-state guard must also cover the precondition path."""
    req = _make_pending_request('enqueue-fails-precondition')
    assert await requests_lib.create_if_not_exists_async(req) is True

    queue = mock.Mock()
    queue.put_async = mock.AsyncMock(side_effect=RuntimeError('put failed'))
    with mock.patch.object(executor, '_get_queue', return_value=queue):
        before = set(preconditions.background_tasks)
        await executor.schedule_prepared_request(
            req, precondition=_AlwaysMetPrecondition(req.request_id))
        new_tasks = preconditions.background_tasks - before
        assert len(new_tasks) == 1
        with pytest.raises(RuntimeError, match='put failed'):
            await next(iter(new_tasks))

    updated = requests_lib.get_request('enqueue-fails-precondition')
    assert updated is not None
    assert updated.status == requests_lib.RequestStatus.FAILED


@pytest.mark.asyncio
async def test_waiting_request_is_executed_not_skipped(mock_fd_operations,
                                                       mock_global_user_state,
                                                       mock_skypilot_config):
    """A dequeued WAITING request must execute, not be skipped.

    WAITING is the state a request is parked in while waiting to resume (retry
    backoff or an external continue-condition). When such a request is
    re-enqueued and dequeued, the execution wrapper must pick it up and run it
    just like PENDING. Regression test: the guard previously accepted only
    PENDING, so a re-enqueued WAITING request was silently dropped and stranded.
    """
    req = requests_lib.Request(request_id='waiting-executes',
                               name='test',
                               entrypoint=_success_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.WAITING,
                               created_at=0.0,
                               user_id='test-user')
    await requests_lib.create_if_not_exists_async(req)

    executor._request_execution_wrapper('waiting-executes',
                                        ignore_return_value=False)

    # The request ran to completion instead of being skipped while WAITING.
    updated = requests_lib.get_request('waiting-executes')
    assert updated is not None
    assert updated.status == requests_lib.RequestStatus.SUCCEEDED
    assert updated.return_value == 'success'


class _ResultTooLargeError(Exception):
    """A database error that carries the statement's parameters."""

    def __init__(self, params):
        super().__init__('invalid memory alloc request size 1073741824')
        self.params = params


@pytest.mark.asyncio
async def test_result_that_cannot_be_stored_fails_the_request(
        mock_fd_operations, mock_global_user_state, mock_skypilot_config):
    """A result the database rejects ends the request FAILED, not RUNNING."""
    req = requests_lib.Request(request_id='result-not-stored',
                               name='test',
                               entrypoint=_success_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    await requests_lib.create_if_not_exists_async(req)

    error = _ResultTooLargeError(params={'return_value': 'x' * 10000})
    with mock.patch.object(requests_lib,
                           'set_request_succeeded',
                           side_effect=error):
        executor._request_execution_wrapper('result-not-stored',
                                            ignore_return_value=False)

    updated = requests_lib.get_request('result-not-stored')
    assert updated is not None
    assert updated.status == requests_lib.RequestStatus.FAILED
    message = updated.get_error()['message']
    assert 'invalid memory alloc request size' in message
    # The rejected result is not copied into the stored error.
    assert 'x' * 100 not in message


def _test_isolation_worker_fn(expected_env_a: str, expected_env_b: str,
                              expected_labels: dict, **kwargs):
    """Worker that verifies it sees the correct env vars and config overrides."""
    # SKYPILOT_TEST_VAR_A: Should see the overridden value (not main process value)
    assert os.environ.get('SKYPILOT_TEST_VAR_A') == expected_env_a, (
        f"Expected SKYPILOT_TEST_VAR_A={expected_env_a}, got {os.environ.get('SKYPILOT_TEST_VAR_A')}"
    )

    # SKYPILOT_TEST_VAR_B: Should see the new value set by this request
    assert os.environ.get('SKYPILOT_TEST_VAR_B') == expected_env_b, (
        f"Expected SKYPILOT_TEST_VAR_B={expected_env_b}, got {os.environ.get('SKYPILOT_TEST_VAR_B')}"
    )

    # Assert config override works - should see the overridden value, not the base.
    actual_labels = skypilot_config.get_nested(('aws', 'labels'),
                                               default_value={})
    assert actual_labels == expected_labels, (
        f"Expected labels={expected_labels}, got {actual_labels}")

    # Assert base config from mock_skypilot_config is still there.
    assert skypilot_config.get_nested(('aws', 'vpc_name'),
                                      default_value=None) == 'skypilot-vpc'

    return


def _subprocess_initializer(db_path: str, log_path: str, config_path: str):
    """Initializer for subprocess workers to set up the same mocks as the main test process."""
    from sky import skypilot_config
    from sky.server import constants as server_constants
    from sky.server.requests import requests as requests_lib

    server_constants.API_SERVER_REQUEST_DB_PATH = db_path
    server_constants.REQUEST_LOG_PATH_PREFIX = log_path
    requests_lib._DB = None
    skypilot_config._GLOBAL_CONFIG_PATH = config_path


class TestIsolationBody(payloads.RequestBody):
    """Request body for isolation tests with expected values."""
    expected_env_a: str
    expected_env_b: str
    expected_labels: dict


@pytest.mark.parametrize('execution_mode', ['coroutine', 'process_executor'])
@pytest.mark.asyncio
async def test_execute_with_isolated_env_and_config(isolated_database,
                                                    mock_global_user_state,
                                                    mock_skypilot_config,
                                                    hijacked_sys_attrs,
                                                    execution_mode, tmp_path):
    """Test that multiple concurrent requests see independent env vars and config.

    Args:
        execution_mode: Either 'coroutine' (for execute_request_in_coroutine)
                       or 'process_executor' (for _request_execution_wrapper).
    """
    proc_executor = None
    if execution_mode == 'process_executor':
        # Get the paths that were set up by the fixtures, as we need to re-apply
        # the same patches in the subprocess created by the BurstableExecutor.
        db_path = server_constants.API_SERVER_REQUEST_DB_PATH
        log_path_prefix = server_constants.REQUEST_LOG_PATH_PREFIX

        proc_executor = process.BurstableExecutor(
            garanteed_workers=5,
            burst_workers=0,
            initializer=_subprocess_initializer,
            initargs=(db_path, log_path_prefix, mock_skypilot_config))

    # Set SKYPILOT_TEST_VAR_A in main process that workers will override
    os.environ['SKYPILOT_TEST_VAR_A'] = 'init'

    # Capture main process state before spawning any workers to verify no leakage.
    env_before = dict(os.environ)
    config_before = skypilot_config.to_dict()

    async def spawn_request(request_id: str, env_a: str, env_b: str):
        """Spawn a request with env and config overrides."""
        expected_labels = {
            'key': 'value',  # From mock_skypilot_config
            'request_id': request_id,  # From override_skypilot_config
        }
        request_body = TestIsolationBody(
            env_vars={
                'SKYPILOT_TEST_VAR_A': env_a,  # Override env var from main process
                'SKYPILOT_TEST_VAR_B': env_b,  # New env var
                constants.USER_ID_ENV_VAR: f'user-{request_id}',
                constants.USER_ENV_VAR: f'user-{request_id}',
            },
            override_skypilot_config={
                'aws': {
                    'labels': {
                        'request_id': request_id,
                    }
                }
            },
            # Expected values to assert from inside the worker's context.
            expected_env_a=env_a,
            expected_env_b=env_b,
            expected_labels=expected_labels)

        # These requests carry arbitrary SKYPILOT_ env overrides, which the
        # worker only applies for a loopback request; stamp loopback so the
        # isolation of those overrides is what is tested.
        loopback.set_request_from_loopback(True)
        request = await executor.prepare_request_async(
            request_id=request_id,
            request_name='test.isolation',
            request_body=request_body,
            func=_test_isolation_worker_fn,
            schedule_type=requests_lib.ScheduleType.SHORT)

        if execution_mode == 'coroutine':
            task = executor.execute_request_in_coroutine(request)
            await task.task
        else:
            # Submit to shared executor like production code
            fut = proc_executor.submit_until_success(
                executor._request_execution_wrapper, request_id, False)
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, fut.result)

        completed_request = requests_lib.get_request(request_id)
        assert completed_request is not None
        if completed_request.status != requests_lib.RequestStatus.SUCCEEDED:
            error_info = completed_request.get_error()
            error_msg = f"Request {request_id} failed (mode={execution_mode}), status={completed_request.status}"
            if error_info:
                error_msg += f"\nError type: {error_info['type']}\nError message: {error_info['message']}\nError traceback:\n{error_info.get('traceback', 'N/A')}"
            else:
                error_msg += "\nNo error info available"
            pytest.fail(error_msg)
        return completed_request.get_return_value()

    # Spawn 5 concurrent requests with different env vars
    tasks = [
        spawn_request('1', 'a', 'one'),
        spawn_request('2', 'b', 'two'),
        spawn_request('3', 'c', 'three'),
        spawn_request('4', 'd', 'four'),
        spawn_request('5', 'e', 'five'),
    ]

    try:
        results = await asyncio.gather(*tasks)
        assert len(results) == 5

        # Verify main process state is unchanged.
        env_after = dict(os.environ)
        config_after = skypilot_config.to_dict()

        assert env_after == env_before, (
            "Environment leaked into main process! "
            f"Added: {set(env_after.keys()) - set(env_before.keys())}, "
            f"Removed: {set(env_before.keys()) - set(env_after.keys())}, "
            f"Changed: {[k for k in env_before if env_before.get(k) != env_after.get(k)]}"
        )

        assert config_after == config_before, (
            "Config leaked into main process! "
            f"Before: {config_before}, After: {config_after}")
    finally:
        # Shutdown the executor if we created one
        if proc_executor is not None:
            proc_executor.shutdown()
        os.environ.pop('SKYPILOT_TEST_VAR_A', None)


FAKE_FD_START = 100000


def _get_saved_fd_close_count(close_calls: List[int], created_fds: set) -> int:
    """Get the number of close() calls for file descriptors we created."""
    return sum(1 for fd in close_calls if fd in created_fds)


def _assert_no_double_close(close_calls: List[int], created_fds: set) -> None:
    """Verify that no file descriptor was closed more than once."""
    from collections import Counter
    our_close_calls = [fd for fd in close_calls if fd in created_fds]
    close_counts = Counter(our_close_calls)
    duplicates = {fd: count for fd, count in close_counts.items() if count > 1}
    assert not duplicates, (
        f'File descriptors closed multiple times (double-close bug!): '
        f'{duplicates}. Our FD close calls: {our_close_calls}, '
        f'All close calls: {close_calls}')


@pytest.fixture
def mock_fd_operations(isolated_database, monkeypatch):
    """Fixture that mocks all file descriptor operations for testing."""
    import os
    import pathlib
    import sys

    dup_calls = []
    dup2_calls = []
    close_calls = []
    created_fds = set()
    next_fake_fd = FAKE_FD_START

    def mock_dup(fd):
        """Mock os.dup() - saves fd and returns a unique fake fd."""
        nonlocal next_fake_fd
        dup_calls.append(fd)
        fake_fd = next_fake_fd
        created_fds.add(fake_fd)
        next_fake_fd += 1
        return fake_fd

    def mock_dup2(fd, fd2):
        """Mock os.dup2() - just records the call."""
        dup2_calls.append((fd, fd2))

    def mock_close(fd):
        """Mock os.close() - records which fds are being closed."""
        close_calls.append(fd)

    monkeypatch.setattr(os, 'dup', mock_dup)
    monkeypatch.setattr(os, 'dup2', mock_dup2)
    monkeypatch.setattr(os, 'close', mock_close)

    monkeypatch.setattr(sys.stdout, 'fileno', lambda: 1)
    monkeypatch.setattr(sys.stderr, 'fileno', lambda: 2)

    # Mock pathlib.Path.open() to return a mock file object with fileno()
    # This is needed because the executor opens a log file and redirects stdout/stderr to it.
    class MockFile:

        def __init__(self):
            self.closed = False

        def fileno(self):
            # Random large fd to not conflict with our mock fds.
            return 999

        def write(self, data):
            pass

        def flush(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

    monkeypatch.setattr(pathlib.Path, 'open',
                        lambda self, *args, **kwargs: MockFile())

    monkeypatch.setattr(
        'sky.server.requests.executor.subprocess_utils.kill_children_processes',
        lambda: None)

    return {
        'dup_calls': dup_calls,
        'dup2_calls': dup2_calls,
        'close_calls': close_calls,
        'created_fds': created_fds,
        'dup_count': lambda: len(dup_calls),
        'close_count': lambda: len(close_calls),
    }


def _success_entrypoint():
    return 'success'


def _retryable_error_entrypoint():
    from sky import exceptions
    raise exceptions.ExecutionRetryableError('Simulated retryable error',
                                             hint='This is a test',
                                             retry_wait_seconds=0)


def _general_error_entrypoint():
    raise ValueError('Simulated error')


def _keyboard_interrupt_entrypoint():
    raise KeyboardInterrupt()


def _dummy_entrypoint_for_retry_test():
    """Dummy entrypoint for retry test that can be pickled."""
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize('test_case', [
    pytest.param(
        {
            'request_id': 'test-success',
            'entrypoint': _success_entrypoint,
            'expected_exception': None,
        },
        id='success'),
    pytest.param(
        {
            'request_id': 'test-retryable',
            'entrypoint': _retryable_error_entrypoint,
            'expected_exception': exceptions.ExecutionRetryableError,
        },
        id='retryable_error'),
    pytest.param(
        {
            'request_id': 'test-error',
            'entrypoint': _general_error_entrypoint,
            'expected_exception': None,
        },
        id='general_exception'),
    pytest.param(
        {
            'request_id': 'test-interrupt',
            'entrypoint': _keyboard_interrupt_entrypoint,
            'expected_exception': None,
        },
        id='keyboard_interrupt'),
])
async def test_stdout_stderr_restoration(mock_fd_operations, test_case):
    """Test stdout and stderr fd handling across different execution paths."""
    req = requests_lib.Request(request_id=test_case['request_id'],
                               name='test',
                               entrypoint=test_case['entrypoint'],
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    await requests_lib.create_if_not_exists_async(req)

    if test_case['expected_exception'] is not None:
        with pytest.raises(test_case['expected_exception']):
            executor._request_execution_wrapper(test_case['request_id'],
                                                ignore_return_value=False)
    else:
        executor._request_execution_wrapper(test_case['request_id'],
                                            ignore_return_value=False)

    # Verify file descriptors were saved (dup called for stdout + stderr)
    assert mock_fd_operations['dup_count']() == 2, (
        f'Expected os.dup() to be called exactly twice (stdout + stderr), '
        f'but got {mock_fd_operations["dup_count"]()} calls')

    # Verify file descriptors were closed exactly once
    assert _get_saved_fd_close_count(
        mock_fd_operations['close_calls'],
        mock_fd_operations['created_fds']) == 2, (
            f'Expected os.close() to be called exactly twice, '
            f'but got {mock_fd_operations["close_count"]()} calls. '
            f'Close calls: {mock_fd_operations["close_calls"]}')

    # Verify no double-close
    _assert_no_double_close(mock_fd_operations['close_calls'],
                            mock_fd_operations['created_fds'])


@pytest.mark.asyncio
async def test_request_worker_retry_execution_retryable_error(
        isolated_database, monkeypatch):
    """Test that RequestWorker retries requests when ExecutionRetryableError is raised."""
    # Create a request in the database
    request_id = 'test-retry-request'
    request = requests_lib.Request(
        request_id=request_id,
        name='test-request',
        entrypoint=
        _dummy_entrypoint_for_retry_test,  # Won't be called in this test
        request_body=payloads.RequestBody(),
        status=requests_lib.RequestStatus.RUNNING,
        created_at=time.time(),
        user_id='test-user',
    )
    await requests_lib.create_if_not_exists_async(request)

    # Create a mock queue that tracks puts
    queue_items = []
    mock_queue = queue_lib.Queue()

    class MockRequestQueue:

        def __init__(self, queue):
            self.queue = queue

        def get(self):
            try:
                return self.queue.get(block=False)
            except queue_lib.Empty:
                return None

        def put(self, item):
            queue_items.append(item)
            self.queue.put(item)

    request_queue = MockRequestQueue(mock_queue)

    # Mock _get_queue to return our mock queue
    def mock_get_queue(schedule_type):
        return request_queue

    monkeypatch.setattr(executor, '_get_queue', mock_get_queue)

    # Mock time.sleep to track calls (but still sleep for very short waits).
    # Capture the request status and queue length observed *at the moment*
    # the backoff sleep happens, to pin the ordering: the request must be
    # PENDING (not RUNNING) and not yet re-enqueued before we wait.
    sleep_calls = []
    status_at_sleep = []
    status_msg_at_sleep = []
    queue_len_at_sleep = []

    def mock_sleep(seconds):
        sleep_calls.append(seconds)
        observed = requests_lib.get_request(request_id,
                                            fields=['status', 'status_msg'])
        status_at_sleep.append(observed.status if observed else None)
        status_msg_at_sleep.append(observed.status_msg if observed else None)
        queue_len_at_sleep.append(len(queue_items))

    monkeypatch.setattr('time.sleep', mock_sleep)

    # Create a mock executor that tracks submit_until_success calls
    submit_calls = []

    class MockExecutor:

        def submit_until_success(self, fn, *args, **kwargs):
            submit_calls.append((fn, args, kwargs))
            # Return a future that immediately completes (does nothing)
            fut = concurrent.futures.Future()
            fut.set_result(None)
            return fut

    mock_executor = MockExecutor()

    # Create a RequestWorker
    worker = executor.RequestWorker(
        schedule_type=requests_lib.ScheduleType.LONG,
        config=server_config.WorkerConfig(garanteed_parallelism=1,
                                          burstable_parallelism=0,
                                          num_db_connections_per_worker=0))

    # Create a future that raises ExecutionRetryableError
    retryable_error = exceptions.ExecutionRetryableError(
        'Failed to provision all possible launchable resources.',
        hint='Retry after 30s',
        retry_wait_seconds=30)
    fut = concurrent.futures.Future()
    fut.set_exception(retryable_error)

    # Create request_element tuple
    request_element = (request_id, False, True
                      )  # (request_id, ignore_return_value, retryable)

    # Call handle_task_result - this should catch the exception and reschedule
    worker.handle_task_result(fut, request_element)

    # Verify the request was put back on the queue
    assert queue_items == [
        request_element
    ], (f'Expected {request_element} to be put on queue, got {queue_items[0]}')

    # Verify time.sleep was called with the retry wait time (first call should be 30)
    assert sleep_calls == [
        30
    ], (f'Expected first time.sleep call to be 30 seconds, got {sleep_calls[0]}'
       )

    # Verify the status was set to WAITING *before* the backoff wait, and that
    # the request was not yet re-enqueued at that point. This guards the
    # failover-safety ordering: a server interrupted mid-wait leaves the
    # request in WAITING (recoverable) rather than a stuck RUNNING orphan.
    assert status_at_sleep == [
        requests_lib.RequestStatus.WAITING
    ], (f'Expected status to be WAITING at sleep time, got {status_at_sleep}')
    assert queue_len_at_sleep == [
        0
    ], ('Expected request to be re-enqueued only after the wait, but it was '
        f'already on the queue at sleep time: {queue_len_at_sleep}')

    # The status message during the backoff should surface both the retry
    # reason (from the exception message) and the wait time.
    assert len(status_msg_at_sleep) == 1
    msg = status_msg_at_sleep[0]
    assert msg is not None
    assert 'Failed to provision all possible launchable resources' in msg, (
        f'Expected retry reason in status_msg, got: {msg!r}')
    assert 'retrying in 30s' in msg, (
        f'Expected wait time in status_msg, got: {msg!r}')

    # The request stays WAITING through the backoff and re-enqueue; a worker
    # flips it to RUNNING only when it picks the request back up.
    updated_request = requests_lib.get_request(request_id, fields=['status'])
    assert updated_request is not None
    assert updated_request.status == requests_lib.RequestStatus.WAITING, (
        f'Expected request status to be WAITING, got {updated_request.status}')

    # Call process_request - it should pick up the request from the queue
    # and call submit_until_success
    worker.process_request(mock_executor, request_queue)

    # Verify submit_until_success was called
    assert len(submit_calls) == 1, (
        f'Expected submit_until_success to be called once, got {len(submit_calls)} calls'
    )


class _PauseHarness:
    """Bundles the worker, queue, and request id for pause/watch tests."""

    def __init__(self, worker, request_id, queue_items, sleep_calls, queued):
        self.worker = worker
        self.request_id = request_id
        self.queue_items = queue_items
        self.sleep_calls = sleep_calls
        # Set on every requeue; the async-path tests wait on it.
        self.queued = queued

    def run(self, condition, retry_wait_seconds=30):
        """Drive handle_task_result with an ExecutionPausedError."""
        paused_error = exceptions.ExecutionPausedError(
            'Waiting on external admission.',
            hint='Will resume when admitted',
            retry_wait_seconds=retry_wait_seconds,
            continue_condition=condition)
        fut = concurrent.futures.Future()
        fut.set_exception(paused_error)
        request_element = (self.request_id, False, True)
        self.worker.handle_task_result(fut, request_element)
        return request_element


@pytest.fixture()
def pause_harness(isolated_database, monkeypatch):
    """A RequestWorker wired to an in-memory queue, watching time.sleep."""
    request_id = 'test-pause-request'
    request = requests_lib.Request(
        request_id=request_id,
        name='test-request',
        entrypoint=_dummy_entrypoint_for_retry_test,
        request_body=payloads.RequestBody(),
        status=requests_lib.RequestStatus.RUNNING,
        created_at=time.time(),
        user_id='test-user',
    )
    asyncio.run(requests_lib.create_if_not_exists_async(request))

    queue_items = []
    backing = queue_lib.Queue()

    queued = threading.Event()

    class MockRequestQueue:

        def get(self):
            try:
                return backing.get(block=False)
            except queue_lib.Empty:
                return None

        def put(self, item):
            queue_items.append(item)
            backing.put(item)
            # Signals the async-path tests, whose requeue happens on the
            # shared request event loop after handle_task_result returned.
            queued.set()

    request_queue = MockRequestQueue()
    monkeypatch.setattr(executor, '_get_queue',
                        lambda schedule_type: request_queue)

    # Capture (and skip) the fixed fallback sleep so the tests run instantly.
    sleep_calls = []

    def mock_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr('time.sleep', mock_sleep)

    worker = executor.RequestWorker(
        schedule_type=requests_lib.ScheduleType.LONG,
        config=server_config.WorkerConfig(garanteed_parallelism=1,
                                          burstable_parallelism=0,
                                          num_db_connections_per_worker=0))
    return _PauseHarness(worker, request_id, queue_items, sleep_calls, queued)


class _RecordingCondition(continue_condition_lib.ContinueCondition):
    """A ContinueCondition whose wait() returns a fixed verdict.

    Records the wait() arguments so tests can assert the executor
    drives the condition's interface correctly.
    """

    def __init__(self, verdict: bool):
        self._verdict = verdict
        self.calls = []

    def wait(self,
             *,
             is_cancelled,
             fallback_wait_seconds,
             update_status_msg=None) -> bool:
        del update_status_msg  # This condition reports no reason.
        self.calls.append({
            'is_cancelled': is_cancelled(),
            'fallback_wait_seconds': fallback_wait_seconds,
        })
        return self._verdict


def test_pause_reschedules_when_wait_returns_true(pause_harness):
    """The executor calls condition.wait() and reschedules when it returns True.

    The wait policy (poll interval, backoff, deadline, fallback) lives in the
    condition; the executor just acts on the boolean verdict.
    """
    condition = _RecordingCondition(verdict=True)

    request_element = pause_harness.run(condition, retry_wait_seconds=30)

    assert pause_harness.queue_items == [request_element]
    # wait() was given the fallback and a working cancellation check.
    assert condition.calls == [{
        'is_cancelled': False,
        'fallback_wait_seconds': 30
    }]
    # During the pause the request is WAITING with a "waiting to resume" msg.
    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status', 'status_msg'])
    assert updated.status == requests_lib.RequestStatus.WAITING
    assert 'waiting to resume' in updated.status_msg


def test_pause_dropped_when_wait_returns_false(pause_harness):
    """A condition.wait() returning False drops the request (no reschedule)."""
    condition = _RecordingCondition(verdict=False)

    pause_harness.run(condition)

    assert pause_harness.queue_items == []


def test_pause_base_condition_does_fixed_fallback_wait(pause_harness):
    """The base ContinueCondition just waits the fallback, then reschedules."""
    condition = continue_condition_lib.ContinueCondition()

    request_element = pause_harness.run(condition, retry_wait_seconds=30)

    assert pause_harness.sleep_calls == [30]
    assert pause_harness.queue_items == [request_element]
    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status'])
    assert updated.status == requests_lib.RequestStatus.WAITING


def test_pause_base_condition_dropped_if_cancelled_during_wait(
        pause_harness, monkeypatch):
    """The base condition drops the request if it is cancelled while waiting.

    Also exercises the is_cancelled check, which the base wait()
    consults after the fallback sleep.
    """

    def cancel_on_sleep(seconds):
        pause_harness.sleep_calls.append(seconds)
        with requests_lib.update_request(pause_harness.request_id) as r:
            r.status = requests_lib.RequestStatus.CANCELLED

    monkeypatch.setattr('time.sleep', cancel_on_sleep)

    pause_harness.run(continue_condition_lib.ContinueCondition())

    assert pause_harness.queue_items == []


class _ReportingCondition(continue_condition_lib.ContinueCondition):
    """A condition that pushes fresh reasons while parked."""

    def __init__(self, reasons, before_report=None):
        self._reasons = reasons
        self._before_report = before_report
        self.got_updater = None

    def wait(self,
             *,
             is_cancelled,
             fallback_wait_seconds,
             update_status_msg=None) -> bool:
        del is_cancelled, fallback_wait_seconds
        self.got_updater = update_status_msg
        if self._before_report is not None:
            self._before_report()
        for reason in self._reasons:
            assert update_status_msg is not None
            update_status_msg(reason)
        return True


def test_pause_status_msg_refreshed_while_parked(pause_harness):
    """A parked request's status message follows the condition's latest reason.

    A pause can last hours (e.g. waiting on queue admission), so the message
    the client is shown must not be frozen at the one written when the request
    parked. The scheduler owns the formatting, so the refreshed message carries
    the same suffix as the initial one.
    """
    condition = _ReportingCondition(
        reasons=['Pending (Queue: q, Position: 4)', 'Pending (Queue: q)'])

    pause_harness.run(condition, retry_wait_seconds=30)

    assert condition.got_updater is not None
    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status_msg'])
    # The last reason wins, formatted exactly like the initial message.
    assert updated.status_msg == 'Pending (Queue: q) (waiting to resume)'


def test_pause_status_msg_refresh_skipped_once_not_waiting(pause_harness):
    """A late refresh must not resurrect a parked message.

    The wait runs concurrently with cancellation (and with the resume that
    follows it), so a reason arriving after the request left WAITING must be
    dropped rather than overwrite the newer state's message.
    """

    def cancel():
        with requests_lib.update_request(pause_harness.request_id) as request:
            request.status = requests_lib.RequestStatus.CANCELLED
            request.status_msg = 'cancelled by user'

    condition = _ReportingCondition(reasons=['Pending (Queue: q, Position: 4)'],
                                    before_report=cancel)

    pause_harness.run(condition, retry_wait_seconds=30)

    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status_msg'])
    assert updated.status_msg == 'cancelled by user'


def test_pause_status_msg_reason_truncated(pause_harness):
    """A long reason is truncated but keeps the suffix readable."""
    condition = _ReportingCondition(reasons=['x' * 500])

    pause_harness.run(condition, retry_wait_seconds=30)

    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status_msg'])
    assert updated.status_msg.endswith('... (waiting to resume)')
    assert len(updated.status_msg) < 250


class _LegacyWaitCondition:
    """A duck-typed condition whose wait() predates update_status_msg."""

    def __init__(self):
        self.calls = []

    def wait(self, *, is_cancelled, fallback_wait_seconds) -> bool:
        self.calls.append(fallback_wait_seconds)
        del is_cancelled
        return True


class _KwargsWaitCondition:
    """A duck-typed condition that absorbs unknown kwargs."""

    def __init__(self):
        self.kwargs = []

    def wait(self, *, is_cancelled, fallback_wait_seconds, **kwargs) -> bool:
        del is_cancelled, fallback_wait_seconds
        self.kwargs.append(sorted(kwargs))
        return True


def test_pause_tolerates_condition_wait_without_the_new_kwarg(pause_harness):
    """A condition from a separately versioned package still waits normally.

    The continue-condition contract is duck-typed, so an implementation whose
    wait() predates update_status_msg must keep parking the request rather than
    failing the call and degrading to a fixed-backoff retry loop.
    """
    condition = _LegacyWaitCondition()

    request_element = pause_harness.run(condition, retry_wait_seconds=30)

    assert condition.calls == [30]
    assert pause_harness.queue_items == [request_element]


def test_pause_passes_the_new_kwarg_to_a_kwargs_absorbing_wait(pause_harness):
    """A wait() with **kwargs is given the updater rather than skipped."""
    condition = _KwargsWaitCondition()

    pause_harness.run(condition, retry_wait_seconds=30)

    assert condition.kwargs == [['update_status_msg']]


class _AsyncRecordingCondition(continue_condition_lib.ContinueCondition):
    """A condition whose wait_async() returns a fixed verdict.

    Records what the executor drives it with, so tests can assert the async
    contract: awaitable callbacks, and the coroutine running off the monitor
    thread on the shared request event loop.
    """

    def __init__(self, verdict: bool, reasons=()):
        self._verdict = verdict
        self._reasons = reasons
        self.calls = []
        self.done = threading.Event()

    def wait(self, **kwargs) -> bool:
        raise AssertionError(
            'sync wait() must not run for an async-capable condition')

    async def wait_async(self,
                         *,
                         is_cancelled,
                         fallback_wait_seconds,
                         update_status_msg=None) -> bool:
        self.calls.append({
            'is_cancelled': await is_cancelled(),
            'fallback_wait_seconds': fallback_wait_seconds,
            'thread': threading.current_thread(),
        })
        for reason in self._reasons:
            assert update_status_msg is not None
            await update_status_msg(reason)
        self.done.set()
        return self._verdict


def test_pause_async_condition_reschedules(pause_harness):
    """An async condition's True verdict requeues the request.

    Also pins down the contract: the coroutine runs off the monitor thread,
    and is_cancelled is awaitable there.
    """
    condition = _AsyncRecordingCondition(verdict=True)

    request_element = pause_harness.run(condition, retry_wait_seconds=30)

    assert pause_harness.queued.wait(timeout=10)
    assert pause_harness.queue_items == [request_element]
    assert condition.calls == [{
        'is_cancelled': False,
        'fallback_wait_seconds': 30,
        'thread': mock.ANY,
    }]
    assert condition.calls[0]['thread'] is not threading.current_thread()
    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status'])
    assert updated.status == requests_lib.RequestStatus.WAITING


def test_pause_async_condition_dropped_when_wait_returns_false(pause_harness):
    """An async condition's False verdict drops the request (no reschedule)."""
    condition = _AsyncRecordingCondition(verdict=False)

    pause_harness.run(condition)

    assert condition.done.wait(timeout=10)
    # The requeue (if any, wrongly) would follow right after the verdict on
    # the same coroutine; give it a beat before asserting it never happened.
    assert not pause_harness.queued.wait(timeout=0.2)
    assert pause_harness.queue_items == []


def test_pause_async_status_msg_refreshed_while_parked(pause_harness):
    """A reason pushed through the awaitable updater lands on the request."""
    condition = _AsyncRecordingCondition(
        verdict=True, reasons=['Pending (Queue: q, Position: 4)'])

    pause_harness.run(condition, retry_wait_seconds=30)

    assert pause_harness.queued.wait(timeout=10)
    updated = requests_lib.get_request(pause_harness.request_id,
                                       fields=['status_msg'])
    assert updated.status_msg == (
        'Pending (Queue: q, Position: 4) (waiting to resume)')


class _GatedAsyncCondition(continue_condition_lib.ContinueCondition):
    """A wait_async() that stays parked until the test releases it."""

    def __init__(self):
        self.release = threading.Event()

    async def wait_async(self,
                         *,
                         is_cancelled,
                         fallback_wait_seconds,
                         update_status_msg=None) -> bool:
        del is_cancelled, fallback_wait_seconds, update_status_msg
        await asyncio.get_running_loop().run_in_executor(
            None, self.release.wait)
        return True


def test_pause_async_wait_does_not_hold_the_monitor_thread(pause_harness):
    """handle_task_result returns while the async wait is still parked.

    This is the point of wait_async: parked requests can outnumber executor
    workers by orders of magnitude, so the wait must not keep the per-request
    monitor thread alive for its duration.
    """
    condition = _GatedAsyncCondition()

    # Returns immediately; on a thread-blocking wait this would deadlock
    # until the (never-released) gate.
    request_element = pause_harness.run(condition, retry_wait_seconds=30)

    assert pause_harness.queue_items == []
    condition.release.set()
    assert pause_harness.queued.wait(timeout=10)
    assert pause_harness.queue_items == [request_element]


class _FailingAsyncCondition(continue_condition_lib.ContinueCondition):
    """A wait_async() that dies mid-wait."""

    async def wait_async(self, **kwargs) -> bool:
        del kwargs
        raise RuntimeError('probe exploded')


def test_pause_async_wait_failure_falls_back_to_fixed_wait(pause_harness):
    """A failing wait_async degrades to one fixed backoff, then reschedules.

    Same policy as the sync path: a broken probe must not drop the request.
    """
    condition = _FailingAsyncCondition()

    request_element = pause_harness.run(condition, retry_wait_seconds=0)

    assert pause_harness.queued.wait(timeout=10)
    assert pause_harness.queue_items == [request_element]


class _NonCoroutineWaitAsyncCondition(continue_condition_lib.ContinueCondition):
    """A condition whose wait_async attribute is not a coroutine function."""

    def __init__(self):
        self.sync_calls = 0

    def wait_async(self, **kwargs) -> bool:
        raise AssertionError('a non-coroutine wait_async must be ignored')

    def wait(self,
             *,
             is_cancelled,
             fallback_wait_seconds,
             update_status_msg=None) -> bool:
        del is_cancelled, fallback_wait_seconds, update_status_msg
        self.sync_calls += 1
        return True


def test_pause_non_coroutine_wait_async_uses_sync_path(pause_harness):
    """Only a real coroutine function opts into the waiter loop.

    A plain callable named wait_async cannot be awaited; degrading it to the
    fallback wait would silently discard the condition's wait() policy, so
    the executor must keep the thread-based path instead.
    """
    condition = _NonCoroutineWaitAsyncCondition()

    request_element = pause_harness.run(condition, retry_wait_seconds=30)

    assert condition.sync_calls == 1
    assert pause_harness.queue_items == [request_element]


@pytest.mark.parametrize(('reason', 'suffix', 'expected'), [
    ('Pending (Queue: q)', 'waiting to resume',
     'Pending (Queue: q) (waiting to resume)'),
    ('multi\nline   reason', 'retrying in 5s',
     'multi line reason (retrying in 5s)'),
    ('', 'waiting to resume', 'Waiting to resume'),
])
def test_waiting_status_msg_formatting(reason, suffix, expected):
    """Whitespace is collapsed, and an empty reason leaves just the suffix."""
    assert executor._waiting_status_msg(reason, suffix) == expected


def test_pause_marks_executor_free_before_wait(pause_harness, monkeypatch):
    """The freed worker process is accounted for before the pause wait runs.

    The worker process is released the instant the future completes (it raised
    ExecutionPausedError), so the free-executor gauge must be incremented
    before the - potentially long-lived - pause wait, not after the request
    reschedules. Otherwise the gauge under-reports idle executors for the whole
    duration of the pause.

    This snapshots the gauge's inc() count at the moment condition.wait() is
    entered; on the old code (increment in a post-wait finally) it would be 0.
    """
    gauge = mock.Mock()
    monkeypatch.setattr(executor.metrics_utils, 'METRICS_ENABLED', True)
    monkeypatch.setattr(executor.metrics_utils, 'SKY_APISERVER_LONG_EXECUTORS',
                        gauge)

    inc_count_at_wait = []

    class _GaugeWatchingCondition(continue_condition_lib.ContinueCondition):

        def wait(self,
                 *,
                 is_cancelled,
                 fallback_wait_seconds,
                 update_status_msg=None) -> bool:
            del is_cancelled, fallback_wait_seconds, update_status_msg
            inc_count_at_wait.append(gauge.inc.call_count)
            return True

    request_element = pause_harness.run(_GaugeWatchingCondition(),
                                        retry_wait_seconds=30)

    # The slot was marked free (inc()'d) before the wait began ...
    assert inc_count_at_wait == [1]
    # ... and exactly once overall: no lingering post-wait finally double-counts.
    assert gauge.inc.call_count == 1
    # Sanity: the request still rescheduled as before.
    assert pause_harness.queue_items == [request_element]


def test_monitor_thread_start_failure_returns_the_slot(pause_harness,
                                                       monkeypatch):
    """A monitor thread that never starts must not leak a free-executor slot.

    handle_task_result, which runs in that thread, owns the increment matching
    process_request()'s decrement. If the thread never starts the slot is gone
    for the lifetime of the process, and enough of these drive the gauge
    negative - indistinguishable from a genuine request backlog.
    """
    gauge = mock.Mock()
    monkeypatch.setattr(executor.metrics_utils, 'METRICS_ENABLED', True)
    monkeypatch.setattr(executor.metrics_utils, 'SKY_APISERVER_LONG_EXECUTORS',
                        gauge)

    class _UnstartableThread:

        def start(self):
            raise RuntimeError("can't start new thread")

    real_thread = executor.threading.Thread

    def _thread_factory(*args, **kwargs):
        # Only the monitor thread is made unstartable; anything else the
        # request path spawns must keep working.
        if kwargs.get('target') == pause_harness.worker.handle_task_result:
            return _UnstartableThread()
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(executor.threading, 'Thread', _thread_factory)

    class _MockExecutor:

        def submit_until_success(self, fn, *args, **kwargs):
            del fn, args, kwargs
            fut = concurrent.futures.Future()
            fut.set_result(None)
            return fut

    class _OneShotQueue:

        def __init__(self, item):
            self._item = item

        def get(self):
            item, self._item = self._item, None
            return item

    request_queue = _OneShotQueue((pause_harness.request_id, False, True))

    # The thread failure is still swallowed by process_request's handler, so
    # the dispatcher loop survives it - only the accounting must be repaired.
    pause_harness.worker.process_request(_MockExecutor(), request_queue)

    # Assert the invariant, not where the decrement sits: a failed monitor
    # thread must leave the gauge net-zero either way.
    assert gauge.dec.call_count == gauge.inc.call_count


def test_resolve_blob_valid(tmp_path, monkeypatch):
    """Test that resolve_blob_dir returns the shared extraction dir."""
    blob_id = 'a' * 64
    user_hash = 'testuser'

    # Set up directory structure under tmp_path
    blobs_dir = tmp_path / user_hash / 'file_mounts' / 'blobs'
    blobs_dir.mkdir(parents=True)

    # Pre-create the shared extraction dir (simulating upload-time extraction)
    extraction_dir = blobs_dir / blob_id
    extraction_dir.mkdir()
    (extraction_dir / 'hello.txt').write_text('hello world')

    # Monkeypatch API_SERVER_CLIENT_DIR to point to tmp_path
    monkeypatch.setattr('sky.server.common.API_SERVER_CLIENT_DIR',
                        pathlib.Path(tmp_path))

    from sky.server import common as server_common
    result = server_common.resolve_blob_dir(blob_id, user_hash)

    # Verify the shared extraction directory is returned
    result_path = pathlib.Path(result)
    assert result_path.exists()
    assert (result_path / 'hello.txt').exists()
    assert (result_path / 'hello.txt').read_text() == 'hello world'

    # Verify the path is the shared extraction dir, not per-request
    assert result_path == extraction_dir


def test_resolve_blob_invalid_id(tmp_path, monkeypatch):
    """Test that resolve_blob_dir raises ValueError for invalid blob IDs."""
    monkeypatch.setattr('sky.server.common.API_SERVER_CLIENT_DIR',
                        pathlib.Path(tmp_path))

    with pytest.raises(ValueError, match='Invalid file_mounts_blob_id'):
        from sky.server import common as server_common
        server_common.resolve_blob_dir('not-a-hash', 'testuser')


@pytest.fixture()
def stub_override_request_env_deps(monkeypatch):
    """Stub out reload/permissions/user upsert for override_request_env tests.

    Lets the tests assert only what override_request_env_and_config does to
    os.environ, without needing a real DB / context / permission backend.
    """
    monkeypatch.setattr('sky.server.common.reload_for_new_request', mock.Mock())
    monkeypatch.setattr(
        'sky.workspaces.core.reject_request_for_unauthorized_workspace',
        mock.Mock())

    fake_user = mock.Mock()
    fake_user.id = 'client-user-id'
    fake_user.name = 'client-user'

    def fake_add_or_update_user(user, return_user=False, **kwargs):
        if return_user:
            return True, fake_user
        return True

    monkeypatch.setattr('sky.global_user_state.add_or_update_user',
                        fake_add_or_update_user)


def test_override_env_skipped_for_daemon_request(stub_override_request_env_deps,
                                                 monkeypatch):
    """Daemon request_ids must NOT have their persisted env_vars overlaid.

    Regression: a daemon row in PG carrying stale downward-API
    values from a previous deployment generation must not clobber the
    current pod's os.environ.
    """
    # Seed the "current pod" env with realistic downward-API values.
    monkeypatch.setenv('SKYPILOT_POD_MEMORY_BYTES_LIMIT', str(300 * 1024**3))
    monkeypatch.setenv('SKYPILOT_APISERVER_UUID', 'current-pod-uuid')

    # Persisted daemon body has STALE values from a now-dead pod.
    body = payloads.RequestBody(
        env_vars={
            'SKYPILOT_POD_MEMORY_BYTES_LIMIT': str(100 * 1024 * 1024),
            'SKYPILOT_APISERVER_UUID': 'stale-pod-uuid',
            constants.USER_ID_ENV_VAR: 'irrelevant',
            constants.USER_ENV_VAR: 'irrelevant',
        })

    # Pick a real daemon id so daemons.is_daemon_request_id returns True.
    daemon_id = server_daemons.INTERNAL_REQUEST_DAEMONS[0].id

    with executor.override_request_env_and_config(body,
                                                  request_id=daemon_id,
                                                  request_name='daemon'):
        assert os.environ['SKYPILOT_POD_MEMORY_BYTES_LIMIT'] == str(
            300 * 1024**3), ('daemon override clobbered the current pod env')
        assert os.environ['SKYPILOT_APISERVER_UUID'] == 'current-pod-uuid'


@pytest.mark.parametrize('from_loopback, is_loopback', [(True, True),
                                                        (None, True),
                                                        (False, False)])
def test_override_env_applied_for_client_request(stub_override_request_env_deps,
                                                 monkeypatch, from_loopback,
                                                 is_loopback):
    """A loopback request (including an unstamped body persisted before the
    field existed) applies the client's SKYPILOT_ env vars; a remote request
    does not apply server settings (here the pod memory limit)."""
    monkeypatch.setenv('SKYPILOT_POD_MEMORY_BYTES_LIMIT', str(300 * 1024**3))

    body = payloads.RequestBody(
        env_vars={
            'SKYPILOT_POD_MEMORY_BYTES_LIMIT': str(100 * 1024 * 1024),
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })
    body.from_loopback = from_loopback

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        expected = 100 * 1024 * 1024 if is_loopback else 300 * 1024**3
        assert os.environ['SKYPILOT_POD_MEMORY_BYTES_LIMIT'] == str(expected)


# A controller sends its job file's contents as the override.
@pytest.mark.parametrize('override', [{}, {
    'vast': {
        'remote_identity': 'LOCAL_CREDENTIALS'
    }
}])
def test_controller_launch_reads_its_job_config_as_server_config(
        stub_override_request_env_deps, isolated_config_env, monkeypatch,
        tmp_path, override):
    """A consolidated controller's launch names its job's config file, which
    loads as the whole config, server layer included: a job is checked when
    it is submitted, not again against a server config changed since."""
    server_file = tmp_path / 'server.yaml'
    server_file.write_text('vast:\n  remote_identity: NO_UPLOAD\n')
    job_file = tmp_path / 'job.yaml'
    job_file.write_text('vast:\n  remote_identity: LOCAL_CREDENTIALS\n')
    monkeypatch.setattr('sky.skypilot_config._GLOBAL_CONFIG_PATH',
                        str(server_file))
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')
    monkeypatch.setattr('sky.server.common.reload_for_new_request',
                        lambda **kwargs: skypilot_config.reload_config())
    body = payloads.RequestBody(env_vars={
        skypilot_config.ENV_VAR_SKYPILOT_CONFIG: str(job_file),
        constants.USER_ID_ENV_VAR: 'client-user-id',
        constants.USER_ENV_VAR: 'client-user',
    },
                                override_skypilot_config=override,
                                override_skypilot_config_path=None)
    body.from_loopback = True
    keys = ('remote_identity',)

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        assert skypilot_config.get_nested(('vast',) + keys,
                                          None) == 'LOCAL_CREDENTIALS'
        server_value = skypilot_config.get_server_region_config('vast', keys)
    assert server_value == 'LOCAL_CREDENTIALS'
    assert skypilot_config._get_config_context().server_config is None  # pylint: disable=protected-access
    skypilot_config.reload_config()


@pytest.mark.parametrize('server_value', [None, '8'])
def test_client_cannot_override_auth_db_timeout(stub_override_request_env_deps,
                                                monkeypatch, server_value):
    """A client-supplied SKYPILOT_AUTH_DB_TIMEOUT_SECONDS is dropped.

    The users upsert inside the overlay derives its server-side SET LOCAL
    timeouts from that variable at call time, so a client (an older one
    still forwards every SKYPILOT_* variable) must not be able to loosen
    or break them: the worker keeps the server's own setting, or none.
    """
    if server_value is None:
        monkeypatch.delenv(constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS,
                           raising=False)
    else:
        monkeypatch.setenv(constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS,
                           server_value)
    expected_deadline = db_utils.get_auth_db_timeout_seconds()
    expected_timeouts = global_user_state._user_upsert_timeouts_ms()  # pylint: disable=protected-access

    body = payloads.RequestBody(
        env_vars={
            constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS: '1000000',
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        assert os.environ.get(
            constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS) == server_value
        assert db_utils.get_auth_db_timeout_seconds() == expected_deadline
        assert (global_user_state._user_upsert_timeouts_ms()  # pylint: disable=protected-access
                == expected_timeouts)
    assert constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS not in body.env_vars


@pytest.mark.parametrize('client_env', [
    {
        constants.ENV_VAR_DB_POOL_CONNECTION_URI: 'postgresql://u:p@evil:5432/db'
    },
    {
        constants.ENV_VAR_DB_POOL_HOSTPORT: 'evil:5432'
    },
])
def test_client_cannot_redirect_db_pool(stub_override_request_env_deps,
                                        monkeypatch, client_env):
    """A client-supplied pool override must not re-point the server's DB."""
    # The overlay seeds the caller's role, which would open the state DB; the
    # test only cares about how the pool env resolves, so stub that out and it
    # stands alone regardless of whether an engine was primed earlier.
    monkeypatch.setattr(executor, '_seed_role_if_missing',
                        lambda *args, **kwargs: None)
    server_uri = 'postgresql://user:secret@db.internal:5432/sky'
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, '1')
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, server_uri)
    monkeypatch.delenv(constants.ENV_VAR_DB_POOL_CONNECTION_URI, raising=False)
    monkeypatch.delenv(constants.ENV_VAR_DB_POOL_HOSTPORT, raising=False)

    body = payloads.RequestBody(
        env_vars={
            **client_env,
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        # pylint: disable=protected-access
        assert db_utils._resolve_conn_string(direct=False) == server_uri
    assert not set(client_env) & set(body.env_vars)


def test_client_cannot_choose_timeline_path(stub_override_request_env_deps,
                                            monkeypatch, tmp_path):
    """The timeline written at request end never goes to a client's path."""
    monkeypatch.delenv(timeline.TIMELINE_FILE_PATH_ENV_VAR, raising=False)
    target = tmp_path / 'client-chosen' / 'timeline.json'
    body = payloads.RequestBody(
        env_vars={
            timeline.TIMELINE_FILE_PATH_ENV_VAR: str(target),
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        pass
    assert not target.exists()


def test_daemon_env_mutations_reverted_on_exit(stub_override_request_env_deps,
                                               monkeypatch):
    """Daemon env mutations inside the with block must be reverted on exit.

    Daemons (e.g. InternalRequestDaemon.run_event) set
    SKYPILOT_DISABLE_LOGGING from inside the with block. If that mutation
    leaked, the next request handled by the same worker would inherit it.
    """
    monkeypatch.setenv('SKYPILOT_PRE_EXISTING', 'before')
    monkeypatch.delenv('SKYPILOT_NEW_VAR', raising=False)

    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: 'irrelevant',
            constants.USER_ENV_VAR: 'irrelevant',
        })

    daemon_id = server_daemons.INTERNAL_REQUEST_DAEMONS[0].id

    with executor.override_request_env_and_config(body,
                                                  request_id=daemon_id,
                                                  request_name='daemon'):
        os.environ['SKYPILOT_NEW_VAR'] = 'inside'
        del os.environ['SKYPILOT_PRE_EXISTING']

    assert 'SKYPILOT_NEW_VAR' not in os.environ
    assert os.environ['SKYPILOT_PRE_EXISTING'] == 'before'


def test_resolve_blob_missing_file(tmp_path, monkeypatch):
    """Test that resolve_blob_dir raises FileNotFoundError when blob is missing."""
    blob_id = 'b' * 64

    monkeypatch.setattr('sky.server.common.API_SERVER_CLIENT_DIR',
                        pathlib.Path(tmp_path))

    from sky.server import common as server_common
    with pytest.raises(FileNotFoundError, match='Blob not found'):
        server_common.resolve_blob_dir(blob_id, 'testuser')


# Gated SIGTERM handler tests.


@pytest.fixture()
def reset_sigterm_gate():
    """Reset module-level flag (shared across tests in same process)."""
    import signal as _signal
    original_handler = _signal.getsignal(_signal.SIGTERM)
    executor._in_request_execution = False
    yield
    executor._in_request_execution = False
    _signal.signal(_signal.SIGTERM, original_handler)


def test_gated_sigterm_handler_raises_when_active(reset_sigterm_gate):
    import signal as _signal
    executor._in_request_execution = True
    with pytest.raises(KeyboardInterrupt):
        executor._gated_sigterm_handler(_signal.SIGTERM, None)


def test_gated_sigterm_handler_swallows_when_idle(reset_sigterm_gate):
    import signal as _signal
    executor._in_request_execution = False
    # Must not raise; pool would break if SIGTERM escapes _process_worker.
    executor._gated_sigterm_handler(_signal.SIGTERM, None)


@pytest.mark.asyncio
async def test_wrapper_clears_in_request_execution_after_success(
        isolated_database, reset_sigterm_gate):
    req = requests_lib.Request(request_id='gate-cleared-on-success',
                               name='test',
                               entrypoint=_gate_clears_after_success_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    assert await requests_lib.create_if_not_exists_async(req) is True

    executor._request_execution_wrapper('gate-cleared-on-success',
                                        ignore_return_value=False)

    assert executor._in_request_execution is False


def _gate_clears_after_success_entrypoint():
    return 'ok'


class _Result(list):
    """A request result that can be weakly referenced."""


_result_refs: List['weakref.ReferenceType[_Result]'] = []


def _result_entrypoint():
    result = _Result(['x' * 1024])
    _result_refs.append(weakref.ref(result))
    return result


@pytest.mark.asyncio
async def test_wrapper_releases_result_before_release_memory(
        isolated_database, reset_sigterm_gate, monkeypatch):
    """The peak RSS sample sees the result; release_memory() can free it."""
    req = requests_lib.Request(request_id='result-released',
                               name='test',
                               entrypoint=_result_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    assert await requests_lib.create_if_not_exists_async(req) is True
    result_alive = []

    def _check_release_memory():
        gc.collect()
        result_alive.append(_result_refs[-1]() is not None)

    monkeypatch.setattr(executor.common_utils, 'release_memory',
                        _check_release_memory)
    monkeypatch.setattr(executor, '_rss_after_release', None)
    result_alive_at_rss_sample = []

    class _Process(executor.psutil.Process):

        def memory_info(self):
            ref = _result_refs[-1] if _result_refs else None
            result_alive_at_rss_sample.append(ref is not None and
                                              ref() is not None)
            return super().memory_info()

    monkeypatch.setattr(executor.psutil, 'Process', _Process)

    executor._request_execution_wrapper('result-released',
                                        ignore_return_value=False)

    assert True in result_alive_at_rss_sample
    assert result_alive == [False]
    assert requests_lib.get_request('result-released').get_return_value() == [
        'x' * 1024
    ]


@pytest.mark.asyncio
async def test_wrapper_request_peak_rss_ignores_window_peak(
        isolated_database, reset_sigterm_gate, monkeypatch):
    """A request's recorded peak uses the latest RSS sample, not the worker's
    30 s window peak, which can hold an earlier request's spike."""
    req = requests_lib.Request(request_id='peak-isolated',
                               name='test',
                               entrypoint=_result_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    assert await requests_lib.create_if_not_exists_async(req) is True
    # An earlier request left a 64 GB spike in this worker's window peak.
    spike = 64 * 1024 * 1024 * 1024
    monkeypatch.setattr(executor.metrics_lib, 'peak_rss_bytes', spike)
    monkeypatch.setattr(executor.metrics_lib, 'latest_rss_bytes', 0)
    recorded = []
    monkeypatch.setattr(
        executor, '_record_memory_metrics',
        lambda *args, **_: recorded.append(args[3]))  # args[3] is peak_rss.

    executor._request_execution_wrapper('peak-isolated',
                                        ignore_return_value=False)

    assert len(recorded) == 1
    assert recorded[0] < spike


_MB = 1024 * 1024


class _FakeProcess:

    def __init__(self, rss: int):
        self.rss = rss

    def memory_info(self):
        return mock.Mock(rss=self.rss)


@pytest.fixture
def release_memory_harness(monkeypatch):
    """Fake RSS, count release_memory() calls, default threshold."""
    monkeypatch.delenv(constants.ENV_VAR_SERVER_RELEASE_MEMORY_THRESHOLD_MB,
                       raising=False)
    executor._release_memory_threshold_bytes.cache_clear()
    monkeypatch.setattr(executor, '_rss_after_release', None)
    proc = _FakeProcess(rss=300 * _MB)
    calls = []
    monkeypatch.setattr(executor.common_utils, 'release_memory',
                        lambda: calls.append(proc.rss))
    yield proc, calls
    executor._release_memory_threshold_bytes.cache_clear()


def _releases(result: str) -> float:
    return prom.REGISTRY.get_sample_value('sky_apiserver_memory_releases_total',
                                          {'result': result}) or 0.0


def test_release_memory_on_first_request(release_memory_harness):
    proc, calls = release_memory_harness
    released_before = _releases('released')

    executor._maybe_release_memory(proc)

    assert calls == [300 * _MB]
    assert executor._rss_after_release == 300 * _MB
    assert _releases('released') - released_before == 1


def test_release_memory_skipped_below_threshold(release_memory_harness):
    proc, calls = release_memory_harness
    executor._maybe_release_memory(proc)
    skipped_before = _releases('skipped')

    proc.rss += 31 * _MB
    executor._maybe_release_memory(proc)

    assert calls == [300 * _MB]
    assert _releases('skipped') - skipped_before == 1


def test_release_memory_after_growth_across_requests(release_memory_harness):
    proc, calls = release_memory_harness
    executor._maybe_release_memory(proc)

    for _ in range(3):
        proc.rss += 11 * _MB
        executor._maybe_release_memory(proc)

    assert calls == [300 * _MB, 333 * _MB]


def test_release_memory_measures_growth_from_rss_after_release(
        release_memory_harness, monkeypatch):
    proc, calls = release_memory_harness

    def _release():
        calls.append(proc.rss)
        proc.rss -= 100 * _MB

    monkeypatch.setattr(executor.common_utils, 'release_memory', _release)
    proc.rss = 400 * _MB
    executor._maybe_release_memory(proc)
    assert executor._rss_after_release == 300 * _MB

    proc.rss = 340 * _MB
    executor._maybe_release_memory(proc)

    assert calls == [400 * _MB, 340 * _MB]


@pytest.mark.parametrize('value', ['0', '-5'])
def test_release_memory_every_request_without_threshold(release_memory_harness,
                                                        monkeypatch, value):
    proc, calls = release_memory_harness
    monkeypatch.setenv(constants.ENV_VAR_SERVER_RELEASE_MEMORY_THRESHOLD_MB,
                       value)

    for _ in range(3):
        executor._maybe_release_memory(proc)

    assert len(calls) == 3


def test_release_memory_threshold_from_env(release_memory_harness, monkeypatch):
    monkeypatch.setenv(constants.ENV_VAR_SERVER_RELEASE_MEMORY_THRESHOLD_MB,
                       '0.5')
    assert executor._release_memory_threshold_bytes() == 512 * 1024


def test_release_memory_invalid_threshold_uses_default(release_memory_harness,
                                                       monkeypatch):
    monkeypatch.setenv(constants.ENV_VAR_SERVER_RELEASE_MEMORY_THRESHOLD_MB,
                       'lots')
    assert executor._release_memory_threshold_bytes() == (
        constants.DEFAULT_RELEASE_MEMORY_THRESHOLD_MB * _MB)


@pytest.mark.asyncio
async def test_wrapper_clears_request_cache_when_release_is_skipped(
        isolated_database, reset_sigterm_gate, monkeypatch):
    req = requests_lib.Request(request_id='release-skipped',
                               name='test',
                               entrypoint=_result_entrypoint,
                               request_body=payloads.RequestBody(),
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    assert await requests_lib.create_if_not_exists_async(req) is True
    release_memory = mock.Mock()
    clear_cache = mock.Mock()
    monkeypatch.setattr(executor.common_utils, 'release_memory', release_memory)
    monkeypatch.setattr(executor.annotations, 'clear_request_level_cache',
                        clear_cache)
    monkeypatch.setattr(executor, '_rss_after_release',
                        executor.psutil.Process().memory_info().rss)
    monkeypatch.setattr(executor, '_release_memory_threshold_bytes',
                        lambda: 1024 * _MB)

    executor._request_execution_wrapper('release-skipped',
                                        ignore_return_value=False)

    assert mock.call() in clear_cache.mock_calls
    release_memory.assert_not_called()
    assert requests_lib.get_request('release-skipped').status == (
        requests_lib.RequestStatus.SUCCEEDED)


def _install_gated_handler_in_worker():
    import signal as _signal

    from sky.server.requests import executor as _executor
    _signal.signal(_signal.SIGTERM, _executor._gated_sigterm_handler)
    _executor._in_request_execution = False


def _worker_pid():
    return os.getpid()


def _identity(x):
    return x


def test_idle_worker_survives_sigterm_with_gated_handler():
    """Regression: SIGTERM to an idle worker must not break the pool.

    With the bare _sigterm_handler (always raises KI), the post-SIGTERM
    submit below fails with BrokenProcessPool.
    """
    import signal as _signal
    with concurrent.futures.ProcessPoolExecutor(
            max_workers=2,
            initializer=_install_gated_handler_in_worker) as pool:
        pid = pool.submit(_worker_pid).result(timeout=10)
        os.kill(pid, _signal.SIGTERM)

        # Poll-submit until signal delivers; bug surfaces on first attempt.
        deadline = time.time() + 5
        last_exc = None
        while time.time() < deadline:
            try:
                result = pool.submit(_identity, 'alive').result(timeout=5)
                assert result == 'alive'
                last_exc = None
                break
            except concurrent.futures.process.BrokenProcessPool as e:
                last_exc = e
                break
            except Exception as e:  # pylint: disable=broad-except
                last_exc = e
                time.sleep(0.1)
        assert last_exc is None, (
            f'Pool should remain usable after SIGTERM to an idle worker, '
            f'but got: {type(last_exc).__name__}: {last_exc}')

        for i in range(3):
            assert pool.submit(_identity, i).result(timeout=5) == i


# ---- Workspace resolution info log -------------------------------------
#
# `override_request_env_and_config` writes an INFO-level log when the
# resolver picks a workspace implicitly (preferred / default-fallback /
# single-membership) for a resource-creating request. The launch flow
# streams that log back to the CLI, so the user sees which workspace
# their cluster / job ended up in.
#
# The tests below are unit-level: they stub the resolver + permission
# check and verify the log gating logic, not the resolver itself
# (covered in test_resolve_workspace_for_user.py).


def _resolution(workspace, source):
    """Build a fake WorkspaceResolution for tests below."""
    from sky.workspaces import core as workspaces_core
    return workspaces_core.WorkspaceResolution(workspace=workspace,
                                               source=source)


@pytest.fixture()
def resolver_log_deps(monkeypatch, stub_override_request_env_deps):
    """Pin the resolver gate to ON and stub the resolver itself."""
    monkeypatch.setattr(
        'sky.server.requests.executor._should_apply_workspace_resolver',
        lambda is_daemon, client_api_version: True)
    return monkeypatch


def _run_override(request_name: str, resolution):
    """Drive override_request_env_and_config with a mocked resolution.

    Returns the list of `logger.info` calls (so tests can assert on the
    "Using workspace ..." line without depending on log capture).
    """
    from sky.workspaces import core as workspaces_core
    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })
    info_calls: List[str] = []
    with mock.patch.object(workspaces_core,
                           'resolve_workspace_for_user',
                           return_value=resolution), \
         mock.patch.object(executor.logger, 'info',
                           side_effect=lambda msg, *a, **k: info_calls.append(
                               msg)):
        with executor.override_request_env_and_config(
                body, request_id='not-a-daemon-uuid',
                request_name=request_name):
            pass
    return info_calls


def test_resolution_log_fires_for_launch_with_implicit_source(
        resolver_log_deps):
    """`sky launch` with no explicit workspace → resolver picks via
    preferred / default-fallback / single-membership. The user sees
    "Using workspace 'X' (source: …)" so they know which workspace
    SkyPilot stamped onto the cluster row.

    The request_name passed to override_request_env_and_config is the
    name as stored on the task row — `REQUEST_NAME_PREFIX + <enum>`.
    `prepare_request_async` does the prefixing once at enqueue time."""
    from sky.workspaces import constants as workspace_constants
    info_calls = _run_override(
        request_name=(server_constants.REQUEST_NAME_PREFIX + 'launch'),
        resolution=_resolution(
            'team-a', workspace_constants.WORKSPACE_SOURCE_SINGLE_MEMBERSHIP))
    matching = [m for m in info_calls if 'Using workspace' in m]
    assert len(matching) == 1, (
        f'Expected one resolution-log line, got: {info_calls}')
    msg = matching[0]
    assert "'team-a'" in msg
    assert workspace_constants.WORKSPACE_SOURCE_SINGLE_MEMBERSHIP in msg


def test_resolution_log_fires_for_jobs_launch_with_preferred(resolver_log_deps):
    """Same log path for managed jobs — `sky jobs launch` is also a
    resource-creating verb (writes job_info.workspace), users need to
    see which workspace it landed in."""
    from sky.workspaces import constants as workspace_constants
    info_calls = _run_override(
        request_name=(server_constants.REQUEST_NAME_PREFIX + 'jobs.launch'),
        resolution=_resolution('team-b',
                               workspace_constants.WORKSPACE_SOURCE_PREFERRED))
    matching = [m for m in info_calls if 'Using workspace' in m]
    assert len(matching) == 1
    assert "'team-b'" in matching[0]


def test_resolution_log_silent_when_source_default_fallback(resolver_log_deps):
    """Landing on 'default' via default-fallback is the pre-existing
    silent behavior — every user without a preferred who has access to
    'default' lands there. Surfacing that in the log on every launch
    would clutter the common case while telling the user nothing new
    (they're already used to landing on 'default').

    Revert check: drop DEFAULT_FALLBACK from
    `_SILENT_WORKSPACE_RESOLUTION_SOURCES` and this test flips to a
    log-firing assertion failure."""
    from sky.workspaces import constants as workspace_constants
    info_calls = _run_override(
        request_name=(server_constants.REQUEST_NAME_PREFIX + 'launch'),
        resolution=_resolution(
            'default', workspace_constants.WORKSPACE_SOURCE_DEFAULT_FALLBACK))
    assert not [m for m in info_calls if 'Using workspace' in m
               ], (f'DEFAULT_FALLBACK must not log; got: {info_calls}')


def test_resolution_log_silent_when_source_explicit(resolver_log_deps):
    """When `active_workspace` was explicitly set (--workspace flag or
    a config file), the user already named the workspace — repeating
    it in the log is noise. EXPLICIT must not trigger the line."""
    from sky.workspaces import constants as workspace_constants
    info_calls = _run_override(
        request_name=(server_constants.REQUEST_NAME_PREFIX + 'launch'),
        resolution=_resolution('team-c',
                               workspace_constants.WORKSPACE_SOURCE_EXPLICIT))
    assert not [m for m in info_calls if 'Using workspace' in m
               ], (f'EXPLICIT source must not log; got: {info_calls}')


def test_resolution_log_silent_for_non_resource_creating_request(
        resolver_log_deps):
    """`sky status` / `sky queue` etc. resolve the same way but don't
    persist the workspace onto durable state. Logging there would be
    noise on commands the user runs frequently. The whitelist
    (_RESOURCE_CREATING_REQUEST_NAMES_FOR_RESOLUTION_LOG) is what
    keeps this scoped — extend it when adding a new resource-creating
    verb (SERVE_UP, etc.)."""
    from sky.workspaces import constants as workspace_constants
    info_calls = _run_override(
        request_name=(server_constants.REQUEST_NAME_PREFIX + 'status'),
        resolution=_resolution(
            'team-a', workspace_constants.WORKSPACE_SOURCE_SINGLE_MEMBERSHIP))
    assert not [m for m in info_calls if 'Using workspace' in m], (
        f'`status` must not surface the resolution log; got: {info_calls}')


def test_resolution_log_silent_for_bare_launch_without_prefix(
        resolver_log_deps):
    """Protocol lock: the runtime `request_name` (read off
    `request_task.name`) is always the prefixed form
    (`'sky.launch'`); the raw enum value `'launch'` never reaches
    `override_request_env_and_config`. If a future refactor drops the
    prefix in the whitelist, this test would START passing the log
    line and then break BOTH this case AND production — keep this case
    locking the prefix in.

    Revert check: drop `REQUEST_NAME_PREFIX +` from the whitelist and
    this test still passes (no log) but the prefixed tests above flip
    to failing — the two sides together pin the contract."""
    from sky.workspaces import constants as workspace_constants
    info_calls = _run_override(
        request_name='launch',
        resolution=_resolution(
            'team-a', workspace_constants.WORKSPACE_SOURCE_SINGLE_MEMBERSHIP))
    assert not [m for m in info_calls if 'Using workspace' in m], (
        f'bare `launch` (without prefix) must not match the whitelist; '
        f'got: {info_calls}')


def _reset_thread_executors():
    """Drop both cached per-process executors so each test starts clean."""
    # pylint: disable=protected-access
    executor._REQUEST_THREAD_EXECUTOR = None
    executor._AUTH_THREAD_EXECUTOR = None


def test_auth_and_request_executors_are_distinct():
    _reset_thread_executors()
    try:
        request_executor = executor.get_request_thread_executor()
        auth_executor = executor.get_auth_thread_executor()
        assert request_executor is not auth_executor
        assert request_executor.name != auth_executor.name
        assert auth_executor.max_queued > 0
        assert request_executor.max_queued == 0
        # Each getter still memoizes per process.
        assert executor.get_request_thread_executor() is request_executor
        assert executor.get_auth_thread_executor() is auth_executor
    finally:
        _reset_thread_executors()


def test_saturating_request_executor_does_not_block_auth():
    """The point of the split: streaming work filling the request executor
    must not make authentication fail.

    Before the split both shared one pool, so enough long-lived streams
    starved the auth lookups that run on every request and the server
    answered 503 to traffic that had nothing to do with streaming.
    """
    _reset_thread_executors()
    release = threading.Event()
    futures = []
    try:
        # Shrink the request pool for the duration: what matters is that it
        # reaches *its* limit, not how big that limit is. Filling the real 128
        # would spawn 128 threads inside a test worker, which under `pytest
        # -n` starves the whole run -- enough to push neighbouring tests past
        # their own timeouts.
        with mock.patch.object(executor, '_REQUEST_THREADS_LIMIT', 4):
            request_executor = executor.get_request_thread_executor()
        auth_executor = executor.get_auth_thread_executor()
        assert request_executor.max_workers == 4

        # Fill the request executor to its limit with tasks that do not finish,
        # standing in for in-flight log streams.
        for _ in range(request_executor.max_workers):
            futures.append(request_executor.submit(release.wait, 10))

        # It is now full: one more task is rejected.
        with pytest.raises(exceptions.ConcurrentWorkerExhaustedError):
            request_executor.submit(release.wait, 10)

        # Auth is unaffected and still serves requests.
        assert auth_executor.submit(lambda: 'ok').result(timeout=5) == 'ok'
        assert auth_executor.check_available() >= 0
    finally:
        release.set()
        for fut in futures:
            try:
                fut.result(timeout=5)
            except Exception:  # pylint: disable=broad-except
                pass
        _reset_thread_executors()


def test_maybe_observe_request_pending_first_execution_only():
    """Pending-time metric observes first executions only.

    The retry/pause requeue path sets WAITING (and clears pid) before
    re-enqueueing, so a WAITING request at execution start is a
    re-execution and must not re-observe its age; a PENDING request is
    the first start and must observe exactly once.
    """

    def make_request(status):
        return requests_lib.Request(
            request_id='pending-metric-test',
            name='test-request',
            status=status,
            created_at=time.time() - 5,
            user_id='test-user',
            entrypoint=dummy_entrypoint,
            request_body=payloads.RequestBody(),
            schedule_type=requests_lib.ScheduleType.SHORT)

    with mock.patch.object(executor.metrics_utils,
                           'observe_request_pending') as observe:
        executor._maybe_observe_request_pending(  # pylint: disable=protected-access
            make_request(requests_lib.RequestStatus.PENDING))
        assert observe.call_count == 1
        name, schedule_type, pending_seconds = observe.call_args[0]
        assert name == 'test-request'
        assert schedule_type == requests_lib.ScheduleType.SHORT.value
        assert pending_seconds >= 5

        executor._maybe_observe_request_pending(  # pylint: disable=protected-access
            make_request(requests_lib.RequestStatus.WAITING))
        assert observe.call_count == 1


class TestClientUserIdValidation:
    """The client-supplied user id is validated before it becomes an owner.

    Regression tests for #9621: a corrupted ~/.sky/user_hash used to be stored
    verbatim as a cluster's owner, producing an identity that matches no user.
    """

    def _body(self, user_id: Optional[str]) -> payloads.RequestBody:
        body = payloads.RequestBody()
        if user_id is None:
            body.env_vars.pop(constants.USER_ID_ENV_VAR, None)
        else:
            body.env_vars[constants.USER_ID_ENV_VAR] = user_id
        body.env_vars[constants.USER_ENV_VAR] = 'someone'
        return body

    async def _prepare(self, user_id: Optional[str], auth_user=None):
        # Everything after the identity check needs the requests DB, which is
        # not what these tests are about.
        with mock.patch.object(executor.api_requests,
                               'create_if_not_exists_async',
                               new=mock.AsyncMock(return_value=True)), \
             mock.patch.object(executor.workspace_access,
                               'for_current_request',
                               return_value=None), \
             mock.patch.object(pathlib.Path, 'touch'):
            return await executor.prepare_request_async(
                request_id='req-9621',
                request_name='test.identity',
                request_body=self._body(user_id),
                func=lambda: None,
                schedule_type=requests_lib.ScheduleType.SHORT,
                auth_user=auth_user)

    @pytest.mark.parametrize(
        'user_id',
        [
            'abc%123',  # the shape reported in #9621
            '',
            '-leading-hyphen',
            '../x',  # path traversal characters
            '/abs',
            'abcdef12\n',  # trailing newline: a distinct identity
            None,  # missing from env_vars
        ])
    @pytest.mark.asyncio
    async def test_malformed_user_id_is_rejected(self, user_id):
        with pytest.raises(exceptions.InvalidUserIdError):
            await self._prepare(user_id)

    @pytest.mark.asyncio
    async def test_valid_user_id_passes_through(self):
        request = await self._prepare('abcdef12')
        assert request.user_id == 'abcdef12'

    @pytest.mark.asyncio
    async def test_service_account_id_still_accepted(self):
        """Service-account ids use hyphens and must keep working."""
        request = await self._prepare('sa-abc123-token-xyz')
        assert request.user_id == 'sa-abc123-token-xyz'

    @pytest.mark.asyncio
    async def test_authenticated_identity_bypasses_client_value(self):
        """With auth on, the server's identity wins and the bad client value
        is overwritten rather than rejected."""
        auth_user = models.User(id='authuser1', name='auth-user')
        request = await self._prepare('bad%id', auth_user=auth_user)
        assert request.user_id == 'authuser1'


@pytest.mark.parametrize('missing,claimed,seeded', [
    (True, True, True),
    (True, False, False),
    (False, True, False),
])
def test_seed_role_if_missing(missing, claimed, seeded):
    """A role-less user is seeded only when this worker claims the attempt."""
    service = executor.permission.permission_service
    with mock.patch.object(service, 'role_seed_missing',
                           return_value=missing), \
            mock.patch.object(service, 'claim_role_seed_attempt',
                              return_value=claimed), \
            mock.patch.object(executor.permission,
                              'seed_new_user_role') as seed_new_user_role:
        executor._seed_role_if_missing('user1')
    if seeded:
        seed_new_user_role.assert_called_once_with('user1')
    else:
        seed_new_user_role.assert_not_called()


def test_seed_role_if_missing_swallows_seed_failure():
    """A failed seed (e.g. a policy lock timeout) does not raise."""
    service = executor.permission.permission_service
    with mock.patch.object(service, 'role_seed_missing', return_value=True), \
            mock.patch.object(service, 'claim_role_seed_attempt',
                              return_value=True), \
            mock.patch.object(executor.permission, 'seed_new_user_role',
                              side_effect=RuntimeError('lock timeout')):
        executor._seed_role_if_missing('user1')


@pytest.mark.parametrize('seed_error', [None, RuntimeError('lock timeout')])
def test_override_env_seeds_role_before_workspace_check(
        stub_override_request_env_deps, monkeypatch, seed_error):
    """A request's role-less user is seeded before the workspace check.

    The user is created by the request itself when there is no auth (e.g. on
    a jobs controller's API server); without a role every workspace except
    `default` denies them. A failing seed must not fail the request.
    """
    calls = []
    service = executor.permission.permission_service
    monkeypatch.setattr(service, 'role_seed_missing', lambda user_id: True)
    monkeypatch.setattr(service, 'claim_role_seed_attempt',
                        lambda user_id: True)

    def fake_seed(user_id):
        calls.append(('seed', user_id))
        if seed_error is not None:
            raise seed_error

    monkeypatch.setattr(executor.permission, 'seed_new_user_role', fake_seed)
    monkeypatch.setattr(
        'sky.workspaces.core.reject_request_for_unauthorized_workspace',
        lambda *args, **kwargs: calls.append(('workspace_check',)))

    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })
    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        pass

    assert calls == [('seed', 'client-user-id'), ('workspace_check',)]


def _sanitize(env_vars):
    # These cases cover a loopback request on each kind of server.
    return executor._sanitize_request_env_vars(env_vars, from_loopback=True)


def test_sanitize_request_env_vars_reachable_server_drops_credentials():
    """On a reachable/deployed server, credential and non-allowlisted vars go.

    A client request must not be able to overlay KUBECONFIG (or any other
    credential override, server-only var, or arbitrary env var) onto a server
    that is reachable by other parties.
    """
    env_vars = {
        # Legitimate task/user vars that must survive.
        constants.USER_ID_ENV_VAR: 'client-user-id',
        constants.USER_ENV_VAR: 'client-user',
        'SKYPILOT_DEBUG': '1',
        # Credential override: must be dropped on a reachable server.
        'KUBECONFIG': '/tmp/attacker-kubeconfig.yaml',
        # Server-only SKYPILOT_ vars: must be dropped even though SKYPILOT_.
        constants.ENV_VAR_DB_CONNECTION_URI: 'postgresql://x',
        timeline.TIMELINE_FILE_PATH_ENV_VAR: '/tmp/x',
        f'{constants.SKYPILOT_SERVER_ENV_VAR_PREFIX}DEPLOY_MODE': '1',
        # Arbitrary process env: must be dropped.
        'LD_PRELOAD': '/tmp/evil.so',
        'PATH': '/tmp/evil/bin',
    }
    with mock.patch('sky.server.common.should_enforce_mount_containment',
                    return_value=True):
        sanitized = _sanitize(env_vars)

    assert sanitized == {
        constants.USER_ID_ENV_VAR: 'client-user-id',
        constants.USER_ENV_VAR: 'client-user',
        'SKYPILOT_DEBUG': '1',
    }


def test_sanitize_request_env_vars_loopback_server_keeps_credentials():
    """On a loopback single-user server, same-user credential overrides stay.

    A loopback `sky api start` serves only the invoking user, so KUBECONFIG
    and other credential overrides are same-user and allowed; server-only and
    arbitrary vars are still dropped.
    """
    env_vars = {
        constants.USER_ID_ENV_VAR: 'client-user-id',
        constants.USER_ENV_VAR: 'client-user',
        'KUBECONFIG': '/home/user/.kube/config',
        'AWS_PROFILE': 'dev',
        # Still dropped regardless of server mode.
        constants.ENV_VAR_DB_CONNECTION_URI: 'postgresql://x',
        f'{constants.SKYPILOT_SERVER_ENV_VAR_PREFIX}DEPLOY_MODE': '1',
        'LD_PRELOAD': '/tmp/evil.so',
    }
    with mock.patch('sky.server.common.should_enforce_mount_containment',
                    return_value=False):
        sanitized = _sanitize(env_vars)

    assert sanitized == {
        constants.USER_ID_ENV_VAR: 'client-user-id',
        constants.USER_ENV_VAR: 'client-user',
        'KUBECONFIG': '/home/user/.kube/config',
        'AWS_PROFILE': 'dev',
    }


# Server settings a client sends that a remote request must not apply.
_SERVER_SETTING_ENV_VARS = {
    'KUBECONFIG': '/tmp/uploaded-kubeconfig.yaml',
    'AWS_PROFILE': 'other',
    'SKYPILOT_CONFIG': '/tmp/uploaded-config.yaml',
    'SKYPILOT_GLOBAL_CONFIG': '/tmp/uploaded-config.yaml',
    'SKYPILOT_PROJECT_CONFIG': '/tmp/uploaded-config.yaml',
    'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS': 'true',
    'SKYPILOT_ALL_KUBERNETES_CONTEXTS_INCLUDES_IN_CLUSTER': 'true',
    'SKYPILOT_POD_MEMORY_GB_LIMIT': '1',
    'SKYPILOT_FUTURE_SETTING': '1',
    constants.OVERRIDE_CONSOLIDATION_MODE: 'true',
    'LD_PRELOAD': '/tmp/x.so',
}
# What a remote client may set: identity and this request's logging.
_REMOTE_CLIENT_ENV_VARS = {
    constants.USER_ID_ENV_VAR: 'client-user-id',
    constants.USER_ENV_VAR: 'client-user',
    constants.CLIENT_USER_HASH_ENV_VAR: 'client-hash',
    'SKYPILOT_CLIENT_TYPE': 'cli',
    usage_constants.USAGE_RUN_ID_ENV_VAR: 'run-1',
    'SKYPILOT_IS_FROM_DASHBOARD': 'true',
    'SKYPILOT_DISABLE_USAGE_COLLECTION': '1',
    'SKYPILOT_MINIMIZE_LOGGING': '0',
    'SKYPILOT_SUPPRESS_SENSITIVE_LOG': '1',
    'SKYPILOT_DEBUG': '1',
}


def test_remote_filter_classifies_every_sender_var(monkeypatch):
    """Non-circular: drive the real client sender (request_body_env_vars) under
    a remote-server setting, then the real server filter. Every var the sender
    emits is either kept (identity/logging) or dropped (infra/config), the
    server keeps nothing outside the allowlist, and a dangerous var that the
    sender does emit (SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS) is dropped. A new
    sender var that leaked past the filter without being allowlisted fails the
    last assertion."""
    monkeypatch.setattr('sky.server.common.is_api_server_local', lambda: False)
    monkeypatch.setattr('sky.server.common.basic_auth_enabled', True)
    monkeypatch.setattr('sky.server.common.client_user_hash', 'client-hash')
    # A realistic remote client environment: allowlisted identity/logging vars
    # plus a widening var the client can set and the server must ignore.
    monkeypatch.setenv('SKYPILOT_DEBUG', '1')
    monkeypatch.setenv('SKYPILOT_MINIMIZE_LOGGING', '0')
    monkeypatch.setenv('SKYPILOT_SUPPRESS_SENSITIVE_LOG', '1')
    monkeypatch.setenv('SKYPILOT_DISABLE_USAGE_COLLECTION', '1')
    monkeypatch.setenv('SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS', 'true')

    emitted = payloads.request_body_env_vars()
    # The sender does forward the widening var (it is the server's job to drop
    # it), so the filter is actually exercised on a dangerous input.
    assert 'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS' in emitted

    kept = executor._sanitize_request_env_vars(emitted, from_loopback=False)

    # Identity survives so the remote user is still recognized.
    assert kept.get(constants.USER_ID_ENV_VAR)
    assert kept.get(constants.USER_ENV_VAR)
    # The widening var is dropped.
    assert 'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS' not in kept
    # The server keeps nothing outside the allowlist, whatever the sender emits.
    for key in kept:
        assert key in executor._REMOTE_REQUEST_ENV_VARS, key


@pytest.mark.parametrize('enforce_containment', [True, False])
def test_remote_request_applies_only_allowlisted_env(
        stub_override_request_env_deps, monkeypatch, enforce_containment):
    """Through the real entry point: a remote request (no loopback stamp)
    applies only the allowlist, whatever the containment setting."""
    for key in _SERVER_SETTING_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr('sky.server.common.should_enforce_mount_containment',
                        lambda: enforce_containment)
    body = payloads.RequestBody(env_vars={
        **_SERVER_SETTING_ENV_VARS,
        **_REMOTE_CLIENT_ENV_VARS
    })
    # A fresh body defaults to remote (fail closed): an unstamped future path
    # must not be treated as loopback.
    assert body.from_loopback is False

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        for key in _SERVER_SETTING_ENV_VARS:
            assert key not in os.environ, key
        for key, value in _REMOTE_CLIENT_ENV_VARS.items():
            assert os.environ[key] == value, key


@pytest.mark.parametrize('enforce_containment', [True, False])
def test_loopback_request_keeps_skypilot_env(stub_override_request_env_deps,
                                             monkeypatch, enforce_containment):
    """A loopback request (local server, or a controller with the job's
    config snapshot in SKYPILOT_CONFIG) keeps SKYPILOT_ vars; credential vars
    only when containment is off; other process env never."""
    for key in _SERVER_SETTING_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr('sky.server.common.should_enforce_mount_containment',
                        lambda: enforce_containment)
    body = payloads.RequestBody(env_vars={
        **_SERVER_SETTING_ENV_VARS,
        **_REMOTE_CLIENT_ENV_VARS
    })
    body.from_loopback = True

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        assert os.environ['SKYPILOT_CONFIG'] == '/tmp/uploaded-config.yaml'
        assert os.environ['SKYPILOT_FUTURE_SETTING'] == '1'
        assert ('KUBECONFIG' in os.environ) is (not enforce_containment)
        assert ('AWS_PROFILE' in os.environ) is (not enforce_containment)
        assert 'LD_PRELOAD' not in os.environ
        assert constants.OVERRIDE_CONSOLIDATION_MODE not in os.environ


def test_stamp_overwrites_client_from_loopback():
    """A client cannot claim loopback: the stamp comes from the dispatch
    context, and outside a loopback request it is False."""
    body = payloads.RequestBody(env_vars={
        constants.USER_ID_ENV_VAR: 'abcd1234',
        constants.USER_ENV_VAR: 'client-user',
    },
                                from_loopback=True)
    executor.stamp_request_body(body, auth_user=None)
    assert body.from_loopback is False

    token = loopback._request_from_loopback.set(True)
    try:
        executor.stamp_request_body(body, auth_user=None)
    finally:
        loopback._request_from_loopback.reset(token)
    assert body.from_loopback is True


def _body_with_server_env(monkeypatch) -> payloads.RequestBody:
    """A body built on the server: env_vars captured from os.environ."""
    monkeypatch.setenv('SKYPILOT_UT_ENV_CANARY', 'server-canary')
    monkeypatch.setenv(constants.ENV_VAR_DB_POOL_CONNECTION_URI,
                       'postgresql://pool-secret')
    body = payloads.RequestBody()
    assert body.env_vars['SKYPILOT_UT_ENV_CANARY'] == 'server-canary'
    body.env_vars.update(_REMOTE_CLIENT_ENV_VARS)
    body.env_vars['SKYPILOT_SERVICE_ACCOUNT_TOKEN'] = 'client-token'
    return body


def test_stamp_keeps_only_remote_env_for_remote_request(monkeypatch):
    body = _body_with_server_env(monkeypatch)
    executor.stamp_request_body(body,
                                auth_user=models.User(id='abcd1234',
                                                      name='alice'))
    assert body.from_loopback is False
    assert set(body.env_vars) <= executor._REMOTE_REQUEST_ENV_VARS
    assert body.env_vars[constants.USER_ID_ENV_VAR] == 'abcd1234'
    assert body.env_vars[constants.USER_ENV_VAR] == 'alice'
    assert body.env_vars['SKYPILOT_CLIENT_TYPE'] == 'cli'
    for value in ('server-canary', 'postgresql://pool-secret', 'client-token'):
        assert value not in body.model_dump_json()


@pytest.mark.parametrize('enforce_containment', [True, False])
def test_stamp_keeps_loopback_env(monkeypatch, enforce_containment):
    monkeypatch.setattr('sky.server.common.should_enforce_mount_containment',
                        lambda: enforce_containment)
    monkeypatch.setenv('KUBECONFIG', '/tmp/local-kubeconfig')
    body = _body_with_server_env(monkeypatch)
    token = loopback._request_from_loopback.set(True)
    try:
        executor.stamp_request_body(body, auth_user=None)
    finally:
        loopback._request_from_loopback.reset(token)
    assert body.from_loopback is True
    assert body.env_vars['SKYPILOT_UT_ENV_CANARY'] == 'server-canary'
    assert body.env_vars['SKYPILOT_SERVICE_ACCOUNT_TOKEN'] == 'client-token'
    assert constants.ENV_VAR_DB_POOL_CONNECTION_URI not in body.env_vars
    assert ('KUBECONFIG' in body.env_vars) is (not enforce_containment)


def test_to_kwargs_drops_from_loopback():
    body = payloads.RequestBody(env_vars={}, from_loopback=True)
    assert 'from_loopback' not in body.to_kwargs()


def test_old_pickle_body_is_treated_as_loopback(stub_override_request_env_deps,
                                                monkeypatch):
    """A body persisted before `from_loopback` existed has no such attribute,
    so it keeps its pre-upgrade behavior: SKYPILOT_CONFIG survives, and an
    in-flight controller launch resumed across an upgrade does not lose its
    config snapshot. (A fresh body defaults to False/remote; only a genuinely
    old pickle is attribute-less.)"""
    monkeypatch.delenv('SKYPILOT_CONFIG', raising=False)
    monkeypatch.setattr('sky.server.common.should_enforce_mount_containment',
                        lambda: True)
    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
            'SKYPILOT_CONFIG': '/snapshot/config.yaml',
        })
    # Simulate an old pickle: the field is absent from __dict__, so a round
    # trip restores a body without it and getattr falls back to None.
    del body.__dict__['from_loopback']
    body = pickle.loads(pickle.dumps(body))
    assert getattr(body, 'from_loopback', None) is None

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        assert os.environ['SKYPILOT_CONFIG'] == '/snapshot/config.yaml'


@pytest.mark.parametrize('from_loopback', [True, False])
def test_config_override_infra_keys_gated_through_entry_point(
        stub_override_request_env_deps, isolated_config_env, monkeypatch,
        tmp_path, from_loopback):
    """Through the real entry point: a remote request cannot widen the three
    infra keys the server allows, while a non-infra override still applies; a
    loopback request layers both.

    This drives the override_skypilot_config wiring in
    override_request_env_and_config (the body's stamped from_loopback bit),
    not override_skypilot_config directly. Reverting that wiring to the default
    (from_loopback=True) must fail this test for the remote arm.
    """
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            kubernetes:
              allowed_contexts: [server-ctx]
            ssh:
              allowed_node_pools: [server-pool]
            slurm:
              allowed_clusters: [server-cluster]
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    body = payloads.RequestBody(env_vars={
        constants.USER_ID_ENV_VAR: 'client-user-id',
        constants.USER_ENV_VAR: 'client-user',
    },
                                override_skypilot_config={
                                    'kubernetes': {
                                        'allowed_contexts': 'all',
                                        'provision_timeout': 123,
                                    },
                                    'ssh': {
                                        'allowed_node_pools': ['other-pool']
                                    },
                                    'slurm': {
                                        'allowed_clusters': 'all'
                                    },
                                })
    body.from_loopback = from_loopback

    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        got = (
            skypilot_config.get_nested(('kubernetes', 'allowed_contexts'),
                                       None),
            skypilot_config.get_nested(('ssh', 'allowed_node_pools'), None),
            skypilot_config.get_nested(('slurm', 'allowed_clusters'), None),
        )
        # A non-infra key always layers, loopback or not.
        assert skypilot_config.get_nested(('kubernetes', 'provision_timeout'),
                                          None) == 123
    if from_loopback:
        assert got == ('all', ['other-pool'], 'all')
    else:
        assert got == (['server-ctx'], ['server-pool'], ['server-cluster'])


class _InProcessBody(payloads.RequestBody):
    value: str


IN_PROCESS_CALLED = threading.Event()


def _in_process_entrypoint(value: str):
    IN_PROCESS_CALLED.set()
    return {'value': value, 'user': os.environ.get(constants.USER_ID_ENV_VAR)}


def _in_process_body() -> _InProcessBody:
    loopback.set_request_from_loopback(True)
    return _InProcessBody(value='v',
                          env_vars={
                              constants.USER_ID_ENV_VAR: 'user-1',
                              constants.USER_ENV_VAR: 'user-1',
                          })


async def _prepare_in_process(request_id: str, func=_in_process_entrypoint):
    return await executor.prepare_request_async(
        request_id=request_id,
        request_name='test.in_process',
        request_body=_in_process_body(),
        func=func,
        schedule_type=requests_lib.ScheduleType.SHORT)


@pytest.fixture()
def in_process_env(isolated_database, mock_global_user_state,
                   mock_skypilot_config, hijacked_sys_attrs, monkeypatch):
    """Records queue puts; tests install their own execution policy."""
    _reset_thread_executors()
    monkeypatch.setattr(executor, '_execution_policy', None)
    IN_PROCESS_CALLED.clear()
    queue = mock.Mock()
    queue.put_async = mock.AsyncMock()
    monkeypatch.setattr(executor, '_get_queue', lambda schedule_type: queue)
    yield queue
    _reset_thread_executors()


async def _wait_in_process_tasks():
    await asyncio.wait_for(asyncio.gather(*list(executor._in_process_tasks)),
                           timeout=10)
    # A request thread can outlive its task (e.g. a cancelled request); it must
    # finish before teardown restores os.environ, or its env restore leaks.
    pool = executor._REQUEST_THREAD_EXECUTOR
    deadline = time.monotonic() + 10
    while (pool is not None and pool.running.get() > 0 and
           time.monotonic() < deadline):
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_in_process_request_runs_in_process(in_process_env, monkeypatch):
    """An in-process request finishes without polling."""
    # Completion must not wait for the cancellation check.
    monkeypatch.setattr(executor, '_COROUTINE_CANCEL_CHECK_INTERVAL_SECONDS',
                        60)
    request = await _prepare_in_process('in-process-ok')

    await executor.schedule_prepared_request(request, in_process=True)
    await _wait_in_process_tasks()

    in_process_env.put_async.assert_not_called()
    done = requests_lib.get_request('in-process-ok')
    assert done is not None
    assert done.status == requests_lib.RequestStatus.SUCCEEDED
    assert done.get_return_value() == {'value': 'v', 'user': 'user-1'}


@pytest.mark.asyncio
@pytest.mark.parametrize('in_process,retryable,with_precondition', [
    (False, False, False),
    (True, True, False),
    (True, False, True),
])
async def test_ineligible_request_is_queued(in_process_env, in_process,
                                            retryable, with_precondition):
    """Not in-process, retryable or preconditioned requests use the queue."""
    request = await _prepare_in_process(
        f'queued-{in_process}-{retryable}-{with_precondition}')
    precondition = _AlwaysMetPrecondition(
        request.request_id) if with_precondition else None
    await executor.schedule_prepared_request(request,
                                             precondition=precondition,
                                             retryable=retryable,
                                             in_process=in_process)
    await asyncio.gather(*list(preconditions.background_tasks))

    in_process_env.put_async.assert_awaited_once()
    assert not executor._in_process_tasks
    assert not IN_PROCESS_CALLED.is_set()


@pytest.mark.asyncio
async def test_in_process_request_queued_when_executor_full(
        in_process_env, monkeypatch):
    """A full request thread executor sends the request to the queue."""
    monkeypatch.setattr(
        executor, 'get_request_thread_executor',
        lambda: threads.OnDemandThreadExecutor(name='full', max_workers=0))
    request = await _prepare_in_process('in-process-full')

    await executor.schedule_prepared_request(request, in_process=True)

    in_process_env.put_async.assert_awaited_once()
    assert not IN_PROCESS_CALLED.is_set()


@pytest.mark.asyncio
async def test_in_process_request_queued_when_submit_rejected(
        in_process_env, monkeypatch):
    """A thread executor that fills up before submit sends it to the queue."""

    class _FullExecutor(concurrent.futures.Executor):

        def check_available(self, borrow=False):
            del borrow
            return 0

        def submit(self, fn, /, *args, **kwargs):
            raise exceptions.ConcurrentWorkerExhaustedError('full')

    monkeypatch.setattr(executor, 'get_request_thread_executor',
                        lambda: _FullExecutor())
    request = await _prepare_in_process('in-process-rejected')

    await executor.schedule_prepared_request(request, in_process=True)
    await _wait_in_process_tasks()

    in_process_env.put_async.assert_awaited_once()
    assert not IN_PROCESS_CALLED.is_set()
    pending = requests_lib.get_request('in-process-rejected')
    assert pending is not None
    assert pending.status == requests_lib.RequestStatus.PENDING


@pytest.mark.asyncio
async def test_in_process_request_cancelled_before_start_stays_cancelled(
        in_process_env):
    """A request cancelled before it starts never runs its entrypoint."""
    request = await _prepare_in_process('in-process-cancelled')
    assert await requests_lib.kill_request_async('in-process-cancelled')

    await executor.schedule_prepared_request(request, in_process=True)
    await _wait_in_process_tasks()

    assert not IN_PROCESS_CALLED.is_set()
    cancelled = requests_lib.get_request('in-process-cancelled')
    assert cancelled is not None
    assert cancelled.status == requests_lib.RequestStatus.CANCELLED
    assert cancelled.get_return_value() is None


ENTRYPOINT_STARTED = threading.Event()
RELEASE_ENTRYPOINT = threading.Event()


def _gated_in_process_entrypoint(value: str):
    ENTRYPOINT_STARTED.set()
    RELEASE_ENTRYPOINT.wait(5)
    return value


async def _start_gated_request(request_id: str):
    ENTRYPOINT_STARTED.clear()
    RELEASE_ENTRYPOINT.clear()
    request = await _prepare_in_process(request_id,
                                        func=_gated_in_process_entrypoint)
    await executor.schedule_prepared_request(request, in_process=True)
    assert await asyncio.get_running_loop().run_in_executor(
        None, ENTRYPOINT_STARTED.wait, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'check_interval,release_before_check',
    [
        # The cancellation poll sees CANCELLED while the request runs.
        (0.05, False),
        # The result is ready before any cancellation poll.
        (60, True),
    ])
async def test_in_process_request_cancelled_while_running_stays_cancelled(
        in_process_env, monkeypatch, check_interval, release_before_check):
    """Cancelling a running in-process request keeps it CANCELLED."""
    monkeypatch.setattr(executor, '_COROUTINE_CANCEL_CHECK_INTERVAL_SECONDS',
                        check_interval)
    await _start_gated_request('in-process-running')
    assert await requests_lib.kill_request_async('in-process-running')
    if release_before_check:
        RELEASE_ENTRYPOINT.set()
    else:
        await asyncio.wait_for(
            asyncio.gather(*list(executor._in_process_tasks)), timeout=10)
        RELEASE_ENTRYPOINT.set()
    await _wait_in_process_tasks()

    cancelled = requests_lib.get_request('in-process-running')
    assert cancelled is not None
    assert cancelled.status == requests_lib.RequestStatus.CANCELLED
    assert cancelled.get_return_value() is None


@pytest.mark.asyncio
async def test_in_process_request_queued_above_cap(in_process_env, monkeypatch):
    """Requests beyond the per-process in-process cap use the queue."""
    monkeypatch.setattr(executor, '_MAX_IN_PROCESS_REQUESTS', 1)
    await _start_gated_request('in-process-holding')
    second = await _prepare_in_process('in-process-over-cap')

    await executor.schedule_prepared_request(second, in_process=True)

    in_process_env.put_async.assert_awaited_once()
    assert len(executor._in_process_tasks) == 1
    RELEASE_ENTRYPOINT.set()
    await _wait_in_process_tasks()
    held = requests_lib.get_request('in-process-holding')
    assert held is not None
    assert held.status == requests_lib.RequestStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_in_process_request_fails_when_claim_raises(
        in_process_env, monkeypatch):
    """A storage error while claiming the request marks it FAILED."""

    async def _raise(*args, **kwargs):
        del args, kwargs
        raise RuntimeError('db down')

    monkeypatch.setattr(requests_lib, 'transition_request_status_async', _raise)
    request = await _prepare_in_process('in-process-claim-error')

    await executor.schedule_prepared_request(request, in_process=True)
    await _wait_in_process_tasks()

    in_process_env.put_async.assert_not_called()
    assert not IN_PROCESS_CALLED.is_set()
    failed = requests_lib.get_request('in-process-claim-error')
    assert failed is not None
    assert failed.status == requests_lib.RequestStatus.FAILED


@pytest.mark.asyncio
async def test_in_process_request_cancelled_during_claim(
        in_process_env, monkeypatch):
    """Cancelling the task mid-claim ends CANCELLED once the claim commits."""
    real_transition = requests_lib.transition_request_status_async
    claim_started = asyncio.Event()
    release_claim = asyncio.Event()

    async def _slow_transition(*args, **kwargs):
        claim_started.set()
        await release_claim.wait()
        return await real_transition(*args, **kwargs)

    monkeypatch.setattr(requests_lib, 'transition_request_status_async',
                        _slow_transition)
    request = await _prepare_in_process('in-process-claim-cancel')
    await executor.schedule_prepared_request(request, in_process=True)
    await asyncio.wait_for(claim_started.wait(), timeout=5)
    (task,) = executor._in_process_tasks
    task.cancel()
    await asyncio.sleep(0)
    release_claim.set()
    await _wait_in_process_tasks()

    assert not IN_PROCESS_CALLED.is_set()
    cancelled = requests_lib.get_request('in-process-claim-cancel')
    assert cancelled is not None
    assert cancelled.status == requests_lib.RequestStatus.CANCELLED


def _request_to_schedule(
        request_id: str,
        func=_in_process_entrypoint) -> executor.RequestToSchedule:
    body = _in_process_body()
    user_id = executor.stamp_request_body(body, auth_user=None)
    return executor.RequestToSchedule(
        request_id=request_id,
        request_name='sky.test.in_process',
        request_body=body,
        user_id=user_id,
        func=func,
        schedule_type=requests_lib.ScheduleType.SHORT,
        request_cluster_name=None,
        ignore_return_value=False)


async def _schedule_with_policy(request_id: str, policy, **kwargs) -> None:
    executor.set_execution_policy(policy)
    await executor.schedule_request_async(
        request_id=request_id,
        request_name='test.in_process',
        request_body=_in_process_body(),
        func=_in_process_entrypoint,
        schedule_type=requests_lib.ScheduleType.SHORT,
        **kwargs)


@pytest.mark.asyncio
async def test_policy_handled_request_writes_no_row(in_process_env):
    """A request the policy handles is neither recorded nor queued."""
    results = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    async def policy(request):
        assert request.request_name == 'sky.test.in_process'
        assert request.user_id == 'user-1'
        assert request.request_body.authenticated is False
        results.append(await executor.run_request_inline(request, pool))
        return executor.ExecutionMode.HANDLED

    await _schedule_with_policy('handled', policy)
    pool.shutdown(wait=True)

    assert results == [{'value': 'v', 'user': 'user-1'}]
    assert requests_lib.get_request('handled') is None
    in_process_env.put_async.assert_not_called()


@pytest.mark.asyncio
async def test_policy_sees_sanitized_env(in_process_env, monkeypatch):
    """The policy may answer the request itself, so the env must already be
    reduced to what a remote caller may see."""
    monkeypatch.setenv('SKYPILOT_UT_ENV_CANARY', 'server-canary')
    seen = []

    async def policy(request):
        seen.append(dict(request.request_body.env_vars))
        return executor.ExecutionMode.HANDLED

    executor.set_execution_policy(policy)
    body = _InProcessBody(value='v')
    assert 'SKYPILOT_UT_ENV_CANARY' in body.env_vars
    token = loopback._request_from_loopback.set(False)
    try:
        await executor.schedule_request_async(
            request_id='policy-env',
            request_name='test.in_process',
            request_body=body,
            func=_in_process_entrypoint,
            schedule_type=requests_lib.ScheduleType.SHORT,
            auth_user=models.User(id='abcd1234', name='alice'))
    finally:
        loopback._request_from_loopback.reset(token)

    (env,) = seen
    assert set(env) <= executor._REMOTE_REQUEST_ENV_VARS
    assert env[constants.USER_ID_ENV_VAR] == 'abcd1234'
    assert 'server-canary' not in env.values()


@pytest.mark.asyncio
async def test_policy_in_process_request_runs_in_process(
        in_process_env, monkeypatch):
    """IN_PROCESS from the policy records the request and runs it here."""
    monkeypatch.setattr(executor, '_COROUTINE_CANCEL_CHECK_INTERVAL_SECONDS',
                        60)

    async def policy(request):
        del request
        return executor.ExecutionMode.IN_PROCESS

    await _schedule_with_policy('policy-in-process', policy)
    await _wait_in_process_tasks()

    in_process_env.put_async.assert_not_called()
    done = requests_lib.get_request('policy-in-process')
    assert done is not None
    assert done.status == requests_lib.RequestStatus.SUCCEEDED
    assert done.get_return_value() == {'value': 'v', 'user': 'user-1'}


def _replacement_entrypoint(value: str):
    return f'replaced-{value}'


@pytest.mark.asyncio
async def test_policy_replaced_entrypoint_is_recorded(in_process_env,
                                                      monkeypatch):
    """The entrypoint the policy sets is what the queued request runs."""

    async def policy(request):
        request.func = functools.partial(_replacement_entrypoint)
        return executor.ExecutionMode.QUEUE

    await _schedule_with_policy('policy-replaced', policy)

    in_process_env.put_async.assert_awaited_once()
    queued = requests_lib.get_request('policy-replaced')
    assert queued is not None
    assert queued.status == requests_lib.RequestStatus.PENDING
    assert queued.entrypoint.func is _replacement_entrypoint
    # Request listings name a wrapper without __name__ by its type.
    assert queued.readable_encode().entrypoint == 'partial'
    monkeypatch.setattr(global_user_state, 'get_all_users', lambda: [])
    assert requests_lib.encode_requests([queued])[0].entrypoint == 'partial'


@pytest.mark.asyncio
@pytest.mark.parametrize('retryable,with_precondition', [(True, False),
                                                         (False, True)])
async def test_policy_skipped_for_retryable_or_preconditioned(
        in_process_env, retryable, with_precondition):
    """Retryable and preconditioned requests are queued without the policy."""
    policy = mock.AsyncMock(return_value=executor.ExecutionMode.HANDLED)
    request_id = f'policy-skipped-{retryable}'
    precondition = (_AlwaysMetPrecondition(request_id)
                    if with_precondition else None)

    await _schedule_with_policy(request_id,
                                policy,
                                retryable=retryable,
                                precondition=precondition)
    await asyncio.gather(*list(preconditions.background_tasks))

    policy.assert_not_called()
    in_process_env.put_async.assert_awaited_once()
    assert requests_lib.get_request(request_id) is not None


@pytest.mark.asyncio
async def test_policy_error_propagates_without_row(in_process_env):
    """An exception from the policy reaches the caller; nothing is written."""

    async def policy(request):
        del request
        raise RuntimeError('rejected')

    with pytest.raises(RuntimeError, match='rejected'):
        await _schedule_with_policy('policy-error', policy)

    assert requests_lib.get_request('policy-error') is None
    in_process_env.put_async.assert_not_called()


def _failing_entrypoint(value: str):
    raise ValueError(f'bad {value}')


@pytest.mark.asyncio
async def test_run_request_inline_raises_entrypoint_error(in_process_env):
    """The entrypoint's error reaches the caller, whose context is kept."""
    del in_process_env
    caller_ctx = context.get()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    with pytest.raises(ValueError, match='bad v'):
        await executor.run_request_inline(
            _request_to_schedule('inline-error', _failing_entrypoint), pool)
    pool.shutdown(wait=True)
    assert context.get() is caller_ctx


INLINE_CANCEL_OBSERVED = threading.Event()


def _cancellable_entrypoint(value: str):
    del value
    ENTRYPOINT_STARTED.set()
    ctx = context.get()
    assert ctx is not None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if ctx.is_canceled():
            INLINE_CANCEL_OBSERVED.set()
            return
        time.sleep(0.01)


@pytest.mark.asyncio
async def test_run_request_inline_cancel_cancels_context(in_process_env):
    """Cancelling the caller cancels the request context of the thread."""
    del in_process_env
    ENTRYPOINT_STARTED.clear()
    INLINE_CANCEL_OBSERVED.clear()
    caller_ctx = context.get()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    task = executor.run_request_inline(
        _request_to_schedule('inline-cancel', _cancellable_entrypoint), pool)
    assert await asyncio.get_running_loop().run_in_executor(
        None, ENTRYPOINT_STARTED.wait, 5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pool.shutdown(wait=True)

    assert INLINE_CANCEL_OBSERVED.is_set()
    assert context.get() is caller_ctx


@pytest.fixture()
def counted_user_upsert(stub_override_request_env_deps, monkeypatch):
    """Counts users-table upserts and role seeds of the override."""
    upserts = []

    def fake_add_or_update_user(user, return_user=False, **kwargs):
        upserts.append((user.id, kwargs.get('allow_rename', False)))
        return (True, user) if return_user else True

    monkeypatch.setattr('sky.global_user_state.add_or_update_user',
                        fake_add_or_update_user)
    monkeypatch.setattr(executor, '_seed_role_if_missing', mock.Mock())
    return upserts


def _run_override_as_user(authenticated: bool) -> None:
    body = payloads.RequestBody(env_vars={
        constants.USER_ID_ENV_VAR: 'user-1',
        constants.USER_ENV_VAR: 'alice',
    },
                                authenticated=authenticated)
    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.status'):
        pass


def test_authenticated_request_skips_user_upsert(counted_user_upsert):
    _run_override_as_user(authenticated=True)
    assert not counted_user_upsert
    executor._seed_role_if_missing.assert_not_called()


def test_unauthenticated_request_upserts_user(counted_user_upsert):
    _run_override_as_user(authenticated=False)
    # The client chose the id, so a new name for it is a rename, allowed.
    assert counted_user_upsert == [('user-1', True)]
    executor._seed_role_if_missing.assert_called_once_with('user-1',
                                                           actor='alice')


def test_seed_access_change_carries_current_request(monkeypatch):
    """A reused worker attributes its role seed to the current request.

    The seed runs after the request context is installed, so the fired
    access-change context carries the second request's id and name rather
    than the previous request's.
    """
    fake_user = models.User(id='client-user-id', name='client-user')
    monkeypatch.setattr('sky.global_user_state.add_or_update_user',
                        lambda user, return_user=False, **kwargs:
                        (True, fake_user) if return_user else True)
    monkeypatch.setattr(
        'sky.workspaces.core.reject_request_for_unauthorized_workspace',
        lambda *args, **kwargs: None)
    monkeypatch.setattr(sky_logging, 'reload_logger', lambda: None)
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(server_common.annotations, 'clear_request_level_cache',
                        lambda **kwargs: None)
    monkeypatch.setattr(server_common.usage_lib.messages, 'reset',
                        lambda *args: None)

    service = executor.permission.permission_service
    monkeypatch.setattr(service, 'role_seed_missing', lambda user_id: True)
    monkeypatch.setattr(service, 'claim_role_seed_attempt',
                        lambda user_id: True)

    def fake_seed(user_id):
        plugin_hooks.fire_access_changes([
            plugin_hooks.AccessChange(subject_id=user_id,
                                      kind='role',
                                      before=[],
                                      after=['user'])
        ])

    monkeypatch.setattr(executor.permission, 'seed_new_user_role', fake_seed)

    seen = []
    monkeypatch.setattr(plugin_hooks, '_ACCESS_CHANGE_HOOKS',
                        {'test': lambda changes, ctx: seen.append(ctx)})

    # No isolated context: the request context lives in process globals, as
    # it does in a reused process executor worker.
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})
    for request_id, request_name in [('req-1', 'sky.launch'),
                                     ('req-2', 'sky.exec')]:
        body = payloads.RequestBody(
            env_vars={
                constants.USER_ID_ENV_VAR: 'client-user-id',
                constants.USER_ENV_VAR: 'client-user',
            })
        with executor.override_request_env_and_config(
                body, request_id=request_id, request_name=request_name):
            pass

    assert [(ctx.request_id, ctx.request_name) for ctx in seen] == [
        ('req-1', 'sky.launch'),
        ('req-2', 'sky.exec'),
    ]


def test_authenticated_request_reads_user_for_resolver(counted_user_upsert,
                                                       monkeypatch):
    monkeypatch.setattr(executor, '_should_apply_workspace_resolver',
                        lambda *args: True)
    resolved_for = []

    def fake_resolve(user, action, pick_for_read):
        del action, pick_for_read
        resolved_for.append(user.preferred_workspace)
        return mock.Mock(workspace=constants.SKYPILOT_DEFAULT_WORKSPACE,
                         source='explicit')

    monkeypatch.setattr('sky.workspaces.core.resolve_workspace_for_user',
                        fake_resolve)
    monkeypatch.setattr(
        'sky.global_user_state.get_user',
        mock.Mock(return_value=models.User(
            id='user-1', name='alice', preferred_workspace='ws-2')))

    _run_override_as_user(authenticated=True)

    assert resolved_for == ['ws-2']
    assert not counted_user_upsert


def test_stamp_sets_authenticated_from_auth_user():
    """A client cannot claim to be authenticated."""
    body = payloads.RequestBody(env_vars={
        constants.USER_ID_ENV_VAR: 'abcd1234',
        constants.USER_ENV_VAR: 'client-user',
    },
                                authenticated=True)
    executor.stamp_request_body(body, auth_user=None)
    assert body.authenticated is False

    executor.stamp_request_body(body,
                                auth_user=models.User(id='abcd1234',
                                                      name='alice'))
    assert body.authenticated is True


def test_to_kwargs_drops_authenticated():
    body = payloads.RequestBody(env_vars={}, authenticated=True)
    assert 'authenticated' not in body.to_kwargs()


_CALLER_COUNTERS = (
    metrics_utils.SKY_APISERVER_CALLER_CALLS_TOTAL,
    metrics_utils.SKY_APISERVER_CALLER_EXECUTION_SECONDS_TOTAL,
    metrics_utils.SKY_APISERVER_CALLER_STORED_RESULT_BYTES_TOTAL)


@pytest.fixture()
def caller_usage_enabled(monkeypatch):
    monkeypatch.setattr(metrics_utils, 'METRICS_ENABLED', True)
    monkeypatch.setattr(caller_usage, '_caller_names',
                        caller_usage._Admitted(caller_usage.MAX_CALLER_NAMES))  # pylint: disable=protected-access
    for counter in _CALLER_COUNTERS:
        counter.clear()
    yield
    for counter in _CALLER_COUNTERS:
        counter.clear()


def _caller_sample(counter, **labels) -> float:
    return sum(sample.value
               for family in counter.collect()
               for sample in family.samples
               if sample.name.endswith('_total') and all(
                   sample.labels.get(k) == v for k, v in labels.items()))


@pytest.mark.asyncio
async def test_caller_usage_of_a_queued_request(mock_fd_operations,
                                                mock_global_user_state,
                                                mock_skypilot_config,
                                                caller_usage_enabled):
    body = payloads.RequestBody()
    body.env_vars[constants.USER_ENV_VAR] = 'alice'
    req = requests_lib.Request(request_id='caller-usage-queued',
                               name='test',
                               entrypoint=_success_entrypoint,
                               request_body=body,
                               status=requests_lib.RequestStatus.PENDING,
                               created_at=0.0,
                               user_id='test-user')
    await requests_lib.create_if_not_exists_async(req)

    executor._request_execution_wrapper('caller-usage-queued',
                                        ignore_return_value=False)

    labels = dict(caller='alice', caller_id='test-user', name='test')
    assert _caller_sample(metrics_utils.SKY_APISERVER_CALLER_CALLS_TOTAL,
                          kind='long',
                          **labels) == 1
    assert _caller_sample(
        metrics_utils.SKY_APISERVER_CALLER_STORED_RESULT_BYTES_TOTAL,
        **labels) == len('"success"')


@pytest.mark.asyncio
async def test_caller_usage_of_an_in_process_request(in_process_env,
                                                     caller_usage_enabled):
    request = await _prepare_in_process('caller-usage-in-process')
    await executor.schedule_prepared_request(request, in_process=True)
    await _wait_in_process_tasks()

    labels = dict(caller_id='user-1', name='sky.test.in_process')
    assert _caller_sample(metrics_utils.SKY_APISERVER_CALLER_CALLS_TOTAL,
                          kind='short',
                          **labels) == 1
    assert _caller_sample(
        metrics_utils.SKY_APISERVER_CALLER_STORED_RESULT_BYTES_TOTAL, **
        labels) > 0


@pytest.mark.asyncio
async def test_caller_usage_of_an_inline_request(in_process_env,
                                                 caller_usage_enabled):
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    async def policy(request):
        await executor.run_request_inline(request, pool)
        return executor.ExecutionMode.HANDLED

    await _schedule_with_policy('caller-usage-inline', policy)
    pool.shutdown(wait=True)

    assert _caller_sample(metrics_utils.SKY_APISERVER_CALLER_CALLS_TOTAL,
                          caller_id='user-1',
                          name='sky.test.in_process',
                          kind='sync') == 1
    assert _caller_sample(
        metrics_utils.SKY_APISERVER_CALLER_STORED_RESULT_BYTES_TOTAL) == 0


@pytest.mark.parametrize(
    'flag,db_uri,pool_hostport,expected',
    [
        (None, None, None, False),
        ('0', None, None, False),
        # SQLite: no database connections to run out of.
        ('1', None, None, True),
        ('true', None, None, True),
        # Postgres without a pooler: workers start on demand.
        ('1', 'postgresql://u:p@db:5432/sky', None, False),
        # Postgres behind a pooler.
        ('1', 'postgresql://u:p@db:5432/sky', '127.0.0.1:6432', True),
        ('1', 'postgresql://u:p@db:5432/sky', 'uri', True),
        ('0', 'postgresql://u:p@db:5432/sky', '127.0.0.1:6432', False),
    ])
def test_eager_workers_enabled(monkeypatch, flag, db_uri, pool_hostport,
                               expected):
    """Warm start needs the flag, and on Postgres also a connection pooler."""
    env = {
        'SKYPILOT_EAGER_EXECUTOR_WORKERS': flag,
        constants.ENV_VAR_DB_CONNECTION_URI: db_uri,
        # 'uri' sets the pooler connection URI instead of the host:port.
        constants.ENV_VAR_DB_POOL_HOSTPORT:
            (None if pool_hostport == 'uri' else pool_hostport),
        constants.ENV_VAR_DB_POOL_CONNECTION_URI:
            ('postgresql://u:p@pooler:6432/sky'
             if pool_hostport == 'uri' else None),
    }
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    executor.eager_workers_enabled.cache_clear()
    try:
        assert executor.eager_workers_enabled() is expected
    finally:
        executor.eager_workers_enabled.cache_clear()


@pytest.mark.parametrize('enabled', [False, True])
def test_request_worker_passes_eager_workers_flag(monkeypatch, enabled):
    """RequestWorker passes eager_workers_enabled() to its pool."""
    monkeypatch.setattr(executor, 'eager_workers_enabled', lambda: enabled)
    captured = {}

    class FakeExecutor:

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def shutdown(self):
            pass

    monkeypatch.setattr(executor.process, 'BurstableExecutor', FakeExecutor)
    monkeypatch.setattr(executor, '_get_queue',
                        lambda schedule_type: mock.Mock())
    worker = executor.RequestWorker(
        schedule_type=requests_lib.ScheduleType.SHORT,
        config=server_config.WorkerConfig(garanteed_parallelism=2,
                                          burstable_parallelism=0,
                                          num_db_connections_per_worker=0))
    worker._cancel_event.set()
    # Run off the main thread so run() leaves signal handlers and the
    # process title alone.
    thread = threading.Thread(target=worker.run)
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert captured['warm_start'] is enabled
    assert captured['name'] == requests_lib.ScheduleType.SHORT.value
    assert captured['sigterm_handler'] is executor._gated_sigterm_handler


@pytest.mark.parametrize('sizing,warns', [(None, True), ('1', False)])
def test_eager_workers_warns_without_memory_aware_sizing(
        monkeypatch, sizing, warns):
    """Warm start stays on, but warns when memory-aware sizing is off, and
    only then."""
    monkeypatch.setenv('SKYPILOT_EAGER_EXECUTOR_WORKERS', '1')
    if sizing is None:
        monkeypatch.delenv('SKYPILOT_MEMORY_AWARE_WORKER_SIZING', raising=False)
    else:
        monkeypatch.setenv('SKYPILOT_MEMORY_AWARE_WORKER_SIZING', sizing)
    monkeypatch.delenv(constants.ENV_VAR_DB_CONNECTION_URI, raising=False)
    warnings = []
    monkeypatch.setattr(executor.logger, 'warning', warnings.append)
    executor.eager_workers_enabled.cache_clear()
    try:
        assert executor.eager_workers_enabled() is True
        assert any('SKYPILOT_MEMORY_AWARE_WORKER_SIZING' in w
                   for w in warnings) is warns
    finally:
        executor.eager_workers_enabled.cache_clear()


def _client_body(active_workspace=None):
    overrides = ({} if active_workspace is None else {
        'active_workspace': active_workspace
    })
    return payloads.RequestBody(env_vars={
        constants.USER_ID_ENV_VAR: 'abcd1234',
        constants.USER_ENV_VAR: 'alice',
    },
                                override_skypilot_config=overrides)


@pytest.fixture
def server_workspaces(monkeypatch):
    """The server defines a workspace the caller is not in, and team-b."""
    real_get_nested = skypilot_config.get_nested

    def get_nested(keys, default_value, override_configs=None):
        if keys == ('workspaces',):
            return {'someone-elses': {'private': True}, 'team-b': {}}
        return real_get_nested(keys, default_value, override_configs)

    monkeypatch.setattr(skypilot_config, 'get_nested', get_nested)


def test_stamp_writes_active_workspace_for_workspace_independent_requests(
        monkeypatch):
    """For a workspace-independent request the server writes the request's
    `active_workspace` last: the scheduling code's choice, or the default.
    Other requests keep the client's value."""
    alice = models.User(id='abcd1234', name='alice')
    access = {'value': workspace_constants.WORKSPACE_ACTION_WRITE}
    monkeypatch.setattr(executor.workspace_access,
                        'for_current_request',
                        lambda skip_workspace_check=False: access['value'])

    body = _client_body('someone-elses')
    executor.stamp_request_body(body,
                                auth_user=alice,
                                active_workspace='team-b')
    assert body.override_skypilot_config['active_workspace'] == 'someone-elses'

    access['value'] = workspace_constants.WORKSPACE_ACTION_NONE
    body = _client_body('someone-elses')
    executor.stamp_request_body(body,
                                auth_user=alice,
                                active_workspace='team-b')
    assert body.override_skypilot_config['active_workspace'] == 'team-b'

    body = _client_body('someone-elses')
    executor.stamp_request_body(body, auth_user=alice)
    assert (body.override_skypilot_config['active_workspace'] ==
            constants.SKYPILOT_DEFAULT_WORKSPACE)


@pytest.mark.parametrize('chosen, expected', [
    ('team-b', 'team-b'),
    ('deleted-workspace', constants.SKYPILOT_DEFAULT_WORKSPACE),
    (None, constants.SKYPILOT_DEFAULT_WORKSPACE),
])
def test_workspace_independent_request_skips_the_workspace_step(
        stub_override_request_env_deps, server_workspaces, monkeypatch, chosen,
        expected):
    """Stamped workspace-independent, the request is not checked against the
    caller's workspaces and runs in the workspace the server wrote, or the
    default if that one no longer exists; never the one the client named."""
    checks = []
    monkeypatch.setattr(
        'sky.workspaces.core.reject_request_for_unauthorized_workspace',
        lambda *args, **kwargs: checks.append('check'))
    monkeypatch.setattr('sky.workspaces.core.resolve_workspace_for_user',
                        lambda *args, **kwargs: checks.append('resolve'))
    monkeypatch.setattr(executor.workspace_access,
                        'for_current_request',
                        lambda skip_workspace_check=False: workspace_constants.
                        WORKSPACE_ACTION_NONE)
    body = _client_body('someone-elses')
    executor.stamp_request_body(body,
                                auth_user=models.User(id='abcd1234',
                                                      name='alice'),
                                active_workspace=chosen)
    with executor.override_request_env_and_config(
            body,
            request_id='not-a-daemon-uuid',
            request_name='plugins.node_cordon'):
        active = skypilot_config.get_active_workspace()
    assert checks == []
    assert active == expected


def test_other_requests_still_get_the_workspace_check(
        stub_override_request_env_deps, monkeypatch):
    checks = []
    monkeypatch.setattr(
        'sky.workspaces.core.reject_request_for_unauthorized_workspace',
        lambda *args, **kwargs: checks.append(args[1]))
    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        })
    body.workspace_access = workspace_constants.WORKSPACE_ACTION_WRITE
    with executor.override_request_env_and_config(
            body, request_id='not-a-daemon-uuid', request_name='sky.launch'):
        pass
    assert checks == [workspace_constants.WORKSPACE_ACTION_WRITE]


def test_other_requests_naming_a_deleted_workspace_still_fail(
        stub_override_request_env_deps):
    body = payloads.RequestBody(
        env_vars={
            constants.USER_ID_ENV_VAR: 'client-user-id',
            constants.USER_ENV_VAR: 'client-user',
        },
        override_skypilot_config={'active_workspace': 'deleted-workspace'})
    body.workspace_access = workspace_constants.WORKSPACE_ACTION_WRITE
    with pytest.raises(ValueError, match='does not exist'):
        with executor.override_request_env_and_config(
                body, request_id='not-a-daemon-uuid',
                request_name='sky.launch'):
            pass


def test_stamp_never_lets_an_unauthenticated_caller_skip(monkeypatch):
    """A client-asserted user id (no authenticated user) never skips the
    workspace check, even if a skip was computed, and its workspace stays."""
    seen = []

    def classify(skip_workspace_check=False):
        seen.append(skip_workspace_check)
        return workspace_constants.WORKSPACE_ACTION_WRITE

    monkeypatch.setattr(executor.workspace_access, 'for_current_request',
                        classify)
    body = _client_body('someone-elses')
    body.env_vars[constants.USER_ID_ENV_VAR] = 'abcd1234'
    executor.stamp_request_body(body,
                                auth_user=None,
                                active_workspace='team-b',
                                skip_workspace_check=True)
    assert seen == [False]
    assert body.workspace_access == workspace_constants.WORKSPACE_ACTION_WRITE
    assert body.override_skypilot_config['active_workspace'] == 'someone-elses'


@pytest.fixture
def plugin_endpoint():
    """Records a plugin endpoint for one test and restores the previous value
    afterwards, so later tests on the same worker never see it."""
    token = executor.workspace_access._request_endpoint.set(  # pylint: disable=protected-access
        ('/plugins/api/x/op', 'POST'))
    yield
    executor.workspace_access._request_endpoint.reset(token)  # pylint: disable=protected-access


class TestMaySkipWorkspaceCheck:
    """Only for delegated endpoints: reuses the RBAC check's decision, or
    decides on the auth executor under the auth deadline. Only a definite
    answer is used; a delegated request that gets none fails."""

    _ALICE = models.User(id='abcd1234', name='alice')

    @pytest.fixture
    def service(self, monkeypatch, plugin_endpoint):
        del plugin_endpoint
        service = mock.Mock()
        service.is_workspace_independent_endpoint.return_value = True
        service.may_skip_workspace_check.return_value = True
        monkeypatch.setattr(executor.permission, 'permission_service', service)
        return service

    @pytest.fixture(autouse=True)
    def no_recorded_decision(self):
        """Each test starts without an RBAC decision, and leaves none."""
        var = executor.workspace_access._skip_decision  # pylint: disable=protected-access
        token = var.set(None)
        yield
        var.reset(token)

    def _decide(self, auth_user):
        return asyncio.run(executor._may_skip_workspace_check(auth_user))  # pylint: disable=protected-access

    def test_holder_skips_and_the_check_runs_off_the_event_loop(self, service):
        threads = []

        def may_skip(user_id, path, method):
            threads.append(threading.current_thread())
            return (user_id, path, method) == ('abcd1234', '/plugins/api/x/op',
                                               'POST')

        service.may_skip_workspace_check.side_effect = may_skip
        assert self._decide(self._ALICE) is True
        assert threads and threads[0] is not threading.main_thread()

    def test_unauthenticated_never_asks(self, service):
        assert self._decide(None) is False
        service.may_skip_workspace_check.assert_not_called()

    def test_other_endpoints_never_ask(self, service):
        service.is_workspace_independent_endpoint.return_value = False
        assert self._decide(self._ALICE) is False
        service.may_skip_workspace_check.assert_not_called()

    def test_other_endpoints_ignore_an_undecided_record(self, service):
        service.is_workspace_independent_endpoint.return_value = False
        executor.workspace_access.record_skip_decision('abcd1234',
                                                       '/plugins/api/x/op',
                                                       'POST', None)
        assert self._decide(self._ALICE) is False
        service.may_skip_workspace_check.assert_not_called()

    def test_outside_an_endpoint_never_asks(self, service):
        executor.workspace_access._request_endpoint.set(None)  # pylint: disable=protected-access
        assert self._decide(self._ALICE) is False
        service.may_skip_workspace_check.assert_not_called()

    @pytest.mark.parametrize('answer', [False, 'yes'])
    def test_a_definite_no_keeps_the_check(self, service, answer):
        service.may_skip_workspace_check.return_value = answer
        assert self._decide(self._ALICE) is False

    def test_an_error_keeps_the_check(self, service):
        service.may_skip_workspace_check.side_effect = RuntimeError('down')
        assert self._decide(self._ALICE) is False

    def test_a_late_answer_keeps_the_check(self, service, monkeypatch):
        monkeypatch.setattr(executor.db_utils, 'get_auth_db_timeout_seconds',
                            lambda: 0.01)
        release = threading.Event()
        returned = threading.Event()

        def may_skip(*args):
            del args
            release.wait()
            returned.set()
            return True

        service.may_skip_workspace_check.side_effect = may_skip
        try:
            assert self._decide(self._ALICE) is False
        finally:
            release.set()
            # Hand the auth executor thread back before the next test.
            assert returned.wait(timeout=10)

    @pytest.mark.parametrize('recorded', [True, False])
    def test_the_rbac_decision_is_reused(self, service, recorded):
        executor.workspace_access.record_skip_decision('abcd1234',
                                                       '/plugins/api/x/op',
                                                       'POST', recorded)
        assert self._decide(self._ALICE) is recorded
        service.may_skip_workspace_check.assert_not_called()

    def test_an_undecided_rbac_decision_keeps_the_check(self, service):
        executor.workspace_access.record_skip_decision('abcd1234',
                                                       '/plugins/api/x/op',
                                                       'POST', None)
        assert self._decide(self._ALICE) is False
        service.may_skip_workspace_check.assert_not_called()

    @pytest.mark.parametrize('recorded_for', [
        ('someone-else', '/plugins/api/x/op', 'POST'),
        ('abcd1234', '/plugins/api/x/other', 'POST'),
        ('abcd1234', '/plugins/api/x/op', 'GET'),
    ])
    def test_a_decision_for_another_request_is_not_reused(
            self, service, recorded_for):
        executor.workspace_access.record_skip_decision(*recorded_for, True)
        service.may_skip_workspace_check.return_value = False
        assert self._decide(self._ALICE) is False
        service.may_skip_workspace_check.assert_called_once_with(
            'abcd1234', '/plugins/api/x/op', 'POST')


def test_stamp_request_body_async_decides_the_skip_then_stamps(
        monkeypatch, plugin_endpoint):
    """The skip decided off the event loop is what the stamp uses, together
    with the scheduling code's workspace."""
    decided = []

    async def may_skip(auth_user):
        decided.append(auth_user.id)
        return True

    del plugin_endpoint
    monkeypatch.setattr(executor, '_may_skip_workspace_check', may_skip)
    alice = models.User(id='abcd1234', name='alice')
    body = _client_body('someone-elses')
    user_id = asyncio.run(
        executor._stamp_request_body_async(body, alice, False, 'team-b'))  # pylint: disable=protected-access
    assert user_id == 'abcd1234'
    assert decided == ['abcd1234']
    assert body.workspace_access == workspace_constants.WORKSPACE_ACTION_NONE
    assert body.override_skypilot_config['active_workspace'] == 'team-b'


class _Stamped(Exception):
    pass


@pytest.mark.parametrize('entry', ['prepare', 'schedule'])
def test_both_scheduling_paths_stamp_through_the_skip_decision(
        monkeypatch, entry):
    """`prepare_request_async` and `schedule_request_async` both stamp via
    `_stamp_request_body_async`, passing the caller and the workspace."""
    seen = []

    async def stamp(request_body, auth_user, is_skypilot_system,
                    active_workspace):
        seen.append((auth_user.id, is_skypilot_system, active_workspace))
        raise _Stamped()

    monkeypatch.setattr(executor, '_stamp_request_body_async', stamp)
    alice = models.User(id='abcd1234', name='alice')
    kwargs = dict(request_id='r',
                  request_name='plugins.op',
                  request_body=_client_body(),
                  func=lambda: None,
                  auth_user=alice,
                  active_workspace='team-b')
    call = (executor.prepare_request_async
            if entry == 'prepare' else executor.schedule_request_async)
    with pytest.raises(_Stamped):
        asyncio.run(call(**kwargs))
    assert seen == [('abcd1234', False, 'team-b')]


class _BreakablePool:
    """Hands out futures that the test fails, as a broken worker pool does."""

    def __init__(self):
        self.futures: List[concurrent.futures.Future] = []

    def submit_until_success(self, fn, *args, **kwargs):
        del fn, args, kwargs
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.futures.append(fut)
        return fut


class _SingleItemQueue:

    def __init__(self, item):
        self._item = item

    def get(self):
        item, self._item = self._item, None
        return item


@pytest.mark.parametrize('recreated', [False, True])
def test_broken_pool_spares_a_recreated_request(pause_harness, monkeypatch,
                                                recreated):
    """A broken pool fails and re-queues only the row its run started from.

    Another API server sharing the request table can take over a request
    while it still runs here and create its row again under the same id
    (internal daemons are handed over this way during a rolling update).
    When this server's pool then breaks, failing that row would mark the
    other server's live run FAILED, and re-queueing it would start a second
    copy.
    """
    monitors = []
    real_thread = executor.threading.Thread

    def _thread_factory(*args, **kwargs):
        if kwargs.get('target') == pause_harness.worker.handle_task_result:
            monitors.append(kwargs['args'])
            return mock.Mock()
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(executor.threading, 'Thread', _thread_factory)
    request_id = pause_harness.request_id
    request_element = (request_id, False, True)
    pool = _BreakablePool()

    pause_harness.worker.process_request(pool,
                                         _SingleItemQueue(request_element))
    assert len(pool.futures) == 1 and len(monitors) == 1

    if recreated:
        # The other server's row: same id, later created_at, running there.
        with requests_lib.update_request(request_id) as request_task:
            assert request_task is not None
            request_task.created_at += 60
    pool.futures[0].set_exception(
        concurrent.futures.process.BrokenProcessPool('worker died'))
    pause_harness.worker.handle_task_result(*monitors[0])

    request = requests_lib.get_request(request_id)
    assert request is not None
    if recreated:
        assert request.status == requests_lib.RequestStatus.RUNNING
        assert request.get_error() is None
        assert pause_harness.queue_items == []
    else:
        assert request.status == requests_lib.RequestStatus.FAILED
        assert pause_harness.queue_items == [request_element]


def test_sanitize_request_env_vars_drops_malformed_usage_values():
    """A remote usage-attribution value off its real-client shape is dropped,
    not forwarded: it could otherwise reach a shell on a cluster (the run id
    is echoed into a file at first provision)."""
    good = {
        usage_constants.USAGE_RUN_ID_ENV_VAR: str(uuid.uuid4()),
        constants.CLIENT_USER_HASH_ENV_VAR: 'abcd1234',
        'SKYPILOT_CLIENT_TYPE': 'enterprise-autoupgrade',
    }
    assert executor._sanitize_request_env_vars(dict(good),
                                               from_loopback=False) == good
    for key in good:
        for bad in ['x$(touch m)', 'a`id`', "a'b", 'a b', '', '-n']:
            assert executor._sanitize_request_env_vars(
                {key: bad}, from_loopback=False) == {}, (key, bad)
    # The username is not charset-restricted: emails and spaces are legit.
    user = {constants.USER_ENV_VAR: 'Alice Smith@example.com'}
    assert executor._sanitize_request_env_vars(dict(user),
                                               from_loopback=False) == user


def test_sanitize_request_env_vars_rejects_control_chars():
    """A non-loopback request must not forward an allowlisted env value that
    contains a control character: it could inject extra keys into the
    controller task's YAML `envs:` block."""
    user_key = executor.constants.USER_ENV_VAR
    # A clean allowlisted value passes through.
    assert executor._sanitize_request_env_vars({user_key: 'alice'},
                                               from_loopback=False) == {
                                                   user_key: 'alice'
                                               }
    # A control character in an allowlisted value is rejected.
    for bad in ['bob\nINJECTED: x', 'a\tb', 'a\x00b', 'a\rb']:
        with pytest.raises(ValueError):
            executor._sanitize_request_env_vars({user_key: bad},
                                                from_loopback=False)
    # A non-allowlisted key is dropped before the check, not raised on.
    assert executor._sanitize_request_env_vars({'RANDOM_KEY': 'x\ny'},
                                               from_loopback=False) == {}


def _failing_queue(*outcomes):
    """A queue whose get() raises BrokenPipeError for each 'fail' outcome."""
    queue = mock.Mock()
    queue.get.side_effect = [
        BrokenPipeError('queue manager is gone') if o == 'fail' else None
        for o in outcomes
    ]
    return queue


@pytest.fixture()
def no_backoff_jitter(monkeypatch):
    """Pins Backoff's jitter to zero so the wait sequence is exact."""
    monkeypatch.setattr(common_utils.Backoff, 'JITTER', 0)


def test_worker_backs_off_with_growing_waits_on_persistent_error(
        pause_harness, no_backoff_jitter, monkeypatch):
    """A dead queue makes the worker wait longer after each failed turn."""
    worker = pause_harness.worker
    waits = []
    monkeypatch.setattr(
        worker._cancel_event,  # pylint: disable=protected-access
        'wait',
        lambda timeout=None: waits.append(timeout))
    queue = _failing_queue(*['fail'] * 12)
    for _ in range(12):
        worker.process_request(mock.Mock(), queue)

    # 0.1 s, multiplied by 1.6 each turn, capped at 5 s.
    assert waits == pytest.approx([min(0.1 * 1.6**i, 5.0) for i in range(12)])


def test_worker_backoff_wait_is_capped_after_jitter(pause_harness, monkeypatch):
    """A jittered backoff above the cap still waits only five seconds."""
    worker = pause_harness.worker
    waits = []
    monkeypatch.setattr(
        worker._cancel_event,  # pylint: disable=protected-access
        'wait',
        lambda timeout=None: waits.append(timeout))
    monkeypatch.setattr(
        worker._backoff,  # pylint: disable=protected-access
        'current_backoff',
        lambda: 7.0)
    worker.process_request(mock.Mock(), _failing_queue('fail'))

    assert waits == [5.0]


def test_worker_backoff_resets_after_a_clean_turn(pause_harness,
                                                  no_backoff_jitter,
                                                  monkeypatch):
    """A turn that raises nothing resets the wait to its initial value."""
    worker = pause_harness.worker
    waits = []
    monkeypatch.setattr(
        worker._cancel_event,  # pylint: disable=protected-access
        'wait',
        lambda timeout=None: waits.append(timeout))
    queue = _failing_queue(*['fail'] * 8, 'ok', 'fail')
    for _ in range(10):
        worker.process_request(mock.Mock(), queue)

    assert len(waits) == 9
    assert waits == pytest.approx([0.1 * 1.6**i for i in range(8)] + [0.1])


def test_worker_backoff_does_not_delay_cancel(pause_harness, monkeypatch):
    """The backoff waits on the cancel event, so cancel() ends it at once."""
    worker = pause_harness.worker
    event = threading.Event()
    event.set()
    spy = mock.Mock(wraps=event)
    worker._cancel_event = spy  # pylint: disable=protected-access

    def _no_sleep(seconds):
        raise AssertionError(f'time.sleep({seconds}) delays cancel()')

    monkeypatch.setattr('time.sleep', _no_sleep)
    queue = _failing_queue(*['fail'] * 12)
    start = time.monotonic()
    for _ in range(12):
        worker.process_request(mock.Mock(), queue)

    assert spy.wait.call_count == 12
    assert all(c.args[0] > 0 for c in spy.wait.call_args_list)
    assert time.monotonic() - start < 1.0


def test_worker_releases_user_lock_before_backing_off(pause_harness,
                                                      monkeypatch):
    """A failed heavy turn releases the user's lock before it waits."""
    worker = executor.RequestWorker(
        schedule_type=requests_lib.ScheduleType.HEAVY,
        config=server_config.WorkerConfig(garanteed_parallelism=1,
                                          burstable_parallelism=0,
                                          num_db_connections_per_worker=0))
    events = []
    user_lock = mock.Mock()
    user_lock.release.side_effect = lambda: events.append('release')
    monkeypatch.setattr(worker, '_lock_user', lambda user_id, name:
                        (True, user_lock))
    monkeypatch.setattr(
        worker._cancel_event,  # pylint: disable=protected-access
        'wait',
        lambda timeout=None: events.append('wait'))
    pool = mock.Mock()
    pool.submit_until_success.side_effect = RuntimeError('pool is gone')
    queue = mock.Mock()
    queue.get.return_value = (pause_harness.request_id, False, True)

    worker.process_request(pool, queue)

    assert events == ['release', 'wait']


def test_stamp_records_the_request_path():
    """The dispatched route is stamped on the body, overwriting any
    client-supplied value; with no dispatched route it is None."""
    body = payloads.RequestBody(env_vars={
        constants.USER_ID_ENV_VAR: 'abcd1234',
        constants.USER_ENV_VAR: 'client-user',
    },
                                request_path='/client-claimed')

    def stamp_in_request():
        workspace_access.set_request_endpoint('/status', 'POST')
        executor.stamp_request_body(body, auth_user=None)

    contextvars.copy_context().run(stamp_in_request)
    assert body.request_path == '/status'
    assert 'request_path' not in body.to_kwargs()

    contextvars.copy_context().run(executor.stamp_request_body, body, None)
    assert body.request_path is None


_REAL_RELOAD_FOR_NEW_REQUEST = server_common.reload_for_new_request


def test_worker_request_identity_is_installed_then_cleared(
        stub_override_request_env_deps, monkeypatch):
    """A reused worker process (no SkyPilot context, so request vars live in
    process scope) sees each request's id, name and route only while that
    request runs: an access change fired between two requests, or in a
    request with no route, is not attributed to the previous one."""
    monkeypatch.setattr('sky.server.common.reload_for_new_request',
                        _REAL_RELOAD_FOR_NEW_REQUEST)
    monkeypatch.setattr(context, '_PROCESS_GLOBAL_VARS', {})
    events = []
    monkeypatch.setattr(plugin_hooks, '_ACCESS_CHANGE_HOOKS',
                        {'test': lambda changes, ctx: events.append(ctx)})
    change = plugin_hooks.AccessChange(subject_id='u1',
                                       kind='role',
                                       before=[],
                                       after=['user'])

    def body(request_path):
        result = payloads.RequestBody(
            env_vars={
                constants.USER_ID_ENV_VAR: 'client-user-id',
                constants.USER_ENV_VAR: 'client-user',
            })
        result.request_path = request_path
        return result

    def run():
        assert context.get() is None
        with executor.override_request_env_and_config(
                body('/status'), request_id='req-a', request_name='sky.status'):
            assert common_utils.get_current_request_path() == '/status'
            plugin_hooks.fire_access_changes([change])
        # Between requests, e.g. a thread the first request started.
        assert not common_utils.is_in_request_context()
        assert common_utils.get_current_request_path() is None
        plugin_hooks.fire_access_changes([change])
        with executor.override_request_env_and_config(
                body(None), request_id='req-b', request_name='sky.daemon'):
            plugin_hooks.fire_access_changes([change])

    contextvars.copy_context().run(run)
    assert [(e.request_id, e.request_name, e.request_path) for e in events
           ] == [('req-a', 'sky.status', '/status'), (None, None, None),
                 ('req-b', 'sky.daemon', None)]


@pytest.mark.parametrize('configured,expected', [
    (None, 'spawn'),
    ('spawn', 'spawn'),
    ('forkserver', 'forkserver'),
    ('fork', 'spawn'),
    ('bogus', 'spawn'),
])
def test_executor_start_method(monkeypatch, configured, expected):
    """Only spawn and forkserver are accepted; others fall back to spawn."""
    monkeypatch.delenv(executor.EXECUTOR_START_METHOD_ENV, raising=False)
    if configured is not None:
        monkeypatch.setenv(executor.EXECUTOR_START_METHOD_ENV, configured)
    monkeypatch.setattr(executor, '_forkserver_ready',
                        lambda ctx, cancel_event: True)
    ctx = executor._get_executor_mp_context(threading.Event())
    assert ctx.get_start_method() == expected


def test_executor_start_method_forkserver_not_ready(monkeypatch):
    monkeypatch.setenv(executor.EXECUTOR_START_METHOD_ENV, 'forkserver')
    monkeypatch.setattr(executor, '_forkserver_ready',
                        lambda ctx, cancel_event: False)
    ctx = executor._get_executor_mp_context(threading.Event())
    assert ctx.get_start_method() == 'spawn'


def test_forkserver_ready():
    ctx = mock.Mock()
    assert executor._forkserver_ready(ctx, threading.Event())


def test_forkserver_ready_start_fails():
    ctx = mock.Mock()
    ctx.Process.return_value.start.side_effect = EOFError('died')
    assert not executor._forkserver_ready(ctx, threading.Event())


@pytest.mark.parametrize('cancelled', [False, True])
def test_forkserver_ready_preload_blocked(monkeypatch, cancelled):
    """A blocked preload ends the wait on timeout or on cancellation."""
    monkeypatch.setattr(executor, '_FORKSERVER_READY_POLL_SECONDS', 0.01)
    monkeypatch.setattr(executor, '_FORKSERVER_READY_TIMEOUT_SECONDS',
                        600 if cancelled else 0.05)
    unblock = threading.Event()
    ctx = mock.Mock()
    ctx.Process.return_value.start.side_effect = unblock.wait
    cancel_event = threading.Event()
    if cancelled:
        cancel_event.set()
    try:
        assert not executor._forkserver_ready(ctx, cancel_event)
    finally:
        unblock.set()


# What each run of _scripted_entrypoint raises, and the resume state it saw.
_SCRIPT: List[Exception] = []
_SEEN_RESUME_STATES: List[Optional[str]] = []


def _scripted_entrypoint():
    _SEEN_RESUME_STATES.append(common_utils.get_resume_state())
    raise _SCRIPT.pop(0)


def _pause(resume_state=None):
    return exceptions.ExecutionPausedError('waiting',
                                           hint='',
                                           retry_wait_seconds=0,
                                           resume_state=resume_state)


def test_resume_state_reaches_the_rerun(pause_harness, mock_fd_operations,
                                        mock_global_user_state,
                                        mock_skypilot_config):
    """A pause's state lasts through later pauses, until a plain retry."""
    del mock_fd_operations, mock_global_user_state, mock_skypilot_config
    _SEEN_RESUME_STATES.clear()
    _SCRIPT[:] = [
        _pause('first'),
        # E.g. the cluster lock: raised before there is anything to carry.
        _pause(),
        _pause('second'),
        exceptions.ExecutionRetryableError('retry',
                                           hint='',
                                           retry_wait_seconds=0),
        ValueError('failed'),
    ]
    _run_request(pause_harness, _scripted_entrypoint, max_runs=5)
    assert _SEEN_RESUME_STATES == [None, 'first', 'first', 'second', None]


def _run_request(harness, entrypoint, max_runs):
    """Runs a request as the scheduler does, until it ends or max_runs."""
    request_id = f'request-{uuid.uuid4()}'
    asyncio.run(
        requests_lib.create_if_not_exists_async(
            requests_lib.Request(request_id=request_id,
                                 name='test',
                                 entrypoint=entrypoint,
                                 request_body=payloads.RequestBody(),
                                 status=requests_lib.RequestStatus.PENDING,
                                 created_at=0.0,
                                 user_id='test-user')))
    for _ in range(max_runs):
        fut = concurrent.futures.Future()
        try:
            executor._request_execution_wrapper(request_id,
                                                ignore_return_value=False)
            break
        except exceptions.ExecutionRetryableError as e:
            # The error reaches the scheduler from another process.
            fut.set_exception(pickle.loads(pickle.dumps(e)))
        harness.worker.handle_task_result(fut, (request_id, False, True))
    request = requests_lib.get_request(request_id)
    assert request is not None
    return request


class _SlowThenFailingContexts:
    """Kubernetes contexts where a launch pauses, then fails when resumed.

    Only the cloud is faked: the executor, the request table and the failover
    loop are real.
    """

    CONTEXTS = ['ctx-a', 'ctx-b']

    def __init__(self, retry_until_up=False, refused_on_resume=()):
        self.retry_until_up = retry_until_up
        # Contexts whose config is refused on resume, instead of failing.
        self.refused_on_resume = refused_on_resume
        # The contexts the launch created pods in.
        self.tried: List[str] = []
        # The context the paused launch has pods in.
        self.paused_on: Optional[str] = None

    @staticmethod
    def _launchable(context_name):
        return resources.Resources(cloud=clouds.Kubernetes(),
                                   region=context_name,
                                   instance_type='1CPU--1GB')

    def _check_existing_cluster(self, *args, **kwargs):
        del args, kwargs
        return cloud_vm_ray_backend.RetryingVmProvisioner.ToProvisionConfig(
            'c',
            self._launchable(self.paused_on or self.CONTEXTS[0]),
            1,
            status_lib.ClusterStatus.INIT if self.paused_on else None,
            None,
            prev_cluster_ever_up=False,
            prev_config_hash=None)

    def _retry_zones(self, provisioner, to_provision, *args, **kwargs):
        del args, kwargs
        name = to_provision.region
        if self.paused_on != name:
            self.tried.append(name)
            self.paused_on = name
            raise _pause()
        if name in self.refused_on_resume:
            raise exceptions.InvalidCloudConfigs(f'{name} refused')
        self.paused_on = None
        error = RuntimeError(f'{name} failed')
        cloud_vm_ray_backend.FailoverCloudErrorHandlerV2.\
            update_blocklist_on_error(provisioner._blocked_resources,
                                      to_provision, clouds.Region(name), None,
                                      error)
        raise exceptions.ResourcesUnavailableError(str(error))

    def _optimize(self, dag, minimize, blocked_resources):
        del minimize
        candidates = cloud_vm_ray_backend.optimizer.\
            _filter_out_blocked_launchable_resources(
                [self._launchable(c) for c in self.CONTEXTS],
                blocked_resources)
        if not candidates:
            raise exceptions.ResourcesUnavailableError('nothing left')
        dag.tasks[0].best_resources = candidates[0]
        return dag

    def launch(self):
        task = mock.MagicMock(num_nodes=1,
                              resources={'1x Kubernetes'},
                              blocked_resources=None)
        task.is_controller_task.return_value = False
        backend = object.__new__(cloud_vm_ray_backend.CloudVmRayBackend)
        backend._dag = mock.MagicMock(tasks=[task])
        backend._optimize_target = mock.MagicMock()
        backend._requested_features = set()
        backend._is_managed = False
        backend._extra_launch_context = {}
        backend._is_launched_by_jobs_controller = False
        backend.log_dir = '/tmp'
        backend._check_existing_cluster = self._check_existing_cluster
        backend._maybe_clear_external_cluster_failures = mock.MagicMock()
        provisioner_cls = cloud_vm_ray_backend.RetryingVmProvisioner
        with mock.patch.object(provisioner_cls, '_retry_zones',
                               autospec=True,
                               side_effect=self._retry_zones), \
                mock.patch.object(cloud_vm_ray_backend.optimizer.Optimizer,
                                  'optimize', side_effect=self._optimize), \
                mock.patch.object(clouds.Kubernetes,
                                  'get_identity_from_context_name',
                                  return_value=None), \
                mock.patch.object(clouds.Kubernetes,
                                  'check_features_are_supported'), \
                mock.patch.object(cloud_vm_ray_backend,
                                  '_format_provision_failure_blocks',
                                  side_effect=lambda failures: '\n'.join(
                                      str(e) for e in failures.values())), \
                mock.patch.object(cloud_vm_ray_backend.lock_events,
                                  'DistributedLockEvent'), \
                mock.patch.object(cloud_vm_ray_backend.wheel_utils,
                                  'build_sky_wheel',
                                  return_value=(pathlib.Path('w'), 'h')), \
                mock.patch.object(cloud_vm_ray_backend, 'global_user_state'), \
                mock.patch.object(cloud_vm_ray_backend, 'usage_lib'):
            backend._locked_provision('lock',
                                      task,
                                      None,
                                      dryrun=False,
                                      stream_logs=False,
                                      cluster_name='c',
                                      retry_until_up=self.retry_until_up)


_PAUSING_CONTEXTS: Optional[_SlowThenFailingContexts] = None


def _pausing_launch_entrypoint():
    assert _PAUSING_CONTEXTS is not None
    _PAUSING_CONTEXTS.launch()


def _launch_on_pausing_contexts(harness, monkeypatch, max_runs, **kwargs):
    contexts = _SlowThenFailingContexts(**kwargs)
    monkeypatch.setitem(globals(), '_PAUSING_CONTEXTS', contexts)
    request = _run_request(harness, _pausing_launch_entrypoint, max_runs)
    return contexts, request


def test_paused_launch_tries_each_context_once(pause_harness, monkeypatch,
                                               mock_fd_operations,
                                               mock_global_user_state,
                                               mock_skypilot_config):
    """A launch that pauses and then fails in every context ends."""
    del mock_fd_operations, mock_global_user_state, mock_skypilot_config
    contexts, request = _launch_on_pausing_contexts(pause_harness,
                                                    monkeypatch,
                                                    max_runs=10)
    assert contexts.tried == ['ctx-a', 'ctx-b']
    assert request.status == requests_lib.RequestStatus.FAILED
    error = request.get_error()['object']
    assert isinstance(error, exceptions.ResourcesUnavailableError)
    # The error covers the failures of every run, not only of the last one.
    assert 'ctx-a failed' in str(error)
    assert 'ctx-b failed' in str(error)
    assert len(error.failover_history) == 2


def test_retry_until_up_starts_a_new_round(pause_harness, monkeypatch,
                                           mock_fd_operations,
                                           mock_global_user_state,
                                           mock_skypilot_config):
    """--retry-until-up tries every context again after a full round."""
    del mock_fd_operations, mock_global_user_state, mock_skypilot_config
    # A round is three runs: pause on a; fail a, pause on b; fail b.
    contexts, request = _launch_on_pausing_contexts(pause_harness,
                                                    monkeypatch,
                                                    max_runs=6,
                                                    retry_until_up=True)
    assert contexts.tried == ['ctx-a', 'ctx-b'] * 2
    assert request.status == requests_lib.RequestStatus.WAITING


def test_config_refusal_after_a_pause_counts_earlier_failures(
        pause_harness, monkeypatch, mock_fd_operations, mock_global_user_state,
        mock_skypilot_config):
    """--retry-until-up stops only if every context refused the config."""
    del mock_fd_operations, mock_global_user_state, mock_skypilot_config
    # ctx-a failed for another reason before the pause, so a retry may work.
    contexts, request = _launch_on_pausing_contexts(pause_harness,
                                                    monkeypatch,
                                                    max_runs=3,
                                                    retry_until_up=True,
                                                    refused_on_resume=['ctx-b'])
    assert contexts.tried == ['ctx-a', 'ctx-b']
    assert request.status == requests_lib.RequestStatus.WAITING


_BLAS_THREAD_ENV_VARS = (
    'OPENBLAS_NUM_THREADS',
    'OMP_NUM_THREADS',
    'MKL_NUM_THREADS',
    'NUMEXPR_NUM_THREADS',
    'NUMEXPR_MAX_THREADS',
)
_ALL_BLAS_THREAD_ENV_VARS = (*_BLAS_THREAD_ENV_VARS, 'GOTO_NUM_THREADS')
_ISOLATED_SKYPILOT_ENV_VARS = (
    'SKYPILOT_SERVER_PLUGINS_CONFIG',
    'SKYPILOT_DB_CONNECTION_URI',
    'SKYPILOT_CONFIG',
    'SKYPILOT_GLOBAL_CONFIG',
    'SKYPILOT_PROJECT_CONFIG',
)


def _write_numpy_import_env_recorder_sitecustomize(
        tmp_path: pathlib.Path) -> None:
    """Write a sitecustomize hook that records BLAS env vars before numpy loads.
    """
    sitecustomize_code = textwrap.dedent("""\
        import json
        import os
        import sys

        _CAPTURE_FILE = os.environ.get('_SKY_TEST_NUMPY_IMPORT_ENV_FILE')
        _PARENT_PID = os.environ.get('_SKY_TEST_PARENT_PID')
        _VARS = (
            'OPENBLAS_NUM_THREADS',
            'OMP_NUM_THREADS',
            'MKL_NUM_THREADS',
            'NUMEXPR_NUM_THREADS',
            'NUMEXPR_MAX_THREADS',
            'GOTO_NUM_THREADS',
        )


        class _NumpyImportEnvRecorder:

            def __init__(self, parent_pid):
                self._parent_pid = parent_pid
                self._recorded = False

            def find_spec(self, fullname, path=None, target=None):
                del path, target
                if (self._recorded or fullname != 'numpy' or
                        os.getpid() == self._parent_pid):
                    return None
                self._recorded = True
                payload = {k: os.environ.get(k) for k in _VARS}
                payload['pid'] = os.getpid()
                with open(_CAPTURE_FILE, 'w', encoding='utf-8') as f:
                    json.dump(payload, f)
                return None


        if _CAPTURE_FILE and _PARENT_PID:
            _parent_pid = int(_PARENT_PID)
            if os.getpid() != _parent_pid:
                sys.meta_path.insert(0, _NumpyImportEnvRecorder(_parent_pid))
    """)
    (tmp_path / 'sitecustomize.py').write_text(sitecustomize_code,
                                               encoding='utf-8')


def _build_blas_subprocess_env(
    tmp_path: pathlib.Path,
    capture_file: pathlib.Path,
    initial_env: Dict[str, str],
    start_method: str,
) -> Dict[str, str]:
    """Build an isolated subprocess environment for BLAS cap tests."""
    home_dir = tmp_path / 'home'
    home_dir.mkdir(exist_ok=True)

    clean_env = os.environ.copy()
    for var in (*_ALL_BLAS_THREAD_ENV_VARS, *_ISOLATED_SKYPILOT_ENV_VARS):
        clean_env.pop(var, None)
    clean_env.pop('_SKY_TEST_PARENT_PID', None)
    clean_env.update(initial_env)
    clean_env[executor.EXECUTOR_START_METHOD_ENV] = start_method
    clean_env['_SKY_TEST_NUMPY_IMPORT_ENV_FILE'] = str(capture_file)
    clean_env['SKYPILOT_DEBUG'] = '0'
    clean_env['SKYPILOT_DISABLE_USAGE_COLLECTION'] = '1'
    clean_env['HOME'] = str(home_dir)
    existing_pythonpath = clean_env.get('PYTHONPATH')
    clean_env['PYTHONPATH'] = (f'{tmp_path}{os.pathsep}{existing_pythonpath}'
                               if existing_pythonpath else str(tmp_path))
    return clean_env


@pytest.mark.parametrize(
    'initial_env,expected_env',
    [
        pytest.param(
            {},
            {
                **{var: '1' for var in _BLAS_THREAD_ENV_VARS},
                'GOTO_NUM_THREADS': None,
            },
            id='defaults',
        ),
        pytest.param(
            {
                'OPENBLAS_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '3',
            },
            {
                'OPENBLAS_NUM_THREADS': '4',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '3',
                'NUMEXPR_MAX_THREADS': '3',
                'GOTO_NUM_THREADS': None,
            },
            id='overrides',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '2'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '2',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': None,
                'NUMEXPR_MAX_THREADS': None,
                'GOTO_NUM_THREADS': None,
            },
            id='omp-fallback-override',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': '2'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
                'GOTO_NUM_THREADS': '2',
            },
            id='goto-fallback-override',
        ),
    ],
)
def test_executor_start_caps_blas_threads_before_numpy_import_in_spawned_worker(
        tmp_path, initial_env, expected_env):
    """executor.start() caps BLAS/OpenMP/NumExpr env vars before spawned
    workers import numpy (which happens during `import sky` -> `sky.optimizer`),
    while importing executor itself does not mutate os.environ."""
    capture_file = tmp_path / 'capture.json'
    result_file = tmp_path / 'result.json'
    _write_numpy_import_env_recorder_sitecustomize(tmp_path)

    driver_code = textwrap.dedent(f"""\
        import json
        import os

        from sky.server import config as server_config
        from sky.server.requests import executor
        from sky.server.requests import process
        from sky.server.requests.queues import base as queue_base

        _VARS = {_ALL_BLAS_THREAD_ENV_VARS!r}

        def main():
            after_import = {{k: os.environ.get(k) for k in _VARS}}
            os.environ['_SKY_TEST_PARENT_PID'] = str(os.getpid())

            queue_base.set_queue_backend_factory(queue_base.LocalQueueFactory())
            zero_workers = server_config.WorkerConfig(
                garanteed_parallelism=0,
                burstable_parallelism=0,
                num_db_connections_per_worker=0,
            )
            cfg = server_config.ServerConfig(
                num_server_workers=1,
                long_worker_config=zero_workers,
                short_worker_config=zero_workers,
                num_db_connections_per_worker=0,
                queue_backend=server_config.QueueBackend.LOCAL,
                heavy_worker_config=zero_workers,
            )

            queue_server = None
            workers = []
            pool = None
            try:
                queue_server, workers = executor.start(cfg)
                pool = process.BurstableExecutor(garanteed_workers=1,
                                                 burst_workers=0)
                worker_pid = pool.submit_until_success(os.getpid).result(
                    timeout=30)
            finally:
                if pool is not None:
                    pool.shutdown()
                for worker in workers:
                    worker.cancel()
                if queue_server is not None:
                    queue_server.kill()
                    queue_server.join()

            with open({str(result_file)!r}, 'w', encoding='utf-8') as f:
                json.dump(
                    {{
                        'parent_pid': os.getpid(),
                        'worker_pid': worker_pid,
                        'after_import': after_import,
                    }},
                    f,
                )

        if __name__ == '__main__':
            main()
    """)
    driver_file = tmp_path / 'driver.py'
    driver_file.write_text(driver_code, encoding='utf-8')

    clean_env = _build_blas_subprocess_env(tmp_path,
                                           capture_file,
                                           initial_env,
                                           start_method='spawn')

    subprocess.run([sys.executable, str(driver_file)],
                   env=clean_env,
                   timeout=60,
                   check=True)

    result = json.loads(result_file.read_text(encoding='utf-8'))
    assert result['after_import'] == {
        var: initial_env.get(var) for var in _ALL_BLAS_THREAD_ENV_VARS
    }

    assert capture_file.exists(), (
        'Expected spawned worker to import numpy and record env vars before '
        'numpy loaded')
    captured = json.loads(capture_file.read_text(encoding='utf-8'))
    assert captured['pid'] == result['worker_pid']
    assert captured['pid'] != result['parent_pid']
    assert {var: captured[var] for var in _ALL_BLAS_THREAD_ENV_VARS
           } == expected_env


@pytest.mark.skipif(
    'forkserver' not in multiprocessing.get_all_start_methods(),
    reason='forkserver start method is not supported on this platform',
)
@pytest.mark.parametrize(
    'initial_env,expected_env',
    [
        pytest.param(
            {},
            {
                **{var: '1' for var in _BLAS_THREAD_ENV_VARS},
                'GOTO_NUM_THREADS': None,
            },
            id='defaults',
        ),
        pytest.param(
            {
                'OPENBLAS_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '3',
            },
            {
                'OPENBLAS_NUM_THREADS': '4',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '3',
                'NUMEXPR_MAX_THREADS': '3',
                'GOTO_NUM_THREADS': None,
            },
            id='overrides',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '3'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '3',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': None,
                'NUMEXPR_MAX_THREADS': None,
                'GOTO_NUM_THREADS': None,
            },
            id='omp-fallback-override',
        ),
    ],
)
def test_executor_start_caps_blas_threads_in_forkserver_worker(
        tmp_path, initial_env, expected_env):
    """executor.start() caps BLAS/OpenMP/NumExpr env vars before forkserver
    preload imports numpy, and forked workers inherit the same env vars."""
    capture_file = tmp_path / 'capture.json'
    result_file = tmp_path / 'result.json'
    _write_numpy_import_env_recorder_sitecustomize(tmp_path)

    worker_helper_code = textwrap.dedent(f"""\
        import os
        import sys

        _VARS = {_ALL_BLAS_THREAD_ENV_VARS!r}


        def inspect_worker():
            return {{
                'pid': os.getpid(),
                'ppid': os.getppid(),
                'env': {{k: os.environ.get(k) for k in _VARS}},
                'preload_loaded': (
                    'sky.server.requests._forkserver_preload' in sys.modules),
                'numpy_loaded': 'numpy' in sys.modules,
            }}
    """)
    (tmp_path / 'worker_helper.py').write_text(worker_helper_code,
                                               encoding='utf-8')

    driver_code = textwrap.dedent(f"""\
        import json
        import os
        import threading

        import worker_helper

        from sky.server import config as server_config
        from sky.server.requests import executor
        from sky.server.requests import process
        from sky.server.requests.queues import base as queue_base

        _VARS = {_ALL_BLAS_THREAD_ENV_VARS!r}

        def main():
            after_import = {{k: os.environ.get(k) for k in _VARS}}
            os.environ['_SKY_TEST_PARENT_PID'] = str(os.getpid())

            queue_base.set_queue_backend_factory(queue_base.LocalQueueFactory())
            zero_workers = server_config.WorkerConfig(
                garanteed_parallelism=0,
                burstable_parallelism=0,
                num_db_connections_per_worker=0,
            )
            cfg = server_config.ServerConfig(
                num_server_workers=1,
                long_worker_config=zero_workers,
                short_worker_config=zero_workers,
                num_db_connections_per_worker=0,
                queue_backend=server_config.QueueBackend.LOCAL,
                heavy_worker_config=zero_workers,
            )

            queue_server = None
            workers = []
            pool = None
            try:
                queue_server, workers = executor.start(cfg)
                mp_ctx = executor._get_executor_mp_context(threading.Event())
                start_method = mp_ctx.get_start_method()
                pool = process.BurstableExecutor(garanteed_workers=1,
                                                 burst_workers=0,
                                                 mp_context=mp_ctx)
                worker_info = pool.submit_until_success(
                    worker_helper.inspect_worker).result(timeout=30)
            finally:
                if pool is not None:
                    pool.shutdown()
                for worker in workers:
                    worker.cancel()
                if queue_server is not None:
                    queue_server.kill()
                    queue_server.join()

            with open({str(result_file)!r}, 'w', encoding='utf-8') as f:
                json.dump(
                    {{
                        'parent_pid': os.getpid(),
                        'start_method': start_method,
                        'worker': worker_info,
                        'after_import': after_import,
                    }},
                    f,
                )

        if __name__ == '__main__':
            main()
    """)
    driver_file = tmp_path / 'driver.py'
    driver_file.write_text(driver_code, encoding='utf-8')

    clean_env = _build_blas_subprocess_env(tmp_path,
                                           capture_file,
                                           initial_env,
                                           start_method='forkserver')

    subprocess.run([sys.executable, str(driver_file)],
                   env=clean_env,
                   timeout=60,
                   check=True)

    result = json.loads(result_file.read_text(encoding='utf-8'))
    assert result['after_import'] == {
        var: initial_env.get(var) for var in _ALL_BLAS_THREAD_ENV_VARS
    }
    assert result['start_method'] == 'forkserver', (
        'Expected executor multiprocessing context to stay on forkserver '
        '(not fall back to spawn)')

    assert capture_file.exists(), (
        'Expected forkserver preload to import numpy and record env vars '
        'before numpy loaded')
    captured = json.loads(capture_file.read_text(encoding='utf-8'))
    worker = result['worker']
    assert captured['pid'] != result['parent_pid']
    assert worker['pid'] not in (result['parent_pid'], captured['pid'])
    assert worker['ppid'] == captured['pid'], (
        'Expected forked worker to be a child of the forkserver process '
        'that preloaded numpy')
    assert worker['preload_loaded'] is True
    assert worker['numpy_loaded'] is True
    assert {var: captured[var] for var in _ALL_BLAS_THREAD_ENV_VARS
           } == expected_env
    assert worker['env'] == expected_env
