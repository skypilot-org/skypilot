"""SkyPilot API Server configuration."""

import dataclasses
import enum
import functools
import math
import os
from typing import Literal, Optional

from sky import sky_logging
from sky.server import constants as server_constants
from sky.server import daemons
from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import env_options
from sky.utils import yaml_utils

# Constants based on profiling the peak memory usage while serving various
# sky commands. These estimation are highly related to usage patterns
# (clouds enabled, type of requests, etc. see `tests/load_tests` for details.),
# the profiling covers major clouds and common usage patterns. For user has
# deviated usage pattern, they can override the default estimation by
# environment variables.
# NOTE(dev): update these constants for each release according to the load
# test results.
# TODO(aylei): maintaining these constants is error-prone, we may need to
# automatically tune parallelism at runtime according to system usage stats
# in the future.
# TODO(luca): The future is now! ^^^
LONG_WORKER_MEM_GB = 0.4
SHORT_WORKER_MEM_GB = 0.3
SERVER_WORKER_MEM_GB = 0.4
# Budgeted for each heavy request process; heavy requests read the whole
# stored history and peak at several GB on large deployments.
HEAVY_WORKER_MEM_GB = 2.0
# To control the number of long workers.
_CPU_MULTIPLIER_FOR_LONG_WORKERS = 2
# Limit the number of long workers of local API server, since local server is
# typically:
# 1. launched automatically in an environment with high resource contention
#    (e.g. Laptop)
# 2. used by a single user
_MAX_LONG_WORKERS_LOCAL = 4
# Percentage of memory for long requests
# from the memory reserved for SkyPilot.
# This is to reserve some memory for short requests.
_MAX_MEM_PERCENT_FOR_BLOCKING = 0.6
# Minimal number of long workers to ensure responsiveness.
_MIN_LONG_WORKERS = 1
# Minimal number of idle short workers to ensure responsiveness.
_MIN_IDLE_SHORT_WORKERS = 1

# Default number of burstable workers for local API server. A heuristic number
# that is large enough for most local cases.
# TODO(aylei): the number of burstable workers should be auto-tuned based on the
# system usage stats.
_BURSTABLE_WORKERS_FOR_LOCAL = 1024

SERVER_CONFIG_PATH = '~/.sky/.server.yaml'

_DEFAULT_HEADER_NAME = 'X-Auth-Request-Email'
_DEFAULT_IDENTITY_CLAIM = 'sub'

logger = sky_logging.init_logger(__name__)


class QueueBackend(enum.Enum):
    # Local queue backend serves queues in each process locally, which has
    # lower resource usage but the consumer must be in the same process, i.e.
    # this only works in single-process mode.
    LOCAL = 'local'
    # Multi-process queue backend starts a dedicated process for serving queues.
    MULTIPROCESSING = 'multiprocessing'
    # TODO(zhwu): we can add redis backend in the future.


@dataclasses.dataclass
class WorkerConfig:
    garanteed_parallelism: int
    burstable_parallelism: int
    num_db_connections_per_worker: int


@dataclasses.dataclass
class ServerConfig:
    num_server_workers: int
    long_worker_config: WorkerConfig
    short_worker_config: WorkerConfig
    num_db_connections_per_worker: int
    queue_backend: QueueBackend
    # Heavy requests run one per process and the process exits afterwards, so
    # the pool is burst-only. Zero processes run heavy requests as short ones.
    heavy_worker_config: WorkerConfig = dataclasses.field(
        default_factory=lambda: WorkerConfig(garanteed_parallelism=0,
                                             burstable_parallelism=0,
                                             num_db_connections_per_worker=0))


