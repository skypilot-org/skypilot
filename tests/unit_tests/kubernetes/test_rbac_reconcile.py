"""Tests for how SkyPilot reconciles the RBAC objects it owns.

Two things are pinned here. That the overwrite of an operator's Role is
announced rather than silent, and that bootstrap tolerates the RBAC fields a
workload cluster's template deliberately omits -- the template renders the
provisioner-only roles for controller clusters only, so "may be absent" is a
state every consumer of provider_config has to handle.

The upsert is correct for picking up a new release's rules and equally undoes
a narrowing an operator applied on purpose; SkyPilot cannot tell them apart,
so it must at least say what it is doing.
"""
import contextlib
import json
import pathlib
import types
from unittest import mock

import pytest

from sky.clouds import kubernetes as kubernetes_cloud
from sky.provision import common as provision_common
from sky.provision.kubernetes import config
from sky.provision.kubernetes import instance
from sky.utils import common as common_lib
from sky.utils import common_utils


def _rule(verbs, resources=('pods',), groups=('',)):
    return mock.Mock(api_groups=list(groups),
                     resources=list(resources),
                     verbs=list(verbs))


def _upsert(existing_rules, new_rules):
    """Drive the upsert against an object that already exists.

    Asserts on the logger directly rather than via caplog: SkyPilot's
    loggers do not propagate to the root handler caplog installs.
    """
    existing = mock.Mock(rules=existing_rules)
    patch_fn = mock.Mock()
    with mock.patch.object(config, 'logger') as logger:
        config._create_or_patch_resource(
            log_prefix='_configure_autoscaler_role',
            resource_field='autoscaler_role',
            name='skypilot-service-account-role',
            create_fn=mock.Mock(),
            list_fn=lambda: mock.Mock(items=[existing]),
            patch_fn=patch_fn,
            needs_update_fn=lambda cur: cur.rules != new_rules,
            new_rules=new_rules,
        )
    return patch_fn, logger


def test_narrowed_rules_are_restored_with_a_warning():
    """An operator-narrowed Role is patched back, and says so at WARNING."""
    narrowed = [_rule(['get'])]
    template = [_rule(['get', 'list', 'delete'])]

    patch_fn, logger = _upsert(narrowed, template)

    patch_fn.assert_called_once()
    assert logger.warning.called, 'overwriting an existing role must not be silent'
    message = logger.warning.call_args[0][0]
    # Both sides of the overwrite, so the operator can see what was lost.
    assert "'get'" in message and "'delete'" in message
    # And the supported way to keep a narrowed set.
    assert 'remote_identity' in message


def test_unchanged_rules_do_not_warn():
    """The common case -- rules already match -- stays quiet and patches nothing."""
    same = [_rule(['get', 'list'])]

    patch_fn, logger = _upsert(same, same)

    patch_fn.assert_not_called()
    logger.warning.assert_not_called()


_GOLDEN_DIR = (pathlib.Path(__file__).parents[1] / 'test_sky' / 'clouds' /
               'testdata' / 'kubernetes_ray_template')


def _provider_config(case: str, extra: dict):
    """The provider block a rendered template actually produces."""
    rendered = json.loads((_GOLDEN_DIR / f'{case}.json').read_text())
    provider = dict(rendered['provider'])
    provider['namespace'] = 'default'
    provider['skypilot_system_namespace'] = 'skypilot-system'
    provider.update(extra)
    return provider


@pytest.mark.parametrize(
    'case,service_account,extra',
    [
        ('base_cpu', 'skypilot-service-account', {}),
        ('controller', 'skypilot-controller-service-account', {}),
        # Ingress port mode is the last consumer of a now-conditional field that
        # sits behind a condition of its own, so no other case reaches it.
        ('base_cpu', 'skypilot-service-account', {
            'port_mode': 'ingress'
        }),
    ])
def test_bootstrap_tolerates_omitted_rbac_fields(case, service_account, extra):
    """bootstrap_instances survives whichever RBAC fields the template omits.

    A workload cluster renders none of the provisioner-only roles, so every
    configurer reached from bootstrap must cope with the field being absent.
    The template tests cannot catch a consumer that does not -- they assert
    what is rendered, not what reads it.
    """
    cfg = provision_common.ProvisionConfig(
        provider_config=_provider_config(case, extra),
        authentication_config={},
        docker_config={},
        node_config={'spec': {
            'serviceAccountName': service_account
        }},
        count=1,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )
    with mock.patch.object(config, '_configure_services'), \
         mock.patch.object(config, '_create_or_patch_resource'), \
         mock.patch.object(config, 'remove_legacy_workload_bindings'), \
         mock.patch.object(config.kubernetes_utils, 'create_namespace'), \
         mock.patch.object(config.kubernetes_utils, 'dict_to_k8s_object'), \
         mock.patch.object(config.kubernetes_utils,
                           'get_namespace_from_config',
                           return_value='default'), \
         mock.patch.object(config.kubernetes_utils,
                           'get_context_from_config',
                           return_value=None):
        config.bootstrap_instances('kubernetes', 'test-cluster', cfg)


