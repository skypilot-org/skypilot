"""A service account is refused while it outranks a live creator above it.

Service accounts outlive their creators. Real SQLite, real casbin policy and
the server's auth middlewares.
"""
# pylint: disable=protected-access,redefined-outer-name
import asyncio
import base64
import sys

import fastapi
from fastapi import testclient
import pytest
import sqlalchemy

from sky import global_user_state
from sky import models
from sky.jobs import utils as jobs_utils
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
    monkeypatch.setattr(token_service, '_creator_inactive_predicates', [])
    monkeypatch.setenv(constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS, 'true')
    monkeypatch.setattr(resource_checker, 'check_no_active_resources_for_users',
                        lambda user_operations: None)
    sa_token_cache.clear()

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
    previous_policy = asyncio.get_event_loop_policy()
    if sys.version_info < (3, 10):
        asyncio.set_event_loop_policy(_LoopPerThreadPolicy())
    try:
        yield testclient.TestClient(app)
    finally:
        asyncio.set_event_loop_policy(previous_policy)
        sa_token_cache.clear()
        engine.dispose()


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


def _delete_alice(client) -> None:
    r = client.post('/users/delete',
                    json={'user_id': _alice_id()},
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text
    # The chain is cached for the TTL; expire it.
    sa_token_cache.clear()


def _mint(client,
          headers: dict,
          name: str,
          role: str = 'admin',
          expires_in_days: int = 0) -> dict:
    r = client.post('/users/service-account-tokens',
                    json={
                        'token_name': name,
                        'expires_in_days': expires_in_days,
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


def test_demoted_creator_caps_the_account_until_fixed(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    assert _admin_call(client, sa['token']) == 200

    _set_alice_role(client, 'user')
    r = client.get('/users/export', headers=_bearer(sa['token']))
    assert r.status_code == 403, r.text
    assert "exceeds its creator's current role 'user'" in r.json()['detail']
    # Refused outright, not only on admin endpoints.
    assert _user_call(client, sa['token']) == 403

    _set_alice_role(client, 'admin')
    assert _admin_call(client, sa['token']) == 200

    _set_alice_role(client, 'user')
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': sa['token_id'],
                        'role': 'user'
                    },
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text
    assert _user_call(client, sa['token']) == 200


def test_demotion_reaches_down_a_chain(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')
    assert _admin_call(client, sa2['token']) == 200
    # SA1 is still an admin; only alice, above it, was demoted.
    _set_alice_role(client, 'user')
    assert _admin_call(client, sa2['token']) == 403


def test_job_token_of_a_service_account_follows_its_creator(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    # A managed job the SA launches carries a token whose creator is the SA.
    job_token, _ = jobs_core._create_job_api_token(
        sa['service_account_user_id'], 'train', 'dag-uuid-1')
    assert _admin_call(client, job_token) == 200
    _set_alice_role(client, 'user')
    assert _admin_call(client, job_token) == 403


def test_person_and_system_tokens_are_not_capped(client):
    _create_alice(client, role='user')
    job_token, _ = jobs_core._create_job_api_token(_alice_id(), 'train',
                                                   'dag-uuid-2')
    assert _user_call(client, job_token) == 200

    system_sa = 'sa-system0001'
    global_user_state.add_or_update_user(
        models.User(id=system_sa, name='issuer'))
    # The internal viewer exists, so only the exemption ends the walk.
    assert global_user_state.get_user(
        constants.SKYPILOT_SYSTEM_VIEWER_USER_ID) is not None
    permission.permission_service.update_role(system_sa, 'admin')
    data = token_service.token_service.create_token(
        constants.SKYPILOT_SYSTEM_VIEWER_USER_ID, system_sa, 'issuer')
    global_user_state.add_service_account_token(
        token_id=data['token_id'],
        token_name='issuer',
        token_hash=data['token_hash'],
        creator_user_hash=constants.SKYPILOT_SYSTEM_VIEWER_USER_ID,
        service_account_user_id=system_sa)
    assert _admin_call(client, data['token']) == 200


def test_deleted_creator_ends_the_chain(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _set_alice_role(client, 'user')
    assert _admin_call(client, sa['token']) == 403
    _delete_alice(client)
    assert _admin_call(client, sa['token']) == 200


def test_recreated_creator_with_a_lower_role_caps_the_account(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _delete_alice(client)
    # Same name, so the same user id.
    _create_alice(client, role='user')
    sa_token_cache.clear()
    assert _admin_call(client, sa['token']) == 403


def test_inactive_creator_ends_the_chain(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _set_alice_role(client, 'user')
    inactive = []
    token_service.register_creator_inactive_predicate(
        lambda user_id: user_id in inactive)
    assert _admin_call(client, sa['token']) == 403
    inactive.append(_alice_id())
    sa_token_cache.clear()
    assert _admin_call(client, sa['token']) == 200


def test_inactive_service_account_does_not_end_the_chain(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')
    _set_alice_role(client, 'user')
    token_service.register_creator_inactive_predicate(
        lambda user_id: user_id == sa1['service_account_user_id'])
    # Alice, above sa1, still caps sa2.
    r = client.get('/users/export', headers=_bearer(sa2['token']))
    assert r.status_code == 403, r.text
    assert "creator's current role 'user'" in r.json()['detail']


def test_role_above_a_creator_is_rejected_when_set(client):
    _create_alice(client, role='user')
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci', role='user')
    sa_id = sa['service_account_user_id']
    root = _basic(ROOT, ROOT_PW)
    for path, body in (
        ('/users/service-account-tokens/update-role', {
            'token_id': sa['token_id'],
            'role': 'admin'
        }),
        ('/users/update', {
            'user_id': sa_id,
            'role': 'admin'
        }),
    ):
        r = client.post(path, json=body, headers=root)
        assert r.status_code == 400, (path, r.text)
        assert "current role 'user'" in r.json()['detail']
    r = client.post('/users/batch_update',
                    json={
                        'user_ids': [sa_id],
                        'role': 'admin'
                    },
                    headers=root)
    assert r.status_code == 200, r.text
    assert [f['user_id'] for f in r.json()['failed']] == [sa_id]
    assert permission.permission_service.get_user_roles(sa_id) == ['user']

    _set_alice_role(client, 'admin')
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': sa['token_id'],
                        'role': 'admin'
                    },
                    headers=root)
    assert r.status_code == 200, r.text
    assert _admin_call(client, sa['token']) == 200


def test_failing_predicate_does_not_let_the_account_through(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _set_alice_role(client, 'user')

    def _broken(user_id):
        raise RuntimeError(f'identity provider down for {user_id}')

    token_service.register_creator_inactive_predicate(_broken)
    r = client.get('/users/role', headers=_bearer(sa['token']))
    assert r.status_code == 403, r.text
    assert r.json()['detail'] == token_service.CHAIN_UNVERIFIED_DETAIL


def test_predicates_do_not_run_on_a_cache_hit(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    calls = []

    def _record(user_id):
        calls.append(user_id)
        return False

    token_service.register_creator_inactive_predicate(_record)
    assert _admin_call(client, sa['token']) == 200
    assert calls == [_alice_id()]
    assert _admin_call(client, sa['token']) == 200
    assert calls == [_alice_id()]


def test_chain_deeper_than_the_limit_is_refused(client):
    _create_alice(client)
    headers = _basic(ALICE, ALICE_PW)
    for depth in range(1, token_service.MAX_CHAIN_DEPTH + 2):
        token = _mint(client, headers, f'sa{depth}')['token']
        if depth == token_service.MAX_CHAIN_DEPTH:
            assert _admin_call(client, token) == 200
        headers = _bearer(token)
    r = client.get('/users/role', headers=headers)
    assert r.status_code == 403, r.text
    assert r.json()['detail'] == token_service.CHAIN_UNVERIFIED_DETAIL


def test_deleting_a_user_keeps_their_service_accounts(client):
    _create_alice(client)
    alice_id = _alice_id()
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    job_token, job_token_id = jobs_core._create_job_api_token(
        alice_id, 'train', 'dag-uuid-3')
    _delete_alice(client)

    assert global_user_state.get_service_account_token(job_token_id) is None
    assert _user_call(client, job_token) == 401
    assert global_user_state.get_service_account_token(
        sa['token_id']) is not None
    assert global_user_state.get_user(sa['service_account_user_id'])
    assert _admin_call(client, sa['token']) == 200


def test_deleting_a_service_account_through_its_token(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    r = client.post('/users/service-account-tokens/delete',
                    json={'token_id': sa['token_id']},
                    headers=_basic(ALICE, ALICE_PW))
    assert r.status_code == 200, r.text
    assert global_user_state.get_service_account_token(sa['token_id']) is None
    assert global_user_state.get_user(sa['service_account_user_id']) is None


def test_creator_holding_admin_and_viewer_counts_as_admin(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    permission.permission_service._ensure_enforcer().add_grouping_policy(
        _alice_id(), 'viewer')
    assert sorted(permission.permission_service.roles_in_memory(
        _alice_id())) == ['admin', 'viewer']
    assert _admin_call(client, sa['token']) == 200


@pytest.mark.parametrize('cached', [False, True])
def test_creator_unknown_to_this_process_is_read_first(client, monkeypatch,
                                                       cached):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    if cached:
        assert _admin_call(client, sa['token']) == 200
    # This process missed alice's role: only a reload finds 'admin'.
    service = permission.permission_service
    service._ensure_enforcer().get_model().remove_policy(
        'g', 'g', [_alice_id(), 'admin'])
    service._ensure_enforcer().build_role_links()
    monkeypatch.setattr(service._policy_version, 'loaded', None)
    assert not service.recognized_roles_in_memory(_alice_id())
    assert _admin_call(client, sa['token']) == 200


def test_creator_with_no_role_in_this_process_is_not_trusted_on_a_hit(
        client, monkeypatch):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    assert _admin_call(client, sa['token']) == 200
    _set_alice_role(client, 'user')
    # Another worker demoted alice; this one has no role for her at all.
    service = permission.permission_service
    service._ensure_enforcer().get_model().remove_policy(
        'g', 'g', [_alice_id(), 'user'])
    service._ensure_enforcer().build_role_links()
    monkeypatch.setattr(service._policy_version, 'loaded', None)
    assert not service.recognized_roles_in_memory(_alice_id())
    # Refused either way; the [cached] case above pins the DB read.
    assert _admin_call(client, sa['token']) == 403


def test_job_token_row_is_not_the_defining_row(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    sa_id = sa['service_account_user_id']
    _, job_token_id = jobs_core._create_job_api_token(sa_id, 'train',
                                                      'dag-uuid-4')
    # Older than the defining row, so ordering alone would pick it.
    table = global_user_state.service_account_token_table
    with global_user_state._db_manager.get_engine().begin() as conn:
        conn.execute(
            sqlalchemy.update(table).where(
                table.c.token_id == job_token_id).values(created_at=0))
    row = global_user_state.get_defining_service_account_token(sa_id)
    assert row['token_id'] == sa['token_id']
    assert token_service.load_creator_chain(sa_id) == [_alice_id()]
    assert _admin_call(client, sa['token']) == 200


def test_session_check_shares_the_bearer_cache(client, monkeypatch):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    sa_id = sa['service_account_user_id']
    loads = []
    real = token_service.load_creator_chain
    monkeypatch.setattr(
        token_service, 'load_creator_chain',
        lambda principal_id: loads.append(principal_id) or real(principal_id))
    assert _admin_call(client, sa['token']) == 200
    assert loads == [sa_id]

    async def _check():
        return await sa_token_cache.service_account_refusal(sa_id)

    assert asyncio.run(_check()) is None
    _set_alice_role(client, 'user')
    assert 'exceeds' in asyncio.run(_check())
    assert loads == [sa_id]
    sa_token_cache.clear()
    assert 'exceeds' in asyncio.run(_check())
    assert loads == [sa_id, sa_id]


def _delete_token(client, token_id: str, headers: dict):
    return client.post('/users/service-account-tokens/delete',
                       json={'token_id': token_id},
                       headers=headers)


def test_service_account_with_children_cannot_be_deleted(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')
    # sa1's own job token is not a child.
    jobs_core._create_job_api_token(sa1['service_account_user_id'], 'train',
                                    'dag-uuid-5')
    _set_alice_role(client, 'user')
    assert _admin_call(client, sa2['token']) == 403

    for headers in (_basic(ALICE, ALICE_PW), _basic(ROOT, ROOT_PW)):
        r = _delete_token(client, sa1['token_id'], headers)
        assert r.status_code == 400, r.text
        assert 'sa2' in r.json()['detail']
    r = client.post('/users/delete',
                    json={'user_id': sa1['service_account_user_id']},
                    headers=_basic(ROOT, ROOT_PW))
    assert r.status_code == 400, r.text
    sa_token_cache.clear()
    assert _admin_call(client, sa2['token']) == 403

    assert _delete_token(client, sa2['token_id'],
                         _basic(ROOT, ROOT_PW)).status_code == 200
    assert _delete_token(client, sa1['token_id'],
                         _basic(ALICE, ALICE_PW)).status_code == 200
    assert global_user_state.get_user(sa1['service_account_user_id']) is None


@pytest.mark.parametrize('owner', ['person', 'service_account'])
def test_deleting_a_job_token_keeps_its_owner(client, owner):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    owner_id = (_alice_id()
                if owner == 'person' else sa['service_account_user_id'])
    _, job_token_id = jobs_core._create_job_api_token(owner_id, 'train',
                                                      'dag-uuid-6')
    r = _delete_token(client, job_token_id, _basic(ROOT, ROOT_PW))
    assert r.status_code == 200, r.text
    assert global_user_state.get_service_account_token(job_token_id) is None
    assert global_user_state.get_user(owner_id) is not None
    assert _admin_call(client, sa['token']) == 200


def test_orphaned_child_row_does_not_block_its_parent(client):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2')
    # Older builds deleted an account's user but left its token row.
    permission.permission_service.delete_user_and_record(
        sa2['service_account_user_id'])
    assert global_user_state.get_child_service_account_tokens(
        sa1['service_account_user_id']) == []

    assert _delete_token(client, sa1['token_id'],
                         _basic(ALICE, ALICE_PW)).status_code == 200
    assert global_user_state.get_user(sa1['service_account_user_id']) is None
    # The orphan row itself can be deleted too.
    assert _delete_token(client, sa2['token_id'],
                         _basic(ROOT, ROOT_PW)).status_code == 200
    assert global_user_state.get_service_account_token(sa2['token_id']) is None


def test_cache_hit_with_known_roles_stays_on_the_loop(client, monkeypatch):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    calls = []
    real = token_service.role_refusal
    monkeypatch.setattr(
        token_service, 'role_refusal',
        lambda principal_id, creators: calls.append(principal_id) or real(
            principal_id, creators))
    assert _admin_call(client, sa['token']) == 200
    assert len(calls) == 1
    assert _admin_call(client, sa['token']) == 200
    _set_alice_role(client, 'user')
    assert _admin_call(client, sa['token']) == 403
    assert len(calls) == 1


def _expire(token_id: str) -> None:
    table = global_user_state.service_account_token_table
    with global_user_state._db_manager.get_engine().begin() as conn:
        conn.execute(
            sqlalchemy.update(table).where(table.c.token_id == token_id).values(
                expires_at=1))


def test_expired_job_shaped_defining_row_is_not_swept(client):
    _create_alice(client, role='user')
    sa1 = _mint(client,
                _basic(ALICE, ALICE_PW),
                'managed-job-x-0123abcd',
                role='user',
                expires_in_days=1)
    sa2 = _mint(client, _bearer(sa1['token']), 'keeper', role='user')
    _, job_token_id = jobs_core._create_job_api_token(
        sa1['service_account_user_id'], 'x', '4567abcd-dag')
    _set_alice_role(client, 'viewer')
    assert _user_call(client, sa2['token']) == 403
    _expire(sa1['token_id'])
    _expire(job_token_id)
    # Only SA1's own job token goes; the row that defines SA1 stays.
    assert jobs_utils.cleanup_expired_api_access_tokens() == 1
    assert global_user_state.get_service_account_token(job_token_id) is None
    assert global_user_state.get_service_account_token(sa1['token_id'])
    sa_token_cache.clear()
    assert _user_call(client, sa2['token']) == 403


def test_live_creator_without_a_defining_row_is_refused(client):
    _create_alice(client, role='user')
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1', role='user')
    sa2 = _mint(client, _bearer(sa1['token']), 'sa2', role='user')
    _set_alice_role(client, 'viewer')
    table = global_user_state.service_account_token_table
    with global_user_state._db_manager.get_engine().begin() as conn:
        conn.execute(
            sqlalchemy.delete(table).where(table.c.token_id == sa1['token_id']))
    sa_token_cache.clear()
    r = client.get('/users/role', headers=_bearer(sa2['token']))
    assert r.status_code == 403, r.text
    assert r.json()['detail'] == token_service.CHAIN_UNVERIFIED_DETAIL
    assert token_service.service_account_refusal(
        sa2['service_account_user_id']) == (
            token_service.CHAIN_UNVERIFIED_DETAIL)


def test_principal_without_a_defining_row_is_refused(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    sa_id = sa['service_account_user_id']
    job_token, _ = jobs_core._create_job_api_token(sa_id, 'train',
                                                   '89abcdef-dag')
    assert _user_call(client, job_token) == 200
    table = global_user_state.service_account_token_table
    with global_user_state._db_manager.get_engine().begin() as conn:
        conn.execute(
            sqlalchemy.delete(table).where(table.c.token_id == sa['token_id']))
    sa_token_cache.clear()
    r = client.get('/users/role', headers=_bearer(job_token))
    assert r.status_code == 403, r.text
    assert r.json()['detail'] == token_service.CHAIN_UNVERIFIED_DETAIL


def test_child_minted_while_its_creator_is_deleted_is_refused(
        client, monkeypatch):
    _create_alice(client)
    sa1 = _mint(client, _basic(ALICE, ALICE_PW), 'sa1')
    real = global_user_state.get_child_service_account_tokens
    minted = {}

    def interleaved(user_hash):
        rows = real(user_hash)
        if not minted:
            # SA1 mints a child after the children check, before its delete.
            minted['sa2'] = _mint(client, _bearer(sa1['token']), 'sa2')
        return rows

    monkeypatch.setattr(global_user_state, 'get_child_service_account_tokens',
                        interleaved)
    assert _delete_token(client, sa1['token_id'],
                         _basic(ALICE, ALICE_PW)).status_code == 200
    assert global_user_state.get_user(sa1['service_account_user_id']) is None
    sa_token_cache.clear()
    r = client.get('/users/role', headers=_bearer(minted['sa2']['token']))
    assert r.status_code == 403, r.text
    assert r.json()['detail'] == token_service.CHAIN_UNVERIFIED_DETAIL
