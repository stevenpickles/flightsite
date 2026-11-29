# FlightSite SDR watchdog

Make an RTL-SDR dongle disconnect/reconnect cost seconds of decoder downtime
instead of hours. Two parts, both optional and both outside the FlightSite
containers:

- **Layer 0 — the real fix:** a compose change to your decoder stack so the
  ultrafeeder container sees a re-enumerated dongle by itself
  ([`compose.ultrafeeder.example.yaml`](compose.ultrafeeder.example.yaml)).
- **The watchdog — the backstop:** a small host service that restarts the
  decoder container when it has stopped processing samples while the dongle is
  present and settled, and (by default) once after the dongle reappears, so the
  container's start-up init — the bias tee that powers an LNA — runs again.

Decision record: [ADR-0018](../../docs/adr/0018-host-sdr-watchdog.md).
Design and the incident that prompted it:
[docs/design/103-sdr-watchdog.md](../../docs/design/103-sdr-watchdog.md); the
hardening that followed (arming gate, incomplete restarts, budget reserve, stats
cadence, one inspect per tick):
[docs/design/105-sdr-watchdog-hardening.md](../../docs/design/105-sdr-watchdog-hardening.md).

## If your dongle keeps disconnecting

Software makes each disconnect cheap; it does not stop them. Fix the cause first.

See what the kernel says:

```sh
dmesg | grep 'usb 1-1'        # or: journalctl -k | grep -i usb
vcgencmd get_throttled         # Raspberry Pi: 0x0 = no undervoltage/throttling ever
```

`usb 1-1: ... error -71` is **EPROTO, a USB protocol error**: the signal on the
wire went bad. A burst of these followed by `new high-speed USB device number N`
is the dongle dropping off the bus and coming back with a new device number.
The usual suspects, roughly in order:

1. **Cable / extension.** Long or thin USB extensions are the most common cause.
   Use a short, good-quality cable, or plug the dongle in directly.
2. **Port.** Try another port (on a Pi, a USB 2.0 port often behaves better than
   USB 3.0 next to it; USB 3.0 also radiates noise around 2.4 GHz).
3. **Power.** If `get_throttled` is not `0x0`, fix the supply. Even with a clean
   supply, a **powered USB hub** isolates the dongle from the Pi's port budget.
4. **Heat.** RTL-SDR dongles run hot; a dongle that drops out after warming up
   wants airflow, a heatsink, or an aluminium-cased model.
5. **Interference.** A **ferrite** clip on the USB cable near the dongle can help
   with marginal links.

## The two layers

| Layer | What | Effect |
|---|---|---|
| 0 | Bind-mount `/dev/bus/usb` + `device_cgroup_rules: ["c 189:* rwm"]` instead of `devices:` | readsb reopens a re-enumerated dongle on its own, seconds after it settles |
| watchdog | Host systemd service, restarts the decoder container when it is dead, and once after each dongle reappearance | Recovers the cases layer 0 cannot (layer 0 not applied, a stale bind after a USB controller rebind, a bias tee switched off by a replug), within about 90 s |

Why layer 0 matters: with `devices: - /dev/bus/usb:/dev/bus/usb`, Docker copies
only the device nodes that exist when the container starts. A re-enumerated
dongle gets a new node that never appears inside the container, and readsb fails
forever. The snippet's comments explain the change, how to apply it
(`docker compose up -d ultrafeeder` — a recreate, not a restart), its security
implication (the container can open any present or future USB device) and how
to verify it.

**Bias tee / LNA: layer 0 alone is not enough.** ultrafeeder switches the
RTL-SDR bias tee on (`READSB_ENABLE_BIASTEE=true`, which powers an LNA such as a
SAWbird+ over the coax) only in an init script that runs when the container
starts. A replug that cuts the dongle's power switches the bias tee off again.
With layer 0, readsb reopens the dongle by itself — no container restart, so the
init never runs: readsb processes samples (it looks healthy) but the LNA is
unpowered and almost nothing is decoded. On fermi (2026-11-28) that was 0
messages for 49 min until a manual `docker compose restart ultrafeeder`. The
watchdog therefore restarts the decoder once after every reappearance by default
(see *After a reappearance* below).

A udev-rule "kick" layer was considered and cut: it would save at most one 5 s
tick while the settle and grace waits dominate, and a flap burst trips its start
limit.

## Install

Requirements: a systemd host (Debian 12 / Raspberry Pi OS bookworm or newer),
`/usr/bin/python3` 3.11+, the docker CLI, and the decoder stack running under
Docker. No Python packages are installed; the watchdog is stdlib-only.

Install from a **tagged checkout** (replace `vX.Y.Z` with a FlightSite release):

