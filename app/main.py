import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import settings
from app.middleware import OriginCheckMiddleware
from app.migrations import run_migrations
from app.routers import (
    add, admin, cleanup, comic_series, comics, containment, detail,
    duplicates, home, imports, library, lookup, missing, pwa, reading_log,
    search, series as series_router, stats, tags, thumbs,
)
from app.services import wookieepedia
from app.services.covers import covers_dir
from app.templating import templates

APP_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    import app.models  # noqa: F401  ensure tables are registered
    from app.services.cache import prune_expired
    from app.services.fandoms import (
        backfill_comic_series_links,
        backfill_dedup_expected_issues,
        backfill_inferred_series_from_collected_issues,
        backfill_merge_duplicate_series, backfill_normalize_format,
        backfill_prune_dangling_comicseries,
        backfill_prune_empty_inferred_series,
        backfill_single_issue_format,
        backfill_splice_year_in_comic_titles,
        backfill_strip_bogus_movie_adaptation_links,
        backfill_strip_umbrella_links_from_trades,
        backfill_strip_multiline_names, backfill_wookieepedia_fandom,
    )

    await run_migrations()
    # Load source credentials (ComicVine / Metron) from the DB into the
    # process-global runtime cache, falling back to env. Must run after
    # migrations (the `setting` table has to exist) and before any
    # upstream lookups so `is_configured()` reflects saved keys.
    from app.services.app_settings import hydrate_credentials
    await hydrate_credentials()
    # Sweep very old metadata-cache rows on every cold start. Cheap (single
    # indexed DELETE) and keeps the table from growing unbounded across
    # months of upstream lookups. Rows that only just expired stay: the
    # Wookieepedia backfill below still uses them.
    await prune_expired()
    # Make sure existing Wookieepedia-sourced comics carry a fandom even if
    # they were saved before the fandom-on-Comic schema landed. Idempotent.
    await backfill_wookieepedia_fandom()
    # Lowercase every legacy `Comic.format` value so the library facet
    # chips collapse cleanly. Idempotent.
    await backfill_normalize_format()
    # Splice the article's (YYYY) year disambiguator into existing
    # Comic.title rows whose source_id carries one but the title
    # doesn't (e.g. "Revelations 1" → "Revelations (2022) 1" so
    # 2022 and 2023 versions are distinguishable). Idempotent.
    await backfill_splice_year_in_comic_titles()
    # Default `format='single issue'` on wookieepedia-sourced comics
    # that lack a format AND lack any trade marker (ISBN / contents).
    # Catches up legacy ComicBook-infobox imports saved before the
    # per-template default landed. Idempotent.
    await backfill_single_issue_format()
    # Strip embedded newlines from any Series/Comic/Publisher name that
    # got saved with multi-value wikitext blobs in the past. Idempotent.
    await backfill_strip_multiline_names()
    # Merge duplicate Series rows whose names were saved differently
    # (e.g. newline-blobs) and now normalize to the same value. Runs AFTER
    # the multi-line strip so the dedup probe sees the cleaned names.
    await backfill_merge_duplicate_series()
    # Sweep dangling ComicSeries / ComicContainment rows pointing at
    # comics that no longer exist (legacy data from delete paths
    # that didn't clean up link tables). Idempotent.
    await backfill_prune_dangling_comicseries()
    # Mirror Comic.series_id into ComicSeries for every comic so the
    # multi-series-aware queries (series detail, comic-detail series
    # section) see the primary series link. Idempotent.
    await backfill_comic_series_links()
    # The rest asks Wookieepedia (the inference backfill resolves every
    # collected-issues entry) and can take minutes on a big library, or
    # longer while Fandom throttles. It runs after start-up in the
    # background, in the same order, so the app answers (and its health
    # check passes) at once. Tests run it inline (the setting below).
    async def _network_backfills() -> None:
        # Walk every comic with a `collected_issues` blob and auto-attach
        # it to every singles series implied by the entries. Idempotent;
        # catches up legacy omnibuses / TPBs saved before save-time
        # inference landed.
        await backfill_inferred_series_from_collected_issues()
        # Drop ComicSeries links between synthetic umbrella series
        # (One-shots / FCBD / Graphic Novels — `source_id` LIKE
        # 'Category:%') and trades that happened to collect a one-shot.
        # The inferrer no longer creates these; this is a one-time fix.
        await backfill_strip_umbrella_links_from_trades()
        # Drop ComicSeries links to "Star Wars Movie Adaptations" that
        # were auto-attached to comics whose titles don't actually denote
        # a movie adaptation (e.g. Epic Collections that happened to
        # collect a tie-in one-shot). The parser's film-adaptation
        # fallback is now title-gated; this is a one-time data fix.
        # Idempotent — no-op once the DB is clean.
        await backfill_strip_bogus_movie_adaptation_links()
        # Sweep up stale empty-expected-issues inference rows left over
        # from before the "skip when issues=[]" guard. Runs AFTER the
        # inference backfill so anything the inferrer just successfully
        # populated stays. Idempotent.
        await backfill_prune_empty_inferred_series()
        # Drop duplicate lines from stored expected_issues / canceled_issues
        # blobs (some Wookieepedia issue tables list an issue twice across
        # overlapping TPB groupings). The read path de-dups defensively too;
        # this keeps the stored blob + any backup/export clean. Idempotent.
        await backfill_dedup_expected_issues()

    if not settings.startup_backfills_in_background:
        await _network_backfills()
        try:
            yield
        finally:
            await wookieepedia.aclose_client()
        return

    async def _run() -> None:
        try:
            await _network_backfills()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger("longbox.startup").exception("start-up backfills failed")

    task = asyncio.create_task(_run(), name="longbox-startup-backfills")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await wookieepedia.aclose_client()


