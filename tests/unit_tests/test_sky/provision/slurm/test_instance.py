"""Unit tests for sky.provision.slurm.instance."""
import json
import os
from pathlib import Path
import pickle
import shlex
import sqlite3
import subprocess
import sys
from unittest import mock

import pytest

from sky import exceptions
from sky.provision import common
from sky.provision.slurm import instance
from sky.skylet import constants as skylet_constants
from sky.utils import command_runner

_CLUSTER = 'test-cluster'
_PROVIDER_CONFIG = {
    'ssh': {
        'hostname': 'localhost',
        'port': '22',
        'user': 'testuser',
        'private_key': '/path/to/key',
    }
}
_CONTAINER_IMAGE = 'ubuntu:24.04'
_CONTAINER_PROVIDER_CONFIG = {
    **_PROVIDER_CONFIG,
    'container_image': _CONTAINER_IMAGE,
}
_SNAPSHOT_GENERATION = '0123456789abcdef0123456789abcdef'
_NEW_SNAPSHOT_GENERATION = 'fedcba9876543210fedcba9876543210'


def _snapshot_manifest(num_nodes=2, generation=_SNAPSHOT_GENERATION):
    return {
        'version': instance.SNAPSHOT_MANIFEST_VERSION,
        'generation': generation,
        'image_id': 'ubuntu:24.04',
        'created_at': 1234.5,
        'has_job_db': False,
        'nodes': [f'node-{rank}' for rank in range(num_nodes)],
    }


_SHARED_HOME = f'/home/test/.sky_clusters/{_CLUSTER}'


def _command_text(command):
    return shlex.join(command) if isinstance(command, list) else command


def _runner_commands(runner):
    return [_command_text(call.args[0]) for call in runner.run.call_args_list]


def _state_then_gone(job_state):
    """Report `job_state` on the first poll and an empty queue afterwards."""
    polls = []

    def get_states(job_name):
        del job_name
        polls.append(None)
        return [job_state] if len(polls) == 1 else []

    return get_states


@pytest.mark.parametrize('old_id', [None, 'a' * 32])
def test_orphaned_snapshot_isolated_from_new_cluster(tmp_path, monkeypatch,
                                                     old_id):
    old_dir = instance._snapshot_dir(str(tmp_path), _CLUSTER, old_id)
    os.makedirs(old_dir)
    runner = command_runner.LocalProcessCommandRunner()
    instance._write_snapshot_manifest(runner, old_dir,
                                      _snapshot_manifest(num_nodes=2))
    client = mock.MagicMock()
    client.query_jobs.return_value = []
    client.get_jobs_state_by_name.return_value = []
    monkeypatch.setattr(instance, '_make_slurm_client', lambda _: client)
    monkeypatch.setattr(instance, '_make_login_node_runner', lambda _: runner)
    monkeypatch.setattr(instance.slurm_utils, 'is_inside_slurm_cluster',
                        lambda: False)
    original_run = runner.run

    def run(cmd, **kwargs):
        if cmd == ['rm', '-rf', '--', old_dir]:
            return 1, '', 'Permission denied'
        return original_run(cmd, **kwargs)

    monkeypatch.setattr(runner, 'run', run)
    old_provider = dict(_CONTAINER_PROVIDER_CONFIG, sky_base_dir=str(tmp_path))
    if old_id is not None:
        old_provider['snapshot_id'] = old_id
    instance.terminate_instances(_CLUSTER, provider_config=old_provider)
    assert os.path.exists(instance._snapshot_manifest_path(old_dir))

    new_provider = dict(old_provider, snapshot_id='b' * 32)
    assert instance.query_instances.__wrapped__(
        _CLUSTER, _CLUSTER, provider_config=new_provider) == {}

    new_dir = instance._snapshot_dir(str(tmp_path), _CLUSTER, 'b' * 32)
    os.makedirs(new_dir)
    instance._write_snapshot_manifest(runner, new_dir,
                                      _snapshot_manifest(num_nodes=1))
    assert instance.query_instances.__wrapped__(
        _CLUSTER, _CLUSTER, provider_config=new_provider) == {
            'snapshot-rank-0':
                (instance.status_lib.ClusterStatus.STOPPED, None),
        }
    instance.terminate_instances(_CLUSTER, provider_config=new_provider)
    assert not os.path.exists(new_dir)
    assert os.path.exists(instance._snapshot_manifest_path(old_dir))


class TestSnapshotManifest:
    """Tests snapshot manifest parsing and validation."""

    def test_valid_manifest(self):
        manifest = _snapshot_manifest()
        assert instance._validate_snapshot_manifest(
            manifest, expected_num_nodes=2) is manifest

    def test_num_nodes_mismatch(self):
        with pytest.raises(RuntimeError, match='node count does not match'):
            instance._validate_snapshot_manifest(_snapshot_manifest(),
                                                 expected_num_nodes=1)

    def test_invalid_source_nodes(self):
        manifest = _snapshot_manifest()
        manifest['nodes'][1] = ''
        with pytest.raises(RuntimeError, match='source node list'):
            instance._validate_snapshot_manifest(manifest)

    def test_invalid_generation(self):
        manifest = _snapshot_manifest()
        manifest['generation'] = '../other'
        with pytest.raises(RuntimeError, match='invalid generation'):
            instance._validate_snapshot_manifest(manifest)

    def test_missing_manifest(self):
        runner = mock.MagicMock()
        runner.command_as_user.side_effect = shlex.join
        runner.run.return_value = (44, '', '')
        assert instance._read_snapshot_manifest(
            runner, '/home/test/.sky_snapshots/test-cluster') is None

    def test_missing_manifest_probe(self, tmp_path):
        runner = command_runner.LocalProcessCommandRunner()
        assert instance._read_snapshot_manifest(runner, str(tmp_path)) is None

    def test_denied_manifest_probe_raises(self, tmp_path):
        runner = command_runner.LocalProcessCommandRunner()
        denied = tmp_path / 'denied'
        denied.write_text(
            'printf "sudo: a password is required\\n" >&2\nexit 1\n')
        runner.command_as_user = lambda argv: shlex.join(
            ['sh', str(denied), *argv])
        with pytest.raises(exceptions.CommandError):
            instance._read_snapshot_manifest(runner, str(tmp_path))

    @pytest.mark.parametrize('noisy', [False, True])
    @pytest.mark.parametrize('exists', [False, True])
    @pytest.mark.parametrize('denied', [False, True])
    def test_file_probe_with_banner_and_sudo_warning(self, tmp_path, exists,
                                                     denied, noisy):
        runner = command_runner.LocalProcessCommandRunner()
        path = tmp_path / 'ready with spaces'
        if exists:
            path.touch()
        wrapper = tmp_path / 'sudo'
        wrapper.write_text((
            'printf "sudo: unable to resolve host login\\n" >&2\n' if noisy else
            '') + ('printf "sudo: a password is required\\n" >&2\nexit 1\n'
                   if denied else 'exec /bin/test "$@"\n'))
        runner.command_as_user = lambda argv: shlex.join(
            ['sh', str(wrapper), *argv[1:]])
        command = instance._file_exists_command(runner, str(path))
        if noisy:
            command = 'printf "Welcome\\n"; ' + command
        if denied:
            with pytest.raises(exceptions.CommandError):
                instance._run_on_login_node(runner,
                                            command,
                                            'probe failed',
                                            tolerate_returncodes=(1,))
        else:
            rc, stdout = instance._run_on_login_node(runner,
                                                     command,
                                                     'probe failed',
                                                     tolerate_returncodes=(1,))
            assert rc == (0 if exists else 1)
            assert ('Welcome' in stdout) == noisy

    def test_silent_denied_file_probe_raises(self, tmp_path):
        runner = command_runner.LocalProcessCommandRunner()
        runner.command_as_user = lambda argv: 'false'
        with pytest.raises(exceptions.CommandError):
            instance._run_on_login_node(runner,
                                        instance._file_exists_command(
                                            runner, str(tmp_path)),
                                        'probe failed',
                                        tolerate_returncodes=(1,))

    def test_missing_manifest_with_banner_and_warning(self, tmp_path):
        runner = command_runner.LocalProcessCommandRunner()
        original_run = runner.run
        runner.run = lambda cmd, **kwargs: original_run(
            'printf "Welcome\\n"; '
            'printf "sudo: unable to resolve host login\\n" >&2; ' + cmd, **
            kwargs)
        assert instance._read_snapshot_manifest(runner, str(tmp_path)) is None

    def test_read_valid_manifest(self):
        manifest = _snapshot_manifest()
        runner = mock.MagicMock()
        runner.command_as_user.side_effect = shlex.join
        runner.run.return_value = (0, json.dumps(manifest), '')
        assert instance._read_snapshot_manifest(
            runner, '/home/test/.sky_snapshots/test-cluster') == manifest

    def test_read_corrupt_manifest(self):
        runner = mock.MagicMock()
        runner.command_as_user.side_effect = shlex.join
        runner.run.return_value = (0, '{', '')
        with pytest.raises(RuntimeError, match='not valid JSON'):
            instance._read_snapshot_manifest(
                runner, '/home/test/.sky_snapshots/test-cluster')

    def test_manifest_paths_derived_from_generation(self):
        snapshot_dir = '/home/test/.sky_snapshots/test-cluster'
        manifest = _snapshot_manifest()
        manifest['has_job_db'] = True
        generation_dir = (f'{snapshot_dir}/generations/{_SNAPSHOT_GENERATION}')
        rank_paths, job_db_path = instance._manifest_paths(
            snapshot_dir, manifest)
        assert rank_paths == [
            f'{generation_dir}/rank0.sqsh',
            f'{generation_dir}/rank1.sqsh',
        ]
        assert job_db_path == f'{generation_dir}/jobs.db'

    def test_missing_rank_snapshot(self):
        runner = mock.MagicMock()
        runner.command_as_user.side_effect = shlex.join
        runner.run.side_effect = [(0, '', ''), (1, '', '')]
        with pytest.raises(RuntimeError, match='rank 1'):
            instance._validate_snapshot_files(
                runner, '/home/test/.sky_snapshots/test-cluster',
                _snapshot_manifest())

    def test_missing_job_db_snapshot(self):
        manifest = _snapshot_manifest()
        manifest['has_job_db'] = True
        runner = mock.MagicMock()
        runner.command_as_user.side_effect = shlex.join
        runner.run.side_effect = [(0, '', ''), (0, '', ''), (1, '', '')]
        with pytest.raises(RuntimeError, match='missing job database'):
            instance._validate_snapshot_files(
                runner, '/home/test/.sky_snapshots/test-cluster', manifest)

    def test_local_runner_publishes_without_rsync(self, tmp_path):
        """Inside-cluster publication writes the manifest directly.

        The head node's host is not guaranteed to have rsync, so the local
        runner path must not go through it.
        """
        runner = command_runner.LocalProcessCommandRunner()
        rsync = mock.MagicMock(wraps=runner.rsync)
        runner.rsync = rsync
        manifest = _snapshot_manifest()

        instance._write_snapshot_manifest(runner, str(tmp_path), manifest)

        rsync.assert_not_called()
        published = json.loads((tmp_path / 'manifest.json').read_text())
        assert published == manifest


class TestResolveSkyBaseDir:
    """Tests persisted Slurm cluster state directory lookup."""

    def test_uses_persisted_provider_value(self, monkeypatch):
        client = mock.MagicMock()
        get_config = mock.MagicMock(
            side_effect=AssertionError('global config must not be read'))
        monkeypatch.setattr(instance.skypilot_config,
                            'get_effective_region_config', get_config)
        provider_config = {
            **_PROVIDER_CONFIG,
            'sky_base_dir': '/old/shared/path',
        }

        result = instance._resolve_sky_base_dir(client, provider_config)

        assert result == '/old/shared/path'
        get_config.assert_not_called()
        client.get_env.assert_not_called()
        client.get_remote_home_dir.assert_not_called()

    def test_provider_without_value_resolves_current_config(self, monkeypatch):
        client = mock.MagicMock()
        resolve = mock.MagicMock(return_value='/current/shared/path')
        monkeypatch.setattr(instance.slurm_utils, 'resolve_sky_base_dir',
                            resolve)
        provider_config = {
            **_PROVIDER_CONFIG,
            'cluster': 'test-slurm',
        }

        result = instance._resolve_sky_base_dir(client, provider_config)

        assert result == '/current/shared/path'
        resolve.assert_called_once_with('test-slurm', client)


