"""Validation and quality assurance for a finished session.

Checks are evidence-based and reported honestly; a failed check is a
finding about the dataset, not something to hide.  Results are written to
``validation_report.json``.
"""

from __future__ import annotations

import json
import math
import os
import statistics

from .config import LEVEL_NAMES, RESOURCES
from .labeling import Labeler
from .balance import BalanceTracker
from .schedule import build_schedule
from .storage import read_table

EVIDENCE = {
    "cpu": [("procs_running", "up"), ("sched_runnable", "up"), ("load1", "up"),
            ("sched_wait_ms_per_s", "up"), ("cpu_util_pct", "up")],
    "memory": [("vm_pgmajfault_per_s", "up"), ("vm_pswpin_per_s", "up"), ("vm_pswpout_per_s", "up"),
               ("vm_pgscan_direct_per_s", "up"), ("vm_pgscan_kswapd_per_s", "up"),
               ("vm_workingset_refault_anon_per_s", "up"), ("vm_workingset_refault_file_per_s", "up"),
               ("vm_allocstall_per_s", "up")],
    "io": [("pdisk_read_await_ms", "up"), ("pdisk_write_await_ms", "up"), ("pdisk_util_pct", "up"),
           ("pdisk_queue_depth_avg", "up"), ("cpu_iowait_pct", "up"), ("procs_blocked", "up")],
}


def _mean(v):
    v = [x for x in v if x is not None and not (isinstance(x, float) and math.isnan(x))]
    return sum(v) / len(v) if v else None


def _pct(v, q):
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    i = min(len(v) - 1, max(0, int(round(q / 100 * (len(v) - 1)))))
    return v[i]


