"""Unit tests for sky.serve.autoscalers."""
import unittest
from unittest import mock

from sky.serve import autoscalers
from sky.serve import replica_managers
from sky.serve import serve_state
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


def _pool_spec(
    min_workers: int = 0,
    max_workers: int = 30,
    queue_length_threshold: int = 1,
    upscale_delay_seconds: int = 0,
    downscale_delay_seconds: int = 0,
) -> service_spec.SkyServiceSpec:
    return service_spec.SkyServiceSpec.from_yaml_config({
        'pool': {
            'min_workers': min_workers,
            'max_workers': max_workers,
            'queue_length_threshold': queue_length_threshold,
            'upscale_delay_seconds': upscale_delay_seconds,
            'downscale_delay_seconds': downscale_delay_seconds,
        },
    })


def _pool_replica(
    replica_id: int,
    status: serve_state.ReplicaStatus = serve_state.ReplicaStatus.READY,
    version: int = 1,
) -> mock.Mock:
    replica = mock.Mock(spec=replica_managers.ReplicaInfo)
    replica.replica_id = replica_id
    replica.cluster_name = f'pool-worker-{replica_id}'
    replica.version = version
    replica.status = status
    replica.is_ready = status == serve_state.ReplicaStatus.READY
    replica.is_terminal = False
    replica.status_property = mock.Mock()
    replica.status_property.unrecoverable_failure.return_value = False
    return replica


