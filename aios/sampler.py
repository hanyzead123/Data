"""Data collection layer: system-level metrics, cgroup metrics, raw snapshots.

``SystemSampler.sample()`` reads the kernel interfaces once, keeps the raw
text for the snapshot archive, and converts monotonic counters to rates using
the *measured* elapsed monotonic time between reads (never the nominal
interval).  The first sample after start has no previous reading, so every
rate in it is ``None`` (explicitly missing).
"""

from __future__ import annotations

import os
import math
import resource as _resource
import statistics
import time
from typing import Optional

from . import procfs
from .procfs import PROC, read_text

MEMINFO_KEYS = ["MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "SwapCached",
                "Active", "Inactive", "Active(anon)", "Inactive(anon)", "Active(file)",
                "Inactive(file)", "Unevictable", "Mlocked", "SwapTotal", "SwapFree",
                "Dirty", "Writeback", "AnonPages", "Mapped", "Shmem", "KReclaimable",
                "Slab", "SReclaimable", "SUnreclaim", "KernelStack", "PageTables",
                "CommitLimit", "Committed_AS", "AnonHugePages"]

# monotonically increasing vmstat counters -> emitted as per-second rates
VMSTAT_RATES = ["pgfault", "pgmajfault", "pgpgin", "pgpgout", "pswpin", "pswpout",
                "pgscan_kswapd", "pgscan_direct", "pgscan_khugepaged",
                "pgsteal_kswapd", "pgsteal_direct", "pgrefill", "pgactivate", "pgdeactivate",
                "pgalloc_normal", "pgfree", "allocstall_normal", "allocstall_movable", "allocstall_dma32",
                "workingset_refault_anon", "workingset_refault_file",
                "workingset_activate_anon", "workingset_activate_file",
                "workingset_restore_anon", "workingset_restore_file",
                "workingset_refault", "workingset_activate",
                "compact_stall", "compact_fail", "compact_success",
                "thp_fault_alloc", "oom_kill", "pgmigrate_success",
                "kswapd_low_wmark_hit_quickly", "kswapd_high_wmark_hit_quickly",
                "drop_pagecache", "slabs_scanned", "pginodesteal", "kswapd_inodesteal",
                "pgsteal_anon", "pgsteal_file", "pgscan_anon", "pgscan_file"]
# instantaneous vmstat gauges
VMSTAT_GAUGES = ["nr_free_pages", "nr_dirty", "nr_writeback", "nr_mapped", "nr_anon_pages",
                 "nr_file_pages", "nr_inactive_anon", "nr_active_anon", "nr_inactive_file",
                 "nr_active_file", "nr_isolated_anon", "nr_isolated_file",
                 "nr_dirty_threshold", "nr_dirty_background_threshold"]

RAW_FILES = ["stat", "meminfo", "vmstat", "loadavg", "diskstats", "schedstat",
             "pressure/cpu", "pressure/memory", "pressure/io"]

CG_GROUPS = ("workload", "cpu", "memory", "io")


def _rate(cur, prev, dt):
    if cur is None or prev is None or not math.isfinite(dt) or dt <= 0:
        return None
    d = cur - prev
    if d < 0:  # counter reset / wrap: do not invent a value
        return None
    return d / dt


