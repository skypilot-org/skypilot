"""Frees local disk before the API server passes its ephemeral-storage limit.

On Kubernetes, a container that passes its ephemeral-storage limit is
evicted. Most of what the API server writes to local disk is deleted only by
age, on the requests GC's hourly schedule: for example, with
SKYPILOT_SERVER_ENABLE_REQUEST_DEBUG_LOGGING set, every request writes a debug
log that is deleted only with its request. A busy server can therefore reach
its limit well inside the retention window.

When the container declares an ephemeral-storage limit, this GC measures the
server's local disk use with ``local_disk.scan()`` every
``GC_INTERVAL_SECONDS``. Whenever the use is above
``local_disk.BUDGET_FRACTION`` of the limit, it runs the reclaimers in
``_RECLAIMERS``, in order, until the use is back under. Write admission can
also run them through ``reclaim()``, to make room for a write that would not
fit. Each reclaimer deletes only its own kind of data:

- Request debug logs of finished requests, oldest first, succeeded requests'
  before failed and cancelled ones'. Debug logs are only diagnostics; request
  logs, which clients read back, are not touched.

The measurement covers only what ``local_disk.scan()`` counts, not the whole
writable layer, so the container's real use can be higher. With no declared
limit, nothing is measured or deleted.
"""
import asyncio
import dataclasses
import os
import pathlib
import stat
import threading
import time
import traceback
from typing import Callable, Dict, List, Optional, Tuple

from sky import sky_logging
from sky.server import daemons
from sky.server import local_disk
from sky.server.requests import requests as requests_lib

logger = sky_logging.init_logger(__name__)

# How often each server checks. Short, because a busy server can write
# gigabytes of debug logs an hour; a pass under the threshold costs only the
# scan.
GC_INTERVAL_SECONDS = 60
# A debug log modified this recently is never deleted, whatever its
# request's state: its request may be about to write to it.
_MIN_AGE_SECONDS = 60
# Request IDs per status query.
_QUERY_CHUNK_SIZE = 500
# Bytes per st_blocks unit, fixed by POSIX.
_BLOCK_SIZE = 512
_GIB = 1024**3

# Serializes reclaiming: the daemon and write admission can both run it.
_reclaim_lock = threading.Lock()


@dataclasses.dataclass(frozen=True)
class _Reclaimer:
    """One kind of data the GC may delete."""
    # What it deletes, for logs.
    description: str
    # The local_disk.local_roots() name of the directory its data is in.
    # The reclaimer is skipped when that directory does not count against
    # the limit, e.g. it is on a persistent volume: deleting from it would
    # not lower the measured use.
    root: str
    # Deletes its data until about the given number of bytes is freed, or
    # nothing deletable is left. Returns (files deleted, bytes freed).
    # Blocking: it runs in a thread.
    reclaim: Callable[[int], Tuple[int, int]]


@dataclasses.dataclass
class GcResult:
    """What one pass found and did."""
    limit_bytes: int
    used_bytes: int
    target_bytes: int
    # Reclaimer description -> (files deleted, bytes freed), for each
    # reclaimer that ran.
    removed: Dict[str, Tuple[int,
                             int]] = dataclasses.field(default_factory=dict)

    @property
    def removed_files(self) -> int:
        return sum(files for files, _ in self.removed.values())

    @property
    def removed_bytes(self) -> int:
        return sum(freed for _, freed in self.removed.values())

    @property
    def still_over(self) -> bool:
        return self.used_bytes - self.removed_bytes > self.target_bytes


# Request debug logs.


@dataclasses.dataclass
class _DebugLog:
    request_id: str
    path: str
    mtime: float
    # Allocated bytes, as local_disk counts them.
    allocated_bytes: int


