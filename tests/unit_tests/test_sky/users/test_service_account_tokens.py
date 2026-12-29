"""Tests for service account token functionality."""

import hashlib
import os
import types
import unittest.mock as mock
import uuid

import fastapi
import pytest

from sky.client import service_account_auth
from sky.server.requests import payloads
from sky.skylet import constants
from sky.users import server as users_server
from sky.utils import common_utils


def _fake_request(user_id='admin-user'):
    """A minimal request whose auth_user the handler reads."""
    return types.SimpleNamespace(state=types.SimpleNamespace(
        auth_user=types.SimpleNamespace(id=user_id)))


class TestServiceAccountTokens:
    """Test cases for service account token operations."""

    @mock.patch.dict(
        os.environ, {constants.SERVICE_ACCOUNT_TOKEN_ENV_VAR: 'sky_test_token'})
    def test_token_authentication_headers(self):
        """Test service account token authentication via headers."""
        headers = service_account_auth.get_service_account_headers()
        assert headers == {
            'Authorization': 'Bearer sky_test_token',
        }

    @mock.patch.dict(os.environ, {}, clear=True)
    @mock.patch('sky.skypilot_config.get_nested')
    def test_no_token_no_headers(self, mock_get_nested):
        """Test no headers when no token is available."""
        mock_get_nested.return_value = None

        headers = service_account_auth.get_service_account_headers()
        assert headers == {}

    @mock.patch.dict(
        os.environ, {constants.SERVICE_ACCOUNT_TOKEN_ENV_VAR: 'sky_test_token'})
    def test_config_integration(self):
        """Test service account integration with configuration."""
        # Environment variable should take precedence
        token = service_account_auth._get_service_account_token()
        assert token == 'sky_test_token'

        # Headers should be properly formatted
        headers = service_account_auth.get_service_account_headers()
        assert 'Authorization' in headers
        assert headers['Authorization'].startswith('Bearer ')

    @mock.patch.dict(
        os.environ,
        {constants.SERVICE_ACCOUNT_TOKEN_ENV_VAR: 'sky_valid_token'})
    def test_headers_generation(self):
        """Test proper header generation with valid token."""
        headers = service_account_auth.get_service_account_headers()
        assert headers == {'Authorization': 'Bearer sky_valid_token'}

    @mock.patch.dict(os.environ,
                     {constants.SERVICE_ACCOUNT_TOKEN_ENV_VAR: 'invalid_token'})
    def test_invalid_token_validation(self):
        """Test that invalid tokens are properly rejected."""
        try:
            service_account_auth.get_service_account_headers()
            assert False, "Should have raised ValueError for invalid token"
        except ValueError as e:
            assert 'Invalid service account token format' in str(e)

    @mock.patch.dict(
        os.environ, {constants.SERVICE_ACCOUNT_TOKEN_ENV_VAR: 'sky_test_token'})
    def test_authentication_flow(self):
        """Test the complete authentication flow."""
        # Get token
        token = service_account_auth._get_service_account_token()
        assert token == 'sky_test_token'

        # Generate headers
        headers = service_account_auth.get_service_account_headers()
        assert headers['Authorization'] == 'Bearer sky_test_token'


