"""Utils shared between all of sky"""

import base64
import contextvars
import ctypes
import difflib
import enum
import errno
import functools
import gc
import getpass
import hashlib
import inspect
import json
import os
import platform
import random
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import typing
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
import uuid

import jsonschema

from sky import exceptions
from sky import models
from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.skylet import constants
from sky.utils import context
from sky.utils import ux_utils
from sky.utils import validator

if typing.TYPE_CHECKING:
    import webbrowser

    import jinja2
    import psutil
else:
    jinja2 = adaptors_common.LazyImport('jinja2')
    psutil = adaptors_common.LazyImport('psutil')
    webbrowser = adaptors_common.LazyImport('webbrowser')

USER_HASH_FILE = os.path.expanduser('~/.sky/user_hash')
USER_HASH_LENGTH = 8

# We are using base36 to reduce the length of the hash. 2 chars -> 36^2 = 1296
# possibilities. considering the final cluster name contains the prefix as well,
# we should be fine with 2 chars.
CLUSTER_NAME_HASH_LENGTH = 2

_COLOR_PATTERN = re.compile(r'\x1b[^m]*m')

_VALID_ENV_VAR_REGEX = '[a-zA-Z_][a-zA-Z0-9_]*'

logger = sky_logging.init_logger(__name__)


class ProcessStatus(enum.Enum):
    """Process status."""

    # The process is scheduled to run, but not started yet.
    SCHEDULED = 'SCHEDULED'

    # The process is running
    RUNNING = 'RUNNING'

    # The process is finished and succeeded
    SUCCEEDED = 'SUCCEEDED'

    # The process is interrupted
    INTERRUPTED = 'INTERRUPTED'

    # The process failed
    FAILED = 'FAILED'


def is_valid_user_hash(user_hash: Optional[str]) -> bool:
    if user_hash is None:
        return False
    # Must start with a letter, followed by alphanumeric characters and hyphens
    # This covers both old hex format (e.g., "abc123") and new service account
    # format (e.g., "sa-abc123-token-xyz").
    #
    # fullmatch, not match with a trailing '$': '$' also matches just before a
    # final newline, so a value ending in one was accepted and then used as an
    # identity distinct from the same value without it.
    return bool(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9-]*', user_hash))


def is_single_path_component(name: Optional[str]) -> bool:
    """Whether `name` is safe to join as a single path component.

    Rejects a name that is empty, '.', '..', or contains a path separator or
    NUL byte, i.e. anything that would not stay directly inside the directory
    it is joined under. Used to validate a client-supplied user id before it
    becomes a directory under the API server's clients dir.
    """
    return (name is not None and name not in ('', '.', '..') and
            not any(c in name for c in ('/', '\\', '\x00')))


def generate_user_hash() -> str:
    """Generates a unique user-machine specific hash."""
    hash_str = user_and_hostname_hash()
    # MD5 only derives a stable machine-specific identifier, not a security
    # use.
    user_hash = hashlib.md5(
        hash_str.encode(), usedforsecurity=False).hexdigest()[:USER_HASH_LENGTH]
    if not is_valid_user_hash(user_hash):
        # A fallback in case the hash is invalid.
        user_hash = uuid.uuid4().hex[:USER_HASH_LENGTH]
    return user_hash


def get_git_commit(path: Optional[str] = None) -> Optional[str]:
    try:
        result = subprocess.run(['git', 'rev-parse', 'HEAD'],
                                capture_output=True,
                                text=True,
                                cwd=path,
                                check=True)
        return result.stdout.strip()
    except FileNotFoundError as error:
        if error.filename == 'git':
            return None
        raise
    except subprocess.CalledProcessError:
        return None


def get_user_hash() -> str:
    """Returns a unique user-machine specific hash as a user id.

    We cache the user hash in a file to avoid potential user_name or
    hostname changes causing a new user hash to be generated.
    """
    user_hash = os.getenv(constants.USER_ID_ENV_VAR)
    if is_valid_user_hash(user_hash):
        assert user_hash is not None
        return user_hash

    if os.path.exists(USER_HASH_FILE):
        # Read from cached user hash file.
        with open(USER_HASH_FILE, 'r', encoding='utf-8') as f:
            # Remove invalid characters.
            user_hash = f.read().strip()
        if is_valid_user_hash(user_hash):
            return user_hash

    user_hash = generate_user_hash()
    set_user_hash_locally(user_hash)
    return user_hash


def set_user_hash_locally(user_hash: str) -> None:
    """Sets the user hash to local file."""
    os.makedirs(os.path.dirname(USER_HASH_FILE), exist_ok=True)
    with open(USER_HASH_FILE, 'w', encoding='utf-8') as f:
        f.write(user_hash)


def base36_encode(hex_str: str) -> str:
    """Converts a hex string to a base36 string."""
    int_value = int(hex_str, 16)

    def _base36_encode(num: int) -> str:
        if num == 0:
            return '0'
        alphabet = '0123456789abcdefghijklmnopqrstuvwxyz'
        base36 = ''
        while num != 0:
            num, i = divmod(num, 36)
            base36 = alphabet[i] + base36
        return base36

    return _base36_encode(int_value)


def check_cluster_name_is_valid(cluster_name: Optional[str]) -> None:
    """Errors out on invalid cluster names.

    Bans (including but not limited to) names that:
    - are digits-only
    - start with invalid character, like hyphen

    Raises:
        exceptions.InvalidClusterNameError: If the cluster name is invalid.
    """
    if cluster_name is None:
        return
    valid_regex = constants.CLUSTER_NAME_VALID_REGEX
    if re.fullmatch(valid_regex, cluster_name) is None:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.InvalidClusterNameError(
                f'Cluster name "{cluster_name}" is invalid; '
                'ensure it is fully matched by regex (e.g., '
                'only contains letters, numbers and dash): '
                f'{valid_regex}')


def cluster_name_looks_like_file_path(cluster_name: Optional[str]) -> bool:
    """Returns True if the cluster name looks like a file path.

    This detects a common user mistake: typing 'sky launch -c job.yaml'
    instead of 'sky launch -c mycluster job.yaml'.
    """
    if cluster_name is None:
        return False

    file_extensions = ('.yaml', '.yml', '.json')
    return (cluster_name.lower().endswith(file_extensions) or
            os.path.isfile(os.path.expanduser(cluster_name)))


def check_recipe_name_is_valid(recipe_name: Optional[str]) -> None:
    """Errors out on invalid recipe names.

    Recipe names must:
    - Start with a letter
    - Contain only letters, numbers, and dashes (no underscores or dots)
    - End with a letter or number
    - Be at most constants.RECIPE_NAME_MAX_LENGTH characters

    Raises:
        exceptions.InvalidRecipeNameError: If the recipe name is invalid.
    """
    if recipe_name is None:
        return
    if len(recipe_name) > constants.RECIPE_NAME_MAX_LENGTH:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.InvalidRecipeNameError(
                f'Recipe name "{recipe_name}" is too long; '
                f'maximum length is {constants.RECIPE_NAME_MAX_LENGTH} '
                f'characters, got {len(recipe_name)}')
    valid_regex = constants.RECIPE_NAME_VALID_REGEX
    if re.fullmatch(valid_regex, recipe_name) is None:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.InvalidRecipeNameError(
                f'Recipe name "{recipe_name}" is invalid; '
                'ensure it is fully matched by regex (e.g., '
                'only contains letters, numbers, and dashes).')


