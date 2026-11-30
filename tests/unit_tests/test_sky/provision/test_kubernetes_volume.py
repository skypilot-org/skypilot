"""Tests for sky.provision.kubernetes.volume delete + apply behavior."""
from types import SimpleNamespace
from unittest import mock

import common_test_fixtures
import pytest

from sky import models
from sky.provision.kubernetes import config as k8s_config
from sky.provision.kubernetes import volume as volume_provision


@pytest.fixture(autouse=True)
def _reads_via_client(monkeypatch):
    # The tests fake the client through volume_provision.kubernetes.
    common_test_fixtures.route_kube_reads(monkeypatch,
                                          lambda: volume_provision.kubernetes)


def _make_pvc_config(use_existing: bool) -> models.VolumeConfig:
    return models.VolumeConfig(
        name='test-vol',
        type='k8s-pvc',
        cloud='kubernetes',
        region='my-context',
        zone=None,
        name_on_cloud='real-pvc',
        size='5',
        config={
            'namespace': 'default',
            'use_existing': use_existing,
        },
    )


def test_delete_pvc_volume_destructive_when_not_use_existing():
    config = _make_pvc_config(use_existing=False)
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'kubernetes_utils') as mock_k8s_utils:
        volume_provision._delete_pvc_volume(config)
        mock_k8s_utils.delete_k8s_resource_with_retry.assert_called_once()
        # The PVC delete lambda should have been passed in.
        _, kwargs = mock_k8s_utils.delete_k8s_resource_with_retry.call_args
        assert kwargs['resource_type'] == 'pvc'
        assert kwargs['resource_name'] == 'real-pvc'


def test_delete_pvc_volume_preserves_pvc_when_use_existing():
    config = _make_pvc_config(use_existing=True)
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'kubernetes_utils') as mock_k8s_utils:
        result = volume_provision._delete_pvc_volume(config)
        # Must NOT have attempted to delete the PVC.
        mock_k8s_utils.delete_k8s_resource_with_retry.assert_not_called()
        mock_k8s.core_api.assert_not_called()
        # Still returns the config so the caller can proceed to unregister.
        assert result is config


# ── _apply_pvc_volume: empty-default StorageClass safety net ──────────────


def _make_sc(name, annotations=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, annotations=annotations or {}))


def _apply_config(storage_class_name=None) -> models.VolumeConfig:
    """Build a minimal PVC volume config for _apply_pvc_volume tests."""
    config = {
        'namespace': 'default',
        'access_mode': 'ReadWriteOnce',
    }
    if storage_class_name is not None:
        config['storage_class_name'] = storage_class_name
    return models.VolumeConfig(
        name='test-vol',
        type='k8s-pvc',
        cloud='kubernetes',
        region='my-context',
        zone=None,
        name_on_cloud='real-pvc',
        size='5',
        config=config,
    )


def _patch_apply_dependencies(mock_k8s):
    """Common patch wiring for _apply_pvc_volume happy-path mocking."""
    # api_exception() returns an exception class; produce a stable one.
    mock_k8s.api_exception.return_value = type('FakeApiException', (Exception,),
                                               {})
    mock_k8s.API_TIMEOUT = 5
    # read_storage_class succeeds by default (no raise).
    mock_k8s.storage_api.return_value.read_storage_class.return_value = None


def test_apply_pvc_explicit_storage_class_uses_read_storage_class():
    """Explicit storage_class_name → per-name validation runs, list does not."""
    config = _apply_config(storage_class_name='premium-rwx')
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        volume_provision._apply_pvc_volume(config)
        # The pre-flight is the existing per-name check.
        mock_k8s.storage_api.return_value.read_storage_class \
            .assert_called_once()
        # The empty-default branch must not have run.
        mock_k8s.storage_api.return_value.list_storage_class \
            .assert_not_called()
        mock_create.assert_called_once()


