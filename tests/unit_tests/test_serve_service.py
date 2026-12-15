"""Tests for sky/serve/service.py.

Focused on the helpers added for HA leader-aware routing:

- _wait_for_controller_ready: must block until the uvicorn subprocess is
  actually accepting connections. Used to gate the DB flip in the recovery
  path so that clients never route to a pod whose listener isn't bound yet.
- _orphan_exit: must NOT call _cleanup. The whole point of this exit path
  is that another instance has already taken over the row, so any cleanup
  here would race with the new owner's replica state writes.
- _cleanup: must NOT delete version_specs. Deleting them on failure leaves
  the `services` row invisible to JOIN-based queries and breaks
  status / down --purge.
"""
import socket
import threading
import time
from unittest import mock

import pytest

from sky.serve import service
from sky.utils import yaml_utils


def _bind_socket_async(host, port, delay):
    """Helper: bind to host:port after `delay` seconds, then keep the socket
    open until the test thread sets a stop event."""
    stop_event = threading.Event()

    def run():
        time.sleep(delay)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            s.listen(1)
            stop_event.wait()
        finally:
            s.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, stop_event


def _free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestWaitForControllerReady:

    def test_returns_when_listener_already_up(self):
        """Listener is up before we even start polling — fast path."""
        port = _free_port()
        thread, stop = _bind_socket_async('127.0.0.1', port, delay=0)
        try:
            time.sleep(0.1)  # let bind complete
            start = time.time()
            service._wait_for_controller_ready('127.0.0.1', port, timeout=5)
            assert time.time() - start < 1.0
        finally:
            stop.set()
            thread.join(timeout=2)

    def test_polls_until_listener_comes_up(self):
        """Listener comes up partway through — verifies polling actually
        retries instead of returning the first ECONNREFUSED."""
        port = _free_port()
        # Bind 0.5s after we start waiting — well within timeout.
        thread, stop = _bind_socket_async('127.0.0.1', port, delay=0.5)
        try:
            start = time.time()
            service._wait_for_controller_ready('127.0.0.1', port, timeout=5)
            elapsed = time.time() - start
            # Should take at least the bind delay, but well under the timeout.
            assert 0.4 < elapsed < 4.0
        finally:
            stop.set()
            thread.join(timeout=2)

    def test_raises_on_timeout(self):
        """Listener never comes up — must raise RuntimeError, not block
        forever (would otherwise leave the daemon stuck with the old DB row
        intact, blocking subsequent recoveries)."""
        port = _free_port()
        # Don't bind anything.
        with pytest.raises(RuntimeError, match='did not become ready'):
            service._wait_for_controller_ready('127.0.0.1', port, timeout=1)

    def test_treats_zero_zero_as_loopback(self):
        """Controller may be configured to bind 0.0.0.0 (k8s mode); we must
        probe via 127.0.0.1, not literally connect to 0.0.0.0 (which is not
        always a valid connect target on macOS)."""
        port = _free_port()
        thread, stop = _bind_socket_async('127.0.0.1', port, delay=0)
        try:
            time.sleep(0.1)
            service._wait_for_controller_ready('0.0.0.0', port, timeout=5)
        finally:
            stop.set()
            thread.join(timeout=2)


class TestOrphanExit:
    """Critical contract: _orphan_exit must NOT touch any DB state. It only
    kills our forked subprocesses and calls os._exit(0). This is what
    distinguishes orphan exit from normal cleanup — the new owner is now
    responsible for replica state, version cleanup, services row deletion,
    etc."""

    def test_calls_os_exit_zero(self):
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes'):
            # Pass two mock processes so the function has something to kill.
            ctrl = mock.Mock(pid=11111)
            lb = mock.Mock(pid=22222)
            service._orphan_exit(ctrl, lb)
            mock_exit.assert_called_once_with(0)

    def test_does_not_call_cleanup(self):
        with mock.patch('os._exit'), \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes'), \
             mock.patch('sky.serve.service._cleanup') as mock_cleanup, \
             mock.patch('sky.serve.service.serve_state.'
                        'remove_service') as mock_remove, \
             mock.patch('sky.serve.service.serve_state.'
                        'remove_replica') as mock_remove_replica:
            ctrl = mock.Mock(pid=11111)
            service._orphan_exit(ctrl, None)
            mock_cleanup.assert_not_called()
            mock_remove.assert_not_called()
            mock_remove_replica.assert_not_called()

    def test_kills_only_provided_subprocesses(self):
        with mock.patch('os._exit'), \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes') as mock_kill:
            ctrl = mock.Mock(pid=11111)
            lb = mock.Mock(pid=22222)
            service._orphan_exit(ctrl, lb)
            _, kwargs = mock_kill.call_args
            # Both pids included.
            assert sorted(kwargs['parent_pids']) == [11111, 22222]
            assert kwargs['force'] is True

    def test_handles_none_subprocesses(self):
        """Both subprocesses may be None if we crashed before spawning."""
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes') as mock_kill:
            service._orphan_exit(None, None)
            mock_kill.assert_not_called()
            mock_exit.assert_called_once_with(0)

    def test_swallows_kill_failure(self):
        """If kill_children_processes raises (e.g. pid already gone), we
        still must os._exit. Otherwise an exception leaves the orphan loop
        running."""
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes',
                        side_effect=OSError('no such process')):
            ctrl = mock.Mock(pid=11111)
            service._orphan_exit(ctrl, None)
            mock_exit.assert_called_once_with(0)


