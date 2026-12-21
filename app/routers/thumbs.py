"""GET /thumbs/{width}/{name}: a cover, scaled down (see services/thumbs)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.services.thumbs import thumb_file

router = APIRouter(tags=["thumbs"])


@router.get("/thumbs/{width}/{name}", include_in_schema=False)
def cover_thumb(width: int, name: str) -> FileResponse:
    # Plain `def`: runs in a worker thread, so scaling doesn't stall the app.
    path = thumb_file(name, width)
    if path is None:
        raise HTTPException(status_code=404, detail="no such cover")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=2592000"})
