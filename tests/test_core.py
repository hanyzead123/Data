"""Unit tests (stdlib unittest; also runnable with pytest).

Run:  python -m unittest discover -s tests -v
"""

import json
import math
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aios import procfs, storage  # noqa: E402
from aios.config import ConfigError, DEFAULTS, load_config  # noqa: E402
from aios.labeling import Labeler, classify, level_coordinate, level_for, target_setpoint  # noqa: E402
from aios.sampler import _rate  # noqa: E402
from aios.schedule import build_schedule  # noqa: E402

PSI = """some avg10=12.50 avg60=3.10 avg300=0.70 total=123456789
full avg10=1.00 avg60=0.20 avg300=0.05 total=4567
"""
STAT = """cpu  100 5 50 1000 20 3 2 1 0 0
cpu0 50 2 25 500 10 1 1 0 0 0
cpu1 50 3 25 500 10 2 1 1 0 0
intr 999 1 2
ctxt 5000
btime 1700000000
processes 4242
procs_running 3
procs_blocked 1
"""
PIDSTAT = ("1234 (my (weird) proc) S 1 1234 1234 0 -1 4194560 500 0 7 0 120 30 0 0 20 0 4 0 "
           "98765 104857600 2560 18446744073709551615 1 1 0 0 0 0 0 0 0 0 0 0 17 3 0 0 11 0 0")


class TestParsers(unittest.TestCase):
    def test_psi(self):
        p = procfs.parse_psi(PSI)
        self.assertEqual(p["some"]["total"], 123456789)
        self.assertEqual(p["full"]["avg10"], 1.0)

    def test_stat(self):
        s = procfs.parse_stat(STAT)
        self.assertEqual(s["cpu"]["idle"], 1000)
        self.assertEqual(len(s["cpus"]), 2)
        self.assertEqual(s["ctxt"], 5000)
        self.assertEqual(s["procs_blocked"], 1)

    def test_cpu_fraction(self):
        a = {"user": 0, "nice": 0, "system": 0, "idle": 0, "iowait": 0, "irq": 0, "softirq": 0, "steal": 0}
        b = dict(a, user=30, idle=70)
        f = procfs.cpu_busy_fraction(a, b)
        self.assertAlmostEqual(f["user"], 0.3)
        self.assertIsNone(procfs.cpu_busy_fraction(a, a)["user"])

    def test_pid_stat_with_parens(self):
        s = procfs.parse_pid_stat(PIDSTAT)
        self.assertEqual(s["comm"], "my (weird) proc")
        self.assertEqual(s["ppid"], 1)
        self.assertEqual(s["minflt"], 500)
        self.assertEqual(s["majflt"], 7)
        self.assertEqual(s["utime"], 120)
        self.assertEqual(s["num_threads"], 4)
        self.assertEqual(s["starttime"], 98765)
        self.assertEqual(s["rss_pages"], 2560)
        self.assertEqual(s["delayacct_blkio_ticks"], 11)

    def test_diskstats(self):
        t = "   8      48 sdd 100 5 800 40 200 10 1600 90 2 120 130 0 0 0 0 7 3\n"
        d = procfs.parse_diskstats(t)["sdd"]
        self.assertEqual(d["writes"], 200)
        self.assertEqual(d["in_flight"], 2)
        self.assertEqual(d["flushes"], 7)

    def test_loadavg(self):
        l = procfs.parse_loadavg("1.50 0.75 0.25 3/456 7890\n")
        self.assertEqual(l["sched_runnable"], 3)
        self.assertEqual(l["load1"], 1.5)

    def test_io_stat(self):
        t = "8:48 rbytes=10 wbytes=20 rios=1 wios=2 dbytes=0 dios=0\n8:32 rbytes=5 wbytes=0 rios=1 wios=0 dbytes=0 dios=0\n"
        self.assertEqual(procfs.parse_io_stat(t)["rbytes"], 15)

    def test_rate_never_invents(self):
        self.assertIsNone(_rate(5, None, 1.0))
        self.assertIsNone(_rate(4, 5, 1.0))  # counter reset
        self.assertIsNone(_rate(5, 4, 0.0))
        self.assertEqual(_rate(15, 5, 2.0), 5.0)