class TestCreateServiceAccountTokenRole:
    """The create endpoint applies an optional role atomically."""

    def test_invalid_role_rejected(self):
        """An unknown role is rejected before anything is created."""
        body = payloads.ServiceAccountTokenCreateBody(
            token_name='scim_provisioning', expires_in_days=0, role='bogus')
        with pytest.raises(fastapi.HTTPException) as exc:
            users_server.create_service_account_token(_fake_request(), body)
        assert exc.value.status_code == 400
        assert 'Invalid role' in exc.value.detail

    def test_injectable_token_name_rejected(self):
        """A token name with a valid prefix but an injectable tail is rejected.
        re.match would accept the prefix; re.fullmatch rejects the whole name
        (the token name becomes SKYPILOT_USER on the controller). Validated
        before anything is created, so no mocks needed."""
        for bad in ['valid$(id)', 'ok;id', 'name`id`', 'a b', "a'b"]:
            body = payloads.ServiceAccountTokenCreateBody(token_name=bad,
                                                          expires_in_days=0,
                                                          role='user')
            with pytest.raises(fastapi.HTTPException) as exc:
                users_server.create_service_account_token(_fake_request(), body)
            assert exc.value.status_code == 400
            assert 'Token name' in exc.value.detail

    @mock.patch('sky.users.server.permission')
    def test_non_admin_cannot_set_admin_role(self, mock_perm):
        """A non-admin caller can't create an admin-role token."""
        mock_perm.permission_service.get_user_roles.return_value = ['user']
        body = payloads.ServiceAccountTokenCreateBody(
            token_name='scim_provisioning', expires_in_days=0, role='admin')
        with pytest.raises(fastapi.HTTPException) as exc:
            users_server.create_service_account_token(
                _fake_request(user_id='regular-user'), body)
        assert exc.value.status_code == 403
        assert 'Only admins' in exc.value.detail

    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_non_admin_can_set_non_admin_role(self, mock_perm,
                                              mock_token_service, mock_gus):
        """A non-admin may create a token with a non-admin role."""
        mock_gus.add_or_update_user.return_value = True
        mock_perm.permission_service.get_user_roles.return_value = ['user']
        mock_token_service.token_service.create_token.return_value = {
            'token_id': 'tid',
            'token_hash': 'h',
            'token': 'sky_x',
            'expires_at': None,
        }
        body = payloads.ServiceAccountTokenCreateBody(token_name='sa_user',
                                                      expires_in_days=0,
                                                      role='user')
        result = users_server.create_service_account_token(
            _fake_request(user_id='regular-user'), body)
        assert result['token'] == 'sky_x'
        assert mock_perm.seed_new_user_role.call_args.kwargs['role'] == 'user'

    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_role_applied_at_create(self, mock_perm, mock_token_service,
                                    mock_gus):
        """An admin's requested role is applied in the same handler."""
        mock_gus.add_or_update_user.return_value = True  # new user
        mock_perm.permission_service.get_user_roles.return_value = ['admin']
        mock_token_service.token_service.create_token.return_value = {
            'token_id': 'tid',
            'token_hash': 'h',
            'token': 'sky_x',
            'expires_at': None,
        }
        body = payloads.ServiceAccountTokenCreateBody(
            token_name='scim_provisioning', expires_in_days=0, role='admin')
        result = users_server.create_service_account_token(
            _fake_request(), body)
        assert result['token'] == 'sky_x'
        mock_perm.seed_new_user_role.assert_called_once()
        assert mock_perm.seed_new_user_role.call_args.kwargs['role'] == 'admin'

    @mock.patch('sky.users.rbac.get_default_role', return_value='user')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_no_role_uses_default(self, mock_perm, mock_token_service, mock_gus,
                                  _mock_default):
        """Without a role, the account is seeded with the configured default."""
        mock_gus.add_or_update_user.return_value = True
        mock_perm.permission_service.get_user_roles.return_value = ['user']
        mock_token_service.token_service.create_token.return_value = {
            'token_id': 'tid',
            'token_hash': 'h',
            'token': 'sky_x',
            'expires_at': None,
        }
        body = payloads.ServiceAccountTokenCreateBody(token_name='sa_default',
                                                      expires_in_days=0)
        users_server.create_service_account_token(_fake_request(), body)
        assert mock_perm.seed_new_user_role.call_args.kwargs['role'] == 'user'


