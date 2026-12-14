"""Unit tests for sky.jobs.utils functions."""
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple, Union
from unittest.mock import MagicMock

import psutil
import pytest

from sky import exceptions
from sky.jobs import constants as managed_job_constants
from sky.jobs import state as managed_job_state
from sky.jobs import utils as jobs_utils


class TestClusterHandleNotRequired:

    def test_returns_true_when_no_cluster_handle_fields(self):
        """Test that function returns True when fields don't require cluster handle."""
        fields = ['job_id', 'task_name', 'status']
        assert jobs_utils._cluster_handle_not_required(fields) is True

    def test_returns_false_when_cluster_resources_present(self):
        """Test that function returns False when cluster_resources is in fields."""
        fields = ['job_id', 'cluster_resources', 'status']
        assert jobs_utils._cluster_handle_not_required(fields) is False

    def test_returns_false_when_cloud_present(self):
        """Test that function returns False when cloud is in fields."""
        fields = ['job_id', 'cloud', 'status']
        assert jobs_utils._cluster_handle_not_required(fields) is False

    def test_returns_false_when_region_present(self):
        """Test that function returns False when region is in fields."""
        fields = ['job_id', 'region', 'status']
        assert jobs_utils._cluster_handle_not_required(fields) is False

    def test_returns_false_when_multiple_cluster_handle_fields(self):
        """Test that function returns False when multiple cluster handle fields present."""
        fields = ['job_id', 'cloud', 'region', 'zone']
        assert jobs_utils._cluster_handle_not_required(fields) is False

    def test_empty_fields_list(self):
        """Test with empty fields list."""
        fields = []
        assert jobs_utils._cluster_handle_not_required(fields) is True


class TestUpdateFields:

    def test_always_includes_status_and_job_id(self):
        """Test that status and job_id are always added if not present."""
        fields = ['task_name']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert 'status' in updated_fields
        assert 'job_id' in updated_fields

    def test_does_not_duplicate_status_and_job_id(self):
        """Test that status and job_id are not duplicated."""
        fields = ['status', 'job_id', 'task_name']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert updated_fields.count('status') == 1
        assert updated_fields.count('job_id') == 1

    def test_adds_user_hash_when_user_name_present(self):
        """Test that user_hash is added when user_name is present."""
        fields = ['user_name']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert 'user_hash' in updated_fields

    def test_does_not_duplicate_user_hash(self):
        """Test that user_hash is not duplicated if already present."""
        fields = ['user_name', 'user_hash']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert updated_fields.count('user_hash') == 1

    def test_adds_dependencies_for_job_duration(self):
        """Test that last_recovered_at and end_at are added when job_duration is present."""
        fields = ['job_duration']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert 'last_recovered_at' in updated_fields
        assert 'end_at' in updated_fields

    def test_adds_task_name_when_job_name_present(self):
        """Test that task_name is added when job_name is present."""
        fields = ['job_name']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert 'task_name' in updated_fields

    def test_adds_dependencies_for_details(self):
        """Test the columns `details` is assembled from are selected.

        task_name/task_id/pool and the attempt-start columns are what the
        launch-progress lookup keys on, so a caller that asks only for
        `details` (e.g. the dashboard) must still get them.
        """
        fields = ['details']
        updated_fields, _ = jobs_utils._update_fields(fields)
        for field in ('schedule_state', 'priority', 'failure_reason',
                      'task_name', 'task_id', 'pool', 'last_recovered_at',
                      'submitted_at'):
            assert field in updated_fields, field

    def test_adds_original_user_yaml_path_for_user_yaml(self):
        """Test that original_user_yaml_path is added when user_yaml is present."""
        fields = ['user_yaml']
        updated_fields, _ = jobs_utils._update_fields(fields)
        assert 'original_user_yaml_path' in updated_fields

    def test_removes_non_db_fields(self):
        """Test that non-DB fields are removed from updated_fields."""
        fields = [
            'job_id', 'cluster_resources', 'cloud', 'user_name', 'details'
        ]
        updated_fields, _ = jobs_utils._update_fields(fields)
        # These are _NON_DB_FIELDS and should be removed
        assert 'cluster_resources' not in updated_fields
        assert 'user_name' not in updated_fields
        assert 'details' not in updated_fields
        # But job_id should remain
        assert 'job_id' in updated_fields
        # 'cloud' is a non-DB handle field, but because a cluster handle is
        # required here it is re-added as a DB column for the cached infra
        # fallback (see _update_fields).
        assert 'cloud' in updated_fields

    def test_cluster_handle_required_false_when_no_handle_fields(self):
        """Test that cluster_handle_required is False when no cluster handle fields."""
        fields = ['job_id', 'status']
        _, cluster_handle_required = jobs_utils._update_fields(fields)
        assert cluster_handle_required is False

    def test_cluster_handle_required_true_when_handle_fields_present(self):
        """Test that cluster_handle_required is True when cluster handle fields present."""
        fields = ['job_id', 'cluster_resources']
        _, cluster_handle_required = jobs_utils._update_fields(fields)
        assert cluster_handle_required is True

    def test_adds_task_name_and_current_cluster_name_when_handle_required(self):
        """Test that task_name and current_cluster_name are added when cluster handle is required."""
        fields = ['job_id', 'cloud']  # cloud requires cluster handle
        updated_fields, cluster_handle_required = jobs_utils._update_fields(
            fields)
        assert cluster_handle_required is True
        assert 'task_name' in updated_fields
        assert 'current_cluster_name' in updated_fields

    def test_does_not_modify_original_list(self):
        """Test that the original fields list is not modified."""
        fields = ['job_id']
        original_fields = fields.copy()
        jobs_utils._update_fields(fields)
        assert fields == original_fields

    def test_complex_scenario_with_multiple_dependencies(self):
        """Test a complex scenario with multiple field dependencies."""
        fields = ['job_name', 'user_name', 'job_duration', 'details', 'cloud']
        updated_fields, cluster_handle_required = jobs_utils._update_fields(
            fields)

        # From job_name
        assert 'task_name' in updated_fields
        # From user_name
        assert 'user_hash' in updated_fields
        # From job_duration
        assert 'last_recovered_at' in updated_fields
        assert 'end_at' in updated_fields
        # From details
        assert 'schedule_state' in updated_fields
        assert 'priority' in updated_fields
        assert 'failure_reason' in updated_fields
        # From cloud (cluster handle required)
        assert 'current_cluster_name' in updated_fields
        # Always added
        assert 'status' in updated_fields
        assert 'job_id' in updated_fields
        # 'cloud' is re-added as a DB column for the cached infra fallback
        # since a cluster handle is required.
        assert 'cloud' in updated_fields
        # Should be true due to cloud
        assert cluster_handle_required is True

    def test_adds_cached_infra_fields_when_handle_required(self):
        """Cached infra/resources fields are re-added for the fallback.

        When a cluster handle is required, the last-cached infra columns
        ('cloud'/'region'/'zone') and the requested 'resources' string must be
        selected from the DB so get_managed_job_queue can fall back to them for
        finished jobs whose cluster handle is gone.
        """
        fields = ['job_id', 'cluster_resources']
        updated_fields, cluster_handle_required = jobs_utils._update_fields(
            fields)
        assert cluster_handle_required is True
        # cluster_resources itself is a non-DB field and is removed.
        assert 'cluster_resources' not in updated_fields
        # The DB-backed fallback fields are present.
        for field in ('cloud', 'region', 'zone', 'cluster_name_on_cloud',
                      'accelerators', 'resources'):
            assert field in updated_fields

    def test_does_not_add_cached_infra_fields_when_handle_not_required(self):
        """Fallback fields are not force-added when no handle is required."""
        fields = ['job_id', 'status']
        updated_fields, cluster_handle_required = jobs_utils._update_fields(
            fields)
        assert cluster_handle_required is False
        for field in ('cloud', 'region', 'zone', 'cluster_name_on_cloud',
                      'accelerators', 'resources'):
            assert field not in updated_fields


