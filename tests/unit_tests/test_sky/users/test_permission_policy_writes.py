"""Multi-row policy writes commit once, and no reader sees one half done.

Each test runs on SQLite, and on PostgreSQL when SKYPILOT_TEST_PG_URL is set.
"""
# pylint: disable=protected-access,redefined-outer-name
import contextlib
import copy
import os
import sqlite3
import threading
import time
from unittest import mock

import casbin
import pytest
import sqlalchemy
import sqlalchemy_adapter

from sky import exceptions
from sky import global_user_state
from sky import models
from sky import skypilot_config
from sky.users import permission
from sky.users import resolver as resolver_lib
from sky.utils import common
from sky.utils import locks
from sky.utils.db import migration_utils
from sky.workspaces import core

_PG_URL = os.environ.get('SKYPILOT_TEST_PG_URL')
_PG_SCHEMA = 'rbac_policy_writes_test'
_REAL_POLICY_LOCK = permission._policy_lock


@pytest.fixture(params=[
    'sqlite',
    pytest.param('postgres',
                 marks=[
                     pytest.mark.skipif(
                         not _PG_URL, reason='SKYPILOT_TEST_PG_URL is not set'),
                     pytest.mark.xdist_group('rbac_policy_writes_pg')
                 ])
])
def engine(request, tmp_path):
    """A global_user_state database migrated by the real migrations."""
    if request.param == 'sqlite':
        url = sqlalchemy.engine.make_url(f'sqlite:///{tmp_path}/state.db')
    else:
        pg_url = sqlalchemy.engine.make_url(_PG_URL).set(
            drivername='postgresql+psycopg2')
        admin = sqlalchemy.create_engine(pg_url)
        with admin.begin() as conn:
            conn.execute(
                sqlalchemy.text(f'DROP SCHEMA IF EXISTS {_PG_SCHEMA} CASCADE'))
            conn.execute(sqlalchemy.text(f'CREATE SCHEMA {_PG_SCHEMA}'))
        admin.dispose()
        url = pg_url.update_query_dict(
            {'options': f'-csearch_path={_PG_SCHEMA}'})
    migration_utils.safe_alembic_upgrade(
        sqlalchemy.create_engine(url),
        migration_utils.GLOBAL_USER_STATE_DB_NAME,
        migration_utils.GLOBAL_USER_STATE_VERSION)
    engine = sqlalchemy.create_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def service(engine, monkeypatch):
    """A PermissionService over `engine`, built as an API-server process does.
    """
    monkeypatch.setattr(permission.global_user_state, 'initialize_and_get_db',
                        lambda: engine)
    monkeypatch.setattr(permission, '_policy_lock', contextlib.nullcontext)
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    monkeypatch.setattr(permission.rbac,
                        'get_default_role',
                        lambda authenticated=True: 'user')
    service = permission.PermissionService()
    service._lazy_initialize()
    return service


def _is_policy_write(statement):
    return (statement.lstrip().upper().startswith(
        ('INSERT', 'DELETE', 'UPDATE')) and 'casbin_rule' in statement)


@contextlib.contextmanager
def _policy_commits(engine):
    """Counts committed transactions that wrote to casbin_rule."""
    counts = {'commits': 0}

    def _after(conn, cursor, statement, *args):  # pylint: disable=unused-argument
        if _is_policy_write(statement):
            conn.info['wrote_policy'] = True

    def _commit(conn):
        if conn.info.pop('wrote_policy', False):
            counts['commits'] += 1

    def _rollback(conn):
        conn.info.pop('wrote_policy', None)

    events = (('after_cursor_execute', _after), ('commit', _commit),
              ('rollback', _rollback))
    for name, fn in events:
        sqlalchemy.event.listen(engine, name, fn)
    try:
        yield counts
    finally:
        for name, fn in events:
            sqlalchemy.event.remove(engine, name, fn)


@contextlib.contextmanager
def _seen_by_reader(engine, query):
    """What another connection reads after each policy write statement."""
    reader = sqlalchemy.create_engine(engine.url)
    seen = []

    def _after(conn, cursor, statement, *args):  # pylint: disable=unused-argument
        if _is_policy_write(statement):
            with reader.connect() as reader_conn:
                seen.append({tuple(row) for row in reader_conn.execute(query)})

    sqlalchemy.event.listen(engine, 'after_cursor_execute', _after)
    try:
        yield seen
    finally:
        sqlalchemy.event.remove(engine, 'after_cursor_execute', _after)
        reader.dispose()


def _rows(engine, ptype, where=''):
    width = 2 if ptype == 'g' else 3
    fields = ', '.join(f'v{i}' for i in range(width))
    with engine.connect() as conn:
        return {
            tuple(row) for row in conn.execute(
                sqlalchemy.text(f'SELECT {fields} FROM casbin_rule '
                                f'WHERE ptype = \'{ptype}\' {where}'))
        }


def _insert(engine, ptype, *rules):
    """A write by something other than PermissionService."""
    with engine.begin() as conn:
        for rule in rules:
            fields = ', '.join(f'v{i}' for i in range(len(rule)))
            values = ', '.join(f'\'{v}\'' for v in rule)
            conn.execute(
                sqlalchemy.text(f'INSERT INTO casbin_rule (ptype, {fields}) '
                                f'VALUES (\'{ptype}\', {values})'))


def _members(engine, workspace_name):
    return {
        user for user, _, _ in _rows(
            engine, 'p', f'AND v1 = \'{workspace_name}\' AND v2 = \'*\'')
    }


_MEMBERS_OF_WS = sqlalchemy.text(
    'SELECT v0 FROM casbin_rule WHERE ptype = \'p\' AND v1 = \'ws\' '
    'AND v2 = \'*\'')
_ALICE_ROLES = sqlalchemy.text(
    'SELECT v1 FROM casbin_rule WHERE ptype = \'g\' AND v0 = \'alice\'')


def test_member_update_commits_once_and_keeps_staying_members(service, engine):
    service.update_workspace_policy('ws', ['alice', 'bob'])

    with _policy_commits(engine) as counts, \
            _seen_by_reader(engine, _MEMBERS_OF_WS) as seen:
        service.update_workspace_policy('ws', ['bob', 'carol'])

    # Before the commit another connection still sees the old members.
    assert seen and all(members == {('alice',), ('bob',)} for members in seen)
    assert counts['commits'] == 1
    assert _members(engine, 'ws') == {'bob', 'carol'}
    assert service.enforcer.enforce('carol', 'ws', '*')
    assert not service.enforcer.enforce('alice', 'ws', '*')


