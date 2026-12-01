# FlightSite — v1 Roadmap

> **Canonical source:** [`planning/roadmap.yaml`](../planning/roadmap.yaml). This
> document is the human-readable representation. If the two disagree, the YAML wins
> and the disagreement must be fixed immediately (SPEC §92). Slice IDs are stable and
> never repurposed.

Every slice is one numbered feature branch (`<id>-<short-description>`) and one PR
into `dev`, merged with a merge commit after CI gates and Fable self-review. `dev`
must remain deployable after every merge.

## Phases

| # | Phase | Goal |
|---|---|---|
| 0 | Planning | Planning package, architecture, data model, API design, roadmap, review gate |
| 1 | Foundation | Repo, backend/frontend skeletons, CI, configuration, database, Docker |
| 2 | Ingestion & Live Domain | Decoder ingestion, live state, sighting lifecycle, live API/WS, demo/replay |
| 3 | Live Map Experience | Map, aircraft rendering, labels, detail, filters, wizard, settings, E2E foundation |
| 4 | Metadata & Enrichment | Offline metadata, FAA, classification, route enrichment, airports, overlays |
| 5 | History & Analytics | Aircraft/Sightings pages, analytics, receiver analytics, activity, milestones |
| 6 | Alerts & Notifications | Watchlists, rule engine, interesting surfaces, notifications, alerts page |
| 7 | Operations | Health/diagnostics, backup/restore, maintenance, data reset |
| 8 | Hardening & Release Qualification | Full E2E, visual regression, a11y, performance, storage qualification, docs |
| 9 | Usability & Observatory Expansion | Everyday usability and the receiver as an instrument ([`docs/design/080-feature-program.md`](design/080-feature-program.md)) |

## Release Checkpoints

Releases are prepared on `release/vX.Y.Z` branches from qualified `dev`; the merge to
`main` requires human approval (SPEC §113).

