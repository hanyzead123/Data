"""Configuration layer.

All settings live in one nested dict.  ``DEFAULTS`` documents every key; a
user TOML/JSON file and command-line overrides are deep-merged on top.
Nothing in the framework reads a magic number that is not listed here.
"""

from __future__ import annotations

import copy
import json
import os
import tomllib
from typing import Any

LEVEL_NAMES = ["normal", "little", "medium", "high", "critical"]
RESOURCES = ["cpu", "memory", "io"]

DEFAULTS: dict[str, Any] = {
    "session": {
        # cpu | memory | io | mixed | idle (baseline only)
        "category": "cpu",
        # Total wall-clock collection time in seconds (preparation and
        # cleanup are extra and are timed separately).
        "duration_s": 1200,
        "output_dir": "sessions",
        "name": "",
        # Seed for every random choice (schedule, workload offsets).
        "seed": None,
        "notes": "",
    },
    "sampling": {
        "interval_s": 1.0,           # primary system-level sampling period
        "process_interval_s": 5.0,   # process-level table period
        "raw_interval_s": 1.0,       # raw kernel snapshot period (0 = off)
        "cgroup_interval_s": 1.0,    # cgroup metrics (part of primary row)
        # Raise the collector's scheduling priority so it is not starved by
        # the very contention it measures (documented collector influence).
        "collector_nice": -10,
        "collector_cpu_weight": 1000,
        "collector_memory_min_mb": 64,
        "collector_mlock": True,
    },
    "labeling": {
        # Versioned policy; change the version string whenever a number
        # changes so datasets stay comparable.
        "policy_version": "aios-psi-v1",
        "sustained_window_s": 10,
        # Seconds after a target change during which samples are flagged
        # transient (is_transient=1).  Labels are still computed.
        "stabilization_s": 8,
        "warmup_s": 10,
        # Lower bounds (percent of wall time stalled over the sample
        # interval) for levels little, medium, high, critical.
        "thresholds": {
            "cpu": {"some": [5.0, 20.0, 40.0, 70.0]},
            "memory": {"some": [2.0, 10.0, 25.0, 45.0],
                       "full": [1.0, 5.0, 12.0, 25.0]},
            "io": {"some": [5.0, 15.0, 35.0, 60.0],
                   "full": [2.0, 8.0, 20.0, 40.0]},
        },
        # Which PSI scope defines the primary (ground-truth) label.
        "primary_scope": "system",
    },
    "schedule": {
        # "explicit": use `phases` verbatim.
        # "generated": build a varied, seeded schedule covering all levels.
        "mode": "generated",
        "balance": {"enabled": True, "adaptive": True, "min_fraction": 0.10,
                    "tolerance": 0.05, "min_hold_s": 30},
        "phases": [],
        "min_episode_s": 60,
        "max_episode_s": 180,
        "include_ramps": True,
        "include_spikes": True,
        "spike_s": 20,
        "recovery_s": 45,
        # mixed category: probability each resource is active in a phase
        "mixed_resource_prob": 0.6,
    },
    "controller": {
        "control_interval_s": 2.0,
        # The loop works on a continuous "level coordinate" derived from PSI
        # some+full exactly like the labels (see labeling.level_coordinate);
        # the set point is the middle of the requested level band.
        # proportional gain: intensity change per level of error
        "gain_per_level": 0.15,
        "max_step": 0.15,
        # error (levels) tolerated before acting = hysteresis
        "deadband_levels": 0.2,
        # declare a target unachievable after this long saturated
        "saturation_timeout_s": 40,
        # try the next workload family if one saturates
        "switch_families": True,
        # which PSI scope the loop regulates (system | cgroup)
        "control_scope": "system",
        "ewma_alpha": 0.35,
    },
    "workloads": {
        "cpu": {
            "families": ["cpu_spin", "cpu_ctxswitch", "cpu_bursty"],
            "max_workers_per_cpu": 4.0,
        },
        "memory": {
            "families": ["mem_anon_thrash", "mem_pagecache", "mem_alloc_churn"],
            # working set as a fraction of MemTotal (hardware-aware)
            "working_set_frac": 0.25,
            "max_overcommit": 3.0,     # working set / memory.high at u=1
            "workers": 2,
            "pagecache_file_frac": 0.30,
        },
        "io": {
            "families": ["io_rand_read_direct", "io_rand_sync_write", "io_seq_write_fsync"],
            "work_dir": "/var/tmp/aios_io",
            "file_size_mb": 0,          # 0 = auto (hardware-aware)
            "max_workers": 32,
            "block_size": 4096,
        },
        "calibration": {
            "enabled": True,
            "steps": [0.15, 0.4, 0.7, 1.0],
            "hold_s": 12,
            "settle_s": 4,
        },
    },
    "safety": {
        "mem_available_min_pct": 8.0,
        "mem_available_min_mb": 400,
        "swap_used_max_pct": 85.0,
        "disk_free_min_mb": 2048,
        "disk_free_min_pct": 5.0,
        # memory.max of the workload cgroup = MemTotal - reserve
        "memory_reserve_pct": 15.0,
        "max_sample_lateness_s": 2.5,
        "lateness_strikes": 3,
        "max_worker_restarts": 5,
        "reduce_factor": 0.5,
        "cooldown_s": 15,
    },
    "storage": {
        "parquet": True,                 # convert CSV -> Parquet (zstd)
        "parquet_compression": "zstd",
        "parquet_compression_level": 9,
        # keep the original CSV after a verified conversion
        "keep_csv": False,
        # also keep a byte-exact zstd archive of the CSV next to a verified
        # Parquet file (redundant; for when original bytes are required).
        # Without pyarrow the archive is always made.
        "archive_csv_zstd": False,
        "raw_snapshots": True,
        "flush_every": 10,
    },
}


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(path: str | None = None, overrides: dict | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        with open(path, "rb") as f:
            if path.endswith(".json"):
                user = json.load(f)
            else:
                user = tomllib.load(f)
        cfg = deep_merge(cfg, user)
    if overrides:
        cfg = deep_merge(cfg, overrides)
    validate_config(cfg)
    return cfg


def set_dotted(d: dict, dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    cur = d
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    cur[keys[-1]] = value


def parse_override(text: str) -> tuple[str, Any]:
    """Parse ``a.b.c=value`` with JSON value semantics (falls back to str)."""
    key, _, raw = text.partition("=")
    try:
        val = json.loads(raw)
    except json.JSONDecodeError:
        val = raw
    return key.strip(), val


class ConfigError(ValueError):
    pass


def validate_config(cfg: dict) -> None:
    s = cfg["session"]
    if s["category"] not in ("cpu", "memory", "io", "mixed", "idle"):
        raise ConfigError(f"unknown category {s['category']!r}")
    if float(s["duration_s"]) <= 0:
        raise ConfigError("session.duration_s must be > 0")
    if float(cfg["sampling"]["interval_s"]) <= 0:
        raise ConfigError("sampling.interval_s must be > 0")
    for res, kinds in cfg["labeling"]["thresholds"].items():
        for kind, bounds in kinds.items():
            if len(bounds) != 4 or any(b2 <= b1 for b1, b2 in zip(bounds, bounds[1:])):
                raise ConfigError(f"thresholds {res}.{kind} must be 4 increasing numbers")
    b = cfg["schedule"].get("balance", {})
    if not 0 < b.get("min_fraction", .10) <= .20 or not 0 <= b.get("tolerance", .05) < .20 or not b.get("min_hold_s", 30) >= 1:
        raise ConfigError("invalid schedule.balance settings")
    for ph in cfg["schedule"]["phases"]:
        if "duration_s" not in ph:
            raise ConfigError("every explicit phase needs duration_s")
    if cfg["labeling"]["primary_scope"] not in ("system", "cgroup"):
        raise ConfigError("labeling.primary_scope must be system or cgroup")


def config_fingerprint(cfg: dict) -> str:
    import hashlib
    blob = json.dumps(cfg, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()


def threshold_fingerprint(cfg: dict) -> str:
    import hashlib
    blob = json.dumps({"v": cfg["labeling"]["policy_version"],
                       "t": cfg["labeling"]["thresholds"]}, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def resolve_output_dir(cfg: dict) -> str:
    return os.path.abspath(os.path.expanduser(cfg["session"]["output_dir"]))
