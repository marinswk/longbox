"""Wookieepedia (Star Wars Fandom wiki) metadata client.

Wookieepedia runs on MediaWiki, so we use the public Action API at
https://starwars.fandom.com/api.php — no scraping, no key required.

Coverage is unmatched for Star Wars across publishers (Marvel, Dark Horse,
IDW, Disney) and decades (1977 → present). For non-SW comics this source
returns nothing, which is fine — the aggregator just picks up Open Library.

Three lookups are exposed:
  - search_isbn(isbn)  → {{ComicCollection}} infobox for trades
  - search_upc(upc)    → {{ComicBook}} infobox for single issues; UPCs may
                          match multiple issues when the wiki only stores the
                          series-level 12-digit code, in which case the picker
                          disambiguates.
  - get_article(title) → direct fetch by article title (used internally and
                          available for future title-search flows).

Each lookup makes at most three API calls per ISBN/UPC, all cached via
MetadataCache (source="wookieepedia") so re-scans don't hammer Fandom.
"""

from __future__ import annotations

import asyncio
import re
import time
import weakref
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Optional

import httpx

from app.config import settings
from app.services.cache import get_or_set
from app.services.errors import UpstreamRateLimit
from app.services.schemas import CreatorRef, LookupCandidate

API_URL = "https://starwars.fandom.com/api.php"
SOURCE = "wookieepedia"
SEARCH_LIMIT = 5
TEXT_SEARCH_LIMIT = 20
# Infobox templates the parser will read. `comicstory` is included so
# series inference can resolve a short story collected inside a trade
# (e.g. "Ring Race" → "Star Wars Rebels Magazine") — its infobox
# carries the `series=` field. Stories are filtered out of /add search
# results (see `_search_for_candidates`) so they stay un-addable.
INFOBOX_TEMPLATES = {
    "comiccollection", "comicbook", "comicstory", "graphicnovel", "book",
}

# `{{Book}}` is generic and also used for prose novels. Articles whose
# infobox is `Book` are accepted only when the categories prove the
# article describes a comic-format release (graphic novel, trade
# paperback, omnibus). Other infobox templates above are already
# comic-specific and need no gating.
_BOOK_COMIC_CATEGORY_TOKENS = (
    "graphic novels",
    "graphic novel",
    "trade paperbacks",
    "trade paperback",
    "omnibus",
    "omnibuses",
    "comic film adaptations",
)


def _looks_like_comic_book_article(wikitext: str) -> bool:
    """True iff the article's `[[Category:…]]` markers include a token
    that identifies it as a comic / graphic novel / trade paperback /
    omnibus. Used to gate the `{{Book}}` infobox fallback so prose
    novels don't get parsed as comics.
    """
    for m in _CATEGORY_RX.finditer(wikitext):
        cat = m.group(1).strip().lower()
        for token in _BOOK_COMIC_CATEGORY_TOKENS:
            if token in cat:
                return True
    return False


def is_configured() -> bool:
    return True


# ---------------------------------------------------------------------------
# Wikitext template parsing
# ---------------------------------------------------------------------------


def _split_top_level_params(body: str) -> list[str]:
    """Split a template body by top-level '|' separators.

    Skips '|' chars that live inside nested {{...}} or [[...]] constructs.
    """
    parts: list[str] = []
    buf: list[str] = []
    brace = 0
    bracket = 0
    i = 0
    while i < len(body):
        if body[i:i + 2] == "{{":
            brace += 1; buf.append(body[i:i + 2]); i += 2
        elif body[i:i + 2] == "}}":
            brace -= 1; buf.append(body[i:i + 2]); i += 2
        elif body[i:i + 2] == "[[":
            bracket += 1; buf.append(body[i:i + 2]); i += 2
        elif body[i:i + 2] == "]]":
            bracket -= 1; buf.append(body[i:i + 2]); i += 2
        elif body[i] == "|" and brace == 0 and bracket == 0:
            parts.append("".join(buf)); buf = []; i += 1
        else:
            buf.append(body[i]); i += 1
    parts.append("".join(buf))
    return parts


_LINK_PIPE = re.compile(r"\[\[([^\]\|]+)\|([^\]]+)\]\]")
_LINK_PLAIN = re.compile(r"\[\[([^\]]+)\]\]")
_REF_BLOCK = re.compile(r"<ref[^>]*>.*?</ref>", re.DOTALL)
_REF_SELFCLOSE = re.compile(r"<ref[^/]*/>")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_BOLD_ITALIC = re.compile(r"'{2,5}")
_INNER_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")
_BR_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
_LEADING_BULLET = re.compile(r"^\s*\*+\s*", re.MULTILINE)


def _clean(value: str) -> str:
    """Strip wiki markup down to a plain-text rendering."""
    import html as _html
    s = value
    s = _HTML_COMMENT.sub("", s)
    s = _REF_BLOCK.sub("", s)
    s = _REF_SELFCLOSE.sub("", s)
    s = _BR_TAG.sub(" ", s)
    s = _LINK_PIPE.sub(r"\2", s)
    s = _LINK_PLAIN.sub(r"\1", s)
    s = _BOLD_ITALIC.sub("", s)
    # remove embedded templates (best-effort, non-recursive — good enough)
    while _INNER_TEMPLATE.search(s):
        s = _INNER_TEMPLATE.sub("", s)
    # Wikitext list bullets at the start of a value: "*Foo\n*Bar" → "Foo\nBar".
    s = _LEADING_BULLET.sub("", s)
    # collapse runs of whitespace within a single line, but keep newlines so
    # multi-value fields (e.g. "*A\n*B") render readably.
    s = re.sub(r"[ \t]+", " ", s)
    # Decode HTML entities Wookieepedia sprinkles in (&ndash;, &mdash;,
    # &amp;, &nbsp;, etc.) so display values render as their actual
    # characters instead of literal entity strings like "3964&ndash;3962".
    s = _html.unescape(s)
    return s.strip()


def _first_line(value: Optional[str]) -> Optional[str]:
    """For single-value infobox fields that can accidentally carry a
    multi-value blob (e.g. ComicBook `series=` listing both an original
    title and a relaunch), return the first non-empty stripped line.
    `None` / empty → `None`."""
    if not value:
        return None
    for line in value.splitlines():
        line = line.strip()
        if line:
            return line
    return None


# Year disambiguators on Wookieepedia article titles: `(YYYY)`. Used
# whenever multiple distinct works share a name (Star Wars 1977 /
# 2013 / 2015 / 2020; Revelations 2022 / 2023; …).
_ARTICLE_YEAR_RX = re.compile(r"\((\d{4})\)")
# Trailing issue number on a cleaned title: "Revelations 1" → "1".
_TRAILING_ISSUE_RX = re.compile(r"\s+(\d+(?:\.\d+)?[A-Za-z]?)\s*$")


def _splice_year_disambiguator(displayed: str, article_title: str) -> str:
    """Return `displayed` with the article's `(YYYY)` year disambiguator
    spliced in, when the article has one and the displayed title
    doesn't already include it.

    The year lands just before the trailing issue number when one is
    present:
        ("Revelations 1", "Revelations (2022) 1")
            -> "Revelations (2022) 1"
    Otherwise it's appended:
        ("Tales", "Tales (2017)")
            -> "Tales (2017)"

    No-op when:
      * the article title has no `(YYYY)`
      * the displayed title already contains `(YYYY)`
      * the displayed title is the same as the article title
    """
    if not displayed or not article_title:
        return displayed
    if displayed == article_title:
        return displayed
    m = _ARTICLE_YEAR_RX.search(article_title)
    if not m:
        return displayed
    year_tag = f"({m.group(1)})"
    if year_tag in displayed:
        return displayed
    issue = _TRAILING_ISSUE_RX.search(displayed)
    if issue:
        return f"{displayed[:issue.start()]} {year_tag} {issue.group(1)}"
    return f"{displayed} {year_tag}"


# Epic Collection sub-imprints all live under the umbrella "Epic
# Collection" Wookieepedia article, distinguished by article-title
# prefix and the ===Legends=== / ===Canon=== gallery sections inside
# that article. Detect at parse time so we can:
#   1) display a more specific series name in the library
#      ("Star Wars Legends Epic Collection" instead of just
#      "Epic Collection")
#   2) scope expected-issues extraction to just the relevant gallery
#      section, encoded as `Epic Collection#Legends` /
#      `Epic Collection#Canon` source_ids.
# Returns (display_name, source_id) when matched, else None.
_EC_LEGENDS_RX = re.compile(
    r"^Star\s+Wars(?::)?(?:\s+[A-Za-z][^:]*?)?\s+Legends\s+Epic\s+Collection\s*:",
    re.IGNORECASE,
)
_EC_MODERN_RX = re.compile(
    r"^Star\s+Wars(?::)?(?:\s+[A-Za-z][^:]*?)?\s+Modern\s+Era\s+Epic\s+Collection\s*:",
    re.IGNORECASE,
)


# Article-body category tags: `[[Category:Foo]]` / `[[Category:Foo|sort]]`.
_CATEGORY_RX = re.compile(r"\[\[Category:([^\]\|]+)", re.IGNORECASE)