class TestResolveSkyPilotRuntimeDir:
    """Tests inside-cluster runtime directory lookup."""

    def test_inside_cluster_requires_runtime_dir_env(self, monkeypatch):
        monkeypatch.delenv(skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY,
                           raising=False)
        get_cluster = mock.MagicMock(
            side_effect=AssertionError('config fallback must not run'))
        monkeypatch.setattr(instance.slurm_utils,
                            'get_slurm_cluster_from_config', get_cluster)
        client = mock.MagicMock()

        with pytest.raises(RuntimeError, match='SKY_RUNTIME_DIR is not set'):
            instance._resolve_skypilot_runtime_dir(client,
                                                   _PROVIDER_CONFIG,
                                                   _CLUSTER,
                                                   inside_slurm_cluster=True)

        get_cluster.assert_not_called()
        client.get_env.assert_not_called()


@pytest.fixture
def mock_client(monkeypatch):
    """Mock SlurmClient for terminate_instances tests (SSH path)."""
    client = mock.MagicMock()
    monkeypatch.setattr(instance.slurm, 'SlurmClient',
                        mock.MagicMock(return_value=client))
    monkeypatch.setattr(instance.slurm_utils, 'is_inside_slurm_cluster',
                        mock.MagicMock(return_value=False))
    login_runner = mock.MagicMock()
    login_runner.command_as_user.side_effect = shlex.join
    login_runner.run.return_value = (0, '', '')
    monkeypatch.setattr(instance, '_make_login_node_runner',
                        mock.MagicMock(return_value=login_runner))
    monkeypatch.setattr(instance, '_resolve_sky_base_dir',
                        mock.MagicMock(return_value='/home/test'))
    monkeypatch.setattr(instance.slurm_utils, 'get_slurm_cluster_from_config',
                        mock.MagicMock(return_value='test-slurm'))
    monkeypatch.setattr(instance.skypilot_config, 'get_effective_region_config',
                        mock.MagicMock(return_value=None))
    client.test_login_runner = login_runner
    # Make waits resolve quickly in tests that exercise timeouts.
    monkeypatch.setattr(instance, '_TERMINATION_GRACE_PERIOD_SECONDS', 0.05)
    monkeypatch.setattr(instance, '_JOB_TERMINATION_TIMEOUT_SECONDS', 0.05)
    monkeypatch.setattr(instance, 'POLL_INTERVAL_SECONDS', 0.01)
    return client


class TestTerminateInstances:
    """Test terminate_instances() cancellation and escalation logic."""

    @pytest.mark.parametrize('job_state', [
        'COMPLETED',
        'CANCELLED',
        'FAILED',
        'TIMEOUT',
        'NODE_FAIL',
        'PREEMPTED',
        'SPECIAL_EXIT',
        'COMPLETING',
    ])
    def test_terminal_or_completing_state_no_cancel(self, mock_client,
                                                    job_state):
        mock_client.get_jobs_state_by_name.return_value = [job_state]
        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)
        mock_client.cancel_jobs_by_name.assert_not_called()

    def test_no_jobs_found_no_cancel(self, mock_client):
        # A job already gone is the case the cleanup trap could not cover, so
        # the login node reclaims the shared home itself.
        mock_client.get_jobs_state_by_name.return_value = []
        instance.terminate_instances(_CLUSTER,
                                     provider_config=_CONTAINER_PROVIDER_CONFIG)
        mock_client.cancel_jobs_by_name.assert_not_called()
        commands = _runner_commands(mock_client.test_login_runner)
        assert instance._remove_shared_state_script(
            _SHARED_HOME, preserve_logs=False) in commands
        assert any(
            '.sky_snapshots/test-cluster' in command for command in commands)

    def test_snapshot_cleanup_denied_after_cancellation(self, mock_client):
        mock_client.get_jobs_state_by_name.return_value = ['PENDING']
        mock_client.test_login_runner.run.return_value = (
            1, '', 'sudo: a password is required')
        instance.terminate_instances(_CLUSTER,
                                     provider_config=_CONTAINER_PROVIDER_CONFIG)
        mock_client.cancel_jobs_by_name.assert_called_once_with(_CLUSTER,
                                                                signal=None)
        assert _runner_commands(
            mock_client.test_login_runner)[-1] == shlex.join(
                ['rm', '-rf', '--', '/home/test/.sky_snapshots/test-cluster'])

    def test_local_snapshot_cleanup_failure(self, mock_client, monkeypatch):
        runner = mock.MagicMock()
        runner.command_as_user.side_effect = shlex.join
        runner.run.return_value = (1, '', 'Permission denied')
        monkeypatch.setattr(instance.slurm_utils, 'is_inside_slurm_cluster',
                            lambda: True)
        monkeypatch.setattr(instance, '_make_client_and_login_runner',
                            lambda *args: (mock_client, runner))
        mock_client.get_jobs_state_by_name.return_value = ['PENDING']
        instance.terminate_instances(_CLUSTER,
                                     provider_config=_CONTAINER_PROVIDER_CONFIG)
        mock_client.cancel_jobs_by_name.assert_called_once_with(_CLUSTER,
                                                                signal=None)
        assert any('.sky_snapshots/test-cluster' in command
                   for command in _runner_commands(runner))

    def test_non_container_teardown_removes_no_snapshot_path(self, mock_client):
        mock_client.query_jobs.return_value = ['123']
        mock_client.get_job_nodes.return_value = (['node-a'], ['10.0.0.1'])
        mock_client.get_jobs_state_by_name.side_effect = _state_then_gone(
            'RUNNING')

        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)

        assert not any(
            '.sky_snapshots' in command
            for command in _runner_commands(mock_client.test_login_runner))

    @pytest.mark.parametrize('job_state',
                             ['COMPLETING', 'STAGING_OUT', 'SIGNALING'])
    def test_shared_home_untouched_while_job_is_in_the_queue(
            self, mock_client, job_state):
        # A job that has not left the queue may still be running the batch
        # script, and with it the cleanup trap that owns the shared home.
        mock_client.get_jobs_state_by_name.return_value = [job_state]

        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)

        assert _runner_commands(mock_client.test_login_runner) == []

    def test_shared_home_cleanup_runs_after_cancellation(self, mock_client):
        events = []

        def cancel(job_name, signal=None, full=False):
            del job_name
            events.append(f'scancel:{signal}:{full}')

        def run(command, **kwargs):
            del kwargs
            events.append(_command_text(command))
            return 0, '', ''

        mock_client.query_jobs.return_value = ['123']
        mock_client.get_job_nodes.return_value = (['node-a'], ['10.0.0.1'])
        mock_client.get_jobs_state_by_name.side_effect = _state_then_gone(
            'RUNNING')
        mock_client.cancel_jobs_by_name.side_effect = cancel
        mock_client.test_login_runner.run.side_effect = run

        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)

        node_cleanup = next(index for index, event in enumerate(events)
                            if event.startswith('srun '))
        batch_cancel = events.index('scancel:TERM:True')
        cleanup = events.index(
            instance._remove_shared_state_script(_SHARED_HOME,
                                                 preserve_logs=False))
        assert node_cleanup < batch_cancel < cleanup

    @pytest.mark.parametrize('job_state', ['PENDING', 'CONFIGURING'])
    def test_pending_cancels_without_signal(self, mock_client, job_state):
        mock_client.get_jobs_state_by_name.return_value = [job_state]
        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)
        mock_client.cancel_jobs_by_name.assert_called_once_with(_CLUSTER,
                                                                signal=None)

    @pytest.mark.parametrize('job_state', ['STAGING_OUT', 'SIGNALING'])
    def test_transient_state_single_graceful_cancel(self, mock_client,
                                                    job_state):
        # Transient states get the graceful signal but no verify/escalate.
        mock_client.get_jobs_state_by_name.return_value = [job_state]
        instance._cancel_slurm_job(mock_client,
                                   _CLUSTER,
                                   inside_slurm_cluster=False)
        mock_client.cancel_jobs_by_name.assert_called_once_with(_CLUSTER,
                                                                signal='TERM',
                                                                full=True)
        # No polling: only the initial state query.
        assert mock_client.get_jobs_state_by_name.call_count == 1

    def test_autodown_inside_cluster_single_graceful_cancel(
            self, mock_client, monkeypatch):
        # Inside the cluster (autodown), the Skylet performing the teardown
        # runs inside a job step, so no step-level TERM and no
        # verify/escalate.
        monkeypatch.setattr(instance.slurm_utils, 'is_inside_slurm_cluster',
                            mock.MagicMock(return_value=True))
        mock_client.get_jobs_state_by_name.return_value = ['RUNNING']
        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)
        mock_client.cancel_jobs_by_name.assert_called_once_with(_CLUSTER,
                                                                signal='TERM',
                                                                full=True)
        assert mock_client.get_jobs_state_by_name.call_count == 1

    @pytest.mark.parametrize('job_state', ['RUNNING', 'SUSPENDED'])
    def test_graceful_termination_succeeds(self, mock_client, job_state):
        # The job exits (gone from squeue) within the grace period.
        mock_client.get_jobs_state_by_name.side_effect = _state_then_gone(
            job_state)
        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)
        assert mock_client.cancel_jobs_by_name.call_args_list == [
            mock.call(_CLUSTER, signal='TERM'),
            mock.call(_CLUSTER, signal='TERM', full=True),
        ]

    def test_pre_batch_cleanup_runs_between_step_and_batch_term(
            self, monkeypatch):
        client = mock.MagicMock()
        client.get_jobs_state_by_name.return_value = ['RUNNING']
        monkeypatch.setattr(instance, '_wait_for_job_states',
                            mock.MagicMock(return_value=True))
        events = []

        def cancel(job_name, signal=None, full=False):
            assert job_name == _CLUSTER
            events.append((signal, full))

        client.cancel_jobs_by_name.side_effect = cancel

        instance._cancel_slurm_job(
            client,
            _CLUSTER,
            inside_slurm_cluster=False,
            pre_batch_cancel=lambda: events.append('cleanup'),
            pre_step_cancel=lambda: events.append('capture'))

        assert events == ['capture', ('TERM', False), 'cleanup', ('TERM', True)]

    def test_cleanup_failure_still_cancels_allocation(self, mock_client,
                                                      monkeypatch):
        mock_client.query_jobs.return_value = ['123']
        mock_client.get_job_nodes.return_value = (['node-a'], ['10.0.0.1'])
        mock_client.get_jobs_state_by_name.side_effect = _state_then_gone(
            'RUNNING')
        cleanup = mock.MagicMock(side_effect=RuntimeError('cleanup failed'))
        monkeypatch.setattr(instance, '_cleanup_slurm_allocation', cleanup)
        warning = mock.MagicMock()
        monkeypatch.setattr(instance.logger, 'warning', warning)

        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)

        cleanup.assert_called_once()
        assert mock_client.cancel_jobs_by_name.call_args_list == [
            mock.call(_CLUSTER, signal='TERM'),
            mock.call(_CLUSTER, signal='TERM', full=True),
        ]
        warning.assert_called_once()
        assert 'cleanup failed' in warning.call_args.args[0]

    def test_graceful_wait_tolerates_transient_query_failure(self, mock_client):
        # One failed poll inside the wait must not fail the teardown.
        replies = [
            ['RUNNING'],
            exceptions.CommandError(255, 'squeue', 'ssh dropped', None),
        ]

        def get_states(job_name):
            del job_name
            if not replies:
                return []
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        mock_client.get_jobs_state_by_name.side_effect = get_states
        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)
        assert mock_client.cancel_jobs_by_name.call_args_list == [
            mock.call(_CLUSTER, signal='TERM'),
            mock.call(_CLUSTER, signal='TERM', full=True),
        ]

    def test_escalates_when_job_survives_term(self, mock_client):
        # The job stays RUNNING through the grace period (e.g. a step
        # survived the TERM and blocks the batch script from exiting), then
        # exits after the plain scancel.
        def get_states(job_name):
            del job_name
            plain_scancel_issued = mock.call(_CLUSTER) in (
                mock_client.cancel_jobs_by_name.call_args_list)
            return [] if plain_scancel_issued else ['RUNNING']

        mock_client.get_jobs_state_by_name.side_effect = get_states
        instance.terminate_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)
        assert mock_client.cancel_jobs_by_name.call_args_list == [
            mock.call(_CLUSTER, signal='TERM'),
            mock.call(_CLUSTER, signal='TERM', full=True),
            mock.call(_CLUSTER),
        ]

    def test_raises_when_escalation_fails(self, mock_client):
        # The job keeps RUNNING even after the plain scancel.
        mock_client.get_jobs_state_by_name.return_value = ['RUNNING']
        with pytest.raises(RuntimeError, match='still.*running'):
            instance.terminate_instances(_CLUSTER,
                                         provider_config=_PROVIDER_CONFIG)
        assert mock.call(_CLUSTER) in (
            mock_client.cancel_jobs_by_name.call_args_list)

    def test_raises_when_job_wedges_in_completing(self, mock_client):
        # COMPLETING satisfies the grace-period wait (Slurm is tearing the
        # job down), but after escalation a job wedged in COMPLETING still
        # holds the allocation and must be reported, not treated as
        # success.
        def get_states(job_name):
            del job_name
            plain_scancel_issued = mock.call(_CLUSTER) in (
                mock_client.cancel_jobs_by_name.call_args_list)
            return ['COMPLETING'] if plain_scancel_issued else ['RUNNING']

        mock_client.get_jobs_state_by_name.side_effect = get_states
        with pytest.raises(RuntimeError, match='still.*running'):
            instance.terminate_instances(_CLUSTER,
                                         provider_config=_PROVIDER_CONFIG)


