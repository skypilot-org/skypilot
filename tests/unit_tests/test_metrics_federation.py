"""/gpu-metrics carries workload KSM series; /endpoints-metrics federates
serving-engine metrics.

The serving dashboards (vLLM Serving, Autoscaling) read these series from the
central Prometheus: vllm:* via /endpoints-metrics, and Deployment replica
counts + the HPA target via the /gpu-metrics federation.

Also covers the federation observability helpers: FederationStats.summary()
(the timing/size breakdown surfaced in logs) and _handle_federation_result()
(the per-context success/timeout/port-forward-error/error classification),
plus the phase budgets carved out of the per-context timeout.
"""
import asyncio
import re
import subprocess
import threading
import time
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest

from sky import exceptions
from sky.metrics import utils as metrics_utils
from sky.server import metrics as server_metrics

_MIB = 2**20


def test_endpoint_metrics_carries_autoscaling_dashboard_series():
    joined = '\n'.join(metrics_utils.ENDPOINT_METRICS_MATCH_PATTERNS)
    # Serving-engine series + replica panels + the HPA threshold line.
    assert 'vllm:' in joined
    assert 'kube_deployment_' in joined
    assert 'kube_horizontalpodautoscaler_spec_target_metric' in joined


def test_gpu_metrics_keeps_gpu_semantics():
    # The workload KSM series exist solely for endpoint observability and
    # ride /endpoints-metrics, not the GPU federation.
    joined = '\n'.join(metrics_utils.GPU_METRICS_MATCH_PATTERNS)
    assert 'kube_deployment_' not in joined
    assert 'kube_horizontalpodautoscaler' not in joined
    assert 'litellm_' not in joined


def test_gpu_metrics_federates_node_rdma_series():
    # node-exporter's RDMA byte counters (the GPU dashboard's node network
    # panel) plus its NIC error, link and link-rate series, and none of the
    # infiniband collector's other series. Names as node-exporter 1.11 exports
    # them on a RoCE mlx5 node. Plus the RDMA interfaces' link drops.
    name_regexes = [
        m.group(1)
        for m in (re.fullmatch(r'\{__name__=~"(.+)"\}', p)
                  for p in metrics_utils.GPU_METRICS_MATCH_PATTERNS)
        if m
    ]

    def federated(name):
        return any(re.fullmatch(r, name) for r in name_regexes)

    for name in (
            'node_infiniband_port_data_transmitted_bytes_total',
            'node_infiniband_port_data_received_bytes_total',
            'node_infiniband_req_cqes_errors_total',
            'node_infiniband_req_cqes_flush_errors_total',
            'node_infiniband_resp_cqes_errors_total',
            'node_infiniband_resp_cqes_flush_errors_total',
            'node_infiniband_req_remote_invalid_request_errors_total',
            'node_infiniband_link_downed_total',
            'node_infiniband_link_error_recovery_total',
            'node_infiniband_symbol_error_total',
            'node_infiniband_port_errors_received_total',
            'node_infiniband_local_link_integrity_errors_total',
            'node_infiniband_roce_adp_retransmits_total',
            'node_infiniband_local_ack_timeout_errors_total',
            'node_infiniband_rate_bytes_per_second',
    ):
        assert federated(name), name
    for name in (
            'node_infiniband_port_packets_received_total',
            'node_infiniband_multicast_packets_received_total',
            'node_infiniband_rx_write_requests_total',
            'node_infiniband_np_cnp_packets_sent_total',
            'node_infiniband_vl',
    ):
        assert not federated(name), name

    # Link drops of the RDMA interfaces only, not every interface.
    assert not federated('node_network_carrier_down_changes_total')
    drops = 'node_network_carrier_down_changes_total{device=~"rdma.*|ib.*"}'
    assert drops in metrics_utils.GPU_METRICS_MATCH_PATTERNS
    device_regex = re.search(r'device=~"(.+)"', drops).group(1)
    for device in ('rdma5', 'ibs0', 'ibp29s0f0'):
        assert re.fullmatch(device_regex, device), device
    for device in ('eth0', 'enp157s0np0', 'lxc_health', 'lo'):
        assert not re.fullmatch(device_regex, device), device

    # AWS EFA hardware counters (node_amazonefa_*).
    for name in (
            'node_amazonefa_tx_bytes',
            'node_amazonefa_rx_bytes',
            'node_amazonefa_rdma_read_bytes',
            'node_amazonefa_rdma_read_resp_bytes',
            'node_amazonefa_rdma_write_bytes',
            'node_amazonefa_rdma_write_recv_bytes',
            'node_amazonefa_send_bytes',
            'node_amazonefa_recv_bytes',
            'node_amazonefa_rx_drops',
            'node_amazonefa_rdma_read_wr_err',
            'node_amazonefa_rdma_write_wr_err',
            'node_amazonefa_retrans_bytes',
            'node_amazonefa_retrans_pkts',
            'node_amazonefa_retrans_timeout_events',
            'node_amazonefa_impaired_remote_conn_events',
            'node_amazonefa_unresponsive_remote_events',
            'node_amazonefa_rate_bytes_per_second',
    ):
        assert federated(name), name
    for name in (
            'node_amazonefa_lifespan',
            'node_amazonefa_alloc_pd_err',
            'node_amazonefa_submitted_cmds',
    ):
        assert not federated(name), name


