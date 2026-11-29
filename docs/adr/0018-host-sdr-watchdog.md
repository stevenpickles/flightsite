# ADR-0018: Ultrafeeder hot-plug and an optional host-side SDR watchdog

**Status:** Accepted (2026-11-28; owner decision recorded in the SPEC §11 amendment of
the same date, implemented in slice 103, issue
[#289](https://github.com/stevenpickles/flightsite/issues/289); amended the same day
with the restart after a dongle reappearance, decision 5, after the bias-tee finding.
Decision 8, slice 105's hardening, accepted 2026-11-29 (Fable decision on the review of
PR #319).)

## Context

On 2026-11-27 at 17:52 UTC the owner's RTL-SDR dongle on fermi.local dropped off the USB
bus (a ~17 s burst of `error -71`, EPROTO) and re-enumerated with a new device number.
The decoder produced **zero messages for 18 h 41 m**, until the ultrafeeder container
was restarted by hand; readsb then opened the dongle within seconds, and the feeders
(fr24, piaware, OpenSky) recovered by themselves without a restart. FlightSite saw the
outage — `receiver_offline`, then the `decoder_down` self-alert — but nothing acted on it.

The *duration* had a software cause. The decoder stack's compose file mapped USB with
`devices: - /dev/bus/usb:/dev/bus/usb`. Docker resolves that list once, at container
start: it creates only the nodes present then in the container's private `/dev` and
allows only those in the device cgroup. The re-enumerated node (`001/016`, later
`001/027`) never appeared inside the container, so readsb's own 15 s retry loop failed
forever with `rtlsdr: error querying device #0`. The *flap* itself is electrical
(`get_throttled=0x0` rules out supply undervoltage; cable, port, heat and hub remain);
software can make a flap cheap, not make it stop.

SPEC §11 draws the boundary: FlightSite does not decode RF itself; it consumes an
existing decoder over HTTP/JSON. The decoder stack — ultrafeeder, its compose file and
its `.env` with the feeder keys — is the owner's, not FlightSite's. Whatever fixes this
must not turn FlightSite into the decoder's manager, and must not give the FlightSite
containers any power over the host. The full analysis, budgets and hardware test are in
[docs/design/103-sdr-watchdog.md](../design/103-sdr-watchdog.md).

### Options considered

| Option | Verdict |
|---|---|
| **Layer 0:** bind-mount `/dev/bus/usb` with `device_cgroup_rules: ["c 189:* rwm"]` instead of `devices:` | **Chosen, documented** — upstream's own recommendation; readsb reopens the new node by itself (but the container's start-up init, e.g. the bias tee, does not re-run) |
| **Layer 1:** a udev rule that "kicks" a oneshot unit on re-enumeration | Rejected: saves at most one 5 s tick while settle and grace dominate; a 9-event flap burst trips the oneshot's start limit; `power/control` is already `on` |
| **Layer 2:** a host watchdog that restarts the decoder container when it stops processing samples | **Chosen, optional** — the backstop for a missing or stale layer 0 |
| USB escalations (dongle `authorized` toggle, port `disable` cycle, root-hub rescan) | Rejected for this slice: no evidence a container restart is ever insufficient, and they act on the host's USB tree; an opt-in follow-up if that evidence appears (issue [#292](https://github.com/stevenpickles/flightsite/issues/292)) |
| Restart feeder containers too | Rejected: their healthchecks have 600 s / 2 h start periods, and in the incident they recovered within 20 s of the decoder unaided |
| Let FlightSite's backend restart the decoder (it already has an opt-in Docker socket, ADR-0017) | Rejected: makes FlightSite the decoder's manager (SPEC §11) and turns ADR-0017's read-only use of the socket into a write |

## Decision

1. **Layer 0 is documented, not applied.** The repository ships
   `deploy/sdr-watchdog/compose.ultrafeeder.example.yaml`, a snippet the owner merges
   into the ultrafeeder service of their own decoder stack: drop `devices:`, add
   `device_cgroup_rules: ["c 189:* rwm"]` and the volume `/dev/bus/usb:/dev/bus/usb`,
   then `docker compose up -d ultrafeeder` (a recreate; `restart` keeps the old device
   configuration). It is the docker-adsb-ultrafeeder README's own hot-plug
   configuration; the `devices:` line was the deviation. Nothing in FlightSite applies
   it.
2. **The watchdog is optional and separately installed.** `deploy/sdr-watchdog/` is a
   Python package, `sdr_watchdog`, that uses the **standard library only** and runs on
   the host's **system python 3.11+** (Debian 12 / 13) as `python3 -P -s -m sdr_watchdog`,
   with `PYTHONPATH=/opt/flightsite-sdr-watchdog`. It sits deliberately outside the
   pinned backend stack (Python 3.12 + uv, FastAPI, SQLAlchemy): it is not part of any
   FlightSite image, has no runtime dependencies to install, and uv is used only for its
   development tooling and CI. It is installed from a tagged checkout by
   `deploy/sdr-watchdog/install.sh` and removed by `uninstall.sh`.
3. **It runs as a root systemd service and has exactly one action.**
   `flightsite-sdr-watchdog.service` (`Type=notify`, `WatchdogSec=90`,
   `Restart=always`) observes every 5 s and, when the rule below holds, runs
   `docker restart -t 20 <decoder>` via argv on the **one configured decoder container**
   (`SDRWD_DECODER_CONTAINER`, default `ultrafeeder`). It never starts a stopped
   container, never acts on a missing one, never reboots the host and never touches USB
   devices.
4. **When it acts.** A restart needs all of: the decoder container exists and is
   running; the decoder is not live (readsb `stats.json` has not *advanced* for
   `SDRWD_LIVENESS_WINDOW_S`, default 30 s — an advance is a new document whose `now`
   grew and whose non-zero `total.local.samples_processed` changed, so quiet airspace
   is not a dead decoder and a counter reset by readsb's own recovery counts as live);
   the container is not paused and not restarting (Docker's own restart policy);
   the dongle is present, matched by vendor/product (and serial if set, never by port
   path), unambiguous, and has been settled for `SETTLE_S + DECODER_GRACE_S`
   (8 s + 40 s, giving readsb's own retry loop its chance first); the watchdog and the
   container are past a 120 s startup grace; the 60 s verify window after the
   previous attempt has passed; backoff (30 s doubling to 30 min, reset
   only after 10 min continuously live counted from the latest attempt at the
   earliest, and not while a reappearance restart is pending) and an hourly budget
   (6) allow it. Every timer
   uses the monotonic clock. Backoff and budget are persisted to
   `/run/flightsite-sdr-watchdog/state.json` **before** acting, tagged with the kernel
   `boot_id`, so a crash-looping watchdog cannot reset them.
5. **After a dongle reappearance it restarts once, by default** (owner decision
   2026-11-28). ultrafeeder enables the RTL-SDR bias tee, which powers an LNA over
   the coax, only in a container-start init script; a power-losing replug resets it
   and layer 0 lets readsb reopen the dongle without that init re-running, so samples
   advance with the LNA unpowered (fermi: 0 messages for 49 min). With
   `SDRWD_RESTART_ON_REAPPEARANCE=1` (default), a reappearance (absent→present or a
   changed sysfs path/bus/device number; never the first sighting at start) that
   stays present and unambiguous for `SDRWD_SETTLE_S` restarts the decoder once
   (`reason=reappeared`), whether or not it reads live. Every gate of decision 4
   except liveness and the decoder grace applies, sharing the budget and backoff
   (liveness for the backoff reset counted from the attempt, so a dongle
   re-enumerating every minute escalates to the 30 min cap; the cost is that such
   failures can delay a later `not_live` restart by up to verify + backoff). A
   pending restart is cleared by an observed container start with the dongle present
   (that start re-ran the init); otherwise it stays pending (persisted in
   `state.json`) and is retried when the gate opens; the watchdog never
   `docker start`s a container for it. On fermi none of four ultrafeeder restarts
   re-enumerated the dongle (kernel log, 2026-11-28); if a restart ever did, startup
   grace, backoff and the hourly budget bound it. `0` keeps pure layer-0
   self-recovery and drops a saved pending restart.
6. **Feeders are observed, never acted on.** Feeder containers
   (`SDRWD_FEEDER_CONTAINERS`) are inspected and their health transitions logged.
7. **FlightSite itself is unchanged.** No FlightSite container, API, database table or
   image changes; FlightSite does not read the watchdog's state (a Health card for it is
   issue [#291](https://github.com/stevenpickles/flightsite/issues/291)).
   *Amended 2026-11-28, slice 107, issue #291 — **Accepted**, Fable decision,
   2026-11-29:* FlightSite may **read** the watchdog's `status.json`, and
   nothing else, through an **opt-in, read-only** bind mount of
   `/run/flightsite-sdr-watchdog` into the backend container — commented out in
   `compose.yaml` by default, so an install without the watchdog is untouched and
   `dev`'s demo stack needs no host directory. The directory is mounted, not the file,
   because the watchdog replaces the file atomically each tick. The backend's reader
   interprets `status.json` version 1 only, ignores unknown fields (so additions in
   later slices do not break it), publishes an allowlisted subset as diagnostics'
   `sdr_watchdog` section (never the dongle's device path) and dates the document by
   the file's mtime, since the watchdog's own timestamps are monotonic; a document older
   than 300 s (above a tick's worst case of an ~80 s observe plus an ~80 s restart) reads
   `stale`. It reads slice 105's optional top-level `armed` flag when present. The
   section never moves the overall health status. The watchdog itself, its unit and its files are
   unchanged; the mount gives FlightSite no write path to the watchdog or the decoder,
   and `state.json` (mode `0600`, root) stays unreadable to the backend user.
8. **Hardening (slice 105, accepted 2026-11-29, Fable decision; design
   [105-sdr-watchdog-hardening.md](../design/105-sdr-watchdog-hardening.md)).**
   (a) *Arming gate* (#294): no restart until a stats.json advance has been seen for
   the configured stats URL on this host, recorded durably in
   `/var/lib/flightsite-sdr-watchdog/armed.json` (systemd `StateDirectory=`), so a wrong
   `SDRWD_STATS_URL` cannot restart a healthy decoder while a reboot mid-outage still
   acts. (b) *One guarded `docker start`* (#296), the only exception to decision 3's
   "never starts a stopped container": on Docker 29.9.3 the daemon completed every
   restart whose client was killed (7/7, CLI and Engine API), but Docker 24–28 was not
   tested. So when the watchdog's **own** restart leaves the decoder existing, not
   running and with the `StartedAt` it had before that restart, the watchdog runs
   `docker start` on it once. It decides on the first observation after
   `docker restart` returned with the daemon's answer (any exit code); only when the
   client got no answer (timeout, or the watchdog died during the call) does it wait
   until 45 s after the restart was issued for the stop phase to end; such a check
   expires 45 s after the call returned, or, loaded from `state.json` across a
   watchdog restart, 90 s after issue. An answered check is dropped if that first
   observation fails (Docker unreachable, a failed tick). A decoder seen running
   after the restart's answer, started by anything after it, or missing, is never
   started. The remaining window in which an operator's `docker stop` could be undone
   is therefore: between `docker restart` returning and the next observation (about
   one tick), or, for an unanswered restart, during the call and until the first
   observation that sees the decoder (at most 45 s after the call returned; 90 s
   after issue across a watchdog restart); both are logged (`restart_incomplete`).
   (c) One slot of the hourly budget is reserved for a
   dead decoder (#298). (d) The measured stats.json cadence is warned about above half
   the liveness window and blocks dead-decoder restarts above the window (#297).
   Samples are cross-checked against the monotonic clock and age out when documents
   stop, and `SDRWD_TICK_S` must be at most half the liveness window.
   (e) ambiguous → single without an earlier unambiguous sighting (and without an
   absence before it) is a first sighting (#299). (f) One `docker inspect` per tick
   for all containers, matched by name, or by id prefix for a value of 12–64 hex
   digits (#295).

## Consequences

- **Layer 0 widens the decoder container's device access.** `c 189:* rwm` lets the
  ultrafeeder container open **every USB character device present now or plugged in
  later**, not just the SDR. That is the price of hot-plug and the owner accepts it
  knowingly when applying the snippet; `docs/SECURITY.md` §11 says so. A residual case
  remains: if the USB controller itself is torn down and rebound, the bind mount can go
  stale — the watchdog's restart covers it.
- **Layer 0 alone does not re-run the container's init.** Bias-tee setups
  (`READSB_ENABLE_BIASTEE`) lose their LNA after a power-losing replug: samples
  advance, so liveness looks fine, but almost nothing is decoded. The watchdog
  therefore restarts the decoder after a reappearance by default, at the cost of one
  container restart (≈ 20 s of decoding) per settled reappearance, inside the same
  hourly budget. A layer-0-only install with a bias tee needs a manual restart after
  every such replug; INSTALL.md and the compose snippet say so. Setups without a
  bias tee can set `SDRWD_RESTART_ON_REAPPEARANCE=0`.
- **The watchdog holds root-equivalent power.** It runs as root and talks to the Docker
  socket, which on most hosts is equivalent to root (ADR-0017). It uses that power for
  three commands only — `docker inspect`, `docker restart` and the guarded follow-up
  `docker start` of decision 8 — on names from its own
  config file, validated against `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` — but the
  capability is the socket's. The unit is hardened so that a bug can touch little else:
  `ProtectSystem=strict` (only its runtime directory is writable), `ProtectHome`,
  `PrivateTmp`, `PrivateDevices`, `NoNewPrivileges`, `RestrictAddressFamilies=AF_UNIX
  AF_INET AF_INET6`, kernel/clock/hostname/cgroup protections and `RestrictNamespaces`.
  Every subprocess and HTTP call has a timeout.
- **It never reads the decoder stack's secrets.** It reads sysfs, the readsb stats URL
  (the only network peer, `127.0.0.1:8080` by default; environment proxies ignored) and
  its own `/etc/flightsite/sdr-watchdog.env`, which holds no secrets. It never reads or
  edits the decoder stack's compose file or `.env`, and sends nothing off the host.
- **Budgets.** Decoder producing again ≤ 30 s after the dongle settles with layer 0, and
  ≤ 90 s with the watchdog alone; both measured on fermi and recorded in the design
  note before merge.
- **Maintenance needs a pause.** The watchdog never starts a container that was stopped
  deliberately (nor one that is paused), and with the dongle unplugged it only skips
  (`absent`); but it would restart a running decoder whose SDR is held by another
  process, or whose readsb was stopped on purpose inside a running container, while
  someone is debugging. The documented pause is
  `systemctl stop flightsite-sdr-watchdog` (and `start` afterwards); `SDRWD_DRY_RUN=1`
  runs it observe-only.
- **Limits.** One decoder container per host; a network-only decoder (no local SDR) is
  unsupported, because liveness is the local sample counter.
- **A second toolchain in the repository.** `deploy/sdr-watchdog/` has its own
  `pyproject.toml` (ruff, mypy strict, pytest, target Python 3.11) and its own CI
  workflow, `host-tools`, which runs on Python 3.11 and 3.13 plus shellcheck on the
  install scripts. It shares no code with the backend.
- **Software does not stop the flaps.** The README leads with the hardware suspects
  (cable, port, power, heat, ferrite); the watchdog only makes each flap cost seconds.
