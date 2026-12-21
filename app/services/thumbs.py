"""Small versions of the cover images.

Covers are stored as downloaded, often 2000x3000 scans of about 1 MB. A page
of 48 of those is slow to load, so lists link to `/thumbs/<width>/<file>`:
made on first request, kept in `<data_dir>/thumbs` and served from there.
The folder is only a cache: it isn't in the backup and can be deleted.
"""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

from app.config import settings
from app.services import covers

URL_PREFIX = "/thumbs"
# Small rows, cover grids, the comic page. A fixed list, so nobody can fill
# the disk by asking for every width.
WIDTHS = (160, 400, 800)

# Decoding a full scan takes ~20 MB and a moment of CPU: a page that asks for
# 48 new ones must not do them all at once.
_decoding = threading.Semaphore(2)


def thumbs_dir() -> Path:
    path = settings.data_dir / "thumbs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def thumb_url(url: str | None, width: int = 400) -> str | None:
    """`/covers/x.jpg` -> `/thumbs/400/x.jpg`. Remote covers (not downloaded
    yet) stay as they are."""
    if width not in WIDTHS:
        raise ValueError(f"no thumbnail width {width}; one of {WIDTHS}")
    prefix = covers.URL_PREFIX + "/"
    if not url or not url.startswith(prefix):
        return url
    return f"{URL_PREFIX}/{width}/{url[len(prefix):]}"


def thumb_file(name: str, width: int) -> Path | None:
    """The file to serve: the thumbnail (made if needed), the original when it
    is already small or can't be read as an image, None when there is none."""
    if width not in WIDTHS or Path(name).name != name or name.startswith("."):
        return None
    source = covers.covers_dir() / name
    if not source.is_file():
        return None
    target = thumbs_dir() / f"{source.stem}-{width}.webp"
    if _is_fresh(target, source):
        return target
    with _decoding:
        if _is_fresh(target, source):
            return target
        return target if _make(source, target, width) else source


def _is_fresh(target: Path, source: Path) -> bool:
    return target.is_file() and target.stat().st_mtime >= source.stat().st_mtime


def _make(source: Path, target: Path, width: int) -> bool:
    from PIL import Image

    tmp = None
    try:
        with Image.open(source) as img:
            if img.width <= width:
                return False
            img.draft("RGB", (width, width * img.height // img.width))
            small = img.convert("RGB")
            small.thumbnail((width, width * 4), Image.Resampling.LANCZOS)
        # Write beside the target and rename: a reader never sees half a file.
        fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        with os.fdopen(fd, "wb") as fh:
            small.save(fh, "WEBP", quality=80, method=4)
        os.replace(tmp, target)
        return True
    except Exception:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        return False


def clear() -> None:
    for path in thumbs_dir().iterdir():
        if path.is_file():
            path.unlink(missing_ok=True)
