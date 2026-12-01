# ADR-0021: Scheduled metadata updates

**Status:** Accepted (2026-11-30; owner request that day, recorded as the SPEC §27 owner
amendment; design ruled by Fable in the v0.18.0 plan review, rulings 17–24; implemented in
slice 131). Rule 2 below — a source that has never succeeded is never run automatically —
was Fable's recommendation, **confirmed by the owner on 2026-11-30**: "The first import
being manual is OK."

## Context

SPEC §27 made metadata updating manual: one **Update Aircraft Metadata** action, and
*"No scheduled metadata updating in v1."* [ADR-0016](0016-offline-route-directory.md)
repeated that for the route directory, and the roadmap kept scheduled updates in the
backlog. On 2026-11-30 the owner asked, verbatim:

> "I want metadata sources to be automatically updated every 30 days."

The reference install (fermi) shows why: its metadata was 85 days old, because nobody
remembers to press a button once a quarter. The manual action keeps working; this ADR is
about running the same action unattended, on a Raspberry Pi, without anyone watching.

What already existed and is reused as is:

- `MetadataService.update()` — the import of SPEC §27: each source downloaded, validated,
  staged and swapped independently, a failed source keeping its previous dataset, one
  `metadata_sources` row per source with `last_attempt_ms` (written when an attempt
  starts) and `last_success_ms`.
- The post-import listeners: the Activity feed records one `metadata_updated` event per
  source, and the metadata cache and the airport index refresh on a run that changed data
  — so an automatic run refreshes everything a manual one does, because it is the same
  call.

What did not exist: any run lock in the service. The only single-flight guard was
`app.state.metadata_update_task` in the update endpoint, which a second caller could not
see.

## Decision

### Single-flight belongs to the service

`MetadataService.start_update(sources, automatic=...)` is the one way to start a
background run. It checks for a run in flight and records the new one with no `await` in
between, so two callers on one event loop cannot both start one; a caller that finds a
run in flight gets that run's ticket (`started: false`, its `started_ms`). The endpoint
and the scheduler both call it, and shutdown cancels the in-flight run through
`MetadataService.cancel_update()`. A manual trigger during an automatic run joins it and
does not widen it — the same answer a second click has always had.

### The decision is per source, the run is one

`metadata.auto_update_days` (default **30**, for new and upgraded installs alike; `0` =
off; otherwise 7–365) is the interval. For each **registered** source:

1. Off when the interval is `0`.
2. **Never automatically if the source has never succeeded.** The first import of every
   source stays a manual act: nobody gets a several-hundred-megabyte download they did not
   ask for on an install that has never imported anything, and an opt-in source switched
   on only for a look is not fetched again unless it worked once. *(Confirmed by the
   owner, 2026-11-30: "The first import being manual is OK.")*
3. Due `interval` after its `last_success_ms`.
4. If its newest attempt did not succeed (`last_attempt_ms > last_success_ms` — a failure,
   or an attempt that never finished), not before `last_attempt_ms + back-off`: **24 h**,
   escalating to **7 days** once the source has been overdue for a week. Keyed on
   `last_attempt_ms` because it is written when an attempt *starts* and survives a
   restart: an attempt that took the process down with it (an OOM mid-download) still
   counts, so a crash loop cannot become a download loop.

Every source due at a tick goes into **one** `update(sources=due)` run. A manual run of
some sources resets only their clocks. This replaces the plan's "oldest source decides a
whole run" proposal (ruling 19): that rule would re-download fresh sources to refresh one
stale one.

