"""cgroup v2 management for workload isolation and per-workload pressure.

Layout created per session::

    /sys/fs/cgroup/aios-<sid>/
        collector/              the collector process (protected)
        workload/               aggregate of all generated load
            cpu/  memory/  io/  one leaf per resource

PSI propagates up the hierarchy, so a task stalled in ``workload/memory``
is also counted in system-wide ``/proc/pressure/memory``.  The per-leaf
``*.pressure`` files give workload-specific (cgroup-local) pressure.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from . import procfs
from .hardware import CGROUP_ROOT
from .procfs import read_text

LEAVES = ("cpu", "memory", "io")


class CgroupError(RuntimeError):
    pass


def _write(path: str, value: str) -> None:
    with open(path, "w") as f:
        f.write(value)


class CgroupManager:
    def __init__(self, session_id: str, log=None):
        self.base = os.path.join(CGROUP_ROOT, f"aios-{session_id}")
        self.available = False
        self.controllers: list[str] = []
        self.original_cgroup: Optional[str] = None
        self.log = log or (lambda *a, **k: None)
        self.errors: list[str] = []

    # ------------------------------------------------------------ paths
    def path(self, name: str) -> str:
        if name == "collector":
            return os.path.join(self.base, "collector")
        if name == "workload":
            return os.path.join(self.base, "workload")
        return os.path.join(self.base, "workload", name)

    # ------------------------------------------------------------ setup
    def setup(self, collector_cpu_weight: int = 1000, collector_memory_min_mb: int = 64,
              memory_max_bytes: Optional[int] = None) -> bool:
        root_ctrl = (read_text(f"{CGROUP_ROOT}/cgroup.controllers") or "").split()
        if not root_ctrl:
            self.errors.append("cgroup v2 not mounted")
            return False
        want = [c for c in ("cpu", "memory", "io") if c in root_ctrl]
        try:
            # enable controllers down the tree: root -> base -> workload
            for c in want:
                self._enable(CGROUP_ROOT, c)
            os.makedirs(self.base, exist_ok=True)
            for c in want:
                self._enable(self.base, c)
            os.makedirs(self.path("collector"), exist_ok=True)
            os.makedirs(self.path("workload"), exist_ok=True)
            for c in want:
                self._enable(self.path("workload"), c)
            for leaf in LEAVES:
                os.makedirs(self.path(leaf), exist_ok=True)
        except OSError as e:
            self.errors.append(f"cgroup setup failed: {e}")
            return False
        self.controllers = (read_text(os.path.join(self.path("workload"), "cgroup.subtree_control")) or "").split()
        self.available = True
        # protect the collector
        if "cpu" in self.controllers:
            self.try_set("collector", "cpu.weight", str(collector_cpu_weight))
            self.try_set("workload", "cpu.weight", "100")
        if "memory" in self.controllers:
            self.try_set("collector", "memory.min", str(collector_memory_min_mb * 1024 * 1024))
            if memory_max_bytes:
                # hard bound: OOM happens inside the workload, not system-wide
                self.try_set("workload", "memory.max", str(int(memory_max_bytes)))
            self.try_set("workload", "memory.oom.group", "0")
        return True

    def _enable(self, path: str, ctrl: str) -> None:
        cur = (read_text(os.path.join(path, "cgroup.subtree_control")) or "").split()
        if ctrl in cur:
            return
        try:
            _write(os.path.join(path, "cgroup.subtree_control"), f"+{ctrl}")
        except OSError as e:
            self.errors.append(f"enable {ctrl} at {path}: {e}")

    def try_set(self, name: str, fname: str, value: str) -> bool:
        try:
            _write(os.path.join(self.path(name), fname), value)
            return True
        except OSError as e:
            self.errors.append(f"set {name}/{fname}={value}: {e}")
            return False

    def get(self, name: str, fname: str) -> Optional[str]:
        return read_text(os.path.join(self.path(name), fname))

    def add_pid(self, name: str, pid: int) -> bool:
        try:
            _write(os.path.join(self.path(name), "cgroup.procs"), str(pid))
            return True
        except OSError as e:
            self.errors.append(f"add pid {pid} to {name}: {e}")
            return False

    def move_self_to_collector(self) -> None:
        txt = read_text("/proc/self/cgroup") or ""
        for line in txt.splitlines():
            if line.startswith("0::"):
                self.original_cgroup = line[3:].strip()
        if self.available:
            self.add_pid("collector", os.getpid())

    def pids(self, name: str) -> list[int]:
        txt = self.get(name, "cgroup.procs") or ""
        return [int(x) for x in txt.split()]

    # ------------------------------------------------------------ metrics
    def metrics(self, name: str) -> dict:
        """Raw cgroup counters for one group; missing files -> key absent."""
        out: dict = {}
        p = self.path(name)
        for res in ("cpu", "memory", "io"):
            t = read_text(os.path.join(p, f"{res}.pressure"))
            if t:
                out[f"psi_{res}"] = procfs.parse_psi(t)
        t = read_text(os.path.join(p, "cpu.stat"))
        if t:
            out["cpu_stat"] = procfs.parse_kv_ints(t)
        t = read_text(os.path.join(p, "memory.current"))
        if t:
            out["memory_current"] = int(t)
        t = read_text(os.path.join(p, "memory.swap.current"))
        if t:
            out["memory_swap_current"] = int(t)
        t = read_text(os.path.join(p, "memory.stat"))
        if t:
            out["memory_stat"] = procfs.parse_kv_ints(t)
        t = read_text(os.path.join(p, "memory.events"))
        if t:
            out["memory_events"] = procfs.parse_kv_ints(t)
        t = read_text(os.path.join(p, "io.stat"))
        if t is not None:
            out["io_stat"] = procfs.parse_io_stat(t)
        t = read_text(os.path.join(p, "memory.high"))
        if t:
            # -1 encodes "max" (no limit) so it is distinguishable from missing
            out["memory_high"] = -1 if t.strip() == "max" else int(t)
        t = read_text(os.path.join(p, "cgroup.procs"))
        if t is not None:
            out["nprocs"] = len(t.split())
        return out

    # ------------------------------------------------------------ teardown
    def kill(self, name: str) -> None:
        p = os.path.join(self.path(name), "cgroup.kill")
        if os.path.exists(p):
            try:
                _write(p, "1")
                return
            except OSError:
                pass
        import signal
        for pid in self.pids(name):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def teardown(self) -> None:
        if not self.available:
            return
        # move ourselves back out so the tree can be removed
        target = os.path.join(CGROUP_ROOT, (self.original_cgroup or "/").lstrip("/"))
        try:
            _write(os.path.join(target, "cgroup.procs"), str(os.getpid()))
        except OSError:
            try:
                _write(os.path.join(CGROUP_ROOT, "cgroup.procs"), str(os.getpid()))
            except OSError as e:
                self.errors.append(f"could not leave collector cgroup: {e}")
        for leaf in LEAVES:
            self.kill(leaf)
        deadline = time.time() + 5
        order = [self.path(l) for l in LEAVES] + [self.path("workload"), self.path("collector"), self.base]
        for d in order:
            while True:
                try:
                    os.rmdir(d)
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    if time.time() > deadline:
                        self.errors.append(f"could not remove {d}")
                        break
                    time.sleep(0.1)
