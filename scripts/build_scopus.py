"""
Strip the monthly Scopus "extension list" xlsx down to two compact, gzipped
CSVs that ``load_scopus.py`` can ingest.

Source file (download from Elsevier; updated monthly):
    ext_list_<Mon>_<Year>.xlsx

Sheets consumed:
  - "Scopus Sources <Mon>. <Year>"
      -> data/scopus_sources.csv.gz
        cols: issn, eissn, source_title, active, coverage
  - "Discontinued Titles <Mon>. <Year>"
      -> data/scopus_discontinued.csv.gz
        cols: issn, eissn, source_title, indexation_change, year

ISSN normalisation: pad to 8 chars with leading zeros, uppercase, insert the
dash so we end up with the canonical XXXX-XXXX form. Excel sometimes drops
leading zeros if the cell was typed as a number; the zfill defends against
that. The literal string "None" (Elsevier's null marker) is treated as empty.

Run
---
    python scripts/build_scopus.py "C:\\path\\to\\ext_list_Mar_2026.xlsx" \\
        --version 2026-03

The optional --version label is written into the loader meta on ingest so
the UI can show which Scopus snapshot is in use. Default: derived from the
sheet name ("Scopus Sources Mar. 2026" -> "2026-03").
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import sys
from datetime import date
from pathlib import Path

try:
    import openpyxl
except ImportError:  # pragma: no cover
    print("openpyxl is required: pip install openpyxl", file=sys.stderr)
    sys.exit(2)


HERE       = Path(__file__).resolve().parent
DATA_DIR   = HERE.parent / "data"
SOURCES_OUT       = DATA_DIR / "scopus_sources.csv.gz"
DISCONTINUED_OUT  = DATA_DIR / "scopus_discontinued.csv.gz"
META_OUT          = DATA_DIR / "scopus_meta.json"


# ── ISSN helpers ──────────────────────────────────────────────────────────────

_ISSN_RE = re.compile(r"^\d{7}[\dX]$")
_MONTHS = {
    "Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04",
    "May": "05", "Jun": "06", "Jul": "07", "Aug": "08",
    "Sep": "09", "Oct": "10", "Nov": "11", "Dec": "12",
}


def normalize_issn(raw) -> str | None:
    """
    Return a canonical XXXX-XXXX ISSN (with X allowed in last position) or
    None if the input is missing / malformed / the literal string 'None'.
    Accepts ints, strings with or without dashes, and zero-padded forms.
    """
    if raw is None:
        return None
    s = str(raw).strip().upper().replace(" ", "").replace("-", "")
    if not s or s == "NONE":
        return None
    # Excel auto-numeric strip -> re-pad with leading zeros to 8 chars
    if len(s) < 8 and s.isdigit():
        s = s.zfill(8)
    if not _ISSN_RE.fullmatch(s):
        return None
    return s[:4] + "-" + s[4:]


def clean_str(raw) -> str:
    """Trim, collapse internal whitespace, treat literal 'None' as empty."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if s.lower() == "none":
        return ""
    # Collapse newlines / tabs / multi-spaces
    return re.sub(r"\s+", " ", s)


def find_sheet(wb, prefix: str) -> str:
    for name in wb.sheetnames:
        if name.startswith(prefix):
            return name
    raise SystemExit(f"could not find a sheet starting with {prefix!r} in {wb.sheetnames}")


def infer_version(sheet_name: str) -> str:
    """'Scopus Sources Mar. 2026' -> '2026-03'"""
    m = re.search(r"([A-Z][a-z]{2})\.?\s+(\d{4})", sheet_name)
    if not m:
        return date.today().isoformat()
    mon, year = m.group(1), m.group(2)
    return f"{year}-{_MONTHS.get(mon, mon)}"


# ── Sheet -> CSV exporters ─────────────────────────────────────────────────────

# Indices match the header rows we already verified live by-inspection.
SOURCES_COLS_HDR = ("Source Title", "ISSN", "EISSN", "Active or Inactive", "Coverage")
DISCONTINUED_COLS_HDR = (
    "Source Title", "ISSN", "EISSN", "Indexation Change", "Year",
)