class TestWaitForJobStates:
    """Test _wait_for_job_states()."""

    def test_gone_from_queue(self):
        client = mock.MagicMock()
        client.get_jobs_state_by_name.return_value = []
        assert instance._wait_for_job_states(client,
                                             'job',
                                             instance._EXITING_JOB_STATES,
                                             timeout=1)

    def test_completing_counts_as_exiting(self):
        client = mock.MagicMock()
        client.get_jobs_state_by_name.return_value = ['COMPLETING']
        assert instance._wait_for_job_states(client,
                                             'job',
                                             instance._EXITING_JOB_STATES,
                                             timeout=1)

    def test_completing_is_not_terminal(self):
        client = mock.MagicMock()
        client.get_jobs_state_by_name.return_value = ['COMPLETING']
        assert not instance._wait_for_job_states(
            client, 'job', instance._TERMINAL_JOB_STATES, timeout=0)

    def test_running_times_out(self):
        client = mock.MagicMock()
        client.get_jobs_state_by_name.return_value = ['RUNNING']
        assert not instance._wait_for_job_states(
            client, 'job', instance._EXITING_JOB_STATES, timeout=0)

    def test_query_failure_until_deadline_returns_false(self):
        client = mock.MagicMock()
        client.get_jobs_state_by_name.side_effect = exceptions.CommandError(
            255, 'squeue', 'ssh dropped', None)
        assert not instance._wait_for_job_states(
            client, 'job', instance._EXITING_JOB_STATES, timeout=0)


class TestDrainSlurmWorkloadSteps:
    """Tests the pre-snapshot Slurm step drain."""

    @staticmethod
    def _patch_clock(monkeypatch):
        clock = mock.MagicMock()
        elapsed = [0.0]
        clock.monotonic.side_effect = lambda: elapsed[0]

        def sleep(seconds):
            elapsed[0] += seconds

        clock.sleep.side_effect = sleep
        monkeypatch.setattr(instance.time, 'monotonic', clock.monotonic)
        monkeypatch.setattr(instance.time, 'sleep', clock.sleep)
        monkeypatch.setattr(instance, 'POLL_INTERVAL_SECONDS', 1)
        monkeypatch.setattr(instance,
                            '_WORKLOAD_STEP_TERM_GRACE_PERIOD_SECONDS', 1)
        monkeypatch.setattr(instance, '_WORKLOAD_STEP_DRAIN_TIMEOUT_SECONDS', 3)
        return clock

    def test_preserves_only_infrastructure_steps(self):
        client = mock.MagicMock()
        client.list_job_steps.return_value = [
            instance.slurm.JobStepInfo('123.batch', 'batch'),
            instance.slurm.JobStepInfo('123.extern', 'extern'),
            instance.slurm.JobStepInfo('123.0', 'sky-container-keeper'),
            instance.slurm.JobStepInfo('123.1', 'sky-skylet-keeper'),
        ]

        instance._drain_slurm_workload_steps(client, '123')

        client.signal_job_step.assert_not_called()

    def test_terms_task_and_ssh_steps_then_waits_for_exit(self, monkeypatch):
        self._patch_clock(monkeypatch)
        client = mock.MagicMock()
        workload_steps = [
            instance.slurm.JobStepInfo('123.2', 'sky-1'),
            instance.slurm.JobStepInfo('123.3', 'bash'),
        ]
        client.list_job_steps.side_effect = [workload_steps, []]

        instance._drain_slurm_workload_steps(client, '123')

        assert client.signal_job_step.call_args_list == [
            mock.call('123', '123.2', 'TERM'),
            mock.call('123', '123.3', 'TERM'),
        ]

    def test_escalates_surviving_step_to_kill(self, monkeypatch):
        self._patch_clock(monkeypatch)
        client = mock.MagicMock()
        workload_step = instance.slurm.JobStepInfo('123.2', 'sky-1')
        killed = [False]
        client.list_job_steps.side_effect = lambda job_id: ([] if killed[0] else
                                                            [workload_step])

        def signal(job_id, step_id, signal_name):
            del job_id, step_id
            if signal_name == 'KILL':
                killed[0] = True

        client.signal_job_step.side_effect = signal

        instance._drain_slurm_workload_steps(client, '123')

        assert client.signal_job_step.call_args_list == [
            mock.call('123', '123.2', 'TERM'),
            mock.call('123', '123.2', 'KILL'),
        ]

    def test_fails_if_step_survives_kill(self, monkeypatch):
        self._patch_clock(monkeypatch)
        client = mock.MagicMock()
        client.list_job_steps.return_value = [
            instance.slurm.JobStepInfo('123.2', 'bash')
        ]

        with pytest.raises(RuntimeError, match=r'123\.2 \(bash\)'):
            instance._drain_slurm_workload_steps(client, '123')

        assert client.signal_job_step.call_args_list == [
            mock.call('123', '123.2', 'TERM'),
            mock.call('123', '123.2', 'KILL'),
        ]


