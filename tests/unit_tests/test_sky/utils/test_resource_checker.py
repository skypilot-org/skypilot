"""Tests for resource checker utilities for active resources protection."""

import contextvars
import random
import threading
import unittest.mock as mock

import pytest

from sky import clouds
from sky import exceptions
from sky import models
from sky.jobs import state as managed_job_state
from sky.utils import common
from sky.utils import resource_checker
from sky.utils import status_lib

# Taken before any fixture clears the registry.
_REGISTERED_AT_IMPORT = set(resource_checker._ACTIVE_RESOURCE_LISTERS)


@pytest.fixture(autouse=True)
def _no_registered_listers():
    """Keep the built-in and plugin listers off the real DBs."""
    with mock.patch.dict(resource_checker._ACTIVE_RESOURCE_LISTERS, clear=True):
        yield


class TestResourceChecker:
    """Test cases for resource checker functionality."""

    @pytest.fixture
    def sample_user(self):
        """Sample user data."""
        return models.User(id='user123', name='alice@company.com')

    @pytest.fixture
    def sample_clusters(self):
        """Sample cluster data."""
        return [{
            'name': 'cluster-1',
            'user_hash': 'user123',
            'workspace': 'default',
            'status': 'UP'
        }, {
            'name': 'cluster-2',
            'user_hash': 'user456',
            'workspace': 'production',
            'status': 'UP'
        }, {
            'name': 'cluster-3',
            'user_hash': 'sa-service123',
            'workspace': 'default',
            'status': 'UP'
        }, {
            'name': 'cluster-4',
            'workspace': 'default',
            'status': 'UP'
        }, {
            'name': 'cluster-5',
            'user_hash': None,
            'workspace': 'default',
            'status': 'UP'
        }, {
            'name': 'cluster-6',
            'user_hash': '',
            'workspace': 'default',
            'status': 'UP'
        }]

    @pytest.fixture
    def sample_managed_jobs(self):
        """Sample managed job data."""
        return [{
            'job_id': 'job-001',
            'user_hash': 'user123',
            'workspace': 'default',
            'status': 'RUNNING'
        }, {
            'job_id': 'job-002',
            'user_hash': 'sa-service123',
            'workspace': 'production',
            'status': 'RUNNING'
        }, {
            'job_id': 'job-003',
            'user_hash': 'user456',
            'workspace': 'default',
            'status': 'SUBMITTED'
        }, {
            'job_id': 'job-004',
            'workspace': 'default',
            'status': 'RUNNING'
        }, {
            'job_id': 'job-005',
            'user_hash': None,
            'workspace': 'default',
            'status': 'RUNNING'
        }, {
            'job_id': 'job-006',
            'user_hash': '',
            'workspace': 'default',
            'status': 'RUNNING'
        }]

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_users_no_resources(
            self, mock_queue, mock_get_clusters):
        """Test resource check passes when user has no active resources."""
        # Setup mocks - no resources
        mock_get_clusters.return_value = []
        mock_queue.return_value = ([], 0, {}, 0, [])

        # Should not raise any exception
        resource_checker.check_no_active_resources_for_users([('user123',
                                                               'delete')])

        # Verify both checks were called
        mock_get_clusters.assert_called_once()
        mock_queue.assert_called_once_with(
            refresh=False,
            skip_finished=True,
            all_users=True,
            fields=['job_id', 'user_hash', 'workspace'])

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_users_with_clusters(
            self, mock_queue, mock_get_clusters, sample_clusters):
        """Test resource check fails when user has active clusters."""
        # Setup mocks - user has clusters
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = ([], 0, {}, 0, [])

        # Should raise ValueError for user with clusters
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([('user123',
                                                                   'delete')])

        error_message = str(exc_info.value)
        assert "Cannot delete user 'user123'" in error_message
        assert "1 active cluster(s): cluster-1" in error_message
        assert "Please terminate these resources first" in error_message

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_users_with_jobs(
            self, mock_queue, mock_get_clusters, sample_managed_jobs):
        """Test resource check fails when user has active managed jobs."""
        # Setup mocks - user has jobs
        mock_get_clusters.return_value = []
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Should raise ValueError for user with jobs
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([('user123',
                                                                   'delete')])

        error_message = str(exc_info.value)
        assert "Cannot delete user 'user123'" in error_message
        assert "1 active managed job(s): job-001" in error_message
        assert "Please terminate these resources first" in error_message

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_user')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_users_with_mixed_resources(
            self, mock_queue, mock_get_user, mock_get_clusters, sample_clusters,
            sample_managed_jobs, sample_user):
        """Test resource check fails when user has both clusters and jobs."""
        # Setup mocks - user has both clusters and jobs
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])
        mock_get_user.return_value = sample_user

        # Should raise ValueError for user with both types of resources
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([('user123',
                                                                   'delete')])

        error_message = str(exc_info.value)
        assert "Cannot delete user 'alice@company.com'" in error_message
        assert "1 active cluster(s): cluster-1" in error_message
        assert "1 active managed job(s): job-001" in error_message
        assert "Please terminate these resources first" in error_message

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_service_account(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        """Test resource check for service account user."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Should raise ValueError for service account with resources
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([
                ('sa-service123', 'delete')
            ])

        error_message = str(exc_info.value)
        assert "Cannot delete user 'sa-service123'" in error_message
        assert "1 active cluster(s): cluster-3" in error_message
        assert "1 active managed job(s): job-002" in error_message

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_multiple_users(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        """Test resource check for multiple users with mixed results."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Should raise ValueError with details for multiple users
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([
                ('user123', 'delete'),
                ('user456', 'delete'),
                ('userclean', 'delete')  # This user has no resources
            ])

        error_message = str(exc_info.value)
        assert "Cannot proceed due to active resources in 2 user(s)" in error_message
        assert "Cannot delete user 'user123'" in error_message
        assert "Cannot delete user 'user456'" in error_message
        # userclean should not appear in errors since it has no resources

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_jobs_controller_down(
            self, mock_queue, mock_get_clusters, sample_clusters):
        """Test resource check when jobs controller is down."""
        # Setup mocks - jobs controller throws ClusterNotUpError
        mock_get_clusters.return_value = sample_clusters
        mock_queue.side_effect = exceptions.ClusterNotUpError(
            "Jobs controller down")

        # Should still check clusters and raise error for those
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([('user123',
                                                                   'delete')])

        error_message = str(exc_info.value)
        assert "Cannot delete user 'user123'" in error_message
        assert "1 active cluster(s): cluster-1" in error_message
        # Should not mention jobs since controller is down

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_for_workspaces(self, mock_queue,
                                                      mock_get_clusters,
                                                      sample_clusters,
                                                      sample_managed_jobs):
        """Test resource check for workspaces."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Should raise ValueError for workspace with resources
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_workspaces([
                ('production', 'delete')
            ])

        error_message = str(exc_info.value)
        assert "Cannot delete workspace 'production'" in error_message
        assert "1 active cluster(s): cluster-2" in error_message
        assert "1 active managed job(s): job-002" in error_message

    @mock.patch('sky.utils.resource_checker.skypilot_config.get_workspace_name',
                lambda workspace_id: {'production': 'prod-ui'}.get(
                    workspace_id, workspace_id))
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_names_the_workspace(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_workspaces([
                ('production', 'delete')
            ])

        # The admin sees the workspace's name, not its id.
        assert "Cannot delete workspace 'prod-ui'" in str(exc_info.value)
        assert "'production'" not in str(exc_info.value)

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_empty_operations(self, mock_queue,
                                                        mock_get_clusters):
        """Test resource check with empty operations list."""
        # Should not make any calls if operations list is empty
        resource_checker.check_no_active_resources_for_users([])
        resource_checker.check_no_active_resources_for_workspaces([])

        # Verify no API calls were made
        mock_get_clusters.assert_not_called()
        mock_queue.assert_not_called()

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_update_operation(self, mock_queue,
                                                        mock_get_clusters,
                                                        sample_clusters):
        """Test resource check for update operations (not just delete)."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = ([], 0, {}, 0, [])

        # Should raise ValueError even for update operations with active resources
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([('user123',
                                                                   'update')])

        error_message = str(exc_info.value)
        assert "Cannot update user 'user123'" in error_message
        assert "1 active cluster(s): cluster-1" in error_message

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_check_no_active_resources_mixed_operations(self, mock_queue,
                                                        mock_get_clusters,
                                                        sample_clusters,
                                                        sample_managed_jobs):
        """Test resource check with mixed update and delete operations."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Should handle mixed operations correctly
        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_no_active_resources_for_users([
                ('user123', 'delete'), ('user456', 'update')
            ])

        error_message = str(exc_info.value)
        assert "Cannot delete user 'user123'" in error_message
        assert "Cannot update user 'user456'" in error_message

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_all_authorized(
            self, mock_get_all_users, mock_queue, mock_get_clusters,
            sample_clusters, sample_managed_jobs):
        """Test when all active resources belong to authorized users."""
        # Setup mocks - filter to only include resources from specified workspaces
        workspace_clusters = [
            c for c in sample_clusters
            if c['workspace'] in ['default', 'production']
        ]
        workspace_jobs = [
            j for j in sample_managed_jobs
            if j['workspace'] in ['default', 'production']
        ]

        mock_get_clusters.return_value = workspace_clusters
        mock_queue.return_value = (workspace_jobs, 0, {}, 0, [])

        # All users who have resources in these workspaces
        authorized_users = ['user123', 'user456', 'sa-service123']
        workspaces = ['default', 'production']

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should return empty results since all resources belong to authorized users
        assert error_summary == ''
        assert missed_users == []

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_unauthorized_users(
            self, mock_get_all_users, mock_queue, mock_get_clusters,
            sample_clusters, sample_managed_jobs):
        """Test when some active resources belong to unauthorized users."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Mock user data for name resolution
        class MockUser:

            def __init__(self, user_id, name):
                self.id = user_id
                self.name = name

        mock_get_all_users.return_value = [
            MockUser('user123', 'alice@company.com'),
            MockUser('user456', 'bob@company.com'),
            MockUser('sa-service123', 'service-account-1')
        ]

        # Only authorize some users, excluding others
        authorized_users = ['user123']  # Missing user456 and sa-service123
        workspaces = ['default', 'production']

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should identify unauthorized resources and users
        assert '2 active cluster(s): cluster-2, cluster-3' in error_summary
        assert '2 active managed job(s): job-002, job-003' in error_summary
        assert 'bob@company.com' in missed_users
        assert 'service-account-1' in missed_users
        assert len(missed_users) == 2

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_no_resources(
            self, mock_get_all_users, mock_queue, mock_get_clusters):
        """Test when there are no active resources in specified workspaces."""
        # Setup mocks - no resources
        mock_get_clusters.return_value = []
        mock_queue.return_value = ([], 0, {}, 0, [])

        authorized_users = ['user123', 'user456']
        workspaces = ['empty-workspace']

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should return empty results
        assert error_summary == ''
        assert missed_users == []

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_clusters_only(
            self, mock_get_all_users, mock_queue, mock_get_clusters,
            sample_clusters):
        """Test when only clusters exist (no managed jobs)."""
        # Setup mocks - only clusters
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = ([], 0, {}, 0, [])

        # Mock user data
        class MockUser:

            def __init__(self, user_id, name):
                self.id = user_id
                self.name = name

        mock_get_all_users.return_value = [
            MockUser('user456', 'bob@company.com')
        ]

        authorized_users = ['user123']  # Missing user456
        workspaces = ['default', 'production']

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should only report cluster issues
        assert '2 active cluster(s): cluster-2, cluster-3' in error_summary
        assert 'managed job' not in error_summary
        assert 'bob@company.com' in missed_users

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_jobs_only(
            self, mock_get_all_users, mock_queue, mock_get_clusters,
            sample_managed_jobs):
        """Test when only managed jobs exist (no clusters)."""
        # Setup mocks - only jobs
        mock_get_clusters.return_value = []
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Mock user data
        class MockUser:

            def __init__(self, user_id, name):
                self.id = user_id
                self.name = name

        mock_get_all_users.return_value = [
            MockUser('sa-service123', 'service-account-1')
        ]

        authorized_users = ['user123']  # Missing sa-service123
        workspaces = ['production']

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should only report job issues
        assert '1 active managed job(s): job-002' in error_summary
        assert 'cluster' not in error_summary
        assert 'service-account-1' in missed_users

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_get_active_resources_for_workspaces_multiple_workspaces(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        """Test getting active resources for multiple workspaces."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        workspaces = ['default', 'production']

        clusters, jobs, _ = resource_checker._get_active_resources_for_workspaces(
            workspaces)

        # Should return all resources from specified workspaces
        assert len(clusters) == 6  # All clusters are in default or production
        assert len(jobs) == 6  # All jobs are in default or production

        # Verify workspace filtering
        for cluster in clusters:
            assert cluster['workspace'] in workspaces
        for job in jobs:
            assert job['workspace'] in workspaces

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_get_active_resources_for_workspaces_single_workspace(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        """Test getting active resources for a single workspace."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        workspaces = ['default']

        clusters, jobs, _ = resource_checker._get_active_resources_for_workspaces(
            workspaces)

        # Should return only resources from default workspace
        expected_clusters = [
            c for c in sample_clusters if c['workspace'] == 'default'
        ]
        expected_jobs = [
            j for j in sample_managed_jobs if j['workspace'] == 'default'
        ]

        assert len(clusters) == len(expected_clusters)
        assert len(jobs) == len(expected_jobs)

        # Verify all returned resources are from default workspace
        for cluster in clusters:
            assert cluster['workspace'] == 'default'
        for job in jobs:
            assert job['workspace'] == 'default'

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_get_active_resources_for_workspaces_empty_list(
            self, mock_queue, mock_get_clusters):
        """Test getting active resources for empty workspace list."""
        # Should return empty lists without making API calls
        clusters, jobs, _ = resource_checker._get_active_resources_for_workspaces(
            [])

        assert clusters == []
        assert jobs == []

        # Verify no API calls were made
        mock_get_clusters.assert_not_called()
        mock_queue.assert_not_called()

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_get_active_resources_for_workspaces_nonexistent_workspace(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        """Test getting active resources for non-existent workspace."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        workspaces = ['nonexistent-workspace']

        clusters, jobs, _ = resource_checker._get_active_resources_for_workspaces(
            workspaces)

        # Should return empty lists since no resources match
        assert clusters == []
        assert jobs == []

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_user_without_name(
            self, mock_get_all_users, mock_queue, mock_get_clusters,
            sample_clusters):
        """Test handling users without names (fallback to user ID)."""
        # Setup mocks - only clusters
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = ([], 0, {}, 0, [])

        # Mock user data with some users having no name
        class MockUser:

            def __init__(self, user_id, name=None):
                self.id = user_id
                self.name = name

        mock_get_all_users.return_value = [
            MockUser('user456', None),  # No name, should fallback to ID
            MockUser('sa-service123', 'service-account-1')
        ]

        authorized_users = ['user123']  # Missing user456 and sa-service123
        workspaces = ['default', 'production']

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should use user ID when name is not available
        assert 'user456' in missed_users  # Fallback to ID
        assert 'service-account-1' in missed_users  # Use name when available

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_get_active_resources_for_workspaces_jobs_controller_down(
            self, mock_queue, mock_get_clusters, sample_clusters):
        """Test handling when jobs controller is down."""
        # Setup mocks - jobs controller throws exception
        mock_get_clusters.return_value = sample_clusters
        mock_queue.side_effect = exceptions.ClusterNotUpError(
            "Jobs controller down")

        workspaces = ['default']

        clusters, jobs, _ = resource_checker._get_active_resources_for_workspaces(
            workspaces)

        # Should still return clusters but empty jobs list
        expected_clusters = [
            c for c in sample_clusters if c['workspace'] == 'default'
        ]
        assert len(clusters) == len(expected_clusters)
        assert jobs == []  # Should be empty due to controller being down

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    def test_get_active_resources_by_names_filter_functionality(
            self, mock_queue, mock_get_clusters, sample_clusters,
            sample_managed_jobs):
        """Test the generic _get_active_resources_by_names function."""
        # Setup mocks
        mock_get_clusters.return_value = sample_clusters
        mock_queue.return_value = (sample_managed_jobs, 0, {}, 0, [])

        # Create a custom filter factory for testing
        def test_filter_factory(resource_names):
            return lambda resource: resource.get('user_hash') in resource_names

        # Test filtering by user IDs
        user_ids = ['user123', 'sa-service123']
        clusters, jobs, _ = resource_checker._get_active_resources_by_names(
            user_ids, test_filter_factory)

        # Should return only resources belonging to specified users
        expected_clusters = [
            c for c in sample_clusters
            if 'user_hash' in c and c['user_hash'] in user_ids
        ]
        expected_jobs = [
            j for j in sample_managed_jobs
            if 'user_hash' in j and j['user_hash'] in user_ids
        ]

        assert len(clusters) == len(expected_clusters)
        assert len(jobs) == len(expected_jobs)

        # Verify filtering worked correctly
        for cluster in clusters:
            assert cluster['user_hash'] in user_ids
        for job in jobs:
            assert job['user_hash'] in user_ids

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_empty_workspaces(
            self, mock_get_all_users, mock_queue, mock_get_clusters):
        """Test with empty workspace list."""
        # Should return empty results without making API calls when workspaces is empty
        authorized_users = ['user123']
        workspaces = []

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        assert error_summary == ''
        assert missed_users == []

        # Verify no API calls were made due to empty workspace list
        mock_get_clusters.assert_not_called()
        mock_queue.assert_not_called()
        mock_get_all_users.assert_not_called()

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    def test_check_users_workspaces_active_resources_mixed_workspace_resources(
            self, mock_get_all_users, mock_queue, mock_get_clusters):
        """Test with resources in both specified and unspecified workspaces."""
        # Create test data with resources in multiple workspaces
        mixed_clusters = [{
            'name': 'cluster-in-target',
            'user_hash': 'user456',
            'workspace': 'target'
        }, {
            'name': 'cluster-in-other',
            'user_hash': 'user456',
            'workspace': 'other'
        }, {
            'name': 'cluster-in-default',
            'user_hash': 'user789',
            'workspace': 'default'
        }]
        mixed_jobs = [{
            'job_id': 'job-in-target',
            'user_hash': 'user456',
            'workspace': 'target'
        }, {
            'job_id': 'job-in-other',
            'user_hash': 'user456',
            'workspace': 'other'
        }]

        mock_get_clusters.return_value = mixed_clusters
        mock_queue.return_value = (mixed_jobs, 0, {}, 0, [])

        # Mock user data
        class MockUser:

            def __init__(self, user_id, name):
                self.id = user_id
                self.name = name

        mock_get_all_users.return_value = [
            MockUser('user456', 'bob@company.com'),
            MockUser('user789', 'charlie@company.com')
        ]

        # Only check specific workspaces
        authorized_users = ['user123']  # user456 and user789 not authorized
        workspaces = ['target', 'default']  # Excludes 'other' workspace

        error_summary, missed_users, _ = resource_checker.check_users_workspaces_active_resources(
            authorized_users, workspaces)

        # Should only report resources from specified workspaces
        assert '2 active cluster(s): cluster-in-target, cluster-in-default' in error_summary
        assert '1 active managed job(s): job-in-target' in error_summary

        # Should not include resources from 'other' workspace
        assert 'cluster-in-other' not in error_summary
        assert 'job-in-other' not in error_summary

        # Should identify both unauthorized users
        assert 'bob@company.com' in missed_users
        assert 'charlie@company.com' in missed_users


class TestRegisteredListers:
    """Listers registered beyond clusters and managed jobs."""

    @pytest.fixture(autouse=True)
    def _no_jobs(self):
        with mock.patch('sky.jobs.server.core.queue_v2',
                        return_value=([], 0, {}, 0, 0)):
            yield

    @staticmethod
    def _register(kind, rows, calls=None):

        def lister(workspace_names, user_hashes):
            if calls is not None:
                calls.append((workspace_names, user_hashes))
            return [
                r for r in rows
                if (workspace_names is None or r['workspace'] in workspace_names
                   ) and (user_hashes is None or r['user_hash'] in user_hashes)
            ]

        resource_checker.register_active_resource_lister(kind, lister)

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_listers_see_the_request_context(self, _):
        # A lister reading config or the user must see the request's, not
        # the thread pool's.
        request_var = contextvars.ContextVar('request_var', default='server')
        seen = []
        resource_checker.register_active_resource_lister(
            'endpoint', lambda workspace_names, user_hashes: seen.append(
                request_var.get()) or [])
        token = request_var.set('request')
        try:
            resource_checker._get_active_resources(['ws-a'])
        finally:
            request_var.reset(token)
        assert seen == ['request']

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_listers_run_concurrently(self, _):
        # Each lister waits for the other: run one after the other, the
        # barrier times out and the check fails.
        barrier = threading.Barrier(2, timeout=5)

        def lister(name):

            def fn(workspace_names, user_hashes):
                del workspace_names, user_hashes
                barrier.wait()
                return [{'name': name, 'workspace': 'ws-a', 'user_hash': 'a'}]

            return fn

        resource_checker.register_active_resource_lister(
            'endpoint', lister('e1'))
        resource_checker.register_active_resource_lister(
            'sandbox', lister('s1'))
        _, _, others = resource_checker._get_active_resources(['ws-a'])
        # Registration order is kept.
        assert [(o['kind'], o['name']) for o in others] == [('endpoint', 'e1'),
                                                            ('sandbox', 's1')]

    @mock.patch('sky.utils.resource_checker.skypilot_config.get_workspace_name',
                side_effect=lambda ws: ws)
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_lister_rows_block_their_workspace_only(self, mock_get_clusters, _):
        calls = []
        self._register('endpoint', [{
            'name': 'e1',
            'workspace': 'ws-a',
            'user_hash': 'alice'
        }], calls)

        with pytest.raises(ValueError) as e:
            resource_checker.check_no_active_resources_for_workspaces([
                ('ws-a', 'delete')
            ])
        assert str(e.value) == (
            "Cannot delete workspace 'ws-a' because it has 1 active "
            'endpoint(s): e1. Please terminate these resources first.')
        # One fetch, scoped to the checked workspace, clusters included.
        assert calls == [(['ws-a'], None)]
        assert mock_get_clusters.call_args.kwargs['workspaces_filter'] == {
            'ws-a'
        }

        resource_checker.check_no_active_resources_for_workspaces([('ws-b',
                                                                    'delete')])

    @mock.patch('sky.utils.resource_checker.skypilot_config.get_workspace_name',
                side_effect=lambda ws: ws)
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    def test_controller_launched_clusters_are_their_own_kind(
            self, mock_get_clusters, _):
        mock_get_clusters.return_value = [
            {
                'name': 'svc-1',
                'workspace': 'ws-a',
                'user_hash': 'alice',
                'is_managed': True
            },
            {
                'name': 'dev',
                'workspace': 'ws-a',
                'user_hash': 'alice',
                'is_managed': False
            },
        ]
        with pytest.raises(ValueError) as e:
            resource_checker.check_no_active_resources_for_workspaces([
                ('ws-a', 'delete')
            ])
        assert ('1 active cluster(s): dev and 1 active service/pool/job '
                'cluster(s): svc-1.') in str(e.value)
        assert 'goes away when its service, pool or managed job' in str(e.value)
        # Managed clusters must be read, not filtered out in SQL.
        assert not mock_get_clusters.call_args.kwargs.get(
            'exclude_managed_clusters')

    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_lister_failure_refuses_the_change(self, _):

        def broken(workspace_names, user_hashes):
            raise RuntimeError('db down')

        resource_checker.register_active_resource_lister('sandbox', broken)
        with pytest.raises(ValueError,
                           match='Could not check for active '
                           r'sandbox\(s\): .*db down'):
            resource_checker.check_no_active_resources_for_workspaces([
                ('ws-a', 'delete')
            ])

    @mock.patch('sky.utils.resource_checker.global_user_state.get_all_users')
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_user_scoped_check_names_the_owner(self, _, mock_get_all_users):
        mock_get_all_users.return_value = [
            models.User(id='bob', name='bob@x'),
            models.User(id='alice', name='alice@x')
        ]
        self._register('sandbox', [{
            'name': 's1',
            'workspace': 'ws-a',
            'user_hash': 'bob'
        }, {
            'name': 's2',
            'workspace': 'ws-a',
            'user_hash': 'alice'
        }])
        summary, names, by_id = (
            resource_checker.check_users_workspaces_active_resources(['alice'],
                                                                     ['ws-a']))
        assert summary == '1 active sandbox(s): s1'
        assert names == ['bob@x'] and by_id == {'bob': 'bob@x'}
        # Everyone who owns something stays allowed: nothing to report.
        assert resource_checker.check_users_workspaces_active_resources(
            ['alice', 'bob'], ['ws-a'])[0] == ''

    @mock.patch('sky.utils.resource_checker.global_user_state.get_user',
                return_value=None)
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_user_delete_sees_lister_rows(self, *_):
        calls = []
        self._register('devspace', [{
            'name': 'd1',
            'workspace': 'ws-a',
            'user_hash': 'bob'
        }], calls)
        with pytest.raises(ValueError, match=r'1 active devspace\(s\): d1'):
            resource_checker.check_no_active_resources_for_users([('bob',
                                                                   'delete')])
        # Every workspace, but only the deleted user's rows.
        assert calls == [(None, ['bob'])]
        resource_checker.check_no_active_resources_for_users([('alice',
                                                               'delete')])

    @mock.patch('sky.utils.resource_checker.global_user_state.get_user',
                return_value=None)
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    def test_user_delete_checks_every_user_in_the_batch(self, mock_get_clusters,
                                                        _):
        mock_get_clusters.return_value = [{
            'name': 'c-carol',
            'workspace': 'ws-a',
            'user_hash': 'carol',
            'is_managed': False
        }]
        # Only the second user owns something.
        self._register('endpoint', [{
            'name': 'e-bob',
            'workspace': 'ws-a',
            'user_hash': 'bob'
        }])
        with pytest.raises(ValueError, match=r'1 active endpoint\(s\): e-bob'):
            resource_checker.check_no_active_resources_for_users([
                ('alice', 'delete'), ('bob', 'delete')
            ])
        snapshot = resource_checker.ResourceSnapshot.fetch_for_users(
            ['alice', 'bob'])
        # The snapshot holds these users' resources only, clusters included.
        assert snapshot.clusters == []
        assert [r['name'] for r in snapshot.others] == ['e-bob']

    def test_names_are_capped_per_kind(self):
        names = [f'n{i}' for i in range(25)]
        assert resource_checker._format_names(names) == (', '.join(names[:10]) +
                                                         ' and 15 more')
        assert resource_checker._format_names(names[:10]) == ', '.join(
            names[:10])

    def test_deferred_snapshot_keeps_failing_after_a_failed_fetch(self):
        with mock.patch(
                'sky.utils.resource_checker.ResourceSnapshot.fetch_for_workspaces',
                side_effect=ValueError(
                    'Could not check for active sandbox(s)')) as mock_fetch:
            snapshot = resource_checker.ResourceSnapshot.deferred_for_workspaces(
                ['ws-a', 'ws-b'])
            for _ in range(2):
                with pytest.raises(ValueError, match='Could not check'):
                    snapshot.for_workspace('ws-b')
            mock_fetch.assert_called_once()

    @mock.patch('sky.utils.resource_checker.skypilot_config.get_workspace_name',
                side_effect=lambda ws: ws)
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters',
                return_value=[])
    def test_demotion_sees_lister_rows(self, *_):
        self._register('endpoint', [{
            'name': 'e1',
            'workspace': 'private-ws',
            'user_hash': 'u1'
        }])
        workspaces = {'private-ws': {'private': True, 'allowed_users': []}}
        with pytest.raises(ValueError, match=r'1 active endpoint\(s\): e1'):
            resource_checker.check_user_role_demotion(
                models.User(id='u1', name='alice'),
                workspaces=workspaces,
                workspaces_allowed_users={'private-ws': set()})
        # Allowed in the workspace: keeps access, nothing to refuse.
        resource_checker.check_user_role_demotion(
            models.User(id='u1', name='alice'),
            workspaces=workspaces,
            workspaces_allowed_users={'private-ws': {'u1'}})

    def test_deferred_snapshot_fetches_once_on_first_use(self):
        with mock.patch(
                'sky.utils.resource_checker._get_active_resources_for_workspaces',
                return_value=([], [], [{
                    'kind': 'volume',
                    'name': 'v',
                    'workspace': 'ws-a'
                }])) as mock_fetch:
            snapshot = resource_checker.ResourceSnapshot.deferred_for_workspaces(
                ['ws-a'])
            mock_fetch.assert_not_called()
            assert snapshot.for_workspace('ws-a')[2][0]['name'] == 'v'
            assert snapshot.others[0]['name'] == 'v'
            mock_fetch.assert_called_once_with(['ws-a'])


class TestBuiltinListers:
    """The volume, service and pool listers OSS registers itself."""

    @mock.patch('sky.utils.resource_checker.global_user_state.get_volume_owners'
               )
    def test_volumes_skip_ephemeral_and_filter_workspaces(self, mock_get):
        mock_get.side_effect = lambda **_: [{
            'name': 'v1',
            'workspace': 'ws-a',
            'user_hash': 'alice',
            'handle': None
        }]
        rows = [{
            'name': 'v1',
            'workspace': 'ws-a',
            'user_hash': 'alice',
            'k8s_contexts': None
        }]
        assert resource_checker._list_volumes(['ws-a'], None) == rows
        mock_get.assert_called_once_with(is_ephemeral=False,
                                         workspaces_filter={'ws-a'},
                                         with_handle=True)
        assert resource_checker._list_volumes(['ws-a'], ['bob']) == []
        assert resource_checker._list_volumes(['ws-a'], ['alice']) == rows

    @mock.patch('sky.utils.resource_checker.global_user_state.get_volume_owners'
               )
    def test_volumes_carry_their_k8s_context(self, mock_get):
        mock_get.return_value = [
            {
                'name': 'on-k8s',
                'handle': mock.Mock(cloud='kubernetes', region='ctx-a')
            },
            {
                'name': 'on-runpod',
                'handle': mock.Mock(cloud='runpod', region='us')
            },
            # get_volume_owners returns None for a handle it cannot unpickle.
            {
                'name': 'corrupt',
                'handle': None
            },
        ]
        volumes = resource_checker._list_volumes(None, None)
        assert {v['name']: v['k8s_contexts'] for v in volumes} == {
            'on-k8s': ['ctx-a'],
            'on-runpod': [],
            'corrupt': None,
        }
        assert all('handle' not in v for v in volumes)

    @pytest.mark.parametrize('pool', [False, True])
    @mock.patch(
        'sky.utils.resource_checker.serve_state.get_live_services_in_workspaces'
    )
    @mock.patch('sky.utils.resource_checker.serve_utils.is_consolidation_mode')
    def test_services_read_only_from_a_local_serve_db(self, mock_consolidated,
                                                      mock_get, pool):
        mock_get.return_value = [{
            'name': 'svc',
            'pool': False,
            'workspace': 'ws-a',
            'user_hash': 'a'
        }, {
            'name': 'pl',
            'pool': True,
            'workspace': 'ws-a',
            'user_hash': 'a'
        }]
        lister = resource_checker._service_lister(pool=pool)

        mock_consolidated.return_value = False
        assert lister(['ws-a'], None) == []
        mock_get.assert_not_called()

        mock_consolidated.return_value = True
        assert [s['name'] for s in lister(['ws-a'], None)
               ] == (['pl'] if pool else ['svc'])
        mock_get.assert_called_once_with({'ws-a'})
        assert lister(['ws-a'], ['bob']) == []
        assert len(lister(['ws-a'], ['a'])) == 1
        mock_consolidated.assert_called_with(pool=pool)
        # The service's own entry is the contexts its task is pinned to.
        with mock.patch.object(resource_checker,
                               '_service_k8s_contexts',
                               return_value=['ctx-b']) as mock_pinned:
            assert lister(['ws-a'], None)[0]['k8s_contexts'] == ['ctx-b']
        mock_pinned.assert_called_with('pl' if pool else 'svc')

    def test_builtins_are_registered(self):
        assert {'volume', 'service', 'pool'} <= _REGISTERED_AT_IMPORT


def _handle(cloud, region):
    return mock.Mock(launched_resources=mock.Mock(cloud=cloud, region=region))


_UNPINNED_TASK = 'resources:\n  cpus: 1\nrun: echo\n'


class TestK8sPlacement:
    """Which Kubernetes contexts a row occupies, for narrowing
    kubernetes.allowed_contexts."""

    @pytest.mark.parametrize(
        'cluster, jobs_consolidated, serve_consolidated, expected',
        [
            ({
                'name': 'c',
                'handle': _handle(clouds.Kubernetes(), 'ctx-a')
            }, True, True, ['ctx-a']),
            # SSH node pools are governed by ssh.allowed_node_pools.
            ({
                'name': 'c',
                'handle': _handle(clouds.SSH(), 'ssh-pool')
            }, True, True, []),
            ({
                'name': 'c',
                'handle': _handle(clouds.AWS(), 'us-east-1')
            }, True, True, []),
            ({
                'name': 'c',
                'handle': None
            }, True, True, None),
            # May be failing over with the old allowed_contexts.
            ({
                'name': 'c',
                'status': status_lib.ClusterStatus.INIT,
                'handle': _handle(clouds.Kubernetes(), 'ctx-a')
            }, True, True, None),
            ({
                'name': 'c',
                'status': status_lib.ClusterStatus.STOPPED,
                'handle': _handle(clouds.Kubernetes(), 'ctx-a')
            }, True, True, ['ctx-a']),
            # A dedicated controller replays the submit-time config.
            ({
                'name': f'{common.JOB_CONTROLLER_PREFIX}x',
                'handle': _handle(clouds.Kubernetes(), 'ctx-a')
            }, False, True, None),
            ({
                'name': f'{common.SKY_SERVE_CONTROLLER_PREFIX}x',
                'handle': _handle(clouds.Kubernetes(), 'ctx-a')
            }, True, False, None),
            # A leftover row from before switching to consolidation is placed
            # like any cluster.
            ({
                'name': f'{common.JOB_CONTROLLER_PREFIX}x',
                'handle': _handle(clouds.Kubernetes(), 'ctx-a')
            }, True, False, ['ctx-a']),
        ])
    def test_cluster(self, cluster, jobs_consolidated, serve_consolidated,
                     expected):
        with mock.patch(
                'sky.utils.resource_checker.controller_utils.'
                'effective_jobs_consolidation_mode',
                return_value=jobs_consolidated), mock.patch(
                    'sky.utils.resource_checker.serve_utils.'
                    'is_consolidation_mode',
                    return_value=serve_consolidated):
            assert resource_checker._cluster_k8s_contexts(cluster) == expected

    @pytest.mark.parametrize(
        'job, consolidated, expected',
        [
            ({
                'status': 'PENDING',
                'job_id': 1,
            }, True, []),
            ({
                'status': 'RUNNING',
                'job_id': 1,
                'cloud': 'Kubernetes',
                'region': 'ctx-a'
            }, True, ['ctx-a']),
            ({
                'status': 'CANCELLING',
                'cloud': 'Kubernetes',
                'region': 'ctx-a'
            }, True, ['ctx-a']),
            ({
                'status': 'RUNNING',
                'job_id': 1,
                'cloud': 'AWS',
                'region': 'us-east-1'
            }, True, []),
            ({
                'status': 'RUNNING',
                'job_id': 1,
                'cloud': 'SSH',
                'region': 'ssh-pool'
            }, True, []),
            ({
                'status': 'RUNNING',
                'cloud': '-',
                'region': '-'
            }, True, None),
            ({
                'status': 'RUNNING'
            }, True, None),
            # A launch may be in flight with the old allowed_contexts.
            ({
                'status': 'STARTING',
                'cloud': 'Kubernetes',
                'region': 'ctx-a'
            }, True, None),
            ({
                'status': 'RECOVERING',
                'cloud': 'Kubernetes',
                'region': 'ctx-a'
            }, True, None),
            ({
                'status': 'SUBMITTED'
            }, True, None),
            # A status added later fails closed.
            ({
                'status': 'SOME_NEW_STATUS',
                'cloud': 'Kubernetes',
                'region': 'ctx-a'
            }, True, None),
            # A finished task of a multi-task job holds no cluster.
            ({
                'status': 'SUCCEEDED',
                'cloud': 'Kubernetes',
                'region': 'ctx-b'
            }, True, []),
            ({
                'status': 'FAILED_SETUP'
            }, True, []),
            ({
                'status': 'CANCELLED'
            }, False, []),
            # A dedicated controller replays the submit-time config.
            ({
                'status': 'PENDING'
            }, False, None),
            ({
                'status': 'RUNNING',
                'cloud': 'Kubernetes',
                'region': 'ctx-a'
            }, False, None),
        ])
    def test_job(self, job, consolidated, expected):
        assert resource_checker._job_k8s_contexts(
            job, consolidated, {1: _UNPINNED_TASK}) == expected

    @pytest.mark.parametrize(
        'dag_yaml, task_id, expected',
        [
            (_UNPINNED_TASK, 0, []),
            ('resources:\n  infra: k8s/ctx-b\nrun: echo\n', 0, ['ctx-b']),
            ('resources:\n  any_of:\n    - infra: k8s/ctx-a\n'
             '    - infra: k8s/ctx-b\nrun: echo\n', 0, ['ctx-a', 'ctx-b']),
            # One option can go elsewhere.
            ('resources:\n  any_of:\n    - infra: k8s/ctx-b\n'
             '    - infra: aws\nrun: echo\n', 0, []),
            # All on Kubernetes: the optimizer refuses the launch when any
            # named context is disallowed, so the unpinned option is no way
            # out.
            ('resources:\n  any_of:\n    - infra: k8s/ctx-b\n'
             '    - infra: k8s\nrun: echo\n', 0, ['ctx-b']),
            # SSH node pools are not Kubernetes contexts here.
            ('resources:\n  any_of:\n    - infra: ssh/pool\n'
             '    - infra: k8s/ctx-b\nrun: echo\n', 0, ['ctx-b']),
            ('resources:\n  infra: k8s\nrun: echo\n', 0, []),
            # A later task of a pipeline.
            ('name: p\n---\nname: t1\nresources:\n  infra: k8s/ctx-a\n'
             'run: a\n---\nname: t2\nresources:\n  infra: k8s/ctx-b\n'
             'run: b\n', 1, ['ctx-b']),
            # A job group, loaded as the controller loads it.
            ('name: g\nexecution: parallel\n---\nname: a\nresources:\n'
             '  infra: k8s/ctx-a\nrun: a\n---\nname: b\nresources:\n'
             '  infra: k8s/ctx-b\nrun: b\n', 1, ['ctx-b']),
            ('resources: [\n', 0, None),
            (None, 0, None),
        ])
    def test_pending_job_is_limited_to_its_pinned_contexts(
            self, dag_yaml, task_id, expected):
        job = {'status': 'PENDING', 'job_id': 7, 'task_id': task_id}
        with mock.patch.object(resource_checker.managed_job_state,
                               'get_job_file_contents',
                               return_value={'dag_yaml_content': dag_yaml
                                            }) as mock_get:
            dag_yamls = {}
            assert resource_checker._job_k8s_contexts(job, True,
                                                      dag_yamls) == expected
            # Read once per job, shared by its tasks.
            resource_checker._job_k8s_contexts(job, True, dag_yamls)
        mock_get.assert_called_once_with(7)

    @pytest.mark.parametrize(
        'job, dag_yaml, expected',
        [
            # Recovery relaunches the whole task, which needs ctx-b allowed
            # even while it runs on ctx-a.
            ({
                'status': 'RUNNING'
            }, 'resources:\n  any_of:\n    - infra: k8s/ctx-a\n'
             '    - infra: k8s/ctx-b\nrun: echo\n', ['ctx-a', 'ctx-b']),
            ({
                'status': 'RUNNING'
            }, _UNPINNED_TASK, ['ctx-a']),
            ({
                'status': 'RUNNING'
            }, 'resources: [\n', None),
            ({
                'status': 'RUNNING'
            }, None, None),
        ])
    def test_running_job_needs_what_its_recovery_needs(self, job, dag_yaml,
                                                       expected):
        job = dict(job, job_id=7, cloud='Kubernetes', region='ctx-a')
        with mock.patch.object(resource_checker.managed_job_state,
                               'get_job_file_contents',
                               return_value={'dag_yaml_content': dag_yaml}):
            assert resource_checker._job_k8s_contexts(job, True, {}) == expected

    @pytest.mark.parametrize('job', [
        {
            'status': 'RUNNING',
            'pool': 'p'
        },
        {
            'status': 'CANCELLING'
        },
        {
            'status': 'WINDING_DOWN'
        },
    ])
    def test_job_that_does_not_relaunch_needs_only_its_placement(self, job):
        job = dict(job, job_id=7, cloud='Kubernetes', region='ctx-a')
        with mock.patch.object(resource_checker.managed_job_state,
                               'get_job_file_contents') as mock_get:
            assert resource_checker._job_k8s_contexts(job, True,
                                                      {}) == ['ctx-a']
        mock_get.assert_not_called()

    def test_job_file_on_disk_is_read_like_the_controller(self, tmp_path):
        path = tmp_path / 'dag.yaml'
        path.write_text('resources:\n  infra: k8s/ctx-b\nrun: echo\n')
        job = {'status': 'PENDING', 'job_id': 7}
        with mock.patch.object(resource_checker.managed_job_state,
                               'get_job_file_contents',
                               return_value={
                                   'dag_yaml_content': None,
                                   'dag_yaml_path': str(path)
                               }):
            assert resource_checker._job_k8s_contexts(job, True,
                                                      {}) == ['ctx-b']

    def test_job_file_read_error_is_unknown(self):
        job = {'status': 'PENDING', 'job_id': 7}
        with mock.patch.object(resource_checker.managed_job_state,
                               'get_job_file_contents',
                               side_effect=RuntimeError('db down')):
            assert resource_checker._job_k8s_contexts(job, True, {}) is None

    def test_pending_job_on_a_pool_runs_on_its_workers(self):
        job = {'status': 'PENDING', 'job_id': 7, 'pool': 'p'}
        assert resource_checker._job_k8s_contexts(job, True, {}) == []

    @pytest.mark.parametrize('yaml_content, expected', [
        (_UNPINNED_TASK, []),
        ('service:\n  readiness_probe: /\nresources:\n'
         '  infra: k8s/ctx-b\nrun: echo\n', ['ctx-b']),
        ('service:\n  readiness_probe: /\nresources:\n  any_of:\n'
         '    - infra: k8s/ctx-b\n    - infra: k8s\nrun: echo\n', ['ctx-b']),
        ('resources: [\n', None),
        (None, None),
    ])
    def test_service_is_limited_to_its_pinned_contexts(self, yaml_content,
                                                       expected):
        with mock.patch.object(resource_checker.serve_state,
                               'get_latest_version',
                               return_value=3), \
                mock.patch.object(resource_checker.serve_state,
                                  'get_yaml_content',
                                  return_value=yaml_content) as mock_get:
            assert resource_checker._service_k8s_contexts('svc') == expected
        mock_get.assert_called_once_with('svc', 3)

    def test_job_status_enum(self):
        job = {
            'status': managed_job_state.ManagedJobStatus.RUNNING,
            'job_id': 1,
            'cloud': 'Kubernetes',
            'region': 'ctx-a'
        }
        assert resource_checker._job_k8s_contexts(
            job, True, {1: _UNPINNED_TASK}) == ['ctx-a']

    @pytest.mark.parametrize('workspace_names, placement', [(['ws-a'], True),
                                                            (None, False)])
    @mock.patch(
        'sky.utils.resource_checker.controller_utils.effective_jobs_consolidation_mode',
        return_value=True)
    @mock.patch('sky.utils.resource_checker.global_user_state.get_clusters')
    @mock.patch('sky.jobs.server.core.queue_v2')
    @mock.patch(
        'sky.utils.resource_checker.managed_job_state.get_job_file_contents',
        return_value={'dag_yaml_content': _UNPINNED_TASK})
    def test_only_workspace_fetches_read_placement(self, mock_get_file,
                                                   mock_queue,
                                                   mock_get_clusters, _,
                                                   workspace_names, placement):
        mock_get_clusters.return_value = [{
            'name': 'c',
            'workspace': 'ws-a',
            'user_hash': 'a',
            'handle': _handle(clouds.Kubernetes(), 'ctx-a'),
        }, {
            'name': 'replica',
            'workspace': 'ws-a',
            'user_hash': 'a',
            'is_managed': True,
            'handle': _handle(clouds.Kubernetes(), 'ctx-b'),
        }]
        mock_queue.return_value = ([{
            'job_id': 1,
            'workspace': 'ws-a',
            'user_hash': 'a',
            'status': 'RUNNING',
            'cloud': 'Kubernetes',
            'region': 'ctx-a'
        }, {
            'job_id': 2,
            'workspace': 'ws-other',
            'user_hash': 'a',
            'status': 'RUNNING',
            'cloud': 'Kubernetes',
            'region': 'ctx-b'
        }], 0, {}, 0, [])

        clusters, jobs, others = resource_checker._get_active_resources(
            workspace_names, None if workspace_names else ['a'])

        fields = mock_queue.call_args.kwargs['fields']
        assert ({'status', 'cloud', 'region'} <= set(fields)) == placement
        if placement:
            assert clusters[0]['k8s_contexts'] == ['ctx-a']
            assert jobs[0]['k8s_contexts'] == ['ctx-a']
            assert others[0]['k8s_contexts'] == ['ctx-b']
            # Another workspace's job file is never read.
            mock_get_file.assert_called_once_with(1)
        else:
            assert 'k8s_contexts' not in clusters[0]
            assert 'k8s_contexts' not in jobs[0]


def _row(name, contexts, **extra):
    row = {'name': name, 'workspace': 'ws', 'user_hash': 'a', **extra}
    if contexts != 'absent':
        row['k8s_contexts'] = contexts
    return row


@mock.patch('sky.utils.resource_checker.skypilot_config.get_workspace_name',
            side_effect=lambda ws: ws)
class TestCheckOutsideK8sContexts:

    def test_names_only_what_is_outside(self, _):
        snapshot = resource_checker.ResourceSnapshot(
            [
                _row('train-a', ['ctx-a']),
                _row('train-b', ['ctx-b']),
                _row('aws', [])
            ],
            [_row('7', ['ctx-a'], job_id=7),
             _row('9', ['ctx-c'], job_id=9)],
            [
                _row('dev-1', 'absent', kind='devspace'),
                _row('vol', ['ctx-a'], kind='volume')
            ],
        )
        with pytest.raises(ValueError) as e:
            resource_checker.check_no_active_resources_outside_k8s_contexts(
                'ws', ['ctx-a'], resources=snapshot)
        message = str(e.value)
        assert ("1 active cluster(s): train-b and 1 active managed job(s): 9 "
                "on context(s) 'ctx-b', 'ctx-c'") in message
        assert '1 active devspace(s): dev-1 whose Kubernetes context' in message
        for kept in ('train-a', 'aws', ': 7', 'vol'):
            assert kept not in message

    def test_passes_when_everything_stays_allowed(self, _):
        snapshot = resource_checker.ResourceSnapshot(
            [_row('train-a', ['ctx-a']),
             _row('aws', [])], [_row('1', [], job_id=1)],
            [_row('svc', [], kind='service')])
        resource_checker.check_no_active_resources_outside_k8s_contexts(
            'ws', ['ctx-a'], resources=snapshot)
        # Other workspaces do not count.
        other = resource_checker.ResourceSnapshot(
            [dict(_row('x', ['ctx-b']), workspace='other')], [])
        resource_checker.check_no_active_resources_outside_k8s_contexts(
            'ws', ['ctx-a'], resources=other)

    def test_empty_list_blocks_every_k8s_resource(self, _):
        snapshot = resource_checker.ResourceSnapshot(
            [_row('k8s', ['ctx-a']), _row('aws', [])], [])
        with pytest.raises(ValueError, match='k8s') as e:
            resource_checker.check_no_active_resources_outside_k8s_contexts(
                'ws', [], resources=snapshot)
        assert 'aws' not in str(e.value)

    def test_controller_launched_hint(self, _):
        snapshot = resource_checker.ResourceSnapshot([], [], [
            _row('replica-1', ['ctx-b'],
                 kind=resource_checker._CONTROLLER_LAUNCHED_CLUSTER)
        ])
        with pytest.raises(ValueError,
                           match='goes away when its service, pool or'):
            resource_checker.check_no_active_resources_outside_k8s_contexts(
                'ws', ['ctx-a'], resources=snapshot)

    def test_blocks_iff_something_is_outside_or_unknown(self, _):
        rng = random.Random(0)
        choices = [[], ['a'], ['b'], ['a', 'b'], ['c'], None, 'absent']
        for _ in range(300):
            rows = [[
                _row(f'r{i}-{j}',
                     rng.choice(choices),
                     job_id=j,
                     kind='volume',
                     workspace=rng.choice(['ws', 'other']))
                for j in range(rng.randint(0, 3))
            ]
                    for i in range(3)]
            allowed = rng.sample(['a', 'b', 'c'], rng.randint(0, 3))
            expect_block = any(r['workspace'] == 'ws' and
                               (r.get('k8s_contexts') is None or
                                not set(r['k8s_contexts']) <= set(allowed))
                               for group in rows
                               for r in group)
            snapshot = resource_checker.ResourceSnapshot(*rows)
            try:
                resource_checker.check_no_active_resources_outside_k8s_contexts(
                    'ws', allowed, resources=snapshot)
                blocked = False
            except ValueError:
                blocked = True
            assert blocked == expect_block, (rows, allowed)
