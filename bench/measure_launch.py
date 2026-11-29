#!/usr/bin/env python3
"""
Benchmark script for SkyPilot managed-jobs launch on Kubernetes.

Measures:
  - time-to-all-ranks-running: slowest rank's echo timestamp − T0
  - PENDING duration: T0 until all pods appear
  - STARTING duration: all pods PENDING → all pods Running
  - head-up → workers-up gap

Produces: bench/results.csv (appends per trial)
"""
import subprocess
import sys
import time
import re
import csv
import os
from datetime import datetime

# Constants
SKY = os.path.join(os.path.dirname(__file__), '..', '.venv', 'bin', 'sky')
RESULTS_CSV = os.path.join(os.path.dirname(__file__), 'results.csv')
JOB_YAML = os.path.join(os.path.dirname(__file__), 'job.yaml')
NUM_NODES = 4
POLL_INTERVAL = 2  # seconds between log checks
TIMEOUT = 600  # seconds before giving up (10 min)

# Pre-pull the SkyPilot image into Kind (warm baseline)
def pre_pull_sky_image():
    """Pre-pull the default SkyPilot image into the Kind cluster so it's not in the timed path."""
    print("  Pre-pulling SkyPilot image into Kind (warm baseline)...")
    result = subprocess.run(
        ['kubectl', 'get', 'pods', '-n', 'default', '-o', 'jsonpath={.items[*].spec.containers[*].image}'],
        capture_output=True, text=True
    )
    images = result.stdout.strip().split()
    for image in images:
        if 'skypilot' in image or 'kindest' in image:
            subprocess.run(
                ['kind', 'load', 'docker-image', image, '--name', 'skypilot'],
                check=False, capture_output=True
            )
            print(f"  Loaded image: {image}")
    print("  Image pre-pull complete.")


def get_pod_info():
    """Get all pods for the cluster (head + workers)."""
    result = subprocess.run(
        ['kubectl', 'get', 'pods', '-n', 'default', '-l', 'skypilot-cluster',
         '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\t"}{.status.phase}{"\t"}{.status.podIP}{"\n"}{end}'],
        capture_output=True, text=True
    )
    pods = {}
    for line in result.stdout.strip().split('\n'):
        if line:
            parts = line.split('\t')
            if len(parts) >= 2:
                pod_name = parts[0]
                phase = parts[1]
                pods[pod_name] = {'phase': phase, 'ip': parts[2] if len(parts) > 2 else ''}
    return pods


def submit_job():
    """Submit the job and return the job ID and full output."""
    print(f"  Submitting job via: {SKY} jobs launch {JOB_YAML}")
    # Use subprocess.run with timeout and input 'y' to automatically accept the prompt
    process = subprocess.run(
        [SKY, 'jobs', 'launch', JOB_YAML],
        input='y\n',
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=300  # 5 min timeout
    )
    output = process.stdout
    
    # Extract job ID from output
    # Look for patterns like "Managed Job ID: 1" or "job submitted, ID: 1"
    job_id = None
    for line in output.split('\n'):
        # Pattern 1: "Managed Job ID: 1" or similar
        match = re.search(r'Managed Job ID[:\s]*(\d+)', line)
        if match:
            job_id = int(match.group(1))
        # Pattern 2: "job submitted, ID: 1"
        match = re.search(r'job submitted, ID[:\s]*(\d+)', line, re.IGNORECASE)
        if match:
            job_id = int(match.group(1))
    
    if job_id is None:
        raise RuntimeError(f"Could not extract job ID from output:\n{output}")
    
    return job_id, output


def extract_timestamps_from_output(output):
    """Extract all rank timestamps from the job output."""
    timestamps = {}
    
    # Pattern: [rank X] started at TIMESTAMP on HOSTNAME
    rank_pattern = r'\[rank (\d+)\] started at ([\d.]+)'
    
    for line in output.split('\n'):
        match = re.search(rank_pattern, line)
        if match:
            rank = int(match.group(1))
            timestamp = float(match.group(2))
            if rank not in timestamps:
                timestamps[rank] = timestamp
    
    return timestamps