class TestStopInstances:
    """Tests Slurm container export and stop ordering."""

    @staticmethod
    def _setup(monkeypatch, nodes, inside=False):
        client = mock.MagicMock()
        client.query_jobs.return_value = ['123']
        client.get_job_nodes.return_value = (nodes, [
            f'10.0.0.{i + 1}' for i in range(len(nodes))
        ])
        client.list_job_steps.return_value = []
        login_runner = mock.MagicMock()
        login_runner.command_as_user.side_effect = shlex.join

        def run(command, **kwargs):
            command = _command_text(command)
            del command, kwargs
            return 0, '', ''

        login_runner.run.side_effect = run
        head_runner = mock.MagicMock()
        head_runner.run_driver.return_value = (0, '', '')
        make_client = mock.MagicMock(return_value=client)
        monkeypatch.setattr(instance, '_make_slurm_client', make_client)
        monkeypatch.setattr(instance, '_make_login_node_runner',
                            mock.MagicMock(return_value=login_runner))
        monkeypatch.setattr(instance, '_resolve_sky_base_dir',
                            mock.MagicMock(return_value='/home/test'))
        if inside:
            # Inside the cluster, stop runs from the head node's skylet: the
            # factory must build the local client/runner instead of SSH ones.
            monkeypatch.setattr(instance.slurm_utils, 'is_inside_slurm_cluster',
                                mock.MagicMock(return_value=True))
            slurm_client_factory = mock.MagicMock(return_value=client)
            monkeypatch.setattr(instance.slurm, 'SlurmClient',
                                slurm_client_factory)
            monkeypatch.setattr(instance.command_runner,
                                'LocalProcessCommandRunner',
                                mock.MagicMock(return_value=login_runner))
            monkeypatch.setenv(skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY,
                               '/tmp/test-cluster')
            client.test_slurm_client_factory = slurm_client_factory
        else:
            monkeypatch.setattr(instance.slurm_utils, 'is_inside_slurm_cluster',
                                mock.MagicMock(return_value=False))
        client.test_make_client = make_client
        read_manifest = mock.MagicMock(return_value=None)
        monkeypatch.setattr(instance, '_read_snapshot_manifest', read_manifest)
        new_uuid = mock.MagicMock()
        new_uuid.hex = _NEW_SNAPSHOT_GENERATION
        monkeypatch.setattr(instance.uuid, 'uuid4',
                            mock.MagicMock(return_value=new_uuid))
        monkeypatch.setattr(instance, 'get_cluster_info', mock.MagicMock())
        monkeypatch.setattr(instance, 'get_command_runners',
                            mock.MagicMock(return_value=[head_runner]))
        write_manifest = mock.MagicMock()
        cancel_slurm_job = mock.MagicMock()
        monkeypatch.setattr(instance, '_write_snapshot_manifest',
                            write_manifest)
        monkeypatch.setattr(instance, '_cancel_slurm_job', cancel_slurm_job)
        monkeypatch.setattr(instance.slurm_utils,
                            'get_slurm_cluster_from_config',
                            mock.MagicMock(return_value='test-slurm'))
        client.test_read_manifest = read_manifest
        return (client, login_runner, head_runner, write_manifest,
                cancel_slurm_job)

    def test_stop_writes_current_cluster_snapshot(self, monkeypatch):
        client, login_runner, _, write_manifest, _ = self._setup(
            monkeypatch, ['node-a'])
        provider = dict(_CONTAINER_PROVIDER_CONFIG, snapshot_id='b' * 32)
        snapshot_dir = f'/home/test/.sky_snapshots/{_CLUSTER}/{"b" * 32}'

        instance.stop_instances(_CLUSTER, provider_config=provider)

        client.test_read_manifest.assert_called_once_with(
            login_runner, snapshot_dir)
        assert write_manifest.call_args.args[1] == snapshot_dir
        exports = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
            if 'enroot export' in _command_text(call.args[0])
        ]
        assert len(exports) == 1
        assert f'{snapshot_dir}/.staging-' in exports[0]

    def test_drains_steps_before_snapshotting_job_database(self, monkeypatch):
        client, login_runner, head_runner, _, _ = self._setup(
            monkeypatch, ['node-a'])
        events = []
        head_runner.run_driver.side_effect = lambda *args, **kwargs: (
            events.append('cancel jobs') or (0, '', ''))
        client.list_job_steps.side_effect = lambda job_id: (events.append(
            'drain steps') or [])
        original_run = login_runner.run.side_effect

        def run(command, **kwargs):
            command = _command_text(command)
            if 'sqlite3.connect' in command:
                events.append('backup jobs db')
            return original_run(command, **kwargs)

        login_runner.run.side_effect = run

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        assert events.index('cancel jobs') < events.index('drain steps')
        assert events.index('drain steps') < events.index('backup jobs db')

    def test_exports_all_nodes_then_publishes_manifest(self, monkeypatch):
        nodes = ['node-a', 'node-b']
        _, login_runner, head_runner, write_manifest, cancel_slurm_job = (
            self._setup(monkeypatch, nodes))

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        driver_commands = [
            _command_text(call.args[0])
            for call in head_runner.run_driver.call_args_list
        ]
        assert len(driver_commands) == 2
        assert driver_commands[0].startswith('test -f ')
        assert driver_commands[0].endswith('/skypilot-runtime/bin/activate')
        assert 'cancel_jobs_encoded_results' in driver_commands[1]
        head_runner.run.assert_not_called()
        stop_skylet_commands = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
            if 'skylet_pid' in _command_text(call.args[0])
        ]
        assert len(stop_skylet_commands) == 1
        stop_skylet_command = stop_skylet_commands[0]
        assert 'rm -f --' in stop_skylet_command
        assert (stop_skylet_command.index('.sky/skylet_start') <
                stop_skylet_command.index('.sky/skylet_pid'))
        manifest = write_manifest.call_args.args[2]
        assert manifest['generation'] == _NEW_SNAPSHOT_GENERATION
        assert manifest['nodes'] == nodes
        assert manifest['has_job_db'] is True
        export_commands = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
            if 'enroot export' in _command_text(call.args[0])
        ]
        assert len(export_commands) == 2
        assert all('enroot export -f' in command for command in export_commands)
        assert all(f'.staging-{_NEW_SNAPSHOT_GENERATION}' in command
                   for command in export_commands)
        assert any(
            '--nodelist=node-a' in command for command in export_commands)
        assert any(
            '--nodelist=node-b' in command for command in export_commands)
        backup_job_db_commands = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
            if 'sqlite3.connect' in _command_text(call.args[0])
        ]
        assert len(backup_job_db_commands) == 1
        backup_job_db_script = shlex.split(backup_job_db_commands[0])[-1]
        assert backup_job_db_script.startswith(
            'export SKY_RUNTIME_DIR=/tmp/test-cluster && ')
        assert skylet_constants.SKY_SLURM_PYTHON_CMD in backup_job_db_script
        assert '/usr/bin/python3 -c' not in backup_job_db_script
        cancel_slurm_job.assert_called_once()

    def test_cleanup_allocation_runs_on_every_node(self, monkeypatch):
        client = mock.MagicMock()
        login_runner = mock.MagicMock()
        login_runner.command_as_user.side_effect = shlex.join
        login_runner.run.return_value = (0, '', '')
        monkeypatch.setattr(instance.skypilot_config,
                            'get_effective_region_config',
                            mock.MagicMock(return_value=None))
        monkeypatch.setattr(instance, '_resolve_sky_base_dir',
                            mock.MagicMock(return_value='/home/test'))
        monkeypatch.setattr(instance.slurm_utils,
                            'get_slurm_cluster_from_config',
                            mock.MagicMock(return_value='test-slurm'))

        instance._cleanup_slurm_allocation(client, login_runner, _CLUSTER,
                                           _PROVIDER_CONFIG, '123',
                                           ['node-a', 'node-b'])

        node_cleanup = _command_text(login_runner.run.call_args_list[0].args[0])
        assert '--jobid=123' in node_cleanup
        assert '--nodes=2 --ntasks-per-node=1' in node_cleanup
        assert 'pyxis_test-cluster' in node_cleanup
        assert 'pyxis_123_test-cluster' in node_cleanup
        assert ('for ((attempt = 1; attempt <= 30; attempt++)); do\n'
                '            if ! container_exists "$enroot_name"; then'
                in node_cleanup)
        assert 'rm -rf -- /tmp/test-cluster' in node_cleanup
        # The shared cluster home is left to the batch script's cleanup trap.
        login_runner.run.assert_called_once()

    def test_remove_shared_state_script_preserves_logs(self):
        script = instance._remove_shared_state_script(
            '/home/test/.sky_clusters/test-cluster', preserve_logs=True)
        assert "'!' -name sky_logs" in script
        assert '-print -quit' in script
        # The verification must fail when find itself errors (e.g. a stale
        # file handle), not only when leftovers remain.
        assert '[ -z "$leftovers" ]' in script

    def test_remove_shared_state_script_retries_until_verified(self):
        script = instance._remove_shared_state_script(
            '/home/test/.sky_clusters/test-cluster', preserve_logs=False)
        assert script.count('sleep') == 1
        assert 'exit 0' in script
        assert 'exit 1' in script

    def test_cleanup_never_removes_an_already_empty_home(self, tmp_path):
        # The allocation's cleanup trap owns the removal, so a teardown under
        # a sudoers policy that grants no rm must not reach one.
        fake_bin = tmp_path / 'bin'
        fake_bin.mkdir()
        (fake_bin / 'rm').write_text('#!/bin/bash\n'
                                     'echo "$@" >> "$CLEANUP_LOG"\n'
                                     'exit 1\n')
        os.chmod(fake_bin / 'rm', 0o755)
        log_file = tmp_path / 'cleanup.log'
        log_file.touch()
        env = {
            **os.environ, 'PATH': f'{fake_bin}:{os.environ["PATH"]}',
            'CLEANUP_LOG': str(log_file)
        }
        script = instance._remove_shared_state_script(str(
            tmp_path / '.sky_clusters' / _CLUSTER),
                                                      preserve_logs=False)

        result = subprocess.run(['/bin/bash', '-c', script],
                                check=False,
                                capture_output=True,
                                text=True,
                                env=env)

        assert result.returncode == 0, result.stderr
        assert log_file.read_text() == ''

    def test_cleanup_fails_after_exhausted_retries(self, monkeypatch, tmp_path):
        # A removal that keeps failing must not be reported as success.
        fake_bin = tmp_path / 'bin'
        fake_bin.mkdir()
        (fake_bin / 'rm').write_text('#!/bin/bash\nexit 1\n')
        os.chmod(fake_bin / 'rm', 0o755)
        home = tmp_path / '.sky_clusters' / _CLUSTER
        (home / 'sky_workdir').mkdir(parents=True)
        (home / 'sky_workdir' / 'file').write_text('state')
        env = {**os.environ, 'PATH': f'{fake_bin}:{os.environ["PATH"]}'}
        monkeypatch.setattr(instance,
                            '_SHARED_STATE_CLEANUP_RETRY_INTERVAL_SECONDS', 0)
        script = instance._remove_shared_state_script(str(home),
                                                      preserve_logs=False)

        result = subprocess.run(['/bin/bash', '-c', script],
                                check=False,
                                capture_output=True,
                                text=True,
                                env=env)

        assert result.returncode == 1
        assert (home / 'sky_workdir' / 'file').exists()

    def test_cleanup_retries_stale_removal(self, monkeypatch, tmp_path):
        # A stale NFS handle fails the first rm and clears later: the cleanup
        # script must retry instead of leaving a half-deleted home behind.
        fake_bin = tmp_path / 'bin'
        fake_bin.mkdir()
        real_rm = subprocess.run(['/usr/bin/which', 'rm'],
                                 check=True,
                                 capture_output=True,
                                 text=True).stdout.strip()
        (fake_bin /
         'rm').write_text('#!/bin/bash\n'
                          'echo "$@" >> "$CLEANUP_LOG"\n'
                          '[ "$(wc -l < "$CLEANUP_LOG")" -ge 2 ] && exec ' +
                          real_rm + ' "$@"\n'
                          'exit 1\n')
        os.chmod(fake_bin / 'rm', 0o755)
        home = tmp_path / '.sky_clusters' / _CLUSTER
        (home / 'sky_workdir').mkdir(parents=True)
        (home / 'sky_workdir' / 'file').write_text('state')
        log_file = tmp_path / 'cleanup.log'
        log_file.touch()
        env = {
            **os.environ, 'PATH': f'{fake_bin}:{os.environ["PATH"]}',
            'CLEANUP_LOG': str(log_file)
        }
        monkeypatch.setattr(instance,
                            '_SHARED_STATE_CLEANUP_RETRY_INTERVAL_SECONDS', 0)
        script = instance._remove_shared_state_script(str(home),
                                                      preserve_logs=False)

        result = subprocess.run(['/bin/bash', '-c', script],
                                check=False,
                                capture_output=True,
                                text=True,
                                env=env)

        assert result.returncode == 0, result.stderr
        assert not home.exists()
        assert len(log_file.read_text().splitlines()) == 2

    def test_leftover_cleanup_preserves_logs(self, tmp_path):
        login_runner = mock.MagicMock()
        login_runner.command_as_user.side_effect = shlex.join

        def run(command, **kwargs):
            del kwargs
            result = subprocess.run(
                ['/bin/bash', '-c', _command_text(command)],
                check=False,
                capture_output=True,
                text=True)
            return result.returncode, result.stdout, result.stderr

        login_runner.run.side_effect = run
        cluster_home = tmp_path / '.sky_clusters' / _CLUSTER
        log_file = cluster_home / 'sky_logs' / '1-job' / 'run.log'
        log_file.parent.mkdir(parents=True)
        log_file.write_text('job output')
        stale_state = cluster_home / '.sky' / 'state'
        stale_state.parent.mkdir()
        stale_state.write_text('state')
        workdir = cluster_home / 'sky_workdir'
        workdir.mkdir()

        instance._remove_leftover_shared_state(mock.MagicMock(),
                                               login_runner,
                                               _CLUSTER,
                                               str(cluster_home),
                                               preserve_logs=True)

        assert log_file.read_text() == 'job output'
        assert not stale_state.parent.exists()
        assert not workdir.exists()

    def test_stop_cleanup_preserves_logs(self, monkeypatch):
        self._setup(monkeypatch, ['node-a'])
        remove_leftover = mock.MagicMock()
        monkeypatch.setattr(instance, '_remove_leftover_shared_state',
                            remove_leftover)

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        assert remove_leftover.call_args.args[3] == _SHARED_HOME
        assert remove_leftover.call_args.kwargs == {'preserve_logs': True}

    def test_stop_cleanup_failure_still_cancels_after_manifest(
            self, monkeypatch):
        cancel_slurm_job = instance._cancel_slurm_job
        client, _, _, write_manifest, _ = self._setup(monkeypatch, ['node-a'])
        monkeypatch.setattr(instance, '_cancel_slurm_job', cancel_slurm_job)
        client.get_jobs_state_by_name.side_effect = _state_then_gone('RUNNING')
        events = []
        write_manifest.side_effect = lambda *args: events.append('manifest')

        def fail_cleanup(*args, **kwargs):
            del args, kwargs
            events.append('cleanup')
            raise RuntimeError('cleanup failed')

        cleanup = mock.MagicMock(side_effect=fail_cleanup)
        monkeypatch.setattr(instance, '_cleanup_slurm_allocation', cleanup)

        def cancel(job_name, signal=None, full=False):
            assert job_name == _CLUSTER
            events.append(('cancel', signal, full))

        client.cancel_jobs_by_name.side_effect = cancel
        warning = mock.MagicMock()
        monkeypatch.setattr(instance.logger, 'warning', warning)

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        write_manifest.assert_called_once()
        cleanup.assert_called_once()
        assert events == [
            'manifest',
            ('cancel', 'TERM', False),
            'cleanup',
            ('cancel', 'TERM', True),
        ]
        warning.assert_called_once()
        assert 'cleanup failed' in warning.call_args.args[0]

    def test_stop_without_container_image_is_rejected(self, monkeypatch):
        _, _, head_runner, write_manifest, cancel_slurm_job = (self._setup(
            monkeypatch, ['node-a']))

        with pytest.raises(exceptions.NotSupportedError,
                           match='no container image'):
            instance.stop_instances(_CLUSTER, provider_config=_PROVIDER_CONFIG)

        # Nothing that touches the allocation may run: the cluster cannot
        # be snapshotted without persisted container metadata.
        head_runner.run_driver.assert_not_called()
        write_manifest.assert_not_called()
        cancel_slurm_job.assert_not_called()

    def test_missing_runtime_venv_skips_job_cancellation(self, monkeypatch):
        _, _, head_runner, write_manifest, cancel_slurm_job = (self._setup(
            monkeypatch, ['node-a']))
        head_runner.run_driver.side_effect = [(1, '', ''), (0, '', '')]
        warning = mock.MagicMock()
        monkeypatch.setattr(instance.logger, 'warning', warning)

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        # The venv check ran, the cancel itself was skipped, and the stop
        # continued so the cluster can still be recovered.
        head_runner.run_driver.assert_called_once()
        assert head_runner.run_driver.call_args.args[0].startswith('test -f ')
        warning.assert_called_once()
        assert 'runtime venv missing' in warning.call_args.args[0]
        write_manifest.assert_called_once()
        cancel_slurm_job.assert_called_once()

    def test_missing_runtime_venv_skips_local_cancel(self, monkeypatch):
        _, local_runner, _, write_manifest, cancel_slurm_job = (self._setup(
            monkeypatch, ['node-a'], inside=True))

        def run(command, **kwargs):
            command = _command_text(command)
            del kwargs
            if (command.startswith('test -f ') and
                    '/skypilot-runtime/bin/activate' in command):
                return 1, '', ''
            return 0, '', ''

        local_runner.run.side_effect = run
        warning = mock.MagicMock()
        monkeypatch.setattr(instance.logger, 'warning', warning)

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        commands = [
            _command_text(call.args[0])
            for call in local_runner.run.call_args_list
        ]
        assert not any(
            'cancel_jobs_encoded_results' in command for command in commands)
        warning.assert_called_once()
        assert 'runtime venv missing' in warning.call_args.args[0]
        write_manifest.assert_called_once()
        cancel_slurm_job.assert_called_once()

    def test_export_failure_preserves_previous_snapshot(self, monkeypatch):
        client, login_runner, _, write_manifest, cancel_slurm_job = self._setup(
            monkeypatch, ['node-a', 'node-b'])
        previous_manifest = _snapshot_manifest()
        client.test_read_manifest.return_value = previous_manifest
        original_run = login_runner.run.side_effect

        def fail_rank_one(command, **kwargs):
            command = _command_text(command)
            if 'enroot export' in command and 'rank1.sqsh' in command:
                return 7, '', 'export failed'
            return original_run(command, **kwargs)

        login_runner.run.side_effect = fail_rank_one

        with pytest.raises(exceptions.CommandError, match='rank 1'):
            instance.stop_instances(_CLUSTER,
                                    provider_config=_CONTAINER_PROVIDER_CONFIG)

        write_manifest.assert_not_called()
        cancel_slurm_job.assert_not_called()
        previous_generation_dir = instance._snapshot_generation_dir(
            '/home/test/.sky_snapshots/test-cluster',
            previous_manifest['generation'])
        commands = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
        ]
        assert not any(
            previous_generation_dir in command for command in commands)

    def test_previous_generation_removed_after_manifest_publish(
            self, monkeypatch):
        client, login_runner, _, write_manifest, _ = self._setup(
            monkeypatch, ['node-a'])
        previous_manifest = _snapshot_manifest(num_nodes=1)
        client.test_read_manifest.return_value = previous_manifest
        previous_generation_dir = instance._snapshot_generation_dir(
            '/home/test/.sky_snapshots/test-cluster',
            previous_manifest['generation'])
        original_run = login_runner.run.side_effect
        events = []

        def record_snapshot_events(command, **kwargs):
            command = _command_text(command)
            if command.startswith("test '!' -e ") and 'mv --' in command:
                events.append('commit generation')
            if command == f'rm -rf -- {previous_generation_dir}':
                events.append('remove previous generation')
            return original_run(command, **kwargs)

        login_runner.run.side_effect = record_snapshot_events
        write_manifest.side_effect = lambda *args: events.append(
            'publish manifest')

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        assert events == [
            'commit generation',
            'publish manifest',
            'remove previous generation',
        ]

    def test_manifest_publish_failure_preserves_generations(self, monkeypatch):
        client, login_runner, _, write_manifest, cancel_slurm_job = self._setup(
            monkeypatch, ['node-a'])
        previous_manifest = _snapshot_manifest(num_nodes=1)
        client.test_read_manifest.return_value = previous_manifest
        write_manifest.side_effect = RuntimeError('publish failed')

        with pytest.raises(RuntimeError, match='publish failed'):
            instance.stop_instances(_CLUSTER,
                                    provider_config=_CONTAINER_PROVIDER_CONFIG)

        previous_generation_dir = instance._snapshot_generation_dir(
            '/home/test/.sky_snapshots/test-cluster',
            previous_manifest['generation'])
        new_generation_dir = instance._snapshot_generation_dir(
            '/home/test/.sky_snapshots/test-cluster', _NEW_SNAPSHOT_GENERATION)
        commands = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
        ]
        remove_commands = [
            command for command in commands if command.startswith('rm -rf -- ')
        ]
        assert not any(
            previous_generation_dir in command for command in remove_commands)
        assert not any(
            new_generation_dir in command for command in remove_commands)
        cancel_slurm_job.assert_not_called()

    def test_missing_container_preserves_existing_snapshot(self, monkeypatch):
        client, login_runner, _, write_manifest, cancel_slurm_job = self._setup(
            monkeypatch, ['node-a', 'node-b'])
        client.test_read_manifest.return_value = _snapshot_manifest()
        original_run = login_runner.run.side_effect

        def fail_node_preflight(command, **kwargs):
            command = _command_text(command)
            if ('enroot list' in command and 'enroot export' not in command and
                    '--nodelist=node-b' in command):
                return 1, '', 'Pyxis container not found on node node-b'
            return original_run(command, **kwargs)

        login_runner.run.side_effect = fail_node_preflight

        with pytest.raises(exceptions.CommandError, match='node node-b'):
            instance.stop_instances(_CLUSTER,
                                    provider_config=_CONTAINER_PROVIDER_CONFIG)

        commands = [
            _command_text(call.args[0])
            for call in login_runner.run.call_args_list
        ]
        assert not any(
            command.startswith(
                'rm -rf -- /home/test/.sky_snapshots/test-cluster')
            for command in commands)
        write_manifest.assert_not_called()
        cancel_slurm_job.assert_not_called()

    def test_inside_cluster_uses_local_execution(self, monkeypatch):
        (client, local_runner, head_runner, write_manifest,
         cancel_slurm_job) = self._setup(monkeypatch, ['node-a'], inside=True)

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        # No SSH to the login node: the local client is built directly.
        client.test_make_client.assert_not_called()
        client.test_slurm_client_factory.assert_called_once_with(
            is_inside_slurm_cluster=True)
        # The job-driver cancel runs locally instead of via srun over SSH.
        instance.get_command_runners.assert_not_called()
        head_runner.run_driver.assert_not_called()
        cancel_commands = [
            _command_text(call.args[0])
            for call in local_runner.run.call_args_list
            if 'cancel_jobs_encoded_results' in _command_text(call.args[0])
        ]
        assert len(cancel_commands) == 1
        assert cancel_commands[0].startswith(
            f'export {skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}=/tmp/'
            'test-cluster && ')
        write_manifest.assert_called_once()
        cancel_slurm_job.assert_called_once()
        assert cancel_slurm_job.call_args.args[2] is True

    def test_inside_cluster_skips_skylet_kill(self, monkeypatch):
        _, local_runner, _, _, _ = self._setup(monkeypatch, ['node-a'],
                                               inside=True)

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        # The skylet executing the stop is the process the skylet-kill step
        # would stop, so the stop flow must not touch its keeper spec or pid.
        commands = [
            _command_text(call.args[0])
            for call in local_runner.run.call_args_list
        ]
        assert not any('skylet_pid' in command for command in commands)
        assert not any('skylet_start' in command for command in commands)

    def test_inside_cluster_cancels_after_manifest_without_precleanup(
            self, monkeypatch):
        cancel_slurm_job = instance._cancel_slurm_job
        (client, local_runner, _, write_manifest, _) = self._setup(monkeypatch,
                                                                   ['node-a'],
                                                                   inside=True)
        monkeypatch.setattr(instance, '_cancel_slurm_job', cancel_slurm_job)
        client.get_jobs_state_by_name.return_value = ['RUNNING']
        events = []
        original_run = local_runner.run.side_effect

        def run(command, **kwargs):
            command = _command_text(command)
            if 'cancel_jobs_encoded_results' in command:
                events.append('cancel jobs')
            if 'sqlite3.connect' in command:
                events.append('backup jobs db')
            if command.startswith("test '!' -e ") and 'mv --' in command:
                events.append('commit generation')
            return original_run(command, **kwargs)

        local_runner.run.side_effect = run
        client.list_job_steps.side_effect = lambda job_id: (events.append(
            'drain steps') or [])
        write_manifest.side_effect = lambda *args: events.append(
            'publish manifest')
        cleanup = mock.MagicMock()
        monkeypatch.setattr(instance, '_cleanup_slurm_allocation', cleanup)

        def cancel(job_name, signal=None, full=False):
            assert job_name == _CLUSTER
            events.append(('cancel', signal, full))

        client.cancel_jobs_by_name.side_effect = cancel

        instance.stop_instances(_CLUSTER,
                                provider_config=_CONTAINER_PROVIDER_CONFIG)

        assert events == [
            'cancel jobs',
            'drain steps',
            'backup jobs db',
            'commit generation',
            'publish manifest',
            ('cancel', 'TERM', True),
        ]
        cleanup.assert_not_called()
        # Fire-and-forget: the only state query is the pre-cancel one.
        assert client.get_jobs_state_by_name.call_count == 1

    def test_inside_cluster_cancel_failure_preserves_runtime_state(
            self, monkeypatch):
        cancel_slurm_job = instance._cancel_slurm_job
        (client, local_runner, _, write_manifest, _) = self._setup(monkeypatch,
                                                                   ['node-a'],
                                                                   inside=True)
        monkeypatch.setattr(instance, '_cancel_slurm_job', cancel_slurm_job)
        client.get_jobs_state_by_name.return_value = ['RUNNING']
        client.cancel_jobs_by_name.side_effect = RuntimeError('scancel failed')
        cleanup = mock.MagicMock()
        monkeypatch.setattr(instance, '_cleanup_slurm_allocation', cleanup)

        with pytest.raises(RuntimeError, match='scancel failed'):
            instance.stop_instances(_CLUSTER,
                                    provider_config=_CONTAINER_PROVIDER_CONFIG)

        write_manifest.assert_called_once()
        cleanup.assert_not_called()
        commands = [
            _command_text(call.args[0])
            for call in local_runner.run.call_args_list
        ]
        assert not any(
            command == 'rm -rf -- /tmp/test-cluster' for command in commands)


