"""
Produce a slim, gzipped CSV of (doi, detectors) from the full PPS export.

Run locally before uploading to PythonAnywhere. The full PPS export is ~190 MB
(six columns); this script drops everything except the DOI and Detectors,
normalises the DOI to its bare lower-case form, drops empty rows, and gzips
the result. Output is ~25–35 MB — well under PA's 100 MB upload cap.

Usage
-----
    python scripts/slim_pps.py <path/to/full_pps.csv> [--out <slim.csv.gz>]

If --out is omitted, the output sits next to the input, named
<input_stem>.slim.csv.gz.

The output filename's date suffix becomes the *PPS dataset version* used by
load_pps.py (e.g. "all_problematic_papers_2026-05-14.slim.csv.gz" -> version
"2026-05-14"). Keep the date in the source filename so versioning works.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import sys
from pathlib import Path


# Source CSV column names (taken from the live PPS export header):
#   "Detectors", "Doi", "Title", "Pubpeerusers", "Pubpeerurl", "Status"
DOI_COL       = "Doi"
DETECTORS_COL = "Detectors"
STATUS_COL    = "Status"

# Status values that mean the paper was re-reviewed and confirmed legitimate
# despite being initially flagged by a detector. We exclude these rows from
# the slim export so they don't count toward the journal's flag-rate metrics
# downstream (a journal shouldn't be penalised for papers that were flagged
# then exonerated). Case-insensitive match.
EXCLUDED_STATUSES = {"genuine"}


def normalize_doi(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return s if s.startswith("10.") else ""


def normalize_detectors(raw: str | None) -> str:
    """
    Detectors arrive comma-separated in the source CSV (e.g. "annulled, clayFeet").
    We standardise on a semicolon separator in our slim file so it can be split
    unambiguously without re-parsing CSV-quoted commas downstream.
    """
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(",")]
    parts = [p for p in parts if p]
    # Keep insertion order, drop duplicates.
    seen, out = set(), []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return ";".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("src", type=Path, help="Path to the full PPS export CSV.")
    ap.add_argument("--out", type=Path, default=None,
                    help="Output path (defaults to <src>.slim.csv.gz next to src).")
    args = ap.parse_args()

    if not args.src.exists():
        print(f"error: {args.src} not found", file=sys.stderr)
        return 2

    out = args.out or args.src.with_suffix(".slim.csv.gz")
    out.parent.mkdir(parents=True, exist_ok=True)

    written, skipped, dupes, excluded_status = 0, 0, 0, 0
    seen: set[str] = set()

    with args.src.open("r", encoding="utf-8", newline="") as fin, \
         gzip.open(out, "wt", encoding="utf-8", newline="") as fout:

        reader = csv.DictReader(fin)
        if DOI_COL not in reader.fieldnames or DETECTORS_COL not in reader.fieldnames:
            print(f"error: source missing '{DOI_COL}' / '{DETECTORS_COL}' columns. "
                  f"Got: {reader.fieldnames}", file=sys.stderr)
            return 3
        has_status = STATUS_COL in reader.fieldnames
        if not has_status:
            print(f"warning: source missing '{STATUS_COL}' column — cannot filter "
                  f"re-reviewed 'Genuine' rows. All flagged papers will be kept.",
                  file=sys.stderr)

        writer = csv.writer(fout)
        writer.writerow(["doi", "detectors"])

        for row in reader:
            # v0.9.0 — exclude rows the PPS curators have re-reviewed and
            # marked as legitimate ("Genuine"). These were flagged by a
            # detector but exonerated by human review, so they shouldn't
            # count against the journal's flag rate.
            if has_status:
                status = (row.get(STATUS_COL) or "").strip().lower()
                if status in EXCLUDED_STATUSES:
                    excluded_status += 1
                    continue
            doi = normalize_doi(row.get(DOI_COL))
            det = normalize_detectors(row.get(DETECTORS_COL))
            if not doi or not det:
                skipped += 1
                continue
            if doi in seen:
                dupes += 1
                continue
            seen.add(doi)
            writer.writerow([doi, det])
            written += 1
            if written % 200_000 == 0:
                print(f"  ...{written:,} rows", flush=True)

    src_kb = args.src.stat().st_size // 1024
    out_kb = out.stat().st_size // 1024
    print(f"\nWrote {out}")
    print(f"  rows kept:        {written:,}")
    print(f"  rows skipped:     {skipped:,}  (missing/invalid DOI or empty detectors)")
    print(f"  duplicates:       {dupes:,}")
    print(f"  excluded Genuine: {excluded_status:,}  (Status column marked re-reviewed legitimate)")
    print(f"  size:             {src_kb:,} KB -> {out_kb:,} KB "
          f"({(out_kb / max(1, src_kb)) * 100:.1f}%)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
