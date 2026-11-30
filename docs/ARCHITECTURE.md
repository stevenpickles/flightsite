# FlightSite Architecture

This document describes the v1 system architecture. It is governed by
[`planning/SPEC.md`](../planning/SPEC.md); consequential decisions are recorded in
[`docs/adr/`](adr/README.md). The canonical execution plan is
[`planning/roadmap.yaml`](../planning/roadmap.yaml).

## 1. System Context

FlightSite consumes an existing ADS-B decoder (readsb or dump1090-fa) over HTTP/JSON.
It does not decode RF itself ([ADR-0003](adr/0003-decoder-adapter-abstraction.md)).

```mermaid
flowchart LR
    subgraph LAN["Trusted LAN"]
        DEC["readsb / dump1090-fa\n(aircraft.json, stats.json)"]
        FEED["Feeder status pages\n(piaware, fr24feed, ultrafeeder)"]
        subgraph HOST["Docker host (Pi 4 or Linux)"]
            FE["flightsite-frontend\nnginx + React static app"]
            BE["flightsite-backend\nFastAPI + SQLite"]
            DATA[("/opt/flightsite/data\nbind mount")]
            SOCK[("Docker socket\n(opt-in)")]
        end
        BROWSER["User's browser"]
    end
    subgraph NET["Internet (all optional)"]
        MIC["Mictronics / tar1090 DB"]
        FAA["FAA registry"]
        ADB["AeroDataBox API"]
        TILES["Basemap tile providers"]
    end

    DEC -- "HTTP polling ~1 Hz" --> BE
    BROWSER -- "HTTP + WebSocket" --> FE
    FE -- "proxy /api" --> BE
    BE --- DATA
    BE -. "feeder status polls (LAN)" .-> FEED
    BE -. "container logs/health (opt-in)" .-> SOCK
    BE -. "metadata update (manual / every 30 d)" .-> MIC
    BE -. "metadata update (manual / every 30 d)" .-> FAA
    BE -. "route enrichment (API key)" .-> ADB
    BROWSER -. "map tiles" .-> TILES
```

Everything in the `NET` group is optional: the core product (live map, sightings,
history, analytics, alerts) works with no internet access. Only basemap imagery and
enrichment degrade.

Feeder monitoring (slice 077, [ADR-0017](adr/0017-feeder-status-sources.md)) adds **no
internet destination**: it polls status documents the owner's feeders publish on the
LAN and, only when `feeders.docker_socket` is set, reads container logs and health
through the local Docker socket. The per-network stats pages are opened by the user's
browser through a redirect; the backend never fetches them.

## 2. Deployment Topology

Two containers, orchestrated by Docker Compose
([ADR-0002](adr/0002-two-container-compose-topology.md)):

| Container | Contents | Role |
|---|---|---|
| `flightsite-frontend` | nginx serving the built React app | Static assets; reverse-proxies `/api` (including WebSocket upgrade) to the backend |
| `flightsite-backend` | FastAPI application (uvicorn) | Ingestion, live state, persistence, alerts, analytics, APIs |

There is no database container: SQLite runs in-process in the backend
([ADR-0001](adr/0001-sqlite-sole-persistence-store.md)).

### 2.1 Data directory contract

All persistent state lives under a single host bind mount, default
`/opt/flightsite/data`:

```text
/opt/flightsite/data/
  config.yaml        # canonical non-secret configuration
  secrets.yaml       # optional secrets (AeroDataBox key), env vars may override
  flightsite.sqlite3 # application database (+ -wal/-shm)
  logs/              # rotating structured logs
  backups/           # default backup output location
```

No anonymous Docker volumes hold important state. Moving this directory plus the
compose file to another compatible host moves the installation (SPEC §116).
`FLIGHTSITE_DATA_DIR` overrides the location (used by tests and non-container runs).

Images are published to GHCR for `linux/arm64` and `linux/amd64`.

## 3. Backend Architecture

