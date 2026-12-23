r"""Session orchestration and sampling coordinator.

Timeline of a session (each part timed and recorded separately)::

    preparation -> warm-up -> calibration (optional) -> collection -> cleanup
                   \_______________ sampled at sampling.interval_s ______/

``duration_s`` is the length of the *collection* schedule.  Warm-up and
calibration samples are kept in the dataset with their ``phase`` value.

The loop samples on an absolute grid (t0 + k * interval).  If a slot is
missed, no row is fabricated: the next row records ``missed_samples_before``
and ``sample_index`` jumps, so gaps are explicit.
"""

from __future__ import annotations

import json
import os
import random
import signal
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from . import SCHEMA_VERSION, __version__, hardware
from .cgroups import CgroupManager
from .config import LEVEL_NAMES, RESOURCES, config_fingerprint, resolve_output_dir, threshold_fingerprint
from .controller import ResourceController
from .features import describe_columns
from .labeling import Labeler
from .process_collector import PROCESS_COLUMNS, ProcessCollector
from .safety import SafetyController
from .sampler import SystemSampler, collector_self_usage
from .schedule import build_schedule, describe
from .balance import BalanceTracker, settings
from .storage import CsvTableWriter, JsonlWriter, RawSnapshotWriter, finalize_tables, sha256_file
from .workloads import FAMILY_RESOURCE, prepare_io_files

CAL_EVIDENCE = {
    "cpu": ["procs_running", "load1", "ctxt_per_s", "cpu_util_pct", "sched_wait_ms_per_s"],
    "memory": ["vm_pgmajfault_per_s", "vm_pswpin_per_s", "vm_pswpout_per_s", "vm_pgscan_direct_per_s",
               "vm_pgscan_kswapd_per_s", "vm_workingset_refault_anon_per_s", "vm_workingset_refault_file_per_s",
               "vm_allocstall_per_s", "mem_memavailable_kb"],
    "io": ["pdisk_util_pct", "pdisk_read_await_ms", "pdisk_write_await_ms", "pdisk_queue_depth_avg",
           "pdisk_read_iops", "pdisk_write_iops", "cpu_iowait_pct", "procs_blocked"],
}


def _mean(vals):
    v = [x for x in vals if x is not None]
    return sum(v) / len(v) if v else None


