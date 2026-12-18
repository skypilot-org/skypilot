"""A job driver that exits between the liveness check and the signal in
`job_lib.cancel_jobs` does not fail the cancel."""
from unittest import mock

import pytest

from sky.skylet import job_lib

_JOB_ID = 5
_PID = 4321


@pytest.fixture(name='cancel_env')
def _cancel_env(tmp_path):
    """Patches the job table and the scheduler around `cancel_jobs`."""
    record = {'job_id': _JOB_ID, 'pid': _PID}
    with mock.patch.object(job_lib, '_get_jobs_by_ids',
                           return_value=[record]), \
         mock.patch.object(job_lib, '_get_lock_path',
                           return_value=str(tmp_path / 'job.lock')), \
         mock.patch.object(job_lib, '_is_job_driver_process_running',
                           return_value=True), \
         mock.patch.object(job_lib, 'get_status_no_lock') as get_status, \
         mock.patch.object(job_lib, '_set_status_no_lock') as set_status, \
         mock.patch.object(job_lib.scheduler, 'schedule_step'):
        yield get_status, set_status


def test_driver_gone_before_getpgid_after_job_finished(cancel_env):
    """The driver exits right after the check, and the job had already
    finished: nothing to signal and nothing to cancel."""
    get_status, set_status = cancel_env
    get_status.return_value = job_lib.JobStatus.SUCCEEDED
    with mock.patch.object(job_lib.os, 'getpgid',
                           side_effect=ProcessLookupError), \
         mock.patch.object(job_lib.os, 'killpg') as killpg:
        cancelled = job_lib.cancel_jobs([_JOB_ID])
    assert not cancelled
    killpg.assert_not_called()
    set_status.assert_not_called()


def test_driver_gone_before_killpg_while_job_running(cancel_env):
    """The driver exits between getpgid and killpg while the job still
    reads RUNNING: the job is marked cancelled, as for a delivered signal."""
    get_status, set_status = cancel_env
    get_status.return_value = job_lib.JobStatus.RUNNING
    with mock.patch.object(job_lib.os, 'getpgid', return_value=_PID), \
         mock.patch.object(job_lib.os, 'killpg',
                           side_effect=ProcessLookupError):
        cancelled = job_lib.cancel_jobs([_JOB_ID])
    assert cancelled == [_JOB_ID]
    set_status.assert_called_once_with(_JOB_ID, job_lib.JobStatus.CANCELLED)


def test_signal_delivered(cancel_env):
    """The common path is unchanged: the process group gets SIGTERM."""
    get_status, set_status = cancel_env
    get_status.return_value = job_lib.JobStatus.RUNNING
    with mock.patch.object(job_lib.os, 'getpgid', return_value=_PID), \
         mock.patch.object(job_lib.os, 'killpg') as killpg:
        cancelled = job_lib.cancel_jobs([_JOB_ID])
    killpg.assert_called_once_with(_PID, job_lib.signal.SIGTERM)
    assert cancelled == [_JOB_ID]
    set_status.assert_called_once_with(_JOB_ID, job_lib.JobStatus.CANCELLED)


def test_other_signal_errors_still_raise(cancel_env):
    """Only a vanished process is tolerated; a permission error still fails
    the cancel."""
    get_status, _ = cancel_env
    get_status.return_value = job_lib.JobStatus.RUNNING
    with mock.patch.object(job_lib.os, 'getpgid', return_value=_PID), \
         mock.patch.object(job_lib.os, 'killpg',
                           side_effect=PermissionError):
        with pytest.raises(PermissionError):
            job_lib.cancel_jobs([_JOB_ID])
