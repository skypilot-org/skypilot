"""Tests for kubernetes.restrict_task_references."""
import copy
from unittest import mock

import jsonschema
import pytest
import yaml

from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import skypilot_config
from sky.backends import cloud_vm_ray_backend
from sky.provision.kubernetes import utils
from sky.skylet import constants
from sky.utils import schemas

_ALL = utils.TaskReferenceRestriction(secrets=(),
                                      config_maps=(),
                                      persistent_volume_claims=())
_KINDS = ('secrets', 'config_maps', 'persistent_volume_claims')
# The error that a launch fails over from.
_REFUSED = exceptions.InvalidCloudConfigs


@pytest.fixture
def server_config(tmp_path, monkeypatch):
    """Loads `config` as the server's own config."""

    def load(config):
        path = tmp_path / 'config.yaml'
        path.write_text(yaml.safe_dump(config))
        monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                           raising=False)
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', str(path))
        monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                            str(tmp_path / 'nonexistent.yaml'))
        monkeypatch.setattr(skypilot_config, '_global_config_context',
                            skypilot_config.ConfigContext())
        skypilot_config.reload_config()

    yield load
    monkeypatch.undo()
    skypilot_config.reload_config()


def _volume(**source):
    return {'spec': {'volumes': [{'name': 'v', **source}]}}


def _env(ref, container='containers'):
    return {
        'spec': {
            container: [{
                'name': 'c',
                'env': [{
                    'name': 'E',
                    'valueFrom': ref
                }]
            }]
        }
    }


def _env_from(ref):
    return {'spec': {'containers': [{'envFrom': [ref]}]}}


def _projected(source):
    return _volume(projected={'sources': [source]})


def _claim(key, **origin):
    return _volume(ephemeral={'volumeClaimTemplate': {'spec': {key: origin}}})


def _k8s(**config):
    return {'kubernetes': config}


# (kind, a pod_config that references the object `obj` of that kind)
_REFERENCES = {
    'env-secret':
        ('secrets', _env({'secretKeyRef': {
            'name': 'obj',
            'key': 'k'
        }})),
    'init-env-secret': ('secrets',
                        _env({'secretKeyRef': {
                            'name': 'obj',
                            'key': 'k'
                        }}, 'initContainers')),
    'ephemeral-env-secret': ('secrets',
                             _env({'secretKeyRef': {
                                 'name': 'obj',
                                 'key': 'k'
                             }}, 'ephemeralContainers')),
    'env-config-map': ('config_maps',
                       _env({'configMapKeyRef': {
                           'name': 'obj',
                           'key': 'k'
                       }})),
    'env-from-secret': ('secrets', _env_from({'secretRef': {
        'name': 'obj'
    }})),
    'env-from-config-map': ('config_maps',
                            _env_from({'configMapRef': {
                                'name': 'obj'
                            }})),
    'secret': ('secrets', _volume(secret={'secretName': 'obj'})),
    'config-map': ('config_maps', _volume(configMap={'name': 'obj'})),
    'pvc': ('persistent_volume_claims',
            _volume(persistentVolumeClaim={'claimName': 'obj'})),
    'projected-secret': ('secrets', _projected({'secret': {
        'name': 'obj'
    }})),
    'projected-config-map': ('config_maps',
                             _projected({'configMap': {
                                 'name': 'obj'
                             }})),
    'csi': ('secrets', _volume(csi={'nodePublishSecretRef': {
        'name': 'obj'
    }})),
    'csi-attribute': ('secrets',
                      _volume(csi={'volumeAttributes': {
                          'secretName': 'obj'
                      }})),
    'azure-file': ('secrets', _volume(azureFile={'secretName': 'obj'})),
    **{
        source: ('secrets', _volume(**{
            source: {
                'secretRef': {
                    'name': 'obj'
                }
            }
        })) for source in ('cephfs', 'cinder', 'flexVolume', 'iscsi', 'rbd', 'scaleIO', 'storageos')
    },
    'clone': ('persistent_volume_claims',
              _claim('dataSource', kind='PersistentVolumeClaim', name='obj')),
    'clone-ref': ('persistent_volume_claims',
                  _claim('dataSourceRef',
                         kind='PersistentVolumeClaim',
                         name='obj')),
}


