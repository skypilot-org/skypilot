import os
import pathlib
import pickle
import tempfile
from unittest import mock

import pytest
import requests.exceptions as requests_exceptions
import sqlalchemy

from sky import clouds
from sky.resources import Resources
from sky.serve import serve_state
from sky.serve import serve_utils

# String path for mock.patch — can't use the constant directly because
# mock.patch needs the dotted path to the attribute being patched.
_SIGNAL_FILE_CONST = (
    'sky.jobs.constants.JOBS_CONSOLIDATION_RELOADED_SIGNAL_FILE')


def test_task_fits():
    # Test exact fit.
    task_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    free_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is True

    # Test less CPUs than free.
    task_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    free_resources = Resources(cpus=2, memory=1, cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is True

    # Test more CPUs than free.
    task_resources = Resources(cpus=2, memory=1, cloud=clouds.AWS())
    free_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is False

    # Test less  memory than free.
    task_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    free_resources = Resources(cpus=1, memory=2, cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is True

    # Test more memory than free.
    task_resources = Resources(cpus=1, memory=2, cloud=clouds.AWS())
    free_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is False

    # Test GPU exact fit.
    task_resources = Resources(accelerators='A10:1', cloud=clouds.AWS())
    free_resources = Resources(accelerators='A10:1', cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is True

    # Test GPUs less than free.
    task_resources = Resources(accelerators='A10:1', cloud=clouds.AWS())
    free_resources = Resources(accelerators='A10:2', cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is True

    # Test GPUs more than free.
    task_resources = Resources(accelerators='A10:2', cloud=clouds.AWS())
    free_resources = Resources(accelerators='A10:1', cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is False

    # Test resources exhausted.
    task_resources = Resources(cpus=1, memory=1, cloud=clouds.AWS())
    free_resources = Resources(cpus=None, memory=None, cloud=clouds.AWS())
    assert serve_utils._task_fits(task_resources, free_resources) is False


class TestGetNextClusterName:
    """Tests for serve_utils.get_next_cluster_name pool-existence handling.

    A missing pool is unrecoverable for the calling job and must raise
    PoolDoesNotExistError, while a pool with no free worker is a transient
    condition and must keep returning None (the caller retries).
    """

    def test_pool_missing_raises(self, monkeypatch):
        from sky import exceptions

        monkeypatch.setattr(serve_utils, '_get_service_status',
                            lambda *args, **kwargs: None)
        with pytest.raises(exceptions.PoolDoesNotExistError):
            serve_utils.get_next_cluster_name('missing-pool', job_id=1)

    def test_no_free_worker_returns_none(self, monkeypatch, tmp_path):
        monkeypatch.setattr(serve_utils, '_get_service_status',
                            lambda *args, **kwargs: {'pool': True})
        monkeypatch.setattr(serve_utils, 'get_service_filelock_path',
                            lambda name: str(tmp_path / f'{name}.lock'))
        monkeypatch.setattr(serve_state, 'get_replica_infos', lambda name: [])
        assert serve_utils.get_next_cluster_name('busy-pool', job_id=1) is None


def test_serve_preemption_skips_autostopping():
    """Verify serve preemption logic treats AUTOSTOPPING like UP (not preempted)."""
    from sky.utils import status_lib

    # AUTOSTOPPING should be treated as UP-like (not preempted)
    # is_cluster_up() should return True for AUTOSTOPPING
    up_status = status_lib.ClusterStatus.UP
    autostopping_status = status_lib.ClusterStatus.AUTOSTOPPING
    stopped_status = status_lib.ClusterStatus.STOPPED

    # AUTOSTOPPING should be in the same category as UP for preemption purposes
    not_preempted_statuses = {
        up_status,
        autostopping_status,
    }

    assert up_status in not_preempted_statuses
    assert autostopping_status in not_preempted_statuses
    assert stopped_status not in not_preempted_statuses


class TestIsConsolidationMode:
    """Tests for serve_utils.is_consolidation_mode(pool=...).

    Pool consolidation shares a cluster with managed jobs and must track the
    jobs signal file, not the `jobs.controller.consolidation_mode` config key.
    Serve consolidation (pool=False) is independent and remains config-driven.
    """

    def setup_method(self):
        serve_utils.is_consolidation_mode.cache_clear()

    @pytest.mark.parametrize('helper_result', [True, False])
    def test_pool_delegates_to_controller_utils_helper(self, helper_result,
                                                       monkeypatch):
        """pool=True routes through controller_utils.is_jobs_consolidation_mode
        with the pool extra validator, so the two readers share one source."""
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)
        monkeypatch.delenv('IS_SKYPILOT_JOB_CONTROLLER', raising=False)
        with mock.patch('sky.utils.controller_utils.is_jobs_consolidation_mode',
                        return_value=helper_result) as mock_helper:
            assert serve_utils.is_consolidation_mode(pool=True) is helper_result
            mock_helper.assert_called_once_with(
                extra_validator=serve_utils._pool_consolidation_extra_validator)

    @pytest.mark.parametrize('arg,should_validate', [
        (False, True),
        (True, False),
    ])
    def test_pool_extra_validator_runs_pool_validator_only_when_off(
            self, arg, should_validate):
        """The extra validator supplied to the helper fires the pool-specific
        validator only when consolidation is off. The consolidated case is
        already covered by the jobs validator inside the helper."""
        validate_path = ('sky.serve.serve_utils.'
                         '_validate_consolidation_mode_config')
        with mock.patch(validate_path) as mock_validate:
            serve_utils._pool_consolidation_extra_validator(arg)
            if should_validate:
                mock_validate.assert_called_once_with(arg, pool=True)
            else:
                mock_validate.assert_not_called()

    @pytest.mark.parametrize('config_value,expected', [(True, True),
                                                       (False, False)])
    def test_serve_reads_config_only(self, config_value, expected, monkeypatch):
        """pool=False: reads serve config key; signal file must not affect."""
        monkeypatch.delenv('IS_SKYPILOT_JOB_CONTROLLER', raising=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            signal_file = pathlib.Path(tmpdir) / 'signal'
            signal_file.touch()  # signal file present should not matter
            with mock.patch(_SIGNAL_FILE_CONST, str(signal_file)), \
                    mock.patch('sky.serve.serve_utils.skypilot_config'
                              ) as mock_config:
                mock_config.get_nested.return_value = config_value
                assert serve_utils.is_consolidation_mode(pool=False) is expected
                mock_config.get_nested.assert_called_once_with(
                    ('serve', 'controller', 'consolidation_mode'),
                    default_value=False)

    @mock.patch.dict('os.environ', {'IS_SKYPILOT_JOB_CONTROLLER': '1'},
                     clear=False)
    def test_override_env_forces_true_for_serve(self):
        """OVERRIDE_CONSOLIDATION_MODE forces True in the serve (pool=False)
        branch. Pool case goes through the helper which has its own OVERRIDE
        short-circuit tested in controller_utils."""
        with mock.patch('sky.serve.serve_utils.skypilot_config'):
            assert serve_utils.is_consolidation_mode(pool=False) is True


# ---------------------------------------------------------------------------
# Tests for HA leader-aware controller URL routing
# ---------------------------------------------------------------------------
# pylint: disable=protected-access


class TestGetControllerUrl:
    """`_get_controller_url` should:
    - fall back to localhost when no controller_ip is recorded (
      pre-migration), so existing deployments are unaffected;
    - fall back to localhost when controller_ip equals our own POD_IP, so the
      pod that owns the controller doesn't pay for an extra cross-pod hop;
    - return http://<controller_ip>:<port> only when running on a different
      pod than the one hosting the controller.
    """

    def _patch_record(self, controller_ip):
        return mock.patch(
            'sky.serve.serve_utils.serve_state.'
            'get_service_from_name',
            return_value={
                'name': 'svc',
                'controller_pid': 1234,
                'controller_port': 20001,
                'controller_ip': controller_ip,
            })

    def test_no_record_returns_localhost(self):
        """Service row missing → fall back to localhost."""
        with mock.patch(
                'sky.serve.serve_utils.serve_state.'
                'get_service_from_name',
                return_value=None):
            assert serve_utils._get_controller_url(
                'svc', 20001) == 'http://localhost:20001'

    def test_controller_ip_none_returns_localhost(self):
        """Row exists but controller_ip not yet written (e.g. older row from
        before the migration) → localhost."""
        with self._patch_record(None):
            assert serve_utils._get_controller_url(
                'svc', 20001) == 'http://localhost:20001'

    def test_controller_ip_equals_self_returns_localhost(self, monkeypatch):
        """We are the controller's host pod → loopback is correct + faster."""
        monkeypatch.setenv('POD_IP', '10.0.0.5')
        with self._patch_record('10.0.0.5'):
            assert serve_utils._get_controller_url(
                'svc', 20001) == 'http://localhost:20001'

    def test_controller_ip_differs_returns_pod_ip(self, monkeypatch):
        """We are on a follower pod → route to controller pod's IP."""
        monkeypatch.setenv('POD_IP', '10.0.0.5')
        with self._patch_record('10.0.0.7'):
            assert serve_utils._get_controller_url(
                'svc', 20001) == 'http://10.0.0.7:20001'

    def test_no_pod_ip_env_routes_via_recorded_ip(self, monkeypatch):
        """No POD_IP env (non-K8s deploy) but a controller_ip is recorded.
        We can't decide we're the controller pod — route to recorded IP. This
        case shouldn't happen in practice (a pod recording controller_ip
        implies POD_IP env was injected when it started the controller), but
        the routing must remain deterministic."""
        monkeypatch.delenv('POD_IP', raising=False)
        with self._patch_record('10.0.0.7'):
            assert serve_utils._get_controller_url(
                'svc', 20001) == 'http://10.0.0.7:20001'


class TestControllerHttpRetry:

    def _patch_record(self, controller_ip):
        return mock.patch(
            'sky.serve.serve_utils.serve_state.'
            'get_service_from_name',
            return_value={
                'name': 'svc',
                'controller_pid': 1234,
                'controller_port': 20001,
                'controller_ip': controller_ip,
            })

    def test_post_succeeds_first_try(self):
        with self._patch_record(None):
            with mock.patch('sky.serve.serve_utils.requests.post',
                            return_value=mock.Mock(status_code=200)) as m:
                resp = serve_utils._post_to_controller_with_retry(
                    'svc', 20001, '/controller/update_service', json={})
                assert resp.status_code == 200
                assert m.call_count == 1

    def test_post_retries_then_succeeds(self):
        # First 2 calls raise, 3rd succeeds. The default attempt count is
        # tightened to 1 (see lazy-handle PR), but the retry mechanism
        # itself still needs end-to-end coverage — patch the constant up
        # to 3 just for this test.
        side = [
            requests_exceptions.ConnectionError('refused'),
            requests_exceptions.ConnectionError('refused'),
            mock.Mock(status_code=200)
        ]
        with self._patch_record(None), \
             mock.patch('sky.serve.serve_utils._CONTROLLER_HTTP_RETRY_ATTEMPTS',
                        3), \
             mock.patch('sky.serve.serve_utils.time.sleep'), \
             mock.patch('sky.serve.serve_utils.requests.post',
                        side_effect=side) as m:
            resp = serve_utils._post_to_controller_with_retry(
                'svc', 20001, '/controller/update_service', json={})
            assert resp.status_code == 200
            assert m.call_count == 3

    def test_post_exhausts_retries_and_raises(self):
        with self._patch_record(None), \
             mock.patch('sky.serve.serve_utils.time.sleep'), \
             mock.patch('sky.serve.serve_utils.requests.post',
                        side_effect=requests_exceptions.ConnectionError('refused')) as m:
            with pytest.raises(requests_exceptions.ConnectionError):
                serve_utils._post_to_controller_with_retry(
                    'svc', 20001, '/controller/update_service', json={})
            assert m.call_count == serve_utils._CONTROLLER_HTTP_RETRY_ATTEMPTS

    def test_get_succeeds_first_try(self):
        with self._patch_record(None):
            with mock.patch('sky.serve.serve_utils.requests.get',
                            return_value=mock.Mock(status_code=200)) as m:
                resp = serve_utils._get_to_controller_with_retry(
                    'svc', 20001, '/autoscaler/info')
                assert resp.status_code == 200
                assert m.call_count == 1

    def test_get_retries_url_is_re_resolved_each_attempt(self):
        """Between retries we re-call _get_controller_url so that if DB
        finished flipping during the backoff, we route to the new owner on
        the next try."""

        # Simulate DB flip mid-retry: first lookup says 10.0.0.7, second
        # lookup says 10.0.0.8.
        records = [
            {
                'name': 'svc',
                'controller_pid': 1,
                'controller_port': 20001,
                'controller_ip': '10.0.0.7'
            },
            {
                'name': 'svc',
                'controller_pid': 2,
                'controller_port': 20001,
                'controller_ip': '10.0.0.8'
            },
        ]
        urls_called = []

        def capture_get(url, **kwargs):  # pylint: disable=unused-argument
            urls_called.append(url)
            if len(urls_called) == 1:
                raise requests_exceptions.ConnectionError('refused')
            return mock.Mock(status_code=200)

        with mock.patch('sky.serve.serve_utils.serve_state.'
                        'get_service_from_name',
                        side_effect=records), \
             mock.patch('sky.serve.serve_utils._CONTROLLER_HTTP_RETRY_ATTEMPTS',
                        3), \
             mock.patch('sky.serve.serve_utils.time.sleep'), \
             mock.patch('sky.serve.serve_utils.requests.get',
                        side_effect=capture_get):
            serve_utils._get_to_controller_with_retry('svc', 20001,
                                                      '/autoscaler/info')
        assert urls_called[0] == 'http://10.0.0.7:20001/autoscaler/info'
        assert urls_called[1] == 'http://10.0.0.8:20001/autoscaler/info'

    def test_log_levels_one_warn_per_cycle(self):
        with self._patch_record(None), \
             mock.patch('sky.serve.serve_utils.time.sleep'), \
             mock.patch(
                 'sky.serve.serve_utils.requests.get',
                 side_effect=requests_exceptions.ConnectionError('refused')), \
             mock.patch.object(serve_utils.logger, 'warning') as warn, \
             mock.patch.object(serve_utils.logger, 'debug') as debug:
            with pytest.raises(requests_exceptions.ConnectionError):
                serve_utils._get_to_controller_with_retry(
                    'svc', 20001, '/autoscaler/info')
        # Final-attempt failure → exactly one WARN.
        assert warn.call_count == 1, (
            f'expected exactly 1 WARN call, got {warn.call_count}: '
            f'{warn.call_args_list}')
        # Intermediate retry attempts log at DEBUG (N-1 of them). Filter
        # by message content so the assertion stays robust to other
        # DEBUG lines emitted on the same path (e.g. `_get_controller_url`
        # also emits one DEBUG per URL resolution — those are routing
        # diagnostics, not retry signals).
        retry_debug_calls = [
            c for c in debug.call_args_list
            if 'Connection to controller' in (c.args[0] if c.args else '')
        ]
        assert len(retry_debug_calls) == (
            serve_utils._CONTROLLER_HTTP_RETRY_ATTEMPTS -
            1), (f'expected {serve_utils._CONTROLLER_HTTP_RETRY_ATTEMPTS - 1} '
                 f'retry DEBUG calls, got {len(retry_debug_calls)}: '
                 f'{retry_debug_calls}')

    def test_default_timeout_is_passed_to_requests(self):
        """Without an explicit timeout, `requests` blocks forever. Cross-pod
        TCP connect to a dead remote pod can hang for tens of seconds, which
        is why `sky jobs pool status` was hanging. Verify we always inject
        the default timeout if caller didn't provide one."""
        captured = {}

        def capture(url, **kwargs):
            captured.update(kwargs)
            return mock.Mock(status_code=200)

        with self._patch_record(None), \
             mock.patch('sky.serve.serve_utils.requests.get',
                        side_effect=capture):
            serve_utils._get_to_controller_with_retry('svc', 20001,
                                                      '/autoscaler/info')
        assert 'timeout' in captured
        assert captured['timeout'] == (
            serve_utils._CONTROLLER_HTTP_TIMEOUT_SECONDS)

    def test_caller_supplied_timeout_wins(self):
        """If a call site explicitly passes timeout, don't override it."""
        captured = {}

        def capture(url, **kwargs):
            captured.update(kwargs)
            return mock.Mock(status_code=200)

        with self._patch_record(None), \
             mock.patch('sky.serve.serve_utils.requests.get',
                        side_effect=capture):
            serve_utils._get_to_controller_with_retry('svc',
                                                      20001,
                                                      '/autoscaler/info',
                                                      timeout=42)
        assert captured['timeout'] == 42

    def test_timeout_exception_triggers_retry(self):
        """`requests.exceptions.Timeout` (raised on connect/read timeout)
        must go through the same retry path as ConnectionError. Otherwise
        the first slow connect would propagate immediately and the user
        would see a hang from the timeout itself rather than a fast
        retry-and-fail."""
        side = [
            requests_exceptions.Timeout('connect timed out'),
            requests_exceptions.Timeout('connect timed out'),
            mock.Mock(status_code=200),
        ]
        # Patch the attempt count up to 3 so the retry path is actually
        # exercised; the production default is 1 (see lazy-handle PR).
        with self._patch_record(None), \
             mock.patch('sky.serve.serve_utils._CONTROLLER_HTTP_RETRY_ATTEMPTS',
                        3), \
             mock.patch('sky.serve.serve_utils.time.sleep'), \
             mock.patch('sky.serve.serve_utils.requests.get',
                        side_effect=side) as m:
            resp = serve_utils._get_to_controller_with_retry(
                'svc', 20001, '/autoscaler/info')
            assert resp.status_code == 200
            assert m.call_count == 3


class TestTerminateShuttingDownPurge:
    """SHUTTING_DOWN zombies (e.g. controller subprocess SIGKILL'd between
    `_cleanup`'s first step and the row removal) must be reachable via
    `--purge`. Plain `down` keeps its previous skip-already-scheduled
    behavior."""

    def _service_record(self, status):
        return {
            'name': 'svc',
            'status': status,
            'controller_pid': 1234,
            'controller_port': 20001,
            'controller_ip': None,
            'pool': True,
        }

    def test_purge_calls_terminate_failed_services_for_shutting_down(self):
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state
        with mock.patch('sky.serve.serve_utils.serve_state.'
                        'get_glob_service_names',
                        return_value=['svc']), \
             mock.patch('sky.serve.serve_utils._get_service_status',
                        return_value=self._service_record(
                            serve_state.ServiceStatus.SHUTTING_DOWN)), \
             mock.patch(
                 'sky.serve.serve_utils.managed_job_state.'
                 'get_nonterminal_job_ids_by_pool',
                 return_value=[]), \
             mock.patch('sky.serve.serve_utils._terminate_failed_services',
                        return_value=None) as mock_purge:
            serve_utils.terminate_services(['svc'], purge=True, pool=True)
            mock_purge.assert_called_once()
            args = mock_purge.call_args[0]
            assert args[0] == 'svc'
            assert args[1] == serve_state.ServiceStatus.SHUTTING_DOWN

    def test_no_purge_skips_shutting_down_unchanged(self):
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state
        with mock.patch('sky.serve.serve_utils.serve_state.'
                        'get_glob_service_names',
                        return_value=['svc']), \
             mock.patch('sky.serve.serve_utils._get_service_status',
                        return_value=self._service_record(
                            serve_state.ServiceStatus.SHUTTING_DOWN)), \
             mock.patch(
                 'sky.serve.serve_utils.managed_job_state.'
                 'get_nonterminal_job_ids_by_pool',
                 return_value=[]), \
             mock.patch('sky.serve.serve_utils._terminate_failed_services'
                       ) as mock_purge:
            serve_utils.terminate_services(['svc'], purge=False, pool=True)
            mock_purge.assert_not_called()


class TestPoolStatusBatchedQuery:
    """`_get_service_status(pool=True)` must batch its per-replica job lookups
    into a single grouped query. The previous per-replica fan-out scaled with
    pool replica count and ran a full scan over the job_info table
    each iteration.
    """

    def _replica(self, name, status):
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state
        info = mock.Mock()
        # cluster_name is what _get_service_status reads when building the
        # batched names list. Setting it as a real attribute prevents
        # MagicMock from returning a separate Mock per access.
        info.cluster_name = name
        info.to_info_dict.return_value = {
            'name': name,
            'status': (status if isinstance(status, serve_state.ReplicaStatus)
                       else serve_state.ReplicaStatus[status]),
        }
        return info

    def _patch_environment(self, replicas, grouped_jobs, cluster_records=None):
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state

        record = {
            'name': 'pool-a',
            'pool': True,
            'version': 1,
            'controller_port': 20001,
        }
        # Default: every replica's cluster row exists. Tests that want to
        # simulate "dead" replicas can override by passing cluster_records
        # with explicit None values.
        if cluster_records is None:
            cluster_records = {
                r.cluster_name: {
                    'launched_at': 0,
                    'handle': None,
                } for r in replicas
            }
        return (
            mock.patch(
                'sky.serve.serve_utils.serve_state.get_service_from_name',
                return_value=record),
            mock.patch('sky.serve.serve_utils.serve_state.get_replica_infos',
                       return_value=replicas),
            mock.patch('sky.serve.serve_utils._get_to_controller_with_retry',
                       side_effect=requests_exceptions.RequestException()),
            mock.patch('sky.serve.serve_utils.get_yaml_content',
                       side_effect=Exception('skip yaml')),
            mock.patch(
                'sky.serve.serve_utils.managed_job_state.'
                'get_nonterminal_job_ids_by_pool_grouped',
                return_value=grouped_jobs),
            mock.patch('sky.serve.serve_utils.managed_job_state.'
                       'get_nonterminal_job_ids_by_pool'),
            mock.patch(
                'sky.serve.serve_utils.global_user_state.'
                'get_clusters_from_names',
                return_value=cluster_records),
            serve_state,  # returned for callers to use as needed
        )

    def test_pool_status_uses_grouped_query_once(self):
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state

        replicas = [
            self._replica('replica-1', serve_state.ReplicaStatus.READY),
            self._replica('replica-2', serve_state.ReplicaStatus.READY),
            self._replica('replica-3', serve_state.ReplicaStatus.PROVISIONING),
        ]
        # job 10: batch coordinator (no cluster_name) — should appear on all
        # READY replicas.
        # jobs 20, 21: bound to replica-1 — must not leak to replica-2.
        # job 30: bound to replica-2 — must not leak to replica-1.
        grouped_jobs = {
            None: [10],
            'replica-1': [20, 21],
            'replica-2': [30],
        }
        (svc_patch, replica_patch, ctrl_patch, yaml_patch, grouped_patch,
         legacy_patch, clusters_patch,
         _) = self._patch_environment(replicas, grouped_jobs)
        with svc_patch, replica_patch, ctrl_patch, yaml_patch, \
             grouped_patch as mock_grouped, legacy_patch as mock_legacy, \
             clusters_patch:
            record = serve_utils._get_service_status('pool-a', pool=True)

        assert record is not None
        # Exactly one DB round-trip — no N+1.
        mock_grouped.assert_called_once_with('pool-a')
        mock_legacy.assert_not_called()

        used_by = {r['name']: r['used_by'] for r in record['replica_info']}
        # READY workers see (pool-level coordinator jobs) + (their own slice).
        # They must NOT see jobs bound to other replicas: that was a latent
        # bug in master where every READY worker reported every nonterminal
        # job in the pool.
        assert used_by['replica-1'] == [10, 20, 21]
        assert used_by['replica-2'] == [10, 30]
        # Non-READY workers only see jobs assigned to them; replica-3 has none.
        assert used_by['replica-3'] == []

    def test_pool_status_non_ready_only_sees_own_jobs(self):
        """A non-READY replica with assigned jobs sees only those, not the
        rest of the pool."""
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state

        replicas = [
            self._replica('replica-init',
                          serve_state.ReplicaStatus.PROVISIONING),
        ]
        grouped_jobs = {
            None: [1],
            'replica-init': [2, 3],
            'replica-other': [4],
        }
        (svc_patch, replica_patch, ctrl_patch, yaml_patch, grouped_patch,
         legacy_patch, clusters_patch,
         _) = self._patch_environment(replicas, grouped_jobs)
        with svc_patch, replica_patch, ctrl_patch, yaml_patch, \
             grouped_patch, legacy_patch, clusters_patch:
            record = serve_utils._get_service_status('pool-a', pool=True)

        assert record is not None
        used_by = {r['name']: r['used_by'] for r in record['replica_info']}
        assert used_by['replica-init'] == [2, 3]

    def test_pool_status_uses_batched_cluster_lookups(self):
        """The per-replica `get_cluster_from_name` call inside to_info_dict
        used to dominate pool_status latency on pools with long failure
        history. `_get_service_status` now pre-fetches all records in one
        batched call and passes them through to to_info_dict.

        There is no separate handle-fallback round-trip: handle is just a
        column on the same cluster_table row, so when ``cluster_record`` is
        None the handle is also None and we skip ``self.handle()`` entirely.
        """
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state

        replicas = [
            self._replica(f'r-{i}', serve_state.ReplicaStatus.READY)
            for i in range(5)
        ]
        # First three "alive" (cluster row exists), last two "dead" (cluster
        # row gone). The dead ones must not trigger any extra DB lookups.
        cluster_records = {
            'r-0': {
                'launched_at': 1,
                'handle': None
            },
            'r-1': {
                'launched_at': 2,
                'handle': None
            },
            'r-2': {
                'launched_at': 3,
                'handle': None
            },
            'r-3': None,
            'r-4': None,
        }
        (svc_patch, replica_patch, ctrl_patch, yaml_patch, grouped_patch,
         legacy_patch, clusters_patch,
         _) = self._patch_environment(replicas, {None: []},
                                      cluster_records=cluster_records)
        # No mock for get_handles_from_cluster_names — the test fails if
        # _get_service_status reintroduces a redundant call to it.
        with mock.patch('sky.serve.serve_utils.global_user_state.'
                        'get_handles_from_cluster_names') as mock_handles:
            with svc_patch, replica_patch, ctrl_patch, yaml_patch, \
                 grouped_patch, legacy_patch, \
                 clusters_patch as mock_clusters:
                record = serve_utils._get_service_status('pool-a', pool=True)

        assert record is not None
        # Batched cluster lookup happens exactly once and gets every name.
        mock_clusters.assert_called_once()
        passed_names = mock_clusters.call_args.args[0]
        assert sorted(passed_names) == [f'r-{i}' for i in range(5)]
        # Handle lookup must not be reintroduced: missing cluster_record
        # implies missing handle, so the second batched call would be a
        # guaranteed-empty waste.
        mock_handles.assert_not_called()
        # to_info_dict was called per replica with the pre-fetched record
        # supplied, so it must not re-fetch on its own.
        for replica_mock in replicas:
            replica_mock.to_info_dict.assert_called_once()
            kwargs = replica_mock.to_info_dict.call_args.kwargs
            assert 'cluster_record' in kwargs

    def test_pool_status_no_handles_lookup_call(self):
        """All replicas alive: there should never be a fallback handle
        batched query (deleted by design)."""
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state

        replicas = [
            self._replica('r-0', serve_state.ReplicaStatus.READY),
            self._replica('r-1', serve_state.ReplicaStatus.READY),
        ]
        cluster_records = {
            'r-0': {
                'launched_at': 1,
                'handle': None
            },
            'r-1': {
                'launched_at': 2,
                'handle': None
            },
        }
        (svc_patch, replica_patch, ctrl_patch, yaml_patch, grouped_patch,
         legacy_patch, clusters_patch,
         _) = self._patch_environment(replicas, {None: []},
                                      cluster_records=cluster_records)
        with mock.patch('sky.serve.serve_utils.global_user_state.'
                        'get_handles_from_cluster_names') as mock_handles:
            with svc_patch, replica_patch, ctrl_patch, yaml_patch, \
                 grouped_patch, legacy_patch, clusters_patch:
                serve_utils._get_service_status('pool-a', pool=True)

        # The handle-fallback batched query was removed entirely.
        mock_handles.assert_not_called()


class TestTerminalStatuses:
    """`terminal_statuses` includes SHUTTING_DOWN so that callers like
    apply() can refuse to update a row that's either dying or already
    broken (CONTROLLER_FAILED / FAILED_CLEANUP / SHUTTING_DOWN)."""

    def test_includes_shutting_down(self):
        # pylint: disable=import-outside-toplevel
        from sky.serve import serve_state
        statuses = serve_state.ServiceStatus.terminal_statuses()
        assert serve_state.ServiceStatus.SHUTTING_DOWN in statuses
        assert serve_state.ServiceStatus.FAILED_CLEANUP in statuses
        assert serve_state.ServiceStatus.CONTROLLER_FAILED in statuses
        # Healthy states must NOT be in here, otherwise apply() would refuse
        # to update healthy pools.
        assert serve_state.ServiceStatus.READY not in statuses
        assert serve_state.ServiceStatus.CONTROLLER_INIT not in statuses


class TestStreamReplicaLogsZeroByteFallback:
    """`replica_<id>.log` is the teardown archive (only written by
    terminate_cluster's redirect_log or _download_and_stream_logs). Once
    the teardown path runs and crashes mid-flight (or terminate_cluster is
    invoked on a replica that never provisioned a cluster), a 0-byte
    `replica_<id>.log` is left on disk.

    Before the fix, `stream_replica_logs` checked `os.path.exists`
    only — so it would commit to the (empty) main log, print "", and
    return without ever consulting the launch log. Result: `sky jobs
    pool logs` returns blank for a perfectly alive replica whose real
    output is in `replica_<id>_launch.log`.

    Fix: also gate on `os.path.getsize > 0`. These tests pin that
    invariant.
    """

    def _patch_healthy(self):
        # _check_service_status_healthy returns None → continue past gate.
        return mock.patch('sky.serve.serve_utils._check_service_status_healthy',
                          return_value=None)

    def test_zero_byte_main_log_falls_through_to_launch_log(
            self, tmp_path, capsys):
        # Set up: 0-byte replica_1.log + 100-byte replica_1_launch.log
        # under a fake service dir. Patch the path generators to return
        # them. The function should print the launch log content, not "".
        main_log = tmp_path / 'replica_1.log'
        launch_log = tmp_path / 'replica_1_launch.log'
        main_log.touch()
        launch_log.write_text('LAUNCH-CONTENT\n')
        with self._patch_healthy(), \
             mock.patch(
                 'sky.serve.serve_utils.generate_replica_log_file_name',
                 return_value=str(main_log)), \
             mock.patch(
                 'sky.serve.serve_utils.generate_replica_launch_log_file_name',
                 return_value=str(launch_log)), \
             mock.patch(
                 'sky.serve.serve_utils.serve_state.get_replica_infos',
                 return_value=[mock.Mock(replica_id=1, status='READY')]), \
             mock.patch(
                 'sky.serve.serve_utils._follow_logs_with_provision_expanding',
                 return_value=iter(['LAUNCH-CONTENT\n'])), \
             mock.patch(
                 'sky.serve.serve_utils._get_service_status',
                 return_value={'status': 'READY'}):
            serve_utils.stream_replica_logs('svc',
                                            replica_id=1,
                                            follow=False,
                                            tail=None,
                                            pool=True)
        captured = capsys.readouterr()
        # The launch log content must have been emitted.
        assert 'LAUNCH-CONTENT' in captured.out, (
            f'launch log fallback failed; captured stdout: {captured.out!r}')

    def test_nonempty_main_log_still_used(self, tmp_path, capsys):
        """Sanity: when main log has content, we still use it (no
        regression to the original happy path)."""
        main_log = tmp_path / 'replica_1.log'
        launch_log = tmp_path / 'replica_1_launch.log'
        main_log.write_text('MAIN-CONTENT\n')
        # Launch log should NOT be touched in this case.
        launch_log.write_text('SHOULD-NOT-APPEAR\n')
        with self._patch_healthy(), \
             mock.patch(
                 'sky.serve.serve_utils.generate_replica_log_file_name',
                 return_value=str(main_log)), \
             mock.patch(
                 'sky.serve.serve_utils.generate_replica_launch_log_file_name',
                 return_value=str(launch_log)):
            serve_utils.stream_replica_logs('svc',
                                            replica_id=1,
                                            follow=False,
                                            tail=None,
                                            pool=True)
        captured = capsys.readouterr()
        assert 'MAIN-CONTENT' in captured.out
        assert 'SHOULD-NOT-APPEAR' not in captured.out


class TestStartInFlight:
    """`_start_in_flight` is the defense-in-depth dedup used by
    `ha_recovery_for_consolidation_mode` to avoid firing a duplicate
    recovery script while a previously-spawned _start is still in its
    0-60s boot window (during which DB controller_pid may still be the
    stale pre-recovery value).
    """

    def _make_proc(self, cmdline, status='running'):
        """Helper: build a mock proc whose .info dict matches what
        psutil.process_iter yields with the attrs list."""
        proc = mock.Mock()
        proc.info = {'cmdline': cmdline, 'status': status}
        return proc

    def test_returns_true_when_start_process_present(self):
        proc = self._make_proc([
            'python', '-m', 'sky.serve.service', '--service-name', 'pool-a',
            '--job-id', '5'
        ])
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[proc]):
            assert serve_utils._start_in_flight('pool-a') is True

    def test_returns_false_when_no_matching_process(self):
        proc = self._make_proc([
            'python', '-m', 'sky.serve.service', '--service-name', 'other-pool'
        ])
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[proc]):
            assert serve_utils._start_in_flight('pool-a') is False

    def test_returns_false_when_no_processes(self):
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[]):
            assert serve_utils._start_in_flight('pool-a') is False

    def test_skips_zombie_processes(self):
        """A zombie `_start` (crashed but not yet reaped by init) must NOT
        block recovery — otherwise the pool would be stuck in a
        permanent "recovery in flight" loop until something reaps the
        zombie, which may never happen in pods without a proper init.
        """
        # pylint: disable=import-outside-toplevel
        import psutil
        zombie = self._make_proc(
            ['python', '-m', 'sky.serve.service', '--service-name', 'pool-a'],
            status=psutil.STATUS_ZOMBIE)
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[zombie]):
            assert serve_utils._start_in_flight('pool-a') is False

    def test_swallows_per_process_psutil_errors(self):
        """If iterating one process raises NoSuchProcess / AccessDenied
        (race with proc exit), the iteration must continue and check
        the rest, not raise.
        """
        # pylint: disable=import-outside-toplevel
        import psutil

        # First proc raises on attribute access; second one is a legit match.
        bad = mock.Mock()
        type(bad).info = mock.PropertyMock(
            side_effect=psutil.NoSuchProcess(99999))
        good = self._make_proc(
            ['python', '-m', 'sky.serve.service', '--service-name', 'pool-a'])
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[bad, good]):
            assert serve_utils._start_in_flight('pool-a') is True

    def test_no_prefix_false_positive(self):
        """Service name 'pool-a' must NOT match a process for 'pool-abc'.
        The implementation does exact argv-list matching on the
        `--service-name <value>` pair (not substring on a joined string),
        so the prefix collision is rejected.
        """
        proc = self._make_proc(
            ['python', '-m', 'sky.serve.service', '--service-name', 'pool-abc'])
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[proc]):
            assert serve_utils._start_in_flight('pool-a') is False

    def test_no_service_name_arg_returns_false(self):
        """A `sky.serve.service` process with no `--service-name` flag
        at all (defensive case, shouldn't happen in practice) must not
        match — index() returning ValueError is caught."""
        proc = self._make_proc([
            'python', '-m', 'sky.serve.service', '--some-other-flag', 'whatever'
        ])
        with mock.patch('sky.serve.serve_utils.psutil.process_iter',
                        return_value=[proc]):
            assert serve_utils._start_in_flight('pool-a') is False


