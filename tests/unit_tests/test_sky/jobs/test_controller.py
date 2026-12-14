"""Unit tests for sky.jobs.controller - recovery logic for all job types.

Tests cover controller recovery during rolling upgrades for:
- Normal jobs (single task): Recovery based on task status
- Pipeline jobs (sequential multi-task): Recovery with task skip logic
- JobGroups (parallel tasks): Recovery with independent task states

Also tests the cancelled job log download feature in ControllerManager
and file mount cleanup in task_cleanup().
"""
import asyncio
import contextlib
import copy
import random
import runpy
import statistics
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch
import warnings

import filelock
import pytest
from sqlalchemy import create_engine
import sqlalchemy.exc
from sqlalchemy.ext.asyncio import create_async_engine

import sky
from sky import exceptions
from sky import global_user_state
from sky import skypilot_config
from sky import task as task_lib
from sky.backends import backend_utils
from sky.jobs import constants as jobs_constants
from sky.jobs import controller as controller_module
from sky.jobs import job_group_networking
from sky.jobs import state as managed_job_state
from sky.jobs import utils as managed_job_utils
from sky.jobs.controller import _task_run_action
from sky.jobs.controller import _TaskRunAction
from sky.jobs.controller import ControllerManager
from sky.jobs.controller import JobController
from sky.skylet import constants
from sky.skylet import job_lib
from sky.utils import common
from sky.utils import common_utils
from sky.utils import controller_utils
from sky.utils import schemas
from sky.utils import status_lib
from sky.utils import yaml_utils
from sky.utils.db import db_utils
from sky.utils.plugin_extensions import LogDeliverySource


class TestNormalJobRecovery:
    """Tests for normal (single task) job recovery during controller restart.

    When a controller restarts (e.g., during rolling upgrade), it needs to
    correctly recover a single-task job based on:
    - latest_task_id: The highest task_id that has been started
    - last_task_prev_status: The status of that task

    Recovery logic for single task (task_id=0):
    - If latest_task_id is None or status is PENDING: fresh launch
    - If latest_task_id > task_id: task already completed, skip
    - If latest_task_id == task_id and status != PENDING: resume
    """

    @pytest.fixture
    def mock_task(self):
        """Create a mock task."""
        task = MagicMock()
        task.name = 'test-task'
        task.envs = {}
        task.run = 'echo hello'
        return task

    @pytest.mark.asyncio
    async def test_fresh_launch_when_pending(self, mock_task):
        """Test that PENDING status results in fresh launch."""

        async def mock_get_latest(job_id):
            return (0, managed_job_state.ManagedJobStatus.PENDING)

        with patch('sky.jobs.state.get_latest_task_id_status_async',
                   side_effect=mock_get_latest):
            latest_task_id, last_task_prev_status = await mock_get_latest(
                job_id=1)
            task_id = 0

            is_resume = False
            if (latest_task_id is not None and last_task_prev_status !=
                    managed_job_state.ManagedJobStatus.PENDING):
                assert latest_task_id >= task_id
                if latest_task_id > task_id:
                    pass  # Already executed
                elif latest_task_id == task_id:
                    is_resume = True

            # PENDING means fresh launch, not resume
            assert is_resume is False

    @pytest.mark.asyncio
    async def test_fresh_launch_when_none_status(self, mock_task):
        """Test that None latest_task_id results in fresh launch."""

        async def mock_get_latest(job_id):
            return (None, None)

        with patch('sky.jobs.state.get_latest_task_id_status_async',
                   side_effect=mock_get_latest):
            latest_task_id, last_task_prev_status = await mock_get_latest(
                job_id=1)
            task_id = 0

            is_resume = False
            if (latest_task_id is not None and last_task_prev_status !=
                    managed_job_state.ManagedJobStatus.PENDING):
                if latest_task_id > task_id:
                    pass
                elif latest_task_id == task_id:
                    is_resume = True

            # None means fresh launch
            assert is_resume is False

    @pytest.mark.asyncio
    async def test_resume_when_running(self, mock_task):
        """Test that RUNNING status triggers resume."""

        async def mock_get_latest(job_id):
            return (0, managed_job_state.ManagedJobStatus.RUNNING)

        with patch('sky.jobs.state.get_latest_task_id_status_async',
                   side_effect=mock_get_latest):
            latest_task_id, last_task_prev_status = await mock_get_latest(
                job_id=1)
            task_id = 0

            is_resume = False
            if (latest_task_id is not None and last_task_prev_status !=
                    managed_job_state.ManagedJobStatus.PENDING):
                assert latest_task_id >= task_id
                if latest_task_id > task_id:
                    pass
                elif latest_task_id == task_id:
                    is_resume = True

            # RUNNING means we should resume
            assert is_resume is True

    @pytest.mark.asyncio
    async def test_resume_when_starting(self, mock_task):
        """Test that STARTING status triggers resume."""

        async def mock_get_latest(job_id):
            return (0, managed_job_state.ManagedJobStatus.STARTING)

        with patch('sky.jobs.state.get_latest_task_id_status_async',
                   side_effect=mock_get_latest):
            latest_task_id, last_task_prev_status = await mock_get_latest(
                job_id=1)
            task_id = 0

            is_resume = False
            if (latest_task_id is not None and last_task_prev_status !=
                    managed_job_state.ManagedJobStatus.PENDING):
                assert latest_task_id >= task_id
                if latest_task_id > task_id:
                    pass
                elif latest_task_id == task_id:
                    is_resume = True

            # STARTING means we should resume
            assert is_resume is True

    @pytest.mark.asyncio
    async def test_resume_when_recovering(self, mock_task):
        """Test that RECOVERING status triggers resume."""

        async def mock_get_latest(job_id):
            return (0, managed_job_state.ManagedJobStatus.RECOVERING)

        with patch('sky.jobs.state.get_latest_task_id_status_async',
                   side_effect=mock_get_latest):
            latest_task_id, last_task_prev_status = await mock_get_latest(
                job_id=1)
            task_id = 0

            is_resume = False
            if (latest_task_id is not None and last_task_prev_status !=
                    managed_job_state.ManagedJobStatus.PENDING):
                assert latest_task_id >= task_id
                if latest_task_id > task_id:
                    pass
                elif latest_task_id == task_id:
                    is_resume = True

            # RECOVERING means we should resume
            assert is_resume is True

    @pytest.mark.asyncio
    async def test_skip_launch_does_not_happen_for_single_task(self, mock_task):
        """Test that single task never has latest_task_id > task_id."""
        # For a single task job, task_id is always 0
        # latest_task_id can only be 0 or None
        # So the skip logic (latest_task_id > task_id) never applies
        task_id = 0

        # Simulate completed task - but for single task this means the job
        # finished successfully and wouldn't be resumed at all
        latest_task_id = 0
        last_task_prev_status = managed_job_state.ManagedJobStatus.SUCCEEDED

        should_skip = False
        is_resume = False
        if (latest_task_id is not None and last_task_prev_status !=
                managed_job_state.ManagedJobStatus.PENDING):
            if latest_task_id > task_id:
                should_skip = True
            elif latest_task_id == task_id:
                is_resume = True

        # For single task, skip never happens (task_id is always 0)
        assert should_skip is False
        # Terminal status still triggers resume logic path
        assert is_resume is True


class TestPipelineJobRecovery:
    """Tests for pipeline (sequential multi-task) job recovery.

    When a controller restarts during a pipeline job, ``_run_one_task``
    classifies each task from its OWN persisted status via the real
    ``_task_run_action`` helper -- NOT from the job's aggregate "latest
    non-terminal task" status. These tests drive that real helper directly,
    with per-task status combinations for a 3-task pipeline, mirroring the
    sequential loop in ``JobController.run()`` (stop at the first task whose
    action isn't SKIP).
    """

    def _actions_for_pipeline(
        self, task_statuses: List[Optional[managed_job_state.ManagedJobStatus]]
    ) -> Dict[int, _TaskRunAction]:
        """Classify a sequence of per-task statuses via the real helper.

        Mirrors the sequential loop in ``JobController.run()``: stop after
        the first task whose action isn't SKIP, since that's the task the
        controller will actually run next.
        """
        actions: Dict[int, _TaskRunAction] = {}
        for task_id, status in enumerate(task_statuses):
            action = _task_run_action(status)
            actions[task_id] = action
            if action != _TaskRunAction.SKIP:
                break
        return actions

    def test_resume_first_task_running(self):
        """First task (task_id=0) was RUNNING; later tasks still PENDING."""
        statuses = [
            managed_job_state.ManagedJobStatus.RUNNING,
            managed_job_state.ManagedJobStatus.PENDING,
            managed_job_state.ManagedJobStatus.PENDING,
        ]
        assert self._actions_for_pipeline(statuses) == {
            0: _TaskRunAction.RESUME
        }

    def test_resume_middle_task_running(self):
        """Task 0 SUCCEEDED, middle task (task_id=1) was RUNNING."""
        statuses = [
            managed_job_state.ManagedJobStatus.SUCCEEDED,
            managed_job_state.ManagedJobStatus.RUNNING,
            managed_job_state.ManagedJobStatus.PENDING,
        ]
        assert self._actions_for_pipeline(statuses) == {
            0: _TaskRunAction.SKIP,
            1: _TaskRunAction.RESUME,
        }

    def test_resume_last_task_running(self):
        """Tasks 0, 1 SUCCEEDED; last task (task_id=2) was RUNNING."""
        statuses = [
            managed_job_state.ManagedJobStatus.SUCCEEDED,
            managed_job_state.ManagedJobStatus.SUCCEEDED,
            managed_job_state.ManagedJobStatus.RUNNING,
        ]
        assert self._actions_for_pipeline(statuses) == {
            0: _TaskRunAction.SKIP,
            1: _TaskRunAction.SKIP,
            2: _TaskRunAction.RESUME,
        }

    def test_skip_completed_task_in_pipeline(self):
        """A task in any terminal state classifies as SKIP, regardless of
        its position in the pipeline."""
        for status in managed_job_state.ManagedJobStatus.terminal_statuses():
            assert _task_run_action(status) == _TaskRunAction.SKIP, status

    def test_fresh_launch_all_pending(self):
        """All tasks PENDING: only task 0 is reached, and it's a fresh
        launch."""
        statuses = [
            managed_job_state.ManagedJobStatus.PENDING,
            managed_job_state.ManagedJobStatus.PENDING,
            managed_job_state.ManagedJobStatus.PENDING,
        ]
        assert self._actions_for_pipeline(statuses) == {0: _TaskRunAction.FRESH}

    def test_resume_recovering_task(self):
        """Task 0 SUCCEEDED, task 1 was RECOVERING when the controller
        died."""
        statuses = [
            managed_job_state.ManagedJobStatus.SUCCEEDED,
            managed_job_state.ManagedJobStatus.RECOVERING,
            managed_job_state.ManagedJobStatus.PENDING,
        ]
        assert self._actions_for_pipeline(statuses) == {
            0: _TaskRunAction.SKIP,
            1: _TaskRunAction.RESUME,
        }

    def test_resume_starting_task(self):
        """Task 0 was STARTING when the controller died."""
        statuses = [
            managed_job_state.ManagedJobStatus.STARTING,
            managed_job_state.ManagedJobStatus.PENDING,
            managed_job_state.ManagedJobStatus.PENDING,
        ]
        assert self._actions_for_pipeline(statuses) == {
            0: _TaskRunAction.RESUME
        }

    def test_earlier_succeeded_later_pending_is_skip_not_fresh(self):
        """Regression: an earlier SUCCEEDED task must classify as SKIP even
        though a later task is still PENDING (which is what the job's
        aggregate "latest non-terminal task" status would report). Before
        this fix, the gate was keyed on that aggregate status, so it treated
        the finished earlier task as a fresh start and tried to re-issue
        STARTING for it.
        """
        task0_status = managed_job_state.ManagedJobStatus.SUCCEEDED
        task1_status = managed_job_state.ManagedJobStatus.PENDING
        assert _task_run_action(task0_status) == _TaskRunAction.SKIP
        assert _task_run_action(task1_status) == _TaskRunAction.FRESH

    def test_task_run_action_none_status_is_fresh(self):
        """A task with no persisted status yet (None) is a fresh start."""
        assert _task_run_action(None) == _TaskRunAction.FRESH

    @pytest.mark.parametrize('status', list(managed_job_state.ManagedJobStatus))
    def test_task_run_action_covers_every_status(
            self, status: managed_job_state.ManagedJobStatus):
        """Table-driven: every ManagedJobStatus member must land in exactly
        the expected bucket, so a newly added status can't silently fall
        into the wrong one.
        """
        action = _task_run_action(status)
        if status.is_terminal():
            assert action == _TaskRunAction.SKIP, status
        elif status == managed_job_state.ManagedJobStatus.PENDING:
            assert action == _TaskRunAction.FRESH, status
        else:
            assert action == _TaskRunAction.RESUME, status


@pytest.fixture
def _mock_managed_jobs_db_conn(tmp_path, monkeypatch):
    """Create a temporary SQLite DB for managed jobs state and monkeypatch
    the module-level engines used by ``sky.jobs.state``.

    Copied from the fixture of the same name in test_jobs_state.py, so that
    tests here can exercise the real ``sky.jobs.state`` read/write path
    instead of mocking it.
    """
    db_path = tmp_path / 'managed_jobs_testing.db'
    engine = create_engine(f'sqlite:///{db_path}')
    async_engine = create_async_engine(f'sqlite+aiosqlite:///{db_path}',
                                       connect_args={'timeout': 30})

    # Monkeypatch Alembic DB lock to a workspace path to avoid writing to
    # ~/.sky
    @contextlib.contextmanager
    def _tmp_db_lock(_section: str):
        lock_path = tmp_path / f'.{_section}.lock'
        with filelock.FileLock(str(lock_path), timeout=10):
            yield

    monkeypatch.setattr(managed_job_state.migration_utils, 'db_lock',
                        _tmp_db_lock)

    # Monkeypatch module-level engines used by state.
    monkeypatch.setattr(managed_job_state._db_manager, '_engine', engine)
    monkeypatch.setattr(managed_job_state._db_manager, '_engine_async',
                        async_engine)

    # Create schema.
    managed_job_state.create_table(engine)

    yield engine


@pytest.fixture
def _seed_pipeline_task0_succeeded_task1_pending(_mock_managed_jobs_db_conn):
    """Seed a real 2-task pipeline job: task 0 SUCCEEDED, task 1 PENDING.

    This is exactly the state a chain-DAG managed job is left in if the
    controller restarts right after the first task finishes but before the
    second task is picked up. Returns the seeded job_id.
    """

    async def mock_callback(status: str):
        del status  # unused

    async def create_job() -> int:
        job_id = managed_job_state.set_job_info_without_job_id(
            name='pipeline-job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user1')
        managed_job_state.set_pending(job_id,
                                      task_id=0,
                                      task_name='extract',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.set_pending(job_id,
                                      task_id=1,
                                      task_name='transform',
                                      resources_str='{}',
                                      metadata='{}')
        # Drive task 0 to SUCCEEDED through the real state transitions.
        await managed_job_state.set_starting_async(job_id, 0, 'run_0',
                                                   time.time(), '{}', {},
                                                   mock_callback)
        await managed_job_state.set_started_async(job_id, 0, time.time(),
                                                  mock_callback)
        await managed_job_state.set_succeeded_async(job_id, 0, time.time(),
                                                    mock_callback)
        # Task 1 is left PENDING (never started).
        return job_id

    return asyncio.run(create_job())


class TestPipelineRestartWithPendingLaterTask:
    """Regression test: a controller restart mid-pipeline must not re-run an
    already-SUCCEEDED earlier task just because a later task is still
    PENDING.

    Before the fix, ``_run_one_task``'s skip/resume gate was keyed on the
    job's aggregate "latest non-terminal task" status
    (``get_latest_task_id_status_async``). For [task0=SUCCEEDED,
    task1=PENDING] that aggregate status is PENDING, so the gate never took
    the "already executed -> skip" branch for task 0: the restarted
    controller treated task 0 as a fresh start and called
    ``set_starting_async`` on it. That update only matches rows that are
    still PENDING with a NULL ``end_at``, and task 0 already has ``end_at``
    set, so it silently updated zero rows and the controller raised
    ``exceptions.ManagedJobStatusError``. The subsequent FAILED_CONTROLLER
    write for task 0 is itself a no-op (``set_failed_async`` is also scoped
    to ``end_at IS NULL``, which task 0 no longer satisfies); what actually
    tears down the pipeline is ``run()``'s ``finally`` block, which sweeps
    every task with a NULL ``end_at`` to CANCELLED -- taking the
    still-PENDING task 1 down with it. Observed end state:
    ``{0: SUCCEEDED, 1: CANCELLED}``, job CANCELLED.

    These tests exercise the real ``JobController._run_one_task`` against a
    real (temp SQLite) state DB, so a regression here is caught by exercising
    production code end-to-end rather than a hand-rolled copy of the gate
    logic.
    """

    def _make_controller(self, job_id: int) -> JobController:
        """Build a JobController without running __init__ (which needs a
        live DB connection and DAG file on disk that this test doesn't set
        up).

        Sets the attributes the skip/resume gate touches before it returns
        early: `_job_id` (queried and logged), plus `_dag` and `_pool`.
        Also sets `_backend`, `starting`, `starting_lock`, and
        `starting_signal` -- these are only ever read by the PRE-FIX code
        path on its way to `set_starting_async` (see the anti-vacuity test
        below); fixed code never touches them because the gate returns
        before reaching that point.
        """
        controller = JobController.__new__(JobController)
        controller._job_id = job_id
        controller._dag = MagicMock()
        controller._pool = None
        controller._backend = MagicMock()
        controller._backend.run_timestamp = 'sky-2024-01-01-00-00-00-000000'
        controller.starting = set()
        controller.starting_lock = asyncio.Lock()
        controller.starting_signal = MagicMock()
        return controller

    @pytest.mark.asyncio
    async def test_succeeded_earlier_task_is_skipped_not_restarted(
            self, _seed_pipeline_task0_succeeded_task1_pending):
        """The regression: re-running task 0 must skip it (it already
        SUCCEEDED) instead of trying to relaunch it, and must never call
        ``set_starting_async`` for it.
        """
        job_id = _seed_pipeline_task0_succeeded_task1_pending
        controller = self._make_controller(job_id)
        task = MagicMock()
        task.name = 'extract'
        task.metadata = {}
        task.run = 'echo hi'
        task.envs = {constants.TASK_ID_ENV_VAR: 'test-task-id'}
        task.resources = None

        def _fail_if_called(*args, **kwargs):
            raise AssertionError(
                'set_starting_async must not be called for task 0: it '
                'already SUCCEEDED. This means the skip/resume gate '
                'regressed to keying off the aggregate "latest task" '
                'status instead of this task\'s own status.')

        # Only the PRE-FIX code path ever reaches these; on fixed code the
        # gate returns before any of them are used. They exist so a
        # regression fails loudly at set_starting_async rather than
        # incidentally on a missing mock attribute.
        with patch('sky.jobs.controller._add_k8s_annotations'), \
             patch('sky.jobs.controller._build_task_specs'), \
             patch('sky.jobs.recovery_strategy.StrategyExecutor.make'), \
             patch('sky.jobs.state.get_file_mounts_blob_id',
                   return_value=None), \
             patch('sky.jobs.state.set_starting_async',
                   side_effect=_fail_if_called):
            result = await controller._run_one_task(0, task)

        # Task 0 already succeeded, so skipping it should propagate success.
        assert result is True

        # The DB must be untouched by this call: task 0 still SUCCEEDED,
        # task 1 still PENDING.
        task0_status = await (
            managed_job_state.get_job_status_with_task_id_async(job_id=job_id,
                                                                task_id=0))
        task1_status = await (
            managed_job_state.get_job_status_with_task_id_async(job_id=job_id,
                                                                task_id=1))
        assert task0_status == managed_job_state.ManagedJobStatus.SUCCEEDED
        assert task1_status == managed_job_state.ManagedJobStatus.PENDING

    @pytest.mark.asyncio
    async def test_pending_later_task_classifies_as_fresh(
            self, _seed_pipeline_task0_succeeded_task1_pending):
        """Task 1 (still PENDING) must classify as FRESH, so once task 0 is
        skipped, ``JobController.run()``'s sequential loop proceeds to
        launch task 1 fresh -- not treat it as already running, and not loop
        back to task 0.
        """
        job_id = _seed_pipeline_task0_succeeded_task1_pending
        task1_status = await (
            managed_job_state.get_job_status_with_task_id_async(job_id=job_id,
                                                                task_id=1))
        assert task1_status == managed_job_state.ManagedJobStatus.PENDING
        assert _task_run_action(task1_status) == _TaskRunAction.FRESH


class TestJobGroupRecovery:
    """Tests for JobGroup recovery during controller rolling upgrade.

    When a controller restarts (e.g., during rolling upgrade), it needs to
    correctly recover job groups based on each task's individual state:
    - None/PENDING: fresh launch
    - Terminal (SUCCEEDED/FAILED/etc.): skip (already done)
    - RUNNING: resume monitoring without forced recovery
    - Other non-terminal (STARTING/RECOVERING): resume with forced recovery
    - CANCELLING: raise CancelledError
    """

    @pytest.fixture
    def mock_task(self):
        """Create a mock task."""
        task = MagicMock()
        task.name = 'test-task'
        task.envs = {}
        return task

    @pytest.fixture
    def mock_dag(self, mock_task):
        """Create a mock DAG with multiple tasks."""
        dag = MagicMock()
        dag.name = 'test-job-group'
        # Create 3 tasks for testing different scenarios
        tasks = []
        for i in range(3):
            t = MagicMock()
            t.name = f'task-{i}'
            t.envs = {}
            tasks.append(t)
        dag.tasks = tasks
        return dag

    @pytest.mark.asyncio
    async def test_resume_with_mixed_task_states(self, mock_dag):
        """Test resume when tasks are in different states.

        Scenario:
        - Task 0: SUCCEEDED (terminal) - should be skipped
        - Task 1: RUNNING - should resume monitoring without forced recovery
        - Task 2: STARTING - should resume with forced recovery
        """

        # Mock the state queries to return different statuses for each task
        async def mock_get_status(job_id, task_id):
            statuses = {
                0: managed_job_state.ManagedJobStatus.SUCCEEDED,
                1: managed_job_state.ManagedJobStatus.RUNNING,
                2: managed_job_state.ManagedJobStatus.STARTING,
            }
            return statuses.get(task_id)

        with patch('sky.jobs.state.get_job_status_with_task_id_async',
                   side_effect=mock_get_status):
            # Simulate the resume logic from _run_job_group
            task_resume_info: Dict[int, Tuple[
                Optional[managed_job_state.ManagedJobStatus], bool]] = {}

            for task_id, task in enumerate(mock_dag.tasks):
                task_status = await mock_get_status(job_id=1, task_id=task_id)

                if task_status is None or task_status == (
                        managed_job_state.ManagedJobStatus.PENDING):
                    task_resume_info[task_id] = (None, False)
                elif task_status.is_terminal():
                    task_resume_info[task_id] = (task_status, False)
                elif task_status == managed_job_state.ManagedJobStatus.CANCELLING:
                    raise asyncio.CancelledError()
                elif task_status == managed_job_state.ManagedJobStatus.RUNNING:
                    task_resume_info[task_id] = (task_status, False)
                else:
                    # Non-terminal, non-RUNNING state - force recovery
                    task_resume_info[task_id] = (task_status, True)

            # Verify results
            # Task 0: SUCCEEDED - should be (SUCCEEDED, False) - skip
            assert task_resume_info[0] == (
                managed_job_state.ManagedJobStatus.SUCCEEDED, False)

            # Task 1: RUNNING - should be (RUNNING, False) - resume without forced recovery
            assert task_resume_info[1] == (
                managed_job_state.ManagedJobStatus.RUNNING, False)

            # Task 2: STARTING - should be (STARTING, True) - force recovery
            assert task_resume_info[2] == (
                managed_job_state.ManagedJobStatus.STARTING, True)

    @pytest.mark.asyncio
    async def test_resume_all_pending_is_fresh_launch(self, mock_dag):
        """Test that all PENDING tasks result in fresh launch (no resume)."""

        async def mock_get_status(job_id, task_id):
            return managed_job_state.ManagedJobStatus.PENDING

        with patch('sky.jobs.state.get_job_status_with_task_id_async',
                   side_effect=mock_get_status):
            task_resume_info: Dict[int, Tuple[
                Optional[managed_job_state.ManagedJobStatus], bool]] = {}

            for task_id, task in enumerate(mock_dag.tasks):
                task_status = await mock_get_status(job_id=1, task_id=task_id)

                if task_status is None or task_status == (
                        managed_job_state.ManagedJobStatus.PENDING):
                    task_resume_info[task_id] = (None, False)
                elif task_status.is_terminal():
                    task_resume_info[task_id] = (task_status, False)
                elif task_status == managed_job_state.ManagedJobStatus.RUNNING:
                    task_resume_info[task_id] = (task_status, False)
                else:
                    task_resume_info[task_id] = (task_status, True)

            # All tasks should be (None, False) - fresh launch
            for task_id in range(len(mock_dag.tasks)):
                assert task_resume_info[task_id] == (None, False)

    @pytest.mark.asyncio
    async def test_resume_all_terminal_returns_early(self, mock_dag):
        """Test that all terminal tasks result in early return."""

        async def mock_get_status(job_id, task_id):
            # All tasks succeeded
            return managed_job_state.ManagedJobStatus.SUCCEEDED

        with patch('sky.jobs.state.get_job_status_with_task_id_async',
                   side_effect=mock_get_status):
            task_resume_info: Dict[int, Tuple[
                Optional[managed_job_state.ManagedJobStatus], bool]] = {}

            for task_id, task in enumerate(mock_dag.tasks):
                task_status = await mock_get_status(job_id=1, task_id=task_id)

                if task_status is None or task_status == (
                        managed_job_state.ManagedJobStatus.PENDING):
                    task_resume_info[task_id] = (None, False)
                elif task_status.is_terminal():
                    task_resume_info[task_id] = (task_status, False)
                elif task_status == managed_job_state.ManagedJobStatus.RUNNING:
                    task_resume_info[task_id] = (task_status, False)
                else:
                    task_resume_info[task_id] = (task_status, True)

            # Check if all tasks are terminal
            all_terminal = all(status is not None and status.is_terminal()
                               for status, _ in task_resume_info.values())

            assert all_terminal is True

            # All succeeded
            all_succeeded = all(
                status == managed_job_state.ManagedJobStatus.SUCCEEDED
                for status, _ in task_resume_info.values())
            assert all_succeeded is True

    @pytest.mark.asyncio
    async def test_resume_cancelling_raises_cancelled_error(self, mock_dag):
        """Test that CANCELLING status raises CancelledError."""

        async def mock_get_status(job_id, task_id):
            if task_id == 1:
                return managed_job_state.ManagedJobStatus.CANCELLING
            return managed_job_state.ManagedJobStatus.RUNNING

        with patch('sky.jobs.state.get_job_status_with_task_id_async',
                   side_effect=mock_get_status):
            with pytest.raises(asyncio.CancelledError):
                for task_id, task in enumerate(mock_dag.tasks):
                    task_status = await mock_get_status(job_id=1,
                                                        task_id=task_id)

                    if task_status is None or task_status == (
                            managed_job_state.ManagedJobStatus.PENDING):
                        pass
                    elif task_status.is_terminal():
                        pass
                    elif task_status == managed_job_state.ManagedJobStatus.CANCELLING:
                        raise asyncio.CancelledError()

    @pytest.mark.asyncio
    async def test_resume_recovering_state_forces_recovery(self, mock_dag):
        """Test that RECOVERING status triggers forced recovery."""

        async def mock_get_status(job_id, task_id):
            return managed_job_state.ManagedJobStatus.RECOVERING

        with patch('sky.jobs.state.get_job_status_with_task_id_async',
                   side_effect=mock_get_status):
            task_resume_info: Dict[int, Tuple[
                Optional[managed_job_state.ManagedJobStatus], bool]] = {}

            for task_id, task in enumerate(mock_dag.tasks):
                task_status = await mock_get_status(job_id=1, task_id=task_id)

                if task_status is None or task_status == (
                        managed_job_state.ManagedJobStatus.PENDING):
                    task_resume_info[task_id] = (None, False)
                elif task_status.is_terminal():
                    task_resume_info[task_id] = (task_status, False)
                elif task_status == managed_job_state.ManagedJobStatus.RUNNING:
                    task_resume_info[task_id] = (task_status, False)
                else:
                    # RECOVERING is non-terminal, non-RUNNING - force recovery
                    task_resume_info[task_id] = (task_status, True)

            # All tasks should have force_transit_to_recovering=True
            for task_id in range(len(mock_dag.tasks)):
                status, force_recovery = task_resume_info[task_id]
                assert status == managed_job_state.ManagedJobStatus.RECOVERING
                assert force_recovery is True

    @pytest.mark.asyncio
    async def test_tasks_to_launch_excludes_non_pending(self, mock_dag):
        """Test that only PENDING/None tasks are included in launch list."""
        # Simulate the logic from _run_job_group
        task_resume_info = {
            0: (managed_job_state.ManagedJobStatus.SUCCEEDED, False
               ),  # Terminal
            1: (managed_job_state.ManagedJobStatus.RUNNING, False),  # Running
            2: (None, False),  # Fresh launch
        }

        tasks_to_launch: List[int] = []
        for task_id in range(len(mock_dag.tasks)):
            task_status, _ = task_resume_info[task_id]
            needs_launch = (task_status is None or task_status
                            == managed_job_state.ManagedJobStatus.PENDING)
            if needs_launch:
                tasks_to_launch.append(task_id)

        # Only task 2 should be launched
        assert tasks_to_launch == [2]

    @pytest.mark.asyncio
    async def test_terminal_tasks_skipped_in_monitoring(self, mock_dag):
        """Test that terminal tasks are skipped during monitoring phase."""
        task_resume_info = {
            0: (managed_job_state.ManagedJobStatus.SUCCEEDED, False),  # Skip
            1: (managed_job_state.ManagedJobStatus.FAILED, False),  # Skip
            2: (managed_job_state.ManagedJobStatus.RUNNING, False),  # Monitor
        }

        monitor_task_ids: List[int] = []
        for task_id in range(len(mock_dag.tasks)):
            task_status, force_recovery = task_resume_info[task_id]
            if task_status is not None and task_status.is_terminal():
                continue  # Skip terminal tasks
            monitor_task_ids.append(task_id)

        # Only task 2 should be monitored
        assert monitor_task_ids == [2]

    @pytest.mark.asyncio
    async def test_mixed_terminal_results_check(self, mock_dag):
        """Test result checking with mix of terminal and monitored tasks."""
        task_resume_info = {
            0: (managed_job_state.ManagedJobStatus.SUCCEEDED, False),
            1: (managed_job_state.ManagedJobStatus.FAILED, False),
            2: (managed_job_state.ManagedJobStatus.RUNNING, False),
        }

        # Simulate monitoring results (only task 2 was monitored)
        monitor_task_ids = [2]
        results = [True]  # Task 2 succeeded

        # Check results logic from _run_job_group
        all_succeeded = True
        for task_id in range(len(mock_dag.tasks)):
            task_status, _ = task_resume_info[task_id]
            if task_status is not None and task_status.is_terminal():
                # Terminal task - check if it succeeded
                if task_status != managed_job_state.ManagedJobStatus.SUCCEEDED:
                    all_succeeded = False
                continue

            # Find the result for this monitored task
            result_idx = monitor_task_ids.index(task_id)
            result = results[result_idx]
            if not result:
                all_succeeded = False

        # Task 1 FAILED, so overall should be False
        assert all_succeeded is False


class TestTaskCleanup:
    """Tests for file mount cleanup in ControllerManager._cleanup().

    The cleanup code in task_cleanup() deletes local file mounts after a
    managed job completes. This includes two-hop file mounts under
    ~/.sky/tmp/controller/{run_id}/. Cloud URL file mounts are skipped.

    Previously, cleanup was incorrectly skipped in consolidation mode,
    causing ~/.sky/tmp/controller/ to grow unbounded.
    """

    @pytest.fixture
    def cleanup_patches(self):
        """Patch all _cleanup() dependencies except file mount cleanup.

        task_cleanup() does three things:
        1. Cluster termination (mocked)
        2. Storage teardown (mocked)
        3. File mount cleanup (tested)
        """
        patches = {
            'ha_recovery': patch(
                'sky.jobs.state.remove_ha_recovery_script_async',
                new_callable=AsyncMock),
            'terminate': patch('sky.jobs.utils.terminate_cluster'),
            'gen_name': patch(
                'sky.jobs.utils.generate_managed_job_cluster_name',
                return_value='test-cluster'),
            'status': patch('sky.core.status', return_value=[]),
            # File-mount cleanup is gated on NOT consolidation mode; pin
            # it so the test does not depend on the local ~/.sky config
            # (a configured API server endpoint flips it to True).
            'consolidation': patch('sky.jobs.utils.is_consolidation_mode',
                                   return_value=False),
            'backend': patch('sky.backends.cloud_vm_ray_backend.'
                             'CloudVmRayBackend'),
        }
        mocks = {}
        for name, p in patches.items():
            mocks[name] = p.start()
        yield mocks
        for p in patches.values():
            p.stop()

    def _make_task(self, file_mounts=None):
        task = MagicMock()
        task.name = 'test-task'
        task.file_mounts = file_mounts
        task.storage_mounts = {}
        return task

    @pytest.mark.asyncio
    async def test_local_dir_mounts_cleaned_up(self, tmp_path, cleanup_patches):
        """Local directory file mounts should be deleted."""
        # Simulate two-hop mount dirs: ~/.sky/tmp/controller/{run_id}/{N}
        mount_0 = tmp_path / 'run_id' / '0'
        mount_0.mkdir(parents=True)
        (mount_0 / 'data.txt').write_text('test data')
        mount_1 = tmp_path / 'run_id' / '1'
        mount_1.mkdir(parents=True)
        (mount_1 / 'config.yaml').write_text('key: value')

        task = self._make_task(file_mounts={
            '/data': str(mount_0),
            '/config': str(mount_1),
        })
        dag = MagicMock()
        dag.tasks = [task]

        from sky.jobs.controller import ControllerManager
        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag', return_value=dag):
            await manager._cleanup(job_id=1)

        assert not mount_0.exists(), 'mount_0 should be cleaned up'
        assert not mount_1.exists(), 'mount_1 should be cleaned up'

    @pytest.mark.asyncio
    async def test_dag_lookup_leaves_the_loop(self, cleanup_patches):
        """_get_dag reads the DB; _cleanup must call it off the loop."""
        loop_thread = threading.get_ident()
        dag = MagicMock()
        dag.tasks = []
        seen_threads = []

        def get_dag(job_id):
            del job_id
            seen_threads.append(threading.get_ident())
            return dag

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag', side_effect=get_dag):
            await manager._cleanup(job_id=1)

        assert seen_threads and loop_thread not in seen_threads

    @pytest.mark.asyncio
    async def test_record_gone_falls_back_to_the_loaded_dag(
            self, cleanup_patches):
        """With the job's record gone, the stored YAML cannot be read; the
        cluster named by the DAG loaded at controller start is still torn
        down instead of leaked."""
        task = self._make_task()
        task.metadata = {}
        dag = MagicMock()
        dag.tasks = [task]

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag',
                   side_effect=RuntimeError('DAG YAML content is unavailable')):
            await manager._cleanup(job_id=1, fallback_dag=dag)

        cleanup_patches['terminate'].assert_called_once()
        assert cleanup_patches['terminate'].call_args.args[0] == 'test-cluster'

    @pytest.mark.asyncio
    async def test_storage_teardown_retries_a_transient_error(
            self, cleanup_patches):
        """A storage delete that fails briefly (e.g. the credential fetch
        timing out) is retried, so the finished job is not failed for it."""
        teardown = (
            cleanup_patches['backend'].return_value.teardown_ephemeral_storage)
        teardown.side_effect = [
            exceptions.StorageBucketDeleteError('Read timeout'),
            exceptions.StorageBucketDeleteError('Read timeout'),
            None,
        ]
        task = self._make_task()
        task.metadata = {}
        dag = MagicMock()
        dag.tasks = [task]

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag', return_value=dag), \
                patch('sky.utils.common_utils.time.sleep') as sleep:
            await manager._cleanup(job_id=1)

        assert teardown.call_count == 3
        assert sleep.call_count == 2

    @pytest.mark.asyncio
    async def test_storage_teardown_fails_after_its_attempts(
            self, cleanup_patches):
        """A storage delete that keeps failing still fails the cleanup."""
        teardown = (
            cleanup_patches['backend'].return_value.teardown_ephemeral_storage)
        teardown.side_effect = exceptions.StorageBucketDeleteError(
            'AccessDenied')
        task = self._make_task()
        task.metadata = {}
        dag = MagicMock()
        dag.tasks = [task]

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag', return_value=dag), \
                patch('sky.utils.common_utils.time.sleep'), \
                pytest.raises(exceptions.StorageBucketDeleteError):
            await manager._cleanup(job_id=1)

        assert (
            teardown.call_count == controller_module._STORAGE_TEARDOWN_ATTEMPTS)

    @pytest.mark.asyncio
    async def test_one_unconstructable_mount_does_not_stop_the_rest(
            self, cleanup_patches):
        """Each non-persistent mount is constructed on its own: one that
        raises does not keep the next from being constructed for teardown."""
        refused = MagicMock(persistent=False)
        refused.construct.side_effect = exceptions.StorageWorkspaceError('no')
        mine = MagicMock(persistent=False)
        kept = MagicMock(persistent=True)
        task = self._make_task()
        task.metadata = {}
        task.storage_mounts = {'/a': refused, '/b': mine, '/c': kept}
        dag = MagicMock()
        dag.tasks = [task]

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag', return_value=dag):
            await manager._cleanup(job_id=1)

        mine.construct.assert_called_once_with()
        kept.construct.assert_not_called()
        (cleanup_patches['backend'].return_value.teardown_ephemeral_storage.
         assert_called_once_with(task))

    @pytest.mark.asyncio
    async def test_record_gone_pool_job_cancels_the_known_submission(
            self, cleanup_patches):
        """A pool job's worker and pool-side job ID live in the missing
        record too; the controller's in-memory copy stands in for them."""
        task = self._make_task()
        task.metadata = {}
        dag = MagicMock()
        dag.tasks = [task]

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag',
                   side_effect=RuntimeError('DAG YAML content is unavailable')), \
             patch('sky.jobs.state.get_pool_submit_info',
                   return_value=(None, None)), \
             patch('sky.core.cancel') as cancel:
            await manager._cleanup(job_id=1,
                                   pool='p',
                                   fallback_dag=dag,
                                   fallback_pool_submission=('worker-1', 7))

        cancel.assert_called_once()
        assert cancel.call_args.kwargs['cluster_name'] == 'worker-1'
        assert cancel.call_args.kwargs['job_ids'] == [7]

    @pytest.mark.asyncio
    async def test_record_gone_pool_job_unknown_submission_is_a_failure(
            self, cleanup_patches):
        """With neither the record nor an in-memory submission, cleanup
        must not report a pool-side job it could not find as cancelled."""
        task = self._make_task()
        task.metadata = {}
        dag = MagicMock()
        dag.tasks = [task]

        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag',
                   side_effect=RuntimeError('DAG YAML content is unavailable')), \
             patch('sky.jobs.state.get_pool_submit_info',
                   return_value=(None, None)), \
             patch('sky.core.cancel') as cancel:
            with pytest.raises(RuntimeError, match='pool submission'):
                await manager._cleanup(job_id=1, pool='p', fallback_dag=dag)

        cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_record_gone_without_fallback_still_raises(
            self, cleanup_patches):
        manager = ControllerManager('test-uuid')
        with patch('sky.jobs.controller._get_dag',
                   side_effect=RuntimeError('DAG YAML content is unavailable')):
            with pytest.raises(RuntimeError):
                await manager._cleanup(job_id=1)

        cleanup_patches['terminate'].assert_not_called()


