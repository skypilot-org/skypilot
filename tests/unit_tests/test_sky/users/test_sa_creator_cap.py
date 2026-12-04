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


def test_failing_predicate_does_not_let_the_account_through(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _set_alice_role(client, 'user')

    def _broken(user_id):
        raise RuntimeError(f'identity provider down for {user_id}')

    token_service.register_creator_inactive_predicate(_broken)
    assert _admin_call(client, sa['token']) not in (200, 403)
    assert _user_call(client, sa['token']) != 200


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
    assert r.json()['detail'] == token_service.CHAIN_TOO_DEEP_DETAIL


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