```sh
git clone --depth 1 --branch vX.Y.Z https://github.com/stevenpickles/flightsite
sudo flightsite/deploy/sdr-watchdog/install.sh --dry-run   # preview, changes nothing
sudo flightsite/deploy/sdr-watchdog/install.sh
```

The installer copies the package to `/opt/flightsite-sdr-watchdog/sdr_watchdog/`,
installs `/etc/flightsite/sdr-watchdog.env` only if it does not exist, installs
`/etc/systemd/system/flightsite-sdr-watchdog.service`, validates the
configuration with `--check-config` (and stops before enabling anything if that
fails), then enables and starts the service. Re-running it upgrades in place and
restarts the service. `--no-start` installs and enables without starting.
Before enabling, it also runs one read-only `--once` tick and stops with a loud
warning if `stats.json` cannot be read at `SDRWD_STATS_URL` (a 404, refused, a
redirect…): the watchdog would never arm (see *Arming* below), so it would
protect nothing.
If your decoder's web UI is not on host port 8080, set `SDRWD_STATS_URL` first;
`--force` installs anyway (`--dry-run` only warns).

It never reads or edits the decoder stack's compose file or `.env`.

## Configuration

`/etc/flightsite/sdr-watchdog.env` — every setting, its default, unit and
meaning are in [`sdr-watchdog.env.example`](sdr-watchdog.env.example). The
defaults match a stock ultrafeeder stack (container `ultrafeeder`, web UI on
port 8080, RTL2838 dongle, feeders `piaware`, `fr24`, `opensky`), so the file
works unmodified.

Recommended: set `SDRWD_USB_SERIAL` to your dongle's serial; without it, two
matching dongles make the watchdog refuse to act. Name containers by their name
(`docker ps`), not their id: an id (or a prefix of 12+ hex digits) is matched too, but compose gives a
recreated container a new one, after which the watchdog sees it as missing.
`SDRWD_TICK_S` must be at most half of `SDRWD_LIVENESS_WINDOW_S`. Unknown `SDRWD_*` names and
out-of-range values are rejected: the service exits with code 2 and the journal
says why. A configuration error leaves the unit `failed` (it is not retried every
10 s); fix the file and `sudo systemctl restart flightsite-sdr-watchdog`.

After editing: `sudo systemctl restart flightsite-sdr-watchdog`.

## Operating it

```sh
journalctl -u flightsite-sdr-watchdog -f            # live log
cat /run/flightsite-sdr-watchdog/status.json        # last observation, last action, budget left, armed, stats cadence
cat /var/lib/flightsite-sdr-watchdog/armed.json     # the stats URL it is armed for (survives reboots)
systemctl status flightsite-sdr-watchdog
```

The journal has one logfmt line (`event=<name> key=value …`) per state change or
action:

| Event | Meaning |
|---|---|
| `start`, `config`, `stop` | lifecycle; `config` shows the effective settings |
| `dongle_present`, `dongle_reappeared`, `dongle_absent`, `dongle_ambiguous` | what sysfs shows (by vendor/product/serial, never by port) |
| `decoder_live`, `decoder_dead` | readsb `stats.json` advancing or not (`now` grew and `samples_processed` is non-zero and changed); `decoder_dead` has `since_s` and `stats_error` |
| `decoder_restart` | the watchdog restarted the decoder: `reason=not_live` (it was dead) or `reason=reappeared` (after a dongle reappearance); also attempt, backoff, dry_run, stats_error |
| `decoder_restart_skipped` | a restart is due but not now; `trigger=` the restart that was due (`not_live` or `reappeared`), `stats_error=` too; `reason=` one of `unarmed` (no advance ever seen at this stats URL), `stats_cadence` (stats.json slower than the liveness window), `not_running`, `paused`, `restarting`, `missing`, `startup_grace`, `settling`, `absent`, `ambiguous`, `backoff`, `budget`, `budget_reserve` (a reappearance may not take the slot reserved for a dead decoder), `verify_window`, `docker_unreachable`, `stopping` (a stop request arrived before the restart) |
| `unarmed`, `armed` | at start: not armed for `stats_url=` (restarts nothing yet); the first stats.json advance arms it (written to `armed.json`; `armed_save_failed` if that write fails: armed in memory anyway, retried every tick) |
| `stats_cadence` | the measured stats.json cadence changed status: `slow` (above half the liveness window: warning), `too_slow` (above it: dead-decoder restarts refused), then `ok`, or `unknown` once no new document has arrived for a while (the verdict is forgotten); with `cadence_s` and `liveness_window_s` |
| `restart_failed` | `docker restart` failed (exit code, stderr excerpt) |
| `restart_incomplete`, `decoder_start` | its own restart left the decoder stopped with its old start time: the watchdog starts it **once** (`start_failed` if that fails; `decoder_start_skipped reason=stopping` if a stop request came first) |
| `budget_exhausted` | hourly restart budget used up; observing only |
| `docker_unreachable` | Docker did not answer for the decoder; no action this tick |
| `feeder_health` | a feeder container's health changed (logged only; `unknown` if it could not be inspected) |
| `state_discarded` | saved state ignored; `file=` `state.json` or `armed.json`, `reason=` `boot_id_mismatch` (a previous boot), `invalid` or `unreadable` |
| `tick_error` | unexpected error while observing or deciding (`error=` exception type, once per change); that tick is skipped, the loop carries on. A watchdog that keeps failing exits and is restarted by systemd: after 12 failed ticks in a row (≈ 1 min) it logs `stop reason=error error=<type> consecutive=12` and exits 1 (the saved state keeps the budget). Failing to read the boot id or to write `state.json`/`status.json` also stops the service (exit 1; systemd restarts it) |

