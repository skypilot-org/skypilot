"""Tests for sky.server.blob.local_blob_storage."""
import os
import pathlib
import time
from unittest import mock

from sky.server.blob import local_blob_storage


def _make_client_tree(root: pathlib.Path, user: str, blob_id: str,
                      upload_id: str) -> pathlib.Path:
    """Create a representative clients/<user>/ tree and return the user dir."""
    user_dir = root / user
    # Transient uploaded task YAML.
    (user_dir / 'tasks').mkdir(parents=True)
    (user_dir / 'tasks' / 'task1.yaml').write_text('name: test')
    # Transient ephemeral user logs.
    (user_dir / 'sky_logs').mkdir(parents=True)
    (user_dir / 'sky_logs' / 'download.log').write_text('some logs')
    # Stray top-level file (exercises the file-removal branch).
    (user_dir / 'stray.tmp').write_text('stray')
    file_mounts = user_dir / 'file_mounts'
    # Legacy per-request (non-blob) upload dir + zip.
    (file_mounts / upload_id).mkdir(parents=True)
    (file_mounts / upload_id / 'data.txt').write_text('legacy')
    (file_mounts / f'{upload_id}.zip').write_text('legacy zip')
    # Content-addressed blob that must survive a restart.
    (file_mounts / 'blobs' / blob_id).mkdir(parents=True)
    (file_mounts / 'blobs' / blob_id / 'mount.txt').write_text('keep me')
    # Blob upload coordination dirs.
    (file_mounts / 'blobs' / '.locks').mkdir()
    return user_dir


def test_reset_on_startup_preserves_blobs(tmp_path):
    """Startup reset clears transient state but keeps file_mounts/blobs."""
    clients_dir = tmp_path / 'clients'
    user = 'a58d87ee'
    blob_id = '9babf19afa16a62c5fb1aee0c243531f2658c630'
    upload_id = 'deadbeef'
    user_dir = _make_client_tree(clients_dir, user, blob_id, upload_id)

    storage = local_blob_storage.LocalFilesystemBlobStorage()
    with mock.patch.object(local_blob_storage.server_common,
                           'API_SERVER_CLIENT_DIR', clients_dir):
        storage.reset_on_startup()

    file_mounts = user_dir / 'file_mounts'
    # Blob and its coordination dirs survive.
    assert (file_mounts / 'blobs' / blob_id / 'mount.txt').exists()
    assert (file_mounts / 'blobs' / '.locks').is_dir()
    # All other transient state is wiped, including future/unknown dirs.
    assert not (user_dir / 'tasks').exists()
    assert not (user_dir / 'sky_logs').exists()
    assert not (user_dir / 'stray.tmp').exists()
    assert not (file_mounts / upload_id).exists()
    assert not (file_mounts / f'{upload_id}.zip').exists()


def test_reset_on_startup_no_clients_dir(tmp_path):
    """Reset is a no-op when the clients dir does not exist."""
    clients_dir = tmp_path / 'does_not_exist'
    storage = local_blob_storage.LocalFilesystemBlobStorage()
    with mock.patch.object(local_blob_storage.server_common,
                           'API_SERVER_CLIENT_DIR', clients_dir):
        # Should not raise.
        storage.reset_on_startup()
    assert not clients_dir.exists()


def test_request_results_live_in_the_clients_dir_across_restarts(tmp_path):
    """Stored request results persist where the clients dir does, and a
    restart keeps them, as it keeps their request rows."""
    clients_dir = tmp_path / 'clients'
    storage = local_blob_storage.LocalFilesystemBlobStorage()
    with mock.patch.object(local_blob_storage.server_common,
                           'API_SERVER_CLIENT_DIR', clients_dir):
        results_dir = storage.request_results_dir()
        assert results_dir.parent == clients_dir
        results_dir.mkdir(parents=True)
        (results_dir / 'req-1.json.zlib').write_bytes(b'x')

        storage.reset_on_startup()

        assert (results_dir / 'req-1.json.zlib').exists()
        assert storage.list_users() == []