def test_unchanged_members_write_nothing(service, engine):
    service.update_workspace_policy('ws', ['alice', 'bob'])

    with _policy_commits(engine) as counts:
        service.update_workspace_policy('ws', ['bob', 'alice'])

    assert counts['commits'] == 0


def test_member_sync_leaves_other_rows_alone(service, engine):
    _insert(engine, 'p', ('user', '/workspaces/ws', 'POST'),
            ('alice', 'other', '*'))
    service.sync_workspace_members({'ws': ['bob']})
    assert _rows(engine, 'p') == {('user', '/workspaces/ws', 'POST'),
                                  ('alice', 'other', '*'), ('bob', 'ws', '*')}


def test_full_sync_removes_members_of_unconfigured_workspaces(service, engine):
    _insert(engine, 'p', ('alice', 'gone', '*'), ('*', 'gone', '*'),
            ('user', '/admin/*', '*'), ('carol', 'unresolved', '*'))
    service.sync_workspace_members({'ws': ['bob']},
                                   all_workspaces=['ws', 'unresolved'])
    # A role's blocklist rule and an unresolved configured workspace stay.
    assert _rows(engine, 'p') == {('bob', 'ws', '*'), ('user', '/admin/*', '*'),
                                  ('carol', 'unresolved', '*')}


def test_role_change_commits_once_and_never_leaves_no_role(service, engine):
    service.update_role('alice', 'user')

    with _policy_commits(engine) as counts, \
            _seen_by_reader(engine, _ALICE_ROLES) as seen:
        service.update_role('alice', 'admin')

    assert seen and all(roles == {('user',)} for roles in seen)
    assert counts['commits'] == 1
    assert _rows(engine, 'g', 'AND v0 = \'alice\'') == {('alice', 'admin')}
    assert service.get_user_roles('alice') == ['admin']


def test_role_change_drops_every_extra_role(service, engine):
    _insert(engine, 'g', ('alice', 'admin'), ('alice', 'user'),
            ('alice', 'user'))
    service.update_role('alice', 'viewer')
    assert service.get_user_roles('alice') == ['viewer']


def test_batch_role_update_commits_once(service, engine):
    users = [f'u{i}' for i in range(50)]
    service.update_roles({user: 'user' for user in users})

    with _policy_commits(engine) as counts:
        service.update_roles({user: 'viewer' for user in users})

    assert counts['commits'] == 1
    assert _rows(engine, 'g') == {(user, 'viewer') for user in users}


def test_add_workspace_policy_adds_only_missing_members(service, engine):
    service.add_workspace_policy('ws', ['alice'])
    with _policy_commits(engine) as counts:
        service.add_workspace_policy('ws', ['alice', 'bob', 'bob'])
    assert counts['commits'] == 1
    assert _rows(engine, 'p') == {('alice', 'ws', '*'), ('bob', 'ws', '*')}


def test_writes_land_in_the_enforcers_own_database(tmp_path, monkeypatch):
    # An enforcer set up outside `_lazy_initialize`, on its own database.
    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/casbin.db')
    service = permission.PermissionService()
    service.enforcer = casbin.SyncedEnforcer(
        os.path.join(os.path.dirname(permission.__file__), 'model.conf'),
        sqlalchemy_adapter.Adapter(engine))
    monkeypatch.setattr(permission.global_user_state, 'initialize_and_get_db',
                        mock.Mock(side_effect=AssertionError('wrong database')))
    monkeypatch.setattr(permission, '_policy_lock', contextlib.nullcontext)

    service.update_role('alice', 'user')
    service.update_workspace_policy('ws', ['alice'])

    assert service.get_user_roles('alice') == ['user']
    assert service.enforcer.enforce('alice', 'ws', '*')
    assert _members(engine, 'ws') == {'alice'}


def test_a_failed_reload_after_a_write_keeps_the_write(service, engine,
                                                       monkeypatch):
    service.update_workspace_policy('ws', ['alice'])
    monkeypatch.setattr(service, '_load_policy_no_lock',
                        mock.Mock(side_effect=RuntimeError('reload failed')))

    service.update_workspace_policy('ws', ['bob'])

    assert _members(engine, 'ws') == {'bob'}


def test_member_check_sees_a_write_made_elsewhere(service, engine, monkeypatch):
    # Another process, an older replica or manual SQL: nothing in this
    # process is told about the write.
    monkeypatch.setenv('IS_SKYPILOT_SERVER', '1')
    assert not service.check_workspace_permission('alice', 'ws')

    _insert(engine, 'p', ('alice', 'ws', '*'))
    assert service.check_workspace_permission('alice', 'ws')

    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.text('DELETE FROM casbin_rule WHERE v0 = \'alice\''))
    assert not service.check_workspace_permission('alice', 'ws')


def test_new_user_resync_adds_the_missing_grant(service, engine, monkeypatch):
    service.add_workspace_policy('ws-a', ['alice'])
    workspaces = {
        name: {
            'private': True,
            'allowed_users': ['alice']
        } for name in ('ws-a', 'ws-b')
    }
    monkeypatch.setenv('IS_SKYPILOT_SERVER', '1')
    monkeypatch.setattr(skypilot_config, 'get_nested',
                        lambda *a, **k: copy.deepcopy(workspaces))
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(skypilot_config, 'get_skypilot_config_lock',
                        lambda *a, **k: contextlib.nullcontext())
    resolver = mock.Mock()
    resolver.entries_for.return_value = ['alice']
    with mock.patch('sky.users.resolver.UserResolver', return_value=resolver):
        service.resync_workspace_policies_for_new_user('alice')
    assert _rows(engine, 'p') == {('alice', 'ws-a', '*'),
                                  ('alice', 'ws-b', '*')}