class TestGetCommandRunners:
    """Container-ness must come from persisted config, not a filesystem probe."""

    @staticmethod
    def _cluster_info(provider_config):
        instance_info = instance.common.InstanceInfo(
            instance_id='123,node-a',
            internal_ip='10.0.0.1',
            external_ip='login.example.com',
            ssh_port=22,
            tags={
                instance.constants.TAG_SKYPILOT_CLUSTER_NAME: _CLUSTER,
                'job_id': '123',
                'node': 'node-a',
            },
            node_name='123,node-a')
        return instance.common.ClusterInfo(
            instances={'123,node-a': [instance_info]},
            head_instance_id='123,node-a',
            provider_name='slurm',
            provider_config=provider_config,
        )

    @staticmethod
    def _resolve_paths(monkeypatch, client):
        monkeypatch.setattr(instance.slurm, 'SlurmClient',
                            mock.MagicMock(return_value=client))
        monkeypatch.setattr(instance, '_resolve_sky_base_dir',
                            mock.MagicMock(return_value='/home/test'))
        monkeypatch.setattr(instance.skypilot_config,
                            'get_effective_region_config',
                            mock.MagicMock(return_value=None))
        monkeypatch.setattr(instance.slurm_utils,
                            'get_slurm_cluster_from_config',
                            mock.MagicMock(return_value='test-slurm'))

    @staticmethod
    def _provider_config(tmp_path, container: bool) -> dict:
        key = tmp_path / 'key'
        key.write_text('')
        config = {
            **_PROVIDER_CONFIG,
            'ssh': {
                **_PROVIDER_CONFIG['ssh'],
                'private_key': str(key),
            },
        }
        if container:
            config['container_image'] = _CONTAINER_IMAGE
        return config

    def test_container_cluster_gets_container_runners(self, monkeypatch,
                                                      tmp_path):
        self._resolve_paths(monkeypatch, mock.MagicMock())

        runners = instance.get_command_runners(
            self._cluster_info(self._provider_config(tmp_path, container=True)))

        assert len(runners) == 1
        assert runners[0].container_args is not None
        assert ':exec' in runners[0].container_args

    def test_non_container_cluster_runs_on_host(self, monkeypatch, tmp_path):
        self._resolve_paths(monkeypatch, mock.MagicMock())

        runners = instance.get_command_runners(
            self._cluster_info(self._provider_config(tmp_path,
                                                     container=False)))

        assert len(runners) == 1
        assert runners[0].container_args is None

    def test_false_filesystem_probe_does_not_cause_host_execution(
            self, monkeypatch, tmp_path):
        # A stale NFS lookup previously made this check return False for a
        # running container cluster, silently executing it on the host.
        client = mock.MagicMock()
        client.check_file_exists.return_value = False
        self._resolve_paths(monkeypatch, client)

        runners = instance.get_command_runners(
            self._cluster_info(self._provider_config(tmp_path, container=True)))

        client.check_file_exists.assert_not_called()
        assert runners[0].container_args is not None