def _detect_oneshot_series(wikitext: str) -> Optional[tuple[str, str]]:
    """If the article is a standalone comic with no numbered series,
    return `(series_name, category_source_id)`, else None.

    One-shots, Free Comic Book Day issues and original graphic novels
    have no "issue 1, 2, 3…" run — their infobox `series=` names only
    the broad franchise. Wookieepedia groups them in dedicated
    categories, so we route them to a synthetic category-backed
    series whose issue list IS that category's members
    (get_series_issues handles a `Category:` source_id):

      * `Category:<X> one-shot comics` -> "<X> — One-shots"
      * `Category:<X> graphic novels`  -> "<X> — Graphic Novels"
      * `Category:Free Comic Book Day comics` -> "Star Wars — Free Comic Book Day"

    Precedence: franchise one-shot, then franchise graphic novels,
    then FCBD, then the generic `Canon one-shot comics`. Publisher
    categories ("Dark Horse Comics one-shot comics") are ignored.
    """
    franchise_cat: Optional[str] = None
    graphicnovel_cat: Optional[str] = None
    generic = False
    fcbd = False
    for m in _CATEGORY_RX.finditer(wikitext):
        cat = m.group(1).strip()
        low = cat.lower()
        if cat == "Free Comic Book Day comics":
            fcbd = True
        if cat.startswith("Star Wars") and low.endswith(" graphic novels"):
            graphicnovel_cat = cat
        if not low.endswith("one-shot comics"):
            continue
        if low == "canon one-shot comics":
            generic = True
        elif cat.startswith("Star Wars"):
            franchise_cat = cat
    if franchise_cat:
        base = franchise_cat[: -len(" one-shot comics")].strip()
        return f"{base} — One-shots", f"Category:{franchise_cat}"
    if graphicnovel_cat:
        base = graphicnovel_cat[: -len(" graphic novels")].strip()
        return f"{base} — Graphic Novels", f"Category:{graphicnovel_cat}"
    if fcbd:
        return (
            "Star Wars — Free Comic Book Day",
            "Category:Free Comic Book Day comics",
        )
    if generic:
        return "Star Wars — One-shots", "Category:Canon one-shot comics"
    return None


def _detect_movie_adaptation_series(
    wikitext: str, article_title: Optional[str]
) -> Optional[tuple[str, str]]:
    """If the article is a true comic film adaptation, route its series
    to the canonical Wookieepedia umbrella `Star Wars Movie Adaptations`.
    Used as a fallback only — articles that already declare a `series=`
    win.

    Signature for a real movie-adaptation comic:
        * `Comic film adaptations` category, AND
        * article title contains "Adaptation" or "Graphic Novel".

    The title check excludes tie-in / promo one-shots (e.g. the
    "Episode I: The Phantom Menace ½" promo) which carry the category
    for thematic reasons but aren't themselves the adaptation comic.
    Without the guard those tie-ins, when collected inside an Epic
    Collection / omnibus, drag the containing volume into the
    umbrella series via the inferred-series backfill.

    The umbrella exists as a real Wookieepedia article, so saving
    `series_article_id="Star Wars Movie Adaptations"` lets the series
    page's "Pull issues automatically" action populate the
    expected-issues list.
    """
    title_low = (article_title or "").lower()
    if "adaptation" not in title_low and "graphic novel" not in title_low:
        return None
    for m in _CATEGORY_RX.finditer(wikitext):
        cat = m.group(1).strip().lower()
        if cat == "comic film adaptations":
            return "Star Wars Movie Adaptations", "Star Wars Movie Adaptations"
    return None


def _detect_epic_collection_subimprint(article_title: Optional[str]) -> Optional[tuple[str, str]]:
    """Return (display_series_name, source_id) for Marvel Epic
    Collection sub-imprints, else None.

    Recognises article titles like:
        Star Wars Legends Epic Collection: The Empire Vol. 1
        Star Wars: Darth Vader Legends Epic Collection: Dark Lord
        Star Wars Modern Era Epic Collection: Skywalker Strikes
        Star Wars: Kanan Modern Era Epic Collection: The Last Padawan
    """
    if not article_title:
        return None
    if _EC_LEGENDS_RX.search(article_title):
        return ("Star Wars Legends Epic Collection", "Epic Collection#Legends")
    if _EC_MODERN_RX.search(article_title):
        return ("Star Wars: Modern Era Epic Collection", "Epic Collection#Canon")
    return None


# Marvel Omnibus is the parallel line to Epic Collection: hardcover
# reprint collections, organised under the umbrella Wookieepedia
# article "Marvel Omnibus" with three gallery sections:
#
#   ===Canon===              Marvel-original canon-era omnibuses.
#                            Titles: "Star Wars: <X> Omnibus..."
#                            (no "Legends" word, no "Original Marvel Years")
#   ===Marvel Legends===     Marvel-original Legends-era reprints.
#                            Titles: "Star Wars: The Original Marvel
#                            Years Omnibus..."
#   ===Dark Horse Legends=== Marvel reprints of Dark-Horse-published
#                            Legends comics.
#                            Titles: "Star Wars Legends: <X> Omnibus..."
#
# The Dark Horse Comics' OWN line ("Star Wars Omnibus: <X>") lives in
# its own Wookieepedia article and goes through the normal series
# parsing — we DON'T reroute it through Marvel Omnibus.
_OMNIBUS_DARK_HORSE_LEGENDS_RX = re.compile(
    r"^Star\s+Wars\s+Legends\s*:.*\bOmnibus\b",
    re.IGNORECASE,
)
_OMNIBUS_MARVEL_LEGENDS_RX = re.compile(
    r"^Star\s+Wars\s*:\s*The\s+Original\s+Marvel\s+Years\s+Omnibus\b",
    re.IGNORECASE,
)
_OMNIBUS_CANON_RX = re.compile(
    r"^Star\s+Wars\s*:.*\bOmnibus\b",
    re.IGNORECASE,
)
_DARK_HORSE_OMNIBUS_LINE_RX = re.compile(
    r"^Star\s+Wars\s+Omnibus\s*:",
    re.IGNORECASE,
)


def _detect_marvel_omnibus_subimprint(article_title: Optional[str]) -> Optional[tuple[str, str]]:
    """Return (display_series_name, source_id) for Marvel Omnibus
    sub-imprints, else None.

    Order matters: the Dark Horse Comics line "Star Wars Omnibus: <X>"
    is checked first and short-circuited so its titles never match the
    broader Canon pattern. Then the more-specific Marvel Legends
    pattern is tried before the generic Canon pattern (Marvel Years
    titles start with "Star Wars:" and would otherwise be mis-routed
    to Canon).
    """
    if not article_title:
        return None
    if _DARK_HORSE_OMNIBUS_LINE_RX.match(article_title):
        return None  # Dark Horse line has its own "Star Wars Omnibus" article
    if _OMNIBUS_DARK_HORSE_LEGENDS_RX.match(article_title):
        return ("Star Wars Legends Omnibus", "Marvel Omnibus#Dark Horse Legends")
    if _OMNIBUS_MARVEL_LEGENDS_RX.match(article_title):
        return ("Star Wars Marvel Legends Omnibus", "Marvel Omnibus#Marvel Legends")
    if _OMNIBUS_CANON_RX.match(article_title):
        return ("Star Wars Marvel Omnibus", "Marvel Omnibus#Canon")
    return None


def _pick_specific_series(raw: Optional[str]) -> Optional[str]:
    """Pick the most-specific series article title from a Wookieepedia
    `series=` infobox value's RAW wikitext (before `_clean()` stripped
    the bullets and wikilinks).

    Wookieepedia encodes series hierarchy as nested bullets:
        *''[[Franchise / Imprint]]''
        **''[[Specific comic series]]''
        **''[[Sibling sub-series]]''
        ***''[[Companion volume]]''

    Level 1 (`*`) is typically the broad publishing initiative or
    franchise — its wiki article is a multimedia overview with no
    Issues/Volumes section, useless for issue-list extraction. Level 2
    (`**`) is the actual comic series the issue belongs to. We want
    that.

    Strategy: pick the first wikilinked article title at the DEEPEST
    bullet level present. Falls back to a plain wikilink anywhere in
    the value, then `None` so the caller can use `_first_line` on the
    pre-cleaned text.
    """
    if not raw:
        return None
    levels: dict[int, list[str]] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped.startswith("*"):
            continue
        bullets_m = re.match(r"^(\*+)", stripped)
        if not bullets_m:
            continue
        level = len(bullets_m.group(1))
        rest = stripped[level:].lstrip().lstrip("'")  # drop bold/italic
        m = re.search(r"\[\[([^\]\|]+)", rest)
        if m:
            title = m.group(1).strip()
            # Skip File:/Image:/Category: namespace links.
            low = title.lower()
            if low.startswith(("file:", "image:", "category:")):
                continue
            levels.setdefault(level, []).append(title)
    if not levels:
        # No bullets at all — fall back to the first wikilink anywhere.
        m = re.search(r"\[\[([^\]\|]+)", raw)
        if m:
            return m.group(1).strip()
        return None
    # Prefer level 2 (the specific series). If there's no level-2,
    # fall back to whatever deepest level exists.
    if 2 in levels:
        return levels[2][0]
    deepest = max(levels.keys())
    return levels[deepest][0]


