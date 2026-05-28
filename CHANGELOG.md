# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.11.0] — 2026-05-28

### Added
- **Author-affiliation country recovery in the seeder.** Mirror of the
  frontend's v0.19 `src/aggregate/author-fallback.js`:
  - New `fetch_authors_by_ids(ids)` — batched `/authors?filter=openalex:A1|A2|…`
    (50 IDs per request), sharing the polite-pool token bucket + 429/5xx
    retry behaviour as every other call in `seed_delisted.py`.
  - New `collect_fallback_candidate_author_ids(works)` — bare author
    IDs for papers that have authors but no institution attribution.
  - New `apply_author_fallback(agg, works, authors_data)` — walks each
    author's `affiliations[]` and credits the paper to any institution
    whose `years[]` covers the paper's `publication_year`. Mutates
    `agg.country` in place to add `dataInferred`, `topCountriesInferred`,
    and `totalsInferred` alongside the existing raw `data` /
    `topCountries`.
  - Wired into `seed_one()` between `aggregate(works)` and the PPS
    aggregation step. Best-effort: if the author batch fails the
    original aggregation is unchanged and the run continues.
- **`templates/journal.html` re-synced** with frontend v0.19.0 — picks
  up the new "Infer Unknown" checkbox, the mobile-nav fixes, the
  Feedback + GitHub sibling blocks, the License lines, and the FAQ
  Achal-Agrawal LinkedIn anchor.

### Schema
- `aggregation.country` gains three additive fields:
  - `dataInferred:        { code: { year: fractional_count } }`
  - `topCountriesInferred: [...string]  (sorted; ends with Other/Unknown)`
  - `totalsInferred:      { code: lifetime_fractional }`

  Schema version stays at **1** — these are pure additions, no breaking
  changes. Aggregations cached before v0.11 keep working; the frontend's
  "Infer Unknown" checkbox is hidden when these fields are missing.

## [0.10.1] — 2026-05-27

### Changed
- **`templates/journal.html` re-synced** with frontend v0.18.1 — picks
  up the new search-input placeholder example (Cell, 0092-8674 — Nature
  had a ~59 % Unknown bucket which framed the tool poorly as a first
  impression). No backend logic change.

## [0.10.0] — 2026-05-27

### Added
- **Python aggregator captures `work.type` + content-mix.** `WORK_FIELDS`
  in `scripts/seed_delisted.py` now includes `type`. For each work the
  aggregator increments a `content_mix` bucket (lifetime totals) and a
  `content_mix_by_year` map (per-year per-type counts). Both surface
  under `summary.contentMix` / `summary.contentMixByYear` in the
  aggregation blob — consumed by the v0.18.0 frontend's stacked
  content-mix trends chart on the Country tab.
- **Re-synced `templates/journal.html`** with the v0.18.0 frontend —
  picks up the new Blog nav link, updated FAQ entries (Claude Code
  mention, rewritten shareable-link answer), and removal of the
  standalone content-mix card. The SEO-prerendered pages served from
  `GET /journal/<slug>-<issn>` now reflect the latest frontend content.
- **LICENSE** file (MIT) for the public-release push.
- **Polished README** for public visibility.

### Fixed
- **`scripts/backfill_aggregations.py` now commits + WAL-checkpoints
  every 25 rows** (was: single commit at end of full pass). Without
  batching, the WAL file grew past PA's 512 MB free-tier disk limit
  on hosts with ~800+ cached journals, throwing
  `OperationalError: disk I/O error` mid-pass. This was previously
  shipped as an inline heredoc workaround during the live debugging
  session; this commits the same fix to the repo script for future
  re-runs / monthly maintenance.

### Notes
- `app.py` is unchanged. cache.db is NOT modified by the deploy.
- Paired with frontend v0.18.0 (the content-mix trends chart that
  consumes the new `contentMixByYear` field).

## [0.9.1] — 2026-05-25

