"""Idempotency keys on jobs.launch and exec, and their withdrawal.

The HTTP tests go through the real app (middlewares, endpoints, executor) on
a real request store; only the hand-off to the request queue is recorded
instead of run.
"""
# pylint: disable=protected-access,redefined-outer-name
import asyncio
import json
from typing import List, Optional
from unittest import mock
import uuid

from fastapi.testclient import TestClient
import pytest

from sky import exceptions
from sky import models
from sky.client import common as client_common
from sky.jobs import utils as managed_jobs_utils
from sky.server import caller_usage
from sky.server import constants as server_constants
from sky.server import server
from sky.server import versions
from sky.server.requests import executor
from sky.server.requests import idempotency
from sky.server.requests import payloads
from sky.server.requests import request_names
from sky.server.requests import requests as requests_lib
from sky.skylet import constants
from sky.usage import constants as usage_constants

_HEADER = server_constants.IDEMPOTENCY_KEY_HEADER
_ALICE = 'abcd1234'
_BOB = 'beef5678'


def _env(user_id: str):
    return {constants.USER_ID_ENV_VAR: user_id, constants.USER_ENV_VAR: user_id}


def _launch_body(user_id: str = _ALICE,
                 run: str = 'echo hi') -> payloads.JobsLaunchBody:
    return payloads.JobsLaunchBody(task=f'run: {run}\n',
                                   name='train',
                                   env_vars=_env(user_id))


def _exec_body(user_id: str = _ALICE) -> payloads.ExecBody:
    return payloads.ExecBody(task='run: echo hi\n',
                             cluster_name='c1',
                             env_vars=_env(user_id))


def _json(body: payloads.RequestBody):
    return json.loads(body.model_dump_json())


def _keyed_id(name: str, user_id: str, key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([name, user_id, key])))


class _Queue:
    """Records what the executor hands to the request queue."""

    def __init__(self):
        self.request_ids: List[str] = []
        self.precondition_request_ids: List[Optional[str]] = []

    async def schedule_prepared_request(self,
                                        request_task,
                                        ignore_return_value=False,
                                        precondition=None,
                                        retryable=False,
                                        in_process=False):
        del ignore_return_value, retryable, in_process
        self.request_ids.append(request_task.request_id)
        self.precondition_request_ids.append(
            precondition.request_id if precondition is not None else None)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    monkeypatch.setattr(server_constants, 'API_SERVER_REQUEST_DB_PATH',
                        str(tmp_path / 'requests.db'))
    monkeypatch.setattr(server_constants, 'REQUEST_LOG_PATH_PREFIX',
                        str(log_dir))
    monkeypatch.setattr(requests_lib, '_DB', None)
    monkeypatch.setattr(executor, '_execution_policy', None)
    monkeypatch.setattr(managed_jobs_utils, 'is_consolidation_mode',
                        lambda: True)
    recorded = _Queue()
    monkeypatch.setattr(executor, 'schedule_prepared_request',
                        recorded.schedule_prepared_request)
    yield recorded
    requests_lib._cleanup()


@pytest.fixture
def client(queue):
    del queue
    return TestClient(server.app)


def _post(client, path, body, key=None):
    headers = {} if key is None else {_HEADER: key}
    return client.post(path, json=_json(body), headers=headers)


def _launch(client, key=None, body=None):
    return _post(client, '/jobs/launch', body or _launch_body(), key)


def _withdraw_launch(client, key, user_id=_ALICE):
    return _post(client, '/jobs/launch/withdraw',
                 payloads.RequestBody(env_vars=_env(user_id)), key)


def _request_id(response) -> str:
    return response.headers['X-Skypilot-Request-ID']


def _stored(request_id: str) -> Optional[requests_lib.Request]:
    return requests_lib.get_request(request_id)


def test_a_keyed_launch_is_recorded_under_the_derived_id(client, queue):
    key = str(uuid.uuid4())
    response = _launch(client, key)
    assert response.status_code == 200
    request_id = _keyed_id('sky.jobs.launch', _ALICE, key)
    assert _request_id(response) == request_id
    assert queue.request_ids == [request_id]
    stored = _stored(request_id)
    assert stored.status == requests_lib.RequestStatus.PENDING
    assert stored.user_id == _ALICE


