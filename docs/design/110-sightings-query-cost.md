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
| `from`/`to` window, two-sided or one-sided (any key) | `SEARCH sightings USING [COVERING] INDEX ix_sightings_started (started_ms>? [AND started_ms<?])` → sort of the window's rows |
| `icao` (any key) | `SEARCH sightings USING … ix_sightings_aircraft (aircraft_id=?)` after one `sqlite_autoindex_aircraft_1 (icao24=?)` lookup |
| `open` (any key) | `SEARCH sightings USING … ix_sightings_open (ended_ms=?)` |

**The one-sided-window trap (found in review).** With only `from` or only `to`,
`sort=max_range_nm&order=asc` planned `SCAN sightings USING INDEX ix_sightings_max_range`.
That walks the sort index from the smallest range, testing each row against the window,
until a page is full. When the window holds fewer than `offset + limit` rows, it reads all of
history: 8.1–9.0 s on 3.49/3.54 and 3.1 s on 3.40.1 at three years. A two-sided window
was planned correctly, and dev's statement took 60–150 ms here with statistics.

When a window, `icao` or `open` bounds the read, the page-choosing query now orders by
`+max_range_nm`. The unary plus makes the key an expression no index can serve, so the
bounding index drives and only the window's rows are sorted. Fable's probe went from 8.4 s
to 0.5 ms with identical rows. `_unindexed` is the same helper #312 adds for its bounded
`q`. Unbounded, `ix_sightings_max_range` still drives.

I checked every other key over the same shapes. Unindexed keys have no index to
compete with. `started_at`'s index *is* the window's index, `ix_sightings_aircraft`
orders by it within an airframe, and the open filter's partial index wins over it.
`interesting` alone bounds nothing, so walking the sort index is the right plan there. The
plan tests now run every key over two-sided, from-only and to-only windows, `open` and
`icao`, and accept no index *scan* in the page-choosing query for any of them.

**One-sided windows and `SCAN aircraft`.** On dev, a one-sided window with
`sqlite_stat1` present plans `SCAN aircraft` → sightings per airframe for every key
except `max_range_nm asc` (1.1–1.5 s; ~10 s at 1.64M). With `q` it does the same on
3.54.1. This slice's statement never does. I checked a 90-day database after
`ANALYZE` and with the three-year statistics injected, on 3.49.1 and 3.54.1, for
from-only and to-only windows and for no `q`, `q=dal` and `q=zz9`: zero
`SCAN aircraft` steps in every plan, against 21 of 22 on dev. The page-choosing query
reads `sightings` alone, so it has no join order for statistics to flip. The plan
tests assert this for every window shape, with and without `q`. This closes #326 (the
no-`q` one-sided case) without closing the range the way #312 does for `q`.

**Merged with #312 (slice 112).** #312's `q` is phrased on `sightings` in both of its
forms, so it sits inside the page-choosing query unchanged:
- **Unbounded:** `sightings.id IN (UNION ALL …)`.
- **Bounded:** an `OR` whose callsign terms carry a unary plus (`_unindexed`, now the
  one copy both slices use). With `q`, a one-sided window is also closed to two-sided.

I checked Fable's 1.64M-sighting `big_an.db` (`sqlite_stat1` present; a copy) on 3.40.1,
3.49.1 and 3.54.1. The cases were `q` ∈ {none, `dal`, `a`, `zz9`} × {day, 30 days, YTD,
from-only and to-only, each over the last/first day and over all history}, plus
`max_range_nm`, `ended_at` and `tail` sorts without `q`.
- **All 49 cases are index-driven on every version.** Each reads an
  `ix_sightings_started` range, with no `SCAN aircraft`, no multi-index `OR`, no compound
  query and no index walk.
- **`q`:** 0.4–3.3 ms for `dal` and `a`. A no-match `zz9` walks its window: 12 ms over 30
  days, ~115 ms over YTD, 420–570 ms over all history.
- **#326's no-`q` one-sided default page:** 0.3–0.6 ms.
- **Slowest:** a text sort over a whole-history one-sided window, `tail` 4.3 s (3.40),
  9.5 s (3.49) and 10.2 s (3.54). It is index-driven, but the metadata lookups arrive in
  time order. That is the "long window is worse than Since T0" case the auto-refresh
  pause (§3 Decision) exists for.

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
- **No cap on the text sorts, but no polling them either.** Fable's review sharpened
  the cost:
  - **Volume.** fermi's real rate is ~4M sightings in three years, not Scenario A's
    1.64M. A Since T0 `tail` sort is then ≈ 11.6 s on a Pi 5 and an estimated 23–35 s on
    a Pi 4. Both figures are desktop-derived estimates; §5 has the fermi measurement and
    its extrapolation (≈ 6 s).
  - **A long window is no better.** A one-year two-sided window is *worse* than Since T0
    for the text keys: 3.4–3.6 s on the desktop (3.49.1). The lookups arrive in time
    order rather than airframe order (§3).
  - **Polling.** Page 1 re-fetches every 30 s (`LIST_REFRESH_MS`,
    `SightingsPage.tsx`).
  - **Pool.** The read pool is five connections (`db/engine.py`) with no statement
    budget, so a polled slow sort would keep a connection busy most of every minute.

  Capping would change the API's meaning (a sort that silently ignores older history),
  so this slice ships the cheap mitigation instead. When the list's last response took
  longer than 2 s, the Sightings page **suspends auto-refresh** and shows a status line,
  "Auto-refresh paused: this sort is slow over this range". It resumes on a fast response
  or on any change of grouping, window, sort, filter or page
  (`frontend/src/features/history/lib/useSlowResponse.ts`, unit-tested). While paused,
  refocusing the tab does not re-run the request either (`refetchOnWindowFocus: false`).
