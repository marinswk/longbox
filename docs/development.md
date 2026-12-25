# Working on the code

Recipes and a short map. The full layout is in [architecture.md](architecture.md), the rules are in
[`../CLAUDE.md`](../CLAUDE.md).

## How to do common things

### Run the suite (locally, no host Python)

```bash
docker build --target test -t longbox-test .
docker run --rm longbox-test
```

A single test file:

```bash
docker run --rm longbox-test pytest -q app/tests/test_pwa.py
```

### Restart the live container with the latest code

```bash
docker compose up -d --build
```

Healthcheck: `curl http://localhost:8080/health` (returns `{"status":"ok"}`).

### Inspect the live DB

```bash
docker exec longbox python -c "
import asyncio
from sqlmodel import select
from app.db import SessionLocal
from app.models import Series  # or whatever
async def main():
    async with SessionLocal() as s:
        rows = (await s.exec(select(Series).limit(10))).all()
        for r in rows:
            print(r)
asyncio.run(main())
"
```

### Add a migration

1. Add the table/column to `app/models.py`
2. New file under `alembic/versions/` numbered sequentially (`0008_...`)
3. Migration auto-runs on next startup via lifespan
4. If the change is "backfill existing rows", add a small async
   function to `app/services/fandoms.py` (yes the module name is a
   historical artifact; it's where every backfill lives) and call it
   from the lifespan list in `app/main.py`. Make it idempotent.

### Add a new top-level page

1. New router file in `app/routers/foo.py`
2. Import + `app.include_router(foo.router)` in `app/main.py`
3. New template `app/templates/foo.html` extending `_base.html`
4. Add it to `main_nav` or `more_nav` in `_base.html` (feeds both menus)
5. Test file `app/tests/test_foo.py`

### Add a new metadata source

1. New module `app/services/yoursource.py` exposing `is_configured()`,
   `search_isbn(isbn)`, `search_upc(upc)`, `get_issue(id)`,
   `search_text(query, sources=None)` as needed.
2. Add to the parallel fan-out in `app/services/aggregator.py`:
   - `lookup_full(identifier, sources=None)` — ISBN/UPC/issue-id
     exact-match branch
   - `search_text(query, sources=None)` — free-text branch
   - Add the source key to `_SOURCE_PRIORITY` for ranking
3. Add to `app/services/import_sources.py::build_source_tiles` so the
   CSV wizard offers it as a checkbox tile.
4. Update `app/services/repick.py` if the source has special
   refresh/repick behavior (most don't).

## File-by-file what-lives-where

Quick map of where the meat is. See [architecture.md](architecture.md) for the
full layout.

- **`app/main.py`** — `create_app()` factory + `lifespan` with the
  full backfill chain. Don't add long-running tasks inline; anything that
  calls upstream goes in `_network_backfills` (background).
- **`app/routers/`** — one file per URL family. Routes named like
  `{action}_{noun}` (`comic_repick_apply`, `import_row_search`).
- **`app/services/aggregator.py`** — the multi-source dispatcher.
  Critical for understanding how lookups work.
- **`app/services/repick.py::apply_repick`** — the canonical "swap a
  comic's source + force-overwrite metadata + reassign series" flow.
  Both `/repick/apply` and `/refresh` go through this so they can't
  drift.
- **`app/services/fandoms.py`** — every lifespan backfill lives here
  (the name is historical; it predates the fandom-on-Comic migration).
- **`app/services/csv_import.py`** — CSV parser, autosuggest matcher,
  `translate_format()` (used everywhere, not just import).
- **`app/services/wipe.py`** — factory reset. Truncate order matters
  (FK constraints).
- **`app/templates/_base.html`** — page frame: side menu, phone bar, "More"
  menu, search dialog, install help. Lists share the macros in `_lists.html`.
- **`app/services/series_shelf.py`** — the series page's order of books, its
  "missing" slots and labels such as "33–43 and Annual 3".