def test_a_replayed_launch_returns_the_recorded_request(client, queue):
    key = str(uuid.uuid4())
    first = _launch(client, key)
    replays = [_launch(client, key) for _ in range(3)]
    assert {_request_id(r) for r in replays} == {_request_id(first)}
    assert all(r.status_code == 200 for r in replays)
    assert queue.request_ids == [_request_id(first)]


def test_a_key_reused_with_other_arguments_is_refused(client, queue):
    key = str(uuid.uuid4())
    _launch(client, key)
    response = _launch(client, key, _launch_body(run='echo other'))
    assert response.status_code == 409
    assert 'different arguments' in response.json()['detail']
    assert len(queue.request_ids) == 1


@pytest.mark.parametrize('change', [
    {
        'file_mounts_blob_id': 'other-upload'
    },
    {
        'override_skypilot_config': {
            'active_workspace': 'other'
        }
    },
])
def test_a_key_reused_with_other_uploads_or_config_is_refused(
        client, queue, change):
    key = str(uuid.uuid4())
    _launch(client, key)
    response = _launch(
        client, key,
        payloads.JobsLaunchBody(**{
            **_launch_body().model_dump(),
            **change
        }))
    assert response.status_code == 409
    assert len(queue.request_ids) == 1


def test_a_replay_from_a_restarted_client_returns_the_request(client, queue):
    """The caller's context, e.g. its usage run ID and entrypoint, changes
    when the client restarts; only the request's arguments must match."""
    key = str(uuid.uuid4())
    first = _launch(client, key)
    restarted = _launch_body()
    restarted.env_vars[usage_constants.USAGE_RUN_ID_ENV_VAR] = 'another-run'
    restarted.entrypoint_command = 'another command'
    client.headers.update({
        server_constants.API_VERSION_HEADER: str(server_constants.API_VERSION),
        server_constants.VERSION_HEADER: '1.0.0-dev0',
    })
    replay = _launch(client, key, restarted)
    assert replay.status_code == 200
    assert _request_id(replay) == _request_id(first)
    assert queue.request_ids == [_request_id(first)]


def test_another_user_never_reaches_the_request_of_a_key(client, queue):
    """The ID is namespaced by the caller: the same key is a different request
    for another user, and their withdrawal cannot fence the first user's."""
    key = str(uuid.uuid4())
    alice = _launch(client, key)
    bob_withdrawal = _withdraw_launch(client, key, user_id=_BOB)
    assert bob_withdrawal.json()['withdrawn'] is True
    assert bob_withdrawal.json()['request_id'] != _request_id(alice)
    replay = _launch(client, key)
    assert replay.status_code == 200
    assert _request_id(replay) == _request_id(alice)
    bob = _launch(client, key, _launch_body(user_id=_BOB))
    assert bob.status_code == 409
    assert queue.request_ids == [_request_id(alice)]


def test_a_launch_after_its_withdrawal_is_refused_and_never_queued(
        client, queue):
    key = str(uuid.uuid4())
    request_id = _keyed_id('sky.jobs.launch', _ALICE, key)
    withdrawal = _withdraw_launch(client, key)
    assert withdrawal.status_code == 200
    assert withdrawal.json() == {
        'request_id': request_id,
        'withdrawn': True,
        'status': 'CANCELLED',
    }
    assert _request_id(withdrawal) == request_id
    late = _launch(client, key)
    assert late.status_code == 409
    assert 'withdrawn' in late.json()['detail']
    assert queue.request_ids == []
    placeholder = _stored(request_id)
    assert placeholder.status == requests_lib.RequestStatus.CANCELLED
    assert placeholder.status_msg == idempotency.WITHDRAWN_STATUS_MSG
    assert _withdraw_launch(client, key).json() == withdrawal.json()


def test_a_withdrawal_after_the_launch_returns_the_launch(client, queue):
    key = str(uuid.uuid4())
    launch = _launch(client, key)
    withdrawal = _withdraw_launch(client, key)
    assert withdrawal.json() == {
        'request_id': _request_id(launch),
        'withdrawn': False,
        'status': 'PENDING',
    }
    assert _stored(
        _request_id(launch)).status == (requests_lib.RequestStatus.PENDING)
    assert queue.request_ids == [_request_id(launch)]


