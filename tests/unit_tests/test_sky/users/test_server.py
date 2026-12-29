"""Unit tests for the users server endpoints."""

import contextlib
import hashlib
import os
from unittest import mock

import casbin
import fastapi
import pytest
import sqlalchemy
import sqlalchemy_adapter
import yaml

from sky import exceptions
from sky import global_user_state
from sky import models
from sky import skypilot_config
from sky.server import common as server_common
from sky.server import plugin_hooks
from sky.server.requests import payloads
from sky.skylet import constants
from sky.users import permission
from sky.users import rbac
from sky.users import server
from sky.utils import common
from sky.utils import common_utils
from sky.workspaces import utils as workspaces_utils


class TestGetUserType:
    """Test class for get_user_type function."""

    def test_service_account_user(self):
        """Test that service account users return 'sa' type."""
        # Service accounts have IDs starting with "sa-"
        user = models.User(id='sa-test-token', name='test-service-account')
        result = server.get_user_type(user)
        assert result == models.UserType.SA.value

    def test_server_id_system_user(self):
        """Test that SERVER_ID user returns 'system' type."""
        user = models.User(id=common.SERVER_ID, name='Server')
        result = server.get_user_type(user)
        assert result == models.UserType.SYSTEM.value

    def test_skypilot_system_user(self):
        """Test that SKYPILOT_SYSTEM_USER_ID user returns 'system' type."""
        user = models.User(id=constants.SKYPILOT_SYSTEM_USER_ID, name='System')
        result = server.get_user_type(user)
        assert result == models.UserType.SYSTEM.value

    def test_basic_auth_user_with_password(self):
        """Test that users with password return 'basic' type."""
        user = models.User(id='user123', name='alice', password='hashed_pw')
        result = server.get_user_type(user)
        assert result == models.UserType.BASIC.value

    def test_sso_user_with_email(self):
        """Test that users with email in name return 'sso' type."""
        user = models.User(id='user456', name='alice@example.com')
        result = server.get_user_type(user)
        assert result == models.UserType.SSO.value

    def test_legacy_user_default(self):
        """Test that users without special attributes return 'legacy' type."""
        user = models.User(id='user789', name='bob')
        result = server.get_user_type(user)
        assert result == models.UserType.LEGACY.value

    def test_legacy_user_with_none_password(self):
        """Test that users with None password return appropriate type."""
        user = models.User(id='user789', name='bob', password=None)
        result = server.get_user_type(user)
        assert result == models.UserType.LEGACY.value

    def test_priority_service_account_over_system(self):
        """Test that service account check takes priority."""
        # Even if ID matches system user pattern, SA prefix should take priority
        user = models.User(id='sa-system', name='service')
        result = server.get_user_type(user)
        assert result == models.UserType.SA.value

    def test_priority_system_over_basic(self):
        """Test that system user check takes priority over basic auth."""
        # System user with password should still be system type
        user = models.User(id=common.SERVER_ID,
                           name='Server',
                           password='some_pw')
        result = server.get_user_type(user)
        assert result == models.UserType.SYSTEM.value

    def test_priority_basic_over_sso(self):
        """Test that basic auth check takes priority over SSO."""
        # User with both password and email should be basic type
        user = models.User(id='user123',
                           name='alice@example.com',
                           password='hashed_pw')
        result = server.get_user_type(user)
        assert result == models.UserType.BASIC.value

    def test_priority_sso_over_legacy(self):
        """Test that SSO check takes priority over legacy."""
        # User with email but no password should be SSO type
        user = models.User(id='user123', name='alice@company.org')
        result = server.get_user_type(user)
        assert result == models.UserType.SSO.value

    def test_user_with_empty_name(self):
        """Test user with empty name returns legacy type."""
        user = models.User(id='user123', name='')
        result = server.get_user_type(user)
        assert result == models.UserType.LEGACY.value

    def test_user_with_none_name(self):
        """Test user with None name returns legacy type."""
        user = models.User(id='user123', name=None)
        result = server.get_user_type(user)
        assert result == models.UserType.LEGACY.value


@pytest.fixture
def mock_users():
    """Create mock users for testing."""
    user1 = models.User(id='user1', name='Alice')
    user2 = models.User(id='user2', name='Bob')
    user3 = models.User(id='user3', name='Charlie')
    return [user1, user2, user3]


@pytest.fixture
def mock_request():
    """Create a mock FastAPI request."""
    request = mock.MagicMock(spec=fastapi.Request)
    request.state = mock.MagicMock()
    return request


class TestDefaultRoleFreshness:
    """Main-process sync handlers must reload config before resolving
    `rbac.default_role`, so an admin's runtime change to the default role takes
    effect without an API-server restart.

    Each test seeds a stale in-memory default ('user') and makes a reload pick up
    the fresh value ('viewer'). Reverting the handler's `safe_reload_config()`
    call makes the assertion see the stale 'user' and fail.
    """

    def _patch_common(self, monkeypatch, state):

        def fake_reload():
            state['role'] = 'viewer'

        monkeypatch.setattr(server.skypilot_config, 'safe_reload_config',
                            fake_reload)
        monkeypatch.setattr(server.rbac, 'get_default_role',
                            lambda: state['role'])
        monkeypatch.setattr(server.rbac, 'get_supported_roles',
                            lambda: ['admin', 'user', 'viewer'])
        monkeypatch.setattr(server.global_user_state, 'get_user_by_name',
                            lambda name: None)
        monkeypatch.setattr(server.global_user_state, 'add_or_update_user',
                            lambda user, **kwargs: True)
        monkeypatch.setattr(server.server_common.crypt_ctx, 'hash',
                            lambda pw: 'hashed')
        monkeypatch.setattr(server, '_user_lock',
                            lambda user_id: contextlib.nullcontext())

    def test_user_create_reloads_before_resolving_default_role(
            self, monkeypatch):
        state = {'role': 'user'}
        self._patch_common(monkeypatch, state)
        captured = {}
        monkeypatch.setattr(server.permission.permission_service, 'update_role',
                            lambda user_id, role: captured.update(role=role))

        server.user_create(
            payloads.UserCreateBody(username='alice', password='pw'))

        assert captured['role'] == 'viewer'

    def test_user_import_reloads_before_resolving_default_role(
            self, monkeypatch):
        state = {'role': 'user'}
        self._patch_common(monkeypatch, state)
        # Password is plain text -> handler hashes it (identify returns None).
        monkeypatch.setattr(server.server_common.crypt_ctx, 'identify',
                            lambda pw: None)
        captured = []
        monkeypatch.setattr(server.permission.permission_service, 'update_role',
                            lambda user_id, role: captured.append(role))

        # CSV row leaves role empty -> falls back to the default role.
        csv_content = 'username,password,role\nalice,pw,\n'
        server.user_import(payloads.UserImportBody(csv_content=csv_content))

        assert captured == ['viewer']

    def test_get_default_user_role_reloads_before_resolving(self, monkeypatch):
        state = {'role': 'user'}
        self._patch_common(monkeypatch, state)

        assert server.get_default_user_role() == {'role': 'viewer'}


