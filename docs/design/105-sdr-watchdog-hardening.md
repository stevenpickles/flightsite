# Slice 105 — SDR watchdog hardening

Status: **implemented design**, 2026-11-28; amended 2026-11-29 after Fable's review of PR #319. Follow-ups #294–#299 from the slice-103
adversarial reviews of the host SDR watchdog (`deploy/sdr-watchdog/`). Rationale only,
**not canonical**: scope and status live in `planning/roadmap.yaml`, the decision in
ADR-0018 (amended by this slice, decision 8). The base design is
[103-sdr-watchdog.md](103-sdr-watchdog.md); this note only describes what changed.
USB port-cycle escalation (#292) stays out of scope until hardware shows a container
restart is insufficient.

## 1. Summary

| Issue | Change | New setting / file / event |
|---|---|---|
| #296 | Verified a killed restart client does **not** leave the decoder stopped on Docker 29.9.3; added a persisted check that detects it anyway and issues **one** guarded `docker start` | `state.json` `restart_check`; events `restart_incomplete`, `decoder_start`, `start_failed`, `decoder_start_skipped` |
| #294 | Arming gate: no restart until a stats.json advance was seen for the configured stats URL on this host, persisted across reboots | `SDRWD_DATA_DIR` (`/var/lib/flightsite-sdr-watchdog`, systemd `StateDirectory=`), `armed.json`; events `unarmed`, `armed`, `armed_save_failed`; skip `reason=unarmed` |
| #298 | One slot of the hourly budget is reserved for a dead decoder | skip `reason=budget_reserve` |
| #299 | ambiguous → single with no earlier unambiguous sighting is a first sighting | — |
| #297 | stats.json cadence measured; warned above window/2, `not_live` restarts refused above the window | event `stats_cadence`; skip `reason=stats_cadence`; `status.json` `stats_cadence_s` |
| #295 | One `docker inspect` process per tick for the decoder and all feeders | — |

## 2. #296 — a killed `docker restart` client

### 2.1 Evidence (Docker 29.9.3, 2026-11-29 UTC)

A throwaway `alpine:3.20` container running `sh -c "trap '' TERM; while :; do sleep 1;
done"` with `--restart unless-stopped` (so `-t 20` really waits the full 20 s before
SIGKILL) was restarted, and the client was SIGKILLed mid-call. The client ran inside a
`docker:29-cli` container on the daemon's unix socket (`/var/run/docker.sock`), the
same path as on fermi; one extra run used the Windows CLI through Docker Desktop.
`pgrep` confirmed the client process was gone after the kill. Container state was then
read every 5 s.

| Run | Client | Killed after | New `StartedAt` first seen (5 s polls) | `StartedAt` − `FinishedAt` | Final state |
|---|---|---|---|---|---|
| 1 | Windows CLI `docker restart -t 20` | 4 s | t+24 s | 0.19 s | running |
| 2 | Linux CLI | 4 s | t+26 s | 0.21 s | running |
| 3 | Linux CLI | 4 s | t+20 s | 0.17 s | running |
| 4 | Linux CLI | 1 s | t+23 s | 0.19 s | running |
| 5 | Linux CLI | 15 s | t+21 s | 0.24 s | running |
| 6 | Engine API `curl --unix-socket … -X POST /containers/<c>/restart?t=20` | 4 s | t+21 s | 0.22 s | running |
| 7 | Engine API (as 6) | 15 s | t+22 s | 0.21 s | running |

In **all 7 runs the daemon finished the restart** (stop, then start) after the client was
gone: the restart is not tied to the client connection, either via the CLI or the Engine
API. All test containers were removed afterwards.

### 2.2 Decision: detect and log, plus one guarded `docker start` (defence-in-depth)

The specific failure in #296 does not happen on Docker 29.9.3, and fermi's 29.7.2 is the
same major line. A follow-up start is still added, narrowly, because:

- FlightSite supports Docker Engine 24+ (INSTALL.md); 24–28 and distribution builds were
  not tested, and the cost of being wrong is the incident's failure mode (decoder down
  until a human acts — `restart: unless-stopped` does not restart a container stopped
  through the API).
- Other paths can still end in stop-without-start: the daemon failing the start phase
  (`docker restart` exits non-zero), or a daemon restart between the two phases.
- The guard confines it to a stop the watchdog's own restart can have caused; the
  window in which an operator's stop could be mistaken for one is stated exactly below
  ("Remaining window").

Mechanism (`policy._fold_restart_check`):

1. Every real restart (never in dry-run) records `restart_check = {mono, target,
   started_at, answered_mono}` in `state.json`, **before** the `docker restart` runs.
   `started_at` is the decoder's `State.StartedAt` observed in that tick. When the call
   returns with an answer from the daemon (any exit code; not a client timeout or a
   failure to run the CLI) `answered_mono` is set.
