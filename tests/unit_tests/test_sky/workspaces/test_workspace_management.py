"""Unit tests for workspace management functionality."""

import os
import tempfile
import unittest
from unittest import mock

from sky import exceptions
from sky.skylet import constants
from sky.utils import common_utils
from sky.utils import resource_checker
from sky.utils import schemas
from sky.workspaces import core


class TestWorkspaceManagement(unittest.TestCase):
    """Test workspace management functions."""

    def setUp(self):
        """Set up test fixtures."""
        self.temp_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.temp_dir, 'config.yaml')

        # Sample config
        self.sample_config = {
            'workspaces': {
                'default': {},
                'dev': {
                    'gcp': {
                        'project_id': 'dev-project'
                    }
                },
                'prod': {
                    'aws': {
                        'disabled': True
                    },
                    'gcp': {
                        'project_id': 'prod-project'
                    }
                }
            }
        }

    def tearDown(self):
        """Clean up test fixtures."""
        import shutil
        shutil.rmtree(self.temp_dir)

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock')
    @mock.patch('sky.skypilot_config.reload_config')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    def test_internal_update_workspaces_config(self, mock_update_no_lock,
                                               mock_to_dict, mock_reload,
                                               mock_lock):
        """Test the internal helper for updating workspaces configuration."""
        mock_to_dict.return_value = self.sample_config.copy()

        new_workspaces = {
            'default': {},
            'staging': {
                'gcp': {
                    'project_id': 'staging-project'
                }
            }
        }

        def modifier_fn(workspaces: dict) -> None:
            """Modifier function that replaces workspaces content."""
            workspaces.clear()
            workspaces.update(new_workspaces)

        result = core._update_workspaces_config(modifier_fn)

        # Verify the function called the right methods
        mock_to_dict.assert_called_once()
        # Acquires the distributed config lock and reloads from the backing
        # store inside it (so a stale in-memory read can't clobber).
        mock_lock.assert_called_once()
        mock_reload.assert_called_once()
        mock_update_no_lock.assert_called_once()

        # Verify the written config has the updated workspaces
        written_config = mock_update_no_lock.call_args[0][0]
        self.assertEqual(written_config['workspaces'], new_workspaces)

        # Verify the result
        self.assertEqual(result, new_workspaces)

    @mock.patch('sky.workspaces.core.get_workspaces')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch('sky.workspaces.core._update_workspaces_config')
    def test_update_workspace(self, mock_update_workspaces_config,
                              mock_sky_check, mock_validate_schema,
                              mock_get_schema, mock_check_resources,
                              mock_get_workspaces):
        """Test updating a specific workspace."""
        mock_get_workspaces.return_value = self.sample_config[
            'workspaces'].copy()
        mock_check_resources.return_value = None
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None

        new_config = {
            'gcp': {
                'project_id': 'new-dev-project'
            },
            'aws': {
                'disabled': False
            }
        }

        expected_workspaces = self.sample_config['workspaces'].copy()
        expected_workspaces['dev'] = new_config
        mock_update_workspaces_config.return_value = expected_workspaces

        result = core.update_workspace('dev', new_config)

        # Verify the internal helper was called with a function
        mock_update_workspaces_config.assert_called_once()
        self.assertEqual(result, expected_workspaces)

    @mock.patch('sky.workspaces.core.get_workspaces')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch('sky.workspaces.core._update_workspaces_config')
    def test_create_workspace(self, mock_update_workspaces_config,
                              mock_sky_check, mock_validate_schema,
                              mock_get_schema, mock_get_workspaces):
        """Test creating a new workspace."""
        mock_get_workspaces.return_value = self.sample_config[
            'workspaces'].copy()
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None

        new_config = {'gcp': {'project_id': 'staging-project'}}
        workspaces = self.sample_config['workspaces'].copy()

        def side_effect(modifier_fn):
            modifier_fn(workspaces)
            return workspaces

        mock_update_workspaces_config.side_effect = side_effect

        result = core.create_workspace('staging', new_config)

        # The new workspace is keyed by a generated id and named 'staging'.
        mock_update_workspaces_config.assert_called_once()
        new_ids = set(result) - set(self.sample_config['workspaces'])
        self.assertEqual(len(new_ids), 1)
        new_id = new_ids.pop()
        self.assertRegex(new_id, r'^ws-[0-9a-f]{12}$')
        self.assertEqual(result[new_id], {
            'gcp': {
                'project_id': 'staging-project'
            },
            'name': 'staging'
        })

    @mock.patch('sky.workspaces.core.get_workspaces')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.workspaces.core._update_workspaces_config')
    def test_delete_workspace(self, mock_update_workspaces_config,
                              mock_check_resources, mock_get_workspaces):
        """Test deleting a workspace."""
        mock_get_workspaces.return_value = self.sample_config[
            'workspaces'].copy()
        mock_check_resources.return_value = None

        expected_workspaces = self.sample_config['workspaces'].copy()
        del expected_workspaces['dev']
        mock_update_workspaces_config.return_value = expected_workspaces

        result = core.delete_workspace('dev')

        # Verify the internal helper was called with a function
        mock_update_workspaces_config.assert_called_once()
        self.assertEqual(result, expected_workspaces)

    @mock.patch('sky.workspaces.core.get_workspaces')
    def test_delete_default_workspace_fails(self, mock_get_workspaces):
        """Test deleting the default workspace should fail."""
        mock_get_workspaces.return_value = self.sample_config[
            'workspaces'].copy()

        with self.assertRaises(ValueError) as cm:
            core.delete_workspace(constants.SKYPILOT_DEFAULT_WORKSPACE)

        self.assertIn("Cannot delete the default workspace", str(cm.exception))

    @mock.patch('sky.workspaces.core.get_workspaces')
    def test_delete_nonexistent_workspace_fails(self, mock_get_workspaces):
        """Test deleting a non-existent workspace should fail."""
        mock_get_workspaces.return_value = self.sample_config[
            'workspaces'].copy()

        with self.assertRaises(ValueError) as cm:
            core.delete_workspace('nonexistent')

        self.assertIn("does not exist", str(cm.exception))

    def test_create_workspace_invalid_name(self):
        """Test creating a workspace with invalid name should fail."""
        with self.assertRaises(ValueError) as cm:
            core.create_workspace('', {})

        self.assertIn("non-empty string", str(cm.exception))

    # Tests for new functions
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_compare_workspace_configs_no_changes(self, mock_get_users):
        """Test comparing identical workspace configurations."""
        mock_get_users.return_value = []

        current_config = {
            'gcp': {
                'project_id': 'test-project'
            },
            'aws': {
                'disabled': True
            }
        }
        new_config = current_config.copy()

        result = core._compare_workspace_configs(current_config, new_config)

        # Should detect no changes
        self.assertTrue(result.only_user_access_changes)
        self.assertFalse(result.private_changed)
        self.assertFalse(result.private_old)
        self.assertFalse(result.private_new)
        self.assertFalse(result.allowed_users_changed)
        self.assertEqual(result.removed_users, [])
        self.assertEqual(result.added_users, [])

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_private_changed_to_public(
            self, mock_get_users_for_role, mock_get_users):
        """Test changing workspace from private to public."""
        mock_get_users.side_effect = lambda config, **_kw: (
            ['user1', 'user2'] if config.get('private') else [])
        mock_get_users_for_role.return_value = []
        current_config = {
            'private': True,
            'allowed_users': ['user1', 'user2'],
            'gcp': {
                'project_id': 'test-project'
            }
        }
        new_config = {'private': False, 'gcp': {'project_id': 'test-project'}}

        result = core._compare_workspace_configs(current_config, new_config)

        # Should detect private change and user access changes only
        self.assertTrue(result.only_user_access_changes)
        self.assertTrue(result.private_changed)
        self.assertTrue(result.private_old)
        self.assertFalse(result.private_new)
        self.assertTrue(result.allowed_users_changed)
        self.assertEqual(set(result.allowed_users_old), {'user1', 'user2'})
        self.assertEqual(set(result.allowed_users_new), set())
        self.assertEqual(set(result.removed_users), {'user1', 'user2'})
        self.assertEqual(set(result.added_users), set())

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_private_changed_to_private(
            self, mock_get_users_for_role, mock_get_users):
        """Test changing workspace from public to private."""
        mock_get_users.side_effect = lambda config, **_kw: (
            ['user1', 'user2'] if config.get('private') else [])
        mock_get_users_for_role.return_value = []
        current_config = {
            'private': False,
            'gcp': {
                'project_id': 'test-project'
            }
        }
        new_config = {
            'private': True,
            'allowed_users': ['user1', 'user2'],
            'gcp': {
                'project_id': 'test-project'
            }
        }

        result = core._compare_workspace_configs(current_config, new_config)

        # Should detect private change and user access changes only
        self.assertTrue(result.only_user_access_changes)
        self.assertTrue(result.private_changed)
        self.assertFalse(result.private_old)
        self.assertTrue(result.private_new)
        self.assertTrue(result.allowed_users_changed)
        self.assertEqual(result.allowed_users_old, [])
        self.assertEqual(set(result.allowed_users_new), {'user1', 'user2'})
        self.assertEqual(set(result.removed_users), set())
        self.assertEqual(set(result.added_users), {'user1', 'user2'})

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_allowed_users_changed(
            self, mock_get_users_for_role, mock_get_users):
        """Test changing allowed users without changing private setting."""
        mock_get_users.side_effect = lambda config, **_kw: config.get(
            'allowed_users', [])
        mock_get_users_for_role.return_value = []
        current_config = {
            'private': True,
            'allowed_users': ['user1', 'user2', 'user3'],
            'gcp': {
                'project_id': 'test-project'
            }
        }
        new_config = {
            'private': True,
            'allowed_users': ['user1', 'user4'],
            'gcp': {
                'project_id': 'test-project'
            }
        }

        result = core._compare_workspace_configs(current_config, new_config)

        # Should detect user access changes only
        self.assertTrue(result.only_user_access_changes)
        self.assertFalse(result.private_changed)
        self.assertTrue(result.private_old)
        self.assertTrue(result.private_new)
        self.assertTrue(result.allowed_users_changed)
        self.assertEqual(set(result.allowed_users_old),
                         {'user1', 'user2', 'user3'})
        self.assertEqual(set(result.allowed_users_new), {'user1', 'user4'})
        self.assertEqual(set(result.removed_users), {'user2', 'user3'})
        self.assertEqual(set(result.added_users), {'user4'})

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_compare_workspace_configs_non_user_access_changes(
            self, mock_get_users):
        """Test detecting non-user-access configuration changes."""
        mock_get_users.return_value = []

        current_config = {
            'gcp': {
                'project_id': 'test-project'
            },
            'aws': {
                'disabled': True
            }
        }
        new_config = {
            'gcp': {
                'project_id': 'new-project'
            },  # Changed project
            'aws': {
                'disabled': True
            }
        }

        result = core._compare_workspace_configs(current_config, new_config)

        # Should detect non-user-access changes
        self.assertFalse(result.only_user_access_changes)
        self.assertFalse(result.private_changed)
        self.assertFalse(result.allowed_users_changed)

    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_compare_workspace_configs_read_access_only(
            self, mock_get_users, mock_get_users_for_role):
        """Only read_access changed -> classified as a user-access change.

        read_access is an access-control field like private/allowed_users,
        so changing it alone must not be treated as an "other" (infra) change
        that requires the workspace to have no active resources.
        """
        mock_get_users_for_role.return_value = []
        mock_get_users.return_value = ['user1']

        current_config = {
            'private': True,
            'allowed_users': ['user1'],
            'read_access': 'allowed_users',
        }
        new_config = {
            'private': True,
            'allowed_users': ['user1'],
            'read_access': 'all',
        }

        result = core._compare_workspace_configs(current_config, new_config)

        self.assertTrue(result.only_user_access_changes)
        self.assertFalse(result.private_changed)
        self.assertFalse(result.allowed_users_changed)

    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_compare_workspace_configs_registered_access_only_property(
            self, mock_get_users, mock_get_users_for_role):
        """A plugin-registered access-only property is a user-access change.

        A property registered with ``access_only=True`` controls who may use
        the workspace, like allowed_users, so changing it alone must not be
        treated as an infra change. A property registered without the flag
        still is.
        """
        mock_get_users_for_role.return_value = []
        mock_get_users.return_value = ['user1']
        saved_props = dict(schemas._extra_workspace_properties)
        saved_access = set(schemas._access_only_workspace_properties)

        def restore():
            schemas._extra_workspace_properties.clear()
            schemas._extra_workspace_properties.update(saved_props)
            schemas._access_only_workspace_properties.clear()
            schemas._access_only_workspace_properties.update(saved_access)

        self.addCleanup(restore)
        schemas.register_workspace_property('leads', {'type': 'array'},
                                            access_only=True)
        schemas.register_workspace_property('quota_tier', {'type': 'string'})

        current_config = {'private': True, 'allowed_users': ['user1']}
        new_config = {
            'private': True,
            'allowed_users': ['user1'],
            'leads': ['user1'],
        }
        result = core._compare_workspace_configs(current_config, new_config)
        self.assertTrue(result.only_user_access_changes)
        self.assertFalse(result.allowed_users_changed)

        new_config = {
            'private': True,
            'allowed_users': ['user1'],
            'quota_tier': 'gold',
        }
        result = core._compare_workspace_configs(current_config, new_config)
        self.assertFalse(result.only_user_access_changes)

    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_validate_read_access_change_allowed_with_active_resources(
            self, mock_get_users, mock_get_users_for_role, mock_check_users,
            mock_check_no_active):
        """A read_access-only change is allowed even when the workspace
        has active resources: it removes no member and touches no infra, so it
        must not reach the strict no-active-resources check.
        """
        mock_get_users_for_role.return_value = []
        mock_get_users.return_value = ['user1']
        mock_check_users.return_value = ('', [], {})
        # Simulate active resources: fail loudly if the strict check is reached.
        mock_check_no_active.side_effect = ValueError('has active resources')

        base = {'private': True, 'allowed_users': ['user1']}
        # Both directions must be allowed without raising.
        core._validate_workspace_config_changes('ws', {
            **base, 'read_access': 'allowed_users'
        }, {
            **base, 'read_access': 'all'
        })
        core._validate_workspace_config_changes('ws', {
            **base, 'read_access': 'all'
        }, {
            **base, 'read_access': 'allowed_users'
        })
        mock_check_no_active.assert_not_called()

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_compare_workspace_configs_wildcard_users(self, mock_get_users):
        """Test handling wildcard users in allowed_users."""
        mock_get_users.return_value = ['*']

        current_config = {'private': False, 'allowed_users': ['*']}
        new_config = {'private': True, 'allowed_users': ['user1']}

        # Mock get_workspace_users to return different values for different configs
        def mock_get_users_side_effect(config, **_kw):
            if config.get('allowed_users') == ['*']:
                return ['*']
            else:
                return config.get('allowed_users', [])

        mock_get_users.side_effect = mock_get_users_side_effect

        result = core._compare_workspace_configs(current_config, new_config)

        # Should handle wildcard correctly (convert to empty set)
        self.assertTrue(result.allowed_users_changed)
        self.assertEqual(result.removed_users, [])  # Empty set from wildcard
        self.assertEqual(result.added_users, ['user1'])

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_private_to_public(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when changing from private to public (should allow)."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=True,
            private_old=True,
            private_new=False,
            allowed_users_changed=True,
            allowed_users_old=['user1'],
            allowed_users_new=[],
            removed_users=['user1'],
            added_users=[])

        # Should not raise any exception
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Should not call resource checker since private->public is always allowed
        mock_check_resources.assert_not_called()

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_public_to_private_success(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when changing from public to private (resources belong to allowed users)."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=True,
            private_old=False,
            private_new=True,
            allowed_users_changed=True,
            allowed_users_old=[],
            allowed_users_new=['user1', 'user2'],
            removed_users=[],
            added_users=['user1', 'user2'])

        # Mock that all resources belong to allowed users
        mock_check_resources.return_value = ('', [], {})

        # Should not raise any exception
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Should call resource checker with new allowed users
        mock_check_resources.assert_called_once_with(['user1', 'user2'],
                                                     ['test-workspace'],
                                                     resources=None)

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_public_to_private_failure(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when changing from public to private (unauthorized resources exist)."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=True,
            private_old=False,
            private_new=True,
            allowed_users_new=['user1'],
            removed_users=[],
            added_users=[],
            allowed_users_old=[],
            allowed_users_changed=True,
        )

        # Mock that some resources don't belong to allowed users
        mock_check_resources.return_value = (
            '2 active cluster(s): cluster-1, cluster-2', ['unauthorized-user'
                                                         ], {})

        # Should raise ValueError
        with self.assertRaises(ValueError) as cm:
            core._validate_workspace_config_changes('test-workspace', {}, {})

        self.assertEqual(
            str(cm.exception),
            "Cannot change workspace 'test-workspace' to private because the "
            "user 'unauthorized-user' is not in allowed_users but has 2 "
            'active cluster(s): cluster-1, cluster-2. Please add the user to '
            'allowed_users, or terminate these resources first.')

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_remove_users_failure(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when removing users from allowed_users."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=False,
            private_old=False,
            private_new=False,
            allowed_users_new=['user1'],
            removed_users=['user2'],
            added_users=[],
            allowed_users_old=['user1', 'user2'],
            allowed_users_changed=True,
        )

        # Mock that some resources don't belong to allowed users
        mock_check_resources.return_value = (
            '2 active cluster(s): cluster-1, cluster-2', ['user2'], {
                'user2': 'user2'
            })

        # Should raise ValueError
        with self.assertRaises(ValueError) as cm:
            core._validate_workspace_config_changes('test-workspace', {}, {})

        self.assertEqual(
            str(cm.exception),
            "Cannot remove user 'user2' from workspace 'test-workspace' "
            'because the user has 2 active cluster(s): cluster-1, cluster-2. '
            'Please terminate these resources first, or keep the user in '
            'allowed_users.')

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_public_to_private_multiple_users(
            self, mock_compare_configs, mock_check_resources):
        """Test validation with multiple unauthorized users."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=True,
            private_old=False,
            private_new=True,
            allowed_users_new=['user1'],
            removed_users=[],
            added_users=[],
            allowed_users_old=[],
            allowed_users_changed=True,
        )

        # Mock multiple unauthorized users
        mock_check_resources.return_value = (
            '3 active cluster(s): cluster-1, cluster-2, cluster-3',
            ['user2', 'user3'], {})

        # Should raise ValueError with proper plural form
        with self.assertRaises(ValueError) as cm:
            core._validate_workspace_config_changes('test-workspace', {}, {})

        self.assertEqual(
            str(cm.exception),
            "Cannot change workspace 'test-workspace' to private because the "
            "users 'user2', 'user3' are not in allowed_users but have 3 "
            'active cluster(s): cluster-1, cluster-2, cluster-3. Please add '
            'the users to allowed_users, or terminate these resources first.')

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_private_unknown_owners(
            self, mock_compare_configs, mock_check_resources):
        """Owners missing from the user table still yield a full sentence."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=True,
            private_old=False,
            private_new=True,
            allowed_users_new=['user1'],
            removed_users=[],
            added_users=[],
            allowed_users_old=[],
            allowed_users_changed=True,
        )
        mock_check_resources.return_value = ('1 active cluster(s): c1', [], {})

        with self.assertRaises(ValueError) as cm:
            core._validate_workspace_config_changes('test-workspace', {}, {})

        self.assertEqual(
            str(cm.exception),
            "Cannot change workspace 'test-workspace' to private because "
            'users not in allowed_users have 1 active cluster(s): c1. Please '
            'terminate these resources first.')

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_remove_users_plural(
            self, mock_compare_configs, mock_check_resources):
        """Removing several users that own resources names each of them."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=False,
            private_old=True,
            private_new=True,
            allowed_users_new=['user1'],
            removed_users=['user2', 'user3'],
            added_users=[],
            allowed_users_old=['user1', 'user2', 'user3'],
            allowed_users_changed=True,
        )
        mock_check_resources.return_value = ('2 active sandbox(s): s2, s3',
                                             ['user2', 'user3'], {})

        with self.assertRaises(ValueError) as cm:
            core._validate_workspace_config_changes('test-workspace', {}, {})

        self.assertEqual(
            str(cm.exception),
            "Cannot remove users 'user2', 'user3' from workspace "
            "'test-workspace' because the users have 2 active sandbox(s): s2, "
            's3. Please terminate these resources first, or keep the users in '
            'allowed_users.')

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_removed_users(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when users are removed from allowed_users."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=False,
            allowed_users_changed=True,
            removed_users=['user2', 'user3'],
            added_users=[],
            allowed_users_old=[],
            allowed_users_new=[],
            private_old=False,
            private_new=False)
        mock_check_resources.return_value = ('', [], {})

        # Should not raise any exception
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Should call resource checker for removed users
        mock_check_resources.assert_called_once_with([], ['test-workspace'],
                                                     resources=None,
                                                     owners=['user2', 'user3'])

    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_non_user_access_changes(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when non-user-access configuration changes are made."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=False,
            private_changed=False,
            private_old=False,
            private_new=False,
            allowed_users_changed=False,
            removed_users=[],
            added_users=[],
            allowed_users_old=[],
            allowed_users_new=[],
        )

        # Should not raise any exception
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Should call workspace resource checker
        mock_check_resources.assert_called_once_with(
            [('test-workspace', 'update')], resources=None)

    @mock.patch('sky.utils.resource_checker.check_no_active_resources_for_users'
               )
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_no_removed_users(
            self, mock_compare_configs, mock_check_resources):
        """Test validation when allowed_users changed but no users were removed."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=True,
            private_changed=False,
            allowed_users_changed=True,
            removed_users=[],
            added_users=[],
            allowed_users_old=[],
            allowed_users_new=[],
            private_old=False,
            private_new=False)

        # Should not raise any exception
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Should not call resource checker since no users were removed
        mock_check_resources.assert_not_called()

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_additive_allowed_contexts(
            self, mock_get_users_for_role, mock_get_users):
        """allowed_contexts-only changes are flagged additive or not."""
        mock_get_users.return_value = []
        mock_get_users_for_role.return_value = []

        # Sentinel for "allowed_contexts is absent from the kubernetes block".
        absent = object()

        def k8s_config(allowed_contexts):
            kubernetes = {}
            if allowed_contexts is not absent:
                kubernetes['allowed_contexts'] = allowed_contexts
            return {'kubernetes': kubernetes}

        # (current_contexts, new_contexts, expected_additive)
        cases = [
            (['ctx-a'], ['ctx-a', 'ctx-b'], True),  # append
            (['ctx-a', 'ctx-b'], ['ctx-a'], False),  # removal
            # Reorder keeps the same set, so nothing is stranded -> additive.
            (['ctx-a', 'ctx-b'], ['ctx-b', 'ctx-a'], True),
            (['ctx-a'], 'all', True),  # broaden to all
            ('all', ['ctx-a'], False),  # narrow from all
            (absent, ['ctx-a'], False),  # absent -> list
            (['ctx-a'], absent, False),  # list -> absent
        ]
        for current_contexts, new_contexts, expected in cases:
            with self.subTest(current=current_contexts, new=new_contexts):
                result = core._compare_workspace_configs(
                    k8s_config(current_contexts), k8s_config(new_contexts))
                self.assertEqual(result.additive_allowed_contexts, expected)
                # allowed_contexts changed, so this is never user-access-only.
                self.assertFalse(result.only_user_access_changes)

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_additive_contexts_with_other_changes(
            self, mock_get_users_for_role, mock_get_users):
        """Additive contexts alongside any other change is not additive."""
        mock_get_users.return_value = []
        mock_get_users_for_role.return_value = []

        # Additive contexts but a sibling kubernetes field also changed.
        result = core._compare_workspace_configs(
            {'kubernetes': {
                'allowed_contexts': ['ctx-a'],
                'namespace': 'n1'
            }}, {
                'kubernetes': {
                    'allowed_contexts': ['ctx-a', 'ctx-b'],
                    'namespace': 'n2'
                }
            })
        self.assertFalse(result.additive_allowed_contexts)

        # Additive contexts but a non-kubernetes field also changed.
        result = core._compare_workspace_configs(
            {
                'kubernetes': {
                    'allowed_contexts': ['ctx-a']
                },
                'gcp': {
                    'project_id': 'p1'
                }
            }, {
                'kubernetes': {
                    'allowed_contexts': ['ctx-a', 'ctx-b']
                },
                'gcp': {
                    'project_id': 'p2'
                }
            })
        self.assertFalse(result.additive_allowed_contexts)

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_kubernetes_block_is_none(
            self, mock_get_users_for_role, mock_get_users):
        """A null kubernetes block must not crash and is not additive."""
        mock_get_users.return_value = []
        mock_get_users_for_role.return_value = []

        # `kubernetes: null` in YAML parses to None; must not raise TypeError.
        result = core._compare_workspace_configs(
            {'kubernetes': None},
            {'kubernetes': {
                'allowed_contexts': ['ctx-a']
            }})
        self.assertFalse(result.additive_allowed_contexts)

        result = core._compare_workspace_configs(
            {'kubernetes': {
                'allowed_contexts': ['ctx-a']
            }}, {'kubernetes': None})
        self.assertFalse(result.additive_allowed_contexts)

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_added_user_and_additive_contexts(
            self, mock_get_users_for_role, mock_get_users):
        """Adding a user and a context together is still flagged additive."""
        mock_get_users.side_effect = lambda config, **_kw: config.get(
            'allowed_users', [])
        mock_get_users_for_role.return_value = []

        current_config = {
            'private': True,
            'allowed_users': ['user1'],
            'kubernetes': {
                'allowed_contexts': ['ctx-a']
            }
        }
        new_config = {
            'private': True,
            'allowed_users': ['user1', 'user2'],
            'kubernetes': {
                'allowed_contexts': ['ctx-a', 'ctx-b']
            }
        }

        result = core._compare_workspace_configs(current_config, new_config)

        # User-access was stripped before the context comparison, so the added
        # user does not block additive detection.
        self.assertTrue(result.additive_allowed_contexts)
        self.assertFalse(result.only_user_access_changes)
        self.assertEqual(set(result.added_users), {'user2'})
        self.assertEqual(result.removed_users, [])

    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_compare_workspace_configs_allowed_queues_changes(
            self, mock_get_users_for_role, mock_get_users):
        """An allowed_queues-only change is safe while resources run."""
        mock_get_users.return_value = []
        mock_get_users_for_role.return_value = []

        def cfg(cloud='kubernetes', **quota):
            return {cloud: {'quota': quota}}

        # (current_config, new_config, expected_safe)
        cases = [
            # Adding a queue, or removing the list, is safe.
            (cfg(allowed_queues=['a']), cfg(allowed_queues=['a', 'b']), True),
            (cfg(allowed_queues=['a']), cfg(), True),
            # Dropping a queue, or starting to limit queues, is not.
            (cfg(allowed_queues=['a', 'b']), cfg(allowed_queues=['a']), False),
            ({}, cfg('slurm', allowed_queues=['qos']), False),
            ({
                'kubernetes': None
            }, cfg(allowed_queues=['a']), False),
            # With another change in the same save, it is not safe.
            (cfg(allowed_queues=['a']), {
                'kubernetes': {
                    'namespace': 'ns',
                    'quota': {
                        'allowed_queues': ['a', 'b']
                    }
                }
            }, False),
        ]
        for current_config, new_config, expected in cases:
            with self.subTest(current=current_config, new=new_config):
                result = core._compare_workspace_configs(
                    current_config, new_config)
                self.assertEqual(result.only_user_access_changes, expected)

    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_validate_allowed_queues_change_with_active_resources(
            self, mock_get_users, mock_get_users_for_role, mock_check_users,
            mock_check_no_active):
        """Adding a queue is allowed while the workspace has active resources;
        dropping one is not, even alongside an additive allowed_contexts
        change."""
        mock_get_users_for_role.return_value = []
        mock_get_users.return_value = []
        mock_check_users.return_value = ('', [], {})
        # Simulate active resources: fail loudly if the strict check is reached.
        mock_check_no_active.side_effect = ValueError('has active resources')

        def cfg(allowed_queues, allowed_contexts=('ctx-1',)):
            return {
                'kubernetes': {
                    'allowed_contexts': list(allowed_contexts),
                    'quota': {
                        'allowed_queues': allowed_queues
                    },
                }
            }

        core._validate_workspace_config_changes('ws', cfg(['a']),
                                                cfg(['a', 'b']))
        with self.assertRaisesRegex(ValueError, 'has active resources'):
            core._validate_workspace_config_changes(
                'ws', cfg(['a', 'b']), cfg(['a'], ('ctx-1', 'ctx-2')))

    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_additive_contexts(
            self, mock_compare_configs, mock_check_resources):
        """Additive allowed_contexts changes skip the teardown check."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=False,
            private_changed=False,
            private_old=False,
            private_new=False,
            allowed_users_changed=False,
            allowed_users_old=[],
            allowed_users_new=[],
            removed_users=[],
            added_users=[],
            additive_allowed_contexts=True)

        # Should not raise any exception.
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Additive context changes do not require an empty workspace.
        mock_check_resources.assert_not_called()

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_added_user_and_additive_contexts(
            self, mock_compare_configs, mock_check_resources, mock_check_users):
        """Adding a user and a context together skips all teardown checks."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=False,
            private_changed=False,
            private_old=True,
            private_new=True,
            allowed_users_changed=True,
            allowed_users_old=['user1'],
            allowed_users_new=['user1', 'user2'],
            removed_users=[],
            added_users=['user2'],
            additive_allowed_contexts=True)

        # Should not raise any exception.
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # No removed users -> no user resource check; additive contexts -> no
        # workspace teardown check.
        mock_check_resources.assert_not_called()
        mock_check_users.assert_not_called()

    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_validate_workspace_config_changes_added_user_non_additive_contexts(
            self, mock_compare_configs, mock_check_resources):
        """Adding a user with a non-additive context change keeps the guard."""
        mock_compare_configs.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=False,
            private_changed=False,
            private_old=True,
            private_new=True,
            allowed_users_changed=True,
            allowed_users_old=['user1'],
            allowed_users_new=['user1', 'user2'],
            removed_users=[],
            added_users=['user2'],
            additive_allowed_contexts=False)
        mock_check_resources.return_value = None

        # Should not raise any exception.
        core._validate_workspace_config_changes('test-workspace', {}, {})

        # Non-additive change -> teardown guard still enforced.
        mock_check_resources.assert_called_once_with(
            [('test-workspace', 'update')], resources=None)


