"""Interactive launcher: pick the dataset type, session count and total duration, then collect.

    sudo python -m aios.launcher          (START_AIOS.bat does this from Windows)
"""

from __future__ import annotations

import argparse
import csv
from contextlib import ExitStack
import math
import glob
import json
import os
import shutil
import sys

from .config import load_config
from .__main__ import parse_duration

LINUX_OUT = "/root/aios_sessions"
TYPES = [("cpu", "CPU pressure"), ("memory", "Memory pressure"), ("io", "Disk I/O pressure"),
         ("mixed", "Mixed (CPU + Memory + Disk together)")]


def ask(prompt: str, valid=None, default=None) -> str:
    while True:
        s = input(prompt).strip()
        if not s and default is not None:
            return default
        if valid is None or s in valid:
            return s
        print("  please choose one of:", ", ".join(valid))


def fmt_min(sec: float) -> str:
    if sec < 60:
        return f"{sec:.0f} s"
    m = sec / 60
    return f"{m:.0f} min" if m < 90 else f"{m / 60:.1f} h"


def env_check() -> bool:
    ok = True
    print("Checking this machine ...")
    if os.geteuid() != 0:
        print("  [!] not running as root: cgroups / memory workloads unavailable")
        ok = False
    for r in ("cpu", "memory", "io"):
        if not os.path.exists(f"/proc/pressure/{r}"):
            print(f"  [X] /proc/pressure/{r} missing: this kernel has no PSI, labels impossible")
            return False
    try:
        import pyarrow  # noqa: F401
        print("  [ok] PSI available, Parquet output enabled")
    except ImportError:
        print("  [ok] PSI available (pyarrow missing: data saved as verified .csv.zst)")
    return ok


def latest_calibration(families: list[str]) -> list[str]:
    """Most recent calibration.json on this machine covering each family."""
    from .hardware import machine_id_hash
    mid = machine_id_hash()
    found: dict = {}
    files = sorted(glob.glob(f"{LINUX_OUT}/**/calibration.json", recursive=True), key=os.path.getmtime)
    for f in files:
        meta_p = os.path.join(os.path.dirname(f), "session.json")
        try:
            meta = json.load(open(meta_p))
            if (meta.get("hardware") or {}).get("machine_id_hash") != mid:
                continue
            fams = json.load(open(f)).get("families", {})
        except (OSError, ValueError):
            continue
        for fam in fams:
            found[fam] = f  # later files win
    if not all(f in found for f in families):
        return []
    return sorted({found[f] for f in families})


def export_levels(directory, category):
    """Partition original system CSV by measured sustained label, without relabeling."""
    names = ("normal", "little", "medium", "high", "critical")
    counts = dict.fromkeys(names, 0)
    label = "label_overall" if category == "mixed" else f"label_{category}"
    with open(os.path.join(directory, "system_metrics.csv"), newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames or label not in reader.fieldnames:
            raise ValueError(f"Missing column {label}")
        with ExitStack() as stack:
            writers = []
            for name in names:
                f = stack.enter_context(open(os.path.join(directory, name + ".csv"), "w", newline="", encoding="utf-8"))
                writer = csv.DictWriter(f, fieldnames=reader.fieldnames)
                writer.writeheader()
                writers.append(writer)
            for row in reader:
                if row.get("phase") != "collection":
                    continue
                value = row[label]
                if value in ("0", "1", "2", "3", "4"):
                    index = int(value)
                    writers[index].writerow(row)
                    counts[names[index]] += 1
    return counts


def main():
    print("=" * 64)
    print("  AIOS - System Pressure Data Collector")
    print("=" * 64)
    if not env_check():
        return 1
    print("\nWhat do you want to collect?")
    for i, (_, name) in enumerate(TYPES, 1):
        print(f"  {i}) {name}")
    cat = TYPES[int(ask("Choose 1-4: ", ["1", "2", "3", "4"])) - 1][0]
    while True:
        try:
            count = int(ask("Number of sessions: "))
            if count < 1:
                raise ValueError
            break
        except ValueError:
            print("  Enter a positive whole number.")
    while True:
        try:
            duration = parse_duration(ask("Total collection duration (e.g. 30m, 2h): ").lower())
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("Duration must be positive and finite")
            if duration / count < 1:
                raise ValueError("Each session must be at least one second")
            break
        except (ValueError, argparse.ArgumentTypeError) as e:
            print(f"  {e}")

    per_session = duration / count
    print("\n" + "-" * 64)
    print(f"  type: {dict(TYPES)[cat]}")
    print(f"  sessions: {count}")
    print(f"  total collection: {duration:g} seconds ({fmt_min(duration)})")
    print(f"  each session: {per_session:g} seconds ({fmt_min(per_session)})")
    print("  Warm-up, calibration, preparation and cleanup are extra.")
    print("  Sessions run sequentially. Ctrl+C stops the batch.")
    print("-" * 64)
    for index in range(1, count + 1):
        print(f"\nStarting batch session {index}/{count}")
        result = collect_one(cat, per_session)
        if result != 0:
            print(f"Batch stopped after session {index}/{count}.")
            return result
    print(f"\nBatch complete: {count} sessions saved.")
    return 0


def collect_one(cat, duration):
    cfg = load_config(overrides={"session": {"category": cat, "duration_s": duration, "output_dir": LINUX_OUT}, "storage": {"keep_csv": True}})
    res = ["cpu", "memory", "io"] if cat == "mixed" else ([] if cat == "idle" else [cat])
    fams = [f for r in res for f in cfg["workloads"][r]["families"]]
    cal = cfg["workloads"]["calibration"]
    cal_time = len(fams) * (len(cal["steps"]) * (cal["hold_s"] + cal["settle_s"]) + 3 * cal["settle_s"])

    calib_files = latest_calibration(fams) if fams else []
    if calib_files:
        cfg["workloads"]["calibration"]["enabled"] = False
        cal_time = 0
        print("Reusing previous calibration.")
    elif fams:
        print(f"No previous calibration found; calibrating first (~{fmt_min(cal_time)}).")
    cfg["session"]["seed"] = None

    from .session import Session
    session = Session(cfg, calibration_file=calib_files or None)
    out = session.run()

    # copy the finished session next to the project so Windows can open it
    proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dest_root = os.path.join(proj, "sessions")
    for category, _ in TYPES:
        os.makedirs(os.path.join(dest_root, category), exist_ok=True)
    category_dir = os.path.join(dest_root, cat)
    number = 1
    while True:
        dest = os.path.join(category_dir, f"session_{number}")
        try:
            os.mkdir(dest)
            break
        except FileExistsError:
            number += 1
    shutil.copytree(out, dest, dirs_exist_ok=True)
    try:
        counts = export_levels(dest, cat)
        print("  Measured class counts:", counts)
        if not all(counts.values()):
            print("  WARNING: missing measured classes; collect more data before training.")
    except (OSError, ValueError) as exc:
        print(f"  Class export failed: {exc}. Original session preserved at {dest}")
        return 1
    try:
        v = json.load(open(os.path.join(out, "validation_report.json")))
        print()
        print("=" * 64)
        print("  RESULT:", v["summary"])
    except (OSError, ValueError):
        pass
    win = dest
    if dest.startswith("/mnt/") and len(dest) > 6:
        win = dest[5].upper() + ":\\" + dest[7:].replace("/", "\\")
    print(f"  Saved to: {win}")
    print("=" * 64)
    if session.interrupted or getattr(session, "fatal", None):
        print("  Session interrupted or failed; collected data preserved.")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ncancelled")
        sys.exit(1)