@pytest.mark.parametrize('kind,pod_config',
                         _REFERENCES.values(),
                         ids=_REFERENCES)
def test_a_reference_is_held_to_its_own_kind(kind, pod_config):

    def violations(**names):
        return utils.task_pod_config_reference_violations(
            pod_config, utils.TaskReferenceRestriction(**names))

    assert violations(**{kind: ()})
    assert violations(**{kind: ('other',)})
    assert not violations(**{kind: ('obj',)})
    assert not violations()
    assert not violations(**{other: () for other in _KINDS if other != kind})


def _without_name(value):
    if isinstance(value, dict):
        return {k: _without_name(v) for k, v in value.items() if v != 'obj'}
    if isinstance(value, list):
        return [_without_name(v) for v in value]
    return value


@pytest.mark.parametrize('case', [
    'env-secret', 'env-from-secret', 'secret', 'config-map', 'pvc',
    'projected-secret', 'clone'
])
def test_a_reference_without_a_name_is_refused(case):
    # It would complete a reference from another layer.
    kind, pod_config = _REFERENCES[case]
    assert utils.task_pod_config_reference_violations(
        _without_name(pod_config),
        utils.TaskReferenceRestriction(**{kind: ('*',)}))


@pytest.mark.parametrize('entry,name,allowed', [
    ('train', 'train', True),
    ('train', 'train-a', False),
    ('train-*', 'train-a', True),
    ('train-*', 'train', False),
    ('train-*', 'my-train-a', False),
    ('*', 'anything', True),
])
def test_name_matching(entry, name, allowed):
    restriction = utils.TaskReferenceRestriction(secrets=(entry,))
    assert restriction.allows('secrets', name) is allowed


@pytest.mark.parametrize('pod_config', [
    _volume(emptyDir={}),
    _volume(),
    _volume(nfs={
        'server': 's',
        'path': '/'
    }),
    _volume(csi={'driver': 'd'}),
    _volume(
        ephemeral={'volumeClaimTemplate': {
            'spec': {
                'storageClassName': 's'
            }
        }}),
    _projected({'downwardAPI': {}}),
    _env({'fieldRef': {
        'fieldPath': 'metadata.name'
    }}),
    _volume(secret=None, emptyDir={}),
    _env({'secretKeyRef': None}),
    _env_from({'secretRef': None}),
    {
        'spec': {
            'imagePullSecrets': [{
                'name': 'obj'
            }]
        }
    },
    {},
    None,
])
def test_a_pod_config_without_references_passes(pod_config):
    assert not utils.task_pod_config_reference_violations(pod_config, _ALL)


@pytest.mark.parametrize('pod_config', [
    _volume(newInKubernetes={'object': 'obj'}),
    _projected({'newInKubernetes': {
        'name': 'obj'
    }}),
    _claim('dataSource', kind='VolumeSnapshot', name='obj'),
    _claim('dataSourceRef',
           kind='PersistentVolumeClaim',
           name='obj',
           namespace='other'),
    _volume(ephemeral={'volumeClaimTemplate': {
        'spec': {
            'volumeName': 'obj'
        }
    }}),
    _volume(ephemeral={
        'volumeClaimTemplate': {
            'spec': {
                'selector': {
                    'matchLabels': {
                        'a': 'b'
                    }
                }
            }
        }
    }),
    _volume(csi={'volumeAttributes': {
        'secretProviderClass': 'obj'
    }}),
    _volume(csi={
        'volumeAttributes': {
            'secretName': 'obj',
            'secretNamespace': 'other'
        }
    }),
],
                         ids=[
                             'volume', 'projected', 'snapshot',
                             'other-namespace-clone', 'volume-name', 'selector',
                             'secret-provider-class', 'secret-namespace'
                         ])
def test_a_source_that_no_name_can_allow_is_refused(pod_config):
    allow_any = utils.TaskReferenceRestriction(secrets=('*',),
                                               config_maps=('*',),
                                               persistent_volume_claims=('*',))
    assert utils.task_pod_config_reference_violations(pod_config, allow_any)
    assert not utils.task_pod_config_reference_violations(
        pod_config, utils.TaskReferenceRestriction())


