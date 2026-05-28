"""
Seed local `cache.db` with every journal delisted by Scopus on or after a
cutoff year (default 2023, includes 2026 onwards), then dump the populated
data to long-format ("tidy") CSVs for downstream research analysis.

Pipeline per ISSN
-----------------
  1. **PA cache short-circuit.** GET
     https://journaltrends.pythonanywhere.com/api/stats/<issn>
     If the deployed backend already has the journal cached (validated
     against OpenAlex at POST time), reuse its aggregation + PPS — saves
     the OpenAlex scrape.
  2. **OpenAlex fall-through.** GET /sources?filter=issn:<issn> to resolve
     the source; stream all works via cursor pagination; aggregate
     (Python port of the JS aggregator at journal-trends/src/aggregate/
     index.js); optionally compute PPS by joining DOIs against the local
     `pps_papers` table.
  3. **Persist** to local `stats` table via direct SQL (bypasses the HTTP
     POST endpoint's rate limit + OpenAlex cross-check — we ARE the
     trusted writer here).

Resumable: re-running skips ISSNs already in `stats`.

CSV output (long format — tidy data, ready for pandas / R / Stata):
    journals_meta.csv          one row per journal
    papers_per_year.csv        issn, year, total_papers
    country_trends.csv         issn, year, country_code, fractional_count
    institution_trends.csv     issn, country_code, year, institution, frac_count
    author_trends.csv          issn, year, author_id, author_name, paper_count
    pps_flagged_year.csv       issn, year, flagged, total, pct_flagged
    pps_detector_year.csv      issn, year, detector, fractional_count
    pps_country_year.csv       issn, year, country, fractional_flagged
    pps_institution_year.csv   issn, country, year, institution, frac_flagged
    run_log.csv                issn, status, source, works_fetched, elapsed_sec, error

Run
---
    # Dry-run on 5 small journals (default --since-year=2023):
    python scripts/seed_delisted.py --limit 5

    # Full run (211 journals delisted since 2023, ~2-4 hours):
    python scripts/seed_delisted.py

    # Re-dump CSVs without re-seeding (uses whatever is in stats):
    python scripts/seed_delisted.py --dump-only
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests


# ── Config ────────────────────────────────────────────────────────────────────

HERE        = Path(__file__).resolve().parent
BACKEND_DIR = HERE.parent
DB_PATH     = BACKEND_DIR / "cache.db"
DEFAULT_OUT = Path(r"C:\Users\ACHAL\Desktop\work\delisted_journal_analysis")

PA_BASE      = "https://journaltrends.pythonanywhere.com"
OPENALEX     = "https://api.openalex.org"
MAILTO       = "journal-trends-backend@example.com"
OPENALEX_RPS = 5            # polite-pool floor; well under the 10/s cap
PER_PAGE     = 200          # OpenAlex max
MAX_RETRIES  = 5
HTTP_TIMEOUT = 30           # generous; we hit during their working hours
TOP_COUNTRIES        = 20
TOP_INSTITUTIONS     = 20
TOP_AUTHORS          = 30
SCHEMA_VERSION       = 1    # matches frontend's aggregate/index.js
WORK_FIELDS          = "id,doi,publication_year,type,authorships"   # v0.10: type for content-mix


# ── Polite-pool token bucket (5 req/sec) ──────────────────────────────────────

_tokens     = float(OPENALEX_RPS)
_last_refill = time.time()


def _acquire_token():
    """Block until a token is available. Refills OPENALEX_RPS tokens/sec."""
    global _tokens, _last_refill
    while True:
        now = time.time()
        elapsed = now - _last_refill
        _tokens = min(OPENALEX_RPS, _tokens + elapsed * OPENALEX_RPS)
        _last_refill = now
        if _tokens >= 1:
            _tokens -= 1
            return
        time.sleep(max(0.02, (1 - _tokens) / OPENALEX_RPS))


# ── HTTP with retry ───────────────────────────────────────────────────────────

class FetchError(Exception):
    pass


def get_json(url: str, params: dict | None = None, *, is_openalex: bool = True) -> dict:
    """GET -> JSON with exponential backoff on 429/5xx. 4xx non-retryable."""
    if is_openalex:
        params = dict(params or {})
        params.setdefault("mailto", MAILTO)
    last_err = None
    for attempt in range(MAX_RETRIES + 1):
        if is_openalex:
            _acquire_token()
        try:
            r = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
        except requests.RequestException as e:
            last_err = e
            time.sleep(min(30, 0.5 * 2 ** attempt))
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            raise FetchError(f"404 on {url}")
        if r.status_code == 429 or r.status_code >= 500:
            last_err = FetchError(f"HTTP {r.status_code} on {url}")
            time.sleep(min(30, 0.5 * 2 ** attempt))
            continue
        body = r.text[:200] if r.text else ""
        raise FetchError(f"HTTP {r.status_code} on {url}: {body}")
    raise FetchError(f"giving up after {MAX_RETRIES+1} attempts: {last_err}")


# ── PA cache short-circuit ────────────────────────────────────────────────────

def try_pa_cache(issn: str) -> dict | None:
    """
    Return the deployed backend's cached entry for this ISSN if any.
    Returns None on 404, network error, or stale-schema rejection.
    """
    try:
        data = get_json(f"{PA_BASE}/api/stats/{issn}", is_openalex=False)
    except FetchError:
        return None
    if data.get("schema_version") != SCHEMA_VERSION:
        return None
    agg = data.get("aggregation")
    if not isinstance(agg, dict) or agg.get("schema_version") != SCHEMA_VERSION:
        return None
    return data


# ── OpenAlex fall-through ─────────────────────────────────────────────────────

def short_id(url_or_id: str) -> str:
    return str(url_or_id or "").replace("https://openalex.org/", "")


def openalex_lookup_source(issn: str) -> dict | None:
    """Find the largest OpenAlex source for an ISSN (handles aliases/merges)."""
    data = get_json(f"{OPENALEX}/sources",
                    {"filter": f"issn:{issn}", "per_page": 5})
    results = data.get("results") or []
    if not results:
        return None
    best = max(results, key=lambda s: s.get("works_count") or 0)
    return {
        "id":          short_id(best.get("id")),
        "name":        best.get("display_name") or "",
        "works_count": int(best.get("works_count") or 0),
        "host_org":    best.get("host_organization_name") or "",
    }


def iter_works(source_id: str):
    """Yield work objects from OpenAlex, cursor-paginated."""
    cursor = "*"
    while cursor:
        data = get_json(f"{OPENALEX}/works", {
            "filter":   f"primary_location.source.id:{source_id}",
            "cursor":   cursor,
            "per_page": PER_PAGE,
            "select":   WORK_FIELDS,
        })
        results = data.get("results") or []
        if not results:
            break
        yield from results
        cursor = (data.get("meta") or {}).get("next_cursor") or None


# ── Author-affiliation fallback for the country chart (v0.11) ─────────────────
# Mirror of journal-trends/src/aggregate/author-fallback.js. Fetch each author
# in the "papers with authors but no institution attribution" bucket and use
# their `affiliations[]` history to recover country attribution for years that
# fall inside an affiliation's `years[]` list.

AUTHORS_BATCH = 50
AUTHOR_FIELDS = "id,affiliations"


def fetch_authors_by_ids(ids: list[str]) -> dict:
    """Batched /authors lookup, 50 IDs per request. Returns {bare_id: record}."""
    clean: list[str] = []
    seen: set[str] = set()
    for raw in ids:
        if not raw:
            continue
        bid = str(raw).replace("https://openalex.org/", "")
        if not bid.startswith("A") or bid in seen:
            continue
        seen.add(bid)
        clean.append(bid)

    out: dict[str, dict] = {}
    for i in range(0, len(clean), AUTHORS_BATCH):
        chunk = clean[i : i + AUTHORS_BATCH]
        try:
            data = get_json(f"{OPENALEX}/authors", {
                "filter":   "openalex:" + "|".join(chunk),
                "per_page": AUTHORS_BATCH,
                "select":   AUTHOR_FIELDS,
            })
        except FetchError as e:
            print(f"      author batch failed (skipped): {e}", flush=True)
            continue
        for a in (data.get("results") or []):
            aid = short_id(a.get("id"))
            if aid:
                out[aid] = a
    return out


def collect_fallback_candidate_author_ids(works: list) -> list[str]:
    """Bare author IDs from papers with authors but no institution signal."""
    out: set[str] = set()
    for w in works:
        if not isinstance(w.get("publication_year"), int):
            continue
        auths = w.get("authorships") or []
        if not auths:
            continue
        has_inst = False
        for a in auths:
            for inst in (a.get("institutions") or []):
                if inst.get("country_code") and inst.get("display_name"):
                    has_inst = True
                    break
            if has_inst:
                break
        if has_inst:
            continue
        for a in auths:
            aid = (a.get("author") or {}).get("id")
            if not aid:
                continue
            out.add(str(aid).replace("https://openalex.org/", ""))
    return sorted(out)


def apply_author_fallback(agg: dict, works: list, authors_data: dict) -> None:
    """Mutate `agg.country` in place to add `dataInferred` + `topCountriesInferred`."""
    country = agg.get("country") or {}
    years = agg.get("years") or []

    country_year: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    country_totals: dict[str, float] = defaultdict(float)

    for w in works:
        year = w.get("publication_year")
        if not isinstance(year, int):
            continue
        auths = w.get("authorships") or []

        pairs = set()
        for a in auths:
            for inst in (a.get("institutions") or []):
                cc = inst.get("country_code")
                nm = inst.get("display_name")
                if cc and nm:
                    pairs.add((cc, nm))

        if pairs:
            countries_on_paper = sorted({cc for cc, _ in pairs})
        elif not auths:
            countries_on_paper = ["Unknown"]
        else:
            recovered: set[str] = set()
            for a in auths:
                aid = (a.get("author") or {}).get("id")
                if not aid:
                    continue
                bare = str(aid).replace("https://openalex.org/", "")
                ad = authors_data.get(bare)
                if not ad:
                    continue
                for aff in (ad.get("affiliations") or []):
                    yrs = aff.get("years") or []
                    if not isinstance(yrs, list) or year not in yrs:
                        continue
                    inst = aff.get("institution") or {}
                    cc = inst.get("country_code")
                    if cc:
                        recovered.add(cc)
            countries_on_paper = sorted(recovered) if recovered else ["Unknown"]

        c_frac = 1.0 / len(countries_on_paper)
        for cc in countries_on_paper:
            country_year[cc][year] += c_frac
            country_totals[cc]     += c_frac

    named = [cc for cc in country_totals if cc != "Unknown"]
    sorted_named = sorted(named, key=country_totals.get, reverse=True)
    top  = sorted_named[:TOP_COUNTRIES]
    tail = sorted_named[TOP_COUNTRIES:]
    has_unknown = country_totals.get("Unknown", 0) > 0

    data_inferred: dict = {}
    for cc in top:
        data_inferred[cc] = {y: round(country_year[cc].get(y, 0), 3) for y in years}
    if tail:
        data_inferred["Other"] = {
            y: round(sum(country_year[cc].get(y, 0) for cc in tail), 3) for y in years
        }
    if has_unknown:
        data_inferred["Unknown"] = {
            y: round(country_year["Unknown"].get(y, 0), 3) for y in years
        }

    country["dataInferred"] = data_inferred
    country["topCountriesInferred"] = (
        list(top)
        + (["Other"]   if tail        else [])
        + (["Unknown"] if has_unknown else [])
    )
    country["totalsInferred"] = {cc: round(v, 3) for cc, v in country_totals.items()}
    agg["country"] = country


# ── Aggregator (Python port of journal-trends/src/aggregate/index.js) ─────────

_DOI_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/)?(10\..+)$", re.I)


def normalize_doi(raw):
    if not raw or not isinstance(raw, str):
        return None
    m = _DOI_RE.match(raw.strip())
    return m.group(1).lower() if m else None


def aggregate(works: list) -> tuple[dict, list[dict]]:
    """
    Single-pass aggregation matching the JS implementation. Returns
    `(aggregation, paper_meta)`. paper_meta is sent to PPS only and never
    cached.
    """
    years_set    = set()
    papers_per_year = defaultdict(int)
    country_year = defaultdict(lambda: defaultdict(float))   # cc -> year -> frac
    country_totals = defaultdict(float)
    ci_year_inst = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    ci_tot_by_country = defaultdict(lambda: defaultdict(float))
    c_papers_per_year = defaultdict(lambda: defaultdict(float))
    author_year  = defaultdict(lambda: defaultdict(int))
    author_meta  = {}                                         # id -> {name,total}
    paper_meta   = []
    content_mix  = {}                                # v0.10: lifetime work.type counts
    content_mix_by_year = defaultdict(lambda: defaultdict(int))   # v0.10: per-year per-type

    for w in works:
        year = w.get("publication_year")
        if not isinstance(year, int):
            continue
        years_set.add(year)
        papers_per_year[year] += 1

        # v0.10 — content-mix bucket. OpenAlex `work.type` is sometimes the
        # full URL ("https://openalex.org/types/article") and sometimes the
        # bare token; strip the prefix, lowercase, default to "other".
        raw_type = w.get("type") or ""
        type_key = (raw_type.replace("https://openalex.org/types/", "")
                            .replace("http://openalex.org/types/", "")
                            or "other").lower()
        content_mix[type_key] = content_mix.get(type_key, 0) + 1
        content_mix_by_year[year][type_key] += 1

        auths = w.get("authorships") or []

        # Author presence (one credit / paper / unique author id)
        seen_authors = set()
        for a in auths:
            a_obj = a.get("author") or {}
            aid, name = a_obj.get("id"), a_obj.get("display_name")
            if not aid or not name or aid in seen_authors:
                continue
            seen_authors.add(aid)
            author_year[aid][year] += 1
            if aid not in author_meta:
                author_meta[aid] = {"name": name, "total": 0}
            author_meta[aid]["total"] += 1

        # Dedupe (country, inst) pairs across all authorships on this paper
        pairs = set()
        for a in auths:
            for inst in (a.get("institutions") or []):
                cc, nm = inst.get("country_code"), inst.get("display_name")
                if cc and nm:
                    pairs.add((cc, nm))

        doi = normalize_doi(w.get("doi"))
        if doi:
            paper_meta.append({
                "doi": doi, "year": year,
                "countries": sorted({cc for cc, _ in pairs}),
                "institutions": [{"country": cc, "name": nm} for cc, nm in pairs],
            })

        # v0.9.0 — papers with NO institution/country attribution land in a
        # synthetic 'Unknown' bucket so the country stack sums to total works.
        # See blog post `recovering-unknown-country-attribution.md` for the
        # rationale + the planned author-fallback recovery in a later release.
        if not pairs:
            country_year['Unknown'][year] += 1.0
            country_totals['Unknown']     += 1.0
            continue

        by_country: dict[str, list[str]] = defaultdict(list)
        for cc, nm in pairs:
            by_country[cc].append(nm)
        n_countries = len(by_country)
        c_frac = 1.0 / n_countries

        for cc, insts in by_country.items():
            country_year[cc][year] += c_frac
            country_totals[cc]     += c_frac
            c_papers_per_year[cc][year] += c_frac
            i_frac = 1.0 / len(insts)
            for nm in insts:
                ci_year_inst[cc][year][nm] += i_frac
                ci_tot_by_country[cc][nm]  += i_frac

    years = sorted(years_set)

    # ── Top-20 named countries + 'Other' tail + 'Unknown' (no-attribution) ────
    # 'Unknown' is excluded from the works-count sort so it always lands at
    # the END of the stack regardless of its size — visually consistent.
    named_codes = [cc for cc in country_totals if cc != "Unknown"]
    sorted_codes = sorted(named_codes, key=country_totals.get, reverse=True)
    top_countries = sorted_codes[:TOP_COUNTRIES]
    tail_countries = sorted_codes[TOP_COUNTRIES:]
    has_unknown = country_totals.get("Unknown", 0) > 0
    country_data = {}
    for cc in top_countries:
        country_data[cc] = {y: round(country_year[cc].get(y, 0), 3) for y in years}
    if tail_countries:
        country_data["Other"] = {
            y: round(sum(country_year[cc].get(y, 0) for cc in tail_countries), 3)
            for y in years
        }
    if has_unknown:
        country_data["Unknown"] = {
            y: round(country_year["Unknown"].get(y, 0), 3) for y in years
        }

    # ── Top-20 institutions per top-country + 'Other' ─────────────────────────
    inst_countries = [cc for cc in top_countries if ci_tot_by_country.get(cc)]
    institution_data = {}
    for cc in inst_countries:
        totals = ci_tot_by_country[cc]
        sorted_insts = sorted(totals, key=totals.get, reverse=True)
        top_insts  = sorted_insts[:TOP_INSTITUTIONS]
        tail_insts = sorted_insts[TOP_INSTITUTIONS:]
        data = {}
        for inst in top_insts:
            data[inst] = {y: round(ci_year_inst[cc].get(y, {}).get(inst, 0), 2)
                          for y in years}
        if tail_insts:
            data["Other"] = {
                y: round(sum(ci_year_inst[cc].get(y, {}).get(i, 0) for i in tail_insts), 2)
                for y in years
            }
        ppy = {y: round(c_papers_per_year[cc].get(y, 0), 1) for y in years}
        institution_data[cc] = {
            "topInstitutions": top_insts + (["Other"] if tail_insts else []),
            "data": data,
            "papersPerYear": ppy,
        }

    # ── Top-30 authors ────────────────────────────────────────────────────────
    sorted_authors = sorted(author_meta, key=lambda a: author_meta[a]["total"], reverse=True)
    top_authors = [{"id": a, "name": author_meta[a]["name"], "total": author_meta[a]["total"]}
                   for a in sorted_authors[:TOP_AUTHORS]]
    author_data = {a["id"]: {y: author_year[a["id"]].get(y, 0) for y in years}
                   for a in top_authors}

    agg = {
        "schema_version": SCHEMA_VERSION,
        "years":          years,
        "papersPerYear":  dict(papers_per_year),
        "country": {
            # Order: real top-20 countries, then 'Other' tail, then 'Unknown'.
            "topCountries": (
                top_countries
                + (["Other"]   if tail_countries else [])
                + (["Unknown"] if has_unknown    else [])
            ),
            "data":         country_data,
            "totals":       {cc: round(v, 3) for cc, v in country_totals.items()},
        },
        "institution": {"countries": inst_countries, "data": institution_data},
        "author":      {"authors": top_authors,      "data": author_data},
        "summary": {
            "totalWorks": len(works),
            "uniqueCountries": len(country_totals),
            "uniqueAuthors":  len(author_meta),
            "contentMix":     content_mix,           # v0.10: lifetime per-type counts
            "contentMixByYear": {                    # v0.10: per-year per-type counts
                int(y): dict(t) for y, t in content_mix_by_year.items()
            },
        },
    }
    return agg, paper_meta


# ── Storage ───────────────────────────────────────────────────────────────────

def _ensure_schema(conn):
    schema_path = BACKEND_DIR / "schema.sql"
    conn.executescript(schema_path.read_text(encoding="utf-8"))
    # v0.3.0 PPS columns on `stats`
    existing = {row[1] for row in conn.execute("PRAGMA table_info(stats)")}
    for col, ddl in (
        ("pps_aggregation",  "TEXT"),
        ("pps_version_used", "TEXT"),
        ("pps_updated_at",   "INTEGER"),
    ):
        if col not in existing:
            conn.execute(f"ALTER TABLE stats ADD COLUMN {col} {ddl}")
    conn.commit()


def already_cached(conn, issn: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM stats WHERE issn = ? AND schema_version = ?",
        (issn, SCHEMA_VERSION),
    ).fetchone() is not None


def store_stats(conn, *, issn, source_id, source_name, total_works,
                aggregation, pps_aggregation=None, pps_version_used=None):
    """Insert-or-replace into local stats. Direct SQL (bypasses the HTTP API's
    rate limit + OpenAlex cross-check — fine because WE are the trusted writer)."""
    now = int(time.time())
    blob = json.dumps(aggregation, separators=(",", ":"), ensure_ascii=False)
    pps_blob = (json.dumps(pps_aggregation, separators=(",", ":"), ensure_ascii=False)
                if pps_aggregation else None)
    pps_updated = now if pps_aggregation else None
    existing = conn.execute("SELECT created_at FROM stats WHERE issn = ?", (issn,)).fetchone()
    created = existing[0] if existing else now
    conn.execute(
        """INSERT INTO stats
             (issn, source_id, source_name, total_works, schema_version,
              aggregation, pps_aggregation, pps_version_used, pps_updated_at,
              created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(issn) DO UPDATE SET
             source_id        = excluded.source_id,
             source_name      = excluded.source_name,
             total_works      = excluded.total_works,
             schema_version   = excluded.schema_version,
             aggregation      = excluded.aggregation,
             pps_aggregation  = COALESCE(excluded.pps_aggregation, stats.pps_aggregation),
             pps_version_used = COALESCE(excluded.pps_version_used, stats.pps_version_used),
             pps_updated_at   = COALESCE(excluded.pps_updated_at, stats.pps_updated_at),
             updated_at       = excluded.updated_at""",
        (issn, source_id, source_name, int(total_works or 0), SCHEMA_VERSION,
         blob, pps_blob, pps_version_used, pps_updated, created, now),
    )
    conn.commit()


# ── Target list ───────────────────────────────────────────────────────────────

def discover_targets(conn, since_year: int) -> list[dict]:
    """Delisted-by-Scopus journals to seed, sorted oldest first (deterministic)."""
    rows = conn.execute(
        """SELECT issn, eissn, source_title, year FROM scopus_discontinued
           WHERE indexation_change = 'Discontinuation' AND year >= ?
           ORDER BY year, issn, eissn""",
        (since_year,),
    ).fetchall()
    return [{"issn": r[0], "eissn": r[1], "title": r[2], "year": r[3]} for r in rows]


def best_query_issn(target: dict) -> str | None:
    """Prefer printed ISSN; fall back to EISSN."""
    return target["issn"] or target["eissn"] or None


# ── Per-journal pipeline ──────────────────────────────────────────────────────

def seed_one(conn, target: dict, *, log_writer, run_idx: int, total: int) -> dict:
    """
    Returns a dict suitable for the run_log row: {issn, status, source,
    works_fetched, elapsed_sec, error}.
    """
    t0 = time.time()
    issn = best_query_issn(target)
    title = target.get("title", "")
    label = f"[{run_idx:>3}/{total}] {issn or '(no ISSN)':11} ({target['year']}) {title[:60]}"
    print(label, flush=True)

    if not issn:
        return _log(log_writer, issn or "", "skip_no_issn", "—", 0, t0, "no ISSN nor EISSN")

    if already_cached(conn, issn):
        return _log(log_writer, issn, "already_cached", "local", 0, t0, "")

    # 1) PA cache short-circuit
    try:
        pa = try_pa_cache(issn)
    except Exception as e:
        pa = None
        print(f"      PA cache lookup errored: {e}", flush=True)
    if pa and pa.get("aggregation"):
        store_stats(
            conn,
            issn=issn,
            source_id=pa.get("source_id") or "",
            source_name=pa.get("source_name") or title,
            total_works=pa.get("total_works") or 0,
            aggregation=pa["aggregation"],
            pps_aggregation=pa.get("pps_aggregation"),
            pps_version_used=pa.get("pps_version_used"),
        )
        return _log(log_writer, issn, "ok", "pa_cache",
                    pa.get("total_works") or 0, t0, "")

    # 2) OpenAlex fall-through
    try:
        source = openalex_lookup_source(issn)
    except FetchError as e:
        return _log(log_writer, issn, "openalex_lookup_error", "openalex", 0, t0, str(e))
    if not source:
        return _log(log_writer, issn, "not_in_openalex", "openalex", 0, t0, "")

    print(f"      scraping {source['works_count']:,} works from OpenAlex …", flush=True)
    try:
        works = list(iter_works(source["id"]))
    except FetchError as e:
        return _log(log_writer, issn, "openalex_scrape_error", "openalex", 0, t0, str(e))

    agg, paper_meta = aggregate(works)

    # 2b) v0.11 author-affiliation fallback — recover country attribution
    # for the Unknown bucket using each author's affiliation history.
    # Best-effort: if OpenAlex rate-limits us or the batch fails, the
    # original aggregation is unchanged.
    try:
        candidates = collect_fallback_candidate_author_ids(works)
        if candidates:
            print(f"      author-fallback: looking up {len(candidates):,} authors …",
                  flush=True)
            authors_data = fetch_authors_by_ids(candidates)
            apply_author_fallback(agg, works, authors_data)
            print(f"      author-fallback: applied "
                  f"({len(agg['country'].get('topCountriesInferred', []))} series).",
                  flush=True)
    except Exception as e:
        print(f"      author-fallback skipped: {e}", flush=True)

    # 3) PPS aggregation (best-effort; only if the local table is loaded)
    pps_agg = None
    pps_version = None
    try:
        sys.path.insert(0, str(BACKEND_DIR))
        from app import compute_pps_aggregation, get_pps_meta  # noqa: WPS433
        meta = get_pps_meta(conn)
        if meta and paper_meta:
            pps_agg = compute_pps_aggregation(conn, paper_meta, meta["version"])
            pps_version = meta["version"]
    except Exception as e:
        print(f"      PPS computation skipped: {e}", flush=True)

    store_stats(
        conn,
        issn=issn,
        source_id=source["id"],
        source_name=source["name"],
        total_works=source["works_count"],
        aggregation=agg,
        pps_aggregation=pps_agg,
        pps_version_used=pps_version,
    )
    return _log(log_writer, issn, "ok", "openalex",
                source["works_count"], t0, "")


def _log(writer, issn, status, source, works_fetched, t0, error):
    row = {
        "issn":          issn,
        "status":        status,
        "source":        source,
        "works_fetched": works_fetched,
        "elapsed_sec":   round(time.time() - t0, 2),
        "error":         (error or "")[:300],
    }
    if writer:
        writer.writerow(row)
    print(f"      -> {status}  ({source}, {works_fetched:,} works, {row['elapsed_sec']}s)",
          flush=True)
    return row


# ── CSV dump (long-format, tidy) ──────────────────────────────────────────────

def dump_csvs(conn, out_dir: Path, issn_filter: list[str] | None = None):
    """
    Dump every cached journal's aggregation to long-format CSVs. If
    `issn_filter` is provided, only those ISSNs are dumped (others are
    untouched in the output dir from a prior run).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    where = ""
    params = ()
    if issn_filter:
        qs = ",".join("?" * len(issn_filter))
        where = f" WHERE issn IN ({qs})"
        params = tuple(issn_filter)

    rows = conn.execute(
        f"""SELECT issn, source_id, source_name, total_works,
                   aggregation, pps_aggregation, pps_version_used,
                   created_at, updated_at
              FROM stats
              {where}
              ORDER BY issn""",
        params,
    ).fetchall()

    # Annotate with delisted year + indexation_change from scopus_discontinued.
    disc = {
        r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT issn, year, indexation_change FROM scopus_discontinued "
            "WHERE indexation_change = 'Discontinuation' AND year >= 2000"
        )
    }
    # Also build an eissn -> (year, change) map for fallback matching.
    disc_by_eissn = {
        r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT eissn, year, indexation_change FROM scopus_discontinued "
            "WHERE eissn != '' AND indexation_change = 'Discontinuation' AND year >= 2000"
        )
    }

    paths = {name: out_dir / f"{name}.csv" for name in (
        "journals_meta", "papers_per_year", "country_trends",
        "institution_trends", "author_trends",
        "pps_flagged_year", "pps_detector_year",
        "pps_country_year", "pps_institution_year",
    )}
    files = {n: open(p, "w", encoding="utf-8", newline="") for n, p in paths.items()}
    writers = {
        "journals_meta": csv.DictWriter(files["journals_meta"], fieldnames=[
            "issn", "source_id", "source_name", "total_works",
            "delisted_year", "indexation_change", "years_covered_min",
            "years_covered_max", "unique_countries", "unique_authors",
            "pps_version_used", "cached_at_unix",
        ]),
        "papers_per_year":  csv.writer(files["papers_per_year"]),
        "country_trends":   csv.writer(files["country_trends"]),
        "institution_trends": csv.writer(files["institution_trends"]),
        "author_trends":    csv.writer(files["author_trends"]),
        "pps_flagged_year": csv.writer(files["pps_flagged_year"]),
        "pps_detector_year":   csv.writer(files["pps_detector_year"]),
        "pps_country_year":    csv.writer(files["pps_country_year"]),
        "pps_institution_year": csv.writer(files["pps_institution_year"]),
    }

    writers["journals_meta"].writeheader()
    writers["papers_per_year"].writerow(["issn", "year", "total_papers"])
    writers["country_trends"].writerow(["issn", "year", "country_code", "fractional_count"])
    writers["institution_trends"].writerow(["issn", "country_code", "year", "institution", "fractional_count"])
    writers["author_trends"].writerow(["issn", "year", "author_id", "author_name", "paper_count"])
    writers["pps_flagged_year"].writerow(["issn", "year", "flagged", "total", "pct_flagged"])
    writers["pps_detector_year"].writerow(["issn", "year", "detector", "fractional_count"])
    writers["pps_country_year"].writerow(["issn", "year", "country_code", "fractional_flagged"])
    writers["pps_institution_year"].writerow(["issn", "country_code", "year", "institution", "fractional_flagged"])

    n = 0
    for r in rows:
        issn, src_id, src_name, total_works = r[0], r[1], r[2], r[3]
        agg = json.loads(r[4])
        pps = json.loads(r[5]) if r[5] else None
        pps_ver = r[6]
        years = agg.get("years") or []
        ppy = agg.get("papersPerYear") or {}
        delisted_year, change = disc.get(issn) or disc_by_eissn.get(issn) or (None, None)

        # journals_meta
        writers["journals_meta"].writerow({
            "issn":              issn,
            "source_id":         src_id,
            "source_name":       src_name,
            "total_works":       total_works,
            "delisted_year":     delisted_year if delisted_year is not None else "",
            "indexation_change": change or "",
            "years_covered_min": years[0]  if years else "",
            "years_covered_max": years[-1] if years else "",
            "unique_countries":  (agg.get("summary") or {}).get("uniqueCountries", ""),
            "unique_authors":    (agg.get("summary") or {}).get("uniqueAuthors", ""),
            "pps_version_used":  pps_ver or "",
            "cached_at_unix":    r[8],
        })

        # papers_per_year
        for y in years:
            writers["papers_per_year"].writerow([issn, y, ppy.get(str(y), ppy.get(y, 0))])

        # country_trends
        country_data = (agg.get("country") or {}).get("data") or {}
        for cc, by_year in country_data.items():
            for y in years:
                v = by_year.get(str(y), by_year.get(y, 0))
                if v:
                    writers["country_trends"].writerow([issn, y, cc, v])

        # institution_trends
        inst = (agg.get("institution") or {}).get("data") or {}
        for cc, payload in inst.items():
            for inst_name, by_year in (payload.get("data") or {}).items():
                for y in years:
                    v = by_year.get(str(y), by_year.get(y, 0))
                    if v:
                        writers["institution_trends"].writerow([issn, cc, y, inst_name, v])

        # author_trends
        author_objs = (agg.get("author") or {}).get("authors") or []
        author_data = (agg.get("author") or {}).get("data") or {}
        name_by_id = {a["id"]: a.get("name", "") for a in author_objs}
        for aid, by_year in author_data.items():
            name = name_by_id.get(aid, "")
            for y in years:
                v = by_year.get(str(y), by_year.get(y, 0))
                if v:
                    writers["author_trends"].writerow([issn, y, aid, name, v])

        # PPS rows
        if pps:
            for y_str, pair in (pps.get("byYear") or {}).items():
                f = pair.get("flagged", 0); t = pair.get("total", 0)
                pct = round(100 * f / t, 3) if t else 0
                writers["pps_flagged_year"].writerow([issn, y_str, f, t, pct])
            for det, by_year in ((pps.get("detector") or {}).get("byYear") or {}).items():
                for y_str, v in by_year.items():
                    if v:
                        writers["pps_detector_year"].writerow([issn, y_str, det, v])
            for cc, by_year in ((pps.get("country") or {}).get("byYear") or {}).items():
                for y_str, v in by_year.items():
                    if v:
                        writers["pps_country_year"].writerow([issn, y_str, cc, v])
            for cc, payload in ((pps.get("institution") or {}).get("data") or {}).items():
                for inst_name, by_year in (payload.get("byYear") or {}).items():
                    for y_str, v in by_year.items():
                        if v:
                            writers["pps_institution_year"].writerow([issn, cc, y_str, inst_name, v])
        n += 1

    for f in files.values():
        f.close()

    print(f"\nDumped CSVs for {n} journals -> {out_dir}", flush=True)
    for name, path in paths.items():
        sz = path.stat().st_size
        print(f"  {name + '.csv':30}  {sz:>10,} bytes")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--since-year", type=int, default=2023,
                    help="Include delisted journals from this year onwards (inclusive). Default 2023.")
    ap.add_argument("--limit", type=int, default=None,
                    help="Cap how many journals to process this run (handy for dry-runs).")
    ap.add_argument("--csv-dir", type=Path, default=DEFAULT_OUT,
                    help=f"Directory for the output CSVs. Default: {DEFAULT_OUT}")
    ap.add_argument("--dump-only", action="store_true",
                    help="Skip seeding; just re-dump CSVs from whatever is already in stats.")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_PATH)
    # sqlite3.Row so app.compute_pps_aggregation can do r["key"] lookups
    # against this connection.
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _ensure_schema(conn)

    if args.dump_only:
        # Dump every delisted-since-2023 ISSN that we have cached.
        targets = discover_targets(conn, args.since_year)
        issns = [best_query_issn(t) for t in targets if best_query_issn(t)]
        dump_csvs(conn, args.csv_dir, issn_filter=issns)
        return

    targets = discover_targets(conn, args.since_year)
    print(f"discovered {len(targets)} delisted journals (year >= {args.since_year})")
    if args.limit:
        targets = targets[:args.limit]
        print(f"limiting this run to {len(targets)}")

    log_path = args.csv_dir / "run_log.csv"
    args.csv_dir.mkdir(parents=True, exist_ok=True)
    # Append mode so re-runs accumulate audit history.
    write_header = not log_path.exists() or log_path.stat().st_size == 0
    with open(log_path, "a", encoding="utf-8", newline="") as fh:
        log_writer = csv.DictWriter(fh, fieldnames=[
            "ts", "issn", "status", "source", "works_fetched", "elapsed_sec", "error",
        ])
        if write_header:
            log_writer.writeheader()

        # Wrap so every row also carries timestamp.
        ts_writer = _TsCsvWriter(log_writer)

        t_start = time.time()
        completed = 0
        for i, target in enumerate(targets, 1):
            row = seed_one(conn, target, log_writer=ts_writer, run_idx=i, total=len(targets))
            if row["status"] == "ok":
                completed += 1
            fh.flush()

        elapsed = time.time() - t_start
        print(f"\nfinished seeding: {completed}/{len(targets)} OK, "
              f"elapsed {elapsed/60:.1f} min")

    # Dump CSVs for ALL delisted-since-cutoff entries we now have cached.
    targets = discover_targets(conn, args.since_year)
    issns = [best_query_issn(t) for t in targets if best_query_issn(t)]
    dump_csvs(conn, args.csv_dir, issn_filter=issns)


class _TsCsvWriter:
    """Tiny wrapper that prepends a UTC ISO-8601 timestamp to each row."""
    def __init__(self, dictwriter):
        self.dw = dictwriter
    def writerow(self, row):
        row = dict(row)
        row["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.dw.writerow(row)


if __name__ == "__main__":
    main()
