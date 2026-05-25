"""
journal-trends backend — Flask app that caches per-journal aggregations.

Endpoints
---------
  GET  /api/stats/<issn>     -> 200 cached aggregation (+ pps_aggregation if computed) | 404
  POST /api/stats/<issn>     -> 201 (stores aggregation + pps_aggregation after verification)
  GET  /api/stats            -> 200 list of cached entries (debug)
  GET  /api/pps/version      -> 200 { version, count, loaded_at } | 404
  GET  /sitemap.xml          -> 200 XML sitemap of all cached journal deep-links
  GET  /healthz              -> 200 'ok'

Write path
----------
POST bodies are validated for shape, size, and (most importantly) cross-checked
against OpenAlex `/sources?filter=issn:<issn>` so we never cache fabricated
data. The submitted `totalWorks` must be within ±10% of OpenAlex's reported
`works_count` for that source.

If the POST body includes `paper_meta` AND a PPS dataset is loaded, the backend
computes the PPS aggregation in-line by joining the per-paper DOIs against the
`pps_papers` table, then stores the resulting roll-ups. `paper_meta` is not
persisted — only the rolled-up `pps_aggregation` is kept.

Storage
-------
SQLite (single file `cache.db` next to this script).
  - `stats`                — one row per ISSN (OpenAlex agg + optional PPS agg).
  - `pps_papers`           — the master PPS dataset, loaded by scripts/load_pps.py.
  - `scopus_sources`       — Elsevier Scopus extension list (loaded monthly
                             by scripts/load_scopus.py). Joined into
                             /api/stats responses as `scopus.source`.
  - `scopus_discontinued`  — same source, list of discontinued / policy-change
                             titles. Joined as `scopus.discontinued`. The
                             frontend marks the year on its country/institution/
                             PPS charts when `indexation_change` is the literal
                             'Discontinuation' (not 'Journal change policy').
  - `meta`                 — global key/value (pps_version, pps_count,
                             pps_loaded_at, scopus_version,
                             scopus_sources_count, scopus_discontinued_count,
                             scopus_loaded_at).

Run locally
-----------
    pip install -r requirements.txt
    python scripts/load_pps.py path/to/slim.csv.gz                # one-time
    python scripts/build_scopus.py path/to/ext_list_<Mon>_<Y>.xlsx
    python scripts/load_scopus.py                                  # monthly
    python app.py                                                  # serves on :5000

Deploy notes are in README.md.
"""

import datetime
import json
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Iterable
from xml.sax.saxutils import escape as xml_escape

import requests
from flask import Flask, Response, abort, jsonify, make_response, request
from flask_cors import CORS
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont

# ── Config ────────────────────────────────────────────────────────────────────

HERE                = Path(__file__).parent
DB_PATH             = HERE / "cache.db"
SCHEMA_PATH         = HERE / "schema.sql"
JOURNAL_TEMPLATE_PATH = HERE / "templates" / "journal.html"

SCHEMA_VERSION      = 1               # bump when frontend aggregation shape changes
FRONTEND_BASE_URL   = "https://journaltrends.netlify.app"  # used by /sitemap.xml
MAX_AGG_BYTES       = 80 * 1024 * 1024  # 80 MB POST body cap (covers AIP-sized paper_meta)
WORKS_TOLERANCE     = 0.10            # accept if claimed total within ±10% of OpenAlex
POST_PER_HOUR_PER_IP = 30             # naive per-IP rate limit for POST
OPENALEX_TIMEOUT    = 12              # seconds

# PPS aggregation tunables. Mirror the existing OpenAlex aggregator's top-N choices.
PPS_TOP_DETECTORS    = 15
PPS_TOP_COUNTRIES    = 15
PPS_TOP_INSTITUTIONS = 15

ISSN_RE = re.compile(r"^\d{4}-\d{3}[\dX]$")


# ── App + DB bootstrap ────────────────────────────────────────────────────────

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}}, supports_credentials=False)


