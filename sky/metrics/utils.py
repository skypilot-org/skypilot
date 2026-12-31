"""Utilities for processing GPU metrics from Kubernetes clusters."""
import asyncio
import contextlib
import functools
import inspect
import math
import os
import queue
import random
import re
import select
import shlex
import subprocess
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple
import urllib.parse

import httpx
import prometheus_client as prom

from sky import exceptions
from sky import sky_logging
from sky import skypilot_config
from sky.skylet import constants
from sky.utils import common_utils

_SELECT_TIMEOUT = 1
_SELECT_BUFFER_SIZE = 4096

_KB = 2**10
_MB = 2**20
_MEM_BUCKETS = [
    _KB,
    256 * _KB,
    512 * _KB,
    _MB,
    2 * _MB,
    4 * _MB,
    8 * _MB,
    16 * _MB,
    32 * _MB,
    64 * _MB,
    128 * _MB,
    256 * _MB,
    float('inf'),
]

logger = sky_logging.init_logger(__name__)

# Whether the metrics are enabled, cannot be changed at runtime.
METRICS_ENABLED = constants.server_metrics_enabled()

# Default Prometheus deployment that each context's metrics are federated
# from. Overridable via the `metrics.prometheus` server config section.
_DEFAULT_PROMETHEUS_NAMESPACE = 'skypilot'
_DEFAULT_PROMETHEUS_SERVICE = 'skypilot-prometheus-server'
_DEFAULT_PROMETHEUS_SERVICE_PORT = 80

# Namespace whose UID is used as the cluster identity for local-context
# detection. kube-system exists in every cluster, cannot be deleted, and
# its UID is stable for the lifetime of the cluster, making it the
# de-facto cluster identifier. Using a fixed, well-known name also lets
# RBAC be pinned with `resourceNames: ["kube-system"]`.
_CLUSTER_IDENTITY_NAMESPACE = 'kube-system'

# Whole-attempt budget for federating one context: port-forward, /federate,
# transfer and stamping. Lives here rather than in sky/server/metrics.py so the
# phase budgets below can derive from it; that module imports this one. Must
# also fit inside the deployment's scrape_timeout (45s in the bundled chart).
PER_CONTEXT_TIMEOUT_SECONDS = 30

# Share of that budget the port-forward may spend becoming ready. A fraction
# rather than a bare number so the two move together -- whatever it takes must
# still leave room for the request, the transfer and the teardown. 1/6 keeps
# the 5s this was before it was derived.
_PORT_FORWARD_STARTUP_BUDGET_FRACTION = 1 / 6
_PORT_FORWARD_STARTUP_TIMEOUT_SECONDS = (PER_CONTEXT_TIMEOUT_SECONDS *
                                         _PORT_FORWARD_STARTUP_BUDGET_FRACTION)

# Header Prometheus sets on every scrape, carrying the scrape_timeout it will
# actually give up at (e.g. '45.000000'). It exists so an expensive exporter
# can stop work the scraper has already abandoned, which is exactly what the
# per-context budget is for.
SCRAPE_TIMEOUT_HEADER = 'X-Prometheus-Scrape-Timeout-Seconds'

# Share of the scrape timeout one context may spend. The rest is headroom:
# contexts run concurrently, so the response lands at roughly the slowest
# one's budget plus the time to write the body, and it has to land before the
# scraper gives up. 2/3 of the bundled chart's 45s is exactly the 30s this was
# a fixed constant for.
_BUDGET_FRACTION_OF_SCRAPE = 2 / 3

# A context that spends this much of its budget still succeeded, but is close
# enough to the cliff that the next growth in its Prometheus pushes it over.
_NEAR_BUDGET_FRACTION = 0.8

# Timeout for the namespace UID probes used by local-context detection.
# Must fit within PER_CONTEXT_TIMEOUT_SECONDS together with the actual
# metrics request.
_NAMESPACE_PROBE_TIMEOUT_SECONDS = 5

# Interval between re-probes of a context whose detection concluded
# (local or remote). A periodic refresh (instead of probing once) covers
# the rare case where a kubeconfig context name is remapped to a
# different cluster at runtime; a stale verdict self-heals within this
# window. Detection results must NOT live in the request-level cache:
# gpu_metrics() calls annotations.clear_request_level_cache() on every
# scrape, which would turn the probe into per-scrape overhead.
_LOCAL_CONTEXT_CACHE_TTL_SECONDS = 60 * 60

# Backoff schedule for inconclusive detections (probe error, no
# in-cluster identity): the first retry comes quickly, so a transient
# failure (RBAC not yet applied, API server hiccup) cannot pin a wrong
# verdict for a full refresh window, then doubles per consecutive
# failure up to the max. Without the backoff cap, a permanently failing
# context (dead cluster, missing RBAC) re-probes on every scrape cycle
# forever, and the resulting thread/subprocess churn runs in the same
# process that serves /metrics — enough sustained churn and the scrape
# times out (up == 0) once per cycle.
_LOCAL_CONTEXT_FAILURE_RETRY_SECONDS = 60
_LOCAL_CONTEXT_FAILURE_RETRY_MAX_SECONDS = 15 * 60

# Fraction of each re-probe interval randomized away so contexts first
# probed together (process start, kubeconfig upload) do not re-probe in
# one synchronized burst every cycle thereafter.
_LOCAL_CONTEXT_REFRESH_JITTER_FRACTION = 0.1


class _ContextDetection:
    """Detection state for one kubeconfig context.

    verdict is the last CONCLUSIVE answer (None until a probe first
    concludes) and keeps being served until a newer conclusive probe
    replaces it: an inconclusive refresh must not flip a known-local
    context to remote (and start self-federation) or a known-remote one
    to local (and silently drop its federation). next_probe_at gates
    background re-probes — refresh cadence after success, backoff after
    failure — and consecutive_failures drives the backoff.
    """

    __slots__ = ('verdict', 'next_probe_at', 'consecutive_failures')

    def __init__(self) -> None:
        self.verdict: Optional[bool] = None
        self.next_probe_at: float = 0.0
        self.consecutive_failures: int = 0


# Process-level detection state: context name -> _ContextDetection,
# guarded by _local_context_cache_lock.
_local_context_cache: Dict[str, _ContextDetection] = {}
_local_context_cache_lock = threading.Lock()

# Contexts queued for (or undergoing) a probe, for dedup: scheduling an
# already-pending context is a no-op, so a hung probe costs one queue
# slot total rather than one per scrape cycle. Guarded by
# _local_context_cache_lock.
_probe_pending: Set[str] = set()
_probe_queue: 'queue.Queue[str]' = queue.Queue()

# Single daemon worker draining _probe_queue. One worker (instead of a
# thread per context) serializes probe work: a probe makes blocking
# Kubernetes reads and may fork a kubeconfig exec-credential plugin
# subprocess, and running many of those at once contends (GIL, fork,
# CPU) with the latency-sensitive metrics endpoints served from this
# same process. Started lazily and re-started if found dead (e.g. in a
# forked child); daemon because a probe can hang indefinitely and must
# not block interpreter shutdown.
_probe_worker: Optional[threading.Thread] = None

# UID of the kube-system namespace as seen through the in-cluster
# credentials, i.e. the identity of the cluster this API server runs in.
# Only successful reads are cached; failures are retried on the next
# detection attempt.
_in_cluster_identity_uid: Optional[str] = None
_in_cluster_identity_uid_lock = threading.Lock()

# Whether the last in-cluster anchor read failed, so the failure is
# logged at WARNING once per state change instead of once per probe: a
# missing RBAC grant would otherwise emit the same multi-line warning on
# every backoff cycle of every context.
_anchor_read_failed = False

# Latency buckets shared by histograms that observe seconds. Kept compact to
# bound time-series cardinality (each labeled series multiplies by len(buckets))
# while preserving the 1000s upper bound for slow-call precision.
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30,
                    60, 120, 300, 600, 1000, float('inf'))

# Interactive-SSH scale, for the round trips a keystroke takes. _LATENCY_BUCKETS
# starts at 5ms and runs to 1000s because it is sized for request durations; a
# healthy API-server-to-pod round trip inside one cluster is sub-millisecond to
# a few ms, so every good value would land in that ladder's first bucket.
#
# The ladder stops at 2s because that is the largest value the sampler can
# produce: _BackendTurnaroundSampler discards a reply that takes longer than
# _MAX_PENDING_SECONDS, since past that it is far more likely to be unrelated
# output than a very slow echo. Buckets above the cap would be structurally
# empty and would advertise a reach the measurement does not have. Keep the two
# numbers in step -- raising one without the other is what made 2.5/5/10 dead
# boundaries. A late reply that does arrive is not silently lost: it
# increments SKY_APISERVER_SSH_BACKEND_TURNAROUND_DROPPED_TOTAL, which is how
# a backend too slow to measure stays visible. A write the backend never
# answers at all is a different case and is not counted -- see that counter.
_SSH_ROUND_TRIP_BUCKETS = (0.001, 0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25,
                           0.5, 1, 2, float('inf'))

# Time spent processing a piece of code, refer to time_it().
SKY_APISERVER_CODE_DURATION_SECONDS = prom.Histogram(
    'sky_apiserver_code_duration_seconds',
    'Time spent processing code',
    ['name', 'group'],
    buckets=_LATENCY_BUCKETS,
)

# Total number of API server requests, grouped by path, method, and status.
# TODO(kevinzwang): Panels that only need method/status grouping should migrate
# to SKY_APISERVER_REQUESTS_BY_USER_TOTAL (aggregated across users). Remove
# this metric after v0.14.0 if all consumers have migrated.
SKY_APISERVER_REQUESTS_TOTAL = prom.Counter(
    'sky_apiserver_requests_total',
    'Total number of API server requests',
    ['path', 'method', 'status'],
)

SKY_APISERVER_BLOB_CHECK_SIZE_BYTES = prom.Histogram(
    'sky_apiserver_blob_check_size_bytes',
    'Client-reported compressed blob bytes per existence check.',
    ['result'],
    buckets=[2**exponent for exponent in range(10, 37, 2)],
)

SKY_APISERVER_STORED_RESULTS_TOTAL = prom.Counter(
    'sky_apiserver_stored_results_total',
    'Request results stored outside the requests table', ['name'])

SKY_APISERVER_STORED_RESULT_BYTES_TOTAL = prom.Counter(
    'sky_apiserver_stored_result_bytes_total',
    'Bytes of request results stored outside the requests table, as encoded '
    'and as compressed on disk', ['name', 'form'])

# Total number of API server requests per user.
# This is a separate metric to avoid high cardinality in the primary metric.
SKY_APISERVER_REQUESTS_BY_USER_TOTAL = prom.Counter(
    'sky_apiserver_requests_by_user_total',
    'Total number of API server requests per user',
    ['user', 'method', 'status'],
)

# Time spent processing API server requests, grouped by path, method, and
# status.
SKY_APISERVER_REQUEST_DURATION_SECONDS = prom.Histogram(
    'sky_apiserver_request_duration_seconds',
    'Time spent processing API server requests',
    ['path', 'method', 'status'],
    buckets=_LATENCY_BUCKETS,
)

# Time clients spend fetching an async request result via /api/get, broken out
# by request name. /api/get long-polls until the request reaches a terminal
# state, so this is the client-observed end-to-end latency of that request type.
# The name label lets bounded request types (status/queue/...) be monitored
# separately from inherently unbounded ones (launch/exec/...), which the single
# path-labeled SKY_APISERVER_REQUEST_DURATION_SECONDS series conflates.
SKY_APISERVER_REQUEST_GET_DURATION_SECONDS = prom.Histogram(
    'sky_apiserver_request_get_duration_seconds',
    'Time spent in /api/get fetching a request result, by request name',
    ['name', 'status'],
    buckets=_LATENCY_BUCKETS,
)

# Usage by caller, recorded through sky/server/caller_usage.py, which bounds
# the distinct (caller, name) pairs per process. `name` is the request name
# (sky.jobs.queue_v2) or, for a route handler that schedules no request, the
# method and route path. `kind` is long/short (request executed from the queue
# or in-process), sync (request executed inline for a synchronous call) or
# handler (route handler).
_CALLER_LABELS = ['caller', 'caller_id', 'caller_type', 'name']

SKY_APISERVER_CALLER_CALLS_TOTAL = prom.Counter(
    'sky_apiserver_caller_calls_total',
    'Requests executed and route handler calls, by caller',
    _CALLER_LABELS + ['kind'],
)

SKY_APISERVER_CALLER_EXECUTION_SECONDS_TOTAL = prom.Counter(
    'sky_apiserver_caller_execution_seconds_total',
    'Seconds spent executing requests and route handlers, by caller',
    _CALLER_LABELS + ['kind'],
)

SKY_APISERVER_CALLER_STORED_RESULT_BYTES_TOTAL = prom.Counter(
    'sky_apiserver_caller_stored_result_bytes_total',
    'Encoded request result bytes written to the request store, by caller',
    _CALLER_LABELS,
)

SKY_APISERVER_CALLER_RETURNED_RESULT_BYTES_TOTAL = prom.Counter(
    'sky_apiserver_caller_returned_result_bytes_total',
    'Response body bytes returned with a request result or by a route '
    'handler, by caller',
    _CALLER_LABELS,
)

# HTTP calls by caller and client: X-SkyPilot-Client-Type, User-Agent family
# and the declared X-SkyPilot-API-Version ('none' when absent).
SKY_APISERVER_CALLER_CLIENT_CALLS_TOTAL = prom.Counter(
    'sky_apiserver_caller_client_calls_total',
    'API server HTTP calls, by caller and client',
    [
        'caller', 'caller_id', 'caller_type', 'client_type', 'ua_family',
        'api_version'
    ],
)

# Aggregated across all worker processes — the prometheus_client multiprocess
# collector sums per-process histograms automatically. For per-process
# visibility, see SKY_APISERVER_EVENT_LOOP_LAG_MAX_SECONDS below.
SKY_APISERVER_EVENT_LOOP_LAG_SECONDS = prom.Histogram(
    'sky_apiserver_event_loop_lag_seconds',
    'Scheduling delay of the server event loop',
    buckets=_LATENCY_BUCKETS,
)

# Scheduling delay of the event loop the metrics server runs on -- the one
# serving /metrics itself alongside the two federation routes. Deliberately a
# metric of its own rather than a label on the series above: that series is
# the request-serving loops' and carries no label to tell one loop from
# another, and an alert is keyed on it, so feeding a second loop into it
# would change what that alert means. Nothing else runs on this loop, so a
# non-zero value here is a federation route (or a collector) blocking it.
SKY_APISERVER_METRICS_LOOP_LAG_SECONDS = prom.Histogram(
    'sky_apiserver_metrics_loop_lag_seconds',
    'Scheduling delay of the event loop serving the metrics endpoints',
    buckets=_LATENCY_BUCKETS,
)

# Per-process peak event loop lag observed in the most recent 30s tumbling
# window. Kept as a low-cardinality companion to the (pid-less) lag histogram
# so operators can still attribute spikes to a specific worker.
SKY_APISERVER_EVENT_LOOP_LAG_MAX_SECONDS = prom.Gauge(
    'sky_apiserver_event_loop_lag_max_seconds',
    'Peak event loop lag in the last 30 seconds for each process',
    ['pid'],
    multiprocess_mode='liveall',
)

# Source attribution for the stalls the two series above only measure: one
# increment per stall, labeled with the code that was blocking the loop. The
# writer caps how many distinct label values it will emit per process
# (collapsing the rest into 'other'), so this stays low cardinality even if a
# deployment manages to stall in many different places. See
# sky/server/loop_stall.py.
SKY_APISERVER_EVENT_LOOP_STALL_TOTAL = prom.Counter(
    'sky_apiserver_event_loop_stall_total',
    'Event loop stalls, by the code that was blocking the loop',
    ['source'],
)

