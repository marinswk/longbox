"""Fandom's 429 handling: the cool-down, the inference backfill stopping on
it, and the network backfills running in the background after start-up.

Without these, a throttled Wookieepedia turned every cold start into a
15-minute loop over the library: each title retried and probed, every
request a fresh connection and DNS lookup, the health check failing until
the backfill chain finished.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlmodel import select

from app.config import settings
from app.db import SessionLocal
from app.main import create_app
from app.models import Comic, Series
from app.services import fandoms, wookieepedia
from app.services.errors import UpstreamRateLimit


def _client() -> TestClient:
    return TestClient(create_app())


async def _call_api() -> dict:
    async with httpx.AsyncClient(timeout=5.0) as client:
        return await wookieepedia._api(client, {"action": "query", "list": "search", "srsearch": "x"})


@respx.mock
def test_429_starts_cool_down_and_later_calls_send_nothing():
    route = respx.get(wookieepedia.API_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "120"})
    )
    with pytest.raises(UpstreamRateLimit):
        asyncio.run(_call_api())
    assert wookieepedia.is_throttled()
    # Inside the cool-down: fails fast, no request (and so no DNS lookup).
    with pytest.raises(UpstreamRateLimit):
        asyncio.run(_call_api())
    assert route.call_count == 1
    remaining = wookieepedia._throttled_until - time.monotonic()
    assert 100 < remaining <= 120


@respx.mock
def test_retry_after_as_a_date_falls_back_to_the_default():
    respx.get(wookieepedia.API_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
    )
    with pytest.raises(UpstreamRateLimit):
        asyncio.run(_call_api())
    remaining = wookieepedia._throttled_until - time.monotonic()
    assert 0 < remaining <= wookieepedia.THROTTLE_DEFAULT_SECONDS


@respx.mock
def test_requests_resume_after_the_cool_down():
    route = respx.get(wookieepedia.API_URL).mock(
        return_value=httpx.Response(200, json={"query": {"search": []}})
    )
    wookieepedia._note_throttle("1")
    wookieepedia._throttled_until = time.monotonic() - 0.01  # cool-down over
    assert not wookieepedia.is_throttled()
    asyncio.run(_call_api())
    assert route.call_count == 1


def test_inference_backfill_stops_while_throttled(monkeypatch):
    with _client():
        pass  # migrations

    async def _seed():
        async with SessionLocal() as s:
            s.add(Comic(title="Throttle Omnibus", collected_issues="Throttle Test 1\nThrottle Test 2"))
            await s.commit()
    asyncio.run(_seed())

    calls: list[int] = []

    async def _fake_attach(cid: int) -> None:
        calls.append(cid)

    import app.routers.add as add_router
    monkeypatch.setattr(add_router, "_attach_inferred_series", _fake_attach)

    wookieepedia._note_throttle("300")
    assert asyncio.run(fandoms.backfill_inferred_series_from_collected_issues()) == 0
    assert calls == []

    wookieepedia.reset_throttle()
    asyncio.run(fandoms.backfill_inferred_series_from_collected_issues())
    assert calls  # without the cool-down it walks the comics again


def test_network_backfills_run_in_the_background(monkeypatch):
    """The app answers while the Wookieepedia backfill still runs, and the
    task is cancelled cleanly on shutdown."""
    monkeypatch.setattr(settings, "startup_backfills_in_background", True)
    cancelled: list[bool] = []

    async def _slow_backfill() -> int:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return 0

    monkeypatch.setattr(fandoms, "backfill_inferred_series_from_collected_issues", _slow_backfill)
    with _client() as client:
        r = client.get("/health")
        assert r.status_code == 200
    assert cancelled == [True]


# --- One shared client, paced background requests, stale cache rows ---------
# Each Wookieepedia request used to open its own client: a new connection and
# a new DNS lookup every time, hundreds a minute while the start-up backfill
# refreshed expired cache rows (homelab finding: the LAN's DNS server
# rate-limited the Longbox host after every start).


@respx.mock
def test_one_client_is_reused_across_requests(monkeypatch):
    with _client():
        pass  # migrations: the cache table
    made: list[httpx.AsyncClient] = []
    real = httpx.AsyncClient

    class Counting(real):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)

    monkeypatch.setattr(wookieepedia.httpx, "AsyncClient", Counting)
    route = respx.get(wookieepedia.API_URL).mock(
        return_value=httpx.Response(200, json={"query": {"search": [], "pages": {}}})
    )
    tag = str(time.time_ns())  # cache keys nobody has used

    async def run():
        await wookieepedia._search_titles(f"WK reuse {tag}")
        await wookieepedia._parse_page(f"WK reuse page {tag}")
        await wookieepedia._resolve_image_url(f"WK_reuse_{tag}.jpg")
        await wookieepedia.list_category_members(f"Category:WK reuse {tag}")
        client = wookieepedia._get_client()
        await wookieepedia.aclose_client()
        return client

    client = asyncio.run(run())
    assert route.call_count == 4
    assert made == [client]  # one client for all four requests
    assert client.is_closed  # and the app's shutdown closes it


@respx.mock
def test_paced_requests_keep_their_distance(monkeypatch):
    monkeypatch.setattr(wookieepedia, "PACED_INTERVAL", 0.05)
    sent: list[float] = []

    def answer(_request):
        sent.append(time.monotonic())
        return httpx.Response(200, json={"query": {"search": []}})

    respx.get(wookieepedia.API_URL).mock(side_effect=answer)

    async def five():
        client = wookieepedia._get_client()
        await asyncio.gather(*(
            wookieepedia._api(client, {"action": "query"}) for _ in range(5)
        ))

    async def background():
        async with wookieepedia.paced():
            await five()

    asyncio.run(background())
    assert len(sent) == 5 and sent[-1] - sent[0] >= 4 * 0.05 * 0.9

    # A lookup a person waits for never enters the queue.
    async def never():
        raise AssertionError("paced")

    monkeypatch.setattr(wookieepedia, "_wait_for_pace", never)
    asyncio.run(five())
    assert len(sent) == 10


def test_stale_ok_uses_an_expired_cache_row():
    from datetime import timedelta

    from app.models import MetadataCache
    from app.services import cache

    with _client():
        pass  # migrations
    key = f"WK stale {time.time_ns()}"
    calls = []

    async def fetch():
        calls.append(1)
        return {"fresh": True}

    async def run():
        async with SessionLocal() as session:
            session.add(MetadataCache(
                source="wk-test", key=key, payload='{"fresh": false}',
                fetched_at=cache._now() - timedelta(days=400),
            ))
            await session.commit()
        with cache.stale_ok():
            kept = await cache.get_or_set(source="wk-test", key=key, fetch=fetch)
        renewed = await cache.get_or_set(source="wk-test", key=key, fetch=fetch)
        return kept, renewed

    kept, renewed = asyncio.run(run())
    assert kept == {"fresh": False} and renewed == {"fresh": True}
    assert len(calls) == 1


def test_inference_backfill_runs_paced_and_with_stale_rows(monkeypatch):
    from app.services import cache

    with _client():
        pass
    seen = []

    async def fake(comic_ids):
        seen.append((wookieepedia._paced.get(), cache._stale_ok.get()))
        return 0

    monkeypatch.setattr(fandoms, "_infer_for", fake)
    asyncio.run(fandoms.backfill_inferred_series_from_collected_issues())
    assert seen == [(True, True)]
    assert not wookieepedia._paced.get() and not cache._stale_ok.get()


@respx.mock
def test_a_start_does_not_refetch_expired_pages():
    """The whole start-up, not only the backfill: the cache sweep at its
    beginning must leave the expired rows the backfill is going to use."""
    from datetime import timedelta

    from app.models import MetadataCache
    from app.services import cache

    with _client():
        pass  # migrations
    tag = f"Expired{time.time_ns()}"
    issue, series = f"{tag} 1", f"Star Wars: {tag}"
    pages = {
        issue: "{{ComicBook\n|title=''%s''\n|series=''[[%s]]''\n}}" % (issue, series),
        series: "==Issues==\n*''[[%s]]''\n" % issue,
    }
    route = respx.get(wookieepedia.API_URL).mock(return_value=httpx.Response(500))

    async def seed():
        async with SessionLocal() as s:
            s.add(Comic(title=f"{tag} omnibus", collected_issues=issue))
            for title, text in pages.items():
                s.add(MetadataCache(
                    source="wookieepedia", key=f"page:{title}",
                    payload=json.dumps({"parse": {"title": title, "wikitext": {"*": text}}}),
                    fetched_at=cache._now() - timedelta(days=40),
                ))
            await s.commit()

    asyncio.run(seed())
    with _client():
        pass  # a start, with the backfills inline

    asked = [str(c.request.url) for c in route.calls if tag in str(c.request.url)]
    assert asked == []

    async def linked() -> list[str]:
        async with SessionLocal() as s:
            return list((await s.exec(select(Series.name).where(Series.name == series))).all())

    assert asyncio.run(linked()) == [series]  # the backfill did use them