def test_new_users_resync_grants_a_batch_under_one_lock(service, engine,
                                                        monkeypatch):
    # Each user already holds one grant, so a lookup keyed on one user misses;
    # ws-a is partly granted, so skipping a workspace with any grant misses.
    service.add_workspace_policy('ws-a', ['alice'])
    service.add_workspace_policy('ws-c', ['bob'])
    workspaces = {
        'ws-a': {
            'private': True,
            'allowed_users': ['alice', 'bob-name']
        },
        'ws-b': {
            'private': True,
            'allowed_users': ['alice']
        },
        'ws-c': {
            'private': True,
            'allowed_users': ['bob-name']
        },
        'ws-open': {
            'allowed_users': ['carol']
        },
    }
    config_locks = []
    monkeypatch.setenv('IS_SKYPILOT_SERVER', '1')
    monkeypatch.setattr(skypilot_config, 'get_nested',
                        lambda *a, **k: copy.deepcopy(workspaces))
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(
        skypilot_config, 'get_skypilot_config_lock',
        lambda *a, **k: config_locks.append(1) or contextlib.nullcontext())
    resolver = mock.Mock()
    resolver.entries_for.side_effect = {
        'alice': ['alice'],
        'bob': ['bob', 'bob-name'],
        'carol': ['carol'],
    }.get
    with mock.patch('sky.users.resolver.UserResolver',
                    return_value=resolver), _policy_commits(engine) as counts:
        service.resync_workspace_policies_for_new_users(
            ['alice', 'bob', 'carol', 'alice'])
    assert config_locks == [1]
    assert counts['commits'] == 1
    with engine.connect() as conn:
        rows = conn.execute(
            sqlalchemy.text('SELECT v0, v1, v2 FROM casbin_rule '
                            'WHERE ptype = \'p\'')).fetchall()
    # A list, not a set: an existing or repeated grant must not be re-inserted.
    assert sorted(tuple(r) for r in rows) == [('alice', 'ws-a', '*'),
                                              ('alice', 'ws-b', '*'),
                                              ('bob', 'ws-a', '*'),
                                              ('bob', 'ws-c', '*')]


def test_new_user_resync_ignores_a_username_that_is_another_users_id(
        service, engine, monkeypatch):
    # 'c0ffee00' is alice's id; bob's username happens to equal it.
    workspaces = {'ws-a': {'private': True, 'allowed_users': ['c0ffee00']}}
    monkeypatch.setenv('IS_SKYPILOT_SERVER', '1')
    monkeypatch.setattr(skypilot_config, 'get_nested',
                        lambda *a, **k: copy.deepcopy(workspaces))
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(skypilot_config, 'get_skypilot_config_lock',
                        lambda *a, **k: contextlib.nullcontext())
    users = [
        models.User(id='c0ffee00', name='alice'),
        models.User(id='b0b0b0b0', name='c0ffee00')
    ]
    with mock.patch('sky.users.resolver.UserResolver',
                    return_value=resolver_lib.UserResolver(users, [])):
        service.resync_workspace_policies_for_new_users(
            ['c0ffee00', 'b0b0b0b0'])
    assert _rows(engine, 'p') == {('c0ffee00', 'ws-a', '*')}


def _startup_patches(monkeypatch, service, rules_complete):
    monkeypatch.setattr(
        permission.rbac, 'get_role_permissions', lambda **_: {
            'user': {
                'permissions': {
                    'blocklist': [{
                        'path': '/a',
                        'method': 'POST'
                    }, {
                        'path': '/b',
                        'method': 'POST'
                    }]
                }
            }
        })
    monkeypatch.setattr(permission.rbac, 'get_workspace_policy_permissions',
                        lambda: {'default': ['*']})
    monkeypatch.setattr(service, '_get_plugin_rbac_rules', lambda: {})
    monkeypatch.setattr(service, '_plugin_rbac_rules_complete',
                        lambda: rules_complete)
    monkeypatch.setattr(permission.global_user_state, 'add_or_update_user',
                        mock.Mock())
    monkeypatch.setattr(permission.global_user_state, 'get_all_users',
                        lambda: [models.User(id='bob', name='bob')])


def test_startup_sync_commits_once_and_matches_expected(service, engine,
                                                        monkeypatch):
    _startup_patches(monkeypatch, service, rules_complete=True)
    _insert(engine, 'p', ('user', '/a', 'POST'), ('user', '/old', 'POST'),
            ('alice', 'gone', '*'))

    with _policy_commits(engine) as counts:
        service._maybe_initialize_policies()

    assert counts['commits'] == 1
    assert _rows(engine, 'p') == {('user', '/a', 'POST'),
                                  ('user', '/b', 'POST'), ('*', 'default', '*')}
    roles = dict(_rows(engine, 'g'))
    assert roles['bob'] == 'user'
    for user_id, role in permission._system_user_roles().items():
        assert roles[user_id] == role


@pytest.mark.parametrize('rules_complete', [True, False])
def test_startup_keeps_role_rules_when_plugin_rules_failed(
        service, engine, monkeypatch, rules_complete):
    _startup_patches(monkeypatch, service, rules_complete)
    plugin_rule = ('user', '/plugins/api/thing', 'POST')
    _insert(engine, 'p', plugin_rule, ('alice', 'gone', '*'))

    service._maybe_initialize_policies()

    rows = _rows(engine, 'p')
    # Without every plugin's rules, a missing rule may be one of theirs.
    assert (plugin_rule in rows) is not rules_complete
    assert ('alice', 'gone', '*') not in rows


def test_startup_restores_the_server_rows_name(service, engine, monkeypatch):
    """A same-host CLI request renames the SERVER_ID row to the local user;
    startup must write the server's own name back, not refuse it."""
    real_upsert = global_user_state.add_or_update_user
    _startup_patches(monkeypatch, service, rules_complete=True)
    monkeypatch.setattr(global_user_state, 'add_or_update_user', real_upsert)
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    users = global_user_state.user_table
    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.insert(users).values(id=common.SERVER_ID,
                                            name='localuser'))

    service._maybe_initialize_policies()

    assert global_user_state.get_user(common.SERVER_ID).name == common.SERVER_ID


def _seed_user(engine, monkeypatch, name, user_type):
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.insert(global_user_state.user_table).values(
                id='abcd1234', name=name, password='pw', type=user_type))