def test_endpoint_metrics_federates_litellm(monkeypatch):
    """Router counters survive federation with their cluster attribution."""
    selector = '{__name__=~"litellm_.*"}'
    assert selector in metrics_utils.ENDPOINT_METRICS_MATCH_PATTERNS
    metric = 'litellm_requests_metric_total{model="test-model"} 3\n'
    fetch = AsyncMock(return_value=metric)
    monkeypatch.setattr(metrics_utils, 'send_metrics_request_with_port_forward',
                        fetch)
    monkeypatch.setattr(metrics_utils, '_get_prometheus_target', lambda:
                        ('monitoring', 'prometheus', 9090))

    result = asyncio.run(
        metrics_utils.get_endpoint_metrics_for_context('test-cluster'))

    fetch.assert_awaited_once()
    kwargs = fetch.call_args.kwargs
    assert kwargs['endpoint_path'] == '/federate'
    assert selector in kwargs['match_patterns']
    assert 'litellm_requests_metric_total' in result
    assert 'model="test-model"' in result
    assert 'cluster="test-cluster"' in result
    assert result.rstrip().endswith(' 3')


def test_no_per_pod_phase_series():
    # kube_pod_status_phase is the expensive per-pod family and has no
    # consumer; it must not ride either federation.
    for pats in (metrics_utils.GPU_METRICS_MATCH_PATTERNS,
                 metrics_utils.ENDPOINT_METRICS_MATCH_PATTERNS):
        assert 'kube_pod_status_phase' not in '\n'.join(pats)


def test_endpoint_metrics_route_registered():
    paths = {
        getattr(r, 'path', None) for r in server_metrics.metrics_app.routes
    }
    assert '/endpoints-metrics' in paths
    assert '/gpu-metrics' in paths
    assert hasattr(metrics_utils, 'get_endpoint_metrics_for_context')


# --- FederationStats.summary() ---


def test_federation_stats_summary_empty():
    # No phase finished (e.g. timed out establishing the port-forward).
    stats = metrics_utils.FederationStats()
    assert stats.summary() == 'port_forward=incomplete, federate=incomplete'


def test_federation_stats_summary_port_forward_only():
    # Port-forward done, federate cancelled mid-transfer (the timeout case).
    stats = metrics_utils.FederationStats()
    stats.port_forward_seconds = 0.31
    assert stats.summary() == 'port_forward=0.31s, federate=incomplete'


def test_federation_stats_summary_full():
    stats = metrics_utils.FederationStats()
    stats.port_forward_seconds = 0.29
    stats.federate_seconds = 4.82
    stats.body_bytes = int(64.4 * _MIB)
    stats.wire_bytes = int(3.45 * _MIB)
    stats.content_encoding = 'gzip'
    out = stats.summary()
    assert 'port_forward=0.29s' in out
    assert 'federate=4.82s' in out
    assert 'body=64.4MiB' in out
    assert 'wire=3.45MiB' in out
    assert 'enc=gzip' in out


