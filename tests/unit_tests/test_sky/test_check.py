"""Unit tests for `sky check` output formatting from sky/check.py."""
import re
from unittest import mock

from click import testing as cli_testing
import pytest

from sky import clouds as sky_clouds
from sky import exceptions
from sky import models
import sky.check as sky_check
from sky.client.cli import command
from sky.clouds import cloud as sky_cloud
from sky.clouds.cloud import CloudCapability
from sky.utils import config_utils
from sky.workspaces import visibility


def strip_ansi(s: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", s)


def test_summary_message_enabled_infra_with_k8s_contexts(monkeypatch):
    """Validate the summary block formatting produced by sky.check._summary_message."""
    # Prepare enabled clouds and capabilities.
    enabled_clouds = {
        repr(sky_clouds.AWS()): [
            CloudCapability.COMPUTE, CloudCapability.STORAGE
        ],
        repr(sky_clouds.Azure()): [
            CloudCapability.COMPUTE, CloudCapability.STORAGE
        ],
        repr(sky_clouds.Kubernetes()): [CloudCapability.COMPUTE],
        repr(sky_clouds.Lambda()): [CloudCapability.COMPUTE],
        repr(sky_clouds.Nebius()): [CloudCapability.COMPUTE],
        repr(sky_clouds.RunPod()): [CloudCapability.COMPUTE],
    }

    # Mock Kubernetes contexts so _format_context_details can render them.
    k8s_context = 'gke_sky-dev-465_us-central1-c_skypilotalpha'
    monkeypatch.setattr(sky_clouds.Kubernetes, 'existing_allowed_contexts',
                        staticmethod(lambda: [k8s_context]))

    # Provide ctx2text for Kubernetes with non-disabled status so it appears in summary.
    cloud2ctx2text = {
        repr(sky_clouds.Kubernetes()): {
            k8s_context: 'enabled. Note: Cluster has 1 nodes with accelerators that are not labeled.'
        }
    }

    # Render the summary (hide workspace name; no disallowed cloud hint).
    summary = sky_check._summary_message(enabled_clouds,
                                         cloud2ctx2text,
                                         current_workspace_name='default',
                                         hide_workspace_str=True,
                                         disallowed_cloud_names=[])
    summary_plain = strip_ansi(summary)

    # Check key lines and ordering.
    assert 'Enabled infra' in summary_plain

    expected_lines = [
        'AWS [compute, storage]',
        'Azure [compute, storage]',
        'Kubernetes [compute]',
        'Allowed contexts:',
        f'└── {k8s_context}',
        'Lambda [compute]',
        'Nebius [compute]',
        'RunPod [compute]',
    ]
    for line in expected_lines:
        assert line in summary_plain

    # Ensure lexicographic ordering of enabled clouds in the summary.
    order = [
        'AWS [compute, storage]',
        'Azure [compute, storage]',
        'Kubernetes [compute]',
        'Lambda [compute]',
        'Nebius [compute]',
        'RunPod [compute]',
    ]
    positions = [summary_plain.index(x) for x in order]
    assert positions == sorted(positions)


def test_k8s_summary_allowed_contexts_default_config(monkeypatch):
    """Multiple contexts honoring default (global) allowed_contexts config."""
    # Kube contexts present on the system
    all_contexts = ['ctx-a', 'ctx-b', 'ctx-c']
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_all_kube_context_names',
        lambda: list(all_contexts))

    # No workspace-specific allowed_contexts; fall back to global default
    monkeypatch.setattr('sky.skypilot_config.get_workspace_cloud',
                        lambda *args, **kwargs: {})
    monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                        lambda **kwargs: ['ctx-b', 'ctx-c'])

    # ctx2text marks only allowed contexts as enabled for summary inclusion
    ctx2text = {
        'ctx-b': 'enabled.',
        'ctx-c': 'enabled.',
        # ctx-a omitted -> not shown in summary
    }

    enabled_clouds = {
        repr(sky_clouds.Kubernetes()): [CloudCapability.COMPUTE],
    }

    summary = sky_check._summary_message(
        enabled_clouds, {repr(sky_clouds.Kubernetes()): ctx2text},
        current_workspace_name='default',
        hide_workspace_str=True,
        disallowed_cloud_names=[])
    s = strip_ansi(summary)

    assert 'Kubernetes [compute]' in s
    # Only ctx-b and ctx-c appear, in the same order as allowed_contexts
    assert '├── ctx-b' in s
    assert '└── ctx-c' in s
    # Ensure ctx-a is not listed
    assert 'ctx-a' not in s


