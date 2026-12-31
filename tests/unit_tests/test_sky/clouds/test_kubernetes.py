"""Tests for Kubernetes cloud implementation."""

import copy
import os
import unittest
from unittest import mock
from unittest.mock import patch

from kubernetes import client as k8s_client
import pytest

from sky import exceptions as sky_exceptions
from sky.adaptors import kubernetes as kubernetes_adaptor
from sky.clouds import kubernetes
from sky.clouds import ssh
from sky.clouds.utils import gcp_utils
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.utils import resources_utils

pytestmark = pytest.mark.usefixtures('kube_reads_via_client')


class TestKubernetesExistingAllowedContexts(unittest.TestCase):
    """Test cases for Kubernetes.existing_allowed_contexts method."""

    def setUp(self):
        """Set up test fixtures."""
        # Clear any cached results
        kubernetes.Kubernetes._log_skipped_contexts_once.cache_clear()

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    def test_no_contexts_available(self, mock_get_nested,
                                   mock_get_workspace_cloud,
                                   mock_get_all_contexts):
        """Test when no Kubernetes contexts are available."""
        mock_get_all_contexts.return_value = []

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, [])
        mock_get_all_contexts.assert_called_once()

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    def test_workspace_allowed_contexts_takes_precedence(
            self, mock_get_nested, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Test that workspace allowed_contexts takes precedence over global."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']
        mock_get_workspace_cloud.return_value.get.return_value = [
            'ctx1', 'ctx2'
        ]
        mock_get_nested.return_value = ['ctx3']  # This should be ignored

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['ctx1', 'ctx2'])
        mock_get_workspace_cloud.assert_called_once_with('kubernetes')
        # get_nested should not be called when workspace config exists
        mock_get_nested.assert_not_called()

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_global_allowed_contexts_when_no_workspace_config(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Test using global allowed_contexts when workspace config is None."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = ['ctx2', 'ctx3']

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['ctx2', 'ctx3'])
        mock_get_cloud_config_value.assert_called_once_with(
            cloud='kubernetes',
            keys=('allowed_contexts',),
            region=None,
            default_value=None)

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_global_allowed_all_contexts_in_config_when_no_workspace_config(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Test using global allowed_contexts=all in config when workspace config is None."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']
        mock_get_workspace_cloud.return_value.get.return_value = None

        # get_effective_region_config is called for 'allowed_contexts';
        # 'all_includes_in_cluster' is read via
        # get_effective_workspace_region_config and patched separately.
        def _get_eff(*args, **kwargs):
            keys = kwargs.get('keys') or (args[1] if len(args) > 1 else None)
            if keys == ('allowed_contexts',):
                return 'all'
            return kwargs.get('default_value')

        mock_get_cloud_config_value.side_effect = _get_eff

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(set(result), {'ctx1', 'ctx2', 'ctx3'})
        mock_get_cloud_config_value.assert_any_call(cloud='kubernetes',
                                                    keys=('allowed_contexts',),
                                                    region=None,
                                                    default_value=None)

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_allowed_all_contexts_keep_kubeconfig_order(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """allowed_contexts=all lists each context once, in kubeconfig order."""
        names = ['zeta', 'alpha', 'mike', 'bravo', 'yankee', 'charlie', 'xray']
        # The in-cluster name is appended and can repeat a kubeconfig name.
        mock_get_all_contexts.return_value = names + ['mike']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = 'all'

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, names)

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_env_ignored_when_global_allowed_contexts_is_set(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Env var should NOT override when global allowed_contexts is set (even empty)."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']
        mock_get_workspace_cloud.return_value.get.return_value = None
        # Global config present but empty list means no contexts allowed; env should be ignored.
        mock_get_cloud_config_value.return_value = []

        with patch.dict(os.environ,
                        {'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS': 'true'},
                        clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        # Since global allowed_contexts is explicitly set (empty), env is ignored -> no contexts.
        self.assertEqual(result, [])
        mock_get_cloud_config_value.assert_called_once_with(
            cloud='kubernetes',
            keys=('allowed_contexts',),
            region=None,
            default_value=None)

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_env_does_not_override_global_when_present(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Env var should NOT override global allowed_contexts when present."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = ['ctx1']

        with patch.dict(os.environ,
                        {'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS': 'true'},
                        clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        # Global allowed_contexts is set; env should be ignored -> only ctx1 allowed.
        self.assertEqual(result, ['ctx1'])
        mock_get_cloud_config_value.assert_called_once_with(
            cloud='kubernetes',
            keys=('allowed_contexts',),
            region=None,
            default_value=None)

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_env_does_not_override_workspace_when_present(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Env var should NOT override workspace/global allowed_contexts when present."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']
        # Workspace config present
        mock_get_workspace_cloud.return_value.get.return_value = ['ctx1']
        # Global config also present but should be ignored due to env override
        mock_get_cloud_config_value.return_value = ['ctx1', 'ctx2']

        with patch.dict(os.environ,
                        {'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS': 'true'},
                        clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()
        # Workspace allowed_contexts takes precedence; env ignored -> only ctx1 allowed.
        self.assertEqual(result, ['ctx1'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    def test_excludes_ssh_contexts(self, mock_get_nested,
                                   mock_get_workspace_cloud,
                                   mock_get_all_contexts):
        """Test that contexts starting with 'ssh-' are excluded."""
        mock_get_all_contexts.return_value = [
            'ctx1', 'ssh-cluster1', 'ctx2', 'ssh-cluster2'
        ]
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_nested.return_value = None

        # Mock current context to be ctx1
        with patch(
                'sky.provision.kubernetes.utils.'
                'get_current_kube_config_context_name',
                return_value='ctx1'):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['ctx1'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    @patch('sky.provision.kubernetes.utils.'
           'get_current_kube_config_context_name')
    @patch('sky.provision.kubernetes.utils.is_incluster_config_available')
    @patch('sky.adaptors.kubernetes.in_cluster_context_name')
    def test_fallback_to_current_context(self, mock_in_cluster_name,
                                         mock_is_incluster_available,
                                         mock_get_current_context,
                                         mock_get_nested,
                                         mock_get_workspace_cloud,
                                         mock_get_all_contexts):
        """Test fallback to current context when no allowed_contexts set."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_nested.return_value = None
        mock_get_current_context.return_value = 'ctx1'
        mock_is_incluster_available.return_value = False

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['ctx1'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    @patch('sky.provision.kubernetes.utils.'
           'get_current_kube_config_context_name')
    @patch('sky.provision.kubernetes.utils.is_incluster_config_available')
    @patch('sky.adaptors.kubernetes.in_cluster_context_name')
    def test_fallback_to_incluster_when_no_current_context(
            self, mock_in_cluster_name, mock_is_incluster_available,
            mock_get_current_context, mock_get_nested, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Test fallback to in-cluster context when no current context."""
        # Include the in-cluster context in all_contexts
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2', 'in-cluster']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_nested.return_value = None
        mock_get_current_context.return_value = None
        mock_is_incluster_available.return_value = True
        mock_in_cluster_name.return_value = 'in-cluster'

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['in-cluster'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_filters_existing_contexts_only(self, mock_get_cloud_config_value,
                                            mock_get_workspace_cloud,
                                            mock_get_all_contexts):
        """Test that only existing contexts are returned."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = [
            'ctx1', 'ctx2', 'nonexistent-ctx'
        ]

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['ctx1', 'ctx2'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_skips_ssh_contexts_in_allowed_list(self,
                                                mock_get_cloud_config_value,
                                                mock_get_workspace_cloud,
                                                mock_get_all_contexts):
        """Test that SSH contexts in allowed list are skipped."""
        mock_get_all_contexts.return_value = ['ctx1', 'ctx2']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = [
            'ctx1', 'ssh-cluster', 'ctx2'
        ]

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['ctx1', 'ctx2'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_logs_skipped_contexts_when_not_silent(self,
                                                   mock_get_cloud_config_value,
                                                   mock_get_workspace_cloud,
                                                   mock_get_all_contexts):
        """Test that skipped contexts are logged when not silent."""
        mock_get_all_contexts.return_value = ['ctx1']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = ['ctx1', 'nonexistent-ctx']

        with patch.object(kubernetes.Kubernetes,
                          '_log_skipped_contexts_once') as mock_log:
            result = kubernetes.Kubernetes.existing_allowed_contexts(
                silent=False)

            self.assertEqual(result, ['ctx1'])
            mock_log.assert_called_once_with(('nonexistent-ctx',))

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_does_not_log_skipped_contexts_when_silent(
            self, mock_get_cloud_config_value, mock_get_workspace_cloud,
            mock_get_all_contexts):
        """Test that skipped contexts are not logged when silent=True."""
        mock_get_all_contexts.return_value = ['ctx1']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_cloud_config_value.return_value = ['ctx1', 'nonexistent-ctx']

        with patch.object(kubernetes.Kubernetes,
                          '_log_skipped_contexts_once') as mock_log:
            result = kubernetes.Kubernetes.existing_allowed_contexts(
                silent=True)

            self.assertEqual(result, ['ctx1'])
            mock_log.assert_not_called()

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.is_incluster_config_available')
    def test_empty_result_when_no_contexts_found(
            self, mock_is_incluster_available, mock_get_current_context,
            mock_get_nested, mock_get_workspace_cloud, mock_get_all_contexts):
        """Test empty result when no valid contexts are found."""
        mock_get_all_contexts.return_value = ['ctx1']
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_get_nested.return_value = None
        mock_get_current_context.return_value = None
        mock_is_incluster_available.return_value = False

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, [])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_complex_scenario_with_mixed_contexts(self,
                                                  mock_get_cloud_config_value,
                                                  mock_get_workspace_cloud,
                                                  mock_get_all_contexts):
        """Test complex scenario with various context types."""
        # Available contexts include regular, SSH, and others
        mock_get_all_contexts.return_value = [
            'prod-cluster', 'ssh-dev-cluster', 'staging-cluster',
            'ssh-test-cluster', 'local-cluster'
        ]
        mock_get_workspace_cloud.return_value.get.return_value = None
        # Allowed contexts include existing, non-existing, and SSH contexts
        mock_get_cloud_config_value.return_value = [
            'prod-cluster', 'nonexistent-cluster', 'ssh-dev-cluster',
            'staging-cluster', 'ssh-nonexistent'
        ]

        with patch.object(kubernetes.Kubernetes,
                          '_log_skipped_contexts_once') as mock_log:
            result = kubernetes.Kubernetes.existing_allowed_contexts()

            # Should only return non-SSH existing contexts
            self.assertEqual(sorted(result),
                             ['prod-cluster', 'staging-cluster'])
            # Should log the nonexistent context (SSH contexts are skipped)
            mock_log.assert_called_once_with(('nonexistent-cluster',))


class TestKubernetesValidateRegionZoneListsAllowed(unittest.TestCase):
    """A bad context name must not reveal contexts outside allowed_contexts."""

    def setUp(self):
        kubernetes.Kubernetes._log_skipped_contexts_once.cache_clear()
        patches = [
            patch('sky.provision.kubernetes.utils.get_all_kube_context_names',
                  return_value=['ctx-a', 'ctx-b']),
            patch('sky.skypilot_config.get_workspace_cloud',
                  return_value={'allowed_contexts': ['ctx-a']}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_unknown_context_lists_only_allowed(self):
        with self.assertRaises(ValueError) as ctx:
            kubernetes.Kubernetes().validate_region_zone('typo-ctx', None)
        msg = str(ctx.exception)
        self.assertIn('ctx-a', msg)
        self.assertNotIn('ctx-b', msg)

    def test_existing_context_outside_allowed_still_validates(self):
        # Existing clusters on a context later removed from allowed_contexts
        # must still load, so existence is checked against the kubeconfig.
        self.assertEqual(
            kubernetes.Kubernetes().validate_region_zone('ctx-b', None),
            ('ctx-b', None))


class TestKubernetesAllIncludesInCluster(unittest.TestCase):
    """Tests for the SKYPILOT_ALL_KUBERNETES_CONTEXTS_INCLUDES_IN_CLUSTER
    env var that excludes the in-cluster context from the `'all'` expansion.
    """

    ENV_VAR = 'SKYPILOT_ALL_KUBERNETES_CONTEXTS_INCLUDES_IN_CLUSTER'

    def setUp(self):
        kubernetes.Kubernetes._log_skipped_contexts_once.cache_clear()
        # Ensure env var leaks from other tests don't influence assertions.
        self._original_env = os.environ.pop(self.ENV_VAR, None)

    def tearDown(self):
        if self._original_env is not None:
            os.environ[self.ENV_VAR] = self._original_env
        else:
            os.environ.pop(self.ENV_VAR, None)

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_default_includes_in_cluster(self, mock_get_region,
                                         mock_get_workspace,
                                         mock_get_all_contexts):
        """Default (env unset): 'all' includes in-cluster (backward compat)."""
        mock_get_all_contexts.return_value = ['ctx-a', 'ctx-b', 'in-cluster']
        mock_get_workspace.return_value.get.return_value = None
        mock_get_region.return_value = 'all'

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(set(result), {'ctx-a', 'ctx-b', 'in-cluster'})

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_env_true_includes_in_cluster(self, mock_get_region,
                                          mock_get_workspace,
                                          mock_get_all_contexts):
        """Env var explicitly true: 'all' includes in-cluster."""
        mock_get_all_contexts.return_value = ['ctx-a', 'in-cluster']
        mock_get_workspace.return_value.get.return_value = None
        mock_get_region.return_value = 'all'

        with patch.dict(os.environ, {self.ENV_VAR: 'true'}, clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(set(result), {'ctx-a', 'in-cluster'})

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_env_false_excludes_in_cluster(self, mock_get_region,
                                           mock_get_workspace,
                                           mock_get_all_contexts):
        """Env var false: in-cluster is filtered out of the 'all' expansion.

        This is the hosted-product use case.
        """
        mock_get_all_contexts.return_value = ['ctx-a', 'ctx-b', 'in-cluster']
        mock_get_workspace.return_value.get.return_value = None
        mock_get_region.return_value = 'all'

        with patch.dict(os.environ, {self.ENV_VAR: 'false'}, clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(set(result), {'ctx-a', 'ctx-b'})

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_legacy_allow_all_env_respects_filter(self, mock_get_region,
                                                  mock_get_workspace,
                                                  mock_get_all_contexts):
        """`SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS=true` path is symmetric.

        When no `allowed_contexts` is set in config but the legacy
        allow-all env var is set, the same `'all'` expansion runs and the
        in-cluster filter env var still applies.
        """
        mock_get_all_contexts.return_value = ['ctx-a', 'in-cluster']
        mock_get_workspace.return_value.get.return_value = None
        mock_get_region.return_value = None

        with patch.dict(os.environ, {
                'SKYPILOT_ALLOW_ALL_KUBERNETES_CONTEXTS': 'true',
                self.ENV_VAR: 'false',
        },
                        clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(set(result), {'ctx-a'})

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    def test_explicit_in_cluster_in_list_is_kept(self, mock_get_workspace,
                                                 mock_get_all_contexts):
        """Explicit allowed_contexts list is honored even with env var false."""
        mock_get_all_contexts.return_value = ['ctx-a', 'in-cluster']

        def _workspace_get(key, default=None):
            if key == 'allowed_contexts':
                return ['ctx-a', 'in-cluster']
            return default

        mock_get_workspace.return_value.get.side_effect = _workspace_get

        with patch.dict(os.environ, {self.ENV_VAR: 'false'}, clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(set(result), {'ctx-a', 'in-cluster'})

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    @patch('sky.provision.kubernetes.utils.'
           'get_current_kube_config_context_name')
    @patch('sky.provision.kubernetes.utils.is_incluster_config_available')
    @patch('sky.adaptors.kubernetes.in_cluster_context_name')
    def test_no_kubeconfig_fallback_respects_env(self, mock_in_cluster_name,
                                                 mock_is_incluster,
                                                 mock_current, mock_get_nested,
                                                 mock_get_workspace,
                                                 mock_get_all_contexts):
        """The "no kubeconfig -> in-cluster" fallback also honors the filter
        env var: with it false the in-cluster context is not surfaced, even
        when it is the only derived context. Without an explicit
        `allowed_contexts` list the contexts are derived, so the same
        exclusion that applies to the `'all'` path applies here.
        """
        mock_get_all_contexts.return_value = ['in-cluster']
        mock_get_workspace.return_value.get.return_value = None
        mock_get_nested.return_value = None
        mock_current.return_value = None
        mock_is_incluster.return_value = True
        mock_in_cluster_name.return_value = 'in-cluster'

        with patch.dict(os.environ, {self.ENV_VAR: 'false'}, clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, [])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_nested')
    @patch('sky.provision.kubernetes.utils.'
           'get_current_kube_config_context_name')
    @patch('sky.provision.kubernetes.utils.is_incluster_config_available')
    @patch('sky.adaptors.kubernetes.in_cluster_context_name')
    def test_no_kubeconfig_fallback_default_keeps_in_cluster(
            self, mock_in_cluster_name, mock_is_incluster, mock_current,
            mock_get_nested, mock_get_workspace, mock_get_all_contexts):
        """The fallback keeps in-cluster by default (env unset) so existing
        single-cluster deployments are unaffected."""
        mock_get_all_contexts.return_value = ['in-cluster']
        mock_get_workspace.return_value.get.return_value = None
        mock_get_nested.return_value = None
        mock_current.return_value = None
        mock_is_incluster.return_value = True
        mock_in_cluster_name.return_value = 'in-cluster'

        result = kubernetes.Kubernetes.existing_allowed_contexts()

        self.assertEqual(result, ['in-cluster'])

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.adaptors.kubernetes.in_cluster_context_name')
    def test_custom_in_cluster_name_is_filtered(self, mock_in_cluster_name,
                                                mock_get_region,
                                                mock_get_workspace,
                                                mock_get_all_contexts):
        """Custom in-cluster name (via SKYPILOT_IN_CLUSTER_CONTEXT_NAME) is
        what gets filtered — not the literal string 'in-cluster'."""
        mock_in_cluster_name.return_value = 'my-host-cluster'
        mock_get_all_contexts.return_value = [
            'ctx-a', 'my-host-cluster', 'in-cluster'
        ]
        mock_get_workspace.return_value.get.return_value = None
        mock_get_region.return_value = 'all'

        with patch.dict(os.environ, {self.ENV_VAR: 'false'}, clear=False):
            result = kubernetes.Kubernetes.existing_allowed_contexts()

        # 'my-host-cluster' (the configured in-cluster name) is excluded;
        # the literal string 'in-cluster' here is a regular kubeconfig
        # context and is kept.
        self.assertEqual(set(result), {'ctx-a', 'in-cluster'})


class TestKubernetesSecurityContextMerging(unittest.TestCase):
    """Test cases for merging user-specified securityContext with IPC_LOCK capability."""

    def setUp(self):
        """Set up test fixtures."""
        # Create a mock resources object for testing
        self.resources = mock.MagicMock()
        self.resources.instance_type = "2CPU--4GB"  # Use valid Kubernetes instance type format
        self.resources.accelerators = None
        self.resources.use_spot = False
        self.resources.region = "test-context"
        self.resources.zone = None
        self.resources.cluster_config_overrides = {}
        self.resources.image_id = None  # Set image_id to None to use default
        self.resources.disk_size = 256  # DEFAULT_DISK_SIZE_GB
        self.resources.disk_size_specified = False

        # Mock the assert_launchable method to return itself
        # Use setattr to avoid the assertion detection issue
        setattr(self.resources, 'assert_launchable', lambda: self.resources)

        # Import NetworkTier for setting network_tier
        self.resources.network_tier = resources_utils.NetworkTier.BEST

        self.cluster_name = "test-cluster"
        self.region = mock.MagicMock()
        self.region.name = "test-context"

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_ipc_lock_capability_enabled_with_user_security_context(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes):
        """Test that IPC_LOCK capability is enabled when network tier is BEST and cluster supports it."""

        # Setup mocks
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_cluster_type = mock.MagicMock()
        mock_cluster_type.supports_high_performance_networking.return_value = True
        mock_cluster_type.requires_ipc_lock_capability.return_value = True
        mock_detect_network_type.return_value = (mock_cluster_type, None)

        mock_get_current_context.return_value = "test-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)  # Not exec auth
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-image:latest"

        # Create Kubernetes cloud instance
        k8s_cloud = kubernetes.Kubernetes()

        # Call make_deploy_resources_variables
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Verify that k8s_ipc_lock_capability is True
        self.assertTrue(deploy_vars['k8s_ipc_lock_capability'])

        # For GCP clusters, NCCL environment variables are set in the template, not Python code
        # We should not expect them in k8s_env_vars for GCP cluster types
        k8s_env_vars = deploy_vars['k8s_env_vars']
        self.assertIn('SKYPILOT_IN_CLUSTER_CONTEXT_NAME', k8s_env_vars)
        self.assertEqual(k8s_env_vars['SKYPILOT_IN_CLUSTER_CONTEXT_NAME'],
                         'test-context')

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_ipc_lock_capability_disabled_when_no_high_perf_networking(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes):
        """Test that IPC_LOCK capability is disabled when cluster doesn't support high performance networking."""

        # Setup mocks - cluster does NOT support high performance networking
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "test-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)  # Not exec auth
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-image:latest"

        # Create Kubernetes cloud instance
        k8s_cloud = kubernetes.Kubernetes()

        # Call make_deploy_resources_variables
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Verify that k8s_ipc_lock_capability is False
        self.assertFalse(deploy_vars['k8s_ipc_lock_capability'])

        # Verify that high performance networking environment variables are not set
        k8s_env_vars = deploy_vars['k8s_env_vars']
        self.assertNotIn('NCCL_IB_HCA', k8s_env_vars)
        self.assertNotIn('UCX_NET_DEVICES', k8s_env_vars)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_ipc_lock_capability_disabled_when_network_tier_not_best(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes):
        """Test that IPC_LOCK capability is disabled when network tier is not BEST."""

        # Modify resources to not use BEST network tier
        self.resources.network_tier = resources_utils.NetworkTier.STANDARD

        # Setup mocks - when network tier is not BEST, _detect_network_type returns NONE
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "test-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)  # Not exec auth
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-image:latest"

        # Create Kubernetes cloud instance
        k8s_cloud = kubernetes.Kubernetes()

        # Call make_deploy_resources_variables
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Verify that k8s_ipc_lock_capability is False
        self.assertFalse(deploy_vars['k8s_ipc_lock_capability'])

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values')
    @patch('sky.provision.kubernetes.utils.get_gpu_resource_key')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_nebius_network_tier_with_gpu_environment_variables(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_gpu_resource_key,
            mock_get_accelerator_label_key_values,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test Nebius network tier with GPU functionality and environment variables."""

        # Create resources with GPU and BEST network tier (mimicking H100:8 --network-tier best)
        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = "8CPU--32GB--H100:8"  # Instance with 8 H100 GPUs
        gpu_resources.accelerators = {'H100': 8}
        gpu_resources.use_spot = False
        gpu_resources.region = "nebius-context"
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None

        # Mock the assert_launchable method to return itself
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)

        # Set network tier to BEST
        gpu_resources.network_tier = resources_utils.NetworkTier.BEST

        # Setup mocks - cluster supports high performance networking (Nebius)
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NEBIUS, None)

        mock_get_current_context.return_value = "nebius-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)

        # Mock GPU-related functions
        mock_get_accelerator_label_key_values.return_value = ('accelerator',
                                                              ['H100'
                                                              ], None, None)
        mock_get_gpu_resource_key.return_value = 'nvidia.com/gpu'

        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-gpu-image:latest"

        # Create Kubernetes cloud instance
        k8s_cloud = kubernetes.Kubernetes()

        # Call make_deploy_resources_variables
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=gpu_resources,
            cluster_name=resources_utils.ClusterName(
                display_name="test-nebius-gpu-cluster",
                name_on_cloud="test-nebius-gpu-cluster"),
            region=mock.MagicMock(name="nebius-context"),
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Verify that k8s_ipc_lock_capability is True for GPU + BEST network tier
        self.assertTrue(deploy_vars['k8s_ipc_lock_capability'])

        # Verify that NCCL and UCX environment variables are set correctly
        k8s_env_vars = deploy_vars['k8s_env_vars']

        # Check NCCL_IB_HCA environment variable
        self.assertIn('NCCL_IB_HCA', k8s_env_vars)
        self.assertEqual(k8s_env_vars['NCCL_IB_HCA'], 'mlx5')

        # Check UCX_NET_DEVICES environment variable
        self.assertIn('UCX_NET_DEVICES', k8s_env_vars)
        expected_ucx_devices = 'mlx5_0:1,mlx5_1:1,mlx5_2:1,mlx5_3:1,mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_7:1'
        self.assertEqual(k8s_env_vars['UCX_NET_DEVICES'], expected_ucx_devices)

        # Verify GPU-related variables are set
        self.assertEqual(deploy_vars['accelerator_count'], '8')
        self.assertEqual(deploy_vars['k8s_acc_label_key'], 'accelerator')
        self.assertEqual(deploy_vars['k8s_acc_label_values'], ['H100'])
        self.assertEqual(deploy_vars['k8s_resource_key'], 'nvidia.com/gpu')
        self.assertFalse(deploy_vars['tpu_requested'])  # H100 is GPU, not TPU

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values')
    @patch('sky.provision.kubernetes.utils.get_gpu_resource_key')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_neuron_routes_to_neuron_resource_key(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_gpu_resource_key,
            mock_get_accelerator_label_key_values,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """AWS Neuron (Trainium/Inferentia) routes to aws.amazon.com/neuron."""
        neuron_resources = mock.MagicMock()
        neuron_resources.instance_type = '8CPU--32GB--Trainium:16'
        neuron_resources.accelerators = {'Trainium': 16}
        neuron_resources.use_spot = False
        neuron_resources.region = 'eks-context'
        neuron_resources.zone = None
        neuron_resources.cluster_config_overrides = {}
        neuron_resources.image_id = None
        setattr(neuron_resources, 'assert_launchable', lambda: neuron_resources)
        neuron_resources.network_tier = resources_utils.NetworkTier.STANDARD

        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)
        mock_get_current_context.return_value = 'eks-context'
        mock_get_namespace.return_value = 'default'
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        # Karpenter surfaces Neuron via the instance-accelerator-name label
        # (NOT the TPU label), so routing falls to the Neuron branch.
        mock_get_accelerator_label_key_values.return_value = (
            'karpenter.k8s.aws/instance-accelerator-name', ['trainium'
                                                           ], None, None)
        mock_get_gpu_resource_key.return_value = 'nvidia.com/gpu'
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = 'portforward'
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = 'test-neuron-image:latest'

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=neuron_resources,
            cluster_name=resources_utils.ClusterName(
                display_name='test-neuron-cluster',
                name_on_cloud='test-neuron-cluster'),
            region=mock.MagicMock(name='eks-context'),
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertEqual(deploy_vars['accelerator_count'], '16')
        self.assertEqual(deploy_vars['k8s_resource_key'],
                         'aws.amazon.com/neuron')
        # Neuron is neither GPU nor TPU.
        self.assertFalse(deploy_vars['tpu_requested'])

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values')
    @patch('sky.provision.kubernetes.utils.get_gpu_resource_key')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_oci_roce_network_tier_with_gpu_environment_variables(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_gpu_resource_key,
            mock_get_accelerator_label_key_values,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test OCI OKE RoCE network tier sets the right deploy vars and envs."""

        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = "8CPU--32GB--B200:8"
        gpu_resources.accelerators = {'B200': 8}
        gpu_resources.use_spot = False
        gpu_resources.region = "oci-context"
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)
        gpu_resources.network_tier = resources_utils.NetworkTier.BEST

        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.OCI_ROCE, None)

        mock_get_current_context.return_value = "oci-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        mock_get_accelerator_label_key_values.return_value = (
            'skypilot.co/accelerator', ['b200'], None, None)
        mock_get_gpu_resource_key.return_value = 'nvidia.com/gpu'
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = "test-gpu-image:latest"

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=gpu_resources,
            cluster_name=resources_utils.ClusterName(
                display_name="test-oci-cluster",
                name_on_cloud="test-oci-cluster"),
            region=mock.MagicMock(name="oci-context"),
            zones=None,
            num_nodes=1,
            dryrun=False)

        # OCI RoCE requires hostNetwork, privileged, and /dev/infiniband.
        self.assertTrue(deploy_vars['k8s_enable_oci_roce'])
        # OCI RoCE forces hostNetwork via the template, so k8s_host_network
        # must also be True — otherwise the Ray-port/sshd probe machinery is
        # skipped and inter-node Ray + `ssh <cluster>` break under
        # hostNetwork (the pod's sshd can't bind host:22).
        self.assertTrue(deploy_vars['k8s_host_network'])
        # IPC_LOCK is shared with other high-perf types and stays True.
        self.assertTrue(deploy_vars['k8s_ipc_lock_capability'])
        # Sanity: GPUDirect flags are False for OCI.
        self.assertFalse(deploy_vars['k8s_enable_gpudirect_tcpx'])
        self.assertFalse(deploy_vars['k8s_enable_gpudirect_tcpxo'])
        self.assertFalse(deploy_vars['k8s_enable_gpudirect_rdma'])

        k8s_env_vars = deploy_vars['k8s_env_vars']
        # The port check is runtime-gated on this one env var (see
        # instance_setup._host_network_probe_cmd); it must be wired for OCI
        # RoCE so the check actually runs.
        self.assertEqual(k8s_env_vars['SKYPILOT_HOST_NETWORK'], '1')
        # And on nothing else. The gate used to also require a ConfigMap name,
        # with the sshd_config rewrite inside the same shell branch, so a
        # lingering export would keep a dead requirement alive and a lingering
        # requirement would silently skip moving sshd off port 22.
        for stale in ('SKYPILOT_RAY_PORTS_CONFIGMAP_NAME',
                      'SKYPILOT_RAY_PORTS_CONFIGMAP_NAMESPACE'):
            self.assertNotIn(stale, k8s_env_vars)
        self.assertEqual(k8s_env_vars['NCCL_IB_HCA'], 'mlx5')
        self.assertEqual(k8s_env_vars['NCCL_IB_GID_INDEX'], '3')
        self.assertEqual(k8s_env_vars['NCCL_IB_TC'], '41')
        self.assertEqual(k8s_env_vars['NCCL_SOCKET_IFNAME'], 'eth0')

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values')
    @patch('sky.provision.kubernetes.utils.get_gpu_resource_key')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_oci_roce_not_enabled_when_network_tier_standard(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_gpu_resource_key,
            mock_get_accelerator_label_key_values,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """On STANDARD network tier, OCI RoCE must NOT be enabled even if
        the cluster carries RDMA labels — protects against silently applying
        RoCE config to users who didn't opt in."""

        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = "8CPU--32GB--B200:8"
        gpu_resources.accelerators = {'B200': 8}
        gpu_resources.use_spot = False
        gpu_resources.region = "oci-context"
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)
        gpu_resources.network_tier = resources_utils.NetworkTier.STANDARD

        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)

        # _detect_network_type short-circuits to NONE when network_tier is
        # not BEST, regardless of node labels.
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "oci-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        mock_get_accelerator_label_key_values.return_value = (
            'skypilot.co/accelerator', ['b200'], None, None)
        mock_get_gpu_resource_key.return_value = 'nvidia.com/gpu'
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = "test-gpu-image:latest"

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=gpu_resources,
            cluster_name=resources_utils.ClusterName(
                display_name="test-oci-cluster",
                name_on_cloud="test-oci-cluster"),
            region=mock.MagicMock(name="oci-context"),
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertFalse(deploy_vars['k8s_enable_oci_roce'])
        self.assertFalse(deploy_vars['k8s_ipc_lock_capability'])
        # No OCI RoCE and no pod_config hostNetwork override -> the pod is
        # not host-networked, so the probe machinery stays off.
        self.assertFalse(deploy_vars['k8s_host_network'])
        self.assertNotIn('SKYPILOT_HOST_NETWORK', deploy_vars['k8s_env_vars'])
        self.assertNotIn('SKYPILOT_RAY_PORTS_CONFIGMAP_NAME',
                         deploy_vars['k8s_env_vars'])
        self.assertNotIn('NCCL_IB_GID_INDEX', deploy_vars['k8s_env_vars'])


class TestKubernetesMakeDeployResourcesVariables(unittest.TestCase):
    """Test cases for Kubernetes.make_deploy_resources_variables method."""

    def setUp(self):
        """Set up test fixtures."""
        # Create a mock resources object for testing
        self.resources = mock.MagicMock()
        self.resources.instance_type = "2CPU--4GB"
        self.resources.accelerators = None
        self.resources.use_spot = False
        self.resources.region = "my-k8s-cluster"
        self.resources.zone = None
        self.resources.cluster_config_overrides = {}
        self.resources.image_id = None
        self.resources.ephemeral_storage = None

        # Mock the assert_launchable method
        setattr(self.resources, 'assert_launchable', lambda: self.resources)

        # Import NetworkTier for setting network_tier
        self.resources.network_tier = resources_utils.NetworkTier.BEST

        self.cluster_name = "test-k8s-cluster"
        self.region = mock.MagicMock()
        self.region.name = "my-k8s-cluster"

    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.provision.kubernetes.utils.get_namespace')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_namespace_or_context_injection_is_rejected(
            self, mock_detect_network_type, mock_get_namespace, mock_get_image,
            mock_get_port_mode, mock_get_workspace_cloud,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys):
        """A line break in the Kubernetes namespace or context (both can come
        from config) is rejected before it reaches the template (GHSA-86j8)."""
        mock_detect_network_type.return_value = (
            kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None)
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = 'portforward'
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = 'test-image:latest'

        payload = 'default\n      ssh_proxy_command: $(touch /tmp/pwned)'
        k8s_cloud = kubernetes.Kubernetes()

        def _run():
            return k8s_cloud.make_deploy_resources_variables(
                resources=self.resources,
                cluster_name=resources_utils.ClusterName(
                    display_name=self.cluster_name,
                    name_on_cloud=self.cluster_name),
                region=self.region,
                zones=None,
                num_nodes=1,
                dryrun=True)

        # Malicious namespace.
        mock_get_namespace.return_value = payload
        with self.assertRaisesRegex(ValueError, 'control or line-break'):
            _run()

        # Malicious context (context is region.name).
        mock_get_namespace.return_value = 'default'
        self.region.name = payload
        with self.assertRaisesRegex(ValueError, 'control or line-break'):
            _run()

    @patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values')
    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_gke_tpu_chip_count_reaches_pod(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes,
            mock_get_label_key_values):
        """Both spellings of a GKE TPU request put the requested chip count
        and its slice topology on the pod: tpu-v6e-slice:N keeps N."""
        mock_detect_network_type.return_value = (
            kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None)
        mock_get_current_context.return_value = 'my-k8s-cluster'
        mock_get_namespace.return_value = 'default'
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = 'portforward'
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = 'test-image:latest'

        formatter = kubernetes_utils.GKELabelFormatter

        def label_key_values(context, acc_type, acc_count):
            del context
            return (formatter.TPU_LABEL_KEY, [acc_type],
                    formatter.TPU_TOPOLOGY_LABEL_KEY,
                    formatter.get_tpu_topology_label_value(acc_type, acc_count))

        mock_get_label_key_values.side_effect = label_key_values

        k8s_cloud = kubernetes.Kubernetes()
        cases = [
            ('4CPU--16GB--tpu-v6e-slice:1', '1', '1x1'),
            ('4CPU--16GB--tpu-v6e-slice:4', '4', '2x2'),
            ('4CPU--16GB--tpu-v6e-slice:8', '8', '2x4'),
            ('4CPU--16GB--tpu-v6e-4:1', '4', '2x2'),
            ('4CPU--16GB--tpu-v6e-8:1', '8', '2x4'),
        ]
        for instance_type, chips, topology in cases:
            with self.subTest(instance_type=instance_type):
                self.resources.instance_type = instance_type
                deploy_vars = k8s_cloud.make_deploy_resources_variables(
                    resources=self.resources,
                    cluster_name=resources_utils.ClusterName(
                        display_name=self.cluster_name,
                        name_on_cloud=self.cluster_name),
                    region=self.region,
                    zones=None,
                    num_nodes=1,
                    dryrun=False)
                self.assertEqual(deploy_vars['accelerator_count'], chips)
                self.assertTrue(deploy_vars['tpu_requested'])
                self.assertEqual(deploy_vars['k8s_acc_label_values'],
                                 ['tpu-v6e-slice'])
                node_selector = deploy_vars['pod_fields']['spec'][
                    'nodeSelector']
                self.assertEqual(
                    node_selector[formatter.TPU_TOPOLOGY_LABEL_KEY], topology)
                self.assertEqual(deploy_vars['k8s_resource_key'],
                                 kubernetes_utils.TPU_RESOURCE_KEY)

    @patch('sky.provision.kubernetes.utils.get_accelerator_label_key_values')
    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_gke_tpu_multi_host_slice_pods(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes,
            mock_get_label_key_values):
        """A multi-host slice request builds one pod per VM: each pod takes
        the VM's 4 chips and selects the slice topology and 4 chips per VM.
        A single slice keeps all pods in one node pool, with or without a
        queue; several slices get no same-pool rule."""
        mock_detect_network_type.return_value = (
            kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None)
        mock_get_current_context.return_value = 'my-k8s-cluster'
        mock_get_namespace.return_value = 'default'
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = 'portforward'
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = 'test-image:latest'

        formatter = kubernetes_utils.GKELabelFormatter
        k8s_cloud = kubernetes.Kubernetes()
        # (instance type, multi_host, num_nodes, topology,
        #  single node pool). All are one slice; several slices are checked
        #  below.
        cases = [
            ('16CPU--64GB--tpu-v6e-8:1', True, 2, '2x4', True),
            ('16CPU--64GB--tpu-v6e-16:1', None, 4, '4x4', True),
            ('16CPU--64GB--tpu-v6e-slice:256', None, 64, '16x16', True),
        ]
        for instance_type, enforce, num_nodes, topology, _ in cases:
            with self.subTest(instance_type=instance_type, num_nodes=num_nodes):
                self.resources.instance_type = instance_type
                self.resources.accelerator_args = ({
                    'multi_host': True
                } if enforce else {})
                deploy_vars = k8s_cloud.make_deploy_resources_variables(
                    resources=self.resources,
                    cluster_name=resources_utils.ClusterName(
                        display_name=self.cluster_name,
                        name_on_cloud=self.cluster_name),
                    region=self.region,
                    zones=None,
                    num_nodes=num_nodes,
                    dryrun=False)
                self.assertEqual(deploy_vars['accelerator_count'], '4')
                self.assertTrue(deploy_vars['tpu_requested'])
                self.assertEqual(deploy_vars['k8s_resource_key'],
                                 kubernetes_utils.TPU_RESOURCE_KEY)
                self.assertEqual(deploy_vars['k8s_acc_label_values'],
                                 ['tpu-v6e-slice'])
                spec = deploy_vars['pod_fields']['spec']
                self.assertEqual(
                    spec['nodeSelector'], {
                        formatter.TPU_TOPOLOGY_LABEL_KEY: topology,
                        formatter.ACCELERATOR_COUNT_LABEL_KEY: '4',
                    })
                # Same-slice placement is per pod (slice label, affinity),
                # set when the pods are created, not in the shared fields.
                self.assertIsNone(spec.get('affinity', {}).get('podAffinity'))
        # The slice shape comes from the request, not from node labels.
        mock_get_label_key_values.assert_not_called()

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_kubernetes_cloud_uses_kubernetes_config_for_provision_timeout(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes):
        """Test that Kubernetes cloud uses 'kubernetes' config (not 'ssh') for provision_timeout."""

        # Setup mocks
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "my-k8s-cluster"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)

        # Track calls to get_effective_region_config
        config_calls = []

        def config_side_effect(cloud,
                               keys,
                               region,
                               default_value=None,
                               override_configs=None):
            config_calls.append({
                'cloud': cloud,
                'keys': keys,
                'region': region
            })
            # Return different values based on cloud and keys
            if cloud == 'kubernetes' and keys == ('provision_timeout',):
                return 3600  # Kubernetes-specific timeout
            elif cloud == 'ssh' and keys == ('provision_timeout',):
                return 7200  # SSH-specific timeout (should not be used)
            elif keys == ('remote_identity',):
                return 'SERVICE_ACCOUNT'
            elif keys == ('high_availability', 'storage_class_name'):
                return None
            return default_value

        mock_get_cloud_config_value.side_effect = config_side_effect

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-image:latest"

        # Create Kubernetes cloud instance
        k8s_cloud = kubernetes.Kubernetes()

        # Verify Kubernetes cloud has correct _REPR
        self.assertEqual(k8s_cloud._REPR, 'Kubernetes')

        # Call make_deploy_resources_variables
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Verify that provision_timeout was retrieved from 'kubernetes' config
        provision_timeout_calls = [
            call for call in config_calls
            if call['keys'] == ('provision_timeout',)
        ]
        self.assertEqual(len(provision_timeout_calls), 1)
        self.assertEqual(provision_timeout_calls[0]['cloud'], 'kubernetes')
        # The region should be the context name
        self.assertEqual(provision_timeout_calls[0]['region'], 'my-k8s-cluster')

        # Verify the timeout value is set in deploy vars
        self.assertIn('timeout', deploy_vars)
        self.assertEqual(deploy_vars['timeout'], '3600')

        # 'ray_patches_cmd' and 'ray_installation_commands' are deliberately
        # NOT here: both depend on the Ray version this cluster is pinned to,
        # which only write_cluster_config knows. That they are still produced
        # is asserted in tests/unit_tests/test_sky/test_ray_version_per_cluster.
        self.assertNotIn('ray_patches_cmd', deploy_vars)
        self.assertNotIn('ray_installation_commands', deploy_vars)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_kubernetes_cloud_uses_context_specific_config(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes):
        """Test that Kubernetes cloud uses context-specific config when available."""

        # Setup mocks
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "prod-k8s-cluster"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)

        # Simulate context-specific config
        def config_side_effect(cloud,
                               keys,
                               region,
                               default_value=None,
                               override_configs=None):
            if cloud == 'kubernetes' and keys == ('provision_timeout',):
                if region == 'prod-k8s-cluster':
                    return 5400  # Context-specific timeout
                else:
                    return 3600  # Default Kubernetes timeout
            elif keys == ('remote_identity',):
                return 'SERVICE_ACCOUNT'
            elif keys == ('high_availability', 'storage_class_name'):
                return None
            return default_value

        mock_get_cloud_config_value.side_effect = config_side_effect

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-image:latest"

        # Create Kubernetes cloud instance and resources for prod cluster
        k8s_cloud = kubernetes.Kubernetes()
        prod_resources = mock.MagicMock()
        prod_resources.instance_type = "2CPU--4GB"
        prod_resources.accelerators = None
        prod_resources.use_spot = False
        prod_resources.region = "prod-k8s-cluster"
        prod_resources.zone = None
        prod_resources.cluster_config_overrides = {}
        prod_resources.image_id = None
        setattr(prod_resources, 'assert_launchable', lambda: prod_resources)

        prod_resources.network_tier = resources_utils.NetworkTier.BEST

        prod_region = mock.MagicMock()
        prod_region.name = "prod-k8s-cluster"

        # Call make_deploy_resources_variables
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=prod_resources,
            cluster_name=resources_utils.ClusterName(
                display_name="test-prod-cluster",
                name_on_cloud="test-prod-cluster"),
            region=prod_region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Verify the context-specific timeout is used
        self.assertIn('timeout', deploy_vars)
        self.assertEqual(deploy_vars['timeout'], '5400')

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_remote_identity_with_cluster_overrides(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes):
        """Test that remote_identity override from task config is passed correctly."""

        # Setup mocks
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "my-k8s-cluster"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)

        # Track calls to get_effective_region_config
        config_calls = []

        def config_side_effect(cloud,
                               keys,
                               region,
                               default_value=None,
                               override_configs=None):
            config_calls.append({
                'cloud': cloud,
                'keys': keys,
                'region': region,
                'override_configs': override_configs
            })
            if keys == ('remote_identity',):
                # Return NO_UPLOAD when override is provided
                if override_configs and override_configs.get(
                        'kubernetes', {}).get('remote_identity') == 'NO_UPLOAD':
                    return 'NO_UPLOAD'
                return 'SERVICE_ACCOUNT'
            elif keys == ('provision_timeout',):
                return 3600
            elif keys == ('high_availability', 'storage_class_name'):
                return None
            return default_value

        mock_get_cloud_config_value.side_effect = config_side_effect

        # Mock networking
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode

        # Mock image
        mock_get_image.return_value = "test-image:latest"

        # Create Kubernetes cloud instance
        k8s_cloud = kubernetes.Kubernetes()

        # Set up resources with cluster_config_overrides
        override_resources = mock.MagicMock()
        override_resources.instance_type = "2CPU--4GB"
        override_resources.accelerators = None
        override_resources.use_spot = False
        override_resources.region = "my-k8s-cluster"
        override_resources.zone = None
        override_resources.cluster_config_overrides = {
            'kubernetes': {
                'remote_identity': 'NO_UPLOAD'
            }
        }
        override_resources.image_id = None
        setattr(override_resources, 'assert_launchable',
                lambda: override_resources)
        override_resources.network_tier = resources_utils.NetworkTier.BEST

        # Call make_deploy_resources_variables
        k8s_cloud.make_deploy_resources_variables(
            resources=override_resources,
            cluster_name=resources_utils.ClusterName(
                display_name="test-cluster", name_on_cloud="test-cluster"),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Find the call for remote_identity
        remote_identity_calls = [
            c for c in config_calls if c['keys'] == ('remote_identity',)
        ]
        self.assertTrue(
            len(remote_identity_calls) > 0,
            "remote_identity config should be fetched")

        # Verify override_configs was passed
        remote_identity_call = remote_identity_calls[0]
        self.assertEqual(
            remote_identity_call['override_configs'],
            {'kubernetes': {
                'remote_identity': 'NO_UPLOAD'
            }},
            "override_configs should be passed to get_effective_region_config")

    def _setup_mocks_for_pod_resource_limits_test(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, set_pod_resource_limits_value):
        """Helper to set up common mocks for set_pod_resource_limits tests."""
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "my-k8s-cluster"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)

        def workspace_config_side_effect(cloud,
                                         region,
                                         keys,
                                         default_value=None,
                                         override_configs=None):
            if keys == ('set_pod_resource_limits',):
                return set_pod_resource_limits_value
            elif keys == ('kueue', 'local_queue_name'):
                return None
            return default_value

        mock_get_workspace_region_config.side_effect = workspace_config_side_effect

        def config_side_effect(cloud,
                               keys,
                               region,
                               default_value=None,
                               override_configs=None):
            if keys == ('remote_identity',):
                return 'SERVICE_ACCOUNT'
            elif keys == ('high_availability', 'storage_class_name'):
                return None
            elif keys == ('provision_timeout',):
                return 600
            return default_value

        mock_get_cloud_config_value.side_effect = config_side_effect

        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = "test-image:latest"

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_set_pod_resource_limits_config_option(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test that set_pod_resource_limits=True sets limits equal to requests."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=True)

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Instance type "2CPU--4GB" means cpus=2, memory=4
        # With True (multiplier 1.0): limits = requests
        self.assertIn('k8s_cpu_limit', deploy_vars)
        self.assertIn('k8s_memory_limit', deploy_vars)
        self.assertEqual(deploy_vars['k8s_cpu_limit'], 2.0)
        self.assertEqual(deploy_vars['k8s_memory_limit'], 4.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_set_pod_resource_limits_with_multiplier(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test set_pod_resource_limits with a numeric multiplier value."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=1.5)

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # Instance type "2CPU--4GB" means cpus=2, memory=4
        # With multiplier 1.5: limits = requests * 1.5
        self.assertIn('k8s_cpu_limit', deploy_vars)
        self.assertIn('k8s_memory_limit', deploy_vars)
        self.assertEqual(deploy_vars['k8s_cpu_limit'], 3.0)
        self.assertEqual(deploy_vars['k8s_memory_limit'], 6.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_set_pod_resource_limits_disabled(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test set_pod_resource_limits when disabled (False)."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # With False: no limits should be set
        self.assertNotIn('k8s_cpu_limit', deploy_vars)
        self.assertNotIn('k8s_memory_limit', deploy_vars)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_disk_size_sets_ephemeral_storage_in_deploy_vars(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test that non-default disk_size sets ephemeral-storage."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)

        # Set disk_size to a non-default value
        self.resources.disk_size = 50
        self.resources.disk_size_specified = True

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertIn('k8s_ephemeral_storage', deploy_vars)
        self.assertEqual(deploy_vars['k8s_ephemeral_storage'], '50')
        # No limits when set_pod_resource_limits is False
        self.assertNotIn('k8s_ephemeral_storage_limit', deploy_vars)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_disk_size_with_resource_limits(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test disk_size ephemeral-storage limits with set_pod_resource_limits."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=1.5)

        # Set disk_size to a non-default value
        self.resources.disk_size = 50
        self.resources.disk_size_specified = True

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertIn('k8s_ephemeral_storage', deploy_vars)
        self.assertEqual(deploy_vars['k8s_ephemeral_storage'], '50')
        # With multiplier 1.5: limit = 50 * 1.5 = 75.0
        self.assertIn('k8s_ephemeral_storage_limit', deploy_vars)
        self.assertEqual(deploy_vars['k8s_ephemeral_storage_limit'], 75.0)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_no_ephemeral_storage_with_default_disk_size(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Test no ephemeral-storage when disk_size is the default."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=True)

        # disk_size not explicitly specified — should NOT set ephemeral-storage
        self.resources.disk_size_specified = False
        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertNotIn('k8s_ephemeral_storage', deploy_vars)
        self.assertNotIn('k8s_ephemeral_storage_limit', deploy_vars)

    def _setup_mocks_for_apt_mirrors_test(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, apt_mirrors_value):
        """Helper to set up common mocks for apt_mirrors tests.

        apt_mirrors_value is the value returned for the ('apt_mirrors',) key:
        - None: simulates the user not setting apt_mirrors at all.
        - list: simulates an explicit apt_mirrors list (possibly empty).
        """
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        mock_get_current_context.return_value = "my-k8s-cluster"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)

        def workspace_config_side_effect(cloud,
                                         region,
                                         keys,
                                         default_value=None,
                                         override_configs=None):
            if keys == ('set_pod_resource_limits',):
                return False
            elif keys == ('kueue', 'local_queue_name'):
                return None
            return default_value

        mock_get_workspace_region_config.side_effect = (
            workspace_config_side_effect)

        def config_side_effect(cloud,
                               keys,
                               region,
                               default_value=None,
                               override_configs=None):
            if keys == ('apt_mirrors',):
                return apt_mirrors_value
            elif keys == ('remote_identity',):
                return 'SERVICE_ACCOUNT'
            elif keys == ('high_availability', 'storage_class_name'):
                return None
            elif keys == ('provision_timeout',):
                return 600
            return default_value

        mock_get_cloud_config_value.side_effect = config_side_effect

        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = "test-image:latest"

    # Markers in kubernetes-ray.yml.j2 that bracket the apt-mirror selection
    # logic. Tests render only this slice so they don't depend on the full
    # deploy-var contract of the rest of the template.
    _APT_MIRROR_BEGIN_MARKER = '# Build candidate list:'
    _APT_MIRROR_END_MARKER = 'INSTALL_SUCCESS=false'

    def _render_kubernetes_ray_template(self, deploy_vars):
        """Render only the apt-mirror snippet of kubernetes-ray.yml.j2.

        Reads the live template, extracts the slice between the two markers,
        and renders it through Jinja with the provided deploy_vars. This
        keeps the test coupled to the actual template file (so a future
        edit can't silently desync it) while avoiding having to provide
        every unrelated deploy var the full template requires.
        """
        import jinja2

        import sky
        template_path = os.path.join(os.path.dirname(sky.__file__), 'templates',
                                     'kubernetes-ray.yml.j2')
        with open(template_path, 'r', encoding='utf-8') as fin:
            full = fin.read()
        begin = full.index(self._APT_MIRROR_BEGIN_MARKER)
        end = full.index(self._APT_MIRROR_END_MARKER, begin)
        snippet = full[begin:end]
        return jinja2.Template(snippet).render(**deploy_vars)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_apt_mirrors_unset_uses_defaults(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Unset apt_mirrors falls back to built-in ubuntu mirror defaults."""
        self._setup_mocks_for_apt_mirrors_test(mock_detect_network_type,
                                               mock_get_image,
                                               mock_get_port_mode,
                                               mock_get_workspace_cloud,
                                               mock_get_workspace_region_config,
                                               mock_get_cloud_config_value,
                                               mock_is_exec_auth,
                                               mock_get_accelerator_label_keys,
                                               mock_get_namespace,
                                               mock_get_current_context,
                                               apt_mirrors_value=None)

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertIn('k8s_apt_mirrors', deploy_vars)
        self.assertIsNone(deploy_vars['k8s_apt_mirrors'])

        rendered = self._render_kubernetes_ray_template(deploy_vars)
        # Default branch: empty MIRROR_CANDIDATES, then the ubuntu-only
        # override populating the wikimedia/umd mirrors.
        self.assertIn('MIRROR_CANDIDATES=""', rendered)
        self.assertIn(
            'MIRROR_CANDIDATES="mirrors.wikimedia.org mirror.umd.edu"',
            rendered)
        self.assertIn('if [ "$APT_OS" = "ubuntu" ]; then', rendered)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_apt_mirrors_user_list(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """User-specified apt_mirrors list overrides the default fallback."""
        user_mirrors = ['mirror.example.com', 'foo.example.com']
        self._setup_mocks_for_apt_mirrors_test(mock_detect_network_type,
                                               mock_get_image,
                                               mock_get_port_mode,
                                               mock_get_workspace_cloud,
                                               mock_get_workspace_region_config,
                                               mock_get_cloud_config_value,
                                               mock_is_exec_auth,
                                               mock_get_accelerator_label_keys,
                                               mock_get_namespace,
                                               mock_get_current_context,
                                               apt_mirrors_value=user_mirrors)

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertEqual(deploy_vars['k8s_apt_mirrors'], user_mirrors)

        rendered = self._render_kubernetes_ray_template(deploy_vars)
        self.assertIn('MIRROR_CANDIDATES="mirror.example.com foo.example.com"',
                      rendered)
        # Default ubuntu branch must not be emitted.
        self.assertNotIn(
            'MIRROR_CANDIDATES="mirrors.wikimedia.org mirror.umd.edu"',
            rendered)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_apt_mirrors_empty_list_disables_fallback(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Empty apt_mirrors list disables the built-in fallback mirrors."""
        self._setup_mocks_for_apt_mirrors_test(mock_detect_network_type,
                                               mock_get_image,
                                               mock_get_port_mode,
                                               mock_get_workspace_cloud,
                                               mock_get_workspace_region_config,
                                               mock_get_cloud_config_value,
                                               mock_is_exec_auth,
                                               mock_get_accelerator_label_keys,
                                               mock_get_namespace,
                                               mock_get_current_context,
                                               apt_mirrors_value=[])

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        self.assertEqual(deploy_vars['k8s_apt_mirrors'], [])

        rendered = self._render_kubernetes_ray_template(deploy_vars)
        self.assertIn('MIRROR_CANDIDATES=""', rendered)
        # Default ubuntu fallback must not be emitted.
        self.assertNotIn(
            'MIRROR_CANDIDATES="mirrors.wikimedia.org mirror.umd.edu"',
            rendered)

    def _deploy_vars_with_kai(self,
                              kai,
                              cloud_cls=kubernetes.Kubernetes,
                              region=None):
        with patch('sky.skypilot_config.get_effective_kai_value',
                   side_effect=lambda key, **kwargs: kai.get(key)):
            return cloud_cls().make_deploy_resources_variables(
                resources=self.resources,
                cluster_name=resources_utils.ClusterName(
                    display_name=self.cluster_name,
                    name_on_cloud=self.cluster_name),
                region=region or self.region,
                zones=None,
                num_nodes=2,
                dryrun=False)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_kai_queue_is_resolved_for_the_template(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """A KAI queue and topology are passed to the template."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)
        deploy_vars = self._deploy_vars_with_kai({
            'queue': 'team-queue',
            'preemptibility': 'preemptible',
            'topology': 'fabric',
            'preferred_topology_level': 'leaf',
        })

        self.assertEqual(deploy_vars['k8s_kai_queue_name'], 'team-queue')
        self.assertEqual(deploy_vars['k8s_kai_preemptibility'], 'preemptible')
        self.assertEqual(deploy_vars['k8s_kai_topology'], 'fabric')
        self.assertIsNone(deploy_vars['k8s_kai_required_topology_level'])
        self.assertEqual(deploy_vars['k8s_kai_preferred_topology_level'],
                         'leaf')
        self.assertEqual(deploy_vars['k8s_kai_scheduler_name'], 'kai-scheduler')
        self.assertIsNone(deploy_vars['k8s_kueue_local_queue_name'])

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_no_kai_queue_leaves_the_template_unchanged(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Without kubernetes.kai the KAI template fields stay unset."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)
        deploy_vars = self._deploy_vars_with_kai({})

        self.assertIsNone(deploy_vars['k8s_kai_queue_name'])
        self.assertIsNone(deploy_vars['k8s_kai_preemptibility'])

    @patch('sky.skypilot_config.get_effective_queue_name',
           return_value='user-queue')
    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_kai_and_kueue_queues_are_exclusive(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes, mock_get_queue_name):
        """One cluster cannot be admitted by both KAI and Kueue."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)
        with self.assertRaisesRegex(ValueError, 'both a KAI queue'):
            self._deploy_vars_with_kai({'queue': 'team-queue'})

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_incomplete_kai_config_is_rejected(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """Settings that would have no PodGroup, or no level, are refused."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)
        for kai, error in [
            ({
                'preemptibility': 'preemptible'
            }, 'without kubernetes.kai.queue'),
            ({
                'topology': 'fabric',
                'required_topology_level': 'leaf'
            }, 'without kubernetes.kai.queue'),
                # KAI ignores a topology without a level, and a level without a
                # topology.
            ({
                'queue': 'q',
                'topology': 'fabric'
            }, 'together with'),
            ({
                'queue': 'q',
                'preferred_topology_level': 'leaf'
            }, 'together with'),
        ]:
            with self.subTest(kai=kai):
                with self.assertRaisesRegex(ValueError, error):
                    self._deploy_vars_with_kai(kai)

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_effective_workspace_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_workload_aware_scheduling(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_workspace_region_config,
            mock_get_cloud_config_value, mock_is_exec_auth,
            mock_get_accelerator_label_keys, mock_get_namespace,
            mock_get_current_context, mock_get_k8s_nodes):
        """It reaches the template, and excludes a queue."""
        self._setup_mocks_for_pod_resource_limits_test(
            mock_detect_network_type,
            mock_get_image,
            mock_get_port_mode,
            mock_get_workspace_cloud,
            mock_get_workspace_region_config,
            mock_get_cloud_config_value,
            mock_is_exec_auth,
            mock_get_accelerator_label_keys,
            mock_get_namespace,
            mock_get_current_context,
            set_pod_resource_limits_value=False)
        was = {'enabled': True, 'topology_key': 'rack'}
        with patch(
                'sky.skypilot_config.'
                'get_effective_workload_aware_scheduling_value',
                side_effect=lambda key, **kwargs: was.get(key)), patch.object(
                    kubernetes.Kubernetes,
                    '_calculate_provision_timeout',
                    return_value=1) as mock_timeout:
            deploy_vars = self._deploy_vars_with_kai({})
            self.assertIs(deploy_vars['k8s_workload_aware_scheduling'], True)
            self.assertEqual(deploy_vars['k8s_workload_topology_key'], 'rack')
            self.assertTrue(mock_timeout.call_args.args[3])
            with self.assertRaisesRegex(ValueError, 'set only one'):
                self._deploy_vars_with_kai({'queue': 'q'})
            with patch('sky.skypilot_config.get_effective_queue_name',
                       return_value='q'):
                with self.assertRaisesRegex(ValueError, 'set only one'):
                    self._deploy_vars_with_kai({})
            # SSH node pools do not serve the APIs, so the setting is ignored.
            ssh_region = mock.MagicMock()
            ssh_region.name = 'ssh-pool'
            deploy_vars = self._deploy_vars_with_kai({},
                                                     cloud_cls=ssh.SSH,
                                                     region=ssh_region)
            self.assertIs(deploy_vars['k8s_workload_aware_scheduling'], False)
            self.assertFalse(mock_timeout.call_args.args[3])
            was['enabled'] = False
            deploy_vars = self._deploy_vars_with_kai({'queue': 'q'})
            self.assertIs(deploy_vars['k8s_workload_aware_scheduling'], False)
            self._deploy_vars_with_kai({})
            self.assertFalse(mock_timeout.call_args.args[3])


class TestKubernetesRayTemplateAptErrorHandling(unittest.TestCase):
    """Verify error-handling invariants of the apt setup in
    sky/templates/kubernetes-ray.yml.j2 (sed tolerance, log dumping).

    These are template-source invariants (independent of Jinja vars), so we
    inspect the raw template text rather than rendering it.
    """

    @classmethod
    def setUpClass(cls):
        import sky
        template_path = os.path.join(os.path.dirname(sky.__file__), 'templates',
                                     'kubernetes-ray.yml.j2')
        with open(template_path, 'r', encoding='utf-8') as f:
            cls.template = f.read()

    def _slice_between(self, begin_marker, end_marker):
        begin = self.template.index(begin_marker)
        end = self.template.index(end_marker, begin)
        return self.template[begin:end]

    def test_update_apt_sources_tolerates_sed_failure(self):
        """sed in update_apt_sources must not abort the step on failure.

        A sed error on one sources file (read-only fs, immutable bit, full
        tmpfs) shouldn't kill the whole apt setup — restore_source undoes
        partial edits on the next iteration of the candidate-mirror loop.
        Also verifies $apt_file is quoted to tolerate unusual paths.
        """
        snippet = self._slice_between('update_apt_sources()', '}')
        # The sed line must be quoted and tolerant of failure.
        self.assertIn('"$apt_file"', snippet)
        sed_line = next(
            (line for line in snippet.splitlines() if 'sed -i -E' in line),
            None)
        self.assertIsNotNone(sed_line,
                             'expected a sed -i -E line in update_apt_sources')
        self.assertTrue(sed_line.rstrip().endswith('|| true'),
                        f'sed line must end with `|| true`; got: {sed_line!r}')

    def test_dump_apt_log_helper_defined(self):
        """A dump_apt_log helper must be defined and tail the log to stderr.

        Without surfacing /tmp/apt-update.log to the pod's stderr, users
        only see the terse summary line and the real apt error is lost
        when the pod is torn down.
        """
        self.assertIn('dump_apt_log()', self.template)
        helper = self._slice_between('dump_apt_log()', '}')
        self.assertIn('/tmp/apt-update.log', helper)
        self.assertIn('tail', helper)
        # Output must go to stderr (>&2) so it appears in pod logs.
        self.assertIn('>&2', helper)

    def test_dump_apt_log_called_on_no_sources_found(self):
        """No-sources-found branch must dump the log before breaking."""
        snippet = self._slice_between('no apt sources file found', 'break')
        self.assertIn('dump_apt_log', snippet)

    def test_dump_apt_log_called_on_all_mirrors_failed(self):
        """Final 'all sources failed' branch must dump the log before exit."""
        snippet = self._slice_between(
            'core package installation failed across all sources', 'fi;')
        self.assertIn('dump_apt_log', snippet)
        # exit 1 must come after the dump.
        self.assertLess(snippet.index('dump_apt_log'), snippet.index('exit 1'))

    def test_dump_apt_log_called_on_docker_repo_install_failure(self):
        """Docker CLI / buildx install path must also surface the log."""
        snippet = self._slice_between('docker-ce-cli docker-buildx-plugin',
                                      '{% endif %}')
        self.assertIn('dump_apt_log', snippet)
        self.assertIn('exit 1', snippet)
        self.assertLess(snippet.index('dump_apt_log'), snippet.index('exit 1'))


class TestKubernetesSecurityContext(unittest.TestCase):
    """Test cases for Kubernetes security context handling."""

    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_server_region_config')
    def test_user_security_context_merged_with_ipc_lock_capability(
            self, mock_get_server_config, mock_get_cloud_config_value):
        """Test that user-specified securityContext is correctly merged with IPC_LOCK capability."""

        # Create a YAML structure with IPC_LOCK capability set
        cluster_yaml_with_ipc_lock = {
            'available_node_types': {
                'ray_head_default': {
                    'node_config': {
                        'apiVersion': 'v1',
                        'kind': 'Pod',
                        'spec': {
                            'containers': [{
                                'name': 'ray-node',
                                'image': 'test-image',
                                'securityContext': {
                                    'capabilities': {
                                        'add': ['IPC_LOCK']
                                    }
                                }
                            }]
                        }
                    }
                }
            }
        }

        # User config with additional securityContext
        user_pod_config = {
            'spec': {
                'containers': [{
                    'securityContext': {
                        'runAsUser': 1000,
                        'runAsGroup': 1000,
                        'capabilities': {
                            'add': ['SYS_ADMIN'],
                            'drop': ['NET_RAW']
                        }
                    }
                }]
            }
        }

        # Set up mocks — only return the pod_config for the pod_config key;
        # return default_value for other keys (e.g. enable_docker).
        def _side_effect(*args, **kwargs):
            if kwargs.get('keys') == ('pod_config',):
                return user_pod_config
            return kwargs.get('default_value')

        mock_get_cloud_config_value.side_effect = _side_effect
        # The server's own config is the same file locally, so the
        # server-vs-effective diff (GHSA-4p22) sees no client-introduced
        # fields.
        mock_get_server_config.side_effect = _side_effect

        # Call the combine_pod_config_fields function
        combined_yaml_obj = kubernetes_utils.combine_pod_config_fields(
            cluster_yaml_with_ipc_lock, {}, None)

        # Get the modified YAML
        container = combined_yaml_obj['available_node_types'][
            'ray_head_default']['node_config']['spec']['containers'][0]

        # Verify that both IPC_LOCK and user-specified capabilities are present
        security_context = container['securityContext']

        # Check that runAsUser and runAsGroup from user config are preserved
        self.assertEqual(security_context['runAsUser'], 1000)
        self.assertEqual(security_context['runAsGroup'], 1000)

        # Check that capabilities are merged correctly
        add_capabilities = security_context['capabilities']['add']
        self.assertIn('IPC_LOCK', add_capabilities)  # From template
        self.assertIn('SYS_ADMIN', add_capabilities)  # From user config

        # Check that drop capabilities from user config are preserved
        drop_capabilities = security_context['capabilities']['drop']
        self.assertIn('NET_RAW', drop_capabilities)

    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_server_region_config')
    def test_user_security_context_without_ipc_lock_capability(
            self, mock_get_server_config, mock_get_cloud_config_value):
        """Test that user-specified securityContext works when IPC_LOCK capability is not needed."""

        # Create a YAML structure without IPC_LOCK capability
        cluster_yaml_without_ipc_lock = {
            'available_node_types': {
                'ray_head_default': {
                    'node_config': {
                        'apiVersion': 'v1',
                        'kind': 'Pod',
                        'spec': {
                            'containers': [{
                                'name': 'ray-node',
                                'image': 'test-image'
                                # No securityContext initially
                            }]
                        }
                    }
                }
            }
        }

        # User config with securityContext
        user_pod_config = {
            'spec': {
                'containers': [{
                    'securityContext': {
                        'runAsUser': 1000,
                        'capabilities': {
                            'add': ['SYS_ADMIN'],
                            'drop': ['NET_RAW']
                        }
                    }
                }]
            }
        }

        # Set up mocks
        def _side_effect(*args, **kwargs):
            if kwargs.get('keys') == ('pod_config',):
                return user_pod_config
            return kwargs.get('default_value')

        mock_get_cloud_config_value.side_effect = _side_effect
        # The server's own config is the same file locally, so the
        # server-vs-effective diff (GHSA-4p22) sees no client-introduced
        # fields.
        mock_get_server_config.side_effect = _side_effect

        # Call the combine_pod_config_fields function
        combined_yaml_obj = kubernetes_utils.combine_pod_config_fields(
            cluster_yaml_without_ipc_lock, {}, None)

        # Get the modified YAML
        container = combined_yaml_obj['available_node_types'][
            'ray_head_default']['node_config']['spec']['containers'][0]

        # Verify that only user-specified securityContext is present
        security_context = container['securityContext']

        # Check that runAsUser from user config is preserved
        self.assertEqual(security_context['runAsUser'], 1000)

        # Check that only user capabilities are present (no IPC_LOCK)
        add_capabilities = security_context['capabilities']['add']
        self.assertIn('SYS_ADMIN', add_capabilities)
        self.assertNotIn('IPC_LOCK', add_capabilities)

        # Check that drop capabilities from user config are preserved
        drop_capabilities = security_context['capabilities']['drop']
        self.assertIn('NET_RAW', drop_capabilities)


class TestKubernetesVolumeMerging(unittest.TestCase):
    """Test cases for merging user-specified volume mounts and volumes with pod_config."""

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_user_volume_mounts_merged_correctly(self,
                                                 mock_get_cloud_config_value):
        """Test that user-specified volume mounts and volumes are correctly merged."""

        # Based on kubernetes-ray.yml.j2
        cluster_yaml_with_system_volumes = {
            'available_node_types': {
                'ray_head_default': {
                    'node_config': {
                        'apiVersion': 'v1',
                        'kind': 'Pod',
                        'spec': {
                            'volumes': [{
                                'name': 'dshm',
                                'emptyDir': {
                                    'medium': 'Memory'
                                }
                            }],
                            'containers': [{
                                'name': 'ray-node',
                                'image': 'test-image',
                                'volumeMounts': [{
                                    'mountPath': '/dev/shm',
                                    'name': 'dshm'
                                }]
                            }]
                        }
                    }
                }
            }
        }

        # User config with additional volume mounts and volumes
        user_pod_config = {
            'spec': {
                'containers': [{
                    'volumeMounts': [{
                        'name': 'data-volume',
                        'mountPath': '/data',
                        'readOnly': False
                    }, {
                        'name': 'logs-volume',
                        'mountPath': '/logs',
                        'readOnly': False
                    }]
                }],
                'volumes': [{
                    'name': 'data-volume',
                    'persistentVolumeClaim': {
                        'claimName': 'data-pvc',
                        'readOnly': False
                    }
                }, {
                    'name': 'logs-volume',
                    'persistentVolumeClaim': {
                        'claimName': 'logs-pvc',
                        'readOnly': False
                    }
                }]
            }
        }

        def _side_effect(*args, **kwargs):
            if kwargs.get('keys') == ('pod_config',):
                return user_pod_config
            return kwargs.get('default_value')

        mock_get_cloud_config_value.side_effect = _side_effect

        combined_yaml_obj = kubernetes_utils.combine_pod_config_fields(
            cluster_yaml_with_system_volumes, {}, None)

        # Get the modified YAML
        container = combined_yaml_obj['available_node_types'][
            'ray_head_default']['node_config']['spec']['containers'][0]
        pod_spec = combined_yaml_obj['available_node_types'][
            'ray_head_default']['node_config']['spec']

        # Verify that both system and user volume mounts are present
        volume_mounts = container['volumeMounts']
        self.assertEqual(len(volume_mounts), 3)  # 1 system + 2 user

        # Check system volume mounts are preserved
        dshm_mount = next((vm for vm in volume_mounts if vm['name'] == 'dshm'),
                          None)
        self.assertIsNotNone(dshm_mount)
        self.assertEqual(dshm_mount['mountPath'], '/dev/shm')

        # Check user volume mounts are added
        data_mount = next(
            (vm for vm in volume_mounts if vm['name'] == 'data-volume'), None)
        self.assertIsNotNone(data_mount)
        self.assertEqual(data_mount['mountPath'], '/data')
        self.assertFalse(data_mount['readOnly'])

        logs_mount = next(
            (vm for vm in volume_mounts if vm['name'] == 'logs-volume'), None)
        self.assertIsNotNone(logs_mount)
        self.assertEqual(logs_mount['mountPath'], '/logs')
        self.assertFalse(logs_mount['readOnly'])

        # Verify that both system and user volumes are present
        volumes = pod_spec['volumes']
        self.assertEqual(len(volumes), 3)  # 1 system + 2 user

        # Check system volumes are preserved
        dshm_volume = next((v for v in volumes if v['name'] == 'dshm'), None)
        self.assertIsNotNone(dshm_volume)
        self.assertIn('emptyDir', dshm_volume)
        self.assertEqual(dshm_volume['emptyDir']['medium'], 'Memory')

        # Check user volumes are added
        data_volume = next((v for v in volumes if v['name'] == 'data-volume'),
                           None)
        self.assertIsNotNone(data_volume)
        self.assertIn('persistentVolumeClaim', data_volume)
        self.assertEqual(data_volume['persistentVolumeClaim']['claimName'],
                         'data-pvc')

        logs_volume = next((v for v in volumes if v['name'] == 'logs-volume'),
                           None)
        self.assertIsNotNone(logs_volume)
        self.assertIn('persistentVolumeClaim', logs_volume)
        self.assertEqual(logs_volume['persistentVolumeClaim']['claimName'],
                         'logs-pvc')


class TestGKEDWSConfig(unittest.TestCase):
    """Test cases for gcp_utils.get_dws_config method."""

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_no_dws_config(self, mock_get_config):
        """Test when no DWS config is provided."""
        mock_get_config.return_value = {}
        enable_flex_start, enable_flex_start_queued_provisioning, max_run_duration = (
            gcp_utils.get_dws_config('test-context', None))

        self.assertFalse(enable_flex_start)
        self.assertFalse(enable_flex_start_queued_provisioning)
        self.assertIsNone(max_run_duration)

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_dws_not_enabled(self, mock_get_config):
        """Test when DWS is configured but not enabled."""
        mock_get_config.return_value = {'enabled': False}
        enable_flex_start, enable_flex_start_queued_provisioning, max_run_duration = (
            gcp_utils.get_dws_config('test-context', None))

        self.assertFalse(enable_flex_start)
        self.assertFalse(enable_flex_start_queued_provisioning)
        self.assertIsNone(max_run_duration)

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_dws_enabled_without_kueue(self, mock_get_config):
        """Test when DWS is enabled without Kueue queue name."""
        mock_get_config.return_value = {'enabled': True}
        enable_flex_start, enable_flex_start_queued_provisioning, max_run_duration = (
            gcp_utils.get_dws_config('test-context', None))

        self.assertTrue(enable_flex_start)
        self.assertFalse(enable_flex_start_queued_provisioning)
        self.assertIsNone(max_run_duration)

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_dws_enabled_with_kueue(self, mock_get_config):
        """Test when DWS is enabled with Kueue queue name."""
        mock_get_config.return_value = {'enabled': True}
        enable_flex_start, enable_flex_start_queued_provisioning, max_run_duration = (
            gcp_utils.get_dws_config('test-context', 'test-queue'))

        self.assertFalse(enable_flex_start)
        self.assertTrue(enable_flex_start_queued_provisioning)
        self.assertIsNone(max_run_duration)

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_dws_enabled_with_max_duration(self, mock_get_config):
        """Test when DWS is enabled with max run duration."""
        mock_get_config.return_value = {
            'enabled': True,
            'max_run_duration': '2h'
        }
        enable_flex_start, enable_flex_start_queued_provisioning, max_run_duration = (
            gcp_utils.get_dws_config('test-context', 'test-queue'))

        self.assertFalse(enable_flex_start)
        self.assertTrue(enable_flex_start_queued_provisioning)
        # 2h = 120 minutes = 7200 seconds
        self.assertEqual(max_run_duration, 7200)

    @patch('sky.skypilot_config.get_effective_region_config')
    def test_dws_with_cluster_overrides(self, mock_get_config):
        """Test DWS config with cluster overrides."""
        mock_get_config.return_value = {'enabled': False}
        cluster_overrides = {'dws': {'enabled': False}}
        enable_flex_start, enable_flex_start_queued_provisioning, max_run_duration = (
            gcp_utils.get_dws_config('test-context', None, cluster_overrides))

        self.assertFalse(enable_flex_start)
        self.assertFalse(enable_flex_start_queued_provisioning)
        self.assertIsNone(max_run_duration)
        # Verify the override_configs parameter was passed
        mock_get_config.assert_called_once_with(
            cloud='kubernetes',
            region='test-context',
            keys=('dws',),
            default_value={},
            override_configs=cluster_overrides)


class TestKubernetesVolumeNameValidation(unittest.TestCase):

    def test_valid_volume_names(self):
        valid_names = [
            'data',
            'data1',
            'data-1',
            'data-1.volume',
            'a-b.c-d',
            'a' * 10 + '.' + 'b' * 10,
        ]
        for name in valid_names:
            ok, reason = kubernetes.Kubernetes.is_volume_name_valid(name)
            self.assertTrue(ok, msg=f'{name} should be valid, got: {reason}')

    def test_invalid_due_to_length(self):
        too_long = 'a' * 254  # > 63, the pod-label cap
        ok, reason = kubernetes.Kubernetes.is_volume_name_valid(too_long)
        self.assertFalse(ok)
        self.assertIn('maximum length', reason or '')

    def test_invalid_characters(self):
        # Uppercase and underscore are invalid
        for name in ['Data', 'data_volume', 'data@vol', 'data+vol']:
            ok, _ = kubernetes.Kubernetes.is_volume_name_valid(name)
            self.assertFalse(ok, msg=f'{name} should be invalid')

    def test_invalid_start_or_end(self):
        for name in ['-data', 'data-', '.data', 'data.']:
            ok, _ = kubernetes.Kubernetes.is_volume_name_valid(name)
            self.assertFalse(ok, msg=f'{name} should be invalid')

    def test_invalid_double_dot(self):
        ok, _ = kubernetes.Kubernetes.is_volume_name_valid('a..b')
        self.assertFalse(ok)

    def test_empty_string_invalid(self):
        ok, _ = kubernetes.Kubernetes.is_volume_name_valid('')
        self.assertFalse(ok)


class TestCloudFlare403ErrorDetection(unittest.TestCase):
    """Test cases for CloudFlare 403 error detection and retry."""

    def test_cloudflare_403_with_cf_ray_header(self):
        """Test that 403 with CF-RAY header is detected as CloudFlare error."""
        mock_exception = mock.Mock()
        mock_exception.status = 403
        mock_exception.headers = {
            'Date': 'Wed, 08 Oct 2025 19:26:17 GMT',
            'CF-RAY': '98b8076cfae4058d-IAD',
            'Server': 'cloudflare'
        }

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_exception)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_exception)

        self.assertTrue(result)

    def test_cloudflare_403_with_server_cloudflare(self):
        """Test that 403 with Server: cloudflare header is detected."""
        mock_exception = mock.Mock()
        mock_exception.status = 403
        mock_exception.headers = {
            'Date': 'Wed, 08 Oct 2025 19:26:17 GMT',
            'Server': 'cloudflare',
            'Content-Length': '0'
        }

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_exception)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_exception)

        self.assertTrue(result)

    def test_real_rbac_403_not_cloudflare(self):
        """Test that real RBAC 403 without CloudFlare headers is NOT detected."""
        mock_exception = mock.Mock()
        mock_exception.status = 403
        mock_exception.headers = {
            'Date': 'Wed, 08 Oct 2025 19:26:17 GMT',
            'Content-Type': 'application/json'
        }

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_exception)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_exception)

        self.assertFalse(result)

    def test_other_status_codes_not_checked(self):
        """Test that non-403 status codes return False (only 403 is checked)."""
        # Test 401
        mock_401 = mock.Mock()
        mock_401.status = 401
        mock_401.headers = {'CF-RAY': '12345-IAD', 'Server': 'cloudflare'}

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_401)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_401)
            self.assertFalse(result)

        # Test 404
        mock_404 = mock.Mock()
        mock_404.status = 404
        mock_404.headers = {'CF-RAY': '12345-IAD', 'Server': 'cloudflare'}

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_404)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_404)
            self.assertFalse(result)

        # Test 429
        mock_429 = mock.Mock()
        mock_429.status = 429
        mock_429.headers = {'CF-RAY': '12345-IAD', 'Server': 'cloudflare'}

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_429)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_429)
            self.assertFalse(result)

    def test_no_headers_not_detected(self):
        """Test that 403 without headers is not detected as CloudFlare."""
        mock_exception = mock.Mock()
        mock_exception.status = 403
        # Simulate hasattr returning False
        del mock_exception.headers

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_exception)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_exception)

        self.assertFalse(result)

    def test_case_insensitive_header_matching(self):
        """Test that header matching is case-insensitive."""
        mock_exception = mock.Mock()
        mock_exception.status = 403
        mock_exception.headers = {
            'cf-ray': '12345-IAD',  # lowercase
            'server': 'CloudFlare'  # mixed case
        }

        with patch('sky.adaptors.kubernetes.api_exception',
                   return_value=type(mock_exception)):
            result = kubernetes_utils._is_cloudflare_403_error(mock_exception)

        self.assertTrue(result)

    def test_check_nvidia_runtime_class_retries_on_cloudflare_403(self):
        """Test that check_nvidia_runtime_class retries on CloudFlare 403.

        Simulates CloudFlare proxy returning transient 403 on first
        call, then succeeding on retry.
        """

        # Create a CloudFlare 403 exception class
        class CloudFlare403Exception(Exception):

            def __init__(self):
                self.status = 403
                self.headers = {
                    'Date': 'Wed, 08 Oct 2025 19:26:17 GMT',
                    'CF-RAY': '98b8076cfae4058d-IAD',
                    'Server': 'cloudflare',
                    'Content-Length': '0'
                }
                super().__init__('Forbidden')

        # Successful response
        mock_runtime_class = mock.Mock()
        mock_runtime_class.metadata.name = 'nvidia'
        successful_response = mock.Mock()
        successful_response.items = [mock_runtime_class]

        call_count = {'count': 0}

        def mock_list_runtime_class():
            call_count['count'] += 1
            if call_count['count'] == 1:
                raise CloudFlare403Exception()
            else:
                return successful_response

        mock_node_api = mock.Mock()
        mock_node_api.list_runtime_class = mock_list_runtime_class

        with patch('sky.adaptors.kubernetes.node_api',
                   return_value=mock_node_api), \
             patch('sky.adaptors.kubernetes.api_exception', return_value=CloudFlare403Exception), \
             patch('time.sleep'):

            result = kubernetes_utils.check_nvidia_runtime_class(
                context='test-context')

            self.assertTrue(result)
            self.assertEqual(call_count['count'], 2)

    def test_check_nvidia_runtime_class_fails_on_real_rbac_403(self):
        """Test that real RBAC 403 errors fail immediately without retry."""

        # Real RBAC 403 (no CloudFlare headers)
        class RBACApiException(Exception):

            def __init__(self):
                self.status = 403
                self.headers = {
                    'Date': 'Wed, 08 Oct 2025 19:26:17 GMT',
                    'Content-Type': 'application/json'
                }
                super().__init__('Forbidden: User does not have permission')

        call_count = {'count': 0}

        def mock_list_runtime_class():
            call_count['count'] += 1
            raise RBACApiException()

        mock_node_api = mock.Mock()
        mock_node_api.list_runtime_class = mock_list_runtime_class

        from sky import exceptions as sky_exceptions

        with patch('sky.adaptors.kubernetes.node_api',
                   return_value=mock_node_api), \
             patch('sky.adaptors.kubernetes.api_exception', return_value=RBACApiException):

            with self.assertRaises(sky_exceptions.KubeAPIUnreachableError):
                kubernetes_utils.check_nvidia_runtime_class(
                    context='test-context')

            self.assertEqual(call_count['count'], 1)


class TestKubernetesUnsupportedFeaturesForResources(unittest.TestCase):
    """Test cases for Kubernetes._unsupported_features_for_resources method."""

    def setUp(self):
        """Set up test fixtures."""
        # Clear any cached results
        kubernetes.Kubernetes.logged_unreachable_contexts.clear()

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.get_spot_label')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_basic_unsupported_features(self, mock_detect_network_type,
                                        mock_get_spot_label,
                                        mock_existing_allowed_contexts):
        """Test basic unsupported features without spot or network tier support."""
        mock_existing_allowed_contexts.return_value = ['test-context']
        mock_get_spot_label.return_value = (None, None)  # No spot support
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        resources = mock.MagicMock()
        resources.region = None
        resources.network_tier = None

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources)

        # Should have basic unsupported features
        self.assertIn(clouds.CloudImplementationFeatures.STOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.AUTOSTOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.SPOT_INSTANCE, result)
        self.assertIn(clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                      result)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.get_spot_label')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_spot_instance_supported(self, mock_detect_network_type,
                                     mock_get_spot_label,
                                     mock_existing_allowed_contexts):
        """Test when spot instances are supported."""
        mock_existing_allowed_contexts.return_value = ['test-context']
        mock_get_spot_label.return_value = ('spot-label-key',
                                            'spot-label-value')
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        resources = mock.MagicMock()
        resources.region = 'test-context'
        resources.network_tier = None

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources, region='test-context')

        # Spot instance should not be in unsupported features
        self.assertNotIn(clouds.CloudImplementationFeatures.SPOT_INSTANCE,
                         result)
        # Other features should still be unsupported
        self.assertIn(clouds.CloudImplementationFeatures.STOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.AUTOSTOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                      result)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.get_spot_label')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_custom_network_tier_supported(self, mock_detect_network_type,
                                           mock_get_spot_label,
                                           mock_existing_allowed_contexts):
        """Test when custom network tier is supported."""
        mock_existing_allowed_contexts.return_value = ['test-context']
        mock_get_spot_label.return_value = (None, None)
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NEBIUS, None)

        resources = mock.MagicMock()
        resources.region = 'test-context'
        resources.network_tier = resources_utils.NetworkTier.BEST

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources, region='test-context')

        # Custom network tier should not be in unsupported features
        self.assertNotIn(clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                         result)
        # Other features should still be unsupported
        self.assertIn(clouds.CloudImplementationFeatures.STOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.AUTOSTOP, result)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.get_spot_label')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_both_spot_and_network_tier_supported(
            self, mock_detect_network_type, mock_get_spot_label,
            mock_existing_allowed_contexts):
        """Test when both spot and custom network tier are supported."""
        mock_existing_allowed_contexts.return_value = ['test-context']
        mock_get_spot_label.return_value = ('spot-label-key',
                                            'spot-label-value')
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            })

        resources = mock.MagicMock()
        resources.region = 'test-context'
        resources.network_tier = resources_utils.NetworkTier.BEST

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources, region='test-context')

        # Both should not be in unsupported features
        self.assertNotIn(clouds.CloudImplementationFeatures.SPOT_INSTANCE,
                         result)
        self.assertNotIn(clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                         result)
        # Other features should still be unsupported
        self.assertIn(clouds.CloudImplementationFeatures.STOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.AUTOSTOP, result)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.get_spot_label')
    def test_api_unreachable(self, mock_get_spot_label,
                             mock_existing_allowed_contexts):
        """Test when Kubernetes API is unreachable."""
        mock_existing_allowed_contexts.return_value = ['test-context']
        from sky import exceptions as sky_exceptions
        mock_get_spot_label.side_effect = (
            sky_exceptions.KubeAPIUnreachableError('API unreachable'))

        resources = mock.MagicMock()
        resources.region = 'test-context'
        resources.network_tier = None

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources, region='test-context')

        self.assertIn(clouds.CloudImplementationFeatures.STOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.AUTOSTOP, result)
        # Unknown, not unsupported: the node-fit check reports the context
        # as unreachable instead.
        self.assertNotIn(clouds.CloudImplementationFeatures.SPOT_INSTANCE,
                         result)
        self.assertNotIn(clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                         result)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.get_spot_label')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_multiple_contexts(self, mock_detect_network_type,
                               mock_get_spot_label,
                               mock_existing_allowed_contexts):
        """Test with multiple contexts."""
        mock_existing_allowed_contexts.return_value = ['context1', 'context2']

        # First context supports spot, second doesn't
        def spot_label_side_effect(context):
            if context == 'context1':
                return ('spot-key', 'spot-value')
            return (None, None)

        mock_get_spot_label.side_effect = spot_label_side_effect

        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        mock_detect_network_type.return_value = (
            KubernetesHighPerformanceNetworkType.NONE, None)

        resources = mock.MagicMock()
        resources.region = None
        resources.network_tier = None

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources)

        # If any context supports spot, it should not be in unsupported
        self.assertNotIn(clouds.CloudImplementationFeatures.SPOT_INSTANCE,
                         result)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    def test_no_contexts_available(self, mock_existing_allowed_contexts):
        """Test when no contexts are available."""
        mock_existing_allowed_contexts.return_value = []

        resources = mock.MagicMock()
        resources.region = None
        resources.network_tier = None

        from sky import clouds
        result = kubernetes.Kubernetes._unsupported_features_for_resources(
            resources)

        # Should return base unsupported features
        self.assertIn(clouds.CloudImplementationFeatures.STOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.AUTOSTOP, result)
        self.assertIn(clouds.CloudImplementationFeatures.SPOT_INSTANCE, result)
        self.assertIn(clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                      result)


def _raise_unreachable(cause: Exception):
    """Raises KubeAPIUnreachableError from `cause`, as _retry_on_error does."""
    try:
        raise cause
    except Exception as e:  # pylint: disable=broad-except
        raise sky_exceptions.KubeAPIUnreachableError(str(e)) from e


def _timed_out() -> Exception:
    return kubernetes_adaptor.max_retry_error()(None, '/api/v1/nodes')


class TestKubernetesRegionsWithOffering(unittest.TestCase):
    """Test cases for Kubernetes.regions_with_offering method."""

    def setUp(self):
        """Set up test fixtures."""
        kubernetes.Kubernetes.logged_unreachable_contexts.clear()

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    def test_no_instance_type_returns_all_regions(
            self, mock_existing_allowed_contexts):
        """Test that when instance_type is None, all regions are returned."""
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type=None,
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        self.assertEqual(len(regions), 3)
        region_names = [r.name for r in regions]
        self.assertIn('ctx1', region_names)
        self.assertIn('ctx2', region_names)
        self.assertIn('ctx3', region_names)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    def test_filter_by_region(self, mock_existing_allowed_contexts):
        """Test filtering by specific region."""
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type=None,
            accelerators=None,
            use_spot=False,
            region='ctx2',
            zone=None,
            resources=None)

        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0].name, 'ctx2')

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.clouds.kubernetes.Kubernetes.check_features_are_supported')
    def test_filter_by_required_features(self, mock_check_features,
                                         mock_existing_allowed_contexts):
        """Test filtering by resources' required features."""
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2', 'ctx3']

        # ctx1 and ctx3 support features, ctx2 doesn't
        def check_features_side_effect(resources, features, region):
            if region == 'ctx2':
                from sky import exceptions as sky_exceptions
                raise sky_exceptions.NotSupportedError('Not supported')

        mock_check_features.side_effect = check_features_side_effect

        resources = mock.MagicMock()
        resources.image_id = None
        resources.get_required_cloud_features.return_value = {}

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type=None,
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=resources)

        self.assertEqual(len(regions), 2)
        region_names = [r.name for r in regions]
        self.assertIn('ctx1', region_names)
        self.assertIn('ctx3', region_names)
        self.assertNotIn('ctx2', region_names)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_instance_fits_in_cluster(self, mock_check_instance_fits,
                                      mock_existing_allowed_contexts):
        """Test when instance type fits in the cluster."""
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2']
        mock_check_instance_fits.return_value = (True, None)

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='4CPU--8GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        self.assertEqual(len(regions), 2)
        self.assertEqual(mock_check_instance_fits.call_count, 2)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_instance_does_not_fit_no_autoscaler(
            self, mock_check_instance_fits, mock_existing_allowed_contexts):
        """Test when instance doesn't fit and no autoscaler configured."""
        mock_existing_allowed_contexts.return_value = ['ctx1']
        mock_check_instance_fits.return_value = (False, 'Not enough resources')

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='8CPU--16GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        # Should return empty list since instance doesn't fit
        self.assertEqual(len(regions), 0)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_instance_does_not_fit_with_autoscaler_can_create(
            self, mock_get_autoscaler, mock_get_config,
            mock_check_instance_fits, mock_existing_allowed_contexts):
        """Test instance doesn't fit but autoscaler can create it."""
        mock_existing_allowed_contexts.return_value = ['ctx1']
        mock_check_instance_fits.return_value = (False, 'Not enough resources')
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.Mock()
        mock_autoscaler.can_query_backend = True
        mock_autoscaler.can_create_new_instance_of_type.return_value = True
        mock_get_autoscaler.return_value = mock_autoscaler

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='8CPU--16GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        # Should return the region since autoscaler can create it
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0].name, 'ctx1')

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    @patch('sky.provision.kubernetes.utils.is_unserved_request')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_unserved_fraction_skips_autoscaler(self, mock_get_autoscaler,
                                                mock_get_config,
                                                mock_is_unserved_request,
                                                mock_check_instance_fits,
                                                mock_existing_allowed_contexts):
        """A fraction no listed part serves is not left to the autoscaler."""
        mock_existing_allowed_contexts.return_value = ['ctx1']
        mock_check_instance_fits.return_value = (False, 'No part found')
        mock_is_unserved_request.return_value = True
        mock_get_config.return_value = 'gke'
        mock_autoscaler = mock.Mock()
        mock_autoscaler.can_query_backend = True
        mock_autoscaler.can_create_new_instance_of_type.return_value = True
        mock_get_autoscaler.return_value = mock_autoscaler

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type=kubernetes_utils.KubernetesInstanceType(
                4, 16, 0.25, 'H100').name,
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        self.assertEqual(regions, [])
        mock_is_unserved_request.assert_called_once_with('ctx1', 'H100', 0.25)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_unsupported_autoscaler_type(self, mock_get_autoscaler,
                                         mock_get_config,
                                         mock_check_instance_fits,
                                         mock_existing_allowed_contexts):
        """Test with autoscaler type that can't query backend."""
        mock_existing_allowed_contexts.return_value = ['ctx1']
        mock_check_instance_fits.return_value = (False, 'Not enough resources')
        # Use a valid autoscaler type (generic kubernetes)
        mock_get_config.return_value = 'generic'

        mock_autoscaler = mock.Mock()
        mock_autoscaler.can_query_backend = False
        mock_get_autoscaler.return_value = mock_autoscaler

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='8CPU--16GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        # Should return the region (rely on autoscaler without checks)
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0].name, 'ctx1')

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_api_unreachable_context_excluded(self, mock_check_instance_fits,
                                              mock_existing_allowed_contexts):
        """Test that unreachable contexts are excluded."""
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2']

        def check_instance_side_effect(context,
                                       instance_type,
                                       ephemeral_storage_gb=None):
            if context == 'ctx1':
                from sky import exceptions as sky_exceptions
                raise sky_exceptions.KubeAPIUnreachableError('API unreachable')
            return (True, None)

        mock_check_instance_fits.side_effect = check_instance_side_effect

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='4CPU--8GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        # Only ctx2 should be returned
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0].name, 'ctx2')

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_autoscaler_cannot_create_instance(self, mock_get_autoscaler,
                                               mock_get_config,
                                               mock_check_instance_fits,
                                               mock_existing_allowed_contexts):
        """Test when autoscaler exists but cannot create instance type."""
        mock_existing_allowed_contexts.return_value = ['ctx1']
        mock_check_instance_fits.return_value = (False, 'Not enough resources')
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.Mock()
        mock_autoscaler.can_query_backend = True
        mock_autoscaler.can_create_new_instance_of_type.return_value = False
        mock_get_autoscaler.return_value = mock_autoscaler

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='8CPU--16GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        # Should return empty list
        self.assertEqual(len(regions), 0)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.clouds.kubernetes.Kubernetes.check_features_are_supported')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_complex_scenario_with_multiple_filters(
            self, mock_check_instance_fits, mock_check_features,
            mock_existing_allowed_contexts):
        """Test complex scenario with multiple filtering conditions."""
        mock_existing_allowed_contexts.return_value = [
            'ctx1', 'ctx2', 'ctx3', 'ctx4'
        ]

        # ctx2 doesn't support required features
        def check_features_side_effect(resources, features, region):
            if region == 'ctx2':
                from sky import exceptions as sky_exceptions
                raise sky_exceptions.NotSupportedError('Not supported')

        mock_check_features.side_effect = check_features_side_effect

        # ctx3 doesn't have enough resources
        def check_instance_side_effect(context,
                                       instance_type,
                                       ephemeral_storage_gb=None):
            if context == 'ctx3':
                return (False, 'Not enough resources')
            return (True, None)

        mock_check_instance_fits.side_effect = check_instance_side_effect

        resources = mock.MagicMock()
        resources.image_id = None
        resources.get_required_cloud_features.return_value = {}

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='4CPU--8GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=resources)

        # Only ctx1 and ctx4 should be returned
        self.assertEqual(len(regions), 2)
        region_names = [r.name for r in regions]
        self.assertIn('ctx1', region_names)
        self.assertIn('ctx4', region_names)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    def test_no_contexts_available(self, mock_existing_allowed_contexts):
        """Test when no contexts are available."""
        mock_existing_allowed_contexts.return_value = []

        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='4CPU--8GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None)

        self.assertEqual(len(regions), 0)

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_unreachable_context_reported(self, mock_check_instance_fits,
                                          mock_existing_allowed_contexts):
        """An unreachable context is reported, apart from one that is full."""
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2']

        def check_instance_side_effect(context,
                                       instance_type,
                                       ephemeral_storage_gb=None):
            del instance_type, ephemeral_storage_gb
            if context == 'ctx1':
                _raise_unreachable(_timed_out())
            return (False, 'Not enough resources')

        mock_check_instance_fits.side_effect = check_instance_side_effect

        unreachable_errors = []
        regions = kubernetes.Kubernetes.regions_with_offering(
            instance_type='4CPU--8GB',
            accelerators=None,
            use_spot=False,
            region=None,
            zone=None,
            resources=None,
            unreachable_errors=unreachable_errors)

        self.assertEqual(regions, [])
        self.assertEqual(len(unreachable_errors), 1)
        self.assertIsInstance(unreachable_errors[0],
                              sky_exceptions.KubeAPIUnreachableError)
        self.assertIn("'ctx1' is unreachable", str(unreachable_errors[0]))

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_non_transient_failure_not_reported(self, mock_check_instance_fits,
                                                mock_existing_allowed_contexts):
        """A context that fails for a reason a retry won't fix is dropped."""
        mock_existing_allowed_contexts.return_value = ['ctx1']
        for cause in [
                k8s_client.rest.ApiException(status=403),
                k8s_client.rest.ApiException(status=404),
                kubernetes_adaptor.config_exception()('invalid kubeconfig'),
        ]:
            with self.subTest(cause=repr(cause)):
                mock_check_instance_fits.side_effect = (
                    lambda *args, cause=cause, **kwargs: _raise_unreachable(
                        cause))

                unreachable_errors = []
                regions = kubernetes.Kubernetes.regions_with_offering(
                    instance_type='4CPU--8GB',
                    accelerators=None,
                    use_spot=False,
                    region=None,
                    zone=None,
                    resources=None,
                    unreachable_errors=unreachable_errors)

                self.assertEqual(regions, [])
                self.assertEqual(unreachable_errors, [])

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.clouds.kubernetes.Kubernetes.check_features_are_supported')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_feasible_resources_carry_unreachable_errors(
            self, mock_check_instance_fits, mock_check_features,
            mock_existing_allowed_contexts):
        """No feasible resources, with the reason that the context is down."""
        del mock_check_features
        mock_existing_allowed_contexts.return_value = ['ctx1']
        mock_check_instance_fits.side_effect = (
            lambda *args, **kwargs: _raise_unreachable(_timed_out()))

        resources = mock.MagicMock()
        resources.image_id = None
        resources.instance_type = '4CPU--8GB'
        resources.region = 'ctx1'
        resources.disk_tier = None
        resources.get_required_cloud_features.return_value = set()

        feasible = kubernetes.Kubernetes()._get_feasible_launchable_resources(
            resources)

        self.assertEqual(feasible.resources_list, [])
        self.assertEqual(len(feasible.unreachable_errors), 1)
        self.assertIn("'ctx1' is unreachable",
                      str(feasible.unreachable_errors[0]))

    @patch('sky.clouds.kubernetes.Kubernetes.existing_allowed_contexts')
    @patch('sky.clouds.kubernetes.Kubernetes.check_features_are_supported')
    @patch('sky.provision.kubernetes.utils.check_instance_fits')
    def test_feasible_resources_keep_unreachable_errors_on_a_fit(
            self, mock_check_instance_fits, mock_check_features,
            mock_existing_allowed_contexts):
        """A context that fits does not drop another one that is down: if the
        fitting one is blocked later, the other may still fit."""
        del mock_check_features
        mock_existing_allowed_contexts.return_value = ['ctx1', 'ctx2']

        def check_instance_fits(context, *args, **kwargs):
            del args, kwargs
            if context == 'ctx2':
                _raise_unreachable(_timed_out())
            return True, None

        mock_check_instance_fits.side_effect = check_instance_fits

        # An image map without ctx2 cannot launch there, so its outage is
        # no reason to wait; one that names ctx2 or has a default can. One
        # naming neither context fits nowhere.
        cases = [(None, 1, 1), ({
            'ctx1': 'docker:a'
        }, 1, 0), ({
            'ctx1': 'docker:a',
            'ctx2': 'docker:a'
        }, 1, 1), ({
            None: 'docker:a'
        }, 1, 1), ({
            'ctx3': 'docker:a'
        }, 0, 0)]
        for instance_type in ['4CPU--8GB', None]:
            for image_id, num_fits, num_unreachable in cases:
                with self.subTest(instance_type=instance_type,
                                  image_id=image_id):
                    resources = mock.MagicMock()
                    resources.instance_type = instance_type
                    resources.accelerators = None
                    resources.cpus = '4'
                    resources.memory = '8'
                    resources.region = None
                    resources.zone = None
                    resources.disk_tier = None
                    resources.use_spot = False
                    resources.image_id = image_id
                    resources.get_required_cloud_features.return_value = set()

                    feasible = (kubernetes.Kubernetes().
                                _get_feasible_launchable_resources(resources))

                    self.assertEqual(len(feasible.resources_list), num_fits)
                    self.assertEqual(len(feasible.unreachable_errors),
                                     num_unreachable)
                    if num_unreachable:
                        self.assertIn("'ctx2' is unreachable",
                                      str(feasible.unreachable_errors[0]))


class TestKubernetesDetectNetworkType(unittest.TestCase):
    """Test cases for Kubernetes._detect_network_type method."""

    def _create_mock_node(self, labels=None):
        """Helper to create a mock Kubernetes node with labels."""
        mock_node = mock.MagicMock()
        mock_node.metadata.labels = labels or {}
        return mock_node

    def test_network_tier_none_returns_none(self):
        """Test that when network_tier is None, returns NONE type."""
        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context', network_tier=None)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    def test_network_tier_not_best_returns_none(self):
        """Test that when network_tier is not BEST, returns NONE type."""
        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.STANDARD)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_nebius_cluster_detection(self, mock_get_nodes):
        """Test detection of Nebius clusters via node labels."""
        mock_node = self._create_mock_node({
            'nebius.com/gpu-model': 'h100',
            'kubernetes.io/hostname': 'node-1'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NEBIUS,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_coreweave_cluster_detection(self, mock_get_nodes):
        """Test detection of CoreWeave clusters via node labels."""
        mock_node = self._create_mock_node({
            'ib.coreweave.cloud/enabled': 'true',
            'kubernetes.io/hostname': 'node-1'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.COREWEAVE,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_together_cluster_detection(self, mock_get_nodes):
        """Test detection of Together AI clusters via node labels."""
        mock_node = self._create_mock_node({
            'node-role.together.ai/gpu': 'true',
            'kubernetes.io/hostname': 'node-1'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        # No node advertises an InfiniBand resource: keep the SR-IOV request.
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.TOGETHER, {
                'ib_resource_key': 'nvidia.com/rdma_ib'
            }))

    def _create_together_node(self, allocatable):
        mock_node = self._create_mock_node(
            {'node-role.together.ai/gpu': 'true'})
        mock_node.status.allocatable = allocatable
        return mock_node

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_together_sriov_ib_resource(self, mock_get_nodes):
        """Together nodes on the SR-IOV device plugin: nvidia.com/rdma_ib."""
        mock_get_nodes.return_value = [
            self._create_together_node({
                'nvidia.com/gpu': '8',
                'nvidia.com/rdma_ib': '8'
            })
        ]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.TOGETHER, {
                'ib_resource_key': 'nvidia.com/rdma_ib'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_together_shared_ib_resource(self, mock_get_nodes):
        """Together nodes on the RDMA shared device plugin: rdma/infiniband.

        The label match can land on a CPU node first; the resource is still
        read off the GPU node that advertises it.
        """
        mock_get_nodes.return_value = [
            self._create_together_node({'cpu': '32'}),
            self._create_together_node({
                'nvidia.com/gpu': '8',
                'rdma/infiniband': '63'
            }),
        ]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.TOGETHER, {
                'ib_resource_key': 'rdma/infiniband'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_together_both_ib_resources_prefers_sriov(self, mock_get_nodes):
        """When both resources exist, keep the existing SR-IOV request."""
        mock_get_nodes.return_value = [
            self._create_together_node({'rdma/infiniband': '63'}),
            self._create_together_node({'nvidia.com/rdma_ib': '8'}),
        ]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.TOGETHER, {
                'ib_resource_key': 'nvidia.com/rdma_ib'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_oci_oke_rdma_detection(self, mock_get_nodes):
        """Test detection of OCI OKE bare-metal GPU nodes via rdma.* labels."""
        mock_node = self._create_mock_node({
            'oci.oraclecloud.com/rdma.cluster_id': 'rpqe7pvxukq',
            'oci.oraclecloud.com/rdma.host_id': 'pniggyfeimq',
            'oci.oraclecloud.com/host.id': '3699d047506',
            'node.kubernetes.io/instance-type': 'BM.GPU.B200.8',
            'kubernetes.io/hostname': 'node-1',
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.OCI_ROCE,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_oci_oke_without_rdma_labels_not_detected(self, mock_get_nodes):
        """OCI nodes that only carry non-`rdma.*` `oci.oraclecloud.com/`
        labels (e.g. regular VMs, non-cluster-network pools) must NOT
        match — guards against the prefix being too broad."""
        mock_node = self._create_mock_node({
            'oci.oraclecloud.com/compartment.id': 'aaaa',
            'oci.oraclecloud.com/fault-domain': 'FAULT-DOMAIN-1',
            'oci.oraclecloud.com/host.id': '3699d047506',
            'node.kubernetes.io/instance-type': 'VM.GPU.A10.1',
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_a3_highgpu_detection(self, mock_get_nodes):
        """Test detection of GKE A3 highgpu instance type."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a3',
            'node.kubernetes.io/instance-type': 'a3-highgpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-h100-80gb'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_a3_edgegpu_detection(self, mock_get_nodes):
        """Test detection of GKE A3 edgegpu instance type."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a3',
            'node.kubernetes.io/instance-type': 'a3-edgegpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-h100-80gb'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-edgegpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_a3_megagpu_detection(self, mock_get_nodes):
        """Test detection of GKE A3 megagpu instance type (TCPXO)."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a3',
            'node.kubernetes.io/instance-type': 'a3-megagpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-h100-80gb'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPXO, {
                'instance_type': 'a3-megagpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_a4_highgpu_detection(self, mock_get_nodes):
        """Test detection of GKE A4 highgpu instance type (GPUDirect RDMA)."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a4',
            'node.kubernetes.io/instance-type': 'a4-highgpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-b200'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(result,
                         (kubernetes_utils.KubernetesHighPerformanceNetworkType.
                          GCP_GPUDIRECT_RDMA, {
                              'instance_type': 'a4-highgpu-8g'
                          }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_a3_ultragpu_detection(self, mock_get_nodes):
        """Test detection of GKE A3 ultragpu instance type (GPUDirect RDMA)."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a3',
            'node.kubernetes.io/instance-type': 'a3-ultragpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-h200'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(result,
                         (kubernetes_utils.KubernetesHighPerformanceNetworkType.
                          GCP_GPUDIRECT_RDMA, {
                              'instance_type': 'a3-ultragpu-8g'
                          }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_a4_generic_fallback(self, mock_get_nodes):
        """Test generic A4 machine family detection as fallback."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a4',
            'node.kubernetes.io/instance-type': 'a4-unknown-type',
            'cloud.google.com/gke-accelerator': 'nvidia-b200'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(result,
                         (kubernetes_utils.KubernetesHighPerformanceNetworkType.
                          GCP_GPUDIRECT_RDMA, {
                              'instance_type': 'a4'
                          }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_tcpx_fallback_with_h100(self, mock_get_nodes):
        """Test TCPX fallback detection via GPU and instance type."""
        mock_node = self._create_mock_node({
            'node.kubernetes.io/instance-type': 'a3-highgpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-h100-80gb'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_tcpx_fallback_with_h200(self, mock_get_nodes):
        """Test TCPX fallback detection via H200 GPU."""
        mock_node = self._create_mock_node({
            'node.kubernetes.io/instance-type': 'a3-edgegpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-h200-141gb'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-edgegpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_gke_tcpx_fallback_with_b200(self, mock_get_nodes):
        """Test TCPX fallback detection via B200 GPU."""
        mock_node = self._create_mock_node({
            'node.kubernetes.io/instance-type': 'a3-highgpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-b200-180gb'
        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_no_high_perf_gpu_returns_none_from_node_loop(self, mock_get_nodes):
        """Test node with TCPX instance but no high-perf GPU doesn't match."""
        mock_node = self._create_mock_node({
            'node.kubernetes.io/instance-type': 'a3-highgpu-8g',
            'cloud.google.com/gke-accelerator': 'nvidia-t4'
        })
        mock_get_nodes.return_value = [mock_node]

        # This should not match the TCPX fallback, so continue to autoscaler check
        with patch('sky.skypilot_config.get_effective_region_config',
                   return_value=None):
            result = kubernetes.Kubernetes._detect_network_type(
                context='test-context',
                network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_node_without_labels_continues_iteration(self, mock_get_nodes):
        """Test that nodes without labels are skipped."""
        mock_node_no_labels = mock.MagicMock()
        mock_node_no_labels.metadata.labels = None

        mock_node_with_labels = self._create_mock_node(
            {'nebius.com/gpu-model': 'h100'})

        mock_get_nodes.return_value = [
            mock_node_no_labels, mock_node_with_labels
        ]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NEBIUS,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_kube_api_unreachable_falls_through(self, mock_get_nodes):
        """Test that KubeAPIUnreachableError is caught and continues."""
        from sky import exceptions
        mock_get_nodes.side_effect = exceptions.KubeAPIUnreachableError(
            'Cannot reach cluster')

        with patch('sky.skypilot_config.get_effective_region_config',
                   return_value=None):
            result = kubernetes.Kubernetes._detect_network_type(
                context='test-context',
                network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_autoscaler_non_gke_returns_none(self, mock_get_config,
                                             mock_get_nodes):
        """Test that non-GKE autoscaler returns NONE."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'karpenter'

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_a3_highgpu(self, mock_get_autoscaler,
                                       mock_get_config, mock_get_nodes):
        """Test GKE autoscaler with a3-highgpu-8g machine type."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        mock_autoscaler.get_available_machine_types.return_value = [
            'n1-standard-4', 'a3-highgpu-8g', 'n2-standard-8'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_a3_edgegpu(self, mock_get_autoscaler,
                                       mock_get_config, mock_get_nodes):
        """Test GKE autoscaler with a3-edgegpu-8g machine type."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        mock_autoscaler.get_available_machine_types.return_value = [
            'n1-standard-4', 'a3-edgegpu-8g'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-edgegpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_a3_megagpu(self, mock_get_autoscaler,
                                       mock_get_config, mock_get_nodes):
        """Test GKE autoscaler with a3-megagpu-8g machine type."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        mock_autoscaler.get_available_machine_types.return_value = [
            'n1-standard-4', 'a3-megagpu-8g'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPXO, {
                'instance_type': 'a3-megagpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_a4_highgpu(self, mock_get_autoscaler,
                                       mock_get_config, mock_get_nodes):
        """Test GKE autoscaler with a4-highgpu-8g machine type."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        mock_autoscaler.get_available_machine_types.return_value = [
            'n1-standard-4', 'a4-highgpu-8g'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(result,
                         (kubernetes_utils.KubernetesHighPerformanceNetworkType.
                          GCP_GPUDIRECT_RDMA, {
                              'instance_type': 'a4-highgpu-8g'
                          }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_a3_ultragpu(self, mock_get_autoscaler,
                                        mock_get_config, mock_get_nodes):
        """Test GKE autoscaler with a3-ultragpu-8g machine type."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        mock_autoscaler.get_available_machine_types.return_value = [
            'n1-standard-4', 'a3-ultragpu-8g'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(result,
                         (kubernetes_utils.KubernetesHighPerformanceNetworkType.
                          GCP_GPUDIRECT_RDMA, {
                              'instance_type': 'a3-ultragpu-8g'
                          }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_no_high_perf_types(self, mock_get_autoscaler,
                                               mock_get_config, mock_get_nodes):
        """Test GKE autoscaler without high-performance machine types."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        mock_autoscaler.get_available_machine_types.return_value = [
            'n1-standard-4', 'n2-standard-8'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    def test_autoscaler_none_returns_none(self, mock_get_config,
                                          mock_get_nodes):
        """Test that None autoscaler config returns NONE."""
        mock_get_nodes.return_value = []
        mock_get_config.return_value = None

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_empty_node_list_falls_through_to_autoscaler(self, mock_get_nodes):
        """Test that empty node list falls through to autoscaler check."""
        mock_get_nodes.return_value = []

        with patch('sky.skypilot_config.get_effective_region_config',
                   return_value=None):
            result = kubernetes.Kubernetes._detect_network_type(
                context='test-context',
                network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_a3_without_specific_instance_no_fallback(self, mock_get_nodes):
        """Test A3 machine family without specific instance type doesn't match A4 fallback."""
        mock_node = self._create_mock_node({
            'cloud.google.com/machine-family': 'a3',
            'node.kubernetes.io/instance-type': 'a3-some-other-type',
            'cloud.google.com/gke-accelerator': 'nvidia-v100'
        })
        mock_get_nodes.return_value = [mock_node]

        with patch('sky.skypilot_config.get_effective_region_config',
                   return_value=None):
            result = kubernetes.Kubernetes._detect_network_type(
                context='test-context',
                network_tier=resources_utils.NetworkTier.BEST)

        # A3 family without specific instance type and without high-perf GPU
        # should fall through to NONE
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.provision.kubernetes.utils.get_autoscaler')
    def test_gke_autoscaler_priority_order(self, mock_get_autoscaler,
                                           mock_get_config, mock_get_nodes):
        """Test that autoscaler checks machine types in priority order.

        When multiple high-perf types available, a3-highgpu-8g should be
        returned first.
        """
        mock_get_nodes.return_value = []
        mock_get_config.return_value = 'gke'

        mock_autoscaler = mock.MagicMock()
        # Include multiple high-perf types, but a3-highgpu-8g should match first
        mock_autoscaler.get_available_machine_types.return_value = [
            'a3-ultragpu-8g', 'a4-highgpu-8g', 'a3-megagpu-8g', 'a3-edgegpu-8g',
            'a3-highgpu-8g'
        ]
        mock_get_autoscaler.return_value = mock_autoscaler

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        # a3-highgpu-8g is checked first in the elif chain
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_multiple_nodes_first_match_wins(self, mock_get_nodes):
        """Test that first matching node determines the result."""
        nebius_node = self._create_mock_node({'nebius.com/gpu-model': 'h100'})
        coreweave_node = self._create_mock_node(
            {'ib.coreweave.cloud/enabled': 'true'})

        mock_get_nodes.return_value = [nebius_node, coreweave_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        # Nebius is detected first
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NEBIUS,
             None))

    def _create_mock_node_with_allocatable(self, labels=None, allocatable=None):
        """Helper to create a mock Kubernetes node with labels and allocatable resources."""
        mock_node = mock.MagicMock()
        mock_node.metadata.labels = labels or {}
        mock_node.status.allocatable = allocatable or {}
        return mock_node

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_basic(self, mock_get_nodes):
        """Test detection of AWS EKS clusters via node labels (without GPU params)."""
        mock_node = self._create_mock_node(
            {'k8s.io/cloud-provider-aws': 'true'})
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_via_topology_k8s_aws_label(self, mock_get_nodes):
        """Test detection of AWS EKS clusters via topology.k8s.aws label prefix."""
        mock_node = self._create_mock_node(
            {'topology.k8s.aws/zone-id': 'use1-az1'})
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_via_topology_ebs_csi_label(self, mock_get_nodes):
        """Test detection of AWS EKS clusters via topology.ebs.csi.aws.com label prefix."""
        mock_node = self._create_mock_node(
            {'topology.ebs.csi.aws.com/zone': 'us-east-1a'})
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_without_acc_params(self, mock_get_nodes):
        """Test AWS EFA detection returns early when GPU params are not specified."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={'k8s.io/cloud-provider-aws': 'true'},
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4'
            })
        mock_get_nodes.return_value = [mock_node]

        # Without k8s_acc_label_key, should return early without EFA count
        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_with_efa_resources(self, mock_get_nodes):
        """Test AWS EFA detection with EFA count calculation."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4'
            })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST,
            k8s_acc_label_key='nvidia.com/gpu.product',
            k8s_resource_key='nvidia.com/gpu',
            acc_count=8)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA, {
                'efa_count': 4
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_proportional_allocation(self, mock_get_nodes):
        """Test AWS EFA count is calculated proportionally to GPU request."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4'
            })
        mock_get_nodes.return_value = [mock_node]

        # Requesting 4 GPUs out of 8 should give 2 EFAs (4/8 * 4 = 2)
        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST,
            k8s_acc_label_key='nvidia.com/gpu.product',
            k8s_resource_key='nvidia.com/gpu',
            acc_count=4)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA, {
                'efa_count': 2
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_minimum_one_efa(self, mock_get_nodes):
        """Test AWS EFA count is at least 1 when EFA is available."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4'
            })
        mock_get_nodes.return_value = [mock_node]

        # Requesting 1 GPU out of 8 should give at least 1 EFA (floor(1/8 * 4) = 0, but min is 1)
        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST,
            k8s_acc_label_key='nvidia.com/gpu.product',
            k8s_resource_key='nvidia.com/gpu',
            acc_count=1)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA, {
                'efa_count': 1
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_node_without_enough_gpus(self, mock_get_nodes):
        """Test AWS EFA detection skips nodes without enough GPUs."""
        # First node doesn't have enough GPUs
        mock_node1 = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={
                'nvidia.com/gpu': '4',
                'vpc.amazonaws.com/efa': '2'
            })
        # Second node has enough GPUs
        mock_node2 = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4'
            })
        mock_get_nodes.return_value = [mock_node1, mock_node2]

        # Requesting 8 GPUs - first node only has 4, should use second node
        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST,
            k8s_acc_label_key='nvidia.com/gpu.product',
            k8s_resource_key='nvidia.com/gpu',
            acc_count=8)

        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA, {
                'efa_count': 4
            }))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_node_without_efa_resource(self, mock_get_nodes):
        """Test AWS EFA detection when node doesn't have EFA resources."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={'nvidia.com/gpu': '8'
                         # No EFA resource
                        })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST,
            k8s_acc_label_key='nvidia.com/gpu.product',
            k8s_resource_key='nvidia.com/gpu',
            acc_count=8)

        # Should return AWS_EFA type but without efa_count metadata
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA,
             None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_node_without_gpu_label(self, mock_get_nodes):
        """Test AWS EFA detection skips nodes without the required GPU label."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                # Missing 'nvidia.com/gpu.product' label
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4'
            })
        mock_get_nodes.return_value = [mock_node]

        with patch('sky.skypilot_config.get_effective_region_config',
                   return_value=None):
            result = kubernetes.Kubernetes._detect_network_type(
                context='test-context',
                network_tier=resources_utils.NetworkTier.BEST,
                k8s_acc_label_key='nvidia.com/gpu.product',
                k8s_resource_key='nvidia.com/gpu',
                acc_count=8)

        # Node doesn't have the required GPU label, continues to next node
        # Since there's no matching node and no GKE autoscaler, returns NONE
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.NONE, None))

    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    def test_aws_efa_detection_zero_efa_available(self, mock_get_nodes):
        """Test AWS EFA detection when EFA count is zero."""
        mock_node = self._create_mock_node_with_allocatable(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3'
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '0'
            })
        mock_get_nodes.return_value = [mock_node]

        result = kubernetes.Kubernetes._detect_network_type(
            context='test-context',
            network_tier=resources_utils.NetworkTier.BEST,
            k8s_acc_label_key='nvidia.com/gpu.product',
            k8s_resource_key='nvidia.com/gpu',
            acc_count=8)

        # EFA count is 0, so AWS_EFA is still returned but without efa_count metadata
        self.assertEqual(
            result,
            (kubernetes_utils.KubernetesHighPerformanceNetworkType.AWS_EFA,
             None))


class TestKubernetesCheckSingleContextForwardsCloud(unittest.TestCase):
    """`_check_single_context` forwards the cloud key to `check_credentials`.

    Ensures `sky check` resolves the credential-probe namespace under
    the calling cloud's config key (``kubernetes`` vs ``ssh``) instead
    of always querying the kubeconfig context default.
    """

    @patch('sky.provision.kubernetes.utils.check_credentials')
    def test_forwards_kubernetes_cloud_key(self, mock_check_credentials):
        mock_check_credentials.return_value = (True, None)
        kubernetes.Kubernetes._check_single_context('some-ctx')
        mock_check_credentials.assert_called_once_with('some-ctx',
                                                       run_optional_checks=True,
                                                       cloud='kubernetes')


class TestKubernetesRemoteIdentityFnmatch(unittest.TestCase):
    """Test fnmatch pattern matching for K8s remote_identity dict.

    Tests exercise the matching logic from sky/clouds/kubernetes.py which
    uses fnmatch.fnmatchcase(context, str(pattern)) to resolve SA names.
    """

    def _match_remote_identity(self, remote_identity, context):
        """Reproduce the production matching logic from kubernetes.py:793."""
        import fnmatch as fnmatch_mod
        for pattern, sa_name in remote_identity.items():
            if fnmatch_mod.fnmatchcase(context, str(pattern)):
                return sa_name
        return None

    def test_exact_match(self):
        result = self._match_remote_identity(
            {
                'my-cluster': 'my-sa',
                'other-cluster': 'other-sa'
            }, 'my-cluster')
        self.assertEqual(result, 'my-sa')

    def test_glob_pattern(self):
        result = self._match_remote_identity(
            {
                '*-prod': 'prod-sa',
                '*-dev': 'dev-sa'
            }, 'eks-dev')
        self.assertEqual(result, 'dev-sa')

    def test_wildcard_fallback(self):
        result = self._match_remote_identity(
            {
                'special-cluster': 'special-sa',
                '*': 'default-sa'
            }, 'some-random-cluster')
        self.assertEqual(result, 'default-sa')

    def test_no_match_returns_none(self):
        result = self._match_remote_identity(
            {
                'prod-*': 'prod-sa',
                'staging-*': 'staging-sa'
            }, 'dev-cluster')
        self.assertIsNone(result)

    def test_first_match_wins(self):
        result = self._match_remote_identity(
            {
                '*-cluster': 'first-sa',
                '*': 'fallback-sa'
            }, 'my-cluster')
        self.assertEqual(result, 'first-sa')

    def test_non_string_key_coerced(self):
        """Non-string keys (e.g., YAML int) are coerced via str()."""
        result = self._match_remote_identity(
            {
                12345: 'numeric-sa',
                '*': 'default-sa'
            }, '12345')
        self.assertEqual(result, 'numeric-sa')


class TestDetectNetworkTypeEfaScaleFromZero(unittest.TestCase):
    """Scale-from-zero EFA wiring in _detect_network_type.

    On an AWS cluster with GPU pools at min=0, only non-GPU system nodes are up
    at schedule time, so scanning nodes for vpc.amazonaws.com/efa finds nothing
    and network_tier: best would omit the EFA request (NCCL -> TCP). The fix
    falls back to a catalog-derived count. These tests drive
    _detect_network_type against a cold node set and mock the derivation
    (_derive_efa_count_from_catalog); the derivation math is covered directly by
    TestDeriveEfaCountFromCatalog below. Cold cases fail without the fix.
    """

    # An AWS EKS system node carries the cloud-provider label even with no GPU.
    _AWS_SYSTEM_NODE_LABELS = {
        'k8s.io/cloud-provider-aws': 'abc123',
        'topology.kubernetes.io/zone': 'us-east-2a',
        'node.kubernetes.io/instance-type': 'm6i.large',
    }

    def _node(self, labels, allocatable):
        node = mock.MagicMock()
        node.metadata.labels = dict(labels)
        node.status.allocatable = dict(allocatable)
        return node

    def _cold_aws_nodes(self):
        # Scale-from-zero: only a non-GPU AWS system node is up.
        return [self._node(self._AWS_SYSTEM_NODE_LABELS, {'cpu': '2'})]

    def _detect(self,
                nodes,
                acc_count,
                acc_type,
                derived_efa=None,
                tier=None,
                autoscaler='karpenter'):
        # autoscaler defaults to a configured value: the scale-from-zero EFA
        # fallback only fires on a cluster that can actually scale up a GPU
        # node. Pass autoscaler=None to model a static cluster.
        tier = tier if tier is not None else resources_utils.NetworkTier.BEST
        with patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=nodes), \
             patch('sky.skypilot_config.get_effective_region_config',
                   return_value=autoscaler), \
             patch.object(kubernetes.Kubernetes,
                          '_derive_efa_count_from_catalog',
                          return_value=derived_efa):
            return kubernetes.Kubernetes._detect_network_type(
                'ctx',
                tier,
                k8s_acc_label_key='nvidia.com/gpu.product',
                k8s_resource_key='nvidia.com/gpu',
                acc_count=acc_count,
                acc_type=acc_type)

    def test_cold_aws_node_requests_catalog_derived_efa(self):
        net, meta = self._detect(self._cold_aws_nodes(),
                                 8,
                                 'H100',
                                 derived_efa=32)
        self.assertEqual(
            net, kubernetes.KubernetesHighPerformanceNetworkType.AWS_EFA)
        self.assertIsNotNone(meta)
        self.assertEqual(meta['efa_count'], 32)

    def test_cold_aws_node_no_autoscaler_gets_no_efa(self):
        # A static cluster (no autoscaler) with no GPU node can never schedule
        # the pod, so the fallback must NOT request EFA even if a count is
        # derivable -- otherwise the pod pends to provision_timeout.
        net, meta = self._detect(self._cold_aws_nodes(),
                                 8,
                                 'H100',
                                 derived_efa=32,
                                 autoscaler=None)
        self.assertEqual(net,
                         kubernetes.KubernetesHighPerformanceNetworkType.NONE)
        self.assertIsNone(meta)

    def test_cold_aws_node_no_derivable_count_falls_through(self):
        # Catalog can't size it (e.g. column absent) -> no EFA metadata,
        # today's behavior. Safe no-op, no regression.
        net, meta = self._detect(self._cold_aws_nodes(),
                                 8,
                                 'H100',
                                 derived_efa=None)
        self.assertEqual(net,
                         kubernetes.KubernetesHighPerformanceNetworkType.NONE)
        self.assertIsNone(meta)

    def test_warm_node_scan_wins_over_catalog(self):
        # A running GPU+EFA node advertises the count directly; the live scan
        # must win and the catalog derivation must not be consulted.
        warm = self._node(
            {
                **self._AWS_SYSTEM_NODE_LABELS,
                'nvidia.com/gpu.product': 'H100',
            }, {
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '16',
            })
        _net, meta = self._detect([warm], 8, 'H100', derived_efa=999)
        self.assertEqual(meta['efa_count'], 16)  # from the node, not 999

    def test_non_aws_cold_cluster_gets_no_efa(self):
        # A cold non-AWS node (no cloud-provider-aws label) must not trigger the
        # AWS fallback even if a count could be derived.
        node = self._node({'kubernetes.io/hostname': 'n1'}, {'cpu': '2'})
        net, meta = self._detect([node], 8, 'H100', derived_efa=32)
        self.assertEqual(net,
                         kubernetes.KubernetesHighPerformanceNetworkType.NONE)
        self.assertIsNone(meta)

    def test_not_best_tier_returns_none(self):
        net, meta = self._detect(self._cold_aws_nodes(),
                                 8,
                                 'H100',
                                 derived_efa=32,
                                 tier=resources_utils.NetworkTier.STANDARD)
        self.assertEqual(net,
                         kubernetes.KubernetesHighPerformanceNetworkType.NONE)
        self.assertIsNone(meta)


class TestDeriveEfaCountFromCatalog(unittest.TestCase):
    """_derive_efa_count_from_catalog delegates to the AWS catalog sizing
    helper (which sizes from the lowest EFA-per-accelerator ratio among
    hosting-capable variants) and degrades to None on any catalog miss. The
    sizing math itself is covered at the DataFrame level in test_catalog.py."""

    def _derive(self, acc_type, acc_count, efa_count=None, raises=None):
        with patch('sky.catalog.aws_catalog.get_efa_count_for_accelerator',
                   side_effect=raises,
                   return_value=efa_count) as m:
            result = kubernetes.Kubernetes._derive_efa_count_from_catalog(
                acc_type, acc_count)
        return result, m

    def test_passes_through_catalog_count(self):
        result, m = self._derive('H100', 8, efa_count=32)
        self.assertEqual(result, 32)
        m.assert_called_once_with('H100', 8)

    def test_none_when_catalog_returns_none(self):
        # No hosting-capable EFA variant / no MaximumEfaInterfaces column.
        result, _ = self._derive('H100', 8, efa_count=None)
        self.assertIsNone(result)

    def test_degrades_on_catalog_error(self):
        # A catalog parse/lookup error must degrade to None, not propagate.
        result, _ = self._derive('H100', 8, raises=KeyError('boom'))
        self.assertIsNone(result)


class TestKubernetesEfaSameAzAffinity(unittest.TestCase):
    """Multi-node network_tier: best on AWS EFA sets k8s_efa_same_az so the pod
    template injects a required same-zone podAffinity (EFA is single-AZ).
    Single-node and non-EFA network types must not set it. Fails without the
    fix (the deploy var does not exist).
    """

    def _deploy_vars(self, num_nodes, network_type):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType)
        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = '8CPU--32GB--H100:8'
        gpu_resources.accelerators = {'H100': 8}
        gpu_resources.use_spot = False
        gpu_resources.region = 'eks-context'
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)
        gpu_resources.network_tier = resources_utils.NetworkTier.BEST

        meta = ({
            'efa_count': 32
        } if network_type == KubernetesHighPerformanceNetworkType.AWS_EFA else
                None)

        with patch('sky.provision.kubernetes.utils.get_kubernetes_nodes'), \
             patch('sky.provision.kubernetes.utils.'
                   'get_current_kube_config_context_name',
                   return_value='eks-context'), \
             patch('sky.provision.kubernetes.utils.'
                   'get_kube_config_context_namespace',
                   return_value='default'), \
             patch('sky.provision.kubernetes.utils.get_accelerator_label_keys',
                   return_value=[]), \
             patch('sky.provision.kubernetes.utils.'
                   'get_accelerator_label_key_values',
                   return_value=('accelerator', ['H100'], None, None)), \
             patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'), \
             patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth',
                   return_value=(False, None)), \
             patch('sky.skypilot_config.get_workspace_cloud') as mock_ws, \
             patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=lambda cloud, keys, region, default_value=None,
                   override_configs=None: {
                       ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                       ('kubernetes', 'provision_timeout'): 10,
                       ('kubernetes', 'high_availability',
                        'storage_class_name'): None,
                   }.get((cloud,) + keys, default_value)), \
             patch('sky.provision.kubernetes.network_utils.get_port_mode'
                  ) as mock_pm, \
             patch('sky.catalog.get_image_id_from_tag',
                   return_value='img:latest'), \
             patch('sky.clouds.kubernetes.Kubernetes._detect_network_type',
                   return_value=(network_type, meta)):
            mock_ws.return_value.get.return_value = None
            mock_pm.return_value.value = 'portforward'
            k8s_cloud = kubernetes.Kubernetes()
            return k8s_cloud.make_deploy_resources_variables(
                resources=gpu_resources,
                cluster_name=resources_utils.ClusterName(display_name='c',
                                                         name_on_cloud='c'),
                region=mock.MagicMock(name='eks-context'),
                zones=None,
                num_nodes=num_nodes,
                dryrun=False)

    def test_multinode_aws_efa_best_sets_same_az(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        self.assertTrue(self._deploy_vars(2, N.AWS_EFA)['k8s_efa_same_az'])

    def test_single_node_aws_efa_does_not_set_same_az(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        self.assertFalse(self._deploy_vars(1, N.AWS_EFA)['k8s_efa_same_az'])

    def test_multinode_non_efa_does_not_set_same_az(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        self.assertFalse(self._deploy_vars(2, N.NONE)['k8s_efa_same_az'])

    def _render_same_az_affinity(self, same_az):
        """Render just the k8s_efa_same_az podAffinity block from the live
        template, so a wrong label or topologyKey is caught -- not only the
        deploy var. Keeps the assertion coupled to the real template file."""
        import jinja2

        import sky
        template_path = os.path.join(os.path.dirname(sky.__file__), 'templates',
                                     'kubernetes-ray.yml.j2')
        with open(template_path, 'r', encoding='utf-8') as fin:
            full = fin.read()
        begin_marker = '{% if k8s_efa_same_az %}'
        end_marker = '{% endif %}'
        begin = full.index(begin_marker)
        end = full.index(end_marker, begin) + len(end_marker)
        snippet = full[begin:end]
        return jinja2.Template(snippet).render(
            k8s_efa_same_az=same_az, cluster_name_on_cloud='my-cluster')

    def test_same_az_affinity_renders_cluster_name_label_and_zone(self):
        # When the flag is set the rendered podAffinity must carry the
        # (non-deprecated) cluster-name label and the single-AZ topology key.
        rendered = self._render_same_az_affinity(same_az=True)
        self.assertIn('requiredDuringSchedulingIgnoredDuringExecution',
                      rendered)
        self.assertIn('skypilot-cluster-name: my-cluster', rendered)
        self.assertIn('topologyKey: topology.kubernetes.io/zone', rendered)
        # Must not use the deprecated skypilot-cluster label.
        self.assertNotIn('skypilot-cluster:', rendered)

    def test_same_az_affinity_absent_when_flag_unset(self):
        # When the flag is unset the same-AZ affinity must not be rendered.
        rendered = self._render_same_az_affinity(same_az=False)
        self.assertNotIn('topology.kubernetes.io/zone', rendered)
        self.assertNotIn('skypilot-cluster-name', rendered)


class TestKubernetesAwsEfaEnvVars(unittest.TestCase):
    """AWS_EFA env vars (FI_PROVIDER=efa) are only injected when EFA is active.

    An AWS-labelled GPU node without `vpc.amazonaws.com/efa` allocatable still
    matches AWS labels in `_detect_network_type`, returning `(AWS_EFA, None)`.
    `make_deploy_resources_variables` must not inject `FI_PROVIDER=efa` unless
    `k8s_efa_count` was resolved (from a live node or the scale-from-zero
    catalog fallback).
    """

    def _deploy_vars(self,
                     nodes,
                     autoscaler=None,
                     derived_efa=None,
                     acc_type='H100',
                     acc_count=8):
        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = f'8CPU--32GB--{acc_type}:{acc_count}'
        gpu_resources.accelerators = {acc_type: acc_count}
        gpu_resources.use_spot = False
        gpu_resources.region = 'eks-context'
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None
        gpu_resources.hooks = None
        gpu_resources.disk_size_specified = False
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)
        gpu_resources.network_tier = resources_utils.NetworkTier.BEST

        region_config = {
            ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
            ('kubernetes', 'provision_timeout'): 10,
            ('kubernetes', 'high_availability', 'storage_class_name'): None,
            ('kubernetes', 'autoscaler'): autoscaler,
        }

        with patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=nodes), \
             patch('sky.provision.kubernetes.utils.'
                   'get_current_kube_config_context_name',
                   return_value='eks-context'), \
             patch('sky.provision.kubernetes.utils.'
                   'get_kube_config_context_namespace',
                   return_value='default'), \
             patch('sky.provision.kubernetes.utils.get_accelerator_label_keys',
                   return_value=[]), \
             patch('sky.provision.kubernetes.utils.'
                   'get_accelerator_label_key_values',
                   return_value=('nvidia.com/gpu.product',
                                 ['NVIDIA-H100-80GB-HBM3'], None, None)), \
             patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'), \
             patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth',
                   return_value=(False, None)), \
             patch('sky.provision.kubernetes.utils.get_spot_label',
                   return_value=(None, None)), \
             patch('sky.skypilot_config.get_workspace_cloud') as mock_ws, \
             patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=lambda cloud, keys, region, default_value=None,
                   override_configs=None: region_config.get(
                       (cloud,) + keys, default_value)), \
             patch('sky.provision.kubernetes.network_utils.get_port_mode'
                  ) as mock_pm, \
             patch('sky.catalog.get_image_id_from_tag',
                   return_value='img:latest'), \
             patch.object(kubernetes.Kubernetes,
                          '_derive_efa_count_from_catalog',
                          return_value=derived_efa):
            mock_ws.return_value.get.return_value = None
            mock_pm.return_value.value = 'portforward'
            k8s_cloud = kubernetes.Kubernetes()
            return k8s_cloud.make_deploy_resources_variables(
                resources=gpu_resources,
                cluster_name=resources_utils.ClusterName(display_name='c',
                                                         name_on_cloud='c'),
                region=mock.MagicMock(name='eks-context'),
                zones=None,
                num_nodes=1,
                dryrun=True)

    def _make_node(self, labels, allocatable):
        node = mock.MagicMock()
        node.metadata.labels = labels
        node.status.allocatable = allocatable
        return node

    def test_aws_gpu_node_without_efa_omits_fi_provider(self):
        node = self._make_node(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3',
            },
            allocatable={'nvidia.com/gpu': '8'},
        )
        deploy_vars = self._deploy_vars([node])
        self.assertIsNone(deploy_vars['k8s_efa_count'])
        self.assertNotIn('FI_PROVIDER', deploy_vars['k8s_env_vars'])

    def test_aws_gpu_node_with_efa_sets_fi_provider(self):
        node = self._make_node(
            labels={
                'k8s.io/cloud-provider-aws': 'true',
                'nvidia.com/gpu.product': 'NVIDIA-H100-80GB-HBM3',
            },
            allocatable={
                'nvidia.com/gpu': '8',
                'vpc.amazonaws.com/efa': '4',
            },
        )
        deploy_vars = self._deploy_vars([node])
        self.assertEqual(deploy_vars['k8s_efa_count'], '4')
        self.assertEqual(deploy_vars['k8s_env_vars']['FI_PROVIDER'], 'efa')

    def test_aws_cold_cluster_catalog_fallback_sets_fi_provider(self):
        system_node = self._make_node(
            labels={'k8s.io/cloud-provider-aws': 'true'},
            allocatable={'cpu': '4'},
        )
        deploy_vars = self._deploy_vars([system_node],
                                        autoscaler='karpenter',
                                        derived_efa=32)
        self.assertEqual(deploy_vars['k8s_efa_count'], '32')
        self.assertEqual(deploy_vars['k8s_env_vars']['FI_PROVIDER'], 'efa')


class TestKubernetesOciRoceHostNetworkOptOut(unittest.TestCase):
    """An explicit pod_config `hostNetwork` must win over the OCI RoCE default.

    OCI RoCE turns host networking on by default, but OCI also documents an
    SR-IOV deployment where pods keep their own netns. Before the fix the two
    halves disagreed: pod_config switched the pod off host networking while
    SkyPilot still wired up the Ray-port probe for a host-networked pod. The
    opt-out must not disturb the device access (privileged + /dev/infiniband),
    which that deployment still needs.
    """

    def _deploy_vars(self, network_type, pod_config=None):
        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = '8CPU--32GB--GB300:4'
        gpu_resources.accelerators = {'GB300': 4}
        gpu_resources.use_spot = False
        gpu_resources.region = 'oci-context'
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)
        gpu_resources.network_tier = resources_utils.NetworkTier.BEST

        region_config = {
            ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
            ('kubernetes', 'provision_timeout'): 10,
            ('kubernetes', 'high_availability', 'storage_class_name'): None,
            ('kubernetes', 'pod_config'): pod_config or {},
        }

        with patch('sky.provision.kubernetes.utils.get_kubernetes_nodes'), \
             patch('sky.provision.kubernetes.utils.'
                   'get_current_kube_config_context_name',
                   return_value='oci-context'), \
             patch('sky.provision.kubernetes.utils.'
                   'get_kube_config_context_namespace',
                   return_value='default'), \
             patch('sky.provision.kubernetes.utils.get_accelerator_label_keys',
                   return_value=[]), \
             patch('sky.provision.kubernetes.utils.'
                   'get_accelerator_label_key_values',
                   return_value=('accelerator', ['GB300'], None, None)), \
             patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'), \
             patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth',
                   return_value=(False, None)), \
             patch('sky.skypilot_config.get_workspace_cloud') as mock_ws, \
             patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=lambda cloud, keys, region, default_value=None,
                   override_configs=None: region_config.get(
                       (cloud,) + keys, default_value)), \
             patch('sky.skypilot_config.get_server_region_config',
                   side_effect=lambda cloud, keys,
                   region=None: region_config.get((cloud,) + keys)), \
             patch('sky.provision.kubernetes.network_utils.get_port_mode'
                  ) as mock_pm, \
             patch('sky.catalog.get_image_id_from_tag',
                   return_value='img:latest'), \
             patch('sky.clouds.kubernetes.Kubernetes._detect_network_type',
                   return_value=(network_type, None)):
            mock_ws.return_value.get.return_value = None
            mock_pm.return_value.value = 'portforward'
            k8s_cloud = kubernetes.Kubernetes()
            return k8s_cloud.make_deploy_resources_variables(
                resources=gpu_resources,
                cluster_name=resources_utils.ClusterName(display_name='c',
                                                         name_on_cloud='c'),
                region=mock.MagicMock(name='oci-context'),
                zones=None,
                num_nodes=2,
                dryrun=False)

    def test_oci_roce_defaults_to_host_network(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        deploy_vars = self._deploy_vars(N.OCI_ROCE)
        self.assertTrue(deploy_vars['k8s_host_network'])
        self.assertIn('SKYPILOT_HOST_NETWORK', deploy_vars['k8s_env_vars'])

    def test_explicit_false_opts_out_but_keeps_device_access(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        deploy_vars = self._deploy_vars(
            N.OCI_ROCE, pod_config={'spec': {
                'hostNetwork': False
            }})
        # The fix: the probe machinery must follow the pod, not the cloud.
        self.assertFalse(deploy_vars['k8s_host_network'])
        self.assertNotIn('SKYPILOT_HOST_NETWORK', deploy_vars['k8s_env_vars'])
        # Scoped: privileged + /dev/infiniband are still needed on OCI RoCE
        # shapes without an RDMA device plugin, so they must be untouched.
        self.assertTrue(deploy_vars['k8s_enable_oci_roce'])
        self.assertTrue(deploy_vars['k8s_ipc_lock_capability'])

    def test_pod_config_true_on_non_oci_still_host_networked(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        deploy_vars = self._deploy_vars(
            N.NONE, pod_config={'spec': {
                'hostNetwork': True
            }})
        self.assertTrue(deploy_vars['k8s_host_network'])

    def test_non_oci_without_pod_config_is_not_host_networked(self):
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        deploy_vars = self._deploy_vars(N.NONE)
        self.assertFalse(deploy_vars['k8s_host_network'])

    def _render_host_network_block(self, **variables):
        """Render the hostNetwork block from the live template, so the gate
        itself is asserted -- not only the deploy var."""
        import jinja2

        import sky
        template_path = os.path.join(os.path.dirname(sky.__file__), 'templates',
                                     'kubernetes-ray.yml.j2')
        with open(template_path, 'r', encoding='utf-8') as fin:
            full = fin.read()
        begin = full.index('{% if k8s_host_network %}')
        end = full.index('{% endif %}', begin) + len('{% endif %}')
        return jinja2.Template(full[begin:end]).render(**variables)

    def _render_block(self, marker, **variables):
        """Render one `{% if %}`-delimited block from the live template."""
        import jinja2

        import sky
        template_path = os.path.join(os.path.dirname(sky.__file__), 'templates',
                                     'kubernetes-ray.yml.j2')
        with open(template_path, 'r', encoding='utf-8') as fin:
            full = fin.read()
        begin = full.index(marker)
        end = full.index('{% endif %}', begin) + len('{% endif %}')
        return jinja2.Template(full[begin:end]).render(**variables)

    def test_opting_out_restores_container_ports(self):
        """Locks the port list to k8s_host_network, not to the network type.

        Characterization test, not a regression test: it passes before and
        after the fix, because this gate was always correct -- what was wrong
        was the value fed to it. It is here to make the blast radius explicit.
        k8s_host_network gates six sites beyond hostNetwork itself (one-pod-
        per-node antiAffinity, the Downward-API pod name, the worker's Ray-port
        handling, and this port list), so an OCI RoCE pod that opted out used
        to lose its containerPorts while not being host-networked. Fails if
        anyone re-gates this on k8s_enable_oci_roce.
        """
        opted_out = self._render_block('{% if not k8s_host_network %}',
                                       k8s_host_network=False,
                                       ray_port=6379,
                                       ray_dashboard_port=8265)
        self.assertIn('containerPort: 22', opted_out)

        host_networked = self._render_block('{% if not k8s_host_network %}',
                                            k8s_host_network=True,
                                            ray_port=6379,
                                            ray_dashboard_port=8265)
        self.assertNotIn('containerPort', host_networked)

    def test_template_gate_follows_host_network_not_oci_roce(self):
        # The whole point of the fix: OCI RoCE alone must no longer force
        # hostNetwork onto the pod when the user opted out.
        opted_out = self._render_host_network_block(k8s_host_network=False,
                                                    k8s_enable_oci_roce=True)
        self.assertNotIn('hostNetwork: true', opted_out)
        self.assertNotIn('ClusterFirstWithHostNet', opted_out)

        default_on = self._render_host_network_block(k8s_host_network=True,
                                                     k8s_enable_oci_roce=True)
        self.assertIn('hostNetwork: true', default_on)
        # dnsPolicy must stay paired with it: under hostNetwork the default
        # policy cannot resolve in-cluster Service DNS.
        self.assertIn('dnsPolicy: ClusterFirstWithHostNet', default_on)


_UNSET = object()

_OCI_SHAPE_BY_GPU = {'GB300': 'BM.GPU.GB300.4', 'GB200': 'BM.GPU.GB200.4'}


class TestKubernetesRdmaMode(unittest.TestCase):
    """`kubernetes.rdma.mode` selects how RDMA NICs reach the pod.

    The two models are mutually exclusive and each drives several pod-spec
    decisions, so one declaration drives them all. Unset must preserve the
    historical behavior exactly.
    """

    def _deploy_vars(self,
                     rdma=None,
                     pod_config=None,
                     node_alloc=None,
                     network_type=None,
                     nodes=None,
                     accelerators=_UNSET):
        if accelerators is _UNSET:
            accelerators = {'GB300': 4}
        gpu_resources = mock.MagicMock()
        gpu_resources.instance_type = ('8CPU--32GB--GB300:4'
                                       if accelerators else '8CPU--32GB')
        gpu_resources.accelerators = accelerators
        gpu_resources.use_spot = False
        gpu_resources.region = 'oci-context'
        gpu_resources.zone = None
        gpu_resources.cluster_config_overrides = {}
        gpu_resources.image_id = None
        setattr(gpu_resources, 'assert_launchable', lambda: gpu_resources)
        gpu_resources.network_tier = resources_utils.NetworkTier.BEST

        region_config = {
            ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
            ('kubernetes', 'provision_timeout'): 10,
            ('kubernetes', 'high_availability', 'storage_class_name'): None,
            ('kubernetes', 'pod_config'): pod_config or {},
        }
        for key, value in (rdma or {}).items():
            region_config[('kubernetes', 'rdma', key)] = value

        specs = nodes if nodes is not None else [
            ('GB300', node_alloc if node_alloc is not None else {
                'nvidia.com/gpu': '4',
                'nvidia.com/mlnxnics': '4',
            })
        ]
        node_mocks = []
        for label_value, node_resources in specs:
            alloc = dict(node_resources)
            alloc.setdefault('cpu', '8')
            alloc.setdefault('memory', '32Gi')
            node = mock.MagicMock()
            node.metadata.labels = {'accelerator': label_value}
            if label_value in _OCI_SHAPE_BY_GPU:
                node.metadata.labels['node.kubernetes.io/instance-type'] = (
                    _OCI_SHAPE_BY_GPU[label_value])
            node.status.allocatable = alloc
            # adjust_resources_to_allocatable() reads capacity as well.
            node.status.capacity = dict(alloc)
            # ... and only considers nodes that are ready and not cordoned.
            node.is_ready.return_value = True
            node.is_cordoned.return_value = False
            node_mocks.append(node)

        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        with patch('sky.provision.kubernetes.utils.get_kubernetes_nodes',
                   return_value=node_mocks), \
             patch('sky.provision.kubernetes.utils.'
                   'get_current_kube_config_context_name',
                   return_value='oci-context'), \
             patch('sky.provision.kubernetes.utils.'
                   'get_kube_config_context_namespace',
                   return_value='default'), \
             patch('sky.provision.kubernetes.utils.get_accelerator_label_keys',
                   return_value=[]), \
             patch('sky.provision.kubernetes.utils.'
                   'get_accelerator_label_key_values',
                   return_value=('accelerator', ['GB300'], None, None)), \
             patch('sky.provision.kubernetes.utils.get_gpu_resource_key',
                   return_value='nvidia.com/gpu'), \
             patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth',
                   return_value=(False, None)), \
             patch('sky.skypilot_config.get_workspace_cloud') as mock_ws, \
             patch('sky.skypilot_config.get_effective_region_config',
                   side_effect=lambda cloud, keys, region, default_value=None,
                   override_configs=None: region_config.get(
                       (cloud,) + keys, default_value)), \
             patch('sky.skypilot_config.get_server_region_config',
                   side_effect=lambda cloud, keys,
                   region=None: region_config.get((cloud,) + keys)), \
             patch('sky.provision.kubernetes.network_utils.get_port_mode'
                  ) as mock_pm, \
             patch('sky.catalog.get_image_id_from_tag',
                   return_value='img:latest'), \
             patch('sky.clouds.kubernetes.Kubernetes._detect_network_type',
                   return_value=(network_type or N.OCI_ROCE, None)), \
             patch('sky.provision.kubernetes.oci_nccl._read_configmap',
                   return_value=None) as self.mock_read_cm:
            mock_ws.return_value.get.return_value = None
            mock_pm.return_value.value = 'portforward'
            k8s_cloud = kubernetes.Kubernetes()
            return k8s_cloud.make_deploy_resources_variables(
                resources=gpu_resources,
                cluster_name=resources_utils.ClusterName(display_name='c',
                                                         name_on_cloud='c'),
                region=mock.MagicMock(name='oci-context'),
                zones=None,
                num_nodes=2,
                dryrun=False)

    def test_unset_preserves_historical_behavior(self):
        deploy_vars = self._deploy_vars()
        self.assertTrue(deploy_vars['k8s_host_network'])
        self.assertIsNone(deploy_vars['k8s_rdma_nic_resource'])
        self.assertIsNone(deploy_vars['k8s_rdma_networks'])

    def test_sriov_mode_drops_host_network_and_injects_nics(self):
        deploy_vars = self._deploy_vars(
            rdma={
                'mode': 'sriov',
                'resource': 'nvidia.com/mlnxnics',
                'networks': 'network-operator/sriov-net',
            })
        # One declaration flips host networking off ...
        self.assertFalse(deploy_vars['k8s_host_network'])
        self.assertNotIn('SKYPILOT_HOST_NETWORK', deploy_vars['k8s_env_vars'])
        # ... and wires the VF resource in, proportional to the GPUs asked
        # for: 4 of 4 GPUs on a node advertising 4 NICs -> 4.
        self.assertEqual(deploy_vars['k8s_rdma_nic_resource'],
                         'nvidia.com/mlnxnics')
        self.assertEqual(deploy_vars['k8s_rdma_nic_count'], 4)
        # One Multus attachment per VF.
        self.assertEqual(deploy_vars['k8s_rdma_networks'],
                         ','.join(['network-operator/sriov-net'] * 4))
        # The cluster is still an OCI RoCE cluster ...
        self.assertTrue(deploy_vars['k8s_enable_oci_roce'])
        # ... but the bare-metal device access is dropped: an SR-IOV device
        # plugin with isRdma injects the character devices itself, so a
        # /dev/infiniband hostPath would shadow them and expose every device
        # on the node rather than this pod's VFs.
        self.assertFalse(deploy_vars['k8s_rdma_host_device_access'])
        # IPC_LOCK is kept: RDMA memory registration may need the memlock
        # allowance, and granting an unused capability is the cheap direction.
        self.assertTrue(deploy_vars['k8s_ipc_lock_capability'])

    def test_pod_config_alone_does_not_drop_device_access(self):
        """Opting out of host networking is not opting out of device access.

        Preserves the behavior shipped in the hostNetwork fix: only declaring
        an rdma mode changes which devices the pod gets.
        """
        deploy_vars = self._deploy_vars(
            pod_config={'spec': {
                'hostNetwork': False
            }})
        self.assertFalse(deploy_vars['k8s_host_network'])
        self.assertTrue(deploy_vars['k8s_rdma_host_device_access'])

    def test_cpu_only_task_may_still_ask_for_host_network(self):
        """The rejection is about virtual functions, so it needs some.

        A CPU-only task requests no VFs, so nothing is unreachable and the
        task may want host networking for unrelated reasons. Rejecting here
        would break a launch that works today, and the admin-owned mode gives
        the task author no way to fix it.
        """
        deploy_vars = self._deploy_vars(
            rdma={
                'mode': 'sriov',
                'resource': 'nvidia.com/mlnxnics',
                'networks': 'network-operator/sriov-net',
            },
            pod_config={'spec': {
                'hostNetwork': True
            }},
            accelerators=None)
        self.assertTrue(deploy_vars['k8s_host_network'])
        self.assertIsNone(deploy_vars['k8s_rdma_nic_resource'])

    def test_sriov_widens_the_hca_list_to_the_vf_family(self):
        """A VF pod cannot see the host's physical functions.

        The Grace profiles name those PFs exactly, and NCCL answers a list that
        matches nothing by falling back to TCP -- no error, just a slow job.
        Oracle makes the same substitution between its two reference manifests
        for one shape, and it is the only NCCL difference between them.
        """
        deploy_vars = self._deploy_vars(
            rdma={
                'mode': 'sriov',
                'resource': 'nvidia.com/mlnxnics',
                'networks': 'network-operator/sriov-net',
            })
        self.assertEqual(deploy_vars['k8s_env_vars']['NCCL_IB_HCA'], 'mlx5')

    def test_host_network_keeps_the_exact_hca_list(self):
        # Control for the test above: sharing the node's namespace is exactly
        # when the PF names are the right ones to name.
        deploy_vars = self._deploy_vars()
        self.assertTrue(
            deploy_vars['k8s_env_vars']['NCCL_IB_HCA'].startswith('=mlx5_0'))

    def test_node_shape_selects_the_profile(self):
        # The GB300 node is labelled BM.GPU.GB300.4, so its Oracle set plus
        # SkyPilot's GDR level, not the generic RoCE profile.
        env = self._deploy_vars()['k8s_env_vars']
        self.assertEqual(env['NCCL_NET_PLUGIN'], 'none')
        self.assertEqual(env['NCCL_NET_GDR_LEVEL'], 'PHB')
        self.mock_read_cm.assert_called_once()

    def test_non_oci_never_reads_a_configmap(self):
        self._deploy_vars(network_type=kubernetes_utils.
                          KubernetesHighPerformanceNetworkType.COREWEAVE)
        self.mock_read_cm.assert_not_called()

    def test_cpu_only_task_needs_no_virtual_functions(self):
        """OCI RoCE is detected from node labels, with no GPU request implied.

        A CPU-only task therefore reaches the SR-IOV path with nothing to size
        VFs against. It should come out an ordinary pod rather than failing on
        a count it never needed.
        """
        deploy_vars = self._deploy_vars(rdma={
            'mode': 'sriov',
            'resource': 'nvidia.com/mlnxnics',
            'networks': 'network-operator/sriov-net',
        },
                                        accelerators=None)
        self.assertIsNone(deploy_vars['k8s_rdma_nic_resource'])
        self.assertIsNone(deploy_vars['k8s_rdma_nic_count'])
        self.assertIsNone(deploy_vars['k8s_rdma_networks'])
        # The mode still applies: this cluster is pod-networked, so a CPU pod
        # on it is not put on the host network either.
        self.assertFalse(deploy_vars['k8s_host_network'])
        self.assertFalse(deploy_vars['k8s_rdma_host_device_access'])

    def test_networks_rejects_a_list(self):
        # The value is repeated once per VF, so a list would yield more
        # attachments than the resource request -- a CNI-time failure far from
        # the config that caused it.
        with self.assertRaises(ValueError) as ctx:
            self._deploy_vars(
                rdma={
                    'mode': 'sriov',
                    'resource': 'nvidia.com/mlnxnics',
                    'networks': 'network-operator/a,network-operator/b',
                })
        self.assertIn('single', str(ctx.exception))

    def test_host_network_against_sriov_is_rejected(self):
        # In the host network namespace the pod's virtual functions are
        # unreachable, so the combination would run without RDMA -- the one
        # failure this feature must not produce quietly.
        with self.assertRaises(ValueError) as ctx:
            self._deploy_vars(rdma={
                'mode': 'sriov',
                'resource': 'nvidia.com/mlnxnics',
                'networks': 'network-operator/sriov-net',
            },
                              pod_config={'spec': {
                                  'hostNetwork': True
                              }})
        self.assertIn('hostNetwork', str(ctx.exception))
        self.assertIn('without RDMA', str(ctx.exception))

    def test_nic_count_ignores_other_shapes_sharing_the_label_key(self):
        """The ratio must come from a node the pod can actually land on.

        Several GPU shapes can share one accelerator label key while
        advertising different VF-per-GPU ratios. Matching on the key alone
        would read the ratio off a shape the pod's node affinity excludes --
        here a 1:1 node listed first, when the requested shape is 2:1 --
        under-requesting VFs and silently losing bandwidth rather than failing.
        """
        deploy_vars = self._deploy_vars(
            rdma={
                'mode': 'sriov',
                'resource': 'nvidia.com/mlnxnics',
                'networks': 'network-operator/sriov-net',
            },
            nodes=[
                # Wrong shape, listed first, enough GPUs to look eligible.
                ('H100', {
                    'nvidia.com/gpu': '8',
                    'nvidia.com/mlnxnics': '8',
                }),
                # The requested shape: twice the VFs per GPU.
                ('GB300', {
                    'nvidia.com/gpu': '4',
                    'nvidia.com/mlnxnics': '8',
                }),
            ])
        # 4/4 GPUs on the GB300 node advertising 8 VFs -> 8, not the 4 the
        # H100 node's 1:1 ratio would have produced.
        self.assertEqual(deploy_vars['k8s_rdma_nic_count'], 8)

    def test_ignored_on_a_network_type_that_delivers_its_own_nics(self):
        """A tenant-wide rdma block must not leak onto other cloud types.

        CoreWeave/Together/EFA each inject their own NIC resource, so applying
        this one there would double up. Scoping silently -- rather than
        raising -- is what lets a tenant-wide `kubernetes.rdma` coexist with a
        mixed fleet, and matches how every other per-cloud NIC injection is
        gated.
        """
        from sky.provision.kubernetes.utils import (
            KubernetesHighPerformanceNetworkType as N)
        deploy_vars = self._deploy_vars(rdma={
            'mode': 'sriov',
            'resource': 'nvidia.com/mlnxnics',
            'networks': 'network-operator/sriov-net',
        },
                                        network_type=N.COREWEAVE)
        self.assertIsNone(deploy_vars['k8s_rdma_nic_resource'])
        self.assertIsNone(deploy_vars['k8s_rdma_networks'])
        self.assertFalse(deploy_vars['k8s_rdma_host_device_access'])

    def test_nic_count_scales_with_partial_gpu_request(self):
        # A dual-port shape: 8 VFs across 8 GPUs, asking for 4 -> 4.
        deploy_vars = self._deploy_vars(rdma={
            'mode': 'sriov',
            'resource': 'nvidia.com/rdma-vf',
            'networks': 'default/rdma-vf',
        },
                                        node_alloc={
                                            'nvidia.com/gpu': '8',
                                            'nvidia.com/rdma-vf': '16',
                                        })
        # 4/8 of a node advertising 16 VFs -> 8, matching Oracle's 2-per-GPU
        # ratio on dual-port shapes rather than a naive 1:1.
        self.assertEqual(deploy_vars['k8s_rdma_nic_count'], 8)

    def _render_block(self, marker, **variables):
        """Render one `{% if %}` block from the live template file."""
        import jinja2

        import sky
        template_path = os.path.join(os.path.dirname(sky.__file__), 'templates',
                                     'kubernetes-ray.yml.j2')
        with open(template_path, 'r', encoding='utf-8') as fin:
            full = fin.read()
        begin = full.index(marker)
        stop = full.index('{% endif %}', begin) + len('{% endif %}')
        return jinja2.Template(full[begin:stop]).render(**variables)

    _ANNOTATION_MARKER = ('{% if k8s_rdma_networks is defined and '
                          'k8s_rdma_networks is not none %}')
    _RESOURCE_MARKER = ('{% if k8s_rdma_nic_resource is defined and '
                        'k8s_rdma_nic_resource is not none %}')

    def test_sriov_renders_annotation_and_resource(self):
        networks = ','.join(['network-operator/sriov-net'] * 4)
        annotation = self._render_block(self._ANNOTATION_MARKER,
                                        k8s_rdma_networks=networks)
        self.assertIn(f'k8s.v1.cni.cncf.io/networks: {networks}', annotation)

        resource = self._render_block(
            self._RESOURCE_MARKER,
            k8s_rdma_nic_resource='nvidia.com/mlnxnics',
            k8s_rdma_nic_count=4)
        self.assertIn('nvidia.com/mlnxnics: 4', resource)

    def test_unset_renders_nothing(self):
        """Guards the undefined-vs-none Jinja trap.

        An *undefined* variable satisfies `is not none`, so the first version
        of this template emitted a bare `: ` and produced an unparseable
        manifest for every caller that does not pass these variables -- which
        includes the snapshot fixtures. Rendering with them absent is what
        catches that; no deploy-var assertion would.
        """
        self.assertEqual(
            self._render_block(self._ANNOTATION_MARKER).strip(), '')
        self.assertEqual(self._render_block(self._RESOURCE_MARKER).strip(), '')

    def test_sriov_without_names_fails_loudly(self):
        # Nothing on the cluster lets us infer either name, and a pod with a
        # resource but no attachment would run without RDMA rather than fail.
        with self.assertRaises(ValueError) as ctx:
            self._deploy_vars(rdma={'mode': 'sriov'})
        self.assertIn('rdma.resource', str(ctx.exception))
        self.assertIn('rdma.networks', str(ctx.exception))

    def test_sriov_fails_when_no_node_advertises_the_resource(self):
        # Guessing a count risks under-requesting, which loses bandwidth
        # silently; failing is the loud direction.
        with self.assertRaises(ValueError) as ctx:
            self._deploy_vars(
                rdma={
                    'mode': 'sriov',
                    'resource': 'nvidia.com/absent',
                    'networks': 'default/rdma-vf',
                })
        self.assertIn('nvidia.com/absent', str(ctx.exception))


class TestKubernetesSpotLabelContext(unittest.TestCase):
    """Regression test for TICKET-034.

    make_deploy_resources_variables must pass the provisioning context to
    get_spot_label(). get_spot_label resolves the autoscaler type per-context
    (get_effective_region_config keyed on the context name), so without the
    context argument only a *global* kubernetes.autoscaler is honored and a
    per-context setting (context_configs.<ctx>.autoscaler: karpenter) never
    injects the spot node label. This test fails if the call site drops the
    context (the original bug: get_spot_label() with no args).
    """

    def setUp(self):
        self.resources = mock.MagicMock()
        self.resources.instance_type = "2CPU--4GB"
        self.resources.accelerators = None
        self.resources.use_spot = True
        self.resources.region = "test-context"
        self.resources.zone = None
        self.resources.cluster_config_overrides = {}
        self.resources.image_id = None
        setattr(self.resources, 'assert_launchable', lambda: self.resources)
        self.resources.network_tier = resources_utils.NetworkTier.BEST
        self.cluster_name = "test-cluster"
        self.region = mock.MagicMock()
        self.region.name = "test-context"

    @patch('sky.provision.kubernetes.utils.get_spot_label')
    @patch('sky.provision.kubernetes.utils.get_kubernetes_nodes')
    @patch('sky.provision.kubernetes.utils.get_current_kube_config_context_name'
          )
    @patch('sky.provision.kubernetes.utils.get_kube_config_context_namespace')
    @patch('sky.provision.kubernetes.utils.get_accelerator_label_keys')
    @patch('sky.provision.kubernetes.utils.is_kubeconfig_exec_auth')
    @patch('sky.skypilot_config.get_effective_region_config')
    @patch('sky.skypilot_config.get_workspace_cloud')
    @patch('sky.provision.kubernetes.network_utils.get_port_mode')
    @patch('sky.catalog.get_image_id_from_tag')
    @patch('sky.clouds.kubernetes.Kubernetes._detect_network_type')
    def test_spot_label_uses_provisioning_context(
            self, mock_detect_network_type, mock_get_image, mock_get_port_mode,
            mock_get_workspace_cloud, mock_get_cloud_config_value,
            mock_is_exec_auth, mock_get_accelerator_label_keys,
            mock_get_namespace, mock_get_current_context, mock_get_k8s_nodes,
            mock_get_spot_label):
        mock_cluster_type = mock.MagicMock()
        mock_cluster_type.supports_high_performance_networking.return_value = (
            False)
        mock_cluster_type.requires_ipc_lock_capability.return_value = False
        mock_detect_network_type.return_value = (mock_cluster_type, None)

        mock_get_current_context.return_value = "test-context"
        mock_get_namespace.return_value = "default"
        mock_get_accelerator_label_keys.return_value = []
        mock_get_workspace_cloud.return_value.get.return_value = None
        mock_is_exec_auth.return_value = (False, None)
        mock_get_cloud_config_value.side_effect = (
            lambda cloud, keys, region, default_value=None, override_configs=
            None: {
                ('kubernetes', 'remote_identity'): 'SERVICE_ACCOUNT',
                ('kubernetes', 'provision_timeout'): 10,
                ('kubernetes', 'high_availability', 'storage_class_name'): None,
            }.get((cloud,) + keys, default_value))
        mock_port_mode = mock.MagicMock()
        mock_port_mode.value = "portforward"
        mock_get_port_mode.return_value = mock_port_mode
        mock_get_image.return_value = "test-image:latest"
        # Simulate a Karpenter context: get_spot_label returns the label only
        # when it can resolve the (per-context) autoscaler.
        mock_get_spot_label.return_value = ('karpenter.sh/capacity-type',
                                            'spot')

        k8s_cloud = kubernetes.Kubernetes()
        deploy_vars = k8s_cloud.make_deploy_resources_variables(
            resources=self.resources,
            cluster_name=resources_utils.ClusterName(
                display_name=self.cluster_name,
                name_on_cloud=self.cluster_name),
            region=self.region,
            zones=None,
            num_nodes=1,
            dryrun=False)

        # The heart of the regression: NO call to get_spot_label may drop the
        # provisioning context. get_spot_label runs at more than one site during
        # deploy-var construction; every one must forward the context, or the
        # per-context autoscaler config is silently ignored. A bare call()
        # (the original bug) must never appear.
        self.assertGreaterEqual(mock_get_spot_label.call_count, 1)
        self.assertNotIn(mock.call(), mock_get_spot_label.call_args_list)
        for call_args in mock_get_spot_label.call_args_list:
            self.assertEqual(call_args, mock.call('test-context'))
        # ...and the resolved label must reach the pod: as a node selector
        # and as the toleration for the taint on those nodes.
        pod_spec = deploy_vars['pod_fields']['spec']
        self.assertEqual(pod_spec['nodeSelector']['karpenter.sh/capacity-type'],
                         'spot')
        self.assertEqual(pod_spec['tolerations'], [{
            'key': 'karpenter.sh/capacity-type',
            'operator': 'Equal',
            'value': 'spot',
            'effect': 'NoSchedule',
        }])


if __name__ == '__main__':
    unittest.main()


class TestKubernetesContextDisplayName(unittest.TestCase):
    """Display names resolve to context names in validate_region_zone."""

    _CONTEXT_CONFIGS = {
        'ctx-a': {
            'display_name': 'train'
        },
        'ctx-b': {
            'display_name': 'shared'
        },
        'ctx-c': {
            'display_name': 'shared'
        },
        # The display name of ctx-d is the name of another context.
        'ctx-d': {
            'display_name': 'ctx-a'
        },
        'ctx-not-allowed': {
            'display_name': 'hidden'
        },
        'ctx-e': {},
    }
    _ALL = ['ctx-a', 'ctx-b', 'ctx-c', 'ctx-d', 'ctx-e', 'ctx-not-allowed']
    _ALLOWED = ['ctx-a', 'ctx-b', 'ctx-c', 'ctx-d', 'ctx-e']

    def setUp(self):
        patchers = [
            patch('sky.provision.kubernetes.utils.get_all_kube_context_names',
                  return_value=self._ALL),
            patch.object(kubernetes.Kubernetes,
                         'existing_allowed_contexts',
                         return_value=self._ALLOWED),
            patch('sky.skypilot_config.get_nested',
                  side_effect=lambda keys, default_value=None, **kwargs:
                  (self._CONTEXT_CONFIGS if tuple(keys) ==
                   ('kubernetes', 'context_configs') else default_value)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cloud = kubernetes.Kubernetes()

    def test_context_name_is_kept(self):
        self.assertEqual(self.cloud.validate_region_zone('ctx-e', None),
                         ('ctx-e', None))

    def test_display_name_resolves_to_context(self):
        self.assertEqual(self.cloud.validate_region_zone('train', None),
                         ('ctx-a', None))

    def test_context_name_wins_over_display_name(self):
        self.assertEqual(self.cloud.validate_region_zone('ctx-a', None),
                         ('ctx-a', None))

    def test_ambiguous_display_name_errors(self):
        with self.assertRaises(ValueError) as cm:
            self.cloud.validate_region_zone('shared', None)
        message = str(cm.exception)
        self.assertIn('used by multiple contexts: ctx-b, ctx-c', message)
        self.assertIn('--infra k8s/ctx-b', message)

    def test_unknown_name_errors_and_lists_display_names(self):
        with self.assertRaises(ValueError) as cm:
            self.cloud.validate_region_zone('nope', None)
        message = str(cm.exception)
        self.assertIn('Context nope not found in kubeconfig', message)
        self.assertIn("Available display names: ['ctx-a', 'shared', 'train']",
                      message)

    def test_display_name_of_not_allowed_context_is_not_resolved(self):
        with self.assertRaises(ValueError):
            self.cloud.validate_region_zone('hidden', None)

    def test_resolve_context(self):
        resolve = kubernetes.Kubernetes.resolve_context
        self.assertEqual(resolve('train'), 'ctx-a')
        self.assertEqual(resolve('ctx-b'), 'ctx-b')
        # Unknown names are returned unchanged for the caller to report.
        self.assertEqual(resolve('nope'), 'nope')
        with self.assertRaises(
                kubernetes_utils.AmbiguousContextDisplayNameError):
            resolve('shared')
        # The name of a context that is not allowed is returned unchanged
        # too, for the caller to reject.
        self.assertEqual(resolve('ctx-not-allowed'), 'ctx-not-allowed')

    def test_resolve_context_name(self):
        resolve = kubernetes_utils.resolve_context_name
        self.assertEqual(resolve('train', self._ALL, self._ALLOWED), 'ctx-a')
        self.assertIsNone(resolve('hidden', self._ALL, self._ALLOWED))
        self.assertIsNone(resolve('nope', self._ALL, self._ALLOWED))
        # The one error, which existing callers catch as a ValueError.
        with self.assertRaises(ValueError) as cm:
            resolve('shared', self._ALL, self._ALLOWED)
        self.assertIsInstance(cm.exception,
                              kubernetes_utils.AmbiguousContextDisplayNameError)
        # Candidates given as a callable are listed only for a name that is
        # not a context name.
        candidates = mock.MagicMock(return_value=self._ALLOWED)
        self.assertEqual(resolve('ctx-not-allowed', self._ALL, candidates),
                         'ctx-not-allowed')
        candidates.assert_not_called()
        self.assertEqual(resolve('train', self._ALL, candidates), 'ctx-a')
        candidates.assert_called_once_with()

    def test_helpers(self):
        self.assertEqual(
            kubernetes_utils.get_context_display_names(), {
                'ctx-a': 'train',
                'ctx-b': 'shared',
                'ctx-c': 'shared',
                'ctx-d': 'ctx-a',
                'ctx-not-allowed': 'hidden',
            })
        self.assertEqual(
            kubernetes_utils.format_context_with_display_name('ctx-a'),
            'train (ctx-a)')
        self.assertEqual(
            kubernetes_utils.format_context_with_display_name('ctx-e'), 'ctx-e')
        self.assertEqual(
            kubernetes_utils.get_region_display_name(self.cloud, 'ctx-a'),
            'train')
        self.assertIsNone(
            kubernetes_utils.get_region_display_name('aws', 'ctx-a'))
        self.assertIsNone(kubernetes_utils.get_region_display_name(None, None))

    def test_shared_display_name_is_ambiguous(self):
        names = kubernetes_utils.get_context_display_names()
        self.assertEqual(names['ctx-b'], names['ctx-c'])
        for context in ('ctx-b', 'ctx-c'):
            self.assertTrue(
                kubernetes_utils.is_region_display_name_ambiguous(
                    self.cloud, context))
        # A unique display name, no display name, another cloud.
        for cloud, context in ((self.cloud, 'ctx-a'), (self.cloud, 'ctx-e'),
                               ('aws', 'ctx-b'), (None, None)):
            self.assertFalse(
                kubernetes_utils.is_region_display_name_ambiguous(
                    cloud, context))

    def test_display_name_shadowed_by_context_name(self):
        # ctx-d is labelled 'ctx-a', which is the name of another context.
        self.assertEqual(
            kubernetes_utils.get_shadowed_display_name('ctx-d', self._ALL),
            'ctx-a')
        # Not the name of a context, or no display name.
        self.assertIsNone(
            kubernetes_utils.get_shadowed_display_name('ctx-a', self._ALL))
        self.assertIsNone(
            kubernetes_utils.get_shadowed_display_name('ctx-e', self._ALL))


class TestKubernetesValidateRegionZoneWithoutDisplayNames(unittest.TestCase):
    """Without display names, the error message is unchanged."""

    @patch('sky.provision.kubernetes.utils.get_all_kube_context_names',
           return_value=['ctx-a'])
    @patch.object(kubernetes.Kubernetes,
                  'existing_allowed_contexts',
                  return_value=['ctx-a'])
    @patch('sky.skypilot_config.get_nested', return_value={})
    def test_unknown_context_error(self, *_):
        with self.assertRaises(ValueError) as cm:
            kubernetes.Kubernetes().validate_region_zone('nope', None)
        self.assertEqual(
            str(cm.exception),
            'Context nope not found in kubeconfig. Kubernetes only supports '
            "context names as regions. Available contexts: ['ctx-a']")
