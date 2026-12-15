"""SSH Node Pool config and uploaded keys are written owner-only.

The pool config can hold sudo passwords and the keys directory holds private
keys, so neither should be readable by other local users, regardless of umask
or the mode of a file that already exists.
"""
import os
import stat
import sys
from unittest import mock

import pytest

from sky.ssh_node_pools import constants
from sky.ssh_node_pools import core

_POOLS = {
    'prod': {
        'user': 'ubuntu',
        'password': 'pool-sudo-secret',
        'hosts': ['10.0.0.1'],
    },
}

posix_only = pytest.mark.skipif(sys.platform == 'win32',
                                reason='POSIX file modes')


def _make_manager(tmp_path, monkeypatch) -> core.SSHNodePoolManager:
    monkeypatch.setattr(constants, 'DEFAULT_SSH_NODE_POOLS_PATH',
                        str(tmp_path / 'ssh_node_pools.yaml'))
    monkeypatch.setattr(constants, 'NODE_POOLS_KEY_DIR',
                        str(tmp_path / 'ssh_keys'))
    return core.SSHNodePoolManager()


@pytest.fixture
def open_umask():
    old = os.umask(0)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_files_are_created_with_owner_only_mode(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    with mock.patch.object(core.os, 'open', wraps=os.open) as spy:
        manager.save_all_pools(_POOLS)
        manager.save_ssh_key('prod-key', 'PRIVATE KEY')
    paths = [str(manager.config_path), str(manager.keys_dir / 'prod-key')]
    assert [str(c.args[0]) for c in spy.call_args_list] == paths
    assert all(c.kwargs['mode'] == 0o600 for c in spy.call_args_list)
    assert manager.get_all_pools() == _POOLS


@posix_only
@pytest.mark.usefixtures('open_umask')
def test_new_files_are_owner_only(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    manager.save_all_pools(_POOLS)
    key_path = manager.save_ssh_key('prod-key', 'PRIVATE KEY')

    assert _mode(manager.keys_dir) == 0o700
    assert _mode(manager.config_path) == 0o600
    assert _mode(key_path) == 0o600


@posix_only
def test_existing_files_are_tightened(tmp_path, monkeypatch):
    manager = _make_manager(tmp_path, monkeypatch)
    manager.config_path.write_text('{}\n', encoding='utf-8')
    os.chmod(manager.config_path, 0o644)
    key_path = manager.keys_dir / 'prod-key'
    key_path.write_text('old', encoding='utf-8')
    os.chmod(key_path, 0o644)

    manager.save_all_pools(_POOLS)
    manager.save_ssh_key('prod-key', 'PRIVATE KEY')

    assert _mode(manager.config_path) == 0o600
    assert _mode(key_path) == 0o600
    assert key_path.read_text(encoding='utf-8') == 'PRIVATE KEY'
