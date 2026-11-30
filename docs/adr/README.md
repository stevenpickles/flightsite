# Architecture Decision Records

ADRs record consequential, hard-to-reverse decisions (SPEC §90): persistence changes,
ingestion architecture, container topology, public API strategy, major external
services, persistence semantics, security assumptions, substantial retention changes.
Trivial implementation details do not get ADRs.

## Conventions

- Files: `NNNN-kebab-case-title.md`, numbered sequentially, never renumbered or
  deleted. Superseded ADRs stay in place with status updated and a link forward.
- Format: Title, Status, Context, Decision, Consequences.
- Statuses: `Proposed`, `Accepted`, `Superseded by ADR-NNNN`, `Rejected`.
- New ADRs are added in the slice that makes the decision (e.g., basemap provider
  choice in slice 013, airspace data source in slice 028).

## Index

| ADR | Title | Status |
|---|---|---|
| [0001](0001-sqlite-sole-persistence-store.md) | SQLite as the sole persistence store | Accepted |
| [0002](0002-two-container-compose-topology.md) | Two-container Compose topology with host bind mount | Accepted |
| [0003](0003-decoder-adapter-abstraction.md) | Decoder adapter abstraction; polling ReadsbJsonAdapter first | Accepted |
| [0004](0004-aircraft-sighting-flightcontext-model.md) | Aircraft / Sighting / Flight Context identity model | Accepted |
| [0005](0005-track-checkpointing-and-simplification.md) | Track checkpointing, simplification, and packed storage at sighting close | Accepted |
| [0006](0006-provider-architecture.md) | Internal provider architecture, no plugin ecosystem | Accepted |
| [0007](0007-api-surface-split.md) | Split API surface: read-only /api/v1 vs internal mutations | Accepted |
| [0008](0008-asyncio-write-behind-persistence.md) | Single-process asyncio backend with write-behind persistence | Accepted |
| [0009](0009-receiver-metric-retention.md) | Receiver metric retention and downsampling | Accepted |
| [0010](0010-no-auth-trusted-lan.md) | No built-in authentication in v1 (trusted LAN) | Accepted |
| [0011](0011-default-basemap-provider.md) | Default basemap provider (OpenFreeMap, no user-supplied key) | Accepted |
| [0012](0012-airspace-data-source.md) | Airspace overlay data source (user-supplied GeoJSON, no shipped default) | Accepted |
| [0013](0013-opensky-metadata-source.md) | OpenSky aircraft database as an opt-in, default-off metadata source | Accepted |
| [0014](0014-track-storage-cost.md) | Accept the measured `sighting_tracks` storage cost for v1 | Accepted |
| [0015](0015-app-shell-live-socket.md) | The app shell owns the live WebSocket | Accepted |
| [0016](0016-offline-route-directory.md) | An offline route directory as the primary origin/destination source | Accepted |
| [0017](0017-feeder-status-sources.md) | Feeder status sources and the opt-in Docker socket | Accepted (amended 2026-11-28, slice 107) |
| [0018](0018-host-sdr-watchdog.md) | Ultrafeeder hot-plug and an optional host-side SDR watchdog | Accepted (amended 2026-11-28, slice 107) |
| [0019](0019-alert-webhook.md) | One optional out-of-browser channel — a generic alert webhook | Accepted |
| [0020](0020-read-statement-budget.md) | Read-statement budget for list queries | Accepted |
| [0021](0021-scheduled-metadata-updates.md) | Scheduled metadata updates | Accepted (rule 2 pending owner confirmation) |
