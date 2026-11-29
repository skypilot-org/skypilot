# Results table — TO MEASURE on the laptop

> **Status: no numbers yet.** No trial has been run: this machine has no
> Docker/Kind, so `bench/measure_launch.py` could not be executed here.
> Every value below is a placeholder. Fill it in by running the commands in
> TAKEHOME.md, then paste the output of
> `python3 bench/measure_launch.py --summary` into the tables. Do not edit
> numbers by hand; the CSV is the source of truth.

## Headline: time-to-all-ranks-running (warm image, `num_nodes: 4`)

| Arm | n | Median | IQR | p95 | Min | Max |
|-----|---|--------|-----|-----|-----|-----|
| Baseline (master @ `c837b99a`) | TO-MEASURE | TO-MEASURE | TO-MEASURE | TO-MEASURE | TO-MEASURE | TO-MEASURE |
| Prototype (this branch) | TO-MEASURE | TO-MEASURE | TO-MEASURE | TO-MEASURE | TO-MEASURE | TO-MEASURE |
| **Speedup (baseline median / prototype median)** | | **TO-MEASURE** | | | | |

2x claim rule (from the measurement protocol): the distributions must be
separated — baseline p25 > prototype p75 — not just the medians.

## Cold trial (fresh Kind cluster, image not pre-pulled; ceiling, not headline)

| Arm | time-to-all-ranks-running |
|-----|---------------------------|
| Baseline | TO-MEASURE (1 trial) |
| Prototype | TO-MEASURE (1 trial) |

## Stage breakdown (medians, warm arm; must sum to the headline number)

| Stage | Baseline | Prototype | Notes |
|-------|----------|-----------|-------|
| PENDING (T0 → first non-PENDING) | TO-MEASURE | TO-MEASURE | controller_queue |
| STARTING → provision (→ all pods Running) | TO-MEASURE | TO-MEASURE | node_startup; split into pod-schedule / image-pull / Ray-join / runtime-setup where the logs allow |
| Ray readiness wait (inside provision) | TO-MEASURE | TO-MEASURE | the stage this prototype changes; count full GCS probes from the provision log |
| sync + setup | TO-MEASURE | TO-MEASURE | expected ~0 for this workload (no workdir, no setup) — see DESIGN.md |
| submit → slowest echo | TO-MEASURE | TO-MEASURE | head Skylet submit + Ray driver fan-out |
| Head-up → workers-up gap | TO-MEASURE | TO-MEASURE | max worker Running − head Running |
| Head echo → slowest echo gap | TO-MEASURE | TO-MEASURE | slowest rank echo − rank 0 echo |

## Bonus: recovery from `kubectl delete pod` on one worker mid-run

| Arm | Detect (delete → pod gone) | Replacement Running | Re-tick (delete → rank ticks again) |
|-----|----------------------------|---------------------|--------------------------------------|
| Baseline | TO-MEASURE | TO-MEASURE | TO-MEASURE |
| Prototype | TO-MEASURE | TO-MEASURE | TO-MEASURE |

Expectation (from the code): whole-cluster relaunch on both arms — the
prototype does not change recovery. If the numbers differ, say so; do not
hide a regression.
