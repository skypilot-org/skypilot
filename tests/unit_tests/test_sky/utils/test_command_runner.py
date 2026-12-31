"""Unit tests for sky.utils.command_runner."""

from contextlib import suppress
import os
import selectors
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from unittest import mock
import zipfile

import paramiko
import pytest
import sqlalchemy

from sky import exceptions
from sky import skypilot_config
from sky.data import storage_utils
from sky.utils import auth_utils
from sky.utils import command_runner
from sky.utils import common_utils
from sky.utils import interactive_utils
from sky.utils.db import kv_cache


@pytest.mark.parametrize('docker_user,valid', [
    ('ubuntu', True),
    ('my.user_1-x', True),
    ('a$(touch${IFS}injected)', False),
    ('a`id`', False),
    ('a;id', False),
    ('-oProxyCommand=id', False),
])
def test_docker_user_with_shell_syntax_is_rejected(docker_user, valid) -> None:
    """The docker user comes from `whoami` in the user's image and is put into
    local ssh/rsync command lines unquoted."""

    def make_runner():
        return command_runner.SSHCommandRunner(node=('10.0.0.5', 22),
                                               ssh_user='ubuntu',
                                               ssh_private_key=None,
                                               docker_user=docker_user)

    if valid:
        assert make_runner().ssh_user == docker_user
    else:
        with pytest.raises(ValueError, match='Invalid docker user'):
            make_runner()


@pytest.mark.parametrize('user,valid', [
    ('sky', True),
    ('ubuntu', True),
    ('my.user_1-x', True),
    ('a$(id>/tmp/p)', False),
    ('a$(touch${IFS}injected)', False),
    ('a`id`', False),
    ('a;id', False),
    ('user name', False),
    ('a\nb', False),
])
def test_validate_username_is_shell_safe(user, valid) -> None:
    """The shared guard the Kubernetes ssh_user source and docker_user both
    route through: a `whoami` value with shell syntax is rejected."""
    if valid:
        command_runner.validate_username_is_shell_safe(user, 'Kubernetes SSH '
                                                       'user')
    else:
        with pytest.raises(ValueError, match='Invalid Kubernetes SSH user'):
            command_runner.validate_username_is_shell_safe(
                user, 'Kubernetes SSH user')


def test_docker_runner_passes_proxy_command_to_inner_hop() -> None:
    """Ensure docker-mode runners reuse user proxy for the host hop."""
    proxy_cmd = 'ssh -W %h:%p jump@host'
    user_hash = common_utils.get_user_hash()
    private_key_path, _, _ = auth_utils.get_ssh_key_and_lock_path(user_hash)

    runner = command_runner.SSHCommandRunner(
        node=('10.0.0.5', 22),
        ssh_user='ubuntu',
        ssh_private_key=os.path.expanduser(private_key_path),
        ssh_proxy_command=proxy_cmd,
        docker_user='container',
        ssh_control_name='unit-test-control',
    )

    # Proxy command should be consumed by the docker bridge, not the outer hop.
    assert runner._ssh_proxy_command is None  # type: ignore[attr-defined]

    # Inner hop must include the user proxy command before targeting the host VM.
    inner_cmd = runner._docker_ssh_proxy_command(
        ['ssh', '-T'])  # type: ignore[attr-defined]
    assert "ProxyCommand='ssh -W 10.0.0.5:22 jump@host'" in inner_cmd
    assert inner_cmd.endswith('ubuntu@10.0.0.5')

    outer_cmd = runner.ssh_base_command(
        ssh_mode=command_runner.SshMode.NON_INTERACTIVE,
        port_forward=None,
        connect_timeout=None,
    )
    assert outer_cmd[-1] == 'container@localhost'


class MockSSHServer(paramiko.ServerInterface):
    """Mock SSH server requiring keyboard-interactive auth."""

    def __init__(
        self,
        exec_event: threading.Event,
        expected_code: str = '123456',
    ):
        self.expected_code = expected_code
        self.auth_attempts = []
        self.exec_event = exec_event

    def check_channel_request(self, kind, chanid):
        if kind == 'session':
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_auth_none(self, username):
        return paramiko.AUTH_FAILED

    def check_auth_password(self, username, password):
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_FAILED

    def check_auth_interactive(self, username, submethods):
        return paramiko.InteractiveQuery(
            '',
            '',
            ('Verification code: ', False),
        )

    def check_auth_interactive_response(self, responses):
        self.auth_attempts.append(list(responses))
        if responses and responses[0] == self.expected_code:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return 'keyboard-interactive'

    def check_channel_exec_request(self, channel, command):
        # Echo back the command to show auth worked
        cmd_str = command.decode('utf-8', errors='replace')
        channel.send(f'executed: {cmd_str}\n'.encode())
        # Allow the command and signal that exec was received
        self.exec_event.set()
        return True

    def check_channel_pty_request(self, channel, term, width, height,
                                  pixelwidth, pixelheight, modes):
        return True

    def check_channel_shell_request(self, channel):
        return True


def _generate_host_key():
    """Generate a temporary RSA host key."""
    return paramiko.RSAKey.generate(2048)


class TestSSHCommandRunnerInteractiveAuth:
    """Test SSHCommandRunner with mock SSH server requiring interactive auth.

    This test verifies the `_retry_with_interactive_auth` workflow where:
    1. The client (runner) connects to a mock SSH server requiring keyboard-interactive auth.
    2. The runner spawns a PTY and passes the master fd to a handler via a Unix socket.
    3. The handler (simulated here) reads the auth prompt from the PTY and writes the response.
    4. The mock server authenticates the client, accepts the command execution, and returns exit status 0.

    Crucially, this test handles synchronization to prevent deadlocks:
    - The server waits for the 'exec' request event before sending an exit status.
    - The server immediately closes the channel after sending status 0 to ensure the OpenSSH client receives EOF and terminates.
    - The test waits for the client to finish successfully before signaling the server to shut down.
    """

    @pytest.fixture(autouse=True)
    def mock_ssh_server(self):
        """Start a mock SSH server and set attributes on the test class."""
        server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_socket.bind(('127.0.0.1', 0))
        server_socket.listen(1)
        self.port = server_socket.getsockname()[1]

        host_key = _generate_host_key()
        self.server_done = threading.Event()
        self.ssh_session_finished = threading.Event()
        self.exec_event = threading.Event()
        self.ssh_server = MockSSHServer(exec_event=self.exec_event,
                                        expected_code='123456')

        # Ensure the server is ready before yielding
        server_ready = threading.Event()

        def run_server():
            server_ready.set()
            conn, _ = server_socket.accept()
            transport = paramiko.Transport(conn)
            transport.add_server_key(host_key)
            transport.start_server(server=self.ssh_server)

            # Wait for channel (session open)
            channel = transport.accept(timeout=30)
            if channel:
                try:
                    # 1. Wait for the client to send the 'exec' request.
                    # We wait on the event we added to MockSSHServer.
                    if self.exec_event.wait(timeout=10):
                        # 2. Command received. Send exit status 0 to Client.
                        # This unblocks runner.run() so it returns 0.
                        # Echo back the command to show auth worked
                        channel.send_exit_status(0)
                        # 3. CRITICAL FIX: Close the channel (send EOF) immediately.
                        # OpenSSH client waits for EOF before exiting.
                        channel.close()
                    else:
                        print("Timeout waiting for exec request")

                    # 3. Now wait for the test to signal it's done (cleanup phase)
                    self.ssh_session_finished.wait(timeout=15)
                except Exception as e:
                    print(f'Server logic error: {e}')
                finally:

                    # Ensure channel is closed with suppressing exceptions
                    with suppress(Exception):
                        channel.close()

                    transport.close()

            self.server_done.set()

        server_thread = threading.Thread(target=run_server, daemon=True)
        server_thread.start()

        # Wait for the server to be ready before yielding
        server_ready.wait(timeout=5)

        yield

        server_socket.close()
        server_thread.join(timeout=2)

    def test_interactive_auth_via_pty_and_unix_socket(self):
        """Test that SSHCommandRunner's interactive auth flow works.
        This tests the actual _retry_with_interactive_auth code path:
        1. SSH command is run with PTY for interactive auth
        2. PTY master fd is passed to handler via Unix socket
        3. Handler writes auth code to PTY
        4. SSH authenticates successfully
        """
        session_id = 'test-session-123'

        # Create SSHCommandRunner pointing to mock server
        runner = command_runner.SSHCommandRunner(
            node=('127.0.0.1', self.port),
            ssh_user='testuser',
            ssh_private_key=None,
            ssh_control_name=None,
        )

        # Thread to simulate websocket handler:
        # - Connect to Unix socket
        # - Receive PTY master fd
        # - Write auth code to PTY
        # - Send OK signal
        auth_handler_done = threading.Event()
        auth_error = []

        def simulate_websocket_handler():
            sock = None
            pty_master_fd = None
            try:
                fd_socket_path = interactive_utils.get_pty_socket_path(
                    session_id)

                # Wait for socket to be created
                for _ in range(50):
                    if os.path.exists(fd_socket_path):
                        break
                    time.sleep(0.1)
                else:
                    auth_error.append('Unix socket not created')
                    return

                # Connect to Unix socket and receive PTY master fd
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(fd_socket_path)
                pty_master_fd = interactive_utils.recv_fd(sock)

                # Wait for and read prompt from SSH. Not select.select: it
                # raises ValueError for fds >= 1024, which a long-lived xdist
                # worker can reach.
                prompt_data = b''
                deadline = time.time() + 5.0  # 5 second timeout

                with selectors.DefaultSelector() as selector:
                    selector.register(pty_master_fd, selectors.EVENT_READ)
                    while time.time() < deadline:
                        if not selector.select(0.1):
                            continue
                        try:
                            chunk = os.read(pty_master_fd, 1024)
                            if chunk:
                                prompt_data += chunk
                                # Check if we got the full prompt
                                if b'Verification code:' in prompt_data:
                                    break
                        except OSError:
                            break

                assert prompt_data == b'\r(testuser@127.0.0.1) Verification code: ', \
                    f'Expected exact prompt, got: {prompt_data!r}'

                # Write auth code
                os.write(pty_master_fd, b'123456\n')

                # Allow a brief moment for propagation
                time.sleep(0.5)

            except Exception as e:
                auth_error.append(str(e))
            finally:
                # Cleanup - fd may already be closed if SSH exited
                try:
                    if sock is not None:
                        sock.close()
                except OSError:
                    pass
                try:
                    if pty_master_fd is not None:
                        os.close(pty_master_fd)
                except OSError:
                    pass
                auth_handler_done.set()

        handler_thread = threading.Thread(target=simulate_websocket_handler,
                                          daemon=True)
        handler_thread.start()

        # Build SSH command that would trigger interactive auth
        # We call _retry_with_interactive_auth directly
        with tempfile.NamedTemporaryFile(mode='w', suffix='.log',
                                         delete=False) as f:
            log_path = f.name

        try:
            # Build SSH command using the actual runner's method
            ssh_command = runner.ssh_base_command(
                ssh_mode=command_runner.SshMode.INTERACTIVE,
                port_forward=None,
                connect_timeout=30,
            )

            # Add options to skip host key checking and force keyboard-interactive
            ssh_command = (ssh_command[:1] + [
                '-o',
                'StrictHostKeyChecking=no',
                '-o',
                'UserKnownHostsFile=/dev/null',
                '-o',
                'PreferredAuthentications=keyboard-interactive',
                '-o',
                'NumberOfPasswordPrompts=1',
            ] + ssh_command[1:] + ['echo', 'hello'])

            result = runner._retry_with_interactive_auth(  # pylint: disable=protected-access
                session_id=session_id,
                command=ssh_command,
                log_path=log_path,
                require_outputs=False,
                process_stream=False,
                stream_logs=False,
                executable='/bin/bash',
            )

            # Signal to the mock server that the SSH session is complete
            self.ssh_session_finished.set()

            # Wait for everything to complete
            auth_handler_done.wait(timeout=10)
            self.server_done.wait(timeout=5)

            # Verify auth was attempted with correct code
            assert self.ssh_server.auth_attempts == [['123456']], \
                f'Expected auth with 123456, got {self.ssh_server.auth_attempts}'

            # Check no errors in auth handler
            assert not auth_error, f'Auth handler errors: {auth_error}'

            # Result is just the return code when require_outputs=False
            assert result == 0, f'SSH failed with code {result}'

        finally:
            handler_thread.join(timeout=2)
            if os.path.exists(log_path):
                os.unlink(log_path)


