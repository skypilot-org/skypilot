"""Blocklist rules that name a permission (`RBACRule.permission`).

A user-role blocklist rule may name a permission, or several that are all
required. A plugin-registered authorizer decides whether a user holds each; a
route is let through for a user only if every blocklist rule matching the
request names permissions and the user holds all of them. A route whose
rules also set `workspace_independent` is admin work on infrastructure: a
request from an admin or a holder skips the active-workspace check. A route
that names a permission without it keeps the check.
"""
import asyncio
import os
import sys
import types
from unittest import mock

import casbin
import fastapi
import fastapi.testclient
import pytest
import sqlalchemy
import sqlalchemy_adapter
import yaml

from sky import exceptions
from sky import models
from sky import skypilot_config
from sky.server import middleware_utils
from sky.server import plugins
from sky.server import server
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.server.requests import workspace_access
from sky.skylet import constants
from sky.users import permission
from sky.users import rbac
from sky.utils.db import migration_utils

_MODEL_PATH = os.path.join(os.path.dirname(permission.__file__), 'model.conf')

CORDON = '/plugins/api/nodes/:name/cordon'
DRAIN = '/plugins/api/nodes/:name/drain'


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


@pytest.fixture(autouse=True)
def no_config(monkeypatch):
    """Built-in rules only: no operator `rbac` config."""
    monkeypatch.setattr(rbac.skypilot_config,
                        'get_nested',
                        lambda keys, default_value=None: default_value)


@pytest.fixture
def grants(monkeypatch):
    """Register an authorizer backed by `{user_id: {permission, ...}}`."""
    held = {}
    calls = []

    def authorizer(user_id, name):
        calls.append((user_id, name))
        return name in held.get(user_id, set())

    monkeypatch.setattr(permission, '_permission_authorizer', None)
    permission.register_permission_authorizer(authorizer)
    yield held, calls
    permission.register_permission_authorizer(None)


def _service(engine,
             monkeypatch,
             plugin_rules,
             undeclared_rows=(),
             complete=True):
    """A service over a real enforcer whose stored policy matches
    `plugin_rules` (list of (path, method, permission) or
    (path, method, permission, workspace_independent)), like startup does.
    `permission` is one name, a list of names all required, or None.

    `undeclared_rows` are (path, method) blocklist rows stored but not
    declared by any plugin this process loaded (a plugin that failed to load
    here, or a row another replica wrote)."""
    service = permission.PermissionService()
    service.enforcer = casbin.SyncedEnforcer(
        _MODEL_PATH,
        sqlalchemy_adapter.Adapter(engine,
                                   db_class=sqlalchemy_adapter.CasbinRule))
    builtin = rbac.get_role_permissions()['user']['permissions']['blocklist']
    rows = [('user', r['path'], r['method']) for r in builtin]
    rows += [('user', rule[0], rule[1]) for rule in plugin_rules]
    rows += [('user', path, method) for path, method in undeclared_rows]
    for row in dict.fromkeys(rows):
        service.enforcer.add_policy(*row)
    for user_id, role in (('u1', 'user'), ('u2', 'user'), ('adm', 'admin'),
                          ('v1', 'viewer')):
        service.enforcer.add_grouping_policy(user_id, role)
    monkeypatch.setattr(
        service, '_get_plugin_user_rules', lambda: [{
            'path': rule[0],
            'method': rule[1],
            'permission': rule[2],
            'workspace_independent': len(rule) > 3 and rule[3],
        } for rule in plugin_rules])
    monkeypatch.setattr(service, '_get_plugin_viewer_allowlist', lambda: [])
    monkeypatch.setattr(service, '_plugin_rbac_rules_complete',
                        lambda: complete)
    monkeypatch.setattr(service, '_lazy_initialize', lambda: None)
    service._build_viewer_allowlist_no_lock()  # pylint: disable=protected-access
    return service


def _blocked(service, user_id, path, method='POST'):
    return service.check_endpoint_permission(user_id, path, method)


