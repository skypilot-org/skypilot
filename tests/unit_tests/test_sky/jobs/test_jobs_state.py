"""Unit tests for sky.jobs.state module."""

import asyncio
import contextlib
import datetime
import random
import shlex
import textwrap
import threading
import time
from typing import Optional
from unittest import mock

import filelock
import pytest
import sqlalchemy
from sqlalchemy import create_engine
from sqlalchemy import orm
from sqlalchemy.ext.asyncio import create_async_engine

from sky.jobs import constants as managed_job_constants
from sky.jobs import state
from sky.jobs import utils as jobs_utils
from sky.skylet import constants


@pytest.fixture
def _mock_managed_jobs_db_conn(tmp_path, monkeypatch):
    """Create a temporary SQLite DB for managed jobs state and monkeypatch engines.

    Follows the pattern from test_managed_jobs_service.py.
    """
    db_path = tmp_path / 'managed_jobs_testing.db'
    engine = create_engine(f'sqlite:///{db_path}')
    async_engine = create_async_engine(f'sqlite+aiosqlite:///{db_path}',
                                       connect_args={'timeout': 30})

    # Monkeypatch Alembic DB lock to a workspace path to avoid writing to ~/.sky
    @contextlib.contextmanager
    def _tmp_db_lock(_section: str):
        lock_path = tmp_path / f'.{_section}.lock'
        with filelock.FileLock(str(lock_path), timeout=10):
            yield

    monkeypatch.setattr(state.migration_utils, 'db_lock', _tmp_db_lock)

    # Monkeypatch module-level engines used by state
    monkeypatch.setattr(state._db_manager, '_engine', engine)
    monkeypatch.setattr(state._db_manager, '_engine_async', async_engine)

    # Create schema
    state.create_table(engine)

    yield engine