class TestQueueLengthAutoscaler(unittest.TestCase):
    """Unit tests for QueueLengthAutoscaler target math and scaling."""

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_bulk_scale_up_from_zero(self, mock_demand):
        """0 -> 30 bulk jump in a single tick (no +1/20s crawl)."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0, max_workers=30, upscale_delay_seconds=60))
        mock_demand.return_value = (0, 30)

        decisions = autoscaler.generate_scaling_decisions([],
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 30)
        self.assertEqual(len(decisions), 30)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_UP
                for d in decisions))

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_small_burst_capped_no_cold_boot_overscaling(self, mock_demand):
        """0 -> 3 retry jobs stay at 3 across a 20-min cold boot (never 30)."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=30,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=60))
        mock_demand.return_value = (0, 3)

        # Tick 1: jump 0 -> 3 immediately.
        decisions = autoscaler.generate_scaling_decisions([],
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 3)
        self.assertEqual(len(decisions), 3)

        # Ticks 2..61 (20 min at 20s/tick): 3 replicas PROVISIONING, 3 jobs
        # still unassigned (PENDING/STARTING). Must emit zero extra scale-ups.
        provisioning = [
            _pool_replica(i, status=serve_state.ReplicaStatus.PROVISIONING)
            for i in range(1, 4)
        ]
        for _ in range(60):
            decisions = autoscaler.generate_scaling_decisions(
                provisioning, active_versions=[1])
            self.assertEqual(autoscaler.target_num_replicas, 3)
            self.assertEqual(decisions, [])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_pending_to_starting_to_running_keeps_target_stable(
            self, mock_demand):
        """Jobs moving PENDING -> STARTING -> RUNNING keep demand stable."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=4,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=0))

        # Staggered arrivals 1 -> 2 -> 3 -> 4 (issue #11397).
        replicas = []
        for expected in range(1, 5):
            mock_demand.return_value = (expected - 1, 1)
            decisions = autoscaler.generate_scaling_decisions(
                replicas, active_versions=[1])
            self.assertEqual(autoscaler.target_num_replicas, expected)
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0].operator,
                             autoscalers.AutoscalerDecisionOperator.SCALE_UP)
            replicas.append(_pool_replica(expected))

        # All 4 assigned and running (active_workers=4, unassigned=0): no drop.
        mock_demand.return_value = (4, 0)
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 4)
        self.assertEqual(decisions, [])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_ids_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_shared_worker_multiple_running_jobs_no_idle_scale_up(
            self, mock_demand, mock_job_ids, mock_cluster_counts):
        """Multiple jobs sharing 1 ready worker must not launch idle workers."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=1,
                       max_workers=5,
                       queue_length_threshold=1,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=0))
        self.assertEqual(autoscaler.target_num_replicas, 1)
        replicas = [_pool_replica(1)]

        # Two jobs placed onto worker-1 -> active_workers=1, unassigned=0.
        mock_demand.return_value = (1, 0)
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 1)
        self.assertEqual(decisions, [])

        # A third job does not fit on worker-1 -> active_workers=1,
        # unassigned=1 -> scales up to 2.
        mock_demand.return_value = (1, 1)
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 2)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].operator,
                         autoscalers.AutoscalerDecisionOperator.SCALE_UP)

        # If worker-2 ends up idle while worker-1 holds all active jobs ->
        # active_workers=1, unassigned=0 -> reclaims idle worker-2.
        replicas_2 = [_pool_replica(1), _pool_replica(2)]
        mock_demand.return_value = (1, 0)
        mock_job_ids.side_effect = (lambda pool, cluster_name=None: [1, 2]
                                    if cluster_name == 'pool-worker-1' else [])
        mock_cluster_counts.return_value = {'pool-worker-1': 2}
        decisions = autoscaler.generate_scaling_decisions(replicas_2,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 1)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].operator,
                         autoscalers.AutoscalerDecisionOperator.SCALE_DOWN)
        self.assertEqual(decisions[0].target, 2)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_ids_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_provisioning_overshoot_trims_excess_never_overscales(
            self, mock_demand, mock_job_ids, mock_cluster_counts):
        """10 PROVISIONING replicas with 3 active jobs trim cleanly to 3."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=30,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=40))  # 2 ticks
        autoscaler.target_num_replicas = 10
        provisioning = [
            _pool_replica(i, status=serve_state.ReplicaStatus.PROVISIONING)
            for i in range(1, 11)
        ]
        mock_demand.return_value = (0, 3)
        mock_job_ids.return_value = []
        mock_cluster_counts.return_value = {}

        # Tick 1: hysteresis holds target at 10 (downscale_counter = 1/2).
        decisions = autoscaler.generate_scaling_decisions(provisioning,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 10)
        self.assertEqual(decisions, [])

        # Tick 2: downscale delay met -> target drops 10 -> 3, 7 trimmed.
        decisions = autoscaler.generate_scaling_decisions(provisioning,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 3)
        self.assertEqual(len(decisions), 7)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_DOWN
                for d in decisions))

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_ids_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_long_tail_scale_down_protects_busy_workers(self, mock_demand,
                                                        mock_job_ids,
                                                        mock_cluster_counts):
        """30 -> 10 -> 0 scales down idle workers and protects busy ones."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=30,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=40))  # 2 ticks
        autoscaler.target_num_replicas = 30
        replicas = [_pool_replica(i) for i in range(1, 31)]
        busy_clusters = {f'pool-worker-{i}' for i in range(1, 11)}

        mock_demand.return_value = (10, 0)
        mock_job_ids.side_effect = (lambda pool, cluster_name=None: [1]
                                    if cluster_name in busy_clusters else [])
        mock_cluster_counts.return_value = {c: 1 for c in busy_clusters}

        # Tick 1: hysteresis prevents immediate scale-down.
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 30)
        self.assertEqual(decisions, [])

        # Tick 2: target -> 10, scales down exactly the 20 idle replicas.
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 10)
        self.assertEqual(len(decisions), 20)
        scaled_down_ids = {d.target for d in decisions}
        self.assertEqual(scaled_down_ids, set(range(11, 31)))

        # Remaining 10 jobs finish -> demand = (0, 0) -> scale down to 0.
        remaining = replicas[:10]
        mock_demand.return_value = (0, 0)
        mock_job_ids.side_effect = lambda pool, cluster_name=None: []
        mock_cluster_counts.return_value = {}

        # Tick 3 (1/2) -> still 10; Tick 4 (2/2) -> drops to 0.
        self.assertEqual(
            autoscaler.generate_scaling_decisions(remaining,
                                                  active_versions=[1]), [])
        decisions = autoscaler.generate_scaling_decisions(remaining,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 0)
        self.assertEqual(len(decisions), 10)
        self.assertEqual({d.target for d in decisions}, set(range(1, 11)))

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_min_and_max_replica_bounds(self, mock_demand):
        """Target respects min_replicas floor and max_replicas cap."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=2,
                       max_workers=5,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=0))

        # Empty and 1-job workloads stay floored at min_replicas=2.
        for demand in ((0, 0), (1, 0)):
            mock_demand.return_value = demand
            self.assertEqual(autoscaler._calculate_target_num_replicas(), 2)

        # Large burst caps at max_replicas=5.
        mock_demand.return_value = (0, 200)
        self.assertEqual(autoscaler._calculate_target_num_replicas(), 5)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_custom_queue_length_threshold_gates_upscaling(self, mock_demand):
        """Custom threshold=5 holds capacity for waiting < 5, scales at >= 5."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(
                min_workers=1,
                max_workers=10,
                queue_length_threshold=5,
                upscale_delay_seconds=40,  # 2 ticks
                downscale_delay_seconds=40))
        self.assertEqual(autoscaler.target_num_replicas, 1)
        replicas = [_pool_replica(1)]

        # 1 active worker + 0..4 unassigned waiting jobs: must NOT scale up.
        for unassigned in (0, 1, 2, 3, 4):
            mock_demand.return_value = (1, unassigned)
            decisions = autoscaler.generate_scaling_decisions(
                replicas, active_versions=[1])
            self.assertEqual(autoscaler.target_num_replicas, 1)
            self.assertEqual(autoscaler.upscale_counter, 0)
            self.assertEqual(decisions, [])

        # 1 active worker + 5 unassigned waiting jobs: scales up after delay.
        mock_demand.return_value = (1, 5)
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 1)
        self.assertEqual(autoscaler.upscale_counter, 1)
        self.assertEqual(decisions, [])

        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 6)
        self.assertEqual(len(decisions), 5)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_UP
                for d in decisions))

        # With 6 workers targeted, 1..4 new waiting jobs stay at 6;
        # 5+ waiting jobs scale to max_replicas=10.
        replicas_6 = [_pool_replica(i) for i in range(1, 7)]
        for unassigned in (1, 2, 3, 4):
            mock_demand.return_value = (6, unassigned)
            self.assertEqual(autoscaler._calculate_target_num_replicas(), 6)

        mock_demand.return_value = (6, 9)
        autoscaler.generate_scaling_decisions(replicas_6, active_versions=[1])
        decisions = autoscaler.generate_scaling_decisions(replicas_6,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 10)
        self.assertEqual(len(decisions), 4)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_custom_threshold_cold_start_from_zero(self, mock_demand):
        """From 0 replicas with threshold=5: boots 1 for <5 jobs, N for >=5."""
        # Small queue (< threshold): boots 1 worker to avoid starvation, then
        # holds at 1 without scaling further.
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=10,
                       queue_length_threshold=5,
                       upscale_delay_seconds=0))
        mock_demand.return_value = (0, 3)
        decisions = autoscaler.generate_scaling_decisions([],
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 1)
        self.assertEqual(len(decisions), 1)

        # Next tick: current=1, active=1, unassigned=2 -> waiting=2 < 5 -> 1.
        mock_demand.return_value = (1, 2)
        decisions = autoscaler.generate_scaling_decisions([_pool_replica(1)],
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 1)
        self.assertEqual(decisions, [])

        # Large burst (>= threshold) from 0: fans out directly to desired.
        autoscaler2 = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=10,
                       queue_length_threshold=5,
                       upscale_delay_seconds=0))
        mock_demand.return_value = (0, 7)
        decisions = autoscaler2.generate_scaling_decisions([],
                                                           active_versions=[1])
        self.assertEqual(autoscaler2.target_num_replicas, 7)
        self.assertEqual(len(decisions), 7)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_update_version_applies_new_threshold_before_recalc(
            self, mock_demand):
        """New queue_length_threshold takes effect during update_version."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=1,
                       max_workers=10,
                       queue_length_threshold=5,
                       upscale_delay_seconds=0))
        mock_demand.return_value = (1, 2)
        # With threshold=5, target stays 1 (waiting=2 < 5).
        self.assertEqual(autoscaler._calculate_target_num_replicas(), 1)

        # Lowering threshold to 1 immediately raises target to 3.
        autoscaler.update_version(
            version=2,
            spec=_pool_spec(min_workers=1,
                            max_workers=10,
                            queue_length_threshold=1),
            update_mode=autoscalers.serve_utils.UpdateMode.ROLLING,
        )
        self.assertEqual(autoscaler.queue_length_threshold, 1)
        self.assertEqual(autoscaler.target_num_replicas, 3)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_ids_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_cancelling_job_does_not_scale_up_yet_protects_cleanup_worker(
            self, mock_demand, mock_job_ids, mock_cluster_counts):
        """CANCELLING is excluded from demand but still protects its worker."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=10,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=0))
        autoscaler.target_num_replicas = 2
        replicas = [_pool_replica(1), _pool_replica(2)]

        # Worker 1 is cleaning up a CANCELLING job; Worker 2 is idle.
        # Demand count excludes CANCELLING -> (0, 0), target drops to 0.
        mock_demand.return_value = (0, 0)
        mock_job_ids.side_effect = (lambda pool, cluster_name=None: [42]
                                    if cluster_name == 'pool-worker-1' else [])
        mock_cluster_counts.return_value = {'pool-worker-1': 1}

        # Only idle worker 2 is scaled down; worker 1 finishes cleanup safely.
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 0)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].operator,
                         autoscalers.AutoscalerDecisionOperator.SCALE_DOWN)
        self.assertEqual(decisions[0].target, 2)

        # Once job 42 transitions to CANCELLED, worker 1 scales down too.
        mock_job_ids.side_effect = lambda pool, cluster_name=None: []
        mock_cluster_counts.return_value = {}
        decisions = autoscaler.generate_scaling_decisions([replicas[0]],
                                                          active_versions=[1])
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].target, 1)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_hysteresis_resets_when_demand_stabilizes(self, mock_demand):
        """Partial upscale/downscale counters reset if demand returns."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(
                min_workers=1,
                max_workers=10,
                upscale_delay_seconds=60,  # 3 ticks
                downscale_delay_seconds=60))
        autoscaler.target_num_replicas = 5
        replicas = [_pool_replica(i) for i in range(1, 6)]

        # Brief spike to 8 for 2 ticks, then back to 5 -> no scale-up.
        mock_demand.return_value = (5, 3)
        autoscaler.generate_scaling_decisions(replicas, active_versions=[1])
        autoscaler.generate_scaling_decisions(replicas, active_versions=[1])
        self.assertEqual(autoscaler.upscale_counter, 2)
        self.assertEqual(autoscaler.target_num_replicas, 5)

        mock_demand.return_value = (5, 0)
        autoscaler.generate_scaling_decisions(replicas, active_versions=[1])
        self.assertEqual(autoscaler.upscale_counter, 0)
        self.assertEqual(autoscaler.downscale_counter, 0)
        self.assertEqual(autoscaler.target_num_replicas, 5)

        # Brief dip to 2 for 2 ticks, then back to 5 -> no scale-down.
        mock_demand.return_value = (2, 0)
        autoscaler.generate_scaling_decisions(replicas, active_versions=[1])
        autoscaler.generate_scaling_decisions(replicas, active_versions=[1])
        self.assertEqual(autoscaler.downscale_counter, 2)
        self.assertEqual(autoscaler.target_num_replicas, 5)

        mock_demand.return_value = (5, 0)
        autoscaler.generate_scaling_decisions(replicas, active_versions=[1])
        self.assertEqual(autoscaler.downscale_counter, 0)
        self.assertEqual(autoscaler.target_num_replicas, 5)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_counts_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_ids_by_pool')
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_no_scale_up_during_downscale_hysteresis_when_workload_finished(
            self, mock_demand, mock_job_ids, mock_cluster_counts):
        """Preempted workers must not trigger scale-ups while scaling to 0."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=100,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=300))
        autoscaler.target_num_replicas = 96
        replicas = [_pool_replica(i) for i in range(1, 72)]
        mock_demand.return_value = (0, 0)
        mock_job_ids.return_value = []
        mock_cluster_counts.return_value = {}

        # Ticks 1..9: 71 < 96 during downscale hysteresis -> 0 scale-ups.
        for tick in range(1, 10):
            decisions = autoscaler.generate_scaling_decisions(
                replicas, active_versions=[1])
            self.assertEqual(autoscaler.target_num_replicas, 96)
            self.assertEqual(autoscaler.downscale_counter, tick)
            self.assertEqual(decisions, [])

        # Ticks 10..14: further spot preemptions (46 < 96) -> still 0 scale-ups.
        remaining = replicas[:46]
        for tick in range(10, 15):
            decisions = autoscaler.generate_scaling_decisions(
                remaining, active_versions=[1])
            self.assertEqual(autoscaler.target_num_replicas, 96)
            self.assertEqual(autoscaler.downscale_counter, tick)
            self.assertEqual(decisions, [])

        # Tick 15: hysteresis threshold reached -> target drops to 0 and all
        # 46 idle replicas scale down.
        decisions = autoscaler.generate_scaling_decisions(remaining,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 0)
        self.assertEqual(autoscaler.downscale_counter, 0)
        self.assertEqual(len(decisions), 46)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_DOWN
                for d in decisions))

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_downscale_hysteresis_caps_scale_up_to_min_replicas(
            self, mock_demand):
        """With min_workers > 0, downscale hysteresis only scales up to min."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=2,
                       max_workers=100,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=300))
        autoscaler.target_num_replicas = 96
        mock_demand.return_value = (0, 0)

        # Only 1 live replica (< min_replicas=2): scale up by 1, not 95.
        decisions = autoscaler.generate_scaling_decisions([_pool_replica(1)],
                                                          active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(autoscaler.downscale_counter, 1)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].operator,
                         autoscalers.AutoscalerDecisionOperator.SCALE_UP)

        # Once at min_replicas=2, no further scale-ups during hysteresis.
        decisions = autoscaler.generate_scaling_decisions(
            [_pool_replica(1), _pool_replica(2)], active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(autoscaler.downscale_counter, 2)
        self.assertEqual(decisions, [])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_downscale_hysteresis_partial_drain_and_spot_wipeout(
            self, mock_demand):
        """Partial drain suppresses stale scale-ups yet covers active demand."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=100,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=300))
        autoscaler.target_num_replicas = 96

        # 71 live replicas > desired=10 < target=96 -> 0 scale-ups.
        mock_demand.return_value = (10, 0)
        decisions = autoscaler.generate_scaling_decisions(
            [_pool_replica(i) for i in range(1, 72)], active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(autoscaler.downscale_counter, 1)
        self.assertEqual(decisions, [])

        # Massive spot wipeout drops live replicas to 5 (< desired=10 < 96):
        # launch 5 to meet active demand (10), never 91 to reach stale 96.
        mock_demand.return_value = (5, 5)
        decisions = autoscaler.generate_scaling_decisions(
            [_pool_replica(i) for i in range(1, 6)], active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(autoscaler.downscale_counter, 2)
        self.assertEqual(len(decisions), 5)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_UP
                for d in decisions))

        # Back at 10 live replicas for desired=10 -> 0 scale-ups.
        mock_demand.return_value = (10, 0)
        decisions = autoscaler.generate_scaling_decisions(
            [_pool_replica(i) for i in range(1, 11)], active_versions=[1])
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(autoscaler.downscale_counter, 3)
        self.assertEqual(decisions, [])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_downscale_hysteresis_demand_rebound_resumes_normal_scale_up(
            self, mock_demand):
        """Demand rebound clears downscale_counter and resumes scale-up."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=100,
                       upscale_delay_seconds=60,
                       downscale_delay_seconds=300))
        autoscaler.target_num_replicas = 96
        replicas = [_pool_replica(i) for i in range(1, 72)]

        # Tick 1: demand drops to 0 -> downscale hysteresis caps scale-up.
        mock_demand.return_value = (0, 0)
        self.assertEqual(
            autoscaler.generate_scaling_decisions(replicas,
                                                  active_versions=[1]), [])
        self.assertEqual(autoscaler.downscale_counter, 1)

        # Tick 2: demand rebounds to 96 -> downscale_counter resets to 0 and
        # all 25 missing replicas are replenished.
        mock_demand.return_value = (71, 25)
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.downscale_counter, 0)
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(len(decisions), 25)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_UP
                for d in decisions))

        # Re-enter downscale hysteresis, then rebound ABOVE target (100 > 96):
        # downscale_counter resets, upscale_counter increments, and Case 1
        # replenishes up to current target (96) while respecting upscale delay.
        mock_demand.return_value = (0, 0)
        self.assertEqual(
            autoscaler.generate_scaling_decisions(replicas,
                                                  active_versions=[1]), [])
        self.assertEqual(autoscaler.downscale_counter, 1)

        mock_demand.return_value = (71, 29)
        decisions = autoscaler.generate_scaling_decisions(replicas,
                                                          active_versions=[1])
        self.assertEqual(autoscaler.downscale_counter, 0)
        self.assertEqual(autoscaler.upscale_counter, 1)
        self.assertEqual(autoscaler.target_num_replicas, 96)
        self.assertEqual(len(decisions), 25)

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pool_worker_demand')
    def test_downscale_hysteresis_with_overprovision_and_update_version(
            self, mock_demand):
        """Scale-up cap honors num_overprovision and update_version resets."""
        autoscaler = autoscalers.QueueLengthAutoscaler(
            'test-pool',
            _pool_spec(min_workers=0,
                       max_workers=20,
                       upscale_delay_seconds=0,
                       downscale_delay_seconds=60))
        autoscaler.target_num_replicas = 10
        autoscaler.num_overprovision = 2
        mock_demand.return_value = (0, 0)

        # desired_final_target = 0 + 2 = 2: 5 live replicas -> 0 scale-ups.
        decisions = autoscaler.generate_scaling_decisions(
            [_pool_replica(i) for i in range(1, 6)], active_versions=[1])
        self.assertEqual(autoscaler.downscale_counter, 1)
        self.assertEqual(decisions, [])

        # 1 live replica -> scale up by 1 to reach desired_final_target=2.
        decisions = autoscaler.generate_scaling_decisions([_pool_replica(1)],
                                                          active_versions=[1])
        self.assertEqual(autoscaler.downscale_counter, 2)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].operator,
                         autoscalers.AutoscalerDecisionOperator.SCALE_UP)

        # update_version resets downscale_counter and recalculates bounds.
        autoscaler.num_overprovision = None
        autoscaler.update_version(
            version=2,
            spec=_pool_spec(min_workers=3,
                            max_workers=20,
                            upscale_delay_seconds=0,
                            downscale_delay_seconds=60),
            update_mode=autoscalers.serve_utils.UpdateMode.ROLLING,
        )
        self.assertEqual(autoscaler.downscale_counter, 0)
        self.assertEqual(autoscaler.target_num_replicas, 3)
        decisions = autoscaler.generate_scaling_decisions(
            [_pool_replica(1, version=2)], active_versions=[2])
        self.assertEqual(len(decisions), 2)
        self.assertTrue(
            all(d.operator == autoscalers.AutoscalerDecisionOperator.SCALE_UP
                for d in decisions))


if __name__ == '__main__':
    unittest.main()
