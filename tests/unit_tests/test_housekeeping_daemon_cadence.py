"""Tests for housekeeping daemon wake intervals, jitter and DB errors."""
import asyncio
import threading
from unittest import mock

import pytest

from sky import global_user_state
from sky import skypilot_config
from sky.server.requests import requests as requests_lib
from sky.utils import asyncio_utils


class _StopLoop(Exception):
    """Raised from the patched sleep to break the daemon's `while True`."""


def _sleep_recorder(recorded):

    async def fake_sleep(secs):
        recorded.append(secs)
        raise _StopLoop

    return fake_sleep


@pytest.mark.asyncio
async def test_requests_gc_interval_is_independent_of_retention():
    """The wake interval must not scale with the retention window.

    A long retention window means rows are kept longer, not that eligible
    rows should be left to accumulate between passes.
    """
    slept = []
    # 30 days of retention: if the interval tracked retention, the daemon
    # would sleep for 30 days and each pass would have a month of rows.
    with mock.patch.object(skypilot_config, 'reload_config'), \
         mock.patch.object(skypilot_config, 'get_nested',
                           return_value=24 * 30), \
         mock.patch.object(requests_lib,
                           'clean_finished_requests_with_retention',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio_utils, 'sleep_startup_jitter',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio, 'sleep', _sleep_recorder(slept)):
        with pytest.raises(_StopLoop):
            await requests_lib.requests_gc_daemon()

    assert slept == [requests_lib._REQUESTS_GC_INTERVAL_SECONDS]
    assert requests_lib._REQUESTS_GC_INTERVAL_SECONDS == 3600


@pytest.mark.asyncio
async def test_requests_gc_interval_same_for_short_retention():
    """A short retention window does not shorten the interval either."""
    slept = []
    with mock.patch.object(skypilot_config, 'reload_config'), \
         mock.patch.object(skypilot_config, 'get_nested', return_value=1), \
         mock.patch.object(requests_lib,
                           'clean_finished_requests_with_retention',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio_utils, 'sleep_startup_jitter',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio, 'sleep', _sleep_recorder(slept)):
        with pytest.raises(_StopLoop):
            await requests_lib.requests_gc_daemon()

    assert slept == [requests_lib._REQUESTS_GC_INTERVAL_SECONDS]


@pytest.mark.asyncio
async def test_cluster_event_interval_is_independent_of_retention():
    """Same for the cluster-event retention daemon.

    Its default retention is 30 days, so an interval derived from retention
    left it waking roughly once a month.
    """
    slept = []
    with mock.patch.object(skypilot_config, 'reload_config'), \
         mock.patch.object(skypilot_config, 'get_nested',
                           return_value=24 * 30), \
         mock.patch.object(global_user_state,
                           'cleanup_cluster_events_with_retention'), \
         mock.patch.object(asyncio_utils, 'sleep_startup_jitter',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio, 'sleep', _sleep_recorder(slept)):
        with pytest.raises(_StopLoop):
            await global_user_state.cluster_event_retention_daemon()

    assert slept == [global_user_state.CLUSTER_EVENT_DAEMON_INTERVAL_SECONDS]
    assert global_user_state.CLUSTER_EVENT_DAEMON_INTERVAL_SECONDS == 3600


@pytest.mark.asyncio
async def test_startup_jitter_bounded_and_random():
    """sleep_startup_jitter sleeps within [0, max) and varies between calls."""
    slept = []

    async def fake_sleep(secs):
        slept.append(secs)

    with mock.patch.object(asyncio, 'sleep', fake_sleep):
        for _ in range(50):
            await asyncio_utils.sleep_startup_jitter('t', max_seconds=100)

    assert len(slept) == 50
    assert all(0 <= s < 100 for s in slept), slept
    # Identical values across 50 draws would mean it is not random.
    assert len(set(slept)) > 40, 'delays are not spread out'


@pytest.mark.asyncio
async def test_startup_jitter_disabled_does_not_sleep():
    slept = []

    async def fake_sleep(secs):
        slept.append(secs)

    with mock.patch.object(asyncio, 'sleep', fake_sleep):
        await asyncio_utils.sleep_startup_jitter('t', max_seconds=0)
        await asyncio_utils.sleep_startup_jitter('t', max_seconds=-1)

    assert not slept


@pytest.mark.asyncio
async def test_gc_daemon_jitters_before_first_pass():
    """The jitter runs before the loop, not between passes."""
    order = []

    async def fake_jitter(*_args, **_kwargs):
        order.append('jitter')

    async def fake_clean(*_args, **_kwargs):
        order.append('pass')

    async def fake_sleep(_secs):
        order.append('interval')
        raise _StopLoop

    with mock.patch.object(skypilot_config, 'reload_config'), \
         mock.patch.object(skypilot_config, 'get_nested', return_value=24), \
         mock.patch.object(requests_lib,
                           'clean_finished_requests_with_retention',
                           fake_clean), \
         mock.patch.object(asyncio_utils, 'sleep_startup_jitter',
                           fake_jitter), \
         mock.patch.object(asyncio, 'sleep', fake_sleep):
        with pytest.raises(_StopLoop):
            await requests_lib.requests_gc_daemon()

    assert order == ['jitter', 'pass', 'interval'], order


def _failing_then_working_reload(threads):
    """A reload_config that fails once, as on a database outage."""

    def reload_config():
        threads.append(threading.current_thread())
        if len(threads) == 1:
            raise RuntimeError('database is down')

    return reload_config


def _stop_on_second_sleep():
    sleeps = []

    async def fake_sleep(secs):
        sleeps.append(secs)
        if len(sleeps) == 2:
            raise _StopLoop

    return fake_sleep


@pytest.mark.asyncio
async def test_requests_gc_survives_failed_config_reload():
    """A database error in one pass must not end the requests GC daemon."""
    threads = []
    clean = mock.AsyncMock()
    with mock.patch.object(skypilot_config, 'reload_config',
                           _failing_then_working_reload(threads)), \
         mock.patch.object(skypilot_config, 'get_nested', return_value=24), \
         mock.patch.object(requests_lib,
                           'clean_finished_requests_with_retention', clean), \
         mock.patch.object(asyncio_utils, 'sleep_startup_jitter',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio, 'sleep', _stop_on_second_sleep()):
        with pytest.raises(_StopLoop):
            await requests_lib.requests_gc_daemon()

    clean.assert_awaited_once_with(24 * 3600)
    assert threading.current_thread() not in threads


@pytest.mark.asyncio
async def test_cluster_event_retention_survives_failed_config_reload():
    """Same for the cluster event daemon, whose deletes also run off-loop."""
    reload_threads = []
    delete_threads = []

    def record_thread(*_args):
        delete_threads.append(threading.current_thread())
        return 0

    with mock.patch.object(skypilot_config, 'reload_config',
                           _failing_then_working_reload(reload_threads)), \
         mock.patch.object(skypilot_config, 'get_nested', return_value=24), \
         mock.patch.object(global_user_state,
                           'cleanup_cluster_events_with_retention',
                           record_thread), \
         mock.patch.object(global_user_state,
                           'cleanup_launch_attempts_with_retention',
                           record_thread), \
         mock.patch.object(asyncio_utils, 'sleep_startup_jitter',
                           mock.AsyncMock()), \
         mock.patch.object(asyncio, 'sleep', _stop_on_second_sleep()):
        with pytest.raises(_StopLoop):
            await global_user_state.cluster_event_retention_daemon()

    # One pass: every event type, then the launch attempts.
    assert len(delete_threads) == len(global_user_state.ClusterEventType) + 1
    assert threading.current_thread() not in reload_threads + delete_threads
