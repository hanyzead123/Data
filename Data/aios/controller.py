"""Adaptive closed-loop pressure controller.

One ``ResourceController`` per resource.  Every control interval it compares
the *measured* PSI stall share (EWMA-smoothed) with the set point of the
requested level and nudges the workload intensity (proportional control with
dead band = hysteresis and a step limit = gradual adjustment).  If the
workload saturates without reaching the level it switches to another family,
and finally records the target as unachievable — it never pretends.

The controller's outputs are logged as ``ctl_*`` / ``target_*`` columns,
which are *not* predictive features (see feature definitions).
"""

from __future__ import annotations

import random
import time
from typing import Optional

from .config import LEVEL_NAMES
from .labeling import level_coordinate, target_setpoint  # noqa: F401
from .workloads import make_workload


class ResourceController:
    def __init__(self, resource: str, families: list[str], cfg: dict, ctx: dict,
                 calibration: Optional[dict], rng: random.Random):
        self.r = resource
        self.cfg = cfg
        self.c = cfg["controller"]
        self.thr = cfg["labeling"]["thresholds"]
        self.ctx = ctx
        self.families = families
        self.calib = calibration or {}
        self.rng = rng
        self.wl = None
        self.target = 0
        self.ewma: Optional[float] = None       # smoothed PSI some %
        self.ewma_full: Optional[float] = None  # smoothed PSI full %
        self.coord: Optional[float] = None      # position on the level scale
        self.state = "off"
        self.sat_since: Optional[float] = None
        self.tried: list[str] = []
        self.last_step = 0.0
        self.episode_notes: list[dict] = []
        self.manual = False
        self.overshoot_since = None

    # ------------------------------------------------------------ helpers
    def measured(self, row: dict) -> tuple[Optional[float], Optional[float]]:
        if self.c["control_scope"] == "cgroup":
            pre = f"cg_{self.r}_psi_{self.r}"
        else:
            pre = f"psi_{self.r}"
        full = row.get(f"{pre}_full_pct") if not (self.r == "cpu" and self.c["control_scope"] == "system") else None
        return row.get(f"{pre}_some_pct"), full

    def capable_families(self, level: int) -> list[str]:
        """Families whose calibration reached ``level`` (all, if uncalibrated)."""
        if not self.calib:
            return list(self.families)
        ok = [f for f in self.families if self.calib.get(f, {}).get("max_level", 4) >= level]
        if ok:
            return ok
        # nothing reached it: order by best achieved level, still try
        return sorted(self.families, key=lambda f: -self.calib.get(f, {}).get("max_level", 0))

    def low_pressure_families(self, level):
        def score(f):
            pts = [p['coord_system'] for p in self.calib.get(f, {}).get('points', [])
                   if p.get('coord_system') is not None]
            return min((abs(v - (level + .5)) for v in pts), default=10)
        return sorted(self.capable_families(level), key=score)

    def initial_u(self, family: str, level: int) -> float:
        """Interpolate the calibration curve (u -> level coordinate) to the
        middle of the requested band; a first guess the feedback loop refines."""
        sp = level + 0.5
        pts = self.calib.get(family, {}).get("points") or []
        pts = sorted((p["u"], p["coord_system"]) for p in pts if p.get("coord_system") is not None)
        cap = self.family_cap(family)
        pts = [p for p in pts if p[0] <= cap + 1e-9]
        if not pts:
            return min(cap, 0.25 + 0.15 * level)
        prev_u, prev_v = 0.0, 0.0
        for u, v in pts:
            if v >= sp:
                if v == prev_v:
                    return u
                return prev_u + (sp - prev_v) * (u - prev_u) / (v - prev_v)
            prev_u, prev_v = u, v
        return pts[-1][0]

    def family_cap(self, family: str) -> float:
        """Upper end of the useful intensity range.  For a family whose
        calibrated pressure is not monotonic in u, going past the peak only
        lowers pressure, so the controller is limited to the peak."""
        pts = [p for p in self.calib.get(family, {}).get("points", []) if p.get("some_pct_system") is not None]
        if not pts or self.calib.get(family, {}).get("monotonic", True):
            return 1.0
        best = max(pts, key=lambda p: p["some_pct_system"])
        return max(0.1, float(best["u"]))

    def _start_family(self, family: str, u: float, now: float):
        if self.wl is not None:
            self.wl.stop()
        self.wl = make_workload(family, self.ctx)
        self.wl.family_cap = self.family_cap(family)
        self.wl.cap = self.wl.family_cap
        self.wl.u = max(0.0, min(self.wl.cap, u))
        self.wl.start()
        self.tried.append(family)
        self.sat_since = None
        self.ewma = self.ewma_full = self.coord = None

    # ------------------------------------------------------------ targets
    def set_target(self, level: int, now: float, family_hint: Optional[str] = None):
        prev = self.target
        self.target = level
        self.tried = []
        self.sat_since = None
        self.manual = False
        self.overshoot_since = None
        if level <= 0:
            if self.wl is not None:
                self.wl.stop()
                self.wl = None
            self.state = "off"
            return
        if self.wl is None or self.wl.family not in self.capable_families(level):
            fams = self.capable_families(level)
            fam = family_hint if family_hint in fams else (self.low_pressure_families(level)[0] if self.r == "memory" and level == 1 else self.rng.choice(fams))
            self._start_family(fam, self.initial_u(fam, level), now)
        else:
            # same family, new level: re-seed intensity from calibration if moving far
            self.tried = [self.wl.family]
            self.wl.cap = self.wl.family_cap  # a new episode lifts earlier safety caps
            if abs(level - prev) >= 2 or (self.r == "memory" and level == 1 and prev != level):
                self.wl.set_intensity(self.initial_u(self.wl.family, level))
        self.state = "tracking"
        self.last_step = now

    def set_manual(self, family: Optional[str], u: float, now: float):
        """Direct intensity command (calibration); bypasses feedback."""
        self.manual = True
        if family is None or u <= 0:
            if self.wl is not None:
                self.wl.stop()
                self.wl = None
            self.state = "off"
            return
        if self.wl is None or self.wl.family != family:
            self._start_family(family, u, now)
        else:
            self.wl.set_intensity(u)
        self.state = "manual"

    # ------------------------------------------------------------ loop
    def step(self, row: dict, now: float, safety_action: str) -> list[dict]:
        events = []
        m, mf = self.measured(row)
        a = self.c["ewma_alpha"]
        if m is not None:
            self.ewma = m if self.ewma is None else a * m + (1 - a) * self.ewma
        if mf is not None:
            self.ewma_full = mf if self.ewma_full is None else a * mf + (1 - a) * self.ewma_full
        self.coord = level_coordinate(self.r, self.ewma, self.ewma_full, self.thr)
        if self.wl is not None:
            for ev in self.wl.poll():
                ev["resource"] = self.r
                events.append(ev)
        if self.manual or self.target <= 0 or self.wl is None:
            return events
        if now - self.last_step < self.c["control_interval_s"] - 1e-6:
            return events
        self.last_step = now
        if self.coord is None:
            return events
        # error in level units, set point = middle of the requested band
        err = (self.target + 0.5) - self.coord
        lvl_now = min(4, int(self.coord))
        u = self.wl.u
        if abs(err) < self.c["deadband_levels"] or (lvl_now == self.target and abs(err) < 0.4):
            self.overshoot_since = None
            self.state = "holding"
            self.sat_since = None
            return events
        du = max(-self.c["max_step"], min(self.c["max_step"], self.c["gain_per_level"] * err))
        if self.r == "memory" and self.target == 1:
            du = max(-0.025, min(0.025, du * 0.25))
        if safety_action in ("hold", "reduce", "stop") and du > 0:
            du = 0.0
        new_u = self.wl.set_intensity(u + du)
        self.state = "tracking"
        # saturation: at the cap and still below the requested level
        saturated = new_u >= self.wl.cap - 1e-6 and (lvl_now or 0) < self.target
        if saturated:
            if self.sat_since is None:
                self.sat_since = now
            elif now - self.sat_since >= self.c["saturation_timeout_s"]:
                remaining = [f for f in self.capable_families(self.target) if f not in self.tried]
                if self.c["switch_families"] and remaining and self.wl.cap >= self.wl.family_cap - 1e-9:
                    nxt = self.rng.choice(remaining)
                    events.append({"type": "family_switch", "resource": self.r, "from": self.wl.family,
                                   "to": nxt, "target": LEVEL_NAMES[self.target],
                                   "measured_ewma_pct": self.ewma})
                    self._start_family(nxt, self.initial_u(nxt, self.target), now)
                    self.state = "switching"
                else:
                    if self.state != "saturated":
                        events.append({"type": "target_unachievable", "resource": self.r,
                                       "family": self.wl.family, "target": LEVEL_NAMES[self.target],
                                       "measured_ewma_pct": self.ewma, "u": new_u, "cap": self.wl.cap,
                                       "tried": list(self.tried)})
                    self.state = "saturated"
        else:
            self.sat_since = None
        if new_u <= 1e-6 and (lvl_now or 0) > self.target:
            self.state = "overshoot_uncontrolled"
            if self.r == "memory":
                if self.overshoot_since is None:
                    self.overshoot_since = now
                remaining = [f for f in self.low_pressure_families(self.target) if f not in self.tried]
                if (now - self.overshoot_since >= 12 and remaining
                        and self.c["switch_families"] and safety_action == "ok"
                        and self.wl.cap >= self.wl.family_cap - 1e-9):
                    nxt = remaining[0]
                    events.append({"type": "family_switch", "resource": self.r,
                                   "from": self.wl.family, "to": nxt,
                                   "reason": "persistent_overshoot", "target": LEVEL_NAMES[self.target]})
                    self._start_family(nxt, min(.025, self.initial_u(nxt, self.target)), now)
                    self.overshoot_since = None
                    self.state = "switching"
        else:
            self.overshoot_since = None
        return events

    def apply_safety(self, action: str, factor: float):
        if self.wl is None:
            return
        if action == "reduce":
            self.wl.cap = min(self.wl.cap, self.wl.u * factor)
            self.wl.set_intensity(self.wl.cap)
        elif action == "stop":
            self.wl.stop()
            self.wl = None
            self.state = "safety_stopped"

    def stop(self):
        if self.wl is not None:
            self.wl.stop()
            self.wl = None

    def columns(self) -> dict:
        r = self.r
        st = self.wl.state() if self.wl else {}
        return {
            f"target_{r}": self.target,
            f"ctl_{r}_family": st.get("family"),
            f"ctl_{r}_intensity": st.get("u", 0.0) if self.wl else 0.0,
            f"ctl_{r}_cap": self.wl.cap if self.wl else None,
            f"ctl_{r}_workers": st.get("workers", 0),
            f"ctl_{r}_duty": st.get("duty"),
            f"ctl_{r}_memory_high_bytes": st.get("memory_high_bytes"),
            f"ctl_{r}_setpoint_pct": target_setpoint(r, self.target, self.thr) if self.target else 0.0,
            f"ctl_{r}_measured_ewma_pct": self.ewma,
            f"ctl_{r}_level_coordinate": self.coord,
            f"ctl_{r}_state": self.state,
        }