def test_k8s_summary_allowed_contexts_workspace_override(monkeypatch):
    """Workspace allowed_contexts overrides default config."""
    # Kube contexts present on the system
    all_contexts = ['ctx-a', 'ctx-b', 'ctx-c']
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_all_kube_context_names',
        lambda: list(all_contexts))

    # Global default allows a and b
    monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                        lambda **kwargs: ['ctx-a', 'ctx-b'])

    # Workspace-specific allows only c
    def mock_get_workspace_cloud(cloud: str, workspace=None):
        if workspace is None:
            # existing_allowed_contexts reads active workspace implicitly, not via arg
            # so we return based on the active workspace, which tests set via context
            pass
        # Return a dict-like object
        return {
            'allowed_contexts': ['ctx-c']
        } if sky_check.skypilot_config.get_active_workspace() == 'ws1' else {}

    monkeypatch.setattr('sky.skypilot_config.get_workspace_cloud',
                        mock_get_workspace_cloud)

    enabled_clouds = {
        repr(sky_clouds.Kubernetes()): [CloudCapability.COMPUTE],
    }

    # Provide ctx2text for all contexts; only allowed ones (per workspace) will show
    ctx2text_all = {
        'ctx-a': 'enabled.',
        'ctx-b': 'enabled.',
        'ctx-c': 'enabled.'
    }

    # In default workspace: should show a, b (global default)
    with sky_check.skypilot_config.local_active_workspace_ctx('default'):
        summary_default = sky_check._summary_message(
            enabled_clouds, {repr(sky_clouds.Kubernetes()): ctx2text_all},
            current_workspace_name='default',
            hide_workspace_str=True,
            disallowed_cloud_names=[])
        s_default = strip_ansi(summary_default)
        assert '├── ctx-a' in s_default or '└── ctx-a' in s_default
        assert 'ctx-b' in s_default
        assert 'ctx-c' not in s_default

    # In ws1 workspace: should show only c (workspace override)
    with sky_check.skypilot_config.local_active_workspace_ctx('ws1'):
        summary_ws1 = sky_check._summary_message(
            enabled_clouds, {repr(sky_clouds.Kubernetes()): ctx2text_all},
            current_workspace_name='ws1',
            hide_workspace_str=True,
            disallowed_cloud_names=[])
        s_ws1 = strip_ansi(summary_ws1)
        assert 'ctx-c' in s_ws1
        assert 'ctx-a' not in s_ws1
        assert 'ctx-b' not in s_ws1


def test_cli_check_prints_server_url(monkeypatch):
    """`sky check` should print the API server URL at the end (smoke check)."""
    # Mock the SDK call chain used by the CLI entrypoint.
    monkeypatch.setattr('sky.client.sdk.check', lambda *args, **kwargs: 'req-1')
    monkeypatch.setattr('sky.client.sdk.stream_and_get',
                        lambda *args, **kwargs: None)

    # Mock the server URL to a deterministic value.
    server_url = 'http://localhost:12345'
    monkeypatch.setattr('sky.server.common.get_server_url', lambda: server_url)

    runner = cli_testing.CliRunner()
    result = runner.invoke(command.check, [])

    # Command should complete successfully and include the server URL line.
    assert result.exit_code == 0
    assert f'Using SkyPilot API server: {server_url}' in result.stdout