class TestBailOnBootFailure:
    """`_bail_on_boot_failure` is the regression fix for the
    catastrophic-cleanup bug: when `_wait_for_controller_ready` times out
    in the recovery branch of `_start`, the previous code re-`raise`d the
    RuntimeError, which fell through to `_start`'s outer `finally` →
    `_cleanup` → `remove_ha_recovery_script` (+ possibly
    `remove_service_completely` on pools with no replicas), turning a
    transient boot failure into permanent service deletion.

    Contract: like `_orphan_exit`, this helper must kill our forked
    subprocess and `os._exit` to bypass the outer finally — it must NOT
    touch any DB state and must NOT call `_cleanup`.
    """

    def test_calls_os_exit_one(self):
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes'):
            ctrl = mock.Mock(pid=11111)
            service._bail_on_boot_failure(
                'svc',
                ctrl,
                timeout_seconds=60,
                boot_err=RuntimeError('did not become ready'))
            mock_exit.assert_called_once_with(1)

    def test_does_not_call_cleanup(self):
        """The whole point of this bailout: do NOT enter the destructive
        cleanup path. No DB mutations of any kind."""
        with mock.patch('os._exit'), \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes'), \
             mock.patch('sky.serve.service._cleanup') as mock_cleanup, \
             mock.patch('sky.serve.service.serve_state.'
                        'remove_ha_recovery_script') as mock_remove_script, \
             mock.patch('sky.serve.service.serve_state.'
                        'remove_service_completely') as mock_remove_svc, \
             mock.patch('sky.serve.service.serve_state.'
                        'remove_service') as mock_remove:
            ctrl = mock.Mock(pid=11111)
            service._bail_on_boot_failure(
                'svc',
                ctrl,
                timeout_seconds=60,
                boot_err=RuntimeError('did not become ready'))
            mock_cleanup.assert_not_called()
            mock_remove_script.assert_not_called()
            mock_remove_svc.assert_not_called()
            mock_remove.assert_not_called()

    def test_kills_controller_subprocess(self):
        """Must SIGKILL the controller subprocess we spawned — otherwise
        the daemon's next ha_recovery iteration spawns a new one and we
        leak the old one (which never bound)."""
        with mock.patch('os._exit'), \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes') as mock_kill:
            ctrl = mock.Mock(pid=11111)
            service._bail_on_boot_failure(
                'svc',
                ctrl,
                timeout_seconds=60,
                boot_err=RuntimeError('did not become ready'))
            _, kwargs = mock_kill.call_args
            assert kwargs['parent_pids'] == [11111]
            assert kwargs['force'] is True

    def test_handles_none_controller_process(self):
        """If the RuntimeError fires before `controller_process.start()`
        (rare, but possible), `controller_process` is None and we have
        nothing to kill — but we still must os._exit."""
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes') as mock_kill:
            service._bail_on_boot_failure(
                'svc',
                None,
                timeout_seconds=60,
                boot_err=RuntimeError('did not become ready'))
            mock_kill.assert_not_called()
            mock_exit.assert_called_once_with(1)

    def test_handles_none_controller_pid(self):
        """If `controller_process` was created but `start()` never set a
        pid (e.g. start() itself raised before assigning pid), we must
        NOT pass `pid=None` to `kill_children_processes`:
        `psutil.Process(None)` resolves to the *calling* process, so
        passing `[None]` would SIGKILL ourselves (and our own children)
        before `os._exit(1)` runs — defeating the cleanup bypass."""
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes') as mock_kill:
            ctrl = mock.Mock()
            ctrl.pid = None
            service._bail_on_boot_failure(
                'svc',
                ctrl,
                timeout_seconds=60,
                boot_err=RuntimeError('did not become ready'))
            mock_kill.assert_not_called()
            mock_exit.assert_called_once_with(1)

    def test_swallows_kill_failure(self):
        """If kill_children_processes raises (e.g. pid already gone
        between when we read it and when we try to kill it), we still
        must os._exit. Otherwise the exception bubbles up to the outer
        try/finally — exactly the cleanup path we are trying to avoid."""
        with mock.patch('os._exit') as mock_exit, \
             mock.patch('sky.serve.service.subprocess_utils.'
                        'kill_children_processes',
                        side_effect=OSError('no such process')):
            ctrl = mock.Mock(pid=11111)
            service._bail_on_boot_failure(
                'svc',
                ctrl,
                timeout_seconds=60,
                boot_err=RuntimeError('did not become ready'))
            mock_exit.assert_called_once_with(1)