@pytest.mark.parametrize('return_user', [False, True])
def test_upsert_refuses_rebind(engine, monkeypatch, return_user):
    """Both dialects' write statements refuse a colliding name."""
    _seed_user(engine, monkeypatch, 'alice', 'basic')

    with pytest.raises(exceptions.UserIdConflictError):
        global_user_state.add_or_update_user(models.User(id='abcd1234',
                                                         name='mallory',
                                                         user_type='sso'),
                                             return_user=return_user)

    row = global_user_state.get_user('abcd1234')
    assert (row.name, row.password, row.user_type) == ('alice', 'pw', 'basic')


@pytest.mark.parametrize('stored_type', ['sso', None, 'system'])
@pytest.mark.parametrize('incoming_type', [None, 'system'])
@pytest.mark.parametrize('return_user', [False, True])
def test_unauthenticated_rename_spares_logged_in_rows(engine, monkeypatch,
                                                      stored_type,
                                                      incoming_type,
                                                      return_user):
    """`sky api login` saves the server-assigned id, so a credential-less
    loopback request can carry a logged-in user's id: it must not rename
    that row, or the user's next login is refused. The server's own (SYSTEM)
    rows rename any row. Covers both the read-first path and the statement,
    so the two copies of the rule must agree."""
    _seed_user(engine, monkeypatch, 'alice@example.com', stored_type)

    result = global_user_state.add_or_update_user(models.User(
        id='abcd1234', name='osuser', user_type=incoming_type),
                                                  return_user=return_user,
                                                  allow_rename=True)

    renamed = incoming_type == 'system' or stored_type != 'sso'
    name = 'osuser' if renamed else 'alice@example.com'
    if return_user:
        assert result[0] is False
        assert result[1].name == name
    else:
        assert result is False
    row = global_user_state.get_user('abcd1234')
    assert (row.name, row.user_type) == (name, (incoming_type or stored_type)
                                         if renamed else stored_type)
    if not renamed:
        # The owner's next login still matches its row.
        assert global_user_state.add_or_update_user(
            models.User(id='abcd1234',
                        name='alice@example.com',
                        user_type=stored_type)) is False


def _add_user_row(engine, user_id):
    users = global_user_state.user_table
    with engine.begin() as conn:
        conn.execute(sqlalchemy.insert(users).values(id=user_id, name=user_id))


def _user_row_exists(engine, user_id):
    users = global_user_state.user_table
    with engine.connect() as conn:
        return conn.execute(
            sqlalchemy.select(
                users.c.id).where(users.c.id == user_id)).first() is not None


def test_delete_user_keeps_the_record(service, engine):
    _add_user_row(engine, 'bob')
    service.update_role('bob', 'admin')
    service.delete_user('bob')
    assert _user_row_exists(engine, 'bob')
    assert _rows(engine, 'g', 'AND v0 = \'bob\'') == set()


_LEGACY_CACHE_WRITES = {
    'update_workspace_policy': lambda service: service.update_workspace_policy(
        'ws', ['bob']),
    'add_workspace_policy': lambda service: service.add_workspace_policy(
        'ws', ['bob']),
    'remove_workspace_policy': lambda service: service.remove_workspace_policy(
        'ws'),
    'update_role': lambda service: service.update_role('alice', 'admin'),
    'add_user_if_not_exists': lambda service: service.add_user_if_not_exists(
        'carol'),
    'delete_user': lambda service: service.delete_user('alice'),
    'delete_user_and_record': lambda service: service.delete_user_and_record(
        'alice'),
}


@pytest.mark.parametrize('write', sorted(_LEGACY_CACHE_WRITES))
@pytest.mark.parametrize('clear_fails', [False, True])
def test_every_policy_write_clears_older_servers_member_cache(
        service, engine, monkeypatch, write, clear_fails):
    """Older servers trust a cached member check for an hour; during a rolling
    update or after a rollback only this clear keeps them current. A failed
    clear must not fail the committed write."""
    _add_user_row(engine, 'alice')
    service.update_role('alice', 'user')
    service.add_workspace_policy('ws', ['alice'])
    versions = []

    def clear(prefix):
        versions.append((prefix, _rows(engine, 'g') | _rows(engine, 'p')))
        if clear_fails:
            raise RuntimeError('cache down')

    monkeypatch.setattr(permission.kv_cache, 'delete_cache_entries_by_prefix',
                        clear)
    before = _rows(engine, 'g') | _rows(engine, 'p')
    _LEGACY_CACHE_WRITES[write](service)
    after = _rows(engine, 'g') | _rows(engine, 'p')

    assert after != before
    # After the commit: the clear saw the written rows.
    assert versions and versions[-1] == ('perm:ws:', after)


def test_startup_clears_older_servers_member_cache_even_if_unchanged(
        service, monkeypatch):
    """A rollback right after this server starts must not find entries an
    older server cached before the upgrade."""
    _startup_patches(monkeypatch, service, rules_complete=True)
    service._maybe_initialize_policies()
    cleared = []
    monkeypatch.setattr(permission.kv_cache, 'delete_cache_entries_by_prefix',
                        cleared.append)
    service._maybe_initialize_policies()  # Nothing left to change.
    assert cleared == ['perm:ws:']


def test_legacy_member_cache_clear_drops_only_member_checks(
        service, monkeypatch, tmp_path):
    kv_engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/kv_cache.db')
    permission.kv_cache.create_table(kv_engine)
    monkeypatch.setattr(permission.kv_cache._db_manager, '_engine', kv_engine)
    expires = time.time() + 3600
    for key in ('perm:ws:ws:alice', 'perm:ws:other:bob', 'other:perm:ws:x'):
        permission.kv_cache.add_or_update_cache_entry(key, '1', expires)

    service.add_workspace_policy('ws', ['alice'])

    assert permission.kv_cache.get_cache_entry('perm:ws:ws:alice') is None
    assert permission.kv_cache.get_cache_entry('perm:ws:other:bob') is None
    assert permission.kv_cache.get_cache_entry('other:perm:ws:x') == '1'


