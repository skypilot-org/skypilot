"""Tests for CLI -o json output support.

Tests for sky status -o json, sky jobs queue -o json, sky gpus list -o json,
sky api status -o json, sky queue -o json, and sky cost-report -o json.
"""
import datetime
import inspect
import json
import time
from unittest import mock

from click import testing as cli_testing
import pytest

from sky import exceptions
from sky.catalog import common as catalog_common
from sky.client import sdk
from sky.client.cli import command
from sky.client.cli import utils as cli_utils
from sky.jobs import state as job_state
from sky.schemas.api import responses
from sky.server.requests import payloads
from sky.skylet import job_lib
from sky.utils import cluster_utils
from sky.utils import common_utils
from sky.utils import status_lib


class TestStatusJsonOutput:
    """Tests for `sky status -o json` output format."""

    @pytest.fixture(autouse=True)
    def _mock_side_fetches(self, monkeypatch):
        """Stub every server fetch `sky status` makes besides the cluster
        records (which each test stubs itself with its own data).

        The status command also submits workspace / enabled-clouds /
        user-workspace / managed-jobs / services / pools requests for the
        table view. These tests only assert on the JSON output shape, but
        without stubs those submissions hit the shared live API server the
        CI workers auto-start — and a transient connection reset there
        failed the test even though it could never affect the JSON output
        (a frequent CI flake: ConnectionResetError(104)).
        """
        monkeypatch.setattr(
            'sky.client.cli.utils.get_managed_job_queue', lambda **kw:
            (None, cli_utils.QueueResultVersion.V1))
        monkeypatch.setattr('sky.serve.status', lambda **kw: None)
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.workspaces', lambda *a, **kw: None)
        monkeypatch.setattr('sky.client.sdk.enabled_clouds',
                            lambda *a, **kw: None)
        monkeypatch.setattr('sky.client.sdk.get_user_workspace',
                            lambda *a, **kw: {})

    def _make_cluster_record(self, name='mycluster', **kwargs):
        defaults = dict(
            name=name,
            launched_at=1700000000,
            handle=None,
            last_use='sky launch',
            status=status_lib.ClusterStatus.UP,
            autostop=0,
            to_down=False,
            cluster_hash='abc123',
            cluster_ever_up=True,
            user_hash='user1',
            user_name='alice',
            workspace='default',
            is_managed=False,
            nodes=1,
            cloud='AWS',
            region='us-east-1',
            resources_str='1x AWS(m5.xlarge)',
        )
        defaults.update(kwargs)
        return responses.StatusResponse(**defaults)

    def test_json_output_valid(self, monkeypatch):
        """Test that -o json produces valid JSON."""
        records = [self._make_cluster_record()]

        monkeypatch.setattr(
            'sky.client.cli.command'
            '._get_cluster_records_and_set_ssh_config',
            lambda *a, **kw: records)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]['name'] == 'mycluster'
        assert parsed[0]['status'] == 'UP'
        assert parsed[0]['cloud'] == 'AWS'

    def test_json_output_excludes_handle_and_credentials(self, monkeypatch):
        """Test that handle and credentials are excluded from JSON."""
        records = [
            self._make_cluster_record(
                handle='not-serializable',
                credentials={'secret': 'key'},
            )
        ]

        monkeypatch.setattr(
            'sky.client.cli.command'
            '._get_cluster_records_and_set_ssh_config',
            lambda *a, **kw: records)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert 'handle' not in parsed[0]
        assert 'credentials' not in parsed[0]

    def test_json_output_multiple_clusters(self, monkeypatch):
        """Test JSON output with multiple clusters."""
        records = [
            self._make_cluster_record(name='cluster-1',
                                      status=status_lib.ClusterStatus.UP),
            self._make_cluster_record(name='cluster-2',
                                      status=status_lib.ClusterStatus.STOPPED),
        ]

        monkeypatch.setattr(
            'sky.client.cli.command'
            '._get_cluster_records_and_set_ssh_config',
            lambda *a, **kw: records)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 2
        assert parsed[0]['name'] == 'cluster-1'
        assert parsed[1]['status'] == 'STOPPED'

    def test_json_output_no_table_text(self, monkeypatch):
        """Test that -o json suppresses table output."""
        monkeypatch.setattr(
            'sky.client.cli.command'
            '._get_cluster_records_and_set_ssh_config', lambda *a, **kw: [])

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        assert 'Clusters' not in result.output
        assert 'Managed jobs' not in result.output

    def _install_streaming_stubs(self, monkeypatch, records):
        """Let the real `_get_cluster_records_and_set_ssh_config` run.

        The other tests here stub that helper out, which is why none of them
        can see what it streams to the console. These two stub one level
        lower instead: `sdk.stream_and_get` stands in for the wire, and
        writes the line the server logs for an unmatched cluster name
        (`backend_utils`' 'Cluster(s) not found'). Writing it to
        `output_stream` is what makes the double faithful -- a stub that
        ignored the argument would pass whether or not the sink is wired up.
        """

        def fake_stream_and_get(request_id, output_stream=None, **kwargs):
            # `print` with file=None goes to stdout, exactly as
            # sdk.stream_and_get does when it is given no sink.
            print('Cluster(s) not found: nonexistent.',
                  file=output_stream,
                  flush=True)
            return records

        monkeypatch.setattr('sky.client.sdk.status',
                            lambda *a, **kw: 'mock_req')
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            fake_stream_and_get)
        # The real helper rewrites the SSH config for every record, which
        # takes a file lock under ~/.sky; keep the unit test off the
        # developer's home directory.
        monkeypatch.setattr(
            'sky.utils.cluster_utils.SSHConfigHelper.remove_cluster',
            lambda *a, **kw: None)

    def test_json_output_survives_streamed_server_logs(self, monkeypatch):
        """Streamed server-side logs must not make the JSON unparseable.

        Naming a cluster that matches nothing makes the server log a line,
        which arrived on stdout ahead of the JSON -- exactly the case a
        script passing a name it is unsure of hits.
        """
        records = [self._make_cluster_record()]
        self._install_streaming_stubs(monkeypatch, records)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.status, ['nonexistent', '-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert [r['name'] for r in parsed] == ['mycluster']

    def test_console_still_gets_streamed_logs_without_a_sink(
            self, monkeypatch, capsys):
        """The JSON path's sink must not silence every other caller.

        'Cluster(s) not found' is what tells a human they typo'd a cluster
        name, and the nine callers that print for humans pass no sink. This
        asserts on the helper rather than on `sky status` itself: the table
        view's own rendering is not what is under test here, and going
        through it would drag in the side fetches that follow the JSON
        branch.
        """
        self._install_streaming_stubs(monkeypatch, records=[])

        command._get_cluster_records_and_set_ssh_config(['nonexistent'])

        assert 'Cluster(s) not found: nonexistent.' in capsys.readouterr().out


class TestJobsQueueJsonOutput:
    """Tests for `sky jobs queue -o json` output format."""

    def _make_job_record(self, job_id=1, **kwargs):
        defaults = dict(
            job_id=job_id,
            task_id=0,
            job_name='my-job',
            status=job_state.ManagedJobStatus.RUNNING,
            submitted_at=1700000000.0,
            workspace='default',
            resources='1x AWS(p3.2xlarge, V100:1)',
            cloud='AWS',
            region='us-east-1',
        )
        defaults.update(kwargs)
        return responses.ManagedJobRecord(**defaults)

    def test_json_output_valid(self, monkeypatch):
        """Test that -o json produces valid JSON."""
        records = [self._make_job_record()]
        # V2 format: (records, total, status_counts, offset)
        mock_result = (records, 1, {'RUNNING': 1}, 0)

        monkeypatch.setattr(
            'sky.client.cli.utils.get_managed_job_queue', lambda **kw:
            ('req-1', mock.MagicMock(v2=lambda: True)))
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *a, **kw: mock_result)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.jobs_queue, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]['job_id'] == 1
        assert parsed[0]['job_name'] == 'my-job'
        assert parsed[0]['status'] == 'RUNNING'

    def test_json_output_multiple_jobs(self, monkeypatch):
        """Test JSON output with multiple jobs."""
        records = [
            self._make_job_record(job_id=1, job_name='train-1'),
            self._make_job_record(job_id=2,
                                  job_name='train-2',
                                  status=job_state.ManagedJobStatus.SUCCEEDED),
        ]
        mock_result = (records, 2, {'RUNNING': 1, 'SUCCEEDED': 1}, 0)

        monkeypatch.setattr(
            'sky.client.cli.utils.get_managed_job_queue', lambda **kw:
            ('req-1', mock.MagicMock(v2=lambda: True)))
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *a, **kw: mock_result)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.jobs_queue, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 2
        assert parsed[1]['status'] == 'SUCCEEDED'

    @pytest.mark.parametrize(
        'args,expected',
        [
            # Repeated flag.
            (['--status', 'FAILED', '--status', 'FAILED_SETUP'
             ], ['FAILED', 'FAILED_SETUP']),
            # Comma-separated single flag.
            (['--status', 'FAILED,FAILED_SETUP'], ['FAILED', 'FAILED_SETUP']),
            # Mixed repeated + comma-separated, order preserved.
            (['--status', 'RUNNING,FAILED', '--status', 'FAILED_SETUP'
             ], ['RUNNING', 'FAILED', 'FAILED_SETUP']),
            # Case-insensitive, with surrounding whitespace.
            (['--status', 'failed, failed_setup'], ['FAILED', 'FAILED_SETUP']),
            # The -s short flag works the same as --status.
            (['-s', 'FAILED', '-s', 'FAILED_SETUP'], ['FAILED', 'FAILED_SETUP']
            ),
            (['-s', 'FAILED,FAILED_SETUP'], ['FAILED', 'FAILED_SETUP']),
        ])
    def test_status_filter_forwarded(self, monkeypatch, args, expected):
        """-s/--status accepts repeated and comma-separated values as a list."""
        records = [self._make_job_record()]
        mock_result = (records, 1, {'RUNNING': 1}, 0)
        captured = {}

        def fake_get_managed_job_queue(**kw):
            captured.update(kw)
            return ('req-1', mock.MagicMock(v2=lambda: True))

        monkeypatch.setattr('sky.client.cli.utils.get_managed_job_queue',
                            fake_get_managed_job_queue)
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *a, **kw: mock_result)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.jobs_queue, ['-o', 'json'] + args)

        assert result.exit_code == 0, result.output
        assert captured['statuses'] == expected

    def test_status_filter_rejects_invalid(self):
        """An unknown status value is rejected with a non-zero exit code."""
        runner = cli_testing.CliRunner()
        result = runner.invoke(command.jobs_queue,
                               ['-o', 'json', '--status', 'FAILED,BOGUS'])
        assert result.exit_code != 0
        assert 'BOGUS' in result.output

    def _run_capturing(self, monkeypatch, args):
        """Invoke jobs_queue with args, returning (result, captured kwargs)."""
        records = [self._make_job_record()]
        mock_result = (records, 1, {'RUNNING': 1}, 0)
        captured = {}

        def fake_get_managed_job_queue(**kw):
            captured.update(kw)
            return ('req-1', mock.MagicMock(v2=lambda: True))

        monkeypatch.setattr('sky.client.cli.utils.get_managed_job_queue',
                            fake_get_managed_job_queue)
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *a, **kw: mock_result)
        runner = cli_testing.CliRunner()
        result = runner.invoke(command.jobs_queue, ['-o', 'json'] + args)
        return result, captured

    def test_bare_s_is_deprecated_skip_finished_alias(self, monkeypatch):
        """A bare -s (no value) maps to skip_finished and warns (TODO: 0.15.0).

        statuses is not forwarded (the sentinel is stripped).
        """
        result, captured = self._run_capturing(monkeypatch, ['-s'])
        assert result.exit_code == 0, result.output
        assert captured['skip_finished'] is True
        assert captured['statuses'] is None
        assert 'deprecated' in result.output.lower()

    def test_skip_finished_long_flag_does_not_warn(self, monkeypatch):
        """--skip-finished keeps working and is not deprecated."""
        result, captured = self._run_capturing(monkeypatch, ['--skip-finished'])
        assert result.exit_code == 0, result.output
        assert captured['skip_finished'] is True
        assert captured['statuses'] is None
        assert 'deprecated' not in result.output.lower()