def _with_output_marker(cmd: str) -> str:
    return f'echo {command_runner._SLURM_OUTPUT_START_MARKER}\n{cmd}'


def _without_output_marker(cmd: str) -> str:
    marker_line = f'echo {command_runner._SLURM_OUTPUT_START_MARKER}\n'
    assert cmd.startswith(marker_line)
    return cmd[len(marker_line):]


class TestSlurmCommandRunnerUserImpersonation:

    @pytest.fixture(autouse=True)
    def isolated_home_cache(self, tmp_path, monkeypatch):
        engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/cache.db')
        kv_cache.Base.metadata.create_all(engine)
        monkeypatch.setattr(kv_cache._db_manager, '_engine', engine)
        yield
        engine.dispose()

    @staticmethod
    def _login_runner(slurm_user, ssh_user='root'):
        return command_runner.SlurmLoginNodeCommandRunner(
            node=('login.example.com', 22),
            ssh_user=ssh_user,
            ssh_private_key=None,
            slurm_user=slurm_user)

    @staticmethod
    def _slurm_runner(slurm_user, ssh_user='root'):
        return command_runner.SlurmCommandRunner(
            node=('login.example.com', 22),
            ssh_user=ssh_user,
            ssh_private_key=None,
            sky_dir='/home/alice/.sky_clusters/test',
            skypilot_runtime_dir='/tmp/test',
            job_id='123',
            slurm_node='node-1',
            container_args=None,
            slurm_user=slurm_user)

    @pytest.mark.parametrize('use_sudo', [False, True])
    def test_wrap_command_preserves_literal_arguments(self, use_sudo):
        args = ['/usr/bin/printf', '%s', 'a b; $(id)', '$HOME', 'a\nb']
        wrapped = command_runner.wrap_command_as_user(args,
                                                      'alice',
                                                      use_sudo=use_sudo)
        prefix = (['sudo', '--non-interactive', '-H', '-u', 'alice', '--']
                  if use_sudo else ['runuser', '-u', 'alice', '--'])
        assert shlex.split(wrapped) == prefix + args

    @pytest.mark.parametrize('argv', ['', [], 'squeue --me'])
    def test_wrap_rejects_shell_strings(self, argv):
        with pytest.raises(ValueError):
            command_runner.wrap_command_as_user(argv, 'alice')

    @pytest.mark.parametrize('ssh_user', ['root', 'ubuntu'])
    def test_login_node_direct_command(self, ssh_user):
        runner = self._login_runner('alice', ssh_user=ssh_user)
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               autospec=True,
                               return_value=(0, '', '')) as run:
            runner.run(['squeue', '--me'], require_outputs=True)
        argv = shlex.split(run.call_args.args[1])
        assert argv[-2:] == ['squeue', '--me']
        assert argv[argv.index('-u') + 1] == 'alice'
        assert '/bin/bash' not in argv

    def test_shell_orchestration_runs_as_login_user(self):
        runner = self._login_runner('alice', ssh_user='ubuntu')
        cmd = 'sinfo | cat'
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               autospec=True,
                               return_value=(0, '', '')) as run:
            runner.run(cmd, require_outputs=True, stream_logs=False)
        assert run.call_args.args[1] == _with_output_marker(cmd)

    def test_login_node_sudo_failure_propagates(self):
        runner = self._login_runner('alice', ssh_user='ubuntu')
        failure = (1, '', 'sudo: a password is required')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               autospec=True,
                               return_value=failure) as run:
            assert runner.run(['squeue', '--me'],
                              require_outputs=True) == failure
        assert run.call_count == 1

    def test_disabled_impersonation_quotes_argv(self):
        runner = self._login_runner(None, ssh_user='ubuntu')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               autospec=True,
                               return_value=0) as run:
            runner.run(['cat', '/path with spaces'])
        assert shlex.split(
            run.call_args.args[1]) == ['cat', '/path with spaces']

    def test_login_node_rsync_as_user(self):
        runner = self._login_runner('alice', ssh_user='ubuntu')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'rsync',
                               autospec=True) as rsync:
            runner.rsync('/tmp/source',
                         '/home/alice/.sky_provision/file',
                         up=True)
        assert shlex.split(rsync.call_args.kwargs['remote_rsync_command']) == [
            'sudo', '--non-interactive', '-H', '-u', 'alice', '--', 'rsync'
        ]

    def test_srun_as_user(self):
        runner = self._slurm_runner('alice', ssh_user='ubuntu')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               autospec=True,
                               return_value=0) as run:
            runner.run('printf "%s" "a b; $(id)"')
        argv = shlex.split(run.call_args.args[1])
        assert argv[:7] == [
            'sudo', '--non-interactive', '-H', '-u', 'alice', '--', 'srun'
        ]
        # Login-node resource limits must not be copied into the step.
        assert '--propagate=NONE' in argv
        assert argv[-3:-1] == ['bash', '-c']
        assert argv[-1].endswith('printf "%s" "a b; $(id)"')

    def test_srun_rsync_as_user(self):
        runner = self._slurm_runner('alice', ssh_user='ubuntu')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'rsync',
                               autospec=True) as rsync:
            runner.rsync('/tmp/source', '~/file', up=True)
        argv = shlex.split(rsync.call_args.kwargs['remote_rsync_command'])
        assert argv[:7] == [
            'sudo', '--non-interactive', '-H', '-u', 'alice', '--', 'srun'
        ]
        assert '--propagate=NONE' in argv
        assert argv[-1] == 'rsync'
        assert 'bash' not in argv

    def test_home_lookup_runs_as_login_user(self):
        runner = self._login_runner('alice', ssh_user='ubuntu')
        with mock.patch.object(
                command_runner.SSHCommandRunner,
                'run',
                autospec=True,
                return_value=(
                    0, 'banner\nalice:x:1001:1001::/home/alice:/bin/bash\n',
                    '')) as run:
            assert runner.get_remote_home_dir() == '/home/alice'
        assert shlex.split(
            run.call_args.args[1]) == ['getent', 'passwd', 'alice']

    @pytest.mark.parametrize('timeout', [None, 60])
    def test_login_node_rsync_resolves_tilde_via_home_lookup(self, timeout):
        """rsync passes the lookup a timeout; the override must accept it."""
        runner = self._login_runner('alice', ssh_user='ubuntu')
        rsync_commands = []

        def fake_run_with_log(command, *args, **kwargs):
            del args, kwargs  # Unused.
            rsync_commands.append(command)
            return 0, '', ''

        with mock.patch.object(
                command_runner.SSHCommandRunner,
                'run',
                autospec=True,
                return_value=(0, 'alice:x:1001:1001::/home/alice:/bin/bash',
                              '')) as run, \
             mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log):
            runner.rsync('/tmp',
                         '~/.sky_provision/file',
                         up=True,
                         stream_logs=False,
                         timeout=timeout)

        assert shlex.split(
            run.call_args.args[1]) == ['getent', 'passwd', 'alice']
        if timeout is None:
            assert run.call_args.kwargs['timeout'] is None
        else:
            assert 0 < run.call_args.kwargs['timeout'] <= timeout
        assert len(rsync_commands) == 1
        assert '/home/alice/.sky_provision/file' in rsync_commands[0]

    def test_home_cache_shared_between_runners_and_expires(self):
        with mock.patch.object(
                command_runner.SSHCommandRunner,
                'run',
                return_value=(0, 'alice:x:1001:1001::/home/alice:/bin/bash',
                              '')) as run, mock.patch.object(
                                  command_runner.time,
                                  'time',
                                  return_value=1000) as now:
            assert self._login_runner(
                'alice').get_remote_home_dir() == '/home/alice'
            now.return_value = 1029
            assert self._login_runner(
                'alice').get_remote_home_dir() == '/home/alice'
            assert run.call_count == 1
            now.return_value = 1030
            run.return_value = (0, 'alice:x:1001:1001::/new/alice:/bin/bash',
                                '')
            assert self._login_runner(
                'alice').get_remote_home_dir() == '/new/alice'
            assert run.call_count == 2

    @pytest.mark.parametrize('changes', [
        {
            'slurm_user': 'bob'
        },
        {
            'node': ('other.example.com', 22)
        },
        {
            'node': ('login.example.com', 2222)
        },
        {
            'ssh_user': 'ubuntu'
        },
        {
            'ssh_proxy_command': 'ssh gateway -W %h:%p'
        },
        {
            'ssh_proxy_jump': 'gateway'
        },
    ])
    def test_home_cache_isolates_connection_and_user(self, changes):
        kwargs = dict(node=('login.example.com', 22),
                      ssh_user='root',
                      ssh_private_key=None,
                      slurm_user='alice')
        with mock.patch.object(
                command_runner.SSHCommandRunner,
                'run',
                return_value=(0, 'alice:x:1001:1001::/home/alice:/bin/bash',
                              '')) as run:
            assert self._login_runner(
                'alice').get_remote_home_dir() == '/home/alice'
            kwargs.update(changes)
            user = kwargs['slurm_user']
            run.return_value = (0, f'{user}:x:1001:1001::/other/home:/bin/bash',
                                '')
            runner = command_runner.SlurmLoginNodeCommandRunner(**kwargs)
            assert runner.get_remote_home_dir() == '/other/home'
            assert run.call_count == 2

    @pytest.mark.parametrize('result', [
        (2, '', ''),
        (0, 'alice:x:1001:1001::relative:/bin/bash', ''),
        (0, 'bob:x:1001:1001::/home/bob:/bin/bash', ''),
    ])
    def test_home_cache_does_not_store_failed_lookups(self, result):
        runner = self._login_runner('alice')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               return_value=result) as run:
            for _ in range(2):
                with pytest.raises(ValueError, match='Cannot resolve home'):
                    runner.get_remote_home_dir()
            assert run.call_count == 2

    @pytest.mark.parametrize('container_args,home', [
        (None, '/home/alice/.sky_clusters/test'),
        ('--container-name=test:exec', '/root'),
    ])
    def test_compute_home_lookup_runs_in_allocation(self, container_args, home):
        runner = self._slurm_runner('alice', ssh_user='ubuntu')
        runner.container_args = container_args
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               autospec=True,
                               return_value=(0, f'SKYPILOT_HOME_DIR: {home}\n',
                                             '')) as run:
            assert runner.get_remote_home_dir() == home
        argv = shlex.split(_without_output_marker(run.call_args.args[1]))
        assert argv[:7] == [
            'sudo', '--non-interactive', '-H', '-u', 'alice', '--', 'srun'
        ]
        assert '--jobid=123' in argv
        if container_args:
            assert container_args in argv
        assert 'SKYPILOT_HOME_DIR:' in argv[-1]

    def test_home_lookup_failure_is_not_login_home(self):
        runner = self._login_runner('alice', ssh_user='ubuntu')
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               return_value=(2, '', '')):
            with pytest.raises(ValueError, match='Cannot resolve home'):
                runner.get_remote_home_dir()