### 3.1 Processing pipeline

The backend is a single asyncio process ([ADR-0008](adr/0008-asyncio-write-behind-persistence.md)).
The live path is memory-only; the database sits behind a write-behind worker so
ingestion never blocks on disk.

```mermaid
flowchart LR
    ADP["DecoderAdapter\n(Readsb / Demo / Replay)"] -->|"normalized\nAircraftStateUpdate batch"| LIVE["Live state store\n(in-memory registry)"]
    LIVE -->|"domain events\n(appeared / updated / stale / removed)"| BUS["Event stream\n(bounded queues)"]
    BUS --> SIGHT["Sighting engine"]
    BUS --> ALERT["Alert evaluation"]
    BUS --> ACT["Activity / milestones"]
    SIGHT --> PW["Persistence worker\n(single writer)"]
    ACT --> PW
    ALERT --> PW
    RM["Receiver metrics\n(stats poller + FlightSite metrics)"] --> PW
    PW --> DB[("SQLite (WAL)")]
    LIVE --> WS["WebSocket broadcaster\n(snapshot + 1 Hz deltas)"]
    LIVE --> REST["REST /api/v1"]
    DB --> REST
    ENR["Enrichment worker\n(AeroDataBox, cached)"] -.->|"flight-context updates"| SIGHT
```

Rules the pipeline enforces:

- **Ingestion is authoritative for "now".** The live store answers all live queries
  from memory; no live request or decoder poll ever waits on SQLite.
- **Single-writer SQLite.** Exactly one writer session (the persistence worker) issues
  writes, batched into short transactions. Readers use separate connections; WAL keeps
  readers unblocked.
- **Everything else is a consumer.** Alerts, activity/milestones, receiver metrics,
  and enrichment consume events or read live state. A slow consumer can lag or drop to
  a resync; it cannot stall the adapter loop.
- **Metadata joins and rarity checks hit a cache, not the database.** The metadata &
  rarity cache (§ 3.3) is what preserves the no-SQLite-on-the-live-path invariant for
  metadata-enriched live payloads and per-update rule/rarity evaluation.

### 3.2 Module map

Package `flightsite` (backend/src/flightsite/), matching roadmap `expected_artifacts`:

| Module | Responsibility | Slice |
|---|---|---|
| `config/` | Settings model, config.yaml/secrets.yaml/env layering, write-back | 004 |
| `db/` | Engine, session discipline, Alembic wiring, integrity checks, meta/T0 | 005 |
| `ingest/` | `DecoderAdapter` protocol, `ReadsbJsonAdapter`, health state machine, connection test | 007 |
| `live/` | Live registry, lifecycle timing, derived fields, provenance, event stream | 008 |
| `sightings/` | Aircraft/sighting persistence core, write-behind worker, lifecycle, lifetime records, T0 | 009 |
| `sightings/tracks.py` | Track checkpointing, DP simplification, packed closed-track storage, reception stats, sighting events | 052 |
| `sightings/recovery.py` | Unclean-shutdown recovery of open sightings from checkpoints | 053 |
| `api/` | REST routers, WebSocket broadcaster, OpenAPI exposure | 010+ |
| `demo/` | Deterministic `DemoAdapter` scenarios | 011 |
| `devtools/` | Capture/replay CLI and `ReplayAdapter` | 012 |
| `metadata/` | Normalized metadata schema, `MetadataProvider`, import pipeline, precedence (`sources/mictronics.py`, `sources/faa.py`, and the opt-in `sources/opensky.py`) | 021–023, 059 |
| `classification/` | Military/gov/police + mission classification, operator normalization | 024 |
| `enrichment/` | `RouteEnrichmentProvider`, AeroDataBox client, cache, limits | 026 |
| `airports/` | Airport dataset, nearest-airport, arrival/departure inference | 027 |
| `analytics/` | Daily rollups, aggregation queries, presets | 031 |
| `receiver_metrics/` | Decoder stats ingestion, downsampling, pruning, lifetime aggregates | 033 |
| `activity/` | Activity events, milestone engine | 035 |
| `watchlists/` | Watchlist storage and live matching | 037 |
| `alerts/` | Rule model, evaluation, dedup, templates, emergency squawks | 038 |
| `diagnostics/` | Health aggregation, error ring buffers, counters | 042 |
| `backup/` | Backup/restore CLI, manifests, validation | 043 |
| `maintenance/` | Integrity checks, pruning execution, optimize/VACUUM policy | 044 |
| `feeders/` | Feeder status: one vendor module per kind (`readsb`, `piaware`, `fr24`, `ultrafeeder`, `opensky`), the opt-in Docker Engine client (`docker.py`, httpx over the unix socket), the poll service with its per-feeder state machine, episodes and samples | 077 |

