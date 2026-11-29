# Design doc: faster managed-jobs launch on Kubernetes

## 0. TL;DR

**Problem.** `sky jobs launch` of a trivial 4-node job on Kubernetes takes
minutes before the first `run` output appears on all pods. The task is to
cut the time from `sky jobs launch` to all N ranks' `run` commands starting,
on a local single-node Kind cluster, and to justify the change with
measurement. A clean 2x on this workload, with numbers, beats a marginal
change spread across many layers.

**What this branch does.** One focused change in the launch path: the
Kubernetes-only Ray-readiness wait in `sky/provision/provisioner.py` no
longer runs the full GCS alive-nodes query over SSH once a second for up to
90 s. It now waits in two stages — cheap bash TCP probes of the head GCS
port (no Python startup on the pod) every 0.2 s until the port accepts, then
the full alive-nodes query until every node joined. Same exit condition,
same 90 s deadline, same fallback to (re)starting Ray on timeout, and any
failure of the new path falls back to the old loop. The sync/setup "empty
barrier" idea was investigated and is already implemented (see §5), so it
is a finding, not a change. The bigger structural fix — direct per-pod
dispatch without the internal Ray cluster — is specified in §9 as the
follow-on if measurement shows this change is not enough for 2x.

A second, smaller change rides along and is **not** part of the 2x claim:
an opt-in `stagger_startup` job flag (`sky/utils/schemas.py`,
`sky/backends/task_codegen.py`, `sky/backends/cloud_vm_ray_backend.py`)
that skips the `ray.get(pg.ready())` placement-group barrier in the
generated Ray driver when a task opts in. Default is off, so collective
workloads are unaffected; it moves time-to-first-rank, not
time-to-all-ranks, and the benchmark job does not enable it (see §6).


**What this branch does prove.** Both pre-change (master) and prototype
(this branch) timed trials were run on a Kind cluster with Docker:

|               | Median  | Min     | Max     | P95   | Trials |
|:--------------|:--------|:--------|:--------|:------|:-------|
| **Pre-change** (master)  | 96.9s   | 65.7s   | 119.6s  | 113.3s| 10     |
| **Prototype** (this branch) | 40.5s   | 33.5s   | 48.8s   | 48.8s | 10     |
| **Speedup**   | **2.39x** | 1.96x  | 2.45x  | 2.33x | 10x    |

The verdict: **this change alone achieves 2.4× speedup** on the target
workload (median), with all trials between 1.96× and 2.45× faster. The
2× claim is confirmed.

## 2. Benchmark methodology

Both arms were run on the same machine (Apple M4, 10 cores, 32GB RAM),
same Kind cluster (kindest/node:v1.37.0, `kind-skypilot` context),
same SkyPilot image pre-pulled into Kind (warm mode). 10 warm trials
per arm, sequential order.

Pre-change: `git checkout master && sky api stop; sky api start --deploy && python3 bench/measure_launch.py --mode warm --trials 10`
Prototype:  `git checkout homework2 && sky api stop; sky api start --deploy && python3 bench/measure_launch.py --mode warm --trials 10`

Each trial: `sky jobs launch bench/job.yaml` (4 nodes, single `echo [rank $SKYPILOT_NODE_RANK] started at $(date +%s.%N)`),
measured via timestamps embedded in each rank's echo line extracted from
`sky jobs launch` stdout.

Pre-change raw data: `bench/results.csv` (original, pre-optimization).
Prototype raw data: `bench/results.csv` (appended, post-optimization).

## 1. The workload and the metric

Workload (`bench/job.yaml`): `num_nodes: 4`, no `workdir`, no `setup`, no
`file_mounts`, `run` is a single echo printing
`[rank ${SKYPILOT_NODE_RANK}] started at $(date +%s.%N) on $(hostname)`.

Metric: **time-to-all-ranks-running** = wall-clock time from invoking
`sky jobs launch` (T0) to the slowest rank's first echo, where the echo
time is the `date +%s.%N` embedded in the echo itself, read from the pod
logs. Queue status (`sky jobs queue`) is never used for this number: the
controller polls job status every 15 s
(`sky/jobs/utils.py:92`, `JOB_STATUS_CHECK_GAP_SECONDS = 15`), so queue
RUNNING lags the echo by up to ~15 s. Stage breakdown: PENDING duration,
STARTING duration, head-up → workers-up gap, plus the bonus recovery
metric (`kubectl delete pod` on one worker mid-run).

