# FlightSite Data Model

Status: Phase 0 design (pre-implementation). This document is the authoritative design
for FlightSite's domain model and SQLite schema. Implementation slices write Alembic
migrations from this document; where an implementation slice must deviate, it updates
this document in the same PR (and records an ADR if the deviation is consequential).

**All schema changes ship as Alembic migrations with migration tests** (SPEC §107).
Tables below note the roadmap slice in which they first land.

Related: [`docs/ARCHITECTURE.md`](ARCHITECTURE.md), [`planning/SPEC.md`](../planning/SPEC.md),
[`planning/roadmap.yaml`](../planning/roadmap.yaml).

---

## 1. Domain concepts (SPEC §17)

FlightSite keeps three concepts strictly separate:

| Concept | Lifetime | Keyed by | Holds |
|---|---|---|---|
| **Aircraft** | Permanent | ICAO 24-bit hex address | Physical identity + receiver-relative lifetime records |
| **Sighting** | One continuous observation period | Surrogate id → aircraft | Times, reception statistics, per-sighting extremes, flight context |
| **Flight Context** | Belongs to one sighting | (embedded in sighting + events) | Callsign, squawk, route, origin/destination, operator-in-use, emergency state |

Separation rules:

- Permanent aircraft properties (registration, type, operator-as-registered, records)
  never live on sightings. Temporary flight properties (callsign, squawk, route) never
  live on aircraft.
- A sighting opens on the first observation of an aircraft not currently sighted and
  closes after the configured absence gap (default 10 min). A new sighting for the same
  aircraft begins only after the previous one is closed (SPEC §18).
- Live state (in-memory) is not the database. The tables below are the persistence
  model; the live store is documented in ARCHITECTURE.md.

### Conventions

- **Timestamps**: `INTEGER` Unix epoch **milliseconds, UTC**, column suffix `_ms`
  (SPEC §15). SQLite has no datetime type; integer epoch is compact, indexable, and
  unambiguous. All local-time presentation happens in the UI / rollup bucketing.
- **Units at rest**: nautical miles (`_nm REAL`), feet (`_ft INTEGER`), knots
  (`_kt REAL`), degrees true (`_deg REAL`). Metric display is a UI conversion.
- **ICAO hex**: `TEXT`, 6 lowercase hex chars, column `icao24`.
- **Enums**: `TEXT` with CHECK constraints on low-volume tables (readable dumps,
  cheap in SQLite); **integer codes** on hot high-volume tables
  (`sighting_track_checkpoints` and inside packed track encodings). The canonical
  enum value list (the string forms used by the API) lives in `docs/API.md`
  §Conventions and is authoritative; this document uses the same names.
- **JSON payloads**: `TEXT` columns suffixed `_json`, always schema-validated by
  Pydantic models in code; used only where relational querying is not needed.
- Booleans: `INTEGER` 0/1.

---

## 2. Core identity & sighting tables (slice 005 `meta`; slices 009/052 the rest)

### 2.1 `meta` — slice 005

Application-level key/value state.

```sql
CREATE TABLE meta (
  key      TEXT PRIMARY KEY,
  value    TEXT NOT NULL,
  updated_ms INTEGER NOT NULL
) WITHOUT ROWID;
```

Keys: `t0_ms` (write-once in code — T0 is set exactly when the first observation is
persisted and never silently reset, SPEC §16), `install_id`, `app_started_ms`,
`last_clean_shutdown_ms` (unclean-shutdown detection), `config_schema_note`.

### 2.2 `aircraft` — slice 009

One row per physical aircraft ever observed. Carries the receiver-relative lifetime
records (SPEC §53) denormalized for cheap reads; they are maintained transactionally at
sighting close (and incrementally for the live aircraft where cheap).

```sql
CREATE TABLE aircraft (
  id                  INTEGER PRIMARY KEY,
  icao24              TEXT NOT NULL UNIQUE,
  first_seen_ms       INTEGER NOT NULL,
  last_seen_ms        INTEGER NOT NULL,
  sighting_count      INTEGER NOT NULL DEFAULT 0,
  total_observed_ms   INTEGER NOT NULL DEFAULT 0,
  closest_approach_nm REAL,
  closest_approach_ms INTEGER,
  max_range_nm        REAL,                -- lifetime farthest detection
  max_range_ms        INTEGER,
  lowest_alt_ft       INTEGER,
  lowest_alt_ms       INTEGER,
  highest_alt_ft      INTEGER,
  highest_alt_ms      INTEGER,
  emitter_category    TEXT                 -- last ADS-B emitter category, 'A0'..'D7' (rev 0019)
);
CREATE INDEX ix_aircraft_first_seen ON aircraft(first_seen_ms);
CREATE INDEX ix_aircraft_last_seen  ON aircraft(last_seen_ms);
CREATE INDEX ix_aircraft_sightings  ON aircraft(sighting_count);
```

Surrogate `id` (not `icao24` as PK): compact FKs across high-volume tables, and a
clean escape hatch for the (rare) ICAO reassignment problem and future multi-receiver
work. **`aircraft` rows are never deleted, and `id` only grows.** It is a plain
`INTEGER PRIMARY KEY` without `AUTOINCREMENT`, so after a delete SQLite would hand the
highest id out again. The alert engine's rare-type count relies on ids growing in
commit order (its per-type mark, §6.5, slice 128); a future slice that prunes
airframes must revisit that mark. Record columns carry their `_ms` moments so the UI can say *when* the record was
set. Rarity ("never seen", "seen fewer than N times", SPEC §44) reads
`sighting_count` / `first_seen_ms` directly.

`emitter_category` (slice 086, rev 0019) is not a record but the airframe's own
latest self-description: the ADS-B emitter category it last transmitted (`A3` large,
`A7` rotorcraft, … — the full list is in `docs/API.md` §3.3). The persistence worker
writes it on every flush of a sighting that has seen one, the newest value winning;
a sighting that saw none leaves it alone. `NULL` is "never transmitted one" (Mode
S-only and MLAT-only aircraft, legacy dump1090-fa feeds). It lives here rather than
on the sighting because it describes the airframe, not the flight. No `CHECK` and no
index: the ingest adapter already refuses anything outside `A0`–`D7`, and nothing
filters or sorts on it.

### 2.3 `sightings` — slice 009

One row per continuous observation period. Flight-context fields live here (and in
`sighting_events` for transitions); per-sighting extremes serve the Sightings page
(SPEC §57) and feed lifetime record updates.

```sql
CREATE TABLE sightings (
  id               INTEGER PRIMARY KEY,
  aircraft_id      INTEGER NOT NULL REFERENCES aircraft(id),
  started_ms       INTEGER NOT NULL,
  ended_ms         INTEGER,                -- NULL while active
  duration_ms      INTEGER,                -- set at close
  closure_reason   TEXT CHECK (closure_reason IN
                     ('gap_timeout','shutdown_recovery','data_reset')),

  -- flight context (temporary, per SPEC §17)
  callsign_first   TEXT,
  callsign_last    TEXT,                   -- changes recorded as sighting_events
  squawk_last      TEXT,
  had_emergency    INTEGER NOT NULL DEFAULT 0,
  origin_ident     TEXT,                   -- airport code, enrichment only
  destination_ident TEXT,
  route_source     TEXT CHECK (route_source IN ('aerodatabox')),
  inferred_airport_ident TEXT,             -- local heuristic, kept distinct (SPEC §28,41)
  inferred_phase   TEXT CHECK (inferred_phase IN ('arriving','departing')),

  -- position character
  any_position     INTEGER NOT NULL DEFAULT 0,
  mlat_used        INTEGER NOT NULL DEFAULT 0,
  ground_seen      INTEGER NOT NULL DEFAULT 0,

  -- reception statistics (SPEC §51; populated by slice 052)
  msg_count        INTEGER NOT NULL DEFAULT 0,
  pos_count        INTEGER NOT NULL DEFAULT 0,
  rssi_peak_db     REAL,
  rssi_avg_db      REAL,
  rssi_min_db      REAL,
  pos_time_pct     REAL,                   -- % of sighting with valid position

  -- per-sighting extremes (SPEC §57 columns)
  closest_approach_nm REAL,
  max_range_nm     REAL,
  lowest_alt_ft    INTEGER,
  highest_alt_ft   INTEGER,

  -- denormalized alert outcome for the Sightings page "alert/interesting" column;
  -- source of truth is alert_matches
  max_alert_severity TEXT CHECK (max_alert_severity IN
                     ('info','interesting','high','critical'))
);
CREATE INDEX ix_sightings_aircraft ON sightings(aircraft_id, started_ms);
CREATE INDEX ix_sightings_started  ON sightings(started_ms);
CREATE INDEX ix_sightings_open     ON sightings(ended_ms) WHERE ended_ms IS NULL;
CREATE INDEX ix_sightings_max_range ON sightings(max_range_nm, id);
CREATE INDEX ix_sightings_callsign       ON sightings(callsign_last  COLLATE NOCASE, aircraft_id);
CREATE INDEX ix_sightings_callsign_first ON sightings(callsign_first COLLATE NOCASE, aircraft_id);
```

The partial index on open sightings makes unclean-shutdown recovery (SPEC §71) and the
"no new sighting before close" rule cheap. `closure_reason='shutdown_recovery'` marks
sightings closed by startup recovery, giving diagnostics an honest trail.