def _resumed_pool_task(monkeypatch, task_status, submit_info):
    """A pool JobController whose task 0 resumes with the given state.

    The executor's launch() records a submission on worker-1 (job ID 7).
    Returns (controller, task, executor, state mocks).
    """
    jc = JobController.__new__(JobController)
    jc._job_id = 1
    jc._dag = MagicMock()
    jc._pool = 'p'
    jc._backend = MagicMock()
    jc._backend.run_timestamp = 'sky-2026-01-01-00-00-00-000000'
    jc.starting = set()
    jc.starting_lock = asyncio.Lock()
    jc.starting_signal = MagicMock()
    task = MagicMock()
    task.name = 'task0'
    task.metadata = {}
    task.run = 'echo hi'
    task.envs = {constants.TASK_ID_ENV_VAR: 'tid'}
    task.resources = None
    executor = MagicMock()
    executor.cluster_name = None
    executor.job_id_on_pool_cluster = None
    executor.on_resume = AsyncMock()
    executor.monitor_task = AsyncMock(return_value=None)
    jc._monitor_one_task = AsyncMock(return_value=True)

    submit_infos = [submit_info]

    async def launch():
        submit_infos[0] = ('worker-1', 7)
        return 123.0

    executor.launch = AsyncMock(side_effect=launch)

    mjs = 'sky.jobs.controller.managed_job_state'
    state = {
        'set_restarting_async': AsyncMock(),
        'set_starting_async': AsyncMock(),
        'set_started_async': AsyncMock(),
    }
    for name, mock in state.items():
        monkeypatch.setattr(f'{mjs}.{name}', mock)
    monkeypatch.setattr(f'{mjs}.get_job_status_with_task_id_async',
                        AsyncMock(return_value=task_status))
    monkeypatch.setattr(f'{mjs}.get_pool_submit_info_async',
                        AsyncMock(side_effect=lambda job_id: submit_infos[0]))
    monkeypatch.setattr(f'{mjs}.has_open_emergency_episode_async',
                        AsyncMock(return_value=False))
    monkeypatch.setattr(f'{mjs}.get_file_mounts_blob_id', lambda job_id: None)
    monkeypatch.setattr('sky.jobs.controller._add_k8s_annotations',
                        lambda task, job_id: None)
    monkeypatch.setattr(
        'sky.jobs.controller.recovery_strategy.StrategyExecutor.make',
        MagicMock(return_value=executor))
    monkeypatch.setattr(
        'sky.jobs.controller.managed_job_utils.event_callback_func',
        MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        'sky.jobs.controller.usage_lib.messages.usage.update_task_id',
        lambda *args, **kwargs: None)
    return jc, task, executor, state


class TestPoolSubmissionKeptInMemory:
    """A resumed pool task's executor carries the persisted submission, so
    cleanup can still cancel it if the job's record goes away."""

    @pytest.mark.asyncio
    async def test_resume_copies_the_submission_into_the_executor(
            self, monkeypatch):
        jc, task, executor, _ = _resumed_pool_task(
            monkeypatch, managed_job_state.ManagedJobStatus.RUNNING,
            ('worker-1', 7))

        assert await jc._run_one_task(0, task) is True

        assert executor.cluster_name == 'worker-1'
        assert executor.job_id_on_pool_cluster == 7
        assert jc.pool_submission == ('worker-1', 7)