class TestLabeling(unittest.TestCase):
    T = DEFAULTS["labeling"]["thresholds"]

    def test_levels(self):
        b = [5, 20, 40, 70]
        self.assertEqual(level_for(0.0, b), 0)
        self.assertEqual(level_for(5.0, b), 1)
        self.assertEqual(level_for(39.99, b), 2)
        self.assertEqual(level_for(100, b), 4)
        self.assertIsNone(level_for(None, b))

    def test_full_escalates(self):
        # memory some low but full high -> full decides
        self.assertEqual(classify("memory", 3.0, 30.0, self.T), 4)
        self.assertEqual(classify("memory", 3.0, 0.0, self.T), 1)
        self.assertIsNone(classify("memory", None, 30.0, self.T))

    def test_level_coordinate_matches_classify(self):
        rng = random.Random(3)
        for _ in range(5000):
            r = rng.choice(["cpu", "memory", "io"])
            some = rng.uniform(0, 100)
            full = None if r == "cpu" else rng.uniform(0, some)
            c = level_coordinate(r, some, full, self.T)
            self.assertEqual(min(4, int(c)), classify(r, some, full, self.T), (r, some, full, c))

    def test_setpoint_inside_band(self):
        for r in ("cpu", "memory", "io"):
            for lvl in range(1, 5):
                sp = target_setpoint(r, lvl, self.T)
                self.assertEqual(level_for(sp, self.T[r]["some"]), lvl)

    def test_sustained_window_and_independence(self):
        cfg = load_config()
        lab = Labeler(cfg)
        out = None
        for i in range(15):
            row = {"psi_cpu_some_pct": 50.0, "psi_memory_some_pct": 0.0, "psi_memory_full_pct": 0.0,
                   "psi_io_some_pct": 0.0, "psi_io_full_pct": 0.0,
                   # a requested target must have no influence on labels
                   "target_cpu": 0, "ctl_cpu_intensity": 1.0}
            out = lab.label(float(i), row)
            if i < 9:
                self.assertIsNone(out["label_cpu"], f"sustained label before window full (i={i})")
        self.assertEqual(out["label_cpu"], 3)
        self.assertEqual(out["label_cpu_inst"], 3)
        self.assertEqual(out["label_overall"], 3)
        self.assertEqual(out["label_dominant_resource"], "cpu")

    def test_missing_keeps_sustained_missing(self):
        cfg = load_config()
        lab = Labeler(cfg)
        for i in range(12):
            v = None if i == 5 else 10.0
            out = lab.label(float(i), {"psi_cpu_some_pct": v, "psi_memory_some_pct": 0.0, "psi_memory_full_pct": 0.0,
                                       "psi_io_some_pct": 0.0, "psi_io_full_pct": 0.0})
        self.assertIsNone(out["label_cpu"])  # window still contains the missing sample


class TestStorage(unittest.TestCase):
    def test_float_repr_roundtrip_and_parquet(self):
        rng = random.Random(1)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.csv")
            w = storage.CsvTableWriter(p)
            rows = []
            for i in range(500):
                r = {"i": i, "f": rng.random() * 10 ** rng.randint(-8, 8), "tiny": 5e-324 if i == 3 else 0.1 + 0.2,
                     "missing": None if i % 2 else 1.5, "s": f"proc {i}", "big": 2 ** 62 + i}
                rows.append(r)
                w.write(r)
            w.close()
            back = storage.read_table(d, "t")
            self.assertEqual(back, rows)
            if storage.has_parquet():
                pq = os.path.join(d, "t.parquet")
                storage.csv_to_parquet(p, pq)
                v = storage.verify_parquet_against_csv(p, pq)
                self.assertTrue(v["ok"], v)
                self.assertEqual(storage.read_table(d, "t"), rows)
            if storage.has_zstd():
                a = storage.zstd_archive(p)
                self.assertTrue(a["ok"])

    def test_writer_rejects_schema_drift(self):
        with tempfile.TemporaryDirectory() as d:
            w = storage.CsvTableWriter(os.path.join(d, "x.csv"))
            w.write({"a": 1})
            with self.assertRaises(ValueError):
                w.write({"a": 1, "b": 2})
            w.close()


class TestSchedule(unittest.TestCase):
    def test_reproducible_and_exact(self):
        for cat in ("cpu", "memory", "io", "mixed"):
            cfg = load_config(overrides={"session": {"category": cat, "duration_s": 1200}})
            a = build_schedule(cfg, 42)
            b = build_schedule(cfg, 42)
            c = build_schedule(cfg, 43)
            self.assertEqual(a, b)
            self.assertNotEqual(a, c)
            self.assertAlmostEqual(sum(p["duration_s"] for p in a), 1200.0, places=6)
            self.assertEqual(max(p["targets"][r] for p in a for r in p["targets"]) >= 3, True)
            self.assertEqual(a[-1]["kind"], "recovery")
            for p0, p1 in zip(a, a[1:]):
                self.assertAlmostEqual(p0["start_s"] + p0["duration_s"], p1["start_s"], places=6)

    def test_short_session(self):
        cfg = load_config(overrides={"session": {"category": "cpu", "duration_s": 120}})
        s = build_schedule(cfg, 1)
        self.assertAlmostEqual(sum(p["duration_s"] for p in s), 120.0, places=6)

    def test_explicit(self):
        cfg = load_config(overrides={"session": {"category": "cpu", "duration_s": 100},
                                     "schedule": {"mode": "explicit", "phases": [
                                         {"duration_s": 30, "target": "normal"},
                                         {"duration_s": 40, "target": "high"}]}})
        s = build_schedule(cfg, 0)
        self.assertEqual([p["targets"]["cpu"] for p in s], [0, 3, 0])
        self.assertAlmostEqual(sum(p["duration_s"] for p in s), 100.0)


class TestConfig(unittest.TestCase):
    def test_bad_thresholds(self):
        with self.assertRaises(ConfigError):
            load_config(overrides={"labeling": {"thresholds": {"cpu": {"some": [5, 4, 40, 70]}}}})

    def test_bad_category(self):
        with self.assertRaises(ConfigError):
            load_config(overrides={"session": {"category": "gpu"}})


if __name__ == "__main__":
    unittest.main()