def check_workspace_name_is_valid(workspace_name: Optional[str]) -> None:
    """Errors out on invalid workspace names.

    Workspace names must:
    - Start with a lowercase letter
    - Contain only lowercase letters, numbers, dashes, and underscores
    - End with a lowercase letter or number
    - Be at most constants.WORKSPACE_NAME_MAX_LENGTH characters

    Raises:
        exceptions.InvalidWorkspaceNameError: If the workspace name is invalid.
    """
    if workspace_name is None:
        return
    if len(workspace_name) > constants.WORKSPACE_NAME_MAX_LENGTH:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.InvalidWorkspaceNameError(
                f'Workspace name "{workspace_name}" is too long; '
                f'maximum length is {constants.WORKSPACE_NAME_MAX_LENGTH} '
                f'characters, got {len(workspace_name)}')
    valid_regex = constants.WORKSPACE_NAME_VALID_REGEX
    if re.fullmatch(valid_regex, workspace_name) is None:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.InvalidWorkspaceNameError(
                f'Workspace name "{workspace_name}" is invalid; '
                'ensure it starts with a lowercase letter, ends with '
                'a lowercase letter or number, and contains only '
                'lowercase letters, numbers, dashes, and underscores.')


def make_cluster_name_on_cloud(display_name: str,
                               max_length: Optional[int] = 15,
                               add_user_hash: bool = True) -> str:
    """Generate valid cluster name on cloud that is unique to the user.

    This is to map the cluster name to a valid length and character set for
    cloud providers,
    - e.g. GCP limits the length of the cluster name to 35 characters. If the
    cluster name with user hash is longer than max_length:
      1. Truncate it to max_length - cluster_hash - user_hash_length.
      2. Append the hash of the cluster name
    - e.g. some cloud providers don't allow for uppercase letters, periods,
    or underscores, so we convert it to lower case and replace those
    characters with hyphens

    Args:
        display_name: The cluster name to be truncated, hashed, and
            transformed.
        max_length: The maximum length of the cluster name. If None, no
            truncation is performed.
        add_user_hash: Whether to append user hash to the cluster name.
    """

    cluster_name_on_cloud = re.sub(r'[._]', '-', display_name).lower()
    if display_name != cluster_name_on_cloud:
        logger.debug(
            f'The user specified cluster name {display_name} might be invalid '
            f'on the cloud, we convert it to {cluster_name_on_cloud}.')
    user_hash = ''
    if add_user_hash:
        user_hash = get_user_hash()
        user_hash = f'-{user_hash}'
    user_hash_length = len(user_hash)

    if (max_length is None or
            len(cluster_name_on_cloud) <= max_length - user_hash_length):
        return f'{cluster_name_on_cloud}{user_hash}'
    # -1 is for the dash between cluster name and cluster name hash.
    truncate_cluster_name_length = (max_length - CLUSTER_NAME_HASH_LENGTH - 1 -
                                    user_hash_length)
    truncate_cluster_name = cluster_name_on_cloud[:truncate_cluster_name_length]
    if truncate_cluster_name.endswith('-'):
        truncate_cluster_name = truncate_cluster_name.rstrip('-')
    assert truncate_cluster_name_length > 0, (cluster_name_on_cloud, max_length)
    # MD5 only derives a short suffix for the cluster name, not a security use.
    display_name_hash = hashlib.md5(display_name.encode(),
                                    usedforsecurity=False).hexdigest()
    # Use base36 to reduce the length of the hash.
    display_name_hash = base36_encode(display_name_hash)
    return (f'{truncate_cluster_name}'
            f'-{display_name_hash[:CLUSTER_NAME_HASH_LENGTH]}{user_hash}')


def cluster_name_in_hint(cluster_name: str, cluster_name_on_cloud: str) -> str:
    if cluster_name_on_cloud.startswith(cluster_name):
        return repr(cluster_name)
    return f'{cluster_name!r} (name on cloud: {cluster_name_on_cloud!r})'


def get_global_job_id(job_timestamp: str,
                      cluster_name: Optional[str],
                      job_id: str,
                      task_id: Optional[int] = None,
                      is_managed_job: bool = False) -> str:
    """Returns a unique job run id for each job run.

    A job run is defined as the lifetime of a job that has been launched.
    """
    managed_job_str = 'managed-' if is_managed_job else ''
    _, sep, timestamp = job_timestamp.partition('sky-')
    job_timestamp = f'{sep}{managed_job_str}{timestamp}'
    global_job_id = f'{job_timestamp}_{cluster_name}_{job_id}'
    if task_id is not None:
        global_job_id += f'-{task_id}'
    return global_job_id


class Backoff:
    """Exponential backoff with jittering."""
    JITTER = 0.4

    def __init__(self,
                 initial_backoff: float = 5,
                 max_backoff_factor: int = 5,
                 multiplier: float = 1.6):
        self._initial = True
        self._backoff = 0.0
        self._initial_backoff = initial_backoff
        self._multiplier = multiplier
        self._max_backoff = max_backoff_factor * self._initial_backoff

    # https://github.com/grpc/grpc/blob/2d4f3c56001cd1e1f85734b2f7c5ce5f2797c38a/doc/connection-backoff.md
    # https://github.com/grpc/grpc/blob/5fc3ff82032d0ebc4bf252a170ebe66aacf9ed9d/src/core/lib/backoff/backoff.cc

    def current_backoff(self) -> float:
        """Backs off once and returns the current backoff in seconds."""
        if self._initial:
            self._initial = False
            self._backoff = min(self._initial_backoff, self._max_backoff)
        else:
            self._backoff = min(self._backoff * self._multiplier,
                                self._max_backoff)
        self._backoff += random.uniform(-self.JITTER * self._backoff,
                                        self.JITTER * self._backoff)
        return self._backoff


_CLIENT_COMMAND_KEY = 'client_command'
_CLIENT_ENTRYPOINT_KEY = 'client_entrypoint'
_USING_REMOTE_API_SERVER_KEY = 'using_remote_api_server'
_USER_KEY = 'user'
_REQUEST_ID_KEY = 'request_id'
_REQUEST_NAME_KEY = 'request_name'
_CLIENT_VERSION_KEY = 'client_version'
_REQUEST_PATH_KEY = 'request_path'
_RESUME_STATE_KEY = 'resume_state'

# The HTTP request the current code runs on behalf of, set by the server's
# request-ID middleware. Unlike the request-context vars above it is set for
# every HTTP request, including synchronous handlers that run in the server
# process rather than on an executor worker. A plain ContextVar so it is
# isolated per request task and thread.
_HTTP_REQUEST_ID: contextvars.ContextVar[
    Optional[str]] = contextvars.ContextVar('http_request_id', default=None)
# The path the HTTP request being served arrived on, recorded with its id.
_HTTP_REQUEST_PATH: contextvars.ContextVar[
    Optional[str]] = contextvars.ContextVar('http_request_path', default=None)

# The authenticated user of the request being served, for code (such as a
# synchronous handler) that runs without a request context. A plain ContextVar
# so a value never leaks across requests.
_CURRENT_AUTH_USER: contextvars.ContextVar[Optional['models.User']] = (
    contextvars.ContextVar('current_auth_user', default=None))


def set_request_context(client_entrypoint: Optional[str],
                        client_command: Optional[str],
                        using_remote_api_server: bool,
                        user: Optional['models.User'],
                        request_id: str,
                        request_name: Optional[str] = None,
                        client_version: Optional[str] = None,
                        request_path: Optional[str] = None,
                        resume_state: Optional[str] = None) -> None:
    """Override the current client entrypoint and command.

    This is useful when we are on the SkyPilot API server side and we have a
    client entrypoint and command from the client.
    """
    # This function will be called in process executor and coroutine executor.
    # context.set_context_var ensures the context is safe in both cases.
    context.set_context_var(_CLIENT_ENTRYPOINT_KEY, client_entrypoint)
    context.set_context_var(_CLIENT_COMMAND_KEY, client_command)
    context.set_context_var(_USING_REMOTE_API_SERVER_KEY,
                            using_remote_api_server)
    context.set_context_var(_USER_KEY, user)
    context.set_context_var(_REQUEST_ID_KEY, request_id)
    context.set_context_var(_REQUEST_NAME_KEY, request_name)
    context.set_context_var(_CLIENT_VERSION_KEY, client_version)
    context.set_context_var(_REQUEST_PATH_KEY, request_path)
    context.set_context_var(_RESUME_STATE_KEY, resume_state)


