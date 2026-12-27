"""Unit tests for /users/batch_update and the admin demotion check."""

from unittest import mock

import fastapi
import filelock
import pytest

from sky import models
from sky.server import plugin_hooks
from sky.server.requests import payloads
from sky.skylet import constants
from sky.users import server
from sky.utils import common
from sky.utils import resource_checker


@pytest.fixture
def admin_request():
    request = mock.MagicMock(spec=fastapi.Request)
    request.state = mock.MagicMock()
    request.state.auth_user = None  # Unauthenticated == admin in current logic
    return request


def _mk_user(user_id, name='User'):
    return models.User(id=user_id, name=name)


class TestUserBatchUpdate:
    """Tests for POST /users/batch_update."""

    @mock.patch('sky.utils.resource_checker.check_user_role_demotion')
    @mock.patch('sky.users.permission.permission_service.update_roles')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.global_user_state.get_users')
    def test_promote_two_users_to_admin(self, mock_get_users,
                                        mock_get_users_for_role,
                                        mock_get_user_roles, mock_update_roles,
                                        mock_demotion_check, admin_request):
        # Promotion path uses get_users(set(user_ids)), which returns
        # {id -> User}.
        mock_get_users.return_value = {
            'u1': _mk_user('u1', name='name-u1'),
            'u2': _mk_user('u2', name='name-u2'),
        }
        # Both users are currently role=user; nobody is admin or viewer.
        mock_get_users_for_role.side_effect = (lambda r: ['u1', 'u2']
                                               if r == 'user' else [])
        mock_get_user_roles.return_value = ['user']

        body = payloads.UserBatchUpdateBody(user_ids=['u1', 'u2'], role='admin')

        result = server.user_batch_update(admin_request, body)

        assert result == {'succeeded': ['u1', 'u2'], 'failed': []}
        # Both roles are written together.
        mock_update_roles.assert_called_once_with({
            'u1': 'admin',
            'u2': 'admin'
        },
                                                  existing_users_only=True)
        # Promotions never trigger the demotion check.
        mock_demotion_check.assert_not_called()

    @mock.patch('sky.users.permission.permission_service.update_roles')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.global_user_state.get_users')
    def test_internal_user_and_missing_user_are_isolated_failures(
            self, mock_get_users, mock_get_users_for_role, mock_get_user_roles,
            mock_update_roles, admin_request):
        # 'unknown' is intentionally NOT in the get_users return so the
        # lookup returns None and the batch records it as a failure.
        # Promotion path uses get_users(set(user_ids)) -> {id -> User}.
        known_users = [
            _mk_user('good', name='good'),
            _mk_user(constants.SKYPILOT_SYSTEM_USER_ID, name='system'),
            _mk_user(constants.SKYPILOT_SYSTEM_VIEWER_USER_ID,
                     name='system-viewer'),
            _mk_user(common.SERVER_ID, name='server'),
        ]
        mock_get_users.return_value = {u.id: u for u in known_users}
        mock_get_users_for_role.side_effect = (
            lambda r: [u.id for u in known_users] if r == 'user' else [])
        mock_get_user_roles.return_value = ['user']

        body = payloads.UserBatchUpdateBody(user_ids=[
            'good',
            constants.SKYPILOT_SYSTEM_USER_ID,
            constants.SKYPILOT_SYSTEM_VIEWER_USER_ID,
            common.SERVER_ID,
            'unknown',
        ],
                                            role='admin')

        result = server.user_batch_update(admin_request, body)

        assert result['succeeded'] == ['good']
        failed_ids = sorted(f['user_id'] for f in result['failed'])
        assert failed_ids == sorted([
            constants.SKYPILOT_SYSTEM_USER_ID,
            constants.SKYPILOT_SYSTEM_VIEWER_USER_ID,
            common.SERVER_ID,
            'unknown',
        ])
        # Only the good user's role is written.
        mock_update_roles.assert_called_once_with({'good': 'admin'},
                                                  existing_users_only=True)

    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    def test_non_admin_caller_is_forbidden(self, mock_get_user_roles):
        request = mock.MagicMock(spec=fastapi.Request)
        request.state = mock.MagicMock()
        request.state.auth_user = _mk_user('caller', name='caller')
        mock_get_user_roles.return_value = ['user']

        body = payloads.UserBatchUpdateBody(user_ids=['u1'], role='admin')

        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_batch_update(request, body)
        assert exc_info.value.status_code == 403

    def test_empty_user_ids_rejected(self, admin_request):
        body = payloads.UserBatchUpdateBody(user_ids=[], role='admin')
        with pytest.raises(fastapi.HTTPException) as exc_info:
            server.user_batch_update(admin_request, body)
        assert exc_info.value.status_code == 400

    @mock.patch('sky.utils.resource_checker.ResourceSnapshot.fetch_for_users',
                return_value=mock.MagicMock())
    @mock.patch('sky.utils.resource_checker.load_fresh_workspaces',
                return_value={})
    @mock.patch('sky.utils.resource_checker.check_user_role_demotion')
    @mock.patch('sky.users.permission.permission_service.update_roles')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.global_user_state.get_all_users')
    def test_demotion_failure_isolated_to_offending_user(
            self, mock_get_all_users, mock_get_users_for_role,
            mock_get_user_roles, mock_update_roles, mock_demotion_check,
            mock_load_fresh_workspaces, mock_get_active_resources,
            admin_request):
        mock_get_all_users.return_value = [
            _mk_user('u1', name='name-u1'),
            _mk_user('u2', name='name-u2'),
            _mk_user('u3', name='name-u3'),
        ]
        mock_get_users_for_role.side_effect = (lambda r: ['u1', 'u2', 'u3']
                                               if r == 'admin' else [])
        mock_get_user_roles.return_value = ['admin']

        def fake_demotion_check(user, **_kwargs):
            if user.id == 'u2':
                raise ValueError(
                    "user 'u2' has active resources in 'private-ws'")

        mock_demotion_check.side_effect = fake_demotion_check

        body = payloads.UserBatchUpdateBody(user_ids=['u1', 'u2', 'u3'],
                                            role='user')

        result = server.user_batch_update(admin_request, body)

        assert sorted(result['succeeded']) == ['u1', 'u3']
        assert len(result['failed']) == 1
        assert result['failed'][0]['user_id'] == 'u2'
        # One fetch, scoped to the users being demoted.
        mock_get_active_resources.assert_called_once_with(['u1', 'u2', 'u3'])
        # Only the two that passed the check are written.
        mock_update_roles.assert_called_once_with({
            'u1': 'user',
            'u3': 'user'
        },
                                                  existing_users_only=True)

    @mock.patch('sky.utils.resource_checker.ResourceSnapshot.fetch_for_users',
                return_value=mock.MagicMock())
    @mock.patch('sky.utils.resource_checker.load_fresh_workspaces',
                return_value={})
    @mock.patch('sky.utils.resource_checker.check_user_role_demotion')
    @mock.patch('sky.users.permission.permission_service.update_roles')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.global_user_state.get_all_users')
    def test_demotion_check_also_fires_for_admin_to_viewer(
            self, mock_get_all_users, mock_get_users_for_role,
            mock_get_user_roles, mock_update_roles, mock_demotion_check,
            mock_load_fresh_workspaces, mock_get_active_resources,
            admin_request):
        mock_get_all_users.return_value = [_mk_user('u1', name='alice')]
        mock_get_users_for_role.side_effect = (lambda r: ['u1']
                                               if r == 'admin' else [])
        mock_get_user_roles.return_value = ['admin']

        body = payloads.UserBatchUpdateBody(user_ids=['u1'], role='viewer')
        result = server.user_batch_update(admin_request, body)

        assert result == {'succeeded': ['u1'], 'failed': []}
        mock_demotion_check.assert_called_once()
        mock_update_roles.assert_called_once_with({'u1': 'viewer'},
                                                  existing_users_only=True)

    @mock.patch('sky.users.permission.permission_service.update_roles')
    @mock.patch('sky.users.permission.permission_service.get_user_roles')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    @mock.patch('sky.global_user_state.get_users')
    def test_noop_when_role_unchanged(self, mock_get_users,
                                      mock_get_users_for_role,
                                      mock_get_user_roles, mock_update_roles,
                                      admin_request):
        # Promotion path -> get_users(set(user_ids)) returns {id -> User}.
        mock_get_users.return_value = {'u1': _mk_user('u1', name='alice')}
        # u1 is already an admin; the batch is a no-op.
        mock_get_users_for_role.side_effect = (lambda r: ['u1']
                                               if r == 'admin' else [])
        mock_get_user_roles.return_value = ['admin']

        body = payloads.UserBatchUpdateBody(user_ids=['u1'], role='admin')

        result = server.user_batch_update(admin_request, body)

        assert result == {'succeeded': ['u1'], 'failed': []}
        mock_update_roles.assert_not_called()


