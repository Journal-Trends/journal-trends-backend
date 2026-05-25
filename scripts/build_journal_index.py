"""
Build a compact journal-name -> ISSN lookup index for the frontend's
type-ahead autocomplete. Walks OpenAlex `/sources` (cursor-paginated,
polite-pool rate-limited) with a configurable works-count threshold,
strips down to (name, issn_l) tuples, and writes a single JSON array
that ships with the frontend.

The index is bundled into journal-trends/data/journal_index.json so
the frontend can fetch it once (lazy-loaded on first input focus) and
keep it in memory for the session.

Re-run monthly (or whenever OpenAlex coverage changes meaningfully) and
commit the result.

Output format
-------------
A single JSON object:
    {
      "version":     "2026-05-25",
      "min_works":   100,
      "source_types": ["journal", "conference", "repository"],
      "count":       84355,
      "entries":     [
        ["Nature",                  "0028-0836", "Nature Portfolio"],
        ["Reviews of Modern Physics", "0034-6861", "American Physical Society"],
        ...
      ]
    }

The array-of-arrays layout (vs array-of-objects) trims ~25% off the
raw JSON size for the same data, and parses just as fast. Publisher
name (OpenAlex's `host_organization_name`) doubles as a disambiguator
in the autocomplete dropdown when two journals share a name fragment.

Run
---
    python scripts/build_journal_index.py
    python scripts/build_journal_index.py --min-works 50
    python scripts/build_journal_index.py --out /path/to/journal_index.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

import requests


HERE          = Path(__file__).resolve().parent
BACKEND_DIR   = HERE.parent
FRONTEND_DIR  = BACKEND_DIR.parent / "journal-trends"
DEFAULT_OUT   = FRONTEND_DIR / "data" / "journal_index.json"

OPENALEX      = "https://api.openalex.org"
MAILTO        = "journal-trends-backend@example.com"
PER_PAGE      = 200      # OpenAlex max
RPS           = 5        # polite-pool floor
DEFAULT_TYPES = ("journal", "conference", "repository")
DEFAULT_MIN_WORKS = 100


# ── Token bucket for the polite pool ──────────────────────────────────────────

_tokens     = float(RPS)
_last_refill = time.time()


def _acquire_token():
    """Block until a token is available."""
    global _tokens, _last_refill
    while True:
        now = time.time()
        elapsed = now - _last_refill
        _tokens = min(RPS, _tokens + elapsed * RPS)
        _last_refill = now
        if _tokens >= 1:
            _tokens -= 1
            return
        time.sleep(max(0.02, (1 - _tokens) / RPS))


def _get(url, params, *, attempts=6):
    """GET with exponential backoff on 429/5xx."""
    for i in range(attempts):
        _acquire_token()
        r = requests.get(url, params=params, timeout=30)
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(30, 0.5 * 2 ** i))
            continue
        r.raise_for_status()
    raise RuntimeError(f"giving up after {attempts} attempts: {url}")


def fetch_all(min_works: int, types: tuple[str, ...]) -> list[tuple[str, str, str, int]]:
    """
    Stream every source matching the filter via cursor pagination. Returns
    (display_name, issn_l, publisher, works_count) tuples — publisher is
    OpenAlex's `host_organization_name` (often blank for non-journal types);
    works_count is carried along so callers can sort the index by popularity.
    """
    type_filter = "|".join(types)
    flt = f"has_issn:true,works_count:>{min_works},type:{type_filter}"
    total = _get(f"{OPENALEX}/sources", {
        "filter":   flt,
        "per_page": 1,
        "mailto":   MAILTO,
    }).get("meta", {}).get("count", 0)
    print(f"OpenAlex reports {total:,} sources matching filter:")
    print(f"  has_issn:true, works_count:>{min_works}, type:{type_filter}")
    print()

    out: list[tuple[str, str, str, int]] = []
    cursor = "*"
    page = 0
    t0 = time.time()
    while cursor:
        data = _get(f"{OPENALEX}/sources", {
            "filter":   flt,
            "select":   "display_name,issn_l,host_organization_name,works_count",
            "per_page": PER_PAGE,
            "cursor":   cursor,
            "mailto":   MAILTO,
        })
        results = data.get("results") or []
        if not results:
            break
        for r in results:
            name = (r.get("display_name") or "").strip()
            issn = (r.get("issn_l") or "").strip().upper()
            pub  = (r.get("host_organization_name") or "").strip()
            wc   = int(r.get("works_count") or 0)
            if name and issn:
                out.append((name, issn, pub, wc))
        page += 1
        cursor = (data.get("meta") or {}).get("next_cursor")
        if page % 10 == 0 or not cursor:
            elapsed = time.time() - t0
            pct = (len(out) / total * 100) if total else 0
            print(f"  page {page:>4}  -> {len(out):>7,} sources  "
                  f"({pct:5.1f}%, {elapsed:.0f}s elapsed)", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--min-works", type=int, default=DEFAULT_MIN_WORKS,
                    help=f"Minimum works_count to include. Default {DEFAULT_MIN_WORKS}.")
    ap.add_argument("--types", nargs="+", default=list(DEFAULT_TYPES),
                    help=f"OpenAlex source types. Default {' '.join(DEFAULT_TYPES)}.")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT,
                    help=f"Output JSON path. Default {DEFAULT_OUT}.")
    args = ap.parse_args()

    if not args.out.parent.exists():
        args.out.parent.mkdir(parents=True, exist_ok=True)

    entries = fetch_all(args.min_works, tuple(args.types))

    # Dedupe on issn_l (occasional duplicates from journal merges/aliases).
    by_issn: dict[str, tuple[str, str, str, int]] = {}
    for name, issn, pub, wc in entries:
        prev = by_issn.get(issn)
        if not prev or wc > prev[3]:        # keep the highest-works variant
            by_issn[issn] = (name, issn, pub, wc)
    deduped = list(by_issn.values())

    # Sort by works_count desc — so a linear scan in the frontend ranks
    # the most popular journals first when multiple match a prefix.
    deduped.sort(key=lambda t: -t[3])

    payload = {
        "version":      date.today().isoformat(),
        "min_works":    args.min_works,
        "source_types": list(args.types),
        "count":        len(deduped),
        "entries":      [[name, issn, pub] for name, issn, pub, _ in deduped],
    }

    # Compact JSON — no spaces. Netlify gzips on the fly.
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    args.out.write_text(text, encoding="utf-8")
    size = args.out.stat().st_size
    print()
    print(f"wrote {args.out}")
    print(f"  entries: {len(deduped):,}")
    print(f"  size:    {size:,} bytes ({size/1024/1024:.2f} MB)")
    print(f"  (~{size//4:,} bytes once Netlify gzips it on the fly)")


if __name__ == "__main__":
    main()