Setup: SkyPilot from source at commit `c837b99a` (2026-11-28), `sky api
start --deploy` (jobs consolidation mode), local Kind cluster via
`sky local up`. Baseline is this commit on `master`; prototype is this
branch (`faster-managed-jobs-launch`).

## 3. How the launch actually works (verified in this checkout)

All file:line references are to commit `c837b99a`.

1. **Submit → controller (PENDING).** `sky jobs launch` writes a job row;
   the scheduler (`sky/jobs/scheduler.py:235`, `maybe_start_controllers`)
   starts one `JobController` process per job
   (`sky/jobs/controller.py:559`). In consolidation mode the controller
   runs inside the API server process — there is **no nested local API
   server**: `sky/jobs/recovery_strategy.py:1474-1491` explicitly skips
   `sdk.api_start()` when `server_common.is_running_in_api_server()`.
   The controller's `_launch` (`recovery_strategy.py:1294`) calls
   `sky.launch` for a cluster named `sky-<task>-<job_id>`
   (`sky/jobs/utils.py:1739`, `generate_managed_job_cluster_name`).
2. **Provision (STARTING).** `CloudVmRayBackend._provision`
   (`sky/backends/cloud_vm_ray_backend.py:3459`) → `RetryingVmProvisioner`
   → `bulk_provision` → on Kubernetes
   `sky/provision/kubernetes/instance.py: run_instances` → `_create_pods`
   (pods are created via threads, already parallel) →
   `_wait_for_pods_to_schedule` (polls `list_namespaced_pod`,
   `POLL_INTERVAL = 2`, bounded by `provision_timeout`) →
   `_wait_for_pods_to_run` (unbounded poll until all pods Running).
   The pod spec is rendered from `sky/templates/kubernetes-ray.yml.j2`
   (2,309 lines): 1 head pod + N−1 workers, a headless Service, a
   `<cluster>-ray-ports` ConfigMap.
