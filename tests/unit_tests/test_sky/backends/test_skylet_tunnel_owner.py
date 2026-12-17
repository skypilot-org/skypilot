"""Tests for per-host skylet tunnel bookkeeping."""
import json
import pickle
import types
from unittest.mock import MagicMock
from unittest.mock import patch

import grpc
import pytest
import sqlalchemy
from sqlalchemy import orm

from sky import clouds
from sky import global_user_state
from sky.backends import backend_utils
from sky.backends import cloud_vm_ray_backend
from sky.backends.cloud_vm_ray_backend import CloudVmRayResourceHandle
from sky.backends.cloud_vm_ray_backend import SSHTunnelInfo
from sky.provision import common as provision_common
from sky.skylet import constants
from sky.utils import locks
from sky.utils.db import db_utils

_CLUSTER = 'test-cluster'
_GRPC_PORT = constants.SKYLET_GRPC_PORT


class _MinimalHandle:
    """Just enough for global_user_state.add_or_update_cluster to pickle."""
    launched_resources = None


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.delenv(constants.ENV_VAR_DB_CONNECTION_URI, raising=False)
    monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY, str(tmp_path))
    monkeypatch.setattr(
        global_user_state,
        '_db_manager',
        db_utils.DatabaseManager(
            'state',
            global_user_state.create_table,
            post_init_fn=lambda _: global_user_state._sqlite_supports_returning(
            ),
        ),
    )
    global_user_state.add_or_update_cluster(cluster_name=_CLUSTER,
                                            cluster_handle=_MinimalHandle(),
                                            requested_resources=set(),
                                            ready=False)


def _as_owner(monkeypatch, owner_id: str) -> None:
    monkeypatch.setattr(backend_utils, 'skylet_tunnel_owner_id',
                        lambda: owner_id)


def _handle() -> CloudVmRayResourceHandle:
    return CloudVmRayResourceHandle(cluster_name=_CLUSTER,
                                    cluster_name_on_cloud=f'{_CLUSTER}-abc',
                                    cluster_yaml=None,
                                    launched_nodes=1,
                                    launched_resources=MagicMock())


def _write_released_version_tunnel(value) -> None:
    """Writes the old column the way released versions do."""
    engine = global_user_state._db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(
            global_user_state.cluster_table).filter_by(name=_CLUSTER).update({
                global_user_state.cluster_table.c.skylet_ssh_tunnel_metadata:
                    pickle.dumps(value)
            })
        session.commit()


def _read_raw_columns():
    """Returns both columns as stored, without the ORM's JSON decoding."""
    engine = global_user_state._db_manager.get_engine()
    with engine.connect() as conn:
        return conn.execute(
            sqlalchemy.text('SELECT skylet_ssh_tunnel_metadata, '
                            'skylet_ssh_tunnels FROM clusters '
                            'WHERE name = :name'), {
                                'name': _CLUSTER
                            }).one()


def test_owners_keep_independent_entries(fresh_db):
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a',
                                                    (10000, 111))
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-b',
                                                    (20000, 222))

    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-a') == (10000,
                                                                         111)
    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-b') == (20000,
                                                                         222)
    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-c') is None


def test_setting_none_removes_only_that_owner(fresh_db):
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a',
                                                    (10000, 111))
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-b',
                                                    (20000, 222))

    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a', None)

    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-a') is None
    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-b') == (20000,
                                                                         222)


def test_set_on_missing_cluster_raises(fresh_db):
    with pytest.raises(ValueError):
        global_user_state.set_cluster_skylet_ssh_tunnel('no-such-cluster',
                                                        'host-a', (10000, 111))


def test_released_version_tunnel_is_ignored_and_left_untouched(fresh_db):
    _write_released_version_tunnel((10000, 111))
    old_value, new_value = _read_raw_columns()
    assert new_value is None

    for owner in ('host-a', 'host-b'):
        assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                               owner) is None

    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-b',
                                                    (20000, 222))
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a',
                                                    (30000, 333))
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a', None)

    after_old_value, after_new_value = _read_raw_columns()
    assert after_old_value == old_value
    assert pickle.loads(after_old_value) == (10000, 111)
    assert json.loads(after_new_value) == {'host-b': [20000, 222]}
    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-b') == (20000,
                                                                         222)

    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-b', None)

    cleared_old_value, cleared_new_value = _read_raw_columns()
    assert cleared_old_value == old_value
    assert cleared_new_value is None


def test_close_only_touches_this_hosts_entry(fresh_db, monkeypatch):
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a',
                                                    (10000, 111))
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-b',
                                                    (20000, 222))
    _as_owner(monkeypatch, 'host-a')
    handle = _handle()

    with patch.object(handle, '_terminate_ssh_tunnel_process') as terminate:
        handle.close_skylet_ssh_tunnel()

    terminate.assert_called_once_with(SSHTunnelInfo(port=10000, pid=111))
    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-a') is None
    assert global_user_state.get_cluster_skylet_ssh_tunnel(_CLUSTER,
                                                           'host-b') == (20000,
                                                                         222)


