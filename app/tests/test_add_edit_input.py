"""What people type on the add and edit forms survives: ISBN-10 with an X,
written-out dates, duplicates under another identifier, new cover URLs."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.db import SessionLocal
from app.main import create_app
from app.models import Comic
from app.routers import add, comics
from app.services import covers
from app.services.aggregator import IdentifierKind, _normalize, detect
from app.services.csv_import import parse_csv
from app.services.dates import parse_date
from app.services.import_commit import _date_from_year
from app.services.isbn import isbn_forms
from app.services.schemas import LookupCandidate


def _client() -> TestClient:
    return TestClient(create_app())


def _comic(title: str) -> Comic | None:
    async def _go():
        async with SessionLocal() as s:
            return (await s.exec(select(Comic).where(Comic.title == title))).first()
    return asyncio.run(_go())


@pytest.mark.parametrize("typed, kind", [
    ("0-8044-2957-X", IdentifierKind.ISBN_10),
    ("080442957x", IdentifierKind.ISBN_10),
    ("0441013597", IdentifierKind.ISBN_10),
    ("978-0-441-01359-3", IdentifierKind.ISBN_13),
    ("761941306445", IdentifierKind.UPC),
    ("4000-12345", IdentifierKind.ISSUE_ID),
])
def test_identifier_kinds(typed, kind):
    assert detect(typed) == kind


def test_isbn_10_check_letter_is_uppercased_for_the_sources():
    assert _normalize("0-8044-2957-x") == "080442957X"


@pytest.mark.parametrize("text, expected", [
    ("2015-07-04", date(2015, 7, 4)),
    ("2015-07", date(2015, 7, 1)),
    ("2015", date(2015, 1, 1)),
    ("July 2015", date(2015, 7, 1)),
    ("Sept. 2015", date(2015, 9, 1)),
    ("July 4, 2015", date(2015, 7, 4)),
    ("4 Jul 2015", date(2015, 7, 4)),
    ("04/07/2015", None),  # April or July?
    ("soon", None),
    ("", None),
    (None, None),
])
def test_parse_date(text, expected):
    assert parse_date(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("2015 (2nd print)", date(2015, 1, 1)),
    ("4 July 2015", date(2015, 7, 4)),
    ("no. 12", None),
])
def test_csv_year_column(text, expected):
    assert _date_from_year(text) == expected


def test_written_out_date_is_saved():
    with _client() as client:
        client.post("/add/save", data={"title": "AE dated", "cover_date": "July 2015"})
        assert _comic("AE dated").cover_date == date(2015, 7, 1)


def test_refresh_does_not_blur_an_exact_date():
    seen: list = []

    async def _go():
        async with SessionLocal() as s:
            comic = Comic(title="AE exact", cover_date=date(2015, 7, 4))
            s.add(comic)
            await s.commit()
            for upstream in ("2015", "2016-02-03"):
                await add._backfill_metadata(
                    s, comic, LookupCandidate(source="x", source_id="x", cover_date=upstream),
                    force=True,
                )
                seen.append(comic.cover_date)
    with _client():
        asyncio.run(_go())
    assert seen == [date(2015, 7, 4), date(2016, 2, 3)]


def test_blank_comic_is_not_saved():
    with _client() as client:
        before = len(client.get("/api/export").json()["comics"])
        r = client.post("/add/save", data={"title": "  ", "publisher": "AE Pub", "upc": "111222333444"})
        assert r.status_code == 200
        assert "title or a series" in r.text and 'value="AE Pub"' in r.text
        assert len(client.get("/api/export").json()["comics"]) == before


def test_isbn_forms():
    assert isbn_forms("0-8044-2957-X") >= {"080442957X", "9780804429573"}
    assert isbn_forms("9780441013593") == {"9780441013593", "0441013597"}
    assert isbn_forms("9791234567896") == {"9791234567896"}
    assert isbn_forms(" ") == isbn_forms(None) == set()


@pytest.mark.parametrize("n, saved, looked_up", [
    (1, {"isbn_13": "9780306406157"}, {"isbn_10": "0-306-40615-2"}),
    (2, {"isbn_10": "0198526636"}, {"isbn_13": "9780198526636"}),
    (3, {"source": "openlibrary", "source_id": "/books/AE1M"},
        {"source": "openlibrary", "source_id": "/books/AE1M"}),
])
def test_duplicate_is_found_by_other_isbn_or_source_id(n, saved, looked_up):
    with _client() as client:
        client.post("/add/save", data={"title": f"AE owned {n}", **saved})
        r = client.post("/add/confirm", data={"title": "AE again", **looked_up})
        assert "You already own this" in r.text and f"AE owned {n}" in r.text


def test_same_id_at_another_source_is_no_duplicate():
    with _client() as client:
        client.post("/add/save", data={"title": "AE src", "source": "openlibrary", "source_id": "AE77"})
        r = client.post("/add/confirm", data={"title": "AE x", "source": "googlebooks", "source_id": "AE77"})
        assert "You already own this" not in r.text


@pytest.mark.parametrize("via", ["form", "api"])
def test_new_cover_url_replaces_the_local_image(via, monkeypatch):
    fetched: list[str] = []

    async def _download(url):
        fetched.append(url)
        return None if "slow" in url else "/covers/" + url.rsplit("/", 1)[1]
    monkeypatch.setattr(covers, "download", _download)

    def _change(client, cid, url):
        if via == "form":
            client.post(f"/comic/{cid}/edit", data={"title": f"AE cover {via}", "cover_url_remote": url})
        else:
            client.patch(f"/api/comics/{cid}", json={"cover_url_remote": url})
        return _comic(f"AE cover {via}")

    with _client() as client:
        client.post("/add/save", data={
            "title": f"AE cover {via}", "cover_url_remote": "http://x/old.jpg"})
        comic = _comic(f"AE cover {via}")
        assert comic.cover_url_local == "/covers/old.jpg"

        assert _change(client, comic.id, "http://x/new.jpg").cover_url_local == "/covers/new.jpg"
        # Until the download lands, the remote image shows, not the old file.
        assert _change(client, comic.id, "http://x/slow.jpg").cover_url_local is None
        # Saving again without touching the URL changes nothing.
        fetched.clear()
        _change(client, comic.id, "http://x/slow.jpg")
        assert via == "api" or fetched == []


@pytest.mark.parametrize("module", [add, comics])
def test_late_download_of_a_replaced_cover_is_dropped(module, monkeypatch):
    async def _download(_url):
        return "/covers/stale.jpg"
    monkeypatch.setattr(covers, "download", _download)
    title = f"AE late {module.__name__}"
    with _client() as client:
        cid = client.post("/api/comics", json={"title": title}).json()["id"]
        asyncio.run(module._download_and_store_cover(cid, "http://x/replaced.jpg"))
        assert _comic(title).cover_url_local is None


def test_spreadsheet_quoted_cells_are_unwrapped():
    parsed = parse_csv(b'Title,ISBN13,Note\nA,"=""9780441013593""","="""""\n')
    assert parsed.rows == [{"Title": "A", "ISBN13": "9780441013593", "Note": ""}]