def test_apply_pvc_omitted_storage_class_succeeds_with_default_present():
    """Omitted storage_class_name + cluster has a default → proceeds."""
    config = _apply_config(storage_class_name=None)
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        mock_k8s.storage_api.return_value.list_storage_class.return_value = (
            SimpleNamespace(items=[
                _make_sc('std', annotations={}),
                _make_sc(
                    'default-sc',
                    annotations={
                        'storageclass.kubernetes.io/is-default-class': 'true'
                    }),
            ]))
        volume_provision._apply_pvc_volume(config)
        mock_k8s.storage_api.return_value.list_storage_class \
            .assert_called_once()
        # No per-name validation when nothing was specified.
        mock_k8s.storage_api.return_value.read_storage_class \
            .assert_not_called()
        mock_create.assert_called_once()


def test_apply_pvc_omitted_storage_class_legacy_beta_annotation_recognized():
    """Legacy beta annotation `storageclass.beta.kubernetes.io/is-default-class`
    is also accepted as marking the default StorageClass."""
    config = _apply_config(storage_class_name=None)
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        legacy_annotation = ('storageclass.beta.kubernetes.io/is-default-class')
        mock_k8s.storage_api.return_value.list_storage_class.return_value = (
            SimpleNamespace(items=[
                _make_sc('legacy-default',
                         annotations={legacy_annotation: 'true'}),
            ]))
        volume_provision._apply_pvc_volume(config)
        mock_create.assert_called_once()


def test_apply_pvc_omitted_storage_class_capitalized_truthy_recognized():
    """K8s admission accepts True/TRUE/1/t/T as truthy — we must too.

    Strict equality on `'true'` would miss `'True'`-annotated defaults
    emitted by some Helm charts in the wild.
    """
    default_annotation = 'storageclass.kubernetes.io/is-default-class'
    for truthy in ('True', 'TRUE', '1', 't', 'T'):
        config = _apply_config(storage_class_name=None)
        with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
             mock.patch.object(volume_provision,
                               'create_persistent_volume_claim') as mock_create:
            _patch_apply_dependencies(mock_k8s)
            storage_api_mock = mock_k8s.storage_api.return_value
            storage_api_mock.list_storage_class.return_value = (SimpleNamespace(
                items=[
                    _make_sc(f'sc-{truthy}',
                             annotations={default_annotation: truthy}),
                ]))
            volume_provision._apply_pvc_volume(config)
            assert mock_create.call_count == 1, (
                f'expected {truthy!r} to be treated as a default annotation')


def test_apply_pvc_omitted_storage_class_no_default_raises():
    """Omitted + no default-annotated SC → KubernetesError; PVC not created."""
    config = _apply_config(storage_class_name=None)
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        mock_k8s.storage_api.return_value.list_storage_class.return_value = (
            SimpleNamespace(items=[
                _make_sc('std', annotations={}),
                # 'false' annotation must NOT be treated as default.
                _make_sc(
                    'not-default',
                    annotations={
                        'storageclass.kubernetes.io/is-default-class': 'false'
                    }),
            ]))
        with pytest.raises(k8s_config.KubernetesError) as exc:
            volume_provision._apply_pvc_volume(config)
        msg = str(exc.value)
        assert 'No storage class specified' in msg
        assert repr('my-context') in msg
        assert 'config.storage_class_name' in msg
        mock_create.assert_not_called()


def test_apply_pvc_omitted_multiple_defaults_proceeds():
    """Multiple SCs annotated default → proceeds (K8s picks one).

    We don't reject this server-side. CLI/SDK callers behave consistently
    with K8s itself (which picks one nondeterministically and binds the
    PVC); the dashboard separately warns on multi-default clusters.
    """
    config = _apply_config(storage_class_name=None)
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        mock_k8s.storage_api.return_value.list_storage_class.return_value = (
            SimpleNamespace(items=[
                _make_sc(
                    'default-a',
                    annotations={
                        'storageclass.kubernetes.io/is-default-class': 'true'
                    }),
                _make_sc(
                    'default-b',
                    annotations={
                        'storageclass.kubernetes.io/is-default-class': 'true'
                    }),
            ]))
        volume_provision._apply_pvc_volume(config)
        mock_create.assert_called_once()


