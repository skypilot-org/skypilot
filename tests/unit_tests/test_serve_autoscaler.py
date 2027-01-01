"""Unit tests for sky.serve.autoscalers."""
import unittest
from unittest import mock

import httpx
import pytest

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


@pytest.mark.parametrize('active_versions', [[1], []])
def test_blue_green_scale_to_zero_drains_old_replicas(active_versions):
    scaler = autoscalers.Autoscaler.from_spec('svc', _fixed_spec(1))
    scaler.update_version(2, _fixed_spec(0), serve_utils.UpdateMode.BLUE_GREEN)
    decisions = scaler.generate_scaling_decisions([_ready_replica(1, 1)],
                                                  active_versions)
    assert decisions == [
        autoscalers.AutoscalerDecision(
            autoscalers.AutoscalerDecisionOperator.SCALE_DOWN, 1)
    ]


def test_blue_green_preserves_stream_after_qps_window():
    spec = _fixed_spec(1).copy(dynamic_ondemand_fallback=True)
    before = autoscalers.Autoscaler.from_spec('svc', spec)
    before.collect_request_information({
        'timestamps': [1.0],
        'inflight_requests': 1
    })
    assert not before.request_timestamps

    updated = _fixed_spec(0).copy(max_replicas=2)
    scaler = autoscalers.Autoscaler.from_spec('svc', updated)
    scaler.load_dynamic_states(before.dump_dynamic_states())
    scaler.update_version(2, updated, serve_utils.UpdateMode.BLUE_GREEN)
    replicas = [_ready_replica(1, 1)]
    assert scaler.generate_scaling_decisions(replicas, [1]) == []

    scaler.collect_request_information({
        'timestamps': [],
        'inflight_requests': 0
    })
    assert scaler.generate_scaling_decisions(replicas, [1]) == [
        autoscalers.AutoscalerDecision(
            autoscalers.AutoscalerDecisionOperator.SCALE_DOWN, 1)
    ]


def test_blue_green_new_traffic_keeps_old_replicas_until_cutover():
    scaler = autoscalers.Autoscaler.from_spec('svc', _fixed_spec(1))
    scaler.update_version(2,
                          _fixed_spec(0).copy(max_replicas=2),
                          serve_utils.UpdateMode.BLUE_GREEN)
    scaler.request_timestamps = [1.0]
    decisions = scaler.generate_scaling_decisions([_ready_replica(1, 1)], [1])
    assert decisions == [
        autoscalers.AutoscalerDecision(
            autoscalers.AutoscalerDecisionOperator.SCALE_UP, None)
    ]


@pytest.mark.asyncio
async def test_disabling_fallback_switches_to_request_rate_autoscaler(tmp_path):
    spec = _fixed_spec(1).copy(dynamic_ondemand_fallback=True)
    with mock.patch.object(replica_managers, 'SkyPilotReplicaManager'):
        server = controller.SkyServeController('svc', spec, 1, 'localhost', 0)
    server._autoscaler.request_timestamps = [1.0]
    # Register the controller routes without starting its thread or HTTP server.
    with mock.patch.object(controller, 'threading'), mock.patch.object(
            controller.uvicorn, 'run'):
        server.run()

    yaml_path = tmp_path / 'service.yaml'
    yaml_path.write_text(
        'service:\n  readiness_probe: /health\n  replicas: 1\n')
    with mock.patch.object(controller.serve_utils,
                           'generate_task_yaml_file_name',
                           return_value=yaml_path), mock.patch.object(
                               serve_state, 'add_or_update_version'):
        transport = httpx.ASGITransport(app=server._app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url='http://controller') as client:
            response = await client.post('/controller/update_service',
                                         json={'version': 2})

    assert response.status_code == 200, response.text
    assert type(server._autoscaler) is autoscalers.RequestRateAutoscaler
    assert server._autoscaler.latest_version == 2
    assert server._autoscaler.request_timestamps == [1.0]


if __name__ == '__main__':
    unittest.main()
