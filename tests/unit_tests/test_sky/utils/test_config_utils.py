import copy
import random

import pytest

from sky import exceptions
from sky.utils import config_utils
from sky.utils import yaml_utils


def test_nested_config(monkeypatch) -> None:
    """Test that the nested config works."""
    config = config_utils.Config()
    config.set_nested(('aws', 'ssh_proxy_command'), 'value')
    assert config == {'aws': {'ssh_proxy_command': 'value'}}

    assert config.get_nested(('admin_policy',), 'default') == 'default'
    config.set_nested(('aws', 'use_internal_ips'), True)
    assert config == {
        'aws': {
            'ssh_proxy_command': 'value',
            'use_internal_ips': True
        }
    }


def test_recursive_update_k8s_config():
    base_config = {
        'kubernetes': {
            'allowed_contexts': ['base1', 'base2'],
            'pod_config': {
                'containers': [{
                    'resources': {
                        'limits': {
                            'cpu': '1',
                            'memory': '1Gi'
                        },
                        'requests': {
                            'cpu': '0.5'
                        }
                    }
                }]
            }
        }
    }
    override_config = {
        'kubernetes': {
            'allowed_contexts': ['override1', 'override2'],
            'pod_config': {
                'containers': [{
                    'resources': {
                        'limits': {
                            'memory': '2Gi',
                        },
                        'requests': {
                            'memory': '1Gi'
                        }
                    }
                }]
            }
        }
    }

    config_utils._recursive_update(base_config, override_config)
    assert base_config['kubernetes']['allowed_contexts'] == [
        'override1', 'override2'
    ]
    container = base_config['kubernetes']['pod_config']['containers'][0]
    assert container['resources']['limits'] == {'cpu': '1', 'memory': '2Gi'}
    assert container['resources']['requests'] == {'cpu': '0.5', 'memory': '1Gi'}