class TestJobsQueueInfraFilter:
    """`--infra` on `sky jobs queue`: the spec reaches the server verbatim.

    The CLI does not parse it -- the server does, with the same
    ``InfraInfo.from_str`` a launch uses -- so what matters here is that the
    flag arrives as typed and that its absence sends nothing.
    """

    def _install(self, monkeypatch):
        """Mock the queue call and capture the kwargs it receives."""
        captured = {}

        def fake_queue(**kw):
            captured.update(kw)
            return ('req-1', mock.MagicMock(v2=lambda: True))

        monkeypatch.setattr('sky.client.cli.utils.get_managed_job_queue',
                            fake_queue)
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.stream_and_get', lambda *a, **kw:
                            ([], 0, {}, 0))
        return captured

    def test_spec_reaches_the_server_verbatim(self, monkeypatch):
        captured = self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(command.jobs_queue,
                                                ['--infra', 'slurm/prod-gpu'])
        assert result.exit_code == 0, result.output
        assert captured['infra_match'] == 'slurm/prod-gpu'

    def test_kubernetes_context_keeps_its_slashes(self, monkeypatch):
        # A k8s context is the whole string after `k8s/` and may contain `/`,
        # so the CLI must not split or normalise it.
        captured = self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(command.jobs_queue,
                                                ['--infra', 'k8s/team/ctx'])
        assert result.exit_code == 0, result.output
        assert captured['infra_match'] == 'k8s/team/ctx'

    def test_no_infra_sends_nothing(self, monkeypatch):
        captured = self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(command.jobs_queue, [])
        assert result.exit_code == 0, result.output
        assert captured['infra_match'] is None


