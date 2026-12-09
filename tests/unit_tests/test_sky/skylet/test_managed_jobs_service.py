"""Unit tests for ManagedJobsServiceImpl."""

import asyncio
import contextlib
import time
from unittest import mock

import filelock
import grpc
import pytest
import sqlalchemy
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine

from sky.jobs import state
from sky.schemas.generated import jobsv1_pb2
from sky.schemas.generated import managed_jobsv1_pb2
from sky.skylet import constants
from sky.skylet import services


@pytest.fixture
def _mock_managed_jobs_db_conn(tmp_path, monkeypatch):
    """Create a temporary SQLite DB for managed jobs state and monkeypatch engines.

    Follows the pattern from test_jobs_state_async_vs_sync.py and test_jobs_and_serve.py.
    """
    db_path = tmp_path / 'managed_jobs_testing.db'
    engine = create_engine(f'sqlite:///{db_path}')
    async_engine = create_async_engine(f'sqlite+aiosqlite:///{db_path}',
                                       connect_args={'timeout': 30})

    # Monkeypatch Alembic DB lock to a workspace path to avoid writing to ~/.sky
    # Copied from test_jobs_state_async_vs_sync.py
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
def _mock_global_user_state_db(tmp_path, monkeypatch):
    """Create a temporary SQLite DB for global_user_state to avoid conflicts.

    GetJobTable calls managed_job_utils.get_managed_job_queue() which in turn
    calls global_user_state.get_cluster_name_to_handle_map(). This triggers
    global_user_state database initialization, which can conflict with the
    managed jobs database fixture causing Alembic migration errors in CI.
    """
    from sky import global_user_state

    db_path = tmp_path / 'state_testing.db'
    engine = create_engine(f'sqlite:///{db_path}')
    async_engine = create_async_engine(f'sqlite+aiosqlite:///{db_path}',
                                       connect_args={'timeout': 30})

    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    monkeypatch.setattr(global_user_state._db_manager, '_engine_async',
                        async_engine)

    global_user_state.create_table(engine)

    yield engine


def _created_at(job_id: int) -> float:
    jobs, _ = state.get_managed_jobs_with_filters(job_ids=[job_id])
    return jobs[0]['created_at']


