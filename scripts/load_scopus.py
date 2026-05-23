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
    if not path.exists():
        raise SystemExit(f"missing {path}")
    n = 0
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        r = csv.DictReader(f)
        conn.execute("DELETE FROM scopus_sources")
        cur = conn.cursor()
        cur.executemany(
            """INSERT INTO scopus_sources
                 (issn, eissn, source_title, active, coverage)
               VALUES (?, ?, ?, ?, ?)""",
            (
                (row["issn"], row["eissn"], row["source_title"], row["active"], row["coverage"])
                for row in r
            ),
        )
        n = cur.rowcount
    return n


def load_discontinued(conn: sqlite3.Connection, path: Path) -> int:
    if not path.exists():
        raise SystemExit(f"missing {path}")
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        r = csv.DictReader(f)
        conn.execute("DELETE FROM scopus_discontinued")
        cur = conn.cursor()
        rows = [
            (
                row["issn"],
                row["eissn"],
                row["source_title"],
                row["indexation_change"],
                int(row["year"]) if (row["year"] or "").isdigit() else None,
            )
            for row in r
        ]
        cur.executemany(
            """INSERT INTO scopus_discontinued
                 (issn, eissn, source_title, indexation_change, year)
               VALUES (?, ?, ?, ?, ?)""",
            rows,
        )
        return len(rows)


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
        with conn:
            n_src = load_sources(conn, sources_path)
            n_dis = load_discontinued(conn, discontinued_path)
            write_meta(conn, version, n_src, n_dis)
    finally:
        conn.close()

    print(f"  scopus_sources:       {n_src:>6} rows")
    print(f"  scopus_discontinued:  {n_dis:>6} rows")
    print(f"  meta version:         {version}")


if __name__ == "__main__":
    main()
