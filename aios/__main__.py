"""Command-line interface.

    python -m aios detect
    python -m aios run --category cpu --duration 20m [--config FILE] [--set key=value ...]
    python -m aios schedule --category mixed --duration 1h --seed 7
    python -m aios validate SESSION_DIR
    python -m aios merge OUT_DIR SESSION_DIR [SESSION_DIR ...]
    python -m aios convert SESSION_DIR          # (re)run lossless Parquet conversion
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

from .config import load_config, parse_override, set_dotted


def parse_duration(s: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", s)
    if not m:
        raise argparse.ArgumentTypeError(f"bad duration {s!r} (use e.g. 300, 5m, 1.5h)")
    v, u = float(m.group(1)), m.group(2) or "s"
    return v * {"s": 1, "m": 60, "h": 3600, "d": 86400}[u]


def _cfg(args) -> dict:
    ov: dict = {}
    if getattr(args, "category", None):
        set_dotted(ov, "session.category", args.category)
    if getattr(args, "duration", None):
        set_dotted(ov, "session.duration_s", args.duration)
    if getattr(args, "seed", None) is not None:
        set_dotted(ov, "session.seed", args.seed)
    if getattr(args, "output", None):
        set_dotted(ov, "session.output_dir", args.output)
    if getattr(args, "no_calibration", False):
        set_dotted(ov, "workloads.calibration.enabled", False)
    for s in getattr(args, "set", None) or []:
        k, v = parse_override(s)
        set_dotted(ov, k, v)
    return load_config(getattr(args, "config", None), ov)


def main(argv=None):
    p = argparse.ArgumentParser(prog="aios", description="AIOS pressure data collection framework")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("detect", help="print environment / hardware detection")
    d.add_argument("--work-dir", default="/var/tmp/aios_io")

    for name in ("run", "schedule"):
        r = sub.add_parser(name, help="run a collection session" if name == "run" else "preview a schedule")
        r.add_argument("--config")
        r.add_argument("--category", choices=["cpu", "memory", "io", "mixed", "idle"])
        r.add_argument("--duration", type=parse_duration, help="collection time: 300, 5m, 1h ...")
        r.add_argument("--seed", type=int)
        r.add_argument("--output")
        r.add_argument("--set", action="append", help="override, e.g. sampling.interval_s=0.5")
        if name == "run":
            r.add_argument("--calibration", action="append",
                           help="reuse calibration.json from earlier session(s); repeatable")
            r.add_argument("--no-calibration", action="store_true")

    v = sub.add_parser("validate", help="re-run validation on a session directory")
    v.add_argument("session_dir")

    m = sub.add_parser("merge", help="merge compatible sessions")
    m.add_argument("out_dir")
    m.add_argument("session_dirs", nargs="+")
    m.add_argument("--allow-policy-mismatch", action="store_true")

    rp = sub.add_parser("report", help="markdown experiment report over sessions")
    rp.add_argument("out_md")
    rp.add_argument("session_dirs", nargs="+")

    c = sub.add_parser("convert", help="convert CSV tables to verified Parquet")
    c.add_argument("session_dir")
    c.add_argument("--keep-csv", action="store_true")
    c.add_argument("--archive", action="store_true", help="also keep a byte-exact .csv.zst")

    args = p.parse_args(argv)

    if args.cmd == "detect":
        from .hardware import detect
        print(json.dumps(detect(work_dir=args.work_dir), indent=2, default=str))
    elif args.cmd == "schedule":
        from .schedule import build_schedule, describe
        cfg = _cfg(args)
        seed = cfg["session"]["seed"] if cfg["session"]["seed"] is not None else 0
        print(describe(build_schedule(cfg, seed)))
    elif args.cmd == "run":
        cfg = _cfg(args)
        if os.geteuid() != 0:
            print("warning: not root — cgroup control, memory workloads and some metrics will be unavailable",
                  file=sys.stderr)
        from .session import Session
        out = Session(cfg, calibration_file=args.calibration).run()
        print(f"session written to {out}")
    elif args.cmd == "validate":
        from .validation import validate_session
        rep = validate_session(args.session_dir)
        print(rep["summary"])
        return 0 if rep["passed"] else 1
    elif args.cmd == "merge":
        from .merge import merge_sessions
        rep = merge_sessions(args.session_dirs, args.out_dir, args.allow_policy_mismatch)
        print(json.dumps(rep["tables"], indent=2))
    elif args.cmd == "report":
        from .report import build_report
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(build_report(args.session_dirs))
        print(f"report written to {args.out_md}")
    elif args.cmd == "convert":
        from .storage import finalize_tables
        rep = finalize_tables(args.session_dir, ["system_metrics", "process_metrics", "episodes", "transitions"],
                              {"parquet": True, "parquet_compression": "zstd", "parquet_compression_level": 9,
                               "keep_csv": args.keep_csv, "archive_csv_zstd": args.archive})
        print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
