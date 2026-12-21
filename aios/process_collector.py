"""Process-level metrics from /proc/[pid]/.

Processes are identified by (pid, starttime) so pid reuse never produces a
bogus delta.  Rates are missing (None) for a process's first observation.
Processes that vanish while being read are skipped for that sample only.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from . import procfs
from .procfs import PROC, read_text

PROCESS_COLUMNS = [
    "ts_unix", "sample_index", "pid", "ppid", "starttime_ticks", "comm", "state",
    "cgroup", "is_aios_workload", "num_threads", "nice", "priority", "processor",
    "utime_ticks", "stime_ticks", "cpu_pct", "user_pct", "system_pct",
    "rss_kb", "vsize_bytes", "vm_swap_kb", "rss_anon_kb", "rss_file_kb",
    "minflt_total", "majflt_total", "minflt_per_s", "majflt_per_s",
    "vol_ctxt_total", "nonvol_ctxt_total", "vol_ctxt_per_s", "nonvol_ctxt_per_s",
    "read_bytes_total", "write_bytes_total", "read_bytes_per_s", "write_bytes_per_s",
    "syscr_per_s", "syscw_per_s",
    "blkio_delay_ticks_total", "blkio_delay_ms_per_s",
    "sched_run_ns_total", "sched_wait_ns_total", "sched_run_ms_per_s", "sched_wait_ms_per_s",
    "oom_score",
]


class ProcessCollector:
    def __init__(self, workload_cgroup_prefix: Optional[str] = None):
        self.prev: dict = {}
        self.prev_t: Optional[float] = None
        self.clk = os.sysconf("SC_CLK_TCK")
        self.wl_prefix = workload_cgroup_prefix

    def collect(self, ts_unix: float, sample_index: int) -> list[dict]:
        t = time.monotonic()
        dt = (t - self.prev_t) if self.prev_t is not None else None
        rows = []
        cur: dict = {}
        try:
            pids = [int(p) for p in os.listdir(PROC) if p.isdigit()]
        except OSError:
            return rows
        for pid in pids:
            base = f"{PROC}/{pid}"
            st_txt = read_text(f"{base}/stat")
            if not st_txt:
                continue
            st = procfs.parse_pid_stat(st_txt)
            if not st:
                continue
            status = procfs.parse_pid_status(read_text(f"{base}/status") or "")
            io_txt = read_text(f"{base}/io")
            io = procfs.parse_pid_io(io_txt) if io_txt else {}
            ss_txt = read_text(f"{base}/schedstat")
            ss = procfs.parse_pid_schedstat(ss_txt) if ss_txt else None
            cg_txt = read_text(f"{base}/cgroup") or ""
            cg = None
            for line in cg_txt.splitlines():
                if line.startswith("0::"):
                    cg = line[3:].strip()
            oom = read_text(f"{base}/oom_score")
            key = (pid, st["starttime"])
            rec = {
                "utime": st["utime"], "stime": st["stime"], "minflt": st["minflt"],
                "majflt": st["majflt"], "vol": status.get("voluntary_ctxt_switches"),
                "nonvol": status.get("nonvoluntary_ctxt_switches"),
                "rb": io.get("read_bytes"), "wb": io.get("write_bytes"),
                "syscr": io.get("syscr"), "syscw": io.get("syscw"),
                "blk": st.get("delayacct_blkio_ticks"),
                "run": ss["run_ns"] if ss else None, "wait": ss["wait_ns"] if ss else None,
            }
            cur[key] = rec
            p = self.prev.get(key) if dt else None

            def rate(k, scale=1.0):
                if p is None or rec[k] is None or p[k] is None or rec[k] < p[k]:
                    return None
                return (rec[k] - p[k]) / dt * scale

            ut = rate("utime", 100.0 / self.clk)
            stt = rate("stime", 100.0 / self.clk)
            rows.append({
                "ts_unix": ts_unix, "sample_index": sample_index, "pid": pid,
                "ppid": st["ppid"], "starttime_ticks": st["starttime"], "comm": st["comm"],
                "state": st["state"], "cgroup": cg,
                "is_aios_workload": (1 if (self.wl_prefix and cg and cg.startswith(self.wl_prefix)) else 0),
                "num_threads": st["num_threads"], "nice": st["nice"], "priority": st["priority"],
                "processor": st.get("processor"),
                "utime_ticks": st["utime"], "stime_ticks": st["stime"],
                "cpu_pct": None if ut is None or stt is None else ut + stt,
                "user_pct": ut, "system_pct": stt,
                "rss_kb": status.get("VmRSS"), "vsize_bytes": st["vsize"],
                "vm_swap_kb": status.get("VmSwap"), "rss_anon_kb": status.get("RssAnon"),
                "rss_file_kb": status.get("RssFile"),
                "minflt_total": st["minflt"], "majflt_total": st["majflt"],
                "minflt_per_s": rate("minflt"), "majflt_per_s": rate("majflt"),
                "vol_ctxt_total": rec["vol"], "nonvol_ctxt_total": rec["nonvol"],
                "vol_ctxt_per_s": rate("vol"), "nonvol_ctxt_per_s": rate("nonvol"),
                "read_bytes_total": rec["rb"], "write_bytes_total": rec["wb"],
                "read_bytes_per_s": rate("rb"), "write_bytes_per_s": rate("wb"),
                "syscr_per_s": rate("syscr"), "syscw_per_s": rate("syscw"),
                "blkio_delay_ticks_total": rec["blk"],
                "blkio_delay_ms_per_s": rate("blk", 1000.0 / self.clk),
                "sched_run_ns_total": rec["run"], "sched_wait_ns_total": rec["wait"],
                "sched_run_ms_per_s": rate("run", 1e-6), "sched_wait_ms_per_s": rate("wait", 1e-6),
                "oom_score": int(oom) if oom and oom.strip().lstrip("-").isdigit() else None,
            })
        self.prev, self.prev_t = cur, t
        return rows