def get_db() -> sqlite3.Connection:
    """Open a per-request SQLite connection (Flask doesn't need a pool here)."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    """Create base tables (idempotent) and migrate any new columns added in
    later versions. SQLite has no `ADD COLUMN IF NOT EXISTS`, so we check
    PRAGMA first."""
    with get_db() as conn:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))

        # v0.3.0 — add nullable PPS columns to stats if missing.
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(stats)")}
        for col, ddl in (
            ("pps_aggregation",  "TEXT"),
            ("pps_version_used", "TEXT"),
            ("pps_updated_at",   "INTEGER"),
        ):
            if col not in existing:
                conn.execute(f"ALTER TABLE stats ADD COLUMN {col} {ddl}")
        conn.commit()


init_db()


# ── PPS dataset helpers ───────────────────────────────────────────────────────

def get_pps_meta(conn: sqlite3.Connection) -> dict | None:
    """Return current PPS dataset metadata, or None if no dataset is loaded."""
    rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
    if "pps_version" not in rows:
        return None
    return {
        "version":   rows.get("pps_version"),
        "count":     int(rows.get("pps_count") or 0),
        "loaded_at": int(rows.get("pps_loaded_at") or 0),
    }


# ── Scopus dataset helpers (v0.6.0) ───────────────────────────────────────────

def get_scopus_meta(conn: sqlite3.Connection) -> dict | None:
    """
    Return current Scopus extension-list metadata, or None if not loaded.
    Degrades to None (rather than raising) if the `meta` table is missing
    entirely — keeps /api/stats serving on a half-migrated DB.
    """
    try:
        rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
    except sqlite3.OperationalError as exc:
        app.logger.warning("scopus meta unavailable (meta table missing?): %s", exc)
        return None
    if "scopus_version" not in rows:
        return None
    return {
        "version":            rows.get("scopus_version"),
        "sources_count":      int(rows.get("scopus_sources_count") or 0),
        "discontinued_count": int(rows.get("scopus_discontinued_count") or 0),
        "loaded_at":          int(rows.get("scopus_loaded_at") or 0),
    }


def lookup_scopus(conn: sqlite3.Connection, issns: Iterable[str]) -> dict:
    """
    Look up Scopus rows for the supplied ISSNs (already normalised to
    XXXX-XXXX form). Matches a row when the queried ISSN appears in either
    `issn` or `eissn`. Returns ``{source, discontinued}`` — either may be
    None if no row matches.

    Multiple ISSNs are tried in order; first hit wins. (A frontend that
    knows both print + electronic ISSNs for a journal can pass both.)

    Degrades gracefully (returns `{source: None, discontinued: None}`) on
    `sqlite3.OperationalError` so a missing or partially-migrated
    `scopus_*` table never 500s the whole stats endpoint. This matters
    after cache.db rollbacks that predate v0.6.0 — the new GET handler
    keeps working; the frontend simply hides the Scopus card.
    """
    empty = {"source": None, "discontinued": None}
    issns = [i for i in issns if i]
    if not issns:
        return empty

    placeholders = ",".join("?" for _ in issns)
    src_row = None
    dis_row = None
    try:
        src_row = conn.execute(
            f"""SELECT issn, eissn, source_title, active, coverage
                  FROM scopus_sources
                 WHERE (issn  != '' AND issn  IN ({placeholders}))
                    OR (eissn != '' AND eissn IN ({placeholders}))
                 LIMIT 1""",
            (*issns, *issns),
        ).fetchone()
        dis_row = conn.execute(
            f"""SELECT issn, eissn, source_title, indexation_change, year
                  FROM scopus_discontinued
                 WHERE (issn  != '' AND issn  IN ({placeholders}))
                    OR (eissn != '' AND eissn IN ({placeholders}))
                 LIMIT 1""",
            (*issns, *issns),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        app.logger.warning("scopus lookup failed (tables missing?): %s", exc)
        return empty

    return {
        "source":       dict(src_row) if src_row else None,
        "discontinued": dict(dis_row) if dis_row else None,
    }


def compute_pps_aggregation(conn: sqlite3.Connection,
                            paper_meta: list[dict],
                            pps_version: str) -> dict:
    """
    Match every DOI in `paper_meta` against the loaded PPS dataset and roll up:
      - byYear:        { year: { flagged, total } }       — Card 1
      - detector:      { topDetectors[15], byYear, totals }  — Card 2 (fractional 1/N)
      - country:       { topCountries[15],  byYear, totals }  — Card 3 (fractional 1/N)
      - institution:   { countries, data: { cc: { topInstitutions[15], byYear } } } — Card 4

    `paper_meta` shape (from frontend):
      [{ doi, year, countries: [], institutions: [{country, name}] }, ...]
    """
    # ── Collect totals per year (regardless of flagged status) ──────────────
    year_total: dict[int, int] = defaultdict(int)
    for p in paper_meta:
        y = p.get("year")
        if isinstance(y, int):
            year_total[y] += 1

    # ── Look up which DOIs are flagged. Use a temp table for efficient JOIN. ─
    dois = [p["doi"] for p in paper_meta if isinstance(p.get("doi"), str)]
    flagged: dict[str, str] = {}     # doi -> detectors string
    if dois:
        cur = conn.cursor()
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _incoming (doi TEXT PRIMARY KEY)")
        cur.execute("DELETE FROM _incoming")
        cur.executemany("INSERT OR IGNORE INTO _incoming (doi) VALUES (?)",
                        ((d,) for d in dois))
        for row in cur.execute(
            """SELECT i.doi, p.detectors
                 FROM _incoming AS i
                 JOIN pps_papers AS p ON p.doi = i.doi"""
        ):
            flagged[row["doi"]] = row["detectors"]
        cur.execute("DROP TABLE _incoming")

    # ── Roll up per-paper data into the four chart shapes ──────────────────
    year_flagged: dict[int, int]                                            = defaultdict(int)
    detector_y:   dict[int, dict[str, float]]                                = defaultdict(lambda: defaultdict(float))
    detector_tot: dict[str, float]                                           = defaultdict(float)
    country_y:    dict[int, dict[str, float]]                                = defaultdict(lambda: defaultdict(float))
    country_tot:  dict[str, float]                                           = defaultdict(float)
    inst_country_y: dict[str, dict[int, dict[str, float]]]                   = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    inst_country_tot: dict[str, dict[str, float]]                            = defaultdict(lambda: defaultdict(float))

    for p in paper_meta:
        doi  = p.get("doi")
        year = p.get("year")
        if not isinstance(year, int) or doi not in flagged:
            continue
        year_flagged[year] += 1

        # Detector composition (fractional 1/N)
        det_str = flagged[doi]
        detectors = [d.strip() for d in det_str.split(";") if d.strip()]
        if detectors:
            dfrac = 1.0 / len(detectors)
            for d in detectors:
                detector_y[year][d] += dfrac
                detector_tot[d]      += dfrac

        # Country distribution of this flagged paper (fractional 1/N countries)
        countries = p.get("countries") or []
        countries = [c for c in countries if isinstance(c, str) and c]
        if countries:
            cfrac = 1.0 / len(countries)
            for c in countries:
                country_y[year][c] += cfrac
                country_tot[c]     += cfrac

        # Institution distribution per country (fractional 1/M within each country)
        insts = p.get("institutions") or []
        per_country: dict[str, list[str]] = defaultdict(list)
        seen_pair = set()
        for it in insts:
            cc = (it or {}).get("country")
            nm = (it or {}).get("name")
            if not cc or not nm:
                continue
            key = (cc, nm)
            if key in seen_pair:
                continue
            seen_pair.add(key)
            per_country[cc].append(nm)
        for cc, names in per_country.items():
            ifrac = 1.0 / len(names)
            for nm in names:
                inst_country_y[cc][year][nm]   += ifrac
                inst_country_tot[cc][nm]       += ifrac

    # ── Pick top-N detectors ────────────────────────────────────────────────
    sorted_detectors = sorted(detector_tot.items(), key=lambda kv: -kv[1])
    top_detectors = [d for d, _ in sorted_detectors[:PPS_TOP_DETECTORS]]
    other_detectors = [d for d, _ in sorted_detectors[PPS_TOP_DETECTORS:]]

    # ── Pick top-N countries ────────────────────────────────────────────────
    sorted_countries = sorted(country_tot.items(), key=lambda kv: -kv[1])
    top_countries = [c for c, _ in sorted_countries[:PPS_TOP_COUNTRIES]]
    other_countries = [c for c, _ in sorted_countries[PPS_TOP_COUNTRIES:]]

    # ── Build output (compact JSON-friendly shapes) ─────────────────────────
    years = sorted(year_total.keys())

    by_year_out = {
        str(y): {"flagged": year_flagged.get(y, 0), "total": year_total[y]}
        for y in years
    }

    def _round(x: float) -> float:
        return round(x, 3)

    def _topNandOther(top: list[str], tail: list[str], y_data: dict[int, dict[str, float]]):
        out = {}
        for k in top:
            out[k] = {str(y): _round(y_data[y].get(k, 0.0)) for y in years}
        if tail:
            out["Other"] = {}
            for y in years:
                s = sum(y_data[y].get(k, 0.0) for k in tail)
                out["Other"][str(y)] = _round(s)
        return out

    detector_out = {
        "topDetectors": top_detectors + (["Other"] if other_detectors else []),
        "byYear": _topNandOther(top_detectors, other_detectors, detector_y),
        "totals": {k: _round(v) for k, v in sorted_detectors},
    }
    country_out = {
        "topCountries": top_countries + (["Other"] if other_countries else []),
        "byYear": _topNandOther(top_countries, other_countries, country_y),
        "totals": {k: _round(v) for k, v in sorted_countries},
    }

    institution_out = {"countries": [], "data": {}}
    # Show institutions only for the same top countries we display in the country card.
    for cc in top_countries:
        per_inst_tot = inst_country_tot.get(cc) or {}
        if not per_inst_tot:
            continue
        sorted_insts = sorted(per_inst_tot.items(), key=lambda kv: -kv[1])
        top_insts = [n for n, _ in sorted_insts[:PPS_TOP_INSTITUTIONS]]
        tail_insts = [n for n, _ in sorted_insts[PPS_TOP_INSTITUTIONS:]]
        cc_y = inst_country_y.get(cc) or {}
        cc_data = {}
        for nm in top_insts:
            cc_data[nm] = {str(y): _round(cc_y.get(y, {}).get(nm, 0.0)) for y in years}
        if tail_insts:
            cc_data["Other"] = {}
            for y in years:
                s = sum(cc_y.get(y, {}).get(n, 0.0) for n in tail_insts)
                cc_data["Other"][str(y)] = _round(s)
        institution_out["countries"].append(cc)
        institution_out["data"][cc] = {
            "topInstitutions": top_insts + (["Other"] if tail_insts else []),
            "byYear": cc_data,
        }

    total_flagged = sum(year_flagged.values())
    total_checked = sum(year_total.values())

    return {
        "schema_version": 1,
        "pps_version_used": pps_version,
        "totals": {"flagged": total_flagged, "checked": total_checked},
        "byYear":      by_year_out,
        "detector":    detector_out,
        "country":     country_out,
        "institution": institution_out,
    }


# ── Utilities ─────────────────────────────────────────────────────────────────

def normalize_issn(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip().upper().replace(" ", "")
    if re.fullmatch(r"\d{7}[\dX]", s):
        s = s[:4] + "-" + s[4:]
    return s if ISSN_RE.fullmatch(s) else None


def short_id(url_or_id: str) -> str:
    if not url_or_id:
        return ""
    return str(url_or_id).replace("https://openalex.org/", "").replace("http://openalex.org/", "")


# ── Slug / journal-page URL helpers (v0.7.0) ──────────────────────────────────

_SLUG_NONALNUM = re.compile(r"[^a-z0-9]+")
_ISSN_TAIL_RE  = re.compile(r"(\d{4}-\d{3}[\dX])$", re.IGNORECASE)
_SLUG_MAXLEN   = 80


def slugify(name: str, maxlen: int = _SLUG_MAXLEN) -> str:
    """
    'Reviews of Modern Physics' -> 'reviews-of-modern-physics'.
    'Médecine du Sommeil'       -> 'medecine-du-sommeil'  (ASCII-folded).
    Returns 'journal' for empty / falsy input so the URL stays well-formed.
    Caps at `maxlen` chars and trims at the last hyphen boundary so a slug
    never ends mid-word.
    """
    if not name:
        return "journal"
    folded = (unicodedata.normalize("NFKD", str(name))
              .encode("ascii", "ignore").decode("ascii").lower())
    slug = _SLUG_NONALNUM.sub("-", folded).strip("-")
    if len(slug) > maxlen:
        head = slug[:maxlen]
        # If the cap landed mid-word, trim back to the last hyphen.
        if "-" in head and not slug[maxlen:maxlen+1] in ("-", ""):
            head = head.rsplit("-", 1)[0]
        slug = head.strip("-")
    return slug or "journal"


def canonical_journal_path(issn: str, source_name: str | None) -> str:
    """Return the canonical site-relative URL for a journal's prerendered page."""
    return f"/journal/{slugify(source_name)}-{issn}"