`stats_error=` on the `decoder_*` lines is the last `stats.json` error:
`http_404`, `http_302` (redirects are not followed), `timeout`, `malformed`,
`missing_keys`, `fetch_failed:<type>` (e.g. connection refused), or `none` when
documents are still served but stopped advancing. A `stats_error` other than
`none` while the decoder UI works usually means a wrong `SDRWD_STATS_URL`.

Smoke test without acting on anything — one tick, printed as JSON, with the
service's own environment file:

```sh
sudo systemd-run --pipe --wait --collect \
  -p EnvironmentFile=/etc/flightsite/sdr-watchdog.env \
  -E PYTHONPATH=/opt/flightsite-sdr-watchdog -E PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 -P -s -m sdr_watchdog --once --dry-run
```

It is a wiring check (config, sysfs, stats URL, docker): one tick cannot see an
advance, so `--once` always reports the decoder as `unknown`.

To run the whole service in observe-only mode, set `SDRWD_DRY_RUN=1` and restart it.

**Maintenance pause:** `sudo systemctl stop flightsite-sdr-watchdog` before
working on the decoder stack or the dongle; `sudo systemctl start
flightsite-sdr-watchdog` afterwards. (It never starts a container you stopped
deliberately, but a pause keeps it from restarting one you are debugging.)

### Behaviour in brief

