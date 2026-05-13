-- journal-trends backend schema (v0.2.0)
-- Single table: one row per cached journal aggregation, keyed by ISSN.

CREATE TABLE IF NOT EXISTS stats (
    issn            TEXT    PRIMARY KEY,
    source_id       TEXT,
    source_name     TEXT,
    total_works     INTEGER,
    schema_version  INTEGER NOT NULL,
    aggregation     TEXT    NOT NULL,       -- JSON blob
    created_at      INTEGER NOT NULL,       -- unix seconds
    updated_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stats_updated_at ON stats(updated_at);
