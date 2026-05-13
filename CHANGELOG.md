# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