class TestWorkspaceNameBackwardCompatibility(unittest.TestCase):
    """Tests that existing workspaces with non-conforming names still work."""

    @mock.patch('sky.skypilot_config.get_nested')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch('sky.workspaces.core._update_workspaces_config')
    def test_update_existing_workspace_with_nonconforming_name(
            self, mock_update_config, mock_sky_check, mock_validate_schema,
            mock_get_schema, mock_check_resources, mock_get_nested):
        """Updating an existing workspace with a non-conforming name should
        succeed because we only validate names on creation."""
        mock_get_nested.return_value = {
            'default': {},
            'My_Old.Workspace': {
                'gcp': {
                    'project_id': 'old-project'
                }
            },
        }
        mock_check_resources.return_value = None
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None
        mock_update_config.return_value = {}

        new_config = {'gcp': {'project_id': 'new-project'}}
        # Should NOT raise InvalidWorkspaceNameError
        core.update_workspace('My_Old.Workspace', new_config)
        mock_update_config.assert_called_once()

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock_path')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.users.permission.permission_service')
    @mock.patch(
        'sky.workspaces.core._validate_workspace_config_changes_with_lock')
    def test_update_config_existing_nonconforming_workspaces_unchanged(
            self, mock_validate_changes, mock_permission, mock_check_resources,
            mock_sky_check, mock_validate_schema, mock_get_schema, mock_to_dict,
            mock_update_no_lock, mock_lock_path):
        """update_config with existing non-conforming workspace names that are
        unchanged should succeed."""
        existing_config = {
            'workspaces': {
                'default': {},
                'Legacy.WS': {
                    'gcp': {
                        'project_id': 'old'
                    }
                },
            }
        }
        mock_to_dict.return_value = existing_config.copy()
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None
        mock_check_resources.return_value = None
        mock_lock_path.return_value = '/tmp/test-lock'

        # Modify the non-conforming workspace's config so it goes through
        # the workspace change validation path (not the early return).
        modified_config = {
            'workspaces': {
                'default': {},
                'Legacy.WS': {
                    'gcp': {
                        'project_id': 'new-project'
                    }
                },
            }
        }
        # Should NOT raise InvalidWorkspaceNameError for existing workspace
        core.update_config(modified_config)

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock_path')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.users.permission.permission_service')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    def test_update_config_adds_new_conforming_workspace(
            self, mock_get_users, mock_permission, mock_check_resources,
            mock_sky_check, mock_validate_schema, mock_get_schema, mock_to_dict,
            mock_update_no_lock, mock_lock_path):
        """update_config adding a new workspace with a valid name should
        succeed."""
        existing_config = {'workspaces': {'default': {},}}
        mock_to_dict.return_value = existing_config.copy()
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None
        mock_check_resources.return_value = None
        mock_lock_path.return_value = '/tmp/test-lock'
        mock_get_users.return_value = []

        new_config = {
            'workspaces': {
                'default': {},
                'my-new-ws': {
                    'gcp': {
                        'project_id': 'test'
                    }
                },
            }
        }
        # Should NOT raise any exception
        core.update_config(new_config)

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock_path')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.users.permission.permission_service')
    def test_update_config_rejects_new_nonconforming_workspace(
            self, mock_permission, mock_check_resources, mock_sky_check,
            mock_validate_schema, mock_get_schema, mock_to_dict,
            mock_update_no_lock, mock_lock_path):
        """update_config adding a new workspace with a non-conforming name
        should fail."""
        existing_config = {'workspaces': {'default': {},}}
        mock_to_dict.return_value = existing_config.copy()
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None
        mock_lock_path.return_value = '/tmp/test-lock'

        new_config = {
            'workspaces': {
                'default': {},
                'Bad.Name': {
                    'gcp': {
                        'project_id': 'test'
                    }
                },
            }
        }
        with self.assertRaises(exceptions.InvalidWorkspaceNameError):
            core.update_config(new_config)


