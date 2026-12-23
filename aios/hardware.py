"""Environment and hardware detection.

Detects the kernel, CPU, memory, swap, storage, PSI and cgroup support and
which kernel metrics exist, so workloads can be sized to the machine and so
every session records what it ran on.
"""

from __future__ import annotations

import hashlib
import os
import platform
import socket
from typing import Optional

from . import procfs
from .procfs import PROC, SYS, read_text

CGROUP_ROOT = os.environ.get("AIOS_CGROUP_ROOT", "/sys/fs/cgroup")


def _os_release() -> dict:
    out = {}
    txt = read_text("/etc/os-release") or ""
    for line in txt.splitlines():
        k, _, v = line.partition("=")
        if k:
            out[k] = v.strip('"')
    return out


def _cpu_model() -> Optional[str]:
    txt = read_text(f"{PROC}/cpuinfo") or ""
    for line in txt.splitlines():
        if line.lower().startswith(("model name", "hardware", "cpu model")):
            return line.partition(":")[2].strip()
    return None


def device_for_path(path: str) -> Optional[str]:
    """Whole-disk block device name that backs ``path`` (e.g. 'sdd')."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    major, minor = os.major(st.st_dev), os.minor(st.st_dev)
    link = f"{SYS}/dev/block/{major}:{minor}"
    try:
        real = os.path.realpath(link)
    except OSError:
        return None
    name = os.path.basename(real)
    parent = os.path.basename(os.path.dirname(real))
    # a partition's parent dir is the whole disk
    if os.path.exists(os.path.join(os.path.dirname(real), "partition")) or \
            os.path.exists(os.path.join(real, "partition")):
        return parent
    return name


def block_devices() -> list[dict]:
    devs = []
    base = f"{SYS}/block"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return devs
    for n in names:
        if not procfs.is_physical_disk(n):
            continue
        d = os.path.join(base, n)
        size_sectors = read_text(os.path.join(d, "size"))
        devs.append({
            "name": n,
            "dev": (read_text(os.path.join(d, "dev")) or "").strip(),
            "size_bytes": int(size_sectors) * 512 if size_sectors else None,
            "rotational": (read_text(os.path.join(d, "queue/rotational")) or "").strip() or None,
            "scheduler": (read_text(os.path.join(d, "queue/scheduler")) or "").strip() or None,
            "nr_requests": (read_text(os.path.join(d, "queue/nr_requests")) or "").strip() or None,
            "model": (read_text(os.path.join(d, "device/model")) or "").strip() or None,
        })
    return devs


def machine_id_hash() -> Optional[str]:
    """Stable anonymised machine id (sha256 of /etc/machine-id, truncated)."""
    mid = read_text("/etc/machine-id") or read_text("/var/lib/dbus/machine-id")
    if not mid:
        mid = socket.gethostname()
    return hashlib.sha256(mid.strip().encode()).hexdigest()[:16]


def detect_cgroup() -> dict:
    info = {"version": None, "root": CGROUP_ROOT, "controllers": [],
            "subtree_control": [], "writable": False, "self_path": None}
    ctrl = read_text(f"{CGROUP_ROOT}/cgroup.controllers")
    if ctrl is not None:
        info["version"] = 2
        info["controllers"] = ctrl.split()
        info["subtree_control"] = (read_text(f"{CGROUP_ROOT}/cgroup.subtree_control") or "").split()
        info["writable"] = os.access(f"{CGROUP_ROOT}/cgroup.subtree_control", os.W_OK)
    elif os.path.isdir(f"{CGROUP_ROOT}/cpu") or os.path.isdir(f"{CGROUP_ROOT}/memory"):
        info["version"] = 1
    txt = read_text(f"{PROC}/self/cgroup") or ""
    for line in txt.splitlines():
        if line.startswith("0::"):
            info["self_path"] = line[3:].strip()
    return info


def cpu_environment():
    from .cpu_environment import collect_cpu_environment
    return collect_cpu_environment(PROC, SYS, CGROUP_ROOT)


def detect(work_dir: Optional[str] = None, output_dir: Optional[str] = None) -> dict:
    mem = procfs.parse_meminfo(read_text(f"{PROC}/meminfo") or "")
    uname = platform.uname()
    psi = {}
    for r in ("cpu", "memory", "io"):
        t = read_text(f"{PROC}/pressure/{r}")
        psi[r] = t is not None and "total=" in t
    swaps = []
    for line in (read_text(f"{PROC}/swaps") or "").splitlines()[1:]:
        p = line.split()
        if len(p) >= 5:
            swaps.append({"name": p[0], "type": p[1], "size_kb": int(p[2]), "priority": int(p[4])})
    vmstat_keys = sorted(procfs.parse_kv_ints(read_text(f"{PROC}/vmstat") or "").keys())

    def fs(path):
        if not path:
            return None
        p = path
        while p and not os.path.exists(p):
            p = os.path.dirname(p)
        try:
            st = os.statvfs(p)
        except OSError:
            return None
        return {"path": path, "free_bytes": st.f_bavail * st.f_frsize,
                "total_bytes": st.f_blocks * st.f_frsize, "device": device_for_path(p)}

    available_files = {}
    for name in ("stat", "meminfo", "vmstat", "loadavg", "diskstats", "schedstat",
                 "pressure/cpu", "pressure/memory", "pressure/io", "self/schedstat"):
        available_files[name] = os.path.exists(f"{PROC}/{name}")

    virt = None
    rel = uname.release.lower()
    if "microsoft" in rel or "wsl" in rel:
        virt = "wsl2"
    elif os.path.exists("/proc/xen"):
        virt = "xen"
    else:
        hv = read_text(f"{SYS}/class/dmi/id/sys_vendor")
        if hv and any(x in hv for x in ("QEMU", "VMware", "innotek", "Microsoft", "Amazon", "Google")):
            virt = hv.strip()

    return {
        "hostname_hash": hashlib.sha256(socket.gethostname().encode()).hexdigest()[:16],
        "machine_id_hash": machine_id_hash(),
        "os": _os_release().get("PRETTY_NAME"),
        "kernel": uname.release,
        "kernel_version_string": uname.version,
        "arch": uname.machine,
        "virtualization": virt,
        "cpu_model": _cpu_model(),
        "cpu_environment": cpu_environment(),
        "logical_cpus": os.cpu_count(),
        "usable_cpus": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count(),
        "mem_total_kb": mem.get("MemTotal"),
        "mem_available_kb": mem.get("MemAvailable"),
        "swap_total_kb": mem.get("SwapTotal"),
        "swap_free_kb": mem.get("SwapFree"),
        "swaps": swaps,
        "page_size": os.sysconf("SC_PAGE_SIZE"),
        "clk_tck": os.sysconf("SC_CLK_TCK"),
        "block_devices": block_devices(),
        "psi": psi,
        "cgroup": detect_cgroup(),
        "proc_files": available_files,
        "vmstat_counters": vmstat_keys,
        "work_dir_fs": fs(work_dir),
        "output_dir_fs": fs(output_dir),
        "python": platform.python_version(),
        "is_root": os.geteuid() == 0,
    }
