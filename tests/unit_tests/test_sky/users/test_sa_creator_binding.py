"""Service account tokens are bound to the people above them.

A token is refused while its role outranks any creator above it, and dies
with them. Real SQLite, real casbin policy and the server's auth middlewares.
"""
# pylint: disable=protected-access,redefined-outer-name
import asyncio
import base64
import sys
from typing import List

import fastapi
from fastapi import testclient
import pytest
import sqlalchemy

from sky import global_user_state
from sky import models
from sky.jobs.server import core as jobs_core
from sky.server import common as server_common
from sky.server import server
from sky.server.auth import sa_token_cache
from sky.skylet import constants
from sky.users import permission
from sky.users import server as users_server
from sky.users import token_service
from sky.utils import resource_checker
from sky.utils.db import migration_utils

ROOT, ROOT_PW = 'root', 'root-password'
ALICE, ALICE_PW = 'alice', 'alice-password'


def _basic(user: str, password: str) -> dict:
    raw = base64.b64encode(f'{user}:{password}'.encode()).decode()
    return {'Authorization': f'Basic {raw}'}


def _bearer(token: str) -> dict:
    return {'Authorization': f'Bearer {token}'}


class _LoopPerThreadPolicy(asyncio.DefaultEventLoopPolicy):
    """On Python 3.9, `asyncio.Event()` needs a loop in the thread it is made
    in; the sync handlers' `@context.contextual` makes one in the test client's
    worker threads."""

    def get_event_loop(self):
        try:
            return super().get_event_loop()
        except RuntimeError:
            loop = self.new_event_loop()
            self.set_event_loop(loop)
            return loop


@pytest.fixture
def client(tmp_path, monkeypatch):
    if sys.version_info < (3, 10):
        previous_policy = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(_LoopPerThreadPolicy())
    url = f'sqlite:///{tmp_path}/state.db'
    migration_utils.safe_alembic_upgrade(
        sqlalchemy.create_engine(url),
        migration_utils.GLOBAL_USER_STATE_DB_NAME,
        migration_utils.GLOBAL_USER_STATE_VERSION)
    engine = sqlalchemy.create_engine(url)
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    monkeypatch.setattr(global_user_state, 'initialize_and_get_db',
                        lambda: engine)
    monkeypatch.setattr(permission, '_enforcer_instance', None)
    service = permission.PermissionService()
    monkeypatch.setattr(permission, 'permission_service', service)
    service._lazy_initialize(full_initialize=True)
    monkeypatch.setattr(token_service, 'token_service',
                        token_service.TokenService())
    monkeypatch.setenv(constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS, 'true')
    monkeypatch.setattr(resource_checker, 'check_no_active_resources_for_users',
                        lambda user_operations: None)

    root_id = 'root0001'
    global_user_state.add_or_update_user(
        models.User(id=root_id,
                    name=ROOT,
                    password=server_common.crypt_ctx.hash(ROOT_PW),
                    user_type=models.UserType.BASIC.value))
    service.update_role(root_id, 'admin')

    app = fastapi.FastAPI()
    app.include_router(users_server.router, prefix='/users')
    # Same relative order as sky/server/server.py (last added = outermost).
    app.add_middleware(server.RBACMiddleware)
    app.add_middleware(server.BasicAuthMiddleware)
    app.add_middleware(server.BearerTokenMiddleware)
    app.add_middleware(server.InitializeRequestAuthUserMiddleware)
    app.add_middleware(server.RequestIDMiddleware)
    yield testclient.TestClient(app)
    engine.dispose()
    if sys.version_info < (3, 10):
        asyncio.set_event_loop_policy(previous_policy)


def _alice_id() -> str:
    return global_user_state.get_user_by_name(ALICE)[0].id