class Session:
    def __init__(self, cfg: dict, calibration_file: Optional[str] = None, log=print):
        self.cfg = cfg
        self.log = log
        self.category = cfg["session"]["category"]
        seed = cfg["session"]["seed"]
        self.seed = int(seed) if seed is not None else random.SystemRandom().randrange(1 << 31)
        self.rng = random.Random(self.seed)
        now = datetime.now(timezone.utc)
        self.session_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
        name = cfg["session"]["name"] or self.category
        self.dir = os.path.join(resolve_output_dir(cfg), f"{name}_{self.session_id}")
        self.calibration_file = calibration_file
        self.stop_requested = False
        self.interrupted = False
        self.timings: dict = {}
        self.safety_events = 0

    # ================================================================ setup
    def _event(self, ev: dict):
        ev = dict(ev)
        ev.setdefault("ts_unix", time.time())
        ev.setdefault("sample_index", getattr(self, "cur_index", None))
        ev.setdefault("phase", getattr(self, "cur_phase", None))
        self.events.write(ev)
        if ev["type"] in ("safety_action", "target_unachievable", "family_switch", "worker_exit",
                          "interrupted", "missed_samples"):
            self.log(f"  [{ev['type']}] " + ", ".join(f"{k}={v}" for k, v in ev.items()
                                                      if k not in ("type", "ts_unix", "stderr_tail")))

    def _handle_signal(self, signum, frame):
        if not self.stop_requested:
            self.stop_requested = True
            self.interrupted = True
        else:  # second Ctrl-C: give up immediately but still clean up
            raise KeyboardInterrupt

    def run(self) -> str:
        os.makedirs(self.dir, exist_ok=True)
        self.events = JsonlWriter(os.path.join(self.dir, "events.jsonl"))
        old_int = signal.signal(signal.SIGINT, self._handle_signal)
        old_term = signal.signal(signal.SIGTERM, self._handle_signal)
        self.cg = None
        self.controllers: dict = {}
        self.io_files: dict = {}
        t_start = time.monotonic()
        self.started_utc = datetime.now(timezone.utc).isoformat()
        try:
            self._prepare()
            self.timings["preparation_s"] = time.monotonic() - t_start
            self._loop()
        except Exception as e:  # keep whatever has been collected
            import traceback
            self._event({"type": "fatal_error", "error": repr(e), "traceback": traceback.format_exc()})
            self.log(f"FATAL: {e!r} — collected data is preserved")
            self.fatal = repr(e)
        finally:
            t_c = time.monotonic()
            self._cleanup()
            self.timings["cleanup_s"] = time.monotonic() - t_c
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            self._finalize()
        return self.dir

    def _prepare(self):
        cfg = self.cfg
        icfg = cfg["workloads"]["io"]
        self.hw = hardware.detect(work_dir=icfg["work_dir"], output_dir=self.dir)
        hw = self.hw
        self.log(f"AIOS session {self.session_id}  category={self.category}  seed={self.seed}")
        self.log(f"  kernel {hw['kernel']}  cpus={hw['logical_cpus']}  mem={hw['mem_total_kb'] // 1024} MiB  "
                 f"swap={(hw['swap_total_kb'] or 0) // 1024} MiB  psi={hw['psi']}")
        if not all(hw["psi"].values()):
            raise RuntimeError("PSI is not available (/proc/pressure/*); labels cannot be produced. "
                               "Boot with psi=1 on a kernel >= 4.20.")
        # cgroups
        self.cg = CgroupManager(self.session_id.replace(":", ""), log=self.log)
        mem_max = int(hw["mem_total_kb"] * 1024 * (1 - cfg["safety"]["memory_reserve_pct"] / 100))
        if hw["is_root"] and hw["cgroup"]["version"] == 2:
            sc = cfg["sampling"]
            self.cg.setup(sc["collector_cpu_weight"], sc["collector_memory_min_mb"], mem_max)
            self.cg.move_self_to_collector()
        if not self.cg.available:
            self._event({"type": "warning", "message": "cgroup v2 control unavailable (need root); "
                         "cgroup-scope PSI will be missing and memory workloads are limited",
                         "errors": self.cg.errors})
        for e in self.cg.errors:
            self._event({"type": "cgroup_warning", "message": e})
        try:
            os.nice(int(cfg["sampling"]["collector_nice"]))
        except (OSError, ValueError):
            pass
        if cfg["sampling"].get("collector_mlock", True):
            # keep the collector's own pages resident so memory pressure it
            # measures does not stall the measurement itself
            try:
                import ctypes
                libc = ctypes.CDLL("libc.so.6", use_errno=True)
                ok = libc.mlockall(1 | 2) == 0  # MCL_CURRENT | MCL_FUTURE
                self._event({"type": "collector_mlock", "ok": ok})
            except OSError as e:
                self._event({"type": "collector_mlock", "ok": False, "error": repr(e)})
        # resources and families actually usable here
        active = RESOURCES if self.category == "mixed" else ([] if self.category == "idle" else [self.category])
        self.active = active
        fams = {}
        for r in RESOURCES:
            fl = [f for f in cfg["workloads"][r]["families"] if FAMILY_RESOURCE.get(f) == r]
            if r == "memory" and not self.cg.available:
                fl = []  # memory.high control requires cgroups
            if r == "memory" and not (hw.get("swap_total_kb") or 0):
                if "mem_anon_thrash" in fl:
                    self._event({"type": "capability", "message": "no swap: mem_anon_thrash can only "
                                 "throttle at memory.high, results may be weak"})
            fams[r] = fl
        self.families = fams
        need_files = ("io" in active) or ("memory" in active and "mem_pagecache" in fams["memory"])
        if need_files:
            self.io_files = prepare_io_files(cfg, hw, self._event)
        self.work_dir = icfg["work_dir"] if need_files else None
        probe = icfg["work_dir"]
        while probe and not os.path.exists(probe):
            probe = os.path.dirname(probe)
        self.primary_disk = hardware.device_for_path(probe) if probe else None
        ctx = {"cfg": cfg, "hw": hw, "cgroups": self.cg if self.cg.available else None,
               "cgroup_paths": {r: (self.cg.path(r) if self.cg.available else "") for r in RESOURCES},
               "event": self._event, "seed": self.seed, "io_files": self.io_files,
               "session_dir": self.dir, "session_id": self.session_id,
               "max_restarts": cfg["safety"]["max_worker_restarts"]}
        self.ctx = ctx
        calib = None
        if self.calibration_file:
            files = [self.calibration_file] if isinstance(self.calibration_file, str) else list(self.calibration_file)
            calib = {}
            for cf in files:
                with open(cf) as f:
                    rep = json.load(f)
                if rep.get("threshold_fingerprint") != threshold_fingerprint(cfg):
                    self._event({"type": "warning", "message": f"calibration {cf} used a different threshold policy"})
                fam = rep.get("families", {})
                for fdata in fam.values():  # older reports lack the level coordinate
                    for pt in fdata.get("points", []):
                        if pt.get("coord_system") is None and pt.get("some_pct_system") is not None:
                            from .labeling import level_coordinate
                            pt["coord_system"] = level_coordinate(fdata["resource"], pt["some_pct_system"],
                                                                  pt.get("full_pct_system"), cfg["labeling"]["thresholds"])
                calib.update(fam)
                self._event({"type": "calibration_loaded", "file": cf})
            # families of active resources that were never calibrated
            missing = [f for r in active for f in fams[r] if f not in calib]
            if missing:
                self._event({"type": "warning", "message": f"no calibration for {missing}; using defaults"})
        self.calibration = calib
        for r in RESOURCES:
            self.controllers[r] = ResourceController(r, fams[r], cfg, ctx,
                                                     (calib or {}) and {k: v for k, v in calib.items() if FAMILY_RESOURCE.get(k) == r},
                                                     random.Random(self.rng.randrange(1 << 30)))
        # build the timeline
        self.schedule = build_schedule(cfg, self.seed)
        self.segments = self._build_segments()
        with open(os.path.join(self.dir, "schedule.txt"), "w") as f:
            f.write(describe(self.schedule) + "\n")
        self.log("  schedule:\n    " + describe(self.schedule).replace("\n", "\n    "))

    def _build_segments(self) -> list[dict]:
        cfg = self.cfg
        segs = [{"phase": "warmup", "kind": "warmup", "duration_s": float(cfg["labeling"]["warmup_s"]),
                 "targets": {r: 0 for r in RESOURCES}, "episode_id": -1, "group_id": -1}]
        cal = cfg["workloads"]["calibration"]
        self.cal_points: dict = {}
        if cal["enabled"] and self.calibration is None:
            for r in self.active:
                for fam in self.families[r]:
                    for u in cal["steps"]:
                        segs.append({"phase": "calibration", "kind": "calibration",
                                     "duration_s": float(cal["settle_s"] + cal["hold_s"]),
                                     "manual": {r: (fam, float(u))}, "settle_s": float(cal["settle_s"]),
                                     "episode_id": -1, "group_id": -1, "cal_key": (r, fam, float(u))})
                    segs.append({"phase": "calibration", "kind": "calibration_recovery",
                                 "duration_s": float(cal["settle_s"] * 3), "manual": {r: (None, 0.0)},
                                 "episode_id": -1, "group_id": -1})
        for ph in self.schedule:
            s = dict(ph)
            s["phase"] = "collection"
            segs.append(s)
        return segs

    # ================================================================ main loop
    def _open_writers(self):
        fe = self.cfg["storage"]["flush_every"]
        self.w_sys = CsvTableWriter(os.path.join(self.dir, "system_metrics.csv"), flush_every=fe)
        self.w_proc = CsvTableWriter(os.path.join(self.dir, "process_metrics.csv"), PROCESS_COLUMNS, flush_every=fe)
        self.w_trans = CsvTableWriter(os.path.join(self.dir, "transitions.csv"),
                                      ["ts_unix", "sample_index", "phase", "episode_id", "resource",
                                       "from_level", "to_level", "from_name", "to_name"], flush_every=1)
        self.raw = RawSnapshotWriter(os.path.join(self.dir, "raw_snapshots")) if self.cfg["storage"]["raw_snapshots"] else None

    def _loop(self):
        cfg = self.cfg
        sc = cfg["sampling"]
        interval = float(sc["interval_s"])
        self._open_writers()
        sampler = SystemSampler(self.cg if self.cg.available else None, self.primary_disk,
                                keep_raw=self.raw is not None)
        wl_prefix = f"/aios-{self.session_id}/workload" if self.cg.available else None
        pcol = ProcessCollector(wl_prefix)
        labeler = Labeler(cfg)
        safety = SafetyController(cfg, self.hw, self.work_dir)
        proc_every = max(1, int(round(float(sc["process_interval_s"]) / interval)))
        raw_every = max(1, int(round(float(sc["raw_interval_s"]) / interval))) if sc["raw_interval_s"] else 0
        stab = float(cfg["labeling"]["stabilization_s"])

        balance = BalanceTracker()
        self.episodes: dict = {}
        seg_idx = -1
        seg_end = 0.0
        last_target_change = None
        prev_self = collector_self_usage()
        phase_start = {}
        k = 0
        self.cur_phase = "warmup"
        self.cur_index = 0
        sampler.sample()  # prime counters (no row: rates would be missing anyway)
        t0 = time.monotonic() + interval  # first row one full interval after priming
        self.t0_wall = time.time() + interval
        self.n_rows = 0
        self.n_missed = 0
        cal_rows: dict = {}

        while not self.stop_requested:
            scheduled = t0 + k * interval
            now = time.monotonic()
            if now < scheduled:
                time.sleep(scheduled - now)
            now = time.monotonic()
            missed = int((now - scheduled) // interval)
            if missed > 0:
                self.n_missed += missed
                k += missed
                scheduled = t0 + k * interval
                self._event({"type": "missed_samples", "count": missed})
            lateness = now - scheduled
            elapsed = scheduled - t0
            # ---- segment bookkeeping
            while elapsed >= seg_end - 1e-9:
                seg_idx += 1
                if seg_idx >= len(self.segments):
                    break
                seg = self.segments[seg_idx]
                seg["t_start"] = seg_end
                seg_end += seg["duration_s"]
                if seg["phase"] not in phase_start:
                    phase_start[seg["phase"]] = elapsed
                    if seg["phase"] == "collection" and cal_rows:
                        self._finish_calibration(cal_rows)
                        cal_rows = {}
                    self.log(f"-- phase {seg['phase']} at {elapsed:7.1f}s")
                if (seg["kind"] == "balance_hold" and settings(cfg)["adaptive"]
                        and settings(cfg)["enabled"] and cfg["schedule"]["mode"] == "generated"):
                    planned = seg["targets"]
                    seg["targets"] = balance.targets(cfg["session"]["category"], planned)
                    self._event({"type": "balance_decision", "episode_id": seg["episode_id"],
                                 "planned": planned, "chosen": seg["targets"],
                                 "observed": {r: list(c) for r, c in balance.counts.items()}})
                self._enter_segment(seg, now)
                last_target_change = elapsed
            if seg_idx >= len(self.segments):
                break
            seg = self.segments[seg_idx]
            self.cur_phase = seg["phase"]
            self.cur_index = k
            t_work = time.monotonic()
            row, raw, read_cost = sampler.sample()
            labels = labeler.label(row["ts_monotonic"], row)
            transitions = labels.pop("_transitions")
            action, reasons = safety.evaluate(row, lateness)
            if action in ("reduce", "stop"):
                self.safety_events += 1
                self._event({"type": "safety_action", "action": action, "reasons": reasons})
                for c in self.controllers.values():
                    c.apply_safety(action, cfg["safety"]["reduce_factor"])
                for ep in self.episodes.values():
                    if ep.get("open"):
                        ep["safety_limited"] = True
            for c in self.controllers.values():
                for ev in c.step(row, now, action):
                    if ev["type"] == "target_unachievable":
                        key = (seg.get("episode_id"), ev["resource"])
                        if key in self.episodes:
                            self.episodes[key]["unachievable"] = True
                    self._event(ev)
            meta = {
                "session_id": self.session_id, "sample_index": k, "phase": seg["phase"],
                "segment_kind": seg["kind"], "episode_id": seg.get("episode_id", -1),
                "group_id": seg.get("group_id", -1), "elapsed_s": elapsed,
                "is_warmup": 1 if seg["phase"] == "warmup" else 0,
                "seconds_since_target_change": elapsed - last_target_change,
                "is_transient": 1 if (seg["phase"] == "warmup" or elapsed - last_target_change < stab) else 0,
            }
            ctl = {}
            for r in RESOURCES:
                ctl.update(self.controllers[r].columns())
            # process table
            if k % proc_every == 0:
                prow = pcol.collect(row["ts_unix"], k)
                self.w_proc.write_many(prow)
            if raw_every and k % raw_every == 0 and self.raw is not None:
                self.raw.write({"sample_index": k, "ts_unix": row["ts_unix"],
                                "ts_monotonic": row["ts_monotonic"], "files": raw})
            su = collector_self_usage()
            work_ms = (time.monotonic() - t_work) * 1000
            overhead = {"sample_lateness_s": lateness, "missed_samples_before": missed,
                        "sample_read_ms": read_cost * 1000, "sample_work_ms": work_ms,
                        "collector_cpu_ms": (su["cpu_s"] - prev_self["cpu_s"]) * 1000,
                        "collector_rss_kb": su["rss_kb"]}
            prev_self = su
            full = {**meta, **row, **labels, **ctl, **overhead}
            self.w_sys.write(full)
            self.n_rows += 1
            for (res, a, b) in transitions:
                self.w_trans.write({"ts_unix": row["ts_unix"], "sample_index": k, "phase": seg["phase"],
                                    "episode_id": seg.get("episode_id", -1), "resource": res,
                                    "from_level": a, "to_level": b, "from_name": LEVEL_NAMES[a],
                                    "to_name": LEVEL_NAMES[b]})
            if seg["phase"] == "collection":
                if not full["is_transient"]:
                    balance.observe(full)
                self._accumulate_episode(seg, full, elapsed)
            elif seg.get("cal_key") and elapsed - seg["t_start"] >= seg.get("settle_s", 0):
                cal_rows.setdefault(seg["cal_key"], []).append({**full, "_safety": action in ("reduce", "stop")})
            if k % 30 == 0:
                lab = " ".join(f"{r}={labels.get(f'label_{r}')}" for r in RESOURCES)
                tg = " ".join(f"{r}={self.controllers[r].target}" for r in self.active)
                self.log(f"   t={elapsed:7.1f}s {seg['phase']:<11} psi_some cpu={row['psi_cpu_some_pct'] or 0:5.1f} "
                         f"mem={row['psi_memory_some_pct'] or 0:5.1f} io={row['psi_io_some_pct'] or 0:5.1f} | "
                         f"labels {lab} | targets {tg} | {self._ctl_summary()}")
            k += 1
        if self.stop_requested and self.interrupted:
            self._event({"type": "interrupted", "message": "stop requested; data preserved"})
        if cal_rows:
            self._finish_calibration(cal_rows)
        self.timings["sampled_s"] = time.monotonic() - t0
        for ph, st in phase_start.items():
            self.timings[f"{ph}_start_s"] = st
        for ep in self.episodes.values():
            ep["open"] = False

    def _ctl_summary(self) -> str:
        parts = []
        for r in self.active:
            c = self.controllers[r]
            if c.wl:
                parts.append(f"{r}:{c.wl.family} u={c.wl.u:.2f} n={c.wl.pool.n} {c.state}")
        return "; ".join(parts) or "idle"

    def _enter_segment(self, seg: dict, now: float):
        self._event({"type": "segment_start", "segment_kind": seg["kind"], "segment_phase": seg["phase"],
                     "episode_id": seg.get("episode_id"), "duration_s": seg["duration_s"],
                     "targets": seg.get("targets"),
                     "manual": {r: list(v) for r, v in seg.get("manual", {}).items()}})
        if "manual" in seg:
            for r, (fam, u) in seg["manual"].items():
                self.controllers[r].set_manual(fam, u, now)
            for r in RESOURCES:
                if r not in seg["manual"] and self.controllers[r].wl is not None:
                    self.controllers[r].set_manual(None, 0.0, now)
        else:
            for r in RESOURCES:
                self.controllers[r].set_target(int(seg["targets"].get(r, 0)), now)

    # ================================================================ episodes
    def _accumulate_episode(self, seg: dict, row: dict, elapsed: float):
        for r in RESOURCES + ["overall"]:
            if r == "overall":
                tgt = max(seg["targets"].values())
            else:
                tgt = seg["targets"][r]
            key = (seg["episode_id"], r)
            ep = self.episodes.get(key)
            if ep is None:
                ep = self.episodes[key] = {
                    "episode_id": seg["episode_id"], "group_id": seg["group_id"], "kind": seg["kind"],
                    "resource": r, "target_level": tgt, "target_name": LEVEL_NAMES[tgt],
                    "planned_start_s": seg["start_s"], "planned_duration_s": seg["duration_s"],
                    "first_ts": row["ts_unix"], "n": 0, "n_valid": 0, "n_labeled": 0, "hit": 0,
                    "at_or_above": 0, "first_reach_s": None, "some_sys": [], "some_cg": [],
                    "levels": [0] * 5, "families": set(), "open": True,
                    "safety_limited": False, "unachievable": False}
            ep["last_ts"] = row["ts_unix"]
            ep["n"] += 1
            if r != "overall":
                ep["some_sys"].append(row.get(f"psi_{r}_some_pct"))
                ep["some_cg"].append(row.get(f"cg_workload_psi_{r}_some_pct"))
                fam = row.get(f"ctl_{r}_family")
                if fam:
                    ep["families"].add(fam)
            lab = row.get("label_overall" if r == "overall" else f"label_{r}")
            if lab is not None and ep["first_reach_s"] is None and lab == tgt:
                ep["first_reach_s"] = elapsed - seg["t_start"]
            if row["is_transient"]:
                continue
            ep["n_valid"] += 1
            if lab is None:
                continue
            ep["n_labeled"] += 1
            ep["levels"][lab] += 1
            ep["hit"] += lab == tgt
            ep["at_or_above"] += lab >= tgt

    def _episode_rows(self) -> list[dict]:
        rows = []
        for (eid, r), ep in sorted(self.episodes.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            if r != "overall" and r not in self.active and ep["target_level"] == 0:
                continue
            frac = ep["hit"] / ep["n_labeled"] if ep["n_labeled"] else None
            if ep["n_labeled"] == 0:
                status = "no_valid_samples"
            elif frac >= 0.6:
                status = "achieved"
            elif ep["unachievable"]:
                status = "unachievable"
            elif ep["safety_limited"]:
                status = "safety_limited"
            elif frac >= 0.2:
                status = "partial"
            else:
                status = "not_achieved"
            dom = max(range(5), key=lambda l: ep["levels"][l]) if ep["n_labeled"] else None
            rows.append({
                "episode_id": eid, "group_id": ep["group_id"], "kind": ep["kind"], "resource": r,
                "target_level": ep["target_level"], "target_name": ep["target_name"],
                "planned_start_s": ep["planned_start_s"], "planned_duration_s": ep["planned_duration_s"],
                "actual_start_unix": ep["first_ts"], "actual_end_unix": ep["last_ts"],
                "actual_duration_s": ep["last_ts"] - ep["first_ts"] + self.cfg["sampling"]["interval_s"],
                "n_samples": ep["n"], "n_non_transient": ep["n_valid"], "n_labeled": ep["n_labeled"],
                "achieved_fraction": frac,
                "achieved_seconds": ep["hit"] * self.cfg["sampling"]["interval_s"],
                "at_or_above_fraction": ep["at_or_above"] / ep["n_labeled"] if ep["n_labeled"] else None,
                "time_to_reach_s": ep["first_reach_s"],
                "dominant_observed_level": dom,
                "observed_level_counts": "|".join(str(x) for x in ep["levels"]),
                "mean_some_pct_system": _mean(ep["some_sys"]),
                "max_some_pct_system": max([x for x in ep["some_sys"] if x is not None], default=None),
                "mean_some_pct_cgroup": _mean(ep["some_cg"]),
                "families": "|".join(sorted(ep["families"])),
                "safety_limited": int(ep["safety_limited"]), "unachievable_event": int(ep["unachievable"]),
                "status": status,
            })
        return rows

    # ================================================================ calibration
    def _finish_calibration(self, cal_rows: dict):
        fams: dict = {}
        thr = self.cfg["labeling"]["thresholds"]
        from .labeling import classify, level_coordinate
        for (r, fam, u), rows in sorted(cal_rows.items()):
            sys_v = _mean([x.get(f"psi_{r}_some_pct") for x in rows])
            sys_f = _mean([x.get(f"psi_{r}_full_pct") for x in rows]) if r != "cpu" else None
            cg_v = _mean([x.get(f"cg_workload_psi_{r}_some_pct") for x in rows])
            lvl = classify(r, sys_v, sys_f, thr)
            pt = {"u": u, "n_samples": len(rows), "some_pct_system": sys_v, "full_pct_system": sys_f,
                  "some_pct_cgroup": cg_v, "level_system": lvl,
                  "coord_system": level_coordinate(r, sys_v, sys_f, thr),
                  "safety_actions_during": sum(1 for x in rows if x.get("_safety")),
                  "workers": _mean([x.get(f"ctl_{r}_workers") for x in rows]),
                  "evidence": {k: _mean([x.get(k) for x in rows]) for k in CAL_EVIDENCE[r]}}
            f = fams.setdefault(fam, {"resource": r, "points": []})
            f["points"].append(pt)
        for fam, f in fams.items():
            lv = [p["level_system"] for p in f["points"] if p["level_system"] is not None]
            f["max_level"] = max(lv) if lv else 0
            f["max_level_name"] = LEVEL_NAMES[f["max_level"]]
            vals = [p["coord_system"] for p in f["points"]]
            # tolerate 0.1 level of noise between steps
            f["monotonic"] = all(a is not None and b is not None and b >= a - 0.1 for a, b in zip(vals, vals[1:]))
        self.calibration = fams
        self.calibration_report = {"session_id": self.session_id, "policy": self.cfg["labeling"]["policy_version"],
                                   "threshold_fingerprint": threshold_fingerprint(self.cfg), "families": fams}
        with open(os.path.join(self.dir, "calibration.json"), "w") as fp:
            json.dump(self.calibration_report, fp, indent=2)
        for r, c in self.controllers.items():
            c.calib = {k: v for k, v in fams.items() if v["resource"] == r}
        for fam, f in fams.items():
            self.log(f"  calibration {fam:<22} max level={f['max_level_name']:<8} "
                     + " ".join(f"u={p['u']:.2f}:{(p['some_pct_system'] or 0):.1f}%" for p in f["points"]))
        self._event({"type": "calibration_done", "families": {k: v["max_level"] for k, v in fams.items()}})

    # ================================================================ cleanup
    def _cleanup(self):
        for c in self.controllers.values():
            try:
                c.stop()
            except Exception as e:
                self.log(f"cleanup error: {e!r}")
            if c.wl is not None and hasattr(c.wl, "cleanup"):
                c.wl.cleanup()
        import glob
        for p in glob.glob(f"/dev/shm/aios_{self.session_id}_*"):
            try:
                os.remove(p)
            except OSError:
                pass
        for w in ("w_sys", "w_proc", "w_trans", "raw"):
            obj = getattr(self, w, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if self.cg is not None:
            self.cg.teardown()
        if self.io_files and not self.cfg["workloads"]["io"].get("keep_files", False):
            for p in self.io_files.values():
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _finalize(self):
        d = self.dir
        if getattr(self, "episodes", None):
            w = CsvTableWriter(os.path.join(d, "episodes.csv"))
            for r in self._episode_rows():
                w.write(r)
            w.close()
        # feature definitions
        feats = {}
        for name, proc in (("system_metrics", False), ("process_metrics", True)):
            p = os.path.join(d, f"{name}.csv")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    header = f.readline().strip().split(",")
                feats[name] = describe_columns(header, process=proc)
        with open(os.path.join(d, "features.json"), "w") as f:
            json.dump(feats, f, indent=1)
        meta = {
            "schema_version": SCHEMA_VERSION, "aios_version": __version__,
            "session_id": self.session_id, "category": self.category, "seed": self.seed,
            "started_utc": self.started_utc, "ended_utc": datetime.now(timezone.utc).isoformat(),
            "requested_duration_s": self.cfg["session"]["duration_s"],
            "interrupted": self.interrupted, "fatal_error": getattr(self, "fatal", None),
            "rows": getattr(self, "n_rows", 0), "missed_samples": getattr(self, "n_missed", 0),
            "safety_actions": self.safety_events,
            "timings": self.timings,
            "threshold_policy": self.cfg["labeling"]["policy_version"],
            "cpu_label_definition": {
                "measurement": "system CPU PSI some interval percentage",
                "aggregation": "arithmetic mean of sustained sample window",
                "thresholds": self.cfg["labeling"]["thresholds"]["cpu"],
                "window_s": self.cfg["labeling"]["sustained_window_s"],
                "deadlock_ground_truth": False,
            },
            "threshold_fingerprint": threshold_fingerprint(self.cfg),
            "config_fingerprint": config_fingerprint(self.cfg),
            "config": self.cfg, "hardware": getattr(self, "hw", None),
            "active_resources": getattr(self, "active", None),
            "families": getattr(self, "families", None),
            "schedule": getattr(self, "schedule", None),
            "calibration_source": self.calibration_file or ("calibration.json" if os.path.exists(os.path.join(d, "calibration.json")) else None),
            "cgroup_errors": self.cg.errors if self.cg else None,
        }
        with open(os.path.join(d, "session.json"), "w") as f:
            json.dump(meta, f, indent=2, default=str)
        self.events.close()
        # storage optimisation (verified, lossless)
        self.log("-- storage: converting and verifying")
        rep = finalize_tables(d, ["system_metrics", "process_metrics", "episodes", "transitions"],
                              self.cfg["storage"], self.log)
        with open(os.path.join(d, "storage_report.json"), "w") as f:
            json.dump(rep, f, indent=2)
        # validation
        from .validation import validate_session
        vrep = validate_session(d)
        self.log(f"-- validation: {vrep['summary']}")
        write_manifest(d)


def write_manifest(d: str) -> None:
    files = {}
    for root, _, names in os.walk(d):
        for n in sorted(names):
            if n == "manifest.json":
                continue
            p = os.path.join(root, n)
            files[os.path.relpath(p, d)] = {"bytes": os.path.getsize(p), "sha256": sha256_file(p)}
    with open(os.path.join(d, "manifest.json"), "w") as f:
        json.dump({"files": files}, f, indent=1)
