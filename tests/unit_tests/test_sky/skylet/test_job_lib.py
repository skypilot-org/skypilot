"""Unit tests for sky.skylet.job_lib."""

import os
from unittest import mock

from sky.skylet import constants
from sky.skylet import job_lib
from sky.utils.db import db_utils


def test_add_job_truncates_long_name_in_log_dir(tmp_path):
    """On-cluster log_dir keeps short names and truncates long names safely."""
    short_name = 'my-short-job'
    long_name = 'long-cluster-job-' + 'a' * 283
    utf8_name = 'é' * 150  # 300 UTF-8 bytes
    assert len(long_name) == 300
    assert len(utf8_name.encode('utf-8')) == 300
    db_path = tmp_path / 'jobs.db'
    db = db_utils.SQLiteConn(str(db_path), job_lib.create_table)

    with mock.patch.object(job_lib, '_DB', db):
        short_id, short_dir = job_lib.add_job(
            short_name,
            username='alice',
            run_timestamp='2026-01-01-00-00-00',
            resources_str='1xCPU')
        long_id, long_dir = job_lib.add_job(long_name,
                                            username='alice',
                                            run_timestamp='2026-01-01-00-00-01',
                                            resources_str='1xCPU')
        utf8_id, utf8_dir = job_lib.add_job(utf8_name,
                                            username='alice',
                                            run_timestamp='2026-01-01-00-00-02',
                                            resources_str='1xCPU')
        persisted_long_dir = job_lib.get_log_dir_for_job(long_id)

    assert short_dir == os.path.join(constants.SKY_LOGS_DIRECTORY,
                                     f'{short_id}-{short_name}')
    expected_long = os.path.join(constants.SKY_LOGS_DIRECTORY,
                                 f'{long_id}-{long_name[:200]}')
    assert long_dir == expected_long
    assert persisted_long_dir == expected_long
    assert len(os.path.basename(long_dir).encode('utf-8')) <= 255
    assert utf8_dir == os.path.join(constants.SKY_LOGS_DIRECTORY,
                                    f'{utf8_id}-' + 'é' * 100)
    assert len(os.path.basename(utf8_dir).encode('utf-8')) <= 255
