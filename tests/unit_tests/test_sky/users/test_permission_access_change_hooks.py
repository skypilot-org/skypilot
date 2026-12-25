"""Observers registered on the access-change hooks see role and workspace
membership writes after they commit, with the before and after values.
"""
# pylint: disable=protected-access,redefined-outer-name
import contextlib

import pytest
import sqlalchemy

from sky import global_user_state
from sky import models
from sky.server import plugin_hooks
from sky.users import permission
from sky.utils.db import migration_utils


@pytest.fixture
def engine(tmp_path):
    url = f'sqlite:///{tmp_path}/state.db'
    migration_utils.safe_alembic_upgrade(
        sqlalchemy.create_engine(url),
        migration_utils.GLOBAL_USER_STATE_DB_NAME,
        migration_utils.GLOBAL_USER_STATE_VERSION)
    engine = sqlalchemy.create_engine(url)
    yield engine
    engine.dispose()


@pytest.fixture
def service(engine, monkeypatch):
    monkeypatch.setattr(permission.global_user_state, 'initialize_and_get_db',
                        lambda: engine)
    monkeypatch.setattr(global_user_state._db_manager, 'get_engine',
                        lambda: engine)
    monkeypatch.setattr(permission, '_policy_lock', contextlib.nullcontext)
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    monkeypatch.setattr(permission.rbac,
                        'get_default_role',
                        lambda authenticated=True: 'user')
    service = permission.PermissionService()
    service._lazy_initialize()
    return service


@pytest.fixture
def events(monkeypatch):
    seen = []

    def hook(changes, context):
        seen.append((changes, context))

    monkeypatch.setattr(plugin_hooks, '_ACCESS_CHANGE_HOOKS', {'test': hook})
    return seen


def _summary(events):
    """(subject_id, kind, before, after, workspace, success, error) tuples."""
    out = []
    for changes, context in events:
        for change in changes:
            out.append(
                (change.subject_id, change.kind, change.before, change.after,
                 change.workspace, context.success, context.error))
    return out


def test_single_role_update_events(service, events):
    service.update_role('alice', 'user')
    assert _summary(events) == [
        ('alice', 'role', [], ['user'], None, True, None),
    ]
    events.clear()

    service.update_role('alice', 'admin')
    assert _summary(events) == [
        ('alice', 'role', ['user'], ['admin'], None, True, None),
    ]


def test_role_update_noop_fires_no_event(service, events):
    service.update_role('alice', 'user')
    events.clear()
    service.update_role('alice', 'user')
    assert events == []


def test_batch_role_update_and_missing_ids(service, events):
    for user_id in ('u2', 'u3'):
        global_user_state.add_or_update_user(
            models.User(id=user_id,
                        name=user_id,
                        user_type=models.UserType.BASIC.value))
    service.update_role('u2', 'user')
    service.update_role('u3', 'user')
    events.clear()

    missing = service.update_roles({
        'u2': 'viewer',
        'u3': 'viewer'
    },
                                   existing_users_only=True)
    assert missing == []
    changes, context = events[0]
    assert context.success
    by_subject = {change.subject_id: change for change in changes}
    assert sorted(by_subject) == ['u2', 'u3']
    assert by_subject['u2'].before == ['user']
    assert by_subject['u2'].after == ['viewer']
    events.clear()

    # A user that no longer exists is reported as a failure.
    missing = service.update_roles({
        'u2': 'admin',
        'ghost': 'admin'
    },
                                   existing_users_only=True)
    assert missing == ['ghost']
    assert _summary(events) == [
        ('u2', 'role', ['viewer'], ['admin'], None, True, None),
        ('ghost', 'role', [], ['admin'], None, False, 'user not found'),
    ]


def test_seed_role_event(service, events):
    service.add_user_if_not_exists('newbie', 'user')
    assert _summary(events) == [
        ('newbie', 'role', [], ['user'], None, True, None),
    ]
    events.clear()

    # Already holds a role: nothing written, nothing reported.
    service.add_user_if_not_exists('newbie', 'user')
    assert events == []


def test_delete_user_events(service, events):
    service.update_role('alice', 'admin')
    service.add_workspace_policy('private-ws', ['alice'])
    events.clear()

    service.delete_user('alice')
    summary = _summary(events)
    assert ('alice', 'role', ['admin'], [], None, True, None) in summary
    assert ('alice', 'workspace_member', ['member'], [], 'private-ws', True,
            None) in summary


def test_workspace_sync_events(service, events):
    service.sync_workspace_members({'ws': ['alice', 'bob']})
    summary = _summary(events)
    assert ('alice', 'workspace_member', [], ['member'], 'ws', True,
            None) in summary
    assert ('bob', 'workspace_member', [], ['member'], 'ws', True,
            None) in summary
    events.clear()

    # bob stays: only alice is removed; a no-op sync reports nothing.
    service.sync_workspace_members({'ws': ['bob']})
    assert _summary(events) == [
        ('alice', 'workspace_member', ['member'], [], 'ws', True, None),
    ]
    events.clear()
    service.sync_workspace_members({'ws': ['bob']})
    assert events == []