class TestGetManagedJobQueue:

    def _make_test_job(self, job_id: int, **kwargs) -> Dict[str, Any]:
        """Create a test job with default values."""
        defaults = {
            'job_id': job_id,
            'task_name': f'task_{job_id}',
            'job_name': f'job_{job_id}',
            'workspace': 'default',
            'pool': 'default',
            'status': managed_job_state.ManagedJobStatus.PENDING,
            'schedule_state': managed_job_state.ManagedJobScheduleState.WAITING,
            'priority': 1,
            'user_hash': 'user1',
            'last_recovered_at': time.time(),
            'job_duration': 0,
            'end_at': None,
            'failure_reason': None,
            'created_at': None,
        }
        defaults.update(kwargs)
        return defaults

    def _patch_managed_job_state(
            self,
            monkeypatch: pytest.MonkeyPatch,
            jobs: List[Dict[str, Any]],
            unfinished_dependencies: Optional[Dict[int, List[int]]] = None,
            dependencies: Optional[Dict[int, List[int]]] = None):
        """Patch managed_job_state functions for testing."""

        def fake_get_managed_jobs_total():
            return len(jobs)

        def fake_get_status_count_with_filters(**kwargs):
            # Simple implementation for testing
            status_counts = {}
            for job in jobs:
                status_value = job['status'].value
                status_counts[status_value] = status_counts.get(
                    status_value, 0) + 1
            return status_counts

        def fake_get_managed_jobs_with_filters(**kwargs):
            # Return all jobs for simplicity, filtering would be tested separately
            return jobs, len(jobs)

        def fake_get_managed_jobs_highest_priority(
                max_launching_jobs_per_user=None):
            del max_launching_jobs_per_user
            if not jobs:
                return 0
            return max(job.get('priority', 0) for job in jobs)

        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_total',
                            fake_get_managed_jobs_total)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_status_count_with_filters',
                            fake_get_status_count_with_filters)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_with_filters',
                            fake_get_managed_jobs_with_filters)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_highest_priority',
                            fake_get_managed_jobs_highest_priority)
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_unfinished_dependencies',
            lambda job_ids: {
                job_id: deps
                for job_id, deps in (unfinished_dependencies or {}).items()
                if job_id in job_ids
            })
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_jobs_dependencies',
            lambda job_ids: {
                job_id: deps
                for job_id, deps in (dependencies or {}).items()
                if job_id in job_ids
            })

    def _patch_global_user_state(self, monkeypatch: pytest.MonkeyPatch):
        """Patch global_user_state for testing."""

        def fake_get_cluster_name_to_handle_map(is_managed: bool = True):
            return {}

        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_cluster_name_to_handle_map',
                            fake_get_cluster_name_to_handle_map)

    def test_basic_functionality_without_filters(self, monkeypatch):
        """Test basic get_managed_job_queue without any filters."""
        jobs = [
            self._make_test_job(1),
            self._make_test_job(2),
            self._make_test_job(3),
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        assert 'jobs' in result
        assert 'total' in result
        assert 'total_no_filter' in result
        assert 'status_counts' in result
        assert len(result['jobs']) == 3
        assert result['total'] == 3
        assert result['total_no_filter'] == 3

    def test_job_duration_calculation_for_running_job(self, monkeypatch):
        """Test job_duration calculation for a running job."""
        current_time = time.time()
        jobs = [
            self._make_test_job(1,
                                last_recovered_at=current_time - 100,
                                job_duration=50,
                                end_at=None)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        # For running job: duration = time.time() - (last_recovered_at - job_duration)
        expected_duration = current_time - (current_time - 100 - 50)
        assert abs(job['job_duration'] -
                   expected_duration) < 2  # Allow 2s tolerance

    def test_job_duration_calculation_for_recovering_job(self, monkeypatch):
        """Test job_duration calculation for a recovering job."""
        jobs = [
            self._make_test_job(
                1,
                status=managed_job_state.ManagedJobStatus.RECOVERING,
                job_duration=60)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        # For recovering job, duration should be exactly job_duration
        assert job['job_duration'] == 60

    def test_job_duration_calculation_for_finished_job(self, monkeypatch):
        """Test job_duration calculation for a finished job."""
        current_time = time.time()
        jobs = [
            self._make_test_job(1,
                                last_recovered_at=current_time - 200,
                                job_duration=50,
                                end_at=current_time - 50)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        # For finished job: duration = end_at - (last_recovered_at - job_duration)
        expected_duration = (current_time - 50) - (current_time - 200 - 50)
        assert job['job_duration'] == expected_duration

    def test_finished_job_falls_back_to_cached_infra(self, monkeypatch):
        """A finished job with no live handle shows last-cached infra/resources.

        When the cluster handle is gone (e.g. the job finished and the cluster
        was torn down), infra/resources should fall back to the values
        persisted in the jobs DB instead of a bare '-'.
        """
        jobs = [
            self._make_test_job(
                1,
                status=managed_job_state.ManagedJobStatus.SUCCEEDED,
                cloud='AWS',
                region='us-east-1',
                zone='us-east-1a',
                resources='1x[Spot]A100:8',
                cluster_name_on_cloud='my-job-1-abcd',
                accelerators={'A100': 8},
            )
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)  # empty handle map

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert job['cloud'] == 'AWS'
        assert job['region'] == 'us-east-1'
        assert job['zone'] == 'us-east-1a'
        assert job['infra'] == 'AWS (us-east-1a)'
        assert job['cluster_resources'] == '1x[Spot]A100:8'
        assert job['cluster_resources_full'] == '1x[Spot]A100:8'
        assert job['cluster_name_on_cloud'] == 'my-job-1-abcd'
        assert job['accelerators'] == {'A100': 8}

    def test_finished_job_without_cached_infra_shows_dash(self, monkeypatch):
        """Legacy finished jobs without persisted infra still show '-'."""
        jobs = [
            self._make_test_job(
                1, status=managed_job_state.ManagedJobStatus.SUCCEEDED)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)  # empty handle map

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert job['cloud'] == '-'
        assert job['region'] == '-'
        assert job['zone'] == '-'
        assert job['infra'] == '-'
        assert job['cluster_resources'] == '-'
        assert job['cluster_resources_full'] == '-'
        assert job.get('cluster_name_on_cloud') is None

    def test_unlaunched_job_does_not_show_requested_resources(
            self, monkeypatch):
        """A job that never launched does not show requested resources.

        The cached resources fallback only applies when the job was actually
        launched (infra persisted); a PENDING job with a requested resources
        string should still show '-' for cluster resources.
        """
        jobs = [
            self._make_test_job(
                1,
                status=managed_job_state.ManagedJobStatus.PENDING,
                resources='1x[CPU:1+]',
            )
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)  # empty handle map

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert job['cluster_resources'] == '-'
        assert job['cluster_resources_full'] == '-'
        assert job['infra'] == '-'

    def test_status_converted_to_string(self, monkeypatch):
        """Test that status is converted from enum to string."""
        jobs = [self._make_test_job(1)]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert isinstance(job['status'], str)
        assert job['status'] == 'PENDING'

    def test_schedule_state_converted_to_string(self, monkeypatch):
        """Test that schedule_state is converted from enum to string."""
        jobs = [self._make_test_job(1)]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert isinstance(job['schedule_state'], str)
        assert job['schedule_state'] == 'WAITING'

    def test_details_for_alive_backoff_state(self, monkeypatch):
        """Test details generation for ALIVE_BACKOFF schedule state."""
        jobs = [
            self._make_test_job(1,
                                schedule_state=managed_job_state.
                                ManagedJobScheduleState.ALIVE_BACKOFF)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert 'In backoff, waiting for resources' in job['details']

    def test_details_for_waiting_state_with_higher_priority(self, monkeypatch):
        """Test details generation for WAITING state when blocked by higher priority."""
        jobs = [
            self._make_test_job(1, priority=5),  # Lower priority
            self._make_test_job(2, priority=10),  # Higher priority
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        # Job 1 has lower priority than the highest (10)
        job1 = next(j for j in result['jobs'] if j['job_id'] == 1)
        assert 'Waiting for higher priority jobs to launch' in job1['details']

    @pytest.mark.parametrize(('dependencies', 'expected'), [
        ([7], 'Dependency: 7'),
        ([7, 8], 'Dependencies: 7, 8'),
    ])
    def test_details_for_job_waiting_on_dependencies(self, monkeypatch,
                                                     dependencies, expected):
        jobs = [self._make_test_job(1, priority=10)]
        self._patch_managed_job_state(monkeypatch,
                                      jobs,
                                      unfinished_dependencies={1: dependencies})
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        assert result['jobs'][0]['details'] == expected

    def test_depends_on_field(self, monkeypatch):
        jobs = [self._make_test_job(1), self._make_test_job(2)]
        self._patch_managed_job_state(monkeypatch,
                                      jobs,
                                      dependencies={1: [7, 8]})
        self._patch_global_user_state(monkeypatch)

        by_id = {
            job['job_id']: job
            for job in jobs_utils.get_managed_job_queue()['jobs']
        }
        assert by_id[1]['depends_on'] == [7, 8]
        assert by_id[2]['depends_on'] is None

        # get_managed_job_queue rewrites the job records in place.
        self._patch_managed_job_state(
            monkeypatch, [self._make_test_job(1),
                          self._make_test_job(2)],
            dependencies={1: [7, 8]})
        only_status = jobs_utils.get_managed_job_queue(
            fields=['job_id', 'status'])['jobs']
        assert all('depends_on' not in job for job in only_status)

    def test_details_for_waiting_state_with_same_priority(self, monkeypatch):
        """Test details generation for WAITING state with same priority."""
        jobs = [
            self._make_test_job(1, priority=10),
            self._make_test_job(2, priority=10),
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job1 = next(j for j in result['jobs'] if j['job_id'] == 1)
        assert 'Waiting for other jobs to launch' in job1['details']

    def test_details_combines_state_and_failure_reason(self, monkeypatch):
        """Test that details combines state_details and failure_reason."""
        jobs = [
            self._make_test_job(1,
                                schedule_state=managed_job_state.
                                ManagedJobScheduleState.ALIVE_BACKOFF,
                                failure_reason='Out of capacity')
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert 'In backoff, waiting for resources' in job['details']
        assert 'Out of capacity' in job['details']

    def test_details_shows_failure_reason_only(self, monkeypatch):
        """Test that details shows failure reason when no state_details."""
        jobs = [
            self._make_test_job(
                1,
                schedule_state=managed_job_state.ManagedJobScheduleState.ALIVE,
                failure_reason='Test failure')
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert job['details'] == 'Failure: Test failure'

    def test_details_is_none_when_no_state_or_failure(self, monkeypatch):
        """Test that details is None when no state_details or failure_reason."""
        jobs = [
            self._make_test_job(
                1,
                schedule_state=managed_job_state.ManagedJobScheduleState.ALIVE,
                failure_reason=None)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        assert job['details'] is None

    def test_with_fields_parameter(self, monkeypatch):
        """Test get_managed_job_queue with fields parameter."""
        jobs = [self._make_test_job(1)]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue(
            fields=['job_id', 'task_name', 'status'])

        assert 'jobs' in result
        assert len(result['jobs']) == 1

    def test_schedule_state_none_when_not_in_fields(self, monkeypatch):
        """Test that schedule_state is None when not requested in fields."""
        jobs = [self._make_test_job(1)]

        def fake_get_managed_jobs_with_filters(**kwargs):
            # Return jobs without schedule_state in updated_fields
            return jobs, len(jobs)

        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_total', lambda: len(jobs))
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_status_count_with_filters',
                            lambda **kwargs: {'PENDING': 1})
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_with_filters',
                            fake_get_managed_jobs_with_filters)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue(fields=['job_id', 'status'])

        job = result['jobs'][0]
        assert job['schedule_state'] is None

    def test_empty_jobs_list(self, monkeypatch):
        """Test with empty jobs list."""
        jobs = []
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        assert result['jobs'] == []
        assert result['total'] == 0
        assert result['total_no_filter'] == 0

    def test_job_duration_zero_when_not_started(self, monkeypatch):
        """Test job_duration is 0 when job hasn't started (last_recovered_at not set)."""
        current_time = time.time()
        jobs = [
            self._make_test_job(1,
                                last_recovered_at=0,
                                job_duration=0,
                                end_at=None)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        # When job_submitted_at <= 0, job_duration should be 0
        assert job['job_duration'] == 0

    def test_job_duration_zero_when_submitted_at_negative(self, monkeypatch):
        """Test job_duration is 0 when calculated job_submitted_at is negative."""
        jobs = [
            self._make_test_job(1,
                                last_recovered_at=10,
                                job_duration=20,
                                end_at=None)
        ]
        self._patch_managed_job_state(monkeypatch, jobs)
        self._patch_global_user_state(monkeypatch)

        result = jobs_utils.get_managed_job_queue()

        job = result['jobs'][0]
        # job_submitted_at = 10 - 20 = -10, which is <= 0
        assert job['job_duration'] == 0

    def test_cluster_handle_with_resources(self, monkeypatch):
        """Test cluster information extraction when CloudVmRayResourceHandle exists."""
        from unittest.mock import Mock

        jobs = [
            self._make_test_job(1,
                                task_name='test_task',
                                current_cluster_name='test-cluster')
        ]
        self._patch_managed_job_state(monkeypatch, jobs)

        # Create mock handle with launched_resources
        mock_handle = Mock()
        mock_handle.__class__.__name__ = 'CloudVmRayResourceHandle'
        mock_handle.launched_resources = Mock()
        mock_handle.launched_resources.cloud = Mock(__str__=lambda self: 'AWS')
        mock_handle.launched_resources.region = 'us-west-2'
        mock_handle.launched_resources.zone = 'us-west-2a'
        mock_handle.launched_resources.accelerators = {'V100': 1}
        mock_handle.cached_cluster_info = None

        def fake_get_cluster_name_to_handle_map(is_managed: bool = True):
            return {'test-cluster': mock_handle}

        def fake_get_readable_resources_repr(handle, simplified_only=False):
            if simplified_only:
                return ('1x V100', None)
            return ('1x V100', '1x V100 (AWS)')

        # Patch functions
        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_cluster_name_to_handle_map',
                            fake_get_cluster_name_to_handle_map)
        monkeypatch.setattr(jobs_utils.resources_utils,
                            'get_readable_resources_repr',
                            fake_get_readable_resources_repr)
        monkeypatch.setattr(jobs_utils.backends, 'CloudVmRayResourceHandle',
                            type(mock_handle))

        # Mock InfraInfo. Subclass the real one: the patch replaces the
        # shared infra_utils attribute, so the state layer's
        # InfraInfo(...).to_str() (infra filter options) sees it too and
        # must keep working; only the display string is pinned here.
        class MockInfraInfo(jobs_utils.infra_utils.InfraInfo):

            def formatted_str(self, truncate: bool = True):
                return f'{self.cloud}/{self.region}/{self.zone}'

        monkeypatch.setattr(jobs_utils.infra_utils, 'InfraInfo', MockInfraInfo)

        result = jobs_utils.get_managed_job_queue(
            fields=['job_id', 'cloud', 'region', 'zone', 'cluster_resources'])

        job = result['jobs'][0]
        assert job['cluster_resources'] == '1x V100'
        assert job['cluster_resources_full'] == '1x V100 (AWS)'
        assert job['cloud'] == 'AWS'
        assert job['region'] == 'us-west-2'
        assert job['zone'] == 'us-west-2a'
        assert job['infra'] == 'AWS/us-west-2/us-west-2a'
        assert job['accelerators'] == {'V100': 1}

    def test_cluster_handle_without_valid_handle(self, monkeypatch):
        """Test cluster information defaults when no valid handle exists."""
        jobs = [
            self._make_test_job(1,
                                task_name='test_task',
                                current_cluster_name='nonexistent-cluster')
        ]
        self._patch_managed_job_state(monkeypatch, jobs)

        def fake_get_cluster_name_to_handle_map(is_managed: bool = True):
            return {}  # No handle available

        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_cluster_name_to_handle_map',
                            fake_get_cluster_name_to_handle_map)

        result = jobs_utils.get_managed_job_queue(
            fields=['job_id', 'cloud', 'region', 'cluster_resources'])

        job = result['jobs'][0]
        # When no handle exists, all cluster fields should be '-'
        assert job['cluster_resources'] == '-'
        assert job['cluster_resources_full'] == '-'
        assert job['cloud'] == '-'
        assert job['region'] == '-'
        assert job['zone'] == '-'
        assert job['infra'] == '-'

    def test_cluster_handle_with_none_handle(self, monkeypatch):
        """Test cluster information defaults when handle is None."""
        jobs = [
            self._make_test_job(1,
                                task_name='test_task',
                                current_cluster_name='test-cluster')
        ]
        self._patch_managed_job_state(monkeypatch, jobs)

        def fake_get_cluster_name_to_handle_map(is_managed: bool = True):
            return {'test-cluster': None}  # Handle is None

        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_cluster_name_to_handle_map',
                            fake_get_cluster_name_to_handle_map)

        result = jobs_utils.get_managed_job_queue(
            fields=['job_id', 'cloud', 'region', 'cluster_resources'])

        job = result['jobs'][0]
        # When handle is None, all cluster fields should be '-'
        assert job['cluster_resources'] == '-'
        assert job['cluster_resources_full'] == '-'
        assert job['cloud'] == '-'
        assert job['region'] == '-'
        assert job['zone'] == '-'
        assert job['infra'] == '-'

    def test_cluster_name_generation_when_not_provided(self, monkeypatch):
        """Test that cluster name is generated when current_cluster_name is not set."""
        jobs = [self._make_test_job(42, task_name='my_task')]
        # Remove current_cluster_name to test generation
        if 'current_cluster_name' in jobs[0]:
            del jobs[0]['current_cluster_name']

        self._patch_managed_job_state(monkeypatch, jobs)

        generated_cluster_name = None

        def fake_get_cluster_name_to_handle_map(is_managed: bool = True):
            return {}

        def fake_generate_managed_job_cluster_name(task_name, job_id):
            nonlocal generated_cluster_name
            generated_cluster_name = f'{task_name}-{job_id}'
            return generated_cluster_name

        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_cluster_name_to_handle_map',
                            fake_get_cluster_name_to_handle_map)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            fake_generate_managed_job_cluster_name)

        result = jobs_utils.get_managed_job_queue(
            fields=['job_id', 'cloud', 'cluster_resources'])

        # Verify that generate_managed_job_cluster_name was called
        assert generated_cluster_name == 'my_task-42'


class TestControllerProcessAlive:

    def test_controller_process_alive_matches_start_time(self, monkeypatch):
        """Process considered alive when start time matches recorded value."""
        expected_pid = 1234
        expected_start = 1700000000.0

        class _FakeProcess:

            def __init__(self, pid):
                assert pid == expected_pid

            def create_time(self):
                return expected_start

            def cmdline(self):
                return ['python', '-m', 'sky.jobs.controller']

            def is_running(self):
                return True

            def status(self):
                return psutil.STATUS_RUNNING

        monkeypatch.setattr(jobs_utils.psutil, 'Process', _FakeProcess)
        record = managed_job_state.ControllerPidRecord(
            pid=expected_pid, started_at=expected_start)
        assert jobs_utils.controller_process_alive(record, legacy_job_id=42)

    def test_controller_process_alive_mismatched_start_time(self, monkeypatch):
        """Process considered dead when start time does not match."""
        expected_pid = 5678
        recorded_start = 1700000000.0
        actual_start = recorded_start + 5.0

        class _FakeProcess:

            def __init__(self, pid):
                assert pid == expected_pid

            def create_time(self):
                return actual_start

            def cmdline(self):
                return ['python', '-m', 'sky.jobs.controller']

            def is_running(self):
                return True

        monkeypatch.setattr(jobs_utils.psutil, 'Process', _FakeProcess)
        record = managed_job_state.ControllerPidRecord(
            pid=expected_pid, started_at=recorded_start)
        assert (jobs_utils.controller_process_alive(record, legacy_job_id=42) is
                False)

    def test_controller_process_alive_fallback_requires_keyword(
            self, monkeypatch):
        """Without start time, fallback relies on command keywords."""
        expected_pid = 2468
        monkeypatch.setattr(jobs_utils.psutil, 'pid_exists',
                            lambda pid: pid == expected_pid)

        class _KeywordProcess:

            def __init__(self, pid):
                assert pid == expected_pid

            def create_time(self):
                return 1700000000.0

            def cmdline(self):
                return ['python', '-m', 'sky.jobs.controller']

            def is_running(self):
                return True

            def status(self):
                return psutil.STATUS_RUNNING

        monkeypatch.setattr(jobs_utils.psutil, 'Process', _KeywordProcess)
        record = managed_job_state.ControllerPidRecord(pid=expected_pid,
                                                       started_at=None)
        assert (jobs_utils.controller_process_alive(record, legacy_job_id=42) is
                True)

        class _NoKeywordProcess(_KeywordProcess):

            def cmdline(self):
                return ['python', '-m', 'some.other.module']

        monkeypatch.setattr(jobs_utils.psutil, 'Process', _NoKeywordProcess)
        assert (jobs_utils.controller_process_alive(record, legacy_job_id=42) is
                False)

    def test_controller_process_alive_zombie(self):
        """A killed process is dead before its parent has collected it."""
        process = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(600)'])
        try:
            record = managed_job_state.ControllerPidRecord(
                pid=process.pid,
                started_at=psutil.Process(process.pid).create_time())
            assert jobs_utils.controller_process_alive(record)

            process.kill()
            deadline = time.time() + 10
            while psutil.Process(process.pid).status() != psutil.STATUS_ZOMBIE:
                assert time.time() < deadline
                time.sleep(0.01)

            assert jobs_utils.controller_process_alive(record) is False
        finally:
            process.kill()
            process.wait()


class TestUpdateManagedJobsStatusesWhileDraining:
    """A job whose controller is dead is failed and its cluster torn down,
    unless this host's API server is shutting down: it stops its controllers
    itself, and the next server recovers their jobs."""

    @pytest.mark.parametrize('is_draining', [False, True])
    def test_job_of_a_dead_controller(self, monkeypatch, tmp_path, is_draining):
        draining = tmp_path / 'job_controllers_draining'
        if is_draining:
            draining.touch()
        monkeypatch.setattr(managed_job_constants, 'CONTROLLERS_DRAINING_PATH',
                            str(draining))
        monkeypatch.setattr(jobs_utils.constants,
                            'PERSISTENT_RUN_RESTARTING_SIGNAL_FILE',
                            str(tmp_path / 'restarting_signal'))
        alive = managed_job_state.ManagedJobScheduleState.ALIVE
        task = {
            'schedule_state': alive,
            'controller_pid': 4242,
            'controller_pid_started_at': 1.0,
            'status': managed_job_state.ManagedJobStatus.RUNNING,
            'pool': None,
            'job_name': 'train',
        }
        monkeypatch.setattr(managed_job_state, 'get_jobs_to_check_status',
                            lambda job_id: [7])
        monkeypatch.setattr(managed_job_state, 'get_managed_job_tasks',
                            lambda job_id: [task])
        monkeypatch.setattr(managed_job_state, 'get_job_schedule_state',
                            lambda job_id: alive)
        monkeypatch.setattr(jobs_utils, 'controller_process_alive',
                            lambda *_a, **_k: False)
        cluster_lookup = MagicMock(return_value=None)
        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_handle_from_cluster_name', cluster_lookup)
        set_failed = MagicMock()
        monkeypatch.setattr(managed_job_state, 'set_failed', set_failed)
        monkeypatch.setattr(jobs_utils.scheduler, 'job_done', MagicMock())

        jobs_utils.update_managed_jobs_statuses()

        assert cluster_lookup.called is not is_draining
        assert set_failed.called is not is_draining


class TestStreamLogsByIdTaskFiltering:
    """Tests for task filtering logic in stream_logs_by_id.

    These tests verify that the task parameter correctly filters logs by
    task ID (when int) or task name (when str).
    """

    def _create_task_info(
        self,
        tasks: List[Tuple[int, str]],
        log_file: Optional[str] = None
    ) -> List[Tuple[int, str, managed_job_state.ManagedJobStatus, Optional[str],
                    Optional[str]]]:
        """Create task info tuples for mocking.

        Args:
            tasks: List of (task_id, task_name) tuples.
            log_file: Log file path for each task. If None, log reading is
                skipped which is useful for unit tests that don't need to
                verify log content.

        Returns:
            List of task info tuples (task_id, task_name, status, log_path,
            logs_cleaned_at).
        """
        return [(t_id, t_name, managed_job_state.ManagedJobStatus.SUCCEEDED,
                 log_file, None) for t_id, t_name in tasks]

    def test_task_filter_by_int_matches_task_id(self, monkeypatch):
        """Test that int task filter matches against task_id."""
        job_id = 1
        tasks = [(0, 'train'), (1, 'eval'), (2, 'export')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )

        # Task filter is int 1, should match task_id=1 (eval)
        # We need to verify the filter finds the right task by checking
        # that it doesn't return NOT_FOUND
        # Mock the task's status to a terminal one so we exit early
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_job_status_with_task_id',
            lambda jid, tid: managed_job_state.ManagedJobStatus.SUCCEEDED)
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_status',
            lambda jid: managed_job_state.ManagedJobStatus.SUCCEEDED)

        # The function will try to stream logs, but we just want to verify
        # task filtering works. If it returns NOT_FOUND, the filter failed.
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task=1)

        # Should NOT return NOT_FOUND since task_id=1 exists
        assert exit_code != exceptions.JobExitCode.NOT_FOUND
        assert 'No task found matching' not in msg

    def test_task_filter_by_str_matches_task_name(self, monkeypatch):
        """Test that str task filter matches against task_name."""
        job_id = 1
        tasks = [(0, 'train'), (1, 'eval'), (2, 'export')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_job_status_with_task_id',
            lambda jid, tid: managed_job_state.ManagedJobStatus.SUCCEEDED)
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_status',
            lambda jid: managed_job_state.ManagedJobStatus.SUCCEEDED)

        # Task filter is str 'eval', should match task_name='eval'
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task='eval')

        # Should NOT return NOT_FOUND since task_name='eval' exists
        assert exit_code != exceptions.JobExitCode.NOT_FOUND
        assert 'No task found matching' not in msg

    def test_task_filter_int_not_found(self, monkeypatch):
        """Test that int task filter returns NOT_FOUND when task_id doesn't exist."""
        job_id = 1
        tasks = [(0, 'train'), (1, 'eval')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )

        # Task filter is int 5, which doesn't exist
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task=5)

        assert exit_code == exceptions.JobExitCode.NOT_FOUND
        assert 'No task found matching 5' in msg
        assert 'Valid task IDs are 0-1' in msg

    def test_task_filter_str_not_found(self, monkeypatch):
        """Test that str task filter returns NOT_FOUND when task_name doesn't exist."""
        job_id = 1
        tasks = [(0, 'train'), (1, 'eval')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )

        # Task filter is str 'nonexistent', which doesn't exist
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task='nonexistent')

        assert exit_code == exceptions.JobExitCode.NOT_FOUND
        assert "No task found matching 'nonexistent'" in msg

    def test_task_filter_int_does_not_match_task_name(self, monkeypatch):
        """Test that int task filter does NOT match task_name even if numeric."""
        job_id = 1
        # Task with numeric name '99' but task_id=0
        tasks = [(0, '99')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )

        # Task filter is int 99, should NOT match task_name='99',
        # should only try to match task_id
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task=99)

        # Should return NOT_FOUND because task_id=99 doesn't exist
        assert exit_code == exceptions.JobExitCode.NOT_FOUND
        assert 'No task found matching 99' in msg

    def test_task_filter_str_does_not_match_task_id(self, monkeypatch):
        """Test that str task filter does NOT match task_id even if numeric."""
        job_id = 1
        tasks = [(0, 'train'), (1, 'eval')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )

        # Task filter is str '1', should NOT match task_id=1,
        # should only try to match task_name
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task='1')

        # Should return NOT_FOUND because no task_name='1' exists
        assert exit_code == exceptions.JobExitCode.NOT_FOUND
        assert "No task found matching '1'" in msg

    def test_task_filter_none_does_not_filter(self, monkeypatch):
        """Test that None task filter shows all tasks (no filtering)."""
        job_id = 1
        tasks = [(0, 'train'), (1, 'eval')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )
        monkeypatch.setattr(
            jobs_utils.managed_job_state, 'get_status',
            lambda jid: managed_job_state.ManagedJobStatus.SUCCEEDED)

        # Task filter is None, should not filter
        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task=None)

        # Should NOT return NOT_FOUND
        assert exit_code != exceptions.JobExitCode.NOT_FOUND
        assert 'No task found matching' not in msg

    def test_task_filter_single_task_valid_range_message(self, monkeypatch):
        """Test that error message shows correct valid range for single task."""
        job_id = 1
        tasks = [(0, 'train')]
        task_info = self._create_task_info(tasks)

        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_num_tasks',
                            lambda jid: len(tasks))
        monkeypatch.setattr(
            jobs_utils.managed_job_state,
            'get_all_task_ids_names_statuses_logs',
            lambda jid: task_info,
        )

        msg, exit_code = jobs_utils.stream_logs_by_id(job_id,
                                                      follow=False,
                                                      task=5)

        assert exit_code == exceptions.JobExitCode.NOT_FOUND
        # Single task should show '0' not '0-0'
        assert 'Valid task IDs are 0.' in msg or 'Valid task IDs are 0,' in msg


