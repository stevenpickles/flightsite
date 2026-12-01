# FlightSite — Product Definition

> Derived from the governing specification, [`planning/SPEC.md`](../planning/SPEC.md).
> Section references (§) point to that document. The canonical execution plan is
> [`planning/roadmap.yaml`](../planning/roadmap.yaml).

## 1. Vision

FlightSite is an open-source, self-hosted ADS-B observability, visualization,
analytics, history, and interesting-aircraft notification platform for homelab users
(§4). It is a **personal aircraft observatory for the user's own ADS-B receiver** — not
another global flight-tracking network.

The core question FlightSite answers:

> **What is my receiver seeing, what has it seen historically, how unusual is what I am
> seeing now, and is anything particularly interesting happening?**

FlightSite should feel like a live radar application with analytics, not an analytics
dashboard that happens to contain a map (§10).

## 2. Target User & Deployment

- Homelab operator running their own ADS-B receiver with `readsb` or `dump1090-fa`
  (§11). FlightSite does not decode RF itself in v1.
- Minimum supported hardware: **Raspberry Pi 4** on Raspberry Pi OS 64-bit; also runs
  on any Linux Docker host. Images published for `linux/arm64` and `linux/amd64` (§5).
- Deployed via Docker Compose as two containers (frontend, backend) with all
  persistent state in a host bind mount at `/opt/flightsite/data` (§6). No separate
  database container; SQLite is the only store (§7, §69).
- One receiver per deployment in v1 (§12); receiver location is manually configured
  and anchors all receiver-relative measurements (§13).
- Trusted-LAN deployment; no built-in authentication in v1. Direct public-internet
  exposure is not supported securely by default (§75).
- Load envelope: ~500 simultaneously visible aircraft at ~1 Hz decoder updates,
  several years of history, backend memory comfortably below 1 GB (§5).

## 3. Product Pillars

1. **Live Map** — the primary experience: polished, map-centric live radar (§10, §32–§37).
2. **Aircraft identity & metadata** — rich identification from offline metadata (Mictronics/tar1090, optional FAA), classification, operator normalization, optional online route enrichment (§23–§28, §38–§39).
3. **History** — long-term sightings, simplified tracks, lifetime aircraft records, retained indefinitely (§17–§19, §51–§53, §65).
4. **Analytics** — aircraft and traffic analytics over configurable time windows since T0 (§58–§59).
5. **Receiver analytics** — first-class receiver performance visibility: scorecard, charts, range-by-bearing, lifetime statistics (§60–§64).
6. **Interesting-aircraft detection** — watchlists, a visual rule engine, receiver-relative rarity, emergency squawks, severity levels, browser notifications (§42–§49).
7. **Records & activity** — milestones, receiver records, and a chronological activity feed answering "what happened while I wasn't watching?" (§54–§55).
8. **Health & operations** — diagnostics without SSH, backup/restore, maintenance, unclean-shutdown tolerance (§67–§73).

## 4. v1 Feature Inventory

### 4.1 First-Run Setup (§31)

A short wizard collecting: receiver site name, latitude, longitude, decoder JSON
endpoint with live connection test, polling interval, units, timezone, browser
notification preference, optional aircraft metadata setup, optional AeroDataBox API
key, and initial interesting-aircraft alert template selections. Lands directly on the
Live Map when complete.

### 4.2 Live Map (§10, §18, §20–§21, §32–§37, §47, §49, §59)

- MapLibre-based map with abstracted tile provider, multiple selectable basemaps, dark
  aviation-style default, opportunistic caching of recently used tiles; core function
  survives tile outage (§32).
