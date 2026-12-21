"""Pressure schedules: what the controller is *asked* to do, and when.

A schedule is a list of phases ``{"start_s", "duration_s", "kind",
"targets": {resource: level}, "episode_id", "group_id"}`` that exactly covers
the session duration.  Generated schedules are seeded (reproducible) and
varied: holds at every level, stepwise ramps up and down, short spikes and
recovery periods, in a different order for each seed.
"""

from __future__ import annotations

import random

from .config import LEVEL_NAMES, RESOURCES


def _lvl(v) -> int:
    if isinstance(v, str):
        return LEVEL_NAMES.index(v.lower())
    return int(v)


def _resources(category: str) -> list[str]:
    return RESOURCES if category == "mixed" else ([] if category == "idle" else [category])


def _targets(category: str, level_or_map) -> dict:
    if isinstance(level_or_map, dict):
        t = {r: 0 for r in RESOURCES}
        t.update({r: _lvl(v) for r, v in level_or_map.items()})
        return t
    t = {r: 0 for r in RESOURCES}
    for r in _resources(category):
        t[r] = _lvl(level_or_map)
    return t


def build_schedule(cfg: dict, seed: int) -> list[dict]:
    category = cfg["session"]["category"]
    total = float(cfg["session"]["duration_s"])
    sc = cfg["schedule"]
    if category == "idle":
        raw = [{"kind": "hold", "duration_s": total, "targets": _targets(category, 0)}]
    elif sc["mode"] == "explicit" and sc["phases"]:
        raw = []
        t = 0.0
        while t < total:
            for ph in sc["phases"]:
                tg = ph.get("targets", ph.get("target", 0))
                raw.append({"kind": ph.get("kind", "hold"), "duration_s": float(ph["duration_s"]),
                            "targets": _targets(category, tg)})
                t += float(ph["duration_s"])
                if t >= total:
                    break
    elif sc.get("balance", {}).get("enabled", False) and sc["mode"] == "generated":
        raw = _balanced(cfg, random.Random(seed))
    else:
        raw = _generate(category, total, sc, random.Random(seed))
    return _finalize(raw, total)


def _balanced(cfg, rng):
    category = cfg["session"]["category"]
    total = float(cfg["session"]["duration_s"])
    sc = cfg["schedule"]
    # Reserve half the budget for initial coverage, the rest for feedback
    # and varied original workloads. Short sessions remain best effort.
    hold = max(float(sc["balance"]["min_hold_s"]),
               float(cfg["labeling"]["stabilization_s"]) + float(cfg["labeling"]["sustained_window_s"]))
    d = min(max(hold, total / 10), total / 6)
    levels = list(range(1, 5))
    rng.shuffle(levels)
    if category in ('memory', 'mixed'):
        # Seek low pressure before heavy reclaim leaves residual pressure.
        levels.remove(1)
        levels.insert(0, 1)
    raw = [{"kind": "baseline" if l == 0 else "hold", "duration_s": d,
            "targets": _targets(category, l)} for l in [0] + levels]
    remaining = total - 5*d
    recovery = min(float(sc["recovery_s"]), remaining / 3)
    budget = remaining - recovery
    # Keep a portion for the existing ramps/spikes/shift generator when feasible.
    varied = budget / 3 if budget >= 3*hold else 0
    adaptive = budget - varied
    adaptive_hold = max(hold, 60) if category in ("memory", "mixed") else hold
    n = max(1, int(adaptive / adaptive_hold))
    for i in range(n):
        raw.append({"kind": "balance_hold", "duration_s": adaptive/n,
                    "targets": _targets(category, levels[i % 4])})
    if varied >= 1:
        raw.extend(_generate(category, varied, sc, rng))
    raw.append({"kind": "recovery", "duration_s": recovery, "targets": _targets(category, 0)})
    return raw


def _finalize(raw: list[dict], total: float) -> list[dict]:
    out, t = [], 0.0
    gid = 0
    for i, ph in enumerate(raw):
        if t >= total - 1e-9:
            break
        d = min(ph["duration_s"], total - t)
        if d < 1:
            break
        p = dict(ph)
        p["start_s"] = t
        p["duration_s"] = d
        p["episode_id"] = len(out)
        p["group_id"] = p.get("group", gid)
        p.pop("group", None)
        out.append(p)
        t += d
        gid += 1
    # absorb a tiny remainder into the last phase
    if out and total - t > 1e-9:
        out[-1]["duration_s"] += total - t
    return out


