"""Pressure labelling engine.

Labels are a pure function of *measured* PSI percentages and the versioned
threshold policy in the config.  The engine never sees workload targets or
controller intensities, so a requested level can never leak into a label.

Per resource and scope (system / cgroup) it produces:

* instantaneous label  — from the PSI stall share over the last sample
  interval (delta of the kernel ``total`` counter / elapsed time);
* sustained label      — from the mean of the instantaneous share over the
  last ``sustained_window_s / interval`` samples; missing until the window
  is full, or when it contains a missing value or a sampling gap.

``level = max(level(some), level(full))`` for resources that define both.
The overall system label is the maximum of the resource labels.
"""

from __future__ import annotations

from collections import deque
from typing import Optional

from .config import LEVEL_NAMES, RESOURCES


def level_for(value: Optional[float], bounds: list[float]) -> Optional[int]:
    if value is None:
        return None
    lvl = 0
    for i, b in enumerate(bounds):
        if value >= b:
            lvl = i + 1
    return lvl


def classify(resource: str, some: Optional[float], full: Optional[float], thresholds: dict) -> Optional[int]:
    t = thresholds[resource]
    levels = []
    if "some" in t:
        levels.append(level_for(some, t["some"]))
    if "full" in t:
        levels.append(level_for(full, t["full"]))
    levels = [l for l in levels if l is not None]
    if not levels:
        return None
    # a missing "some" reading cannot be overruled by "full" alone being low
    if some is None and "some" in t:
        return None
    return max(levels)


def level_coordinate(resource: str, some: Optional[float], full: Optional[float], thresholds: dict) -> Optional[float]:
    """Continuous position on the level scale (0..5) consistent with
    ``classify``: ``floor(coordinate) == classify(...)`` (capped at 4).

    Each PSI kind is mapped piecewise-linearly through its thresholds
    (0 -> 0, b1 -> 1, ..., b4 -> 4, 100% -> 5) and the maximum is taken,
    exactly like the label.  Used only by the controller.
    """
    if some is None:
        return None
    t = thresholds[resource]
    coords = []
    for kind, v in (("some", some), ("full", full)):
        if kind not in t or v is None:
            continue
        knots = [0.0] + list(t[kind]) + [100.0]
        v = max(0.0, min(100.0, v))
        for i in range(5):
            lo, hi = knots[i], knots[i + 1]
            if v < hi or i == 4:
                coords.append(i + (v - lo) / (hi - lo) if hi > lo else float(i))
                break
    return max(coords) if coords else None


def target_setpoint(resource: str, level: int, thresholds: dict) -> float:
    """Controller set point (percent 'some') in the middle of a level band."""
    b = thresholds[resource]["some"]
    if level <= 0:
        return 0.0
    lo = b[level - 1]
    hi = b[level] if level < len(b) else min(100.0, lo + max(20.0, (100 - lo) / 2))
    return (lo + hi) / 2.0


class _Window:
    """Last N samples (N = window_s / interval).

    The mean is missing until N samples exist, if any of them is missing, or
    if the N samples span noticeably more time than N intervals (a sampling
    gap) — sustained labels are never computed over incomplete evidence.
    """

    def __init__(self, seconds: float, interval: float):
        self.n = max(1, int(round(seconds / interval)))
        self.max_span = (self.n - 1) * interval + 0.5 * interval
        self.buf: deque = deque(maxlen=self.n)

    def add(self, t: float, v: Optional[float]):
        self.buf.append((t, v))

    def mean(self) -> Optional[float]:
        if len(self.buf) < self.n:
            return None
        if self.buf[-1][0] - self.buf[0][0] > self.max_span:
            return None
        vals = [v for _, v in self.buf]
        if any(v is None for v in vals):
            return None
        return sum(vals) / len(vals)


class Labeler:
    SCOPES = ("system", "cgroup")

    def __init__(self, cfg: dict):
        lab = cfg["labeling"]
        self.thresholds = lab["thresholds"]
        self.window_s = float(lab["sustained_window_s"])
        self.primary = lab["primary_scope"]
        self.interval = float(cfg["sampling"]["interval_s"])
        self.windows = {(r, s, k): _Window(self.window_s, self.interval)
                        for r in RESOURCES for s in self.SCOPES for k in ("some", "full")}
        self.prev_overall: Optional[int] = None
        self.prev_res: dict = {}

    def label(self, t: float, row: dict) -> dict:
        """Compute label columns from the measured pct columns of ``row``."""
        out: dict = {}
        for scope in self.SCOPES:
            prefix = "psi" if scope == "system" else "cg_workload_psi"
            for r in RESOURCES:
                some = row.get(f"{prefix}_{r}_some_pct")
                full = row.get(f"{prefix}_{r}_full_pct")
                if r == "cpu" and scope == "system":
                    full = None  # undefined at system level for CPU
                self.windows[(r, scope, "some")].add(t, some)
                self.windows[(r, scope, "full")].add(t, full)
                ms = self.windows[(r, scope, "some")].mean()
                mf = self.windows[(r, scope, "full")].mean()
                out[f"label_{r}_{scope}_inst"] = classify(r, some, full, self.thresholds)
                out[f"label_{r}_{scope}_sustained"] = classify(r, ms, mf, self.thresholds)
                out[f"psi_{r}_{scope}_some_sustained_pct"] = ms
                out[f"psi_{r}_{scope}_full_sustained_pct"] = mf
        # primary labels
        p = self.primary
        for r in RESOURCES:
            out[f"label_{r}"] = out[f"label_{r}_{p}_sustained"]
            out[f"label_{r}_inst"] = out[f"label_{r}_{p}_inst"]
        res_l = [out[f"label_{r}"] for r in RESOURCES]
        out["label_overall"] = None if any(v is None for v in res_l) else max(res_l)
        inst = [out[f"label_{r}_inst"] for r in RESOURCES]
        out["label_overall_inst"] = None if any(v is None for v in inst) else max(inst)
        if out["label_overall"] is not None:
            out["label_dominant_resource"] = RESOURCES[res_l.index(max(res_l))] if max(res_l) > 0 else "none"
        else:
            out["label_dominant_resource"] = None
        # transitions of the primary sustained labels
        trans = []
        for r in RESOURCES:
            cur = out[f"label_{r}"]
            prev = self.prev_res.get(r)
            if cur is not None and prev is not None and cur != prev:
                trans.append((r, prev, cur))
            if cur is not None:
                self.prev_res[r] = cur
        cur = out["label_overall"]
        if cur is not None and self.prev_overall is not None and cur != self.prev_overall:
            trans.append(("overall", self.prev_overall, cur))
        if cur is not None:
            self.prev_overall = cur
        out["_transitions"] = trans
        out["label_name_overall"] = LEVEL_NAMES[cur] if cur is not None else None
        return out