def test_delete_user_and_record_is_one_transaction(service, engine):
    _add_user_row(engine, 'bob')
    service.update_role('bob', 'admin')
    service.add_workspace_policy('private', ['bob'])

    def _fail_policy_delete(conn, cursor, statement, *args):  # pylint: disable=unused-argument
        if statement.lstrip().upper().startswith('DELETE') and ('casbin_rule'
                                                                in statement):
            raise RuntimeError('policy delete failed')

    sqlalchemy.event.listen(engine, 'before_cursor_execute',
                            _fail_policy_delete)
    try:
        with pytest.raises(Exception, match='policy delete failed'):
            service.delete_user_and_record('bob')
    finally:
        sqlalchemy.event.remove(engine, 'before_cursor_execute',
                                _fail_policy_delete)
    assert _user_row_exists(engine, 'bob')
    assert _rows(engine, 'g', 'AND v0 = \'bob\'') == {('bob', 'admin')}

    service.delete_user_and_record('bob')
    assert not _user_row_exists(engine, 'bob')
    assert _rows(engine, 'g', 'AND v0 = \'bob\'') == set()
    assert _rows(engine, 'p', 'AND v0 = \'bob\'') == set()

    # A user recreated with the same id starts clean.
    service.add_user_if_not_exists('bob')
    assert service.get_user_roles('bob') == ['user']
    assert not service.enforcer.enforce('bob', 'private', '*')


def test_a_user_deleted_before_the_role_write_gets_no_role(service, engine):
    """The caller found both users; one is deleted before its write. A role
    left behind would be inherited by a user recreated under the same id."""
    for user_id in ('alice', 'bob'):
        _add_user_row(engine, user_id)
    service.update_roles({'alice': 'user', 'bob': 'user'})
    service.delete_user_and_record('bob')

    roles = {'alice': 'admin', 'bob': 'admin'}
    missing = service.update_roles(roles, existing_users_only=True)

    assert missing == ['bob']
    assert _rows(engine, 'g') == {('alice', 'admin')}


@pytest.mark.skipif(not hasattr(sqlite3.Connection, 'setlimit'),
                    reason='needs Python 3.11+')
def test_get_users_fits_old_sqlite_variable_limit(engine, monkeypatch):
    """The batch promotion path looks up every user before writing roles."""
    if engine.dialect.name != 'sqlite':
        pytest.skip('SQLite only')
    monkeypatch.setattr(global_user_state._db_manager, 'get_engine',
                        lambda: engine)
    users = [f'u{i:04d}' for i in range(1200)]
    with engine.begin() as conn:
        conn.execute(sqlalchemy.insert(global_user_state.user_table), [{
            'id': user,
            'name': user
        } for user in users])

    def _limit(dbapi_conn, *args):  # pylint: disable=unused-argument
        dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

    sqlalchemy.event.listen(engine, 'checkout', _limit)
    try:
        found = global_user_state.get_users(set(users) | {'ghost'})
    finally:
        sqlalchemy.event.remove(engine, 'checkout', _limit)
    assert sorted(found) == users


def test_update_role_reports_a_user_without_a_record(service, engine):
    _add_user_row(engine, 'alice')
    assert service.update_role('ghost', 'admin',
                               existing_user_only=True) is False
    assert service.update_role('alice', 'admin',
                               existing_user_only=True) is True
    assert _rows(engine, 'g') == {('alice', 'admin')}


def test_a_password_update_never_recreates_a_deleted_user(engine, monkeypatch):
    monkeypatch.setattr(global_user_state._db_manager, 'get_engine',
                        lambda: engine)
    _add_user_row(engine, 'alice')
    assert global_user_state.set_user_password('alice', 'new-hash')
    assert not global_user_state.set_user_password('bob', 'new-hash')
    assert not _user_row_exists(engine, 'bob')
    users = global_user_state.user_table
    with engine.connect() as conn:
        assert conn.execute(
            sqlalchemy.select(users.c.password).where(
                users.c.id == 'alice')).scalar() == 'new-hash'


@pytest.mark.skipif(not hasattr(sqlite3.Connection, 'setlimit'),
                    reason='needs Python 3.11+')
def test_a_large_role_write_fits_old_sqlite_variable_limit(service, engine):
    """SQLite before 3.32 allows 999 bound variables per statement."""
    if engine.dialect.name != 'sqlite':
        pytest.skip('SQLite only')
    users = [f'u{i:04d}' for i in range(1200)]
    with engine.begin() as conn:
        conn.execute(sqlalchemy.insert(global_user_state.user_table), [{
            'id': user,
            'name': user
        } for user in users])
    enforcer = service._ensure_enforcer()
    policy_engine = getattr(enforcer, '_e', enforcer).get_adapter()._engine

    def _limit(dbapi_conn, *args):  # pylint: disable=unused-argument
        dbapi_conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

    sqlalchemy.event.listen(policy_engine, 'checkout', _limit)
    try:
        with _policy_commits(policy_engine) as counts:
            missing = service.update_roles({user: 'viewer' for user in users},
                                           existing_users_only=True)
    finally:
        sqlalchemy.event.remove(policy_engine, 'checkout', _limit)

    assert missing == []
    assert counts['commits'] == 1
    assert _rows(engine, 'g') == {(user, 'viewer') for user in users}