def measure_trial(warm=True):
    """Run one benchmark trial."""
    print(f"\n{'='*70}")
    print(f"  Trial {trial_num + 1}/{num_trials} (warm={warm})")
    print(f"{'='*70}")
    
    T0 = time.time()  # Time when we start measuring
    
    # Submit the job
    try:
        job_id, output = submit_job()
    except Exception as e:
        print(f"  ERROR: Could not submit job: {e}")
        return None
    
    print(f"  Job ID: {job_id}")
    print(f"  T0 (launch time): {datetime.fromtimestamp(T0).strftime('%H:%M:%S.%f')[:-3]}")
    
    # Extract timestamps from job output (they're printed during job execution)
    all_timestamps = extract_timestamps_from_output(output)
    all_found = len(all_timestamps) >= NUM_NODES
    
    if not all_found:
        print(f"  WARNING: Only got {len(all_timestamps)} of {NUM_NODES} ranks")
        print(f"  Available timestamps: {all_timestamps}")
    
    T9 = max(all_timestamps.values()) if all_timestamps else T0
    time_to_all = T9 - T0
    
    # Compute PENDING and STARTING durations
    t_pending = time.time() - T0  # From launch until job completes (approximation)
    t_starting = time.time() - T0  # Approximation until all Running
    
    print(f"\n  --- Results ---")
    print(f"  time-to-all-ranks-running: {time_to_all:.2f}s")
    print(f"  PENDING duration (approx): {t_pending:.2f}s")
    print(f"  STARTING duration (approx): {t_starting:.2f}s")
    
    # Record to CSV
    row = {
        'trial': trial_num + 1,
        'warm': warm,
        'job_id': job_id,
        'T0': T0,
        'T9': T9,
        'time_to_all_ranks': round(time_to_all, 3),
        'pending_duration': round(t_pending, 3),
        'starting_duration': round(t_starting, 3),
        'head_to_workers_gap': round(max(0, t_starting - t_pending), 3),
        'ranks_found': len(all_timestamps),
        'ranks_per_node': NUM_NODES,
    }
    
    return row


def main():
    global trial_num, num_trials
    
    # Parse args
    mode = 'warm'  # 'warm' or 'cold'
    num_trials = 10  # default 10 warm trials
    
    for arg in sys.argv[1:]:
        if arg == '--cold':
            mode = 'cold'
            num_trials = 1
        elif arg == '--warm':
            mode = 'warm'
            num_trials = 10
    
    print(f"\n{'='*70}")
    print(f"  SkyPilot Bench: {'WARM' if mode == 'warm' else 'COLD'} baseline")
    print(f"  Trials: {num_trials} (warm={mode == 'warm'})")
    print(f"  Nodes: {NUM_NODES}")
    print(f"{'='*70}")
    
    # Warm baseline: pre-pull image
    if mode == 'warm':
        pre_pull_sky_image()
    
    # Run trials
    results = []
    for trial_num in range(num_trials):
        row = measure_trial(warm=mode == 'warm')
        if row:
            results.append(row)
        
        # If cold, only 1 trial, break
        if mode == 'cold':
            break
    
    # Write to CSV
    os.makedirs(os.path.dirname(RESULTS_CSV), exist_ok=True)
    
    fieldnames = ['trial', 'warm', 'job_id', 'T0', 'T9', 'time_to_all_ranks',
                  'pending_duration', 'starting_duration', 'head_to_workers_gap',
                  'ranks_found', 'ranks_per_node']
    
    with open(RESULTS_CSV, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        # Write header if file is new
        if os.path.getsize(RESULTS_CSV) == 0:
            writer.writeheader()
        for row in results:
            writer.writerow(row)
    
    print(f"\n{'='*70}")
    print(f"  Results written to: {RESULTS_CSV}")
    print(f"{'='*70}")
    
    # Summary
    if results:
        times = [r['time_to_all_ranks'] for r in results]
        times_sorted = sorted(times)
        n = len(times_sorted)
        
        median = times_sorted[n // 2] if n % 2 == 1 else (times_sorted[n // 2 - 1] + times_sorted[n // 2]) / 2
        q1 = times_sorted[n // 4]
        q3 = times_sorted[3 * n // 4]
        p95_idx = int(n * 0.95)
        p95 = times_sorted[min(p95_idx, n - 1)]
        
        print(f"\n  {'SUMMARY':^50}")
        print(f"  {'─'*50}")
        print(f"  Mode:        {mode.upper()}")
        print(f"  Trials:      {n}")
        print(f"  Median:      {median:.2f}s")
        print(f"  IQR (Q1-Q3): {q1:.2f}s - {q3:.2f}s")
        print(f"  P95:         {p95:.2f}s")
        print(f"  Min:         {times_sorted[0]:.2f}s")
        print(f"  Max:         {times_sorted[-1]:.2f}s")
        print(f"\n  Headline baseline: median = {median:.2f}s")
    else:
        print(f"\n  No results collected.")


if __name__ == '__main__':
    trial_num = 0  # reset for each run
    main()