def _mock_k8s_env(monkeypatch,
                  all_contexts,
                  workspace_allowed_contexts=None,
                  global_allowed_contexts=None,
                  check_note=None):
    """Helper to mock kubernetes utils and config for tests.

    - all_contexts: list of contexts returned by get_all_kube_context_names
    - workspace_allowed_contexts: dict workspace -> list[str] for get_workspace_cloud
    - global_allowed_contexts: list[str] for get_effective_region_config
    - check_note: optional note appended by check_credentials for enabled ctxs
    """
    # Prevent dependency checks from failing
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.check_port_forward_mode_dependencies',
        lambda *_args, **_kwargs: None)
    # Kube env
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_all_kube_context_names',
        lambda: list(all_contexts))
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.get_current_kube_config_context_name',
        lambda: all_contexts[0] if all_contexts else None)
    monkeypatch.setattr(
        'sky.provision.kubernetes.utils.is_incluster_config_available',
        lambda: False)

    # Mock per-context credential checks as enabled
    def mock_check_credentials(context,
                               run_optional_checks=True,
                               cloud='kubernetes'):
        del run_optional_checks, cloud
        return True, check_note

    monkeypatch.setattr('sky.provision.kubernetes.utils.check_credentials',
                        mock_check_credentials)
    # Avoid reading real kube identities
    monkeypatch.setattr(
        'sky.clouds.kubernetes.Kubernetes.get_active_user_identity_str',
        classmethod(lambda cls: 'mocked-k8s-identity'))

    # Config: allowed clouds and allowed contexts
    monkeypatch.setattr('sky.skypilot_config.get_nested',
                        lambda keys, default_value=None: ['Kubernetes']
                        if keys == ('allowed_clouds',) else default_value)

    def mock_get_workspace_cloud(cloud: str, workspace: str = None):
        del cloud
        ws = workspace or sky_check.skypilot_config.get_active_workspace()
        allowed = None
        if workspace_allowed_contexts is not None:
            allowed = workspace_allowed_contexts.get(ws)
        return {'allowed_contexts': allowed} if allowed is not None else {}

    monkeypatch.setattr('sky.skypilot_config.get_workspace_cloud',
                        mock_get_workspace_cloud)
    if global_allowed_contexts is not None:
        monkeypatch.setattr('sky.skypilot_config.get_effective_region_config',
                            lambda **kwargs: list(global_allowed_contexts))

    # Workspaces
    monkeypatch.setattr('sky.workspaces.core.get_workspaces', lambda: {
        'default': {},
        'ws1': {}
    })

    # check writes each visited workspace's cached rows, so it must visit the
    # writable set only; 'ws-ro' is readable but not writable.
    monkeypatch.setattr(
        'sky.workspaces.core.get_workspace_access_sets', lambda:
        ({'default', 'ws1', 'ws-ro'}, {'default', 'ws1'}))

    # Avoid touching real user state
    monkeypatch.setattr('sky.global_user_state.get_cached_enabled_clouds',
                        lambda *args, **kwargs: [])
    monkeypatch.setattr('sky.global_user_state.set_enabled_clouds',
                        lambda *args, **kwargs: None)
    monkeypatch.setattr('sky.global_user_state.set_allowed_clouds',
                        lambda *args, **kwargs: None)


def test_check_capabilities_k8s_default_allowed_contexts(monkeypatch, capsys):
    """check_capabilities lists only globally-allowed Kubernetes contexts."""
    _mock_k8s_env(
        monkeypatch,
        all_contexts=['ctx-a', 'ctx-b', 'ctx-c'],
        workspace_allowed_contexts=None,  # use global
        global_allowed_contexts=['ctx-b', 'ctx-c'],
        check_note=None,
    )

    sky_check.check_capabilities(
        quiet=False,
        verbose=True,
        clouds=('kubernetes',),
        capabilities=[CloudCapability.COMPUTE],
        workspace=None,
    )
    out = strip_ansi(capsys.readouterr().out)
    # Should show only ctx-b and ctx-c under Kubernetes summary
    assert 'Kubernetes [compute]' in out
    assert '├── ctx-b' in out
    assert '└── ctx-c' in out
    assert 'ctx-a' not in out