### Added
- **`scripts/backfill_aggregations.py`** — retrofits the country
  'Unknown' bucket AND institution 'Other' bucket onto every cached
  journal's `stats.aggregation` blob, in a single pass over cache.db.
  Idempotent — journals that already have the buckets are skipped.
  Dry-run by default; `--apply` to commit; `--country-only` to skip
  the institution retrofit if the approximation makes you uneasy.

  **Country 'Unknown' retrofit is EXACT** — derived from the identity
  `papersPerYear[year] - sum(country.data[*][year]) = papers with no
  attribution in that year`. Each paper with any country attribution
  contributes exactly 1.0 to the fractional sum, so the residual is
  the no-attribution count.

  **Institution 'Other' retrofit is APPROXIMATE** — derived from
  `papersPerYear[country][year] - sum(top_insts.data[year])` clamped
  to ≥ 0. Exact for single-country papers; undercounts Other on
  journals dominated by multi-country collaborations (the per-paper
  data needed for exact recovery was discarded at aggregation time).
  Recovering institution Other exactly requires re-scraping from
  OpenAlex (see `seed_delisted.py` pattern).

  Cheap — runs in seconds on the full cache (no OpenAlex calls).
  Disk-safe — only modifies in-place; no temporary tables.

### Notes
- After applying, run `python3 -c "import sqlite3; sqlite3.connect(
  'cache.db').execute('PRAGMA wal_checkpoint(TRUNCATE)')"` to fold
  the WAL back into the main DB file (the bulk UPDATEs can leave a
  ~50-100 MB WAL temporarily).

## [0.9.0] — 2026-05-25

### Changed
- **`scripts/slim_pps.py` now drops rows where `Status == 'Genuine'`**
  at slim time. PPS papers re-reviewed by human curators and marked as
  legitimate no longer count toward any journal's flag-rate metrics.
  Falls back gracefully if the source CSV lacks a Status column (logs a
  warning and keeps all rows).
- **`scripts/seed_delisted.py` Python aggregator** pushes papers with
  NO institution / country attribution into a synthetic **'Unknown'**
  bucket (vs silently dropping them from the country stack). 'Unknown'
  is excluded from the works-count sort so it always lands at the end
  of the stack regardless of size, alongside 'Other'. The country
  stack now sums to total works for every journal.

### Notes
- **`app.py` is unchanged** in this release. Cache.db is NOT modified
  by the deploy itself — only by the optional follow-on action below.
