"""Recipe requests run as the signed-in user, not the one the body names."""
# pylint: disable=protected-access,redefined-outer-name
import base64
from typing import Any, List

import fastapi
from fastapi import testclient
import pytest
import sqlalchemy

from sky import global_user_state
from sky import models
from sky.recipes import core as recipes_core
from sky.recipes import db as recipes_db
from sky.recipes import server as recipes_server
from sky.server import common as server_common
from sky.server import server
from sky.server.requests import executor
from sky.skylet import constants
from sky.users import permission
from sky.utils.db import migration_utils

ALICE_ID, BOB_ID = 'a11ce001', 'b0b00002'


def _basic(user: str, password: str) -> dict:
    raw = base64.b64encode(f'{user}:{password}'.encode()).decode()
    return {'Authorization': f'Basic {raw}'}


@pytest.fixture
def setup(tmp_path, monkeypatch):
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

    recipes_engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path}/r.db')
    recipes_db.Base.metadata.create_all(recipes_engine)
    monkeypatch.setattr(recipes_db._db_manager, '_engine', recipes_engine)

    for user_id, name in ((ALICE_ID, 'alice'), (BOB_ID, 'bob')):
        global_user_state.add_or_update_user(
            models.User(id=user_id,
                        name=name,
                        password=server_common.crypt_ctx.hash(name + '-pw'),
                        user_type=models.UserType.BASIC.value))
        service.update_role(user_id, 'user')
    recipes_db.create_recipe(name='alice-train',
                             content='run: echo hi\n',
                             recipe_type=recipes_db.RecipeType.CLUSTER,
                             user_id=ALICE_ID,
                             user_name='alice')

    # The request as the worker would receive it.
    captured: List[Any] = []

    async def _capture(request_id, request_name, request_body, func,
                       request_cluster_name, schedule_type, user_id):
        del request_id, request_name, request_cluster_name, schedule_type
        captured.append((user_id, request_body, func))

    async def _no_schedule(*args, **kwargs):
        del args, kwargs

    monkeypatch.setattr(executor, '_create_request_async', _capture)
    monkeypatch.setattr(executor, 'schedule_prepared_request', _no_schedule)

    app = fastapi.FastAPI()
    app.include_router(recipes_server.router, prefix='/recipes')
    app.add_middleware(server.RBACMiddleware)
    app.add_middleware(server.BasicAuthMiddleware)
    app.add_middleware(server.InitializeRequestAuthUserMiddleware)
    app.add_middleware(server.RequestIDMiddleware)
    yield testclient.TestClient(app), captured
    engine.dispose()
    recipes_engine.dispose()


def test_delete_runs_as_signed_in_user(setup):
    client, captured = setup
    # Bob is signed in; the body names alice.
    r = client.post('/recipes/delete',
                    json={
                        'recipe_name': 'alice-train',
                        'env_vars': {
                            constants.USER_ID_ENV_VAR: ALICE_ID,
                            constants.USER_ENV_VAR: 'alice',
                        },
                    },
                    headers=_basic('bob', 'bob-pw'))
    assert r.status_code == 200, r.text
    (request_user_id, body, func), = captured
    assert func is recipes_core.delete_recipe
    assert request_user_id == BOB_ID

    # What the worker runs: alice's recipe is not bob's to delete.
    assert func(**body.to_kwargs()) is False
    assert recipes_db.get_recipe('alice-train') is not None


def test_get_list_runs_as_signed_in_user(setup):
    client, captured = setup
    r = client.get('/recipes', headers=_basic('bob', 'bob-pw'))
    assert r.status_code == 200, r.text
    (request_user_id, body, func), = captured
    assert func is recipes_core.list_recipes
    assert request_user_id == BOB_ID
    assert body.to_kwargs()['user_id'] == BOB_ID


def test_create_records_signed_in_user_as_author(setup):
    client, captured = setup
    # Bob is signed in; the body names alice as the author.
    r = client.post('/recipes/create',
                    json={
                        'name': 'bob-train',
                        'content': 'run: echo hi\n',
                        'recipe_type': 'cluster',
                        'owner_name': 'alice',
                    },
                    headers=_basic('bob', 'bob-pw'))
    assert r.status_code == 200, r.text
    (request_user_id, body, func), = captured
    assert func is recipes_core.create_recipe
    assert request_user_id == BOB_ID
    kwargs = body.to_kwargs()
    assert (kwargs['user_id'], kwargs['user_name']) == (BOB_ID, 'bob')
