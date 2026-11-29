#!/usr/bin/env python3
"""Benchmark: time-to-all-ranks-running for a multi-node managed job on K8s.

Measures the metric the take-home grades: wall-clock time from
`sky jobs launch` to the slowest rank's first `run` output, with a stage
breakdown. Ground truth for "first output" is the timestamp embedded in the
echo itself (``date +%s.%N``), read from the pod logs with kubectl -- NOT
from `sky jobs queue` status, which lags the echo by up to the controller's
15 s status poll.

Usage (run from the repo root, on the laptop with a Kind cluster up):
    python3 bench/measure_launch.py --arm baseline --mode warm --trials 10
    python3 bench/measure_launch.py --arm baseline --mode cold --trials 1
    python3 bench/measure_launch.py --arm prototype --mode warm --trials 10
    python3 bench/measure_launch.py --recovery --arm baseline
    python3 bench/measure_launch.py --summary

Rules enforced by this script:
  * One trial = one fresh `sky jobs launch` of a fresh job cluster.
    The script waits for the previous trial's pods to disappear before the
    next trial starts.
  * Warm arm: the SkyPilot image must already be in Kind before the trial
    (e.g. `kind load docker-image <image>`). The script does NOT pre-pull;
    it records the image string it sees so a cold trial cannot hide as warm.
  * Missing values are written as empty fields, never invented.
  * Raw per-trial logs go to bench/logs/trial_<arm>_<mode>_<n>/ for audit.

Requires on PATH: sky, kubectl. The API server must be running in deploy
mode (`sky api start --deploy`) and the Kind cluster registered
(`sky local up`, `sky check k8s` reports enabled).
"""

import argparse
import csv
import json
import os
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH_DIR = os.path.join(REPO_ROOT, 'bench')
RESULTS_CSV = os.path.join(BENCH_DIR, 'results.csv')
RECOVERY_CSV = os.path.join(BENCH_DIR, 'recovery_results.csv')
JOB_YAML = os.path.join(BENCH_DIR, 'job.yaml')
RECOVERY_JOB_YAML = os.path.join(BENCH_DIR, 'job-recovery.yaml')
JOB_NAME = 'multinode-bench'
NUM_NODES = 4
CLUSTER_LABEL = 'skypilot-cluster-name'
# Managed-job clusters are named sky-<task>-<job_id> (see
# sky/jobs/utils.py: generate_managed_job_cluster_name).
CLUSTER_PREFIX = 'sky-multinode-bench-'

ECHO_RE = re.compile(
    r'\[rank (\d+)\] started at (\d+\.\d+) on (\S+)')
TICK_RE = re.compile(
    r'\[rank (\d+)\] tick (\d+) at (\d+\.\d+) on (\S+)')

RESULT_FIELDS = [
    'trial', 'arm', 'mode', 't0_epoch', 't_pending_end_epoch',
    't_starting_end_epoch', 't_head_running_epoch', 't_all_running_epoch',
    't_head_echo_epoch', 't_slowest_echo_epoch',
    'time_to_all_ranks_running_s', 'head_workers_running_gap_s',
    'head_to_slowest_echo_gap_s', 'notes'
]
RECOVERY_FIELDS = [
    'trial', 'arm', 't_all_ticking_epoch', 't_delete_epoch',
    't_old_pod_gone_epoch', 't_replacement_running_epoch',
    't_replacement_first_tick_epoch', 'recovery_to_re_tick_s', 'notes'
]