`ix_sightings_max_range` serves `docs/API.md` §3.6's `sort=max_range_nm` in both
directions (`id` is the list endpoint's pagination tiebreaker). It was added in rev 0013
after slice 050 measured that sort at 8.0 s over 1.64M sightings. The remaining
documented sorts — `duration_s` and `closest_approach_nm` — and the `interesting` filter
stay unindexed on purpose: every index here is rewritten by the single writer on each
30-second flush of an open sighting, and a second sort index measured about 2.6x the
baseline per-sighting write cost again (issue #115; `docs/PERFORMANCE.md` §7.7).

`ix_sightings_callsign` and `ix_sightings_callsign_first` (rev 0018, slice 083) serve
the case-insensitive callsign prefix in `docs/API.md`'s `q` search, on `/sightings` and
on the Aircraft page's "any callsign it has flown"; `aircraft_id` rides along so "which
airframes flew this prefix" comes from the index entries. Neither carries the flush cost
above: `callsign_last` is written only when the callsign actually changes (the ORM
leaves an unchanged column out of the flush's `UPDATE`) and `callsign_first` is set
once, so each costs one entry per sighting. Without them, a prefix matching nothing read
every sighting — 1.6 s over slice 050's 1.64M.

### 2.4 Track storage — slice 052 (`sighting_track_checkpoints`, `sighting_tracks`)

Track storage uses **two structures** (SPEC §19; ADR-0005 — packed row-per-sighting
storage is the v1 design, adopted at the Phase 0 review gate to keep multi-year
storage within Pi 4 budgets):

1. **Active sighting — `sighting_track_checkpoints`**: the full-resolution current
   track lives in memory; the persistence worker checkpoints batches of points every
   ~30 s so a power cut loses at most the checkpoint interval. Checkpointed points are
   lightly thinned (collinear cruise points at unchanged altitude may be skipped —
   crash recovery therefore yields a pre-thinned path; constants finalized in slice
   052). Rows are **deleted at sighting close**, so this table's steady-state size is
   bounded by concurrent traffic, not history.

```sql
CREATE TABLE sighting_track_checkpoints (
  sighting_id  INTEGER NOT NULL REFERENCES sightings(id),
  seq          INTEGER NOT NULL,           -- ordering within sighting
  ts_ms        INTEGER NOT NULL,
  lat          REAL NOT NULL,
  lon          REAL NOT NULL,
  alt_ft       INTEGER,                    -- NULL on ground/unknown
  gs_kt        REAL,
  track_deg    REAL,
  pos_source   INTEGER NOT NULL,           -- integer code (0=adsb,1=mlat,2=none,3=other)
  PRIMARY KEY (sighting_id, seq)
) WITHOUT ROWID;
```

2. **At close — `sighting_tracks`**: the in-memory track is simplified with
   Douglas-Peucker (on the lat/lon/alt polyline, epsilon tuned for ~40–80 retained
   points on typical transits) and written as **one row per sighting** holding a
   compact packed binary encoding of the ordered, timestamped points — per point:
   time delta, lat, lon, altitude, ground speed, track, and position-source code.
   Checkpoint rows are then deleted in the same transaction. This is explicitly
   playback-capable: every retained point keeps its own timestamp, position,
   altitude, speed, track, and position source, so future historical playback needs
   no schema change — only a decoder for the packed format, which ships with it.

```sql
CREATE TABLE sighting_tracks (
  sighting_id      INTEGER PRIMARY KEY REFERENCES sightings(id),
  encoding_version INTEGER NOT NULL,       -- packed-format version for forward compat
  point_count      INTEGER NOT NULL,
  started_ms       INTEGER NOT NULL,       -- absolute base for per-point time deltas
  points_blob      BLOB NOT NULL           -- packed array (delta-encoded ints)
) WITHOUT ROWID;
```

Finalized in slice 052 (encoding v1): 5-byte header (`<BI` version, point_count) +
21 B/point (`<iiiiHHB`): dt_ms int32, lat/lon int32 deltas at 1e-5° (~1 m), altitude
int32 raw feet, ground speed uint16 at 0.1 kt, track uint16 at 0.01°, position-source
uint8; sentinels preserve None, out-of-range values clamp. Simplification epsilon
0.0005° (~56 m cross-track, cos-lat-scaled planar) plus a 100 ft altitude-profile
pass, union retained; checkpoint thinning at a 10× tighter tolerance (0.00005° /
25 ft) so it is invisible in the archive.

The packed encoding (delta-encoded scaled integers) costs ~16–21 B/point, so a typical
simplified track is a ~1–1.5 KB payload in a single clustered row instead of dozens of
b-tree rows. **On disk that row costs more than its payload:** a `WITHOUT ROWID` row
holds at most 1002 bytes inline at SQLite's default 4096-byte page size, so a record
beyond ~46 points spills a whole 4 KiB overflow page — 54.5% of tracks do, and slice
050 measured the table at **2,868 B/row** ([ADR-0014](adr/0014-track-storage-cost.md)
accepts that for v1 and defers the layout remedy; §9 sizes growth from the measured
figure). Reads are always "the whole path for sighting N" (sighting detail, future
playback), which the pack/unpack repository interface serves as points-in/points-out —
callers never see the encoding. `encoding_version` makes future format evolution an
additive migration.

### 2.5 `sighting_events` — slice 052

Meaningful state changes only (SPEC §52) — never one row per decoder snapshot.

```sql
CREATE TABLE sighting_events (
  id           INTEGER PRIMARY KEY,
  sighting_id  INTEGER NOT NULL REFERENCES sightings(id),
  ts_ms        INTEGER NOT NULL,
  type         TEXT NOT NULL CHECK (type IN
                 ('callsign_change','squawk_change','emergency_start',
                  'emergency_end','route_enriched','classification_available',
                  'alert_matched','alert_severity_upgraded')),
  payload_json TEXT                        -- e.g. {"from":"7000","to":"7700"}
);
CREATE INDEX ix_sevents_sighting ON sighting_events(sighting_id, ts_ms);
```

`emergency_start` / `emergency_end` bracket an *emergency episode*: the span during
which either an emergency squawk or (since slice 086) the decoder's emergency state
declares one. Their payload is `{"squawk", "source", "kind"}` — `source` is `squawk`
or `decoder`, `kind` the `docs/API.md` §2.8 emergency kind (7600 is `nordo`, 7700
`general`, 7500 `unlawful`); the squawk is named when both declare. Rows written
before slice 086 carry `squawk` alone. `sightings.had_emergency` latches for either
source.

---

## 3. Metadata, classification, operators (slices 021–024)

### 3.1 `metadata_sources` — slice 021

```sql
CREATE TABLE metadata_sources (
  source          TEXT PRIMARY KEY,        -- 'mictronics' | 'faa' | 'airports' | 'opensky'
  last_attempt_ms INTEGER,
  last_success_ms INTEGER,
  status          TEXT NOT NULL DEFAULT 'never_run'
                    CHECK (status IN ('never_run','ok','failed')),
  dataset_version TEXT,                    -- upstream version/hash
  row_count       INTEGER,
  last_error      TEXT
) WITHOUT ROWID;
```

Per-source status reporting (SPEC §27) reads straight from this table; it also feeds
"metadata database age" in health (SPEC §67) and backup manifests (SPEC §72).

Since slice 131 it is also the **schedule** for automatic updates
([ADR-0021](adr/0021-scheduled-metadata-updates.md)); no column was added. A source is
due `metadata.auto_update_days` after `last_success_ms` (never, while that is `NULL`),
and when `last_attempt_ms > last_success_ms` — the newest attempt failed or never
finished — not before `last_attempt_ms` plus a back-off of 24 h (7 days once the source
has been overdue a week). `last_attempt_ms` is written when an attempt *starts*, which is
what makes an attempt that crashed the process count. A run the free-space guard skips
writes nothing here. The `metadata_updated` activity event's payload gains `automatic`
and `skipped` booleans (absent on events recorded before slice 131); a skipped run is
one event whose payload also lists the due sources in `sources`.

### 3.2 `aircraft_metadata` — slice 021 (rows from 022/023)

**One row per (icao24, source)** — sources never overwrite each other; imports replace
only their own rows, transactionally (staging table → validate → swap inside one
transaction; a failed import leaves prior rows untouched).

```sql
CREATE TABLE aircraft_metadata (
  icao24           TEXT NOT NULL,
  source           TEXT NOT NULL REFERENCES metadata_sources(source),
  registration     TEXT,
  type_code        TEXT,                   -- ICAO type designator, e.g. B738
  model            TEXT,
  manufacture_year INTEGER,
  operator_name    TEXT,
  owner            TEXT,                   -- FAA; 'Unknown' handling in code
  military_flag    INTEGER,                -- upstream flags, normalized
  flags_json       TEXT,                   -- remaining source-specific flags
  updated_ms       INTEGER NOT NULL,
  PRIMARY KEY (icao24, source)
) WITHOUT ROWID;
```

### 3.3 `aircraft_metadata_resolved` — slice 021

Field-level precedence is resolved **at import time** into one row per icao24, with a
source tag beside every resolved field. Rationale: the Aircraft page sorts and filters
on resolved type/operator in SQL, so resolution must be materialized; a generic
per-field EAV provenance table was rejected as slow and unqueryable at this scale.
Built before the import transaction and installed by it (below); also refreshed for a
single aircraft when a better source arrives.

```sql
CREATE TABLE aircraft_metadata_resolved (
  icao24            TEXT PRIMARY KEY,
  registration      TEXT,  registration_src TEXT,
  type_code         TEXT,  type_code_src    TEXT,
  model             TEXT,  model_src        TEXT,
  manufacture_year  INTEGER, year_src       TEXT,
  operator_name     TEXT,  operator_src     TEXT,
  operator_group_id INTEGER REFERENCES operator_groups(id),
  owner             TEXT,  owner_src        TEXT,
  updated_ms        INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX ix_amr_registration ON aircraft_metadata_resolved(registration);
CREATE INDEX ix_amr_type         ON aircraft_metadata_resolved(type_code);
CREATE INDEX ix_amr_opgroup      ON aircraft_metadata_resolved(operator_group_id);
CREATE INDEX ix_amr_registration_nocase ON aircraft_metadata_resolved(registration COLLATE NOCASE);
CREATE INDEX ix_amr_operator_nocase     ON aircraft_metadata_resolved(operator_name COLLATE NOCASE);
```

The two `NOCASE` indexes (rev 0018, slice 083) serve the Aircraft page's
case-insensitive prefix search (`docs/API.md` §3.5 `q`); `type_code` needs none because
it is stored upper-case. The promotion swap drops both before its bulk copy and rebuilds
them after, inside the same transaction: maintained row by row they tripled the
single-writer swap (a 900k-row replay on disk: ~20 s without them, ~62 s maintaining
them), while a drop-and-rebuild measured ~21 s — within noise of not having them.

Rebuilt whole on every metadata import — but **not** inside the promotion transaction.
Resolving an airframe is Python work, and doing it for a million of them under the single
writer stalled everything else that writes (issue #185). Since slice 075 the new resolution
is built first, page by page, into

```sql
CREATE TABLE aircraft_metadata_resolved_staging (  -- identical columns to the above
  icao24            TEXT PRIMARY KEY,
  ...                                              -- no FK, no indexes
  updated_ms        INTEGER NOT NULL
) WITHOUT ROWID;
```

and the promotion then installs it with one `INSERT … SELECT`. The scratch table carries
**no** `operator_groups` foreign key — its group ids belong to the curated directory the
same transaction is about to install, so the reference would be checked against the
outgoing one — and **no** secondary indexes, since nothing queries it. Rows in it are
scratch in the same sense as `aircraft_metadata_staging`'s: cleared when a build starts,
consumed by the promotion, and emptied by `Clear Metadata Cache`.

`*_src` values: `mictronics | faa`, plus `opensky` on installs that enabled the
opt-in OpenSky source (ADR-0013) — and there only in `model_src`, `year_src`,
`operator_src` or `owner_src`, since it is ranked below both other sources and never
claims a registration or type code. Together with the three-tier provenance model
(§8), this satisfies SPEC §22 without a per-field provenance table.

The `operator_groups` FK is valid from birth: `operators`/`operator_groups` are
**created in slice 021's migration** (see §3.5) even though their curated content
arrives in slice 024 — with `foreign_keys=ON` (ADR-0001) the referenced table must
exist when this table is created.

### 3.4 `aircraft_classification` — slice 024

Computed classification with per-claim provenance and confidence (SPEC §39: weak
evidence ⇒ `unknown`, never false certainty). Recomputed at metadata import; keyed by
icao24 so classification exists even before first observation.

```sql
CREATE TABLE aircraft_classification (
  icao24            TEXT PRIMARY KEY,
  military          INTEGER NOT NULL DEFAULT 0,
  military_src      TEXT, military_conf REAL,
  government        INTEGER NOT NULL DEFAULT 0,
  government_src    TEXT, government_conf REAL,
  law_enforcement   INTEGER NOT NULL DEFAULT 0,
  law_enforcement_src TEXT, law_enforcement_conf REAL,
  mission_category  TEXT NOT NULL DEFAULT 'unknown' CHECK (mission_category IN
                      ('commercial_passenger','cargo','general_aviation',
                       'business_aviation','military','government',
                       'law_enforcement','medical','firefighting','training',
                       'helicopter','unknown')),
  mission_src       TEXT, mission_conf REAL,
  icon_category     TEXT NOT NULL DEFAULT 'unknown',  -- map icon hierarchy input
  updated_ms        INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX ix_class_mil ON aircraft_classification(military) WHERE military = 1;
CREATE INDEX ix_class_gov ON aircraft_classification(government) WHERE government = 1;
CREATE INDEX ix_class_law ON aircraft_classification(law_enforcement) WHERE law_enforcement = 1;
CREATE INDEX ix_class_mission ON aircraft_classification(mission_category);
```

Built beside the resolved rows and by the same pass, into the same kind of scratch table:

```sql
CREATE TABLE aircraft_classification_staging (  -- identical columns to the above
  icao24            TEXT PRIMARY KEY,
  ...                                           -- no CHECK, no indexes
  updated_ms        INTEGER NOT NULL
) WITHOUT ROWID;
```

No `CHECK` on `mission_category` and no partial indexes: the vocabulary is enforced where
the rows come to rest, one `INSERT … SELECT` later, and nothing reads this table in
between (slice 075).

`*_src` values: `mictronics | faa | heuristic`.

### 3.5 `operator_groups`, `operators` — created in slice 021, populated in slice 024

Curated normalization data (versioned data file in the repo, loaded into tables so SQL
can join/filter). The **tables are created by slice 021's migration** so
`aircraft_metadata_resolved`'s FK is valid from the first metadata migration; the
curated content and normalization logic land in slice 024. Exact operator strings are
always preserved on the metadata rows; grouping is additive (SPEC §38).

```sql
CREATE TABLE operator_groups (
  id    INTEGER PRIMARY KEY,
  slug  TEXT NOT NULL UNIQUE,              -- 'delta', 'fedex', ...
  name  TEXT NOT NULL
);
CREATE TABLE operators (
  name     TEXT PRIMARY KEY,               -- exact operator string
  group_id INTEGER NOT NULL REFERENCES operator_groups(id)
) WITHOUT ROWID;
```

### 3.6 `airports` — slice 027

From OurAirports (public domain). ~80k rows.

```sql
CREATE TABLE airports (
  id           INTEGER PRIMARY KEY,
  ident        TEXT NOT NULL UNIQUE,       -- ICAO/GPS ident
  iata         TEXT,
  name         TEXT NOT NULL,
  type         TEXT NOT NULL,              -- large_airport ... heliport
  lat          REAL NOT NULL,
  lon          REAL NOT NULL,
  elevation_ft INTEGER,
  iso_country  TEXT
);
CREATE INDEX ix_airports_lat ON airports(lat, lon);
CREATE INDEX ix_airports_iata ON airports(iata) WHERE iata IS NOT NULL;
```

Nearest-airport lookup: bounding-box on the `(lat, lon)` index, refine by great-circle
in code. At 80k rows this needs no R*Tree dependency.

---

## 4. Watchlists & alerts (slices 037–038)

### 4.1 `watchlists`, `watchlist_entries` — slice 037

```sql
CREATE TABLE watchlists (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,   -- migration 0022: ids never reused
  name        TEXT NOT NULL UNIQUE,
  description TEXT,
  created_ms  INTEGER NOT NULL
);
CREATE TABLE watchlist_entries (
  id           INTEGER PRIMARY KEY,
  watchlist_id INTEGER NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL CHECK (kind IN
                 ('icao24','registration','type_code','operator','category')),
  value        TEXT NOT NULL,              -- normalized (lowercase icao24, upper reg)
  note         TEXT,
  created_ms   INTEGER NOT NULL,
  UNIQUE (watchlist_id, kind, value)
);
CREATE INDEX ix_wentries_kind_value ON watchlist_entries(kind, value);
```

Live matching loads entries into an in-memory index; the table index serves CRUD and
future audit queries.

### 4.2 `alert_rules` — slice 038

Conditions are an **embedded, Pydantic-validated JSON document**, not a child table.
Justification: v1 conditions are a small closed set combined with AND only (SPEC §43) —
they are evaluated in memory against live state, never queried relationally; a
conditions table would add joins and migration surface for zero query benefit. The JSON
schema is versioned (`conditions_json.version`) so a future nested-expression feature
migrates explicitly.

```sql
CREATE TABLE alert_rules (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,  -- migration 0022: ids never reused
  name            TEXT NOT NULL,
  description     TEXT,
  severity        TEXT NOT NULL CHECK (severity IN
                    ('info','interesting','high','critical')),
  enabled         INTEGER NOT NULL DEFAULT 1,
  template_key    TEXT,                    -- non-null if instantiated from a template
  conditions_json TEXT NOT NULL,
  created_ms      INTEGER NOT NULL,
  updated_ms      INTEGER NOT NULL
);
```

Condition kinds (each optional, all AND-ed): `classification` (mil/gov/law/mission),
`type_code`, `model`, `watchlist_id`, `rare_aircraft {max_sightings}`,
`rare_type {max_sightings}`, `max_distance_nm`, `min_distance_nm`, `max_alt_ft`,
`min_alt_ft`. Emergency-squawk detection is built in and rule-independent (SPEC §47).

**Version 2** (slice 089) adds `squawk_in`, `callsign_glob`, `registration_glob`,
`min/max_ground_speed_kt`, `min/max_vertical_rate_fpm`, `emitter_category_in` and
`within_area` (a GeoJSON `Polygon`, one closed ring of 3–64 `[lon, lat]` vertices) —
still AND-ed, still optional; shapes and bounds in [API.md](API.md) §5. **No
migration:** the v1 key set is a strict subset of v2's, so a stored `"version": 1`
document is upgraded on read by bumping the number alone and evaluates identically; its
text is rewritten as v2 only when the rule is next saved. A `squawk_in` rule is an
ordinary rule beside the built-in emergency detection, never a replacement for it.

**Ids are never reused** (slice 135, issue #390, migration 0022). A rule id keys state
that outlives the rule: the alert engine's per-sighting dedupe key `rule:{id}` and the
activity feed's `alert_triggered:{rule_id}:{sighting_id}` dedupe key. A watchlist id is
held in a rule's `conditions_json` (`watchlist_id`) after the watchlist is deleted. With
a plain `INTEGER PRIMARY KEY`, SQLite hands out `max(id) + 1`, so a rule created after
the newest was deleted took its id and inherited its dedupe: it stayed silent for every
aircraft the deleted rule had matched in its open sighting. Both tables are therefore
`AUTOINCREMENT`, and the engine also drops a deleted rule's `rule:{id}` keys when the
rule set reloads (an edited rule keeps its id and its dedupe).

Migration 0022 rebuilds both tables (copy, drop, rename) with foreign keys suspended
and checked afterwards (`alert_matches.rule_id` and the cascading
`watchlist_entries.watchlist_id` reference them), and it is resumable from any
interrupted step. It raises each table's `sqlite_sequence` mark to cover ids freed
before the upgrade that are still referenced: the largest rule id named by an
`alert_triggered` dedupe key, and the largest `watchlist_id` in any rule's conditions.
Its cost scales with `alert_matches` and the alert activity events, not with the file:
400,000 of each upgrade in about 0.2 s on a desktop SSD.

### 4.3 `alert_matches` — slice 038

```sql
CREATE TABLE alert_matches (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,  -- migration 0023: ids never reused
  rule_id      INTEGER REFERENCES alert_rules(id),   -- NULL for built-ins
  builtin_key  TEXT,                                 -- e.g. 'emergency_7700'
  sighting_id  INTEGER NOT NULL REFERENCES sightings(id),
  aircraft_id  INTEGER NOT NULL REFERENCES aircraft(id),
  matched_ms   INTEGER NOT NULL,
  severity     TEXT NOT NULL CHECK (severity IN
                 ('info','interesting','high','critical')),
  reason       TEXT NOT NULL,              -- human-readable match reason
  notified     INTEGER NOT NULL DEFAULT 0,
  CHECK (rule_id IS NOT NULL OR builtin_key IS NOT NULL)
);
CREATE UNIQUE INDEX ux_amatch_rule_sighting
  ON alert_matches(rule_id, sighting_id) WHERE rule_id IS NOT NULL;
CREATE UNIQUE INDEX ux_amatch_builtin_sighting
  ON alert_matches(builtin_key, sighting_id) WHERE builtin_key IS NOT NULL;
CREATE INDEX ix_amatch_matched ON alert_matches(matched_ms);
```

The unique indexes are the once-per-sighting-per-rule dedupe guarantee (SPEC §48) at
the storage layer, surviving restarts. Severity upgrades of built-ins use distinct
`builtin_key`s, which is exactly the allowed "higher-priority condition may notify
again" path.

Since slice 086 the decoder's emergency state is a second built-in source, and
built-in keys name the emergency *kind* rather than the source: a kind a squawk also
declares keeps that squawk's key (`nordo` → `emergency_7600`, `general` →
`emergency_7700`, `unlawful` → `emergency_7500`), and the three kinds no squawk can
express get their own (`emergency_minfuel`, `emergency_lifeguard`,
`emergency_downed`). So one emergency reported by both the transponder and the
decoder is one row whichever arrives first, and the unique index keeps it that way;
the row's `reason` names the source ("Emergency squawk 7600 (radio failure)" or
"Decoder emergency state: no radio").

`notified` is the one column here that is not a fact about the match: it records that
at least one FlightSite client actually showed a browser `Notification` for the row.
Only that client can say so, so it is written by the frontend through
`POST /api/internal/alerts/matches/{id}/notified` (`docs/API.md` §5) and never by the
server on broadcast. The transition runs one way, `0` → `1`, and is idempotent.

**Ids are never reused** (slice 145, issue #395, migration 0023). A match id is held
outside its row: every `alert_triggered` and `emergency_squawk` activity event carries
it as `match_id` in its payload, and a browser notification holds it for up to
`sighting.close_s` before posting the `notified` marker. Matches are deleted by
retention, by deleting their rule and by migration 0021, and with a plain
`INTEGER PRIMARY KEY` SQLite handed the newest deleted id to the next match, so a late
marker could flag a different match as notified. The table is therefore
`AUTOINCREMENT`, and a marker for a deleted match is a `404` with no write.

Migration 0023 rebuilds the table (copy, drop, rename, then the three indexes, whose
names cannot coexist with the old table's) with foreign keys suspended and checked
afterwards, and it is resumable from any interrupted step. It raises the table's
`sqlite_sequence` mark to the largest `match_id` any `alert_triggered` or
`emergency_squawk` event names, so an id freed before the upgrade but still named by
the feed is not handed out again (a payload value outside 1 to 2^52 (below JavaScript's 2^53 − 1 safe-integer limit, leaving headroom for later ids), such as one near 2^63, is taken as corrupt
and ignored; the bound is absolute so no real id is rejected). Its cost scales with `alert_matches` and the alert
activity events: 200,000 of each upgrade in about 0.8 s on a desktop SSD. The old
table's pages go to the freelist (about 6.6 MB at 80,000 matches) and are reused by
later writes; no `VACUUM` is run.

#### 4.3.1 Purge of the false rarity matches (rev 0021, slice 126)

Until slice 125 (issue #360) the engine evaluated a sighting before the metadata cache
had resolved its airframe, and read the missing rarity count as "never seen here".
So every sighting matched every `rare_aircraft` rule, including the shipped
"First-ever aircraft" (`max_sightings` 1) and "Locally rare aircraft" (2). Rev 0021
deletes that history, with the owner's approval. It is data only, with no schema
change:

- **Selected:** a *rule* match whose rule has
  `json_extract(conditions_json, '$.rare_aircraft.max_sightings')` and whose airframe
  has at least that many sightings strictly earlier than the matched one, ordered by
  `(started_ms, id)`. Conditions are ANDed, so this is enough whatever else the rule
  checks. Built-in matches (`builtin_key`) are never selected.
- **Deleted:** the match, and its `alert_triggered` activity event (dedupe key
  `alert_triggered:{rule_id}:{sighting_id}`, with a payload `match_id` equal to the
  match's id or absent, as on events from before issue #104).
- **Reconciled:** the sighting's `alert_matched` / `alert_severity_upgraded` events
  are made what `apply_alert_severity` would have written for the surviving matches.
  Events are tied to matches by `(ts_ms, reason)`. A surviving upgrade that is now the
  first alert event is retyped `alert_matched`. A surviving same-severity match that
  wrote no event gets its `alert_matched`. An event with no match row (a deleted rule's)
  stays, and its severity still counts.
- **Recomputed:** `sightings.max_alert_severity`, the highest remaining severity by
  rank, or `NULL`. The `analytics_rollup_through_day` watermark is deleted, so the next
  startup rebuilds every `daily_stats` row, including `interesting`, from the corrected
  sightings (§10). Nothing else stores a count of matches.

Caveats:

- A rule whose threshold was edited is judged at its **current** `max_sightings`.
- A deleted rule's matches went with the rule. Its events are kept as above.
- Notifications and webhooks already delivered cannot be recalled. A deleted match's
  `notified` flag goes with its row.
- The freed pages stay in the file. `VACUUM` (with the stack stopped) returns them to
  the filesystem. It is optional. The `-wal` file also keeps its high-water size until
  a truncating checkpoint.
- The downgrade is a no-op. The history can be restored only from a backup, so take
  one first ([BACKUP.md](BACKUP.md#before-upgrading)).
- **Disk headroom.** Have free space of about the database's size. Until the commit,
  the WAL holds every page the purge modifies, and the working set is a `TEMP` table
  in a temporary file. For a 1.3 GB database, estimate 0.6 to 0.8 GB of WAL and about
  100 MB of temporary table.

**The revision is one transaction.** `flightsite.db.migrate.upgrade` runs it under
`engine.begin()` and Alembic's `begin_transaction()`, and nothing in the batch loop
commits. A run that is interrupted (crash, kill, full disk) rolls back completely and
leaves the database at 0020. The next start then does the whole purge again. The
batches of 500 sightings bound only the rows held in Python. The revision is also
idempotent: on a database with no false matches left, it selects nothing and writes
nothing, and the watermark is kept.

On a copy of a production database (1.3 GB, 378,505 sightings, 678,318 false matches
of 754,155) it took about a minute on a desktop x86-64 with NVMe. Estimate 3 to 5
minutes on a Pi, plus 30 to 60 s for the analytics rebuild that follows. The backend
answers no health check meanwhile, so the upgrade starts the backend first
([INSTALL.md §8.1](INSTALL.md#81-the-upgrade-that-removes-the-false-rarity-alerts-rev-0021)).

---

## 5. Activity & milestones (slice 035)

```sql
CREATE TABLE activity_events (
  id          INTEGER PRIMARY KEY,
  ts_ms       INTEGER NOT NULL,
  type        TEXT NOT NULL,               -- first_aircraft, new_type, range_record,
                                           -- alert, emergency, receiver_offline,
                                           -- receiver_restored, metadata_update,
                                           -- milestone, maintenance_issue, data_reset,
                                           -- feeder_offline, feeder_restored (077)
  severity    TEXT NOT NULL DEFAULT 'info' CHECK (severity IN
                ('info','interesting','high','critical')),
  aircraft_id INTEGER REFERENCES aircraft(id),
  sighting_id INTEGER REFERENCES sightings(id),
  payload_json TEXT,
  dedupe_key  TEXT UNIQUE                  -- restart/replay idempotency
);
CREATE INDEX ix_activity_ts ON activity_events(ts_ms DESC);
CREATE INDEX ix_activity_type_ts ON activity_events(type, ts_ms);

CREATE TABLE milestones (
  key         TEXT PRIMARY KEY,            -- 'first_military', 'unique_aircraft_1000',
                                           -- 'first_type_B52', ...
  achieved_ms INTEGER NOT NULL,
  aircraft_id INTEGER REFERENCES aircraft(id),
  value_num   REAL,
  payload_json TEXT
) WITHOUT ROWID;
```

One-time milestones live here (PK = natural key ⇒ fire-once for free). Rolling records
(max range ever, busiest day, highest simultaneous count) live in `lifetime_stats`
(§6.4) with their achievement moments; both emit `activity_events`.

---

## 6. Receiver metrics (slice 033), analytics rollups (slice 031) & feeder history (slice 077)

### 6.1 `receiver_metrics_raw` — windowed high-resolution samples

One wide row per sample (~15 s cadence). Decoder-native fields normalized; NULL where
a decoder doesn't supply a metric (SPEC §60).

```sql
CREATE TABLE receiver_metrics_raw (
  ts_ms             INTEGER PRIMARY KEY,
  messages_per_sec  REAL,
  positions_per_sec REAL,
  aircraft_visible  INTEGER,
  aircraft_with_pos INTEGER,
  max_range_nm      REAL,
  rssi_avg_db       REAL,
  rssi_peak_db      REAL
) WITHOUT ROWID;
```

Retention: pruned past the configured high-resolution window (**default 14 days**,
configurable 7–30 — Phase 0 decision per SPEC §64) after downsampling.

### 6.2 `receiver_metrics_hourly`, `receiver_metrics_daily`

```sql
CREATE TABLE receiver_metrics_hourly (
  hour_start_ms     INTEGER PRIMARY KEY,
  messages_total    INTEGER, positions_total INTEGER,
  msgs_per_sec_avg  REAL, msgs_per_sec_max REAL,
  pos_per_sec_avg   REAL, pos_per_sec_max  REAL,
  aircraft_avg      REAL, aircraft_max     INTEGER,
  max_range_nm      REAL,
  rssi_avg_db       REAL, rssi_peak_db     REAL,
  sample_count      INTEGER NOT NULL
) WITHOUT ROWID;
-- receiver_metrics_daily: identical shape keyed by local calendar day
CREATE TABLE receiver_metrics_daily (
  day               TEXT PRIMARY KEY,      -- 'YYYY-MM-DD' receiver-local (§10)
  messages_total    INTEGER, positions_total INTEGER,
  msgs_per_sec_avg  REAL, msgs_per_sec_max REAL,
  pos_per_sec_avg   REAL, pos_per_sec_max  REAL,
  aircraft_avg      REAL, aircraft_max     INTEGER,
  max_range_nm      REAL,
  rssi_avg_db       REAL, rssi_peak_db     REAL,
  sample_count      INTEGER NOT NULL
) WITHOUT ROWID;
```

Hourly is keyed on a UTC hour boundary and is unaffected by the receiver's timezone;
daily is receiver-local (§10). A timezone change therefore re-keys the daily tier for
the days `receiver_metrics_raw` still retains — the maintenance pass deletes those
rows and folds them again under the new zone — and leaves older ones alone, because
the samples they were folded from are gone and nothing could re-derive them (§10).

Hourly retained indefinitely (~8.8k rows/yr), daily indefinitely (365/yr). The signal
*distribution* chart (SPEC §62) is **not** derived from these tables: a histogram of
sample-averaged receiver RSSI is not a signal-strength distribution. It is computed
from the **per-sighting reception stats** (`sightings.rssi_avg_db` /
`rssi_peak_db`, slice 052 data) over the selected window — a real, already-stored
per-aircraft population — by slices 033/034.

### 6.3 `range_by_bearing_daily`

72 buckets of 5°; feeds the polar plot and coverage lifetime records. Kept
indefinitely (72 × 365 ≈ 26k rows/yr, trivial).

```sql
CREATE TABLE range_by_bearing_daily (
  day            TEXT NOT NULL,
  bearing_bucket INTEGER NOT NULL,         -- 0..71 (bucket * 5 deg)
  max_range_nm   REAL NOT NULL,
  at_ms          INTEGER NOT NULL,
  icao24         TEXT,                     -- who set it (fun + verification)
  PRIMARY KEY (day, bearing_bucket)
) WITHOUT ROWID;
```

### 6.3.1 `range_by_bearing_band_daily` (slice 087)

§6.3's record split by altitude band, for the Receiver page's coverage-by-altitude
chart and obstruction finder (issue #230). One row per receiver-local day, 5° sector
and band that heard anything; at most 72 × 3 = 216 rows a day (≈ 79k rows/yr at that
ceiling, ~4 MB/yr at §6.3's ~46 B/row), kept **indefinitely** like §6.3 — it is the
only record of how far the receiver heard at each altitude, and nothing could rebuild
it.

```sql
CREATE TABLE range_by_bearing_band_daily (
  day            TEXT NOT NULL,            -- receiver-local YYYY-MM-DD (§10)
  bearing_bucket INTEGER NOT NULL,         -- 0..71 (bucket * 5 deg)
  altitude_band  INTEGER NOT NULL,         -- 0: < 10,000 ft, 1: 10,000-25,000 ft,
                                           -- 2: >= 25,000 ft (barometric)
  max_range_nm   REAL NOT NULL,
  at_ms          INTEGER NOT NULL,
  icao24         TEXT,                     -- who set it
  sample_count   INTEGER NOT NULL,         -- receiver samples that heard this cell
  PRIMARY KEY (day, bearing_bucket, altitude_band)
) WITHOUT ROWID;
```

- **Bands** are half-open on barometric altitude (exactly 10,000 ft is band 1). An
  aircraft with no barometric altitude (on the ground, or none reported) is in no band
  and is not counted here, though it still counts toward §6.3.
- **Written** by the receiver-metrics service exactly as §6.3 is: each ~15 s sample
  yields the furthest aircraft per occupied (sector, band) cell; the service folds
  them per receiver-local day (resolved from the live zone on every sample) between
  flushes; each flush lands in the existing flush transaction as one multi-row upsert
  that keeps the further record (range, moment and airframe move together) and adds
  the sample counts. Never on the ingestion path.
- **`sample_count`** is the number of samples — not aircraft — that heard the cell:
  two aircraft in one sector at one instant are one sample. It is the evidence the
  obstruction finder's minimum (30 samples on 3 days, `docs/API.md` §3.9) is judged
  on.
- **Timezone changes** leave existing rows under the day they were written, as §6.3
  does (§10).

### 6.4 `lifetime_stats`

Rolling since-T0 aggregates and records (SPEC §63) that must survive all pruning.

```sql
CREATE TABLE lifetime_stats (
  key        TEXT PRIMARY KEY,             -- 'total_messages','total_positions',
                                           -- 'max_range_nm','max_range_at_ms',
                                           -- 'max_range_icao24','busiest_day',
                                           -- 'busiest_day_count','max_simultaneous',
                                           -- 'peak_msg_rate', ...
  value_num  REAL,
  value_text TEXT,
  updated_ms INTEGER NOT NULL
) WITHOUT ROWID;
```

### 6.5 Analytics daily rollups — slice 031

Maintained incrementally by the persistence worker at sighting close / day boundary,
with a backfill job for correctness repair. Property-tested against brute-force
recomputation.

```sql
CREATE TABLE daily_stats (
  day              TEXT PRIMARY KEY,       -- receiver-local date
  unique_aircraft  INTEGER NOT NULL DEFAULT 0,
  new_aircraft     INTEGER NOT NULL DEFAULT 0,   -- first-ever seen this day
  sightings        INTEGER NOT NULL DEFAULT 0,
  interesting      INTEGER NOT NULL DEFAULT 0,
  military         INTEGER NOT NULL DEFAULT 0,
  government       INTEGER NOT NULL DEFAULT 0,
  law_enforcement  INTEGER NOT NULL DEFAULT 0,
  max_range_nm     REAL,
  busiest_hour     INTEGER                 -- 0-23 local; closed-day value (see below)
) WITHOUT ROWID;

CREATE TABLE daily_type_stats (
  day        TEXT NOT NULL,
  type_code  TEXT NOT NULL,
  sightings  INTEGER NOT NULL,
  unique_aircraft INTEGER NOT NULL,
  PRIMARY KEY (day, type_code)
) WITHOUT ROWID;

CREATE TABLE daily_operator_stats (
  day        TEXT NOT NULL,
  operator_group_id INTEGER NOT NULL,
  sightings  INTEGER NOT NULL,
  unique_aircraft INTEGER NOT NULL,
  PRIMARY KEY (day, operator_group_id)
) WITHOUT ROWID;

CREATE TABLE type_stats (                  -- since-T0 per type; rarity + first-of-type
  type_code       TEXT PRIMARY KEY,
  unique_aircraft INTEGER NOT NULL DEFAULT 0,
  total_sightings INTEGER NOT NULL DEFAULT 0,
  first_seen_ms   INTEGER NOT NULL,
  last_seen_ms    INTEGER NOT NULL
) WITHOUT ROWID;
```

**Rare-type counts: one definition, two readers** (slice 128, issue #364).
`type_stats.unique_aircraft` is `count(aircraft)` joined to
`aircraft_metadata_resolved` by `icao24`, grouped by the resolved `type_code`. A
`rare_type {max_sightings}` alert condition counts the same airframes with the same
inequality (`unique_aircraft <= max_sightings`), so the condition and
`GET /analytics/rarity`'s `rare_types` answer alike, but they read it at different
times:

- `type_stats` is re-derived on each analytics rollup pass that rebuilt a day, and a
  sighting opening dirties its day, so the endpoint **trails a newly persisted
  airframe by one pass** (at most the 30 s flush interval).
- The alert engine reads the metadata cache's in-memory per-type map: the same
  `GROUP BY`, loaded whole at start and after each metadata import, with each entry
  also holding the highest `aircraft.id` it covers. A type changes only on import, so
  between imports the one thing that moves a count is a new `aircraft` row. When the
  engine evaluates an airframe whose id is above its type's mark, the count is
  *unknown*: the condition fails, the cache re-reads that one type, and the engine
  re-evaluates the airframe until the count includes it. A count is also unknown
  before the airframe's row has committed and before the map's first load. There is
  no `max(1, …)` floor any more: a count that includes the airframe is at least one.
  The mark is sound only because `aircraft` rows are never deleted and their ids only
  grow (§2.2): a count whose highest id is at least an airframe's id was read after
  that airframe's row committed. A slice that prunes airframes must revisit it. The
  wait and the re-read happen only while an enabled rule has a `rare_type` condition.

"Most frequently seen aircraft" over a window is deliberately **not** rolled up per
(day, aircraft): it is a `GROUP BY aircraft_id` over `ix_sightings_started` (≤ ~45k
rows for a 30-day window on a busy receiver — measured budget in slice 031); the
Since-T0 variant reads `aircraft.sighting_count`.

**Busiest hour has two sources by time range:** `daily_stats.busiest_hour` (slice
031) is the finalized **closed-day** value, written at the day boundary. The
**in-progress day's** busiest hour — needed by Today-at-a-Glance (slice 036) — is
served from slice 033's hourly metric table (`receiver_metrics_hourly.aircraft_max` /
counts for today's hours), since rollups for the current day are not yet final.

**The day key carries a zone, and `meta.analytics_rollup_zone` names it** (issue
#205). Every row here is a claim about a receiver-local date, which means nothing
without the zone it was computed in. Recording the zone is what lets a boot notice
that the receiver's timezone has changed since the rows were written and rebuild
them under the new one — see §10 for the rule and for why this is a repair rather
than a migration. The marker is claimed *before* the rebuild it triggers: the
watermark (`meta.analytics_rollup_through_day`) is the resumption state, so an
interrupted repair continues on the next boot instead of restarting.

**`new_aircraft` is stored but read live.** The column is the fold's own count of
airframes whose first-ever observation fell on the day. The API derives the same
figure from `aircraft.first_seen_ms` instead (`ix_aircraft_first_seen`), because
`GET /analytics/rarity`'s "never seen before" is defined that way and two visible
numbers for one quantity is worse than either alone (issue #205, finding R3-03).
The two agree by construction — `aircraft.first_seen_ms` is the minimum
`sightings.started_ms` for that airframe — and the live form is additionally exact
for an explicit mid-day window and available before the day's rollup has been
computed.

### 6.6 Feeder status history — slice 077

The Feeders page (`GET /api/v1/feeders/{name}/history`, [API.md](API.md) §3.12) draws
a gap timeline and a few connection statistics per feeder over 24 hours, 7 days and
30 days. Two tables, both written only by the feeder service
(`flightsite.feeders.service`) through the single writer, both `WITHOUT ROWID` on
their natural keys with no secondary indexes: every read is one feeder's time range,
which is exactly key order.

```sql
CREATE TABLE feeder_episodes (             -- one span of one committed state
  feeder     TEXT    NOT NULL,             -- the entry's configured name (a slug)
  started_ms INTEGER NOT NULL,
  ended_ms   INTEGER,                      -- NULL while this is the current state
  state      TEXT    NOT NULL,             -- 'up'|'degraded'|'down'|'unknown'
  PRIMARY KEY (feeder, started_ms)
) WITHOUT ROWID;

CREATE TABLE feeder_samples (              -- one reading per feeder per minute
  feeder       TEXT    NOT NULL,
  ts_ms        INTEGER NOT NULL,
  state        TEXT    NOT NULL,           -- the committed state at ts_ms
  metrics_json TEXT,                       -- {"peers": 14, ...}: numbers only, by kind
  PRIMARY KEY (feeder, ts_ms)
) WITHOUT ROWID;
```

- **Episodes** are written at once on every committed state change (the closing one
  updated, the next inserted), so an unclean stop never costs the record that a feeder
  went down. A `down` episode starts at the first failing poll. **An outage survives a
  restart:** stopping never closes a `down` episode, and the next start resumes it —
  the feeder is seeded as `down` since that row's `started_ms`, so its recovery closes
  the same row and the activity feed gets one `feeder_offline` and one
  `feeder_restored` for it. Any other open episode is closed at a clean stop; one an
  unclean stop left open is closed at the next start, at the last sample the old
  process wrote for that feeder (or at its own start, if none), and one belonging to
  a feeder no longer configured is closed at the start instant.
- **Samples** are buffered and written once a minute in one transaction. `metrics_json`
  keys depend on the feeder's kind (API §3.12); a missing or `null` key is a gap.
- **Names are not foreign keys.** `feeder` is the owner's configured slug; removing an
  entry from `config.yaml` closes its open episode and leaves its history to age out.
  No `CHECK` on `state`: the service is the only writer, and a value this build does
  not recognise reads back as `unknown`.
- **Retention** is enforced by the service's own maintenance loop every 5 minutes:
  samples older than **14 days**, closed episodes that ended more than **90 days** ago.
  An open episode is never pruned, however old its start.
- **Size.** Six feeders sample 8,640 rows a day, ~121k rows steady-state over 14 days
  at under 100 B each — about 10 MB; episodes are a handful a day.

---

## 7. Enrichment cache (slice 026, economy in slice 070)

```sql
CREATE TABLE route_cache (
  cache_key    TEXT PRIMARY KEY,           -- normalized callsign, nothing else
  status       TEXT NOT NULL CHECK (status IN ('ok','not_found','restricted','error')),
  origin_ident TEXT,
  destination_ident TEXT,
  payload_json TEXT,                       -- provider extras, schema-validated
  fetched_ms   INTEGER NOT NULL,
  expires_ms   INTEGER NOT NULL,
  confirmations    INTEGER NOT NULL DEFAULT 0,  -- separate days agreeing (0014)
  first_fetched_ms INTEGER,                     -- when this answer first arrived
  source       TEXT                             -- 'vrs' | 'aerodatabox' (0015)
) WITHOUT ROWID;
CREATE INDEX ix_route_cache_expiry ON route_cache(expires_ms);
```

**The key is the callsign.** It carried a UTC date bucket until slice 070, on the
reasoning that `DAL1234` is a different pair of airports next month — true, and the
wrong bound. Measured on the owner's receiver: 2,200–2,650 distinct airline callsigns
a day at ~190 lookups an hour, of which **62 % had already been heard the previous
day** after four days of history. A dated key therefore re-bought two thirds of
yesterday's answers every morning. Rows written under the old dated keys
(`DAL1234:2026-09-03`) are carried through migration 0014 and left to expire; nothing
reads them again.

**Expiry is now the whole staleness rule**, and it is deliberately asymmetric:

| Status | Meaning | TTL |
|---|---|---|
| `ok` | the provider named at least one airport | `enrichment.route_ttl_days` (default 7, 1–30) |
| `not_found` | the provider answered and has no route | 24 h — often an unfiled schedule, worth asking again tomorrow |
| `restricted` | HTTP 451: the flight is legally withheld ([#165](https://github.com/stevenpickles/flightsite/issues/165)) | `route_ttl_days` — the law does not change between sightings |
| `error` | reserved: a definitive, unusable answer for one key | — (unwritten) |

A provider *unavailability* — timeout, 429, 5xx, open circuit — is never stored: it is a
fact about the network, not about the flight, and caching it would turn one bad minute
into hours of false "no route" (SPEC §28: Unknown when uncertain).

**Who answered.** `source` (rev 0015) records which of the two sources named the route —
`vrs` for the offline directory below, `aerodatabox` for the online provider — so a cache
hit reaches `sightings.route_source` and the API's `provenance.route` correctly a week
later and across a restart, without the worker having to remember. It is deliberately
**not** given a `CHECK`: widening one costs a table rebuild (rev 0014 rebuilt this table
for exactly that reason), and a wrong value here could at worst leave a cached route
un-attributed until it expires. Rows written before rev 0015 carry `NULL` and are
re-attributed the next time their callsign is answered.

**Learned schedules.** A refresh returning the same origin/destination as the stored row
on a **different calendar day** increments `confirmations`; at **three** the row's expiry
is set **30 days** out, so a scheduled service costs one lookup a month rather than one a
week. A differing answer resets `confirmations` to 0 and `first_fetched_ms` to now, and
the row returns to the ordinary TTL. Provenance is unchanged by confirmation — the answer
is still the source's, confirmed against itself, never FlightSite's inference.

**Last known route (rev 0015).** When a row has expired and neither the directory nor the
provider can answer *now* — the day's budget is spent, the circuit breaker is open, the
provider returned 429 or timed out — the expired row is served anyway and its `expires_ms`
pushed **24 h** out; `fetched_ms` is left alone, so an outage can move neither the daily
budget ledger nor the confirmation count. The sighting keeps the route it had rather than
dropping to Unknown, with the provenance the original source earned. One serve per
callsign per day, logged once per callsign per UTC day as `route_cache_stale_served` and
counted in the diagnostics `enrichment.cache.stale_served` block. An expired `not_found`
row is never served this way: "nobody knows" is not a last known route.

**Early invalidation.** When the airport-context service (§3.6, slice 027) latches a
*departure* from a field the cached route does not call the origin, or an *arrival* at
one it does not call the destination, the row is deleted and the next observation buys a
fresh answer — once per callsign per process, so a persistent disagreement cannot become
a request per observation. This is the only path that deletes an unexpired row.

Expired rows are not deleted on read; they are simply not returned, and maintenance
prunes them by expiry.

---

## 7.1 Offline route directory (slice 071)

```sql
CREATE TABLE route_directory (
  callsign        TEXT PRIMARY KEY,  -- normalized, as route_cache keys it
  airline_code    TEXT,              -- upstream's ICAO designator; diagnostics only
  airport_codes   TEXT NOT NULL,     -- 'EGLL-KJFK', or 'VHHH-UACC-EBLG' for a milk run
  dataset_version TEXT NOT NULL      -- the artifact this row was imported from
) WITHOUT ROWID;

CREATE TABLE route_directory_staging (
  callsign      TEXT PRIMARY KEY,
  airline_code  TEXT,
  airport_codes TEXT NOT NULL
) WITHOUT ROWID;
```

**The primary origin/destination source** since SPEC §28's 2026-09-05 amendment
([ADR-0016](adr/0016-offline-route-directory.md)): the enrichment worker consults
`route_cache`, then this table, then AeroDataBox — so a callsign upstream knows costs one
indexed point lookup and no API credit, ever, and the provider is spent only on callsigns
nobody has filed a public schedule for.

Imported from the **Virtual Radar Server standing data** (CC0 1.0) by
`flightsite/metadata/sources/routes.py`, through the same slice-025 "Update Aircraft
Metadata" action every other dataset uses, with its own `metadata_sources` row and its own
independent outcome (SPEC §27). Measured against the live upstream on 2026-09-05: 619,828
rows, all with distinct callsigns; **619,770 imported** (58 dropped as callsigns no lookup
could ever ask for); 585,303 two-leg paths, 30,499 three-leg, out to twelve.

**`airport_codes` is upstream's own spelling** — ICAO idents separated by `-`. The origin
is the first code and the destination the last; intermediate stops are kept rather than
dropped, because they are the only record of why a flight that left Hong Kong landed in
Belgium, and they ride along in `route_cache.payload_json` for a multi-leg route. Nothing
derives, completes or corrects a code.

**`dataset_version` is stamped onto every row at promotion.** The table is replaced whole
by each import, so a row cannot outlive its snapshot, and "which version said this?" is
answerable without a join.

**Why a staging table**, unlike `airports` (§3.6), which buffers its 71,190 rows in
memory: the parsed route corpus measures **138 MB** as Python objects — the
aircraft-snapshot magnitude, not the airport one. So rows are staged in short writer
transactions and promoted with one `DELETE` + `INSERT … SELECT` inside a single
transaction, exactly as `aircraft_metadata_staging` is (§3.2). Peak memory during an
import is one batch. The staging table carries no `dataset_version` (the version is known
only once the artifact has validated) and no `source` column (exactly one source writes
routes; a second one would need it here).

**Read only off the hot path.** The lookup is made on the enrichment worker's own task,
once per callsign per cache TTL — a directory hit is written straight into `route_cache`,
so the next observation of the same flight is answered by the gate in front of this table.
Nothing in the live path, ingestion or the API serializers touches it
(`docs/ARCHITECTURE.md` §3.1).

**Staleness is the accepted cost.** This is community-corrected data with no freshness
guarantee. Two things bound it: `provenance.route` publishes `vrs` so a client can say
where the route came from, and the slice-070 airport-context check invalidates a
contradicted row immediately — routing the re-ask to the **provider** and skipping the
directory for that callsign for the cache TTL, because re-reading a file cannot produce a
newer answer.

---

## 8. Provenance model (SPEC §22)

Three tiers, matched to how each datum actually flows — chosen over a generic
per-field provenance table (unbounded growth, join-heavy reads, no query need):

1. **Live/decoder fields** (position, altitude, speed, squawk, signal): provenance is
   structural — the ingest layer tags each live field `decoder` or `derived`
   (distance/bearing, ground inference) and `position_source` distinguishes
   `adsb | mlat | none | other` per SPEC §21 (canonical values in API.md
   §Conventions). Persisted per track point (checkpoints and packed tracks); not
   stored per decoder update elsewhere.
2. **Aircraft metadata**: per-source rows (`aircraft_metadata`) plus `_src` columns on
   every resolved field (`aircraft_metadata_resolved`, `aircraft_classification`),
   giving true field-level provenance for everything enrichment-derived.
3. **Sighting flight context**: `route_source` — `vrs` for the offline route directory
   (§7.1) or `aerodatabox` for the online provider — vs the `inferred_*` columns
   (local heuristic) keep externally-reported routes and local inference structurally
   separate; enrichment arrival is also a `sighting_event`. Both route values are
   *reported*; neither is FlightSite's own inference, which is what the separate
   columns exist to say.

The API composes these into per-field provenance for the detail UI.

---

## 9. Retention & growth model (SPEC §64–66)

| Table | Retention |
|---|---|
| aircraft, sightings, sighting_tracks, sighting_events, milestones, activity_events, lifetime_stats, daily_* rollups, type_stats, range_by_bearing_daily, range_by_bearing_band_daily | **Indefinite** (until user reset) |
| sighting_track_checkpoints | Deleted at sighting close / recovery (bounded by concurrent traffic) |
| receiver_metrics_raw | High-res window, default **14 days** (7–30 configurable) |
| receiver_metrics_hourly/daily | Indefinite |
| feeder_samples | **14 days** (feeder service maintenance, slice 077) |
| feeder_episodes | **90 days** after an episode ends; the open one is never pruned (slice 077) |
| route_cache | TTL-pruned |
| aircraft_metadata* | Replaced per source at import |

**Growth arithmetic — two calibration scenarios.** The first models a typical
suburban receiver; the second models the SPEC §5 design envelope (peak ~500
simultaneously visible aircraft). A receiver peaking near 500 plausibly averages
150–200 concurrent aircraft around the clock; with a ~15-minute mean sighting that
implies roughly 15,000–20,000 sightings/day (we size at 18,000). Both use the packed
track design (§2.4): a simplified track averages ~60 points and ~1.3 KB of packed
payload, which costs **~2,870 B on disk** once SQLite's overflow pages are counted
(§2.4 and [ADR-0014](adr/0014-track-storage-cost.md) explain why; that row is 86% of
the database, so it decides these totals).

**The figures below are the ones slice 050 measured** — see
[PERFORMANCE.md §7.6](PERFORMANCE.md) for the runs behind them. The original design
estimate was 1.0–1.2 GB/year for Scenario A and 12–14 GB/year for Scenario B, sized
on ~1.3 KB per track row; ADR-0014 records why that was 2.2× too low per row, accepts
the measured cost for v1, and defers the layout remedy. The estimate is quoted here
and in `perf/storage_qualification/scenarios.py` only so the size of the gap stays
visible.

*Scenario A — typical suburban receiver (~1,500 sightings/day, ~750 unique/day):*

| Table | Rows/yr | Bytes/row measured (incl. overhead) | ~Size/yr |
|---|---|---|---|
| sightings | 1,500 × 365 ≈ **550k** | ~180 B | ~100 MB |
| sighting_tracks (packed) | ≈ **505k** (~92% of sightings carry a track) | **~2,870 B** | **~1.45 GB** |
| sighting_events (~2.5/sighting) | ≈ **1.4M** | ~75 B | ~105 MB |
| aircraft (new) | ~40k/yr | ~100 B | ~4 MB |
| activity_events (~200/day) | ~73k | ~145 B | ~11 MB |
| alert_matches (~100/day) | ~37k | ~125 B | ~5 MB |
| receiver_metrics_raw | steady-state 14 d × 5,760/day ≈ 81k rows | ~70 B | ~6 MB steady |
| hourly + daily + rollups + bearing | < 60k | small | < 5 MB |
| banded bearing (§6.3.1, slice 087) | ≤ 79k (216/day ceiling) | ~46 B | ≤ 4 MB |

**Scenario A total ≈ 1.7 GB/year** (measured: **1.68**) → a 3-year database is
**~5 GB** (measured: 5.03 GB). Comfortable on any Pi 4 storage, but not the 3–4 GB
the design estimate promised.

*Scenario B — SPEC §5 envelope (~18,000 sightings/day, ~4,000+ unique/day):*

| Table | Rows/yr | ~Size/yr |
|---|---|---|
| sightings | 18k × 365 ≈ **6.6M** | ~1.2 GB |
| sighting_tracks (packed) | ≈ **6.1M** | **~17.4 GB** |
| sighting_events (~2.5/sighting) | ≈ **16.5M** | ~1.2 GB |
| aircraft (new) | ~200k/yr | ~20 MB |
| everything else | — | < 100 MB |

**Scenario B total ≈ 20 GB/year** (measured over 30 days and projected: **20.06**) →
**~60 GB over 3 years**, not the 36–42 GB the design estimate promised. Storage
sizing follows from that: such a site wants **128 GB or more, and realistically a
USB SSD or NVMe rather than an SD card** — a 64 GB card no longer holds three years,
and `maintenance.policy` refuses to `VACUUM` without free space of twice the database
size, so a 60 GB history on a 128 GB card can never be compacted (PERFORMANCE.md
§7.7). A 16–32 GB card is out of the question for this scenario; the install
documentation states this sizing honestly. Without the packed design, Scenario B's
track points alone would exceed 25 GB/year, which is why packing is the v1 design,
not a contingency (ADR-0005) — the overflow-page cost is a storage-layout defect on
top of a design that is otherwise doing exactly what it was chosen for.

Per-sighting cost does **not** depend on traffic density: Scenario A measured 3,064
bytes/sighting over three years and Scenario B 3,042 over 30 days, a twelvefold
difference in density and a 0.7% difference in cost. Any receiver's multi-year size
can therefore be projected from its sightings/day alone.

**The lever, if this ever needs one, is the inline payload limit — not retention.**
Giving `sighting_tracks` a rowid, or raising `page_size` (measured: 16384 brings the
same three-year history to 3.09 GB, 1.03 GB/year), moves the limit past the retained-
point distribution. ADR-0014 defers both, with the migration cost of each and the
triggers that would reopen the question. A tiered track retention policy — which
would relax SPEC §65's retain-indefinitely rule and therefore needs its own ADR plus
explicit reconciliation with the spec — is explicitly **not** the lever to reach for
first: the overrun is slack in a storage parameter, not too much data. Simplification
epsilon remains the accuracy knob, benchmarked in slice 052, and is likewise not a
storage remedy.

---

## 10. Time & timezone rules

- Every stored instant is UTC epoch milliseconds (§ Conventions).
- `day`-keyed rollup tables use the **receiver-local calendar date** computed with the
  configured IANA timezone at write time — day boundaries are DST-correct (a 23- or
  25-hour local day rolls up as such; tested with DST fixtures in slice 031).
- **The zone is resolved per pass, never captured** (issue #205). A writer that read
  `settings.timezone` once at construction kept the `UTC` default for the life of a
  process on every fresh install, because the setup wizard writes the real zone a
  minute *after* the backend boots — while every read resolved the live value, so
  "today" asked for a day nothing had been written under. Both rollup writers
  (`AnalyticsService`, `ReceiverMetricsService`) now take a zone *probe* over live
  settings and evaluate it on each pass, so a timezone change applies without a
  restart and needs no entry in `_apply_live_settings`.
- **Changing the timezone re-keys what can be re-derived, and only that.** The
  analytics rollups (§6.5) are a pure function of `sightings`, so a zone change is
  repaired rather than migrated: `meta.analytics_rollup_zone` records the zone the
  rows were built under, and a boot (or a flush pass) that finds it stale drops the
  watermark, rebuilds the receiver's whole history from ground truth one day per
  transaction, and deletes the day rows that fall outside it. A migration could not
  do this — the correct day for a sighting depends on the configured zone and on the
  sightings themselves, and the fold that produces a row is Python, not SQL. Daily
  receiver summaries (§6.2) are re-derived for the days the raw tier still retains;
  older ones, and `range_by_bearing_daily` (§6.3) and `range_by_bearing_band_daily`
  (§6.3.1), keep the key they were written under, because their source rows no longer exist and a guessed shift would be
  worse than an honest one-day seam.
- "Today at a Glance" and analytics presets resolve their ranges in receiver-local
  time, then query UTC columns via computed boundaries.

---

## 11. Future-proofing

**Multi-receiver (explicit non-goal, must not be precluded — SPEC §12):** every
observation-derived table hangs off `aircraft`/`sightings` surrogate ids; receiver
identity lives only in configuration and `meta`. An honest assessment of the
migration: for `sightings`, `receiver_metrics_*`, `range_by_bearing_daily`, and the
daily rollups, adding a `receivers` table and `receiver_id` FK columns (defaulting to
receiver 1) is genuinely additive. But the **receiver-relative** data is broader than
that: the `aircraft` row's lifetime records (`closest_approach_nm`, `max_range_nm`,
first/last seen, sighting count, cumulative duration) are receiver-relative and would
move out of the global airframe row into a new `aircraft_receiver_stats` table, and
`type_stats`, `milestones`, `lifetime_stats`, `activity_events`, and `alert_matches`
are equally receiver-relative and would need the same treatment. Nothing here
*precludes* multi-receiver — surrogate keys and clearly named receiver-relative
columns make the restructuring mechanical — but for those tables it is a
restructuring migration, not a column add. That meets SPEC §12's bar (do not make it
impossible) without overclaiming.

**Historical playback (deferred feature, schema-ready — SPEC §19):** packed
`sighting_tracks` rows keep ordered per-point timestamps, position, altitude, speed,
track, and position source (decoded by the shipping pack/unpack layer);
`sighting_events` supplies callsign/squawk/emergency transitions on the same
timeline. Playback is therefore an API + UI feature over existing data.

**Adapter neutrality (SPEC §11):** nothing in this schema references readsb-specific
field names; ingest normalizes before anything is persisted.

---

## 12. Slice landing map

| Slice | Tables |
|---|---|
| 005 | `meta` (+ Alembic baseline) |
| 009 | `aircraft`, `sightings` |
| 052 | `sighting_track_checkpoints`, `sighting_tracks`, `sighting_events` (+ populates the reception-stat columns on `sightings`) |
| 021 | `metadata_sources`, `aircraft_metadata`, `aircraft_metadata_resolved`, `operators`, `operator_groups` (created empty; populated in 024) |
| 024 | `aircraft_classification` (+ populates `operators`/`operator_groups`) |
| 026 | `route_cache` |
| 027 | `airports` |
| 031 | `daily_stats`, `daily_type_stats`, `daily_operator_stats`, `type_stats` |
| 033 | `receiver_metrics_*`, `range_by_bearing_daily`, `lifetime_stats` |
| 035 | `activity_events`, `milestones` |
| 037 | `watchlists`, `watchlist_entries` |
| 038 | `alert_rules`, `alert_matches` |
| 070 | `route_cache` gains `confirmations` / `first_fetched_ms` and the `restricted` status (rev 0014, a table rebuild) |
| 071 | `route_directory`, `route_directory_staging`; `route_cache` gains `source`; `sightings.route_source` admits `vrs` (rev 0015 — a plain `ALTER TABLE` for the cache column, a **rebuild of `sightings`** for the widened `CHECK`, which SQLite cannot alter in place) |
| 075 | `aircraft_metadata_resolved_staging`, `aircraft_classification_staging` (rev 0016 — two scratch tables, no data movement, so resolution can be built before the promotion transaction rather than inside it) |
| 077 | `feeder_episodes`, `feeder_samples` (rev 0017 — two new tables, no data movement; §6.6) |
| 083 | `ix_amr_registration_nocase`, `ix_amr_operator_nocase`, `ix_sightings_callsign`, `ix_sightings_callsign_first` (rev 0018 — four indexes for the list pages' `q` search, no data movement) |
| 086 | `aircraft` gains `emitter_category` (rev 0019 — one nullable `TEXT` column by plain `ADD COLUMN`, no rebuild, no data movement; the downgrade drops it the same way) |
| 087 | `range_by_bearing_band_daily` (rev 0020 — one new `WITHOUT ROWID` table, no backfill and no data movement; history starts on upgrade; §6.3.1) |
| 126 | no table: rev 0021 is a data migration deleting the false rarity `alert_matches` of issue #360 with their activity and sighting events, recomputing `sightings.max_alert_severity` and marking the rollups for rebuild (§4.3.1) |
| 135 | `alert_rules`, `watchlists` become `AUTOINCREMENT` so ids are never reused (rev 0022 — a **rebuild of both tables** with foreign keys suspended and checked, resumable, `sqlite_sequence` raised over ids still referenced; §4.2) |
| 145 | `alert_matches` becomes `AUTOINCREMENT` so match ids are never reused (rev 0023 — a **rebuild of the table** with foreign keys suspended and checked, its three indexes recreated after the rename, resumable, `sqlite_sequence` raised to the largest `match_id` an alert activity event names; §4.3) |
