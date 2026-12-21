"""The one Jinja environment every router renders with, so a filter
registered here works in every template."""

from __future__ import annotations

from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.services.thumbs import thumb_url

APP_DIR = Path(__file__).resolve().parent

templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.filters["thumb"] = thumb_url