class TestPoolTaskResumedBeforeWorker:
    """A pool task whose controller stopped while it waited for a worker is
    launched again on resume instead of recovered."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('task_status', [
        managed_job_state.ManagedJobStatus.STARTING,
        managed_job_state.ManagedJobStatus.RECOVERING,
    ])
    async def test_no_worker_launches_again(self, monkeypatch, task_status):
        jc, task, executor, state = _resumed_pool_task(monkeypatch, task_status,
                                                       (None, None))

        assert await jc._run_one_task(0, task) is True

        state['set_restarting_async'].assert_awaited_once_with(1,
                                                               0,
                                                               recovering=False)
        state['set_starting_async'].assert_not_awaited()
        executor.launch.assert_awaited_once()
        state['set_started_async'].assert_awaited_once()
        assert state['set_started_async'].await_args.kwargs[
            'start_time'] == 123.0
        executor.on_resume.assert_not_awaited()
        monitor_kwargs = executor.monitor_task.await_args.kwargs
        assert monitor_kwargs['cluster_name'] == 'worker-1'
        assert monitor_kwargs['job_id_on_pool_cluster'] == 7
        assert monitor_kwargs['force_transit_to_recovering'] is False

    @pytest.mark.asyncio
    async def test_with_worker_is_recovered(self, monkeypatch):
        jc, task, executor, state = _resumed_pool_task(
            monkeypatch, managed_job_state.ManagedJobStatus.STARTING,
            ('worker-1', None))

        assert await jc._run_one_task(0, task) is True

        state['set_restarting_async'].assert_not_awaited()
        executor.launch.assert_not_awaited()
        state['set_started_async'].assert_not_awaited()
        executor.on_resume.assert_awaited_once_with('worker-1')
        monitor_kwargs = executor.monitor_task.await_args.kwargs
        assert monitor_kwargs['cluster_name'] == 'worker-1'
        assert monitor_kwargs['force_transit_to_recovering'] is True

    @pytest.mark.asyncio
    async def test_cancelling_without_worker_is_cancelled(self, monkeypatch):
        jc, task, executor, state = _resumed_pool_task(
            monkeypatch, managed_job_state.ManagedJobStatus.CANCELLING,
            (None, None))

        with pytest.raises(asyncio.CancelledError):
            await jc._run_one_task(0, task)

        state['set_restarting_async'].assert_not_awaited()
        executor.launch.assert_not_awaited()


def _resumed_cluster_task(monkeypatch, task_status, resumed_at):
    """A (non-pool) JobController whose task 0 resumes with the given state.

    The executor's resume_launch() returns `resumed_at`.
    Returns (controller, task, executor, state mocks).
    """
    jc = JobController.__new__(JobController)
    jc._job_id = 1
    jc._dag = MagicMock()
    jc._pool = None
    jc._backend = MagicMock()
    jc._backend.run_timestamp = 'sky-2026-01-01-00-00-00-000000'
    jc.starting = set()
    jc.starting_lock = asyncio.Lock()
    jc.starting_signal = MagicMock()
    task = MagicMock()
    task.name = 'task0'
    task.metadata = {}
    task.run = 'echo hi'
    task.envs = {constants.TASK_ID_ENV_VAR: 'tid'}
    task.resources = None
    executor = MagicMock()
    executor.on_resume = AsyncMock()
    executor.monitor_task = AsyncMock(return_value=None)
    executor.launch = AsyncMock()
    executor.resume_launch = AsyncMock(return_value=resumed_at)
    jc._monitor_one_task = AsyncMock(return_value=True)

    mjs = 'sky.jobs.controller.managed_job_state'
    state = {
        'set_starting_async': AsyncMock(),
        'set_started_async': AsyncMock(),
        'set_recovered_async': AsyncMock(),
    }
    for name, mock in state.items():
        monkeypatch.setattr(f'{mjs}.{name}', mock)
    monkeypatch.setattr(f'{mjs}.get_job_status_with_task_id_async',
                        AsyncMock(return_value=task_status))
    monkeypatch.setattr(f'{mjs}.has_open_emergency_episode_async',
                        AsyncMock(return_value=False))
    monkeypatch.setattr(f'{mjs}.get_file_mounts_blob_id', lambda job_id: None)
    monkeypatch.setattr('sky.jobs.controller._add_k8s_annotations',
                        lambda task, job_id: None)
    monkeypatch.setattr(
        'sky.jobs.controller.recovery_strategy.StrategyExecutor.make',
        MagicMock(return_value=executor))
    monkeypatch.setattr(
        'sky.jobs.controller.managed_job_utils.event_callback_func',
        MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(
        'sky.jobs.controller.usage_lib.messages.usage.update_task_id',
        lambda *args, **kwargs: None)
    return jc, task, executor, state


class TestResumeContinuesLaunch:
    """A task resumed while STARTING or RECOVERING first tries to continue
    its launch, beside where a fresh task is launched; only if that does not
    apply is it force-recovered (cleanup first, then relaunch)."""

    @pytest.mark.asyncio
    async def test_starting_task_continues_launch_and_starts(self, monkeypatch):
        jc, task, executor, state = _resumed_cluster_task(
            monkeypatch, managed_job_state.ManagedJobStatus.STARTING, 55.0)

        assert await jc._run_one_task(0, task) is True

        executor.resume_launch.assert_awaited_once_with(recovery=False)
        executor.launch.assert_not_awaited()
        state['set_starting_async'].assert_not_awaited()
        state['set_started_async'].assert_awaited_once()
        assert state['set_started_async'].await_args.kwargs[
            'start_time'] == 55.0
        state['set_recovered_async'].assert_not_awaited()
        executor.on_resume.assert_awaited_once()
        monitor_kwargs = executor.monitor_task.await_args.kwargs
        assert monitor_kwargs['force_transit_to_recovering'] is False

    @pytest.mark.asyncio
    async def test_recovering_task_continues_launch_and_recovers(
            self, monkeypatch):
        jc, task, executor, state = _resumed_cluster_task(
            monkeypatch, managed_job_state.ManagedJobStatus.RECOVERING, 55.0)

        assert await jc._run_one_task(0, task) is True

        executor.resume_launch.assert_awaited_once_with(recovery=True)
        state['set_recovered_async'].assert_awaited_once()
        assert state['set_recovered_async'].await_args.kwargs[
            'recovered_time'] == 55.0
        state['set_started_async'].assert_not_awaited()
        executor.on_resume.assert_awaited_once()
        monitor_kwargs = executor.monitor_task.await_args.kwargs
        assert monitor_kwargs['force_transit_to_recovering'] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize('task_status', [
        managed_job_state.ManagedJobStatus.STARTING,
        managed_job_state.ManagedJobStatus.RECOVERING,
    ])
    async def test_nothing_to_continue_forces_recovery(self, monkeypatch,
                                                       task_status):
        jc, task, executor, state = _resumed_cluster_task(
            monkeypatch, task_status, None)

        assert await jc._run_one_task(0, task) is True

        executor.resume_launch.assert_awaited_once()
        state['set_started_async'].assert_not_awaited()
        state['set_recovered_async'].assert_not_awaited()
        monitor_kwargs = executor.monitor_task.await_args.kwargs
        assert monitor_kwargs['force_transit_to_recovering'] is True

    @pytest.mark.asyncio
    async def test_running_task_does_not_continue_a_launch(self, monkeypatch):
        jc, task, executor, _ = _resumed_cluster_task(
            monkeypatch, managed_job_state.ManagedJobStatus.RUNNING, 55.0)

        assert await jc._run_one_task(0, task) is True

        executor.resume_launch.assert_not_awaited()
        monitor_kwargs = executor.monitor_task.await_args.kwargs
        assert monitor_kwargs['force_transit_to_recovering'] is False


class TestDownloadLogsForCancelledJob:
    """Tests for ControllerManager._download_logs_for_cancelled_job.

    When a managed job is cancelled, we download logs before cluster cleanup
    so they remain accessible via `sky jobs logs`.
    """

    @pytest.fixture(autouse=True)
    def passthrough_to_thread(self):
        """Make asyncio.to_thread call the function directly."""

        async def _passthrough(func, *args, **kwargs):
            return func(*args, **kwargs)

        with patch('asyncio.to_thread', side_effect=_passthrough):
            yield

    def _make_manager(self):
        """Create a MagicMock manager with real helper methods bound."""
        manager = MagicMock(spec=ControllerManager)
        manager._download_logs_for_cancelled_job = (
            ControllerManager._download_logs_for_cancelled_job.__get__(
                manager, ControllerManager))
        manager._download_log_from_cluster = (
            ControllerManager._download_log_from_cluster.__get__(
                manager, ControllerManager))
        return manager

    @pytest.mark.asyncio
    async def test_non_pool_job_cluster_found(self):
        """Happy path: non-pool job finds cluster and downloads logs."""
        manager = self._make_manager()
        controller = MagicMock()
        job_id = 1
        task_id = 0

        mock_dag = MagicMock()
        mock_task = MagicMock()
        mock_task.name = 'test-job'
        mock_dag.tasks = [mock_task]

        mock_handle = MagicMock()

        with patch('sky.jobs.controller.managed_job_utils'
                   '.generate_managed_job_cluster_name',
                   return_value='sky-managed-1-test-job') as mock_gen_name, \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name',
                   return_value={'handle': mock_handle}) as mock_get_cl:

            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[task_id],
                dag=mock_dag,
                pool=None)

            mock_gen_name.assert_called_once_with('test-job', job_id)
            mock_get_cl.assert_called_once_with('sky-managed-1-test-job',
                                                include_user_info=False,
                                                summary_response=True)
            controller.download_log_and_stream.assert_called_once_with(
                task_id, mock_handle, None)

    @pytest.mark.asyncio
    async def test_pool_job_cluster_found(self):
        """Happy path: pool job gets cluster info from pool state."""
        manager = self._make_manager()
        controller = MagicMock()
        job_id = 2
        task_id = 0

        mock_dag = MagicMock()
        mock_handle = MagicMock()

        with patch('sky.jobs.controller.managed_job_state'
                   '.get_pool_submit_info_async',
                   return_value=('pool-cluster-1', 42)) as mock_pool_info, \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name',
                   return_value={'handle': mock_handle}):

            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[task_id],
                dag=mock_dag,
                pool='my-pool')

            mock_pool_info.assert_called_once_with(job_id)
            controller.download_log_and_stream.assert_called_once_with(
                task_id, mock_handle, 42)

    @pytest.mark.asyncio
    async def test_cluster_not_found_skips_download(self):
        """When the cluster has no record, log download is skipped."""
        manager = self._make_manager()
        controller = MagicMock()
        job_id = 3
        task_id = 0

        mock_dag = MagicMock()
        mock_task = MagicMock()
        mock_task.name = 'test-job'
        mock_dag.tasks = [mock_task]

        with patch('sky.jobs.controller.managed_job_utils'
                   '.generate_managed_job_cluster_name',
                   return_value='sky-managed-3-test-job'), \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name',
                   return_value=None):

            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[task_id],
                dag=mock_dag,
                pool=None)

            controller.download_log_and_stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_pool_returns_none_cluster_name_skips(self):
        """When pool submit info returns None cluster, download is skipped."""
        manager = self._make_manager()
        controller = MagicMock()
        job_id = 4
        task_id = 0

        mock_dag = MagicMock()

        with patch('sky.jobs.controller.managed_job_state'
                   '.get_pool_submit_info_async',
                   return_value=(None, None)) as mock_pool_info, \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name'
                   ) as mock_get_cl:

            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[task_id],
                dag=mock_dag,
                pool='my-pool')

            mock_pool_info.assert_called_once_with(job_id)
            mock_get_cl.assert_not_called()
            controller.download_log_and_stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_download_exception_caught_per_task(self):
        """Exceptions from download_log_and_stream are caught per-task.

        The method catches and logs exceptions for each task individually
        so that a failure for one task doesn't prevent downloading logs
        for other tasks.
        """
        manager = self._make_manager()
        controller = MagicMock()
        controller.download_log_and_stream.side_effect = RuntimeError(
            'download failed')
        job_id = 5
        task_id = 0

        mock_dag = MagicMock()
        mock_task = MagicMock()
        mock_task.name = 'test-job'
        mock_dag.tasks = [mock_task]

        mock_handle = MagicMock()

        with patch('sky.jobs.controller.managed_job_utils'
                   '.generate_managed_job_cluster_name',
                   return_value='sky-managed-5-test-job'), \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name',
                   return_value={'handle': mock_handle}):

            # Should NOT raise - exceptions are caught per-task
            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[task_id],
                dag=mock_dag,
                pool=None)

            controller.download_log_and_stream.assert_called_once_with(
                task_id, mock_handle, None)

    @pytest.mark.asyncio
    async def test_job_group_downloads_for_multiple_tasks(self):
        """Job group: downloads logs for all active tasks."""
        manager = self._make_manager()
        controller = MagicMock()
        job_id = 6

        mock_task_0 = MagicMock()
        mock_task_0.name = 'job-a'
        mock_task_1 = MagicMock()
        mock_task_1.name = 'job-b-done'
        mock_task_2 = MagicMock()
        mock_task_2.name = 'job-c'

        mock_dag = MagicMock()
        mock_dag.tasks = [mock_task_0, mock_task_1, mock_task_2]

        mock_handle_0 = MagicMock()
        mock_handle_2 = MagicMock()

        def get_cluster_side_effect(name, **kwargs):
            if 'job-a' in name:
                return {'handle': mock_handle_0}
            elif 'job-c' in name:
                return {'handle': mock_handle_2}
            return None

        with patch('sky.jobs.controller.managed_job_utils'
                   '.generate_managed_job_cluster_name',
                   side_effect=lambda name, jid: f'sky-managed-{jid}-{name}'
                   ), \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name',
                   side_effect=get_cluster_side_effect):

            # task 1 already succeeded, so only tasks 0 and 2 are active
            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[0, 2],
                dag=mock_dag,
                pool=None)

            assert controller.download_log_and_stream.call_count == 2
            controller.download_log_and_stream.assert_any_call(
                0, mock_handle_0, None)
            controller.download_log_and_stream.assert_any_call(
                2, mock_handle_2, None)

    @pytest.mark.asyncio
    async def test_per_task_exception_continues_to_next(self):
        """Exception downloading one task's logs doesn't block the next."""
        manager = self._make_manager()
        controller = MagicMock()
        job_id = 7

        mock_task_0 = MagicMock()
        mock_task_0.name = 'job-a'
        mock_task_1 = MagicMock()
        mock_task_1.name = 'job-b'

        mock_dag = MagicMock()
        mock_dag.tasks = [mock_task_0, mock_task_1]

        mock_handle_0 = MagicMock()
        mock_handle_1 = MagicMock()

        def get_cluster_side_effect(name, **kwargs):
            if 'job-a' in name:
                return {'handle': mock_handle_0}
            elif 'job-b' in name:
                return {'handle': mock_handle_1}
            return None

        # Task 0 fails, task 1 succeeds
        call_count = [0]

        def download_side_effect(task_id, handle, job_id_on_pool):
            call_count[0] += 1
            if task_id == 0:
                raise RuntimeError('download failed for task 0')

        controller.download_log_and_stream.side_effect = download_side_effect

        with patch('sky.jobs.controller.managed_job_utils'
                   '.generate_managed_job_cluster_name',
                   side_effect=lambda name, jid: f'sky-managed-{jid}-{name}'
                   ), \
             patch('sky.jobs.controller.global_user_state.get_cluster_from_name',
                   side_effect=get_cluster_side_effect):

            # Should NOT raise despite task 0 failing
            await ControllerManager._download_logs_for_cancelled_job(
                manager,
                controller,
                job_id,
                task_ids=[0, 1],
                dag=mock_dag,
                pool=None)

            # Both tasks should have been attempted
            assert controller.download_log_and_stream.call_count == 2
            controller.download_log_and_stream.assert_any_call(
                0, mock_handle_0, None)
            controller.download_log_and_stream.assert_any_call(
                1, mock_handle_1, None)


class TestDownloadLogsFromNamedCluster:
    """The SUCCEEDED and CANCELLED log downloads find the cluster by name.

    They must see every cluster that `terminate_cluster` sees. A lookup
    filtered by the workspaces the job's user can read (as
    `backend_utils.get_clusters` does) could miss a live cluster, skip the
    download, and then teardown deleted the cluster and its logs.
    """

    class _Handle:
        launched_resources = None

    @pytest.fixture
    def state_db(self, tmp_path, monkeypatch):
        """A fresh cluster state DB under tmp_path."""
        monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY, str(tmp_path))
        # The migration lock lives under ~/.sky/locks; give each test its own
        # so parallel test workers do not time out on a shared lock.
        monkeypatch.setenv('HOME', str(tmp_path))
        monkeypatch.setattr(
            global_user_state, '_db_manager',
            db_utils.DatabaseManager('state',
                                     global_user_state.create_table,
                                     post_init_fn=lambda _: global_user_state.
                                     _sqlite_supports_returning()))
        return global_user_state

    def _launch(self, state_db, name, workspace):
        with skypilot_config.local_active_workspace_ctx(workspace):
            state_db.add_or_update_cluster(cluster_name=name,
                                           cluster_handle=self._Handle(),
                                           requested_resources=set(),
                                           ready=True,
                                           is_managed=True)

    def test_finds_cluster_hidden_by_workspace_filter(self, state_db,
                                                      monkeypatch):
        """A cluster outside the readable workspaces still gets its logs."""
        self._launch(state_db, 'job-cluster', 'ws-team')
        # The job's user can only read 'default' in this process.
        monkeypatch.setattr(backend_utils.workspaces_core,
                            'get_accessible_workspace_names',
                            lambda **kwargs: {'default'})
        # The old, filtered lookup misses the live cluster...
        assert backend_utils.get_clusters(cluster_names=['job-cluster'],
                                          refresh=common.StatusRefreshMode.NONE,
                                          all_users=True,
                                          _include_is_managed=True) == []
        # ...and terminate_cluster's lookup still sees it.
        assert state_db.get_cluster_from_name('job-cluster') is not None

        seen = {}

        def _download(task_id, handle, job_id_on_cluster):
            seen['args'] = (task_id, handle, job_id_on_cluster)
            seen['workspace'] = skypilot_config.get_active_workspace()

        controller = MagicMock()
        controller.download_log_and_stream.side_effect = _download
        assert controller_module._download_logs_from_named_cluster(
            controller, 0, 'job-cluster', 5)
        task_id, handle, job_id_on_cluster = seen['args']
        assert (task_id, job_id_on_cluster) == (0, 5)
        assert isinstance(handle, self._Handle)
        # The download runs in the cluster's workspace, and the pin does
        # not leak past it.
        assert seen['workspace'] == 'ws-team'
        assert skypilot_config.get_active_workspace() == 'default'

    def test_missing_cluster_returns_false(self, state_db):
        controller = MagicMock()
        assert not controller_module._download_logs_from_named_cluster(
            controller, 0, 'no-such-cluster', None)
        controller.download_log_and_stream.assert_not_called()

    def test_workspace_pin_released_on_download_error(self, state_db):
        self._launch(state_db, 'job-cluster', 'ws-team')
        controller = MagicMock()
        controller.download_log_and_stream.side_effect = RuntimeError('boom')
        with pytest.raises(RuntimeError, match='boom'):
            controller_module._download_logs_from_named_cluster(
                controller, 0, 'job-cluster', None)
        assert skypilot_config.get_active_workspace() == 'default'

    @pytest.mark.asyncio
    async def test_cancelled_path_downloads_hidden_cluster(
            self, state_db, monkeypatch):
        """End to end through `_download_logs_for_cancelled_job`."""
        self._launch(state_db, 'sky-managed-9-train', 'ws-team')
        monkeypatch.setattr(backend_utils.workspaces_core,
                            'get_accessible_workspace_names',
                            lambda **kwargs: {'default'})
        manager = MagicMock(spec=ControllerManager)
        manager._download_log_from_cluster = (
            ControllerManager._download_log_from_cluster.__get__(
                manager, ControllerManager))
        controller = MagicMock()
        mock_task = MagicMock()
        mock_task.name = 'train'
        mock_dag = MagicMock()
        mock_dag.tasks = [mock_task]
        with patch(
                'sky.jobs.controller.managed_job_utils'
                '.generate_managed_job_cluster_name',
                return_value='sky-managed-9-train'):
            await ControllerManager._download_logs_for_cancelled_job(
                manager, controller, 9, task_ids=[0], dag=mock_dag, pool=None)
        controller.download_log_and_stream.assert_called_once()
        assert controller.download_log_and_stream.call_args.args[0] == 0


class TestDownloadLogAndStreamLoggingAgentGate:
    """download_log_and_stream skips the local copy only when logs are both
    forwarded externally AND readable back.

    The controller skips downloading a local copy only when a logging agent
    forwards the logs AND a log reader is registered to stream them back. If the
    store has no read-back path (no reader), it must keep the local copy so
    sky jobs logs can still serve a finished job.
    """

    def _make_controller(self):
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._backend = MagicMock()
        controller.download_log_and_stream = (
            JobController.download_log_and_stream.__get__(
                controller, JobController))
        return controller

    def _run(self, agent_configured, reader, undelivered_reason=None):
        controller = self._make_controller()
        handle = MagicMock()
        with patch('sky.jobs.utils.logs.is_logging_agent_configured',
                   return_value=agent_configured), \
             patch('sky.jobs.utils.logs.get_log_reader',
                   return_value=reader), \
             patch('sky.jobs.utils.LogDeliverySource.undelivered_reason',
                   return_value=undelivered_reason), \
             patch('sky.jobs.controller.managed_job_state') as mock_state, \
             patch('sky.jobs.controller.managed_job_runtime') as mock_runtime, \
             patch('sky.jobs.controller.controller_utils') as mock_cutils:
            mock_runtime.is_registered.return_value = False
            mock_cutils.download_and_stream_job_log.return_value = (
                '/tmp/run.log')
            controller.download_log_and_stream(0, handle, None)
            return mock_state, mock_runtime, mock_cutils

    def test_skips_download_when_agent_and_reader_configured(self):
        # Logs are forwarded and readable back -> skip the local copy.
        mock_state, mock_runtime, mock_cutils = self._run(agent_configured=True,
                                                          reader=MagicMock())
        mock_state.set_local_log_file.assert_not_called()
        mock_runtime.download_logs.assert_not_called()
        mock_cutils.download_and_stream_job_log.assert_not_called()

    def test_downloads_when_agent_but_no_reader(self):
        # Forwarded to a write-only store (no reader) -> keep the local copy so
        # sky jobs logs still works for a finished job.
        _, _, mock_cutils = self._run(agent_configured=True, reader=None)
        mock_cutils.download_and_stream_job_log.assert_called_once()

    def test_downloads_when_no_logging_agent(self):
        _, _, mock_cutils = self._run(agent_configured=False, reader=None)
        mock_cutils.download_and_stream_job_log.assert_called_once()

    def test_downloads_when_delivery_source_reports_undelivered(self):
        # Agent and reader are configured, but the component operating the
        # agent knows it never delivered this cluster's logs -> the local copy
        # is the only copy that will exist, so it must be kept.
        _, _, mock_cutils = self._run(
            agent_configured=True,
            reader=MagicMock(),
            undelivered_reason='logging agent was not deployed on the cluster')
        mock_cutils.download_and_stream_job_log.assert_called_once()

    def test_skips_download_when_delivery_source_confirms(self):
        # A registered source with no evidence against delivery must not
        # change the skip behavior.
        _, _, mock_cutils = self._run(agent_configured=True,
                                      reader=MagicMock(),
                                      undelivered_reason=None)
        mock_cutils.download_and_stream_job_log.assert_not_called()

    def test_no_delivery_source_registered_is_inert(self):
        # The compatibility property of the extension point: with nothing
        # registered, the check must not change behavior at all. Unlike the
        # cases above, this exercises the real LogDeliverySource rather than
        # patching its lookup, so a future default other than None is caught.
        assert not LogDeliverySource.is_registered()
        controller = self._make_controller()
        with patch('sky.jobs.utils.logs.is_logging_agent_configured',
                   return_value=True), \
             patch('sky.jobs.utils.logs.get_log_reader',
                   return_value=MagicMock()), \
             patch('sky.jobs.controller.managed_job_state') as mock_state, \
             patch('sky.jobs.controller.managed_job_runtime') as mock_runtime, \
             patch('sky.jobs.controller.controller_utils') as mock_cutils:
            mock_runtime.is_registered.return_value = False
            controller.download_log_and_stream(0, MagicMock(), None)
        mock_state.set_local_log_file.assert_not_called()
        mock_runtime.download_logs.assert_not_called()
        mock_cutils.download_and_stream_job_log.assert_not_called()


class TestDownloadLogAndStreamControllerLogCopy:
    """jobs.controller.stream_task_logs_to_controller_log gates the copy of
    the task log into the controller log; the download itself still runs."""

    def _run(self, config_value):
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._backend = MagicMock()
        controller.download_log_and_stream = (
            JobController.download_log_and_stream.__get__(
                controller, JobController))

        def get_nested(keys, default_value=None, **_):
            if keys == ('jobs', 'controller',
                        'stream_task_logs_to_controller_log'):
                return (default_value if config_value is None else config_value)
            return default_value

        with patch('sky.jobs.utils.logs.is_logging_agent_configured',
                   return_value=False), \
             patch('sky.jobs.controller.skypilot_config.get_nested',
                   side_effect=get_nested), \
             patch('sky.jobs.controller.managed_job_state'), \
             patch('sky.jobs.controller.managed_job_runtime') as mock_runtime, \
             patch('sky.jobs.controller.controller_utils') as mock_cutils:
            mock_runtime.is_registered.return_value = False
            mock_cutils.download_and_stream_job_log.return_value = (
                '/tmp/run.log')
            controller.download_log_and_stream(0, MagicMock(), None)
        return mock_cutils.download_and_stream_job_log

    def test_streams_by_default(self):
        download = self._run(config_value=None)
        download.assert_called_once()
        assert download.call_args.kwargs['stream_to_console'] is True

    def test_skips_stream_when_disabled(self):
        download = self._run(config_value=False)
        download.assert_called_once()
        assert download.call_args.kwargs['stream_to_console'] is False

    @pytest.mark.parametrize('config_value,expected', [
        (None, 'sky jobs logs --controller 42'),
        (True, 'sky jobs logs --controller 42'),
        (False, 'sky jobs logs 42'),
    ])
    def test_user_job_failure_reason_points_at_task_output(
            self, config_value, expected):
        # With the copy disabled the controller log holds no task output, so
        # a failed user job must point at the task log instead.
        with patch('sky.jobs.controller.skypilot_config.get_nested',
                   side_effect=lambda keys, default_value=None, **_:
                   (default_value if config_value is None else config_value)):
            reason = controller_module._user_job_failure_reason(42)
        assert reason == f'To see the details, run: {expected}'


class TestJobGroupResumeDoesNotReissueStarting:
    """Regression: a resumed JobGroup task must not be re-issued STARTING.

    On controller restart, ``_run_job_group`` resumes every non-terminal task.
    A task that was already past PENDING (STARTING/RUNNING/RECOVERING) must NOT
    have ``set_starting`` re-issued: ``set_starting`` only transitions
    PENDING->STARTING, so re-issuing it matches no rows and raises
    ``ManagedJobStatusError``, which the controller escalates to
    FAILED_CONTROLLER and tears the whole group down. The single-task path
    already guards this with ``if not is_resume``; the JobGroup path mirrors it
    via ``set_starting=needs_launch(task_id)``.
    """

    def _make_controller(self):
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._dag = MagicMock()
        task = MagicMock()
        task.name = 'job-a'
        task.envs = {}
        task.run = 'echo hi'
        task.resources = []
        controller._dag.tasks = [task]
        controller._backend = MagicMock()
        controller._backend.run_timestamp = 'run-ts'
        controller.starting = set()
        controller.starting_lock = MagicMock()
        controller.starting_signal = MagicMock()
        return controller, task

    async def _prepare(self, controller, task, set_starting):
        with patch('sky.jobs.controller.job_group_networking') as net, \
             patch('sky.jobs.controller.managed_job_utils') as utils, \
             patch('sky.jobs.controller.recovery_strategy') as recovery, \
             patch('sky.jobs.controller.managed_job_state') as state, \
             patch('sky.jobs.controller.backend_utils'), \
             patch('sky.jobs.controller._build_task_specs', return_value={}):
            net.generate_wait_for_networking_script.return_value = ''
            net.generate_inline_networking_setup_script.return_value = ''
            utils.generate_managed_job_cluster_name.return_value = 'job-a-1'
            recovery.StrategyExecutor.make.return_value = MagicMock()
            state.get_file_mounts_blob_id.return_value = None
            state.set_starting_async = AsyncMock()

            cluster_name, _ = await (
                JobController._prepare_job_group_task_for_launch(
                    controller, task, 0, 'group', [],
                    set_starting=set_starting))
            return cluster_name, state.set_starting_async

    @pytest.mark.asyncio
    async def test_resume_skips_set_starting(self):
        """set_starting=False (resumed task) must not call set_starting."""
        controller, task = self._make_controller()
        cluster_name, set_starting_async = await self._prepare(
            controller, task, set_starting=False)
        assert cluster_name == 'job-a-1'
        set_starting_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fresh_launch_sets_starting(self):
        """set_starting=True (fresh launch) must call set_starting."""
        controller, task = self._make_controller()
        _, set_starting_async = await self._prepare(controller,
                                                    task,
                                                    set_starting=True)
        set_starting_async.assert_awaited_once()


class _ReachedPhase3(Exception):
    pass


class TestJobGroupReleasesLaunchSlot:
    """A job group frees the launch slot start_job reserved once it started.

    Groups bypass scheduled_launch, so without an explicit release the slot
    stays in ``starting`` for the group's whole runtime and starves admission
    and other jobs' recovery launches on that controller process.
    """

    async def _run_until_phase3(self, task_status):
        jc = object.__new__(JobController)
        jc._job_id = 1
        jc._pool = None
        tasks = []
        for name in ('a', 'b'):
            task = MagicMock()
            task.name = name
            task.envs = {}
            tasks.append(task)
        jc._dag = MagicMock()
        jc._dag.name = 'group'
        jc._dag.tasks = tasks
        jc._dag.inter_connection_enabled.return_value = False
        # Job 2 holds its own slot, which must survive.
        jc.starting = {1, 2}
        jc.starting_lock = asyncio.Lock()
        jc.starting_signal = asyncio.Condition(jc.starting_lock)

        held_during_launch = []

        async def launch():
            held_during_launch.append(1 in jc.starting)

        executor = MagicMock()
        executor.launch = launch
        jc._prepare_job_group_task_for_launch = AsyncMock(
            side_effect=lambda task, *_, **__: (f'{task.name}-1', executor))
        jc._cleanup_job_group_clusters = AsyncMock()

        at_phase3 = {}

        def stop_at_phase3(*_):
            at_phase3['starting'] = set(jc.starting)
            raise _ReachedPhase3()

        with patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(controller_module.managed_job_state,
                          'get_job_status_with_task_id_async',
                          AsyncMock(return_value=task_status)), \
             patch.object(controller_module.managed_job_state,
                          'set_started_async', AsyncMock()), \
             patch.object(controller_module.managed_job_utils,
                          'event_callback_func'), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value=MagicMock()), \
             patch.object(controller_module.job_group_networking,
                          'dns_addresses_for_task',
                          side_effect=stop_at_phase3):
            with pytest.raises(_ReachedPhase3):
                await jc._run_job_group()
        return held_during_launch, at_phase3['starting']

    @pytest.mark.asyncio
    async def test_fresh_launch_releases_slot_after_start(self):
        held_during_launch, starting = await self._run_until_phase3(
            managed_job_state.ManagedJobStatus.PENDING)
        # The slot covers the group's own launches, then is released.
        assert held_during_launch == [True, True]
        assert starting == {2}

    @pytest.mark.asyncio
    async def test_resume_releases_slot(self):
        held_during_launch, starting = await self._run_until_phase3(
            managed_job_state.ManagedJobStatus.RUNNING)
        assert held_during_launch == []
        assert starting == {2}


class TestJobGroupMemberFailsPrecheck:
    """A member whose recovery hits a terminal precheck ends FAILED_PRECHECKS.

    The group only records a member's exception, so without this the member
    stays RECOVERING until the group cancels it.
    """

    @pytest.mark.asyncio
    async def test_member_marked_failed_prechecks(self):
        jc = object.__new__(JobController)
        jc._job_id = 1
        jc._update_failed_task_state = AsyncMock()
        error = exceptions.StorageSpecError('bad storage')
        executor = MagicMock()
        executor.monitor_task = AsyncMock(
            side_effect=exceptions.ProvisionPrechecksError(reasons=[error]))

        result = await jc._monitor_job_group_task(task_id=1,
                                                  task=MagicMock(),
                                                  cluster_name='b-1',
                                                  executor=executor,
                                                  job_group_name='group',
                                                  all_tasks_handles=[])

        assert result is False
        jc._update_failed_task_state.assert_awaited_once_with(
            1, managed_job_state.ManagedJobStatus.FAILED_PRECHECKS,
            common_utils.format_exception(error, use_bracket=True))


class TestRootJobIdEnvMarker:
    """SKYPILOT_ROOT_JOB_ID is set on every task of a job tree and on
    nothing else; the controller decides, not the task YAML."""

    def _load(self, job_id, is_job_group, root_job_id, user_envs=None):
        controller = MagicMock(spec=JobController)
        controller._job_id = job_id
        controller._backend = MagicMock()
        controller._backend.run_timestamp = 'sky-2026-09-11-00-00-00-000000'
        controller._rank = None
        task = MagicMock()
        task.name = 'task-a'
        task.envs = dict(user_envs or {})
        dag = MagicMock()
        dag.name = 'my-job'
        dag.tasks = [task]
        dag.is_job_group = MagicMock(return_value=is_job_group)
        own_row = MagicMock()
        own_row.root_job_id = root_job_id
        own_row.tree_root_job_id = (root_job_id
                                    if root_job_id is not None else job_id)
        with patch('sky.jobs.controller._get_dag', return_value=dag), \
             patch('sky.jobs.controller.managed_job_state') as state:
            state.get_job_info_row.return_value = own_row
            JobController._load_dag(controller)
        return task.update_envs.call_args[0][0]

    def test_job_group_tasks_get_the_group_as_root(self):
        envs = self._load(job_id=42, is_job_group=True, root_job_id=None)
        assert envs[constants.ROOT_JOB_ID_ENV_VAR] == '42'
        assert envs[constants.MANAGED_JOB_ID_ENV_VAR] == '42'

    def test_dynamic_member_tasks_keep_the_tree_root(self):
        envs = self._load(job_id=57, is_job_group=False, root_job_id=42)
        assert envs[constants.ROOT_JOB_ID_ENV_VAR] == '42'

    def test_plain_job_gets_no_marker_even_if_the_yaml_set_one(self):
        envs = self._load(job_id=7,
                          is_job_group=False,
                          root_job_id=None,
                          user_envs={constants.ROOT_JOB_ID_ENV_VAR: '42'})
        assert constants.ROOT_JOB_ID_ENV_VAR not in envs
        assert envs[constants.MANAGED_JOB_ID_ENV_VAR] == '7'


class TestJobGroupNetworkingInjectionGate:
    """Networking wait/updater scripts are only injected when the group
    requires in-group networking (inter_connection enabled) and the task
    runs on Kubernetes."""

    def _make_task(self, cloud_str):
        task = MagicMock()
        task.name = 'job-a'
        task.envs = {}
        task.run = 'echo hi'
        resource = MagicMock()
        if cloud_str is None:
            resource.cloud = None
        else:
            cloud = MagicMock()
            cloud.__str__ = MagicMock(return_value=cloud_str)
            resource.cloud = cloud
        task.resources = [resource]
        return task

    def test_task_uses_kubernetes(self):
        from sky.jobs import controller as controller_lib
        assert controller_lib._task_uses_kubernetes(
            self._make_task('Kubernetes'))
        assert not controller_lib._task_uses_kubernetes(self._make_task('AWS'))
        assert not controller_lib._task_uses_kubernetes(self._make_task(None))

    async def _prepare(self, inter_connection_enabled, cloud_str):
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._dag = MagicMock()
        controller._dag.inter_connection_enabled = MagicMock(
            return_value=inter_connection_enabled)
        task = self._make_task(cloud_str)
        controller._dag.tasks = [task]
        controller._backend = MagicMock()
        controller._backend.run_timestamp = 'run-ts'
        controller.starting = set()
        controller.starting_lock = MagicMock()
        controller.starting_signal = MagicMock()

        with patch('sky.jobs.controller.job_group_networking') as net, \
             patch('sky.jobs.controller.managed_job_utils') as utils, \
             patch('sky.jobs.controller.recovery_strategy') as recovery, \
             patch('sky.jobs.controller.managed_job_state') as state, \
             patch('sky.jobs.controller.backend_utils'), \
             patch('sky.jobs.controller._build_task_specs', return_value={}):
            net.generate_wait_for_networking_script.return_value = 'WAIT'
            net.generate_inline_networking_setup_script.return_value = ''
            utils.generate_managed_job_cluster_name.return_value = 'job-a-1'
            recovery.StrategyExecutor.make.return_value = MagicMock()
            state.get_file_mounts_blob_id.return_value = None
            state.set_starting_async = AsyncMock()

            await JobController._prepare_job_group_task_for_launch(
                controller, task, 0, 'group', ['peer'], set_starting=False)
            return task, net

    @pytest.mark.asyncio
    async def test_injects_wait_for_kubernetes_task(self):
        task, net = await self._prepare(inter_connection_enabled=True,
                                        cloud_str='Kubernetes')
        assert task.run.startswith('WAIT')
        net.generate_wait_for_networking_script.assert_called_once()

    @pytest.mark.asyncio
    async def test_skips_injection_when_inter_connection_disabled(self):
        task, net = await self._prepare(inter_connection_enabled=False,
                                        cloud_str='Kubernetes')
        assert task.run == 'echo hi'
        net.generate_wait_for_networking_script.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_injection_for_non_kubernetes_task(self):
        task, net = await self._prepare(inter_connection_enabled=True,
                                        cloud_str='AWS')
        assert task.run == 'echo hi'
        net.generate_wait_for_networking_script.assert_not_called()


class TestUserJobStatusClassification:
    """Tests for how a terminal *user-job* status (on the worker cluster) is
    classified into a ManagedJobStatus by the controller monitoring loop.

    Regression coverage: a user job that ends in
    JobStatus.FAILED_DRIVER (e.g. the user workload OOM'd and the Ray driver
    crashed) must be classified as ManagedJobStatus.FAILED, NOT
    FAILED_CONTROLLER -- the controller is healthy, the user workload failed.
    """

    def _make_controller(self):
        """Build a JobController without running __init__ (which needs a DB)."""
        controller = JobController.__new__(JobController)
        controller._job_id = 1
        controller._pool = None
        controller._backend = MagicMock()
        # Methods exercised on the FAILED path; stub them out.
        controller.download_log_and_stream = MagicMock()
        controller._get_cluster_job_exit_codes = AsyncMock(return_value=[])
        controller._cleanup_cluster = AsyncMock()
        return controller

    async def _run_until_terminal(self, controller, worker_job_status):
        """Drive _monitor_one_task through one iteration for a terminal
        worker-cluster job status with the cluster UP, returning the
        set_failed_async mock so the caller can assert the classification."""
        mock_task = MagicMock()
        mock_task.name = 'test-task'
        mock_task.num_nodes = 1

        # No retries: deterministic OOM-style failures should not be retried.
        executor = MagicMock()
        executor.should_restart_on_failure.return_value = False
        executor.max_restarts_on_errors = 0

        handle = MagicMock()

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('sky.backends.backend_utils.async_check_network_connection',
                   new=AsyncMock()), \
             patch('sky.jobs.utils.get_job_status',
                   new=AsyncMock(return_value=(worker_job_status, None))), \
             patch('sky.jobs.utils.try_to_get_job_end_time',
                   return_value=12345.0), \
             patch('sky.backends.backend_utils.refresh_cluster_status_handle',
                   return_value=(status_lib.ClusterStatus.UP, handle)), \
             patch('sky.jobs.state.set_failed_async',
                   new=AsyncMock()) as mock_set_failed:

            succeeded = await controller._monitor_one_task(
                task_id=0,
                task=mock_task,
                cluster_name='test-cluster',
                executor=executor,
                callback_func=MagicMock(),
            )

        # A failed user job means the task did not succeed and is not retried.
        assert succeeded is False
        executor.should_restart_on_failure.assert_called_once()
        mock_set_failed.assert_called_once()
        return mock_set_failed

    @pytest.mark.asyncio
    async def test_failed_driver_maps_to_failed_not_controller(self):
        """FAILED_DRIVER (user-job OOM / Ray driver crash) -> FAILED."""

        controller = self._make_controller()
        mock_set_failed = await self._run_until_terminal(
            controller, job_lib.JobStatus.FAILED_DRIVER)

        failure_type = mock_set_failed.call_args.kwargs['failure_type']
        assert failure_type == managed_job_state.ManagedJobStatus.FAILED, (
            'FAILED_DRIVER must be classified as FAILED, not '
            f'FAILED_CONTROLLER; got {failure_type}')
        assert (failure_type !=
                managed_job_state.ManagedJobStatus.FAILED_CONTROLLER)
        # The failure is clearly surfaced to the user via failure_reason.
        failure_reason = mock_set_failed.call_args.kwargs['failure_reason']
        assert 'job driver on the remote cluster failed' in failure_reason

    @pytest.mark.asyncio
    async def test_plain_failed_user_job_maps_to_failed(self):
        """A normal user-code FAILED still maps to FAILED (sanity check)."""

        controller = self._make_controller()
        mock_set_failed = await self._run_until_terminal(
            controller, job_lib.JobStatus.FAILED)

        failure_type = mock_set_failed.call_args.kwargs['failure_type']
        assert failure_type == managed_job_state.ManagedJobStatus.FAILED

    @pytest.mark.asyncio
    async def test_terminal_failure_reason_includes_exit_code(self):
        """A non-retried user failure surfaces the exit code and user-error
        attribution in failure_reason, which feeds the dashboard details
        and the FAILED job event."""

        controller = self._make_controller()
        controller._get_cluster_job_exit_codes = AsyncMock(return_value=[7])
        mock_set_failed = await self._run_until_terminal(
            controller, job_lib.JobStatus.FAILED)

        failure_reason = mock_set_failed.call_args.kwargs['failure_reason']
        assert ('Job exited with exit code 7 (user program failure)'
                in failure_reason)
        # The log pointer is appended, not replaced.
        assert 'sky jobs logs --controller' in failure_reason

    @pytest.mark.asyncio
    async def test_terminal_failure_attribution_without_exit_codes(self):
        """The user-program attribution is added even when the exit-code
        fetch fails (returns None), falling back to the job status."""

        controller = self._make_controller()
        controller._get_cluster_job_exit_codes = AsyncMock(return_value=None)
        mock_set_failed = await self._run_until_terminal(
            controller, job_lib.JobStatus.FAILED)

        failure_reason = mock_set_failed.call_args.kwargs['failure_reason']
        assert 'Job failed (FAILED) (user program failure)' in failure_reason
        assert 'sky jobs logs --controller' in failure_reason


class TestUserJobFailureRecoveryEventReason:
    """The RECOVERING job event must state the real trigger.

    When recovery is triggered by the user job exiting non-zero on a healthy
    cluster (max_restarts_on_errors / recover_on_exit_codes), the RECOVERING
    event must carry the exit code and a pointer to the job logs instead of
    the generic 'Cluster preempted or failed, recovering' copy, which is
    misleading (the cluster was not preempted) and unactionable.
    """

    class _StopLoop(Exception):
        """Sentinel raised from recover() to end the monitoring loop."""

    def _make_controller(self, exit_codes):
        controller = JobController.__new__(JobController)
        controller._job_id = 42
        controller._pool = None
        controller._backend = MagicMock()
        controller.download_log_and_stream = MagicMock()
        controller._get_cluster_job_exit_codes = AsyncMock(
            return_value=exit_codes)
        controller._cleanup_cluster = AsyncMock()
        return controller

    def _make_executor(self, recover_on_exit_codes=None):
        executor = MagicMock()
        executor.should_restart_on_failure.return_value = True
        executor.max_restarts_on_errors = 3
        executor.restart_cnt_on_failure = 1
        executor.recover_on_exit_codes = recover_on_exit_codes
        executor.recover = AsyncMock(
            side_effect=TestUserJobFailureRecoveryEventReason._StopLoop())
        return executor

    async def _run_recovery(self,
                            controller,
                            executor,
                            cluster_status=status_lib.ClusterStatus.UP):
        """Drive _monitor_one_task through one failed-job iteration up to
        set_recovering_async, returning its call kwargs."""
        mock_task = MagicMock()
        mock_task.name = 'test-task'
        mock_task.num_nodes = 1

        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False

        state = controller_module.managed_job_state
        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('sky.backends.backend_utils.async_check_network_connection',
                   new=AsyncMock()), \
             patch('sky.jobs.utils.get_job_status',
                   new=AsyncMock(
                       return_value=(job_lib.JobStatus.FAILED, None))), \
             patch('sky.jobs.utils.try_to_get_job_end_time',
                   return_value=12345.0), \
             patch('sky.backends.backend_utils.refresh_cluster_status_handle',
                   return_value=(cluster_status, handle)), \
             patch.object(controller_module.global_user_state,
                          'get_cluster_events', return_value=[]), \
             patch.object(controller_module.ExternalFailureSource,
                          'is_registered', return_value=False), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(state, 'set_recovering_async',
                          new=AsyncMock()) as mock_set_recovering:
            with pytest.raises(TestUserJobFailureRecoveryEventReason._StopLoop):
                await controller._monitor_one_task(
                    task_id=0,
                    task=mock_task,
                    cluster_name='test-cluster',
                    executor=executor,
                    callback_func=MagicMock(),
                )

        mock_set_recovering.assert_awaited_once()
        return mock_set_recovering.await_args.kwargs

    @pytest.mark.asyncio
    async def test_reason_has_exit_code_and_log_pointer(self):
        controller = self._make_controller(exit_codes=[137])
        executor = self._make_executor()
        kwargs = await self._run_recovery(controller, executor)

        reason = kwargs['user_job_failure_reason']
        assert 'exit code 137' in reason
        assert 'sky jobs logs --controller 42' in reason
        assert 'restart 1 of 3' in reason
        # The event must not claim the cluster was preempted.
        assert 'preempted' not in reason
        assert (kwargs['recovery_source'] ==
                managed_job_state.RecoverySource.FAILURE)

    @pytest.mark.asyncio
    async def test_multiple_exit_codes(self):
        controller = self._make_controller(exit_codes=[137, 1])
        executor = self._make_executor()
        kwargs = await self._run_recovery(controller, executor)

        assert 'exit codes [137, 1]' in kwargs['user_job_failure_reason']

    @pytest.mark.asyncio
    async def test_recover_on_exit_codes_match(self):
        controller = self._make_controller(exit_codes=[137])
        executor = self._make_executor(recover_on_exit_codes=[137])
        kwargs = await self._run_recovery(controller, executor)

        reason = kwargs['user_job_failure_reason']
        assert 'exit code 137' in reason
        assert 'recover_on_exit_codes' in reason

    @pytest.mark.asyncio
    async def test_no_exit_codes_falls_back_to_job_status(self):
        controller = self._make_controller(exit_codes=None)
        executor = self._make_executor()
        kwargs = await self._run_recovery(controller, executor)

        reason = kwargs['user_job_failure_reason']
        assert 'Job failed (FAILED)' in reason
        assert 'sky jobs logs --controller 42' in reason

    @pytest.mark.asyncio
    async def test_preemption_path_has_no_user_job_failure_reason(self):
        """A real preemption (cluster not UP) keeps the preemption copy."""
        controller = self._make_controller(exit_codes=[137])
        executor = self._make_executor()
        kwargs = await self._run_recovery(
            controller, executor, cluster_status=status_lib.ClusterStatus.INIT)

        assert kwargs['user_job_failure_reason'] is None

    @pytest.mark.asyncio
    async def test_recovery_capture_retains_handle_removed_by_refresh(self):
        # pylint: disable=protected-access
        controller = self._make_controller(exit_codes=None)
        executor = self._make_executor()
        task = MagicMock(name='task')
        task.num_nodes = 1
        handle = MagicMock(name='pre_refresh_handle')
        current_handle = [handle]

        def refresh(*_args, **_kwargs):
            current_handle[0] = None
            return None, None

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('sky.backends.backend_utils.async_check_network_connection',
                   new=AsyncMock()), \
             patch('sky.jobs.utils.get_job_status',
                   new=AsyncMock(return_value=(job_lib.JobStatus.CANCELLED,
                                              None))), \
             patch('sky.backends.backend_utils.refresh_cluster_status_handle',
                   side_effect=refresh), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          side_effect=lambda _: current_handle[0]), \
             patch.object(controller_module.global_user_state,
                          'get_cluster_events', return_value=[]), \
             patch.object(controller_module.ExternalFailureSource,
                          'is_registered', return_value=False), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=True), \
             patch.object(controller_module.managed_job_runtime,
                          'on_before_recovery') as capture, \
             patch.object(managed_job_state, 'set_recovering_async',
                          new=AsyncMock()):
            with pytest.raises(self._StopLoop):
                await controller._monitor_one_task(task_id=0,
                                                   task=task,
                                                   cluster_name='test-cluster',
                                                   executor=executor,
                                                   callback_func=MagicMock())

        assert current_handle[0] is None
        capture.assert_called_once_with(handle, controller._backend, 42, 0,
                                        None, None)


class TestDunderMainDispatchesToImportedModule:
    """Regression: running this file as `__main__` must dispatch into the
    IMPORTED `sky.jobs.controller` module, not into a second copy of it.

    The controller process is launched as
    `python -u -m sky.jobs.controller <uuid>`. Under `python -m pkg.mod`,
    Python's `runpy` executes the module's source a SECOND time into a
    fresh `__main__` namespace, in addition to the normal import of
    `sky.jobs.controller`. That leaves the process with two distinct copies
    of every class and module-level function defined in this file -- the
    imported `sky.jobs.controller.JobController` and a separate
    `__main__.JobController` -- and whichever `main()` actually runs
    determines which copy every subsequently constructed object belongs to.
    If the `__main__` guard called the LOCAL `main` (the `__main__` copy),
    `mock.patch('sky.jobs.controller.JobController...')`, `isinstance`
    checks, and `pickle` would all silently operate on the wrong class.

    This test exercises the real `__main__` guard via `runpy` (it does not
    reimplement the dispatch logic) and asserts that the imported module's
    `main` -- addressed as `sky.jobs.controller.main` -- is the one that
    gets called.
    """

    def test_run_as_main_calls_imported_module_main(self):
        started = []

        def _close_without_running(coro, *args, **kwargs):
            # The `__main__` guard builds a coroutine and hands it to
            # `asyncio.run`. Close it rather than run it: a coroutine does
            # not execute any of its body until it is awaited, so this keeps
            # a REGRESSION cheap and loud. Without this, a regression makes
            # the `__main__` copy's own (unmocked) `main` coroutine run the
            # real controller loop forever, and the test would hang CI
            # instead of failing it. `asyncio.run` is resolved on the shared
            # `asyncio` module at call time, so patching it here reaches the
            # `__main__` copy too.
            coro.close()
            started.append(coro)

        with warnings.catch_warnings():
            # runpy warns that 'sky.jobs.controller' is already present in
            # sys.modules (it was imported normally when this test module
            # was collected). That is expected and is exactly the scenario
            # under test, so it is suppressed rather than worked around.
            warnings.filterwarnings('ignore',
                                    message=r'.*found in sys\.modules.*',
                                    category=RuntimeWarning)
            with patch.object(controller_module, 'main',
                              new_callable=AsyncMock) as mock_main, \
                 patch.object(asyncio, 'run',
                              side_effect=_close_without_running), \
                 patch.object(sys, 'argv',
                              ['sky.jobs.controller', 'test-uuid']):
                runpy.run_module('sky.jobs.controller', run_name='__main__')

        assert started, 'the __main__ guard never called asyncio.run'
        # The imported module's `main` -- not the `__main__` copy's -- must be
        # the one that was called.
        mock_main.assert_called_once_with('test-uuid')


class TestTransientJobStatusRecoveryWindow:
    """Tests for the transient job-status-check retry window.

    When the controller cannot fetch a task's job status but the cluster is
    healthy, it retries before recovering, to avoid a false alarm from a
    transient control-plane error. The window is only spent once *both* its
    budgets are exhausted (see
    ``managed_job_utils.TransientStatusCheckWindow``), and it must be reset
    after a recovery -- otherwise the first status-fetch failure after a
    recovery is measured from before the recovery, is immediately past the
    time budget, and triggers another recovery, turning one transient error
    into an unbounded recovery loop.
    """

    class _StopLoop(Exception):
        """Sentinel to break the otherwise-infinite monitoring loop."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('num_nodes', [1, 2])
    @pytest.mark.parametrize('group_member', [False, True])
    async def test_runtime_cancellation_uses_controller_cleanup(
            self, num_nodes, group_member):
        task = MagicMock()
        task.num_nodes = num_nodes
        instance = MagicMock()
        # A job-group member's monitor is a child task: cancelling it alone
        # would leave the job running, so run()'s task must be cancelled too.
        run_task = (asyncio.create_task(asyncio.sleep(100))
                    if group_member else asyncio.current_task())
        instance._run_task = run_task
        instance._cancel_run_task = lambda: JobController._cancel_run_task(
            instance)
        instance._job_id = 1
        instance._pool = None
        instance._update_cost_units = AsyncMock()
        instance._count_in_full = AsyncMock()
        executor = MagicMock()
        observation = controller_module.managed_job_runtime.RuntimeObservation(
            runtime_id='allocation',
            restart_count=0,
            job_status=job_lib.JobStatus.CANCELLED)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=AsyncMock()), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name', return_value=MagicMock()), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=True), \
             patch.object(controller_module.managed_job_runtime,
                          'observes_recovery', return_value=True), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'get_recovery_status', return_value=observation), \
             patch.object(managed_job_state, 'observe_runtime_async',
                          new=AsyncMock()) as observe, \
             patch.object(managed_job_state, 'set_failed_async',
                          new=AsyncMock()) as fail, \
             patch.object(controller_module.asyncio, 'sleep', new=AsyncMock()):
            with pytest.raises(asyncio.CancelledError):
                await JobController._monitor_one_task_impl(
                    instance,
                    task_id=0,
                    task=task,
                    cluster_name='cluster',
                    executor=executor,
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=AsyncMock())
        assert (observe.await_args.args[2].phase ==
                controller_module.managed_job_runtime.RuntimePhase.TERMINATED)
        fail.assert_not_called()
        executor.recover.assert_not_called()
        if group_member:
            await asyncio.sleep(0)
            assert run_task.cancelled()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('num_nodes', [1, 2])
    @pytest.mark.parametrize(
        'healthy_status',
        [None, job_lib.JobStatus.PENDING, job_lib.JobStatus.RUNNING])
    async def test_owned_unknown_status_exhausts_window(self, monkeypatch,
                                                        num_nodes,
                                                        healthy_status):
        """Unknown runtime observations retry, then escape to emergency recovery.

        A known runtime state resets the window, including a queued recovery.
        Each poll obtains status and recovery from one runtime observation.
        """
        monkeypatch.setattr(managed_job_utils,
                            'JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS', 60)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_FETCH_MIN_RETRIES',
                            2)
        statuses = [None, None, None]
        if healthy_status is not None:
            statuses = [None, None, healthy_status] + statuses
        clock = {'t': 1000.0, 'polls': 0}

        def get_observation(*args, **kwargs):
            clock['polls'] += 1
            if clock['polls'] > len(statuses):
                raise self._StopLoop('unknown runtime status retried forever')
            clock['t'] += 100
            return observations[clock['polls'] - 1]

        observations = [
            controller_module.managed_job_runtime.RuntimeObservation(
                runtime_id='allocation',
                restart_count=1,
                job_status=status,
                reason='runtime query unavailable' if status is None else None)
            for status in statuses
        ]
        task = MagicMock()
        task.num_nodes = num_nodes
        instance = MagicMock()
        instance._job_id = 1
        instance._pool = None
        instance._update_cost_units = AsyncMock()
        instance._count_in_full = AsyncMock()
        instance._update_live_log_links = AsyncMock(return_value=True)
        executor = MagicMock()
        with patch.object(controller_module.time, 'time',
                          side_effect=lambda: clock['t']), \
             patch.object(managed_job_utils, 'get_job_status',
                          new=AsyncMock()) as ordinary_probe, \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=AsyncMock()), \
             patch.object(controller_module.backend_utils,
                          'refresh_cluster_status_handle') as refresh, \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name', return_value=MagicMock()), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=True), \
             patch.object(controller_module.managed_job_runtime,
                          'observes_recovery', return_value=True), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'get_recovery_status', side_effect=get_observation), \
             patch.object(managed_job_state, 'observe_runtime_async',
                          new=AsyncMock()), \
             patch.object(controller_module.asyncio, 'sleep', new=AsyncMock()):
            with pytest.raises(RuntimeError, match='runtime query unavailable'):
                await JobController._monitor_one_task_impl(
                    instance,
                    task_id=0,
                    task=task,
                    cluster_name='cluster',
                    executor=executor,
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=AsyncMock())
        assert clock['polls'] == len(statuses)
        ordinary_probe.assert_not_called()
        refresh.assert_not_called()
        executor.recover.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('runtime_registered', [False, True])
    async def test_window_reset_after_recovery(self, monkeypatch,
                                               runtime_registered):
        """A transient failure after a recovery starts a fresh retry window.

        Drives ``_monitor_one_task_impl`` through: transient failure (retry) ->
        transient failure past the timeout (recover) -> transient failure
        again. With the window reset, the third failure retries instead of
        recovering, so ``recover`` is called exactly once. Without the reset it
        would recover a second time immediately.

        Calls the ``_impl`` body rather than ``_monitor_one_task``: the retry
        window lives entirely in the body, and the wrapper only owns the status
        logger's lifecycle (covered by
        ``test_status_logger_flushed_when_body_raises``).
        """
        monkeypatch.setattr(managed_job_utils,
                            'JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS', 60)
        # This test is about the reset, not the retry budget: drop the retry
        # budget so the time budget alone decides when the window is spent.
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_FETCH_MIN_RETRIES',
                            0)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_CHECK_GAP_SECONDS',
                            0)

        # A logical clock advanced at the top of each loop iteration (inside
        # the get_job_status stub) so `elapsed` is fully deterministic:
        #   iter 1: +0   -> elapsed 0   < 60 -> retry
        #   iter 2: +100 -> elapsed 100 >= 60 -> recover (#1); window reset
        #   iter 3: +50  -> fresh window, elapsed 0 < 60 -> retry
        #   iter 4: stub raises _StopLoop to end the loop
        clock = {'t': 1000.0}
        deltas = iter([0.0, 100.0, 50.0])
        recover_calls = 0

        async def fake_get_job_status(*args, **kwargs):
            try:
                clock['t'] += next(deltas)
            except StopIteration:
                raise TestTransientJobStatusRecoveryWindow._StopLoop()
            return None, 'Job status check timed out after 30s.'

        async def fake_recover(*args, **kwargs):
            nonlocal recover_calls
            recover_calls += 1
            return clock['t']

        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False

        def fake_refresh(*args, **kwargs):
            return status_lib.ClusterStatus.UP, handle

        mock_self = MagicMock()
        mock_self._job_id = 1
        mock_self._pool = None
        mock_self._update_cost_units = AsyncMock()
        mock_self._count_in_full = AsyncMock()

        executor = MagicMock()
        executor.recover = AsyncMock(side_effect=fake_recover)

        state = controller_module.managed_job_state
        with patch.object(controller_module.time, 'time',
                          side_effect=lambda: clock['t']), \
             patch.object(managed_job_utils, 'get_job_status',
                          side_effect=fake_get_job_status), \
             patch.object(controller_module.backend_utils,
                          'refresh_cluster_status_handle',
                          side_effect=fake_refresh), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=runtime_registered), \
             patch.object(controller_module.managed_job_runtime,
                          'observes_recovery',
                          return_value=runtime_registered), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'get_recovery_status', return_value=None) as observation, \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name', return_value=handle), \
             patch.object(state, 'set_recovering_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_recovered_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_started_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.asyncio, 'sleep',
                          new=AsyncMock(return_value=None)):
            with pytest.raises(TestTransientJobStatusRecoveryWindow._StopLoop):
                await controller_module.JobController._monitor_one_task_impl(
                    mock_self,
                    task_id=0,
                    task=MagicMock(name='task'),
                    cluster_name='cluster',
                    executor=executor,
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=MagicMock(),
                    force_transit_to_recovering=False)

        assert recover_calls == 1, (
            'expected exactly one recovery; a second recovery means the '
            'transient retry window was not reset after the first recovery')

        assert observation.call_count == (4 if runtime_registered else 0)

    @pytest.mark.asyncio
    async def test_slow_check_still_gets_its_retries(self, monkeypatch):
        """A check that outlasts the time budget is still retried.

        The cluster-status refresh that runs before recovery performs its own
        retried probes of the cluster, so one round can take far longer than
        the time budget. With a time-only budget the whole window is spent
        inside the round that opened it: the loop reaches its retry decision
        already past the deadline and recovers a job it never retried once.
        The retry budget must hold the loop in place until it has actually
        retried ``JOB_STATUS_FETCH_MIN_RETRIES`` times.
        """
        monkeypatch.setattr(managed_job_utils,
                            'JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS', 60)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_FETCH_MIN_RETRIES',
                            2)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_CHECK_GAP_SECONDS',
                            0)

        # The clock only advances inside the cluster-status refresh, i.e.
        # after the window has opened and before its retry decision -- which
        # is where the real time goes. Every round jumps well past the time
        # budget, so the time budget alone would recover at the first check.
        clock = {'t': 1000.0}
        checks = 0
        checks_before_recovery = None

        async def fake_get_job_status(*args, **kwargs):
            nonlocal checks
            if checks >= 4:
                raise TestTransientJobStatusRecoveryWindow._StopLoop()
            checks += 1
            return None, 'Job status check timed out after 30s.'

        async def fake_recover(*args, **kwargs):
            nonlocal checks_before_recovery
            if checks_before_recovery is None:
                checks_before_recovery = checks
            return clock['t']

        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False

        def fake_refresh(*args, **kwargs):
            clock['t'] += 1000.0
            return status_lib.ClusterStatus.UP, handle

        mock_self = MagicMock()
        mock_self._job_id = 1
        mock_self._pool = None
        mock_self._update_cost_units = AsyncMock()
        mock_self._count_in_full = AsyncMock()

        executor = MagicMock()
        executor.recover = AsyncMock(side_effect=fake_recover)

        state = controller_module.managed_job_state
        with patch.object(controller_module.time, 'time',
                          side_effect=lambda: clock['t']), \
             patch.object(managed_job_utils, 'get_job_status',
                          side_effect=fake_get_job_status), \
             patch.object(controller_module.backend_utils,
                          'refresh_cluster_status_handle',
                          side_effect=fake_refresh), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(state, 'set_recovering_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_recovered_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_started_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.asyncio, 'sleep',
                          new=AsyncMock(return_value=None)):
            with pytest.raises(TestTransientJobStatusRecoveryWindow._StopLoop):
                await controller_module.JobController._monitor_one_task_impl(
                    mock_self,
                    task_id=0,
                    task=MagicMock(name='task'),
                    cluster_name='cluster',
                    executor=executor,
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=MagicMock(),
                    force_transit_to_recovering=False)

        # Checks 1 and 2 must each be retried; only the third may recover. A
        # time-only budget recovers at check 1, having never retried.
        assert checks_before_recovery == 3, (
            'expected recovery only after the retry budget was spent, but '
            f'recovered after {checks_before_recovery} status check(s)')

    @pytest.mark.asyncio
    async def test_status_logger_flushed_when_body_raises(self, monkeypatch):
        """The status logger is flushed even when the loop exits by raising.

        ``_monitor_one_task`` owns the logger outside the loop precisely so the
        last status the controller observed reaches the log when the loop exits
        by raising (job cancelled, controller torn down) rather than by
        observing a terminal status. Without the ``finally``, a collapsed run's
        closing logline -- the only record of when that status was last seen --
        would be dropped on exactly the paths where it is most useful.
        """
        status_logger = MagicMock()
        monkeypatch.setattr(managed_job_utils, 'JobStatusLogger',
                            lambda: status_logger)

        async def raise_stop_loop(*args, **kwargs):
            raise TestTransientJobStatusRecoveryWindow._StopLoop()

        mock_self = MagicMock()
        mock_self._monitor_one_task_impl = raise_stop_loop

        with pytest.raises(TestTransientJobStatusRecoveryWindow._StopLoop):
            await controller_module.JobController._monitor_one_task(
                mock_self,
                task_id=0,
                task=MagicMock(name='task'),
                cluster_name='cluster',
                executor=MagicMock())

        status_logger.flush.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'case,forced,probe,num_nodes,escalates',
        [
            # The probe is skipped entirely, so there is no liveness signal at
            # all. This is the resume path: a previous status other than
            # RUNNING sets force_transit_to_recovering.
            ('probe_skipped', True, (None, None), 1, True),
            # A terminal status is not a live job. Single-node FAILED falls
            # past the `num_nodes == 1` continue and reaches the refresh, to
            # tell a preemption apart from a user-code failure.
            ('probe_terminal', False,
             (job_lib.JobStatus.FAILED, None), 1, True),
            # "No job found": a handle, but nothing in the job table.
            ('probe_no_job', False, (None, None), 1, True),
            # The over-correction guard, and the case the shared window exists
            # for: the job is demonstrably alive, so the loop must keep
            # retrying however long the refresh stays broken.
            ('probe_alive', False, (job_lib.JobStatus.RUNNING, None), 2, False),
        ])
    async def test_refresh_failures_accumulate_unless_the_job_is_alive(
            self, monkeypatch, case, forced, probe, num_nodes, escalates):
        """A permanently failing cluster-status refresh escalates.

        The window is shared with the job-status probe, so only a *live* job
        may reset it. Resetting on anything else -- a skipped probe, a terminal
        status, "no job found" -- re-opens it on every iteration, no budget can
        ever expire, and the loop below retries forever: observed in production
        as a task that stayed LAUNCHING for six days.
        """
        monkeypatch.setattr(managed_job_utils,
                            'JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS', 60)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_FETCH_MIN_RETRIES',
                            5)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_CHECK_GAP_SECONDS',
                            0)

        # Enough rounds to spend both budgets several times over, so a loop
        # that has not escalated by here never will. Counted in loop
        # iterations: the inner retry wrapper is stubbed out below, so this
        # does not silently shrink if its own attempt budget changes.
        max_rounds = 10
        # 31s per round: two rounds clear the 60s time budget, so the 5-retry
        # budget is what decides when the window is spent.
        clock = {'t': 1000.0}
        rounds = {'n': 0}

        def fake_refresh(*args, **kwargs):
            rounds['n'] += 1
            if rounds['n'] > max_rounds:
                raise TestTransientJobStatusRecoveryWindow._StopLoop()
            clock['t'] += 31.0
            raise exceptions.ClusterStatusFetchingError('provider unreachable')

        async def fake_get_job_status(*args, **kwargs):
            return probe

        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False

        task = MagicMock(name='task')
        task.num_nodes = num_nodes

        mock_self = MagicMock()
        mock_self._job_id = 1
        mock_self._pool = None
        mock_self._update_cost_units = AsyncMock()
        mock_self._count_in_full = AsyncMock()
        # Reached only by the still-running multi-node case.
        mock_self._update_live_log_links = AsyncMock(return_value=True)

        executor = MagicMock()
        executor.recover = AsyncMock(return_value=clock['t'])

        state = controller_module.managed_job_state
        with patch.object(controller_module.time, 'time',
                          side_effect=lambda: clock['t']), \
             patch.object(controller_module.cloud_api_retries,
                          'with_cloud_api_retries', new=lambda fn: fn()), \
             patch.object(managed_job_utils, 'get_job_status',
                          side_effect=fake_get_job_status), \
             patch.object(controller_module.backend_utils,
                          'refresh_cluster_status_handle',
                          side_effect=fake_refresh), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value=handle), \
             patch.object(state, 'set_recovering_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_recovered_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_started_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.asyncio, 'sleep',
                          new=AsyncMock(return_value=None)):
            expected = (exceptions.ClusterStatusFetchingError if escalates else
                        TestTransientJobStatusRecoveryWindow._StopLoop)
            with pytest.raises(expected):
                await controller_module.JobController._monitor_one_task_impl(
                    mock_self,
                    task_id=0,
                    task=task,
                    cluster_name='cluster',
                    executor=executor,
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=MagicMock(),
                    force_transit_to_recovering=forced)


