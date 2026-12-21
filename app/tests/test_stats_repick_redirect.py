"""Stats months, the re-pick confirmation, and where bulk actions return to."""

from __future__ import annotations

import html
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.main import create_app
from app.models import Comic
from app.routers.detail import templates
from app.routers.stats import _last_months


def _client() -> TestClient:
    return TestClient(create_app())


@pytest.mark.parametrize("today", [
    date(2026, 12, 21), date(2027, 1, 31), date(2024, 3, 1), date(2025, 2, 28),
])
def test_last_twelve_months_have_no_gap(today):
    months = _last_months(today, 12)
    assert months[-1] == today.replace(day=1)
    assert len(months) == 12
    for earlier, later in zip(months, months[1:]):
        gap = (later.year - earlier.year) * 12 + later.month - earlier.month
        assert gap == 1 and later.day == 1


def test_repick_title_stays_out_of_the_script():
    title = """Jabba's "Palace" '); alert(1); ('"""
    request = Request({"type": "http", "headers": [], "method": "GET", "path": "/"})
    text = templates.TemplateResponse(request, "partials/_repick_candidates.html", {
        "comic": Comic(id=1), "rate_limited": [],
        "candidates": [{"source": "comicvine", "source_id": "1", "title": title}],
    }).body.decode()
    script = html.unescape(re.search(r'onsubmit="([^"]*)"', text).group(1))
    assert script == (
        "return confirm('Re-pick to ' + this.dataset.pick + "
        "'? This will overwrite source-owned fields.')"
    )
    assert html.unescape(re.search(r'data-pick="([^"]*)"', text).group(1)) == title


@pytest.mark.parametrize("url", ["/library/bulk", "/library/bulk-delete"])
@pytest.mark.parametrize("return_to, location", [
    ("/library", "/library"),
    ("/library?q=a&page=2", "/library?q=a&page=2"),
    ("https://example.com/", "/library"),
    ("//example.com/library", "/library"),
    ("/\\example.com", "/library"),
    ("/library.example.com", "/library"),
    ("", "/library"),
])
def test_bulk_actions_only_return_to_the_library(url, return_to, location):
    with _client() as client:
        r = client.post(url, data={"return_to": return_to}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == location