class TestCleanupBlocksHaRecoveryButKeepsVersionSpecs:
    """`_cleanup` must:

    1. Delete `serve_ha_recovery_script` up front. Once the user has issued
       `pool down`, HA recovery must NOT respawn the controller — the SIGNAL
       file is unlinked on first read in `_handle_signal`, so a recovered
       controller can't "resume cleanup", it just silently brings the pool
       back to life and starts replacing replicas. Deleting the recovery
       script is the only thing that stops the daemon from reviving a
       service the user explicitly downed.

    2. Keep `version_specs` intact. `get_service_from_name` uses an INNER
       JOIN with `version_specs`, so deleting the version rows during a
       _cleanup that may still fail makes the resulting FAILED_CLEANUP row
       invisible to status queries AND to `--purge` — the only escape would
       be raw SQL DELETE. The success path in `_start` removes both
       atomically via `remove_service_completely`; failure leaves the row
       findable so the user can recover with `--purge`.
    """

    def _patch_common(self):
        # Replicas: empty → skip the terminate-thread loop.
        return [
            mock.patch('sky.serve.service.serve_state.get_replica_infos',
                       return_value=[]),
            mock.patch(
                'sky.serve.service.global_user_state.'
                'get_cluster_names_start_with',
                return_value=[]),
            mock.patch('sky.serve.service.serve_state.get_service_versions',
                       return_value=[1, 2]),
            mock.patch('sky.serve.service.serve_state.get_yaml_content',
                       return_value='dummy: yaml'),
            # _cleanup audit log reads current DB state for the WARN line.
            mock.patch('sky.serve.service.serve_state.get_service_from_name',
                       return_value={
                           'controller_pid': 9999,
                           'controller_ip': '10.0.0.1',
                           'status': 'READY',
                       }),
        ]

    def test_recovery_script_removed_on_storage_success(self):
        patches = self._patch_common()
        with mock.patch('sky.serve.service.cleanup_storage',
                        return_value=True), \
             mock.patch(
                 'sky.serve.service.serve_state.delete_all_versions'
             ) as mock_delete_versions, \
             mock.patch(
                 'sky.serve.service.serve_state.remove_ha_recovery_script'
             ) as mock_remove_recovery:
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('svc', pool=False)
            finally:
                for p in patches:
                    p.stop()
            assert failed is False
            # version_specs must NOT be touched by _cleanup (success path
            # in _start handles it via remove_service_completely).
            mock_delete_versions.assert_not_called()
            # recovery_script MUST be removed up front to block HA daemon.
            mock_remove_recovery.assert_called_once_with('svc')

    def test_recovery_script_removed_even_when_cleanup_fails(self):
        """Even when storage cleanup fails (we'll end up in FAILED_CLEANUP),
        the recovery script must already be gone — otherwise HA daemon
        respawns the controller into normal-pool mode (signal file is
        already unlinked) and the pool comes back to life."""
        patches = self._patch_common()
        with mock.patch('sky.serve.service.cleanup_storage',
                        return_value=False), \
             mock.patch(
                 'sky.serve.service.serve_state.delete_all_versions'
             ) as mock_delete_versions, \
             mock.patch(
                 'sky.serve.service.serve_state.remove_ha_recovery_script'
             ) as mock_remove_recovery:
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('svc', pool=False)
            finally:
                for p in patches:
                    p.stop()
            assert failed is True
            # version_specs preserved → row still findable via JOIN, --purge
            # can clear it.
            mock_delete_versions.assert_not_called()
            # recovery_script gone → HA daemon won't respawn.
            mock_remove_recovery.assert_called_once_with('svc')