class TestPathCheck:

    def test_holder_passes_others_are_blocked(self, engine, monkeypatch,
                                              grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert not _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')
        assert _blocked(service, 'u2', '/plugins/api/nodes/n1/cordon')

    def test_without_an_authorizer_the_route_stays_blocked(
            self, engine, monkeypatch):
        monkeypatch.setattr(permission, '_permission_authorizer', None)
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_viewer_is_never_opened(self, engine, monkeypatch, grants):
        held, calls = grants
        held['v1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert _blocked(service, 'v1', '/plugins/api/nodes/n1/cordon')
        assert not calls

    def test_admin_passes_without_asking(self, engine, monkeypatch, grants):
        _, calls = grants
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert not _blocked(service, 'adm', '/plugins/api/nodes/n1/cordon')
        assert not calls

    def test_untagged_rules_are_unaffected(self, engine, monkeypatch, grants):
        held, calls = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            (DRAIN, 'POST', None)])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')
        # Built-in admin-only routes stay admin-only.
        assert _blocked(service, 'u1', '/workspaces/create')
        assert not calls

    def test_only_the_tagged_method_is_opened(self, engine, monkeypatch,
                                              grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            (CORDON, 'DELETE', None)])
        assert not _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon', 'DELETE')

    def test_an_overlapping_untagged_rule_keeps_it_blocked(
            self, engine, monkeypatch, grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            ('/plugins/api/nodes/*', 'POST', None)])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_the_same_route_declared_untagged_keeps_it_blocked(
            self, engine, monkeypatch, grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            (CORDON, 'POST', None)])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_conflicting_permissions_keep_it_blocked(self, engine, monkeypatch,
                                                     grants):
        held, _ = grants
        held['u1'] = {'node.cordon', 'node.drain'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            (CORDON, 'POST', 'node.drain')])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_every_matching_rule_must_be_held(self, engine, monkeypatch,
                                              grants):
        held, _ = grants
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            ('/plugins/api/nodes/*', 'POST', 'node.manage')])
        held['u1'] = {'node.cordon'}
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')
        held['u1'] = {'node.cordon', 'node.manage'}
        assert not _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_a_rule_naming_several_needs_all_of_them(self, engine, monkeypatch,
                                                     grants):
        held, calls = grants
        service = _service(engine, monkeypatch,
                           [(DRAIN, 'POST', ['node.cordon', 'node.drain'])])
        held['u1'] = {'node.cordon'}
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')
        held['u1'] = {'node.drain'}
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')
        held['u1'] = {'node.cordon', 'node.drain'}
        calls.clear()
        assert not _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')
        assert sorted(calls) == [('u1', 'node.cordon'), ('u1', 'node.drain')]

    def test_the_same_set_declared_twice_opens_it(self, engine, monkeypatch,
                                                  grants):
        held, _ = grants
        held['u1'] = {'node.cordon', 'node.drain'}
        service = _service(engine, monkeypatch,
                           [(DRAIN, 'POST', ['node.cordon', 'node.drain']),
                            (DRAIN, 'POST', ['node.drain', 'node.cordon'])])
        assert not _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')

    def test_a_different_set_on_the_same_route_keeps_it_blocked(
            self, engine, monkeypatch, grants):
        held, _ = grants
        held['u1'] = {'node.cordon', 'node.drain'}
        service = _service(engine, monkeypatch,
                           [(DRAIN, 'POST', ['node.cordon', 'node.drain']),
                            (DRAIN, 'POST', 'node.drain')])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')

    @pytest.mark.parametrize('malformed',
                             [[], ['node.drain', ''], ['node.drain', 7], 7])
    def test_a_malformed_permission_keeps_it_blocked(self, engine, monkeypatch,
                                                     grants, malformed):
        held, calls = grants
        held['u1'] = {'node.drain'}
        service = _service(engine, monkeypatch, [(DRAIN, 'POST', malformed)])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/drain')
        assert not calls

    def test_a_tag_cannot_open_a_built_in_rule(self, engine, monkeypatch,
                                               grants):
        """keyMatch2 builds an unescaped regex, so `|` matches more routes;
        the built-in rule still blocks them."""
        held, _ = grants
        held['u1'] = {'x.any'}
        service = _service(engine, monkeypatch,
                           [('/plugins/x|/workspaces/create', 'POST', 'x.any')])
        assert _blocked(service, 'u1', '/workspaces/create')

    def test_a_stored_row_this_process_did_not_declare_keeps_it_blocked(
            self, engine, monkeypatch, grants):
        """The check reads the rows the enforcer blocked with: a row from a
        plugin whose rules did not load here counts as naming nothing."""
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine,
                           monkeypatch, [(CORDON, 'POST', 'node.cordon')],
                           undeclared_rows=[('/plugins/api/nodes/*', 'POST')])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_incomplete_plugin_rules_refuse(self, engine, monkeypatch, grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine,
                           monkeypatch, [(CORDON, 'POST', 'node.cordon')],
                           complete=False)
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_an_operator_rule_on_the_route_keeps_it_blocked(
            self, engine, monkeypatch, grants):
        """`rbac.roles.user.permissions.blocklist` names no permission."""
        roles = {
            'user': {
                'permissions': {
                    'blocklist': [{
                        'path': CORDON,
                        'method': 'post'
                    }]
                }
            }
        }
        monkeypatch.setattr(rbac.skypilot_config,
                            'get_nested',
                            lambda keys, default_value=None: roles
                            if keys == ('rbac', 'roles') else default_value)
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    @pytest.mark.parametrize('answer', [RuntimeError('db down'), 'yes', 1])
    def test_anything_but_true_refuses(self, engine, monkeypatch, answer):

        def authorizer(user_id, name):
            del user_id, name
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(permission, '_permission_authorizer', authorizer)
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')

    def test_unregister(self, engine, monkeypatch, grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        permission.register_permission_authorizer(None)
        assert _blocked(service, 'u1', '/plugins/api/nodes/n1/cordon')


class TestWorkspaceClassification:
    """Delegated admin routes act on infrastructure, not on a workspace."""

    def test_opened_route_is_workspace_independent(self, engine, monkeypatch,
                                                   grants):
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True),
                            (DRAIN, 'POST', None)])
        independent = service.is_workspace_independent_endpoint
        assert independent('/plugins/api/nodes/n1/cordon', 'POST')
        assert not independent('/plugins/api/nodes/n1/drain', 'POST')
        assert not independent('/plugins/api/nodes/n1/cordon', 'DELETE')
        # It is not a read: the viewer-based read classification is unchanged.
        assert not service.is_read_only_endpoint('/plugins/api/nodes/n1/cordon',
                                                 'POST')

    def test_a_route_that_acts_in_a_workspace_keeps_the_check(
            self, engine, monkeypatch, grants):
        """Naming a permission alone does not make a route
        workspace-independent: holders and admins keep the workspace check."""
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        path = '/plugins/api/nodes/n1/cordon'
        assert not _blocked(service, 'u1', path)
        assert not service.is_workspace_independent_endpoint(path, 'POST')
        assert not service.may_skip_workspace_check('u1', path, 'POST')
        assert not service.may_skip_workspace_check('adm', path, 'POST')

    def test_every_matching_rule_must_mark_the_route(self, engine, monkeypatch,
                                                     grants):
        service = _service(
            engine, monkeypatch,
            [(CORDON, 'POST', 'node.cordon', True),
             ('/plugins/api/nodes/*/cordon', 'POST', 'node.cordon', False)])
        assert not service.is_workspace_independent_endpoint(
            '/plugins/api/nodes/n1/cordon', 'POST')

    def test_one_route_declared_twice_must_be_marked_twice(
            self, engine, monkeypatch, grants):
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True),
                            (CORDON, 'POST', 'node.cordon', False)])
        assert not service.is_workspace_independent_endpoint(
            '/plugins/api/nodes/n1/cordon', 'POST')

    def test_without_an_authorizer_nothing_changes(self, engine, monkeypatch):
        monkeypatch.setattr(permission, '_permission_authorizer', None)
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        assert not service.is_workspace_independent_endpoint(
            '/plugins/api/nodes/n1/cordon', 'POST')

    def test_partly_tagged_route_is_workspace_work(self, engine, monkeypatch,
                                                   grants):
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True),
                            ('/plugins/api/nodes/*', 'POST', None)])
        assert not service.is_workspace_independent_endpoint(
            '/plugins/api/nodes/n1/cordon', 'POST')

    def test_always_write_endpoints_never_qualify(self, engine, monkeypatch,
                                                  grants):
        service = _service(engine, monkeypatch,
                           [('/plugins/x|/launch', 'POST', 'x.any', True)])
        assert not service.is_workspace_independent_endpoint('/launch', 'POST')