def test_merge_k8s_configs_with_container_resources():
    """Test merging Kubernetes configs with container resource specifications."""
    base_config = {
        'containers': [{
            'resources': {
                'limits': {
                    'cpu': '1',
                    'memory': '1Gi'
                },
                'requests': {
                    'cpu': '0.5'
                }
            }
        }]
    }
    override_config = {
        'containers': [{
            'resources': {
                'limits': {
                    'memory': '2Gi'
                },
                'requests': {
                    'memory': '1Gi'
                }
            }
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)
    container = base_config['containers'][0]
    assert container['resources']['limits'] == {'cpu': '1', 'memory': '2Gi'}
    assert container['resources']['requests'] == {'cpu': '0.5', 'memory': '1Gi'}


def test_merge_k8s_configs_with_init_container_resources():
    """Test merging Kubernetes configs with initContainer specifications."""
    base_config = {
        'initContainers': [{
            'name': 'init-container',
            'image': 'init-image:latest',
        }]
    }
    override_config = {
        'initContainers': [{
            'name': 'init-container',
            'image': 'override-image:latest',
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)
    assert len(base_config['initContainers']) == 1
    container = base_config['initContainers'][0]
    assert container['image'] == 'override-image:latest'


def test_merge_k8s_configs_with_deeper_override():
    base_config = {
        'containers': [{
            'resources': {
                'limits': {
                    'cpu': '1',
                    'memory': '1Gi'
                },
            }
        }]
    }
    override_config = {
        'containers': [{
            'resources': {
                'limits': {
                    'memory': '2Gi'
                },
                'requests': {
                    'memory': '1Gi'
                }
            }
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)
    container = base_config['containers'][0]
    assert container['resources']['limits'] == {'cpu': '1', 'memory': '2Gi'}
    assert container['resources']['requests'] == {'memory': '1Gi'}


def test_config_nested_empty_intermediate():
    """Test setting nested config with empty intermediate dictionaries."""
    config = config_utils.Config()

    # Set deeply nested value with no existing intermediate dicts
    config.set_nested(('a', 'b', 'c', 'd'), 'value')
    assert config.get_nested(('a', 'b', 'c', 'd'), None) == 'value'

    # Verify intermediate dictionaries were created
    assert isinstance(config['a'], dict)
    assert isinstance(config['a']['b'], dict)
    assert isinstance(config['a']['b']['c'], dict)


def test_config_get_nested_with_override():
    """Test getting nested config with overrides."""
    config = config_utils.Config({'a': {'b': {'c': 1}}})

    # Test simple override
    value = config.get_nested(('a', 'b', 'c'),
                              default_value=None,
                              override_configs={'a': {
                                  'b': {
                                      'c': 2
                                  }
                              }})
    assert value == 2

    # Test override with allowed keys
    value = config.get_nested(('a', 'b', 'c'),
                              default_value=None,
                              override_configs={'a': {
                                  'b': {
                                      'c': 3
                                  }
                              }},
                              allowed_override_keys=[('a', 'b', 'c')])
    assert value == 3

    # Test override with disallowed keys
    with pytest.raises(ValueError):
        config.get_nested(('a', 'b', 'c'),
                          default_value=None,
                          override_configs={'a': {
                              'b': {
                                  'c': 4
                              }
                          }},
                          disallowed_override_keys=[('a', 'b', 'c')])


def test_merge_k8s_configs_with_image_pull_secrets():
    """Test merging Kubernetes configs with imagePullSecrets."""
    base_config = {'imagePullSecrets': [{'name': 'secret1'}]}
    override_config = {
        'imagePullSecrets': [{
            'name': 'secret2',
            'namespace': 'test'
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)
    assert len(base_config['imagePullSecrets']) == 1
    assert base_config['imagePullSecrets'][0]['name'] == 'secret2'
    assert base_config['imagePullSecrets'][0]['namespace'] == 'test'


def test_merge_k8s_configs_image_pull_secrets_empty_override_clears():
    """An empty override list clears the inherited secrets."""
    base_config = {'imagePullSecrets': [{'name': 'regcred'}]}

    config_utils.merge_k8s_configs(base_config, {'imagePullSecrets': []})
    assert base_config['imagePullSecrets'] == []


def test_merge_k8s_configs_image_pull_secrets_multiple():
    """More than one secret in the override replaces the base list."""
    base_config = {'imagePullSecrets': [{'name': 'regcred'}]}
    override_config = {
        'imagePullSecrets': [{
            'name': 'secret1'
        }, {
            'name': 'secret2'
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)
    assert base_config['imagePullSecrets'] == [{
        'name': 'secret1'
    }, {
        'name': 'secret2'
    }]


def test_merge_k8s_configs_image_pull_secrets_empty_base():
    """An empty base list must not be indexed into."""
    base_config = {'imagePullSecrets': []}

    config_utils.merge_k8s_configs(base_config,
                                   {'imagePullSecrets': [{
                                       'name': 'regcred'
                                   }]})
    assert base_config['imagePullSecrets'] == [{'name': 'regcred'}]


@pytest.mark.parametrize(
    'key,base_value,override_value',
    [
        ('containers', {
            'name': 'ray-node'
        }, [{
            'name': 'other'
        }]),
        ('tolerations', 'oops', [{
            'key': 'a'
        }]),
        # An atomic field is exempt only for a list override: a dict override
        # recurses into the base, so it still needs a dict there.
        ('imagePullSecrets', [{
            'name': 'regcred'
        }], {
            'name': 'other'
        }),
        ('imagePullSecrets', [{
            'name': 'regcred'
        }], 'oops'),
    ],
    ids=[
        'keyed-list-over-dict-base',
        'appended-list-over-scalar-base',
        'dict-over-atomic-list-base',
        'scalar-over-list-base',
    ])
def test_merge_k8s_configs_rejects_shape_mismatch(key, base_value,
                                                  override_value):
    """A dict/list/scalar mismatch is user input, not an internal error.

    Nested pod_config content is not type-checked by the schema, so these
    shapes reach the merge and used to raise a bare AssertionError/TypeError
    or silently replace the whole field.
    """
    base_config = {key: base_value}

    with pytest.raises(exceptions.InvalidSkyPilotConfigError, match=key):
        config_utils.merge_k8s_configs(base_config, {key: override_value})


def test_merge_k8s_configs_atomic_list_ignores_base_shape():
    """An atomic list replaces the base, so its shape is irrelevant."""
    base_config = {'imagePullSecrets': {'name': 'regcred'}}

    config_utils.merge_k8s_configs(base_config,
                                   {'imagePullSecrets': [{
                                       'name': 'other'
                                   }]})
    assert base_config['imagePullSecrets'] == [{'name': 'other'}]


@pytest.mark.parametrize('base_value', [{'runAsUser': 0}, [{'key': 'a'}], 'x'])
def test_merge_k8s_configs_null_override_clears(base_value):
    """An explicit null replaces the value, whatever shape the base has.

    Kubernetes reads a null field as absent, so this is how a config clears a
    subtree inherited from a lower-priority source.
    """
    base_config = {'securityContext': base_value}

    config_utils.merge_k8s_configs(base_config, {'securityContext': None})
    assert base_config == {'securityContext': None}


@pytest.mark.parametrize('key,override_value', [
    ('securityContext', {
        'runAsUser': 0
    }),
    ('containers', [{
        'name': 'x'
    }]),
    ('tolerations', [{
        'key': 'a'
    }]),
    ('imagePullSecrets', [{
        'name': 'regcred'
    }]),
    ('runtimeClassName', 'nvidia'),
    ('securityContext', None),
])
def test_merge_k8s_configs_adds_key_missing_from_base(key, override_value):
    """A key the base does not have is added as-is, whatever its shape.

    The shape check only applies to keys present on both sides, so it must not
    reject a field that only the higher-priority config sets.
    """
    base_config = {'unrelated': 1}

    config_utils.merge_k8s_configs(base_config, {key: override_value})
    assert base_config == {'unrelated': 1, key: override_value}


def test_merge_k8s_configs_allows_scalar_override():
    """Only container/scalar mismatches are rejected, not scalar retyping."""
    base_config = {'runtimeClassName': 'nvidia', 'replicas': 1}

    config_utils.merge_k8s_configs(base_config, {
        'runtimeClassName': 'gvisor',
        'replicas': '2'
    })
    assert base_config == {'runtimeClassName': 'gvisor', 'replicas': '2'}


def test_merge_k8s_configs_self_merge_keyed_lists_are_idempotent():
    """Self-merging must not duplicate items in lists with a patch merge key.

    Lists without a patch merge key are appended by design, so they are
    excluded here; callers that may self-merge must avoid it themselves.
    """
    pod_config = {
        'metadata': {
            'annotations': {
                'existing': 'annotation'
            }
        },
        'spec': {
            'containers': [{
                'name': 'ray-node',
                'env': [{
                    'name': 'FOO',
                    'value': 'bar'
                }],
                'args': ['--flag'],
            }],
            'volumes': [{
                'name': 'vol',
                'emptyDir': {}
            }],
            'imagePullSecrets': [{
                'name': 'regcred'
            }],
        },
    }
    expected = copy.deepcopy(pod_config)

    config_utils.merge_k8s_configs(pod_config, copy.deepcopy(pod_config))
    assert pod_config == expected


def test_merge_k8s_configs_self_merge_with_empty_image_pull_secrets():
    """Self-merge of a config that clears imagePullSecrets must not raise."""
    pod_config = {
        'spec': {
            'containers': [{
                'imagePullPolicy': 'IfNotPresent'
            }],
            'imagePullSecrets': [],
        }
    }

    config_utils.merge_k8s_configs(pod_config, copy.deepcopy(pod_config))
    assert pod_config['spec']['imagePullSecrets'] == []


def test_config_override_with_allowed_keys():
    """Test config override with allowed keys restrictions."""
    base_config = config_utils.Config({
        'aws': {
            'vpc_name': 'default-vpc',
            'security_group': 'default-sg'
        },
        'gcp': {
            'project_id': 'default-project'
        }
    })

    override_config = {
        'aws': {
            'vpc_name': 'custom-vpc'
        },
        'gcp': {
            'project_id': 'custom-project'  # This should fail
        }
    }

    # Only allow aws.vpc_name to be overridden
    allowed_keys = [('aws', 'vpc_name')]

    # We raise error whenever the override key is not in the allowed keys.
    with pytest.raises(ValueError, match='not in allowed override keys:'):
        base_config.get_nested(('aws', 'vpc_name'),
                               default_value=None,
                               override_configs=override_config,
                               allowed_override_keys=allowed_keys)

    # Should raise error when trying to override disallowed key
    with pytest.raises(ValueError, match='not in allowed override keys:'):
        base_config.get_nested(('gcp', 'project_id'),
                               default_value=None,
                               override_configs=override_config,
                               allowed_override_keys=allowed_keys)

    allowed_keys = [('aws', 'vpc_name'), ('gcp', 'project_id')]
    value = base_config.get_nested(('aws', 'vpc_name'),
                                   default_value=None,
                                   override_configs=override_config,
                                   allowed_override_keys=allowed_keys)
    assert value == 'custom-vpc'

    value = base_config.get_nested(('gcp', 'project_id'),
                                   default_value=None,
                                   override_configs=override_config,
                                   allowed_override_keys=allowed_keys)
    assert value == 'custom-project'

    override_config = {
        'aws': {
            'vpc_name': 'custom-vpc',
            'security_group': 'custom-sg'
        }
    }
    with pytest.raises(ValueError, match='not in allowed override keys:'):
        base_config.get_nested(('aws', 'vpc_name'),
                               default_value=None,
                               override_configs=override_config,
                               allowed_override_keys=allowed_keys)

    allowed_keys = [('aws', 'vpc_name'), ('aws', 'security_group')]
    value = base_config.get_nested(('aws', 'security_group'),
                                   default_value=None,
                                   override_configs=override_config,
                                   allowed_override_keys=allowed_keys)
    assert value == 'custom-sg'

    allowed_keys = [('aws',)]
    value = base_config.get_nested(('aws', 'vpc_name'),
                                   default_value=None,
                                   override_configs=override_config,
                                   allowed_override_keys=allowed_keys)
    assert value == 'custom-vpc'


def test_k8s_config_merge_with_multiple_volumes():
    """Test merging Kubernetes configs with multiple volume configurations."""
    base_config = {
        'volumes': [{
            'name': 'vol1',
            'hostPath': '/path1'
        }, {
            'name': 'vol2',
            'hostPath': '/path2'
        }],
        'volumeMounts': [{
            'name': 'vol1',
            'mountPath': '/mnt1'
        }, {
            'name': 'vol2',
            'mountPath': '/mnt2'
        }]
    }

    override_config = {
        'volumes': [
            {
                'name': 'vol1',
                'hostPath': '/new-path1'
            },  # Should update existing
            {
                'name': 'vol3',
                'hostPath': '/path3'
            }  # Should append
        ],
        'volumeMounts': [
            {
                'name': 'vol1',
                'mountPath': '/new-mnt1'
            },  # Should update existing
            {
                'name': 'vol3',
                'mountPath': '/mnt3'
            }  # Should append
        ]
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    # Check volumes
    assert len(base_config['volumes']) == 3
    vol1 = next(v for v in base_config['volumes'] if v['name'] == 'vol1')
    assert vol1['hostPath'] == '/new-path1'
    vol3 = next(v for v in base_config['volumes'] if v['name'] == 'vol3')
    assert vol3['hostPath'] == '/path3'

    # Check volumeMounts - mountPath is the merge key per K8s API spec,
    # so vol1 at /new-mnt1 is a new entry (different mountPath from /mnt1),
    # giving us 4 total: /mnt1, /mnt2, /new-mnt1, /mnt3
    assert len(base_config['volumeMounts']) == 4
    expected_mounts = [
        ('vol1', '/mnt1'),
        ('vol2', '/mnt2'),
        ('vol1', '/new-mnt1'),
        ('vol3', '/mnt3'),
    ]
    actual_mounts = [
        (m['name'], m['mountPath']) for m in base_config['volumeMounts']
    ]
    assert sorted(actual_mounts) == sorted(expected_mounts)


def test_k8s_config_merge_volumemounts_same_name_different_subpath():
    """Two volumeMounts sharing a volume name but different
    mountPath/subPath must both survive the merge. This is the
    standard K8s pattern for projecting Secret keys into paths."""
    base_config = {
        'volumes': [{
            'name': 'git-creds',
            'secret': {
                'secretName': 'creds'
            }
        }],
        'volumeMounts': []
    }

    override_config = {
        'volumeMounts': [{
            'name': 'git-creds',
            'mountPath': '/home/sky/.gitconfig',
            'subPath': 'gitconfig',
            'readOnly': True
        }, {
            'name': 'git-creds',
            'mountPath': '/home/sky/.git-credentials',
            'subPath': 'credentials',
            'readOnly': True
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    assert len(base_config['volumeMounts']) == 2
    expected_mounts = [
        ('git-creds', '/home/sky/.gitconfig'),
        ('git-creds', '/home/sky/.git-credentials'),
    ]
    actual_mounts = [
        (m['name'], m['mountPath']) for m in base_config['volumeMounts']
    ]
    assert sorted(actual_mounts) == sorted(expected_mounts)


def test_k8s_config_merge_volumemounts_same_name_base_and_override():
    """Override adds a volumeMount with same volume name as base but different
    mountPath. Both must survive."""
    base_config = {
        'volumeMounts': [{
            'name': 'shared-vol',
            'mountPath': '/data/a',
            'subPath': 'a'
        }]
    }
    override_config = {
        'volumeMounts': [{
            'name': 'shared-vol',
            'mountPath': '/data/b',
            'subPath': 'b'
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    assert len(base_config['volumeMounts']) == 2
    expected_mounts = [
        ('shared-vol', '/data/a'),
        ('shared-vol', '/data/b'),
    ]
    actual_mounts = [
        (m['name'], m['mountPath']) for m in base_config['volumeMounts']
    ]
    assert sorted(actual_mounts) == sorted(expected_mounts)


def test_nested_config_override_precedence():
    """Test that config overrides follow correct precedence rules."""
    base_config = config_utils.Config({
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'env': 'prod',
                        'team': 'ml'
                    }
                },
                'spec': {
                    'containers': [{
                        'resources': {
                            'limits': {
                                'cpu': '1',
                                'memory': '1Gi'
                            }
                        }
                    }]
                }
            }
        }
    })

    override_config = {
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'env': 'dev',  # Should override
                        'project': 'skypilot'  # Should add
                    }
                },
                'spec': {
                    'containers': [{
                        'resources': {
                            'limits': {
                                'memory': '2Gi'  # Should override
                            }
                        }
                    }]
                }
            }
        }
    }

    # Get nested value with override
    result = base_config.get_nested(('kubernetes', 'pod_config'),
                                    default_value=None,
                                    override_configs=override_config)

    # Check that labels were properly merged
    assert result['metadata']['labels'] == {
        'env': 'dev',
        'team': 'ml',
        'project': 'skypilot'
    }

    # Check that container resources were properly merged
    container = result['spec']['containers'][0]
    assert container['resources']['limits'] == {'cpu': '1', 'memory': '2Gi'}


def test_nested_config_override_with_nonexistent_key():
    """Test that config override with nonexistent key in base config."""
    base_config = config_utils.Config({})
    override_config = {
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'env': 'dev',
                        'project': 'skypilot'
                    }
                }
            }
        }
    }
    result = base_config.get_nested(('kubernetes', 'pod_config'),
                                    default_value=None,
                                    override_configs=override_config)
    assert result == override_config['kubernetes']['pod_config']


def test_get_cloud_config_value_from_dict_ssh_with_context():
    """Test get_cloud_config_value_from_dict for SSH cloud with context_configs."""
    # Test SSH cloud with context_configs
    dict_config = {
        'ssh': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'default': 'true'
                    }
                }
            },
            'context_configs': {
                'my-cluster': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'cluster': 'my-cluster'
                            }
                        }
                    },
                    'provision_timeout': 3600
                }
            }
        }
    }

    # Get context-specific pod_config
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='ssh',
        region='my-cluster',
        keys=('pod_config',),
        default_value={})

    expected = {'metadata': {'labels': {'cluster': 'my-cluster'}}}
    assert result == expected

    # Get context-specific provision_timeout
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='ssh',
        region='my-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert result == 3600

    # Get config for non-existent context (should return default)
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='ssh',
        region='non-existent-cluster',
        keys=('provision_timeout',),
        default_value=600)
    assert result == 600