class TestUserRoleDemotion:
    """Tests for resource_checker.check_user_role_demotion."""

    # check_user_role_demotion calls skypilot_config.safe_reload_config() at
    # the top to guarantee fresh workspace data for sync endpoint callers
    # (see resource_checker.py). Stub it out in unit tests so we don't hit
    # the real filesystem / file lock.
    @pytest.fixture(autouse=True)
    def _stub_safe_reload(self):
        with mock.patch('sky.skypilot_config.safe_reload_config'):
            yield

    @mock.patch('sky.utils.resource_checker._get_active_resources')
    @mock.patch('sky.skypilot_config.get_nested')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_no_workspaces_is_a_noop(self, mock_get_users_for_role,
                                     mock_get_ws_users, mock_get_nested,
                                     mock_get_active):
        mock_get_nested.return_value = {}
        # Should not raise.
        resource_checker.check_user_role_demotion(_mk_user('u1', name='alice'))
        mock_get_active.assert_not_called()

    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.utils.resource_checker._get_active_resources')
    @mock.patch('sky.skypilot_config.get_nested')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_blocks_when_user_has_active_cluster_in_lost_workspace(
            self, mock_get_users_for_role, mock_get_ws_users, mock_get_nested,
            mock_get_active, mock_get_user):
        mock_get_nested.return_value = {
            'private-locked': {
                'private': True,
                'allowed_users': []
            },
        }
        mock_get_ws_users.return_value = []  # demoted user not allowed
        mock_get_users_for_role.return_value = []  # no other admins
        mock_get_active.return_value = ([{
            'name': 'c1',
            'user_hash': 'u1',
            'workspace': 'private-locked'
        }], [])
        mock_get_user.return_value = _mk_user('u1', name='alice')

        with pytest.raises(ValueError) as exc_info:
            resource_checker.check_user_role_demotion(
                _mk_user('u1', name='alice'))
        msg = str(exc_info.value)
        assert "'alice'" in msg
        assert 'private-locked' in msg
        assert 'c1' in msg

    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.utils.resource_checker._get_active_resources')
    @mock.patch('sky.skypilot_config.get_nested')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_allows_when_user_remains_in_allowed_users(
            self, mock_get_users_for_role, mock_get_ws_users, mock_get_nested,
            mock_get_active, mock_get_user):
        mock_get_nested.return_value = {
            'private-still-allowed': {
                'private': True,
                'allowed_users': ['u1']
            },
        }
        mock_get_ws_users.return_value = ['u1']  # demoted user is allowed
        mock_get_users_for_role.return_value = []
        mock_get_active.return_value = ([{
            'name': 'c1',
            'user_hash': 'u1',
            'workspace': 'private-still-allowed'
        }], [])
        mock_get_user.return_value = _mk_user('u1', name='alice')

        # Should not raise.
        resource_checker.check_user_role_demotion(_mk_user('u1', name='alice'))

    @mock.patch('sky.global_user_state.get_user')
    @mock.patch('sky.utils.resource_checker._get_active_resources')
    @mock.patch('sky.skypilot_config.get_nested')
    @mock.patch('sky.workspaces.utils.get_workspace_users')
    @mock.patch('sky.users.permission.permission_service.get_users_for_role')
    def test_allows_when_user_only_has_resources_in_public_workspace(
            self, mock_get_users_for_role, mock_get_ws_users, mock_get_nested,
            mock_get_active, mock_get_user):
        mock_get_nested.return_value = {
            'public-ws': {
                'private': False
            },
        }
        mock_get_users_for_role.return_value = []
        mock_get_active.return_value = ([{
            'name': 'c1',
            'user_hash': 'u1',
            'workspace': 'public-ws'
        }], [])
        mock_get_user.return_value = _mk_user('u1', name='alice')

        # Should not raise (public workspace not even checked).
        resource_checker.check_user_role_demotion(_mk_user('u1', name='alice'))
        mock_get_ws_users.assert_not_called()