class TestUsersEndpoints:
    """Test class for users server endpoints."""

    @mock.patch('sky.global_user_state.get_all_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @pytest.mark.asyncio
    async def test_users_endpoint_success(self, mock_get_users_for_role,
                                          mock_get_all_users, mock_users,
                                          mock_request):
        """Test successful GET /users endpoint."""
        # Setup
        mock_request.state.auth_user = None
        mock_get_all_users.return_value = mock_users

        def mock_users_for_role_side_effect(role):
            role_mappings = {
                'admin': ['user1'],  # Alice has admin role
                'user': ['user2'],  # Bob has user role
                # Charlie (user3) has no roles
            }
            return role_mappings.get(role, [])

        mock_get_users_for_role.side_effect = mock_users_for_role_side_effect

        # Execute
        result = server.users(mock_request)

        # Verify
        assert len(result) == 3
        assert result[0] == {
            'id': 'user1',
            'name': 'Alice',
            'role': 'admin',
            'created_at': None,
            'user_type': 'legacy',
        }
        assert result[1] == {
            'id': 'user2',
            'name': 'Bob',
            'role': 'user',
            'created_at': None,
            'user_type': 'legacy',
        }
        assert result[2] == {
            'id': 'user3',
            'name': 'Charlie',
            'role': '',
            'created_at': None,
            'user_type': 'legacy',
        }

        # Verify function calls
        mock_get_all_users.assert_called_once()
        # Should call get_users_for_role for each supported role:
        # admin, user, viewer.
        assert mock_get_users_for_role.call_count == 3
        mock_get_users_for_role.assert_any_call('admin')
        mock_get_users_for_role.assert_any_call('user')
        mock_get_users_for_role.assert_any_call('viewer')

    @mock.patch('sky.global_user_state.get_all_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @pytest.mark.asyncio
    async def test_users_endpoint_empty(self, mock_get_users_for_role,
                                        mock_get_all_users, mock_request):
        """Test GET /users endpoint with no users."""
        # Setup
        mock_request.state.auth_user = None
        mock_get_all_users.return_value = []
        mock_get_users_for_role.return_value = []

        # Execute
        result = server.users(mock_request)

        # Verify
        assert result == []
        mock_get_all_users.assert_called_once()
        # Should still call get_users_for_role for each supported role even with no users
        assert mock_get_users_for_role.call_count == 3  # admin, user, viewer

    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_get_current_user_role_authenticated_user(
            self, mock_get_user_roles, mock_request):
        """Test GET /users/role endpoint with authenticated user."""
        # Setup
        test_user = models.User(id='test_user', name='Test User')
        mock_request.state.auth_user = test_user
        mock_get_user_roles.return_value = ['admin']

        # Execute
        result = server.get_current_user_role(mock_request)

        # Verify
        assert result == {
            'id': 'test_user',
            'name': 'Test User',
            'role': 'admin'
        }
        mock_get_user_roles.assert_called_once_with('test_user')

    @pytest.mark.parametrize(
        'roles', [['admin', 'user'], ['user', 'admin'], ['viewer', 'admin']])
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    def test_get_current_user_role_multiple_roles_least_privileged(
            self, mock_get_user_roles, mock_request, roles):
        """With several roles, report the least privileged, whatever the order."""
        mock_request.state.auth_user = models.User(id='u', name='U')
        mock_get_user_roles.return_value = roles
        expected = 'viewer' if 'viewer' in roles else 'user'
        assert server.get_current_user_role(mock_request)['role'] == expected

    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_get_current_user_role_authenticated_user_no_roles(
            self, mock_get_user_roles, mock_request):
        """Test GET /users/role endpoint with authenticated user who has no roles."""
        # Setup
        test_user = models.User(id='test_user', name='Test User')
        mock_request.state.auth_user = test_user
        mock_get_user_roles.return_value = []

        # Execute
        result = server.get_current_user_role(mock_request)

        # Verify
        assert result == {'id': 'test_user', 'name': 'Test User', 'role': ''}
        mock_get_user_roles.assert_called_once_with('test_user')

    @pytest.mark.asyncio
    async def test_get_current_user_role_no_auth_user(self, mock_request):
        """Test GET /users/role endpoint with no authenticated user."""
        # Setup
        mock_request.state.auth_user = None

        # Execute
        result = server.get_current_user_role(mock_request)

        # Verify - should return admin role when no auth user
        assert result == {
            'id': '',
            'name': '',
            'role': rbac.RoleName.ADMIN.value
        }

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.global_user_state.set_user_password')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @pytest.mark.asyncio
    async def test_password_update_of_a_user_deleted_meanwhile_fails(
            self, mock_update_role, mock_set_user_password, mock_get_user,
            mock_get_supported_roles, mock_request):
        """The password write finds no user; nothing is written."""
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_user.return_value = models.User(id='test_user', name='Test')
        mock_set_user_password.return_value = False
        mock_request.state.auth_user = None

        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(
                mock_request,
                payloads.UserUpdateBody(user_id='test_user',
                                        role='admin',
                                        password='new-password'))
        assert exc_info.value.status_code == 400
        mock_update_role.assert_not_called()

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @pytest.mark.asyncio
    async def test_user_update_of_a_user_deleted_meanwhile_fails(
            self, mock_update_role, mock_get_user, mock_get_supported_roles,
            mock_request):
        """The user is deleted after the lookup; the role write skips it."""
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_user.return_value = models.User(id='test_user', name='Test')
        mock_update_role.return_value = False
        mock_request.state.auth_user = None

        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(
                mock_request,
                payloads.UserUpdateBody(user_id='test_user', role='admin'))
        assert exc_info.value.status_code == 400

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @pytest.mark.asyncio
    async def test_user_update_success_update_role(self, mock_update_role,
                                                   mock_get_user,
                                                   mock_get_supported_roles,
                                                   mock_request):
        """Test successful POST /users/update endpoint."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        test_user = models.User(id='test_user', name='Test User')
        mock_get_user.return_value = test_user
        mock_request.state.auth_user = None

        update_body = payloads.UserUpdateBody(user_id='test_user', role='admin')

        # Execute
        result = server.user_update(mock_request, update_body)

        # Verify
        assert result is None  # Function returns None on success
        mock_get_user.assert_called_once_with('test_user')
        mock_update_role.assert_called_once_with('test_user',
                                                 'admin',
                                                 existing_user_only=True)

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.global_user_state.set_user_password')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @pytest.mark.asyncio
    async def test_user_update_success(self, mock_update_role,
                                       mock_set_user_password, mock_get_user,
                                       mock_get_supported_roles, mock_request):
        """Test successful POST /users/update endpoint."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        test_user = models.User(id='test_user',
                                name='Test User',
                                password='old_password')
        mock_get_user.return_value = test_user
        mock_request.state.auth_user = None
        new_password = 'new_password'

        update_body = payloads.UserUpdateBody(user_id='test_user',
                                              role='admin',
                                              password=new_password)

        # Execute
        result = server.user_update(mock_request, update_body)

        # Verify
        assert result is None  # Function returns None on success
        mock_get_supported_roles.assert_called_once()
        mock_get_user.assert_called_once_with('test_user')
        mock_update_role.assert_called_once_with('test_user',
                                                 'admin',
                                                 existing_user_only=True)
        user_id, password_hash = mock_set_user_password.call_args.args
        assert user_id == 'test_user'
        assert server_common.crypt_ctx.identify(password_hash) is not None
        assert password_hash != new_password

    @mock.patch('sky.users.rbac.get_supported_roles')
    @pytest.mark.asyncio
    async def test_user_update_invalid_role(self, mock_get_supported_roles,
                                            mock_request):
        """Test POST /users/update endpoint with invalid role."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_request.state.auth_user = None

        update_body = payloads.UserUpdateBody(user_id='test_user',
                                              role='invalid_role')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)

        assert exc_info.value.status_code == 400
        assert 'Invalid role: invalid_role' in str(exc_info.value.detail)
        mock_get_supported_roles.assert_called_once()

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @pytest.mark.asyncio
    async def test_user_update_user_not_found(self, mock_get_user,
                                              mock_get_supported_roles,
                                              mock_request):
        """Test POST /users/update endpoint with non-existent user."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_user.return_value = None
        mock_request.state.auth_user = None

        update_body = payloads.UserUpdateBody(user_id='nonexistent_user',
                                              role='admin')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)

        assert exc_info.value.status_code == 400
        assert 'User nonexistent_user does not exist' in str(
            exc_info.value.detail)
        mock_get_supported_roles.assert_called_once()
        mock_get_user.assert_called_once_with('nonexistent_user')

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @pytest.mark.asyncio
    async def test_user_update_update_role_exception(self, mock_update_role,
                                                     mock_get_user,
                                                     mock_get_supported_roles,
                                                     mock_request):
        """Test POST /users/update endpoint when update_role raises exception."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        test_user = models.User(id='test_user', name='Test User')
        mock_get_user.return_value = test_user
        mock_update_role.side_effect = Exception('Database error')
        mock_request.state.auth_user = None

        update_body = payloads.UserUpdateBody(user_id='test_user', role='admin')

        # Execute & Verify
        with pytest.raises(Exception) as exc_info:
            server.user_update(mock_request, update_body)

        assert 'Database error' in str(exc_info.value)
        mock_get_supported_roles.assert_called_once()
        mock_get_user.assert_called_once_with('test_user')
        mock_update_role.assert_called_once_with('test_user',
                                                 'admin',
                                                 existing_user_only=True)

    @mock.patch('sky.global_user_state.get_all_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @pytest.mark.asyncio
    async def test_users_endpoint_with_multiple_roles(self,
                                                      mock_get_users_for_role,
                                                      mock_get_all_users,
                                                      mock_users, mock_request):
        """Test GET /users endpoint when user has multiple roles."""
        # Setup
        mock_request.state.auth_user = None
        mock_get_all_users.return_value = mock_users

        def mock_users_for_role_side_effect(role):
            role_mappings = {
                'admin': ['user1'],  # Alice has admin role
                'user': ['user2', 'user3'],  # Bob and Charlie have user role
            }
            return role_mappings.get(role, [])

        mock_get_users_for_role.side_effect = mock_users_for_role_side_effect

        # Execute
        result = server.users(mock_request)

        assert len(result) == 3
        assert result[0] == {
            'id': 'user1',
            'name': 'Alice',
            'role': 'admin',
            'created_at': None,
            'user_type': 'legacy',
        }
        assert result[1] == {
            'id': 'user2',
            'name': 'Bob',
            'role': 'user',
            'created_at': None,
            'user_type': 'legacy',
        }
        assert result[2] == {
            'id': 'user3',
            'name': 'Charlie',
            'role': 'user',
            'created_at': None,
            'user_type': 'legacy',
        }

    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_get_current_user_role_multiple_roles(self,
                                                        mock_get_user_roles,
                                                        mock_request):
        """Test GET /users/role endpoint when user has multiple roles."""
        # Setup
        test_user = models.User(id='test_user', name='Test User')
        mock_request.state.auth_user = test_user
        mock_get_user_roles.return_value = ['admin', 'user', 'viewer']

        # Execute
        result = server.get_current_user_role(mock_request)

        # Verify - should return the least privileged role, not the first
        assert result == {
            'id': 'test_user',
            'name': 'Test User',
            'role': 'viewer'
        }
        mock_get_user_roles.assert_called_once_with('test_user')

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_create_success(self, mock_get_default_role,
                                       mock_add_or_update_user,
                                       mock_update_role,
                                       mock_get_supported_roles,
                                       mock_get_user_by_name):
        """Test successful POST /users/create endpoint."""
        # Setup
        mock_get_user_by_name.return_value = None
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_default_role.return_value = 'user'
        password = 'pw123'
        create_body = payloads.UserCreateBody(username='alice',
                                              password=password,
                                              role=None)

        # Execute
        result = server.user_create(create_body)

        # Verify
        assert result is None
        mock_get_user_by_name.assert_called_once_with('alice')
        mock_get_default_role.assert_called_once()
        mock_add_or_update_user.assert_called_once()
        mock_update_role.assert_called_once()
        # Check password hash
        args, kwargs = mock_add_or_update_user.call_args
        user_obj = args[0]
        assert user_obj.name == 'alice'
        assert server_common.crypt_ctx.identify(user_obj.password) is not None
        assert user_obj.password != password

    @mock.patch('sky.global_user_state.get_user_by_name')
    @pytest.mark.asyncio
    async def test_user_create_user_already_exists(self, mock_get_user_by_name):
        """Test POST /users/create endpoint when user already exists."""
        # Setup
        mock_get_user_by_name.return_value = object()
        create_body = payloads.UserCreateBody(username='alice',
                                              password='pw123',
                                              role=None)

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_create(create_body)
        assert exc_info.value.status_code == 400
        assert 'already exists' in str(exc_info.value.detail)
        mock_get_user_by_name.assert_called_once_with('alice')

    @mock.patch('sky.global_user_state.get_user_by_name', return_value=None)
    @mock.patch('sky.users.rbac.get_supported_roles',
                return_value=['admin', 'user'])
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user',
                side_effect=exceptions.UserIdConflictError(
                    'u-1', 'alice', 'mallory'))
    @mock.patch('sky.users.rbac.get_default_role', return_value='user')
    def test_user_create_id_conflict(self, mock_get_default_role,
                                     mock_add_or_update_user, mock_update_role,
                                     mock_get_supported_roles,
                                     mock_get_user_by_name):
        """A username whose id is held by another user is refused, and the
        holder's role is left alone."""
        del mock_get_default_role, mock_add_or_update_user
        del mock_get_supported_roles, mock_get_user_by_name
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_create(
                payloads.UserCreateBody(username='mallory',
                                        password='pw123',
                                        role='admin'))
        assert exc_info.value.status_code == 400
        assert 'collides' in exc_info.value.detail
        assert 'alice' not in exc_info.value.detail
        mock_update_role.assert_not_called()

    @mock.patch('sky.global_user_state.get_user_by_name', return_value=None)
    @mock.patch('sky.users.rbac.get_supported_roles',
                return_value=['admin', 'user'])
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role', return_value='user')
    def test_user_import_id_conflict(self, mock_get_default_role,
                                     mock_add_or_update_user, mock_update_role,
                                     mock_get_supported_roles,
                                     mock_get_user_by_name):
        """A colliding row is reported and its holder's role is left alone;
        the other rows are still created."""
        del mock_get_default_role, mock_get_supported_roles
        del mock_get_user_by_name
        mock_add_or_update_user.side_effect = [
            exceptions.UserIdConflictError('u-1', 'alice', 'mallory'), None
        ]
        result = server.user_import(
            payloads.UserImportBody(csv_content='username,password,role\n'
                                    'mallory,pw1,admin\n'
                                    'carol,pw2,user'))
        assert result['success_count'] == 1
        assert len(result['creation_errors']) == 1
        assert result['creation_errors'][0].startswith('mallory: ')
        assert 'alice' not in result['creation_errors'][0]
        assert mock_update_role.call_count == 1
        assert mock_update_role.call_args[0][1] == 'user'

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @pytest.mark.asyncio
    async def test_user_create_invalid_role(self, mock_get_supported_roles,
                                            mock_get_user_by_name):
        """Test POST /users/create endpoint with invalid role."""
        # Setup
        mock_get_user_by_name.return_value = None
        mock_get_supported_roles.return_value = ['admin', 'user']
        create_body = payloads.UserCreateBody(username='alice',
                                              password='pw123',
                                              role='invalid')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_create(create_body)
        assert exc_info.value.status_code == 400
        assert 'Invalid role' in str(exc_info.value.detail)
        mock_get_supported_roles.assert_called_once()

    @pytest.mark.asyncio
    async def test_user_create_missing_username_or_password(self):
        """Test POST /users/create endpoint with missing username or password."""
        # Missing username
        create_body = payloads.UserCreateBody(username='',
                                              password='pw123',
                                              role=None)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_create(create_body)
        assert exc_info.value.status_code == 400
        assert 'Username and password are required' in str(
            exc_info.value.detail)

        # Missing password
        create_body = payloads.UserCreateBody(username='alice',
                                              password='',
                                              role=None)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_create(create_body)
        assert exc_info.value.status_code == 400
        assert 'Username and password are required' in str(
            exc_info.value.detail)

    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.delete_user_and_record'
               )
    @pytest.mark.asyncio
    async def test_user_delete_success(self, mock_delete_user, mock_get_user,
                                       mock_request):
        """Test successful POST /users/delete endpoint."""
        # Setup
        test_user = models.User(id='test_user', name='Test User')
        mock_get_user.return_value = test_user
        mock_request.state.auth_user = None
        delete_body = payloads.UserDeleteBody(user_id='test_user')

        # Execute
        result = server.user_delete(mock_request, delete_body)

        # Verify
        assert result is None
        mock_get_user.assert_called_once_with('test_user')
        # Removes the record together with the role and grants.
        mock_delete_user.assert_called_once_with('test_user')

    @mock.patch('sky.global_user_state.get_user')
    @pytest.mark.asyncio
    async def test_user_delete_user_not_found(self, mock_get_user,
                                              mock_request):
        """Test POST /users/delete endpoint with non-existent user."""
        # Setup
        mock_get_user.return_value = None
        mock_request.state.auth_user = None
        delete_body = payloads.UserDeleteBody(user_id='nonexistent_user')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_delete(mock_request, delete_body)
        assert exc_info.value.status_code == 400
        assert 'does not exist' in str(exc_info.value.detail)
        mock_get_user.assert_called_once_with('nonexistent_user')

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.global_user_state.set_user_password')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_user_update_password_admin_success(self, mock_get_user_roles,
                                                      mock_set_user_password,
                                                      mock_get_user,
                                                      mock_get_supported_roles,
                                                      mock_request):
        """Test successful password update by admin for any user."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        test_user = models.User(id='test_user', name='Test User')
        mock_get_user.return_value = test_user
        # Mock current user as admin
        mock_request.state.auth_user = models.User(id='admin_user',
                                                   name='Admin')
        mock_get_user_roles.return_value = ['admin']
        new_password = 'new_password'

        update_body = payloads.UserUpdateBody(user_id='test_user',
                                              password=new_password)

        # Execute
        result = server.user_update(mock_request, update_body)

        # Verify
        assert result is None
        mock_get_user.assert_called_once_with('test_user')
        mock_set_user_password.assert_called_once()
        # Check password hash
        user_id, password_hash = mock_set_user_password.call_args.args
        assert user_id == 'test_user'
        assert server_common.crypt_ctx.identify(password_hash) is not None
        assert password_hash != new_password

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.global_user_state.set_user_password')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_user_update_password_self_success(self, mock_get_user_roles,
                                                     mock_set_user_password,
                                                     mock_get_user,
                                                     mock_get_supported_roles,
                                                     mock_request):
        """Test successful password update by user for themselves."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        test_user = models.User(id='test_user', name='Test User')
        mock_get_user.return_value = test_user
        # Mock current user as the same user
        mock_request.state.auth_user = test_user
        mock_get_user_roles.return_value = ['user']
        new_password = 'new_password'

        update_body = payloads.UserUpdateBody(user_id='test_user',
                                              password=new_password)

        # Execute
        result = server.user_update(mock_request, update_body)

        # Verify
        assert result is None
        mock_get_user.assert_called_once_with('test_user')
        mock_set_user_password.assert_called_once()
        # Check password hash
        user_id, password_hash = mock_set_user_password.call_args.args
        assert user_id == 'test_user'
        assert server_common.crypt_ctx.identify(password_hash) is not None
        assert password_hash != new_password

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_user_update_password_other_user_forbidden(
            self, mock_get_user_roles, mock_get_user, mock_get_supported_roles,
            mock_request):
        """Test password update by non-admin for other user (should fail)."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        target_user = models.User(id='target_user', name='Target User')
        mock_get_user.return_value = target_user
        # Mock current user as different non-admin user
        mock_request.state.auth_user = models.User(id='other_user',
                                                   name='Other User')
        mock_get_user_roles.return_value = ['user']

        update_body = payloads.UserUpdateBody(user_id='target_user',
                                              password='new_password')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)

        assert exc_info.value.status_code == 403
        assert 'Only admin can update password for other users' in str(
            exc_info.value.detail)

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_user_update_no_role_forbidden(self, mock_get_user_roles,
                                                 mock_get_user,
                                                 mock_get_supported_roles,
                                                 mock_request):
        """Test role update by non-admin user (should fail)."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        target_user = models.User(id='target_user', name='Target User')
        mock_get_user.return_value = target_user
        # Mock current user as different non-admin user
        mock_request.state.auth_user = models.User(id='target_user',
                                                   name='Target User')
        mock_get_user_roles.return_value = []

        update_body = payloads.UserUpdateBody(user_id='target_user',
                                              role='admin')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)

        assert exc_info.value.status_code == 403
        assert 'Invalid user' in str(exc_info.value.detail)

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_user_update_role_forbidden(self, mock_get_user_roles,
                                              mock_get_user,
                                              mock_get_supported_roles,
                                              mock_request):
        """Test role update by non-admin user (should fail)."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        target_user = models.User(id='target_user', name='Target User')
        mock_get_user.return_value = target_user
        # Mock current user as different non-admin user
        mock_request.state.auth_user = models.User(id='target_user',
                                                   name='Target User')
        mock_get_user_roles.return_value = ['user']

        update_body = payloads.UserUpdateBody(user_id='target_user',
                                              role='admin')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)

        assert exc_info.value.status_code == 403
        assert 'Only admin can update user role' in str(exc_info.value.detail)

    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.global_user_state.set_user_password')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @pytest.mark.asyncio
    async def test_user_update_role_and_password_admin_success(
            self, mock_update_role, mock_get_user_roles, mock_set_user_password,
            mock_get_user, mock_get_supported_roles, mock_request):
        """Test successful combined role and password update by admin."""
        # Setup
        mock_get_supported_roles.return_value = ['admin', 'user']
        test_user = models.User(id='test_user', name='Test User')
        mock_get_user.return_value = test_user
        # Mock current user as admin
        mock_request.state.auth_user = models.User(id='admin_user',
                                                   name='Admin')
        mock_get_user_roles.return_value = ['admin']
        new_password = 'new_password'

        update_body = payloads.UserUpdateBody(user_id='test_user',
                                              role='user',
                                              password=new_password)

        # Execute
        result = server.user_update(mock_request, update_body)

        # Verify
        assert result is None
        mock_get_user.assert_called_once_with('test_user')
        mock_set_user_password.assert_called_once()
        mock_update_role.assert_called_once_with('test_user',
                                                 'user',
                                                 existing_user_only=True)
        # Check password hash
        user_id, password_hash = mock_set_user_password.call_args.args
        assert user_id == 'test_user'
        assert server_common.crypt_ctx.identify(password_hash) is not None
        assert password_hash != new_password

    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @pytest.mark.asyncio
    async def test_user_update_forbidden_internal_users(self,
                                                        mock_get_user_roles,
                                                        mock_get_user,
                                                        mock_request):
        """Test POST /users/update endpoint forbidden for internal users."""
        # Setup
        mock_get_user_roles.return_value = ['admin']
        # Internal server user
        server_user = models.User(id=common.SERVER_ID, name='Server User')
        mock_get_user.return_value = server_user
        mock_request.state.auth_user = models.User(id='admin', name='Admin')
        update_body = payloads.UserUpdateBody(user_id=common.SERVER_ID,
                                              role='user')
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)
        assert exc_info.value.status_code == 400
        assert 'Cannot update role for internal API server user' in str(
            exc_info.value.detail)
        # Internal system user
        system_user = models.User(id=constants.SKYPILOT_SYSTEM_USER_ID,
                                  name='System User')
        mock_get_user.return_value = system_user
        update_body = payloads.UserUpdateBody(
            user_id=constants.SKYPILOT_SYSTEM_USER_ID, role='user')
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)
        assert exc_info.value.status_code == 400
        assert 'Cannot update role for internal API server user' in str(
            exc_info.value.detail)
        # Password update for system user
        update_body = payloads.UserUpdateBody(
            user_id=constants.SKYPILOT_SYSTEM_USER_ID, password='pw')
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_update(mock_request, update_body)
        assert exc_info.value.status_code == 400
        assert 'Cannot update password for internal API server user' in str(
            exc_info.value.detail)

    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.global_user_state.delete_user')
    @mock.patch('sky.users.permission.permission_service.delete_user_and_record'
               )
    @pytest.mark.asyncio
    async def test_user_delete_forbidden_internal_users(self,
                                                        mock_delete_user_role,
                                                        mock_delete_user,
                                                        mock_get_user,
                                                        mock_request):
        """Test POST /users/delete endpoint forbidden for internal users."""
        mock_request.state.auth_user = None
        # Internal server user
        server_user = models.User(id=common.SERVER_ID, name='Server User')
        mock_get_user.return_value = server_user
        delete_body = payloads.UserDeleteBody(user_id=common.SERVER_ID)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_delete(mock_request, delete_body)
        assert exc_info.value.status_code == 400
        assert 'Cannot delete internal API server user' in str(
            exc_info.value.detail)
        # Internal system user
        system_user = models.User(id=constants.SKYPILOT_SYSTEM_USER_ID,
                                  name='System User')
        mock_get_user.return_value = system_user
        delete_body = payloads.UserDeleteBody(
            user_id=constants.SKYPILOT_SYSTEM_USER_ID)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_delete(mock_request, delete_body)
        assert exc_info.value.status_code == 400
        assert 'Cannot delete internal API server user' in str(
            exc_info.value.detail)

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_import_success(self, mock_get_default_role,
                                       mock_add_or_update_user,
                                       mock_update_role,
                                       mock_get_supported_roles,
                                       mock_get_user_by_name):
        """Test successful POST /users/import endpoint."""
        # Setup
        mock_get_user_by_name.return_value = None
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_default_role.return_value = 'user'

        csv_content = """username,password,role
