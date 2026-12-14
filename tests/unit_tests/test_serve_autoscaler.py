"""Unit tests for sky.serve.autoscalers."""
import unittest
from unittest import mock

import pytest

from sky.serve import autoscalers
from sky.serve import replica_managers
from sky.serve import serve_state
from sky.serve import serve_utils
from sky.serve import service_spec


class TestSelectNonterminalReplicasToScaleDown(unittest.TestCase):
    """Test cases for _select_nonterminal_replicas_to_scale_down."""

    def setUp(self):
        """Set up test fixtures."""
        self.service_name = 'test-service'

        # Create mock ReplicaInfo objects
        self.replica1 = mock.Mock(spec=replica_managers.ReplicaInfo)
        self.replica1.replica_id = 1
        self.replica1.cluster_name = 'test-cluster-1'
        self.replica1.version = 1
        self.replica1.status = serve_state.ReplicaStatus.READY

        self.replica2 = mock.Mock(spec=replica_managers.ReplicaInfo)
        self.replica2.replica_id = 2
        self.replica2.cluster_name = 'test-cluster-2'
        self.replica2.version = 1
        self.replica2.status = serve_state.ReplicaStatus.READY

        self.replica3 = mock.Mock(spec=replica_managers.ReplicaInfo)
        self.replica3.replica_id = 3
        self.replica3.cluster_name = 'test-cluster-3'
        self.replica3.version = 1
        self.replica3.status = serve_state.ReplicaStatus.READY

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    def test_select_replicas_with_job_counts(self, mock_get_counts):
        """Test that replicas with fewer jobs are selected first."""

        # Mock job counts: replica1 has 2 jobs, replica2 has 0 jobs,
        # replica3 has 1 job
        mock_get_counts.return_value = {
            'test-cluster-1': 2,
            'test-cluster-3': 1,
            # test-cluster-2 absent means 0 jobs
        }

        replica_infos = [self.replica1, self.replica2, self.replica3]

        # Select 2 replicas to scale down
        result = autoscalers._select_nonterminal_replicas_to_scale_down(
            2, replica_infos, self.service_name)

        # Should select replica2 (0 jobs) and replica3 (1 job) first
        # Order should be: replica2 (0 jobs), replica3 (1 job), replica1
        # (2 jobs). Since we're selecting 2, we should get [2, 3]
        self.assertEqual(len(result), 2)
        self.assertEqual(result, [2, 3])

        # Verify the function was called once with the service name
        mock_get_counts.assert_called_once_with(self.service_name)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    def test_select_replicas_with_same_job_counts(self, mock_get_counts):
        """Test that when job counts are equal, other sorting criteria apply."""
        # All replicas have the same number of jobs
        mock_get_counts.return_value = {
            'test-cluster-1': 1,
            'test-cluster-2': 1,
            'test-cluster-3': 1,
        }

        replica_infos = [self.replica1, self.replica2, self.replica3]

        # Select 2 replicas to scale down
        result = autoscalers._select_nonterminal_replicas_to_scale_down(
            2, replica_infos, self.service_name)

        # When job counts are equal, should fall back to replica_id
        # descending order. So replica3 (id=3) and replica2 (id=2)
        # should be selected.
        self.assertEqual(len(result), 2)
        self.assertEqual(result, [3, 2])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    def test_select_replicas_with_status_priority(self, mock_get_counts):
        """Test that status priority is still respected."""
        # Create replicas with different statuses
        replica_provisioning = mock.Mock(spec=replica_managers.ReplicaInfo)
        replica_provisioning.replica_id = 1
        replica_provisioning.cluster_name = 'test-cluster-1'
        replica_provisioning.version = 1
        replica_provisioning.status = serve_state.ReplicaStatus.PROVISIONING

        replica_ready = mock.Mock(spec=replica_managers.ReplicaInfo)
        replica_ready.replica_id = 2
        replica_ready.cluster_name = 'test-cluster-2'
        replica_ready.version = 1
        replica_ready.status = serve_state.ReplicaStatus.READY

        # PROVISIONING replica has more jobs, but should still be selected
        # first
        mock_get_counts.return_value = {
            'test-cluster-1': 3,
            'test-cluster-2': 1,
        }

        replica_infos = [replica_provisioning, replica_ready]

        # Select 1 replica to scale down
        result = autoscalers._select_nonterminal_replicas_to_scale_down(
            1, replica_infos, self.service_name)

        # Should select PROVISIONING replica first despite having more jobs
        self.assertEqual(len(result), 1)
        self.assertEqual(result, [1])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    def test_select_replicas_with_version_priority(self, mock_get_counts):
        """Test that version priority is still respected."""
        # Create replicas with different versions
        replica_old = mock.Mock(spec=replica_managers.ReplicaInfo)
        replica_old.replica_id = 1
        replica_old.cluster_name = 'test-cluster-1'
        replica_old.version = 1
        replica_old.status = serve_state.ReplicaStatus.READY

        replica_new = mock.Mock(spec=replica_managers.ReplicaInfo)
        replica_new.replica_id = 2
        replica_new.cluster_name = 'test-cluster-2'
        replica_new.version = 2
        replica_new.status = serve_state.ReplicaStatus.READY

        # New version replica has fewer jobs, but old version should be
        # selected first
        mock_get_counts.return_value = {
            'test-cluster-1': 2,
            # test-cluster-2 absent means 0 jobs
        }

        replica_infos = [replica_old, replica_new]

        # Select 1 replica to scale down
        result = autoscalers._select_nonterminal_replicas_to_scale_down(
            1, replica_infos, self.service_name)

        # Should select old version replica first despite having more jobs
        self.assertEqual(len(result), 1)
        self.assertEqual(result, [1])