@pytest.fixture
def store(service, monkeypatch):
    """An in-memory config store behind the real config save path, with the
    real policy writes on `service`."""
    store = {'workspaces': {}}

    def get_nested(keys, default_value=None, **kwargs):
        del kwargs
        value = store
        for key in keys:
            if not isinstance(value, dict) or key not in value:
                return default_value
            value = value[key]
        return copy.deepcopy(value)

    def save(config):
        store.clear()
        store.update(copy.deepcopy(dict(config)))

    monkeypatch.setattr(skypilot_config, 'get_nested', get_nested)
    monkeypatch.setattr(skypilot_config, '_get_loaded_config', lambda: store)
    monkeypatch.setattr(skypilot_config, 'to_dict',
                        lambda: copy.deepcopy(store))
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    monkeypatch.setattr(skypilot_config, 'update_api_server_config_no_lock',
                        save)
    monkeypatch.setattr(skypilot_config, 'get_skypilot_config_lock',
                        lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(core.resource_checker,
                        'check_no_active_resources_for_workspaces',
                        lambda *a, **k: None)
    monkeypatch.setattr(core, '_validate_workspace_config_changes_with_lock',
                        lambda *a, **k: None)

    def get_workspace_users(config, resolver=None):
        del resolver
        users = config.get('allowed_users', [])
        if 'ambiguous' in users:
            raise ValueError('ambiguous matches several users')
        return users if config.get('private') else ['*']

    monkeypatch.setattr(core.workspaces_utils, 'get_workspace_users',
                        get_workspace_users)
    monkeypatch.setattr(core.user_resolver, 'UserResolver', mock.Mock)
    monkeypatch.setattr(core.permission, 'permission_service', service)
    return store


def _private(*users):
    return {'private': True, 'allowed_users': list(users)}


def test_retried_config_save_repairs_a_failed_policy_write(
        store, service, engine, monkeypatch):
    core.update_config({'workspaces': {'ws': _private('alice', 'bob')}})
    assert _members(engine, 'ws') == {'alice', 'bob'}

    new_config = {'workspaces': {'ws': _private('bob')}}
    sync = service.sync_workspace_members
    monkeypatch.setattr(service, 'sync_workspace_members',
                        mock.Mock(side_effect=RuntimeError('lock timeout')))
    with pytest.raises(RuntimeError):
        core.update_config(new_config)
    # The config was saved; its policy write was not.
    assert store['workspaces']['ws'] == _private('bob')
    assert _members(engine, 'ws') == {'alice', 'bob'}

    monkeypatch.setattr(service, 'sync_workspace_members', sync)
    core.update_config(copy.deepcopy(new_config))
    assert _members(engine, 'ws') == {'bob'}


def test_config_save_writes_every_workspace_in_one_transaction(
        store, engine, monkeypatch):
    core.update_config(
        {'workspaces': {f'ws{i}': _private('alice') for i in range(5)}})
    locks_taken = []

    @contextlib.contextmanager
    def _counting_lock():
        locks_taken.append(1)
        yield

    monkeypatch.setattr(permission, '_policy_lock', _counting_lock)
    new_workspaces = {f'ws{i}': _private('bob') for i in range(1, 6)}
    with _policy_commits(engine) as counts:
        core.update_config({'workspaces': new_workspaces})

    assert len(locks_taken) == 1
    assert counts['commits'] == 1
    assert _members(engine, 'ws0') == set()
    for name in new_workspaces:
        assert _members(engine, name) == {'bob'}
    assert _members(engine, 'default') == {'*'}


def test_unresolvable_untouched_workspace_keeps_its_members(store, engine):
    core.update_config({'workspaces': {'x': _private('alice')}})
    store['workspaces']['x'] = _private('ambiguous')

    core.update_config(
        {'workspaces': {
            'x': _private('ambiguous'),
            'y': _private('bob')
        }})

    assert _members(engine, 'x') == {'alice'}
    assert _members(engine, 'y') == {'bob'}


def test_unresolvable_changed_workspace_fails_before_saving(store, engine):
    core.update_config({'workspaces': {'x': _private('alice')}})

    with pytest.raises(ValueError, match='ambiguous'):
        core.update_config({'workspaces': {'x': _private('ambiguous')}})

    assert store['workspaces']['x'] == _private('alice')
    assert _members(engine, 'x') == {'alice'}


def test_retried_save_removes_members_of_a_deleted_workspace(
        store, service, engine, monkeypatch):
    core.update_config(
        {'workspaces': {
            'old': _private('alice'),
            'ws': _private('bob')
        }})
    new_config = {'workspaces': {'ws': _private('bob')}}
    sync = service.sync_workspace_members
    monkeypatch.setattr(service, 'sync_workspace_members',
                        mock.Mock(side_effect=RuntimeError('lock timeout')))
    with pytest.raises(RuntimeError):
        core.update_config(new_config)
    assert _members(engine, 'old') == {'alice'}

    monkeypatch.setattr(service, 'sync_workspace_members', sync)
    core.update_config(copy.deepcopy(new_config))
    assert _members(engine, 'old') == set()
    assert _members(engine, 'ws') == {'bob'}


class _Clock:
    """A `time` stand-in whose monotonic clock moves only when told to."""

    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now


def _seed_waits(monkeypatch, reload_takes, lock_timeout):
    """Run a seed on mocks; return the wait each lock step was handed."""
    clock = _Clock()
    monkeypatch.setattr(permission, 'time', clock)
    waits = {}

    def reload(timeout=None):
        waits['reload'] = timeout
        clock.now += reload_takes

    def add(*args, lock_timeout=None, existing_user_only=False):
        del args, existing_user_only
        waits['role'] = lock_timeout
        clock.now += 1
        return True

    def resync(user_id, lock_timeout=None):
        del user_id
        waits['resync'] = lock_timeout

    fake_service = mock.Mock(add_user_if_not_exists=add,
                             resync_workspace_policies_for_new_user=resync)
    monkeypatch.setattr(permission, 'permission_service', fake_service)
    monkeypatch.setattr(skypilot_config, 'safe_reload_config', reload)
    permission.seed_new_user_role('alice',
                                  role='user',
                                  lock_timeout=lock_timeout)
    return waits


def test_seed_deadline_is_shared_by_its_lock_waits(monkeypatch):
    assert _seed_waits(monkeypatch, reload_takes=3, lock_timeout=5) == {
        'reload': 5.0,
        'role': 2.0,
        'resync': 1.0,
    }


def test_long_seed_budget_never_waits_past_the_default(monkeypatch):
    assert _seed_waits(monkeypatch, reload_takes=0, lock_timeout=60) == {
        'reload': 20.0,
        'role': 20.0,
        'resync': 19.0,
    }


def test_spent_seed_deadline_still_tries_each_lock_once(monkeypatch):
    # 0 is one attempt; None would mean each callee's own (20 s) wait.
    assert _seed_waits(monkeypatch, reload_takes=10, lock_timeout=5) == {
        'reload': 5.0,
        'role': 0.0,
        'resync': 0.0,
    }


def test_seed_without_deadline_keeps_each_default_wait(monkeypatch):
    assert _seed_waits(monkeypatch, reload_takes=10, lock_timeout=None) == {
        'reload': None,
        'role': None,
        'resync': None,
    }


@pytest.mark.parametrize('timeout,expected', [
    (None, permission.POLICY_UPDATE_LOCK_TIMEOUT_SECONDS),
    (0.0, 0.0),
    (2.5, 2.5),
    (60.0, permission.POLICY_UPDATE_LOCK_TIMEOUT_SECONDS),
])
def test_policy_lock_never_hands_none_to_get_lock(monkeypatch, timeout,
                                                  expected):
    # None reaches `get_lock` as "wait forever".
    seen = []

    def get_lock(lock_id, wait, **kwargs):
        del lock_id, kwargs
        seen.append(wait)
        return contextlib.nullcontext()

    monkeypatch.setattr(locks, 'get_lock', get_lock)
    with _REAL_POLICY_LOCK(timeout):
        pass
    assert seen == [expected]


def test_policy_lock_timeout_is_a_typed_runtime_error(monkeypatch):

    @contextlib.contextmanager
    def get_lock(*args, **kwargs):
        del args, kwargs
        raise locks.LockTimeout('held')
        yield  # pylint: disable=unreachable

    monkeypatch.setattr(locks, 'get_lock', get_lock)
    with pytest.raises(exceptions.PolicyLockTimeoutError) as e:
        with _REAL_POLICY_LOCK(1):
            pass
    # Existing `except RuntimeError` callers must keep catching it.
    assert isinstance(e.value, RuntimeError)
    assert not isinstance(e.value, locks.LockTimeout)
    assert 'casbin policy lock' in str(e.value)


@pytest.mark.parametrize('lock_timeout', [None, 5])
def test_new_user_resync_bounds_both_lock_waits(service, monkeypatch,
                                                lock_timeout):
    monkeypatch.setenv('IS_SKYPILOT_SERVER', '1')
    monkeypatch.setattr(
        skypilot_config, 'get_nested',
        lambda *a, **k: {'ws-a': {
            'private': True,
            'allowed_users': ['alice']
        }})
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)
    waits = {}

    def config_lock(wait, **kwargs):
        del kwargs
        waits['config'] = wait
        return contextlib.nullcontext()

    def policy_lock(wait=None):
        waits['policy'] = wait
        return contextlib.nullcontext()

    monkeypatch.setattr(skypilot_config, 'get_skypilot_config_lock',
                        config_lock)
    monkeypatch.setattr(permission, '_policy_lock', policy_lock)
    resolver = mock.Mock()
    resolver.entries_for.return_value = ['alice']
    with mock.patch('sky.users.resolver.UserResolver', return_value=resolver):
        service.resync_workspace_policies_for_new_user(
            'alice', lock_timeout=lock_timeout)
    if lock_timeout is None:
        # The config lock goes straight to `get_lock`: never None.
        assert waits == {
            'config': permission.POLICY_UPDATE_LOCK_TIMEOUT_SECONDS,
            'policy': None,
        }
    else:
        assert 0 < waits['config'] <= lock_timeout
        assert 0 <= waits['policy'] <= waits['config']