def _esc_text(s: str) -> str:
    return (str(s or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _esc_attr(s: str) -> str:
    return _esc_text(s).replace('"', "&quot;").replace("'", "&#39;")


def _build_journal_jsonld(name: str, issn: str, works: int, canonical_url: str) -> str:
    """
    Per-journal Schema.org JSON-LD block. Periodical describes the journal
    itself; Dataset describes the publication-trends dashboard on this page.
    Both anchored to the canonical URL for crawler clarity.
    """
    graph = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "Periodical",
                "@id":   f"{canonical_url}#periodical",
                "name":  name,
                "issn":  issn,
                "url":   canonical_url,
            },
            {
                "@type":       "Dataset",
                "name":        f"Publication trends for {name}",
                "description": (
                    f"Country, institution and author publication trends, "
                    f"year-on-year growth, and Problematic Paper Screener "
                    f"integrity-flag rates for {name} (ISSN {issn}) — "
                    f"derived from {works:,} works indexed in OpenAlex."
                ),
                "url":         canonical_url,
                "creator":     {"@type": "Organization", "name": "Journal Trends"},
                "isBasedOn":   {"@id": f"{canonical_url}#periodical"},
                "keywords": [
                    "publication trends", "journal statistics",
                    "country publication trends", "institution publication trends",
                    "author productivity", "PPS", "Problematic Paper Screener",
                    "OpenAlex", "research integrity", "compare journals",
                ],
                "license":     "https://creativecommons.org/licenses/by/4.0/",
            },
        ],
    }
    return ('<script type="application/ld+json">'
            + json.dumps(graph, separators=(",", ":"), ensure_ascii=False)
            + '</script>')


