"""Tests for the per-context `kubernetes.custom_gpu_resource_key` setting."""
from typing import Any, Dict
from unittest import mock

import pytest

from sky import skypilot_config
from sky.provision.kubernetes import utils
from sky.server import plugins
from sky.skylet import constants
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import schemas
from sky.utils import yaml_utils

_ACCEL_CTX = 'accel-ctx'
_GPU_CTX = 'gpu-ctx'
_ACCEL_KEY = 'example.com/accel'


@pytest.fixture
def server_config(tmp_path, monkeypatch):
    """Loads `config` as the server's own config for the test."""

    def load(config: Dict[str, Any]) -> None:
        path = tmp_path / 'config.yaml'
        path.write_text(yaml_utils.dump_yaml_str(config))
        monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                           raising=False)
        monkeypatch.delenv('CUSTOM_GPU_RESOURCE_KEY', raising=False)
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', str(path))
        monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                            str(tmp_path / 'nonexistent.yaml'))
        monkeypatch.setattr(skypilot_config, '_global_config_context',
                            skypilot_config.ConfigContext())
        skypilot_config.reload_config()

    yield load
    monkeypatch.undo()
    skypilot_config.reload_config()


def _node(name: str, capacity: Dict[str, str]) -> utils.V1Node:
    return utils.V1Node.from_dict({
        'metadata': {
            'name': name,
            'labels': {}
        },
        'status': {
            'capacity': capacity,
            'allocatable': capacity
        },
    })


_GPU_NODES = [_node('gpu-node', {'cpu': '8', 'nvidia.com/gpu': '8'})]
_ACCEL_NODES = [_node('accel-node', {'cpu': '8', _ACCEL_KEY: '2'})]


def test_key_is_set_per_context(server_config):
    """The key applies to its context only: another context on the same API
    server keeps detecting nvidia.com/gpu."""
    server_config({
        'kubernetes': {
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            }
        }
    })
    assert utils.get_gpu_resource_key_from_nodes(_ACCEL_NODES,
                                                 _ACCEL_CTX) == _ACCEL_KEY
    assert utils.get_gpu_resource_key_from_nodes(_GPU_NODES,
                                                 _GPU_CTX) == 'nvidia.com/gpu'


def test_context_setting_overrides_the_top_level(server_config):
    server_config({
        'kubernetes': {
            'custom_gpu_resource_key': 'example.com/other',
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            },
        }
    })
    assert utils.get_gpu_resource_key_from_nodes([], _ACCEL_CTX) == _ACCEL_KEY
    assert utils.get_gpu_resource_key_from_nodes(
        [], _GPU_CTX) == 'example.com/other'


def test_workspace_setting_is_not_read(server_config):
    # The key describes the cluster, and is read where no workspace is active,
    # so a workspace cannot set it.
    server_config({
        'workspaces': {
            'default': {
                'kubernetes': {
                    'context_configs': {
                        _ACCEL_CTX: {
                            'custom_gpu_resource_key': _ACCEL_KEY
                        }
                    }
                }
            }
        }
    })
    assert utils.get_custom_gpu_resource_key(_ACCEL_CTX) is None


@pytest.mark.parametrize('kubernetes', [
    {
        'custom_gpu_resource_key': _ACCEL_KEY
    },
    {
        'context_configs': {
            _ACCEL_CTX: {
                'custom_gpu_resource_key': _ACCEL_KEY
            }
        }
    },
])
def test_schema_rejects_workspace_setting(kubernetes, monkeypatch):
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')
    monkeypatch.setattr(plugins, 'plugins_loaded', lambda: True)
    config = {'workspaces': {'team-a': {'kubernetes': kubernetes}}}
    with pytest.raises(ValueError):
        common_utils.validate_schema(config, schemas.get_config_schema(), '')


def test_setting_takes_precedence_over_the_env_var(server_config, monkeypatch):
    server_config({
        'kubernetes': {
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            }
        }
    })
    monkeypatch.setenv('CUSTOM_GPU_RESOURCE_KEY', 'example.com/env')
    assert utils.get_gpu_resource_key_from_nodes([], _ACCEL_CTX) == _ACCEL_KEY
    # Contexts without the setting keep the env var, which applies to all.
    assert utils.get_gpu_resource_key_from_nodes(_GPU_NODES,
                                                 _GPU_CTX) == 'example.com/env'


def test_in_cluster_context_is_read_by_name(server_config):
    # Provisioning passes None for the in-cluster context (it authenticates
    # with in-cluster auth); its setting is under the in-cluster name, the
    # same name the pod's resource request was rendered with.
    in_cluster = utils.kubernetes.in_cluster_context_name()
    server_config({
        'kubernetes': {
            'context_configs': {
                in_cluster: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            }
        }
    })
    with mock.patch.object(utils,
                           'is_incluster_config_available',
                           return_value=True):
        assert utils.get_custom_gpu_resource_key(None) == _ACCEL_KEY
        assert utils.get_custom_gpu_resource_key(in_cluster) == _ACCEL_KEY
        assert _ACCEL_KEY in utils.get_handled_taint_keys(None)
    with mock.patch.object(utils,
                           'is_incluster_config_available',
                           return_value=False):
        # Outside a cluster, None is the kubeconfig's current context.
        assert utils.get_custom_gpu_resource_key(None) is None


