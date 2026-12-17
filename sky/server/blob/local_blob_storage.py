"""Local-file-system blob storage"""

import asyncio
import contextlib
import os
import pathlib
import shutil
import stat
import time
from typing import Dict, List, Tuple

import anyio
import filelock

from sky import sky_logging
from sky.server import common as server_common
from sky.server.blob import blob_storage as bs
from sky.server.requests import executor
from sky.utils import common_utils

logger = sky_logging.init_logger(__name__)

_REQUEST_RESULTS_DIR_NAME = '.request_results'


class LocalFilesystemBlobStorage(bs.BlobStorage):
    """Local-filesystem blob storage"""

    def download_tmp_dir(self, user_hash: str) -> str:
        path = server_common.api_server_user_logs_dir_prefix(user_hash)
        path.expanduser().mkdir(parents=True, exist_ok=True)
        return str(path)

    def download_tmp_base_dir(self):
        # Downloads share the persistent log directory; no separate cleanup.
        return None

    def local_disk_roots(self) -> Dict[str, str]:
        # Everything this backend writes lives under the clients dir:
        # extracted file-mount blobs plus per-user download staging.
        return {
            'api_server_clients': str(
                server_common.API_SERVER_CLIENT_DIR.expanduser())
        }

    def request_results_dir(self) -> pathlib.Path:
        # The clients dir is persisted and shared wherever file-mount blobs
        # are; a dot name is never a user id.
        return (server_common.API_SERVER_CLIENT_DIR.expanduser() /
                _REQUEST_RESULTS_DIR_NAME)

    def blobs_dir(self, user_id: str) -> pathlib.Path:
        # Defense in depth: user_id is joined as a directory component, so a
        # non-component value would escape the clients dir. HTTP handlers
        # validate it (owner_user_id), but non-HTTP callers reach here too.
        if not common_utils.is_single_path_component(user_id):
            raise ValueError(f'Invalid user id: {user_id!r}')
        return (server_common.API_SERVER_CLIENT_DIR.expanduser().resolve() /
                user_id / 'file_mounts' / 'blobs')

    def user_roots(self, user_id: str) -> List[pathlib.Path]:
        # Blobs live under clients/<user>/file_mounts/blobs, so the
        # file_mounts dir already contains every path this backend resolves.
        return [(server_common.API_SERVER_CLIENT_DIR.expanduser().resolve() /
                 user_id / 'file_mounts')]

    async def blob_exists(self, user_id: str, blob_id: str) -> bool:
        target = self.get_target_dir(user_id, blob_id)
        if target.is_dir():
            await asyncio.to_thread(os.utime, target)
            return True
        return False

    @contextlib.asynccontextmanager
    async def acquire_upload_lock(self, user_id: str, blob_id: str):

        locks_dir = self.blobs_dir(user_id) / '.locks'
        await anyio.Path(locks_dir).mkdir(parents=True, exist_ok=True)
        lock = filelock.AsyncFileLock(
            lock_file=str(locks_dir / f'{blob_id}.lock'),
            executor=executor.get_request_thread_executor(),
        )
        async with lock:
            yield

    async def store_blob(self, user_id: str, blob_id: str,
                         staging_dir: pathlib.Path) -> None:

        target = self.get_target_dir(user_id, blob_id)
        await asyncio.to_thread(os.rename, str(staging_dir), str(target))

    def resolve_blob_to_dir(self, user_id: str, blob_id: str) -> str:
        target = self.get_target_dir(user_id, blob_id)
        if not target.is_dir():
            raise FileNotFoundError(f'Blob not found: {target}.')
        return str(target)

    def delete_blob(self, user_id: str, blob_id: str) -> None:
        target = self.get_target_dir(user_id, blob_id)
        shutil.rmtree(target, ignore_errors=True)

    def list_blob_ids(self, user_id: str) -> List[Tuple[str, float]]:
        bd = self.blobs_dir(user_id)
        if not bd.exists():
            return []
        result = []
        with os.scandir(bd) as entries:
            for entry in entries:
                if entry.name in ('.locks', '.staging'):
                    continue
                try:
                    st = os.stat(entry.path)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    result.append((entry.name, st.st_mtime))
        return result

    def release_stale_uploads(self, user_id: str) -> None:
        staging_base = self.blobs_dir(user_id) / '.staging'
        if not staging_base.exists():
            return
        grace_cutoff = time.time() - bs.GC_GRACE_SECONDS
        with os.scandir(staging_base) as it:
            entries = list(it)
        for entry in entries:
            try:
                st = os.stat(entry.path)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode) and st.st_mtime < grace_cutoff:
                shutil.rmtree(entry.path, ignore_errors=True)

    def list_users(self) -> List[str]:

        clients_dir = server_common.API_SERVER_CLIENT_DIR.expanduser().resolve()
        if not clients_dir.exists():
            return []
        users = []
        with os.scandir(clients_dir) as entries:
            for entry in entries:
                if os.path.isdir(
                        os.path.join(entry.path, 'file_mounts', 'blobs')):
                    users.append(entry.name)
        return users

    def reset_on_startup(self) -> None:
        """Called on server startup to clean up ephemeral client state.

        Everything under each client dir is transient per-request state
        (uploaded task YAMLs, ephemeral user logs in ``sky_logs``, legacy
        non-blob file mount uploads, ...) and is wiped so a freshly started
        server begins from a clean slate, matching the request DB reset.

        The sole exception is ``file_mounts/blobs/``: blobs are
        content-addressed, atomically committed and may still be referenced by
        a non-terminal managed job that outlived the restart (the job
        controller resolves the blob on relaunch). Wiping them would break job
        recovery even though they live on persistent storage; their lifecycle
        is owned by the reference-aware GC in
        ``server.cleanup_unreferenced_file_mounts``.

        We preserve via an allowlist (keep only ``file_mounts/blobs``) rather
        than enumerating what to delete, so any future transient directory is
        cleaned up by default.
        """
        clients_dir = server_common.API_SERVER_CLIENT_DIR.expanduser()
        logger.debug('clearing transient local API server client state at '
                     f'{clients_dir} (preserving file_mounts/blobs)')
        if not clients_dir.exists():
            return

        def _remove(path: pathlib.Path) -> None:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    path.unlink()
                except OSError:
                    pass

        for user_dir in clients_dir.iterdir():
            # Stored request results live as long as their request rows.
            if (not user_dir.is_dir() or
                    user_dir.name == _REQUEST_RESULTS_DIR_NAME):
                continue
            for entry in user_dir.iterdir():
                if entry.name == 'file_mounts' and entry.is_dir():
                    # Preserve only the content-addressed blobs within.
                    for fm_entry in entry.iterdir():
                        if fm_entry.name != 'blobs':
                            _remove(fm_entry)
                else:
                    _remove(entry)