def clear_request_identity() -> None:
    """Forget the request id, name, route and client version set by
    ``set_request_context``, once the request has finished.

    In a worker process reused across requests with no SkyPilot context, the
    values live in process scope; clearing them keeps a later caller in the
    process (e.g. a thread the finished request started) from being taken
    as part of it.
    """
    for key in (_REQUEST_ID_KEY, _REQUEST_NAME_KEY, _REQUEST_PATH_KEY,
                _CLIENT_VERSION_KEY):
        context.set_context_var(key, None)


def set_http_request_id(request_id: Optional[str],
                        path: Optional[str] = None) -> None:
    """Records the id (and the path it arrived on) of the HTTP request being
    served."""
    _HTTP_REQUEST_ID.set(request_id)
    _HTTP_REQUEST_PATH.set(path)


def set_current_auth_user(user: Optional['models.User']) -> None:
    """Records the authenticated user of the HTTP request being served."""
    _CURRENT_AUTH_USER.set(user)


def get_current_request_id() -> str:
    """Returns the current request id."""
    value = context.get_context_var('request_id')
    if value is not None:
        return value
    http_request_id = _HTTP_REQUEST_ID.get()
    if http_request_id is not None:
        return http_request_id
    return 'dummy-request-id'


def get_current_request_name() -> Optional[str]:
    """Returns the name of the request being executed, if known."""
    return context.get_context_var(_REQUEST_NAME_KEY)


def get_current_request_path() -> Optional[str]:
    """Returns the HTTP route of the current request (e.g. '/status'), if
    known: the route a request running on an executor worker was submitted
    through, else the route of the HTTP request being served."""
    value = context.get_context_var(_REQUEST_PATH_KEY)
    if value is not None:
        return value
    if _HTTP_REQUEST_ID.get() is None:
        return None
    # pylint: disable=import-outside-toplevel
    from sky.server.requests import workspace_access
    endpoint = workspace_access.get_request_endpoint()
    if endpoint is not None:
        return endpoint[0]
    # Before the endpoint is dispatched (e.g. a role seeded by an auth
    # middleware on a user's first request), the path the request arrived on.
    return _HTTP_REQUEST_PATH.get()


def get_current_client_version() -> Optional[str]:
    """Returns the version string of the client that sent the current request,
    as reported in the request header, if known."""
    value = context.get_context_var(_CLIENT_VERSION_KEY)
    if value is not None:
        return value
    # Synchronous HTTP handlers run without an executor request context; the
    # server's APIVersionMiddleware records the header's value for the HTTP
    # request in `sky.server.versions`.
    # pylint: disable=import-outside-toplevel
    from sky.server import versions
    http_value = versions.get_remote_version()
    if http_value == 'unknown':
        return None
    return http_value


def is_in_http_request() -> bool:
    """Whether this code runs on behalf of an HTTP API request."""
    return (is_in_request_context() or _HTTP_REQUEST_ID.get() is not None)


def is_in_request_context() -> bool:
    """Whether this code runs inside a server-side request execution.

    The API server sets the request context (see ``set_request_context``) for
    the duration of a request running on an executor worker; it is unset for
    in-process callers with no request scheduler (e.g. a client, or the jobs
    controller launching in-process). Long-blocking backend paths use this to
    decide whether raising ``exceptions.ExecutionRetryableError`` will be
    handled by the scheduler (parked as WAITING and rescheduled) rather than
    propagating to a caller that cannot reschedule it.
    """
    return context.get_context_var(_REQUEST_ID_KEY) is not None


def get_resume_state() -> Optional[str]:
    """Returns the state a paused run of the current request left, if any.

    See ``resume_state`` of ``exceptions.ExecutionPausedError``.
    """
    return context.get_context_var(_RESUME_STATE_KEY)


def get_current_request_actor() -> Optional[str]:
    """Names who is making the current API request, for audit messages.

    Returns e.g. ``alice (request ID: 2f0c8e2b-...)``, suitable for embedding
    in an event log so a record says who asked for an action and under which
    request. Returns None outside a server-side request execution (see
    ``set_request_context``): an in-process caller has no requesting user or
    request to name.
    """
    if not is_in_request_context():
        return None
    user = get_current_user()
    # The hash is the fallback identity: a display name is not guaranteed
    # (e.g. an identity recorded before names were stored).
    who = user.name or user.id
    return f'{who} (request ID: {get_current_request_id()})'


def get_current_command() -> str:
    """Returns the command related to this operation.

    Normally uses get_pretty_entry_point(), but will use the client command on
    the server side.
    """
    value = context.get_context_var(_CLIENT_COMMAND_KEY)
    if value is not None:
        return value
    return get_pretty_entrypoint_cmd()


def get_current_user() -> 'models.User':
    """Returns the user in current server session."""
    value = context.get_context_var(_USER_KEY)
    if value is not None:
        return value
    value = _CURRENT_AUTH_USER.get()
    if value is not None:
        return value
    return models.User.get_current_user()


def get_current_user_name() -> str:
    """Returns the user name in current server session."""
    name = get_current_user().name
    assert name is not None
    return name


def get_local_user_name() -> str:
    """Returns the user name in local environment.

    This is for backward compatibility where anonymous access is implicitly
    allowed when no authentication method at server-side is configured and
    the username from client environment variable will be used to identify the
    user.
    """
    name = os.getenv(constants.USER_ENV_VAR, getpass.getuser())
    assert name is not None
    return name


def set_current_user(user: 'models.User'):
    """Sets the current user."""
    context.set_context_var('user', user)


def get_current_client_entrypoint(server_entrypoint: str) -> str:
    """Returns the current client entrypoint.

    Gets the client entrypoint from the context, if it is not set, returns the
    server entrypoint.
    """
    value = context.get_context_var(_CLIENT_ENTRYPOINT_KEY)
    if value is not None:
        return value
    return server_entrypoint


def get_using_remote_api_server() -> bool:
    """Returns whether the API server is remote."""
    if os.getenv(constants.USING_REMOTE_API_SERVER_ENV_VAR) is not None:
        return os.getenv(constants.USING_REMOTE_API_SERVER_ENV_VAR,
                         '').lower() in ('true', '1')
    value = context.get_context_var(_USING_REMOTE_API_SERVER_KEY)
    if value is not None:
        return value
    # This gets the right status for the local client.
    # TODO(zhwu): This is to prevent circular import. We should refactor this.
    # pylint: disable=import-outside-toplevel
    from sky.server import common as server_common
    return not server_common.is_api_server_local()


def get_pretty_entrypoint_cmd() -> str:
    """Returns the prettified entry point of this process (sys.argv).

    Example return values:
        $ sky launch app.yaml  # 'sky launch app.yaml'
        $ python examples/app.py  # 'app.py'
    """
    argv = sys.argv
    basename = os.path.basename(argv[0])
    if basename == 'sky':
        # Turn '/.../anaconda/envs/py36/bin/sky' into 'sky', but keep other
        # things like 'examples/app.py'.
        argv[0] = basename

    # Redact sensitive values from secrets arguments
    argv = _redact_secrets_values(argv)
    # Redact the token and the endpoint password of `sky api login`
    argv = _redact_api_login_credentials(argv)

    return shlex.join(argv)


