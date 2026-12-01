# ADR-0017: Feeder status sources and the opt-in Docker socket

**Status:** Accepted (2026-09-26; owner decisions recorded in the SPEC §10, §67 and §79
amendments of the same date, implemented in slice 077, issue
[#215](https://github.com/stevenpickles/flightsite/issues/215).)

## Context

The owner's receiver does not only feed FlightSite. It streams to five networks —
FlightRadar24, ADS-B Exchange, FlightAware (piaware, with MLAT), OpenSky and
AeroDataBox — and a handful of sibling pages run beside FlightSite on the same host
(tar1090, graphs1090, SkyAware, the FR24 feeder UI). None of that was visible in
FlightSite. The request (2026-09-26) was one page showing every feed's status, a link to
each network and to its per-feeder stats page, gaps in feeding, connection statistics,
and links to the other locally hosted pages.

SPEC §79 lists *multi-receiver deployments* as a v1 non-goal. Monitoring the networks
**one** receiver feeds is a different thing — nothing is ingested from them — and the
owner admitted it explicitly (§79 amendment). SPEC §10 fixes seven primary sections; the
owner chose a sub-route under Receiver rather than an eighth (§10 amendment; the route
stands, but a later §10 amendment of 2026-09-28 made Feeders a sidebar section, slice 082). SPEC §67
wants the health area to answer "is FlightSite healthy?"; feeder status joins it (§67
amendment).

The hard question is **where each feed's status can be read from**, because no two
feeders publish it the same way and some do not publish it at all.

### What the owner's host exposes (read-only survey of fermi, 2026-09-26)

| Source | Endpoint | Signals | Must redact |
|---|---|---|---|
| Receiver (ultrafeeder / readsb) | `:8080/data/status.json` (1 s), `/data/stats.json` | `now`, `uptime`, `aircraft_with_pos`, `aircraft_count_by_type.mlat`; `last1min.messages`, `local.signal/noise/samples_dropped`, `remote.bytes_out` (bytes to all connectors), `max_distance`, `gain_db` | `receiver.json` `lat`/`lon` |
| ADSBx / AeroDataBox MLAT | `:8080/mlat-client-stats/<host>:31090.json` (~15 s) | `now`, `peer_count` (>0 up; AeroDataBox flaps 0↔1), `good_sync_percentage_last_hour`, `bad_sync_timeout`, `outlier_percent`, `last_bad_sync` (-1 never) | none |
| ADSBx / AeroDataBox ADS-B out | **ultrafeeder logs only**: `BeastReduce TCP output: Connection established` / `Remote server disconnected … <host> port 30004` (transitions only) | connected iff the last line for the host is "established" | never read `/run/adsbexchange-stats/*.json` (UUID) |
| FlightAware | `:8081/status.json` (`interval` 5000, `expiry` ms) | `piaware`/`adept`/`mlat`/`radio` = `{status: green\|amber\|red, message}`, `piaware_version`, `cpu_temp_celcius`, `system_uptime` | `site_url` (user + site) — usable only as the stats link |
| FlightRadar24 | `:8754/monitor.json` (every value a string) | `feed_status`, `feed_status_message`, `feed_current_server`, `feed_last_ac_sent_time`/`_num`, `feed_last_connected_time`, `rx_connected`, `num_messages`, `timing_source`, `time_update_utc`, `build_version` | `fr24key`, `feed_alias`, `feed_legacy_id`, `local_ips`; never link `/settings.html` |
| OpenSky | **logs only**, a Statistics block every 10 min | `currently online\|offline`, `N [P%] seconds online (overall)`, `disconnections`, `bytes sent (rate)` | timestamps are local time |

**Amendment of 2026-11-30** (slice 127, issue
[#369](https://github.com/stevenpickles/flightsite/issues/369)): the ADS-B out row's
"connected iff the last line for the host is established" is narrowed. Only
`Connection established` and readsb's real close/failure lines (remote disconnect,
send error or timeout, heartbeat reconnect, failed or timed-out connect; wording from
readsb `net_io.c` at commit `bc57f2dd`) are state: the newest of them decides. readsb's
"Bad connection, dropping data (connection lost N% of data)" warning is logged on an
open connection; it never changes the state and only overlays it as `degraded` (N, the
share lost since that connection opened, at least 1.0%, line at most 15 min old;
superseded below). Any other matched line keeps the verdict.

**Amendment of 2026-11-30** (slice 140, issues
[#375](https://github.com/stevenpickles/flightsite/issues/375) and
[#376](https://github.com/stevenpickles/flightsite/issues/376); readsb `net_io.c` at
commit `bc57f2dd`): the lossy overlay no longer uses the 1.0% threshold on N. N is
`100 - bytesSent/bytesFromWriter*100` since the connection opened, printed `%4.1f` by
`dropHalfUntil` at most once per 300 s and, without `--debug net`/`--debug flush`, never
in the first 10 s (net_io.c:1532-1548). So no current rate can be derived from it, and
none is published. The feed reads `degraded` while connected in either case:

- at least two lossy lines of the current connection are at most 15 min old;
- the newest is at most 15 min old and its N rose over the previous lossy line's on
  that connection. The previous line itself may be older than the window.

N stays reported as the lifetime figure, alongside a count of the connection's lossy
lines in the window.

readsb's host-only `Name resolution for <host> failed` line (net_io.c:626-633) is
matched for every configured feed on that host. readsb resolves only for a connector
that is not connected (:740, :755), so the line never replaces an established state.
It closes a feed whose state is unknown or already closed. "Ignoring this DNS reply"
(:662-672) abandons the attempt and is also a closed line. "Attempting connection"
(:684) and the TCP_NODELAY/keepalive notes (:277, :284) are known benign lines,
ignored without a warning.

**Amendment of 2026-12-01** (slice 149, issue
[#406](https://github.com/stevenpickles/flightsite/issues/406); readsb `net_io.c` at
commit `bc57f2dd`): a line is for a feed only when it names the feed's host and port as
whole tokens: the host starts a token, may be followed by one parenthesised resolved
address (connector lines print it only when it differs from the configured one,
:674-680), then ` port <n>` with no further digit. So port 3000 does not select port
30004's lines, and `example.com` does not select `feed.example.com`'s. A same-host DNS
failure can still close a sibling feed whose state is unknown; that is
[#414](https://github.com/stevenpickles/flightsite/issues/414).

**Amendment of 2026-12-01** (slice 153, issue
[#414](https://github.com/stevenpickles/flightsite/issues/414); accepted by the owner
on 2026-12-01): the DNS line no longer closes a feed whose state is unknown when a
configured sibling could have written it. A sibling is another `ultrafeeder` entry with
the same effective container (`container`, default `ultrafeeder`), the same host
compared case-insensitively, and a different `beast_port`. The probe asks the service
once per log read (`ProbeContext.shares_beast_host`), so a sibling added or removed by
a reload takes effect on the next read without rebuilding the probe or rewriting its
held state. Each DNS line is judged in log order against the state so far (this read's
newest accepted state line, else the held one): established skips it, as before;
unknown with a sibling skips it, and the feed stays unknown and is judged on MLAT;
unknown with no sibling, or closed, takes it as a closed line. The trade-off is
deliberate: with siblings, a host whose name never resolves reads unknown for ADS-B
out rather than down. A readsb connector FlightSite is not configured to watch can
still share the host; its DNS failure still closes a lone configured feed whose state
is unknown, and the log, which names no port, cannot tell the two apart.

The local pages all answer on the LAN (and through the owner's reverse proxy). piaware's
`status.json` is served at `:8081/status.json`, **outside** the `/skyaware/` path a
reverse proxy usually exposes. FR24 runs with `MLAT=no` deliberately. There is no
AeroDataBox container: ADSBx and AeroDataBox are both connectors inside ultrafeeder.

Two facts shape the decision. First, three of the five networks publish a usable HTTP
status document on the LAN and two do not — for OpenSky and for ADS-B out on the
ultrafeeder connectors, the **only** source is the container's log. Second, several
documents carry identities (a feeder key, a UUID, a user and site id, the receiver's
coordinates) that must never leave the backend.

### Options considered for the log-only feeds

| Option | Verdict |
|---|---|
| Mount the Docker Engine socket and read container logs / health over its HTTP API | **Chosen, opt-in** |
| Have the owner mount each feeder's log directory into FlightSite | Rejected: most of these images log to stdout only; there is no file to mount |
| Scrape each network's public website (e.g. adsbexchange.com/myip) | Rejected: sends the owner's identity off the LAN on a timer, fragile, and out of scope (roadmap slice 077) |
| Report those feeds as permanently unknown | Kept as the **default**: it is what an install without the socket shows |

## Decision

1. **HTTP status documents first.** Each feed is an entry in `feeders.entries` with a
   `kind`; the `readsb`, `piaware`, `fr24` and `ultrafeeder` (MLAT) kinds poll the
   status document the feeder already publishes, over the LAN, on `poll_interval_s`
   (default 15 s). One vendor module per kind is the only code that knows that vendor's
   vocabulary, and it redacts the fields in the table above at parse time — they never
   reach the model, the database, the API or the logs.
2. **The Docker socket is opt-in and off by default.** `feeders.docker_socket` names the
   socket path; only when it is set does FlightSite read container logs
   (`opensky_logs`, ultrafeeder ADS-B out) or container health (`docker_health`). It
   talks to the Engine API directly with `httpx` over the unix socket — two read
   endpoints, `GET /containers/{name}/json` and `GET /containers/{name}/logs` — and uses
   no Docker SDK. Without the socket those signals read observability `none` and state
   `unknown`, **never `down`**: FlightSite being unable to see a feed is not the feed
   failing.
3. **Stats URLs are owner-supplied secrets behind an internal redirect.** Per-network
   stats pages are addressed by identities (a FlightAware user and site id, an FR24
   sharing key, a UUID). FlightSite never builds such a URL; the owner pastes the full
   URL into `secrets.yaml` as `feeders.stats_urls.<name>`, typed `SecretStr`, masked
   everywhere secrets are masked. The page links to
   `GET /api/internal/feeders/{name}/stats-link`, which answers `302` to the stored URL
   (or `404`); the URL never appears in `/api/v1`, the DOM or the logs. FlightAware's own
   `site_url` is used the same way as a fallback, and never exposed.
4. **Placement.** The page is `/receiver/feeders`, a lazy sub-route reached from
   Receiver and from Health — not an eighth sidebar section (SPEC §10 amendment).
   Diagnostics gains a counts-only `feeders` section; any feeder `down` degrades the
   overall status but never takes it down (SPEC §67 amendment). Outages become
   `feeder_offline` (high) and `feeder_restored` (info) activity events.
5. **History is FlightSite's own.** A per-feeder state machine with a two-poll debounce
   records outage episodes (90-day retention) and samples (14-day retention) in two new
   tables (migration 0017), written through the process's single writer on their own
   short transactions — ADR-0008's discipline unchanged.

## Consequences

- **The socket is a trust boundary, and crossing it is the owner's decision.** Access
  to the Docker Engine socket is root-equivalent on most hosts: anything that can talk
  to it can start a privileged container that mounts the host filesystem. A read-only
  bind mount (`:ro`) does not change that — it prevents replacing the socket file, not
  sending requests through it — and the `group_add` that lets the unprivileged backend
  user open it grants the same power to that user. FlightSite only ever issues the two
  read requests above, but the capability is the socket's, not FlightSite's.
  `docs/SECURITY.md` §10 says so plainly, the default is off, and every signal that
  needs the socket degrades to `unknown` without it.
- **Nothing new leaves the network.** Every poll is to a LAN address the owner
  configured; the socket is local. The outbound list in `docs/ARCHITECTURE.md` gains no
  internet destination. The stats links are opened by the owner's browser, not fetched
  by FlightSite.
- **A second kind of secret, and the first mapping of secrets.** The secret walker
  (`flightsite.config.secret_field_paths`) now discovers `dict[str, SecretStr]` fields,
  so masking, `secrets.yaml` write-back, the mask-means-unchanged rule and diagnostics
  redaction cover every stats URL without a parallel list.
- **A log that logs nothing is not a source** (amended 2026-10-06, slice 101, issue
  #276). The ultrafeeder ADS-B-out signal is a *transition* — the last "established" or
  "disconnected" line — and a transition is the state only while the container keeps
  logging: readsb reconnects within seconds, and with ultrafeeder's `LOGLEVEL=error` or
  readsb's `--quiet` the reconnection is never logged. The owner's receiver showed two
  feeds offline for hours on the strength of a log that had been silent for a month. So
  the probe also watches the newest line of *any* kind; after an hour without one the
  last transition is withheld either way (`adsb_out.connected: null`, a message naming
  the silence), the feeder is judged on MLAT, and a newer transition is honoured as
  soon as it appears. Every transition acted on is written to the backend log with its
  timestamp and text, so a false outage can be explained after the fact.
- **A healthy link is not data on it** (amendment of 2026-11-28, slice 107, issue
  [#290](https://github.com/stevenpickles/flightsite/issues/290); **Accepted**, Fable
  decision, 2026-11-29). In the 18 h 41 m decoder outage of 2026-11-27 (ADR-0018), the
  decoder produced nothing, yet piaware read `up`. Every light was green, its radio
  light included, and the probe reads `up` only then. OpenSky's statistics block kept
  saying "currently online". Both judge their link to the network, not the data on
  it. So:
  1. **The overlay.** The decoder can be **down** in two ways: the ingest connection
     health that `receiver_offline` and the `decoder_down` self-alert read reports
     down, or a `readsb` feeder is committed `down`. It can also be **silent**: a
     `readsb` feeder reads `degraded` with zero messages in the last minute. While
     the decoder is either, every feeder whose kind forwards the local decoder's data
     (`piaware`, `fr24`, `ultrafeeder`, `opensky_logs`) and whose committed state is
     `up` or `degraded` carries a **`not_sending`** overlay with the reason and when
     it began. The other kinds are left alone: `readsb` is the decoder itself, and
     `docker_health` and `link_only` say nothing about what a container forwards.
  2. **Debounced.** The decoder condition must hold across polls for 60 s before any
     overlay is set. That is longer than a decoder restart (the watchdog's
     `docker restart -t 20`) and longer than one quiet minute. Once set, the overlay
     is dated from the first poll that saw the condition, like a `down` episode's
     first failing poll, and it clears at once on recovery. An ingest health that has
     never connected (the default before the first poll, or a decoder URL that never
     answered) is no evidence.
  3. **Vetoed by a live receiver.** The ingest reading is not used when a `readsb`
     feeder answered the same poll, reads `up`, has a status no older than 60 s and
     decoded messages. A fault on FlightSite's own link to the decoder is not the
     decoder failing to feed the networks.
  4. **A probe's own evidence** (`no_data_sent`, best effort): OpenSky's cumulative
     `bytes sent` unchanged between two different statistics blocks at least 5 min
     apart while online. Two assumptions behind it are read from the log format and
     not verified against a log captured in a real outage: that the count is
     cumulative, and that the feeder sends no keepalive bytes while it has nothing to
     forward. Its `bytes sent (rate)` figure is not used, because its averaging window
     is not documented. piaware publishes no sent-data counter, and its radio light
     stayed green throughout the incident, so piaware is judged on the decoder alone.
  5. **An overlay, not a fifth state.** `state` keeps meaning "what the feeder's own
     status says", so the API change is additive: `not_sending` on each feeder, and a
     `not_sending` count in diagnostics. A feeder is never shown `down` on
     FlightSite's inference; "offline" stays reserved for positive evidence from the
     feeder's own source. The overlay opens no episode, sends no `feeder_offline`
     event and leaves the overall status alone. The outage behind it is the
     decoder's, and that outage is already recorded, debounced and announced once:
     one cause, one alert, the rule slice 088's self-alerts follow. The overlay is
     never set on `down` or `unknown`, where offline and unseen already say more. The
     UI shows it as *Not sending*, with its own word and icon in the warning tone,
     never colour alone.
  6. **A dead dongle behind a serving decoder needs a `readsb` entry.** When the dongle
     dies but readsb keeps serving empty documents, the ingest connection stays
     `connected`. Only a configured `readsb` feeder entry, reading `degraded` with no
     messages, sees that case. An install without one detects only a decoder that
     stops answering.

  **Accepted known limits.**
  - **History.** Episodes, samples and `availability_pct` still count a not-sending
    span as up.
  - **OpenSky.** The `no_data_sent` heuristic is best effort (point 4).
- **Which feeders depend on the local decoder is configurable** (amendment of
  2026-11-29, slice 118, issue
  [#320](https://github.com/stevenpickles/flightsite/issues/320); **Accepted**, Fable
  decision). This replaces the "fixed dependency list" limit accepted on 2026-11-28,
  under which a piaware with its own dongle was misjudged as not sending while the
  shared decoder was down.
  1. **An optional per-entry override.** `feeders.entries[].uses_local_decoder` is a
     boolean. When set it decides whether the decoder overlay of point 1 above applies
     to that entry; when absent or `null` the by-kind default of the 2026-11-28
     amendment holds (`piaware`, `fr24`, `ultrafeeder` and `opensky_logs` depend on the
     decoder; the rest do not). A config without the key behaves exactly as before.
  2. **`true` is rejected where the overlay could never apply.** For `readsb` (the
     decoder itself) and `link_only` (which never reaches a sending state) a `true` is
     a validation error on that field, rather than a silent no-op. `docker_health`
     accepts `true`: it is the way to mark a forwarder watched only by container
     health (adsb.lol, planefinder) as decoder-fed. `false` is accepted everywhere.
  3. **One decision point.** The service reads the override and the by-kind default
     through one helper, `feeder_uses_local_decoder`. It hot-applies on a Settings
     save with the rest of the entry, like every other entry field.
  4. **A probe's own evidence is unaffected.** The override only gates the
     decoder-derived overlay; an OpenSky `no_data_sent` reading still applies to its
     entry whatever the override says.
- **Vendor formats will drift.** Each parser is isolated in its own module and tested
  against captured fixtures; a document that stops parsing is a failed poll
  (`feeder_poll_failures`, the `feeders` recent-error category), then `down` after the
  debounce — visible, not silent.
- **Reverse proxies.** The feeder `url`s are backend-side LAN addresses; the `web_url`s
  and local pages are browser-side links and may be proxy URLs. The two are configured
  separately for exactly that reason.
- **Demo mode** ships scripted probes for every kind (with a recurring FR24 outage) so
  the page, the timeline and the activity events have something to show with no feeder
  on the network; it never touches the socket.