# Requests a middleware answered itself with a canned rejection instead of
# letting a route handler run: authentication failures, auth-path database
# deadlines, auth executor exhaustion, RBAC denials. These responses never
# reach a route handler, so they are only visible to the request counters
# because the metrics middleware is the outermost one; this counter says
# *why* they were rejected. Bounded on purpose: `reason` is a closed set (see
# sky/server/middleware_utils.py), `status` is the HTTP status the middleware
# answered with and `kind` is `http` or `websocket` (a rejected WebSocket
# handshake). No path label: the paths of rejected requests are chosen by
# unauthenticated clients.
SKY_APISERVER_REQUEST_REJECTIONS_TOTAL = prom.Counter(
    'sky_apiserver_request_rejections_total',
    'Requests a middleware rejected with a canned response, by reason',
    ['reason', 'status', 'kind'],
)

# WebSocket handshakes refused by a middleware, by the decision that refused
# them (the close-code set in sky/server/middleware_utils.websocket_aware:
# unauthorized / forbidden / error). Handshakes are not HTTP requests from
# the request counter's point of view, so without this counter a storm of
# refused handshakes is invisible: it only shows up as fewer connections.
# `path` is restricted to the registered WebSocket routes, else `other`.
#
# `status` is the status the middleware answered with, and it is not
# derivable from `outcome`: `error` is every refusal that is not a 401 or a
# 403, which covers a 503 (drain, saturated auth pool), a 500 (a middleware
# crash), a 400 (client API version) and a middleware that answers 2xx/3xx
# without passing the handshake on. Only the status separates the server's
# own failures from the client's, which is what an error-ratio alert is
# about, so without it such an alert has to treat all of those alike.
# `outcome` stays: it is what the client actually got, the close code.
SKY_APISERVER_WEBSOCKET_HANDSHAKE_REJECTIONS_TOTAL = prom.Counter(
    'sky_apiserver_websocket_handshake_rejections_total',
    'WebSocket handshakes refused by a middleware, by decision and status',
    ['path', 'outcome', 'status'],
)

# WebSocket connection scopes that reached the middleware stack, by route:
# the attempt volume, and the denominator of any handshake ratio. Counted
# inside `middleware_utils.websocket_aware`, at scope entry, once per
# handshake.
#
# The outcomes are each counted, not derived: refusals above, accepts below.
# Deriving accepts as attempts - refusals would over-count, because passing
# every middleware is not the same as being accepted -- FastAPI validates a
# route's required query parameters after the middlewares and closes the
# connection itself when one is missing, so nothing refuses that handshake
# and nothing accepts it. What is left over, attempts - refusals - accepts,
# is exactly that class: closed before the accept, by the router or by a
# handler.
#
# Published at zero for every `path` value from process start, by
# `middleware_utils.preinitialize_websocket_metrics()`: a labelled counter
# does not exist until its first increment, and `increase()` over a series
# that springs into existence at 1 returns no sample at all, so a rule using
# this as a denominator would read no data rather than zero. With the series
# pre-published, `absent()` on it means the build predates the counter --
# build drift -- rather than "nobody has used ssh".
#
# Two notes for anyone reading this alongside the SSH metrics below. `path`
# here is the route, while `sky_apiserver_ssh_sessions_total`'s `path` is the
# transport the session was served over, so the two must never be joined on
# it. And that counter is incremented once a session is actually being served
# -- only from the two ssh-proxy routes, after the accept and after cluster
# validation -- so the accepts counter below bounds it from above, and the
# gap is handshakes accepted and then dropped before the session ran.
SKY_APISERVER_WEBSOCKET_HANDSHAKE_ATTEMPTS_TOTAL = prom.Counter(
    'sky_apiserver_websocket_handshake_attempts_total',
    'WebSocket handshake attempts reaching the middleware stack, by route',
    ['path'],
)

# WebSocket handshakes this server accepted, by route, counted where it
# happens: the `websocket.accept` message on its way out to the client.
# Measured rather than inferred, for the reason in the comment above.
#
# Published at zero for every `path` value from process start, like the
# attempt counter, so a ratio against it cannot read as no data.
SKY_APISERVER_WEBSOCKET_HANDSHAKE_ACCEPTS_TOTAL = prom.Counter(
    'sky_apiserver_websocket_handshake_accepts_total',
    'WebSocket handshakes this server accepted, by route',
    ['path'],
)

SKY_APISERVER_WEBSOCKET_CONNECTIONS = prom.Gauge(
    'sky_apiserver_websocket_connections',
    'Number of websocket connections',
    ['pid'],
    multiprocess_mode='livesum',
)

SKY_APISERVER_WEBSOCKET_CLOSED_TOTAL = prom.Counter(
    'sky_apiserver_websocket_closed_total',
    'Number of websocket closed',
    ['pid', 'reason'],
)

# The number of execution starts in each worker process, we do not record
# histogram here as the duration has been measured in
# SKY_APISERVER_CODE_DURATION_SECONDS without the worker label (process id).
# Recording histogram WITH worker label will cause high cardinality.
SKY_APISERVER_PROCESS_EXECUTION_START_TOTAL = prom.Counter(
    'sky_apiserver_process_execution_start_total',
    'Total number of execution starts in each worker process',
    ['request', 'pid'],
)

# 'liveall' for the same reason as sky_apiserver_threads_active below: keep
# the per-pid series, but only for processes that still exist. The default
# ('all') would keep emitting each dead worker's last value forever.
SKY_APISERVER_PROCESS_PEAK_RSS = prom.Gauge(
    'sky_apiserver_process_peak_rss',
    'Peak RSS we saw in each process in last 30 seconds',
    ['pid', 'type'],
    multiprocess_mode='liveall',
)

SKY_APISERVER_PROCESS_CPU_TOTAL = prom.Gauge(
    'sky_apiserver_process_cpu_total',
    'Total CPU times a worker process has been running',
    ['pid', 'type', 'mode'],
    multiprocess_mode='liveall',
)

# What fills the resident memory of the API server's processes (uvicorn
# servers and request workers), sampled about once a minute by each process
# (sky.server.memory_breakdown). There is no pid label: a server can run 100+
# workers, so the bytes are summed over the live processes of each `type`
# ('server', 'worker:long', 'worker:short', 'worker:heavy'), and
# sky_apiserver_process_memory_breakdown_processes counts them, for a
# per-process average. Values of `kind`:
#   rss_anon, rss_file, rss_shmem: RssAnon, RssFile and RssShmem from
#     /proc/<pid>/status, which add up to RSS. rss_file is file-backed pages
#     (loaded code, shared libraries, mapped files); rss_anon is private
#     memory, which includes all the kinds below.
#   pymalloc_arena: CPython pymalloc arenas (objects of 512 bytes or less)
#     currently allocated; pools never used in an arena are not resident.
#   pymalloc_block: bytes in pymalloc blocks allocated to live objects.
#   malloc_allocated: live malloc allocations (larger Python objects,
#     C-extension buffers). jemalloc: stats.allocated; glibc: mallinfo2()
#     uordblks + hblkhd.
#   malloc_free: memory that was freed but that malloc has not returned to the
#     OS. jemalloc: stats.resident - stats.metadata - stats.allocated (free
#     parts of partly used pages and dirty pages not purged yet; jemalloc's
#     metadata is left out because it is counted as resident even where it
#     was never touched); glibc: mallinfo2() fordblks, which still counts
#     pages malloc_trim() returned, so an upper bound.
# A kind a process cannot read is left out of its sum (rss_* off Linux,
# malloc_* with allocator="none").
SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_BYTES = prom.Gauge(
    'sky_apiserver_process_memory_breakdown_bytes',
    'Resident memory of API server processes by what fills it, in bytes, '
    'summed over the live processes of each type that report it (divide by '
    'sky_apiserver_process_memory_breakdown_processes for a per-process '
    'average). kind: rss_anon, rss_file, rss_shmem = RssAnon, RssFile, '
    'RssShmem from /proc/<pid>/status (they add up to RSS; rss_file is loaded '
    'code and mapped files); pymalloc_arena = CPython pymalloc arenas (objects '
    'of 512 bytes or less) currently allocated; pymalloc_block = bytes in '
    'pymalloc blocks allocated to live objects; malloc_allocated = live malloc '
    'allocations (jemalloc stats.allocated, glibc mallinfo2 uordblks+hblkhd); '
    'malloc_free = memory freed but not returned to the OS by malloc (jemalloc '
    'stats.resident-stats.metadata-stats.allocated; glibc mallinfo2 '
    'fordblks, incl. pages already trimmed).',
    ['type', 'kind'],
    multiprocess_mode='livesum',
)

# Live processes of each type that reported a memory breakdown, by the
# allocator their malloc kinds came from: 'jemalloc', 'glibc' (mallinfo2), or
# 'none' (no malloc kinds). Each process sets 1, so the sum is a count.
SKY_APISERVER_PROCESS_MEMORY_BREAKDOWN_PROCESSES = prom.Gauge(
    'sky_apiserver_process_memory_breakdown_processes',
    'Live API server processes of each type that report '
    'sky_apiserver_process_memory_breakdown_bytes, by the allocator their '
    'malloc kinds come from (jemalloc, glibc, or none)',
    ['type', 'allocator'],
    multiprocess_mode='livesum',
)

SKY_APISERVER_REQUEST_MEMORY_USAGE_BYTES = prom.Histogram(
    'sky_apiserver_request_memory_usage_bytes',
    'Peak memory usage of requests', ['name'],
    buckets=_MEM_BUCKETS)

SKY_APISERVER_REQUEST_RSS_INCR_BYTES = prom.Histogram(
    'sky_apiserver_request_rss_incr_bytes',
    'RSS increment after requests', ['name'],
    buckets=_MEM_BUCKETS)

SKY_APISERVER_MEMORY_RELEASES_TOTAL = prom.Counter(
    'sky_apiserver_memory_releases_total',
    'Memory releases after requests in executor processes, by result '
    '(released or skipped)', ['result'])

SKY_APISERVER_WEBSOCKET_SSH_LATENCY_SECONDS = prom.Histogram(
    'sky_apiserver_websocket_ssh_latency_seconds',
    # NOT keystroke latency. Read the whole string before alerting on it.
    ('SSH websocket heartbeat round trip, client to API server and back. '
     'This is a synthetic PING the client sends every 10s while a session is '
     'open -- NOT keystroke latency, and not tied to any user input. The '
     'server echoes the PING without forwarding it, so the k8s port-forward '
     'tunnel and the destination pod sshd are excluded by construction; see '
     'sky_apiserver_ssh_backend_turnaround_seconds for those. Because the '
     'PONG cannot be sent until the websocket read loop is free, this is '
     'also an indirect event-loop responsiveness probe. Empty -- not zero -- '
     'when clients are older than API version 21, when '
     'SKYPILOT_SSH_DISABLE_LATENCY_MEASUREMENT=1, or when a plugin redirected '
     'the session away from this API server.'),
    buckets=_LATENCY_BUCKETS,
)

# The leg the heartbeat above cannot see: API server -> (k8s API server ->
# kubelet -> pod sshd, or a route a hook supplies) -> shell
# echo -> back. Measured by pairing a small write to the backend with the next
# read from it, so it costs two clock reads on a path that already inspects
# every frame -- no injected bytes, no added latency, and no client support
# needed. See sky.server.websocket_utils._BackendTurnaroundSampler for the
# pairing rules and what makes a sample get dropped.
#
# `path` distinguishes how the session reached the pod: 'portforward' for this
# server's kubectl port-forward, or a plugin-supplied value when a hook routes
# the connection elsewhere. Two or three values in practice, so no cardinality
# concern.
#
# A redirect hook that hands the session off labels it SSH_PATH_REDIRECTED here
# and records no turnaround -- this server never touches the stream, so it has
# nothing to time. A plugin that terminates the stream itself instead calls
# run_websocket_proxy() with its own `path`, and that sample lands in whichever
# process runs the proxy. So an empty histogram alongside redirected sessions is
# expected rather than a fault, which is what SKY_APISERVER_SSH_SESSIONS_TOTAL
# below exists to make legible.
SKY_APISERVER_SSH_BACKEND_TURNAROUND_SECONDS = prom.Histogram(
    'sky_apiserver_ssh_backend_turnaround_seconds',
    ('Round trip from the API server to the SSH backend and back, measured by '
     'pairing a keystroke-sized write with the next read. Covers everything '
     'the websocket heartbeat excludes: the port-forward tunnel, both sshd '
     'hops and the shell echo. A distribution, not a per-keystroke truth -- '
     'unpaired backend traffic can attach a read to the wrong write.'),
    ['path'],
    buckets=_SSH_ROUND_TRIP_BUCKETS,
)

# The histogram's blind spot, made visible. A keystroke-sized write whose reply
# does not arrive within _MAX_PENDING_SECONDS is dropped rather than observed,
# because at that age a reply is far more likely to be unrelated output than a
# very slow echo -- admitting it would put a multi-second sample in a
# distribution whose real values are single-digit milliseconds, and one such
# sample moves p99 by four orders of magnitude.
#
# Dropping is right for the distribution and wrong as the whole story: a
# backend that genuinely echoes slower than the cap would go quiet rather than
# look slow. So count the drops. A rising ratio of dropped to observed is the
# signal for "too slow to measure", which the distribution cannot express and
# the session counter cannot either.
#
# Scope, precisely: this counts a late reply that *arrives*. It is incremented
# from _BackendTurnaroundSampler.on_read(), which the proxy calls only when the
# backend returns bytes, and there is no flush at teardown -- so a session that
# closes with a write still unanswered discards its pending timestamp without
# counting anything. Covering that too means counting a still-pending stamp
# when the proxy tears down, which is not obviously free: SSH teardown sends
# small client-to-backend packets, and one the backend never answers before the
# socket closes would put a baseline drop on every ordinary session and blunt
# the ratio this counter exists to carry. Left out until that baseline is
# measured on a live server.
SKY_APISERVER_SSH_BACKEND_TURNAROUND_DROPPED_TOTAL = prom.Counter(
    'sky_apiserver_ssh_backend_turnaround_dropped_total',
    ('Keystroke-sized writes whose backend reply arrived later than the '
     'pairing window, so no turnaround sample was taken. Does not count a '
     'write the backend never answered at all. Read against '
     'sky_apiserver_ssh_backend_turnaround_seconds_count: a rising share of '
     'drops means the backend is slower than the measurement can express, '
     'not that SSH went idle.'),
    ['path'],
)

# Denominator for the histograms above. Without it an empty
# sky_apiserver_ssh_backend_turnaround_seconds is ambiguous: nobody is SSHing,
# or every session was redirected away, or the pairing never fires. An alert on
# the histogram alone is a rule that can go silently dead.
SKY_APISERVER_SSH_SESSIONS_TOTAL = prom.Counter(
    'sky_apiserver_ssh_sessions_total',
    'SSH proxy sessions accepted, by how the session was served',
    ['path'],
)

# Server-wide free-executor counts, so 'livesum'. The default ('all') emits
# one series per pid and never drops dead ones, so the count kept including
# workers that had exited.
SKY_APISERVER_LONG_EXECUTORS = prom.Gauge(
    'sky_apiserver_long_executors',
    'Total number of long-running request executors in the API server',
    multiprocess_mode='livesum',
)

SKY_APISERVER_SHORT_EXECUTORS = prom.Gauge(
    'sky_apiserver_short_executors',
    'Total number of short-running request executors in the API server',
    multiprocess_mode='livesum',
)

