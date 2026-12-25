# Longbox roadmap

What may come next. Delete an item when it lands: git and the pull requests
keep the history.

```bash
# Run tests
docker build --target test -t longbox-test .
docker run --rm longbox-test
```

---

## What's left

### Medium effort

- [ ] **ComicVine list importer.** Paste a CV list URL → fan out and add
      all. Reuses the CSV-import wizard from step 4 onwards.
- [ ] **Star Wars in-universe timeline page.** Planned design lives at
      [docs/plans/timeline-page.md](docs/plans/timeline-page.md). Not yet
      built; data is already on every comic via `Comic.timeline` /
      `Comic.era`.

### Bigger projects

- [ ] **Auth.** Single-user password (basic-auth) probably enough; multi-tenant
      would be a schema lift.
- [ ] **Public JSON API.** Today there's only a handful of ad-hoc `/api/*`
      endpoints (comics CRUD, export). A proper `/api/v1` surface with a
      shared bearer token would unlock scripting / Home Assistant widgets /
      a future mobile app.
- [ ] **Recommendation rail.** Publisher + era + tag overlap. Data-thin
      until libraries are large.

### Tech debt

- [ ] **Profile `compute_progress`.** Called per-series from `/` and `/stats`.
      Watch for N+1 once libraries grow past ~200 series. Deferred until
      there's real scale to measure against.
- [ ] **Stop bundling tests in runtime image.** `RUN rm -rf /app/app/tests`
      in the runtime stage is a workaround. Cleaner: split the build context
      so the runtime layer never sees them.

### Permanently out of scope (do not implement)

- ~~Wishlist~~ — dropped in migration `0004`. Do not reintroduce.
- ~~Loan tracking~~ — dropped in migration `0003`.
- ~~Pull list~~ — dropped in migration `0004`.
- ~~Cost / value / spend KPIs~~ — explicitly removed earlier.
- ~~Reading the actual files (CBZ/CBR/PDF)~~ — Longbox is a catalog,
  not a reader.