@pytest.fixture
def _seed_test_jobs(_mock_managed_jobs_db_conn):
    """Seed the database with test jobs in various states for comprehensive testing."""

    # Mock callback function for async state transitions
    async def mock_callback(status: str):
        pass

    async def create_job_states():
        # Job 1: PENDING state (just created)
        job_id1 = state.set_job_info_without_job_id(name='test-job-a',
                                                    workspace='ws1',
                                                    entrypoint='ep1',
                                                    pool='pool1',
                                                    pool_hash='hash123',
                                                    user_hash='user1')
        state.set_pending(job_id1,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        # Set priority and schedule state
        state.scheduler_set_waiting([job_id1], '/tmp/dag1.yaml',
                                    '/tmp/user1.yaml', '/tmp/env1', None, 100)

        # Job 2: STARTING state (launched but not yet running)
        job_id2 = state.set_job_info_without_job_id(name='test-job-b',
                                                    workspace='ws1',
                                                    entrypoint='ep2',
                                                    pool=None,
                                                    pool_hash=None,
                                                    user_hash='user1')
        state.set_pending(job_id2,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([job_id2], '/tmp/dag2.yaml',
                                    '/tmp/user2.yaml', '/tmp/env2', None, 200)
        await state.set_starting_async(job_id2, 0, 'run_123', time.time(), '{}',
                                       {}, mock_callback)

        # Job 3: RUNNING state (actively running)
        job_id3 = state.set_job_info_without_job_id(name='test-job-a',
                                                    workspace='ws2',
                                                    entrypoint='ep3',
                                                    pool='pool2',
                                                    pool_hash=None,
                                                    user_hash='user2')
        state.set_pending(job_id3,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([job_id3], '/tmp/dag3.yaml',
                                    '/tmp/user3.yaml', '/tmp/env3', None, 50)
        await state.set_starting_async(job_id3, 0, 'run_456', time.time(), '{}',
                                       {}, mock_callback)
        await state.set_started_async(job_id3, 0, time.time(), mock_callback)

        # Job 4: SUCCEEDED state (completed successfully)
        job_id4 = state.set_job_info_without_job_id(name='test-job-c',
                                                    workspace='ws1',
                                                    entrypoint='ep4',
                                                    pool='pool1',
                                                    pool_hash='hash123',
                                                    user_hash='user1')
        state.set_pending(job_id4,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([job_id4], '/tmp/dag4.yaml',
                                    '/tmp/user4.yaml', '/tmp/env4', None, 75)
        await state.set_starting_async(job_id4, 0, 'run_789', time.time(), '{}',
                                       {}, mock_callback)
        await state.set_started_async(job_id4, 0, time.time(), mock_callback)
        await state.set_succeeded_async(job_id4, 0, time.time(), mock_callback)
        state.scheduler_set_done(job_id4)

        # Job 5: FAILED state
        job_id5 = state.set_job_info_without_job_id(name='test-job-d',
                                                    workspace='ws2',
                                                    entrypoint='ep5',
                                                    pool=None,
                                                    pool_hash=None,
                                                    user_hash='user2')
        state.set_pending(job_id5,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([job_id5], '/tmp/dag5.yaml',
                                    '/tmp/user5.yaml', '/tmp/env5', None, 150)
        await state.set_starting_async(job_id5, 0, 'run_abc', time.time(), '{}',
                                       {}, mock_callback)
        await state.set_started_async(job_id5, 0, time.time(), mock_callback)
        await state.set_failed_async(job_id5, 0, state.ManagedJobStatus.FAILED,
                                     'Test failure', mock_callback)
        state.scheduler_set_done(job_id5)

        return {
            'job_id1': job_id1,
            'job_id2': job_id2,
            'job_id3': job_id3,
            'job_id4': job_id4,
            'job_id5': job_id5,
        }

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(create_job_states())
    finally:
        loop.close()


@pytest.fixture
def _seed_multi_task_job(_mock_managed_jobs_db_conn):
    """Seed a multi-task (pipeline) job plus an unrelated terminal job.

    The pipeline job has task 0 SUCCEEDED and task 1 RUNNING, so the job
    overall is still running. A second single-task FAILED job exists so that
    filter assertions prove row selection among other jobs, not just against
    a one-job database. Used to characterize how the row/task-level
    `statuses` filter behaves on pipelines.

    Returns a dict with 'pipeline_job_id' and 'failed_job_id'.
    """

    async def mock_callback(status: str):
        pass

    async def create_jobs():
        pipeline_job_id = state.set_job_info_without_job_id(
            name='pipe-status-test',
            workspace='ws1',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user1')
        # Two tasks under one job.
        state.set_pending(pipeline_job_id,
                          task_id=0,
                          task_name='extract',
                          resources_str='{}',
                          metadata='{}')
        state.set_pending(pipeline_job_id,
                          task_id=1,
                          task_name='transform',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([pipeline_job_id], '/tmp/dag.yaml',
                                    '/tmp/user.yaml', '/tmp/env', None, 100)
        # Task 0 -> SUCCEEDED.
        await state.set_starting_async(pipeline_job_id, 0, 'run_0', time.time(),
                                       '{}', {}, mock_callback)
        await state.set_started_async(pipeline_job_id, 0, time.time(),
                                      mock_callback)
        await state.set_succeeded_async(pipeline_job_id, 0, time.time(),
                                        mock_callback)
        # Task 1 -> RUNNING (job not done: no scheduler_set_done).
        await state.set_starting_async(pipeline_job_id, 1, 'run_1', time.time(),
                                       '{}', {}, mock_callback)
        await state.set_started_async(pipeline_job_id, 1, time.time(),
                                      mock_callback)

        # An unrelated single-task job that already FAILED.
        failed_job_id = state.set_job_info_without_job_id(
            name='other-failed-job',
            workspace='ws1',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user1')
        state.set_pending(failed_job_id,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([failed_job_id], '/tmp/dag-failed.yaml',
                                    '/tmp/user-failed.yaml', '/tmp/env-failed',
                                    None, 100)
        await state.set_starting_async(failed_job_id, 0, 'run_failed',
                                       time.time(), '{}', {}, mock_callback)
        await state.set_started_async(failed_job_id, 0, time.time(),
                                      mock_callback)
        await state.set_failed_async(failed_job_id, 0,
                                     state.ManagedJobStatus.FAILED,
                                     'Test failure', mock_callback)
        state.scheduler_set_done(failed_job_id)
        return {
            'pipeline_job_id': pipeline_job_id,
            'failed_job_id': failed_job_id,
        }

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(create_jobs())
    finally:
        loop.close()


class TestMapResponseFieldToDbColumn:
    """Test class for _map_response_field_to_db_column function."""

    def test_alias_mapping_job_id(self):
        """Test alias mapping for '_job_id' field."""
        result = state._map_response_field_to_db_column('_job_id')
        assert result == state.spot_table.c.job_id

    def test_alias_mapping_task_name(self):
        """Test alias mapping for '_task_name' field."""
        result = state._map_response_field_to_db_column('_task_name')
        assert result == state.spot_table.c.job_name

    def test_alias_mapping_public_job_id(self):
        """Test alias mapping for 'job_id' field (public job id)."""
        result = state._map_response_field_to_db_column('job_id')
        assert result == state.spot_table.c.spot_job_id

    def test_alias_mapping_job_name(self):
        """Test alias mapping for 'job_name' field."""
        result = state._map_response_field_to_db_column('job_name')
        assert result == state.job_info_table.c.name

    def test_alias_mapping_job_info_job_id(self):
        """Test alias mapping for '_job_info_job_id' field."""
        result = state._map_response_field_to_db_column('_job_info_job_id')
        assert result == state.job_info_table.c.spot_job_id

    def test_direct_match_spot_table(self):
        """Test direct match on spot_table columns."""
        result = state._map_response_field_to_db_column('status')
        assert result == state.spot_table.c.status

        result = state._map_response_field_to_db_column('task_id')
        assert result == state.spot_table.c.task_id

        result = state._map_response_field_to_db_column('submitted_at')
        assert result == state.spot_table.c.submitted_at

    def test_direct_match_job_info_table(self):
        """Test direct match on job_info_table columns."""
        result = state._map_response_field_to_db_column('schedule_state')
        assert result == state.job_info_table.c.schedule_state

        result = state._map_response_field_to_db_column('priority')
        assert result == state.job_info_table.c.priority

        result = state._map_response_field_to_db_column('workspace')
        assert result == state.job_info_table.c.workspace

    def test_unknown_field(self):
        """Test fallback case for unknown fields."""
        with pytest.raises(ValueError, match='Unknown field: unknown_field'):
            state._map_response_field_to_db_column('unknown_field')


class TestGetManagedJobsTotal:
    """Test class for get_managed_jobs_total function."""

    def test_empty_database(self, _mock_managed_jobs_db_conn):
        """Test get_managed_jobs_total with empty database."""
        total = state.get_managed_jobs_total()
        assert total == 0

    def test_with_seeded_jobs(self, _seed_test_jobs):
        """Test get_managed_jobs_total with seeded jobs."""
        total = state.get_managed_jobs_total()
        # We have 5 jobs seeded
        assert total == 5

    def test_incremental_job_addition(self, _mock_managed_jobs_db_conn):
        """Test that total increases as jobs are added."""
        initial_total = state.get_managed_jobs_total()
        assert initial_total == 0

        # Add first job
        job_id1 = state.set_job_info_without_job_id(name='job1',
                                                    workspace='ws1',
                                                    entrypoint='ep1',
                                                    pool=None,
                                                    pool_hash=None,
                                                    user_hash='user1')
        state.set_pending(job_id1, 0, 'task0', '{}', '{}')

        total_after_one = state.get_managed_jobs_total()
        assert total_after_one == 1

        # Add second job
        job_id2 = state.set_job_info_without_job_id(name='job2',
                                                    workspace='ws1',
                                                    entrypoint='ep2',
                                                    pool=None,
                                                    pool_hash=None,
                                                    user_hash='user1')
        state.set_pending(job_id2, 0, 'task0', '{}', '{}')

        total_after_two = state.get_managed_jobs_total()
        assert total_after_two == 2


class TestGetManagedJobsHighestPriority:
    """Test class for get_managed_jobs_highest_priority function."""

    def test_empty_database(self, _mock_managed_jobs_db_conn):
        """Test get_managed_jobs_highest_priority with empty database."""
        priority = state.get_managed_jobs_highest_priority()
        # Should return MIN_PRIORITY when no jobs exist
        assert priority == constants.MIN_PRIORITY

    def test_with_seeded_jobs(self, _seed_test_jobs):
        """Test get_managed_jobs_highest_priority with seeded jobs."""
        # Job 2 has priority 200 and is in LAUNCHING state
        # Job 5 has priority 150 but is in DONE state (terminal)
        # Job 1 has priority 100 and is in WAITING state
        # Job 4 has priority 75 but is in DONE state
        # Job 3 has priority 50 and is in ALIVE state (from set_started_async)
        # Job 2 with priority 200 should be the highest
        priority = state.get_managed_jobs_highest_priority()
        assert priority == 200

    def test_only_terminal_jobs(self, _mock_managed_jobs_db_conn):
        """Test when only terminal jobs exist."""
        # Create a job and mark it as done
        job_id = state.set_job_info_without_job_id(name='job1',
                                                   workspace='ws1',
                                                   entrypoint='ep1',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='user1')
        state.set_pending(job_id, 0, 'task0', '{}', '{}')
        state.scheduler_set_waiting([job_id], '/tmp/dag.yaml', '/tmp/user.yaml',
                                    '/tmp/env', None, 300)
        state.scheduler_set_done(job_id)

        priority = state.get_managed_jobs_highest_priority()
        # Should return MIN_PRIORITY when all jobs are in DONE state
        assert priority == constants.MIN_PRIORITY

    def test_mixed_schedule_states(self, _mock_managed_jobs_db_conn):
        """Test with jobs in various schedule states."""

        async def setup_jobs():
            mock_callback = mock.Mock()

            # Job in WAITING state with priority 100
            job_id1 = state.set_job_info_without_job_id(name='job1',
                                                        workspace='ws1',
                                                        entrypoint='ep1',
                                                        pool=None,
                                                        pool_hash=None,
                                                        user_hash='user1')
            state.set_pending(job_id1, 0, 'task0', '{}', '{}')
            state.scheduler_set_waiting([job_id1], '/tmp/dag1.yaml',
                                        '/tmp/user1.yaml', '/tmp/env1', None,
                                        100)

            # Job in LAUNCHING state with priority 250
            job_id2 = state.set_job_info_without_job_id(name='job2',
                                                        workspace='ws1',
                                                        entrypoint='ep2',
                                                        pool=None,
                                                        pool_hash=None,
                                                        user_hash='user1')
            state.set_pending(job_id2, 0, 'task0', '{}', '{}')
            state.scheduler_set_waiting([job_id2], '/tmp/dag2.yaml',
                                        '/tmp/user2.yaml', '/tmp/env2', None,
                                        250)
            await state.scheduler_set_launching_async(job_id2)

            # Job in DONE state with priority 500 (should be ignored)
            job_id3 = state.set_job_info_without_job_id(name='job3',
                                                        workspace='ws1',
                                                        entrypoint='ep3',
                                                        pool=None,
                                                        pool_hash=None,
                                                        user_hash='user1')
            state.set_pending(job_id3, 0, 'task0', '{}', '{}')
            state.scheduler_set_waiting([job_id3], '/tmp/dag3.yaml',
                                        '/tmp/user3.yaml', '/tmp/env3', None,
                                        500)
            state.scheduler_set_done(job_id3)

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(setup_jobs())
        finally:
            loop.close()

        priority = state.get_managed_jobs_highest_priority()
        # Should return 250 (highest among WAITING and LAUNCHING jobs)
        assert priority == 250


class TestBuildManagedJobsWithFiltersNoStatusQuery:
    """Test class for build_managed_jobs_with_filters_no_status_query function."""

    def test_basic_query_no_filters(self):
        """Test basic query construction without filters."""
        query = state.build_managed_jobs_with_filters_no_status_query()
        # Query should be constructed without errors
        assert query is not None
        # Verify it's a SQLAlchemy Select object
        assert hasattr(query, 'compile')

    def test_with_field_selection(self):
        """Test query with specific field selection."""
        fields = ['job_id', 'job_name', 'status', 'workspace']
        query = state.build_managed_jobs_with_filters_no_status_query(
            fields=fields)
        assert query is not None

    def test_with_job_ids_filter(self):
        """Test query with job_ids filter."""
        job_ids = [1, 2, 3]
        query = state.build_managed_jobs_with_filters_no_status_query(
            job_ids=job_ids)
        assert query is not None

    def test_with_accessible_workspaces_filter(self):
        """Test query with accessible_workspaces filter."""
        workspaces = ['ws1', 'ws2']
        query = state.build_managed_jobs_with_filters_no_status_query(
            accessible_workspaces=workspaces)
        assert query is not None

    def test_with_workspace_match_filter(self):
        """Test query with workspace_match filter."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            workspace_match='test')
        assert query is not None

    def test_with_name_match_filter(self):
        """Test query with name_match filter."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            name_match='job-a')
        assert query is not None

    def test_with_pool_match_filter(self):
        """Test query with pool_match filter."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            pool_match='pool1')
        assert query is not None

    def test_with_user_hashes_filter(self):
        """Test query with user_hashes filter."""
        user_hashes = ['user1', 'user2']
        query = state.build_managed_jobs_with_filters_no_status_query(
            user_hashes=user_hashes)
        assert query is not None

    def test_with_skip_finished_flag(self):
        """Test query with skip_finished flag."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            skip_finished=True)
        assert query is not None

    def test_with_count_only_flag(self):
        """Test query with count_only flag."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            count_only=True)
        assert query is not None

    def test_with_status_count_flag(self):
        """Test query with status_count flag."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            status_count=True)
        assert query is not None

    def test_combined_filters(self):
        """Test query with multiple filters combined."""
        query = state.build_managed_jobs_with_filters_no_status_query(
            job_ids=[1, 2],
            accessible_workspaces=['ws1'],
            name_match='test',
            skip_finished=True)
        assert query is not None


class TestBuildManagedJobsWithFiltersQuery:
    """Test class for build_managed_jobs_with_filters_query function."""

    def test_basic_query_no_filters(self):
        """Test basic query construction without filters."""
        query = state.build_managed_jobs_with_filters_query()
        assert query is not None

    def test_with_status_filter(self):
        """Test query with status filter."""
        statuses = [
            state.ManagedJobStatus.PENDING.value,
            state.ManagedJobStatus.RUNNING.value
        ]
        query = state.build_managed_jobs_with_filters_query(statuses=statuses)
        assert query is not None

    def test_with_multiple_filters_and_status(self):
        """Test query with multiple filters including status."""
        query = state.build_managed_jobs_with_filters_query(
            job_ids=[1, 2, 3],
            accessible_workspaces=['ws1', 'ws2'],
            statuses=[state.ManagedJobStatus.RUNNING.value],
            skip_finished=False)
        assert query is not None

    def test_status_filter_none(self):
        """Test that query works when status filter is None."""
        query = state.build_managed_jobs_with_filters_query(job_ids=[1],
                                                            statuses=None)
        assert query is not None


class TestGetStatusCountWithFilters:
    """Test class for get_status_count_with_filters function."""

    def test_empty_database(self, _mock_managed_jobs_db_conn):
        """Test status count with empty database."""
        result = state.get_status_count_with_filters()
        assert result == {}

    def test_with_seeded_jobs(self, _seed_test_jobs):
        """Test status count with seeded jobs."""
        result = state.get_status_count_with_filters()

        # We have:
        # Job 1: PENDING
        # Job 2: STARTING
        # Job 3: RUNNING
        # Job 4: SUCCEEDED
        # Job 5: FAILED
        assert result[state.ManagedJobStatus.PENDING.value] == 1
        assert result[state.ManagedJobStatus.STARTING.value] == 1
        assert result[state.ManagedJobStatus.RUNNING.value] == 1
        assert result[state.ManagedJobStatus.SUCCEEDED.value] == 1
        assert result[state.ManagedJobStatus.FAILED.value] == 1

    def test_with_job_ids_filter(self, _seed_test_jobs):
        """Test status count with job_ids filter."""
        job_ids = [_seed_test_jobs['job_id1'], _seed_test_jobs['job_id2']]
        result = state.get_status_count_with_filters(job_ids=job_ids)

        # Should only count job 1 (PENDING) and job 2 (STARTING)
        assert result[state.ManagedJobStatus.PENDING.value] == 1
        assert result[state.ManagedJobStatus.STARTING.value] == 1
        assert state.ManagedJobStatus.RUNNING.value not in result
        assert len(result) == 2

    def test_with_workspace_filter(self, _seed_test_jobs):
        """Test status count with accessible_workspaces filter."""
        result = state.get_status_count_with_filters(
            accessible_workspaces=['ws1'])

        # Jobs in ws1: job1 (PENDING), job2 (STARTING), job4 (SUCCEEDED)
        assert result[state.ManagedJobStatus.PENDING.value] == 1
        assert result[state.ManagedJobStatus.STARTING.value] == 1
        assert result[state.ManagedJobStatus.SUCCEEDED.value] == 1
        assert len(result) == 3

    def test_with_skip_finished_flag(self, _seed_test_jobs):
        """Test status count with skip_finished flag."""
        result = state.get_status_count_with_filters(skip_finished=True)

        # Should exclude SUCCEEDED and FAILED jobs
        assert result[state.ManagedJobStatus.PENDING.value] == 1
        assert result[state.ManagedJobStatus.STARTING.value] == 1
        assert result[state.ManagedJobStatus.RUNNING.value] == 1
        assert state.ManagedJobStatus.SUCCEEDED.value not in result
        assert state.ManagedJobStatus.FAILED.value not in result

    def test_with_user_hashes_filter(self, _seed_test_jobs):
        """Test status count with user_hashes filter."""
        result = state.get_status_count_with_filters(user_hashes=['user1'])

        # Jobs with user1: job1 (PENDING), job2 (STARTING), job4 (SUCCEEDED)
        assert result[state.ManagedJobStatus.PENDING.value] == 1
        assert result[state.ManagedJobStatus.STARTING.value] == 1
        assert result[state.ManagedJobStatus.SUCCEEDED.value] == 1
        assert len(result) == 3


class TestGetManagedJobsWithFilters:
    """Test class for get_managed_jobs_with_filters function."""

    def test_empty_database(self, _mock_managed_jobs_db_conn):
        """Test get_managed_jobs_with_filters with empty database."""
        jobs, total = state.get_managed_jobs_with_filters()
        assert jobs == []
        assert total == 0

    def test_with_seeded_jobs(self, _seed_test_jobs):
        """Test get_managed_jobs_with_filters with seeded jobs."""
        jobs, total = state.get_managed_jobs_with_filters()
        assert len(jobs) == 5
        assert total == 5

        # Verify that jobs are returned with correct structure
        for job in jobs:
            assert 'job_id' in job
            assert 'job_name' in job
            assert 'status' in job
            assert isinstance(job['status'], state.ManagedJobStatus)

    def test_with_job_ids_filter(self, _seed_test_jobs):
        """Test filtering by job_ids."""
        job_ids = [_seed_test_jobs['job_id1'], _seed_test_jobs['job_id3']]
        jobs, total = state.get_managed_jobs_with_filters(job_ids=job_ids)

        assert len(jobs) == 2
        assert total == 2
        returned_job_ids = [job['job_id'] for job in jobs]
        assert set(returned_job_ids) == set(job_ids)

    def test_file_contents_not_selected_without_fields(self, _seed_test_jobs):
        """Without fields the queue returns the user YAML, not file contents."""
        job_id = _seed_test_jobs['job_id1']
        jobs, _ = state.get_managed_jobs_with_filters(job_ids=[job_id])
        assert jobs[0]['user_yaml'] == '/tmp/user1.yaml'
        assert jobs[0]['dag_yaml_content'] is None
        assert jobs[0]['env_file_content'] is None
        assert jobs[0]['config_file_content'] is None

        # Naming a column still selects it.
        jobs, _ = state.get_managed_jobs_with_filters(
            job_ids=[job_id], fields=['job_id', 'dag_yaml_content'])
        assert jobs[0]['dag_yaml_content'] == '/tmp/dag1.yaml'

        # The controller reads the contents through their own query.
        contents = state.get_job_file_contents(job_id)
        assert contents['dag_yaml_content'] == '/tmp/dag1.yaml'
        assert contents['env_file_content'] == '/tmp/env1'

    def test_with_workspace_filter(self, _seed_test_jobs):
        """Test filtering by accessible_workspaces."""
        jobs, total = state.get_managed_jobs_with_filters(
            accessible_workspaces=['ws1'])

        # Jobs in ws1: job1, job2, job4
        assert len(jobs) == 3
        assert total == 3
        for job in jobs:
            assert job['workspace'] == 'ws1'

    def test_with_name_match_filter(self, _seed_test_jobs):
        """Test filtering by name_match."""
        jobs, total = state.get_managed_jobs_with_filters(
            name_match='test-job-a')

        # Jobs with name containing 'test-job-a': job1 and job3
        assert len(jobs) == 2
        assert total == 2
        for job in jobs:
            assert 'test-job-a' in job['job_name']

    def test_with_pool_match_filter(self, _seed_test_jobs):
        """Test filtering by pool_match."""
        jobs, total = state.get_managed_jobs_with_filters(pool_match='pool1')

        # Jobs with pool containing 'pool1': job1 and job4
        assert len(jobs) == 2
        assert total == 2
        for job in jobs:
            assert job['pool'] is not None
            assert 'pool1' in job['pool']

    def test_with_user_hashes_filter(self, _seed_test_jobs):
        """Test filtering by user_hashes."""
        jobs, total = state.get_managed_jobs_with_filters(user_hashes=['user2'])

        # Jobs with user2: job3 and job5
        assert len(jobs) == 2
        assert total == 2
        for job in jobs:
            assert job['user_hash'] == 'user2'

    def test_with_status_filter(self, _seed_test_jobs):
        """Test filtering by status."""
        statuses = [
            state.ManagedJobStatus.PENDING.value,
            state.ManagedJobStatus.RUNNING.value
        ]
        jobs, total = state.get_managed_jobs_with_filters(statuses=statuses)

        # Jobs: job1 (PENDING) and job3 (RUNNING)
        assert len(jobs) == 2
        assert total == 2
        for job in jobs:
            assert job['status'] in [
                state.ManagedJobStatus.PENDING, state.ManagedJobStatus.RUNNING
            ]

    def test_with_skip_finished_flag(self, _seed_test_jobs):
        """Test with skip_finished flag."""
        jobs, total = state.get_managed_jobs_with_filters(skip_finished=True)

        # Should exclude SUCCEEDED and FAILED jobs (job4 and job5)
        assert len(jobs) == 3
        assert total == 3
        for job in jobs:
            assert not job['status'].is_terminal()

    def test_with_pagination(self, _seed_test_jobs):
        """Test pagination with page and limit."""
        # Get first page with limit 2
        jobs_page1, total = state.get_managed_jobs_with_filters(page=1, limit=2)
        assert len(jobs_page1) == 2
        assert total == 5  # Total should be all jobs

        # Get second page with limit 2
        jobs_page2, total = state.get_managed_jobs_with_filters(page=2, limit=2)
        assert len(jobs_page2) == 2
        assert total == 5

        # Get third page with limit 2 (should have 1 job)
        jobs_page3, total = state.get_managed_jobs_with_filters(page=3, limit=2)
        assert len(jobs_page3) == 1
        assert total == 5

        # Verify no overlap between pages
        job_ids_page1 = {job['job_id'] for job in jobs_page1}
        job_ids_page2 = {job['job_id'] for job in jobs_page2}
        job_ids_page3 = {job['job_id'] for job in jobs_page3}
        assert len(job_ids_page1 & job_ids_page2) == 0
        assert len(job_ids_page1 & job_ids_page3) == 0
        assert len(job_ids_page2 & job_ids_page3) == 0

    def test_with_field_selection(self, _seed_test_jobs):
        """Test with specific field selection."""
        fields = ['job_id', 'job_name', 'status']
        jobs, total = state.get_managed_jobs_with_filters(fields=fields)

        assert len(jobs) == 5
        assert total == 5
        for job in jobs:
            # Selected fields should be present
            assert 'job_id' in job
            assert 'job_name' in job
            assert 'status' in job

    def test_combined_filters(self, _seed_test_jobs):
        """Test with multiple filters combined."""
        jobs, total = state.get_managed_jobs_with_filters(
            accessible_workspaces=['ws1'],
            statuses=[
                state.ManagedJobStatus.PENDING.value,
                state.ManagedJobStatus.STARTING.value
            ],
            user_hashes=['user1'])

        # Should match job1 (PENDING, ws1, user1) and job2 (STARTING, ws1, user1)
        assert len(jobs) == 2
        assert total == 2
        for job in jobs:
            assert job['workspace'] == 'ws1'
            assert job['user_hash'] == 'user1'
            assert job['status'] in [
                state.ManagedJobStatus.PENDING, state.ManagedJobStatus.STARTING
            ]

    def test_job_ordering(self, _seed_test_jobs):
        """Test that jobs are returned in descending order by job_id."""
        jobs, total = state.get_managed_jobs_with_filters()

        # According to the query, jobs should be ordered by spot_job_id desc
        job_ids = [job['job_id'] for job in jobs]
        assert job_ids == sorted(job_ids, reverse=True)

    def test_with_workspace_match(self, _seed_test_jobs):
        """Test filtering by workspace_match (partial match)."""
        jobs, total = state.get_managed_jobs_with_filters(workspace_match='ws')

        # All jobs have workspaces starting with 'ws'
        assert len(jobs) == 5
        assert total == 5


class TestGetLatestRecoveryReasons:
    """Recovery-reason coverage via get_latest_recovery_and_pending_reasons."""

    def test_empty_job_ids(self, _mock_managed_jobs_db_conn):
        assert state.get_latest_recovery_and_pending_reasons([], [])[0] == {}

    def test_latest_reason_wins_and_filters(self, _mock_managed_jobs_db_conn):
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        # Job 1: two RECOVERING events -> the latest reason wins.
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            'older reason',
                            timestamp=early)
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            'OOMKilled (exit code 137)',
                            timestamp=late)
        # Job 2: a RUNNING event is ignored; only the RECOVERING reason returns.
        state.add_job_event(2,
                            0,
                            state.ManagedJobStatus.RUNNING,
                            'Job has recovered',
                            timestamp=late)
        state.add_job_event(2,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            'preempted',
                            timestamp=early)
        # Job 3 has a RECOVERING event but is not requested.
        state.add_job_event(3,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            'unrelated',
                            timestamp=late)
        result = state.get_latest_recovery_and_pending_reasons([1, 2], [])[0]
        assert result == {
            1: 'OOMKilled (exit code 137)',
            2: 'preempted',
        }

    def test_empty_reason_skipped(self, _mock_managed_jobs_db_conn):
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        # The most recent RECOVERING event has an empty reason -> fall back to
        # the most recent non-empty one.
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            'real reason',
                            timestamp=early)
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            '',
                            timestamp=late)
        assert state.get_latest_recovery_and_pending_reasons([1], [])[0] == {
            1: 'real reason'
        }

    def test_no_recovering_events_returns_empty(self,
                                                _mock_managed_jobs_db_conn):
        state.add_job_event(1, 0, state.ManagedJobStatus.RUNNING, 'running')
        assert state.get_latest_recovery_and_pending_reasons([1], [])[0] == {}


class TestGetLatestCancelRequestReasons:
    """Who-requested-the-cancel lookup for the `details` column."""

    def test_empty_job_ids(self, _mock_managed_jobs_db_conn):
        assert state.get_cancel_request_reasons([]) == {}

    def test_attributed_request_wins_over_generic_cancelling(
            self, _mock_managed_jobs_db_conn):
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        attributed = ('Cancellation requested by user alice '
                      '(request ID: 9b6e6396-0000-4000-8000-000000000000)')
        # The request event is written first; the controller's generic
        # CANCELLING event lands later and must not shadow it.
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            attributed,
                            timestamp=early)
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            'Job is cancelling',
                            timestamp=late)
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLED,
                            'Job has been cancelled',
                            timestamp=late)
        # Job 2 was cancelled without an attributed request (internal cancel).
        state.add_job_event(2,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            'Job is cancelling',
                            timestamp=late)
        # Job 3 is attributed but not requested.
        state.add_job_event(3,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            'Cancellation requested by user bob',
                            timestamp=late)
        assert state.get_cancel_request_reasons([1, 2]) == {1: attributed}

    def test_first_attributed_request_wins(self, _mock_managed_jobs_db_conn):
        # alice's targeted cancel caused the cancellation; bob's fleet-wide
        # cancel arrived while the job was already CANCELLING and is in the
        # event log but is not why the job ended.
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            'Cancellation requested by user alice',
                            timestamp=early)
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            'Cancellation requested by user bob',
                            timestamp=late)
        assert state.get_cancel_request_reasons([1]) == {
            1: 'Cancellation requested by user alice'
        }