def read_last_n_lines(file_path: str,
                      n: int,
                      chunk_size: int = 8192,
                      encoding: str = 'utf-8',
                      errors: str = 'replace') -> List[str]:
    """Read the last N lines of a file.

    Args:
        file_path: Path to the file to read.
        n: Number of lines to read from the end of the file.
        chunk_size: Size of chunks in bytes.
        encoding: Encoding to use when decoding binary chunks.
        errors: Error handling for decode errors (e.g., 'replace', 'ignore').

    Returns:
        A list of the last N lines, preserving newlines where applicable.
    """

    assert n >= 0, f'n must be non-negative. Got {n}'
    assert chunk_size > 0, f'chunk_size must be positive. Got {chunk_size}'
    assert os.path.exists(file_path), f'File not found: {file_path}'

    if n == 0:
        return []

    try:
        with open(file_path, 'rb') as f:
            # Start reading from the end of the file
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            if file_size == 0:
                return []

            pos = file_size
            lines_found = 0
            chunks = []

            # Read backwards in chunks until we've found at least n newlines
            while pos > 0 and lines_found <= n:
                read_size = min(chunk_size, pos)
                pos -= read_size
                f.seek(pos)
                chunk = f.read(read_size)
                chunks.append(chunk)
                lines_found += chunk.count(b'\n')

            # Combine all chunks in reverse order since we read backwards
            full_bytes = b''.join(reversed(chunks))

            # Split by newline byte. Note: this handles '\n' endings.
            all_lines = full_bytes.split(b'\n')

            # Handle edge case: if file ends with a newline, last element is b''
            if all_lines and all_lines[-1] == b'':
                result_bytes = all_lines[-n - 1:-1]
            else:
                result_bytes = all_lines[-n:]

            # Decode each line and normalize CR/LF endings
            decoded_lines = [
                line.decode(encoding, errors=errors).rstrip('\r') + '\n'
                for line in result_bytes[:-1]
            ]

            # Decode the final line — only add newline if it was present
            last_line = result_bytes[-1].decode(encoding,
                                                errors=errors).rstrip('\r')
            decoded_lines.append(last_line)

            return decoded_lines

    except OSError as e:
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                f'Failed to read last {n} lines from {file_path}: {e}') from e


def _redact_secrets_values(argv: List[str]) -> List[str]:
    """Redact sensitive values from --secret arguments.

    Args:
        argv: Command line arguments

    Returns:
        Modified argv with redacted --secret values, or original argv if any
        error

    Examples:
        ['sky', 'launch', '--secret', 'HF_TOKEN=secret'] ->
        ['sky', 'launch', '--secret', 'HF_TOKEN=<redacted>']

        ['sky', 'launch', '--secret=HF_TOKEN=secret'] ->
        ['sky', 'launch', '--secret=HF_TOKEN=<redacted>']

        ['sky', 'launch', '--secret', 'HF_TOKEN'] ->
        ['sky', 'launch', '--secret', 'HF_TOKEN'] (no change)
    """
    try:
        if not argv:
            return argv or []
        return redact_flag_values(argv, ('--secret',))
    except Exception:  # pylint: disable=broad-except
        # If anything goes wrong with redaction, return original argv
        # This ensures the command can still execute
        return argv or []


def redact_flag_values(argv: List[str], flags: Tuple[str, ...]) -> List[str]:
    """``argv`` with the value of every ``FLAG K=V`` or ``FLAG=K=V`` replaced
    by ``<redacted>``, for each flag in ``flags``. The key is kept, and so is
    a bare ``FLAG K`` (the value comes from the caller's environment).

    Works per token, so a value with spaces or quotes is redacted whole.
    """
    result: List[Any] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if not isinstance(arg, str):
            result.append(arg)
            i += 1
            continue
        if arg in flags and i + 1 < len(argv):
            result.append(arg)
            value = argv[i + 1]
            if isinstance(value, str):
                value = re.sub(r'^([^=]+)=.*',
                               r'\1=<redacted>',
                               value,
                               flags=re.DOTALL)
            result.append(value)
            i += 2
            continue
        flag, sep, value = arg.partition('=')
        if sep and flag in flags:
            arg = flag + '=' + re.sub(
                r'^([^=]+)=.*', r'\1=<redacted>', value, flags=re.DOTALL)
        result.append(arg)
        i += 1
    return result


# The options of `sky api login` whose value is or can hold a credential.
_API_LOGIN_TOKEN_OPTIONS = ('--service-account-token', '--token', '-t')
_API_LOGIN_ENDPOINT_OPTIONS = ('--endpoint', '-e')


def _redact_endpoint_password(endpoint: str) -> str:
    """``[scheme://]user:password@host`` with the password redacted.

    Replaces everything from the first ``:`` after the scheme to the last
    ``@``. This covers a user name that is an email address and a password
    with unescaped special characters, and can hide more than the password
    when the path contains an ``@``. An endpoint without a password is
    returned unchanged.
    """
    scheme, sep, rest = endpoint.partition('://')
    if not sep:
        scheme, rest = '', endpoint
    colon = rest.find(':')
    at = rest.rfind('@')
    if colon < 0 or at < colon:
        return endpoint
    return f'{scheme}{sep}{rest[:colon]}:<redacted>{rest[at:]}'


def _redact_api_login_credentials(argv: List[str]) -> List[str]:
    """Redact the token and the endpoint password of ``sky api login``.

    Covers ``OPTION VALUE``, ``--option=VALUE`` and ``-oVALUE``. Any other
    command is returned unchanged: ``-t`` and ``-e`` mean other things there.

    Args:
        argv: Command line arguments

    Returns:
        A new argv with the values redacted. If anything goes wrong, the
        program name followed by ``<redacted>``, so that a failure cannot
        leave a credential in the result.

    Examples:
        ['sky', 'api', 'login', '--token', 'sky_abc'] ->
        ['sky', 'api', 'login', '--token', '<redacted>']

        ['sky', 'api', 'login', '-e', 'https://user:pw@host'] ->
        ['sky', 'api', 'login', '-e', 'https://user:<redacted>@host']

        ['sky', 'launch', '-t', 'm5.large'] ->
        ['sky', 'launch', '-t', 'm5.large'] (no change)
    """
    if not argv:
        return argv or []
    try:
        subcommand = [arg for arg in argv[1:] if not arg.startswith('-')][:2]
        if subcommand != ['api', 'login']:
            return argv

        def redact(option: str, value: str) -> str:
            if option in _API_LOGIN_TOKEN_OPTIONS:
                return '<redacted>'
            return _redact_endpoint_password(value)

        options = _API_LOGIN_TOKEN_OPTIONS + _API_LOGIN_ENDPOINT_OPTIONS
        result: List[str] = []
        # The option whose value is the next argument, if any.
        value_of: Optional[str] = None
        for arg in argv:
            if value_of is not None:
                result.append(redact(value_of, arg))
                value_of = None
                continue
            if arg in options:
                result.append(arg)
                value_of = arg
                continue
            for option in options:
                # --option=VALUE, or -oVALUE for a short option.
                prefix = option + '=' if option.startswith('--') else option
                if arg.startswith(prefix):
                    arg = prefix + redact(option, arg[len(prefix):])
                    break
            result.append(arg)
        return result
    except Exception:  # pylint: disable=broad-except
        # Redaction must not fail the command, and must not return the
        # arguments unredacted either.
        return argv[:1] + ['<redacted>']


