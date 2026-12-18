"""Role changes and deletes through the real handlers, on a real database."""
# pylint: disable=protected-access,redefined-outer-name
from concurrent import futures
import contextlib
import threading
from unittest import mock

import fastapi
import pytest
import sqlalchemy

from sky import global_user_state
from sky import models
from sky.server.requests import payloads
from sky.users import permission
from sky.users import server
from sky.utils.db import migration_utils

_ADMINS = ['alice', 'bob']


@pytest.fixture
def engine(tmp_path, monkeypatch):
    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/state.db')
    migration_utils.safe_alembic_upgrade(
        engine, migration_utils.GLOBAL_USER_STATE_DB_NAME,
        migration_utils.GLOBAL_USER_STATE_VERSION)
    # The manager serves every read and write in global_user_state.
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    monkeypatch.setattr(global_user_state, 'initialize_and_get_db',
                        lambda: engine)
    assert global_user_state.get_all_users() == []
    yield engine
    engine.dispose()


@pytest.fixture
def service(engine, monkeypatch):  # pylint: disable=unused-argument
    """The service the handlers use, with two human admins and one user."""
    monkeypatch.setattr(permission, '_policy_lock', contextlib.nullcontext)
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    monkeypatch.setattr(permission.rbac,
                        'get_default_role',
                        lambda authenticated=True: 'user')
    monkeypatch.setattr(server, '_user_lock', contextlib.nullcontext)
    for name in ('load_fresh_workspaces', 'ResourceSnapshot',
                 'check_user_role_demotion',
                 'check_no_active_resources_for_users'):
        monkeypatch.setattr(server.resource_checker, name, mock.MagicMock())
    monkeypatch.setattr(server.user_resolver.UserResolver,
                        'resolve_workspaces_allowed_users',
                        lambda self, workspaces: {})
    service = permission.PermissionService()
    service._lazy_initialize()
    monkeypatch.setattr(permission, 'permission_service', service)
    for user_id in _ADMINS + ['carol']:
        _add_sso_user(user_id)
        service.update_role(user_id, 'admin' if user_id in _ADMINS else 'user')
    return service


def _add_sso_user(user_id):
    global_user_state.add_or_update_user(
        models.User(id=user_id,
                    name=user_id,
                    user_type=models.UserType.SSO.value))


def _request_by(user_id):
    request = mock.MagicMock(spec=fastapi.Request)
    request.state = mock.MagicMock()
    request.state.auth_user = (None if user_id is None else models.User(
        id=user_id, name=user_id))
    return request


def _batch_update(caller, user_ids, role):
    return server.user_batch_update(
        _request_by(caller),
        payloads.UserBatchUpdateBody(user_ids=user_ids, role=role))


def _update(caller, user_id, role, password=None):
    server.user_update(
        _request_by(caller),
        payloads.UserUpdateBody(user_id=user_id, role=role, password=password))


def _human_admins(service):
    return set(service.get_users_for_role('admin')) & set(_ADMINS)


def test_batch_update_replaces_duplicate_role_rows(service, engine):
    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.text('INSERT INTO casbin_rule (ptype, v0, v1) '
                            'VALUES (\'g\', \'bob\', \'admin\')'))

    result = _batch_update('alice', ['bob'], 'user')

    with engine.connect() as conn:
        roles = conn.execute(
            sqlalchemy.text('SELECT v1 FROM casbin_rule WHERE ptype = \'g\' '
                            'AND v0 = \'bob\'')).scalars().all()
    assert roles == ['user']
    assert result == {'succeeded': ['bob'], 'failed': []}


def test_batch_update_of_a_blank_user_id_keeps_other_roles(service):
    _add_sso_user('')
    service.update_role('', 'admin')

    _batch_update('alice', [''], 'user')

    assert _human_admins(service) == set(_ADMINS)
    assert service.get_user_roles('carol') == ['user']


def test_an_admin_can_be_demoted_while_another_remains(service):
    _batch_update('alice', ['bob'], 'user')
    assert _human_admins(service) == {'alice'}


def test_batch_update_skips_the_callers_own_admin_role(service):
    result = _batch_update('alice', _ADMINS + ['carol'], 'user')

    assert _human_admins(service) == {'alice'}
    assert sorted(result['succeeded']) == ['bob', 'carol']
    assert [f['user_id'] for f in result['failed']] == ['alice']
    assert 'your own admin role' in result['failed'][0]['error']