SKY_APISERVER_HEAVY_EXECUTORS = prom.Gauge(
    'sky_apiserver_heavy_executors',
    'Number of free heavy request executors in the API server',
    multiprocess_mode='livesum',
)

# Guaranteed executor pools replaced because a worker died.
#   phase="warm_start": a worker failed to start during boot-time warm start.
#   phase="serving": any other break, e.g. a worker crashed or ran out of
#   memory while serving requests.
SKY_APISERVER_EXECUTOR_POOL_BROKEN_TOTAL = prom.Counter(
    'sky_apiserver_executor_pool_broken_total',
    'Guaranteed executor pools found broken and replaced, by pool and phase',
    ['pool', 'phase'],
)

# Executor workers that failed to start (import SkyPilot and run the
# initializer); failures while serving a request are not counted.
#   reason="error": start-up raised an exception.
#   reason="died": the process exited before it was ready (killed, crashed).
# In guaranteed pools, "died" is only counted during warm start; other deaths
# show up as pool_broken{phase="serving"}.
SKY_APISERVER_EXECUTOR_WORKER_START_FAILURES_TOTAL = prom.Counter(
    'sky_apiserver_executor_worker_start_failures_total',
    'Executor workers that failed to start, by pool and reason',
    ['pool', 'reason'],
)

# Active threads in on-demand thread executors. Each process has its own
# executor with a per-process max_workers limit, so per-pid series are kept:
# exhaustion is a per-process condition and a sum across processes can exceed
# the limit while no single executor is full. Compare against
# sky_apiserver_threads_max with the same labels.
#
# multiprocess_mode must be 'liveall': for the aggregating modes (livesum
# etc.) the multiprocess collector strips any label named 'pid' — including
# this user-defined one — and merges all processes into a single series,
# which hides per-process exhaustion.
SKY_APISERVER_THREADS_ACTIVE = prom.Gauge(
    'sky_apiserver_threads_active',
    'Number of active threads in on-demand thread executors, per process',
    ['pid', 'name'],
    multiprocess_mode='liveall',
)

# The max_workers limit of each on-demand thread executor, exported so
# dashboards and alerts can compute utilization without hardcoding the limit.
# 'liveall' for the same reason as sky_apiserver_threads_active: any other
# mode would sum the limits across processes.
SKY_APISERVER_THREADS_MAX = prom.Gauge(
    'sky_apiserver_threads_max',
    'Max workers of on-demand thread executors, per process',
    ['pid', 'name'],
    multiprocess_mode='liveall',
)

# A gauge scraped every N seconds can miss short bursts that hit the limit;
# this counter is the reliable signal that exhaustion actually happened.
SKY_APISERVER_THREADS_EXHAUSTED_TOTAL = prom.Counter(
    'sky_apiserver_threads_exhausted_total',
    'Number of tasks rejected because an on-demand thread executor was full',
    ['name'],
)

# Thread start waits for the GIL, so a start on the event loop stalls it
# under contention; on_loop="true" should stay flat once a process is warm.
SKY_APISERVER_THREADS_STARTED_TOTAL = prom.Counter(
    'sky_apiserver_threads_started_total',
    'Number of threads started in API server processes',
    ['on_loop'],
)

# Auth-path work that ended in a timeout instead of a result. This is the
# earliest signal that authentication is degrading: in a production incident
# the first one landed 13 minutes before the first client-visible 503, and it
# was log-only, so nothing could alert on it.
#
# `pool` is the executor the work ran on, spelled as
# `sky_apiserver_threads_exhausted_total{name}` spells it so the two can be
# read together. It matters because the deadline frees the caller and never
# the thread (`wait_for` cannot cancel a thread parked on a blocking call),
# so every `cause="deadline"` costs a slot in THAT pool until the call
# returns on its own:
#   `auth_thread_executor` (32) -- short DB lookups. Losing slots here locks
#       every authenticated request out, so this is the pre-exhaustion signal.
#   `request_thread_executor` (128) -- role seeding, which reloads config and
#       runs policy operations. Its blocker is often a policy lock rather
#       than the database, and it is deliberately on the larger pool for
#       exactly that reason, so do not read it as auth-pool pressure.
#
# `cause` says which timeout ended the call:
#   `deadline` -- the client-side `asyncio.wait_for` deadline elapsed; the
#       thread is still held (see above).
#   anything else -- the database ended the call at one of the server-side
#       timeouts the auth path sets on its own transaction (`lock_timeout`,
#       `statement_timeout`, `idle_in_transaction_session_timeout`). The
#       thread comes back; a `lock_timeout` says another session holds the
#       row lock.
#
# `site` is the name of the function that was called. Bounded, not
# attacker-influenced: every call site passes a module-level function or a
# bound method, so the values are fixed at build time. It is not only the
# eight OSS names, though -- `call_with_deadline` may also be called from
# plugin code, which contributes its own. A callable with no `__name__` (a
# partial) records `unknown` rather than widening the label.
#
# Two things are deliberately NOT counted here. Executor exhaustion, which
# already has `sky_apiserver_threads_exhausted_total`; and whatever response
# the caller went on to produce. Most callers answer a retryable 503, but the
# `/api/health` basic-auth path swallows the timeout and proceeds
# unauthenticated, so it yields no client-visible error at all -- those
# requests reach no request-level metric, and this counter is the only place
# they appear.
SKY_APISERVER_AUTH_TIMEOUTS_TOTAL = prom.Counter(
    'sky_apiserver_auth_timeouts_total',
    'Auth-path work that timed out, by call site, cause and executor pool',
    ['site', 'cause', 'pool'],
)

# How a request that matched a route got its identity. External-proxy auth
# fails open: an unusable header leaves the request with no identity instead
# of a 401, so request and error counts stay normal. This is the only signal.
# Requests a middleware answered itself (401s, login redirects) and router
# 404s are not counted.
AUTH_SOURCE_PROXY_HEADER = 'proxy_header'
AUTH_SOURCE_OAUTH2_PROXY = 'oauth2_proxy'
AUTH_SOURCE_BEARER = 'bearer'
AUTH_SOURCE_BASIC = 'basic'
# Set by a middleware that does not tag itself, e.g. a plugin's.
AUTH_SOURCE_OTHER = 'other'
# The server's own internal requests, or any loopback caller on a local-only
# server; see loopback.is_trusted_local_request.
AUTH_SOURCE_LOOPBACK = 'loopback'
AUTH_SOURCE_NONE = 'none'
_AUTH_SOURCES = (AUTH_SOURCE_PROXY_HEADER, AUTH_SOURCE_OAUTH2_PROXY,
                 AUTH_SOURCE_BEARER, AUTH_SOURCE_BASIC, AUTH_SOURCE_OTHER,
                 AUTH_SOURCE_LOOPBACK, AUTH_SOURCE_NONE)
SKY_APISERVER_REQUEST_AUTH_TOTAL = prom.Counter(
    'sky_apiserver_request_auth_total',
    'Requests that matched a route, by how they were authenticated',
    ['source'],
)

# The configured external-proxy header was present but produced no identity.
AUTH_PROXY_HEADER_JWT_DECODE_ERROR = 'jwt_decode_error'
AUTH_PROXY_HEADER_JWT_CLAIM_MISSING = 'jwt_claim_missing'
AUTH_PROXY_HEADER_EMPTY = 'empty'
_AUTH_PROXY_HEADER_UNUSABLE_REASONS = (AUTH_PROXY_HEADER_JWT_DECODE_ERROR,
                                       AUTH_PROXY_HEADER_JWT_CLAIM_MISSING,
                                       AUTH_PROXY_HEADER_EMPTY)
SKY_APISERVER_AUTH_PROXY_HEADER_UNUSABLE_TOTAL = prom.Counter(
    'sky_apiserver_auth_proxy_header_unusable_total',
    'Requests whose external-proxy auth header was present but unusable',
    ['reason'],
)

# Export every label value at 0, so a scrape before the first failure gives
# increase() a baseline; without it the first failure on a fresh pod is lost.
for _source in _AUTH_SOURCES:
    SKY_APISERVER_REQUEST_AUTH_TOTAL.labels(source=_source)
for _reason in _AUTH_PROXY_HEADER_UNUSABLE_REASONS:
    SKY_APISERVER_AUTH_PROXY_HEADER_UNUSABLE_TOTAL.labels(reason=_reason)

# Time a request spends waiting in the task queue (from creation to dequeue).
SKY_APISERVER_QUEUE_WAIT_SECONDS = prom.Histogram(
    'sky_apiserver_queue_wait_seconds',
    'Time a request spent waiting in the task queue before execution',
    ['schedule_type'],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0,
             120.0, 300.0, 600.0, float('inf')),
)

# Reads made through sky.provision.kubernetes.reads. reason is '' for a read
# served from the cluster state source.
SKY_APISERVER_KUBE_READS_TOTAL = prom.Counter(
    'sky_apiserver_kube_reads_total',
    'Kubernetes object reads by context, resource, the source that served '
    'them, and why a read went to the API server',
    ['context', 'resource', 'source', 'reason'],
)

# One sample per GET call to an API server, retries included.
SKY_APISERVER_KUBE_READ_API_CALL_SECONDS = prom.Histogram(
    'sky_apiserver_kube_read_api_call_seconds',
    'Duration of the Kubernetes API calls made by object reads, by resource '
    'and outcome',
    ['resource', 'outcome'],
    buckets=_LATENCY_BUCKETS,
)

SKY_APISERVER_KUBE_READ_STALENESS_SECONDS = prom.Histogram(
    'sky_apiserver_kube_read_staleness_seconds',
    'How long the watch behind a cached object read had been failing',
    ['resource'],
    buckets=(0, 1, 5, 15, 30, 60, 120, 300, 600, float('inf')),
)

# --- ~/sky_logs retention ---
#
# Written once per hourly sweep by _prune_sky_logs() in the main API server
# process. The gauges take a pid label + 'liveall' so only the process that
# actually runs the sweep produces a series: the aggregating modes strip the
# pid label and would merge in a phantom 0.0 from every worker process that
# merely imports this module, and their non-live variants would keep serving
# the last value after the writer exits.

# Prune cost scales with this number, not with the number of dirs actually
# expired, so it is the series to watch when the hourly sweep gets slow.
SKY_APISERVER_SKY_LOGS_TOP_LEVEL_ENTRIES = prom.Gauge(
    'sky_apiserver_sky_logs_top_level_entries',
    'Top-level entries in ~/sky_logs at the last retention sweep',
    ['pid'],
    multiprocess_mode='liveall',
)

SKY_APISERVER_SKY_LOGS_PRUNE_DURATION_SECONDS = prom.Gauge(
    'sky_apiserver_sky_logs_prune_duration_seconds',
    'Wall time of the last ~/sky_logs retention sweep',
    ['pid'],
    multiprocess_mode='liveall',
)

# Measures the filesystem hosting ~/sky_logs, not the directory itself: exact
# for deployments that give ~/sky_logs its own volume, an over-estimate for
# those where it shares a filesystem with other data.
SKY_APISERVER_SKY_LOGS_FS_USED_BYTES = prom.Gauge(
    'sky_apiserver_sky_logs_fs_used_bytes',
    'Used bytes on the filesystem hosting ~/sky_logs',
    ['pid'],
    multiprocess_mode='liveall',
)

SKY_APISERVER_SKY_LOGS_PRUNED_ENTRIES_TOTAL = prom.Counter(
    'sky_apiserver_sky_logs_pruned_entries_total',
    'Expired ~/sky_logs artifacts removed by the retention sweep',
)

# --- Launch latency -----------------------------------------------------------

# Launch phases span seconds (a container starting) to hours (a workload
# waiting for quota), so the API-latency buckets, which stop at 1000s, would
# put every interesting queue wait in +Inf and make p95 meaningless.
_LAUNCH_PHASE_BUCKETS = (1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0,
                         1200.0, 1800.0, 3600.0, 7200.0, 21600.0, 43200.0,
                         86400.0, float('inf'))

# One phase of one provisioning attempt.
#
# phase partitions the attempt's wall clock, so a stacked panel of the phases
# adds up to the whole attempt and nothing is counted twice:
#   provision_setup  provision start -> instances/pods asked for
#   queue_wait       asked for -> admitted by an external scheduler (absent
#                    where nothing gates the workload)
#   node_startup     admitted (or asked for) -> instances/pods up
#
# attempt is 'final' for the attempt that delivered the cluster and
# 'superseded' for one that was thrown away. Do not mix them in one quantile:
# a superseded attempt answers how long doomed launches burn, which is a
# different question from how long a launch takes.
#
# Labels stop at workspace on purpose. Adding infra and queue here multiplies
# every bucket by both and puts this one metric an order of magnitude over the
# series budget; per-launch detail belongs in the launch_attempts table.
SKY_LAUNCH_PHASE_DURATION_SECONDS = prom.Histogram(
    'sky_launch_phase_duration_seconds',
    'Duration of one phase of a provisioning attempt',
    ['phase', 'attempt', 'workspace'],
    buckets=_LAUNCH_PHASE_BUCKETS,
)

# Segments that never closed, so no duration could be observed. Counted rather
# than skipped: a phase silently missing from the histogram looks the same as a
# phase that was fast.
SKY_LAUNCH_PHASE_DROPPED_TOTAL = prom.Counter(
    'sky_launch_phase_dropped_total',
    'Launch phases that could not be measured',
    ['phase', 'reason'],
)

# A segment whose end preceded its start. Clamped to zero before observing, but
# counted here: a negative observation lands in the lowest bucket, so absorbing
# it silently would leave the histogram looking healthy while being wrong.
SKY_LAUNCH_PHASE_ANOMALIES_TOTAL = prom.Counter(
    'sky_launch_phase_anomalies_total',
    'Launch phase durations that were not usable as measured',
    ['phase', 'reason'],
)

# The admission wait alone, sliced by the queue the workload sat in. Carried
# separately from the phase histogram because the queue dimension is only
# meaningful for this one phase, and folding it in would multiply every other
# phase's buckets by the number of queues for no added answer.
SKY_LAUNCH_QUEUE_WAIT_SECONDS = prom.Histogram(
    'sky_launch_queue_wait_seconds',
    'Time a launch waited for admission, by scheduler queue',
    ['workspace', 'queue'],
    buckets=_LAUNCH_PHASE_BUCKETS,
)


def observe_launch_queue_wait(workspace: str, queue_name: str,
                              duration_seconds: float) -> None:
    """Record an admission wait against the queue it happened in."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_LAUNCH_QUEUE_WAIT_SECONDS.labels(workspace=workspace,
                                             queue=queue_name).observe(
                                                 max(0.0, duration_seconds))
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe queue wait metric: {e}')


def observe_launch_phase(phase: str, attempt: str, workspace: str,
                         duration_seconds: float) -> None:
    """Record one launch phase duration.

    Metric emission must never disrupt the caller, so any failure is logged
    and swallowed.
    """
    if not METRICS_ENABLED:
        return
    try:
        if duration_seconds < 0:
            SKY_LAUNCH_PHASE_ANOMALIES_TOTAL.labels(phase=phase,
                                                    reason='negative').inc()
        SKY_LAUNCH_PHASE_DURATION_SECONDS.labels(phase=phase,
                                                 attempt=attempt,
                                                 workspace=workspace).observe(
                                                     max(0.0, duration_seconds))
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe launch phase metric: {e}')


def count_kube_read(context: str, resource: str, source: str,
                    reason: str) -> None:
    """Record one Kubernetes object read."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_APISERVER_KUBE_READS_TOTAL.labels(context=context,
                                              resource=resource,
                                              source=source,
                                              reason=reason).inc()
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to count Kubernetes read: {e}')


