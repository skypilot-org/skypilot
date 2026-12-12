"""Tests for sky/serve/replica_managers.py.

Currently focused on `SkyPilotReplicaManager.__init__` startup ordering:
the daemon threads (especially `_job_status_fetcher`) must NOT race the
main thread for `self.lock` before `_recover_replica_operations` runs.
"""
import threading
from unittest import mock

import pytest

from sky import exceptions
from sky.serve import replica_managers


def test_unsupported_only_launch_stops_replica_launch_retries(
        monkeypatch, tmp_path):
    """No candidate can serve the request, so retrying cannot help."""
    monkeypatch.setattr(replica_managers.context, 'get', mock.MagicMock())
    monkeypatch.setattr(replica_managers.task_lib.Task, 'from_yaml_str',
                        mock.Mock(return_value=mock.Mock()))
    launch = mock.Mock(return_value='request-1')
    monkeypatch.setattr(replica_managers.sdk, 'launch', launch)
    error = exceptions.ResourcesUnavailableError(
        'Failed to provision',
        failover_history=[
            exceptions.ProvisionUnsupportedError('Invalid Kubernetes Pod spec')
        ])
    result = mock.Mock(side_effect=error)
    monkeypatch.setattr(replica_managers.sdk, 'stream_and_get', result)
    terminate = mock.Mock()
    monkeypatch.setattr(replica_managers, 'terminate_cluster', terminate)
    monkeypatch.setattr(replica_managers.common_utils.Backoff,
                        'current_backoff', lambda self: 0)

    with pytest.raises(RuntimeError) as exc:
        replica_managers.launch_cluster(1,
                                        'unused',
                                        'test-replica',
                                        str(tmp_path / 'launch.log'), {}, {},
                                        max_retry=2)

    assert exc.value.__cause__ is error
    launch.assert_called_once()
    result.assert_called_once_with('request-1')
    terminate.assert_not_called()


def test_launch_cluster_records_preallocated_id_before_launch(
        monkeypatch, tmp_path):
    """`launch_cluster` persists a pre-allocated UUID4 request_id BEFORE
    calling `sdk.launch()` and clears it on success."""
    monkeypatch.setattr(replica_managers.context, 'get', mock.MagicMock())
    monkeypatch.setattr(replica_managers.task_lib.Task, 'from_yaml_str',
                        mock.Mock(return_value=mock.Mock()))

    req_id_file = tmp_path / 'replica_1_launch_request_id'
    seen_during_launch = []

    def fake_launch(_task, _cluster_name, **kwargs):
        preallocated = kwargs['_request_id']
        # Must already be durably written before POST /launch is sent.
        assert req_id_file.read_text(encoding='utf-8').splitlines() == [
            preallocated
        ]
        seen_during_launch.append(preallocated)
        return preallocated

    monkeypatch.setattr(replica_managers.sdk, 'launch', fake_launch)
    monkeypatch.setattr(replica_managers.sdk, 'stream_and_get', mock.Mock())

    replica_managers.launch_cluster(
        1,
        'unused',
        'test-replica',
        str(tmp_path / 'launch.log'),
        {},
        {},
        max_retry=1,
        launch_request_id_file=str(req_id_file),
    )

    assert len(seen_during_launch) == 1
    assert not req_id_file.exists()


def test_launch_cluster_preserves_prior_request_ids_on_recovery(
        monkeypatch, tmp_path):
    """Appending new IDs ensures recovery does not overwrite an earlier
    in-flight launch request_id."""
    monkeypatch.setattr(replica_managers.context, 'get', mock.MagicMock())
    monkeypatch.setattr(replica_managers.task_lib.Task, 'from_yaml_str',
                        mock.Mock(return_value=mock.Mock()))

    req_id_file = tmp_path / 'replica_1_launch_request_id'
    req_id_file.write_text('req-from-prior-controller\n', encoding='utf-8')
    observed_during_stream = []

    def fake_launch(_task, _cluster_name, **kwargs):
        return kwargs['_request_id']

    def fake_stream_and_get(request_id):
        observed_during_stream.append(
            (request_id, req_id_file.read_text(encoding='utf-8').splitlines()))

    monkeypatch.setattr(replica_managers.sdk, 'launch', fake_launch)
    monkeypatch.setattr(replica_managers.sdk, 'stream_and_get',
                        fake_stream_and_get)

    replica_managers.launch_cluster(
        1,
        'unused',
        'test-replica',
        str(tmp_path / 'launch.log'),
        {},
        {},
        max_retry=1,
        launch_request_id_file=str(req_id_file),
    )

    assert len(observed_during_stream) == 1
    new_id, recorded = observed_during_stream[0]
    assert recorded == ['req-from-prior-controller', new_id]
    # Only the newly completed ID is removed; prior unconfirmed ID stays.
    assert req_id_file.read_text(encoding='utf-8').splitlines() == [
        'req-from-prior-controller'
    ]