class TestMaySkipWorkspaceCheck:
    """The skip depends on how the caller got through, not only the route."""

    def test_holder_and_admin_skip(self, engine, monkeypatch, grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        skip = service.may_skip_workspace_check
        assert skip('u1', '/plugins/api/nodes/n1/cordon', 'POST')
        assert skip('adm', '/plugins/api/nodes/n1/cordon', 'POST')

    def test_others_keep_the_check(self, engine, monkeypatch, grants):
        del grants
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        skip = service.may_skip_workspace_check
        assert not skip('u2', '/plugins/api/nodes/n1/cordon', 'POST')
        assert not skip('v1', '/plugins/api/nodes/n1/cordon', 'POST')

    def test_a_holder_of_only_some_keeps_the_check(self, engine, monkeypatch,
                                                   grants):
        held, _ = grants
        service = _service(
            engine, monkeypatch,
            [(DRAIN, 'POST', ['node.cordon', 'node.drain'], True)])
        skip = service.may_skip_workspace_check
        held['u1'] = {'node.cordon'}
        assert not skip('u1', '/plugins/api/nodes/n1/drain', 'POST')
        held['u1'] = {'node.cordon', 'node.drain'}
        assert skip('u1', '/plugins/api/nodes/n1/drain', 'POST')

    def test_a_viewer_allowlisted_route_never_skips(self, engine, monkeypatch,
                                                    grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        service._viewer_allowlist = [(CORDON, 'POST')]  # pylint: disable=protected-access
        service._workspace_independent_cache = {}  # pylint: disable=protected-access
        assert not service.is_workspace_independent_endpoint(
            '/plugins/api/nodes/n1/cordon', 'POST')
        assert not service.may_skip_workspace_check(
            'adm', '/plugins/api/nodes/n1/cordon', 'POST')

    def test_an_authorizer_failure_is_no_answer(self, engine, monkeypatch):
        """Raised, so the caller fails the request instead of falling back to
        the workspace check (`executor._may_skip_workspace_check`)."""

        def broken(user_id, name):
            raise RuntimeError('down')

        monkeypatch.setattr(permission, '_permission_authorizer', broken)
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        with pytest.raises(RuntimeError):
            service.may_skip_workspace_check('u1',
                                             '/plugins/api/nodes/n1/cordon',
                                             'POST')
        # An admin never needs the authorizer.
        assert service.may_skip_workspace_check('adm',
                                                '/plugins/api/nodes/n1/cordon',
                                                'POST')


class TestAuthorizeEndpoint:
    """The RBAC check and the skip decided in one pass, sharing the
    authorizer's answers."""

    def test_a_holder_is_let_through_and_skips_with_one_authorizer_call(
            self, engine, monkeypatch, grants):
        held, calls = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        decision = service.authorize_endpoint('u1',
                                              '/plugins/api/nodes/n1/cordon',
                                              'POST')
        assert decision == permission.EndpointAuthorization(
            blocked=False, skip_workspace_check=True)
        assert calls == [('u1', 'node.cordon')]

    def test_an_admin_skips_without_the_authorizer(self, engine, monkeypatch,
                                                   grants):
        _, calls = grants
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        decision = service.authorize_endpoint('adm',
                                              '/plugins/api/nodes/n1/cordon',
                                              'POST')
        assert decision == permission.EndpointAuthorization(
            blocked=False, skip_workspace_check=True)
        assert not calls

    def test_a_non_holder_is_blocked(self, engine, monkeypatch, grants):
        del grants
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        assert service.authorize_endpoint(
            'u2', '/plugins/api/nodes/n1/cordon',
            'POST') == permission.EndpointAuthorization(
                blocked=True, skip_workspace_check=False)

    def test_a_route_that_keeps_the_check_does_not_skip(self, engine,
                                                        monkeypatch, grants):
        held, calls = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon')])
        assert service.authorize_endpoint(
            'u1', '/plugins/api/nodes/n1/cordon',
            'POST') == permission.EndpointAuthorization(
                blocked=False, skip_workspace_check=False)
        assert calls == [('u1', 'node.cordon')]

    def test_a_failed_skip_decision_is_undecided(self, engine, monkeypatch,
                                                 grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])

        def broken(*args):
            raise RuntimeError('down')

        monkeypatch.setattr(service, '_may_skip_workspace_check', broken)
        assert service.authorize_endpoint(
            'u1', '/plugins/api/nodes/n1/cordon',
            'POST') == permission.EndpointAuthorization(
                blocked=False, skip_workspace_check=None)

    @pytest.mark.parametrize('user_id, path, blocked', [
        ('u1', '/plugins/api/nodes/n1/cordon', False),
        ('u2', '/plugins/api/nodes/n1/cordon', True),
        ('adm', '/plugins/api/nodes/n1/cordon', False),
        ('v1', '/plugins/api/nodes/n1/cordon', True),
        ('u1', '/users/create', True),
        ('adm', '/users/create', False),
        ('v1', '/users/create', True),
    ])
    def test_blocked_matches_check_endpoint_permission(self, engine,
                                                       monkeypatch, grants,
                                                       user_id, path, blocked):
        held, _ = grants
        held['u1'] = {'node.cordon'}
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        assert service.check_endpoint_permission(user_id, path,
                                                 'POST') is blocked
        assert service.authorize_endpoint(user_id, path,
                                          'POST').blocked is blocked


class TestBlockRules:

    def test_built_in_rules_name_no_permission(self, engine, monkeypatch):
        service = _service(engine, monkeypatch, [])
        rules = service._user_block_rules  # pylint: disable=protected-access
        assert ('/workspaces/create', 'POST', None) in rules
        assert all(name is None for _, _, name in rules)

    def test_a_rule_keeps_the_set_of_permissions_it_names(
            self, engine, monkeypatch):
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon'),
                            (DRAIN, 'POST', ['node.drain', 'node.cordon'])])
        rules = service._rule_permissions  # pylint: disable=protected-access
        assert rules[(CORDON, 'POST')] == frozenset({'node.cordon'})
        assert rules[(DRAIN,
                      'POST')] == frozenset({'node.cordon', 'node.drain'})

    def test_plugin_rules_load_lazily_in_workers(self, monkeypatch):
        """Uvicorn workers start with an empty plugin cache."""
        loaded = []

        def load():
            loaded.append(True)
            monkeypatch.setattr(plugins, '_PLUGIN_USER_RULES', [{
                'path': CORDON,
                'method': 'POST',
                'permission': 'node.cordon'
            }])
            return {}

        monkeypatch.setattr(plugins, '_PLUGIN_USER_RULES', [])
        monkeypatch.setattr(plugins, 'load_plugin_rbac_rules', load)
        service = permission.PermissionService()
        rules = service._get_plugin_user_rules()  # pylint: disable=protected-access
        assert loaded
        assert rules == [{
            'path': CORDON,
            'method': 'POST',
            'permission': 'node.cordon'
        }]

    def test_plugin_lookup_failure_contributes_nothing(self, monkeypatch):

        def boom():
            raise RuntimeError('broken plugin config')

        monkeypatch.setattr(plugins, '_PLUGIN_USER_RULES', [])
        monkeypatch.setattr(plugins, 'load_plugin_rbac_rules', boom)
        service = permission.PermissionService()
        assert service._get_plugin_user_rules() == []  # pylint: disable=protected-access

    def test_lists_are_built_before_the_enforcer_is_published(
            self, engine, monkeypatch):
        """Threads skip the init lock once `enforcer` is set, so the lists
        must already be built then."""
        monkeypatch.setattr(permission.global_user_state,
                            'initialize_and_get_db', lambda: engine)
        monkeypatch.setattr(permission, '_enforcer_instance', None)
        service = permission.PermissionService()
        seen = []
        monkeypatch.setattr(service, '_build_viewer_allowlist_no_lock',
                            lambda: seen.append(service.enforcer))
        service._lazy_initialize()  # pylint: disable=protected-access
        assert seen == [None]
        assert service.enforcer is not None

    def test_a_failed_build_still_publishes_the_enforcer(
            self, engine, monkeypatch):
        """Malformed operator config must not fail every request."""
        monkeypatch.setattr(permission.global_user_state,
                            'initialize_and_get_db', lambda: engine)
        monkeypatch.setattr(permission, '_enforcer_instance', None)
        service = permission.PermissionService()

        def broken():
            raise KeyError('method')

        monkeypatch.setattr(service, '_build_viewer_allowlist_no_lock', broken)
        service._lazy_initialize()  # pylint: disable=protected-access
        assert service.enforcer is not None