def compute_server_config(deploy: bool,
                          max_db_connections: Optional[int] = None,
                          quiet: bool = False,
                          reserved_memory_mb: Optional[float] = None,
                          check_min_pools_fit: bool = False) -> ServerConfig:
    """Compute the server config based on environment.

    With ``check_min_pools_fit``, raises ValueError if overridden per-worker
    memory estimates leave no room for the minimum pools.

    We have different assumptions for the resources in different deployment
    modes, which leads to different worker setups:

    - Deployment mode (deploy=True), we assume the resources are dedicated to
      the API server and the resources will be tuned for serious use cases, so:
      - Use multiprocessing queue backend and dedicated workers processes to
        avoid GIL contention.
      - Parallelism (number of executor processes) is fixed and executor
        processes have same lifecycle with the server, which ensures
        best-effort cache reusing and stable resources consumption.
      - Reject to start in low resource environments, to avoid flaky
        deployments.
    - Local mode (deploy=False), we assume the server is running in a shared
      environment (e.g. laptop) and users typically do not pay attention to
      the resource setup of the server. Moreover, existing users may expect
      some consistent behaviors with old versions, i.e. before API server was
      introduced, so:
      - The max number of long-running executor processes are limited, to avoid
        high memory consumption when the server is idle.
      - Allow burstable workers to handle requests when all long-running
        workers are busy, which mimics the behavior of local sky CLI before
        API server was introduced.
      - Works in low resources environments, and further reduce the memory
        consumption in low resource environments.

    Note that there is still significant overhead for SDK users when migrate to
    local API server. Since the users are free to run sky operations in Threads
    when using SDK but all client operations will occupy at least one worker
    process after API server was introduced.
    """
    cpu_count = common_utils.get_cpu_count()
    logger.debug(f'CPU count: {cpu_count}')
    mem_size_gb = common_utils.get_mem_size_gb()
    if reserved_memory_mb is not None:
        mem_size_gb -= (reserved_memory_mb / 1024)
    logger.debug(f'Memory size: {mem_size_gb}GB')
    num_server_workers = cpu_count if deploy else 1
    if env_options.Options.MEMORY_AWARE_WORKER_SIZING.get():
        # Server workers are resident for the lifetime of the API server. The
        # pools already hold back _min_avail_mem_gb(), which is what covered
        # them before, so only the excess comes off the top. In deployment mode
        # the workers are children of a parent process that stays resident too.
        resident = (num_server_workers + 1) if deploy else num_server_workers
        excess = max(0.0,
                     resident * server_worker_mem_gb() - _min_avail_mem_gb())
        mem_size_gb = max(0.0, mem_size_gb - excess)
        logger.debug(f'Memory size for executor pools: {mem_size_gb}GB')
    # An explicit count wins over the derived one; the derived short count
    # still budgets against whatever long count is in effect. The short-pool
    # floor is checked once at startup, see validate_explicit_worker_counts().
    explicit_long = explicit_process_count(
        constants.ENV_VAR_SERVER_LONG_WORKERS, minimum=_MIN_LONG_WORKERS)
    explicit_short = explicit_process_count(
        constants.ENV_VAR_SERVER_SHORT_WORKERS, minimum=1)
    heavy_workers = heavy_worker_count()
    # A derived long pool leaves room for the short pool's minimum and the heavy
    # workers, unless the short pool is pinned or the server is local.
    min_short = (None
                 if explicit_short is not None else _get_min_short_workers())
    min_pools_mem_gb = 0.0
    if deploy and min_short is not None:
        min_pools_mem_gb = (min_short * short_worker_mem_gb() +
                            heavy_workers * heavy_worker_mem_gb())
    if explicit_long is not None:
        max_parallel_for_long = explicit_long
    else:
        max_parallel_for_long = _max_long_worker_parallism(
            cpu_count,
            mem_size_gb,
            local=not deploy,
            reserved_mem_gb=min_pools_mem_gb)
    if explicit_short is not None:
        max_parallel_for_short = explicit_short
    else:
        assert min_short is not None
        max_parallel_for_short = _max_short_worker_parallism(
            mem_size_gb, max_parallel_for_long, heavy_workers, min_short)
        if deploy and check_min_pools_fit:
            _check_min_pools_fit(mem_size_gb, max_parallel_for_long, min_short,
                                 heavy_workers, quiet)
    queue_backend = QueueBackend.MULTIPROCESSING
    burstable_parallel_for_long = 0
    burstable_parallel_for_short = 0
    # if num_db_connections_per_worker is 0, server will use NullPool
    # to conserve the number of concurrent db connections.
    # This could lead to performance degradation.
    num_db_connections_per_worker = 0

    # +1 for the event loop running the main process
    # and gc daemons in the '__main__' body of sky/server/server.py
    max_parallel_all_workers = (max_parallel_for_long + max_parallel_for_short +
                                heavy_workers + num_server_workers + 1)

    if not deploy:
        # For local mode, use local queue backend since we only run 1 uvicorn
        # worker in local mode and no multiprocessing is needed.
        queue_backend = QueueBackend.LOCAL
        # Enable burstable workers for local API server.
        burstable_parallel_for_long = _BURSTABLE_WORKERS_FOR_LOCAL
        burstable_parallel_for_short = _BURSTABLE_WORKERS_FOR_LOCAL
        # Runs in low resource mode if the available memory is less than
        # server_constants.MIN_AVAIL_MEM_GB.
        if not deploy and mem_size_gb < _min_avail_mem_gb():
            # Permanent worker process may have significant memory consumption
            # (~350MB per worker) after running commands like `sky check`, so we
            # don't start any permanent workers in low resource local mode. This
            # mimics the behavior of local sky CLI before API server was
            # introduced, where the CLI will start new process everytime and
            # never reject to start due to resource constraints.
            # Note that the refresh daemon will still occupy one worker
            # permanently because it never exits.
            if explicit_long is None:
                max_parallel_for_long = 0
            if explicit_short is None:
                max_parallel_for_short = 0
            if not quiet:
                logger.warning(
                    'SkyPilot API server will run in low resource mode because '
                    'the available memory is less than '
                    f'{server_constants.MIN_AVAIL_MEM_GB}GB.')
    elif max_db_connections is not None:
        if max_parallel_all_workers > max_db_connections:
            if not quiet:
                logger.warning(
                    f'Max parallel all workers ({max_parallel_all_workers}) '
                    'is greater than max db connections '
                    f'({max_db_connections}). Increase the number of max db '
                    f'connections to at least {max_parallel_all_workers} for '
                    'optimal performance.')
        else:
            num_db_connections_per_worker = 1

    if not quiet:
        long_source = _sizing_source(explicit_long,
                                     constants.ENV_VAR_SERVER_LONG_WORKERS)
        short_source = _sizing_source(explicit_short,
                                      constants.ENV_VAR_SERVER_SHORT_WORKERS)
        logger.info(
            f'SkyPilot API server will start {num_server_workers} server '
            f'processes with {max_parallel_for_long} background workers for '
            f'long requests ({long_source}) and will allow at max '
            f'{max_parallel_for_short} short requests in parallel '
            f'({short_source}) and {heavy_workers} heavy requests in '
            'parallel.')
    return ServerConfig(
        num_server_workers=num_server_workers,
        queue_backend=queue_backend,
        long_worker_config=WorkerConfig(
            garanteed_parallelism=max_parallel_for_long,
            burstable_parallelism=burstable_parallel_for_long,
            num_db_connections_per_worker=num_db_connections_per_worker),
        short_worker_config=WorkerConfig(
            garanteed_parallelism=max_parallel_for_short,
            burstable_parallelism=burstable_parallel_for_short,
            num_db_connections_per_worker=num_db_connections_per_worker),
        num_db_connections_per_worker=num_db_connections_per_worker,
        heavy_worker_config=WorkerConfig(
            garanteed_parallelism=0,
            burstable_parallelism=heavy_workers,
            num_db_connections_per_worker=num_db_connections_per_worker),
    )