def test_federation_stats_summary_never_raises_on_missing_bytes():
    # Defensive: summary() runs inside log calls and must never raise, even in
    # the should-not-happen state where federate_seconds is set but the byte
    # fields are not.
    stats = metrics_utils.FederationStats()
    stats.federate_seconds = 1.0
    out = stats.summary()  # must not raise
    assert 'body=unknown' in out
    assert 'wire=unknown' in out


def test_federation_stats_summary_without_port_forward_phase():
    # Slurm federation runs curl on the login node over SSH: there is no
    # port-forward phase, so the breakdown must not report one as
    # 'incomplete'.
    stats = metrics_utils.FederationStats(has_port_forward=False)
    assert stats.summary() == 'federate=incomplete'
    stats.federate_seconds = 0.5
    stats.body_bytes = 2 * 1024 * 1024
    out = stats.summary()
    assert out.startswith('federate=0.50s, body=2.0MiB')
    assert 'port_forward' not in out


# --- _handle_federation_result() classification ---


def test_handle_result_success_appends():
    out = []
    server_metrics._handle_federation_result('ctx', 'gpu-metrics',
                                             'metric_text',
                                             metrics_utils.FederationStats(),
                                             out)
    assert out == ['metric_text']


def test_handle_result_empty_body_appends():
    # An empty federated body is valid and must still be appended.
    out = []
    server_metrics._handle_federation_result('ctx', 'gpu-metrics', '',
                                             metrics_utils.FederationStats(),
                                             out)
    assert out == ['']


def test_handle_result_timeout_not_appended():
    out = []
    server_metrics._handle_federation_result('ctx', 'gpu-metrics',
                                             asyncio.TimeoutError(),
                                             metrics_utils.FederationStats(),
                                             out)
    assert out == []


def test_handle_result_error_not_appended():
    out = []
    server_metrics._handle_federation_result('ctx', 'gpu-metrics',
                                             ValueError('boom'),
                                             metrics_utils.FederationStats(),
                                             out)
    assert out == []


def test_handle_result_base_exception_reraised():
    # KeyboardInterrupt/SystemExit must propagate, not be swallowed.
    out = []
    with pytest.raises(KeyboardInterrupt):
        server_metrics._handle_federation_result(
            'ctx', 'gpu-metrics', KeyboardInterrupt(),
            metrics_utils.FederationStats(), out)
    assert out == []


def test_handle_result_port_forward_startup_not_appended():
    out = []
    server_metrics._handle_federation_result(
        'ctx', 'gpu-metrics', exceptions.PortForwardStartupError('no tunnel'),
        metrics_utils.FederationStats(), out)
    assert out == []


def test_port_forward_startup_error_recorded_under_its_own_outcome(monkeypatch):
    """The tunnel failing to come up is not folded into 'error'.

    PortForwardStartupError subclasses RuntimeError, so without an explicit
    branch ahead of the generic one it classifies as 'error' and the locally
    actionable failure disappears into the one that is not.
    """
    recorded = []
    monkeypatch.setattr(
        metrics_utils, 'record_federation_outcome',
        lambda context, route, outcome: recorded.append(outcome))

    server_metrics._handle_federation_result(
        'ctx', 'gpu-metrics', exceptions.PortForwardStartupError('no tunnel'),
        metrics_utils.FederationStats(), [])
    server_metrics._handle_federation_result('ctx', 'gpu-metrics',
                                             ValueError('bad body'),
                                             metrics_utils.FederationStats(),
                                             [])

    assert recorded == ['port-forward-error', 'error']


# --- phase budgets derived from the per-context timeout ---


def test_port_forward_startup_budget_is_a_fraction_of_the_context_budget():
    # The relationship is the point: a startup wait only means something
    # relative to the budget it has to leave time inside of.
    assert (metrics_utils._PORT_FORWARD_STARTUP_TIMEOUT_SECONDS ==
            metrics_utils.PER_CONTEXT_TIMEOUT_SECONDS *
            metrics_utils._PORT_FORWARD_STARTUP_BUDGET_FRACTION)