- **Still open (#321).** Measure on a Pi 4. The remaining server-side option is a
  statement budget: an SQLite progress handler on read connections that aborts a list
  query past N seconds with a clear 503-style error. That would bound what any one request
  can cost the pool, and is a backend design change for a later slice. *Done in slice
  122 (§5, ADR-0020).*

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
- **`q` inside the thirty-day window, before #312:** dev's `OR` form planned a
  `MULTI-INDEX OR` over `ix_sightings_aircraft (aircraft_id=? AND started_ms>?)` and the
  two callsign indexes. That read every match in all history and took 535 ms for `dal`.
  Since the merge with #312, `q` uses its bounded form inside a window: the callsign terms
  carry a unary plus and a one-sided window is closed. So the window's range drives on
  every version (§2, "Merged with #312").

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

- `tests/perf/storage/test_sightings_plans.py` — the plan regression for #241, the
  numeric-key shape of #272 and the one-sided-window trap. It runs every key over no
  window, two-sided, from-only and to-only windows, `open` and `icao`. It runs with and
  without statistics, and with injected three-year statistics. It passes on SQLite
  3.40.1, 3.49.1 and 3.54.1.
- `tests/api/test_sightings_perf.py` — every slice-100 key, both directions,
  `preset=t0`, through the real endpoint (wall-clock sanity, generous budget).
- `tests/perf/storage/test_list_search.py` — now plans `page_query` itself, so the
  `q` search's index assertions check the statement the endpoint issues.
- `frontend/src/features/history/lib/useSlowResponse.test.ts` and
  `SightingsPage.test.tsx` — auto-refresh pauses after a slow response and resumes
  on a fast one or a changed request.

## 5. Follow-up: the read-statement budget (slice 122, #321)

#321's open decision went to a **server-side statement budget**
([ADR-0020](../adr/0020-read-statement-budget.md)). `/sightings`, `/aircraft`,
`/analytics/aircraft` and `/analytics/types` run their queries in a read session armed
with an SQLite progress handler. Past `history.query_budget_s` (default 10 s) the
statement is interrupted, and the endpoint answers `503 query_budget_exceeded`. The
per-airframe sort key was rejected for now as a write-path change (#115).

**Handler overhead** (development machine, SQLite 3.54.1, the 1.64M-sighting three-year
dataset without statistics, `/sightings`'s `tail` desc page query through
`Database.read_session`, three alternating single runs after one warm-up):

| | Runs (ms) | Median |
|---|---|---|
| unarmed | 5,027 / 4,680 / 4,457 | 4,680 ms |
| armed (handler every 100,000 instructions, budget 600 s) | 4,662 / 4,407 / 4,978 | 4,662 ms |

The difference is inside run-to-run noise. With a 1 s budget the same query was
interrupted at 1.000 s (1.002 s wall clock including the 503 path's exception).

**fermi** (Raspberry Pi 5, FlightSite v0.16.0, SQLite 3.40.1, 378,815 sightings, 27,475
airframes and 527 types since 2026-09-01). Read-only, against the live API on
2026-11-30 at about 03:30 UTC: single sequential `curl` requests with a 2 s pause,
`limit=50`, `time_total`, one run each. "Year" is
`from=2025-11-30T00:00:00Z&to=2026-11-30T00:00:00Z`, a two-sided window that covers all
of fermi's history.

| Endpoint | Sort | `preset=t0` asc / desc | Year asc / desc |
|---|---|---|---|
| `/sightings` | `tail` | 570 / 577 ms | 2,434 / 2,459 ms |
| `/sightings` | `aircraft_type` | 552 / 572 ms | 2,435 / 2,473 ms |
| `/sightings` | `operator` | 575 / 551 ms | 2,559 / 2,559 ms |
| `/analytics/aircraft` | `registration` | 134 / 110 ms | 111 / 130 ms |
| `/analytics/aircraft` | `type` | 112 / 110 ms | 107 / 109 ms |
| `/analytics/aircraft` | `operator` | 108 / 111 ms | 109 / 111 ms |
| `/analytics/types` | `type` | 1,717 / 1,710 ms | 1,712 / 1,736 ms |

- **The window shape matters more than the volume.** The one-year window is about 4.3×
  Since T0 for every `/sightings` text key, as §3 predicted from the desktop. The lookups
  arrive in time order rather than airframe order.
- **Headroom.** The slowest request is 2.6 s, about a quarter of the 10 s default.
  The following are *fermi extrapolations*, scaling this measurement linearly in
  sightings. A full year at fermi's rate (~1.3M sightings) puts the year-window text
  sorts near 9 s, so they reach the 10 s default at about a year of history. Since T0
  at three years (~4M) comes out near 6 s on the Pi 5. §3's "≈ 11.6 s on a Pi 5" for
  the same Since T0 case is the *desktop-derived* estimate. fermi's SQLite 3.40.1 ran
  the Since T0 text sorts faster than the desktop's 3.49/3.54 did (§3, "SQLite 3.40.1"),
  which accounts for most of the gap.
- **The seen lists.** `/analytics/aircraft` is grouped per airframe and stays near
  110 ms. `/analytics/types` costs 1.7 s at any window here, because it groups every
  airframe's metadata.
- **Pi 4 not measured** (no hardware). The budget bounds the worst case on any hardware.

## 6. Not done here

- `/analytics/types` and `/analytics/aircraft` (#272's first comment) — bounded by
  distinct types and airframes rather than sightings, and out of #272's stated scope.
  They now run under the slice-122 budget.
