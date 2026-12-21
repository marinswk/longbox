"""ISBN shapes: the same book has a 13-digit and often a 10-digit one."""

from __future__ import annotations

import re
from typing import Optional

_ISBN_10 = re.compile(r"\d{9}[\dX]")
_ISBN_13 = re.compile(r"97[89]\d{10}")


def clean_isbn(value: Optional[str]) -> str:
    return re.sub(r"[\s-]", "", value or "").upper()


def is_isbn_10(cleaned: str) -> bool:
    return bool(_ISBN_10.fullmatch(cleaned))


def is_isbn_13(cleaned: str) -> bool:
    return bool(_ISBN_13.fullmatch(cleaned))


def isbn_forms(value: Optional[str]) -> set[str]:
    """Every way the same ISBN may be stored: as given, cleaned, and
    converted between 10 and 13 digits. Empty for an empty value."""
    if not value or not value.strip():
        return set()
    isbn = clean_isbn(value)
    forms = {value.strip(), isbn}
    if is_isbn_10(isbn):
        body = "978" + isbn[:9]
        total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(body))
        forms.add(f"{body}{-total % 10}")
    elif is_isbn_13(isbn) and isbn.startswith("978"):
        body = isbn[3:12]
        check = -sum(int(d) * (10 - i) for i, d in enumerate(body)) % 11
        forms.add(body + ("X" if check == 10 else str(check)))
    return forms