class TestJobsQueueTimeRangeFilter:
    """Tests for --since / --after / --before on `sky jobs queue`."""

    def _install(self, monkeypatch):
        """Mock the queue call and capture the kwargs it receives."""
        captured = {}

        def fake_queue(**kw):
            captured.update(kw)
            return ('req-1', mock.MagicMock(v2=lambda: True))

        monkeypatch.setattr('sky.client.cli.utils.get_managed_job_queue',
                            fake_queue)
        monkeypatch.setattr('sky.jobs.pool_status', lambda **kw: None)
        monkeypatch.setattr('sky.client.sdk.stream_and_get', lambda *a, **kw:
                            ([], 0, {}, 0))
        return captured

    def test_since_sets_relative_submitted_after(self, monkeypatch):
        captured = self._install(monkeypatch)
        lo = time.time() - 7 * 86400
        result = cli_testing.CliRunner().invoke(command.jobs_queue,
                                                ['--since', '7d'])
        hi = time.time() - 7 * 86400
        assert result.exit_code == 0, result.output
        assert lo <= captured['submitted_after'] <= hi
        assert captured['submitted_before'] is None

    def test_after_before_set_absolute_bounds(self, monkeypatch):
        captured = self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(
            command.jobs_queue,
            ['--after', '2026-01-01', '--before', '2026-01-31'])
        assert result.exit_code == 0, result.output
        assert captured['submitted_after'] == datetime.datetime(
            2026, 1, 1).astimezone().timestamp()
        assert captured['submitted_before'] == datetime.datetime(
            2026, 1, 31).astimezone().timestamp()

    def test_after_accepts_datetime_with_time(self, monkeypatch):
        captured = self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(
            command.jobs_queue, ['--after', '2026-01-13 15:30:00'])
        assert result.exit_code == 0, result.output
        assert captured['submitted_after'] == datetime.datetime(
            2026, 1, 13, 15, 30, 0).astimezone().timestamp()

    def test_since_and_after_are_mutually_exclusive(self, monkeypatch):
        self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(
            command.jobs_queue, ['--since', '7d', '--after', '2026-01-01'])
        assert result.exit_code != 0
        assert 'mutually exclusive' in result.output

    def test_invalid_after_is_rejected(self, monkeypatch):
        self._install(monkeypatch)
        result = cli_testing.CliRunner().invoke(command.jobs_queue,
                                                ['--after', 'not-a-date'])
        assert result.exit_code != 0
        assert 'Invalid date/time' in result.output