class TestStreamLogsByIdFinishedTaskInRunningJob:
    """A task that finished while another task keeps the job running.

    This is a job group task, or a pipeline task followed by the next one.
    Its logs come from the copy the controller saved, not from its cluster,
    which may be gone by then: a pipeline tears it down, and a job group keeps
    its record until the group ends while its idle autodown deletes it.
    """

    def _patch_group(self, monkeypatch, trainer_statuses, log_files=(None,)):
        """Stubs job 7: task 0 (trainer) takes trainer_statuses in turn, and
        successive reads of its log path return log_files in turn (the last
        of each repeats). Task 1 (inference) keeps the job RUNNING."""
        running = managed_job_state.ManagedJobStatus.RUNNING
        statuses = iter(trainer_statuses)
        trainer_status = [trainer_statuses[-1]]
        paths = iter(log_files)
        trainer_log = [log_files[-1]]

        def _task_status(job_id, task_id):
            assert job_id == 7, job_id
            if task_id == 1:
                return running
            trainer_status[0] = next(statuses, trainer_status[0])
            return trainer_status[0]

        def _task_info(job_id):
            assert job_id == 7, job_id
            trainer_log[0] = next(paths, trainer_log[0])
            return [(0, 'trainer', trainer_status[0], trainer_log[0], None),
                    (1, 'inference', running, None, None)]

        mock_state = MagicMock(wraps=managed_job_state)
        mock_state.ManagedJobStatus = managed_job_state.ManagedJobStatus
        mock_state.ManagedJobScheduleState = (
            managed_job_state.ManagedJobScheduleState)
        mock_state.get_num_tasks.return_value = 2
        mock_state.get_status.return_value = running
        mock_state.get_latest_task_id_status.return_value = (1, running)
        mock_state.get_job_status_with_task_id.side_effect = _task_status
        mock_state.get_all_task_ids_names_statuses_logs.side_effect = _task_info
        mock_state.get_submitted_task_ids.return_value = {0, 1}
        mock_state.get_job_schedule_state.return_value = (
            managed_job_state.ManagedJobScheduleState.ALIVE)
        mock_state.is_batch_job.return_value = False
        mock_state.get_pool_from_job_id.return_value = None
        mock_state.get_task_name.return_value = 'trainer'
        monkeypatch.setattr(jobs_utils, 'managed_job_state', mock_state)
        monkeypatch.setattr(jobs_utils.managed_job_runtime, '_runtimes', [])
        monkeypatch.setattr(jobs_utils.log_lib, 'start_orphan_watchdog',
                            lambda: None)
        mock_logs = MagicMock()
        mock_logs.get_log_reader.return_value = None
        monkeypatch.setattr(jobs_utils, 'logs', mock_logs)
        sleeps = []

        def _sleep(seconds):
            # Before the fix the tail retried the cluster for as long as the
            # job ran; fail instead of hanging.
            sleeps.append(seconds)
            if len(sleeps) > 3:
                raise AssertionError(f'tail did not stop; slept {sleeps}')

        monkeypatch.setattr(jobs_utils.time, 'sleep', _sleep)

    @pytest.mark.parametrize('follow', [False, True])
    def test_prints_saved_log_without_the_cluster(self, monkeypatch, tmp_path,
                                                  capsys, follow):
        log_file = tmp_path / 'trainer.log'
        log_file.write_text(
            f'{jobs_utils.log_lib.LOG_FILE_START_STREAMING_AT}\n'
            'trainer output\n',
            encoding='utf-8')
        self._patch_group(monkeypatch,
                          [managed_job_state.ManagedJobStatus.SUCCEEDED],
                          log_files=[str(log_file)])
        monkeypatch.setattr(
            jobs_utils.global_user_state, 'get_handle_from_cluster_name',
            MagicMock(side_effect=AssertionError('must not tail the cluster')))

        _, code = jobs_utils.stream_logs_by_id(7, follow=follow, task=0)

        out = capsys.readouterr().out
        assert 'trainer output' in out
        assert 'Task trainer(0) finished (status: SUCCEEDED)' in out
        # The job is still running.
        assert 'Job finished' not in out
        assert code == exceptions.JobExitCode.SUCCEEDED

    def test_waits_for_the_saved_log_of_a_just_finished_task(
            self, monkeypatch, tmp_path, capsys):
        # The controller marks the task SUCCEEDED before it records the path
        # of the log it saves, so the first reads find none.
        log_file = tmp_path / 'trainer.log'
        log_file.write_text(
            f'{jobs_utils.log_lib.LOG_FILE_START_STREAMING_AT}\n'
            'trainer output\n',
            encoding='utf-8')
        self._patch_group(monkeypatch,
                          [managed_job_state.ManagedJobStatus.SUCCEEDED],
                          log_files=[None, None, str(log_file)])

        _, code = jobs_utils.stream_logs_by_id(7, follow=False, task=0)

        assert 'trainer output' in capsys.readouterr().out
        assert code == exceptions.JobExitCode.SUCCEEDED

    @pytest.mark.parametrize('task_filter', [0, 'completed'])
    @pytest.mark.parametrize('follow', [False, True])
    @pytest.mark.parametrize('storage', ['local', 'external', 'missing'])
    @pytest.mark.parametrize('task_status',
                             ['SUCCEEDED', 'FAILED', 'CANCELLED'])
    def test_log_sources(self, monkeypatch, tmp_path, capsys, task_filter,
                         follow, storage, task_status):
        status = managed_job_state.ManagedJobStatus
        log_file = tmp_path / 'completed.log'
        log_file.write_text(jobs_utils.log_lib.LOG_FILE_START_STREAMING_AT +
                            '\nCOMPLETED_TASK_MARKER\n')
        task_info = [
            (0, 'completed', status[task_status],
             str(log_file) if storage == 'local' else None, None),
            (1, 'running', status.RUNNING, None, None),
        ]
        state = MagicMock(wraps=managed_job_state)
        state.ManagedJobStatus = status
        state.ManagedJobScheduleState = (
            managed_job_state.ManagedJobScheduleState)
        state.get_num_tasks.return_value = 2
        state.get_status.return_value = status.RUNNING
        state.get_job_status_with_task_id.side_effect = (
            lambda jid, tid: task_info[tid][2])
        state.get_all_task_ids_names_statuses_logs.return_value = task_info
        state.get_submitted_task_ids.return_value = {0, 1}
        state.get_job_schedule_state.return_value = (
            managed_job_state.ManagedJobScheduleState.ALIVE)
        state.get_pool_from_job_id.return_value = None
        state.is_batch_job.return_value = False
        state.get_latest_task_id_status.side_effect = AssertionError(
            'Completed task must replay saved logs without live polling')
        monkeypatch.setattr(jobs_utils, 'managed_job_state', state)
        monkeypatch.setattr(jobs_utils.managed_job_runtime, '_runtimes', [])
        monkeypatch.setattr(jobs_utils.log_lib, 'start_orphan_watchdog',
                            lambda: None)
        reader = MagicMock() if storage == 'external' else None
        if reader is not None:
            reader.read_cluster_job_logs.return_value = 0
        monkeypatch.setattr(jobs_utils.logs, 'get_log_reader', lambda: reader)
        # A SUCCEEDED task whose log was never saved waits out the deadline.
        clock = iter(range(0, 1000, 5))
        monkeypatch.setattr(jobs_utils.time, 'time', lambda: next(clock))
        monkeypatch.setattr(jobs_utils.time, 'sleep', lambda _: None)

        msg, code = jobs_utils.stream_logs_by_id(5,
                                                 follow=follow,
                                                 tail=10,
                                                 task=task_filter)

        output = capsys.readouterr().out
        assert code == exceptions.JobExitCode.from_managed_job_status(
            status[task_status])
        assert 'Job finished' not in output
        if storage == 'local':
            assert 'COMPLETED_TASK_MARKER' in output
        elif storage == 'external':
            reader.read_cluster_job_logs.assert_called_once_with(
                jobs_utils.generate_managed_job_cluster_name('completed', 5),
                None,
                follow=False,
                tail=10)
        else:
            assert 'Task completed(0) of job 5' in msg
            assert task_status in msg

    def test_live_tail_stops_once_the_task_finishes(self, monkeypatch):
        running = managed_job_state.ManagedJobStatus.RUNNING
        # RUNNING when the tail starts, SUCCEEDED once the tail fails.
        self._patch_group(
            monkeypatch,
            [running, running, managed_job_state.ManagedJobStatus.SUCCEEDED])
        monkeypatch.setattr(
            jobs_utils.global_user_state, 'get_handle_from_cluster_name', lambda
            _: MagicMock(spec=jobs_utils.backends.CloudVmRayResourceHandle))
        backend = MagicMock()
        # The cluster is gone, so the tail fails without a job exit code.
        backend.tail_logs.return_value = 255
        monkeypatch.setattr(jobs_utils.backends, 'CloudVmRayBackend',
                            lambda: backend)

        _, code = jobs_utils.stream_logs_by_id(7, follow=False, task=0)

        backend.tail_logs.assert_called_once()
        assert code == exceptions.JobExitCode.SUCCEEDED