def user_and_hostname_hash() -> str:
    """Returns a string containing <user>-<hostname hash last 4 chars>.

    For uniquefying user clusters on shared-account cloud providers. Also used
    for AWS security group.

    Using uuid.getnode() instead of gethostname() is incorrect; observed to
    collide on Macs.

    NOTE: BACKWARD INCOMPATIBILITY NOTES

    Changing this string will render AWS clusters shown in `sky status`
    unreusable and potentially cause leakage:

    - If a cluster is STOPPED, any command restarting it (`sky launch`, `sky
      start`) will launch a NEW cluster.
    - If a cluster is UP, a `sky launch` command reusing it will launch a NEW
      cluster. The original cluster will be stopped and thus leaked from Sky's
      perspective.
    - `sky down/stop/exec` on these pre-change clusters still works, if no new
      clusters with the same name have been launched.

    The reason is AWS security group names are derived from this string, and
    thus changing the SG name makes these clusters unrecognizable.
    """
    # MD5 only derives a short hostname suffix, not a security use.
    hostname_hash = hashlib.md5(socket.gethostname().encode(),
                                usedforsecurity=False).hexdigest()[-4:]
    return f'{getpass.getuser()}-{hostname_hash}'


def make_decorator(cls, name_or_fn: Union[str, Callable],
                   **ctx_kwargs) -> Callable:
    """Make the cls a decorator.

    class cls:
        def __init__(self, name, **kwargs):
            pass
        def __enter__(self):
            pass
        def __exit__(self, exc_type, exc_value, traceback):
            pass

    Args:
        name_or_fn: The name of the event or the function to be wrapped.
        message: The message attached to the event.
    """
    if isinstance(name_or_fn, str):

        def _wrapper(f):

            @functools.wraps(f)
            def _record(*args, **kwargs):
                with cls(name_or_fn, **ctx_kwargs):
                    return f(*args, **kwargs)

            return _record

        return _wrapper
    else:
        if not inspect.isfunction(name_or_fn):
            raise ValueError(
                'Should directly apply the decorator to a function.')

        @functools.wraps(name_or_fn)
        def _record(*args, **kwargs):
            f = name_or_fn
            func_name = getattr(f, '__qualname__', f.__name__)
            module_name = getattr(f, '__module__', '')
            if module_name:
                full_name = f'{module_name}.{func_name}'
            else:
                full_name = func_name
            with cls(full_name, **ctx_kwargs):
                return f(*args, **kwargs)

        return _record


def retry(method, max_retries=3, initial_backoff=1):
    """Retry a function up to max_retries times with backoff between retries."""

    @functools.wraps(method)
    def method_with_retries(*args, **kwargs):
        backoff = Backoff(initial_backoff)
        try_count = 0
        while try_count < max_retries:
            try:
                return method(*args, **kwargs)
            except Exception as e:  # pylint: disable=broad-except
                try_count += 1
                if try_count < max_retries:
                    logger.warning(f'Caught {e}. Retrying.')
                    time.sleep(backoff.current_backoff())
                else:
                    raise

    return method_with_retries


def class_fullname(cls, skip_builtins: bool = True):
    """Get the full name of a class.

    Example:
        >>> e = sky.exceptions.FetchClusterInfoError()
        >>> class_fullname(e.__class__)
        'sky.exceptions.FetchClusterInfoError'

    Args:
        cls: The class to get the full name.

    Returns:
        The full name of the class.
    """
    module_name = getattr(cls, '__module__', '')
    if not module_name or (module_name == 'builtins' and skip_builtins):
        return cls.__name__
    return f'{cls.__module__}.{cls.__name__}'


def format_exception(e: BaseException, use_bracket: bool = False) -> str:
    """Format an exception to a string.

    Args:
        e: The exception to format.

    Returns:
        A string that represents the exception.
    """
    if use_bracket:
        return f'[{class_fullname(e.__class__)}] {e}'
    return f'{class_fullname(e.__class__)}: {e}'


def remove_color(s: str):
    """Remove color from a string.

    Args:
        s: The string to remove color.

    Returns:
        A string without color.
    """
    return _COLOR_PATTERN.sub('', s)


def remove_file_if_exists(path: Optional[str]):
    """Delete a file if it exists.

    Args:
        path: The path to the file.
    """
    if path is None:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        logger.debug(f'Tried to remove {path} but failed to find it. Skip.')
        pass


def is_wsl() -> bool:
    """Detect if running under Windows Subsystem for Linux (WSL)."""
    return 'microsoft' in platform.uname().release.lower()


def open_browser(url: str) -> bool:
    """Open a URL in the default browser, with WSL support.

    On WSL, Python's webbrowser module tries xdg-open which fails because
    there are no GUI browsers in the Linux environment. This function detects
    WSL and uses Windows-side browser opening instead.

    Returns:
        True if the browser was likely opened successfully, False otherwise.
    """
    if is_wsl():
        # On WSL, use Windows-side browser opening.
        # Try wslview (from wslu package) first, then powershell.exe.
        for cmd in [
            ['wslview', url],
            ['powershell.exe', '/c', 'start', url],
            ['cmd.exe', '/c', 'start', url],
        ]:
            try:
                logger.debug(f'trying to open browser via {cmd}')
                result = subprocess.run(cmd,
                                        capture_output=True,
                                        timeout=10,
                                        check=False)
                if result.returncode == 0:
                    return True
            except FileNotFoundError:
                logger.debug(f'{cmd[0]} failed', exc_info=True)
                continue
            except Exception:  # pylint: disable=broad-except
                logger.debug('failed', exc_info=True)
                continue
        return False

    return webbrowser.open(url)


def find_free_port(start_port: int) -> int:
    """Finds first free local port starting with 'start_port'.

    Returns: a free local port.

    Raises:
      OSError: If no free ports are available.
    """
    for port in range(start_port, 65535):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('', port))
                return port
            except OSError as e:
                logger.debug(f'Error binding port {port}: {e}')
                pass
    raise OSError('No free ports available.')


def is_valid_env_var(name: str) -> bool:
    """Checks if the task environment variable name is valid."""
    return bool(re.fullmatch(_VALID_ENV_VAR_REGEX, name))


def format_float(num: Union[float, int], precision: int = 1) -> str:
    """Formats a float to not show decimal point if it is a whole number

    If it is not a whole number, it will show upto precision decimal point."""
    if isinstance(num, int):
        return str(num)
    return '{:.0f}'.format(num) if num.is_integer() else f'{num:.{precision}f}'


def validate_schema(obj, schema, err_msg_prefix='', skip_none=True):
    """Validates an object against a given JSON schema.

    Args:
        obj: The object to validate.
        schema: The JSON schema against which to validate the object.
        err_msg_prefix: The string to prepend to the error message if
          validation fails.
        skip_none: If True, removes fields with value None from the object
          before validation. This is useful for objects that will never contain
          None because yaml.safe_load() loads empty fields as None.

    Raises:
        ValueError: if the object does not match the schema.
    """
    if skip_none:
        obj = {k: v for k, v in obj.items() if v is not None}
    err_msg = None
    try:
        validator.get_schema_validator()(schema).validate(obj)
    except jsonschema.ValidationError as e:
        if e.validator == 'additionalProperties':
            if tuple(e.schema_path) == ('properties', 'envs',
                                        'additionalProperties'):
                # Hack. Here the error is Task.envs having some invalid keys. So
                # we should not print "unsupported field".
                #
                # This will print something like:
                # 'hello world' does not match any of the regexes: <regex>
                err_msg = (err_msg_prefix +
                           'The `envs` field contains invalid keys:\n' +
                           e.message)
            else:
                err_msg = err_msg_prefix
                assert isinstance(e.schema, dict), 'Schema must be a dictionary'
                known_fields = set(e.schema.get('properties', {}).keys())
                assert isinstance(e.instance,
                                  dict), 'Instance must be a dictionary'
                sub_msgs = []
                for field in e.instance:
                    if field not in known_fields:
                        most_similar_field = difflib.get_close_matches(
                            field, known_fields, 1)
                        if most_similar_field:
                            sub_msgs.append(
                                f'Instead of {field!r}, did you mean '
                                f'{most_similar_field[0]!r}?')
                        else:
                            sub_msgs.append(
                                f'Found unsupported field {field!r}.')
                err_msg += ' '.join(sub_msgs)
        else:
            # When the error came from an anyOf/oneOf branch, jsonschema's
            # default message is the unhelpful "X is not valid under any of
            # the given schemas" with json_path truncated at the branch
            # boundary. best_match recurses into the sub-error context for
            # anyOf/oneOf nodes specifically (see its docstring) and
            # surfaces the deepest, most-specific sub-error.
            best = jsonschema.exceptions.best_match([e])
            message = best.message
            # Object in jsonschema is represented as dict in Python. Replace
            # 'object' with 'dict' for better readability.
            message = message.replace('type \'object\'', 'type \'dict\'')
            # Example e.json_path value: '$.resources'
            err_msg = (err_msg_prefix + message +
                       f'. Check problematic field(s): {best.json_path}')

    if err_msg:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.InvalidSkyPilotConfigError(err_msg)