# --- Removal of the bindings older releases gave the workload account. ---

_NS = 'team-a'
_SA = 'skypilot-service-account'
_NEW_BINDING = (_NS, 'skypilot-service-account-workload-role-binding')
_LEGACY = {
    'namespaced': (_NS, 'skypilot-service-account-role-binding', 'Role',
                   'skypilot-service-account-role'),
    'system': ('skypilot-system',
               f'skypilot-system-service-account-role-binding-{_NS}', 'Role',
               'skypilot-system-service-account-role'),
    'cluster': (None, 'skypilot-service-account-cluster-role-binding',
                'ClusterRole', 'skypilot-service-account-cluster-role'),
    'ingress':
        ('ingress-nginx', 'skypilot-service-account-ingress-role-binding',
         'Role', 'skypilot-service-account-ingress-role'),
}


@pytest.fixture(autouse=True)
def _forget_warnings():
    config._warned_legacy_bindings.clear()  # pylint: disable=protected-access
    yield
    config._warned_legacy_bindings.clear()  # pylint: disable=protected-access


def _api_error(status):
    return config.kubernetes.api_exception()(status=status, reason=f'r{status}')


def _binding(namespace,
             name,
             role_kind,
             role_name,
             subject_ns=_NS,
             subject_name=_SA):
    return types.SimpleNamespace(
        metadata=types.SimpleNamespace(name=name,
                                       namespace=namespace,
                                       uid=f'uid-{name}',
                                       resource_version='7'),
        role_ref=types.SimpleNamespace(api_group='rbac.authorization.k8s.io',
                                       kind=role_kind,
                                       name=role_name),
        subjects=[
            types.SimpleNamespace(kind='ServiceAccount',
                                  name=subject_name,
                                  namespace=subject_ns)
        ])


def _pod(name, cluster, account, kind='pod'):
    spec = types.SimpleNamespace(service_account_name=account)
    if kind == 'deployment':
        spec = types.SimpleNamespace(template=types.SimpleNamespace(spec=spec))
    return types.SimpleNamespace(metadata=types.SimpleNamespace(
        name=name, labels={'skypilot-cluster-name': cluster}),
                                 spec=spec)


class _FakeRbacApi:
    """Every read and write API the cleanup uses, over an in-memory store."""

    def __init__(self):
        self.bindings = {}
        for key, (ns, name, kind, role) in _LEGACY.items():
            del key
            self.bindings[(ns, name)] = _binding(ns, name, kind, role)
        self.roles = {(_NS, 'skypilot-workload-role')}
        # Configurers bootstrap_instances ran, for _bootstrap_forbidden.
        self.configured = []
        self.bindings[_NEW_BINDING] = _binding(*_NEW_BINDING, 'Role',
                                               'skypilot-workload-role')
        self.pods = []
        self.deployments = []
        self.read_errors = {}
        self.delete_errors = {}
        # A username, an HTTP status, an exception, or a raw review.
        self.whoami = 'system:serviceaccount:skypilot:skypilot-api-sa'
        self.reviews = 0
        self.deleted = []
        self.list_consistency = {}
        self.pod_field_selector = None
        self.unexpected = []
        self._consistency = None

    def read_api(self, context=None, *, consistency):
        del context
        self._consistency = consistency
        return self

    def write_api(self, context=None):
        del context
        return self

    def __getattr__(self, name):
        # Anything else, e.g. deleting a Role, is a call the cleanup must
        # never make.
        if name.startswith('_'):
            raise AttributeError(name)
        return lambda *a, **k: self.unexpected.append(name)

    def _read(self, key):
        if key in self.read_errors:
            raise _api_error(self.read_errors[key])
        if key not in self.bindings:
            raise _api_error(404)
        return self.bindings[key]

    def read_namespaced_role_binding(self, name, namespace, **kwargs):
        del kwargs
        return self._read((namespace, name))

    def read_cluster_role_binding(self, name, **kwargs):
        del kwargs
        return self._read((None, name))

    def read_namespaced_role(self, name, namespace, **kwargs):
        del kwargs
        if (namespace, name) not in self.roles:
            raise _api_error(404)
        return types.SimpleNamespace(metadata=types.SimpleNamespace(name=name))

    def _delete(self, key, body):
        if key in self.delete_errors:
            raise _api_error(self.delete_errors[key])
        pre = body.preconditions
        self.deleted.append((key, pre.uid, pre.resource_version))
        self.bindings.pop(key)

    def delete_namespaced_role_binding(self, name, namespace, body, **kwargs):
        del kwargs
        self._delete((namespace, name), body)

    def delete_cluster_role_binding(self, name, body, **kwargs):
        del kwargs
        self._delete((None, name), body)

    def list_namespaced_pod(self, namespace, field_selector=None, **kwargs):
        del namespace, kwargs
        self.list_consistency['pods'] = self._consistency
        self.pod_field_selector = field_selector
        pods = self.pods
        if field_selector is not None:
            account = field_selector.split('=', 1)[1]
            pods = [p for p in pods if p.spec.service_account_name == account]
        return types.SimpleNamespace(items=pods)

    def list_namespaced_deployment(self, namespace, **kwargs):
        del namespace, kwargs
        self.list_consistency['deployments'] = self._consistency
        return types.SimpleNamespace(items=self.deployments)

    def create_self_subject_review(self, body, **kwargs):
        del body, kwargs
        self.reviews += 1
        if isinstance(self.whoami, int):
            raise _api_error(self.whoami)
        if isinstance(self.whoami, Exception):
            raise self.whoami
        if not isinstance(self.whoami, str):
            return self.whoami
        return types.SimpleNamespace(status=types.SimpleNamespace(
            user_info=types.SimpleNamespace(username=self.whoami)))


