"""The "Gallery" look: series shelf and labels, filter tags, page frame."""

from __future__ import annotations

import asyncio
import html
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.list_filters import active_filters
from app.services.series_progress import MatchPair
from app.services.series_shelf import Labels, build_shelf


def _client() -> TestClient:
    return TestClient(create_app())


def _run(name: str, *numbers) -> list[str]:
    return [f"{name} {n}" for n in numbers]


SW = "Star Wars (2015)"


@pytest.mark.parametrize("titles, expected", [
    (_run(SW, *range(33, 44)) + ["Star Wars Annual (2015) 3"], "33–43 and Annual 3"),
    (_run(SW, 1, 2, 4, 9, 10), "1–2, 4 and 9–10"),
    (_run(SW, "1.5", 2), "1.5 and 2"),
    # Years are names, not issue numbers.
    (["Star Wars Annual 2020", "Star Wars Annual 2021"], "Annual 2020 and Annual 2021"),
    (["Star Wars: Free Comic Book Day"], "Free Comic Book Day"),
    # Long lists of names become a count.
    ([f"Star Wars: A very long special title number {x}" for x in ("one", "two", "three")], "3 issues"),
    ([], ""),
])
def test_labels_for_missing_issues(titles, expected):
    labels = Labels(_run(SW, *range(1, 76)), "Star Wars (2015)")
    assert labels.join(titles) == expected


def test_captions_say_issue_or_issues():
    labels = Labels(_run(SW, *range(1, 76)), SW)
    assert labels.caption(_run(SW, *range(1, 15))) == "Issues 1–14"
    assert labels.caption(_run(SW, 7)) == "Issue 7"
    assert labels.caption(["Star Wars Annual (2015) 4"]) == "Annual 4"


def test_numbered_volumes_are_not_issues():
    titles = _run("Star Wars Legends Epic Collection: The Empire Vol.", 1, 2, 3)
    labels = Labels(titles, "Star Wars Legends Epic Collection")
    assert labels.number(titles[0]) is None
    assert labels.caption(titles) == "The Empire Vol. 1–3"


def test_hash_labels_from_comicvine():
    labels = Labels(["#1 — Pilot", "#2 — Next", "#3 — Last"], "Saga")
    assert labels.caption(["#1 — Pilot", "#2 — Next"]) == "Issues 1–2"


def test_shelf_has_one_slot_per_run_of_missing_issues():
    first, second, late = (SimpleNamespace(id=n) for n in (1, 2, 3))
    owner = {1: first, 2: first, 5: first, 7: second}
    pairs = [MatchPair("Empire Ascendant 1", late, None)]
    pairs += [MatchPair(f"{SW} {n}", None, owner.get(n)) for n in range(1, 9)]
    labels = Labels([p.title for p in pairs], SW)
    shelf = [(s.comic.id if s.comic else None, s.caption) for s in build_shelf(pairs, labels)]
    assert shelf == [
        (1, "Issues 1–2 and 5"),
        (None, "Issues 3–4 and 6"),   # 5 sits in the first book: one gap, not two
        (2, "Issue 7"),
        (None, "Issue 8"),
        (3, "Empire Ascendant 1"),    # specials follow the numbered run
    ]


def test_active_filters_drop_one_value_each():
    found = active_filters("/library", {"tag": ["a", "b & c"], "year": [2020], "sort": "x"},
                           {"tag": str, "year": str})
    assert [f["label"] for f in found] == ["a", "b & c", "2020"]
    assert found[0]["url"] == "/library?tag=b+%26+c&year=2020&sort=x"
    assert found[2]["url"] == "/library?tag=a&tag=b+%26+c&sort=x"


def test_library_shows_filters_as_removable_tags():
    with _client() as client:
        for n in range(2):
            client.post("/add/save", data={"title": f"GL tag {n}", "series": f"GL {n}", "publisher": "GL & Co"})
        client.post("/add/save", data={"title": "GL other", "series": "GL other", "publisher": "GL"})
        r = client.get("/library/grid", params={"publisher": "GL & Co", "q": "GL tag"})
        tags = dict((html.unescape(b), html.unescape(a)) for a, b in
                    re.findall(r'<a href="([^"]+)" aria-label="Remove filter ([^"]+)"', r.text))
        assert set(tags) == {"GL & Co", "“GL tag”"}
        assert "publisher=" not in tags["GL & Co"] and "q=GL+tag" in tags["GL & Co"]
        assert re.search(r"2 of \d+ comics", r.text)
        assert r.headers["HX-Replace-Url"].startswith("/library?publisher=GL+%26+Co")


def test_series_paging_keeps_the_grouping():
    with _client() as client:
        for n in range(3):
            client.post("/add/save", data={"title": f"GP {n}", "series": f"GP run {n}", "publisher": "GP"})
        r = client.get("/series/grid", params={"q": "GP run", "group": "publisher", "page_size": 1})
        more = html.unescape(re.search(r'hx-get="(/series/grid\?[^"]+)"', r.text)[1])
        assert "group=publisher" in more and "q=GP+run" in more
        assert client.get(more).text.count('id="series-') == 3


def test_every_page_has_both_menus_and_search():
    with _client() as client:
        for url in ("/", "/library", "/series", "/stats", "/add", "/admin", "/tags",
                    "/duplicates", "/reading-log", "/search"):
            text = client.get(url).text
            assert 'class="rail"' in text and 'class="tabbar"' in text, url
            assert 'id="lb-search"' in text, url
            for page in ("/missing/issues", "/duplicates", "/tags", "/reading-log", "/admin", "/stats"):
                assert text.count(f'href="{page}"') >= 2, (url, page)


def test_style_and_scripts_are_served_with_the_version():
    with _client() as client:
        for path in re.findall(r'(?:src|href)="(/static/[^"]+\?v=[^"]+)"', client.get("/").text):
            assert client.get(path).status_code == 200, path


def test_home_lists_the_series_closest_to_finishing(tmp_path):
    """Home names started series by how few issues are left, says which,
    and only counts the finished ones."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlmodel import SQLModel
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.db import get_session
    from app.models import Comic, Series

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'home.db'}")

    def issues(name: str, n: int) -> str:
        return "\n".join(f"{name} {i}" for i in range(1, n + 1))

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with AsyncSession(engine) as s:
            owned = {"Near Run": [1, 2, 3], "Far Run": [1], "Done Run": [1, 2], "Untouched Run": []}
            sizes = {"Near Run": 5, "Far Run": 10, "Done Run": 2, "Untouched Run": 4}
            for name, have in owned.items():
                series = Series(name=name, expected_issues=issues(name, sizes[name]))
                s.add(series)
                await s.flush()
                for i in have:
                    s.add(Comic(title=f"{name} {i}", issue_number=str(i), series_id=series.id))
            await s.commit()

    async def session_override():
        async with AsyncSession(engine) as session:
            yield session

    asyncio.run(seed())
    app = create_app()
    app.dependency_overrides[get_session] = session_override
    with TestClient(app) as client:
        page = client.get("/").text
    asyncio.run(engine.dispose())

    assert "Closest to finishing" in page
    page = page[page.index("Closest to finishing"):page.index("</section>", page.index("Closest to finishing"))]
    assert page.index("Near Run") < page.index("Far Run")  # 2 to go before 9
    assert "2 to go" in page and "missing 4–5" in page and "missing 2–10" in page
    assert "9 to go" in page
    assert "1 series complete" in page and 'href="/series?status=complete"' in page
    assert "Done Run" not in page and "Untouched Run" not in page
