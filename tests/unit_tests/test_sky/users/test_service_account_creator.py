"""Service accounts are independent of their creators once created.

A creator whose role is now below an account's cannot manage it. Real SQLite,
real casbin policy and the server's auth middlewares.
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


def _delete_token(client, token_id: str, headers: dict):
    return client.post('/users/service-account-tokens/delete',
                       json={'token_id': token_id},
                       headers=headers)


def _manage(client, token_id: str, headers: dict, role: str = 'user') -> dict:
    """Status of each management call on `token_id`, as `headers`. The role
    update sets `role`: lowering, so it is not refused for granting admin."""
    calls = {
        'get-role': {},
        'update-role': {
            'role': role
        },
        'rotate': {},
    }
    return {
        path: client.post(f'/users/service-account-tokens/{path}',
                          json={
                              'token_id': token_id,
                              **body
                          },
                          headers=headers).status_code
        for path, body in calls.items()
    }


def test_demoted_creator_cannot_manage_an_account_above_them(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    alice = _basic(ALICE, ALICE_PW)
    _set_alice_role(client, 'user')
    # Rotating would hand alice a fresh admin token.
    assert _manage(client, sa['token_id'], alice) == {
        'get-role': 200,
        'update-role': 403,
        'rotate': 403,
    }
    r = _delete_token(client, sa['token_id'], alice)
    assert r.status_code == 403, r.text
    assert r.json()['detail'] == (
        'Only admins can delete tokens with a higher role than yours.')
    # The account itself keeps working, and an admin still manages it.
    assert _admin_call(client, sa['token']) == 200
    rotated = client.post('/users/service-account-tokens/rotate',
                          json={'token_id': sa['token_id']},
                          headers=_basic(ROOT, ROOT_PW))
    assert rotated.status_code == 200, rotated.text
    assert _admin_call(client, rotated.json()['token']) == 200

    _set_alice_role(client, 'admin')
    assert _manage(client, sa['token_id'], alice, role='admin') == {
        'get-role': 200,
        'update-role': 200,
        'rotate': 200,
    }


def test_creator_manages_an_account_at_their_role(client):
    _create_alice(client, role='user')
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci', role='user')
    r = client.post('/users/service-account-tokens/rotate',
                    json={'token_id': sa['token_id']},
                    headers=_basic(ALICE, ALICE_PW))
    assert r.status_code == 200, r.text
    assert _delete_token(client, sa['token_id'],
                         _basic(ALICE, ALICE_PW)).status_code == 200


def test_recreated_creator_with_a_lower_role_cannot_take_over(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    _delete_alice(client)
    # Same name, so the same user id, and so the old account's creator.
    _create_alice(client, role='user')
    assert _manage(client, sa['token_id'], _basic(ALICE, ALICE_PW)) == {
        'get-role': 200,
        'update-role': 403,
        'rotate': 403,
    }
    assert _admin_call(client, sa['token']) == 200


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
    assert global_user_state.get_service_account_creator(
        sa_id).id == _alice_id()


def test_orphaned_row_can_be_deleted(client):
    _create_alice(client)
    sa = _mint(client, _basic(ALICE, ALICE_PW), 'ci')
    # Older builds deleted an account's user but left its token row.
    permission.permission_service.delete_user_and_record(
        sa['service_account_user_id'])
    assert _delete_token(client, sa['token_id'],
                         _basic(ALICE, ALICE_PW)).status_code == 200
    assert global_user_state.get_service_account_token(sa['token_id']) is None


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


@pytest.mark.parametrize('caller', [(ROOT, ROOT_PW), (ALICE, ALICE_PW)])
def test_job_token_role_update_keeps_its_owners_role(client, caller):
    _create_alice(client)
    _, job_token_id = jobs_core._create_job_api_token(_alice_id(), 'train',
                                                      'dag-uuid-7')
    r = client.post('/users/service-account-tokens/update-role',
                    json={
                        'token_id': job_token_id,
                        'role': 'user'
                    },
                    headers=_basic(*caller))
    assert r.status_code == 400, r.text
    assert permission.permission_service.get_user_roles(
        _alice_id()) == ['admin']
