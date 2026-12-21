"""Merge compatible sessions into one dataset without losing identity.

Sessions are compatible when they share the schema version and the label
threshold policy (fingerprint).  Rows keep their ``session_id``; each table
gets it added if absent.  Sessions are ordered by start time and rows by
``sample_index`` within a session, so chronology is preserved.  Nothing is
resampled, deduplicated or relabelled.
"""

from __future__ import annotations

import json
import os

from .storage import CsvTableWriter, finalize_tables, read_table, sha256_file

TABLES = ["system_metrics", "process_metrics", "episodes", "transitions"]


def merge_sessions(dirs: list[str], out: str, allow_policy_mismatch: bool = False,
                   storage_cfg: dict | None = None, log=print) -> dict:
    metas = []
    for d in dirs:
        with open(os.path.join(d, "session.json")) as f:
            m = json.load(f)
        metas.append((m["started_utc"], d, m))
    metas.sort()
    schema = {m["schema_version"] for _, _, m in metas}
    policy = {m["threshold_fingerprint"] for _, _, m in metas}
    if len(schema) > 1:
        raise ValueError(f"incompatible schema versions {schema}")
    if len(policy) > 1 and not allow_policy_mismatch:
        raise ValueError(f"sessions use different label threshold policies {policy}; "
                         "labels are not comparable (use --allow-policy-mismatch to merge anyway)")
    os.makedirs(out, exist_ok=True)
    report = {"sessions": [], "tables": {}}
    for name in TABLES:
        header = None
        w = None
        total = 0
        for _, d, m in metas:
            try:
                rows = read_table(d, name)
            except FileNotFoundError:
                continue
            if not rows:
                continue
            cols = list(rows[0].keys())
            if "session_id" not in cols:
                cols = ["session_id"] + cols
            if header is None:
                header = cols
                w = CsvTableWriter(os.path.join(out, f"{name}.csv"), header)
            elif cols != header:
                missing = set(header) ^ set(cols)
                raise ValueError(f"{name}: column mismatch in {d}: {sorted(missing)[:10]}")
            for r in rows:
                r.setdefault("session_id", m["session_id"])
                w.write(r)
            total += len(rows)
        if w:
            w.close()
        report["tables"][name] = {"rows": total}
    for _, d, m in metas:
        files = {}
        for fn in sorted(os.listdir(d)):
            p = os.path.join(d, fn)
            if os.path.isfile(p):
                files[fn] = sha256_file(p)
        report["sessions"].append({"session_id": m["session_id"], "dir": os.path.abspath(d),
                                   "category": m["category"], "started_utc": m["started_utc"],
                                   "seed": m["seed"], "rows": m["rows"],
                                   "threshold_fingerprint": m["threshold_fingerprint"],
                                   "hardware": {k: (m.get("hardware") or {}).get(k) for k in
                                                ("machine_id_hash", "kernel", "logical_cpus", "mem_total_kb", "virtualization")},
                                   "source_sha256": files})
    with open(os.path.join(out, "merged_manifest.json"), "w") as f:
        json.dump(report, f, indent=2)
    # copy feature definitions from the first session
    with open(os.path.join(metas[0][1], "features.json")) as f:
        feats = json.load(f)
    for k in feats:
        if not any(x["name"] == "session_id" for x in feats[k]):
            feats[k].insert(0, {"name": "session_id", "role": "meta", "unit": "", "source": "merge",
                                "description": "Source session"})
    with open(os.path.join(out, "features.json"), "w") as f:
        json.dump(feats, f, indent=1)
    sc = storage_cfg or {"parquet": True, "parquet_compression": "zstd", "parquet_compression_level": 9,
                         "keep_csv": False, "archive_csv_zstd": False}
    report["storage"] = finalize_tables(out, TABLES, sc, log)
    with open(os.path.join(out, "merged_manifest.json"), "w") as f:
        json.dump(report, f, indent=2)
    return report