def heavy_worker_count() -> int:
    """Processes per API server that run heavy requests; 0 when disabled.

    Raises:
        ValueError: if the variable is set but is not a non-negative integer.
    """
    count = explicit_process_count(constants.ENV_VAR_SERVER_HEAVY_WORKERS,
                                   minimum=0)
    return count or 0


def server_worker_mem_gb() -> float:
    """Memory one API server worker process is expected to hold, in GB.

    Raises:
        ValueError: if the override is set but is not a positive number.
    """
    env_var = constants.ENV_VAR_SERVER_UVICORN_WORKER_MEM_GB
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return SERVER_WORKER_MEM_GB
    try:
        mem_gb = float(raw)
    except ValueError:
        raise ValueError(f'{env_var}={raw!r} is not a number of GB.') from None
    if not math.isfinite(mem_gb) or mem_gb <= 0:
        raise ValueError(f'{env_var}={raw!r} must be greater than 0.')
    return mem_gb


def long_worker_mem_gb() -> float:
    """Assumed memory of one long executor process, in GB."""
    return _worker_mem_gb(constants.ENV_VAR_SERVER_LONG_WORKER_MEM_GB,
                          LONG_WORKER_MEM_GB)


def short_worker_mem_gb() -> float:
    """Assumed memory of one short executor process, in GB."""
    return _worker_mem_gb(constants.ENV_VAR_SERVER_SHORT_WORKER_MEM_GB,
                          SHORT_WORKER_MEM_GB)


