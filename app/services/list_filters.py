"""What the library and series lists share: removable filter tags and the
address that brings a list back the way it was left."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from urllib.parse import urlencode

DEFAULT_PAGE_SIZE = 24


def active_filters(
    base: str, params: Mapping, labels: Mapping[str, Callable[[str], str]],
) -> list[dict]:
    """One entry per filter value in use: its label and the address of the
    same list without it. `labels` says which parameters are filters."""
    found = []
    for name, label in labels.items():
        values = params.get(name) or []
        values = [values] if isinstance(values, str) else list(values)
        for value in values:
            rest = {**params, name: [v for v in values if v != value]}
            found.append({
                "label": label(str(value)),
                "url": f"{base}?{urlencode(rest, doseq=True)}",
            })
    return found


def page_address(base: str, query: str, page_size: int) -> dict[str, str]:
    """The header that keeps the browser's address in step with a swapped
    list, so Back and Reload show the same comics again."""
    if page_size != DEFAULT_PAGE_SIZE:
        query += f"&page_size={page_size}"
    return {"HX-Replace-Url": f"{base}?{query}"}