class TestCleanupAuditLog:
    """`_cleanup` logs a WARN with the current DB controller_pid / ip /
    status before deleting anything. _cleanup is destructive (deletes
    the HA recovery script on its very first line and may remove the
    entire service row at the end), so an audit trail is essential for
    debugging double-spawn / unexpected-cleanup incidents.
    """

    def _common_patches(self, db_record):
        # sky.serve.service uses sky_logging.init_logger with
        # propagate=False, so caplog (rooted at the root logger) misses
        # its records. Patch the module-level logger instead and inspect
        # its `.warning(...)` calls directly.
        return [
            mock.patch('sky.serve.service.serve_state.get_replica_infos',
                       return_value=[]),
            mock.patch(
                'sky.serve.service.global_user_state.'
                'get_cluster_names_start_with',
                return_value=[]),
            mock.patch('sky.serve.service.serve_state.get_service_versions',
                       return_value=[]),
            mock.patch('sky.serve.service.serve_state.get_yaml_content',
                       return_value='dummy: yaml'),
            mock.patch('sky.serve.service.serve_state.get_service_from_name',
                       return_value=db_record),
            mock.patch(
                'sky.serve.service.serve_state.remove_ha_recovery_script'),
            mock.patch('sky.serve.service.cleanup_storage', return_value=True),
        ]

    def test_logs_db_state_when_row_present(self):
        patches = self._common_patches({
            'controller_pid': 4242,
            'controller_ip': '10.4.7.7',
            'status': 'READY',
        })
        for p in patches:
            p.start()
        try:
            with mock.patch.object(service.logger, 'warning') as mock_warn:
                service._cleanup('audit-svc', pool=True)
        finally:
            for p in patches:
                p.stop()
        joined = '\n'.join(call.args[0] for call in mock_warn.call_args_list)
        # Audit line includes the service name and DB state we observed.
        # Substring checks instead of exact match for copy-edit resilience.
        assert 'audit-svc' in joined
        assert 'db_controller_pid=4242' in joined
        assert 'db_controller_ip=10.4.7.7' in joined

    def test_logs_missing_row_when_db_returns_none(self):
        patches = self._common_patches(None)
        for p in patches:
            p.start()
        try:
            with mock.patch.object(service.logger, 'warning') as mock_warn:
                service._cleanup('gone-svc', pool=True)
        finally:
            for p in patches:
                p.stop()
        joined = '\n'.join(call.args[0] for call in mock_warn.call_args_list)
        assert 'gone-svc' in joined
        assert 'db row not found' in joined