def test_get_cloud_config_value_from_dict_ssh_without_context():
    """Test get_cloud_config_value_from_dict for SSH cloud without context."""
    dict_config = {
        'ssh': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'default': 'true'
                    }
                }
            },
            'provision_timeout': 1800
        }
    }

    # Get top-level pod_config (no context)
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='ssh',
        region=None,
        keys=('pod_config',),
        default_value={})

    expected = {'metadata': {'labels': {'default': 'true'}}}
    assert result == expected

    # Get top-level provision_timeout (no context)
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='ssh',
        region=None,
        keys=('provision_timeout',),
        default_value=600)
    assert result == 1800


def test_get_cloud_config_value_from_dict_kubernetes_with_context():
    """Test get_cloud_config_value_from_dict for Kubernetes cloud with context_configs."""
    dict_config = {
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'default': 'true'
                    }
                }
            },
            'context_configs': {
                'k8s-cluster-1': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'cluster': 'k8s-cluster-1'
                            }
                        }
                    },
                    'autoscaler': 'gke'
                }
            }
        }
    }

    # Get context-specific pod_config
    # Note: Context configs are MERGED with default configs, not replaced
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='kubernetes',
        region='k8s-cluster-1',
        keys=('pod_config',),
        default_value={})

    expected = {
        'metadata': {
            'labels': {
                'cluster': 'k8s-cluster-1',
                'default': 'true'  # Default label is preserved and merged
            }
        }
    }
    assert result == expected

    # Get context-specific autoscaler
    result = config_utils.get_cloud_config_value_from_dict(
        dict_config=dict_config,
        cloud='kubernetes',
        region='k8s-cluster-1',
        keys=('autoscaler',),
        default_value=None)
    assert result == 'gke'