class TestSlurmLoginShellOutput:
    """Tests for dropping what the login shell prints before a command."""

    _BANNER = 'Welcome to hpc-login \u2603\nLmod: loading site modules\n'

    @staticmethod
    def _login_runner():
        return command_runner.SlurmLoginNodeCommandRunner(
            node=('login.example.com', 22),
            ssh_user='root',
            ssh_private_key=None,
            slurm_user=None)

    @staticmethod
    def _slurm_runner():
        return command_runner.SlurmCommandRunner(
            node=('login.example.com', 22),
            ssh_user='root',
            ssh_private_key=None,
            sky_dir='/home/alice/.sky_clusters/test',
            skypilot_runtime_dir='/tmp/test',
            job_id='123',
            slurm_node='node-1',
            container_args=None)

    @pytest.mark.parametrize('runner_fn', ['_login_runner', '_slurm_runner'])
    def test_drops_login_shell_banner(self, runner_fn):
        runner = getattr(self, runner_fn)()
        marker = command_runner._SLURM_OUTPUT_START_MARKER
        with mock.patch.object(
                command_runner.SSHCommandRunner,
                'run',
                return_value=(0, f'{self._BANNER}{marker}\n[1, 2]\n',
                              'stderr banner\n')) as run:
            assert runner.run('cat exit_codes',
                              require_outputs=True,
                              stream_logs=False,
                              separate_stderr=True) == (0, '[1, 2]\n',
                                                        'stderr banner\n')
        assert run.call_args.args[0].startswith(f'echo {marker}\n')

    def test_returns_stdout_unchanged_without_marker(self):
        runner = self._login_runner()
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               return_value=(255, '', 'connection refused\n')):
            assert runner.run('sinfo', require_outputs=True,
                              stream_logs=False) == (255, '',
                                                     'connection refused\n')

    @pytest.mark.parametrize('kwargs', [
        {
            'stream_logs': False
        },
        {
            'require_outputs': True,
            'stream_logs': False,
            'run_in_background': True
        },
        {
            'require_outputs': True
        },
        {
            'require_outputs': True,
            'stream_logs': False,
            'log_path': '/tmp/setup.log'
        },
    ])
    def test_no_marker_when_output_is_not_only_returned(self, kwargs):
        # Streamed and logged output is written before the marker could be
        # dropped, so the marker would show up there.
        runner = self._login_runner()
        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               return_value=0) as run:
            runner.run('sinfo', **kwargs)
        assert run.call_args.args[0] == 'sinfo'

    def test_marker_keeps_command_output_and_returncode(self):
        runner = self._login_runner()

        def run_in_bash(cmd, **kwargs):
            del kwargs  # Unused.
            proc = subprocess.run(['bash', '-c', f'echo banner; {cmd}'],
                                  capture_output=True,
                                  text=True,
                                  check=False)
            return proc.returncode, proc.stdout, proc.stderr

        with mock.patch.object(command_runner.SSHCommandRunner,
                               'run',
                               side_effect=run_in_bash):
            assert runner.run(
                "printf 'line1\\nline2\\n'; printf 'err' >&2; exit 3",
                require_outputs=True,
                stream_logs=False,
                separate_stderr=True) == (3, 'line1\nline2\n', 'err')


def test_kubernetes_runner_adds_container_flag_to_kubectl_exec() -> None:
    captured = {}

    def fake_run_with_log(command: str, *args, **kwargs):
        captured['command'] = command
        require_outputs = kwargs.get('require_outputs', False)
        if require_outputs:
            return 0, '', ''
        return 0

    with mock.patch.object(command_runner.log_lib,
                           'run_with_log',
                           side_effect=fake_run_with_log):
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'),
                                                        container='ray-node')
        runner.run('echo hello', require_outputs=True, stream_logs=False)

    assert 'kubectl exec' in captured['command']
    assert 'pod/pod' in captured['command']
    assert '-c ray-node' in captured['command']


def test_kubernetes_runner_rsync_sets_exec_container_envvar() -> None:
    captured = {}

    def fake_run_with_log(command: str, *args, **kwargs):
        captured['command'] = command
        return 0, '', ''

    with mock.patch.object(command_runner.log_lib,
                           'run_with_log',
                           side_effect=fake_run_with_log):
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'),
                                                        container='sidecar0')
        runner.rsync('/tmp/src', '/tmp/dst', up=True, stream_logs=False)

    assert 'SKYPILOT_K8S_EXEC_CONTAINER=sidecar0' in captured['command']
    assert 'rsync' in captured['command']


def test_kubernetes_runner_rsync_does_not_set_exec_container_envvar_by_default(
) -> None:
    captured = {}

    def fake_run_with_log(command: str, *args, **kwargs):
        captured['command'] = command
        return 0, '', ''

    with mock.patch.object(command_runner.log_lib,
                           'run_with_log',
                           side_effect=fake_run_with_log):
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'))
        runner.rsync('/tmp/src', '/tmp/dst', up=True, stream_logs=False)

    assert 'SKYPILOT_K8S_EXEC_CONTAINER=' not in captured['command']


# Context names come from the kubeconfig and may contain shell syntax.
_CONTEXTS_WITH_SHELL_SYNTAX = [
    'ctx;touch {marker};#',
    'ctx$(touch {marker})',
    'ctx`touch {marker}`',
    "ctx'; touch {marker}; '",
    'ctx"; touch {marker}; "',
    'arn:aws:eks:us-east-1:123456789012:cluster/my cluster',
]


def _install_arg_printer(bin_dir, name: str, output_file=None) -> None:
    """Puts an executable on PATH that prints each argument on its own line."""
    redirect = f' > {shlex.quote(str(output_file))}' if output_file else ''
    script = bin_dir / name
    script.write_text(
        '#!/bin/sh\n'
        f'for arg in "$@"; do printf "%s\\n" "$arg"; done{redirect}\n')
    script.chmod(0o755)


@pytest.mark.parametrize('context', _CONTEXTS_WITH_SHELL_SYNTAX)
def test_kubernetes_runner_run_passes_context_verbatim(tmp_path, monkeypatch,
                                                       context) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    _install_arg_printer(bin_dir, 'kubectl')
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    marker = tmp_path / 'marker'
    context = context.replace('{marker}', str(marker))

    runner = command_runner.KubernetesCommandRunner((('ns', context), 'pod'))
    try:
        returncode, stdout, stderr = runner.run('echo hello',
                                                require_outputs=True,
                                                stream_logs=False,
                                                separate_stderr=True)
    finally:
        assert not marker.exists()
    assert returncode == 0, stderr
    args = stdout.splitlines()
    assert args[args.index('--context') + 1] == context
    assert args[args.index('-n') + 1] == 'ns'


@pytest.mark.parametrize('context', _CONTEXTS_WITH_SHELL_SYNTAX)
def test_kubernetes_runner_rsync_passes_destination_verbatim(
        tmp_path, monkeypatch, context) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    args_file = tmp_path / 'rsync-args'
    _install_arg_printer(bin_dir, 'rsync', args_file)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    # A relative marker: the destination encodes '/' as %2F, which would
    # change an absolute marker path in an injected command.
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / 'marker'
    context = context.replace('{marker}', 'marker')
    source = tmp_path / 'src'
    source.mkdir()

    runner = command_runner.KubernetesCommandRunner((('ns', context), 'pod'))
    try:
        runner.rsync(str(source), '/dst', up=True, stream_logs=False)
    finally:
        assert not marker.exists()
    encoded = (f'ns+{context}'.replace('@', '%40').replace(':', '%3A').replace(
        '/', '%2F').replace('+', '%2B'))
    assert args_file.read_text().splitlines()[-1] == f'pod@{encoded}:/dst'