class TestCleanupStorageStaleBucket:
    """When a storage's bucket has already been deleted (e.g. by an earlier
    cleanup pass that succeeded for the bucket but crashed before remove_
    service committed), re-running `cleanup_storage` must NOT mark the
    cleanup as failed — the bucket already being gone IS the cleanup target
    state.

    Without this, FAILED_CLEANUP becomes a self-perpetuating loop:
    `ha_recovery_for_consolidation_mode` respawns the controller, which
    re-reads the same yaml and crashes on the same stale storage entry,
    re-entering FAILED_CLEANUP forever (observed live as a pool flipping
    between FAILED_CLEANUP and NO_REPLICA every time the recovery daemon
    ticked).
    """

    def test_returns_success_when_bucket_already_gone(self):
        from sky import exceptions as sky_exc

        stale_storage = mock.MagicMock()
        # Ephemeral storage: it is a teardown target, so cleanup constructs it.
        stale_storage.persistent = False
        stale_storage.construct.side_effect = sky_exc.StorageBucketGetError(
            'Attempted to use a non-existent bucket as a source: s3://gone')

        live_storage = mock.MagicMock()
        live_storage.persistent = False
        # construct() returns normally → storage stays in storage_mounts.

        mock_task = mock.MagicMock()
        mock_task.storage_mounts = {
            '/stale': stale_storage,
            '/live': live_storage,
        }
        mock_task.file_mounts = None

        mock_backend = mock.MagicMock()

        with mock.patch('sky.serve.service.task_lib.Task.from_yaml_str',
                        return_value=mock_task), \
             mock.patch(
                 'sky.serve.service.cloud_vm_ray_backend.CloudVmRayBackend',
                 return_value=mock_backend):
            result = service.cleanup_storage('dummy: yaml')

        assert result is True, (
            'a bucket that is already gone is the cleanup target state, '
            'must not be reported as failure')
        # Stale entry dropped before teardown so backend doesn't retry it.
        assert '/stale' not in mock_task.storage_mounts
        assert '/live' in mock_task.storage_mounts
        mock_backend.teardown_ephemeral_storage.assert_called_once_with(
            mock_task)
        live_storage.construct.assert_called_once()

    def test_returns_failure_for_other_construct_errors(self):
        """Non-bucket-missing construct errors still fail cleanup — we
        don't want to silently swallow real bugs like expired creds."""
        broken_storage = mock.MagicMock()
        broken_storage.persistent = False
        broken_storage.construct.side_effect = RuntimeError(
            'credential expired')

        mock_task = mock.MagicMock()
        mock_task.storage_mounts = {'/x': broken_storage}
        mock_task.file_mounts = None

        mock_backend = mock.MagicMock()

        with mock.patch('sky.serve.service.task_lib.Task.from_yaml_str',
                        return_value=mock_task), \
             mock.patch(
                 'sky.serve.service.cloud_vm_ray_backend.CloudVmRayBackend',
                 return_value=mock_backend):
            result = service.cleanup_storage('dummy: yaml')

        assert result is False, (
            'unexpected construct errors must propagate as cleanup failure')
        # The broader except block aborted before reaching teardown.
        mock_backend.teardown_ephemeral_storage.assert_not_called()

    def test_persistent_storage_not_constructed(self):
        """A persistent storage must NOT be constructed during cleanup.

        construct() auto-creates a missing bucket, so constructing a
        persistent storage whose bucket the user just deleted would silently
        re-create and leak it. teardown_ephemeral_storage() only deletes
        persistent=False storages, so persistent ones need no construction.
        """
        persistent_storage = mock.MagicMock()
        persistent_storage.persistent = True

        mock_task = mock.MagicMock()
        mock_task.storage_mounts = {'/persist': persistent_storage}
        mock_task.file_mounts = None

        mock_backend = mock.MagicMock()

        with mock.patch('sky.serve.service.task_lib.Task.from_yaml_str',
                        return_value=mock_task), \
             mock.patch(
                 'sky.serve.service.cloud_vm_ray_backend.CloudVmRayBackend',
                 return_value=mock_backend):
            result = service.cleanup_storage('dummy: yaml')

        assert result is True
        persistent_storage.construct.assert_not_called()
        # It stays in storage_mounts and teardown (which skips persistent
        # storages) is still invoked for the ephemeral ones.
        assert '/persist' in mock_task.storage_mounts
        mock_backend.teardown_ephemeral_storage.assert_called_once_with(
            mock_task)


