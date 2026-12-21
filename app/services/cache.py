"""Read-through cache over the MetadataCache table.

Each call opens its own short-lived AsyncSession so concurrent fan-out
calls (ComicVine + Open Library in parallel) don't share a session.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlmodel import select

from app.config import settings
from app.db import SessionLocal
from app.models import MetadataCache


def _now() -> datetime:
    return datetime.now(UTC)


# Start-up deletes rows only when they are this old, long after they stopped
# counting as fresh (`metadata_cache_ttl_days`). Deleting them on expiry would
# make the start-up backfill, which runs right after and accepts expired rows
# (`stale_ok`), download them all again.
KEEP_EXPIRED_DAYS = 180


async def prune_expired(*, max_age_days: int | None = None) -> int:
    """Delete MetadataCache rows older than `max_age_days` (defaults to
    KEEP_EXPIRED_DAYS, or the TTL when that is longer). Returns the number
    of rows deleted.

    Cheap to call — single DELETE on an indexed timestamp column. Wired
    into the FastAPI lifespan so every cold start sweeps old rows; the
    next process restart re-runs the sweep.
    """
    if max_age_days is None:
        max_age_days = max(KEEP_EXPIRED_DAYS, settings.metadata_cache_ttl_days)
    cutoff = _now() - timedelta(days=max_age_days)
    async with SessionLocal() as session:
        result = await session.exec(
            sa_delete(MetadataCache).where(MetadataCache.fetched_at < cutoff)
        )
        await session.commit()
        return int(result.rowcount or 0)


# While set (the start-up backfills, see `stale_ok`), an expired row is used
# as it is instead of being fetched again: background work doesn't need fresh
# pages, and a batch of rows expiring together would otherwise turn the next
# start into a burst of requests.
_stale_ok: ContextVar[bool] = ContextVar("longbox_cache_stale_ok", default=False)


@contextmanager
def stale_ok() -> Iterator[None]:
    token = _stale_ok.set(True)
    try:
        yield
    finally:
        _stale_ok.reset(token)


async def get_or_set(
    *,
    source: str,
    key: str,
    fetch: Callable[[], Awaitable[Any]],
    ttl_days: int | None = None,
) -> Any:
    ttl = timedelta(days=ttl_days if ttl_days is not None else settings.metadata_cache_ttl_days)

    async with SessionLocal() as session:
        result = await session.exec(
            select(MetadataCache).where(MetadataCache.source == source, MetadataCache.key == key)
        )
        row = result.first()
        if row is not None:
            fetched_at = row.fetched_at if row.fetched_at.tzinfo else row.fetched_at.replace(tzinfo=UTC)
            if _stale_ok.get() or _now() - fetched_at <= ttl:
                return json.loads(row.payload)

    payload = await fetch()

    async with SessionLocal() as session:
        result = await session.exec(
            select(MetadataCache).where(MetadataCache.source == source, MetadataCache.key == key)
        )
        row = result.first()
        if row is None:
            row = MetadataCache(source=source, key=key, payload=json.dumps(payload), fetched_at=_now())
        else:
            row.payload = json.dumps(payload)
            row.fetched_at = _now()
        session.add(row)
        await session.commit()
    return payload
