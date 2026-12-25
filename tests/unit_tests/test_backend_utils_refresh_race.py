"""A status refresh must not overwrite a stop, start or down that it missed.

`sky stop` and `sky down` take the cluster status lock away from a running
refresh, which then finishes with what it read before.

Each test runs on SQLite, and on PostgreSQL when SKYPILOT_TEST_PG_URL is set.
"""
# pylint: disable=protected-access,redefined-outer-name
from concurrent import futures
import os
import time
from unittest import mock

import pytest
import sqlalchemy

import sky
from sky import backends
from sky import exceptions
from sky import global_user_state
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.provision import common as provision_common
from sky.utils import locks
from sky.utils import status_lib
from sky.utils.db import migration_utils

_PG_URL = os.environ.get('SKYPILOT_TEST_PG_URL')
_PG_SCHEMA = 'refresh_race_test'

_INIT = status_lib.ClusterStatus.INIT
_UP = status_lib.ClusterStatus.UP
_STOPPED = status_lib.ClusterStatus.STOPPED
_AUTOSTOPPING = status_lib.ClusterStatus.AUTOSTOPPING

_OLD_IPS = [('10.0.0.1', '1.1.1.1')]
_NEW_IPS = [('10.0.0.2', '2.2.2.2')]


@pytest.fixture(params=[
    'sqlite',
    pytest.param('postgres',
                 marks=[
                     pytest.mark.skipif(
                         not _PG_URL, reason='SKYPILOT_TEST_PG_URL is not set'),
                     pytest.mark.xdist_group('refresh_race_pg')
                 ])
])
def engine(request, tmp_path, monkeypatch):
    if request.param == 'sqlite':
        url = sqlalchemy.engine.make_url(f'sqlite:///{tmp_path}/state.db')
    else:
        pg_url = sqlalchemy.engine.make_url(_PG_URL).set(
            drivername='postgresql+psycopg2')
        admin = sqlalchemy.create_engine(pg_url)
        with admin.begin() as conn:
            conn.execute(
                sqlalchemy.text(f'DROP SCHEMA IF EXISTS {_PG_SCHEMA} CASCADE'))
            conn.execute(sqlalchemy.text(f'CREATE SCHEMA {_PG_SCHEMA}'))
        admin.dispose()
        url = pg_url.update_query_dict(
            {'options': f'-csearch_path={_PG_SCHEMA}'})
    migration_utils.safe_alembic_upgrade(
        sqlalchemy.create_engine(url),
        migration_utils.GLOBAL_USER_STATE_DB_NAME,
        migration_utils.GLOBAL_USER_STATE_VERSION)
    engine = sqlalchemy.create_engine(url)
    monkeypatch.setattr(global_user_state._db_manager, 'get_engine',
                        lambda: engine)
    yield engine
    engine.dispose()


@pytest.fixture
def cloud(engine, tmp_path, monkeypatch):
    """The calls that a refresh and a teardown make outside the database."""
    del engine
    monkeypatch.setattr(locks, '_detect_lock_type', lambda: 'filelock')
    monkeypatch.setattr(locks, 'SKY_LOCKS_DIR', str(tmp_path / 'locks'))
    calls = mock.Mock()
    calls.autostopping.return_value = False
    calls.query_instances.return_value = {}
    calls.health_check.return_value = (0, 'SKY_ALIVE_NODES 1 1\n', '')
    runner = mock.Mock()
    runner.run = calls.health_check
    backend = backends.CloudVmRayBackend
    handle = backends.CloudVmRayResourceHandle
    for target, name, replacement in (
        (backend_utils, '_query_cluster_status_via_cloud_api', calls.query),
        (backend_utils, '_check_owner_identity_with_record', mock.Mock()),
        (backend_utils, 'check_owner_identity', mock.Mock()),
        (backend_utils, '_get_terminated_cluster_reason',
         mock.Mock(return_value='Gone.')),
        (handle, 'get_command_runners', mock.Mock(return_value=[runner])),
        (backend, 'is_definitely_autostopping', calls.autostopping),
        (backend, 'run_on_head', mock.Mock()),
        (cloud_vm_ray_backend.requests_lib, 'kill_cluster_requests',
         mock.Mock()),
        (cloud_vm_ray_backend.provisioner, 'teardown_cluster', mock.Mock()),
        (cloud_vm_ray_backend.provision_lib, 'query_instances',
         calls.query_instances),
        (cloud_vm_ray_backend.provision_lib, 'cleanup_ports',
         calls.cleanup_ports),
        (cloud_vm_ray_backend.cluster_utils.SSHConfigHelper, 'remove_cluster',
         mock.Mock()),
        (global_user_state, 'get_cluster_yaml_dict',
         mock.Mock(return_value={'provider': {}})),
    ):
        monkeypatch.setattr(target, name, replacement)
    return calls