class TestJobEventRetentionKeepsCancelRequests:
    """The attributed cancel-request event outlives job-event retention."""

    @pytest.mark.asyncio
    async def test_cancel_request_event_survives_cleanup(
            self, _mock_managed_jobs_db_conn):
        old = datetime.datetime.now() - datetime.timedelta(days=60)
        recent = datetime.datetime.now()
        attributed = ('Cancellation requested by user alice '
                      '(request ID: 9b6e6396-0000-4000-8000-000000000000)')
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            attributed,
                            timestamp=old)
        # Everything else past the cutoff goes, including the controller's
        # generic CANCELLING event, a CANCELLING event with no reason at all,
        # and the terminal CANCELLED event.
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            'Job is cancelling',
                            timestamp=old)
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLING,
                            None,
                            timestamp=old)
        state.add_job_event(1,
                            None,
                            state.ManagedJobStatus.CANCELLED,
                            'Job has been cancelled',
                            timestamp=old)
        state.add_job_event(2,
                            0,
                            state.ManagedJobStatus.RUNNING,
                            'Job has started',
                            timestamp=old)
        state.add_job_event(3,
                            0,
                            state.ManagedJobStatus.RUNNING,
                            'Job has started',
                            timestamp=recent)

        await state.cleanup_job_events_with_retention_async(30 * 24)

        remaining = sorted(
            (e['spot_job_id'], e['new_status'].value, e['reason'])
            for job_id in (1, 2, 3)
            for e in state.get_job_events(job_id))
        assert remaining == [
            (1, 'CANCELLING', attributed),
            (3, 'RUNNING', 'Job has started'),
        ]
        # And the requester is still what the queue surfaces.
        assert state.get_cancel_request_reasons([1]) == {1: attributed}


class TestSetRecoveringEventReason:
    """Reason/code selection for the RECOVERING event in set_recovering_async.

    Priority: external failures (plugin-reported), then a user-job failure
    reason (non-zero exit on a healthy cluster), then the last
    cluster event, then the generic preemption fallback.
    """

    async def _run(self, **kwargs):
        with mock.patch.object(state, 'add_job_event_async',
                               new=mock.AsyncMock()) as mock_add_event, \
             mock.patch.object(state, '_retry_task_status_update',
                               new=mock.AsyncMock()):
            await state.set_recovering_async(job_id=1,
                                             task_id=0,
                                             force_transit_to_recovering=False,
                                             callback_func=mock.AsyncMock(),
                                             **kwargs)
        args = mock_add_event.await_args.args
        # add_job_event_async(job_id, task_id, status, reason, code, ...)
        return args[3], args[4]

    @pytest.mark.asyncio
    async def test_user_job_failure_reason_used(self):
        reason, code = await self._run(
            user_job_failure_reason='Job exited with exit code 1')
        assert reason == 'Job exited with exit code 1'
        assert code == state.USER_JOB_FAILURE_EVENT_CODE

    @pytest.mark.asyncio
    async def test_user_job_failure_wins_over_cluster_event(self):
        reason, _ = await self._run(
            cluster_event_reason='some cluster event',
            user_job_failure_reason='Job exited with exit code 1')
        assert reason == 'Job exited with exit code 1'

    @pytest.mark.asyncio
    async def test_external_failures_win_over_user_job_failure(self):
        failures = [
            state.ExternalClusterFailure(code='GPU_ERR', reason='gpu died')
        ]
        reason, code = await self._run(
            external_failures=failures,
            user_job_failure_reason='Job exited with exit code 1')
        assert reason == 'gpu died'
        assert code == 'GPU_ERR'

    @pytest.mark.asyncio
    async def test_default_reason_unchanged(self):
        reason, code = await self._run()
        assert reason == 'Cluster preempted or failed, recovering'
        assert code is None


class TestSetFailedEventCode:
    """set_failed_async stamps USER_JOB_FAILURE only for user-error types.

    FAILED and FAILED_SETUP mean the user's own program or setup command
    failed; controller/infra/resource failure types must not carry the code.
    """

    async def _run(self, failure_type):
        with mock.patch.object(state, 'add_job_event_async',
                               new=mock.AsyncMock()) as mock_add_event, \
             mock.patch.object(state, '_retry_session',
                               new=mock.AsyncMock(return_value=True)):
            await state.set_failed_async(job_id=1,
                                         task_id=0,
                                         failure_type=failure_type,
                                         failure_reason='boom')
        # add_job_event_async(job_id, task_id, status, reason, code)
        return mock_add_event.await_args.args

    @pytest.mark.asyncio
    async def test_failed_stamps_user_job_failure(self):
        args = await self._run(state.ManagedJobStatus.FAILED)
        assert args[4] == state.USER_JOB_FAILURE_EVENT_CODE

    @pytest.mark.asyncio
    async def test_failed_setup_stamps_user_job_failure(self):
        args = await self._run(state.ManagedJobStatus.FAILED_SETUP)
        assert args[4] == state.USER_JOB_FAILURE_EVENT_CODE

    @pytest.mark.asyncio
    async def test_failed_controller_has_no_code(self):
        args = await self._run(state.ManagedJobStatus.FAILED_CONTROLLER)
        assert args[4] is None


class TestCancelEventsOnlyOnTransition:
    """CANCELLING/CANCELLED events are recorded only on a real transition.

    The controller also calls these setters on already-terminal jobs (e.g.
    right after a task fails); previously the event was written before the
    row update was attempted, so every failed job's event log ended with a
    spurious CANCELLING/CANCELLED pair.
    """

    async def _run(self, func, updated):
        with mock.patch.object(state, 'add_job_event_async',
                               new=mock.AsyncMock()) as mock_add_event, \
             mock.patch.object(state, '_retry_session',
                               new=mock.AsyncMock(return_value=updated)):
            await func(1, mock.AsyncMock())
        return mock_add_event

    @pytest.mark.asyncio
    async def test_cancelling_event_written_on_transition(self):
        mock_add_event = await self._run(state.set_cancelling_async, True)
        mock_add_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancelling_event_skipped_when_terminal(self):
        mock_add_event = await self._run(state.set_cancelling_async, False)
        mock_add_event.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancelled_event_written_on_transition(self):
        mock_add_event = await self._run(state.set_cancelled_async, True)
        mock_add_event.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cancelled_event_skipped_when_not_cancelling(self):
        mock_add_event = await self._run(state.set_cancelled_async, False)
        mock_add_event.assert_not_awaited()


# Fixed epoch timestamps (seconds) for the time-range fixture, stored as
# sqlalchemy.Float columns like time.time().
_T100 = 100.0
_T200 = 200.0
_T300 = 300.0
# How long after submission the seeded jobs began launching. Larger than the
# spread of the submission times, so a window that matched on the launch time
# (submitted_at) instead of the submission time (created_at) would fail.
_LAUNCH_DELAY = 1000.0
# Bounds far in the past (_T*, ~1970) and future (~year 2286) relative to the
# current time, used for jobs submitted just now.
_FAR_FUTURE = 9_999_999_999.0


def _set_created_at(engine, job_id: int, created_at: Optional[float]) -> None:
    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.update(state.spot_table).where(
                state.spot_table.c.spot_job_id == job_id).values(
                    created_at=created_at))


@pytest.fixture
def _seed_timed_jobs(_mock_managed_jobs_db_conn):
    """Seed three RUNNING jobs with explicit, distinct submission times."""

    async def mock_callback(status: str):
        pass

    async def create_job_states():
        ids = {}
        for key, workspace, submit_time in (
            ('early', 'ws1', _T100),
            ('mid', 'ws1', _T200),
            ('late', 'ws2', _T300),
        ):
            job_id = state.set_job_info_without_job_id(name=f'job-{key}',
                                                       workspace=workspace,
                                                       entrypoint='ep',
                                                       pool=None,
                                                       pool_hash=None,
                                                       user_hash='user1')
            state.set_pending(job_id,
                              task_id=0,
                              task_name='task0',
                              resources_str='{}',
                              metadata='{}')
            _set_created_at(_mock_managed_jobs_db_conn, job_id, submit_time)
            state.scheduler_set_waiting([job_id], f'/tmp/dag-{key}.yaml',
                                        f'/tmp/user-{key}.yaml',
                                        f'/tmp/env-{key}', None, 100)
            launch_time = submit_time + _LAUNCH_DELAY
            await state.set_starting_async(job_id, 0, f'run-{key}', launch_time,
                                           '{}', {}, mock_callback)
            await state.set_started_async(job_id, 0, launch_time, mock_callback)
            ids[key] = job_id
        return ids

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(create_job_states())
    finally:
        loop.close()


@pytest.fixture
def _seed_pending_job(_mock_managed_jobs_db_conn):
    """Seed one job left in PENDING: submitted now, never launched."""
    job_id = state.set_job_info_without_job_id(name='job-pending',
                                               workspace='ws1',
                                               entrypoint='ep',
                                               pool=None,
                                               pool_hash=None,
                                               user_hash='user1')
    state.set_pending(job_id,
                      task_id=0,
                      task_name='task0',
                      resources_str='{}',
                      metadata='{}')
    return job_id


@pytest.fixture
def _seed_cancelled_while_pending(_mock_managed_jobs_db_conn):
    """Seed a job cancelled while PENDING: terminal, submitted now, and never
    launched (NULL submitted_at)."""
    job_id = state.set_job_info_without_job_id(name='job-cancelled',
                                               workspace='ws1',
                                               entrypoint='ep',
                                               pool=None,
                                               pool_hash=None,
                                               user_hash='user1')
    state.set_pending(job_id,
                      task_id=0,
                      task_name='task0',
                      resources_str='{}',
                      metadata='{}')
    state.scheduler_set_waiting([job_id], '/tmp/dag-c.yaml', '/tmp/user-c.yaml',
                                '/tmp/env-c', None, 100)
    state.set_pending_cancelled(job_id)
    return job_id


@pytest.fixture
def _seed_job_without_submission_time(_mock_managed_jobs_db_conn):
    """Seed a PENDING job with neither created_at nor submitted_at, as written
    before the created_at column existed."""
    job_id = state.set_job_info_without_job_id(name='job-old',
                                               workspace='ws1',
                                               entrypoint='ep',
                                               pool=None,
                                               pool_hash=None,
                                               user_hash='user1')
    state.set_pending(job_id,
                      task_id=0,
                      task_name='task0',
                      resources_str='{}',
                      metadata='{}')
    _set_created_at(_mock_managed_jobs_db_conn, job_id, None)
    return job_id


async def _noop_callback(status: str) -> None:
    del status


async def _seed_job(engine,
                    name: str,
                    created_at: Optional[float],
                    launch_time: Optional[float],
                    num_tasks: int = 1,
                    execution: Optional[str] = None) -> int:
    """Seed a job whose tasks were all submitted at created_at, with task 0
    launched at launch_time (left PENDING when None)."""
    job_id = state.set_job_info_without_job_id(name=name,
                                               workspace='ws1',
                                               entrypoint='ep',
                                               pool=None,
                                               pool_hash=None,
                                               user_hash='user1',
                                               execution=execution)
    for task_id in range(num_tasks):
        state.set_pending(job_id,
                          task_id=task_id,
                          task_name=f'task{task_id}',
                          resources_str='{}',
                          metadata='{}')
    _set_created_at(engine, job_id, created_at)
    state.scheduler_set_waiting([job_id], f'/tmp/dag-{name}.yaml',
                                f'/tmp/user-{name}.yaml', f'/tmp/env-{name}',
                                None, 100)
    if launch_time is not None:
        await _launch_task(job_id, 0, launch_time)
    return job_id