class TestRuntimeCursorReads:
    """Tests for when the monitor loop reads the runtime cursor.

    The cursor, the task's last persisted runtime observation, is only needed
    as ``previous`` for ``get_recovery_status``. Reading it is one database
    round trip per poll per job, so the loop skips it when no registered
    runtime implements ``get_recovery_status``, and otherwise reads it once
    and then keeps it in step with its own writes.
    """

    class _StopLoop(BaseException):
        """Ends the loop from inside a mocked call. A BaseException, so the
        loop's broad ``except Exception`` around the dispatch does not turn it
        into a transient runtime error."""

    def _instance(self):
        instance = MagicMock()
        instance._job_id = 1
        instance._pool = None
        instance._update_cost_units = AsyncMock()
        instance._count_in_full = AsyncMock()
        instance._update_live_log_links = AsyncMock(return_value=True)
        instance._cleanup_cluster = AsyncMock()
        return instance

    async def _run(self, instance, executor=None):
        task = MagicMock()
        task.num_nodes = 1
        with pytest.raises(self._StopLoop):
            await JobController._monitor_one_task_impl(
                instance,
                task_id=0,
                task=task,
                cluster_name='cluster',
                executor=executor if executor is not None else MagicMock(),
                status_logger=managed_job_utils.JobStatusLogger(),
                callback_func=AsyncMock())

    @pytest.mark.asyncio
    async def test_no_runtime_observes_recovery_skips_cursor_and_dispatch(self):
        """With a runtime registered that does not implement
        get_recovery_status, the loop polls the job as usual and neither reads
        the cursor nor dispatches."""
        polls = 0

        async def fake_get_job_status(*args, **kwargs):
            nonlocal polls
            polls += 1
            if polls > 3:
                raise self._StopLoop()
            return job_lib.JobStatus.RUNNING, None

        handle = MagicMock()
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=AsyncMock()), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value=handle) as get_handle, \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=True), \
             patch.object(controller_module.managed_job_runtime,
                          'observes_recovery', return_value=False), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock()) as read_cursor, \
             patch.object(controller_module.managed_job_runtime,
                          'get_recovery_status') as dispatch, \
             patch.object(managed_job_utils, 'get_job_status',
                          new=AsyncMock(side_effect=fake_get_job_status)
                         ) as get_job_status, \
             patch.object(controller_module.asyncio, 'sleep', new=AsyncMock()):
            await self._run(self._instance())
        read_cursor.assert_not_awaited()
        dispatch.assert_not_called()
        # The runtime's handle is still fetched for the ordinary status poll.
        assert get_handle.call_count == 4
        assert all(call.kwargs['handle'] is handle
                   for call in get_job_status.await_args_list)

    @pytest.mark.asyncio
    async def test_cursor_read_once_and_kept_in_step_with_own_writes(self):
        """The cursor is read once when the loop starts. After that, it is
        the cursor each observation reports as persisted."""
        runtime = controller_module.managed_job_runtime
        cursor_a = runtime.RuntimeCursor('allocation', 1)
        cursor_b = runtime.RuntimeCursor('allocation', 2)
        observation = runtime.RuntimeObservation(
            runtime_id='allocation',
            restart_count=2,
            job_status=job_lib.JobStatus.RUNNING)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=AsyncMock()), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value=MagicMock()), \
             patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(runtime, 'observes_recovery', return_value=True), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(return_value=cursor_a)) as read_cursor, \
             patch.object(runtime, 'get_recovery_status',
                          side_effect=[observation, observation, observation,
                                       self._StopLoop()]) as dispatch, \
             patch.object(managed_job_state, 'observe_runtime_async',
                          new=AsyncMock(return_value=cursor_b)), \
             patch.object(managed_job_utils, 'get_job_status',
                          new=AsyncMock()) as ordinary_probe, \
             patch.object(controller_module.asyncio, 'sleep', new=AsyncMock()):
            await self._run(self._instance())
        assert read_cursor.await_count == 1
        assert [call.kwargs['previous'] for call in dispatch.call_args_list
               ] == [cursor_a, cursor_b, cursor_b, cursor_b]
        ordinary_probe.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cursor_read_again_when_no_cursor_comes_back(self):
        """An observation that reports no cursor (a wrapper around
        observe_runtime_async that drops its return value) leaves the loop
        without one it can trust, so the next poll reads it from the
        database, as before this cache existed."""
        runtime = controller_module.managed_job_runtime
        cursor_a = runtime.RuntimeCursor('allocation', 1)
        cursor_b = runtime.RuntimeCursor('allocation', 2)
        observation = runtime.RuntimeObservation(
            runtime_id='allocation',
            restart_count=2,
            job_status=job_lib.JobStatus.RUNNING)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=AsyncMock()), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value=MagicMock()), \
             patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(runtime, 'observes_recovery', return_value=True), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(side_effect=[cursor_a, cursor_b])
                         ) as read_cursor, \
             patch.object(runtime, 'get_recovery_status',
                          side_effect=[observation, observation,
                                       self._StopLoop()]) as dispatch, \
             patch.object(managed_job_state, 'observe_runtime_async',
                          new=AsyncMock(side_effect=[None, cursor_b])), \
             patch.object(managed_job_utils, 'get_job_status',
                          new=AsyncMock()), \
             patch.object(controller_module.asyncio, 'sleep', new=AsyncMock()):
            await self._run(self._instance())
        assert read_cursor.await_count == 2
        assert [call.kwargs['previous'] for call in dispatch.call_args_list
               ] == [cursor_a, cursor_b, cursor_b]

    @pytest.mark.asyncio
    async def test_cursor_read_again_after_recovery(self):
        """A relaunch may persist observations of its own, so after a recovery
        the cursor is read from the database again."""
        runtime = controller_module.managed_job_runtime
        cursor_a = runtime.RuntimeCursor('allocation-a', 1)
        cursor_b = runtime.RuntimeCursor('allocation-b', 0)
        relaunch = runtime.RuntimeObservation(runtime_id='allocation-a',
                                              restart_count=1,
                                              job_status=None,
                                              reason='allocation lost',
                                              should_relaunch=True)
        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False
        executor = MagicMock()
        executor.recover = AsyncMock(return_value=1000.0)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=AsyncMock()), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value=handle), \
             patch.object(controller_module.global_user_state,
                          'get_cluster_events', return_value=[]), \
             patch.object(controller_module.ExternalFailureSource,
                          'is_registered', return_value=False), \
             patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(runtime, 'observes_recovery', return_value=True), \
             patch.object(runtime, 'on_before_recovery'), \
             patch.object(managed_job_state, 'get_runtime_cursor_async',
                          new=AsyncMock(side_effect=[cursor_a, cursor_b])
                         ) as read_cursor, \
             patch.object(runtime, 'get_recovery_status',
                          side_effect=[relaunch, self._StopLoop()]) as dispatch, \
             patch.object(managed_job_state, 'observe_runtime_async',
                          new=AsyncMock(return_value=cursor_a)), \
             patch.object(managed_job_state, 'set_recovering_async',
                          new=AsyncMock()), \
             patch.object(managed_job_state, 'set_recovered_async',
                          new=AsyncMock()), \
             patch.object(controller_module.asyncio, 'sleep', new=AsyncMock()):
            await self._run(self._instance(), executor)
        executor.recover.assert_awaited_once()
        assert read_cursor.await_count == 2
        assert [call.kwargs['previous'] for call in dispatch.call_args_list
               ] == [cursor_a, cursor_b]


