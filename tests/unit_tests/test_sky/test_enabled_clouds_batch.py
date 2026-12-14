"""core.enabled_clouds_batch against a real config file and casbin policy."""
import contextvars
import json
import os

import casbin
import pytest
import sqlalchemy_adapter

from sky import core
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import skypilot_config
from sky.clouds import cloud as sky_cloud
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.skylet import constants
from sky.usage import usage_lib
from sky.users import permission
from sky.utils import common_utils
from sky.utils import context
from sky.utils import locks
from sky.utils.db import db_utils
from sky.workspaces import core as workspaces_core

_COMPUTE = sky_cloud.CloudCapability.COMPUTE

# alice: member of ws-a. bob: member of ws-b. dave: member of nothing.
# ws-ro is readable by non-members; ws-pub is open to everyone.
_WORKSPACES = {
    'default': {
        'private': True,
        'allowed_users': []
    },
    'ws-a': {
        'private': True,
        'allowed_users': ['alice']
    },
    'ws-b': {
        'private': True,
        'allowed_users': ['bob']
    },
    'ws-ro': {
        'private': True,
        'allowed_users': ['bob'],
        'read_access': 'all'
    },
    'ws-pub': {},
}
_ALL = list(_WORKSPACES)


def _write_config(path, workspaces, extra=None):
    path.write_text(json.dumps({'workspaces': workspaces, **(extra or {})}))


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY, str(tmp_path))
    monkeypatch.delenv(constants.ENV_VAR_DB_CONNECTION_URI, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, raising=False)
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, '1')
    monkeypatch.setattr(locks, 'SKY_LOCKS_DIR', str(tmp_path / 'locks'))
    path = tmp_path / 'config.yaml'
    _write_config(path, _WORKSPACES)
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, str(path))
    skypilot_config.reload_config()

    state_db = db_utils.DatabaseManager('state', global_user_state.create_table)
    monkeypatch.setattr(global_user_state, '_db_manager', state_db)
    service = permission.PermissionService()
    service.enforcer = casbin.SyncedEnforcer(
        os.path.join(os.path.dirname(permission.__file__), 'model.conf'),
        sqlalchemy_adapter.Adapter(state_db.get_engine(),
                                   db_class=sqlalchemy_adapter.CasbinRule))
    monkeypatch.setattr(permission, 'permission_service', service)
    for user_id in ['admin', 'alice', 'bob', 'dave']:
        service.enforcer.add_grouping_policy(
            user_id, 'admin' if user_id == 'admin' else 'user')
    for user_id, workspace in [('alice', 'ws-a'), ('bob', 'ws-b'),
                               ('bob', 'ws-ro'), ('*', 'ws-pub')]:
        service.enforcer.add_policy(user_id, workspace, '*')

    for ws, names in [('default', ['aws']), ('ws-a', ['aws', 'gcp']),
                      ('ws-b', ['gcp']), ('ws-ro', ['aws']),
                      ('ws-pub', ['gcp', 'local'])]:
        global_user_state.set_enabled_clouds(names, _COMPUTE, ws)
    yield path
    # Put back the process-global config the tests loaded.
    monkeypatch.undo()
    skypilot_config.reload_config()


def _as(monkeypatch, user_id):
    monkeypatch.setattr(common_utils, 'get_current_user',
                        lambda: models.User(id=user_id, name=user_id))


def _one_by_one(workspaces, expand):
    """What the batch used to return: the readable ones, each checked."""
    result = {}
    for ws in workspaces:
        try:
            result[ws] = core.enabled_clouds(workspace=ws, expand=expand)
        except exceptions.PermissionDeniedError:
            pass
    return result


@pytest.mark.parametrize('expand', [False, True])
@pytest.mark.parametrize('user_id,readable', [
    ('admin', set(_ALL)),
    ('alice', {'ws-a', 'ws-ro', 'ws-pub'}),
    ('dave', {'ws-ro', 'ws-pub'}),
])
def test_same_result_as_one_by_one(server, monkeypatch, user_id, readable,
                                   expand):
    _as(monkeypatch, user_id)
    batch = core.enabled_clouds_batch(_ALL + ['not-a-workspace'], expand=expand)
    assert set(batch) == readable
    assert batch == _one_by_one(_ALL, expand)
    assert core.enabled_clouds_batch(None, expand=expand) == batch


def test_expand_threads_see_the_request_config(server, monkeypatch):
    """expand=True runs in pool threads; they must see the request's config."""
    _as(monkeypatch, 'admin')
    monkeypatch.setattr(
        core, '_enabled_infras',
        lambda ws, cached, expand: skypilot_config.get_nested(
            ('kubernetes', 'provision_timeout'), None))

    def request():
        context.initialize()
        with skypilot_config.override_skypilot_config(
            {'kubernetes': {
                'provision_timeout': 7
            }}):
            return core.enabled_clouds_batch(['ws-a'], expand=True)

    assert contextvars.Context().run(request) == {'ws-a': 7}