def observe_kube_read_api_call(resource: str, outcome: str,
                               duration_seconds: float) -> None:
    """Record one Kubernetes API call made by an object read."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_APISERVER_KUBE_READ_API_CALL_SECONDS.labels(
            resource=resource, outcome=outcome).observe(duration_seconds)
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe Kubernetes API call: {e}')


def observe_kube_read_staleness(resource: str,
                                staleness_seconds: float) -> None:
    """Record the staleness of one cached object read."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_APISERVER_KUBE_READ_STALENESS_SECONDS.labels(
            resource=resource).observe(staleness_seconds)
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe Kubernetes read staleness: {e}')


def count_launch_phase_dropped(phase: str, reason: str) -> None:
    """Record a launch phase that could not be measured."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_LAUNCH_PHASE_DROPPED_TOTAL.labels(phase=phase, reason=reason).inc()
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to count dropped launch phase: {e}')


# One phase of a managed job's path from submission to running. Unlike
# sky_launch_phase_duration_seconds, which describes a single provisioning
# attempt, these partition the *job's* wall clock -- so a retried job's thrown
# away attempts show up as retry_overhead rather than disappearing:
#   controller_queue  accepted -> a controller claimed the job
#   retry_overhead    attempts that were thrown away, plus backoff between them
#   provision_setup   the final attempt's provision start -> instances asked for
#   queue_wait        asked for -> admitted by an external scheduler
#   node_startup      admitted -> instances up
#   runtime_setup     instances up -> the job is RUNNING
SKY_MANAGED_JOB_PHASE_DURATION_SECONDS = prom.Histogram(
    'sky_managed_job_phase_duration_seconds',
    'Duration of one phase of a managed job reaching RUNNING',
    ['phase', 'workspace'],
    buckets=_LAUNCH_PHASE_BUCKETS,
)

# The headline: submission to running. Measured directly rather than summed
# from the phases above, because histogram quantiles are not additive --
# p95 of the total is not the sum of the phases' p95s.
SKY_MANAGED_JOB_TIME_TO_RUNNING_SECONDS = prom.Histogram(
    'sky_managed_job_time_to_running_seconds',
    'Time from a managed job being accepted to it running',
    ['workspace'],
    buckets=_LAUNCH_PHASE_BUCKETS,
)

# The denominator for the timings above. Without it a fleet where half the
# jobs never start shows a healthy p95 computed only over the survivors, and
# nothing says how many there were.
#
# outcome is 'running' for a job that reached RUNNING and so has a timing, or
# 'never_ran' for one that went terminal first. path separates jobs placed on a
# warm pool -- they skip provisioning entirely, so their absence from the
# provisioning phases is expected rather than missing data.
SKY_MANAGED_JOB_STARTS_TOTAL = prom.Counter(
    'sky_managed_job_starts_total',
    'Managed job tasks that finished waiting to start, by how they ended up',
    ['outcome', 'path', 'workspace'],
)

JOB_OUTCOME_RUNNING = 'running'
JOB_OUTCOME_NEVER_RAN = 'never_ran'
JOB_PATH_POOL = 'pool'
JOB_PATH_PROVISION = 'provision'


def count_managed_job_start(outcome: str, path: str, workspace: str) -> None:
    """Record that a job finished waiting to start, however it ended up."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_MANAGED_JOB_STARTS_TOTAL.labels(outcome=outcome,
                                            path=path,
                                            workspace=workspace).inc()
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to count a managed job start: {e}')


# Launch attempts the managed-jobs controller absorbed and retried. Counted
# even though they are retried: a job's initial launch retries forever, so an
# error that is only logged is invisible no matter how often it happens.
#
# kind is structural -- an exception class, or the clause for the paths that
# carry no exception -- never a formatted message. It is bounded per release
# except for the two open families (`<cloud>:<class>` and `opaque:<class>`,
# both spelled with a colon), which are capped per process below. The durable
# job_events.code column carries the same value uncapped, and is what an
# inventory of the real population is read from.
SKY_MANAGED_JOB_LAUNCH_RETRY_TOTAL = prom.Counter(
    'sky_managed_job_launch_retry_total',
    'Managed-job launch attempts that failed and were retried, by kind',
    ['kind'],
)

# Series budget for the open kind families. Sized per *fleet*, not per process:
# each controller keeps its own set and the scrape exposes the union, so the
# real bound is this times the controller count, which
# controller_utils.MAX_CONTROLLERS puts at 64. At 8 that is ~512 series worst
# case; the obvious 100 would have been 6400, i.e. no cap at all in the case a
# cap exists for.
#
# Admission is first-seen rather than by count -- ranking needs counts, which a
# Counter cannot read back -- so a dominant kind that arrives once the set is
# full stays in OTHER for that process's life. Both that and the tightness here
# are tolerable only because job_events.code is uncapped: a kind missing from
# the metric is still in the inventory by name. Raise this deliberately if a
# deployment's inventory shows a tail worth alerting on.
_MAX_LAUNCH_RETRY_KINDS = 8
LAUNCH_RETRY_KIND_OTHER = 'other'
_launch_retry_kinds: Set[str] = set()
_launch_retry_kinds_lock = threading.Lock()


def _capped_launch_retry_kind(kind: str) -> str:
    """Fold an open-family kind into OTHER once the budget is spent.

    Closed families (a bare class name, or one of the fixed no-exception
    kinds) are exempt: they change only when the tree changes, so capping
    them would spend the budget on the one part that cannot grow.
    """
    if ':' not in kind:
        return kind
    with _launch_retry_kinds_lock:
        if kind in _launch_retry_kinds:
            return kind
        if len(_launch_retry_kinds) >= _MAX_LAUNCH_RETRY_KINDS:
            return LAUNCH_RETRY_KIND_OTHER
        _launch_retry_kinds.add(kind)
        return kind


def count_launch_retry(kind: str) -> None:
    """Record one absorbed launch failure.

    Best-effort by construction, and lossy in one way worth knowing: an API
    server restart wipes PROMETHEUS_MULTIPROC_DIR, which permanently silences
    the metrics of jobs controllers that outlive it. Read a population from
    job_events.code, not from this.
    """
    if not METRICS_ENABLED:
        return
    try:
        SKY_MANAGED_JOB_LAUNCH_RETRY_TOTAL.labels(
            kind=_capped_launch_retry_kind(kind)).inc()
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to count a managed job launch retry: {e}')


def observe_managed_job_phase(phase: str, workspace: str,
                              duration_seconds: float) -> None:
    """Record one phase of a managed job reaching RUNNING."""
    if not METRICS_ENABLED:
        return
    try:
        if duration_seconds < 0:
            SKY_LAUNCH_PHASE_ANOMALIES_TOTAL.labels(phase=phase,
                                                    reason='negative').inc()
        SKY_MANAGED_JOB_PHASE_DURATION_SECONDS.labels(
            phase=phase,
            workspace=workspace).observe(max(0.0, duration_seconds))
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe managed job phase metric: {e}')


def observe_managed_job_time_to_running(workspace: str,
                                        duration_seconds: float) -> None:
    """Record a managed job's submission-to-running time."""
    if not METRICS_ENABLED:
        return
    try:
        SKY_MANAGED_JOB_TIME_TO_RUNNING_SECONDS.labels(
            workspace=workspace).observe(max(0.0, duration_seconds))
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe time-to-running metric: {e}')


# Time a request spent before its execution first started: from the request
# row being created (PENDING) to its first transition to RUNNING. Unlike
# SKY_APISERVER_QUEUE_WAIT_SECONDS (per-enqueue queue residency), this
# includes scheduling preconditions, which hold a request PENDING. It is
# observed exactly once, at the first execution start, so retry backoff
# after that start is excluded and a request looping through the
# retry-requeue path cannot re-observe its ever-growing age (see #9988).
# The tail extends past the queue-wait buckets because precondition waits
# (e.g. exec waiting on cluster start) routinely exceed 600s.
SKY_APISERVER_REQUEST_PENDING_SECONDS = prom.Histogram(
    'sky_apiserver_request_pending_seconds',
    'Time from request creation to its first execution start',
    ['name', 'schedule_type'],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0,
             300.0, 600.0, 1800.0, 3600.0, 7200.0, float('inf')),
)


def observe_request_pending(name: str, schedule_type: str,
                            pending_seconds: float) -> None:
    """Record time a request spent pending before its first execution.

    Metric emission must never disrupt the execution path, so any failure
    is logged and swallowed.
    """
    if not METRICS_ENABLED:
        return
    try:
        SKY_APISERVER_REQUEST_PENDING_SECONDS.labels(
            name=name,
            schedule_type=schedule_type).observe(max(0.0, pending_seconds))
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe request pending metric: {e}')


# Wall-clock time of a single provisioning attempt (one cloud/region), from
# provision start to instances up on the cloud, i.e. the compute acquisition
# time. Failover across regions/clouds yields one observation per attempt,
# labeled by outcome. Provisioning routinely takes minutes and can take hours
# under capacity shortages, so the buckets extend far past _LATENCY_BUCKETS.
SKY_PROVISION_DURATION_SECONDS = prom.Histogram(
    'sky_provision_duration_seconds',
    'Wall-clock time of a single provisioning attempt, from provision start '
    'to instances running on the cloud',
    ['cloud', 'result'],
    buckets=(5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1200.0, 1800.0, 3600.0,
             7200.0, float('inf')),
)


def observe_provision_duration(cloud: str, result: str,
                               duration_seconds: float) -> None:
    """Record the duration of one provisioning attempt.

    Metric emission must never disrupt provisioning, so any failure is
    logged and swallowed.
    """
    if not METRICS_ENABLED:
        return
    try:
        SKY_PROVISION_DURATION_SECONDS.labels(cloud=cloud,
                                              result=result).observe(
                                                  max(0.0, duration_seconds))
    except Exception as e:  # pylint: disable=broad-except
        logger.error(f'Failed to observe provision duration metric: {e}')


# --- Managed Jobs Metrics ---

# Per-controller-process gauges (consolidation mode only).
# These are updated in ControllerManager.monitor_loop().
SKY_MANAGED_JOBS_CONTROLLER_STARTING_COUNT = prom.Gauge(
    'sky_managed_jobs_controller_starting_count',
    'Number of jobs currently launching on this controller process',
    ['pid'],
    multiprocess_mode='liveall',
)

SKY_MANAGED_JOBS_CONTROLLER_RUNNING_COUNT = prom.Gauge(
    'sky_managed_jobs_controller_running_count',
    'Number of running job tasks on this controller process, including '
    'jobs claimed but not started yet',
    ['pid'],
    multiprocess_mode='liveall',
)

SKY_MANAGED_JOBS_CONTROLLER_MAX_JOBS = prom.Gauge(
    'sky_managed_jobs_controller_max_jobs',
    'Computed max jobs for this controller process',
    ['pid'],
    multiprocess_mode='liveall',
)

SKY_MANAGED_JOBS_CONTROLLER_COST_UNITS = prom.Gauge(
    'sky_managed_jobs_controller_cost_units',
    'Cost units of the jobs held by this controller process; a job costs '
    'JOB_COST_UNITS unless its runtime reports less',
    ['pid'],
    multiprocess_mode='liveall',
)

SKY_MANAGED_JOBS_CONTROLLER_MAX_COST_UNITS = prom.Gauge(
    'sky_managed_jobs_controller_max_cost_units',
    'Cost units this controller process may hold before it stops claiming '
    'jobs',
    ['pid'],
    multiprocess_mode='liveall',
)

# Static limit gauge, set in ControllerManager.monitor_loop() alongside
# other per-controller metrics so it stays current if config hot-reload
# is supported in the future.
# Uses pid label + liveall so only controller processes that explicitly call
# .labels(pid=...).set() produce a value, avoiding phantom 0.0 entries from
# API server worker processes that merely import this module.
SKY_MANAGED_JOBS_LIMIT_LAUNCHES_PER_WORKER = prom.Gauge(
    'sky_managed_jobs_limit_launches_per_worker',
    'Max concurrent launches per worker',
    ['pid'],
    multiprocess_mode='liveall',
)

# --- Metrics federation (per remote Kubernetes context) ---
# The /gpu-metrics and /endpoints-metrics endpoints federate each remote
# compute context's Prometheus via a kubectl port-forward + /federate scrape.
# These instruments make that path debuggable: latency split into the
# port-forward setup vs the federate request (so a slow tunnel is
# distinguishable from a large/slow scrape), the decompressed payload size,
# and a per-context outcome counter so a cluster that is silently timing out
# (and thus dropping out of the federated output) is alertable.
#
# `context` cardinality is bounded by the number of allowed compute clusters
# (single digits in practice), so it is safe as a label. `route` separates the
# two federation endpoints that share send_metrics_request_with_port_forward.
SKY_APISERVER_FEDERATION_DURATION_SECONDS = prom.Histogram(
    'sky_apiserver_metrics_federation_duration_seconds',
    'Time to federate metrics from a remote Kubernetes context, by phase '
    '(port_forward: kubectl port-forward setup; federate: the /federate HTTP '
    'request including transfer + decompression)',
    ['context', 'route', 'phase'],
    buckets=_LATENCY_BUCKETS,
)

# Decompressed size of the /federate response body. Uses the byte buckets
# (top finite bucket 256MiB) so 5K-GPU bodies (tens of MiB) are resolvable.
SKY_APISERVER_FEDERATION_PAYLOAD_BYTES = prom.Histogram(
    'sky_apiserver_metrics_federation_payload_bytes',
    'Decompressed size of the federate response body per remote context',
    ['context', 'route'],
    buckets=_MEM_BUCKETS,
)

# End-to-end outcome per context+route:
# success | timeout | port-forward-error | error. Alert on a rising timeout
# rate per context to catch the silent-drop failure mode. port-forward-error
# is separate from error because it is a local kubectl/credential problem
# rather than the federated Prometheus answering badly, and the two are fixed
# by different people.
SKY_APISERVER_FEDERATION_TOTAL = prom.Counter(
    'sky_apiserver_metrics_federation_total',
    'Count of metrics federation attempts per remote context and outcome',
    ['context', 'route', 'outcome'],
)

# Outcome of each completed local-context detection probe, emitted by the
# background probe worker: local | remote (conclusive) | inconclusive
# (probe error / timeout / no identity anchor). A sustained inconclusive
# rate for a context means its verdict never reaches the success refresh
# interval and keeps re-probing on the failure backoff — the probe-churn
# signature. Alert on
# rate(sky_apiserver_local_context_detection_total{result="inconclusive"}[15m]).
SKY_APISERVER_LOCAL_CONTEXT_DETECTION_TOTAL = prom.Counter(
    'sky_apiserver_local_context_detection_total',
    'Count of local-context detection probes per context and result',
    ['context', 'result'],
)

# Wall-clock of one detection probe (kubeconfig client construction,
# exec-credential subprocess if any, and the kube-system read), by
# result. The p99 here is what each backoff/refresh cycle costs the
# process; long tails explain metrics-endpoint pressure even when
# probes eventually conclude.
SKY_APISERVER_LOCAL_CONTEXT_DETECTION_DURATION_SECONDS = prom.Histogram(
    'sky_apiserver_local_context_detection_duration_seconds',
    'Duration of one local-context detection probe, by context and result',
    ['context', 'result'],
    buckets=_LATENCY_BUCKETS,
)

# In-cluster identity-anchor (kube-system) read outcome:
# success | unauthorized | no_credentials | no_uid | error.
# `unauthorized` means the API server's own service account lacks
# `get` on the kube-system namespace, which disables detection for
# every named context; alert on any nonzero rate of the
# result="unauthorized" series over a 15m window.
SKY_APISERVER_LOCAL_CONTEXT_ANCHOR_READ_TOTAL = prom.Counter(
    'sky_apiserver_local_context_anchor_read_total',
    'Count of in-cluster identity-anchor (kube-system) read outcomes',
    ['result'],
)