def _promote(monkeypatch, admin_request, user_ids):
    """Promotes `user_ids` (all `user` now) to admin; returns the
    update_roles calls and the result."""
    monkeypatch.setattr(server.global_user_state, 'get_users',
                        lambda ids: {u: _mk_user(u) for u in ids})
    monkeypatch.setattr(server.permission.permission_service,
                        'get_users_for_role', lambda r: list(user_ids)
                        if r == 'user' else [])
    writes = []

    def update_roles(roles, existing_users_only=False):
        assert existing_users_only
        writes.append(sorted(roles))
        return []

    monkeypatch.setattr(server.permission.permission_service, 'update_roles',
                        update_roles)
    body = payloads.UserBatchUpdateBody(user_ids=list(user_ids), role='admin')
    return writes, server.user_batch_update(admin_request, body)


def test_a_batch_takes_no_user_lock_and_writes_once(monkeypatch, admin_request,
                                                    tmp_path):
    """The whole batch is one role write: a user whose lock another request
    holds is still updated, and nothing waits on that lock."""
    monkeypatch.setattr(server, 'USER_LOCK_PATH',
                        str(tmp_path / '.{user_id}.lock'))
    monkeypatch.setattr(server, 'USER_LOCK_TIMEOUT_SECONDS', 0.5)
    users = [f'u{i:03d}' for i in range(120)]
    with filelock.FileLock(str(tmp_path / '.u001.lock')):
        writes, result = _promote(monkeypatch, admin_request, users)
    assert writes == [users]
    assert result == {'succeeded': users, 'failed': []}


