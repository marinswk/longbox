"""Deleting, re-linking and restoring never leaves rows pointing at
nothing, and a new comic never inherits anything from a deleted one."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel, select, text

from app.config import settings
from app.db import SessionLocal
from app.main import create_app
from app.models import (
    Character, Comic, ComicArc, ComicCharacter, ComicContainment,
    ComicCreator, ComicSeries, ComicTag, Copy, Creator, Series, StoryArc, Tag,
)
from app.services import comic_delete
from app.services.comic_delete import _OWNED_REFERENCES


def _client() -> TestClient:
    return TestClient(create_app())


def _db(fn):
    async def _go():
        async with SessionLocal() as s:
            out = await fn(s)
            await s.commit()
            return out
    return asyncio.run(_go())


def _save(client: TestClient, title: str, **data) -> int:
    r = client.post("/add/save", data={"title": title, **data})
    assert r.status_code == 200
    return _db(lambda s: _id(s, title))


async def _id(s, title: str) -> int:
    return (await s.exec(select(Comic.id).where(Comic.title == title))).one()


async def _links(s, comic_id: int) -> dict[str, bool]:
    rows = (await s.exec(
        select(Series.name, ComicSeries.is_primary)
        .join(ComicSeries, ComicSeries.series_id == Series.id)
        .where(ComicSeries.comic_id == comic_id)
    )).all()
    return {name: primary for name, primary in rows}


async def _series_id(s, name: str):
    return (await s.exec(select(Series.id).where(Series.name == name))).first()


async def _furnish(s, comic_id: int, other_id: int, tag: str) -> None:
    """Give the comic a row in every table that can reference it."""
    rows = [Tag(name=tag), StoryArc(name=tag), Creator(name=tag), Character(name=tag)]
    s.add_all(rows)
    await s.flush()
    t, a, cr, ch = rows
    s.add_all([
        ComicTag(comic_id=comic_id, tag_id=t.id),
        ComicArc(comic_id=comic_id, arc_id=a.id),
        ComicCreator(comic_id=comic_id, creator_id=cr.id, role="writer"),
        ComicCharacter(comic_id=comic_id, character_id=ch.id),
        ComicContainment(parent_id=comic_id, child_id=other_id),
        ComicContainment(parent_id=other_id, child_id=comic_id),
    ])


async def _references(s, comic_id: int) -> int:
    total = 0
    for column in _OWNED_REFERENCES:
        total += len((await s.exec(select(column).where(column == comic_id))).all())
    return total


def test_delete_covers_every_foreign_key_to_comic():
    declared = {
        (table.name, col.name)
        for table in SQLModel.metadata.tables.values()
        for col in table.columns
        for fk in col.foreign_keys
        if fk.column.table.name == "comic"
    }
    handled = {(c.class_.__tablename__, c.key) for c in _OWNED_REFERENCES}
    assert handled == declared


@pytest.mark.parametrize("path", ["page", "api", "bulk"])
def test_delete_removes_every_link_and_never_reuses_the_id(path):
    with _client() as client:
        other = _save(client, f"DI other {path}")
        cid = _save(client, f"DI gone {path}", series=f"DI Series {path}", publisher="DI Pub")
        _db(lambda s: _furnish(s, cid, other, f"di-{path}"))
        assert _db(lambda s: _references(s, cid)) >= 8

        if path == "page":
            assert client.post(f"/comic/{cid}/delete").status_code == 204
        elif path == "api":
            assert client.delete(f"/api/comics/{cid}").status_code == 204
        else:
            client.post("/library/bulk-delete", data={"comic_id": [cid], "confirm": "yes"},
                        follow_redirects=False)

        assert _db(lambda s: _references(s, cid)) == 0
        assert _db(lambda s: _series_id(s, f"DI Series {path}")) is None
        assert _db(lambda s: s.get(Comic, other)) is not None
        assert _save(client, f"DI next {path}") > cid


def test_foreign_keys_are_enforced():
    with _client():
        with pytest.raises(IntegrityError):
            _db(lambda s: _add(s, Copy(comic_id=99999999)))


async def _add(s, row):
    s.add(row)
    await s.flush()


def test_migration_keeps_rows_indexes_and_references(tmp_path, monkeypatch):
    from alembic import command
    from app.migrations import _alembic_config

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    cfg = _alembic_config()
    command.upgrade(cfg, "0012")
    db = sqlite3.connect(tmp_path / "longbox.db")
    now = "2026-01-01 00:00:00"
    db.execute("INSERT INTO series (id, name) VALUES (7, 'S')")
    db.execute("INSERT INTO comic (id, series_id, title, created_at, updated_at)"
               " VALUES (41, 7, 'T', ?, ?)", (now, now))
    db.execute("INSERT INTO copy (comic_id) VALUES (41)")
    db.commit()

    def schema():
        cols = {t: db.execute(f"PRAGMA table_info({t})").fetchall() for t in ("comic", "series")}
        idx = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'ix_%'")}
        fks = {t: db.execute(f"PRAGMA foreign_key_list({t})").fetchall()
               for t in ("comic", "copy", "comicseries", "comiccontainment")}
        return cols, idx, fks

    before = schema()
    rows = db.execute("SELECT * FROM comic").fetchall()
    db.close()
    command.upgrade(cfg, "head")
    db = sqlite3.connect(tmp_path / "longbox.db")
    assert schema() == before
    assert db.execute("SELECT * FROM comic").fetchall() == rows
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    db.execute("DELETE FROM copy")
    db.execute("DELETE FROM comic")
    db.execute("INSERT INTO comic (title, created_at, updated_at) VALUES ('N', ?, ?)", (now, now))
    assert db.execute("SELECT id FROM comic").fetchone() == (42,)
    db.close()


def test_cleanup_keeps_secondary_series_and_drops_dead_links():
    with _client() as client:
        cid = _save(client, "DI multi", series="DI Primary", publisher="DI Pub")
        client.post(f"/comic/{cid}/series", data={"new_series_name": "DI Secondary"})

        # Links as an old version left them: to a series and a comic that are gone.
        db = sqlite3.connect(settings.data_dir / "longbox.db")
        db.execute("INSERT INTO comicseries VALUES (?, 8888888, 0, '2026-01-01')", (cid,))
        db.execute("INSERT INTO comiccreator VALUES (8888888, 1, 'writer')")
        db.commit()
        db.close()

        r = client.post("/admin/cleanup-orphans")
        assert "leftover links" in r.text
        assert _db(lambda s: _links(s, cid)) == {"DI Primary": True, "DI Secondary": False}

        async def _check(s):
            return (await s.exec(text("PRAGMA foreign_key_check"))).all()
        assert _db(_check) == []


def test_edit_moves_the_comic_to_the_new_series():
    with _client() as client:
        cid = _save(client, "DI move", series="DI Old", publisher="DI Pub")
        client.post(f"/comic/{cid}/series", data={"new_series_name": "DI Extra"})
        client.post(f"/comic/{cid}/edit", data={"title": "DI move", "series_name": "DI New"})
        assert _db(lambda s: _links(s, cid)) == {"DI New": True, "DI Extra": False}


@pytest.mark.parametrize("form, expected", [
    ({"series_name": "DI Late"}, "DI Late"),
    ({"series_name": "DI Late 2", "publisher": "DI Pub"}, "DI Late 2"),
    ({"publisher": "DI Pub"}, "DI bare 3"),
])
def test_edit_gives_a_series_to_a_comic_without_one(form, expected):
    with _client() as client:
        n = {"DI Late": 1, "DI Late 2": 2}.get(expected, 3)
        cid = _save(client, f"DI bare {n}")
        client.post(f"/comic/{cid}/edit", data={"title": f"DI bare {n}", **form})
        assert _db(lambda s: _links(s, cid)) == {expected: True}
        assert expected in client.get(f"/comic/{cid}").text


def test_api_keeps_series_links_in_step():
    with _client() as client:
        a = _db(lambda s: _new_series(s, "DI Api A"))
        b = _db(lambda s: _new_series(s, "DI Api B"))
        cid = client.post("/api/comics", json={"title": "DI api", "series_id": a}).json()["id"]
        assert _db(lambda s: _links(s, cid)) == {"DI Api A": True}
        assert client.patch(f"/api/comics/{cid}", json={"series_id": b}).json()["series_id"] == b
        assert _db(lambda s: _links(s, cid)) == {"DI Api B": True}
        assert client.patch(f"/api/comics/{cid}", json={"series_id": 9999999}).status_code == 422
        assert client.post("/api/comics", json={"series_id": 9999999}).status_code == 422


async def _new_series(s, name: str) -> int:
    row = Series(name=name)
    s.add(row)
    await s.flush()
    return row.id


def test_merging_duplicate_series_moves_secondary_links():
    from app.services.fandoms import backfill_merge_duplicate_series
    with _client() as client:
        cid = _save(client, "DI dup", series="DI Home", publisher="DI Pub")
        keep = _db(lambda s: _new_series(s, "DI Twin - One"))
        lose = _db(lambda s: _new_series(s, "DI Twin-One"))
        client.post(f"/comic/{cid}/series", data={"series_id": lose})
        asyncio.run(backfill_merge_duplicate_series())
        assert _db(lambda s: s.get(Series, lose)) is None
        assert _db(lambda s: s.get(ComicSeries, (cid, keep))) is not None


def test_restore_accepts_a_backup_with_leftover_links():
    with _client() as client:
        cid = _save(client, "DI restore", series="DI Restore", publisher="DI Pub")
        original = client.get("/api/export").json()
        damaged = json.loads(json.dumps(original))
        damaged["comic_series"].append({**damaged["comic_series"][0], "series_id": 7777777})
        damaged["comic_creators"].append({"comic_id": 7777777, "creator_id": 1, "role": "x"})
        r = client.post("/admin/import", files={
            "backup": ("b.json", json.dumps(damaged).encode(), "application/json"),
        })
        assert r.status_code == 200
        after = client.get("/api/export").json()
        for key in ("comics", "comic_series", "comic_creators", "series"):
            assert len(after[key]) == len(original[key]), key
        assert _db(lambda s: _links(s, cid)) == {"DI Restore": True}


def test_prune_reports_only_unused_series():
    with _client() as client:
        _save(client, "DI used", series="DI Used", publisher="DI Pub")

        async def _go(s):
            used = await _series_id(s, "DI Used")
            empty = await _new_series(s, "DI Empty")
            n = await comic_delete.prune_unused_series(s, [used, empty])
            return n, await _series_id(s, "DI Used"), await _series_id(s, "DI Empty")
        n, used, empty = _db(_go)
        assert (n, empty) == (1, None) and used is not None
