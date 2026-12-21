# Series

A **Series** in Longbox is a parent row that owns:
- a `name` (string, free-form, normalized for dedup)
- an optional `publisher_id`
- optional `source` + `source_id` for refreshing the expected-issues list
- optional `expected_issues` — newline-joined article titles, used to
  compute owned-vs-missing completion progress
- optional `canceled_issues` — a sub-list of `expected_issues` for
  issues that the wiki flags as cancelled (e.g. Star Wars 3-D #4–7).
  Rendered separately on the series page and subtracted from the
  progress denominator so a series with no PUBLISHED gaps reads as 100%.

Every Comic optionally points at a Series via `series_id` (nullable, so
one-shots without a parent series are allowed). It can also belong to
**additional** series via the `ComicSeries` link table — see
[multi-series links](#multi-series-links) below.

## `/series` browse page

Top-nav **Series**. Card grid of every series in your collection with:

- **Cover collage**: up to 4 owned-comic covers per series in a 2×2
  grid. 1 cover fills the tile, 2 split horizontally, 3 use one big +
  two small, 4+ fall back to the clean 2×2.
- **Name** (2-line clamp)
- **Progress** — "Complete, 53 issues", or "68 of 80 issues" with a bar when an
  issue list exists; otherwise the number of comics

Same **Filters** panel, filter tags and **Show more** as `/library`. Sort by
name, number of comics, completeness or date added.

## `/series/{id}` detail page

Top: series name, publisher and a sentence such as "You own 68 of 80, missing
33–43 and Annual 3." Then two tabs:

- **My books** — your books in issue order, each with the issues it covers
  ("Issues 1–14"). Every run of missing issues gets one empty slot where the
  book would stand. Annuals and one-shots follow the numbered run; books
  outside the issue list come last under "Also in this series".
- **Issue checklist** — every number: filled ones link to the book that has
  them, dashed ones are missing. Specials and canceled issues are listed
  below. The list is **de-duplicated and naturally sorted**, because
  Wookieepedia sometimes lists an issue twice and orders rows by collection.

**Update, merge or delete this series** at the bottom of the page (also under
**More**) holds:

- **Refresh from source** — (re)pull the issue list from Wookieepedia /
  ComicVine / Metron. The source is remembered, so next time is one click.
- **Merge into another series** — moves every comic to the series you pick,
  fills in source and issue list if that one had none, and deletes this row.
  Same-name rows are merged automatically at startup; this is for the rest.
- **Delete series** — your comics stay in the library.

## Source-aware refresh

The refresh form has three source options:
- **Wookieepedia** — pass the article title (e.g.
  `Star Wars: Knights of the Old Republic`).
- **ComicVine** — pass the numeric volume id (the number in
  `/volume/4050-NN/` URLs).
- **Metron** — pass the numeric series id.

Each fetcher returns the list of expected issue article titles. The
detail page recomputes owned-vs-missing against the comics in that
series — primary FK PLUS multi-series membership via `ComicSeries`.
Owned comics match in **two passes** so one physical comic can only
satisfy ONE expected entry as a single (the trade-credit pass is
independent and CAN serve many entries per trade):

**Pass A — direct source_id match.**
`Comic.source_id == expected article title`. Each matched comic is
consumed.

**Pass B — trailing-digit fallback** (only against unconsumed comics).
The trailing integer of the expected article title matches
`Comic.issue_number`. This handles legacy comics that pre-date source
linking and CSV-imported comics whose source_id was a guess.

**Trade credit (independent).** The comic's `collected_issues` covers
the expected article. This uses the `coverage_titles` set computed
from a comic's collected_issues blob, which includes story-half
attributions for combined `"Story (Issue N)"` entries.

The book/whole-issue half of a combined entry is credited **only for
trades LINKED to the series being matched** (`include_books=True`),
not for the whole-library trade pool. The reason is two genuinely
different cases that share the same `"Story (Issue)"` shape:

- A **same-series TPB** — e.g. *Star Wars Adventures, Vol. 6: Flight
  of the Falcon* whose Contents list one story per WHOLE issue
  (`Flight of the Falcon, Part 1 (Star Wars Adventures (2017) 14)`).
  The TPB collects the entire issue, so issue 14 counts as owned.
- A **cross-series anthology reprint** — e.g. a Doctor Aphra TPB that
  reprints just one story (`Tall Tales`) from the multi-story one-shot
  *Revelations (2023) 1*. Owning that story does NOT mean you own the
  whole one-shot, so the host book must NOT be marked owned under the
  One-shots umbrella.

Series-linkage is the discriminator: the first is linked to the series
(it's that series' TPB); the second only appears in the whole-library
pool. The `/missing` page uses the coarser "covered anywhere" rule and
credits whole-issue halves unconditionally.

## Series-level dedup

The `_get_or_create_series` helper deduplicates by normalized name
(lowercase, hyphen + whitespace folded), so:

- `Star Wars: Jedi Knights` + Marvel Comics
- `Star Wars: Jedi Knights` + Marvel Worldwide, Incorporated
- `star wars: jedi knights` + (no publisher)

…all collapse to a single row. The dedup probe runs every time a comic
is saved or moved.

A **lifespan backfill** (`backfill_merge_duplicate_series`) also runs
on every cold start to clean up any historical duplicates created
before the dedup probe existed. Idempotent — safe across restarts.

## Auto-prune

When a comic is deleted (or moved to a different series via re-pick /
edit), the previous series is auto-pruned if it just lost its last
comic. The same logic lives in:

- `apply_repick` (re-pick / refresh flows)
- the comic delete endpoint

There's also a manual one-shot **🧹 Prune orphan series** button on
the admin Cleanup section for paranoid sweeps.

## Multi-series links

A Comic can belong to more than one Series at once via the
`ComicSeries` link table. Real examples:

- An **omnibus** collecting issues from KotOR singles AND KotOR: War
  lives in BOTH series so each `/series/{id}` reflects coverage.
- A **reprint TPB** belonging to Epic Collection AND the original
  ongoing series.
- An **event tie-in** showing up under the event series AND under the
  individual ongoing it was published in.

The Comic's `series_id` FK stays the PRIMARY series (one per row).
`ComicSeries` rows capture the extra memberships; exactly one row per
comic carries `is_primary=true` and matches `series_id`.

On the comic detail page the SERIES section lists every membership;
the primary is flagged. On `/comic/{id}` you can attach the comic to
another series via the **+ Add another series** form (live search of
existing series with a find-or-create fallback) and detach via the ✕
on a non-primary chip.

Most multi-series memberships get attached **automatically** when a
trade is saved:
`_attach_inferred_series` walks the comic's `collected_issues`, looks
up each contained issue article on Wookieepedia, and find-or-creates
+ links the canonical series each one belongs to. Synthetic umbrella
series (One-shots, FCBD, Graphic Novels — `source_id` LIKE
`Category:%`) are intentionally skipped here: the umbrella's primary
purpose is grouping standalone one-shots, not collecting every trade
that happens to reprint one.

## Containment

Separate from series membership: `ComicContainment` records "Comic
parent contains Comic child" — e.g. an omnibus comic contains its
constituent TPB comics, which in turn contain their issues. Each
relationship is a single link row with a `position` for ordering.

Both directions render on the comic detail page:
- **This collects** — child comics, with owned/not-owned dots so you
  can see at a glance whether your physical copies cover the whole
  contents.
- **Covered by** — parent comics in your library that list this one as
  a child.
