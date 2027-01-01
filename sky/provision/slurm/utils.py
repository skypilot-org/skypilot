"""Slurm utilities for SkyPilot."""
import json
import math
import os
import re
import shlex
import subprocess
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple, Union

from paramiko.config import SSHConfig

from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import slurm
from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import gpu_names
from sky.utils import schemas
from sky.utils import subprocess_utils
from sky.utils.db import kv_cache

logger = sky_logging.init_logger(__name__)

DEFAULT_SLURM_PATH = '~/.slurm/config'

_VAR_PATTERN = re.compile(r'\$(\w+|\{[^}]*\})')
_SLURM_USER_PATTERN = re.compile(r'^[a-z_][a-z0-9_.+-]*$')

SLURM_MARKER_FILE = '.sky_slurm_cluster'

# Defaults for slurm.poll_interval / max_poll_interval (seconds).
DEFAULT_POLL_INTERVAL_SECONDS = 5
DEFAULT_MAX_POLL_INTERVAL_SECONDS = 60

# Regex pattern for parsing GPU GRES strings.
# Format: 'gpu[:acc_type]:acc_count(optional_extra_info)'
# Examples: 'gpu:8', 'gpu:H100:8', 'gpu:nvidia_h100_80gb_hbm3:8(S:0-1)'
# Also accepts '=' as the count separator to handle TRES-style strings
# that appear in some Slurm outputs (e.g. squeue %b can return
# 'gres/gpu=1' or 'gres/gpu:h100=2').
_GRES_GPU_PATTERN = re.compile(
    r'\bgpu[:=](?:(?P<type>[^:=(,]+)[:=])?(?P<count>\d+)', re.IGNORECASE)

# Regex pattern for parsing GPU entries in TRES strings from
# `scontrol show node` (CfgTRES/AllocTRES), e.g.
# 'cpu=64,mem=800G,billing=64,gres/gpu=8' or typed entries such as
# 'gres/gpu=8,gres/gpu:h100=8'.
_TRES_GPU_PATTERN = re.compile(
    r'(?:^|,)gres/gpu(?::(?P<type>[^=,]+))?=(?P<count>\d+)', re.IGNORECASE)

_SLURM_NODES_INFO_CACHE_TTL = 30 * 60
# Proctrack type is highly unlikely to change.
_SLURM_PROCTRACK_TYPE_CACHE_TTL = 24 * 60 * 60
# Pyxis plugin availability is unlikely to change frequently.
_SLURM_PYXIS_CHECK_CACHE_TTL = 24 * 60 * 60
# FUSE availability is unlikely to change frequently.
_SLURM_FUSE_CHECK_CACHE_TTL = 24 * 60 * 60


class SlurmClusterInventory(NamedTuple):
    """Cluster-wide node, job, and partition inventory."""
    nodes: List[Dict[str, Any]]
    jobs: Dict[str, List[slurm.JobGresInfo]]
    default_partition: Optional[str]


def expand_path_vars(path: str, env: Dict[str, str]) -> str:
    """Expand $VAR and ${VAR} in path using the given environment dict.

    Inspired by os.path.expandvars from CPython:
    https://github.com/python/cpython/blob/56c4f10d/Lib/posixpath.py#L284-L334
    Only $name and ${name} forms are expanded. Unknown variables are
    left unchanged.
    """

    def _repl(m: re.Match) -> str:
        name = m.group(1)
        if name.startswith('{') and name.endswith('}'):
            name = name[1:-1]
        return env.get(name, m.group(0))

    return _VAR_PATTERN.sub(_repl, path)


def resolve_sky_base_dir(cluster: str, client: 'slurm.SlurmClient') -> str:
    """Resolve the absolute shared directory used for Slurm cluster state."""
    workdir = skypilot_config.get_effective_region_config(cloud='slurm',
                                                          region=cluster,
                                                          keys=('workdir',),
                                                          default_value=None)
    if workdir is not None:
        workdir = expand_path_vars(workdir, client.get_env())
        if not os.path.isabs(workdir):
            raise RuntimeError('Resolved Slurm workdir must be absolute, got '
                               f'{workdir!r}.')
        return workdir

    remote_home_dir = client.get_remote_home_dir()
    if not os.path.isabs(remote_home_dir):
        raise RuntimeError('Slurm remote home directory must be absolute, got '
                           f'{remote_home_dir!r}.')
    return remote_home_dir


def get_gpu_counts_by_type(gres_str: str) -> Dict[Optional[str], int]:
    """Parses the GPU count of every GPU type in a GRES string.

    A node can have several GPU types, e.g. ``gpu:a100:4,gpu:t4:2``.

    Returns:
        A dict mapping each GPU type to its count, in the order the types
        appear. GPUs without a type are keyed by None. If no GPU is found,
        returns an empty dict.
    """
    counts: Dict[Optional[str], int] = {}
    for match in _GRES_GPU_PATTERN.finditer(gres_str):
        gpu_type = match.group('type')
        counts[gpu_type] = counts.get(gpu_type, 0) + int(match.group('count'))
    return counts


def get_gpu_count_from_tres(tres_str: str) -> int:
    """Parses the GPU count from a TRES string (CfgTRES/AllocTRES).

    A TRES string may contain both an untyped total (``gres/gpu=8``) and
    typed entries (``gres/gpu:h100=8``). The untyped total is preferred;
    if only typed entries are present, their counts are summed.

    Returns:
        The GPU count. If no GPU entry is found, returns 0.
    """
    typed_total = 0
    for match in _TRES_GPU_PATTERN.finditer(tres_str):
        if match.group('type') is None:
            return int(match.group('count'))
        typed_total += int(match.group('count'))
    return typed_total


def _get_free_gpus_by_type(
    gpu_counts: Dict[Optional[str], int],
    allocated_by_type: Dict[Optional[str], int],
    total_allocated: int,
) -> Dict[Optional[str], int]:
    """Computes the free GPUs of each GPU type on a node.

    Args:
        gpu_counts: GPUs on the node, by raw GRES type.
        allocated_by_type: Allocated GPUs, by type as reported by Slurm.
        total_allocated: Allocated GPUs of all types on the node.

    Allocated GPUs that Slurm does not attribute to one of the node's types
    (e.g. if only the untyped ``gres/gpu`` is tracked in TRES) could be of any
    type, so they are counted against each one. This is exact for nodes with a
    single GPU type, and never overestimates the free GPUs of other nodes.
    """
    allocated_lower: Dict[str, int] = {}
    for gpu_type, count in allocated_by_type.items():
        if gpu_type is not None:
            key = gpu_type.lower()
            allocated_lower[key] = allocated_lower.get(key, 0) + count
    attributed = {
        gpu_type: allocated_lower.get(gpu_type.lower(), 0) if gpu_type else 0
        for gpu_type in gpu_counts
    }
    unattributed = max(0, total_allocated - sum(attributed.values()))
    return {
        gpu_type: max(0, count - attributed[gpu_type] - unattributed)
        for gpu_type, count in gpu_counts.items()
    }


def pyxis_container_name(cluster_name_on_cloud: str) -> str:
    """Get the pyxis container name that gets passed to --container-name."""
    return cluster_name_on_cloud


# SSH host key filename for sshd.
SLURM_SSHD_HOST_KEY_FILENAME = 'skypilot_host_key'


def get_slurm_ssh_config() -> SSHConfig:
    """Get the Slurm SSH config."""
    slurm_config_path = os.path.expanduser(DEFAULT_SLURM_PATH)
    slurm_config = SSHConfig.from_path(slurm_config_path)
    return slurm_config


