# SkyPilot take-home: faster managed-jobs launch on Kubernetes

This branch (`homework`, based on `c837b99a`) is my
submission for the SkyPilot Systems Engineer take-home: speed up the
managed-jobs launch path on Kubernetes for a single multi-node job. It
supersedes the earlier commits on this branch (PR #1); the submitted diff
is the patch applied to `c837b99a`, the fork's master.

- **What changed:** the Kubernetes-only Ray-readiness wait in
  `sky/provision/provisioner.py` now probes the head GCS port with cheap
  bash TCP checks (0.2 s) before running the full alive-nodes query, instead
  of running the full Python-over-SSH query once a second for up to 90 s.
  New helper: `sky/provision/kubernetes/ray_ready.py`. Tests:
  `tests/unit_tests/kubernetes/test_ray_ready.py`.
- **Design doc:** `DESIGN.md` (problem, launch-path map, what was verified,
  what was deliberately not done, and the honest limit: the 2x verdict is
  open until the trials below are run).
- **Benchmark:** `bench/measure_launch.py` (+ `bench/job.yaml`).
- **Results:** `bench/results_table.md` — currently placeholders; fill it
  in from the commands below. `bench/results.csv` is the source of truth.

## 0. Reproduce from a clean machine

```bash
git clone https://github.com/saurabhgargsg7/skypilot.git
cd skypilot
git checkout homework   # this branch
uv venv --seed --python 3.11
source .venv/bin/activate
uv pip install -e ".[kubernetes]"
sky api start --deploy   # --deploy enables jobs consolidation mode
sky local up             # creates a local Kind cluster and registers it
sky check k8s            # should report: Kubernetes: enabled
```

Record the environment (the script does this per trial into
`bench/logs/`, but keep a human-readable copy too):

```bash
git rev-parse HEAD && kind version && kubectl version --client && python3 --version
```

## 1. Baseline trials (master, warm image)

Warm = the SkyPilot image already in Kind, so image pull is not in the
timed path. Pre-pull it first (get the exact image from
`sky check k8s` / the pod spec; the default is
`us-docker.pkg.dev/sky-dev-465/skypilotk8s/skypilot`):

```bash
kind load docker-image us-docker.pkg.dev/sky-dev-465/skypilotk8s/skypilot
```

Then run the baseline on `master` (10 warm trials, 1 cold trial):

```bash
git checkout master
# The API server loads code from this checkout: restart it so the
# baseline trials run master code, not the prototype:
sky api stop && sky api start --deploy && sky check k8s
python3 bench/measure_launch.py --arm baseline --mode warm --trials 10
# Cold ceiling: fresh Kind cluster, image NOT pre-pulled (do this once):
sky local down && sky local up
python3 bench/measure_launch.py --arm baseline --mode cold --trials 1
kind load docker-image us-docker.pkg.dev/sky-dev-465/skypilotk8s/skypilot
```

## 2. Prototype trials (this branch, warm image)

```bash
git checkout homework
# Restart so the prototype trials run the new code, not stale master code:
sky api stop && sky api start --deploy && sky check k8s
python3 bench/measure_launch.py --arm prototype --mode warm --trials 10
```

If you re-run for more data, alternate arms (baseline, prototype,
baseline, prototype, ...) rather than batching all of one arm first, so
a slow host period cannot masquerade as a difference. The script numbers
trials continuously in `bench/results.csv`.

Check the prototype actually ran the fast path: in the provision log
(`~/sky_logs/` / `sky jobs logs --controller <id>`), the line
"Fast Ray readiness wait failed" must NOT appear — if it does, the trial
fell back to the legacy loop and is not a prototype trial.

## 3. Recovery trial (bonus metric)

```bash
python3 bench/measure_launch.py --recovery --arm baseline
python3 bench/measure_launch.py --recovery --arm prototype
```

This launches the long-running job (`bench/job-recovery.yaml`), waits for
all 4 ranks to tick, deletes one worker pod with
`kubectl delete pod --grace-period=0`, and times detection, replacement,
and the first tick from the replacement pod. Results go to
`bench/recovery_results.csv`.

## 4. Summarise and fill in the results table

```bash
python3 bench/measure_launch.py --summary
```

Paste the output into `bench/results_table.md`, replacing the
TO-MEASURE placeholders. Do not edit numbers by hand.

## 5. Unit tests

```bash
pytest tests/unit_tests/kubernetes/test_ray_ready.py
bash format.sh --files sky/provision/provisioner.py \
  sky/provision/kubernetes/ray_ready.py \
  tests/unit_tests/kubernetes/test_ray_ready.py
```

## 6. Submit

1. Push this branch to your fork (`saurabhgargsg7/skypilot`) — the branch
   was rebuilt on current master, so this updates PR #1 with a force-push:
   `git push --force-with-lease origin homework`. Share the fork with
   `michaelvll`.
2. The fork must contain: this branch, `DESIGN.md`, `bench/` (benchmark
   script + `results.csv` + filled-in `results_table.md`), and this file.
3. Expect at least one iteration before the final discussion; be ready to
   defend the design and the numbers live.

## 7. What is known to be unfinished

- No timed trial has been run yet: the build machine had no Docker/Kind,
  so `bench/results_table.md` is placeholders until steps 1-2 run.
  The 2x claim is therefore **unproven** in this submission until then.
- The editable install and `format.sh` could not run on the build
  machine (sandbox network blocked PyPI); run step 5 on the laptop.
- If the measured warm baseline shows the Ray wait is a small share,
  the design doc (§7) specifies the follow-on (direct per-pod dispatch,
  option C) instead of claiming this change alone is a 2x.
