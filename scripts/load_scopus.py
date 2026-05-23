"""
Bulk-load the gzipped Scopus CSVs produced by ``build_scopus.py`` into the
backend SQLite cache (``cache.db``). Replaces the existing rows in both
``scopus_sources`` and ``scopus_discontinued`` atomically — old rows are
dropped first so a stale row from a previous month never lingers.

Run
---
    python scripts/load_scopus.py                       # uses data/*.csv.gz
    python scripts/load_scopus.py --data path/to/dir    # custom dir
    python scripts/load_scopus.py --version 2026-03     # override meta version

On PythonAnywhere
-----------------
    cd ~/journal-trends-backend
    git pull                                            # bring scripts up to date
    # upload data/scopus_sources.csv.gz + data/scopus_discontinued.csv.gz
    python3 scripts/load_scopus.py
    touch /var/www/<your>_pythonanywhere_com_wsgi.py    # reload
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import sqlite3
import time
from pathlib import Path


HERE          = Path(__file__).resolve().parent
DEFAULT_DATA  = HERE.parent / "data"
DB_PATH       = HERE.parent / "cache.db"
SCHEMA_PATH   = HERE.parent / "schema.sql"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Apply schema.sql so the Scopus tables exist before we load."""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()


def load_sources(conn: sqlite3.Connection, path: Path) -> int:
    """
    Materialise rows up front, DELETE + executemany + explicit commit, then
    SELECT COUNT(*) to verify the data actually landed before returning.

    The earlier generator-backed executemany pattern set the meta count from
    `cur.rowcount` but on at least one Python/SQLite combination (PA's
    3.10 + libsqlite) left the table empty after the loader exited. The
    materialise + per-step commit + post-commit count avoids that whole
    class of "looked like it worked but didn't" silent failures.
    """
    if not path.exists():
        raise SystemExit(f"missing {path}")
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        rows = [
            (row["issn"], row["eissn"], row["source_title"], row["active"], row["coverage"])
            for row in csv.DictReader(f)
        ]
    print(f"  sources CSV:        parsed {len(rows)} rows from {path.name}")

    conn.execute("DELETE FROM scopus_sources")
    conn.executemany(
        """INSERT INTO scopus_sources
             (issn, eissn, source_title, active, coverage)
           VALUES (?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()  # explicit so the verification SELECT below sees the data
    n = conn.execute("SELECT COUNT(*) FROM scopus_sources").fetchone()[0]
    print(f"  scopus_sources:     {n} rows in DB after commit")
    if n != len(rows):
        raise SystemExit(
            f"row-count mismatch after commit: parsed {len(rows)} but DB has {n} — abort"
        )
    return n


def load_discontinued(conn: sqlite3.Connection, path: Path) -> int:
    """Same bulletproof pattern as load_sources — see its docstring."""
    if not path.exists():
        raise SystemExit(f"missing {path}")
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        rows = [
            (
                row["issn"],
                row["eissn"],
                row["source_title"],
                row["indexation_change"],
                int(row["year"]) if (row["year"] or "").isdigit() else None,
            )
            for row in csv.DictReader(f)
        ]
    print(f"  discontinued CSV:   parsed {len(rows)} rows from {path.name}")

    conn.execute("DELETE FROM scopus_discontinued")
    conn.executemany(
        """INSERT INTO scopus_discontinued
             (issn, eissn, source_title, indexation_change, year)
           VALUES (?, ?, ?, ?, ?)""",
        rows,
    )
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM scopus_discontinued").fetchone()[0]
    print(f"  scopus_discontinued: {n} rows in DB after commit")
    if n != len(rows):
        raise SystemExit(
            f"row-count mismatch after commit: parsed {len(rows)} but DB has {n} — abort"
        )
    return n


def write_meta(conn: sqlite3.Connection, version: str,
               sources_count: int, discontinued_count: int) -> None:
    now = int(time.time())
    pairs = [
        ("scopus_version",            version),
        ("scopus_sources_count",      str(sources_count)),
        ("scopus_discontinued_count", str(discontinued_count)),
        ("scopus_loaded_at",          str(now)),
    ]
    conn.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", pairs)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA,
                    help="Directory holding scopus_sources.csv.gz + scopus_discontinued.csv.gz + scopus_meta.json")
    ap.add_argument("--version", default=None,
                    help="Override version label (default: read from data/scopus_meta.json)")
    args = ap.parse_args()

    sources_path      = args.data / "scopus_sources.csv.gz"
    discontinued_path = args.data / "scopus_discontinued.csv.gz"
    meta_path         = args.data / "scopus_meta.json"

    if not args.version and meta_path.exists():
        args.version = json.loads(meta_path.read_text(encoding="utf-8")).get("version") or "unknown"
    version = args.version or "unknown"

    print(f"opening {DB_PATH} ...")
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        ensure_schema(conn)

        # Snapshot the row counts of tables we MUST NOT touch — fail loud
        # if any of them shift while we're loading. Belt-and-braces against
        # an accidental DROP/DELETE in some future refactor of this script.
        def _count(table):
            if not conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                return None
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        before = {t: _count(t) for t in ("stats", "pps_papers")}
        print(f"  before (untouched): {before}")

        n_src = load_sources(conn, sources_path)
        n_dis = load_discontinued(conn, discontinued_path)
        write_meta(conn, version, n_src, n_dis)
        conn.commit()

        after = {t: _count(t) for t in ("stats", "pps_papers")}
        print(f"  after  (untouched): {after}")
        if before != after:
            raise SystemExit(
                f"untouched table counts changed: {before} -> {after} — abort"
            )
    finally:
        conn.close()

    print(f"  meta version:         {version}")


if __name__ == "__main__":
    main()