def _make_gc_tree(clients_dir: pathlib.Path) -> None:
    """Users with blobs, staged uploads and entries the GC must skip."""
    blobs = clients_dir / 'user-a' / 'file_mounts' / 'blobs'
    for blob_id in ('blob1', 'blob2'):
        (blobs / blob_id).mkdir(parents=True)
    (blobs / '.locks').mkdir()
    (blobs / 'stray-file').write_text('x')
    old = time.time() - 2 * local_blob_storage.bs.GC_GRACE_SECONDS
    (blobs / '.staging' / 'stale').mkdir(parents=True)
    os.utime(blobs / '.staging' / 'stale', (old, old))
    (blobs / '.staging' / 'fresh').mkdir()
    (blobs / '.staging' / 'stale-file').write_text('x')
    os.utime(blobs / '.staging' / 'stale-file', (old, old))
    (clients_dir / 'user-b' / 'file_mounts' / 'blobs').mkdir(parents=True)
    # A user without blobs and a file at the top level are not users.
    (clients_dir / 'user-c' / 'tasks').mkdir(parents=True)
    (clients_dir / 'not-a-user').write_text('x')


def test_blob_gc_listings(tmp_path):
    """The GC lists users, blobs and stale staged uploads correctly."""
    clients_dir = tmp_path / 'clients'
    _make_gc_tree(clients_dir)
    staging = clients_dir / 'user-a' / 'file_mounts' / 'blobs' / '.staging'
    storage = local_blob_storage.LocalFilesystemBlobStorage()
    with mock.patch.object(local_blob_storage.server_common,
                           'API_SERVER_CLIENT_DIR', clients_dir):
        assert sorted(storage.list_users()) == ['user-a', 'user-b']
        blobs = dict(storage.list_blob_ids('user-a'))
        assert sorted(blobs) == ['blob1', 'blob2']
        assert all(mtime > 0 for mtime in blobs.values())
        assert not storage.list_blob_ids('user-b')
        assert not storage.list_blob_ids('user-c')
        storage.release_stale_uploads('user-a')
    assert not (staging / 'stale').exists()
    assert (staging / 'fresh').is_dir()
    assert (staging / 'stale-file').exists()


def test_blob_gc_stats_each_entry_once(tmp_path):
    """The GC stats each user once (for its blobs dir) and each blob or staged
    upload once (for its type and mtime), and nothing else in those dirs."""
    clients_dir = tmp_path / 'clients'
    _make_gc_tree(clients_dir)
    storage = local_blob_storage.LocalFilesystemBlobStorage()
    real_stat = os.stat

    def stat_paths(call, listed_dir):
        """Paths stat'ed by call(), less the listed dir's own checks."""
        with mock.patch('os.stat', side_effect=real_stat) as stat:
            call()
        fixed = {str(clients_dir), str(clients_dir.resolve()), str(listed_dir)}
        return sorted(
            str(c.args[0])
            for c in stat.call_args_list
            if str(c.args[0]) not in fixed)

    with mock.patch.object(local_blob_storage.server_common,
                           'API_SERVER_CLIENT_DIR', clients_dir):
        resolved = clients_dir.resolve()
        blobs_dir = storage.blobs_dir('user-a')
        staging = blobs_dir / '.staging'

        assert stat_paths(storage.list_users, resolved) == sorted(
            str(resolved / user / 'file_mounts' / 'blobs')
            for user in ('user-a', 'user-b', 'user-c', 'not-a-user'))
        assert stat_paths(lambda: storage.list_blob_ids('user-a'),
                          blobs_dir) == sorted(
                              str(blobs_dir / name)
                              for name in ('blob1', 'blob2', 'stray-file'))
        assert stat_paths(lambda: storage.release_stale_uploads('user-a'),
                          staging) == sorted(
                              str(staging / name)
                              for name in ('fresh', 'stale', 'stale-file'))