### 3.3 Concurrency model

Asyncio tasks in one process:

- **Adapter loop** — polls the decoder at the configured interval, normalizes,
  applies the batch to the live store. Budget: apply-500-aircraft-batch well under one
  polling interval.
- **Lifecycle timer** — drives stale (15 s), live-removal (60 s), and sighting-close
  (10 min) transitions from a monotonic clock (configurable values). The silence those
  thresholds measure runs from the decoder's own report of when it last heard the
  aircraft, not from the last poll that listed it: both supported decoders keep a dead
  aircraft in their output for minutes, so an entry appearing in a poll is not an
  observation.
- **Persistence worker** — drains bounded queues of domain events into batched
  transactions. Backpressure policy: queues are bounded; on overflow, coalescible
  items (track points) are thinned first and a counter + diagnostic records the
  shedding. Losing a checkpoint batch is acceptable; blocking ingestion is not.
- **WebSocket broadcaster** — per-client outbound queues. A slow consumer's queue
  overflow triggers drop-and-resync (fresh snapshot), never global stalls.
- **Enrichment worker** — rate-limited, cached, circuit-broken; failures degrade to
  `Unknown`.
- **Metadata & rarity cache** — an in-memory map resolving metadata/classification
  for the live aircraft set, plus resident rarity counters (per-live-aircraft sighting
  counts and the full type-count table). Populated asynchronously on aircraft-appear
  events (off the hot path), incremented in memory as sightings open, and invalidated
  + repopulated when a metadata import completes. Between imports one type's count is
  re-read on the cache's own task when a newly persisted airframe of it is not yet
  counted (slice 128; [DATA_MODEL.md](DATA_MODEL.md) §6.5). Memory bound: live set
  (≤ ~1,000 aircraft × ~1 KB) plus a few thousand type-stat rows — well inside the
  <1 GB budget. This cache is what preserves the "no live request or decoder poll
  ever waits on SQLite" invariant for metadata joins and rule/rarity evaluation;
  slices 021 (build), 024 (classification fields), and 038 (rarity conditions)
  implement and consume it.
- **Stats poller / maintenance scheduler** — low-frequency background tasks.
- **Feeder poller** (slice 077) — one low-frequency task, started only while at least
  one feeder entry is configured. Each tick probes every entry concurrently (bounded
  timeouts, LAN only), advances a per-feeder state machine with a two-poll debounce
  before `down`, hands transitions to the activity service's pending queue, and flushes
  a sample buffer every 60 s on its own short writer transaction; a 300 s maintenance
  step prunes samples older than 14 days and episodes older than 90. A failed probe is a
  counted poll failure, never a failed tick. Config saves hot-apply the feeder set.

Blocking or CPU-heavy work (imports, simplification of long tracks, backups) runs via
`asyncio.to_thread` or subprocess so the event loop stays responsive.

### 3.4 Persistence