# ── Per-journal OG thumbnail (v0.8.0) ────────────────────────────────────────
# 1200x630 PNG rendered with PIL: country stacked-bar chart (absolute mode) +
# Journal Trends brand + journal name. Served at /journal/<slug>-<issn>.png
# and referenced from the per-journal page's og:image / twitter:image meta
# tags so LinkedIn / X / Slack / WhatsApp previews show the actual chart
# instead of the generic site card.

OG_W, OG_H        = 1200, 630
OG_BG             = (13, 17, 23)         # var(--bg)
OG_SURF           = (22, 27, 34)         # var(--surface)
OG_BORDER         = (48, 54, 61)
OG_TEXT           = (240, 246, 252)
OG_MUTED          = (139, 148, 158)
OG_ACCENT_BLUE    = (46, 168, 245)       # brand "Journal" colour
OG_ACCENT_AMBER   = (247, 183, 49)       # brand "Trends" colour
OG_OTHER          = (140, 148, 159)      # matches frontend OTHER_COLOR

# Palette mirrors the frontend's src/charts/shared.js PALETTE — keeps the
# share thumbnail visually consistent with what users see on the live chart.
OG_PALETTE = [
    (46, 168, 245), (247, 183, 49), (252, 92, 101), (69, 170, 242),  (165, 94, 234),
    (38, 222, 129), (253, 150, 68), (235, 59, 90),  (15, 185, 177), (119, 140, 163),
    (254, 211, 48), (32, 191, 107), (136, 84, 208), (75, 123, 236), (231, 76, 60),
    (230, 126, 34), (26, 188, 156), (52, 152, 219), (155, 89, 182), (243, 156, 18),
]

OG_THUMB_TOP_COUNTRIES = 8   # keep the stack readable at 1200x630