def test_check_capabilities_k8s_workspace_override(monkeypatch, capsys):
    """Workspace allowed_contexts override global config in check_capabilities."""
    _mock_k8s_env(
        monkeypatch,
        all_contexts=['ctx-a', 'ctx-b', 'ctx-c'],
        workspace_allowed_contexts={
            'default': ['ctx-a', 'ctx-b'],
            'ws1': ['ctx-c'],
        },
        global_allowed_contexts=['ctx-a'],  # ignored when workspace override
        check_note=None,
    )

    # Run across all workspaces
    sky_check.check_capabilities(
        quiet=False,
        verbose=True,
        clouds=('kubernetes',),
        capabilities=[CloudCapability.COMPUTE],
        workspace=None,
    )
    out = strip_ansi(capsys.readouterr().out)

    # Helper to extract a workspace section from the output, bounded by the
    # next "Checking enabled infra" header (or end of string). This makes the
    # test independent of workspace processing order.
    def _get_workspace_section(output, ws_name):
        marker = f"Enabled infra for workspace: '{ws_name}'"
        assert marker in output, f'{marker!r} not found in output'
        start = output.index(marker)
        # Find the next workspace boundary after this section
        next_check = output.find('Checking enabled infra for workspace:',
                                 start + len(marker))
        end = next_check if next_check != -1 else len(output)
        return output[start:end]

    # default workspace section should include ctx-a and ctx-b only
    default_section = _get_workspace_section(out, 'default')
    assert 'Kubernetes [compute]' in default_section
    assert 'ctx-a' in default_section
    assert 'ctx-b' in default_section
    assert 'ctx-c' not in default_section

    # ws1 workspace section should include ctx-c only
    ws1_section = _get_workspace_section(out, 'ws1')
    assert 'Kubernetes [compute]' in ws1_section
    assert 'ctx-c' in ws1_section
    assert 'ctx-a' not in ws1_section
    assert 'ctx-b' not in ws1_section

    # Readable but not writable, so its cached rows are not rewritten.
    assert 'workspace: \'ws-ro\'' not in out


def test_workspace_cloud_capabilities():
    """Test getting the capabilities for a cloud in a workspace."""
    test_config = config_utils.Config({
        'aws': {
            'capabilities': [CloudCapability.COMPUTE]
        },
        'workspaces': {
            'workspace1': {
                'aws': {
                    'capabilities': [CloudCapability.STORAGE]
                }
            },
            'workspace2': {
                'gcp': {
                    'capabilities': [CloudCapability.COMPUTE]
                }
            },
        }
    })
    with mock.patch('sky.skypilot_config._get_loaded_config',
                    return_value=test_config):
        # use global config
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'default', 'aws')
        assert capabilities == [CloudCapability.COMPUTE]

        # use workspace config, overridden not merged.
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'workspace1', 'aws')
        assert capabilities == [CloudCapability.STORAGE]

        # use global config since workspace config is not specified
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'workspace2', 'aws')
        assert capabilities == [CloudCapability.COMPUTE]

        # use global config since workspace config is not specified
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'workspace3', 'aws')
        assert capabilities == [CloudCapability.COMPUTE]

        # no config specified for this cloud in default workspace
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'default', 'gcp')
        assert capabilities == None

        # no config specified for this cloud in workspace nor global config
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'workspace1', 'gcp')
        assert capabilities == None

        # use workspace config
        capabilities = sky_check._get_workspace_cloud_capabilities(
            'workspace2', 'gcp')
        assert capabilities == [CloudCapability.COMPUTE]