def test_an_unkeyed_launch_is_unchanged(client, queue):
    first = _launch(client)
    second = _launch(client)
    assert first.status_code == second.status_code == 200
    assert _request_id(first) != _request_id(second)
    assert queue.request_ids == [_request_id(first), _request_id(second)]


@pytest.mark.parametrize('path', ['/jobs/launch', '/exec', '/api/health'])
def test_a_malformed_key_is_refused(client, queue, path):
    if path == '/api/health':
        response = client.get(path, headers={_HEADER: 'not-a-uuid'})
    else:
        body = _launch_body() if path == '/jobs/launch' else _exec_body()
        response = _post(client, path, body, 'not-a-uuid')
    assert response.status_code == 400
    assert _HEADER in response.json()['detail']
    assert queue.request_ids == []


def test_a_prepared_request_refuses_a_key(client, queue):
    response = client.post('/jobs/wait',
                           json=_json(
                               payloads.JobsWaitBody(job_id=1,
                                                     env_vars=_env(_ALICE))),
                           headers={_HEADER: str(uuid.uuid4())})
    assert response.status_code == 400
    assert 'does not accept' in response.json()['detail']
    assert queue.request_ids == []


def test_a_request_that_takes_no_key_refuses_one(client, queue):
    response = _post(
        client, '/stop',
        payloads.StopOrDownBody(cluster_name='c1', env_vars=_env(_ALICE)),
        str(uuid.uuid4()))
    assert response.status_code == 400
    assert 'sky.stop does not accept' in response.json()['detail']
    assert queue.request_ids == []


@pytest.mark.parametrize('path', ['/jobs/launch/withdraw', '/exec/withdraw'])
def test_a_withdrawal_needs_a_key(client, path):
    response = _post(client, path, payloads.RequestBody(env_vars=_env(_ALICE)))
    assert response.status_code == 400
    assert _HEADER in response.json()['detail']


def test_a_keyed_exec_binds_its_precondition_to_the_derived_id(client, queue):
    key = str(uuid.uuid4())
    response = _post(client, '/exec', _exec_body(), key)
    assert response.status_code == 200
    request_id = _keyed_id('sky.exec', _ALICE, key)
    assert _request_id(response) == request_id
    assert queue.request_ids == [request_id]
    assert queue.precondition_request_ids == [request_id]
    assert _request_id(_post(client, '/exec', _exec_body(), key)) == request_id
    assert queue.request_ids == [request_id]


def test_an_exec_after_its_withdrawal_is_refused(client, queue):
    key = str(uuid.uuid4())
    withdrawal = _post(client, '/exec/withdraw',
                       payloads.RequestBody(env_vars=_env(_ALICE)), key)
    assert withdrawal.json()['request_id'] == _keyed_id('sky.exec', _ALICE, key)
    assert withdrawal.json()['withdrawn'] is True
    assert _post(client, '/exec', _exec_body(), key).status_code == 409
    assert queue.request_ids == []


def test_a_launch_key_does_not_withdraw_an_exec(client, queue):
    key = str(uuid.uuid4())
    _withdraw_launch(client, key)
    response = _post(client, '/exec', _exec_body(), key)
    assert response.status_code == 200
    assert queue.request_ids == [_keyed_id('sky.exec', _ALICE, key)]


def test_health_lists_the_requests_that_take_a_key(client):
    assert client.get('/api/health').json()['idempotent_requests'] == [
        'sky.exec', 'sky.jobs.launch'
    ]


def test_placeholders_follow_finished_request_retention(client):
    key = str(uuid.uuid4())
    request_id = _withdraw_launch(client, key).json()['request_id']
    asyncio.run(requests_lib.clean_finished_requests_with_retention(3600))
    assert _stored(request_id) is not None
    asyncio.run(requests_lib.clean_finished_requests_with_retention(0))
    assert _stored(request_id) is None


def _gate_insert(monkeypatch, status: requests_lib.RequestStatus):
    """Holds the insert of a request with `status` until released.

    Returns (reached, release): events for the held insert having been
    reached, and for letting it proceed.
    """
    reached, release = asyncio.Event(), asyncio.Event()
    create = requests_lib.create_if_not_exists_async

    async def gated(request):
        if request.status == status:
            reached.set()
            await release.wait()
        return await create(request)

    monkeypatch.setattr(requests_lib, 'create_if_not_exists_async', gated)
    return reached, release