def get_cleaned_username(username: str = '') -> str:
    """Cleans the username. Underscores are allowed, as we will
     handle it when mapping to the cluster_name_on_cloud in
     common_utils.make_cluster_name_on_cloud.

    Clean up includes:
     1. Making all characters lowercase
     2. Removing any non-alphanumeric characters (excluding hyphens and
        underscores)
     3. Removing any numbers and/or hyphens at the start of the username.
     4. Removing any hyphens at the end of the username
     5. Truncate the username to 63 characters, as requested by GCP labels

    Dots are removed due to: https://cloud.google.com/compute/docs/labeling-resources#requirements # pylint: disable=line-too-long

    e.g. 1SkY-PiLot2- becomes sky-pilot2

    Returns:
      A cleaned username.
    """
    username = username or get_current_user_name()
    username = username.lower()
    username = re.sub(r'[^a-z0-9-_]', '', username)
    username = re.sub(r'^[0-9-]+', '', username)
    username = re.sub(r'-$', '', username)
    username = username[:63]
    return username


# C0 controls, DEL, the C1 control block (U+0080-U+009F, which includes NEL
# U+0085), and the two YAML line-break code points U+2028/U+2029. A value
# carrying any of these can break out of a YAML scalar or a shell line when
# interpolated into a rendered launch script.
_CONTROL_OR_LINE_BREAK_CHARS = frozenset([chr(c) for c in range(0x20)] +
                                         [chr(0x7f)] +
                                         [chr(c) for c in range(0x80, 0xa0)] +
                                         [chr(0x2028), chr(0x2029)])


def contains_control_or_line_break(value: str) -> bool:
    """Whether ``value`` carries a control char or a YAML line-break code point.

    Used at trust boundaries to reject strings that would otherwise escape a
    YAML scalar or a shell line once rendered into a controller launch script.
    """
    return any(c in _CONTROL_OR_LINE_BREAK_CHARS for c in value)


def _yaml_scalar_unsafe_codepoint(codepoint: int) -> bool:
    """Whether a code point, left raw in a double-quoted YAML scalar, would make
    PyYAML's reader reject the whole stream or act as a YAML line break.

    PyYAML allows only tab/LF/CR, U+0020-U+007E, U+0085, U+00A0-U+D7FF,
    U+E000-U+FFFD and U+10000-U+10FFFF in the stream; U+0085/U+2028/U+2029 are
    additionally line breaks that would escape the scalar. ``json.dumps``
    already escapes U+0000-U+001F, so this is the remainder it leaves raw.
    """
    return (0x7f <= codepoint <= 0x9f or 0xd800 <= codepoint <= 0xdfff or
            codepoint in (0x2028, 0x2029, 0xfffe, 0xffff))


def _sky_yaml_scalar(value: Any) -> str:
    """A YAML-safe JSON scalar for an untrusted string in a rendered template.

    Like Jinja's ``tojson`` but ``ensure_ascii=False`` so a non-BMP character
    (e.g. an emoji in a username) stays itself instead of becoming the
    surrogate pair ``ensure_ascii`` emits, which PyYAML rejects at load. Every
    other code point that would make PyYAML's reader reject the stream, or act
    as a YAML line break, is escaped back to a backslash-u escape so the scalar
    loads cleanly and cannot break out of its key/value. The goal is
    containment, not a guaranteed byte-for-byte round-trip: a lone surrogate
    (e.g. from a YAML ``"\\ud800"`` escape) escapes to ``\\udXXX`` and still
    fails under the libyaml ``CSafeLoader``, which is an acceptable load-time
    error rather than an injection.
    """
    text = json.dumps(value, ensure_ascii=False)
    return ''.join('\\u%04x' %
                   ord(ch) if _yaml_scalar_unsafe_codepoint(ord(ch)) else ch
                   for ch in text)


_sky_jinja_env = None


def _get_sky_jinja_env() -> 'jinja2.Environment':
    """A cached Jinja environment carrying SkyPilot's custom filters.

    Built lazily so ``jinja2`` stays a lazy import (CLI import time).
    """
    global _sky_jinja_env
    if _sky_jinja_env is None:
        env = jinja2.Environment()
        env.filters['sky_yaml_scalar'] = _sky_yaml_scalar
        _sky_jinja_env = env
    return _sky_jinja_env


def fill_template(template_ref: str, variables: Dict[str, Any],
                  output_path: str) -> None:
    """Create a file from a Jinja template.

    ``template_ref`` is either a bare filename (resolved against
    ``sky/templates/``) or an absolute path. Plugins ship their own
    templates inside their package and pass an absolute path so they
    don't have to write into SkyPilot's tree.
    """
    assert template_ref.endswith('.j2'), template_ref
    if os.path.isabs(template_ref):
        template_path = template_ref
    else:
        root_dir = os.path.dirname(os.path.dirname(__file__))
        template_path = os.path.join(root_dir, 'templates', template_ref)
    if not os.path.exists(template_path):
        raise FileNotFoundError(f'Template "{template_ref}" does not exist.')
    with open(template_path, 'r', encoding='utf-8') as fin:
        template = fin.read()
    output_path = os.path.abspath(os.path.expanduser(output_path))
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    # Write out yaml config.
    j2_template = _get_sky_jinja_env().from_string(template)
    content = j2_template.render(**variables)
    with open(output_path, 'w', encoding='utf-8') as fout:
        fout.write(content)


def deprecated_function(
        func: Callable,
        name: str,
        deprecated_name: str,
        removing_version: str,
        override_argument: Optional[Dict[str, Any]] = None) -> Callable:
    """Decorator for creating deprecated functions, for backward compatibility.

    It will result in a warning being emitted when the function is used.
    """

    @functools.wraps(func)
    def new_func(*args, **kwargs):
        override_argument_str = ''
        if override_argument:
            override_argument_str = ', '.join(
                f'{k}={v}' for k, v in override_argument.items())
        logger.warning(
            f'Call to deprecated function {deprecated_name}, which will be '
            f'removed in {removing_version}. Please use '
            f'{name}({override_argument_str}) instead.')
        return func(*args, **kwargs)

    return new_func