class TestQueryInstances:
    """Tests manifest-backed Slurm stopped status."""

    def test_manifest_reports_each_rank_stopped(self, monkeypatch):
        client = mock.MagicMock()
        client.query_jobs.return_value = []
        monkeypatch.setattr(instance.slurm, 'SlurmClient',
                            mock.MagicMock(return_value=client))
        login_runner = mock.MagicMock()
        login_runner.command_as_user.side_effect = shlex.join
        monkeypatch.setattr(instance, '_make_login_node_runner',
                            mock.MagicMock(return_value=login_runner))
        get_config = mock.MagicMock(
            side_effect=AssertionError('global config must not be read'))
        monkeypatch.setattr(instance.skypilot_config,
                            'get_effective_region_config', get_config)
        manifest = _snapshot_manifest(num_nodes=2)
        read_manifest = mock.MagicMock(return_value=manifest)
        monkeypatch.setattr(instance, '_read_snapshot_manifest', read_manifest)
        sleep = mock.MagicMock()
        monkeypatch.setattr(instance.time, 'sleep', sleep)
        provider_config = {
            **_CONTAINER_PROVIDER_CONFIG,
            'sky_base_dir': '/home/test',
        }

        statuses = instance.query_instances('test-cluster',
                                            _CLUSTER,
                                            provider_config=provider_config,
                                            retry_if_missing=True)

        assert statuses == {
            'snapshot-rank-0':
                (instance.status_lib.ClusterStatus.STOPPED, None),
            'snapshot-rank-1':
                (instance.status_lib.ClusterStatus.STOPPED, None),
        }
        read_manifest.assert_called_once_with(
            login_runner, '/home/test/.sky_snapshots/test-cluster')
        assert client.query_jobs.call_count == 8
        sleep.assert_not_called()
        get_config.assert_not_called()

    def test_running_job_ignores_recent_terminal_allocation(self, monkeypatch):
        client = mock.MagicMock()

        def query_jobs(job_name, states):
            del job_name
            if states == ['running']:
                return ['new-job']
            if states == ['completed']:
                return ['old-job']
            return []

        client.query_jobs.side_effect = query_jobs
        client.get_job_nodes.return_value = (['node-a'], ['10.0.0.1'])
        client.get_job_reason.return_value = 'None'
        monkeypatch.setattr(instance.slurm, 'SlurmClient',
                            mock.MagicMock(return_value=client))
        read_manifest = mock.MagicMock()
        monkeypatch.setattr(instance, '_read_snapshot_manifest', read_manifest)

        statuses = instance.query_instances('test-cluster',
                                            _CLUSTER,
                                            provider_config=_PROVIDER_CONFIG,
                                            non_terminated_only=False)

        assert statuses == {
            instance.slurm_utils.instance_id('new-job', 'node-a'):
                (instance.status_lib.ClusterStatus.UP, None)
        }
        read_manifest.assert_not_called()

    def test_configuring_job_is_init(self, monkeypatch):
        client = mock.MagicMock()
        client.query_jobs.side_effect = (
            lambda job_name, states: ['booting-job']
            if states == ['configuring'] else [])
        client.get_job_nodes.return_value = (['node-a'], ['10.0.0.1'])
        monkeypatch.setattr(instance.slurm, 'SlurmClient',
                            mock.MagicMock(return_value=client))

        statuses = instance.query_instances('test-cluster',
                                            _CLUSTER,
                                            provider_config=_PROVIDER_CONFIG)

        assert statuses == {
            instance.slurm_utils.instance_id('booting-job', 'node-a'):
                (instance.status_lib.ClusterStatus.INIT, None)
        }

    def test_container_snapshot_denial_keeps_status_unknown(self, mock_client):
        mock_client.query_jobs.return_value = []
        mock_client.test_login_runner.run.return_value = (
            2, '', 'sudo: a password is required')
        with pytest.raises(exceptions.CommandError):
            instance.query_instances.__wrapped__(
                _CLUSTER, _CLUSTER, provider_config=_CONTAINER_PROVIDER_CONFIG)

    def test_retries_missing_job(self, mock_client, monkeypatch):
        running_queries = 0

        def query_jobs(job_name, state_filters):
            nonlocal running_queries
            assert job_name == _CLUSTER
            if state_filters == ['running']:
                running_queries += 1
                if running_queries == 2:
                    return ['386700']
            return []

        mock_client.query_jobs.side_effect = query_jobs
        mock_client.get_job_nodes.return_value = (['node-a'], None)
        monkeypatch.setattr(instance, '_read_snapshot_manifest',
                            mock.MagicMock(return_value=None))
        sleep = mock.MagicMock()
        monkeypatch.setattr(instance.time, 'sleep', sleep)

        result = instance.query_instances(_CLUSTER,
                                          _CLUSTER,
                                          provider_config=_PROVIDER_CONFIG,
                                          retry_if_missing=True)

        assert result == {
            'job386700-node-a': (instance.status_lib.ClusterStatus.UP, None)
        }
        assert running_queries == 2
        sleep.assert_called_once_with(
            instance._QUERY_INSTANCES_RETRY_INTERVAL_SECONDS)

    def test_does_not_retry_when_terminal_job_is_found(self, mock_client,
                                                       monkeypatch):

        def query_jobs(job_name, state_filters):
            assert job_name == _CLUSTER
            if state_filters == ['completed']:
                return ['386700']
            return []

        mock_client.query_jobs.side_effect = query_jobs
        mock_client.get_job_reason.return_value = 'Completed'
        read_manifest = mock.MagicMock(return_value=None)
        monkeypatch.setattr(instance, '_read_snapshot_manifest', read_manifest)
        sleep = mock.MagicMock()
        monkeypatch.setattr(instance.time, 'sleep', sleep)

        result = instance.query_instances(_CLUSTER,
                                          _CLUSTER,
                                          provider_config=_PROVIDER_CONFIG,
                                          retry_if_missing=True)

        assert not result
        assert mock_client.query_jobs.call_count == 8
        mock_client.get_job_reason.assert_called_once_with('386700')
        read_manifest.assert_not_called()
        sleep.assert_not_called()

    def test_does_not_retry_by_default(self, mock_client, monkeypatch):
        mock_client.query_jobs.return_value = []
        monkeypatch.setattr(instance, '_read_snapshot_manifest',
                            mock.MagicMock(return_value=None))
        sleep = mock.MagicMock()
        monkeypatch.setattr(instance.time, 'sleep', sleep)

        result = instance.query_instances(_CLUSTER,
                                          _CLUSTER,
                                          provider_config=_PROVIDER_CONFIG,
                                          retry_if_missing=False)

        assert not result
        assert mock_client.query_jobs.call_count == 8
        sleep.assert_not_called()

    def test_retry_exhaustion_returns_empty(self, mock_client, monkeypatch):
        mock_client.query_jobs.return_value = []
        read_manifest = mock.MagicMock(return_value=None)
        monkeypatch.setattr(instance, '_read_snapshot_manifest', read_manifest)
        monkeypatch.setattr(instance.time, 'sleep', mock.MagicMock())

        result = instance.query_instances(_CLUSTER,
                                          _CLUSTER,
                                          provider_config=_PROVIDER_CONFIG,
                                          retry_if_missing=True)

        assert not result
        expected_rounds = 1 + instance._MAX_QUERY_INSTANCES_RETRIES
        assert mock_client.query_jobs.call_count == 8 * expected_rounds
        read_manifest.assert_not_called()


class TestRecordPendingReason:
    """The squeue pending reason is persisted as a launch-progress event."""

    def test_records_reason_with_dedup(self):
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_pending_reason(_CLUSTER, 'QOSGrpGRES', 'h200')
        add_event.assert_called_once_with(
            _CLUSTER,
            new_status=None,
            reason='Launching (pending: QOSGrpGRES; partition: h200)',
            event_type=instance.global_user_state.ClusterEventType.
            LAUNCH_PROGRESS,
            nop_if_duplicate=True,
        )

    def test_records_without_a_partition(self):
        """The partition is optional: a reader has to cope with the shape that
        carries no partition, since events written before this existed do
        not."""
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_pending_reason(_CLUSTER, 'Resources', None)
        assert (add_event.call_args.kwargs['reason'] ==
                'Launching (pending: Resources)')

    @pytest.mark.parametrize('reason', [None, ''])
    def test_skips_empty_reason(self, reason):
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_pending_reason(_CLUSTER, reason, 'h200')
        add_event.assert_not_called()

    def test_swallows_db_errors(self):
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event',
                               side_effect=RuntimeError('db down')):
            instance._record_pending_reason(_CLUSTER, 'Resources', 'h200')


class TestPendingCallback:
    """The pending callback records the reason and gates repeated polls."""

    def test_records_once_per_distinct_reason(self):
        on_pending = instance._make_pending_callback(_CLUSTER)
        with mock.patch.object(instance, '_record_pending_reason') as record, \
             mock.patch.object(instance.rich_utils, 'force_update_status'):
            # Same reason, moving pending count: one record, several spinner
            # updates.
            on_pending('PENDING', 'Resources', 3)
            on_pending('PENDING', 'Resources', 2)
            on_pending('PENDING', 'Resources', None)
            assert record.call_args_list == [
                mock.call(_CLUSTER, 'Resources', None)
            ]
            # A new reason records again.
            on_pending('PENDING', 'Priority', None)
            assert record.call_args_list[-1] == mock.call(
                _CLUSTER, 'Priority', None)
            assert record.call_count == 2

    def test_spinner_reflects_reason_and_count(self):
        on_pending = instance._make_pending_callback(_CLUSTER)
        with mock.patch.object(instance, '_record_pending_reason'), \
             mock.patch.object(instance.rich_utils,
                               'force_update_status') as spinner:
            on_pending('PENDING', 'Resources', 2)
            on_pending('CONFIGURING', None, None)
        msgs = [call.args[0] for call in spinner.call_args_list]
        assert 'pending: Resources' in msgs[0] and '2 others pending' in msgs[0]
        assert 'Launching' in msgs[1] and 'pending:' not in msgs[1]

    def test_reasonless_polls_never_touch_the_db(self):
        # squeue reports no reason yet: the callback starts out remembering
        # None, so nothing is recorded at all.
        on_pending = instance._make_pending_callback(_CLUSTER)
        with mock.patch.object(instance, '_record_pending_reason') as record, \
             mock.patch.object(instance.rich_utils, 'force_update_status'):
            on_pending('PENDING', None, 0)
            on_pending('CONFIGURING', None, None)
            record.assert_not_called()
            # A reason appearing later is recorded, and going back to no
            # reason records that transition once.
            on_pending('PENDING', 'Resources', None)
            on_pending('PENDING', None, None)
        assert record.call_args_list == [
            mock.call(_CLUSTER, 'Resources', None),
            mock.call(_CLUSTER, None, None),
        ]