def test_registering_clears_the_classification_cache(monkeypatch):
    monkeypatch.setattr(permission.permission_service,
                        '_workspace_independent_cache', {('/x', 'POST'): False})
    monkeypatch.setattr(permission, '_permission_authorizer', None)
    permission.register_permission_authorizer(lambda user_id, name: True)
    try:
        assert permission.permission_service._workspace_independent_cache == {}  # pylint: disable=protected-access
    finally:
        permission.register_permission_authorizer(None)


def test_a_fresh_worker_opens_the_route_for_a_holder(engine, monkeypatch,
                                                     tmp_path):
    """End to end in a worker: rows stored by the main process, plugin rules
    loaded lazily by the real loader, the real completeness flag."""
    module_name = 'sky_test_worker_permission_plugin'

    class NodePlugin(plugins.BasePlugin):

        @property
        def rbac_rules(self):
            return [('user',
                     plugins.RBACRule(path=CORDON,
                                      method='POST',
                                      permission='node.cordon',
                                      workspace_independent=True))]

        def install(self, extension_context):
            pass

    NodePlugin.__module__ = module_name
    module = types.ModuleType(module_name)
    module.NodePlugin = NodePlugin
    monkeypatch.setitem(sys.modules, module_name, module)
    config_path = tmp_path / 'plugins.yaml'
    config_path.write_text(
        yaml.safe_dump({'plugins': [{
            'class': f'{module_name}.NodePlugin'
        }]}))
    monkeypatch.setenv(plugins._PLUGINS_CONFIG_ENV_VAR, str(config_path))  # pylint: disable=protected-access
    # A fresh worker: nothing loaded yet.
    monkeypatch.setattr(plugins, '_PLUGIN_RBAC_RULES', {})
    monkeypatch.setattr(plugins, '_PLUGIN_USER_RULES', [])
    monkeypatch.setattr(plugins, '_PLUGIN_RBAC_RULES_COMPLETE', False)
    monkeypatch.setattr(plugins, '_PLUGIN_VIEWER_ALLOWLIST', [])
    # Rows as the main process stored them.
    with engine.begin() as conn:
        for row in (('p', 'user', CORDON, 'POST'), ('g', 'u1', 'user', None),
                    ('g', 'u2', 'user', None)):
            conn.execute(
                sqlalchemy.text('INSERT INTO casbin_rule (ptype, v0, v1, v2) '
                                'VALUES (:t, :a, :b, :c)'), {
                                    't': row[0],
                                    'a': row[1],
                                    'b': row[2],
                                    'c': row[3]
                                })
    monkeypatch.setattr(permission.global_user_state, 'initialize_and_get_db',
                        lambda: engine)
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    monkeypatch.setattr(permission, '_permission_authorizer', None)
    permission.register_permission_authorizer(
        lambda user_id, name: user_id == 'u1' and name == 'node.cordon')
    try:
        service = permission.PermissionService()
        assert not service.check_endpoint_permission(
            'u1', '/plugins/api/nodes/n1/cordon', 'POST')
        assert service.check_endpoint_permission(
            'u2', '/plugins/api/nodes/n1/cordon', 'POST')
        assert plugins.plugin_rbac_rules_complete()
        assert service.is_workspace_independent_endpoint(
            '/plugins/api/nodes/n1/cordon', 'POST')
    finally:
        permission.register_permission_authorizer(None)