Every 5 s it observes the dongle (sysfs), the decoder's liveness (readsb
`stats.json`: a new document advances when `now` grew and
`total.local.samples_processed` is non-zero and changed — grew, or was reset by a
readsb restart that is already processing again; quiet airspace is not a dead
decoder) and the containers (one `docker inspect` for the decoder and all feeders).
It runs `docker restart` on the decoder only when it is **armed** (below), the
measured stats.json cadence is not slower than the liveness window, the decoder
container is running (not paused or restarting), has
been dead for 30 s, the dongle is present, unambiguous and settled (8 s + 40 s
grace for readsb's own retry loop), the watchdog and container are past a 120 s
startup grace, and backoff (30 s doubling to 30 min) and the hourly budget (6)
allow it. Backoff resets only after the decoder has been live for 10 min
(`SDRWD_BACKOFF_RESET_LIVE_S`) counted from the latest restart at the earliest,
and not while a reappearance restart is pending. Budget and backoff survive
watchdog restarts within a boot. Its own restart changes the container's start
time and so re-arms the 120 s startup grace: successive attempts on a decoder
that stays dead are the grace plus the restart's own duration apart, ≥ ~145 s
(observed: 120, 270, 420 … s after the watchdog started), not "verify 60 s +
backoff 30 s"; once the doubling backoff grows past that, it dominates.

### Arming

The watchdog restarts nothing until it has seen stats.json **advance at the
configured `SDRWD_STATS_URL`** once on this host. Until then the journal says
`event=unarmed` at start and `decoder_restart_skipped reason=unarmed
stats_error=…` when a restart would be due, so a wrong URL (say the decoder UI is
not on port 8080) can never make it restart a healthy decoder every few minutes.
The first advance logs `event=armed` and is remembered in
`/var/lib/flightsite-sdr-watchdog/armed.json` (outside `/run`, so it survives
reboots): a watchdog that boots while the dongle is already dead still acts.
Changing the URL needs a fresh advance at the new one. The installer's one-off
stats probe catches a wrong URL before the service is enabled.

### Stats cadence

The watchdog measures how often readsb rewrites stats.json (readsb: about every
10 s). Above half of `SDRWD_LIVENESS_WINDOW_S` it logs `event=stats_cadence
status=slow` (a document gap can then read as a dead decoder); above the whole
window it logs `status=too_slow` and refuses dead-decoder restarts
(`reason=stats_cadence`), because each would hit a decoder that is only between
documents. Raise `SDRWD_LIVENESS_WINDOW_S` above the cadence.

### If its own restart leaves the decoder stopped

`docker restart` is a stop followed by a start inside the Docker daemon, and on
Docker 29 the daemon completes both even if the client is killed (tested, design
105 §2). If the watchdog's own restart still left the decoder stopped, with the start
time it had before that restart, the watchdog logs `event=restart_incomplete` and runs
`docker start` on it **once**. It decides at the first look after `docker restart`
answered; only if the command got no answer (it timed out) does it wait until 45 s
after the restart, as the daemon may still be stopping it. A container that anyone
started after the restart, or that was seen running after it, is left alone, so a
`docker stop` of yours is undone only if it lands in that short window (design 105
§2.2 states it exactly). Pause the watchdog (`systemctl stop`) before maintenance.

### After a reappearance

With `SDRWD_RESTART_ON_REAPPEARANCE=1` (the default), a dongle **reappearance**
— it was absent and is back, or it re-enumerated with a new device number or
on another port; not the first sighting when the watchdog starts — makes the
watchdog restart the decoder container **once**, as soon as the dongle has
stayed present and unambiguous for `SDRWD_SETTLE_S` (8 s), even if the decoder
reads live: the journal shows `decoder_restart reason=reappeared`. That re-runs
everything ultrafeeder does at start, the bias tee included. A flap burst still
costs one restart. All the other rules hold: it never starts a stopped container
or unpauses one, waits out the startup grace, the verify window and backoff, and
counts against the same hourly budget, except that it may not take the last slot
of the hour: that one is reserved for a dead decoder (`reason=budget_reserve`).
While one of them blocks it, it logs
`decoder_restart_skipped reason=… trigger=reappeared` once and keeps the restart
pending (across watchdog restarts too) until it can run; it never `docker start`s
a container for it. Two dongles matching at once (no serial set) are ambiguous;
when one is removed, the remaining one counts as a first sighting, not a
reappearance. A container start the watchdog observes (a new start time)
while the dongle is present already re-ran the init, so it clears the pending
restart: if you restart ultrafeeder yourself after a replug, or `docker start` it
again after stopping it, the watchdog does not restart it a second time. A start
while the dongle is absent or ambiguous keeps the restart pending; any later
re-enumeration sets it again.

It shares the backoff with dead-decoder restarts, and liveness is counted from the
restart: a dongle that keeps re-enumerating every minute escalates the backoff to
30 min, about two restarts an hour, instead of using up the hourly budget. The cost:
failures accumulated this way can delay a later restart of a genuinely dead decoder
by up to the verify window plus the current backoff (at most 60 s + 30 min). On
fermi none of four ultrafeeder restarts re-enumerated the dongle (kernel log,
2026-11-28); if a restart ever did, startup grace, backoff and the hourly budget
bound it.

**When to set it to 0:** you have no bias tee/LNA (`READSB_ENABLE_BIASTEE` unset)
and prefer pure layer-0 self-recovery — no restart while readsb keeps processing
samples after a replug. A dead decoder is still restarted as described above. A
pending restart saved before you switched to `0` is dropped when the watchdog
starts.

## What it never does

- Start a stopped container (the one exception: the decoder its own restart left
  stopped, once, see above), unpause a paused one, or act on a missing one.
- Restart feeders (piaware, fr24, opensky, …) — they reconnect to the decoder on
  their own; it only logs their health.
- Reboot the host.
- Touch USB devices (no `authorized` toggles, port disables or hub resets).
- Read the decoder stack's `.env` or any feeder secret.

## Limitations

- **Network-only decoders are unsupported.** Liveness is the local SDR sample
  counter; a decoder fed only over the network has no local dongle to watch.
- **Residual stale bind:** if the USB controller itself is torn down and rebound,
  even layer 0's bind mount can go stale; the watchdog's restart covers that
  case.
- One decoder container per host.

## Uninstall

```sh
sudo flightsite/deploy/sdr-watchdog/uninstall.sh --dry-run   # preview
sudo flightsite/deploy/sdr-watchdog/uninstall.sh             # keeps /etc/flightsite/sdr-watchdog.env
sudo flightsite/deploy/sdr-watchdog/uninstall.sh --purge     # also removes it
```

It stops and disables the service and removes the unit,
`/opt/flightsite-sdr-watchdog`, the runtime state and `/var/lib/flightsite-sdr-watchdog`
(the arming record). Layer 0 is part of your
decoder stack's compose file; revert it there if you want to.
