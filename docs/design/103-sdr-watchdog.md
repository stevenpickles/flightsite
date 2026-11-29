# Slice 103 — SDR dongle disconnect/reconnect hardening (host watchdog)

Status: **implemented design** — plan v2 + Fable review (APPROVE WITH CHANGES, 14
required changes), amended after the §6.1 hardware results, the two code reviews, the
adversarial review and the bias-tee finding (§3 "Reappearance restart"), 2026-11-28. This document is design rationale and is **not canonical**: slice scope
and status live in `planning/roadmap.yaml` (SPEC §92), the decision in ADR-0018.

**Superseded in part by slice 105** ([105-sdr-watchdog-hardening.md](105-sdr-watchdog-hardening.md)):
arming gate, one guarded `docker start` after an incomplete own restart, a budget slot
reserved for a dead decoder, stats-cadence check, ambiguous→single as a first sighting,
one `docker inspect` per tick, `SDRWD_DATA_DIR`. Where §3–§4 below disagree with it,
the 105 note is current.

## 1. Incident (fermi.local, 2026-11-27/28)

| UTC | Event |
|---|---|
| 11-27 17:52:08 | RTL2838 on `usb 1-1` drops off the bus; ~17 s of flapping with `error -71`, re-enumerates as device #16 |
| 11-27 17:52:15 | FlightSite `receiver_offline` (aircraft.json HTTP 404); 17:57:22 `decoder_down` self-alert |
| 11-27 17:52:37 → 11-28 12:34:18 | Message rate 0 for **18 h 41 m** |
| 11-28 12:31:04 | Second flap burst, settles as device #27 |
| 11-28 12:33:55 | Ultrafeeder container restarted by hand → readsb opens the dongle in seconds |
| 11-28 12:34:14 | fr24 / piaware / opensky recover on their own (no restart needed) |

Root cause of the *duration*: ultrafeeder runs with `devices: - /dev/bus/usb:/dev/bus/usb`.
Docker resolves that to the nodes present at container start, creates only those in the
container's private `/dev`, and allows only them in the device cgroup. The re-enumerated
dongle's new node (`001/016`, later `001/027`) never appeared, so readsb's 15 s restart
loop failed forever with `rtlsdr: error querying device #0`. In the container: only
`001/001` and the stale `001/002`.

Root cause of the *flap* is electrical (`-71` = EPROTO); `get_throttled=0x0` rules out
supply undervoltage. Cable / port / heat / hub are the suspects (README leads with them).
Software makes each flap cost seconds instead of hours; it does not stop flaps.

## 2. Goal and budgets

Decoder producing again **≤ 30 s after the dongle settles** with layer 0 alone (no bias
tee), **≤ 90 s** with the watchdog's reappearance restart, **≤ 90 s** with the watchdog
alone (layer 0 absent or stale). Feeders follow the decoder unaided (observed,
not enforced). No host reboots, no restart storms, no action on a deliberately stopped
container.

## 3. Design

### Layer 0 — prevention (compose change; the real fix)
Upstream's own recommendation (docker-adsb-ultrafeeder README and sample compose, which
state it "will automatically recover if you 'hot plug' your dongle"); fermi's `devices:`
line is the deviation:

```yaml
  ultrafeeder:
    # devices: …            # REMOVE — snapshots device nodes at container start
    device_cgroup_rules:
      - "c 189:* rwm"       # USB character devices (major 189), any minor
    volumes:
      - /dev/bus/usb:/dev/bus/usb
```
Applying needs `docker compose up -d ultrafeeder` (a recreate; `restart` is not enough).
No `/run/udev` is needed (readsb enumerates via the host sysfs the container already sees).
Security note (ADR-0018, SECURITY.md): the rule grants the container every present and
future USB device node. Residual case for the watchdog: a teardown of the whole
`/dev/bus/usb` tree (controller rebind) can leave the bind stale.

**Gate:** layer 0 is applied and measured on fermi (owner-approved, §6) before the
watchdog's thresholds are frozen; results recorded in §6.