SQLite (WAL, `synchronous=NORMAL`, `busy_timeout`, `foreign_keys=ON`) via
SQLAlchemy 2.x async (aiosqlite) with Alembic migrations applied at startup. Details
and rationale: [ADR-0001](adr/0001-sqlite-sole-persistence-store.md); schema in
[`docs/DATA_MODEL.md`](DATA_MODEL.md).

Track storage ([ADR-0005](adr/0005-track-checkpointing-and-simplification.md)):
points are checkpointed in row-per-point batches while a sighting is active (bounding
power-loss data loss); on close the path is Douglas-Peucker-simplified and stored as
one **packed row per sighting** — a compact encoding of ordered timestamped points —
and the checkpoint rows are deleted. Sufficient for future playback without
implementing it, and it keeps multi-year track storage inside the Pi 4 budget
(slice 052).

Metadata import (slice 021, reshaped in 075): a source's snapshot is staged in short
writer transactions, then **resolution and classification are computed before the
promotion transaction, not inside it**. The post-swap claim view — every other source's
live rows plus this source's staged ones — is paged through read sessions, resolved and
classified in a worker thread, and written to two scratch tables in one short writer
transaction per page. The promotion itself is then a handful of set-based statements:
swap the source's rows, replace the resolved, classification and curated operator tables
from their scratch tables, record the status. It is still one transaction, so a failure
anywhere leaves the previous dataset intact (SPEC §27); it is simply no longer a
transaction that holds the single writer while a million airframes are resolved in
Python — which is what starved the persistence worker and the alert engine of the writer
lock until their bounded queues overflowed (issue #185).

Rollup maintenance (slices 031/033, repaired in 076): the day-keyed rollups
(`docs/DATA_MODEL.md` §6.2/§6.5) are receiver-local, and both writers resolve the
receiver's timezone through a **probe over live settings on each pass** rather than
capturing it at construction — the setup wizard writes the timezone after the backend
has booted, so a captured zone keyed every row in `UTC` while every read resolved the
real one (issue #205). A zone that has changed since the rows were written is
**repaired, not migrated**: the analytics rollups are a pure function of `sightings`,
so the backfill drops its watermark and rebuilds the receiver's whole history one day
per transaction, releasing the writer lock between days for the same reason the
metadata import was reshaped in 075. What has no source table left — daily receiver
summaries older than the raw window, and range-by-bearing — keeps its original key and
says so.

Unclean shutdown: WAL recovery + startup `quick_check` + repair/closure of sightings
left open, with diagnostics (slices 005/053/044).

### 3.5 Provider interfaces

Internal seams only — no plugin ecosystem
([ADR-0006](adr/0006-provider-architecture.md)):

```python
class DecoderAdapter(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def updates(self) -> AsyncIterator[Sequence[AircraftStateUpdate]]: ...
    def health(self) -> AdapterHealth: ...

class MetadataProvider(Protocol):
    async def download(self, workdir: Path) -> SourceArtifact: ...
    def validate(self, artifact: SourceArtifact) -> ValidationReport: ...
    def transform(self, artifact: SourceArtifact) -> Iterator[NormalizedAircraftRecord]: ...

class RouteEnrichmentProvider(Protocol):
    async def lookup(self, ctx: FlightContextQuery) -> RouteInfo | None: ...

class FeederProbe(Protocol):  # slice 077, flightsite.feeders.protocol
    async def probe(self) -> ProbeResult: ...
```

Implementations in v1: `ReadsbJsonAdapter`, `DemoAdapter`, `ReplayAdapter`;
`MictronicsProvider`, `FaaRegistryProvider`; `AeroDataBoxProvider`; one `FeederProbe`
per feeder kind, plus scripted demo probes ([ADR-0017](adr/0017-feeder-status-sources.md)).
Reserved seams
(documented here and in ADR-0006 only — no code protocols are declared until a first
consumer exists): ownership providers, photo providers, notification providers,
further decoder adapters (Beast/SBS/remote).

## 4. API Surface

Split surface ([ADR-0007](adr/0007-api-surface-split.md)):

- **`/api/v1`** — documented, supported, **read-only** REST + WebSocket
  (`/api/v1/ws/live`). This is the external contract (SPEC §74).
- **`/api/internal`** — mutations the frontend needs (config, rules, watchlists,
  metadata update, reset). Undocumented, unversioned, may change any release.

Full endpoint catalog: [`docs/API.md`](API.md). No authentication in v1; trusted-LAN
assumption ([ADR-0010](adr/0010-no-auth-trusted-lan.md), `docs/SECURITY.md`).

## 5. Frontend Architecture

Vite + React 19 + TypeScript (strict), Tailwind CSS + shadcn/ui + Lucide, feature-folder
layout under `frontend/src/features/` (map, aircraft-detail, filters, setup, settings,
analytics, receiver, activity, live, interesting, alerts, watchlists, health, …).

State model:

- **Live data**: a WebSocket client (reconnect + backoff, snapshot-then-delta) feeds a
  Zustand live store. The connection is opened once by the **app shell**, not by the
  map, so it spans every route and a tab parked on Analytics still receives alert
  notifications and live activity events (SPEC §48,
  [ADR-0015](adr/0015-app-shell-live-socket.md)); the setup wizard renders outside
  the shell and opens none. Socket-owned state (the live picture, the activity tail)
  is dropped when the *connection* is lost; map-owned state (selection, track,
  label-density latch) is dropped when the map unmounts. Map layers and live panels
  subscribe to the store. Position
  interpolation happens client-side, between successive position *fixes* rather
  than between 1 Hz frames: frames arrive every second, but a distant aircraft
  decodes a new position only every 2-10 s, and the store dates the two
  separately so dead reckoning is anchored to the fix.
- **Request/response data** (history, analytics, settings): TanStack Query against
  REST, with normal caching/invalidation.
- **UI state** (selection, filters, theme, panel layout): Zustand + URL params where
  shareable; theme persisted to localStorage (dark default).

Map: MapLibre GL JS behind a basemap registry (multiple styles, dark aviation default,
attribution per style; provider choice ADR'd in slice 013). Aircraft, labels, range
rings, and overlays are distinct layers; tile failure leaves a usable dark canvas.
Charts: ECharts with shared dark/light theming (time series + polar
range-by-bearing).

Phone layout (roadmap slice 084): below the `md` breakpoint `LiveMapPage` swaps its
floating cards for `features/map/phone/PhoneMapControls` — one bottom dock (status
stack, at most one sheet, toolbar) whose cards render with `placement="docked"`, the
open card held in `usePhoneMapStore`. Desktop rendering is untouched.

**Service worker and installability** (roadmap slice 084, `frontend/src/sw/`). A
hand-written worker, built to `dist/sw.js` by `vite-plugins/serviceWorker.ts` after
the main build, which injects the precache list and a version hash derived from the
shell's bytes. Scope and rules:

- **Precached:** only the built app shell — `index.html`, the content-hashed files
  under `/assets/` (JS, CSS, fonts, images), `/icons/`, the manifest and the favicon.
  One cache per build (`flightsite-shell-<version>`); older ones are deleted when a
  new worker activates.
- **Never intercepted** (`src/sw/routing.ts`, an allowlist, unit-tested): anything
  under `/api/` or `/ws/` — REST, the live WebSocket, and navigations into them —
  every cross-origin request (basemap tiles, glyphs, sprites, external links), every
  non-GET request, and any same-origin path the build did not list (such as the
  un-hashed MapLibre worker script). For these the worker does not call
  `respondWith`, so the browser handles them as if no worker existed. Live data is
  therefore never served from a cache, before or after a reinstall.
- **Navigations:** network-first; the precached `index.html` only when the network
  fails. **Shell files:** cache-first (their names are content hashes).
- **Updates:** a new build's worker installs and waits; it activates only when the user
  clicks Reload on the update prompt (`SKIP_WAITING` message), and the page reloads on
  `controllerchange`. Registration (`lib/pwa/registerServiceWorker.ts`) runs only in
  production builds in a secure context, never under `npm run dev` or vitest, and a
  failure is caught — the app runs exactly as before without a worker.
- **Serving:** nginx sends `sw.js` and `manifest.webmanifest` with
  `Cache-Control: no-cache` so a deploy is seen on the browser's next update check;
  `/assets/` keep their immutable caching.

The frontend holds no domain logic that the backend also implements (classification,
rarity, alert matching, analytics all come computed from the API); it only formats,
filters the live set, and renders.

## 6. Performance Architecture

Envelope (SPEC §5): Pi 4, ~500 concurrent aircraft, ~1 Hz updates, years of history,
backend comfortably under 1 GB RSS.

Budgets and where they are enforced:

| Budget | Mechanism | Enforced |
|---|---|---|
| Batch apply (500 aircraft) ≪ polling interval | dict-based registry, no per-update allocic churn, no awaits into DB | slice 008 sanity test; hard gate in 049 |
| Ingestion never blocks on DB | write-behind worker, bounded queues, shedding policy, metadata & rarity cache | design (ADR-0008); backpressure test in 009; cache instrumentation test in 021; gate in 049 |
| WS fan-out at 1 Hz to multiple clients | batched deltas, per-client queues, drop-and-resync | slice 010 tests; measured in 049 |
| Memory < 1 GB | bounded live tracks in memory, streamed imports, capped caches | trend + hard gate in 049 |
| Analytics on multi-year DB responsive | incremental daily rollups (no raw scans), indexes per DATA_MODEL | slice 031 budgets; qualified in 050 |
| Metric storage bounded | 14-day high-res window → hourly/daily downsampling + pruning (ADR-0009) | slices 033/044; qualified in 050 |

Perf regression harness and Pi 4 qualification: slices 049/050, `docs/PERFORMANCE.md`.

## 7. Failure & Degradation Model

| Failure | Behavior |
|---|---|
| Decoder unreachable | Health → degraded/down; automatic reconnect with backoff; live aircraft age out normally; receiver-offline/restored activity events; UI shows state clearly |
| Internet down | Core fully functional. Metadata update and enrichment fail with per-source status; cached enrichment persists; `Unknown` displayed, never fabricated |
| Tile provider down | Map degrades to dark canvas + rings + aircraft; core interactions intact |
| AeroDataBox errors/limits | Circuit breaker + cache; enrichment silently absent, counted in diagnostics |
| Power loss / kill -9 | WAL recovery; startup integrity check; open sightings repaired/closed with bounded track loss (last checkpoint); diagnostics on anomalies |
| Slow WS client | Drop-and-resync for that client only |
| DB slow/contended | Live path unaffected (memory); persistence queue depth surfaces in diagnostics; shedding before stalling |
| Malformed decoder output | Adapter-level hardening; bad records dropped and counted; ingestion never crashes |
| Feeder unreachable / document changes shape | Counted poll failure (`feeder_poll_failures`, `feeders` error category); `down` after a two-poll debounce with an episode row and a `feeder_offline` event; overall health `degraded`, never `down`. Without the Docker socket, socket-only signals read `unknown`, never `down` |

## 8. Future-Proofing (Designed For, Not Built)

- **Multi-receiver**: single-receiver v1, but persistent entities avoid baking
  "the one receiver" into keys where it would be crippling; receiver identity lives in
  config/meta so a future `receiver_id` column migration is tractable (SPEC §12).
- **Historical playback**: closed sightings keep ordered timestamped simplified
  points in a packed per-sighting encoding (ADR-0005) — enough to animate later.
- **More decoders / providers / notification channels**: adapter and provider seams
  (§3.5) are the extension points; nothing outside them knows source specifics.
- **Auth**: all mutations already segregated under `/api/internal`, giving a future
  auth layer a clean perimeter (ADR-0010).
