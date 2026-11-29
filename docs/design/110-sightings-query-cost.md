# Slice 110 — Sightings query cost: plan stability and the slice-100 sort keys

Status: **implemented design**, 2026-11-28. This document is design rationale and is
**not canonical**: slice scope and status live in `planning/roadmap.yaml` (SPEC §92).
Issues: #241 (plan flips to a full scan once `ANALYZE` statistics exist) and #272 (cost
of the sort keys slice 100 added).

## 1. Dataset and method

- **Data.** Slice 050's generator (`flightsite.perf.storage_qualification`), Scenario A
  (suburban), **1,095 days**, seed default, ending 2026-11-28: **1,642,515 sightings,
  120,640 airframes, 94,260 resolved-metadata rows** — the same volume as the
  `docs/PERFORMANCE.md` §7.6.1 run. The scratch run subclassed `HistoryGenerator` to drop
  packed tracks, events, activity and alert matches (the list query never reads them),
  so the database was 460 MB rather than 5 GB; 17 min to generate on one core.
- **Machine.** The development machine (Windows 11, AMD64, Python 3.12.10, SQLite
  3.49.1). Not the reference hardware; no Pi 4 was to hand (§5).
- **Measured.** The exact statement the endpoint issues (compiled from
  `flightsite.api.sightings`), first page, `limit=50`, run directly through `sqlite3`
  three times; the median is reported. "Stats" means after a plain `ANALYZE` (what
  `PRAGMA optimize` may decide to run); "no stats" means a database that has never had
  `sqlite_stat1`.

## 2. #241 — the default page under statistics

`EXPLAIN QUERY PLAN` for the default page (`started_at` desc, no filter), dev's
single joined `SELECT`:

| | Plan | Time |
|---|---|---|
| no stats | `SCAN sightings USING INDEX ix_sightings_started` → aircraft by PK → `TEMP B-TREE FOR LAST TERM` | 0.3 ms |
| after `ANALYZE` | **`SCAN aircraft` → `SEARCH sightings USING INDEX ix_sightings_aircraft (aircraft_id=?)` → `TEMP B-TREE FOR ORDER BY`** | **2,781 ms** |

Confirmed: with statistics the planner reorders the INNER JOIN, drives from
`aircraft` and sorts every sighting. `started_at asc` happened to keep its index plan
(no "last term" sort to cost), which is why the flip looked intermittent.

Remedies considered:

| Option | Verdict |
|---|---|
| `INDEXED BY ix_sightings_started` | Fixes only the default key, and errors outright when a filter makes the index unusable; every other key keeps a planner-chosen join order. |
| `CROSS JOIN` (forces join order) | Fixes the unfiltered page, but forces `sightings` outside `aircraft` for the `icao` filter too: the per-aircraft log becomes a walk of all history with a Bloom filter. Rejected on the plan. |
| LEFT JOIN `aircraft` only | Fixes #241 (SQLite never inverts a LEFT JOIN), but leaves #272's numeric sorts at 10–11 s (§3). |
| Change maintenance (`PRAGMA optimize` without ANALYZE / `analysis_limit`) | Hides the problem until a user, a restore, or a future SQLite runs ANALYZE; and a plan that is only right without statistics is not robust. Rejected. |
| A new index | Nothing to index: the default key already has one; the plan, not the index, was wrong. |
| **Deferred join (chosen)** | Inner `SELECT id FROM sightings … ORDER BY key, id LIMIT/OFFSET`, outer joins display columns onto those ≤ `limit` ids. A one-table ORDER BY … LIMIT has no join order to get wrong. Fixes #241 and most of #272. |

All filters are now phrased on `sightings` — `icao` became `aircraft_id = (SELECT id
FROM aircraft WHERE icao24 = ?)`, as slice 083's `q` already did — so the inner query
stays on one table. `aircraft` is LEFT JOINed in both halves (rows identical: the FK is
`NOT NULL`) so the metadata-sort inner query is also `sightings`-driven.

**Plans after the change** (identical with and without statistics, three-year data):

| Request | Inner (page-choosing) plan |
|---|---|
| default, `started_at` either way | `SCAN sightings USING COVERING INDEX ix_sightings_started` |
| `max_range_nm` either way | `SCAN sightings USING COVERING INDEX ix_sightings_max_range` |
| unindexed numeric keys | `SCAN sightings` → `TEMP B-TREE FOR ORDER BY` |
| `tail` / `aircraft_type` / `operator` | `SCAN sightings USING [COVERING] INDEX ix_sightings_aircraft` → aircraft, metadata by PK → sort |
| `from`/`to` window (any key) | `SEARCH sightings USING [COVERING] INDEX ix_sightings_started (started_ms>?)` (or `ix_sightings_max_range` for its ascending sort) |
| `icao` | `SEARCH sightings USING … ix_sightings_aircraft (aircraft_id=?)` after one `sqlite_autoindex_aircraft_1 (icao24=?)` lookup |