# Contexts queued for (or undergoing) a detection probe. A value that
# stays elevated means the single probe worker cannot keep up — most
# likely one probe is hanging (exec-credential plugin, unreachable API
# server) and the rest are waiting behind it.
SKY_APISERVER_LOCAL_CONTEXT_PROBE_QUEUE_DEPTH = prom.Gauge(
    'sky_apiserver_local_context_probe_queue_depth',
    'Number of contexts queued for or undergoing a detection probe',
    multiprocess_mode='livesum',
)

# What the request path served per context: local | remote (a conclusive
# verdict existed) | unknown (no verdict yet; served as remote for the
# request). A context stuck at result="unknown" is one whose probes
# never conclude.
# When the federation routes last refreshed their view of which clusters to
# scrape (see sky/server/metrics.py _FederationTargets). The routes serve
# whatever the last refresh produced, so time() - this is the age of the
# cluster list they are federating; a refresh that hangs or keeps failing
# leaves them on a frozen list while the event loop, /metrics and the scrape
# all stay healthy, which is what makes it invisible otherwise. 0 means no
# refresh has ever completed.
#
# multiprocess_mode='max', not 'livemax': livemax needs prometheus_client
# >= 0.15.0 while dependencies.py allows >= 0.8.0, where it is rejected at
# import and the server would not start at all. 'max' is equivalent for a
# timestamp that only moves forward -- a dead writer's value is older, so it
# can never win the max -- and unlike 'livemax' it keeps the series present
# after the writer exits, so an alert on time() - this does not have to carry
# an absent() clause to avoid the up-absent-not-zero trap.
SKY_APISERVER_FEDERATION_TARGETS_LAST_SUCCESS_TIMESTAMP_SECONDS = prom.Gauge(
    'sky_apiserver_federation_targets_last_success_timestamp_seconds',
    'Unix timestamp of the last successful federation target refresh; 0 if '
    'none has completed since process start',
    multiprocess_mode='max',
)

SKY_APISERVER_LOCAL_CONTEXT_SERVED_TOTAL = prom.Counter(
    'sky_apiserver_local_context_served_total',
    'Verdicts served by the non-blocking request path, per context',
    ['context', 'result'],
)


def record_federation_phase(context: str, route: str, phase: str,
                            seconds: float) -> None:
    """Records the duration of one federation phase (non-blocking, best-effort).

    Gated by METRICS_ENABLED to match time_it(); a no-op otherwise. Pure
    in-memory observe() with no I/O or awaits, so it is safe to call from a
    finally block on a cancelled/timed-out task without risking a hang.
    """
    if METRICS_ENABLED:
        SKY_APISERVER_FEDERATION_DURATION_SECONDS.labels(
            context=context, route=route, phase=phase).observe(seconds)


def record_federation_payload(context: str, route: str, num_bytes: int) -> None:
    """Records the decompressed federate payload size (non-blocking)."""
    if METRICS_ENABLED:
        SKY_APISERVER_FEDERATION_PAYLOAD_BYTES.labels(
            context=context, route=route).observe(num_bytes)


def record_event_loop_stall(source: str) -> None:
    """Records one event loop stall attributed to `source` (non-blocking).

    Called from the stall watchdog thread, so it must not block: a pure
    in-memory inc() with no I/O.
    """
    if METRICS_ENABLED:
        SKY_APISERVER_EVENT_LOOP_STALL_TOTAL.labels(source=source).inc()


def resolve_per_context_timeout(scrape_timeout_header: Optional[str]) -> float:
    """Per-context budget for one scrape, from what the scraper reports.

    Prometheus sends the scrape_timeout it will give up at on every request,
    so the budget can track a deployment that changes it instead of being a
    constant that has to be kept in step by hand. Falls back to config and
    then to the constant when the header is absent (a manual curl, or a
    scraper that does not send one) or unparseable.
    """
    if scrape_timeout_header is not None:
        try:
            scrape_timeout = float(scrape_timeout_header)
        except ValueError:
            logger.warning(f'Ignoring unparseable {SCRAPE_TIMEOUT_HEADER}: '
                           f'{scrape_timeout_header!r}')
        else:
            # isfinite rejects inf and nan, which both survive a > 0 test and
            # would turn the budget into a deadline that never fires.
            if math.isfinite(scrape_timeout) and scrape_timeout > 0:
                return scrape_timeout * _BUDGET_FRACTION_OF_SCRAPE
            logger.warning(f'Ignoring non-positive or non-finite '
                           f'{SCRAPE_TIMEOUT_HEADER}: '
                           f'{scrape_timeout_header!r}')
    return skypilot_config.get_nested(
        ('metrics', 'per_context_timeout_seconds'), PER_CONTEXT_TIMEOUT_SECONDS)


def warn_if_near_budget(context: str, route: str, elapsed: float,
                        budget: float) -> None:
    """Logs a context that succeeded but is close to timing out.

    The cliff is otherwise only visible once it has been fallen off: the
    context starts being dropped from scrapes and its series just stop. This
    names it while it is still working.
    """
    if budget <= 0 or elapsed < budget * _NEAR_BUDGET_FRACTION:
        return
    logger.warning(
        f'Federating context {context} (route {route}) used '
        f'{elapsed / budget:.0%} of its {budget:.1f}s budget ({elapsed:.1f}s). '
        f'It will start being dropped from scrapes as its Prometheus grows; '
        f'raise the scrape timeout for this endpoint, or reduce what it '
        f'federates.')


def record_federation_outcome(context: str, route: str, outcome: str) -> None:
    """Increments the per-context federation outcome counter (non-blocking)."""
    if METRICS_ENABLED:
        SKY_APISERVER_FEDERATION_TOTAL.labels(context=context,
                                              route=route,
                                              outcome=outcome).inc()


def _record_detection_probe(context: str, result: str, seconds: float) -> None:
    """Records one completed detection probe (non-blocking, best-effort)."""
    if METRICS_ENABLED:
        SKY_APISERVER_LOCAL_CONTEXT_DETECTION_TOTAL.labels(context=context,
                                                           result=result).inc()
        SKY_APISERVER_LOCAL_CONTEXT_DETECTION_DURATION_SECONDS.labels(
            context=context, result=result).observe(seconds)


def _record_anchor_read(result: str) -> None:
    """Records one in-cluster identity-anchor read outcome (non-blocking)."""
    if METRICS_ENABLED:
        SKY_APISERVER_LOCAL_CONTEXT_ANCHOR_READ_TOTAL.labels(
            result=result).inc()


def _record_served_verdict(context: str, result: str) -> None:
    """Records the verdict served by the request path (non-blocking)."""
    if METRICS_ENABLED:
        SKY_APISERVER_LOCAL_CONTEXT_SERVED_TOTAL.labels(context=context,
                                                        result=result).inc()


class FederationStats:
    """Mutable per-context timing/size record for one federation attempt.

    send_metrics_request_with_port_forward() fills this in phase-by-phase
    (get_metrics_for_slurm_cluster() fills only the federate phase). The
    caller (the /gpu-metrics or /endpoints-metrics gather loop) holds a
    reference and reads it when logging the result — crucially, this still
    works when the attempt is cancelled by asyncio.wait_for(): the fields
    written before the timeout (e.g. a completed port-forward) are preserved,
    so the timeout log can show exactly how far the attempt got.
    """

    def __init__(self, has_port_forward: bool = True) -> None:
        # False on transports with no port-forward phase (a Slurm cluster's
        # login-node curl over SSH); summary() then omits that phase instead
        # of reporting it as 'incomplete'.
        self.has_port_forward = has_port_forward
        self.port_forward_seconds: Optional[float] = None
        self.federate_seconds: Optional[float] = None
        self.body_bytes: Optional[int] = None
        self.wire_bytes: Optional[int] = None
        self.content_encoding: Optional[str] = None
        # Whole attempt, set by the collector once it returns. The phase
        # fields stop at the transfer, but the budget also pays for the
        # cluster-label stamping that follows it.
        self.total_seconds: Optional[float] = None

    @property
    def elapsed_seconds(self) -> float:
        """What the attempt charged to the budget.

        total_seconds when the collector finished; otherwise the phases that
        did complete, which is all a cancelled attempt has.
        """
        if self.total_seconds is not None:
            return self.total_seconds
        return ((self.port_forward_seconds or 0.0) +
                (self.federate_seconds or 0.0))

    def summary(self) -> str:
        """A compact 'port_forward=..s, federate=..' breakdown for logs.

        'incomplete' marks a phase that did not finish (the key signal on a
        timeout: which phase blew the budget). This runs inside log calls, so
        it must never raise: the byte fields are formatted defensively even
        though federate_seconds is assigned last (so in practice they are
        always set whenever federate_seconds is).
        """
        if self.port_forward_seconds is not None:
            pf = f'{self.port_forward_seconds:.2f}s'
        else:
            pf = 'incomplete'
        if self.federate_seconds is not None:
            body = (f'{self.body_bytes / _MB:.1f}MiB'
                    if self.body_bytes is not None else 'unknown')
            wire = (f'{self.wire_bytes / _MB:.2f}MiB'
                    if self.wire_bytes is not None else 'unknown')
            fed = (f'{self.federate_seconds:.2f}s, body={body}, '
                   f'wire={wire}, enc={self.content_encoding}')
        else:
            fed = 'incomplete'
        if not self.has_port_forward:
            return f'federate={fed}'
        return f'port_forward={pf}, federate={fed}'


@contextlib.contextmanager
def time_it(name: str, group: str = 'default'):
    """Context manager to measure and record code execution duration."""
    if not METRICS_ENABLED:
        yield
    else:
        start_time = time.time()
        try:
            yield
        finally:
            duration = time.time() - start_time
            SKY_APISERVER_CODE_DURATION_SECONDS.labels(
                name=name, group=group).observe(duration)


def time_me(func):
    """Measure the duration of decorated function.

    Coroutine and generator functions are dispatched to wrappers that span
    their execution: calling them only builds the coroutine/generator object,
    so timing the call alone would record a near-zero duration.

    Async generator functions are rejected: delegating to one without losing
    ``asend`` and ``athrow`` is not expressible, and timing only their
    construction is exactly what this dispatch exists to prevent.
    """
    if inspect.isasyncgenfunction(func):
        raise TypeError('time_me does not support async generator functions: '
                        f'{func.__module__}/{func.__name__}')

    if inspect.iscoroutinefunction(func):
        return time_me_async(func)

    if inspect.isgeneratorfunction(func):

        @functools.wraps(func)
        def generator_wrapper(*args, **kwargs):
            if not METRICS_ENABLED:
                return (yield from func(*args, **kwargs))
            name = f'{func.__module__}/{func.__name__}'
            with time_it(name, group='function'):
                return (yield from func(*args, **kwargs))

        return generator_wrapper

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if not METRICS_ENABLED:
            return func(*args, **kwargs)
        name = f'{func.__module__}/{func.__name__}'
        with time_it(name, group='function'):
            return func(*args, **kwargs)

    return wrapper


def time_me_async(func):
    """Measure the duration of decorated async function."""

    @functools.wraps(func)
    async def async_wrapper(*args, **kwargs):
        if not METRICS_ENABLED:
            return await func(*args, **kwargs)
        name = f'{func.__module__}/{func.__name__}'
        with time_it(name, group='function'):
            return await func(*args, **kwargs)

    return async_wrapper


def _get_prometheus_target() -> Tuple[str, str, int]:
    """(namespace, service, port) of the Prometheus to federate from.

    Reads the `metrics.prometheus` server config section, falling back to
    the defaults that match the SkyPilot Helm chart. The metrics routes
    reload the config on every scrape, so changes are picked up at runtime.
    """
    namespace = skypilot_config.get_nested(
        ('metrics', 'prometheus', 'namespace'), _DEFAULT_PROMETHEUS_NAMESPACE)
    service = skypilot_config.get_nested(('metrics', 'prometheus', 'service'),
                                         _DEFAULT_PROMETHEUS_SERVICE)
    port = skypilot_config.get_nested(('metrics', 'prometheus', 'port'),
                                      _DEFAULT_PROMETHEUS_SERVICE_PORT)
    return namespace, service, port


def _read_cluster_identity_uid(core) -> Optional[str]:
    """Reads the kube-system namespace UID through the given CoreV1Api."""
    # Import lazily to avoid circular import (metrics -> provision ->
    # clouds -> metrics).
    # pylint: disable=import-outside-toplevel
    from sky.provision.kubernetes import utils as kubernetes_utils
    return kubernetes_utils.read_cluster_uid(core,
                                             _NAMESPACE_PROBE_TIMEOUT_SECONDS)


def _get_in_cluster_identity_uid() -> Optional[str]:
    """UID of kube-system in the cluster the API server runs in.

    Read through the in-cluster credentials, it acts as the identity
    anchor for local-context detection: a kubeconfig context that
    resolves kube-system to the same UID points at the cluster this API
    server runs in.

    Returns None when not running in a pod or when kube-system cannot be
    read (e.g. missing RBAC); in that case detection is disabled and
    every named context is treated as remote.
    """
    global _in_cluster_identity_uid, _anchor_read_failed
    with _in_cluster_identity_uid_lock:
        if _in_cluster_identity_uid is not None:
            return _in_cluster_identity_uid
    # Import lazily to avoid circular import (metrics -> provision ->
    # clouds -> metrics).
    # pylint: disable=import-outside-toplevel
    from sky.adaptors import kubernetes as kubernetes_adaptors
    from sky.provision.kubernetes import reads

    def _log_failure(message: str) -> None:
        # WARNING once per state change, DEBUG on repeats: a persistent
        # failure (e.g. missing RBAC) re-reads the anchor on every probe
        # backoff cycle and would spam the same warning forever.
        global _anchor_read_failed
        with _in_cluster_identity_uid_lock:
            first_failure = not _anchor_read_failed
            _anchor_read_failed = True
        if first_failure:
            logger.warning(message)
        else:
            logger.debug(message)

    try:
        core = reads.core_api(kubernetes_adaptors.in_cluster_context_name(),
                              consistency=reads.FRESH)
        uid = _read_cluster_identity_uid(core)
        if not uid:
            _record_anchor_read('no_uid')
            logger.debug(
                f'The {_CLUSTER_IDENTITY_NAMESPACE!r} namespace was read '
                f'through in-cluster credentials but carries no UID; '
                f'local-context detection is disabled until the next '
                f'attempt.')
            return None
    except kubernetes_adaptors.config_exception():
        # Not running inside a Kubernetes pod: there are no in-cluster
        # credentials, hence no local cluster to detect.
        _record_anchor_read('no_credentials')
        logger.debug('No in-cluster credentials; local-context detection '
                     'is disabled.')
        return None
    except kubernetes_adaptors.api_exception() as e:
        status = getattr(e, 'status', None)
        if status in (401, 403):
            _record_anchor_read('unauthorized')
            _log_failure(
                f'The in-cluster service account is not allowed to read '
                f'the {_CLUSTER_IDENTITY_NAMESPACE!r} namespace '
                f'(status={status}); local-context detection is disabled '
                f'and only the in-cluster context will be treated as '
                f'local. Grant `get` on the '
                f'{_CLUSTER_IDENTITY_NAMESPACE!r} namespace to the API '
                f'server service account (included in the Helm chart '
                f'default rbac.clusterRules) to enable detection: '
                f'{common_utils.format_exception(e)}')
        else:
            _record_anchor_read('error')
            _log_failure(
                f'Failed to read the {_CLUSTER_IDENTITY_NAMESPACE!r} '
                f'namespace through in-cluster credentials '
                f'(status={status}); local-context detection is disabled '
                f'until the next attempt: '
                f'{common_utils.format_exception(e)}')
        return None
    except Exception as e:  # pylint: disable=broad-except
        _record_anchor_read('error')
        _log_failure(
            f'Failed to read the {_CLUSTER_IDENTITY_NAMESPACE!r} namespace '
            f'through in-cluster credentials; local-context detection is '
            f'disabled until the next attempt and only the in-cluster '
            f'context will be treated as local: '
            f'{common_utils.format_exception(e)}')
        return None
    _record_anchor_read('success')
    with _in_cluster_identity_uid_lock:
        if _anchor_read_failed:
            _anchor_read_failed = False
            logger.info('In-cluster identity anchor read recovered; '
                        'local-context detection is enabled.')
        _in_cluster_identity_uid = uid
    return _in_cluster_identity_uid