def test_add_and_remove_workspace_policy_events(service, events):
    service.add_workspace_policy('ws', ['alice', 'bob'])
    assert {entry[0] for entry in _summary(events)} == {'alice', 'bob'}
    events.clear()

    service.add_workspace_policy('ws', ['bob', 'carol'])
    assert _summary(events) == [
        ('carol', 'workspace_member', [], ['member'], 'ws', True, None),
    ]
    events.clear()

    service.remove_workspace_policy('ws')
    assert {entry[0] for entry in _summary(events)} == {'alice', 'bob', 'carol'}


def test_resync_workspace_policies_events(service, events, monkeypatch):
    monkeypatch.setenv(permission.constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')
    monkeypatch.setattr(permission.skypilot_config, 'get_skypilot_config_lock',
                        lambda *args, **kwargs: contextlib.nullcontext())
    monkeypatch.setattr(permission.skypilot_config, 'reload_config',
                        lambda: None)
    monkeypatch.setattr(permission.skypilot_config,
                        'get_nested',
                        lambda keys, default_value=None: {
                            'private-ws': {
                                'private': True,
                                'allowed_users': ['u-alice'],
                            },
                        })
    monkeypatch.setattr(
        global_user_state, 'get_all_users', lambda: [
            models.User(id='u-alice', name='alice@corp.com'),
        ])

    service.resync_workspace_policies_for_new_user('u-alice')
    assert _summary(events) == [
        ('u-alice', 'workspace_member', [], ['member'], 'private-ws', True,
         None),
    ]
    events.clear()

    # Already granted: no write, no event.
    service.resync_workspace_policies_for_new_user('u-alice')
    assert events == []


def test_hook_exception_does_not_fail_the_write(service, monkeypatch):

    def raising_hook(changes, context):
        del changes, context
        raise RuntimeError('observer is down')

    monkeypatch.setattr(plugin_hooks, '_ACCESS_CHANGE_HOOKS',
                        {'broken': raising_hook})
    service.update_role('alice', 'admin')
    assert service.get_user_roles('alice') == ['admin']


def test_failed_write_fires_failure_event(service, events, monkeypatch):

    def boom(*args, **kwargs):
        del args, kwargs
        raise sqlalchemy.exc.OperationalError('INSERT', {}, Exception('disk'))

    monkeypatch.setattr(permission._PolicyRows, 'insert', boom)
    with pytest.raises(sqlalchemy.exc.OperationalError):
        service.update_role('alice', 'admin')

    summary = _summary(events)
    assert len(summary) == 1
    subject_id, kind, before, after, workspace, success, error = summary[0]
    assert (subject_id, kind, before, after, workspace,
            success) == ('alice', 'role', [], ['admin'], None, False)
    assert 'disk' in error
    assert service.get_user_roles('alice') == []


def test_access_change_context_labels_source_and_actor(service, events):
    with plugin_hooks.access_change_context('scim',
                                            actor='scim-bot',
                                            actor_id='sa-scim'):
        service.update_role('alice', 'user')
    changes, context = events[0]
    assert changes[0].subject_id == 'alice'
    assert context.source == 'scim'
    assert context.actor == 'scim-bot'
    assert context.actor_id == 'sa-scim'
    assert context.success


def test_default_source_is_internal_outside_a_request(service, events):
    service.update_role('alice', 'user')
    _, context = events[0]
    assert context.source == 'internal'
    assert context.request_id is None


def _tracking_lock(state):

    @contextlib.contextmanager
    def _lock(*args, **kwargs):
        del args, kwargs
        state['held'] = True
        try:
            yield
        finally:
            state['held'] = False

    return _lock


def _lock_aware_hook(monkeypatch, state):
    seen = []

    def hook(changes, context):
        seen.append((changes, context, state['held']))

    monkeypatch.setattr(plugin_hooks, '_ACCESS_CHANGE_HOOKS', {'test': hook})
    return seen


def test_seed_role_fires_hook_after_policy_lock_released(service, monkeypatch):
    state = {'held': False}
    monkeypatch.setattr(permission, '_policy_lock', _tracking_lock(state))
    seen = _lock_aware_hook(monkeypatch, state)

    service.add_user_if_not_exists('newbie', 'user')

    assert len(seen) == 1
    changes, context, held_at_fire = seen[0]
    assert held_at_fire is False
    assert context.success is True
    assert [(c.subject_id, c.after) for c in changes] == [('newbie', ['user'])]


def test_remove_workspace_policy_fires_hook_after_lock_released(
        service, events, monkeypatch):
    service.add_workspace_policy('ws', ['alice', 'bob'])
    events.clear()
    state = {'held': False}
    monkeypatch.setattr(permission, '_policy_lock', _tracking_lock(state))
    seen = _lock_aware_hook(monkeypatch, state)

    service.remove_workspace_policy('ws')

    assert len(seen) == 1
    changes, context, held_at_fire = seen[0]
    assert held_at_fire is False
    assert context.success is True
    assert {c.subject_id for c in changes} == {'alice', 'bob'}
    assert all(c.before == ['member'] and c.after == [] for c in changes)


def test_startup_fires_hooks_after_policy_lock_released(service, monkeypatch):
    del service
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    monkeypatch.setenv(permission.constants.SKYPILOT_INITIAL_BASIC_AUTH,
                       'admin:secret')
    state = {'held': False}
    monkeypatch.setattr(permission, '_policy_lock', _tracking_lock(state))
    seen = _lock_aware_hook(monkeypatch, state)

    fresh = permission.PermissionService()
    fresh._lazy_initialize(full_initialize=True)

    assert seen
    assert all(held is False for _, _, held in seen)
    subjects = {c.subject_id for changes, _, _ in seen for c in changes}
    admin_hash = permission.hashlib.md5(
        b'admin', usedforsecurity=False).hexdigest()[:permission.common_utils.
                                                     USER_HASH_LENGTH]
    assert admin_hash in subjects


def test_seed_role_lock_release_error_reports_one_failure(
        service, events, monkeypatch):

    @contextlib.contextmanager
    def _lock_with_failing_release(*args, **kwargs):
        del args, kwargs
        yield
        raise RuntimeError('lock release failed')

    monkeypatch.setattr(permission, '_policy_lock', _lock_with_failing_release)
    with pytest.raises(RuntimeError, match='lock release failed'):
        service.add_user_if_not_exists('bob', 'user')

    assert len(events) == 1
    changes, context = events[0]
    assert context.success is False
    assert 'lock release failed' in context.error
    assert [c.subject_id for c in changes] == ['bob']


def test_delete_user_and_record_carries_subject_name(service, events):
    global_user_state.add_or_update_user(
        models.User(id='alice',
                    name='Alice Smith',
                    user_type=models.UserType.BASIC.value))
    service.update_role('alice', 'admin')
    events.clear()

    service.delete_user_and_record('alice')

    assert global_user_state.get_user('alice') is None
    changes = events[0][0]
    assert events[0][1].success is True
    role_changes = [c for c in changes if c.kind == 'role']
    assert role_changes
    assert role_changes[0].subject_name == 'Alice Smith'


def test_startup_ignores_blocklist_rows_with_wildcard_method(
        engine, service, events, monkeypatch):
    del service
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    monkeypatch.setattr(permission, '_policy_lock', contextlib.nullcontext)
    with engine.begin() as conn:
        conn.execute(
            sqlalchemy.text('INSERT INTO casbin_rule (ptype, v0, v1, v2) '
                            'VALUES (:ptype, :v0, :v1, :v2)'), {
                                'ptype': 'p',
                                'v0': 'user',
                                'v1': '/old-wild',
                                'v2': '*'
                            })
    monkeypatch.setattr(
        permission.rbac, 'get_role_permissions', lambda **_: {
            'user': {
                'permissions': {
                    'blocklist': [{
                        'path': '/managed-wild',
                        'method': '*'
                    }]
                }
            }
        })
    monkeypatch.setattr(permission.rbac, 'get_workspace_policy_permissions',
                        lambda: {})
    fresh = permission.PermissionService()
    monkeypatch.setattr(fresh, '_get_plugin_rbac_rules', lambda: {})
    monkeypatch.setattr(fresh, '_plugin_rbac_rules_complete', lambda: True)

    fresh._lazy_initialize(full_initialize=True)

    with engine.connect() as conn:
        rows = {
            tuple(row) for row in conn.execute(
                sqlalchemy.text('SELECT v0, v1, v2 FROM casbin_rule '
                                'WHERE ptype = :ptype'), {'ptype': 'p'})
        }
    assert ('user', '/managed-wild', '*') in rows
    assert ('user', '/old-wild', '*') not in rows
    # Neither the inserted nor the deleted blocklist rule is a workspace
    # membership change for the role name 'user'.
    assert not any(subject == 'user' and kind == 'workspace_member'
                   for subject, kind, *_ in _summary(events))


def test_delete_user_accepts_subject_name_when_row_is_gone(service, events):
    service.update_role('sa-x', 'viewer')
    events.clear()
    service.delete_user('sa-x', subject_name='k8s-sa')
    changes = events[0][0]
    assert changes
    assert all(c.subject_name == 'k8s-sa' for c in changes)