def test_apply_pvc_omitted_list_storage_class_api_error_propagates():
    """Non-RBAC K8s API error during default-check → distinguishable error msg.

    Uses status=500 to exercise the non-RBAC path (RBAC 401/403 is
    handled separately by the permission-tolerance tests below).
    """
    config = _apply_config(storage_class_name=None)
    fake_api_exc = type('FakeApiException', (Exception,), {'status': 500})
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        mock_k8s.api_exception.return_value = fake_api_exc
        mock_k8s.API_TIMEOUT = 5
        mock_k8s.storage_api.return_value.list_storage_class.side_effect = (
            fake_api_exc('internal server error'))
        with pytest.raises(k8s_config.KubernetesError) as exc:
            volume_provision._apply_pvc_volume(config)
        msg = str(exc.value)
        # Must not be confused for the empty-default error.
        assert 'No storage class specified' not in msg
        assert 'Failed to list storage classes' in msg
        assert 'internal server error' in msg
        mock_create.assert_not_called()


# ── use_existing short-circuits all SC validation ────────────────────────


def test_apply_pvc_use_existing_skips_sc_validation():
    """use_existing=True bypasses both SC checks.

    The existing PVC is looked up by name/label; no provisioning happens,
    so neither the explicit-name validation nor the empty-default safety
    net is relevant. Previously this branched into the empty-default
    check and spuriously failed on clusters with no default-annotated SC.
    """
    config = _apply_config(storage_class_name=None)
    config.config['use_existing'] = True
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        volume_provision._apply_pvc_volume(config)
        # Neither SC API was called.
        mock_k8s.storage_api.return_value.list_storage_class.assert_not_called()
        mock_k8s.storage_api.return_value.read_storage_class.assert_not_called()
        mock_create.assert_called_once()


def test_apply_pvc_use_existing_with_explicit_sc_also_skips_validation():
    """use_existing=True + explicit storage_class → no validation either.

    The existing PVC already has its own SC binding; validating that the
    name still resolves on the cluster is pointless work.
    """
    config = _apply_config(storage_class_name='some-sc')
    config.config['use_existing'] = True
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        volume_provision._apply_pvc_volume(config)
        mock_k8s.storage_api.return_value.read_storage_class.assert_not_called()
        mock_k8s.storage_api.return_value.list_storage_class.assert_not_called()
        mock_create.assert_called_once()


# ── 401/403 RBAC tolerance on both SC API calls ──────────────────────────


def test_apply_pvc_explicit_sc_rbac_403_tolerated():
    """403 on read_storage_class → warning + proceed.

    Namespace-constrained users on multi-tenant clusters often lack
    cluster-scoped `get storageclasses`. Block them and we regress
    flows that previously worked (K8s admission still binds the PVC).
    """
    config = _apply_config(storage_class_name='premium-rwx')
    fake_api_exc = type('FakeApiException', (Exception,), {'status': 403})
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        mock_k8s.api_exception.return_value = fake_api_exc
        mock_k8s.API_TIMEOUT = 5
        mock_k8s.storage_api.return_value.read_storage_class.side_effect = (
            fake_api_exc('forbidden'))
        # Must not raise.
        volume_provision._apply_pvc_volume(config)
        mock_create.assert_called_once()


def test_apply_pvc_explicit_sc_rbac_401_tolerated():
    """401 (unauthorized) treated the same as 403 on read_storage_class."""
    config = _apply_config(storage_class_name='premium-rwx')
    fake_api_exc = type('FakeApiException', (Exception,), {'status': 401})
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        mock_k8s.api_exception.return_value = fake_api_exc
        mock_k8s.API_TIMEOUT = 5
        mock_k8s.storage_api.return_value.read_storage_class.side_effect = (
            fake_api_exc('unauthorized'))
        volume_provision._apply_pvc_volume(config)
        mock_create.assert_called_once()