def test_merge_k8s_configs_with_patch_merge_keys():
    """Test merging Kubernetes configs using patch merge keys."""
    base_config = {
        'env': [{
            'name': 'ENV1',
            'value': 'value1'
        }, {
            'name': 'ENV2',
            'value': 'value2'
        }],
        'ports': [{
            'containerPort': 8080,
            'protocol': 'TCP'
        }]
    }
    override_config = {
        'env': [{
            'name': 'ENV1',
            'value': 'updated_value1'
        }, {
            'name': 'ENV3',
            'value': 'value3'
        }],
        'ports': [{
            'containerPort': 8080,
            'protocol': 'UDP'
        }, {
            'containerPort': 9090,
            'protocol': 'TCP'
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    # Check env variables
    assert len(base_config['env']) == 3
    env1 = next(e for e in base_config['env'] if e['name'] == 'ENV1')
    assert env1['value'] == 'updated_value1'
    env3 = next(e for e in base_config['env'] if e['name'] == 'ENV3')
    assert env3['value'] == 'value3'

    # Check ports
    assert len(base_config['ports']) == 2
    port_8080 = next(
        p for p in base_config['ports'] if p['containerPort'] == 8080)
    assert port_8080['protocol'] == 'UDP'
    port_9090 = next(
        p for p in base_config['ports'] if p['containerPort'] == 9090)
    assert port_9090['protocol'] == 'TCP'


def test_merge_k8s_configs_with_sidecar_containers():
    """Test merging Kubernetes configs with sidecar containers.

    This test verifies that adding a sidecar container via pod_config
    correctly adds a new container instead of replacing the primary container.
    """
    base_config = {
        'spec': {
            'containers': [{
                'name': 'ray-node',
                'image': 'rayproject/ray:latest',
                'command': ['/bin/bash', '-c', '--'],
                'args': ['echo hello'],
                'resources': {
                    'requests': {
                        'cpu': '2',
                        'memory': '4Gi'
                    }
                }
            }]
        }
    }
    override_config = {
        'spec': {
            'containers': [{
                'name': 'sidecar',
                'image': 'busybox:latest',
                'command': ['sh', '-c', 'while true; do sleep 60; done'],
                'resources': {
                    'requests': {
                        'cpu': '100m',
                        'memory': '64Mi'
                    }
                }
            }]
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    # Verify both containers exist
    containers = base_config['spec']['containers']
    assert len(containers) == 2

    # Verify ray-node container is preserved
    ray_node = next(c for c in containers if c['name'] == 'ray-node')
    assert ray_node['image'] == 'rayproject/ray:latest'
    assert ray_node['command'] == ['/bin/bash', '-c', '--']
    assert ray_node['resources']['requests']['cpu'] == '2'

    # Verify sidecar container is added
    sidecar = next(c for c in containers if c['name'] == 'sidecar')
    assert sidecar['image'] == 'busybox:latest'
    assert sidecar['resources']['requests']['cpu'] == '100m'


def test_merge_k8s_configs_with_sidecar_and_primary_container_override():
    """Test merging configs that override the primary container and add a sidecar."""
    base_config = {
        'spec': {
            'containers': [{
                'name': 'ray-node',
                'image': 'rayproject/ray:latest',
                'resources': {
                    'requests': {
                        'cpu': '2',
                        'memory': '4Gi'
                    }
                }
            }]
        }
    }
    override_config = {
        'spec': {
            'containers': [
                {
                    'name': 'ray-node',  # Override primary container
                    'resources': {
                        'limits': {
                            'cpu': '4',
                            'memory': '8Gi'
                        }
                    }
                },
                {
                    'name': 'sidecar',  # Add sidecar container
                    'image': 'busybox:latest',
                }
            ]
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    containers = base_config['spec']['containers']
    assert len(containers) == 2

    # Verify ray-node container is merged (not replaced)
    ray_node = next(c for c in containers if c['name'] == 'ray-node')
    assert ray_node['image'] == 'rayproject/ray:latest'  # Preserved
    assert ray_node['resources']['requests']['cpu'] == '2'  # Preserved
    assert ray_node['resources']['limits']['cpu'] == '4'  # Added from override

    # Verify sidecar is added
    sidecar = next(c for c in containers if c['name'] == 'sidecar')
    assert sidecar['image'] == 'busybox:latest'


def test_merge_k8s_configs_args_replaced_not_extended():
    """Test that container args are replaced, not extended, when merging.

    This is a regression test for a bug where merging two containers with
    the same name would extend (concatenate) the args list instead of
    replacing it. For example, args: ["echo", "hello"] would become
    args: ["echo", "hello", "echo", "hello"] after merge.
    """
    base_config = {
        'spec': {
            'initContainers': [{
                'name': 'my-init',
                'image': 'busybox:latest',
                'args': ['echo', 'hello']
            }]
        }
    }
    override_config = {
        'spec': {
            'initContainers': [{
                'name': 'my-init',
                'image': 'busybox:latest',
                'args': ['echo', 'hello']
            }]
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    # Args should be replaced, not extended
    init_container = base_config['spec']['initContainers'][0]
    assert init_container['args'] == [
        'echo', 'hello'
    ], (f"Expected args to be replaced, not extended. Got: {init_container['args']}"
       )


def test_merge_k8s_configs_command_replaced_not_extended():
    """Test that container command is replaced, not extended, when merging.

    Similar to test_merge_k8s_configs_args_replaced_not_extended but for
    the command field.
    """
    base_config = {
        'spec': {
            'containers': [{
                'name': 'main',
                'image': 'nginx:latest',
                'command': ['/bin/sh', '-c']
            }]
        }
    }
    override_config = {
        'spec': {
            'containers': [{
                'name': 'main',
                'image': 'nginx:latest',
                'command': ['/bin/sh', '-c']
            }]
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    # Command should be replaced, not extended
    container = base_config['spec']['containers'][0]
    assert container['command'] == [
        '/bin/sh', '-c'
    ], (f"Expected command to be replaced, not extended. Got: {container['command']}"
       )


def test_merge_k8s_configs_args_override_replaces():
    """Test that args from override completely replace base args."""
    base_config = {
        'spec': {
            'containers': [{
                'name': 'main',
                'args': ['--old-flag', '--old-value']
            }]
        }
    }
    override_config = {
        'spec': {
            'containers': [{
                'name': 'main',
                'args': ['--new-flag', '--new-value']
            }]
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    container = base_config['spec']['containers'][0]
    assert container['args'] == [
        '--new-flag', '--new-value'
    ], (f"Expected args to be replaced with override. Got: {container['args']}")


def test_merge_k8s_configs_env_still_merged_by_name():
    """Test that env vars are still merged by name (existing behavior preserved)."""
    base_config = {
        'spec': {
            'containers': [{
                'name': 'main',
                'env': [{
                    'name': 'FOO',
                    'value': '1'
                }, {
                    'name': 'BAR',
                    'value': '2'
                }]
            }]
        }
    }
    override_config = {
        'spec': {
            'containers': [{
                'name': 'main',
                'env': [{
                    'name': 'FOO',
                    'value': 'updated'
                }, {
                    'name': 'BAZ',
                    'value': '3'
                }]
            }]
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    container = base_config['spec']['containers'][0]
    env_names = [e['name'] for e in container['env']]

    # All three env vars should exist (merged by name)
    assert len(container['env']) == 3
    assert 'FOO' in env_names
    assert 'BAR' in env_names
    assert 'BAZ' in env_names

    # FOO should be updated
    foo = next(e for e in container['env'] if e['name'] == 'FOO')
    assert foo['value'] == 'updated'


def test_merge_k8s_configs_claims_merged_by_name():
    """Container-level DRA resources.claims merge by name, no duplicates."""
    base_config = {
        'containers': [{
            'name': 'ray-node',
            'resources': {
                'claims': [
                    {
                        'name': 'roce-claim'
                    },
                    {
                        'name': 'cd'
                    },
                ],
            },
        }],
    }
    override_config = {
        'containers': [{
            'name': 'ray-node',
            'resources': {
                'claims': [
                    {
                        'name': 'roce-claim'
                    },
                    {
                        'name': 'cd'
                    },
                    {
                        'name': 'extra-claim'
                    },
                ],
            },
        }],
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    claims = base_config['containers'][0]['resources']['claims']
    names = [c['name'] for c in claims]
    assert len(claims) == 3
    assert names == ['roce-claim', 'cd', 'extra-claim']
    assert len(names) == len(set(names))


def test_redact_sensitive_values() -> None:
    """Secret values are hidden from a config that is about to be logged."""
    token = 'sky_eyJhbGciOiJIUzI1NiJ9.payload.signature'
    config = {
        'api_server': {
            'endpoint': 'https://api.example.com',
            'service_account_token': token,
        },
        'db': 'postgresql://user:hunter2@host:5432/state',
        'active_workspace': 'default',
        'logs': {
            'aws': {
                'credentials_file': '~/.aws/credentials'
            }
        },
    }
    original = copy.deepcopy(config)

    redacted = config_utils.redact_sensitive_values(config)

    assert redacted['api_server'][
        'service_account_token'] == config_utils.REDACTED_VALUE
    assert redacted['db'] == config_utils.REDACTED_VALUE
    # Non-secrets survive, including a field that merely names a credential
    # file rather than holding one.
    assert redacted['api_server']['endpoint'] == 'https://api.example.com'
    assert redacted['active_workspace'] == 'default'
    assert redacted['logs']['aws']['credentials_file'] == '~/.aws/credentials'
    # The caller still needs the real values, so the input is untouched.
    assert config == original


def test_redact_sensitive_values_docker_login_lists() -> None:
    """A docker login password is hidden inside any_of / ordered entries."""
    config = {
        'jobs': {
            'controller': {
                'resources': {
                    '_docker_login_config': {
                        'username': 'u',
                        'password': 'direct',
                    },
                    'any_of': [
                        {
                            '_docker_login_config': {
                                'password': 'in-any-of'
                            }
                        },
                        {
                            'infra': 'aws'
                        },
                    ],
                    'ordered': [{
                        '_docker_login_config': {
                            'password': 'in-ordered'
                        }
                    }],
                }
            }
        }
    }

    redacted = config_utils.redact_sensitive_values(config)

    resources = redacted['jobs']['controller']['resources']
    assert resources['_docker_login_config'][
        'password'] == config_utils.REDACTED_VALUE
    assert resources['any_of'][0]['_docker_login_config'][
        'password'] == config_utils.REDACTED_VALUE
    assert resources['ordered'][0]['_docker_login_config'][
        'password'] == config_utils.REDACTED_VALUE
    # The username is not a secret and identifies which login was used.
    assert resources['_docker_login_config']['username'] == 'u'
    # An entry without a docker login is left alone.
    assert resources['any_of'][1] == {'infra': 'aws'}


def test_redact_sensitive_values_absent_and_empty() -> None:
    """Redaction neither invents keys nor trips over missing ones."""
    assert config_utils.redact_sensitive_values(None) == {}
    assert config_utils.redact_sensitive_values({}) == {}


def test_redact_sensitive_values_plugin_kubeconfig() -> None:
    """A plugin's inline kubeconfig is hidden from a config dump.

    The kubeconfig embeds a bearer token or client keys for the cluster it
    points at, so whoever reads the dump holds that cluster's credentials.
    """
    kubeconfig = ('apiVersion: v1\nclusters:\n- cluster:\n'
                  '    certificate-authority-data: DATA\n  name: c\n'
                  'users:\n- name: u\n  user:\n    token: SECRET\n')
    config = {
        'plugins': {
            'some_tunnel': {
                'login_address': 'root@login:22',
                'kubeconfig': kubeconfig,
            },
            'other_plugin': {
                'setting': 'kept',
            },
        }
    }
    original = copy.deepcopy(config)

    redacted = config_utils.redact_sensitive_values(config)

    tunnel = redacted['plugins']['some_tunnel']
    assert tunnel['kubeconfig'] == config_utils.REDACTED_VALUE
    # Sibling keys of the same plugin and other plugins survive.
    assert tunnel['login_address'] == 'root@login:22'
    assert redacted['plugins']['other_plugin'] == {'setting': 'kept'}
    # The caller still needs the real kubeconfig, so the input is untouched.
    assert config == original

    # An unset secret stays unset, so a redaction marker never implies that a
    # value was configured.
    config = {'api_server': {'service_account_token': None}}
    assert config_utils.redact_sensitive_values(config) == {
        'api_server': {
            'service_account_token': None
        }
    }

    # Paths that do not exist are simply skipped.
    assert config_utils.redact_sensitive_values(
        {'kubernetes': {
            'autoscaler': 'karpenter'
        }}) == {
            'kubernetes': {
                'autoscaler': 'karpenter'
            }
        }


def test_register_sensitive_config_paths() -> None:
    """A plugin-registered path is redacted like a built-in one."""
    original = list(config_utils.SENSITIVE_CONFIG_PATHS)
    try:
        config_utils.register_sensitive_config_paths([
            ('my_plugin', 'api_key'),
            ('my_plugin', 'endpoints', '*', 'token'),
        ])
        config = {
            'my_plugin': {
                'api_key': 'plugin-secret',
                'name': 'keep-me',
                'endpoints': {
                    'east': {
                        'token': 'east-secret',
                        'url': 'https://east.example.com',
                    },
                },
            },
        }

        redacted = config_utils.redact_sensitive_values(config)

        plugin = redacted['my_plugin']
        assert plugin['api_key'] == config_utils.REDACTED_VALUE
        assert plugin['endpoints']['east'][
            'token'] == config_utils.REDACTED_VALUE
        assert plugin['name'] == 'keep-me'
        assert plugin['endpoints']['east']['url'] == 'https://east.example.com'
    finally:
        config_utils.SENSITIVE_CONFIG_PATHS[:] = original


def test_dump_redacted_yaml() -> None:
    """The log-facing serializer hides secrets and keeps the rest readable."""
    dumped = config_utils.dump_redacted_yaml({
        'api_server': {
            'endpoint': 'https://api.example.com',
            'service_account_token': 'sky_eyJhbGciOiJIUzI1NiJ9.canary.sig',
        },
    })

    assert 'canary' not in dumped
    assert 'service_account_token: <redacted>' in dumped
    assert 'endpoint: https://api.example.com' in dumped
    assert config_utils.dump_redacted_yaml(None) == '{}\n'


_TPU_NAME_FROM_POD = {
    'name': 'TPU_NAME',
    'valueFrom': {
        'fieldRef': {
            'fieldPath': 'metadata.name'
        }
    }
}
_FROM_CONFIG_MAP = {'configMapKeyRef': {'name': 'cm', 'key': 'tpu-name'}}


def _merged_env(base_item, *override_items):
    base = {'spec': {'containers': [{'name': 'c', 'env': [base_item]}]}}
    for item in override_items:
        config_utils.merge_k8s_configs(
            base, {'spec': {
                'containers': [{
                    'name': 'c',
                    'env': [item]
                }]
            }})
    return base['spec']['containers'][0]['env']


@pytest.mark.parametrize(
    'override, expected',
    [
        # A literal replaces the template's downward-API source.
        ({
            'value': 'custom'
        }, {
            'value': 'custom'
        }),
        # A different source replaces it rather than merging into one
        # valueFrom with two sources.
        ({
            'valueFrom': _FROM_CONFIG_MAP
        }, {
            'valueFrom': _FROM_CONFIG_MAP
        }),
        # An empty literal is still an override (Kubernetes accepts it).
        ({
            'value': ''
        }, {
            'value': ''
        }),
        # Naming the var without a source keeps the template's.
        ({}, {
            'valueFrom': _TPU_NAME_FROM_POD['valueFrom']
        }),
    ])
def test_merge_k8s_configs_env_override_replaces_source(override, expected):
    env = _merged_env(copy.deepcopy(_TPU_NAME_FROM_POD),
                      dict(name='TPU_NAME', **override))
    assert env == [dict(name='TPU_NAME', **expected)]


def test_merge_k8s_configs_env_value_from_replaces_literal():
    env = _merged_env({
        'name': 'X',
        'value': '1'
    }, {
        'name': 'X',
        'valueFrom': _FROM_CONFIG_MAP
    })
    assert env == [{'name': 'X', 'valueFrom': _FROM_CONFIG_MAP}]


def test_merge_k8s_configs_env_layered_overrides_last_source_wins():
    """Global pod_config then task-level override, as the layers apply."""
    env = _merged_env(copy.deepcopy(_TPU_NAME_FROM_POD), {
        'name': 'TPU_NAME',
        'valueFrom': _FROM_CONFIG_MAP
    }, {
        'name': 'TPU_NAME',
        'value': 'task'
    })
    assert env == [{'name': 'TPU_NAME', 'value': 'task'}]


def test_merge_k8s_configs_env_same_kind_value_from_still_deep_merges():
    """Adding a field to an existing source keeps the rest of it."""
    env = _merged_env(
        {
            'name': 'S',
            'valueFrom': {
                'secretKeyRef': {
                    'name': 's',
                    'key': 'k'
                }
            }
        }, {
            'name': 'S',
            'valueFrom': {
                'secretKeyRef': {
                    'optional': True
                }
            }
        })
    assert env == [{
        'name': 'S',
        'valueFrom': {
            'secretKeyRef': {
                'name': 's',
                'key': 'k',
                'optional': True
            }
        }
    }]


def test_merge_k8s_configs_env_rule_applies_to_init_containers():
    base = {
        'spec': {
            'initContainers': [{
                'name': 'init',
                'env': [copy.deepcopy(_TPU_NAME_FROM_POD)]
            }]
        }
    }
    config_utils.merge_k8s_configs(
        base, {
            'spec': {
                'initContainers': [{
                    'name': 'init',
                    'env': [{
                        'name': 'TPU_NAME',
                        'value': 'custom'
                    }]
                }]
            }
        })
    assert base['spec']['initContainers'][0]['env'] == [{
        'name': 'TPU_NAME',
        'value': 'custom'
    }]


def test_merge_k8s_configs_env_malformed_value_from_still_rejected():
    with pytest.raises(exceptions.InvalidSkyPilotConfigError):
        _merged_env(copy.deepcopy(_TPU_NAME_FROM_POD), {
            'name': 'TPU_NAME',
            'valueFrom': 'oops'
        })


def test_merge_k8s_configs_env_empty_value_from_is_a_no_op():
    env = _merged_env(copy.deepcopy(_TPU_NAME_FROM_POD), {
        'name': 'TPU_NAME',
        'valueFrom': {}
    })
    assert env == [_TPU_NAME_FROM_POD]


@pytest.mark.parametrize('base_container', [{
    'name': 'c',
    'env': []
}, {
    'name': 'c'
}],
                         ids=['base-has-env', 'base-lacks-env'])
def test_merge_k8s_configs_does_not_mutate_override_layers(base_container):
    """An item appended from one layer must not be changed by a later one."""
    first = {
        'spec': {
            'containers': [{
                'name': 'c',
                'env': [{
                    'name': 'NEW',
                    'valueFrom': _FROM_CONFIG_MAP
                }]
            }]
        }
    }
    first_before = copy.deepcopy(first)
    base = {'spec': {'containers': [copy.deepcopy(base_container)]}}
    config_utils.merge_k8s_configs(base, first)
    config_utils.merge_k8s_configs(
        base, {
            'spec': {
                'containers': [{
                    'name': 'c',
                    'env': [{
                        'name': 'NEW',
                        'value': 'x'
                    }]
                }]
            }
        })
    assert first == first_before
    assert base['spec']['containers'][0]['env'] == [{
        'name': 'NEW',
        'value': 'x'
    }]


class _NoDeepcopy:
    """Fails the test if a lookup deep-copies a subtree it does not need."""

    def __deepcopy__(self, memo):
        raise AssertionError('off-path subtree was deep-copied')


def _old_get_nested(config, keys, default_value, override_configs,
                    allowed_override_keys, disallowed_override_keys):
    """get_nested as it was: deep-copy the whole config, then merge."""
    config = copy.deepcopy(config)
    if override_configs is not None:
        config = config_utils._recursive_update(config, override_configs,
                                                allowed_override_keys,
                                                disallowed_override_keys)
    return config_utils._get_nested(config, keys, default_value, pop=False)


_KEYS = [
    'kubernetes', 'pod_config', 'custom_metadata', 'spec', 'containers', 'env',
    'labels', 'workspaces', 'w1', 'w2', 'aws', 'args', 'name', 'a', 'metadata'
]


def _random_value(rng, depth=0):
    r = rng.random()
    if depth > 3 or r < 0.3:
        return rng.choice([1, 'x', None, True])
    if r < 0.45:
        if rng.random() < 0.5:
            # Shaped like a patch-merge list (merged by 'name').
            return [{
                'name': rng.choice(['c1', 'c2']),
                'v': _random_value(rng, depth + 1)
            } for _ in range(rng.randint(0, 2))]
        return [rng.choice([1, 'y']) for _ in range(rng.randint(0, 3))]
    return {
        rng.choice(_KEYS): _random_value(rng, depth + 1)
        for _ in range(rng.randint(0, 4))
    }


def _random_k8s_config(rng):
    """Kubernetes blocks at the top and under workspaces, to reach the
    in-place list merge of merge_k8s_configs."""
    config = {}
    for path in rng.sample([('kubernetes',), ('workspaces', 'w1', 'kubernetes'),
                            ('workspaces', 'w2', 'kubernetes')],
                           rng.randint(1, 3)):
        containers = [{
            'name': rng.choice(['c1', 'c2']),
            'env': [{
                'name': rng.choice(['A', 'B']),
                'value': rng.choice(['1', '2'])
            } for _ in range(rng.randint(0, 2))],
            'args': [rng.choice(['x', 'y'])],
        } for _ in range(rng.randint(0, 2))]
        block = {
            'pod_config': {
                'metadata': {
                    'labels': {
                        rng.choice(['a', 'b']): 'v'
                    }
                },
                'spec': {
                    'containers': containers
                },
            }
        }
        if rng.random() < 0.3:
            block['custom_metadata'] = {'labels': {rng.choice(['a', 'b']): 'v'}}
        node = config
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = block
    return config


def _random_key_list(rng):
    return [
        tuple(rng.choice(_KEYS)
              for _ in range(rng.randint(1, 2)))
        for _ in range(rng.randint(1, 3))
    ]


def _random_path(rng, config):
    """A key path that exists in `config`, 0-3 levels deep."""
    keys = []
    node = config
    for _ in range(rng.randint(0, 3)):
        if not isinstance(node, dict) or not node:
            break
        keys.append(rng.choice(sorted(node)))
        node = node[keys[-1]]
    return tuple(keys)


def _mutate_everywhere(value):
    if isinstance(value, dict):
        for v in list(value.values()):
            _mutate_everywhere(v)
        value['probe'] = 1
    elif isinstance(value, list):
        for v in list(value):
            _mutate_everywhere(v)
        value.append('probe')


def _outcome(fn, default_value, *args):
    try:
        result = fn(*args)
        return ('ok', result, result is default_value)
    except Exception as e:  # pylint: disable=broad-except
        return ('error', type(e), str(e))


def test_get_nested_matches_full_deepcopy_semantics():
    """get_nested gives what the full-deepcopy version gave, on random input.

    Also checks that neither the lookup nor a mutation of its result changes
    the config. Configs here never share objects; YAML anchors are pinned
    separately.
    """
    rng = random.Random(0)
    sentinel = object()
    for _ in range(2000):
        k8s_shaped = rng.random() < 0.5
        value = _random_k8s_config(rng) if k8s_shaped else _random_value(rng)
        config = config_utils.Config(
            value if isinstance(value, dict) else {'kubernetes': value})
        snapshot = copy.deepcopy(config)
        if rng.random() < 0.5:
            keys = _random_path(rng, snapshot)
        else:
            keys = tuple(rng.choice(_KEYS) for _ in range(rng.randint(0, 3)))
        default = rng.choice([None, sentinel, {}, 'd'])
        override = None
        if rng.random() > 0.3:
            override = (_random_k8s_config(rng)
                        if k8s_shaped else _random_value(rng))
            if not isinstance(override, dict):
                override = {rng.choice(_KEYS): override}
        allowed = None if rng.random() < 0.6 else _random_key_list(rng)
        disallowed = None if rng.random() < 0.6 else _random_key_list(rng)

        expected = _outcome(_old_get_nested, default,
                            copy.deepcopy(snapshot), keys, default,
                            copy.deepcopy(override), allowed, disallowed)
        actual = _outcome(config.get_nested, default, keys, default,
                          copy.deepcopy(override), allowed, disallowed)
        assert actual == expected, (keys, snapshot, override)
        assert config == snapshot, (keys, override)
        if actual[0] == 'ok' and not actual[2]:
            _mutate_everywhere(actual[1])
            assert config == snapshot, (keys, override)


def test_get_nested_does_not_copy_off_path_subtrees():
    config = config_utils.Config({
        'kubernetes': {
            'allowed_contexts': ['a']
        },
        'workspaces': {
            'mine': {
                'kubernetes': {
                    'allowed_contexts': ['b']
                }
            },
            'other': {
                'kubernetes': _NoDeepcopy()
            },
        },
    })
    assert config.get_nested(('workspaces', 'mine'), None) == {
        'kubernetes': {
            'allowed_contexts': ['b']
        }
    }
    assert config.get_nested(
        ('kubernetes',),
        None,
        override_configs={'kubernetes': {
            'allowed_contexts': ['c']
        }}) == {
            'allowed_contexts': ['c']
        }


def _workspace_k8s_config():
    return config_utils.Config({
        'aws': {
            'labels': {
                'a': 'b'
            }
        },
        'workspaces': {
            'w': {
                'kubernetes': {
                    'pod_config': {
                        'spec': {
                            'containers': [{
                                'name': 'c',
                                'env': [{
                                    'name': 'BASE',
                                    'value': '1'
                                }]
                            }]
                        }
                    }
                }
            }
        },
    })


def test_get_nested_k8s_merge_under_workspace_keeps_config():
    config = _workspace_k8s_config()
    snapshot = copy.deepcopy(config)
    override = {
        'workspaces': {
            'w': {
                'kubernetes': {
                    'pod_config': {
                        'spec': {
                            'containers': [{
                                'name': 'c',
                                'env': [{
                                    'name': 'TASK',
                                    'value': '2'
                                }]
                            }]
                        }
                    }
                }
            }
        }
    }
    result = config.get_nested(('workspaces', 'w', 'kubernetes'), None,
                               copy.deepcopy(override))
    assert result['pod_config']['spec']['containers'] == [{
        'name': 'c',
        'env': [{
            'name': 'BASE',
            'value': '1'
        }, {
            'name': 'TASK',
            'value': '2'
        }]
    }]
    assert config == snapshot
    # A lookup elsewhere still merges the override; the merge never reaches
    # the config.
    assert config.get_nested(('aws',), None, copy.deepcopy(override)) == {
        'labels': {
            'a': 'b'
        }
    }
    assert config == snapshot


def test_get_nested_result_is_independent_of_config():
    config = config_utils.Config({
        'kubernetes': {
            'allowed_contexts': ['a'],
            'pod_config': {
                'spec': {
                    'containers': [{
                        'name': 'c',
                        'args': ['x']
                    }]
                }
            },
        }
    })
    snapshot = copy.deepcopy(config)
    result = config.get_nested(
        ('kubernetes',),
        None,
        override_configs={'kubernetes': {
            'allowed_contexts': ['b']
        }})
    result['pod_config']['spec']['containers'][0]['args'].append('y')
    result['allowed_contexts'].append('c')
    config.get_nested(('kubernetes', 'pod_config', 'spec', 'containers'),
                      None).append({'name': 'd'})
    config.get_nested(('kubernetes', 'allowed_contexts'), None).append('d')
    assert config == snapshot


def test_get_nested_rejects_disallowed_off_path_override():
    config = config_utils.Config({
        'kubernetes': {
            'pod_config': {}
        },
        'gcp': {
            'labels': {
                'a': 'b'
            }
        },
        'aws': {
            'labels': {
                'a': 'b'
            }
        },
    })
    snapshot = copy.deepcopy(config)
    with pytest.raises(ValueError):
        config.get_nested(
            ('kubernetes',),
            None,
            override_configs={
                'kubernetes': {
                    'pod_config': {
                        'x': 1
                    }
                },
                'gcp': {
                    'labels': {
                        'c': 'd'
                    }
                },
                'aws': {
                    'labels': {
                        'c': 'd'
                    }
                },
            },
            allowed_override_keys=[('kubernetes', 'pod_config'),
                                   ('gcp', 'labels')])
    # The writes merged before the rejected key never reach the config.
    assert config == snapshot


def test_get_nested_empty_keys_returns_copy():
    config = config_utils.Config({'kubernetes': {'allowed_contexts': ['a']}})
    result = config.get_nested((), None)
    assert isinstance(result, config_utils.Config)
    assert result == config
    assert result is not config
    assert result['kubernetes'] is not config['kubernetes']


def test_get_nested_returns_default_by_identity():
    config = config_utils.Config({'kubernetes': {'allowed_contexts': ['a']}})
    sentinel = object()
    assert config.get_nested(('aws', 'labels'), sentinel) is sentinel
    assert config.get_nested(
        ('aws', 'labels'),
        sentinel,
        override_configs={'kubernetes': {
            'pod_config': {}
        }}) is sentinel


def test_get_nested_override_does_not_leak_through_yaml_anchor():
    # A YAML anchor makes both 'kubernetes' blocks the same dict object. A
    # lookup that returns both blocks (their parent) still shares them.
    config = config_utils.Config(
        yaml_utils.safe_load('''
kubernetes: &k8s
  pod_config:
    metadata:
      labels:
        team: base
workspaces:
  w:
    kubernetes: *k8s
'''))
    result = config.get_nested(
        ('kubernetes',),
        None,
        override_configs={
            'workspaces': {
                'w': {
                    'kubernetes': {
                        'pod_config': {
                            'metadata': {
                                'labels': {
                                    'team': 'w'
                                }
                            }
                        }
                    }
                }
            }
        })
    assert result['pod_config']['metadata']['labels'] == {'team': 'base'}


def test_merge_k8s_configs_node_selector_terms_single_and():
    """Merging single-term nodeSelectorTerms ANDs their matchExpressions."""
    base_config = {
        'spec': {
            'affinity': {
                'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [{
                            'matchExpressions': [{
                                'key': 'nvidia.com/gpu.product',
                                'operator': 'In',
                                'values': ['H100'],
                            }]
                        }]
                    }
                }
            }
        }
    }
    override_config = {
        'spec': {
            'affinity': {
                'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {
                        'nodeSelectorTerms': [{
                            'matchExpressions': [{
                                'key': 'topology.kubernetes.io/zone',
                                'operator': 'In',
                                'values': ['us-west-2a', 'us-west-2b'],
                            }]
                        }]
                    }
                }
            }
        }
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    terms = (
        base_config['spec']['affinity']['nodeAffinity']
        ['requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms'])
    assert terms == [{
        'matchExpressions': [
            {
                'key': 'nvidia.com/gpu.product',
                'operator': 'In',
                'values': ['H100'],
            },
            {
                'key': 'topology.kubernetes.io/zone',
                'operator': 'In',
                'values': ['us-west-2a', 'us-west-2b'],
            },
        ]
    }]


def test_merge_k8s_configs_node_selector_terms_cross_product():
    """Merging multi-term nodeSelectorTerms computes the Cartesian product."""
    b1 = {'key': 'gpu', 'operator': 'In', 'values': ['H100']}
    b2 = {'key': 'gpu', 'operator': 'In', 'values': ['B200']}
    o1 = {'key': 'zone', 'operator': 'In', 'values': ['zone-a']}
    o2 = {'key': 'zone', 'operator': 'In', 'values': ['zone-b']}
    base_config = {
        'nodeSelectorTerms': [
            {
                'matchExpressions': [b1]
            },
            {
                'matchExpressions': [b2]
            },
        ]
    }
    override_config = {
        'nodeSelectorTerms': [
            {
                'matchExpressions': [o1]
            },
            {
                'matchExpressions': [o2]
            },
        ]
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    assert base_config['nodeSelectorTerms'] == [
        {
            'matchExpressions': [b1, o1]
        },
        {
            'matchExpressions': [b1, o2]
        },
        {
            'matchExpressions': [b2, o1]
        },
        {
            'matchExpressions': [b2, o2]
        },
    ]


def test_merge_k8s_configs_node_selector_terms_match_fields():
    """Merging nodeSelectorTerms combines matchExpressions and matchFields."""
    expr_a = {'key': 'gpu', 'operator': 'In', 'values': ['H100']}
    expr_b = {'key': 'pool', 'operator': 'In', 'values': ['train']}
    field_a = {'key': 'metadata.name', 'operator': 'In', 'values': ['node-1']}
    field_b = {
        'key': 'metadata.name',
        'operator': 'NotIn',
        'values': ['node-2']
    }
    base_config = {
        'nodeSelectorTerms': [{
            'matchExpressions': [expr_a],
            'matchFields': [field_a],
        }]
    }
    override_config = {
        'nodeSelectorTerms': [{
            'matchExpressions': [expr_b],
            'matchFields': [field_b],
        }]
    }

    config_utils.merge_k8s_configs(base_config, override_config)

    assert base_config['nodeSelectorTerms'] == [{
        'matchExpressions': [expr_a, expr_b],
        'matchFields': [field_a, field_b],
    }]


def test_merge_k8s_configs_node_selector_terms_empty_and_dedup():
    """Handles empty base/override lists and deduplicates identical clauses."""
    expr = {'key': 'gpu', 'operator': 'In', 'values': ['H100']}
    term = {'matchExpressions': [expr]}

    # Empty base -> takes override (deep-copied)
    base_empty = {'nodeSelectorTerms': []}
    override = {'nodeSelectorTerms': [copy.deepcopy(term)]}
    config_utils.merge_k8s_configs(base_empty, override)
    assert base_empty['nodeSelectorTerms'] == [term]
    assert base_empty['nodeSelectorTerms'][0] is not override[
        'nodeSelectorTerms'][0]

    # Empty override -> preserves base
    base_non_empty = {'nodeSelectorTerms': [copy.deepcopy(term)]}
    config_utils.merge_k8s_configs(base_non_empty, {'nodeSelectorTerms': []})
    assert base_non_empty['nodeSelectorTerms'] == [term]

    # Identical clause in base and override -> deduplicated
    base_dup = {'nodeSelectorTerms': [copy.deepcopy(term)]}
    config_utils.merge_k8s_configs(base_dup,
                                   {'nodeSelectorTerms': [copy.deepcopy(term)]})
    assert base_dup['nodeSelectorTerms'] == [term]


def test_merge_k8s_configs_node_selector_terms_invalid_term():
    """Raises InvalidSkyPilotConfigError for non-dict nodeSelectorTerms."""
    base_config = {'nodeSelectorTerms': [{'matchExpressions': []}]}
    override_config = {'nodeSelectorTerms': ['not-a-dict']}
    with pytest.raises(exceptions.InvalidSkyPilotConfigError,
                       match='nodeSelectorTerms'):
        config_utils.merge_k8s_configs(base_config, override_config)


def test_merge_k8s_configs_node_selector_terms_empty_and_null_fields():
    """Empty terms do not broaden placement; null fields do not erase base."""
    gpu = {'key': 'gpu', 'operator': 'In', 'values': ['H100']}
    zone = {'key': 'zone', 'operator': 'In', 'values': ['us-west-2a']}
    node = {'key': 'metadata.name', 'operator': 'In', 'values': ['node-1']}

    # Empty override term (FALSE in K8s) is dropped rather than widening base.
    base_cfg = {'nodeSelectorTerms': [{'matchExpressions': [gpu]}]}
    override_cfg = {'nodeSelectorTerms': [{}, {'matchExpressions': [zone]}]}
    config_utils.merge_k8s_configs(base_cfg, override_cfg)
    assert base_cfg['nodeSelectorTerms'] == [{
        'matchExpressions': [gpu, zone],
    }]

    # All-empty side stays unsatisfiable ([{}]).
    base_only_empty = {'nodeSelectorTerms': [{'matchExpressions': [gpu]}]}
    config_utils.merge_k8s_configs(base_only_empty, {'nodeSelectorTerms': [{}]})
    assert base_only_empty['nodeSelectorTerms'] == [{}]

    # matchExpressions: None alongside matchFields preserves base expressions.
    base_null = {'nodeSelectorTerms': [{'matchExpressions': [gpu]}]}
    override_null = {
        'nodeSelectorTerms': [{
            'matchExpressions': None,
            'matchFields': [node],
        }]
    }
    config_utils.merge_k8s_configs(base_null, override_null)
    assert base_null['nodeSelectorTerms'] == [{
        'matchExpressions': [gpu],
        'matchFields': [node],
    }]


def test_merge_k8s_configs_node_selector_terms_idempotent_relaunch():
    """Reapplying the same multi-term override (e.g. on relaunch) is idempotent.

    Without subsumption reduction, merging [GPU] with [zone-a, zone-b] twice
    would grow the list from 2 terms to 4 by introducing redundant
    (GPU AND zone-a AND zone-b) terms.
    """
    gpu = {'key': 'gpu', 'operator': 'In', 'values': ['H100']}
    zone_a = {'key': 'zone', 'operator': 'In', 'values': ['us-west-2a']}
    zone_b = {'key': 'zone', 'operator': 'In', 'values': ['us-west-2b']}

    base_cfg = {'nodeSelectorTerms': [{'matchExpressions': [gpu]}]}
    override_cfg = {
        'nodeSelectorTerms': [
            {
                'matchExpressions': [zone_a]
            },
            {
                'matchExpressions': [zone_b]
            },
        ]
    }

    # First merge (initial launch)
    config_utils.merge_k8s_configs(base_cfg, override_cfg)
    after_first = copy.deepcopy(base_cfg)
    assert after_first['nodeSelectorTerms'] == [
        {
            'matchExpressions': [gpu, zone_a]
        },
        {
            'matchExpressions': [gpu, zone_b]
        },
    ]

    # Second merge with same override (relaunch against already-merged config)
    config_utils.merge_k8s_configs(base_cfg, override_cfg)
    assert base_cfg == after_first

    # Self-merge of a multi-term config is also idempotent
    self_cfg = copy.deepcopy(after_first)
    config_utils.merge_k8s_configs(self_cfg, copy.deepcopy(after_first))
    assert self_cfg == after_first


@pytest.mark.parametrize(
    'key,override_value',
    [
        ('securityContext', {
            'runAsUser': 1000
        }),
        ('env', [{
            'name': 'FOO',
            'value': 'bar'
        }]),
        ('tolerations', [{
            'key': 'gpu'
        }]),
        ('imagePullSecrets', [{
            'name': 'regcred'
        }]),
        ('nodeSelectorTerms', [{
            'matchExpressions': [{
                'key': 'gpu',
                'operator': 'In',
                'values': ['H100'],
            }]
        }]),
        ('runtimeClassName', 'nvidia'),
        ('securityContext', None),
    ],
    ids=[
        'dict-over-null',
        'keyed-list-over-null',
        'appended-list-over-null',
        'atomic-list-over-null',
        'node-selector-terms-over-null',
        'scalar-over-null',
        'null-over-null',
    ],
)
def test_merge_k8s_configs_overrides_null_base(key, override_value):
    """A null base field is treated as absent and replaced by any override."""
    base_config = {key: None}
    override = {key: copy.deepcopy(override_value)}

    config_utils.merge_k8s_configs(base_config, override)

    assert base_config == {key: override_value}
    if isinstance(override_value, (dict, list)):
        assert base_config[key] is not override[key]


def test_merge_k8s_configs_three_layer_clear_then_set():
    """Clearing a field with null lets a later layer set a new value."""
    base = {
        'spec': {
            'securityContext': {
                'runAsUser': 0,
                'fsGroup': 1000,
            },
            'tolerations': [{
                'key': 'spot'
            }],
            'containers': [{
                'name': 'ray-node',
                'env': [{
                    'name': 'OLD',
                    'value': '0'
                }],
            }],
        }
    }
    clear_layer = {
        'spec': {
            'securityContext': None,
            'tolerations': None,
            'containers': [{
                'name': 'ray-node',
                'env': None,
            }],
        }
    }
    task_layer = {
        'spec': {
            'securityContext': {
                'runAsUser': 1000
            },
            'tolerations': [{
                'key': 'gpu'
            }],
            'containers': [{
                'name': 'ray-node',
                'env': [{
                    'name': 'NEW',
                    'value': '1'
                }],
            }],
        }
    }

    config_utils.merge_k8s_configs(base, clear_layer)
    config_utils.merge_k8s_configs(base, task_layer)

    assert base == task_layer


def test_recursive_update_k8s_config_null_values():
    """Null kubernetes/pod_config/custom_metadata values do not crash merge."""
    # Clearing pod_config and custom_metadata with null.
    base = config_utils.Config({
        'kubernetes': {
            'pod_config': {
                'metadata': {
                    'labels': {
                        'a': '1'
                    }
                }
            },
            'custom_metadata': {
                'labels': {
                    'b': '2'
                }
            },
        }
    })
    assert base.get_nested(
        ('kubernetes', 'pod_config'),
        default_value='missing',
        override_configs={'kubernetes': {
            'pod_config': None
        }}) is None
    assert base.get_nested(
        ('kubernetes', 'custom_metadata'),
        default_value='missing',
        override_configs={'kubernetes': {
            'custom_metadata': None
        }}) is None

    # Overriding a null pod_config / custom_metadata with a dict.
    null_pod_base = config_utils.Config(
        {'kubernetes': {
            'pod_config': None,
            'custom_metadata': None,
        }})
    pod_override = {'metadata': {'labels': {'a': '1'}}}
    assert null_pod_base.get_nested(
        ('kubernetes', 'pod_config'),
        default_value=None,
        override_configs={'kubernetes': {
            'pod_config': pod_override
        }}) == pod_override
    assert null_pod_base.get_nested(('kubernetes', 'custom_metadata'),
                                    default_value=None,
                                    override_configs={
                                        'kubernetes': {
                                            'custom_metadata': {
                                                'labels': {
                                                    'b': '2'
                                                }
                                            }
                                        }
                                    }) == {
                                        'labels': {
                                            'b': '2'
                                        }
                                    }

    # Clearing kubernetes with null and overriding a null kubernetes block.
    k8s_base = config_utils.Config({'kubernetes': {'namespace': 'prod'}})
    assert k8s_base.get_nested(('kubernetes',),
                               default_value='missing',
                               override_configs={'kubernetes': None}) is None

    null_k8s_base = config_utils.Config({'kubernetes': None})
    assert null_k8s_base.get_nested(
        ('kubernetes', 'namespace'),
        default_value=None,
        override_configs={'kubernetes': {
            'namespace': 'dev'
        }}) == 'dev'


def test_merge_k8s_configs_node_selector_terms_null_base_field():
    """A null non-list field in a base nodeSelectorTerm can be overridden."""
    gpu = {'key': 'gpu', 'operator': 'In', 'values': ['H100']}
    zone = {'key': 'zone', 'operator': 'In', 'values': ['us-west-2a']}
    base_cfg = {
        'nodeSelectorTerms': [{
            'matchExpressions': [gpu],
            'extra': None,
        }]
    }
    override_cfg = {
        'nodeSelectorTerms': [{
            'matchExpressions': [zone],
            'extra': {
                'k': 'v'
            },
        }]
    }

    config_utils.merge_k8s_configs(base_cfg, override_cfg)

    assert base_cfg['nodeSelectorTerms'] == [{
        'matchExpressions': [gpu, zone],
        'extra': {
            'k': 'v'
        },
    }]
