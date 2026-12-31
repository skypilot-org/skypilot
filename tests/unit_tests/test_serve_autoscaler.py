"""Unit tests for sky.serve.autoscalers."""
import unittest
from unittest import mock

from sky.serve import autoscalers
from sky.serve import controller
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


def _autoscaling_spec(**replica_policy) -> service_spec.SkyServiceSpec:
    return service_spec.SkyServiceSpec.from_yaml_config({
        'readiness_probe': '/health',
        'replica_policy': {
            'min_replicas': 1,
            'max_replicas': 8,
            'target_qps_per_replica': 1,
            **replica_policy,
        },
    })


def _replica(
        replica_id: int,
        version: int = 1,
        status: serve_state.ReplicaStatus = serve_state.ReplicaStatus.READY,
        is_spot: bool = False) -> mock.Mock:
    replica = _ready_replica(replica_id, version)
    replica.cluster_name = f'svc-{replica_id}'
    replica.status = status
    replica.is_ready = status == serve_state.ReplicaStatus.READY
    replica.is_terminal = (status
                           in serve_state.ReplicaStatus.terminal_statuses())
    replica.is_spot = is_spot
    replica.status_property = mock.Mock()
    replica.status_property.unrecoverable_failure.return_value = False
    return replica


class TestAutoscalerTargetOnRestart(unittest.TestCase):
    """A controller restart keeps the replicas the service has scaled to."""

    def _restart(self,
                 spec,
                 replicas,
                 version=1,
                 old_spec=None) -> autoscalers.Autoscaler:
        with mock.patch.object(replica_managers, 'SkyPilotReplicaManager'), \
             mock.patch.object(serve_state,
                               'get_replica_infos',
                               return_value=replicas), \
             mock.patch.object(serve_state,
                               'get_spec',
                               return_value=old_spec or spec):
            return controller.SkyServeController('svc',
                                                 spec,
                                                 version,
                                                 host='localhost',
                                                 port=0)._autoscaler

    def test_scale_down_waits_for_downscale_delay(self):
        replicas = [_replica(i) for i in range(1, 5)]
        autoscaler = self._restart(_autoscaling_spec(), replicas)
        # There is no traffic, so the replicas are removed, but not before the
        # delay is over.
        for _ in range(autoscaler.scale_down_threshold - 1):
            self.assertEqual(
                autoscaler.generate_scaling_decisions(replicas, [1]), [])
        decisions = autoscaler.generate_scaling_decisions(replicas, [1])
        self.assertEqual([d.operator for d in decisions],
                         [autoscalers.AutoscalerDecisionOperator.SCALE_DOWN] *
                         3)

    def test_first_start_uses_min_replicas(self):
        autoscaler = self._restart(_autoscaling_spec(min_replicas=2), [])
        self.assertEqual(autoscaler.target_num_replicas, 2)

    def test_terminal_replicas_do_not_count(self):
        status = serve_state.ReplicaStatus
        autoscaler = self._restart(_autoscaling_spec(), [
            _replica(1),
            _replica(2, status=status.STARTING),
            _replica(3, status=status.SHUTTING_DOWN),
            _replica(4, status=status.FAILED),
            _replica(5, status=status.PREEMPTED),
        ])
        self.assertEqual(autoscaler.target_num_replicas, 2)

    def test_target_stays_within_bounds(self):
        replicas = [_replica(i) for i in range(1, 5)]
        autoscaler = self._restart(_autoscaling_spec(max_replicas=3), replicas)
        self.assertEqual(autoscaler.target_num_replicas, 3)
        autoscaler = self._restart(_autoscaling_spec(min_replicas=6), replicas)
        self.assertEqual(autoscaler.target_num_replicas, 6)

    def test_overprovisioned_replicas_are_not_part_of_the_target(self):
        replicas = [_replica(i) for i in range(1, 5)]
        autoscaler = self._restart(_autoscaling_spec(num_overprovision=1),
                                   replicas)
        self.assertEqual(autoscaler.target_num_replicas, 3)
        self.assertEqual(autoscaler.generate_scaling_decisions(replicas, [1]),
                         [])

    def test_rolling_update_keeps_old_replicas(self):
        # The target is 4: one new replica is ready and has replaced one old
        # replica, the other three new replicas are starting.
        starting = serve_state.ReplicaStatus.STARTING
        replicas = [_replica(i, version=1) for i in range(1, 4)]
        replicas.append(_replica(5, version=2))
        replicas.extend(
            _replica(i, version=2, status=starting) for i in range(6, 9))
        autoscaler = self._restart(_autoscaling_spec(), replicas, version=2)
        self.assertEqual(autoscaler.target_num_replicas, 4)
        self.assertEqual(
            autoscaler.generate_scaling_decisions(replicas, [1, 2]), [])

    def test_rolling_update_before_new_replicas_are_launched(self):
        replicas = [_replica(i, version=1) for i in range(1, 5)]
        autoscaler = self._restart(_autoscaling_spec(), replicas, version=2)
        decisions = autoscaler.generate_scaling_decisions(replicas, [1])
        self.assertEqual([d.operator for d in decisions],
                         [autoscalers.AutoscalerDecisionOperator.SCALE_UP] * 4)

    def test_update_that_changes_the_policy(self):
        # The target is 4 before and after the update. Each version's replicas
        # count with the policy they were launched with.
        starting = serve_state.ReplicaStatus.STARTING
        plain = _autoscaling_spec()
        fallback = _autoscaling_spec(base_ondemand_fallback_replicas=2)
        overprovision = _autoscaling_spec(num_overprovision=2)
        for old_spec, new_spec, old_replicas, new_replicas in [
            (plain, fallback, [_replica(i, is_spot=True) for i in range(1, 5)],
             [_replica(i, 2, starting, is_spot=i < 7) for i in range(5, 9)]),
            (overprovision, plain, [_replica(i) for i in range(1, 7)],
             [_replica(i, 2, starting) for i in range(7, 11)]),
        ]:
            replicas = old_replicas + new_replicas
            autoscaler = self._restart(new_spec,
                                       replicas,
                                       version=2,
                                       old_spec=old_spec)
            self.assertEqual(autoscaler.target_num_replicas, 4)
            operators = [
                d.operator
                for d in autoscaler.generate_scaling_decisions(replicas, [1])
            ]
            self.assertNotIn(autoscalers.AutoscalerDecisionOperator.SCALE_UP,
                             operators)

    def test_update_applies_the_new_overprovision(self):
        # The controller keeps the autoscaler when its type doesn't change. The
        # new version has to launch with its own policy, as a restart counts its
        # replicas with that policy.
        plain = _autoscaling_spec()
        overprovision = _autoscaling_spec(num_overprovision=2)
        for old_spec, new_spec, num_replicas in [(plain, overprovision, 6),
                                                 (overprovision, plain, 4)]:
            autoscaler = autoscalers.Autoscaler.from_spec('svc', old_spec, 1)
            autoscaler.update_version(2, new_spec,
                                      serve_utils.DEFAULT_UPDATE_MODE)
            autoscaler.target_num_replicas = 4
            self.assertEqual(autoscaler.get_final_target_num_replicas(),
                             num_replicas)

            replicas = [_replica(i, 2) for i in range(num_replicas)]
            restarted = self._restart(new_spec, replicas, version=2)
            self.assertEqual(restarted.target_num_replicas, 4)

    def test_on_demand_fallback_is_not_counted_twice(self):
        # The target is 4: two spot replicas are ready, and two on-demand
        # replicas fill in for the two that are not.
        spec = _autoscaling_spec(dynamic_ondemand_fallback=True)
        provisioning = serve_state.ReplicaStatus.PROVISIONING
        replicas = [
            _replica(1, is_spot=True),
            _replica(2, is_spot=True),
            _replica(3, is_spot=True, status=provisioning),
            _replica(4, is_spot=True, status=provisioning),
            _replica(5),
            _replica(6),
        ]
        autoscaler = self._restart(spec, replicas)
        self.assertEqual(autoscaler.target_num_replicas, 4)
        self.assertEqual(autoscaler.generate_scaling_decisions(replicas, [1]),
                         [])

    def test_on_demand_fallback_with_all_spot_replicas_preempted(self):
        spec = _autoscaling_spec(dynamic_ondemand_fallback=True)
        replicas = [_replica(i) for i in range(1, 5)]
        autoscaler = self._restart(spec, replicas)
        self.assertEqual(autoscaler.target_num_replicas, 4)

    def test_base_on_demand_replicas_with_overprovision(self):
        # The target is 3, plus one more: one on-demand and three spot replicas.
        spec = _autoscaling_spec(base_ondemand_fallback_replicas=1,
                                 num_overprovision=1)
        replicas = [_replica(1)
                   ] + [_replica(i, is_spot=True) for i in range(2, 5)]
        autoscaler = self._restart(spec, replicas)
        self.assertEqual(autoscaler.target_num_replicas, 3)
        self.assertEqual(autoscaler.generate_scaling_decisions(replicas, [1]),
                         [])

    def test_target_below_base_on_demand_replicas(self):
        # The target is 1, so one on-demand replica is enough.
        spec = _autoscaling_spec(base_ondemand_fallback_replicas=2)
        overprovision = _autoscaling_spec(base_ondemand_fallback_replicas=2,
                                          num_overprovision=1)
        new_service = autoscalers.Autoscaler.from_spec('svc', spec, 2)
        updated = autoscalers.Autoscaler.from_spec('svc', overprovision, 1)
        updated.update_version(2, spec, serve_utils.DEFAULT_UPDATE_MODE)
        for autoscaler, replicas in [(new_service, []),
                                     (updated, [_replica(1)])]:
            decisions = autoscaler.generate_scaling_decisions(replicas, [1])
            self.assertEqual([
                (decision.operator, decision.target) for decision in decisions
            ], [(autoscalers.AutoscalerDecisionOperator.SCALE_UP, {
                'use_spot': False
            })])

        replicas = [_replica(2, 2)]
        restarted = self._restart(spec, replicas, version=2)
        self.assertEqual(restarted.target_num_replicas, 1)
        self.assertEqual(restarted.generate_scaling_decisions(replicas, [2]),
                         [])

    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_nonterminal_job_ids_by_pool',
                return_value=[])
    @mock.patch('sky.serve.autoscalers.managed_job_state.'
                'get_pending_jobs_count_by_pool',
                return_value=1)
    def test_pool_keeps_idle_workers(self, *_):
        spec = service_spec.SkyServiceSpec.from_yaml_config({
            'pool': {
                'min_workers': 1,
                'max_workers': 8,
            },
        })
        workers = [_replica(i) for i in range(1, 5)]
        autoscaler = self._restart(spec, workers)
        self.assertIsInstance(autoscaler, autoscalers.QueueLengthAutoscaler)
        self.assertEqual(autoscaler.generate_scaling_decisions(workers, [1]),
                         [])


if __name__ == '__main__':
    unittest.main()