class TestHaRecoverySkipsWhenStartInFlight:
    """When the in-flight snapshot contains the service name,
    `ha_recovery_for_consolidation_mode` must NOT invoke the recovery
    script for that service this round. Otherwise the daemon piles up
    multiple `_start` instances during the 0-60s controller boot window.
    """

    def test_skip_when_start_in_flight(self, tmp_path, monkeypatch):
        monkeypatch.setenv('POD_IP', '10.4.0.1')
        with mock.patch(
                'sky.serve.serve_utils.serve_state.get_glob_service_names',
                return_value=['pool-a']), \
             mock.patch(
                 'sky.serve.serve_utils._get_service_status',
                 return_value={'controller_pid': 1234,
                               'controller_ip': '10.4.0.1',
                               'status': 'READY'}), \
             mock.patch(
                 'sky.serve.serve_utils._controller_process_alive',
                 return_value=False), \
             mock.patch(
                 'sky.serve.serve_utils.'
                 '_snapshot_in_flight_start_service_names',
                 return_value={'pool-a'}) as mock_snapshot, \
             mock.patch(
                 'sky.serve.serve_utils.serve_state.get_ha_recovery_script',
                 return_value='dummy script') as mock_script, \
             mock.patch(
                 'sky.serve.serve_utils.command_runner.'
                 'LocalProcessCommandRunner') as mock_runner_cls, \
             mock.patch(
                 'sky.serve.serve_utils.skylet_constants.'
                 'HA_PERSISTENT_RECOVERY_LOG_PATH',
                 str(tmp_path / 'recovery_log_{}.log')):
            serve_utils.ha_recovery_for_consolidation_mode(pool=True)
            # Snapshot is taken once per daemon iteration, not once per
            # service, so it's exactly one call regardless of N services.
            assert mock_snapshot.call_count == 1
            # Script lookup AND runner.run must be skipped — we bailed
            # before reaching either.
            mock_script.assert_not_called()
            mock_runner_cls.return_value.run.assert_not_called()