class TestGpusListJsonOutput:
    """Tests for `sky gpus list -o json` output format."""

    def test_json_output_valid(self):
        """Test that -o json produces valid JSON."""
        mock_result = {
            'V100': [
                catalog_common.InstanceTypeInfo(
                    cloud='AWS',
                    instance_type='p3.2xlarge',
                    accelerator_name='V100',
                    accelerator_count=1,
                    cpu_count=8,
                    device_memory=16.0,
                    memory=61.0,
                    price=3.06,
                    spot_price=0.918,
                    region='us-east-1',
                )
            ],
        }

        with mock.patch.object(sdk, 'enabled_clouds',
                               return_value='mock_req'), \
             mock.patch.object(sdk, 'get', return_value=[]), \
             mock.patch.object(sdk, 'list_accelerators',
                               return_value='mock_req2'), \
             mock.patch.object(sdk, 'stream_and_get',
                               return_value=mock_result):
            runner = cli_testing.CliRunner()
            result = runner.invoke(command.gpus_list, ['V100', '-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert 'V100' in parsed
        assert len(parsed['V100']) == 1
        assert parsed['V100'][0]['cloud'] == 'AWS'
        assert parsed['V100'][0]['instance_type'] == 'p3.2xlarge'
        assert parsed['V100'][0]['price'] == 3.06

    def test_json_output_empty(self):
        """Test JSON output when no accelerators found."""
        with mock.patch.object(sdk, 'enabled_clouds',
                               return_value='mock_req'), \
             mock.patch.object(sdk, 'get', return_value=[]), \
             mock.patch.object(sdk, 'list_accelerators',
                               return_value='mock_req2'), \
             mock.patch.object(sdk, 'stream_and_get',
                               return_value={}):
            runner = cli_testing.CliRunner()
            result = runner.invoke(command.gpus_list,
                                   ['NonExistentGPU', '-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed == {}


class TestApiStatusJsonOutput:
    """Tests for `sky api status -o json` output format."""

    def _make_request_payload(self, request_id='req-1', **kwargs):
        defaults = dict(
            request_id=request_id,
            name='status',
            entrypoint='sky status',
            request_body='{}',
            status='RUNNING',
            created_at=1700000000.0,
            user_id='user1',
            return_value='',
            error='',
            pid=12345,
            schedule_type='NORMAL',
            user_name='alice',
        )
        defaults.update(kwargs)
        return payloads.RequestPayload(**defaults)

    def test_json_output_valid(self, monkeypatch):
        """Test that -o json produces valid JSON."""
        records = [self._make_request_payload()]

        monkeypatch.setattr('sky.client.sdk.api_status',
                            lambda *a, **kw: records)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.api_status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]['request_id'] == 'req-1'
        assert parsed[0]['name'] == 'status'
        assert parsed[0]['status'] == 'RUNNING'

    def test_json_output_multiple_requests(self, monkeypatch):
        """Test JSON output with multiple requests."""
        records = [
            self._make_request_payload(request_id='req-1', name='launch'),
            self._make_request_payload(request_id='req-2',
                                       name='down',
                                       status='SUCCEEDED'),
        ]

        monkeypatch.setattr('sky.client.sdk.api_status',
                            lambda *a, **kw: records)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.api_status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 2
        assert parsed[0]['request_id'] == 'req-1'
        assert parsed[1]['status'] == 'SUCCEEDED'

    def test_json_output_empty(self, monkeypatch):
        """Test JSON output with no requests."""
        monkeypatch.setattr('sky.client.sdk.api_status', lambda *a, **kw: [])

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.api_status, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed == []


class TestQueueJsonOutput:
    """Tests for `sky queue -o json` output format."""

    def _make_job_record(self, job_id=1, **kwargs):
        defaults = dict(
            job_id=job_id,
            job_name='train',
            username='alice',
            user_hash='user1',
            submitted_at=1700000000.0,
            resources='1x AWS(p3.2xlarge)',
            status=job_lib.JobStatus.RUNNING,
            log_path='/tmp/log',
        )
        defaults.update(kwargs)
        return responses.ClusterJobRecord(**defaults)

    def test_json_output_valid(self, monkeypatch):
        """Test that -o json produces valid JSON."""
        records = [self._make_job_record()]

        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *a, **kw: records)
        monkeypatch.setattr('sky.client.sdk.queue', lambda *a, **kw: 'mock_req')
        monkeypatch.setattr(
            'sky.client.cli.command._get_cluster_records_and_set_ssh_config',
            lambda *a, **kw: [])

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.queue, ['mycluster', '-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert 'mycluster' in parsed
        assert len(parsed['mycluster']) == 1
        assert parsed['mycluster'][0]['job_id'] == 1
        assert parsed['mycluster'][0]['status'] == 'RUNNING'

    def test_json_output_multiple_clusters(self, monkeypatch):
        """Test JSON output across multiple clusters."""
        records_a = [self._make_job_record(job_id=1, job_name='train-a')]
        records_b = [
            self._make_job_record(job_id=2,
                                  job_name='train-b',
                                  status=job_lib.JobStatus.SUCCEEDED)
        ]
        call_count = {'n': 0}

        def mock_stream_and_get(*a, **kw):
            call_count['n'] += 1
            if call_count['n'] == 1:
                return records_a
            return records_b

        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            mock_stream_and_get)
        monkeypatch.setattr('sky.client.sdk.queue', lambda *a, **kw: 'mock_req')
        monkeypatch.setattr(
            'sky.client.cli.command._get_cluster_records_and_set_ssh_config',
            lambda *a, **kw: [])

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.queue,
                               ['cluster-a', 'cluster-b', '-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert 'cluster-a' in parsed
        assert 'cluster-b' in parsed
        assert parsed['cluster-a'][0]['job_name'] == 'train-a'
        assert parsed['cluster-b'][0]['status'] == 'SUCCEEDED'

    def test_json_output_empty(self, monkeypatch):
        """Test JSON output when no clusters specified and none exist."""
        monkeypatch.setattr(
            'sky.client.cli.command._get_cluster_records_and_set_ssh_config',
            lambda *a, **kw: [])

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.queue, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed == {}

    @pytest.mark.parametrize('discover_clusters', [False, True])
    def test_json_stdout_stays_parseable_when_a_cluster_query_fails(
            self, monkeypatch, discover_clusters):
        records = [self._make_job_record()]

        def get_clusters(*args, output_stream=None, **kwargs):
            print('Discovering clusters', file=output_stream)
            return [{'name': 'healthy'}, {'name': 'stopped'}]

        def stream_and_get(request_id, output_stream=None):
            if request_id == 'stopped':
                raise exceptions.ClusterNotUpError('Cluster is stopped')
            print('Reading the job queue', file=output_stream)
            return records

        monkeypatch.setattr(command, '_get_cluster_records_and_set_ssh_config',
                            get_clusters)
        monkeypatch.setattr(sdk, 'queue', lambda cluster, *_: cluster)
        monkeypatch.setattr(sdk, 'stream_and_get', stream_and_get)

        runner = cli_testing.CliRunner(mix_stderr=False)
        clusters = [] if discover_clusters else ['healthy', 'stopped']
        result = runner.invoke(command.queue, [*clusters, '-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.stdout)
        assert set(parsed) == {'healthy'}
        assert parsed['healthy'][0]['status'] == 'RUNNING'
        assert 'Reading the job queue' in result.stderr
        assert "Failed to get the job queue for cluster 'stopped'" in result.stderr
        assert 'Cluster is stopped' in result.stderr
        if discover_clusters:
            assert 'Discovering clusters' in result.stderr

    def test_json_output_keeps_wsl_ssh_notice_on_stderr(self, monkeypatch,
                                                        tmp_path):
        helper = cluster_utils.SSHConfigHelper
        windows_home = tmp_path / 'windows-home'
        key_path = tmp_path / 'test-key'
        key_path.write_text('test key', encoding='utf-8')
        monkeypatch.setattr(common_utils, 'is_wsl', lambda: True)
        monkeypatch.setattr(cluster_utils, 'get_wsl_windows_home',
                            lambda: str(windows_home))
        monkeypatch.setattr(helper, '_windows_ssh_setup_warned', False)
        # add_cluster captures the user's lock path at import time. Only this
        # test writes the temporary configs, so run the undecorated method.
        monkeypatch.setattr(helper, 'add_cluster',
                            classmethod(inspect.unwrap(helper.add_cluster)))
        monkeypatch.setattr(helper, 'ssh_conf_path',
                            str(tmp_path / 'ssh' / 'config'))
        monkeypatch.setattr(helper, 'ssh_cluster_path',
                            str(tmp_path / 'sky-ssh' / '{}'))

        handle = mock.Mock(cluster_name='mycluster',
                           cluster_name_on_cloud='mycluster',
                           launched_resources=mock.Mock(cloud=None),
                           cached_external_ips=['192.0.2.1'],
                           cached_external_ssh_ports=[22],
                           docker_user=None,
                           ssh_user='alice')
        status = [{
            'name': 'mycluster',
            'handle': handle,
            'credentials': {
                'ssh_user': 'alice',
                'ssh_private_key': str(key_path),
            }
        }]
        monkeypatch.setattr(sdk, 'status', lambda *args, **kwargs: 'status')
        monkeypatch.setattr(sdk, 'queue', lambda *args, **kwargs: 'queue')
        monkeypatch.setattr(
            sdk, 'stream_and_get', lambda request_id, **kwargs: status
            if request_id == 'status' else [])

        result = cli_testing.CliRunner(mix_stderr=False).invoke(
            command.queue, ['-o', 'json'])

        assert result.exit_code == 0, result.exception
        assert json.loads(result.stdout) == {'mycluster': []}
        assert 'WSL detected: SSH config also added to Windows' in result.stderr
        windows_config = windows_home / '.sky' / 'ssh' / 'mycluster'
        assert 'Host mycluster' in windows_config.read_text(encoding='utf-8')


class TestCostReportJsonOutput:
    """Tests for `sky cost-report -o json` output format."""

    def _make_cost_report_record(self, name='mycluster', **kwargs):
        mock_resources = mock.Mock()
        mock_resources.__str__ = lambda self: 'AWS(m5.xlarge)'
        mock_resources.get_cost = mock.Mock(return_value=0.192)
        mock_resources.to_yaml_config = mock.Mock(return_value={
            'infra': 'AWS',
            'instance_type': 'm5.xlarge',
        })
        defaults = dict(
            name=name,
            launched_at=1700000000,
            duration=3600,
            num_nodes=1,
            resources=mock_resources,
            cluster_hash='abc123',
            usage_intervals=[(1700000000, 1700003600)],
            total_cost=0.192,
            status=status_lib.ClusterStatus.UP,
            cloud='AWS',
            region='us-east-1',
            resources_str='1xAWS(m5.xlarge)',
        )
        defaults.update(kwargs)
        return defaults

    def test_json_output_valid(self, monkeypatch):
        """Test that -o json produces valid JSON."""
        records = [self._make_cost_report_record()]

        monkeypatch.setattr('sky.client.sdk.cost_report',
                            lambda *a, **kw: 'mock_req')
        monkeypatch.setattr('sky.client.sdk.get', lambda *a, **kw: records)
        monkeypatch.setattr('sky.utils.controller_utils.Controllers.from_name',
                            lambda *a, **kw: None)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.cost_report, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]['name'] == 'mycluster'
        assert parsed[0]['status'] == 'UP'
        assert parsed[0]['total_cost'] == 0.192
        assert parsed[0]['resources'] == {
            'infra': 'AWS',
            'instance_type': 'm5.xlarge',
        }

    def test_json_output_no_table_text(self, monkeypatch):
        """Test that -o json suppresses table output."""
        monkeypatch.setattr('sky.client.sdk.cost_report',
                            lambda *a, **kw: 'mock_req')
        monkeypatch.setattr('sky.client.sdk.get', lambda *a, **kw: [])
        monkeypatch.setattr('sky.utils.controller_utils.Controllers.from_name',
                            lambda *a, **kw: None)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.cost_report, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        assert 'Total Cost' not in result.output
        assert 'experimental' not in result.output

    def test_json_output_empty(self, monkeypatch):
        """Test JSON output with no clusters."""
        monkeypatch.setattr('sky.client.sdk.cost_report',
                            lambda *a, **kw: 'mock_req')
        monkeypatch.setattr('sky.client.sdk.get', lambda *a, **kw: [])
        monkeypatch.setattr('sky.utils.controller_utils.Controllers.from_name',
                            lambda *a, **kw: None)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.cost_report, ['-o', 'json'])

        assert result.exit_code == 0, result.output
        parsed = json.loads(result.output)
        assert parsed == []
