"""Unit tests for sky.skylet.job_lib."""

import os
from unittest import mock

from sky.skylet import constants
from sky.skylet import job_lib
from sky.utils.db import db_utils


def test_add_job_long_name_omits_name_from_log_dir(tmp_path):
    """On-cluster log_dir must not embed job_name (avoids ENAMETOOLONG)."""
    long_name = 'long-cluster-job-' + 'a' * 283
    assert len(long_name) == 300
    db_path = tmp_path / 'jobs.db'
    db = db_utils.SQLiteConn(str(db_path), job_lib.create_table)

    with mock.patch.object(job_lib, '_DB', db):
        job_id, log_dir = job_lib.add_job(long_name,
                                          username='alice',
                                          run_timestamp='2026-01-01-00-00-00',
                                          resources_str='1xCPU')
        persisted_log_dir = job_lib.get_log_dir_for_job(job_id)

    expected = os.path.join(constants.SKY_LOGS_DIRECTORY, f'job-{job_id}')
    assert log_dir == expected
    assert persisted_log_dir == expected
    assert long_name not in log_dir
    assert len(os.path.basename(log_dir).encode('utf-8')) <= 255
