# AIOS — Intelligent System Pressure Data Collection Framework

A Linux framework that **generates real CPU, memory and disk-I/O contention**,
**measures the kernel's actual response** (PSI, `/proc`, `/sys`, cgroup v2), and
writes **labelled, losslessly stored time-series datasets** for training models
that detect, classify and predict resource pressure.

Scope: data collection only. Model training and the intelligent OS are out of scope.

> **Ground truth = measured PSI.** The requested level is a controller target and is
> stored separately (`target_*`). If the controller asks for *High* and the kernel
> reports *Little*, the label is *Little*, and the episode is reported as not achieved.

---

## Easiest way to run (Windows + WSL)

1. Double-click **`START_AIOS.bat`**.
2. Choose the type: CPU / Memory / Disk I/O / Mixed / Idle baseline.
3. Choose the duration: 5 min … 2 h, or type your own (e.g. `45m`).
4. Choose calibration: run it the first time on a machine; later you can reuse it.
5. Keep the window open. When it finishes, the dataset is in `D:\Data\sessions\`.
   Press **Ctrl+C once** to stop early; the data collected so far is kept.

On native Linux: `sudo bash run_aios.sh`. The WSL distribution name is set at the
top of `START_AIOS.bat` (default `Ubuntu`).

---

## Quick start (command line)

Requirements: Linux with PSI (kernel ≥ 4.20, `/proc/pressure/*`), cgroup v2, Python ≥ 3.11
(3.14 recommended: stdlib zstd), root for cgroup control. `pyarrow` is optional (Parquet).

```bash
python3 -m venv ~/aios-venv && ~/aios-venv/bin/pip install -r requirements.txt
sudo ~/aios-venv/bin/python -m aios detect                       # environment / hardware report
sudo ~/aios-venv/bin/python -m aios run --category cpu --duration 20m
sudo ~/aios-venv/bin/python -m aios run --category mixed --duration 1h --seed 7
sudo ~/aios-venv/bin/python -m aios run --config configs/cpu_20min_example.toml
python -m aios schedule --category mixed --duration 30m --seed 7  # preview only
python -m aios validate sessions/<session_dir>
python -m aios merge merged/ sessions/cpu_* sessions/io_*
python -m aios report report.md sessions/*
```

`--duration` takes `300`, `5m`, `1.5h`, … and sets the length of the **collection
schedule**. Preparation, warm-up, calibration and cleanup are timed separately and
recorded in `session.json` (`timings`). Any config key can be overridden with
`--set section.key=value` (JSON values). Ctrl-C stops gracefully: workloads are
killed, cgroups removed, and everything collected so far is finalised and validated.
A second Ctrl-C aborts immediately (cleanup still runs).

Run unit tests (on Linux): `python -m pytest -q tests`.

---

## Architecture

| Layer (brief §6) | Module | Responsibility |
|---|---|---|
| A. Configuration | `aios/config.py`, `configs/*.toml` | One documented defaults tree, TOML/JSON files, `--set` overrides, validation, fingerprints |
| B. Environment detection | `aios/hardware.py` | Kernel, CPU, RAM, swap, block devices, PSI, cgroup controllers, available `/proc` files, anonymised machine id |
| C. Workload generation | `aios/workloads.py`, `aios/workers.py` | 9 workload families (3 per resource) in isolated worker processes, start/stop/intensity/monitor/restart/release |
| D. Adaptive controller | `aios/controller.py` | Closed-loop P-control on measured PSI with dead band, step limit, calibration seeding, family switching, saturation → "unachievable" |
| E. Data collection | `aios/sampler.py`, `aios/process_collector.py`, `aios/procfs.py` | System, cgroup and per-process metrics; raw kernel text snapshots |
| F. Sampling coordinator | `aios/session.py` | Absolute-time sampling grid, measured-Δt rates, explicit missed samples, collector-overhead columns |
| G. Labelling engine | `aios/labeling.py` | Instantaneous + sustained labels per resource and scope, overall label, transitions; never sees targets |
| H. Safety controller | `aios/safety.py`, `aios/cgroups.py` | MemAvailable / swap / disk / responsiveness / OOM checks → hold, reduce, stop; hard `memory.max` |
| I. Storage & export | `aios/storage.py`, `aios/merge.py` | Streaming CSV → verified Parquet+zstd, zstd raw snapshots, SHA-256 manifest, session merging |
| J. Validation & QA | `aios/validation.py`, `aios/report.py` | Schema, time, completeness, independent label recompute, evidence of genuine pressure, safety, storage, reproducibility |

### Session timeline

```
preparation → warm-up → calibration (optional) → collection schedule → cleanup → finalise
              \__________________ sampled every interval_s _______________/
```

* **Preparation**: detection, cgroup tree, collector protection, I/O data files
  (really written, never sparse; sized to RAM and free disk).
* **Warm-up**: no load; fills label windows (`is_warmup=1`).
* **Calibration**: each workload family is held at fixed intensities
  (`workloads.calibration.steps`) and its *measured* pressure is recorded in
  `calibration.json`. These samples stay in the dataset (`phase=calibration`).
  Calibration can be reused with `--calibration path/to/calibration.json` (repeatable).
* **Collection**: the schedule. After every target change, samples are flagged
  `is_transient=1` for `labeling.stabilization_s` seconds. Labels are still computed.

### cgroup layout

```
/sys/fs/cgroup/aios-<session>/collector       collector process (cpu.weight 1000, memory.min, mlockall)
/sys/fs/cgroup/aios-<session>/workload        all generated load (memory.max = RAM − reserve)
                              workload/{cpu,memory,io}   one leaf per resource
```

PSI is hierarchical, so stalls inside `workload/*` count toward system-wide
`/proc/pressure/*`. The workload's own `*.pressure` files give **workload-specific
(cgroup) pressure**. Both scopes are recorded and labelled.

---

## Workload families

| Resource | Family | Mechanism | Intensity knob `u ∈ [0,1]` |
|---|---|---|---|
| CPU | `cpu_spin` | pure compute loops | runnable processes = u × 4 × CPUs |
| CPU | `cpu_ctxswitch` | process pairs ping-ponging over pipes | pairs = u × 2 × CPUs |
| CPU | `cpu_bursty` | random busy/sleep bursts | processes = u × 4 × CPUs |
| Memory | `mem_alloc_churn` | map → populate → unmap 64 MiB chunks | `memory.high` = WS / (1 + u·(max_overcommit−1)) |
| Memory | `mem_pagecache` | random buffered reads of a file larger than `memory.high` (file refaults) | same `memory.high` mapping |
| Memory | `mem_anon_thrash` | random writes over an anonymous working set (reclaim + swap) | same `memory.high` mapping |
| I/O | `io_rand_read_direct` | 4 KiB `O_DIRECT` random reads | workers = u²·max, duty = 0.05+1.25u |
| I/O | `io_rand_sync_write` | 4 KiB `O_DIRECT|O_DSYNC` random writes | same |
| I/O | `io_seq_write_fsync` | 1 MiB sequential writes, fsync every 8 MiB | same |

Workers move themselves into their cgroup **before** allocating anything. They only
generate load. Every number in the dataset comes from the kernel.

Memory workers stay alive for a whole episode, and `u = 0` means "no `memory.high`".
Killing and re-spawning them would re-allocate the working set and create artificial
allocation storms (found in an experiment, see below). The working set adapts to
the hardware: `working_set_frac × MemTotal`, bounded so the overflow fits within half
of the free swap.

---

## Pressure classification

Per resource, the stall share over each sample interval is computed from the PSI
`total` counter: `Δtotal_µs / Δt_µs × 100`. Δt is the **measured** monotonic time
between reads.

`level = max(level(some), level(full))`, using these lower bounds (policy `aios-psi-v1`):

| Resource | kind | Little | Medium | High | Critical |
|---|---|---|---|---|---|
| CPU | some | 5 % | 20 % | 40 % | 70 % |
| Memory | some | 2 % | 10 % | 25 % | 45 % |
| Memory | full | 1 % | 5 % | 12 % | 25 % |
| I/O | some | 5 % | 15 % | 35 % | 60 % |
| I/O | full | 2 % | 8 % | 20 % | 40 % |

(System-level CPU `full` is undefined in the kernel and is not used.)

* **Instantaneous label**: from the last interval's share (`label_<r>_<scope>_inst`).
* **Sustained label**: from the mean of the last `sustained_window_s / interval`
  samples (`label_<r>_<scope>_sustained`). It stays **missing** until the window
  is full, when any value in it is missing, or when it spans a sampling gap.
* **Primary labels** `label_cpu`, `label_memory`, `label_io` = sustained, scope
  `labeling.primary_scope` (default `system`). `label_overall` = max of the three;
  `label_dominant_resource` names the resource that sets it.
* Scopes: `system` (`/proc/pressure/*`) and `cgroup` (workload aggregate).
* Transitions of primary labels go to `transitions.*`.

These thresholds are the project's **initial, documented policy**. They are
versioned (`policy_version`, `threshold_fingerprint` in every session), and `merge`
refuses to combine sessions with different policies. Change them only for a
documented scientific reason, before collecting. Never change them to make an
experiment pass.

The controller uses `labeling.level_coordinate()`, a continuous form of the same
classification (`floor(coordinate) == label`). Its set point is the middle of the
requested band, so the controller and the labeler can never disagree about what a
level means.

---

## Output: one self-contained directory per session

```
sessions/<name>_<UTC time>-<id>/
  system_metrics.parquet   one row per sample: ~420 columns (metrics, PSI, labels, targets, controller, overhead)
  process_metrics.parquet  every process every process_interval_s (pid+starttime keyed deltas)
  episodes.parquet         per scheduled episode × resource: requested vs observed, achieved fraction, time to reach, status
  transitions.parquet      observed label transitions
  raw_snapshots.jsonl.zst  verbatim text of /proc/{stat,meminfo,vmstat,loadavg,diskstats,pressure/*} + cgroup files
  events.jsonl             workload start/stop, segment changes, calibration, safety actions, family switches, worker exits, missed samples
  calibration.json         measured pressure per family × intensity, with supporting evidence
  session.json             full config, hardware, schedule, seed, timings, fingerprints, interruption / errors
  features.json            name, role, unit, source and description for every column
  schedule.txt             human-readable schedule
  storage_report.json      sizes, hashes, Parquet verification result per table
  validation_report.json   QA results (below)
  manifest.json            SHA-256 of every file
```

### Column roles (`features.json`): keep generator knowledge out of model inputs

| role | meaning | model input? |
|---|---|---|
| `feature` | OS behaviour: CPU states, runnable/blocked tasks, ctxt, vmstat rates, meminfo, disk latency/queue/util | **yes** |
| `pressure` | system PSI values (the labels are derived from these) | for forecasting; circular for same-time classification |
| `pressure_cgroup`, `workload_measure` | measured, but scoped to the generator's cgroup | no (reveals the generator) |
| `label` | ground truth | target variable |
| `target`, `control` | requested level, family, intensity, workers, `memory.high` | **never** |
| `meta`, `meta_leaky` | time, ids, phase, transient flags; process `comm`/`cgroup` | no |

For AI training, split **by session** (or by time block), not by row. Drop `is_transient`
rows if needed, and handle class imbalance from `validation_report.label_coverage_*`.
Rows are 1 s apart and strongly autocorrelated.

---

## Storage: lossless by construction and by verification

1. During collection, every table streams to CSV with Python `repr` floats
   (round-trip exact). Missing values are empty fields. Files are flushed regularly,
   so an interrupted run keeps its data.
2. At the end, each table is converted to Parquet (zstd-9) in bounded batches, with
   types inferred from every value: int64 / float64 / string.
3. The Parquet file is read back and compared **value by value** with the CSV. Only
   then is the CSV deleted. If verification fails, the Parquet file is discarded and
   the CSV is kept.
4. Without pyarrow, the CSV is replaced by a zstd archive, but only after the
   decompressed bytes' SHA-256 equals the original's. Set `storage.archive_csv_zstd=true`
   to keep such a byte-exact archive next to Parquet as well.
5. Raw snapshots are zstd JSON-lines with a frame closed every 30 records, so a
   killed process still leaves a decodable archive.

Nothing is rounded, resampled, deduplicated, relabelled or dropped. For short
sessions, Parquet's per-column metadata (about 420 columns) can make it larger than
the zstd CSV. It wins on long sessions and gives typed, columnar access.

---

## Validation (`validation_report.json`)

* **schema**: every column documented, no duplicates.
* **time**: monotonic timestamps and indices; index gaps equal the recorded missed
  samples; Δt statistics; lateness p50/p99/max; completeness.
* **missing**: per-column missing fraction; core PSI columns must be ≥ 98 % present.
* **labels**: all label columns are **recomputed independently** from the stored PSI
  columns and must match exactly.
* **requested vs observed**: agreement rates (informational: they are allowed to differ).
* **label coverage**: class counts per resource.
* **pressure evidence**: for each pressured episode, supporting metrics are compared
  with the no-load baseline:
  * CPU: runnable tasks, load, run-queue wait.
  * Memory: major faults, swap in/out, direct and kswapd scanning, working-set refaults, allocation stalls.
  * I/O: await, util, queue depth, iowait, blocked tasks.
* **safety**: safety actions, worker exits, unachievable targets, family switches,
  OOM kills during the session.
* **collector overhead**: CPU % of one core, per-sample work time, RSS.
* **storage**: Parquet / archive verification results.
* **reproducibility**: the schedule regenerates exactly from seed + config.

---

## Experimental results (development runs, WSL2 · kernel 6.18 · 16 CPUs · 7.6 GiB RAM · 2 GiB swap)

`python -m aios report` builds the full tables. `docs/EXPERIMENTS.md` is that report
for the runs below; the main findings are summarised here.

* **CPU**: all three families reach every level, Normal through Critical. Calibration
  (system PSI some %): `cpu_spin` 0 → 55 → 94 → 95 at u = 0.15/0.4/0.7/1.0;
  `cpu_ctxswitch` 2 → 32 → 70 → 87; `cpu_bursty` 0 → 19 → 68 → 90. The controller
  achieved 12/12 episodes, including step ramps up and down. Every pressured episode
  was backed by elevated runnable tasks and load.
* **Disk I/O**: all families reach Critical, with monotonic calibration curves.
  Every pressured episode had supporting evidence (raised await, util, queue depth or
  iowait against baseline). In the first I/O run, "High" targets were observed as
  Critical: one I/O worker is often the only non-idle task, so PSI *full* ≈ *some*
  and the label escalates on *full*. That run exposed the controller bug fixed below.
* **Memory**: genuinely hard, and the data say so.
  * `mem_alloc_churn` reaches Critical (allocation stalls, swap-out of 300 k pages/s).
  * `mem_pagecache` reaches High. Its pressure *decreases* as `memory.high` shrinks,
    because reads become I/O-bound. It is marked non-monotonic, and the controller
    limits it to its calibrated peak.
  * `mem_anon_thrash` (uniform random access) reaches only Medium memory PSI while
    causing Critical **I/O** PSI. Swap-ins of pages that were not in the active
    working set are not counted as memory stalls by the kernel. The labels report
    exactly that, and the controller excludes the family from targets above Medium.
* **Safety**: in one memory calibration, swap reached 100 %. The safety controller
  stopped the workload within one sample, and the swap budget was then tightened.
  No OOM kill ever left the workload cgroup.
* **Reproducibility**: two CPU sessions with the same seed and calibration produced
  identical schedules. Per-episode mean PSI differed by 0.0–4.5 percentage points,
  and 9/10 vs 10/10 episodes were achieved.
* **Collector overhead**: 0.5–1.4 % of one core. Sample lateness p99 ≤ 10 ms, except
  169 ms in the memory run where swap filled. Heavy memory reclaim produced 1–4 explicit
  missed samples per memory run, before `mlockall` of the collector was added.

### Bugs the experiments found (and how they were fixed)

* **Sustained labels went missing under jitter.** A time-based window could look
  0.1 s short. Fixed by a sample-count window that still turns missing across real gaps.
* **Controller vs. label disagreement.** The controller regulated PSI *some* only,
  while I/O labels escalate on *full*. Fixed by the shared level coordinate.
* **Memory restart storms.** u → 0 killed the workers, and re-spawning re-allocated
  the working set. Fixed: workers persist and u = 0 lifts `memory.high`.
* **Permanent zero cap after a safety reduce at u = 0.** Fixed: safety caps reset
  at the next episode.

### Limitations and assumptions

* Results above are from **WSL2** (Hyper-V VM, virtual disk). The guest kernel's
  PSI is genuine for the guest, but disk latency includes the host. Repeat the
  calibration on the target machine: `calibration.json` is per machine.
* `/proc/schedstat` is absent on this kernel, so `sched_*` columns are explicitly
  missing. Per-process run-queue wait is still recorded.
* Workers are Python processes. CPU and I/O generators are syscall- and
  compute-bound and adequate here. Memory touch rates are lower than a C
  generator's, which limits `mem_anon_thrash`.
* `memory.high` control needs root and cgroup v2. Without them, memory workloads
  are disabled and cgroup-scope columns are missing; this is reported in `events.jsonl`.
* Sessions shorter than about 10 minutes cannot visit every level. Generated
  schedules prefer the least-covered levels, so use ≥ 20 min for balanced data.
* The thresholds are a first policy, not a validated standard. Their suitability
  should be studied (e.g. the PSI distributions in `calibration.json`) and changed
  only with a new `policy_version`.
