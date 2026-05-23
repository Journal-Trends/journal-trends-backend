"""
Copy the frontend's `index.html` into `templates/journal.html` so the
backend can serve a SEO-optimised per-journal version of the same page.

The backend's `GET /journal/<slug>-<issn>` route renders this template
with surgical head substitutions (title, meta description, OG/Twitter
cards, canonical, JSON-LD) plus a journal-name `<h1>` — bots get a
crawler-readable page, humans get the same SPA they're used to.

The template MUST be kept in sync with the frontend's index.html. Run
this script every time the frontend's index.html changes meaningfully
(new chart canvases, restructured layout, new <head> tags), then commit
the result so the deployed backend can serve it.

Run
---
    python scripts/sync_frontend_template.py
"""

import shutil
from pathlib import Path

BACKEND_REPO  = Path(__file__).resolve().parent.parent
FRONTEND_REPO = BACKEND_REPO.parent / "journal-trends"
SRC = FRONTEND_REPO / "index.html"
DST = BACKEND_REPO / "templates" / "journal.html"

if not SRC.exists():
    raise SystemExit(
        f"can't find frontend index.html at {SRC}\n"
        f"(expected sibling layout: {BACKEND_REPO.parent}/journal-trends/index.html)"
    )

DST.parent.mkdir(parents=True, exist_ok=True)
shutil.copy2(SRC, DST)
size = DST.stat().st_size
print(f"copied {SRC.name}  ({size:,} bytes)")
print(f"   -> {DST}")
print("commit + redeploy the backend so the new template is live")