def test_get_gpu_resource_key_reads_the_context(server_config):
    server_config({
        'kubernetes': {
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            }
        }
    })
    nodes = {_ACCEL_CTX: _ACCEL_NODES, _GPU_CTX: _GPU_NODES}
    with mock.patch.object(
            utils,
            '_get_unfiltered_kubernetes_nodes',
            side_effect=lambda context, consistency: nodes[context]):
        assert utils._gpu_resource_key_helper(_ACCEL_CTX) == _ACCEL_KEY
        assert utils._gpu_resource_key_helper(_GPU_CTX) == 'nvidia.com/gpu'
    # A context whose nodes cannot be read still gets its key.
    with mock.patch.object(utils,
                           '_get_unfiltered_kubernetes_nodes',
                           side_effect=RuntimeError('unreachable')):
        assert utils._gpu_resource_key_helper(_ACCEL_CTX) == _ACCEL_KEY


def test_configured_key_does_not_list_nodes(server_config):
    """With the key configured, get_gpu_resource_key returns it without
    reading the cluster's nodes."""
    server_config({
        'kubernetes': {
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            }
        }
    })
    annotations.clear_request_level_cache()
    try:
        with mock.patch.object(
                utils, '_get_unfiltered_kubernetes_nodes') as list_nodes:
            assert utils.get_gpu_resource_key(_ACCEL_CTX) == _ACCEL_KEY
        list_nodes.assert_not_called()
    finally:
        annotations.clear_request_level_cache()


def test_handled_taint_keys_include_the_context_key(server_config):
    """A node tainted with its context's key stays available, as its pods
    tolerate that taint."""
    server_config({
        'kubernetes': {
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            }
        }
    })
    assert _ACCEL_KEY in utils.get_handled_taint_keys(_ACCEL_CTX)
    assert _ACCEL_KEY not in utils.get_handled_taint_keys(_GPU_CTX)
    assert 'nvidia.com/gpu' in utils.get_handled_taint_keys(_ACCEL_CTX)


def test_ssh_node_pools_do_not_read_kubernetes_config(server_config):
    """An SSH node pool (`ssh-<pool>` context) is not a Kubernetes cluster in
    config, so neither the top-level nor a same-named context setting applies
    to it."""
    server_config({
        'kubernetes': {
            'custom_gpu_resource_key': _ACCEL_KEY,
            'context_configs': {
                'ssh-pool': {
                    'custom_gpu_resource_key': _ACCEL_KEY
                }
            },
        }
    })
    assert utils.get_custom_gpu_resource_key('ssh-pool') is None
    assert utils.get_gpu_resource_key_from_nodes(_GPU_NODES,
                                                 'ssh-pool') == 'nvidia.com/gpu'
    assert utils.get_custom_gpu_resource_key(_GPU_CTX) == _ACCEL_KEY


def test_builtin_key_overrides_top_level_and_env_var(server_config,
                                                     monkeypatch):
    """An NVIDIA cluster on a server whose top-level key is custom sets
    `nvidia.com/gpu` for its context, which wins over both the top-level key
    and the environment variable."""
    server_config({
        'kubernetes': {
            'custom_gpu_resource_key': _ACCEL_KEY,
            'context_configs': {
                _GPU_CTX: {
                    'custom_gpu_resource_key': 'nvidia.com/gpu'
                }
            },
        }
    })
    monkeypatch.setenv('CUSTOM_GPU_RESOURCE_KEY', 'example.com/env')
    assert utils.get_gpu_resource_key_from_nodes(_GPU_NODES,
                                                 _GPU_CTX) == 'nvidia.com/gpu'
    assert utils.get_gpu_resource_key_from_nodes(_ACCEL_NODES,
                                                 _ACCEL_CTX) == _ACCEL_KEY


def test_without_the_setting_nothing_changes(server_config):
    server_config({})
    assert utils.get_gpu_resource_key_from_nodes(_GPU_NODES,
                                                 _GPU_CTX) == 'nvidia.com/gpu'
    assert utils.get_gpu_resource_key_from_nodes(
        [_node('amd', {'amd.com/gpu': '8'})], _GPU_CTX) == 'amd.com/gpu'
    assert utils.get_handled_taint_keys(
        _GPU_CTX) == utils.get_handled_taint_keys()


@pytest.mark.parametrize('value,valid', [
    (_ACCEL_KEY, True),
    ('vendor.example.com/chip-v2', True),
    ('no-slash', False),
    ('Example.com/accel', False),
    ('example.com/', False),
    ('nvidia.com/gpu', True),
    ('amd.com/gpu', True),
    ('google.com/tpu', False),
    ('aws.amazon.com/neuron', False),
    ('nvidia.com/mig-1g.10gb', False),
    ('nvidia.com/mig-3g.40gb', False),
    ('nvidia.com/migrate', True),
    ('a.' * 160 + 'com/chip', False),
])
def test_schema(value, valid):
    config = {
        'kubernetes': {
            'context_configs': {
                _ACCEL_CTX: {
                    'custom_gpu_resource_key': value
                }
            }
        }
    }
    if valid:
        common_utils.validate_schema(config, schemas.get_config_schema(), '')
    else:
        with pytest.raises(ValueError):
            common_utils.validate_schema(config, schemas.get_config_schema(),
                                         '')