class TestStatusCheckGapJitter:
    """Tests for the random spread of the monitor loop's status-check gap.

    Monitor loops that start together (e.g. every job resumed after a
    controller restart) must not check their jobs at the same moment in every
    cycle. The first gap of a loop is spread over a whole gap; later gaps vary
    around JOB_STATUS_CHECK_GAP_SECONDS without changing the mean.
    """

    _GAP = managed_job_utils.JOB_STATUS_CHECK_GAP_SECONDS
    _LOW = _GAP * (1 - controller_module._STATUS_CHECK_GAP_JITTER)
    _HIGH = _GAP * (1 + controller_module._STATUS_CHECK_GAP_JITTER)

    class _StopLoop(Exception):
        pass

    def test_later_gaps_bounded_and_mean_preserved(self):
        with patch.object(controller_module, 'random', random.Random(0)):
            gaps = [
                controller_module._status_check_gap_seconds(first_check=False)
                for _ in range(10000)
            ]
        assert all(self._LOW <= g <= self._HIGH for g in gaps)
        assert abs(statistics.mean(gaps) - self._GAP) < 0.1
        # The gaps must actually vary, or loops that start together stay
        # together.
        assert max(gaps) - min(gaps) > self._GAP * 0.3

    def test_first_gaps_spread_loops_that_start_together(self):
        """Loops started at the same moment have their first checks spread
        evenly over one gap, rather than bunched together."""
        num_loops = 1000
        num_bins = 5
        with patch.object(controller_module, 'random', random.Random(0)):
            first_gaps = [
                controller_module._status_check_gap_seconds(first_check=True)
                for _ in range(num_loops)
            ]
        assert all(0 <= g <= self._GAP for g in first_gaps)
        bins = [0] * num_bins
        for g in first_gaps:
            bins[min(int(g / self._GAP * num_bins), num_bins - 1)] += 1
        # An even spread puts 20% of the loops in each fifth of the gap.
        assert max(bins) < num_loops * 0.25, bins
        assert min(bins) > num_loops * 0.15, bins

    @pytest.mark.asyncio
    async def test_monitor_loop_sleeps_are_jittered(self):
        """Drives the monitor loop through healthy status checks, including
        one failed network check, and checks every sleep it takes."""
        num_checks = 500
        checks = 0
        network_checks = 0

        async def fake_get_job_status(*args, **kwargs):
            nonlocal checks
            if checks >= num_checks:
                raise self._StopLoop()
            checks += 1
            return job_lib.JobStatus.RUNNING, None

        async def fake_check_network_connection():
            nonlocal network_checks
            network_checks += 1
            if network_checks == 3:
                raise exceptions.NetworkError('network is down')

        task = MagicMock()
        task.num_nodes = 1
        instance = MagicMock()
        instance._job_id = 1
        instance._pool = None
        instance._update_live_log_links = AsyncMock(return_value=True)
        sleep = AsyncMock(return_value=None)
        # No time passes between the mocked sleeps, so without the
        # _network_check_is_fresh patch below every network check after the
        # first would reuse the first.
        with patch.object(controller_module, 'random', random.Random(0)), \
             patch.object(controller_module, '_status_check_gap_seconds',
                          wraps=controller_module._status_check_gap_seconds
                         ) as gap_seconds, \
             patch.object(managed_job_utils, 'get_job_status',
                          new=AsyncMock(side_effect=fake_get_job_status)), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=AsyncMock(
                              side_effect=fake_check_network_connection)), \
             patch.object(controller_module, '_network_check_is_fresh',
                          return_value=False), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(controller_module.asyncio, 'sleep', new=sleep):
            with pytest.raises(self._StopLoop):
                await JobController._monitor_one_task_impl(
                    instance,
                    task_id=0,
                    task=task,
                    cluster_name='cluster',
                    executor=MagicMock(),
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=AsyncMock())

        sleeps = [call.args[0] for call in sleep.call_args_list]
        # One sleep per status check, one for the retry after the failed
        # network check, and one before the check that stopped the loop.
        assert len(sleeps) == num_checks + 2
        # Only the first gap is widened. The failed network check retries
        # after a normal jittered gap, not a second widened first gap.
        assert [
            call.kwargs['first_check'] for call in gap_seconds.call_args_list
        ] == [True] + [False] * (len(sleeps) - 1)
        assert 0 <= sleeps[0] <= self._GAP
        assert all(self._LOW <= s <= self._HIGH for s in sleeps[1:]), sleeps
        assert abs(statistics.mean(sleeps[1:]) - self._GAP) < 0.3
        assert len(set(sleeps[1:])) == len(sleeps) - 1


@pytest.fixture(autouse=True)
def _fresh_network_check_cache(monkeypatch):
    """Isolate the process-wide network-check cache between tests.

    The monitor loop reuses one successful network check across every loop in
    the process. A check recorded by one test must not skip the check in the
    next, and a check task created in one test's event loop must not reach
    another: each test starts as the controller does, with no check in
    flight.
    """
    monkeypatch.setattr(controller_module, '_network_check_ok_at', None)
    monkeypatch.setattr(controller_module, '_network_check_in_flight', None)


class TestNetworkCheckOncePerGap:
    """Tests for sharing one network check across the monitor loops of a
    process.

    Every monitor loop checks the network before polling its job. A process
    monitoring thousands of jobs would make thousands of HTTPS requests per
    status-check gap, all to the same destination, so one check that succeeded
    within the gap answers for every loop. Only successes are reused; a loop
    that sees the network down retries as before.
    """

    _GAP = 10

    @pytest.fixture(autouse=True)
    def _gap(self, monkeypatch):
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_CHECK_GAP_SECONDS',
                            self._GAP)

    def _shortest_sleep(self):
        """The least a loop sleeps between two polls (see
        ``_status_check_gap_seconds``)."""
        return self._GAP * (1 - controller_module._STATUS_CHECK_GAP_JITTER)

    @pytest.mark.asyncio
    async def test_recent_success_is_reused(self):
        check = AsyncMock()
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            await controller_module.check_network_connection()
            await controller_module.check_network_connection()
        assert check.await_count == 1

    @pytest.mark.asyncio
    async def test_check_runs_again_after_the_shortest_sleep(self):
        """A lone loop sleeps at least gap * (1 - jitter) between polls, so
        its own last check is never reused: it checks before every poll just
        as it did before the cache."""
        check = AsyncMock()
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            await controller_module.check_network_connection()
            controller_module._network_check_ok_at = (time.monotonic() -
                                                      self._shortest_sleep() +
                                                      1)
            await controller_module.check_network_connection()
            assert check.await_count == 1
            controller_module._network_check_ok_at = (time.monotonic() -
                                                      self._shortest_sleep())
            await controller_module.check_network_connection()
        assert check.await_count == 2

    @pytest.mark.asyncio
    async def test_gap_is_read_at_call_time(self, monkeypatch):
        """The reuse window follows JOB_STATUS_CHECK_GAP_SECONDS as it is at
        the time of the check, not as it was when the module loaded."""
        check = AsyncMock()
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            await controller_module.check_network_connection()
            monkeypatch.setattr(managed_job_utils,
                                'JOB_STATUS_CHECK_GAP_SECONDS', 0)
            await controller_module.check_network_connection()
        assert check.await_count == 2

    @pytest.mark.asyncio
    async def test_failure_is_not_reused(self):
        check = AsyncMock(side_effect=exceptions.NetworkError('down'))
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            for _ in range(2):
                with pytest.raises(exceptions.NetworkError):
                    await controller_module.check_network_connection()
        assert check.await_count == 2
        assert controller_module._network_check_ok_at is None

    @pytest.mark.asyncio
    async def test_concurrent_loops_share_one_check(self):
        """Loops that all find the cache stale wait for one check rather than
        each starting their own."""
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_check():
            started.set()
            await finish.wait()

        check = AsyncMock(side_effect=slow_check)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            loops = [
                asyncio.create_task(
                    controller_module.check_network_connection())
                for _ in range(5)
            ]
            await started.wait()
            # Let every other loop reach the lock before the check finishes.
            for _ in range(5):
                await asyncio.sleep(0)
            finish.set()
            await asyncio.gather(*loops)
        assert check.await_count == 1

    @pytest.mark.asyncio
    async def test_waiting_loops_share_a_failed_check(self):
        """Loops waiting on a check that fails all get its NetworkError, so
        each retries on its own timer instead of queueing behind another
        check. A check started after the failure runs afresh."""
        finish = asyncio.Event()
        calls = 0

        async def gated_check():
            nonlocal calls
            calls += 1
            await finish.wait()
            if calls == 1:
                raise exceptions.NetworkError('down')

        check = AsyncMock(side_effect=gated_check)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            loops = [
                asyncio.create_task(
                    controller_module.check_network_connection())
                for _ in range(3)
            ]
            for _ in range(5):
                await asyncio.sleep(0)
            finish.set()
            results = await asyncio.gather(*loops, return_exceptions=True)
            assert all(isinstance(r, exceptions.NetworkError) for r in results)
            assert check.await_count == 1
            # The failure is not reused by a loop that checks afterwards.
            await controller_module.check_network_connection()
        assert check.await_count == 2

    @pytest.mark.asyncio
    async def test_cancelled_waiter_leaves_the_shared_check_running(self):
        """Cancelling one waiting loop (its job was cancelled) must not
        cancel the check the other loops wait on."""
        started = asyncio.Event()
        finish = asyncio.Event()

        async def gated_check():
            started.set()
            await finish.wait()

        check = AsyncMock(side_effect=gated_check)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            first = asyncio.create_task(
                controller_module.check_network_connection())
            await started.wait()
            second = asyncio.create_task(
                controller_module.check_network_connection())
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            finish.set()
            await second
        assert check.await_count == 1
        assert controller_module._network_check_is_fresh()

    class _RecordingRandom:
        """Stands in for the module's random: records each uniform() range
        and returns its low end, so the release delays cost nothing."""

        def __init__(self):
            self.ranges = []

        def uniform(self, low, high):
            self.ranges.append((low, high))
            return low

    async def _release_waiters_after(self, wait_seconds):
        """Starts a check, lets two more loops wait on it for about
        wait_seconds, then lets it succeed. Returns the delay ranges drawn."""
        started = asyncio.Event()
        finish = asyncio.Event()

        async def gated_check():
            started.set()
            await finish.wait()

        recorder = self._RecordingRandom()
        check = AsyncMock(side_effect=gated_check)
        with patch.object(controller_module, 'random', recorder), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            starter = asyncio.create_task(
                controller_module.check_network_connection())
            await started.wait()
            waiters = [
                asyncio.create_task(
                    controller_module.check_network_connection())
                for _ in range(2)
            ]
            await asyncio.sleep(wait_seconds)
            finish.set()
            await asyncio.gather(starter, *waiters)
        assert check.await_count == 1
        return recorder.ranges

    @pytest.mark.asyncio
    async def test_loops_released_by_a_success_spread_out(self):
        """A success releases every loop waiting on it at once; after an
        outage that is every loop in the process. Each loop that waited on
        another loop's check returns after a random delay of up to as long as
        it waited, so they do not all poll at the same moment. The loop that
        ran the check returns at once."""
        ranges = await self._release_waiters_after(0.05)
        # One delay per waiting loop, none for the loop that ran the check.
        assert len(ranges) == 2
        for low, high in ranges:
            assert low == 0
            assert 0.03 <= high < self._shortest_sleep()

    @pytest.mark.asyncio
    async def test_release_delay_is_capped_at_the_reuse_window(
            self, monkeypatch):
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_CHECK_GAP_SECONDS',
                            0.05)
        ranges = await self._release_waiters_after(0.2)
        assert len(ranges) == 2
        for low, high in ranges:
            assert low == 0
            assert high == pytest.approx(
                0.05 * (1 - controller_module._STATUS_CHECK_GAP_JITTER))

    def test_concurrent_loops_in_the_loop_asyncio_run_creates(self):
        """The controller imports this module and only then starts its event
        loop with asyncio.run(). Loops that wait on the check in that loop
        must share it, not fail. On Python 3.9 a lock created at import is
        bound to a different loop, and every waiting loop raised
        RuntimeError."""

        async def slow_check():
            await asyncio.sleep(0.01)

        async def run_loops():
            return await asyncio.gather(*[
                controller_module.check_network_connection() for _ in range(3)
            ],
                                        return_exceptions=True)

        check = AsyncMock(side_effect=slow_check)
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            results = asyncio.run(run_loops())
        assert results == [None, None, None]
        assert check.await_count == 1


class TestNetworkCheckOptOut:
    """Tests for jobs.status_check.network_check.

    The network check sends HTTPS requests to fixed public addresses. On a
    network that blocks them it always fails, and a monitor loop that
    requires it never polls its job. Setting the key to false skips the
    check, so the loop polls its job directly.
    """

    @staticmethod
    def _config(value):
        """A get_nested that answers jobs.status_check.network_check with
        value (None: unset) and every other key with its default."""

        def get_nested(keys, default_value=None, **_):
            if keys == ('jobs', 'status_check', 'network_check'):
                return default_value if value is None else value
            return default_value

        return patch('sky.jobs.controller.skypilot_config.get_nested',
                     side_effect=get_nested)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('value', [None, True])
    async def test_check_runs_by_default(self, value):
        check = AsyncMock(side_effect=exceptions.NetworkError('down'))
        with self._config(value), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            with pytest.raises(exceptions.NetworkError):
                await controller_module.check_network_connection()
        assert check.await_count == 1

    @pytest.mark.asyncio
    async def test_disabled_check_sends_nothing_and_never_fails(self):
        """With the check off, a loop returns at once even where the check
        would fail, and leaves the process's shared check state alone."""
        check = AsyncMock(side_effect=exceptions.NetworkError('down'))
        with self._config(False), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            for _ in range(3):
                await controller_module.check_network_connection()
        assert check.await_count == 0
        assert controller_module._network_check_ok_at is None
        assert controller_module._network_check_in_flight is None

    @pytest.mark.asyncio
    async def test_setting_is_read_at_call_time(self):
        """The key is read on every call, so each loop follows the config of
        the job it monitors, as the other jobs.status_check keys do."""
        check = AsyncMock()
        with patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=check):
            with self._config(False):
                await controller_module.check_network_connection()
            assert check.await_count == 0
            with self._config(True):
                await controller_module.check_network_connection()
        assert check.await_count == 1

    def test_schema_accepts_the_key(self):
        config = {'jobs': {'status_check': {'network_check': False}}}
        common_utils.validate_schema(config, schemas.get_config_schema(),
                                     'Invalid config: ')
        with pytest.raises(ValueError):
            common_utils.validate_schema(
                {'jobs': {
                    'status_check': {
                        'network_check': 'no'
                    }
                }}, schemas.get_config_schema(), 'Invalid config: ')

    @pytest.mark.parametrize('server_value,client_value,expected', [
        (False, True, False),
        (None, False, True),
    ])
    def test_only_the_server_config_sets_it(self, tmp_path, monkeypatch,
                                            server_value, client_value,
                                            expected):
        # Whether the controller can reach the check's addresses depends on
        # the server's network, so the server drops a client's value and the
        # request (and each job submitted in it) uses the server's.
        server_config = {'jobs': {'status_check': {'min_retries': 5}}}
        if server_value is not None:
            server_config['jobs']['status_check']['network_check'] = (
                server_value)
        config_path = tmp_path / 'config.yaml'
        config_path.write_text(yaml_utils.dump_yaml_str(server_config))
        monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                           str(config_path))
        skypilot_config.reload_config()
        try:
            client_config = {
                'jobs': {
                    'status_check': {
                        'network_check': client_value
                    }
                }
            }
            with skypilot_config.override_skypilot_config(client_config,
                                                          from_loopback=False):
                assert controller_utils.jobs_network_check_enabled() is expected
        finally:
            monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG)
            skypilot_config.reload_config()

    @staticmethod
    def _make_controller():
        """A JobController without __init__ (which needs a DB)."""
        controller = JobController.__new__(JobController)
        controller._job_id = 1
        controller._pool = None
        controller._backend = MagicMock()
        controller.download_log_and_stream = MagicMock()
        controller._get_cluster_job_exit_codes = AsyncMock(return_value=[])
        controller._cleanup_cluster = AsyncMock()
        return controller

    @staticmethod
    def _make_task():
        task = MagicMock()
        task.name = 'test-task'
        task.num_nodes = 1
        return task

    @pytest.mark.asyncio
    async def test_loop_with_check_off_polls_through_transient_errors(self):
        """With the check off and the check failing on every call, the
        monitor loop never calls it, retries transient poll errors within
        the status-check budgets, and records the job's success: no failure
        and no recovery."""
        job_status = AsyncMock(side_effect=[(None, 'connection refused')] * 3 +
                               [(job_lib.JobStatus.SUCCEEDED, None)])
        executor = MagicMock()
        check = AsyncMock(side_effect=exceptions.NetworkError('down'))
        sleeps = 0

        async def bounded_sleep(_):
            # A loop that skips every poll would otherwise spin forever.
            nonlocal sleeps
            sleeps += 1
            if sleeps > 50:
                raise AssertionError('the monitor loop never finished')

        with self._config(False), \
             patch('asyncio.sleep', new=bounded_sleep), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=check), \
             patch('sky.jobs.utils.get_job_status', new=job_status), \
             patch('sky.jobs.utils.try_to_get_job_end_time',
                   return_value=12345.0), \
             patch('sky.jobs.controller._download_logs_from_named_cluster',
                   return_value=True), \
             patch('sky.backends.backend_utils.refresh_cluster_status_handle',
                   return_value=(status_lib.ClusterStatus.UP, MagicMock())), \
             patch('sky.jobs.state.set_succeeded_async',
                   new=AsyncMock()) as set_succeeded, \
             patch('sky.jobs.state.set_failed_async',
                   new=AsyncMock()) as set_failed:
            succeeded = await self._make_controller()._monitor_one_task(
                task_id=0,
                task=self._make_task(),
                cluster_name='test-cluster',
                executor=executor,
                callback_func=MagicMock(),
            )
        assert succeeded is True
        assert check.await_count == 0
        assert job_status.await_count == 4
        set_succeeded.assert_awaited_once()
        set_failed.assert_not_awaited()
        executor.recover.assert_not_called()

    @pytest.mark.asyncio
    async def test_loop_with_check_on_never_polls_while_check_fails(self):
        """By default, a loop whose network check always fails never polls
        its job: the case the setting exists for."""
        job_status = AsyncMock(return_value=(job_lib.JobStatus.SUCCEEDED, None))
        sleeps = 0

        async def fake_sleep(_):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 10:
                raise asyncio.CancelledError()

        check = AsyncMock(side_effect=exceptions.NetworkError('down'))
        with self._config(None), \
             patch('asyncio.sleep', new=fake_sleep), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection', new=check), \
             patch('sky.jobs.utils.get_job_status', new=job_status):
            with pytest.raises(asyncio.CancelledError):
                await self._make_controller()._monitor_one_task(
                    task_id=0,
                    task=self._make_task(),
                    cluster_name='test-cluster',
                    executor=MagicMock(),
                    callback_func=MagicMock(),
                )
        assert check.await_count > 1
        assert job_status.await_count == 0

    @pytest.mark.parametrize('pool,value,expect_check', [
        (True, None, True),
        (True, False, False),
        (False, False, True),
    ])
    def test_pool_status_follows_the_setting(self, pool, value, expect_check):
        """Pools run on the jobs controller, so pool status skips its
        synchronous network check when the setting is off. Service status
        always checks."""
        # pylint: disable=import-outside-toplevel
        from sky.serve.server import impl as serve_impl

        check = MagicMock(side_effect=exceptions.NetworkError('down'))
        with self._config(value), \
             patch.object(serve_impl.backend_utils,
                          'check_network_connection', new=check), \
             patch.object(serve_impl.backend_utils,
                          'is_controller_accessible',
                          side_effect=RuntimeError('reached controller')):
            with pytest.raises(RuntimeError) as exc_info:
                serve_impl.status(pool=pool)
        if expect_check:
            check.assert_called_once()
            assert 'due to network error' in str(exc_info.value)
        else:
            check.assert_not_called()
            assert 'reached controller' in str(exc_info.value)


class TestAddK8sAnnotations:
    """Tests for _add_k8s_annotations.

    The function stamps two pod annotations onto every resource. It must add
    only those annotations: it used to pass the resource's whole config as the
    override to Resources.copy(), which overlays the config on top of itself.
    """

    def _make_task(self, pod_config):
        task = task_lib.Task(name='test-task', run='echo hi')
        task.set_resources(
            sky.Resources(cpus=2,
                          _cluster_config_overrides={
                              'kubernetes': {
                                  'pod_config': pod_config
                              }
                          }))
        return task

    @staticmethod
    def _pod_config(resource_or_task):
        # Index through a list regardless of collection type.
        resource = resource_or_task
        if isinstance(resource_or_task, task_lib.Task):
            resource = list(resource_or_task.resources)[0]
        return resource.cluster_config_overrides['kubernetes']['pod_config']

    @pytest.mark.parametrize('resource_type,config_key', [(set, 'any_of'),
                                                          (list, 'ordered')])
    def test_resource_collection_type_preserved(self, resource_type,
                                                config_key):
        """Adding annotations must not change any_of/ordered semantics."""
        task = task_lib.Task(name='test-task', run='echo hi')
        resources = [sky.Resources(cpus=1), sky.Resources(cpus=2)]
        task.set_resources(resource_type(resources))

        controller_module._add_k8s_annotations(task, job_id=1)

        assert isinstance(task.resources, resource_type)
        assert config_key in task.get_resource_config()
        if resource_type is list:
            assert [resource.cpus for resource in task.resources] == ['1', '2']

    def test_lists_without_patch_merge_key_not_duplicated(self):
        """Lists appended by the merge must not be doubled."""
        task = self._make_task({
            'spec': {
                'tolerations': [{
                    'key': 'nvidia.com/gpu',
                    'operator': 'Exists'
                }],
                'dnsConfig': {
                    'nameservers': ['1.1.1.1']
                },
            }
        })

        controller_module._add_k8s_annotations(task, job_id=1)

        spec = self._pod_config(task)['spec']
        assert spec['tolerations'] == [{
            'key': 'nvidia.com/gpu',
            'operator': 'Exists'
        }]
        assert spec['dnsConfig']['nameservers'] == ['1.1.1.1']

    def test_original_resource_config_not_mutated(self):
        """The annotations must not leak into the resource we copied from."""
        task = self._make_task({'spec': {'runtimeClassName': 'nvidia'}})
        original_resource = list(task.resources)[0]

        controller_module._add_k8s_annotations(task, job_id=1)

        assert 'metadata' not in self._pod_config(original_resource)

    def test_empty_image_pull_secrets_preserved(self):
        """A task clearing imagePullSecrets must not break the job loop."""
        task = self._make_task({
            'spec': {
                'containers': [{
                    'imagePullPolicy': 'IfNotPresent'
                }],
                'imagePullSecrets': [],
            }
        })

        controller_module._add_k8s_annotations(task, job_id=1)

        spec = self._pod_config(task)['spec']
        assert spec['imagePullSecrets'] == []
        assert spec['containers'] == [{'imagePullPolicy': 'IfNotPresent'}]

    def test_annotations_added_without_dropping_existing_ones(self):
        task = self._make_task(
            {'metadata': {
                'annotations': {
                    'user': 'annotation'
                }
            }})

        controller_module._add_k8s_annotations(task, job_id=384)

        assert self._pod_config(task)['metadata']['annotations'] == {
            'user': 'annotation',
            'skypilot-managed-job-id': '384',
            'skypilot-managed-job-name': 'test-task',
        }

    def test_repeated_calls_are_idempotent(self):
        """Every emergency-recovery retry re-runs this on the same task."""
        task = self._make_task({
            'spec': {
                'tolerations': [{
                    'key': 'nvidia.com/gpu',
                    'operator': 'Exists'
                }]
            }
        })

        controller_module._add_k8s_annotations(task, job_id=1)
        after_first = copy.deepcopy(self._pod_config(task))
        controller_module._add_k8s_annotations(task, job_id=1)

        assert self._pod_config(task) == after_first


class TestJobGroupOnRecoveryNetworking:
    """on_recovery re-runs networking setup after a task recovers.

    Failures on the recovered task's OWN nodes are fatal
    (ClusterSetUpError -> FAILED_SETUP): its fresh pod has no DNS
    updater or readiness marker, so without setup its networking wait
    would stall and fail minutes later with a generic message.
    Peer-only failures must NOT fail the task: a healthy peer's running
    updater short-circuits the re-push, so a failing peer is usually
    itself mid-recovery (simultaneous preemption) and its own recovery
    re-runs this setup.
    """

    async def _captured_on_recovery(self,
                                    setup_failures,
                                    inter_connection_enabled=True,
                                    self_delivering=False):
        """Run _monitor_job_group_task with a fake executor, return the
        captured on_recovery callback invoked under patches."""
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._dag = MagicMock()
        controller._dag.inter_connection_enabled = MagicMock(
            return_value=inter_connection_enabled)
        task = MagicMock()
        task.name = 'job-a'
        peer = MagicMock()
        peer.name = 'job-b'

        captured = {}

        async def fake_monitor_task(**kwargs):
            captured['on_recovery'] = kwargs['on_recovery']
            return True

        executor = MagicMock()
        executor.monitor_task = fake_monitor_task

        with patch('sky.jobs.controller.job_group_networking') as net, \
             patch('sky.jobs.controller.managed_job_utils') as utils, \
             patch('sky.jobs.controller.global_user_state') as gus:
            net.setup_job_group_networking = AsyncMock(
                return_value=setup_failures)
            # Non-None marks the recovered task as self-delivering
            # (inline task.run prelude owns its updater delivery).
            net.dns_addresses_for_task.return_value = (
                ['inline-addr'] if self_delivering else None)
            utils.generate_managed_job_cluster_name.side_effect = (
                lambda name, job_id: f'{name}-{job_id}')
            gus.get_handle_from_cluster_name.return_value = MagicMock()

            result = await JobController._monitor_job_group_task(
                controller, 0, task, 'cluster-a', executor, 'group',
                [(task, MagicMock()), (peer, MagicMock())])
            assert result is True
            error = None
            try:
                await captured['on_recovery']()
            except Exception as e:  # pylint: disable=broad-except
                error = e
            return net, error

    @pytest.mark.asyncio
    async def test_no_failures_no_error(self):
        net, error = await self._captured_on_recovery(setup_failures=[])
        assert error is None
        net.setup_job_group_networking.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_own_node_failure_raises_cluster_setup_error(self):
        from sky import exceptions
        _, error = await self._captured_on_recovery(setup_failures=[
            job_group_networking.SetupFailure('job-a', 'job-a-0',
                                              'K8s DNS updater failed')
        ])
        assert isinstance(error, exceptions.ClusterSetUpError)
        assert 'job-a' in str(error)
        assert 'K8s DNS updater failed' in str(error)

    @pytest.mark.asyncio
    async def test_peer_only_failure_does_not_raise(self):
        # Simultaneous preemption: the peer is down awaiting its own
        # recovery; failing this task for it would turn every
        # multi-task preemption into a group failure.
        _, error = await self._captured_on_recovery(setup_failures=[
            job_group_networking.SetupFailure('job-b', 'job-b-0',
                                              'K8s DNS updater failed')
        ])
        assert error is None

    @pytest.mark.asyncio
    async def test_mixed_failures_raise(self):
        from sky import exceptions
        _, error = await self._captured_on_recovery(setup_failures=[
            job_group_networking.SetupFailure('job-b', 'job-b-0', 'peer down'),
            job_group_networking.SetupFailure('job-a', 'job-a-1', 'timeout')
        ])
        assert isinstance(error, exceptions.ClusterSetUpError)

    @pytest.mark.asyncio
    async def test_self_delivering_own_failure_does_not_raise(self):
        # An inline (self-delivering) task's relaunched run prelude
        # starts its own updater; the controller push is a best-effort
        # top-up in every phase (Phase 3 skips such tasks entirely), so
        # a push failure on its own nodes must not be fatal either --
        # the prelude may well have succeeded.
        _, error = await self._captured_on_recovery(setup_failures=[
            job_group_networking.SetupFailure('job-a', 'job-a-0',
                                              'exec transport broken')
        ],
                                                    self_delivering=True)
        assert error is None

    @pytest.mark.asyncio
    async def test_disabled_inter_connection_skips_setup(self):
        net, error = await self._captured_on_recovery(
            setup_failures=[], inter_connection_enabled=False)
        assert error is None
        net.setup_job_group_networking.assert_not_awaited()


class TestOnRecoveryIncludesInlineTasks:
    """on_recovery must refresh ALL group tasks, including tasks that
    inline their DNS delivery in task.run.

    The inline/push split exists only in Phase 3 (initial delivery,
    where the inline prelude will do the job itself). Post-recovery,
    inline tasks go through the same push path as everyone else -- same
    retries, same own-vs-peer classification -- and the PID-file-guarded
    start makes the controller push race-safe against the recovered
    task's own prelude. Guard against anyone 'harmonizing' on_recovery
    with Phase 3's inline skip.
    """

    @pytest.mark.asyncio
    async def test_setup_receives_every_group_task(self):
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._dag = MagicMock()
        controller._dag.inter_connection_enabled = MagicMock(return_value=True)
        task = MagicMock()
        task.name = 'job-a'
        inline_peer = MagicMock()
        inline_peer.name = 'job-inline'

        captured = {}

        async def fake_monitor_task(**kwargs):
            captured['on_recovery'] = kwargs['on_recovery']
            return True

        executor = MagicMock()
        executor.monitor_task = fake_monitor_task

        with patch('sky.jobs.controller.job_group_networking') as net, \
             patch('sky.jobs.controller.managed_job_utils') as utils, \
             patch('sky.jobs.controller.global_user_state') as gus:
            net.setup_job_group_networking = AsyncMock(return_value=[])
            # Even if the peer inlines its DNS delivery, on_recovery must
            # not use dns_addresses_for_task to filter the push list (it
            # is only consulted for fatality classification, and only
            # when the recovered task's own nodes failed).
            net.dns_addresses_for_task.return_value = ['inline-addr']
            utils.generate_managed_job_cluster_name.side_effect = (
                lambda name, job_id: f'{name}-{job_id}')
            gus.get_handle_from_cluster_name.return_value = MagicMock()

            await JobController._monitor_job_group_task(
                controller, 0, task, 'cluster-a', executor, 'group',
                [(task, MagicMock()), (inline_peer, MagicMock())])
            await captured['on_recovery']()

            net.setup_job_group_networking.assert_awaited_once()
            _, passed_handles = (net.setup_job_group_networking.await_args.args)
            passed_tasks = [t for t, _ in passed_handles]
            assert passed_tasks == [task, inline_peer]
            net.dns_addresses_for_task.assert_not_called()


class TestOnRecoveryClusterSetUpErrorHandling:
    """ClusterSetUpError from a Job Group's on_recovery callback must be
    converted at the _monitor_one_task call site into a terminal
    FAILED_SETUP (with the real reason) + return False.

    Letting it propagate instead would terminate the Phase 4 monitor
    asyncio.Task with an exception, which the Phase 4 collection loop
    swallows into task_results with no terminal state ever set for the
    task -- run()'s finally would then mislabel the still-RUNNING task
    as CANCELLED, with the failure reason existing only in controller
    logs.
    """

    @pytest.mark.asyncio
    async def test_sets_failed_setup_and_returns_false(self):
        from sky import exceptions

        controller = JobController.__new__(JobController)
        controller._job_id = 1
        controller._pool = None
        controller._backend = MagicMock()
        controller._cleanup_cluster = AsyncMock()
        # __new__ skips __init__; cost accounting no-ops when unset.
        controller._job_costs = None

        mock_task = MagicMock()
        mock_task.name = 'test-task'
        mock_task.num_nodes = 1

        executor = MagicMock()
        executor.recover = AsyncMock(return_value=12345.0)

        on_recovery = AsyncMock(
            side_effect=exceptions.ClusterSetUpError('networking gone'))

        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('sky.backends.backend_utils.refresh_cluster_status_handle',
                   return_value=(None, None)), \
             patch('sky.jobs.state.get_job_status_with_task_id_async',
                   new=AsyncMock(return_value=managed_job_state.
                                 ManagedJobStatus.RECOVERING)), \
             patch('sky.jobs.state.set_recovered_async', new=AsyncMock()), \
             patch('sky.jobs.state.set_failed_async',
                   new=AsyncMock()) as mock_set_failed:
            succeeded = await controller._monitor_one_task(
                task_id=0,
                task=mock_task,
                cluster_name='test-cluster',
                executor=executor,
                callback_func=MagicMock(),
                force_transit_to_recovering=True,
                on_recovery=on_recovery,
            )

        assert succeeded is False
        on_recovery.assert_awaited_once()
        mock_set_failed.assert_awaited_once()
        kwargs = mock_set_failed.call_args.kwargs
        assert (kwargs['failure_type'] ==
                managed_job_state.ManagedJobStatus.FAILED_SETUP)
        assert 'networking gone' in kwargs['failure_reason']


