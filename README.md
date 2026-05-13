# journal-trends-backend

Tiny Flask service that caches per-journal publication-trend aggregations
produced by the [`journal-trends`](https://github.com/) frontend. One row per
ISSN; reads are public, writes are validated against OpenAlex so the cache can
never diverge much from reality.

## API

```
GET  /api/stats/<issn>     200 { issn, source_id, source_name, total_works,
                                  schema_version, created_at, updated_at,
                                  aggregation }
                           404 if not cached
POST /api/stats/<issn>     201 on store, 400/413/429 on rejection
GET  /api/stats            200 list of cached ISSNs (debug)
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