def test_enabled_capabilities_detection():
    """Test detecting enabled capabilities from cloud credentials
    in check_capabilities."""
    with mock.patch('sky.skypilot_config._get_loaded_config',
                    return_value=config_utils.Config()):
        # test all capabilities enabled
        with (mock.patch('sky.clouds.aws.AWS._check_compute_credentials',
                         return_value=(True, None))):
            with (mock.patch('sky.clouds.aws.AWS._check_storage_credentials',
                             return_value=(True, None))):
                capabilities_result = sky_check.check_capabilities(
                    quiet=False,
                    verbose=False,
                    clouds=('aws',),
                    capabilities=sky_cloud.ALL_CAPABILITIES,
                    workspace=None,
                )
                assert capabilities_result['default'][
                    'AWS'] == sky_cloud.ALL_CAPABILITIES

        # test compute capability enabled, storage capability disabled
        with (mock.patch('sky.clouds.aws.AWS._check_compute_credentials',
                         return_value=(True, None))):
            with (mock.patch('sky.clouds.aws.AWS._check_storage_credentials',
                             return_value=(False, None))):
                capabilities_result = sky_check.check_capabilities(
                    quiet=False,
                    verbose=False,
                    clouds=('aws',),
                    capabilities=sky_cloud.ALL_CAPABILITIES,
                    workspace=None,
                )
                assert capabilities_result['default']['AWS'] == [
                    CloudCapability.COMPUTE
                ]

        # test compute capability disabled, storage capability enabled
        with (mock.patch('sky.clouds.aws.AWS._check_compute_credentials',
                         return_value=(False, None))):
            with (mock.patch('sky.clouds.aws.AWS._check_storage_credentials',
                             return_value=(True, None))):
                capabilities_result = sky_check.check_capabilities(
                    quiet=False,
                    verbose=False,
                    clouds=('aws',),
                    capabilities=sky_cloud.ALL_CAPABILITIES,
                    workspace=None,
                )
                assert capabilities_result['default']['AWS'] == [
                    CloudCapability.STORAGE
                ]

        # test both capabilities disabled
        with (mock.patch('sky.clouds.aws.AWS._check_compute_credentials',
                         return_value=(False, None))):
            with (mock.patch('sky.clouds.aws.AWS._check_storage_credentials',
                             return_value=(False, None))):
                capabilities_result = sky_check.check_capabilities(
                    quiet=False,
                    verbose=False,
                    clouds=('aws',),
                    capabilities=sky_cloud.ALL_CAPABILITIES,
                    workspace=None,
                )
                assert 'AWS' not in capabilities_result['default']


# ============ JSON Output Tests ============


class TestCheckJsonOutput:
    """Tests for `sky check -o json` output format."""

    def test_cli_check_json_output_structure(self, monkeypatch):
        """Test that -o json produces valid JSON with expected structure."""
        import json

        mock_result = {
            'default': {
                'AWS': ['compute', 'storage'],
                'GCP': ['compute', 'storage'],
            },
        }

        monkeypatch.setattr('sky.client.sdk.check',
                            lambda *args, **kwargs: 'req-1')
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *args, **kwargs: mock_result)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.check, ['-o', 'json'])

        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert 'default' in parsed
        assert parsed['default']['AWS'] == ['compute', 'storage']
        assert parsed['default']['GCP'] == ['compute', 'storage']

    def test_cli_check_json_output_multiple_workspaces(self, monkeypatch):
        """Test that JSON output includes multiple workspaces."""
        import json

        mock_result = {
            'default': {
                'AWS': ['compute', 'storage'],
                'GCP': ['compute', 'storage'],
            },
            'staging': {
                'Kubernetes': ['compute'],
            },
        }

        monkeypatch.setattr('sky.client.sdk.check',
                            lambda *args, **kwargs: 'req-1')
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *args, **kwargs: mock_result)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.check, ['-o', 'json'])

        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed['default']['AWS'] == ['compute', 'storage']
        assert parsed['staging']['Kubernetes'] == ['compute']

    def test_cli_check_json_no_table_output(self, monkeypatch):
        """Test that -o json suppresses table output."""
        mock_result = {'default': {'AWS': ['compute', 'storage']}}

        monkeypatch.setattr('sky.client.sdk.check',
                            lambda *args, **kwargs: 'req-1')
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *args, **kwargs: mock_result)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.check, ['-o', 'json'])

        assert result.exit_code == 0
        # Should not contain the API server line
        assert 'Using SkyPilot API server' not in result.output

    def test_cli_check_default_output_still_works(self, monkeypatch):
        """Test that default output (no -o flag) still works as before."""
        monkeypatch.setattr('sky.client.sdk.check',
                            lambda *args, **kwargs: 'req-1')
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *args, **kwargs: None)

        server_url = 'http://localhost:12345'
        monkeypatch.setattr('sky.server.common.get_server_url',
                            lambda: server_url)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.check, [])

        assert result.exit_code == 0
        assert f'Using SkyPilot API server: {server_url}' in result.stdout

    def test_cli_check_table_output_explicit(self, monkeypatch):
        """Test that -o table produces normal output."""
        monkeypatch.setattr('sky.client.sdk.check',
                            lambda *args, **kwargs: 'req-1')
        monkeypatch.setattr('sky.client.sdk.stream_and_get',
                            lambda *args, **kwargs: None)

        server_url = 'http://localhost:12345'
        monkeypatch.setattr('sky.server.common.get_server_url',
                            lambda: server_url)

        runner = cli_testing.CliRunner()
        result = runner.invoke(command.check, ['-o', 'table'])

        assert result.exit_code == 0
        assert f'Using SkyPilot API server: {server_url}' in result.stdout