def run(cmd, timeout=60):
    """Run a CLI command; return (returncode, stdout, stderr)."""
    try:
        p = subprocess.run(cmd,
                           capture_output=True,
                           text=True,
                           timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -1, '', 'timeout'


def log_write(logdir, name, text):
    path = os.path.join(logdir, name)
    with open(path, 'a', encoding='utf-8') as f:
        f.write(text)
        if not text.endswith('\n'):
            f.write('\n')


def check_tools():
    for tool in ('sky', 'kubectl'):
        rc, _, _ = run(['which', tool])
        if rc != 0:
            print(f'ERROR: {tool!r} not found on PATH.', file=sys.stderr)
            sys.exit(2)


def sky_jobs_queue_raw():
    return run(['sky', 'jobs', 'queue'])


def parse_queue_status(raw):
    """Return (job_id, status) for the newest multinode-bench row, or (None, None).

    `sky jobs queue` prints one row per job; the job id is the first integer
    on the row. The newest job is the one with the largest id.
    """
    best = (None, None)
    for line in raw.splitlines():
        if JOB_NAME not in line:
            continue
        m = re.search(r'^\s*(\d+)\b.*?\b(PENDING|STARTING|RUNNING|RECOVERING|'
                      r'SUCCEEDED|FAILED|CANCELLED)\b', line)
        if m:
            job_id, status = int(m.group(1)), m.group(2)
            if best[0] is None or job_id > best[0]:
                best = (job_id, status)
    return best


def list_cluster_pods():
    """Return (cluster_name, [pod dicts]) for the newest matching cluster."""
    rc, out, _ = run([
        'kubectl', 'get', 'pods', '--all-namespaces', '-l', CLUSTER_LABEL,
        '-o', 'json'
    ])
    if rc != 0 or not out:
        return None, []
    try:
        items = json.loads(out).get('items', [])
    except json.JSONDecodeError:
        return None, []
    by_cluster = {}
    for pod in items:
        labels = pod.get('metadata', {}).get('labels', {})
        name = labels.get(CLUSTER_LABEL, '')
        if name.startswith(CLUSTER_PREFIX):
            by_cluster.setdefault(name, []).append(pod)
    if not by_cluster:
        return None, []
    # Newest cluster by earliest pod creation timestamp.
    def cluster_created(name):
        ts = [p['metadata']['creationTimestamp'] for p in by_cluster[name]]
        return min(ts)
    newest = max(by_cluster, key=cluster_created)
    return newest, by_cluster[newest]


def pod_container_started_at(pod):
    """startedAt of the first container, as epoch seconds, or None."""
    try:
        statuses = pod['status'].get('containerStatuses', [])
        started = statuses[0]['state'].get('running', {}).get('startedAt')
        if started:
            return datetime.fromisoformat(
                started.replace('Z', '+00:00')).timestamp()
    except (KeyError, IndexError, ValueError):
        pass
    return None


def pod_is_running(pod):
    return pod.get('status', {}).get('phase') == 'Running'


def pod_logs(pod_name, namespace):
    rc, out, _ = run(['kubectl', 'logs', pod_name, '-n', namespace],
                     timeout=30)
    return out if rc == 0 else ''


def parse_echoes(log_text):
    """Return {rank: first_echo_epoch} parsed from echo lines."""
    found = {}
    for m in ECHO_RE.finditer(log_text):
        rank, ts = int(m.group(1)), float(m.group(2))
        if rank not in found:
            found[rank] = ts
    return found


def parse_ticks(log_text):
    """Return {rank: first_tick_epoch} parsed from recovery-job tick lines."""
    found = {}
    for m in TICK_RE.finditer(log_text):
        rank, ts = int(m.group(1)), float(m.group(3))
        if rank not in found:
            found[rank] = ts
    return found


def wait_for_teardown(cluster_name, timeout=300):
    """Wait until no pods with the cluster label remain. Returns True/False."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, pods = list_cluster_pods()
        if not pods:
            return True
        time.sleep(2)
    return False


def record_env(logdir):
    """Best-effort environment snapshot for the trial log."""
    lines = []
    rc, out, _ = run(['git', 'rev-parse', 'HEAD'], timeout=30)
    lines.append(f"skypilot_commit={out.strip() if rc == 0 else 'unknown'}")
    rc, out, _ = run(['kind', 'version'], timeout=30)
    lines.append(f"kind={out.strip() if rc == 0 else 'not-installed'}")
    rc, out, _ = run(['kubectl', 'version', '--client', '-o', 'json'],
                     timeout=30)
    if rc == 0:
        try:
            lines.append('kubectl_client='
                         + json.loads(out)['clientVersion']['gitVersion'])
        except (KeyError, ValueError):
            pass
    log_write(logdir, 'environment.txt', '\n'.join(lines))


def run_trial(arm, mode, trial_no):
    """Run one trial. Returns the result row dict."""
    logdir = os.path.join(BENCH_DIR, 'logs',
                          f'trial_{arm}_{mode}_{trial_no}')
    os.makedirs(logdir, exist_ok=True)
    record_env(logdir)
    row = {f: '' for f in RESULT_FIELDS}
    row['trial'] = trial_no
    row['arm'] = arm
    row['mode'] = mode
    notes = []

    t0 = time.time()
    row['t0_epoch'] = f'{t0:.3f}'
    rc, out, err = run(['sky', 'jobs', 'launch', '--detach-run', JOB_YAML],
                       timeout=120)
    log_write(logdir, 'launch.out', out + err)
    if rc != 0:
        row['notes'] = f'LAUNCH FAILED rc={rc}: {(err or out)[:200]}'
        print(f'trial {trial_no}: LAUNCH FAILED rc={rc}')
        return row
    print(f'trial {trial_no}: launched at {t0:.1f}, polling...')

    t_pending_end = None
    t_running = None
    t_head_running = None
    t_all_running = None
    echoes = {}
    cluster_name = None
    deadline = t0 + 1200  # 20 min hard timeout per trial
    last_queue_poll = 0.0
    while time.time() < deadline:
        now = time.time()
        # Queue status (cheap-ish poll, every 2 s; each call spawns a fresh
        # sky process, ~1 s -- do not poll faster).
        if now - last_queue_poll >= 2:
            last_queue_poll = now
            _, qout, _ = sky_jobs_queue_raw()
            job_id, status = parse_queue_status(qout)
            if status is not None:
                if t_pending_end is None and status != 'PENDING':
                    t_pending_end = now
                if t_running is None and status == 'RUNNING':
                    t_running = now
                if status in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
                    notes.append(f'queue status {status} before all echoes')
        # Pods + logs (kubectl is fast; poll every 1 s).
        found_name, pods = list_cluster_pods()
        if found_name:
            cluster_name = found_name
            if t_head_running is None or t_all_running is None:
                running_started = []
                for pod in pods:
                    if pod_is_running(pod):
                        started = pod_container_started_at(pod)
                        if started:
                            running_started.append((pod, started))
                if running_started:
                    head_started = [
                        s for p, s in running_started
                        if '-head' in p['metadata']['name']
                    ]
                    if head_started and t_head_running is None:
                        t_head_running = head_started[0]
                    if (len(running_started) >= NUM_NODES
                            and t_all_running is None):
                        t_all_running = max(s for _, s in running_started)
            for pod in pods:
                name = pod['metadata']['name']
                ns = pod['metadata']['namespace']
                logs = pod_logs(name, ns)
                if logs:
                    for rank, ts in parse_echoes(logs).items():
                        if rank not in echoes:
                            echoes[rank] = ts
        if len(echoes) >= NUM_NODES:
            break
        time.sleep(1)

    if len(echoes) < NUM_NODES:
        notes.append(f'TIMEOUT: only {len(echoes)}/{NUM_NODES} ranks echoed')
        print(f'trial {trial_no}: TIMEOUT, {len(echoes)}/{NUM_NODES} echoed')
    else:
        print(f'trial {trial_no}: all {NUM_NODES} ranks echoed')

    if t_pending_end is not None:
        row['t_pending_end_epoch'] = f'{t_pending_end:.3f}'
    if t_running is not None:
        row['t_starting_end_epoch'] = f'{t_running:.3f}'
    if t_head_running is not None:
        row['t_head_running_epoch'] = f'{t_head_running:.3f}'
    if t_all_running is not None:
        row['t_all_running_epoch'] = f'{t_all_running:.3f}'
    if 0 in echoes:
        row['t_head_echo_epoch'] = f"{echoes[0]:.3f}"
    if echoes:
        slowest = max(echoes.values())
        row['t_slowest_echo_epoch'] = f'{slowest:.3f}'
        row['time_to_all_ranks_running_s'] = f'{slowest - t0:.3f}'
        if 0 in echoes:
            row['head_to_slowest_echo_gap_s'] = f'{slowest - echoes[0]:.3f}'
    if t_head_running is not None and t_all_running is not None:
        row['head_workers_running_gap_s'] = (
            f'{t_all_running - t_head_running:.3f}')
    # Image string actually used (cold-trial guard).
    if cluster_name:
        _, pods = list_cluster_pods()
        for pod in pods:
            try:
                image = pod['spec']['containers'][0]['image']
                notes.append(f'image={image}')
                break
            except (KeyError, IndexError):
                pass
    row['notes'] = '; '.join(notes)
    log_write(logdir, 'result.json', json.dumps(row, indent=2))

    # Teardown: managed jobs tear the cluster down after the job ends; wait
    # for the pods to disappear before the next trial.
    print(f'trial {trial_no}: waiting for teardown...', flush=True)
    if not wait_for_teardown(cluster_name):
        print(f'trial {trial_no}: WARNING: pods still present after 300 s; '
              'continuing anyway (next trial may be contaminated)',
              file=sys.stderr)
        row['notes'] += '; teardown-wait timed out'
    return row


def append_csv(path, fields, row):
    exists = os.path.exists(path)
    with open(path, 'a', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if not exists:
            w.writeheader()
        w.writerow({k: row.get(k, '') for k in fields})


def summarise(csv_path):
    """Print median/IQR/p95/min/max per arm+mode from results.csv."""
    if not os.path.exists(csv_path):
        print('no results.csv yet')
        return
    groups = {}
    with open(csv_path, encoding='utf-8') as f:
        for r in csv.DictReader(f):
            try:
                v = float(r['time_to_all_ranks_running_s'])
            except (KeyError, TypeError, ValueError):
                continue
            groups.setdefault((r['arm'], r['mode']), []).append(v)
    if not groups:
        print('no completed trials in results.csv')
        return
    print(f"{'arm':<12}{'mode':<8}{'n':>3}  {'median':>8}  {'IQR':>8}  "
          f"{'p95':>8}  {'min':>8}  {'max':>8}")
    for (arm, mode), vals in sorted(groups.items()):
        vals.sort()
        n = len(vals)
        med = statistics.median(vals)
        q1 = vals[n // 4]
        q3 = vals[(3 * n) // 4]
        p95 = vals[min(n - 1, int(0.95 * n))]
        print(f'{arm:<12}{mode:<8}{n:>3}  {med:8.2f}  {q3 - q1:8.2f}  '
              f'{p95:8.2f}  {vals[0]:8.2f}  {vals[-1]:8.2f}')
    arms = sorted({a for (a, m) in groups})
    if len(arms) == 2 and ('baseline', 'warm') in groups and (
            'prototype', 'warm') in groups:
        b = statistics.median(groups[('baseline', 'warm')])
        p = statistics.median(groups[('prototype', 'warm')])
        print(f'\nwarm median speedup: {b / p:.2f}x '
              f'(baseline {b:.1f}s vs prototype {p:.1f}s)')
        print('2x claim needs baseline p25 > prototype p75; check the '
              'distributions, not just the medians.')


def run_recovery_trial(arm, trial_no=1):
    """Bonus metric: delete one worker pod mid-run, time recovery."""
    logdir = os.path.join(BENCH_DIR, 'logs',
                          f'recovery_{arm}_{trial_no}')
    os.makedirs(logdir, exist_ok=True)
    row = {f: '' for f in RECOVERY_FIELDS}
    row['trial'] = trial_no
    row['arm'] = arm
    notes = []

    t0 = time.time()
    rc, out, err = run(['sky', 'jobs', 'launch', '--detach-run',
                        RECOVERY_JOB_YAML],
                       timeout=120)
    log_write(logdir, 'launch.out', out + err)
    if rc != 0:
        row['notes'] = f'LAUNCH FAILED rc={rc}'
        return row
    print('recovery trial: launched, waiting for all ranks to tick...')
    ticks = {}
    cluster_name = None
    deadline = t0 + 1200
    while time.time() < deadline:
        _, pods = list_cluster_pods()
        if pods:
            cluster_name = pods[0]['metadata']['labels'][CLUSTER_LABEL]
            for pod in pods:
                logs = pod_logs(pod['metadata']['name'],
                                pod['metadata']['namespace'])
                for rank, ts in parse_ticks(logs).items():
                    if rank not in ticks:
                        ticks[rank] = ts
        if len(ticks) >= NUM_NODES:
            break
        time.sleep(1)
    if len(ticks) < NUM_NODES:
        row['notes'] = f'TIMEOUT waiting for ticks ({len(ticks)}/4)'
        return row
    t_all_ticking = time.time()
    row['t_all_ticking_epoch'] = f'{t_all_ticking:.3f}'

    # Pick a worker pod (not the head) and delete it.
    _, pods = list_cluster_pods()
    workers = [p for p in pods if '-head' not in p['metadata']['name']]
    if not workers:
        row['notes'] = 'no worker pod found to delete'
        return row
    victim = workers[0]
    victim_name = victim['metadata']['name']
    victim_ns = victim['metadata']['namespace']
    # Which rank was on the victim? Rank is per-pod; find it from its ticks:
    # the victim's own log lines carry its rank.
    victim_logs = pod_logs(victim_name, victim_ns)
    victim_rank = None
    for m in TICK_RE.finditer(victim_logs):
        victim_rank = int(m.group(1))
        break
    t_del = time.time()
    rc, out, err = run([
        'kubectl', 'delete', 'pod', victim_name, '-n', victim_ns,
        '--grace-period=0'
    ], timeout=60)
    row['t_delete_epoch'] = f'{t_del:.3f}'
    log_write(logdir, 'delete.out', out + err)
    print(f'recovery trial: deleted worker pod {victim_name} '
          f'(rank {victim_rank}) at {t_del:.1f}')

    t_old_gone = None
    t_replacement_running = None
    t_re_tick = None
    deadline = t_del + 1200
    seen_names = {p['metadata']['name'] for p in pods}
    while time.time() < deadline:
        _, pods = list_cluster_pods()
        names = {p['metadata']['name'] for p in pods}
        if t_old_gone is None and victim_name not in names:
            t_old_gone = time.time()
        new_pods = [p for p in pods if p['metadata']['name'] not in seen_names]
        if new_pods and t_replacement_running is None:
            if all(pod_is_running(p) for p in new_pods):
                t_replacement_running = time.time()
        for pod in pods:
            logs = pod_logs(pod['metadata']['name'],
                            pod['metadata']['namespace'])
            for m in TICK_RE.finditer(logs):
                rank, ts = int(m.group(1)), float(m.group(3))
                # A tick from the victim's rank, timestamped after the
                # delete, from a pod that did not exist at delete time.
                if (rank == victim_rank and ts > t_del
                        and pod['metadata']['name'] not in seen_names):
                    t_re_tick = ts
                    break
            if t_re_tick is not None:
                break
        if t_re_tick is not None:
            break
        time.sleep(1)

    if t_old_gone is not None:
        row['t_old_pod_gone_epoch'] = f'{t_old_gone:.3f}'
    if t_replacement_running is not None:
        row['t_replacement_running_epoch'] = (
            f'{t_replacement_running:.3f}')
    if t_re_tick is not None:
        row['t_replacement_first_tick_epoch'] = f'{t_re_tick:.3f}'
        row['recovery_to_re_tick_s'] = f'{t_re_tick - t_del:.3f}'
        print(f'recovery trial: rank {victim_rank} ticking again '
              f'{t_re_tick - t_del:.1f}s after delete')
    else:
        notes.append('TIMEOUT: no re-tick from the victim rank')
        print('recovery trial: TIMEOUT waiting for re-tick')
    row['notes'] = '; '.join(notes)
    log_write(logdir, 'result.json', json.dumps(row, indent=2))
    wait_for_teardown(cluster_name)
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--arm', choices=['baseline', 'prototype'],
                    default='baseline')
    ap.add_argument('--mode', choices=['warm', 'cold'], default='warm')
    ap.add_argument('--trials', type=int, default=1)
    ap.add_argument('--recovery', action='store_true',
                    help='run the pod-delete recovery trial instead')
    ap.add_argument('--summary', action='store_true',
                    help='print summary stats from results.csv and exit')
    args = ap.parse_args()

    if args.summary:
        summarise(RESULTS_CSV)
        return

    check_tools()
    os.makedirs(os.path.join(BENCH_DIR, 'logs'), exist_ok=True)

    if args.recovery:
        row = run_recovery_trial(args.arm)
        append_csv(RECOVERY_CSV, RECOVERY_FIELDS, row)
        print(json.dumps(row, indent=2))
        return

    # Trial numbering continues across runs.
    start_no = 1
    if os.path.exists(RESULTS_CSV):
        with open(RESULTS_CSV, encoding='utf-8') as f:
            rows = [r for r in csv.DictReader(f) if r.get('trial')]
            if rows:
                try:
                    start_no = max(int(r['trial']) for r in rows) + 1
                except ValueError:
                    pass
    for i in range(args.trials):
        row = run_trial(args.arm, args.mode, start_no + i)
        append_csv(RESULTS_CSV, RESULT_FIELDS, row)
        print(f"trial {row['trial']}: "
              f"time_to_all_ranks_running="
              f"{row['time_to_all_ranks_running_s'] or 'MISSING'}s")
    summarise(RESULTS_CSV)


if __name__ == '__main__':
    main()