def _create_alice(client, role: str = 'admin') -> None:
    r = client.post('/users/create',
                    json={
                        'username': ALICE,
                        'password': ALICE_PW,
                        'role': role
                    },
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text


def _mint(client, headers: dict, name: str, role: str = 'admin') -> dict:
    r = client.post('/users/service-account-tokens',
                    json={
                        'token_name': name,
                        'expires_in_days': 0,
                        'role': role
                    },
                    headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _set_alice_role(client, role: str) -> None:
    r = client.post('/users/update',
                    json={
                        'user_id': _alice_id(),
                        'role': role
                    },
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text


def _admin_call(client, token: str) -> int:
    """An admin-only endpoint, called with `token`."""
    return client.get('/users/export', headers=_bearer(token)).status_code


def _user_call(client, token: str) -> int:
    return client.get('/users/role', headers=_bearer(token)).status_code


def _tokens_of(creator_id: str) -> List[str]:
    return [
        row['token_id']
        for row in global_user_state.get_user_service_account_tokens(creator_id)
    ]


def test_demoted_creator_disables_token_until_promoted(client):
    _create_alice(client)
    token = _mint(client, _basic(ALICE, ALICE_PW), 'ci')['token']
    assert _admin_call(client, token) == 200

    _set_alice_role(client, 'user')
    r = client.get('/users/export', headers=_bearer(token))
    assert r.status_code == 403, r.text
    assert "exceeds its creator's current role 'user'" in r.json()['detail']
    # Not even a user-level call: the token is refused outright.
    assert _user_call(client, token) == 403

    _set_alice_role(client, 'admin')
    assert _admin_call(client, token) == 200


def test_demotion_reaches_down_a_service_account_chain(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')
    assert _admin_call(client, sa2['token']) == 200

    # SA1 is still an admin; only alice, above it, was demoted.
    _set_alice_role(client, 'user')
    assert _admin_call(client, sa2['token']) == 403


def test_demoted_creator_can_lower_the_token(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _set_alice_role(client, 'user')
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': sa['token_id'],
                        'role': 'user'
                    },
                    headers=_basic(ALICE, ALICE_PW))
    assert r.status_code == 200, r.text
    assert _user_call(client, sa['token']) == 200
    assert _admin_call(client, sa['token']) == 403


def test_non_admin_token_of_non_admin_creator_unaffected(client):
    _create_alice(client, role='user')
    token = _mint(client, _basic(ALICE, ALICE_PW), 'ci', role='user')['token']
    assert _user_call(client, token) == 200


def test_creator_without_a_role_disables_token(client):
    _create_alice(client, role='user')
    token = _mint(client, _basic(ALICE, ALICE_PW), 'ci', role='user')['token']
    # An unbound principal counts as the most restricted role.
    permission.permission_service._ensure_enforcer().delete_roles_for_user(
        _alice_id())
    assert _user_call(client, token) == 403


def test_job_token_of_a_service_account_follows_its_creator(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    # A managed job SA1 launches carries a token whose creator is SA1 itself.
    job_token, _ = jobs_core._create_job_api_token(
        sa1['service_account_user_id'], 'train', 'dag-uuid-1')
    assert _admin_call(client, job_token) == 200

    _set_alice_role(client, 'user')
    assert _admin_call(client, job_token) == 403


def test_person_job_token_and_system_token_accepted(client):
    _create_alice(client, role='user')
    job_token, _ = jobs_core._create_job_api_token(_alice_id(), 'train',
                                                   'dag-uuid-2')
    assert _user_call(client, job_token) == 200

    system_sa = 'sa-system0001'
    global_user_state.add_or_update_user(
        models.User(id=system_sa, name='issuer'))
    permission.permission_service.update_role(system_sa, 'admin')
    data = token_service.token_service.create_token(
        constants.SKYPILOT_SYSTEM_USER_ID, system_sa, 'issuer')
    global_user_state.add_service_account_token(
        token_id=data['token_id'],
        token_name='issuer',
        token_hash=data['token_hash'],
        creator_user_hash=constants.SKYPILOT_SYSTEM_USER_ID,
        service_account_user_id=system_sa)
    assert _admin_call(client, data['token']) == 200


def test_delete_user_deletes_their_tokens(client):
    _create_alice(client)
    alice_id = _alice_id()
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')

    r = client.post('/users/delete',
                    json={'user_id': alice_id},
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text
    # SA1's rows stay cached for the TTL; expire them.
    sa_token_cache.clear()

    for sa in (sa1, sa2):
        assert _user_call(client, sa['token']) == 401
        assert global_user_state.get_service_account_token(
            sa['token_id']) is None
        assert global_user_state.get_user(sa['service_account_user_id']) is None
    assert permission.permission_service.get_user_roles(
        sa1['service_account_user_id']) == []


def test_delete_user_blocked_by_a_service_account_resource(client, monkeypatch):
    _create_alice(client)
    alice_id = _alice_id()
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')
    busy = sa2['service_account_user_id']

    def _check(user_operations):
        if any(user_id == busy for user_id, _ in user_operations):
            raise ValueError(f'{busy} owns an active cluster')

    monkeypatch.setattr(resource_checker, 'check_no_active_resources_for_users',
                        _check)
    r = client.post('/users/delete',
                    json={'user_id': alice_id},
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 400, r.text
    assert busy in r.json()['detail']
    assert global_user_state.get_user(alice_id) is not None
    assert _admin_call(client, sa2['token']) == 200


def test_token_delete_takes_child_tokens_with_it(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')

    r = client.post('/users/service-account-tokens/delete',
                    json={'token_id': sa1['token_id']},
                    headers=_basic(ALICE, ALICE_PW))
    assert r.status_code == 200, r.text
    assert _tokens_of(_alice_id()) == []
    assert global_user_state.get_service_account_token(sa2['token_id']) is None
    assert global_user_state.get_user(sa2['service_account_user_id']) is None
    assert _user_call(client, sa2['token']) == 401


def _orphan_alice_token(client) -> dict:
    """An admin token whose creator was deleted before deletes took tokens."""
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    permission.permission_service.delete_user_and_record(_alice_id())
    return sa


def test_token_of_a_deleted_creator_refused(client):
    sa = _orphan_alice_token(client)
    r = client.get('/users/role', headers=_bearer(sa['token']))
    assert r.status_code == 401, r.text
    assert r.json()['detail'] == token_service.REVOKED_DETAIL


def _backdate_token(token_id: str, seconds: int) -> None:
    table = global_user_state.service_account_token_table
    with global_user_state._db_manager.get_engine().begin() as conn:
        conn.execute(
            sqlalchemy.update(table).where(table.c.token_id == token_id).values(
                created_at=table.c.created_at - seconds))


def test_recreated_creator_does_not_revive_old_token(client):
    sa = _orphan_alice_token(client)
    _backdate_token(sa['token_id'], 120)
    # Same name, so the same user id. As an admin, the role check passes.
    _create_alice(client)
    assert _user_call(client, sa['token']) == 401


def test_rows_without_created_at_are_not_refused(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    table = global_user_state.service_account_token_table
    with global_user_state._db_manager.get_engine().begin() as conn:
        conn.execute(
            sqlalchemy.update(table).where(
                table.c.token_id == sa['token_id']).values(created_at=None))
    assert _admin_call(client, sa['token']) == 200


def test_rotation_does_not_revive_old_token(client):
    sa = _orphan_alice_token(client)
    _backdate_token(sa['token_id'], 120)
    _create_alice(client)
    r = client.post('/users/service-account-tokens/rotate',
                    json={'token_id': sa['token_id']},
                    headers=_basic(ALICE, ALICE_PW))
    assert r.status_code == 400, r.text
    assert _user_call(client, sa['token']) == 401


@pytest.mark.parametrize('owner', ['person', 'service_account'])
def test_deleting_a_job_token_row_keeps_its_user(client, owner):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    owner_id = (_alice_id()
                if owner == 'person' else sa['service_account_user_id'])
    _, job_token_id = jobs_core._create_job_api_token(owner_id, 'train',
                                                      'dag-uuid-3')
    r = client.post('/users/service-account-tokens/delete',
                    json={'token_id': job_token_id},
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text
    assert global_user_state.get_service_account_token(job_token_id) is None
    assert global_user_state.get_user(owner_id) is not None
    assert _admin_call(client, sa['token']) == 200


def test_job_token_row_has_no_role_to_update(client):
    _create_alice(client)
    _, job_token_id = jobs_core._create_job_api_token(_alice_id(), 'train',
                                                      'dag-uuid-4')
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': job_token_id,
                        'role': 'viewer'
                    },
                    headers=_basic(ALICE, ALICE_PW))
    assert r.status_code == 400, r.text
    assert permission.permission_service.get_user_roles(
        _alice_id()) == ['admin']


def test_admin_cannot_raise_a_token_above_its_creator(client):
    _create_alice(client, role='user')
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci', role='user')
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': sa['token_id'],
                        'role': 'admin'
                    },
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 400, r.text
    assert permission.permission_service.get_user_roles(
        sa['service_account_user_id']) == ['user']


def test_update_role_of_orphaned_token_refused(client):
    sa = _orphan_alice_token(client)
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': sa['token_id'],
                        'role': 'user'
                    },
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 400, r.text
    assert 'no longer exists' in r.json()['detail']


def test_refusal_does_not_reload_the_policy(client, monkeypatch):
    # A client retrying a refused token must not cost a reload per request.
    _create_alice(client)
    token = _mint(client, _basic(ALICE, ALICE_PW), 'ci')['token']
    _set_alice_role(client, 'user')

    def _no_reload(*args, **kwargs):
        del args, kwargs
        raise AssertionError('reloaded on the request path')

    service = permission.permission_service
    monkeypatch.setattr(service, 'refresh_policy', _no_reload)
    monkeypatch.setattr(service, '_load_policy_no_lock', _no_reload)
    # A miss, then a hit.
    assert _admin_call(client, token) == 403
    assert _admin_call(client, token) == 403


@pytest.mark.parametrize('cached', [False, True])
def test_principal_unknown_to_this_process_is_read_first(
        client, monkeypatch, cached):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    if cached:
        assert _admin_call(client, sa['token']) == 200
    _set_alice_role(client, 'user')
    # This process missed the write that gave the account its role: only a
    # reload finds 'admin', and RBAC's own reload would then allow it.
    service = permission.permission_service
    service._ensure_enforcer().get_model().remove_policy(
        'g', 'g', [sa['service_account_user_id'], 'admin'])
    service._ensure_enforcer().build_role_links()
    monkeypatch.setattr(service._policy_version, 'loaded', None)
    assert not service.recognized_roles_in_memory(sa['service_account_user_id'])

    on_loop = _record_probes_on_the_loop(monkeypatch)
    assert _admin_call(client, sa['token']) == 403
    assert not on_loop, on_loop


def _record_probes_on_the_loop(monkeypatch) -> List[str]:
    """Principals whose roles were read with a possible reload on the loop."""
    service = permission.permission_service
    probing, on_loop = service.roles_probing_unknown, []

    def _probing(user_id):
        try:
            asyncio.get_running_loop()
            on_loop.append(user_id)
        except RuntimeError:
            pass
        return probing(user_id)

    monkeypatch.setattr(service, 'roles_probing_unknown', _probing)
    return on_loop


def test_cache_hit_reads_roles_without_probing(client, monkeypatch):
    # A reload landing between two reads on the loop must not make the
    # second one probe there.
    _create_alice(client)
    token = _mint(client, _basic(ALICE, ALICE_PW), 'ci')['token']
    assert _admin_call(client, token) == 200
    _set_alice_role(client, 'user')
    on_loop = _record_probes_on_the_loop(monkeypatch)
    assert _admin_call(client, token) == 403
    assert not on_loop, on_loop


@pytest.mark.parametrize('extra,status', [('viewer', 403), ('user', 200)])
def test_token_holding_two_roles_counts_as_rbac_does(client, extra, status):
    # RBAC lets admin win over viewer only; with 'user' the blocklist applies.
    _create_alice(client, role='user')
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci', role='user')
    service = permission.permission_service
    service.update_role(sa['service_account_user_id'], 'admin')
    service._ensure_enforcer().add_grouping_policy(
        sa['service_account_user_id'], extra)
    assert sorted(service.roles_in_memory(
        sa['service_account_user_id'])) == ['admin', extra]
    assert _admin_call(client, sa['token']) == 403
    assert _user_call(client, sa['token']) == status


@pytest.mark.parametrize('child_busy', [False, True])
def test_token_row_of_a_deleted_account_can_be_deleted(client, monkeypatch,
                                                       child_busy):
    _create_alice(client)
    ci = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    deploy = _mint(client, _bearer(ci['token']), 'deploy')
    child = deploy['service_account_user_id']
    # E.g. deleted through /users/delete before deletes took tokens.
    permission.permission_service.delete_user_and_record(
        ci['service_account_user_id'])
    if child_busy:

        def _check(user_operations):
            if any(user_id == child for user_id, _ in user_operations):
                raise ValueError(f'{child} owns an active cluster')

        monkeypatch.setattr(resource_checker,
                            'check_no_active_resources_for_users', _check)
    r = client.post('/users/service-account-tokens/delete',
                    json={'token_id': ci['token_id']},
                    headers=_basic(ALICE, ALICE_PW))
    if child_busy:
        assert r.status_code == 400, r.text
        assert child in r.json()['detail']
        assert _tokens_of(_alice_id()) == [ci['token_id']]
        assert global_user_state.get_user(child) is not None
        return
    assert r.status_code == 200, r.text
    assert _tokens_of(_alice_id()) == []
    # The account below it goes too, rather than losing its only link.
    assert global_user_state.get_service_account_token(
        deploy['token_id']) is None
    assert global_user_state.get_user(child) is None


def test_chain_too_deep_to_check_is_not_created(client):
    _create_alice(client)
    headers = _basic(ALICE, ALICE_PW)
    for depth in range(1, token_service.MAX_CHAIN_DEPTH + 1):
        token = _mint(client, headers, f'sa{depth}')['token']
        headers = _bearer(token)
    # The deepest account the walk accepts still works...
    assert _user_call(client, token) == 200
    # ...and cannot create one it would refuse.
    r = client.post('/users/service-account-tokens',
                    json={
                        'token_name': 'too_deep',
                        'expires_in_days': 0,
                        'role': 'admin'
                    },
                    headers=headers)
    assert r.status_code == 400, r.text
    assert global_user_state.get_user_by_name('too_deep') == []