@pytest.mark.parametrize('pod_config', [
    {
        'spec': 'x'
    },
    _volume(secret='x'),
    _volume(projected='x'),
    _volume(csi='x'),
    _volume(ephemeral={'volumeClaimTemplate': 'x'}),
    _env('x'),
    _env({'secretKeyRef': 'x'}),
    {
        'spec': {
            'volumes': 5,
            'containers': [{
                'env': 5,
                'envFrom': 5
            }],
            'initContainers': 5
        }
    },
    _volume(projected={'sources': 5}),
    _volume(csi={'volumeAttributes': {
        1: 'x',
        'a': 'y'
    }}),
    {
        'spec': {
            'volumes': ['x'],
            'containers': ['x', {
                'env': ['x'],
                'envFrom': ['x']
            }]
        }
    },
])
def test_a_malformed_pod_config_does_not_crash(pod_config):
    utils.task_pod_config_reference_violations(pod_config, _ALL)


class TestLaunch:
    """resolve_effective_pod_config, which every launch goes through."""

    def _resolve(self, task=None, context='ctx', cloud=None):
        return utils.resolve_effective_pod_config(
            _k8s(pod_config=task) if task else {}, cloud=cloud, context=context)

    def test_a_task_reference(self, server_config):
        task = _volume(secret={'secretName': 'train-a'})
        server_config({})
        assert self._resolve(task) == task
        server_config(_k8s(restrict_task_references={'secrets': ['train-*']}))
        assert self._resolve(task) == task
        server_config(_k8s(restrict_task_references={'secrets': ['other']}))
        with pytest.raises(_REFUSED) as e:
            self._resolve(task)
        for part in ('train-a', 'ctx', 'secrets: other',
                     'kubernetes.restrict_task_references'):
            assert part in str(e.value)

    def test_context_names_are_added_to_the_global_ones(self, server_config):
        server_config(
            _k8s(restrict_task_references={'secrets': ['global']},
                 context_configs={
                     'ctx': {
                         'restrict_task_references': {
                             'secrets': ['ctx-only']
                         }
                     }
                 }))
        self._resolve(_volume(secret={'secretName': 'global'}))
        in_context = _volume(secret={'secretName': 'ctx-only'})
        self._resolve(in_context)
        with pytest.raises(_REFUSED):
            self._resolve(in_context, context='other')

    def test_the_servers_own_references_are_allowed(self, server_config):
        own = _volume(secret={'secretName': 'admin', 'items': [{'key': 'a'}]})
        server_config(
            _k8s(pod_config=own, restrict_task_references={'secrets': []}))
        assert self._resolve() == own
        # A task must not pick another key of the admin's Secret, either.
        with pytest.raises(_REFUSED):
            self._resolve(_volume(secret={'items': [{'key': 'b'}]}))

    @pytest.mark.parametrize(
        'own,task', [
            ({
                'azureFile': {
                    'secretName': 'admin',
                    'shareName': 'a'
                }
            }, {
                'azureFile': {
                    'shareName': 'b'
                }
            }),
            ({
                'cephfs': {
                    'secretRef': {
                        'name': 'admin'
                    },
                    'path': '/a'
                }
            }, {
                'cephfs': {
                    'path': '/b'
                }
            }),
            ({
                'rbd': {
                    'secretRef': {
                        'name': 'admin'
                    },
                    'image': 'a'
                }
            }, {
                'rbd': {
                    'image': 'b'
                }
            }),
            ({
                'csi': {
                    'nodePublishSecretRef': {
                        'name': 'admin'
                    },
                    'volumeAttributes': {
                        'share': 'a'
                    }
                }
            }, {
                'csi': {
                    'volumeAttributes': {
                        'share': 'b'
                    }
                }
            }),
            ({
                'projected': {
                    'sources': [{
                        'secret': {
                            'name': 'admin',
                            'items': [{
                                'key': 'a'
                            }]
                        }
                    }]
                }
            }, {
                'projected': {
                    'sources': [{
                        'secret': {
                            'name': 'admin',
                            'items': [{
                                'key': 'b'
                            }]
                        }
                    }]
                }
            }),
        ],
        ids=['azureFile', 'cephfs', 'rbd', 'csi', 'projected'])
    def test_a_task_cannot_redirect_an_admins_volume(self, server_config, own,
                                                     task):
        server_config(
            _k8s(pod_config=_volume(**own),
                 restrict_task_references={'secrets': []}))
        with pytest.raises(_REFUSED, match='The task config'):
            self._resolve(_volume(**task))

    @pytest.mark.parametrize('own,task', [
        (_env_from({'secretRef': {
            'name': 'admin'
        }}), _env_from({'secretRef': {
            'name': 'other'
        }})),
        *[(_volume(ephemeral={'volumeClaimTemplate': {
            'spec': {
                key: old
            }
        }}), _volume(ephemeral={'volumeClaimTemplate': {
            'spec': {
                key: new
            }
        }})) for key, old, new in (('volumeName', 'a', 'b'), ('selector', {
            'matchLabels': {
                'a': 'a'
            }
        }, {
            'matchLabels': {
                'a': 'b'
            }
        }), ('dataSource', {
            'kind': 'VolumeSnapshot',
            'name': 'a'
        }, {
            'name': 'b'
        }))],
    ],
                             ids=['envFrom', 'volumeName', 'selector', 'clone'])
    def test_a_task_cannot_replace_an_admins_reference(self, server_config, own,
                                                       task):
        server_config(
            _k8s(pod_config=own,
                 restrict_task_references={kind: [] for kind in _KINDS}))
        self._resolve(own)
        with pytest.raises(_REFUSED, match='The task config'):
            self._resolve(task)

    def test_the_order_of_keys_does_not_matter(self, server_config):
        own = _volume(csi={
            'driver': 'd',
            'nodePublishSecretRef': {
                'name': 'x'
            }
        })
        reordered = _volume(csi={
            'nodePublishSecretRef': {
                'name': 'x'
            },
            'driver': 'd'
        })
        server_config(
            _k8s(pod_config=own, restrict_task_references={'secrets': []}))
        with self._with_client(reordered, own):
            self._resolve()

    def test_a_task_cannot_read_another_key_of_an_admins_env(
            self, server_config):
        own = _env({'secretKeyRef': {'name': 'admin', 'key': 'a'}})
        server_config(
            _k8s(pod_config=own, restrict_task_references={'secrets': []}))
        self._resolve({'spec': {'nodeSelector': {'a': 'b'}}})
        with pytest.raises(_REFUSED, match='The task config'):
            self._resolve(_env({'secretKeyRef': {'name': 'admin', 'key': 'b'}}))

    def test_it_fails_over_to_a_context_that_allows_it(self, server_config):
        server_config(TestSubmit._SERVER)  # pylint: disable=protected-access
        backend = cloud_vm_ray_backend
        provisioner = object.__new__(backend.RetryingVmProvisioner)
        candidates = []
        for context in ('strict', 'open'):
            candidate = mock.MagicMock(region=context,
                                       cloud=clouds.Kubernetes())
            # MagicMock rejects attributes that start with `assert`.
            setattr(candidate, 'assert_launchable', lambda c=candidate: c)
            candidates.append(candidate)
        task = mock.MagicMock(best_resources=candidates[0], volume_mounts=None)
        task.is_controller_task.return_value = False
        dag = mock.MagicMock(tasks=[task])
        tried = []

        def retry_zones(to_provision, *args, **kwargs):
            del args, kwargs
            tried.append(to_provision.region)
            self._resolve(_volume(secret={'secretName': 'x'}),
                          context=to_provision.region)
            return {'region': to_provision.region}

        def optimize(*args, **kwargs):
            del args, kwargs
            task.best_resources = candidates[1]
            return dag

        provisioner.__dict__.update(_failover_history=[],
                                    _resource_exceptions={},
                                    _dag=dag,
                                    _optimize_target=mock.MagicMock(),
                                    _requested_features=set(),
                                    _blocked_resources=set(),
                                    _is_launched_by_jobs_controller=False,
                                    log_dir='/tmp',
                                    _retry_zones=retry_zones)
        config = backend.RetryingVmProvisioner.ToProvisionConfig(
            'c',
            candidates[0],
            1,
            None,
            None,
            prev_cluster_ever_up=False,
            prev_config_hash=None)
        with mock.patch.multiple(clouds.Kubernetes,
                                 get_identity_from_context_name=mock.Mock(
                                     return_value=None),
                                 check_features_are_supported=mock.Mock()), \
                mock.patch.object(backend.optimizer.Optimizer,
                                  'optimize',
                                  side_effect=optimize), \
                mock.patch.object(backend, '_add_to_blocked_resources'):
            result = provisioner.provision_with_retries(
                task,
                config,
                dryrun=False,
                stream_logs=False,
                skip_unnecessary_provisioning=False)
        assert tried == ['strict', 'open']
        assert result['region'] == 'open'

    def test_reading_tolerations_is_not_refused(self, server_config):
        toleration = {'key': 'k', 'operator': 'Exists'}
        pod_config = _volume(secret={'secretName': 'x'})
        pod_config['spec']['tolerations'] = [toleration]
        server_config(_k8s(restrict_task_references={'secrets': []}))
        with self._with_client(pod_config, {}):
            with pytest.raises(_REFUSED):
                self._resolve()
            assert utils.get_configured_tolerations('ctx') == [toleration]

    @pytest.mark.parametrize('own', [
        _volume(secret={
            'secretName': 'admin',
            'items': [{
                'key': 'a'
            }, {
                'key': 'b'
            }]
        }),
        _volume(cephfs={
            'monitors': ['m'],
            'secretRef': {
                'name': 'admin'
            }
        }),
    ],
                             ids=['secret-items', 'cephfs-monitors'])
    def test_the_servers_config_merged_over_itself(self, server_config, own):
        # A consolidated controller sends the config it runs with, which the
        # server then merges over the same config.
        config = _k8s(pod_config=own, restrict_task_references={'secrets': []})
        server_config(config)
        with skypilot_config.override_skypilot_config(config,
                                                      None,
                                                      from_loopback=True):
            self._resolve()
            with pytest.raises(_REFUSED, match='The task config'):
                self._resolve(_volume(secret={'items': [{'key': 'c'}]}))

    def _with_client(self, pod_config, server_pod_config):
        # On the server, the effective config has the client's merged in.
        return mock.patch.multiple(
            skypilot_config,
            get_effective_region_config=mock.Mock(
                return_value=copy.deepcopy(pod_config)),
            get_server_region_config=mock.Mock(return_value=server_pod_config))

    def test_a_client_config_reference(self, server_config):
        own = _volume(secret={'secretName': 'admin', 'items': [{'key': 'a'}]})
        server_config(
            _k8s(pod_config=own, restrict_task_references={'secrets': ['ok']}))
        with self._with_client(own, own):
            self._resolve()
        with self._with_client(_volume(secret={'secretName': 'ok'}), own):
            self._resolve()
        for pod_config in (_volume(secret={'secretName': 'x'}),
                           _volume(secret={
                               'secretName': 'admin',
                               'items': [{
                                   'key': 'b'
                               }]
                           })):
            with self._with_client(pod_config, own):
                with pytest.raises(_REFUSED, match='Your SkyPilot config'):
                    self._resolve()
                with pytest.raises(_REFUSED, match='Your SkyPilot config'):
                    utils.check_request_pod_config_no_escalation('ctx')

    def test_ssh_node_pools_are_not_restricted(self, server_config):
        server_config(_k8s(restrict_task_references={'secrets': []}))
        task = _volume(secret={'secretName': 'x'})
        utils.resolve_effective_pod_config({'ssh': {
            'pod_config': task
        }},
                                           cloud=clouds.SSH(),
                                           context='ssh-pool')
        assert utils.get_task_reference_restriction('kubernetes', None).active
        assert not utils.get_task_reference_restriction('ssh', None).active