def _launch(ips=None, ready=True):
    handle = backends.CloudVmRayResourceHandle(
        cluster_name='c',
        cluster_name_on_cloud='c-1234',
        cluster_yaml='/fake/c.yml',
        launched_nodes=1,
        launched_resources=sky.Resources(infra='aws/us-east-1',
                                         instance_type='m5.large'),
        stable_internal_external_ips=ips or _OLD_IPS,
        stable_ssh_ports=[22])
    handle.provision_runtime_metadata = (
        provision_common.ProvisionRuntimeMetadata(has_ray=True))
    global_user_state.add_or_update_cluster('c',
                                            handle,
                                            requested_resources=None,
                                            ready=ready)


def _launched_an_hour_ago(engine):
    """Keeps a relaunch in the same test from sharing its launch second."""
    with engine.begin() as conn:
        conn.execute(sqlalchemy.text('UPDATE clusters SET launched_at = :t'),
                     {'t': int(time.time()) - 3600})


def _stop():
    """Runs `sky stop` as another request would, while the refresh runs."""
    handle = global_user_state.get_handle_from_cluster_name('c')
    with futures.ThreadPoolExecutor(1) as executor:
        executor.submit(backends.CloudVmRayBackend()._teardown,
                        handle,
                        terminate=False).result(timeout=60)
    assert global_user_state.get_status_from_cluster_name('c') == _STOPPED


def _then(action, result):
    """A side effect that runs `action` and then ends with `result`."""

    def side_effect(*args, **kwargs):
        del args, kwargs
        action()
        if isinstance(result, Exception):
            raise result
        return result

    return side_effect


def _refresh():
    return backend_utils.refresh_cluster_record('c',
                                                force_refresh_statuses=set(
                                                    status_lib.ClusterStatus))


def _event_reasons(engine):
    table = global_user_state.cluster_event_table
    with engine.connect() as conn:
        return list(conn.execute(sqlalchemy.select(table.c.reason)).scalars())


_HEALTHY = (0, 'SKY_ALIVE_NODES 1 1\n', '')
_UNHEALTHY = exceptions.CommandError(
    1, 'ray status', backend_utils._RAY_CLUSTER_NOT_FOUND_MESSAGE, '')


@pytest.mark.parametrize('health_check, autostopping', [
    pytest.param(_HEALTHY, False, id='refresh-finds-UP'),
    pytest.param(_UNHEALTHY, False, id='refresh-finds-INIT'),
    pytest.param(_HEALTHY, True, id='refresh-finds-AUTOSTOPPING'),
])
def test_stop_during_refresh_ends_stopped(engine, cloud, health_check,
                                          autostopping):
    _launch()
    cloud.query.return_value = {'i-1': (_UP, None)}
    cloud.health_check.side_effect = _then(_stop, health_check)
    cloud.autostopping.return_value = autostopping

    record = _refresh()

    cloud.health_check.assert_called_once()
    assert record['status'] == _STOPPED
    assert global_user_state.get_status_from_cluster_name('c') == _STOPPED
    # The stop cleared the IPs, and nothing brought them back.
    assert record['handle'].stable_internal_external_ips is None
    assert _event_reasons(engine) == []


def test_stop_and_start_during_refresh_keeps_the_new_handle(engine, cloud):
    _launch()
    _launched_an_hour_ago(engine)

    def restart():
        _stop()
        _launch(_NEW_IPS)

    cloud.query.return_value = {'i-1': (_UP, None)}
    cloud.health_check.side_effect = _then(restart, _HEALTHY)

    record = _refresh()

    assert record['status'] == _UP
    assert record['handle'].stable_internal_external_ips == _NEW_IPS
    assert _event_reasons(engine) == []


@pytest.mark.parametrize('recorded', [_UP, _STOPPED])
def test_start_during_refresh_of_stopped_nodes_stays_up(engine, cloud,
                                                        recorded):
    _launch()
    _launched_an_hour_ago(engine)
    if recorded == _STOPPED:
        global_user_state.remove_cluster('c', terminate=False)

    def restart():
        global_user_state.remove_cluster('c', terminate=False)
        _launch(_NEW_IPS)

    cloud.query.side_effect = _then(restart, {'i-1': (_STOPPED, None)})

    record = _refresh()

    assert record['status'] == _UP
    assert record['handle'].stable_internal_external_ips == _NEW_IPS
    assert _event_reasons(engine) == []


