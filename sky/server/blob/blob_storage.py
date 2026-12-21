"""API server blob storage for filemounts."""

from __future__ import annotations

import abc
import contextlib
import os
import pathlib
from typing import Dict, Generator, List, Optional, Tuple

from sky import sky_logging
from sky.skylet import constants

logger = sky_logging.init_logger(__name__)

# Grace period before an unreferenced blob is eligible for GC (seconds).
GC_GRACE_SECONDS = 3600


class BlobStorage(abc.ABC):
    """Abstract interface for file mounts blob storage."""

    @abc.abstractmethod
    async def blob_exists(self, user_id: str, blob_id: str) -> bool:
        """Check if a blob exists.  If it does, refresh its mtime."""
        raise NotImplementedError

    @abc.abstractmethod
    @contextlib.asynccontextmanager
    async def acquire_upload_lock(self, user_id: str, blob_id: str):
        """Context manager for coordinating concurrent uploads of the same blob.

        For LocalFilesystem: wraps ``filelock.AsyncFileLock``.
        For SharedFS: wraps a PG advisory lock.
        """
        del user_id, blob_id
        yield None

    @abc.abstractmethod
    async def store_blob(self, user_id: str, blob_id: str,
                         staging_dir: pathlib.Path) -> None:
        """Atomically move a staging directory to the final blob location.

        Called inside ``acquire_upload_lock``.  The *staging_dir* already
        contains the extracted contents.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def resolve_blob_to_dir(self, user_id: str, blob_id: str) -> str:
        """Return the absolute path to the extracted blob directory.

        Raises ``FileNotFoundError`` if the blob does not exist.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def delete_blob(self, user_id: str, blob_id: str) -> None:
        """Delete a blob directory."""
        raise NotImplementedError

    @abc.abstractmethod
    def list_blob_ids(self, user_id: str) -> List[Tuple[str, float]]:
        """List ``(blob_id, mtime)`` pairs for a user.

        Excludes internal directories (``.locks``, ``.staging``).
        """
        raise NotImplementedError

    @abc.abstractmethod
    def release_stale_uploads(self, user_id: str) -> None:
        """Clean up stale staging directories for a user."""
        raise NotImplementedError

    @abc.abstractmethod
    def list_users(self) -> List[str]:
        """List user IDs that have blob directories.

        Used by GC to discover which users need cleanup.
        """
        raise NotImplementedError

    @contextlib.contextmanager
    def gc_lock(self) -> Generator[bool, None, None]:
        """Acquire a GC coordination lock.

        Yields ``True`` if this caller should run GC, ``False`` otherwise.
        Default: always yields ``True`` (single-server mode).
        """
        yield True

    def extract_on_upload(self) -> bool:
        """Whether to extract the zip during upload.

        When ``False``, the blob directory stores only the raw zip file
        and extraction is deferred to :meth:`resolve_blob_to_dir` time.
        Default ``True`` (extract immediately during upload).
        """
        return True

    def assemble_on_upload(self) -> bool:
        """Whether to concatenate chunks into a single zip during upload."""
        return True

    @abc.abstractmethod
    def blobs_dir(self, user_id: str) -> pathlib.Path:
        """Return the base blobs directory for a user."""
        raise NotImplementedError

    @abc.abstractmethod
    def user_roots(self, user_id: str) -> List[pathlib.Path]:
        """Return every directory a user's file mounts may resolve under.

        The server contains client-supplied file-mount/workdir sources to
        these roots (plus the plain ``clients/<user>/file_mounts`` dir) so a
        caller cannot point a mount at an arbitrary server file. A backend
        must list wherever it actually resolves a blob: the local backend
        keeps blobs under the clients dir, a shared-filesystem backend also
        resolves them from its shared tree and a local cache. No default is
        provided on purpose: a wrong inherited root would silently reject
        every launch on that backend.
        """
        raise NotImplementedError

    def file_mounts_tmp_dir(self) -> str:
        """Return a base directory for temporary file-mount staging.

        The directory need to be on the same filesystem / block device as
        the blob directories to avoid the copy cost.
        These roots are also where git exclusion is skipped as untrusted
        user content (sky.data.storage_utils.is_server_staged).
        """
        return os.path.expanduser(constants.FILE_MOUNTS_LOCAL_TMP_BASE_PATH)

    def download_tmp_dir(self, user_hash: str) -> str:
        """Return a staging directory for log downloads for a user."""
        raise NotImplementedError

    def request_results_dir(self) -> Optional[pathlib.Path]:
        """Return the directory for request results kept outside the
        requests table, or None to keep every result in the table.

        Every API server instance that shares the requests table must resolve
        this to the same directory, and it must persist as long as the requests
        table does.
        """
        return None

    def local_disk_roots(self) -> Dict[str, str]:
        """Returns {name: path} for directories this backend writes locally.

        Consumed by the server's local-disk accounting, which needs to know
        which trees on the node's own disk grow with file-mount traffic.
        Backends that keep everything on shared storage return nothing.
        These roots are also where git exclusion is skipped as untrusted
        user content (sky.data.storage_utils.is_server_staged); on a
        containment-exempt server, content outside every root gets no skip.
        """
        return {}

    def download_tmp_base_dir(self) -> Optional[str]:
        """Return the base directory for download tmp cleanup.

        Returns None if downloads share the persistent log directory
        (no separate cleanup needed).
        These roots are also where git exclusion is skipped as untrusted
        user content (sky.data.storage_utils.is_server_staged).
        """
        return None

    @abc.abstractmethod
    def reset_on_startup(self) -> None:
        """Called on server startup to clean up ephemeral client state."""
        raise NotImplementedError

    def get_staging_dir(self, user_id: str, blob_id: str) -> pathlib.Path:
        """Return the staging directory path for an in-progress upload."""
        return self.blobs_dir(user_id) / '.staging' / blob_id

    def get_target_dir(self, user_id: str, blob_id: str) -> pathlib.Path:
        """Return the final blob directory path."""
        return self.blobs_dir(user_id) / blob_id


_blob_storage: Optional[BlobStorage] = None


def get_blob_storage() -> BlobStorage:
    """Get the registered blob storage backend."""
    global _blob_storage
    if _blob_storage is None:
        logger.debug('get_blob_storage: no backend registered, '
                     'using LocalFilesystemBlobStorage')
        # Avoid circular deps
        # pylint: disable=import-outside-toplevel
        from sky.server.blob import local_blob_storage as lbs
        _blob_storage = lbs.LocalFilesystemBlobStorage()
    return _blob_storage


def set_blob_storage(backend: BlobStorage) -> None:
    """Set the blob storage backend.

    Called by plugins via
    ``ExtensionContext.register_blob_storage()``.
    """
    global _blob_storage
    _blob_storage = backend