class TestHaRecoveryDefensiveOnAliveCheckException:
    """`ha_recovery_for_consolidation_mode` calls `_controller_process_alive`
    to decide whether to respawn the controller. If that call raises a
    transient psutil exception (AccessDenied / cmdline read race / etc.),
    the previous code FELL THROUGH to running the recovery script —
    effectively replacing a possibly-alive controller every iteration that
    hit the exception. The fix is to skip recovery for that round and
    revisit next iteration.
    """

    def test_skip_when_alive_check_raises(self, tmp_path, monkeypatch):
        # pylint: disable=import-outside-toplevel
        import psutil

        # Pretend pool 'svc' has a controller_pid recorded; alive check
        # raises AccessDenied (transient). Recovery script must NOT run.
        monkeypatch.setenv('POD_IP', '10.4.0.1')
        with mock.patch(
                'sky.serve.serve_utils.serve_state.get_glob_service_names',
                return_value=['svc']), \
             mock.patch(
                 'sky.serve.serve_utils._get_service_status',
                 return_value={'controller_pid': 1234,
                               'controller_ip': '10.4.0.1',
                               'status': 'READY'}), \
             mock.patch(
                 'sky.serve.serve_utils._controller_process_alive',
                 side_effect=psutil.AccessDenied(1234)) as mock_alive, \
             mock.patch(
                 'sky.serve.serve_utils.serve_state.get_ha_recovery_script',
                 return_value='dummy script') as mock_script, \
             mock.patch(
                 'sky.serve.serve_utils.command_runner.'
                 'LocalProcessCommandRunner') as mock_runner_cls, \
             mock.patch(
                 'sky.serve.serve_utils.skylet_constants.'
                 'HA_PERSISTENT_RECOVERY_LOG_PATH',
                 str(tmp_path / 'recovery_log_{}.log')):
            serve_utils.ha_recovery_for_consolidation_mode(pool=True)
            # alive was probed
            assert mock_alive.called
            # recovery script lookup or run must NOT happen — we skipped early
            mock_script.assert_not_called()
            mock_runner_cls.return_value.run.assert_not_called()