def test_a_delegated_request_from_dispatch_to_execution(engine, monkeypatch,
                                                        grants):
    """The whole chain with the real permission service and a registered
    authorizer: the skip decision (off the event loop), the stamp, and the
    executor, which runs the holder's request without a workspace check, in
    the workspace the scheduling code chose. A user without the permission
    keeps the check."""
    held, _ = grants
    held['u1'] = {'node.cordon'}
    service = _service(engine, monkeypatch,
                       [(CORDON, 'POST', 'node.cordon', True)])
    monkeypatch.setattr(executor.permission, 'permission_service', service)
    monkeypatch.setattr('sky.server.common.reload_for_new_request', mock.Mock())
    monkeypatch.setattr('sky.global_user_state.add_or_update_user',
                        lambda user, return_user=False, **kwargs: (True, user)
                        if return_user else True)
    checks = []
    monkeypatch.setattr(
        'sky.workspaces.core.reject_request_for_unauthorized_workspace',
        lambda *args, **kwargs: checks.append(args[1]))
    real_get_nested = skypilot_config.get_nested

    def get_nested(keys, default_value, override_configs=None):
        if keys == ('workspaces',):
            return {'team-b': {}}
        if override_configs is None:
            return real_get_nested(keys, default_value)
        return real_get_nested(keys, default_value, override_configs)

    monkeypatch.setattr(skypilot_config, 'get_nested', get_nested)

    def dispatch_and_run(user_id):
        token = workspace_access._request_endpoint.set(  # pylint: disable=protected-access
            ('/plugins/api/nodes/n1/cordon', 'POST'))
        try:
            return run_as(user_id)
        finally:
            workspace_access._request_endpoint.reset(token)  # pylint: disable=protected-access

    def run_as(user_id):
        caller = models.User(id=user_id, name=user_id)
        skip = asyncio.run(executor._may_skip_workspace_check(caller))  # pylint: disable=protected-access
        body = payloads.RequestBody(env_vars={
            constants.USER_ID_ENV_VAR: user_id,
            constants.USER_ENV_VAR: user_id,
        })
        executor.stamp_request_body(body,
                                    auth_user=caller,
                                    active_workspace='team-b',
                                    skip_workspace_check=skip)
        with executor.override_request_env_and_config(
                body,
                request_id='not-a-daemon-uuid',
                request_name='plugins.node_cordon'):
            return body.workspace_access, skypilot_config.get_active_workspace()

    access, workspace = dispatch_and_run('u1')
    assert access == 'none'
    assert workspace == 'team-b'
    assert not checks
    access, _ = dispatch_and_run('u2')
    assert access == 'write'
    assert checks == ['write']