def _generate(category: str, total: float, sc: dict, rng: random.Random) -> list[dict]:
    lo, hi = float(sc["min_episode_s"]), float(sc["max_episode_s"])
    # very short sessions: scale episode lengths down so every level fits
    if total < 6 * lo:
        lo = max(10.0, total / 8)
        hi = max(lo, total / 5)
    spike = float(sc["spike_s"])
    recov = min(float(sc["recovery_s"]), max(10.0, lo))
    res = _resources(category)
    coverage = {l: 0.0 for l in range(5)}
    phases: list[dict] = []
    t = 0.0
    gid = [0]

    def add(kind, targets, d, group=None):
        nonlocal t
        phases.append({"kind": kind, "targets": targets, "duration_s": d,
                       "group": gid[0] if group is None else group})
        t += d
        for r in res:
            coverage[targets[r]] += d
        if group is None:
            gid[0] += 1

    def mixed_targets(level, dominant=None):
        """Simultaneous pressure: usually 2-3 resources, one dominant."""
        tg = {r: 0 for r in RESOURCES}
        k = rng.choices([1, 2, 3], weights=[1 - sc["mixed_resource_prob"], sc["mixed_resource_prob"] * 0.6,
                                            sc["mixed_resource_prob"] * 0.4])[0]
        dom = dominant or rng.choice(RESOURCES)
        others = [r for r in RESOURCES if r != dom]
        rng.shuffle(others)
        tg[dom] = level
        for r in others[:k - 1]:
            tg[r] = rng.randint(1, max(1, level))
        return tg

    def targets_for(level):
        return mixed_targets(level) if category == "mixed" and level > 0 else _targets(category, level)

    # baseline
    add("baseline", _targets(category, 0), min(rng.uniform(lo, hi), max(15.0, 0.12 * total)))
    blocks = ["hold", "hold", "hold"]
    if sc["include_ramps"]:
        blocks += ["ramp_up", "ramp_down"]
    if sc["include_spikes"]:
        blocks.append("spike")
    if category == "mixed":
        blocks += ["shift", "shift"]  # changing bottlenecks
    while t < total:
        kind = rng.choice(blocks)
        # prefer the least covered non-normal level
        lvls = sorted(range(1, 5), key=lambda l: (coverage[l], rng.random()))
        level = lvls[0] if rng.random() < 0.7 else rng.randint(1, 4)
        if kind == "hold":
            add("hold", targets_for(level), rng.uniform(lo, hi))
            if level >= 3 and rng.random() < 0.6:
                add("recovery", _targets(category, 0), recov)
        elif kind in ("ramp_up", "ramp_down"):
            a, b = sorted(rng.sample(range(0, 5), 2))
            if b - a < 2:
                a, b = max(0, b - 2), max(b, a + 2)
                b = min(b, 4)
            steps = list(range(a, b + 1))
            if kind == "ramp_down":
                steps.reverse()
            step_d = max(10.0, rng.uniform(lo, hi) / 2)
            g = gid[0]
            for l in steps:
                add(kind, targets_for(l), step_d, group=g)
            gid[0] += 1
        elif kind == "shift":
            # the dominant resource rotates while overall pressure stays up
            order = list(RESOURCES)
            rng.shuffle(order)
            step_d = max(10.0, rng.uniform(lo, hi) / 2)
            g = gid[0]
            for dom in order:
                add("shift", mixed_targets(max(2, level), dominant=dom), step_d, group=g)
            gid[0] += 1
        else:  # spike: sudden short high/critical burst from a lower level
            base = rng.randint(0, 1)
            peak = rng.randint(3, 4)
            g = gid[0]
            add("pre_spike", targets_for(base), max(10.0, lo / 2), group=g)
            add("spike", targets_for(peak), spike, group=g)
            add("post_spike", targets_for(base), max(10.0, lo / 2), group=g)
            gid[0] += 1
    # end in recovery to normal
    phases.append({"kind": "recovery", "targets": _targets(category, 0), "duration_s": recov, "group": gid[0]})
    # make sure the final recovery is inside the session: trim from the end
    final = phases.pop()
    acc, kept = 0.0, []
    for p in phases:
        if acc + p["duration_s"] > total - final["duration_s"]:
            rem = total - final["duration_s"] - acc
            if rem >= 10:
                q = dict(p)
                q["duration_s"] = rem
                kept.append(q)
                acc += rem
            break
        kept.append(p)
        acc += p["duration_s"]
    final["duration_s"] = total - acc
    kept.append(final)
    return kept


def describe(schedule: list[dict]) -> str:
    lines = []
    for p in schedule:
        tg = ", ".join(f"{r}={LEVEL_NAMES[l]}" for r, l in p["targets"].items() if l) or "all normal"
        m, s = divmod(int(p["start_s"]), 60)
        lines.append(f"{m:02d}:{s:02d} +{p['duration_s']:6.1f}s  {p['kind']:<10} {tg}")
    return "\n".join(lines)