@pytest.fixture
def _seed_test_jobs(_mock_managed_jobs_db_conn, _mock_global_user_state_db):
    """Seed the database with test jobs in various states for comprehensive testing."""

    # Mock callback function for async state transitions
    async def mock_callback(status: str):
        pass

    async def create_job_states():
        # TODO(kevin): Mock user_name and user_hash too.

        # Job 1: PENDING state (just created)
        job_id1 = state.set_job_info_without_job_id(name='a',
                                                    workspace='ws1',
                                                    entrypoint='ep1',
                                                    pool='test-pool',
                                                    pool_hash='hash123',
                                                    user_hash='abcd1234')
        state.set_pending(job_id1,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')

        # Job 2: STARTING state (launched but not yet running)
        job_id2 = state.set_job_info_without_job_id(name='b',
                                                    workspace='ws1',
                                                    entrypoint='ep2',
                                                    pool=None,
                                                    pool_hash=None,
                                                    user_hash='abcd1234')
        state.set_pending(job_id2,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        await state.set_starting_async(job_id2, 0, 'run_123', time.time(), '{}',
                                       {}, mock_callback)

        # Job 3: RUNNING state (actively running)
        job_id3 = state.set_job_info_without_job_id(name='a',
                                                    workspace='ws2',
                                                    entrypoint='ep3',
                                                    pool=None,
                                                    pool_hash=None,
                                                    user_hash='abcd1234')
        state.set_pending(job_id3,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        await state.set_starting_async(job_id3, 0, 'run_456', time.time(), '{}',
                                       {}, mock_callback)
        await state.set_started_async(job_id3, 0, time.time(), mock_callback)

        # Job 4: SUCCEEDED state (completed successfully)
        job_id4 = state.set_job_info_without_job_id(name='d',
                                                    workspace='ws1',
                                                    entrypoint='ep4',
                                                    pool='test-pool',
                                                    pool_hash='hash123',
                                                    user_hash='abcd1234')
        state.set_pending(job_id4,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        await state.set_starting_async(job_id4, 0, 'run_789', time.time(), '{}',
                                       {}, mock_callback)
        await state.set_started_async(job_id4, 0, time.time(), mock_callback)
        await state.set_succeeded_async(job_id4, 0, time.time(), mock_callback)

        return {
            'job_id1': job_id1,
            'job_id2': job_id2,
            'job_id3': job_id3,
            'job_id4': job_id4,
        }

    return asyncio.get_event_loop().run_until_complete(create_job_states())


class TestGetVersion:
    """Test class for GetVersion RPC method."""

    @pytest.fixture(autouse=True)
    def setup(self):
        """Setup test environment with service instance."""
        self.service = services.ManagedJobsServiceImpl()

    def test_get_version_success(self):
        """Test that GetVersion returns the correct controller version."""
        request = managed_jobsv1_pb2.GetVersionRequest()
        context_mock = mock.Mock()

        response = self.service.GetVersion(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.GetVersionResponse)
        assert response.controller_version == constants.SKYLET_VERSION
        context_mock.abort.assert_not_called()


class TestGetAllJobIdsByName:
    """Test class for GetAllJobIdsByName RPC method."""

    @pytest.fixture(autouse=True)
    def setup(self, _seed_test_jobs):
        """Setup test environment with seeded data."""
        self.job_ids = _seed_test_jobs
        self.service = services.ManagedJobsServiceImpl()

    def test_get_by_name_a(self):
        """Test getting jobs by name 'a'."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(job_name='a')
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        expected_ids = [
            self.job_ids['job_id1'],
            self.job_ids['job_id3'],
        ]
        assert sorted(response.job_ids) == sorted(expected_ids)

    def test_get_by_name_b(self):
        """Test getting jobs by name 'b'."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(job_name='b')
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        expected_ids = [self.job_ids['job_id2']]
        assert response.job_ids == expected_ids

    def test_get_by_name_d_with_pool(self):
        """Test getting jobs by name 'd' which has a pool."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(job_name='d')
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        expected_ids = [self.job_ids['job_id4']]
        assert response.job_ids == expected_ids

    def test_get_all_jobs(self):
        """Test getting all jobs when no name is specified."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest()
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        expected_ids = [
            self.job_ids['job_id1'],
            self.job_ids['job_id2'],
            self.job_ids['job_id3'],
            self.job_ids['job_id4'],
        ]
        assert sorted(response.job_ids) == sorted(expected_ids)

    def test_non_existent_name(self):
        """Test getting jobs by non-existent name."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(
            job_name='nonexistent')
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        assert response.job_ids == []

    def test_empty_name(self):
        """Test with empty string as job name."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(job_name='')
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        # Empty string should be treated differently from None
        assert response.job_ids == []

    def test_case_sensitive_matching(self):
        """Test that job name matching is case sensitive."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(
            job_name='A')  # uppercase
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        # Should not match 'A' since matching is case sensitive
        assert response.job_ids == []

    def test_response_ordering(self):
        """Test that job IDs are returned in descending order (most recent first)."""
        request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest()
        response = self.service.GetAllJobIdsByName(request, mock.Mock())

        # According to state.py, results should be ordered by spot_job_id.desc()
        # So newer job IDs (higher numbers) should come first
        job_ids = list(response.job_ids)
        assert job_ids == sorted(job_ids, reverse=True)

    def test_database_error_handling(self):
        """Test error handling when database operation fails."""
        # Mock the state function to raise an exception
        with mock.patch(
                'sky.jobs.state.get_all_job_ids_by_name') as mock_get_job_ids:
            mock_get_job_ids.side_effect = Exception(
                "Database connection failed")

            request = managed_jobsv1_pb2.GetAllJobIdsByNameRequest(job_name='a')
            context_mock = mock.Mock()

            # Should call context.abort with INTERNAL error
            self.service.GetAllJobIdsByName(request, context_mock)
            context_mock.abort.assert_called_once()

            # Check that abort was called with INTERNAL status and error message
            call_args = context_mock.abort.call_args
            assert len(call_args[0]) == 2  # status_code, message
            status_code, error_message = call_args[0]
            assert status_code == grpc.StatusCode.INTERNAL
            assert "Database connection failed" in error_message


class TestGetJobTable:
    """Test class for GetJobTable RPC method."""

    @pytest.fixture(autouse=True)
    def setup(self, _seed_test_jobs):
        """Setup test environment with seeded data."""
        self.job_ids = _seed_test_jobs
        self.service = services.ManagedJobsServiceImpl()

    def test_get_job_table_basic(self):
        """Test basic GetJobTable functionality - should return all jobs with minimal request."""
        request = managed_jobsv1_pb2.GetJobTableRequest(
            accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                workspaces=['ws1', 'ws2'])  # Include both workspaces
        )
        context_mock = mock.Mock()

        response = self.service.GetJobTable(request, context_mock)
        assert isinstance(response, managed_jobsv1_pb2.GetJobTableResponse)
        context_mock.abort.assert_not_called()
        assert len(response.jobs) == 4
        assert response.total == 4
        assert response.total_no_filter == 4

        # Validate that job IDs match our seeded jobs
        returned_job_ids = [job.job_id for job in response.jobs]
        expected_job_ids = [
            self.job_ids['job_id1'], self.job_ids['job_id2'],
            self.job_ids['job_id3'], self.job_ids['job_id4']
        ]
        assert sorted(returned_job_ids) == sorted(expected_job_ids)

        # Validate exact job info for a specific job
        # Find the job with job_id1 to make the test deterministic
        job_id1 = self.job_ids['job_id1']
        target_job = next(job for job in response.jobs if job.job_id == job_id1)

        # Assert all properties (job_id1 is in PENDING state)
        assert target_job.job_id == job_id1
        assert target_job.task_id == 0
        assert target_job.job_name == 'a'
        assert target_job.task_name == 'task0'
        assert target_job.job_duration == 0.0  # Not started yet
        assert target_job.status == state.ManagedJobStatus.PENDING.to_protobuf()
        assert target_job.schedule_state == state.ManagedJobScheduleState.INACTIVE.to_protobuf(
        )
        assert target_job.resources == '{}'
        # The job was never launched (no persisted infra), so the cached
        # resources fallback does not apply and '-' is shown.
        assert target_job.cluster_resources == '-'
        assert target_job.cluster_resources_full == '-'
        assert target_job.cloud == '-'
        assert target_job.region == '-'
        assert target_job.infra == '-'
        assert len(target_job.accelerators) == 0
        assert target_job.recovery_count == 0
        assert target_job.metadata == {}
        assert target_job.workspace == 'ws1'
        # job_id1 is PENDING with schedule_state INACTIVE, so there is no
        # schedule-state message; _format_job_details surfaces the latest
        # PENDING event reason (from set_pending) in details instead.
        assert target_job.details == 'Job submitted to queue'
        assert not target_job.HasField('failure_reason')
        assert not target_job.HasField('user_name')
        assert target_job.user_hash == 'abcd1234'
        # Never launched, so the queue reports its submission time.
        assert target_job.submitted_at == _created_at(job_id1)
        assert not target_job.HasField('start_at')
        assert not target_job.HasField('end_at')
        assert not target_job.HasField('user_yaml')
        assert target_job.entrypoint == 'ep1'
        assert target_job.pool == 'test-pool'
        assert target_job.pool_hash == 'hash123'

        # Validate that workspaces are correct
        workspaces = [job.workspace for job in response.jobs]
        assert 'ws1' in workspaces
        assert 'ws2' in workspaces

    def test_get_job_table_include_tree(self):
        """With include_tree, naming a launched job returns its whole tree,
        and the response says the flag was honoured."""
        root = self.job_ids['job_id1']
        member = state.set_job_info_without_job_id(name='member',
                                                   workspace='ws1',
                                                   entrypoint='ep',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='abcd1234',
                                                   root_job_id=root,
                                                   parent_job_id=root,
                                                   parent_task_id=0)
        state.set_pending(member,
                          task_id=0,
                          task_name='member',
                          resources_str='{}',
                          metadata='{}')
        context_mock = mock.Mock()
        # Without the flag: the member's own row, as before.
        response = self.service.GetJobTable(
            managed_jobsv1_pb2.GetJobTableRequest(
                accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                    workspaces=['ws1', 'ws2']),
                job_ids=managed_jobsv1_pb2.JobIds(ids=[member])), context_mock)
        context_mock.abort.assert_not_called()
        assert [j.job_id for j in response.jobs] == [member]
        assert response.include_tree_applied is True
        # With it: the root and the member, keyed on the root.
        response = self.service.GetJobTable(
            managed_jobsv1_pb2.GetJobTableRequest(
                accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                    workspaces=['ws1', 'ws2']),
                job_ids=managed_jobsv1_pb2.JobIds(ids=[member]),
                include_tree=True), context_mock)
        context_mock.abort.assert_not_called()
        assert sorted(j.job_id for j in response.jobs) == [root, member]
        assert response.total == 1
        assert response.include_tree_applied is True
        member_row = next(j for j in response.jobs if j.job_id == member)
        assert member_row.root_job_id == root

    def test_get_job_table_after_job_id(self):
        """The cursor returns the page after a job, and the response says the
        field was honoured."""
        context_mock = mock.Mock()
        response = self.service.GetJobTable(
            managed_jobsv1_pb2.GetJobTableRequest(
                accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                    workspaces=['ws1', 'ws2']),
                limit=2,
                after_job_id=self.job_ids['job_id3']), context_mock)
        context_mock.abort.assert_not_called()
        assert sorted(j.job_id for j in response.jobs) == [
            self.job_ids['job_id1'], self.job_ids['job_id2']
        ]
        assert response.total == 4
        assert response.after_job_id_applied is True
        # Ascending: the page above the cursor.
        response = self.service.GetJobTable(
            managed_jobsv1_pb2.GetJobTableRequest(
                accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                    workspaces=['ws1', 'ws2']),
                limit=2,
                sort_by='job_id',
                sort_order='asc',
                after_job_id=self.job_ids['job_id2']), context_mock)
        context_mock.abort.assert_not_called()
        assert [j.job_id for j in response.jobs
               ] == [self.job_ids['job_id3'], self.job_ids['job_id4']]

    def test_get_job_table_include_counts(self):
        """Counts by default; without include_counts the response leaves them
        at zero and the jobs are unchanged."""
        context_mock = mock.Mock()
        workspaces = managed_jobsv1_pb2.Workspaces(workspaces=['ws1', 'ws2'])
        response = self.service.GetJobTable(
            managed_jobsv1_pb2.GetJobTableRequest(
                accessible_workspaces=workspaces, limit=2), context_mock)
        assert response.total == 4 and sum(response.status_counts.values()) == 4
        response = self.service.GetJobTable(
            managed_jobsv1_pb2.GetJobTableRequest(
                accessible_workspaces=workspaces,
                page=1,
                limit=2,
                include_counts=False), context_mock)
        context_mock.abort.assert_not_called()
        assert len({j.job_id for j in response.jobs}) == 2
        assert response.total == 0 and response.total_no_filter == 0
        assert not response.status_counts and not response.infra_options

    def test_get_job_table_no_accessible_workspaces(self):
        """Test basic GetJobTable functionality without specified accessible
         workspaces - should return all jobs."""
        request = managed_jobsv1_pb2.GetJobTableRequest()
        context_mock = mock.Mock()

        response = self.service.GetJobTable(request, context_mock)
        assert isinstance(response, managed_jobsv1_pb2.GetJobTableResponse)
        context_mock.abort.assert_not_called()
        assert len(response.jobs) == 4
        assert response.total == 4
        assert response.total_no_filter == 4

        # Validate that job IDs match our seeded jobs
        returned_job_ids = [job.job_id for job in response.jobs]
        expected_job_ids = [
            self.job_ids['job_id1'], self.job_ids['job_id2'],
            self.job_ids['job_id3'], self.job_ids['job_id4']
        ]
        assert sorted(returned_job_ids) == sorted(expected_job_ids)

        # Validate exact job info for a specific job
        # Find the job with job_id1 to make the test deterministic
        job_id1 = self.job_ids['job_id1']
        target_job = next(job for job in response.jobs if job.job_id == job_id1)

        # Assert all properties (job_id1 is in PENDING state)
        assert target_job.job_id == job_id1
        assert target_job.task_id == 0
        assert target_job.job_name == 'a'
        assert target_job.task_name == 'task0'
        assert target_job.job_duration == 0.0  # Not started yet
        assert target_job.status == state.ManagedJobStatus.PENDING.to_protobuf()
        assert target_job.schedule_state == state.ManagedJobScheduleState.INACTIVE.to_protobuf(
        )
        assert target_job.resources == '{}'
        # The job was never launched (no persisted infra), so the cached
        # resources fallback does not apply and '-' is shown.
        assert target_job.cluster_resources == '-'
        assert target_job.cluster_resources_full == '-'
        assert target_job.cloud == '-'
        assert target_job.region == '-'
        assert target_job.infra == '-'
        assert len(target_job.accelerators) == 0
        assert target_job.recovery_count == 0
        assert target_job.metadata == {}
        assert target_job.workspace == 'ws1'
        # job_id1 is PENDING with schedule_state INACTIVE, so there is no
        # schedule-state message; _format_job_details surfaces the latest
        # PENDING event reason (from set_pending) in details instead.
        assert target_job.details == 'Job submitted to queue'
        assert not target_job.HasField('failure_reason')
        assert not target_job.HasField('user_name')
        assert target_job.user_hash == 'abcd1234'
        # Never launched, so the queue reports its submission time.
        assert target_job.submitted_at == _created_at(job_id1)
        assert not target_job.HasField('start_at')
        assert not target_job.HasField('end_at')
        assert not target_job.HasField('user_yaml')
        assert target_job.entrypoint == 'ep1'
        assert target_job.pool == 'test-pool'
        assert target_job.pool_hash == 'hash123'

        # Validate that workspaces are correct
        workspaces = [job.workspace for job in response.jobs]
        assert 'ws1' in workspaces
        assert 'ws2' in workspaces

    def test_get_job_table_empty_accessible_workspaces(self):
        """Test basic GetJobTable functionality with empty accessible
         workspaces - should return no jobs."""
        request = managed_jobsv1_pb2.GetJobTableRequest(
            accessible_workspaces=managed_jobsv1_pb2.Workspaces(workspaces=[]))
        context_mock = mock.Mock()

        response = self.service.GetJobTable(request, context_mock)
        assert isinstance(response, managed_jobsv1_pb2.GetJobTableResponse)
        context_mock.abort.assert_not_called()
        assert len(response.jobs) == 0
        assert response.total == 0
        assert response.total_no_filter == 4

    def test_get_job_table_different_states(self):
        """Test that our seeded jobs are in different states as expected."""
        request = managed_jobsv1_pb2.GetJobTableRequest(
            accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                workspaces=['ws1', 'ws2']))
        context_mock = mock.Mock()

        response = self.service.GetJobTable(request, context_mock)
        assert len(response.jobs) == 4

        # Validate that jobs are in expected states
        job_statuses = {job.job_id: job.status for job in response.jobs}
        assert job_statuses[self.job_ids[
            'job_id1']] == state.ManagedJobStatus.PENDING.to_protobuf()
        assert job_statuses[self.job_ids[
            'job_id2']] == state.ManagedJobStatus.STARTING.to_protobuf()
        assert job_statuses[self.job_ids[
            'job_id3']] == state.ManagedJobStatus.RUNNING.to_protobuf()
        assert job_statuses[self.job_ids[
            'job_id4']] == state.ManagedJobStatus.SUCCEEDED.to_protobuf()

        job_data = {job.job_id: job for job in response.jobs}

        # Every job reports when it was submitted, including the PENDING
        # one that has not begun launching.
        assert job_data[self.job_ids['job_id1']].submitted_at == _created_at(
            self.job_ids['job_id1'])
        assert job_data[self.job_ids['job_id2']].submitted_at > 0
        assert job_data[self.job_ids['job_id3']].submitted_at > 0
        assert job_data[self.job_ids['job_id4']].submitted_at > 0

        # RUNNING and SUCCEEDED jobs should have start_at > 0
        assert job_data[self.job_ids['job_id1']].start_at == 0.0
        assert job_data[self.job_ids['job_id2']].start_at == 0.0
        assert job_data[self.job_ids['job_id3']].start_at > 0
        assert job_data[self.job_ids['job_id4']].start_at > 0

        # Only SUCCEEDED job should have end_at > 0
        assert job_data[self.job_ids['job_id1']].end_at == 0.0
        assert job_data[self.job_ids['job_id2']].end_at == 0.0
        assert job_data[self.job_ids['job_id3']].end_at == 0.0
        assert job_data[self.job_ids['job_id4']].end_at > 0

    def test_get_job_table_with_fields_filter(self):
        """Test GetJobTable with specific fields filter - other fields should be empty/default."""
        # Request only specific fields: job_name, workspace, pool
        request = managed_jobsv1_pb2.GetJobTableRequest(
            accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                workspaces=['ws1', 'ws2']),
            fields=managed_jobsv1_pb2.Fields(
                fields=['job_name', 'workspace', 'pool']))
        context_mock = mock.Mock()

        response = self.service.GetJobTable(request, context_mock)
        context_mock.abort.assert_not_called()
        assert isinstance(response, managed_jobsv1_pb2.GetJobTableResponse)
        assert len(response.jobs) == 4

        # Validate that requested fields have values
        for job in response.jobs:
            # job_id and status are always included (required fields)
            assert job.job_id > 0
            # status should be set to a valid value (not None)
            assert job.status is not None
            # Requested fields should have values
            assert job.job_name in ['a', 'b', 'd']
            assert job.workspace in ['ws1', 'ws2']
            # pool can be empty for some jobs, but should be set for jobs with pools
            if job.job_id in [self.job_ids['job_id1'], self.job_ids['job_id4']]:
                assert job.pool == 'test-pool'
            else:
                assert job.pool == ''

            # Non-requested fields should be empty/default
            # These fields should NOT have meaningful values since they weren't requested
            assert job.task_id == 0  # default int value
            assert job.job_duration == 0.0  # default float value
            assert job.resources == ''
            assert job.cluster_resources == ''
            assert job.cluster_resources_full == ''
            assert job.cloud == ''
            assert job.region == ''
            assert job.infra == ''
            assert job.recovery_count == 0
            assert len(job.accelerators) == 0
            assert len(job.metadata) == 0
            assert not job.HasField('details')
            assert not job.HasField('failure_reason')
            assert not job.HasField('user_name')
            assert not job.HasField('user_hash')
            assert not job.HasField('submitted_at')
            assert not job.HasField('start_at')
            assert not job.HasField('end_at')
            assert not job.HasField('user_yaml')
            assert not job.HasField('entrypoint')
            assert not job.HasField('pool_hash')

    def test_get_job_table_with_empty_fields_filter(self):
        """Test GetJobTable with empty fields list - should return minimal fields (job_id, status)."""
        request = managed_jobsv1_pb2.GetJobTableRequest(
            accessible_workspaces=managed_jobsv1_pb2.Workspaces(
                workspaces=['ws1', 'ws2']),
            fields=managed_jobsv1_pb2.Fields(fields=[]))
        context_mock = mock.Mock()

        response = self.service.GetJobTable(request, context_mock)
        assert isinstance(response, managed_jobsv1_pb2.GetJobTableResponse)
        context_mock.abort.assert_not_called()
        assert len(response.jobs) == 4

        # Even with empty fields, job_id and status are always returned
        for job in response.jobs:
            assert job.job_id > 0
            # status should be set to a valid value (not None)
            assert job.status is not None


class TestCancelJobs:
    """Test class for CancelJobs RPC method."""

    @pytest.fixture(autouse=True)
    def setup(self, _seed_test_jobs):
        """Setup test environment with service instance and job data."""
        self.service = services.ManagedJobsServiceImpl()
        self.job_ids = _seed_test_jobs

    def test_cancel_jobs_by_id_success(self):
        """Test successful job cancellation by ID using real seed data."""
        # Use actual job IDs from seed data - cancel PENDING and STARTING jobs (non-terminal)
        job_ids_to_cancel = [self.job_ids['job_id1'], self.job_ids['job_id2']
                            ]  # PENDING and STARTING jobs

        request = managed_jobsv1_pb2.CancelJobsRequest(
            job_ids=managed_jobsv1_pb2.JobIds(ids=job_ids_to_cancel),
            user_hash=None,
            current_workspace="ws1",
        )
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        assert response.message.lower(
        ) == f"jobs with ids {job_ids_to_cancel[0]}, {job_ids_to_cancel[1]} are scheduled to be cancelled."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_validation_error_no_criteria(self):
        """Test validation error when no criteria is specified."""
        request = managed_jobsv1_pb2.CancelJobsRequest(current_workspace="ws1",)
        context_mock = mock.Mock()

        # Create custom exception that won't be caught by general except block
        class GrpcAbortException(BaseException):
            """Custom exception to simulate gRPC abort behavior."""
            pass

        # Configure abort to raise exception like the real gRPC context
        context_mock.abort.side_effect = GrpcAbortException()

        with pytest.raises(GrpcAbortException):
            self.service.CancelJobs(request, context_mock)

        context_mock.abort.assert_called_once_with(
            grpc.StatusCode.INVALID_ARGUMENT,
            'exactly one cancellation criteria must be specified.')

    def test_cancel_jobs_by_name_ignores_other_workspaces(self):
        """Name 'a' matches job_id1 (ws1) and job_id3 (ws2); only the active
        workspace's is looked up, and job_id3 is never named."""
        request = managed_jobsv1_pb2.CancelJobsRequest(job_name="a",
                                                       current_workspace="ws1")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert response.message.lower() == (
            f"'a' job with id {self.job_ids['job_id1']} is scheduled to be "
            "cancelled.")
        assert str(self.job_ids['job_id3']) not in response.message
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_name_multiple_jobs(self):
        """Two running jobs named 'b' in the active workspace: refused."""
        job_id = state.set_job_info_without_job_id(name='b',
                                                   workspace='ws1',
                                                   entrypoint='ep5',
                                                   pool=None,
                                                   pool_hash=None,
                                                   user_hash='abcd1234')
        state.set_pending(job_id,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        request = managed_jobsv1_pb2.CancelJobsRequest(job_name="b",
                                                       current_workspace="ws1")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert "multiple running jobs found with name 'b'" in (
            response.message.lower())
        assert (f"job ids: [{job_id}, {self.job_ids['job_id2']}]"
                in response.message.lower())
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_name_single_job(self):
        """Test cancelling job by name 'b' which matches only one job."""
        # Name 'b' matches only job_id2 (STARTING)
        job_name = "b"

        request = managed_jobsv1_pb2.CancelJobsRequest(job_name=job_name,
                                                       current_workspace="ws1")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        # Should indicate job to cancel
        assert response.message.lower(
        ) == f"'b' job with id {self.job_ids['job_id2']} is scheduled to be cancelled."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_name_wrong_workspace(self):
        """Name 'b' matches only job_id2, which is in ws1: not found from
        ws9, and its id is not revealed."""
        request = managed_jobsv1_pb2.CancelJobsRequest(job_name="b",
                                                       current_workspace="ws9")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert response.message == "No running job found with name 'b'."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_name_skips_other_users_jobs(self):
        """Another user's running job named 'b' is left alone: only the
        caller's job_id2 is cancelled, and the other id is not named."""
        other_job_id = state.set_job_info_without_job_id(name='b',
                                                         workspace='ws1',
                                                         entrypoint='ep5',
                                                         pool=None,
                                                         pool_hash=None,
                                                         user_hash='efgh5678')
        state.set_pending(other_job_id,
                          task_id=0,
                          task_name='task0',
                          resources_str='{}',
                          metadata='{}')
        request = managed_jobsv1_pb2.CancelJobsRequest(job_name='b',
                                                       user_hash='abcd1234',
                                                       current_workspace='ws1')
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert response.message.lower() == (
            f"'b' job with id {self.job_ids['job_id2']} is scheduled to be "
            'cancelled.')
        assert str(other_job_id) not in response.message
        assert state.get_status(other_job_id) == state.ManagedJobStatus.PENDING
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_name_only_other_users_job(self):
        """A name that only another user's job has cancels nothing."""
        request = managed_jobsv1_pb2.CancelJobsRequest(job_name='a',
                                                       user_hash='efgh5678',
                                                       current_workspace='ws1')
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert response.message == "No running job found with name 'a'."
        assert state.get_status(
            self.job_ids['job_id1']) == state.ManagedJobStatus.PENDING
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_pool_success(self):
        """Test successful job cancellation by pool using real seed data."""
        # Use the pool name from seed data
        # job_id1 has pool='test-pool' and is PENDING
        # job_id4 has pool='test-pool' and is SUCCEEDED
        pool_name = "test-pool"

        request = managed_jobsv1_pb2.CancelJobsRequest(pool_name=pool_name,
                                                       current_workspace="ws1")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        # Only job_id1 should be cancelled, as job_id4 is already SUCCEEDED
        assert response.message.lower(
        ) == f"job with id {self.job_ids['job_id1']} is scheduled to be cancelled."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_pool_wrong_workspace(self):
        request = managed_jobsv1_pb2.CancelJobsRequest(pool_name="test-pool",
                                                       current_workspace="ws9")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert response.message == "No running job found in pool 'test-pool'."
        assert state.get_status(
            self.job_ids['job_id1']) == (state.ManagedJobStatus.PENDING)
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_by_nonexistent_pool(self):
        """Test cancelling jobs by a pool that doesn't exist."""
        pool_name = "nonexistent-pool"

        request = managed_jobsv1_pb2.CancelJobsRequest(pool_name=pool_name,
                                                       current_workspace="ws1")
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        # Should indicate no jobs found in the pool
        assert response.message.lower(
        ) == f"no running job found in pool '{pool_name}'."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_all_users_true(self):
        """Test cancelling all jobs for all users (--all-users)."""
        request = managed_jobsv1_pb2.CancelJobsRequest(
            all_users=True,
            current_workspace="ws1",
        )
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        # Jobs 1, 2 should be cancelled (in workspace 'ws1', non-terminal states)
        # Job 3 is in workspace 'ws2': not looked up, not named.
        # Job 4 is SUCCEEDED so should not be cancelled
        expected_jobs = [self.job_ids['job_id1'], self.job_ids['job_id2']]
        assert response.message.lower(
        ) == f"jobs with ids {expected_jobs[0]}, {expected_jobs[1]} are scheduled to be cancelled."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_all_users_without_workspace_matches_nothing(self):
        """An unset proto string arrives as '': fail closed."""
        request = managed_jobsv1_pb2.CancelJobsRequest(all_users=True)
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert response.message.lower() == "no job to cancel."
        context_mock.abort.assert_not_called()

    def test_cancel_own_jobs_keeps_the_skipped_hint(self):
        """`-a` (own jobs) still names the caller's job in another
        workspace."""
        request = managed_jobsv1_pb2.CancelJobsRequest(
            all_users=False,
            user_hash="abcd1234",
            current_workspace="ws1",
        )
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert (f"job with id {self.job_ids['job_id3']} is skipped as they are "
                "not in the active workspace 'ws1'" in response.message.lower())
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_all_users_false(self):
        """Test cancelling all jobs for current user (--all)."""
        request = managed_jobsv1_pb2.CancelJobsRequest(
            all_users=False,
            user_hash="test_user_hash",
            current_workspace="ws1",
        )
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        # Test data doesn't have jobs with specific user_hash, so expect no jobs found
        assert response.message.lower() == "no job to cancel."
        context_mock.abort.assert_not_called()

    def test_cancel_jobs_all_users_validation_error(self):
        """Test validation error when all_users=True but user_hash is provided (removed overly strict validation)."""
        # This test is now obsolete since we allow user_hash with all_users=True
        # The validation was removed as it was overly restrictive
        request = managed_jobsv1_pb2.CancelJobsRequest(
            all_users=True,
            user_hash="should_not_error_anymore",
            current_workspace="ws1",
        )
        context_mock = mock.Mock()

        response = self.service.CancelJobs(request, context_mock)

        # Should succeed now, not error
        assert isinstance(response, managed_jobsv1_pb2.CancelJobsResponse)
        assert "are scheduled to be cancelled" in response.message.lower()
        context_mock.abort.assert_not_called()


class TestSetJobInfoWithoutJobId:
    """Test class for the JobsService SetJobInfoWithoutJobId RPC method."""

    @pytest.fixture(autouse=True)
    def setup(self, _mock_managed_jobs_db_conn):
        self.engine = _mock_managed_jobs_db_conn
        self.service = services.JobsServiceImpl()

    def test_more_jobs_than_tasks(self):
        """--num-jobs N with fewer than N tasks: each job gets every task,
        with that task's is_primary_in_job_group."""
        request = jobsv1_pb2.SetJobInfoWithoutJobIdRequest(
            name='group',
            workspace='default',
            entrypoint='sky jobs launch',
            pool='p',
            pool_hash='h',
            task_ids=[0, 1],
            task_names=['head', 'worker'],
            resources_str='1x[CPU:1+]',
            metadata_jsons=['{}', '{}'],
            num_jobs=3,
            execution='parallel',
            is_primary_in_job_groups=[True, False])
        context_mock = mock.Mock()

        # The pool exists and is in the request's workspace.
        with mock.patch.object(services.serve_utils,
                               'get_pool_refusal',
                               return_value=None):
            response = self.service.SetJobInfoWithoutJobId(
                request, context_mock)

        context_mock.abort.assert_not_called()
        assert len(response.job_ids) == 3
        spot = state.spot_table
        with self.engine.connect() as conn:
            rows = conn.execute(
                sqlalchemy.select(spot.c.spot_job_id, spot.c.task_id,
                                  spot.c.is_primary_in_job_group)).fetchall()
        assert sorted(rows) == sorted((job_id, task_id, task_id == 0)
                                      for job_id in response.job_ids
                                      for task_id in (0, 1))