def _find_infobox(wikitext: str) -> Optional[dict[str, str]]:
    """Walk top-level templates and return the first ComicBook/ComicCollection
    one as a {param_name: cleaned_value} dict. None if not found.
    """
    i = 0
    while i < len(wikitext):
        if wikitext[i:i + 2] == "{{":
            depth = 1
            j = i + 2
            while j < len(wikitext) - 1 and depth:
                if wikitext[j:j + 2] == "{{":
                    depth += 1; j += 2
                elif wikitext[j:j + 2] == "}}":
                    depth -= 1; j += 2
                else:
                    j += 1
            body = wikitext[i + 2:j - 2]
            params = _split_top_level_params(body)
            head = params[0].strip().split("\n", 1)[0]
            if head.lower().strip() in INFOBOX_TEMPLATES:
                fields: dict[str, str] = {}
                for raw in params[1:]:
                    if "=" not in raw:
                        continue
                    key, _, val = raw.partition("=")
                    key_lower = key.strip().lower()
                    fields[key_lower] = _clean(val)
                    # Stash raw (un-cleaned) values for fields where
                    # bullet hierarchy or wikilink markup carries
                    # semantics that `_clean` flattens away.
                    # `series=` uses nested bullets to encode franchise →
                    # specific series, and `_pick_specific_series`
                    # needs the bullets intact.
                    if key_lower == "series":
                        fields["__series_raw__"] = val
                fields["__template__"] = head.strip()
                return fields
            i = j
        else:
            i += 1
    return None


_DATE_FULL = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_YEAR_ONLY = re.compile(r"\b(19|20)\d{2}\b")
_MONTHS = {m.lower(): i for i, m in enumerate(
    "January February March April May June July August September October November December".split(), 1
)}


def _parse_date(text: str) -> Optional[str]:
    if not text:
        return None
    m = _DATE_FULL.search(text)
    if m:
        return f"{m.group(3)}-{_MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"
    m = _YEAR_ONLY.search(text)
    if m:
        return m.group(0)
    return None


def _strip_filename(image_field: str) -> Optional[str]:
    """Pull a filename out of `[[File:Foo.jpg]]` or `[[File:Foo.jpg|right|thumb]]`."""
    m = re.search(r"File:([^\]\|]+)", image_field)
    if m:
        return m.group(1).strip()
    return image_field.strip() or None


# ---------------------------------------------------------------------------
# HTTP layer (cached)
# ---------------------------------------------------------------------------


def _headers() -> dict[str, str]:
    return {"User-Agent": settings.comicvine_user_agent, "Accept": "application/json"}


# Cool-down after Fandom answers 429. Until it ends, `_api` fails fast with
# UpstreamRateLimit instead of sending a request: a loop over many titles
# (the start-up inference backfill, a big omnibus) would otherwise keep
# hammering a throttled API, every request a fresh connection and DNS lookup,
# which keeps the throttle going and floods the LAN's DNS server.
THROTTLE_DEFAULT_SECONDS = 60.0
THROTTLE_MAX_SECONDS = 900.0
_throttled_until: float = 0.0


def is_throttled() -> bool:
    """True while the cool-down after Fandom's last 429 is running."""
    return time.monotonic() < _throttled_until


def reset_throttle() -> None:
    """End the cool-down (tests)."""
    global _throttled_until
    _throttled_until = 0.0


def _note_throttle(retry_after: Optional[str]) -> None:
    """Start (or extend) the cool-down: `Retry-After` seconds when Fandom
    sends them, else THROTTLE_DEFAULT_SECONDS; capped at THROTTLE_MAX_SECONDS."""
    global _throttled_until
    try:
        wait = float(retry_after) if retry_after else THROTTLE_DEFAULT_SECONDS
    except ValueError:  # an HTTP date instead of seconds
        wait = THROTTLE_DEFAULT_SECONDS
    wait = min(max(wait, 1.0), THROTTLE_MAX_SECONDS)
    _throttled_until = max(_throttled_until, time.monotonic() + wait)


# One client for every Wookieepedia request, so connections are kept alive
# and reused: a new client per request meant a new connection and a new DNS
# lookup each time (Docker's resolver doesn't cache), hundreds a minute
# during the start-up backfill. Made on first use; `aclose_client` runs when
# the app stops. A client belongs to the event loop it was made in, so a new
# loop (tests run many) gets its own.
_client: Optional[httpx.AsyncClient] = None
_client_loop: Optional["weakref.ref[asyncio.AbstractEventLoop]"] = None


def _get_client() -> httpx.AsyncClient:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    # A weak reference: a dead loop's address can be reused by the next one.
    if _client is None or _client.is_closed or _client_loop is None or _client_loop() is not loop:
        _client = httpx.AsyncClient(timeout=20.0)
        _client_loop = weakref.ref(loop)
    return _client


async def aclose_client() -> None:
    """Close the shared client (app shutdown)."""
    global _client, _client_loop
    client, loop_ref = _client, _client_loop
    _client, _client_loop = None, None
    # One made in another (by now closed) loop can't be closed from here.
    if client is not None and not client.is_closed and loop_ref is not None \
            and loop_ref() is asyncio.get_running_loop():
        await client.aclose()


# Pacing for background work: inside `paced()`, requests leave at most one
# per PACED_INTERVAL seconds, so a start-up backfill can't burst however many
# lookups it fans out. Requests a person waits for are not paced.
PACED_INTERVAL = 0.25  # at most 240 requests a minute
_paced: ContextVar[bool] = ContextVar("longbox_wookieepedia_paced", default=False)
_pace_lock: Optional[asyncio.Lock] = None
_pace_loop: Optional["weakref.ref[asyncio.AbstractEventLoop]"] = None
_last_paced: float = 0.0


@asynccontextmanager
async def paced() -> AsyncIterator[None]:
    token = _paced.set(True)
    try:
        yield
    finally:
        _paced.reset(token)


async def _wait_for_pace() -> None:
    global _pace_lock, _pace_loop, _last_paced
    loop = asyncio.get_running_loop()
    if _pace_lock is None or _pace_loop is None or _pace_loop() is not loop:
        _pace_lock, _pace_loop = asyncio.Lock(), weakref.ref(loop)
    async with _pace_lock:
        wait = _last_paced + PACED_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_paced = time.monotonic()


async def _api(
    client: httpx.AsyncClient, params: dict[str, Any], *, timeout: float = 10.0,
) -> dict[str, Any]:
    if is_throttled():
        raise UpstreamRateLimit(SOURCE, "Fandom is throttling requests")
    if _paced.get():
        await _wait_for_pace()
        if is_throttled():  # a 429 may have come in while waiting
            raise UpstreamRateLimit(SOURCE, "Fandom is throttling requests")
    r = await client.get(
        API_URL, params={**params, "format": "json"}, headers=_headers(), timeout=timeout,
    )
    if r.status_code == 429:
        _note_throttle(r.headers.get("Retry-After"))
        raise UpstreamRateLimit(SOURCE, "Fandom is throttling requests")
    r.raise_for_status()
    return r.json()


async def list_category_members(
    category: str, *, member_type: str = "page",
) -> list[str]:
    """Return the titles of every member of a Wookieepedia category.

    `category` must include the `Category:` prefix. `member_type` is
    `"page"` for articles or `"subcat"` for child categories. Follows
    `cmcontinue` pagination so categories larger than one API page
    (500 rows) come back complete.
    """
    titles: list[str] = []
    cont: Optional[str] = None
    client = _get_client()
    while True:
        params: dict[str, Any] = {
            "action": "query", "list": "categorymembers",
            "cmtitle": category, "cmlimit": 500, "cmtype": member_type,
        }
        if cont:
            params["cmcontinue"] = cont
        payload = await _api(client, params, timeout=20.0)
        for m in payload.get("query", {}).get("categorymembers", []):
            t = m.get("title")
            if t:
                titles.append(t)
        cont = payload.get("continue", {}).get("cmcontinue")
        if not cont:
            break
    return titles


async def _search_titles(query: str, limit: int = SEARCH_LIMIT) -> list[dict[str, Any]]:
    async def fetch() -> dict[str, Any]:
        return await _api(_get_client(), {
            "action": "query", "list": "search",
            "srsearch": query, "srlimit": limit,
        })
    # Cache key includes the limit so a wider text search doesn't return
    # the cached 5-row identifier search.
    payload = await get_or_set(source=SOURCE, key=f"search:{limit}:{query}", fetch=fetch)
    return payload.get("query", {}).get("search", []) or []


async def _parse_page(title: str) -> Optional[dict[str, Any]]:
    async def fetch() -> dict[str, Any]:
        return await _api(_get_client(), {
            "action": "parse", "page": title, "prop": "wikitext",
            "redirects": 1,
        })
    payload = await get_or_set(source=SOURCE, key=f"page:{title}", fetch=fetch)
    return payload.get("parse")


async def _resolve_image_url(filename: str) -> Optional[str]:
    async def fetch() -> dict[str, Any]:
        return await _api(_get_client(), {
            "action": "query", "titles": f"File:{filename}",
            "prop": "imageinfo", "iiprop": "url",
        })
    payload = await get_or_set(source=SOURCE, key=f"image:{filename}", fetch=fetch)
    pages = (payload.get("query") or {}).get("pages") or {}
    for _, page in pages.items():
        infos = page.get("imageinfo") or []
        if infos:
            return infos[0].get("url")
    return None


