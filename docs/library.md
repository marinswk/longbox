# Library

`/library` is the main browse view: a wall of covers with title and series
under each. The line above it says how many comics you see ("199 of 359
comics").

## Filters

**Filters** opens a panel (from the right on wide screens, from the bottom on
phones). The list changes while you tick; **Show N comics** closes the panel.
Every filter in use also shows as a tag above the covers: tap a tag to remove
it, or **Clear all**.

| Filter | Type | Notes |
|---|---|---|
| Search | substring | Matches `Comic.title` and `Series.name`. |
| Also show comics I don't own | checkbox | Books you only track, such as the volumes inside an omnibus. |
| Group by | dropdown | none / series / publisher / year. Affects grid grouping. |
| Fandom | multi-checkbox | Open by default since it's the highest-signal filter. |
| Publisher | multi-checkbox | |
| Series | multi-checkbox + search | |
| Story arc | multi-checkbox + search | |
| Year | multi-checkbox | Sorted newest-first regardless of count. |
| Format | multi-checkbox | trade paperback, hardcover, omnibus, single issue, graphic novel. |
| Continuity | multi-checkbox | canon / legends. |
| Era | multi-checkbox | SW-specific (Imperial / New Republic / etc). |
| Tag | multi-checkbox + search | Has its own filter box because the list can be long. |
| Read status | multi-checkbox | read / reading / unread / dnf. |
| Storage | multi-checkbox | Free-form physical locations. |

Each section is a `<details>` element — collapses on click. Open by
default if any value in that facet is currently selected.

## Sort and "Show more"

The sort box is next to **Filters**. 24 covers load first; **Show more** adds
24. The page address always describes what is on screen (filters, sort, how
many), so opening a comic and going back lands on the same spot, and a link
can be bookmarked.

## Bulk edit

**Select** puts a tick box on every cover. Tick any to get the action bar at
the bottom of the page:

```
[N selected] [Storage] [Format] [Continuity] [Era]
             [Add tags] [Remove tags] [☐ Mark first copy read]
                                              [Cancel] [Delete…] [Apply]
```

What each field does:
- **Storage** — writes to every Copy of each selected comic.
- **Format / Continuity / Era** — overwrites `Comic.format` / `.canon` /
  `.era` on each selected comic.
- **Add tags** — comma- or semicolon-separated. Find-or-create each tag,
  link to every selected comic. Existing tags stay.
- **Remove tags** — same parsing; removes the named tags from every
  selected comic (if present).
- **Mark first copy read** — flips the first not-yet-read copy of each
  comic to `read_status=read, date_read=today`.

Empty fields are no-ops, so you can apply only Storage without
clobbering Format. Click **Apply** → POST → redirect back to whatever
URL you were on (filters preserved).

The checkbox selections survive HTMX grid swaps (filter changes,
pagination) within the same `/library` session.

## Read marks on the covers

The ring on a cover's bottom corner (on a computer it appears when you
point at the cover) marks the comic as read today without opening it. The
tick turns yellow; tap it again to undo. A comic read on an earlier day
shows the tick but can't be undone from here, so its date stays safe: change
it on the comic's page. The books on a series page have the same mark.

## Group by

Setting **Group by = series** turns the flat grid into stacked
sub-grids, one per series, with the series name as a header above each
group. Same for publisher / year.

## URL syntax

Every filter is a query param. Examples:

```
/library?fandom=star+wars&format=trade+paperback
/library?read_status=read&year=2015&year=2024
/library?tag=favorites&group=series
```

Multi-select facets repeat the key (`?year=2015&year=2024`). Anything
that's a dropdown takes the single value.

## Stats integration

Rows on `/stats` are clickable — clicking, say, "Trade Paperback"
under Format takes you to
`/library?format=trade+paperback`. Sentinel labels (`(unset)`,
`unknown`) are non-clickable.
