"""Test the GCP class."""
from unittest import mock

import pytest

from sky import check as sky_check
from sky import skypilot_config
from sky.clouds import CloudCapability
from sky.clouds import gcp as gcp_mod
from sky.clouds.utils import gcp_utils
from sky.utils import config_utils
from sky.workspaces import core as workspaces_core


@pytest.mark.parametrize(('workspace', 'compute_project'), [
    ('research', 'workspace-project'),
    ('default', 'adc-project'),
])
def test_capability_checks_use_projects_of_compute_and_storage(
        monkeypatch, workspace, compute_project):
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
    monkeypatch.setattr(workspaces_core, 'get_workspace_access_sets', lambda:
                        ({workspace}, {workspace}))
    monkeypatch.setattr(gcp_mod, '_get_default', lambda:
                        (mock.sentinel.credentials, 'adc-project'))
    monkeypatch.setattr(gcp_mod.shutil, 'which', lambda _: '/usr/bin/gcloud')
    monkeypatch.setattr(
        gcp_mod.GCP, '_get_identity_type',
        mock.Mock(return_value=gcp_mod.GCPIdentityType.SERVICE_ACCOUNT))
    monkeypatch.setattr(gcp_mod.GCP, 'get_active_user_identity',
                        mock.Mock(return_value=['test@example.com']))

    compute_permissions = gcp_utils.get_minimal_compute_permissions()
    storage_permissions = gcp_utils.get_minimal_storage_permissions()
    granted_by_project = {compute_project: set(compute_permissions)}
    granted_by_project.setdefault('adc-project',
                                  set()).update(storage_permissions)

    def check_permissions(resource, body):
        granted = set(body['permissions']) & granted_by_project[resource]
        return mock.Mock(execute=mock.Mock(
            return_value={'permissions': list(granted)}))

    crm = mock.Mock()
    permission_check = crm.projects.return_value.testIamPermissions
    permission_check.side_effect = check_permissions
    monkeypatch.setattr(gcp_mod.gcp, 'build', mock.Mock(return_value=crm))
    api_check = mock.Mock(return_value=False)
    monkeypatch.setattr(gcp_mod, 'is_api_disabled', api_check)

    result = sky_check.check_capabilities(quiet=True,
                                          clouds=['gcp'],
                                          workspace=workspace,
                                          persist=False)

    assert set(result[workspace]['GCP']) == set(CloudCapability)
    permission_check.assert_has_calls([
        mock.call(resource=compute_project,
                  body={'permissions': compute_permissions}),
        mock.call(resource='adc-project',
                  body={'permissions': storage_permissions}),
    ],
                                      any_order=True)
    api_check.assert_has_calls([
        mock.call(endpoint, compute_project)
        for endpoint in ('compute', 'cloudresourcemanager', 'iam', 'tpu')
    ] + [mock.call('storage', 'adc-project')],
                               any_order=True)
    assert permission_check.call_count == 2
    assert api_check.call_count == 5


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
