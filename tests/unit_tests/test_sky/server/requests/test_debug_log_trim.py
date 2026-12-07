"""Tests for trimming request debug logs under the disk limit."""
import os
import pathlib
import time
from unittest import mock

import pytest

from sky.server import daemons
from sky.server import local_disk
from sky.server.requests import debug_log_trim
from sky.server.requests import payloads
from sky.server.requests import requests
from sky.server.requests.requests import RequestStatus

_LIMIT = 1_000_000_000
_TARGET = int(_LIMIT * debug_log_trim.TRIM_THRESHOLD_FRACTION)
_FILE_BYTES = 64 * 1024


def _dummy():
    return None


@pytest.fixture()
def isolated_database(tmp_path):
    """An isolated request database and log directories for each test."""
    debug_log_dir = tmp_path / 'debug_logs'
    debug_log_dir.mkdir()
    (tmp_path / 'logs').mkdir()
    with mock.patch('sky.server.constants.API_SERVER_REQUEST_DB_PATH',
                    str(tmp_path / 'requests.db')), \
            mock.patch('sky.server.constants.REQUEST_LOG_PATH_PREFIX',
                       str(tmp_path / 'logs')), \
            mock.patch('sky.sky_logging.DEBUG_LOG_DIR', str(debug_log_dir)):
        requests._DB = None
        yield debug_log_dir
        requests._DB = None


def _snapshot(used_bytes: int, charged: bool = True) -> local_disk.Snapshot:
    root = local_disk.RootUsage(path='/unused',
                                used_bytes=used_bytes,
                                files=0,
                                truncated=False,
                                mountpoint='/fs')
    filesystem = local_disk.FilesystemUsage(mountpoint='/fs',
                                            size_bytes=10 * _LIMIT,
                                            avail_bytes=5 * _LIMIT,
                                            charged_to_ephemeral=charged)
    return local_disk.Snapshot(roots={'request_debug_logs': root},
                               filesystems={'/fs': filesystem},
                               budget=None,
                               duration_seconds=0.0)


@pytest.fixture()
def disk(monkeypatch):
    """Sets the declared limit and the measured use of each pass."""
    state = {
        'budget': local_disk.Budget(total_bytes=_LIMIT,
                                    source=local_disk.BUDGET_SOURCE_LIMIT),
        'used': 0,
        'charged': True,
        'scans': 0,
    }

    def scan():
        state['scans'] += 1
        return _snapshot(state['used'], state['charged'])

    monkeypatch.setattr(local_disk, 'budget', lambda: state['budget'])
    monkeypatch.setattr(local_disk, 'scan', scan)
    return state


async def _add_request(request_id: str, status: RequestStatus) -> None:
    await requests.create_if_not_exists_async(
        requests.Request(request_id=request_id,
                         name='test-request',
                         entrypoint=_dummy,
                         request_body=payloads.RequestBody(),
                         status=status,
                         created_at=time.time(),
                         user_id='test-user'))


def _write_log(debug_log_dir: pathlib.Path, request_id: str,
               age_seconds: float) -> pathlib.Path:
    path = debug_log_dir / f'{request_id}.log'
    path.write_bytes(b'x' * _FILE_BYTES)
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))
    return path


def _allocated(path: pathlib.Path) -> int:
    return os.stat(path).st_blocks * 512


@pytest.mark.asyncio
async def test_no_limit_does_nothing(isolated_database, disk):
    disk['budget'] = None
    disk['used'] = 2 * _LIMIT
    log = _write_log(isolated_database, 'old-req', 3600)

    assert await debug_log_trim.trim_debug_logs() is None
    assert log.exists()
    assert disk['scans'] == 0


@pytest.mark.asyncio
async def test_request_only_does_nothing(isolated_database, disk):
    """A request is not enforced, so there is nothing to stay under."""
    disk['budget'] = local_disk.Budget(total_bytes=_LIMIT,
                                       source=local_disk.BUDGET_SOURCE_REQUEST)
    disk['used'] = 2 * _LIMIT
    log = _write_log(isolated_database, 'old-req', 3600)

    assert await debug_log_trim.trim_debug_logs() is None
    assert log.exists()


