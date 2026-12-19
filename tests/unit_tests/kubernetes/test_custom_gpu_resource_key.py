"""Tests for the per-context `kubernetes.custom_gpu_resource_key` setting."""
from typing import Any, Dict
from unittest import mock

import pytest

from sky import skypilot_config
from sky.provision.kubernetes import utils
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


def test_workspace_setting(server_config):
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
    assert utils.get_gpu_resource_key_from_nodes([], _ACCEL_CTX) == _ACCEL_KEY
    assert utils.get_gpu_resource_key_from_nodes(_GPU_NODES,
                                                 _GPU_CTX) == 'nvidia.com/gpu'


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
        assert utils._custom_gpu_resource_key(None) == _ACCEL_KEY
        assert utils._custom_gpu_resource_key(in_cluster) == _ACCEL_KEY
        assert _ACCEL_KEY in utils.get_handled_taint_keys(None)
    with mock.patch.object(utils,
                           'is_incluster_config_available',
                           return_value=False):
        # Outside a cluster, None is the kubeconfig's current context.
        assert utils._custom_gpu_resource_key(None) is None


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
])
def test_schema(value, valid):
    from sky.utils import common_utils  # pylint: disable=import-outside-toplevel
    from sky.utils import schemas  # pylint: disable=import-outside-toplevel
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