# ---------------------------------------------------------------------------
# Candidate construction
# ---------------------------------------------------------------------------


_TOP_TEMPLATE = re.compile(r"\{\{[Tt]op\b([^}]*)\}\}")


def _detect_canon(wikitext: str) -> Optional[str]:
    """The {{Top}} template at the top of every Wookieepedia article carries
    canon-vs-Legends flags as positional args: `can` (canon), `leg` (Legends),
    `ncc` (non-canon). If neither flag is present we leave it null rather
    than guessing.
    """
    m = _TOP_TEMPLATE.search(wikitext)
    if not m:
        return None
    args = {a.strip().lower() for a in m.group(1).split("|") if a.strip()}
    if "leg" in args or "legends" in args:
        return "legends"
    if "can" in args or "canon" in args:
        return "canon"
    return None


_HEADING = re.compile(r"^==[^=].*?==\s*$", re.MULTILINE)
_FILE_OR_TEMPLATE_LINE = re.compile(r"^\s*(\[\[File:|\{\{)", re.MULTILINE)


def _extract_lead_paragraph(wikitext: str) -> Optional[str]:
    """Grab the first body paragraph after the infobox closes, before the
    first section heading. Strips wiki markup down to plain text."""
    # Cut off at the first heading (== Plot ==, == Appearances ==, etc.).
    end = _HEADING.search(wikitext)
    body = wikitext[: end.start()] if end else wikitext

    # Drop everything before the close of the last top-level template at the
    # head of the article (the {{Top}} + the infobox).
    depth = 0
    last_close = 0
    i = 0
    while i < len(body):
        if body[i:i + 2] == "{{":
            depth += 1
            i += 2
        elif body[i:i + 2] == "}}":
            depth -= 1
            i += 2
            if depth == 0:
                last_close = i
        else:
            i += 1
    body = body[last_close:]

    # Take the first non-empty paragraph that isn't itself a stray template
    # or file include.
    for chunk in re.split(r"\n\s*\n", body):
        chunk = chunk.strip()
        if not chunk:
            continue
        if _FILE_OR_TEMPLATE_LINE.match(chunk):
            continue
        cleaned = _clean(chunk)
        if cleaned:
            return cleaned
    return None


_CONTENTS_HEADER = re.compile(
    r"^==\s*(Contents|Collects|Collected\s+issues|Issues\s+collected)\s*==\s*$",
    re.MULTILINE | re.IGNORECASE,
)

# Series-article section heading variants. Wookieepedia uses either a
# level-2 (==Issues==) or level-3 (===Issues===, nested inside ==Media==)
# heading depending on the article's age — accept both.
_SERIES_ISSUES_HEADERS = re.compile(
    r"^={2,3}\s*(?:List\s+of\s+)?(?:Single[- ])?Issues\s*={2,3}\s*$",
    re.MULTILINE | re.IGNORECASE,
)

# Trade-paperback / collection series like "Epic Collection",
# "Marvel Omnibus", "Marvel Modern Era" list their member volumes
# under headings like ==Volumes==, ==Editions==, ==Trade paperbacks==,
# ==Books==, ==Releases==, ==Collections==, ==Installments==. None of
# those match the "Issues" regex above, which is why TPB series
# rendered with an empty expected-issues list until now.
_SERIES_VOLUMES_HEADERS = re.compile(
    r"^={2,3}\s*"
    r"(?:List\s+of\s+)?"
    r"(?:Volumes?"
    r"|Editions?"
    r"|Trade\s+paperbacks?"
    r"|Trades"
    r"|Books"
    r"|Releases"
    r"|Collections?"
    r"|Omnibuses?"
    r"|Hardcovers?"
    r"|Installments?"
    r")\s*={2,3}\s*$",
    re.MULTILINE | re.IGNORECASE,
)

# Prettytable / wikitable rows in TPB series articles (most notably
# Star Wars Omnibus) format each volume as:
#   |rowspan="4"|'''''1. [[Article Title]]'''''
# Match the number + period + opening wikilink so we pick up the
# article title without dragging in collected story-arc wikilinks
# from sibling cells. Anchored to `^|\|` to dodge stray matches in
# prose ("section 1. The introduction..." is too rare to worry about
# but the anchor costs us nothing).
_NUMBERED_VOLUME_RX = re.compile(
    r"(?:^|\|)\s*'*\s*\d+\.\s*'*\s*\[\[([^\]\|]+)",
    re.MULTILINE,
)


# Generic prettytable row pattern: `| <optional style> | <number> || [[Article|...]] || ...`
# Matches articles whose title doesn't fit the "Series base + number" shape
# the series-base extractor below needs — covers cases like:
#
#   |1||[[Darth Maul (2000) 1|...]]       ← (2000) in the middle, not trailing
#   |1||[[Jedi: Mace Windu|...]]          ← no trailing number at all
#   |1||[[..., Blood of the Empire Act 1: Shades of the Sith|...]]  ← Act + subtitle
#
# The captured group is the article title (everything up to the
# wikilink's display-text pipe or its closing bracket).
_TABLE_ROW_ISSUE_RX = re.compile(
    r"\|\s*"                  # opening cell pipe
    r"(?:[^|\n]*?\|)?"         # optional style attribute + inner pipe
    r"\s*\d+[A-Za-z]?\s*"      # numeric issue cell value
    r"\|\|"                    # cell separator
    r"[^\[\n]*?"               # any inline markup (e.g. <center>) before
                                # the wikilink — non-greedy, no `[` so we
                                # stop AT the wikilink.
    r"\[\[([^\]\|\n]+)"        # opening wikilink — capture article title
)


# Detect "Cancelled" / "Canceled" markers in a table row's prose.
# Wookieepedia uses the British spelling "Cancelled" but we accept
# both. Plain word-boundary match is enough — table cells with a
# wikilinked publication-date article (e.g. "[[1989]]") still have
# the literal word "Cancelled" alongside.
_CANCELED_MARKER = re.compile(r"\bCancell?ed\b", re.IGNORECASE)


def _extract_table_row_canceled_issues(body: str) -> list[str]:
    """Return the article titles of every prettytable issue row whose
    publication-date cell contains a "Cancelled" / "Canceled" marker.
    Used to populate Series.canceled_issues so missing-issues progress
    doesn't count un-published planned issues against the user.
    Returns first-seen-order, deduplicated."""
    out: list[str] = []
    seen: set[str] = set()
    # Split on row separators (`|-`). The first chunk is the table
    # header; later chunks each represent one row. The split keeps
    # cells joined with `||` inside each chunk.
    for chunk in re.split(r"\n\s*\|-", body):
        if not _CANCELED_MARKER.search(chunk):
            continue
        # Capture the article title from the wikilinked cell — same
        # shape as _TABLE_ROW_ISSUE_RX but applied per-row.
        m = _TABLE_ROW_ISSUE_RX.search(chunk)
        if not m:
            continue
        title = m.group(1).strip()
        low = title.lower()
        if low.startswith(("file:", "image:", "category:")):
            continue
        if low in seen:
            continue
        seen.add(low)
        out.append(title)
    return out


def _extract_table_row_issues(body: str) -> list[str]:
    """Walk an Issues section body for prettytable rows where the
    first cell is an issue number and the next cell is a wikilinked
    article. Captures the article title, skips File:/Category:/Image:
    namespace links. Returns first-seen-order, deduplicated."""
    out: list[str] = []
    seen: set[str] = set()
    for m in _TABLE_ROW_ISSUE_RX.finditer(body):
        title = m.group(1).strip()
        low = title.lower()
        if low.startswith(("file:", "image:", "category:")):
            continue
        if low in seen:
            continue
        seen.add(low)
        out.append(title)
    return out


def _extract_series_issue_titles(body: str, series_article_title: str) -> list[str]:
    """For old-style series articles (Knight Errant, Jedi vs. Sith,
    etc.) the ===Issues=== section is a prettytable where each row
    looks like:
        |style="..."|N||[[Series Name: Arc Name N|''Arc'' N]]||date
    Neither the bullet-list parser nor the Comictable-template parser
    matches. We extract every wikilink in `body` whose article title
    starts with the series base name and ends with a digit — that
    catches actual issue articles ("Knight Errant: Aflame 1") while
    excluding arc-name headers ("Aflame"), TPB references ("Star
    Wars: Knight Errant Volume 1: Aflame"), file refs, and dates.

    The base name is derived from the article title by stripping
    common Wookieepedia decorations ("Star Wars:" prefix, "(comic
    series)" suffix). Match is case-insensitive on the base.
    """
    if not body or not series_article_title:
        return []
    base = re.sub(r"^Star\s+Wars\s*:\s*", "", series_article_title,
                  flags=re.IGNORECASE).strip()
    base = re.sub(r"\s*\([^)]+\)\s*$", "", base).strip()
    if not base:
        return []
    pattern = re.compile(
        r"\[\["
        + re.escape(base)
        + r"(?::[^\]\|\n]*?)?\s+\d+[A-Za-z]?"
        + r"\]\]"                # close, no display-text pipe
        + r"|\[\["                # OR
        + re.escape(base)
        + r"(?::[^\]\|\n]*?)?\s+\d+[A-Za-z]?\|",  # close-then-pipe
        re.IGNORECASE,
    )
    # The regex above is awkward; use a simpler one with a single
    # capture group:
    pattern = re.compile(
        r"\[\[(" + re.escape(base) + r"(?::[^\]\|\n]*?)?\s+\d+[A-Za-z]?)(?:\||\])",
        re.IGNORECASE,
    )
    out: list[str] = []
    seen: set[str] = set()
    for m in pattern.finditer(body):
        title = m.group(1).strip()
        low = title.casefold()
        if low in seen:
            continue
        seen.add(low)
        out.append(title)
    return out


