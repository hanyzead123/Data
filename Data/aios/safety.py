"""Safety controller.

Evaluated on every primary sample from the *measured* row.  Returns an
action for the session to apply:

* ``ok``      — nothing to do;
* ``hold``    — do not increase intensity (approaching a limit);
* ``reduce``  — multiply all intensities by ``reduce_factor`` and cap them;
* ``stop``    — kill every workload immediately (emergency).

Safety is never relaxed to reach a pressure level.  Hard limits that do not
depend on this loop are also installed: ``memory.max`` on the workload
cgroup (OOM stays inside the experiment) and disk budgets for work files.
"""

from __future__ import annotations

import os
import time


class SafetyController:
    def __init__(self, cfg: dict, hw: dict, work_dir: str | None):
        self.s = cfg["safety"]
        self.hw = hw
        self.work_dir = work_dir
        self.strikes = 0
        self.last_oom = None
        self.cooldown_until = 0.0
        self.events = 0

    def evaluate(self, row: dict, lateness: float) -> tuple[str, list[str]]:
        s = self.s
        reasons_stop, reasons_reduce, reasons_hold = [], [], []
        total = row.get("mem_memtotal_kb") or self.hw.get("mem_total_kb")
        avail = row.get("mem_memavailable_kb")
        if avail is not None and total:
            floor = max(s["mem_available_min_pct"] / 100 * total, s["mem_available_min_mb"] * 1024)
            if avail < 0.5 * floor:
                reasons_stop.append(f"MemAvailable {avail // 1024} MiB < half floor {int(floor) // 1024} MiB")
            elif avail < floor:
                reasons_reduce.append(f"MemAvailable {avail // 1024} MiB < floor {int(floor) // 1024} MiB")
            elif avail < 1.5 * floor:
                reasons_hold.append("MemAvailable near floor")
        st, sf = row.get("mem_swaptotal_kb"), row.get("mem_swapfree_kb")
        if st:
            used_pct = (st - sf) / st * 100
            if used_pct > min(98.0, s["swap_used_max_pct"] + 8):
                reasons_stop.append(f"swap used {used_pct:.0f}%")
            elif used_pct > s["swap_used_max_pct"]:
                reasons_reduce.append(f"swap used {used_pct:.0f}%")
            elif used_pct > s["swap_used_max_pct"] - 10:
                reasons_hold.append("swap near limit")
        if self.work_dir:
            try:
                v = os.statvfs(self.work_dir)
                free = v.f_bavail * v.f_frsize
                tot = v.f_blocks * v.f_frsize
                floor = max(s["disk_free_min_mb"] << 20, tot * s["disk_free_min_pct"] / 100)
                if free < floor:
                    reasons_stop.append(f"disk free {free >> 20} MiB < {int(floor) >> 20} MiB")
            except OSError:
                pass
        oom = row.get("vm_oom_kill_total")
        cg_oom = row.get("cg_workload_memevt_oom_kill_total")
        cur = (oom or 0) + (cg_oom or 0)
        if self.last_oom is not None and cur > self.last_oom:
            reasons_reduce.append("OOM kill observed")
        self.last_oom = cur
        if lateness > s["max_sample_lateness_s"]:
            self.strikes += 1
        else:
            self.strikes = max(0, self.strikes - 1)
        if self.strikes >= s["lateness_strikes"]:
            reasons_reduce.append(f"collector unresponsive (lateness {lateness:.2f}s)")
            self.strikes = 0
        now = time.monotonic()
        if reasons_stop:
            self.cooldown_until = now + s["cooldown_s"]
            return "stop", reasons_stop
        if reasons_reduce:
            self.cooldown_until = now + s["cooldown_s"]
            return "reduce", reasons_reduce
        if reasons_hold or now < self.cooldown_until:
            return "hold", reasons_hold or ["cooldown after safety action"]
        return "ok", []