class TestFormatJobDetails:
    """Tests for _format_job_details (the 'details' column)."""

    def _details(self,
                 *,
                 schedule_state='ALIVE',
                 failure_reason=None,
                 status='RECOVERING',
                 recovery_reason=None,
                 pending_reason=None,
                 cancel_reason=None,
                 cloud=None):
        job = {
            'schedule_state': schedule_state,
            'failure_reason': failure_reason,
            'status': status,
            'cloud': cloud,
        }
        jobs_utils._format_job_details(job=job,
                                       highest_blocking_priority=0,
                                       recovery_reason=recovery_reason,
                                       pending_reason=pending_reason,
                                       cancel_reason=cancel_reason)
        return job['details']

    def test_cancel_reason_surfaced(self):
        # Who asked for the cancellation shows in the details column verbatim.
        reason = ('Cancellation requested by user alice '
                  '(request ID: 9b6e6396-0000-4000-8000-000000000000)')
        assert self._details(status='CANCELLED',
                             schedule_state='DONE',
                             cancel_reason=reason) == reason

    def test_cancel_reason_takes_precedence_over_stale_failure(self):
        # A job cancelled while recovering keeps the preemption in
        # failure_reason; the cancel is why it ended, so it wins.
        assert self._details(
            status='CANCELLED',
            schedule_state='DONE',
            failure_reason='preempted',
            cancel_reason='Cancellation requested by user alice'
        ) == 'Cancellation requested by user alice'

    def test_cancel_reason_beats_stale_schedule_state(self):
        # A job cancelled while in launch backoff or waiting to launch keeps
        # that schedule state until cleanup marks it DONE; the requester must
        # show through, not the stale scheduling message.
        reason = 'Cancellation requested by user alice'
        for schedule_state in ('ALIVE_BACKOFF', 'ALIVE_WAITING', 'WAITING'):
            assert self._details(status='CANCELLING',
                                 schedule_state=schedule_state,
                                 cancel_reason=reason) == reason
            assert self._details(status='CANCELLING',
                                 schedule_state=schedule_state,
                                 failure_reason='no capacity',
                                 cancel_reason=reason) == reason

    def test_schedule_state_still_shown_without_cancel_reason(self):
        # Unchanged for jobs that are not being cancelled.
        assert self._details(status='PENDING', schedule_state='ALIVE_BACKOFF'
                            ) == 'In backoff, waiting for resources'

    def test_no_cancel_reason_falls_through(self):
        # An unattributed cancel (old controller, internal cancel) keeps the
        # existing behaviour.
        assert self._details(status='CANCELLED',
                             schedule_state='DONE',
                             failure_reason='boom') == 'Failure: boom'
        assert self._details(status='CANCELLED', schedule_state='DONE') is None

    def test_recovery_reason_surfaced(self):
        assert self._details(
            recovery_reason='podX is not ready (OOMKilled (exit code 137))'
        ) == 'Recovering: podX is not ready (OOMKilled (exit code 137))'

    def test_recovery_reason_multiline_collapsed(self):
        # Multi-line pod-termination reasons must render as a single line.
        multiline = ('Cluster is abnormal because head is not ready '
                     '(Terminated unexpectedly.\nLast known state: PodFailed.\n'
                     'Container errors: OOMKilled). Transitioned to INIT.')
        result = self._details(recovery_reason=multiline)
        assert '\n' not in result
        assert result == (
            'Recovering: Cluster is abnormal because head is not ready '
            '(Terminated unexpectedly. Last known state: PodFailed. '
            'Container errors: OOMKilled). Transitioned to INIT.')

    def test_no_recovery_reason_is_none(self):
        assert self._details(recovery_reason=None) is None

    def test_failure_reason_takes_precedence_over_recovery(self):
        # A terminal failure_reason should win over a (stale) recovery reason.
        assert self._details(failure_reason='boom',
                             recovery_reason='ignored') == 'Failure: boom'

    def test_backoff_state_takes_precedence_over_recovery(self):
        assert self._details(
            schedule_state='ALIVE_BACKOFF',
            recovery_reason='ignored') == 'In backoff, waiting for resources'

    def test_recovery_reason_oom_appends_hint_on_kubernetes(self):
        result = self._details(cloud='Kubernetes',
                               recovery_reason='podX OOMKilled (exit code 137)')
        assert result.startswith('Recovering: podX OOMKilled (exit code 137)')
        assert 'resources.memory' in result

    def test_recovery_reason_ephemeral_appends_hint_on_kubernetes(self):
        result = self._details(
            cloud='Kubernetes',
            recovery_reason='Evicted: Pod ephemeral local storage usage '
            'exceeds the total limit of containers 2Gi.')
        assert 'resources.disk_size' in result

    def test_recovery_reason_no_hint_on_non_kubernetes(self):
        # A non-k8s reason containing a matched word ('Insufficient') must not
        # be decorated with a Kubernetes hint.
        result = self._details(cloud='AWS',
                               recovery_reason='Insufficient capacity')
        assert result == 'Recovering: Insufficient capacity'

    def test_recovery_reason_no_hint_when_cloud_unknown(self):
        # No cloud info -> surface the reason without a (possibly wrong) hint.
        result = self._details(recovery_reason='podX OOMKilled (exit code 137)')
        assert result == 'Recovering: podX OOMKilled (exit code 137)'

    def test_pending_reason_surfaced(self):
        # A PENDING reason is surfaced in details when nothing else applies.
        assert self._details(
            schedule_state='INACTIVE',
            status='PENDING',
            pending_reason='Job submitted to queue') == 'Job submitted to queue'

    def test_pending_reason_multiline_collapsed(self):
        result = self._details(schedule_state='INACTIVE',
                               status='PENDING',
                               pending_reason='Rate limited.\nRetrying soon.')
        assert '\n' not in result
        assert result == 'Rate limited. Retrying soon.'

    def test_no_pending_reason_is_none(self):
        assert self._details(schedule_state='INACTIVE',
                             status='PENDING',
                             pending_reason=None) is None

    def test_failure_reason_takes_precedence_over_pending(self):
        assert self._details(status='PENDING',
                             failure_reason='boom',
                             pending_reason='ignored') == 'Failure: boom'

    def test_backoff_state_takes_precedence_over_pending(self):
        # The schedule-state-derived message is more informative than the raw
        # PENDING event reason, so it wins.
        assert self._details(
            schedule_state='ALIVE_BACKOFF',
            status='PENDING',
            pending_reason='ignored') == 'In backoff, waiting for resources'