### Layer 1 — cut
No udev rule, no kick unit (review: a kick saves ≤ one tick while settle + grace dominate;
a 9-event burst trips the oneshot's start limit; `power/control` is already `on`). The
watchdog ticks every 5 s instead. In-process netlink uevents are a possible later
refinement, not in this slice.

### Layer 2 — the watchdog (backstop)
Python **3.11+ stdlib only** (Debian 12 system python; CI also runs 3.13 for trixie),
package `sdr_watchdog`, run as `python3 -P -s -m sdr_watchdog` by
`flightsite-sdr-watchdog.service` (root; `Type=notify`, `WatchdogSec=90`, pinged before a restart too). A pure policy
function `decide(obs, state, cfg, now_mono) -> (actions, state')` with thin adapters
(sysfs, HTTP, docker CLI, clock, state store) injected, so all policy is tested with fakes.

**All policy timers use `time.monotonic()`** (CLOCK_MONOTONIC: system-wide, survives
service restarts within a boot). No wall-clock age comparisons anywhere.

Each tick (`SDRWD_TICK_S`, default 5 s):

1. **Observe**
   - *Dongle*: scan `$SDRWD_SYSFS_ROOT/bus/usb/devices/*` for `idVendor`/`idProduct`
     (and `serial` if configured). Record sysfs name, busnum, devnum. A changed
     (busnum, devnum) or absent→present is a **(re)appearance** and stamps
     `dongle_seen_mono`. Matching is by VID/PID/serial, **never by port path**.
     More than one match with no serial configured → `dongle_ambiguous`; no action.
   - *Decoder liveness*: `GET $SDRWD_STATS_URL` (readsb `stats.json`, rewritten ~10 s).
     An observation **advances** when, against the previous *distinct* document,
     `now` grew and `total.local.samples_processed` is non-zero and changed — grew,
     or was reset by a readsb restart that is already processing again (amended
     after the fermi hardware test, §6: readsb's own loop reopened the dongle and
     its first document carried fresh counters, 70.1M → 24.7M; the v2 rule "both
     grew" would have restarted a decoder that had just recovered). The decoder is **live**
     while the last advance is within `SDRWD_LIVENESS_WINDOW_S` (≥ 25, default 30).
     Traffic-independent: quiet airspace keeps samples advancing. HTTP error,
     timeout, malformed JSON, missing keys = no advance. A network-only (no local SDR)
     decoder is unsupported (documented).
   - *Containers*: `docker inspect --type container` (argv only, timeout; a same-named
     image or volume reads as missing) of the decoder first, then
     each feeder: exists, `State.Running`, `State.Paused`, `State.Restarting`,
     `State.StartedAt`, health status. A changed `StartedAt` stamps
     `container_started_mono` (monotonic, observed). Docker unreachable for the
     decoder → `docker_unreachable`, no action this tick; a feeder that cannot be
     inspected is health `unknown` and does not affect the decoder decision.

2. **Decide** — a restart has one of two triggers, its `reason`: `not_live` (the
   dead-decoder rule below) and `reappeared` ("Reappearance restart" at the end of
   this step). `not_live` is due only when **all** hold:
   - decoder container exists and `State.Running` is true (never starts a stopped one);
   - decoder not live (no advance for `LIVENESS_WINDOW_S`);
   - dongle present, unambiguous, and `now - dongle_seen_mono ≥ SETTLE_S + DECODER_GRACE_S`
     (8 + 40 s: the burst is over and readsb's own 15 s loop plus its first ~10 s
     stats write had their chance — measured 26 s from settle on fermi, §6);
   - `now - max(watchdog_start_mono, container_started_mono) ≥ STARTUP_GRACE_S` (120 s);
   - backoff elapsed and hourly budget not exhausted.

   Otherwise log *why not* once per change of reason or trigger
   (`decoder_restart_skipped reason=… trigger=not_live|reappeared`).
   Dongle absent → nothing to restart; one `dongle_absent` line, keep observing.
   After a restart, `RESTART_VERIFY_S` (60 s) must pass before the next attempt is even
   considered; repeated failures double backoff `BACKOFF_INITIAL_S` (30 s) → cap
   `BACKOFF_MAX_S` (1800 s). In practice the watchdog's own restart changes
   `StartedAt` and so re-arms the 120 s startup grace: successive attempts on a decoder
   that stays dead are ≥ ~145 s apart (grace + the restart's duration; observed by
   probe at 120, 270, 420 … s), not "verify 60 s + backoff 30 s", until the doubling
   backoff exceeds that and dominates. Backoff and failure count reset only after the decoder has
   been **continuously live** for `BACKOFF_RESET_LIVE_S` (600 s), counted from the latest
   attempt at the earliest, and never while a reappearance restart is pending (below). Hourly budget
   `BUDGET_PER_HOUR` (6) over a sliding monotonic hour; exhausted → `budget_exhausted`
   once, keep observing.
   **No USB escalations** (dongle `authorized`, port `disable`, root-hub rescans): cut;
   follow-up issue, opt-in, only if a restart is ever shown insufficient.
   **Feeders: observe and log health transitions only; never restarted** (their
   healthchecks are 600 s / 2 h start periods — acting on them would have needlessly
   restarted feeders that recovered in 20 s).

   **Reappearance restart** (`SDRWD_RESTART_ON_REAPPEARANCE`, default `1`; owner
   decision 2026-11-28 after a hardware finding on fermi). ultrafeeder enables the
   RTL-SDR bias tee — which powers an LNA such as a SAWbird+ over the coax — only in
   a container-start init script (`/etc/s6-overlay/scripts/09-rtlsdr-biastee-init` →
   `rtl_biast -b 1`); readsb itself never touches it. A physical unplug, or any re-enumeration that loses power, resets the bias tee to
   off. With layer 0, readsb reopens the re-enumerated dongle *without* a container
   restart, so the init never re-runs: samples keep advancing (the watchdog reads
   live) but there is no signal — fermi decoded 0 messages for 49 min (RSSI −40 dB,
   the noise floor) until a manual `docker compose restart ultrafeeder`. (A port
   `disable` does not cut VBUS on the Pi 5, which is why cases (a)–(c) in §6.1 did
   not show it.) Therefore:
   - A **reappearance** — absent→present, or a changed (sysfs, busnum, devnum); never
     the first sighting at watchdog start — sets a **pending** flag (persisted in
     `state.json`, §4.4). A further reappearance while pending re-arms the settle
     and stays one restart.
   - Once the dongle has stayed present and unambiguous for `SETTLE_S` (8 s; no
     decoder grace — this is not about readsb's retry loop), the decoder is
     restarted **once** for it (`decoder_restart reason=reappeared`), whatever its
     liveness.
   - Every other gate applies unchanged: container running (never started), not
     paused or restarting, Docker reachable, startup grace, verify window, backoff,
     budget, no stop request. While one blocks, the skip is logged with
     `trigger=reappeared` and the flag stays pending until the gate opens; the
     watchdog never `docker start`s a container to serve it.
   - The flag clears when the restart is issued (in dry-run: simulated), or when a
     container start is observed (a new `StartedAt`) while the dongle is present and
     unambiguous, in a tick without a further reappearance: that start re-ran the
     init (an owner's `docker compose restart ultrafeeder`, a `docker start` after a
     stop), so no watchdog restart follows. A start while the dongle is absent or
     ambiguous keeps it pending; any later re-enumeration sets it again. With the
     setting `0` it is never set, and a flag loaded from `state.json` is dropped on
     the first tick.
   - It shares `actions`, `failures` and backoff with `not_live`. Failures and backoff
     reset only once the decoder has been live for `BACKOFF_RESET_LIVE_S`, counted
     from the later of its becoming live and the latest attempt (a decoder that
     stayed live across a short restart was live before it, which proves nothing
     about the attempt), and only while no reappearance restart is pending. A dongle
     re-enumerating every minute therefore escalates 30 s → 1800 s and settles at
     about two restarts an hour instead of the hourly budget. The cost: failures
     accumulated this way can delay a later genuine `not_live` restart by up to
     `RESTART_VERIFY_S` + the current backoff (≤ 60 + 1800 s).
     When both triggers are due in one tick there is one restart, `reason=reappeared`.
   - On fermi none of four ultrafeeder restarts re-enumerated the dongle (kernel log,
     2026-11-28); if a restart ever did, startup grace, backoff and the hourly budget
     bound it.

   With `0` the behaviour is pure layer-0 self-recovery, as before: for setups
   without a bias tee/LNA that prefer no restart while samples advance.

3. **Act / persist / report**
   - `docker restart -t 20 <decoder>` via argv, subprocess timeout 60 s. Every
     subprocess and HTTP call has a timeout.
   - Action history + backoff persisted atomically (write temp, `os.replace`) to
     `$SDRWD_STATE_DIR/state.json` **before** acting, tagged with the kernel `boot_id`
     (state from another boot is discarded). Loaded at start, so a crash-looping
     watchdog cannot reset its budget. Unit has `RuntimeDirectoryPreserve=yes`,
     `RestartSec=10`.
   - `status.json` (same dir) for humans: last observation summary, last action, budget left.
   - Journal: one logfmt line per state change / action on stdout.
   - `sd_notify` READY=1 at start, WATCHDOG=1 after each observe, after each completed
     tick and before a restart (stdlib `AF_UNIX` datagram to `$NOTIFY_SOCKET`; no-op
     when unset). The longest gap is one observe (HTTP timeout ≤ 30 s + 10 s × (decoder
     + ≤ 4 feeders) ≤ 80 s) or one restart (≤ 80 s), under `WatchdogSec=90`.
   - A stop request (SIGTERM/SIGINT) is a plain flag plus `signal.set_wakeup_fd`; it is
     checked before the first tick and before every restart, so a stop that lands
     during observe/decide never starts a `docker restart` (`reason=stopping`).
   - An unexpected exception while observing/deciding is logged as `tick_error` and
     the loop continues; after 12 consecutive failed ticks (≈ 1 min at the default
     tick; a constant, not an `SDRWD_*` setting) it logs `stop reason=error
     error=<Type> consecutive=12` and exits 1, so systemd restarts it instead of a
     silently disabled watchdog petting `WATCHDOG=1` (the persisted state keeps the
     budget; a successful tick resets the count). Failing to read `boot_id` or to write `state.json` /
     `status.json` stays fatal (exit 1).

## 4. Interfaces (fixed before fan-out)

### 4.1 Environment (`/etc/flightsite/sdr-watchdog.env`, systemd `EnvironmentFile`)

| Variable | Default | Unit / validation |
|---|---|---|
| `SDRWD_DECODER_CONTAINER` | `ultrafeeder` | `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` |
| `SDRWD_FEEDER_CONTAINERS` | `piaware,fr24,opensky` | comma list, each as above, ≤ 4 names; empty allowed |
| `SDRWD_STATS_URL` | `http://127.0.0.1:8080/data/stats.json` | `http://` or `https://` URL, no userinfo; redirects not followed |
| `SDRWD_USB_VID` | `0bda` | `^[0-9a-f]{4}$` (lower-cased on read) |
| `SDRWD_USB_PID` | `2838` | `^[0-9a-f]{4}$` |
| `SDRWD_USB_SERIAL` | *(empty)* | ≤ 64 printable chars; empty = match any |
| `SDRWD_TICK_S` | `5` | s, 1–30 |
| `SDRWD_LIVENESS_WINDOW_S` | `30` | s, 25–600 |
| `SDRWD_SETTLE_S` | `8` | s, 0–120 |
| `SDRWD_DECODER_GRACE_S` | `40` | s, 0–600 (was 20 in plan v2; raised after §6) |
| `SDRWD_STARTUP_GRACE_S` | `120` | s, 0–3600 |
| `SDRWD_RESTART_VERIFY_S` | `60` | s, 10–600 |
| `SDRWD_BACKOFF_INITIAL_S` | `30` | s, 1–3600 |
| `SDRWD_BACKOFF_MAX_S` | `1800` | s, ≥ initial, ≤ 86400 |
| `SDRWD_BACKOFF_RESET_LIVE_S` | `600` | s, 60–86400 |
| `SDRWD_BUDGET_PER_HOUR` | `6` | count, 1–60 |
| `SDRWD_RESTART_ON_REAPPEARANCE` | `1` | `0`/`1` — restart the decoder once after each settled dongle reappearance, so the container's init (bias tee) re-runs (§3) |
| `SDRWD_DRY_RUN` | `0` | `0`/`1` — decide and log, never act |
| `SDRWD_STATE_DIR` | `/run/flightsite-sdr-watchdog` | absolute path |
| `SDRWD_SYSFS_ROOT` | `/sys` | absolute path (tests) |
| `SDRWD_DOCKER` | `/usr/bin/docker` | absolute path |
| `SDRWD_HTTP_TIMEOUT_S` | `3` | s, 1–30 |
| `SDRWD_DOCKER_TIMEOUT_S` | `60` | s, 5–80 (restart call; inspect uses 10; under `WatchdogSec=90`) |

Unknown `SDRWD_*` variables are a config error (catches typos).

### 4.2 CLI (`python3 -m sdr_watchdog [flags]`)
`--once` one tick, print the observation and decision as JSON, exit · `--dry-run`
(overrides env) · `--check-config` validate and print the effective config (no secrets
exist in it), exit. Exit codes: `0` ok, `2` config error, `1` unexpected runtime error
(systemd restarts it).

### 4.3 Journal events (logfmt: `event=<name> key=value …`)
`start` · `config` · `stop` · `dongle_present` (sysfs, bus, dev) · `dongle_reappeared`
(old, new) · `dongle_absent` · `dongle_ambiguous` (count) · `decoder_live` ·
`decoder_dead` (since_s, stats_error) · `decoder_restart` (reason ∈
`not_live|reappeared`, attempt, backoff_s, dry_run, stats_error) ·
`decoder_restart_skipped` (trigger ∈ `not_live|reappeared` — the restart that was due,
stats_error, reason ∈ `not_running|paused|restarting|missing|startup_grace|settling|absent|ambiguous|backoff|budget|verify_window|docker_unreachable|stopping`) ·
`restart_failed` (rc, stderr excerpt ≤ 200 chars) · `budget_exhausted` (until_s) ·
`docker_unreachable` · `feeder_health` (name, old, new; new = `unknown` when that
feeder's inspect failed) · `state_discarded` (reason ∈ `boot_id_mismatch|invalid|unreadable`) ·
`tick_error` (error = exception type; once per change of type) · `stop` (reason ∈
`signal|error`; `consecutive` when 12 ticks in a row failed).
`stats_error` is the latest `StatsObs.error` (`http_404`, `http_302`, `timeout`,
`malformed`, `missing_keys`, `fetch_failed:<type>`) or `none` when documents are
served but stopped advancing — a constant non-`none` value with a healthy container
points at a wrong `SDRWD_STATS_URL`; `install.sh` probes it once with `--once`
before enabling and aborts unless `--force`.

### 4.4 Files
`state.json`: `{"version":1,"boot_id":str,"actions":[{"mono":float,"target":str,"reason":str}],"failures":int,"backoff_s":float,"next_allowed_mono":float,"reappearance_pending":bool}`.
`reappearance_pending` (§3 "Reappearance restart") was added without a version bump:
it is optional, a v1 file without it loads as not pending, and a non-boolean value
makes the file `invalid` (discarded). An action's `reason` is `not_live` or
`reappeared`.
On load (same boot), an action `mono` later than now is clamped to now (it still
counts against the budget) and `next_allowed_mono` is clamped to now +
`RESTART_VERIFY_S` + `BACKOFF_MAX_S`. `state.json` is mode 0600, `status.json` 0644.
`status.json`: `{"version":1,"updated_mono":float,"dongle":{"present":bool,"sysfs":str|null,"busnum":int|null,"devnum":int|null,"reappearances":int},"decoder":{"live":bool,"last_advance_age_s":float|null},"last_action":{…}|null,"budget_left":int,"dry_run":bool}`.

### 4.5 Layout and installed paths
```
deploy/sdr-watchdog/
  pyproject.toml                       # ruff, mypy --strict, pytest config; no runtime deps
  src/sdr_watchdog/{__init__,__main__,config,observe,policy,act,state,logfmt,notify}.py
  tests/                               # pytest; fakes for clock/http/docker/sysfs
  systemd/flightsite-sdr-watchdog.service
  sdr-watchdog.env.example
  compose.ultrafeeder.example.yaml     # layer 0 snippet
  install.sh  uninstall.sh             # idempotent, --dry-run, shellcheck-clean
  README.md                            # hardware suspects first; pause = systemctl stop
```
Installed: package → `/opt/flightsite-sdr-watchdog/sdr_watchdog/`; env →
`/etc/flightsite/sdr-watchdog.env` (never overwritten if present); unit →
`/etc/systemd/system/flightsite-sdr-watchdog.service` with
`Environment=PYTHONPATH=/opt/flightsite-sdr-watchdog`, `DOCKER_CONFIG=$RUNTIME_DIRECTORY/docker`,
`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`,
`RuntimeDirectory=flightsite-sdr-watchdog`, `RuntimeDirectoryPreserve=yes`,
`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`, `ProtectKernelTunables`,
`ProtectControlGroups`, `Restart=always`, `RestartSec=10`, `RestartPreventExitStatus=2`
(a config error leaves the unit `failed`), `KillMode=mixed` (an in-flight `docker
restart` child is not SIGTERMed). Delivered to a host from a
**tagged checkout** (`git clone --depth 1 --branch vX.Y.Z`, then `sudo deploy/sdr-watchdog/install.sh`).
The watchdog never reads the decoder stack's `.env` (feeder secrets).

## 5. Work packages

| WP | When | Files (disjoint) |
|---|---|---|
| A — code | parallel, own worktree | `pyproject.toml`, `src/`, `tests/` |
| B — host integration | parallel, own worktree | `systemd/`, `install.sh`, `uninstall.sh`, `*.example*`, `README.md` |
| C — docs/CI | after A+B (ADR may start early) | ADR-0018, SPEC §11 note, SECURITY.md, RISKS.md, INSTALL.md, `.github/workflows/host-tools.yml` |
| Review | after integration | one integration review of the whole PR (seams: ExecStart↔entrypoint, env names↔parser) |

Roadmap entry + issues are done by Fable before fan-out. No concurrent test runs on the
owner's machine; agents run only the tiny `deploy/sdr-watchdog` suite.

## 6. Verification

- **CI** (`host-tools.yml`, always runs on PRs like `backend.yml`; Python 3.11 + 3.13):
  ruff, mypy --strict, pytest, shellcheck. Not added to dev's required checks in this
  slice (branch protection is the owner's setting; proposed in the PR).
- **Unit** (CI-verifiable ACs): flap-burst settle, quiet airspace (messages flat,
  samples advancing = live), unchanged document on consecutive ticks, 404/timeout/
  malformed, stopped/missing container, startup grace, docker unreachable, budget +
  backoff + reset-after-live, persistence across a simulated restart and a different
  `boot_id`, ambiguous dongle, dry-run acts on nothing, config validation.
- **Hardware-in-the-loop on fermi** (owner approved software disable + physical move,
  2026-11-28; layer-0 compose apply asked separately). Disconnect = port `disable`
  (`echo 1 > /sys/bus/usb/devices/usb1/1-0:1.0/usb1-port1/disable; sleep 3; echo 0 > …`),
  asserting devnum changed. **Not** `authorized` (same devnum and node; would prove nothing).
  Cases: (a) layer 0 only — new node visible in the container, time-to-first-advance;
  (b) watchdog only (layer 0 reverted) — time-to-restart and recovery;
  (c) both; (d) physical move to another port (bus/sysfs path change) in (c).
  Feeders' reconnection observed in each. Results table recorded here and in the PR;
  **the PR does not merge without them.**

### 6.1 Hardware results (fermi.local, 2026-11-28, owner-approved)

Disconnect = port `disable` 1 → 3 s → 0 (cases a–c) or a physical move (d). "Settle" =
the kernel enumerating the dongle again (≈ 1–2 s after re-enable). "Producing" = the
first readsb `stats.json` from the new process (it is written every 10 s, so this lags
readsb's own "using device" line by up to 10 s). Watchdog build: 4aca6a1.

| Case | Configuration | Devnum / path | readsb reopened | Producing | Watchdog |
|---|---|---|---|---|---|
| (a) | layer 0 only | 001/027 → 001/028, `1-1` | +13 s after re-enable | +28 s (≈ 26 s after settle) | not installed |
| (c) | layer 0 + watchdog | 001/028 → 001/029, `1-1` | +13 s | +19.8 s (≈ 18 s after settle) | `dongle_reappeared` only; decoder never read dead (outage inside the 30 s window); **no restart** |
| (b) | watchdog only (original `devices:` compose) | 001/029 → 001/030, `1-1` | never by itself (`error querying device #0` every 16 s, the incident's failure); after the restart: +55 s | `decoder_live` +71 s (≈ 70 s after settle) | `decoder_dead` +21 s, skip `settling`, **one** `decoder_restart` +51 s (reappearance + 50 s), skip `verify_window`, `decoder_live` |
| (d) | layer 0 + watchdog, **physical move** | 001/030 `1-1` → **003/002 `3-2`** (other controller) | by itself | 13 s after plug-in | `dongle_absent`, `dongle_reappeared old=001/030@1-1 new=003/002@3-2`; **no restart** |

Rows (c) and (d) were measured on build 4aca6a1, before the reappearance restart; with `SDRWD_RESTART_ON_REAPPEARANCE=1` each now ends in one `reason=reappeared` restart — see §6.2.

Acceptance: AC8 met (layer 0 ≤ 30 s after settle: 26 s / 18 s; watchdog alone ≤ 90 s:
70 s); AC9 met (physical move, matched by VID/PID across bus and path, no action
needed); AC10 met (fr24, piaware, opensky stayed/returned healthy with no action in
every case). Finding fed back into the design: the first run of (a) showed readsb's
counters resetting (70.1M → 24.7M) on self-recovery, which the plan-v2 liveness rule
would have read as "no advance" → the amended rule in §3 and the 40 s grace.
fermi is left in configuration (c): layer 0 applied (`/opt/adsb/compose.yaml`,
original at `compose.yaml.pre-103.bak`) and the watchdog installed.

**Correction to row (d).** "Producing" in §6.1 meant samples advancing. After the
physical move the decoder processed samples but decoded **0 messages for 49 min**
(14:17–15:06 UTC; RSSI −40 dB, autogain at 49.6 dB): the unplug cut the dongle's
power, which turns the RTL-SDR bias tee off, and ultrafeeder re-enables it only in its
container-start init (`09-rtlsdr-biastee-init`). Layer 0 let readsb reopen the dongle
without that restart, so the SAWbird+ LNA stayed unpowered. A port `disable` keeps VBUS
on the Pi 5, which is why (a)–(c) did not show it. Restored by a manual
`docker compose restart ultrafeeder` at 15:06; this finding is why the watchdog now
restarts the decoder once after every settled reappearance (§3, ADR-0018 decision 5).
From here on hardware checks judge reception by **messages and signal**, not samples.

### 6.2 Hardware results on the final build (22a4d34, `SDRWD_RESTART_ON_REAPPEARANCE=1`)

| Case | Configuration | Event timeline (UTC) | Result |
|---|---|---|---|
| (b') | watchdog only (original `devices:` compose), port `disable` | 15:52:05 re-enabled · 15:52:06 `dongle_reappeared` 001/033→001/034 · 15:52:17 `decoder_restart reason=reappeared` · 15:52:21 readsb opened the dongle · 15:52:36 `decoder_live` | messages flowing (6 528 counted by +30 s), **≈ 30 s after settle** (was 70 s with the dead-decoder path alone) |
| (e) | layer 0 + watchdog, **physical replug** to another port (`1-1` → `3-1`, bus 1 → 3), bias-tee LNA | 16:03:57 `dongle_absent` · 16:04:02 `dongle_reappeared` 001/034→003/007 · 16:04:07 `dongle_reappeared` 003/007→003/009 (insertion bounce; settle re-armed) · 16:04:17 **one** `decoder_restart reason=reappeared` · 16:04:36 messages advancing at **−10.2 dB** signal · 16:04:37 `decoder_live` | reception restored **≈ 29 s after settle**, 30 000+ msgs/min within a minute; no further reappearance or restart (no loop) |

Acceptance (roadmap AC "power-losing replug with a bias-tee LNA restores reception"):
met — `decoder_restart reason=reappeared` logged and stats.json messages advancing
≤ 90 s after the dongle settled, without manual action. Kernel log: none of the
watchdog's or the owner's ultrafeeder restarts re-enumerated the dongle. fr24, piaware
and opensky stayed or returned healthy unaided. fermi is left on layer 0 + watchdog
22a4d34; the dongle is on the blue USB 3 port at `3-1`.

## 7. Acceptance criteria

CI-verifiable:
1. A 20-event flap burst causes at most one decoder restart.
2. Dongle absent: zero restarts; one log line per state change.
3. Budget and backoff hold under a permanently broken decoder, including across watchdog restarts.
4. Never acts on a stopped or missing container, during startup grace, or when Docker is unreachable.
5. Quiet airspace is not a dead decoder.
6. Dry-run acts on nothing; config typos and invalid values exit 2; no secrets in journal or status.
7. ruff, mypy --strict, pytest (3.11, 3.13), shellcheck green; FlightSite suites unaffected.

Hardware evidence (fermi, recorded numbers):
8. Port-disable re-enumeration: decoder advancing ≤ 30 s after settle with layer 0 alone (no bias tee); ≤ 90 s with the watchdog's reappearance restart; ≤ 90 s watchdog alone.
9. Physical port move recovers with no manual action.
10. Feeders reconnect without action (observed).

## 8. Out of scope → follow-up issues

- FlightSite: mark piaware/OpenSky "not sending" while the decoder is down.
- FlightSite Health card reading the watchdog `status.json`.
- Opt-in USB escalation (port `disable` cycle) if a restart is ever shown insufficient.
- Out-of-browser `decoder_down` notification (native push is a SPEC §79 non-goal → owner decision).
- Hardware remediation (owner action; README).