class TestDefaultRoleClamp:
    """`rbac.default_role` may be admin; an SA can't out-rank its creator.

    Reachable whenever an operator sets `rbac.default_role: admin` and demotes
    individual people -- omitting `role` would otherwise hand a non-admin an
    admin-scoped token.
    """

    @staticmethod
    def _create_as(mock_perm, mock_token_service, mock_gus, caller_roles):
        mock_gus.add_or_update_user.return_value = True
        mock_perm.permission_service.get_user_roles.return_value = caller_roles
        mock_token_service.token_service.create_token.return_value = {
            'token_id': 'tid',
            'token_hash': 'h',
            'token': 'sky_x',
            'expires_at': None,
        }
        body = payloads.ServiceAccountTokenCreateBody(token_name='sa_clamp',
                                                      expires_in_days=0)
        users_server.create_service_account_token(
            _fake_request(user_id='caller'), body)
        return mock_perm.seed_new_user_role.call_args.kwargs['role']

    # The multi-role cases are the point: `get_user_roles` does not order its
    # result deterministically, so both orderings must land on `user`, and an
    # unrecognized name must not be mistaken for a low-privilege one.
    @pytest.mark.parametrize('caller_roles,expected', [
        (['user'], 'user'),
        (['viewer'], 'viewer'),
        ([], 'viewer'),
        (['user', 'admin'], 'user'),
        (['admin', 'user'], 'user'),
        (['viewer', 'admin'], 'viewer'),
        (['admin', 'bogus'], 'admin'),
        (['bogus'], 'viewer'),
    ])
    @mock.patch('sky.users.rbac.get_default_role', return_value='admin')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_non_admin_creator_clamps_admin_default(self, mock_perm,
                                                    mock_token_service,
                                                    mock_gus, _mock_default,
                                                    caller_roles, expected):
        assert self._create_as(mock_perm, mock_token_service, mock_gus,
                               caller_roles) == expected

    @mock.patch('sky.users.rbac.configured_default_role', return_value=None)
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_unset_default_is_user_even_for_an_admin(self, mock_perm,
                                                     mock_token_service,
                                                     mock_gus, _mock_unset):
        """With `rbac.default_role` unset, a new SA is not an admin."""
        assert self._create_as(mock_perm, mock_token_service, mock_gus,
                               ['admin']) == 'user'

    @mock.patch('sky.users.rbac.get_default_role', return_value='admin')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_admin_creator_keeps_admin_default(self, mock_perm,
                                               mock_token_service, mock_gus,
                                               _mock_default):
        assert self._create_as(mock_perm, mock_token_service, mock_gus,
                               ['admin']) == 'admin'


_WORKSPACES = {
    'ws-a': {
        'private': True,
        'allowed_users': ['alice', 'ci-bot', 'abcd1234', 'sa-0123456789abcdef'],
    },
    'ws-open': {
        'allowed_users': ['later-bot'],
    },
    'ws-null': {
        'private': True,
        'allowed_users': None,
    },
    'ws-empty': None,
}