def test_relaunch_during_refresh_of_missing_nodes_survives(engine, cloud):
    _launch()
    _launched_an_hour_ago(engine)
    old_hash = global_user_state.get_cluster_from_name('c')['cluster_hash']

    def down_and_launch():
        global_user_state.remove_cluster('c', terminate=True)
        _launch(_NEW_IPS)

    cloud.query.side_effect = _then(down_and_launch, {})

    record = _refresh()

    assert record is not None
    assert record['status'] == _UP
    assert record['cluster_hash'] != old_hash
    cloud.cleanup_ports.assert_not_called()
    assert _event_reasons(engine) == []


def test_down_during_refresh_returns_no_record(engine, cloud):
    del engine
    _launch()
    cloud.query.return_value = {'i-1': (_UP, None)}
    cloud.health_check.side_effect = _then(
        lambda: global_user_state.remove_cluster('c', terminate=True), _HEALTHY)

    assert _refresh() is None


@pytest.mark.parametrize('recorded, nodes, expected', [
    (_INIT, {
        'i-1': (_UP, None)
    }, _UP),
    (_UP, {
        'i-1': (_STOPPED, None)
    }, _STOPPED),
    (_UP, {}, None),
])
def test_refresh_without_interference_writes(engine, cloud, recorded, nodes,
                                             expected):
    _launch(ready=recorded == _UP)
    cloud.query.return_value = nodes

    record = _refresh()

    assert (record and record['status']) == expected
    assert global_user_state.get_status_from_cluster_name('c') == expected
    assert len(_event_reasons(engine)) == 1


@pytest.mark.parametrize('write', [
    lambda handle, expected: global_user_state.add_or_update_cluster(
        'c', handle, None, ready=True, is_launch=False, expected=expected),
    lambda handle, expected: global_user_state.set_cluster_status(
        'c', _AUTOSTOPPING, expected=expected),
    lambda handle, expected: global_user_state.update_cluster_handle(
        'c', handle, expected=expected),
    lambda handle, expected: global_user_state.remove_cluster(
        'c', terminate=True, expected=expected),
],
                         ids=['update', 'status', 'handle', 'remove'])
def test_write_sees_a_stop_that_commits_while_it_waits(engine, write):
    """The check and the write are one step, also between transactions."""
    _launch()
    record = global_user_state.get_cluster_from_name('c')
    expected = global_user_state.ClusterSnapshot.from_record(record)

    with futures.ThreadPoolExecutor(1) as executor:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("UPDATE clusters SET status = 'STOPPED'"))
            pending = executor.submit(write, record['handle'], expected)
            with pytest.raises(futures.TimeoutError):
                pending.result(timeout=1)
        with pytest.raises(exceptions.ClusterRecordChangedError):
            pending.result(timeout=30)

    assert global_user_state.get_status_from_cluster_name('c') == _STOPPED


@pytest.mark.parametrize('terminate', [True, False])
def test_remove_uses_one_connection(engine, monkeypatch, terminate):
    _launch()
    record = global_user_state.get_cluster_from_name('c')
    single = sqlalchemy.create_engine(engine.url,
                                      poolclass=sqlalchemy.pool.QueuePool,
                                      pool_size=1,
                                      max_overflow=0,
                                      pool_timeout=2)
    monkeypatch.setattr(global_user_state._db_manager, 'get_engine',
                        lambda: single)

    global_user_state.remove_cluster(
        'c',
        terminate=terminate,
        expected=global_user_state.ClusterSnapshot.from_record(record))

    intervals = global_user_state._get_cluster_usage_intervals(
        record['cluster_hash'])
    single.dispose()
    assert intervals[-1][1] is not None


def test_refresh_gives_a_legacy_cluster_one_hash(engine, cloud):
    _launch()
    with engine.begin() as conn:
        conn.execute(sqlalchemy.text('UPDATE clusters SET cluster_hash = NULL'))
        conn.execute(sqlalchemy.text('DELETE FROM cluster_history'))
    cloud.query.return_value = {'i-1': (_UP, None)}

    first = _refresh()['cluster_hash']
    second = _refresh()['cluster_hash']

    assert first is not None
    assert second == first
    table = global_user_state.cluster_history_table
    with engine.connect() as conn:
        hashes = conn.execute(sqlalchemy.select(table.c.cluster_hash)).scalars()
        assert list(hashes) == [first]