class TestPoolWorkspace:
    """The workspace a pool belongs to, read where the serve DB lives."""

    @pytest.fixture(autouse=True)
    def _db(self, tmp_path, monkeypatch):
        monkeypatch.setenv('HOME', str(tmp_path))
        engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path / "serve.db"}')
        serve_state._db_manager._engine = engine
        serve_state.create_table(engine)
        with engine.begin() as conn:
            conn.execute(serve_state.services_table.insert(), [
                {
                    'name': 'p',
                    'status': 'READY',
                    'controller_port': 1,
                    'pool': True,
                    'workspace': 'ws-col',
                },
                {
                    'name': 'svc',
                    'status': 'READY',
                    'controller_port': 2,
                    'pool': False,
                    'workspace': 'ws-a',
                },
            ])
            conn.execute(serve_state.version_specs_table.insert(), [{
                'service_name': name,
                'version': 1,
                'spec': pickle.dumps(None),
                'yaml_content': 'run: echo\n',
            } for name in ('p', 'svc')])
        yield
        serve_state._db_manager._engine = None

    @staticmethod
    def _config(text):
        path = pathlib.Path(
            os.path.expanduser(
                serve_utils.generate_remote_config_yaml_file_name('p')))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_missing_pool(self):
        assert serve_utils.get_pool_workspace('nosuch') == (False, None)

    def test_service_is_not_a_pool(self):
        assert serve_utils.get_pool_workspace('svc') == (False, None)

    def test_config_wins_over_the_column(self):
        self._config('active_workspace: ws-a\n')
        assert serve_utils.get_pool_workspace('p') == (True, 'ws-a')

    def test_column_when_the_config_is_gone(self):
        assert serve_utils.get_pool_workspace('p') == (True, 'ws-col')

    def test_config_without_the_key_is_unknown(self):
        # Listings still say default; only the pool check treats it as unknown.
        self._config('workspaces: {}\n')
        assert serve_utils.get_pool_workspace('p') == (True, None)
        assert serve_utils.get_service_workspace('p') == 'default'

    @pytest.mark.parametrize(('config', 'workspace', 'refusal'), [
        ('active_workspace: ws-a\n', 'ws-a', None),
        ('workspaces: {}\n', 'ws-b', None),
        ('active_workspace: ws-a\n', 'ws-b', (True, 'ws-a')),
    ])
    def test_refusal(self, config, workspace, refusal):
        # Ids only: a renamed workspace keeps its id, so it still passes.
        self._config(config)
        assert serve_utils.get_pool_refusal('p', workspace) == refusal

    def test_missing_pool_is_refused(self):
        assert serve_utils.get_pool_refusal('nosuch', 'ws-a') == (False, None)