def _extract_numbered_volume_links(wikitext: str) -> list[str]:
    """Find wikitable rows of the shape `N. [[Article]]` and return
    each Article in first-seen order. De-duplicates so an article
    appearing in multiple table rows (rare but possible) lists once."""
    out: list[str] = []
    seen: set[str] = set()
    for m in _NUMBERED_VOLUME_RX.finditer(wikitext):
        title = m.group(1).strip()
        low = title.lower()
        if low.startswith(("file:", "image:", "category:")):
            continue
        if title in seen:
            continue
        seen.add(title)
        out.append(title)
    return out
_NEXT_HEADING_OR_TABLE_END = re.compile(
    r"^(?:={2,3}[^=]|\{\{Comictable-end)", re.MULTILINE
)
_LINK_ARTICLE = re.compile(r"\[\[([^\]\|]+)")
_STORYCITE = re.compile(r"\{\{StoryCite\b([^}]*)\}\}")


# {{Tales|N|Story title (...)}} — shorthand template for stories
# published in Star Wars Tales N. The third positional argument may
# carry parenthetical disambiguation like "(comic story)" which we
# strip — it's only useful for resolving the story article and we
# don't fetch it. First capture is the issue number, second the
# (cleaned) story title.
_TALES_TEMPLATE_RX = re.compile(
    r"\{\{Tales\s*\|\s*(\d+)\s*\|\s*([^}|]+?)\s*(?:\|[^}]*)?\}\}",
    re.IGNORECASE,
)


def _extract_tales_template(line: str) -> tuple[Optional[str], Optional[str]]:
    """Return (story, book) for a `{{Tales|N|Title}}` line, or
    (None, None) when no template is present. The book reference is
    synthesised as "Star Wars Tales N" — that's the canonical
    Wookieepedia issue article."""
    m = _TALES_TEMPLATE_RX.search(line)
    if not m:
        return None, None
    issue_n = m.group(1).strip()
    story = m.group(2).strip()
    # Strip a trailing "(comic story)" disambiguator if present —
    # it's just a wiki-side namespace hint, not part of the title.
    story = re.sub(r"\s*\(comic story\)\s*$", "", story, flags=re.IGNORECASE)
    return story, f"Star Wars Tales {issue_n}"


# Story-in-book reference using em-dash separator:
#   "Story Title" &mdash; ''[[Book Reference]]''
#   Introduction comic from ''[[Star Wars Tales 4]]''
# Used on Wookieepedia for short-story entries that don't fit the
# {{StoryCite}} / {{Tales}} template shape. Detect by scanning a
# bullet line for either an explicit em-dash / "&mdash;" separator
# or a leading "from " marker, then capture the LAST wikilink
# after that point — that's the book article.
_MDASH_BOOK_RX = re.compile(
    r"(?:&mdash;|—|\bfrom\b)\s*'*\[\[([^\]\|\n]+)",
    re.IGNORECASE,
)


def _extract_mdash_story_ref(line: str) -> tuple[Optional[str], Optional[str]]:
    """For lines like `"[[Nomad]] Chapter One" &mdash; ''[[Star Wars
    Tales 21]]''`, return (story_label, book_reference). The
    story is the cleaned text BEFORE the separator; the book is the
    article title of the wikilink after it.

    Returns (None, None) when the pattern isn't present.
    """
    m = _MDASH_BOOK_RX.search(line)
    if not m:
        return None, None
    book = m.group(1).strip()
    # Anything before the separator is the story-side text. Pull a
    # cleaned label out for display. We strip wikilinks down to
    # display text, ditch italic markers + leading quotation marks.
    pre = line[: m.start()]
    pre = _LINK_PIPE.sub(r"\2", pre)
    pre = _LINK_PLAIN.sub(r"\1", pre)
    pre = _BOLD_ITALIC.sub("", pre)
    pre = pre.strip().strip("\"'“”").strip()
    return (pre or None), book


def _extract_storycite_parts(line: str) -> tuple[Optional[str], Optional[str]]:
    """Return `(story, book)` extracted from a
    `{{StoryCite|story=…|book=…}}` template, or `(None, None)` if no
    template is present on this line. The two halves carry different
    information:
      - `story` is the short-story title (display-friendly, often not
        a wiki article in its own right).
      - `book` is the parent issue article title (e.g. "Pizzazz 1",
        "Star Wars Weekly 60") — that's where series inference picks
        up the underlying magazine / comic series.
    """
    m = _STORYCITE.search(line)
    if not m:
        return None, None
    args = [a.strip() for a in m.group(1).split("|") if a.strip()]
    named: dict[str, str] = {}
    positional: list[str] = []
    for a in args:
        if "=" in a:
            k, _, v = a.partition("=")
            named[k.strip().lower()] = v.strip()
        else:
            positional.append(a)
    story = named.get("story") or (positional[0] if positional else None)
    book = named.get("book") or (positional[1] if len(positional) > 1 else None)
    return story, book


def _extract_storycite_label(line: str) -> Optional[str]:
    """Backward-compat wrapper: return whichever of story/book is set,
    preferring story (same shape `parse_entries` and existing callers
    expect)."""
    story, book = _extract_storycite_parts(line)
    return story or book


def _extract_bullet_targets(body: str) -> list[str]:
    """Walk a wikitext block of bullet lines and return a usable
    target string per bullet — preferring (in order):
        1. the article title from a `[[Foo|Bar]]` / `[[Foo]]` wikilink;
        2. the `story=` (or `book=`) field of a `{{StoryCite|…}}` template;
        3. the cleaned plain-text rendering of the line.

    Handles nested lists, where issues sit one level below a
    sub-series / sub-section header. Both nesting conventions occur:

        *Original series                 ← `*` header
        **[[Issue 1]]                    ← `**` issue
        **[[Issue 2]]

        *''[[Series sub-section]]''       ← `*` header
        :*[[Issue 1]]                    ← `:*` issue
        :*[[Issue 2]]

    A bullet is treated as a group HEADER when the bullet directly
    after it is nested DEEPER (more `:`/`*` markers). Only leaf
    bullets — the trackable issues — are returned. A flat single-
    level list has no headers, so every bullet is kept.
    """
    # Parse each bullet line into (depth, line). Depth = the length
    # of the leading `[:*]+` run, so `*`→1, `**`/`:*`→2, `:**`→3.
    bullets: list[tuple[int, str]] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        # Bullet prefixes can mix `:` (indent) and `*` (bullet marker).
        # Require at least one `*` so plain definition-list indents
        # like `:foo` don't get picked up.
        m = re.match(r"^([:*]+)\s*", line)
        if not m or "*" not in m.group(1):
            continue
        bullets.append((len(m.group(1)), line))

    # Drop group headers: a bullet whose immediate successor is
    # nested deeper. Everything else is a leaf = a real entry.
    chosen: list[str] = [
        line
        for i, (depth, line) in enumerate(bullets)
        if not (i + 1 < len(bullets) and bullets[i + 1][0] > depth)
    ]
    out: list[str] = []
    for raw in chosen:
        line = re.sub(r"^[:*]+\s*", "", raw)
        # Story-in-book references take priority over the bare
        # wikilink fallthrough — they carry the BOOK article
        # explicitly, which is what series inference needs.
        # Detection order matters: try templated forms before the
        # plain em-dash heuristic (which has more false-positive
        # risk on unrelated lines).
        story, book = _extract_tales_template(line)
        if story is None and book is None:
            story, book = _extract_storycite_parts(line)
        if story is None and book is None:
            # Em-dash / "from" separator only counts when the line
            # actually has a wikilink after the separator; the
            # _MDASH_BOOK_RX inside the helper enforces that.
            story, book = _extract_mdash_story_ref(line)

        if story or book:
            # Emit ONE line combining both halves using trailing-
            # paren syntax: `"{story} ({book})"`. parse_entries
            # downstream regex-matches " (X)$" to extract the book
            # reference. Parens are safer than em-dash separators
            # (real article titles like "Legacy — War 1" contain
            # em-dashes and would otherwise get mis-split).
            if story and book:
                out.append(f"{story} ({book})")
            elif book:
                out.append(book)
            elif story:
                out.append(story)
            continue

        # Plain wikilink fallthrough — last so the typed extractors
        # above get first dibs on lines that have both prose +
        # a wikilink (e.g. `"Story" — ''[[Book]]''` where the
        # first wikilink is just a concept reference).
        link = _LINK_ARTICLE.search(line)
        if link:
            out.append(link.group(1).strip())
            continue
        cleaned = _clean(line)
        if cleaned:
            out.append(cleaned)
    return out