class TestCheckWorkspacePermission:
    """Tests for workspace permission check in sky.check.check."""

    @mock.patch('sky.check.check_capabilities', return_value={})
    @mock.patch('sky.workspaces.core.check_workspace_permission')
    def test_rejects_unauthorized_workspace(self, mock_check, _):
        mock_check.side_effect = exceptions.PermissionDeniedError('no access')
        mock_user = models.User(id='user-1', name='User1')
        with mock.patch('sky.check.common_utils.get_current_user',
                        return_value=mock_user):
            with pytest.raises(exceptions.PermissionDeniedError,
                               match='no access'):
                sky_check.check(workspace='restricted')
        mock_check.assert_called_once_with(mock_user,
                                           'restricted',
                                           workspace_ref=None)

    @mock.patch('sky.check.check_capabilities', return_value={})
    @mock.patch('sky.workspaces.core.check_workspace_permission')
    def test_skips_check_when_workspace_is_none(self, mock_check, _):
        sky_check.check(workspace=None)
        mock_check.assert_not_called()


def test_context_details_show_display_name(monkeypatch):
    """A configured display name is shown together with the context name."""
    monkeypatch.setattr(sky_clouds.Kubernetes, 'existing_allowed_contexts',
                        staticmethod(lambda: ['ctx-a', 'ctx-b']))
    monkeypatch.setattr(sky_check.kubernetes_utils, 'get_context_display_names',
                        lambda: {'ctx-a': 'training-prod'})
    details = strip_ansi(
        sky_check._format_context_details(sky_clouds.Kubernetes(),
                                          show_details=True,
                                          ctx2text={
                                              'ctx-a': 'enabled.',
                                              'ctx-b': 'enabled.'
                                          }))
    assert '├── training-prod (ctx-a): enabled.' in details
    assert '└── ctx-b: enabled.' in details


def _shadowed_context_details(monkeypatch, readable):
    """`sky check` lines for ctx-a, labelled with the name of a context.

    `readable` is the contexts the caller can read, None for all of them.
    """
    monkeypatch.setattr(sky_clouds.Kubernetes, 'existing_allowed_contexts',
                        staticmethod(lambda: ['ctx-a', 'ctx-b']))
    monkeypatch.setattr(sky_check.kubernetes_utils,
                        'get_all_kube_context_names',
                        lambda: ['ctx-a', 'ctx-b', 'training-prod'])
    monkeypatch.setattr(sky_check.kubernetes_utils, 'get_context_display_names',
                        lambda: {
                            'ctx-a': 'training-prod',
                            'ctx-b': 'dev'
                        })
    monkeypatch.setattr(visibility, 'kubernetes_contexts_for_caller',
                        lambda: readable)
    return strip_ansi(
        sky_check._format_context_details(sky_clouds.Kubernetes(),
                                          show_details=True,
                                          ctx2text={
                                              'ctx-a': 'enabled.',
                                              'ctx-b': 'enabled.'
                                          })).splitlines()