@contextlib.contextmanager
def _policy_lock_held_elsewhere(monkeypatch, tmp_path):
    """Hold the real policy lock from another thread for the block."""
    # The PG arm's engine is not the one PostgresLock would connect through.
    monkeypatch.setattr(locks, '_detect_lock_type', lambda: 'filelock')
    monkeypatch.setattr(locks, 'SKY_LOCKS_DIR', str(tmp_path))
    monkeypatch.setattr(permission, '_policy_lock', _REAL_POLICY_LOCK)
    held, release = threading.Event(), threading.Event()

    def holder():
        with locks.get_lock(permission.POLICY_UPDATE_LOCK_ID, timeout=5):
            held.set()
            release.wait(30)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    try:
        yield release
    finally:
        release.set()
        thread.join(10)


def test_seed_gives_up_on_a_held_lock_within_its_deadline(
        service, engine, monkeypatch, tmp_path):
    monkeypatch.setattr(permission, 'permission_service', service)
    monkeypatch.setattr(skypilot_config,
                        'safe_reload_config',
                        lambda timeout=None: None)
    _add_user_row(engine, 'alice')
    with _policy_lock_held_elsewhere(monkeypatch, tmp_path):
        start = time.monotonic()
        with pytest.raises(exceptions.PolicyLockTimeoutError):
            permission.seed_new_user_role('alice',
                                          role='user',
                                          lock_timeout=0.5)
        assert time.monotonic() - start < 3
    assert _rows(engine, 'g') == set()


def test_update_role_gives_up_on_a_held_lock_within_its_timeout(
        service, engine, monkeypatch, tmp_path):
    with _policy_lock_held_elsewhere(monkeypatch, tmp_path):
        start = time.monotonic()
        with pytest.raises(exceptions.PolicyLockTimeoutError):
            service.update_role('alice', 'admin', lock_timeout=0.5)
        assert time.monotonic() - start < 3
    assert _rows(engine, 'g') == set()


@pytest.mark.parametrize('row_deleted', [True, False])
def test_repair_skips_a_user_deleted_while_it_waited_for_the_lock(
        service, engine, monkeypatch, tmp_path, row_deleted):
    """The user is deleted while the repair waits on the policy lock."""
    monkeypatch.setattr(permission, 'permission_service', service)
    monkeypatch.setattr(skypilot_config,
                        'safe_reload_config',
                        lambda timeout=None: None)
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    _add_user_row(engine, 'alice')
    with _policy_lock_held_elsewhere(monkeypatch, tmp_path) as release:
        waiting = threading.Event()

        def policy_lock(timeout=None):
            waiting.set()
            return _REAL_POLICY_LOCK(timeout)

        monkeypatch.setattr(permission, '_policy_lock', policy_lock)
        repair = threading.Thread(target=permission.seed_new_user_role,
                                  args=('alice',),
                                  kwargs={
                                      'role': 'user',
                                      'existing_user_only': True
                                  })
        repair.start()
        # Past any check made before the lock, so the delete lands while
        # the repair waits.
        assert waiting.wait(5)
        if row_deleted:
            global_user_state.delete_user('alice')
        release.set()
        repair.join(30)
    assert not repair.is_alive()
    # The kept-row arm shows this test can see the write it rules out.
    assert _rows(engine, 'g') == (set() if row_deleted else {('alice', 'user')})
    # A skipped seed must not tell the loop-side guard the user has a role.
    assert service.probably_has_role('alice') is not row_deleted


