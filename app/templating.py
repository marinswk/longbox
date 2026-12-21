"""The one Jinja environment every router renders with, so a filter
registered here works in every template."""

from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.services.thumbs import thumb_url
from app.version import __version__

APP_DIR = Path(__file__).resolve().parent

templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.filters["thumb"] = thumb_url


def static_url(name: str) -> str:
    """The file's address with the app version, so a browser picks up the new
    one right after an update."""
    return f"/static/{name}?v={__version__}"


templates.env.globals["static_url"] = static_url