5. **Coalescing.** Once any source is due, every other source that would fall due within
   **24 h** joins the run, unless its newest attempt failed (it is in back-off) or it has
   never succeeded. Without this, "one run" would not survive its first cycle: the
   importer stamps each source's `last_success_ms` with that source's own start time, so
   sources imported in one run fall due minutes apart and would otherwise split across
   successive hourly ticks (found in Fable's PR review). A source can therefore be updated
   up to a day before its own due time; the status endpoint still reports each source's
   own due time.

The decision is a pure function (`metadata/autoupdate.py`: `next_due_ms`,
`plan_auto_update`), tested as a table.

### The clock

`MetadataAutoUpdater` waits **30 minutes** after startup, then ticks **hourly**. An upgrade
or restart is when the owner is watching the Pi come back; a download starting under them
would slow exactly that. An hour is nothing against a 30-day interval. The interval is
read on every tick, so a saved change (including `0`) applies with no restart.

It is **not started** in demo mode (a demo must never start a download nobody asked for)
or when the database failed to migrate (it reads `metadata_sources`). In both cases the
status endpoint reports automatic updates as off.

### No quiet hours

There is no time-of-day window. Downloading, validating, staging and building the
resolution all happen off the writer lock, in short transactions between which the
persistence worker keeps draining (`metadata/importer.py`, "Where the work happens"); only
the final swap holds the writer. A scheduled run therefore costs ingestion what a manual
run costs it, and a setting to move it to 3 a.m. would be a control for a problem the
pipeline does not have. If fermi's measurement (below) says otherwise, the hourly tick
makes a window a small change.

### Visibility

There is no metadata self-alert, and this ADR adds none. A run, automatic or not, appears
in the Activity feed per source (`metadata_updated`, now with `automatic` and `skipped`
flags); a failed source is `interesting` there and makes the Health page's metadata
section **Degraded**. The Settings metadata card shows when the next automatic update is
due, or that automatic updates are off. `GET /api/internal/metadata/status` gains an
`auto_update` block and a per-source `next_auto_update_ms` for that.

An install with no internet access should set `auto_update_days: 0`; otherwise every due
source fails once a day for a week and weekly after that, each failure an Activity event
and a Degraded Health section.

## Unattended risks

A manual run has a person watching it. A scheduled one does not, so these are stated
rather than assumed away:

- **Memory.** Every source now streams its download to disk. Mictronics
  (`sources/mictronics.py`) and the route directory (`sources/routes.py`) used to buffer
  the whole download in memory before parsing, up to their caps of 200 MB and 128 MB, and
  OurAirports (`airports/ourairports.py`) did the same up to its 100 MB cap. Since slice
  144 (#382) for the first two, and slice 147 (#400) for OurAirports, they stream it to
  `metadata-work/<source>/` instead, chunk by chunk, hashing as they go
  (`metadata/download.py`), as FAA and OpenSky already did. Peak memory for a download is
  now one HTTP chunk, whatever the artifact's size. The caps stay and now bound disk: a
  download is abandoned the moment it crosses its cap. A partial file is deleted when a
  download fails or is cancelled, and the importer still removes the whole working
  directory after every run. Parsing was already streamed from disk.
- **Disk.** Staging writes a second copy of a source's rows beside the live ones and the
  swap grows the WAL by about as much again, on top of the download in `metadata-work/`.
  There was no free-space check. Scheduled runs now have one: if the data volume has less
  than **2 GiB** free when a run is due, the run is skipped. Once a day a warning is
  logged and the Activity feed records **one** skipped `metadata_updated` event naming
  every due source, with the reason; the hourly re-checks in between log at debug only,
  so a full disk does not crowd the diagnostics error ring. A skip is not an attempt — no `metadata_sources` row
  changes, so it starts no back-off and does not mark Health degraded. The manual action
  is not guarded: the owner is there to see it fail.
- **The swap holds the writer.** It is one transaction per source. Its duration on the
  reference Pi has not been measured; the orchestrator records it on fermi after the
  v0.18.0 upgrade, where the first scheduled run will happen (its metadata is overdue).
- **Network.** The requests are the same unauthenticated GETs the button makes, now made
  without a click. `docs/SECURITY.md` §10 lists them as scheduled.

## Consequences

- SPEC §27 carries the owner amendment; its original sentence stays, superseded.
  ADR-0016's "No scheduled refresh in v1" paragraph points here.
- `metadata.auto_update_days` is a new setting that applies on save.
- A stock install that has imported metadata once now contacts the dataset hosts roughly
  monthly without a click. That is the request.
- The import pipeline, its transactionality and its per-source independence are
  unchanged: a scheduled run is the manual run, started by a clock.
