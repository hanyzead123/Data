"""AIOS — Intelligent System Pressure Data Collection Framework.

Generates genuine CPU / memory / disk-I/O pressure on Linux, measures the
operating system's real response through kernel interfaces (PSI, /proc,
/sys, cgroup v2) and writes labelled, losslessly stored time-series datasets.
"""

__version__ = "0.2.0"
SCHEMA_VERSION = "1.1"
