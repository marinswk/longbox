"""The read mark on a cover: its state, setting it, and taking it back."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Copy

_STATUSES = {"unread", "reading", "dnf"}


@dataclass
class ReadMark:
    read: bool = False
    on: date | None = None
    # What the copy said before it was marked, for taking the mark back.
    was: str = ""

    @property
    def fixed(self) -> bool:
        """Read before today: shown, but a stray click can't erase the date."""
        return self.read and self.on != today()


def today() -> date:
    return datetime.now(UTC).date()


async def read_marks(session: AsyncSession, comic_ids: list[int]) -> dict[int, ReadMark]:
    """The mark of every comic that has a copy; read when any copy is."""
    if not comic_ids:
        return {}
    rows = (await session.exec(
        select(Copy.comic_id, Copy.read_status, Copy.date_read)
        .where(Copy.comic_id.in_(comic_ids))
    )).all()
    marks: dict[int, ReadMark] = {}
    for comic_id, status, on in rows:
        mark = marks.setdefault(comic_id, ReadMark())
        # An older reading wins over today's.
        if status == "read" and (not mark.read or mark.on == today()):
            mark.read, mark.on = True, on
    return marks


async def set_read(session: AsyncSession, comic_id: int, read: bool, was: str = "") -> ReadMark | None:
    """Mark the first unread copy as read today, or take today's mark back.
    None when the comic has no copy."""
    copies = (await session.exec(
        select(Copy).where(Copy.comic_id == comic_id).order_by(Copy.id.asc())
    )).all()
    before = ""
    if read:
        copy = next((c for c in copies if c.read_status != "read"), None)
        if copy is not None and not any(c.read_status == "read" for c in copies):
            before = copy.read_status or ""
            copy.read_status = "read"
            copy.date_read = copy.date_read or today()
            session.add(copy)
    else:
        copy = next((c for c in copies if c.read_status == "read" and c.date_read == today()), None)
        if copy is not None:
            copy.read_status = was if was in _STATUSES else None
            copy.date_read = None
            session.add(copy)
    await session.commit()
    mark = (await read_marks(session, [comic_id])).get(comic_id)
    if mark is not None:
        mark.was = before
    return mark