def test_role_repair_asks_for_an_existing_user(monkeypatch):
    seed = mock.Mock()
    monkeypatch.setattr(permission, 'seed_new_user_role', seed)
    service = permission.PermissionService()
    monkeypatch.setattr(service, 'role_seed_missing', lambda user_id: True)
    service._run_role_repair('alice')
    seed.assert_called_once_with('alice',
                                 bootstrap_admin=False,
                                 existing_user_only=True)


@pytest.fixture
def repairs(service, monkeypatch):
    """`service` as the module singleton; returns a wait for its repairs.

    Bootstrap mode: no `rbac.default_role`, and admin counts as held by a human
    once anyone has it. Every user exists and logs in.
    """
    monkeypatch.setattr(permission, 'permission_service', service)
    monkeypatch.setattr(skypilot_config,
                        'safe_reload_config',
                        lambda timeout=None: None)
    monkeypatch.setattr(permission.global_user_state, 'get_user',
                        lambda user_id: mock.Mock(user_type='sso'))
    monkeypatch.setattr(permission.rbac, 'configured_default_role',
                        lambda: None)
    monkeypatch.setattr(
        service, '_human_admin_exists_no_lock',
        lambda: bool(service._ensure_enforcer().get_users_for_role('admin')))
    monkeypatch.setattr(service, 'role_seed_missing',
                        lambda user_id: not service.get_user_roles(user_id))
    return service._repair_queue.join


def test_a_timed_out_first_login_keeps_its_admin_bootstrap(
        service, repairs, monkeypatch):
    monkeypatch.setattr(service, 'resync_workspace_policies_for_new_user',
                        lambda *a, **k: None)
    # alice's first-login seed timed out; the login queued it.
    service.queue_role_repair('alice', bootstrap_admin=True)
    repairs()
    # bob logs in next.
    permission.seed_new_user_role('bob', bootstrap_admin=True)
    assert service.get_user_roles('alice') == ['admin']
    assert service.get_user_roles('bob') == ['user']


def test_a_grant_a_bounded_seed_ran_out_of_time_for_is_queued(
        service, repairs, monkeypatch):
    resync = mock.Mock(
        side_effect=[exceptions.PolicyLockTimeoutError('busy'), None])
    monkeypatch.setattr(service, 'resync_workspace_policies_for_new_user',
                        resync)
    # A plain repair of carol (another request's) just took her permit.
    assert service.claim_role_seed_attempt('carol')
    permission.seed_new_user_role('carol', lock_timeout=5)
    assert service.get_user_roles('carol') == ['user']
    repairs()
    # The repair keeps the role and finishes the grant with default waits.
    assert resync.call_args_list == [
        mock.call('carol', lock_timeout=mock.ANY),
        mock.call('carol'),
    ]
    assert service.get_user_roles('carol') == ['user']


def test_an_unbounded_seed_does_not_queue_its_failed_grant(
        service, repairs, monkeypatch):
    # The repair itself seeds unbounded; queueing here would loop.
    resync = mock.Mock(side_effect=exceptions.PolicyLockTimeoutError('busy'))
    monkeypatch.setattr(service, 'resync_workspace_policies_for_new_user',
                        resync)
    permission.seed_new_user_role('carol')
    repairs()
    assert resync.call_count == 1


def test_a_bootstrap_outlives_a_repair_that_failed(service, repairs,
                                                   monkeypatch):
    monkeypatch.setattr(service, 'resync_workspace_policies_for_new_user',
                        lambda *a, **k: None)
    real_seed = permission.seed_new_user_role
    # The repair's own seed times out under the same contention.
    monkeypatch.setattr(
        permission, 'seed_new_user_role',
        mock.Mock(side_effect=exceptions.PolicyLockTimeoutError('busy')))
    service.queue_role_repair('alice', bootstrap_admin=True)
    repairs()
    assert service.get_user_roles('alice') == []
    monkeypatch.setattr(permission, 'seed_new_user_role', real_seed)
    # The gate denies her next request and queues a plain repair.
    service.queue_role_repair('alice')
    repairs()
    assert service.get_user_roles('alice') == ['admin']


def test_a_bootstrap_joins_a_repair_already_queued(service, repairs,
                                                   monkeypatch):
    monkeypatch.setattr(service, 'resync_workspace_policies_for_new_user',
                        lambda *a, **k: None)
    # Another of alice's requests was denied first.
    service.queue_role_repair('alice')
    service.queue_role_repair('alice', bootstrap_admin=True)
    repairs()
    assert service.get_user_roles('alice') == ['admin']


def test_a_grant_asked_for_during_its_repair_gets_a_run(service, repairs,
                                                        monkeypatch):
    resync = mock.Mock()
    monkeypatch.setattr(service, 'resync_workspace_policies_for_new_user',
                        resync)
    service.add_user_if_not_exists('carol', 'user')
    running, release = threading.Event(), threading.Event()
    role_seed_missing = service.role_seed_missing

    def blocking_check(user_id):
        running.set()
        assert release.wait(10)
        return role_seed_missing(user_id)

    monkeypatch.setattr(service, 'role_seed_missing', blocking_check)
    service.queue_role_repair('carol', resync_grants=True)
    assert running.wait(10)
    # carol's bounded seed skips the grant while her first repair runs.
    service.queue_role_repair('carol', resync_grants=True)
    release.set()
    service._repair_queue.join()
    assert resync.call_count == 2


def test_a_role_that_lands_elsewhere_drops_the_bootstrap(
        service, repairs, monkeypatch):
    # alice's repair failed, then her login's own seed finished late.
    monkeypatch.setattr(
        permission, 'seed_new_user_role',
        mock.Mock(side_effect=exceptions.PolicyLockTimeoutError('busy')))
    service.queue_role_repair('alice', bootstrap_admin=True)
    repairs()
    assert 'alice' in service._repair_bootstrap
    service.remember_role_seen('alice')
    assert 'alice' not in service._repair_bootstrap


def test_a_grant_repair_does_not_spin_on_a_stubbed_body(service, repairs,
                                                        monkeypatch):
    monkeypatch.setattr(service, '_run_role_repair', mock.Mock())
    service.queue_role_repair('carol', resync_grants=True)
    done = threading.Thread(target=repairs, daemon=True)
    done.start()
    done.join(5)
    assert not done.is_alive()
    assert service._run_role_repair.call_count == 1