alice,pw123,admin
bob,pw456,user
charlie,pw789,"""

        import_body = payloads.UserImportBody(csv_content=csv_content)

        # Execute
        result = server.user_import(import_body)

        # Verify
        assert result['success_count'] == 3
        assert result['error_count'] == 0
        assert result['total_processed'] == 3
        assert not result['parse_errors']
        assert not result['creation_errors']

        # Verify function calls
        assert mock_get_user_by_name.call_count == 3
        assert mock_add_or_update_user.call_count == 3
        assert mock_update_role.call_count == 3

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_import_with_errors(self, mock_get_default_role,
                                           mock_add_or_update_user,
                                           mock_update_role,
                                           mock_get_supported_roles,
                                           mock_get_user_by_name):
        """Test POST /users/import endpoint with some errors."""
        # Setup
        mock_get_user_by_name.side_effect = [None, object(), None]  # bob exists
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_default_role.return_value = 'user'
        mock_add_or_update_user.side_effect = [
            None, Exception('DB error'), None
        ]

        csv_content = """username,password,role
alice,pw123,admin
bob,pw456,user
charlie,pw789,invalid_role"""

        import_body = payloads.UserImportBody(csv_content=csv_content)

        # Execute
        result = server.user_import(import_body)

        # Verify
        assert result['success_count'] == 1
        assert result['error_count'] == 2
        assert result['total_processed'] == 3
        assert not result['parse_errors']
        assert len(result['creation_errors']) == 2
        assert 'bob: User already exists' in result['creation_errors']
        assert 'charlie: DB error' in result['creation_errors']

    @pytest.mark.parametrize('resync_error', [None, RuntimeError('lock')])
    @mock.patch('sky.users.permission.permission_service.'
                'resync_workspace_policies_for_new_users')
    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    def test_user_import_resyncs_created_users_once(self,
                                                    mock_add_or_update_user,
                                                    mock_update_role,
                                                    mock_get_user_by_name,
                                                    mock_resync, resync_error):
        """Imported users get the grants allowed_users owes them, in one
        batch, and a failed grant does not fail the import."""
        mock_get_user_by_name.side_effect = [None, object(), None]  # bob exists
        mock_resync.side_effect = resync_error
        csv_content = """username,password,role