def test_get_grpc_channel_ignores_other_hosts_tunnel(fresh_db, monkeypatch):
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a',
                                                    (10000, 111))
    _as_owner(monkeypatch, 'host-b')
    handle = _handle()
    own_tunnel = SSHTunnelInfo(port=20000, pid=222)

    exclusive_lock = MagicMock()
    with patch.object(handle, '_open_and_update_skylet_tunnel',
                      return_value=own_tunnel) as open_tunnel, \
            patch.object(locks, 'get_lock',
                         return_value=exclusive_lock) as get_lock, \
            patch('grpc.insecure_channel') as channel, \
            patch('socket.socket') as mock_socket:
        # Every port accepts connections, so host-a's entry would look
        # healthy if host-b read it.
        mock_socket.return_value.__enter__.return_value.connect.return_value = (
            None)

        assert handle.get_grpc_channel() == channel.return_value

    open_tunnel.assert_called_once_with()
    assert channel.call_args.args[0] == 'localhost:20000'
    assert get_lock.call_args.args[0] == f'{_CLUSTER}_host-b_ssh_tunnel'


def test_cluster_tunnel_lock_id_is_per_owner(monkeypatch):
    _as_owner(monkeypatch, 'host-a')
    lock_a = backend_utils.cluster_tunnel_lock_id(_CLUSTER)
    _as_owner(monkeypatch, 'host-b')
    lock_b = backend_utils.cluster_tunnel_lock_id(_CLUSTER)
    assert lock_a == f'{_CLUSTER}_host-a_ssh_tunnel'
    assert lock_a != lock_b


@pytest.mark.parametrize('created,resumed,closed', [
    (['head'], [], True),
    ([], ['head'], True),
    (['worker'], [], False),
    ([], [], False),
])
def test_provisioning_a_new_head_closes_the_old_tunnel(fresh_db, monkeypatch,
                                                       created, resumed,
                                                       closed):
    _as_owner(monkeypatch, 'host-a')
    global_user_state.set_cluster_skylet_ssh_tunnel(_CLUSTER, 'host-a',
                                                    (10000, 111))
    handle = _handle()
    record = provision_common.ProvisionRecord(provider_name='kubernetes',
                                              region='ctx',
                                              zone=None,
                                              cluster_name=_CLUSTER,
                                              head_instance_id='head',
                                              resumed_instance_ids=resumed,
                                              created_instance_ids=created)
    provisioner = MagicMock(log_dir='/tmp')
    provisioner.provision_with_retries.return_value = {
        'provisioning_skipped': False,
        'handle': handle,
        'provision_record': record,
        'resources_vars': {},
    }
    backend = cloud_vm_ray_backend.CloudVmRayBackend()
    backend.register_info(dag=MagicMock(),
                          optimize_target=MagicMock(),
                          requested_features=set())
    with patch.object(cloud_vm_ray_backend.lock_events,
                      'DistributedLockEvent'), \
            patch.object(cloud_vm_ray_backend.wheel_utils, 'build_sky_wheel',
                         return_value=('w', 'h')), \
            patch.object(cloud_vm_ray_backend, 'RetryingVmProvisioner',
                         return_value=provisioner), \
            patch.object(cloud_vm_ray_backend.provisioner,
                         'post_provision_runtime_setup'), \
            patch.object(backend, '_check_existing_cluster',
                         return_value=MagicMock(prev_cluster_status=None)), \
            patch.object(backend, '_update_after_cluster_provisioned'), \
            patch.object(cloud_vm_ray_backend, 'usage_lib'), \
            patch.object(handle, 'update_cluster_ips'), \
            patch.object(handle, 'update_ssh_ports'), \
            patch.object(handle, '_terminate_ssh_tunnel_process') as terminate:
        backend._locked_provision('lock',
                                  MagicMock(),
                                  MagicMock(),
                                  dryrun=False,
                                  stream_logs=False,
                                  cluster_name=_CLUSTER)

    recorded = global_user_state.get_cluster_skylet_ssh_tunnel(
        _CLUSTER, 'host-a')
    if closed:
        terminate.assert_called_once_with(SSHTunnelInfo(port=10000, pid=111))
        assert recorded is None
    else:
        terminate.assert_not_called()
        assert recorded == (10000, 111)


class _RefusedError(grpc.RpcError):

    def code(self):
        return grpc.StatusCode.UNAVAILABLE

    def details(self):
        return 'ipv4:127.0.0.1:10000: Connection refused'


def test_set_autostop_falls_back_to_ssh_when_skylet_is_unreachable():
    handle = MagicMock()
    handle.is_grpc_enabled_with_flag = True
    handle.launched_resources = types.SimpleNamespace(cloud=clouds.AWS())
    backend = cloud_vm_ray_backend.CloudVmRayBackend()
    with patch.object(cloud_vm_ray_backend, 'SkyletClient') as client, \
            patch.object(cloud_vm_ray_backend, 'global_user_state') as state, \
            patch.object(backend, 'run_on_head',
                         return_value=(0, '', '')) as run_on_head:
        client.return_value.set_autostop.side_effect = _RefusedError()
        backend.set_autostop(handle, 10, None, down=True)

    run_on_head.assert_called_once()
    assert 'set_autostop' in run_on_head.call_args.args[1]
    state.set_cluster_autostop_value.assert_called_once_with(
        handle.cluster_name, 10, True)
