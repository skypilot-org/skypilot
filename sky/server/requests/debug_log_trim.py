"""Trims request debug logs to keep the server under its disk limit.

With SKYPILOT_SERVER_ENABLE_REQUEST_DEBUG_LOGGING set, every request writes
a debug log to local disk, and the requests GC deletes it with the request,
by age alone. A busy server can therefore fill its disk with debug logs well
inside the retention window. On Kubernetes, a container that passes its
ephemeral-storage limit is evicted.

When the container declares an ephemeral-storage limit, this daemon deletes
the oldest debug logs of finished requests whenever the server's measured
local disk use passes ``TRIM_THRESHOLD_FRACTION`` of the limit, until it is
back under. Debug logs are only diagnostics, so they are the first thing to
go; request logs, which clients read back, are not touched.

The measurement is ``local_disk.scan()``: the trees the server writes, not
the whole writable layer, so the container's real use can be higher. With no
declared limit, nothing is measured or deleted.
"""
import asyncio
import dataclasses
import os
import pathlib
import stat
import time
import traceback
from typing import List, Optional, Set, Tuple

from sky import sky_logging
from sky.server import daemons
from sky.server import local_disk
from sky.server.requests import requests as requests_lib

logger = sky_logging.init_logger(__name__)

# Share of the ephemeral-storage limit the server's measured disk use is
# kept under.
TRIM_THRESHOLD_FRACTION = 0.9
# How often each server checks. Short, because a busy server can write
# gigabytes of debug logs an hour; a pass under the threshold costs only the
# scan.
TRIM_INTERVAL_SECONDS = 60
# A debug log modified this recently is never deleted, whatever its
# request's state: its request may be about to write to it.
_MIN_AGE_SECONDS = 60
# The name local_disk.local_roots() gives the debug log directory.
_DEBUG_LOGS_ROOT = 'request_debug_logs'
# Request IDs per status query.
_QUERY_CHUNK_SIZE = 500
# Bytes per st_blocks unit, fixed by POSIX.
_BLOCK_SIZE = 512


@dataclasses.dataclass
class _DebugLog:
    request_id: str
    path: str
    mtime: float
    # Allocated bytes, as local_disk counts them.
    allocated_bytes: int


@dataclasses.dataclass
class TrimResult:
    """What one pass found and did."""
    limit_bytes: int
    used_bytes: int
    target_bytes: int
    removed_files: int = 0
    removed_bytes: int = 0

    @property
    def still_over(self) -> bool:
        return self.used_bytes - self.removed_bytes > self.target_bytes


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


async def _unfinished(request_ids: List[str]) -> Set[str]:
    """Returns the IDs in *request_ids* whose request has not finished."""
    tasks = await requests_lib.get_request_tasks_async(
        req_filter=requests_lib.RequestTaskFilter(
            request_ids=request_ids,
            status=requests_lib.RequestStatus.active_statuses(),
            fields=['request_id']))
    return {task.request_id for task in tasks}


async def trim_debug_logs() -> Optional[TrimResult]:
    """Runs one trim pass.

    Returns None when there is nothing to measure against: no declared
    ephemeral-storage limit, or debug logs that do not count against it.
    """
    declared = local_disk.budget()
    if declared is None or not declared.enforced:
        return None
    snapshot = await asyncio.to_thread(local_disk.scan)
    if not snapshot.is_charged_to_ephemeral(_DEBUG_LOGS_ROOT):
        # On a volume, or not measured: deleting them would not move the
        # container's use.
        return None
    result = TrimResult(limit_bytes=declared.total_bytes,
                        used_bytes=snapshot.used_bytes,
                        target_bytes=int(declared.total_bytes *
                                         TRIM_THRESHOLD_FRACTION))
    if not result.still_over:
        return result

    debug_log_dir = pathlib.Path(sky_logging.DEBUG_LOG_DIR)
    candidates = await asyncio.to_thread(_list_debug_logs, debug_log_dir,
                                         time.time() - _MIN_AGE_SECONDS)
    for start in range(0, len(candidates), _QUERY_CHUNK_SIZE):
        batch = candidates[start:start + _QUERY_CHUNK_SIZE]
        unfinished = await _unfinished([log.request_id for log in batch])
        deletable = [log for log in batch if log.request_id not in unfinished]
        needed = (result.used_bytes - result.removed_bytes -
                  result.target_bytes)
        files, freed = await asyncio.to_thread(_unlink_until, deletable, needed)
        result.removed_files += files
        result.removed_bytes += freed
        if not result.still_over:
            break

    gib = 1024**3
    message = (f'Deleted {result.removed_files} request debug log(s), '
               f'{result.removed_bytes / gib:.2f} GiB, oldest first: local '
               f'disk use was {result.used_bytes / gib:.2f} GiB, over '
               f'{TRIM_THRESHOLD_FRACTION:.0%} of the '
               f'{result.limit_bytes / gib:.2f} GiB ephemeral-storage limit.')
    if result.still_over:
        logger.warning(f'{message} Use is still over the threshold: the '
                       'remaining debug logs belong to unfinished requests '
                       'or are new, and other files make up the rest.')
    else:
        logger.info(message)
    return result


async def debug_log_trim_daemon() -> None:
    """Keeps request debug logs under the disk limit, on this server."""
    while True:
        try:
            await trim_debug_logs()
        except asyncio.CancelledError:
            logger.info('Debug log trim daemon cancelled')
            break
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Error trimming request debug logs: {e} '
                         f'traceback: {traceback.format_exc()}')
        await asyncio.sleep(TRIM_INTERVAL_SECONDS)
