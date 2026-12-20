"""Workload generation layer.

A ``Workload`` owns one *family* of worker processes for one resource and
maps a normalised intensity ``u`` in [0, 1] onto real knobs:

* CPU     — number of runnable worker processes (up to N x logical CPUs);
* memory  — the workload cgroup's ``memory.high`` relative to a fixed,
            really-allocated working set (overcommit ratio);
* disk    — worker count and duty cycle of synchronous / direct I/O.

``u`` is a controller command, never a measurement or a label.
"""

from __future__ import annotations

import json
import math
import os
import random
import signal
import subprocess
import sys
import time
from typing import Optional

PKG_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAMILY_RESOURCE = {
    "cpu_spin": "cpu", "cpu_ctxswitch": "cpu", "cpu_bursty": "cpu",
    "mem_anon_thrash": "memory", "mem_pagecache": "memory", "mem_alloc_churn": "memory",
    "io_rand_read_direct": "io", "io_rand_sync_write": "io", "io_seq_write_fsync": "io",
}


class WorkerPool:
    """Spawns and tracks worker subprocesses of one kind."""

    def __init__(self, kind: str, cgroup_path: str, event_cb, max_restarts: int = 5):
        self.kind = kind
        self.cgroup_path = cgroup_path
        self.procs: list[subprocess.Popen] = []
        self.event = event_cb
        self.restarts = 0
        self.max_restarts = max_restarts
        self.failures = 0
        self.params_for = None  # callable(index) -> params

    def _spawn(self, idx: int) -> subprocess.Popen:
        params = dict(self.params_for(idx))
        params["cgroup"] = self.cgroup_path
        env = dict(os.environ)
        env["PYTHONPATH"] = PKG_PARENT + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.Popen([sys.executable, "-m", "aios.workers", self.kind, json.dumps(params)],
                                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, start_new_session=True)

    def resize(self, n: int) -> None:
        n = max(0, int(n))
        while len(self.procs) < n:
            self.procs.append(self._spawn(len(self.procs)))
        while len(self.procs) > n:
            self._kill(self.procs.pop())

    def _kill(self, p: subprocess.Popen) -> None:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # includes forked children
        except OSError:
            pass
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    def poll(self) -> list[dict]:
        """Detect dead workers; restart within the restart budget."""
        events = []
        for i, p in enumerate(self.procs):
            rc = p.poll()
            if rc is None:
                continue
            err = ""
            try:
                err = (p.stderr.read() or b"").decode(errors="replace")[-500:]
            except Exception:
                pass
            self.failures += 1
            ev = {"type": "worker_exit", "kind": self.kind, "pid": p.pid, "returncode": rc,
                  "stderr_tail": err, "oom_suspected": rc == -signal.SIGKILL}
            if self.restarts < self.max_restarts:
                self.procs[i] = self._spawn(i)
                self.restarts += 1
                ev["restarted"] = True
            else:
                self.procs[i] = None
                ev["restarted"] = False
            events.append(ev)
        self.procs = [p for p in self.procs if p is not None]
        return events

    def stop(self) -> None:
        for p in self.procs:
            self._kill(p)
        self.procs = []

    @property
    def n(self) -> int:
        return len(self.procs)


class Workload:
    resource = ""

    def __init__(self, family: str, ctx: dict):
        self.family = family
        self.ctx = ctx
        self.u = 0.0
        self.family_cap = 1.0  # useful range of u (from calibration)
        self.cap = 1.0         # current cap = min(family cap, safety cap)
        self.running = False
        self.rng = random.Random(ctx.get("seed"))
        self.pool = WorkerPool(family, ctx["cgroup_paths"].get(self.resource, ""),
                               ctx["event"], ctx.get("max_restarts", 5))
        self.pool.params_for = self.params_for

    def params_for(self, idx: int) -> dict:
        return {"seed": self.rng.randrange(1 << 30)}

    def start(self) -> None:
        self.running = True
        self.ctx["event"]({"type": "workload_start", "family": self.family, "resource": self.resource})
        self.set_intensity(self.u)

    def set_intensity(self, u: float) -> float:
        self.u = max(0.0, min(self.cap, float(u)))
        if self.running:
            self.apply()
        return self.u

    def apply(self) -> None:
        raise NotImplementedError

    def poll(self) -> list[dict]:
        return self.pool.poll() if self.running else []

    def stop(self) -> None:
        if self.running:
            self.pool.stop()
            self.running = False
            self.release()
            self.ctx["event"]({"type": "workload_stop", "family": self.family, "resource": self.resource})

    def release(self) -> None:
        pass

    def state(self) -> dict:
        return {"family": self.family, "u": self.u, "workers": self.pool.n,
                "restarts": self.pool.restarts}