class TestJobGroupCleanupClusters:
    """_cleanup_job_group_clusters must clean every member, in parallel.

    The gang-admission retry loop will call this once per failed attempt
    (today it runs once per job), so per-cluster failures must not skip
    the remaining teardowns, and N members must not tear down serially.
    """

    def _make_controller(self):
        controller = MagicMock(spec=JobController)
        return controller

    @pytest.mark.asyncio
    async def test_one_failure_does_not_skip_others(self):
        controller = self._make_controller()
        cleaned = []

        async def cleanup_cluster(name):
            if name == 'cluster-b':
                raise RuntimeError('teardown boom')
            cleaned.append(name)

        controller._cleanup_cluster = AsyncMock(side_effect=cleanup_cluster)
        # Must not raise despite cluster-b failing.
        await JobController._cleanup_job_group_clusters(
            controller, ['cluster-a', 'cluster-b', None, 'cluster-c'])
        assert sorted(cleaned) == ['cluster-a', 'cluster-c']
        # None entries (terminal tasks) are skipped, not passed through.
        awaited_names = [
            call.args[0] for call in controller._cleanup_cluster.await_args_list
        ]
        assert None not in awaited_names
        assert sorted(awaited_names) == ['cluster-a', 'cluster-b', 'cluster-c']

    @pytest.mark.asyncio
    async def test_cleanup_runs_in_parallel(self):
        controller = self._make_controller()
        active = 0
        max_active = 0

        async def cleanup_cluster(name):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1

        controller._cleanup_cluster = AsyncMock(side_effect=cleanup_cluster)
        await JobController._cleanup_job_group_clusters(
            controller, ['cluster-a', 'cluster-b', 'cluster-c'])
        assert max_active == 3, (
            f'expected all 3 teardowns in flight together, saw {max_active}')


class TestJobGroupPhase2FailurePropagation:
    """A Phase-2 sync failure propagates cleanly, with no teardown.

    Phase 2 of _run_job_group (fetch handles + set RUNNING) runs after all
    member clusters are up. Two properties are pinned:
    - the sibling sync coros are not cancelled mid-write (gather collects
      exceptions instead of aborting on the first one), and
    - member clusters are deliberately NOT torn down: the failure is
      controller/DB-side and propagates to emergency recovery, whose
      re-entry reconciles against the live clusters (a teardown paired
      with a retryable error would strand re-entry with RUNNING/STARTING
      rows it cannot relaunch and an empty handle list that disables the
      networking re-push).
    """

    def _make_tasks(self):
        tasks = []
        for name in ('job-a', 'job-b'):
            task = MagicMock()
            task.name = name
            task.envs = {}
            tasks.append(task)
        return tasks

    def _make_controller(self, tasks):
        controller = MagicMock(spec=JobController)
        controller._job_id = 1
        controller._pool = None
        controller._dag = MagicMock()
        controller._dag.name = 'group'
        controller._dag.tasks = tasks
        executors = [MagicMock(), MagicMock()]
        for executor in executors:
            executor.launch = AsyncMock(return_value=123.0)
        controller._prepare_job_group_task_for_launch = AsyncMock(
            side_effect=[('cluster-a', executors[0]), ('cluster-b',
                                                       executors[1])])
        controller._cleanup_job_group_clusters = AsyncMock()
        return controller

    @pytest.mark.asyncio
    async def test_phase2_failure_propagates_without_teardown(self):
        tasks = self._make_tasks()
        controller = self._make_controller(tasks)

        sibling_synced = []

        async def set_started(job_id, task_id, start_time, callback_func):
            del job_id, start_time, callback_func
            if task_id == 0:
                raise RuntimeError('phase2 db boom')
            # Prove the sibling's write is not cancelled by task 0's
            # failure: it must run to completion before teardown starts.
            await asyncio.sleep(0.02)
            sibling_synced.append(task_id)

        with patch('sky.jobs.controller.managed_job_runtime') as runtime, \
             patch('sky.jobs.controller.managed_job_state') as state, \
             patch('sky.jobs.controller.managed_job_utils'), \
             patch('sky.jobs.controller.global_user_state'), \
             patch('sky.jobs.controller.context') as ctx:
            runtime.is_registered.return_value = False
            state.get_job_status_with_task_id_async = AsyncMock(
                return_value=None)
            state.set_started_async = AsyncMock(side_effect=set_started)
            ctx.contextual_async = lambda f: f

            with pytest.raises(RuntimeError, match='phase2 db boom'):
                await JobController._run_job_group(controller)

        controller._cleanup_job_group_clusters.assert_not_awaited()
        assert sibling_synced == [1]

    @pytest.mark.asyncio
    async def test_phase2_multiple_failures_raise_first(self):
        """Multiple member failures raise the first error, no teardown."""
        tasks = self._make_tasks()
        controller = self._make_controller(tasks)

        async def set_started(job_id, task_id, start_time, callback_func):
            del job_id, start_time, callback_func
            raise RuntimeError(f'task {task_id} db boom')

        with patch('sky.jobs.controller.managed_job_runtime') as runtime, \
             patch('sky.jobs.controller.managed_job_state') as state, \
             patch('sky.jobs.controller.managed_job_utils'), \
             patch('sky.jobs.controller.global_user_state'), \
             patch('sky.jobs.controller.context') as ctx:
            runtime.is_registered.return_value = False
            state.get_job_status_with_task_id_async = AsyncMock(
                return_value=None)
            state.set_started_async = AsyncMock(side_effect=set_started)
            ctx.contextual_async = lambda f: f

            with pytest.raises(RuntimeError, match='task 0 db boom'):
                await JobController._run_job_group(controller)

        controller._cleanup_job_group_clusters.assert_not_awaited()


class TestRunJobLoopTransientDbErrors:
    """asyncio.sleep is patched to record each backoff and advance the fake
    clock that the retry deadline reads."""

    @staticmethod
    def _db_error() -> sqlalchemy.exc.OperationalError:
        return sqlalchemy.exc.OperationalError(
            'SELECT 1', {},
            Exception('server closed the connection unexpectedly'))

    @pytest.fixture
    def sleeps(self, monkeypatch) -> List[float]:
        now = [1_000_000.0]
        slept: List[float] = []

        async def _fake_sleep(seconds):
            slept.append(seconds)
            now[0] += seconds

        monkeypatch.setattr(asyncio, 'sleep', _fake_sleep)
        monkeypatch.setattr(time, 'monotonic', lambda: now[0])
        return slept

    @pytest.fixture
    def manager(self, monkeypatch) -> ControllerManager:
        manager = ControllerManager('test-uuid')
        manager.starting.add(1)
        manager._cleanup = AsyncMock()
        manager._download_logs_for_cancelled_job = AsyncMock()

        job_controller = MagicMock()
        job_controller.load_dag = AsyncMock()
        job_controller.run = AsyncMock()
        monkeypatch.setattr(controller_module, 'JobController',
                            MagicMock(return_value=job_controller))
        monkeypatch.setattr(controller_module.context, 'get',
                            MagicMock(return_value=MagicMock()))
        monkeypatch.setattr(controller_module.file_content_utils,
                            'get_job_env_content', MagicMock(return_value=None))
        monkeypatch.setattr(controller_module.usage_lib,
                            'install_fresh_messages_for_current_context',
                            MagicMock())
        dag = MagicMock()
        dag.tasks = [MagicMock()]
        monkeypatch.setattr(controller_module, '_get_dag',
                            MagicMock(return_value=dag))
        monkeypatch.setattr(managed_job_utils, 'event_callback_func',
                            MagicMock(return_value=None))
        monkeypatch.setattr(managed_job_state, 'set_failed_async', AsyncMock())
        monkeypatch.setattr(managed_job_state, 'set_cancelled_async',
                            AsyncMock())
        monkeypatch.setattr(managed_job_state, 'set_cancelling_async',
                            AsyncMock())
        monkeypatch.setattr(
            managed_job_state, 'get_all_task_ids_statuses_async',
            AsyncMock(
                return_value=[(0, managed_job_state.ManagedJobStatus.RUNNING)]))
        monkeypatch.setattr(
            managed_job_state, 'get_status_async',
            AsyncMock(
                return_value=managed_job_state.ManagedJobStatus.SUCCEEDED))
        monkeypatch.setattr(managed_job_state, 'finalize_job_done_async',
                            AsyncMock())
        monkeypatch.setattr(managed_job_state, 'reset_jobs_for_recovery_batch',
                            MagicMock(return_value=[1]))
        monkeypatch.setattr(managed_job_state,
                            'fail_job_controller_initialization',
                            MagicMock(return_value=True))
        return manager

    @pytest.mark.asyncio
    @pytest.mark.parametrize('step', ['cleanup', 'finalize'])
    async def test_transient_db_error_is_retried(self, manager, sleeps, step):
        target = (manager._cleanup if step == 'cleanup' else
                  managed_job_state.finalize_job_done_async)
        target.side_effect = [self._db_error(), self._db_error(), None]

        await manager.run_job_loop(1, 'job.log')

        assert target.await_count == 3
        assert len(sleeps) == 2
        managed_job_state.set_failed_async.assert_not_awaited()
        managed_job_state.finalize_job_done_async.assert_awaited_with(
            1, cancelling=False, callback_func=None)
        assert 1 not in manager.job_tasks

    @pytest.mark.asyncio
    async def test_env_load_error_finalizes_job(self, manager):
        controller_module.file_content_utils.get_job_env_content.side_effect = (
            RuntimeError('db pool exhausted'))

        with pytest.raises(RuntimeError, match='db pool exhausted'):
            await manager.run_job_loop(1, 'job.log')

        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=False, callback_func=None)
        assert 1 not in manager.starting

    @pytest.mark.asyncio
    async def test_log_setup_error_finalizes_job(self, manager):
        controller_module.context.get.return_value.redirect_log.side_effect = (
            RuntimeError('log setup failed'))

        with pytest.raises(RuntimeError, match='log setup failed'):
            await manager.run_job_loop(1, 'job.log')

        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=False, callback_func=None)
        assert 1 not in manager.starting

    @pytest.mark.asyncio
    @pytest.mark.usefixtures('_mock_managed_jobs_db_conn')
    async def test_log_setup_error_reaches_done_in_real_state(
            self, monkeypatch):
        job_id = managed_job_state.set_job_info_without_job_id(
            name='job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user')
        managed_job_state.set_pending(job_id,
                                      task_id=0,
                                      task_name='task',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.scheduler_set_waiting([job_id], '/tmp/dag.yaml',
                                                '/tmp/user.yaml', '/tmp/env',
                                                None, 100)

        manager = ControllerManager('test-uuid')
        manager.starting.add(job_id)
        manager._cleanup = AsyncMock()
        claimed = await managed_job_state.get_waiting_job_async(
            manager._pid, manager._pid_started_at)
        assert claimed is not None
        assert claimed['job_id'] == job_id

        ctx = MagicMock()
        ctx.redirect_log.side_effect = RuntimeError('log setup failed')
        monkeypatch.setattr(controller_module.context, 'get',
                            MagicMock(return_value=ctx))

        with pytest.raises(RuntimeError, match='log setup failed'):
            await manager.run_job_loop(job_id, 'job.log')

        assert (managed_job_state.get_status(job_id) ==
                managed_job_state.ManagedJobStatus.FAILED_CONTROLLER)
        assert (managed_job_state.get_job_schedule_state(job_id) ==
                managed_job_state.ManagedJobScheduleState.DONE)
        assert job_id not in manager.starting

    @pytest.mark.asyncio
    @pytest.mark.usefixtures('_mock_managed_jobs_db_conn')
    @pytest.mark.parametrize('lost_ack', [False, True])
    async def test_wrapper_failure_fails_claimed_job(self, monkeypatch,
                                                     tmp_path, sleeps,
                                                     lost_ack):
        job_id = managed_job_state.set_job_info_without_job_id(
            name='job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user')
        managed_job_state.set_pending(job_id,
                                      task_id=0,
                                      task_name='task',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.scheduler_set_waiting([job_id], '/tmp/dag.yaml',
                                                '/tmp/user.yaml', '/tmp/env',
                                                None, 100)
        next_job_id = managed_job_state.set_job_info_without_job_id(
            name='next-job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user')
        managed_job_state.set_pending(next_job_id,
                                      task_id=0,
                                      task_name='task',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.scheduler_set_waiting([next_job_id], '/tmp/dag.yaml',
                                                '/tmp/user.yaml', '/tmp/env',
                                                None, 100)
        manager = ControllerManager('test-uuid')
        claimed = await managed_job_state.get_waiting_job_async(
            manager._pid, manager._pid_started_at)
        assert claimed is not None
        assert claimed['job_id'] == job_id

        async def fail_before_ready(*args, **kwargs):
            del args, kwargs
            raise RuntimeError('context initialization failed')

        real_fail = managed_job_state.fail_job_controller_initialization
        attempts = 0

        def flaky_fail(job, reason):
            nonlocal attempts
            attempts += 1
            if lost_ack and attempts == 1:
                assert real_fail(job, reason)
                raise self._db_error()
            if not lost_ack and attempts <= 6:
                raise self._db_error()
            return real_fail(job, reason)

        monkeypatch.setattr(manager, 'run_job_loop', fail_before_ready)
        monkeypatch.setattr(managed_job_state,
                            'fail_job_controller_initialization', flaky_fail)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()
        signal_path = signal_dir / str(job_id)
        signal_path.write_text('cancel')
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(signal_dir))

        await manager.start_job(job_id)

        assert attempts == (2 if lost_ack else 7)
        assert len(sleeps) == (1 if lost_ack else 6)
        assert not signal_path.exists()
        assert (managed_job_state.get_job_schedule_state(job_id) ==
                managed_job_state.ManagedJobScheduleState.DONE)
        assert (managed_job_state.get_status(job_id) ==
                managed_job_state.ManagedJobStatus.FAILED_CONTROLLER)
        assert 'manual cleanup' in managed_job_state.get_failure_reason(job_id)
        next_job = await managed_job_state.get_waiting_job_async(
            manager._pid, manager._pid_started_at)
        assert next_job is not None
        assert next_job['job_id'] == next_job_id
        assert job_id not in manager.starting
        assert job_id not in manager.job_tasks

    @pytest.mark.asyncio
    @pytest.mark.usefixtures('_mock_managed_jobs_db_conn')
    @pytest.mark.parametrize('failure_stage', ['read', 'restore'])
    async def test_env_load_failure_fails_without_cleanup(
            self, monkeypatch, tmp_path, sleeps, failure_stage):
        job_id = managed_job_state.set_job_info_without_job_id(
            name='job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user')
        managed_job_state.set_pending(job_id,
                                      task_id=0,
                                      task_name='task',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.scheduler_set_waiting([job_id], '/tmp/dag.yaml',
                                                '/tmp/user.yaml', '/tmp/env',
                                                None, 100)
        manager = ControllerManager('test-uuid')
        manager._cleanup = AsyncMock()
        claimed = await managed_job_state.get_waiting_job_async(
            manager._pid, manager._pid_started_at)
        assert claimed is not None
        assert claimed['job_id'] == job_id
        if failure_stage == 'read':
            monkeypatch.setattr(
                controller_module.file_content_utils, 'get_job_env_content',
                MagicMock(side_effect=RuntimeError('invalid job env')))
        else:
            monkeypatch.setattr(
                controller_module.file_content_utils, 'get_job_env_content',
                MagicMock(return_value='SKYPILOT_CONFIG=/tmp/job.yaml'))
            monkeypatch.setattr(
                controller_module.file_content_utils, 'restore_job_config_file',
                MagicMock(side_effect=RuntimeError('restore failed')))
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        await manager.start_job(job_id)

        assert (managed_job_state.get_job_schedule_state(job_id) ==
                managed_job_state.ManagedJobScheduleState.DONE)
        assert (managed_job_state.get_status(job_id) ==
                managed_job_state.ManagedJobStatus.FAILED_CONTROLLER)
        assert 'manual cleanup' in managed_job_state.get_failure_reason(job_id)
        manager._cleanup.assert_not_awaited()
        assert not sleeps

    @pytest.mark.asyncio
    async def test_env_load_retries_past_default_budget(self, manager, sleeps,
                                                        monkeypatch, tmp_path):
        env_reader = MagicMock(side_effect=[self._db_error()] * 6 + [None])
        monkeypatch.setattr(controller_module.file_content_utils,
                            'get_job_env_content', env_reader)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        await manager.start_job(1)

        assert env_reader.call_count == 7
        assert len(sleeps) == 6
        managed_job_state.finalize_job_done_async.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_config_restore_retries_past_default_budget(
            self, manager, sleeps, monkeypatch, tmp_path):
        restore = MagicMock(side_effect=[self._db_error()] * 6 + [None])
        controller_module.file_content_utils.get_job_env_content.return_value = (
            'SKYPILOT_CONFIG=/tmp/job-config.yaml')
        monkeypatch.setattr(controller_module.file_content_utils,
                            'restore_job_config_file', restore)
        monkeypatch.setattr(controller_module.skypilot_config, 'reload_config',
                            MagicMock())
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        await manager.start_job(1)

        assert restore.call_count == 7
        assert len(sleeps) == 6
        managed_job_state.finalize_job_done_async.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_config_reload_retries_past_default_budget(
            self, manager, sleeps, monkeypatch, tmp_path):
        reload_config = MagicMock(side_effect=[self._db_error()] * 6 + [None])
        controller_module.file_content_utils.get_job_env_content.return_value = (
            'SKYPILOT_CONFIG=/tmp/job-config.yaml')
        monkeypatch.setattr(controller_module.file_content_utils,
                            'restore_job_config_file', MagicMock())
        monkeypatch.setattr(controller_module.skypilot_config, 'reload_config',
                            reload_config)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        await manager.start_job(1)

        assert reload_config.call_count == 7
        assert len(sleeps) == 6
        managed_job_state.finalize_job_done_async.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures('_mock_managed_jobs_db_conn')
    async def test_cancel_during_wrapper_failure_reaches_failed_done(
            self, monkeypatch, tmp_path):
        job_id = managed_job_state.set_job_info_without_job_id(
            name='job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user')
        managed_job_state.set_pending(job_id,
                                      task_id=0,
                                      task_name='task',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.scheduler_set_waiting([job_id], '/tmp/dag.yaml',
                                                '/tmp/user.yaml', '/tmp/env',
                                                None, 100)
        manager = ControllerManager('test-uuid')
        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()
        callback = AsyncMock()
        starts = 0

        async def fail_and_signal(*args, **kwargs):
            nonlocal starts
            del args, kwargs
            starts += 1
            (signal_dir / str(job_id)).write_text('', encoding='utf-8')
            raise RuntimeError('context initialization failed')

        sleep_calls = 0
        real_sleep = asyncio.sleep

        async def stop_monitor(seconds):
            nonlocal sleep_calls
            if seconds == 0:
                await real_sleep(0)
                return
            sleep_calls += 1
            if sleep_calls > 1:
                raise asyncio.CancelledError()

        monkeypatch.setattr(manager, 'run_job_loop', fail_and_signal)
        monkeypatch.setattr(managed_job_utils, 'event_callback_func',
                            MagicMock(return_value=callback))
        monkeypatch.setattr(asyncio, 'sleep', stop_monitor)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(signal_dir))

        with pytest.raises(asyncio.CancelledError):
            await manager.monitor_loop()

        assert starts == 1
        assert (managed_job_state.get_job_schedule_state(job_id) ==
                managed_job_state.ManagedJobScheduleState.DONE)
        assert (managed_job_state.get_status(job_id) ==
                managed_job_state.ManagedJobStatus.FAILED_CONTROLLER)
        assert not (signal_dir / str(job_id)).exists()
        callback.assert_not_awaited()
        assert sleep_calls == 2

    @pytest.mark.asyncio
    async def test_start_job_tracks_initialization_task(self, manager,
                                                        monkeypatch, tmp_path):
        entered = asyncio.Event()
        allow_lifecycle = asyncio.Event()
        blocker = asyncio.Event()
        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()

        async def initializing(job_id, log_file, pool, lifecycle_started):
            del job_id, log_file, pool
            entered.set()
            await allow_lifecycle.wait()
            lifecycle_started.set()
            await blocker.wait()

        monkeypatch.setattr(manager, 'run_job_loop', initializing)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(signal_dir))

        start_task = asyncio.create_task(manager.start_job(2))
        await entered.wait()
        signal_path = signal_dir / '2'
        signal_path.write_text('', encoding='utf-8')
        real_sleep = asyncio.sleep

        async def stop_cancel_loop(seconds):
            del seconds
            raise asyncio.CancelledError()

        monkeypatch.setattr(asyncio, 'sleep', stop_cancel_loop)
        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()

        assert 2 not in manager.job_tasks
        assert signal_path.exists()

        allow_lifecycle.set()
        await start_task
        assert 2 in manager.job_tasks
        assert not manager.job_tasks[2].done()

        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()
        await real_sleep(0)

        assert manager.job_tasks[2].cancelled()
        assert not signal_path.exists()
        del manager.job_tasks[2]

    @pytest.mark.asyncio
    async def test_cancel_signal_waits_for_environment_setup(
            self, manager, monkeypatch, tmp_path):
        env_loading = asyncio.Event()
        env_blocker = asyncio.Event()
        running = asyncio.Event()
        run_blocker = asyncio.Event()
        real_to_thread = asyncio.to_thread
        events = []
        job_env = {}
        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()

        async def to_thread(func, *args, **kwargs):
            if func is controller_module.file_content_utils.get_job_env_content:
                env_loading.set()
                await env_blocker.wait()
            return await real_to_thread(func, *args, **kwargs)

        async def run():
            running.set()
            await run_blocker.wait()

        async def stop_cancel_loop(seconds):
            del seconds
            raise asyncio.CancelledError()

        def record(stage):
            events.append((stage, dict(job_env)))

        controller_module.context.get.return_value.override_envs.side_effect = (
            job_env.update)
        controller_module.file_content_utils.get_job_env_content.return_value = (
            'SKYPILOT_CONFIG=/tmp/job-config.yaml\nJOB_OWNER=recovered-user')
        monkeypatch.setattr(
            controller_module.file_content_utils, 'restore_job_config_file',
            MagicMock(side_effect=lambda *args, **kwargs: record('restore')))
        monkeypatch.setattr(
            controller_module.skypilot_config, 'reload_config',
            MagicMock(side_effect=lambda *args, **kwargs: record('reload')))
        controller_module.JobController.return_value.run.side_effect = run
        manager._download_logs_for_cancelled_job.side_effect = (
            lambda *args, **kwargs: record('download'))
        manager._cleanup.side_effect = (
            lambda *args, **kwargs: record('cleanup'))
        monkeypatch.setattr(asyncio, 'to_thread', to_thread)
        monkeypatch.setattr(asyncio, 'sleep', stop_cancel_loop)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(signal_dir))

        start_task = asyncio.create_task(manager.start_job(1))
        await env_loading.wait()
        signal_path = signal_dir / '1'
        signal_path.write_text('', encoding='utf-8')
        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()

        assert signal_path.exists()
        env_blocker.set()
        await start_task
        await running.wait()

        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()
        task = manager.job_tasks[1]
        with pytest.raises(asyncio.CancelledError):
            await task

        assert [stage for stage, _ in events
               ] == ['restore', 'reload', 'download', 'cleanup']
        assert all(
            env == {
                'SKYPILOT_CONFIG': '/tmp/job-config.yaml',
                'JOB_OWNER': 'recovered-user'
            } for _, env in events)

    @pytest.mark.asyncio
    async def test_monitor_continues_when_job_fails_before_lifecycle_ready(
            self, manager, monkeypatch, tmp_path):
        blocker = asyncio.Event()
        unrelated_task = asyncio.create_task(blocker.wait())
        manager.job_tasks[2] = unrelated_task

        async def fail_before_ready(*args, **kwargs):
            del args, kwargs
            raise RuntimeError('context initialization failed')

        monkeypatch.setattr(manager, 'run_job_loop', fail_before_ready)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        monkeypatch.setattr(
            managed_job_state, 'get_waiting_job_async',
            AsyncMock(side_effect=[{
                'job_id': 1,
                'pool': None
            }, asyncio.CancelledError()]))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(manager.monitor_loop(), timeout=1)

        async def initialization_finished():
            while (not managed_job_state.fail_job_controller_initialization.
                   called or 1 in manager.starting):
                await asyncio.sleep(0)

        await asyncio.wait_for(initialization_finished(), timeout=1)
        assert managed_job_state.get_waiting_job_async.await_count == 2
        assert not unrelated_task.done()
        assert 1 not in manager.starting
        assert 1 not in manager.job_tasks
        managed_job_state.fail_job_controller_initialization.assert_called_once(
        )
        unrelated_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await unrelated_task

    @pytest.mark.asyncio
    async def test_claimed_job_with_resources_uses_normal_cancel_path(
            self, manager, monkeypatch, tmp_path):
        signal_path = tmp_path / '1'
        signal_path.write_text('', encoding='utf-8')
        start_job = AsyncMock()
        monkeypatch.setattr(manager, 'start_job', start_job)
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        monkeypatch.setattr(
            managed_job_state, 'get_waiting_job_async',
            AsyncMock(side_effect=[{
                'job_id': 1,
                'pool': None
            }, asyncio.CancelledError()]))
        monkeypatch.setattr(managed_job_state, 'set_pending_cancelled',
                            MagicMock(return_value=False))
        managed_job_state.get_status_async.return_value = (
            managed_job_state.ManagedJobStatus.PENDING)

        with pytest.raises(asyncio.CancelledError):
            await manager.monitor_loop()

        async def start_dispatched():
            while start_job.await_count == 0:
                await asyncio.sleep(0)

        await asyncio.wait_for(start_dispatched(), timeout=1)
        assert start_job.await_args.args[:2] == (1, None)
        assert signal_path.exists()

    @pytest.mark.asyncio
    async def test_monitor_loop_claims_next_job_during_initialization(
            self, manager, monkeypatch, tmp_path):
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        first_finished = asyncio.Event()
        release_first = asyncio.Event()

        async def start_job(job_id, pool, reservation_ready):
            del pool
            if job_id == 1:
                manager.starting.add(job_id)
                reservation_ready.set()
                first_started.set()
                await release_first.wait()
                first_finished.set()
            else:
                reservation_ready.set()
                second_started.set()

        monkeypatch.setattr(manager, 'start_job', start_job)
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        monkeypatch.setattr(
            managed_job_state, 'get_waiting_job_async',
            AsyncMock(side_effect=[{
                'job_id': 1,
                'pool': None
            }, {
                'job_id': 2,
                'pool': None
            }, None]))

        monitor = asyncio.create_task(manager.monitor_loop())
        try:
            await asyncio.wait_for(first_started.wait(), timeout=1)
            await asyncio.wait_for(second_started.wait(), timeout=1)
        finally:
            release_first.set()
            monitor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await monitor
            await asyncio.wait_for(first_finished.wait(), timeout=1)

    @pytest.mark.asyncio
    async def test_monitor_loop_counts_initializing_job_before_next_claim(
            self, manager, monkeypatch, tmp_path):
        manager.starting.clear()
        started = asyncio.Event()
        finished = asyncio.Event()
        release = asyncio.Event()

        async def start_job(job_id, pool, reservation_ready):
            del pool
            manager.starting.add(job_id)
            reservation_ready.set()
            started.set()
            await release.wait()
            finished.set()

        monkeypatch.setattr(manager, 'start_job', start_job)
        monkeypatch.setattr(controller_module.controller_utils,
                            'LAUNCHES_PER_WORKER', 1)
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        get_waiting = AsyncMock(side_effect=[{
            'job_id': 1,
            'pool': None
        }, {
            'job_id': 2,
            'pool': None
        }])
        monkeypatch.setattr(managed_job_state, 'get_waiting_job_async',
                            get_waiting)

        monitor = asyncio.create_task(manager.monitor_loop())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert get_waiting.await_count == 1
        finally:
            release.set()
            monitor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await monitor
            await asyncio.wait_for(finished.wait(), timeout=1)

    @pytest.mark.asyncio
    async def test_monitor_loop_waits_for_claim_reservation(
            self, manager, monkeypatch, tmp_path):
        manager.starting.clear()
        cost_lookup_started = asyncio.Event()
        allow_cost_lookup = asyncio.Event()
        lifecycle_started = asyncio.Event()
        lifecycle_blocker = asyncio.Event()

        async def claimed_cost(job_id, pool):
            del job_id, pool
            cost_lookup_started.set()
            await allow_cost_lookup.wait()
            return controller_module.controller_utils.JOB_COST_UNITS

        async def run_job_loop(job_id, log_file, pool, cancellation_ready):
            del job_id, log_file, pool
            cancellation_ready.set()
            lifecycle_started.set()
            await lifecycle_blocker.wait()

        monkeypatch.setattr(manager, '_claimed_cost_units', claimed_cost)
        monkeypatch.setattr(manager, 'run_job_loop', run_job_loop)
        monkeypatch.setattr(controller_module.controller_utils,
                            'LAUNCHES_PER_WORKER', 1)
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        get_waiting = AsyncMock(side_effect=[{
            'job_id': 1,
            'pool': None
        }, {
            'job_id': 2,
            'pool': None
        }])
        monkeypatch.setattr(managed_job_state, 'get_waiting_job_async',
                            get_waiting)

        monitor = asyncio.create_task(manager.monitor_loop())
        try:
            await asyncio.wait_for(cost_lookup_started.wait(), timeout=1)
            await asyncio.sleep(0)
            assert get_waiting.await_count == 1
            allow_cost_lookup.set()
            await asyncio.wait_for(lifecycle_started.wait(), timeout=1)
        finally:
            lifecycle_blocker.set()
            monitor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await monitor

    @pytest.mark.asyncio
    async def test_pending_cancel_retries_transient_db_error(
            self, manager, monkeypatch, tmp_path, sleeps):
        signal_path = tmp_path / '1'
        signal_path.write_text('', encoding='utf-8')
        callback = AsyncMock()
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        monkeypatch.setattr(
            managed_job_state, 'get_waiting_job_async',
            AsyncMock(side_effect=[{
                'job_id': 1,
                'pool': None
            }, asyncio.CancelledError()]))
        monkeypatch.setattr(
            managed_job_state, 'set_pending_cancelled',
            MagicMock(side_effect=[self._db_error()] * 6 + [True]))
        monkeypatch.setattr(managed_job_utils, 'event_callback_func',
                            MagicMock(return_value=callback))
        managed_job_state.get_status_async.return_value = (
            managed_job_state.ManagedJobStatus.PENDING)

        with pytest.raises(asyncio.CancelledError):
            await manager.monitor_loop()

        assert managed_job_state.set_pending_cancelled.call_count == 7
        assert len(sleeps) == 6
        assert not signal_path.exists()
        callback.assert_awaited_once_with('CANCELLED')

    @pytest.mark.asyncio
    @pytest.mark.usefixtures('_mock_managed_jobs_db_conn')
    async def test_pending_cancel_commit_lost_is_idempotent(
            self, monkeypatch, tmp_path):
        job_id = managed_job_state.set_job_info_without_job_id(
            name='job',
            workspace='default',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user')
        managed_job_state.set_pending(job_id,
                                      task_id=0,
                                      task_name='task',
                                      resources_str='{}',
                                      metadata='{}')
        managed_job_state.scheduler_set_waiting([job_id], '/tmp/dag.yaml',
                                                '/tmp/user.yaml', '/tmp/env',
                                                None, 100)
        signal_path = tmp_path / str(job_id)
        signal_path.write_text('', encoding='utf-8')
        manager = ControllerManager('test-uuid')
        start_job = AsyncMock()
        callback = AsyncMock()
        real_cancel = managed_job_state.set_pending_cancelled
        attempts = 0
        sleeps = 0

        def commit_then_fail(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            result = real_cancel(*args, **kwargs)
            if attempts == 1:
                raise self._db_error()
            return result

        async def stop_after_retry(seconds):
            nonlocal sleeps
            del seconds
            sleeps += 1
            if sleeps > 1:
                raise asyncio.CancelledError()

        monkeypatch.setattr(manager, 'start_job', start_job)
        monkeypatch.setattr(managed_job_state, 'set_pending_cancelled',
                            commit_then_fail)
        monkeypatch.setattr(managed_job_utils, 'event_callback_func',
                            MagicMock(return_value=callback))
        monkeypatch.setattr(asyncio, 'sleep', stop_after_retry)
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))

        with pytest.raises(asyncio.CancelledError):
            await manager.monitor_loop()

        assert attempts == 2
        start_job.assert_not_awaited()
        assert not signal_path.exists()
        assert managed_job_state.get_status(
            job_id) == managed_job_state.ManagedJobStatus.CANCELLED
        assert (managed_job_state.get_job_schedule_state(job_id) ==
                managed_job_state.ManagedJobScheduleState.DONE)
        cancelled_events = [
            event for event in managed_job_state.get_job_events(job_id) if
            event['new_status'] == managed_job_state.ManagedJobStatus.CANCELLED
        ]
        assert len(cancelled_events) == 1
        callback.assert_awaited_once_with('CANCELLED')

    @pytest.mark.asyncio
    async def test_duplicate_job_does_not_stop_manager(self, manager,
                                                       monkeypatch, tmp_path):
        existing_task = asyncio.create_task(asyncio.sleep(0))
        manager.job_tasks[1] = existing_task
        starting = set(manager.starting)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        await manager.start_job(1)
        await existing_task

        assert manager.job_tasks[1] is existing_task
        assert manager.starting == starting
        controller_module.JobController.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_during_dag_load_finalizes_job(self, manager,
                                                        monkeypatch, tmp_path):
        loading = asyncio.Event()
        blocker = asyncio.Event()

        async def load_dag():
            loading.set()
            await blocker.wait()

        controller_module.JobController.return_value.load_dag.side_effect = (
            load_dag)
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        await manager.start_job(1)
        await loading.wait()
        task = manager.job_tasks[1]
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        managed_job_state.set_cancelling_async.assert_awaited_once()
        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=True, callback_func=None)
        assert 1 not in manager.starting
        assert 1 not in manager.job_tasks

    @pytest.mark.asyncio
    @pytest.mark.parametrize(('status', 'download_error', 'expected_events'), [
        (managed_job_state.ManagedJobStatus.RUNNING, False, []),
        (managed_job_state.ManagedJobStatus.PENDING, False, []),
        (managed_job_state.ManagedJobStatus.RUNNING, True, []),
    ])
    async def test_cancel_during_env_load_requeues_without_cleanup(
            self, manager, monkeypatch, tmp_path, status, download_error,
            expected_events):
        env_loading = asyncio.Event()
        blocker = asyncio.Event()
        real_to_thread = asyncio.to_thread
        events = []

        async def to_thread(func, *args, **kwargs):
            if func is controller_module.file_content_utils.get_job_env_content:
                env_loading.set()
                await blocker.wait()
            return await real_to_thread(func, *args, **kwargs)

        def download_logs(*args, **kwargs):
            del args, kwargs
            events.append('download')
            if download_error:
                raise RuntimeError('download failed')

        manager._download_logs_for_cancelled_job.side_effect = download_logs
        manager._cleanup.side_effect = (
            lambda *args, **kwargs: events.append('cleanup'))
        managed_job_state.get_all_task_ids_statuses_async.return_value = [
            (0, status)
        ]
        monkeypatch.setattr(asyncio, 'to_thread', to_thread)
        monkeypatch.setattr(asyncio, 'sleep', AsyncMock())
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))

        start_task = asyncio.create_task(manager.start_job(1))
        await env_loading.wait()
        (task,) = [
            task for task in controller_module._background_tasks
            if not task.done()
        ]
        task.cancel()

        await start_task

        assert events == expected_events
        controller_module.JobController.assert_not_called()
        managed_job_state.reset_jobs_for_recovery_batch.assert_called_once_with(
            [{
                'job_id': 1,
                'controller_pid': manager._pid,
                'controller_pid_started_at': manager._pid_started_at,
                'schedule_state':
                    managed_job_state.ManagedJobScheduleState.LAUNCHING,
            }])
        assert 1 not in manager.job_tasks
        assert 1 not in manager.job_costs

    @pytest.mark.asyncio
    async def test_completed_initialization_task_is_not_registered(
            self, manager, monkeypatch, tmp_path):
        finalized = asyncio.Event()

        async def finalize(*args, **kwargs):
            del args, kwargs
            finalized.set()

        managed_job_state.finalize_job_done_async.side_effect = finalize
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(controller_module, '_background_tasks_lock',
                            asyncio.Lock())

        async with controller_module._background_tasks_lock:
            start_task = asyncio.create_task(manager.start_job(1))
            await finalized.wait()

        await start_task

        assert 1 not in manager.starting
        assert 1 not in manager.job_tasks

    @pytest.mark.asyncio
    async def test_repeated_cancel_does_not_interrupt_finalization(
            self, manager, monkeypatch, tmp_path):
        running = asyncio.Event()
        run_blocker = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_blocker = asyncio.Event()
        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()

        async def run():
            running.set()
            await run_blocker.wait()

        async def cleanup(*args, **kwargs):
            del args, kwargs
            cleanup_started.set()
            await cleanup_blocker.wait()

        async def stop_cancel_loop(seconds):
            del seconds
            raise asyncio.CancelledError()

        controller_module.JobController.return_value.run.side_effect = run
        manager._cleanup.side_effect = cleanup
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(signal_dir))
        monkeypatch.setattr(asyncio, 'sleep', stop_cancel_loop)

        await manager.start_job(1)
        await running.wait()
        task = manager.job_tasks[1]

        signal_path = signal_dir / '1'
        signal_path.write_text('', encoding='utf-8')
        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()
        await cleanup_started.wait()

        signal_path.write_text('', encoding='utf-8')
        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()
        assert not signal_path.exists()
        assert not task.done()

        cleanup_blocker.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        manager._cleanup.assert_awaited_once()
        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=True, callback_func=None)
        assert 1 not in manager.job_tasks
        assert 1 not in manager._stopping_jobs

    @pytest.mark.asyncio
    async def test_cancel_during_normal_finalization_is_ignored(
            self, manager, monkeypatch, tmp_path):
        cleanup_started = asyncio.Event()
        cleanup_blocker = asyncio.Event()
        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()

        async def cleanup(*args, **kwargs):
            del args, kwargs
            cleanup_started.set()
            await cleanup_blocker.wait()

        async def stop_cancel_loop(seconds):
            del seconds
            raise asyncio.CancelledError()

        manager._cleanup.side_effect = cleanup
        monkeypatch.setattr(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                            str(tmp_path))
        monkeypatch.setattr(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(signal_dir))
        monkeypatch.setattr(asyncio, 'sleep', stop_cancel_loop)

        await manager.start_job(1)
        await cleanup_started.wait()
        task = manager.job_tasks[1]

        signal_path = signal_dir / '1'
        signal_path.write_text('', encoding='utf-8')
        with pytest.raises(asyncio.CancelledError):
            await manager.cancel_job()
        assert not signal_path.exists()
        assert not task.done()

        cleanup_blocker.set()
        await task

        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=False, callback_func=None)
        assert 1 not in manager.job_tasks
        assert 1 not in manager._stopping_jobs

    @pytest.mark.asyncio
    async def test_cleanup_error_caused_by_db_error_is_retried(
            self, manager, sleeps):
        wrapped = RuntimeError('Failed to terminate the cluster c.')
        wrapped.__cause__ = self._db_error()
        manager._cleanup.side_effect = [wrapped, None]

        await manager.run_job_loop(1, 'job.log')

        assert manager._cleanup.await_count == 2
        assert len(sleeps) == 1
        managed_job_state.set_failed_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cleanup_non_db_error_fails_job(self, manager, sleeps):
        manager._cleanup.side_effect = RuntimeError('boom')

        await manager.run_job_loop(1, 'job.log')

        assert manager._cleanup.await_count == 1
        assert not sleeps
        managed_job_state.set_failed_async.assert_awaited_once()
        kwargs = managed_job_state.set_failed_async.await_args.kwargs
        assert kwargs['failure_type'] == (
            managed_job_state.ManagedJobStatus.FAILED_CONTROLLER)
        assert kwargs['override_terminal'] is True
        assert kwargs['failure_reason'].startswith('Failed to clean up')
        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=False, callback_func=None)

    @pytest.mark.asyncio
    async def test_cleanup_db_error_past_budget_fails_job(
            self, manager, sleeps):
        manager._cleanup.side_effect = self._db_error()

        await manager.run_job_loop(1, 'job.log')

        assert manager._cleanup.await_count > 2
        # The last sleep is clamped to the remaining budget, so the sleeps add
        # up to the budget exactly.
        assert sum(sleeps) == pytest.approx(
            jobs_constants.JOB_FINALIZE_DB_RETRY_BUDGET_SECONDS)
        assert max(sleeps) <= (
            jobs_constants.JOB_FINALIZE_DB_RETRY_BACKOFF_CAP_SECONDS *
            (1 + common_utils.Backoff.JITTER))
        managed_job_state.set_failed_async.assert_awaited_once()
        kwargs = managed_job_state.set_failed_async.await_args.kwargs
        assert kwargs['override_terminal'] is True
        assert 'OperationalError' in kwargs['failure_reason']
        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=False, callback_func=None)

    @pytest.mark.asyncio
    async def test_cancelled_job_ends_cancelled_after_cleanup_retry(
            self, manager, sleeps):
        controller_module.JobController.return_value.run.side_effect = (
            asyncio.CancelledError())
        manager._cleanup.side_effect = [self._db_error(), None]

        with pytest.raises(asyncio.CancelledError):
            await manager.run_job_loop(1, 'job.log')

        assert manager._cleanup.await_count == 2
        managed_job_state.set_cancelling_async.assert_awaited_once()
        managed_job_state.set_failed_async.assert_not_awaited()
        managed_job_state.finalize_job_done_async.assert_awaited_once_with(
            1, cancelling=True, callback_func=None)


