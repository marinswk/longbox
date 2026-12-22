"""The read tick on covers in the library and on series pages."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.db import SessionLocal
from app.main import create_app
from app.models import Comic, Copy, Series
from app.services.read_marks import today


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def _seed(title: str, *copies: tuple[str | None, date | None]) -> tuple[int, int]:
    async def go():
        async with SessionLocal() as s:
            series = Series(name=f"{title} series")
            s.add(series)
            await s.flush()
            comic = Comic(title=title, series_id=series.id)
            s.add(comic)
            await s.flush()
            for status, on in copies:
                s.add(Copy(comic_id=comic.id, read_status=status, date_read=on))
            await s.commit()
            return comic.id, series.id
    return asyncio.run(go())


def _copies(comic_id: int) -> list[tuple[str | None, date | None]]:
    async def go():
        async with SessionLocal() as s:
            rows = (await s.exec(select(Copy).where(Copy.comic_id == comic_id).order_by(Copy.id))).all()
            return [(c.read_status, c.date_read) for c in rows]
    return asyncio.run(go())


@pytest.mark.parametrize("before", [None, "unread", "reading", "dnf"])
def test_mark_and_take_back(client, before):
    cid, _ = _seed(f"RM toggle {before}", (before, None))
    r = client.post(f"/comic/{cid}/read-mark", data={"read": "1"})
    assert r.status_code == 200 and 'aria-pressed="true"' in r.text
    assert f'"was": "{before or ""}"' in r.text  # the button brings it back
    assert _copies(cid) == [("read", today())]
    r = client.post(f"/comic/{cid}/read-mark", data={"read": "0", "was": before or ""})
    assert 'aria-pressed="false"' in r.text
    assert _copies(cid) == [(before, None)]


def test_an_older_reading_cannot_be_erased(client):
    cid, _ = _seed("RM old", ("read", date(2020, 5, 1)))
    page = client.get("/library/grid", params={"q": "RM old"}).text
    assert "Read on 2020-05-01" in page and "/read-mark" not in page
    client.post(f"/comic/{cid}/read-mark", data={"read": "0"})
    assert _copies(cid) == [("read", date(2020, 5, 1))]


def test_marking_twice_changes_one_copy(client):
    cid, _ = _seed("RM two", (None, None), (None, None))
    for _ in range(2):
        client.post(f"/comic/{cid}/read-mark", data={"read": "1"})
    assert _copies(cid) == [("read", today()), (None, None)]


def test_shown_in_library_and_series_but_not_without_a_copy(client):
    cid, sid = _seed("RM shown", (None, None))
    for url in ("/library?q=RM+shown", f"/series/{sid}"):
        assert f'hx-post="/comic/{cid}/read-mark"' in client.get(url).text
    cid, sid = _seed("RM tracked")
    assert "/read-mark" not in client.get(f"/series/{sid}").text
    assert "readmark" not in client.post(f"/comic/{cid}/read-mark", data={"read": "1"}).text


def test_bad_input(client):
    assert client.post("/comic/999999/read-mark", data={"read": "1"}).status_code == 404
    cid, _ = _seed("RM bad", ("read", today()))
    client.post(f"/comic/{cid}/read-mark", data={"read": "0", "was": "<b>"})
    assert _copies(cid) == [(None, None)]