| Version | After Phase | Theme |
|---|---|---|
| v0.1.0 | 3 | Live radar MVP: ingestion, sightings, live map, demo mode, setup wizard |
| v0.2.0 | 8 | Consolidated release: identity completion, history & analytics, alerts & notifications, operations, and the Phase 8 hardening pass (the planned v0.2–v0.5 themes shipped together; recorded 2026-09-01) |
| v0.3.0 | 8 | Fresh-install polish and live-picture correctness from the first real deployment (slices 056–062; recorded 2026-09-02) |
| v0.3.1 | 8 | Same-day patch: aircraft label stability and the honest position-fix anchor (slices 063–064; recorded 2026-09-02) |
| v0.3.2 | 8 | Military filter activation on real metadata availability + the clean Pi 5 performance baseline with five budgets promoted to hard gates (slices 065–066; recorded 2026-09-03) |
| v0.4.0 | 8 | Settings that apply on save and alerts that reach every tab: enrichment hot-apply, stats-poller hot-start, app-shell-owned live socket, Notified marker write path, fix-dated track points, ADR-0014/0015, severity-triaged tracker (slices 067–069; recorded 2026-09-04) |
| v0.5.0 | 8 | Route enrichment credit economy: week-long callsign cache, learned schedules, daily lookup budget with priority, restricted flights cached, airport names beside route idents (slice 070; migration 0014; recorded 2026-09-04) |
| v0.6.0 | 8 | Offline route directory: VRS standing-data routes as the primary origin/destination source (SPEC §28 amended, ADR-0016), AeroDataBox only for misses, inferred route end, last-known route, CI perf-gate headroom (slice 071; migration 0015; recorded 2026-09-05) |
| v0.6.1 | 8 | Same-day hotfix superseding v0.6.0: migration 0015's sightings rebuild runs with foreign keys off and checked, resumable from a failed v0.6.0 attempt (slice 072; recorded 2026-09-05) |
| v0.7.0 | 8 | Empty tracker: per-rule alert history, metadata URL overrides, demo classification airframes, true-cadence consumer follow-ups, labelled-count density tier, kill-drill and style-spec test hardening (slice 073; recorded 2026-09-06) |
| v0.8.0 | 8 | Self-explanatory Analytics rankings: tail number and type on every Top aircraft bar, the long-form description beside every Top types designator, richer tooltips on both; visual capture waits for a populated demo picture (slice 074; recorded 2026-09-19) |
| v0.9.0 | 8 | Useful and robust on every page: the 2026-09-20 formal site review's 71 findings fixed (rollups keyed on the live receiver timezone with a one-time repair, basemap switch keeps every layer, legible status text, error boundaries, responsive shell, refresh/retry everywhere, honest ordering and not-yet states), plus a metadata import that no longer starves the live pipeline and per-consumer drop attribution (slices 075–076; migration 0016; recorded 2026-09-25) |
| v0.10.0 | 8 | Feeders: one page for every network the receiver streams to — status, last data sent, MLAT sync, gaps and availability over the observed span, links to the networks and their feed-stats pages, and to the sibling local pages; opt-in Docker socket for log-only feeds (slice 077; migration 0017; ADR-0017; recorded 2026-09-26) |
| v0.11.0 | 9 | The usability and observatory expansion program shipped as one release: units on every surface, ten sidebar sections (SPEC §10 amended), keyboard shortcuts, share links and QR hand-off, list search, a phone Live Map and installable shell, map display controls; decoder emitter category, selected altitude and emergency state, receiver self-alerts, 'What was that?', coverage against the radio horizon, richer alert conditions (slices 080–093; migrations 0018–0020; the planned v0.11.0/v0.12.0 split was not used; recorded 2026-10-01) |
| v0.12.0 | 9 | Aircraft silhouettes: twenty-one bespoke live-map icons chosen by type designator, category or emitter category, a military/government tint as a secondary cue, and demo airframes that exercise every shape (slice 094; no migration; recorded 2026-10-02) |
| v0.13.0 | 9 | Analytics and Sightings, reworked from the owner's review: the Top and Locally rare cards as ranked tables with type names and operators, a Today view drawn hour by hour, the Sightings page by time window and grouped by sighting, aircraft or type with sortable headers, and the scrolling fixes (slices 095–100; no migration; recorded 2026-10-05) |
| v0.13.1 | 9 | Patch: false feeder outages from a silent ultrafeeder log (#276), the ADS-B-out chip wording, and the source-map-js advisory (slices 101–102; no migration; recorded 2026-10-06) |
| v0.14.0 | 9 | SDR dongle re-enumeration hardening: ultrafeeder hot-plug configuration and an optional host watchdog (dead decoder, dongle reappearance / bias tee), plus certifi and frontend audit fixes (slices 103–104; no migration; recorded 2026-11-28) |
| v0.15.0 | 9 | Outage follow-through: an optional alert webhook, feeders marked not sending while the decoder is down, a Health card and hardening for the host SDR watchdog, sightings query cost, faster parallel backend CI, frontend polish and a dependency refresh (slices 105–113; no migration; recorded 2026-11-29) |
| v0.16.0 | 9 | Clean-up: aircraft search with a second filter, per-feeder local-decoder override, Health webhook card, transport-error wording, React 19 and two dependency waves (slices 114–119; no migration; recorded 2026-11-29) |
| v0.17.0 | 9 | Trustworthy alerts and bounded list queries: rarity alerts wait for the real sighting count and migration 0021 removes the false matches already recorded, a notification click brings the aircraft into view with a last-known marker, a read-statement budget for the four slow list queries, Alerts label-in-name fixes and Starlette's test client on httpx2 (slices 120–122, 124–126; migration 0021; recorded 2026-11-29) |
| v0.18.0 | 9 | Self-updating metadata and trustworthy feeder status: scheduled metadata updates every 30 days (SPEC §27 owner amendment, ADR-0021), readsb's lossy-connection warning no longer marks a Beast output down, live rare-type counts, every selection path brings the aircraft into view, a mapped 503 for an exhausted read pool, and the upgrade check checks /ready, plus a Playwright pin for a Firefox crash in CI (slices 123, 127–132; no migration; recorded 2026-11-30) |
| v0.19.0 | 9 | Notifications that land on the plane and v0.18.0's follow-ups: browser alert notifications wait for a position at every severity (SPEC §48 owner amendments), monotonic rule and watchlist ids (migration 0022), feeder DNS and loss-line handling, streamed metadata downloads, a Settings control for the update interval, a live type count, a diagnostics busy state, desktop overlays on the Live Map, and the WebKit e2e flake fixed (slices 133–144; migration 0022; recorded 2026-12-01) |
| v0.20.0 | 9 | v0.19.0's follow-ups: monotonic alert match ids (migration 0023), serialised rule reloads, whole-token feeder log matching, a Health page that explains a busy database, the OurAirports download streamed to disk, Live Map focus that avoids every panel, and an Alerts history a11y fix (slices 145–151; migration 0023; recorded 2026-12-01) |
| v0.20.1 | 9 | Patch for the post-v0.20.0 backlog: a same-host DNS failure no longer marks an unknown sibling feed down, the cross-spawn advisory, e2e/ dependencies audited in CI with independent audit steps, the diagnostics row_counts wire shape pinned, and docstring fixes, plus lucide-react and maplibre-gl bumps (slices 152–157; no migration; recorded 2026-12-01) |
| v1.0.0 | 8 | Qualified stable release per SPEC §114 definition of done |

## Slices

### Phase 1 — Foundation

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 001 | Backend skeleton | — | sonnet | low | Python backend package with app factory, health/readiness, structured logging, quality tooling |
| 002 | Frontend skeleton | — | sonnet | low | React/TS frontend with nav shell, theming, quality tooling |
| 003 | CI pipeline | 001, 002 | sonnet | low | GitHub Actions quality gates and security scanning as required checks |
| 004 | Configuration system | 001 | opus | medium | config.yaml / secrets.yaml / env-override configuration model |
| 005 | Database foundation | 001, 004 | opus | medium | SQLite via SQLAlchemy 2.x async, Alembic, WAL, integrity checks |
| 006 | Docker packaging | 003, 004, 005 | sonnet | medium | Two multi-arch containers, Compose deployment, GHCR publishing |

### Phase 2 — Ingestion & Live Domain

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 007 | Decoder ingestion adapter | 004 | opus | medium | DecoderAdapter abstraction + ReadsbJsonAdapter polling normalized state updates |
| 008 | Live aircraft state store | 007 | opus | high | In-memory live registry with lifecycle timing, derived fields, provenance |
| 009 | Sighting persistence core | 005, 008 | opus | high | Write-behind worker, sighting open/close lifecycle, flight context, lifetime records, T0 |
| 052 | Sighting tracks & reception stats | 009 | opus | high | Track checkpointing, DP-simplified packed tracks, reception stats, sighting events |
| 053 | Unclean-shutdown recovery | 052 | opus | high | Power-loss recovery of open sightings with bounded loss and diagnostics |
| 010 | Live API & WebSocket | 005, 008, 009 | opus | medium | Versioned REST + snapshot/delta WebSocket for live state |
| 011 | Demo mode | 007, 008 | sonnet | medium | Deterministic demo adapter simulating rich traffic |
| 012 | Capture & replay tooling | 007 | sonnet | low | Developer capture of normalized snapshots + deterministic replay |

> Slices 052/053 carry out-of-sequence IDs: they were split from the original slice
> 009 at the Phase 0 review gate, and existing IDs are never renumbered (SPEC §97).

### Phase 3 — Live Map Experience

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 013 | Map foundation | 002 | sonnet | medium | MapLibre with basemap registry, dark default, range rings, receiver marker |
| 014 | Live aircraft rendering | 010, 013 | opus | high | WS-driven aircraft layer with hierarchical icons, selection, stale fade |
| 015 | Map labels & decluttering | 014 | sonnet | medium | Priority-based aircraft labels |
| 016 | Aircraft detail panel | 014 | sonnet | low | Comprehensive detail panel with provenance and external links |
| 017 | Live filters & non-positioned list | 014 | sonnet | medium | Filter drawer, quick filters, non-positioned aircraft panel |
| 018 | First-run setup wizard | 002, 004, 007, 013 | sonnet | medium | Guided first-run configuration landing on the Live Map |
| 019 | Settings page | 002, 004, 007 | sonnet | medium | Settings UI over the canonical config model with masked secrets |
| 020 | E2E foundation | 006, 011, 014, 016, 018 | sonnet | medium | Playwright infrastructure over demo mode + first critical flows |

### Phase 4 — Metadata & Enrichment

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 021 | Metadata framework | 005 | opus | high | Normalized metadata schema, provider interface, transactional imports |
| 022 | Mictronics/tar1090 importer | 021 | sonnet | medium | Primary offline metadata source import with attribution |
| 023 | FAA registry importer | 021 | sonnet | low | Optional supplemental U.S. registry import |
| 024 | Classification & operator normalization | 021, 022 | opus | high | Military/gov/police + mission classification and operator groups with provenance |
| 025 | Metadata update action | 019, 022, 023 | sonnet | low | Manual per-source metadata update with independent status |
| 026 | Route enrichment (AeroDataBox) | 009, 016, 052 | opus | medium | Optional route enrichment: caching, rate limiting, provenance, graceful degradation |
| 027 | Airport data & context | 009, 016, 021, 025, 026 | opus | medium | Airport dataset + nearest-airport and labeled arrival/departure inference |
| 028 | Aviation overlays | 013, 027 | sonnet | medium | Airport and airspace map overlays with documented licensing |

### Phase 5 — History & Analytics

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 029 | Aircraft page | 009, 016, 024 | sonnet | medium | Sortable historical Aircraft page over paginated APIs |
| 030 | Sightings page | 009, 013, 016, 024, 052 | sonnet | medium | Chronological sightings log with per-sighting detail and path |
| 031 | Analytics backend | 009, 024 | opus | high | Daily rollups and aggregation APIs with time presets |
| 032 | Analytics page | 031, 033 | sonnet | low | Analytics UI with presets and themed charts |
| 033 | Receiver metrics & retention | 005, 007 | opus | high | Decoder + FlightSite metrics with downsampling and pruning |
| 034 | Receiver page | 031, 033, 052 | sonnet | medium | Scorecard, charts, range-by-bearing polar plot, lifetime stats |
| 035 | Activity feed & milestones | 009, 010, 024, 025 | opus | medium | Persistent activity events, milestone/record detection, feed UI |
| 036 | Today at a glance | 031, 033, 035 | sonnet | low | Compact daily summary on the Live Map experience |

### Phase 6 — Alerts & Notifications

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 037 | Watchlists | 009, 024 | sonnet | low | User-defined watchlists with CRUD and live matching |
| 038 | Alert rule engine | 024, 031, 037 | opus | high | AND-combined rule evaluation, rarity, emergency squawks, templates, dedup |
| 039 | Interesting aircraft surfaces | 038, 014, 035 | sonnet | medium | Interesting panel, map emphasis, label indicator, feed integration |
| 040 | Browser notifications | 038, 039 | sonnet | medium | Notification API delivery with permission handling and dedup |
| 041 | Alerts page & rule builder | 038, 037 | sonnet | medium | Visual rule builder, templates, alert history |

### Phase 7 — Operations

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 042 | Health & diagnostics | 010, 019, 025, 026, 033, 040 | sonnet | medium | Full health/diagnostics UI and API — no SSH required |
| 043 | Backup & restore | 004, 005, 021 | opus | high | Version-aware, checksum-validated, SQLite-safe backup/restore |
| 044 | Database maintenance | 005, 009, 033, 053 | opus | high | Automated integrity checks, pruning, optimization, recovery hardening |
| 045 | Data reset actions | 019, 043 | sonnet | medium | Confirmed Reset FlightSite Data and Clear Metadata Cache |

### Phase 8 — Hardening & Release Qualification

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 046 | E2E expansion | 020, 025, 030, 032, 040, 043, 045 | sonnet | medium | Complete SPEC §82 critical-flow E2E suite |
| 047 | Visual regression suite | 020, 032, 034, 039, 041 | sonnet | medium | Deterministic screenshot regression over stable views |
| 048 | Accessibility baseline | 032, 034, 039, 041 | sonnet | medium | SPEC §80 accessibility baseline verified across main flows |
| 049 | Performance harness & Pi gates | 009, 010, 011, 012, 038, 053 | opus | high | SPEC §85 performance regression harness with hard gates |
| 050 | Multi-year storage qualification | 031, 043, 044, 049 | opus | high | Synthetic multi-year dataset qualification of growth, queries, retention |
| 051 | Documentation & install polish | 042, 045, 046 | sonnet | low | Docs complete enough for a fresh install from documentation alone |
| 054 | Live map motion correctness | 014, 039 | opus | medium | Anchor dead reckoning to the last position change so markers stop creeping forward then teleporting back (issue #119) |
| 055 | Alert template instantiation fixes | 038, 041, 046 | opus | medium | Instantiate newly enabled alert templates on config save, and fix the wizard/catalogue template-key mismatch (issues #110, #111) |
| 056 | First-run ingestion hot-start | 007, 019, 055 | opus | medium | Start decoder ingestion on the config save that ends the first-run state, so a fresh install needs no backend restart (issue #122) |
| 057 | Activity WebSocket batching | 012, 035, 049 | opus | medium | Batch a detector pass's activity events into one WebSocket frame so a fresh install's backlog stops evicting every client (issue #99) |
| 058 | Quick wins bundle | 031, 042, 043, 050 | opus | low | Six small tracked fixes on one branch: max-range sort index, FAA User-Agent, VACUUM refusal surfaced, backup gzip 6, pagination noun, demo-mode "today" (issues #107, #112, #115, #116, #117, #121) |
| 059 | OpenSky metadata source | 021, 022, 023, 042 | opus | medium | Opt-in, default-off OpenSky aircraft database as a fill-gaps-only source under an ambiguous license (ADR-0013) |
| 060 | Raspberry Pi 4 performance baseline | 049, 050 | opus | low | Record the first Pi 4 baseline in docs/PERFORMANCE.md §5.4 and defer §5.3 promotion to the pending clean re-run (issues #101, #132) |
| 061 | Selected aircraft track backfill | 014, 052 | opus | low | Backfill the selected aircraft's track from its open sighting so a click draws the whole current sighting, not just what arrives after it (issue #133) |
| 062 | Live-set ghost expiry | 007, 008, 009 | opus | medium | Age live records by the decoder's own "last heard" report so dump1090's ~5-minute retention window stops inflating the live count and the 15 s / 60 s thresholds fire on time (issue #134) |
| 063 | Aircraft label stability | 014, 015 | opus | low | Stop aircraft labels blinking: a hysteresis band on the density tier, and variable anchoring so a colliding label relocates before it hides (issue #143) |
| 064 | Honest position-fix anchor | 054 | opus | low | Date each position fix by the decode age the frame reports rather than by its arrival, so dead reckoning hands over between fixes without the periodic backwards step (issue #144) |
| 065 | Raspberry Pi 5 clean performance baseline | 049, 060 | opus | low | Record the first fully-passing on-hardware run in docs/PERFORMANCE.md §5.5 and apply §5.3's promotion rule: five reference budgets become hard gates, SQLite write latency does not (closes issue #132; the clean Pi 4 run that would calibrate it is issue #153) |
| 066 | Military chip metadata gate | 017, 025 | opus | low | Gate the live map's Military quick-filter chip on whether this install has imported aircraft metadata instead of on the long-lifted slice-017 gate, and refresh the drawer's stale metadata notes (issue #151) |
| 067 | Open-issue severity triage | 066 | opus | low | Re-verify every open issue against dev, close the ones merged slices already fixed, and label the rest by severity (plus release-gate / decision) so the SPEC §114 bug gate is a label query; records the Pi 5 + SSD runtime environment (issue #157) |
| 068 | Medium-severity fix bundle | 040, 056, 061, 064, 067 | opus | medium | Five single-concern commits: poller attach after first-run hot-start (#129), fix-dated live track points and no stale seen_pos_s inheritance (#145), a write path for the alert-match 'Notified' marker (#104), the live socket hoisted to the app shell per ADR-0015 (#105), and ADR-0014 accepting the measured track storage cost (#114); tracking issue #159 |
| 069 | Enrichment hot-apply & honest restart badges | 026, 055, 056, 068 | opus | low | Apply enrichment settings on config save so AeroDataBox route lookup starts, stops or re-keys without a backend restart, and badge every Settings section that still needs one (issue #161) |
| 070 | Route enrichment credit economy & airport names | 026, 027, 042, 069 | opus | medium | Week-long per-callsign route cache, learned schedules, a daily lookup budget spent in priority order, restricted flights cached instead of retried (#165), and airport names beside route idents from the local airports table (issue #167) |
| 071 | Offline route directory (VRS standing data) & enrichment resilience | 021, 027, 049, 070 | opus | medium | VRS standing-data routes as the primary origin/destination source (SPEC §28 amended, ADR-0016), AeroDataBox only for misses, inferred route end shown where no source knows the callsign, last known route served when a refresh cannot happen, CI headroom for the flaky perf gates (issue #173; #166, #170) |
| 072 | Migration 0015 rebuild fix | 071 | opus | high | Hotfix: run the `sightings` rebuild with foreign keys off and checked afterwards, resumable from the v0.6.0 partial state, with migration tests that seed every child table (issue #178; v0.6.1) |
| 073 | Low-severity bundle | 039, 041, 046, 053, 062, 063 | opus | low | Six single-concern commits: rule_id match filter + Alerts drill-down (#98), MapLibre expression validation in tests (#96), kill-drill load flake (#100), metadata URL overrides + demo classification metadata (#112), post-#134 consumer follow-ups (#138), label-density count + anchor-thrash decision (#147); tracking issue #182 |
| 074 | Analytics ranking detail | 031, 032 | opus | low | Tail number plus type on every Top aircraft bar, the long-form description beside every Top types designator (derived from the imported metadata as the majority model per type, exposed as `description` on top-types rows), richer tooltips on both cards (issue #198) |
| 075 | Metadata import off the live path & honest drop attribution | 021, 024, 042, 071 | opus | medium | Resolve and classify airframes before the promotion transaction (staging tables, migration 0016) so a full import no longer holds the writer for minutes and overflows the persistence/alert queues; report shed live events per subscriber in diagnostics and on the Health page instead of under the WebSocket (issue #185) |
| 076 | Site review remediation | 075 | opus | high | Fix every finding of the 2026-09-20 formal site review (`docs/reviews/2026-09-20-site-review.md`): rollup day keys from the live timezone, basemap layer loss, invisible status text, error boundaries, responsive shell, refresh/retry on every page, ordering and 'not yet' semantics, raw strings, and the per-page usefulness gaps |
| 077 | Feeders page | 033, 042, 076 | opus | medium | `/receiver/feeders`: status of every network the receiver feeds (FlightAware, FlightRadar24, ADS-B Exchange, AeroDataBox, OpenSky) from their local status documents and, opt-in via the Docker socket, their container logs; links to each network and its stats page (URLs kept in secrets.yaml), gap timeline and connection statistics, and links to sibling local pages such as tar1090 and graphs1090 (issue #215; migration 0017; v0.10.0) |
| 078 | Feeder writes survive a cancelled poll task | 077 | opus | low | Hotfix: the feeder service shields its write from the poll task's cancellation and settles it on stop(), so the writer connection is never stranded and no episode is left open (issue #218) |
| 079 | Dependency upkeep | 078 | opus | low | Fix the time-of-day analytics test that failed every Dependabot PR's backend job; Dependabot watches the uv-managed backend and stops proposing Python 3.13+ and odd Node majors; vitest 5 with coverage-v8 5 together; Node 24 LTS for the builder image and CI (issue #221) |

### Phase 9 — Usability & Observatory Expansion

Program record: [`docs/design/080-feature-program.md`](design/080-feature-program.md).
Proposals that touch a SPEC limit (§33, §37, §48, §79) are listed there as pending an
owner decision and are not scheduled.

| ID | Title | Depends on | Agent | Risk | Objective |
|---|---|---|---|---|---|
| 080 | Feature program planning | 079 | opus | low | Record the post-v0.10.0 usability and observatory expansion program: design record, Phase 9, the Wave A and Wave B slices, and the proposals that wait on an owner spec amendment (issue #223) |
| 081 | Units preference on every surface | 080 | sonnet | low | Every altitude, speed and distance FlightSite prints honours the receiver's units preference, map labels included (issue #224) |
| 082 | Shell, keyboard and sharing | 081 | sonnet | low | Every page in the nav, a System theme, persisted sidebar, a `?` shortcut sheet with map and navigation shortcuts, copy-link / share and a QR code of the current view (issue #225) |
| 083 | Aircraft and sightings list search | 081 | opus | low | Prefix filter on `/aircraft` (ICAO, registration, callsign, type, operator) and `/sightings` via `q=` on the list endpoints; list-scoped, not global search (issue #226) |
| 084 | Phone Live Map and installable shell | 081 | opus | medium | Bottom toolbar and bottom-sheet detail panel below 768 px; web app manifest and an app-shell-only service worker (issue #227) |
| 085 | Map display controls | 081 | opus | medium | Toggles for range rings, receiver marker and labels; label presets; bounded trails for every aircraft; a distance/bearing measure tool (issue #228) |
| 086 | Decoder emitter category, selected altitude and emergency state | 081 | opus | medium | Capture readsb `category`, `nav_altitude_*` and `emergency`; category silhouette fallback and filter; the decoder's emergency state as an emergency source (issue #229) |
| 087 | Coverage analysis and obstruction finder | 086 | opus | medium | Max range per bearing × altitude band against the radio horizon from the antenna height, with obstructed-sector findings on the Receiver page (issue #230) |
| 088 | Receiver self-alerts | 081 | opus | medium | Activity events and browser notifications when the message rate drops below its hour-of-week baseline, the decoder disconnects, or a feeder goes offline (issue #231) |
| 089 | Richer alert conditions | 086 | opus | medium | Squawk set, callsign/registration glob, speed and vertical-rate bounds, emitter category and a drawn polygon area, still flat AND (issue #232) |
| 090 | What was that? | 081 | opus | low | The aircraft that passed closest overhead near any chosen moment, from stored tracks (issue #233) |
| 091 | Perf gates read a real p95 in CI | 083 | opus | low | Hotfix: the in-suite smoke run takes 21 ticks so a per-tick p95 is not its single worst tick, and the CLI contract test pins budgets instead of judging a three-tick run against real ones (issue #240) |
| 092 | undici audit hotfix | 091 | opus | low | Hotfix: undici 8.10.1 → 8.11.2 in the frontend lockfile (transitive, under jsdom) to clear the 2026-09-30 advisories failing security/audit on every PR |
| 093 | brace-expansion audit hotfix | 092 | opus | low | Hotfix: patch brace-expansion in the frontend lockfile (transitive, under eslint → minimatch) to clear the second 2026-09-30 advisory batch failing security/audit |
| 094 | Aircraft silhouette set and classification tint | 086, 093 | opus | medium | Twenty-one bespoke silhouettes chosen by designator, category or emitter category (§34), a military/government tint as a secondary cue (§36), and demo airframes that exercise every shape |
| 095 | Analytics top rankings as tables | 094 | opus | low | The three "Top …" Analytics cards become ranked tables — tail, type in words, who flies it (operator, else labelled owner, else group) and the count — with `owner` added to the §3.7 airframe row; no migration |
| 096 | Backend image base-package upgrade hotfix | 094 | opus | low | Hotfix: `apt-get upgrade` in the backend runtime stage to clear the fixed HIGH in the Debian base (libpcre2 CVE-2026-103111) failing the docker Trivy gate on every PR |
| 097 | Analytics today view by hour, and rarity tables | 095 | opus | low | Over a one-day window the three day-granular time-series cards draw the day hour by hour (new `analytics/hourly` endpoint) instead of one invisible point; the Locally rare card adopts the Top aircraft table format; no migration |
| 098 | Sightings by window and grouping | 097 | opus | medium | The Sightings page takes the Analytics presets (Today by default), heads the window with live counts, and groups it three ways — the log, the distinct aircraft, the distinct types — so Since T0 lists every airframe or type ever heard; three analytics endpoints, no migration |
| 099 | Analytics today view: classification and never-seen-before by hour | 097, 098 | opus | low | The two bar cards slice 097 left as one bar per day — military/government/police activity and never seen before — are drawn hour by hour on a one-day window, on the same axis as the other three; four new fields on `analytics/hourly`, no migration |
| 100 | Sortable Sightings headers and a single page scrollbar | 098, 099 | opus | low | Every column of the Sightings page's three lists sorts its list both ways (`sort`/`order` on `analytics/aircraft` and `analytics/types`, seven more keys on `/sightings`), and `<main>` is again the only page scrollbar; no migration |
| 101 | Feeders: a silent ultrafeeder log is not evidence | 077 | opus | low | The ultrafeeder probe stops treating a months-old transition line in a log that logs nothing as the state of ADS-B out (#276): a silent log reads 'not observed' and the feeder is judged on MLAT; every transition acted on is logged |
| 102 | Frontend audit: source-map-js GHSA-68fv-2mgg-jv7q | — | opus | low | Lockfile bump of a transitive dev dependency (source-map-js 1.2.1 → 1.2.2) for a high advisory published 2026-10-06 that failed the audit on every PR |
| 103 | SDR dongle re-enumeration: ultrafeeder hot-plug and a host watchdog | 077 | opus | medium | Documents ultrafeeder's hot-plug compose (device cgroup rule + `/dev/bus/usb` bind) and ships an optional host systemd watchdog that restarts the decoder when it stops processing samples, after an 18 h 41 m outage on fermi (#289); no FlightSite runtime change |
| 104 | Dependency audits: certifi GHSA-6q48-6c7w-9gw2 and frontend npm audit (vitest, undici) | — | opus | low | Lockfile-only bumps: certifi 2026.7.22 → 2026.11.20 (bundled-root-CA advisory failing security/audit and the docker Trivy gate) and `npm audit fix` in the frontend for the high advisories the failing pip-audit step had masked |

## Parallelization Guide

Dependency-derived waves; Fable owns merge order and reconciles drift before merging.
Parallel slices use isolated worktrees and must not edit the same files concurrently.
Slices adding Alembic migrations or extending the slice-009 persistence worker (021,
024, 026, 027, 031, 033, 035, 037, 038, 052) are additionally serialized against each
other per the parallel-migration rule in `docs/DEVELOPMENT.md`, even where the graph
would allow parallelism.

- **Wave A:** 001 ∥ 002
- **Wave B:** 003, 004 (after 001) ∥ 013 (after 002)
- **Wave C:** 005, 007 (after 004)
- **Wave D:** 006 ∥ 012 ∥ 019 ∥ 018 ∥ 008 → {011, 009 → {052 → 053, 010}}
- **Wave E:** 014 (after 010, 013) → {015, 016, 017} ∥ 021 → {022, 023} ∥ 033 (serialized vs 021 on migrations)
- **Wave F:** 024 → {025, 029, 031, 037} ∥ 020 (after 014/016/018)
- **Wave G:** 026 → 027 → 028 ∥ 030, 032, 034 ∥ 035 (after 025) → 036 ∥ 038 (after 031/037) → {039, 041} → 040
- **Wave H:** 042 (after 040) ∥ 043 → 045 ∥ 044
- **Wave I:** phase-8 qualification, largely sequential on feature completeness
- **Wave J (phase 9):** 080 → 081 → {082 ∥ 083 ∥ 084 ∥ 085 ∥ 088 ∥ 090} ∥ 086 → {087 (migrations serialized after 086), 089}

Bootstrap gating note: slices 001/002 merge before CI (003) exists. `dev` branch
protection (PR required, no direct pushes) is applied before any merge; Fable reviews
001/002 manually against their acceptance criteria, and 003 retroactively gates them.

## Future / Backlog (v1 Non-Goals)

Tracked here per SPEC §79; never implemented silently during v1:

multi-receiver deployments · built-in authentication · Slack/Home Assistant/email/
native push notifications · global aircraft overlay · aircraft photos · historical
animated playback · free-form global search · data export · manual aircraft notes and
metadata overrides · full offline map-region download manager · weather integration ·
airport-level historical analytics · period-over-period analytics · aircraft-follow
mode · circling/loitering/repeated-pass detection · complex nested boolean alert
expressions · user-installable plugins · Prometheus/Grafana integration · automatic
self-updater · additional decoder adapters (Beast, SBS, remote receiver) · packed-track
on-disk layout revisit (rowid / page_size 16384 with a migration path; deferred by
ADR-0014)