def _section_body(wikitext: str, header_re: re.Pattern[str]) -> Optional[str]:
    """Return the wikitext between the first match of `header_re` and the
    next heading (any depth) or end-of-table marker. None if no match."""
    m = header_re.search(wikitext)
    if not m:
        return None
    body = wikitext[m.end():]
    nxt = _NEXT_HEADING_OR_TABLE_END.search(body)
    if nxt:
        body = body[: nxt.start()]
    return body


def _extract_section_bullets(wikitext: str, header_re: re.Pattern[str]) -> list[str]:
    """Bullet-list parser for a section starting at the first match of
    `header_re` and ending at the next heading. Uses the same shared
    bullet-target logic as the series and contents parsers."""
    body = _section_body(wikitext, header_re)
    if body is None:
        return []
    return _extract_bullet_targets(body)


def _extract_comictable_issues(body: str) -> list[str]:
    """Walk every top-level `{{Comictable-issue|N|[[Article|...]]|...}}`
    invocation in `body` and return the article title from each row.

    Modern Wookieepedia series articles list their issues in this template
    rather than a bullet list. The template's second positional arg is the
    title cell; the first wikilink inside it points at the issue's article.
    """
    titles: list[str] = []
    i = 0
    needle = "{{Comictable-issue|"
    while True:
        start = body.find(needle, i)
        if start == -1:
            break
        depth = 1
        j = start + len(needle)
        while j < len(body) - 1 and depth:
            if body[j:j + 2] == "{{":
                depth += 1; j += 2
            elif body[j:j + 2] == "}}":
                depth -= 1; j += 2
            else:
                j += 1
        inner = body[start + 2:j - 2]  # strip leading '{{' and trailing '}}'
        # _split_top_level_params returns ['Comictable-issue', N, title_cell, …].
        params = _split_top_level_params(inner)
        if len(params) >= 3:
            title_cell = params[2]
            link = _LINK_ARTICLE.search(title_cell)
            if link:
                titles.append(link.group(1).strip())
        i = j
    return titles


def _extract_contents_section(wikitext: str) -> list[str]:
    """Parse the `==Contents==` (or equivalent) bullet list on a trade
    article. Each bullet typically wikilinks to a single-issue article;
    `{{StoryCite|story=…}}` templates are recognised so short stories
    don't get silently dropped.

    Newer Marvel epic-style volumes (e.g. *Darth Vader Vol. 5 — The
    Shadow's Shadow*) list their collected issues as a `<gallery>`
    block inside `==Contents==` instead of a bullet list. When the
    bullet parser comes up empty we fall back to gallery extraction,
    scoped to the section body so unrelated cover galleries elsewhere
    on the page can't leak in.
    """
    items = _extract_section_bullets(wikitext, _CONTENTS_HEADER)
    if items:
        return items
    body = _section_body(wikitext, _CONTENTS_HEADER)
    if body:
        return _extract_gallery_links(body)
    return []


# TPB-series articles like Epic Collection, Star Wars Omnibus, and
# Modern Era list their member volumes inside `<gallery>` blocks
# (typically under ==Media==/===Legends===/===Canon=== subheadings)
# rather than bullet lists. Each gallery line is:
#   File:CoverArt.png|''[[Article Title|Display Text]]''<br />...
# The first wikilink on the line is the article we want; subsequent
# wikilinks are dates / authors / footnote refs we should ignore.
_GALLERY_BLOCK = re.compile(
    r"<gallery\b[^>]*>(.*?)</gallery>", re.DOTALL | re.IGNORECASE
)


def _extract_gallery_links(wikitext: str) -> list[str]:
    """Pull the first wikilinked article title from each line inside
    every `<gallery>` block in `wikitext`. De-duplicates while
    preserving first-seen order so a volume that appears in both
    ===Legends=== and ===Canon=== galleries doesn't show up twice.
    Lines whose first wikilink points at a `File:` / `Image:` asset
    are skipped — those are the gallery's image declarations, not
    article links."""
    out: list[str] = []
    seen: set[str] = set()
    for block in _GALLERY_BLOCK.finditer(wikitext):
        body = block.group(1)
        for raw in body.splitlines():
            line = raw.strip()
            if not line:
                continue
            # First wikilink on the line — that's the article title in
            # the gallery convention `File:X.png|''[[Article|...]]''`.
            m = _LINK_ARTICLE.search(line)
            if not m:
                continue
            title = m.group(1).strip()
            # Defensive: a malformed line might wikilink the image
            # itself. Skip namespace prefixes that aren't articles.
            low = title.lower()
            if low.startswith(("file:", "image:", "category:")):
                continue
            if title in seen:
                continue
            seen.add(title)
            out.append(title)
    return out


# ==Cover gallery== / ==Covers== headings hold cover-art variants —
# their <gallery> blocks are decorative, never an issue/volume list.
_COVER_GALLERY_HEADER = re.compile(
    r"^={2,4}\s*(?:cover\s+gallery|covers?)\s*={2,4}\s*$",
    re.MULTILINE | re.IGNORECASE,
)


def _strip_cover_gallery_sections(wikitext: str) -> str:
    """Remove every ==Cover gallery== / ==Covers== section (heading +
    body) from `wikitext`.

    A whole-document `<gallery>` scan would otherwise mistake a
    wikilinked caption inside a cover gallery — e.g.
    `File:X.jpg|[[Marvel Comics|Marvel]] Legends Epic Collection cover`
    — for an issue, returning a bogus "Marvel Comics" entry. The
    real issue list lives in ==Contents== / ==Issues==; cover
    galleries must not shadow it.
    """
    while True:
        m = _COVER_GALLERY_HEADER.search(wikitext)
        if not m:
            return wikitext
        rest = wikitext[m.end():]
        nxt = _NEXT_HEADING_OR_TABLE_END.search(rest)
        end = m.end() + nxt.start() if nxt else len(wikitext)
        wikitext = wikitext[: m.start()] + wikitext[end:]


# A `==Cover gallery==` body holds `<gallery>...</gallery>` blocks
# whose lines are `File:NNN.ext|caption wikitext`. The caption may
# contain wikilinks and emphasis (`''McNiven'' cover by [[Steve McNiven]]`)
# which `_clean` flattens. Order matters — we preserve the gallery's
# top-to-bottom order so the first entry is what the article author
# considers the "primary" variant.
_GALLERY_LINE_RX = re.compile(r"^\s*File:([^\s|]+)\s*(?:\|(.*))?$")


def _extract_cover_gallery(wikitext: str) -> list[dict[str, str]]:
    """Return ``[{"label", "filename"}, ...]`` for every entry in the
    article's ``==Cover gallery==`` / ``==Covers==`` sections.

    Labels come from each gallery line's caption — wikilinks /
    emphasis stripped via `_clean`. Filenames stay raw so callers
    can resolve them to full URLs via `_resolve_image_url`. An
    article with no cover gallery section returns ``[]``.
    """
    out: list[dict[str, str]] = []
    # Walk every cover-gallery section in the article and pull each
    # File: line out of its <gallery> blocks.
    pos = 0
    while True:
        m = _COVER_GALLERY_HEADER.search(wikitext, pos)
        if not m:
            break
        rest = wikitext[m.end():]
        nxt = _NEXT_HEADING_OR_TABLE_END.search(rest)
        section_end = m.end() + (nxt.start() if nxt else len(rest))
        section = wikitext[m.end():section_end]
        pos = section_end
        # Pull every <gallery>...</gallery> inside the section.
        for gm in re.finditer(r"<gallery[^>]*>(.*?)</gallery>", section, re.DOTALL | re.IGNORECASE):
            for line in gm.group(1).splitlines():
                hit = _GALLERY_LINE_RX.match(line)
                if not hit:
                    continue
                filename = hit.group(1).strip()
                caption_raw = (hit.group(2) or "").strip()
                label = _clean(caption_raw) if caption_raw else filename
                if filename:
                    out.append({"label": label or filename, "filename": filename})
    return out


def _split_multivalue(raw: str) -> list[str]:
    """Wookieepedia uses bullets, newlines, and the rare comma to list
    multiple values inside one infobox field. _clean already stripped the
    bullet markers, so split on newlines first; fall back to commas only if
    we ended up with a single line."""
    lines = [s.strip() for s in raw.split("\n") if s.strip()]
    if len(lines) > 1:
        return lines
    if lines and "," in lines[0]:
        return [s.strip() for s in lines[0].split(",") if s.strip()]
    return lines


_APP_HEADING_RE = re.compile(r"==\s*Appearances\s*==", re.IGNORECASE)
_NEXT_LV2_RE = re.compile(r"\n==[^=].*?==", re.DOTALL)
_CHARS_HEADING_RE = re.compile(
    r"={3,}\s*Characters?\s*={3,}\s*(.*?)(?:={3,}\s*\w|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_WIKILINK_RE = re.compile(r"\[\[([^\]\|\n]+?)(?:\|([^\]\n]+?))?\]\]")
_NON_CHARACTER_PREFIXES = ("File:", "Category:", "Image:")