def test_apply_pvc_explicit_sc_404_still_raises():
    """404 (SC doesn't exist) still raises — RBAC tolerance doesn't apply.

    The 401/403 tolerance must NOT swallow real validation errors. A
    404 from read_storage_class means the user specified a name that
    doesn't exist on the cluster, which is the legitimate failure mode
    the pre-existing check was designed to catch.
    """
    config = _apply_config(storage_class_name='typo-sc')
    fake_api_exc = type('FakeApiException', (Exception,), {'status': 404})
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        mock_k8s.api_exception.return_value = fake_api_exc
        mock_k8s.API_TIMEOUT = 5
        mock_k8s.storage_api.return_value.read_storage_class.side_effect = (
            fake_api_exc('not found'))
        with pytest.raises(k8s_config.KubernetesError) as exc:
            volume_provision._apply_pvc_volume(config)
        assert 'Check storage class typo-sc' in str(exc.value)
        mock_create.assert_not_called()


def test_apply_pvc_omitted_sc_list_rbac_403_tolerated():
    """403 on list_storage_class → warning + proceed.

    Namespace-constrained users may not have cluster-scoped
    `list storageclasses`. If a default actually exists, K8s admission
    will bind the PVC; if not, the user sees the same Pending behavior
    they'd have hit before this PR (no worse than master).
    """
    config = _apply_config(storage_class_name=None)
    fake_api_exc = type('FakeApiException', (Exception,), {'status': 403})
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        mock_k8s.api_exception.return_value = fake_api_exc
        mock_k8s.API_TIMEOUT = 5
        mock_k8s.storage_api.return_value.list_storage_class.side_effect = (
            fake_api_exc('forbidden'))
        volume_provision._apply_pvc_volume(config)
        mock_create.assert_called_once()


# ── storage_class_name == '': K8s "no class" / static-binding convention ─


def test_apply_pvc_empty_string_storage_class_skips_both_checks():
    """storage_class_name='' is the K8s opt-out-of-dynamic-provisioning value.

    Used to bind a PVC to a manually-created PV (static provisioning).
    We must skip both the per-name validation and the empty-default
    safety net — the user explicitly chose "no class", so neither
    check is meaningful. K8s handles the binding semantics.
    """
    config = _apply_config(storage_class_name='')
    with mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        volume_provision._apply_pvc_volume(config)
        # Neither SC API was called.
        mock_k8s.storage_api.return_value.read_storage_class.assert_not_called()
        mock_k8s.storage_api.return_value.list_storage_class.assert_not_called()
        mock_create.assert_called_once()


# ── default-context resolution: a volume with no context of its own ───────


def _patch_context_resolution(current_context, allowed_contexts):
    """Patch the two inputs the context resolution reads."""
    return (mock.patch.object(volume_provision.kubernetes_utils,
                              'get_current_kube_config_context_name',
                              return_value=current_context),
            mock.patch.object(volume_provision.clouds.Kubernetes,
                              'existing_allowed_contexts',
                              return_value=allowed_contexts))


def test_resolve_default_context_prefers_allowed_current_context():
    """The ordinary single-cluster case is unchanged: current-context wins."""
    patch_current, patch_allowed = _patch_context_resolution(
        'my-context', ['my-context', 'other-context'])
    with patch_current, patch_allowed:
        assert volume_provision._resolve_context_for_new_volume(
        ) == 'my-context'


def test_resolve_default_context_skips_disallowed_current_context():
    """current-context excluded by allowed_contexts → first allowed instead.

    Otherwise the PVC is created on a cluster that `allowed_contexts` keeps
    every pod off of, so nothing can ever mount it.
    """
    patch_current, patch_allowed = _patch_context_resolution(
        'not-allowed', ['first-allowed', 'second-allowed'])
    with patch_current, patch_allowed:
        assert volume_provision._resolve_context_for_new_volume(
        ) == 'first-allowed'


