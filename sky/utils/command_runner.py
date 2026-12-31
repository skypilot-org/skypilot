"""Runner for commands to be executed on the cluster."""
import enum
import fcntl
import hashlib
import os
import pathlib
import pty
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
from typing import (Any, Callable, Dict, Iterable, List, Optional, Tuple, Type,
                    Union)
import urllib.parse
import uuid

import colorama

from sky import exceptions
from sky import sky_logging
from sky import skypilot_config
from sky.server import clean_env as clean_env_module
from sky.skylet import constants
from sky.skylet import log_lib
from sky.utils import auth_utils
from sky.utils import common_utils
from sky.utils import context_utils
from sky.utils import control_master_utils
from sky.utils import env_options
from sky.utils import git as git_utils
from sky.utils import infra_utils
from sky.utils import interactive_utils
from sky.utils import subprocess_utils
from sky.utils import timeline
from sky.utils.db import kv_cache

logger = sky_logging.init_logger(__name__)

# Global lock to serialize interactive SSH auth attempts from multiple
# threads in a single request.
_INTERACTIVE_AUTH_LOCK = threading.Lock()

# Pattern to extract home directory from command output
_HOME_DIR_PATTERN = re.compile(r'SKYPILOT_HOME_DIR: ([^\s\n]+)')
_SLURM_HOME_DIR_CACHE_TTL_SECONDS = 30
# Printed ahead of each Slurm login-node command whose output is returned, so
# that whatever the login shell prints first (profile.d banners, module-system
# notices) can be dropped.
_SLURM_OUTPUT_START_MARKER = 'SKYPILOT_SLURM_OUTPUT_START'

# Largest command, in bytes, to inline into what a runner sends rather than
# writing to a file and rsyncing it. The command runs via /bin/sh on the remote,
# so the ceiling is the Linux command line size -- ARG_MAX is 128 KB -- and this
# leaves headroom for the rest of the arguments the invocation adds.
# https://github.com/torvalds/linux/blob/master/include/uapi/linux/binfmts.h
# Transports that are not a shell override max_inline_command_length(); see
# KubernetesCommandRunner, whose ceiling belongs to the proxy in front of the
# Kubernetes API instead.
MAX_INLINE_COMMAND_LENGTH = 100 * 1024

# Rsync options
# TODO(zhwu): This will print a per-file progress bar (with -P),
# shooting a lot of messages to the output. --info=progress2 is used
# to get a total progress bar, but it requires rsync>=3.1.0 and Mac
# OS has a default rsync==2.6.9 (16 years old).
RSYNC_DISPLAY_OPTION = '-Pavz'
# Legend
#   dir-merge: ignore file can appear in any subdir, applies to that
#     subdir downwards
# Note that "-" is mandatory for rsync and means all patterns in the ignore
# files are treated as *exclude* patterns.  Non-exclude patterns, e.g., "!
# do_not_exclude" doesn't work, even though git allows it.
# TODO(cooperc): Avoid using this, and prefer utils in storage_utils instead for
# consistency between bucket upload and rsync.
RSYNC_FILTER_SKYIGNORE = f'--filter=\'dir-merge,- {constants.SKY_IGNORE_FILE}\''
RSYNC_FILTER_GITIGNORE = f'--filter=\'dir-merge,- {constants.GIT_IGNORE_FILE}\''
# The git exclude file to support.
GIT_EXCLUDE = '.git/info/exclude'
RSYNC_EXCLUDE_OPTION = '--exclude-from={}'
RSYNC_NO_OWNER_NO_GROUP_OPTION = '--no-owner --no-group'

_HASH_MAX_LENGTH = 10
# A login name read from `whoami` in a user-chosen image (docker_user, or the
# Kubernetes ssh_user) is interpolated into local ssh/rsync command lines and
# into the ssh-config ProxyCommand, so it must not carry shell syntax.
_SHELL_SAFE_USER_REGEX = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._-]*')
_DEFAULT_CONNECT_TIMEOUT = 30


def validate_username_is_shell_safe(user: str, kind: str) -> None:
    """Reject a username that could inject shell syntax at the source.

    The value comes from `whoami` in a user-chosen container image and is
    interpolated, unquoted at some sinks, into local ssh/rsync command lines
    and the ssh-config ProxyCommand (on the API server and on the client).
    Rejecting at the source is more reliable than quoting at every sink.
    """
    if not _SHELL_SAFE_USER_REGEX.fullmatch(user):
        raise ValueError(f'Invalid {kind}: {user!r}')


# Returncode reported when a command is killed because it exceeded its
# `timeout`. 124 is what timeout(1) uses, and -- unlike 255 -- it does not
# collide with ssh's "connection failed" code. That distinction matters:
# callers such as `setup_runtime_on_cluster` treat 255 as a transient network
# blip and retry it in an inner loop, which would multiply with the outer
# `_auto_retry` and turn a wedged command into a much longer stall.
TIMEOUT_RETURNCODE = 124


def _skyignore_rsync_filters(
        skyignore_path: Optional[pathlib.Path]) -> List[str]:
    """Translate root skyignore negations while leaving matching to rsync."""
    if skyignore_path is None or not skyignore_path.is_file():
        return []
    # Preserve filename bytes, including spaces and Unicode line separators.
    # Only LF and CRLF delimit rules; rsync does not require UTF-8 input.
    lines = skyignore_path.read_bytes().split(b'\n')
    patterns = [line[:-1] if line.endswith(b'\r') else line for line in lines]
    patterns = [line for line in patterns if line and not line.startswith(b'#')]
    if not any(
            pattern.startswith(b'!') and len(pattern) > 1
            for pattern in patterns):
        # Preserve the original dir-merge behavior when no negations are used.
        return []
    rules = []
    # Rsync uses the first matching rule; skyignore negations use the last.
    for pattern in reversed(patterns):
        if pattern.startswith(b'!'):
            pattern = pattern[1:]
            if pattern:
                rules.append(b'+ ' + pattern)
        else:
            rules.append(b'- ' + pattern)
    return [f'--filter={shlex.quote(os.fsdecode(rule))}' for rule in rules]


def _timed_out_result(
    cmd: Union[str, List[str]],
    timeout: int,
    require_outputs: bool,
) -> Union[int, Tuple[int, str, str]]:
    """Builds the result for a command killed by its timeout.

    `log_lib.run_with_log` has already terminated the process tree by the time
    this is called. We surface a non-zero returncode rather than letting
    `subprocess.TimeoutExpired` escape, so that existing callers -- which all
    branch on the returncode -- report a normal command failure and retry.
    """
    cmd_str = cmd if isinstance(cmd, str) else ' '.join(cmd)
    stderr = (f'Command timed out after {timeout} seconds: {cmd_str}\n'
              'The timer bounds elapsed wall-clock time, not progress, so this '
              'is either a genuinely slow command or a wedged connection; see '
              'the log above for how far it got. Only the local client was '
              'stopped: the remote command may still be running.')
    logger.warning(f'Command timed out after {timeout} seconds.')
    if require_outputs:
        return TIMEOUT_RETURNCODE, '', stderr
    return TIMEOUT_RETURNCODE


DEFAULT_SSH_CONTROL_NAME = '__default__'

# SSH authentication failure patterns to detect when interactive auth retry
# is needed.
_SSH_AUTH_FAILURE_PATTERNS = [
    # https://github.com/openssh/openssh-portable/blob/master/sshconnect2.c#L542
    # https://github.com/openssh/openssh-portable/blob/master/sshconnect2.c#L1047
    'Permission denied',
    # https://github.com/openssh/openssh-portable/blob/master/sshconnect2.c#L479
    'Authentication failed',
]


def wrap_command_as_user(argv: List[str],
                         user: str,
                         use_sudo: bool = False) -> str:
    """Build a direct executable invocation as a Unix user."""
    if not argv or isinstance(argv, str):
        raise ValueError('User commands must be nonempty argument lists.')
    if use_sudo:
        prefix = ['sudo', '--non-interactive', '-H', '-u', user, '--']
    else:
        prefix = ['runuser', '-u', user, '--']
    return shlex.join(prefix + argv)


def _ssh_control_path(ssh_control_filename: Optional[str]) -> Optional[str]:
    """Returns a temporary path to be used as the ssh control path."""
    if ssh_control_filename is None:
        return None
    user_hash = common_utils.get_user_hash()
    # Leave room for OpenSSH's %C hash and temporary suffix on macOS.
    path = f'/tmp/sky_ssh_{user_hash}/{ssh_control_filename}'
    os.makedirs(path, exist_ok=True)
    return path


def _is_skypilot_managed_key(key_path: str) -> bool:
    """Check if SSH key follows SkyPilot's managed key format.

    SkyPilot-managed keys follow the pattern: ~/.sky/clients/<hash>/ssh/sky-key
    External keys (like ~/.ssh/id_rsa) do not follow this pattern.

    Args:
        key_path: Path to the SSH private key.

    Returns:
        True if the key follows SkyPilot's managed format, False otherwise.
    """
    parts = os.path.normpath(key_path).split(os.path.sep)
    return len(parts) >= 2 and parts[-1] == 'sky-key' and parts[-2] == 'ssh'


# Disable sudo for root user. This is useful when the command is running in a
# docker container, i.e. image_id is a docker image.
ALIAS_SUDO_TO_EMPTY_FOR_ROOT_CMD = (
    '{ [ "$(whoami)" == "root" ] && function sudo() { "$@"; } || true; }')


def _proxyjump_to_proxycommand(proxy_jump: str,
                               ssh_log_file: Optional[str] = None) -> str:
    """Convert ProxyJump spec to an equivalent implicit ProxyCommand.

    This mirrors OpenSSH's behavior when converting ProxyJump to ProxyCommand:
        ProxyJump ubuntu@machine
        -> ssh -l ubuntu -W '[%h]:%p' machine

    For multi-hop (comma-separated), earlier hops are passed via -J to the
    last hop's SSH, which runs -W to the final destination.
    """
    hops = [h.strip() for h in proxy_jump.split(',') if h.strip()]
    if not hops:
        raise ValueError(f'Invalid ProxyJump: {proxy_jump!r}')

    def parse_hop(dest: str) -> Tuple[Optional[str], str, Optional[int]]:
        # Parse [user@]host[:port]
        user = None
        hostport = dest
        if '@' in dest:
            user, hostport = dest.split('@', 1)
            if not user:
                raise ValueError(f'Invalid ProxyJump argument: {dest!r}')
        if not hostport:
            raise ValueError(f'Invalid ProxyJump argument: {dest!r}')
        host = hostport
        port = None
        if hostport.startswith('['):
            # Bracketed IPv6 case. Only parse a port if the closing bracket is
            # immediately followed by ":" (i.e., "[...]:<port>").
            end_bracket = hostport.find(']')
            if end_bracket == -1:
                raise ValueError(f'Invalid ProxyJump argument: {dest!r}')
            rest = hostport[end_bracket + 1:]
            # After the closing bracket, only "" or ":<port>" is valid.
            if rest != '' and not rest.startswith(':'):
                raise ValueError(f'Invalid ProxyJump argument: {dest!r}')
            if ']:' in hostport:
                maybe_host, port_str = hostport.rsplit(':', 1)
                if not port_str.isdigit():
                    raise ValueError(f'Invalid port: {port_str} in {dest}')
                host = maybe_host
                port = int(port_str)
            # Normalize bracketed IPv6 host by stripping "[...]" so the final
            # ssh command uses a plain host argument (e.g., "2001:db8::1").
            if host.startswith('[') and host.endswith(']'):
                host = host[1:-1]
        elif hostport.count(':') == 1:
            # Non-IPv6 host case (hostname or IPv4) with exactly one ":".
            # We treat this as host:port iff the suffix is a numeric port.
            maybe_host, port_str = hostport.rsplit(':', 1)
            if not port_str.isdigit():
                raise ValueError(f'Invalid port: {port_str} in {dest}')
            host = maybe_host
            port = int(port_str)
        if not host:
            raise ValueError(f'Invalid ProxyJump argument: {dest!r}')
        return user, host, port

    # For multi-hop, use -J for earlier hops and last hop as the target
    *prev_hops, last_hop = hops

    cmd = ['ssh']
    if ssh_log_file is not None:
        cmd += ['-E', ssh_log_file]
        if env_options.Options.SHOW_DEBUG_INFO.get():
            cmd += ['-v']
    if prev_hops:
        cmd += ['-J', ','.join(prev_hops)]
    user, host, port = parse_hop(last_hop)
    if user:
        cmd += ['-l', user]
    if port is not None:
        cmd += ['-p', str(port)]
    # Redirect stderr to /dev/null to avoid hanging.
    # The ProxyCommand inherits the parent ssh's stderr pipe.
    # Without this, the tunnel might hold the pipe open, causing
    # log_lib.process_subprocess_stream() to hang waiting for stderr EOF.
    # Anyways only stdin and stdout is used for -W host:port.
    cmd += ['-W', '\'[%h]:%p\'', host, '2>/dev/null']

    return ' '.join(cmd)


