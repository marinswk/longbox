"""Keep `Comic.series_id` and the multi-series link table in step.

`Comic.series_id` names the primary series; `ComicSeries` holds every
membership, with the primary one flagged. Anything that changes a
comic's primary series goes through `set_primary_series`.
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import delete as sa_delete
from sqlalchemy import update as sa_update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Comic, ComicSeries


async def set_primary_series(
    session: AsyncSession, comic: Comic, series_id: Optional[int],
) -> None:
    """Make `series_id` the comic's primary series (None = no series).

    The comic leaves the series that was primary before; its other
    memberships stay. Also repairs a missing or wrongly flagged link
    when the series doesn't change. The comic must already have an ID;
    the caller commits."""
    previous = comic.series_id
    comic.series_id = series_id
    session.add(comic)
    await session.flush()
    if previous is not None and previous != series_id:
        await session.exec(sa_delete(ComicSeries).where(
            ComicSeries.comic_id == comic.id, ComicSeries.series_id == previous,
        ))
    await session.exec(
        sa_update(ComicSeries)
        .where(ComicSeries.comic_id == comic.id)
        .values(is_primary=ComicSeries.series_id == series_id if series_id else False)
    )
    if series_id is None:
        return
    if await session.get(ComicSeries, (comic.id, series_id)) is None:
        session.add(ComicSeries(comic_id=comic.id, series_id=series_id, is_primary=True))
        await session.flush()