@pytest.mark.parametrize('context', _CONTEXTS_WITH_SHELL_SYNTAX)
@pytest.mark.parametrize('openrsync_form', [False, True])
def test_rsync_helper_passes_context_verbatim(tmp_path, monkeypatch, context,
                                              openrsync_form) -> None:
    """rsync_helper.sh decodes the destination rsync gives it and runs kubectl
    with eval, so the values must be quoted for eval."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    _install_arg_printer(bin_dir, 'kubectl')
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    marker = tmp_path / 'marker'
    context = context.replace('{marker}', str(marker))
    encoded = (f'ns+{context}'.replace('@', '%40').replace(':', '%3A').replace(
        '/', '%2F').replace('+', '%2B'))
    helper = os.path.join(os.path.dirname(command_runner.__file__),
                          'kubernetes', 'rsync_helper.sh')
    destination = ([f'pod@{encoded}']
                   if openrsync_form else ['-l', 'pod', encoded])

    try:
        proc = subprocess.run(
            ['bash', helper, *destination, 'rsync', '--server', '.'],
            capture_output=True,
            text=True,
            check=False)
    finally:
        assert not marker.exists()
    assert proc.returncode == 0, proc.stderr
    args = proc.stdout.splitlines()
    assert args[:7] == [
        'exec', 'pod/pod', '-n', 'ns', '-c', 'ray-node', f'--context={context}'
    ]
    assert args[-3:] == ['rsync', '--server', '.']


def test_get_pod_primary_container_prefers_ray_node() -> None:
    from sky.provision.kubernetes import utils as kubernetes_utils

    sidecar = mock.MagicMock()
    sidecar.name = 'sidecar'
    primary = mock.MagicMock()
    primary.name = 'ray-node'

    pod = mock.MagicMock()
    pod.metadata.name = 'p'
    pod.spec.containers = [sidecar, primary]

    assert kubernetes_utils.get_pod_primary_container(pod) is primary


def test_get_pod_primary_container_falls_back_to_first_container() -> None:
    from sky.provision.kubernetes import utils as kubernetes_utils

    c0 = mock.MagicMock()
    c0.name = 'not-ray-node'
    c1 = mock.MagicMock()
    c1.name = 'also-not-ray-node'

    pod = mock.MagicMock()
    pod.metadata.name = 'p'
    pod.spec.containers = [c0, c1]

    assert kubernetes_utils.get_pod_primary_container(pod) is c0


def test_get_pod_primary_container_raises_on_empty_container_list() -> None:
    from sky.provision.kubernetes import utils as kubernetes_utils

    pod = mock.MagicMock()
    pod.metadata.name = 'p'
    pod.spec.containers = []

    with pytest.raises(ValueError):
        kubernetes_utils.get_pod_primary_container(pod)


class TestSSHCommandRunnerAuthFailureDetection:
    """Test SSHCommandRunner authentication failure detection logic."""

    @pytest.fixture
    def runner_with_interactive_auth(self):
        """Create an SSHCommandRunner with interactive auth enabled."""
        user_hash = common_utils.get_user_hash()
        private_key_path, _, _ = auth_utils.get_ssh_key_and_lock_path(user_hash)
        return command_runner.SSHCommandRunner(
            node=('127.0.0.1', 22),
            ssh_user='testuser',
            ssh_private_key=os.path.expanduser(private_key_path),
            ssh_control_name='test-control',
            enable_interactive_auth=True,
        )

    @pytest.mark.parametrize(
        'returncode,ssh_log_content,expect_retry',
        [
            # Auth failures that should trigger retry (rc=255 + auth pattern):
            (255, 'Permission denied (keyboard-interactive).', True),
            (255, 'Authentication failed.', True),
            # Cases that should NOT trigger retry:
            # - rc=255 but no auth pattern in log
            (255, 'Connection timed out', False),
            # - Successful command (rc=0)
            (0, '', False),
            # - Non-255 error code
            (1, 'Permission denied', False),
        ])
    def test_interactive_auth_retry_detection(self,
                                              runner_with_interactive_auth,
                                              returncode, ssh_log_content,
                                              expect_retry):
        """Test that auth failure detection correctly triggers or skips retry."""
        fd, tmp_path = tempfile.mkstemp()

        def write_log_and_return(*_args, **_kwargs):
            with open(tmp_path, 'w', encoding='utf-8') as f:
                f.write(ssh_log_content)
            return (returncode, '', '')

        try:
            with mock.patch('tempfile.mkstemp', return_value=(fd, tmp_path)), \
                 mock.patch.object(command_runner.log_lib, 'run_with_log',
                                   side_effect=write_log_and_return), \
                 mock.patch.object(runner_with_interactive_auth,
                                   '_retry_with_interactive_auth',
                                   return_value=(0, 'success', '')) as mock_retry:
                runner_with_interactive_auth.run('echo hello',
                                                 require_outputs=True,
                                                 separate_stderr=True)
                if expect_retry:
                    mock_retry.assert_called_once()
                else:
                    mock_retry.assert_not_called()
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def test_interactive_auth_retry_on_log_read_failure(
            self, runner_with_interactive_auth):
        """Test retry fallback when SSH log file cannot be read."""
        fd, tmp_path = tempfile.mkstemp()
        real_open = open

        def mock_open_raise_on_log(path, *args, **kwargs):
            if path == tmp_path and args and 'r' in args[0]:
                raise IOError('mock read error')
            return real_open(path, *args, **kwargs)

        try:
            with mock.patch('tempfile.mkstemp', return_value=(fd, tmp_path)), \
                 mock.patch.object(command_runner.log_lib, 'run_with_log',
                                   return_value=(255, '', '')), \
                 mock.patch('builtins.open', side_effect=mock_open_raise_on_log), \
                 mock.patch.object(runner_with_interactive_auth,
                                   '_retry_with_interactive_auth',
                                   return_value=(0, 'success', '')) as mock_retry:
                runner_with_interactive_auth.run('echo hello',
                                                 require_outputs=True,
                                                 separate_stderr=True)
                mock_retry.assert_called_once()
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def test_interactive_auth_disabled_does_not_retry(self):
        """When enable_interactive_auth=False, no retry even on auth failure."""
        user_hash = common_utils.get_user_hash()
        private_key_path, _, _ = auth_utils.get_ssh_key_and_lock_path(user_hash)
        runner = command_runner.SSHCommandRunner(
            node=('127.0.0.1', 22),
            ssh_user='testuser',
            ssh_private_key=os.path.expanduser(private_key_path),
            ssh_control_name='test-control',
            enable_interactive_auth=False,
        )

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               return_value=(255, '', 'Permission denied.')):
            with mock.patch.object(runner,
                                   '_retry_with_interactive_auth',
                                   return_value=(0, '', '')) as mock_retry:
                runner.run('echo hello',
                           require_outputs=True,
                           separate_stderr=True)
                mock_retry.assert_not_called()


_MUX_FAILURE = ('mm_send_fd: sendmsg(0): Message too long\n'
                'mux_client_request_session: send fds failed\n')


class TestSSHCommandRunnerMuxSendFdsRetry:
    """Retry without the ControlMaster when ssh cannot hand it the session.

    See #11462: on macOS the mux client's fd send fails for commands a little
    under a multiple of 8 KiB, and ssh exits 255 without running them.
    """

    @staticmethod
    def _runner(tmp_path, **kwargs):
        key = tmp_path / 'key'
        key.write_text('', encoding='utf-8')
        return command_runner.SSHCommandRunner(node=('10.0.0.5', 22),
                                               ssh_user='ubuntu',
                                               ssh_private_key=str(key),
                                               ssh_control_name='test-control',
                                               **kwargs)

    @staticmethod
    def _uses_control_master(command):
        return 'ControlMaster=auto' in command

    def test_retries_without_control_master(self, tmp_path):
        runner = self._runner(tmp_path)
        calls = []

        def fake_run_with_log(command, *_args, **_kwargs):
            calls.append(command)
            if len(calls) == 1:
                return 255, '', _MUX_FAILURE
            return 0, 'queue', ''

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log):
            result = runner.run('echo queue',
                                require_outputs=True,
                                separate_stderr=True)

        assert result == (0, 'queue', '')
        assert len(calls) == 2
        assert self._uses_control_master(calls[0])
        assert not self._uses_control_master(calls[1])
        # The retry sends the same remote command.
        assert calls[0].split(' ubuntu@10.0.0.5 ')[1] == calls[1].split(
            ' ubuntu@10.0.0.5 ')[1]

    def test_retries_once(self, tmp_path):
        runner = self._runner(tmp_path)
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               return_value=(255, '', _MUX_FAILURE)) as run:
            result = runner.run('echo queue', require_outputs=True)

        assert result == (255, '', _MUX_FAILURE)
        assert run.call_count == 2

    @pytest.mark.parametrize(
        'result',
        [
            # The remote command itself exited 255: it ran, so it must not
            # run again.
            (255, '', 'some remote error\n'),
            (255, '', 'Connection closed by 10.0.0.5 port 22\n'),
            # The message without ssh's exit code.
            (1, '', _MUX_FAILURE),
            (0, '', ''),
        ])
    def test_does_not_retry_other_results(self, tmp_path, result):
        runner = self._runner(tmp_path)
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               return_value=result) as run:
            assert runner.run('echo queue', require_outputs=True) == result
        assert run.call_count == 1

    def test_does_not_retry_without_control_master(self, tmp_path):
        runner = self._runner(tmp_path, disable_control_master=True)
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               return_value=(255, '', _MUX_FAILURE)) as run:
            runner.run('echo queue', require_outputs=True)
        assert run.call_count == 1

    def test_reads_failure_from_log_file(self, tmp_path):
        runner = self._runner(tmp_path)
        log_path = tmp_path / 'run.log'
        calls = []

        def fake_run_with_log(command, path, *_args, **_kwargs):
            calls.append(command)
            if len(calls) == 1:
                with open(path, 'a', encoding='utf-8') as f:
                    f.write(_MUX_FAILURE)
                return 255
            return 0

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log):
            assert runner.run('echo queue', log_path=str(log_path)) == 0
        assert len(calls) == 2
        assert not self._uses_control_master(calls[1])

    def test_ignores_failure_logged_by_earlier_runs(self, tmp_path):
        runner = self._runner(tmp_path)
        log_path = tmp_path / 'run.log'
        log_path.write_text(_MUX_FAILURE, encoding='utf-8')

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               return_value=255) as run:
            assert runner.run('exit 255', log_path=str(log_path)) == 255
        assert run.call_count == 1


class TestProxyJumpToProxyCommand:
    """Test ProxyJump to ProxyCommand conversion."""

    @pytest.fixture
    def private_key_path(self) -> str:
        """Get the SSH private key path."""
        user_hash = common_utils.get_user_hash()
        key_path, _, _ = auth_utils.get_ssh_key_and_lock_path(user_hash)
        return os.path.expanduser(key_path)

    @pytest.mark.parametrize(
        'ssh_proxy_jump,expected_assertions',
        [
            # host
            (
                'bastion',
                {
                    'must_contain':
                        ['ProxyCommand=', '-W', '[%h]:%p', 'bastion'],
                    'must_not_contain': ['ProxyJump=', '-l '],
                },
            ),
            # user@host
            (
                'ubuntu@bastion',
                {
                    'must_contain': [
                        'ProxyCommand=', '-l ubuntu', '-W', '[%h]:%p', 'bastion'
                    ],
                    'must_not_contain': ['ProxyJump='],
                },
            ),
            # user@host:port
            (
                'admin@bastion:2222',
                {
                    'must_contain':
                        ['ProxyCommand=', '-l admin', '-p 2222', 'bastion'],
                    'must_not_contain': ['ProxyJump='],
                },
            ),
            # ipv4:port
            (
                '1.2.3.4:2222',
                {
                    'must_contain': [
                        'ProxyCommand=',
                        '-p 2222',
                        '1.2.3.4',
                    ],
                    'must_not_contain': ['ProxyJump='],
                },
            ),
            # user@[ipv6]:port
            (
                'admin@[2001:db8::1]:2222',
                {
                    'must_contain': [
                        'ProxyCommand=',
                        '-l admin',
                        '-p 2222',
                        # Brackets should not be included in the host argument.
                        '2001:db8::1',
                    ],
                    'must_not_contain': ['ProxyJump=', '[2001:db8::1]'],
                },
            ),
            # user@ipv6 (no port)
            (
                'root@2001:aaaa:bbbb:ffff::1',
                {
                    'must_contain': [
                        'ProxyCommand=',
                        '-l root',
                        '2001:aaaa:bbbb:ffff::1',
                    ],
                    'must_not_contain': ['ProxyJump=', '-p '],
                },
            ),
            # user@ipv6 (numeric last hextet; still no port)
            (
                'root@2001:db8::22',
                {
                    'must_contain': [
                        'ProxyCommand=',
                        '-l root',
                        '2001:db8::22',
                    ],
                    'must_not_contain': ['ProxyJump=', '-p '],
                },
            ),
            # Multi-hop
            (
                'user1@hop1,user2@hop2',
                {
                    'must_contain':
                        ['ProxyCommand=', '-J user1@hop1', '-l user2', 'hop2'],
                    'must_not_contain': ['ProxyJump='],
                },
            ),
        ],
    )
    def test_proxyjump_to_proxycommand_conversion(self, private_key_path,
                                                  ssh_proxy_jump,
                                                  expected_assertions) -> None:
        """ProxyJump should be converted to equivalent ProxyCommand."""
        runner = command_runner.SSHCommandRunner(
            node=('10.0.0.5', 22),
            ssh_user='ubuntu',
            ssh_private_key=private_key_path,
            ssh_proxy_jump=ssh_proxy_jump,
        )

        ssh_cmd = runner.ssh_base_command(
            ssh_mode=command_runner.SshMode.NON_INTERACTIVE,
            port_forward=None,
            connect_timeout=None,
        )
        ssh_cmd_str = ' '.join(ssh_cmd)

        for expected in expected_assertions['must_contain']:
            assert expected in ssh_cmd_str, (
                f"Expected '{expected}' in command: {ssh_cmd_str}")
        for unexpected in expected_assertions['must_not_contain']:
            assert unexpected not in ssh_cmd_str, (
                f"Unexpected '{unexpected}' in command: {ssh_cmd_str}")

    @pytest.mark.parametrize(
        'ssh_proxy_jump',
        [
            # Invalid bracketed IPv6 port.
            ('admin@[::1]:ssh'),
            # Invalid port.
            ('admin@bastion:notaport'),
            ('bastion:notaport'),
            # Empty host.
            (':22'),
            # Empty user.
            ('@bastion'),
            # Missing host.
            ('admin@'),
            # Malformed bracketed IPv6 (no closing bracket).
            ('admin@[::1'),
            # Malformed bracketed IPv6 (unexpected suffix after bracket).
            ('admin@[::1]foo'),
            # Empty bracketed host.
            ('admin@[]:22'),
        ],
    )
    def test_proxyjump_to_proxycommand_invalid_jump_spec_raises(
            self, private_key_path, ssh_proxy_jump) -> None:
        runner = command_runner.SSHCommandRunner(
            node=('10.0.0.5', 22),
            ssh_user='ubuntu',
            ssh_private_key=private_key_path,
            ssh_proxy_jump=ssh_proxy_jump,
        )

        with pytest.raises(ValueError, match='Invalid'):
            runner.ssh_base_command(
                ssh_mode=command_runner.SshMode.NON_INTERACTIVE,
                port_forward=None,
                connect_timeout=None,
            )


def test_kubernetes_runner_diagnose_dead_pod_surfaces_oom() -> None:
    """A 'pod gone' exec error triggers a pod-termination diagnosis."""
    oom_msg = 'Pod pod terminated: OOMKilled (exit code 137).\nHint: ...'
    with mock.patch('sky.provision.kubernetes.utils.diagnose_terminated_pod',
                    return_value=oom_msg) as mock_diagnose:
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'))
        result = runner._diagnose_dead_pod(
            'error: cannot exec into a container in a completed pod; '
            'current phase is Failed')
    assert result == oom_msg
    mock_diagnose.assert_called_once_with('ctx', 'ns', 'pod')


def test_kubernetes_runner_diagnose_dead_pod_ignores_unrelated_stderr() -> None:
    """Ordinary command failures (e.g. exit 127) don't query the pod."""
    with mock.patch('sky.provision.kubernetes.utils.diagnose_terminated_pod'
                   ) as mock_diagnose:
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'))
        result = runner._diagnose_dead_pod(
            '/bin/bash: line 1: conda: command not found')
    assert result is None
    mock_diagnose.assert_not_called()