class _AuthenticateAs:
    """Sets `request.state.auth_user`, as the auth middlewares do: the user
    named by the `X-Test-User` header, else `user_id`. Records the rejection
    reason each request leaves behind in `reasons`."""

    def __init__(self, app, user_id, reasons):
        self.app = app
        self.user_id = user_id
        self.reasons = reasons

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        user_id = dict(scope['headers']).get(b'x-test-user',
                                             self.user_id.encode()).decode()
        scope.setdefault('state', {})['auth_user'] = models.User(id=user_id,
                                                                 name=user_id)
        await self.app(scope, receive, send)
        self.reasons.append(middleware_utils.get_rejection_reason(scope))


def _delegated_route_client(user_id, reasons=None):
    """The RBAC middleware in front of a delegated route that stamps its
    request the way scheduling does, with the API server's 503 handler."""
    app = fastapi.FastAPI()
    app.add_exception_handler(exceptions.WorkspaceCheckUndecidedError,
                              server.handle_workspace_check_undecided_error)

    @app.post('/plugins/api/nodes/{name}/cordon')
    async def cordon(request: fastapi.Request, name: str):
        del name
        # What `APIVersionMiddleware` records for every request.
        workspace_access.set_request_endpoint(request.url.path, request.method)
        caller = request.state.auth_user
        body = payloads.RequestBody(
            env_vars={
                constants.USER_ID_ENV_VAR: caller.id,
                constants.USER_ENV_VAR: caller.name,
            })
        await executor._stamp_request_body_async(  # pylint: disable=protected-access
            body, caller, False, 'team-b')
        return {'access': body.workspace_access}

    app.add_middleware(server.RBACMiddleware)
    app.add_middleware(_AuthenticateAs,
                       user_id=user_id,
                       reasons=[] if reasons is None else reasons)
    return fastapi.testclient.TestClient(app)


