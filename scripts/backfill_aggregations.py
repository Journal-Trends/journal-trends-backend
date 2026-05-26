"""
Backfill missing aggregate buckets on previously-cached journals.

Two retrofits, both done in a single pass over `stats.aggregation` blobs:

  1. Country 'Unknown' bucket
     ----------------------------------
     For each year, each paper with ANY country attribution contributes
     exactly 1.0 to the sum of fractional country counts across all
     countries (1/n_countries × n_countries = 1.0). So:

         unknown[year] = papersPerYear[year]
                       - sum_across_all_countries(country.data[*][year])

     This is mathematically EXACT — the residual is the count of papers
     that year with no country attribution in OpenAlex.

  2. Institution 'Other' bucket per country
     ----------------------------------
     For each country in the institution chart, the bucket sum is:

         other[cc][year] = max(0,
             institutionData[cc].papersPerYear[year]
             - sum(top_institutions[cc].data[year]))

     This is APPROXIMATE. `papersPerYear` is the *fractional* country count
     (1/n_countries per paper), while the institution sum-per-country is
     1.0 per paper-from-that-country. They agree exactly for single-country
     papers but the institution sum exceeds papersPerYear for multi-country
     papers. The retrofit therefore UNDERCOUNTS Other on journals dominated
     by international collaborations — but it's correct or close to correct
     for most journals, where the majority of papers are single-country.

     A negative result clamps to 0 — the Other bucket is simply omitted for
     that (country, year) combination. Real Other in those cases would
     require the per-paper data we discarded at aggregation time; the only
     way to recover it exactly is to re-scrape from OpenAlex (see
     `seed_delisted.py` for the pattern).

Idempotent — journals (and per-country institution lists) that already
carry the relevant bucket are skipped.

Run
---
    python scripts/backfill_aggregations.py            # dry-run (default)
    python scripts/backfill_aggregations.py --apply    # actually update

The script prints a per-journal summary plus a Top-20 table at the end so
you can sanity-check the biggest changes before committing.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path


DB_PATH = Path(__file__).resolve().parent.parent / "cache.db"
EPS = 0.01     # floating-point tolerance — anything below this is "zero"


def _at(d: dict, y) -> float:
    """JSON serialisation may have year keys as int OR str — try both."""
    if not d:
        return 0.0
    return float(d.get(y, d.get(str(y), 0)))


def backfill_country_unknown(agg: dict) -> tuple[bool, float]:
    """Add country 'Unknown' bucket if missing. Returns (changed, total_unknown)."""
    country = agg.get("country") or {}
    data = country.get("data") or {}
    if "Unknown" in data:
        return False, 0.0

    years = agg.get("years") or []
    ppy = agg.get("papersPerYear") or {}
    if not years or not ppy:
        return False, 0.0

    unk_by_year = {}
    total_unk = 0.0
    for y in years:
        ppy_y = _at(ppy, y)
        if ppy_y <= 0:
            continue
        attributed = sum(_at(by, y) for by in data.values())
        residual = ppy_y - attributed
        if residual > EPS:
            unk_by_year[y] = round(residual, 3)
            total_unk += residual

    if total_unk <= EPS:
        return False, 0.0

    data["Unknown"] = {y: unk_by_year.get(y, 0) for y in years}

    top = list(country.get("topCountries") or [])
    if "Unknown" not in top:
        top.append("Unknown")
        country["topCountries"] = top

    totals = country.get("totals")
    if isinstance(totals, dict):
        totals["Unknown"] = round(total_unk, 3)

    return True, total_unk


def backfill_institution_other(agg: dict) -> tuple[bool, int]:
    """
    Add institution 'Other' bucket per-country where missing.
    Returns (changed?, number_of_country_subcharts_updated).
    """
    inst = agg.get("institution") or {}
    inst_data = inst.get("data") or {}
    if not inst_data:
        return False, 0

    years = agg.get("years") or []
    changed = False
    n_updated = 0

    for cc, cd in inst_data.items():
        top_insts = list(cd.get("topInstitutions") or [])
        if "Other" in top_insts:
            continue  # already has it

        idata = cd.get("data") or {}
        cppy = cd.get("papersPerYear") or {}

        other_by_year = {}
        any_positive = False
        for y in years:
            cppy_y = _at(cppy, y)
            if cppy_y <= 0:
                other_by_year[y] = 0
                continue
            sum_top = sum(_at(by_year, y) for by_year in idata.values())
            residual = cppy_y - sum_top
            other_by_year[y] = round(max(0.0, residual), 2)
            if other_by_year[y] > EPS:
                any_positive = True

        if any_positive:
            idata["Other"] = other_by_year
            top_insts.append("Other")
            cd["topInstitutions"] = top_insts
            changed = True
            n_updated += 1

    return changed, n_updated


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="Actually persist the updated aggregations. Without "
                         "this, runs as a dry-run and prints what WOULD change.")
    ap.add_argument("--country-only", action="store_true",
                    help="Skip the institution 'Other' retrofit (only retrofit "
                         "country 'Unknown'). Use this if the approximation in "
                         "the institution retrofit makes you uneasy and you'd "
                         "rather wait for a full re-scrape later.")
    args = ap.parse_args()

    if not DB_PATH.exists():
        raise SystemExit(f"cache.db not found at {DB_PATH}")

    conn = sqlite3.connect(DB_PATH)
    rows = list(conn.execute(
        "SELECT issn, source_name, total_works, aggregation FROM stats "
        "ORDER BY total_works DESC"
    ))
    print(f"Scanned {len(rows):,} cached journals\n")

    n_country_updated = 0
    n_inst_updated_journals = 0
    n_inst_subcharts_total = 0
    grand_unknown = 0.0
    no_changes = 0
    biggest = []  # (issn, name, unknown_total, n_inst_subcharts, total_works)

    # v0.10.0 — commit + checkpoint every CK_EVERY rows so the SQLite WAL
    # stays tiny throughout the run. Without this, a single final commit
    # let the WAL grow past PA's 512 MB free-tier disk limit on hosts with
    # ~800+ cached journals, throwing `OperationalError: disk I/O error`
    # mid-pass.
    CK_EVERY = 25
    pending = 0

    for issn, name, total_works, agg_blob in rows:
        try:
            agg = json.loads(agg_blob)
        except Exception:
            print(f"  ! {issn} — invalid JSON, skipping")
            continue

        c_changed, n_unk = backfill_country_unknown(agg)
        i_changed, n_subcharts = (False, 0)
        if not args.country_only:
            i_changed, n_subcharts = backfill_institution_other(agg)

        if not (c_changed or i_changed):
            no_changes += 1
            continue

        if c_changed:
            n_country_updated += 1
            grand_unknown += n_unk
        if i_changed:
            n_inst_updated_journals += 1
            n_inst_subcharts_total += n_subcharts

        biggest.append((issn, name or "", n_unk, n_subcharts, float(total_works or 0)))

        if args.apply:
            new_blob = json.dumps(agg, separators=(",", ":"), ensure_ascii=False)
            conn.execute(
                "UPDATE stats SET aggregation = ?, updated_at = ? WHERE issn = ?",
                (new_blob, int(time.time()), issn),
            )
            pending += 1
            if pending >= CK_EVERY:
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                pending = 0

    if args.apply:
        if pending > 0:
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        verb = "Updated"
    else:
        verb = "(dry-run) Would update"

    print(f"{verb}:")
    print(f"  journals with country 'Unknown' added       : {n_country_updated:>4}")
    print(f"  journals with institution 'Other' added     : {n_inst_updated_journals:>4}")
    print(f"  total country-subcharts touched (inst Other): {n_inst_subcharts_total:>4}")
    print(f"  journals unchanged (already had buckets)    : {no_changes:>4}")
    print(f"  total Unknown papers added across all journals: {int(grand_unknown):,}\n")

    biggest.sort(key=lambda t: -t[2])
    print("Top 20 journals by Unknown bucket size:")
    print(f"  {'ISSN':10}  {'Unknown':>8}  {'Total':>8}  {'%':>5}  {'Inst Other':>10}  Name")
    for issn, name, n_unk, n_subcharts, total in biggest[:20]:
        pct = (n_unk / total * 100) if total else 0
        print(f"  {issn:10}  {int(n_unk):>8,}  {int(total):>8,}  "
              f"{pct:>4.1f}%  {n_subcharts:>10}  {name[:55]}")

    if not args.apply:
        print(f"\nRe-run with --apply to commit the changes.")

    conn.close()


if __name__ == "__main__":
    main()