class TestReadProvisionStatusFromLog:
    """Tests for relaying the provisioning spinner from the controller log."""

    @staticmethod
    def _status_line(control, msg=''):
        from sky.utils import message_utils
        return message_utils.encode_payload(control.encode(msg))

    def test_missing_file_returns_inputs(self, tmp_path):
        path = str(tmp_path / 'missing.log')
        pos, msg = jobs_utils.read_provision_status_from_log(path, 0, 'prev')
        assert pos == 0
        assert msg == 'prev'

    def test_reads_latest_spinner_message_incrementally(self, tmp_path):
        from sky.utils import rich_utils
        path = tmp_path / 'controller.log'
        path.write_text('a plain provisioning log line\n' +
                        self._status_line(rich_utils.Control.INIT, 'Launching'))

        pos, msg = jobs_utils.read_provision_status_from_log(str(path), 0, None)
        assert msg == 'Launching'
        assert pos > 0

        # Append an UPDATE; only the newly appended bytes should be read.
        with open(path, 'a', encoding='utf-8') as f:
            f.write(
                self._status_line(rich_utils.Control.UPDATE,
                                  'Preparing SkyPilot runtime (1/3)'))
        pos2, msg2 = jobs_utils.read_provision_status_from_log(
            str(path), pos, msg)
        assert msg2 == 'Preparing SkyPilot runtime (1/3)'
        assert pos2 > pos

    def test_stop_control_clears_message(self, tmp_path):
        from sky.utils import rich_utils
        path = tmp_path / 'controller.log'
        path.write_text(
            self._status_line(rich_utils.Control.INIT, 'Launching') +
            self._status_line(rich_utils.Control.EXIT))
        _, msg = jobs_utils.read_provision_status_from_log(str(path), 0, None)
        assert msg is None

    def test_partial_trailing_line_is_not_consumed(self, tmp_path):
        from sky.utils import rich_utils
        path = tmp_path / 'controller.log'
        full = self._status_line(rich_utils.Control.INIT, 'Launching')
        # Write a complete payload plus a partial (no trailing newline) one.
        partial = self._status_line(rich_utils.Control.UPDATE,
                                    'half').rstrip('\n')
        path.write_text(full + partial)

        pos, msg = jobs_utils.read_provision_status_from_log(str(path), 0, None)
        assert msg == 'Launching'
        # Complete the partial line; the next read should pick it up.
        with open(path, 'a', encoding='utf-8') as f:
            f.write('\n')
        _, msg2 = jobs_utils.read_provision_status_from_log(str(path), pos, msg)
        assert msg2 == 'half'

    def test_start_does_not_revert_to_stale_message(self, tmp_path):
        from sky.utils import rich_utils
        path = tmp_path / 'controller.log'
        # A nested status enter emits UPDATE(nested) then START(original); the
        # START carries the stale init message, so it must not overwrite the
        # live UPDATE text.
        path.write_text(
            self._status_line(rich_utils.Control.INIT, 'Launching') +
            self._status_line(rich_utils.Control.UPDATE,
                              'Preparing SkyPilot runtime (1/3)') +
            self._status_line(rich_utils.Control.START, 'Launching'))
        _, msg = jobs_utils.read_provision_status_from_log(str(path), 0, None)
        assert msg == 'Preparing SkyPilot runtime (1/3)'

    def test_stop_keeps_message(self, tmp_path):
        from sky.utils import rich_utils
        path = tmp_path / 'controller.log'
        # STOP only pauses the spinner; it must not clear the message.
        path.write_text(
            self._status_line(rich_utils.Control.INIT, 'Launching') +
            self._status_line(rich_utils.Control.STOP))
        _, msg = jobs_utils.read_provision_status_from_log(str(path), 0, None)
        assert msg == 'Launching'

    def test_truncated_log_resets_offset(self, tmp_path):
        from sky.utils import rich_utils
        path = tmp_path / 'controller.log'
        path.write_text(
            self._status_line(rich_utils.Control.INIT, 'Launching') +
            self._status_line(rich_utils.Control.UPDATE, 'Preparing'))
        pos, msg = jobs_utils.read_provision_status_from_log(str(path), 0, None)
        assert msg == 'Preparing'
        assert pos > 0

        # Recreate (truncate) the log; the saved offset now points past EOF.
        path.write_text(self._status_line(rich_utils.Control.INIT, 'Relaunch'))
        _, msg2 = jobs_utils.read_provision_status_from_log(str(path), pos, msg)
        assert msg2 == 'Relaunch'


class TestProvisionStatusHeadline:
    """Tests for extracting the blue headline from a provisioning message."""

    def test_extracts_blue_headline_and_drops_hint(self):
        msg = ('[bold cyan]Preparing SkyPilot runtime (1/3)[/]  '
               '[dim]View logs at: ~/sky_logs/x/provision.log[/]')
        assert (jobs_utils._provision_status_headline(msg) ==
                'Preparing SkyPilot runtime (1/3)')

    def test_headline_without_hint(self):
        msg = '[bold cyan]Launching[/]'
        assert jobs_utils._provision_status_headline(msg) == 'Launching'

    def test_returns_none_when_not_blue(self):
        # No [bold cyan] wrapper: nothing should be displayed.
        assert jobs_utils._provision_status_headline('Launching') is None

    def test_nested_markup_is_preserved(self):
        # Nested markup inside the headline must not be truncated at the first
        # closing tag, and the trailing dim hint is still dropped.
        msg = '[bold cyan]Doing [bold]X[/] now[/]  [dim]hint[/]'
        assert (jobs_utils._provision_status_headline(msg) ==
                'Doing [bold]X[/] now')

    def test_extracts_headline_from_real_spinner_message(self):
        # Regression: real spinner messages append the log hint with raw ANSI
        # (colorama) codes, not rich `[dim]...[/]` markup, so the headline does
        # not end the string. The headline must still be extracted (otherwise
        # the provisioning detail under "Waiting for task to start" vanishes).
        from sky.utils import ux_utils
        msg = ux_utils.spinner_message('Preparing SkyPilot runtime (1/3)',
                                       log_path='~/sky_logs/x/provision.log')
        assert msg != '[bold cyan]Preparing SkyPilot runtime (1/3)[/]'
        assert (jobs_utils._provision_status_headline(msg) ==
                'Preparing SkyPilot runtime (1/3)')

    def test_extracts_headline_with_provision_hint(self):
        # The provision-log hint variant (sky logs --provision <cluster>) also
        # appends an ANSI-colored, bold-wrapped hint after the headline.
        from sky.utils import ux_utils
        msg = ux_utils.spinner_message('Launching', cluster_name='my-cluster')
        assert jobs_utils._provision_status_headline(msg) == 'Launching'


class TestIsRelayedStatusPayloadLine:
    """Tests for hiding relayed rich-status payloads from --controller logs."""

    def test_payload_line_detected(self):
        from sky.utils import message_utils
        from sky.utils import rich_utils
        line = message_utils.encode_payload(
            rich_utils.Control.UPDATE.encode('Preparing'))
        assert jobs_utils._is_relayed_status_payload_line(line) is True

    def test_plain_log_line_not_detected(self):
        assert jobs_utils._is_relayed_status_payload_line(
            'Preparing SkyPilot runtime (1/3)\n') is False