class TestUpdateConfigDoesNotRunCheckInline(unittest.TestCase):
    """update_config must not call sky.check.check; the API route schedules
    it as a separate request gated on the save succeeding."""

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock_path')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.utils.schemas.get_config_schema')
    @mock.patch('sky.utils.common_utils.validate_schema')
    @mock.patch('sky.check.check')
    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    @mock.patch('sky.users.permission.permission_service')
    def test_update_config_returns_without_sky_check(
            self, mock_permission, mock_check_resources, mock_sky_check,
            mock_validate_schema, mock_get_schema, mock_to_dict,
            mock_update_no_lock, mock_lock_path):
        del mock_permission
        mock_to_dict.return_value = {'workspaces': {'default': {}}}
        mock_get_schema.return_value = {
            'properties': {
                'workspaces': {
                    'additionalProperties': {}
                }
            }
        }
        mock_validate_schema.return_value = None
        mock_check_resources.return_value = None
        mock_lock_path.return_value = '/tmp/test-lock'

        new_config = {'workspaces': {'default': {}}, 'gcp': {'project_id': 'p'}}
        result = core.update_config(new_config)

        self.assertEqual(result, new_config)
        mock_update_no_lock.assert_called_once()
        mock_sky_check.assert_not_called()


class TestUpdateConfigFetchesResourcesOnce(unittest.TestCase):
    """Changed and deleted workspaces share one active-resource fetch."""

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock_path',
                return_value='/tmp/test-lock')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.utils.schemas.get_config_schema', return_value={})
    @mock.patch('sky.utils.common_utils.validate_schema', return_value=None)
    @mock.patch('sky.users.permission.permission_service')
    @mock.patch('sky.workspaces.core.locks.get_lock')
    @mock.patch('sky.workspaces.core._validate_workspace_config')
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_one_fetch_for_every_checked_workspace(self, mock_compare, *_):
        mock_compare.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=False,
            private_changed=False,
            private_old=False,
            private_new=False,
            allowed_users_changed=False,
            allowed_users_old=[],
            allowed_users_new=[],
            removed_users=[],
            added_users=[],
            additive_allowed_contexts=False)
        current = {
            'workspaces': {
                'default': {},
                'a': {
                    'gcp': {
                        'project_id': 'p1'
                    }
                },
                'b': {
                    'gcp': {
                        'project_id': 'p1'
                    }
                },
                'c': {},
                'unchanged': {},
            }
        }
        new = {
            'workspaces': {
                'default': {},
                'a': {
                    'gcp': {
                        'project_id': 'p2'
                    }
                },
                'b': {
                    'gcp': {
                        'project_id': 'p2'
                    }
                },
                'unchanged': {},
            }
        }
        core.skypilot_config.to_dict.return_value = current
        with mock.patch(
                'sky.utils.resource_checker.'
                '_get_active_resources_for_workspaces',
                return_value=([], [], [])) as mock_fetch:
            core.update_config(new)
        mock_fetch.assert_called_once()
        self.assertEqual(sorted(mock_fetch.call_args.args[0]), ['a', 'b', 'c'])

    @mock.patch('sky.skypilot_config.get_skypilot_config_lock_path',
                return_value='/tmp/test-lock')
    @mock.patch('sky.skypilot_config.update_api_server_config_no_lock')
    @mock.patch('sky.skypilot_config.to_dict')
    @mock.patch('sky.utils.schemas.get_config_schema', return_value={})
    @mock.patch('sky.utils.common_utils.validate_schema', return_value=None)
    @mock.patch('sky.users.permission.permission_service')
    def test_no_fetch_without_a_workspace_change(self, *_):
        core.skypilot_config.to_dict.return_value = {
            'workspaces': {
                'default': {}
            }
        }
        with mock.patch('sky.utils.resource_checker.'
                        '_get_active_resources_for_workspaces') as mock_fetch:
            core.update_config({
                'workspaces': {
                    'default': {}
                },
                'gcp': {
                    'project_id': 'p'
                }
            })
        mock_fetch.assert_not_called()