def get_submit_user(cluster_name: str) -> Optional[str]:
    """Return the current SkyPilot user's Unix account for Slurm submission."""
    enabled = skypilot_config.get_effective_region_config(
        cloud='slurm',
        region=cluster_name,
        keys=('submit_as_user',),
        default_value=False)
    if not enabled:
        return None

    user = common_utils.get_current_user()
    mapping = skypilot_config.get_nested(('slurm', 'username_map'),
                                         default_value={})
    cluster_config = skypilot_config.get_nested(
        ('slurm', 'cluster_configs', cluster_name), default_value={})
    cluster_mapping = cluster_config.get('username_map', {})
    submit_user = cluster_mapping.get(user.name, mapping.get(user.name))
    while submit_user is None and user.is_service_account():
        creator = global_user_state.get_service_account_creator(user.id)
        if creator is None:
            raise ValueError(
                f'Cannot find the creator of service account {user.name!r} '
                f'on Slurm cluster {cluster_name!r}. Ask an administrator to '
                'set slurm.username_map.')
        user = creator
        submit_user = cluster_mapping.get(user.name, mapping.get(user.name))
    if submit_user is not None:
        if _SLURM_USER_PATTERN.fullmatch(submit_user) is None:
            raise ValueError(
                f'Invalid Unix user {submit_user!r} configured for SkyPilot '
                f'user {user.name!r} on Slurm cluster {cluster_name!r}.')
        return submit_user

    user_name = user.name
    assert user_name is not None
    submit_user = user_name.split('@', 1)[0]
    if _SLURM_USER_PATTERN.fullmatch(submit_user) is None:
        raise ValueError(
            'Cannot derive a valid Unix user from SkyPilot user '
            f'{user_name!r}. Slurm submit users must start with a lowercase '
            'letter or "_" '
            'and contain only lowercase letters, digits, "_", ".", "+", or "-".'
        )
    return submit_user


def get_identity_file(ssh_config_dict: Dict[str, Any]) -> Optional[str]:
    """Get the first identity file from SSH config, or None if not specified."""
    identity_files = ssh_config_dict.get('identityfile')
    if identity_files:
        return identity_files[0]
    return None


def get_identities_only(ssh_config_dict: Dict[str, Any]) -> bool:
    """Check if IdentitiesOnly is set to yes in SSH config.

    Returns True if IdentitiesOnly is explicitly set to 'yes', False otherwise.
    """
    identities_only = ssh_config_dict.get('identitiesonly', '')
    return identities_only.lower() == 'yes'


def get_slurm_nodes_info(cluster: str) -> List[slurm.NodeInfo]:
    """Get the nodes visible to the current Slurm user."""
    return _get_slurm_nodes_info(cluster, get_submit_user(cluster))


@annotations.lru_cache(scope='request')
def _get_slurm_nodes_info(cluster: str,
                          slurm_user: Optional[str]) -> List[slurm.NodeInfo]:
    ssh_config = get_slurm_ssh_config()
    ssh_config_dict = ssh_config.lookup(cluster)
    command_user = slurm_user or ssh_config_dict['user']
    cache_key = f'slurm:nodes_info:{cluster}:{command_user}'
    cached = kv_cache.get_cache_entry(cache_key)
    if cached is not None:
        logger.debug(f'Slurm nodes info found in cache ({cache_key})')
        return [slurm.NodeInfo(**item) for item in json.loads(cached)]

    client = slurm.SlurmClient(
        ssh_config_dict['hostname'],
        int(ssh_config_dict.get('port', 22)),
        ssh_config_dict['user'],
        get_identity_file(ssh_config_dict),
        ssh_proxy_command=ssh_config_dict.get('proxycommand', None),
        ssh_proxy_jump=ssh_config_dict.get('proxyjump', None),
        identities_only=get_identities_only(ssh_config_dict),
        slurm_user=slurm_user,
    )
    nodes_info = client.info_nodes()

    try:
        # Nodes in a cluster are unlikely to change frequently, so cache
        # the result for a short period of time.
        kv_cache.add_or_update_cache_entry(
            cache_key, json.dumps([n._asdict() for n in nodes_info]),
            time.time() + _SLURM_NODES_INFO_CACHE_TTL)
    except Exception as e:  # pylint: disable=broad-except
        # Catch the error and continue.
        # Failure to cache the result is not critical to the
        # success of this function.
        logger.debug(f'Failed to cache slurm nodes info for {cluster}: '
                     f'{common_utils.format_exception(e)}')

    return nodes_info


def get_proctrack_type(cluster: str) -> Optional[str]:
    """Get the ProctrackType setting from Slurm configuration."""
    cache_key = f'slurm:proctrack_type:{cluster}'
    cached = kv_cache.get_cache_entry(cache_key)
    if cached is not None:
        logger.debug(f'Slurm proctrack type found in cache ({cache_key})')
        return cached

    ssh_config = get_slurm_ssh_config()
    ssh_config_dict = ssh_config.lookup(cluster)
    client = slurm.SlurmClient(
        ssh_config_dict['hostname'],
        int(ssh_config_dict.get('port', 22)),
        ssh_config_dict['user'],
        get_identity_file(ssh_config_dict),
        ssh_proxy_command=ssh_config_dict.get('proxycommand', None),
        ssh_proxy_jump=ssh_config_dict.get('proxyjump', None),
        identities_only=get_identities_only(ssh_config_dict),
        slurm_user=get_submit_user(cluster),
    )
    proctrack_type = client.get_proctrack_type()

    if proctrack_type is not None:
        try:
            kv_cache.add_or_update_cache_entry(
                cache_key, proctrack_type,
                time.time() + _SLURM_PROCTRACK_TYPE_CACHE_TTL)
        except Exception as e:  # pylint: disable=broad-except
            logger.debug(f'Failed to cache slurm proctrack type for {cluster}: '
                         f'{common_utils.format_exception(e)}')

    return proctrack_type


def _check_cluster_feature(
    cluster: str,
    feature_name: str,
    check_fn: Callable[[slurm.SlurmClient], bool],
    cache_ttl: int,
) -> bool:
    """Check if a feature is available to a Slurm user, with caching.

    Args:
        cluster: Name of the Slurm cluster.
        feature_name: Short name for the feature (used in cache key and logs).
        check_fn: A callable that takes a SlurmClient and returns True if
            the feature is available.
        cache_ttl: Time-to-live for the cache entry in seconds.
    """
    ssh_config = get_slurm_ssh_config()
    ssh_config_dict = ssh_config.lookup(cluster)
    slurm_user = get_submit_user(cluster)
    command_user = slurm_user or ssh_config_dict['user']
    cache_key = f'slurm:{feature_name}_enabled:{cluster}:{command_user}'
    cached = kv_cache.get_cache_entry(cache_key)
    if cached is not None:
        logger.debug(f'Slurm {feature_name} check found in cache '
                     f'({cache_key})')
        return cached == 'true'

    client = slurm.SlurmClient(
        ssh_config_dict['hostname'],
        int(ssh_config_dict.get('port', 22)),
        ssh_config_dict['user'],
        get_identity_file(ssh_config_dict),
        ssh_proxy_command=ssh_config_dict.get('proxycommand', None),
        ssh_proxy_jump=ssh_config_dict.get('proxyjump', None),
        identities_only=get_identities_only(ssh_config_dict),
        slurm_user=slurm_user,
    )
    enabled = check_fn(client)

    try:
        kv_cache.add_or_update_cache_entry(cache_key,
                                           'true' if enabled else 'false',
                                           time.time() + cache_ttl)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to cache slurm {feature_name} check for '
                     f'{cluster}: {common_utils.format_exception(e)}')

    return enabled


def check_pyxis_enabled(cluster: str) -> bool:
    """Check if the Pyxis SPANK plugin is installed on a Slurm cluster.

    Pyxis is required for Docker container support on Slurm. This function
    caches the result per cluster and command user since the plugin
    availability is unlikely to change frequently.
    """
    return _check_cluster_feature(cluster, 'pyxis',
                                  lambda c: c.check_pyxis_enabled(),
                                  _SLURM_PYXIS_CHECK_CACHE_TTL)


def check_fuse_enabled(cluster: str) -> bool:
    """Check if FUSE is available on a Slurm cluster.

    FUSE is required for storage mounting (MOUNT/MOUNT_CACHED modes) via
    tools like goofys and rclone. This function caches the result per cluster
    and command user since FUSE availability is unlikely to change frequently.
    """
    return _check_cluster_feature(cluster, 'fuse',
                                  lambda c: c.check_fuse_enabled(),
                                  _SLURM_FUSE_CHECK_CACHE_TTL)


_SLURM_SELECT_TYPE_PARAMS_CACHE_TTL = 3600  # 1 hour


