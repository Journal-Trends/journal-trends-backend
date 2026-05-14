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

-- ── Global key/value metadata (pps_version, pps_count, pps_loaded_at, …) ────
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT    PRIMARY KEY,
    value      TEXT
);