def test_batch_update_without_identity_changes_nothing(service):
    with pytest.raises(fastapi.HTTPException) as e:
        _batch_update(None, _ADMINS + ['carol'], 'viewer')

    assert e.value.status_code == 400
    assert _human_admins(service) == set(_ADMINS)
    assert service.get_user_roles('carol') == ['user']


@pytest.mark.parametrize('caller', ['alice', None])
def test_update_keeps_the_last_admin(service, caller):
    service.update_role('bob', 'user')
    with pytest.raises(fastapi.HTTPException) as e:
        _update(caller, 'alice', 'user')
    assert e.value.status_code == 400
    assert _human_admins(service) == {'alice'}


def test_an_admin_cannot_demote_themselves_while_another_remains(service):
    with pytest.raises(fastapi.HTTPException) as e:
        _update('alice', 'alice', 'user')
    assert 'your own admin role' in e.value.detail
    assert _human_admins(service) == set(_ADMINS)


def test_a_refused_role_change_keeps_the_password(service):
    service.update_role('bob', 'user')
    with pytest.raises(fastapi.HTTPException):
        _update(None, 'alice', 'user', password='new-password')
    assert global_user_state.get_user('alice').password is None


@pytest.mark.parametrize('caller', ['alice', None])
def test_delete_keeps_the_last_admin(service, caller):
    service.update_role('bob', 'user')
    with pytest.raises(fastapi.HTTPException) as e:
        server.user_delete(_request_by(caller),
                           payloads.UserDeleteBody(user_id='alice'))
    assert e.value.status_code == 400
    assert _human_admins(service) == {'alice'}
    assert global_user_state.get_user('alice') is not None


def test_an_admin_cannot_delete_themselves_while_another_remains(service):
    with pytest.raises(fastapi.HTTPException) as e:
        server.user_delete(_request_by('alice'),
                           payloads.UserDeleteBody(user_id='alice'))
    assert 'your own account' in e.value.detail
    assert _human_admins(service) == set(_ADMINS)


@pytest.mark.parametrize('handler,body', [
    (server.delete_service_account_token,
     payloads.ServiceAccountTokenDeleteBody(token_id='t')),
    (server.update_service_account_role,
     payloads.ServiceAccountTokenUpdateRoleBody(token_id='t', role='user')),
])
def test_an_admin_cannot_remove_themselves_through_a_token(
        service, monkeypatch, handler, body):
    monkeypatch.setattr(
        global_user_state, 'get_service_account_token', lambda token_id: {
            'creator_user_hash': 'alice',
            'service_account_user_id': 'alice'
        })
    with pytest.raises(fastapi.HTTPException) as e:
        handler(_request_by('alice'), body)
    assert e.value.status_code == 400
    assert 'your own' in e.value.detail
    assert _human_admins(service) == set(_ADMINS)
    assert global_user_state.get_user('alice') is not None


def test_an_invalid_password_changes_no_role(service, monkeypatch):
    monkeypatch.setattr(server.server_common.crypt_ctx, 'hash',
                        mock.MagicMock(side_effect=ValueError('bad')))
    with pytest.raises(ValueError):
        _update('alice', 'carol', 'admin', password='bad')
    assert service.get_user_roles('carol') == ['user']


@pytest.mark.parametrize(
    'failing', ['UPDATE users SET password', 'INSERT INTO casbin_rule'])
def test_a_failed_write_changes_neither_role_nor_password(
        service, engine, failing):
    _update('alice', 'carol', 'user', password='old')
    before = global_user_state.get_user('carol').password

    def fail(conn, cursor, statement, *args):
        if statement.startswith(failing):
            raise RuntimeError('write failed')

    sqlalchemy.event.listen(engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(RuntimeError, match='write failed'):
            _update('alice', 'carol', 'admin', password='new')
    finally:
        sqlalchemy.event.remove(engine, 'before_cursor_execute', fail)

    service.refresh_policy()
    assert service.get_user_roles('carol') == ['user']
    assert global_user_state.get_user('carol').password == before

    _update('alice', 'carol', 'admin', password='new')
    assert service.get_user_roles('carol') == ['admin']
    assert global_user_state.get_user('carol').password != before


def test_a_password_is_written_with_an_unchanged_role(service):
    assert service.update_role('carol',
                               'user',
                               existing_user_only=True,
                               password_hash='new-hash')
    assert service.get_user_roles('carol') == ['user']
    assert global_user_state.get_user('carol').password == 'new-hash'


def test_a_missing_user_gets_no_role_and_no_password(service):
    assert not service.update_role(
        'nobody', 'admin', existing_user_only=True, password_hash='new-hash')
    assert service.get_user_roles('nobody') == []
    assert global_user_state.get_user('nobody') is None


def test_an_admin_with_a_second_role_does_not_count(service, engine):
    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.text('INSERT INTO casbin_rule (ptype, v0, v1) '
                            'VALUES (\'g\', \'bob\', \'user\')'))
    with pytest.raises(permission.LastAdminError):
        service.update_role('alice', 'user', keep_an_admin=True)
    assert service.get_user_roles('alice') == ['admin']