def get_select_type_parameters(cluster: str) -> Optional[str]:
    """Get the raw SelectTypeParameters value for a Slurm cluster."""
    cache_key = f'slurm:select_type_parameters:{cluster}'
    cached = kv_cache.get_cache_entry(cache_key)
    if cached is not None:
        logger.debug(f'Slurm SelectTypeParameters found in cache ({cache_key})')
        return cached

    ssh_config = get_slurm_ssh_config()
    ssh_config_dict = ssh_config.lookup(cluster)
    client = slurm.SlurmClient(
        ssh_config_dict['hostname'],
        int(ssh_config_dict.get('port', 22)),
        ssh_config_dict['user'],
        get_identity_file(ssh_config_dict),
        ssh_proxy_command=ssh_config_dict.get('proxycommand', None),
        ssh_proxy_jump=ssh_config_dict.get('proxyjump', None),
        identities_only=get_identities_only(ssh_config_dict),
        slurm_user=get_submit_user(cluster),
    )
    value = client.get_select_type_parameters()

    if value is not None:
        try:
            kv_cache.add_or_update_cache_entry(
                cache_key, value,
                time.time() + _SLURM_SELECT_TYPE_PARAMS_CACHE_TTL)
        except Exception as e:  # pylint: disable=broad-except
            logger.debug(f'Failed to cache slurm SelectTypeParameters for '
                         f'{cluster}: {common_utils.format_exception(e)}')

    return value


def is_memory_scheduling_enabled(cluster: str) -> bool:
    """Check if memory is a consumable resource on a Slurm cluster.

    Returns False when SelectTypeParameters is CR_CPU or CR_Core (memory
    is not tracked), meaning ``--mem`` requests may cause scheduling
    failures. Returns True for CR_CPU_Memory, CR_Core_Memory, or when
    the parameter cannot be determined (safe default).
    """
    value = get_select_type_parameters(cluster)
    if value is None:
        # Cannot determine — assume memory is tracked (safe default).
        return True
    return 'MEMORY' in value.upper()


class SlurmInstanceType:
    """Class to represent the "Instance Type" in a Slurm cluster.

    Since Slurm does not have a notion of instances, we generate
    virtual instance types that represent the resources requested by a
    Slurm worker node.

    This name captures the following resource requests:
        - CPU
        - Memory
        - Accelerators

    The name format is "{n}CPU--{k}GB" where n is the number of vCPUs and
    k is the amount of memory in GB. Accelerators can be specified by
    appending "--{type}:{a}" where type is the accelerator type and a
    is the number of accelerators.
    CPU and memory can be specified as floats. Accelerator count must be int.

    Examples:
        - 4CPU--16GB
        - 0.5CPU--1.5GB
        - 4CPU--16GB--V100:1
    """

    def __init__(self,
                 cpus: float,
                 memory: float,
                 accelerator_count: Optional[int] = None,
                 accelerator_type: Optional[str] = None):
        self.cpus = cpus
        self.memory = memory
        self.accelerator_count = accelerator_count
        self.accelerator_type = accelerator_type

    @property
    def name(self) -> str:
        """Returns the name of the instance."""
        assert self.cpus is not None
        assert self.memory is not None
        name = (f'{common_utils.format_float(self.cpus)}CPU--'
                f'{common_utils.format_float(self.memory)}GB')
        if self.accelerator_count is not None:
            # Replace spaces with underscores in accelerator type to make it a
            # valid logical instance type name.
            assert self.accelerator_type is not None, self.accelerator_count
            acc_name = self.accelerator_type.replace(' ', '_')
            name += f'--{acc_name}:{self.accelerator_count}'
        return name

    @staticmethod
    def is_valid_instance_type(name: str) -> bool:
        """Returns whether the given name is a valid instance type."""
        pattern = re.compile(
            r'^(\d+(\.\d+)?CPU--\d+(\.\d+)?GB)(--[\w\d-]+:\d+)?$')
        return bool(pattern.match(name))

    @classmethod
    def _parse_instance_type(
            cls,
            name: str) -> Tuple[float, float, Optional[int], Optional[str]]:
        """Parses and returns resources from the given InstanceType name.

        Returns:
            cpus | float: Number of CPUs
            memory | float: Amount of memory in GB
            accelerator_count | float: Number of accelerators
            accelerator_type | str: Type of accelerator
        """
        pattern = re.compile(
            r'^(?P<cpus>\d+(\.\d+)?)CPU--(?P<memory>\d+(\.\d+)?)GB(?:--(?P<accelerator_type>[\w\d-]+):(?P<accelerator_count>\d+))?$'  # pylint: disable=line-too-long
        )
        match = pattern.match(name)
        if match is not None:
            cpus = float(match.group('cpus'))
            memory = float(match.group('memory'))
            accelerator_count = match.group('accelerator_count')
            accelerator_type = match.group('accelerator_type')
            if accelerator_count is not None:
                accelerator_count = int(accelerator_count)
                # This is to revert the accelerator types with spaces back to
                # the original format.
                accelerator_type = str(accelerator_type).replace(' ', '_')
            else:
                accelerator_count = None
                accelerator_type = None
            return cpus, memory, accelerator_count, accelerator_type
        else:
            raise ValueError(f'Invalid instance name: {name}')

    @classmethod
    def from_instance_type(cls, name: str) -> 'SlurmInstanceType':
        """Returns an instance name object from the given name."""
        if not cls.is_valid_instance_type(name):
            raise ValueError(f'Invalid instance name: {name}')
        cpus, memory, accelerator_count, accelerator_type = \
            cls._parse_instance_type(name)
        return cls(cpus=cpus,
                   memory=memory,
                   accelerator_count=accelerator_count,
                   accelerator_type=accelerator_type)

    @classmethod
    def from_resources(cls,
                       cpus: float,
                       memory: float,
                       accelerator_count: Union[float, int] = 0,
                       accelerator_type: str = '') -> 'SlurmInstanceType':
        """Returns an instance name object from the given resources.

        If accelerator_count is not an int, it will be rounded up since GPU
        requests in Slurm must be int.

        NOTE: Should we take MIG management into account? See
        https://slurm.schedmd.com/gres.html#MIG_Management.
        """
        name = f'{cpus}CPU--{memory}GB'
        # Round up accelerator_count if it is not an int.
        accelerator_count = math.ceil(accelerator_count)
        if accelerator_count > 0:
            name += f'--{accelerator_type}:{accelerator_count}'
        return cls(cpus=cpus,
                   memory=memory,
                   accelerator_count=accelerator_count,
                   accelerator_type=accelerator_type)

    def __str__(self):
        return self.name

    def __repr__(self):
        return (f'SlurmInstanceType(cpus={self.cpus!r}, '
                f'memory={self.memory!r}, '
                f'accelerator_count={self.accelerator_count!r}, '
                f'accelerator_type={self.accelerator_type!r})')


def instance_id(job_id: str, node: str) -> str:
    """Generates the SkyPilot-defined instance ID for Slurm.

    A (job id, node) pair is unique within a Slurm cluster.
    """
    return f'job{job_id}-{node}'


def get_slurm_cluster_from_config(provider_config: Dict[str, Any]) -> str:
    """Return the Slurm cluster from the provider config.
    """
    slurm_cluster = provider_config.get('cluster')
    if slurm_cluster is None:
        raise ValueError('Slurm cluster not specified in provider config.')
    return slurm_cluster


def get_partition_from_config(provider_config: Dict[str, Any]) -> str:
    """Return the partition from the provider config.

    The concept of partition can be mapped to a cloud zone.
    """
    partition = provider_config.get('partition')
    if partition is None:
        raise ValueError('Partition not specified in provider config.')
    return partition


def get_cluster_default_partition(cluster_name: str) -> Optional[str]:
    """Get the default partition for a Slurm cluster.

    Queries the Slurm cluster for the partition marked with an asterisk (*)
    in sinfo output, as visible to the current Slurm user. If no default
    partition is marked, returns None.
    """
    return _get_cluster_default_partition(cluster_name,
                                          get_submit_user(cluster_name))