2. **Answered** (the normal case, including a restart the daemon refused): the restart
   is over, so the **next observation of the same process** resolves it, without
   waiting:
   - a **different StartedAt**: it completed (or someone started it). No start.
   - **running with the old StartedAt**: the restart never stopped it
     (`restart_failed` was logged). Resolved at once, so any later stop is someone
     else's and is never undone.
   - **not running with the old StartedAt**: the daemon stopped it and answered without
     starting it. Log `restart_incomplete`, `decoder_start`, and issue **one**
     `docker start <decoder>` (`start_failed` if that fails; never retried).
   - missing, Docker unreachable at that observation, or the tick failed outright
     (`tick_error`): dropped, no start. An answered check needs no other expiry.
   An answered check loaded from `state.json` by a new process is dropped: the
   watchdog was restarted in between, so a stop seen now could be anyone's.
3. **Unanswered** (the client timed out, or the watchdog died during the call; this is
   the #296 case): the daemon's `-t 20` stop phase may still be running, so a
   **running** decoder with the old StartedAt is not yet evidence of anything. The
   check waits until **45 s** after the restart was issued (stop phase ≤ ~20 s, then
   the daemon's start: 0.2 s in every run of §2.1), then resolves as in 2. In the
   process that issued it, it expires **45 s after the call returned** (the client
   itself may take up to `SDRWD_DOCKER_TIMEOUT_S` ≤ 80 s, so an expiry counted from
   issue could pass after one or two failed inspects and leave the decoder stopped:
   review finding, now a test for timeout 60 s + 2 failed ticks and 80 s + 1). It is
   kept in `state.json`, so a watchdog killed mid-restart (systemd's final SIGKILL, a
   crash) resolves it in the next process, but only within **90 s** of issue (45 s +
   `RestartSec=10` + margin): after a longer outage it is dropped unacted.
4. The check is cleared in `state.json` before the start runs, so a crash mid-start
   cannot start twice. A stop request (SIGTERM) before the start keeps the check for the
   next process (`decoder_start_skipped reason=stopping`).
5. The start does not count against the hourly budget (it completes an attempt that
   already did). It re-arms the startup grace like any observed container start.

**Remaining window** (an operator's `docker stop` that could be taken for the
restart's and undone; both are logged as `restart_incomplete`):

- *answered restart*: a stop between the moment `docker restart` returns and the next
  observation (the loop observes again at once after a long tick, so at most about
  one `SDRWD_TICK_S`);
- *unanswered restart*: a stop during the restart call itself, or after it until the
  first observation that can see the decoder (at most 45 s after the call returned,
  when Docker keeps failing), or, across a watchdog restart, until the new process's
  first tick (at most 90 s after issue).

Review probes that are now tests: a stop 10 s after a refused restart, a stop while
the watchdog was down for 300 s after a refused restart, a stop after 8 failed ticks
and a stop while Docker was unreachable at the first observation are never undone; an
unanswered check is dropped after a 300 s watchdog outage.

## 3. #294 — arming gate

**Armed** means a stats.json **advance** has been seen **for the configured
`SDRWD_STATS_URL` on this host**, ever. Until armed, no restart of either trigger is
issued (`decoder_restart_skipped reason=unarmed`, with `stats_error=` naming the fetch
error), and the start-up log says `event=unarmed stats_url=…`. The first advance logs
`event=armed` and writes `armed.json`.

- **Durable, outside `/run`** (owner's default): `$SDRWD_DATA_DIR/armed.json`, default
  `/var/lib/flightsite-sdr-watchdog/` via systemd `StateDirectory=` (writable under
  `ProtectSystem=strict`; mode 0755, file 0644, it holds no secrets). Only the default
  is writable under the unit's sandbox, so `SDRWD_DATA_DIR` is for tests and
  development only (like `SDRWD_SYSFS_ROOT`). A watchdog that
  boots while the dongle is already dead therefore still acts, if this host was ever
  armed. `uninstall.sh` removes the directory (it is state, not configuration).
- **Keyed by the stats URL**: `{"version":1,"stats_url":…,"armed_utc":"…Z"}`. Changing
  the URL to a wrong value does not inherit the old arming. Unreadable/invalid file →
  unarmed, `state_discarded file=armed.json reason=…`; it is rewritten on the next
  advance.
- Arming is an observation, so dry-run arms too; `--once` never writes it.
- Failing to write it is **not fatal** (`armed_save_failed`, once per error type):
  armed stays in memory and the write is retried every tick until it succeeds. Making
  it fatal would turn a full or read-only `/var/lib` into a crash loop of a watchdog
  that is otherwise working.
- Reappearance restarts are gated too ("never restart until armed"). That costs nothing
  in practice: after a replug the decoder advances (layer 0) or is restarted only once
  armed; the pending reappearance restart is persisted and fires on the tick after the
  first advance.

Trade-off kept: a brand-new install on a host whose decoder is dead from the very first
boot never acts until it has seen one advance. `install.sh` already refuses to enable
the service unless a one-off `--once` can read stats.json at the URL.

## 4. #298 — budget reserve

A reappearance restart may use at most `SDRWD_BUDGET_PER_HOUR − 1` slots of the sliding
hour (`max(1, …)`: with a budget of 1 nothing can be reserved). Blocked by it, the skip
is logged as `reason=budget_reserve trigger=reappeared` (not `budget_exhausted`, which
still means the whole budget is used). When the decoder is also dead and the `not_live`
gates allow it, the reserved slot is used for a `reason=not_live` restart, which also
re-runs the container init the pending reappearance wanted, so the flag clears.

Chosen over separate budgets: no new setting, and the worst case per hour is unchanged
(the total stays `SDRWD_BUDGET_PER_HOUR`). The issue's probe (reappearance restarts
every 5 min, decoder dies 290 s after the last) is a test: the `not_live` restart is no
longer delayed by the budget (it was 1785 s). It can still wait for the escalated
backoff, which is the documented, intended cost (103 §3).

## 5. #297 — stats.json cadence

The cadence is the interval between distinct documents, measured from readsb's own
`now` field: the **smallest** of the last 5 deltas. When the tick is longer than
readsb's cadence the watchdog misses documents and the deltas become multiples of it
(a 15 s tick on a 10 s readsb gives 10, 20, 10, 20 …: judged on the median that read
as `slow`/`ok` alternately, 393 log lines in 400 ticks, review probe). A missed
document only ever *inflates* a delta, so the smallest is the best estimate. For a
long tick even that is a multiple of it (review probe: tick 30 s, window 25 s, a
healthy 10 s readsb read as `too_slow`), so `load_config` rejects
`SDRWD_TICK_S > SDRWD_LIVENESS_WINDOW_S / 2` (exit 2): every tick then sees at least
one document per half window, and a cadence above the thresholds below is measured as
such.

A delta is a sample only when:

- both documents belong to one run of fetches without an error, and the earlier is
  not the first of that run (a readsb restart or an outage does not inflate it, and
  the first document after a gap may be any age);
- it agrees with the watchdog's own monotonic clock: within `SDRWD_TICK_S` + half the
  window of the time between the two sightings, either way (both documents were seen
  within a tick of being written). A wall-clock step in readsb's `now`, forwards or
  backwards (NTP after boot on a Pi without RTC; review probe `[10, 7200]`), is not a
  sample, even as the very first one.

Because each sample is a cross-checked measurement, **one is enough** for a verdict.
The reason is fewer needless restarts: with two required, a too-slow cadence can still
cost a restart of a healthy decoder before the second sample arrives (Fable's
simulation found no variant that loops; it is a matter of a few avoidable restarts).

The samples **age out**: when no distinct document has arrived for
`max(SDRWD_LIVENESS_WINDOW_S, 3 × cadence)` (stats.json frozen, or the URL unreachable)
they are dropped, the run of fetches ends (so the stall's end is not a sample of its
own: it had become a single `too_slow 40` and one skipped restart, review finding), and
the status is `unknown` again, so a `too_slow` verdict can never block the restart of a
decoder that has really stopped (review probe: frozen stats.json after `too_slow` → 0
restarts in 3 h; now restarted). Statuses:

- `slow`: cadence > `SDRWD_LIVENESS_WINDOW_S / 2` → `event=stats_cadence status=slow`
  (a document gap plus a tick can then read dead). Restarts still allowed.
- `too_slow`: cadence > `SDRWD_LIVENESS_WINDOW_S` → logged, and **`not_live` restarts are
  refused** (`reason=stats_cadence`): every gap between documents reads dead, so each
  such restart would hit a healthy decoder (the probe: 8 restarts in 2 h with a 60 s
  cadence). Reappearance restarts do not depend on liveness and are unaffected.
- Back to normal → `status=ok`, or aged out → `status=unknown cadence_s=none`, logged
  once when leaving `slow`/`too_slow`. The default 10 s cadence logs nothing.

Why refusing is safe: a stalled readsb keeps writing documents at its cadence (the 103
incident: `stats_error=none`), so a dead decoder does not by itself look `too_slow`.
Fix: raise `SDRWD_LIVENESS_WINDOW_S` above the cadence (the log line names both).
`status.json` gains `stats_cadence_s`.

## 6. #295 — one `docker inspect` per tick

`docker inspect --type container --format '{{.Name}} {{.Id}} {{json .State}}'
<decoder> <feeders…>`: one process instead of 1 + up to 4. Docker prints a line for
every container it found and exits 1 if any name is missing, naming each on stderr
(`Error response from daemon: No such container: <name>`, captured from 29.9.3), so the
output is read per configured value: a line whose name matches it; else, **only if the
value looks like an id** (12–64 lower-case hex digits, as `docker ps` shows them), the
one container whose id starts with it (Docker's own order: name, then id prefix) →
state; named on stderr → missing; otherwise (an unparsable line, an ambiguous prefix,
a daemon error) → unknown. Lines are deduplicated by id first: Docker prints a
container once per argument, so a decoder given by id and also listed as a feeder by
name is one container. The hex gate is a regression fix from the second review: a
short hex-looking *name* (`cafe`, `1090`) whose container was gone matched an
unrelated container's id, which was then restarted. The decoder unknown →
`docker_unreachable`, as before; a feeder unknown → health `unknown`. A slower feeder
cadence was not needed once the marginal cost of a name is one more line. (An id
changes when compose recreates the container, so the README recommends names.)

Measurement (x86-64 dev host, Docker 29.9.3, `docker:29-cli` container on the unix
socket, 4 existing containers, 40 ticks each, `time` user+sys):

| | processes | CPU | per tick |
|---|---|---|---|
| before: 4 × `docker inspect <name>` | 160 | 2.95 s + 3.62 s = 6.57 s | 164 ms |
| after: 1 × `docker inspect <4 names>` | 40 | 0.63 s + 0.79 s = 1.42 s | 35 ms |

≈ 4.6× less (−78 %) CPU per tick: the cost is dominated by spawning the Go CLI, not
by the number of names. On fermi (Pi 5) slice 103 measured ~1.45 % of one core for the
watchdog with five inspects per tick; the same ratio predicts ≈ 0.3–0.4 %. The longest
observe also shrinks: HTTP timeout ≤ 30 s + one 10 s inspect = 40 s (was 80 s), well
inside `WatchdogSec=90`.

## 7. #299 — ambiguous → single

A watchdog that starts with two matching dongles (no `SDRWD_USB_SERIAL`) sees
`ambiguous`; when one is removed, the remaining one used to count as a reappearance
(`old=none`) and, with `SDRWD_RESTART_ON_REAPPEARANCE=1`, restarted the decoder although
that dongle never moved. Now ambiguous → single with **no earlier unambiguous sighting**
is a first sighting (`dongle_present`, no reappearance). After an unambiguous sighting
the old rule holds: a different device is a reappearance. So does a dongle that was
**absent** before the ambiguous phase (absent → ambiguous → single): it did reappear,
and the reappearance restart follows (review finding; the "was absent" fact is kept
through the ambiguous state).

## 8. Files and interfaces

- `state.json`: optional `restart_check` (`{mono, target, started_at, answered_mono}`
  or `null`; `answered_mono` null while unanswered),
  added like `reappearance_pending` without a version bump; absent = none; a bad value
  makes the file `invalid`. On load a future `mono` is clamped to now.
- `status.json`: additive keys `armed` (bool), `stats_cadence_s` (float|null),
  `restart_unconfirmed` (bool); version stays 1.
- `armed.json` in `SDRWD_DATA_DIR` (new, §3).
- Events: `unarmed`, `armed`, `armed_save_failed`, `stats_cadence` (status, cadence_s,
  liveness_window_s), `restart_incomplete` (target, since_s, dry_run), `decoder_start`
  (reason, target), `start_failed` (rc, stderr), `decoder_start_skipped` (reason,
  target); `state_discarded` gains `file`; new skip reasons `unarmed`, `stats_cadence`,
  `budget_reserve`.
- Unit: `StateDirectory=flightsite-sdr-watchdog`, `StateDirectoryMode=0755`.
- Configuration: `SDRWD_TICK_S` must be ≤ `SDRWD_LIVENESS_WINDOW_S / 2` (§5);
  `SDRWD_DECODER_CONTAINER` / `SDRWD_FEEDER_CONTAINERS` may be a name or an id prefix of
  12–64 hex digits (§6).

## 9. Verification

`deploy/sdr-watchdog` suite (ruff, ruff format, mypy --strict, pytest; Python 3.11
locally, 3.11 + 3.13 in CI), new scenarios in `tests/test_hardening.py`; shellcheck
(koalaman/shellcheck:stable) and `bash -n` clean on install/uninstall. Each fix from
the second review round has a test that fails when the fix's key line is reverted
(11 mutants, all killed). No hardware run
in this slice: none of the changes touches the USB path, and §2.1 is the Docker
evidence #296 asked for.
