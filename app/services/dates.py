"""Read the dates people and upstream sources actually write."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

_FORMATS = (
    "%Y-%m-%d", "%Y-%m", "%Y/%m/%d", "%Y",
    "%B %Y", "%b %Y",              # July 2015, Jul 2015
    "%B %d %Y", "%b %d %Y",        # July 4, 2015
    "%d %B %Y", "%d %b %Y",        # 4 July 2015
)


def parse_date(value: Optional[str]) -> Optional[date]:
    """A date, or None when the text isn't one. A missing month or day
    becomes the first. All-number forms other than year-first are left
    alone: 04/07/2015 is April in one country and July in another."""
    text = re.sub(r"[\s,.]+", " ", value or "").strip()
    text = re.sub(r"(?i)\bsept\b", "Sep", text)
    text = re.sub(r"T\d\d:.*$", "", text)
    for fmt in _FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None