def heavy_worker_mem_gb() -> float:
    """Assumed memory of one heavy executor process, in GB."""
    return _worker_mem_gb(constants.ENV_VAR_SERVER_HEAVY_WORKER_MEM_GB,
                          HEAVY_WORKER_MEM_GB)


def _worker_mem_gb(env_var: str, default: float) -> float:
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return default
    try:
        mem_gb = float(raw)
    except ValueError:
        raise ValueError(f'{env_var}={raw!r} is not a number of GB.') from None
    if not math.isfinite(mem_gb) or mem_gb <= 0:
        raise ValueError(f'{env_var}={raw!r} must be greater than 0.')
    return mem_gb


def explicit_process_count(env_var: str,
                           minimum: int,
                           maximum: Optional[int] = None) -> Optional[int]:
    """The process count set in ``env_var``, None when it is unset.

    Raises:
        ValueError: if the variable is set but is not an integer within
            [``minimum``, ``maximum``]. A misconfigured pool is refused at
            startup rather than clamped, since clamping would quietly give
            the deployment a pool it did not ask for.
    """
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return None
    try:
        count = int(raw)
    except ValueError:
        raise ValueError(
            f'{env_var}={raw!r} is not an integer number of processes.'
        ) from None
    if count < minimum:
        raise ValueError(f'{env_var}={raw!r} must be at least {minimum}.')
    if maximum is not None and count > maximum:
        raise ValueError(f'{env_var}={raw!r} must be at most {maximum}.')
    return count


def validate_explicit_worker_counts() -> None:
    """Checks the explicit long and short pool sizes against their bounds.

    Called once at server startup; compute_server_config() only parses the
    values, since it also runs on request paths.

    The per-worker memory estimates are checked too: with pinned pools they
    are otherwise first read when sizing consolidation-mode controllers.

    Raises:
        ValueError: if a value is not an integer or is below its floor, or a
            memory estimate is not a positive number.
    """
    explicit_process_count(constants.ENV_VAR_SERVER_LONG_WORKERS,
                           minimum=_MIN_LONG_WORKERS)
    short = explicit_process_count(constants.ENV_VAR_SERVER_SHORT_WORKERS,
                                   minimum=1)
    heavy_worker_count()
    long_worker_mem_gb()
    short_worker_mem_gb()
    heavy_worker_mem_gb()
    if short is not None:
        floor = _min_pinned_short_workers()
        if short < floor:
            raise ValueError(
                f'{constants.ENV_VAR_SERVER_SHORT_WORKERS}={short} must be at '
                f'least {floor}: one idle worker plus one per internal request '
                'daemon, enabled or not.')


def _min_pinned_short_workers() -> int:
    """Floor for an explicit short pool: one idle worker plus every daemon.

    Counts daemons whether or not they are enabled now. A uvicorn worker
    restart schedules any daemon the live config has enabled since startup,
    and a pinned pool does not grow to make room for it.
    """
    return _MIN_IDLE_SHORT_WORKERS + len(daemons.INTERNAL_REQUEST_DAEMONS)


def _sizing_source(explicit: Optional[int], env_var: str) -> str:
    return f'from {env_var}' if explicit is not None else 'derived'


def _min_avail_mem_gb() -> float:
    """The memory SkyPilot tries not to use, to prevent OOM."""
    # pylint: disable=import-outside-toplevel
    import sky.jobs.utils as job_utils
    return (server_constants.MIN_AVAIL_MEM_GB_CONSOLIDATION_MODE
            if job_utils.is_consolidation_mode() else
            server_constants.MIN_AVAIL_MEM_GB)