def _extract_appearances_characters(wikitext: str, *, limit: int = 30) -> list[str]:
    """Return character names from the `==Appearances==` section of an
    article. Prefers a `===Characters===` subsection when present; otherwise
    falls back to the whole Appearances block.

    Captures `[[Foo]]` and `[[Foo|Bar]]` (where Bar is the display text).
    Strips obvious non-character links (Files, Categories) and parenthetical
    disambiguators handled later by the auto-tagger.
    """
    if not wikitext:
        return []
    m = _APP_HEADING_RE.search(wikitext)
    if not m:
        return []
    after = wikitext[m.end():]
    # Bound at the next level-2 heading.
    end_match = _NEXT_LV2_RE.search(after)
    section = after[: end_match.start()] if end_match else after

    chars_match = _CHARS_HEADING_RE.search(section)
    target = chars_match.group(1) if chars_match else section

    seen: set[str] = set()
    out: list[str] = []
    for link, display in _WIKILINK_RE.findall(target):
        name = (display or link).strip()
        if not name or any(name.startswith(p) for p in _NON_CHARACTER_PREFIXES):
            continue
        # Drop numeric-only links (asterisk lists sometimes contain them).
        if name.isdigit():
            continue
        # De-dup case-insensitively but keep the first-seen casing.
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= limit:
            break
    return out


async def _candidate_from_title(title: str) -> Optional[LookupCandidate]:
    parsed = await _parse_page(title)
    if not parsed:
        return None
    wikitext = (parsed.get("wikitext") or {}).get("*") or ""
    fields = _find_infobox(wikitext)
    if not fields:
        return None

    # Generic `{{Book}}` infoboxes are also used for prose novels — only
    # accept them when categories prove the article is a comic-format
    # release (graphic novel / TPB / omnibus).
    if fields.get("__template__", "").lower() == "book":
        if not _looks_like_comic_book_article(wikitext):
            return None

    cover_url: Optional[str] = None
    image_field = fields.get("image")
    if image_field:
        filename = _strip_filename(image_field)
        if filename:
            try:
                cover_url = await _resolve_image_url(filename)
            except Exception:
                cover_url = None

    creators: list[CreatorRef] = []
    for role in (
        "writer", "author",
        "penciller", "illustrator",
        "inker", "letterer", "colorist", "cover artist", "editor",
    ):
        raw_value = fields.get(role, "")
        if not raw_value:
            continue
        for name in _split_multivalue(raw_value):
            creators.append(CreatorRef(name=name, role=role))

    isbn = fields.get("isbn") or ""
    isbn_digits = "".join(ch for ch in isbn if ch.isdigit())

    upc_raw = fields.get("upc") or ""
    upc_digits = "".join(ch for ch in upc_raw if ch.isdigit()) or None

    page_count_raw = fields.get("pages") or fields.get("page count") or ""
    page_count_match = re.search(r"\d+", page_count_raw)
    page_count = int(page_count_match.group()) if page_count_match else None

    issue_number = _first_line(fields.get("issue"))

    # Single-value text fields can carry multi-value blobs when an infobox
    # uses `<br>` / bullets to record re-launches or alt-titles. Take the
    # first non-empty line so the saved Series / Comic carry a clean,
    # single-line name regardless of the upstream wiki shape.
    title_clean = _first_line(fields.get("title")) or parsed.get("title") or title
    # Splice the article's year disambiguator into the displayed title
    # when the infobox `title=` field omits it. Wookieepedia uses
    # `(YYYY)` in the article slug whenever distinct works share a
    # name (e.g. `Revelations (2022) 1` vs `Revelations (2023) 1`,
    # `Star Wars (2015) 1` vs `Star Wars (2020) 1`). Without this
    # the two end up as identical "Revelations 1" / "Star Wars 1"
    # rows in the library.
    article_title_used = parsed.get("title") or title
    title_clean = _splice_year_disambiguator(title_clean, article_title_used)
    # Prefer the deepest-nested wikilinked entry from the RAW series
    # field — that's the specific comic series. Fall back to the
    # cleaned first-line value if the raw form has no usable bullets
    # (older articles with a plain string).
    series = (
        _pick_specific_series(fields.get("__series_raw__"))
        or _first_line(fields.get("series"))
    )

    # Marvel reprint-line sub-imprint detection: Epic Collection
    # (TPB-format) and Marvel Omnibus (hardcover format) both have
    # umbrella Wookieepedia articles with Legends/Canon gallery
    # sections. Detecting the sub-imprint from the article-title
    # prefix lets us:
    #   - display a meaningful series name in the library (instead of
    #     the bland "Epic Collection" or whatever the singles series
    #     happens to be)
    #   - point auto-link / refresh at the umbrella article with the
    #     right section anchor so progress lists only the matching
    #     volumes (Legends vs Canon are kept separate).
    series_article_id: Optional[str] = None
    art_title = parsed.get("title") or title
    sub = (
        _detect_epic_collection_subimprint(art_title)
        or _detect_marvel_omnibus_subimprint(art_title)
    )
    if sub:
        series, series_article_id = sub
    # Some infoboxes (notably `{{ComicStory}}`) point `series=` at a
    # SECTION of the series article — `[[Star Wars Rebels Magazine#Comics]]`.
    # Keep the anchored form as the article id (get_series_issues
    # scopes to a `#section` suffix), but strip the anchor off the
    # display name so the Series row reads cleanly.
    if series_article_id is None and series and "#" in series:
        series_article_id = series
        series = series.split("#", 1)[0].strip()
    # One-shots have no numbered series — route them to a synthetic
    # per-franchise one-shot series backed by a Wookieepedia category.
    oneshot = _detect_oneshot_series(wikitext)
    if oneshot:
        series, series_article_id = oneshot
    # Movie-adaptation graphic novels (e.g. the Original / Prequel /
    # Sequel Trilogy GNs) often have an empty `series=` on their article
    # infobox. Wookieepedia groups them all under the
    # "Star Wars Movie Adaptations" umbrella, identified by the
    # `Comic film adaptations` category. When series resolution has
    # found nothing better, route them there so all movie-adaptation
    # comics cluster together instead of each spawning a
    # degenerate one-comic series named after the article title.
    if not series:
        film = _detect_movie_adaptation_series(wikitext, art_title)
        if film:
            series, series_article_id = film
    publisher = _first_line(fields.get("publisher"))

    # Trade collections list their contents either inside |issues= on the
    # infobox or, more commonly, in a `==Contents==` (or `==Collects==`)
    # section as a bullet list. Try both.
    # For Trade/Omnibus pages, prefer the ==Contents== bullet list over
    # the infobox `issues=` field. The infobox often carries a terse
    # range-summary ("1–50, 0, Handbook") that's useless for tracking;
    # the Contents section lists actual single-issue article titles.
    # Fall back to `issues=` only when the article has no Contents
    # section.
    collected_issues = None
    if fields.get("__template__", "").lower() in ("comiccollection", "graphicnovel"):
        items: list[str] = _extract_contents_section(wikitext)
        if not items:
            issues_raw = fields.get("issues") or ""
            if issues_raw:
                items = _split_multivalue(issues_raw)
        if items:
            collected_issues = "\n".join(items)

    # Wookieepedia's infobox uses `media type` for the binding kind ("Trade
    # paperback", "Hardcover", "Single issue", "Comic book", "Omnibus", …).
    # `{{ComicBook}}` and `{{GraphicNovel}}` articles almost never carry
    # this field, so fall back to a sensible default by template kind
    # rather than leaving the user staring at an empty Format column.
    fmt = (
        fields.get("media type")
        or fields.get("format")
        or fields.get("type")
        or None
    )
    if fmt is None:
        tpl = fields.get("__template__", "").lower()
        if tpl == "comicbook":
            fmt = "single issue"
        elif tpl == "graphicnovel":
            fmt = "graphic novel"
    language = fields.get("language") or None
    timeline = fields.get("timeline") or None
    era = fields.get("era") or None

    canon = _detect_canon(wikitext)
    description = _extract_lead_paragraph(wikitext)

    arcs: list[str] = []
    arc_raw = fields.get("arc") or fields.get("crossover") or ""
    if arc_raw:
        arcs = _split_multivalue(arc_raw)

    characters = _extract_appearances_characters(wikitext)

    # Variant covers from the article's ==Cover gallery==. Resolve each
    # File:NNN to a full URL in parallel so even an issue with 17
    # variants (e.g. WOTBH 5) doesn't serially block on Wookieepedia.
    # All image URL lookups go through `_resolve_image_url` which
    # hits MetadataCache, so subsequent loads are free.
    cover_variants: list[dict[str, str]] = []
    gallery = _extract_cover_gallery(wikitext)
    if gallery:
        import asyncio as _asyncio
        urls = await _asyncio.gather(
            *(_resolve_image_url(entry["filename"]) for entry in gallery),
            return_exceptions=True,
        )
        for entry, url in zip(gallery, urls):
            if isinstance(url, Exception) or not url:
                continue
            cover_variants.append({"label": entry["label"], "url": url})

    return LookupCandidate(
        source=SOURCE,
        source_id=title,  # article title is the natural id
        title=title_clean,
        series=series,
        issue_number=issue_number,
        publisher=publisher,
        cover_date=_parse_date(fields.get("release date") or ""),
        description=description,
        cover_url=cover_url,
        isbn_13=isbn_digits if len(isbn_digits) == 13 else None,
        isbn_10=isbn_digits if len(isbn_digits) == 10 else None,
        upc=upc_digits,
        page_count=page_count,
        creators=creators,
        format=fmt,
        language=language,
        collected_issues=collected_issues,
        series_article_id=series_article_id,
        timeline=timeline,
        era=era,
        canon=canon,
        story_arcs=arcs,
        characters=characters,
        cover_variants=cover_variants,
        raw=fields,
    )