alice,pw123,user
bob,pw456,user
charlie,pw789,user"""

        result = server.user_import(
            payloads.UserImportBody(csv_content=csv_content))

        assert result['success_count'] == 2
        created = [c.args[0].id for c in mock_add_or_update_user.call_args_list]
        mock_resync.assert_called_once_with(created)
        assert len(created) == 2

    @pytest.mark.asyncio
    async def test_user_import_invalid_csv(self):
        """Test POST /users/import endpoint with invalid CSV."""
        # Missing required headers
        csv_content = """username,password
alice,pw123"""
        import_body = payloads.UserImportBody(csv_content=csv_content)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_import(import_body)
        assert exc_info.value.status_code == 400
        assert 'Missing required columns' in str(exc_info.value.detail)

        # Empty CSV
        csv_content = ""
        import_body = payloads.UserImportBody(csv_content=csv_content)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_import(import_body)
        assert exc_info.value.status_code == 400
        assert 'CSV content is required' in str(exc_info.value.detail)

        # Only header row
        csv_content = "username,password,role"
        import_body = payloads.UserImportBody(csv_content=csv_content)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_import(import_body)
        assert exc_info.value.status_code == 400
        assert 'CSV must have at least a header row and one data row' in str(
            exc_info.value.detail)

    @mock.patch('sky.global_user_state.get_all_users')
    @mock.patch('sky.users.permission.permission_service.refresh_policy')
    @mock.patch('sky.users.permission.permission_service.roles_in_memory')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_export_success(self, mock_get_default_role,
                                       mock_roles_in_memory,
                                       mock_refresh_policy, mock_get_all_users):
        """Test successful GET /users/export endpoint."""
        # Setup
        users = [
            models.User(id='user1', name='alice', password='hash1'),
            models.User(id='user2', name='bob', password='hash2'),
            models.User(id='user3', name='charlie', password='hash3')
        ]
        mock_get_all_users.return_value = users
        mock_get_default_role.return_value = 'user'
        mock_roles_in_memory.side_effect = [
            ['admin'],  # alice
            ['user'],  # bob
            []  # charlie (no role)
        ]

        # Execute
        result = server.user_export()

        # Verify
        assert result['user_count'] == 3
        csv_lines = result['csv_content'].split('\n')
        assert len(csv_lines) == 4  # header + 3 users
        assert csv_lines[0] == 'username,password,role'
        assert csv_lines[1] == 'alice,hash1,admin'
        assert csv_lines[2] == 'bob,hash2,user'
        assert csv_lines[3] == 'charlie,hash3,user'

        # Verify function calls
        mock_get_all_users.assert_called_once()
        mock_refresh_policy.assert_called_once_with()
        assert mock_roles_in_memory.call_count == 3

    @mock.patch('sky.global_user_state.get_all_users')
    @mock.patch('sky.users.permission.permission_service.refresh_policy')
    @mock.patch('sky.users.permission.permission_service.roles_in_memory')
    @pytest.mark.asyncio
    async def test_user_export_empty(self, mock_roles_in_memory,
                                     mock_refresh_policy, mock_get_all_users):
        """Test GET /users/export endpoint with no users."""
        # Setup
        mock_get_all_users.return_value = []

        # Execute
        result = server.user_export()

        # Verify
        assert result['user_count'] == 0
        csv_lines = result['csv_content'].split('\n')
        assert len(csv_lines) == 1  # only header
        assert csv_lines[0] == 'username,password,role'

        # Verify function calls
        mock_get_all_users.assert_called_once()
        mock_refresh_policy.assert_called_once_with()
        mock_roles_in_memory.assert_not_called()

    @pytest.mark.parametrize('failing', ['get_all_users', 'refresh_policy'])
    @mock.patch('sky.global_user_state.get_all_users')
    @mock.patch('sky.users.permission.permission_service.refresh_policy')
    @mock.patch('sky.users.permission.permission_service.roles_in_memory')
    @pytest.mark.asyncio
    async def test_user_export_error(self, mock_roles_in_memory,
                                     mock_refresh_policy, mock_get_all_users,
                                     failing):
        """Test GET /users/export endpoint with error."""
        # Setup
        mock_get_all_users.return_value = [
            models.User(id='user1', name='alice', password='hash1')
        ]
        mocks = {
            'get_all_users': mock_get_all_users,
            'refresh_policy': mock_refresh_policy,
        }
        mocks[failing].side_effect = Exception('Database error')

        # Execute & Verify
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_export()
        assert exc_info.value.status_code == 500
        assert 'Failed to export users' in str(exc_info.value.detail)
        mock_get_all_users.assert_called_once()
        mock_roles_in_memory.assert_not_called()

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_import_missing_username_or_password(
            self, mock_get_default_role, mock_add_or_update_user,
            mock_update_role, mock_get_supported_roles, mock_get_user_by_name):
        """Test import with some rows missing username or password."""
        mock_get_user_by_name.return_value = None
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_default_role.return_value = 'user'
        # Second row missing password, third row valid
        csv_content = """username,password,role
