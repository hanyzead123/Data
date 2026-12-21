"""Workload worker processes (run as ``python -m aios.workers KIND PARAMS_JSON``).

Each worker first moves itself into its workload cgroup (before allocating
anything), then runs its loop until killed.  Workers whose intensity is a
duty cycle re-read it from a small control file on tmpfs (no disk I/O).

The workers only *generate* load.  They never report pressure: all
measurements come from the kernel via the collector.
"""

from __future__ import annotations

import json
import mmap
import os
import random
import signal
import sys
import time


def _join_cgroup(path: str) -> None:
    if path:
        try:
            with open(os.path.join(path, "cgroup.procs"), "w") as f:
                f.write(str(os.getpid()))
        except OSError as e:
            sys.stderr.write(f"worker: cannot join cgroup {path}: {e}\n")
            sys.exit(3)


class Duty:
    """Duty cycle read from a control file, refreshed every 0.5 s."""

    def __init__(self, ctl: str | None, default: float = 1.0):
        self.ctl = ctl
        self.value = default
        self.next = 0.0

    def get(self) -> float:
        now = time.monotonic()
        if self.ctl and now >= self.next:
            self.next = now + 0.5
            try:
                with open(self.ctl) as f:
                    self.value = max(0.0, min(1.0, float(f.read().strip() or self.value)))
            except (OSError, ValueError):
                pass
        return self.value


def duty_loop(step, duty: Duty, period: float = 0.1, rng: random.Random | None = None):
    """Run ``step()`` for duty*period then sleep the rest, forever."""
    rng = rng or random.Random()
    # random phase so parallel workers do not synchronise
    time.sleep(rng.random() * period)
    while True:
        d = duty.get()
        start = time.monotonic()
        busy_until = start + d * period
        if d > 0:
            while time.monotonic() < busy_until:
                step()
        rest = period - (time.monotonic() - start)
        if rest > 0:
            time.sleep(rest)


# ---------------------------------------------------------------- CPU
def cpu_spin(p):
    x = 0
    while True:
        for i in range(10000):
            x = (x * 1103515245 + 12345 + i) & 0xFFFFFFFF


def cpu_bursty(p):
    rng = random.Random(p.get("seed"))
    x = 0
    while True:
        end = time.monotonic() + rng.uniform(0.05, 0.6)
        while time.monotonic() < end:
            for i in range(2000):
                x = (x * 1103515245 + 12345 + i) & 0xFFFFFFFF
        time.sleep(rng.uniform(0.02, 0.25))


def cpu_ctxswitch(p):
    """Two processes ping-pong a byte through pipes with a little compute."""
    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    work = int(p.get("work", 200))
    pid = os.fork()
    if pid == 0:
        os.close(w1)
        os.close(r2)
        x = 0
        while True:
            if not os.read(r1, 1):  # parent gone -> exit
                os._exit(0)
            for i in range(work):
                x = (x + i) & 0xFFFF
            os.write(w2, b"x")
    os.close(r1)
    os.close(w2)
    x = 0
    while True:
        os.write(w1, b"x")
        if not os.read(r2, 1):
            os._exit(0)
        for i in range(work):
            x = (x + i) & 0xFFFF


# ---------------------------------------------------------------- memory
PAGE = mmap.PAGESIZE


def mem_anon_thrash(p):
    """Allocate an anonymous working set and write random pages forever.

    The workload cgroup's memory.high (set by the controller) below the
    working set forces reclaim/swap; touches then fault pages back in.
    """
    size = int(p["bytes"])
    rng = random.Random(p.get("seed"))
    m = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    npages = size // PAGE
    for i in range(npages):  # populate (real allocation)
        m[i * PAGE] = 1
    rand = rng.randrange
    while True:
        for _ in range(4096):
            m[rand(npages) * PAGE] = 2