class TestStreamLogsByIdExternalStoreFallback:
    """stream_logs_by_id falls back to the external log reader for terminal jobs.

    The read source is decided per task by the presence of a local log file
    (local_log_file), not by the current logging-agent config: a task with no
    local copy had its logs forwarded to an external store, so we stream them
    back via the registered log reader. A registered reader is the only read-
    side gate -- read-back keeps working even after the logging agent is
    disconnected.
    """

    def _patch_terminal_job(self, monkeypatch, task_info):
        """Stub managed_job_state so stream_logs_by_id hits the terminal branch.

        task_info: list of (task_id, task_name, task_status, log_file,
            logs_cleaned_at) tuples.
        """
        status = managed_job_state.ManagedJobStatus.SUCCEEDED
        mock_state = MagicMock(wraps=managed_job_state)
        mock_state.ManagedJobStatus = managed_job_state.ManagedJobStatus
        mock_state.get_num_tasks.return_value = len(task_info)
        mock_state.get_status.return_value = status
        mock_state.get_all_task_ids_names_statuses_logs.return_value = task_info
        mock_state.get_pool_from_job_id.return_value = None
        monkeypatch.setattr(jobs_utils, 'managed_job_state', mock_state)
        return mock_state

    def _patch_logs(self, monkeypatch, reader):
        mock_logs = MagicMock()
        mock_logs.get_log_reader.return_value = reader
        monkeypatch.setattr(jobs_utils, 'logs', mock_logs)
        return mock_logs

    def test_reads_from_external_store_when_local_file_absent(
            self, monkeypatch):
        # local_log_file is None -> logs went to the external store.
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        fake_reader.read_cluster_job_logs.return_value = 0
        self._patch_logs(monkeypatch, fake_reader)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            lambda name, jid: f'sky-managed-{jid}-{name}')

        _, code = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        fake_reader.read_cluster_job_logs.assert_called_once_with(
            'sky-managed-5-mytask', None, follow=False, tail=0)
        assert code == exceptions.JobExitCode.from_managed_job_status(
            managed_job_state.ManagedJobStatus.SUCCEEDED)

    def test_local_file_takes_precedence_over_reader(self, monkeypatch,
                                                     tmp_path):
        # A local log file exists -> read it, never consult the reader (even
        # when one is registered).
        log_file = tmp_path / 'run.log'
        log_file.write_text('hello\n', encoding='utf-8')
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      str(log_file), None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        self._patch_logs(monkeypatch, fake_reader)

        _, code = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        fake_reader.read_cluster_job_logs.assert_not_called()
        assert code == exceptions.JobExitCode.from_managed_job_status(
            managed_job_state.ManagedJobStatus.SUCCEEDED)

    def test_no_reader_falls_to_terminal_message(self, monkeypatch):
        # No external logging integration (no reader registered) and no local
        # file -> the original terminal-state message, reader never consulted.
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)
        self._patch_logs(monkeypatch, None)

        msg, _ = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        assert 'already in terminal state' in msg

    def test_falls_through_when_reader_returns_none(self, monkeypatch):
        # Reader registered but returns None (logs not in the store, e.g. aged
        # out) -> the external-store fall-through message.
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        fake_reader.read_cluster_job_logs.return_value = None
        fake_reader.read_managed_job_logs.return_value = None
        self._patch_logs(monkeypatch, fake_reader)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            lambda name, jid: f'sky-managed-{jid}-{name}')

        msg, _ = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        fake_reader.read_cluster_job_logs.assert_called_once()
        assert 'external log store' in msg

    def test_managed_job_addressing_fallback(self, monkeypatch):
        # The cluster-addressed read finds nothing (e.g. a runtime whose
        # forwarded records carry the managed-job identity instead of an
        # on-cluster job id); the reader is then consulted by (job_id,
        # task_id) and its success is reported like a streamed log.
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        fake_reader.read_cluster_job_logs.return_value = None
        fake_reader.read_managed_job_logs.return_value = 0
        self._patch_logs(monkeypatch, fake_reader)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            lambda name, jid: f'sky-managed-{jid}-{name}')

        _, code = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        # task_name rides along: a managed job id is unique only within one API
        # server, so a reader needs it to narrow a store shared by several
        # deployments.
        fake_reader.read_managed_job_logs.assert_called_once_with(
            5, 0, task_name='mytask', follow=False, tail=0)
        assert code == exceptions.JobExitCode.from_managed_job_status(
            managed_job_state.ManagedJobStatus.SUCCEEDED)

    def test_managed_job_addressing_not_consulted_on_cluster_hit(
            self, monkeypatch):
        # A successful cluster-addressed read must not trigger a second,
        # managed-job-addressed store query.
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        fake_reader.read_cluster_job_logs.return_value = 0
        self._patch_logs(monkeypatch, fake_reader)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            lambda name, jid: f'sky-managed-{jid}-{name}')

        jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        fake_reader.read_managed_job_logs.assert_not_called()

    def test_reader_exception_is_logged_and_falls_through(self, monkeypatch):
        # A reader error must not crash sky jobs logs; it falls through to the
        # external-store message.
        task_info = [(0, 'mytask', managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        fake_reader.read_cluster_job_logs.side_effect = RuntimeError('boom')
        self._patch_logs(monkeypatch, fake_reader)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            lambda name, jid: f'sky-managed-{jid}-{name}')

        msg, _ = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)

        assert 'external log store' in msg

    def test_none_task_name_does_not_crash(self, monkeypatch):
        # Guard removed: a null task name that breaks cluster-name derivation is
        # caught and logged, not raised.
        task_info = [(0, None, managed_job_state.ManagedJobStatus.SUCCEEDED,
                      None, None)]
        self._patch_terminal_job(monkeypatch, task_info)

        fake_reader = MagicMock()
        self._patch_logs(monkeypatch, fake_reader)

        def _raise_on_none(name, jid):
            if not name:
                raise TypeError('task name is None')
            return f'sky-managed-{jid}-{name}'

        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            _raise_on_none)

        # Should not raise.
        msg, _ = jobs_utils.stream_logs_by_id(5, follow=False, tail=None)
        assert 'external log store' in msg


class TestStreamLogsByIdJobFinishedBetweenChecks:
    """A followed tail prints a job's logs even if it never saw it RUNNING.

    A short job is RUNNING only until the controller's next status check, which
    can come before the tail's next one. The tail then goes from STARTING
    straight to a terminal status without streaming from the cluster, and must
    print the logs the controller persists for the finished job instead.
    """

    def _patch_job(
            self,
            monkeypatch,
            final_status,
            log_files,
            submitted=True,
            batch=False,
            schedule_state=managed_job_state.ManagedJobScheduleState.ALIVE,
            reader=None):
        """Stubs a job that is STARTING on entry and final_status afterwards.

        log_files: what successive reads of the task's local log path return;
            the last one repeats.
        submitted: whether the task began launching (False for a task with
            no run command).
        batch: whether the job is a batch coordinator job.
        schedule_state: the job's schedule state while the tail waits.
        reader: the registered log reader, if any.
        """
        starting = managed_job_state.ManagedJobStatus.STARTING
        statuses = iter([starting])
        mock_state = MagicMock(wraps=managed_job_state)
        mock_state.ManagedJobStatus = managed_job_state.ManagedJobStatus
        mock_state.ManagedJobScheduleState = (
            managed_job_state.ManagedJobScheduleState)
        mock_state.get_job_schedule_state.return_value = schedule_state
        mock_state.get_num_tasks.return_value = 1
        mock_state.get_status.side_effect = (
            lambda _: next(statuses, final_status))
        mock_state.is_batch_job.return_value = batch
        mock_state.get_submitted_task_ids.return_value = ({0} if submitted else
                                                          set())
        mock_state.get_latest_task_id_status.side_effect = [(0, starting),
                                                            (0, final_status)]
        mock_state.get_pool_from_job_id.return_value = None
        mock_state.get_task_name.return_value = 'mytask'
        reads = iter(log_files)
        last = [log_files[-1]]

        def _task_info(_):
            last[0] = next(reads, last[0])
            return [(0, 'mytask', final_status, last[0], None)]

        mock_state.get_all_task_ids_names_statuses_logs.side_effect = _task_info
        monkeypatch.setattr(jobs_utils, 'managed_job_state', mock_state)
        # The cluster is never seen while the job is RUNNING.
        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_handle_from_cluster_name', lambda _: None)
        monkeypatch.setattr(jobs_utils, 'read_provision_status_from_log',
                            lambda path, pos, msg: (pos, msg))
        monkeypatch.setattr(jobs_utils, '_parked_launch_reason',
                            lambda *args: None)
        monkeypatch.setattr(jobs_utils.time, 'sleep', lambda _: None)
        mock_logs = MagicMock()
        mock_logs.get_log_reader.return_value = reader
        monkeypatch.setattr(jobs_utils, 'logs', mock_logs)
        return mock_state

    def test_prints_persisted_logs(self, monkeypatch, tmp_path, capsys):
        log_file = tmp_path / 'run.log'
        log_file.write_text(
            f'{jobs_utils.log_lib.LOG_FILE_START_STREAMING_AT}\njob output\n',
            encoding='utf-8')
        # The controller records the log path only after it marks the job
        # SUCCEEDED, so the first reads find none.
        self._patch_job(monkeypatch,
                        managed_job_state.ManagedJobStatus.SUCCEEDED,
                        [None, None, str(log_file)])

        _, code = jobs_utils.stream_logs_by_id(5, follow=True)

        assert 'job output' in capsys.readouterr().out
        assert code == exceptions.JobExitCode.SUCCEEDED

    def test_waits_for_a_local_copy_with_a_reader_registered(
            self, monkeypatch, tmp_path, capsys):
        # A registered reader does not mean the controller keeps no copy: in
        # a placement without a logging agent it keeps one, and the tail must
        # wait for it rather than ask a store that never got the logs.
        log_file = tmp_path / 'run.log'
        log_file.write_text(
            f'{jobs_utils.log_lib.LOG_FILE_START_STREAMING_AT}\njob output\n',
            encoding='utf-8')
        self._patch_job(monkeypatch,
                        managed_job_state.ManagedJobStatus.SUCCEEDED,
                        [None, None, str(log_file)],
                        reader=MagicMock())

        jobs_utils.stream_logs_by_id(5, follow=True)

        assert 'job output' in capsys.readouterr().out

    def test_stops_waiting_once_the_job_is_done(self, monkeypatch):
        # The controller kept no copy (the logs are in the store) and is done
        # with the job: nothing more will be recorded, so stop waiting.
        mock_state = self._patch_job(
            monkeypatch,
            managed_job_state.ManagedJobStatus.SUCCEEDED, [None],
            schedule_state=managed_job_state.ManagedJobScheduleState.DONE)
        clock = iter(range(0, 1000, 5))
        monkeypatch.setattr(jobs_utils.time, 'time', lambda: next(clock))

        jobs_utils.stream_logs_by_id(5, follow=True)

        # One read in the wait, one in the terminal-job read.
        assert mock_state.get_all_task_ids_names_statuses_logs.call_count == 2
        mock_state.get_job_schedule_state.assert_called_once_with(5)

    def test_no_persisted_logs_to_wait_for(self, monkeypatch, capsys):
        # A job that failed before it ran user code has no logs to wait for.
        mock_state = self._patch_job(
            monkeypatch, managed_job_state.ManagedJobStatus.FAILED_NO_RESOURCE,
            [None])

        jobs_utils.stream_logs_by_id(5, follow=True)

        mock_state.get_all_task_ids_names_statuses_logs.assert_not_called()
        assert 'already in terminal state' not in capsys.readouterr().out

    def test_task_without_run_command_does_not_wait(self, monkeypatch, capsys):
        # A task with no run command is SUCCEEDED without launching a cluster,
        # so it never gets a log path; waiting for one would only delay the
        # launch's exit.
        mock_state = self._patch_job(
            monkeypatch,
            managed_job_state.ManagedJobStatus.SUCCEEDED, [None],
            submitted=False)

        _, code = jobs_utils.stream_logs_by_id(5, follow=True)

        mock_state.get_all_task_ids_names_statuses_logs.assert_not_called()
        assert 'already in terminal state' not in capsys.readouterr().out
        assert code == exceptions.JobExitCode.SUCCEEDED

    def test_batch_job_does_not_wait(self, monkeypatch, capsys):
        # A batch coordinator runs on the controller and keeps no task log.
        mock_state = self._patch_job(
            monkeypatch,
            managed_job_state.ManagedJobStatus.SUCCEEDED, [None],
            batch=True)

        jobs_utils.stream_logs_by_id(5, follow=True)

        mock_state.get_submitted_task_ids.assert_not_called()
        mock_state.get_all_task_ids_names_statuses_logs.assert_not_called()
        assert 'already in terminal state' not in capsys.readouterr().out

    def test_failed_task_without_log_does_not_wait(self, monkeypatch, capsys):
        # The controller records a failed task's log path, if any, before it
        # marks the task failed, so there is nothing to wait for.
        mock_state = self._patch_job(monkeypatch,
                                     managed_job_state.ManagedJobStatus.FAILED,
                                     [None])

        _, code = jobs_utils.stream_logs_by_id(5, follow=True)

        # One read in the wait, one in the terminal-job read.
        assert mock_state.get_all_task_ids_names_statuses_logs.call_count == 2
        assert 'already in terminal state' not in capsys.readouterr().out
        assert code == exceptions.JobExitCode.FAILED

    def test_log_never_persisted_prints_no_warning(self, monkeypatch, capsys):
        # The log path never shows up (e.g. the download failed): the wait
        # gives up and the tail ends as it did before, with no warning.
        self._patch_job(monkeypatch,
                        managed_job_state.ManagedJobStatus.SUCCEEDED, [None])
        clock = iter(range(0, 1000, 5))
        monkeypatch.setattr(jobs_utils.time, 'time', lambda: next(clock))

        _, code = jobs_utils.stream_logs_by_id(5, follow=True)

        assert 'already in terminal state' not in capsys.readouterr().out
        assert code == exceptions.JobExitCode.SUCCEEDED