def _og_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """Pick a usable system font on Windows / Linux (PA). Fall back to PIL's
    bitmap default if none of the candidates are available — keeps the
    renderer crash-free on minimal images."""
    candidates = (
        ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/segoeui.ttf"] if bold
        else ["C:/Windows/Fonts/segoeui.ttf"]
    ) + [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/SFNS.ttf",
    ]
    for p in candidates:
        try:
            return ImageFont.truetype(p, size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


def _truncate(text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    """Truncate `text` with an ellipsis until it fits in `max_w` pixels."""
    if font.getlength(text) <= max_w:
        return text
    ell = "…"
    while text and font.getlength(text + ell) > max_w:
        text = text[:-1]
    return (text.rstrip() + ell) if text else ell


def render_country_thumbnail(row: sqlite3.Row, aggregation: dict) -> bytes:
    """
    Produce a 1200x630 PNG for the journal's share card. Layout:

        ┌──────────────────────────────────────────────┐
        │ HEADER:  [JT] Journal Trends                 │  ~110 px
        │          <Journal name>  · ISSN <issn>       │
        ├──────────────────────────────────────────────┤
        │                                              │
        │   COUNTRY STACKED BAR    ¦   LEGEND          │  ~400 px
        │   (top 8 + Other, abs)   ¦   (top 8 + Other) │
        │                                              │
        ├──────────────────────────────────────────────┤
        │ FOOTER:  url               summary stats     │  ~120 px
        └──────────────────────────────────────────────┘
    """
    name        = (row["source_name"] or "Untitled journal").strip()
    issn        = row["issn"]
    total_works = int(row["total_works"] or 0)
    years       = aggregation.get("years") or []
    country     = aggregation.get("country") or {}
    top_codes   = country.get("topCountries") or []
    data        = country.get("data") or {}

    img  = Image.new("RGB", (OG_W, OG_H), OG_BG)
    draw = ImageDraw.Draw(img)

    # ── Header ───────────────────────────────────────────────────────────────
    f_brand_blue  = _og_font(52, bold=True)
    f_brand_amber = _og_font(52, bold=True)
    f_journal     = _og_font(34, bold=True)
    f_meta        = _og_font(22)
    f_legend      = _og_font(20)
    f_axis        = _og_font(18)
    f_footer      = _og_font(20)

    # Brand wordmark — split-colour "Journal" + "Trends", left side
    pad_l = 50
    pad_t = 36
    blue_text  = "Journal"
    amber_text = " Trends"
    draw.text((pad_l, pad_t), blue_text,  font=f_brand_blue,  fill=OG_ACCENT_BLUE)
    blue_w = f_brand_blue.getlength(blue_text)
    draw.text((pad_l + blue_w, pad_t), amber_text, font=f_brand_amber, fill=OG_ACCENT_AMBER)

    # Journal name + ISSN — below the wordmark
    journal_y = pad_t + 64
    name_fit  = _truncate(name, f_journal, OG_W - pad_l * 2)
    draw.text((pad_l, journal_y), name_fit, font=f_journal, fill=OG_TEXT)
    meta_y    = journal_y + 40
    draw.text((pad_l, meta_y), f"ISSN {issn}  ·  {total_works:,} works  ·  publication trends",
              font=f_meta, fill=OG_MUTED)

    # Subtle divider below the header
    div_y = 195
    draw.line([(pad_l, div_y), (OG_W - pad_l, div_y)], fill=OG_BORDER, width=1)

    # ── Chart area + legend ──────────────────────────────────────────────────
    chart_x0, chart_y0 = 80,  235
    chart_x1, chart_y1 = 830, 555
    chart_w = chart_x1 - chart_x0
    chart_h = chart_y1 - chart_y0

    # Pick the top-N countries by total, fold the rest into "Other".
    sorted_codes = [c for c in top_codes if c != "Other"]   # drop the agg's Other
    totals = country.get("totals") or {}
    sorted_codes.sort(key=lambda c: -float(totals.get(c, 0)))
    top_n = sorted_codes[:OG_THUMB_TOP_COUNTRIES]
    tail  = sorted_codes[OG_THUMB_TOP_COUNTRIES:]
    series = list(top_n)
    if tail or "Other" in (top_codes or []):
        series.append("Other")

    # Aggregate per-year values for plotting.
    def _vals_for(code):
        out = []
        if code == "Other":
            other_data = data.get("Other") or {}
            for y in years:
                v = float(other_data.get(str(y), other_data.get(y, 0)) or 0)
                for c in tail:
                    cd = data.get(c) or {}
                    v += float(cd.get(str(y), cd.get(y, 0)) or 0)
                out.append(v)
        else:
            cd = data.get(code) or {}
            for y in years:
                out.append(float(cd.get(str(y), cd.get(y, 0)) or 0))
        return out

    series_vals = {c: _vals_for(c) for c in series}
    year_totals = [sum(series_vals[c][i] for c in series) for i in range(len(years))]
    y_max = max(year_totals) if year_totals else 1

    # Empty-data fallback
    if not years or y_max <= 0:
        draw.rectangle([chart_x0, chart_y0, chart_x1, chart_y1], outline=OG_BORDER, width=1)
        msg = "No publication data"
        msg_w = f_journal.getlength(msg)
        draw.text((chart_x0 + (chart_w - msg_w) / 2, chart_y0 + chart_h / 2 - 20),
                  msg, font=f_journal, fill=OG_MUTED)
    else:
        # Background panel for the chart
        draw.rectangle([chart_x0 - 8, chart_y0 - 8, chart_x1 + 8, chart_y1 + 8],
                       fill=OG_SURF, outline=OG_BORDER, width=1)

        # Y-axis ticks (3 levels)
        for frac, lbl_v in ((1.0, y_max), (0.5, y_max / 2), (0.0, 0)):
            ty = chart_y1 - (chart_h * frac)
            lbl = (f"{int(lbl_v / 1000)}k" if lbl_v >= 1000 else f"{int(lbl_v)}")
            draw.line([(chart_x0, ty), (chart_x1, ty)], fill=OG_BORDER, width=1)
            tw = f_axis.getlength(lbl)
            draw.text((chart_x0 - tw - 8, ty - 10), lbl, font=f_axis, fill=OG_MUTED)

        # Bars
        n = len(years)
        gap = 4 if n <= 20 else 2
        bar_w = max(2, (chart_w - gap * (n - 1)) / max(n, 1))
        colour_for = {c: (OG_OTHER if c == "Other" else OG_PALETTE[i % len(OG_PALETTE)])
                      for i, c in enumerate(series)}
        for i, y in enumerate(years):
            bx = chart_x0 + i * (bar_w + gap)
            stack_top = chart_y1
            for c in series:
                v = series_vals[c][i]
                if v <= 0:
                    continue
                seg_h = (v / y_max) * chart_h
                draw.rectangle(
                    [bx, stack_top - seg_h, bx + bar_w, stack_top],
                    fill=colour_for[c],
                )
                stack_top -= seg_h

        # X-axis year labels (start, mid, end)
        if n >= 2:
            label_idxs = sorted(set([0, n // 2, n - 1]))
            for i in label_idxs:
                bx = chart_x0 + i * (bar_w + gap) + bar_w / 2
                lbl = str(years[i])
                lw = f_axis.getlength(lbl)
                draw.text((bx - lw / 2, chart_y1 + 10), lbl, font=f_axis, fill=OG_MUTED)

    # ── Legend (right side) ──────────────────────────────────────────────────
    leg_x = 870
    leg_y = chart_y0 - 8
    leg_dot = 14
    leg_gap = 28
    draw.text((leg_x, leg_y), "Countries", font=f_legend, fill=OG_MUTED)
    leg_y += 28
    for c in series:
        col = OG_OTHER if c == "Other" else OG_PALETTE[series.index(c) % len(OG_PALETTE)]
        draw.rectangle([leg_x, leg_y + 4, leg_x + leg_dot, leg_y + 4 + leg_dot],
                       fill=col)
        draw.text((leg_x + leg_dot + 8, leg_y), c, font=f_legend, fill=OG_TEXT)
        leg_y += leg_gap
        if leg_y > chart_y1:
            break

    # ── Footer ───────────────────────────────────────────────────────────────
    footer_y = OG_H - 50
    url      = "journaltrends.netlify.app"
    draw.text((pad_l, footer_y), url, font=f_footer, fill=OG_MUTED)
    tag      = "Choose journals wisely."
    tag_w    = f_footer.getlength(tag)
    draw.text((OG_W - pad_l - tag_w, footer_y), tag,
              font=f_footer, fill=OG_ACCENT_AMBER)

    # Encode to PNG bytes
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# Template is cached at module load — re-deploy/reload Flask if you edit it.
_JOURNAL_TEMPLATE: str | None = None


def _load_template() -> str:
    """Read templates/journal.html on first call; cache for subsequent calls."""
    global _JOURNAL_TEMPLATE
    if _JOURNAL_TEMPLATE is None:
        if not JOURNAL_TEMPLATE_PATH.exists():
            raise FileNotFoundError(
                f"missing {JOURNAL_TEMPLATE_PATH} — run "
                f"`python scripts/sync_frontend_template.py` to seed it from "
                f"the frontend's index.html"
            )
        _JOURNAL_TEMPLATE = JOURNAL_TEMPLATE_PATH.read_text(encoding="utf-8")
    return _JOURNAL_TEMPLATE


def render_journal_html(row: sqlite3.Row) -> str:
    """
    Build a per-journal page by surgical substitution in the frontend's
    index.html template. Replaces the SEO-relevant head tags (title, meta
    description, OG + Twitter cards, canonical URL) and the visible <h1>
    so crawlers see journal-specific content immediately. Injects a
    Periodical + Dataset JSON-LD block right before </head>.
    """
    name  = row["source_name"] or "Untitled journal"
    issn  = row["issn"]
    works = int(row["total_works"] or 0)
    canonical = f"{FRONTEND_BASE_URL}{canonical_journal_path(issn, name)}"

    title = (f"{name} — Publication Trends, Country / Institution / Author Stats "
             f"& PPS Flags | Journal Trends")
    desc  = (f"Free interactive country, institution and author publication-trend "
             f"charts plus Problematic Paper Screener integrity-flag rates for "
             f"{name} (ISSN {issn}). {works:,} works indexed in OpenAlex. "
             f"Compare academic journals before you submit.")

    html = _load_template()

    def _sub_one(pattern, repl, html_):
        return re.sub(pattern, repl, html_, count=1, flags=re.S | re.I)

    html = _sub_one(r"<title>.*?</title>",
                    f"<title>{_esc_text(title)}</title>", html)

    html = _sub_one(r'<meta\s+name="description"\s+content="[^"]*"\s*/?>',
                    f'<meta name="description" content="{_esc_attr(desc)}">', html)

    html = _sub_one(r'<link\s+rel="canonical"\s+href="[^"]*"\s*/?>',
                    f'<link rel="canonical" href="{_esc_attr(canonical)}">', html)

    html = _sub_one(r'<meta\s+property="og:title"\s+content="[^"]*"\s*/?>',
                    f'<meta property="og:title" content="{_esc_attr(title)}">', html)

    html = _sub_one(r'<meta\s+property="og:description"\s+content="[^"]*"\s*/?>',
                    f'<meta property="og:description" content="{_esc_attr(desc)}">', html)

    html = _sub_one(r'<meta\s+property="og:url"\s+content="[^"]*"\s*/?>',
                    f'<meta property="og:url" content="{_esc_attr(canonical)}">', html)

    html = _sub_one(r'<meta\s+name="twitter:title"\s+content="[^"]*"\s*/?>',
                    f'<meta name="twitter:title" content="{_esc_attr(title)}">', html)

    html = _sub_one(r'<meta\s+name="twitter:description"\s+content="[^"]*"\s*/?>',
                    f'<meta name="twitter:description" content="{_esc_attr(desc)}">', html)

    # ── Per-journal OG / Twitter thumbnail (v0.8.0) ──────────────────────────
    # Point the social-share preview at the dynamically rendered country chart
    # PNG instead of the generic site og-image. Image lives at the same
    # canonical URL with a `.png` suffix so cache invalidation / sharing is
    # trivial. Width / height stay at 1200x630 (already in the template).
    og_image_url = f"{canonical}.png"
    og_image_alt = (f"Country-stacked publication trends for {name} (ISSN {issn}) "
                    f"— Journal Trends")
    html = _sub_one(r'<meta\s+property="og:image"\s+content="[^"]*"\s*/?>',
                    f'<meta property="og:image" content="{_esc_attr(og_image_url)}">', html)
    html = _sub_one(r'<meta\s+property="og:image:alt"\s+content="[^"]*"\s*/?>',
                    f'<meta property="og:image:alt" content="{_esc_attr(og_image_alt)}">', html)
    html = _sub_one(r'<meta\s+name="twitter:image"\s+content="[^"]*"\s*/?>',
                    f'<meta name="twitter:image" content="{_esc_attr(og_image_url)}">', html)

    # Replace the visible homepage h1 with the journal name. Crawlers + AI
    # agents see the journal name as the primary heading.
    html = _sub_one(r"<h1>[^<]*</h1>",
                    f"<h1>{_esc_text(name)}</h1>", html)

    # Also overwrite the homepage subtitle paragraph with a journal-focused
    # blurb so the prose under the <h1> isn't generic.
    journal_blurb = (
        f"Publication-trend dashboard for <strong>{_esc_text(name)}</strong> "
        f"(ISSN <code>{_esc_text(issn)}</code>) — country, institution and "
        f"author breakdowns plus Problematic Paper Screener integrity-flag "
        f"rates, derived from {works:,} works indexed in OpenAlex."
    )
    html = _sub_one(r'<p class="subtitle">.*?</p>',
                    f'<p class="subtitle">{journal_blurb}</p>', html)

    # Inject Periodical + Dataset JSON-LD just before </head>.
    extra_jsonld = _build_journal_jsonld(name, issn, works, canonical)
    html = html.replace("</head>", extra_jsonld + "\n</head>", 1)

    return html


# Naive in-process rate limit. Resets on app restart; that's fine for an MVP.
_rate_buckets: dict[str, list[float]] = {}


def rate_limit_post(ip: str) -> bool:
    now = time.time()
    cutoff = now - 3600
    bucket = _rate_buckets.setdefault(ip, [])
    bucket[:] = [t for t in bucket if t > cutoff]
    if len(bucket) >= POST_PER_HOUR_PER_IP:
        return False
    bucket.append(now)
    return True


def client_ip() -> str:
    # Behind PythonAnywhere's proxy the real IP arrives in X-Real-IP.
    return request.headers.get("X-Real-IP") or request.remote_addr or "unknown"


def lookup_openalex_source(issn: str) -> dict | None:
    """Hit OpenAlex /sources?filter=issn:<issn> and return the best match dict, or None."""
    try:
        r = requests.get(
            "https://api.openalex.org/sources",
            params={"filter": f"issn:{issn}", "per_page": 5,
                    "mailto": "journal-trends-backend@example.com"},
            timeout=OPENALEX_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
    except requests.RequestException as exc:
        app.logger.warning("openalex lookup failed for %s: %s", issn, exc)
        return None
    results = data.get("results") or []
    if not results:
        return None
    # Pick the entry with the largest works_count (handles journal merges/aliases).
    return max(results, key=lambda s: s.get("works_count") or 0)


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route("/sitemap.xml")
def sitemap_xml():
    """
    XML sitemap. Lists every cached journal as a pretty
    `<frontend>/journal/<slug>-<issn>` URL (v0.7.0) so crawlers + AI
    agents see one canonical, journal-name-bearing URL per journal —
    much better signal for "rank for journal name" queries than the
    legacy `?issn=…` form.
    """
    today = datetime.date.today().isoformat()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT issn, source_name, updated_at FROM stats WHERE schema_version = ? "
            "ORDER BY updated_at DESC",
            (SCHEMA_VERSION,),
        ).fetchall()

    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    parts.append(
        f"  <url><loc>{xml_escape(FRONTEND_BASE_URL)}/</loc>"
        f"<lastmod>{today}</lastmod>"
        f"<changefreq>weekly</changefreq>"
        f"<priority>1.0</priority></url>"
    )
    for r in rows:
        path = canonical_journal_path(r["issn"], r["source_name"])
        loc  = f"{FRONTEND_BASE_URL}{path}"
        lastmod = datetime.date.fromtimestamp(r["updated_at"]).isoformat()
        parts.append(
            f"  <url><loc>{xml_escape(loc)}</loc>"
            f"<lastmod>{lastmod}</lastmod>"
            f"<changefreq>monthly</changefreq>"
            f"<priority>0.8</priority></url>"
        )
    parts.append("</urlset>")
    body = "\n".join(parts) + "\n"
    return Response(body, mimetype="application/xml")


# ── Per-journal SEO-optimised HTML page (v0.7.0) ──────────────────────────────

@app.route("/journal/<path:slug_issn>")
def journal_page(slug_issn):
    """
    SEO-optimised per-journal page (HTML) OR the per-journal OG-card
    thumbnail (PNG, when the path ends with `.png`).

    HTML: Netlify proxies `/journal/*` here as a rewrite (status 200) so the
    URL stays on the frontend domain. The response is the frontend's
    index.html with surgical head substitutions + journal-name <h1>, so
    crawlers see journal-specific title, meta description, OG cards, and
    JSON-LD without rendering JS — and the same SPA hydrates on top for
    human visitors.

    PNG: 1200x630 country stacked-bar chart + Journal Trends brand +
    journal name. Referenced from the HTML page's og:image / twitter:image
    so LinkedIn / X / Slack / WhatsApp previews show the actual chart.

    URL is `/journal/<slug>-<issn>(.png)?`. If the request's slug differs
    from the canonical slug for that ISSN, 301 to the canonical form so
    search engines (and social-card scrapers) see one URL per journal.

    A bare `/journal/<issn>` (no slug) is also accepted and 301s to the
    canonical slug+issn URL — useful as a stable shortener.

    Returns 404 if the journal isn't in the cache.
    """
    is_png = slug_issn.endswith(".png")
    bare   = slug_issn[:-4] if is_png else slug_issn

    # Extract trailing ISSN
    m = _ISSN_TAIL_RE.search(bare)
    if not m:
        abort(404)
    issn = normalize_issn(m.group(1))
    if not issn:
        abort(404)

    with get_db() as conn:
        if is_png:
            row = conn.execute(
                "SELECT issn, source_id, source_name, total_works, "
                "aggregation, updated_at "
                "FROM stats WHERE issn = ? AND schema_version = ?",
                (issn, SCHEMA_VERSION),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT issn, source_id, source_name, total_works, updated_at "
                "FROM stats WHERE issn = ? AND schema_version = ?",
                (issn, SCHEMA_VERSION),
            ).fetchone()
    if not row:
        abort(404)

    canonical_html_path = canonical_journal_path(issn, row["source_name"])
    canonical_path = canonical_html_path + (".png" if is_png else "")
    requested_path = f"/journal/{slug_issn}"

    if requested_path != canonical_path:
        # 301 to canonical. Relative Location so the browser stays on the
        # same host (Netlify when proxied, PA when hit directly).
        resp = make_response("", 301)
        resp.headers["Location"] = canonical_path
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    # ── PNG branch ───────────────────────────────────────────────────────────
    if is_png:
        try:
            aggregation = json.loads(row["aggregation"])
            png = render_country_thumbnail(row, aggregation)
        except Exception as exc:
            app.logger.exception("OG thumbnail render failed for %s: %s", issn, exc)
            abort(500, description="thumbnail render failed")
        return Response(
            png,
            mimetype="image/png",
            # Aggressive edge + browser cache. The chart only changes when
            # the aggregation does (rare); a stale share preview for an hour
            # is fine. `must-revalidate` keeps freshness honest after expiry.
            headers={
                "Cache-Control": "public, max-age=3600, s-maxage=3600, must-revalidate",
            },
        )

    # ── HTML branch (unchanged) ──────────────────────────────────────────────
    html = render_journal_html(row)
    return Response(
        html,
        # `mimetype="text/html"` makes Flask append the default ;charset=utf-8
        # exactly once (passing the full string ourselves doubles it).
        mimetype="text/html",
        # Cache 5 min at the edge; revalidate on every prod deploy. Cheap
        # enough that even uncached requests cost ~5ms (template is in RAM).
        headers={"Cache-Control": "public, max-age=300, s-maxage=300"},
    )


@app.route("/api/pps/version", methods=["GET"])
def pps_version():
    with get_db() as conn:
        meta = get_pps_meta(conn)
    if not meta:
        abort(404, description="no PPS dataset loaded")
    return jsonify(meta)


@app.route("/api/stats", methods=["GET"])
def list_stats():
    with get_db() as conn:
        rows = conn.execute(
            """SELECT issn, source_id, source_name, total_works, schema_version,
                      created_at, updated_at
               FROM stats
               WHERE schema_version = ?
               ORDER BY updated_at DESC""",
            (SCHEMA_VERSION,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/stats/<issn>", methods=["GET"])
def get_stats(issn):
    norm = normalize_issn(issn)
    if not norm:
        abort(400, description="invalid issn")
    with get_db() as conn:
        row = conn.execute(
            """SELECT * FROM stats
               WHERE issn = ? AND schema_version = ?""",
            (norm, SCHEMA_VERSION),
        ).fetchone()
    if not row:
        abort(404)

    # PPS columns may be NULL for entries cached before a PPS dataset was loaded.
    pps_agg = json.loads(row["pps_aggregation"]) if row["pps_aggregation"] else None

    # Optional extra ISSNs from the frontend (?also=A,B) — typically the
    # OpenAlex issn_l + alternate ISSNs for the same source, so a paste-of-
    # print-ISSN still resolves a Scopus row registered under the electronic
    # form (or vice versa). Silently dropped if any look invalid.
    extra_issns = []
    for raw in (request.args.get("also") or "").split(","):
        n = normalize_issn(raw)
        if n:
            extra_issns.append(n)

    with get_db() as conn:
        pps_meta_now    = get_pps_meta(conn)
        scopus_meta_now = get_scopus_meta(conn)
        scopus          = lookup_scopus(conn, [norm, *extra_issns])

    return jsonify({
        "issn":             row["issn"],
        "source_id":        row["source_id"],
        "source_name":      row["source_name"],
        "total_works":      row["total_works"],
        "schema_version":   row["schema_version"],
        "created_at":       row["created_at"],
        "updated_at":       row["updated_at"],
        "aggregation":      json.loads(row["aggregation"]),
        "pps_aggregation":  pps_agg,
        "pps_version_used": row["pps_version_used"],
        "pps_updated_at":   row["pps_updated_at"],
        # Current dataset metadata so the UI can show whether the cached PPS agg
        # is from an older dataset version (we don't auto-recompute in v0.3.0).
        "pps_dataset":      pps_meta_now,
        # Scopus extension-list join (v0.6.0). `source` and `discontinued` may
        # each be null. The frontend's "Delisted by Scopus" chart marker should
        # fire only when scopus.discontinued.indexation_change == 'Discontinuation'.
        "scopus":           scopus,
        "scopus_dataset":   scopus_meta_now,
    })


@app.route("/api/stats/<issn>", methods=["POST"])
def put_stats(issn):
    norm = normalize_issn(issn)
    if not norm:
        abort(400, description="invalid issn")

    ip = client_ip()
    if not rate_limit_post(ip):
        abort(429, description=f"rate limit exceeded for {ip}")

    raw = request.get_data(cache=False)
    if len(raw) > MAX_AGG_BYTES:
        abort(413, description=f"payload too large ({len(raw)} > {MAX_AGG_BYTES})")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        abort(400, description=f"invalid json: {e}")

    agg         = payload.get("aggregation")
    source_id   = payload.get("source_id") or ""
    source_name = payload.get("source_name") or ""
    paper_meta  = payload.get("paper_meta")        # optional; needed for PPS

    if not isinstance(agg, dict):
        abort(400, description="aggregation must be an object")
    if agg.get("schema_version") != SCHEMA_VERSION:
        abort(400, description=f"schema_version must be {SCHEMA_VERSION}")
    if not isinstance(agg.get("years"), list) or not agg["years"]:
        abort(400, description="aggregation.years must be a non-empty list")
    for section in ("country", "institution", "author", "summary"):
        if section not in agg:
            abort(400, description=f"aggregation.{section} missing")

    claimed_total = agg.get("summary", {}).get("totalWorks")
    if not isinstance(claimed_total, int) or claimed_total < 1:
        abort(400, description="summary.totalWorks must be a positive integer")

    # paper_meta is optional. If present, must be a list and not contain garbage.
    if paper_meta is not None and not isinstance(paper_meta, list):
        abort(400, description="paper_meta must be a list when provided")

    # ── OpenAlex cross-check ─────────────────────────────────────────────────
    oa = lookup_openalex_source(norm)
    if not oa:
        abort(400, description=f"no openalex source found for issn {norm}")

    oa_id    = short_id(oa.get("id", ""))
    oa_name  = oa.get("display_name") or ""
    oa_works = int(oa.get("works_count") or 0)

    # If the client claims a specific source_id, it must match what OpenAlex returns.
    if source_id and short_id(source_id) != oa_id:
        abort(400, description=(
            f"source_id mismatch: client={short_id(source_id)} openalex={oa_id}"
        ))

    if oa_works > 0:
        ratio = claimed_total / oa_works
        if ratio < (1 - WORKS_TOLERANCE) or ratio > (1 + WORKS_TOLERANCE):
            abort(400, description=(
                f"totalWorks {claimed_total} differs >±{int(WORKS_TOLERANCE*100)}% "
                f"from openalex works_count {oa_works}"
            ))

    # ── Compute PPS aggregation (best-effort) ────────────────────────────────
    # Skip silently if either: (a) the client didn't include paper_meta, or
    # (b) no PPS dataset is loaded on the backend yet. The OpenAlex aggregation
    # still gets cached so the UI works; PPS tab will just show "not available".
    pps_agg_blob = None
    pps_version  = None
    pps_updated  = None
    with get_db() as conn:
        pps_meta = get_pps_meta(conn)
        if paper_meta is not None and pps_meta is not None:
            try:
                pps_agg = compute_pps_aggregation(conn, paper_meta, pps_meta["version"])
                pps_agg_blob = json.dumps(pps_agg, separators=(",", ":"), ensure_ascii=False)
                pps_version  = pps_meta["version"]
                pps_updated  = int(time.time())
            except Exception as exc:
                app.logger.exception("PPS aggregation failed for %s: %s", norm, exc)
                # Don't 500 the whole POST — fall through and store the OpenAlex side.

    # ── Persist (insert-or-replace) ──────────────────────────────────────────
    now = int(time.time())
    blob = json.dumps(agg, separators=(",", ":"), ensure_ascii=False)
    with get_db() as conn:
        existing = conn.execute(
            "SELECT created_at FROM stats WHERE issn = ?", (norm,)
        ).fetchone()
        created_at = existing["created_at"] if existing else now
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
            (norm, oa_id, oa_name, claimed_total, SCHEMA_VERSION,
             blob, pps_agg_blob, pps_version, pps_updated,
             created_at, now),
        )
        conn.commit()

    return jsonify({
        "ok":                   True,
        "issn":                 norm,
        "source_id":            oa_id,
        "source_name":          oa_name,
        "openalex_works_count": oa_works,
        "pps_computed":         pps_agg_blob is not None,
        "pps_version_used":     pps_version,
        "pps_updated_at":       pps_updated,
        "created_at":           created_at,
        "updated_at":           now,
    }), 201


# ── Error handlers — return JSON instead of HTML ──────────────────────────────

@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(429)
@app.errorhandler(502)
def json_error(err):
    return jsonify({"error": err.description, "status": err.code}), err.code


# ── Dev-only static fall-through (v0.7.0) ─────────────────────────────────────
# When the sibling `journal-trends` frontend repo sits next to this backend on
# disk, serve its static assets from the same Flask instance so a single
# `python app.py` is enough for end-to-end local browser testing — visit
# http://localhost:5000/journal/<slug>-<issn> and the SPA boots, fetches its
# JS/CSS/favicon from the same host, and renders. In production
# (PythonAnywhere) the frontend dir isn't present so this block is a no-op;
# Netlify proxies `/journal/*` to the API host and serves the rest itself.
#
# Registered LAST so specific routes (/api/*, /journal/*, /sitemap.xml,
# /healthz) take precedence over the catch-all.
_FRONTEND_DIR = HERE.parent / "journal-trends"
if _FRONTEND_DIR.is_dir() and (_FRONTEND_DIR / "src" / "main.js").exists():
    from flask import send_from_directory

    @app.route("/")
    def _dev_index():
        return send_from_directory(_FRONTEND_DIR, "index.html")

    @app.route("/<path:filename>")
    def _dev_static(filename):
        # Belt-and-braces: don't shadow real API routes if precedence ever
        # changes; the API blueprint mounts at /api/* anyway.
        if filename.startswith(("api/", "journal/")):
            abort(404)
        return send_from_directory(_FRONTEND_DIR, filename)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
