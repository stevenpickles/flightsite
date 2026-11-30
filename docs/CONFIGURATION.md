# FlightSite Configuration Reference

Everything FlightSite can be configured with, where each setting lives, and which
settings need a restart.

Most people never edit a file: the setup wizard and the Settings page write the same
canonical configuration model this page documents. Editing YAML by hand is supported
and equivalent.

- [Where configuration lives](#where-configuration-lives)
- [Load order](#load-order)
- [Which settings need a restart](#which-settings-need-a-restart)
- [Configuration reference](#configuration-reference)
- [Secrets](#secrets)
- [Environment variables](#environment-variables)
- [Deployment variables](#deployment-variables-compose-only)

---

## Where configuration lives

All persistent state sits under one directory — `/opt/flightsite/data` by default,
bind-mounted into the backend container:

| Path | What it is |
|---|---|
| `config.yaml` | Non-secret configuration. Rewritten whenever you save from the UI |
| `secrets.yaml` | API keys and feeder stats URLs only. Written `0600`, never returned by the API, never logged |
| `flightsite.sqlite3` (+ `-wal`, `-shm`) | The single SQLite database |
| `logs/` | Rotating JSON logs, when `log_file_enabled` is true |
| `backups/` | Default destination for `flightsite-backup` archives |

A complete, commented `config.yaml` carrying every default ships as
[`config.example.yaml`](../config.example.yaml) in the repository root.

**A missing `config.yaml` is a valid state, not an error.** Every key is optional and
falls back to its built-in default; the absence of the file is exactly what FlightSite
uses to detect a first run and show the setup wizard.

Saving from the UI rewrites `config.yaml` wholesale. The output is clean and stable,
but **comments are not preserved** — keep your own notes elsewhere if you hand-edit.

---

## Load order

Later sources win:

1. Built-in defaults
2. `config.yaml`
3. `secrets.yaml`
4. `FLIGHTSITE_*` environment variables

One consequence is worth knowing before you use environment overrides: **a value
pinned by an environment variable keeps winning after you change it in the UI.** The
save succeeds and is written to `config.yaml`, but the environment variable overrides
it again on the next load, so the setting appears to revert. Use environment
overrides for values you intend to freeze, and the UI for everything else.

Unknown keys are treated asymmetrically on purpose: a stray `FLIGHTSITE_*` variable is
ignored (the container's environment is not FlightSite's to police), but an
unrecognised key in `config.yaml`, `secrets.yaml`, or an API payload is rejected with
an error naming the keys it does know. A typo in a file is a mistake worth surfacing.

---

## Which settings need a restart

Most of FlightSite's runtime is assembled once, at backend startup. Saving a setting
always persists it immediately, but only some take effect in the running process.

Restart the backend with:

```bash
docker compose restart flightsite-backend
```

### Applies immediately

`display_radius_nm`, `map.*`, `notifications.*`, and `units` / `timezone` as far as
the browser's own rendering is concerned. Alert **rules** and **watchlists** edited on
the Alerts page also apply immediately — the engine reloads them on every change. So
does ticking a new template under `alerts.enabled_templates`: the save instantiates it
into a live rule (see the note below for what that does *not* do).

So does `enrichment.*`. Enabling it, disabling it, pasting a new `aerodatabox_api_key`
and changing `route_ttl_days` or `daily_lookup_budget` all take effect on save: the
backend rebuilds the route provider and the spending plan from what you just wrote and
hands both to the running enrichment worker, which starts, stops, or swaps to the new key
accordingly. A change to either number is adopted in place — the worker keeps its queue
and its subscription — so raising a budget you have just spent resumes lookups
immediately rather than at midnight. Routes begin appearing on the next eligible
callsign the receiver sees, with no restart
([issue #161](https://github.com/stevenpickles/flightsite/issues/161)). Turning it off
is equally immediate, and equally complete: the worker stops and the API client is
closed, so what [SECURITY.md §10](SECURITY.md) promises — that FlightSite contacts
AeroDataBox *only* while enrichment is enabled and a key is set — is unchanged and now
true from the moment you save rather than from the next restart. Lookups already
answered stay in the route cache, and sightings that were enriched keep their routes.

So does `feeders.*` (slice 077). Adding, editing or removing an entry, changing the
poll interval, setting or clearing `docker_socket`, editing the local pages and pasting
a stats URL all take effect on save: the backend hands the new section to the running
feeder service, which rebuilds its probes, starts polling when the first entry appears
and stops when the last one goes. Outage history already recorded for a feeder is kept
under its `name`, so renaming an entry starts a new history. Demo mode keeps its
scripted stand-ins whatever is saved.

So does `self_alerts.*` (slice 088). The self-alert monitor reads the section on every
receiver-metrics sample, so a new toggle or threshold applies within fifteen seconds of
saving, with nothing to restart.

So does `webhook.*` (slice 111). The delivery service reads the section on every
message, so a new URL, scope or header is used by the next alert after you save.

So does `metadata.auto_update_days` (slice 131). The automatic-update scheduler reads it
on every hourly tick, and the Settings page's metadata card on every status read, so a
new interval (set under Settings, **Aircraft Metadata**, "Automatic update interval") — or `0`, which switches automatic updates off — applies with nothing to
restart.

So does `history.query_budget_s` (slice 122). The list endpoints read it on every
request, so the next request after you save runs under the new budget, with nothing to
restart.

### Needs a restart

| Setting | Why |
|---|---|
| `receiver.*` | The decoder endpoint is read once when ingestion starts (see the first-run exception below) |
| `location.*` | The receiver reference point is fixed when the live store is built (see the first-run exception below) |
| `sighting.*` | Lifecycle thresholds are captured by the live store and persistence worker |
| `retention.high_res_metric_days` | Read when the metrics service is constructed |
| `timezone` | Analytics and receiver-metric day bucketing bind the zone at construction |
| `log_level`, `log_file_enabled` | Logging is configured before the app is built |
| `metadata.opensky_enabled` | The metadata source registry is built once at startup |
| `metadata.source_url_overrides` | The metadata source registry is built once at startup |

Every row above that the Settings UI can edit is badged **"Applies on next restart"**
there, so you never have to consult this table to find out. The badge sits on the
section header where the whole section waits — Decoder (`receiver.*`), Receiver
(`location.*`), Retention (`retention.high_res_metric_days`) — and on the individual
field where only part of a section does: the timezone under **Units & time**, and the
OpenSky toggle under **Aircraft Metadata**. `sighting.*`, `log_level` and
`log_file_enabled` have no Settings UI at all and are edited in `config.yaml`.

**The first-run exception.** `receiver.*` and `location.*` are restart-required only
once there is something running to disturb. On a fresh install nothing is polling yet,
so the setup wizard's save starts ingestion in place, points the receiver-metric
statistics poller at the decoder it just wrote, and anchors the live store at the
location it just wrote — finishing the wizard needs no restart. It is *changing* an
endpoint or a location afterwards that waits: the running adapter owns its connection
and its health history, and every already-observed aircraft carries a distance measured
from the old reference point until it is seen again.

### Two behaviors that will surprise you

**Alert templates.** `alerts.enabled_templates` is applied as a *delta*: a save
instantiates each template that save *added* to the list, and only those — which is
what stops a shipped rule you deleted from reappearing after some later, unrelated
save ([issue #110](https://github.com/stevenpickles/flightsite/issues/110)).

To get a deleted rule back, use the **Templates tab on the Alerts page**, which
instantiates one into a live rule immediately — or untick the template, save, tick it
again, and save.

**`alert_radius_nm`.** It reaches the alert engine only when rules are reloaded, which
happens at startup and on any alert-rule or watchlist change. Changing the radius
alone appears to do nothing until one of those events occurs. Restart, or make any
alert-rule edit, to apply it.

---

## Configuration reference

### Top level

| Key | Type | Default | Notes |
|---|---|---|---|
| `log_level` | `CRITICAL`\|`ERROR`\|`WARNING`\|`INFO`\|`DEBUG` | `INFO` | |
| `log_file_enabled` | bool | `true` | Rotating JSON logs in `<data-dir>/logs/`. Container stdout gets them either way |
| `units` | `aviation`\|`metric` | `aviation` | **Display only.** Storage and the API stay canonical: nm / ft / kt, UTC |
| `timezone` | IANA zone | `UTC` | e.g. `Europe/London`. Renders receiver-local times and buckets analytics days |
| `display_radius_nm` | float, 0 < x ≤ 10000 | `250.0` | Live-map radius. Aircraft beyond it are still stored and still count toward range records |
| `alert_radius_nm` | float or `null` | `null` | `null` means unlimited |

### `receiver` — the decoder endpoint

| Key | Type | Default | Notes |
|---|---|---|---|
| `host` | string | `127.0.0.1` | **Use a LAN IP, not a `.local` name** — see [INSTALL.md §9.5](INSTALL.md#95-decoder-connection-test-fails-on-a-local-hostname). `127.0.0.1` means *inside the container* |
| `port` | int, 1–65535 | `8080` | The decoder's HTTP port |
| `path` | string | `/data/aircraft.json` | Must start with `/` |
| `poll_interval_s` | float, 0 < x ≤ 60 | `1.0` | Decoders publish at roughly 1 Hz |

The endpoint is always plain `http://`; there is no HTTPS option, and no username or
password. Common paths:

| Decoder | Path |
|---|---|
| readsb / tar1090 | `/data/aircraft.json` |
| dump1090-fa | `/dump1090-fa/data/aircraft.json` |
| some tar1090 installs | `/tar1090/data/aircraft.json` |

FlightSite polls the JSON document over HTTP. Beast and SBS/BaseStation raw feeds are
**not** supported in this release. The decoder variant (readsb vs dump1090-fa) is
detected automatically, not configured — and "unknown" is a normal, healthy answer,
since modern builds of both serve a compatible document.

Use the wizard's or Settings' **connection test** rather than guessing. It reports
what went wrong in useful terms: `unreachable` (nothing answered — wrong host or
port, host down, firewalled), `http_error` (something answered with an error status —
usually a wrong path), or `invalid_document` (answered, but not an aircraft document).
On success it reports the aircraft count, how many have positions, and the detected
decoder flavor.

### `location` — the receiver reference point

| Key | Type | Default | Notes |
|---|---|---|---|
| `latitude` | float, −90…90 | `null` | |
| `longitude` | float, −180…180 | `null` | |
| `site_name` | string, ≤120 chars | `null` | |
| `antenna_height_ft` | float, −1400…30000 | `null` | Height of the antenna **above ground level**, ft |

`latitude` and `longitude` must be **both set or both null**. This is the reference
point for every distance, bearing, range ring, closest approach, farthest detection,
coverage figure and alert radius — get it roughly right or those numbers are
meaningless.

`antenna_height_ft` is how high the antenna sits **above the ground at the site**
(above ground level, AGL) — the height of the mast or roof, not the site's elevation
above sea level. FlightSite does not store the site's ground elevation. The antenna
height sets the radio horizon on the Receiver page's coverage chart (slice 087): unset,
the horizon is shown as unknown and no obstruction findings are made. Because the
ground elevation is unknown, aircraft altitudes (which are above sea level) are used
as heights above the site wherever a height difference is needed — the coverage
horizon and the "What was that?" slant distance (`docs/API.md` §3.7.1) — which is
exact for a site at sea level and slightly generous for a high one.

### `sighting` — lifecycle timing (seconds)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `stale_s` | float, ≤3600 | `15.0` | Shown as stale after this long with no update |
| `remove_s` | float, ≤7200 | `60.0` | Dropped from the live map |
| `close_s` | float, ≤86400 | `600.0` | Current sighting closed and persisted |

Must strictly increase: `stale_s < remove_s < close_s`.

### `retention`

| Key | Type | Default | Notes |
|---|---|---|---|
| `high_res_metric_days` | int, **7–30** | `14` | High-resolution receiver telemetry kept before downsampling to hourly/daily |

Only receiver telemetry is ever pruned. Sightings, tracks and lifetime statistics are
kept indefinitely, so the database grows for as long as you run it — measured at
~1.7 GB/year for a typical suburban receiver and ~20 GB/year at the SPEC §5 design
envelope. Neither figure is tunable from here: this setting only moves the
high-resolution telemetry window, which is a fixed-size fraction of the total. Plan
storage from [DATA_MODEL.md §9](DATA_MODEL.md) instead.

### `history` — list query budget (slice 122)

| Key | Type | Default | Notes |
|---|---|---|---|
| `query_budget_s` | float, **1–120** | `10.0` | Seconds one request to a slow history list may spend in the database before it is stopped |

Applies to `/api/v1/sightings`, `/api/v1/aircraft` and the two "seen" lists
(`/api/v1/analytics/aircraft`, `/api/v1/analytics/types`), the lists that can sort all of
history ([ADR-0020](adr/0020-read-statement-budget.md)). A request that runs past the
budget is stopped and answered with `503 query_budget_exceeded`. The Sightings and
Aircraft pages then say to narrow the window or change the sort, and pause their
auto-refresh. The deadline covers every query of one request, not each query on its own.
Nothing else is limited, including the detail pages and background work.

Read on every request: a change applies to the next request, with no restart. There is
no Settings-page control. The default leaves fermi's slowest list (2.6 s on a Pi 5 with
~380k sightings) a wide margin. Raise it only if slow storage makes ordinary sorts hit
it; `query_budget_aborts` in the diagnostics counters says how often that happens.

Separately, each read an `/api/v1` request makes waits at most 5 s for a free read
connection, and the request is otherwise answered `503 read_pool_exhausted` (slice 123, [API.md §2.5](API.md)). That
wait is fixed, not a setting; `read_pool_exhaustions` in the diagnostics counters says
how often it runs out.

### `map`

| Key | Type | Default | Notes |
|---|---|---|---|
| `basemap` | string | `dark-aviation` | Style id from the basemap registry |
| `range_rings_enabled` | bool | `true` | |
| `range_ring_radii_nm` | list of float | `[50, 100, 150, 200]` | Up to 10, all > 0, unique; sorted on save |

### `enrichment` — optional **online** route lookup

**Route lookup works without a key.** Run "Update Aircraft Metadata" once and the
`routes` dataset — the offline Virtual Radar Server route directory, CC0 — is imported
locally and consulted first for every flight; importing it *is* the opt-in, and there is
no setting for it ([ADR-0016](adr/0016-offline-route-directory.md)). Routes it supplies
are labelled `vrs` and cost nothing, because nothing leaves your network to fetch them.

The settings below add **AeroDataBox** on top: an online lookup for the callsigns the
directory does not know. That half is off by default and needs your own API key.

| Key | Type | Default | Notes |
|---|---|---|---|
| `aerodatabox_enabled` | bool | `false` | |
| `aerodatabox_api_key` | secret | — | **Belongs in `secrets.yaml`, not here.** Required when enabled |
| `route_ttl_days` | int | `7` | 1–30. How long a found route stays cached before it is bought again |
| `daily_lookup_budget` | int | `0` | `0` = uncapped. **Provider** lookups allowed per UTC day; directory hits are free and uncounted |

FlightSite is fully functional with all of this off, and substantially useful with only
the directory imported. AeroDataBox is the only part that sends anything about observed
aircraft to a third party — see [SECURITY.md §10](SECURITY.md).

Every setting here applies on save, in either direction and including a change of key
or of either number; nothing in this section needs a restart. See
[Applies immediately](#applies-immediately) above. Turning the key off stops the online
lookups and **not** the directory ones — removing a key is not a request to stop
enriching — and turning it on installs the provider without interrupting anything the
worker is already doing.

**The two numbers are the credit economy** (slice 070). They bound spending from
opposite ends: `route_ttl_days` decides how *often* one callsign may be asked about, and
`daily_lookup_budget` decides how many callsigns may be asked about at all. Neither is a
rate limit — FlightSite's 10 requests/minute burst limiter is separate and not
configurable.

A week is the default because a scheduled flight number flies the same pair of airports
for a season: on the receiver these were measured on, 62 % of a day's airline callsigns
had already been heard the previous day, so a week-long cache turns one or two lookups a
day for such a flight into one a week. A route confirmed identical on three separate days
is then frozen for 30 days automatically — that needs no setting, and it is why raising
`route_ttl_days` beyond a month is not offered.

Set `daily_lookup_budget` if your AeroDataBox credits are finite (a feeder allowance, a
free tier). When the day's budget is spent, no further requests are made until 00:00 UTC;
already-cached routes keep being applied, and the Health page's enrichment card shows
what is used and left. Lookups still queued when the budget runs out are drained in
priority order once it resets: aircraft currently matching an alert rule first, then
aircraft inside `display_radius_nm`, then everything else, with refreshes of
already-known routes last.

### `metadata` — aircraft metadata sources

| Key | Type | Default | Notes |
|---|---|---|---|
| `opensky_enabled` | bool | `false` | Opt in to the OpenSky aircraft database as a supplementary source |
| `source_url_overrides` | map of source name → URL | `{}` | Fetch one source's dataset from somewhere other than its default — a mirror, or a fixture server. See below |
| `auto_update_days` | int | `30` | Re-import each source this many days after its last successful update. `0` = off; otherwise 7–365. Applies on save. Editable under Settings, **Aircraft Metadata**, or in `config.yaml`. See [Automatic updates](#automatic-updates) |

**What "Update Aircraft Metadata" fetches.** One click runs every registered source,
each independently — a failure in one leaves the others' data and status untouched
(SPEC §27), and each reports its own row count, dataset version and last error on the
Settings page:

| Source | What it supplies | Configuration |
|---|---|---|
| `mictronics` | Type, registration, operator and the military/interesting/PIA/LADD flags | Always active |
| `faa` | US registration, year, owner, make/model | Always active |
| `airports` | The airport dataset behind nearest-airport context, the map overlay and route airport names | Always active |
| `routes` | The **offline route directory** — origin and destination per airline callsign, from the Virtual Radar Server standing data (CC0). Consulted before AeroDataBox, so a callsign it knows costs no API credit at all ([ADR-0016](adr/0016-offline-route-directory.md)) | Always active |
| `opensky` | Supplementary operator, owner, model and build year | Off by default — see below |

All of them are **fetched on demand**: nothing is downloaded until you run the update
for the first time, and nothing is bundled in the container image
([licensing register](LICENSES.md)). The route directory is a ~7 MB archive of which
only the route files are read. After that first import, each source is kept current by
[automatic updates](#automatic-updates).

#### Automatic updates

Since slice 131 ([ADR-0021](adr/0021-scheduled-metadata-updates.md), the SPEC §27 owner
amendment), FlightSite runs the same import on its own: a source is re-imported
`auto_update_days` (default **30**) after its last successful update. The Settings page's
metadata card shows when the next one is due and has the interval field (`0` = off). What to expect:

- **The first import is always yours.** A source that has never been imported
  successfully is never fetched automatically — run "Update Aircraft Metadata" once.
- **Per source, one run.** Each source keeps its own clock (a manual update resets it).
  When one falls due, every other source that would fall due within the next 24 hours
  joins it, so sources you imported together stay together and are updated in one run,
  exactly as if you had pressed the button. A source that is failing and waiting out its
  back-off does not join early.
- **Not right after a restart.** The scheduler waits 30 minutes after the backend
  starts, then checks once an hour, so an update starts within the hour after it falls
  due.
- **Failures back off.** A failed source keeps its previous data (SPEC §27), and is
  retried a day later, then weekly once it has been failing for a week. Each failure is
  an Activity event and makes the Health page's metadata section **Degraded**; there is
  no separate notification.
- **Low disk skips the run.** If the data volume has less than 2 GiB free when an update
  is due, it is skipped, and once a day the Activity feed says why in one event naming
  the sources that were due (a warning is logged at the same moment). It runs at the
  next hourly check after space is freed.
- **Never in demo mode.** A demo never downloads anything on its own.
- **One run at a time.** Pressing the button during an automatic update joins it
  instead of starting a second.

**No internet access?** Set `auto_update_days: 0` (in Settings, or `config.yaml`). Otherwise every due source fails
once a day for a week and weekly after that, each time adding an Activity event and
keeping Health degraded. With `0` the button works exactly as before.

The four default sources are always active and need no configuration. OpenSky is
separate because its licensing is genuinely unclear:
OpenSky's general Terms of Use restrict their data to non-profit research and
education and require a written licence for commercial use, while the aircraft
database's own page states it "is unlicensed and does not fall under our terms of
use" and is offered as-is. FlightSite does not decide that for you — the source stays
off until you turn it on, and while it is off no OpenSky provider is even
constructed, so a stock install never contacts OpenSky at all. See
[ADR-0013](adr/0013-opensky-metadata-source.md) and the
[licensing register](LICENSES.md).

When enabled, OpenSky **fills gaps only**: it may supply an operator, owner,
manufacturer/model or build year for an airframe where Mictronics and the FAA
registry supplied none, and it can never overwrite a value either of them provided.
Note also that the published dataset has not been refreshed since November 2024, so
treat it as a static backfill rather than a live feed.

#### Overriding a source's download URL

`metadata.source_url_overrides` points one named source at a different URL. It exists
for two situations, and is not something a normal install needs:

- **A local mirror or cache.** A receiver on a metered or firewalled link can be
  pointed at a copy of the dataset held inside your own network, so "Update Aircraft
  Metadata" fetches from there instead of the public host.
- **Testing.** It is what lets an integration test exercise the *real* fetch, parse
  and import path against a fixture served from `127.0.0.1`, rather than stubbing the
  layer underneath and hoping the two agree.

```yaml
metadata:
  source_url_overrides:
    mictronics: http://mirror.lan/tar1090-db/aircraft.csv.gz
    airports: http://mirror.lan/ourairports/airports.csv
```

Or per source as an environment variable:

```bash
FLIGHTSITE_METADATA__SOURCE_URL_OVERRIDES__MICTRONICS=http://mirror.lan/aircraft.csv.gz
```

The keys are the source names from the table above — `mictronics`, `faa`, `opensky`,
`airports`, `routes` — and each value must be an `http`/`https` URL. Anything else is
rejected when configuration loads. A key naming no registered source (a typo, or a
source that is switched off) is not an error: it is logged as
`metadata_source_url_override_unused` at startup and ignored, so you can tell the
difference between "my mirror is in use" and "my mirror was never consulted".

Two limits are deliberate. The override is applied **only** where the metadata source
registry is built, so it reaches the five dataset downloads and nothing else — no
authenticated endpoint is reachable through it, and no request carrying an API key can
be redirected by it. And the registry is built once at startup, so a change needs a
restart, exactly like `opensky_enabled`.

An overridden source must serve the same artifact format the real one does: FlightSite
parses what it downloads, it does not sniff it. A mirror is a copy, not a substitute
format.

### `notifications` — browser notifications

| Key | Type | Default |
|---|---|---|
| `enabled` | bool | `true` |
| `info` | bool | `false` |
| `interesting` | bool | `true` |
| `high` | bool | `true` |
| `critical` | bool | `true` |

Browser notifications are the only channel in v1, and they are delivered only while a
FlightSite tab is open on the Live Map. Permission is requested once, from the wizard
or Settings — never on page load.

### `alerts`

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled_templates` | list of string | `[]` | Shipped templates to instantiate; a save instantiates the ones it adds |

Valid ids: `military`, `government`, `police`, `first_ever`, `locally_rare`,
`locally_rare_type`, `watchlist`. Emergency squawks (7500/7600/7700) are always
reported and need no template.

Ids are not checked against the catalogue when saved — an unrecognised id is
persisted, then skipped with an `alert_template_unknown` warning in the logs, creating
no rule. If a template you enabled produced no rule, check the backend log for that
warning, and prefer the Alerts page's Templates tab.

### `feeders` — feeder status monitoring

Slice 077, [ADR-0017](adr/0017-feeder-status-sources.md). Drives the **Feeders** page
under Receiver (`/receiver/feeders`): the status of every network this receiver feeds,
outage gaps over 24 h / 7 d / 30 d, connection statistics, and links to each network and
to the pages hosted beside FlightSite. [Applies immediately](#applies-immediately).

| Key | Type | Default | Notes |
|---|---|---|---|
| `poll_interval_s` | int | `15` | 5–120. One poll per entry per interval, all on the LAN |
| `docker_socket` | absolute path or `null` | `null` | **Opt-in.** e.g. `/var/run/docker.sock`. Enables the log- and health-only kinds; see [SECURITY.md §10](SECURITY.md) before setting it |
| `entries` | list of entry | `[]` | Replaced wholesale on save, like every list |
| `local_pages` | list of `{label, url}` | `[]` | Links only — FlightSite never fetches them |
| `stats_urls` | map of name → URL | `{}` | **Secret. Belongs in `secrets.yaml`, not here** — see [Secrets](#secrets) |

Each entry:

| Key | Type | Notes |
|---|---|---|
| `name` | slug | `^[a-z0-9][a-z0-9-]{0,31}$`, unique across entries. The key for history and for `stats_urls` |
| `label` | string | Shown on the page; 1–80 characters |
| `kind` | enum | One of the kinds below |
| `url` | http(s) URL | The status document the backend polls. Name the Docker host as the **container** sees it — `http://host.docker.internal:…` (see [INSTALL.md](INSTALL.md#feeders)) |
| `container` | string | Container name, for the socket-only kinds |
| `host` | string | The connector's feed host, for `ultrafeeder` (e.g. `feed.adsbexchange.com`) |
| `mlat_port`, `beast_port` | int | Optional, 1–65535. The connector's MLAT and Beast ports |
| `web_url` | http(s) URL | Optional. The feeder's own page, as **your browser** reaches it |
| `uses_local_decoder` | bool or null | Optional. Whether a decoder outage marks this feeder "not sending". Absent keeps the by-kind default (`piaware`, `fr24`, `ultrafeeder`, `opensky_logs`: yes; others: no). `false` for a feeder with its own input; `true` for e.g. a `docker_health` forwarder. `true` is rejected on `readsb` and `link_only` |

| `kind` | Needs | What it reads |
|---|---|---|
| `readsb` | `url` | The receiver's uplink: `status.json` / `stats.json` (bytes out, messages, aircraft, MLAT inbound, samples dropped) |
| `piaware` | `url` | piaware's `status.json` lights. It is served at `:8081/status.json`, **outside** `/skyaware/` |
| `fr24` | `url` | fr24feed's `monitor.json` |
| `ultrafeeder` | `url`, `host` | MLAT client stats over HTTP always; ADS-B-out state from the ultrafeeder container's logs when `docker_socket` is set (then `container` too) |
| `opensky_logs` | `container` | The OpenSky feeder's Statistics block, from its logs — needs `docker_socket` |
| `docker_health` | `container` | The container's own health status — a backstop, needs `docker_socket` |
| `link_only` | — | Nothing is polled; the card is a link |

An invalid entry is rejected per field — the error names `feeders.entries.<n>.<field>`.
Without `docker_socket`, a signal only the socket can provide reads `unknown`, never
`down`: FlightSite not being able to see a feed is not the feed failing.

```yaml
feeders:
  poll_interval_s: 15
  docker_socket: /var/run/docker.sock
  entries:
    - { name: flightaware, label: FlightAware, kind: piaware, url: "http://host.docker.internal:8081/status.json", web_url: "http://fermi.local:8081/" }
    - { name: adsbx, label: ADS-B Exchange, kind: ultrafeeder, url: "http://host.docker.internal:8080/", host: feed.adsbexchange.com, mlat_port: 31090, beast_port: 30004, container: ultrafeeder }
    - { name: opensky, label: OpenSky Network, kind: opensky_logs, container: opensky }
  local_pages:
    - { label: tar1090, url: "http://fermi.local:8080/" }
```

`config.example.yaml` carries a commented six-entry example.

### `self_alerts` — receiver self-alerts

Slice 088 ([issue #231](https://github.com/stevenpickles/flightsite/issues/231)). Tells
you when the **station itself** is unhealthy, not only when an interesting aircraft
appears. Edited under **Settings → Receiver self-alerts**; listed on the Health page's
**Active self-alerts** card. [Applies immediately](#applies-immediately).

| Key | Type | Default | Notes |
|---|---|---|---|
| `message_rate_enabled` | bool | `true` | Message-rate collapse |
| `message_rate_share_pct` | int | `40` | 5–95. "Low" means below this percentage of the hour-of-week baseline |
| `message_rate_minutes` | int | `15` | 5–240. How long the rate must stay low before it is an alert |
| `decoder_down_enabled` | bool | `true` | Decoder disconnected |
| `decoder_down_minutes` | int | `5` | 1–240. How long the decoder must be `down` before it is an alert |
| `feeder_offline_enabled` | bool | `true` | Notify when a monitored feeder (see `feeders`) goes down |

Each condition raises **one** activity event and **one** browser notification per
episode, and one "restored" pair when it ends. Browser notifications go through the
`notifications` switches like an alert match: every self-alert is `high` severity (its
restore is gated at `high` too, so the default `info: false` does not swallow it). To
hear about them with no FlightSite tab open, configure the optional
[`webhook`](#webhook--optional-alert-webhook).

- **Message rate.** The baseline is the **median** messages/second of the same local
  weekday and hour over the last eight weeks of hourly receiver metrics. Until at least
  **two** such weeks exist (hours with under half an hour of samples do not count) the
  condition is *learning* and never fires; an hour whose usual rate is under 1 msg/s is
  *quiet* and is not judged either. It is also held while the decoder is disconnected —
  that is the decoder condition's alert, not a second one. To restore, the rate has to
  climb back above 1.25 × the threshold (capped at the baseline) and stay there for five
  minutes, so a rate hovering at the threshold cannot flap.
- **Decoder down.** Built on the same connection state the Health page and the
  `receiver_offline` feed event read. Restores once the decoder has stayed connected for
  one minute; a reconnect shorter than that neither restores nor starts a second alert.
- **Feeder offline.** Uses the Feeders page's own detection and debounce and its
  `feeder_offline` / `feeder_restored` events; this toggle only decides whether they
  notify and whether the Health card lists them.

Switching a condition off while it is active ends it silently (no restore). An active
episode survives a backend restart — it is kept in the database's `meta` table — so the
recovery is still announced once.

```yaml
self_alerts:
  message_rate_share_pct: 30
  message_rate_minutes: 20
  decoder_down_minutes: 10
  feeder_offline_enabled: false
```

### `webhook` — optional alert webhook

Slice 111 ([issue #293](https://github.com/stevenpickles/flightsite/issues/293),
[ADR-0019](adr/0019-alert-webhook.md)). **Off by default.** Sends one HTTP `POST` of a
small JSON document per alert to a URL you choose — an ntfy topic, a Gotify
`/message?token=…` endpoint, a Home Assistant webhook trigger, a Discord channel
webhook — so a decoder outage reaches your phone with no FlightSite tab open. Edited
under **Settings → Webhook**, which also has a **Send test** button. The document is
specified in [API.md §7](API.md#7-alert-webhook-payload--slice-111).
[Applies immediately](#applies-immediately).

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `false` | Requires `url` |
| `url` | **secret** URL | unset | `http://` or `https://` only; local network addresses are fine. Lives in `secrets.yaml` (see [Secrets](#secrets)) |
| `scope` | `self_alerts` \| `all` | `self_alerts` | `self_alerts`: decoder down, message-rate collapse, feeder offline, and a message when each clears. `all`: those plus aircraft alert matches and emergencies |
| `min_severity` | `info` \| `interesting` \| `high` \| `critical` | `interesting` | Lowest aircraft-alert severity sent under `scope: all`. Self-alerts are always sent |
| `header_name` | string | unset | An extra request header, e.g. `Authorization`. Not `Host`, `Content-Type`, `Content-Length`, `Transfer-Encoding`, `Connection`, `TE` or `Upgrade` |
| `header_value` | **secret** string | unset | That header's value. Sent only when `header_name` is set |
| `link_base_url` | URL | unset | How you reach FlightSite (`http://fermi.local:8090`). When set, each message links to the Health page or the aircraft. FlightSite cannot work this out itself — it never sees the published port |

What to expect:

- **Resolutions are sent.** A `decoder_down` alert is followed by a "decoder back"
  message (`"resolved": true`) when it clears.
- **No spam from a flapping receiver.** At most one message per condition every five
  minutes; a held message is replaced by a newer one and sent only if it changes what
  you were last told, so the latest state always arrives. Aircraft alerts are capped at
  30 an hour (emergencies are never capped).
- **Self-alerts are retried until delivered** — every five minutes while the receiver is
  unreachable. Across a restart FlightSite makes one short last attempt at shutdown and,
  90 s after start-up, re-announces any self-alert still active ("Still active after a
  FlightSite restart"), so you may see a raise twice. Switching the webhook on or
  changing its URL announces what is active to the new receiver; a "cleared" message pending at a shutdown that
  could not deliver it is lost. Aircraft alerts are best-effort. The exact guarantee is
  in [API.md §7](API.md#7-alert-webhook-payload--slice-111).
- **Never blocks anything.** Delivery runs on its own task; a slow or dead receiver costs
  only its own messages (three attempts, 2 s and 10 s apart, for timeouts, connection
  failures, `429` and `5xx`; each attempt capped at 10 s, so a receiver that never
  answers costs about 42 s per round). Redirects are not followed.
- **`enabled: true` needs the URL to be present.** With the webhook enabled in
  `config.yaml` but no `webhook.url` in `secrets.yaml` (or the environment), FlightSite
  refuses to start — the same rule as `enrichment.aerodatabox_enabled`. Restoring a
  backup made **without** `--include-secrets` onto a fresh data directory is the usual
  way to hit this: put the URL back, or set `enabled: false`, before starting.
- **Header values are printable ASCII.** An accented letter cannot be sent in an HTTP
  header and is refused when you save.
- **Failures are visible** on the diagnostics `webhook` block (counts, last error,
  never the URL).

```yaml
webhook:
  enabled: true
  scope: self_alerts
  link_base_url: http://fermi.local:8090
  header_name: Authorization      # optional; its value goes in secrets.yaml
```

---

## Secrets

Secrets live in `<data-dir>/secrets.yaml`, never in `config.yaml`. The file mirrors
the configuration tree and holds only secret leaves. There are three kinds — the
AeroDataBox key, one stats URL per feeder (slice 077), and the alert webhook's URL and
optional header value (slice 111):

```yaml
enrichment:
  aerodatabox_api_key: your-key-here
feeders:
  stats_urls:
    flightaware: "https://flightaware.com/adsb/stats/user/…"
    fr24: "https://www.flightradar24.com/account/feed-stats/?id=…"
webhook:
  url: "https://gotify.example.lan/message?token=…"
  header_value: "Bearer …"
```

The webhook URL is a secret because it usually *is* the credential — a token in the
path or query string. It is never shown back in Settings, never logged and never in
`/api/v1` or diagnostics; failures are described in FlightSite's own words (`timeout`,
`HTTP 503`), never with the URL.

A stats URL is a secret because it usually embeds your feeder identity — a username, a
site id, a UUID. Paste the full URL you use to reach your stats page; FlightSite never
builds one from an identity. Keys are entry `name`s (shape-checked, so a URL can be
pasted before its entry exists); values must be `http(s)` URLs. The Feeders page links
to `/api/internal/feeders/<name>/stats-link`, which answers with a redirect to the
stored URL — the URL itself never appears in `/api/v1`, the page, or the logs. For
FlightAware, when no stats URL is stored, the site link piaware itself reports is used
the same way.

Handling:

- Written with `0600` permissions.
- The API returns `•••` for a configured secret, plus a separate "is it set" flag —
  the value itself is never served. Submitting the mask back means "leave unchanged";
  submitting `null` clears it. For stats URLs this is per key: `stats_urls` comes back
  as `{name: "•••"}`, `secrets_set` gains a `feeders.stats_urls.<name>` flag for each
  stored URL, and `{"fr24": null}` (or an empty string) removes that one URL.
- Masked in logs and redacted from diagnostics error records.
- **Excluded from backups by default** — `flightsite-backup` includes them only with
  an explicit `--include-secrets`, and records the choice in the archive manifest.

The key may also be supplied as `FLIGHTSITE_ENRICHMENT__AERODATABOX_API_KEY`, which is
often the better fit for a deployment that manages secrets outside the data directory.
Remember that an environment-pinned value cannot then be changed from the UI.

---

## Environment variables

Any configuration key can be set as an environment variable: prefix `FLIGHTSITE_`,
uppercase, and join nested keys with a **double underscore**.

```bash
FLIGHTSITE_LOG_LEVEL=DEBUG
FLIGHTSITE_RECEIVER__HOST=192.168.1.50
FLIGHTSITE_RECEIVER__PORT=8081
FLIGHTSITE_ENRICHMENT__AERODATABOX_API_KEY=…
FLIGHTSITE_WEBHOOK__ENABLED=true
FLIGHTSITE_WEBHOOK__URL=https://ntfy.example.lan/…
```

These outrank both configuration files. Note that `compose.yaml` forwards only
`FLIGHTSITE_DEMO` into the container by default — Compose does not pass arbitrary host
variables through, so any other override needs its own `environment:` entry.

Variables that are **not** configuration keys:

| Variable | Default | Meaning |
|---|---|---|
| `FLIGHTSITE_DATA_DIR` | `/opt/flightsite/data` | Root of all persistent state. Resolved before configuration loads, so it cannot itself live in `config.yaml`. Fixed by the image; change the host side of the bind mount instead |
| `FLIGHTSITE_DEMO` | unset | Demo mode. Truthy values: `1`, `true`, `yes`, `on` (case-insensitive). Anything else, including `0` and empty, is off |
| `FLIGHTSITE_HOST` | `0.0.0.0` | Backend bind address |
| `FLIGHTSITE_PORT` | `8000` | Backend bind port, inside the container |
| `FLIGHTSITE_LOG_DIR` | `logs` | Only used when running the backend outside the container; the app passes `<data-dir>/logs` explicitly |

### Demo mode

`FLIGHTSITE_DEMO=1` replaces the decoder with a deterministic simulation — a fixed
seed, roughly 110 aircraft, 1 Hz updates, covering commercial, military, government,
police, MLAT, non-positioned, rare, first-ever, ground and emergency-squawk traffic.

The scenario is anchored to the clock at startup, so demo observations carry real
times and "today" on the Live Map and Analytics shows the traffic you are watching.
What is deterministic is the *content* — the same seed always produces the same
aircraft doing the same things on the same tick — not the timestamps, which advance
with the wall clock as a real receiver's would.

It is deliberately an environment switch rather than a configuration key, because it
has to work before any `config.yaml` exists. Unlike a real decoder, demo ingestion
starts at boot **regardless** of first-run state, so it needs no restart. The UI still
shows the setup wizard on a fresh data directory, since that is driven by the absence
of a configuration file; complete it once (no restart needed) or pre-seed a
`config.yaml`.

Demo mode is visible, not hidden: `/api/v1/health` reports `"demo": true`, the Health
page shows "Demo mode: On", and the Receiver page carries a Demo mode badge.

Two outages are scripted so the pages that exist to report them have something to
show: FlightRadar24 drops out for three minutes in every twenty (the Feeders page), and
the **decoder** drops out for seven minutes from half past every hour — as seen by the
receiver self-alert monitor only, so the traffic and the Health decoder card carry on.
With the default `self_alerts.decoder_down_minutes` of 5, that is one "decoder down"
self-alert notification and one "decoder back" notification an hour.

---

## Deployment variables (Compose only)

These are read by `compose.yaml` on the host and never reach the application.

| Variable | Default | Meaning |
|---|---|---|
| `FLIGHTSITE_HOST_DATA_DIR` | `/opt/flightsite/data` | Host side of the data bind mount. The container side never changes |
| `FLIGHTSITE_HOST_PORT` | `8090` | Host port the frontend is published on. The container always listens on 8080 |

Both can go in an `.env` file beside `compose.yaml`:

```
FLIGHTSITE_HOST_PORT=9000
FLIGHTSITE_HOST_DATA_DIR=/srv/flightsite/data
```
