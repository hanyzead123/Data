"""Storage and export layer.

During collection every table is streamed to CSV (crash-tolerant, flushed
regularly, human-readable).  Floats are written with ``repr`` which is
round-trip exact, so the CSV is a lossless record of the in-memory values.
After the session, tables are converted to Parquet + Zstandard in bounded
batches and verified value-by-value against the CSV.  Only after a passing
verification is the CSV removed.  Without pyarrow (or if verification
fails) the CSV is replaced by a byte-exact zstd archive whose decompressed
SHA-256 is checked against the original first.

Missing values are empty CSV fields and Parquet nulls.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from typing import Iterable, Optional

try:  # Python >= 3.14
    from compression import zstd as _zstd
except ImportError:  # pragma: no cover
    _zstd = None

try:
    import pyarrow as pa
    import pyarrow.csv as pacsv
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover
    pa = pacsv = pq = None


def has_parquet() -> bool:
    return pq is not None


def has_zstd() -> bool:
    return _zstd is not None


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return ""  # never written by collectors; treated as missing
        return repr(v)
    return str(v)


class CsvTableWriter:
    def __init__(self, path: str, columns: Optional[list[str]] = None, flush_every: int = 10):
        self.path = path
        self.columns = list(columns) if columns else None
        self.f = open(path, "w", newline="", encoding="utf-8")
        self.w = csv.writer(self.f, lineterminator="\n")
        self.n = 0
        self.flush_every = max(1, flush_every)
        if self.columns:
            self.w.writerow(self.columns)

    def write(self, row: dict) -> None:
        if self.columns is None:
            self.columns = list(row.keys())
            self.w.writerow(self.columns)
        extra = set(row) - set(self.columns)
        if extra:
            raise ValueError(f"{os.path.basename(self.path)}: unexpected columns {sorted(extra)[:5]}")
        self.w.writerow([_fmt(row.get(c)) for c in self.columns])
        self.n += 1
        if self.n % self.flush_every == 0:
            self.f.flush()

    def write_many(self, rows: Iterable[dict]) -> None:
        for r in rows:
            self.write(r)

    def close(self) -> None:
        if not self.f.closed:
            self.f.flush()
            os.fsync(self.f.fileno())
            self.f.close()


class JsonlWriter:
    def __init__(self, path: str):
        self.f = open(path, "a", encoding="utf-8")

    def write(self, obj: dict) -> None:
        self.f.write(json.dumps(obj, default=str, sort_keys=True) + "\n")
        self.f.flush()

    def close(self) -> None:
        if not self.f.closed:
            self.f.close()


class RawSnapshotWriter:
    """Append-only compressed JSON-lines archive of raw kernel file text.

    zstd frames are closed every ``flush_every`` records so an interrupted
    session still leaves a decodable archive.
    """

    def __init__(self, path_base: str, flush_every: int = 30, level: int = 6):
        self.flush_every = flush_every
        self.n = 0
        if _zstd is not None:
            self.path = path_base + ".jsonl.zst"
            self.f = _zstd.ZstdFile(self.path, "w", level=level)
            self.kind = "zstd"
        else:  # pragma: no cover
            import lzma
            self.path = path_base + ".jsonl.xz"
            self.f = lzma.open(self.path, "wb")
            self.kind = "xz"

    def write(self, rec: dict) -> None:
        self.f.write((json.dumps(rec, separators=(",", ":")) + "\n").encode())
        self.n += 1
        if self.kind == "zstd" and self.n % self.flush_every == 0:
            self.f.flush(_zstd.ZstdFile.FLUSH_FRAME)

    def close(self) -> None:
        self.f.close()


def open_raw(path: str):
    if path.endswith(".zst"):
        return _zstd.open(path, "rt", encoding="utf-8")
    import lzma
    return lzma.open(path, "rt", encoding="utf-8")


# ------------------------------------------------------------------ hashing
def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ typing
def infer_csv_types(path: str) -> dict:
    """Column -> 'int' | 'float' | 'string' using every value in the file."""
    with open(path, newline="", encoding="utf-8") as f:
        r = csv.reader(f)
        header = next(r)
        kinds = ["int"] * len(header)
        seen = [False] * len(header)
        for row in r:
            for i, v in enumerate(row):
                if v == "" or kinds[i] == "string":
                    continue
                seen[i] = True
                if kinds[i] == "int":
                    try:
                        int(v)
                        continue
                    except ValueError:
                        kinds[i] = "float"
                if kinds[i] == "float":
                    try:
                        float(v)
                    except ValueError:
                        kinds[i] = "string"
    # all-missing columns: keep as float (nullable) for schema stability
    return {h: (k if seen[i] else "float") for i, (h, k) in enumerate(zip(header, kinds))}


def _parse(v: str, kind: str):
    if v == "":
        return None
    if kind == "int":
        return int(v)
    if kind == "float":
        return float(v)
    return v


# ------------------------------------------------------------------ parquet
def csv_to_parquet(csv_path: str, parquet_path: str, compression: str = "zstd",
                   level: int = 9, batch_rows: int = 50_000) -> dict:
    if pq is None:
        raise RuntimeError("pyarrow not installed")
    types = infer_csv_types(csv_path)
    amap = {"int": pa.int64(), "float": pa.float64(), "string": pa.string()}
    schema = pa.schema([(c, amap[t]) for c, t in types.items()])
    tmp = parquet_path + ".tmp"
    rows = 0
    with open(csv_path, newline="", encoding="utf-8") as f:
        r = csv.reader(f)
        header = next(r)
        kinds = [types[h] for h in header]
        writer = pq.ParquetWriter(tmp, schema, compression=compression,
                                  compression_level=level, write_statistics=True)
        try:
            cols: list[list] = [[] for _ in header]
            for row in r:
                for i, v in enumerate(row):
                    cols[i].append(_parse(v, kinds[i]))
                rows += 1
                if rows % batch_rows == 0:
                    writer.write_table(pa.table(cols, schema=schema))
                    cols = [[] for _ in header]
            if cols and cols[0]:
                writer.write_table(pa.table(cols, schema=schema))
        finally:
            writer.close()
    os.replace(tmp, parquet_path)
    return {"rows": rows, "columns": len(types), "types": types}


def verify_parquet_against_csv(csv_path: str, parquet_path: str) -> dict:
    """Exact value-by-value comparison. Returns {'ok': bool, ...}."""
    pf = pq.ParquetFile(parquet_path)
    types = {f.name: ("int" if pa.types.is_integer(f.type) else
                      "float" if pa.types.is_floating(f.type) else "string")
             for f in pf.schema_arrow}
    mismatches = 0
    first = None
    n = 0
    with open(csv_path, newline="", encoding="utf-8") as f:
        r = csv.reader(f)
        header = next(r)
        if header != pf.schema_arrow.names:
            return {"ok": False, "error": "column order/name mismatch"}
        kinds = [types[h] for h in header]
        it = iter(r)
        for batch in pf.iter_batches(batch_size=20_000):
            cols = [c.to_pylist() for c in batch.columns]
            for j in range(batch.num_rows):
                try:
                    row = next(it)
                except StopIteration:
                    return {"ok": False, "error": "parquet has more rows", "rows": n}
                for i, v in enumerate(row):
                    a = _parse(v, kinds[i])
                    b = cols[i][j]
                    if a != b and not (isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b)):
                        mismatches += 1
                        if first is None:
                            first = {"row": n, "column": header[i], "csv": v, "parquet": b}
                n += 1
        if next(it, None) is not None:
            return {"ok": False, "error": "csv has more rows", "rows": n}
    return {"ok": mismatches == 0, "rows": n, "mismatches": mismatches, "first_mismatch": first}


# ------------------------------------------------------------------ zstd archive
def zstd_archive(path: str, level: int = 19) -> dict:
    if _zstd is None:
        raise RuntimeError("zstd unavailable")
    dst = path + ".zst"
    src_hash = sha256_file(path)
    with open(path, "rb") as fi, _zstd.ZstdFile(dst + ".tmp", "w", level=level) as fo:
        for chunk in iter(lambda: fi.read(1 << 20), b""):
            fo.write(chunk)
    os.replace(dst + ".tmp", dst)
    # verify by decompressing
    h = hashlib.sha256()
    with _zstd.open(dst, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    ok = h.hexdigest() == src_hash
    return {"ok": ok, "src_sha256": src_hash, "archive": dst,
            "src_bytes": os.path.getsize(path), "archive_bytes": os.path.getsize(dst)}


def read_table(session_dir: str, name: str) -> list[dict]:
    """Read a table back as list of dicts from Parquet, CSV or CSV.zst."""
    pqp = os.path.join(session_dir, f"{name}.parquet")
    if os.path.exists(pqp) and pq is not None:
        return pq.read_table(pqp).to_pylist()
    csvp = os.path.join(session_dir, f"{name}.csv")
    if os.path.exists(csvp):
        fobj = open(csvp, newline="", encoding="utf-8")
        types = infer_csv_types(csvp)
    elif os.path.exists(csvp + ".zst"):
        data = _zstd.decompress(open(csvp + ".zst", "rb").read()).decode()
        tmp = io.StringIO(data)
        fobj = tmp
        # type inference on the decompressed text
        import tempfile
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".csv", encoding="utf-8") as t:
            t.write(data)
        types = infer_csv_types(t.name)
        os.unlink(t.name)
    else:
        raise FileNotFoundError(f"no table {name} in {session_dir}")
    with fobj:
        r = csv.reader(fobj)
        header = next(r)
        return [{h: _parse(v, types[h]) for h, v in zip(header, row)} for row in r]


def finalize_tables(session_dir: str, tables: list[str], scfg: dict, log=print) -> dict:
    """Convert, verify and (optionally) archive each CSV table."""
    report = {}
    for name in tables:
        csvp = os.path.join(session_dir, f"{name}.csv")
        if not os.path.exists(csvp):
            continue
        entry: dict = {"csv_bytes": os.path.getsize(csvp), "csv_sha256": sha256_file(csvp)}
        verified = False
        if scfg.get("parquet") and has_parquet():
            pqp = os.path.join(session_dir, f"{name}.parquet")
            try:
                info = csv_to_parquet(csvp, pqp, scfg["parquet_compression"], scfg["parquet_compression_level"])
                ver = verify_parquet_against_csv(csvp, pqp)
                entry.update({"parquet_rows": info["rows"], "parquet_bytes": os.path.getsize(pqp),
                              "parquet_sha256": sha256_file(pqp), "parquet_verify": ver})
                verified = ver["ok"]
                if not verified:
                    log(f"[storage] {name}: parquet verification FAILED {ver}; keeping CSV")
                    os.remove(pqp)
            except Exception as e:  # keep CSV on any failure
                entry["parquet_error"] = repr(e)
        elif scfg.get("parquet"):
            entry["parquet_error"] = "pyarrow not installed"
        # Without a verified Parquet copy, keep the information as a
        # byte-exact zstd archive.  With one, an archive is only made on
        # request (it would be a redundant second copy).
        archived = False
        want_archive = scfg.get("archive_csv_zstd") or not verified
        if want_archive and has_zstd() and not scfg.get("keep_csv"):
            a = zstd_archive(csvp)
            entry["csv_zstd"] = {k: v for k, v in a.items() if k != "archive"}
            archived = a["ok"]
            if not archived:
                os.remove(a["archive"])
        # remove the plain CSV only when an exact copy of its information exists
        if not scfg.get("keep_csv") and (archived or verified):
            os.remove(csvp)
            entry["csv_removed"] = True
        else:
            entry["csv_removed"] = False
        report[name] = entry
    return report