@annotations.lru_cache(scope='request')
def _get_cluster_default_partition(cluster_name: str,
                                   slurm_user: Optional[str]) -> Optional[str]:
    try:
        ssh_config = get_slurm_ssh_config()
        ssh_config_dict = ssh_config.lookup(cluster_name)
    except Exception as e:
        raise ValueError(
            f'Failed to load SSH configuration from {DEFAULT_SLURM_PATH}: '
            f'{common_utils.format_exception(e)}') from e

    client = slurm.SlurmClient(
        ssh_config_dict['hostname'],
        int(ssh_config_dict.get('port', 22)),
        ssh_config_dict['user'],
        get_identity_file(ssh_config_dict),
        ssh_proxy_command=ssh_config_dict.get('proxycommand', None),
        ssh_proxy_jump=ssh_config_dict.get('proxyjump', None),
        identities_only=get_identities_only(ssh_config_dict),
        slurm_user=slurm_user,
    )

    return client.get_default_partition()


def get_all_slurm_cluster_names() -> List[str]:
    """Get all Slurm cluster names available in the environment.

    Returns:
        List[str]: The list of Slurm cluster names if available,
            an empty list otherwise.
    """
    try:
        ssh_config = get_slurm_ssh_config()
    except FileNotFoundError:
        return []
    except Exception as e:
        raise ValueError(
            f'Failed to load SSH configuration from {DEFAULT_SLURM_PATH}: '
            f'{common_utils.format_exception(e)}') from e

    cluster_names = []
    for cluster in ssh_config.get_hostnames():
        if cluster == '*':
            continue

        cluster_names.append(cluster)

    return cluster_names


def _check_cpu_mem_fits(
        candidate_instance_type: SlurmInstanceType,
        node_list: List[slurm.NodeInfo]) -> Tuple[bool, Optional[str]]:
    """Checks if instance fits on candidate nodes based on CPU and memory.

    We check capacity (not allocatable) because availability can change
    during scheduling, and we want to let the Slurm scheduler handle that.

    When ``candidate_instance_type.memory`` is 0, memory checking is skipped.
    This happens when: (a) the user did not request memory and the cluster
    does not track it as a consumable resource (CR_CPU, CR_Core, or
    CR_Socket), or (b) the user explicitly requested ``--memory 0``.
    """
    skip_mem_check = candidate_instance_type.memory == 0

    # We log max CPU and memory found on the GPU nodes for debugging.
    max_cpu = 0
    max_mem_gb = 0.0

    for node_info in node_list:
        node_cpus = node_info.cpus
        node_mem_gb = node_info.memory_gb

        if node_cpus > max_cpu:
            max_cpu = node_cpus
            max_mem_gb = node_mem_gb

        cpu_fits = node_cpus >= candidate_instance_type.cpus
        mem_fits = (skip_mem_check or
                    node_mem_gb >= candidate_instance_type.memory)
        if cpu_fits and mem_fits:
            return True, None

    return False, (f'Max found: {max_cpu} CPUs, '
                   f'{common_utils.format_float(max_mem_gb)}G memory')