class TestStreamLogsByIdStoreFollowAcrossTasks:
    """A tail that follows each task from the log store moves on per task."""

    def _patch_job(self, monkeypatch, num_tasks):
        """Stubs a RUNNING job whose tasks finish one per store follow."""
        running = managed_job_state.ManagedJobStatus.RUNNING
        succeeded = managed_job_state.ManagedJobStatus.SUCCEEDED
        latest = {'task_id': 0, 'status': running}
        mock_state = MagicMock(wraps=managed_job_state)
        mock_state.ManagedJobStatus = managed_job_state.ManagedJobStatus
        mock_state.get_num_tasks.return_value = num_tasks
        mock_state.get_status.side_effect = lambda _: latest['status']
        mock_state.get_latest_task_id_status.side_effect = (
            lambda _: (latest['task_id'], latest['status']))
        mock_state.is_batch_job.return_value = False
        mock_state.get_pool_from_job_id.return_value = None
        mock_state.get_task_name.return_value = 'mytask'
        monkeypatch.setattr(jobs_utils, 'managed_job_state', mock_state)
        monkeypatch.setattr(
            jobs_utils.global_user_state, 'get_handle_from_cluster_name', lambda
            _: MagicMock(spec=jobs_utils.backends.CloudVmRayResourceHandle))
        monkeypatch.setattr(jobs_utils, 'read_provision_status_from_log',
                            lambda path, pos, msg: (pos, msg))
        monkeypatch.setattr(jobs_utils.time, 'sleep', lambda _: None)
        followed = []

        def _follow(job_id, task_id, *args):
            del job_id, args
            followed.append(task_id)
            # The task finishes and the controller moves on.
            if task_id < num_tasks - 1:
                latest['task_id'] = task_id + 1
            else:
                latest['status'] = succeeded
            return 100.0

        monkeypatch.setattr(jobs_utils, '_follow_from_log_store', _follow)
        monkeypatch.setattr(jobs_utils, '_wait_for_task_recovery',
                            lambda *args: False)
        display = MagicMock()
        monkeypatch.setattr(jobs_utils.rich_utils, 'safe_status',
                            lambda msg: display)
        return display, followed

    def test_shows_the_next_task_spinner(self, monkeypatch):
        display, followed = self._patch_job(monkeypatch, num_tasks=2)

        _, code = jobs_utils.stream_logs_by_id(5, follow=True)

        assert followed == [0, 1]
        assert code == exceptions.JobExitCode.SUCCEEDED
        calls = [(c[0], c.args) for c in display.mock_calls]
        waiting = ('update', (jobs_utils.ux_utils.spinner_message(
            'Waiting for the next task: 1'),))
        # The display was stopped for the store follow, so it is started
        # again after the update rather than left hidden.
        assert waiting in calls
        assert ('start', ()) in calls[calls.index(waiting):]

    def test_resume_point_is_used_once(self, monkeypatch):
        # After a recovery the next follow resumes from when the task left
        # RUNNING. When that follow falls back to the cluster, a later follow
        # of the same task must not replay the attempt already streamed.
        self._patch_job(monkeypatch, num_tasks=1)
        mock_state = jobs_utils.managed_job_state
        succeeded = managed_job_state.ManagedJobStatus.SUCCEEDED
        results = iter([100.0, None, 300.0])
        recoveries = iter([True, False])
        sinces = []

        def _follow(job_id, task_id, task_name, handle, tail, since):
            del job_id, task_id, task_name, handle, tail
            sinces.append(since)
            result = next(results)
            if result == 300.0:
                mock_state.get_status.side_effect = lambda _: succeeded
                mock_state.get_latest_task_id_status.side_effect = (
                    lambda _: (0, succeeded))
            return result

        monkeypatch.setattr(jobs_utils, '_follow_from_log_store', _follow)
        monkeypatch.setattr(jobs_utils, '_wait_for_task_recovery',
                            lambda *args: next(recoveries))
        monkeypatch.setattr(jobs_utils.managed_job_runtime, 'is_registered',
                            lambda: False)
        backend = MagicMock()
        # Not a known exit code: the cluster tail ended without a result.
        backend.tail_logs.return_value = 1
        monkeypatch.setattr(jobs_utils.backends, 'CloudVmRayBackend',
                            lambda: backend)

        jobs_utils.stream_logs_by_id(5, follow=True)

        assert sinces == [None, 100.0, None]

    def test_last_task_shows_no_next_task_spinner(self, monkeypatch):
        display, followed = self._patch_job(monkeypatch, num_tasks=1)

        jobs_utils.stream_logs_by_id(5, follow=True)

        assert followed == [0]
        updates = [
            c.args[0] for c in display.mock_calls if c[0] == 'update' and c.args
        ]
        assert not any('Waiting for the next task' in u for u in updates)


class TestTryToGetJobEndTime:
    """Tests for try_to_get_job_end_time's best-effort fallback."""

    def _disable_runtime(self, monkeypatch):
        # Skip the managed-job runtime fast path so the test exercises the
        # get_job_timestamp probe.
        monkeypatch.setattr(jobs_utils.managed_job_runtime, 'is_registered',
                            lambda: False)

    def test_returns_timestamp_on_success(self, monkeypatch):
        self._disable_runtime(monkeypatch)
        monkeypatch.setattr(jobs_utils, 'get_job_timestamp',
                            lambda *args, **kwargs: 12345.0)
        assert jobs_utils.try_to_get_job_end_time(MagicMock(), 'cluster',
                                                  1) == 12345.0

    def test_ssh_connection_failure_falls_back(self, monkeypatch):
        self._disable_runtime(monkeypatch)

        def _raise(*args, **kwargs):
            raise exceptions.CommandError(returncode=255,
                                          command='cmd',
                                          error_msg='ssh failed',
                                          detailed_reason='connection refused')

        monkeypatch.setattr(jobs_utils, 'get_job_timestamp', _raise)
        result = jobs_utils.try_to_get_job_end_time(MagicMock(), 'cluster', 1)
        assert isinstance(result, float)
        assert result == pytest.approx(time.time(), abs=5)

    def test_deleted_kubernetes_pod_falls_back(self, monkeypatch):
        # On Kubernetes the pod can be deleted between the job-status check and
        # the end-time fetch, which fails with returncode 1 rather than 255.
        self._disable_runtime(monkeypatch)

        def _raise(*args, **kwargs):
            raise exceptions.CommandError(
                returncode=1,
                command='cmd',
                error_msg='exec failed',
                detailed_reason='Error from server (NotFound): pods '
                '"my-pod" not found')

        monkeypatch.setattr(jobs_utils, 'get_job_timestamp', _raise)
        result = jobs_utils.try_to_get_job_end_time(MagicMock(), 'cluster', 1)
        assert isinstance(result, float)
        assert result == pytest.approx(time.time(), abs=5)

    def test_non_command_error_reraises(self, monkeypatch):
        self._disable_runtime(monkeypatch)

        def _raise(*args, **kwargs):
            raise ValueError('unexpected')

        monkeypatch.setattr(jobs_utils, 'get_job_timestamp', _raise)
        with pytest.raises(ValueError):
            jobs_utils.try_to_get_job_end_time(MagicMock(), 'cluster', 1)


class TestCancelJobsByIdWorkspaceScoping:
    """cancel_jobs_by_id must only cancel jobs in the active workspace.

    Regression guard for the existing workspace isolation on managed-job
    cancel: a non-terminal job whose workspace differs from the caller's
    active workspace must be skipped, not cancelled. Combined with the
    active-workspace write gate on the server, this is what prevents a
    non-member from cancelling another workspace's jobs.
    """

    def _setup(self, monkeypatch, tmp_path, job_workspace, status=None):
        if status is None:
            status = managed_job_state.ManagedJobStatus.RUNNING
        monkeypatch.setattr(managed_job_state, 'get_status',
                            lambda job_id: status)
        monkeypatch.setattr(managed_job_state, 'get_workspace',
                            lambda job_id: job_workspace)
        monkeypatch.setattr(jobs_utils, 'update_managed_jobs_statuses',
                            lambda job_id: None)
        monkeypatch.setattr(managed_job_state, 'is_legacy_controller_process',
                            lambda job_id: False)
        # Track PENDING short-circuit cancellations.
        pending_cancel = MagicMock(return_value=True)
        monkeypatch.setattr(managed_job_state, 'set_pending_cancelled',
                            pending_cancel)
        # Redirect the cancel signal file to a temp dir so the "cancelled"
        # path is hermetic and observable via the file's presence.
        monkeypatch.setattr(managed_job_constants, 'CONSOLIDATED_SIGNAL_PATH',
                            str(tmp_path))
        return pending_cancel

    def test_running_job_in_other_workspace_is_skipped(self, monkeypatch,
                                                       tmp_path):
        self._setup(monkeypatch, tmp_path, job_workspace='ws-b')
        msg = jobs_utils.cancel_jobs_by_id([5], current_workspace='ws-a')
        assert 'not in the active workspace' in msg
        assert "'ws-a'" in msg
        assert 'scheduled to be cancelled' not in msg
        # Revert check: if the workspace skip is removed, the cancel signal
        # would be written for the out-of-workspace job.
        assert not (tmp_path / '5').exists()

    def test_running_job_in_active_workspace_is_cancelled(
            self, monkeypatch, tmp_path):
        # Counterpart: same job, matching workspace -> actually cancelled.
        self._setup(monkeypatch, tmp_path, job_workspace='ws-a')
        msg = jobs_utils.cancel_jobs_by_id([5], current_workspace='ws-a')
        assert 'scheduled to be cancelled' in msg
        assert (tmp_path / '5').exists()

    def test_pending_job_in_other_workspace_is_not_cancelled(
            self, monkeypatch, tmp_path):
        # PENDING jobs must also be workspace-gated: the workspace check runs
        # before the PENDING set_pending_cancelled short-circuit.
        pending_cancel = self._setup(
            monkeypatch,
            tmp_path,
            job_workspace='ws-b',
            status=managed_job_state.ManagedJobStatus.PENDING)
        msg = jobs_utils.cancel_jobs_by_id([5], current_workspace='ws-a')
        assert 'not in the active workspace' in msg
        assert 'scheduled to be cancelled' not in msg
        # Revert check: before moving the workspace check above the PENDING
        # branch, this would have been cancelled via set_pending_cancelled.
        pending_cancel.assert_not_called()

    def test_pending_job_in_active_workspace_is_cancelled(
            self, monkeypatch, tmp_path):
        pending_cancel = self._setup(
            monkeypatch,
            tmp_path,
            job_workspace='ws-a',
            status=managed_job_state.ManagedJobStatus.PENDING)
        msg = jobs_utils.cancel_jobs_by_id([5], current_workspace='ws-a')
        assert 'scheduled to be cancelled' in msg
        pending_cancel.assert_called_once_with(5)

    def test_terminal_job_in_other_workspace_is_denied_not_status_skipped(
            self, monkeypatch, tmp_path):
        # The workspace check is status-independent: even a terminal job in
        # another workspace is reported as out-of-workspace, not silently
        # skipped as "terminal". Guards the check's placement at the top of
        # the loop (before the terminal-status branch).
        self._setup(monkeypatch,
                    tmp_path,
                    job_workspace='ws-b',
                    status=managed_job_state.ManagedJobStatus.SUCCEEDED)
        msg = jobs_utils.cancel_jobs_by_id([5], current_workspace='ws-a')
        assert 'not in the active workspace' in msg
        assert 'terminal' not in msg