class TestRecordAllocation:
    """Which Slurm allocation backs a cluster, persisted as an event.

    The cluster row carries the same facts, but teardown removes it while
    cluster events outlive it -- and reading a job's accounting history is
    exactly what you want *after* the job is over.
    """

    def test_records_the_id_and_the_cluster(self):
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_allocation(_CLUSTER, 'hyperpod-slurm', '17269')
        add_event.assert_called_once_with(
            _CLUSTER,
            new_status=None,
            reason='Slurm allocation 17269 on hyperpod-slurm',
            event_type=instance.global_user_state.ClusterEventType.DEBUG,
            nop_if_duplicate=True,
        )

    def test_the_identity_is_not_a_launch_progress_event(self):
        """It used to be, and it was written in the same second as the first
        pending reason -- so which of the two `details` showed came down to
        the database's text collation, which orders them the other way round
        under a locale collation than under SQLite's binary one.
        """
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_allocation(_CLUSTER, 'hyperpod-slurm', '17269')
            instance._record_pending_reason(_CLUSTER, 'Resources', 'dev')
        types = [c.kwargs['event_type'] for c in add_event.call_args_list]
        progress = instance.global_user_state.ClusterEventType.LAUNCH_PROGRESS
        assert types == [
            instance.global_user_state.ClusterEventType.DEBUG, progress
        ]

    def test_the_nodes_are_granted_as_launch_progress(self):
        """The progress half, written once the wait returns: later than any
        pending reason, so recency alone settles which one a reader sees.
        """
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_nodes_allocated(_CLUSTER, 'hyperpod-slurm',
                                             '17269')
        add_event.assert_called_once_with(
            _CLUSTER,
            new_status=None,
            reason=('Launching (nodes allocated; Slurm job 17269 '
                    'on hyperpod-slurm)'),
            event_type=instance.global_user_state.ClusterEventType.
            LAUNCH_PROGRESS,
            nop_if_duplicate=True,
        )

    def test_the_text_does_not_collide_with_a_pending_reason(self):
        """A reader of the timeline tells the rows apart by their text."""
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event') as add_event:
            instance._record_allocation(_CLUSTER, 'hyperpod-slurm', '17269')
            allocation = add_event.call_args.kwargs['reason']
            instance._record_nodes_allocated(_CLUSTER, 'hyperpod-slurm',
                                             '17269')
            granted = add_event.call_args.kwargs['reason']
            instance._record_pending_reason(_CLUSTER, 'Resources', 'dev')
            pending = add_event.call_args.kwargs['reason']
        assert len({allocation, granted, pending}) == 3
        assert 'pending:' not in allocation and 'pending:' not in granted
        assert 'Slurm job' not in pending

    def test_swallows_db_errors(self):
        """Provisioning must not fail because an event could not be written."""
        with mock.patch.object(instance.global_user_state,
                               'add_cluster_event',
                               side_effect=RuntimeError('db is down')):
            instance._record_allocation(_CLUSTER, 'hyperpod-slurm', '17269')
            instance._record_nodes_allocated(_CLUSTER, 'hyperpod-slurm',
                                             '17269')


class TestWaitForJobNodes:
    """The wait loop's ordering, which decides what shares a second."""

    def test_no_pending_reason_is_recorded_once_the_nodes_are_granted(self):
        """The state read can say CONFIGURING while the nodes land in the same
        iteration. Recording a reason then would put it in the same whole
        second as the caller's node-allocated event, leaving the two to be
        separated by the database's collation alone.
        """
        client = mock.MagicMock()
        client.get_job_state.return_value = 'CONFIGURING'
        client.check_job_has_nodes.return_value = True
        on_pending = mock.MagicMock()
        instance._wait_for_job_nodes(client, '17269', 60, 'dev', on_pending)
        on_pending.assert_not_called()
        client.get_job_reason.assert_not_called()

    def test_a_pending_job_still_reports_its_reason(self):
        """The mirror: the reorder must not silence the wait it is about."""
        client = mock.MagicMock()
        client.get_job_state.return_value = 'PENDING'
        client.check_job_has_nodes.side_effect = [False, True]
        client.get_job_reason.return_value = 'Resources'
        client.get_pending_job_count.return_value = 2
        on_pending = mock.MagicMock()
        with mock.patch.object(instance.time, 'sleep'):
            instance._wait_for_job_nodes(client, '17269', 60, 'dev', on_pending)
        on_pending.assert_called_once_with('PENDING', 'Resources', 2)


@pytest.mark.parametrize('rows,expected', [
    ([], 0),
    ([('FAILED', '7')], 7),
    ([('FAILED', '0,7,0')], 7),
    ([('FAILED', '-15')], 143),
    ([('FAILED_SETUP', None)], 1),
    ([('CANCELLED', None)], 1),
    ([('RUNNING', None)], 1),
    ([('SUCCEEDED', None)], 0),
    ([('FAILED', '7'), ('SUCCEEDED', None)], 0),
    ([('SUCCEEDED', None), ('FAILED', '9')], 9),
])
def test_allocation_exit_code_uses_latest_job(tmp_path, rows, expected):
    state = tmp_path / '.sky'
    state.mkdir()
    with sqlite3.connect(state / 'jobs.db') as conn:
        conn.execute('CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, '
                     'status TEXT, exit_codes TEXT)')
        conn.executemany('INSERT INTO jobs(status, exit_codes) VALUES (?, ?)',
                         rows)
    script = instance._allocation_exit_code_script(str(tmp_path))
    result = subprocess.run(['bash', '-c', script],
                            capture_output=True,
                            text=True,
                            check=True)
    assert int(result.stdout) == expected


def test_allocation_exit_code_before_job_database_exists(tmp_path):
    result = subprocess.run(
        ['bash', '-c',
         instance._allocation_exit_code_script(str(tmp_path))],
        capture_output=True,
        text=True,
        check=True)
    assert result.stdout.strip() == '0'


@pytest.mark.parametrize('cached', [False, True])
def test_cleanup_preserves_exit_code_before_removing_database(
        tmp_path, monkeypatch, cached):
    runtime = tmp_path / 'runtime'
    state = runtime / '.sky'
    state.mkdir(parents=True)
    with sqlite3.connect(state / 'jobs.db') as conn:
        conn.execute('CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, '
                     'status TEXT, exit_codes TEXT)')
        conn.execute("INSERT INTO jobs VALUES (1, 'FAILED', '7')")
    monkeypatch.setattr(instance, '_resolve_skypilot_runtime_dir',
                        lambda *args: str(runtime))

    def run_node_cleanup(runner, command, error_message):
        del runner, error_message
        # Execute the production node cleanup without an actual Slurm launcher.
        subprocess.run(['bash', '-c', command[-1]], check=True)

    monkeypatch.setattr(instance, '_run_on_login_node', run_node_cleanup)
    if cached:
        instance._cache_slurm_allocation_exit_code(mock.Mock(), mock.Mock(),
                                                   _CLUSTER, _PROVIDER_CONFIG,
                                                   '123', ['node-a'])
        (state / 'jobs.db').unlink()
    instance._cleanup_slurm_allocation(mock.Mock(), mock.Mock(), _CLUSTER,
                                       _PROVIDER_CONFIG, '123', ['node-a'])
    assert not runtime.exists()
    assert (tmp_path / 'runtime.exitcode.123').read_text().strip() == '7'


@pytest.mark.parametrize('has_database', [False, True])
def test_allocation_exit_code_without_system_python(tmp_path, has_database):
    state = tmp_path / '.sky'
    state.mkdir()
    if has_database:
        with sqlite3.connect(state / 'jobs.db') as conn:
            conn.execute('CREATE TABLE jobs (job_id INTEGER PRIMARY KEY, '
                         'status TEXT, exit_codes TEXT)')
            conn.execute("INSERT INTO jobs VALUES (1, 'SUCCEEDED', NULL)")
        (state / 'python_path').write_text(sys.executable)
    # Only cat is on PATH; Python must come from the recorded runtime path.
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'cat').symlink_to('/bin/cat')
    result = subprocess.run([
        '/bin/bash', '-c',
        instance._allocation_exit_code_script(str(tmp_path))
    ],
                            env={
                                **os.environ, 'PATH': str(bin_dir)
                            },
                            capture_output=True,
                            text=True,
                            check=True)
    assert result.stdout.strip() == '0'
    assert result.stderr == ''


@pytest.mark.parametrize('image', [None, '/images/test.sqsh'])
def test_render_provision_script_has_no_control_plane_side_effects(
        monkeypatch, image):

    def unexpected(*_args, **_kwargs):
        pytest.fail('Rendering must not construct clients or execute SSH')

    monkeypatch.setattr(instance, '_make_slurm_client', unexpected)
    monkeypatch.setattr(instance, '_make_login_node_runner', unexpected)
    script = instance.render_provision_script(
        cluster_name_on_cloud='test',
        resources={
            'image_id': image,
            'cpus': 1,
            'memory': 0
        },
        num_nodes=2,
        partition='dev',
        partition_info=instance.slurm.SlurmPartition('dev', False, 3600, None),
        proctrack_type='cgroup',
        remote_home_dir='/home/test',
        sky_base_dir='/shared/sky',
        skypilot_runtime_dir='/tmp/sky/test',
        snapshot_dir='/shared/sky/.sky_snapshots/test')
    assert '#SBATCH --nodes=2' in script
    assert 'trap cleanup EXIT' in script
    assert 'touch /shared/sky/.sky_clusters/test/.sky_sbatch_ready' in script
    if image is not None:
        assert '--kill-on-bad-exit=1' in script
        assert '--container-name=test:create' in script
    else:
        assert '--container-image=' not in script


@pytest.mark.parametrize(('existing', 'restoring'), [(False, False),
                                                     (False, True),
                                                     (True, False)])
def test_create_keeps_staging_and_readiness_in_native_lifecycle(
        monkeypatch, existing, restoring):
    provider = dict(_PROVIDER_CONFIG,
                    cluster='test',
                    partition='dev',
                    provision_timeout=60,
                    sky_base_dir='/shared/sky')
    config = common.ProvisionConfig(provider_config=provider,
                                    authentication_config={},
                                    docker_config={},
                                    node_config={
                                        'cpus': 1,
                                        'memory': 0
                                    },
                                    count=1,
                                    tags={},
                                    resume_stopped_nodes=False,
                                    ports_to_open_on_launch=None,
                                    prev_cluster_ever_up=restoring)
    client = mock.MagicMock()
    client.query_jobs.side_effect = [[], ['123'] if existing else []]
    client.get_job_fields.return_value = {'JobState': 'RUNNING'}
    client.get_job_nodes.return_value = (['node'], ['10.0.0.1'])
    client.get_remote_home_dir.return_value = '/home/owner'
    runner = mock.MagicMock()
    runner.get_remote_home_dir.return_value = '/home/different-login'
    runner.run.return_value = (0, '', '')
    events = []
    monkeypatch.setattr(instance, '_make_login_node_runner', lambda _: runner)
    monkeypatch.setattr(instance, '_read_snapshot_manifest',
                        lambda *_a, **_k: {})
    monkeypatch.setattr(instance, '_validate_snapshot_files', lambda *_: None)
    monkeypatch.setattr(instance, '_remove_shared_state_script',
                        lambda *_a, **_k: 'cleanup')
    monkeypatch.setattr(instance, '_run_on_login_node',
                        lambda *_a, **_k: events.append('cleanup') or (0, ''))
    monkeypatch.setattr(instance.slurm_utils, 'get_proctrack_type',
                        lambda _: 'cgroup')
    monkeypatch.setattr(instance, '_resolve_skypilot_runtime_dir',
                        lambda *_: '/tmp/sky/test')
    monkeypatch.setattr(instance, '_record_allocation', lambda *_: None)
    monkeypatch.setattr(instance, '_record_nodes_allocated', lambda *_: None)
    monkeypatch.setattr(instance.rich_utils, 'force_update_status',
                        lambda _: None)
    wait_nodes = mock.Mock(side_effect=lambda *_a, **_k: events.append('nodes'))
    ready = mock.Mock(side_effect=lambda *_: events.append('ready'))
    monkeypatch.setattr(instance, '_wait_for_job_ready', ready)
    check = mock.Mock(side_effect=lambda *_: events.append('check'))
    monkeypatch.setattr(instance, '_release_if_request_kept', check)
    renderer = mock.Mock(
        side_effect=lambda **_: events.append('render') or '#!/bin/bash\n')
    stage = mock.Mock(side_effect=lambda *_: events.append('stage'))
    client.submit_job.side_effect = lambda *_, **_kwargs: (events.append(
        'submit') or '123')

    record = instance.create_virtual_instance(
        'test',
        'test',
        'test',
        config,
        client=client,
        render_script=renderer,
        stage_files=stage,
        wait_for_job_nodes=wait_nodes,
        partition_info=instance.slurm.SlurmPartition('dev', False, 3600, None))

    assert record.head_instance_id == 'job123-node'
    wait_nodes.assert_called_once_with(client, '123', 60, 'dev', mock.ANY)
    if existing:
        assert events == ['nodes']
        renderer.assert_not_called()
        stage.assert_not_called()
        client.submit_job.assert_not_called()
        ready.assert_not_called()
        check.assert_not_called()
        assert record.created_instance_ids == []
        client.get_remote_home_dir.assert_not_called()
    else:
        expected = ['render'] + (['cleanup'] if restoring else [])
        assert events == expected + [
            'stage', 'submit', 'check', 'nodes', 'ready'
        ]
        ready.assert_called_once_with(
            runner, client, '123',
            '/shared/sky/.sky_clusters/test/.sky_sbatch_ready',
            '/shared/sky/.sky_provision/slurm-123.out')
        client.submit_job.assert_called_once_with(
            'dev', 'test', '/shared/sky/.sky_provision/test.sh', hold=True)
        stage.assert_called_once_with(runner, '/shared/sky/.sky_clusters/test')
        assert renderer.call_args.kwargs['snapshot_manifest'] == (
            {} if restoring else None)
        assert renderer.call_args.kwargs['remote_home_dir'] == '/home/owner'
        runner.get_remote_home_dir.assert_not_called()