@contextlib.contextmanager
def _fake_apis(fake, authentication_api=None):
    with mock.patch.object(config.reads, 'auth_api', fake.read_api), \
         mock.patch.object(config.reads, 'core_api', fake.read_api), \
         mock.patch.object(config.reads, 'apps_api', fake.read_api), \
         mock.patch.object(config.kubernetes, 'auth_api', fake.write_api), \
         mock.patch.object(config.kubernetes, 'authentication_api',
                           authentication_api or fake.write_api), \
         mock.patch.object(config, 'logger') as logger:
        yield logger
    assert not fake.unexpected, fake.unexpected


def _cleanup(fake, authentication_api=None):
    """Runs the cleanup against the fake; returns the warnings logged."""
    with _fake_apis(fake, authentication_api) as logger:
        config.remove_legacy_workload_bindings(_NS, 'ctx')
    fake.debug = [c[0][0] for c in logger.debug.call_args_list]
    return [c[0][0] for c in logger.warning.call_args_list]


def _deleted_names(fake):
    return {key[1] for key, _, _ in fake.deleted}


def _legacy_name(which):
    return _LEGACY[which][1]


def test_standard_legacy_bindings_are_deleted_with_preconditions():
    fake = _FakeRbacApi()
    warnings = _cleanup(fake)
    assert not warnings
    # One identity check for the whole set.
    assert fake.reviews == 1
    assert _deleted_names(fake) == {_legacy_name(k) for k in _LEGACY}
    for (_, name), uid, rv in fake.deleted:
        assert (uid, rv) == (f'uid-{name}', '7')
    # The binding pods autodown through now stays.
    assert _NEW_BINDING in fake.bindings


def test_legacy_controller_check_reads_fresh():
    """A cached list could miss a just-created controller and delete its
    permissions out from under it."""
    fake = _FakeRbacApi()
    _cleanup(fake)
    assert fake.list_consistency == {
        'pods': config.reads.FRESH,
        'deployments': config.reads.FRESH,
    }
    # Lists only pods of the workload account, not every SkyPilot pod.
    assert fake.pod_field_selector == f'spec.serviceAccountName={_SA}'


@pytest.mark.parametrize('kind', ['pod', 'deployment'])
@pytest.mark.parametrize(
    'cluster',
    ['sky-jobs-controller-1a2b3c4d-1a2b', 'sky-serve-controller-1a2b3c4d-1a2b'])
def test_legacy_controller_keeps_every_binding(kind, cluster):
    fake = _FakeRbacApi()
    found = _pod('ctrl', cluster, _SA, kind)
    (fake.pods if kind == 'pod' else fake.deployments).append(found)
    warnings = _cleanup(fake)
    assert not fake.deleted
    assert len(warnings) == 1 and f'{kind}/ctrl' in warnings[0]


@pytest.mark.parametrize('leftover', ['none', 'other_namespace'])
def test_nothing_is_listed_once_no_legacy_binding_is_left(leftover):
    """Every launch runs this; once cleanup is done it must cost only the
    binding reads, and not warn about a controller it is not blocking on."""
    fake = _FakeRbacApi()
    for ns, name, _, _ in _LEGACY.values():
        if leftover == 'none' or ns == 'skypilot-system':
            del fake.bindings[(ns, name)]
        else:
            fake.bindings[(ns, name)].subjects[0].namespace = 'team-b'
    fake.pods.append(_pod('ctrl', 'sky-jobs-controller-1a2b3c4d-1a2b', _SA))
    assert not _cleanup(fake)
    assert not fake.list_consistency
    assert not fake.deleted
    assert not fake.reviews