def _list_debug_logs(debug_log_dir: pathlib.Path,
                     modified_before: float) -> List[_DebugLog]:
    """Lists the debug logs old enough to delete, oldest first."""
    if not debug_log_dir.is_dir():
        return []
    logs = []
    with os.scandir(debug_log_dir) as entries:
        for entry in entries:
            if not entry.name.endswith('.log'):
                continue
            request_id = entry.name[:-len('.log')]
            # A live daemon writes to its log for the lifetime of the server
            # process.
            if daemons.is_daemon_request_id(request_id):
                continue
            try:
                st = os.stat(entry.path, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_mtime >= modified_before:
                continue
            blocks = getattr(st, 'st_blocks', None)
            allocated_bytes = (st.st_size if blocks is None else blocks *
                               _BLOCK_SIZE)
            logs.append(
                _DebugLog(request_id=request_id,
                          path=entry.path,
                          mtime=st.st_mtime,
                          allocated_bytes=allocated_bytes))
    logs.sort(key=lambda log: log.mtime)
    return logs


def _unlink_until(logs: List[_DebugLog], needed_bytes: int) -> Tuple[int, int]:
    """Deletes *logs* in order until *needed_bytes* are freed.

    Returns (files deleted, bytes freed).
    """
    files = 0
    freed = 0
    for log in logs:
        if freed >= needed_bytes:
            break
        try:
            os.unlink(log.path)
        except OSError as e:
            if not isinstance(e, FileNotFoundError):
                logger.debug(f'Could not delete debug log {log.path}: {e}')
            continue
        files += 1
        freed += log.allocated_bytes
    return files, freed


def _statuses(request_ids: List[str]) -> Dict[str, requests_lib.RequestStatus]:
    """Returns the status of each request in *request_ids* that has a row."""
    tasks = requests_lib.get_request_tasks(
        req_filter=requests_lib.RequestTaskFilter(
            request_ids=request_ids, fields=['request_id', 'status']))
    return {task.request_id: task.status for task in tasks}


def _reclaim_debug_logs(needed_bytes: int) -> Tuple[int, int]:
    """Deletes debug logs of finished requests, oldest first.

    Logs of succeeded requests go first, and those of failed and cancelled
    requests only if that is not enough: a failed request's log is the one
    someone may still want to read. Debug logs with no request row (the
    request was already deleted) go first too.
    """
    debug_log_dir = pathlib.Path(sky_logging.DEBUG_LOG_DIR)
    candidates = _list_debug_logs(debug_log_dir, time.time() - _MIN_AGE_SECONDS)
    files = 0
    freed = 0
    # Failed and cancelled requests' logs, oldest first.
    held_back: List[_DebugLog] = []
    for start in range(0, len(candidates), _QUERY_CHUNK_SIZE):
        batch = candidates[start:start + _QUERY_CHUNK_SIZE]
        statuses = _statuses([log.request_id for log in batch])
        first = []
        for log in batch:
            status = statuses.get(log.request_id)
            if status in (None, requests_lib.RequestStatus.SUCCEEDED):
                first.append(log)
            elif status in (requests_lib.RequestStatus.FAILED,
                            requests_lib.RequestStatus.CANCELLED):
                held_back.append(log)
            # Any other status: the request has not finished.
        batch_files, batch_freed = _unlink_until(first, needed_bytes - freed)
        files += batch_files
        freed += batch_freed
        if freed >= needed_bytes:
            return files, freed
    held_files, held_freed = _unlink_until(held_back, needed_bytes - freed)
    return files + held_files, freed + held_freed


# Run in order: what is cheapest to lose goes first.
_RECLAIMERS: List[_Reclaimer] = [
    _Reclaimer(description='request debug logs',
               root='request_debug_logs',
               reclaim=_reclaim_debug_logs),
]


def _run_reclaimers(snapshot: local_disk.Snapshot,
                    needed_bytes: int) -> Dict[str, Tuple[int, int]]:
    """Runs the reclaimers in order until *needed_bytes* are freed.

    Skips a reclaimer whose data does not count against the limit in
    *snapshot*. Returns reclaimer description -> (files deleted, bytes
    freed), for each reclaimer that ran.
    """
    removed: Dict[str, Tuple[int, int]] = {}
    with _reclaim_lock:
        for reclaimer in _RECLAIMERS:
            freed = sum(part for _, part in removed.values())
            if freed >= needed_bytes:
                break
            if not snapshot.is_charged_to_ephemeral(reclaimer.root):
                continue
            removed[reclaimer.description] = reclaimer.reclaim(needed_bytes -
                                                               freed)
    return removed


def _enforced_budget() -> Optional[local_disk.Budget]:
    declared = local_disk.budget()
    if declared is None or not declared.enforced:
        return None
    return declared


def _run_pass(declared: local_disk.Budget) -> GcResult:
    snapshot = local_disk.scan()
    result = GcResult(limit_bytes=declared.total_bytes,
                      used_bytes=snapshot.used_bytes,
                      target_bytes=int(declared.total_bytes *
                                       local_disk.BUDGET_FRACTION))
    if result.still_over:
        result.removed = _run_reclaimers(
            snapshot, result.used_bytes - result.target_bytes)
        _log(result)
    return result


async def run_gc() -> Optional[GcResult]:
    """Runs one pass.

    Returns None when there is nothing to measure against: no declared
    ephemeral-storage limit.
    """
    declared = _enforced_budget()
    if declared is None:
        return None
    return await asyncio.to_thread(_run_pass, declared)


def reclaim(needed_bytes: int) -> int:
    """Frees about *needed_bytes* of local disk now, whatever the use.

    For write admission: before refusing a write that would not fit, it can
    make room by deleting what the GC would delete, in the same order.
    Blocking. Does nothing without a declared ephemeral-storage limit.
    Returns the bytes freed.
    """
    if needed_bytes <= 0 or _enforced_budget() is None:
        return 0
    removed = _run_reclaimers(local_disk.scan(), needed_bytes)
    freed = sum(part for _, part in removed.values())
    if removed:
        logger.info(f'Local disk GC: deleted {_describe(removed)} to make '
                    f'room for a write that needed {needed_bytes / _GIB:.2f} '
                    'GiB more.')
    return freed


def _describe(removed: Dict[str, Tuple[int, int]]) -> str:
    return ', '.join(f'{files} {description} ({freed / _GIB:.2f} GiB)'
                     for description, (files, freed) in removed.items())


def _log(result: GcResult) -> None:
    deleted = _describe(result.removed) or 'nothing'
    message = (f'Local disk GC: local disk use was '
               f'{result.used_bytes / _GIB:.2f} GiB, over '
               f'{local_disk.BUDGET_FRACTION:.0%} of the '
               f'{result.limit_bytes / _GIB:.2f} GiB ephemeral-storage limit. '
               f'Deleted: {deleted}.')
    if result.still_over:
        logger.warning(f'{message} Use is still over the threshold: what is '
                       'left belongs to unfinished requests, is new, or is '
                       'not managed by this GC.')
    else:
        logger.info(message)


async def local_disk_gc_daemon() -> None:
    """Keeps this server's local disk use under its limit."""
    while True:
        try:
            await run_gc()
        except asyncio.CancelledError:
            logger.info('Local disk GC daemon cancelled')
            break
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Error in the local disk GC: {e} '
                         f'traceback: {traceback.format_exc()}')
        await asyncio.sleep(GC_INTERVAL_SECONDS)