def test_kubernetes_runner_diagnose_dead_pod_skips_deployment() -> None:
    """Deployment targets have no single pod_name to diagnose."""
    with mock.patch('sky.provision.kubernetes.utils.diagnose_terminated_pod'
                   ) as mock_diagnose:
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'),
                                                        deployment='dep')
        result = runner._diagnose_dead_pod(
            'cannot exec into a container in a completed pod')
    assert result is None
    mock_diagnose.assert_not_called()


def test_kubernetes_runner_run_enriches_stderr_on_oom() -> None:
    """run() appends the OOM diagnosis to stderr on a failed exec."""
    pod_gone_stderr = ('error: cannot exec into a container in a completed '
                       'pod; current phase is Failed')
    oom_msg = 'Pod pod terminated: OOMKilled (exit code 137).'

    def fake_run_with_log(*args, **kwargs):
        return 1, '', pod_gone_stderr

    with mock.patch.object(command_runner.log_lib,
                           'run_with_log',
                           side_effect=fake_run_with_log), \
         mock.patch('sky.provision.kubernetes.utils.diagnose_terminated_pod',
                    return_value=oom_msg):
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'))
        returncode, _, stderr = runner.run('echo hi',
                                           require_outputs=True,
                                           stream_logs=False)

    assert returncode == 1
    assert pod_gone_stderr in stderr
    assert oom_msg in stderr


def test_kubernetes_runner_run_does_not_enrich_on_success() -> None:
    """A successful exec is returned unchanged, with no pod query."""

    def fake_run_with_log(*args, **kwargs):
        return 0, 'ok', ''

    with mock.patch.object(command_runner.log_lib,
                           'run_with_log',
                           side_effect=fake_run_with_log), \
         mock.patch('sky.provision.kubernetes.utils.diagnose_terminated_pod'
                   ) as mock_diagnose:
        runner = command_runner.KubernetesCommandRunner((('ns', 'ctx'), 'pod'))
        returncode, stdout, stderr = runner.run('echo hi',
                                                require_outputs=True,
                                                stream_logs=False)

    assert (returncode, stdout, stderr) == (0, 'ok', '')
    mock_diagnose.assert_not_called()


class TestRsyncTimeout:
    """Tests for the optional total timeout on CommandRunner.rsync."""

    def test_timeout_passed_to_run_with_log_as_remaining_budget(self) -> None:
        """The first attempt receives (nearly) the whole timeout budget."""
        captured = {}

        def fake_run_with_log(command, *args, **kwargs):
            captured['timeout'] = kwargs.get('timeout')
            return 0, '', ''

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log):
            runner = command_runner.LocalProcessCommandRunner()
            runner.rsync('/tmp/src',
                         '/tmp/dst',
                         up=True,
                         stream_logs=False,
                         timeout=100)

        # The per-attempt timeout is the remaining budget, so the first attempt
        # should get close to the full 100s (minus negligible elapsed time).
        assert isinstance(captured['timeout'], int)
        assert 90 <= captured['timeout'] <= 100

    def test_no_timeout_passes_none_to_run_with_log(self) -> None:
        """Without a timeout, run_with_log is called with timeout=None."""
        captured = {}

        def fake_run_with_log(command, *args, **kwargs):
            captured['timeout'] = kwargs.get('timeout', 'MISSING')
            return 0, '', ''

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log):
            runner = command_runner.LocalProcessCommandRunner()
            runner.rsync('/tmp/src', '/tmp/dst', up=True, stream_logs=False)

        assert captured['timeout'] is None

    def test_timeout_expiry_raises_command_error_without_retry(self) -> None:
        """A timeout exhausts the budget: raise immediately, do not retry."""
        calls = []

        def fake_run_with_log(command, *args, **kwargs):
            calls.append(kwargs.get('timeout'))
            raise subprocess.TimeoutExpired(command, kwargs.get('timeout'))

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time, 'sleep') as mock_sleep:
            runner = command_runner.LocalProcessCommandRunner()
            with pytest.raises(exceptions.CommandError) as exc_info:
                runner.rsync('/tmp/src',
                             '/tmp/dst',
                             up=True,
                             stream_logs=False,
                             max_retry=3,
                             timeout=30)

        assert 'timed out' in str(exc_info.value).lower()
        # The single attempt consumed the whole budget; no retries.
        assert len(calls) == 1
        mock_sleep.assert_not_called()

    def test_failures_retry_while_budget_remains(self) -> None:
        """Plain failures retry up to max_retry while budget remains."""
        calls = []

        def fake_run_with_log(command, *args, **kwargs):
            calls.append(kwargs.get('timeout'))
            return 1, '', 'boom'

        # Mock sleep so no wall-clock is consumed by the backoff; with a large
        # timeout the deadline never trips and all retries run.
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time, 'sleep'):
            runner = command_runner.LocalProcessCommandRunner()
            with pytest.raises(exceptions.CommandError):
                runner.rsync('/tmp/src',
                             '/tmp/dst',
                             up=True,
                             stream_logs=False,
                             max_retry=2,
                             timeout=600)

        # max_retry=2 -> 3 attempts total.
        assert len(calls) == 3
        # Each attempt got a positive remaining budget.
        assert all(t is not None and t > 0 for t in calls)

    def test_deadline_exhausted_before_first_attempt_raises_cleanly(
            self) -> None:
        """A non-positive timeout trips the deadline before any attempt runs.

        This must raise a clean CommandError rather than UnboundLocalError
        from referencing undefined returncode/stdout/stderr after the loop.
        """
        calls = []

        def fake_run_with_log(command, *args, **kwargs):
            calls.append(kwargs.get('timeout'))
            return 0, '', ''

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time, 'sleep'):
            runner = command_runner.LocalProcessCommandRunner()
            with pytest.raises(exceptions.CommandError) as exc_info:
                runner.rsync('/tmp/src',
                             '/tmp/dst',
                             up=True,
                             stream_logs=False,
                             timeout=0)

        assert 'timed out' in str(exc_info.value).lower()
        # No rsync attempt should have run.
        assert calls == []

    def test_deadline_stops_retries_even_with_budget_for_max_retry(
            self) -> None:
        """The deadline caps total time even if max_retry is not exhausted."""
        calls = []

        def fake_run_with_log(command, *args, **kwargs):
            calls.append(kwargs.get('timeout'))
            return 1, '', 'boom'

        # A monotonic clock that advances 10s on every read, so the 15s budget
        # is exhausted after the first attempt despite max_retry=5.
        clock = [1000.0]

        def fake_monotonic():
            value = clock[0]
            clock[0] += 10.0
            return value

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time, 'sleep'), \
             mock.patch.object(command_runner.time,
                               'monotonic',
                               side_effect=fake_monotonic):
            runner = command_runner.LocalProcessCommandRunner()
            with pytest.raises(exceptions.CommandError) as exc_info:
                runner.rsync('/tmp/src',
                             '/tmp/dst',
                             up=True,
                             stream_logs=False,
                             max_retry=5,
                             timeout=15)

        assert 'timed out' in str(exc_info.value).lower()
        # Deadline tripped before max_retry was exhausted.
        assert len(calls) == 1


