"""Unit tests for per-resource cluster write-permission checks.

Covers ``workspaces_core.check_cluster_write_permission``, which gates a
mutating operation on an *existing* cluster by that cluster's own workspace
(rather than the caller's active workspace). See
https://github.com/skypilot-org/skypilot/issues/8072.
"""

import unittest
from unittest import mock

from sky import exceptions
from sky import models
from sky.server import server
from sky.utils import common
from sky.workspaces import core as workspaces_core


class TestCheckClusterWritePermission(unittest.TestCase):
    """Test check_cluster_write_permission."""

    def setUp(self):
        self.user = models.User(id='user1', name='alice')

    @mock.patch('sky.users.permission.permission_service.'
                'check_workspace_permission')
    @mock.patch('sky.global_user_state.get_cluster_workspace')
    def test_denied_when_not_member_of_cluster_workspace(
            self, mock_get_ws, mock_check):
        """A user who cannot access the cluster's workspace is rejected."""
        mock_get_ws.return_value = 'ws-b'
        mock_check.return_value = False  # not a member of ws-b

        with self.assertRaises(exceptions.PermissionDeniedError) as e:
            workspaces_core.check_cluster_write_permission(
                self.user, 'other-users-cluster')
        # The user named the cluster; its workspace may be hidden from them.
        self.assertIn("'other-users-cluster'", str(e.exception))
        self.assertNotIn('ws-b', str(e.exception))

        # The check must consult the *cluster's* workspace, not the active one.
        mock_get_ws.assert_called_once_with('other-users-cluster')
        mock_check.assert_called_once_with('user1', 'ws-b', action='write')

    @mock.patch('sky.users.permission.permission_service.'
                'check_workspace_permission')
    @mock.patch('sky.global_user_state.get_cluster_workspace')
    def test_allowed_when_member_of_cluster_workspace(self, mock_get_ws,
                                                      mock_check):
        """A member of the cluster's workspace passes."""
        mock_get_ws.return_value = 'ws-a'
        mock_check.return_value = True

        # Should not raise.
        workspaces_core.check_cluster_write_permission(self.user, 'my-cluster')
        mock_check.assert_called_once_with('user1', 'ws-a', action='write')

    @mock.patch('sky.users.permission.permission_service.'
                'check_workspace_permission')
    @mock.patch('sky.global_user_state.get_cluster_workspace')
    def test_unknown_cluster_is_not_rejected(self, mock_get_ws, mock_check):
        """A missing cluster leaves not-found handling to the caller.

        There is no workspace to enforce, so the permission service must not
        be consulted and no error is raised here.
        """
        mock_get_ws.return_value = None

        workspaces_core.check_cluster_write_permission(self.user, 'nonexistent')
        mock_check.assert_not_called()


def _agent_name_check(name):
    return name.startswith('agent-')


@mock.patch.object(common, '_SERVER_OWNED_CLUSTER_CHECKS', [_agent_name_check])
@mock.patch('sky.users.permission.permission_service.'
            'check_workspace_permission',
            return_value=True)
@mock.patch('sky.global_user_state.get_cluster_workspace', return_value='ws-a')
class TestServerOwnedClusterWritePermission(unittest.TestCase):
    """Server-owned clusters (controllers, plugin-registered names) are
    admin-only, even for members of their workspace."""

    def setUp(self):
        self.user = models.User(id='user1', name='alice')

    def test_non_admin_denied(self, mock_get_ws, mock_check):
        for name in ('sky-jobs-controller-abc', 'sky-serve-controller-abc',
                     'agent-1'):
            with self.subTest(name=name), \
                    mock.patch('sky.users.permission.is_admin',
                               return_value=False) as mock_is_admin:
                with self.assertRaises(exceptions.PermissionDeniedError) as e:
                    workspaces_core.check_cluster_write_permission(
                        self.user, name)
                self.assertIn('managed by the API server', str(e.exception))
                mock_is_admin.assert_called_once_with('user1')

    def test_non_admin_denied_without_cluster_record(self, mock_get_ws,
                                                     mock_check):
        """By name, so a non-admin cannot take the name before the server."""
        mock_get_ws.return_value = None
        with mock.patch('sky.users.permission.is_admin', return_value=False):
            with self.assertRaises(exceptions.PermissionDeniedError):
                workspaces_core.check_cluster_write_permission(
                    self.user, 'agent-1')

    def test_admin_allowed(self, mock_get_ws, mock_check):
        for name in ('sky-jobs-controller-abc', 'agent-1'):
            with self.subTest(name=name), \
                    mock.patch('sky.users.permission.is_admin',
                               return_value=True):
                workspaces_core.check_cluster_write_permission(self.user, name)

    def test_user_cluster_skips_role_lookup(self, mock_get_ws, mock_check):
        with mock.patch('sky.users.permission.is_admin') as mock_is_admin:
            workspaces_core.check_cluster_write_permission(
                self.user, 'my-cluster')
        mock_is_admin.assert_not_called()
        mock_check.assert_called_once_with('user1', 'ws-a', action='write')


class TestServerOwnedClusterRegistry(unittest.TestCase):

    def setUp(self):
        # A fresh list per test, so registrations do not leak between tests.
        patcher = mock.patch.object(common, '_SERVER_OWNED_CLUSTER_CHECKS', [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_register_is_idempotent(self):
        check = mock.Mock(return_value=False)
        common.register_server_owned_cluster_check(check)
        common.register_server_owned_cluster_check(check)
        common.is_server_owned_cluster('my-cluster')
        check.assert_called_once_with('my-cluster')

    def test_registered_check_marks_names(self):
        common.register_server_owned_cluster_check(_agent_name_check)
        self.assertTrue(common.is_server_owned_cluster('agent-1'))
        self.assertFalse(common.is_server_owned_cluster('my-cluster'))

    def test_controllers_are_built_in(self):
        for name in ('sky-jobs-controller-x', 'sky-serve-controller-x'):
            with self.subTest(name=name):
                self.assertTrue(common.is_server_owned_cluster(name))


class TestCheckClusterReadPermission(unittest.TestCase):
    """The read gate (`server._check_cluster_read_permission`) names the
    cluster the user typed, never its workspace's id."""

    @mock.patch('sky.server.common.refresh_workspace_state_for_sync_handler')
    @mock.patch('sky.users.permission.permission_service.'
                'check_workspace_permission',
                return_value=False)
    @mock.patch('sky.global_user_state.get_cluster_workspace',
                return_value='ws-0123456789ab')
    def test_denial_names_the_cluster_not_its_workspace(self, *_):
        user = models.User(id='user1', name='alice')
        with self.assertRaises(exceptions.PermissionDeniedError) as ctx:
            server._check_cluster_read_permission(user, 'c1')  # pylint: disable=protected-access
        self.assertIn("'c1'", str(ctx.exception))
        self.assertNotIn('ws-0123456789ab', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