async def _launch_task(job_id: int, task_id: int, launch_time: float) -> None:
    await state.set_starting_async(job_id, task_id, f'run-{job_id}-{task_id}',
                                   launch_time, '{}', {}, _noop_callback)


class TestSubmittedAtRangeFilter:
    """Time-range filter on the submission time (created_at) via
    get_managed_jobs_with_filters."""

    def _submission_times(self, jobs):
        return sorted(job['created_at'] for job in jobs)

    def test_submitted_after_excludes_earlier(self, _seed_timed_jobs):
        jobs, total = state.get_managed_jobs_with_filters(submitted_after=_T200)
        # Inclusive lower bound: mid (_T200) and late (_T300) match.
        assert total == 2
        assert self._submission_times(jobs) == [_T200, _T300]

    def test_submitted_after_boundary_is_inclusive(self, _seed_timed_jobs):
        # A row exactly at submitted_after is included (>=).
        jobs, _ = state.get_managed_jobs_with_filters(submitted_after=_T300)
        assert self._submission_times(jobs) == [_T300]

    def test_submitted_before_excludes_later(self, _seed_timed_jobs):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_before=_T200)
        # Inclusive upper bound: early (_T100) and mid (_T200) match.
        assert total == 2
        assert self._submission_times(jobs) == [_T100, _T200]

    def test_submitted_before_boundary_is_inclusive(self, _seed_timed_jobs):
        jobs, _ = state.get_managed_jobs_with_filters(submitted_before=_T100)
        assert self._submission_times(jobs) == [_T100]

    def test_window_combines_after_and_before(self, _seed_timed_jobs):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_after=_T200, submitted_before=_T200)
        # Only the row exactly at _T200 falls inside [_T200, _T200].
        assert total == 1
        assert self._submission_times(jobs) == [_T200]

    def test_empty_window_returns_nothing(self, _seed_timed_jobs):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_after=_T300 + 1)
        assert jobs == []
        assert total == 0

    def test_no_window_returns_all(self, _seed_timed_jobs):
        jobs, total = state.get_managed_jobs_with_filters()
        assert total == 3
        assert self._submission_times(jobs) == [_T100, _T200, _T300]

    def test_window_with_other_filters(self, _seed_timed_jobs):
        # Combine the window with an accessible_workspaces filter: only the
        # ws1 rows within [_T100, _T200] should match (early, mid).
        jobs, total = state.get_managed_jobs_with_filters(
            accessible_workspaces=['ws1'], submitted_before=_T200)
        assert total == 2
        assert self._submission_times(jobs) == [_T100, _T200]

    def test_status_count_respects_window(self, _seed_timed_jobs):
        # All three jobs are RUNNING; the window must cut the status counts.
        counts = state.get_status_count_with_filters(submitted_after=_T200)
        assert counts == {state.ManagedJobStatus.RUNNING.value: 2}

    # A pending job has not begun launching (NULL submitted_at), and the window
    # matches it by when it was submitted: the current time, for this fixture.
    def test_pending_kept_by_past_lower_bound(self, _seed_pending_job):
        jobs, total = state.get_managed_jobs_with_filters(submitted_after=_T100)
        assert total == 1
        assert jobs[0]['submitted_at'] is None

    def test_pending_dropped_by_past_upper_bound(self, _seed_pending_job):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_before=_T300)
        assert jobs == []
        assert total == 0

    def test_pending_kept_by_future_upper_bound(self, _seed_pending_job):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_before=_FAR_FUTURE)
        assert total == 1
        assert jobs[0]['submitted_at'] is None

    def test_pending_dropped_by_future_lower_bound(self, _seed_pending_job):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_after=_FAR_FUTURE)
        assert jobs == []
        assert total == 0

    # A job cancelled while PENDING never launched, but it was submitted, so
    # the window matches it by its submission time like any other job.
    def test_cancelled_while_pending_kept_by_past_lower_bound(
            self, _seed_cancelled_while_pending):
        jobs, total = state.get_managed_jobs_with_filters(submitted_after=_T100)
        assert total == 1
        assert jobs[0]['submitted_at'] is None
        assert jobs[0]['status'].is_terminal()

    def test_cancelled_while_pending_dropped_by_past_upper_bound(
            self, _seed_cancelled_while_pending):
        jobs, total = state.get_managed_jobs_with_filters(
            submitted_before=_T300)
        assert jobs == []
        assert total == 0

    def test_no_submission_time_present_without_filter(
            self, _seed_job_without_submission_time):
        jobs, total = state.get_managed_jobs_with_filters()
        assert total == 1
        assert jobs[0]['created_at'] is None
        assert jobs[0]['submitted_at'] is None

    def test_no_submission_time_excluded_from_any_window(
            self, _seed_job_without_submission_time):
        for window in ({
                'submitted_after': _T100
        }, {
                'submitted_before': _FAR_FUTURE
        }):
            jobs, total = state.get_managed_jobs_with_filters(**window)
            assert jobs == [], window
            assert total == 0, window


class TestSubmissionTimeSortAndQueue:
    """The queue sorts by and reports when each job was submitted
    (created_at), not when it began launching (submitted_at)."""

    _FIELDS = ['job_id', 'status', 'submitted_at']

    def _queue_submitted_ats(self):
        jobs = jobs_utils.get_managed_job_queue(fields=self._FIELDS)['jobs']
        return {
            (job['job_id'], job['task_id']): job['submitted_at'] for job in jobs
        }

    @pytest.mark.asyncio
    async def test_sort_by_submitted_at_uses_submission_time(
            self, _mock_managed_jobs_db_conn):
        engine = _mock_managed_jobs_db_conn
        # Submitted first but launched last: a sort on the launch time would
        # put it after `second`.
        first = await _seed_job(engine,
                                'first',
                                created_at=_T100,
                                launch_time=_T300 + _LAUNCH_DELAY)
        second = await _seed_job(engine,
                                 'second',
                                 created_at=_T200,
                                 launch_time=_T200 + _LAUNCH_DELAY)
        pending = await _seed_job(engine,
                                  'pending',
                                  created_at=_T300,
                                  launch_time=None)
        for sort_order, expected in (('asc', [first, second, pending]),
                                     ('desc', [pending, second, first])):
            jobs, _ = state.get_managed_jobs_with_filters(
                sort_by='submitted_at', sort_order=sort_order)
            assert [job['job_id'] for job in jobs] == expected, sort_order

    @pytest.mark.asyncio
    async def test_pending_job_reports_submission_time(
            self, _mock_managed_jobs_db_conn):
        job_id = await _seed_job(_mock_managed_jobs_db_conn,
                                 'pending',
                                 created_at=_T100,
                                 launch_time=None)
        assert self._queue_submitted_ats() == {(job_id, 0): _T100}
        # The column itself stays NULL until the job begins launching.
        assert state.get_submitted_task_ids(job_id) == set()

    @pytest.mark.asyncio
    async def test_launched_job_keeps_submission_time(
            self, _mock_managed_jobs_db_conn):
        job_id = await _seed_job(_mock_managed_jobs_db_conn,
                                 'launched',
                                 created_at=_T100,
                                 launch_time=_T100 + _LAUNCH_DELAY)
        assert self._queue_submitted_ats() == {(job_id, 0): _T100}

    @pytest.mark.asyncio
    async def test_falls_back_to_launch_time_without_created_at(
            self, _mock_managed_jobs_db_conn):
        job_id = await _seed_job(_mock_managed_jobs_db_conn,
                                 'old',
                                 created_at=None,
                                 launch_time=_T200)
        assert self._queue_submitted_ats() == {(job_id, 0): _T200}

    @pytest.mark.asyncio
    async def test_pipeline_later_task_reports_its_launch_time(
            self, _mock_managed_jobs_db_conn):
        # Task 1 of a pipeline waits on task 0, not on a controller, so it
        # keeps its own launch time rather than the job's submission time.
        job_id = await _seed_job(_mock_managed_jobs_db_conn,
                                 'pipeline',
                                 created_at=_T100,
                                 launch_time=_T100 + _LAUNCH_DELAY,
                                 num_tasks=2)
        assert self._queue_submitted_ats() == {
            (job_id, 0): _T100,
            (job_id, 1): None,
        }
        await _launch_task(job_id, 1, _T300 + _LAUNCH_DELAY)
        assert self._queue_submitted_ats() == {
            (job_id, 0): _T100,
            (job_id, 1): _T300 + _LAUNCH_DELAY,
        }

    @pytest.mark.asyncio
    async def test_job_group_tasks_report_submission_time(
            self, _mock_managed_jobs_db_conn):
        # A job group's tasks all start waiting at submission.
        job_id = await _seed_job(_mock_managed_jobs_db_conn,
                                 'group',
                                 created_at=_T100,
                                 launch_time=None,
                                 num_tasks=2,
                                 execution='parallel')
        assert self._queue_submitted_ats() == {
            (job_id, 0): _T100,
            (job_id, 1): _T100,
        }
        for task_id in (0, 1):
            await _launch_task(job_id, task_id, _T100 + _LAUNCH_DELAY)
        assert self._queue_submitted_ats() == {
            (job_id, 0): _T100,
            (job_id, 1): _T100,
        }


class TestMultiTaskStatusFilterCharacterization:
    """Pin the CURRENT (row/task-level) behavior of the `statuses` filter on a
    multi-task (pipeline) job.

    The `statuses` filter matches individual task rows, unlike `skip_finished`,
    which is job-level. So filtering a pipeline by a terminal status returns a
    partial view of a job that is still running. These assertions characterize
    today's behavior; if `statuses` is ever made job-aware, they are expected
    to change.
    """

    def test_terminal_status_returns_only_the_finished_task(
            self, _seed_multi_task_job):
        pipeline_id = _seed_multi_task_job['pipeline_job_id']
        # --status SUCCEEDED returns only the pipeline's finished task, even
        # though the job is still running (task 1 is RUNNING). The FAILED job
        # does not match.
        jobs, total = state.get_managed_jobs_with_filters(
            statuses=[state.ManagedJobStatus.SUCCEEDED.value])
        assert [(j['job_id'], j['task_id']) for j in jobs] == [(pipeline_id, 0)]
        assert jobs[0]['status'] == state.ManagedJobStatus.SUCCEEDED
        assert total == 1

    def test_running_status_returns_only_the_running_task(
            self, _seed_multi_task_job):
        pipeline_id = _seed_multi_task_job['pipeline_job_id']
        jobs, total = state.get_managed_jobs_with_filters(
            statuses=[state.ManagedJobStatus.RUNNING.value])
        assert [(j['job_id'], j['task_id']) for j in jobs] == [(pipeline_id, 1)]
        assert jobs[0]['status'] == state.ManagedJobStatus.RUNNING
        assert total == 1

    def test_failed_status_returns_only_the_other_job(self,
                                                      _seed_multi_task_job):
        failed_id = _seed_multi_task_job['failed_job_id']
        jobs, total = state.get_managed_jobs_with_filters(
            statuses=[state.ManagedJobStatus.FAILED.value])
        assert [(j['job_id'], j['task_id']) for j in jobs] == [(failed_id, 0)]
        assert jobs[0]['status'] == state.ManagedJobStatus.FAILED
        assert total == 1

    def test_both_statuses_return_both_tasks(self, _seed_multi_task_job):
        pipeline_id = _seed_multi_task_job['pipeline_job_id']
        jobs, total = state.get_managed_jobs_with_filters(statuses=[
            state.ManagedJobStatus.SUCCEEDED.value,
            state.ManagedJobStatus.RUNNING.value,
        ])
        assert sorted((j['job_id'], j['task_id']) for j in jobs) == [
            (pipeline_id, 0),
            (pipeline_id, 1),
        ]
        # total counts unique jobs that have a matching task: two matching
        # task rows, one job.
        assert total == 1

    def test_skip_finished_is_job_level(self, _seed_multi_task_job):
        pipeline_id = _seed_multi_task_job['pipeline_job_id']
        # Contrast: skip_finished is job-level. The still-active pipeline
        # keeps ALL its tasks, including the finished one, while the FAILED
        # job is dropped entirely.
        jobs, total = state.get_managed_jobs_with_filters(skip_finished=True)
        assert sorted((j['job_id'], j['task_id']) for j in jobs) == [
            (pipeline_id, 0),
            (pipeline_id, 1),
        ]
        assert {j['status'] for j in jobs} == {
            state.ManagedJobStatus.SUCCEEDED, state.ManagedJobStatus.RUNNING
        }
        assert total == 1