def ssh_options_list(
    ssh_private_key: Optional[str],
    ssh_control_name: Optional[str],
    *,
    ssh_proxy_command: Optional[str] = None,
    ssh_proxy_jump: Optional[str] = None,
    docker_ssh_proxy_command: Optional[str] = None,
    connect_timeout: Optional[int] = None,
    port: int = 22,
    disable_control_master: Optional[bool] = False,
    escape_percent_expand: bool = False,
    ssh_log_file: Optional[str] = None,
    disable_identities_only: bool = False,
    ssh_control_path: Optional[str] = None,
) -> List[str]:
    """Returns a list of sane options for 'ssh'.

    ``ssh_control_path`` is a user-managed ControlPath (e.g. from a PBS
    cluster's SSH config); when set it is used as is, even through a proxy,
    so that a master connection the user opened by hand (for a
    password-only login node) is reused.
    """
    if connect_timeout is None:
        connect_timeout = _DEFAULT_CONNECT_TIMEOUT
    # Forked from Ray SSHOptions:
    # https://github.com/ray-project/ray/blob/master/python/ray/autoscaler/_private/command_runner.py
    # Do not allow agent forwarding because SkyPilot API server has access to
    # all user cluster private keys, which should not be all forwarded to
    # individual user clusters.
    arg_dict = {
        # SSH port
        'Port': port,
        # Suppresses initial fingerprint verification.
        'StrictHostKeyChecking': 'no',
        # SSH IP and fingerprint pairs no longer added to known_hosts.
        # This is to remove a 'REMOTE HOST IDENTIFICATION HAS CHANGED'
        # warning if a new node has the same IP as a previously
        # deleted node, because the fingerprints will not match in
        # that case.
        'UserKnownHostsFile': os.devnull,
        # Suppresses the warning messages, such as:
        #   Warning: Permanently added 'xx.xx.xx.xx' (EDxxx) to the list of
        #   known hosts.
        'LogLevel': 'ERROR',
        # Try fewer extraneous key pairs. Disabled when disable_identities_only
        # is set, allowing fallback to ssh-agent or default identity files.
        'IdentitiesOnly': None if disable_identities_only else 'yes',
        # Abort if port forwarding fails (instead of just printing to
        # stderr).
        'ExitOnForwardFailure': 'yes',
        # Quickly kill the connection if network connection breaks (as
        # opposed to hanging/blocking).
        'ServerAliveInterval': 5,
        'ServerAliveCountMax': 3,
        # ConnectTimeout.
        'ConnectTimeout': f'{connect_timeout}s',
    }
    # SSH Control will have a severe delay when using docker_ssh_proxy_command.
    # TODO(tian): Investigate why.
    #
    # We disable ControlMaster when ssh_proxy_command is used,
    # because the master connection will be idle although the connection might
    # be shared by other ssh commands that is not idle. In that case, user's
    # custom proxy command may drop the connection due to idle timeout, since it
    # will only see the idle master connection. It is an issue even with the
    # ServerAliveInterval set, since the keepalive message may not be recognized
    # by the custom proxy command, such as AWS SSM Session Manager.
    #
    # Similarly for ssh_proxy_jump, where we've also observed flakiness that may
    # occassionally cause ssh to error with exit code 255.
    if (ssh_control_name is not None and docker_ssh_proxy_command is None and
            ssh_proxy_command is None and ssh_proxy_jump is None and
            not disable_control_master):
        control_path = f'{_ssh_control_path(ssh_control_name)}/%C'
        if escape_percent_expand:
            control_path = control_path.replace('%', '%%')
        arg_dict.update({
            # Control path: important optimization as we do multiple ssh in one
            # sky.launch().
            'ControlMaster': 'auto',
            'ControlPath': control_path,
            'ControlPersist': '300s',
        })
    if ssh_control_path is not None:
        control_path = ssh_control_path
        if escape_percent_expand:
            control_path = control_path.replace('%', '%%')
        arg_dict.update({
            'ControlMaster': 'auto',
            'ControlPath': control_path,
            'ControlPersist': '300s',
        })
    ssh_key_option = [
        '-i',
        ssh_private_key,
    ] if ssh_private_key is not None else []

    if docker_ssh_proxy_command is not None:
        logger.debug(f'--- Docker SSH Proxy: {docker_ssh_proxy_command} ---')
        arg_dict.update({
            'ProxyCommand': shlex.quote(docker_ssh_proxy_command),
        })

    if ssh_proxy_command is not None:
        logger.debug(f'--- Proxy: {ssh_proxy_command} ---')
        if ssh_proxy_jump is not None:
            logger.warning('Both ProxyCommand and ProxyJump are specified. '
                           'ProxyCommand will take precedence.')
        arg_dict.update({
            # Due to how log_lib.run_with_log() works (using shell=True) we
            # must quote this value.
            'ProxyCommand': shlex.quote(ssh_proxy_command),
        })
    elif ssh_proxy_jump is not None:
        # Convert ProxyJump to an implicit ProxyCommand, mirroring OpenSSH's
        # behavior. This allows us to inject -E <log_file> because otherwise
        # OpenSSH does not pass the log file to the derived ProxyCommand and
        # we could only log it to stderr (with -v), which can be noisy.
        # See: https://github.com/openssh/openssh-portable/blob/a6f8f793d427a831be1b350741faa4f34066d55f/ssh.c#L1355-L1382 # pylint: disable=line-too-long
        derived_proxy_command = _proxyjump_to_proxycommand(
            ssh_proxy_jump, ssh_log_file)
        logger.debug(f'--- ProxyJump: {ssh_proxy_jump} -> '
                     f'ProxyCommand: {derived_proxy_command} ---')
        arg_dict.update({
            'ProxyCommand': shlex.quote(derived_proxy_command),
        })

    return ssh_key_option + [
        x for y in (['-o', f'{k}={v}']
                    for k, v in arg_dict.items()
                    if v is not None) for x in y
    ]


class SshMode(enum.Enum):
    """Enum for SSH mode."""
    # Do not allocating pseudo-tty to avoid user input corrupting outputs.
    NON_INTERACTIVE = 0
    # Allocate a pseudo-tty, quit the ssh session after the cmd finishes.
    # Be careful of this mode, as ctrl-c will be passed to remote process.
    INTERACTIVE = 1
    # Allocate a pseudo-tty and log into the ssh session.
    LOGIN = 2


