"""Feature definitions: name, role, unit, source and description for every
column the collector writes.

Roles separate what a model may learn from:

* ``feature``      — measured OS behaviour; valid predictive input.
* ``pressure``     — PSI measurements the labels are derived from (valid
                     input for forecasting, but using them to *classify the
                     current* label is circular).
* ``label``        — ground truth derived from measured PSI.
* ``target``       — requested level (controller command) — NOT an input.
* ``control``      — controller / workload state — NOT an input (leaks the
                     stress generator).
* ``pressure_cgroup`` — PSI of the workload cgroup (workload-specific scope).
* ``workload_measure`` — real measurements scoped to the generator's cgroup;
                     they reveal the generator, so exclude them from inputs.
* ``meta``         — timestamps, ids, phase flags, collector bookkeeping.
* ``meta_leaky``   — process-table fields that identify the generator.
"""

from __future__ import annotations

import re

RULES = [
    # (regex, role, unit, source, description)
    (r"^(session_id|sample_index|phase|segment_kind|episode_id|group_id|is_warmup|is_transient|elapsed_s|seconds_since_target_change)$",
     "meta", "", "collector", "Session bookkeeping"),
    (r"^ts_unix$", "meta", "s (unix epoch)", "time.time()", "Wall-clock timestamp of the read"),
    (r"^ts_monotonic$", "meta", "s", "CLOCK_MONOTONIC", "Monotonic timestamp of the read"),
    (r"^dt_s$", "meta", "s", "CLOCK_MONOTONIC", "Measured elapsed time since previous read (rate denominator)"),
    (r"^(sample_lateness_s|missed_samples_before|collector_.*|sample_.*_ms)$", "meta", "", "collector",
     "Collector timing and overhead (sampling quality)"),
    (r"^label_.*", "label", "level 0-4", "labeling engine", "Pressure label from measured PSI and policy thresholds"),
    (r"^target_.*", "target", "level 0-4", "schedule", "Requested pressure level (controller target, not ground truth)"),
    (r"^ctl_.*", "control", "", "controller", "Workload/controller state (never a model input)"),
    (r"^psi_.*_sustained_pct$", "pressure", "% of wall time", "/proc/pressure (window mean)", "Rolling-window mean stall share used for sustained labels"),
    (r"^psi_.*_pct$", "pressure", "% of wall time", "/proc/pressure/*", "Stall share over the sample interval from total counter delta"),
    (r"^psi_.*_avg(10|60|300)$", "pressure", "%", "/proc/pressure/*", "Kernel exponential moving average"),
    (r"^psi_cpu_some_total_delta_us$", "pressure", "µs", "/proc/pressure/cpu", "Valid interval stall counter delta"),
    (r"^psi_.*_total_us$", "pressure", "µs (cumulative)", "/proc/pressure/*", "Cumulative stall time"),
    (r"^cg_.*_memory_high_bytes$", "control", "bytes (-1 = unlimited)", "cgroup memory.high", "Workload memory.high setting (controller knob)"),
    (r"^cg_.*_psi_.*_pct$", "pressure_cgroup", "% of wall time", "cgroup *.pressure", "Workload cgroup stall share"),
    (r"^cg_.*_psi_.*_total_us$", "pressure_cgroup", "µs (cumulative)", "cgroup *.pressure", "Workload cgroup cumulative stall"),
    (r"^cg_.*", "workload_measure", "", "cgroup v2", "Measured accounting of the workload cgroup (scoped to the generator; exclude from system-behaviour inputs)"),
    (r"^cpu_.*_pct$", "feature", "%", "/proc/stat", "CPU time share"),
    (r"^cpu_percpu_.*", "feature", "%", "/proc/stat", "Per-CPU utilisation statistic"),
    (r"^(ctxt|intr|forks)_per_s$", "feature", "1/s", "/proc/stat", "Event rate"),
    (r"^procs_(running|blocked)$", "feature", "count", "/proc/stat", "Instantaneous runnable / D-state tasks"),
    (r"^load(1|5|15)$", "feature", "", "/proc/loadavg", "Load average"),
    (r"^sched_(runnable|entities)$", "feature", "count", "/proc/loadavg", "Runnable / total scheduling entities"),
    (r"^sched_.*_per_s$", "feature", "ms/s or 1/s", "/proc/schedstat", "Run-queue wait / run time (missing if schedstats unavailable)"),
    (r"^mem_.*_kb$", "feature", "KiB", "/proc/meminfo", "Memory gauge"),
    (r"^swap_used_kb$", "feature", "KiB", "/proc/meminfo", "SwapTotal - SwapFree"),
    (r"^vm_oom_kill_total$", "feature", "count (cumulative)", "/proc/vmstat", "OOM kills since boot"),
    (r"^vm_.*_per_s$", "feature", "1/s (pages or events)", "/proc/vmstat", "Counter rate"),
    (r"^vm_nr_.*", "feature", "pages", "/proc/vmstat", "Gauge"),
    (r"^(disk|pdisk)_.*_iops$", "feature", "1/s", "/proc/diskstats", "Completed requests per second"),
    (r"^(disk|pdisk)_.*_bytes_per_s$", "feature", "B/s", "/proc/diskstats", "Throughput"),
    (r"^(disk|pdisk)_.*_await_ms$", "feature", "ms", "/proc/diskstats", "Mean request latency"),
    (r"^(disk|pdisk)_util_pct$", "feature", "%", "/proc/diskstats", "Device busy time share"),
    (r"^(disk|pdisk)_queue_depth_avg$", "feature", "requests", "/proc/diskstats", "Average queue size (weighted time)"),
    (r"^(disk|pdisk)_.*", "feature", "", "/proc/diskstats", "Disk statistic"),
]

PROCESS_RULES = [
    (r"^(ts_unix|sample_index|pid|ppid|starttime_ticks)$", "meta", "", "/proc/[pid]/stat", "Identity / time"),
    (r"^(comm|cgroup|is_aios_workload)$", "meta_leaky", "", "/proc/[pid]", "Identifies the generator; do not use as input"),
    (r"^.*_pct$", "feature", "% of one CPU", "/proc/[pid]/stat", "CPU usage"),
    (r"^.*_kb$", "feature", "KiB", "/proc/[pid]/status", "Memory"),
    (r"^.*_per_s$", "feature", "1/s, B/s or ms/s", "/proc/[pid]/*", "Rate"),
    (r"^.*", "feature", "", "/proc/[pid]/*", "Process attribute"),
]


def describe_columns(columns: list[str], process: bool = False) -> list[dict]:
    rules = PROCESS_RULES if process else RULES
    out = []
    for c in columns:
        for rx, role, unit, src, desc in rules:
            if re.match(rx, c):
                out.append({"name": c, "role": role, "unit": unit, "source": src, "description": desc})
                break
        else:
            out.append({"name": c, "role": "feature", "unit": "", "source": "", "description": ""})
    return out