class TestOneAuthorizerCallPerRequest:
    """On the RBAC-checked path the middleware and the scheduling path share
    one decision, so a delegated request asks the authorizer once, and the
    skip is the decision that let the request through: no grant can be
    revoked between two asks there."""

    @pytest.fixture
    def service(self, engine, monkeypatch):
        service = _service(engine, monkeypatch,
                           [(CORDON, 'POST', 'node.cordon', True)])
        monkeypatch.setattr(permission, 'permission_service', service)
        return service

    def test_a_holder_is_asked_once_and_skips(self, service, grants):
        del service
        held, calls = grants
        held['u1'] = {'node.cordon'}
        response = _delegated_route_client('u1').post(
            '/plugins/api/nodes/n1/cordon')
        assert response.status_code == 200, response.text
        assert response.json() == {'access': 'none'}
        assert calls == [('u1', 'node.cordon')]

    def test_an_admin_is_never_asked(self, service, grants):
        del service
        _, calls = grants
        response = _delegated_route_client('adm').post(
            '/plugins/api/nodes/n1/cordon')
        assert response.status_code == 200, response.text
        assert response.json() == {'access': 'none'}
        assert not calls

    def test_an_undecided_skip_is_a_retryable_503(self, service, monkeypatch,
                                                  grants):
        held, _ = grants
        held['u1'] = {'node.cordon'}

        def broken(*args):
            raise RuntimeError('down')

        monkeypatch.setattr(service, '_may_skip_workspace_check', broken)
        reasons = []
        response = _delegated_route_client(
            'u1', reasons).post('/plugins/api/nodes/n1/cordon')
        assert response.status_code == 503, response.text
        assert 'Retry-After' in response.headers
        assert response.json()['detail'] == (
            'The permission check for this request could not be completed. '
            'Please try again.')
        assert reasons == [
            middleware_utils.REJECT_REASON_PERMISSION_CHECK_UNDECIDED
        ]

    def test_without_a_recorded_decision_the_skip_is_asked_again(
            self, service, monkeypatch):
        """No recorded decision (e.g. one scheduled outside the RBAC
        middleware) falls back to asking on the auth executor; there an
        authorizer failure is a retryable 503, not the workspace check."""
        del service
        monkeypatch.setattr(workspace_access, 'record_skip_decision',
                            lambda *args: None)
        calls = []

        def authorizer(user_id, name):
            calls.append((user_id, name))
            if len(calls) > 1:
                raise RuntimeError('down')
            return True

        monkeypatch.setattr(permission, '_permission_authorizer', authorizer)
        response = _delegated_route_client('u1').post(
            '/plugins/api/nodes/n1/cordon')
        assert response.status_code == 503, response.text
        assert calls == [('u1', 'node.cordon')] * 2

    def test_each_request_asks_for_its_own_caller(self, service, grants):
        """A second request from another holder does not reuse the first
        request's decision: it asks the authorizer itself."""
        del service
        held, calls = grants
        held['u1'] = {'node.cordon'}
        held['u2'] = {'node.cordon'}
        client = _delegated_route_client('u1')
        for user_id in ('u1', 'u2'):
            response = client.post('/plugins/api/nodes/n1/cordon',
                                   headers={'X-Test-User': user_id})
            assert response.json() == {'access': 'none'}
        assert calls == [('u1', 'node.cordon'), ('u2', 'node.cordon')]

    def test_a_decision_does_not_outlive_its_request(self, service, monkeypatch,
                                                     grants):
        """A later request for the same caller and route that records no
        decision of its own falls back to asking while scheduling."""
        del service
        held, calls = grants
        held['u1'] = {'node.cordon'}
        client = _delegated_route_client('u1')
        assert client.post('/plugins/api/nodes/n1/cordon').json() == {
            'access': 'none'
        }
        assert len(calls) == 1
        monkeypatch.setattr(workspace_access, 'record_skip_decision',
                            lambda *args: None)
        assert client.post('/plugins/api/nodes/n1/cordon').json() == {
            'access': 'none'
        }
        # The RBAC check, then the fallback while scheduling.
        assert len(calls) == 3