def test_port_forward_startup_budget_preserves_five_seconds():
    # Deriving the constant was a refactor, not a retune.
    assert metrics_utils._PORT_FORWARD_STARTUP_TIMEOUT_SECONDS == 5.0


def test_port_forward_startup_budget_leaves_room_for_the_request():
    # A startup wait at or above the whole budget would leave the /federate
    # request, transfer and teardown with nothing.
    assert (0 < metrics_utils._PORT_FORWARD_STARTUP_TIMEOUT_SECONDS <
            metrics_utils.PER_CONTEXT_TIMEOUT_SECONDS)


def test_server_context_budget_is_the_shared_one():
    # The alias must track the definition, or the phase budgets are
    # fractions of a number the routes no longer use.
    assert (server_metrics._PER_CONTEXT_TIMEOUT_SECONDS ==
            metrics_utils.PER_CONTEXT_TIMEOUT_SECONDS)


def test_port_forward_that_never_reports_ready_raises_its_own_error(
        monkeypatch):
    # kubectl alive but silent: the loop runs out of budget with no local
    # port. Used to raise a bare RuntimeError.
    monkeypatch.setattr(metrics_utils, '_PORT_FORWARD_STARTUP_TIMEOUT_SECONDS',
                        0.3)

    # Bound before patching, or the replacement would recurse into itself.
    real_popen = subprocess.Popen

    def silent_process(cmd, **kwargs):
        del cmd
        return real_popen(['sleep', '30'], **kwargs)

    monkeypatch.setattr(metrics_utils.subprocess, 'Popen', silent_process)

    with pytest.raises(exceptions.PortForwardStartupError) as excinfo:
        metrics_utils.start_svc_port_forward('ctx', 'ns', 'svc', 80)

    assert '0.3s' in str(excinfo.value)


def test_port_forward_that_cannot_launch_raises_its_own_error(monkeypatch):
    # No tunnel and no request either, so it belongs in the same bucket as a
    # tunnel that came up but never reported ready.
    def missing_kubectl(cmd, **kwargs):
        del cmd, kwargs
        raise FileNotFoundError('kubectl')

    monkeypatch.setattr(metrics_utils.subprocess, 'Popen', missing_kubectl)

    with pytest.raises(exceptions.PortForwardStartupError) as excinfo:
        metrics_utils.start_svc_port_forward('ctx', 'ns', 'svc', 80)

    assert isinstance(excinfo.value.__cause__, FileNotFoundError)
    assert 'kubectl' in str(excinfo.value)


# ── port-forward teardown stays off the metrics event loop ──────────


def _wait_until(predicate, timeout=10.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_stop_svc_port_forward_off_loop_does_not_wait_for_the_teardown():
    """The caller returns immediately, and the teardown still completes.

    The teardown runs in the `finally` of a coroutine that asyncio.wait_for()
    may be cancelling, so it cannot be awaited; running it inline instead
    charges terminate-and-wait to the loop that also serves /metrics.
    """
    reaped = threading.Event()
    process = MagicMock()

    def slow_wait(timeout=None):
        del timeout
        time.sleep(0.5)
        reaped.set()

    process.wait.side_effect = slow_wait

    start = time.monotonic()
    metrics_utils.stop_svc_port_forward_off_loop(process)
    handed_off_in = time.monotonic() - start

    assert handed_off_in < 0.2, (
        f'caller waited {handed_off_in:.2f}s for the teardown')
    assert _wait_until(reaped.is_set), 'teardown never ran'
    process.terminate.assert_called_once()


def test_stop_svc_port_forward_gives_up_on_an_unreapable_child():
    """The wait after SIGKILL is bounded.

    SIGKILL cannot be caught, so a child that is still unreaped afterwards is
    stuck in the kernel; waiting for it without a bound pins the thread for
    the life of the process.
    """
    process = MagicMock()
    process.pid = 4321
    process.wait.side_effect = subprocess.TimeoutExpired(cmd='kubectl',
                                                         timeout=1)

    # Returns rather than hanging, having escalated to kill().
    metrics_utils.stop_svc_port_forward(process, timeout=1)

    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    # Once for the terminate grace period, once after the kill.
    assert process.wait.call_count == 2