def test_resolve_default_context_refuses_when_no_context_is_allowed():
    """The kubeconfig has contexts, but the workspace allows none of them.

    Falling back to current-context would create the PVC where no pod of the
    workspace can mount it.
    """
    patch_current, patch_allowed = _patch_context_resolution('my-context', [])
    with patch_current, patch_allowed:
        with pytest.raises(ValueError, match='No Kubernetes context'):
            volume_provision._resolve_context_for_new_volume()


def test_resolve_default_context_falls_back_without_kubeconfig():
    """No kubeconfig at all → previous behavior; the K8s call reports it."""
    patch_current, patch_allowed = _patch_context_resolution(None, [])
    with patch_current, patch_allowed:
        assert volume_provision._resolve_context_for_new_volume() is None


def _region_less_config() -> models.VolumeConfig:
    return models.VolumeConfig(
        name='test-vol',
        type='k8s-pvc',
        cloud='kubernetes',
        region=None,
        zone=None,
        name_on_cloud='real-pvc',
        size='5',
        config={
            'namespace': 'default',
            'access_mode': 'ReadWriteOnce',
        },
    )


def test_get_context_namespace_creating_uses_allowed_context():
    """Creating a volume chooses a context, and records it on the config.

    Pinning `region` matters beyond this call: every later operation on the
    volume (mount, delete) reads it back instead of re-resolving.
    """
    config = _region_less_config()
    patch_current, patch_allowed = _patch_context_resolution(
        'not-allowed', ['first-allowed'])
    with patch_current, patch_allowed:
        context, namespace = volume_provision._get_context_namespace(
            config, creating=True)
    assert context == 'first-allowed'
    assert config.region == 'first-allowed'
    assert namespace == 'default'


def test_get_context_namespace_lookup_keeps_the_current_context():
    """Looking up a region-less volume must not re-decide where it lives.

    Volumes created before the region pinning above kept `region=None`, and
    `refresh_volume_config` repairs those only under in-cluster auth. Their
    PVC is on whatever the current context was when they were created, so a
    lookup that resolved through `allowed_contexts` instead would query the
    wrong cluster and report the volume deleted.
    """
    config = _region_less_config()
    patch_current, patch_allowed = _patch_context_resolution(
        'not-allowed', ['first-allowed'])
    with patch_current, patch_allowed:
        context, _ = volume_provision._get_context_namespace(config)
    assert context == 'not-allowed'
    assert config.region == 'not-allowed'


def test_apply_pvc_volume_creates_on_an_allowed_context():
    """The apply path is the one that opts into choosing a context."""
    config = _region_less_config()
    patch_current, patch_allowed = _patch_context_resolution(
        'not-allowed', ['first-allowed'])
    with patch_current, patch_allowed, \
         mock.patch.object(volume_provision, 'kubernetes') as mock_k8s, \
         mock.patch.object(volume_provision,
                           'create_persistent_volume_claim') as mock_create:
        _patch_apply_dependencies(mock_k8s)
        mock_k8s.storage_api.return_value.list_storage_class.return_value = (
            SimpleNamespace(items=[
                _make_sc(
                    'default-sc',
                    annotations={
                        'storageclass.kubernetes.io/is-default-class': 'true'
                    }),
            ]))
        volume_provision._apply_pvc_volume(config)
    assert config.region == 'first-allowed'
    mock_create.assert_called_once()


def test_get_context_namespace_keeps_explicit_region():
    """An explicit context is honored as-is: no resolution, no override."""
    config = _make_pvc_config(use_existing=False)
    with mock.patch.object(volume_provision,
                           '_resolve_context_for_new_volume') as mock_resolve:
        context, _ = volume_provision._get_context_namespace(config)
    mock_resolve.assert_not_called()
    assert context == 'my-context'