def _next_probe_delay(conclusive: bool, consecutive_failures: int) -> float:
    """Seconds until a context's next probe, with jitter.

    Conclusive verdicts refresh on the cache TTL; inconclusive ones
    retry on an exponential backoff so a permanently failing context
    settles at one probe per _LOCAL_CONTEXT_FAILURE_RETRY_MAX_SECONDS
    instead of one per scrape cycle.
    """
    if conclusive:
        interval: float = _LOCAL_CONTEXT_CACHE_TTL_SECONDS
    else:
        interval = min(
            _LOCAL_CONTEXT_FAILURE_RETRY_SECONDS *
            2**max(0, consecutive_failures - 1),
            _LOCAL_CONTEXT_FAILURE_RETRY_MAX_SECONDS)
    return interval * (1 -
                       _LOCAL_CONTEXT_REFRESH_JITTER_FRACTION * random.random())


def is_local_context(context: str) -> bool:
    """Whether a kubeconfig context points at the API server's own cluster.

    The in-cluster context is local by construction (its credentials are
    the pod's own service account). Named contexts are probed: local iff
    the kube-system UID read through the context's credentials matches
    the API server's own cluster identity.

    Blocking (this is the probing primitive, normally run by the
    background probe worker — the request path reads verdicts through
    split_local_remote_contexts() instead). A fresh verdict is answered
    from the cache; otherwise the context is probed inline. Conclusive
    verdicts are sticky: an inconclusive probe (no identity anchor, 403,
    timeout) keeps the previous conclusive verdict and only shortens the
    re-probe interval, and a context that never concluded is remote —
    the safe answer, since the local cluster stays reachable via the
    in-cluster context.
    """
    # Import lazily to avoid circular import (metrics -> provision ->
    # clouds -> metrics).
    # pylint: disable=import-outside-toplevel
    from sky.adaptors import kubernetes as kubernetes_adaptors
    from sky.provision.kubernetes import reads
    if context == kubernetes_adaptors.in_cluster_context_name():
        return True
    now = time.time()
    with _local_context_cache_lock:
        entry = _local_context_cache.get(context)
        if entry is not None and now < entry.next_probe_at:
            # Not due for a probe: serve the verdict (or the safe
            # remote default while none has concluded yet).
            return bool(entry.verdict)
    start = time.monotonic()
    is_local = False
    conclusive = False
    own_uid = _get_in_cluster_identity_uid()
    if own_uid is not None:
        try:
            core = reads.core_api(context, consistency=reads.FRESH)
            probed_uid = _read_cluster_identity_uid(core)
            conclusive = bool(probed_uid)
            is_local = conclusive and probed_uid == own_uid
        except Exception as e:  # pylint: disable=broad-except
            status = getattr(e, 'status', None)
            status_str = f' (status={status})' if status is not None else ''
            logger.warning(
                f'Failed to probe the {_CLUSTER_IDENTITY_NAMESPACE!r} '
                f'namespace through context {context!r}{status_str}: '
                f'{common_utils.format_exception(e)}')
    duration = time.monotonic() - start
    with _local_context_cache_lock:
        entry = _local_context_cache.setdefault(context, _ContextDetection())
        if conclusive:
            if entry.consecutive_failures > 0 or entry.verdict is None:
                logger.info(
                    f'Local-context detection for {context!r} concluded: '
                    f'{"local" if is_local else "remote"}.')
            entry.verdict = is_local
            entry.consecutive_failures = 0
        else:
            entry.consecutive_failures += 1
        entry.next_probe_at = now + _next_probe_delay(
            conclusive, entry.consecutive_failures)
        verdict = entry.verdict
        failures = entry.consecutive_failures
        retry_in = entry.next_probe_at - now
    if conclusive:
        result = 'local' if is_local else 'remote'
    else:
        result = 'inconclusive'
        kept = ('keeping previous verdict '
                f'{"local" if verdict else "remote"}'
                if verdict is not None else 'treating it as remote')
        logger.warning(
            f'Local-context detection for {context!r} was inconclusive '
            f'(failure #{failures}); {kept}, retrying in {retry_in:.0f}s.')
    _record_detection_probe(context, result, duration)
    return bool(verdict)


def _cached_local_verdict(context: str) -> Optional[bool]:
    """Last conclusive verdict for a context, or None if none yet.

    Never probes, so it is safe to call from latency-sensitive paths.
    """
    # Import lazily to avoid circular import (metrics -> provision ->
    # clouds -> metrics).
    # pylint: disable=import-outside-toplevel
    from sky.adaptors import kubernetes as kubernetes_adaptors
    if context == kubernetes_adaptors.in_cluster_context_name():
        return True
    with _local_context_cache_lock:
        entry = _local_context_cache.get(context)
        if entry is not None:
            return entry.verdict
    return None


def _probe_worker_loop() -> None:
    """Drains the probe queue, one detection probe at a time."""
    while True:
        context = _probe_queue.get()
        try:
            is_local_context(context)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Local-context detection failed for {context!r}: '
                           f'{common_utils.format_exception(e)}')
        finally:
            with _local_context_cache_lock:
                _probe_pending.discard(context)
            if METRICS_ENABLED:
                SKY_APISERVER_LOCAL_CONTEXT_PROBE_QUEUE_DEPTH.dec()


def _schedule_probe(context: str) -> None:
    """Queues a background detection probe for context, deduplicated.

    An already-queued (or in-flight) context is not queued again, so a
    hung probe costs one queue slot total rather than one per scrape
    cycle. Starts the worker on first use and restarts it if found dead
    (threads do not survive fork).
    """
    global _probe_worker
    with _local_context_cache_lock:
        if context in _probe_pending:
            return
        _probe_pending.add(context)
        if _probe_worker is None or not _probe_worker.is_alive():
            _probe_worker = threading.Thread(target=_probe_worker_loop,
                                             name='local-context-probe-worker',
                                             daemon=True)
            _probe_worker.start()
    if METRICS_ENABLED:
        SKY_APISERVER_LOCAL_CONTEXT_PROBE_QUEUE_DEPTH.inc()
    _probe_queue.put(context)


def split_local_remote_contexts(
        contexts: List[str]) -> Tuple[List[str], List[str]]:
    """Partitions contexts into (local, remote), without blocking.

    Shared by the federation routes and /dashboard_config so both agree
    on which contexts point at the API server's own cluster. Verdicts
    are answered from the cache; contexts due for a probe (never probed,
    refresh interval elapsed, or failure backoff expired) are handed to
    the background probe worker and answered with the last conclusive
    verdict in the meantime. A context with no conclusive verdict yet is
    remote for this call — the safe answer; a later call picks up the
    worker's verdict from the cache. Never probes, joins, or spawns a
    thread per context, so it cannot stall the metrics event loop no
    matter how slow or broken a context is.
    """
    # Import lazily to avoid circular import (metrics -> provision ->
    # clouds -> metrics).
    # pylint: disable=import-outside-toplevel
    from sky.adaptors import kubernetes as kubernetes_adaptors
    if not contexts:
        return [], []
    in_cluster = kubernetes_adaptors.in_cluster_context_name()
    now = time.time()
    local: List[str] = []
    remote: List[str] = []
    for context in contexts:
        if context == in_cluster:
            # Local by construction; never probed.
            local.append(context)
            continue
        with _local_context_cache_lock:
            entry = _local_context_cache.get(context)
            verdict = entry.verdict if entry is not None else None
            due = entry is None or now >= entry.next_probe_at
        if due:
            _schedule_probe(context)
        if verdict is None:
            _record_served_verdict(context, 'unknown')
        else:
            _record_served_verdict(context, 'local' if verdict else 'remote')
        (local if verdict else remote).append(context)
    return local, remote


def start_svc_port_forward(
    context: str,
    namespace: str,
    service: str,
    service_port: int,
    on_process_start: Optional[Callable[[subprocess.Popen], None]] = None,
    abandoned: Optional[threading.Event] = None,
    startup_timeout: Optional[float] = None,
) -> Tuple[subprocess.Popen, int]:
    """Starts a port forward to a service in a Kubernetes cluster.
    Args:
        context: Kubernetes context name
        namespace: Namespace where the service is located
        service: Service name to port forward to
        service_port: Port on the service to forward to
        on_process_start: Called with the kubectl process the moment it is
            spawned. This runs in a thread that the caller cannot stop, so a
            caller that is cancelled mid-startup needs a handle on the child
            to be able to reap it.
        abandoned: Checked while waiting for the tunnel. Set by a caller that
            has given up, so the process is torn down here rather than
            outliving everything that knew about it.
        startup_timeout: How long the tunnel may take to report ready.
            Defaults to the share of the default per-context budget; a caller
            working to a different budget passes its own share so the two
            cannot end up inverted.
    Returns:
        Tuple of (subprocess.Popen process, local_port assigned)
    Raises:
        exceptions.PortForwardStartupError: If the tunnel does not come up,
            whether it failed to launch or was still not ready within
            _PORT_FORWARD_STARTUP_TIMEOUT_SECONDS.
    """
    start_port_forward_timeout = (startup_timeout if startup_timeout is not None
                                  else _PORT_FORWARD_STARTUP_TIMEOUT_SECONDS)
    terminate_port_forward_timeout = 5  # 5 second timeout

    # Use ':service_port' to let kubectl choose the local port
    cmd = [
        'kubectl', '--context', context, '-n', namespace, 'port-forward',
        f'service/{service}', f':{service_port}'
    ]

    env = os.environ.copy()
    # Use SkyPilot's kubeconfig discovery which respects KUBECONFIG env var
    # and falls back to ~/.kube/config.
    # Always set explicitly so subprocess gets the resolved paths even if
    # env var was modified after os.environ was last copied.
    # Import lazily to avoid circular import (metrics -> provision -> clouds
    # -> metrics).
    # pylint: disable=import-outside-toplevel
    from sky.adaptors import kubernetes as kubernetes_adaptors
    from sky.provision.kubernetes import utils as kubernetes_utils
    kubeconfig_paths = kubernetes_utils.get_kubeconfig_paths()
    env['KUBECONFIG'] = kubernetes_adaptors.ENV_KUBECONFIG_PATH_SEPARATOR.join(
        kubeconfig_paths)

    port_forward_process = None
    port_forward_exit = False
    local_port = None
    poller = None
    fd = None

    try:
        # start the port forward process
        port_forward_process = subprocess.Popen(cmd,
                                                stdout=subprocess.PIPE,
                                                stderr=subprocess.STDOUT,
                                                text=True,
                                                env=env)
        if on_process_start is not None:
            on_process_start(port_forward_process)

        # Use poll() instead of select() to avoid FD_SETSIZE limit
        poller = select.poll()
        assert port_forward_process.stdout is not None
        fd = port_forward_process.stdout.fileno()
        poller.register(fd, select.POLLIN)

        start_time = time.time()
        buffer = ''
        # wait for the port forward to start and extract the local port
        while time.time() - start_time < start_port_forward_timeout:
            if abandoned is not None and abandoned.is_set():
                # Nobody is waiting for this tunnel any more. Raising reaches
                # the handler below, which reaps the child.
                raise exceptions.PortForwardStartupError(
                    f'Port forward for service {service} in namespace '
                    f'{namespace} on context {context} was abandoned before '
                    f'it became ready')
            if port_forward_process.poll() is not None:
                # port forward process has terminated
                if port_forward_process.returncode != 0:
                    port_forward_exit = True
                break

            # Wait up to 1000ms for data to be available without blocking
            # poll() takes timeout in milliseconds
            events = poller.poll(_SELECT_TIMEOUT * 1000)

            if events:
                # Read available bytes from the FD without blocking
                raw = os.read(fd, _SELECT_BUFFER_SIZE)
                chunk = raw.decode(errors='ignore')
                buffer += chunk
                match = re.search(r'Forwarding from 127\.0\.0\.1:(\d+)', buffer)
                if match:
                    local_port = int(match.group(1))
                    break

            # sleep for 100ms to avoid busy-waiting
            time.sleep(0.1)
    except BaseException as e:  # pylint: disable=broad-exception-caught
        if port_forward_process:
            stop_svc_port_forward(port_forward_process,
                                  timeout=terminate_port_forward_timeout)
        # Launching or polling kubectl failed (a missing binary raises
        # FileNotFoundError here), so no tunnel came up and nothing was asked
        # of the Prometheus behind it: same bucket as the failures below.
        # BaseException keeps propagating unchanged.
        if isinstance(e, Exception):
            raise exceptions.PortForwardStartupError(
                f'Port forward failed to start for service {service} in '
                f'namespace {namespace} on context {context}: '
                f'{common_utils.format_exception(e)}') from e
        raise
    finally:
        if poller is not None and fd is not None:
            try:
                poller.unregister(fd)
            except (OSError, ValueError):
                # FD may already be unregistered or invalid
                pass
    if port_forward_exit:
        raise exceptions.PortForwardStartupError(
            f'Port forward failed for service {service} in '
            f'namespace {namespace} on context {context}')
    if local_port is None:
        try:
            if port_forward_process:
                stop_svc_port_forward(port_forward_process,
                                      timeout=terminate_port_forward_timeout)
        finally:
            # Naming the budget makes the number to revisit visible in the log.
            raise exceptions.PortForwardStartupError(
                f'Failed to extract local port for service {service} in '
                f'namespace {namespace} on context {context} within '
                f'{start_port_forward_timeout}s')

    return port_forward_process, local_port


def stop_svc_port_forward(port_forward_process: subprocess.Popen,
                          timeout: int = 5) -> None:
    """Stops a port forward to a service in a Kubernetes cluster.

    Blocking (up to roughly 2x timeout when kubectl ignores SIGTERM). Call it
    from a thread, never from the metrics event loop -- see
    stop_svc_port_forward_off_loop.

    Args:
        port_forward_process: The subprocess.Popen process to terminate
    """
    try:
        port_forward_process.terminate()
        port_forward_process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        port_forward_process.kill()
        try:
            port_forward_process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # SIGKILL cannot be caught, so anything still unreaped here is
            # stuck in the kernel (uninterruptible sleep). Waiting forever
            # for it would pin this thread for the life of the process;
            # leaving the zombie to be reaped later is the lesser cost.
            logger.warning(
                f'Port forward process {port_forward_process.pid} did not exit '
                f'{timeout}s after SIGKILL; abandoning it.')