def test_launch_cluster_keeps_request_id_when_stream_failure_cancel_fails(
        monkeypatch, tmp_path):
    """When log streaming fails and cancellation also fails, keep the first
    request_id alongside subsequent retries so cleanup can cancel both."""
    monkeypatch.setattr(replica_managers.context, 'get', mock.MagicMock())
    monkeypatch.setattr(replica_managers.task_lib.Task, 'from_yaml_str',
                        mock.Mock(return_value=mock.Mock()))
    monkeypatch.setattr(replica_managers.common_utils.Backoff,
                        'current_backoff', lambda self: 0)

    req_id_file = tmp_path / 'replica_1_launch_request_id'
    submitted_ids = []
    observed_on_second_attempt = []

    def fake_launch(_task, _cluster_name, **kwargs):
        submitted_ids.append(kwargs['_request_id'])
        return kwargs['_request_id']

    def fake_stream_and_get(request_id):
        if len(submitted_ids) == 1:
            raise ConnectionError('stream disconnected while queued')
        observed_on_second_attempt.extend(
            req_id_file.read_text(encoding='utf-8').splitlines())

    monkeypatch.setattr(replica_managers.sdk, 'launch', fake_launch)
    monkeypatch.setattr(replica_managers.sdk, 'stream_and_get',
                        fake_stream_and_get)
    monkeypatch.setattr(replica_managers.sdk, 'api_cancel',
                        mock.Mock(side_effect=RuntimeError('server down')))
    monkeypatch.setattr(replica_managers, 'terminate_cluster', mock.Mock())

    replica_managers.launch_cluster(
        1,
        'unused',
        'test-replica',
        str(tmp_path / 'launch.log'),
        {},
        {},
        max_retry=2,
        launch_request_id_file=str(req_id_file),
    )

    assert len(submitted_ids) == 2
    assert observed_on_second_attempt == submitted_ids
    # Second attempt succeeded and removed itself; uncancelled first stays.
    assert req_id_file.read_text(encoding='utf-8').splitlines() == [
        submitted_ids[0]
    ]


def test_launch_cluster_clears_request_id_on_non_retryable_failure(
        monkeypatch, tmp_path):
    monkeypatch.setattr(replica_managers.context, 'get', mock.MagicMock())
    monkeypatch.setattr(replica_managers.task_lib.Task, 'from_yaml_str',
                        mock.Mock(return_value=mock.Mock()))
    req_id_file = tmp_path / 'replica_1_launch_request_id'
    observed = []

    def fake_launch(_task, _cluster_name, **kwargs):
        return kwargs['_request_id']

    def fake_stream_and_get(request_id):
        observed.append(req_id_file.read_text(encoding='utf-8').splitlines())
        raise exceptions.InvalidClusterNameError(f'bad {request_id}')

    monkeypatch.setattr(replica_managers.sdk, 'launch', fake_launch)
    monkeypatch.setattr(replica_managers.sdk, 'stream_and_get',
                        fake_stream_and_get)

    with pytest.raises(RuntimeError):
        replica_managers.launch_cluster(
            1,
            'unused',
            'test-replica',
            str(tmp_path / 'launch.log'),
            {},
            {},
            launch_request_id_file=str(req_id_file),
        )

    assert len(observed) == 1
    assert len(observed[0]) == 1
    assert not req_id_file.exists()


def test_launch_cluster_retains_id_when_submit_times_out_before_registration(
        monkeypatch, tmp_path):
    """If `sdk.launch()` times out before returning and `api_cancel` finds no
    registered row yet, keep the pre-allocated ID in case the POST registers
    later."""
    monkeypatch.setattr(replica_managers.context, 'get', mock.MagicMock())
    monkeypatch.setattr(replica_managers.task_lib.Task, 'from_yaml_str',
                        mock.Mock(return_value=mock.Mock()))
    monkeypatch.setattr(replica_managers.common_utils.Backoff,
                        'current_backoff', lambda self: 0)

    req_id_file = tmp_path / 'replica_1_launch_request_id'
    submitted_ids = []

    def fake_launch(_task, _cluster_name, **kwargs):
        submitted_ids.append(kwargs['_request_id'])
        if len(submitted_ids) == 1:
            raise TimeoutError('POST /launch timed out before response')
        return kwargs['_request_id']

    monkeypatch.setattr(replica_managers.sdk, 'launch', fake_launch)
    monkeypatch.setattr(replica_managers.sdk, 'stream_and_get', mock.Mock())
    monkeypatch.setattr(replica_managers.sdk, 'api_cancel',
                        mock.Mock(return_value='cancel-req'))
    # Empty list: server had not registered the timed-out POST yet.
    monkeypatch.setattr(replica_managers.sdk, 'get', mock.Mock(return_value=[]))
    monkeypatch.setattr(replica_managers, 'terminate_cluster', mock.Mock())

    replica_managers.launch_cluster(
        1,
        'unused',
        'test-replica',
        str(tmp_path / 'launch.log'),
        {},
        {},
        max_retry=2,
        launch_request_id_file=str(req_id_file),
    )

    assert len(submitted_ids) == 2
    # Second attempt succeeded and dropped itself; first timed-out ID stays.
    assert req_id_file.read_text(encoding='utf-8').splitlines() == [
        submitted_ids[0]
    ]