@pytest.mark.parametrize('display', [
    'sky_jobs_controller_x',
    'Sky-Serve-Controller-x',
    'sky-jobs-controller-1a2b3c4d',
])
def test_controller_prefix_on_the_cloud_blocks_cleanup(display):
    """A look-alike from before such names were refused counts too: it only
    defers the cleanup until it is torn down."""
    on_cloud = common_utils.make_cluster_name_on_cloud(
        display, kubernetes_cloud.Kubernetes.max_cluster_name_length())
    fake = _FakeRbacApi()
    fake.pods.append(_pod('p', on_cloud, _SA))
    _cleanup(fake)
    assert not fake.deleted


@pytest.mark.parametrize(
    'prefix',
    [common_lib.JOB_CONTROLLER_PREFIX, common_lib.SKY_SERVE_CONTROLLER_PREFIX])
def test_legacy_controller_found_by_its_name_on_cloud(prefix):
    """The pod label carries name_on_cloud, not the display name; the check
    relies on Kubernetes' name limit keeping the controller prefix intact."""
    display = f'{prefix}{common_utils.get_user_hash()}'
    on_cloud = common_utils.make_cluster_name_on_cloud(
        display, kubernetes_cloud.Kubernetes.max_cluster_name_length())
    fake = _FakeRbacApi()
    fake.pods.append(_pod('ctrl', on_cloud, _SA))
    _cleanup(fake)
    assert not fake.deleted


@pytest.mark.parametrize(
    'pod',
    [
        # A workload pod runs as the workload account but needs nothing more.
        _pod('mine-head', 'mine-1a2b', _SA),
        # A current controller has its own account.
        _pod('ctrl', 'sky-jobs-controller-1a2b3c4d-1a2b',
             'skypilot-controller-service-account'),
    ])
def test_other_pods_do_not_block_cleanup(pod):
    fake = _FakeRbacApi()
    fake.pods.append(pod)
    _cleanup(fake)
    assert _deleted_names(fake) == {_legacy_name(k) for k in _LEGACY}


def test_unlistable_controllers_keep_every_binding():
    fake = _FakeRbacApi()
    fake.list_namespaced_pod = mock.Mock(side_effect=_api_error(403))
    warnings = _cleanup(fake)
    assert not fake.deleted
    assert len(warnings) == 1


@pytest.mark.parametrize('which', list(_LEGACY))
@pytest.mark.parametrize('change', ['subject', 'role_ref', 'extra_subject'])
def test_modified_binding_is_kept_with_a_warning(which, change):
    fake = _FakeRbacApi()
    ns, name = _LEGACY[which][:2]
    binding = fake.bindings[(ns, name)]
    if change == 'subject':
        binding.subjects[0].name = 'someone-else'
    elif change == 'role_ref':
        binding.role_ref.name = 'operator-role'
    else:
        binding.subjects.append(
            types.SimpleNamespace(kind='User', name='alice', namespace=None))
    warnings = _cleanup(fake)
    assert name not in _deleted_names(fake)
    assert _deleted_names(fake) == {
        _legacy_name(k) for k in _LEGACY if k != which
    }
    assert len(warnings) == 1 and name in warnings[0]
    assert 'kubectl delete' in warnings[0]


@pytest.mark.parametrize('which', ['cluster', 'ingress'])
def test_fixed_name_binding_of_another_namespace_is_left_quietly(which):
    fake = _FakeRbacApi()
    ns, name = _LEGACY[which][:2]
    fake.bindings[(ns, name)].subjects[0].namespace = 'team-b'
    warnings = _cleanup(fake)
    assert name not in _deleted_names(fake)
    assert not warnings


@pytest.mark.parametrize('which', list(_LEGACY))
def test_absent_binding_is_fine(which):
    fake = _FakeRbacApi()
    del fake.bindings[_LEGACY[which][:2]]
    assert not _cleanup(fake)


@pytest.mark.parametrize('which', list(_LEGACY))
def test_delete_404_counts_as_success(which):
    fake = _FakeRbacApi()
    fake.delete_errors[_LEGACY[which][:2]] = 404
    assert not _cleanup(fake)


@pytest.mark.parametrize('which', list(_LEGACY))
@pytest.mark.parametrize('status', [403, 409, 500])
def test_failed_delete_warns_with_the_command_and_continues(which, status):
    """Never fails the launch; 409 is a failed uid/resourceVersion
    precondition, i.e. the binding changed after it was read."""
    fake = _FakeRbacApi()
    ns, name = _LEGACY[which][:2]
    fake.delete_errors[(ns, name)] = status
    warnings = _cleanup(fake)
    assert _deleted_names(fake) == {
        _legacy_name(k) for k in _LEGACY if k != which
    }
    assert len(warnings) == 1
    kind = 'clusterrolebinding' if ns is None else 'rolebinding'
    assert f'kubectl delete {kind} {name}' in warnings[0]
    assert '--context ctx' in warnings[0]