class TestRemoteHomeDirLookup:
    """Tests for resolving a `~` rsync path through get_remote_home_dir."""

    @staticmethod
    def _capture_rsync_commands():
        commands = []

        def fake_run_with_log(command, *args, **kwargs):
            del args, kwargs  # Unused.
            commands.append(command)
            return 0, '', ''

        return commands, fake_run_with_log

    @pytest.mark.parametrize('timeout', [None, 60])
    def test_ssh_default_home_dir_resolves_tilde_target(self, timeout) -> None:
        """The SSH default callable must accept the per-attempt timeout."""
        commands, fake_run_with_log = self._capture_rsync_commands()
        runner = command_runner.SSHCommandRunner(('1.2.3.4', 22), 'ubuntu',
                                                 '/dev/null')
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time, 'sleep') as mock_sleep:
            runner.rsync('/tmp',
                         '~/sky_workdir',
                         up=True,
                         stream_logs=False,
                         timeout=timeout)

        assert len(commands) == 1
        assert "ubuntu@1.2.3.4:'~/sky_workdir'" in commands[0]
        mock_sleep.assert_not_called()

    @pytest.mark.parametrize('timeout', [None, 60])
    def test_slurm_runner_resolves_tilde_target(self, timeout) -> None:
        """Slurm passes its own home-dir callable; it must take the timeout."""
        commands, fake_run_with_log = self._capture_rsync_commands()
        runner = command_runner.SlurmCommandRunner(
            node=('login.example.com', 22),
            ssh_user='root',
            ssh_private_key=None,
            sky_dir='/home/alice/.sky_clusters/test',
            skypilot_runtime_dir='/tmp/test',
            job_id='123',
            slurm_node='node-1',
            container_args=None)
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time, 'sleep') as mock_sleep:
            runner.rsync('/tmp',
                         '~/.sky/.runtime_files',
                         up=True,
                         stream_logs=False,
                         timeout=timeout)

        assert len(commands) == 1
        assert '/home/alice/.sky_clusters/test/.sky/.runtime_files' in commands[
            0]
        mock_sleep.assert_not_called()

    def test_lookup_retries_share_the_rsync_deadline(self) -> None:
        """A wedged lookup cannot overshoot the rsync's total timeout.

        Each lookup attempt gets only the remaining budget, and no new attempt
        starts once the budget is spent, however large max_retry is.
        """
        lookup_timeouts = []

        def wedged_lookup(timeout):
            lookup_timeouts.append(timeout)
            clock[0] += timeout  # The attempt burns its whole budget.
            raise exceptions.CommandError(124, 'echo ~', 'timed out', None)

        clock = [1000.0]
        rsync_calls = []

        def fake_run_with_log(command, *args, **kwargs):
            del args, kwargs  # Unused.
            rsync_calls.append(command)
            return 0, '', ''

        def fake_sleep(seconds):
            clock[0] += seconds

        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=fake_run_with_log), \
             mock.patch.object(command_runner.time,
                               'sleep',
                               side_effect=fake_sleep), \
             mock.patch.object(command_runner.time,
                               'monotonic',
                               side_effect=lambda: clock[0]):
            runner = command_runner.SSHCommandRunner(('1.2.3.4', 22), 'ubuntu',
                                                     '/dev/null')
            with pytest.raises(exceptions.CommandError):
                runner.rsync('/tmp',
                             '~/sky_workdir',
                             up=True,
                             stream_logs=False,
                             max_retry=5,
                             get_remote_home_dir=wedged_lookup,
                             timeout=30)

        # The first attempt used the whole 30s budget, so no retry started,
        # and the rsync itself never ran.
        assert lookup_timeouts == [30]
        assert clock[0] - 1000.0 <= 30
        assert not rsync_calls


class TestInlineCommandLimit:
    """Inline-vs-upload decision, per runner transport."""

    def _slurm_runner(self, slurm_user, via_srun):
        cls = (command_runner.SlurmCommandRunner
               if via_srun else command_runner.SlurmLoginNodeCommandRunner)
        extra = dict(sky_dir='/d',
                     skypilot_runtime_dir='/r',
                     job_id='1',
                     slurm_node='n',
                     container_args=None) if via_srun else {}
        return cls(('h', 22), 'root', None, slurm_user=slurm_user, **extra)

    def test_ssh_counts_shell_quoting(self):
        runner = command_runner.SSHCommandRunner(('1.2.3.4', 22), 'sky', None)
        command = "a'b" * 5000
        assert runner.inline_command_size(command) == len(
            shlex.quote(shlex.quote(command)))
        assert runner.max_inline_command_length() == 100 * 1024

    @pytest.mark.parametrize('slurm_user,via_srun,expected', [
        (None, False, 2),
        ('alice', False, 2),
        (None, True, 3),
        ('alice', True, 3),
    ])
    def test_slurm_quote_levels(self, slurm_user, via_srun, expected):
        # srun adds a `bash -c` shell that re-quotes the payload.
        runner = self._slurm_runner(slurm_user, via_srun)
        assert runner._inline_command_quote_levels() == expected

    def test_srun_quoting_pushes_command_over_limit(self):
        # A command that fits at 2 quote levels but not at 3.
        command = "a'b" * 5000
        assert not self._slurm_runner(
            None, False).is_command_length_over_limit(command)
        assert self._slurm_runner('alice',
                                  True).is_command_length_over_limit(command)

    def test_kubernetes_counts_url_bytes_not_shell_bytes(self):
        # `kubectl exec` sends the command as URL query params, so what counts
        # is the percent-encoded length -- which for a script is far larger than
        # the shell-quoted length that a shell transport would care about.
        runner = command_runner.KubernetesCommandRunner((('ns', None), 'pod'))
        script = 'echo "hello world"\nexit 0\n' * 500
        ssh_runner = command_runner.SSHCommandRunner(('1.2.3.4', 22), 'sky',
                                                     None)
        assert runner.inline_command_size(
            script) > 1.5 * ssh_runner.inline_command_size(script)

    def test_kubernetes_default_limit_is_proxy_sized(self):
        runner = command_runner.KubernetesCommandRunner((('ns', None), 'pod'))
        assert runner.max_inline_command_length() == 32 * 1024

    def test_kubernetes_limit_read_from_config(self, monkeypatch, tmp_path):
        config = tmp_path / 'config.yaml'
        config.write_text('kubernetes:\n'
                          '  max_inline_command_length: 8192\n'
                          '  context_configs:\n'
                          '    tight-proxy:\n'
                          '      max_inline_command_length: 2048\n')
        monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, str(config))
        skypilot_config.reload_config()

        def limit(context):
            return command_runner.KubernetesCommandRunner(
                (('ns', context), 'pod')).max_inline_command_length()

        # Per-context wins; other contexts fall back to the cloud-level value.
        assert limit('tight-proxy') == 2048
        assert limit('other-ctx') == 8192
        assert limit(None) == 8192

    def test_kubernetes_limit_for_ssh_node_pool(self, monkeypatch, tmp_path):
        # SSH node pools run through this runner but are configured under their
        # own cloud, keyed by the pool name without the `ssh-` context prefix.
        config = tmp_path / 'config.yaml'
        config.write_text('kubernetes:\n'
                          '  max_inline_command_length: 8192\n'
                          'ssh:\n'
                          '  max_inline_command_length: 20480\n'
                          '  context_configs:\n'
                          '    mypool:\n'
                          '      max_inline_command_length: 4096\n')
        monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, str(config))
        skypilot_config.reload_config()

        def limit(context):
            return command_runner.KubernetesCommandRunner(
                (('ns', context), 'pod')).max_inline_command_length()

        assert limit('ssh-mypool') == 4096
        assert limit('ssh-other') == 20480
        # A real Kubernetes context still reads the kubernetes block.
        assert limit('gke-x') == 8192


@pytest.mark.skipif(shutil.which('rsync') is None, reason='rsync is required')
@pytest.mark.parametrize('source_name', ['source with spaces', '작업폴더', '작업 폴더'])
@pytest.mark.parametrize('with_excludes', [False, True])
def test_rsync_skyignore_with_source_path_characters(tmp_path, source_name,
                                                     with_excludes) -> None:
    """Real rsync must preserve spaces and Unicode in paths and file contents."""
    source = tmp_path / source_name
    source.mkdir()
    target = tmp_path / '전송 대상'
    target.mkdir()
    skyignore = '*.json\n!keep.json\n' if with_excludes else ''
    (source / '.skyignore').write_text(skyignore, encoding='utf-8')
    (source / 'keep.json').write_text('재포함할 내용', encoding='utf-8')
    (source / 'excluded.json').write_text('제외할 내용', encoding='utf-8')
    nested = source / '하위 폴더'
    nested.mkdir()
    (nested / '일반 파일.txt').write_text('전송할 내용', encoding='utf-8')

    runner = command_runner.LocalProcessCommandRunner()
    runner.rsync(str(source), str(target), up=True, stream_logs=False)

    expected = {'.skyignore', 'keep.json', '하위 폴더/일반 파일.txt'}
    if not with_excludes:
        expected.add('excluded.json')
    actual = {
        path.relative_to(target).as_posix()
        for path in target.rglob('*')
        if path.is_file()
    }
    assert actual == expected
    for relative_path in expected:
        assert (target /
                relative_path).read_bytes() == (source /
                                                relative_path).read_bytes()