- **To apply the PPS Genuine filter to the live deployment** (optional
  follow-on):
    1. Re-run `slim_pps.py` *locally* against your PPS source CSV
       (don't burn PA CPU on a 190 MB read).
    2. Upload the new `*.slim.csv.gz` to PA's `~/journal-trends-backend/
       data/` via the Files tab.
    3. On PA Bash: `python3 scripts/load_pps.py` — this replaces the
       `pps_papers` table content. Existing journal `pps_aggregation`
       snapshots stay as-is by design; only newly-cached journals get
       the Genuine-filtered counts immediately.
- **The 'Unknown' country bucket** only appears on aggregations
  computed with v0.9.0+ logic. Existing cached journals continue to
  show the silent-drop behaviour until they're re-scraped.
- Paired with frontend v0.17.0 (Unknown bucket rendering + footnote
  link to the new blog post + sample placeholder typing animation).

## [0.8.1] — 2026-05-25

### Changed
- **`FRONTEND_BASE_URL` switched from `https://journaltrends.netlify.app`
  to `https://journaltrends.com`**. This single constant drives:
    - `/sitemap.xml` — emits `journaltrends.com/journal/<slug>-<issn>`
      URLs instead of the old netlify.app form
    - `render_journal_html()` — `<link rel="canonical">`, `og:url`,
      `og:image`, `twitter:image` substitutions all point at the new
      domain (so crawlers + social-card scrapers see one canonical URL)
- **OG-thumbnail footer text** in `render_country_thumbnail()` shows
  `journaltrends.com` instead of `journaltrends.netlify.app`.
- **`templates/journal.html` re-synced** with the frontend v0.16.1
  index.html (which also has the URL updates baked into the static
  head section).

### Notes
- No DB schema change. No data migration. cache.db untouched.
- Paired with frontend v0.16.1 (Netlify `.netlify.app` -> `.com`
  redirect rule + hardcoded-URL sweep).

## [0.8.0] — 2026-05-25

### Added
- **Per-journal OG / Twitter share thumbnails.** New route
  `GET /journal/<slug>-<issn>.png` renders a 1200×630 PNG with:
    - Journal Trends brand wordmark (split blue/amber)
    - Journal name + ISSN + works-count meta line
    - The country **stacked-bar chart in absolute mode** (top 8
      countries by total + "Other"), rendered from the cached
      aggregation. Y-axis ticks (0 / mid / max), x-axis year labels
      (start / mid / end), legend on the right.
    - Footer: site URL + "Choose journals wisely." tagline
  Pure PIL — no matplotlib, no fonts beyond system Segoe UI / DejaVu.
  ~40 KB per image, ~80–250 ms render time. Cached aggressively
  (`public, max-age=3600, s-maxage=3600, must-revalidate`).
- **`render_journal_html()` now sets per-journal `og:image`,
  `og:image:alt`, and `twitter:image`** pointing at the new PNG URL,
  so LinkedIn / X / Slack / WhatsApp / Discord previews show the
  actual chart instead of the generic site card.
- **Canonical-slug enforcement extended to PNG URLs**: hitting the
  PNG with a wrong slug 301s to the canonical
  `/journal/<correct-slug>-<issn>.png`.
- `Pillow>=10.0` added to `requirements.txt`.
- **`scripts/build_journal_index.py`** — walks OpenAlex `/sources`
  (cursor-paginated, polite-pool rate-limited) with a configurable
  `--min-works` threshold (default 100), dedupes on `issn_l`, sorts
  by works_count desc, and writes
  `journal-trends/data/journal_index.json` — a compact
  `[name, issn, publisher]`-tuple array that the frontend's
  type-ahead autocomplete loads lazily on first input focus.
  Re-run monthly (or whenever OpenAlex coverage changes) and commit
  the result.

### Notes
- **Paired with frontend v0.16.0** — autocomplete UI + bundled
  `journal_index.json`. Re-syncing `templates/journal.html` is
  unnecessary because the og:image substitution happens server-side at
  HTML render time, not in the static template.
- Bots-vs-humans behaviour: the same `.png` URL serves both LinkedIn's
  bot (which reads the og:image tag and fetches it) and the user's
  browser (which loads the SPA from the HTML page). Single source of
  truth.
- Edge cache means a single journal's thumbnail is generated at most
  once per hour even under heavy share traffic.

## [0.7.1] — 2026-05-24

### Fixed
- **Re-synced `templates/journal.html` from the v0.15.2 frontend**
  which fixes the three relative asset paths
  (`src/style/theme.css`, `src/style/main.css`, `src/main.js`) to
  absolute form. With the old template, every `/journal/<slug>-<issn>`
  response told the browser to fetch
  `<host>/journal/<slug>-<issn>/src/style/main.css` (404 — Netlify
  doesn't have that path), so the prerendered pages rendered without
  CSS or JS.

### Notes
- `app.py` unchanged — only the cached template changed. After
  redeploy the in-memory template cache reloads on first request.
- Paired with frontend v0.15.2 (the source of truth for the template).

## [0.7.0] — 2026-05-23

### Added
- **`GET /journal/<slug>-<issn>` — SEO-optimised per-journal HTML.**
  Renders the frontend's `index.html` with surgical head substitutions
  (title, meta description, canonical, OG + Twitter cards) plus the
  visible `<h1>` overwritten to the journal name, so crawlers + AI
  agents see journal-specific content without rendering any JS. Same
  SPA hydrates on top for human visitors. Cache: `public, max-age=300,
  s-maxage=300`.
- **Per-journal `Periodical` + `Dataset` JSON-LD** injected before
  `</head>` on every prerendered page — distinct from the home-page
  `WebApplication` schema. The Dataset block carries keywords like
  "publication trends", "country publication trends", "compare
  journals" to broaden long-tail query reach.
- **Canonical slug enforcement.** Hitting `/journal/<wrong-slug>-<issn>`
  or `/journal/<bare-issn>` (no slug) 301-redirects to the canonical
  `<correct-slug>-<issn>` URL — exactly one indexable URL per journal,
  no duplicate-content split.
- **`slugify(name)`** helper (`unicodedata` NFKD fold + lowercase +
  non-alnum-to-hyphen + word-boundary cap at 80 chars). Mirrored by
  a JS twin in the frontend's `url-state.js` so the URLs the frontend
  emits match what the backend treats as canonical.
- **`templates/journal.html`** — committed copy of the frontend's
  `index.html` that the new route surgically rewrites.
- **`scripts/sync_frontend_template.py`** — copies
  `../journal-trends/index.html` to `templates/journal.html`. Run
  this whenever the frontend's index.html changes meaningfully
  (new chart canvas, restructured head, etc.) and commit the result.
- **Dev-only static fall-through.** When the sibling `journal-trends`
  frontend repo sits next to this backend on disk, Flask also serves
  its static assets (`/`, `/src/*`, `/favicon.svg`, `/og-image.png`,
  …) so a single `python app.py` runs the full stack locally — no
  separate `http.server` needed. Silent no-op in production where
  the frontend dir isn't present.

### Changed
- **`/sitemap.xml` emits pretty URLs** —
  `https://journaltrends.netlify.app/journal/<slug>-<issn>` for
  every cached journal (was `/?issn=<issn>`). The home `/` URL stays
  as the top-priority entry. Old `?issn=` URLs still work but are no
  longer advertised to crawlers.

### Notes
- **Paired with frontend v0.15.0** (path-based ISSN reading, pretty-
  URL writing via `replaceState`, Netlify `/journal/*` proxy rewrite).
- **cache.db schema unchanged.** No data migration needed.
- **No new runtime deps.** Template lives on disk; `unicodedata` is
  stdlib.

## [0.6.1] — 2026-05-23

### Fixed
- **`/api/stats/<issn>` no longer 500s when the `scopus_*` tables are
  missing.** `lookup_scopus()` and `get_scopus_meta()` now catch
  `sqlite3.OperationalError` and degrade gracefully — the response
  simply omits the Scopus data (`scopus: {source: null, discontinued:
  null}`, `scopus_dataset: null`) and the frontend just hides the
  Scopus card and the delisted marker. Previously, restoring a pre-
  v0.6.0 `cache.db` from backup left the new tables absent and
  500'd every individual journal lookup until the schema was
  re-applied. Now the endpoint stays up regardless of Scopus-table
  state.
- **`scripts/load_scopus.py` actually commits its INSERTs.** The
  v0.6.0 loader used a generator-backed `executemany` and reported
  `cur.rowcount` to the meta keys. On the PythonAnywhere
  Python 3.10 + libsqlite combination this set the meta numbers
  correctly but left the tables empty after the loader exited.
  Rewritten to materialise the row list, execute, commit, then
  `SELECT COUNT(*)` to verify the data actually landed — aborts
  loudly if parsed-vs-stored counts disagree.
- Loader also snapshots `stats` + `pps_papers` row counts before and
  after the run; aborts if either shifts. Hardens against future
  refactors that might accidentally `DROP`/`DELETE` from a
  not-meant-to-touch table.

### Notes
- No schema change. `cache.db` survives the upgrade untouched —
  drop in the new `app.py` + `scripts/load_scopus.py`, reload Flask,
  done.
- Frontend (v0.14.0) is unchanged.

## [0.6.0] — 2026-05-23

### Added
- **Scopus extension-list ingestion.** Two new tables track the monthly
  Elsevier list:
  - `scopus_sources(issn, eissn, source_title, active, coverage)`
    with partial indices on `issn` and `eissn` (one per column, skipping
    empty strings).
  - `scopus_discontinued(issn, eissn, source_title, indexation_change, year)`
    with the same index pair.
  - New `meta` keys: `scopus_version`, `scopus_sources_count`,
    `scopus_discontinued_count`, `scopus_loaded_at`.
- **`scripts/build_scopus.py`** — strips the monthly
  `ext_list_<Mon>_<Year>.xlsx` (Scopus Sources + Discontinued Titles
  sheets) into two compact gzipped CSVs under `data/`. ISSNs are
  normalised to canonical `XXXX-XXXX` form; literal `"None"` strings
  treated as empty; rows lacking *both* ISSN and EISSN are skipped.
- **`scripts/load_scopus.py`** — bulk-loads the gzipped CSVs into the
  two tables (atomic replace) and writes the meta keys.
- **`/api/stats/<issn>` GET now joins Scopus data** into the response
  as a new `scopus: { source, discontinued }` block (each may be
  `null`). Match rule: queried ISSN tried against both `issn` and
  `eissn` columns in each table. Optional `?also=<csv>` query param
  lets the frontend pass extra ISSNs (e.g. OpenAlex's `issn_l` and
  alternates) so a print/electronic mismatch still resolves the
  right Scopus row.
- Response also includes a `scopus_dataset` field (analogous to
  `pps_dataset`) carrying the loaded snapshot version + counts so the
  UI can show data provenance.

### Notes
- **Live-lookup design** — no per-journal backfill needed for the
  ~155 already-cached entries; the Scopus tables sit independent of
  `stats` and the join runs on every GET. New monthly snapshots are
  applied by re-running `build_scopus.py` + `load_scopus.py`.
- The frontend uses `indexation_change == 'Discontinuation'` (not
  `'Journal change policy'`) to decide whether to draw the orange
  "Delisted by Scopus" marker on its chart axes — both row types are
  exposed via the API; the marker decision is a presentation concern.
- Paired with frontend v0.14.0.

## [0.5.1] — 2026-05-15

### Changed
- `FRONTEND_BASE_URL` updated from `boisterous-naiad-3e4962.netlify.app`
  to **`journaltrends.netlify.app`** so `/sitemap.xml` emits deep-links
  on the new domain. Paired with frontend v0.5.1.

## [0.5.0] — 2026-05-15

### Added
- **`GET /sitemap.xml`** — XML sitemap that lists every cached journal
  as a deep-linkable `<frontend>/?issn=<issn>` URL with `lastmod`
  derived from the row's `updated_at`. Crawlers (and AI agents that
  pick up the `Sitemap:` directive in the frontend's `robots.txt`) land
  here and discover all cached journals.
  Configured against `FRONTEND_BASE_URL` constant in `app.py`.

### Notes
- Paired release with frontend v0.5.0 (logo, top nav, About, intro,
  SEO meta, `robots.txt`, `llms.txt`, `og-image.png`).

## [0.4.0] — 2026-05-15

### Changed
- **Documented as the permanent design**: PPS snapshots are immutable.
  Each cached entry's `pps_aggregation` is computed once, at insert time,
  against whatever PPS dataset was loaded then — and is never recomputed.
  Refreshing the PPS dataset (re-running `scripts/load_pps.py`) only
  affects entries created *after* the refresh. The earlier "auto re-compute
  is on the roadmap for v0.4" note has been removed from the README.
- No code changes in the backend for this release; v0.4.0 is a paired
  release with the frontend's UI/UX work (random email, shareable URLs,
  tour, attribution footer).

## [0.3.0] — 2026-05-14

### Added
- **PPS dataset table** `pps_papers (doi PRIMARY KEY, detectors)` and
  global key/value `meta` table (`pps_version`, `pps_count`, `pps_loaded_at`).
- **`scripts/slim_pps.py`** — turns the full PPS export (~190 MB CSV) into a
  slim, gzipped CSV (`doi`, `detectors`) ready for PythonAnywhere upload
  (~10 MB).
- **`scripts/load_pps.py`** — bulk-loads a slim CSV into `pps_papers` in one
  transaction, sets `meta.pps_version` from the filename's date.
- **`compute_pps_aggregation()`** — joins per-paper DOIs in the POST body
  against `pps_papers`, rolls up four shapes (`byYear`, `detector`,
  `country`, `institution`) the frontend renders.
- **`GET /api/pps/version`** — returns current dataset version, count, and
  `loaded_at` timestamp.
- POST handler now accepts optional `paper_meta`. When present and a PPS
  dataset is loaded, the backend computes `pps_aggregation` in-line and
  stores it on the same row. `paper_meta` is never persisted.
- GET response now includes `pps_aggregation`, `pps_version_used`,
  `pps_updated_at`, and the current `pps_dataset` metadata.

### Changed
- POST body cap raised from **512 KB → 80 MB** to accommodate AIP-sized
  `paper_meta` payloads (~42 MB raw JSON).
- Schema migration runs at startup via PRAGMA-checked `ALTER TABLE` so v0.2.0
  rows survive intact; their `pps_aggregation` columns just stay NULL until
  re-fetched.

### Notes
- Companion release with `journal-trends` (frontend) v0.3.0.
- Stale-version handling (re-compute when `pps_version_used` differs from the
  current dataset) is intentionally deferred to a later version.

## [0.2.0] — 2026-05-11

### Added
- Initial Flask backend that caches per-journal aggregations submitted by the
  `journal-trends` frontend.
- Endpoints:
  - `GET  /api/stats/<issn>` — return cached aggregation or 404.
  - `POST /api/stats/<issn>` — store an aggregation after validating shape,
    size (≤512 KB), schema version, and cross-checking `summary.totalWorks`
    against OpenAlex `works_count` (±10% tolerance).
  - `GET  /api/stats`        — list cached entries (debug / admin).
  - `GET  /healthz`          — liveness probe.
- SQLite storage (one row per ISSN, WAL mode).
- Per-IP rate limit on POST (30/hour).
- CORS open for `/api/*` (frontend is on Netlify).
- JSON error handlers (no HTML responses).
- README with PythonAnywhere deploy walkthrough.

### Notes
- This is `journal-trends` ecosystem v0.2.0 — paired with the frontend
  changes in `journal-trends` v0.2.0 (backend-first lookup; POST after
  successful "all years" aggregation).