def _fixed_spec(num_replicas: int) -> service_spec.SkyServiceSpec:
    return service_spec.SkyServiceSpec.from_yaml_config({
        'readiness_probe': '/health',
        'replica_policy': {
            'min_replicas': num_replicas,
            'max_replicas': num_replicas,
            'target_qps_per_replica': 1,
        },
    })


def _ready_replica(replica_id: int, version: int) -> mock.Mock:
    replica = mock.Mock(spec=replica_managers.ReplicaInfo)
    replica.replica_id = replica_id
    replica.version = version
    replica.status = serve_state.ReplicaStatus.READY
    replica.is_ready = True
    replica.is_terminal = False
    return replica


class TestAutoscalerOnRecoveredVersion(unittest.TestCase):
    """A controller recovery run restarts on the service's latest version."""

    def test_from_spec_starts_on_given_version(self):
        autoscaler = autoscalers.Autoscaler.from_spec('svc',
                                                      _fixed_spec(2),
                                                      version=3)
        self.assertEqual(autoscaler.latest_version, 3)

    def test_recovered_autoscaler_keeps_ready_replicas_of_latest_version(self):
        autoscaler = autoscalers.Autoscaler.from_spec('svc',
                                                      _fixed_spec(2),
                                                      version=3)
        replicas = [_ready_replica(4, 3), _ready_replica(5, 3)]
        self.assertEqual(
            autoscaler.generate_scaling_decisions(replicas,
                                                  active_versions=[3]), [])


@pytest.mark.parametrize(
    'delay, observations, update_at',
    [
        # Slow controller polls should not stretch a ten-minute delay.
        (600, [(0, 0, False), (595, 0, False), (600, 0, True)], None),
        # Fast polls cannot shorten the delay.
        (60, [(0, 0, False), (15, 0, False), (20, 0, False),
              (60, 0, True)], None),
        # Observing demand again restarts the delay.
        (60, [(0, 0, False), (40, 1, False), (50, 0, False), (109, 0, False),
              (110, 0, True)], None),
        # A version update starts a new window from the next low-demand poll.
        (60, [(0, 0, False), (40, 0, False), (50, 0, False), (60, 0, False),
              (109, 0, False), (110, 0, True)], 50),
        (0, [(0, 0, True)], None),
    ])
def test_pool_downscale_uses_elapsed_time(monkeypatch, delay, observations,
                                          update_at):
    spec = service_spec.SkyServiceSpec.from_yaml_config({
        'pool': {
            'min_workers': 0,
            'max_workers': 2,
            'queue_length_threshold': 1,
            'downscale_delay_seconds': delay,
        },
    })
    autoscaler = autoscalers.Autoscaler.from_spec('pool', spec, version=1)
    autoscaler.target_num_replicas = 2
    idle, busy = _ready_replica(1, 1), _ready_replica(2, 1)
    idle.cluster_name = 'idle'
    busy.cluster_name = 'busy'
    monotonic = mock.Mock()
    pending_jobs = mock.Mock()
    monkeypatch.setattr(autoscalers, 'time', mock.Mock(monotonic=monotonic))
    monkeypatch.setattr(autoscalers.managed_job_state,
                        'get_pending_jobs_count_by_pool', pending_jobs)
    monkeypatch.setattr(
        autoscalers.managed_job_state, 'get_nonterminal_job_ids_by_pool',
        lambda _, cluster_name: [1] if cluster_name == 'busy' else [])
    monkeypatch.setattr(autoscalers.managed_job_state,
                        'get_nonterminal_job_counts_by_pool', lambda _: {})

    for now, queued, should_scale_down in observations:
        monotonic.return_value = now
        if now == update_at:
            # Keep the target at two when update_version recalculates it.
            pending_jobs.return_value = 1
            autoscaler.update_version(2, spec, serve_utils.DEFAULT_UPDATE_MODE)
            idle.version = busy.version = 2
        pending_jobs.return_value = queued
        decisions = autoscaler.generate_scaling_decisions(
            [idle, busy], active_versions=[autoscaler.latest_version])
        expected = [
            autoscalers.AutoscalerDecision(
                autoscalers.AutoscalerDecisionOperator.SCALE_DOWN, 1)
        ] if should_scale_down else []
        assert decisions == expected


def test_pool_version_update_can_lower_target_immediately(monkeypatch):
    spec = service_spec.SkyServiceSpec.from_yaml_config({
        'pool': {
            'min_workers': 0,
            'max_workers': 2,
            'queue_length_threshold': 1,
            'downscale_delay_seconds': 600,
        },
    })
    autoscaler = autoscalers.Autoscaler.from_spec('pool', spec, version=1)
    autoscaler.target_num_replicas = 2
    monkeypatch.setattr(autoscalers.managed_job_state,
                        'get_pending_jobs_count_by_pool', lambda _: 0)

    # The first empty poll starts the delay, but a version update bypasses it.
    replicas = [_ready_replica(1, 1), _ready_replica(2, 1)]
    assert autoscaler.generate_scaling_decisions(replicas,
                                                 active_versions=[1]) == []
    assert autoscaler.target_num_replicas == 2
    autoscaler.update_version(2, spec, serve_utils.DEFAULT_UPDATE_MODE)
    assert autoscaler.target_num_replicas == 0


if __name__ == '__main__':
    unittest.main()