alice,,admin
bob,pw456,user
"""
        import_body = payloads.UserImportBody(csv_content=csv_content)
        result = server.user_import(import_body)
        # Only bob is imported
        assert result['success_count'] == 1
        assert result['error_count'] == 0
        assert result['total_processed'] == 1
        assert len(result['parse_errors']) == 1
        assert 'Line 2: Username and password are required' in result[
            'parse_errors'][0]

    @pytest.mark.asyncio
    async def test_user_import_all_invalid_rows(self):
        """Test import where all rows are invalid (should raise 400)."""
        csv_content = """username,password,role
,,
,,
"""
        import_body = payloads.UserImportBody(csv_content=csv_content)
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_import(import_body)
        assert exc_info.value.status_code == 400
        assert 'No valid users found. Errors:' in str(exc_info.value.detail)
        assert 'Username and password are required' in str(
            exc_info.value.detail)

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_import_with_empty_line(self, mock_get_default_role,
                                               mock_add_or_update_user,
                                               mock_update_role,
                                               mock_get_supported_roles,
                                               mock_get_user_by_name):
        """Test import with empty lines in CSV (should be skipped)."""
        mock_get_user_by_name.return_value = None
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_default_role.return_value = 'user'
        csv_content = """username,password,role
alice,pw123,admin