@pytest.mark.skipif(shutil.which('rsync') is None, reason='rsync is required')
@pytest.mark.parametrize('up', [True, False])
def test_rsync_does_not_expand_shell_syntax_in_paths(tmp_path, monkeypatch,
                                                     up) -> None:
    """A file mount path comes from the user's task, so `$(...)` in it must
    reach rsync as it is and not run in the local shell."""
    monkeypatch.chdir(tmp_path)
    name = "x'$(touch injected)'"
    source = tmp_path / f'source {name}'
    source.mkdir()
    (source / 'file.txt').write_text('payload', encoding='utf-8')
    target = tmp_path / f'target {name}'
    target.mkdir()

    runner = command_runner.LocalProcessCommandRunner()
    runner.rsync(str(source), str(target), up=up, stream_logs=False)

    assert not (tmp_path / 'injected').exists()
    # Upload copies the contents; local download copies the source folder.
    copied = target if up else target / source.name
    assert (copied / 'file.txt').read_text(encoding='utf-8') == 'payload'


@pytest.mark.skipif(shutil.which('rsync') is None, reason='rsync is required')
@pytest.mark.skipif(shutil.which('git') is None, reason='git is required')
class TestRsyncIgnoreRegression:
    """Check ignore behavior using actual transfers, not generated commands."""

    @pytest.fixture(autouse=True)
    def isolate_git_config(self, tmp_path, monkeypatch):
        """Keep the developer's Git ignore configuration out of these tests."""
        global_config = tmp_path / 'gitconfig'
        global_config.write_text('', encoding='utf-8')
        monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(global_config))
        monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
        for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE',
                     'GIT_CONFIG_COUNT'):
            monkeypatch.delenv(name, raising=False)

    @staticmethod
    def _write(root, relative_path, content='payload'):
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')

    @staticmethod
    def _git(root, *args):
        subprocess.run(['git', '-C', str(root), *args],
                       check=True,
                       capture_output=True)

    @staticmethod
    def _sync(source, target, *, up=True, **kwargs):
        target.mkdir()
        command_runner.LocalProcessCommandRunner().rsync(str(source),
                                                         str(target),
                                                         up=up,
                                                         stream_logs=False,
                                                         **kwargs)
        # Upload copies the contents; local download copies the source folder.
        return target if up else target / source.name

    @pytest.mark.parametrize('pattern,ignored', [
        ('*.key', '.certs/prod.key'),
        ('*.js', '[volume].js'),
        ('*.bak', 'data*.bak'),
        ('*.bak', 'data?.bak'),
    ])
    def test_hidden_and_literal_filenames_are_excluded(self, tmp_path, pattern,
                                                       ignored):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', pattern + '\n!keep.txt\n')
        self._write(source, ignored)
        self._write(source, 'keep.txt')
        if ignored in ('data*.bak', 'data?.bak'):
            self._write(source, '.skyignore', pattern + '\n!dataX.bak\n')
            self._write(source, 'dataX.bak')

        target = self._sync(source, tmp_path / 'target')

        assert not (target / ignored).exists()
        assert (target / 'keep.txt').read_text() == 'payload'
        if ignored in ('data*.bak', 'data?.bak'):
            assert (target / 'dataX.bak').read_text() == 'payload'

    @pytest.mark.parametrize('ignored,kept', [
        pytest.param(r'private\name.txt', r'keep\name.txt', id='backslash'),
        pytest.param('private\nname.txt', 'keep\nname.txt', id='newline'),
    ])
    @pytest.mark.parametrize('with_negation', [False, True])
    def test_special_filename_characters(self, tmp_path, ignored, kept,
                                         with_negation):
        """Match unusual filenames without serializing them into filter rules."""
        source = tmp_path / 'source'
        rules = ('*.txt*\n!*keep*.txt*\n'
                 if with_negation else '*private*.txt*\n')
        self._write(source, '.skyignore', rules)
        self._write(source, ignored, 'must not be transferred')
        self._write(source, kept, 'special filename contents')
        self._write(source, 'keep.txt', 'ordinary filename contents')
        self._write(source, 'control.csv', 'unmatched file contents')

        target = self._sync(source, tmp_path / 'target')

        expected = {'.skyignore', kept, 'keep.txt', 'control.csv'}
        actual = {
            path.relative_to(target).as_posix()
            for path in target.rglob('*')
            if path.is_file()
        }
        assert actual == expected
        for relative_path in expected:
            assert (target /
                    relative_path).read_bytes() == (source /
                                                    relative_path).read_bytes()

    @pytest.mark.parametrize('filename', [
        pytest.param('한글 자료.txt', id='korean-with-space'),
        pytest.param('자료\u2028이름.txt', id='unicode-line-separator'),
    ])
    @pytest.mark.parametrize('reinclude', [False, True])
    @pytest.mark.parametrize('via_zip', [False, True])
    def test_literal_skyignore_patterns_preserve_filename(
            self, tmp_path, filename, reinclude, via_zip):
        """Preserve literal pattern bytes through ZIP and rsync uploads."""
        source = tmp_path / 'source'
        rules = ('*.txt*\n!' + filename + '\n' if reinclude else filename +
                 '\n!control.csv\n')
        self._write(source, filename, 'special file contents')
        self._write(source, '자료.txt', 'ordinary file contents')
        self._write(source, 'control.csv', 'control file contents')
        (source / '.skyignore').write_bytes(rules.encode('utf-8'))

        if via_zip:
            archive = tmp_path / 'upload.zip'
            storage_utils.zip_files_and_folders([str(source)],
                                                archive,
                                                relative_to_items=True)
            with zipfile.ZipFile(archive) as zipf:
                zipf.extractall(tmp_path / 'server')
            staged = tmp_path / 'server' / source.name
        else:
            staged = source
        target = self._sync(staged, tmp_path / 'target')

        expected = {'.skyignore', 'control.csv'}
        expected.add(filename if reinclude else '자료.txt')
        actual = {
            path.relative_to(target).as_posix()
            for path in target.rglob('*')
            if path.is_file()
        }
        assert actual == expected
        for relative_path in expected:
            assert (target /
                    relative_path).read_bytes() == (source /
                                                    relative_path).read_bytes()

    def test_crlf_with_unterminated_last_rule(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, 'private.txt')
        self._write(source, 'keep.txt')
        (source / '.skyignore').write_bytes(b'*.txt\r\n!keep.txt')

        target = self._sync(source, tmp_path / 'target')

        assert not (target / 'private.txt').exists()
        assert (target / 'keep.txt').read_text() == 'payload'

    @pytest.mark.parametrize('with_negation', [False, True])
    def test_non_utf8_comment_does_not_break_rsync(self, tmp_path,
                                                   with_negation):
        source = tmp_path / 'source'
        self._write(source, 'private.txt')
        self._write(source, 'keep.txt')
        rules = b'# legacy comment: \xff\nprivate.txt\n'
        if with_negation:
            rules += b'!keep.txt\n'
        (source / '.skyignore').write_bytes(rules)

        target = self._sync(source, tmp_path / 'target')

        assert not (target / 'private.txt').exists()
        assert (target / 'keep.txt').read_text() == 'payload'

    def test_nested_skyignore_is_honored(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', '')
        self._write(source, 'svc/.skyignore', '*.txt\n')
        self._write(source, 'svc/private.txt')
        self._write(source, 'svc/keep.csv')

        target = self._sync(source, tmp_path / 'target')

        assert not (target / 'svc/private.txt').exists()
        assert (target / 'svc/keep.csv').read_text() == 'payload'

    @pytest.mark.parametrize('rules,included', [
        ('*.json\n!keep.json\n', True),
        ('*.json\n!keep.json\n*.json\n', False),
        ('*.json\n!keep.json\nkeep.json\n', False),
    ])
    def test_last_matching_rule_wins(self, tmp_path, rules, included):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', rules)
        self._write(source, 'keep.json')
        self._write(source, 'private.json')

        target = self._sync(source, tmp_path / 'target')

        assert (target / 'keep.json').exists() == included
        assert not (target / 'private.json').exists()

    @pytest.mark.parametrize('rules,keep,other', [
        ('data/\n!data/keep.json\n', False, False),
        ('data/*\n!data/keep.json\n', True, False),
        ('data/\n!data/\n', True, True),
    ])
    def test_directory_reinclusion(self, tmp_path, rules, keep, other):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', rules)
        self._write(source, 'data/keep.json')
        self._write(source, 'data/other.json')

        target = self._sync(source, tmp_path / 'target')

        assert (target / 'data/keep.json').exists() == keep
        assert (target / 'data/other.json').exists() == other

    @pytest.mark.parametrize('rules,expected', [
        ('data/**\n!data/keep.json\n', {'data/keep.json'}),
        ('data/\n!data/keep.json\n', set()),
        ('data/**\n!data/keep.json\ndata/keep.json\n', set()),
        ('data/**\n!data/sub/keep.json\n', set()),
        ('data/**\n!data/**\n',
         {'data/keep.json', 'data/private.json', 'data/sub/keep.json'}),
        ('data/\n!data/**\n', set()),
    ])
    @pytest.mark.parametrize('via_zip', [False, True])
    def test_recursive_directory_reinclusion(self, tmp_path, rules, expected,
                                             via_zip):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', rules)
        for filename in ('data/keep.json', 'data/private.json',
                         'data/sub/keep.json'):
            self._write(source, filename)

        if via_zip:
            archive = tmp_path / 'upload.zip'
            storage_utils.zip_files_and_folders([str(source)],
                                                archive,
                                                relative_to_items=True)
            with zipfile.ZipFile(archive) as zipf:
                zipf.extractall(tmp_path / 'server')
            source = tmp_path / 'server' / source.name

        target = self._sync(source, tmp_path / 'target')

        actual = {
            path.relative_to(target).as_posix()
            for path in target.rglob('*.json')
            if path.is_file()
        }
        assert actual == expected

    def test_root_rules_take_precedence_over_nested_rules(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', '*.txt\n!svc/keep.txt\n')
        self._write(source, 'svc/.skyignore', '*.txt\n*.csv\n')
        self._write(source, 'svc/keep.txt')
        self._write(source, 'svc/private.txt')
        self._write(source, 'svc/private.csv')

        target = self._sync(source, tmp_path / 'target')

        assert (target / 'svc/keep.txt').read_text() == 'payload'
        assert not (target / 'svc/private.txt').exists()
        assert not (target / 'svc/private.csv').exists()

    def test_skyignore_overrides_gitignore(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', '*.json\n!keep.json\n')
        self._write(source, '.gitignore', 'keep.json\n')
        self._write(source, 'keep.json')
        self._write(source, 'private.json')

        target = self._sync(source, tmp_path / 'target')

        assert (target / 'keep.json').read_text() == 'payload'
        assert not (target / 'private.json').exists()

    def test_zip_then_rsync_preserves_reincluded_file(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, '.skyignore', '*.json\n!keep.json\n')
        self._write(source, 'keep.json')
        self._write(source, 'private.json')
        archive = tmp_path / 'upload.zip'
        storage_utils.zip_files_and_folders([str(source)],
                                            archive,
                                            relative_to_items=True)
        extracted = tmp_path / 'server'
        with zipfile.ZipFile(archive) as zipf:
            zipf.extractall(extracted)
        staged = extracted / source.name
        assert (staged / '.skyignore').is_file()
        assert (staged / 'keep.json').is_file()
        assert not (staged / 'private.json').exists()

        target = self._sync(staged, tmp_path / 'target')

        assert (target / 'keep.json').read_text() == 'payload'
        assert not (target / 'private.json').exists()

    @pytest.mark.parametrize('rules,files,expected', [
        pytest.param(
            '*.key\n', {'.certs/prod.key'}, set(), id='hidden-exclusion'),
        pytest.param('.cfg/*\n!keep.json\n',
                     {'.cfg/keep.json', '.cfg/private.json'},
                     {'.cfg/keep.json'},
                     id='hidden-reinclusion'),
        pytest.param('*.json\n.cfg/*\n!/keep.json\n',
                     {'keep.json', '.cfg/keep.json', '.cfg/private.json'},
                     {'keep.json'},
                     id='root-anchored-reinclusion'),
        pytest.param('.cfg/**\n!.cfg/*.json\n',
                     {'.cfg/keep.json', '.cfg/sub/keep.json'},
                     {'.cfg/keep.json'},
                     id='single-star-does-not-open-parent'),
        pytest.param(
            '.cfg/**\n!.cfg/**/\n!.cfg/keep.json\n!.cfg/**/keep.json\n', {
                '.cfg/keep.json', '.cfg/private.json', '.cfg/sub/keep.json',
                '.cfg/sub/private.json'
            }, {'.cfg/keep.json', '.cfg/sub/keep.json'},
            id='recursive-reinclusion'),
        pytest.param('.cfg/*\n!.cfg/keep.json/\n',
                     {'.cfg/keep.json', '.cfg/private.json'},
                     set(),
                     id='directory-pattern-does-not-include-file'),
        pytest.param('.cfg/*\n!.cfg/keep/\n',
                     {'.cfg/keep/config.json', '.cfg/private.json'},
                     {'.cfg/keep/config.json'},
                     id='directory-reinclusion'),
        pytest.param('.cfg/*\n!k[e]ep.?son\n',
                     {'.cfg/keep.json', '.cfg/private.json'},
                     {'.cfg/keep.json'},
                     id='character-class-and-question-mark'),
        pytest.param('.cfg/*\n!keep.json\n.cfg/keep.json\n',
                     {'.cfg/keep.json', '.cfg/private.json'},
                     set(),
                     id='later-exclusion-wins'),
    ])
    @pytest.mark.parametrize('via_zip', [
        pytest.param(False, id='direct-rsync'),
        pytest.param(True, id='zip-then-rsync'),
    ])
    def test_hidden_paths_through_upload_pipeline(self, tmp_path, rules, files,
                                                  expected, via_zip):
        """ZIP staging must preserve the final transfer set for hidden paths."""
        source = tmp_path / 'source'
        self._write(source, '.skyignore', rules)
        self._write(source, 'control.txt', 'unmatched control')
        for filename in files:
            self._write(source, filename, filename)

        staged = source
        if via_zip:
            archive = tmp_path / 'upload.zip'
            storage_utils.zip_files_and_folders([str(source)],
                                                archive,
                                                relative_to_items=True)
            with zipfile.ZipFile(archive) as zipf:
                zipf.extractall(tmp_path / 'server')
            staged = tmp_path / 'server' / source.name
            assert (staged / '.skyignore').read_text() == rules

        # Always run the final rsync, even if ZIP staging dropped a file.
        # This distinguishes exclusions rsync can enforce from lost includes.
        target = self._sync(staged, tmp_path / 'target')
        actual = {
            path.relative_to(target).as_posix()
            for path in target.rglob('*')
            if path.is_file() and path.name != '.skyignore'
        }
        assert actual == expected | {'control.txt'}
        for filename in expected:
            assert (target / filename).read_text() == filename
        assert (target / 'control.txt').read_text() == 'unmatched control'

    @pytest.mark.parametrize('filename', [
        pytest.param(b'keep-\xff.txt', id='non-utf8-pattern'),
        pytest.param(b"keep '$(touch marker)'.txt", id='shell-metacharacters'),
    ])
    def test_inline_filter_preserves_pattern_bytes(self, tmp_path, monkeypatch,
                                                   filename):
        monkeypatch.chdir(tmp_path)
        source = tmp_path / 'source'
        source.mkdir()
        (source / '.skyignore').write_bytes(b'*.txt\n!' + filename + b'\n')
        (source / os.fsdecode(filename)).write_bytes(b'reincluded contents')
        self._write(source, 'private.txt')

        target = self._sync(source,
                            tmp_path / 'target',
                            log_path=str(tmp_path / 'rsync.log'))

        assert (target /
                os.fsdecode(filename)).read_bytes() == b'reincluded contents'
        assert not (target / 'private.txt').exists()
        assert not (tmp_path / 'marker').exists()

    def test_gitignore_without_repository(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, '.gitignore', 'data/\n')
        self._write(source, 'data/private.txt')
        self._write(source, 'keep.txt')

        target = self._sync(source, tmp_path / 'target')

        assert not (target / 'data').exists()
        assert (target / 'keep.txt').read_text() == 'payload'

    @pytest.mark.parametrize('ignore_location', ['parent', 'global'])
    def test_git_rules_outside_source_do_not_exclude_files(
            self, tmp_path, ignore_location):
        repo = tmp_path / 'repo'
        source = repo / 'source'
        self._write(source, 'results.log')
        # Keep Git from collapsing a wholly ignored source into './'.
        self._write(source, 'keep.txt')
        self._git(repo, 'init', '-q')
        if ignore_location == 'parent':
            self._write(repo, '.gitignore', '*.log\n')
        else:
            self._write(tmp_path, 'global-ignore', '*.log\n')
            self._git(repo, 'config', '--global', 'core.excludesFile',
                      str(tmp_path / 'global-ignore'))

        target = self._sync(source, tmp_path / 'target')

        assert (target / 'results.log').read_text() == 'payload'
        assert (target / 'keep.txt').read_text() == 'payload'

    def test_corrupt_git_index_does_not_break_transfer(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, '.gitignore', '*.log\n')
        self._write(source, 'private.log')
        self._write(source, 'keep.txt')
        self._git(source, 'init', '-q')
        self._write(source, '.git/index', 'invalid index')

        target = self._sync(source, tmp_path / 'target')

        assert not (target / 'private.log').exists()
        assert (target / 'keep.txt').read_text() == 'payload'

    def test_source_git_info_exclude_is_honored(self, tmp_path):
        source = tmp_path / 'source'
        self._write(source, 'private.log')
        self._write(source, 'keep.txt')
        self._git(source, 'init', '-q')
        self._write(source, '.git/info/exclude', '*.log\n')

        target = self._sync(source, tmp_path / 'target')

        assert not (target / 'private.log').exists()
        assert (target / 'keep.txt').read_text() == 'payload'

    @pytest.mark.parametrize('ignore_file', ['.skyignore', '.gitignore'])
    def test_download_honors_ignore_file(self, tmp_path, ignore_file):
        source = tmp_path / 'source'
        self._write(source, ignore_file, '*.key\n')
        self._write(source, 'private.key')
        self._write(source, 'keep.txt')

        target = self._sync(source, tmp_path / 'target', up=False)

        assert not (target / 'private.key').exists()
        assert (target / 'keep.txt').read_text() == 'payload'


class TestRsyncSkyignoreFilter:
    """Check inline filter order and preservation of the existing filters."""

    def test_inline_rules_survive_retry(self, tmp_path):
        (tmp_path / '.skyignore').write_text('*.json\n!keep.json\n',
                                             encoding='utf-8')
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               side_effect=[(1, '', 'retry'),
                                            (0, '', '')]) as run, \
                mock.patch.object(command_runner.time, 'sleep'):
            command_runner.LocalProcessCommandRunner().rsync(str(tmp_path),
                                                             '/tmp/dst',
                                                             up=True,
                                                             stream_logs=False)

        assert run.call_count == 2
        assert run.call_args_list[0].args[0] == run.call_args_list[1].args[0]
        assert '--filter=+ keep.json' in shlex.split(run.call_args.args[0])

    @pytest.mark.parametrize('rules,expected', [
        ('*.json\n!keep.json\n', ['+ keep.json', '- *.json']),
        ('*.json\n!keep.json\nkeep.json\n',
         ['- keep.json', '+ keep.json', '- *.json']),
        ('', []),
        ('*.json\n', []),
    ])
    def test_inline_rules_precede_dir_merge(self, tmp_path, rules, expected):
        (tmp_path / '.skyignore').write_text(rules, encoding='utf-8')
        with mock.patch.object(command_runner.log_lib,
                               'run_with_log',
                               return_value=(0, '', '')) as run:
            command_runner.LocalProcessCommandRunner().rsync(str(tmp_path),
                                                             '/tmp/dst',
                                                             up=True,
                                                             stream_logs=False)

        command = run.call_args.args[0]
        filters = [
            token[len('--filter='):]
            for token in shlex.split(command)
            if token.startswith('--filter=')
        ]
        assert filters == expected + ['dir-merge,- .skyignore']
        assert '--filter=merge ' not in command
