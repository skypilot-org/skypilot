"""Tests for managed-job API access token issuance, renewal and revocation."""
# pylint: disable=protected-access
import asyncio
from types import SimpleNamespace
from unittest import mock

import jwt
import pytest
import sqlalchemy

from sky import global_user_state
from sky.jobs import constants
from sky.jobs import controller
from sky.jobs import state
from sky.jobs.server import core
from sky.users import token_service


@pytest.fixture
def token_db(tmp_path, monkeypatch):
    """Isolate the service account token store from local state."""
    db_path = tmp_path / 'tokens.db'
    engine = sqlalchemy.create_engine(f'sqlite:///{db_path}')
    global_user_state.service_account_token_table.create(engine)
    monkeypatch.setattr(global_user_state._db_manager, '_engine', engine)
    yield
    engine.dispose()


@pytest.mark.usefixtures('token_db')
@pytest.mark.asyncio
@pytest.mark.parametrize('scenario',
                         ['running', 'terminal', 'no-access', 'expired'])
async def test_api_access_token_renewal_and_cleanup(monkeypatch, scenario):
    """Only a live credential for an active job can be renewed."""
    service = token_service.TokenService()
    service.secret_key = 'test-signing-key-for-managed-job-tokens'
    monkeypatch.setattr(token_service, 'token_service', service)
    token, token_id = core._create_job_api_token('user', 'test', 'abababab')
    payload = jwt.decode(token[4:],
                         service.secret_key,
                         algorithms=[token_service.JWT_ALGORITHM])
    assert 'exp' not in payload and 'e' not in payload

    ttl = constants.MANAGED_JOB_TOKEN_TTL_SECONDS
    interval = constants.MANAGED_JOB_TOKEN_RENEWAL_INTERVAL_SECONDS
    initial_expiry = payload['t'] + ttl
    row = global_user_state.get_service_account_token(token_id)
    assert row['expires_at'] == initial_expiry
    now = initial_expiry + 1 if scenario == 'expired' else payload[
        't'] + interval
    monkeypatch.setattr(global_user_state, 'time',
                        SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(
        state, 'get_api_access_token_id',
        mock.Mock(return_value=None if scenario == 'no-access' else token_id))
    status = state.ManagedJobStatus
    get_status = mock.AsyncMock(return_value=(
        status.SUCCEEDED if scenario == 'terminal' else status.RUNNING))
    monkeypatch.setattr(state, 'get_status_async', get_status)

    def finish_job(seconds):
        nonlocal now
        now += seconds
        get_status.return_value = status.SUCCEEDED

    sleep = mock.AsyncMock(side_effect=finish_job)
    with mock.patch.object(asyncio, 'sleep', sleep):
        await controller._renew_api_server_access_token(1)
    row = global_user_state.get_service_account_token(token_id)
    if scenario in ('running', 'expired'):
        sleep.assert_awaited_once_with(interval)
    else:
        sleep.assert_not_awaited()
    expected_expiry = initial_expiry + (interval
                                        if scenario == 'running' else 0)
    assert row['expires_at'] == expected_expiry

    monkeypatch.setattr(state, 'remove_ha_recovery_script_async',
                        mock.AsyncMock())
    monkeypatch.setattr(controller, '_get_dag',
                        mock.Mock(return_value=SimpleNamespace(tasks=[])))
    await controller.ControllerManager('test-uuid')._cleanup(job_id=1)
    if scenario == 'no-access':
        assert global_user_state.get_service_account_token(token_id) == row
    else:
        assert global_user_state.get_service_account_token(token_id) is None