def _max_long_worker_parallism(cpu_count: int,
                               mem_size_gb: float,
                               local=False,
                               reserved_mem_gb: float = 0.0) -> int:
    """Max parallelism for long workers, leaving ``reserved_mem_gb`` free."""
    # Reserve min available memory to avoid OOM.
    available_mem = max(0, mem_size_gb - _min_avail_mem_gb())
    cpu_based_max_parallel = cpu_count * _CPU_MULTIPLIER_FOR_LONG_WORKERS
    mem_based_max_parallel = int(available_mem * _MAX_MEM_PERCENT_FOR_BLOCKING /
                                 long_worker_mem_gb())
    fit_based_max_parallel = int(
        max(0, available_mem - reserved_mem_gb) / long_worker_mem_gb())
    n = max(
        _MIN_LONG_WORKERS,
        min(cpu_based_max_parallel, mem_based_max_parallel,
            fit_based_max_parallel))
    if local:
        return min(n, _MAX_LONG_WORKERS_LOCAL)
    return n


def _check_min_pools_fit(mem_size_gb: float, long_workers: int, min_short: int,
                         heavy_workers: int, quiet: bool) -> None:
    """Raises if overridden estimates leave no room for the minimum pools.

    With the built-in estimates it only warns, so existing deployments still
    start.
    """
    usable_mem = max(0.0, mem_size_gb - _min_avail_mem_gb())
    needed_mem = (long_workers * long_worker_mem_gb() +
                  min_short * short_worker_mem_gb() +
                  heavy_workers * heavy_worker_mem_gb())
    # Tolerates float rounding of estimates that add up to the budget exactly.
    if needed_mem <= usable_mem + 1e-6:
        return
    message = (
        f'{long_workers} long, {min_short} short and {heavy_workers} heavy '
        f'executor workers need {needed_mem:.1f}GB but {usable_mem:.1f}GB is '
        'usable. Give the API server '
        f'{math.ceil((needed_mem - usable_mem) * 10) / 10}GB more memory or '
        'lower the per-worker memory estimates.')
    overrides = [
        constants.ENV_VAR_SERVER_LONG_WORKER_MEM_GB,
        constants.ENV_VAR_SERVER_SHORT_WORKER_MEM_GB
    ]
    if heavy_workers:
        overrides.append(constants.ENV_VAR_SERVER_HEAVY_WORKER_MEM_GB)
    if any(os.environ.get(env_var, '').strip() for env_var in overrides):
        raise ValueError(message)
    if not quiet:
        logger.warning(message)


def _get_min_short_workers() -> int:
    """Min number of short workers."""
    daemon_count = 0
    for daemon in daemons.INTERNAL_REQUEST_DAEMONS:
        if not daemon.should_skip():
            daemon_count += 1
    return _MIN_IDLE_SHORT_WORKERS + daemon_count


def _max_short_worker_parallism(mem_size_gb: float,
                                long_worker_parallism: int,
                                heavy_worker_parallelism: int = 0,
                                min_short_workers: Optional[int] = None) -> int:
    """Max parallelism for short workers."""
    if min_short_workers is None:
        min_short_workers = _get_min_short_workers()
    # Reserve memory for long and heavy workers and min available memory.
    reserved_mem = (_min_avail_mem_gb() +
                    (long_worker_parallism * long_worker_mem_gb()) +
                    (heavy_worker_parallelism * heavy_worker_mem_gb()))
    available_mem = max(0, mem_size_gb - reserved_mem)
    n = max(min_short_workers, int(available_mem / short_worker_mem_gb()))
    return n


def _get_server_config_schema() -> dict:
    """Returns the schema for validating ~/.sky/server.yaml.

    This configuration file is used by the API server to configure
    authentication and other server-specific settings.
    """
    external_proxy_schema = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'enabled': {
                'type': 'boolean',
            },
            'header_name': {
                'type': 'string',
            },
            'header_format': {
                'type': 'string',
                'enum': ['plaintext', 'jwt'],
            },
            'jwt_identity_claim': {
                'type': 'string',
            },
            'groups_header_name': {
                'type': 'string',
            },
        },
    }

    auth_schema = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'external_proxy': external_proxy_schema,
        },
    }

    return {
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'auth': auth_schema,
        },
    }


@dataclasses.dataclass
class ExternalProxyConfig:
    """Configuration for external authentication proxy.

    Attributes:
        enabled: Whether external proxy authentication is enabled.
        header_name: The HTTP header containing user identity.
        header_format: The format of the header value ('plaintext' or 'jwt').
        jwt_identity_claim: The JWT claim containing user identity (only used
            when header_format is 'jwt').
    """
    enabled: bool = False
    header_name: str = _DEFAULT_HEADER_NAME
    header_format: Literal['plaintext', 'jwt'] = 'plaintext'
    jwt_identity_claim: str = _DEFAULT_IDENTITY_CLAIM
    groups_header_name: Optional[str] = None