@pytest.mark.parametrize('which', ['system', 'cluster', 'ingress'])
def test_read_403_outside_the_namespace_is_quiet(which):
    """A namespace-scoped provisioner cannot read these, so whether the
    binding exists is unknown; warning on every launch would be noise."""
    fake = _FakeRbacApi()
    fake.read_errors[_LEGACY[which][:2]] = 403
    assert not _cleanup(fake)
    assert _deleted_names(fake) == {
        _legacy_name(k) for k in _LEGACY if k != which
    }


def test_namespaced_read_403_warns():
    fake = _FakeRbacApi()
    fake.read_errors[_LEGACY['namespaced'][:2]] = 403
    warnings = _cleanup(fake)
    assert len(warnings) == 1 and 'kubectl delete rolebinding' in warnings[0]


def test_same_warning_is_debug_after_the_first_launch():
    """The condition usually persists; one WARNING per process is enough."""
    fake = _FakeRbacApi()
    fake.delete_errors[_LEGACY['cluster'][:2]] = 403
    first = _cleanup(fake)
    assert len(first) == 1
    assert not _cleanup(fake)
    assert first[0] in fake.debug


@pytest.mark.parametrize('missing', ['binding', 'role'])
def test_new_rbac_missing_keeps_the_namespaced_legacy_binding(missing):
    """A controller launch creates neither the workload binding nor its
    Role; running workload pods still autodown through the legacy one."""
    fake = _FakeRbacApi()
    if missing == 'binding':
        del fake.bindings[_NEW_BINDING]
    else:
        fake.roles.clear()
    _cleanup(fake)
    assert _deleted_names(fake) == {
        _legacy_name(k) for k in _LEGACY if k != 'namespaced'
    }


def test_provisioner_running_as_the_workload_account_keeps_every_binding():
    """A provisioner that is skypilot-service-account itself (e.g. a
    generate_kubeconfig.sh kubeconfig) gets its own access from them."""
    fake = _FakeRbacApi()
    fake.whoami = f'system:serviceaccount:{_NS}:{_SA}'
    warnings = _cleanup(fake)
    assert not fake.deleted
    assert len(warnings) == 1 and 'provisioner itself' in warnings[0]
    # Deleting them would remove the provisioner's own permissions.
    assert 'kubectl delete' not in warnings[0]


@pytest.mark.parametrize('status,expected', [
    (404, 'API unavailable'),
    (403, '403'),
])
def test_unknown_provisioner_keeps_every_binding(status, expected):
    fake = _FakeRbacApi()
    fake.whoami = status
    warnings = _cleanup(fake)
    assert not fake.deleted
    assert len(warnings) == 1 and expected in warnings[0]
    if status == 403:
        assert 'unavailable' not in warnings[0]


@pytest.mark.parametrize('review,expected', [
    (ConnectionError('connection refused'), 'connection refused'),
    (TimeoutError('read timed out'), 'read timed out'),
    (types.SimpleNamespace(status=types.SimpleNamespace(user_info=None)),
     'no user'),
    (types.SimpleNamespace(status=None), 'no user'),
])
def test_identity_check_failure_keeps_every_binding_and_never_raises(
        review, expected):
    fake = _FakeRbacApi()
    fake.whoami = review
    warnings = _cleanup(fake)
    assert not fake.deleted
    assert len(warnings) == 1 and expected in warnings[0]
    assert 'kubectl delete clusterrolebinding' in warnings[0]
    assert 'kubectl delete rolebinding' in warnings[0]


def test_client_without_self_subject_review_keeps_every_binding():
    """kubernetes clients before 28.1 lack the API; dependencies allow 20+."""
    fake = _FakeRbacApi()
    warnings = _cleanup(fake, authentication_api=lambda context=None: object())
    assert not fake.deleted
    assert len(warnings) == 1 and 'API unavailable' in warnings[0]


def _bootstrap_order(service_account, extra=None, cluster_name='c'):
    """bootstrap_instances with the configurers recorded, in call order."""
    provider = {'namespace': _NS, 'context': 'ctx'}
    provider.update(extra or {})
    cfg = provision_common.ProvisionConfig(
        provider_config=provider,
        authentication_config={},
        docker_config={},
        node_config={'spec': {
            'serviceAccountName': service_account
        }},
        count=1,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )
    calls = []
    record = lambda name: (lambda *a, **k: calls.append(
        (name, k.get('resource_field'))))
    names = ('_configure_services', '_configure_autoscaler_service_account',
             '_configure_autoscaler_role', '_configure_autoscaler_role_binding',
             '_configure_autoscaler_cluster_role',
             '_configure_autoscaler_cluster_role_binding',
             '_configure_skypilot_system_namespace', '_configure_fuse_mounting',
             'remove_legacy_workload_bindings')
    patches = [mock.patch.object(config, n, record(n)) for n in names]
    for p in patches:
        p.start()
    try:
        config.bootstrap_instances('kubernetes', cluster_name, cfg)
    finally:
        for p in patches:
            p.stop()
    return calls