The outer half is always `SCAN page` → `SEARCH sightings USING INTEGER PRIMARY KEY` →
aircraft / metadata / group / classification by key, and a sort of ≤ 50 rows.
`tests/perf/storage/test_sightings_plans.py` pins every row above three ways: without
statistics, after `ANALYZE` of the smoke dataset, and with the three-year
`sqlite_stat1` rows injected (the statistics that produced #241's plan, which a
fortnight of smoke traffic cannot provoke on its own).

## 3. #272 — every sort key over Since T0

`preset=t0` is the unfiltered query. Medians in ms, development machine, three-year
Scenario A:

| Sort key | dev, no stats desc / asc | dev, after ANALYZE (default page only) | slice 110, after ANALYZE desc / asc | slice 110, no stats desc / asc |
|---|---|---|---|---|
| `started_at` (indexed) | 0.3 / 0.2 | **2,781** / 0.3 | 0.3 / 0.3 | 0.3 / 0.3 |
| `max_range_nm` (indexed) | 0.6 / 0.6 | — | 0.3 / 0.3 | 0.5 / 0.5 |
| `ended_at` | 17,826 / 11,555 | — | 473 / 250 | 481 / 256 |
| `duration_s` | 16,511 / 12,693 | — | 283 / 301 | 376 / 376 |
| `closest_approach_nm` | 14,684 / 17,967 | — | 348 / 359 | 513 / 473 |
| `lowest_altitude_ft` | 14,109 / 10,624 | — | 372 / 408 | 453 / 498 |
| `highest_altitude_ft` | 10,700 / 10,422 | — | 378 / 415 | 453 / 472 |
| `position_count` | 10,308 / 10,021 | — | 406 / 423 | 450 / 502 |
| `tail` | 4,167 / 4,054 | — | 3,406 / 3,580 | 5,292 / 5,299 |
| `aircraft_type` | 1,943 / 2,047 | — | 1,416 / 1,807 | 2,191 / 1,958 |
| `operator` | 1,861 / 1,926 | — | 2,177 / 2,145 | 2,152 / 2,124 |

Why the unindexed numeric keys were the slow ones — slower than the text keys that do
strictly more work: once `aircraft` is joined, SQLite walks `ix_sightings_aircraft` so
the aircraft lookups are local, and fetches each of the 1.64M sightings by rowid in
airframe order — random I/O across the table — to feed a sort of whole display rows.
Isolated on `ended_at`: `SELECT id FROM sightings ORDER BY ended_ms` alone is 478 ms;
the same with `aircraft` joined is 8,080 ms. The deferred join's inner query is the
478 ms shape.

**Text keys.** Their cost is the 1.64M `aircraft` + `aircraft_metadata_resolved`
lookups the key needs. The planner's `ix_sightings_aircraft` walk is the *right* plan
here (forcing a table scan measured 11.0–11.8 s: random metadata lookups), and no index
on `sightings` can cover a key that lives in another table. `tail` is the slowest
because its fallback `callsign_last` also needs the sighting row.

**Thirty-day window** (`preset=30d`, 2026-10-29 onward, ~45k sightings), slice 110 after
ANALYZE: started_at / max_range 0.3–9 ms; every unindexed numeric key 9.5–17 ms; `tail`
249–280 ms; `aircraft_type` 404–462 ms; `operator` 342–434 ms. Dev's statement over the
same window after ANALYZE: `started_at` desc 224 ms (the #241 plan again, bounded by the
window), every unindexed numeric key and even `max_range_nm` 383–687 ms, `tail`
448–463 ms, `aircraft_type` 337–351 ms, `operator` 278–296 ms. So the window gets
20–60× faster on numeric keys; the text keys are within noise, with `aircraft_type` /
`operator` some 100 ms slower (the inner query sorts by the key over the window's
metadata lookups, then the outer joins them again for 50 rows). #272's first comment
saw the 30-day text sorts cost *more* than Since T0 on fermi; the reason is visible
here per row: over a window the lookups arrive in time order (random airframes), over
all history in airframe order (local), ~10 µs against ~1–2 µs a row.

### Decision

- **No new index, no migration.** The numeric keys are now sub-second over three
  years without one, so the write-cost case of #115 / rev 0013 is not reopened. The
  text keys could not be served by an index on `sightings` at all (§3 above), and an
  index on `aircraft_metadata_resolved` does not remove the per-sighting join.