def stop_svc_port_forward_off_loop(
        port_forward_process: subprocess.Popen) -> None:
    """Tears a port forward down without spending event-loop time on it.

    The teardown cannot be awaited: asyncio.wait_for() cancels the federation
    coroutine at the per-context budget, and an `await` in the `finally` that
    follows re-raises CancelledError immediately -- the kubectl child would
    leak. Running it inline instead keeps the guarantee but charges the
    terminate-and-wait to the loop that also serves /metrics, once per
    context. A detached thread keeps both: the teardown always runs to
    completion, and the loop never waits for it.
    """
    threading.Thread(target=stop_svc_port_forward,
                     args=(port_forward_process,),
                     name='metrics-port-forward-stop',
                     daemon=True).start()


async def send_metrics_request_with_port_forward(
        context: str,
        namespace: str,
        service: str,
        service_port: int,
        endpoint_path: str = '/federate',
        match_patterns: Optional[List[str]] = None,
        timeout: float = 30.0,
        route: str = 'gpu-metrics',
        stats: Optional[FederationStats] = None) -> str:
    """Sends a metrics request to a Prometheus endpoint via port forwarding.
    Args:
        context: Kubernetes context name
        namespace: Namespace where the service is located
        service: Service name to port forward to
        service_port: Port on the service to forward to
        endpoint_path: Path to append to the localhost endpoint (e.g.,
            '/federate')
        match_patterns: List of metric patterns to match (for federate
            endpoint)
        timeout: Request timeout in seconds
        route: Federation route label for metrics/logs ('gpu-metrics' or
            'endpoints-metrics'); does not affect the request itself.
        stats: Optional FederationStats filled in phase-by-phase so the caller
            can report the port-forward vs. federate breakdown even if this
            call is cancelled by a timeout. A fresh one is used if not given.
    Returns:
        Response text containing the metrics
    Raises:
        RuntimeError: If port forward or HTTP request fails
    """
    if stats is None:
        stats = FederationStats()
    port_forward_process = None
    # start_svc_port_forward runs in a thread, which cancelling this coroutine
    # cannot stop: the await raises while the thread goes on to spawn kubectl.
    # These two give the teardown below a handle on that child either way --
    # spawned is filled the moment it exists, and abandoned tells the thread to
    # reap it itself if it has not got that far.
    spawned: List[subprocess.Popen] = []
    abandoned = threading.Event()
    # monotonic() so durations are immune to wall-clock adjustments.
    try:
        # Start port forward.
        pf_start = time.monotonic()
        port_forward_process, local_port = await asyncio.to_thread(
            start_svc_port_forward, context, namespace, service, service_port,
            spawned.append, abandoned,
            timeout * _PORT_FORWARD_STARTUP_BUDGET_FRACTION)
        stats.port_forward_seconds = time.monotonic() - pf_start
        record_federation_phase(context, route, 'port_forward',
                                stats.port_forward_seconds)

        # Build endpoint URL
        endpoint = f'http://localhost:{local_port}{endpoint_path}'

        # Make HTTP request. httpx sends `Accept-Encoding: gzip, deflate` by
        # default and transparently decompresses, so a Prometheus that
        # compresses /federate (any version >= 2.0) is already gzipped on the
        # wire; stats captures content-encoding + wire vs. decompressed size so
        # this is observable rather than assumed.
        federate_start = time.monotonic()
        async with httpx.AsyncClient(timeout=timeout) as client:
            if match_patterns:
                # For federate endpoint, add match[] parameters
                params = [('match[]', pattern) for pattern in match_patterns]
                response = await client.get(endpoint, params=params)
            else:
                response = await client.get(endpoint)

            response.raise_for_status()
            text = response.text
            # response.content is the decompressed body (already materialized
            # for a non-streamed request, no await); num_bytes_downloaded is
            # the raw on-wire (compressed) count.
            stats.body_bytes = len(response.content)
            stats.wire_bytes = response.num_bytes_downloaded
            stats.content_encoding = response.headers.get(
                'content-encoding', 'identity')
            # Assign federate_seconds LAST so that (federate_seconds is not
            # None) structurally implies the byte fields are set — summary()
            # relies on this. The body is already materialized above, so
            # measuring the duration here does not lose any transfer time.
            stats.federate_seconds = time.monotonic() - federate_start
            record_federation_phase(context, route, 'federate',
                                    stats.federate_seconds)
            record_federation_payload(context, route, stats.body_bytes)
            return text

    finally:
        abandoned.set()
        # On the cancelled-mid-startup path port_forward_process is still
        # None while the thread holds a live child, so fall back to whatever
        # it spawned.
        process = port_forward_process or (spawned[0] if spawned else None)
        # Hand the teardown to a detached thread: it must run even when this
        # coroutine is being cancelled by asyncio.wait_for(), and it must not
        # be charged to the loop that serves /metrics. See
        # stop_svc_port_forward_off_loop.
        if process:
            stop_svc_port_forward_off_loop(process)


# Matches an existing `cluster="..."` label token in a metric line's label
# section. Valid exposition escapes quotes inside label values, so the raw
# substring `cluster="` can only start an actual label; the lookbehind keeps
# names like `k8s_cluster` from matching.
_CLUSTER_LABEL_RE = re.compile(r'(?<![A-Za-z0-9_])cluster="')
# Cheap necessary condition for _CLUSTER_LABEL_RE to match. The regex only
# differs from this literal by rejecting a preceding word character, so a
# line without the literal can never match — the substring test is a
# false-negative-free pre-filter. It matters because the regex runs once
# per federated series: at multi-hundred-MiB payloads the regex dominates
# this loop, while the (almost always false) substring test is a C-level
# scan an order of magnitude cheaper.
_CLUSTER_LABEL_LITERAL = 'cluster="'
# The whole `cluster="..."` token, value included, for replace_existing.
# Label values escape '"' and '\\' with a backslash, so the value is any run
# of non-quote/non-backslash characters or backslash escapes.
_CLUSTER_LABEL_TOKEN_RE = re.compile(
    r'(?<![A-Za-z0-9_])cluster="(?:[^"\\]|\\.)*"')


def _stamp_cluster_label(metrics_text: str,
                         context: str,
                         replace_existing: bool = False) -> str:
    """Body of add_cluster_name_label(); see it for semantics.

    Split out as a plain sync function so it can be handed to a worker
    thread: it is CPU-bound with no await points, and a federated payload
    can be hundreds of MiB, so running it on the event loop would stall
    every other endpoint served by the metrics server (notably /metrics)
    for as long as the stamping takes.
    """
    lines = metrics_text.strip().split('\n')
    modified_lines = []
    already_labeled = 0
    replaced = 0
    prefix = f'cluster="{context}",'
    only_label = f'cluster="{context}"'

    for line in lines:
        # keep comment lines and empty lines as-is
        if line.startswith('#') or not line.strip():
            modified_lines.append(line)
            continue
        # if line is a metric line with labels, add cluster label. rfind
        # for the closing brace: label values may legitimately contain '}'
        # (the sample value/timestamp after the label section cannot).
        brace_start = line.find('{')
        brace_end = line.rfind('}')
        if brace_start != -1 and brace_end > brace_start:
            metric_name = line[:brace_start]
            existing_labels = line[brace_start + 1:brace_end]
            rest_of_line = line[brace_end + 1:]

            if (_CLUSTER_LABEL_LITERAL in existing_labels and
                    _CLUSTER_LABEL_RE.search(existing_labels)):
                if not replace_existing:
                    # Already attributed; re-stamping would duplicate the
                    # cluster label and invalidate the whole scrape body.
                    already_labeled += 1
                    modified_lines.append(line)
                    continue
                # The source stamped its own identity (Prometheus /federate
                # applies global.external_labels to every exported series);
                # re-attribute the series to this context. A lambda keeps
                # re.sub from interpreting backslashes in the context.
                replaced += 1
                new_labels = _CLUSTER_LABEL_TOKEN_RE.sub(
                    lambda _: only_label, existing_labels)
                modified_lines.append(
                    f'{metric_name}{{{new_labels}}}{rest_of_line}')
                continue

            if existing_labels:
                new_labels = f'{prefix}{existing_labels}'
            else:
                new_labels = only_label

            modified_line = f'{metric_name}{{{new_labels}}}{rest_of_line}'
            modified_lines.append(modified_line)
        else:
            # keep other lines as-is
            modified_lines.append(line)

    if already_labeled:
        # Aggregated (never per line): during real self-federation nearly
        # every line matches. A large fraction usually means this context
        # resolves to the central Prometheus itself, i.e. a local context
        # is being federated as remote (e.g. detection lacks RBAC).
        logger.debug(
            f'{already_labeled}/{len(lines)} series federated from context '
            f'{context!r} already carried a cluster label and were left '
            f'unstamped.')
    if replaced:
        logger.debug(
            f'{replaced}/{len(lines)} series federated from context '
            f'{context!r} carried a source-side cluster label (e.g. the '
            f'source Prometheus\'s external_labels) and were re-attributed.')

    return '\n'.join(modified_lines)


async def add_cluster_name_label(metrics_text: str,
                                 context: str,
                                 replace_existing: bool = False) -> str:
    """Adds a cluster label to each metric line.

    Skips lines that already carry a `cluster` label (stamped by a
    previous federation pass, or labeled at the source): re-stamping
    would produce two `cluster` labels on one line, which is a hard
    duplicate-label error that makes Prometheus roll back the entire
    /gpu-metrics scrape body. This is the safety net for the fail-safe
    path in split_local_remote_contexts(): if a local context is ever
    misdetected as remote (missing RBAC, cold start, transient probe
    error), its already-stamped series are federated back here, and
    skipping keeps them byte-identical to the stored series so ingestion
    collapses them to a no-op instead of poisoning the scrape.

    With ``replace_existing`` an existing label is overwritten instead.
    That is only safe where the safety net above can never be needed,
    i.e. the payload cannot be this server's own stamped series. Slurm
    federation qualifies: there is no "local" Slurm context, while a
    cluster's own Prometheus commonly sets a `cluster` external label
    (which /federate applies to every exported series); left in place it
    would hide the series from every `cluster="slurm/<name>"` query.

    Runs in a worker thread: the metrics server serves /metrics,
    /gpu-metrics and /endpoints-metrics from a single event loop, and a
    large fleet's federated payload takes tens of seconds of pure CPU to
    rewrite. Done inline that stalls the loop outright and the
    concurrent /metrics scrape times out (up == 0) once per federation
    cycle; in a thread the loop keeps accepting and answering requests
    while the rewrite proceeds.

    Args:
        metrics_text: The text containing the metrics
        context: The cluster name
    """
    return await asyncio.to_thread(_stamp_cluster_label, metrics_text, context,
                                   replace_existing)


# node-exporter's InfiniBand / RoCE series, one per RDMA device port. Per node
# (no pod label): the GPU dashboard's node network panel joins them to DCGM's
# series on (cluster, node).
_NODE_RDMA_METRICS = (
    # tx/rx bytes: the GPU dashboard's node network panel.
    'node_infiniband_port_data_transmitted_bytes_total',
    'node_infiniband_port_data_received_bytes_total',
    # Work-completion errors. A NIC can fail every multi-node job while its
    # link stays up at full rate with no link errors; these are what rise then.
    'node_infiniband_req_cqes_errors_total',
    'node_infiniband_req_cqes_flush_errors_total',
    'node_infiniband_resp_cqes_errors_total',
    'node_infiniband_resp_cqes_flush_errors_total',
    'node_infiniband_req_remote_invalid_request_errors_total',
    # Link drops, recoveries and physical-layer errors.
    'node_infiniband_link_downed_total',
    'node_infiniband_link_error_recovery_total',
    'node_infiniband_symbol_error_total',
    'node_infiniband_port_errors_received_total',
    'node_infiniband_local_link_integrity_errors_total',
    # RoCE transport retransmits and ack timeouts.
    'node_infiniband_roce_adp_retransmits_total',
    'node_infiniband_local_ack_timeout_errors_total',
    # Negotiated link rate: a port that trained below its rated speed.
    'node_infiniband_rate_bytes_per_second',
)

# AWS EFA hardware counters (node_amazonefa_*), one per EFA device port.
# Joined to DCGM series on (cluster, node) by the GPU dashboard RDMA panels.
_NODE_EFA_METRICS = (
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
)

# Series federated from each context's Prometheus by /gpu-metrics: DCGM, host
# CPU/memory, node RDMA throughput, errors and link changes, kube_pod_labels,
# and cAdvisor container metrics (per-pod CPU/Memory in the Telemetry section
# joins on (pod, namespace) with kube_pod_labels — same join shape the GPU
# panels use to filter by SkyPilot cluster name).
GPU_METRICS_MATCH_PATTERNS = [
    '{__name__=~"node_memory_MemAvailable_bytes|node_memory_MemTotal_bytes|DCGM_.*"}',  # pylint: disable=line-too-long
    'kube_pod_labels',
    'node_cpu_seconds_total{mode="idle"}',
    '{__name__=~"' + '|'.join(_NODE_RDMA_METRICS) + '"}',
    '{__name__=~"' + '|'.join(_NODE_EFA_METRICS) + '"}',
    # Link drops of the RDMA network interfaces (rdma* for RoCE, ib* for
    # InfiniBand), one per drop. A flapping RoCE port leaves
    # node_infiniband_link_downed_total at 0; this is what rises.
    'node_network_carrier_down_changes_total{device=~"rdma.*|ib.*"}',
    'container_cpu_usage_seconds_total{container!="",container!="POD"}',
    'container_memory_working_set_bytes{container!="",container!="POD"}',
    # GPU allocation metrics — pod requests + node capacity for nvidia/amd
    # GPUs. Enables cluster-wide % allocated computations.
    # NOTE: kube-state-metrics sanitizes resource names by replacing
    # `.` and `/` with `_`, so the label value is `nvidia_com_gpu` (not
    # `nvidia.com/gpu`). Getting this wrong causes the match to return 0
    # series while the scrape still succeeds.
    'kube_pod_container_resource_requests{resource=~"nvidia_com_gpu|amd_com_gpu"}',  # pylint: disable=line-too-long
    'kube_node_status_allocatable{resource=~"nvidia_com_gpu|amd_com_gpu"}',
]


async def get_metrics_for_context(
        context: str,
        stats: Optional[FederationStats] = None,
        timeout: float = PER_CONTEXT_TIMEOUT_SECONDS) -> str:
    """Get GPU metrics for a single Kubernetes context.
    Args:
        context: Kubernetes context name
        stats: Optional FederationStats populated with the port-forward /
            federate timing + payload size for this context (see the caller's
            timeout logging).
        timeout: Whole-attempt budget for this context. The phase budgets
            inside are shares of it, so passing the caller's own budget keeps
            them in step with the deadline it will actually enforce.
    Returns:
        metrics_text: String containing the metrics
    Raises:
        Exception: If metrics collection fails for any reason
    """
    match_patterns = GPU_METRICS_MATCH_PATTERNS
    prometheus_namespace, prometheus_service, prometheus_port = (
        _get_prometheus_target())

    started = time.monotonic()
    try:
        metrics_text = await send_metrics_request_with_port_forward(
            context=context,
            namespace=prometheus_namespace,
            service=prometheus_service,
            service_port=prometheus_port,
            endpoint_path='/federate',
            match_patterns=match_patterns,
            timeout=timeout,
            route='gpu-metrics',
            stats=stats)

        # add cluster name as a label to each metric line
        metrics_text = await add_cluster_name_label(metrics_text, context)
    finally:
        # Includes the stamping above, which the phase fields stop short of
        # but the budget still pays for.
        if stats is not None:
            stats.total_seconds = time.monotonic() - started

    return metrics_text


# Series federated from a Slurm cluster's Prometheus. Slurm clusters run no
# kube-state-metrics or cAdvisor, so only node-exporter + DCGM series are
# requested.
SLURM_GPU_METRICS_MATCH_PATTERNS = [
    '{__name__=~"node_memory_MemAvailable_bytes|node_memory_MemTotal_bytes|DCGM_.*"}',  # pylint: disable=line-too-long
    'node_cpu_seconds_total{mode="idle"}',
]