@pytest.mark.parametrize(
    'service_account',
    ['skypilot-service-account', 'skypilot-controller-service-account'])
def test_cleanup_runs_after_the_new_binding_on_both_launches(service_account):
    calls = _bootstrap_order(service_account)
    binding = calls.index(
        ('_configure_autoscaler_role_binding', 'autoscaler_role_binding'))
    cleanup = calls.index(('remove_legacy_workload_bindings', None))
    assert binding < cleanup


@pytest.mark.parametrize('service_account',
                         [_SA, 'skypilot-controller-'
                          'service-account'])
def test_cleanup_runs_after_every_configurer(service_account):
    """A relaunch restoring a pre-split provider block re-creates legacy
    bindings in any of the configurers, so the cleanup must come last."""
    calls = [
        n
        for n, _ in _bootstrap_order(service_account, {'port_mode': 'ingress'})
    ]
    cleanup = calls.index('remove_legacy_workload_bindings')
    configurers = [
        i for i, n in enumerate(calls)
        if n.startswith('_configure_') and n != '_configure_fuse_mounting'
    ]
    assert configurers and max(configurers) < cleanup


def test_relaunch_with_an_old_provider_leaves_no_legacy_binding():
    """Every configurer re-creates all four legacy bindings, as an old
    provider block restored on relaunch would; none may survive."""
    fake = _FakeRbacApi()

    def recreate(*args, **kwargs):
        del args, kwargs
        for ns, name, kind, role in _LEGACY.values():
            fake.bindings[(ns, name)] = _binding(ns, name, kind, role)

    cfg = provision_common.ProvisionConfig(
        provider_config={
            'namespace': _NS,
            'context': 'ctx',
            'port_mode': 'ingress'
        },
        authentication_config={},
        docker_config={},
        node_config={'spec': {
            'serviceAccountName': _SA
        }},
        count=1,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )
    names = ('_configure_services', '_configure_autoscaler_service_account',
             '_configure_autoscaler_role', '_configure_autoscaler_role_binding',
             '_configure_autoscaler_cluster_role',
             '_configure_autoscaler_cluster_role_binding',
             '_configure_skypilot_system_namespace')
    with contextlib.ExitStack() as stack:
        for n in names:
            stack.enter_context(mock.patch.object(config, n, recreate))
        stack.enter_context(_fake_apis(fake))
        config.bootstrap_instances('kubernetes', 'c', cfg)
    assert not set(fake.bindings) & {(v[0], v[1]) for v in _LEGACY.values()}


def test_controller_on_its_own_account_runs_the_cleanup():
    calls = _bootstrap_order('skypilot-controller-service-account',
                             cluster_name='sky-jobs-controller-1a2b3c4d-1a2b')
    assert ('remove_legacy_workload_bindings', None) in calls


def test_controller_relaunched_as_the_workload_account_keeps_the_bindings():
    """Its restored node_config still names the workload account, and it gets
    its permissions from the legacy bindings."""
    calls = _bootstrap_order(_SA,
                             cluster_name='sky-jobs-controller-1a2b3c4d-1a2b')
    assert ('remove_legacy_workload_bindings', None) not in calls


@pytest.mark.parametrize('service_account,extra', [
    ('skypilot-service-account', {
        'remote_identity_none': True
    }),
    ('my-own-sa', {}),
])
def test_none_and_custom_accounts_touch_no_binding(service_account, extra):
    calls = {name for name, _ in _bootstrap_order(service_account, extra)}
    assert 'remove_legacy_workload_bindings' not in calls
    assert '_configure_autoscaler_role_binding' not in calls
    assert '_configure_autoscaler_cluster_role_binding' not in calls


# --- A provisioner that cannot create the workload Role. ---