def _column_indices(header: tuple, wanted: tuple) -> list[int]:
    """Find the column index for each wanted header. Tolerates trailing
    parenthetical annotations Elsevier adds (e.g. 'Source Title (newly
    added titles ...)') by matching by prefix."""
    indices = []
    for w in wanted:
        idx = None
        for i, h in enumerate(header):
            if h is None:
                continue
            if str(h).strip().startswith(w):
                idx = i
                break
        if idx is None:
            raise SystemExit(f"column {w!r} not found in header {header}")
        indices.append(idx)
    return indices


def export_sources(ws, out_path: Path) -> int:
    rows = list(ws.iter_rows(values_only=True))
    header, data_rows = rows[0], rows[1:]
    title_i, issn_i, eissn_i, active_i, coverage_i = _column_indices(header, SOURCES_COLS_HDR)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = skipped = 0
    with gzip.open(out_path, "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["issn", "eissn", "source_title", "active", "coverage"])
        for r in data_rows:
            issn  = normalize_issn(r[issn_i])
            eissn = normalize_issn(r[eissn_i])
            if not issn and not eissn:
                skipped += 1
                continue
            w.writerow([
                issn or "",
                eissn or "",
                clean_str(r[title_i]),
                clean_str(r[active_i]),
                clean_str(r[coverage_i]),
            ])
            n += 1
    print(f"  sources:      wrote {n:>6} rows (skipped {skipped} with no issn/eissn) -> {out_path.name}")
    return n


def export_discontinued(ws, out_path: Path) -> int:
    rows = list(ws.iter_rows(values_only=True))
    # In this sheet, row 0 is a disclaimer/legend and the real header is on row 1.
    header, data_rows = rows[1], rows[2:]
    title_i, issn_i, eissn_i, change_i, year_i = _column_indices(header, DISCONTINUED_COLS_HDR)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = skipped = 0
    with gzip.open(out_path, "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["issn", "eissn", "source_title", "indexation_change", "year"])
        for r in data_rows:
            issn  = normalize_issn(r[issn_i])
            eissn = normalize_issn(r[eissn_i])
            if not issn and not eissn:
                skipped += 1
                continue
            year_val = r[year_i]
            year = ""
            if isinstance(year_val, (int, float)):
                year = str(int(year_val))
            elif year_val is not None:
                s = str(year_val).strip()
                if s.isdigit():
                    year = s
            w.writerow([
                issn or "",
                eissn or "",
                clean_str(r[title_i]),
                clean_str(r[change_i]),
                year,
            ])
            n += 1
    print(f"  discontinued: wrote {n:>6} rows (skipped {skipped} with no issn/eissn) -> {out_path.name}")
    return n


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("xlsx", type=Path, help="Path to ext_list_<Mon>_<Year>.xlsx")
    ap.add_argument("--version", default=None,
                    help="Snapshot label, e.g. '2026-03'. Auto-inferred from sheet name when omitted.")
    args = ap.parse_args()

    if not args.xlsx.exists():
        raise SystemExit(f"file not found: {args.xlsx}")

    print(f"opening {args.xlsx} (read_only mode) ...")
    wb = openpyxl.load_workbook(args.xlsx, read_only=True, data_only=True)

    sources_sheet      = find_sheet(wb, "Scopus Sources")
    discontinued_sheet = find_sheet(wb, "Discontinued Titles")
    print(f"  sources sheet:      {sources_sheet!r}")
    print(f"  discontinued sheet: {discontinued_sheet!r}")

    n_sources       = export_sources(wb[sources_sheet], SOURCES_OUT)
    n_discontinued  = export_discontinued(wb[discontinued_sheet], DISCONTINUED_OUT)

    version = args.version or infer_version(sources_sheet)
    META_OUT.parent.mkdir(parents=True, exist_ok=True)
    META_OUT.write_text(json.dumps({
        "version":       version,
        "source_file":   args.xlsx.name,
        "sources_rows":  n_sources,
        "discontinued_rows": n_discontinued,
        "built_at":      date.today().isoformat(),
    }, indent=2), encoding="utf-8")
    print(f"  meta:         {META_OUT.name} (version={version})")


if __name__ == "__main__":
    main()