async def _search_for_candidates(query: str, limit: int = SEARCH_LIMIT) -> list[LookupCandidate]:
    hits = await _search_titles(query, limit=limit)
    candidates: list[LookupCandidate] = []
    for hit in hits:
        title = hit.get("title")
        if not title:
            continue
        cand = await _candidate_from_title(title)
        if cand is None:
            continue
        # ComicStory articles are parseable (so inference can read
        # their `series=`), but they're short stories, not buyable
        # comics — keep them out of the add/lookup picker.
        if (cand.raw or {}).get("__template__", "").lower() == "comicstory":
            continue
        candidates.append(cand)
    return candidates


async def search_isbn(isbn: str) -> list[LookupCandidate]:
    return await _search_for_candidates(isbn)


async def search_upc(upc: str) -> list[LookupCandidate]:
    return await _search_for_candidates(upc)


async def search_text(query: str) -> list[LookupCandidate]:
    """Free-text search across Wookieepedia article titles + content. Pulls
    up to `TEXT_SEARCH_LIMIT` hits and resolves each to a LookupCandidate
    via the same infobox parser used by ISBN/UPC lookups. Articles without
    a recognisable comic infobox are dropped silently."""
    return await _search_for_candidates(query, limit=TEXT_SEARCH_LIMIT)


async def get_article(title: str) -> Optional[LookupCandidate]:
    return await _candidate_from_title(title)


async def get_series_canceled_issues(article_title: str) -> list[str]:
    """Return the article titles of issues flagged as Cancelled /
    Canceled in this series article's Issues section. Used to mark
    a subset of `expected_issues` as not-published so the missing-
    issues progress bar doesn't count them against the user.
    Empty list when no canceled-row markers are found."""
    # Strip optional `#section` anchor — same convention as
    # get_series_issues.
    section_anchor: Optional[str] = None
    if "#" in article_title:
        article_title, section_anchor = article_title.split("#", 1)
    parsed = await _parse_page(article_title)
    if not parsed:
        return []
    wikitext = (parsed.get("wikitext") or {}).get("*") or ""
    body = wikitext
    if section_anchor:
        section_re = re.compile(
            r"^={2,4}\s*" + re.escape(section_anchor) + r"\s*={2,4}\s*$",
            re.MULTILINE | re.IGNORECASE,
        )
        scoped = _section_body(wikitext, section_re)
        if scoped is not None:
            body = scoped
    issues_section = _section_body(body, _SERIES_ISSUES_HEADERS)
    if issues_section is not None:
        body = issues_section
    return _extract_table_row_canceled_issues(body)


async def get_series_issues(article_title: str) -> list[str]:
    """Fetch the issue (or volume) list off a *series* article,
    de-duplicated while preserving first-seen order.

    De-dup is applied here (rather than in each extractor) so every
    return path is covered. It matters because some Wookieepedia
    issue tables list the same issue more than once — e.g.
    *Star Wars Adventures* 14–18 appear under both the Vol. 6 and
    Vol. 7 `{{Comictable-issue}}` groupings, and `_extract_comictable_issues`
    faithfully emits each row. Storing the duplicates would inflate
    the series' expected-issue count and double-count trade matches.
    """
    issues = await _get_series_issues_raw(article_title)
    seen: set[str] = set()
    deduped: list[str] = []
    for title in issues:
        if title in seen:
            continue
        seen.add(title)
        deduped.append(title)
    return deduped


async def _get_series_issues_raw(article_title: str) -> list[str]:
    """Fetch the issue (or volume) list off a *series* article.

    `article_title` may optionally carry a `#SectionName` suffix to
    scope gallery extraction to one ===SectionName=== subheading
    inside the article. Used for Epic Collection sub-imprints, where
    one umbrella wiki article contains separate ===Legends=== and
    ===Canon=== galleries we want to read as distinct series.

    Strategy, in order:
      1. ==Issues== / ===Issues=== (with "List of" / "Single" aliases).
         Inside, prefer the modern `{{Comictable-issue|…}}` template
         shape (nested under ==Media== on newer articles); fall back to
         a plain bullet list for older articles.
      2. ==Volumes== / ==Editions== / ==Trade paperbacks== etc. for
         TPB-series articles like "Epic Collection" or "Marvel
         Omnibus", which list their member volumes under those
         headings instead of an "Issues" section.
      3. ==Contents== section as a last resort (mostly for individual
         trade articles, not series).

    Returns the article titles of every entry, in upstream order.
    Empty list if the article doesn't exist or has no recognisable
    section.
    """
    # Category-backed series: one-shot "series" are synthesised from a
    # Wookieepedia category ("Category:Star Wars: The High Republic
    # one-shot comics") rather than a series article — their issue
    # list IS the category's members.
    if article_title.startswith("Category:"):
        return await list_category_members(article_title, member_type="page")

    # Strip the optional section anchor before fetching the page.
    section_anchor: Optional[str] = None
    if "#" in article_title:
        article_title, section_anchor = article_title.split("#", 1)

    parsed = await _parse_page(article_title)
    if not parsed:
        return []
    wikitext = (parsed.get("wikitext") or {}).get("*") or ""

    # Section anchor restricts gallery extraction to the matching
    # ===Section=== subheading body. Galleries outside that scope are
    # ignored — that's how we separate Legends vs Canon EC volumes
    # without polluting either list.
    if section_anchor:
        section_re = re.compile(
            r"^={2,4}\s*" + re.escape(section_anchor) + r"\s*={2,4}\s*$",
            re.MULTILINE | re.IGNORECASE,
        )
        section_body = _section_body(wikitext, section_re)
        if section_body is not None:
            items = _extract_gallery_links(section_body)
            if items:
                return items
            items = _extract_numbered_volume_links(section_body)
            if items:
                return items
            items = _extract_bullet_targets(section_body)
            if items:
                return items
        # If the section was named but empty/missing, fall through to
        # the unscoped paths below as a best-effort instead of
        # surfacing a hard error.

    # Path 1: single-issue series.
    body = _section_body(wikitext, _SERIES_ISSUES_HEADERS)
    if body is not None:
        items = _extract_comictable_issues(body)
        if items:
            return items
        items = _extract_bullet_targets(body)
        if items:
            return items
        # Old-style prettytable Issues section — Knight Errant,
        # Jedi vs. Sith, and friends. Filter wikilinks whose article
        # title starts with the series base name and ends in a digit.
        items = _extract_series_issue_titles(body, article_title)
        if items:
            return items
        # Generic prettytable rows: `|N||[[Article|...]]`. Catches
        # series whose issue articles don't follow the
        # `<series base> <number>` shape — Darth Maul (2000) has
        # `(2000)` mid-title, Jedi (one-shots) has no trailing
        # number, Blood of the Empire uses "Act N: Subtitle".
        items = _extract_table_row_issues(body)
        if items:
            return items

    # Path 2: TPB / omnibus / epic-collection series. Volumes are
    # listed under ==Volumes== / ==Editions== / ==Installments== etc.
    # Try the three common shapes in turn: plain bullet list (typical
    # old-style articles), then a numbered prettytable (Star Wars
    # Omnibus), then a <gallery> block scoped to the section
    # (Epic Collection's ===Legends===/===Canon=== subheadings live
    # under ==Media==, so a section-scoped gallery search wins when
    # the Volumes heading is present).
    body = _section_body(wikitext, _SERIES_VOLUMES_HEADERS)
    if body is not None:
        items = _extract_bullet_targets(body)
        if items:
            return items
        items = _extract_numbered_volume_links(body)
        if items:
            return items
        items = _extract_gallery_links(body)
        if items:
            return items

    # Path 2.5: Comictable rows ANYWHERE in the wikitext, not just
    # inside an ==Issues== section. Articles like "Star Wars:
    # Shadows of the Empire (comic series)" put their Comictable-
    # issue list directly inside ==Media== with no Issues subheader,
    # so the section-scoped path above misses them.
    items = _extract_comictable_issues(wikitext)
    if items:
        return items

    # Path 3: gallery-based articles that DON'T put their galleries
    # under a Volumes-style heading (Epic Collection puts them under
    # ==Media==/===Legends===/===Canon=== with no top-level Volumes
    # section). Scan every gallery block in the whole wikitext —
    # minus ==Cover gallery== sections, whose decorative galleries
    # would otherwise shadow a real ==Contents== issue list.
    gallery_items = _extract_gallery_links(
        _strip_cover_gallery_sections(wikitext)
    )
    if gallery_items:
        return gallery_items

    # Path 4: numbered-table TPB-series articles without a Volumes
    # heading (Star Wars Omnibus uses ===Installments=== which IS in
    # _SERIES_VOLUMES_HEADERS now, but keep the whole-doc fallback
    # for variants we haven't catalogued).
    numbered_items = _extract_numbered_volume_links(wikitext)
    if numbered_items:
        return numbered_items

    # Path 5: trade-issue contents fallback.
    return _extract_contents_section(wikitext)