class TestCancelDynamicMembers:
    """Only a tree root sweeps the jobs launched under it, and only once."""

    @staticmethod
    def _make_controller(is_root: bool) -> JobController:
        controller = JobController.__new__(JobController)
        controller._job_id = 42
        controller._is_tree_root = is_root
        return controller

    def test_root_sweeps_once(self):
        controller = self._make_controller(is_root=True)
        with patch.object(managed_job_utils,
                          'cancel_descendant_jobs',
                          return_value='Jobs with IDs 57, 58 are scheduled to '
                          'be cancelled.') as sweep:
            asyncio.run(controller._cancel_dynamic_members('primaries done'))
            # The backstop in run() reaches here again: no second signal.
            asyncio.run(controller._cancel_dynamic_members('finished'))
        sweep.assert_called_once_with(42, 'primaries done')

    def test_dynamic_member_does_not_sweep(self):
        # An eval attached to a group finishing leaves the jobs it launched
        # to the root's lifecycle.
        controller = self._make_controller(is_root=False)
        with patch.object(managed_job_utils, 'cancel_descendant_jobs') as sweep:
            asyncio.run(controller._cancel_dynamic_members('finished'))
        sweep.assert_not_called()
        assert controller._dynamic_members_swept is False

    def test_cancelled_job_takes_its_subtree_root_or_not(self):
        # A user cancel of any node takes that node's subtree. The request
        # already expanded it server-side; this pass, right after the
        # controller writes CANCELLING, catches a child whose row landed
        # after that expansion (the insert refuses any later one).
        controller = self._make_controller(is_root=False)
        with patch.object(managed_job_utils,
                          'cancel_descendant_jobs',
                          return_value='No job to cancel.') as sweep:
            asyncio.run(
                controller._cancel_dynamic_members('cancelled', on_cancel=True))
        sweep.assert_called_once_with(42, 'cancelled')
        # And still once per controller.
        with patch.object(managed_job_utils, 'cancel_descendant_jobs') as sweep:
            asyncio.run(
                controller._cancel_dynamic_members('cancelled', on_cancel=True))
        sweep.assert_not_called()

    def test_sweep_failure_is_swallowed_and_not_marked_done(self):
        controller = self._make_controller(is_root=True)
        with patch.object(managed_job_utils,
                          'cancel_descendant_jobs',
                          side_effect=RuntimeError('db down')):
            asyncio.run(controller._cancel_dynamic_members('finished'))
        # The job's own completion must not fail on account of the sweep,
        # and the sweep is not marked done: run()'s backstop gets another
        # try (a repeat is harmless, a miss is not).
        assert controller._dynamic_members_swept is False

    def test_interrupted_sweep_does_not_block_the_cancel_pass(self):
        # A finish-time sweep that is cancelled mid-await leaves the flag
        # clear, so the pass after the CANCELLING write still runs.
        controller = self._make_controller(is_root=True)

        async def interrupted():
            with patch.object(managed_job_utils,
                              'cancel_descendant_jobs',
                              side_effect=asyncio.CancelledError()):
                with pytest.raises(asyncio.CancelledError):
                    await controller._cancel_dynamic_members('finished')
            assert controller._dynamic_members_swept is False
            with patch.object(managed_job_utils,
                              'cancel_descendant_jobs',
                              return_value='No job to cancel.') as sweep:
                await controller._cancel_dynamic_members('cancelled',
                                                         on_cancel=True)
            sweep.assert_called_once_with(42, 'cancelled')
            assert controller._dynamic_members_swept is True

        asyncio.run(interrupted())


class TestJobGroupResumeWithFinishedPrimaries:
    """A controller that (re)starts after every primary task has finished.

    The primaries-done work (sweep dynamic members, terminate auxiliaries)
    normally runs when a live primary's monitor completes. On such a resume
    no primary monitor exists, so it must run before the monitor loop, or
    the controller waits on the auxiliaries forever.
    """

    @staticmethod
    def _make_tasks():
        tasks = []
        for name in ('trainer', 'watcher'):
            task = MagicMock()
            task.name = name
            task.envs = {}
            tasks.append(task)
        return tasks

    @pytest.mark.asyncio
    async def test_finished_primaries_are_handled_before_monitoring(self):
        tasks = self._make_tasks()
        controller = MagicMock(spec=JobController)
        controller._job_id = 42
        controller._pool = None
        controller._dag = MagicMock()
        controller._dag.name = 'group'
        controller._dag.tasks = tasks
        controller._dag.primary_tasks = ['trainer']
        controller._dag.inter_connection_enabled.return_value = False
        executor = MagicMock()
        # Only the watcher is non-terminal, so it is the only task prepared.
        controller._prepare_job_group_task_for_launch = AsyncMock(
            return_value=('cluster-watcher', executor))
        controller._cleanup_job_group_clusters = AsyncMock()
        controller._cancel_dynamic_members = AsyncMock()
        controller._terminate_auxiliary_jobs = AsyncMock()

        async def never_finishes(*args, **kwargs):
            del args, kwargs
            await asyncio.sleep(3600)

        controller._monitor_job_group_task = AsyncMock(
            side_effect=never_finishes)

        statuses = {
            0: managed_job_state.ManagedJobStatus.SUCCEEDED,  # trainer
            1: managed_job_state.ManagedJobStatus.RUNNING,  # watcher
        }

        async def status_of(job_id, task_id):
            del job_id
            return statuses[task_id]

        with patch('sky.jobs.controller.managed_job_runtime') as runtime, \
             patch('sky.jobs.controller.managed_job_state') as state, \
             patch('sky.jobs.controller.managed_job_utils'), \
             patch('sky.jobs.controller.global_user_state'), \
             patch('sky.jobs.controller.job_group_networking') as networking, \
             patch('sky.jobs.controller.context') as ctx:
            runtime.is_registered.return_value = False
            state.ManagedJobStatus = managed_job_state.ManagedJobStatus
            state.RecoverySource = managed_job_state.RecoverySource
            state.get_job_status_with_task_id_async = AsyncMock(
                side_effect=status_of)
            # The RUNNING watcher's resume checks for an open emergency
            # episode; none here.
            state.has_open_emergency_episode_async = AsyncMock(
                return_value=False)
            networking.dns_addresses_for_task.return_value = None
            ctx.contextual_async = lambda f: f

            # Would hang for an hour on the watcher's monitor if the
            # primaries-done work only ran from inside the loop.
            await asyncio.wait_for(JobController._run_job_group(controller),
                                   timeout=5)

        controller._cancel_dynamic_members.assert_awaited_once()
        note = controller._cancel_dynamic_members.await_args.args[0]
        assert 'all primary tasks finished' in note
        controller._terminate_auxiliary_jobs.assert_awaited_once()
        # all_primary_succeeded: the trainer's stored status is SUCCEEDED.
        assert controller._terminate_auxiliary_jobs.await_args.args[3] is True
        # Auxiliaries first, then the sweep: once no member of the group is
        # alive to launch anything, one pass catches every launched job.
        names = [c[0] for c in controller.mock_calls]
        assert names.index('_terminate_auxiliary_jobs') < names.index(
            '_cancel_dynamic_members')

        # Tidy the never-finishing monitor so it does not leak past the test.
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                task.cancel()


