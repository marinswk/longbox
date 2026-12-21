"""Small cover versions, and the shared progress index."""

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import create_app
from app.models import Comic
from app.services import covers, series_progress, thumbs


def _cover(name: str, size=(1000, 1500), fmt="JPEG", mode="RGB"):
    path = covers.covers_dir() / name
    Image.new(mode, size, 120 if mode == "L" else None).save(path, fmt)
    return path


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app()) as c:
        yield c


def test_thumb_is_scaled_and_kept(client):
    _cover("thumbtest1.jpg")
    r = client.get("/thumbs/400/thumbtest1.jpg")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"
    assert "max-age" in r.headers["cache-control"]
    assert Image.open(io.BytesIO(r.content)).size == (400, 600)
    kept = thumbs.thumbs_dir() / "thumbtest1-400.webp"
    first = kept.stat().st_mtime_ns
    assert client.get("/thumbs/400/thumbtest1.jpg").status_code == 200
    assert kept.stat().st_mtime_ns == first


@pytest.mark.parametrize("fmt,mode", [("PNG", "RGBA"), ("PNG", "P"), ("GIF", "P"), ("WEBP", "RGB"), ("JPEG", "L")])
def test_every_image_kind(client, fmt, mode):
    name = f"thumbkind-{fmt}-{mode}.{fmt.lower()}"
    _cover(name, fmt=fmt, mode=mode)
    r = client.get(f"/thumbs/160/{name}")
    assert Image.open(io.BytesIO(r.content)).width == 160


def test_small_cover_is_not_blown_up(client):
    path = _cover("thumbsmall.jpg", size=(128, 197))
    assert client.get("/thumbs/400/thumbsmall.jpg").content == path.read_bytes()


def test_replaced_cover_gets_a_new_thumb(client):
    import os
    path = _cover("thumbnew.jpg")
    client.get("/thumbs/160/thumbnew.jpg")
    _cover("thumbnew.jpg", size=(1000, 1000))
    later = (thumbs.thumbs_dir() / "thumbnew-160.webp").stat().st_mtime + 5
    os.utime(path, (later, later))
    r = client.get("/thumbs/160/thumbnew.jpg")
    assert Image.open(io.BytesIO(r.content)).size == (160, 160)


def test_unreadable_cover_is_served_as_it_is(client):
    (covers.covers_dir() / "thumbbroken.jpg").write_bytes(b"not an image")
    assert client.get("/thumbs/400/thumbbroken.jpg").content == b"not an image"
    assert not list(thumbs.thumbs_dir().glob("*.tmp"))


@pytest.mark.parametrize("url", [
    "/thumbs/400/nothere.jpg", "/thumbs/999/thumbtest1.jpg",
    "/thumbs/400/..%2Flongbox.db", "/thumbs/400/.hidden",
])
def test_nothing_else_is_served(client, url):
    assert client.get(url).status_code == 404


def test_thumb_url():
    assert thumbs.thumb_url("/covers/a.jpg") == "/thumbs/400/a.jpg"
    assert thumbs.thumb_url("/covers/a.jpg", 160) == "/thumbs/160/a.jpg"
    assert thumbs.thumb_url("https://example.org/a.jpg") == "https://example.org/a.jpg"
    assert thumbs.thumb_url(None) is None
    with pytest.raises(ValueError):
        thumbs.thumb_url("/covers/a.jpg", 123)


def test_clear_empties_the_folder(client):
    _cover("thumbclear.jpg")
    client.get("/thumbs/160/thumbclear.jpg")
    thumbs.clear()
    assert not list(thumbs.thumbs_dir().iterdir())


def test_ready_made_index_matches_like_the_pool():
    linked = [Comic(id=1, title="A", collected_issues="Alpha (2020) 1\nTale One (Beta (2021) 4)")]
    pool = linked + [
        Comic(id=2, title="B", collected_issues="Alpha (2020) 1\nAlpha (2020) 2"),
        Comic(id=3, title="C", collected_issues="Tall Tales (Gamma)\nStory (Alpha (2020) 9)"),
    ]
    expected = ["Alpha (2020) 1", "Alpha (2020) 2", "Alpha (2020) 9", "Beta (2021) 4", "Tall Tales"]
    a, owned_a = series_progress.match_owned(expected, linked, trade_pool=pool)
    index = series_progress._index_titles(pool, include_books=False)
    b, owned_b = series_progress.match_owned(expected, linked, pool_index=index)
    ids = [p.trade.id if p.trade else None for p in a]
    assert ids == [1, 2, None, 1, 3]
    assert ids == [p.trade.id if p.trade else None for p in b]
    assert owned_a == owned_b == 4