def _bootstrap_forbidden(fake,
                         fail_at='autoscaler_role',
                         status=403,
                         account=_SA,
                         role='skypilot-workload-role',
                         cluster_name='c'):
    """bootstrap_instances with one workload RBAC configurer failing."""
    cfg = provision_common.ProvisionConfig(
        provider_config={
            'namespace': _NS,
            'context': 'ctx',
            'autoscaler_role': {
                'metadata': {
                    'name': role
                }
            },
            'fuse_device_required': True,
        },
        authentication_config={},
        docker_config={},
        node_config={'spec': {
            'serviceAccountName': account
        }},
        count=1,
        tags={},
        resume_stopped_nodes=False,
        ports_to_open_on_launch=None,
    )

    def configure(name):

        def fn(*args, resource_field=None, **kwargs):
            del args, kwargs
            if resource_field == fail_at:
                raise _api_error(status)
            fake.configured.append(name)

        return fn

    names = ('_configure_services', '_configure_autoscaler_service_account',
             '_configure_autoscaler_role', '_configure_autoscaler_role_binding',
             '_configure_autoscaler_cluster_role',
             '_configure_autoscaler_cluster_role_binding',
             '_configure_skypilot_system_namespace', '_configure_fuse_mounting')
    with contextlib.ExitStack() as stack:
        for n in names:
            stack.enter_context(mock.patch.object(config, n, configure(n)))
        logger = stack.enter_context(_fake_apis(fake))
        config.bootstrap_instances('kubernetes', cluster_name, cfg)
    return [c[0][0] for c in logger.warning.call_args_list]


@pytest.mark.parametrize('fail_at',
                         ['autoscaler_role', 'autoscaler_role_binding'])
# The new binding may exist while its Role does not.
@pytest.mark.parametrize('new_binding', [True, False])
def test_forbidden_workload_role_falls_back_and_removes_nothing(
        fail_at, new_binding):
    """The legacy bindings are then all the pods have."""
    fake = _FakeRbacApi()
    if not new_binding:
        del fake.bindings[_NEW_BINDING]
    warnings = _bootstrap_forbidden(fake, fail_at)
    assert len(warnings) == 1
    assert 'skypilot-workload-role ' in warnings[0]
    assert 'skypilot-service-account-workload-role-binding' in warnings[0]
    assert f'namespace {_NS}' in warnings[0]
    assert not fake.deleted
    # The rest of bootstrap still runs.
    assert {
        '_configure_autoscaler_cluster_role_binding',
        '_configure_skypilot_system_namespace', '_configure_fuse_mounting'
    } <= set(fake.configured)


@pytest.mark.parametrize('change', ['subject', 'subject_namespace', 'role_ref'])
def test_forbidden_workload_role_with_a_changed_legacy_binding_raises(change):
    """Only SkyPilot's own binding for this namespace's account is trusted
    to give pods what autodown needs."""
    fake = _FakeRbacApi()
    binding = fake.bindings[_LEGACY['namespaced'][:2]]
    if change == 'subject':
        binding.subjects[0].name = 'someone-else'
    elif change == 'subject_namespace':
        binding.subjects[0].namespace = 'team-b'
    else:
        binding.role_ref.name = 'operator-role'
    with pytest.raises(config.kubernetes.api_exception()) as e:
        _bootstrap_forbidden(fake)
    assert e.value.status == 403
    assert not fake.deleted


@pytest.mark.parametrize('legacy', ['absent', 'unreadable'])
def test_forbidden_workload_role_without_the_legacy_binding_raises(legacy):
    fake = _FakeRbacApi()
    del fake.bindings[_NEW_BINDING]
    if legacy == 'absent':
        del fake.bindings[_LEGACY['namespaced'][:2]]
    else:
        fake.read_errors[_LEGACY['namespaced'][:2]] = 403
    with pytest.raises(config.kubernetes.api_exception()) as e:
        _bootstrap_forbidden(fake)
    assert e.value.status == 403
    assert not fake.deleted


def test_forbidden_controller_role_raises():
    fake = _FakeRbacApi()
    with pytest.raises(config.kubernetes.api_exception()) as e:
        _bootstrap_forbidden(fake,
                             account='skypilot-controller-service-account',
                             role='skypilot-service-account-role')
    assert e.value.status == 403


@pytest.mark.parametrize('status', [401, 404, 500])
def test_other_workload_role_errors_raise(status):
    fake = _FakeRbacApi()
    with pytest.raises(config.kubernetes.api_exception()) as e:
        _bootstrap_forbidden(fake, status=status)
    assert e.value.status == status


# --- The workload Role covers every call autodown makes. ---

_API_GROUPS = {
    'core_api': '',
    'apps_api': 'apps',
    'batch_api': 'batch',
    'auth_api': 'rbac.authorization.k8s.io',
    'networking_api': 'networking.k8s.io',
    'storage_api': 'storage.k8s.io',
    'node_api': 'node.k8s.io',
    # Custom objects carry their group in the call.
    'custom_objects_api': None,
    'custom_resources_api': None,
}
_VERBS = (('delete_collection', 'deletecollection'), ('list', 'list'),
          ('read', 'get'), ('create', 'create'), ('patch', 'patch'),
          ('replace', 'update'), ('delete', 'delete'))
# Only HA clusters take this branch, and only controllers are HA; they run as
# the controller account, whose Role is unchanged.
_HA_CONTROLLER_ONLY = {('apps', 'deployments', 'delete'),
                       ('', 'persistentvolumeclaims', 'delete')}