- Aviation overlays: airports, airspace boundaries, receiver range rings (§33).
- Map display controls (roadmap slice 085): the Layers card toggles airports,
  airspace, range rings, the receiver marker, aircraft labels and aircraft
  trails, and picks the label content — **Full** (identity, operator,
  altitude), **Compact** (identity only) or **Altitude only** (identity and
  altitude). Every choice is remembered per browser and survives a reload
  and a basemap switch. A preset only ever trims what the zoom/density
  declutter would show; attention-worthy aircraft keep their priority, and
  turning labels off or picking a preset never hides the selected aircraft's
  full label. **Trails** (off by default) draw a short, faint wake behind every
  visible aircraft — the last 30 positions, at most 2 minutes old — while
  the selected aircraft keeps its full current-sighting track. The **measure
  tool** (ruler button or `M`) measures great-circle distance, in the
  receiver's units, and initial bearing, in degrees and as a compass point:
  click point A then point B (or start **From receiver**); a third click
  starts over, and Escape or the button again leaves it. While it is on,
  clicks never select aircraft. On desktop the Basemap card, the Layers card
  and the Filters button stack down the right edge without overlapping.
- Live aircraft with hierarchical silhouette icons (specific type → category →
  the aircraft's own ADS-B emitter category when metadata has no opinion, e.g. `A7`
  rotorcraft → generic), rotated to heading; extensible, license-documented icon set
  (§34). Twenty-one first-party silhouettes: Cessna-style high-wing single, Cirrus,
  low-wing single, light twin, twin turboprop, business jet, narrowbody, widebody twin,
  widebody three/four-engine, fighter, bomber, tanker, military transport, maritime
  patrol, helicopter, tiltrotor, tandem rotor, glider, UAV, plus the generic fallback
  and its on-the-ground form. The type level keys on the ICAO designator (`C172`,
  `SR22`, `B738`, `K35R`); the category level on the backend's `icon_category`; the
  emitter level on `A1`–`A7`, `B1`, `B4` and `B6`.
- Labels (callsign → tail fallback, operator, altitude, interesting indicator) with
  priority-based decluttering; no marker clustering (§35).
- Styling: neutral default, strong selection highlight, distinct attention styling for
  interesting/alerting aircraft, category styling for military (olive) and
  government/law-enforcement (blue) aircraft as a tint of the silhouette's body,
  stale-aircraft fading; neither severity nor classification is communicated by color
  alone — the shape is the primary cue and the classification is always also stated in
  text (detail panel, filters, label indicator) (§36).
- Live lifecycle defaults (configurable): 15 s → stale, 60 s → removed from live
  display, 10 min absent → sighting closed (§18).
- Position source clearly distinguished: direct ADS-B, MLAT-derived, Mode
  S/no-position, unknown/other (§21).
- Non-positioned aircraft list: aircraft without valid positions remain first-class —
  visible in a compact list with ICAO, callsign, altitude, squawk, signal; they
  participate in alerts, activity events, and historical sightings (§20). Selecting
  one whose current sighting has recorded a position draws it at that last known
  position, dimmed and labelled with its age, with the map brought to it.
- Filter drawer: altitude range, distance, category/type (including the ADS-B emitter
  category, from the categories in the live picture), exact operator, operator
  group, military/government/police classification, mission category,
  interesting-only, emergency-only (squawk or decoder emergency state), live-set
  callsign/tail/ICAO narrowing, hide non-positioned, hide ground traffic, staleness;
  plus quick filter chips (§37).
- Aircraft detail shows the emitter category in words, the autopilot-selected altitude
  beside the altitude, and the decoder's emergency state as a text badge; the
  decoder's emergency state (minimum fuel, no radio, lifeguard, …) alerts like an
  emergency squawk, once per sighting (§47, slice 086).
- Interesting-aircraft panel sorted by severity then distance, click-to-select (§49).
- Today at a Glance summary: unique aircraft, sightings, interesting count,
  military/government/police, max range, busiest hour, new aircraft, new
  milestones/records (§59).