class CommandRunner:
    """Runner for commands to be executed on the cluster."""

    def __init__(self, node: Tuple[Any, Any], **kwargs):
        del kwargs  # Unused.
        self.node = node

    @property
    def node_id(self) -> str:
        return '-'.join(str(x) for x in self.node)

    def _inline_command_quote_levels(self) -> int:
        """Number of shell-quote layers an inline command passes through."""
        # One for the remote login shell, one for the local shell.
        return 2

    def inline_command_size(self, command: str) -> int:
        """Bytes an inlined ``command`` occupies in what this runner sends.

        Runners transmit inline commands differently, so the byte count that
        matters differs too -- see KubernetesCommandRunner for a transport where
        it is not a shell-quoted length at all.
        """
        for _ in range(self._inline_command_quote_levels()):
            command = shlex.quote(command)
        return len(command)

    def max_inline_command_length(self) -> int:
        """Largest inline command, in ``inline_command_size`` bytes, to send.

        Above this the caller should write the script to a file and rsync it
        instead of inlining it into the command.
        """
        return MAX_INLINE_COMMAND_LENGTH

    def is_command_length_over_limit(self, command: str) -> bool:
        """Whether inlining ``command`` exceeds what this runner can send."""
        limit = self.max_inline_command_length()
        return self.inline_command_size(command) > limit

    def get_remote_home_dir(self, timeout: Optional[int] = None) -> str:
        # Use pattern matching to extract home directory.
        # Some container images print MOTD when login shells start, which can
        # contaminate command output. We use a unique pattern to extract the
        # actual home directory reliably.
        #
        # `timeout` matters because this runs a remote command *before* an
        # rsync's own deadline would otherwise start: a wedged transport here
        # would hang the caller forever even though the rsync is bounded.
        rc, output, stderr = self.run('echo "SKYPILOT_HOME_DIR: $(echo ~)"',
                                      require_outputs=True,
                                      separate_stderr=True,
                                      stream_logs=False,
                                      timeout=timeout)
        if rc != 0:
            raise ValueError('Failed to get remote home directory: '
                             f'{output + stderr}')

        # Extract home directory using pattern matching
        home_dir_match = _HOME_DIR_PATTERN.search(output)
        if home_dir_match:
            remote_home_dir = home_dir_match.group(1)
        else:
            raise ValueError('Failed to find remote home directory identifier: '
                             f'{output + stderr}')
        return remote_home_dir

    def command_as_user(self, argv: List[str]) -> str:
        """Quote argv for this runner's execution identity."""
        return shlex.join(argv)

    def _get_command_to_run(
        self,
        cmd: Union[str, List[str]],
        process_stream: bool,
        separate_stderr: bool,
        skip_num_lines: int,
        source_bashrc: bool = False,
        use_login: bool = True,
        run_in_background: bool = False,
    ) -> str:
        """Returns the command to run."""
        if isinstance(cmd, list):
            cmd = ' '.join(cmd)

        # We need this to correctly run the cmd, and get the output.
        command = [
            '/bin/bash',
            '--login',
            '-c',
        ] if use_login else ['/bin/bash', '-c']
        if source_bashrc:
            command += [
                # Need this `-i` option to make sure `source ~/.bashrc` work.
                # Sourcing bashrc may take a few seconds causing overheads.
                # Guard on existence: ~/.bashrc may be absent (e.g. envs
                # without conda, which used to create it via `conda init`).
                # `source` of a missing file returns non-zero, which would
                # break this `&&` chain.
                '-i',
                shlex.quote(
                    f'true && ([ -f ~/.bashrc ] && source ~/.bashrc || true)'
                    f' && export OMP_NUM_THREADS=1 '
                    f'PYTHONWARNINGS=ignore && ({cmd})'),
            ]
        else:
            # Optimization: this reduces the time for connecting to the remote
            # cluster by 1 second.
            # sourcing ~/.bashrc is not required for internal executions
            command += [
                shlex.quote('true && export OMP_NUM_THREADS=1 '
                            f'PYTHONWARNINGS=ignore && ({cmd})')
            ]
        if run_in_background:
            command = ['nohup'] + command + [
                '>/dev/null',  # Detach stdout.
                '2>&1',  # Detach stderr.
                '</dev/null',  # Detach stdin.
                '&',  # Run in background.
            ]
        else:
            if not separate_stderr:
                command.append('2>&1')
        if not process_stream and skip_num_lines:
            assert not run_in_background, (
                'run_in_background and skip_num_lines cannot be used together')
            command += [
                # A hack to remove the following bash warnings (twice):
                #  bash: cannot set terminal process group
                #  bash: no job control in this shell
                f'| stdbuf -o0 tail -n +{skip_num_lines}',
                # This is required to make sure the executor of command can get
                # correct returncode, since linux pipe is used.
                '; exit ${PIPESTATUS[0]}'
            ]

        command_str = ' '.join(command)
        return command_str

    def get_remote_home_dir_with_retry(
        self,
        max_retry: int,
        get_remote_home_dir: Callable[..., str],
        deadline: Optional[float] = None,
    ) -> str:
        """Returns the remote home directory with retry.

        `get_remote_home_dir` is called with one argument: the timeout (or
        None) for that attempt.

        `deadline`, when set, is a `time.monotonic()` value bounding the whole
        lookup, retries and backoff included: each attempt gets only the
        budget that is left, and no new attempt starts once it is spent. This
        keeps a wedged transport from hanging here, and keeps the lookup from
        overshooting the caller's own deadline.
        """
        backoff = common_utils.Backoff(initial_backoff=1, max_backoff_factor=5)
        retries_left = max_retry
        assert retries_left > 0, f'max_retry {max_retry} must be positive.'
        while retries_left >= 0:
            attempt_timeout: Optional[int] = None
            if deadline is not None:
                # >=1s so we never pass 0, which would disable the timeout.
                attempt_timeout = max(1, int(deadline - time.monotonic()))
            try:
                return get_remote_home_dir(attempt_timeout)
            except Exception:  # pylint: disable=broad-except
                if retries_left == 0:
                    raise
                sleep_time = backoff.current_backoff()
                if (deadline is not None and
                        time.monotonic() + sleep_time >= deadline):
                    raise
                logger.warning(f'Failed to get remote home dir '
                               f'- retrying in {sleep_time} seconds.')
                retries_left -= 1
                time.sleep(sleep_time)

    def _rsync(
            self,
            source: str,
            target: str,
            node_destination: Optional[str],
            up: bool,
            rsh_option: Optional[str],
            # Advanced options.
            log_path: str = os.devnull,
            stream_logs: bool = True,
            max_retry: int = 1,
            prefix_command: Optional[str] = None,
            get_remote_home_dir: Callable[..., str] = lambda _=None: '~',
            timeout: Optional[int] = None,
            remote_rsync_command: Optional[str] = None) -> None:
        """Builds the rsync command."""
        # Build command.
        rsync_command = []
        if prefix_command is not None:
            rsync_command.append(prefix_command)
        rsync_command += ['rsync', RSYNC_DISPLAY_OPTION]
        rsync_command.append(RSYNC_NO_OWNER_NO_GROUP_OPTION)

        # --filter
        # The source is a local path, so we need to resolve it.
        resolved_source = pathlib.Path(source).expanduser().resolve()
        skyignore_path = resolved_source / constants.SKY_IGNORE_FILE
        filter_index = len(rsync_command)
        if skyignore_path.exists():
            rsync_command.append(RSYNC_FILTER_SKYIGNORE)
        else:
            rsync_command.append(RSYNC_FILTER_GITIGNORE)
            if up:
                # Build --exclude-from argument.
                if (resolved_source / GIT_EXCLUDE).exists():
                    # Ensure file exists; otherwise, rsync will error out.
                    #
                    # We shlex.quote() because the path may contain spaces:
                    #   'my dir/.git/info/exclude'
                    # Without quoting rsync fails.
                    rsync_command.append(
                        RSYNC_EXCLUDE_OPTION.format(
                            shlex.quote(str(resolved_source / GIT_EXCLUDE))))

        if rsh_option is not None:
            rsync_command.append(f'-e {shlex.quote(rsh_option)}')
        if remote_rsync_command is not None:
            rsync_command.append(
                f'--rsync-path={shlex.quote(remote_rsync_command)}')
        # Quoted because the command is run by a shell: a Kubernetes
        # destination includes the context name, which may contain shell
        # syntax.
        maybe_dest_prefix = ('' if node_destination is None else
                             f'{shlex.quote(node_destination)}:')

        # `timeout`, when set, bounds the total wall-clock time of the rsync
        # including all retries and backoff waits, rather than each individual
        # attempt. This guarantees the call returns within `timeout` seconds
        # even if a connection hangs, which matters for callers that rsync
        # across many clusters (e.g. the debug dump).
        #
        # The deadline starts HERE, before the `~` resolution below, because
        # that resolution runs its own remote command. If it started after,
        # a wedged remote-home lookup would hang unbounded and the rsync would
        # never reach its timer at all.
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        if up:
            resolved_target = target
            if node_destination is None:
                # Is a local rsync. Directly resolve the target.
                resolved_target = str(
                    pathlib.Path(target).expanduser().resolve())
            else:
                if target.startswith('~'):
                    remote_home_dir = self.get_remote_home_dir_with_retry(
                        max_retry=max_retry,
                        get_remote_home_dir=get_remote_home_dir,
                        deadline=deadline)
                    resolved_target = target.replace('~', remote_home_dir)
            full_source_str = str(resolved_source)
            if resolved_source.is_dir():
                full_source_str = os.path.join(full_source_str, '')
            # shlex.quote(), not repr(): for a path with a single quote and no
            # double quote repr() uses double quotes, inside which the shell
            # below still expands `$(...)`.
            rsync_command.extend([
                shlex.quote(full_source_str),
                f'{maybe_dest_prefix}{shlex.quote(resolved_target)}',
            ])
        else:
            resolved_source = source
            if node_destination is None:
                resolved_target = str(
                    pathlib.Path(target).expanduser().resolve())
                resolved_source = str(
                    pathlib.Path(source).expanduser().resolve())
            else:
                resolved_target = os.path.expanduser(target)
                if source.startswith('~'):
                    remote_home_dir = self.get_remote_home_dir_with_retry(
                        max_retry=max_retry,
                        get_remote_home_dir=get_remote_home_dir,
                        deadline=deadline)
                    resolved_source = source.replace('~', remote_home_dir)
            rsync_command.extend([
                f'{maybe_dest_prefix}{shlex.quote(resolved_source)}',
                shlex.quote(resolved_target),
            ])
        backoff = common_utils.Backoff(initial_backoff=5, max_backoff_factor=5)
        assert max_retry > 0, f'max_retry {max_retry} must be positive.'
        timed_out = False
        rsync_command[filter_index:filter_index] = _skyignore_rsync_filters(
            skyignore_path if up else None)
        command = ' '.join(rsync_command)
        logger.debug(f'Running rsync command: {command}')
        while max_retry >= 0:
            attempt_timeout: Optional[int] = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # The deadline is exhausted before this attempt could
                    # run. Set the outputs to reflect the timeout so the
                    # post-loop error handling has defined (and accurate)
                    # values.
                    timed_out = True
                    returncode = 255
                    stdout = ''
                    stderr = f'rsync timed out after {timeout} seconds.'
                    break
                # run_with_log expects an int; clamp to >=1 so we never pass
                # 0, which would disable the timeout.
                attempt_timeout = max(1, int(remaining))
            try:
                returncode, stdout, stderr = log_lib.run_with_log(
                    command,
                    log_path=log_path,
                    stream_logs=stream_logs,
                    shell=True,
                    require_outputs=True,
                    timeout=attempt_timeout)
            except subprocess.TimeoutExpired:
                # run_with_log already terminated the rsync process tree.
                # The attempt consumed the remaining budget, so the overall
                # deadline is exhausted; stop instead of retrying.
                timed_out = True
                returncode = 255
                stdout = ''
                stderr = f'rsync timed out after {timeout} seconds.'
                break
            if returncode == 0:
                break
            max_retry -= 1
            sleep_time = backoff.current_backoff()
            if deadline is not None:
                # Do not let the backoff wait push us past the deadline.
                new_remaining = deadline - time.monotonic()
                if new_remaining <= 0 or sleep_time >= new_remaining:
                    # The deadline will be exhausted by the time
                    # this backoff wait completed; early exit.
                    timed_out = True
                    returncode = 255
                    stdout = ''
                    stderr = f'rsync timed out after {timeout} seconds.'
                    break
            time.sleep(sleep_time)

        direction = 'up' if up else 'down'
        timeout_hint = (f'rsync timed out after {timeout} seconds. '
                        if timed_out else '')
        error_msg = (f'Failed to rsync {direction}: {source} -> {target}. '
                     f'{timeout_hint}'
                     'Ensure that the network is stable, then retry.')

        subprocess_utils.handle_returncode(returncode,
                                           command,
                                           error_msg,
                                           stderr=stdout + stderr,
                                           stream_logs=stream_logs)

    @timeline.event
    def run(
            self,
            cmd: Union[str, List[str]],
            *,
            require_outputs: bool = False,
            # Advanced options.
            log_path: str = os.devnull,
            # If False, do not redirect stdout/stderr to optimize performance.
            process_stream: bool = True,
            stream_logs: bool = True,
            ssh_mode: SshMode = SshMode.NON_INTERACTIVE,
            separate_stderr: bool = False,
            connect_timeout: Optional[int] = None,
            source_bashrc: bool = False,
            skip_num_lines: int = 0,
            run_in_background: bool = False,
            timeout: Optional[int] = None,
            **kwargs) -> Union[int, Tuple[int, str, str]]:
        """Runs the command on the cluster.

        Args:
            cmd: The command to run.
            require_outputs: Whether to return the stdout/stderr of the command.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            ssh_mode: The mode to use for ssh.
                See SSHMode for more details.
            separate_stderr: Whether to separate stderr from stdout.
            connect_timeout: timeout in seconds for the ssh connection.
            source_bashrc: Whether to source the ~/.bashrc before running the
                command.
            skip_num_lines: The number of lines to skip at the beginning of the
                output. This is used when the output is not processed by
                SkyPilot but we still want to get rid of some warning messages,
                such as SSH warnings.
            run_in_background: Whether to run the command in the background.
            timeout: Optional wall-clock timeout in seconds for the command. On
                expiry the process tree is terminated and
                `TIMEOUT_RETURNCODE` is returned instead of raising. None means
                no timeout (default).

        Returns:
            returncode
            or
            A tuple of (returncode, stdout, stderr).
        """
        raise NotImplementedError

    def run_driver(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        """Runs the command for executing the job driver on the cluster.

        On most clouds, this is equivalent to run(). For Slurm with containers,
        this runs on the host because the driver itself uses srun internally to
        launch work in containers and running srun inside srun has lots of
        complications.

        Args:
            cmd: The command to run.
            **kwargs: Additional arguments passed to run().

        Returns:
            returncode
            or
            A tuple of (returncode, stdout, stderr).
        """
        return self.run(cmd, **kwargs)

    def run_setup(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        """Runs the setup command on the cluster.

        On most clouds, this is equivalent to run(). For Slurm with containers,
        this runs on BOTH the host AND inside the container to ensure the
        environment is consistent across both.

        Args:
            cmd: The command to run.
            **kwargs: Additional arguments passed to run().

        Returns:
            returncode
            or
            A tuple of (returncode, stdout, stderr).
        """
        return self.run(cmd, **kwargs)

    @timeline.event
    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        # Advanced options.
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        """Uses 'rsync' to sync 'source' to 'target'.

        Args:
            source: The source path.
            target: The target path.
            up: The direction of the sync, True for local to cluster, False
              for cluster to local.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            max_retry: The maximum number of retries for the rsync command.
              This value should be non-negative.
            timeout: Optional total timeout in seconds for the rsync, including
              all retries and backoff waits. If exceeded, the rsync is
              terminated and treated as a failure. None means no timeout
              (default).

        Raises:
            exceptions.CommandError: rsync command failed.
        """
        raise NotImplementedError

    def rsync_driver(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        """Rsync files related to the job driver execution.

        Transfers files related to job orchestration (scripts, logs, etc.).
        On most clouds, this is equivalent to rsync(). For Slurm with
        containers, this syncs to/from the host because the driver
        runs there.

        Args:
            source: The source path.
            target: The target path.
            up: True for local to cluster, False for cluster to local.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            max_retry: Maximum retry attempts.
            timeout: Optional total timeout in seconds for the rsync, including
              all retries and backoff waits. None means no timeout (default).

        Raises:
            exceptions.CommandError: rsync command failed.
        """
        return self.rsync(source,
                          target,
                          up=up,
                          log_path=log_path,
                          stream_logs=stream_logs,
                          max_retry=max_retry,
                          timeout=timeout)

    def rsync_setup(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        """Rsync files for setting up the SkyPilot runtime on the cluster.

        Transfers setup files (dependencies, configs, etc.). On most clouds,
        this is equivalent to rsync(). For Slurm with containers, this syncs
        to BOTH the host AND inside the container.

        Args:
            source: The source path.
            target: The target path.
            up: True for local to cluster, False for cluster to local.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            max_retry: Maximum retry attempts.
            timeout: Optional total timeout in seconds for the rsync, including
              all retries and backoff waits. None means no timeout (default).

        Raises:
            exceptions.CommandError: rsync command failed.
        """
        return self.rsync(source,
                          target,
                          up=up,
                          log_path=log_path,
                          stream_logs=stream_logs,
                          max_retry=max_retry,
                          timeout=timeout)

    @classmethod
    def make_runner_list(
        cls: Type['CommandRunner'],
        node_list: Iterable[Any],
        **kwargs,
    ) -> List['CommandRunner']:
        """Helper function for creating runners with the same credentials"""
        return [cls(node, **kwargs) for node in node_list]

    def check_connection(self) -> bool:
        """Check if the connection to the remote machine is successful."""
        returncode = self.run('true', connect_timeout=5, stream_logs=False)
        return returncode == 0

    def close_cached_connection(self) -> None:
        """Close the cached connection to the remote machine."""
        pass

    def port_forward_command(
            self,
            port_forward: List[Tuple[int, int]],
            connect_timeout: int = 1,
            ssh_mode: SshMode = SshMode.INTERACTIVE) -> List[str]:
        """Command for forwarding ports from localhost to the remote machine.

        Args:
            port_forward: A list of ports to forward from the localhost to the
                remote host.
            connect_timeout: The timeout for the connection.
            ssh_mode: The mode to use for ssh.
                See SSHMode for more details.
        """
        raise NotImplementedError

    @timeline.event
    def git_clone(
        self,
        target_dir: str,
        *,
        # Advanced options.
        log_path: str = os.devnull,
        stream_logs: bool = True,
        connect_timeout: Optional[int] = None,
        max_retry: int = 1,
        envs_and_secrets: Optional[Dict[str, str]] = None,
    ) -> None:
        """Clones a Git repository on the remote machine using git_clone.sh.

        Note: Git environment variables (GIT_URL, GIT_BRANCH, GIT_TOKEN, etc.)
        must be set before calling this function.

        Args:
            target_dir: Target directory where the repository will be cloned.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            connect_timeout: timeout in seconds for the connection.
            max_retry: The maximum number of retries for the rsync command.
              This value should be non-negative.
            envs_and_secrets: Environment variables and secrets to be set
              before running the script.
        Raises:
            exceptions.CommandError: git clone command failed.
        """
        # Find the git_clone.sh script path
        git_clone_script_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), 'git_clone.sh')

        if not os.path.exists(git_clone_script_path):
            error_msg = f'git_clone.sh {git_clone_script_path} not found'
            logger.error(error_msg)
            raise exceptions.CommandError(1, '', error_msg, None)

        # Remote script path (use a unique name to avoid conflicts)
        script_hash = hashlib.md5(f'{self.node_id}_{target_dir}'.encode(),
                                  usedforsecurity=False).hexdigest()[:8]
        remote_script_path = f'/tmp/sky_git_clone_{script_hash}.sh'

        # Step 1: Transfer the script to remote machine using rsync
        logger.debug(
            f'Transferring git_clone.sh to {self.node_id}:{remote_script_path}')
        self.rsync(
            source=git_clone_script_path,
            target=remote_script_path,
            up=True,
            log_path=log_path,
            stream_logs=False  # Don't spam logs for script transfer
        )

        # Step 2: Execute the script on remote machine
        if target_dir.startswith('~'):
            remote_home_dir = self.get_remote_home_dir_with_retry(
                max_retry=max_retry,
                get_remote_home_dir=self.get_remote_home_dir)
            target_dir = target_dir.replace('~', remote_home_dir)
        quoted_target_dir = shlex.quote(target_dir)
        quoted_script_path = shlex.quote(remote_script_path)
        cmd = ''
        log_cmd = ''
        if envs_and_secrets:
            for key, value in envs_and_secrets.items():
                value = shlex.quote(value)
                cmd += f'export {key}={value} && '
                if (key == git_utils.GIT_TOKEN_ENV_VAR or
                        key == git_utils.GIT_SSH_KEY_ENV_VAR):
                    log_cmd += f'export {key}=******** && '
                else:
                    log_cmd += f'export {key}={value} && '
        exec_cmd = (f'bash {quoted_script_path} {quoted_target_dir} '
                    f'&& rm -f {quoted_script_path}')
        cmd += exec_cmd
        log_cmd += exec_cmd

        logger.debug(f'Running git clone script on {self.node_id}: {log_cmd}')

        backoff = common_utils.Backoff(initial_backoff=5, max_backoff_factor=5)
        assert max_retry > 0, f'max_retry {max_retry} must be positive.'
        while max_retry >= 0:
            returncode = self.run(cmd,
                                  log_path=log_path,
                                  stream_logs=stream_logs,
                                  connect_timeout=connect_timeout,
                                  require_outputs=False)
            if returncode == 0:
                break
            max_retry -= 1
            time.sleep(backoff.current_backoff())

        if returncode != 0:
            error_msg = f'Git clone failed on {self.node_id}: {target_dir}'
            logger.error(error_msg)
            raise exceptions.CommandError(returncode, log_cmd, error_msg, None)


class SSHCommandRunner(CommandRunner):
    """Runner for SSH commands."""

    def __init__(
        self,
        node: Tuple[str, int],
        ssh_user: str,
        ssh_private_key: Optional[str],
        ssh_control_name: Optional[str] = DEFAULT_SSH_CONTROL_NAME,
        ssh_proxy_command: Optional[str] = None,
        ssh_proxy_jump: Optional[str] = None,
        docker_user: Optional[str] = None,
        disable_control_master: Optional[bool] = False,
        port_forward_execute_remote_command: Optional[bool] = False,
        enable_interactive_auth: bool = False,
        disable_identities_only: bool = False,
        ssh_control_path: Optional[str] = None,
    ):
        """Initialize SSHCommandRunner.

        Example Usage:
            runner = SSHCommandRunner((ip, port), ssh_user, ssh_private_key)
            runner.run('ls -l', mode=SshMode.NON_INTERACTIVE)
            runner.rsync(source, target, up=True)

        Args:
            node: (ip, port) The IP address and port of the remote machine.
            ssh_private_key: The path to the private key to use for ssh.
            ssh_user: The user to use for ssh.
            ssh_control_name: The files name of the ssh_control to use. This is
                used to avoid confliction between clusters for creating ssh
                control files. It can simply be the cluster_name or any name
                that can distinguish between clusters.
            ssh_proxy_command: Optional, the value to pass to '-o
                ProxyCommand'. Useful for communicating with clusters without
                public IPs using a "jump server".
            ssh_proxy_jump: Optional, the value to pass to '-o ProxyJump' flag.
                Similar to ssh_proxy_command, but more modern.
            port: The port to use for ssh.
            docker_user: The docker user to use for ssh. If specified, the
                command will be run inside a docker container which have a ssh
                server running at port sky.skylet.constants.DEFAULT_DOCKER_PORT
            disable_control_master: bool; specifies either or not the ssh
                command will utilize ControlMaster. We currently disable
                it for k8s instance.
            port_forward_execute_remote_command: bool; specifies whether to
                add -N to the port forwarding command. This is useful if you
                want to run a command on the remote machine to make sure the
                SSH tunnel is established.
            disable_identities_only: If True, do not set IdentitiesOnly=yes.
                This allows SSH to use keys from ssh-agent and default key
                locations in addition to any explicitly specified key.
            ssh_control_path: A user-managed ControlPath to reuse instead
                of SkyPilot's own; see ssh_options_list.
        """
        super().__init__(node)
        ip, port = node
        self.ssh_private_key = ssh_private_key
        self.ssh_control_name = (
            None if ssh_control_name is None else hashlib.md5(
                ssh_control_name.encode(),
                usedforsecurity=False).hexdigest()[:_HASH_MAX_LENGTH])
        self._ssh_proxy_command = ssh_proxy_command
        self._ssh_proxy_jump = ssh_proxy_jump
        self.disable_control_master = (
            disable_control_master or
            control_master_utils.should_disable_control_master())
        self.disable_identities_only = disable_identities_only
        self.ssh_control_path = ssh_control_path
        # Ensure SSH key is available. For SkyPilot-managed keys, create from
        # database. For external keys (e.g., Slurm clusters), verify existence.
        if ssh_private_key is not None and _is_skypilot_managed_key(
                ssh_private_key):
            auth_utils.create_ssh_key_files_from_db(ssh_private_key)
        elif ssh_private_key is not None:
            # Externally managed key - just verify it exists
            expanded_key_path = os.path.expanduser(ssh_private_key)
            if not os.path.exists(expanded_key_path):
                raise FileNotFoundError(
                    f'SSH private key not found: {expanded_key_path}')
        if docker_user is not None:
            validate_username_is_shell_safe(docker_user, 'docker user')
            assert port is None or port == 22, (
                f'port must be None or 22 for docker_user, got {port}.')
            # When connecting via docker, the outer SSH hop points to the
            # container's sshd (localhost). Preserve the user proxy for the
            # inner hop that reaches the host VM, and clear the outer proxy to
            # avoid forwarding localhost through the jump host.
            inner_proxy_command = ssh_proxy_command
            inner_proxy_port = port or 22
            self._ssh_proxy_command = None
            self.ip = 'localhost'
            self.ssh_user = docker_user
            self.port = constants.DEFAULT_DOCKER_PORT
            if inner_proxy_command is not None:
                # Replace %h/%p placeholders with actual host values, since the
                # final destination from the perspective of the user proxy is
                # the host VM (ip, inner_proxy_port).
                inner_proxy_command = inner_proxy_command.replace('%h', ip)
                inner_proxy_command = inner_proxy_command.replace(
                    '%p', str(inner_proxy_port))
            self._docker_ssh_proxy_command = lambda ssh: ' '.join(
                ssh + ssh_options_list(
                    ssh_private_key,
                    None,
                    ssh_proxy_command=inner_proxy_command,
                    port=inner_proxy_port,
                    disable_control_master=self.disable_control_master,
                    disable_identities_only=self.disable_identities_only) +
                ['-W', '%h:%p', f'{ssh_user}@{ip}'])
        else:
            self.ip = ip
            self.ssh_user = ssh_user
            self.port = port
            self._docker_ssh_proxy_command = None
        self.port_forward_execute_remote_command = (
            port_forward_execute_remote_command)
        self.enable_interactive_auth = enable_interactive_auth

    def port_forward_command(
            self,
            port_forward: List[Tuple[int, int]],
            connect_timeout: int = 1,
            ssh_mode: SshMode = SshMode.INTERACTIVE) -> List[str]:
        """Command for forwarding ports from localhost to the remote machine.

        Args:
            port_forward: A list of ports to forward from the local port to the
                remote port.
            connect_timeout: The timeout for the ssh connection.
            ssh_mode: The mode to use for ssh.
                See SSHMode for more details.

        Returns:
            The command for forwarding ports from localhost to the remote
            machine.
        """
        return self.ssh_base_command(ssh_mode=ssh_mode,
                                     port_forward=port_forward,
                                     connect_timeout=connect_timeout)

    def ssh_base_command(self,
                         *,
                         ssh_mode: SshMode,
                         port_forward: Optional[List[Tuple[int, int]]],
                         connect_timeout: Optional[int],
                         ssh_log_file: Optional[str] = None) -> List[str]:
        ssh = ['ssh']
        if ssh_log_file is not None:
            # -E is needed to capture debug logs from the ControlMaster process
            # which is forked from the main ssh process.
            # However, this does not work out of the box with ProxyJump,
            # since the -E flag is not passed to the ssh proxy subprocess.
            # For that we have to do some extra work in ssh_options_list.
            ssh += ['-E', ssh_log_file]
            if env_options.Options.SHOW_DEBUG_INFO.get():
                ssh += ['-v']
        if ssh_mode == SshMode.NON_INTERACTIVE:
            # Disable pseudo-terminal allocation. Otherwise, the output of
            # ssh will be corrupted by the user's input.
            ssh += ['-T']
        else:
            # Force pseudo-terminal allocation for interactive/login mode.
            ssh += ['-tt']
        if port_forward is not None:
            for local, remote in port_forward:
                logger.debug(
                    f'Forwarding local port {local} to remote port {remote}.')
                if self.port_forward_execute_remote_command:
                    ssh += ['-L']
                else:
                    ssh += ['-NL']
                ssh += [f'{local}:localhost:{remote}']
        if self._docker_ssh_proxy_command is not None:
            docker_ssh_proxy_command = self._docker_ssh_proxy_command(ssh)
        else:
            docker_ssh_proxy_command = None
        return ssh + ssh_options_list(
            self.ssh_private_key,
            self.ssh_control_name,
            ssh_proxy_command=self._ssh_proxy_command,
            ssh_proxy_jump=self._ssh_proxy_jump,
            docker_ssh_proxy_command=docker_ssh_proxy_command,
            port=self.port,
            connect_timeout=connect_timeout,
            disable_control_master=self.disable_control_master,
            ssh_log_file=ssh_log_file,
            disable_identities_only=self.disable_identities_only,
            ssh_control_path=self.ssh_control_path,
        ) + [f'{self.ssh_user}@{self.ip}']

    def _retry_with_interactive_auth(
            self,
            session_id: str,
            command: List[str],
            log_path: str,
            require_outputs: bool,
            process_stream: bool,
            stream_logs: bool,
            executable: str,
            timeout: Optional[int] = None,
            **kwargs) -> Union[int, Tuple[int, str, str], Tuple[int, int]]:
        """Retries command with interactive auth.

        This handles SSH connections requiring keyboard-interactive
        authentication (e.g., 2FA) by using a PTY for auth prompts and
        establishing a persistent ControlMaster socket (if enabled) that
        other SSH sessions can reuse without re-authenticating.

        The PTY is bridged to a websocket connection that allows the client
        to handle interactive authentication. Command output flows through
        normal stdout/stderr pipes, which gets printed to log_path.

        See ssh_options_list for when ControlMaster is not enabled.
        """
        with _INTERACTIVE_AUTH_LOCK:
            extra_options = [
                # Override ControlPersist to reduce frequency of manual user
                # intervention. The default from ssh_options_list is only 5m.
                #
                # NOTE: When used with ProxyJump, the connection can die
                # earlier than expected, so it is recommended to also enable
                # ControlMaster on the jump host's SSH config. It is hard to
                # tell why exactly, because enabling -v makes this problem
                # disappear for some reasons.
                '-o',
                'ControlPersist=1d',
            ]
            if self._ssh_proxy_jump is not None:
                logger.warning(
                    f'{colorama.Fore.YELLOW}When using ProxyJump, it is '
                    'recommended to also enable ControlMaster on the '
                    'jump host\'s SSH config to keep the authenticated '
                    f'connection alive for longer.{colorama.Fore.RESET}')
            command = command[:1] + extra_options + command[1:]

            # Create PTY for SSH. PTY slave for stdin from user, PTY master
            # for password/auth prompts from SSH.
            pty_m_fd, pty_s_fd = pty.openpty()

            # Create Unix socket to pass PTY master fd to websocket handler
            fd_socket_path = interactive_utils.get_pty_socket_path(session_id)
            if os.path.exists(fd_socket_path):
                os.unlink(fd_socket_path)
            fd_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            fd_server.bind(fd_socket_path)
            fd_server.listen(1)
            fd_server.settimeout(60)

            # Signal client to initiate websocket for interactive auth
            interactive_signal = f'<sky-interactive session="{session_id}"/>'
            print(interactive_signal, flush=True)

            def handle_unix_socket_connection():
                """Background thread to handle Unix socket connection."""
                conn = None
                try:
                    # Wait for websocket handler to connect.
                    conn, _ = fd_server.accept()
                    # Send PTY master fd through Unix socket.
                    interactive_utils.send_fd(conn, pty_m_fd)
                    # We don't need to block here to wait for the websocket
                    # handler, as SSH will continue by itself once auth
                    # is complete.
                except socket.timeout:
                    logger.debug(
                        'Timeout waiting for interactive auth connection')
                except Exception as e:  # pylint: disable=broad-except
                    logger.error(f'Error in Unix socket connection: '
                                 f'{common_utils.format_exception(e)}')
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:  # pylint: disable=broad-except
                            pass
                    try:
                        os.close(pty_m_fd)
                    except Exception:  # pylint: disable=broad-except
                        pass

            unix_sock_thread = threading.Thread(
                target=handle_unix_socket_connection, daemon=True)
            unix_sock_thread.start()

            try:

                def setup_pty_session():
                    # Set PTY as controlling terminal so SSH can access /dev/tty
                    # for keyboard-interactive auth. Without this:
                    # "can't open /dev/tty: Device not configured"
                    fcntl.ioctl(pty_s_fd, termios.TIOCSCTTY, 0)
                    # Ignore SIGHUP so ControlMaster survives when PTY closes.
                    signal.signal(signal.SIGHUP, signal.SIG_IGN)
                    # Ignore SIGTERM so ControlMaster survives subprocess_daemon
                    # killing the process group.
                    if self._ssh_proxy_jump is not None:
                        signal.signal(signal.SIGTERM, signal.SIG_IGN)

                return log_lib.run_with_log(' '.join(command),
                                            log_path,
                                            require_outputs=require_outputs,
                                            stream_logs=stream_logs,
                                            process_stream=process_stream,
                                            shell=True,
                                            executable=executable,
                                            preexec_fn=setup_pty_session,
                                            timeout=timeout,
                                            **kwargs)
            except Exception as e:
                raise RuntimeError(f'Exception in setup: {e}') from e
            finally:
                # Clean up PTY fds and sockets.
                fd_server.close()
                if os.path.exists(fd_socket_path):
                    os.unlink(fd_socket_path)
                # Note: pty_m_fd is closed by handle_unix_socket_connection.
                # Do NOT close it here - the FD number may have been reused.
                os.close(pty_s_fd)

    def close_cached_connection(self) -> None:
        """Close the cached connection to the remote machine.

        This is useful when we need to make the permission update effective of a
        ssh user, e.g. usermod -aG docker $USER.
        """
        if self.ssh_control_name is not None:
            control_path = _ssh_control_path(self.ssh_control_name)
            if control_path is not None:
                # Suppress the `Exit request sent.` output for this command
                # which would interrupt the CLI spinner.
                cmd = (f'ssh -O exit -S {control_path}/%C '
                       f'{self.ssh_user}@{self.ip} > /dev/null 2>&1')
                logger.debug(f'Closing cached connection {control_path!r} with '
                             f'cmd: {cmd}')
                log_lib.run_with_log(cmd,
                                     log_path=os.devnull,
                                     require_outputs=False,
                                     stream_logs=False,
                                     process_stream=False,
                                     shell=True)

    @timeline.event
    @context_utils.cancellation_guard
    def run(
            self,
            cmd: Union[str, List[str]],
            *,
            require_outputs: bool = False,
            port_forward: Optional[List[Tuple[int, int]]] = None,
            # Advanced options.
            log_path: str = os.devnull,
            # If False, do not redirect stdout/stderr to optimize performance.
            process_stream: bool = True,
            stream_logs: bool = True,
            ssh_mode: SshMode = SshMode.NON_INTERACTIVE,
            separate_stderr: bool = False,
            connect_timeout: Optional[int] = None,
            source_bashrc: bool = False,
            skip_num_lines: int = 0,
            run_in_background: bool = False,
            timeout: Optional[int] = None,
            **kwargs) -> Union[int, Tuple[int, str, str]]:
        """Uses 'ssh' to run 'cmd' on a node with ip.

        Args:
            cmd: The command to run.
            port_forward: A list of ports to forward from the localhost to the
            remote host.

            Advanced options:

            require_outputs: Whether to return the stdout/stderr of the command.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            check: Check the success of the command.
            ssh_mode: The mode to use for ssh.
                See SSHMode for more details.
            separate_stderr: Whether to separate stderr from stdout.
            connect_timeout: timeout in seconds for the ssh connection.
            source_bashrc: Whether to source the bashrc before running the
                command.
            skip_num_lines: The number of lines to skip at the beginning of the
                output. This is used when the output is not processed by
                SkyPilot but we still want to get rid of some warning messages,
                such as SSH warnings.
            run_in_background: Whether to run the command in the background.

        Returns:
            returncode
            or
            A tuple of (returncode, stdout, stderr).
        """
        if self.enable_interactive_auth:
            fd, ssh_log_file = tempfile.mkstemp(prefix='sky_ssh_',
                                                suffix='.log')
            os.close(fd)
        else:
            ssh_log_file = None

        base_ssh_command = self.ssh_base_command(
            ssh_mode=ssh_mode,
            port_forward=port_forward,
            connect_timeout=connect_timeout,
            ssh_log_file=ssh_log_file)

        if ssh_mode == SshMode.LOGIN:
            assert isinstance(cmd, list), 'cmd must be a list for login mode.'
            command = base_ssh_command + cmd
            proc = subprocess_utils.run(command, shell=False, check=False)
            return proc.returncode, '', ''

        command_str = self._get_command_to_run(
            cmd,
            process_stream,
            separate_stderr,
            skip_num_lines=skip_num_lines,
            source_bashrc=source_bashrc,
            run_in_background=run_in_background)
        command = base_ssh_command + [shlex.quote(command_str)]

        log_dir = os.path.expanduser(os.path.dirname(log_path))
        os.makedirs(log_dir, exist_ok=True)

        executable = None
        if not process_stream:
            if stream_logs:
                command += [
                    f'| tee {log_path}',
                    # This also requires the executor to be '/bin/bash' instead
                    # of the default '/bin/sh'.
                    '; exit ${PIPESTATUS[0]}'
                ]
            else:
                command += [f'> {log_path}']
            executable = '/bin/bash'

        try:
            try:
                result = log_lib.run_with_log(' '.join(command),
                                              log_path,
                                              require_outputs=require_outputs,
                                              stream_logs=stream_logs,
                                              process_stream=process_stream,
                                              shell=True,
                                              executable=executable,
                                              timeout=timeout,
                                              **kwargs)
            except subprocess.TimeoutExpired:
                assert timeout is not None
                return _timed_out_result(cmd, timeout, require_outputs)
            if not self.enable_interactive_auth:
                return result

            if require_outputs:
                returncode, _, _ = result
            else:
                returncode = result

            if returncode != 255:
                return result

            # Check SSH verbose log file for auth failure patterns.
            # This is more reliable than checking stderr, which may be empty
            # when ControlMaster or ProxyJump is used.
            has_auth_failure = False
            ssh_log_content = ''
            if ssh_log_file is not None:
                try:
                    with open(ssh_log_file, 'r', encoding='utf-8') as f:
                        ssh_log_content = f.read()
                    has_auth_failure = any(
                        pattern in ssh_log_content
                        for pattern in _SSH_AUTH_FAILURE_PATTERNS)
                except OSError:
                    # Fall back to retrying with interactive auth to be safe.
                    has_auth_failure = True

            if not has_auth_failure:
                # No auth failure detected; don't attempt interactive auth.
                if require_outputs:
                    returncode, stdout, stderr = result
                    return returncode, stdout, stderr + '\n' + ssh_log_content
                return result

            session_id = str(uuid.uuid4())
            try:
                return self._retry_with_interactive_auth(session_id,
                                                         command,
                                                         log_path,
                                                         require_outputs,
                                                         process_stream,
                                                         stream_logs,
                                                         executable,
                                                         timeout=timeout,
                                                         **kwargs)
            except subprocess.TimeoutExpired:
                assert timeout is not None
                return _timed_out_result(cmd, timeout, require_outputs)
        finally:
            # Clean up the SSH verbose log file.
            if ssh_log_file is not None:
                try:
                    os.unlink(ssh_log_file)
                except OSError:
                    pass

    @timeline.event
    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        # Advanced options.
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        get_remote_home_dir: Callable[..., str] = lambda _=None: '~',
        timeout: Optional[int] = None,
        remote_rsync_command: Optional[str] = None,
    ) -> None:
        """Uses 'rsync' to sync 'source' to 'target'.

        Args:
            source: The source path.
            target: The target path.
            up: The direction of the sync, True for local to cluster, False
              for cluster to local.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            max_retry: The maximum number of retries for the rsync command.
              This value should be non-negative.
            get_remote_home_dir: A callable that returns the remote home
              directory. It is called with one argument, the timeout (or
              None) for that lookup. Defaults to '~'.
            timeout: Optional total timeout in seconds for the rsync, including
              all retries and backoff waits. None means no timeout (default).
            remote_rsync_command: Command used to start rsync on the remote.

        Raises:
            exceptions.CommandError: rsync command failed.
        """
        if self._docker_ssh_proxy_command is not None:
            docker_ssh_proxy_command = self._docker_ssh_proxy_command(['ssh'])
        else:
            docker_ssh_proxy_command = None
        ssh_options = ' '.join(
            ssh_options_list(
                self.ssh_private_key,
                self.ssh_control_name,
                ssh_proxy_command=self._ssh_proxy_command,
                ssh_proxy_jump=self._ssh_proxy_jump,
                docker_ssh_proxy_command=docker_ssh_proxy_command,
                port=self.port,
                disable_control_master=self.disable_control_master,
                disable_identities_only=self.disable_identities_only,
                ssh_control_path=self.ssh_control_path))
        rsh_option = f'ssh {ssh_options}'
        self._rsync(source,
                    target,
                    node_destination=f'{self.ssh_user}@{self.ip}',
                    up=up,
                    rsh_option=rsh_option,
                    log_path=log_path,
                    stream_logs=stream_logs,
                    max_retry=max_retry,
                    get_remote_home_dir=get_remote_home_dir,
                    timeout=timeout,
                    remote_rsync_command=remote_rsync_command)


class KubernetesCommandRunner(CommandRunner):
    """Runner for Kubernetes commands."""

    _MAX_RETRIES_FOR_RSYNC = 3

    def __init__(
        self,
        node: Tuple[Tuple[str, Optional[str]], str],
        deployment: Optional[str] = None,
        container: Optional[str] = None,
        **kwargs,
    ):
        """Initialize KubernetesCommandRunner.

        Example Usage:
            runner = KubernetesCommandRunner((namespace, context), pod_name))
            runner.run('ls -l')
            runner.rsync(source, target, up=True)

        Args:
            node: The namespace and pod_name of the remote machine.
            deployment: If set, run commands against `deployment/<deployment>`
                instead of `pod/<pod_name>`.
            container: If set, run commands inside the given container name via
                `kubectl exec -c <container>`. This is recommended for
                multi-container pods (e.g., when sidecars are injected) to
                ensure commands target the primary workload container (such as
                `ray-node`).
        """
        del kwargs
        super().__init__(node)
        (self.namespace, self.context), self.pod_name = node
        self.deployment = deployment
        self.container = container

    @property
    def node_id(self) -> str:
        return f'{self.context}-{self.namespace}-{self.pod_name}'

    @property
    def kube_identifier(self) -> str:
        if self.deployment is not None:
            return f'deployment/{self.deployment}'
        else:
            return f'pod/{self.pod_name}'

    def inline_command_size(self, command: str) -> int:
        """Bytes the command occupies in the ``kubectl exec`` request URL.

        `kubectl exec` passes the command as repeated `command=` query
        parameters, so an inlined script travels in the request URI and is
        percent-encoded on the way -- which inflates a shell script by roughly
        2x. Measuring shell-quoted bytes here would understate the request by
        about that factor.
        """
        # Only one quote layer survives to kubectl's argv: the outer one this
        # runner adds is consumed by the local shell.
        return len(urllib.parse.quote(shlex.quote(command), safe=''))

    def max_inline_command_length(self) -> int:
        # Unlike a shell transport, the ceiling here belongs to whatever proxy
        # fronts the Kubernetes API, not to the OS. Cloudflare-fronted endpoints
        # (e.g. CoreWeave CKS) begin rejecting around 64 KB of URL, and
        # nginx-ingress defaults to about the same for request line plus
        # headers. Half of that leaves room for the path, the remaining query
        # parameters and the headers.
        default = 32 * 1024
        # An SSH node pool runs through this runner too, but is configured
        # under its own cloud and without the `ssh-` prefix on its name.
        context, cloud_str = infra_utils.get_cleaned_context_and_cloud_str(
            self.context)
        limit = skypilot_config.get_effective_region_config(
            cloud=cloud_str,
            region=context,
            keys=('max_inline_command_length',),
            default_value=default)
        return limit

    def port_forward_command(
            self,
            port_forward: List[Tuple[int, int]],
            connect_timeout: int = 1,
            ssh_mode: SshMode = SshMode.INTERACTIVE) -> List[str]:
        """Command for forwarding ports from localhost to the remote machine.

        Args:
            port_forward: A list of ports to forward from the local port to the
                remote port. Currently, only one port is supported, i.e. the
                list should have only one element.
            connect_timeout: The timeout for the ssh connection.
            ssh_mode: The mode to use for ssh.
                See SSHMode for more details.
        """
        del ssh_mode  # unused
        assert port_forward and len(port_forward) == 1, (
            'Only one port is supported for Kubernetes port-forward.')
        kubectl_args = [
            '--pod-running-timeout', f'{connect_timeout}s', '-n', self.namespace
        ]
        # The same logic to either set `--context` to the k8s context where
        # the sky cluster is hosted, or `--kubeconfig` to /dev/null for
        # in-cluster k8s is used below in the `run()` method.
        if self.context:
            kubectl_args += ['--context', self.context]
        # If context is none, it means the cluster is hosted on in-cluster k8s.
        # In this case, we need to set KUBECONFIG to /dev/null to avoid looking
        # for the cluster in whatever active context is set in the kubeconfig.
        else:
            kubectl_args += ['--kubeconfig', '/dev/null']
        local_port, remote_port = port_forward[0]
        local_port_str = f'{local_port}' if local_port is not None else ''

        kubectl_cmd = [
            'kubectl',
            *kubectl_args,
            'port-forward',
            self.kube_identifier,
            f'{local_port_str}:{remote_port}',
        ]
        return kubectl_cmd

    @timeline.event
    @context_utils.cancellation_guard
    def run(
            self,
            cmd: Union[str, List[str]],
            *,
            port_forward: Optional[List[int]] = None,
            require_outputs: bool = False,
            # Advanced options.
            log_path: str = os.devnull,
            # If False, do not redirect stdout/stderr to optimize performance.
            process_stream: bool = True,
            stream_logs: bool = True,
            ssh_mode: SshMode = SshMode.NON_INTERACTIVE,
            separate_stderr: bool = False,
            connect_timeout: Optional[int] = None,
            source_bashrc: bool = False,
            skip_num_lines: int = 0,
            run_in_background: bool = False,
            timeout: Optional[int] = None,
            **kwargs) -> Union[int, Tuple[int, str, str]]:
        """Uses 'kubectl exec' to run 'cmd' on a pod or deployment by its
        name and namespace.

        Args:
            cmd: The command to run.
            port_forward: This should be None for k8s.

            Advanced options:

            require_outputs: Whether to return the stdout/stderr of the command.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            check: Check the success of the command.
            ssh_mode: The mode to use for ssh.
                See SSHMode for more details.
            separate_stderr: Whether to separate stderr from stdout.
            connect_timeout: timeout in seconds for the pod connection.
            source_bashrc: Whether to source the bashrc before running the
                command.
            skip_num_lines: The number of lines to skip at the beginning of the
                output. This is used when the output is not processed by
                SkyPilot but we still want to get rid of some warning messages,
                such as SSH warnings.
            run_in_background: Whether to run the command in the background.
            timeout: Optional wall-clock timeout in seconds. Without one a
                `kubectl exec` whose stream never delivers EOF wedges the
                caller forever (see #10167); with one the command fails and
                the caller's existing retry can take over.

        Returns:
            returncode
            or
            A tuple of (returncode, stdout, stderr).
        """
        # TODO(zhwu): implement port_forward for k8s.
        assert port_forward is None, ('port_forward is not supported for k8s '
                                      f'for now, but got: {port_forward}')
        if connect_timeout is None:
            connect_timeout = _DEFAULT_CONNECT_TIMEOUT
        kubectl_args = [
            '--pod-running-timeout', f'{connect_timeout}s', '-n', self.namespace
        ]
        if self.context:
            kubectl_args += ['--context', self.context]
        # If context is none, it means we are using incluster auth. In this
        # case, need to set KUBECONFIG to /dev/null to avoid using kubeconfig.
        if self.context is None:
            kubectl_args += ['--kubeconfig', '/dev/null']

        kubectl_args += [self.kube_identifier]
        if self.container is not None:
            kubectl_args += ['-c', self.container]

        if ssh_mode == SshMode.LOGIN:
            assert isinstance(cmd, list), 'cmd must be a list for login mode.'
            base_cmd = ['kubectl', 'exec', '-it', *kubectl_args, '--']
            command = base_cmd + cmd
            proc = subprocess_utils.run(command, shell=False, check=False)
            return proc.returncode, '', ''

        kubectl_base_command = ['kubectl', 'exec']

        if ssh_mode == SshMode.INTERACTIVE:
            kubectl_base_command.append('-i')
        kubectl_base_command += [*kubectl_args, '--']

        command_str = self._get_command_to_run(
            cmd,
            process_stream,
            separate_stderr,
            skip_num_lines=skip_num_lines,
            source_bashrc=source_bashrc,
            run_in_background=run_in_background)
        # The command is joined into a string and run by a shell below, so
        # quote each argument: the context, namespace and pod names come from
        # the kubeconfig and the cluster and may contain shell syntax.
        command = [shlex.quote(arg) for arg in kubectl_base_command] + [
            # It is important to use /bin/bash -c here to make sure we quote the
            # command to be run properly. Otherwise, directly appending commands
            # after '--' will not work for some commands, such as '&&', '>' etc.
            '/bin/bash',
            '-c',
            shlex.quote(command_str)
        ]

        log_dir = os.path.expanduser(os.path.dirname(log_path))
        os.makedirs(log_dir, exist_ok=True)

        executable = None
        if not process_stream:
            if stream_logs:
                command += [
                    f'| tee {log_path}',
                    # This also requires the executor to be '/bin/bash' instead
                    # of the default '/bin/sh'.
                    '; exit ${PIPESTATUS[0]}'
                ]
            else:
                command += [f'> {log_path}']
            executable = '/bin/bash'

        if ssh_mode == SshMode.INTERACTIVE:
            # Use PIPE instead of DEVNULL for stdin so the remote process
            # gets a live stdin pipe. This enables orphan detection on the
            # controller: when the kubectl exec connection drops (e.g.,
            # client disconnects), the kubelet closes the stdin pipe,
            # causing EOF. The remote process can detect this and exit,
            # preventing leaked processes. With DEVNULL, stdin is
            # immediately at EOF, making it impossible to detect
            # disconnection.
            kwargs.setdefault('stdin', subprocess.PIPE)
        try:
            result = log_lib.run_with_log(' '.join(command),
                                          log_path,
                                          require_outputs=require_outputs,
                                          stream_logs=stream_logs,
                                          process_stream=process_stream,
                                          shell=True,
                                          executable=executable,
                                          timeout=timeout,
                                          **kwargs)
        except subprocess.TimeoutExpired:
            assert timeout is not None
            return _timed_out_result(cmd, timeout, require_outputs)
        # When `kubectl exec` fails because the target pod is already gone
        # (e.g. it was OOMKilled), the bare kubectl error ("cannot exec into a
        # container in a completed pod") hides the real cause. Enrich stderr
        # with the pod's termination reason so callers (setup/run failure
        # messages) surface OOMKilled etc. Only possible when outputs were
        # captured.
        if require_outputs and isinstance(result, tuple):
            returncode, stdout, stderr = result
            if returncode != 0:
                diagnosis = self._diagnose_dead_pod(stderr)
                if diagnosis is not None:
                    stderr = f'{stderr}\n{diagnosis}'
            return returncode, stdout, stderr
        return result

    # kubectl exec/attach errors that indicate the target pod is terminal (and
    # so its container exit reason is worth surfacing). Matched case-
    # insensitively against stderr. Kept specific to kubectl phrasings to avoid
    # firing on ordinary command failures (e.g. "command not found", exit 127).
    _POD_GONE_EXEC_SIGNATURES = (
        'cannot exec into a container in a completed pod',
        'current phase is failed',
        'current phase is succeeded',
        'unable to upgrade connection',
        'container not found',
    )

    def _diagnose_dead_pod(self, stderr: str) -> Optional[str]:
        """Return a termination reason for this runner's pod if `stderr`
        indicates the exec target pod is gone, else None.

        Purely additive diagnostics; never raises. Skipped for deployment
        targets, where ``pod_name`` does not identify a specific live pod.
        """
        if self.deployment is not None:
            return None
        lowered = stderr.lower()
        if not any(sig in lowered for sig in self._POD_GONE_EXEC_SIGNATURES):
            return None
        try:
            # In-function import: `sky.provision.kubernetes` imports `instance`,
            # which imports this module at top level, so a module-level import
            # here forms a circular dependency. By call time the package is
            # fully initialized.
            # pylint: disable-next=import-outside-toplevel
            from sky.provision.kubernetes import utils as kubernetes_utils
            return kubernetes_utils.diagnose_terminated_pod(
                self.context, self.namespace, self.pod_name)
        except Exception:  # pylint: disable=broad-except
            return None

    @timeline.event
    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        # Advanced options.
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        """Uses 'rsync' to sync 'source' to 'target'.

        Args:
            source: The source path.
            target: The target path.
            up: The direction of the sync, True for local to cluster, False
              for cluster to local.
            log_path: Redirect stdout/stderr to the log_path.
            stream_logs: Stream logs to the stdout/stderr.
            max_retry: The maximum number of retries for the rsync command.
              This value should be non-negative.
            timeout: Optional total timeout in seconds for the rsync, including
              all retries and backoff waits. None means no timeout (default).

        Raises:
            exceptions.CommandError: rsync command failed.
        """

        # Build command.
        helper_path = shlex.quote(
            os.path.join(os.path.abspath(os.path.dirname(__file__)),
                         'kubernetes', 'rsync_helper.sh'))
        namespace_context = f'{self.namespace}+{self.context}'
        # Avoid rsync interpreting :, /, and + in namespace_context as the
        # default delimiter for options and arguments.
        # rsync_helper.sh will parse the namespace_context by reverting the
        # encoding and pass it to kubectl exec.
        encoded_namespace_context = (namespace_context.replace(
            '@', '%40').replace(':', '%3A').replace('/',
                                                    '%2F').replace('+', '%2B'))
        self._rsync(
            source,
            target,
            node_destination=f'{self.pod_name}@{encoded_namespace_context}',
            up=up,
            rsh_option=helper_path,
            log_path=log_path,
            stream_logs=stream_logs,
            max_retry=max_retry,
            prefix_command=(f'chmod +x {helper_path} && ' + (
                '' if self.container is None else
                f'SKYPILOT_K8S_EXEC_CONTAINER={shlex.quote(self.container)} ')),
            # rsync with `kubectl` as the rsh command will cause ~/xx parsed as
            # /~/xx, so we need to replace ~ with the remote home directory. We
            # only need to do this when ~ is at the beginning of the path.
            get_remote_home_dir=self.get_remote_home_dir,
            timeout=timeout)


class LocalProcessCommandRunner(CommandRunner):
    """Runner for local process commands."""

    def __init__(self):
        super().__init__('local')

    @timeline.event
    @context_utils.cancellation_guard
    def run(
            self,
            cmd: Union[str, List[str]],
            *,
            require_outputs: bool = False,
            port_forward: Optional[List[Tuple[int, int]]] = None,
            # Advanced options.
            log_path: str = os.devnull,
            # If False, do not redirect stdout/stderr to optimize performance.
            process_stream: bool = True,
            stream_logs: bool = True,
            ssh_mode: SshMode = SshMode.NON_INTERACTIVE,
            separate_stderr: bool = False,
            connect_timeout: Optional[int] = None,
            source_bashrc: bool = False,
            skip_num_lines: int = 0,
            run_in_background: bool = False,
            timeout: Optional[int] = None,
            **kwargs) -> Union[int, Tuple[int, str, str]]:
        """Use subprocess to run the command.

        Unlike the SSH/Slurm runners, this spawns the command in-process via
        subprocess.Popen — so without intervention the child inherits the
        caller's os.environ. Inside an API-server worker that environ may have
        been mutated mid-request by override_request_env_and_config, which is
        how SKYPILOT_API_SERVER_ENDPOINT and other client-side SKYPILOT_-
        prefixed vars used to leak into long-lived consolidation-mode
        controllers. We pass an explicit `env` to subprocess.Popen so the child
        bash (and everything it spawns: scheduler, nohup controller) starts
        from the server's pre-pollution snapshot. controller_envs that the
        caller wants on top are already prepended to the run script as
        `export` lines, so they layer in correctly.

        In non-API-server contexts (e.g. a Slurm skylet running locally on
        a Slurm node) no snapshot has been captured;
        get_clean_server_env() returns None and subprocess.Popen falls
        back to inheriting os.environ — which is the right default there.
        """
        del port_forward, ssh_mode, connect_timeout  # Unused.

        if isinstance(cmd, list):
            cmd = shlex.join(cmd)
        command_str = self._get_command_to_run(
            cmd,
            process_stream,
            separate_stderr,
            skip_num_lines=skip_num_lines,
            source_bashrc=source_bashrc,
            use_login=False,
            run_in_background=run_in_background)

        log_dir = os.path.expanduser(os.path.dirname(log_path))
        os.makedirs(log_dir, exist_ok=True)

        executable = None
        command = [command_str]
        if not process_stream:
            if stream_logs:
                command += [
                    f'| tee {log_path}',
                    # This also requires the executor to be '/bin/bash' instead
                    # of the default '/bin/sh'.
                    '; exit ${PIPESTATUS[0]}'
                ]
            else:
                command += [f'> {log_path}']
            executable = '/bin/bash'
        command_str = ' '.join(command)
        # For local process, the API server might not have this python path
        # setup. But this command runner should only be triggered from the API
        # server (in controller consolidation mode), so we can safely replace
        # the python path with the executable of the API server.
        command_str = command_str.replace(constants.SKY_PYTHON_CMD,
                                          sys.executable)
        logger.debug(f'Running command locally: {command_str}')
        try:
            return log_lib.run_with_log(
                command_str,
                log_path,
                require_outputs=require_outputs,
                stream_logs=stream_logs,
                process_stream=process_stream,
                shell=True,
                executable=executable,
                timeout=timeout,
                env=clean_env_module.get_clean_server_env(),
                **kwargs)
        except subprocess.TimeoutExpired:
            assert timeout is not None
            return _timed_out_result(cmd, timeout, require_outputs)

    @timeline.event
    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        # Advanced options.
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        """Use rsync to sync the source to the target."""
        self._rsync(source,
                    target,
                    node_destination=None,
                    up=up,
                    rsh_option=None,
                    log_path=log_path,
                    stream_logs=stream_logs,
                    max_retry=max_retry,
                    timeout=timeout)


class SlurmLoginNodeCommandRunner(SSHCommandRunner):
    """SSH runner that can execute login-node commands as a Unix user."""

    def __init__(
        self,
        node: Tuple[str, int],
        ssh_user: str,
        ssh_private_key: Optional[str],
        *,
        slurm_user: Optional[str],
        **kwargs,
    ):
        super().__init__(node, ssh_user, ssh_private_key, **kwargs)
        self.slurm_user = slurm_user
        self._use_sudo = ssh_user != 'root'

    def command_as_user(self, argv: List[str]) -> str:
        """Quote one executable for the allocation owner."""
        if self.slurm_user is None:
            return shlex.join(argv)
        return wrap_command_as_user(argv,
                                    self.slurm_user,
                                    use_sudo=self._use_sudo)

    def run(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        """Run argv as the allocation owner, or shell code as the SSH user."""
        if isinstance(cmd, list):
            cmd = self.command_as_user(cmd)
        # The login shell may print before the command runs (profile.d
        # banners, module-system notices), which would be parsed as command
        # output. Print a marker first and drop everything up to it. Only
        # done when outputs are returned and neither streamed nor logged,
        # since streaming and logging happen before the marker is dropped.
        if (not kwargs.get('require_outputs', False) or
                kwargs.get('run_in_background', False) or
                kwargs.get('stream_logs', True) or
                kwargs.get('log_path', os.devnull) != os.devnull):
            return super().run(cmd, **kwargs)
        cmd = f'echo {_SLURM_OUTPUT_START_MARKER}\n{cmd}'
        result = super().run(cmd, **kwargs)
        assert not isinstance(result, int)
        rc, stdout, stderr = result
        _, found, rest = stdout.partition(_SLURM_OUTPUT_START_MARKER + '\n')
        if found:
            stdout = rest
        return rc, stdout, stderr

    def get_remote_home_dir(self, timeout: Optional[int] = None) -> str:
        if self.slurm_user is None:
            return super().get_remote_home_dir(timeout)
        identity = (self.ip, self.port, self.ssh_user, self.slurm_user,
                    self._ssh_proxy_command, self._ssh_proxy_jump)
        identity_hash = hashlib.sha256(repr(identity).encode()).hexdigest()
        cache_key = f'slurm:home_dir:{identity_hash}'
        cached_home = kv_cache.get_cache_entry(cache_key)
        if cached_home is not None:
            return cached_home
        rc, stdout, stderr = SSHCommandRunner.run(
            self,
            shlex.join(['getent', 'passwd', self.slurm_user]),
            require_outputs=True,
            separate_stderr=True,
            stream_logs=False,
            timeout=timeout)
        if rc == 0:
            for line in stdout.splitlines():
                fields = line.split(':')
                if (len(fields) == 7 and fields[0] == self.slurm_user and
                        os.path.isabs(fields[5])):
                    kv_cache.add_or_update_cache_entry(
                        cache_key, fields[5],
                        time.time() + _SLURM_HOME_DIR_CACHE_TTL_SECONDS)
                    return fields[5]
        raise ValueError(f'Cannot resolve home directory for '
                         f'{self.slurm_user!r}: {stdout}\n{stderr}')

    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        remote_rsync_command = None
        if self.slurm_user is not None:
            remote_rsync_command = self.command_as_user(['rsync'])
        super().rsync(source,
                      target,
                      up=up,
                      log_path=log_path,
                      stream_logs=stream_logs,
                      max_retry=max_retry,
                      get_remote_home_dir=self.get_remote_home_dir,
                      timeout=timeout,
                      remote_rsync_command=remote_rsync_command)


class SlurmCommandRunner(SlurmLoginNodeCommandRunner):
    """Runner for Slurm commands.

    SlurmCommandRunner sends commands over an SSH connection through the Slurm
    controller, to the virtual instances.
    """

    # Set the uv cache directory to /tmp/uv_cache_$(id -u) to speed up
    # package installation while avoiding permission conflicts when
    # multiple users share the same node. Otherwise it defaults to
    # ~/.cache/uv.
    _ENV_SETUP = 'export UV_CACHE_DIR=/tmp/uv_cache_$(id -u)'

    def __init__(
        self,
        node: Tuple[str, int],
        ssh_user: str,
        ssh_private_key: Optional[str],
        *,
        sky_dir: str,
        skypilot_runtime_dir: str,
        job_id: str,
        slurm_node: str,
        container_args: Optional[str],
        slurm_user: Optional[str] = None,
        **kwargs,
    ):
        """Initialize SlurmCommandRunner.

        Example Usage:
            runner = SlurmCommandRunner(
                (ip, port),
                ssh_user,
                ssh_private_key,
                sky_dir=sky_dir,
                skypilot_runtime_dir=skypilot_runtime_dir,
                job_id=job_id,
                slurm_node=slurm_node)
            runner.run('ls -l', mode=SshMode.NON_INTERACTIVE)
            runner.rsync(source, target, up=True)

        Args:
            node: (ip, port) The IP address and port of the remote machine
              (login node).
            ssh_user: SSH username.
            ssh_private_key: Path to SSH private key.
            sky_dir: The private directory for the SkyPilot cluster on the
              Slurm cluster.
            skypilot_runtime_dir: The directory for the SkyPilot runtime
              on the Slurm cluster.
            job_id: The Slurm job ID for this instance.
            slurm_node: The Slurm node hostname for this instance
              (compute node).
            slurm_user: Unix user that owns the Slurm allocation. None runs
              login-node commands as the SSH user.
            **kwargs: Additional arguments forwarded to SSHCommandRunner
              (e.g., ssh_proxy_command).
        """
        super().__init__(node,
                         ssh_user,
                         ssh_private_key,
                         slurm_user=slurm_user,
                         **kwargs)
        self.sky_dir = sky_dir
        self.skypilot_runtime_dir = skypilot_runtime_dir
        self.job_id = job_id
        self.slurm_node = slurm_node
        self.container_args = container_args

    def get_remote_home_dir(self, timeout: Optional[int] = None) -> str:
        return CommandRunner.get_remote_home_dir(self, timeout)

    def _rsync_via_srun(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        in_container: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        """Rsyncs files via srun, either to host or into container.

        Args:
            source: Source path.
            target: Target path.
            up: If True, upload from local to remote. If False, download.
            in_container: If True, rsync into container filesystem.
                If False, rsync to the host.
            log_path: Path for rsync logs.
            stream_logs: Whether to stream logs.
            max_retry: Maximum retry attempts.
            timeout: Optional total timeout in seconds for the rsync, including
                all retries and backoff waits. None means no timeout (default).
        """
        extra_srun_args = (f'{self.container_args} '
                           if in_container and self.container_args else '')
        if in_container:
            # TODO(kevin): Cache container home dir using kv_cache.py keyed by
            # container image+version (same image -> same $HOME).
            remote_home_dir = self.get_remote_home_dir()
        else:
            remote_home_dir = self.sky_dir

        if self.slurm_user is None:
            ssh_command = ' '.join(
                self.ssh_base_command(ssh_mode=SshMode.NON_INTERACTIVE,
                                      port_forward=None,
                                      connect_timeout=None))
            script_content = f"""#!/bin/bash
job_id=$(echo "$1" | cut -d+ -f1)
node_list=$(echo "$1" | cut -d+ -f2)
shift
exec {ssh_command} srun --propagate=NONE --unbuffered --quiet --overlap \\
    {extra_srun_args} --jobid="$job_id" --nodelist="$node_list" \\
    --nodes=1 --ntasks=1 "$@"
"""
            encoded_info = f'{self.job_id}+{self.slurm_node}'
            with tempfile.NamedTemporaryFile(mode='w',
                                             suffix='.sh',
                                             delete=False) as f:
                f.write(script_content)
                rsh_script_path = f.name
            try:
                os.chmod(rsh_script_path, 0o755)
                self._rsync(source,
                            target,
                            node_destination=encoded_info,
                            up=up,
                            rsh_option=rsh_script_path,
                            log_path=log_path,
                            stream_logs=stream_logs,
                            max_retry=max_retry,
                            get_remote_home_dir=lambda _=None: remote_home_dir,
                            timeout=timeout)
            finally:
                try:
                    os.unlink(rsh_script_path)
                except OSError as e:
                    logger.warning('Failed to remove temporary rsh script '
                                   f'{rsh_script_path}: '
                                   f'{common_utils.exception_to_string(e)}')
            return

        rsync_command = ('srun --propagate=NONE --unbuffered --quiet --overlap '
                         '--chdir=/tmp '
                         f'{extra_srun_args}'
                         f'--jobid={shlex.quote(self.job_id)} '
                         f'--nodelist={shlex.quote(self.slurm_node)} '
                         f'--nodes=1 --ntasks=1 rsync')
        remote_rsync_command = self.command_as_user(shlex.split(rsync_command))
        SSHCommandRunner.rsync(
            self,
            source,
            target,
            up=up,
            log_path=log_path,
            stream_logs=stream_logs,
            max_retry=max_retry,
            get_remote_home_dir=lambda _=None: remote_home_dir,
            timeout=timeout,
            remote_rsync_command=remote_rsync_command)

    def _inline_command_quote_levels(self) -> int:
        # _run_via_srun adds an `srun ... bash -c` shell.
        return super()._inline_command_quote_levels() + 1

    def _run_via_srun(
        self,
        cmd: Union[str, List[str]],
        in_container: bool,
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        """Run command via srun, either on host or in container.

        Args:
            cmd: Command to run.
            in_container: If True, run inside container using container_args.
                If False, run on the host with HOME and working directory setup.
            **kwargs: Additional arguments passed to SSHCommandRunner.run.
        """
        if isinstance(cmd, list):
            cmd = ' '.join(cmd)

        # Build inner command with environment setup.
        if in_container:
            assert self.container_args is not None, (
                '_run_via_srun with in_container=True called but '
                'container_args not set')
            # Export the runtime dir for keeper files.
            # They must resolve to the same paths on the host and container.
            inner_cmd = (f'export {constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}='
                         f'"{self.skypilot_runtime_dir}" && '
                         f'{self._ENV_SETUP} && {cmd}')
            extra_srun_args = f'{self.container_args} '
        else:
            inner_cmd = (f'export {constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}='
                         f'"{self.skypilot_runtime_dir}" && '
                         f'{self._ENV_SETUP} && '
                         f'cd {self.sky_dir} && export HOME="$PWD" && '
                         f'{cmd}')
            extra_srun_args = ''

        # --propagate=NONE: srun runs on the login node, whose resource
        # limits (e.g. a low `ulimit -u`) must not be copied into the step.
        srun_cmd = ('srun --propagate=NONE --unbuffered --quiet --overlap '
                    '--chdir=/tmp '
                    f'--jobid={self.job_id} '
                    f'--nodelist={self.slurm_node} '
                    f'--nodes=1 --ntasks=1 {extra_srun_args}'
                    f'bash -c {shlex.quote(inner_cmd)}')

        return SlurmLoginNodeCommandRunner.run(self, shlex.split(srun_cmd),
                                               **kwargs)

    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        # Default: run in container if container_args set, otherwise on host
        in_container = self.container_args is not None
        self._rsync_via_srun(source=source,
                             target=target,
                             up=up,
                             in_container=in_container,
                             log_path=log_path,
                             stream_logs=stream_logs,
                             max_retry=max_retry,
                             timeout=timeout)

    @timeline.event
    @context_utils.cancellation_guard
    def run(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        in_container = self.container_args is not None
        return self._run_via_srun(cmd, in_container=in_container, **kwargs)

    def run_driver(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        # Host only: driver uses srun internally to launch work in containers.
        return self._run_via_srun(cmd, in_container=False, **kwargs)

    def run_setup(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        # Both host and container: ensure environment is consistent.
        result = self._run_via_srun(cmd, in_container=False, **kwargs)
        if self.container_args:
            returncode = result if isinstance(result, int) else result[0]
            if returncode != 0:
                return result
            result = self._run_via_srun(cmd, in_container=True, **kwargs)
        return result

    def rsync_driver(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        # Host only: driver runs on host and uses srun internally.
        self._rsync_via_srun(source=source,
                             target=target,
                             up=up,
                             in_container=False,
                             log_path=log_path,
                             stream_logs=stream_logs,
                             max_retry=max_retry,
                             timeout=timeout)

    def rsync_setup(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        # Both host and container: ensure environment is consistent.
        self._rsync_via_srun(source=source,
                             target=target,
                             up=up,
                             in_container=False,
                             log_path=log_path,
                             stream_logs=stream_logs,
                             max_retry=max_retry,
                             timeout=timeout)
        if self.container_args is not None:
            self._rsync_via_srun(source=source,
                                 target=target,
                                 up=up,
                                 in_container=True,
                                 log_path=log_path,
                                 stream_logs=stream_logs,
                                 max_retry=max_retry,
                                 timeout=timeout)


class PbsCommandRunner(SSHCommandRunner):
    """Runner for the nodes of a PBS allocation.

    The allocation's batch script runs a user-level sshd on every node (see
    sky/provision/pbs/instance.py). This runner connects to that sshd with
    SkyPilot's own key, tunnelling through the cluster's login node with a
    ProxyCommand, and gives every command the cluster's shared home and the
    node-local runtime directory.
    """

    # Set the uv cache directory to /tmp/uv_cache_$(id -u) to speed up
    # package installation while avoiding permission conflicts when
    # multiple users share the same node. Otherwise it defaults to
    # ~/.cache/uv on the shared filesystem.
    _ENV_SETUP = 'export UV_CACHE_DIR=/tmp/uv_cache_$(id -u)'

    def __init__(
        self,
        node: Tuple[str, int],
        ssh_user: str,
        ssh_private_key: Optional[str],
        *,
        sky_dir: str,
        skypilot_runtime_dir: str,
        login_node_proxy_command: str,
        **kwargs,
    ):
        """Initialize PbsCommandRunner.

        Args:
            node: (hostname, port) of the node's SkyPilot sshd, as the login
              node resolves the hostname.
            ssh_user: The login user; the sshd runs as that user.
            ssh_private_key: Path to SkyPilot's private key.
            sky_dir: The cluster's shared home directory on the PBS cluster.
            skypilot_runtime_dir: The node-local SkyPilot runtime directory.
            login_node_proxy_command: ssh ProxyCommand reaching the node
              through the login node.
            **kwargs: Forwarded to SSHCommandRunner.
        """
        super().__init__(node,
                         ssh_user,
                         ssh_private_key,
                         ssh_proxy_command=login_node_proxy_command,
                         **kwargs)
        self.sky_dir = sky_dir
        self.skypilot_runtime_dir = skypilot_runtime_dir

    def get_remote_home_dir(self, timeout: Optional[int] = None) -> str:
        del timeout  # unused
        # Every command runs with HOME set to the cluster's shared home.
        return self.sky_dir

    def _wrap_command(self, cmd: Union[str, List[str]]) -> str:
        if isinstance(cmd, list):
            cmd = ' '.join(cmd)
        return (f'export {constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}='
                f'{shlex.quote(self.skypilot_runtime_dir)} && '
                f'{self._ENV_SETUP} && '
                f'cd {shlex.quote(self.sky_dir)} && export HOME="$PWD" && '
                f'{cmd}')

    @timeline.event
    @context_utils.cancellation_guard
    def run(
        self,
        cmd: Union[str, List[str]],
        **kwargs,
    ) -> Union[int, Tuple[int, str, str]]:
        return SSHCommandRunner.run(self, self._wrap_command(cmd), **kwargs)

    def rsync(
        self,
        source: str,
        target: str,
        *,
        up: bool,
        log_path: str = os.devnull,
        stream_logs: bool = True,
        max_retry: int = 1,
        timeout: Optional[int] = None,
    ) -> None:
        # `~` in targets must resolve to the cluster's shared home, not the
        # user's real home that the sshd session starts in.
        SSHCommandRunner.rsync(self,
                               source,
                               target,
                               up=up,
                               log_path=log_path,
                               stream_logs=stream_logs,
                               max_retry=max_retry,
                               get_remote_home_dir=lambda _=None: self.sky_dir,
                               timeout=timeout)