def mem_alloc_churn(p):
    """Repeatedly map, populate and unmap chunks (fault / reclaim churn)."""
    chunk = int(p.get("chunk_bytes", 64 << 20))
    keep = int(p.get("bytes", 256 << 20)) // chunk or 1
    held = []
    while True:
        m = mmap.mmap(-1, chunk, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        for i in range(0, chunk, PAGE):
            m[i] = 1
        held.append(m)
        if len(held) > keep:
            held.pop(0).close()


def mem_pagecache(p):
    """Random buffered reads over a file larger than the cgroup's memory.high
    -> page-cache eviction and working-set refaults."""
    path = p["file"]
    rng = random.Random(p.get("seed"))
    fd = os.open(path, os.O_RDONLY)
    size = os.fstat(fd).st_size
    bs = 65536
    nblk = size // bs
    rand = rng.randrange
    while True:
        os.pread(fd, bs, rand(nblk) * bs)


# ---------------------------------------------------------------- disk I/O
def _aligned(n: int) -> mmap.mmap:
    return mmap.mmap(-1, n)  # page-aligned buffer usable with O_DIRECT


def io_rand_read_direct(p):
    path = p["file"]
    bs = int(p.get("block_size", 4096))
    rng = random.Random(p.get("seed"))
    duty = Duty(p.get("ctl"))
    flags = os.O_RDONLY | getattr(os, "O_DIRECT", 0)
    fd = os.open(path, flags)
    nblk = os.fstat(fd).st_size // bs
    buf = _aligned(bs)
    rand = rng.randrange

    def step():
        os.preadv(fd, [buf], rand(nblk) * bs)
    duty_loop(step, duty, rng=rng)


def io_rand_sync_write(p):
    path = p["file"]
    bs = int(p.get("block_size", 4096))
    rng = random.Random(p.get("seed"))
    duty = Duty(p.get("ctl"))
    flags = os.O_WRONLY | getattr(os, "O_DIRECT", 0) | getattr(os, "O_DSYNC", 0)
    fd = os.open(path, flags)
    nblk = os.fstat(fd).st_size // bs
    buf = _aligned(bs)
    buf.write(os.urandom(bs))
    rand = rng.randrange

    def step():
        os.pwritev(fd, [buf], rand(nblk) * bs)
    duty_loop(step, duty, rng=rng)


def io_seq_write_fsync(p):
    path = p["file"]
    rng = random.Random(p.get("seed"))
    duty = Duty(p.get("ctl"))
    fd = os.open(path, os.O_WRONLY)
    size = os.fstat(fd).st_size
    chunk = 1 << 20
    data = os.urandom(chunk)
    region = max(chunk, size // max(1, int(p.get("slots", 1))))
    start = (int(p.get("slot", 0)) * region) % max(chunk, size - region + 1)
    pos = [0]
    written = [0]

    def step():
        os.pwrite(fd, data, start + pos[0])
        pos[0] = (pos[0] + chunk) % region
        written[0] += chunk
        if written[0] >= 8 * chunk:
            os.fsync(fd)
            written[0] = 0
    duty_loop(step, duty, rng=rng)


KINDS = {
    "cpu_spin": cpu_spin, "cpu_bursty": cpu_bursty, "cpu_ctxswitch": cpu_ctxswitch,
    "mem_anon_thrash": mem_anon_thrash, "mem_alloc_churn": mem_alloc_churn,
    "mem_pagecache": mem_pagecache,
    "io_rand_read_direct": io_rand_read_direct, "io_rand_sync_write": io_rand_sync_write,
    "io_seq_write_fsync": io_seq_write_fsync,
}


def main(argv=None):
    argv = argv or sys.argv[1:]
    kind, params = argv[0], json.loads(argv[1])
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    _join_cgroup(params.get("cgroup", ""))
    if params.get("nice") is not None:
        try:
            os.nice(int(params["nice"]))
        except OSError:
            pass
    KINDS[kind](params)


if __name__ == "__main__":
    main()