def test_expand_uses_each_workspace_allowed_contexts(server, monkeypatch):
    workspaces = {
        'ws-a': {
            'kubernetes': {
                'allowed_contexts': ['ctx-a']
            }
        },
        'ws-b': {
            'kubernetes': {
                'allowed_contexts': ['ctx-b']
            }
        },
    }
    _write_config(server, workspaces)
    skypilot_config.reload_config()
    monkeypatch.setattr(kubernetes_utils, 'get_all_kube_context_names',
                        lambda: ['ctx-a', 'ctx-b'])
    for ws in workspaces:
        global_user_state.set_enabled_clouds(['kubernetes'], _COMPUTE, ws)
    _as(monkeypatch, 'admin')
    assert core.enabled_clouds_batch(list(workspaces), expand=True) == {
        'ws-a': ['kubernetes/ctx-a'],
        'ws-b': ['kubernetes/ctx-b'],
    }


def test_cached_clouds_batch_matches_single_reads(server, monkeypatch):
    _as(monkeypatch, 'alice')
    names = _ALL + ['never-checked']
    batch = global_user_state.get_cached_enabled_clouds_batch(_COMPUTE, names)
    for ws in names:
        assert ([c.canonical_name() for c in batch[ws]] == [
            c.canonical_name()
            for c in global_user_state.get_cached_enabled_clouds(_COMPUTE, ws)
        ])
    # 'local' is a removed cloud and is skipped; no row means no clouds.
    assert [c.canonical_name() for c in batch['ws-pub']] == ['gcp']
    assert batch['never-checked'] == []


def test_cached_clouds_batch_scopes_keys_to_the_user(server, monkeypatch):
    """With Slurm submit_as_user, each user has their own cached row."""
    _write_config(server, _WORKSPACES, {'slurm': {'submit_as_user': True}})
    skypilot_config.reload_config()
    _as(monkeypatch, 'alice')
    global_user_state.set_enabled_clouds(['aws'], _COMPUTE, 'ws-a')
    _as(monkeypatch, 'bob')
    global_user_state.set_enabled_clouds(['gcp'], _COMPUTE, 'ws-a')
    for user_id, expected in [('alice', ['aws']), ('bob', ['gcp']),
                              ('dave', [])]:
        _as(monkeypatch, user_id)
        batch = global_user_state.get_cached_enabled_clouds_batch(
            _COMPUTE, ['ws-a'])
        assert [c.canonical_name() for c in batch['ws-a']] == expected


def _count_calls(monkeypatch, owner, name, calls):
    real = getattr(owner, name)

    def counted(*args, **kwargs):
        calls[name] = calls.get(name, 0) + 1
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, counted)


def _batch_calls(workspaces):
    calls = {}
    with pytest.MonkeyPatch.context() as mp:
        _as(mp, 'alice')
        _count_calls(mp, workspaces_core, 'check_workspace_permission', calls)
        _count_calls(mp, global_user_state, 'get_cached_enabled_clouds', calls)
        _count_calls(mp, skypilot_config, 'get_nested', calls)
        _count_calls(mp, usage_lib.UsageMessageToReport, 'update_entrypoint',
                     calls)
        # A fresh context, as each request gets, so the batch is the
        # outermost usage entrypoint.
        result = contextvars.Context().run(core.enabled_clouds_batch,
                                           workspaces)
    assert sorted(result) == sorted(workspaces)
    return calls


def test_per_workspace_work_does_not_grow_with_workspaces(server):
    """Per-workspace checks and config copies made the batch O(N^2)."""
    workspaces = {
        f'ws-{i}': {
            'private': True,
            'allowed_users': ['alice']
        } for i in range(40)
    }
    _write_config(server, workspaces)
    skypilot_config.reload_config()
    for ws in workspaces:
        permission.permission_service.enforcer.add_policy('alice', ws, '*')
        global_user_state.set_enabled_clouds(['aws'], _COMPUTE, ws)
    _batch_calls(list(workspaces))  # Warm the caches before counting.
    small = _batch_calls(list(workspaces)[:5])
    large = _batch_calls(list(workspaces))
    for calls in (small, large):
        assert calls.get('check_workspace_permission', 0) == 0
        assert calls.get('get_cached_enabled_clouds', 0) == 0
        # One usage message for the batch, not one per workspace.
        assert calls['update_entrypoint'] == 1
    assert small['get_nested'] == large['get_nested']
