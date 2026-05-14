"""
Bulk-load a slim PPS CSV (produced by slim_pps.py) into the backend SQLite.

Usage
-----
    python scripts/load_pps.py <path/to/slim.csv.gz> [--db <cache.db>]

Replaces the entire pps_papers table in one transaction. Updates the
`meta` row `pps_version` (parsed from the input filename's date suffix),
`pps_count`, and `pps_loaded_at` so the backend / frontend can show the
current dataset version.

Filename convention: dates are extracted from the basename, e.g.
"all_problematic_papers_2026-05-14.slim.csv.gz" -> version "2026-05-14".
If no YYYY-MM-DD is found, today's date is used.
"""
from __future__ import annotations

import argparse
import csv
import datetime
import gzip
import re
import sqlite3
import sys
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent.parent       # repo root
DEFAULT_DB = HERE / "cache.db"
SCHEMA_FILE = HERE / "schema.sql"

DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def parse_version(src: Path) -> str:
    m = DATE_RE.search(src.stem)
    return m.group(1) if m else datetime.date.today().isoformat()


def open_csv(src: Path):
    if src.suffix == ".gz":
        return gzip.open(src, "rt", encoding="utf-8", newline="")
    return src.open("r", encoding="utf-8", newline="")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("src", type=Path, help="Slim PPS CSV (gzipped or plain).")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB,
                    help=f"SQLite path (default: {DEFAULT_DB.name} next to app.py).")
    args = ap.parse_args()

    if not args.src.exists():
        print(f"error: {args.src} not found", file=sys.stderr)
        return 2

    version = parse_version(args.src)
    print(f"Loading {args.src.name} -> {args.db}")
    print(f"  pps_version = {version}")

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA journal_mode=WAL")
    # Ensure schema exists (also creates pps_papers + meta if missing).
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))

    t0 = time.time()
    n_in, n_loaded = 0, 0
    BATCH = 5_000

    with open_csv(args.src) as f:
        reader = csv.DictReader(f)
        if "doi" not in reader.fieldnames or "detectors" not in reader.fieldnames:
            print(f"error: slim CSV missing 'doi'/'detectors' columns. "
                  f"Got: {reader.fieldnames}", file=sys.stderr)
            return 3

        # One big transaction for speed. Wrap in try/except so we don't
        # leave a half-loaded table on disk.
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")
            cur.execute("DELETE FROM pps_papers")

            batch: list[tuple[str, str]] = []
            for row in reader:
                n_in += 1
                doi = (row.get("doi") or "").strip().lower()
                det = (row.get("detectors") or "").strip()
                if not doi or not det:
                    continue
                batch.append((doi, det))
                if len(batch) >= BATCH:
                    cur.executemany(
                        "INSERT OR IGNORE INTO pps_papers (doi, detectors) VALUES (?, ?)",
                        batch,
                    )
                    n_loaded += len(batch)
                    batch.clear()
                    if n_loaded % 200_000 == 0:
                        print(f"  ...{n_loaded:,} rows", flush=True)
            if batch:
                cur.executemany(
                    "INSERT OR IGNORE INTO pps_papers (doi, detectors) VALUES (?, ?)",
                    batch,
                )
                n_loaded += len(batch)

            actual = cur.execute("SELECT COUNT(*) FROM pps_papers").fetchone()[0]

            now = int(time.time())
            cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        ("pps_version", version))
            cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        ("pps_count", str(actual)))
            cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        ("pps_loaded_at", str(now)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s")
    print(f"  rows read:    {n_in:,}")
    print(f"  rows in DB:   {actual:,}")
    print(f"  pps_version:  {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
