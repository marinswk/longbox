# CLAUDE.md — Longbox

## What this app is

Self-hosted comic-collection manager. Single Python container behind
Docker. SQLite + cover image files persisted in `/data`. No multi-user,
no auth, no cloud. Deployed from Git with Docker Compose on a LAN.

## Stack — fixed decisions, don't re-litigate

- **FastAPI** with async-everywhere routes. Lifespan = Alembic migrations
  + idempotent backfills (the ones that ask Wookieepedia in a background
  task after start-up).
- **SQLModel + SQLite (aiosqlite).** One DB file, WAL mode. No
  PostgreSQL. No connection pool — `NullPool` to keep cold-start
  predictable.
- **Alembic** for migrations. Run sequentially on every startup via
  `app.migrations.run_migrations()`. Never expect a manual upgrade.
- **HTMX + Tailwind (CDN).** No Node, no build step. Inline `<script>`
  blocks where useful. No Vue / React / Alpine.
- **httpx** for outbound. Every upstream call goes through
  `app/services/cache.py::get_or_set` so the `MetadataCache` table is
  populated.
- **Pytest** for tests. `respx` for httpx mocking. No selenium.
- **uv** for Python dep management. `pyproject.toml` + `uv.lock`.
- **Docker** multi-stage build: `builder → test → runtime`. The
  `test` target runs the whole suite via `docker run --rm longbox-test`.

## Run the tests

```bash
docker build --target test -t longbox-test .
docker run --rm longbox-test                                  # all
docker run --rm longbox-test pytest -q app/tests/test_pwa.py  # one file
```

Recipes (a migration, a page, a metadata source, looking into the live
database) and a map of the code: `docs/development.md`.

## Out-of-scope features (don't reintroduce!)

These were explicitly dropped. The migrations that removed them stay
for historical accuracy, but **never code them back in**:

- **Wishlist** — dropped in migration `0004`.
- **Loan tracking** — dropped in migration `0003` (Copy.lent_to,
  Copy.lent_on).
- **Pull list** — dropped in migration `0004`.
- **Cost / value / spend KPIs** — explicitly removed earlier.
- **Reading the actual files (CBZ/CBR/PDF)** — Longbox is a catalog,
  not a reader.

The `ROADMAP.md` "Permanently out of scope" section is the source of
truth for this.

## Conventions to follow

- **No `print()` in committed code.** Use logging if you need
  diagnostics. Tests can use `print` while debugging.
- **One commit per logical change.** When the user says "go" /
  "continue", commit only the work in the current phase.
- **Bump `app/version.py`** (`__version__`, semver) on every commit —
  patch for fixes, minor for features, major for breaking changes.
  Shown on `/admin` + `/health`.
- **Prompt-injection guard.** `app/tests/test_no_injection_markers.py`
  scans source for hidden-instruction phrases; a matching
  `.githooks/pre-commit` blocks such commits locally — activate once
  with `git config core.hooksPath .githooks`.
- **Tests are mandatory.** Every new endpoint or behavior gets a test
  file or extends one. Aim for the same density as existing files.
- **Templates use HTMX over JavaScript** whenever a partial swap will
  do. Inline JS only for state machines that can't be expressed as
  HTMX (scanner, filter drawer, bulk-edit selection).
- **The look ("Gallery")**: dark, covers first, yellow only for the main
  button and ticked boxes. Colours: `app/static/theme.js` maps the utility
  classes (`bg-white` = raised surface, `border-black` = hairline); shared
  classes (`.btn`, `.covers`, `.tile`, `.tags`, `.menu`) are in
  `app/static/app.css`. Tailwind's CDN loads after that file and resets plain
  `h1`/`h2`, so write `body h1` or use a class. Link both through
  `static_url()`. Sentence case, no emoji in the interface.
- **CSS lives in `app/static/app.css`** for cross-page concerns; per-template
  `<style>` blocks only when the styles really only apply to one page
  (e.g. library filter sidebar details/summary rotation).
- **Naming**: lowercase snake_case for fields. Display layer
  title-cases where appropriate (fandom, format, canon).
- **No new dependencies without a reason.** The stack is intentionally
  tiny. If you're tempted to add a package, check whether the existing
  primitives (HTMX, vanilla JS, Pillow-free SVG icons, etc.) can do it.

## Known sharp edges

- **The test DB accumulates across test runs.** Tests filter their own
  data by unique ISBN/series-name prefixes (`9799100000001`,
  `"BE Series A"`, etc.). When you add a test, use a unique prefix or
  the test will start failing in CI once the DB grows.
- **`/api/comics` defaults to limit=50.** Tests that find a specific
  comic by isbn must pass `params={"limit": 500}`. There are ~10
  legacy tests that follow this pattern.
- **Route order matters in FastAPI.** `/series/grid` is declared
  BEFORE `/series/{series_id}` in `app/routers/series.py` so the
  static path wins. If you add another `/series/{static-thing}` route,
  put it ahead of the typed-id route.
- **Foreign keys are enforced** (`app/db.py`). Delete comics only through
  `comic_delete.delete_comics` and change a comic's primary series only
  through `series_links.set_primary_series`; a new table that references
  `comic.id` goes into `_OWNED_REFERENCES`.
- **HTMX OOB swaps trip duplicate `id` issues.** The import-resolve
  page caught one of these once (the OOB-progress block was being
  emitted N times per page). Pattern fix: emit OOB blocks ONLY in
  swap responses, never in the initial page render. See the
  `oob_progress` flag in `app/routers/imports.py::_render_row_card`.
- **`cover_url_local` vs `cover_url_remote`.** Local wins for display.
  Always clear `cover_url_local` when changing `cover_url_remote` so
  the new image renders immediately, before the background download
  finishes. Pattern lives in `apply_repick` + `_backfill_metadata`.
- **Show covers through the `thumb` filter** (`{{ cover|thumb }}`, or
  `thumb(160)` / `thumb(800)`): originals are often 2000x3000 scans.
  `/thumbs/...` files are made on first use in `<data_dir>/thumbs`, a cache
  that isn't in the backup. The filter lives in `app/templating.py`; import
  `templates` from there in every router.
- **`match_owned` for many series**: build the library's title index once
  (`_index_titles`) and pass it in, as `compute_progress` does.
- **Format / fandom normalization.** Always lowercase + collapse
  whitespace at write time via `translate_format()` /
  `app.services.fandoms.normalize()`. Title-case at display only.
- **Wookieepedia's `series=` infobox can be multi-value.** Use
  `_first_line()` (in `wookieepedia.py`) when reading
  single-valued fields. The lifespan backfill cleans legacy rows.

## Phones

Every page has to work at 360 px: bottom bar instead of the side menu, bottom
sheets for filters, a fullscreen scanner, installable, last pages offline.
`/duplicates`, `/reading-log` and the CSV wizard's resolve step only have the
general styles.

## When in doubt

- Read `ROADMAP.md` for what may come next.
- Read `docs/development.md` and `docs/architecture.md` for recipes and layout.
- Read `docs/*.md` for per-feature user docs (also useful for
  understanding intent when refactoring).
- Run the tests before pushing. They're fast (~35s full suite).
- Don't add packages without checking with the human first.