async def _launch_directly(key: str,
                           auth_user: Optional[models.User] = None) -> str:
    idempotency.set_request_key(key)
    return await executor.schedule_request_async(
        request_id=str(uuid.uuid4()),
        request_name=request_names.RequestName.JOBS_LAUNCH,
        request_body=_launch_body(),
        func=_launch_body,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=auth_user)


async def _withdraw_directly(key: str):
    idempotency.set_request_key(key)
    return await executor.withdraw_request_async(
        request_names.RequestName.JOBS_LAUNCH,
        payloads.RequestBody(env_vars=_env(_ALICE)), _launch_body, None)


def test_a_withdrawal_that_wins_the_race_refuses_the_launch(queue, monkeypatch):
    """The launch has found no request under its ID, then the withdrawal
    records its placeholder before the launch inserts."""
    key = str(uuid.uuid4())

    async def race():
        reached, release = _gate_insert(monkeypatch,
                                        requests_lib.RequestStatus.PENDING)
        launch = asyncio.create_task(_launch_directly(key))
        await reached.wait()
        withdrawal = await _withdraw_directly(key)
        release.set()
        with pytest.raises(exceptions.IdempotencyKeyConflictError):
            await launch
        return withdrawal

    assert asyncio.run(race()).withdrawn is True
    assert queue.request_ids == []


def test_a_launch_that_wins_the_race_is_returned_by_the_withdrawal(
        queue, monkeypatch):
    """The launch inserts while the withdrawal is about to insert its
    placeholder."""
    key = str(uuid.uuid4())

    async def race():
        reached, release = _gate_insert(monkeypatch,
                                        requests_lib.RequestStatus.CANCELLED)
        withdrawal = asyncio.create_task(_withdraw_directly(key))
        await reached.wait()
        request_id = await _launch_directly(key)
        release.set()
        return request_id, await withdrawal

    request_id, withdrawal = asyncio.run(race())
    assert withdrawal.withdrawn is False
    assert withdrawal.request_id == request_id
    assert withdrawal.status == 'PENDING'
    assert queue.request_ids == [request_id]


def test_a_direct_retry_of_an_impersonated_launch_returns_it(queue):
    """A service account acting for the user is attribution, not part of
    the request: the user retrying directly replays it. Both attempts are
    authenticated as the user, as ImpersonationMiddleware leaves them; the
    body names another user, so the ID must come from the authenticated one."""
    key = str(uuid.uuid4())
    carol = models.User(id='ca11ab1e', name='carol')

    async def impersonated() -> str:
        caller_usage.set_impersonator(
            models.User(id='sa-automation', name='automation'))
        return await _launch_directly(key, carol)

    async def attempts():
        first = await asyncio.create_task(impersonated())
        return first, await asyncio.create_task(_launch_directly(key, carol))

    first, retry = asyncio.run(attempts())
    assert retry == first == _keyed_id('sky.jobs.launch', carol.id, key)
    assert _stored(first).user_id == carol.id
    stored = _stored(first).request_body
    assert stored.authenticated is True
    assert stored.impersonator_id == 'sa-automation'
    assert queue.request_ids == [first]


def test_concurrent_replays_queue_one_launch(queue):
    key = str(uuid.uuid4())

    async def replays():
        return await asyncio.gather(*(_launch_directly(key) for _ in range(8)))

    (request_id,) = set(asyncio.run(replays()))
    assert queue.request_ids == [request_id]


@pytest.mark.parametrize('remote_api_version,supported', [
    (None, False),
    (server_constants.MIN_IDEMPOTENCY_KEY_API_VERSION - 1, False),
    (server_constants.MIN_IDEMPOTENCY_KEY_API_VERSION, True),
])
def test_the_client_sends_a_key_only_to_a_server_that_honors_it(
        remote_api_version, supported):
    key = str(uuid.uuid4())
    assert not client_common.idempotency_headers(None)
    with mock.patch.object(versions,
                           'get_remote_api_version',
                           return_value=remote_api_version):
        if supported:
            assert client_common.idempotency_headers(key) == {_HEADER: key}
        else:
            with pytest.raises(exceptions.NotSupportedError):
                client_common.idempotency_headers(key)