def test_a_failed_write_fails_every_user_in_it(monkeypatch, admin_request):

    def fail(roles, existing_users_only=False):  # pylint: disable=unused-argument
        raise RuntimeError('database is locked')

    monkeypatch.setattr(server.global_user_state, 'get_users',
                        lambda ids: {u: _mk_user(u) for u in ids})
    monkeypatch.setattr(server.permission.permission_service,
                        'get_users_for_role', lambda r: ['u1', 'u2']
                        if r == 'user' else [])
    monkeypatch.setattr(server.permission.permission_service, 'update_roles',
                        fail)
    body = payloads.UserBatchUpdateBody(user_ids=['u2', 'u1'], role='admin')
    result = server.user_batch_update(admin_request, body)
    assert result['succeeded'] == []
    assert sorted(f['user_id'] for f in result['failed']) == ['u1', 'u2']


def test_a_user_deleted_after_the_checks_is_reported_failed(
        monkeypatch, admin_request):
    """update_roles skips a user deleted since the checks; the batch must not
    report it updated."""
    monkeypatch.setattr(server.global_user_state, 'get_users',
                        lambda ids: {u: _mk_user(u) for u in ids})
    monkeypatch.setattr(server.permission.permission_service,
                        'get_users_for_role', lambda r: ['u1', 'u2']
                        if r == 'user' else [])
    monkeypatch.setattr(server.permission.permission_service,
                        'update_roles',
                        lambda roles, existing_users_only=False: ['u2'])
    body = payloads.UserBatchUpdateBody(user_ids=['u1', 'u2'], role='admin')
    result = server.user_batch_update(admin_request, body)
    assert result['succeeded'] == ['u1']
    assert result['failed'] == [{
        'user_id': 'u2',
        'error': 'User u2 does not exist'
    }]


