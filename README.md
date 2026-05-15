# journal-trends-backend

Tiny Flask service that caches per-journal publication-trend aggregations
produced by the [`journal-trends`](https://github.com/) frontend. One row per
ISSN; reads are public, writes are validated against OpenAlex so the cache can
never diverge much from reality.

## API

```
GET  /api/stats/<issn>     200 { issn, source_id, source_name, total_works,
                                  schema_version, created_at, updated_at,
                                  aggregation,
                                  pps_aggregation,         (v0.3+, may be null)
                                  pps_version_used,         "
                                  pps_updated_at,           "
                                  pps_dataset: { version, count, loaded_at } }
                           404 if not cached
POST /api/stats/<issn>     201 on store, 400/413/429 on rejection
                           body: { source_id, source_name, aggregation,
                                   paper_meta? }       (v0.3+: paper_meta is
                                                        an array of
                                                        {doi, year, countries[],
                                                         institutions:[{country,
                                                         name}]} — used to
                                                        compute pps_aggregation
                                                        in-line, never persisted)
GET  /api/stats            200 list of cached ISSNs (debug)
GET  /api/pps/version      200 { version, count, loaded_at }   (v0.3+)
                           404 if no PPS dataset loaded
GET  /healthz              200 'ok'
```

**Write validation** — every `POST /api/stats/<issn>` is gated by:
- ISSN format check
- JSON parse + shape check (`aggregation.{years, country, institution, author,
  summary}`)
- `schema_version` match (currently `1`)
- Body size ≤ 512 KB
- Per-IP rate limit (30 POSTs/hour)
- **OpenAlex cross-check**: the backend hits
  `https://api.openalex.org/sources?filter=issn:<issn>` and rejects if
  `summary.totalWorks` differs from `works_count` by more than ±10%.

If your `source_id` is provided, it must equal the OpenAlex source the ISSN
resolves to.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
# serves on http://localhost:5000
```

The frontend auto-detects `localhost` and points to `http://localhost:5000`
during dev. In production it uses `https://ach4l.pythonanywhere.com`.

## Deploy to PythonAnywhere (free tier)

1. **Sign in** at [www.pythonanywhere.com](https://www.pythonanywhere.com).
2. Open a **Bash console** and clone or upload the repo:
   ```bash
   cd ~
   git clone https://github.com/<you>/journal-trends-backend.git
   # or unzip the folder you uploaded
   cd journal-trends-backend
   pip install --user -r requirements.txt
   ```
3. **Web tab** → *Add a new web app* → *Manual configuration* → choose your
   Python version (3.10+).
4. In the **Code** section, set:
   - **Source code**: `/home/<you>/journal-trends-backend`
   - **Working directory**: `/home/<you>/journal-trends-backend`
5. Edit the **WSGI configuration file** that PA generated. Replace its
   contents with:
   ```python
   import sys
   path = '/home/<you>/journal-trends-backend'
   if path not in sys.path:
       sys.path.insert(0, path)
   from app import app as application
   ```
6. **Whitelist check** — the free tier only allows outbound HTTP to a
   whitelisted set of hosts. `api.openalex.org` is normally on it; if a POST
   returns *"openalex lookup failed"*, request that host be added on
   [www.pythonanywhere.com/whitelist](https://www.pythonanywhere.com/whitelist/).
7. Click **Reload** on the Web tab. Hit `https://<you>.pythonanywhere.com/healthz`
   — should return `ok`.

The SQLite file `cache.db` is created on first request next to `app.py`.

## Loading / refreshing the PPS dataset (v0.3+)

The PPS table (`pps_papers`) is loaded from a **slim, gzipped CSV** produced
locally with `scripts/slim_pps.py`:

```powershell
# Locally — turn the full PPS export (~190 MB) into a slim, gzipped CSV (~10 MB)
python scripts/slim_pps.py path/to/all_problematic_papers_YYYY-MM-DD.csv
# -> writes all_problematic_papers_YYYY-MM-DD.slim.csv.gz next to it
```

Upload that .gz to PythonAnywhere via the Files tab (well under the 100 MB
upload cap), then in a Bash console:

```bash
cd ~/journal-trends-backend
python scripts/load_pps.py all_problematic_papers_YYYY-MM-DD.slim.csv.gz
```

`load_pps.py` truncates and re-bulk-loads `pps_papers` (≈25 s for 1.2 M rows),
and updates `meta` with `pps_version`, `pps_count`, `pps_loaded_at`. The date
in the filename becomes the dataset version visible in the frontend status line.

> **PPS snapshots are immutable by design.** Each cached entry's
> `pps_aggregation` is computed once, at insert time, against whatever PPS
> dataset was loaded then — and is never recomputed afterwards. Refreshing
> the PPS dataset only affects entries created *after* the refresh.
> The frontend status line shows both the snapshot version of the entry and
> the latest dataset on the backend, side by side, as neutral facts.
> If you want the very latest PPS view of a journal, click *Change* in the
> top banner and re-Lookup — that triggers a fresh fetch and a new snapshot.

## Resetting the cache

```bash
rm cache.db
# next request recreates the schema
```

## Versioning

Semantic versioning, starting at `0.2.0`. See [CHANGELOG.md](./CHANGELOG.md).

## Schema versioning

`SCHEMA_VERSION` in `app.py` must match `SCHEMA_VERSION` in the frontend
aggregator. Bumping it invalidates the cache without deleting it — rows with
older versions become invisible to `GET` and are overwritten on the next `POST`.