def check_instance_fits(
        cluster: str,
        instance_type: str,
        partition: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Check if the given instance type fits in the given cluster/partition.

    Args:
        cluster: Name of the Slurm cluster.
        instance_type: The instance type to check.
        partition: Optional partition name. If None, checks all partitions.

    Returns:
        Tuple of (fits, reason) where fits is True if available.
    """
    # Get Slurm node list in the given cluster (region).
    try:
        nodes = get_slurm_nodes_info(cluster)
    except FileNotFoundError:
        return (False, f'Could not query Slurm cluster {cluster} '
                f'because the Slurm configuration file '
                f'{DEFAULT_SLURM_PATH} does not exist.')
    except Exception as e:  # pylint: disable=broad-except
        return (False, f'Could not query Slurm cluster {cluster} '
                f'because Slurm SSH configuration at {DEFAULT_SLURM_PATH} '
                f'could not be loaded: {common_utils.format_exception(e)}.')

    default_partition = get_cluster_default_partition(cluster)

    def is_default_partition(node_partition: str) -> bool:
        if default_partition is None:
            return False

        # info_nodes does not strip the '*' from the default partition name.
        # But non-default partition names can also end with '*',
        # so we need to check whether the partition name without the '*'
        # is the same as the default partition name.
        return (node_partition.endswith('*') and
                node_partition[:-1] == default_partition)

    partition_suffix = ''
    if partition is not None:
        filtered = []
        for node_info in nodes:
            node_partition = node_info.partition
            if is_default_partition(node_partition):
                # Strip '*' from default partition name.
                node_partition = node_partition[:-1]
            if node_partition == partition:
                filtered.append(node_info)
        nodes = filtered
        partition_suffix = f' in partition {partition}'

    slurm_instance_type = SlurmInstanceType.from_instance_type(instance_type)
    acc_count = (slurm_instance_type.accelerator_count
                 if slurm_instance_type.accelerator_count is not None else 0)
    acc_type = slurm_instance_type.accelerator_type
    skip_mem = slurm_instance_type.memory == 0
    req_str = f'CPU (>= {slurm_instance_type.cpus} CPUs)'
    if not skip_mem:
        req_str += (f' and/or memory '
                    f'(>= {slurm_instance_type.memory} G)')
    candidate_nodes = nodes
    not_fit_reason_prefix = (
        f'No nodes found with enough {req_str}{partition_suffix}. ')
    if acc_type is not None:
        assert acc_count is not None, (acc_type, acc_count)

        # Check if gpu_partition_map redirects this GPU type to use
        # GRES without GPU type (count-only check).
        mapped_partitions = lookup_gpu_partition_map(cluster, acc_type)

        if mapped_partitions is not None:
            # Count-only check: assume GRES does not have a GPU type.
            gpu_nodes = []
            for node_info in nodes:
                gpu_counts = get_gpu_counts_by_type(node_info.gres)
                if any(gpu_type is not None for gpu_type in gpu_counts):
                    logger.warning(f'gpu_partition_map is configured for '
                                   f'{acc_type!r}, but node {node_info.node!r} '
                                   f'has typed GRES {node_info.gres!r}. '
                                   f'gpu_partition_map may not be needed for '
                                   f'this cluster.')
                # An untyped request can be served by GPUs of any type.
                if sum(gpu_counts.values()) >= acc_count:
                    gpu_nodes.append(node_info)
            candidate_nodes = gpu_nodes
            not_fit_reason_prefix = (
                f'GPU nodes (mapped via gpu_partition_map for '
                f'{acc_type!r}){partition_suffix} do not have '
                f'enough {req_str}. ')
        else:
            # Resolve to the exact raw GRES type that will be used at
            # deploy time, so the CPU/memory fitness check below runs
            # against the same nodes that Slurm will actually schedule on.
            try:
                resolved_type = resolve_gres_gpu_type(cluster, acc_type,
                                                      acc_count, partition)
            except exceptions.ResourcesUnavailableError as e:
                return (False, str(e))

            # Filter to nodes carrying the resolved raw type with enough
            # GPUs.
            gpu_nodes = []
            for node_info in nodes:
                gpu_counts = get_gpu_counts_by_type(node_info.gres)
                if gpu_counts.get(resolved_type, 0) >= acc_count:
                    gpu_nodes.append(node_info)

            candidate_nodes = gpu_nodes
            not_fit_reason_prefix = (
                f'GPU nodes with {acc_type}{partition_suffix} do not '
                f'have enough {req_str}. ')

    # Check if CPU and memory requirements are met on at least one
    # candidate node.
    fits, reason = _check_cpu_mem_fits(slurm_instance_type, candidate_nodes)
    if not fits and reason is not None:
        reason = not_fit_reason_prefix + reason
    return fits, reason


# Vendor prefixes stripped during normalization for matching purposes.
_GPU_VENDOR_PREFIXES = ('nvidia', 'amd', 'intel', 'tesla')


def _normalize_gpu_name(name: str) -> str:
    """Normalize a GPU name for fuzzy comparison.

    Strips vendor prefixes, normalizes separators, and lowercases. Used only
    for matching, never for submission.

    Examples:
        'nvidia_h100_80gb_hbm3' -> 'h100-80gb-hbm3'
        'H100'                -> 'h100'
        'A100-SXM-80GB'       -> 'a100-sxm-80gb'
    """
    result = name.lower().replace('_', '-')
    for prefix in _GPU_VENDOR_PREFIXES:
        if result.startswith(prefix + '-'):
            result = result[len(prefix) + 1:]
            break
    return result


def _is_segment_subsequence(segments_a: List[str],
                            segments_b: List[str]) -> bool:
    """Check if segments_a appears as an ordered subsequence of segments_b.

    Each segment must match exactly (preventing e.g. 'l4' matching 'l40').

    Examples:
        (['h100'], ['h100', '80gb', 's'])          -> True
        (['a100', '80gb'], ['a100', 'sxm4', '80gb']) -> True
        (['v100', '32gb'], ['v100', 'pcie', '16gb']) -> False
        (['l4'], ['l40'])                           -> False
    """
    # The iterator is stateful: once an element is consumed it won't be
    # revisited, so matches are always found in left-to-right order.
    b_iter = iter(segments_b)
    for seg in segments_a:
        # Scan forward through b_iter for a matching segment.
        for b_seg in b_iter:
            if seg == b_seg:
                break
        else:
            # for...else: runs when b_iter is exhausted without finding
            # seg, meaning segments_a is not a subsequence.
            return False
    return True


def _accelerator_name_matches_slurm(requested_acc: str,
                                    candidate_raw: str) -> bool:
    """Check if a requested accelerator name matches a Slurm GRES raw type.

    Matching rules (checked in order):
    1. Case-insensitive exact match of raw strings.
    2. Normalized forms are equal (vendor-prefix stripped, separators unified).
    3. Segment subsequence: the shorter name's dash-segments appear in order
       within the longer name's segments. Handles both prefix cases
       (H100 ~ H100-80GB-S) and non-contiguous memory variants
       (A100-80GB ~ A100-SXM4-80GB, V100-32GB ~ V100-PCIE-32GB).
       Exact segment matching prevents false positives (L4 ≠ L40).

    Args:
        requested_acc: The accelerator name requested by the user
            (e.g. 'H100', 'A100-80GB').
        candidate_raw: A raw GRES GPU type string from Slurm node metadata
            (e.g. 'NVIDIA_H100_80GB_HBM3').

    Returns:
        True if the names are considered matching.
    """
    # 1. Exact case-insensitive match.
    if requested_acc.lower() == candidate_raw.lower():
        return True

    # 2. Normalized equality.
    req_norm = _normalize_gpu_name(requested_acc)
    cand_norm = _normalize_gpu_name(candidate_raw)
    if req_norm == cand_norm:
        return True

    # 3. Segment subsequence (bidirectional): either side's segments may
    #    be a subsequence of the other (e.g. user says 'A100-80GB' and
    #    cluster has 'a100-sxm4-80gb', or vice-versa).
    req_segments = req_norm.split('-')
    cand_segments = cand_norm.split('-')
    if len(req_segments) < len(cand_segments):
        return _is_segment_subsequence(req_segments, cand_segments)
    if len(cand_segments) < len(req_segments):
        return _is_segment_subsequence(cand_segments, req_segments)
    return False


def canonicalize_raw_gpu_name(raw_name: str) -> str:
    """Convert a raw Slurm GRES GPU type to a canonical display name.

    Iterates CANONICAL_GPU_NAMES (most-specific first) and returns the
    first canonical name whose normalized form matches the raw string.
    Falls back to uppercasing.

    Matching rules (checked in order for each canonical name):
    1. Normalized equality (vendor-prefix stripped, separators unified).
    2. Segment subsequence: canonical's dash-segments appear in order within
       the raw name's segments. One-directional only (canonical into raw)
       because the list is ordered most-specific first.

    Examples:
        'nvidia_h100_80gb_hbm3'  -> 'H100-80GB'
        'nvidia_a100_sxm4_80gb'  -> 'A100-80GB'
        'nvidia_l40s'            -> 'L40S'
        'H100'                   -> 'H100'
        'unknown_custom_gpu'     -> 'UNKNOWN_CUSTOM_GPU'
    """
    raw_norm = _normalize_gpu_name(raw_name)
    raw_segments = raw_norm.split('-')

    for canonical in gpu_names.CANONICAL_GPU_NAMES:
        can_norm = _normalize_gpu_name(canonical)

        # 1. Normalized equality (also covers exact case-insensitive matches
        #    since normalization lowercases and unifies separators).
        if can_norm == raw_norm:
            return canonical

        # 2. Canonical segments are a subsequence of raw segments.
        # One-directional: only check canonical-into-raw, not the reverse,
        # because the list is ordered most-specific first (e.g. 'H100-80GB'
        # before 'H100') and a reverse match would cause 'H100' to
        # incorrectly resolve to 'H100-80GB'.
        can_segments = can_norm.split('-')
        if len(can_segments) < len(raw_segments):
            if _is_segment_subsequence(can_segments, raw_segments):
                return canonical

    return raw_name.upper()


def lookup_gpu_partition_map(
    cluster: str,
    acc_type: str,
) -> Optional[List[str]]:
    """Look up partitions for a GPU type from gpu_partition_map config.

    Reads the gpu_partition_map from global and per-cluster config (with
    per-cluster values overriding global ones), then looks up the GPU type
    (case-insensitive).

    Returns a list of partition names, or None if the map is not configured
    or the GPU type is not found. String values are normalized to
    single-element lists.
    """
    gpu_partition_map = skypilot_config.get_effective_region_config(
        cloud='slurm',
        keys=('gpu_partition_map',),
        region=cluster,
        merge_dicts=True)
    if gpu_partition_map is None:
        return None
    acc_type_lower = acc_type.lower()
    for map_gpu, map_partitions in gpu_partition_map.items():
        if map_gpu.lower() == acc_type_lower:
            if isinstance(map_partitions, str):
                return [map_partitions]
            return list(map_partitions)
    return None


def lookup_cpu_partition(cluster: str) -> Optional[str]:
    """Look up the cpu_partition for a Slurm cluster.

    Reads cpu_partition from global and per-cluster config (with per-cluster
    values overriding global ones).

    Returns the partition name, or None if not configured.
    """
    return skypilot_config.get_effective_region_config(cloud='slurm',
                                                       keys=('cpu_partition',),
                                                       region=cluster,
                                                       default_value=None)


def resolve_gres_gpu_type(
    cluster: str,
    requested_gpu_type: str,
    requested_count: int = 1,
    partition: Optional[str] = None,
) -> str:
    """Resolve a canonical GPU name to the raw GRES type on a Slurm cluster.

    Queries live node metadata and applies fuzzy matching to find the actual
    GRES GPU type string that the Slurm scheduler expects. The resolved raw
    type is used directly in ``#SBATCH --gres=gpu:<raw_type>:<count>``.

    Selection policy when multiple raw types match (deterministic):
        1. Prefer exact case-insensitive raw match.
        2. Prefer the raw type with the most supporting nodes.
        3. Tie-break lexicographically by raw type string.

    Args:
        cluster: Name of the Slurm cluster (SSH config host).
        requested_gpu_type: The GPU type requested by the user (canonical or
            raw, e.g. 'H100', 'A100-80GB', 'nvidia_h100_80gb_hbm3').
        requested_count: Minimum number of GPUs per node required.
        partition: If set, only consider nodes in this partition.

    Returns:
        The raw GRES GPU type string as it appears on the cluster.

    Raises:
        exceptions.ResourcesUnavailableError: If no matching GPU type is found.
    """
    nodes = get_slurm_nodes_info(cluster)
    default_partition = get_cluster_default_partition(cluster)

    # Collect all GPU types from every node (for error messages) and
    # matching candidates (for selection) in a single pass.
    all_gpu_types: Dict[str, int] = {}
    candidates: Dict[str, int] = {}
    for node_info in nodes:
        if partition is not None:
            node_part = node_info.partition
            if (default_partition is not None and node_part.endswith('*') and
                    node_part[:-1] == default_partition):
                node_part = node_part[:-1]
            if node_part != partition:
                continue

        for node_acc_type, node_acc_count in get_gpu_counts_by_type(
                node_info.gres).items():
            if node_acc_type is None:
                continue
            all_gpu_types[node_acc_type] = (
                all_gpu_types.get(node_acc_type, 0) + 1)
            if node_acc_count < requested_count:
                continue
            if _accelerator_name_matches_slurm(requested_gpu_type,
                                               node_acc_type):
                candidates[node_acc_type] = candidates.get(node_acc_type, 0) + 1

    if not candidates:
        partition_msg = f' in partition {partition!r}' if partition else ''
        if all_gpu_types:
            discovered_msg = (f' Discovered GPU types on cluster: '
                              f'{sorted(all_gpu_types.keys())}')
        else:
            discovered_msg = ' No GPU nodes found on cluster.'
        raise exceptions.ResourcesUnavailableError(
            f'No GPU nodes matching {requested_gpu_type!r} '
            f'(count>={requested_count}) found on Slurm cluster '
            f'{cluster!r}{partition_msg}.{discovered_msg}')

    # Selection: prefer exact match, then highest node count, then
    # alphabetical.
    chosen = min(
        candidates,
        key=lambda rt: (
            # 0 (exact match) before 1 (fuzzy)
            rt.lower() != requested_gpu_type.lower(),
            # prioritize GPU type with more nodes
            -candidates[rt],
            # alphabetical tie-break
            rt,
        ))
    logger.debug(f'Resolved {requested_gpu_type!r} -> {chosen!r} '
                 f'on cluster {cluster!r} (candidates: {dict(candidates)}).')
    return chosen


@annotations.lru_cache(scope='request')
def _get_all_jobs_gres(
        slurm_client: 'slurm.SlurmClient') -> Dict[str, List[str]]:
    """Request-scoped cached wrapper around SlurmClient.get_all_jobs_gres().

    Fetched lazily: `squeue` is only queried when at least one node falls
    back to job-level GPU accounting (see _get_slurm_node_info_list), and
    at most once per client instance.
    """
    return slurm_client.get_all_jobs_gres()


def _parse_int_or_none(value: Optional[str]) -> Optional[int]:
    """Parse an int from an scontrol attribute value; None on N/A/garbage."""
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_float_or_none(value: Optional[str]) -> Optional[float]:
    """Parse a float from an scontrol attribute value; None on N/A/garbage."""
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _get_slurm_inventory_client(slurm_cluster_name: str) -> 'slurm.SlurmClient':
    slurm_config = get_slurm_ssh_config()
    slurm_config_dict = slurm_config.lookup(slurm_cluster_name)
    logger.debug(f'Slurm config dict: {slurm_config_dict}')
    return slurm.SlurmClient(
        slurm_config_dict['hostname'],
        int(slurm_config_dict.get('port', 22)),
        slurm_config_dict['user'],
        get_identity_file(slurm_config_dict),
        ssh_proxy_command=slurm_config_dict.get('proxycommand', None),
        ssh_proxy_jump=slurm_config_dict.get('proxyjump', None),
        identities_only=get_identities_only(slurm_config_dict),
        slurm_user=None,
    )


def run_on_login_node(slurm_cluster_name: str,
                      cmd: str,
                      timeout: Optional[int] = None) -> Tuple[int, str, str]:
    """Runs a shell command on a Slurm cluster's login node.

    Public entry point for callers outside the provisioner (e.g. the
    GPU-metrics federation in sky/metrics/utils.py) that need to execute
    something over the cluster's SSH transport without reaching into the
    inventory client. See SlurmClient.run_command for the framing and
    timeout semantics.

    Args:
        slurm_cluster_name: A Host alias in the Slurm SSH config.
        cmd: Shell command to run on the login node.
        timeout: Optional bound in seconds on the whole remote invocation.

    Returns:
        (returncode, stdout, stderr) of ``cmd``.
    """
    client = _get_slurm_inventory_client(slurm_cluster_name)
    return client.run_command(cmd, timeout=timeout)


def _get_slurm_node_info_list(slurm_cluster_name: str) -> List[Dict[str, Any]]:
    """Gathers detailed information about each node in the Slurm cluster.

    Args:
        slurm_cluster_name: The Slurm cluster to query. Must be a host defined
            in the Slurm SSH config (~/.slurm/config).

    Raises:
        FileNotFoundError: If the Slurm configuration file does not exist.
        KeyError: If the cluster's entry in the Slurm configuration file is
            missing a required field, e.g. `User`.
        exceptions.CommandError: If a Slurm command fails on the cluster, e.g.
            because the login node is unreachable.
    """
    slurm_client = _get_slurm_inventory_client(slurm_cluster_name)
    node_infos, node_details_by_name = slurm_client.get_node_inventory()
    return _build_slurm_node_info_list(slurm_cluster_name, slurm_client,
                                       node_infos, node_details_by_name)


def _build_slurm_node_info_list(
    slurm_cluster_name: str,
    slurm_client: 'slurm.SlurmClient',
    node_infos: List[slurm.NodeInfo],
    node_details_by_name: Dict[str, Dict[str, str]],
    jobs_gres_by_node: Optional[Dict[str, List[str]]] = None,
) -> List[Dict[str, Any]]:
    """Build node inventory from cluster-wide Slurm query results."""

    if not node_infos:
        logger.warning(
            f'`sinfo -N` returned no output on cluster {slurm_cluster_name}. '
            f'No nodes found?')
        return []

    # 2. Process each node, aggregating partitions per node
    slurm_nodes_info: Dict[str, Dict[str, Any]] = {}

    for node_info in node_infos:
        node_name = node_info.node
        state = node_info.state
        gres_str = node_info.gres
        partition = node_info.partition

        if node_name in slurm_nodes_info:
            slurm_nodes_info[node_name]['partitions'].append(partition)
            continue

        # Extract GPU info from GRES
        gpu_counts = {
            gpu_type: count
            for gpu_type, count in get_gpu_counts_by_type(gres_str).items()
            if count > 0
        }
        total_gpus = sum(gpu_counts.values())

        # Per-node scontrol attributes (fetched once above); empty when
        # scontrol was unavailable.
        details = node_details_by_name.get(node_name, {})

        # Get allocated GPUs.
        # Node-level TRES accounting (AllocTRES from `scontrol show node`)
        # is the preferred source for allocated GPUs: job-level
        # `squeue -o "%b"` can be `N/A` even when the job has allocated
        # GPUs (e.g. jobs requesting GPUs via --tres-per-task), or can use
        # GRES formats the parser does not recognize, causing free GPUs to
        # be overestimated.
        # See https://github.com/skypilot-org/skypilot/issues/10283.
        allocated_gpus = 0
        allocated_by_type: Dict[Optional[str], int] = {}
        use_tres = False
        if details and total_gpus > 0:
            # Only trust AllocTRES if the cluster actually tracks
            # gres/gpu in TRES: on clusters that do not project GRES
            # into TRES, CfgTRES reports 0 GPUs while sinfo %G reports
            # the real count, and AllocTRES would silently under-report
            # the allocation.
            cfg_tres = details.get('CfgTRES', '')
            alloc_tres = details.get('AllocTRES', '')
            if get_gpu_count_from_tres(cfg_tres) >= total_gpus:
                allocated_gpus = get_gpu_count_from_tres(alloc_tres)
                allocated_by_type = get_gpu_counts_by_type(alloc_tres)
                use_tres = True
        if not use_tres and total_gpus > 0:
            # Fall back to job-level accounting via squeue.
            # TODO(zhwu): move to enum
            if state in ('alloc', 'mix', 'drain', 'drng', 'drained', 'resv',
                         'comp'):
                if jobs_gres_by_node is None:
                    jobs_gres = _get_all_jobs_gres(slurm_client).get(
                        node_name, [])
                else:
                    jobs_gres = jobs_gres_by_node.get(node_name, [])
                if jobs_gres:
                    for job_line in jobs_gres:
                        for job_gpu_type, job_gpu_count in (
                                get_gpu_counts_by_type(job_line).items()):
                            allocated_gpus += job_gpu_count
                            allocated_by_type[job_gpu_type] = (
                                allocated_by_type.get(job_gpu_type, 0) +
                                job_gpu_count)
                elif state == 'alloc':
                    # If no GRES info found but node is fully allocated,
                    # assume all GPUs are in use.
                    allocated_gpus = total_gpus
            elif state == 'idle':
                allocated_gpus = 0

        if state in ('down', 'drain', 'drng', 'maint'):
            free_by_type = {gpu_type: 0 for gpu_type in gpu_counts}
        else:
            free_by_type = _get_free_gpus_by_type(gpu_counts, allocated_by_type,
                                                  allocated_gpus)

        # Different raw types can share a canonical name, so merge them.
        gpus_by_name: Dict[str, Dict[str, Any]] = {}
        for raw_type, count in gpu_counts.items():
            gpu_name = ('GPU' if raw_type is None else
                        canonicalize_raw_gpu_name(raw_type))
            gpu = gpus_by_name.setdefault(gpu_name, {
                'gpu_type': gpu_name,
                'total_gpus': 0,
                'free_gpus': 0,
            })
            gpu['total_gpus'] += count
            gpu['free_gpus'] += free_by_type[raw_type]
        gpus = list(gpus_by_name.values())

        # CPU/memory allocation + sampled usage from scontrol. All of
        # these are None when scontrol was unavailable or reported N/A
        # (e.g. on down nodes).
        cpu_alloc = _parse_int_or_none(details.get('CPUAlloc'))
        cpu_tot = _parse_int_or_none(details.get('CPUTot'))
        free_vcpus = None
        if cpu_alloc is not None and cpu_tot is not None:
            free_vcpus = max(0, cpu_tot - cpu_alloc)
        # scontrol reports memory in MB.
        alloc_mem_mb = _parse_int_or_none(details.get('AllocMem'))
        real_mem_mb = _parse_int_or_none(details.get('RealMemory'))
        free_alloc_memory_gb = None
        if alloc_mem_mb is not None and real_mem_mb is not None:
            free_alloc_memory_gb = round(
                max(0, real_mem_mb - alloc_mem_mb) / 1024.0, 2)
        free_mem_mb = _parse_int_or_none(details.get('FreeMem'))
        free_memory_gb = (round(free_mem_mb /
                                1024.0, 2) if free_mem_mb is not None else None)
        cpu_load = _parse_float_or_none(details.get('CPULoad'))

        slurm_nodes_info[node_name] = {
            'node_name': node_name,
            'slurm_cluster_name': slurm_cluster_name,
            'partitions': [partition],
            'node_state': state,
            # The first GPU type only, for consumers that expect a single type
            # per node. `gpus` has all of them.
            'gpu_type': gpus[0]['gpu_type'] if gpus else None,
            'total_gpus': gpus[0]['total_gpus'] if gpus else 0,
            'free_gpus': gpus[0]['free_gpus'] if gpus else 0,
            'gpus': gpus,
            'vcpu_count': node_info.cpus,
            'memory_gb': round(node_info.memory_gb, 2),
            # Scheduler-allocation view: CPUs / memory not reserved by
            # jobs on this node.
            'free_vcpus': free_vcpus,
            'free_alloc_memory_gb': free_alloc_memory_gb,
            # Sampled-usage view: slurmd-reported load average and free
            # OS memory.
            'cpu_load': cpu_load,
            'free_memory_gb': free_memory_gb,
        }

    for node_info in slurm_nodes_info.values():
        partitions = node_info.pop('partitions')
        node_info['partition'] = ','.join(str(p) for p in partitions)

    return list(slurm_nodes_info.values())


def get_slurm_cluster_inventory(
        slurm_cluster_name: str) -> SlurmClusterInventory:
    """Get nodes, running GPU jobs, and the default partition for a cluster.

    The underlying Slurm commands run concurrently in one remote invocation.
    Node information is required; jobs and partition metadata are best-effort.
    """
    slurm_client = _get_slurm_inventory_client(slurm_cluster_name)
    snapshot = slurm_client.get_inventory_snapshot()
    jobs_gres_by_node: Optional[Dict[str, List[str]]] = None
    if snapshot.jobs is not None:
        jobs_gres_by_node = {
            node_name: [job.gres_str for job in jobs
                       ] for node_name, jobs in snapshot.jobs.items()
        }
    nodes = _build_slurm_node_info_list(slurm_cluster_name, slurm_client,
                                        snapshot.node_infos,
                                        snapshot.node_details,
                                        jobs_gres_by_node)
    default_partition = None
    if snapshot.partitions is not None:
        default_partition = next((partition.name
                                  for partition in snapshot.partitions
                                  if partition.is_default), None)
    return SlurmClusterInventory(nodes=nodes,
                                 jobs=snapshot.jobs or {},
                                 default_partition=default_partition)


def slurm_cluster_names() -> List[str]:
    """Gets the names of the Slurm clusters this server is configured with.

    Derived from ~/.slurm/config and the ``allowed_clusters`` config alone —
    nothing here contacts a login node, so a cluster that is currently
    unreachable is still reported. Callers that need node or GPU data still
    have to query the cluster itself.

    Returns:
        List[str]: The configured and allowed Slurm cluster names.
    """
    return clouds.Slurm.existing_allowed_clusters()


def slurm_node_info(
        slurm_cluster_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Gets detailed information for each node in the Slurm cluster(s).

    Args:
        slurm_cluster_name: The Slurm cluster to query. If None, node info
            is aggregated across all existing allowed Slurm clusters.

    Returns:
        List[Dict[str, Any]]: One dictionary per node with keys:
            node_name, slurm_cluster_name, partition (comma-joined),
            node_state, gpu_type, total_gpus, free_gpus, gpus, vcpu_count,
            memory_gb, and the scontrol-derived enrichment fields
            free_vcpus / free_alloc_memory_gb (scheduler allocation) and
            cpu_load / free_memory_gb (slurmd-sampled usage) — the
            enrichment fields are None when scontrol is unavailable or
            reports N/A. gpus has one dictionary (gpu_type, total_gpus,
            free_gpus) per GPU type on the node, while the top-level
            gpu_type, total_gpus and free_gpus cover the first type only.

    Raises:
        exceptions.CommandError: If a single cluster is explicitly requested
            and querying it fails. Failures are never raised when aggregating
            across clusters, so that one unreachable cluster does not hide the
            nodes of the reachable ones.
    """
    if slurm_cluster_name is not None:
        # An explicitly requested cluster propagates query failures, so that
        # callers can tell an unreachable cluster apart from a cluster with no
        # nodes. `sky show-gpus` and the dashboard's per-cluster GPU tile rely
        # on this to report the cluster as failed instead of empty, see
        # `core.realtime_slurm_gpu_availability`.
        try:
            return _get_slurm_node_info_list(
                slurm_cluster_name=slurm_cluster_name)
        except (FileNotFoundError, RuntimeError, subprocess.TimeoutExpired,
                exceptions.NotSupportedError) as e:
            logger.debug(f'Could not retrieve Slurm node info: {e}')
            return []

    clusters_to_query = clouds.Slurm.existing_allowed_clusters()
    if not clusters_to_query:
        return []

    def _query_cluster(cluster_name: str) -> List[Dict[str, Any]]:
        try:
            return _get_slurm_node_info_list(slurm_cluster_name=cluster_name)
        except Exception as e:  # pylint: disable=broad-except
            # Best-effort aggregation: an unreachable login node raises
            # exceptions.CommandError and a malformed ~/.slurm/config entry
            # raises KeyError. run_in_parallel re-raises the first exception,
            # so anything escaping here would drop every cluster's nodes.
            logger.warning(
                f'Skipping Slurm cluster {cluster_name!r} while collecting '
                f'node info: {common_utils.format_exception(e)}')
            return []

    node_info_lists = subprocess_utils.run_in_parallel(_query_cluster,
                                                       clusters_to_query)
    return [
        node_info for node_info_list in node_info_lists
        for node_info in node_info_list
    ]


def is_inside_slurm_cluster() -> bool:
    # New allocations write the marker under the runtime dir's .sky/.
    # That path resolves in both the host and container shapes.
    # Older allocations only wrote it to $HOME, so keep that as a fallback.
    if os.path.exists(
            runtime_utils.get_runtime_dir_path(
                os.path.join('.sky', SLURM_MARKER_FILE))):
        return True
    marker_file = os.path.join(os.path.expanduser('~'), SLURM_MARKER_FILE)
    return os.path.exists(marker_file)


def get_partitions(cluster_name: str) -> List[str]:
    """Get unique partition names available in a Slurm cluster.

    Args:
        cluster_name: Name of the Slurm cluster.

    Returns:
        List of unique partition names available in the cluster.
        The default partition appears first,
        and the rest are sorted alphabetically.
    """
    partitions_info = get_partition_infos(cluster_name)
    default_partitions = []
    other_partitions = []
    for partition in partitions_info.values():
        if partition.is_default:
            default_partitions.append(partition.name)
        else:
            other_partitions.append(partition.name)
    return default_partitions + sorted(other_partitions)


def get_partition_info(cluster_name: str,
                       partition_name: str) -> Optional[slurm.SlurmPartition]:
    return get_partition_infos(cluster_name=cluster_name).get(partition_name)


def get_partition_infos(cluster_name: str) -> Dict[str, slurm.SlurmPartition]:
    """Get the partition information visible to the current Slurm user."""
    return _get_partition_infos(cluster_name, get_submit_user(cluster_name))


# Cache the partitions for 1 hour, we do not expect them to change frequently.
@annotations.ttl_cache(scope='global',
                       timer=time.time,
                       maxsize=128,
                       ttl=60 * 60)
def _get_partition_infos(
        cluster_name: str,
        slurm_user: Optional[str]) -> Dict[str, slurm.SlurmPartition]:
    try:
        slurm_config = get_slurm_ssh_config()
        slurm_config_dict = slurm_config.lookup(cluster_name)

        client = slurm.SlurmClient(
            slurm_config_dict['hostname'],
            int(slurm_config_dict.get('port', 22)),
            slurm_config_dict['user'],
            get_identity_file(slurm_config_dict),
            ssh_proxy_command=slurm_config_dict.get('proxycommand', None),
            ssh_proxy_jump=slurm_config_dict.get('proxyjump', None),
            identities_only=get_identities_only(slurm_config_dict),
            slurm_user=slurm_user,
        )

        partitions_info = client.get_partitions_info()
    except Exception as e:  # pylint: disable=broad-except
        raise ValueError(
            f'Failed to get partitions for cluster '
            f'{cluster_name}: {common_utils.format_exception(e)}') from e

    return {partition.name: partition for partition in partitions_info}


def format_slurm_duration(duration_seconds: Optional[int]) -> str:
    """Format the duration in seconds into a Slurm duration string.
    Slurm duration string is in the format of [days-]hours:minutes:seconds.

    if duration_seconds is None, return 'UNLIMITED'.

    Example:
        format_slurm_duration(10000) -> 0-02:46:40
        format_slurm_duration(100000) -> 1-03:46:40
        format_slurm_duration(1000000) -> 11-13:46:40
        format_slurm_duration(None) -> 'UNLIMITED'

    Args:
        duration_seconds: The duration in seconds.

    Returns:
        The duration in a Slurm duration string.
    """
    if duration_seconds is None:
        return 'UNLIMITED'
    days = duration_seconds // (24 * 3600)
    hours = (duration_seconds % (24 * 3600)) // 3600
    minutes = (duration_seconds % 3600) // 60
    seconds = duration_seconds % 60
    return f'{days}-{hours:02}:{minutes:02}:{seconds:02}'


# See: https://slurm.schedmd.com/sbatch.html#OPT_time
_TIME_FORMAT_RE = re.compile(schemas.SLURM_SBATCH_TIME_PATTERN)


def validate_sbatch_time(value: str) -> None:
    """Validate that a user-supplied sbatch --time value is well-formed.

    Reject malformed values up front (at config-load / directive-build time)
    rather than letting `sbatch` reject the directive at submit time, which
    yields a less actionable error.

    Raises:
        ValueError: If the value does not match a Slurm-accepted time format.
    """
    # Use fullmatch (not match) so trailing whitespace or newlines are
    # rejected — `$` would match before a final newline due to Python's
    # MULTILINE default and let `'5\n'` slip through.
    if not _TIME_FORMAT_RE.fullmatch(value):
        raise ValueError(
            f'Invalid slurm.sbatch_options.time {value!r}. '
            'Accepted formats: m, m:s, h:m:s, d-h, d-h:m, d-h:m:s, '
            'UNLIMITED, INFINITE, -1.')


def srun_sshd_command(
    job_id: str,
    target_node: str,
    unix_user: str,
    cluster_name_on_cloud: str,
    is_container_image: bool,
) -> str:
    """Build srun command for launching sshd -i inside a Slurm job.

    This is used by the API server to proxy SSH connections to Slurm jobs
    via sshd running in inetd mode within srun.

    Args:
        job_id: The Slurm job ID
        target_node: The target compute node hostname
        unix_user: The Unix user for the job
        cluster_name_on_cloud: SkyPilot cluster name on Slurm side.
        is_container_image: Whether the cluster is on containers.

    Returns:
        List of command arguments to be extended to ssh base command
    """
    # We use ~username to ensure we use the real home of the user ssh'ing in,
    # because we override the home directory in SlurmCommandRunner.run.
    user_home_ssh_dir = f'~{unix_user}/.ssh'

    # TODO(kevin): SSH sessions don't inherit Slurm env vars (SLURM_*, CUDA_*,
    # etc.) because sshd/dropbear spawns a fresh shell. Fix by capturing env
    # to a file and sourcing it.

    if is_container_image:
        # Dropbear + socat bridge for container mode.
        # See slurm-ray.yml.j2 for why we use Dropbear instead of OpenSSH.
        # Dropbear's -i (inetd) mode expects a socket fd on stdin, but srun
        # provides pipes. socat bridges stdin/stdout to a TCP socket.
        ssh_bootstrap_cmd = (
            # Find dropbear in PATH
            'DROPBEAR=$(command -v dropbear); '
            'if [ -z "$DROPBEAR" ]; then '
            'echo "dropbear not found" >&2; exit 1; fi; '
            # Find a free port in the ephemeral range
            'while :; do '
            'PORT=$((30000 + RANDOM % 30000)); '
            'ss -tln | awk \'{print $4}\' | grep -q ":$PORT$" || break; '
            'done; '
            # Start dropbear and wait for it to bind
            '"$DROPBEAR" -F -s -R -p "127.0.0.1:$PORT" & '
            'DROPBEAR_PID=$!; '
            'trap "kill $DROPBEAR_PID 2>/dev/null" EXIT; '
            'for i in $(seq 1 50); do '
            'ss -tlnp 2>/dev/null | grep -q ":$PORT.*pid=$DROPBEAR_PID" '
            '&& break; sleep 0.1; done; '
            'if ! ss -tlnp 2>/dev/null | '
            'grep -q ":$PORT.*pid=$DROPBEAR_PID"; then '
            'echo "Error: Timed out waiting for dropbear to start." >&2; '
            'exit 1; fi; '
            'socat STDIO TCP:127.0.0.1:$PORT')
        return shlex.join([
            'srun',
            '--propagate=NONE',
            '--chdir=/tmp',
            '--overlap',
            '--quiet',
            '--unbuffered',
            '--jobid',
            job_id,
            '--nodes=1',
            '--ntasks=1',
            '--ntasks-per-node=1',
            '-w',
            target_node,
            '--container-remap-root',
            f'--container-name='
            f'{pyxis_container_name(cluster_name_on_cloud)}:exec',
            '/bin/bash',
            '-c',
            ssh_bootstrap_cmd,
        ])

    # Non-container: OpenSSH sshd
    return shlex.join([
        'srun',
        '--propagate=NONE',
        '--chdir=/tmp',
        '--quiet',
        '--unbuffered',
        '--overlap',
        '--jobid',
        job_id,
        '-w',
        target_node,
        '/usr/sbin/sshd',
        '-i',  # Uses stdin/stdout
        '-e',  # Writes errors to stderr
        '-f',  # Use /dev/null to avoid reading system sshd_config
        '/dev/null',
        '-h',
        f'{user_home_ssh_dir}/{SLURM_SSHD_HOST_KEY_FILENAME}',
        '-o',
        f'AuthorizedKeysFile={user_home_ssh_dir}/authorized_keys',
        '-o',
        'PasswordAuthentication=no',
        '-o',
        'PubkeyAuthentication=yes',
        # If UsePAM is enabled, we will not be able to run sshd(8)
        # as a non-root user.
        # See https://man7.org/linux/man-pages/man5/sshd_config.5.html
        '-o',
        'UsePAM=no',
        '-o',
        f'AcceptEnv={constants.SKY_CLUSTER_NAME_ENV_VAR_KEY}',
    ])