@pytest.mark.parametrize('readable', [
    None,
    {'ctx-a', 'ctx-b', 'training-prod'},
])
def test_context_details_warn_on_shadowed_display_name(monkeypatch, readable):
    """A display name that is another context's name gets a warning.

    The caller reads that context: as an admin or off the API server
    (None), or through a workspace.
    """
    lines = _shadowed_context_details(monkeypatch, readable)
    shadowed = next(line for line in lines if '(ctx-a)' in line)
    assert "Warning: display name 'training-prod' is also the name" in shadowed
    assert '`--infra k8s/ctx-a`' in shadowed
    assert 'Warning' not in next(line for line in lines if '(ctx-b)' in line)


@pytest.mark.parametrize('readable', [{'ctx-a', 'ctx-b'}, set()])
def test_context_details_do_not_reveal_a_hidden_shadowing_context(
        monkeypatch, readable):
    """No warning tells the caller of a context they cannot read."""
    lines = _shadowed_context_details(monkeypatch, readable)
    assert any('training-prod (ctx-a): enabled.' in line for line in lines)
    assert not any('Warning' in line for line in lines)


def test_context_details_without_display_names_skip_the_callers_contexts(
        monkeypatch):
    monkeypatch.setattr(sky_clouds.Kubernetes, 'existing_allowed_contexts',
                        staticmethod(lambda: ['ctx-a']))
    monkeypatch.setattr(sky_check.kubernetes_utils, 'get_context_display_names',
                        lambda: {'ctx-other': 'dev'})
    monkeypatch.setattr(
        visibility, 'kubernetes_contexts_for_caller',
        mock.Mock(side_effect=AssertionError('contexts listed')))
    details = sky_check._format_context_details(sky_clouds.Kubernetes(),
                                                show_details=True,
                                                ctx2text={'ctx-a': 'enabled.'})
    assert 'ctx-a: enabled.' in strip_ansi(details)


@pytest.mark.parametrize('is_admin,expected', [
    (True, None),
    (False, {'ctx-a', 'ssh-pool'}),
])
def test_kubernetes_contexts_for_caller(monkeypatch, is_admin, expected):
    monkeypatch.setattr(visibility.permission, 'caller_is_admin',
                        lambda: is_admin)
    monkeypatch.setattr(visibility.common_utils, 'get_current_user',
                        lambda: models.User(id='alice', name='alice'))
    monkeypatch.setattr(visibility.workspaces_core, 'workspaces_for_user',
                        lambda user_id: {'ws-' + user_id: {}})
    targets = {'kubernetes': {'ctx-a'}, 'ssh': {'ssh-pool'}}
    monkeypatch.setattr(
        visibility, 'visible_for_workspaces',
        lambda workspaces, cloud: targets[cloud]
        if workspaces == ['ws-alice'] else set())
    assert visibility.kubernetes_contexts_for_caller() == expected


def test_ssh_details_list_only_allowed_pools():
    # A pool this workspace does not allow may belong to a workspace the
    # caller cannot see, so it is not listed at all.
    with mock.patch.object(sky_clouds.SSH,
                           'get_ssh_node_pool_contexts',
                           return_value=['ssh-a', 'ssh-b', 'ssh-c']), \
         mock.patch('sky.skypilot_config.get_workspace_cloud',
                    return_value={'allowed_node_pools': ['a', 'c']}):
        out = strip_ansi(
            sky_check._format_context_details(  # pylint: disable=protected-access
                sky_clouds.SSH(),
                show_details=True,
                ctx2text={'ssh-a': 'enabled'}))
    assert re.findall(r'[├└]── (\w+):', out) == ['a', 'c']
    assert 'a: enabled' in out
    assert 'c: disabled. Reason: Not set up.' in out
