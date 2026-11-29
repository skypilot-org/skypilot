"""Two-stage wait for the internal Ray cluster on Kubernetes.

Why this exists
---------------
After the pods are Running, ``sky.provision.provisioner._post_provision_setup``
must wait for the Ray cluster that the pod entrypoint starts asynchronously
before it can finish runtime setup. The legacy wait (provisioner.py, K8s
branch) polls ``check_ray_port_and_cluster_healthy()`` once a second for up
to 90 s. Each iteration of that check runs *three* Python startups over SSH
on the head pod -- two to read the dumped Ray port
(``instance_setup._RAY_PORT_COMMAND``) and one to query the GCS node table
(``instance_setup.RAY_ALIVE_NODE_COUNT_COMMAND``) -- and on Kubernetes SSH
means a fresh connection through a ``kubectl port-forward`` tunnel each time
(``sky.provision.kubernetes.utils`` port-forward proxy; ControlMaster is
disabled for the port-forward path). On a contended single-node Kind cluster
that makes each probe cost seconds, and the probes themselves load the head
pod while Ray is still starting.

This module splits the wait into two stages with the same exit condition
(all ``num_instances`` Ray nodes alive) and the same 90 s deadline:

1. **Port watch** -- a single bash command that reads the head's dumped Ray
   port (``~/.sky/ray_port.json``) and TCP-connects to it with bash's
   ``/dev/tcp``. No Python startup on the pod at all. Polled every 0.2 s.
2. **Quorum check** -- the existing full alive-nodes query, run only once
   the GCS port accepts connections, until every node joined (usually 1-3
   queries instead of up to 90).

The module is stdlib-only and takes its probes as callables, so the state
machine is unit-testable without a cluster or the installed package. If
anything about the fast path fails, the caller falls back to the legacy
1 s poll loop, so behaviour is never worse than before.
"""

import logging
import time
from typing import Callable, Optional, Tuple

logger = logging.getLogger(__name__)

# Same 1.5-min maximum timeout as the legacy loop it replaces.
DEFAULT_TIMEOUT_SECONDS = 90.0
# Port-watch quantum: cheap probes, so observe readiness quickly.
PORT_POLL_INTERVAL_SECONDS = 0.2
# Quorum-check quantum: matches the legacy loop's 1 s sleep.
HEALTHY_POLL_INTERVAL_SECONDS = 1.0

# Where the pod entrypoint dumps the Ray ports (see
# sky/provision/instance_setup.py: DUMP_RAY_PORTS and
# sky/skylet/constants.py: SKY_REMOTE_RAY_PORT_FILE). The dump honours
# $SKY_RUNTIME_DIR and falls back to $HOME, so the probe does the same.
_RAY_PORT_FILE = '${SKY_RUNTIME_DIR:-$HOME}/.sky/ray_port.json'

# Default Ray GCS port (sky/skylet/constants.py: SKY_REMOTE_RAY_PORT).
# The caller passes the constant; this is only the last-resort fallback
# when the port file has not been written yet.
_DEFAULT_RAY_PORT = 6380


def gcs_port_probe_command(default_port: int = _DEFAULT_RAY_PORT) -> str:
    """Bash one-liner: exit 0 iff the head pod's Ray GCS port accepts.

    Reads the port the pod entrypoint dumped (``{"ray_port": 6380, ...}``)
    with sed -- no Python startup -- falls back to ``default_port`` when
    the file is absent (Ray has not started yet), then TCP-connects with
    bash's ``/dev/tcp`` bounded by ``timeout 1``. The worker wait in
    ``sky/templates/kubernetes-ray.yml.j2`` already uses the same
    ``/dev/tcp`` probe, so this is established practice in this codebase.
    """
    return (
        'RAY_PORT=$(sed -n \'s/.*"ray_port": *\\([0-9][0-9]*\\).*/\\1/p\' "'
        + _RAY_PORT_FILE + '" 2>/dev/null); '
        'RAY_PORT=${RAY_PORT:-' + str(default_port) + '}; '
        'timeout 1 bash -c ": < /dev/tcp/127.0.0.1/${RAY_PORT}" 2>/dev/null')


def wait_for_ray_cluster_ready(
        check_healthy: Callable[[], Tuple[int, bool, bool]],
        check_port_open: Callable[[], bool],
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        port_poll_interval: float = PORT_POLL_INTERVAL_SECONDS,
        healthy_poll_interval: float = HEALTHY_POLL_INTERVAL_SECONDS,
        default_ray_port: int = _DEFAULT_RAY_PORT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        log: Optional[logging.Logger] = None) -> Tuple[int, bool, bool]:
    """Wait for the Ray cluster to be ready, in two stages.

    Args:
        check_healthy: the full check -- ``(ray_port, healthy,
            head_ray_needs_restart)``, exactly as
            ``check_ray_port_and_cluster_healthy()`` returns it. Healthy
            means exactly the expected number of Ray nodes are alive.
        check_port_open: cheap check -- True when the head GCS port
            accepts a TCP connection (see :func:`gcs_port_probe_command`).
        timeout: overall deadline in seconds; matches the legacy loop.
        port_poll_interval: sleep between port probes.
        healthy_poll_interval: sleep between full health checks.
        default_ray_port: port reported if the wait times out before the
            port file was ever readable.
        sleep, clock: injectable for tests.
        log: logger for debug lines; defaults to this module's logger.

    Returns:
        ``(ray_port, ray_cluster_healthy, head_ray_needs_restart)`` with
        the same meaning as the legacy loop's variables, so the caller can
        use the result unchanged: on timeout it returns
        ``(default_ray_port, False, True)`` (or the last health check),
        which makes the caller (re)start Ray on the head and workers --
        exactly what the legacy loop's timeout path did.
    """
    log = log if log is not None else logger
    deadline = clock() + timeout

    # Stage 1: cheap port probes until the GCS accepts connections.
    port_open = False
    while clock() < deadline:
        if check_port_open():
            port_open = True
            break
        sleep(port_poll_interval)
    if not port_open:
        log.debug('Ray GCS port never opened within %.1fs; falling back to '
                  'starting Ray on the head node.', timeout)
        return (default_ray_port, False, True)

    # Stage 2: full alive-nodes query until every node joined.
    last: Tuple[int, bool, bool] = (default_ray_port, False, True)
    while clock() < deadline:
        last = check_healthy()
        if last[1]:
            log.debug('Ray cluster is ready. Skip head and worker node ray '
                      'cluster setup.')
            return last
        log.debug('Ray cluster is not ready yet, waiting for the async '
                  'setup to complete...')
        sleep(healthy_poll_interval)
    return last