_ABSENT = object()


def _k8s(contexts=_ABSENT, **kubernetes):
    if contexts is not _ABSENT:
        kubernetes['allowed_contexts'] = contexts
    return {'kubernetes': kubernetes}


def _row(name, contexts, **extra):
    return {
        'name': name,
        'workspace': 'ws',
        'user_hash': 'alice',
        'k8s_contexts': contexts,
        **extra
    }


@mock.patch('sky.workspaces.utils.get_workspace_users', return_value=[])
@mock.patch('sky.users.permission.permission_service.get_users_for_role',
            return_value=[])
class TestNarrowAllowedContexts(unittest.TestCase):
    """Narrowing kubernetes.allowed_contexts checks resource placement."""

    def test_classification(self, *_):
        cases = [
            (_k8s(), _k8s(['a']), ['a']),
            (_k8s(['a', 'b']), _k8s(['a']), ['a']),
            (_k8s('all'), _k8s(['a']), ['a']),
            ({}, _k8s(['a']), ['a']),
            (_k8s(['a']), _k8s([]), []),
            # Additive, unchanged, or not an explicit list: not narrowed.
            (_k8s(['a']), _k8s(['a', 'b']), None),
            (_k8s(['a']), _k8s(['a']), None),
            (_k8s(['a']), _k8s(), None),
            (_k8s(), _k8s('all'), None),
            # Any other non-access change keeps the full check.
            (_k8s(['a', 'b']), _k8s(['a'], namespace='ns'), None),
            (_k8s(['a', 'b']), dict(_k8s(['a']), aws={'disabled': True}), None),
            # Dropping a queue keeps the full check.
            (dict(_k8s(['a', 'b']),
                  slurm={'quota': {
                      'allowed_queues': ['q1', 'q2']
                  }}),
             dict(_k8s(['a']), slurm={'quota': {
                 'allowed_queues': ['q1']
             }}), None),
        ]
        for current, new, expected in cases:
            with self.subTest(current=current, new=new):
                result = core._compare_workspace_configs(current, new)
                self.assertEqual(result.narrowed_allowed_contexts, expected)

    @mock.patch(
        'sky.utils.resource_checker.check_no_active_resources_for_workspaces')
    def test_allowed_when_nothing_runs_on_a_removed_context(
            self, mock_full_check, *_):
        snapshot = resource_checker.ResourceSnapshot(
            [_row('train-a', ['a']), _row('aws', [])],
            [_row('1', [], job_id=1)], [_row('vol', ['a'], kind='volume')])
        core._validate_workspace_config_changes('ws',
                                                _k8s(),
                                                _k8s(['a']),
                                                resources=snapshot)
        mock_full_check.assert_not_called()

    def test_blocks_only_on_resources_on_a_removed_context(self, *_):
        snapshot = resource_checker.ResourceSnapshot(
            [_row('train-a', ['a']),
             _row('train-b', ['b'])], [_row('7', ['a'], job_id=7)])
        with self.assertRaises(ValueError) as e:
            core._validate_workspace_config_changes('ws',
                                                    _k8s(['a', 'b']),
                                                    _k8s(['a']),
                                                    resources=snapshot)
        message = str(e.exception)
        self.assertIn("1 active cluster(s): train-b on context(s) 'b'", message)
        self.assertNotIn('train-a', message)
        self.assertNotIn('managed job', message)

    def test_unknown_placement_blocks(self, *_):
        snapshot = resource_checker.ResourceSnapshot([], [], [{
            'name': 'dev-1',
            'workspace': 'ws',
            'user_hash': 'alice',
            'kind': 'devspace'
        }])
        with self.assertRaisesRegex(ValueError, 'devspace.*dev-1.*unknown'):
            core._validate_workspace_config_changes('ws',
                                                    _k8s(),
                                                    _k8s(['a']),
                                                    resources=snapshot)

    def test_going_public_still_checks_placement(self, *_):
        # The private -> public branch returns early; the placement check
        # must run before it.
        snapshot = resource_checker.ResourceSnapshot([_row('train-b', ['b'])],
                                                     [])
        with self.assertRaisesRegex(ValueError, 'train-b'):
            core._validate_workspace_config_changes('ws',
                                                    dict(_k8s(['a', 'b']),
                                                         private=True),
                                                    dict(_k8s(['a']),
                                                         private=False),
                                                    resources=snapshot)

    @mock.patch(
        'sky.utils.resource_checker.check_users_workspaces_active_resources',
        return_value=('1 active cluster(s): bob-c', ['bob'], {}))
    @mock.patch('sky.workspaces.core._compare_workspace_configs')
    def test_removed_user_is_still_checked(self, mock_compare, mock_users, *_):
        mock_compare.return_value = core.WorkspaceConfigComparison(
            only_user_access_changes=False,
            private_changed=False,
            private_old=True,
            private_new=True,
            allowed_users_changed=True,
            allowed_users_old=['alice', 'bob'],
            allowed_users_new=['alice'],
            removed_users=['bob'],
            added_users=[],
            narrowed_allowed_contexts=['a'])
        snapshot = resource_checker.ResourceSnapshot([_row('c', ['a'])], [])
        with self.assertRaisesRegex(ValueError, "Cannot remove user 'bob'"):
            core._validate_workspace_config_changes('ws', {}, {},
                                                    resources=snapshot)
        mock_users.assert_called_once()


if __name__ == '__main__':
    unittest.main()