class TestSubmit:
    """Managed jobs and services are refused when they are submitted."""

    _SERVER = _k8s(context_configs={
        'strict': {
            'restrict_task_references': {
                'secrets': []
            }
        }
    })

    def _check(self,
               *alternatives,
               contexts=('strict',),
               enabled=(),
               check='_refuse_restricted_references'):
        task = mock.MagicMock()
        task.resources = [
            mock.MagicMock(cloud=cloud,
                           region=region,
                           kubernetes_identity=None,
                           cluster_config_overrides=_k8s(pod_config=_volume(
                               secret={'secretName': 'x'})))
            for cloud, region in alternatives
        ]
        with mock.patch.object(clouds.Kubernetes,
                               'existing_allowed_contexts',
                               return_value=list(contexts)), \
                mock.patch.object(global_user_state,
                                  'get_cached_enabled_clouds',
                                  return_value=list(enabled)):
            getattr(clouds.Kubernetes, check)(task)

    def test_refused_when_no_context_allows_it(self, server_config):
        server_config(self._SERVER)
        k8s = clouds.Kubernetes()
        for alternatives in ([(k8s, 'strict')], [(k8s, None)], [(k8s, None),
                                                                (k8s, 'strict')
                                                               ]):
            with pytest.raises(_REFUSED, match='strict'):
                self._check(*alternatives)

    def test_left_to_the_launch_when_it_may_land_elsewhere(self, server_config):
        server_config(self._SERVER)
        k8s = clouds.Kubernetes()
        self._check((k8s, 'open'))
        self._check((k8s, None), contexts=('strict', 'open'))
        self._check((k8s, 'strict'), (k8s, 'open'))
        self._check((k8s, 'strict'), (None, None))
        self._check((k8s, 'strict'), (clouds.AWS(), None))
        self._check((clouds.SSH(), 'ssh-pool'))

    def test_unpinned_resources_follow_the_enabled_clouds(self, server_config):
        server_config(self._SERVER)
        k8s = clouds.Kubernetes()
        with pytest.raises(_REFUSED, match='strict'):
            self._check((None, None), enabled=[k8s])
        for enabled in ([], [k8s, clouds.AWS()], [k8s, clouds.SSH()]):
            self._check((None, None), enabled=enabled)

    def test_a_named_cloud_counts_even_if_not_cached_as_enabled(
            self, server_config):
        # The optimizer probes it again.
        server_config(self._SERVER)
        k8s = clouds.Kubernetes()
        self._check((k8s, None), (clouds.AWS(), None), enabled=[k8s])

    def test_the_servers_own_references_are_allowed(self, server_config):
        server_config({
            'kubernetes': {
                'pod_config': _volume(secret={'secretName': 'x'}),
                **self._SERVER['kubernetes']
            }
        })
        self._check((clouds.Kubernetes(), 'strict'))

    def test_a_context_with_no_identity_may_refuse_it(self, server_config):
        strict = {
            'remote_identity': 'NONE',
            'restrict_task_references': {
                'secrets': []
            }
        }
        server_config(_k8s(context_configs={'strict': strict}))
        k8s = clouds.Kubernetes()
        check = 'check_task_keeps_server_identity'
        self._check((k8s, None), contexts=('strict', 'open'), check=check)
        with pytest.raises(_REFUSED, match='references objects'):
            self._check((k8s, None), check=check)

    def test_the_submit_check_calls_it(self, server_config):
        server_config(self._SERVER)
        with mock.patch.object(clouds.Kubernetes,
                               '_refuse_restricted_references',
                               side_effect=_REFUSED('x')):
            with pytest.raises(_REFUSED):
                clouds.Kubernetes.check_task_keeps_server_identity(
                    mock.MagicMock(resources=[]))


def test_a_client_cannot_set_it():
    key = 'restrict_task_references'
    assert ('kubernetes', key) in constants.SKIPPED_CLIENT_OVERRIDE_KEYS
    assert key in (
        constants.REMOTE_SKIPPED_CLIENT_OVERRIDE_KUBERNETES_CONTEXT_KEYS)
    assert not any(
        key in path for path in constants.OVERRIDEABLE_CONFIG_KEYS_IN_TASK)


@pytest.mark.parametrize('value,valid', [
    ({}, True),
    ({
        'secrets': ['a', 'a-*', '*'],
        'config_maps': [],
        'persistent_volume_claims': ['a.b']
    }, True),
    ({
        'secrets': ['*-a']
    }, False),
    ({
        'secrets': ['']
    }, False),
    ({
        'secrets': 'a'
    }, False),
    ({
        'secrets': None
    }, False),
    ({
        'secret': ['a']
    }, False),
    (True, False),
])
def test_schema(value, valid):
    check = jsonschema.Draft7Validator(schemas.get_config_schema())
    for config in (
            _k8s(restrict_task_references=value),
            _k8s(context_configs={'ctx': {
                'restrict_task_references': value
            }})):
        assert check.is_valid(config) is valid