def _token_of(monkeypatch, user_id):
    monkeypatch.setattr(
        global_user_state, 'get_service_account_token', lambda token_id: {
            'creator_user_hash': user_id,
            'service_account_user_id': user_id
        })


@pytest.mark.parametrize('caller,role', [('alice', 'admin'),
                                         ('carol', 'viewer')])
def test_other_role_changes_through_an_own_token_are_allowed(
        service, monkeypatch, caller, role):
    _token_of(monkeypatch, caller)
    server.update_service_account_role(
        _request_by(caller),
        payloads.ServiceAccountTokenUpdateRoleBody(token_id='t', role=role))
    assert service.get_user_roles(caller) == [role]


def test_the_last_admins_can_hand_over_in_one_change(service):
    service.update_roles({
        'alice': 'user',
        'bob': 'user',
        'carol': 'admin'
    },
                         keep_an_admin=True)
    assert service.get_user_roles('carol') == ['admin']
    assert _human_admins(service) == set()


@pytest.mark.parametrize('actions', [('demote', 'demote'), ('delete', 'delete'),
                                     ('delete', 'demote')])
def test_two_admins_removed_at_once_leave_one(service, monkeypatch, actions):
    lock = threading.Lock()
    monkeypatch.setattr(permission, '_policy_lock', lambda timeout=None: lock)
    # Both wait here if the check runs outside the lock.
    both_checked = threading.Barrier(2)
    check = service._check_admin_remains_no_lock

    def slow_check(*args):
        check(*args)
        try:
            both_checked.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass

    monkeypatch.setattr(service, '_check_admin_remains_no_lock', slow_check)

    def remove(user_id, action):
        try:
            if action == 'demote':
                service.update_role(user_id, 'user', keep_an_admin=True)
            else:
                service.delete_user_and_record(user_id, keep_an_admin=True)
        except permission.LastAdminError:
            return 'refused'
        return 'removed'

    with futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(remove, _ADMINS, actions))

    assert sorted(results) == ['refused', 'removed']
    assert len(_human_admins(service)) == 1


def test_another_admin_can_be_deleted(service):
    server.user_delete(_request_by('alice'),
                       payloads.UserDeleteBody(user_id='bob'))
    assert _human_admins(service) == {'alice'}
    assert global_user_state.get_user('bob') is None


def test_an_admin_who_cannot_log_in_does_not_count(service):
    global_user_state.add_or_update_user(models.User(id='client', name='c'))
    service.update_role('client', 'admin')
    service.update_role('bob', 'user')
    with pytest.raises(fastapi.HTTPException):
        _update(None, 'alice', 'user')
    assert _human_admins(service) == {'alice'}


def test_roles_can_change_where_no_admin_can_log_in(service):
    """A server without authentication has only untyped users."""
    service.update_roles({user_id: 'user' for user_id in _ADMINS})
    global_user_state.add_or_update_user(models.User(id='client', name='c'))
    service.update_role('client', 'admin')
    _update(None, 'client', 'user')
    assert service.get_user_roles('client') == ['user']


def test_the_last_admin_service_account_keeps_its_role(service, monkeypatch):
    service.update_roles({user_id: 'user' for user_id in _ADMINS})
    global_user_state.add_or_update_user(
        models.User(id='sa-1', name='sa', user_type=models.UserType.SA.value))
    service.update_role('sa-1', 'admin')
    monkeypatch.setattr(permission, '_service_accounts_with_live_tokens',
                        lambda: {'sa-1'})
    monkeypatch.setattr(
        global_user_state, 'get_service_account_token', lambda token_id: {
            'creator_user_hash': 'carol',
            'service_account_user_id': 'sa-1'
        })
    with pytest.raises(fastapi.HTTPException) as e:
        server.update_service_account_role(
            _request_by('carol'),
            payloads.ServiceAccountTokenUpdateRoleBody(token_id='t',
                                                       role='user'))
    assert e.value.status_code == 400
    assert service.get_user_roles('sa-1') == ['admin']