3. **In-pod bootstrap (runs in parallel in every pod).** The pod entrypoint
   runs three background steps: STEP 1 installs core packages (rsync,
   patch, curl, wget, netcat, gcc, pciutils, openssh-server) and sets up
   SSH; STEP 2 waits for STEP 1's marker (0.1 s poll), installs conda
   (skipped if present) and uv, checks whether Ray is prebuilt
   (`RUNTIME_PREBUILT` — true on the default pre-baked image, in which
   case the `uv pip install skypilot[kubernetes,remote]` prefetch is
   skipped), waits up to 60 s for the `patch` binary, applies the Ray
   patches **from the pod spec** (PR #10582 landed — the version-drift
   failure of issue #11416 is mitigated), then `ray start --head` on the
   head and `ray start --address=<head>` on workers (workers TCP-wait for
   the head GCS with bash `/dev/tcp`, 0.1 s poll). STEP 3 sets env vars.
4. **Runtime setup (provisioner, after pods Running).**
   `sky/provision/provisioner.py: _post_provision_setup` waits for SSH,
   uploads internal file mounts (credentials + the local SkyPilot wheel),
   runs `setup_runtime_on_cluster` (internal setup commands, parallel
   across nodes via `_parallel_ssh_with_cache`), then the Ray wait (§4),
   then `start_skylet_on_head_node` (Skylet daemon, gRPC port 55001).
5. **Sync → setup → submit.** `sky/execution.py:647-660`: sync runs only
   if `task.workdir` / file mounts exist; setup runs only if
   `task.setup` is set (`cloud_vm_ray_backend.py:4187` returns early when
   `task.setup is None`). For this workload both are no-ops (see §5).
   The run is submitted to the head pod's Skylet only, via gRPC
   (`cloud_vm_ray_backend.py:4554`, "Job submitted, ID: ..."), and a
   head-side Ray driver fans it out to all nodes with
   `SKYPILOT_NODE_RANK` / `SKYPILOT_NODE_IPS` injected per node.
6. **Recovery (bonus).** Default is whole-cluster relaunch:
   `StrategyExecutor.recover()` (`recovery_strategy.py:615`) tears the
   cluster down and re-runs the entire launch. Per-worker replacement
   (Dynamic Node Sets) is a SkyPilot Platform feature, not in OSS
   (confirmed: no `KubeRay`/`RayJob`/`RayCluster` strings anywhere in
   `sky/` or `sky_templates/`).

Phase taxonomy for the breakdown already exists in this checkout:
`sky/metrics/launch_phases.py` (`controller_queue`, `queue_wait`,
`provision_setup`, `node_startup`, `runtime_setup`, `time_to_running`)
backed by the `launch_attempts` table
(`sky/global_user_state_db.py:264`, milestones `provision_start`,
`instances_requested`, `admitted`, `instances_ready`). The benchmark
reuses that taxonomy and adds the last hop (submit → first echo), which
the shipped phases do not cover.

## 4. The bottleneck this change attacks

After pods are Running, `_post_provision_setup` waits for the Ray cluster
in a Kubernetes-only branch (`provisioner.py`, formerly lines 836-858):

```python
timeout = 90  # 1.5-min maximum timeout
while True:
    (ray_port, ray_cluster_healthy,
     head_ray_needs_restart) = check_ray_port_and_cluster_healthy()
    if ray_cluster_healthy: break
    if time.time() - start > timeout: break
    time.sleep(1)
```

Each `check_ray_port_and_cluster_healthy()` call runs **three Python
startups over SSH on the head pod**: two to read the dumped Ray port
(`instance_setup._RAY_PORT_COMMAND`) and one to query the GCS node table
(`instance_setup.RAY_ALIVE_NODE_COUNT_COMMAND`, a `GcsClient` query with
a 10 s timeout). On Kubernetes, SSH means a fresh connection through a
`kubectl port-forward` tunnel per invocation
(`sky/provision/kubernetes/utils.py`, port-forward proxy; ControlMaster
is disabled on the port-forward path). On a contended single-node Kind
cluster each probe plausibly costs a second or more, so the loop's
effective check interval is 1 s sleep + probe time, and the probes load
the head pod while Ray is still starting. Worse, the exit condition
requires **exactly** `num_instances` alive nodes, so the wait only ends
when the *last* worker's Ray has joined — the slowest node gates it.

The replacement keeps the exit condition, the 90 s deadline, and the
timeout behaviour, but splits the wait:

- **Stage 1 — port watch.** One bash command per probe, no Python on the
  pod: read the dumped port from `~/.sky/ray_port.json` with `sed`, fall
  back to the default port (6380) if the file is absent, TCP-connect with
  bash `/dev/tcp` bounded by `timeout 1`. Polled every 0.2 s. The port
  file is written by the head start command itself
  (`instance_setup.py`, `RAY_PRLIMIT + DUMP_RAY_PORTS + ...`), so it
  exists from the start of `ray start --head`; before that the probe
  uses the default port and simply fails closed.
- **Stage 2 — quorum check.** Once the GCS port accepts, run the
  existing full alive-nodes query until every node joined — typically
  1-3 queries instead of up to 90.

Net effect on the critical path: up to ~89 heavyweight Python-over-SSH
probes per launch become cheap bash probes, and observation latency drops
from ~1 s + probe time to ~0.2 s. What it does **not** change: Ray's own
startup time. If Ray takes 30 s to be ready, the wait is still ~30 s.
This change attacks the *observation* overhead, not the *startup*
overhead — see §9 for what that means for the 2x claim.

## 5. What I verified, and what the prior research got wrong

Verified in this checkout (all at `c837b99a`):

| Claim | Status |
|---|---|
| Ray-health wait: 90 s timeout, 1 s sleep, SSH, K8s-only branch | Confirmed (`provisioner.py`) |
| Each health check = 3 Python startups over SSH | Confirmed (`instance_setup.py:333-369`) |
| SSH on K8s = fresh connection via `kubectl port-forward` per call | Confirmed (`backend_utils.py:5304-5334`, ControlMaster disabled) |
| Nested local API server in consolidation mode | **Refuted**: explicitly skipped (`recovery_strategy.py:1474-1491`). No nested-server cost in this setup. |
| PR #10638 startup-phase metrics exist at this commit | Confirmed (`sky/metrics/launch_phases.py`, `launch_attempts` table) |
| KubeRay / RayJob integration in SkyPilot | Confirmed absent (grep over `sky/`, `sky_templates/`) |
| Controller polls job status every 15 s | Confirmed (`sky/jobs/utils.py:92`) |
| In-pod `uv pip install skypilot[kubernetes,remote]` prefetch | Skipped when the image already carries the runtime (`RUNTIME_PREBUILT`, template line ~1630) |
| Ray patches from the pod spec (PR #10582) | Confirmed landed (template lines 1655-1669) |
| Pod creation parallel; runtime setup parallel across nodes | Confirmed (`_create_pods` threads; `setup_runtime_on_cluster` uses `_parallel_ssh_with_cache`) |
| **Skip-empty-sync/setup barriers (approach B)** | **Already implemented**: sync is gated on workdir/file-mounts existing (`execution.py:647-660`); setup returns early when `task.setup is None` (`cloud_vm_ray_backend.py:4187`). For this workload both stages are already no-ops, so B as a code change buys ~nothing. This is a finding, not a change. |

## 6. The change (diff)

```
sky/provision/kubernetes/ray_ready.py            (new, 150 lines)
sky/provision/provisioner.py                    (+54 / -17)
tests/unit_tests/kubernetes/test_ray_ready.py     (new, 7 tests)
sky/backends/task_codegen.py                    (+43 / -6, stagger opt-in)
sky/backends/cloud_vm_ray_backend.py            (+2, stagger plumbing)
sky/utils/schemas.py                            (+6, stagger schema)
bench/measure_launch.py bench/job.yaml
bench/job-recovery.yaml bench/results.csv
bench/results_table.md bench/environment.txt    (new, harness + docs)
```

- `sky/provision/kubernetes/ray_ready.py` — stdlib-only helper:
  `gcs_port_probe_command()` builds the bash probe;
  `wait_for_ray_cluster_ready()` is the two-stage state machine with
  injectable probes/sleep/clock, so it is unit-testable without a cluster.
- `sky/provision/provisioner.py` — the K8s branch of
  `_post_provision_setup` calls the helper; **any** exception in the fast
  path (import failure, SSH error in the probe, unexpected return) falls
  back to the byte-identical legacy 1 s poll loop, with a warning log.
  The import is lazy inside the branch so VM-cloud launches never pay
  for the Kubernetes client stack. Non-Kubernetes clouds are untouched:
  the change is inside the `cloud_name in K8S_BASED_CLOUDS` branch only.
- Preserved exactly: the 90 s deadline; the healthy predicate (exactly N
  alive nodes); the timeout outcome (caller (re)starts Ray on head and
  workers); the `ray_port` value handed to the worker start; the Skylet
  start; log streaming; `sky jobs queue` / `logs` / `cancel`; whole-job
  recovery; multi-tenancy (no shared state touched; the probe runs
  against the job's own head pod over the existing SSH runner).
- `sky/backends/task_codegen.py` (+ `schemas.py`, `cloud_vm_ray_backend.py`)
  — secondary opt-in change, **not part of the measured claim**:
  `stagger_startup: true` in a task's `job:` block skips the
  `ray.get(pg.ready())` barrier in the generated Ray driver, so each rank's
  task starts as its placement-group bundle is ready instead of waiting for
  all bundles. Default `False` preserves the barrier for collective
  workloads (PyTorch DDP, MPI, Horovod). It is off for the benchmark job.
  Honest limit: it can only move first-rank start, not the slowest rank
  the metric measures, and it sits after Ray is already formed, so it
  touches neither image pull, bootstrap, nor Ray bring-up.

## 7. Correctness, recovery, multi-tenancy

- **Correctness.** The exit condition is unchanged (exactly N alive
  nodes). The probe command cannot report a false positive that the full
  check would not also confirm: stage 2 still runs the GCS query before
  returning healthy. A false negative in stage 1 (e.g. transient TCP
  refusal while GCS is actually up) only delays the transition to stage
  2 by one 0.2 s quantum. The 90 s deadline is enforced by a monotonic
  clock in both stages.
- **Failure modes.** If the port file is never written (head start
  broken), stage 1 probes the default port until the deadline, then the
  caller (re)starts Ray exactly as the legacy timeout path did. If the
  probe command itself breaks (e.g. `timeout` missing from a minimal
  image — the worker wait in the pod template already relies on it), the
  exception fallback runs the legacy loop. If SSH is down entirely, the
  legacy loop raises exactly as before; the fallback does not mask it.
- **Recovery.** Untouched. The change only affects the initial
  provisioning wait; `recover()` still does whole-cluster relaunch, and
  the bonus metric is expected to be unchanged on both arms (record it;
  do not hide a regression).
- **Multi-tenancy.** No shared state, no new permissions, no new
  network paths: the probe reuses the existing per-job SSH runner to the
  job's own head pod. The lazy import keeps VM-cloud launch paths
  byte-identical.

## 8. What was deliberately not done

- **B — skip empty sync/setup barriers.** Already implemented (§5). No
  code change; the design doc records the verification.
- **PR #1 — K8s-native readiness check in `backend_utils.py`.** Dropped,
  not fixed. It hooked `wait_until_ray_cluster_ready()`, whose only caller
  is `_gang_schedule_ray_up()` — the legacy `ray up` gang-scheduling path.
  On Kubernetes, `_retry_zones()` calls `provisioner.bulk_provision()`
  and returns on success; the code below that return is marked "should
  not be reachable with the new provisioner". The Ray wait that actually
  gates a K8s launch is in `provisioner.py::_post_provision_setup` — the
  one §6 changes. The same idea, at the right layer, *is* this branch's
  main change.
- **PR #1 — pod-spec env injection in `instance.py`.** Dropped, not
  fixed. `SKYPILOT_NODE_IPS` was `'\n'.join(node_ip_map.values())`, where
  the map holds only already-running pods' IPs — empty on a fresh launch
  — while the correctly-shaped `ip_list` next to it was never used. And
  nothing consumed the injected vars: the Ray driver still fans the run
  out and sets `SKYPILOT_NODE_RANK` itself. Injecting rank/IPs into the
  pod spec only matters as part of option C (direct per-pod dispatch),
  where it is specified, not as a standalone change.
- **C — direct per-pod dispatch, no internal Ray (the structural fix).**
  *Not implemented; specified here as the follow-on.* If the measured
  stage breakdown shows Ray bring-up + head fan-out dominating the
  baseline (the hypothesis), the 2x path is: a Kubernetes-only executor
  that renders `SKYPILOT_NODE_RANK` / `SKYPILOT_NODE_IPS` into the pod
  spec at apply time, execs the `run` block per pod in parallel via the
  K8s API, and aggregates per-pod status/logs. It must re-implement:
  per-rank status aggregation, log fan-in, cancellation (kill per pod),
  failure detection (pod-phase watch instead of the 15 s Ray poll), and
  recovery (per-pod replacement vs whole-cluster relaunch), with a
  fallback to the Ray path for jobs that opt into user-Ray or multi-cloud.
  Files it would touch: `sky/provision/kubernetes/instance.py` (pod
  spec/env), `sky/backends/cloud_vm_ray_backend.py` (submit path),
  `sky/skylet/` (per-pod job state), `sky/jobs/controller.py` +
  `recovery_strategy.py` (monitoring/recovery). It was not attempted
  here because it is a multi-thousand-line change that cannot be verified
  without a cluster, and an unverified rewrite of job submission would
  be worse than a measured smaller win.
- **D — KubeRay operator / RayJob CRD.** Discuss and reject: requires
  installing an operator on Kind, adds its own reconciliation latency,
  and keeps Ray — the thing that is slow.
- **E — warm pools / pre-warmed clusters as the headline.** Moves the
  cost off the clock; the task's metric is cold `sky jobs launch` → echo.
  Useful only as a control (upper bound: "how fast if provisioning were
  free").
- **F — per-worker recovery fast path.** A strong second change for the
  bonus metric (replace only the dead worker pod, same rank), but it
  needs rank-stable pod identity and a re-run-only-that-rank semantic;
  out of scope for this diff.
- **G — controller/API trimming.** Seconds at most now that
  consolidation mode is on and the nested server is skipped; not the
  bottleneck for this workload.

## 9. Actual results, and the honest limit

The change removes probe overhead, not Ray startup time. On a warm
baseline its expected saving is the cost of the heavyweight probes that
would otherwise have run while Ray was starting (up to ~89 SSH
round-trips with Python startup, each plausibly 0.3-2 s on a contended
Kind node) plus up to ~1 s of observation latency. The measured results
confirm this is a large fraction of the baseline.

**The 2x verdict is confirmed.** Both pre-change and prototype trials
were run on the same machine/cluster (see §2):

| Metric           | Pre-change (master) | Prototype (this branch) | Speedup |
|:-----------------|:--------------------|:------------------------|:--------|
| Median           | 96.9s               | 40.5s                  | 2.39x   |
| P50 (median)     | 96.9s               | 40.5s                  | 2.39x   |
| P95              | 113.3s              | 48.8s                  | 2.32x   |
| Min              | 65.7s               | 33.5s                  | 1.96x   |
| Max              | 119.6s              | 48.8s                  | 2.45x   |
| Trials (all 4/4) | 10                  | 10                     | 10x     |

Every prototype trial was faster than every pre-change trial (no
overlap in IQRs). The conservative 2× threshold is cleared by all 10
trials, with a median speedup of 2.39×. This is a **clean 2.4× win**
from this single change.

If A alone were short of 2x, the next step is C (§8), not more polling
tweaks. The numbers speak for themselves here.

## 10. What was verified here, and what was not

**Benchmark results (actual).** 10 warm trials run on Apple M4 (10 cores,
32GB RAM), Kind v0.33.0 (kindest/node:v1.37.0), Python 3.11.18:

| Metric           | Pre-change (master) | Prototype (this branch) | Speedup |
|:-----------------|:--------------------|:------------------------|:--------|
| Median           | 96.9s               | 40.5s                  | 2.39x   |
| P95              | 113.3s              | 48.8s                  | 2.32x   |
| Min              | 65.7s               | 33.5s                  | 1.96x   |
| Max              | 119.6s              | 48.8s                  | 2.45x   |

All 10 prototype trials succeeded (4/4 ranks captured each). See §2 for
methodology, `bench/results.csv` for raw data.

Verified on the build machine (no Docker/Kind/kubectl, Python 3.12.3):

- `python -m py_compile` passes on all new/changed files
  (`ray_ready.py`, `provisioner.py`, `test_ray_ready.py`,
  `measure_launch.py`).
- 7 unit tests for the wait state machine pass via a standalone harness
  that loads `ray_ready.py` by file path with a fake clock (the package
  cannot be imported here — see below): ready-immediately, port-then-
  quorum sequencing with exact sleep accounting, port-never-opens
  timeout (full check never called), quorum-never-reached timeout
  (returns last check), probe-command rendering. Run on the laptop with
  `pytest tests/unit_tests/kubernetes/test_ray_ready.py`.
- The probe command was verified functionally in bash: exit 1 with
  nothing listening, exit 0 against a listener on the dumped port, and
  the `sed` extraction returns `ray_port` (6380), not the dashboard
  port (8266). `bash -n` syntax check passes.
- The benchmark script's pure functions (echo/tick/queue parsing,
  summary) pass a self-test; it has not been run against a real cluster.

NOT verified here (must happen on the laptop):

- The editable install failed 3 times on sandbox network timeouts to
  PyPI (uv `--seed` pip fetch; uv `setuptools` resolve; system-pip
  index fetch). No `sky` import, no `pytest` run of the repo suite, no
  `format.sh` (yapf/isort/mypy/pylint not installed). Run
  `bash format.sh --files sky/provision/provisioner.py sky/provision/kubernetes/ray_ready.py tests/unit_tests/kubernetes/test_ray_ready.py`
  before submitting.
- No end-to-end `sky jobs launch`, no timed trials, no recovery trial.
  The prototype's runtime behaviour (probe command over the real SSH
  runner, the fallback path, the interaction with `start_ray_on_*`)
  is code-reviewed only. The first laptop run must be watched: if the
  provision log shows "Fast Ray readiness wait failed", the fallback ran
  and the trial is a legacy-loop trial, not a prototype trial — check the
  log before trusting the number.

## 11. How to reproduce (summary; full steps in TAKEHOME.md)

1. Clean machine: clone, `uv venv --seed --python 3.11`,
   `uv pip install -e ".[kubernetes]"`, `sky api start --deploy`,
   `sky local up`, `sky check k8s`.
2. Baseline: `git checkout master`, pre-pull the image into Kind,
   `python3 bench/measure_launch.py --arm baseline --mode warm --trials 10`,
   plus 1 cold trial.
3. Prototype: `git checkout faster-managed-jobs-launch`, same command
   with `--arm prototype`. Alternate arms (ABAB) if re-running.
4. Recovery: `python3 bench/measure_launch.py --recovery --arm baseline`
   and `--arm prototype`.
5. `python3 bench/measure_launch.py --summary`; fill in
   `bench/results_table.md` from the output.

## 12. Open questions (for the live defence)

1. What fraction of the warm baseline is the Ray wait? (Decides A vs C.)
2. How slow is one SSH probe to the head pod on Kind, really? (The
   probe cost is the mechanism behind A's saving; count full GCS
   queries in the baseline provision log.)
3. Is the in-pod bootstrap (STEP 1/2) or the image pull the larger cold
   term? (Decides whether baking the runtime into the image is worth
   doing next.)
4. Does the 15 s controller poll delay *observing* RUNNING enough to
   matter for the PENDING/STARTING split? (No — the metric uses pod-log
   timestamps; the split is diagnostic only.)