def test_batch_demotion_rejection_reports_one_failure(monkeypatch,
                                                      admin_request):
    """The demotion precheck failure is reported once, with the held role,
    the requested role and the reason."""
    reason = "user 'u1' has active resources in 'private-ws'"
    monkeypatch.setattr(server.global_user_state, 'get_all_users',
                        lambda: [_mk_user('u1', name='alice')])
    monkeypatch.setattr(server.permission.permission_service,
                        'get_users_for_role', lambda role: ['u1']
                        if role == 'admin' else [])
    monkeypatch.setattr(server.permission.permission_service, 'get_user_roles',
                        lambda user_id: ['admin'])
    monkeypatch.setattr(server.resource_checker, 'load_fresh_workspaces',
                        lambda: {})
    monkeypatch.setattr(server.resource_checker.ResourceSnapshot,
                        'fetch_for_users', lambda user_ids: mock.MagicMock())
    monkeypatch.setattr(server.resource_checker, 'check_user_role_demotion',
                        mock.Mock(side_effect=ValueError(reason)))
    update_roles = mock.Mock()
    monkeypatch.setattr(server.permission.permission_service, 'update_roles',
                        update_roles)
    events = []
    monkeypatch.setattr(
        plugin_hooks, '_ACCESS_CHANGE_HOOKS',
        {'test': lambda changes, ctx: events.append((changes, ctx))})

    body = payloads.UserBatchUpdateBody(user_ids=['u1'], role='user')
    result = server.user_batch_update(admin_request, body)

    assert result == {
        'succeeded': [],
        'failed': [{
            'user_id': 'u1',
            'error': reason
        }]
    }
    update_roles.assert_not_called()
    assert len(events) == 1
    changes, ctx = events[0]
    assert [(c.subject_id, c.kind, c.before, c.after) for c in changes
           ] == [('u1', 'role', ['admin'], ['user'])]
    assert [c.subject_name for c in changes] == ['alice']
    assert ctx.success is False
    assert ctx.error == reason


def test_batch_internal_user_failure_reports_held_role(monkeypatch,
                                                       admin_request):
    """A rejected role change of an internal user reports the role it holds
    as the before value."""
    system_id = constants.SKYPILOT_SYSTEM_USER_ID
    monkeypatch.setattr(server.global_user_state, 'get_all_users',
                        lambda: [_mk_user(system_id, name='skypilot-system')])
    monkeypatch.setattr(server.permission.permission_service,
                        'get_users_for_role', lambda role: [system_id]
                        if role == 'admin' else [])
    monkeypatch.setattr(server.resource_checker, 'load_fresh_workspaces',
                        lambda: {})
    monkeypatch.setattr(server.resource_checker.ResourceSnapshot,
                        'fetch_for_users', lambda user_ids: mock.MagicMock())
    update_roles = mock.Mock()
    monkeypatch.setattr(server.permission.permission_service, 'update_roles',
                        update_roles)
    events = []
    monkeypatch.setattr(
        plugin_hooks, '_ACCESS_CHANGE_HOOKS',
        {'test': lambda changes, ctx: events.append((changes, ctx))})

    body = payloads.UserBatchUpdateBody(user_ids=[system_id], role='user')
    result = server.user_batch_update(admin_request, body)

    assert result['succeeded'] == []
    assert [f['user_id'] for f in result['failed']] == [system_id]
    update_roles.assert_not_called()
    assert len(events) == 1
    changes, ctx = events[0]
    assert [(c.subject_id, c.kind, c.before, c.after) for c in changes
           ] == [(system_id, 'role', ['admin'], ['user'])]
    assert [c.subject_name for c in changes] == ['skypilot-system']
    assert ctx.success is False
