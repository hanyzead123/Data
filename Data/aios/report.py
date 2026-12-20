"""Experiment report: summarise sessions and compare repeated runs.

    python -m aios report OUT.md SESSION_DIR [SESSION_DIR ...]

Everything is read back from the stored datasets; nothing is re-measured.
"""

from __future__ import annotations

import json
import os
from collections import defaultdict

from .config import LEVEL_NAMES
from .storage import read_table


def _load(d):
    meta = json.load(open(os.path.join(d, "session.json")))
    val = json.load(open(os.path.join(d, "validation_report.json")))
    eps = read_table(d, "episodes") if any(os.path.exists(os.path.join(d, f"episodes.{x}"))
                                           for x in ("parquet", "csv", "csv.zst")) else []
    cal = None
    if os.path.exists(os.path.join(d, "calibration.json")):
        cal = json.load(open(os.path.join(d, "calibration.json")))
    sr = json.load(open(os.path.join(d, "storage_report.json")))
    return meta, val, eps, cal, sr


def _f(v, n=1):
    return "–" if v is None else f"{v:.{n}f}"


def build_report(dirs: list[str]) -> str:
    out = ["# AIOS experiment report", ""]
    sessions = []
    for d in sorted(dirs):
        try:
            sessions.append((d,) + _load(d))
        except FileNotFoundError as e:
            out.append(f"- skipped {d}: {e}")
    host = sessions[0][1]["hardware"] if sessions else {}
    out += ["## Environment", "",
            f"- kernel `{host.get('kernel')}`, virtualization: {host.get('virtualization')}",
            f"- {host.get('logical_cpus')} logical CPUs, {(host.get('mem_total_kb') or 0) // 1024} MiB RAM, "
            f"{(host.get('swap_total_kb') or 0) // 1024} MiB swap",
            f"- PSI: {host.get('psi')}, cgroup v{(host.get('cgroup') or {}).get('version')}", ""]

    out += ["## Sessions", "",
            "| session | category | seed | rows | gaps | validation | episodes achieved | pressured eps w/ evidence | collector CPU % | storage CSV→Parquet |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for d, meta, val, eps, cal, sr in sessions:
        c = val["checks"]
        ep = [e for e in eps if e["resource"] != "overall" and e["resource"] in (meta.get("active_resources") or [])]
        ach = sum(1 for e in ep if e["status"] == "achieved")
        pe = c.get("pressure_evidence", {})
        sm = sr.get("system_metrics", {})
        ratio = (f"{sm['csv_bytes'] / 1024:.0f} KiB → {sm['parquet_bytes'] / 1024:.0f} KiB"
                 if sm.get("parquet_bytes") else "–")
        out.append(f"| {meta['session_id']} | {meta['category']} | {meta['seed']} | {meta['rows']} | "
                   f"{c['time']['index_gaps']} | {'PASS' if val['passed'] else 'FAIL'} | {ach}/{len(ep)} | "
                   f"{pe.get('pressured_with_supporting_evidence')}/{pe.get('pressured_episodes')} | "
                   f"{_f(c['collector_overhead']['cpu_pct_of_one_core_mean'])} | {ratio} |")
    out.append("")

    # calibration
    out += ["## Workload family calibration (system PSI *some* % per intensity step)", "",
            "| family | session | points (u: some%) | max level reached | monotonic |", "|---|---|---|---|---|"]
    for d, meta, val, eps, cal, sr in sessions:
        if not cal:
            continue
        for fam, f in sorted(cal["families"].items()):
            pts = ", ".join(f"{p['u']:.2f}: {_f(p['some_pct_system'])}" for p in f["points"])
            out.append(f"| {fam} | {meta['session_id']} | {pts} | {f['max_level_name']} | {f.get('monotonic')} |")
    out.append("")

    # requested vs achieved per level
    out += ["## Requested vs. observed (collection episodes, primary sustained label)", "",
            "| resource | requested | episodes | achieved | mean achieved fraction | mean time to reach (s) | mean PSI some % |",
            "|---|---|---|---|---|---|---|"]
    agg = defaultdict(list)
    for d, meta, val, eps, cal, sr in sessions:
        for e in eps:
            if e["resource"] != "overall" and e["resource"] in (meta.get("active_resources") or []):
                agg[(e["resource"], e["target_level"])].append(e)
    for (r, l), es in sorted(agg.items()):
        fr = [e["achieved_fraction"] for e in es if e["achieved_fraction"] is not None]
        tt = [e["time_to_reach_s"] for e in es if e["time_to_reach_s"] is not None]
        ps = [e["mean_some_pct_system"] for e in es if e["mean_some_pct_system"] is not None]
        out.append(f"| {r} | {LEVEL_NAMES[l]} | {len(es)} | {sum(e['status'] == 'achieved' for e in es)} | "
                   f"{_f(sum(fr) / len(fr) if fr else None, 2)} | {_f(sum(tt) / len(tt) if tt else None)} | "
                   f"{_f(sum(ps) / len(ps) if ps else None)} |")
    out.append("")

    # failures
    out += ["## Episodes not achieved (reported, not hidden)", ""]
    any_fail = False
    for d, meta, val, eps, cal, sr in sessions:
        for e in eps:
            if e["resource"] != "overall" and e["status"] != "achieved" and e["resource"] in (meta.get("active_resources") or []):
                any_fail = True
                obs = e["observed_level_counts"]
                out.append(f"- {meta['session_id']} episode {e['episode_id']} ({e['kind']}): {e['resource']} "
                           f"requested **{e['target_name']}**, status `{e['status']}`, achieved fraction "
                           f"{_f(e['achieved_fraction'], 2)}, observed level counts [N|L|M|H|C] = {obs}, "
                           f"families {e['families'] or '–'}")
    if not any_fail:
        out.append("- none")
    out.append("")

    # safety
    out += ["## Safety and sampling quality", "",
            "| session | safety actions | worker exits | unachievable events | family switches | missed samples | lateness p99 (ms) |",
            "|---|---|---|---|---|---|---|"]
    for d, meta, val, eps, cal, sr in sessions:
        s = val["checks"]["safety"]
        t = val["checks"]["time"]
        out.append(f"| {meta['session_id']} | {s['safety_actions']} | {s['worker_exits']} | {s['unachievable_events']} | "
                   f"{s['family_switches']} | {t['missed_samples_recorded']} | {_f((t['lateness_p99_s'] or 0) * 1000)} |")
    out.append("")

    # reproducibility
    groups = defaultdict(list)
    for x in sessions:
        meta = x[1]
        groups[(meta["category"], meta["seed"], meta["config_fingerprint"])].append(x)
    rep = [g for g in groups.values() if len(g) > 1]
    out += ["## Reproducibility (sessions with identical config + seed)", ""]
    if not rep:
        out.append("- no repeated sessions")
    for g in rep:
        a, b = g[0], g[1]
        same_sched = a[1]["schedule"] == b[1]["schedule"]
        out.append(f"- {a[1]['session_id']} vs {b[1]['session_id']}: identical schedule: {same_sched}")
        ea = {(e["episode_id"], e["resource"]): e for e in a[3]}
        out.append("")
        out.append("| episode | resource | requested | A: status / mean PSI % | B: status / mean PSI % | |Δ PSI| |")
        out.append("|---|---|---|---|---|---|")
        for e in b[3]:
            k = (e["episode_id"], e["resource"])
            if e["resource"] not in (b[1].get("active_resources") or []) or k not in ea:
                continue
            x = ea[k]
            dp = (abs(x["mean_some_pct_system"] - e["mean_some_pct_system"])
                  if x["mean_some_pct_system"] is not None and e["mean_some_pct_system"] is not None else None)
            out.append(f"| {e['episode_id']} | {e['resource']} | {e['target_name']} | {x['status']} / {_f(x['mean_some_pct_system'])} | "
                       f"{e['status']} / {_f(e['mean_some_pct_system'])} | {_f(dp)} |")
        out.append("")
    return "\n".join(out) + "\n"