bob,pw456,user
"""
        import_body = payloads.UserImportBody(csv_content=csv_content)
        result = server.user_import(import_body)
        assert result['success_count'] == 2
        assert result['error_count'] == 0
        assert result['total_processed'] == 2
        assert not result['parse_errors']
        assert not result['creation_errors']

    @mock.patch('sky.global_user_state.get_user_by_name')
    @mock.patch('sky.users.rbac.get_supported_roles')
    @mock.patch('sky.users.permission.permission_service.update_role')
    @mock.patch('sky.global_user_state.add_or_update_user')
    @mock.patch('sky.users.rbac.get_default_role')
    @pytest.mark.asyncio
    async def test_user_import_with_invalid_column_count(
            self, mock_get_default_role, mock_add_or_update_user,
            mock_update_role, mock_get_supported_roles, mock_get_user_by_name):
        """Test import with a row that has invalid column count (should be parse error)."""
        mock_get_user_by_name.return_value = None
        mock_get_supported_roles.return_value = ['admin', 'user']
        mock_get_default_role.return_value = 'user'
        csv_content = """username,password,role
alice,$apr1$dUKyQFs/$8ZVZOFWaDzpL0JTKVpI8W0,admin
bob,pw456,user,extra_column
charlie,pw789,user
"""
        import_body = payloads.UserImportBody(csv_content=csv_content)
        result = server.user_import(import_body)
        # Only alice and charlie are imported, bob's row is invalid
        assert result['success_count'] == 2
        assert result['error_count'] == 0
        assert result['total_processed'] == 2
        assert len(result['parse_errors']) == 1
        assert 'Line 3: Invalid number of columns' in result['parse_errors'][0]


class TestUserContextIsolation:
    """The sync user handlers run under @context.contextual.

    They must set the request user in their own per-request context (so
    workspace/RBAC resolution sees the caller) without leaking it into the
    process-global context after the handler returns. user_delete is the
    simplest of the four (get_user_workspace/user_update/user_batch_update
    share the same @context.contextual + set_current_user pattern).
    """

    def test_user_delete_user_context_is_isolated_and_not_leaked(self):
        user = models.User(id='u-alice', name='alice')
        request = mock.MagicMock()
        request.state.auth_user = user

        captured = {}

        def _capture(user_id):
            # Runs inside the handler's context; current user must be ours.
            captured['inside'] = common_utils.get_current_user().id

        before = common_utils.get_current_user().id
        with mock.patch.object(server, '_delete_user', side_effect=_capture):
            server.user_delete(
                request=request,
                user_delete_body=payloads.UserDeleteBody(user_id='u-bob'))
        after = common_utils.get_current_user().id

        assert captured['inside'] == 'u-alice'  # set inside the context
        assert after == before  # no leak after the handler returns


_ALL_USERS = ['admin', 'alice', 'bob', 'carol', 'dave', 'vic']
_PRIVATE_A = {'private': True, 'allowed_users': ['alice', 'bob', 'sa-a']}
_READ_ONLY_B = {
    'private': True,
    'read_access': 'all',
    'allowed_users': ['carol'],
}
_PRIVATE_DEFAULT = {'private': True, 'allowed_users': []}
_READ_ONLY_DEFAULT = {
    'private': True,
    'read_access': 'all',
    'allowed_users': []
}


@pytest.fixture(name='set_workspaces')
def _users_and_tokens(tmp_path, monkeypatch):
    """Real user, token and role tables, and workspaces from real config.

    alice, bob, carol and dave are users, vic a viewer, and sa-a and sa-b
    service accounts. Call the returned function with a workspaces config to
    write it and materialize its grants, as `/workspaces/update` does. The
    admin created token t-a for sa-a; bob created t-b for sa-b.
    """
    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/state.db')
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    global_user_state.create_table(engine)
    service = permission.PermissionService()
    service.enforcer = casbin.SyncedEnforcer(
        os.path.join(os.path.dirname(permission.__file__), 'model.conf'),
        sqlalchemy_adapter.Adapter(engine,
                                   db_class=sqlalchemy_adapter.CasbinRule))
    monkeypatch.setattr(permission, 'permission_service', service)

    for user_id, role in [('admin', 'admin'),
                          ('alice', 'user'), ('bob', 'user'), ('carol', 'user'),
                          ('dave', 'user'), ('vic', 'viewer'), ('sa-a', 'user'),
                          ('sa-b', 'user')]:
        global_user_state.add_or_update_user(
            models.User(id=user_id, name=user_id))
        service.enforcer.add_grouping_policy(user_id, role)
    for token_id, creator, service_account in [('t-a', 'admin', 'sa-a'),
                                               ('t-b', 'bob', 'sa-b')]:
        global_user_state.add_service_account_token(token_id, token_id,
                                                    f'hash-{token_id}', creator,
                                                    service_account)

    config_path = tmp_path / 'config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       str(config_path))

    def set_workspaces(workspaces, write_grants=True):
        config_path.write_text(yaml.safe_dump({'workspaces': workspaces}))
        if write_grants:
            for name, config in workspaces.items():
                service.update_workspace_policy(
                    name, workspaces_utils.get_workspace_users(config))

    set_workspaces({'default': {}, 'ws-a': _PRIVATE_A})
    yield set_workspaces
    monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG)
    skypilot_config.reload_config()


def _policy_loads(monkeypatch, call):
    service = permission.permission_service
    # pylint: disable-next=protected-access
    load = mock.Mock(wraps=service._load_policy_no_lock)
    monkeypatch.setattr(service, '_load_policy_no_lock', load)
    call()
    return load.call_count


def _request_as(user_id):
    request = mock.MagicMock(spec=fastapi.Request)
    request.state = mock.MagicMock()
    request.state.auth_user = (None if user_id is None else models.User(
        id=user_id, name=user_id))
    return request


@pytest.mark.usefixtures('set_workspaces')
class TestReadableWorkspaceVisibility:
    """Admins see all users. Others see the members of every workspace they can
    read, which is everyone if one is public. Tokens follow their creator."""

    @staticmethod
    def _user_ids(user_id):
        return sorted(user['id'] for user in server.users(_request_as(user_id)))

    @staticmethod
    def _token_ids(user_id):
        return sorted(token['token_id']
                      for token in server.get_service_account_tokens(
                          _request_as(user_id)))

    @pytest.mark.parametrize('user_id', ['alice', 'dave', 'vic'])
    def test_public_workspace_shows_everyone(self, user_id):
        # `default` is public in the fixture's config.
        assert self._user_ids(user_id) == _ALL_USERS

    def test_private_member_sees_only_their_workspace(self, set_workspaces):
        set_workspaces({'default': _PRIVATE_DEFAULT, 'ws-a': _PRIVATE_A})
        assert self._user_ids('alice') == ['alice', 'bob']
        assert self._user_ids('dave') == ['dave']
        assert self._user_ids('vic') == ['vic']

    def test_read_only_workspace_shows_its_members(self, set_workspaces):
        set_workspaces({
            'default': _PRIVATE_DEFAULT,
            'ws-a': _PRIVATE_A,
            'ws-b': _READ_ONLY_B
        })
        assert self._user_ids('dave') == ['carol', 'dave']
        assert self._user_ids('alice') == ['alice', 'bob', 'carol']
        # carol cannot read ws-a.
        assert self._user_ids('carol') == ['carol']

    def test_read_only_workspace_without_members_adds_nobody(
            self, set_workspaces):
        set_workspaces({'default': _READ_ONLY_DEFAULT, 'ws-a': _PRIVATE_A})
        assert self._user_ids('dave') == ['dave']
        assert self._user_ids('alice') == ['alice', 'bob']

    def test_read_access_change_applies_without_restart(self, set_workspaces):
        set_workspaces({'default': _PRIVATE_DEFAULT, 'ws-b': _PRIVATE_A})
        assert self._user_ids('dave') == ['dave']
        # Another process opens ws-b read-only. read_access is not a grant.
        set_workspaces(
            {
                'default': _PRIVATE_DEFAULT,
                'ws-b': dict(_PRIVATE_A, read_access='all')
            },
            write_grants=False)
        assert self._user_ids('dave') == ['alice', 'bob', 'dave']

    @pytest.mark.parametrize('user_id', ['admin', None])
    def test_admin_and_unauthenticated_see_everyone(self, set_workspaces,
                                                    user_id):
        set_workspaces({'default': _PRIVATE_DEFAULT, 'ws-a': _PRIVATE_A})
        assert self._user_ids(user_id) == _ALL_USERS

    def test_service_accounts_are_never_listed(self, set_workspaces):
        set_workspaces({'default': _PRIVATE_DEFAULT, 'ws-a': _PRIVATE_A})
        # sa-a shares ws-a with alice and bob, but is not listed itself.
        assert self._user_ids('sa-a') == ['alice', 'bob']
        assert self._user_ids('alice') == ['alice', 'bob']

    def test_non_admin_sees_only_tokens_they_created(self):
        assert self._token_ids('bob') == ['t-b']
        assert self._token_ids('alice') == []

    def test_admin_sees_all_tokens(self):
        assert self._token_ids('admin') == ['t-a', 't-b']

    @pytest.mark.parametrize('default', [{}, _PRIVATE_DEFAULT])
    @pytest.mark.parametrize('user_id', ['admin', 'alice', 'vic', 'sa-a'])
    def test_user_list_adds_no_policy_load(self, set_workspaces, default,
                                           user_id, monkeypatch):
        set_workspaces({
            'default': default,
            'ws-a': _PRIVATE_A,
            'ws-b': _READ_ONLY_B
        })
        loads = _policy_loads(monkeypatch, lambda: self._user_ids(user_id))
        # One per role, as for the unfiltered list.
        assert loads == len(rbac.get_supported_roles())

    def test_user_list_sees_role_change_from_another_process(
            self, set_workspaces, tmp_path):
        set_workspaces({'default': _PRIVATE_DEFAULT, 'ws-a': _PRIVATE_A})
        assert self._user_ids('alice') == ['alice', 'bob']
        # Another process's enforcer, writing the same policy table.
        other = casbin.SyncedEnforcer(
            os.path.join(os.path.dirname(permission.__file__), 'model.conf'),
            sqlalchemy_adapter.Adapter(
                sqlalchemy.create_engine(f'sqlite:///{tmp_path}/state.db'),
                db_class=sqlalchemy_adapter.CasbinRule))
        other.remove_grouping_policy('alice', 'user')
        other.add_grouping_policy('alice', 'admin')
        assert self._user_ids('alice') == _ALL_USERS

    def test_user_list_sees_grant_from_another_process(self, set_workspaces,
                                                       tmp_path):
        set_workspaces({'default': _PRIVATE_DEFAULT, 'ws-a': _PRIVATE_A})
        other = casbin.SyncedEnforcer(
            os.path.join(os.path.dirname(permission.__file__), 'model.conf'),
            sqlalchemy_adapter.Adapter(
                sqlalchemy.create_engine(f'sqlite:///{tmp_path}/state.db'),
                db_class=sqlalchemy_adapter.CasbinRule))
        other.add_policy('dave', 'ws-a', '*')
        assert self._user_ids('dave') == ['alice', 'bob', 'dave']

    def test_token_roles_load_only_for_visible_tokens(self, monkeypatch):
        # One for the admin check, then one for bob's only token.
        assert _policy_loads(monkeypatch, lambda: self._token_ids('bob')) == 2


def _other_process_enforcer(tmp_path):
    return casbin.SyncedEnforcer(
        os.path.join(os.path.dirname(permission.__file__), 'model.conf'),
        sqlalchemy_adapter.Adapter(
            sqlalchemy.create_engine(f'sqlite:///{tmp_path}/state.db'),
            db_class=sqlalchemy_adapter.CasbinRule))


@pytest.mark.usefixtures('set_workspaces')
class TestBatchedPolicyReads:
    """The export and the token list reload the policy once, not per row, and
    return what the per-row `get_user_roles` build returned."""

    @staticmethod
    def _add_users(users):
        service = permission.permission_service
        for user_id, roles in users:
            global_user_state.add_or_update_user(
                models.User(id=user_id, name=user_id))
            for role in roles:
                service.enforcer.add_grouping_policy(user_id, role)

    @staticmethod
    def _export_per_user():
        """The export as built with one `get_user_roles` per user."""
        lines = ['username,password,role']
        for user in global_user_state.get_all_users():
            if user.is_service_account():
                continue
            roles = permission.permission_service.get_user_roles(user.id)
            role = roles[0] if roles else rbac.get_default_role()
            lines.append(f'{user.name or ""},{user.password or ""},'
                         f'{role or ""}')
        return '\n'.join(lines)

    @staticmethod
    def _tokens_per_token(tokens):
        """The token list as built with per-token `get_user` and roles."""
        result = {}
        for token in tokens:
            creator = global_user_state.get_user(token['creator_user_hash'])
            sa_user = global_user_state.get_user(
                token['service_account_user_id'])
            result[token['token_id']] = (
                creator.name if creator else 'Unknown',
                sa_user.name if sa_user else token['token_name'],
                permission.permission_service.get_user_roles(
                    token['service_account_user_id']),
            )
        return result

    @staticmethod
    def _tokens_as(user_id):
        return {
            token['token_id']:
            (token['creator_name'], token['service_account_name'],
             token['service_account_roles'])
            for token in server.get_service_account_tokens(_request_as(user_id))
        }

    def _add_edge_users(self):
        self._add_users([
            # Stored role differs from the fixed one.
            (constants.SKYPILOT_SYSTEM_USER_ID, ['viewer']),
            ('ghost', ['no-such-role']),
            ('multi', ['viewer', 'admin']),
            ('roleless', []),
        ] + [(f'pad-{i}', ['user']) for i in range(10)])

    def _add_tokens(self):
        self._add_users([('sa-c', ['viewer'])])
        for token_id, creator, service_account in [
            ('t-c', None, 'sa-c'),
            ('t-d', 'gone', 'sa-gone'),
            ('t-e', 'alice', None),
        ]:
            global_user_state.add_service_account_token(token_id, token_id,
                                                        f'hash-{token_id}',
                                                        creator,
                                                        service_account)

    def test_export_reloads_once(self, monkeypatch):
        self._add_edge_users()
        loads = _policy_loads(monkeypatch, server.user_export)
        assert loads == 1

    def test_export_matches_per_user_build(self):
        self._add_edge_users()
        lines = server.user_export()['csv_content'].split('\n')
        expected = self._export_per_user().split('\n')
        # casbin keeps a user's roles in an unordered set, so which role `[0]`
        # picks for a multi-role user can change with every reload.
        multi = [line for line in lines if line.startswith('multi,')]
        assert multi in (['multi,,viewer'], ['multi,,admin'])
        assert ([line for line in lines if line not in multi] == [
            line for line in expected if not line.startswith('multi,')
        ])
        assert f'{constants.SKYPILOT_SYSTEM_USER_ID},,admin' in lines
        assert not any(line.startswith('sa-') for line in lines)

    def test_export_sees_role_change_from_another_process(self, tmp_path):
        assert 'alice,,user' in server.user_export()['csv_content'].split('\n')
        other = _other_process_enforcer(tmp_path)
        other.remove_grouping_policy('alice', 'user')
        other.add_grouping_policy('alice', 'viewer')
        assert 'alice,,viewer' in server.user_export()['csv_content'].split(
            '\n')

    def test_token_list_reloads_once_and_batches_users(self, monkeypatch):
        self._add_tokens()
        tokens = global_user_state.get_all_service_account_tokens()
        assert len(tokens) == 5
        expected = self._tokens_per_token(tokens)
        get_users = mock.Mock(wraps=global_user_state.get_users)
        monkeypatch.setattr(global_user_state, 'get_users', get_users)
        monkeypatch.setattr(global_user_state, 'get_user',
                            mock.Mock(side_effect=AssertionError('per row')))
        # A system caller's admin check does not reload, so every load here
        # is the list's own.
        loads = _policy_loads(
            monkeypatch,
            lambda: self._tokens_as(constants.SKYPILOT_SYSTEM_USER_ID))
        assert loads == 1
        get_users.assert_called_once()
        assert self._tokens_as(constants.SKYPILOT_SYSTEM_USER_ID) == expected
        assert expected['t-c'] == ('Unknown', 'sa-c', ['viewer'])
        assert expected['t-d'] == ('Unknown', 't-d', [])
        assert expected['t-e'] == ('alice', 't-e', [])

    def test_empty_token_list_reads_nothing(self, monkeypatch):
        global_user_state.delete_service_account_token('t-a')
        global_user_state.delete_service_account_token('t-b')
        failing = mock.Mock(side_effect=RuntimeError('database down'))
        monkeypatch.setattr(permission.permission_service, 'refresh_policy',
                            failing)
        monkeypatch.setattr(global_user_state, 'get_users', failing)
        assert not self._tokens_as(constants.SKYPILOT_SYSTEM_USER_ID)
        failing.assert_not_called()

    def test_token_list_sees_role_change_from_another_process(self, tmp_path):
        caller = constants.SKYPILOT_SYSTEM_USER_ID
        assert self._tokens_as(caller)['t-a'][2] == ['user']
        other = _other_process_enforcer(tmp_path)
        other.remove_grouping_policy('sa-a', 'user')
        other.add_grouping_policy('sa-a', 'viewer')
        assert self._tokens_as(caller)['t-a'][2] == ['viewer']


def test_user_update_rejected_demotion_reports_one_failure(monkeypatch):
    """A demotion blocked by the resource check is reported once as a failed
    role change, with the held role, the requested role and the reason."""
    reason = "user 'u1' has active resources in 'private-ws'"
    monkeypatch.setattr(server.rbac, 'get_supported_roles',
                        lambda: ['admin', 'user', 'viewer'])
    monkeypatch.setattr(server.permission.permission_service, 'get_user_roles',
                        lambda user_id: ['admin'])
    monkeypatch.setattr(server.global_user_state, 'get_user',
                        lambda user_id: models.User(id='u1', name='alice'))

    def reject(user_info):
        del user_info
        raise ValueError(reason)

    monkeypatch.setattr(server.resource_checker, 'check_user_role_demotion',
                        reject)
    update_role = mock.Mock()
    monkeypatch.setattr(server.permission.permission_service, 'update_role',
                        update_role)

    events = []
    monkeypatch.setattr(
        plugin_hooks, '_ACCESS_CHANGE_HOOKS',
        {'test': lambda changes, ctx: events.append((changes, ctx))})

    request = mock.MagicMock(spec=fastapi.Request)
    request.state = mock.MagicMock()
    request.state.auth_user = None
    with pytest.raises(fastapi.HTTPException) as exc_info:
        server.user_update(request,
                           payloads.UserUpdateBody(user_id='u1', role='viewer'))

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == reason
    update_role.assert_not_called()
    assert len(events) == 1
    changes, ctx = events[0]
    assert [(c.subject_id, c.kind, c.before, c.after) for c in changes
           ] == [('u1', 'role', ['admin'], ['viewer'])]
    assert [c.subject_name for c in changes] == ['alice']
    assert ctx.success is False
    assert ctx.error == reason