def truncate_long_string(s: str,
                         max_length: int = 35,
                         truncate_middle: bool = False) -> str:
    """Truncate a string to a maximum length.

    Args:
        s: String to truncate.
        max_length: Maximum length of the truncated string.
        truncate_middle: Whether to truncate in the middle of the string.
            If True, the middle part of the string is replaced with '...'.
            If False, truncation happens at the end preserving whole words.

    Returns:
        Truncated string.
    """
    if len(s) <= max_length:
        return s

    if truncate_middle:
        # Reserve 3 characters for '...'
        if max_length <= 3:
            return '...'

        # Calculate how many characters to keep from beginning and end
        half_length = (max_length - 3) // 2
        remainder = (max_length - 3) % 2

        # Keep one more character at the beginning if max_length - 3 is odd
        start_length = half_length + remainder
        end_length = half_length

        # When end_length is 0, just show the start part and '...'
        if end_length == 0:
            return s[:start_length] + '...'
        return s[:start_length] + '...' + s[-end_length:]

    # Original end-truncation logic
    splits = s.split(' ')
    if len(splits[0]) > max_length:
        return splits[0][:max_length] + '...'  # Use '…'?
    # Truncate on word boundary.
    i = 0
    total = 0
    for i, part in enumerate(splits):
        total += len(part)
        if total >= max_length:
            break
    prefix = ' '.join(splits[:i])
    if len(prefix) < max_length:
        prefix += s[len(prefix):max_length]
    return prefix + '...'


def hash_file(path: str, hash_alg: str) -> 'hashlib._Hash':
    # In python 3.11, hashlib.file_digest is available, but for <3.11 we have to
    # do it manually.
    # This implementation is simplified from the implementation in CPython.
    # TODO(cooperc): Use hashlib.file_digest once we move to 3.11+.
    # Beware of f.read() as some files may be larger than memory.
    with open(path, 'rb') as f:
        file_hash = hashlib.new(hash_alg)
        buf = bytearray(2**18)
        view = memoryview(buf)
        while True:
            size = f.readinto(buf)
            if size == 0:
                # EOF
                break
            file_hash.update(view[:size])
        return file_hash