def validate_session(d: str, write: bool = True) -> dict:
    with open(os.path.join(d, "session.json")) as f:
        meta = json.load(f)
    cfg = meta["config"]
    interval = float(cfg["sampling"]["interval_s"])
    checks: dict = {}
    rows = read_table(d, "system_metrics")
    n = len(rows)
    checks["rows"] = n
    if n == 0:
        rep = {"summary": "FAIL: no rows", "checks": checks, "passed": False}
        if write:
            json.dump(rep, open(os.path.join(d, "validation_report.json"), "w"), indent=2)
        return rep
    cols = list(rows[0].keys())

    # ---------------------------------------------------------------- schema
    feats = json.load(open(os.path.join(d, "features.json")))
    fnames = [x["name"] for x in feats.get("system_metrics", [])]
    checks["schema"] = {"columns": len(cols), "documented": set(cols) <= set(fnames),
                        "undocumented": sorted(set(cols) - set(fnames))[:20],
                        "duplicate_columns": len(cols) != len(set(cols)),
                        "ok": set(cols) <= set(fnames) and len(cols) == len(set(cols))}

    # ---------------------------------------------------------------- time
    mono = [r["ts_monotonic"] for r in rows]
    idx = [r["sample_index"] for r in rows]
    gaps = sum(b - a - 1 for a, b in zip(idx, idx[1:]))
    dts = [r["dt_s"] for r in rows if r["dt_s"] is not None]
    late = [r["sample_lateness_s"] for r in rows]
    checks["time"] = {
        "monotonic_increasing": all(b > a for a, b in zip(mono, mono[1:])),
        "index_increasing": all(b > a for a, b in zip(idx, idx[1:])),
        "wall_clock_increasing": all(b["ts_unix"] >= a["ts_unix"] for a, b in zip(rows, rows[1:])),
        "index_gaps": gaps, "missed_samples_recorded": sum(r["missed_samples_before"] or 0 for r in rows),
        "dt_mean_s": _mean(dts), "dt_min_s": min(dts) if dts else None, "dt_max_s": max(dts) if dts else None,
        "dt_std_s": statistics.pstdev(dts) if len(dts) > 1 else None,
        "lateness_p50_s": _pct(late, 50), "lateness_p99_s": _pct(late, 99), "lateness_max_s": max(late),
        "expected_rows": int(round((idx[-1] - idx[0]) + 1)),
    }
    t = checks["time"]
    t["completeness"] = n / t["expected_rows"] if t["expected_rows"] else None
    t["ok"] = (t["monotonic_increasing"] and t["index_increasing"] and t["index_gaps"] == t["missed_samples_recorded"])

    # ---------------------------------------------------------------- missing
    core = [f"psi_{r}_some_pct" for r in RESOURCES] + ["cpu_util_pct", "mem_memavailable_kb", "vm_pgfault_per_s"]
    miss = {c: sum(1 for r in rows if r.get(c) is None) / n for c in cols}
    checks["missing"] = {
        "core_missing_fraction": {c: miss.get(c) for c in core},
        "always_missing": sorted(c for c, v in miss.items() if v == 1.0),
        "partially_missing": {c: round(v, 4) for c, v in sorted(miss.items()) if 0 < v < 1.0 and v > 0.01},
        "ok": all((miss.get(c) or 0) <= 0.02 for c in core),
    }

    # ---------------------------------------------------------------- labels (independent recompute)
    lab = Labeler(cfg)
    label_cols = [c for c in cols if c.startswith("label_") and c != "label_name_overall"]
    mism = {c: 0 for c in label_cols}
    prev_idx = None
    for r in rows:
        # a gap in the index means the stored window also saw the gap
        got = lab.label(r["ts_monotonic"], r)
        got.pop("_transitions")
        for c in label_cols:
            if got.get(c) != r.get(c):
                mism[c] += 1
        prev_idx = r["sample_index"]
    checks["labels"] = {"recomputed_mismatches": {c: v for c, v in mism.items() if v},
                        "ok": not any(mism.values()),
                        "policy": cfg["labeling"]["policy_version"],
                        "thresholds": cfg["labeling"]["thresholds"]}
    # requested vs observed (informational; labels must NOT equal targets by construction)
    coll = [r for r in rows if r["phase"] == "collection" and not r["is_transient"]]
    agree = {}
    for res in RESOURCES:
        pairs = [(r[f"target_{res}"], r[f"label_{res}"]) for r in coll if r[f"label_{res}"] is not None]
        if pairs:
            agree[res] = {"agreement": sum(a == b for a, b in pairs) / len(pairs), "n": len(pairs)}
    checks["requested_vs_observed"] = agree

    # ---------------------------------------------------------------- class coverage
    cov = {}
    for res in RESOURCES + ["overall"]:
        c = f"label_{res}"
        counts = [0] * 5
        for r in rows:
            if r.get(c) is not None:
                counts[r[c]] += 1
        cov[res] = dict(zip(LEVEL_NAMES, counts))
    checks["label_coverage_all_phases"] = cov
    all_collection = BalanceTracker()
    stable = BalanceTracker()
    for r in rows:
        if r["phase"] == "collection":
            all_collection.observe(r)
            if not r["is_transient"]:
                stable.observe(r)
    category = cfg["session"]["category"]
    required = RESOURCES + ["overall"] if category == "mixed" else ([] if category == "idle" else [category])
    report = stable.report(cfg)
    checks["class_balance"] = {"collection": all_collection.report(cfg), "stable": report,
                               "required": required,
                               "coverage_ok": all(report[r]["coverage_ok"] for r in required) if required else None}

    # ---------------------------------------------------------------- episodes & evidence
    try:
        eps = read_table(d, "episodes")
    except FileNotFoundError:
        eps = []
    baseline = [r for r in rows if r["phase"] in ("warmup",) or
                (r["phase"] == "collection" and all(r[f"target_{x}"] == 0 for x in RESOURCES) and not r["is_transient"])]
    base_means = {res: {m: _mean([r.get(m) for r in baseline]) for m, _ in EVIDENCE[res]} for res in RESOURCES}
    ev_out = []
    status_counts: dict = {}
    for e in eps:
        if e["resource"] == "overall":
            continue
        status_counts.setdefault(e["resource"], {}).setdefault(e["status"], 0)
        status_counts[e["resource"]][e["status"]] += 1
        if e["target_level"] == 0:
            continue
        res = e["resource"]
        er = [r for r in rows if r["phase"] == "collection" and r["episode_id"] == e["episode_id"] and not r["is_transient"]]
        if not er:
            continue
        evidence = {}
        supported = 0
        for m, _dir in EVIDENCE[res]:
            em, bm = _mean([r.get(m) for r in er]), base_means[res][m]
            if em is None:
                continue
            ratio = (em / bm) if bm not in (None, 0) else None
            up = em > (bm or 0) * 1.5 + 1e-9 and em > 0
            evidence[m] = {"episode_mean": em, "baseline_mean": bm, "ratio": ratio, "elevated": up}
            supported += up
        psi_m = _mean([r.get(f"psi_{res}_some_pct") for r in er])
        ev_out.append({"episode_id": e["episode_id"], "resource": res, "target": e["target_name"],
                       "status": e["status"], "mean_psi_some_pct": psi_m,
                       "observed_dominant": LEVEL_NAMES[e["dominant_observed_level"]] if e["dominant_observed_level"] is not None else None,
                       "supporting_metrics_elevated": supported, "supporting_metrics_total": len(evidence),
                       "genuine_pressure_supported": (psi_m or 0) > 0 and supported >= 1,
                       "evidence": evidence})
    checks["episodes"] = {"status_counts": status_counts,
                          "achieved_levels": sorted({(e["resource"], e["target_name"]) for e in eps
                                                     if e["status"] == "achieved" and e["resource"] != "overall"}),
                          "unachieved": [{"episode_id": e["episode_id"], "resource": e["resource"],
                                          "target": e["target_name"], "status": e["status"],
                                          "achieved_fraction": e["achieved_fraction"],
                                          "dominant_observed_level": e["dominant_observed_level"]}
                                         for e in eps if e["status"] != "achieved" and e["resource"] != "overall"]}
    pressured = [x for x in ev_out if (x["observed_dominant"] or "normal") != "normal"]
    checks["pressure_evidence"] = {
        "episodes_checked": len(ev_out),
        "pressured_episodes": len(pressured),
        "pressured_with_supporting_evidence": sum(1 for x in pressured if x["genuine_pressure_supported"]),
        "baseline_samples": len(baseline), "baseline_means": base_means, "details": ev_out}

    # ---------------------------------------------------------------- safety / collector
    events = [json.loads(l) for l in open(os.path.join(d, "events.jsonl"))]
    ooms = [r["vm_oom_kill_total"] for r in rows if r.get("vm_oom_kill_total") is not None]
    checks["safety"] = {
        "safety_actions": sum(1 for e in events if e["type"] == "safety_action"),
        "worker_exits": sum(1 for e in events if e["type"] == "worker_exit"),
        "unachievable_events": sum(1 for e in events if e["type"] == "target_unachievable"),
        "family_switches": sum(1 for e in events if e["type"] == "family_switch"),
        "system_oom_kills_during_session": (ooms[-1] - ooms[0]) if ooms else None,
        "fatal_error": meta.get("fatal_error"),
    }
    cpu_ms = [r["collector_cpu_ms"] for r in rows if r.get("collector_cpu_ms") is not None]
    work = [r["sample_work_ms"] for r in rows]
    checks["collector_overhead"] = {
        "cpu_pct_of_one_core_mean": (_mean(cpu_ms) or 0) / (interval * 1000) * 100,
        "sample_work_ms_mean": _mean(work), "sample_work_ms_p99": _pct(work, 99),
        "rss_kb_max": max((r["collector_rss_kb"] or 0) for r in rows),
    }

    # ---------------------------------------------------------------- storage
    sr_path = os.path.join(d, "storage_report.json")
    if os.path.exists(sr_path):
        sr = json.load(open(sr_path))
        checks["storage"] = {
            name: {"parquet_verified": (e.get("parquet_verify") or {}).get("ok"),
                   "csv_archive_verified": (e.get("csv_zstd") or {}).get("ok"),
                   "csv_bytes": e.get("csv_bytes"), "parquet_bytes": e.get("parquet_bytes"),
                   "csv_removed": e.get("csv_removed")}
            for name, e in sr.items()}
        checks["storage"]["ok"] = all((v["parquet_verified"] in (True, None)) and (v["csv_archive_verified"] in (True, None))
                                      for k, v in checks["storage"].items() if isinstance(v, dict))

    # ---------------------------------------------------------------- reproducibility
    try:
        regenerated = build_schedule(cfg | {"session": {**cfg["session"]}}, meta["seed"])
        checks["reproducibility"] = {"schedule_regenerates_from_seed": regenerated == meta["schedule"],
                                     "seed": meta["seed"], "config_fingerprint": meta["config_fingerprint"]}
    except Exception as e:
        checks["reproducibility"] = {"error": repr(e)}

    hard = ["schema", "time", "labels", "missing"]
    passed = all(checks[k].get("ok") for k in hard) and checks.get("storage", {}).get("ok", True)
    unach = len(checks["episodes"]["unachieved"])
    summary = (f"{'PASS' if passed else 'FAIL'}: {n} rows, gaps={gaps}, label recompute "
               f"{'exact' if checks['labels']['ok'] else 'MISMATCH'}, "
               f"episodes not fully achieved={unach}, "
               f"pressured episodes with evidence={checks['pressure_evidence']['pressured_with_supporting_evidence']}/"
               f"{checks['pressure_evidence']['pressured_episodes']}, "
               f"collector cpu={checks['collector_overhead']['cpu_pct_of_one_core_mean']:.1f}% of 1 core")
    rep = {"summary": summary, "passed": passed, "checks": checks}
    if write:
        with open(os.path.join(d, "validation_report.json"), "w") as f:
            json.dump(rep, f, indent=2, default=str)
    return rep