class TestStatusExprSeam:
    """The optional status_expr seam lets a caller surface a refined
    user-facing status (e.g. a plugin override) in the status counts and the
    status filter without changing the raw spot.status column."""

    def _seed(self, engine):
        import sqlalchemy
        rows = [
            # (job_id, status, status_override)
            (1, 'STARTING', 'PENDING'),  # queued -> surfaces as PENDING
            (2, 'STARTING', None),  # genuinely starting
            (3, 'RUNNING', 'PENDING'),  # stale override -> must stay RUNNING
            (4, 'PENDING', None),  # real pending
            (5, 'SUCCEEDED', None),
        ]
        with engine.begin() as conn:
            for jid, st, ov in rows:
                conn.execute(state.job_info_table.insert().values(
                    spot_job_id=jid, name=f'j{jid}'))
                conn.execute(state.spot_table.insert().values(
                    spot_job_id=jid,
                    task_id=0,
                    job_name=f'j{jid}',
                    status=st,
                    status_override=ov))

    @staticmethod
    def _override_expr():
        import sqlalchemy
        spot = state.spot_table
        starting = state.ManagedJobStatus.STARTING.value
        return sqlalchemy.case((sqlalchemy.and_(
            spot.c.status == starting,
            spot.c.status_override.isnot(None)), spot.c.status_override),
                               else_=spot.c.status)

    def test_status_override_column_exists(self, _mock_managed_jobs_db_conn):
        import sqlalchemy
        cols = [
            c['name'] for c in sqlalchemy.inspect(
                _mock_managed_jobs_db_conn).get_columns('spot')
        ]
        assert 'status_override' in cols

    def test_counts_collapse_with_status_expr(self, _mock_managed_jobs_db_conn):
        self._seed(_mock_managed_jobs_db_conn)
        raw = state.get_status_count_with_filters()
        assert raw.get('STARTING') == 2 and raw.get('PENDING') == 1
        collapsed = state.get_status_count_with_filters(
            status_expr=self._override_expr())
        # job1 STARTING -> PENDING; job3 stays RUNNING (stale override ignored)
        assert collapsed.get('PENDING') == 2
        assert collapsed.get('STARTING') == 1
        assert collapsed.get('RUNNING') == 1

    def test_status_filter_with_status_expr(self, _mock_managed_jobs_db_conn):
        self._seed(_mock_managed_jobs_db_conn)
        expr = self._override_expr()
        pending, _ = state.get_managed_jobs_with_filters(statuses=['PENDING'],
                                                         status_expr=expr,
                                                         page=1,
                                                         limit=50)
        assert sorted(j['job_id'] for j in pending) == [1, 4]
        starting, _ = state.get_managed_jobs_with_filters(statuses=['STARTING'],
                                                          status_expr=expr,
                                                          page=1,
                                                          limit=50)
        assert sorted(j['job_id'] for j in starting) == [2]

    def test_status_expr_none_is_noop(self, _mock_managed_jobs_db_conn):
        self._seed(_mock_managed_jobs_db_conn)
        # Without the seam, behaviour is unchanged: raw statuses are used.
        starting, _ = state.get_managed_jobs_with_filters(statuses=['STARTING'],
                                                          page=1,
                                                          limit=50)
        assert sorted(j['job_id'] for j in starting) == [1, 2]

    def test_sort_by_status_uses_status_expr(self, _mock_managed_jobs_db_conn):
        # sort_by='status' must order by the refined status (the paginated
        # subquery sorts by MAX(status_expr); the final query by status_expr).
        self._seed(_mock_managed_jobs_db_conn)
        expr = self._override_expr()
        # Refined status per seeded job (job1 is raw STARTING but refined
        # PENDING; job3 is RUNNING with a stale override -> stays RUNNING).
        refined = {
            1: 'PENDING',
            2: 'STARTING',
            3: 'RUNNING',
            4: 'PENDING',
            5: 'SUCCEEDED'
        }
        asc, _ = state.get_managed_jobs_with_filters(
            status_expr=expr,
            page=1,
            limit=50,
            sort_by='status',
            sort_order='asc',
            fields=['job_id', 'status', 'task_id'])
        seq = [refined[j['job_id']] for j in asc]
        assert seq == sorted(seq), seq  # ascending by REFINED status
        order = [j['job_id'] for j in asc]
        # The queued job (raw STARTING, refined PENDING) sorts before a
        # genuinely STARTING job and a RUNNING job -- which would NOT hold if
        # the sort fell back to the raw spot.status column.
        assert order.index(1) < order.index(2)  # PENDING before STARTING
        assert order.index(1) < order.index(3)  # PENDING before RUNNING
        desc, _ = state.get_managed_jobs_with_filters(
            status_expr=expr,
            page=1,
            limit=50,
            sort_by='status',
            sort_order='desc',
            fields=['job_id', 'status', 'task_id'])
        seq_d = [refined[j['job_id']] for j in desc]
        assert seq_d == sorted(seq_d, reverse=True), seq_d


class TestGetLatestPendingReasons:
    """Pending-reason coverage via get_latest_recovery_and_pending_reasons."""

    def test_empty_job_ids(self, _mock_managed_jobs_db_conn):
        assert state.get_latest_recovery_and_pending_reasons([], [])[1] == {}

    def test_latest_reason_wins_and_filters(self, _mock_managed_jobs_db_conn):
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        # Job 1: two PENDING events -> the latest reason wins.
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.PENDING,
                            'Job submitted to queue',
                            timestamp=early)
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.PENDING,
                            'Job is in backoff',
                            timestamp=late)
        # Job 2: a RUNNING event is ignored; only the PENDING reason returns.
        state.add_job_event(2,
                            0,
                            state.ManagedJobStatus.RUNNING,
                            'Job started',
                            timestamp=late)
        state.add_job_event(2,
                            0,
                            state.ManagedJobStatus.PENDING,
                            'Job submitted to queue',
                            timestamp=early)
        # Job 3 has a PENDING event but is not requested.
        state.add_job_event(3,
                            0,
                            state.ManagedJobStatus.PENDING,
                            'unrelated',
                            timestamp=late)
        result = state.get_latest_recovery_and_pending_reasons([], [1, 2])[1]
        assert result == {
            1: 'Job is in backoff',
            2: 'Job submitted to queue',
        }

    def test_empty_reason_skipped(self, _mock_managed_jobs_db_conn):
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        # The most recent PENDING event has an empty reason -> fall back to
        # the most recent non-empty one.
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.PENDING,
                            'Job submitted to queue',
                            timestamp=early)
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.PENDING,
                            '',
                            timestamp=late)
        assert state.get_latest_recovery_and_pending_reasons([], [1])[1] == {
            1: 'Job submitted to queue'
        }

    def test_no_pending_events_returns_empty(self, _mock_managed_jobs_db_conn):
        state.add_job_event(1, 0, state.ManagedJobStatus.RUNNING, 'running')
        assert state.get_latest_recovery_and_pending_reasons([], [1])[1] == {}


class TestGetLatestRecoveryAndPendingReasons:
    """Tests for the single-query get_latest_recovery_and_pending_reasons."""

    def test_both_empty(self, _mock_managed_jobs_db_conn):
        assert state.get_latest_recovery_and_pending_reasons([], []) == ({}, {})

    def test_returns_reasons_per_status(self, _mock_managed_jobs_db_conn):
        # Job 1 is recovering; job 2 is pending. Each reason must land in its
        # own bucket, matched to the status it was requested under.
        state.add_job_event(1, 0, state.ManagedJobStatus.RECOVERING,
                            'OOMKilled')
        state.add_job_event(2, 0, state.ManagedJobStatus.PENDING,
                            'Job submitted to queue')
        recovery, pending = state.get_latest_recovery_and_pending_reasons([1],
                                                                          [2])
        assert recovery == {1: 'OOMKilled'}
        assert pending == {2: 'Job submitted to queue'}

    def test_status_scoped_per_job(self, _mock_managed_jobs_db_conn):
        # Job 1 has both a RECOVERING and a (later) PENDING event -- e.g. it
        # went back to PENDING during launch backoff. When requested only under
        # PENDING, its RECOVERING reason must not leak into the recovery bucket,
        # and its PENDING reason must not appear in the recovery bucket either.
        early = datetime.datetime(2026, 1, 1, 0, 0, 0)
        late = datetime.datetime(2026, 1, 1, 0, 5, 0)
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.RECOVERING,
                            'stale recovering',
                            timestamp=early)
        state.add_job_event(1,
                            0,
                            state.ManagedJobStatus.PENDING,
                            'Job is in backoff',
                            timestamp=late)
        recovery, pending = state.get_latest_recovery_and_pending_reasons([],
                                                                          [1])
        assert recovery == {}
        assert pending == {1: 'Job is in backoff'}


