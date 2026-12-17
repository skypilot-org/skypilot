"""Abstract interface for request persistence."""

from __future__ import annotations

import abc
import asyncio
import contextlib
from typing import (Any, Dict, Generator, List, Optional, Set, Tuple,
                    TYPE_CHECKING)

if TYPE_CHECKING:
    from sky.server import daemons as daemons_lib
    from sky.server.requests.requests import Request
    from sky.server.requests.requests import RequestStatus
    from sky.server.requests.requests import RequestTaskFilter
    from sky.server.requests.requests import StatusWithMsg


class RequestBackend(abc.ABC):
    """Abstract interface for request persistence and lifecycle."""

    # Whether several API server instances read and write these rows. If so,
    # the retention cleanup deletes expired rows from one instance at a time.
    shared_across_servers: bool = False

    @abc.abstractmethod
    def get_request(self,
                    request_id: str,
                    fields: Optional[List[str]] = None) -> Optional[Request]:
        """Get a request by ID with appropriate locking."""
        raise NotImplementedError

    @abc.abstractmethod
    async def get_request_async(
            self,
            request_id: str,
            fields: Optional[List[str]] = None) -> Optional[Request]:
        """Async version of get_request."""
        raise NotImplementedError

    @abc.abstractmethod
    @contextlib.contextmanager
    def update_request(
            self, request_id: str) -> Generator[Optional[Request], None, None]:
        """Atomic read-modify-write with appropriate locking.

        Yields the request object. Caller modifies it in-place. On context
        exit, the modified request is persisted. If the request doesn't exist,
        yields None.
        """
        raise NotImplementedError

    @contextlib.contextmanager
    def claim_request(
            self, request_id: str) -> Generator[Optional[Request], None, None]:
        """``update_request`` for the executor that is about to run a request.

        A backend shared by several API servers also yields None when another
        server has taken the request over since this server dequeued it. The
        caller must not run the request then.
        """
        with self.update_request(request_id) as request:
            yield request

    async def update_if_status_async(self, request_id: str,
                                     from_statuses: List[RequestStatus],
                                     values: Dict[str, Any]) -> bool:
        """Atomically set columns of a request while it is in from_statuses.

        Backends are expected to override this with a native conditional
        write, e.g. ``UPDATE ... WHERE request_id = ? AND status IN (...)``.
        The default is a compatibility fallback for backends that only
        implement update_request: it reads, decodes, re-encodes and writes
        back the whole row for every call.

        Args:
            request_id: The request to update.
            from_statuses: The statuses the request must be in to be updated.
            values: Column name to stored value, in the form Request.to_row()
                writes it.

        Returns:
            True if the request was updated; False if it does not exist or is
            in another status.
        """

        def _update() -> bool:
            with self.update_request(request_id) as request:
                if request is None or request.status not in from_statuses:
                    return False
                request.apply_stored_values(values)
                return True

        return await asyncio.to_thread(_update)

    @abc.abstractmethod
    async def create_if_not_exists_async(self, request: Request) -> bool:
        """Create a request if it does not exist.

        Returns:
            True if a new request was created, False if it already exists.
        """
        raise NotImplementedError

    @abc.abstractmethod
    async def create_or_refresh_internal_daemon_async(
            self, request: 'Request') -> bool:
        """For an internal daemon request: insert a fresh PENDING row or
        refresh env-bearing columns on an existing row.

        Returns True if a new row was inserted (caller should enqueue
        the request onto the task queue), False if an existing row was
        refreshed in-place (the task_queue entry from the original
        creator stays in place; do NOT enqueue again).

        Atomic + idempotent under concurrent callers. Replaces
        `create_if_not_exists_async` on the daemon submission path:
        the dedup contract is identical (exactly one concurrent caller
        gets True), but losing callers also UPDATE `request_body`,
        `name`, and `schedule_type` on the existing row so the
        persisted `env_vars` reflect the current process's
        `os.environ` rather than whatever the original creator
        captured (which may be from a previous deployment generation,
        e.g. across a rolling update).
        """
        raise NotImplementedError

    @abc.abstractmethod
    async def delete_orphan_internal_daemons_async(
        self,
        internal_daemons: List['daemons_lib.InternalRequestDaemon'],
    ) -> None:
        """Delete daemon-shaped rows whose `request_id` is not in
        `internal_daemons` (daemon was renamed / removed in code),
        along with any task_queue entries (for backends with a
        persistent queue).

        Idempotent under concurrent callers.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def query_requests(self, req_filter: RequestTaskFilter) -> List[Request]:
        """Query requests matching the filter."""
        raise NotImplementedError

    @abc.abstractmethod
    async def query_requests_async(
            self, req_filter: RequestTaskFilter) -> List[Request]:
        """Async version of query_requests."""
        raise NotImplementedError

    @abc.abstractmethod
    async def delete_requests(self, request_ids: List[str]) -> None:
        """Delete requests by their IDs."""
        raise NotImplementedError

    @abc.abstractmethod
    async def update_status_async(self, request_id: str,
                                  status: RequestStatus) -> None:
        """Update the status of a request."""
        raise NotImplementedError

    @abc.abstractmethod
    async def update_status_msg_async(self, request_id: str,
                                      status_msg: str) -> None:
        """Update the status message of a request."""
        raise NotImplementedError

    @abc.abstractmethod
    def kill_requests(self,
                      request_ids: Optional[List[str]] = None,
                      user_id: Optional[str] = None) -> List[str]:
        """Kill requests and set their status to CANCELLED.

        Returns:
            A list of request IDs that were cancelled.
        """
        raise NotImplementedError

    @abc.abstractmethod
    async def kill_request_async(self, request_id: str) -> bool:
        """Kill a single request and set its status to cancelled.

        Returns:
            True if the request was killed, False otherwise.
        """
        raise NotImplementedError

    @abc.abstractmethod
    async def get_latest_request_id_async(self) -> Optional[str]:
        """Get the most recent request ID."""
        raise NotImplementedError

    @abc.abstractmethod
    def get_requests_with_prefix(
            self,
            request_id_prefix: str,
            fields: Optional[List[str]] = None) -> Optional[List[Request]]:
        """Get all requests matching an ID prefix."""
        raise NotImplementedError

    @abc.abstractmethod
    async def get_requests_async_with_prefix(
            self,
            request_id_prefix: str,
            fields: Optional[List[str]] = None) -> Optional[List[Request]]:
        """Async version of get_requests_with_prefix."""
        raise NotImplementedError

    @abc.abstractmethod
    async def get_request_status_async(
            self,
            request_id: str,
            include_msg: bool = False) -> Optional[StatusWithMsg]:
        """Get the status (and optionally status_msg) of a request."""
        raise NotImplementedError

    @abc.abstractmethod
    async def get_api_request_ids_start_with(self,
                                             incomplete: str) -> List[str]:
        """Get request IDs for shell completion."""
        raise NotImplementedError

    @abc.abstractmethod
    def get_active_file_mounts_blob_ids(self) -> Set[str]:
        """Get blob IDs referenced by active (PENDING/RUNNING) requests."""
        raise NotImplementedError

    @abc.abstractmethod
    def get_shutdown_active_requests(self) -> List[Tuple[str, str]]:
        """Get (request_id, name) pairs to wait for during graceful shutdown."""
        raise NotImplementedError

    def reset_on_startup(self) -> None:
        """Called on server startup for backend-specific initialization."""


_storage_backend: Optional[RequestBackend] = None


def get_request_backend() -> RequestBackend:
    """Get the registered request backend."""
    global _storage_backend
    if _storage_backend is None:
        # pylint: disable=import-outside-toplevel
        from sky.server.requests.requests import SqliteRequestBackend

        _storage_backend = SqliteRequestBackend()
    return _storage_backend


def set_request_backend(backend: RequestBackend) -> None:
    """Set the request backend."""
    global _storage_backend
    _storage_backend = backend
