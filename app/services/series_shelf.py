"""How a series page lays out its books: in issue order, with one slot for
each run of missing issues, and short labels such as "33–43 and Annual 3".

Built from the pairs `series_progress.match_owned` returns, which are
already in issue order.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from app.models import Comic
from app.services.series_progress import MatchPair

_HASH = re.compile(r"^\s*#(\d+(?:\.\d+)?)")
_TRAILING = re.compile(r"^(.*?)[\s#]*(\d+(?:\.\d+)?)\s*$")
_MAX_TEXT = 60


def _split(title: str) -> tuple[str, str | None]:
    """'Darth Vader (2020) 12' -> ('Darth Vader (2020)', '12')."""
    if m := _HASH.match(title):
        return "", m.group(1)
    m = _TRAILING.match(title)
    # "Annual 2021" and "Graphic Novel (2019)" end in a year, not a number.
    if m and not re.fullmatch(r"(19|20)\d\d", m.group(2)):
        return m.group(1).strip(), m.group(2)
    return title.strip(), None


def _words(text: str) -> list[str]:
    return re.findall(r"[^\s:,–—-]+", text)


class Labels:
    """Short labels for one series' issue titles."""

    def __init__(self, titles: list[str], series_name: str) -> None:
        prefixes = Counter(p for p, n in map(_split, titles) if n is not None)
        # The numbered run the series is about. A lone "Annual 1" isn't it, and
        # neither are the volumes of a book series.
        top = [p for p, n in prefixes.most_common(1)
               if (n > 1 or len(titles) == 1) and not re.search(r"\bvol(ume|\.)?$", p, re.I)]
        self.main = top[0] if top else None
        self._known = [_words(self.main or ""), _words(series_name)]

    def number(self, title: str) -> str | None:
        """The issue number, for titles that belong to the main run."""
        prefix, number = _split(title)
        return number if number is not None and prefix == self.main else None

    def _short(self, prefix: str) -> str:
        """What is left of a title once the series' own name is taken off."""
        words = _words(prefix)
        same = 0
        for known in self._known:
            # The title may leave out the start of the name ("Star Wars:"), but
            # one shared word further in, such as "the", proves nothing.
            for start in range(len(known)):
                n = 0
                while (n < len(words) and start + n < len(known)
                       and words[n].casefold() == known[start + n].casefold()):
                    n += 1
                if start == 0 or n > 1:
                    same = max(same, n)
        rest = " ".join(words[same:])
        rest = re.sub(r"\s*\(\d{4}\)$", "", rest)
        return rest if rest and not re.fullmatch(r"\(.*\)", rest) else prefix

    def parts(self, titles: list[str]) -> list[str]:
        """'33–43', 'Annual 3', ... one per consecutive run."""
        groups: dict[str, list[str | None]] = {}
        for title in titles:
            prefix, number = _split(title)
            groups.setdefault(prefix, []).append(number)
        out: list[str] = []
        for prefix, numbers in groups.items():
            name = "" if prefix == self.main else self._short(prefix) + " "
            if None in numbers:
                out.append(name.strip() or prefix)
            for first, last in _runs([n for n in numbers if n is not None]):
                out.append(name + (first if first == last else f"{first}–{last}"))
        return out

    def join(self, titles: list[str]) -> str:
        parts = self.parts(titles)
        if len(parts) > 1:
            parts = [", ".join(parts[:-1]), parts[-1]]
        text = " and ".join(parts)
        # A long list of names says less than how many there are.
        return text if len(titles) == 1 or len(text) <= _MAX_TEXT else f"{len(titles)} issues"

    def caption(self, titles: list[str]) -> str:
        """The line under a book: 'Issues 1–14', 'Issue 7', 'Annual 3'."""
        text = self.join(titles)
        if self.number(titles[0]) is None or text.endswith("issues"):
            return text
        numbers = sum(self.number(t) is not None for t in titles)
        return ("Issue " if numbers == 1 else "Issues ") + text


def _runs(numbers: list[str]) -> list[tuple[str, str]]:
    runs: list[tuple[str, str]] = []
    for n in numbers:
        if runs and n.isdigit() and runs[-1][1].isdigit() and int(n) == int(runs[-1][1]) + 1:
            runs[-1] = (runs[-1][0], n)
        else:
            runs.append((n, n))
    return runs


@dataclass
class Slot:
    """A book on the shelf, or (without a comic) a run of missing issues."""
    comic: Comic | None
    titles: list[str] = field(default_factory=list)
    caption: str = ""


def build_shelf(pairs: list[MatchPair], labels: Labels) -> list[Slot]:
    # The numbered run decides the order; annuals and one-shots come after it.
    pairs = sorted(pairs, key=lambda p: labels.number(p.title) is None)
    slots: list[Slot] = []
    by_comic: dict[int, Slot] = {}
    for pair in pairs:
        comic = pair.direct or pair.trade
        if comic is None:
            if not slots or slots[-1].comic is not None:
                slots.append(Slot(None))
            slots[-1].titles.append(pair.title)
        elif comic.id in by_comic:
            by_comic[comic.id].titles.append(pair.title)
        else:
            slots.append(Slot(comic, [pair.title]))
            by_comic[comic.id] = slots[-1]
    # An issue inside an earlier book adds no slot of its own, so the gaps on
    # either side of it end up next to each other: make them one.
    merged: list[Slot] = []
    for slot in slots:
        if slot.comic is None and merged and merged[-1].comic is None:
            merged[-1].titles += slot.titles
        else:
            merged.append(slot)
    for slot in merged:
        slot.caption = labels.caption(slot.titles)
    return merged
