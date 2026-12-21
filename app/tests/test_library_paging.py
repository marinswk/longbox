"""Paging keeps the whole view, issues sort by number, cards show titles."""

from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from app.main import create_app


def _client() -> TestClient:
    return TestClient(create_app())


def _save(client: TestClient, **data) -> None:
    assert client.post("/add/save", data=data).status_code == 200


def _titles(text: str) -> list[str]:
    found = re.findall(r'<b title="[^"]*">(.*?)</b>', text)
    return [html.unescape(t) for t in found]


def test_show_more_keeps_every_filter_and_sort():
    with _client() as client:
        for n in range(3):
            _save(client, title=f"LP & page {n}", series="LP Pages", publisher="LP Pub")
        ids = {c["title"]: c["id"] for c in client.get("/api/comics", params={"limit": 500}).json()}
        for n in range(3):
            client.post(f"/comic/{ids[f'LP & page {n}']}/copies",
                        data={"storage_location": "LP Box & 1", "read_status": "read"})
        params = {
            "series": "LP Pages", "storage": "LP Box & 1", "read_status": "read",
            "q": "LP & page", "sort": "title_asc", "tracked": "1",
            "page_size": "1", "group": "series",
        }
        for url in ("/library", "/library/grid"):
            r = client.get(url, params=params)
            links = [html.unescape(u) for u in re.findall(r'hx-get="(/library/grid\?[^"]+)"', r.text)]
            assert len(links) == 1
            got = {k: v[0] for k, v in parse_qs(urlsplit(links[0]).query).items()}
            assert got == {**params, "page_size": "25"}
            assert _titles(r.text) == ["LP & page 0"]
            more = client.get(links[0])
            assert _titles(more.text) == ["LP & page 0", "LP & page 1", "LP & page 2"]
            # The browser's address follows, so Back and Reload show the same.
            assert _titles(client.get(more.headers["HX-Replace-Url"]).text) == _titles(more.text)


def test_issues_sort_by_number():
    with _client() as client:
        for number in ("10", "2", "Annual 1", "1", "", "1.5", "11"):
            _save(client, title=f"LPS {number or 'none'}", series="LP Sort",
                  publisher="LP Pub", issue_number=number)
        r = client.get("/library/grid", params={"series": "LP Sort", "sort": "series_asc"})
        assert _titles(r.text) == [
            f"LPS {n}" for n in ("1", "1.5", "2", "10", "11", "Annual 1", "none")
        ]


def test_title_shows_without_a_series():
    with _client() as client:
        _save(client, title="LP lonely title")
        r = client.get("/library/grid", params={"q": "LP lonely"})
        assert _titles(r.text) == ["LP lonely title"]
        for url in ("/", "/search?q=LP+lonely", "/search/suggest?q=LP+lonely"):
            text = client.get(url).text
            assert "LP lonely title" in text and "(untitled)" not in text, url


def test_home_and_stats_count_the_same_series():
    with _client() as client:
        _save(client, title="LP two series", series="LP Count A", publisher="LP Pub")
        cid = next(c["id"] for c in client.get("/api/comics", params={"limit": 500}).json()
                   if c["title"] == "LP two series")
        client.post(f"/comic/{cid}/series", data={"new_series_name": "LP Count B"})
        n = len(client.get("/api/export").json()["series"])

        def shown(url: str) -> bool:
            return bool(re.search(rf">\s*{n}\s*<|in {n} series", client.get(url).text))
        assert shown("/") and shown("/stats")