@pytest.fixture
def _seed_infra_jobs(_mock_managed_jobs_db_conn):
    """Seed RUNNING jobs spread across clouds, regions and zones.

    `gke-lookalike` differs from `gke` only where the latter has an underscore,
    so a spec typed with that underscore can tell a literal match apart from a
    LIKE wildcard.
    """

    async def mock_callback(status: str):
        pass

    infras = {
        'slurm-gpu': ('Slurm', 'prod-gpu', None),
        'slurm-cpu': ('Slurm', 'prod-cpu', None),
        'gke': ('Kubernetes', 'gke_sky-dev_us-central1-c_alpha', None),
        'gke-lookalike':
            ('Kubernetes', 'gkeXsky-dev_us-central1-c_alpha', None),
        'nested-ctx': ('Kubernetes', 'team/ctx', None),
        'aws': ('AWS', 'us-east-1', 'us-east-1a'),
        'ssh-pool': ('SSH', 'ssh-my-pool', None),
    }

    async def create_job_states():
        ids = {}
        for key, (cloud, region, zone) in infras.items():
            job_id = state.set_job_info_without_job_id(name=f'job-{key}',
                                                       workspace='ws1',
                                                       entrypoint='ep',
                                                       pool=None,
                                                       pool_hash=None,
                                                       user_hash='user1')
            state.set_pending(job_id,
                              task_id=0,
                              task_name='task0',
                              resources_str='{}',
                              metadata='{}')
            state.scheduler_set_waiting([job_id], f'/tmp/dag-{key}.yaml',
                                        f'/tmp/user-{key}.yaml',
                                        f'/tmp/env-{key}', None, 100)
            await state.set_starting_async(job_id, 0, f'run-{key}', 100.0, '{}',
                                           {}, mock_callback)
            await state.set_started_async(job_id, 0, 100.0, mock_callback)
            state.set_job_infra(job_id, cloud=cloud, region=region, zone=zone)
            ids[key] = job_id

        # A job that never launched: no cloud, no region, no zone.
        job_id = state.set_job_info_without_job_id(name='job-unplaced',
                                                   workspace='ws1',
                                                   entrypoint='ep',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='user1')
        state.set_pending(job_id,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        ids['unplaced'] = job_id
        return ids

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(create_job_states())
    finally:
        loop.close()


class TestInfraFilter:
    """`infra_match`: the `--infra` spec, pushed down to SQL."""

    def _names(self, jobs):
        return sorted({job['job_name'] for job in jobs})

    def _match(self, spec):
        jobs, total = state.get_managed_jobs_with_filters(infra_match=spec)
        return self._names(jobs), total

    def test_bare_cloud(self, _seed_infra_jobs):
        names, total = self._match('slurm')
        assert names == ['job-slurm-cpu', 'job-slurm-gpu']
        assert total == 2

    def test_k8s_alias_matches_kubernetes(self, _seed_infra_jobs):
        by_alias, _ = self._match('k8s')
        by_name, _ = self._match('kubernetes')
        assert by_alias == by_name
        assert 'job-gke' in by_alias

    def test_cloud_and_region(self, _seed_infra_jobs):
        assert self._match('slurm/prod-gpu')[0] == ['job-slurm-gpu']

    def test_region_matches_by_prefix(self, _seed_infra_jobs):
        # Half-typed, as the dashboard filter box is typed into.
        assert self._match('slurm/prod')[0] == [
            'job-slurm-cpu', 'job-slurm-gpu'
        ]

    def test_region_is_a_prefix_not_a_substring(self, _seed_infra_jobs):
        # `gpu` names no region here: it only appears mid-string.
        assert self._match('slurm/gpu')[0] == []

    def test_zone_is_its_own_component(self, _seed_infra_jobs):
        assert self._match('aws/us-east-1/us-east-1a')[0] == ['job-aws']
        assert self._match('aws/us-east-1/us-west-2b')[0] == []

    def test_wildcard_widens_one_component(self, _seed_infra_jobs):
        assert self._match('slurm/*')[0] == ['job-slurm-cpu', 'job-slurm-gpu']
        assert self._match('*/prod-gpu')[0] == ['job-slurm-gpu']
        # A wildcard widens a component, not the whole spec.
        assert self._match('aws/*')[0] == ['job-aws']

    def test_kubernetes_context_keeps_its_slash(self, _seed_infra_jobs):
        assert self._match('k8s/team/ctx')[0] == ['job-nested-ctx']

    def test_ssh_pool_is_named_without_its_prefix(self, _seed_infra_jobs):
        # `from_str` re-attaches the `ssh-` the context is stored under.
        assert self._match('ssh/my-pool')[0] == ['job-ssh-pool']

    def test_underscore_is_literal_not_a_wildcard(self, _seed_infra_jobs):
        # Without LIKE escaping this would also match `gkeXsky-dev...`.
        assert self._match('k8s/gke_sky-dev')[0] == ['job-gke']

    def test_case_insensitive_on_both_sides(self, _seed_infra_jobs):
        assert self._match('SLURM/PROD-GPU')[0] == ['job-slurm-gpu']

    def test_unplaced_job_matches_no_infra(self, _seed_infra_jobs):
        # A job that never launched has no cloud, so it cannot be on one.
        for spec in ('slurm', 'kubernetes', '*/prod-gpu'):
            assert 'job-unplaced' not in self._match(spec)[0]

    def test_no_filter_returns_everything(self, _seed_infra_jobs):
        assert self._match(None)[1] == 8

    def test_total_counts_only_the_matches(self, _seed_infra_jobs):
        # The point of pushing the filter down: `total` is the filtered total,
        # so the page count the dashboard renders is the matching one.
        jobs, total = state.get_managed_jobs_with_filters(infra_match='slurm',
                                                          page=1,
                                                          limit=1)
        assert len(jobs) == 1
        assert total == 2

    def test_status_counts_inherit_the_filter(self, _seed_infra_jobs):
        # Shared query builder, so the status pills narrow with the table.
        assert state.get_status_count_with_filters(infra_match='slurm') == {
            'RUNNING': 2
        }

    def test_malformed_spec_is_rejected(self, _seed_infra_jobs):
        with pytest.raises(ValueError, match='Invalid infra format'):
            state.get_managed_jobs_with_filters(infra_match='aws//us-east-1')


class TestInfraOptions:
    """The values the dashboard's Infra filter offers, computed in SQL.

    They have to be `--infra` specs, because that is what the filter is
    matched as, and they have to describe the whole selected queue rather
    than one page of it -- that is the reason they are computed here at all.
    """

    def test_names_every_infra_in_the_queue(self, _seed_infra_jobs):
        assert state.get_infra_options_with_filters() == [
            'aws/us-east-1',
            'kubernetes/gkeXsky-dev_us-central1-c_alpha',
            'kubernetes/gke_sky-dev_us-central1-c_alpha',
            'kubernetes/team/ctx',
            'slurm/prod-cpu',
            'slurm/prod-gpu',
            'ssh/my-pool',
        ]

    def test_every_option_round_trips_as_a_filter(self, _seed_infra_jobs):
        # The point of the pairing: an option handed straight back as the
        # filter has to select a non-empty result.
        for option in state.get_infra_options_with_filters():
            jobs, total = state.get_managed_jobs_with_filters(
                infra_match=option)
            assert jobs, option
            assert total > 0, option

    def test_ssh_pool_is_named_without_its_prefix(self, _seed_infra_jobs):
        # `ssh-my-pool` is the stored context; `ssh/my-pool` is what a user
        # types, and what `InfraInfo.from_str` turns back into the context.
        options = state.get_infra_options_with_filters()
        assert 'ssh/my-pool' in options
        assert 'ssh/ssh-my-pool' not in options

    def test_a_zone_never_narrows_an_option(self, _seed_infra_jobs):
        # The AWS job has a zone, but the option stops at the region: the
        # region matches by prefix, so a zone would only select less.
        assert 'aws/us-east-1' in state.get_infra_options_with_filters()
        assert 'aws/us-east-1/us-east-1a' not in (
            state.get_infra_options_with_filters())

    def test_unplaced_job_contributes_nothing(self, _seed_infra_jobs):
        # `job-unplaced` never launched, so it has no infra to offer.
        assert all(option for option in state.get_infra_options_with_filters())
        assert len(state.get_infra_options_with_filters()) == 7

    def test_other_filters_narrow_the_options(self, _seed_infra_jobs):
        # An option always names a non-empty result, so a filter that
        # excludes an infra has to drop it from the list too.
        assert state.get_infra_options_with_filters(name_match='job-slurm') == [
            'slurm/prod-cpu', 'slurm/prod-gpu'
        ]

    def test_an_inaccessible_workspace_hides_its_infra(self, _seed_infra_jobs):
        assert state.get_infra_options_with_filters(
            accessible_workspaces=['other-ws']) == []


class TestInfraFilterCodegenCompatibility:
    """The generated queue code against a controller that predates `infra_match`.

    The kwarg cannot be passed to a controller whose `dump_managed_job_queue`
    has no such parameter -- it raises TypeError there and breaks the queue for
    every caller, not just the ones filtering. So the branch that passes it has
    to be keyed on the same version the guard is.
    """

    def _run_branch(self, built: str, version: int):
        """Execute the version branch of the generated code with a stub.

        `built` is the shell command the codegen returns, so the Python source
        is its last token. Returns the kwargs the generated code would hand
        the controller.
        """
        code = shlex.split(built)[-1]
        start = code.index('_infra_match = ')
        end = code.index('print(job_table')
        branch = textwrap.dedent(code[start:end])
        captured = {}

        class _Utils:

            @staticmethod
            def dump_managed_job_queue(**kwargs):
                captured.update(kwargs)
                return '{}'

        exec(  # pylint: disable=exec-used
            branch, {
                'utils': _Utils,
                'managed_job_version': version
            })
        return captured

    def test_old_controller_is_not_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table()
        one_older = jobs_utils.INFRA_FILTER_MANAGED_JOBS_VERSION - 1
        kwargs = self._run_branch(code, one_older)
        assert 'infra_match' not in kwargs, (
            f'a v{one_older} controller would get a kwarg it does not accept')

    def test_new_controller_is_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(infra_match='aws')
        kwargs = self._run_branch(code,
                                  jobs_utils.INFRA_FILTER_MANAGED_JOBS_VERSION)
        assert kwargs['infra_match'] == 'aws'

    def test_old_controller_refuses_an_infra_filter(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(infra_match='aws')
        one_older = jobs_utils.INFRA_FILTER_MANAGED_JOBS_VERSION - 1
        with pytest.raises(RuntimeError,
                           match=jobs_utils.INFRA_FILTER_UNSUPPORTED_MARKER):
            self._run_branch(code, one_older)


class TestIncludeTreeCodegenCompatibility:
    """The generated queue code against a controller that predates
    `include_tree`: same arrangement as the infra filter above. Dropped, the
    request would be answered with the roots alone -- which looks complete
    and is not -- so the old controller has to refuse instead."""

    def _run_branch(self, built: str, version: int):
        return TestInfraFilterCodegenCompatibility._run_branch(
            self, built, version)

    def test_old_controller_is_not_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(job_ids=[1])
        one_older = jobs_utils.INCLUDE_TREE_MANAGED_JOBS_VERSION - 1
        kwargs = self._run_branch(code, one_older)
        assert 'include_tree' not in kwargs
        # The rest of the request still goes through unchanged.
        assert kwargs['job_ids'] == [1]

    def test_new_controller_is_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(job_ids=[1],
                                                          include_tree=True)
        kwargs = self._run_branch(code,
                                  jobs_utils.INCLUDE_TREE_MANAGED_JOBS_VERSION)
        assert kwargs['include_tree'] is True
        assert kwargs['job_ids'] == [1]
        # Not asked for: passed as False, not omitted, on a new controller.
        code = jobs_utils.ManagedJobCodeGen.get_job_table(job_ids=[1])
        kwargs = self._run_branch(code,
                                  jobs_utils.INCLUDE_TREE_MANAGED_JOBS_VERSION)
        assert kwargs['include_tree'] is False

    def test_old_controller_refuses_a_tree_request(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(job_ids=[1],
                                                          include_tree=True)
        one_older = jobs_utils.INCLUDE_TREE_MANAGED_JOBS_VERSION - 1
        with pytest.raises(RuntimeError,
                           match=jobs_utils.INCLUDE_TREE_UNSUPPORTED_MARKER):
            self._run_branch(code, one_older)

    def test_current_version_accepts_the_kwarg(self):
        # The guard and the branch that passes the kwarg are keyed on the
        # same version, and this tree ships it.
        assert (jobs_utils.INCLUDE_TREE_MANAGED_JOBS_VERSION <=
                managed_job_constants.MANAGED_JOBS_VERSION)


class TestQueueCursorCodegenCompatibility:
    """The generated queue code against a controller that predates
    `after_job_id`. Dropped, the cursor would return the first page again,
    so the old controller has to refuse instead."""

    def _run_branch(self, built: str, version: int):
        return TestInfraFilterCodegenCompatibility._run_branch(
            self, built, version)

    def test_old_controller_is_not_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(page=1, limit=10)
        one_older = jobs_utils.QUEUE_CURSOR_MANAGED_JOBS_VERSION - 1
        kwargs = self._run_branch(code, one_older)
        assert 'after_job_id' not in kwargs
        assert kwargs['limit'] == 10

    def test_new_controller_is_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(page=1,
                                                          limit=10,
                                                          after_job_id=7)
        kwargs = self._run_branch(code,
                                  jobs_utils.QUEUE_CURSOR_MANAGED_JOBS_VERSION)
        assert kwargs['after_job_id'] == 7
        assert kwargs['limit'] == 10

    def test_old_controller_refuses_a_cursor(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(page=1,
                                                          limit=10,
                                                          after_job_id=7)
        one_older = jobs_utils.QUEUE_CURSOR_MANAGED_JOBS_VERSION - 1
        with pytest.raises(RuntimeError,
                           match=jobs_utils.QUEUE_CURSOR_UNSUPPORTED_MARKER):
            self._run_branch(code, one_older)

    def test_current_version_accepts_the_kwarg(self):
        assert (jobs_utils.QUEUE_CURSOR_MANAGED_JOBS_VERSION <=
                managed_job_constants.MANAGED_JOBS_VERSION)


class TestQueueCountsCodegenCompatibility:
    """The generated queue code against a controller that predates
    `include_counts`: it is not handed the kwarg and computes the counts,
    which is still a correct answer."""

    def _run_branch(self, built: str, version: int):
        return TestInfraFilterCodegenCompatibility._run_branch(
            self, built, version)

    def test_old_controller_is_not_handed_the_kwarg(self):
        code = jobs_utils.ManagedJobCodeGen.get_job_table(include_counts=False)
        one_older = jobs_utils.QUEUE_COUNTS_MANAGED_JOBS_VERSION - 1
        kwargs = self._run_branch(code, one_older)
        assert 'include_counts' not in kwargs

    def test_new_controller_is_handed_the_kwarg(self):
        version = jobs_utils.QUEUE_COUNTS_MANAGED_JOBS_VERSION
        code = jobs_utils.ManagedJobCodeGen.get_job_table(include_counts=False)
        assert self._run_branch(code, version)['include_counts'] is False
        code = jobs_utils.ManagedJobCodeGen.get_job_table()
        assert self._run_branch(code, version)['include_counts'] is True

    def test_current_version_accepts_the_kwarg(self):
        assert (jobs_utils.QUEUE_COUNTS_MANAGED_JOBS_VERSION <=
                managed_job_constants.MANAGED_JOBS_VERSION)


class TestTreeRootIds:
    """`tree_root_ids`: every row of the trees rooted at those ids. The ids
    come from `get_tree_root_ids`; `utils.get_managed_job_queue` resolves the
    API's `include_tree` request into them once."""

    @staticmethod
    def _tree():
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        state.set_pending(root,
                          task_id=1,
                          task_name='watcher',
                          resources_str='{}',
                          metadata='{}')
        eval1 = new_job('eval-1', parent_job_id=root, parent_task_id=1)
        eval1a = new_job('eval-1a', parent_job_id=eval1, root_job_id=root)
        return root, eval1, eval1a

    @staticmethod
    def _keys(rows):
        return sorted((j['job_id'], j['task_id']) for j in rows)

    def test_root_ids_normalize_and_dedupe(self, _mock_managed_jobs_db_conn):
        root, eval1, eval1a = self._tree()
        other = TestParentJobLinks._new_job('other')
        assert state.get_tree_root_ids([root]) == [root]
        assert state.get_tree_root_ids([eval1a]) == [root]
        # Three names for one tree are that one tree; an unknown id is
        # nothing; the answer is sorted.
        assert state.get_tree_root_ids([eval1a, other, root, eval1,
                                        12345]) == [root, other]
        assert state.get_tree_root_ids([]) == []
        assert state.get_tree_root_ids([12345]) == []

    def test_whole_tree_from_any_node(self, _mock_managed_jobs_db_conn):
        root, eval1, eval1a = self._tree()
        TestParentJobLinks._new_job('other')
        whole = [(root, 0), (root, 1), (eval1, 0), (eval1a, 0)]
        for named in ([root], [eval1], [eval1a], [root, eval1, eval1a]):
            rows, total = state.get_managed_jobs_with_filters(
                tree_root_ids=state.get_tree_root_ids(named))
            assert self._keys(rows) == whole, named
            # The total counts trees, so three ids from one tree are one.
            assert total == 1, named

    def test_job_ids_alone_is_unchanged(self, _mock_managed_jobs_db_conn):
        root, eval1, eval1a = self._tree()
        rows, total = state.get_managed_jobs_with_filters(job_ids=[eval1])
        assert self._keys(rows) == [(eval1, 0)]
        assert total == 1
        rows, total = state.get_managed_jobs_with_filters(job_ids=[root])
        assert self._keys(rows) == [(root, 0), (root, 1)]

    def test_a_member_id_passed_as_a_root_matches_only_itself(
            self, _mock_managed_jobs_db_conn):
        # The contract the callers uphold by resolving first.
        root, eval1, eval1a = self._tree()
        rows, total = state.get_managed_jobs_with_filters(tree_root_ids=[eval1])
        assert self._keys(rows) == [(eval1, 0)]
        assert total == 1

    def test_several_trees(self, _mock_managed_jobs_db_conn):
        root, eval1, eval1a = self._tree()
        other = TestParentJobLinks._new_job('other')
        other_child = TestParentJobLinks._new_job('other-child',
                                                  parent_job_id=other)
        roots = state.get_tree_root_ids([eval1a, other_child])
        rows, total = state.get_managed_jobs_with_filters(tree_root_ids=roots)
        assert total == 2
        assert self._keys(rows) == [(root, 0), (root, 1), (eval1, 0),
                                    (eval1a, 0), (other, 0), (other_child, 0)]
        # Newest tree first, the same order the list gives.
        assert [j['job_id'] for j in rows][:2] == [other, other_child]

    def test_visibility_still_applies(self, _mock_managed_jobs_db_conn):
        root, eval1, _ = self._tree()
        roots = state.get_tree_root_ids([eval1])
        rows, total = state.get_managed_jobs_with_filters(
            tree_root_ids=roots,
            accessible_workspaces=['ws'],
            user_hashes=['user1'])
        assert total == 1 and len(rows) == 4
        rows, total = state.get_managed_jobs_with_filters(
            tree_root_ids=roots, accessible_workspaces=['nope'])
        assert rows == [] and total == 0

    def test_counts_and_options_cover_the_tree(self,
                                               _mock_managed_jobs_db_conn):
        root, eval1, eval1a = self._tree()
        TestParentJobLinks._new_job('other')
        roots = state.get_tree_root_ids([eval1])
        counts = state.get_status_count_with_filters(tree_root_ids=roots)
        assert sum(counts.values()) == 4
        counts = state.get_status_count_with_filters(job_ids=[eval1])
        assert sum(counts.values()) == 1
        # Nothing here has been placed, so no infra either way; the point is
        # the call takes the parameter and does not blow up on it.
        assert state.get_infra_options_with_filters(tree_root_ids=roots) == []

    def test_legacy_job_without_job_info_is_its_own_root(
            self, _mock_managed_jobs_db_conn):
        # A job from before job_info existed: spot rows only. The queue lists
        # it (outer join), so a tree request for it must find it too.
        root, _, _ = self._tree()
        legacy = 500
        with _mock_managed_jobs_db_conn.begin() as conn:
            conn.execute(state.spot_table.insert().values(
                spot_job_id=legacy,
                task_id=0,
                task_name='legacy',
                job_name='legacy',
                status=state.ManagedJobStatus.SUCCEEDED.value,
                resources='{}'))
        assert state.get_tree_root_ids([legacy]) == [legacy]
        assert state.get_tree_root_ids([legacy, root]) == [root, legacy]
        rows, total = state.get_managed_jobs_with_filters(
            tree_root_ids=[legacy])
        assert self._keys(rows) == [(legacy, 0)]
        assert total == 1

    def test_unknown_or_empty_roots_select_nothing(self,
                                                   _mock_managed_jobs_db_conn):
        self._tree()
        rows, total = state.get_managed_jobs_with_filters(
            tree_root_ids=state.get_tree_root_ids([12345]))
        assert rows == [] and total == 0
        rows, total = state.get_managed_jobs_with_filters(tree_root_ids=[])
        assert rows == [] and total == 0


class TestPaginationByTreeRoot:
    """The queue pages and counts by top-level job: a job launched from inside
    another job rides along with its root instead of taking a page slot."""

    def test_members_stay_on_their_roots_page(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        state.set_pending(root,
                          task_id=1,
                          task_name='watcher',
                          resources_str='{}',
                          metadata='{}')
        plain = new_job('plain')
        eval1 = new_job('eval-1', parent_job_id=root, parent_task_id=1)
        eval1a = new_job('eval-1a', parent_job_id=eval1, root_job_id=root)
        newest = new_job('newest')

        # Three top-level jobs, however many members and tasks.
        page1, total = state.get_managed_jobs_with_filters(page=1, limit=2)
        assert total == 3
        # Newest root first; the members (higher ids than their root) do not
        # push the root off the page or claim slots of their own.
        assert [j['job_id'] for j in page1] == [newest, plain]

        page2, total = state.get_managed_jobs_with_filters(page=2, limit=2)
        assert total == 3
        # The root's two tasks and both members, on the root's page.
        assert sorted((j['job_id'], j['task_id']) for j in page2) == [
            (root, 0), (root, 1), (eval1, 0), (eval1a, 0)
        ]

        page3, _ = state.get_managed_jobs_with_filters(page=3, limit=2)
        assert page3 == []

    def test_unpaginated_listing_is_unchanged(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        eval1 = new_job('eval-1', parent_job_id=root)
        jobs, total = state.get_managed_jobs_with_filters()
        assert total == 1
        assert sorted(j['job_id'] for j in jobs) == [root, eval1]


class TestPaginationByCursor:
    """`after_job_id` pages by top-level job id: a page starts after the last
    root of the previous page, so jobs submitted or finishing in between do
    not shift the pages."""

    @staticmethod
    def _ids(after=None, **kwargs):
        rows, _ = state.get_managed_jobs_with_filters(page=1,
                                                      limit=2,
                                                      after_job_id=after,
                                                      **kwargs)
        return {j['job_id'] for j in rows}

    def test_pages_follow_the_cursor(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        plain = new_job('plain')
        member = new_job('member', parent_job_id=root)
        newest = new_job('newest')
        assert self._ids() == {newest, plain}
        # The member rides along with its root.
        assert self._ids(after=plain) == {root, member}
        assert self._ids(after=root) == set()

    def test_a_page_without_the_count(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        member = new_job('member', parent_job_id=root)
        newest = new_job('newest')
        rows, total = state.get_managed_jobs_with_filters(page=1,
                                                          limit=2,
                                                          count_total=False)
        assert total is None
        assert {j['job_id'] for j in rows} == {newest, root, member}

    def test_total_ignores_the_cursor(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        new_job('a')
        b = new_job('b')
        new_job('c')
        _, total = state.get_managed_jobs_with_filters(page=1,
                                                       limit=2,
                                                       after_job_id=b)
        assert total == 3

    def test_a_job_submitted_between_pages(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        a = new_job('a')
        b = new_job('b')
        c = new_job('c')
        assert self._ids() == {c, b}
        new_job('d')
        assert self._ids(after=b) == {a}
        # An offset shows b again.
        rows, _ = state.get_managed_jobs_with_filters(page=2, limit=2)
        assert {j['job_id'] for j in rows} == {b, a}

    def test_a_job_finishing_between_pages(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        a = new_job('a')
        b = new_job('b')
        c = new_job('c')
        d = new_job('d')
        pending = [state.ManagedJobStatus.PENDING.value]
        assert self._ids(statuses=pending) == {d, c}
        with _mock_managed_jobs_db_conn.begin() as conn:
            conn.execute(state.spot_table.update().where(
                state.spot_table.c.spot_job_id == c).values(
                    status=state.ManagedJobStatus.SUCCEEDED.value))
        assert self._ids(after=c, statuses=pending) == {b, a}
        # An offset skips b.
        rows, _ = state.get_managed_jobs_with_filters(page=2,
                                                      limit=2,
                                                      statuses=pending)
        assert {j['job_id'] for j in rows} == {a}

    def test_pages_keep_the_time_window(self, _mock_managed_jobs_db_conn):
        # A member submitted inside the window under a root submitted before
        # it: paged and unpaged listings return the same rows.
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        member = new_job('member', parent_job_id=root)
        _set_created_at(_mock_managed_jobs_db_conn, root, 100.0)
        _set_created_at(_mock_managed_jobs_db_conn, member, 300.0)
        unpaged, _ = state.get_managed_jobs_with_filters(submitted_after=200.0)
        assert {j['job_id'] for j in unpaged} == {member}
        assert self._ids(submitted_after=200.0) == {member}

    def test_ascending_order(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        a = new_job('a')
        b = new_job('b')
        c = new_job('c')
        assert self._ids(after=a, sort_by='job_id', sort_order='asc') == {b, c}
        # Without sort_by the order stays descending.
        assert self._ids(after=b, sort_order='asc') == {a}


class TestCheckQueueCursor:

    @pytest.mark.parametrize('kwargs,message', [
        ({
            'limit': None
        }, 'requires limit'),
        ({
            'page': 2
        }, 'cannot be combined with page'),
        ({
            'sort_by': 'name'
        }, 'requires sorting by job id'),
    ])
    def test_refusals(self, kwargs, message):
        args = {'page': None, 'limit': 10, 'sort_by': None, **kwargs}
        with pytest.raises(ValueError, match=message):
            jobs_utils.check_queue_cursor(5, **args)

    @pytest.mark.parametrize('sort_by', [None, 'job_id', 'id'])
    def test_accepted(self, sort_by):
        jobs_utils.check_queue_cursor(5, page=1, limit=10, sort_by=sort_by)
        jobs_utils.check_queue_cursor(None, page=3, limit=None, sort_by='name')


class TestTreeRowOrder:
    """Every surface reads a tree the same way: the root's declared tasks, then
    the launched jobs by dynamic task index."""

    def test_rows_come_out_in_display_order(self, _mock_managed_jobs_db_conn):
        new_job = TestParentJobLinks._new_job
        root = new_job('group')
        state.set_pending(root,
                          task_id=1,
                          task_name='watcher',
                          resources_str='{}',
                          metadata='{}')
        # Attach out of index order so the ids do not happen to sort right.
        eval3 = state.set_job_info_without_job_id(name='eval-3',
                                                  workspace='ws',
                                                  entrypoint='ep',
                                                  pool=None,
                                                  pool_hash=None,
                                                  user_hash='u',
                                                  root_job_id=root,
                                                  parent_job_id=root,
                                                  parent_task_id=1,
                                                  dynamic_task_index=3)
        state.set_pending(eval3, 0, 'eval-3', '{}', '{}')
        eval2 = state.set_job_info_without_job_id(name='eval-2',
                                                  workspace='ws',
                                                  entrypoint='ep',
                                                  pool=None,
                                                  pool_hash=None,
                                                  user_hash='u',
                                                  root_job_id=root,
                                                  parent_job_id=root,
                                                  parent_task_id=1,
                                                  dynamic_task_index=2)
        state.set_pending(eval2, 0, 'eval-2', '{}', '{}')
        newer = new_job('newer')

        def order(**kwargs):
            rows, _ = state.get_managed_jobs_with_filters(**kwargs)
            return [(r['job_id'], r['task_id']) for r in rows]

        # Newest tree first; within the tree declared tasks 0, 1 then the
        # members by index (2 before 3 although 3 attached first).
        expected = [(newer, 0), (root, 0), (root, 1), (eval2, 0), (eval3, 0)]
        assert order() == expected
        assert order(page=1, limit=10) == expected
        # An explicit sort keeps the within-tree order as the tie-breaker.
        assert order(sort_by='job_id', sort_order='desc', page=1,
                     limit=10) == expected


class TestSortByResources:
    """The queue sorts resources by accelerators requested, not by text."""

    @staticmethod
    def _add(name, *resources):
        job_id = TestParentJobLinks._new_job(name, with_task=False)
        for task_id, resources_str in enumerate(resources):
            state.set_pending(job_id, task_id, f'{name}-{task_id}',
                              resources_str, '{}')
        return job_id

    @staticmethod
    def _order(sort_order, **kwargs):
        rows, _ = state.get_managed_jobs_with_filters(sort_by='resources',
                                                      sort_order=sort_order,
                                                      **kwargs)
        # One entry per job, in display order.
        return list(dict.fromkeys(row['job_id'] for row in rows))

    @pytest.mark.parametrize('resources_str,expected', [
        ('64x[B200:8]', (2, 512, 'B200:8')),
        ('1x[T4:0.5]', (2, 0.5, 'T4:0.5')),
        ('2x[H100-80GB:8][Spot]', (2, 16, 'H100-80GB:8')),
        ('2x[A100:8, H100:4][Spot|On-demand]', (2, 16, 'A100:8')),
        ('1x[A100:1, CPU:96]', (2, 1, 'A100:1')),
        ('1x[tpu-v4-512:1]', (2, 512, 'tpu-v4-512:1')),
        ('2x[tpu-v6e-slice:4]', (2, 8, 'tpu-v6e-slice:4')),
        ('2x[CPU:4+]', (1, 8, 'CPU:4+')),
        ('2x[CPU:.5+]', (1, 1, 'CPU:.5+')),
        ('1x[CPU:5.]', (1, 5, 'CPU:5.')),
        ('-', (0, 0, '')),
        (None, (0, 0, '')),
    ])
    def test_requested_size(self, resources_str, expected):
        assert state._requested_size(resources_str) == expected

    def test_orders_by_size_with_cpu_jobs_last(self,
                                               _mock_managed_jobs_db_conn):
        unknown = self._add('unknown', '-')
        cpu_large = self._add('cpu-large', '32x[CPU:96+]')
        small = self._add('small', '8x[B200:8]')
        large = self._add('large', '64x[B200:8]')
        single = self._add('single', '1x[H100:1]')
        cpu_small = self._add('cpu-small', '1x[CPU:2+]')

        for kwargs in ({}, {'page': 1, 'limit': 10}):
            assert self._order('desc', **kwargs) == [
                large, small, single, cpu_large, cpu_small, unknown
            ]
            assert self._order('asc', **kwargs) == [
                single, small, large, cpu_small, cpu_large, unknown
            ]

    def test_equal_sizes_group_by_accelerator(self, _mock_managed_jobs_db_conn):
        h100 = self._add('h100', '2x[H100:8]')
        a100 = self._add('a100', '4x[A100:4]')
        h100_again = self._add('h100-again', '2x[H100:8]')

        # The newest comes first among identical requests.
        assert self._order('desc') == [a100, h100_again, h100]

    def test_a_job_sorts_by_its_largest_task(self, _mock_managed_jobs_db_conn):
        pipeline = self._add('pipeline', '1x[CPU:4]', '16x[H100:8]')
        medium = self._add('medium', '8x[H100:8]')

        for kwargs in ({}, {'page': 1, 'limit': 10}):
            assert self._order('desc', **kwargs) == [pipeline, medium]
            assert self._order('asc', **kwargs) == [medium, pipeline]
        # Its tasks stay together, in declared order.
        rows, _ = state.get_managed_jobs_with_filters(sort_by='resources',
                                                      sort_order='desc')
        assert [(row['job_id'], row['task_id']) for row in rows
               ] == [(pipeline, 0), (pipeline, 1), (medium, 0)]

    def test_pages_cover_every_job_once(self, _mock_managed_jobs_db_conn):
        # All the same size, so the size alone cannot order them.
        jobs = [self._add(f'cpu-{i}', '1x[CPU:4]') for i in range(5)]

        paged = []
        for page in (1, 2, 3):
            paged += self._order('desc', page=page, limit=2)
        assert paged == jobs[::-1]

    def test_smaller_tasks_do_not_break_ties(self, _mock_managed_jobs_db_conn):
        mixed = self._add('mixed', '1x[A100:8]', '1x[T4:1]')
        h100 = self._add('h100', '1x[H100:8]')
        a100 = self._add('a100', '1x[A100:8]')

        for kwargs in ({}, {'page': 1, 'limit': 10}):
            assert self._order('desc', **kwargs) == [a100, mixed, h100]


class TestDynamicTaskIndex:
    """Dynamic tasks number on from the root's declared tasks, in attach order,
    from an atomic counter on the root's row."""

    def test_indices_continue_the_root_s_tasks(self,
                                               _mock_managed_jobs_db_conn):
        root = TestParentJobLinks._new_job('group')
        state.set_pending(root,
                          task_id=1,
                          task_name='watcher',
                          resources_str='{}',
                          metadata='{}')
        # Two declared tasks (0, 1): the dynamic tasks are 2, 3, 4.
        assert state.next_dynamic_task_index(root) == 2
        assert state.next_dynamic_task_index(root) == 3
        assert state.next_dynamic_task_index(root) == 4

    def test_index_is_stored_on_the_member(self, _mock_managed_jobs_db_conn):
        root = TestParentJobLinks._new_job('group')
        index = state.next_dynamic_task_index(root)
        member = state.set_job_info_without_job_id(name='eval',
                                                   workspace='ws',
                                                   entrypoint='ep',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='user1',
                                                   root_job_id=root,
                                                   parent_job_id=root,
                                                   parent_task_id=0,
                                                   dynamic_task_index=index)
        state.set_pending(member,
                          task_id=0,
                          task_name='eval',
                          resources_str='{}',
                          metadata='{}')
        jobs, _ = state.get_managed_jobs_with_filters(
            fields=['job_id', 'root_job_id', 'dynamic_task_index'],
            job_ids=[member])
        assert jobs[0]['dynamic_task_index'] == 1  # one declared task: 0
        assert jobs[0]['root_job_id'] == root

    def test_unknown_root_raises(self, _mock_managed_jobs_db_conn):
        with pytest.raises(ValueError):
            state.next_dynamic_task_index(999999)


class TestParentJobLinks:
    """root/parent/parent_task persistence and the cancel tree fetch."""

    @staticmethod
    def _new_job(name: str,
                 parent_job_id=None,
                 parent_task_id=None,
                 root_job_id=None,
                 with_task: bool = True) -> int:
        # The launch path passes the root explicitly (it travels in the
        # parent task's env); for a direct member it is the parent itself.
        if parent_job_id is not None and root_job_id is None:
            root_job_id = parent_job_id
        job_id = state.set_job_info_without_job_id(
            name=name,
            workspace='ws',
            entrypoint='ep',
            pool=None,
            pool_hash=None,
            user_hash='user1',
            root_job_id=root_job_id,
            parent_job_id=parent_job_id,
            parent_task_id=parent_task_id)
        if with_task:
            state.set_pending(job_id,
                              task_id=0,
                              task_name=name,
                              resources_str='{}',
                              metadata='{}')
        return job_id

    @staticmethod
    def _links(job_ids):
        jobs, _ = state.get_managed_jobs_with_filters(
            fields=['job_id', 'root_job_id', 'parent_job_id', 'parent_task_id'],
            job_ids=job_ids)
        return {
            j['job_id']:
            (j['root_job_id'], j['parent_job_id'], j['parent_task_id'])
            for j in jobs
        }

    def test_top_level_job_has_no_links(self, _mock_managed_jobs_db_conn):
        job_id = self._new_job('root')
        assert self._links([job_id]) == {job_id: (None, None, None)}
        assert not state.get_jobs_launched_from([job_id])
        assert not state.get_jobs_launched_from([])

    def test_direct_member_links_round_trip(self, _mock_managed_jobs_db_conn):
        root = self._new_job('root')
        child = self._new_job('child', parent_job_id=root, parent_task_id=1)
        assert self._links([child]) == {child: (root, root, 1)}
        assert state.get_jobs_launched_from([root]) == [(child, root)]

    def test_codegen_set_job_info_persists_links(self,
                                                 _mock_managed_jobs_db_conn):
        root = self._new_job('root')
        # The remote-controller (codegen) path supplies the job id itself.
        state.set_job_info(job_id=900,
                           name='child',
                           workspace='ws',
                           entrypoint='ep',
                           pool=None,
                           pool_hash=None,
                           user_hash='user1',
                           root_job_id=root,
                           parent_job_id=root,
                           parent_task_id=0)
        state.set_pending(900,
                          task_id=0,
                          task_name='child',
                          resources_str='{}',
                          metadata='{}')
        assert self._links([900]) == {900: (root, root, 0)}
        assert state.get_jobs_launched_from([root]) == [(900, root)]

    @staticmethod
    def _set_task_status(job_id: int, status: state.ManagedJobStatus) -> None:
        engine = state._db_manager.get_engine()
        with orm.Session(engine) as session:
            session.execute(
                sqlalchemy.update(state.spot_table).where(
                    state.spot_table.c.spot_job_id == job_id).values(
                        status=status.value))
            session.commit()

    def test_insert_checks_the_parent_in_its_own_transaction(
            self, _mock_managed_jobs_db_conn):
        # The launch path checks the parent up front, but the row lands much
        # later; the insert re-checks so a cancel in between cannot orphan
        # the child under a CANCELLING root. Anything not finished accepts.
        root = self._new_job('group')
        for status in (state.ManagedJobStatus.PENDING,
                       state.ManagedJobStatus.STARTING,
                       state.ManagedJobStatus.RUNNING,
                       state.ManagedJobStatus.RECOVERING):
            self._set_task_status(root, status)
            self._new_job(f'eval-{status.value}', parent_job_id=root)
        for status in (state.ManagedJobStatus.CANCELLING,
                       state.ManagedJobStatus.CANCELLED,
                       state.ManagedJobStatus.SUCCEEDED,
                       state.ManagedJobStatus.FAILED):
            self._set_task_status(root, status)
            with pytest.raises(ValueError, match=status.value):
                self._new_job(f'late-{status.value}', parent_job_id=root)
        # Nothing was written for the refused ones.
        assert [j for j, _ in state.get_jobs_launched_from([root])
               ] == [root + 1, root + 2, root + 3, root + 4]

    def test_insert_refuses_a_missing_parent(self, _mock_managed_jobs_db_conn):
        with pytest.raises(ValueError, match='no such managed job'):
            self._new_job('orphan', parent_job_id=12345)

    def test_insert_checks_the_root_too(self, _mock_managed_jobs_db_conn):
        # A grandchild attaches under a RUNNING eval while the group (root)
        # is being cancelled: the root owns the lifecycle, so the insert is
        # refused on the root's status even though the direct parent is fine.
        root = self._new_job('group')
        self._set_task_status(root, state.ManagedJobStatus.RUNNING)
        eval1 = self._new_job('eval-1', parent_job_id=root)
        self._set_task_status(eval1, state.ManagedJobStatus.RUNNING)
        self._set_task_status(root, state.ManagedJobStatus.CANCELLING)
        with pytest.raises(ValueError, match=f'job {root}: it is CANCELLING'):
            self._new_job('eval-1a', parent_job_id=eval1, root_job_id=root)
        # And the other way round: root fine, direct parent cancelling.
        self._set_task_status(root, state.ManagedJobStatus.RUNNING)
        self._set_task_status(eval1, state.ManagedJobStatus.CANCELLING)
        with pytest.raises(ValueError, match=f'job {eval1}: it is CANCELLING'):
            self._new_job('eval-1b', parent_job_id=eval1, root_job_id=root)

    def test_root_is_read_from_the_parent_row_not_the_caller(
            self, _mock_managed_jobs_db_conn):
        # The guard finds the root through the parent's own row, so a caller
        # that names no root (or the wrong one) cannot weaken it.
        root = self._new_job('group')
        self._set_task_status(root, state.ManagedJobStatus.RUNNING)
        eval1 = self._new_job('eval-1', parent_job_id=root)
        self._set_task_status(eval1, state.ManagedJobStatus.RUNNING)
        self._set_task_status(root, state.ManagedJobStatus.CANCELLING)
        for claimed_root in (None, eval1):
            with pytest.raises(ValueError,
                               match=f'job {root}: it is CANCELLING'):
                state.set_job_info_without_job_id(name='eval-1a',
                                                  workspace='ws',
                                                  entrypoint='ep',
                                                  pool=None,
                                                  pool_hash=None,
                                                  user_hash='u',
                                                  parent_job_id=eval1,
                                                  root_job_id=claimed_root)

    def test_concurrent_attaches_never_land_after_the_cancel(
            self, _mock_managed_jobs_db_conn):
        # Five attaches race a CANCELLING write on the root, four rounds with
        # jittered starts. Whatever the interleaving, the database ends up
        # consistent: every attach either landed (and the tree walk finds
        # it) or was refused on CANCELLING; nothing half-way. The ordering
        # guarantee itself is pinned by the deterministic test below, since
        # wall-clock timestamps taken after a commit can be reordered by
        # thread scheduling.
        for _ in range(4):
            root = self._new_job('group')
            self._set_task_status(root, state.ManagedJobStatus.RUNNING)
            lock = threading.Lock()
            outcomes: List[str] = []

            def attach(i, root=root):
                time.sleep(random.uniform(0, 0.02))
                try:
                    self._new_job(f'eval-{i}', parent_job_id=root)
                    with lock:
                        outcomes.append('inserted')
                except ValueError as e:
                    assert 'CANCELLING' in str(e), str(e)
                    with lock:
                        outcomes.append('refused')

            def cancel(root=root):
                time.sleep(random.uniform(0, 0.02))
                self._set_task_status(root, state.ManagedJobStatus.CANCELLING)

            threads = [
                threading.Thread(target=attach, args=(i,)) for i in range(5)
            ] + [threading.Thread(target=cancel)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            assert len(outcomes) == 5
            assert len(state.get_jobs_launched_from(
                [root])) == outcomes.count('inserted')

    def test_cancel_waits_for_an_attach_holding_the_lock(
            self, _mock_managed_jobs_db_conn):
        # The ordering guarantee, deterministically: an attach that has taken
        # the guard's lock and is still inside its transaction holds off the
        # CANCELLING write. The write lands only after the attach commits,
        # so the child exists (it was found by the sweep that follows the
        # write) and the next attach is refused.
        root = self._new_job('group')
        self._set_task_status(root, state.ManagedJobStatus.RUNNING)
        original = state._check_parent_accepts_attachment  # pylint: disable=protected-access
        hold_seconds = 0.6

        def slow_guard(session, parent_job_id):
            original(session, parent_job_id)
            time.sleep(hold_seconds)  # still inside the insert's transaction

        insert_done = {}
        cancel_done = {}

        def attach():
            with mock.patch.object(state, '_check_parent_accepts_attachment',
                                   slow_guard):
                self._new_job('eval-slow', parent_job_id=root)
            insert_done['at'] = time.monotonic()

        def cancel():
            time.sleep(0.1)  # let the attach take the lock first
            started = time.monotonic()
            self._set_task_status(root, state.ManagedJobStatus.CANCELLING)
            cancel_done['at'] = time.monotonic()
            cancel_done['waited'] = cancel_done['at'] - started

        threads = [
            threading.Thread(target=attach),
            threading.Thread(target=cancel)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        # The write waited for the lock (most of the hold) and finished after
        # the insert committed; the child is in the tree; a late attach is
        # refused.
        assert cancel_done['waited'] > hold_seconds / 2, cancel_done
        assert cancel_done['at'] > insert_done['at']
        assert len(state.get_jobs_launched_from([root])) == 1
        with pytest.raises(ValueError, match='CANCELLING'):
            self._new_job('eval-late', parent_job_id=root)

    def test_codegen_insert_path_has_the_same_guard(self,
                                                    _mock_managed_jobs_db_conn):
        # set_job_info is the helper the controller-side codegen emits; it
        # must refuse a cancelling parent exactly like the other path.
        root = self._new_job('group')
        self._set_task_status(root, state.ManagedJobStatus.CANCELLING)
        with pytest.raises(ValueError, match='CANCELLING'):
            state.set_job_info(9999,
                               name='late',
                               workspace='ws',
                               entrypoint='ep',
                               pool=None,
                               pool_hash=None,
                               user_hash='u',
                               parent_job_id=root,
                               root_job_id=root)
        assert state.get_jobs_launched_from([root]) == []

    def test_tree_fetch_from_any_node(self, _mock_managed_jobs_db_conn):
        root = self._new_job('root')
        c1 = self._new_job('c1', parent_job_id=root, parent_task_id=1)
        c2 = self._new_job('c2', parent_job_id=root, parent_task_id=1)
        g1 = self._new_job('g1', parent_job_id=c1, root_job_id=root)
        gg1 = self._new_job('gg1', parent_job_id=g1, root_job_id=root)
        unrelated = self._new_job('other')
        unrelated_child = self._new_job('other-child', parent_job_id=unrelated)

        tree = [(c1, root), (c2, root), (g1, c1), (gg1, g1)]
        # From the root, from a middle node, from a leaf: the same tree comes
        # back (the caller picks its subtree from the parent edges), and the
        # roots themselves are never in it.
        assert state.get_jobs_launched_from([root]) == tree
        assert state.get_jobs_launched_from([c1]) == tree
        assert state.get_jobs_launched_from([gg1]) == tree
        # Several trees at once; an unknown id contributes nothing.
        assert state.get_jobs_launched_from(
            [root, unrelated, 12345]) == (tree + [(unrelated_child, unrelated)])

    def test_job_info_row(self, _mock_managed_jobs_db_conn):
        root = self._new_job('root')
        child = self._new_job('child', parent_job_id=root, parent_task_id=1)
        row = state.get_job_info_row(child)
        assert row == state.JobInfoRow(job_id=child,
                                       name='child',
                                       workspace='ws',
                                       user_hash='user1',
                                       root_job_id=root,
                                       parent_job_id=root,
                                       parent_task_id=1)
        assert row.tree_root_job_id == root
        root_row = state.get_job_info_row(root)
        assert root_row is not None
        assert root_row.root_job_id is None
        assert root_row.tree_root_job_id == root
        assert state.get_job_info_row(12345) is None

    def test_job_info_row_resolves_missing_workspace(
            self, _mock_managed_jobs_db_conn):
        # A row from before workspaces existed counts as the default one.
        with _mock_managed_jobs_db_conn.begin() as conn:
            conn.execute(state.job_info_table.insert().values(spot_job_id=500,
                                                              name='legacy',
                                                              workspace=None))
        row = state.get_job_info_row(500)
        assert row is not None
        assert row.workspace == constants.SKYPILOT_DEFAULT_WORKSPACE

    def test_queue_returns_link_fields(self, _mock_managed_jobs_db_conn):
        root = self._new_job('root')
        child = self._new_job('child', parent_job_id=root, parent_task_id=1)
        by_id = self._links([root, child])
        assert by_id[root] == (None, None, None)
        assert by_id[child] == (root, root, 1)


class _CountingRowMapping(dict):
    """Stands in for a SQLAlchemy RowMapping, counting direct ``.get()`` calls.

    A real ``RowMapping`` does not return a default cheaply for a key that is
    not in the result set: it routes through ``_key_fallback`` and
    *constructs* a ``NoSuchColumnError`` first. ``_get_jobs_dict`` names every
    column unconditionally, so if it read them off the RowMapping, a query
    narrowed by ``fields`` would pay one exception object per unselected
    column per row.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.direct_gets = 0

    def get(self, key, default=None):
        self.direct_gets += 1
        return super().get(key, default)


def test_get_jobs_dict_reads_selected_columns_without_probing_row_mapping():
    """Only the ambiguous Column keys may be read off the RowMapping.

    Guards the cost, not just the result: reverting to ``r.get('...')`` per
    column still returns the right dict, but reintroduces one exception
    construction per unselected column per row.
    """
    # The shape a `fields`-narrowed query produces: a few selected columns,
    # every other column absent from the result set.
    row = _CountingRowMapping({
        'job_id': 7,
        'task_id': 0,
        'job_name': 'my-job',
        'status': state.ManagedJobStatus.RUNNING,
    })

    result = state._get_jobs_dict(row)  # pylint: disable=protected-access

    assert result['_job_id'] == 7
    assert result['task_id'] == 0
    assert result['status'] == state.ManagedJobStatus.RUNNING
    # Columns the query did not select come back as None, not as an error.
    assert result['dag_yaml_content'] is None
    assert result['pool'] is None
    # Ambiguous spot/job_info spot_job_id is keyed by Column object and must
    # stay on the RowMapping; nothing else may touch it. One pair → ≤2 gets.
    assert row.direct_gets <= 2


def test_set_job_infra_persists_cluster_name_on_cloud(
        _mock_managed_jobs_db_conn):
    """set_job_infra stores cluster_name_on_cloud for finished-job Telemetry."""

    async def mock_callback(status: str):
        pass

    async def _run():
        job_id = state.set_job_info_without_job_id(name='telemetry-job',
                                                   workspace='ws1',
                                                   entrypoint='ep',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='user1')
        state.set_pending(job_id,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        state.scheduler_set_waiting([job_id], '/tmp/dag.yaml', '/tmp/user.yaml',
                                    '/tmp/env', None, 100)
        await state.set_starting_async(job_id, 0, 'run-1', 100.0, '{}', {},
                                       mock_callback)
        await state.set_started_async(job_id, 0, 100.0, mock_callback)
        state.set_job_infra(job_id,
                            cloud='Kubernetes',
                            region='my-ctx',
                            zone=None,
                            cluster_name_on_cloud='task0-42-ab12',
                            task_id=0,
                            accelerators={'A100': 1},
                            accelerators_set=True)
        jobs, _ = state.get_managed_jobs_with_filters(
            job_ids=[job_id],
            fields=[
                'job_id', 'task_id', 'cluster_name_on_cloud', 'cloud',
                'accelerators'
            ])
        assert len(jobs) == 1
        assert jobs[0]['cluster_name_on_cloud'] == 'task0-42-ab12'
        assert jobs[0]['cloud'] == 'Kubernetes'
        assert jobs[0]['accelerators'] == {'A100': 1}

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_run())
    finally:
        loop.close()


def test_set_job_infra_persists_cluster_name_per_task(
        _mock_managed_jobs_db_conn):
    """Multi-task jobs keep a distinct cluster_name_on_cloud per task."""

    async def mock_callback(status: str):
        pass

    async def _run():
        job_id = state.set_job_info_without_job_id(name='pipeline-job',
                                                   workspace='ws1',
                                                   entrypoint='ep',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='user1')
        for task_id, task_name in ((0, 'train'), (1, 'eval')):
            state.set_pending(job_id,
                              task_id=task_id,
                              task_name=task_name,
                              resources_str='{}',
                              metadata='{}')
        state.scheduler_set_waiting([job_id], '/tmp/dag.yaml', '/tmp/user.yaml',
                                    '/tmp/env', None, 100)
        for task_id in (0, 1):
            await state.set_starting_async(job_id, task_id, f'run-{task_id}',
                                           100.0, '{}', {}, mock_callback)
            await state.set_started_async(job_id, task_id, 100.0, mock_callback)
        state.set_job_infra(job_id,
                            cloud='Kubernetes',
                            region='my-ctx',
                            zone=None,
                            cluster_name_on_cloud='train-42-aaaa',
                            task_id=0)
        state.set_job_infra(job_id,
                            cloud='Kubernetes',
                            region='my-ctx',
                            zone=None,
                            cluster_name_on_cloud='eval-42-bbbb',
                            task_id=1)
        jobs, _ = state.get_managed_jobs_with_filters(
            job_ids=[job_id],
            fields=['job_id', 'task_id', 'cluster_name_on_cloud'])
        by_task = {j['task_id']: j['cluster_name_on_cloud'] for j in jobs}
        assert by_task[0] == 'train-42-aaaa'
        assert by_task[1] == 'eval-42-bbbb'

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_run())
    finally:
        loop.close()
