"""Parsers for Linux kernel interfaces.

Every parser takes the raw text of a file and returns plain Python values.
Reading is separated from parsing so parsers are unit-testable and so the
exact text read can be preserved in raw snapshots.  A file that cannot be
read yields ``None`` — callers must keep it missing, never invent values.
"""

from __future__ import annotations

import os
from typing import Optional

PROC = os.environ.get("AIOS_PROC", "/proc")
SYS = os.environ.get("AIOS_SYS", "/sys")

CPU_STATES = ["user", "nice", "system", "idle", "iowait", "irq", "softirq",
              "steal", "guest", "guest_nice"]


def read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------- PSI
def parse_psi(text: str) -> dict:
    """``some avg10=.. avg60=.. avg300=.. total=..`` -> {'some': {...}, 'full': {...}}"""
    out: dict = {}
    for line in text.strip().splitlines():
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        vals = {}
        for p in parts[1:]:
            k, _, v = p.partition("=")
            vals[k] = int(v) if k == "total" else float(v)
        out[kind] = vals
    return out


# ---------------------------------------------------------------- /proc/stat
def parse_stat(text: str) -> dict:
    out: dict = {"cpus": {}}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        key = parts[0]
        if key.startswith("cpu"):
            vals = [int(x) for x in parts[1:]]
            d = {CPU_STATES[i]: vals[i] for i in range(min(len(vals), len(CPU_STATES)))}
            if key == "cpu":
                out["cpu"] = d
            else:
                out["cpus"][key] = d
        elif key in ("ctxt", "btime", "processes", "procs_running", "procs_blocked"):
            out[key] = int(parts[1])
        elif key == "intr":
            out["intr"] = int(parts[1])
        elif key == "softirq":
            out["softirq_total"] = int(parts[1])
    return out


def cpu_busy_fraction(prev: dict, cur: dict) -> dict:
    """Per-state share of jiffies between two /proc/stat cpu dicts."""
    # guest time is already included in user/nice: exclude to avoid double count
    states = CPU_STATES[:8]
    deltas = {s: cur.get(s, 0) - prev.get(s, 0) for s in states}
    total = sum(deltas.values())
    if total <= 0:
        return {s: None for s in states}
    return {s: deltas[s] / total for s in states}


# ---------------------------------------------------------------- meminfo
def parse_meminfo(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            out[k.strip()] = int(parts[0])  # kB (or pages for HugePages_*)
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- vmstat
def parse_kv_ints(text: str) -> dict:
    """``name value`` lines (vmstat, memory.stat, cpu.stat, memory.events)."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


# ---------------------------------------------------------------- loadavg
def parse_loadavg(text: str) -> dict:
    p = text.split()
    run, _, tot = p[3].partition("/")
    return {"load1": float(p[0]), "load5": float(p[1]), "load15": float(p[2]),
            "sched_runnable": int(run), "sched_entities": int(tot),
            "last_pid": int(p[4])}


# ---------------------------------------------------------------- diskstats
DISKSTAT_FIELDS = ["reads", "reads_merged", "sectors_read", "read_ms",
                   "writes", "writes_merged", "sectors_written", "write_ms",
                   "in_flight", "io_ms", "weighted_io_ms",
                   "discards", "discards_merged", "sectors_discarded", "discard_ms",
                   "flushes", "flush_ms"]


def parse_diskstats(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        p = line.split()
        if len(p) < 14:
            continue
        name = p[2]
        vals = [int(x) for x in p[3:]]
        out[name] = {DISKSTAT_FIELDS[i]: vals[i] for i in range(min(len(vals), len(DISKSTAT_FIELDS)))}
        out[name]["major"] = int(p[0])
        out[name]["minor"] = int(p[1])
    return out


def is_physical_disk(name: str, sys_root: str = SYS) -> bool:
    """Whole block devices backed by hardware (no partitions, loop, ram, dm)."""
    if name.startswith(("loop", "ram", "zram", "dm-", "md", "sr", "fd", "nbd")):
        return False
    return os.path.exists(os.path.join(sys_root, "block", name))


# ---------------------------------------------------------------- schedstat
def parse_schedstat(text: str) -> dict:
    """/proc/schedstat -> totals across CPUs of running ns, run-queue wait ns, timeslices."""
    run = wait = slices = 0
    ncpu = 0
    cpu_ids = []
    version = None
    for line in text.splitlines():
        p = line.split()
        if p and p[0] == "version" and len(p) == 2:
            version = p[1]
        if p and p[0].startswith("cpu") and p[0][3:].isdigit() and len(p) >= 10:
            cpu_ids.append(p[0])
            # fields: cpuN yld_count legacy sched_count sched_goidle ttwu ttwu_local run_ns wait_ns slices
            run += int(p[7])
            wait += int(p[8])
            slices += int(p[9])
            ncpu += 1
    return {"run_ns": run, "wait_ns": wait, "timeslices": slices, "ncpu": ncpu, "cpu_ids": sorted(cpu_ids), "version": version} if ncpu else None


# ---------------------------------------------------------------- /proc/[pid]
def parse_pid_stat(text: str) -> Optional[dict]:
    """Parse /proc/[pid]/stat (comm may contain spaces/parentheses)."""
    try:
        lpar = text.index("(")
        rpar = text.rindex(")")
    except ValueError:
        return None
    pid = int(text[:lpar].strip())
    comm = text[lpar + 1:rpar]
    f = text[rpar + 2:].split()
    # f[0] is field 3 (state)
    def g(n):  # 1-based field number from proc(5)
        return f[n - 3]
    try:
        return {
            "pid": pid, "comm": comm, "state": g(3), "ppid": int(g(4)),
            "minflt": int(g(10)), "majflt": int(g(12)),
            "utime": int(g(14)), "stime": int(g(15)),
            "priority": int(g(18)), "nice": int(g(19)),
            "num_threads": int(g(20)), "starttime": int(g(22)),
            "vsize": int(g(23)), "rss_pages": int(g(24)),
            "processor": int(g(39)) if len(f) >= 37 else None,
            "delayacct_blkio_ticks": int(g(42)) if len(f) >= 40 else None,
        }
    except (IndexError, ValueError):
        return None


def parse_pid_status(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        v = v.strip()
        if k in ("voluntary_ctxt_switches", "nonvoluntary_ctxt_switches"):
            out[k] = int(v)
        elif k in ("VmRSS", "VmSwap", "RssAnon", "RssFile", "RssShmem", "VmHWM"):
            out[k] = int(v.split()[0])
    return out


def parse_pid_io(text: str) -> dict:
    return {k.strip(): int(v) for k, _, v in (l.partition(":") for l in text.splitlines()) if v.strip().isdigit()}


def parse_pid_schedstat(text: str) -> Optional[dict]:
    p = text.split()
    if len(p) < 3:
        return None
    return {"run_ns": int(p[0]), "wait_ns": int(p[1]), "timeslices": int(p[2])}


# ---------------------------------------------------------------- cgroup files
def parse_io_stat(text: str) -> dict:
    """cgroup io.stat -> totals across devices."""
    tot = {"rbytes": 0, "wbytes": 0, "rios": 0, "wios": 0, "dbytes": 0, "dios": 0}
    for line in text.splitlines():
        for tok in line.split()[1:]:
            k, _, v = tok.partition("=")
            if k in tot:
                tot[k] += int(v)
    return tot


def parse_cpu_max(text: str) -> tuple[Optional[int], int]:
    q, _, p = text.strip().partition(" ")
    return (None if q == "max" else int(q), int(p))