class TestNameListedInAllowedUsers:
    """A name listed in any workspace's allowed_users is admin-only.

    allowed_users is resolved by name, so whoever holds a listed name is
    granted the workspace. Workspace membership is not consulted: members
    are refused too (an admin lists the account after it exists).
    """

    @staticmethod
    def _create(mock_perm, mock_token_service, mock_gus, mock_config, name,
                caller_roles):
        mock_config.get_nested.return_value = _WORKSPACES
        mock_perm.permission_service.get_user_roles.return_value = caller_roles
        mock_token_service.token_service.create_token.return_value = {
            'token_id': 'tid',
            'token_hash': 'h',
            'token': 'sky_x',
            'expires_at': None,
        }
        body = payloads.ServiceAccountTokenCreateBody(token_name=name,
                                                      expires_in_days=0,
                                                      role='user')
        return users_server.create_service_account_token(
            _fake_request(user_id='caller'), body)

    @pytest.mark.parametrize(
        'name',
        [
            'ci-bot',  # pre-listed name in a private workspace
            'later-bot',  # listed in a workspace that is not private (yet)
        ])
    @mock.patch('sky.users.server.skypilot_config')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_non_admin_refused(self, mock_perm, mock_token_service, mock_gus,
                               mock_config, name):
        with pytest.raises(fastapi.HTTPException) as exc:
            self._create(mock_perm, mock_token_service, mock_gus, mock_config,
                         name, ['user'])
        assert exc.value.status_code == 400
        assert 'is not available' in exc.value.detail
        mock_gus.add_or_update_user.assert_not_called()
        mock_perm.seed_new_user_role.assert_not_called()
        mock_token_service.token_service.create_token.assert_not_called()

    # An id entry dangles once its user is deleted and then resolves by
    # name, so an id-shaped name is refused even unlisted and even for an
    # admin: it could be listed (by id) later.
    @pytest.mark.parametrize('caller_roles', [['user'], ['admin']])
    @pytest.mark.parametrize(
        'name',
        [
            'abcd1234',  # listed: dangling basic-auth user id (hash prefix)
            'sa-0123456789abcdef',  # listed: dangling service account id
            'deadbeef',  # unlisted user-hash shape
            'sa-' + '0' * 32,  # unlisted legacy service account id shape
            'skypilot-system',
            'skypilot-system-viewer',
        ])
    @mock.patch('sky.users.server.skypilot_config')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_id_shaped_name_refused(self, mock_perm, mock_token_service,
                                    mock_gus, mock_config, name, caller_roles):
        with pytest.raises(fastapi.HTTPException) as exc:
            self._create(mock_perm, mock_token_service, mock_gus, mock_config,
                         name, caller_roles)
        assert exc.value.status_code == 400
        assert 'looks like a user ID' in exc.value.detail
        mock_gus.add_or_update_user.assert_not_called()
        mock_perm.seed_new_user_role.assert_not_called()

    def test_id_shape_covers_every_id_generator(self):
        """If an id format changes, the refusal must change with it."""
        ids = [users_server._generate_service_account_user_id()]
        for name in ['alice', 'bob@example.com', 'ci-bot']:
            ids.append(
                hashlib.md5(name.encode()).hexdigest()
                [:common_utils.USER_HASH_LENGTH])  # basic auth, oauth2-proxy
            ids.append(
                hashlib.sha256(name.encode()).hexdigest()
                [:common_utils.USER_HASH_LENGTH])  # SSO session, SCIM
        ids.append(common_utils.generate_user_hash())
        ids.append(uuid.uuid4().hex[:common_utils.USER_HASH_LENGTH])
        for user_id in ids:
            assert users_server._USER_ID_SHAPED_NAME.fullmatch(user_id), user_id

    @pytest.mark.parametrize(
        'name',
        [
            'abcd12345',
            'sa-ci-bot',
            'Deadbeef',
            # All hex after `sa-`, but not the length of an id.
            'sa-1',
            'sa-cafe',
            'sa-' + '0' * 15,
            'sa-' + '0' * 17,
        ])
    @mock.patch('sky.users.server.skypilot_config')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_near_id_name_allowed(self, mock_perm, mock_token_service, mock_gus,
                                  mock_config, name):
        mock_gus.add_or_update_user.return_value = True
        result = self._create(mock_perm, mock_token_service, mock_gus,
                              mock_config, name, ['user'])
        assert result['token'] == 'sky_x'

    @mock.patch('sky.users.server.skypilot_config')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_admin_may_claim_listed_name(self, mock_perm, mock_token_service,
                                         mock_gus, mock_config):
        mock_gus.add_or_update_user.return_value = True
        result = self._create(mock_perm, mock_token_service, mock_gus,
                              mock_config, 'ci-bot', ['admin'])
        assert result['token'] == 'sky_x'
        mock_perm.seed_new_user_role.assert_called_once()

    @mock.patch('sky.users.server.skypilot_config')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_unlisted_name_allowed(self, mock_perm, mock_token_service,
                                   mock_gus, mock_config):
        """Null allowed_users and a null workspace entry do not break it."""
        mock_gus.add_or_update_user.return_value = True
        result = self._create(mock_perm, mock_token_service, mock_gus,
                              mock_config, 'bob-bot', ['user'])
        assert result['token'] == 'sky_x'
        mock_perm.seed_new_user_role.assert_called_once()

    @mock.patch('sky.users.server.skypilot_config')
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.token_service')
    @mock.patch('sky.users.server.permission')
    def test_duplicate_name_is_400_with_same_detail(self, mock_perm,
                                                    mock_token_service,
                                                    mock_gus, mock_config):
        """Taken and reserved names read the same, and stay a 400."""
        mock_gus.add_or_update_user.return_value = False  # name exists
        with pytest.raises(fastapi.HTTPException) as dup:
            self._create(mock_perm, mock_token_service, mock_gus, mock_config,
                         'bob-bot', ['user'])
        with pytest.raises(fastapi.HTTPException) as listed:
            self._create(mock_perm, mock_token_service, mock_gus, mock_config,
                         'ci-bot', ['user'])
        assert dup.value.status_code == 400
        assert (dup.value.detail.replace('bob-bot',
                                         'X') == listed.value.detail.replace(
                                             'ci-bot', 'X'))
        mock_perm.seed_new_user_role.assert_not_called()