# Context-string prefix under which Slurm series are stamped
# ('slurm/<cluster>').
SLURM_CONTEXT_PREFIX = 'slurm/'

# Headroom, in seconds, that curl's own limit leaves inside a Slurm cluster's
# federation budget: the SSH connect before the request and the cluster-label
# stamping after it have to fit in the same budget.
_SLURM_FEDERATE_CURL_HEADROOM_SECONDS = 5

# A Prometheus label name. Filter keys are validated against this before
# being interpolated into a selector: an invalid name would produce a
# selector Prometheus rejects, failing the whole cluster's federation.
_PROM_LABEL_NAME_RE = re.compile(r'^[a-zA-Z_][a-zA-Z0-9_]*$')


def _escape_prom_label_value(value: str) -> str:
    """Escapes a string for use inside a double-quoted label matcher.

    Prometheus string literals take backslash escapes; a literal newline,
    by contrast, ends the selector mid-string and fails the whole request.
    """
    return (value.replace('\\', '\\\\').replace('"',
                                                '\\"').replace('\n', '\\n'))


def _slurm_prometheus_url(cluster_name: str) -> Optional[str]:
    """Configured /federate base URL for a Slurm cluster, if any.

    Resolution order: the per-cluster
    ``slurm.cluster_configs.<name>.prometheus.url``; the flat
    ``prometheus_url`` it replaced (still honored — live in deployed configs,
    and dropping it would silently stop a cluster's federation on upgrade);
    then the shared ``slurm.prometheus.url`` default, so a single central
    Prometheus serving every fleet need not be repeated on each cluster.
    """
    url = skypilot_config.get_nested(
        ('slurm', 'cluster_configs', cluster_name, 'prometheus', 'url'), None)
    if url:
        return url
    flat = skypilot_config.get_nested(
        ('slurm', 'cluster_configs', cluster_name, 'prometheus_url'), None)
    if flat:
        return flat
    return skypilot_config.get_nested(('slurm', 'prometheus', 'url'), None)


def get_slurm_prometheus_filters(cluster_name: str) -> Dict[str, str]:
    """Label matchers scoping a Slurm cluster's slice of its Prometheus.

    Read from ``slurm.cluster_configs.<name>.prometheus.filter``: a mapping
    of label name to exact value. Entries whose key is not a valid Prometheus
    label name are dropped with a warning rather than allowed to corrupt the
    selector, which would fail the cluster's whole federation.
    """
    raw = skypilot_config.get_nested(
        ('slurm', 'cluster_configs', cluster_name, 'prometheus', 'filter'),
        None) or {}
    if not isinstance(raw, dict):
        logger.warning(
            f'Ignoring prometheus.filter for Slurm cluster {cluster_name!r}: '
            f'expected a mapping of label name to value, got {type(raw)}.')
        return {}
    filters: Dict[str, str] = {}
    for label, value in raw.items():
        if not _PROM_LABEL_NAME_RE.match(str(label)):
            logger.warning(
                f'Ignoring prometheus.filter entry {label!r} for Slurm '
                f'cluster {cluster_name!r}: not a valid Prometheus label '
                f'name.')
            continue
        filters[str(label)] = str(value)
    return filters


def slurm_federate_matchers(
        cluster_name: str,
        federated: Optional[Iterable[str]] = None) -> List[str]:
    """Label matchers appended to this cluster's /federate selectors.

    Two sources, both aimed at the same problem: one Prometheus that
    aggregates several fleets, where an unscoped ``DCGM_.*`` pull would
    attribute every fleet's series to whichever Slurm cluster asked.

    1. This cluster's own ``prometheus.filter`` becomes positive matchers,
       so the source Prometheus does the filtering and only this fleet's
       series cross the wire.
    2. Sibling clusters configured against the *same* ``prometheus.url``
       contribute negative matchers derived from their own filters. This is
       what keeps a fleet from being double-counted when only some clusters
       declare a filter: whatever a sibling has positively claimed is
       excluded here. Only single-label sibling filters are usable — a
       multi-label filter negates to a disjunction, which a Prometheus
       selector (an AND of matchers) cannot express; when that leaves an
       unfiltered cluster unable to carve out a sibling's slice, a warning
       is logged instead of silently double-counting. A label this
       cluster already constrains is left alone, since its own filter is
       the more specific statement.

    ``federated`` is the list of clusters being federated; when omitted it
    is enumerated with get_slurm_metrics_clusters().
    """
    own = get_slurm_prometheus_filters(cluster_name)
    matchers = [
        f'{label}="{_escape_prom_label_value(value)}"'
        for label, value in sorted(own.items())
    ]

    url = _slurm_prometheus_url(cluster_name)
    if url is None:
        return matchers
    # Trailing-slash variants are the same service — the federate URL is
    # built with the same rstrip — and must count as sharing a Prometheus,
    # or an unfiltered cluster silently re-imports its sibling's slice.
    url = url.rstrip('/')

    # Candidates come from the config mapping first: it is a plain dict read,
    # where get_slurm_metrics_clusters() enumerates ~/.slurm/config. The
    # overwhelmingly common case is a cluster that shares its Prometheus with
    # nobody, and that case should not pay for the enumeration.
    configs = skypilot_config.get_nested(
        ('slurm', 'cluster_configs'), None) or {}
    candidates = [
        name for name in configs if name != cluster_name and
        (_slurm_prometheus_url(name) or '').rstrip('/') == url
    ]
    if not candidates:
        return matchers

    # Narrowed to clusters actually federated: a cluster no workspace allows
    # claims nothing, so subtracting its slice here would drop series no
    # cluster goes on to collect.
    federated = set(
        get_slurm_metrics_clusters() if federated is None else federated)
    for sibling in candidates:
        if sibling not in federated:
            continue
        sibling_filters = get_slurm_prometheus_filters(sibling)
        if len(sibling_filters) != 1:
            if sibling_filters and not own:
                # This cluster pulls the whole endpoint and cannot carve
                # out the sibling's compound slice, so that fleet will be
                # collected twice. Surfaced rather than silent: the fix is
                # a filter on this cluster (or a single-label one on the
                # sibling).
                logger.warning(
                    f'Slurm cluster {cluster_name!r} has no '
                    f'prometheus.filter and shares its Prometheus with '
                    f'{sibling!r}, whose multi-label filter cannot be '
                    f'excluded from an unscoped pull; {sibling!r} series '
                    f'may be double-counted. Configure a filter for '
                    f'{cluster_name!r} to scope its slice.')
            continue
        label, value = next(iter(sibling_filters.items()))
        if label in own:
            continue
        matchers.append(f'{label}!="{_escape_prom_label_value(value)}"')
    return matchers


def _with_label_matchers(pattern: str, matchers: List[str]) -> str:
    """Adds ``matchers`` to a /federate selector's label section."""
    if not matchers:
        return pattern
    extra = ','.join(matchers)
    if pattern.endswith('}'):
        head = pattern[:-1]
        # '{}' / a bare '{' would leave a leading comma, which Prometheus
        # rejects.
        separator = '' if head.endswith('{') else ','
        return f'{head}{separator}{extra}}}'
    return f'{pattern}{{{extra}}}'


def get_slurm_metrics_clusters() -> List[str]:
    """Slurm clusters opted into GPU metrics federation.

    A cluster participates when some workspace allows it (the server's
    ``slurm.allowed_clusters`` or a workspace's override, as with Kubernetes
    contexts; defaults to every cluster in ``~/.slurm/config``) *and*
    ``slurm.cluster_configs.<name>.prometheus.url`` is set: the URL of a
    Prometheus reachable *from a login node* — the cluster's own, or the
    ``prometheus.via`` cluster's — that scrapes the cluster's node/DCGM
    exporters. No SSH probing happens here — enumeration reads only local
    config.
    """
    try:
        # pylint: disable=import-outside-toplevel
        from sky import clouds
        # In-function: visibility imports global_user_state (through
        # workspaces.core), which imports this module.
        from sky.workspaces import visibility

        names = set(clouds.Slurm.existing_allowed_clusters(silent=True))
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Could not enumerate Slurm clusters: {e}')
        return []
    # Clusters only another workspace allows are federated too, as the
    # Kubernetes federation does with get_every_workspace_contexts().
    workspaces = set(
        skypilot_config.get_nested(('workspaces',), default_value={}) or {})
    workspaces.add(constants.SKYPILOT_DEFAULT_WORKSPACE)
    names |= visibility.visible_for_workspaces(workspaces, 'slurm')
    return sorted(name for name in names if _slurm_prometheus_url(name))


async def get_metrics_for_slurm_cluster(
        cluster_name: str,
        stats: Optional[FederationStats] = None,
        timeout: float = 30.0,
        federated: Optional[Iterable[str]] = None) -> str:
    """Federate GPU metrics from a Slurm cluster's own Prometheus.

    The /federate request is executed *on* a login node (curl) through
    that cluster's SSH transport, so it traverses outbound-only tunnel
    agents unchanged and never requires network reachability from the API
    server to the cluster's Prometheus. By default that is this cluster's
    own login node; ``prometheus.via`` names a different Slurm cluster to
    run the curl on, for a central Prometheus reachable from only some
    login nodes — every cluster it aggregates can then still be collected,
    each through the login node that can reach it. Series are stamped with
    ``cluster="slurm/<name>"`` regardless of which login node fetched
    them, mirroring the Kubernetes federation path, so every downstream
    consumer (central Prometheus, Grafana dashboards, other queries)
    treats the Slurm cluster like any other context.

    Timeouts mirror the Kubernetes path's single per-context budget: the
    SSH invocation is hard-killed at ``timeout`` (a hung login node cannot
    leak the worker thread past the scrape — asyncio.wait_for() cancels
    only the awaiting coroutine, never the thread), and curl's own limit
    sits a few seconds inside it to leave room for the SSH connect.

    Args:
        cluster_name: Slurm cluster name (a Host alias in ~/.slurm/config).
        stats: Optional FederationStats; only the federate timing/size are
            populated (there is no port-forward phase on this path).
        timeout: Budget in seconds for the whole fetch. Must fit within the
            per-context timeout in sky/server/metrics.py
            (_PER_CONTEXT_TIMEOUT_SECONDS).
        federated: The clusters being federated, passed so the sibling
            filter does not enumerate them again on the event loop. See
            slurm_federate_matchers().

    Raises:
        Exception: If the login-node curl or the federate request fails.
    """
    slurm_started = time.monotonic()
    prometheus_url = _slurm_prometheus_url(cluster_name)
    if not prometheus_url:
        raise ValueError(
            f'No prometheus.url configured for Slurm cluster {cluster_name!r}')
    login_cluster = skypilot_config.get_nested(
        ('slurm', 'cluster_configs', cluster_name, 'prometheus', 'via'),
        None) or skypilot_config.get_nested(
            ('slurm', 'prometheus', 'via'), None) or cluster_name

    # Scope the pull when the source Prometheus aggregates several fleets;
    # without this every fleet's series would be stamped with this cluster's
    # context. See slurm_federate_matchers().
    matchers = slurm_federate_matchers(cluster_name, federated)
    query = '&'.join('match[]=' +
                     urllib.parse.quote(_with_label_matchers(pattern, matchers))
                     for pattern in SLURM_GPU_METRICS_MATCH_PATTERNS)
    federate_url = prometheus_url.rstrip('/') + '/federate?' + query
    curl_timeout = max(1, int(timeout) - _SLURM_FEDERATE_CURL_HEADROOM_SECONDS)
    # -g (--globoff): curl otherwise parses the '[]' of 'match[]' as a URL
    # glob; curl < 7.61 (e.g. CentOS 7 login nodes) rejects it outright.
    curl_cmd = (f'curl -g -sS --fail -m {curl_timeout} '
                f'{shlex.quote(federate_url)}')

    def _fetch() -> str:
        # pylint: disable=import-outside-toplevel
        from sky.provision.slurm import utils as slurm_utils

        # The framed transport keeps login-shell noise (profile.d banners,
        # module notices) out of stdout: a stray line ahead of the
        # exposition text would make Prometheus reject the *entire*
        # /gpu-metrics body, every cluster included.
        returncode, stdout, stderr = slurm_utils.run_on_login_node(
            login_cluster, curl_cmd, timeout=int(timeout))
        if returncode != 0:
            via = ('' if login_cluster == cluster_name else
                   f' (via {login_cluster!r})')
            raise RuntimeError(
                f'Federate curl on Slurm cluster {cluster_name!r}{via} '
                f'exited {returncode}: {(stderr or stdout).strip()[:500]}')
        return stdout

    start = time.monotonic()
    metrics_text = await asyncio.to_thread(_fetch)
    if stats is not None:
        stats.federate_seconds = time.monotonic() - start
        stats.body_bytes = len(metrics_text.encode('utf-8'))

    # replace_existing: the cluster's Prometheus may stamp its own
    # `cluster` external label on every federated series; that must become
    # the SkyPilot context or the series never match cluster="slurm/<name>".
    try:
        return await add_cluster_name_label(metrics_text,
                                            SLURM_CONTEXT_PREFIX + cluster_name,
                                            replace_existing=True)
    finally:
        if stats is not None:
            stats.total_seconds = time.monotonic() - slurm_started


# Series federated from each context's Prometheus by /endpoints-metrics: the
# serving engines' native metrics (vllm:* today; future engines append their
# prefixes, e.g. sglang:*), plus the workload kube-state-metrics the
# Autoscaling dashboard plots — Deployment replica counts and the
# autoscaler-managed HPA target threshold. These ride the endpoints route
# (not /gpu-metrics) because they exist solely for endpoint observability.
ENDPOINT_METRICS_MATCH_PATTERNS = [
    '{__name__=~"vllm:.*"}',
    '{__name__=~"litellm_.*"}',
    '{__name__=~"kube_deployment_.*|kube_horizontalpodautoscaler_spec_target_metric"}',  # pylint: disable=line-too-long
]


async def get_endpoint_metrics_for_context(
        context: str,
        stats: Optional[FederationStats] = None,
        timeout: float = PER_CONTEXT_TIMEOUT_SECONDS) -> str:
    """Get Sky Endpoint serving-engine metrics for a single K8s context.

    Mirrors get_metrics_for_context() but federates the serving engines'
    native Prometheus series instead of DCGM/node metrics. vLLM exports
    ``vllm:*``-prefixed names and LiteLLM proxies export ``litellm_*``.
    Future engines append their own prefixes here (e.g. ``sglang:*``).

    Args:
        context: Kubernetes context name
        stats: Optional FederationStats populated with the port-forward /
            federate timing + payload size for this context.
        timeout: Whole-attempt budget for this context; see
            get_metrics_for_context.
    Returns:
        metrics_text: String containing the metrics
    Raises:
        Exception: If metrics collection fails for any reason
    """
    match_patterns = ENDPOINT_METRICS_MATCH_PATTERNS
    prometheus_namespace, prometheus_service, prometheus_port = (
        _get_prometheus_target())

    started = time.monotonic()
    try:
        metrics_text = await send_metrics_request_with_port_forward(
            context=context,
            namespace=prometheus_namespace,
            service=prometheus_service,
            service_port=prometheus_port,
            endpoint_path='/federate',
            match_patterns=match_patterns,
            timeout=timeout,
            route='endpoints-metrics',
            stats=stats)

        # add cluster name as a label to each metric line
        metrics_text = await add_cluster_name_label(metrics_text, context)
    finally:
        if stats is not None:
            stats.total_seconds = time.monotonic() - started

    return metrics_text
