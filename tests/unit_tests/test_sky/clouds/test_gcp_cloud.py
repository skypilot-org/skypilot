"""Test the GCP class."""
from unittest import mock

import pytest

from sky import skypilot_config
from sky.clouds import gcp as gcp_mod
from sky.utils import config_utils


@pytest.mark.parametrize(('workspace', 'expected_project'), [
    ('research', 'workspace-project'),
    ('default', 'adc-project'),
])
def test_credential_check_uses_active_project(monkeypatch, workspace,
                                              expected_project):
    pytest.importorskip('google.auth')
    pytest.importorskip('googleapiclient')
    config = config_utils.Config({
        'workspaces': {
            'research': {
                'gcp': {
                    'project_id': 'workspace-project'
                }
            }
        }
    })
    monkeypatch.setattr(skypilot_config, '_get_loaded_config', lambda: config)
    monkeypatch.setattr(gcp_mod, '_get_default', lambda:
                        (mock.sentinel.credentials, 'adc-project'))
    monkeypatch.setattr(gcp_mod.shutil, 'which', lambda _: '/usr/bin/gcloud')
    monkeypatch.setattr(
        gcp_mod.GCP, '_get_identity_type',
        mock.Mock(return_value=gcp_mod.GCPIdentityType.SERVICE_ACCOUNT))
    monkeypatch.setattr(gcp_mod.GCP, 'get_active_user_identity',
                        mock.Mock(return_value=['test@example.com']))

    def check_permissions(resource, body):
        granted = body['permissions'] if resource == expected_project else []
        return mock.Mock(execute=mock.Mock(
            return_value={'permissions': granted}))

    crm = mock.Mock()
    permission_check = crm.projects.return_value.testIamPermissions
    permission_check.side_effect = check_permissions
    monkeypatch.setattr(gcp_mod.gcp, 'build', mock.Mock(return_value=crm))
    api_check = mock.Mock(return_value=False)
    monkeypatch.setattr(gcp_mod, 'is_api_disabled', api_check)

    permissions = ['compute.instances.get']
    with skypilot_config.local_active_workspace_ctx(workspace):
        assert gcp_mod.GCP._check_credentials([('compute', 'Compute Engine')],
                                              permissions) == (True, None)

    permission_check.assert_called_once_with(resource=expected_project,
                                             body={'permissions': permissions})
    api_check.assert_called_once_with('compute', expected_project)


class TestGetGpuImageId:
    """Tests for GCP._get_gpu_image_id GPU image selection."""

    @pytest.mark.parametrize('acc_name',
                             ['T4', 'A100', 'A100-80GB', 'L4', 'H100', 'B200'])
    def test_turing_and_later_uses_cuda13_default(self, acc_name):
        assert gcp_mod.GCP._get_gpu_image_id(
            acc_name) == gcp_mod._DEFAULT_GPU_IMAGE_ID

    @pytest.mark.parametrize('acc_name', ['V100', 'P100', 'P4', 'M60'])
    def test_pre_turing_uses_legacy_cuda12(self, acc_name):
        assert gcp_mod.GCP._get_gpu_image_id(
            acc_name) == gcp_mod._DEFAULT_GPU_CUDA12_IMAGE_ID

    def test_k80_uses_k80_image(self):
        assert gcp_mod.GCP._get_gpu_image_id(
            'K80') == gcp_mod._DEFAULT_GPU_K80_IMAGE_ID