def _update_role_body(role):
    return payloads.ServiceAccountTokenUpdateRoleBody(token_id='tid', role=role)


def _token_info(creator='regular-user'):
    return {
        'creator_user_hash': creator,
        'service_account_user_id': 'sa-1234',
    }


class TestUpdateServiceAccountRole:
    """Owning a service account does not entitle raising its role."""

    # 'Admin' and '' are the same escalation as 'bogus': an unrecognized role
    # has no Casbin policy, and the blocklist reads that as allow-everything.
    @pytest.mark.parametrize('role', ['bogus', 'Admin', ''])
    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.permission')
    def test_unsupported_role_rejected(self, mock_perm, mock_gus, role):
        mock_gus.get_service_account_token.return_value = _token_info()
        mock_perm.permission_service.get_user_roles.return_value = ['user']
        with pytest.raises(fastapi.HTTPException) as exc:
            users_server.update_service_account_role(
                _fake_request(user_id='regular-user'), _update_role_body(role))
        assert exc.value.status_code == 400
        assert 'Invalid role' in exc.value.detail
        mock_perm.permission_service.update_role.assert_not_called()

    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.permission')
    def test_non_admin_cannot_grant_admin(self, mock_perm, mock_gus):
        mock_gus.get_service_account_token.return_value = _token_info()
        mock_perm.permission_service.get_user_roles.return_value = ['user']
        with pytest.raises(fastapi.HTTPException) as exc:
            users_server.update_service_account_role(
                _fake_request(user_id='regular-user'),
                _update_role_body('admin'))
        assert exc.value.status_code == 403
        assert 'Only admins' in exc.value.detail
        mock_perm.permission_service.update_role.assert_not_called()

    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.permission')
    def test_residual_admin_role_does_not_grant(self, mock_perm, mock_gus):
        """A leftover `admin` next to a restricted role is not admin.

        `check_endpoint_permission` still applies the `user` blocklist to such
        a caller, so treating them as admin here would be an escalation.
        """
        mock_gus.get_service_account_token.return_value = _token_info()
        mock_perm.permission_service.get_user_roles.return_value = [
            'user', 'admin'
        ]
        with pytest.raises(fastapi.HTTPException) as exc:
            users_server.update_service_account_role(
                _fake_request(user_id='regular-user'),
                _update_role_body('admin'))
        assert exc.value.status_code == 403
        mock_perm.permission_service.update_role.assert_not_called()

    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.permission')
    def test_non_admin_can_grant_non_admin(self, mock_perm, mock_gus):
        mock_gus.get_service_account_token.return_value = _token_info()
        mock_perm.permission_service.get_user_roles.return_value = ['user']
        result = users_server.update_service_account_role(
            _fake_request(user_id='regular-user'), _update_role_body('viewer'))
        assert result['new_role'] == 'viewer'
        assert mock_perm.permission_service.update_role.call_args[0] == (
            'sa-1234', 'viewer')

    @mock.patch('sky.users.server.global_user_state')
    @mock.patch('sky.users.server.permission')
    def test_admin_can_grant_admin(self, mock_perm, mock_gus):
        mock_gus.get_service_account_token.return_value = _token_info(
            creator='admin-user')
        mock_perm.permission_service.get_user_roles.return_value = ['admin']
        result = users_server.update_service_account_role(
            _fake_request(), _update_role_body('admin'))
        assert result['new_role'] == 'admin'
        assert mock_perm.permission_service.update_role.call_args[0] == (
            'sa-1234', 'admin')