def is_port_available(port: int, reuse_addr: bool = True) -> bool:
    """Check if a TCP port is available for binding on localhost.

    Args:
        port: The port number to check.
        reuse_addr: If True, sets SO_REUSEADDR socket option to allow reusing
            ports in TIME_WAIT state. Servers like multiprocessing.Manager set
            SO_REUSEADDR by default to accelerate restart. The option should be
            coordinated in check.

    Returns:
        bool: True if the port is available for binding, False otherwise.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if reuse_addr:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('localhost', port))
            return True
        except OSError:
            return False


def get_cpu_count() -> int:
    """Get the number of CPUs, with cgroup awareness."""
    # This env-var is kept since it is still useful for limiting the resource
    # of SkyPilot in non-containerized environments.
    cpu_count = os.getenv('SKYPILOT_POD_CPU_CORE_LIMIT')
    if cpu_count is not None:
        try:
            return int(float(cpu_count))
        except ValueError as e:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Failed to parse the number of CPUs from {cpu_count}'
                ) from e
    return _cpu_count()


def get_mem_size_gb() -> float:
    """Get the memory size in GB, with cgroup awareness."""
    mem_size = os.getenv('SKYPILOT_POD_MEMORY_GB_LIMIT')
    if mem_size is not None:
        try:
            return float(mem_size)
        except ValueError as e:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Failed to parse the memory size from {mem_size} (GB)'
                ) from e
    mem_size = os.getenv('SKYPILOT_POD_MEMORY_BYTES_LIMIT')
    if mem_size is not None:
        try:
            return float(mem_size) / (1024**3)
        except ValueError as e:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Failed to parse the memory size from {mem_size} (bytes)'
                ) from e
    return _mem_size_gb()


def _cpu_count() -> int:
    # host cpu cores (logical)
    cpu = psutil.cpu_count()
    # cpu affinity on Linux
    if hasattr(os, 'sched_getaffinity'):
        # just for safe, length of CPU set should always <= logical cpu cores
        cpu = min(cpu, len(os.sched_getaffinity(0)))
    cgroup_cpu = _get_cgroup_cpu_limit()
    if cgroup_cpu is not None:
        cpu = min(cpu, int(cgroup_cpu))
    return cpu


def _mem_size_gb() -> float:
    # host memory limit
    mem = psutil.virtual_memory().total
    cgroup_mem = _get_cgroup_memory_limit()
    if cgroup_mem is not None:
        mem = min(mem, cgroup_mem)
    return mem / (1024**3)


# Refer to:
# - https://docs.kernel.org/admin-guide/cgroup-v1/index.html
# - https://docs.kernel.org/admin-guide/cgroup-v2.html
# for the standards of handler files in cgroupv1 and v2.
# Since all those paths are well-known standards that are unlikely to change,
# we use string literals instead of defining extra constants.
def _get_cgroup_cpu_limit() -> Optional[float]:
    """Return cpu limit from cgroups in cores.

    Returns:
        The cpu limit in cores as a float (can be fractional), or None if there
        is no limit in cgroups.
    """
    try:
        if _is_cgroup_v2():
            with open('/sys/fs/cgroup/cpu.max', 'r', encoding='utf-8') as f:
                quota_str, period_str = f.read().strip().split()
                if quota_str == 'max':
                    return None
                quota = float(quota_str)
                period = float(period_str)
                return quota / period if quota > 0 else None
        else:
            # cgroup v1
            with open('/sys/fs/cgroup/cpu/cpu.cfs_quota_us',
                      'r',
                      encoding='utf-8') as f:
                quota = float(f.read().strip())
            with open('/sys/fs/cgroup/cpu/cpu.cfs_period_us',
                      'r',
                      encoding='utf-8') as f:
                period = float(f.read().strip())
            # Return unlimited if cpu quota is not set.
            # Note that we do not use cpu.shares since it is a relative weight
            # instead of a hard limit. It is okay to get CPU throttling under
            # high contention. And unlimited enables the server to use as much
            # CPU as available if there is no contention.
            return quota / period if (quota > 0 and period > 0) else None
    except (OSError, ValueError):
        return None


def _get_cgroup_memory_limit() -> Optional[int]:
    """Return memory limit from cgroups in bytes.

    Returns:
        The memory limit in bytes, or None if there is no limit in cgroups.
    """
    try:
        path = ('/sys/fs/cgroup/memory.max' if _is_cgroup_v2() else
                '/sys/fs/cgroup/memory/memory.limit_in_bytes')
        with open(path, 'r', encoding='utf-8') as f:
            value = f.read().strip()
            if value == 'max' or not value:
                return None
            limit = int(value)
            return limit if limit > 0 else None
    except (OSError, ValueError):
        return None


def _is_cgroup_v2() -> bool:
    """Return True if the environment is running cgroup v2."""
    return os.path.isfile('/sys/fs/cgroup/cgroup.controllers')


def removeprefix(string: str, prefix: str) -> str:
    if string.startswith(prefix):
        return string[len(prefix):]
    return string


# jemalloc's MALLCTL_ARENAS_ALL: the arena index that addresses all arenas.
_JEMALLOC_PURGE_ALL_ARENAS = b'arena.4096.purge'


def get_jemalloc_mallctl(process: Any) -> Optional[Any]:
    """jemalloc's mallctl() when jemalloc is the process allocator, else None.

    `process` is the process's global symbol namespace, ctypes.CDLL(None).
    mallctl resolves when jemalloc is the process allocator, for example
    preloaded with LD_PRELOAD. Check this before calling glibc's malloc
    functions: with jemalloc preloaded they still resolve, but act on glibc's
    own, unused heap. The returned function has its argument and result
    types set.
    """
    mallctl = getattr(process, 'mallctl', None)
    if mallctl is None:
        return None
    mallctl.argtypes = [
        ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_size_t
    ]
    mallctl.restype = ctypes.c_int
    return mallctl


@functools.lru_cache(maxsize=1)
def _get_free_memory_returner() -> Optional[Callable[[], int]]:
    """Returns a function that returns freed heap memory to the OS.

    Uses jemalloc's purge when jemalloc is the process allocator (e.g.
    preloaded via LD_PRELOAD), where glibc's malloc_trim is a no-op, and
    glibc's malloc_trim otherwise.
    """
    if not sys.platform.startswith('linux'):
        return None
    process = ctypes.CDLL(None)
    mallctl = get_jemalloc_mallctl(process)
    if mallctl is not None:
        return lambda: mallctl(_JEMALLOC_PURGE_ALL_ARENAS, None, None, None, 0)
    malloc_trim = getattr(process, 'malloc_trim', None)
    if malloc_trim is None:
        # Not glibc, e.g. musl (alpine).
        return None
    return lambda: malloc_trim(0)


def release_memory() -> None:
    """Release the process memory"""
    # Do the best effort to release the python heap first, so that the
    # allocator has more free memory to return.
    try:
        gc.collect()
        returner = _get_free_memory_returner()
        if returner is not None:
            returner()
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to release memory: '
                     f'{format_exception(e)}')


def base64_url_encode(data: bytes) -> str:
    """Base64url encode data without padding.

    Uses URL-safe alphabet (- and _ instead of + and /) and strips padding
    to avoid URL encoding issues with = characters.
    """
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def compute_code_challenge(code_verifier: str) -> str:
    """Compute a code_challenge from code_verifier using SHA256.

    Used in the CLI login flow for CSRF protection. The CLI generates a
    random code_verifier, computes the challenge, and sends the challenge
    to the server. Later, the CLI proves it initiated the request by
    providing the original verifier which the server hashes to verify.
    """
    digest = hashlib.sha256(code_verifier.encode('utf-8')).digest()
    return base64_url_encode(digest)


def merge_node_names_lineage(
        existing_json: Optional[str],
        current_names: Optional[List[str]]) -> Optional[str]:
    """Merge current node names into the existing node name lineage.

    The node_names column stores a JSON list of lists. Each inner list
    represents one node (head first, then workers) and contains the
    lineage of names that have been assigned to that node over time
    (e.g. across recovery events). Each inner list is capped at
    constants.MAX_NODE_NAME_LINEAGE entries.

    Args:
        existing_json: JSON string of list-of-lists from the DB, or None.
        current_names: List of current node names (head first), or None.

    Returns:
        JSON string of list-of-lists with lineage updated, or None.
    """
    if current_names is None:
        return existing_json

    existing: List[List[str]] = []
    if existing_json is not None:
        try:
            parsed = json.loads(existing_json)
            if isinstance(parsed, list):
                existing = parsed
        except (json.JSONDecodeError, TypeError):
            pass

    result: List[List[str]] = []
    for i, name in enumerate(current_names):
        if i < len(existing) and isinstance(existing[i], list):
            lineage = list(existing[i])
            # Only append if name is valid and different from last entry
            if name and (not lineage or lineage[-1] != name):
                lineage.append(name)
            # Cap at max lineage length
            if len(lineage) > constants.MAX_NODE_NAME_LINEAGE:
                lineage = lineage[-constants.MAX_NODE_NAME_LINEAGE:]
        else:
            lineage = [name] if name else []
        result.append(lineage)

    return json.dumps(result) if result else None


def get_display_node_names(node_names_json: Optional[str]) -> Optional[str]:
    """Extract display node names from the lineage JSON.

    Takes the last entry from each inner list (the most recent name for
    each node) and returns them as a comma-separated string.

    Args:
        node_names_json: JSON string of list-of-lists, or None.

    Returns:
        Comma-separated string of current node names, or None.
    """
    if node_names_json is None:
        return None

    try:
        lineage = json.loads(node_names_json)
        if not isinstance(lineage, list):
            # Backward compat: might be old comma-separated format
            return node_names_json
        names = []
        for node_lineage in lineage:
            if isinstance(node_lineage, list) and node_lineage:
                names.append(node_lineage[-1])
            elif isinstance(node_lineage, str):
                # Backward compat: flat list of strings
                names.append(node_lineage)
        return ','.join(names) if names else None
    except (json.JSONDecodeError, TypeError):
        # Backward compat: return as-is if not valid JSON
        return node_names_json


def atomic_write_text(path: str, content: str, mode: int = 0o644) -> None:
    """Write text to ``path`` atomically using tmp + rename.

    On shared filesystems (NFS / EFS / k8s PVC) ``open(path, 'w')`` (which
    uses ``O_TRUNC``) creates a window where readers on other nodes can
    observe a zero-byte or partially-written file.  ``rename()`` is atomic
    across the common shared FS implementations, so writers stage the
    content to a sibling tmp file under the same directory and then rename
    it into place; readers always see either the old inode or the new
    inode, never a torn write.

    The tmp file's basename is prefixed with a dot so that glob patterns
    like ``Include ~/.sky/generated/ssh/*`` (which by default skip
    dotfiles) do not pick up an in-progress tmp file.

    On any failure -- including SIGINT / SystemExit during the write --
    the tmp file is removed via ``try/finally`` so we do not leak dotfile
    fragments into the destination directory.  The original exception is
    propagated unchanged.

    Args:
        path: The destination file path.  The parent directory must
            already exist.
        content: The text content to write.  Encoded as UTF-8.
        mode: The Unix file permission bits to apply to the destination
            file.  Defaults to 0o644.
    """
    parent_dir = os.path.dirname(path) or '.'
    fd, tmp_path = tempfile.mkstemp(prefix='.', suffix='.tmp', dir=parent_dir)
    success = False
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
        # mkstemp creates with mode 0o600; chmod to the requested mode.
        os.chmod(tmp_path, mode)
        os.rename(tmp_path, path)
        success = True
    finally:
        if not success:
            try:
                os.remove(tmp_path)
            except FileNotFoundError:
                pass


# errno values link() raises on a filesystem without hard links.
_LINK_UNSUPPORTED_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK})


def atomic_create_text(path: str, content: str, mode: int = 0o644) -> bool:
    """Create ``path`` with ``content`` unless it already exists.

    Like ``atomic_write_text``, the content is staged to a sibling tmp file,
    so a reader never sees a torn file. But the tmp file is linked into
    place rather than renamed over the destination: ``link()`` fails with
    EEXIST when the destination exists, so an existing file is never
    replaced, even when several processes race to create the same path.
    That matters on a shared filesystem (NFS / EFS): replacing a file, even
    by rename, fails a reader on another host that holds a handle to the old
    file (ESTALE) or whose lookup of the path races the replacement.

    On a filesystem without hard links (``link()`` raises EPERM, ENOTSUP,
    EXDEV, ...) the tmp file is renamed into place if the destination is
    still absent, which can replace a file created in between.

    Args:
        path: The destination file path. The parent directory must already
            exist.
        content: The text content to write. Encoded as UTF-8.
        mode: The Unix file permission bits to apply to the destination
            file. Defaults to 0o644.

    Returns:
        True if this call created the file, False if it already existed.
    """
    parent_dir = os.path.dirname(path) or '.'
    fd, tmp_path = tempfile.mkstemp(prefix='.', suffix='.tmp', dir=parent_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
        # mkstemp creates with mode 0o600; chmod to the requested mode.
        os.chmod(tmp_path, mode)
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            return False
        except OSError as e:
            if e.errno not in _LINK_UNSUPPORTED_ERRNOS:
                raise
            if os.path.exists(path):
                return False
            os.rename(tmp_path, path)
        return True
    finally:
        # After a link the tmp name is a second name for the file; after a
        # rename or a failure it is gone or a fragment. Remove it either way.
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass


def check_page(limit: Optional[int], has_cursor: bool) -> None:
    """Raises ValueError for a page size below 1 or a cursor without one."""
    if limit is not None and limit < 1:
        raise ValueError(f'Limit must be at least 1, got {limit}')
    if has_cursor and limit is None:
        raise ValueError('A cursor requires limit.')