class _RecordingApi:
    """Any kubernetes client API: records (group, resource, verb) per call."""

    def __init__(self, group, state):
        self._group = group
        self._state = state

    def __getattr__(self, method):
        if method.startswith('_'):
            raise AttributeError(method)

        def call(*args, **kwargs):
            del kwargs
            verb, rest = next((v, method[len(p) + 1:])
                              for p, v in _VERBS
                              if method.startswith(p + '_'))
            if rest.startswith('namespaced_'):
                rest = rest[len('namespaced_'):]
            if rest == 'custom_object':
                group, resource = args[0], args[3]
            else:
                group, resource = self._group, rest.replace('_', '') + 's'
            self._state.calls.add((group, resource, verb))
            return self._state.respond(group, resource, verb)

        return call


class _AutodownCluster:
    """What autodown sees from inside a workload head pod."""

    def __init__(self, workers=0, dra=False, ha=False):
        self.calls = set()
        self.ha = ha
        labels = lambda kind: {'ray-node-type': kind, 'ray-cluster-name': 'c'}
        claims = [types.SimpleNamespace(name='gpu')] if dra else None
        self.pods = [
            types.SimpleNamespace(
                metadata=types.SimpleNamespace(name=name,
                                               labels=labels(kind),
                                               deletion_timestamp=None),
                spec=types.SimpleNamespace(resource_claims=claims))
            for name, kind in [('c-head', 'head')] +
            [(f'c-worker{i}', 'worker') for i in range(1, workers + 1)]
        ]

    def respond(self, group, resource, verb):
        if (resource, verb) == ('pods', 'list'):
            return types.SimpleNamespace(items=self.pods)
        if (group, resource, verb) == ('apps', 'deployments', 'list'):
            return types.SimpleNamespace(items=[object()] if self.ha else [])
        if (resource, verb) == ('pods', 'get'):
            # The graceful DRA delete polls until the pod is gone.
            raise _api_error(404)
        return None

    def patches(self):
        out = []
        for name, group in _API_GROUPS.items():
            api = _RecordingApi(group, self)
            out.append(
                mock.patch.object(config.kubernetes,
                                  name,
                                  lambda context=None, _api=api: _api))
            if hasattr(config.reads, name):
                out.append(
                    mock.patch.object(
                        config.reads,
                        name,
                        lambda context=None, *, consistency, _api=api: _api))
        return out


def _workload_role():
    rendered = json.loads((_GOLDEN_DIR / 'base_cpu.json').read_text())
    return {(group, resource, verb)
            for rule in rendered['provider']['autoscaler_role']['rules']
            for group in rule['apiGroups'] for resource in rule['resources']
            for verb in rule['verbs']}


@pytest.mark.parametrize('case', [
    dict(worker_only=False),
    dict(worker_only=True, workers=2),
    dict(worker_only=False, workers=2, dra=True),
    dict(worker_only=True, workers=2, kai=True),
    dict(worker_only=False, workers=2, kai=True),
    dict(worker_only=False, ha=True),
])
def test_workload_role_covers_autodown(case):
    """Runs the real teardown and autodown breadcrumb a head pod runs.

    Asserts every (group, resource, verb) they call is granted by the workload
    Role, so a call added to the teardown path fails here rather than leaving
    GPU pods behind when autodown is denied. The teardown paths of v0.12.0 and
    v0.14.0 were checked against the same Role, so pods launched by those
    releases still autodown once their binding is narrowed. Workload pods run
    with restartPolicy Never, so no container restart re-runs an older
    release's in-pod ConfigMap write; HA pods are controllers.
    """
    cluster = _AutodownCluster(workers=case.get('workers', 0),
                               dra=case.get('dra', False),
                               ha=case.get('ha', False))
    provider = {'namespace': _NS, 'context': 'ctx'}
    if case.get('kai'):
        provider['kai_queue'] = 'team-a-queue'
    patches = cluster.patches()
    for p in patches:
        p.start()
    try:
        instance.emit_autostop_event_best_effort(provider, 'c')
        instance.terminate_instances('c',
                                     provider,
                                     worker_only=case['worker_only'])
    finally:
        for p in patches:
            p.stop()

    allowed = _workload_role()
    if case.get('ha'):
        allowed |= _HA_CONTROLLER_ONLY
    assert cluster.calls <= allowed, cluster.calls - allowed
    # The recorder saw the calls at all.
    assert {('', 'pods', 'list'),
            ('apps', 'deployments', 'list')} <= cluster.calls
    if case.get('kai') and case['worker_only']:
        assert ('scheduling.run.ai', 'podgroups', 'patch') in cluster.calls
    if not case.get('ha'):
        assert ('', 'events', 'create') in cluster.calls