- Activity feed access (§55).
- Sidebar navigation covers every routed page, including Activity, Health and
  Feeders (§10 amendment, roadmap slice 082); the primary sidebar itself
  collapses to icon-only width, a preference remembered per browser. A `?`
  shortcut sheet lists every keyboard shortcut, each with a visible control
  equivalent: `/` focuses the live search, `L`/`F` toggle the Layers card and
  filter drawer, `Esc` deselects, `H` recentres on the receiver, `[`/`]` step
  through interesting aircraft, `M` toggles the measure tool and `T` toggles
  trails (roadmap slice 085), `W` opens "What was that?" (roadmap slice 090),
  and `g` then a letter jumps to any section (§80, roadmap slice 082).
  Stepping through aircraft with `[`/`]` or the Interesting list moves the map only
  when the aircraft is off screen; on desktop, one hidden under the aircraft detail
  panel, the Interesting panel or an open filter drawer counts as off screen, and the
  move centres it in the area the detail panel leaves uncovered, or in the largest
  uncovered area when that centre is itself under another panel (roadmap slices 139
  and 151).
- **What was that?** (roadmap slice 090, issue #233): pick a moment — now by
  default, in the receiver's timezone — and a window of ±5, ±10 or ±30
  minutes, and get the aircraft that passed closest to the receiver, nearest
  first, with altitude, distance, bearing, the time of the closest fix and
  links to the sighting and the aircraft. Distances are to each aircraft's
  **closest stored position fix**, never an interpolated position, and the
  dialog says so. Opened from a button under the recentre control on the
  Live Map (at the top of the Activity sheet on phones), from the Activity
  page header, or with `W`. A single-moment lookup; animated playback stays
  out of scope (§79).
- Copy-link, `navigator.share` (where supported) and a QR code of the current
  URL, on the aircraft detail, sighting detail, and Live Map (selected
  aircraft) views — a copied or scanned link reopens the same view (roadmap
  slice 082).

### 4.3 Aircraft Detail (§22–§24, §41, §50)

Comprehensive detail for any selected aircraft: callsign, registration, ICAO, type,
model, manufacture year, age, operator, normalized operator group, owner,
classification, mission/use, altitude, speed, heading, distance, bearing, squawk,
signal strength, message count, last-seen age, position source, field provenance,
first/last seen, total sightings, cumulative visible time, closest approach, farthest
detection, lowest/highest altitude, route, origin, destination, nearest airport,
arrival/departure inference (clearly labeled as inferred, §41), current sighting
track, and external tracker links to FlightRadar24, FlightAware, and ADS-B Exchange
using the best available identifier (§24). Unknown values render as `Unknown` — never
fabricated. Field provenance is exposed with unobtrusive indicators/tooltips (§22).

### 4.4 Aircraft Page (§56)

Sortable table (no global search in v1): tail number, ICAO, type/model, operator,
classification, first seen, last seen, sighting count, closest approach, farthest
detection. Rows open aircraft detail.

### 4.5 Sightings Page (§51–§52, §57)

Chronological log: start, end, duration, tail/callsign, type, operator,
classification, closest approach, maximum range, lowest/highest altitude, position
count, alert/interesting status. Opening a sighting shows its detailed summary,
per-sighting reception statistics (§51), meaningful sighting events (§52), and the
simplified path. No animated playback in v1 (schema preserves enough for it later,
§19).

The page shows one time window, chosen with the Analytics presets — **Today** by
default, in the receiver's local day; Since T0 for an exact-aircraft link — and heads
it with a live summary: sightings, distinct aircraft, distinct types, and aircraft
never seen before the window. *Group by* lists the same window three ways (§57 as
amended 2026-10-05, slice 098): the log; one row per distinct aircraft (tail, type in
words, operator, sightings in the window, first and last seen); and one row per
distinct type (name over designator, distinct airframes, sightings, first ever and
last seen). Since T0 grouped by aircraft or by type is every discrete airframe or
type the receiver has ever heard. A type row opens the aircraft of that type; each
summary figure is a shortcut to the grouping that lists it; an aircraft, type or
sighting the receiver had never heard before the window carries a worded "New" /
"First sighting" badge.

Every column heading of all three lists sorts its list (slice 100) — the log's
Classification and Status, which describe a row rather than rank it, excepted. One
click sorts by the column, a second reverses it: words start A to Z, numbers and
times start largest and latest first. A column sorts by what it shows (the type
list's Type by the name, not the designator beneath it), unknowns sort last either
way, and the sort is kept in the URL. Each grouping has its own default — the log
newest first, the two lists busiest first — and returns to it when the grouping
changes.

### 4.6 Analytics Page (§58)

Time presets: Today, Last 7 Days, Last 30 Days, This Year, Since T0. Analytics: most
frequently seen aircraft; most frequently seen types/models; most common operators;
military/government/police activity; daily aircraft count; daily sighting count;
maximum detection distance; receiver activity over time; first-seen/last-seen
information; count of never-previously-seen aircraft; locally rare aircraft/type
information. No period-over-period comparison in v1.

The three "Top …" rankings are tables rather than charts (slice 095): Top aircraft
lists the tail (linked to the aircraft's history), the type in words with its
designator beneath, who flies it — the operator, else the registered owner labelled
as such, else the operator group — and the sighting count; Top types leads with the
long-form type name over its designator and gives distinct airframes and sightings;
Top operators the same for operator groups. Long names truncate with the full text
on hover rather than widening the card. The Locally rare card lists its rare aircraft
and rare types in the same two formats, side by side across the page's full width
(slice 097).

Over a single-day window (the Today preset) every day-granular time series —
military/government/police activity, aircraft & sighting counts, maximum detection
distance, receiver activity, never seen before — is drawn hour by hour across that
day rather than as one point or one bar, all five on the same hour axis (slices 097,
099): classified sightings stacked per hour, sightings started and aircraft heard per
hour as bars, the farthest detection and the message/position counts per hour as
lines, and the aircraft first ever heard in each hour as bars. Hours that have not
begun are empty, not zero. Every line shows its
point markers when it has few enough points for them to be legible, so a sparse
series is never an empty plot.

### 4.7 Receiver Page (§60–§64, §67)

- Scorecard: aircraft currently visible, positions/sec, messages/sec, max range
  today/ever, unique aircraft today/since T0, decoder uptime, FlightSite uptime,
  receiver health (§61).
- Charts: messages/sec and positions/sec over time, simultaneous aircraft, unique
  aircraft per day, maximum range over time, signal-strength distribution,
  maximum-range-by-bearing polar plot, daily message/position totals (§62).
- **Coverage by altitude** (slice 087, issue #230): a polar chart of the furthest
  aircraft heard in each 5° direction for one altitude band at a time — below
  10,000 ft, 10,000–25,000 ft, 25,000 ft and above (barometric) — over the last
  7/30/90 days or all time, with that band's **radio horizon** drawn as a ring: how far
  an aircraft at the band's lower edge (3,000 ft for the bottom band) could be heard
  over the curve of the Earth from an antenna of the configured height above ground
  (4/3-Earth model, d ≈ 1.23 × (√h_antenna + √h_aircraft) nm). Below the chart, the
  band's **likely obstructions**: runs of directions that reach under 60 % of the
  horizon, each as a plain sentence ("NE 40–60° reaches 58 % of the radio horizon
  above 25,000 ft — likely obstruction"). A direction is only judged once it has at
  least 30 samples (about 7.5 minutes of traffic) on at least 3 days in that band, so
  a quiet sky is never reported as a hill; a direction nothing was heard in is never
  a finding. Without an antenna height the chart still shows what was heard and asks
  for the height ("Set the antenna height in Settings to see the radio horizon");
  before any data it says it is still learning. The horizon assumes the site is at
  sea level — FlightSite does not store the ground elevation — which makes it a
  little generous for a high site; a future site-elevation setting would refine it.
  This is a Receiver-page chart, not a map layer (§33).
- Lifetime statistics since T0 (§63). Decoder-native statistics consumed when
  available; unsupported metrics gracefully hidden (§60).
- Metric retention: high-resolution window (14-day default, configurable 7–30 days)
  downsampled to hourly/daily; lifetime aggregates kept forever (§64).

### 4.8 Alerts (§42–§49)

- **Watchlists**: user-defined lists referencing ICAO hex, registration, aircraft
  type, operator, or category/tag; participate in alert matching (§42).
- **Rule engine**: visual rule builder; v1 conditions — classification, specific
  type/model, watchlist membership, locally rare aircraft, locally rare type,
  distance, altitude — combined with simple AND; no nested boolean trees (§43).
- **Richer conditions** (roadmap slice 089, issue #232), still plain AND: a set of
  squawk codes; callsign and registration patterns (`RCH*`, `N?23AB` — `*` any
  characters, `?` exactly one, case ignored); ground-speed (kt) and vertical-rate
  (ft/min, negative descending) windows; a set of ADS-B emitter categories (shown in
  words, "A7 · Rotorcraft"); and an area drawn on a mini-map inside the rule builder —
  the receiver's map with its range rings, click to add vertices, drag to move them,
  double-click or Enter to finish, with a "longitude, latitude" text box beside it as
  the keyboard-accessible way to enter or adjust the same shape. Areas are one simple
  shape of 3–64 vertices that does not cross the 180° meridian; an aircraft with no
  position is never inside one. Inputs stay in canonical units with a metric hint
  beside them (R4-13). Existing rules keep working unchanged.
- **Rarity** is receiver-relative, computed from FlightSite's own history since T0:
  never seen, seen fewer than N times, type seen fewer than N times (§44).
- **Templates** shipped in v1: military, government, police/law enforcement, emergency
  squawk, first-ever aircraft, locally rare aircraft/type, watchlist match; user
  chooses which to enable during setup — nothing silently enabled (§45).
- **Severity**: Info, Interesting, High, Critical; affects map emphasis, panel
  ordering, activity feed, and notifications (§46).
- **Emergency squawks** 7500/7600/7700 are always prominent events requiring no user
  rule (§47).
- **Browser notifications** (the only v1 channel): once per sighting per rule, with a
  higher-priority re-notification allowed; include callsign/tail, type,
  classification, altitude, distance, match reason; clicking focuses the tab,
  selects the aircraft and centres the map on it (or on its last known position);
  an alert for an aircraft with no position yet (Mode S only) **waits for its first
  position** before the notification is shown, so the click always has an aircraft
  to land on, and is never shown if its sighting ends without one — the alert is
  still recorded and listed as usual (§48 owner amendment, 2026-11-30; roadmap
  slice 133). A held notification lives in the open tab only, so a reload forgets
  it. This applies to every severity, critical (emergency squawk) alerts
  included (slice 134). Notifications work while FlightSite is open, including
  background and minimized tabs (§48). "Open" means any FlightSite tab, on any page — the live
  connection that carries alerts is owned by the app shell rather than by the Live
  Map ([ADR-0015](adr/0015-app-shell-live-socket.md)); permission is asked for once,
  from the setup wizard or Settings, and never on load (`docs/SECURITY.md` §5).
- **Receiver self-alerts** (roadmap slice 088, issue #231): the station telling the
  owner it is unhealthy, beside the alerts about aircraft. Three built-in, toggleable
  conditions — the message rate below a configurable share (default 40 %) of the same
  hour-of-week's usual rate for N minutes (default 15; silent until two weeks of that
  hour are recorded, so a quiet night hour is judged against other nights), the
  decoder disconnected longer than N minutes (default 5), and a monitored feeder going
  offline. Each episode is one activity event and one browser notification, and one
  "restored" pair on recovery — never a stream, however the condition flickers.
  Delivered through the same browser-only path as alert matches, at High severity;
  clicking opens Health. Thresholds and toggles live in Settings → Receiver
  self-alerts; the Health page lists what is active and since when.

### 4.9 Activity & Records (§16, §53–§55)

- Lifetime per-aircraft records: first/last seen, total sightings, cumulative
  observation duration, closest approach, farthest detection, lowest/highest altitude
  (§53).
- Milestones: first military aircraft, first of a new type, 1,000th unique aircraft,
  range records, busiest day, highest simultaneous count, longest sighting — fun and
  lightweight (§54).
- Chronological activity feed: interesting detections, alerts, first-evers, new types,
  records, emergency squawks, receiver offline/restored, metadata update results
  (§55); since slice 077 feeder offline/restored, and since slice 088 receiver
  self-alert raised/restored.
- All lifetime statistics anchor to **T0**, the timestamp of the first observation
  ever persisted; T0 is never silently reset (§16).

### 4.10 Settings (§14–§15, §19, §27, §29–§30, §64, §66, §73)

Settings edit the same canonical configuration model stored in
`/opt/flightsite/data/config.yaml`, with secrets kept separately and always masked
(§29–§30). Areas: receiver endpoint and location, units, timezone, display radius,
alert radius, sighting timing, retention policy, map configuration, enrichment
configuration (AeroDataBox key), browser notification settings, receiver self-alert
toggles and thresholds (slice 088). Additional actions:

- **Update Aircraft Metadata** — manual, per-source download/validate/import with
  independent status reporting and transactional safety (§27). The same import also
  runs automatically every `metadata.auto_update_days` (default 30) for each source
  imported at least once; the card shows when the next one is due and edits the interval (§27 owner
  amendment, ADR-0021).
- **Reset FlightSite Data** and **Clear Metadata Cache** — explicit confirmation
  required; backup strongly suggested first (§73).

### 4.11 Health & Diagnostics (§67–§68)

A health area showing decoder connection state, last successful aircraft update,
database health/size/row counts, free disk space, backend uptime, versions, metadata
database age, notification permission status, and recent
ingestion/database/enrichment/WebSocket errors. Since slice 088 an **Active
self-alerts** card leads the page: each receiver self-alert currently raised, with the
moment its condition began, and a note while the message-rate baseline is still
learning. The user should never need SSH to
determine whether FlightSite is healthy. Structured logging, rotating logs,
health/readiness endpoints, and internal counters are provided; Prometheus/Grafana are
not required (§68).

### 4.12 Backup & Restore (§72, §115–§116)

First-class documented backup and restore commands with SQLite-safe behavior,
version-aware manifests (version, schema revision, creation time, checksums, metadata
source versions), checksum and schema-compatibility validation on restore, and
deliberate confirmation for destructive operations. An installation is portable by
moving the data directory plus deployment configuration (§116). Upgrades are
`docker compose pull && docker compose up -d` with automatic safe migrations (§115).

### 4.13 Demo Mode & Developer Tooling (§76–§77)

- **Demo mode**: deterministic simulated traffic exercising commercial, military,
  government, police, non-positioned Mode S, MLAT, emergency squawks, rare and
  first-ever aircraft, stale/disappearing aircraft, tracks, alerts, and analytics —
  full development without ADS-B hardware (§76).
- **Capture/replay**: developer-only tool capturing normalized decoder snapshots into
  compact fixtures for deterministic replay and regression tests (§77). Not a user
  playback feature.

### 4.14 External Read-Only API (§74)

The supported, documented external API is read-only in v1: current aircraft,
interesting aircraft, aircraft history, sightings, analytics, receiver statistics,
activity, health — via REST and WebSocket. Mutation endpoints used internally by the
frontend are not part of the supported external contract.

### 4.15 Feeders (§10, §67, §79 amendments; slices 077, 082)

One page, `/receiver/feeders` — a sub-route of Receiver, not an eighth SPEC §10
primary section, but reached directly from the sidebar since roadmap slice 082 as
well as from the Receiver page and Health. It shows every network the
receiver feeds (FlightAware, FlightRadar24, ADS-B Exchange, OpenSky, AeroDataBox and
similar), each as a card with its status (up / degraded / down / unknown), how long it
has been in that state, when data was last sent, MLAT and ADS-B-out state where the
feeder reports them, a link to the feeder's own page and a **View stats** link to the
network's per-feeder stats page. A gap timeline shows outages and availability over
24 h / 7 d / 30 d, charts show connection statistics, receiver uplink tiles summarize
what leaves the receiver, and a local-pages card links to the pages hosted beside
FlightSite (tar1090, graphs1090, SkyAware, the FR24 feeder UI).

Configured from Settings (hot-applied): a poll interval, the feeder entries by kind,
the local pages, and an **opt-in** Docker socket that unlocks the feeds whose status is
only in container logs; without it those read `unknown`, never `down`. Stats URLs are
secrets the owner pastes, masked like the API key and never shown. Outages and
restorations appear in the activity feed; feeder counts appear on Health. Monitoring
the feeds of one receiver is not multi-receiver support, which stays a non-goal (§79).
See [ADR-0017](adr/0017-feeder-status-sources.md).

### 4.16 Phone Layout & Installable App (§80; roadmap slice 084)

**Live Map on a phone.** Below 768 px the Live Map's floating cards collapse into a
bottom toolbar of five toggles — **Today**, **Layers** (basemap and overlay toggles),
**Filters**, **Aircraft** (the interesting and non-positioned lists) and **Activity** —
each opening its card as a sheet directly above the toolbar, one at a time; tapping
the open card's button again, or Escape, closes it. Selecting an aircraft replaces
the open card with the aircraft detail panel as a draggable bottom sheet with three
stops (peek: the header only; half; full), resized by dragging its handle or with its
Expand/Collapse buttons; Escape or the close button deselects as on desktop. The
connection chip, the quick-filter chips and the recentre button stay on the map, and
nothing is drawn under another control: at 390 x 844 no card overlaps another and,
with nothing open, the map keeps well over 60 % of the screen. The toolbar sits clear
of the phone's home indicator (`env(safe-area-inset-bottom)`), and the `L`, `F` and
`/` shortcuts open the matching sheets. From 768 px up the layout is unchanged.

**Install to a home screen.** FlightSite ships a web app manifest (name, standalone
display, the dark theme's colours, 192/512 px and maskable icons drawn from the brand
mark), so a supporting browser offers **Install** / **Add to Home Screen** and the app
opens in its own window. A small service worker keeps the app shell (the page, its
scripts, styles, fonts and icons) so an installed app opens even while the server is
unreachable — but it never stores live data: aircraft, history, analytics and alerts
always come from the server, and map tiles are never cached by it (offline tiles
remain out of scope, §32). When a new version is deployed, an open tab shows **"A
new version of FlightSite is available — Reload"**; nothing changes until Reload is
clicked. Browsers only install apps and run service workers in a secure context
(HTTPS, or `localhost`), so an install reached over plain HTTP on a LAN address works
exactly as before, without the install option.

## 5. Key Product Behaviors

| Behavior | Policy |
|---|---|
| **Units** (§14) | Defaults: nautical miles, feet, knots. Metric mode available. |
| **Time** (§15) | All storage and APIs in UTC; UI displays receiver-local time per configurable timezone; DST handled correctly. |
| **T0** (§16) | First persisted observation anchors all lifetime statistics; never silently reset. |
| **Identity model** (§17) | Aircraft (permanent, ICAO-keyed) ≠ Sighting (one continuous observation period) ≠ Flight Context (temporary: callsign, route, squawk…). Never mixed. |
| **Tracks** (§19) | Full-resolution track while a sighting is live; Douglas-Peucker-simplified, timestamped, ordered path on close — playback-capable schema. |
| **Non-positioned aircraft** (§20) | Tracked, listed, alertable, and persisted even without a position. |
| **Position source** (§21) | ADS-B vs MLAT vs Mode S/no-position vs unknown always distinguished in the UI. |
| **Provenance honesty** (§22, §26, §28, §39) | Every enriched/inferred field carries provenance; weak evidence yields `Unknown`, never speculation or fabricated routes. |
| **Airborne vs ground** (§40) | Decoder state preferred; conservative inference only; ground traffic can be de-emphasized/hidden/excluded from alerts but is still recorded. |
| **Rarity** (§44) | Receiver-relative, computed from local history since T0 only. |
| **Offline-first** (§4, §25, §28, §32) | Core product fully functional without internet; enrichment and internet tiles are optional extras that degrade gracefully. |
| **Geographic radius** (§66) | Everything received is stored regardless of distance; display radius and alert radius are independent, configurable filters. Far detections count toward records and analytics. |
| **Retention** (§64–§65) | Sightings, simplified paths, aircraft history, lifetime counters, milestones, and important events kept indefinitely; only high-frequency receiver telemetry is downsampled/pruned. |
| **Privacy** (§28–§29) | Documented exactly what leaves the network (enrichment queries, tile requests); secrets never in logs, APIs, or diagnostics. |

## 6. Visual Direction (§9, §34–§36)

Polished **modern aviation instrumentation**: map-centric, dark by default with a
supported light theme (preference persisted in the browser), restrained color used for
status/classification/selection/severity, subtle radar/aviation visual language, clean
typography, information-dense but never chaotic. Desktop-first, responsive on tablets
and phones. Explicitly not a generic admin-dashboard look (§8). Accessibility baseline
per §80: keyboard navigation, visible focus, semantic HTML, contrast, non-color
severity signaling, automated checks on main flows.

## 7. Explicit v1 Non-Goals (§79)

Out of v1 unless required as infrastructure for an approved feature — tracked in the
roadmap backlog, never implemented silently:

- Multi-receiver deployments
- Built-in authentication
- Slack notifications, Home Assistant, email notifications, native mobile push
- Global aircraft overlay
- Aircraft photos
- Historical animated playback
- Free-form global search
- Data export
- Manual aircraft notes; manual aircraft metadata overrides
- Full offline map-region download manager
- Weather integration
- Airport-level historical analytics
- Period-over-period analytics
- Aircraft-follow mode
- Advanced circling detection, loitering detection, repeated-pass behavioral detection
- Complex nested boolean alert expressions
- User-installable plugins
- Prometheus/Grafana requirement
- Automatic self-updater

## 8. Glossary

| Term | Definition |
|---|---|
| **Aircraft** | Persistent physical aircraft identity, primarily keyed by ICAO hex address (§17). |
| **Sighting** | One continuous period during which the receiver observes an aircraft; closed after the configured absence gap (default 10 min); a new sighting begins only after the previous one closes (§17–§18). |
| **Flight Context** | Temporary information tied to a sighting: callsign, route, origin, destination, operator-in-use, squawk, flight state (§17). |
| **T0** | Timestamp of the first observation ever persisted; anchor for all lifetime statistics (§16). |
| **Rarity (local)** | Receiver-relative scarcity computed from this installation's own history since T0 (§44). |
| **Interesting** | An aircraft currently matching an enabled alert rule (or emergency squawk), carrying a severity of Info/Interesting/High/Critical (§43–§47). |
| **Provenance** | The recorded origin of a field's value: decoder, locally derived, offline metadata, FAA, AeroDataBox, or heuristic (§22). |
| **Operator group** | Normalized parent brand grouping of exact operators (e.g., Delta, FedEx) used for filtering and analytics while the exact operator is preserved (§38). |
| **Mission category** | Broad use classification: commercial passenger, cargo, general aviation, business aviation, military, government, law enforcement, medical, firefighting, training, helicopter, unknown (§39). |
| **Position source** | How a position was obtained: direct ADS-B, MLAT-derived, Mode S/no-position, unknown/other (§21). |
| **Demo mode** | Deterministic simulated decoder traffic enabling full development and testing without hardware (§76). |