class TestSkyPilotReplicaManagerInitOrdering:
    """`SkyPilotReplicaManager.__init__` must run `_recover_replica_operations`
    BEFORE starting the `_job_status_fetcher` / `_thread_pool_refresher` /
    `_replica_prober` daemon threads.

    If the daemon threads start first, `_job_status_fetcher` will acquire
    `self.lock` (via the `@with_lock` decorator on `_fetch_job_status`)
    and perform a per-replica SSH/gRPC call to query job status. When a
    replica's head node is unreachable (pod / VM gone), each SSH connect
    hangs at the kernel TCP timeout (tens of seconds to minutes). The
    main thread then blocks on `_recover_replica_operations`'s
    `with self.lock:` for the full hang duration, never returns from
    `SkyPilotReplicaManager.__init__`, and `uvicorn.run` is never called.

    With HA recovery changes, `_wait_for_controller_ready`
    then times out (60s) → `_bail_on_boot_failure` → `os._exit(1)` →
    daemon retries → same race → infinite recovery loop.

    The fix: recovery first, daemon threads after.
    """

    def test_recover_called_before_threads_start(self):
        """Verify the call order: `_recover_replica_operations` first,
        then each daemon thread's `.start()`."""
        call_order = []

        def _record(name):

            def _fn(*_args, **_kwargs):
                call_order.append(name)

            return _fn

        # Patch the heavy deps so __init__ doesn't actually do work.
        # We only care about the call order.
        with mock.patch.object(
                replica_managers.ReplicaManager, '__init__',
                return_value=None), \
             mock.patch(
                 'sky.serve.replica_managers.serve_state.get_yaml_content',
                 return_value='dummy: yaml'), \
             mock.patch(
                 'sky.serve.replica_managers.task_lib.Task.from_yaml_str',
                 return_value=mock.MagicMock()), \
             mock.patch(
                 'sky.serve.replica_managers.spot_placer.SpotPlacer.from_task',
                 return_value=None), \
             mock.patch.object(
                 replica_managers.SkyPilotReplicaManager,
                 '_recover_replica_operations',
                 _record('recover')), \
             mock.patch(
                 'sky.serve.replica_managers.threading.Thread') as mock_thread:
            # Each Thread(target=...).start() records the target's name
            # via our side_effect on .start().
            def thread_factory(*_args, **kwargs):
                target = kwargs.get('target')
                t = mock.Mock()
                target_name = getattr(target, '__name__', repr(target))
                t.start.side_effect = _record(f'thread_start:{target_name}')
                return t

            mock_thread.side_effect = thread_factory

            spec = mock.MagicMock()
            replica_managers.SkyPilotReplicaManager(service_name='svc',
                                                    spec=spec,
                                                    version=1)

        # `recover` must come before any `thread_start:*` entry. The
        # daemon threads themselves may be created in any order relative
        # to each other (we don't constrain that), but ALL of them must
        # appear after `recover`.
        assert 'recover' in call_order, (
            f'_recover_replica_operations was never called; '
            f'call_order={call_order}')
        recover_idx = call_order.index('recover')
        for i, name in enumerate(call_order):
            if name.startswith('thread_start:'):
                assert i > recover_idx, (
                    f'{name} happened at index {i} before recover at '
                    f'index {recover_idx}; call_order={call_order}. '
                    f'Daemon threads must NOT start until '
                    f'_recover_replica_operations has finished — '
                    f'see the docstring of '
                    f'TestSkyPilotReplicaManagerInitOrdering.')

    def test_all_three_daemon_threads_are_started(self):
        """Sanity: regardless of ordering, the three daemon threads
        (_thread_pool_refresher / _job_status_fetcher / _replica_prober)
        still all start. The fix is purely a reorder, not a removal."""
        started_targets = []

        with mock.patch.object(
                replica_managers.ReplicaManager, '__init__',
                return_value=None), \
             mock.patch(
                 'sky.serve.replica_managers.serve_state.get_yaml_content',
                 return_value='dummy: yaml'), \
             mock.patch(
                 'sky.serve.replica_managers.task_lib.Task.from_yaml_str',
                 return_value=mock.MagicMock()), \
             mock.patch(
                 'sky.serve.replica_managers.spot_placer.SpotPlacer.from_task',
                 return_value=None), \
             mock.patch.object(
                 replica_managers.SkyPilotReplicaManager,
                 '_recover_replica_operations'), \
             mock.patch(
                 'sky.serve.replica_managers.threading.Thread') as mock_thread:

            def thread_factory(*_args, **kwargs):
                target = kwargs.get('target')
                started_targets.append(getattr(target, '__name__', None))
                t = mock.Mock()
                return t

            mock_thread.side_effect = thread_factory

            spec = mock.MagicMock()
            replica_managers.SkyPilotReplicaManager(service_name='svc',
                                                    spec=spec,
                                                    version=1)

        # Bound methods on the instance — verify by name.
        assert '_thread_pool_refresher' in started_targets
        assert '_job_status_fetcher' in started_targets
        assert '_replica_prober' in started_targets