async def _yield_to_event_loop():
    """Suspends once, letting every task that is ready run a step."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    loop.call_soon(future.set_result, None)
    await future


class TestJobCostUnits:
    """The per-process job cap counts each job at its cost units.

    A job costs controller_utils.JOB_COST_UNITS until a launch brings its
    cluster up, then what the cluster's runtime reports. A process stops
    claiming once its jobs reach its share of the total cap in units, or
    MAX_JOBS_PER_WORKER jobs.
    """

    class _StopLoop(Exception):
        pass

    async def _claim_until_capped(self, tmp_path, costs, max_jobs_per_worker,
                                  max_total_running_jobs):
        """Runs monitor_loop until it stops claiming; returns the (jobs, cost
        units) it held then, the claimed job IDs and the sleeps it took.

        The job loop of the n-th claimed job reports cost costs(n) once it
        runs, like a launch that brings the job's cluster up. Until then the
        job counts in full, so the loop can stop short and claim the rest
        after its sleep; the run ends at a sleep with no claim since the last.
        """
        manager = ControllerManager('test-uuid')
        claimed_ids: List[int] = []
        sleeps: List[float] = []
        claims_at_sleep: List[int] = []
        load_at_stop: List[Tuple[int, int]] = []

        async def fake_claim(pid, pid_started_at, **kwargs):
            del pid, pid_started_at, kwargs
            # The real claim is a database round trip, during which the task
            # of the previous claim gets to run and register itself.
            await _yield_to_event_loop()
            claimed_ids.append(len(claimed_ids) + 1)
            return {'job_id': claimed_ids[-1], 'pool': None}

        async def fake_run_job_loop(job_id,
                                    log_file,
                                    pool,
                                    cancellation_ready=None):
            del log_file, pool
            if cancellation_ready is not None:
                cancellation_ready.set()
            job_task = asyncio.get_running_loop().create_future()
            async with manager._job_tasks_lock:
                manager.job_costs[job_id] = costs(job_id)
                manager.job_tasks[job_id] = job_task
            await job_task

        real_sleep = asyncio.sleep

        async def fake_sleep(seconds):
            if seconds == 0:
                await real_sleep(0)
                return
            sleeps.append(seconds)
            if claims_at_sleep and claims_at_sleep[-1] == len(claimed_ids):
                load_at_stop.append(manager._claimed_load())
                raise self._StopLoop()
            claims_at_sleep.append(len(claimed_ids))
            # Let the claimed jobs' loops run, as a real sleep would.
            for _ in range(3):
                await _yield_to_event_loop()

        signal_dir = tmp_path / 'signals'
        signal_dir.mkdir()
        tasks_before = set(controller_module._background_tasks)
        try:
            with patch.object(controller_module.controller_utils,
                              'MAX_JOBS_PER_WORKER', max_jobs_per_worker), \
                 patch.object(controller_module.controller_utils,
                              'MAX_TOTAL_RUNNING_JOBS',
                              max_total_running_jobs), \
                 patch.object(controller_module.controller_utils,
                              'LAUNCHES_PER_WORKER', 1000), \
                 patch.object(controller_module.controller_utils,
                              'get_number_of_jobs_controllers',
                              return_value=1), \
                 patch.object(jobs_constants, 'CONSOLIDATED_SIGNAL_PATH',
                              str(signal_dir)), \
                 patch.object(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                              str(tmp_path / 'logs')), \
                 patch.object(controller_module.metrics_lib,
                              'METRICS_ENABLED', False), \
                 patch.object(managed_job_state, 'get_waiting_job_async',
                              new=fake_claim), \
                 patch.object(manager, 'run_job_loop',
                              new=fake_run_job_loop), \
                 patch.object(controller_module.asyncio, 'sleep',
                              new=fake_sleep):
                with pytest.raises(self._StopLoop):
                    await manager.monitor_loop()
        finally:
            for job_task in manager.job_tasks.values():
                job_task.cancel()
            for task in set(controller_module._background_tasks) - tasks_before:
                task.cancel()
        return load_at_stop[0], claimed_ids, sleeps

    @pytest.mark.asyncio
    async def test_full_cost_jobs_keep_the_job_cap(self, tmp_path):
        full = controller_module.controller_utils.JOB_COST_UNITS
        _, claimed_ids, sleeps = await self._claim_until_capped(
            tmp_path,
            costs=lambda _: full,
            max_jobs_per_worker=200,
            max_total_running_jobs=4)
        assert claimed_ids == [1, 2, 3, 4]
        # Stopped in the cap branch, not for lack of jobs.
        assert sleeps and set(sleeps) == {60}

    @pytest.mark.asyncio
    async def test_cheap_jobs_fill_the_cap_in_units(self, tmp_path):
        full = controller_module.controller_utils.JOB_COST_UNITS
        load, claimed_ids, sleeps = await self._claim_until_capped(
            tmp_path,
            costs=lambda _: full // 5,
            max_jobs_per_worker=200,
            max_total_running_jobs=4)
        assert claimed_ids == list(range(1, 4 * 5 + 1))
        assert sleeps and set(sleeps) == {60}
        assert load == (4 * 5, 4 * full)

    @pytest.mark.asyncio
    async def test_cheap_jobs_stop_at_max_jobs_per_worker(self, tmp_path):
        full = controller_module.controller_utils.JOB_COST_UNITS
        _, claimed_ids, sleeps = await self._claim_until_capped(
            tmp_path,
            costs=lambda _: full // 5,
            max_jobs_per_worker=3,
            max_total_running_jobs=1000)
        assert claimed_ids == [1, 2, 3]
        assert sleeps and set(sleeps) == {60}

    @pytest.mark.asyncio
    async def test_mixed_costs_overshoot_by_less_than_one_full_job(
            self, tmp_path):
        full = controller_module.controller_utils.JOB_COST_UNITS
        # Cheap jobs fill all but one cheap job's worth of the cap, then a
        # full-cost job is next in line: it is claimed (claims stay in
        # priority order) and the process stops less than one full job over
        # its cap.
        cap_jobs = 2
        n = cap_jobs * 5
        load, claimed_ids, sleeps = await self._claim_until_capped(
            tmp_path,
            costs=lambda job_id: full // 5 if job_id < n else full,
            max_jobs_per_worker=200,
            max_total_running_jobs=cap_jobs)
        assert claimed_ids == list(range(1, n + 1))
        assert sleeps and set(sleeps) == {60}
        jobs, units = load
        assert jobs == n
        assert cap_jobs * full <= units < (cap_jobs + 1) * full

    @pytest.mark.asyncio
    async def test_job_counts_in_full_until_its_cluster_is_up(self):
        manager = ControllerManager('test-uuid')
        never_runs = asyncio.Event()

        async def fake_run_job_loop(job_id,
                                    log_file,
                                    pool,
                                    cancellation_ready=None):
            del job_id, log_file, pool
            if cancellation_ready is not None:
                cancellation_ready.set()
            await never_runs.wait()

        with patch.object(manager, 'run_job_loop', new=fake_run_job_loop), \
             patch.object(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                          '/tmp/sky-test-job-cost-logs'):
            await manager.start_job(7)
            assert manager.job_costs == {
                7: controller_module.controller_utils.JOB_COST_UNITS
            }
            assert manager._claimed_load() == (
                1, controller_module.controller_utils.JOB_COST_UNITS)
            # Ending the job loop, however it ends, releases the cost.
            for task in list(controller_module._background_tasks):
                task.cancel()
            await _yield_to_event_loop()
            await _yield_to_event_loop()
        assert manager.job_costs == {}
        assert manager._claimed_load() == (0, 0)

    @pytest.mark.asyncio
    async def test_finished_job_is_not_counted_while_cleaning_up(self):
        manager = ControllerManager('test-uuid')
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        running = asyncio.get_running_loop().create_future()
        manager.job_tasks = {1: done, 2: running}
        manager.job_costs = {1: 5, 2: 1, 3: 2}
        # Job 3 is claimed but not registered yet.
        assert manager._claimed_load() == (2, 3)
        running.cancel()

    @pytest.mark.parametrize('reported,expected', [
        (None, 5),
        (1, 1),
        (3, 3),
        (5, 5),
        (0, 5),
        (6, 5),
        (-1, 5),
        (True, 5),
        (2.5, 5),
        ('1', 5),
    ])
    def test_reported_cost_is_validated(self, reported, expected):
        with patch.object(controller_module.controller_utils, 'JOB_COST_UNITS',
                          5):
            assert controller_module._job_cost_units(reported) == expected

    def _job_controller(self, job_costs, pool=None, job_group=False):
        jc = JobController.__new__(JobController)
        jc._job_id = 1
        jc._pool = pool
        jc._job_costs = job_costs
        jc._dag = MagicMock()
        jc._dag.is_job_group.return_value = job_group
        jc.starting_lock = asyncio.Lock()
        return jc

    @pytest.mark.asyncio
    @pytest.mark.parametrize('reported,expected', [(1, 1), (None, 5)])
    async def test_launch_sets_the_cost_of_the_cluster(self, reported,
                                                       expected):
        job_costs = {1: 3}
        jc = self._job_controller(job_costs)
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(runtime, 'cost_units',
                          return_value=reported) as hook, \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value='handle'), \
             patch.object(controller_module.controller_utils,
                          'JOB_COST_UNITS', 5):
            await jc._update_cost_units('cluster')
        hook.assert_called_once_with('handle')
        assert job_costs == {1: expected}

    @pytest.mark.asyncio
    async def test_launch_keeps_the_cost_when_the_lookup_fails(self):
        job_costs = {1: 1}
        jc = self._job_controller(job_costs)
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          side_effect=RuntimeError('db down')):
            await jc._update_cost_units('cluster')
        assert job_costs == {1: 1}

    @pytest.mark.asyncio
    async def test_launch_does_not_re_add_a_released_job(self):
        job_costs: Dict[int, int] = {}
        jc = self._job_controller(job_costs)
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(runtime, 'cost_units', return_value=1), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value='handle'):
            await jc._update_cost_units('cluster')
        assert not job_costs

    @pytest.mark.asyncio
    @pytest.mark.parametrize('pool,job_group', [('pool', False), (None, True)])
    async def test_pools_and_job_groups_keep_the_full_cost(
            self, pool, job_group):
        job_costs = {1: 5}
        jc = self._job_controller(job_costs, pool=pool, job_group=job_group)
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(runtime, 'cost_units', return_value=1) as hook:
            await jc._update_cost_units('cluster')
        hook.assert_not_called()
        assert job_costs == {1: 5}


class TestClaimedJobCostUnits:
    """A job claimed with its cluster already up counts at that cluster's cost
    from the claim on; any other job counts in full."""

    @pytest.mark.asyncio
    async def test_pool_job_counts_in_full(self):
        manager = ControllerManager('test-uuid')
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(managed_job_state, 'get_launched_task_name_async',
                          new=AsyncMock()) as lookup:
            assert await manager._claimed_cost_units(
                1, 'pool') == controller_module.controller_utils.JOB_COST_UNITS
        lookup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_runtime_counts_in_full(self):
        manager = ControllerManager('test-uuid')
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=False), \
             patch.object(managed_job_state, 'get_launched_task_name_async',
                          new=AsyncMock()) as lookup:
            assert await manager._claimed_cost_units(
                1, None) == controller_module.controller_utils.JOB_COST_UNITS
        lookup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_job_not_launched_counts_in_full(self):
        manager = ControllerManager('test-uuid')
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(managed_job_state, 'get_launched_task_name_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name') as get_handle:
            assert await manager._claimed_cost_units(
                1, None) == controller_module.controller_utils.JOB_COST_UNITS
        get_handle.assert_not_called()

    @pytest.mark.asyncio
    async def test_job_with_a_cluster_counts_at_its_cost(self):
        full = controller_module.controller_utils.JOB_COST_UNITS
        manager = ControllerManager('test-uuid')
        runtime = controller_module.managed_job_runtime
        cluster_name = managed_job_utils.generate_managed_job_cluster_name(
            'train', 7)
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(managed_job_state, 'get_launched_task_name_async',
                          new=AsyncMock(return_value='train')), \
             patch.object(controller_module.global_user_state,
                          'get_handle_from_cluster_name',
                          return_value='handle') as get_handle, \
             patch.object(runtime, 'cost_units',
                          return_value=full // 5) as hook:
            assert await manager._claimed_cost_units(7, None) == full // 5
        get_handle.assert_called_once_with(cluster_name)
        hook.assert_called_once_with('handle')

    @pytest.mark.asyncio
    async def test_failed_lookup_counts_in_full(self):
        manager = ControllerManager('test-uuid')
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=True), \
             patch.object(managed_job_state, 'get_launched_task_name_async',
                          new=AsyncMock(side_effect=RuntimeError('db'))):
            assert await manager._claimed_cost_units(
                1, None) == controller_module.controller_utils.JOB_COST_UNITS

    @pytest.mark.asyncio
    async def test_start_job_counts_the_claimed_cost(self):
        manager = ControllerManager('test-uuid')
        never_runs = asyncio.Event()

        async def fake_run_job_loop(job_id,
                                    log_file,
                                    pool,
                                    cancellation_ready=None):
            del job_id, log_file, pool
            if cancellation_ready is not None:
                cancellation_ready.set()
            await never_runs.wait()

        with patch.object(manager, 'run_job_loop', new=fake_run_job_loop), \
             patch.object(manager, '_claimed_cost_units',
                          new=AsyncMock(return_value=7)), \
             patch.object(jobs_constants, 'JOBS_CONTROLLER_LOGS_DIR',
                          '/tmp/sky-test-job-cost-logs'):
            await manager.start_job(3)
            assert manager.job_costs == {3: 7}
            for task in list(controller_module._background_tasks):
                task.cancel()
            await _yield_to_event_loop()
            await _yield_to_event_loop()
        assert manager.job_costs == {}


class TestNewTaskCountsInFull:
    """A pipeline's next task counts in full while it launches, not at the
    cost of the previous task's cluster."""

    def _fresh_task(self, monkeypatch, job_costs):
        jc = JobController.__new__(JobController)
        jc._job_id = 1
        jc._dag = MagicMock()
        jc._dag.is_job_group.return_value = False
        jc._pool = None
        jc._job_costs = job_costs
        jc._backend = MagicMock()
        jc._backend.run_timestamp = 'sky-2026-01-01-00-00-00-000000'
        jc.starting = set()
        jc.starting_lock = asyncio.Lock()
        jc.starting_signal = MagicMock()
        jc._monitor_one_task = AsyncMock(return_value=True)
        task = MagicMock()
        task.name = 'task1'
        task.metadata = {}
        task.run = 'echo hi'
        task.envs = {constants.TASK_ID_ENV_VAR: 'tid'}
        task.resources = None
        costs_at_launch = []

        async def launch():
            costs_at_launch.append(dict(job_costs))
            return 123.0

        executor = MagicMock()
        executor.cluster_name = None
        executor.launch = AsyncMock(side_effect=launch)
        executor.on_resume = AsyncMock()
        executor.monitor_task = AsyncMock(return_value=None)
        mjs = 'sky.jobs.controller.managed_job_state'
        for name in ('set_restarting_async', 'set_starting_async',
                     'set_started_async'):
            monkeypatch.setattr(f'{mjs}.{name}', AsyncMock())
        monkeypatch.setattr(
            f'{mjs}.get_job_status_with_task_id_async',
            AsyncMock(return_value=managed_job_state.ManagedJobStatus.PENDING))
        monkeypatch.setattr(f'{mjs}.has_open_emergency_episode_async',
                            AsyncMock(return_value=False))
        monkeypatch.setattr(f'{mjs}.get_file_mounts_blob_id',
                            lambda job_id: None)
        monkeypatch.setattr('sky.jobs.controller._add_k8s_annotations',
                            lambda task, job_id: None)
        monkeypatch.setattr('sky.jobs.controller._build_task_specs',
                            lambda executor: {})
        monkeypatch.setattr(
            'sky.jobs.controller.recovery_strategy.StrategyExecutor.make',
            MagicMock(return_value=executor))
        monkeypatch.setattr(
            'sky.jobs.controller.managed_job_utils.event_callback_func',
            MagicMock(return_value=AsyncMock()))
        monkeypatch.setattr(
            'sky.jobs.controller.usage_lib.messages.usage.update_task_id',
            lambda *args, **kwargs: None)
        return jc, task, costs_at_launch

    @pytest.mark.asyncio
    async def test_next_task_launches_at_full_cost(self, monkeypatch):
        full = controller_module.controller_utils.JOB_COST_UNITS
        # The previous task's cluster was cheap.
        job_costs = {1: full // 5}
        jc, task, costs_at_launch = self._fresh_task(monkeypatch, job_costs)
        runtime = controller_module.managed_job_runtime
        with patch.object(runtime, 'is_registered', return_value=False):
            assert await jc._run_one_task(1, task) is True
        assert costs_at_launch == [{1: full}]

    @pytest.mark.asyncio
    async def test_released_job_is_not_re_added(self):
        job_costs: Dict[int, int] = {}
        jc = JobController.__new__(JobController)
        jc._job_id = 1
        jc._job_costs = job_costs
        jc.starting_lock = asyncio.Lock()
        await jc._count_in_full()
        assert not job_costs


class TestRecoveryCountsInFull:
    """A recovery relaunch counts the job in full until the new cluster reports
    its cost, like any launch."""

    class _StopLoop(Exception):
        pass

    @pytest.mark.asyncio
    async def test_recover_runs_at_full_cost(self, monkeypatch):
        monkeypatch.setattr(managed_job_utils,
                            'JOB_STATUS_FETCH_MIN_ELAPSED_SECONDS', 60)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_FETCH_MIN_RETRIES',
                            0)
        monkeypatch.setattr(managed_job_utils, 'JOB_STATUS_CHECK_GAP_SECONDS',
                            0)
        # iter 1: transient failure, retry; iter 2: past the window, recover;
        # iter 3: stop.
        clock = {'t': 1000.0}
        deltas = iter([0.0, 100.0])

        async def fake_get_job_status(*args, **kwargs):
            try:
                clock['t'] += next(deltas)
            except StopIteration:
                raise self._StopLoop()
            return None, 'Job status check timed out after 30s.'

        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False

        mock_self = MagicMock()
        mock_self._job_id = 1
        mock_self._pool = None
        mock_self._update_cost_units = AsyncMock()
        mock_self._count_in_full = AsyncMock()
        executor = MagicMock()
        executor.recover = AsyncMock(return_value=clock['t'])
        calls = MagicMock()
        calls.attach_mock(mock_self._count_in_full, 'count_in_full')
        calls.attach_mock(executor.recover, 'recover')
        calls.attach_mock(mock_self._update_cost_units, 'update_cost_units')

        state = controller_module.managed_job_state
        with patch.object(controller_module.time, 'time',
                          side_effect=lambda: clock['t']), \
             patch.object(managed_job_utils, 'get_job_status',
                          side_effect=fake_get_job_status), \
             patch.object(controller_module.backend_utils,
                          'refresh_cluster_status_handle',
                          return_value=(status_lib.ClusterStatus.UP, handle)), \
             patch.object(controller_module.backend_utils,
                          'async_check_network_connection',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(state, 'set_recovering_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_recovered_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_started_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(controller_module.asyncio, 'sleep',
                          new=AsyncMock(return_value=None)):
            with pytest.raises(self._StopLoop):
                await controller_module.JobController._monitor_one_task_impl(
                    mock_self,
                    task_id=0,
                    task=MagicMock(name='task'),
                    cluster_name='cluster',
                    executor=executor,
                    status_logger=managed_job_utils.JobStatusLogger(),
                    callback_func=MagicMock(),
                    force_transit_to_recovering=False)

        names = [c[0] for c in calls.mock_calls]
        assert names == ['count_in_full', 'recover', 'update_cost_units']


# ---------------------------------------------------------------------------
# Healthy-job shortcut and multi-host TPU slices
# ---------------------------------------------------------------------------


def _tpu_task(accelerators, num_nodes=1, **kwargs):
    import sky
    task = sky.Task(num_nodes=num_nodes)
    task.set_resources(
        sky.Resources(infra='k8s/ctx', accelerators=accelerators, **kwargs))
    return task


@pytest.mark.parametrize('accelerators,kwargs,num_nodes,expected', [
    ('H100:8', {}, 1, 1),
    ('H100:8', {}, 2, 2),
    ('tpu-v6e-8', {}, 1, 1),
    ('tpu-v6e-8', {
        'accelerator_args': {
            'multi_host': True
        }
    }, 1, 2),
    ('tpu-v6e-16', {}, 1, 4),
    ('tpu-v6e-16', {}, 2, 8),
])
def test_task_cluster_num_nodes(accelerators, kwargs, num_nodes, expected):
    from sky.jobs import controller as controller_module
    task = _tpu_task(accelerators, num_nodes, **kwargs)
    assert controller_module._task_cluster_num_nodes(task) == expected
    # The handle's launched resources take precedence over the request.
    handle = MagicMock()
    handle.launched_resources = list(task.resources)[0]
    assert controller_module._task_cluster_num_nodes(task, handle) == expected
    single = _tpu_task('tpu-v6e-8')
    handle.launched_resources = list(single.resources)[0]
    assert controller_module._task_cluster_num_nodes(task, handle) == num_nodes


class _StopMonitoring(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize('accelerators,checks_cluster', [
    ('H100:8', False),
    ('tpu-v6e-16', True),
])
async def test_running_single_slice_job_checks_cluster_status(
        monkeypatch, accelerators, checks_cluster):
    """A RUNNING single-node job skips the cluster status check, but one
    multi-host TPU slice spans several pods and must be checked."""
    from sky.jobs import controller as controller_module
    from sky.jobs import runtime as managed_job_runtime
    from sky.skylet import job_lib

    controller = controller_module.JobController.__new__(
        controller_module.JobController)
    controller._job_id = 42
    controller._backend = MagicMock()
    controller._update_live_log_links = AsyncMock(return_value=True)
    monkeypatch.setattr(managed_job_runtime, 'is_registered', lambda: False)
    # Two polls, then stop: without the check the loop keeps polling.
    monkeypatch.setattr(
        controller_module.asyncio, 'sleep',
        AsyncMock(side_effect=[None, None, _StopMonitoring()]))
    monkeypatch.setattr(controller_module, 'check_network_connection',
                        AsyncMock())
    monkeypatch.setattr(
        controller_module.managed_job_utils, 'get_job_status',
        AsyncMock(return_value=(job_lib.JobStatus.RUNNING, None)))
    refresh = MagicMock(side_effect=_StopMonitoring())
    monkeypatch.setattr(controller_module.backend_utils,
                        'refresh_cluster_status_handle', refresh)
    with pytest.raises(_StopMonitoring):
        await controller._monitor_one_task_impl(0,
                                                _tpu_task(accelerators),
                                                'cluster',
                                                MagicMock(),
                                                MagicMock(),
                                                callback_func=AsyncMock())
    assert refresh.called == checks_cluster


class TestCancelledOnCluster:
    """A job cancelled on its cluster, outside the controller (cluster UP).

    It is a cancel of the managed job, not a controller failure: it takes the
    `sky jobs cancel` path (logs downloaded, cleanup, CANCELLED).
    """

    class _StopLoop(Exception):
        """Raised from recover() to end the monitoring loop."""

    @staticmethod
    def _make_controller(run_task):
        controller = JobController.__new__(JobController)
        controller._job_id = 42
        controller._pool = None
        controller._run_task = run_task
        controller._backend = MagicMock()
        controller.download_log_and_stream = MagicMock()
        controller._get_cluster_job_exit_codes = AsyncMock(return_value=None)
        controller._cleanup_cluster = AsyncMock()
        return controller

    async def _monitor(self,
                       controller,
                       cluster_status,
                       num_nodes=1,
                       event_error=None,
                       cluster_events=None,
                       job_statuses=None,
                       events_error=None,
                       launched_at=None,
                       row_gone=False):
        task = MagicMock()
        task.name = 'test-task'
        task.num_nodes = num_nodes
        handle = MagicMock()
        handle.launched_resources.need_cleanup_after_preemption_or_failure.\
            return_value = False
        executor = MagicMock()
        executor.recover = AsyncMock(side_effect=self._StopLoop())
        state = controller_module.managed_job_state
        with patch('asyncio.sleep', new=AsyncMock()), \
             patch('sky.backends.backend_utils.async_check_network_connection',
                   new=AsyncMock()), \
             patch('sky.jobs.utils.get_job_status',
                   new=AsyncMock(
                       return_value=(job_lib.JobStatus.CANCELLED, None),
                       side_effect=job_statuses)), \
             patch('sky.jobs.utils.try_to_get_job_end_time',
                   return_value=12345.0), \
             patch('sky.backends.backend_utils.refresh_cluster_status_handle',
                   return_value=(cluster_status, handle)), \
             patch.object(controller_module.global_user_state,
                          'get_cluster_events',
                          side_effect=events_error or
                          (lambda **kw: (cluster_events or [])[
                              -(kw.get('limit') or 0):])), \
             patch.object(controller_module.global_user_state,
                          'get_cluster_from_name',
                          return_value=None if row_gone else {
                              'launched_at': launched_at
                          }), \
             patch.object(controller_module.ExternalFailureSource,
                          'is_registered', return_value=False), \
             patch.object(controller_module.managed_job_runtime,
                          'is_registered', return_value=False), \
             patch.object(state, 'set_recovering_async', new=AsyncMock()), \
             patch.object(state, 'add_job_event_async',
                          new=AsyncMock(side_effect=event_error)) as add_event, \
             patch.object(state, 'set_failed_async', new=AsyncMock()) as fail:
            try:
                await controller._monitor_one_task(task_id=0,
                                                   task=task,
                                                   cluster_name='test-cluster',
                                                   executor=executor,
                                                   callback_func=MagicMock())
            except (asyncio.CancelledError, self._StopLoop) as e:
                return e, add_event, fail, executor
        raise AssertionError('the monitor returned')

    @pytest.mark.asyncio
    @pytest.mark.parametrize('num_nodes', [1, 2])
    @pytest.mark.parametrize('group_member', [False, True])
    async def test_cancelled_on_cluster_cancels_the_job(self, num_nodes,
                                                        group_member):
        run_task = (asyncio.create_task(asyncio.sleep(100))
                    if group_member else asyncio.current_task())
        controller = self._make_controller(run_task)
        err, add_event, fail, executor = await self._monitor(
            controller, status_lib.ClusterStatus.UP, num_nodes)
        assert isinstance(err, asyncio.CancelledError)
        fail.assert_not_called()
        executor.recover.assert_not_called()
        add_event.assert_awaited_once()
        args = add_event.await_args.args
        assert args[2] == managed_job_state.ManagedJobStatus.CANCELLING
        assert 'outside the managed jobs controller' in args[3]
        await asyncio.sleep(0)
        # A job-group member cancels run(); a single task's monitor runs in
        # run()'s own task and must not cancel itself.
        assert run_task.cancelled() == group_member

    @pytest.mark.asyncio
    async def test_event_write_failure_still_cancels(self):
        run_task = asyncio.create_task(asyncio.sleep(100))
        controller = self._make_controller(run_task)
        err, add_event, fail, executor = await self._monitor(
            controller,
            status_lib.ClusterStatus.UP,
            event_error=RuntimeError('db down'))
        assert isinstance(err, asyncio.CancelledError)
        add_event.assert_awaited_once()
        fail.assert_not_called()
        executor.recover.assert_not_called()
        await asyncio.sleep(0)
        assert run_task.cancelled()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('action', ['terminated', 'stopped'])
    async def test_user_teardown_in_progress_keeps_monitoring(self, action):
        # `sky down/stop --graceful` cancelled the job and is flushing uploads;
        # the monitor's own status refresh logged "All nodes up" since.
        run_task = asyncio.create_task(asyncio.sleep(100))
        controller = self._make_controller(run_task)
        now = time.time()
        events = [{
            'reason': f'Cluster was {action} by user alice.',
            'transitioned_at': now - 29 * 60
        }, {
            'reason': 'All nodes up; SkyPilot runtime healthy.',
            'transitioned_at': now - 1
        }]
        err, add_event, fail, executor = await self._monitor(
            controller,
            status_lib.ClusterStatus.UP,
            cluster_events=events,
            job_statuses=[(job_lib.JobStatus.CANCELLED, None),
                          self._StopLoop()])
        # The loop polled again instead of cancelling the job.
        assert isinstance(err, self._StopLoop)
        add_event.assert_not_awaited()
        fail.assert_not_called()
        executor.recover.assert_not_called()
        await asyncio.sleep(0)
        assert not run_task.cancelled()
        run_task.cancel()

    @pytest.mark.asyncio
    async def test_old_user_teardown_event_still_cancels(self):
        run_task = asyncio.create_task(asyncio.sleep(100))
        controller = self._make_controller(run_task)
        events = [{
            'reason': 'Cluster was stopped by user alice.',
            'transitioned_at': time.time() - 31 * 60
        }]
        # The second status read ends the loop if the job is not cancelled.
        err, add_event, _, _ = await self._monitor(
            controller,
            status_lib.ClusterStatus.UP,
            cluster_events=events,
            job_statuses=[(job_lib.JobStatus.CANCELLED, None),
                          self._StopLoop()])
        assert isinstance(err, asyncio.CancelledError)
        add_event.assert_awaited_once()
        await asyncio.sleep(0)
        assert run_task.cancelled()

    @pytest.mark.asyncio
    async def test_user_stop_before_the_last_launch_still_cancels(self):
        # The user stopped the cluster, then it was started again.
        run_task = asyncio.create_task(asyncio.sleep(100))
        controller = self._make_controller(run_task)
        now = time.time()
        events = [{
            'reason': 'Cluster was stopped by user alice.',
            'transitioned_at': now - 60
        }]
        err, add_event, _, _ = await self._monitor(
            controller,
            status_lib.ClusterStatus.UP,
            cluster_events=events,
            launched_at=now - 30,
            job_statuses=[(job_lib.JobStatus.CANCELLED, None),
                          self._StopLoop()])
        assert isinstance(err, asyncio.CancelledError)
        add_event.assert_awaited_once()
        await asyncio.sleep(0)
        assert run_task.cancelled()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('case', ['events_error', 'row_gone'])
    async def test_teardown_check_unsure_polls_again(self, case):
        # E.g. the user's down removed the row between the refresh and the read.
        run_task = asyncio.create_task(asyncio.sleep(100))
        controller = self._make_controller(run_task)
        err, add_event, fail, _ = await self._monitor(
            controller,
            status_lib.ClusterStatus.UP,
            job_statuses=[(job_lib.JobStatus.CANCELLED, None),
                          self._StopLoop()],
            events_error=(ValueError('Hash for cluster not found.')
                          if case == 'events_error' else None),
            row_gone=case == 'row_gone')
        assert isinstance(err, self._StopLoop)
        add_event.assert_not_awaited()
        fail.assert_not_called()
        assert not run_task.cancelled()
        run_task.cancel()

    @pytest.mark.asyncio
    async def test_cancelled_with_cluster_not_up_recovers(self):
        # E.g. the GPU healer marks the cluster INIT before it cancels the
        # job: that is a failure to recover from, not a cancel.
        controller = self._make_controller(None)
        err, add_event, fail, executor = await self._monitor(
            controller, status_lib.ClusterStatus.INIT)
        assert isinstance(err, self._StopLoop)
        executor.recover.assert_awaited_once()
        fail.assert_not_called()
        for call in add_event.await_args_list:
            assert 'outside the managed jobs controller' not in str(call)

    @pytest.mark.asyncio
    async def test_cancel_in_run_task_completes_cleanup(self):
        """A monitor in run()'s own task must not leave a cancel pending.

        A pending self-cancel would interrupt the first await in run()'s
        finally and skip the cleanup there.
        """
        controller = JobController.__new__(JobController)
        controller._job_id = 42
        controller._emergency_backoff_seconds = None
        controller._dag = MagicMock()
        controller._dag.is_job_group.return_value = False
        controller._dag.tasks = [MagicMock()]
        done = []

        async def monitor_cancelled(task_id, task):
            del task_id, task
            controller._cancel_run_task()
            raise asyncio.CancelledError()

        async def yielding(name, *args, **kwargs):
            del args
            # Yield like a real DB write; a pending cancel lands here.
            await asyncio.sleep(0)
            done.append((name, kwargs.get('on_cancel')))

        controller._run_one_task = monitor_cancelled
        controller._cancel_dynamic_members = (
            lambda *a, **kw: yielding('sweep', *a, **kw))
        state = controller_module.managed_job_state
        with patch.object(state, 'get_unsucceeded_dependencies_async',
                          new=AsyncMock(return_value=[])), \
             patch.object(state, 'get_dependencies_finished_at_async',
                          new=AsyncMock(return_value=None)), \
             patch.object(state, 'set_cancelling_async',
                          new=lambda **kw: yielding('cancelling', **kw)), \
             patch.object(state, 'set_cancelled_async', new=AsyncMock()) as \
                 cancelled, \
             patch.object(managed_job_utils, 'event_callback_func'):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(controller.run())
        assert done == [('cancelling', None), ('sweep', True)]
        # run_job_loop writes CANCELLED after cleanup.
        cancelled.assert_not_called()


class TestJobGroupMemberCancel:
    """A member cancelled on its cluster cancels the whole job group."""

    @staticmethod
    def _make_controller(names, primaries):
        tasks = []
        for name in names:
            task = MagicMock()
            task.name = name
            task.envs = {}
            tasks.append(task)
        controller = MagicMock(spec=JobController)
        controller._job_id = 42
        controller._pool = None
        controller._dag = MagicMock()
        controller._dag.name = 'group'
        controller._dag.tasks = tasks
        controller._dag.primary_tasks = primaries
        controller._dag.inter_connection_enabled.return_value = False
        controller._dag.get_termination_delay_secs.return_value = 3600
        controller._prepare_job_group_task_for_launch = AsyncMock(
            side_effect=lambda task, task_id, *a, **kw:
            (f'cluster-{task_id}', MagicMock()))
        controller._cleanup_job_group_clusters = AsyncMock()
        controller._cancel_dynamic_members = AsyncMock()
        controller._cleanup_cluster = AsyncMock()
        controller._cancel_run_task = (
            lambda: JobController._cancel_run_task(controller))
        controller._terminate_auxiliary_jobs = (
            lambda *a: JobController._terminate_auxiliary_jobs(controller, *a))
        return controller

    async def _run(self,
                   controller,
                   statuses,
                   cancelled_member,
                   copying_member=None,
                   late_statuses=None,
                   status_read_error=None,
                   copy_hangs=False,
                   second_cancel=False,
                   slow_cleanup=0):
        """Run _run_job_group; `cancelled_member` is cancelled on its cluster.

        Returns the order in which the cancelled monitors finished their
        cleanup and `_run_job_group` exited ('run-done').
        """
        order = []

        async def monitor(task_id, *args, **kwargs):
            del args, kwargs
            if task_id == cancelled_member:
                for _ in range(5):
                    await asyncio.sleep(0)
                controller._cancel_run_task()
                raise asyncio.CancelledError()
            # A status written after the monitor started.
            if late_statuses and task_id in late_statuses:
                statuses[task_id] = late_statuses[task_id]
            if task_id == copying_member:
                # Succeeded, and still copying its logs when the cancel lands.
                statuses[task_id] = managed_job_state.ManagedJobStatus.SUCCEEDED
                for _ in range(20):
                    await asyncio.sleep(0)
                if copy_hangs:
                    try:
                        await asyncio.sleep(3600)
                    except asyncio.CancelledError:
                        for _ in range(3):
                            await asyncio.sleep(0)
                        order.append(f'copy-cancelled-{task_id}')
                        raise
                order.append(f'copied-{task_id}')
                return True
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                # Cleanup that yields, like a monitor in recover().
                for _ in range(3):
                    await asyncio.sleep(0)
                if slow_cleanup:
                    # Like cancelling the launch request; must not be cut.
                    try:
                        await asyncio.sleep(slow_cleanup)
                    except asyncio.CancelledError:
                        order.append(f'interrupted-{task_id}')
                        raise
                order.append(task_id)
                raise

        async def run_job_group():
            try:
                await JobController._run_job_group(controller)
            finally:
                order.append('run-done')

        controller._monitor_job_group_task = monitor

        async def status_of(job_id, task_id):
            del job_id
            return statuses[task_id]

        with patch('sky.jobs.controller.managed_job_runtime') as runtime, \
             patch('sky.jobs.controller.managed_job_state') as state, \
             patch('sky.jobs.controller.managed_job_utils'), \
             patch('sky.jobs.controller.global_user_state'), \
             patch('sky.jobs.controller.job_group_networking') as networking, \
             patch('sky.jobs.controller.context') as ctx:
            runtime.is_registered.return_value = False
            state.ManagedJobStatus = managed_job_state.ManagedJobStatus
            state.RecoverySource = managed_job_state.RecoverySource
            state.get_job_status_with_task_id_async = AsyncMock(
                side_effect=status_of)
            state.get_all_task_ids_statuses_async = AsyncMock(
                side_effect=status_read_error or
                (lambda job_id: list(statuses.items())))
            state.has_open_emergency_episode_async = AsyncMock(
                return_value=False)
            networking.dns_addresses_for_task.return_value = None
            ctx.contextual_async = lambda f: f
            run_task = asyncio.create_task(run_job_group())
            controller._run_task = run_task

            async def cancel_again():
                # Lands while the group waits for the hung log copy.
                for _ in range(60):
                    await asyncio.sleep(0)
                run_task.cancel()

            if second_cancel:
                again = asyncio.create_task(cancel_again())
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run_task, timeout=5)
            if second_cancel:
                await again
                for _ in range(10):
                    await asyncio.sleep(0)
        return order

    @pytest.mark.asyncio
    async def test_member_cancel_cancels_the_job_group(self):
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher'], ['trainer'])
        cancelled = await self._run(controller, {
            0: running,
            1: running
        },
                                    cancelled_member=0)
        # The sibling's monitor finishes its cleanup before the job does.
        assert cancelled == [1, 'run-done']

    @pytest.mark.asyncio
    async def test_member_cancel_waits_for_a_finished_members_log_copy(self):
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher', 'aux'],
                                           ['trainer'])
        order = await self._run(controller, {
            0: running,
            1: running,
            2: running
        },
                                cancelled_member=1,
                                copying_member=0)
        # The finished trainer is not cancelled mid-copy; aux is.
        assert order[-1] == 'run-done'
        assert sorted(map(str, order[:-1])) == ['2', 'copied-0']

    @pytest.mark.asyncio
    async def test_second_cancel_during_the_wait_stops_a_finished_member(self):
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher', 'aux'],
                                           ['trainer'])
        order = await self._run(controller, {
            0: running,
            1: running,
            2: running
        },
                                cancelled_member=1,
                                copying_member=0,
                                copy_hangs=True,
                                second_cancel=True)
        # The hung copy is cancelled too, and stops before the job does.
        assert order == [2, 'copy-cancelled-0', 'run-done']

    @pytest.mark.asyncio
    async def test_member_cancel_bounds_the_wait_for_a_finished_member(self):
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher', 'aux'],
                                           ['trainer'])
        with patch.object(controller_module, '_SUCCEEDED_MEMBER_WAIT_SECONDS',
                          0.05):
            order = await self._run(controller, {
                0: running,
                1: running,
                2: running
            },
                                    cancelled_member=1,
                                    copying_member=0,
                                    copy_hangs=True)
        # The hung copy is cancelled after the wait, and the job waits for it.
        assert order == [2, 'copy-cancelled-0', 'run-done']

    @pytest.mark.asyncio
    async def test_wait_timeout_does_not_cut_a_cancelled_members_cleanup(self):
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher', 'aux'],
                                           ['trainer'])
        with patch.object(controller_module, '_SUCCEEDED_MEMBER_WAIT_SECONDS',
                          0.05):
            order = await self._run(controller, {
                0: running,
                1: running,
                2: running
            },
                                    cancelled_member=1,
                                    copying_member=0,
                                    copy_hangs=True,
                                    slow_cleanup=0.3)
        # aux's slow cleanup outlives the wait and still completes.
        assert order == ['copy-cancelled-0', 2, 'run-done']

    @pytest.mark.asyncio
    async def test_member_cancel_stops_a_live_member_marked_cancelled(self):
        # Another auxiliary's termination marks the whole job CANCELLED while
        # this auxiliary's monitor still runs; it must not be waited for.
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher', 'aux'],
                                           ['trainer'])
        order = await self._run(
            controller, {
                0: running,
                1: running,
                2: running
            },
            cancelled_member=1,
            late_statuses={2: managed_job_state.ManagedJobStatus.CANCELLED})
        assert order == [0, 2, 'run-done']

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'error', [asyncio.CancelledError(),
                  RuntimeError('db down')])
    async def test_status_read_error_stops_every_monitor(self, error):
        # A second cancel or a DB error during the status read.
        running = managed_job_state.ManagedJobStatus.RUNNING
        controller = self._make_controller(['trainer', 'watcher', 'aux'],
                                           ['trainer'])
        order = await self._run(controller, {
            0: running,
            1: running,
            2: running
        },
                                cancelled_member=1,
                                copying_member=0,
                                status_read_error=error)
        assert order == [2, 'run-done']

    @pytest.mark.asyncio
    async def test_auxiliary_cancel_during_termination_delay(self):
        # Primaries are done and both auxiliaries wait out their termination
        # delay. Cancelling run() kills both terminate_one in their sleep,
        # before they cancel their monitors.
        controller = self._make_controller(['trainer', 'aux-a', 'aux-b'],
                                           ['trainer'])
        running = managed_job_state.ManagedJobStatus.RUNNING
        cancelled = await self._run(controller, {
            0: managed_job_state.ManagedJobStatus.SUCCEEDED,
            1: running,
            2: running
        },
                                    cancelled_member=1)
        assert cancelled == [2, 'run-done']