class TestCleanupStorageLocalSources:
    """`cleanup_storage` removes the two-hop copies staged for the service and
    nothing else. In consolidation mode the task's sources point into the
    client's upload blob (shared with any other request that uploaded the
    same content), and on a local API server at the user's own files."""

    @pytest.fixture
    def two_hop_base(self, tmp_path, monkeypatch):
        base = tmp_path / 'controller'
        monkeypatch.setattr(service.skylet_constants,
                            'FILE_MOUNTS_CONTROLLER_TMP_BASE_PATH', str(base))
        return base

    def _cleanup(self, file_mounts):
        task_yaml = yaml_utils.dump_yaml_str({
            'file_mounts': file_mounts,
            'run': 'echo hi'
        })
        with mock.patch(
                'sky.serve.service.cloud_vm_ray_backend.CloudVmRayBackend'):
            return service.cleanup_storage(task_yaml)

    def test_removes_two_hop_copies(self, two_hop_base):
        copy_dir = two_hop_base / 'run-1' / '0'
        copy_dir.mkdir(parents=True)
        (copy_dir / 'f.txt').write_text('x')
        copy_file = two_hop_base / 'run-1' / '1'
        copy_file.write_text('y')

        assert self._cleanup({
            '/remote/dir': str(copy_dir),
            '/remote/f.txt': str(copy_file),
        }) is True
        assert not copy_dir.exists()
        assert not copy_file.exists()

    def test_keeps_sources_outside_two_hop_dir(self, tmp_path, two_hop_base):
        del two_hop_base
        blob_dir = tmp_path / 'blob-cache' / 'user' / ('a' * 64) / 'workdir'
        blob_dir.mkdir(parents=True)
        user_file = tmp_path / 'home' / 'hello.txt'
        user_file.parent.mkdir()
        user_file.write_text('hello')

        assert self._cleanup({
            '/remote/workdir': str(blob_dir),
            '/remote/hello.txt': str(user_file),
            # A '..' path that only looks like it is inside the two-hop dir.
            '/remote/escape': str(
                tmp_path / 'controller' / '..' / 'home' / 'hello.txt'),
        }) is True
        assert blob_dir.is_dir()
        assert user_file.read_text() == 'hello'

    def test_missing_two_hop_copy_is_already_clean(self, two_hop_base):
        # E.g. an earlier cleanup attempt removed it before failing elsewhere.
        assert self._cleanup(
            {'/remote/gone': str(two_hop_base / 'run-1' / '0')}) is True