def load_server_config() -> config_utils.Config:
    """Load server configuration from ~/.sky/server.yaml.

    Returns:
        A Config object containing the server configuration.
    """
    config_path = runtime_utils.expanduser(SERVER_CONFIG_PATH)
    if not os.path.exists(config_path):
        return config_utils.Config()

    config_data = yaml_utils.read_yaml(config_path)
    if not config_data:
        return config_utils.Config()

    common_utils.validate_schema(config_data, _get_server_config_schema(),
                                 config_path)
    return config_utils.Config.from_dict(config_data)


@functools.lru_cache(maxsize=1)
def rejects_anonymous_requests() -> bool:
    """Whether a request without an identity gets 401.

    Only with server.yaml `auth.external_proxy.enabled: true`, where every user
    is meant to come through the proxy with an identity header. Not
    `load_external_proxy_config().enabled`, which also defaults to True on
    servers deployed without any auth. The opt-out env var keeps the legacy
    behavior.
    """
    if load_server_config().get_nested(('auth', 'external_proxy', 'enabled'),
                                       None) is not True:
        return False
    allow = os.environ.get(
        server_constants.EXTERNAL_PROXY_ALLOW_ANONYMOUS_ENV_VAR, '')
    return allow.strip().lower() not in ('1', 'true')


@functools.lru_cache(maxsize=1)
def load_external_proxy_config() -> ExternalProxyConfig:
    """Load external proxy configuration.

    Returns:
        ExternalProxyConfig with the resolved configuration.

    Raises:
        ValueError: If both JWT header format and legacy header env var are set
    """
    server_config = load_server_config()

    enabled = server_config.get_nested(('auth', 'external_proxy', 'enabled'),
                                       None)
    if enabled is None:
        # Backward compatibility: the server may be deployed with a legacy
        # config (e.g. legacy helm chart) which will not explicitly enable
        # external proxy auth when needed (e.g. when oauth2-proxy is configured
        # on the ingress). So:
        # - If any of the built-in auth schemes is enabled, disable it since
        # built-in auth is exclusive with auth on the ingress
        # - Otherwise we enable it since user should have at least one ingress
        # auth scheme set in this case.
        enabled = True
        if (os.getenv(constants.ENV_VAR_ENABLE_BASIC_AUTH, 'false') == 'true' or
            (os.getenv(server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR, 'false')
             == 'true')):
            enabled = False
    if not enabled:
        return ExternalProxyConfig(enabled=False)

    header_format = server_config.get_nested(
        ('auth', 'external_proxy', 'header_format'), 'plaintext')
    header_name = server_config.get_nested(
        ('auth', 'external_proxy', 'header_name'), _DEFAULT_HEADER_NAME)
    jwt_identity_claim = server_config.get_nested(
        ('auth', 'external_proxy', 'jwt_identity_claim'),
        _DEFAULT_IDENTITY_CLAIM)
    groups_header_name = server_config.get_nested(
        ('auth', 'external_proxy', 'groups_header_name'), None)

    # Check for legacy env var
    legacy_header = os.getenv(constants.ENV_VAR_SERVER_AUTH_USER_HEADER)
    if legacy_header:
        if header_format == 'jwt':
            raise ValueError(
                'Configuration error: Environment variable '
                f'{constants.ENV_VAR_SERVER_AUTH_USER_HEADER} is set but '
                'header_format is "jwt". The legacy header environment '
                'variable only supports plaintext format. Please either:\n'
                f'  1. Remove the {constants.ENV_VAR_SERVER_AUTH_USER_HEADER} '
                'environment variable, OR\n'
                '  2. Set header_format to "plaintext" in server.yaml')
        # Legacy env var overrides header_name from config
        header_name = legacy_header
        logger.debug(f'Using legacy auth header from env var: {legacy_header}')

    return ExternalProxyConfig(
        enabled=True,
        header_name=header_name,
        header_format=header_format,
        jwt_identity_claim=jwt_identity_claim,
        groups_header_name=groups_header_name,
    )