_HEADLINES = {
    404: ("Lost in hyperspace", "That page isn't in this longbox. Maybe a stale link, maybe a typo."),
    500: ("Something blew up", "An error escaped to the surface. The detail below may help."),
}


async def _render_error(request: Request, status: int, detail: str | None) -> HTMLResponse:
    headline, blurb = _HEADLINES.get(status, ("Unexpected error", "Try again or head home."))
    return templates.TemplateResponse(
        request, "error.html",
        {"status": status, "headline": headline, "blurb": blurb, "detail": detail},
        status_code=status,
    )


def create_app() -> FastAPI:
    app = FastAPI(title="Longbox", lifespan=lifespan)

    # Wire optional security middleware. Both are no-ops unless the
    # corresponding env var is set, so first-run / local-dev keeps
    # working without configuration. Production / hardened deploys
    # tighten via .env — see SECURITY.md.
    allowed_hosts = [h.strip() for h in settings.allowed_hosts.split(",") if h.strip()]
    if allowed_hosts and allowed_hosts != ["*"]:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    allowed_origins = OriginCheckMiddleware.parse_setting(settings.csrf_allowed_origins)
    if allowed_origins:
        app.add_middleware(OriginCheckMiddleware, allowed_origins=allowed_origins)

    app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
    app.mount("/covers", StaticFiles(directory=str(covers_dir())), name="covers")

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc_handler(request: Request, exc: StarletteHTTPException):
        # Only intercept full-page HTML routes — leave HTMX partial errors and
        # /api JSON paths to FastAPI's default handler so callers see machine-
        # readable bodies.
        accept = request.headers.get("accept", "")
        path = request.url.path
        if "text/html" not in accept or path.startswith("/api/") or request.headers.get("HX-Request"):
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        detail = exc.detail if isinstance(exc.detail, str) and exc.status_code >= 500 else None
        return await _render_error(request, exc.status_code, detail)

    @app.get("/health")
    def health() -> dict[str, str]:
        from app.version import __version__
        return {"status": "ok", "version": __version__}

    app.include_router(home.router)
    app.include_router(thumbs.router)
    app.include_router(comics.router)
    app.include_router(lookup.router)
    app.include_router(add.router)
    app.include_router(library.router)
    app.include_router(detail.router)
    app.include_router(stats.router)
    app.include_router(reading_log.router)
    app.include_router(imports.router)
    app.include_router(pwa.router)
    app.include_router(tags.router)
    app.include_router(admin.router)
    app.include_router(search.router)
    app.include_router(duplicates.router)
    app.include_router(series_router.router)
    app.include_router(containment.router)
    app.include_router(comic_series.router)
    app.include_router(cleanup.router)
    app.include_router(missing.router)

    return app
