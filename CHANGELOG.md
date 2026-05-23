# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