class SystemSampler:
    def __init__(self, cgroups=None, primary_disk: Optional[str] = None, keep_raw: bool = True):
        self.cg = cgroups
        self.primary_disk = primary_disk
        self.keep_raw = keep_raw
        self.prev: Optional[dict] = None
        self.prev_t: Optional[float] = None
        self.page_size = os.sysconf("SC_PAGE_SIZE")
        self.clk = os.sysconf("SC_CLK_TCK")
        self.disks = None

    # ------------------------------------------------------------ read
    def _read(self) -> tuple[dict, dict]:
        raw = {}
        for name in RAW_FILES:
            raw[name] = read_text(f"{PROC}/{name}")
        parsed = {
            "stat": procfs.parse_stat(raw["stat"]) if raw["stat"] else None,
            "meminfo": procfs.parse_meminfo(raw["meminfo"]) if raw["meminfo"] else None,
            "vmstat": procfs.parse_kv_ints(raw["vmstat"]) if raw["vmstat"] else None,
            "loadavg": procfs.parse_loadavg(raw["loadavg"]) if raw["loadavg"] else None,
            "diskstats": procfs.parse_diskstats(raw["diskstats"]) if raw["diskstats"] else None,
            "schedstat": procfs.parse_schedstat(raw["schedstat"]) if raw["schedstat"] else None,
        }
        for r in ("cpu", "memory", "io"):
            t = raw[f"pressure/{r}"]
            parsed[f"psi_{r}"] = procfs.parse_psi(t) if t else None
        if self.cg is not None and self.cg.available:
            for g in CG_GROUPS:
                parsed[f"cg_{g}"] = self.cg.metrics(g)
                if self.keep_raw:
                    for fn in ("cpu.pressure", "memory.pressure", "io.pressure", "cpu.stat",
                               "memory.stat", "memory.events", "io.stat", "memory.current"):
                        raw[f"cgroup/{g}/{fn}"] = self.cg.get(g, fn)
        if self.disks is None and parsed["diskstats"]:
            self.disks = [d for d in parsed["diskstats"] if procfs.is_physical_disk(d)]
        return parsed, raw

    # ------------------------------------------------------------ sample
    def sample(self) -> tuple[dict, dict, float]:
        t_mono = time.monotonic()
        t_wall = time.time()
        cur, raw = self._read()
        read_cost = time.monotonic() - t_mono
        row: dict = {"ts_unix": t_wall, "ts_monotonic": t_mono}
        prev = self.prev
        dt = (t_mono - self.prev_t) if self.prev_t is not None else 0.0
        row["dt_s"] = dt if prev is not None else None
        self._psi(row, cur, prev, dt)
        self._cpu(row, cur, prev, dt)
        self._mem(row, cur, prev, dt)
        self._disk(row, cur, prev, dt)
        self._cgroups(row, cur, prev, dt)
        self.prev, self.prev_t = cur, t_mono
        return row, raw, read_cost

    # ------------------------------------------------------------ pieces
    def _psi(self, row, cur, prev, dt):
        for r in ("cpu", "memory", "io"):
            p = cur.get(f"psi_{r}")
            pp = prev.get(f"psi_{r}") if prev else None
            for kind in ("some", "full"):
                d = (p or {}).get(kind)
                pd = (pp or {}).get(kind) if pp else None
                base = f"psi_{r}_{kind}"
                row[f"{base}_avg10"] = d.get("avg10") if d else None
                row[f"{base}_avg60"] = d.get("avg60") if d else None
                row[f"{base}_avg300"] = d.get("avg300") if d else None
                row[f"{base}_total_us"] = d.get("total") if d else None
                rate = _rate(d.get("total") if d else None, pd.get("total") if pd else None, dt)
                # total is in microseconds of stall; % of wall time
                row[f"{base}_pct"] = None if rate is None else rate / 1e4
                if r == "cpu" and kind == "some":
                    row[f"{base}_total_delta_us"] = (
                        d["total"] - pd["total"] if rate is not None else None
                    )

    def _cpu(self, row, cur, prev, dt):
        st = cur.get("stat")
        pst = prev.get("stat") if prev else None
        if st and pst:
            frac = procfs.cpu_busy_fraction(pst["cpu"], st["cpu"])
            for k, v in frac.items():
                row[f"cpu_{k}_pct"] = None if v is None else v * 100
            idle = frac.get("idle")
            iow = frac.get("iowait")
            row["cpu_util_pct"] = None if idle is None else (1 - idle - (iow or 0)) * 100
            busy = []
            for name, c in st["cpus"].items():
                pc = pst["cpus"].get(name)
                if pc:
                    f = procfs.cpu_busy_fraction(pc, c)
                    if f["idle"] is not None:
                        busy.append((1 - f["idle"] - (f["iowait"] or 0)) * 100)
            row["cpu_percpu_util_max"] = max(busy) if busy else None
            row["cpu_percpu_util_min"] = min(busy) if busy else None
            row["cpu_percpu_util_std"] = statistics.pstdev(busy) if len(busy) > 1 else None
            row["ctxt_per_s"] = _rate(st.get("ctxt"), pst.get("ctxt"), dt)
            row["intr_per_s"] = _rate(st.get("intr"), pst.get("intr"), dt)
            row["forks_per_s"] = _rate(st.get("processes"), pst.get("processes"), dt)
        else:
            for k in procfs.CPU_STATES[:8]:
                row[f"cpu_{k}_pct"] = None
            for k in ("cpu_util_pct", "cpu_percpu_util_max", "cpu_percpu_util_min",
                      "cpu_percpu_util_std", "ctxt_per_s", "intr_per_s", "forks_per_s"):
                row[k] = None
        row["procs_running"] = st.get("procs_running") if st else None
        row["procs_blocked"] = st.get("procs_blocked") if st else None
        la = cur.get("loadavg")
        for k in ("load1", "load5", "load15", "sched_runnable", "sched_entities"):
            row[k] = la.get(k) if la else None
        ss, pss = cur.get("schedstat"), (prev.get("schedstat") if prev else None)
        if ss and pss and ss.get("cpu_ids") == pss.get("cpu_ids") and ss.get("version") == pss.get("version"):
            row["sched_wait_ms_per_s"] = None if (w := _rate(ss["wait_ns"], pss["wait_ns"], dt)) is None else w / 1e6
            row["sched_run_ms_per_s"] = None if (r := _rate(ss["run_ns"], pss["run_ns"], dt)) is None else r / 1e6
            row["sched_timeslices_per_s"] = _rate(ss["timeslices"], pss["timeslices"], dt)
        else:
            row["sched_wait_ms_per_s"] = row["sched_run_ms_per_s"] = row["sched_timeslices_per_s"] = None

    def _mem(self, row, cur, prev, dt):
        mi = cur.get("meminfo") or {}
        for k in MEMINFO_KEYS:
            col = "mem_" + k.replace("(", "_").replace(")", "").lower() + "_kb"
            row[col] = mi.get(k)
        st, tot = mi.get("SwapTotal"), mi.get("SwapFree")
        row["swap_used_kb"] = (st - tot) if st is not None and tot is not None else None
        vm = cur.get("vmstat")
        pvm = prev.get("vmstat") if prev else None
        for k in VMSTAT_RATES:
            row[f"vm_{k}_per_s"] = _rate(vm.get(k) if vm else None, pvm.get(k) if pvm else None, dt)
        for k in VMSTAT_GAUGES:
            row[f"vm_{k}"] = vm.get(k) if vm else None
        # convenience aggregates (sums of the above; None if every part missing)
        def s(keys):
            vals = [row.get(f"vm_{k}_per_s") for k in keys]
            vals = [v for v in vals if v is not None]
            return sum(vals) if vals else None
        row["vm_allocstall_per_s"] = s(["allocstall_normal", "allocstall_movable", "allocstall_dma32"])
        row["vm_oom_kill_total"] = vm.get("oom_kill") if vm else None

    def _disk(self, row, cur, prev, dt):
        ds = cur.get("diskstats")
        pds = prev.get("diskstats") if prev else None
        # schema is identical on every machine: pdisk columns stay missing
        # when the work-dir device is unknown
        groups = {"disk": self.disks or [],
                  "pdisk": [self.primary_disk] if self.primary_disk else []}
        for prefix, devs in groups.items():
            vals = {}
            if ds and pds and dt > 0 and devs:
                def tot(d, f):
                    return sum(d[x][f] for x in devs if x in d)
                for f in ("reads", "writes", "sectors_read", "sectors_written", "read_ms",
                          "write_ms", "io_ms", "weighted_io_ms", "reads_merged", "writes_merged",
                          "flushes", "flush_ms"):
                    c, p = tot(ds, f), tot(pds, f)
                    vals[f] = c - p if c >= p else None
                vals["in_flight"] = tot(ds, "in_flight")
                n = len(devs)
                rd, wr = vals["reads"], vals["writes"]
                row[f"{prefix}_read_iops"] = None if rd is None else rd / dt
                row[f"{prefix}_write_iops"] = None if wr is None else wr / dt
                row[f"{prefix}_read_bytes_per_s"] = None if vals["sectors_read"] is None else vals["sectors_read"] * 512 / dt
                row[f"{prefix}_write_bytes_per_s"] = None if vals["sectors_written"] is None else vals["sectors_written"] * 512 / dt
                row[f"{prefix}_read_await_ms"] = (vals["read_ms"] / rd) if rd and vals["read_ms"] is not None else None
                row[f"{prefix}_write_await_ms"] = (vals["write_ms"] / wr) if wr and vals["write_ms"] is not None else None
                # util = share of time the device(s) had I/O in flight (max 100 per device -> mean)
                row[f"{prefix}_util_pct"] = None if vals["io_ms"] is None else min(100.0 * n, vals["io_ms"] / (dt * 1000) * 100) / n
                row[f"{prefix}_queue_depth_avg"] = None if vals["weighted_io_ms"] is None else vals["weighted_io_ms"] / (dt * 1000)
                row[f"{prefix}_merges_per_s"] = None if vals["reads_merged"] is None or vals["writes_merged"] is None else (vals["reads_merged"] + vals["writes_merged"]) / dt
                row[f"{prefix}_flushes_per_s"] = None if vals["flushes"] is None else vals["flushes"] / dt
                row[f"{prefix}_in_flight"] = vals["in_flight"]
            else:
                for k in ("read_iops", "write_iops", "read_bytes_per_s", "write_bytes_per_s",
                          "read_await_ms", "write_await_ms", "util_pct", "queue_depth_avg",
                          "merges_per_s", "flushes_per_s"):
                    row[f"{prefix}_{k}"] = None
                row[f"{prefix}_in_flight"] = None
                if ds and devs:
                    row[f"{prefix}_in_flight"] = sum(ds[x]["in_flight"] for x in devs if x in ds)

    def _cgroups(self, row, cur, prev, dt):
        for g in CG_GROUPS:
            m = cur.get(f"cg_{g}") or {}
            pm = (prev.get(f"cg_{g}") if prev else None) or {}
            pre = f"cg_{g}"
            for r in ("cpu", "memory", "io"):
                for kind in ("some", "full"):
                    tot = ((m.get(f"psi_{r}") or {}).get(kind) or {}).get("total")
                    ptot = ((pm.get(f"psi_{r}") or {}).get(kind) or {}).get("total")
                    rate = _rate(tot, ptot, dt)
                    row[f"{pre}_psi_{r}_{kind}_pct"] = None if rate is None else rate / 1e4
                    row[f"{pre}_psi_{r}_{kind}_total_us"] = tot
            cs, pcs = m.get("cpu_stat") or {}, pm.get("cpu_stat") or {}
            u = _rate(cs.get("usage_usec"), pcs.get("usage_usec"), dt)
            row[f"{pre}_cpu_usage_pct"] = None if u is None else u / 1e4
            row[f"{pre}_cpu_throttled_ms_per_s"] = None if (x := _rate(cs.get("throttled_usec"), pcs.get("throttled_usec"), dt)) is None else x / 1e3
            row[f"{pre}_cpu_nr_throttled_per_s"] = _rate(cs.get("nr_throttled"), pcs.get("nr_throttled"), dt)
            row[f"{pre}_memory_current_bytes"] = m.get("memory_current")
            row[f"{pre}_memory_swap_bytes"] = m.get("memory_swap_current")
            row[f"{pre}_memory_high_bytes"] = m.get("memory_high")
            ms, pms = m.get("memory_stat") or {}, pm.get("memory_stat") or {}
            for k in ("anon", "file", "shmem", "file_dirty", "file_writeback"):
                row[f"{pre}_mem_{k}_bytes"] = ms.get(k)
            for k in ("pgfault", "pgmajfault", "workingset_refault_anon", "workingset_refault_file",
                      "pgscan", "pgsteal", "pgscan_direct", "pgsteal_direct", "workingset_activate_anon",
                      "workingset_activate_file"):
                row[f"{pre}_mem_{k}_per_s"] = _rate(ms.get(k), pms.get(k), dt)
            me = m.get("memory_events") or {}
            for k in ("high", "max", "oom", "oom_kill"):
                row[f"{pre}_memevt_{k}_total"] = me.get(k)
            io, pio = m.get("io_stat") or {}, pm.get("io_stat") or {}
            for k in ("rbytes", "wbytes", "rios", "wios"):
                row[f"{pre}_io_{k}_per_s"] = _rate(io.get(k), pio.get(k), dt)
            row[f"{pre}_nprocs"] = m.get("nprocs")


def collector_self_usage() -> dict:
    ru = _resource.getrusage(_resource.RUSAGE_SELF)
    rss = None
    txt = read_text(f"{PROC}/self/status") or ""
    for line in txt.splitlines():
        if line.startswith("VmRSS:"):
            rss = int(line.split()[1])
    return {"cpu_s": ru.ru_utime + ru.ru_stime, "rss_kb": rss}
