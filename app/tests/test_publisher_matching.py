"""Publisher names that share a slug, and a CSV import that survives a bad row."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.db import SessionLocal
from app.main import create_app
from app.models import Comic, ImportRow, Publisher
from app.routers.add import _get_or_create_publisher
from app.services import import_commit
from app.tests.test_csv_import_step5 import _drive_to_resolve


def _client() -> TestClient:
    return TestClient(create_app())


def _publishers(*names: str) -> list[Publisher]:
    async def _go():
        async with SessionLocal() as s:
            rows = [await _get_or_create_publisher(s, n) for n in names]
            await s.commit()
            return rows
    return asyncio.run(_go())


def test_punctuation_and_case_variants_are_one_publisher():
    with _client():
        a, b, c = _publishers("Pm Dark Horse", "Pm Dark-Horse", "PM DARK HORSE!")
        assert a.id == b.id == c.id
        assert a.name == "Pm Dark Horse"


def test_different_names_with_the_same_slug_stay_apart():
    with _client():
        rows = _publishers("講談社", "集英社", "小学館 PmUSA", "白泉社 PmUSA", "!!!", "???")
        assert len({r.id for r in rows}) == 6
        assert len({r.slug for r in rows}) == 6
        assert [r.id for r in _publishers("講談社", "集英社")] == [rows[0].id, rows[1].id]


def test_saving_comics_with_colliding_publishers_works():
    with _client() as client:
        for n, name in enumerate(["Pm Boom Box", "Pm Boom-Box", "秋田書店", "双葉社"]):
            r = client.post("/add/save", data={
                "title": f"PM save {n}", "series": f"PM series {n}", "publisher": name,
            })
            assert r.status_code == 200


def test_import_carries_on_after_a_row_the_database_refuses(monkeypatch):
    real = import_commit._commit_row

    async def _fail_second(session, sess, row, *args):
        if row.row_index == 1:
            session.add(Publisher(name="PM broken", slug=None))
            await session.flush()  # IntegrityError, leaves the session unusable
        return await real(session, sess, row, *args)

    monkeypatch.setattr(import_commit, "_commit_row", _fail_second)
    with _client() as client:
        token = _drive_to_resolve(client, (
            "Series,Title,Publisher\n"
            "PM Imp,PM row 1,Pm Pub\nPM Imp,PM row 2,Pm Pub\nPM Imp,PM row 3,Pm Pub\n"
        ))

        async def _state(as_is: bool):
            async with SessionLocal() as s:
                rows = (await s.exec(
                    select(ImportRow).where(ImportRow.raw.contains("PM Imp"))
                    .order_by(ImportRow.row_index)
                )).all()
                if as_is:
                    for r in rows:
                        r.status = "as_is"
                        s.add(r)
                    await s.commit()
                titles = (await s.exec(
                    select(Comic.title).where(Comic.title.like("PM row %")).order_by(Comic.title)
                )).all()
                return [r.status for r in rows], rows[1].error, titles

        asyncio.run(_state(True))
        r = client.post(f"/admin/import/csv/{token}/commit")
        assert r.status_code == 200
        statuses, error, titles = asyncio.run(_state(False))
        assert statuses == ["committed", "errored", "committed"]
        assert "publisher.slug" in error and IntegrityError.__name__ in error
        assert titles == ["PM row 1", "PM row 3"]