class TestCleanupCancelsLiveLaunchRequests:
    """`_cleanup` must cancel recorded in-flight `sky.launch` requests before
    snapshotting `global_user_state` so `PROVISIONING` replicas whose launch
    has not yet written a cluster row cannot finish provisioning into orphaned
    clusters after the service/pool is removed.

    Only exact `request_id`s persisted by this controller's `launch_cluster`
    are cancelled, so teardown can never affect unrelated launches sharing a
    cluster name.
    """

    @staticmethod
    def _make_replica(replica_id: int, service_name: str = 'my-pool'):
        info = mock.MagicMock()
        info.replica_id = replica_id
        info.cluster_name = f'{service_name}-{replica_id}'
        info.status_property = mock.MagicMock()
        return info

    def _base_patches(self, replica_infos, existing_cluster_names, tmp_path):
        return [
            mock.patch('sky.serve.service.serve_state.get_service_from_name',
                       return_value={
                           'controller_pid': 1234,
                           'controller_ip': '10.0.0.1',
                           'status': 'SHUTTING_DOWN',
                       }),
            mock.patch(
                'sky.serve.service.serve_state.remove_ha_recovery_script'),
            mock.patch('sky.serve.service.serve_state.get_replica_infos',
                       return_value=replica_infos),
            mock.patch('sky.serve.service.serve_state.get_service_versions',
                       return_value=[]),
            mock.patch(
                'sky.serve.service.global_user_state.'
                'get_cluster_names_start_with',
                return_value=existing_cluster_names),
            mock.patch(
                'sky.serve.service.serve_utils.'
                'generate_replica_launch_request_id_file_name',
                side_effect=lambda svc, rid: str(
                    tmp_path / f'{svc}_replica_{rid}_launch_request_id')),
        ]

    def test_cancels_recorded_launch_requests_before_cluster_snapshot(
            self, tmp_path):
        events = []
        r1 = self._make_replica(1)
        r2 = self._make_replica(2)
        r3 = self._make_replica(3)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req2_file = tmp_path / 'my-pool_replica_2_launch_request_id'
        # Multiple newline-delimited IDs (e.g. recovery or failed stream
        # cancel) must all be cancelled.
        req1_file.write_text('req-1a\nreq-1b\n', encoding='utf-8')
        req2_file.write_text('req-2\n', encoding='utf-8')

        def fake_api_cancel(request_ids, _fence_missing=False):
            assert _fence_missing is True
            events.append(('api_cancel', list(request_ids)))
            return 'cancel-req-id'

        def fake_get(request_id):
            events.append(('get', request_id))
            return ['req-1a', 'req-1b', 'req-2']

        def fake_existing_clusters(service_name):
            events.append(('get_clusters', service_name))
            return []

        patches = self._base_patches([r1, r2, r3], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_status') as mock_status, \
             mock.patch('sky.serve.service.sdk.api_cancel',
                        side_effect=fake_api_cancel), \
             mock.patch('sky.serve.service.sdk.get', side_effect=fake_get), \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica):
            for p in patches:
                p.start()
            try:
                with mock.patch(
                        'sky.serve.service.global_user_state.'
                        'get_cluster_names_start_with',
                        side_effect=fake_existing_clusters):
                    failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is False
        # Never queries api_status by cluster_name (prevents cancelling
        # unrelated launches that happen to share a cluster name).
        mock_status.assert_not_called()
        # Cancellation and its completion wait must precede the cluster
        # snapshot so cancelled launches cannot slip past `_cleanup`.
        assert events == [
            ('api_cancel', ['req-1a', 'req-1b', 'req-2']),
            ('get', 'cancel-req-id'),
            ('get_clusters', 'my-pool'),
        ]
        assert not req1_file.exists()
        assert not req2_file.exists()
        assert mock_remove_replica.call_count == 3

    def test_skips_cancel_when_no_launch_requests_recorded(self, tmp_path):
        r1 = self._make_replica(1)
        patches = self._base_patches([r1], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_status') as mock_status, \
             mock.patch('sky.serve.service.sdk.api_cancel') as mock_cancel, \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is False
        mock_status.assert_not_called()
        mock_cancel.assert_not_called()
        mock_remove_replica.assert_called_once_with('my-pool', 1)

    def test_preserves_replica_and_file_when_api_cancel_errors(self, tmp_path):
        r1 = self._make_replica(1)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req1_file.write_text('req-1', encoding='utf-8')
        patches = self._base_patches([r1], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        side_effect=RuntimeError('cancel failed')), \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica), \
             mock.patch(
                 'sky.serve.service.serve_state.add_or_update_replica') as (
                     mock_update_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is True
        mock_remove_replica.assert_not_called()
        mock_update_replica.assert_called_once()
        assert (r1.status_property.sky_down_status ==
                service.replica_managers.common_utils.ProcessStatus.FAILED)
        # Preserve the recorded request_id file so retries/inspection still
        # know which launch request failed to cancel.
        assert req1_file.read_text(encoding='utf-8') == 'req-1'

    def test_preserves_replica_when_request_id_file_unreadable(self, tmp_path):
        r1 = self._make_replica(1)
        r2 = self._make_replica(2)
        # Using a directory at the expected file path triggers OSError on open.
        (tmp_path / 'my-pool_replica_1_launch_request_id').mkdir()
        req2_file = tmp_path / 'my-pool_replica_2_launch_request_id'
        req2_file.write_text('req-2', encoding='utf-8')
        patches = self._base_patches([r1, r2], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        return_value='cancel-req') as mock_cancel, \
             mock.patch('sky.serve.service.sdk.get', return_value=['req-2']), \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica), \
             mock.patch(
                 'sky.serve.service.serve_state.add_or_update_replica') as (
                     mock_update_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is True
        mock_cancel.assert_called_once_with(['req-2'], _fence_missing=True)
        assert not req2_file.exists()
        mock_remove_replica.assert_called_once_with('my-pool', 2)
        mock_update_replica.assert_called_once()
        assert (r1.status_property.sky_down_status ==
                service.replica_managers.common_utils.ProcessStatus.FAILED)

    def test_cancels_launch_and_terminates_existing_cluster(self, tmp_path):
        r1 = self._make_replica(1)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req1_file.write_text('req-1', encoding='utf-8')
        patches = self._base_patches([r1], ['my-pool-1'], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        return_value='cancel-req') as mock_cancel, \
             mock.patch('sky.serve.service.sdk.get',
                        return_value=['req-1']) as mock_get, \
             mock.patch(
                 'sky.serve.service.replica_managers.terminate_cluster') as (
                     mock_terminate), \
             mock.patch('sky.serve.service.controller_utils.can_terminate',
                        return_value=True), \
             mock.patch(
                 'sky.serve.service.serve_state.add_or_update_replica'), \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica), \
             mock.patch('sky.serve.service.time.sleep'):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is False
        mock_cancel.assert_called_once_with(['req-1'], _fence_missing=True)
        mock_get.assert_called_once_with('cancel-req')
        assert not req1_file.exists()
        mock_terminate.assert_called_once()
        assert mock_terminate.call_args[0][0] == 'my-pool-1'
        mock_remove_replica.assert_called_once_with('my-pool', 1)

    def test_preserves_tracking_when_cancel_empty_and_request_unregistered(
            self, tmp_path):
        """Empty `api_cancel` + missing `api_status` retains file & FAILED_CLEANUP."""
        r1 = self._make_replica(1)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req1_file.write_text('req-unregistered\n', encoding='utf-8')
        patches = self._base_patches([r1], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        return_value='cancel-req') as mock_cancel, \
             mock.patch('sky.serve.service.sdk.get', return_value=[]), \
             mock.patch('sky.serve.service.sdk.api_status',
                        return_value=[]) as mock_status, \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica), \
             mock.patch(
                 'sky.serve.service.serve_state.add_or_update_replica') as (
                     mock_update_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is True
        mock_cancel.assert_called_once_with(['req-unregistered'],
                                            _fence_missing=True)
        mock_status.assert_called_once_with(request_ids=['req-unregistered'],
                                            all_status=True)
        mock_remove_replica.assert_not_called()
        mock_update_replica.assert_called_once()
        assert (r1.status_property.sky_down_status ==
                service.replica_managers.common_utils.ProcessStatus.FAILED)
        assert req1_file.read_text(encoding='utf-8').splitlines() == [
            'req-unregistered'
        ]

    def test_clears_tracking_when_cancel_empty_but_request_terminal(
            self, tmp_path):
        """Empty `api_cancel` + SUCCEEDED in `api_status` resolves cleanly."""
        r1 = self._make_replica(1)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req1_file.write_text('req-done\n', encoding='utf-8')
        payload = mock.Mock(request_id='req-done', status='SUCCEEDED')
        patches = self._base_patches([r1], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        return_value='cancel-req'), \
             mock.patch('sky.serve.service.sdk.get', return_value=[]), \
             mock.patch('sky.serve.service.sdk.api_status',
                        return_value=[payload]) as mock_status, \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is False
        mock_status.assert_called_once_with(request_ids=['req-done'],
                                            all_status=True)
        assert not req1_file.exists()
        mock_remove_replica.assert_called_once_with('my-pool', 1)

    def test_partial_resolution_rewrites_tracking_file_to_unresolved_only(
            self, tmp_path):
        """Drop confirmed-cancelled IDs and retain only unresolved IDs."""
        r1 = self._make_replica(1)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req1_file.write_text('req-1a\nreq-1b\n', encoding='utf-8')
        patches = self._base_patches([r1], [], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        return_value='cancel-req'), \
             mock.patch('sky.serve.service.sdk.get', return_value=['req-1a']), \
             mock.patch('sky.serve.service.sdk.api_status',
                        return_value=[]) as mock_status, \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica), \
             mock.patch(
                 'sky.serve.service.serve_state.add_or_update_replica') as (
                     mock_update_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is True
        mock_status.assert_called_once_with(request_ids=['req-1b'],
                                            all_status=True)
        mock_remove_replica.assert_not_called()
        mock_update_replica.assert_called_once()
        assert req1_file.read_text(encoding='utf-8').splitlines() == ['req-1b']

    def test_preserves_existing_cluster_replica_when_cancel_fails(
            self, tmp_path):
        """Keep existing cluster's replica as FAILED_CLEANUP if cancel fails."""
        r1 = self._make_replica(1)
        req1_file = tmp_path / 'my-pool_replica_1_launch_request_id'
        req1_file.write_text('req-live\n', encoding='utf-8')
        patches = self._base_patches([r1], ['my-pool-1'], tmp_path)
        with mock.patch('sky.serve.service.sdk.api_cancel',
                        side_effect=RuntimeError('cancel failed')), \
             mock.patch(
                 'sky.serve.service.replica_managers.terminate_cluster') as (
                     mock_terminate), \
             mock.patch('sky.serve.service.serve_state.remove_replica') as (
                 mock_remove_replica), \
             mock.patch(
                 'sky.serve.service.serve_state.add_or_update_replica') as (
                     mock_update_replica):
            for p in patches:
                p.start()
            try:
                failed = service._cleanup('my-pool', pool=True)
            finally:
                for p in patches:
                    p.stop()

        assert failed is True
        mock_terminate.assert_not_called()
        mock_remove_replica.assert_not_called()
        mock_update_replica.assert_called_once()
        assert (r1.status_property.sky_down_status ==
                service.replica_managers.common_utils.ProcessStatus.FAILED)
        assert req1_file.read_text(encoding='utf-8').splitlines() == [
            'req-live'
        ]