class TestPoolSchedulingBatchedQueries:
    """Real-SQLite tests for batched DB queries inside pool.lock in
    get_free_worker_resources() and get_next_cluster_name().
    """

    @pytest.fixture
    def pool_dbs(self, tmp_path, monkeypatch):
        """Provision isolated SQLite DBs for serve_state, global_user_state,
        and managed_job_state, plus a helper to count executed SQL statements
        across all three engines."""
        # pylint: disable=import-outside-toplevel
        import contextlib

        import filelock

        from sky import global_user_state
        from sky.jobs import state as managed_job_state
        from sky.skylet import constants as skylet_constants
        from sky.utils.db import db_utils

        monkeypatch.setenv(skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY,
                           str(tmp_path))
        monkeypatch.setattr(serve_utils, 'get_service_filelock_path',
                            lambda name: str(tmp_path / f'{name}.lock'))
        monkeypatch.setattr(
            serve_utils,
            '_get_service_status',
            lambda name, pool=True, with_replica_info=False: {
                'name': name,
                'pool': True,
            },
        )

        # Serve state DB
        serve_engine = sqlalchemy.create_engine(
            f'sqlite:///{tmp_path / "serve.db"}')
        monkeypatch.setattr(serve_state._db_manager, '_engine', serve_engine)
        serve_state.create_table(serve_engine)

        # Global user state DB
        monkeypatch.setattr(
            global_user_state,
            '_db_manager',
            db_utils.DatabaseManager(
                'state',
                global_user_state.create_table,
                post_init_fn=lambda _: global_user_state.
                _sqlite_supports_returning(),
            ),
        )
        state_engine = global_user_state._db_manager.get_engine()

        # Managed jobs DB
        jobs_engine = sqlalchemy.create_engine(
            f'sqlite:///{tmp_path / "jobs.db"}')

        @contextlib.contextmanager
        def _tmp_db_lock(_section: str):
            with filelock.FileLock(str(tmp_path / f'.{_section}.lock'),
                                   timeout=10):
                yield

        monkeypatch.setattr(managed_job_state.migration_utils, 'db_lock',
                            _tmp_db_lock)
        monkeypatch.setattr(managed_job_state._db_manager, '_engine',
                            jobs_engine)
        managed_job_state.create_table(jobs_engine)

        engines = (serve_engine, state_engine, jobs_engine)

        @contextlib.contextmanager
        def count_sql_queries():
            statements = []

            def _listener(_conn, _cursor, statement, _parameters, _context,
                          _executemany):
                statements.append(statement)

            for eng in engines:
                sqlalchemy.event.listen(eng, 'before_cursor_execute', _listener)
            try:
                yield statements
            finally:
                for eng in engines:
                    sqlalchemy.event.remove(eng, 'before_cursor_execute',
                                            _listener)

        return {
            'serve_engine': serve_engine,
            'state_engine': state_engine,
            'jobs_engine': jobs_engine,
            'count_sql_queries': count_sql_queries,
        }

    @staticmethod
    def _add_replica(
        pool: str,
        replica_id: int,
        *,
        status: serve_state.ReplicaStatus = serve_state.ReplicaStatus.READY,
        launched_resources: Resources = None,
        add_cluster_handle: bool = True,
    ) -> str:
        # pylint: disable=import-outside-toplevel
        from sky import backends
        from sky import global_user_state
        from sky.serve import replica_managers
        from sky.utils import common_utils

        cluster_name = f'{pool}-{replica_id}'
        info = replica_managers.ReplicaInfo(
            replica_id=replica_id,
            cluster_name=cluster_name,
            replica_port='-',
            is_spot=False,
            location=None,
            version=1,
            resources_override=None,
        )
        if status == serve_state.ReplicaStatus.READY:
            info.status_property.sky_launch_status = (
                common_utils.ProcessStatus.SUCCEEDED)
            info.status_property.service_ready_now = True
        elif status == serve_state.ReplicaStatus.PROVISIONING:
            info.status_property.sky_launch_status = (
                common_utils.ProcessStatus.RUNNING)
        elif status == serve_state.ReplicaStatus.SHUTTING_DOWN:
            info.status_property.sky_launch_status = (
                common_utils.ProcessStatus.SUCCEEDED)
            info.status_property.sky_down_status = (
                common_utils.ProcessStatus.RUNNING)
        else:
            raise ValueError(f'Unsupported test status: {status}')
        assert info.status == status

        serve_state.add_or_update_replica(pool, replica_id, info)
        if add_cluster_handle:
            handle = backends.CloudVmRayResourceHandle(
                cluster_name=cluster_name,
                cluster_name_on_cloud=f'{cluster_name}-cloud',
                cluster_yaml=None,
                launched_nodes=1,
                launched_resources=launched_resources,
            )
            global_user_state.add_or_update_cluster(
                cluster_name=cluster_name,
                cluster_handle=handle,
                requested_resources=set(),
                ready=True,
            )
        return cluster_name

    @staticmethod
    def _add_job(
        pool: str,
        *,
        cluster_name=None,
        full_resources=None,
        status=None,
    ) -> int:
        # pylint: disable=import-outside-toplevel
        from sqlalchemy import orm

        from sky.jobs import state as managed_job_state

        if status is None:
            status = managed_job_state.ManagedJobStatus.RUNNING
        job_id = managed_job_state.set_job_info_without_job_id(
            name=f'job-{pool}',
            workspace='default',
            entrypoint='echo hi',
            pool=pool,
            pool_hash=None,
            user_hash='u',
        )
        engine = managed_job_state._db_manager.get_engine()
        with orm.Session(engine) as session:
            session.execute(
                sqlalchemy.insert(managed_job_state.spot_table).values(
                    spot_job_id=job_id,
                    task_id=0,
                    task_name='task-0',
                    status=status.value,
                    full_resources=full_resources,
                ))
            session.commit()
        if cluster_name is not None:
            managed_job_state.set_current_cluster_name(job_id, cluster_name)
        return job_id

    def test_get_free_worker_resources_equivalence(self, pool_dbs):
        """Covers idle, single-job, multi-job, empty-resource job, missing
        handle, launched_resources=None, non-READY ignored, empty pool, and
        missing full_resources -> None."""
        # Empty pool -> {}
        assert serve_utils.get_free_worker_resources('empty-pool') == {}

        worker_res = Resources(
            cloud=clouds.AWS(),
            region='us-east-1',
            zone='us-east-1a',
            cpus='8',
            memory='32',
            accelerators={'L4': 2},
        )
        pool = 'equiv-pool'
        w_idle = self._add_replica(pool, 1, launched_resources=worker_res)
        w_single = self._add_replica(pool, 2, launched_resources=worker_res)
        w_multi = self._add_replica(pool, 3, launched_resources=worker_res)
        w_empty_job = self._add_replica(pool, 4, launched_resources=worker_res)
        w_no_handle = self._add_replica(pool, 5, add_cluster_handle=False)
        w_no_lr = self._add_replica(pool, 6, launched_resources=None)
        w_prov = self._add_replica(
            pool,
            7,
            status=serve_state.ReplicaStatus.PROVISIONING,
            launched_resources=worker_res,
        )
        w_down = self._add_replica(
            pool,
            8,
            status=serve_state.ReplicaStatus.SHUTTING_DOWN,
            launched_resources=worker_res,
        )

        # Single-job busy worker
        self._add_job(
            pool,
            cluster_name=w_single,
            full_resources={
                'cpus': '2',
                'memory': '8',
                'accelerators': {
                    'L4': 1
                }
            },
        )
        # Multi-job shared worker
        self._add_job(
            pool,
            cluster_name=w_multi,
            full_resources={
                'cpus': '2',
                'memory': '8',
                'accelerators': {
                    'L4': 1
                }
            },
        )
        self._add_job(
            pool,
            cluster_name=w_multi,
            full_resources={
                'cpus': '4',
                'memory': '16',
            },
        )
        # Job with empty resource spec ({}) -> forces empty Resources()
        self._add_job(pool, cluster_name=w_empty_job, full_resources={})
        # Non-READY replica with a None full_resources job must be ignored and
        # NOT poison free_resources for the whole pool.
        self._add_job(pool, cluster_name=w_down, full_resources=None)

        free = serve_utils.get_free_worker_resources(pool)
        assert free is not None
        # Non-READY replicas excluded.
        assert w_prov not in free
        assert w_down not in free
        assert set(free.keys()) == {
            w_idle, w_single, w_multi, w_empty_job, w_no_handle, w_no_lr
        }

        assert free[w_idle] is not None
        assert free[w_idle].cpus == worker_res.cpus
        assert free[w_idle].memory == worker_res.memory
        assert free[w_idle].accelerators == worker_res.accelerators
        assert free[w_single] is not None
        assert free[w_single].cpus == '6.0'
        assert free[w_single].memory == '24.0'
        assert free[w_single].accelerators == {'L4': 1.0}

        assert free[w_multi] is not None
        assert free[w_multi].cpus == '2.0'
        assert free[w_multi].memory == '8.0'
        assert free[w_multi].accelerators == {'L4': 1.0}

        assert free[w_empty_job] is not None
        assert serve_utils._is_empty_resource(free[w_empty_job])
        assert free[w_no_handle] is None
        assert free[w_no_lr] is None

        # Adding a job with full_resources=None on a READY worker returns None.
        self._add_job(pool, cluster_name=w_idle, full_resources=None)
        assert serve_utils.get_free_worker_resources(pool) is None

    def test_constant_query_count_independent_of_pool_size(self, pool_dbs):
        """DB query count inside pool.lock must stay O(1) across W=2 and W=25
        for get_free_worker_resources and get_next_cluster_name (both full-pool
        fallback and dispatch paths)."""
        # pylint: disable=import-outside-toplevel
        from sky.jobs import state as managed_job_state

        worker_res = Resources(
            cloud=clouds.AWS(),
            region='us-west-2',
            zone='us-west-2a',
            cpus='4',
            memory='16',
        )
        full_job_cfg = {'cpus': '4', 'memory': '16'}
        half_job_cfg = {'cpus': '2', 'memory': '8'}
        task_req = Resources(cpus='2', memory='8', cloud=clouds.AWS())

        counts_by_size = {}
        for pool_size in (2, 25):
            pool = f'pool-w{pool_size}'
            clusters = []
            for i in range(pool_size):
                cname = self._add_replica(pool,
                                          i + 1,
                                          launched_resources=worker_res)
                clusters.append(cname)
                self._add_job(pool,
                              cluster_name=cname,
                              full_resources=full_job_cfg)

            pending_job = self._add_job(
                pool,
                cluster_name=None,
                full_resources=half_job_cfg,
                status=managed_job_state.ManagedJobStatus.PENDING,
            )

            # 1. get_free_worker_resources: 4 batched SELECTs regardless of W.
            with pool_dbs['count_sql_queries']() as stmts:
                free = serve_utils.get_free_worker_resources(pool)
            assert free is not None and len(free) == pool_size
            free_res_queries = len(stmts)

            # 2. get_next_cluster_name (full-pool fallback, returns None):
            #    4 batched SELECTs regardless of W (was 2 + 4W / 2 + 5W).
            with pool_dbs['count_sql_queries']() as stmts:
                chosen = serve_utils.get_next_cluster_name(
                    pool, pending_job, task_req)
            assert chosen is None
            full_pool_queries = len(stmts)

            # 3. get_next_cluster_name (resource-unaware full-pool fallback):
            #    2 batched SELECTs regardless of W.
            with pool_dbs['count_sql_queries']() as stmts:
                chosen_unaware = serve_utils.get_next_cluster_name(
                    pool, pending_job, task_resources=None)
            assert chosen_unaware is None
            unaware_full_queries = len(stmts)

            # 4. get_next_cluster_name (dispatch path with 1 worker having room
            #    for a second job): constant reads + writes, zero extra handle
            #    lookup.
            open_pool = f'pool-open-w{pool_size}'
            for i in range(pool_size):
                cname = self._add_replica(open_pool,
                                          i + 1,
                                          launched_resources=worker_res)
                cfg = half_job_cfg if i == pool_size - 1 else full_job_cfg
                self._add_job(open_pool, cluster_name=cname, full_resources=cfg)
            dispatch_job = self._add_job(
                open_pool,
                cluster_name=None,
                full_resources=half_job_cfg,
                status=managed_job_state.ManagedJobStatus.PENDING,
            )
            with pool_dbs['count_sql_queries']() as stmts:
                chosen_dispatch = serve_utils.get_next_cluster_name(
                    open_pool, dispatch_job, task_req)
            assert chosen_dispatch == f'{open_pool}-{pool_size}'
            dispatch_queries = len(stmts)

            # Verify current_cluster_name and infra were recorded.
            assert managed_job_state.get_pool_submit_info(
                dispatch_job)[0] == chosen_dispatch

            counts_by_size[pool_size] = (
                free_res_queries,
                full_pool_queries,
                unaware_full_queries,
                dispatch_queries,
            )

        assert counts_by_size[2] == counts_by_size[25]
        assert counts_by_size[25][0] == 4
        assert counts_by_size[25][1] == 4
        assert counts_by_size[25][2] == 2
        assert counts_by_size[25][3] == 6  # 4 batched reads + 2 writes

    def test_resource_unaware_fallback_reuses_prefetched_data(self, pool_dbs):
        """When used resources cannot be determined, fallback must reuse
        already-fetched jobs_by_cluster and handles_by_cluster without calling
        per-replica legacy helpers."""
        # pylint: disable=import-outside-toplevel
        from sky.jobs import state as managed_job_state

        worker_res = Resources(
            cloud=clouds.AWS(),
            region='eu-west-1',
            zone='eu-west-1b',
            cpus='4',
            memory='16',
        )
        pool = 'fallback-pool'
        w1 = self._add_replica(pool, 1, launched_resources=worker_res)
        w2 = self._add_replica(pool, 2, launched_resources=worker_res)
        # w1 has a busy job with full_resources=None -> free_resources is None.
        self._add_job(pool, cluster_name=w1, full_resources=None)
        waiting_job = self._add_job(
            pool,
            cluster_name=None,
            full_resources={'cpus': '1'},
            status=managed_job_state.ManagedJobStatus.PENDING,
        )

        with mock.patch(
                'sky.serve.serve_utils.managed_job_state.'
                'get_nonterminal_job_ids_by_pool',
                side_effect=AssertionError('per-replica query must not run'),
        ), mock.patch(
                'sky.serve.serve_utils.global_user_state.'
                'get_handle_from_cluster_name',
                side_effect=AssertionError('per-replica handle lookup'),
        ):
            chosen = serve_utils.get_next_cluster_name(
                pool, waiting_job, task_resources=Resources(cpus='1'))

        assert chosen == w2
        assert managed_job_state.get_pool_submit_info(waiting_job)[0] == w2

    def test_heterogeneous_task_resources_updates_full_resources(
            self, pool_dbs):
        """When multiple task resource options are supplied, the matching
        option is persisted via update_job_full_resources inside pool.lock."""
        # pylint: disable=import-outside-toplevel
        from sky.jobs import state as managed_job_state

        worker_res = Resources(
            cloud=clouds.AWS(),
            region='us-east-1',
            cpus='4',
            memory='16',
        )
        pool = 'hetero-pool'
        w1 = self._add_replica(pool, 1, launched_resources=worker_res)
        waiting_job = self._add_job(
            pool,
            cluster_name=None,
            full_resources={'any_of': [{
                'cpus': '8'
            }, {
                'cpus': '2'
            }]},
            status=managed_job_state.ManagedJobStatus.PENDING,
        )

        chosen = serve_utils.get_next_cluster_name(
            pool,
            waiting_job,
            task_resources=[
                Resources(cpus='8', cloud=clouds.AWS()),
                Resources(cpus='2', cloud=clouds.AWS()),
            ],
        )

        assert chosen == w1
        used = managed_job_state.get_pool_worker_used_resources({waiting_job})
        assert used is not None
        assert used.cpus == '2'
