-- journal-trends backend schema
-- v0.2.0: stats table only (one row per cached journal aggregation, keyed by ISSN).
-- v0.3.0: + pps_papers (PPS dataset), + meta (key/value), + 3 nullable PPS columns
--         on stats. Existing v0.2.0 rows remain valid; pps_aggregation just NULL.

CREATE TABLE IF NOT EXISTS stats (
    issn               TEXT    PRIMARY KEY,
    source_id          TEXT,
    source_name        TEXT,
    total_works        INTEGER,
    schema_version     INTEGER NOT NULL,
    aggregation        TEXT    NOT NULL,        -- OpenAlex aggregation JSON
    created_at         INTEGER NOT NULL,        -- unix seconds
    updated_at         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stats_updated_at ON stats(updated_at);

-- v0.3.0 additions on stats. Use ALTER … IF NOT EXISTS-equivalent guards via
-- pragma checks at startup (see app.py); SQLite has no real "ADD COLUMN IF
-- NOT EXISTS" syntax.

-- ── PPS dataset table ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS pps_papers (
    doi        TEXT    PRIMARY KEY,
    detectors  TEXT    NOT NULL                 -- semicolon-separated detector names
);

-- ── Global key/value metadata (pps_version, pps_count, pps_loaded_at,
--    scopus_version, scopus_sources_count, scopus_discontinued_count,
--    scopus_loaded_at) ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT    PRIMARY KEY,
    value      TEXT
);

-- v0.6.0 — Scopus extension list ingestion ───────────────────────────────────
-- One row per Scopus source. ISSN is the canonical (print) ISSN normalised to
-- XXXX-XXXX; EISSN is the electronic ISSN in the same form (may be empty).
-- We allow lookups against either column so a frontend query of either ISSN
-- form resolves the same Scopus row.
CREATE TABLE IF NOT EXISTS scopus_sources (
    issn               TEXT    NOT NULL,            -- '' if only EISSN known
    eissn              TEXT    NOT NULL,            -- '' if only ISSN known
    source_title       TEXT    NOT NULL,
    active             TEXT    NOT NULL,            -- 'Active' | 'Inactive'
    coverage           TEXT    NOT NULL             -- e.g. '1996-2024' or '1990-2001; 2010-2020'
);
CREATE INDEX IF NOT EXISTS idx_scopus_sources_issn  ON scopus_sources(issn)  WHERE issn  != '';
CREATE INDEX IF NOT EXISTS idx_scopus_sources_eissn ON scopus_sources(eissn) WHERE eissn != '';

-- One row per discontinued (or 'Journal change policy') title. Only rows
-- whose `indexation_change = 'Discontinuation'` should drive the orange
-- "Delisted by Scopus" chart marker on the frontend; 'Journal change
-- policy' rows are shown in the info card as a softer note.
CREATE TABLE IF NOT EXISTS scopus_discontinued (
    issn               TEXT    NOT NULL,
    eissn              TEXT    NOT NULL,
    source_title       TEXT    NOT NULL,
    indexation_change  TEXT    NOT NULL,            -- 'Discontinuation' | 'Journal change policy'
    year               INTEGER                      -- nullable; some old rows lack a year
);
CREATE INDEX IF NOT EXISTS idx_scopus_disc_issn  ON scopus_discontinued(issn)  WHERE issn  != '';
CREATE INDEX IF NOT EXISTS idx_scopus_disc_eissn ON scopus_discontinued(eissn) WHERE eissn != '';