@pytest.mark.parametrize(('raw', 'expected'), [(None, 0), ('2', 2), ('bad', 0),
                                               ([], 0)])
def test_accelerator_count_is_shared_with_provisioner_policy(raw, expected):
    assert instance.get_accelerator_count({'accelerator_count': raw
                                          }) == expected


@pytest.mark.parametrize('slurm_cpus', [2, 4])
def test_preview_matches_uploaded_script_and_held_submission(
        monkeypatch, slurm_cpus):
    provider = dict(_PROVIDER_CONFIG,
                    cluster='test',
                    partition='dev',
                    provision_timeout=60,
                    sky_base_dir='/shared/sky')
    config = common.ProvisionConfig(provider_config=provider,
                                    authentication_config={},
                                    docker_config={},
                                    node_config={
                                        'cpus': '1.25',
                                        'memory': 8,
                                        'sbatch_options': {
                                            'account': 'research'
                                        }
                                    },
                                    count=2,
                                    tags={},
                                    resume_stopped_nodes=False,
                                    ports_to_open_on_launch=None)
    client = instance.slurm.SlurmClient(ssh_host='localhost',
                                        ssh_port=22,
                                        ssh_user='testuser')
    monkeypatch.setattr(client, 'get_remote_home_dir',
                        lambda: '/home/test user')
    monkeypatch.setattr(client, 'query_jobs', lambda *_: [])
    monkeypatch.setattr(
        client, 'get_job_nodes', lambda *_:
        (['node1', 'node2'], ['10.0.0.1', '10.0.0.2']))
    run_slurm = mock.Mock(side_effect=[
        (0, 'Submitted batch job 123\n', ''),
        (0, f'JobState=PENDING Reason=JobHeldUser Priority=0 NumNodes=2-2 '
         f'CPUs/Task={slurm_cpus} MinCPUsNode=2\n', ''),
        (0, '', ''),
    ])
    monkeypatch.setattr(client, '_run_slurm_cmd', run_slurm)
    runner = mock.Mock()
    runner.run.return_value = (0, '', '')
    runner.command_as_user.side_effect = shlex.join
    uploaded = {}

    def capture_upload(src, dst, *, up, stream_logs):
        assert up and not stream_logs
        uploaded[dst] = Path(src).read_text()

    runner.rsync.side_effect = capture_upload
    make_runner = mock.Mock(return_value=runner)
    monkeypatch.setattr(instance, '_make_login_node_runner', make_runner)
    monkeypatch.setattr(instance, '_resolve_skypilot_runtime_dir',
                        lambda *_: '/tmp/runtime')
    monkeypatch.setattr(instance.slurm_utils, 'get_proctrack_type',
                        lambda _: 'cgroup')
    record_allocation = mock.Mock()
    monkeypatch.setattr(instance, '_record_allocation', record_allocation)
    monkeypatch.setattr(instance, '_record_nodes_allocated', mock.Mock())
    wait_nodes = mock.Mock()
    partition = instance.slurm.SlurmPartition('dev', False, 3600, None)

    inputs, preview_argv = instance.prepare_provision_script_inputs(
        'test', config, client=client, partition_info=partition)
    preview_script = instance.render_provision_script(**inputs)

    assert preview_argv == [
        'sbatch', '--partition=dev', '--chdir=/home/test user', '--hold',
        '/shared/sky/.sky_provision/test.sh'
    ]
    assert '#SBATCH --nodes=2\n' in preview_script
    assert '#SBATCH --cpus-per-task=2\n' in preview_script
    assert '#SBATCH --account=research\n' in preview_script
    make_runner.assert_not_called()
    run_slurm.assert_not_called()

    def launch():
        return instance.create_virtual_instance('test',
                                                'test',
                                                'test',
                                                config,
                                                client=client,
                                                wait_for_job_nodes=wait_nodes,
                                                partition_info=partition)

    check_shape = mock.call(['scontrol', 'show', 'job', '--oneliner', '123'])
    if slurm_cpus == 2:
        record = launch()
        assert record.created_instance_ids == ['job123-node1', 'job123-node2']
        final_cmd = ['scontrol', 'release', '123']
        wait_nodes.assert_called_once()
    else:
        with pytest.raises(exceptions.ProvisionUnsupportedError,
                           match='4 CPUs per task instead of the 2 requested'):
            launch()
        final_cmd = ['scancel', '123']
        record_allocation.assert_not_called()
        wait_nodes.assert_not_called()

    assert run_slurm.call_args_list == [
        mock.call(preview_argv), check_shape,
        mock.call(final_cmd)
    ]
    assert uploaded == {preview_argv[-1]: preview_script}


def test_startup_error_transport_round_trips():
    error = exceptions.SlurmStartupError('startup failed', '42',
                                         'failed rank\n')

    for restored in (pickle.loads(pickle.dumps(error)),
                     exceptions.deserialize_exception(
                         exceptions.serialize_exception(error))):
        assert type(restored) is exceptions.SlurmStartupError
        assert isinstance(restored, RuntimeError)
        assert str(restored) == 'startup failed'
        assert restored.job_id == '42'
        assert restored.log_output == 'failed rank\n'


@pytest.mark.parametrize('diagnostic', ['output', 'empty', 'failed'])
def test_readiness_failure_captures_logs_once_and_preserves_cause(
        monkeypatch, diagnostic):
    runner = mock.Mock()
    runner.command_as_user.side_effect = shlex.join
    output = 'container failed\n' if diagnostic == 'output' else ''
    runner.run.return_value = (0, output, '')
    if diagnostic == 'failed':
        runner.run.side_effect = OSError('diagnostic read failed')
    client = mock.Mock()
    client.get_job_state.return_value = 'FAILED'
    monkeypatch.setattr(instance, '_run_on_login_node', lambda *_a, **_k:
                        (1, ''))
    log = mock.Mock()
    monkeypatch.setattr(instance.logger, 'error', log)

    with pytest.raises(exceptions.SlurmStartupError,
                       match='before initialization completed') as caught:
        instance._wait_for_job_ready(runner, client, '123', '/sky/ready',
                                     '/sky/slurm.out')

    assert caught.value.job_id == '123'
    assert caught.value.log_output == output
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert 'exited (FAILED)' in str(caught.value.__cause__)
    runner.run.assert_called_once_with(['cat', '--', '/sky/slurm.out'],
                                       require_outputs=True,
                                       stream_logs=False)
    if output:
        assert output in log.call_args.args[0]
    else:
        log.assert_not_called()


def test_preview_preparation_resolves_native_paths_without_lifecycle_writes(
        monkeypatch):
    provider = dict(_PROVIDER_CONFIG,
                    cluster='test',
                    partition='dev',
                    sky_base_dir='/shared/sky',
                    snapshot_id='a' * 32)
    config = common.ProvisionConfig(provider_config=provider,
                                    authentication_config={},
                                    docker_config={},
                                    node_config={
                                        'cpus': 1,
                                        'memory': 0
                                    },
                                    count=2,
                                    tags={},
                                    resume_stopped_nodes=False,
                                    ports_to_open_on_launch=None)
    client = mock.Mock()
    client.get_remote_home_dir.return_value = '/home/test'
    runner = mock.Mock()
    runner.get_remote_home_dir.side_effect = AssertionError(
        'use submission owner home')
    monkeypatch.setattr(instance, '_make_slurm_client', lambda _: client)
    monkeypatch.setattr(instance, '_make_login_node_runner', lambda _: runner)
    monkeypatch.setattr(instance, '_resolve_skypilot_runtime_dir',
                        lambda *_: '/tmp/runtime')
    monkeypatch.setattr(instance.slurm_utils, 'get_proctrack_type',
                        lambda _: 'cgroup')
    partition_info = instance.slurm.SlurmPartition('dev', False, 3600, None)

    inputs, argv = instance.prepare_provision_script_inputs(
        'test', config, partition_info=partition_info)

    assert inputs['resources'] is config.node_config
    assert inputs['partition_info'] is partition_info
    assert inputs['num_nodes'] == 2
    assert inputs['sky_base_dir'] == '/shared/sky'
    assert inputs['skypilot_runtime_dir'] == '/tmp/runtime'
    assert inputs['snapshot_dir'] == instance._snapshot_dir(
        '/shared/sky', 'test', 'a' * 32)
    assert 'snapshot_manifest' not in inputs
    assert argv == [
        'sbatch', '--partition=dev', '--chdir=/home/test', '--hold',
        '/shared/sky/.sky_provision/test.sh'
    ]
    runner.run.assert_not_called()
    runner.rsync.assert_not_called()
    client.submit_job.assert_not_called()


@pytest.mark.parametrize('field', [
    'container_prolog', 'container_init_prefix', 'container_init_suffix',
    'apt_install', 'runtime_setup'
])
@pytest.mark.parametrize('fragment', ['', 'true', 'true\n'])
def test_renderer_validates_trusted_fragments(field, fragment):
    inputs = dict(cluster_name_on_cloud='test',
                  resources={
                      'cpus': 1,
                      'memory': 0
                  },
                  num_nodes=1,
                  partition='dev',
                  partition_info=instance.slurm.SlurmPartition(
                      'dev', False, 3600, None),
                  proctrack_type='cgroup',
                  remote_home_dir='/home/test',
                  sky_base_dir='/shared/sky',
                  skypilot_runtime_dir='/tmp/runtime',
                  snapshot_dir='/shared/snapshot')
    inputs[field] = fragment
    if field == 'apt_install' and not fragment:
        with pytest.raises(ValueError, match='apt_install must not be empty'):
            instance.render_provision_script(**inputs)
    elif fragment and not fragment.endswith('\n'):
        with pytest.raises(ValueError,
                           match=f'{field} must end with a newline'):
            instance.render_provision_script(**inputs)
    else:
        assert instance.render_provision_script(
            **inputs).startswith('#!/bin/bash\n')


@pytest.mark.parametrize('status', ['installed', 'config-files', 'absent'])
def test_package_fragment_receives_only_missing_packages(
        tmp_path: Path, status: str) -> None:
    package_probe = (f'if [ "$3" != rsync ]; then echo installed; '
                     f'elif [ {status} = absent ]; then return 1; '
                     f'else echo {status}; fi')
    script = instance.render_provision_script(
        cluster_name_on_cloud='test',
        resources={
            'cpus': 1,
            'memory': 0,
            'image_id': '/image.sqsh'
        },
        num_nodes=1,
        partition='dev',
        partition_info=instance.slurm.SlurmPartition('dev', False, 3600, None),
        proctrack_type='cgroup',
        remote_home_dir=str(tmp_path),
        sky_base_dir=str(tmp_path),
        skypilot_runtime_dir=str(tmp_path / 'runtime'),
        snapshot_dir=str(tmp_path / 'snapshot'),
        container_init_prefix=f'dpkg-query() {{ {package_probe}; }}\n',
        apt_install='printf "INSTALL:%s\\n" "$missing"\n',
        container_init_suffix='exit 0\n')
    tokens = shlex.split(script, comments=True)
    container_flag = next(index for index, token in enumerate(tokens)
                          if token.startswith('--container-image='))
    payload = tokens[tokens.index('-c', container_flag) + 1]
    completed = subprocess.run(['bash', '-c', payload],
                               env={
                                   **os.environ, 'HOME': str(tmp_path)
                               },
                               capture_output=True,
                               text=True,
                               check=True)
    if status != 'installed':
        assert 'INSTALL: rsync\n' in completed.stdout
    else:
        assert 'INSTALL:' not in completed.stdout


def test_srun_on_node_does_not_propagate_login_limits():
    argv = shlex.split(instance._srun_on_node('123', 'node1', 'true'))
    assert argv[:2] == ['srun', '--propagate=NONE']
