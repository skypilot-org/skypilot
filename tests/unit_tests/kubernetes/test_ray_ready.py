"""Tests for the two-stage Ray readiness wait (sky/provision/kubernetes/ray_ready).

The wait is stdlib-only with injectable probes/clock/sleep, so these tests
run without a cluster and without the Kubernetes client.
"""

import pytest

from sky.provision.kubernetes import ray_ready


class FakeClock:
    """Deterministic clock: sleep() advances time instead of waiting."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _healthy(port=6380, healthy=True, needs_restart=False):
    return (port, healthy, needs_restart)


def test_probe_command_uses_default_port():
    cmd = ray_ready.gcs_port_probe_command()
    assert '6380' in cmd
    assert '/dev/tcp/127.0.0.1/${RAY_PORT}' in cmd
    assert 'ray_port.json' in cmd


def test_probe_command_uses_given_default_port():
    cmd = ray_ready.gcs_port_probe_command(default_port=7000)
    assert '7000' in cmd
    assert '6380' not in cmd


def test_ready_immediately():
    clock = FakeClock()
    port_calls = []
    healthy_calls = []

    def check_port_open():
        port_calls.append(1)
        return True

    def check_healthy():
        healthy_calls.append(1)
        return _healthy()

    result = ray_ready.wait_for_ray_cluster_ready(
        check_healthy, check_port_open, sleep=clock.sleep, clock=clock.time)
    assert result == (6380, True, False)
    assert len(port_calls) == 1
    assert len(healthy_calls) == 1
    assert clock.now == 0.0  # no sleeping when everything is already ready


def test_waits_for_port_then_for_quorum():
    clock = FakeClock()
    port_attempts = [False, False, True]
    healthy_attempts = [False, False, True]
    healthy_calls = []

    def check_port_open():
        return port_attempts.pop(0)

    def check_healthy():
        healthy_calls.append(1)
        return _healthy(healthy=healthy_attempts.pop(0))

    result = ray_ready.wait_for_ray_cluster_ready(
        check_healthy,
        check_port_open,
        timeout=90,
        sleep=clock.sleep,
        clock=clock.time)
    assert result == (6380, True, False)
    # 2 cheap port sleeps (0.2 s) + 2 quorum sleeps (1 s): the expensive
    # full query ran 3 times total, not once per port probe.
    assert clock.sleeps == [0.2, 0.2, 1.0, 1.0]
    assert len(healthy_calls) == 3


def test_port_never_opens_times_out_without_full_check():
    clock = FakeClock()
    healthy_calls = []

    def check_healthy():
        healthy_calls.append(1)
        return _healthy()

    result = ray_ready.wait_for_ray_cluster_ready(
        check_healthy,
        lambda: False,
        timeout=10,
        sleep=clock.sleep,
        clock=clock.time,
        default_ray_port=7000)
    assert result == (7000, False, True)
    assert healthy_calls == []
    assert clock.now == pytest.approx(10.0, abs=0.2)


def test_quorum_never_reached_times_out_with_last_check():
    clock = FakeClock()
    healthy_calls = []

    def check_healthy():
        healthy_calls.append(1)
        return (7001, False, True)

    result = ray_ready.wait_for_ray_cluster_ready(
        check_healthy,
        lambda: True,
        timeout=10,
        sleep=clock.sleep,
        clock=clock.time)
    # Same outcome as the legacy loop's timeout path: the caller (re)starts
    # Ray on the head and workers.
    assert result == (7001, False, True)
    assert len(healthy_calls) >= 9  # one full check per second for 10 s
    assert clock.now == pytest.approx(10.0, abs=1.0)


def test_head_needs_restart_propagates_when_healthy():
    # When the cluster is healthy, needs_restart is False; the caller skips
    # starting Ray. (The legacy loop set the same values from the same
    # check.)
    clock = FakeClock()
    result = ray_ready.wait_for_ray_cluster_ready(
        lambda: (6380, True, False),
        lambda: True,
        sleep=clock.sleep,
        clock=clock.time)
    assert result == (6380, True, False)
