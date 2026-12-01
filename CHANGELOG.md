# Changelog

All notable changes to FlightSite are documented here, per release. The format
follows [Keep a Changelog](https://keepachangelog.com/); versions follow
[Semantic Versioning](https://semver.org/) (`0.x.y` during pre-1.0 development).
This file is updated only on release branches (see `docs/RELEASE.md`).

## [0.20.1] — 2026-12-01

A patch for the backlog left after v0.20.0: a same-host feeder fix, a security fix in the
frontend build tooling, and CI and documentation corrections. No schema change.

### Fixed
- **A DNS failure for one feed could mark its same-host sibling down** (#414). readsb's
  `Name resolution for <host> failed` line names no port, so it was applied to every
  Ultrafeeder feed on that host. It still never closes a connected feed (v0.19.0), but it
  closed one whose state was unknown: its own "Connection established" line had scrolled
  out of the log, or it had logged no state line yet. Now, when another configured
  Ultrafeeder feed in the same container uses the same host on a different Beast port, the
  DNS line leaves an unknown feed unknown, and it is judged on MLAT as with any unknown
  ADS-B-out state. A feed alone on its host is unchanged: the DNS line marks it down. A
  feed already down stays down. **What you may see:** with two feeds on one host, a feed
  can now read "ADS-B out: not observed" where it read "ADS-B out: disconnected". That
  includes a real DNS outage: a host whose name never resolves, or a feed whose own
  disconnect line has left the log, reads "not observed" and is judged on MLAT rather
  than marked down. A readsb connector FlightSite isn't configured to watch can still
  share the host; its DNS failure still marks a lone feed with an unknown state down,
  because the log names no port.

### Security
- `cross-spawn` 7.0.6 → 7.1.2 in the frontend lockfile for GHSA-ghv9-86vm-4v8m (critical;
  command injection on Windows when spawning batch files). A development dependency of
  the lint tooling, never shipped in the images (#426).

### Changed
- `lucide-react` 1.81.0 → 1.83.0 and `maplibre-gl` 6.19.0 → 6.20.0 (with
  `@maplibre/geojson-vt` 6.3.3 → 7.0.1, a transitive major). No visible change expected.

### Development
- The CI security audit now also covers the `e2e/` npm dependencies (#427), and each audit
  runs even when an earlier one fails, so one advisory no longer hides another (#432).
  The job still fails if any blocking audit fails.
- The diagnostics `row_counts` response shape is now pinned by backend tests: when the
  database is busy or unreachable, every key is present and `null`. The v0.20.0 known
  issue (#417) had this wrong: it said no keys were sent, and `docs/API.md` said "empty".
  The frontend type was already right. The doc is corrected, and the Health page tests
  use the real shape without a cast.
- The OpenSky module docstring and ADR-0013 (by a dated amendment) no longer say a
  metadata download is buffered in memory; every source streams to disk (#423).
- ADR-0017 gains a dated amendment for the same-host sibling rule, and `docs/API.md` and
  `docs/SECURITY.md` are updated (the `e2e/` licence-check exclusion is recorded).

### Upgrade notes
- No migration and no configuration change: `docker compose pull && docker compose up -d`,
  then the `/ready` check in `docs/INSTALL.md` §8.1.
- The host SDR watchdog's version moves to 0.20.1 with FlightSite but its code is
  unchanged; re-running its installer is optional.

### Known issues
- #309: TypeScript 7 waits for typescript-eslint support.
- #434: with the screen blank, browser notifications can pile up and appear together
  later; there is no burst limit yet.

## [0.20.0] — 2026-12-01

The follow-ups found while building v0.19.0. Alert match ids are never reused, so a late
"notified" marker can't land on the wrong alert (migration 0023). Rule reloads can no
longer leave an older rule set in force. The feeder log matcher stops confusing similar
hosts and ports. The Health page explains a busy database instead of showing empty
values. The airports download streams to disk like the other sources. The Live Map keeps
a focused plane clear of every panel.

### Fixed
- **Alert match ids could be reused after a delete** (#395):
  - Migration 0023 rebuilds `alert_matches` so ids only grow. It raises the counter above
    any id still named by an alert activity event; ids outside 1 to 2^52 are ignored, so
    a corrupt payload can't pin it.
  - A browser notification held for its aircraft's position (v0.19.0) can now only ever
    mark its own match. A late marker for a deleted match gets "not found" and writes
    nothing.
- **Two rule or watchlist changes at the same moment could leave the older rule set in
  force** (#409): rule reloads now run one at a time, so the engine always ends on the
  newest rules and a deleted rule cannot come back.
- **The feeder log matcher matched substrings** (#406): a feed on port 3000 picked up port
  30004's readsb lines, and a host matched a longer host that contained it. Hosts and
  ports now match as whole tokens, checked against readsb's own line shapes.
- **The Health page showed "Never imported" and empty cards while the database was busy**
  (#404). The database card now shows "Busy" beside its integrity result. The database
  size, free disk, reclaimable, stored-data, metadata age and metadata dataset readouts say
  "Not checked: database busy", and the version line says "Schema not checked (database
  busy)".
- The Alerts history carried a name without a role when filtered by rule (#398;
  `aria-prohibited-attr`); it is now a named region then, and unnamed otherwise.

### Changed
- **The OurAirports download streams to disk** (#400), like every other metadata source;
  nothing holds a whole download in memory any more. Version and change detection are
  unchanged.
- **Live Map focus avoids every panel** (#411). If the usual spot for a focused plane, the
  middle of the area the detail panel leaves, is under another panel (in practice a tall
  Interesting panel in a narrow desktop window), the plane goes to the largest uncovered
  area instead. Wide desktop layouts behave as before. The desktop filter drawer is now
  measured as a panel too; it sits inside the strip the detail panel already covers, so
  nothing visible changes from that today.

### Development
- Live Map e2e checks assert that the focused plane ends up visible and clear of every
  panel, and that the camera moved, rather than a fixed distance from one point.

### Upgrade notes
- **Take a backup first** (`flightsite-backup create`). Migration 0023 rebuilds
  `alert_matches` with foreign-key enforcement suspended for the rebuild, checks every
  link afterwards, and restores enforcement. It is resumable if interrupted. Measured on
  the reference Raspberry Pi 5 against a copy of its 867 MB database (80,179 alert
  matches, SQLite 3.40.1): 1.33 s, with every id kept, all three indexes recreated, and
  the link check and `quick_check` clean. The old table's pages (about 5 MB there) stay in
  the database file and are reused by later writes; no VACUUM is run. A plain
  `docker compose pull && docker compose up -d` is enough, but still run the `/ready`
  check in `docs/INSTALL.md` §8.1 afterwards.
- The host SDR watchdog's version moves to 0.20.0 with FlightSite but its code is
  unchanged; re-running its installer is optional.

### Known issues
- #309: TypeScript 7 waits for typescript-eslint support.
- #414: on an install with two feeds on one host, a name-resolution failure for one can
  mark the other down while its state is still unknown.
- #417: the frontend's diagnostics row-count type claims every table, but a busy or
  unreachable database sends none.

## [0.19.0] — 2026-12-01

Notifications that land on the plane, alert rules that can't inherit a deleted rule's
history, and a round of fixes from v0.18.0's follow-ups. A browser notification now waits
until the aircraft has a position, so a click lands on the plane on the Live Map. Rule and
watchlist ids are never reused (migration 0022). Feeder status reads readsb's DNS and loss
lines correctly. Metadata downloads stream to disk, and the automatic-update interval has a
Settings control.

### Added
- **Settings control for the automatic metadata update interval** (#381): the Aircraft
  Metadata section now has an "Automatic update interval (days)" field for
  `metadata.auto_update_days` (0 turns automatic updates off; otherwise 7–365). It saves
  with the OpenSky toggle, applies without a restart, and refreshes the "next automatic
  update" date.
- **Live type count on the aircraft detail page** (#380): when the type is known, the
  History section shows "`<TYPE>` airframes seen here", read live. A count still being
  loaded shows "Unknown", never a false 0. `GET /api/v1/aircraft/{icao}` gains a nullable
  `type_count`.
- **`database.busy` in diagnostics** (#377): when every read connection is busy,
  `/api/v1/diagnostics` answers 200 with `database.busy: true`, `reachable: true` and
  `database.status: degraded` instead of "unreachable", skips its metadata read, and
  counts the event in `read_pool_exhaustions`.

### Changed
- **Browser notifications wait for a position** (owner amendment to SPEC §48, two dated
  amendments; slices 133, 134): an aircraft alert's browser notification for an aircraft
  with no position yet is held until the first position arrives, then shown; that is often
  a minute or two after the alert. An aircraft that already has a position is notified at
  once. A held notification is dropped if the sighting ends with no position at all (the
  aircraft has been gone from the live picture for `sighting.close_s`, 10 minutes by
  default).
  - This applies at every severity, including emergencies.
  - A late notification ends with "Alert raised HH:MM", in the receiver's timezone.
  - An alert is marked notified only when its notification is actually shown.
  - Self-alerts and the webhook are unchanged.
  - A page reload forgets held notifications.
- **Feeder ADS-B output status** (#375, #376):
  - A feed is marked degraded when it logs two or more "dropping data" warnings within
    15 minutes, or when its loss share rises since the previous warning on the same
    connection. The lifetime figure stays as `adsb_out_loss_pct`, and
    `adsb_out_lossy_lines_recent` is new. No "current %" is published: readsb's log does
    not carry enough to compute one. A single warning no longer marks a feed degraded,
    whatever its percentage: the 1.0% threshold from v0.18.0 is gone. The status message
    now names the reason (for example "2 warnings in the last 15 min; 4.2% lost since it
    connected").
  - readsb's `Name resolution … failed` and `Ignoring this DNS reply` lines now count as a
    failed connection, so a feed whose host doesn't resolve, or is sinkholed, reads down
    rather than unknown or a stale earlier state. A name-resolution line, which names no
    port, never takes down a feed on the same host whose connection is open.
  - Routine readsb notes are skipped without a warning.
- **Metadata downloads stream to disk** (#382): Mictronics and the route directory are
  written to the work directory as they download, instead of being held in memory. This
  matches FAA and OpenSky. Version and change detection are unchanged.
- **Desktop overlays on the Live Map** (#374):
  - An aircraft hidden behind the detail panel or the Interesting panel counts as off
    screen, so keyboard cycling and Interesting-list clicks move the map to it.
  - A focus on desktop centres the plane in the part of the map the detail panel leaves
    uncovered.

### Fixed
- **A new alert rule could stay silent after a rule was deleted** (#390): deleting the
  newest rule freed its id, and the next rule reused it. It inherited the old rule's
  "already alerted this sighting" record.
  - Deleting a rule now clears its dedupe history; editing keeps it.
  - Migration 0022 rebuilds `alert_rules` and `watchlists` so ids are never reused.
  - Watchlists had the same flaw: a rule pointing at a deleted watchlist could silently
    attach to the next one created.
- **Notification clicks did not pinpoint the aircraft** (slice 133): notifications for
  alerts that fire when a sighting opens were usually shown before the aircraft had a
  position, so the click had nothing to show. See Changed.
- **`?selected=` was lost after a notification click from another page** (#392): the
  filter and selection URL writers overwrote each other. One writer now keeps both.
- The Settings metadata loading placeholder is a named status region (#386;
  `aria-prohibited-attr`).

### Documentation
- ADR-0017 gains an amendment for the readsb loss, DNS and benign-line handling (slice
  140); ADR-0021's unattended-risks note records the streamed downloads and that OurAirports
  still buffers (#400).

### Development
- **Intermittent WebKit e2e flake fixed** (#394): the Live Map scroll check scrolled with
  the mouse wheel over the map, which only zoomed the map 40 times under software GL. The
  check now scrolls `<main>` directly. Proven with 660 WebKit runs without a failure.
- The Live Map URL sync is one hook, `useLiveMapUrlSync`.
- Database tests expect exactly the 2 free pages migration 0022 leaves on an empty
  database (`HEAD_FREELIST_PAGES`).

### Upgrade notes
- **Take a backup first** (`flightsite-backup create`). Migration 0022 rebuilds two small
  tables with foreign-key enforcement suspended for the rebuild, checks every link
  afterwards, and restores enforcement. Measured on the reference Raspberry Pi 5 against a
  copy of its 848 MB database (79,889 alert matches, SQLite 3.40.1): 0.83 s, with the
  link check and `quick_check` clean. The rebuild itself is tiny; only the link check and
  a scan of alert activity events grow, with the number of recorded alerts, not with
  sightings or track history. It is resumable if interrupted. A plain `docker compose pull
  && docker compose up -d` is enough, but still run the `/ready` check in
  `docs/INSTALL.md` §8.1 afterwards.
- A browser notification for an aircraft that has no position when its alert fires now
  appears when the first position arrives, often a minute or two later; an aircraft that
  already has a position is notified at once (see Changed).
- The host SDR watchdog's version moves to 0.19.0 with FlightSite but its code is
  unchanged; re-running its installer is optional.

### Known issues
- #309: TypeScript 7 waits for typescript-eslint support.
- #395: alert match ids can be reused after a delete, so a late "notified" marker could
  land on the wrong match.
- #398: the Alerts history wrapper has an `aria-labelledby` without a role when filtered
  by rule.
- #400: the OurAirports download is still held in memory while it is imported.
- #404: the Health page shows "Never imported" and an empty datasets card while the read
  pool is busy.
- #406: the feeder log matcher uses substring host and port matches.
- #409: two rule changes made at the same moment can leave the engine on the older rule
  set.
- #411: at narrow desktop widths the uncovered-area centre can sit under the Interesting
  panel, and the filter drawer isn't treated as an overlay.

## [0.18.0] — 2026-11-30

Metadata that keeps itself current, and feeder status you can believe after a restart.
FlightSite now runs "Update Aircraft Metadata" on its own every 30 days (an owner
amendment to SPEC §27). ADS-B Exchange and AeroDataBox no longer show as offline after a
backend restart because of a routine readsb warning. "Locally rare type" rules stop
matching every airframe of a newly heard type. Every way of selecting an aircraft on the
Live Map now brings it into view, and a full read pool answers with a clear, retryable 503
instead of a 500. The end-to-end suite no longer crashes in Firefox. No database migration.

### Added
- **Scheduled metadata updates** (SPEC §27 owner amendment, 2026-11-30; ADR-0021): each
  metadata source is updated automatically once its last successful update is older than
  `metadata.auto_update_days` (new optional setting; default 30, `0` turns it off, otherwise
  7–365). There is no Settings control yet (#381), so edit `config.yaml` and restart the
  backend to change it.
  - Sources that fall due within a day of each other are updated together in one run, so a
    source may be updated up to 24 h before the date shown for it. A failing source that is
    waiting out its back-off does not join.
  - The first import of each source stays manual, so a fresh or offline install never
    starts a download nobody asked for.
  - A failed source is retried after 24 h, then weekly once it has been overdue a week.
  - Nothing starts in the first 30 minutes after the backend starts.
  - A run is skipped, with one Activity entry a day, when the volume holding the data
    directory (`/opt/flightsite/data`) has less than 2 GiB free.
  - Never in demo mode.
  - Settings shows the next automatic update, overall and for each source. Activity marks
    automatic and skipped runs. A manual update and an automatic one never run at once.
- **`read_pool_exhausted`** (roadmap 123; ADR-0020 amended): when every read connection is
  busy, an `/api/v1` request now waits at most 5 s for each read and then answers `503` with
  error code `read_pool_exhausted` and `Retry-After: 5`, instead of failing after 30 s with
  an unmapped 500. The pages retry it as before. Background work keeps the long wait.
  Events are counted as `read_pool_exhaustions` in `/api/v1/health` and diagnostics.
  `/api/v1/receiver` and the "Since T0" views answer the same way rather than treating a
  busy pool as an unknown T0.

### Fixed
- **ADS-B Exchange and AeroDataBox shown as offline after a restart** (#369): readsb's
  periodic "Bad connection, dropping data (connection lost N% of data)" warning was read as
  a disconnect, so after a restart those feeds showed down, Health went Degraded and two
  "Feed offline" self-alerts were raised, until readsb next reconnected.
  - Only readsb's real connect and disconnect lines now decide whether a Beast output is
    connected; the wording is taken from readsb's own source.
  - The warning can only mark a feed degraded: when it is at most 15 minutes old and reports
    at least 1.0% lost. It never marks a feed down. readsb counts that figure over the
    connection's whole life, so the message says "N% lost since it connected".
  - An unrecognised readsb line keeps the previous status and is logged once as a warning.
- **"Locally rare type" rules matched every airframe of a newly heard type** (#364): the
  per-type airframe count was refreshed only at start-up and after a metadata import.
  - The count for a type is now re-read whenever a new airframe of that type is saved, and
    the rule waits until the count includes it.
  - This runs only while an enabled rule has a rare-type condition, so installs without one
    pay nothing.
  - No rule on the reference install uses a rare-type condition, so no data clean-up is
    needed.
- **Selecting an aircraft did not always bring it into view** (#362): picking one from the
  Interesting list, cycling with the keyboard, or opening a `?selected=` link now moves the
  map to it. Interesting-list rows and keyboard cycling move the map only when the aircraft
  is off screen; on a phone, the area under the bottom sheet counts as off screen.
  Clicking a marker still only selects it.
  - A `?selected=` link opened on a fresh page load is no longer pulled back to the
    receiver when the configuration arrives.

### Documentation
- **Upgrade check** (#366): `docs/INSTALL.md` §8.1's backend-first upgrade waits on
  `/api/v1/health`, then checks `/api/v1/ready` once. It starts the frontend only when that
  answers 200, and says what to do after a failed migration or a failed integrity check.
- `docs/DEVELOPMENT.md` explains when a data-only Alembic revision is atomic and asks each
  one to carry a rollback test.
- ADR-0017 and the Feeders page design note how Beast-output lines are now read.
  `docs/DATA_MODEL.md` records that `aircraft` rows are never deleted.

### Development
- New end-to-end spec `04-selected-deep-link-focus` checks that a `?selected=` link brings
  the aircraft into view.
- The end-to-end suite's Playwright is pinned to 1.64.1 (#383, slice 132). Under
  Playwright 1.65, Firefox crashes when an accessibility scan and Playwright both read an
  element's ARIA references (Mozilla bug 2090055), which failed the Receiver and Health
  scans intermittently. Playwright 1.64 does not read them that way, so it does not
  trigger the crash. Dependabot skips 1.65.x; the fix arrives with Playwright 1.66.

### Upgrade notes
- No migration; a plain `docker compose pull && docker compose up -d` is enough. Taking a
  backup first is still recommended.
- **Automatic metadata updates are on by default** (every 30 days) for sources you have
  imported at least once.
  - An install whose metadata is older than that starts its first automatic update about
    30 minutes after the backend starts. It runs the same import as the Settings button,
    so expect the same download size and run time.
  - FlightSite now contacts the metadata sources (and OpenSky, if you enabled and imported
    it) on its own; `docs/SECURITY.md` lists them.
  - To keep updates manual, set `metadata.auto_update_days: 0` in `config.yaml` and restart
    the backend. Do this on an install with no internet access: otherwise every due source
    fails once a day for a week and weekly after that, each failure adding an Activity
    entry and turning Health's metadata section Degraded.
- `read_pool_exhaustions` is a new counter in `/api/v1/health` and diagnostics.
- The host SDR watchdog's version moves to 0.18.0 with FlightSite but its code is
  unchanged; re-running its installer is optional.

### Known issues
- #309: TypeScript 7 waits for typescript-eslint support.
- #374: on desktop, an aircraft hidden under the detail or Interesting panel counts as in
  view, so keyboard cycling does not move the map to it.
- #375: the Beast-output loss figure covers the connection's whole life, not a current
  rate.
- #376: readsb's DNS-failure lines are not matched, and "Ignoring this DNS reply" warns at
  every retry.
- #377: diagnostics reports a busy read pool as "database unreachable".
- #380: Aircraft detail: the type count on a newly heard type reads 0 until the next
  metadata load (the alert rule itself is fixed).
- #381: there is no Settings control for the automatic-update interval; edit `config.yaml`
  and restart.
- #382: the Mictronics and routes downloads are held in memory while they are imported.
- #386: the Settings metadata-sources loading placeholder carries an `aria-label` without a
  role; the Settings accessibility scan can flag it if it runs before the status loads.

## [0.17.0] — 2026-11-29

Alerts you can trust again, and list queries that cannot run away. The "First-ever
aircraft" and "Locally rare aircraft" rules had matched nearly every sighting since the
first deployment; the engine now waits for an airframe's real sighting count, and an
upgrade migration removes the false matches already recorded. Clicking an alert
notification now brings the aircraft into view on the Live Map, and the four list
queries behind the Sightings and Aircraft pages stop after a time budget instead of
tying up the database. One data migration (revision 0021).

### Added
- **Read-statement budget for list queries** (#321; ADR-0020): `/api/v1/sightings`,
  `/api/v1/aircraft`, `/api/v1/analytics/aircraft` and `/api/v1/analytics/types` stop a
  query after `history.query_budget_s` seconds (new optional setting; default 10, range
  1–120, read on every request, no restart needed) and answer `503` with error code
  `query_budget_exceeded`. The Sightings and Aircraft pages say which change will help,
  do not retry, and pause auto-refresh; the Aircraft page gains the slow-response pause
  the Sightings page already had. Aborts are counted as `query_budget_aborts` in
  `/api/v1/health` and diagnostics. Measured on the reference Pi 5 (379k sightings), the
  slowest of these sorts take about 2.6 s; a Pi 4 has not been measured.
- **Last known position on the Live Map** (#358): a selected aircraft whose live record
  has no position yet shows a dimmed marker at the last point of its current sighting,
  labelled with its age, and the detail panel shows a matching "Last known position" row
  (or says the marker is hidden by the current filters).

### Fixed
- **Rarity alerts fired for aircraft seen many times before** (#360): an airframe whose
  sighting count the rarity cache had not loaded yet was treated as never seen, so
  "First-ever aircraft" and "Locally rare aircraft" matched almost every sighting (about
  4,000 false matches a day for each of the two rules on the reference install), flooding the Interesting list,
  browser notifications, the webhook and the "interesting" counts. Rarity conditions now
  wait for the real count and fire exactly once for a genuinely new airframe. A count
  that loads after the sighting opened no longer counts that sighting twice.
- **Clicking an alert notification did not show the aircraft** (#358): the click now
  moves the map to the aircraft (its current position, else its last known one, else as
  soon as its first position arrives; panning or zooming cancels the wait). The
  "Live now — view on map" link and rows in the non-positioned list do the same.
- Two Alerts buttons now have accessible names that contain their visible text (#351;
  WCAG 2.5.3): "Add rule: <template> template" and "Edit <rule>" / "Close <rule> editor".

### Changed
- **Removal of false rarity matches already recorded** (#360; migration 0021): deletes
  the matches of every rule with a rare-aircraft condition (the shipped "First-ever
  aircraft" and "Locally rare aircraft", and any rule of your own) for airframes that
  already had enough earlier sightings, with their Activity entries and sighting alert events, recomputes each
  sighting's alert level, and rebuilds the daily analytics. Genuine matches and every
  other rule's matches are kept. On the reference install this removes about 678,000
  matches; sightings at the "interesting" level go from about 373,000 to about 48,000, and
  the "interesting" count in analytics (any alert level) from about 377,000 to about
  52,000. A rule whose
  threshold was edited is judged at its current threshold. This cannot be undone except
  by restoring a backup. Notifications and webhooks already delivered cannot be recalled.

### Development
- Backend tests use Starlette's test client on `httpx2` (a dev-only dependency), and any
  Starlette deprecation warning now fails the suite (#348). The deprecated
  `HTTP_422_UNPROCESSABLE_ENTITY` constant is replaced.
- The accessibility suite scans the Alerts Templates tab and an open rule editor.

### Upgrade notes
- **Take a backup on the old version, before you pull the new images**
  (`docker compose exec -T flightsite-backend flightsite-backup create`), and have free
  disk space of about the database's size in `/opt/flightsite/data`: migration 0021 runs
  as one transaction, and SQLite's WAL holds every changed page until it commits
  (estimate 0.6–0.8 GB of WAL plus about 100 MB of temporary table for a 1.3 GB
  database).
- **Start the backend on its own first.** The migration took about a minute on a
  desktop for a 1.3 GB database; on a Raspberry Pi estimate 3–5 minutes, plus 30–60 s of
  analytics rebuild on the same start. That is longer than the backend's health check
  waits, so a plain `docker compose up -d` gives up and leaves the frontend stopped.
  Follow `docs/INSTALL.md` §8.1: `docker compose pull`, `docker compose up -d
  flightsite-backend`, wait until `/api/v1/health` answers, then `docker compose up -d`.
  Before you call the upgrade done, check that the log shows the `Purged …` line or that
  `/api/v1/ready` answers 200: the health endpoint also answers after a failed
  migration, with `/api/v1/ready` at 503 (#366). An interrupted migration rolls back
  completely and runs again on the next start.
- `history.query_budget_s` is a new optional key; the default suits most installs.
- The host SDR watchdog's version moves to 0.17.0 with FlightSite but its code is
  unchanged; re-running its installer is optional.
- Optional afterwards: with the stack stopped, `VACUUM` the database to return the freed
  space to the file system.

### Known issues
- #309: TypeScript 7 waits for typescript-eslint support.
- #362: selecting an aircraft from the Interesting list, by keyboard or through a
  `?selected=` link does not yet move the map to it.
- #364: "Locally rare type" counts go stale between metadata imports, so a rare-type rule
  can match every airframe of a type first heard since the last import or restart.
- #366: the upgrade loop in `docs/INSTALL.md` §8.1 waits on `/api/v1/health`, which also
  answers after a failed migration; check `/api/v1/ready` afterwards (see Upgrade notes).
- Roadmap 123: when every read connection is busy, a request waits 30 s and then fails
  with an unmapped 500.

## [0.16.0] — 2026-11-29

Clean-up release: every open pull request and every actionable issue left after
v0.15.0. An aircraft search with a type or classification filter no longer runs
for seconds on a long history, a feeder that has its own input can be told it does
not depend on the local decoder, the Health page shows webhook delivery, and the
frontend moves to React 19. No schema change.

### Added
- **Webhook card on the Health page** (#318): the alert webhook's state (Disabled,
  Not configured, Not running, Ready, Delivering, Last delivery failed) with its
  delivery counters and the backend's short last-error wording. "Last delivery failed"
  clears on the next successful delivery; **Send test** does not clear it.
- **"Fed by the local decoder" per feeder** (#320; ADR-0017 amended 2026-11-29): an
  optional `feeders.entries[].uses_local_decoder: true | false` (Settings → Feeders →
  "Fed by the local decoder": Default (by kind) / Yes / No; not offered for `readsb` or
  `link_only` entries). Leave it unset to keep the by-kind default. Set **No** for a
  feeder with its own input, such as a piaware on its own dump1090-fa, so it is not
  marked **Not sending** while the shared decoder is down. **Yes** on a container-health
  feeder (adsb.lol, planefinder and the like) marks it not sending during a decoder
  outage. `true` is rejected for `readsb` (the decoder itself) and `link_only`.

### Changed
- **Frontend on React 19** (#337): react and react-dom 19.3. No visible change; the
  main bundle is about 23 kB (gzip) larger.
- A lost connection to the backend now says "FlightSite's backend is not responding."
  instead of the browser's "Failed to fetch" wherever the error is shown (#316).
- Dependencies refreshed: httpx 0.29, Playwright 1.65, axe-core 4.14, jsdom 31,
  jest-dom 8, lucide-react, the node 24.22 frontend build image and GitHub Actions
  artifact actions.

### Fixed
- **Aircraft search with a second filter** (#323): `q` combined with `type`,
  `classification` or `operator_group` reads its candidate list once instead of once
  per matching airframe. On a three-year history, `q=dal&type=b738` went from more
  than 15 s to about 41 ms of query time on the development machine (SQLite 3.49 to
  3.54, no SQLite statistics), and to about 1.1 s end to end through the API on the
  production image (Debian SQLite 3.40.1). Query plans and the targeted tests were also
  verified on SQLite 3.40.1.
- The sidebar theme toggle's accessible name now starts with its visible label
  ("Dark theme — click to change theme"; WCAG 2.5.3, Label in Name).

### Development
- CI type-checks the end-to-end suite (`e2e`), which no job covered before.
- Dependabot watches `/e2e`, groups react/react-dom/@types together and Playwright on
  its own (its PR needs the visual image bump), keeps `/e2e` on the same TypeScript
  major as `/frontend` (#309), and holds `@types/node` to the Node 24 runtime.
- The MapLibre `maplibre-gl-shared.mjs` placeholder is no longer copied, cached or
  required (#314), ahead of maplibre-gl 7.
- Visual baselines regenerated on the Playwright 1.65.1 image: two images changed by
  rounded-corner anti-aliasing only.

### Upgrade notes
- No migration and no required configuration change. Take a backup first as usual,
  then `docker compose pull && docker compose up -d`.
- The host SDR watchdog's version moves to 0.16.0 with FlightSite but its code is
  unchanged; re-running its installer is optional.
- `uses_local_decoder` is a new optional key. After the next Settings save,
  `config.yaml` lists it as `null` for every feeder, like the other optional fields.

### Known issues
- #321: text sorts (tail, type, operator) over the whole history have not yet been timed
  at multi-year volume on the reference hardware.
- #309: TypeScript 7 waits for typescript-eslint support.
- #348: Starlette deprecates its test client's httpx fallback and the
  `HTTP_422_UNPROCESSABLE_ENTITY` constant. No user-visible effect today.
- #351: two Alerts buttons (template "Add rule", rule-card Edit/Close) have accessible
  names that do not contain their visible text; the e2e scan does not reach those states.

## [0.15.0] — 2026-11-29

Closes the gaps the 2026-11-27 decoder outage exposed. FlightSite can now tell you when
the station is in trouble without a tab open (an optional webhook), the Feeders page no
longer calls piaware and OpenSky healthy while they forward nothing, and the host SDR
watchdog is hardened against misconfiguration and edge cases. Sightings pages that took
seconds on a long history now take milliseconds. No schema change.

### Added
- **Alert webhook** (Settings → Webhook; ADR-0019; SPEC §48/§79 amended): one optional,
  off-by-default JSON POST to a URL you choose — ntfy, Home Assistant, a chat bridge.
  - Scope `self_alerts` (default) sends the station's own alerts (`decoder_down`,
    `message_rate`, `feeder_offline`) **and their resolutions**; scope `all` adds
    aircraft alerts and emergencies at or above a minimum severity.
  - Self-alerts are retried until the receiver accepts them; after a restart, alerts
    still active are re-announced after a 90 s grace. At most one message per condition
    every five minutes, and the final state always arrives; aircraft alerts are capped at
    30 an hour (critical exempt).
  - Delivery never blocks ingestion or the alert engine. The URL and optional header
    value are secrets: stored in `secrets.yaml`, never shown in logs, diagnostics or the
    API. **Send test** in Settings checks the receiver.
- **"Not sending" on the Feeders page** (#290): piaware, FR24, ultrafeeder and OpenSky
  read **Not sending** with the reason while the local decoder is down or silent, instead
  of **Up**; OpenSky is also judged on bytes actually sent. Brief blips (under about a
  minute) are not flagged. `GET /api/v1/feeders` gains an additive `not_sending` field.
- **SDR watchdog Health card** (#291): the Health page shows the host watchdog's state
  (armed, last action, restart budget) from a read-only status file. Opt in with the
  commented `/run/flightsite-sdr-watchdog` mount in `compose.yaml`; without it the card
  reads "Not installed". Diagnostics gain `sdr_watchdog` and `webhook` sections.
- **Aircraft age on the Live Map** (#209): the aircraft panel shows manufacture year and
  age when the metadata knows them.

### Changed
- **Sightings list speed** (#241, #272): the first page stays on its index once SQLite
  has statistics, and every sort key was measured over a three-year history. Searches
  combined with a date window stay fast on every SQLite version FlightSite runs with.
  While a list response takes over 2 s (text sorts over a very long window), the page
  pauses auto-refresh and says so.
- **Alerts page** (#211): the severity filter and page number live in the URL, so they
  survive a reload and the back button.
- **Host SDR watchdog hardening** (#294–#299; version 0.15.0, follows FlightSite):
  - an **arming gate**: it restarts nothing until it has seen the configured stats URL
    advance on this host, so a wrong URL can never restart a healthy decoder; the arming
    record lives in `/var/lib/flightsite-sdr-watchdog` and survives reboots;
  - a restart left incomplete (decoder stopped) is detected and followed by at most one
    guarded `docker start` of that container;
  - one hourly-budget slot is reserved for a dead decoder; a dongle already present at
    start is not treated as a reappearance; a stats cadence too slow to judge liveness is
    warned about or blocks restarts; one `docker inspect` per tick instead of several.
- Dependencies refreshed (Dependabot backlog), including FastAPI 0.141 → 0.165 (which
  brings `opentelemetry-api` into the image; no SDK or exporter is installed or
  configured, so nothing leaves the host) and MapLibre GL 6.6 → 6.19.

### Fixed
- The amber **Not sending** / **Degraded** pill and the escalated connection chip now
  meet WCAG AA contrast in both themes (#324).
- Live Map under `npm run dev`: React StrictMode no longer leaves the camera on the
  placeholder location (#267).
- Alert-match and diagnostics requests report a lost connection as a network error, like
  the rest of the app (#212).

### Development
- Backend CI runs in parallel (pytest-xdist): about 15 min → 5–7 min (#305), with the
  80 % coverage gate kept over the whole suite. The banded-flush timing flake (#260) and
  the Windows kill-drill flake (#255) are fixed.
- Playwright coverage for the basemap switch and tile-outage overlay (#210); the
  accessibility spec now checks the not-sending and degraded states on purpose.
- Visual-regression `node_modules` volumes reinstall when the lockfile changes (#244).
- Dependabot no longer reopens TypeScript 7 or node 25 PRs (#309 tracks TypeScript 7);
  uv 0.13.10 everywhere, matching the backend image.

### Upgrade notes
- FlightSite: no migration and no required configuration change. Take a backup first
  as usual, then `docker compose pull && docker compose up -d`.
- **If you run the host SDR watchdog, re-run its installer from the v0.15.0 checkout**
  (`sudo deploy/sdr-watchdog/install.sh`) — it upgrades in place and adds the
  `/var/lib/flightsite-sdr-watchdog` state directory. After the upgrade it starts
  **unarmed** and arms on the first stats.json advance (normally within seconds); until
  then it restarts nothing.
- To see the watchdog on the Health page, uncomment the
  `/run/flightsite-sdr-watchdog` read-only mount in `compose.yaml`.
- To get alerts outside the browser, enable Settings → Webhook and press **Send test**.

### Known issues
- #323: an aircraft search combined with a type or classification filter can be slow on
  an install whose database has no SQLite statistics yet (pre-existing).
- #321: text sorts (tail, type, operator) over the whole history have not yet been timed
  on a Raspberry Pi 4; the auto-refresh pause covers the slow case.
- #318: the Health page does not yet show webhook delivery state (diagnostics does).
- Smaller follow-ups: #309, #314, #315, #316, #320.

## [0.14.0] — 2026-11-28

A dongle that drops off USB now costs seconds of decoder downtime instead of hours. On
2026-11-27 the receiver's RTL-SDR re-enumerated after a USB flap and the decoder stayed
dead for 18 h 41 m, because ultrafeeder's `devices:` mapping only exposes the USB nodes
present when the container starts. FlightSite itself is unchanged — no schema change, no
configuration change; everything new is optional, for the decoder stack beside it.

### Added
- **Ultrafeeder hot-plug configuration** (`deploy/sdr-watchdog/compose.ultrafeeder.example.yaml`,
  docs/INSTALL.md "SDR dongle resilience"): replace the ultrafeeder `devices:` line with a
  `/dev/bus/usb` bind mount and `device_cgroup_rules: ["c 189:* rwm"]` (upstream's own
  recommendation), so readsb reopens a re-enumerated dongle by itself (≈ 18–26 s after it
  settles, measured on a Pi 5). Read docs/SECURITY.md §11 first: the rule lets the
  container open any USB device node.
- **Host SDR watchdog** (`deploy/sdr-watchdog/`, optional, ADR-0018): a small Python 3.11+
  systemd service (standard library only, hardened unit) whose only action is
  `docker restart` of the decoder container:
  - when readsb stops processing samples while the dongle is present and settled
    (the incident's failure mode; recovered ≈ 30 s after settle on hardware);
  - once after every settled dongle reappearance (`SDRWD_RESTART_ON_REAPPEARANCE`, default
    on), because ultrafeeder turns an RTL-SDR **bias tee** back on only at container start —
    without it, a power-cutting replug leaves a bias-tee-powered LNA dark while samples keep
    flowing (found on hardware: 0 messages for 49 min; with the watchdog, reception was back
    ≈ 29 s after a physical replug).
  - Guarded: startup grace, settle, verify window, backoff counted from each attempt, an
    hourly restart budget kept across watchdog restarts, never `docker start` on a stopped
    container, skips for paused/restarting/missing containers, every decision line names
    the stats error, and the installer refuses a stats URL it cannot read (`--force` to
    override). Feeders are only observed — they reconnect by themselves.
  - Install from a tagged checkout: `sudo deploy/sdr-watchdog/install.sh` (README there).
    Its version follows FlightSite's.
- `host-tools` CI workflow (ruff, mypy --strict, pytest on Python 3.11 and 3.13, shellcheck)
  and a Dependabot entry for the watchdog.

### Security
- `certifi` 2026.7.22 → 2026.11.20 in the backend lockfile for GHSA-6q48-6c7w-9gw2 /
  PYSEC-2026-4320 (bundled emSign root CAs; CRITICAL in the image scan) — shipped in the
  backend image.
- Frontend lockfile `npm audit fix` for high advisories in development and test tooling
  (vitest GHSA-qxg6-89mg-rqv8 and GHSA-xp26-3454-mjgp, undici, minimatch, launch-editor);
  none of it is shipped to the browser. Three moderate advisories remain below the gate.

### Documentation
- ADR-0018 (host-side SDR watchdog) and a SPEC §11 amendment: FlightSite still does not
  decode or manage the decoder; the repository may ship optional, separately installed
  helpers for it. SECURITY §11, RISKS R-13, INSTALL, and the design note
  `docs/design/103-sdr-watchdog.md` with the hardware results.

### Upgrade notes
- FlightSite: no migration and no configuration change —
  `docker compose pull && docker compose up -d`.
- The hot-plug compose change and the watchdog are opt-in and apply to the **decoder
  stack**, not to FlightSite's compose file. Apply the compose change with
  `docker compose up -d ultrafeeder` (a recreate; `restart` is not enough). If your
  ultrafeeder uses `READSB_ENABLE_BIASTEE`, install the watchdog too — the compose change
  alone cannot re-enable the bias tee after a power-cutting replug.
- If ultrafeeder's web UI is not on host port 8080, set `SDRWD_STATS_URL` in
  `/etc/flightsite/sdr-watchdog.env` before installing.

### Known issues
- Watchdog follow-ups: #294 (arming gate against a misconfigured stats URL), #296 (a
  killed `docker restart` client), #295 (CPU of per-tick `docker inspect`, ≈ 1.5 % of a Pi 5
  core), #297, #298, #299, #292; FlightSite does not yet mark piaware/OpenSky "not sending"
  while the decoder is down (#290) or show the watchdog status (#291); out-of-browser
  `decoder_down` notification is an open decision (#293).
- Carried over: #305 (backend CI duration), #272, #267, #260, #255, #244, #241, #153
  (deferred), #209–#212.

## [0.13.1] — 2026-10-06

A patch for the Feeders page: ADS-B Exchange and AeroDataBox could be shown offline for
hours while both were feeding. No schema change.

### Fixed
- **False feeder outages.** The ADS-B-out state of an ultrafeeder connector is read from
  the container's log — the latest "Connection established" or "disconnected" line.
  Such a line is only the state while the container keeps logging; readsb reconnects
  within seconds, and with ultrafeeder's `LOGLEVEL=error` (or readsb's `--quiet`) the
  reconnection is never logged, so a disconnect could stand until the next restart. The
  probe now also watches the newest line of *any* kind: after an hour without one the
  last transition is withheld either way, the feeder is judged on MLAT, and the card
  says "ADS-B out: not observed" with a message naming the silence. A newer transition
  is honoured as soon as it appears, and every transition the probe acts on is written
  to the backend log with its timestamp and text (#276)
- The ADS-B-out chip read an unknown state as "disconnected"; it now reads "not observed"

### Security
- `source-map-js` 1.2.1 → 1.2.2 in the frontend lockfile for GHSA-68fv-2mgg-jv7q (high;
  a transitive development dependency of the build tooling, never shipped to the browser)

### Upgrade notes
- No migration and no configuration change: `docker compose pull && docker compose up -d`.
- On a receiver whose ultrafeeder runs with `LOGLEVEL=error`, the two connector feeders
  will show "ADS-B out: not observed" and be judged on MLAT. Restoring ultrafeeder's
  default log level makes the ADS-B-out signal observable again; it is not required.
- The false outage episodes already recorded, and the availability figures they distort,
  are not rewritten.

### Known issues
- Where the disconnect lines behind the false outages came from is not established; this
  release records the evidence for the next occurrence (#276, closed with the fix)
- Carried over: #272, #260 (two more hits on 2026-10-06), #267 (remainder), #255, #241,
  #244, #153 (deferred), #209–#212

## [0.13.0] — 2026-10-05

A round of interface work on the Analytics and Sightings pages: rankings you can read,
a Today view that draws the day hour by hour, and a Sightings page that shows a time
window three ways and sorts by any column. No schema change.

### Added
- **Sightings by window.** The Sightings page takes the Analytics presets — Today (the
  default), 7 days, 30 days, This year, Since T0 — and heads the window with a live
  summary: sightings, distinct aircraft, distinct types, and aircraft never seen before
- **Group by Sightings / Aircraft / Types.** The same window as the log, as one row per
  distinct aircraft, or as one row per distinct type. Since T0 grouped by aircraft or by
  type lists every discrete airframe or type the receiver has ever heard. A type row
  opens the aircraft of that type; anything first heard inside the window carries a
  "New" / "First sighting" badge
- **Sortable headers on the Sightings page.** Every column of the aircraft and type
  lists, and every column of the log except Classification and Status, sorts its list:
  one click sorts, a second reverses. Words start A to Z, numbers and times largest and
  latest first; unknowns sort last either way; the sort is kept in the URL
- **Today, by the hour.** On a one-day window the Analytics time-series cards —
  aircraft & sightings, maximum detection distance, receiver activity,
  military / government / police activity, never seen before — are drawn hour by hour
  on a shared axis instead of as a single point or bar that showed nothing without a
  mouse-over
- API, all additive: `GET /api/v1/analytics/hourly`, `/analytics/counts`,
  `/analytics/aircraft` and `/analytics/types` (the last two paginated, with `sort` and
  `order`); `preset` on `GET /api/v1/sightings`, `first_sighting` on its rows, and seven
  more sort keys (`ended_at`, `tail`, `aircraft_type`, `operator`, `lowest_altitude_ft`,
  `highest_altitude_ft`, `position_count`); `owner` on the airframe rows of
  `top-aircraft` and the rarity lists

### Changed
- **Top aircraft** is a table rather than a horizontal bar chart: the tail number (or the
  hex when no registration is known), linked to the aircraft's history; the type in
  words — `Airbus A220-300` — with the designator beneath; who flies it; and the sighting
  count. "Who flies it" is the operator, falling back to the **registered owner**
  (labelled as such, since it is as often a leasing trust as an airline) and then the
  operator group
- **Top types** leads with the long-form type name over its designator and gives the
  number of distinct airframes beside the sightings; **Top operators** does the same
  for operators
- **Locally rare** uses the same table format, full width, its two lists side by side
- The Sightings page's raw from/to date inputs are replaced by the presets

### Fixed
- The Aircraft, Sightings and Activity pages could not be scrolled to their end: the
  table was cut off after about ten rows and the pagination was never on screen (#270;
  present in v0.12.0 and earlier)
- Pages that draw charts (Analytics, Receiver, Feeders) showed two vertical scrollbars;
  each page now has one
- The backend image upgrades its Debian base packages at build time, the counterpart of
  the frontend image's `apk upgrade`: the pinned base tag predated the fix for libpcre2
  CVE-2026-103111 (HIGH), which the image scan flagged on every build
- The development server proxies the live WebSocket (`npm run dev` hung on
  "Connecting"; part of #267)

### Upgrade notes
- No migration and no configuration change: `docker compose pull && docker compose up -d`.
- The type names and operators come from the imported metadata registries (Settings →
  Metadata → Update Aircraft Metadata); an aircraft no registry describes shows
  "Unknown" and "—".
- The Sightings page no longer reads `from=` / `to=` from its address: a bookmarked link
  that carried dates opens on Today. `GET /api/v1/sightings` still accepts both. ### Known issues
- Sorting the Sightings log by one of the new columns over **Since T0** scans every
  sighting; on a multi-year history this has not been measured and may be slow on a
  Pi (#272). Within Today / 7 days / 30 days it sorts only that window
- #267 (remainder): under `npm run dev` only, React StrictMode leaves the map camera
  on its placeholder; production builds are unaffected
- Carried over: #260 (a DB-flush timing test that can exceed its budget on a slow CI
  runner), #255, #241, #244, #153 (deferred), #209–#212

## [0.12.0] — 2026-10-02

Aircraft on the Live Map now look like what they are. The three-shape icon set is
replaced by twenty-one first-party silhouettes chosen by type designator, category or the
aircraft's own emitter category, with military and government aircraft tinted as a
secondary cue. Demo mode shows the whole set. No schema change.

### Added
- **Bespoke aircraft silhouettes** (SPEC §34): Cessna-style high-wing single, Cirrus,
  low-wing single, light twin, twin turboprop, business jet, narrowbody, widebody twin,
  widebody three/four-engine, fighter, bomber, tanker (boom and all), military transport,
  maritime patrol, helicopter (redrawn), tiltrotor, tandem rotor, glider and UAV, beside
  the unchanged generic fallback and its on-the-ground form. The type level keys on the
  ICAO designator the metadata registries resolve (`C172`, `SR22`, `B738`, `A388`,
  `F16`, `K35R`, `H47`, …); every backend `icon_category` and the emitter categories
  `A1`–`A7`, `B1`, `B4` and `B6` map to a shape, so an aircraft with no registry entry
  still draws what its transponder says it is. Original MIT artwork, recorded in
  `docs/LICENSES.md`
- **Classification tint** (SPEC §36): each silhouette is drawn in a civil, a military
  (olive) and a government / law-enforcement (blue) palette, chosen from the published
  classification flags alone. The shape stays the primary cue and the classification is
  always also stated in text, so nothing is said by colour alone
- **Demo airframes for every shape**: commercial, rare, first-ever and MLAT demo profiles
  carry a type designator and model with no operator — so a demo 737 is drawn as a 737
  while its classification stays honestly unknown — and fighters, a bomber and a Chinook
  join the demo military traffic. Ground traffic and the emitter-only helicopter are
  left as they were

### Changed
- The icon resolver's chain (type → category → emitter → generic) and its ground rule are
  unchanged; its tables are populated. A typed airliner keeps its planform while taxiing,
  so the ground icon now appears only on traffic no registry describes
- Sixty-four icon images (21 shapes × 3 palettes + the MLAT ring) register once per
  basemap style load, in parallel; a drawing that fails to decode is now reported in the
  browser console by name instead of silently leaving the map without aircraft, and the
  e2e suite probes a sample of registered images
- `docs/PRODUCT.md` describes the silhouette set and the tint; `docs/LICENSES.md` records
  the artwork's new location

### Upgrade notes
- No migration and no configuration change. `docker compose pull && docker compose up -d`
  is the whole upgrade; a backup first is still the documented habit.
- The new icons draw from `aircraft_type` and `classification`, which come from the
  imported metadata registries (Settings → Metadata → Update Aircraft Metadata). An
  install that has never imported metadata sees the emitter-category shapes (light,
  airliner, heavy, high-performance, rotorcraft, glider, UAV) and the generic fallback.
- Palette colours and the designator tables live in
  `frontend/src/features/map/aircraft/icons/`; a new silhouette is a drawing plus a table
  row.

### Known issues
- A P-8 and a 737-800 share a planform and differ only by tint (the P-8 is a 737); the
  detail panel states the classification. The KC-10 carries the `DC10` designator and the
  A330 MRTT the `A332`, so both draw as their civil airframes. Carried over: #255, #241,
  #244, #153 (deferred), #209–#212

## [0.11.0] — 2026-10-01

The post-v0.10.0 usability and observatory program (`docs/design/080-feature-program.md`),
shipped as one release: everyday usability first — units everywhere, every page in the
sidebar, keyboard shortcuts, sharing, list search, a phone Live Map that installs to a
home screen, map display controls — then the receiver as an instrument: readsb fields
FlightSite used to discard, alerts about the station itself, "What was that?", coverage
against the radio horizon, and richer alert rules.

### Added
- **Ten-section sidebar** — Activity, Health (with a roll-up status dot) and Feeders join
  the seven original sections (SPEC §10 amended by the owner, 2026-09-28) (#225)
- **Keyboard shortcuts** with a `?` sheet: `/` search, `L` layers, `F` filters, `H`
  recentre, `[` `]` step through interesting aircraft, `M` measure, `T` trails, `W`
  "What was that?", and `g` + a letter to go to any section; suspended while typing
- **Copy link, share and QR code** on the aircraft, sighting and Live Map views, for
  moving a view from a wall screen to a phone (#225)
- **System theme** option that follows the OS, and a sidebar collapse that is remembered
- **List search**: a filter box on Aircraft (ICAO, registration, any callsign the airframe
  has flown, type, operator) and an ICAO-or-callsign prefix on Sightings; `q=` on both
  list endpoints, matched case-insensitively from an index; the boxes wait for two
  characters (#226)
- **Phone Live Map**: below 768 px the floating cards become a bottom dock that opens one
  card at a time, and the aircraft detail panel becomes a draggable bottom sheet (#227)
- **Installable app**: a web app manifest and a hand-written service worker that caches
  only the app shell — never `/api/`, the live socket, tiles or anything cross-origin —
  with a "new version available — Reload" prompt (#227)
- **Map display controls**: toggles for range rings, the receiver marker and labels; label
  presets (full / compact / altitude only); optional short trails for every aircraft
  (30 points, 2 minutes); a distance-and-bearing measure tool (#228)
- **Decoder fields**: readsb's emitter category, autopilot-selected altitude and emergency
  state are captured and shown; the category chooses the silhouette when no metadata
  exists and joins the category filter; the decoder's emergency state (general, lifeguard,
  minimum fuel, no radio, unlawful interference, downed) is an emergency source beside
  squawks 7500/7600/7700, never double-notified (#229)
- **Receiver self-alerts**: browser notifications when the message rate collapses against
  the same hour-of-week baseline, when the decoder is disconnected, or when a feeder goes
  offline — once per episode with a restore, a Settings section, an *Active self-alerts*
  card on Health, and a `self_alerts` diagnostics block (#231)
- **"What was that?"** (`GET /api/v1/overhead`): the aircraft whose stored position fixes
  came closest to the receiver near a chosen moment, from the Live Map, the phone Activity
  sheet, the Activity page or `W`; every result is a stored fix, never interpolated (#233)
- **Coverage by altitude** on the Receiver page: the furthest aircraft heard per 5° sector
  in three altitude bands against the 4/3-earth radio horizon from the antenna height,
  with findings that name sectors reaching under 60 % of the horizon ("likely
  obstruction") (#230)
- **Richer alert conditions**, still a flat AND: squawk sets, callsign and registration
  patterns, ground-speed and vertical-rate bounds, emitter category, and a polygon drawn
  on a mini-map in the rule builder (with a keyboard-accessible text fallback) (#232)

### Changed
- The **units preference** is honoured on map labels, the activity feed's range records,
  the Feeders range tile and the display-radius notice, which always printed ft / nm
  before; a guard test now fails on any new hard-coded unit suffix (#224)
- **Antenna height is above ground level** (owner decision 2026-09-30): the field is
  labelled so in the wizard and Settings, and "What was that?" no longer subtracts it from
  the aircraft's altitude
- Migration **0018** adds four case-insensitive prefix indexes for list search; the
  metadata import drops and rebuilds the two on `aircraft_metadata_resolved` around its
  swap, so the writer hold stays within ~4 % of before
- Migration **0019** adds the nullable `aircraft.emitter_category` column
- Migration **0020** adds `range_by_bearing_band_daily` (72 sectors × 3 bands a day,
  kept indefinitely like `range_by_bearing_daily`)
- Alert rule conditions are stored as a versioned document (`version: 2`); v1 rules load
  unchanged and are rewritten only when next saved
- The frontend builder image and CI run on Node 24 LTS; vitest 5; Dependabot watches the
  uv-managed backend
- The visual-regression fixtures were re-recorded and every baseline retaken; the Receiver
  baseline viewport grew for the coverage card, and phone baselines were added
- The in-suite perf smoke run takes 21 ticks so a per-tick p95 is not a single stalled
  runner tick (#240)

### Fixed
- Filters button no longer overlaps the Layers card header; Basemap, Layers and Filters
  stack in one column (#245)
- A failed Feeders page is labelled "Feeders", not "Receiver", by the error boundary
- Receiver is no longer highlighted in the sidebar on the Feeders page
- The analytics busiest-hour test no longer collides with itself within two hours of the
  receiver's local midnight, which had failed every Dependabot PR's backend job (#221)
- `undici` and `brace-expansion` advisories of 2026-09-30 cleared (dev dependencies)

### Upgrade notes
- **Back up first** (`docker compose exec flightsite-backend flightsite-backup create`):
  three migrations run on first start. 0018 builds four indexes, 0019 adds one column,
  0020 creates one empty table. Pre-flighted on a copy of a 590 MB production database
  (112,771 sightings, revision 0017): the index build took about 16 s and the whole
  start, migrations plus the startup integrity check, 55 s on a desktop; foreign keys
  checked clean.
- **Set the antenna height** (Settings → Receiver, *above ground*) to see the radio horizon
  and obstruction findings on the Receiver page; the coverage chart fills from the day of
  the upgrade onward.
- **Install to a phone** requires a secure context: HTTPS or `localhost`. Over plain HTTP
  on a LAN address the phone layout works but there is no install prompt or offline shell.
- Receiver self-alerts are on by default with a 40 % / 15 min rate threshold and a 5 min
  decoder threshold; the rate condition stays in "learning" until two weeks of hourly
  history exist. Demo installs script a decoder outage at :30 every hour.

### Known issues
- The kill-drill test fails in most full local runs on Windows and passes alone (#255);
  the unfiltered Sightings page may switch to a full scan once SQLite statistics exist
  (#241, to confirm); the visual-test container keeps a stale dependency volume after a
  package change (#244); #153 remains deferred; review follow-ups #209–#212 remain open

## [0.10.0] — 2026-09-26

FlightSite now watches the networks the receiver feeds. A Feeders page under
Receiver shows every feed's status, when it last sent data, its MLAT sync, gaps
in feeding with availability over a day, a week or a month, links to each
network and to its feed-stats page, and links to the other pages hosted beside
FlightSite.

### Added
- **Feeders page** at `/receiver/feeders`, reached from Receiver and Health:
  receiver uplink tiles (bytes out, messages and positions per minute, aircraft,
  MLAT inbound, dropped samples, max range); one card per feed with its status,
  since / last data sent, MLAT and ADS-B-out chips, an *Open* link and a *View
  stats on …* link; a gap timeline with availability over 24 h / 7 d / 30 d,
  scored over the span FlightSite actually observed; metric charts; and a Local
  pages card (#215)
- Feed kinds: `readsb` (the receiver's uplink), `piaware` (FlightAware),
  `fr24` (FlightRadar24), `ultrafeeder` (ADS-B Exchange, AeroDataBox and any
  other connector: MLAT stats over HTTP, ADS-B-out from container logs),
  `opensky_logs`, `docker_health`, `link_only`
- **Opt-in Docker socket** (`feeders.docker_socket`) for the feeds that publish
  their state only in container logs (OpenSky, the ADS-B-out legs); off by
  default, documented as a trust decision in `docs/SECURITY.md` and
  `docs/INSTALL.md`
- Settings → **Feeders**: poll interval, socket path, an entries editor with
  kind-dependent fields, local pages, and a masked per-feed *stats URL* (kept in
  `secrets.yaml`, reached through an internal redirect, never shown); an
  "Load the example" button fills the six-entry layout for a Pi running
  ultrafeeder + piaware + fr24 + opensky
- Health: a Feeders card (up / degraded / down / unknown, socket state); a down
  feed degrades the overall status without taking it down
- Activity: `feeder_offline` (high) and `feeder_restored` (info) events, with
  the outage length; both in the Activity page's filter
- Receiver page: a Feeders summary card
- API: `GET /api/v1/feeders`, `GET /api/v1/feeders/{name}/history?window=`,
  diagnostics `feeders` section, `counters.feeder_poll_failures`
  (`docs/API.md` §3.12)
- ADR-0017 (feeder status sources and the opt-in Docker socket); SPEC notes in
  §10, §67 and §79

### Changed
- Migration **0017** adds `feeder_episodes` and `feeder_samples`; it creates
  two empty tables and moves no data
- The visual-regression fixtures gained the Feeders view; the Receiver baseline
  was re-taken for the summary card

### Fixed
- Setup wizard: the location map's marker follows the just-typed coordinate
  (a dependency the map memo had missed)
- Feeder status writes survive the poll task being cancelled at shutdown, so a
  stop can no longer strand the writer connection or leave an episode open
  (#218)

### Upgrade notes
- **Back up first** (`docker compose exec backend flightsite-backup create`).
- Nothing is watched until feeds are configured: Settings → Feeders → *Load
  the example*, adjust hosts and ports, save. Entries poll over HTTP without any
  further setup.
- To watch OpenSky and the ADS-B-out legs, mount the Docker socket into the
  backend container read-only and set `feeders.docker_socket`
  (`docs/INSTALL.md` "Feeders"); this grants the container root-equivalent
  access to the Docker daemon on most hosts — leave it off if that is not
  acceptable, and those feeds read `unknown`.
- Paste each network's feed-stats page URL into the Feeders section (stored in
  `secrets.yaml`); FlightAware's is filled from piaware automatically.

### Known issues
- #153 (clean Raspberry Pi 4 qualification on non-SD storage) remains deferred
  by the owner; review follow-ups #209–#212 remain open

## [0.9.0] — 2026-09-25

Every page is now expected to be useful *and* robust: a formal site review
found 71 things that were wrong, misleading or fragile, and this release fixes
all of them. Underneath, a full metadata import no longer stalls the live
pipeline, and the diagnostics say which consumer fell behind.

### Fixed — correctness
- **Analytics, Receiver and Today at a Glance read the right day.** The
  rollup writers captured the receiver timezone once at process start, which
  on every fresh install is `UTC` because the setup wizard writes the
  timezone after the backend has booted; "today" then read a day that held
  nothing. The writers now resolve the live timezone on every pass, and an
  install whose rollups were built under another zone rebuilds them once on
  the first boot after upgrade, one day per transaction (#205, R1-02/R3-01)
- **Switching the basemap keeps every layer.** One click on the basemap
  picker removed aircraft, range rings, receiver marker, airports, airspace
  and the selected track until a reload (R1-01)
- Ascending sorts on the Aircraft and Sightings tables put unknown values
  last instead of first, so "closest approach" no longer answers with
  aircraft that have none (R2-01)
- An open sighting reports its running duration and "still open" rather than
  `0s` / `Unknown`; an aircraft's cumulative observed time includes it
  (R2-02)
- Analytics no longer reports "never seen before" as two different numbers
  on one page; rollup-backed figures that are not computed yet read
  "Not computed yet" rather than `0` (R3-02/R3-03)
- "New busiest day" is judged on the receiver's calendar and never names a
  day as its own previous record (R1-17)
- Healthy status pills and the decoder test's "Connected" confirmation are
  legible in both themes; they were rendered in an on-accent colour on a card
  surface (R4-01)

### Fixed — robustness
- A render error or a mistyped URL shows an in-app error or not-found page
  instead of React Router's developer screen (R0-01/R0-02)
- The Live Map keeps its picture across a lost connection, marks it stale,
  polls the REST API while the socket is down, and the connection chip says
  what is happening; panels no longer assert an empty sky (R1-03/R1-04)
- Every history page, the Analytics and Receiver cards, the alert history
  and Today at a Glance refresh on their own and say when their data is from;
  a failed request keeps the last data on screen with a retry instead of
  unmounting the table (R2-03/R2-04, R3-05/R3-06, R4-05)
- The Health page keeps its last good payload when a poll fails and shows a
  stale banner with a retry (R4-04)
- A Settings save the backend rejects no longer leaves the section unsavable
  (R4-02); the setup wizard survives a browser refresh (R4-15)
- Phone width: the sidebar collapses to a rail with an overlay drawer below
  the `md` breakpoint, and tables collapse secondary columns with a visible
  scroll edge (R1-07/R2-08/R3-07/R4-06)
- Tile outages no longer draw the receiver at a development placeholder
  (R1-05); transport failures read as "FlightSite's backend is not
  responding." rather than `Failed to fetch` (R3-08/R4-19)

### Added
- Live Map: selected aircraft in the URL, "showing N of M" beside the
  filters, browser-notification status on the map, headings and skip links
  for every panel, a light basemap by default in the light theme, attention
  styling weighted by severity so a new install is not all "interesting"
- Aircraft detail: age from the manufacture year, tracker links that use the
  callsign when no registration is known
- Sightings: every row reachable by keyboard; the drawn path labelled as a
  sample of N of M points; the receiver's timezone named on every history
  page
- Activity: Alerts and Emergencies in the type filter, rows grouped by day
- Alerts: the history identifies the aircraft (callsign · type ·
  registration) and links to its sighting; tab and rule filter in the URL;
  watchlist names on rule cards; the app's own confirmation dialog for
  deletes; alert templates managed in one place — the Alerts page's Templates
  gallery (the Settings checkbox list is gone; the wizard's selection seeds
  the first run)
- Settings: metric conversion hints under nm/ft inputs; honest "Checking…" /
  "Unknown" metadata status; dates on values that can be weeks old
- Health: a Live events card naming each consumer of the live event stream
  with its shed count and backlog; frontend/API/schema versions with a warning
  on mismatch; shared metadata source names
- Receiver: unsupported decoder metrics hidden with one explanatory line;
  cardinal points on the range polar plot; units on every chart axis
- `GET /api/v1/diagnostics` gains `live_events`; `websocket.events_dropped`
  is now the WebSocket subscriber's own figure (#185)

### Changed
- A full **Update Aircraft Metadata** run no longer holds the database writer
  for the length of the resolution rebuild: resolution and classification
  are built page by page in a worker thread into two scratch tables
  (migration 0016) and installed with a set-based swap, so sighting
  persistence and alert evaluation keep up during an import (#185)
- API: nulls-last ordering on every list endpoint (§2.4); `open` and
  `elapsed_s` on sightings (§3.7); `lifetime.open_sighting_elapsed_s` (§3.5);
  `complete` on analytics rows, classification activity and summary, with the
  rollup-backed fields nullable when not computed (§3.8/§3.9); alert-match
  rows carry `callsign`, `registration`, `aircraft_type`,
  `closest_approach_nm`, `lowest_altitude_ft` (§3.10)
- The visual-regression fixtures and every baseline were re-recorded

### Upgrade notes
- **Back up first** (`docker compose exec backend flightsite-backup create`).
- Migration 0016 adds two empty scratch tables and moves no data.
- On the first boot after upgrade the analytics rollups are rebuilt once
  from the sightings history, one day per transaction; Analytics and the
  Receiver charts may lag a minute or two on a multi-year database while
  that runs. Receiver daily metrics older than the high-resolution window and
  the range-by-bearing history keep their original day key.
- The review itself is in `docs/reviews/2026-09-20-site-review.md`.

### Known issues
- #153 (clean Raspberry Pi 4 qualification on non-SD storage) remains
  deferred by the owner. Follow-ups from the review: #209 (aircraft age on the
  Live Map panel needs `manufacture_year` on the live payload), #210 (E2E for
  basemap switch and tile outage), #211 (severity/offset in the Alerts URL),
  #212 (consolidate the analytics-local error helper)

## [0.8.0] — 2026-09-19

The Analytics page's two headline rankings now explain themselves: an
aircraft is named by its tail number and type, and a type by its designator
and its long-form description.

### Added
- **Top aircraft** bars carry the registration (ICAO hex when none is known)
  and the ICAO type designator; the tooltip shows hex, type and model, operator
  and sighting count, and the screen-reader summary names identity and type
  (#198)
- **Top types** bars carry the designator's long-form description beside the
  shorthand — `B738  Boeing 737-800` — cut on the axis and whole in the
  tooltip, which also shows sightings, distinct aircraft and days seen (#198)
- `GET /api/v1/analytics/top-types` rows gain `description`: derived from the
  metadata already imported as the model string most of that designator's
  airframes carry, ties broken alphabetically, `null` when no airframe of the
  type has a model. No new dataset and no migration; `top-operators` rows
  carry `description: null` (`docs/API.md` §3.8)

### Changed
- Metadata strings (registrations, operator names, model descriptions) are
  HTML-escaped before they reach an ECharts tooltip
- The visual-regression fixtures and Analytics baselines were re-recorded to
  carry the new field and labels

### Known issues
- #153 (clean Raspberry Pi 4 qualification on non-SD storage) remains
  deferred by the owner; #185 (a full metadata import starves live consumers
  for the duration of the run) is open at low severity

## [0.7.0] — 2026-09-06

The tracker is empty. This release clears the six low-severity items that
remained after every open issue was triaged in v0.4.0, and it is the first
release with no known product bug of any severity.

### Added
- **Per-rule alert history**: each rule on the Alerts page has a *Show
  matches* control that filters the history to that rule, backed by a new
  `rule_id` filter on `GET /api/v1/alerts/matches` (#98)
- `metadata.source_url_overrides`: point any metadata dataset download at a
  mirror or a local fixture server, per source, from `config.yaml` or the
  environment; never applied to a request that carries a key (#112)
- Demo mode now carries a handful of military, government and police
  airframes, so those alert templates fire in demo and in the end-to-end
  suite (#112)

### Changed
- The alert engine no longer evaluates rules on a stale-aircraft event,
  which carries no new input; a removal no longer forces an immediate
  persistence flush; and the nearest-airport context keeps an inferred
  approach or departure through a two-minute dropout, so an aircraft that
  goes quiet on final does not lose its phase (#138)
- The map's label-density tier is driven by the number of labelled aircraft
  rather than by every live entry, so Mode S-only contacts no longer push
  labels into the sparse tier; anchor behaviour under sustained collision
  was measured against MapLibre's placement code and accepted as already
  bounded (#147)

### Fixed
- The WAL kill-drill test no longer fails on a slow or busy machine: it
  waits on the subprocess's own progress instead of a fixed window (#100)
- Every aircraft-layer style expression is validated against the MapLibre
  style specification in the unit suite, so an invalid expression fails a
  test instead of failing silently in the browser (#96)

### Upgrade notes
- No database migration: `docker compose pull && docker compose up -d`.
- No configuration change is required; the URL overrides are optional.

### Known issues
- The Raspberry Pi 4 SSD performance qualification (#153) remains deferred
  by the owner; the Pi 5 NVMe baseline is the current reference run. No
  other issue is open.

## [0.6.1] — 2026-09-05

A same-day hotfix that supersedes v0.6.0, which must not be installed on any
database that already holds sightings.

### Fixed
- **Migration 0015 no longer hangs and fails on a populated database** (#178).
  The `sightings` rebuild ran its `DROP TABLE` with foreign-key enforcement
  on, so every existing sighting triggered full scans of child tables that
  carry no index on their sighting column, and the statement would end in a
  constraint error after minutes of work; the upgrade of the owner's
  receiver hung for five minutes and was rolled back from its pre-upgrade
  backup. The rebuild now disables foreign keys while no transaction is
  open, verifies them with `PRAGMA foreign_key_check` after the rename, and
  restores enforcement afterwards. It is also resumable: an install that
  tried v0.6.0 and was left with the directory tables, the new column, its
  sighting indexes dropped and an empty rebuild table completes the same
  migration to the same end state
- Migration tests now seed every child of `sightings` before upgrading, and
  the release checklist requires the adjacent-version upgrade test against
  a populated data directory before a release PR opens; the discipline for
  SQLite table rebuilds is written down in `docs/DEVELOPMENT.md`

### Upgrade notes
- Everything in the v0.6.0 notes applies, including **take a backup first**
  and the one-time *Update Aircraft Metadata* run to import the routes
  dataset.
- If you already attempted v0.6.0 and it hung: stop the stack, pin the
  v0.6.1 images, and start — the corrected migration resumes from where the
  failed one stopped. If you restored your backup instead, upgrade normally.

## [0.6.0] — 2026-09-05

Origin and destination without an API key. The Virtual Radar Server
standing-data route directory becomes the primary source of routes — imported
on demand, 620,000 scheduled callsigns under a public-domain licence — and
AeroDataBox is consulted only for callsigns the directory does not know.
SPEC §28 was amended by the owner to admit it (ADR-0016).

### Added
- **Offline route directory**: a `routes` dataset under Settings → Metadata,
  fetched by *Update Aircraft Metadata* from the VRS standing-data repository
  (7 MB, routes only; CC0-1.0). Once imported, every scheduled callsign is
  resolved locally with provenance `vrs`; the route worker runs with or
  without an AeroDataBox key, and with no key it makes no external call at
  all. Migration 0015 adds `route_directory`, `route_cache.source`, and
  admits `vrs` on `sightings.route_source`
- **Inferred route end**: when no source knows a callsign but the aircraft
  has been seen departing or arriving at a field, the detail panel shows
  that airport as the inferred origin or destination, visibly marked as
  inferred and never written as a route (SPEC §28)
- **Last-known route**: an expired cached route is kept when neither the
  directory nor the provider can answer — budget spent, breaker open, rate
  limited, offline, or no key — logged once a day and counted on the Health
  page
- Health page: the enrichment card names the provider (AeroDataBox or
  "Directory only"), directory hits, and last-known routes served; Settings
  → Metadata shows the routes dataset with its credit and honest row-count
  nouns

### Changed
- A directory route contradicted by the aircraft's own departure or arrival
  is invalidated and re-asked of AeroDataBox once, so a changed schedule is
  caught by the sky rather than by waiting for the next dataset import
- Adding or removing the AeroDataBox key is adopted in place: removing it
  no longer stops directory lookups, adding it starts online lookups for
  misses without a restart
- CI performance gates carry headroom sized from their recorded flakes
  (`ingest_duty_cycle` asserts 0.9 of a poll, `ingest_apply_ms` 800 ms; the
  metadata latency test gates the median); the Raspberry Pi budgets are
  unchanged (#166, #170)

### Fixed
- A provider swap closed the old HTTP client before installing the new
  provider, so a lookup racing the swap could rebuild a client with the key
  that had just been removed; the new provider is now installed first
- Frontend runtime image: every Alpine package with a published fix is
  upgraded at build time (seven HIGH util-linux advisories on the pinned
  nginx base)

### Upgrade notes
- **Migration 0015 rebuilds the `sightings` table** to admit the new route
  source (measured: about a second per 200,000 sightings on an SSD, so of
  the order of ten seconds for a three-year history; longer on an SD card).
  **Take a backup first**: `docker compose exec flightsite-backend
  flightsite-backup create`, then `docker compose pull && docker compose
  up -d`.
- After upgrading, run **Settings → Metadata → Update Aircraft Metadata**
  once to import the routes dataset; until then the directory is empty and
  behaviour matches 0.5.0. Re-run it every few weeks to pick up schedule
  changes.
- Diagnostics gain `enrichment.provider`, `cache.directory_hits` and
  `cache.stale_served`; `provenance.route` may now be `vrs`.

### Known issues
- Six low-severity items remain open (#96, #98, #100, #112, #138, #147);
  the Raspberry Pi 4 SSD qualification (#153) is deferred by the owner.

## [0.5.0] — 2026-09-04

A credit-economy release for route enrichment, plus airport names. Measured
on the owner's receiver, v0.4.0 spent roughly one AeroDataBox lookup per
airline callsign per day — 2,200 to 2,650 a day — faster than the feeder
programme earned them. This release makes each scheduled flight cost one
lookup a week, then one a month, caps the daily spend, and stops paying for
flights the provider will never describe.

### Added
- **Daily lookup budget** (`enrichment.daily_lookup_budget`, Settings →
  Enrichment; 0 = uncapped): lookups stop when the day's budget is spent and
  resume at midnight UTC. The count is taken from the route cache, so it
  survives restarts. Pending lookups are spent in priority order — aircraft
  matching an alert rule first, then aircraft inside the display radius, then
  the rest, with refreshes of already-known routes last
- **Route cache lifetime** (`enrichment.route_ttl_days`, default 7, 1–30):
  a found route is kept for a week, keyed by callsign alone instead of
  callsign-plus-day, so a callsign seen twice in one day costs one lookup and
  a daily flight costs one a week. Both settings apply on save
- **Learned schedules**: a route confirmed identical on three separate days
  is frozen for thirty days (migration 0014 adds `confirmations` and
  `first_fetched_ms` to `route_cache`)
- **Airport names beside route idents**: every `route` object carries
  `origin_name` and `destination_name` resolved from the local airports
  table (slice 027), and the aircraft detail panel and sighting detail show
  "KATL · Hartsfield-Jackson Atlanta Intl" instead of the ident alone. No
  provider call is involved; names are `null` until an airports import has
  run
- Health page: the enrichment card shows budget used and remaining, the
  reset time, and cache hits / misses / learned routes; diagnostics gain
  `enrichment.budget` and `enrichment.cache`

### Fixed
- **Legally restricted flights no longer burn credits or trip the breaker**
  (#165): an HTTP 451 from AeroDataBox is now cached as `restricted` for the
  route lifetime, logged with its own reason, and never counted as a provider
  failure. Before, one blocked business jet was retried nine times in twelve
  minutes and paused every other lookup for five minutes, twice
- A cached route contradicted by the aircraft's own behaviour — a latched
  departure or arrival at an airport that is neither end of the route — is
  invalidated and re-fetched once, so a changed schedule is caught without
  waiting out the cache lifetime
- Negative answers (no schedule for a callsign) are remembered for 24 hours
  instead of one

### Upgrade notes
- **Migration 0014** rebuilds `route_cache` (a few thousand rows at most).
  Take a backup first: `docker compose exec flightsite-backend
  flightsite-backup create`, then `docker compose pull && docker compose up -d`.
- After upgrading, set **Settings → Enrichment → Daily lookup budget** to
  what your credit source sustains; the default is uncapped, which preserves
  the previous behaviour apart from the cache changes above.
- Cached routes from before the upgrade keep their day-bucketed keys and
  expire within hours; the new cache warms over the first week.

### Known issues
- The `ingest_duty_cycle` performance gate has no CI headroom and can fail
  on a contended shared runner (#166); a re-run is the remedy until headroom
  lands. Six low-severity items and the deferred Pi 4 SSD qualification
  (#153) remain open. A free route source ahead of AeroDataBox is an owner
  decision (#168).

## [0.4.0] — 2026-09-04

Settings that take effect when you save them, and alerts that reach you
wherever the tab is. Route enrichment, decoder statistics and browser
notifications no longer depend on a backend restart or on which page happens
to be open — and every open issue is now triaged by severity.

### Added
- **The Alerts page's "Notified" marker now means something**: a match is
  marked notified when a browser notification was actually shown for it, via
  a new idempotent internal endpoint
  (`POST /api/internal/alerts/matches/{id}/notified`); alert activity events
  carry the `match_id` the client needs (#104)
- "Applies on next restart" badges on every Settings section or field that
  still needs one — Retention, the timezone selector, the OpenSky toggle —
  and none on the Enrichment section, which no longer does (#161)
- ADR-0015 (the app shell owns the live WebSocket) and ADR-0014 (the measured
  `sighting_tracks` storage cost is accepted for v1): `docs/DATA_MODEL.md` §9
  now predicts ~1.7 GB/year for a typical receiver and ~20 GB/year at the
  SPEC §5 envelope, replacing the 1.0–1.2 / 12–14 GB/year design estimate,
  with the page-size and rowid remedies recorded as a backlog item (#114)
- A severity scale for the issue tracker (`severity:critical/high/medium/low`,
  `release-gate`, `decision`), documented in `docs/DEVELOPMENT.md`; SPEC §114's
  bug gate is now a label query named in `docs/RELEASE.md` (slice 067)

### Changed
- **Browser notifications arrive on every FlightSite route**, not only while a
  tab sits on the Live Map — SPEC §48's "while FlightSite is open in the
  browser" as written. Clicking one brings the tab back to the map with the
  aircraft selected. The live picture and activity tail now reset on
  connection loss rather than on navigation; the selection and its track
  reset when leaving the map (#105)

### Fixed
- **Route enrichment applies when you save it.** Enabling AeroDataBox,
  disabling it, or pasting a new key takes effect immediately; previously the
  provider was built once at startup, so a key added after boot produced no
  origin/destination until a restart, with the Settings section claiming
  "Applies immediately" all the while (#161)
- **Decoder statistics populate after the setup wizard** (messages,
  positions, RSSI, decoder uptime) without a restart: the receiver-metrics
  service can now be given its `stats.json` poller after it has started
  (#129)
- **Aircraft marker and trail share one clock**: live track points are dated
  by the decoder's fix time rather than arrival, so the marker no longer
  leads its own trail head by up to a nautical mile, a backfilled history
  merges with no seam, and a new position never inherits a stale age from the
  previous report (#145)
- `docs/CONFIGURATION.md` tells the truth about alert templates (they apply
  on save since 0.3.0) and about which settings still need a restart

### Upgrade notes
- No database migration in this release: `docker compose pull && docker
  compose up -d`.
- Alert matches recorded before this release keep reading "not notified";
  the marker is written only from this release on.
- Every open FlightSite tab now holds one WebSocket whichever route it is on;
  previously only Live Map tabs did.

### Known issues
- Six low-severity items remain open (#96, #98, #100, #112, #138, #147). The
  Raspberry Pi 4 SSD qualification (#153) is deferred by the owner; the Pi 5
  NVMe baseline (`docs/PERFORMANCE.md` §5.5) is the current reference run.

## [0.3.2] — 2026-09-03

The Military filter comes alive, and the performance story gets its first
fully-passing hardware qualification.

### Added
- Measured Raspberry Pi 5 (NVMe) performance baseline in
  `docs/PERFORMANCE.md` §5.5 — **all 12 metrics pass**, confirming the Pi 4
  baseline's duty-cycle failure was SD-card write stalls (#132; the clean
  Pi 4 calibration run is tracked as #153)
- Five performance budgets promoted from trend-tracked references to hard
  CI gates on the strength of that run (`ws_fanout`, `db_read`,
  `analytics_query`, `startup`, `recovery`) — no budget value changed in
  either direction

### Fixed
- **The Military quick-filter chip works** once aircraft metadata is
  imported: it was hard-disabled since the pre-metadata era. It now enables
  on real metadata availability (Mictronics/FAA/OpenSky — an airports-only
  import doesn't count), mirrors the filter drawer's checkbox, and when
  disabled its tooltip says exactly what to do (Settings → Metadata). The
  drawer's outdated "arrives in a later slice" notes now tell the
  present-tense truth (#151)

## [0.3.1] — 2026-09-02

A same-day patch for two owner-reported live-map irritations.

### Fixed
- **Aircraft labels no longer blink**: the density-driven label tier latches
  through a hysteresis band (callsign-only above 60 visible aircraft,
  full stack again below 50) instead of flapping on a single threshold, and
  a colliding label now tries the other sides of its aircraft
  (`text-variable-anchor`, per-anchor justification) before MapLibre hides
  it; the selected aircraft's label remains always visible (#143)
- **Aircraft markers no longer oscillate forward and back**: position fixes
  are dated by the decoder's own `seen_pos` age instead of their arrival
  time, so dead reckoning projects from the moment the fix was actually
  measured and consecutive projections hand over continuously — the
  per-decode backwards step (fix age × ground speed, ~0.1–0.3 nm at jet
  speeds) is gone (#144)

## [0.3.0] — 2026-09-02

A fresh-install polish and live-picture correctness release, driven by the
owner's Raspberry Pi deployment: the setup wizard now starts ingestion without
a restart, the live map's count and tracks now tell the truth, and OpenSky
joins the metadata sources.

### Added
- OpenSky Network aircraft database as an opt-in metadata source: default-off,
  fetch-on-demand, filling gaps below Mictronics and FAA precedence; licensing
  status recorded in ADR-0013 and `docs/LICENSES.md`, and surfaced beside the
  Settings toggle
- Measured Raspberry Pi 4 performance baseline in `docs/PERFORMANCE.md` §5.4
  (contended-run, 11/12 budgets met; the ingest duty-cycle finding is tracked
  in #132) (#101)

### Fixed
- **First-run installs no longer need a backend restart**: saving the setup
  wizard now hot-starts decoder ingestion and applies the receiver location
  live (#122)
- **The live aircraft count now matches what the receiver actually hears**:
  aircraft are aged by the decoder's own last-heard report, so entries
  dump1090 retains for ~5 minutes after their last message expire on the
  documented 15 s stale / 60 s removal thresholds instead of inflating the
  count (measured 80 shown vs 59 audible before the fix); the stale "fading"
  state now actually occurs, and already-expired entries are never admitted
  (#134)
- **Clicking an aircraft now draws its whole current track**: the selected
  aircraft's trail is backfilled from its open sighting's stored path instead
  of accumulating only from the moment of selection; re-clicking no longer
  resets the trail, backfills self-correct across sighting boundaries, and
  the merge is robust to clock skew and out-of-order points (#133, #136,
  #137)
- WebSocket clients are no longer evicted by activity bursts on connect:
  activity events ship as batched frames (measured evictions in the
  first-connect scenario: 20 → 0) (#99)
- FAA registry metadata updates no longer fail with HTTP 403 (the download
  now presents a browser-compatible User-Agent) (#121)
- Demo mode's "Today" and Analytics panels are no longer empty (demo data is
  stamped relative to now) (#107)

### Changed
- The Sightings page's default max-range sort is served by a covering index
  (first page ~92 ms → ~0.1 ms on a 3-year dataset) (#115)
- Backup archives compress at gzip level 6 instead of 9 — same ratio,
  ~2.7× faster (#117)
- VACUUM's 2× free-space refusal is now surfaced in the maintenance report
  and diagnostics instead of failing silently (#116)
- Pagination footers name what they count (e.g. "sightings") (#112)

## [0.2.0] — 2026-09-01

Everything between the live-radar MVP and a feature-complete observatory: full
history and analytics, the complete alerting stack with browser notifications,
operations tooling (backup/restore, maintenance, diagnostics), and a hardening
pass (performance gates, visual regression, accessibility, multi-year storage
qualification) driven by the first real-world Raspberry Pi deployment. This
release consolidates the roadmap's planned v0.2–v0.4 themes into one version.

### Added

**History & analytics**
- Aircraft page: the full seen-here fleet, sortable and filterable, with
  per-airframe history (#29)
- Sightings page with filtering and per-sighting detail incl. decoded track
  playback data (#30)
- Analytics backend and page: activity, rarity, altitude/distance
  distributions, records, and five time presets, all deep-linkable (#31, #32)
- Receiver metrics with retention/downsampling, and the Receiver page:
  message rates, range envelope, signal statistics (#33, #34)
- Activity feed with milestones, and the Today-at-a-glance panel (#35, #36)

**Aircraft identity completion**
- One-click offline metadata updates (Mictronics/tar1090, FAA, airports) with
  transactional import and per-source status (#25)
- Optional AeroDataBox route enrichment — airline callsigns only, at most one
  request per callsign per UTC day; nothing else ever leaves your network (#26)
- Airport context on sightings and aviation map overlays (#27, #28)

**Alerts & notifications**
- Watchlists with live matching (#37)
- In-memory alert rule engine: ten condition kinds, shipped template
  catalogue, built-in 7500/7600/7700 emergency detection, severity ladder
  with upgrade events; a 500-aircraft evaluation cycle costs ~6 ms (#38)
- Interesting-aircraft surfaces: Live Map panel (severity→distance ordering),
  severity-scaled map attention ring, label indicator — severity is never
  signaled by color alone (#39)
- Browser notifications with correct permission handling: asked only from an
  explicit user click, never on load; denied/blocked/insecure-context states
  surfaced and degrade cleanly (#40)
- Alerts page: rule list, visual rule builder covering every condition kind,
  template gallery, match history (#41)

**Operations**
- Health & diagnostics: `GET /api/v1/diagnostics` serving every SPEC §67 item
  plus a diagnostics UI — assess an install without SSH; provably
  secret-free output (#42)
- SQLite-safe backup & restore with checksum-verified archives (#43)
- Scheduled database maintenance (integrity checks, pruning, vacuum) (#44)
- Explicit, confirmed data-reset actions (#45)
- Rotating file logs under the data directory (#42)

**Quality & qualification**
- Complete SPEC §82 critical-flow E2E suite across Chromium/Firefox/WebKit
  (#46), deterministic visual-regression baselines (#47), WCAG-oriented
  accessibility baseline with axe checks in CI (#48)
- Performance harness with hard CI gates on the SPEC §85 correctness budgets
  and a documented on-hardware procedure (`flightsite-perf`);
  `docs/PERFORMANCE.md` budget table (#49)
- Multi-year storage qualification tool (`flightsite-storage-qual`): 3-year
  synthetic datasets validate retention and query behavior at scale (#50)
- Install & configuration guides written from a rehearsed fresh install,
  including Raspberry Pi troubleshooting (mixed-architecture userlands,
  libseccomp SIGSYS, port conflicts, mDNS-in-containers) (#51)

### Fixed
- Live map aircraft no longer stutter forward and snap back: dead reckoning
  is anchored to the last actual position fix instead of the last message
  (#54, #119)
- Alert templates enabled in the setup wizard now instantiate immediately on
  save instead of requiring a backend restart; deleted shipped rules still
  stay deleted (#55, #110)
- The wizard's law-enforcement template selection is no longer silently
  dropped (key mismatch; old configs accepted via alias), and the
  locally-rare-type template is now actually offered (#55, #111)
- Frontend runtime image patched for CVE-2026-66046 (libexpat)

### Changed
- Default frontend host port is now **8090** (was 8080, which collides with
  decoder web UIs on the same host); override with `FLIGHTSITE_HOST_PORT`
- API documentation corrected against the served OpenAPI (bbox axis order,
  `/ready` shape, metric and field names) (#51)

### Known limitations
- A first-run install still needs one backend restart after the setup wizard
  saves the receiver configuration before ingestion starts (#122) — *fixed in
  0.3.0*

## [0.1.0] — 2026-09-01

First integrated release: the live radar MVP, plus the aircraft-identity layer.
FlightSite ingests a readsb/dump1090-fa decoder (or its built-in demo mode),
persists aircraft and sightings with full track history, and renders a live,
filterable aviation map with rich aircraft identification.

### Added

**Live tracking**
- readsb / dump1090-fa `aircraft.json` ingestion with tolerant parsing (modern
  and legacy field vocabularies), malformed-input hardening, connection health
  with automatic backoff/reconnect, and a decoder connection test (#18)
- In-memory live aircraft registry: 15 s stale / 60 s removal lifecycle on a
  monotonic clock, receiver-relative distance/bearing, non-positioned aircraft
  as first-class entries, per-aircraft full-resolution current track (#27)
- Read-only live API: `GET /api/v1/aircraft/current`, `GET /api/v1/receiver`,
  and a seq-numbered snapshot+delta WebSocket at `/api/v1/ws/live` with
  slow-consumer protection (#37)

**History & persistence**
- SQLite persistence (WAL, single-writer discipline, startup integrity checks,
  automatic Alembic migrations) storing aircraft, sightings with flight
  context, lifetime records (closest approach, max range, altitude extremes),
  and the T0 first-observation anchor (#16, #33)
- Sighting tracks: checkpointed while active, Douglas-Peucker-simplified and
  stored as one compact packed row per sighting at close (playback-capable);
  per-sighting reception statistics and event timelines (#39)
- Unclean-shutdown recovery: open sightings are repaired from checkpoints with
  bounded data loss and `shutdown_recovery` closure honesty — validated by
  real process-kill drills (#42)

**Aircraft identity**
- Offline metadata framework with staged, transactional imports and per-field
  precedence/provenance (#44); Mictronics/tar1090 (#54) and FAA releasable
  registry (#53) importers — both fetch-on-demand, never bundled
- Classification engine: military/government/law-enforcement flags and mission
  categories with per-claim provenance and calibrated confidence — weak or
  conflicting evidence yields `unknown`, never false certainty (#57)
- Operator normalization: ~95 curated operator groups (passenger, cargo,
  government, law enforcement, medical, firefighting) with exact-operator
  preservation (#57)

**Live map experience**
- MapLibre map with an abstracted basemap registry: dark-aviation default over
  OpenFreeMap (no API key required), light variant, OSM raster fallback, range
  rings, receiver marker, graceful tile-outage and no-WebGL degradation
  (#15, #43, #58)
- Live aircraft rendering: original silhouette icon set, heading rotation,
  smooth interpolation, stale fading, non-color MLAT distinction, selection
  with current-track polyline, 500-aircraft performance headroom (#43)
- Priority-based labels with zoom/density decluttering (#49); comprehensive
  aircraft detail panel with field provenance indicators, external tracker
  links, and honest `Unknown` rendering (#50)
- Filter drawer, quick filters, non-positioned aircraft panel, display-radius
  cap, URL-persisted filter state (#56)

**Setup & configuration**
- First-run setup wizard: receiver location (map-pick or manual), decoder
  endpoint with live connection test, units, timezone, notification
  preferences, alert-template selection (#30)
- Settings page over the canonical `config.yaml` model with masked secrets and
  per-section saves (#34); `config.yaml` / `secrets.yaml` / `FLIGHTSITE_*`
  environment layering (#9)

**Deployment & operations**
- Two-container Docker Compose deployment (multi-arch arm64/amd64), all state
  under one host bind mount (`/opt/flightsite/data`), non-root containers,
  GHCR publishing (#22)
- Deterministic demo mode (`FLIGHTSITE_DEMO=1`): full simulated traffic —
  commercial, military, government, police, MLAT, non-positioned, emergency
  squawks, rare aircraft — with zero configuration (#32)
- Developer capture/replay tooling for reproducing real-world decoder
  behavior as regression fixtures (#26)
- CI quality gates: lint/type/test/coverage for both stacks, dependency and
  secret scanning, license checks, container scanning, Playwright E2E across
  Chromium/Firefox/WebKit (#8, #58)

### Known limitations

- Alerts, watchlists, and browser notifications arrive in a later 0.x release
  (roadmap phase 6); analytics and receiver-statistics pages in phase 5;
  backup/restore tooling in phase 7.
- Route enrichment (AeroDataBox) and airport context are in development.
- No built-in authentication: FlightSite assumes a trusted LAN and must not be
  exposed directly to the public internet (see `docs/SECURITY.md`).
- Raspberry Pi 4 performance qualification is trend-tracked; formal hard
  gates land with the phase-8 performance harness.

[0.1.0]: https://github.com/stevenpickles/flightsite/releases/tag/v0.1.0