- **No cap on the text sorts.** 1.4–3.6 s over three years on a development machine is
  slow but usable, and it is reached only by choosing Since T0 *and* a text column;
  the page opens on Today (slice 098), where every key is milliseconds. Capping would
  change the API's meaning (a sort that silently ignores older history) to save seconds.
- **Pi 4 unmeasured.** No Pi 4 was available. Extrapolating from fermi's Pi 5 figure
  (#272's first comment: 0.37 s for the text sorts over 131k sightings) linearly gives
  ~4.6 s for a Pi 5 at three-year volume; a Pi 4 could be 2–3× that. Whether that needs a
  UI hint ("sorting all history by this column can take a while") is left to a Pi 4
  measurement — issue #321.

### SQLite 3.54.1

CI's Python (uv's python-build-standalone 3.12.16, from slice 112) bundles SQLite
3.54.1, which changed OR/LIKE planning. The three-year dataset was regenerated under
3.12.16 and re-measured. After `ANALYZE`:

- **Dev's statement still flips.** The default page plans `SCAN aircraft` → `SEARCH sightings
  USING INDEX ix_sightings_aircraft` → sort, and takes 2,451 ms. #241 is not version-specific.
- **Slice 110's plans are unchanged.** Every plan row in §2 holds.
- **Timings, Since T0** (desc / asc, ms):
  - `started_at` 0.3 / 0.3; `max_range_nm` 0.5 / 0.5.
  - Unindexed numeric keys 249–495.
  - `tail` 5,158 / 4,895; `aircraft_type` 1,756 / 1,581; `operator` 2,350 / 1,778.
- **Timings, thirty-day window:** numeric keys 9.9–19 ms; text keys 278–349 ms.

### SQLite 3.40.1 (production)

The production image (`python:3.12.16-slim-bookworm`) uses Debian bookworm's system
libsqlite3, 3.40.1. I regenerated the three-year dataset inside that image (one container,
`--cpus 2`) and measured again. After `ANALYZE`:

- **Dev's statement still flips.** The default page plans `SCAN aircraft` → `SEARCH sightings
  USING INDEX ix_sightings_aircraft` → sort, and takes 1,148 ms against 0.2 ms ascending.
- **Slice 110's plans are the same shapes.** 3.40 spells them differently:
  `MATERIALIZE page` where 3.49+ says `CO-ROUTINE page`, and `TEMP B-TREE FOR RIGHT
  PART OF ORDER BY` where 3.49+ says `LAST TERM`.
- **Timings, Since T0** (desc / asc, ms):
  - `started_at` 0.3 / 0.3; `max_range_nm` 0.5 / 0.4.
  - Unindexed numeric keys 206–455.
  - `tail` 1,752 / 1,750; `aircraft_type` 904 / 884; `operator` 866 / 856.
- **Timings, thirty-day window:** numeric keys 4–16 ms; text keys 117–120 ms.
- **`q` inside the thirty-day window** (dev's `OR` form of `q`, which #312 reworks): a
  bounded `MULTI-INDEX OR` over `ix_sightings_aircraft (aircraft_id=? AND
  started_ms>?)` and the two callsign indexes. `dal` takes 535 ms; `zz9` (no match) under
  1 ms. The deferred join does not change how `q` is planned. `q` is a `sightings`
  predicate, so it sits inside the page-choosing query unchanged in either form.

One 3.40 difference shows up only at toy scale. After `ANALYZE` of the 560-row smoke
dataset, 3.40 walks `ix_sightings_max_range` for an unindexed numeric sort rather than
scanning the table. From fermi's size up (90 days, ~135k sightings, checked cold, after
ANALYZE and under three-year statistics) and at three years, it scans the table, as 3.49
and 3.54 do. The smoke-`ANALYZE` test therefore asserts only that `sightings` is read
alone. The cold and three-year-statistics tests keep the exact table-scan plan.

`tests/perf/storage/test_sightings_plans.py`, `test_list_search.py`, `test_indexes.py`
and the sightings API tests pass on all three versions: 3.40.1 in the production image,
3.49.1 locally, and 3.54.1 under uv's Python 3.12.16.

## 4. Tests

- `tests/perf/storage/test_sightings_plans.py` — the plan regression (#241 and the
  numeric-key shape of #272), with and without statistics, plus injected three-year
  statistics.
- `tests/api/test_sightings_perf.py` — every slice-100 key, both directions,
  `preset=t0`, through the real endpoint (wall-clock sanity, generous budget).
- `tests/perf/storage/test_list_search.py` — now plans `page_query` itself, so the
  `q` search's index assertions check the statement the endpoint issues.

## 5. Not done here

- Pi 4 timings (§3 "Pi 4 unmeasured").
- `/analytics/types` and `/analytics/aircraft` (#272's first comment) — bounded by
  distinct types and airframes rather than sightings, and out of #272's stated scope.
