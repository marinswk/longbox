"""Delete comics together with everything that hangs off them.

Every delete path (detail page, library bulk delete, JSON API) goes
through `delete_comics` so they can't drift apart: a link table missed
in one of them left rows behind that a later comic could inherit.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import delete as sa_delete
from sqlalchemy import or_
from sqlalchemy import update as sa_update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import (
    Comic, ComicArc, ComicCharacter, ComicContainment, ComicCreator,
    ComicSeries, ComicTag, Copy, ImportRow, Series,
)

# Every column that references `comic.id` in a row owned by the comic.
# A new link table must be added here (a test compares this list with
# the foreign keys declared in the models).
_OWNED_REFERENCES = (
    ComicTag.comic_id,
    ComicArc.comic_id,
    ComicCreator.comic_id,
    ComicCharacter.comic_id,
    ComicSeries.comic_id,
    ComicContainment.parent_id,
    ComicContainment.child_id,
    Copy.comic_id,
)


async def prune_unused_series(
    session: AsyncSession, series_ids: Iterable[int],
) -> int:
    """Delete those of `series_ids` that no comic belongs to any more,
    neither as its primary series nor through the multi-series links.
    Returns how many went. The caller commits."""
    ids = {sid for sid in series_ids if sid is not None}
    if not ids:
        return 0
    used = set((await session.exec(
        select(Comic.series_id).where(Comic.series_id.in_(ids))
    )).all())
    # Joined to Comic: a leftover link to a comic that is gone must not
    # keep the series alive.
    used |= set((await session.exec(
        select(ComicSeries.series_id)
        .join(Comic, Comic.id == ComicSeries.comic_id)
        .where(ComicSeries.series_id.in_(ids))
    )).all())
    unused = ids - used
    if not unused:
        return 0
    await session.exec(sa_delete(ComicSeries).where(ComicSeries.series_id.in_(unused)))
    result = await session.exec(sa_delete(Series).where(Series.id.in_(unused)))
    return int(result.rowcount or 0)


async def prune_leftover_links(session: AsyncSession) -> int:
    """Delete rows that point at a comic, series, tag, … that no longer
    exists, left by deletes from before foreign keys were enforced.
    Returns how many went. The caller commits."""
    total = 0
    for model in dict.fromkeys(column.class_ for column in _OWNED_REFERENCES):
        dangling = [
            column.not_in(select(key.column))
            for column in model.__table__.columns
            for key in column.foreign_keys
        ]
        result = await session.exec(sa_delete(model).where(or_(*dangling)))
        total += int(result.rowcount or 0)
    return total


async def delete_comics(session: AsyncSession, comic_ids: Iterable[int]) -> None:
    """Delete the comics, their copies and links, and every series that
    is left without a comic. One transaction, committed here."""
    ids = set(comic_ids)
    if not ids:
        return
    series_ids = set((await session.exec(
        select(Comic.series_id).where(Comic.id.in_(ids))
    )).all())
    series_ids |= set((await session.exec(
        select(ComicSeries.series_id).where(ComicSeries.comic_id.in_(ids))
    )).all())

    for column in _OWNED_REFERENCES:
        await session.exec(sa_delete(column.class_).where(column.in_(ids)))
    # The CSV wizard remembers which comic a row became.
    await session.exec(
        sa_update(ImportRow).where(ImportRow.comic_id.in_(ids)).values(comic_id=None)
    )
    await session.exec(sa_delete(Comic).where(Comic.id.in_(ids)))
    await prune_unused_series(session, series_ids)
    await session.commit()