# ======================================================================= CPU
class CpuWorkload(Workload):
    resource = "cpu"

    def __init__(self, family, ctx):
        super().__init__(family, ctx)
        ncpu = ctx["hw"]["usable_cpus"] or 1
        self.max_workers = max(1, int(round(ncpu * ctx["cfg"]["workloads"]["cpu"]["max_workers_per_cpu"])))
        if family == "cpu_ctxswitch":  # each worker is a pair of processes
            self.max_workers = max(1, self.max_workers // 2)

    def apply(self):
        n = int(round(self.u * self.max_workers))
        self.pool.resize(n)

    def state(self):
        s = super().state()
        s["max_workers"] = self.max_workers
        return s


# ======================================================================= memory
class MemoryWorkload(Workload):
    resource = "memory"

    def __init__(self, family, ctx):
        super().__init__(family, ctx)
        mcfg = ctx["cfg"]["workloads"]["memory"]
        hw = ctx["hw"]
        total = hw["mem_total_kb"] * 1024
        swap_free = (hw.get("swap_free_kb") or 0) * 1024
        self.max_oc = float(mcfg["max_overcommit"])
        self.cg = ctx["cgroups"]
        if family == "mem_pagecache":
            self.ws = os.path.getsize(ctx["io_files"]["data"])
        else:
            ws = mcfg["working_set_frac"] * total
            # anon overflow beyond memory.high must fit comfortably in swap
            if swap_free > 0:
                ws = min(ws, 0.5 * swap_free / (1 - 1 / self.max_oc))
            self.ws = int(ws)
        self.workers = max(1, int(mcfg["workers"]))
        self.swap_available = swap_free > 0

    def params_for(self, idx):
        p = super().params_for(idx)
        if self.family == "mem_pagecache":
            p["file"] = self.ctx["io_files"]["data"]
        elif self.family == "mem_alloc_churn":
            p["bytes"] = self.ws // self.workers
            p["chunk_bytes"] = 64 << 20
        else:
            p["bytes"] = self.ws // self.workers
        return p

    def high_for(self, u: float) -> Optional[int]:
        if u <= 0:
            return None
        oc = 1.0 + u * (self.max_oc - 1.0)
        return int(self.ws / oc)

    def apply(self):
        # Workers stay alive for the whole episode: killing and re-spawning
        # them would re-allocate the working set and cause artificial
        # allocation storms.  u = 0 means "no memory.high limit".
        if self.pool.n == 0:
            if self.family == "mem_pagecache":
                # pages cached during preparation are charged to the
                # collector's cgroup; drop them so the workload owns its cache
                drop_file_cache(self.ctx["io_files"]["data"])
            self.pool.resize(self.workers)
        self._set_high(self.high_for(self.u))

    def _set_high(self, b: Optional[int]):
        if self.cg is not None and self.cg.available:
            self.cg.try_set("memory", "memory.high", "max" if b is None else str(max(b, 32 << 20)))

    def release(self):
        self._set_high(None)
        # give back swap-cache / page-cache still charged to the empty leaf so
        # the next episode starts from a clean state (recovery)
        if self.cg is not None and self.cg.available:
            cur = self.cg.get("memory", "memory.current")
            if cur and int(cur) > 0:
                self.cg.try_set("memory", "memory.reclaim", str(int(cur)))

    def state(self):
        s = super().state()
        s.update({"working_set_bytes": self.ws, "memory_high_bytes": self.high_for(self.u)})
        return s


# ======================================================================= I/O
class IoWorkload(Workload):
    resource = "io"

    def __init__(self, family, ctx):
        super().__init__(family, ctx)
        self.max_workers = int(ctx["cfg"]["workloads"]["io"]["max_workers"])
        self.ctl = os.path.join("/dev/shm" if os.path.isdir("/dev/shm") else ctx["session_dir"],
                                f"aios_{ctx['session_id']}_{family}.ctl")
        self.duty = 0.0
        self._write_ctl(0.0)

    def _write_ctl(self, d):
        tmp = self.ctl + ".tmp"
        with open(tmp, "w") as f:
            f.write(repr(d))
        os.replace(tmp, self.ctl)

    def params_for(self, idx):
        p = super().params_for(idx)
        p["ctl"] = self.ctl
        p["block_size"] = self.ctx["cfg"]["workloads"]["io"]["block_size"]
        if self.family == "io_rand_read_direct":
            p["file"] = self.ctx["io_files"]["data"]
        else:
            p["file"] = self.ctx["io_files"]["write"]
            p["slot"] = idx
            p["slots"] = self.max_workers
        return p

    def mapping(self, u: float) -> tuple[int, float]:
        if u <= 0:
            return 0, 0.0
        duty = min(1.0, 0.05 + 1.25 * u)
        n = max(1, int(round(u * u * self.max_workers)))
        return n, duty

    def apply(self):
        n, d = self.mapping(self.u)
        self.duty = d
        self._write_ctl(d)
        self.pool.resize(n)

    def release(self):
        self._write_ctl(0.0)

    def cleanup(self):
        for p in (self.ctl, self.ctl + ".tmp"):
            try:
                os.remove(p)
            except OSError:
                pass

    def state(self):
        s = super().state()
        s["duty"] = self.duty
        return s


def make_workload(family: str, ctx: dict) -> Workload:
    res = FAMILY_RESOURCE[family]
    cls = {"cpu": CpuWorkload, "memory": MemoryWorkload, "io": IoWorkload}[res]
    return cls(family, ctx)


# ======================================================================= preparation
def prepare_io_files(cfg: dict, hw: dict, event) -> dict:
    """Create (really written, not sparse) data files for I/O and page-cache
    workloads.  Sizes adapt to RAM and free disk space."""
    icfg = cfg["workloads"]["io"]
    wd = icfg["work_dir"]
    os.makedirs(wd, exist_ok=True)
    st = os.statvfs(wd)
    free = st.f_bavail * st.f_frsize
    total_mem = hw["mem_total_kb"] * 1024
    if icfg["file_size_mb"]:
        size = int(icfg["file_size_mb"]) << 20
    else:
        size = int(max(1 << 30, cfg["workloads"]["memory"]["pagecache_file_frac"] * total_mem))
    reserve = max(cfg["safety"]["disk_free_min_mb"] << 20, free * cfg["safety"]["disk_free_min_pct"] / 100)
    budget = max(0, free - reserve)
    wsize = min(512 << 20, size // 4)
    if size + wsize > 0.5 * budget:
        scale = 0.5 * budget / (size + wsize)
        size, wsize = int(size * scale), int(wsize * scale)
    size -= size % (1 << 20)
    wsize -= wsize % (1 << 20)
    if size < (64 << 20):
        raise RuntimeError(f"not enough free disk space in {wd} for I/O workloads")
    files = {"data": os.path.join(wd, "data.bin"), "write": os.path.join(wd, "write.bin")}
    t0 = time.monotonic()
    for key, sz in (("data", size), ("write", wsize)):
        path = files[key]
        if os.path.exists(path) and os.path.getsize(path) == sz:
            continue
        chunk = os.urandom(1 << 20)
        with open(path, "wb") as f:
            for _ in range(sz >> 20):
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
    event({"type": "io_files_prepared", "data_bytes": size, "write_bytes": wsize,
           "seconds": time.monotonic() - t0, "work_dir": wd})
    return files


def drop_file_cache(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        os.close(fd)
    except (OSError, AttributeError):
        pass