class TestParkedLaunchReason:
    """The fallback explanation for a job whose launch parked.

    A parked launch ends its rich status, so the provisioning headline relayed
    into the controller log disappears and `sky jobs launch` is left saying only
    "Waiting for task to start". The parked request still carries the reason.
    """

    def _patch(self,
               monkeypatch,
               *,
               task_name='task',
               requests=None,
               raises=None):
        monkeypatch.setattr(jobs_utils.managed_job_state, 'get_task_name',
                            lambda job_id, task_id: task_name)

        def get_request_tasks(req_filter):
            if raises is not None:
                raise raises
            self.filter = req_filter
            return requests or []

        monkeypatch.setattr(jobs_utils.requests_lib, 'get_request_tasks',
                            get_request_tasks)

    def test_returns_the_parked_requests_message(self, monkeypatch):
        parked = MagicMock()
        parked.status_msg = ('Pending (Queue: q, Position: 0, needs memory) '
                             '(waiting to resume)')
        self._patch(monkeypatch, requests=[parked])

        assert jobs_utils._parked_launch_reason(7, 0) == parked.status_msg
        # Scoped to a parked launch of THIS job's cluster: a WAITING request of
        # another kind, or another job's, must not be shown as this job's
        # reason.
        assert self.filter.status == [
            jobs_utils.requests_lib.RequestStatus.WAITING
        ]
        assert self.filter.include_request_names == ['sky.launch']
        assert self.filter.cluster_names == [
            jobs_utils.generate_managed_job_cluster_name('task', 7)
        ]

    def test_no_parked_request_means_no_reason(self, monkeypatch):
        self._patch(monkeypatch, requests=[])
        assert jobs_utils._parked_launch_reason(7, 0) is None

    def test_empty_message_is_not_reported(self, monkeypatch):
        parked = MagicMock()
        parked.status_msg = ''
        self._patch(monkeypatch, requests=[parked])
        assert jobs_utils._parked_launch_reason(7, 0) is None

    def test_unknown_task_means_no_reason(self, monkeypatch):
        self._patch(monkeypatch, task_name=None)
        assert jobs_utils._parked_launch_reason(7, 0) is None

    def test_lookup_failure_is_swallowed(self, monkeypatch):
        """Log streaming must not break where the request DB is unreadable.

        This runs wherever the log stream runs -- the API server under
        consolidation, the controller host otherwise -- so an unavailable or
        differently-shaped request store has to degrade to today's behavior
        (no appended line), never to an error in the middle of following a job.
        """
        self._patch(monkeypatch, raises=RuntimeError('no requests db here'))
        assert jobs_utils._parked_launch_reason(7, 0) is None


class TestWaitingLineFallback:
    """The detail line shown under "Waiting for task to start"."""

    def test_live_headline_wins(self):
        """A live provisioning headline is shown as before."""
        assert jobs_utils._waiting_line_detail(
            '[bold cyan]Preparing SkyPilot runtime[/]  hint',
            'Pending (Queue: q) (waiting to resume)',
        ) == 'Preparing SkyPilot runtime'

    def test_parked_reason_fills_the_gap(self):
        """With no live status, the parked reason takes its place.

        The headline comes from rich-status payloads relayed into the controller
        log, and parking ends that status -- so without this the line degrades
        to "Waiting for task to start" with nothing after it.
        """
        assert jobs_utils._waiting_line_detail(
            None, 'Pending (Queue: q, Position: 0)'
        ) == 'Pending (Queue: q, Position: 0)'

    def test_a_headline_less_provision_message_still_falls_back(self):
        """A relayed message with no [bold cyan] headline counts as none."""
        assert jobs_utils._waiting_line_detail(
            'no markup here', 'Pending (Queue: q)') == 'Pending (Queue: q)'

    def test_nothing_to_show(self):
        """Neither available renders the plain waiting line."""
        assert jobs_utils._waiting_line_detail(None, None) is None


class TestFieldsForController:
    """Queue fields are trimmed to what a remote controller's skylet knows."""

    _NEW = ['root_job_id', 'parent_job_id', 'parent_task_id']

    def test_new_controller_keeps_everything(self):
        fields = ['job_id', 'status'] + self._NEW
        assert jobs_utils.fields_for_controller(fields, '41') == fields
        assert jobs_utils.fields_for_controller(fields, '57') == fields

    def test_old_controller_loses_the_parent_link_fields(self):
        fields = ['job_id', 'status'] + self._NEW
        assert jobs_utils.fields_for_controller(fields,
                                                '40') == ['job_id', 'status']

    def test_none_fields_and_unknown_versions_pass_through(self):
        assert jobs_utils.fields_for_controller(None, '40') is None
        fields = ['job_id'] + self._NEW
        assert jobs_utils.fields_for_controller(fields, None) == fields
        assert jobs_utils.fields_for_controller(fields, 'dev') == fields

    def test_dynamic_task_index_needs_controller_42(self):
        fields = ['job_id'] + self._NEW + ['dynamic_task_index']
        assert jobs_utils.fields_for_controller(fields, '42') == fields
        assert jobs_utils.fields_for_controller(fields,
                                                '41') == ['job_id'] + self._NEW
        assert jobs_utils.fields_for_controller(fields, '40') == ['job_id']

    def test_version_is_only_asked_for_when_a_gated_field_is_requested(self):
        # The gRPC queue path pays the version round trip only when it must.
        assert not jobs_utils.queue_fields_need_controller_version(None)
        assert not jobs_utils.queue_fields_need_controller_version(
            ['job_id', 'status'])
        assert jobs_utils.queue_fields_need_controller_version(
            ['job_id', 'root_job_id'])


class TestFormatJobTableDynamicMembers:
    """`sky jobs queue` shows jobs launched from a group under that group."""

    @staticmethod
    def _row(job_id,
             task_id=0,
             task_name=None,
             root_job_id=None,
             status='RUNNING',
             is_primary=None,
             job_name=None,
             dynamic_task_index=None):
        return {
            'job_id': job_id,
            'task_id': task_id,
            'task_name': task_name or f'task-{job_id}-{task_id}',
            'job_name': job_name or f'job-{job_id}',
            'workspace': 'default',
            'resources': '1x[CPU:1]',
            'submitted_at': 1_700_000_000.0,
            'end_at': None,
            'job_duration': 10,
            'recovery_count': 0,
            'status': managed_job_state.ManagedJobStatus(status),
            'schedule_state': 'ALIVE',
            'failure_reason': None,
            'details': None,
            'pool': None,
            'is_primary_in_job_group': is_primary,
            'root_job_id': root_job_id,
            'parent_job_id': root_job_id,
            'parent_task_id': None if root_job_id is None else 1,
            'dynamic_task_index': dynamic_task_index,
        }

    @staticmethod
    def _id_task_status(rows):
        # Columns (show_all=False, no user column): ID, TASK, NAME, RESOURCES,
        # SUBMITTED, TOT. DURATION, JOB DURATION, #RECOVERIES, STATUS, ...
        ansi = re.compile(r'\x1b\[[0-9;]*m')
        return [(str(r[0]), str(r[1]), ansi.sub('', str(r[8])).split(' ')[0])
                for r in rows]

    def test_members_render_under_their_group(self):
        rows = [
            # Newest first, as the queue returns them: the members precede
            # their group.
            self._row(58, task_id=1, root_job_id=42),
            self._row(58, task_id=0, root_job_id=42),
            self._row(57, root_job_id=42),
            self._row(42,
                      task_id=1,
                      task_name='watcher',
                      is_primary=False,
                      job_name='rl'),
            self._row(42,
                      task_id=0,
                      task_name='trainer',
                      is_primary=True,
                      job_name='rl'),
            self._row(60),
        ]
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True)
        cells = self._id_task_status(table)
        # Group row, its declared tasks, then the members with their own ids
        # (a multi-task member shows task ids, a single-task one '-'), then
        # the unrelated job on its own.
        assert cells == [
            ('42', '', 'RUNNING'),
            (' ↳', '1', 'RUNNING'),
            (' ↳', '0', 'RUNNING'),
            (' ↳ 58', '1', 'RUNNING'),
            (' ↳ 58', '0', 'RUNNING'),
            (' ↳ 57', '-', 'RUNNING'),
            # The table separates a multi-row job from the next with a blank
            # row.
            ('', '', ''),
            ('60', '-', 'RUNNING'),
        ]

    def test_max_jobs_keeps_whole_trees(self):
        # `sky status` asks for a handful of jobs and `sky jobs queue` for
        # 50, by job; the server page is N trees with every row of each.
        # Group 42 has two tasks and six evals (43-48), all newer than the
        # group so listed first, and 49 is an unrelated newer job. A cut by
        # rows would keep five evals and drop the group's declared-task rows, so
        # the
        # group would render under an eval's name with an eval's status.
        rows = [self._row(49, status='SUCCEEDED')]
        rows += [
            self._row(eval_id, root_job_id=42, job_name=f'eval-{eval_id}')
            for eval_id in range(48, 42, -1)
        ]
        rows += [
            self._row(42,
                      task_id=0,
                      task_name='trainer',
                      is_primary=True,
                      job_name='rl',
                      status='FAILED'),
            self._row(42,
                      task_id=1,
                      task_name='watcher',
                      is_primary=True,
                      job_name='rl'),
        ]
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True,
                                            max_jobs=2)
        # Blank separator rows aside: two jobs, 49, then the whole tree of
        # 42 (declared tasks first, then the members), with the group's status
        # the trainer's.
        cells = [c for c in self._id_task_status(table) if c != ('', '', '')]
        assert cells == [
            ('49', '-', 'SUCCEEDED'),
            ('42', '', 'FAILED'),
            (' ↳', '0', 'FAILED'),
            (' ↳', '1', 'RUNNING'),
        ] + [(f' ↳ {eval_id}', '-', 'RUNNING') for eval_id in range(48, 42, -1)]
        # A budget of one job is just 49; the group is not partially shown.
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True,
                                            max_jobs=1)
        assert self._id_task_status(table) == [('49', '-', 'SUCCEEDED')]

    def test_members_do_not_change_group_status(self):
        rows = [
            self._row(57, root_job_id=42, status='FAILED'),
            self._row(42, task_id=1, task_name='watcher', is_primary=False),
            self._row(42,
                      task_id=0,
                      task_name='trainer',
                      is_primary=True,
                      status='SUCCEEDED'),
        ]
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True)
        group_row = self._id_task_status(table)[0]
        # Primary-driven: the failed member leaves the group SUCCEEDED.
        assert group_row == ('42', '', 'SUCCEEDED')

    def test_single_task_root_keeps_its_row_and_lists_members(self):
        rows = [
            self._row(57, root_job_id=42),
            self._row(42),
        ]
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True)
        # A plain job with a member: its own row as usual, member indented.
        cells = [c for c in self._id_task_status(table) if c != ('', '', '')]
        assert cells == [
            ('42', '-', 'RUNNING'),
            (' ↳ 57', '-', 'RUNNING'),
        ]

    def test_members_with_an_index_read_like_tasks(self):
        # Rows as the query returns them: declared tasks first, then the members
        # by dynamic task index; the table keeps that order.
        rows = [
            self._row(42, task_id=0, task_name='trainer', job_name='rl'),
            self._row(42, task_id=1, task_name='watcher', job_name='rl'),
            self._row(57, root_job_id=42, dynamic_task_index=2),
            self._row(58, task_id=0, root_job_id=42, dynamic_task_index=3),
            self._row(58, task_id=1, root_job_id=42, dynamic_task_index=3),
        ]
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True)
        cells = [c for c in self._id_task_status(table) if c != ('', '', '')]
        # The group's declared tasks are 0 and 1; the dynamic tasks number on as
        # 2 and 3, the multi-task one as <index>.<task id>. No job id shown
        # by default: `sky jobs logs 42 2` / `sky jobs cancel 42 --task 2`
        # address them like the declared tasks.
        assert cells == [
            ('42', '', 'RUNNING'),
            (' ↳', '0', 'RUNNING'),
            (' ↳', '1', 'RUNNING'),
            (' ↳', '2', 'RUNNING'),
            (' ↳', '3.0', 'RUNNING'),
            (' ↳', '3.1', 'RUNNING'),
        ]

    def test_verbose_shows_the_member_s_job_id(self):
        # -v keeps the index in TASK and puts the member's own job id in the
        # ID cell: the SDK, cluster names and controller logs still use it.
        rows = [
            self._row(42, task_id=0, task_name='trainer', job_name='rl'),
            self._row(57, root_job_id=42, dynamic_task_index=1),
        ]
        for row in rows:
            # Columns shown only with -v.
            row.update(start_at=None,
                       cluster_resources='1x[CPU:1]',
                       region='-',
                       zone=None,
                       cloud=None,
                       infra=None)
        table = jobs_utils.format_job_table(rows,
                                            show_all=True,
                                            show_user=False,
                                            return_rows=True)
        id_task = [(str(r[0]), str(r[1])) for r in table if str(r[0]).strip()]
        assert id_task[0][0] == '42'
        assert (' ↳ 57', '1') in id_task

    def test_member_with_unlisted_root_is_its_own_job(self):
        # Root 99 filtered out of this listing (or gone): no dangling group.
        rows = [self._row(70, root_job_id=99)]
        table = jobs_utils.format_job_table(rows,
                                            show_all=False,
                                            show_user=False,
                                            return_rows=True)
        assert self._id_task_status(table) == [('70', '-', 'RUNNING')]
