"""SSH Node Pool management core functionality."""
import functools
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from sky import clouds
from sky.ssh_node_pools import constants
from sky.ssh_node_pools import deploy
from sky.usage import usage_lib
from sky.utils import common_utils
from sky.utils import yaml_utils


class SSHNodePoolManager:
    """Manager for SSH Node Pool configurations."""

    def __init__(self):
        self.config_path = Path(constants.DEFAULT_SSH_NODE_POOLS_PATH)
        self.keys_dir = Path(constants.NODE_POOLS_KEY_DIR)
        self.keys_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get_all_pools(self) -> Dict[str, Any]:
        """Read all SSH Node Pool configurations from YAML file."""
        if not self.config_path.exists():
            return {}

        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                return yaml_utils.safe_load(f) or {}
        except Exception as e:
            raise RuntimeError(
                f'Failed to read SSH Node Pool config: {e}') from e

    def save_all_pools(self, pools_config: Dict[str, Any]) -> None:
        """Write SSH Node Pool configurations to YAML file."""
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            # The config can hold sudo passwords, so keep it owner-only.
            with open(self.config_path,
                      'w',
                      encoding='utf-8',
                      opener=functools.partial(os.open, mode=0o600)) as f:
                # The mode above only applies to new files; restrict an
                # existing one before anything is written to it.
                os.chmod(self.config_path, 0o600)
                yaml.dump(pools_config, f, default_flow_style=False)
        except Exception as e:
            raise RuntimeError(
                f'Failed to save SSH Node Pool config: {e}') from e

    def update_pools(self, pools_config: Dict[str, Any]) -> None:
        """Update SSH Node Pool configurations."""
        all_pools = self.get_all_pools()
        all_pools.update(pools_config)
        self.save_all_pools(all_pools)

    def add_or_update_pool(self, pool_name: str,
                           pool_config: Dict[str, Any]) -> None:
        """Add or update a single SSH Node Pool configuration."""
        # Validate pool configuration
        self._validate_pool_config(pool_config)

        all_pools = self.get_all_pools()
        all_pools[pool_name] = pool_config
        self.save_all_pools(all_pools)

    def delete_pool(self, pool_name: str) -> bool:
        """Delete a SSH Node Pool configuration."""
        all_pools = self.get_all_pools()
        if pool_name in all_pools:
            del all_pools[pool_name]
            self.save_all_pools(all_pools)
            return True
        return False

    def save_ssh_key(self, key_name: str, key_content: str) -> str:
        """Save SSH private key to ~/.sky/ssh_keys/ directory."""
        # Validate key name
        if not key_name or '/' in key_name or key_name.startswith('.'):
            raise ValueError('Invalid key name')

        key_path = self.keys_dir / key_name
        try:
            # Create the file as 0o600 so the key is never readable by others,
            # and chmod an existing file before the key is written to it.
            with open(key_path,
                      'w',
                      encoding='utf-8',
                      opener=functools.partial(os.open, mode=0o600)) as f:
                os.chmod(key_path, 0o600)
                f.write(key_content)
            return str(key_path)
        except Exception as e:
            raise RuntimeError(f'Failed to save SSH key: {e}') from e

    def list_ssh_keys(self) -> List[str]:
        """List available SSH key files."""
        if not self.keys_dir.exists():
            return []
        try:
            return [f.name for f in self.keys_dir.iterdir() if f.is_file()]
        except Exception:  # pylint: disable=broad-except
            return []

    def _validate_pool_config(self, config: Dict[str, Any]) -> None:
        """Validate SSH Node Pool configuration."""
        if 'hosts' not in config:
            raise ValueError('Pool configuration must include `hosts`')

        if not isinstance(config['hosts'], list) or not config['hosts']:
            raise ValueError('`hosts` must be a non-empty list')

        # Validate user field
        if not config.get('user', '').strip():
            raise ValueError('Pool configuration must include `user`')

        # Validate authentication - must have either identity_file or password
        if not config.get('identity_file') and not config.get('password'):
            raise ValueError('Pool configuration must include '
                             'either `identity_file` or `password`')


def get_all_pools() -> Dict[str, Any]:
    """Get all SSH Node Pool configurations."""
    manager = SSHNodePoolManager()
    return manager.get_all_pools()


# Keys in a pool config, at the pool level and inside each `hosts` entry, that
# hold a credential or point at one. `prepare_hosts_info` writes the sudo
# password into every host entry, so both levels have to be covered. Key
# locations are hidden for the same reason the key inventory
# (GET /ssh_node_pools/keys) is admin-only.
_SECRET_POOL_KEYS = frozenset({'password', 'identity_file'})


def redact_pool_secrets(pools: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``pools`` with credential fields removed.

    Used for callers who may read the pool registry but not manage it. The
    input is not modified.
    """
    redacted: Dict[str, Any] = {}
    for pool_name, pool_config in pools.items():
        if not isinstance(pool_config, dict):
            redacted[pool_name] = pool_config
            continue
        clean = {
            k: v for k, v in pool_config.items() if k not in _SECRET_POOL_KEYS
        }
        hosts = clean.get('hosts')
        if isinstance(hosts, list):
            clean['hosts'] = [
                {k: v for k, v in host.items() if k not in _SECRET_POOL_KEYS}
                if isinstance(host, dict) else host for host in hosts
            ]
        redacted[pool_name] = clean
    return redacted


def update_pools(pools_config: Dict[str, Any]) -> None:
    """Update SSH Node Pool configurations."""
    manager = SSHNodePoolManager()
    manager.update_pools(pools_config)


def delete_pool(pool_name: str) -> bool:
    """Delete a SSH Node Pool configuration."""
    manager = SSHNodePoolManager()
    return manager.delete_pool(pool_name)


def upload_ssh_key(key_name: str, key_content: str) -> str:
    """Upload SSH private key."""
    manager = SSHNodePoolManager()
    return manager.save_ssh_key(key_name, key_content)


def list_ssh_keys() -> List[str]:
    """List available SSH keys."""
    manager = SSHNodePoolManager()
    return manager.list_ssh_keys()


@usage_lib.entrypoint
def ssh_up(infra: Optional[str] = None, cleanup: bool = False) -> None:
    """Deploys or tears down a Kubernetes cluster on SSH targets.

    Args:
        infra: Name of the cluster configuration in ssh_node_pools.yaml.
            If None, the first cluster in the file is used.
        cleanup: If True, clean up the cluster instead of deploying.
    """
    deploy.run(cleanup=cleanup, infra=infra)


@usage_lib.entrypoint
def ssh_status(context_name: str) -> Tuple[bool, str]:
    """Check the status of an SSH Node Pool context.

    Args:
        context_name: The SSH context name (e.g., 'ssh-my-cluster')

    Returns:
        Tuple[bool, str]: (is_ready, reason)
            - is_ready: True if the SSH Node Pool is ready, False otherwise
            - reason: Explanation of the status
    """
    try:
        is_ready, reason = clouds.SSH.check_single_context(context_name)
        return is_ready, reason
    except Exception as e:  # pylint: disable=broad-except
        return False, ('Failed to check SSH context: '
                       f'{common_utils.format_exception(e)}')
