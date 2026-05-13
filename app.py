"""
journal-trends backend — Flask app that caches per-journal aggregations.

Endpoints
---------
  GET  /api/stats/<issn>            -> 200 cached aggregation | 404
  POST /api/stats/<issn>            -> 201 (stores aggregation after verification)
  GET  /api/stats                   -> 200 list of cached entries (debug)
  GET  /healthz                     -> 200 'ok'

Write path
----------
POST bodies are validated for shape, size, and (most importantly) cross-checked
against OpenAlex `/sources?filter=issn:<issn>` so we never cache fabricated
data. The submitted `totalWorks` must be within ±10% of OpenAlex's reported
`works_count` for that source.

Storage
-------
SQLite (single file `cache.db` next to this script). One row per ISSN.

Run locally
-----------
    pip install -r requirements.txt
    python app.py            # serves on :5000 with debug

Deploy notes are in README.md.
"""

import json
import re
import sqlite3
import time
from pathlib import Path

import requests
from flask import Flask, abort, jsonify, request
from flask_cors import CORS

# ── Config ────────────────────────────────────────────────────────────────────

HERE                = Path(__file__).parent
DB_PATH             = HERE / "cache.db"
SCHEMA_PATH         = HERE / "schema.sql"

SCHEMA_VERSION      = 1               # bump when frontend aggregation shape changes
MAX_AGG_BYTES       = 512 * 1024      # 512 KB cap on POST body
WORKS_TOLERANCE     = 0.10            # accept if claimed total within ±10% of OpenAlex
POST_PER_HOUR_PER_IP = 30             # naive per-IP rate limit for POST
OPENALEX_TIMEOUT    = 12              # seconds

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
    with get_db() as conn:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


init_db()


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
    return jsonify({
        "issn":           row["issn"],
        "source_id":      row["source_id"],
        "source_name":    row["source_name"],
        "total_works":    row["total_works"],
        "schema_version": row["schema_version"],
        "created_at":     row["created_at"],
        "updated_at":     row["updated_at"],
        "aggregation":    json.loads(row["aggregation"]),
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
                  aggregation, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(issn) DO UPDATE SET
                 source_id      = excluded.source_id,
                 source_name    = excluded.source_name,
                 total_works    = excluded.total_works,
                 schema_version = excluded.schema_version,
                 aggregation    = excluded.aggregation,
                 updated_at     = excluded.updated_at""",
            (norm, oa_id, oa_name, claimed_total, SCHEMA_VERSION,
             blob, created_at, now),
        )
        conn.commit()

    return jsonify({
        "ok": True,
        "issn": norm,
        "source_id": oa_id,
        "source_name": oa_name,
        "openalex_works_count": oa_works,
        "created_at": created_at,
        "updated_at": now,
    }), 201


# ── Error handlers — return JSON instead of HTML ──────────────────────────────

@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(429)
@app.errorhandler(502)
def json_error(err):
    return jsonify({"error": err.description, "status": err.code}), err.code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