class TestRecoveryContinuesReplicaIds:
    """After a controller restart, new replica ids continue after the
    recorded replicas and the service's existing clusters instead of
    restarting at 1."""

    def _manager(self) -> replica_managers.SkyPilotReplicaManager:
        manager = replica_managers.SkyPilotReplicaManager.__new__(
            replica_managers.SkyPilotReplicaManager)
        manager.lock = threading.Lock()
        manager._service_name = 'svc'
        manager._next_replica_id = 1
        manager._launch_thread_pool = {}
        manager._down_thread_pool = {}
        return manager

    def _recover(self, manager, recorded_ids, cluster_names=()):
        recorded = [
            mock.Mock(replica_id=replica_id) for replica_id in recorded_ids
        ]
        with mock.patch(
                'sky.serve.replica_managers.serve_state.get_replica_infos',
                return_value=recorded), \
             mock.patch(
                 'sky.serve.replica_managers.serve_state.get_replicas_at_status',
                 return_value=[]), \
             mock.patch(
                 'sky.serve.replica_managers.global_user_state.'
                 'get_cluster_names_start_with',
                 return_value=list(cluster_names)):
            manager._recover_replica_operations()

    def test_next_replica_id_follows_recorded_replicas(self):
        manager = self._manager()
        self._recover(manager, [4, 5, 6])
        assert manager._next_replica_id == 7

    def test_next_replica_id_starts_at_one_without_replicas(self):
        manager = self._manager()
        self._recover(manager, [])
        assert manager._next_replica_id == 1

    def test_next_replica_id_skips_cluster_without_replica_record(self):
        manager = self._manager()
        # svc-6 outlived its record; svc-2-1 belongs to another service.
        self._recover(manager, [4, 5],
                      cluster_names=['svc-4', 'svc-5', 'svc-6', 'svc-2-1'])
        assert manager._next_replica_id == 7


@pytest.mark.parametrize('down_status', [
    replica_managers.common_utils.ProcessStatus.SCHEDULED,
    replica_managers.common_utils.ProcessStatus.RUNNING,
    replica_managers.common_utils.ProcessStatus.SUCCEEDED,
])
def test_recover_failed_replica_termination(down_status):
    manager = object.__new__(replica_managers.SkyPilotReplicaManager)
    manager._service_name = 'svc'
    manager.lock = threading.RLock()
    manager._launch_thread_pool = {}
    manager._down_thread_pool = {}
    info = mock.Mock(replica_id=1, cluster_name='svc-1')
    info.status_property.purged = False
    info.status_property.is_scale_down = False
    info.status_property.sky_down_status = down_status

    def replicas_at_status(_name, status):
        if status == replica_managers.serve_state.ReplicaStatus.SHUTTING_DOWN:
            return [info]
        return []

    with mock.patch.object(
            replica_managers.serve_state, 'get_replicas_at_status',
            side_effect=replicas_at_status), \
         mock.patch.object(
             replica_managers.serve_state, 'get_replica_info_from_id',
             return_value=info), \
         mock.patch.object(
             replica_managers.global_user_state, 'cluster_with_name_exists',
             return_value=False), \
         mock.patch.object(manager, '_handle_sky_down_finish') as finished:
        manager._recover_replica_operations()
    finished.assert_called_once_with(info, format_exc=None)


def test_new_failed_replica_termination_requires_logs():
    manager = object.__new__(replica_managers.SkyPilotReplicaManager)
    manager._service_name = 'svc'
    info = mock.Mock()
    info.status_property.sky_down_status = None
    with mock.patch.object(replica_managers.serve_state,
                           'get_replica_info_from_id',
                           return_value=info), \
         pytest.raises(AssertionError, match='logs should always'):
        manager._terminate_replica(1,
                                   sync_down_logs=False,
                                   replica_drain_delay_seconds=0)