@pytest.mark.asyncio
async def test_debug_logs_on_a_volume_are_left(isolated_database, disk):
    disk['used'] = 2 * _LIMIT
    disk['charged'] = False
    log = _write_log(isolated_database, 'old-req', 3600)

    assert await debug_log_trim.trim_debug_logs() is None
    assert log.exists()


@pytest.mark.asyncio
async def test_under_threshold_deletes_nothing(isolated_database, disk):
    disk['used'] = _TARGET
    log = _write_log(isolated_database, 'old-req', 3600)
    await _add_request('old-req', RequestStatus.SUCCEEDED)

    result = await debug_log_trim.trim_debug_logs()

    assert result is not None
    assert result.removed_files == 0
    assert not result.still_over
    assert log.exists()


@pytest.mark.asyncio
async def test_deletes_oldest_finished_logs_until_under(isolated_database,
                                                        disk):
    oldest = _write_log(isolated_database, 'oldest', 4000)
    second = _write_log(isolated_database, 'second', 3000)
    third = _write_log(isolated_database, 'third', 2000)
    running = _write_log(isolated_database, 'running', 5000)
    fresh = _write_log(isolated_database, 'fresh', 0)
    daemon_log = _write_log(isolated_database,
                            daemons.INTERNAL_REQUEST_DAEMONS[0].id, 6000)
    not_a_log = isolated_database / 'notes.txt'
    not_a_log.write_text('x')
    for request_id in ('oldest', 'second', 'third', 'fresh'):
        await _add_request(request_id, RequestStatus.SUCCEEDED)
    await _add_request('running', RequestStatus.RUNNING)
    # Over by just more than the oldest finished log: the two oldest go.
    disk['used'] = _TARGET + _allocated(oldest) + 1

    result = await debug_log_trim.trim_debug_logs()

    assert result is not None
    assert not oldest.exists()
    assert not second.exists()
    assert result.removed_files == 2
    assert result.removed_bytes == 2 * _allocated(third)
    assert not result.still_over
    for kept in (third, running, fresh, daemon_log, not_a_log):
        assert kept.exists(), kept


@pytest.mark.asyncio
async def test_logs_without_a_request_row_are_deleted(isolated_database, disk):
    orphan = _write_log(isolated_database, 'orphan', 3600)
    disk['used'] = _TARGET + 1

    result = await debug_log_trim.trim_debug_logs()

    assert result is not None
    assert result.removed_files == 1
    assert not orphan.exists()


@pytest.mark.asyncio
async def test_still_over_when_logs_run_out(isolated_database, disk):
    old = _write_log(isolated_database, 'old', 3600)
    running = _write_log(isolated_database, 'running', 3600)
    await _add_request('old', RequestStatus.FAILED)
    await _add_request('running', RequestStatus.PENDING)
    disk['used'] = 2 * _LIMIT

    with mock.patch.object(debug_log_trim, 'logger') as mock_logger:
        result = await debug_log_trim.trim_debug_logs()

    assert result is not None
    assert result.removed_files == 1
    assert result.still_over
    assert not old.exists()
    assert running.exists()
    mock_logger.warning.assert_called_once()
    assert 'still over' in mock_logger.warning.call_args[0][0]


@pytest.mark.asyncio
async def test_works_across_status_query_chunks(isolated_database, disk,
                                                monkeypatch):
    monkeypatch.setattr(debug_log_trim, '_QUERY_CHUNK_SIZE', 2)
    paths = []
    for i in range(5):
        request_id = f'req-{i}'
        paths.append(_write_log(isolated_database, request_id, 5000 - i))
        await _add_request(request_id, RequestStatus.CANCELLED)
    # The first chunk is not enough; the second finishes the job.
    disk['used'] = _TARGET + 2 * _allocated(paths[0]) + 1

    result = await debug_log_trim.trim_debug_logs()

    assert result is not None
    assert result.removed_files == 3
    assert [p.exists() for p in paths] == [False, False, False, True, True]
