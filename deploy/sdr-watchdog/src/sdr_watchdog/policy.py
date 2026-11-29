"""The pure restart policy: ``decide(obs, state, cfg, now_mono) -> (actions, state')``.

No I/O happens here. Every timer is a ``time.monotonic()`` value supplied by the
caller; nothing compares wall-clock times. Log events are returned as actions so
the caller writes them (design §3 "Decide", §4.3 event vocabulary).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

from sdr_watchdog.config import Config
from sdr_watchdog.logfmt import FieldValue
from sdr_watchdog.observe import (
    DockerObs,
    DongleObs,
    Observation,
    StatsObs,
    UsbDevice,
)

HOUR_S = 3600.0

# Incomplete-restart check (issue #296, design 105 §2.2). It is resolved by the first
# observation after ``docker restart`` returned with an answer from the daemon (any
# exit code). Only when the client got no answer (it timed out, or the watchdog died
# during the call) does the daemon's ``-t 20`` stop phase possibly still run, so the
# check then waits until this long after the restart was issued: by then the stop
# phase (<= ~20 s) and the daemon's start are long over.
INCOMPLETE_RESTART_S = 45.0
# Expiry, so a stop observed later is never taken for the restart's:
# - answered (in this process): resolved by the next observation attempt, whatever
#   it shows; Docker unreachable then drops it, and so does a failed tick (act layer);
# - unanswered, returned in this process (the client timed out after up to
#   SDRWD_DOCKER_TIMEOUT_S): dropped this long after the call returned, which leaves
#   several ticks of failed inspects to ride out;
UNANSWERED_AFTER_RETURN_S = 45.0
# - loaded from state.json (the watchdog died during the call): dropped this long
#   after issue, 45 s + systemd's RestartSec=10 + margin. An answered check loaded
#   from state.json is dropped by the act layer outright.
RESTART_CHECK_EXPIRY_S = 90.0

# stats.json cadence (issue #297, design 105 §5): the interval between distinct
# documents, judged as the *smallest* of the last few readsb ``now`` deltas (a missed
# document only ever inflates a delta, e.g. 10/20 s with a 15 s tick and a 10 s
# readsb). A delta is a sample only between two documents each seen fresh (neither
# the first of a run of fetches without error, whose age is unknown) and only if it
# agrees with our own monotonic clock (see _fold_liveness). Each sample is therefore
# a real measurement, so one is enough for a verdict, which means fewer needless
# restarts before a too-slow cadence is known.
CADENCE_SAMPLES = 5
CADENCE_MIN_SAMPLES = 1

# Why a restart is due (the ``reason`` of ``decoder_restart``, the ``trigger`` of
# ``decoder_restart_skipped``): the decoder stopped advancing, or the dongle reappeared
# and the container's start-up init (e.g. ultrafeeder's bias-tee enable) must re-run.
RestartReason = Literal["not_live", "reappeared"]
DecoderStatus = Literal["unknown", "live", "dead"]
DongleStatus = Literal["unknown", "present", "absent", "ambiguous"]
SkipReason = Literal[
    "not_running",
    "paused",
    "restarting",
    "missing",
    "startup_grace",
    "settling",
    "absent",
    "ambiguous",
    "backoff",
    "budget",
    "verify_window",
    "docker_unreachable",
    "stopping",  # set by the act layer: a stop was requested before the restart
    "unarmed",  # no stats.json advance ever seen for this stats URL on this host (#294)
    "stats_cadence",  # documents arrive slower than the liveness window (#297)
    "budget_reserve",  # only the slot reserved for a dead decoder is left (#298)
]
CadenceStatus = Literal["unknown", "ok", "slow", "too_slow"]


@dataclass(frozen=True)
class ActionRecord:
    """One restart attempt, persisted for the sliding-hour budget and verify window."""

    mono: float
    target: str
    reason: str


@dataclass(frozen=True)
class RestartCheck:
    """A watchdog restart whose completion is still to be confirmed (issue #296).

    ``started_at`` is the decoder's ``State.StartedAt`` observed in the tick that
    issued the restart; a different value later means something started it.
    ``answered_mono`` is when ``docker restart`` returned with an answer from the
    daemon (any exit code), None while unanswered (timed out, or never returned).
    ``returned_mono`` is when the call returned in this process, answered or not;
    it is not persisted (a check loaded from state.json has None).
    """

    mono: float
    target: str
    started_at: str | None
    answered_mono: float | None = None
    returned_mono: float | None = None


@dataclass(frozen=True)
class Persisted:
    """The part of the state that survives a watchdog restart within one boot (§4.4)."""

    actions: tuple[ActionRecord, ...] = ()
    failures: int = 0
    backoff_s: float = 0.0
    next_allowed_mono: float = 0.0
    # A dongle reappearance whose decoder restart has not been issued yet.
    reappearance_pending: bool = False
    # The watchdog's own latest restart, until it is seen to have completed.
    restart_check: RestartCheck | None = None


@dataclass(frozen=True)
class LastAction:
    mono: float
    target: str
    reason: str
    attempt: int
    dry_run: bool
    ok: bool | None = None
    rc: int | None = None


@dataclass(frozen=True)
class State:
    start_mono: float
    persisted: Persisted = field(default_factory=Persisted)
    # decoder liveness
    prev_doc_now: float | None = None
    prev_doc_samples: float | None = None
    last_advance_mono: float | None = None
    live_since_mono: float | None = None
    decoder_status: DecoderStatus = "unknown"
    stats_error: str | None = None  # this tick's stats fetch/parse error, None if a document
    # arming gate (#294): an advance was seen for this stats URL on this host, ever
    armed: bool = False
    # stats.json cadence (#297)
    streak_docs: int = 0  # distinct documents seen since the last fetch error
    prev_doc_mono: float | None = None  # when the previous distinct document was seen
    cadence_deltas: tuple[float, ...] = ()
    cadence_status: CadenceStatus = "unknown"
    # dongle
    dongle_status: DongleStatus = "unknown"
    # absent seen since the last single sighting (kept through an ambiguous phase)
    dongle_was_absent: bool = False
    dongle_device: UsbDevice | None = None
    dongle_ambiguous_count: int = 0
    dongle_seen_mono: float | None = None
    reappearances: int = 0
    # containers
    docker_reachable: bool | None = None
    decoder_observed: bool = False
    decoder_started_at: str | None = None
    container_started_mono: float | None = None
    feeder_health: tuple[tuple[str, str], ...] = ()
    # decision bookkeeping
    skip_reason: SkipReason | None = None
    trigger: RestartReason | None = None  # the restart due this tick, None if none is
    budget_exhausted_logged: bool = False
    last_action: LastAction | None = None


def initial_state(
    start_mono: float, persisted: Persisted | None = None, *, armed: bool = False
) -> State:
    return State(start_mono=start_mono, persisted=persisted or Persisted(), armed=armed)


@dataclass(frozen=True)
class Log:
    event: str
    fields: dict[str, FieldValue] = field(default_factory=dict)


@dataclass(frozen=True)
class Restart:
    target: str
    attempt: int


@dataclass(frozen=True)
class Start:
    """``docker start`` the container a watchdog restart left stopped (issue #296).

    ``check`` is the resolved restart check, restored if the start is not issued.
    """

    target: str
    check: RestartCheck


PolicyAction = Log | Restart | Start


# --- observation folding -----------------------------------------------------


def _fold_liveness(stats: StatsObs, s: State, cfg: Config, now: float, out: list[Log]) -> State:
    prev_now, prev_samples = s.prev_doc_now, s.prev_doc_samples
    last_advance = s.last_advance_mono
    doc = stats.doc
    # A fetch error ends the run: the next delta could span missed documents, and the
    # first document after it may be any age.
    deltas = s.cadence_deltas
    streak = s.streak_docs if doc is not None else 0
    doc_mono = s.prev_doc_mono
    if doc is not None and (doc.now, doc.samples_processed) != (prev_now, prev_samples):
        if (
            s.streak_docs >= 2
            and prev_now is not None
            and s.prev_doc_mono is not None
            and doc.now > prev_now
            # Plausible against our own monotonic clock: both documents were seen
            # within a tick of being written, so they were written about as far
            # apart as we saw them (slack for the tick and observe jitter). A
            # wall-clock step in readsb's `now` (NTP after boot on a Pi without RTC),
            # forwards or backwards, fails this and is not a cadence sample.
            and abs((doc.now - prev_now) - (now - s.prev_doc_mono))
            <= cfg.tick_s + cfg.liveness_window_s / 2
        ):
            deltas = (*deltas, doc.now - prev_now)[-CADENCE_SAMPLES:]
        streak = s.streak_docs + 1
        doc_mono = now
        # A new distinct document advances when its clock moved on and the decoder
        # processed samples: the counter either grew, or was reset by a readsb
        # restart that is already processing again. The reset case matters: readsb's
        # own retry loop reopens a re-enumerated dongle (layer 0) and its first
        # document carries fresh, smaller counters (fermi hardware test,
        # 2026-11-28: 70.1M -> 24.7M). Treating that as "not an advance" would
        # restart a decoder that had just recovered by itself.
        if (
            prev_now is not None
            and prev_samples is not None
            and doc.now > prev_now
            and doc.samples_processed > 0
            and doc.samples_processed != prev_samples
        ):
            last_advance = now
        prev_now, prev_samples = doc.now, doc.samples_processed

    armed = s.armed
    if not armed and last_advance is not None:
        armed = True
        out.append(Log("armed"))
    if deltas and doc_mono is not None and now - doc_mono > _cadence_stale_s(deltas, cfg):
        # No distinct document for well over the measured cadence (stats.json frozen,
        # or unreachable): the old verdict says nothing about now. Forget it, so a
        # `too_slow` verdict cannot block a dead-decoder restart forever. The run
        # ends too: the stall's end must not become a sample of its own.
        deltas = ()
        streak = 0
    cadence = _cadence_status(deltas, cfg)
    if cadence != s.cadence_status and (
        cadence in ("slow", "too_slow") or s.cadence_status in ("slow", "too_slow")
    ):
        out.append(
            Log(
                "stats_cadence",
                {
                    "status": cadence,
                    "cadence_s": round(min(deltas), 1) if deltas else None,
                    "liveness_window_s": cfg.liveness_window_s,
                },
            )
        )

    reference = s.start_mono if last_advance is None else last_advance
    age = now - reference
    status: DecoderStatus
    if last_advance is not None and age <= cfg.liveness_window_s:
        status = "live"
    elif age > cfg.liveness_window_s:
        status = "dead"
    else:
        status = "unknown"  # just started; no advance seen yet, window not elapsed

    live_since = s.live_since_mono
    if status != "live":
        live_since = None
    elif s.decoder_status != "live" or live_since is None:
        live_since = last_advance

    if status != s.decoder_status:
        if status == "live":
            out.append(Log("decoder_live"))
        elif status == "dead":
            out.append(
                Log("decoder_dead", {"since_s": round(age, 1), "stats_error": _err(stats.error)})
            )
    return replace(
        s,
        prev_doc_now=prev_now,
        prev_doc_samples=prev_samples,
        last_advance_mono=last_advance,
        live_since_mono=live_since,
        decoder_status=status,
        stats_error=stats.error,
        armed=armed,
        streak_docs=streak,
        prev_doc_mono=doc_mono,
        cadence_deltas=deltas,
        cadence_status=cadence,
    )


def _cadence_stale_s(deltas: tuple[float, ...], cfg: Config) -> float:
    """How long without a distinct document before the cadence samples are dropped."""
    return max(float(cfg.liveness_window_s), 3.0 * min(deltas))


def cadence_s(s: State) -> float | None:
    """The measured stats.json cadence (smallest recent interval), None while unknown."""
    if len(s.cadence_deltas) < CADENCE_MIN_SAMPLES:
        return None
    return float(min(s.cadence_deltas))


def _cadence_status(deltas: tuple[float, ...], cfg: Config) -> CadenceStatus:
    """``slow`` above half the liveness window (a document gap plus a tick can then
    read dead), ``too_slow`` above the window (every gap reads dead)."""
    if len(deltas) < CADENCE_MIN_SAMPLES:
        return "unknown"
    cadence = min(deltas)
    if cadence > cfg.liveness_window_s:
        return "too_slow"
    if cadence > cfg.liveness_window_s / 2:
        return "slow"
    return "ok"


def _err(error: str | None) -> str:
    """The stats error for a log line: ``none`` when documents merely stopped advancing."""
    return "none" if error is None else error


def _device_key(dev: UsbDevice) -> tuple[str, int | None, int | None]:
    return (dev.sysfs, dev.busnum, dev.devnum)


def _fold_dongle(dongle: DongleObs, s: State, now: float, out: list[Log]) -> State:
    status = dongle.status
    if status == "absent":
        if s.dongle_status != "absent":
            out.append(Log("dongle_absent"))
        return replace(s, dongle_status="absent", dongle_ambiguous_count=0, dongle_was_absent=True)

    if status == "ambiguous":
        count = len(dongle.matches)
        if s.dongle_status != "ambiguous" or s.dongle_ambiguous_count != count:
            out.append(Log("dongle_ambiguous", {"count": count}))
        return replace(s, dongle_status="ambiguous", dongle_ambiguous_count=count)

    dev = dongle.matches[0]
    prev = s.dongle_device
    if s.dongle_status == "unknown" or (
        s.dongle_status == "ambiguous" and prev is None and not s.dongle_was_absent
    ):
        # First sighting since the watchdog started: settle from here (conservative),
        # but it is not a reappearance. Also when the only earlier sightings were
        # ambiguous (two matches, one since removed, issue #299): the remaining dongle
        # may never have moved, so there is nothing it "reappeared" from. Not when
        # the dongle was absent before the ambiguous phase: then it did reappear.
        out.append(_present_log(dev))
        return replace(
            s,
            dongle_status="present",
            dongle_device=dev,
            dongle_seen_mono=now,
            dongle_ambiguous_count=0,
            dongle_was_absent=False,
        )
    changed = prev is None or _device_key(prev) != _device_key(dev)
    if s.dongle_status == "absent" or changed or s.dongle_was_absent:
        out.append(
            Log(
                "dongle_reappeared",
                {"old": "none" if prev is None else prev.label(), "new": dev.label()},
            )
        )
        return replace(
            s,
            dongle_status="present",
            dongle_device=dev,
            dongle_seen_mono=now,
            dongle_ambiguous_count=0,
            dongle_was_absent=False,
            reappearances=s.reappearances + 1,
        )
    if s.dongle_status != "present":  # ambiguous -> the same single device again
        out.append(_present_log(dev))
    return replace(s, dongle_status="present", dongle_device=dev, dongle_ambiguous_count=0)


def _present_log(dev: UsbDevice) -> Log:
    return Log("dongle_present", {"sysfs": dev.sysfs, "bus": dev.busnum, "dev": dev.devnum})


def _fold_docker(docker: DockerObs, prev: State, s: State, now: float, out: list[Log]) -> State:
    if not docker.reachable:
        if s.docker_reachable is not False:
            out.append(Log("docker_unreachable"))
        return replace(s, docker_reachable=False)

    s = replace(s, docker_reachable=True)
    decoder = docker.decoder
    started = decoder.started_at if decoder is not None and decoder.exists else None
    if not s.decoder_observed:
        s = replace(s, decoder_observed=True, decoder_started_at=started)
    elif started != s.decoder_started_at:
        s = replace(
            s,
            decoder_started_at=started,
            container_started_mono=now if started is not None else s.container_started_mono,
        )
        if (
            started is not None
            and s.dongle_status == "present"
            and s.reappearances == prev.reappearances
            and s.persisted.reappearance_pending
        ):
            # Someone (an operator, compose) started the container with the dongle
            # present: its start-up init re-ran, so the pending restart is done. A start
            # while the dongle is absent or ambiguous, or in the tick of a further
            # reappearance, keeps it. The watchdog's own restart already cleared it.
            s = replace(s, persisted=replace(s.persisted, reappearance_pending=False))

    health = dict(s.feeder_health)
    for name, container in docker.feeders.items():
        new = "unknown" if container is None else container.summary()
        old = health.get(name, "unknown")
        if new != old:
            out.append(Log("feeder_health", {"name": name, "old": old, "new": new}))
            health[name] = new
    return replace(s, feeder_health=tuple(sorted(health.items())))


# --- decision ----------------------------------------------------------------


def recent_actions(persisted: Persisted, now: float) -> tuple[ActionRecord, ...]:
    """Actions inside the sliding monotonic hour ending at ``now``."""
    return tuple(a for a in persisted.actions if 0.0 <= now - a.mono < HOUR_S)


def budget_left(persisted: Persisted, cfg: Config, now: float) -> int:
    return max(0, cfg.budget_per_hour - len(recent_actions(persisted, now)))


def backoff_for_attempt(attempt: int, cfg: Config) -> float:
    """Backoff applied after ``attempt`` consecutive failed attempts (doubling, capped)."""
    exponent = min(max(attempt - 1, 0), 32)
    return float(min(cfg.backoff_initial_s * (2**exponent), cfg.backoff_max_s))


def reappearance_budget(cfg: Config) -> int:
    """Hourly restarts a reappearance may use: all but one, which stays reserved for a
    dead decoder (issue #298). With a budget of 1 nothing can be reserved."""
    return max(1, cfg.budget_per_hour - 1)


def _skip_reason(
    obs: Observation,
    s: State,
    cfg: Config,
    now: float,
    recent: tuple[ActionRecord, ...],
    trigger: RestartReason,
) -> SkipReason | None:
    if not s.armed:
        return "unarmed"
    if trigger == "not_live" and s.cadence_status == "too_slow":
        return "stats_cadence"
    # The dead-decoder path also gives readsb's own retry loop its grace; a
    # reappearance restart only waits for the flap burst to end.
    settle_s = cfg.settle_s + (cfg.decoder_grace_s if trigger == "not_live" else 0)
    if not obs.docker.reachable:
        return "docker_unreachable"
    decoder = obs.docker.decoder
    if decoder is None or not decoder.exists:
        return "missing"
    if not decoder.running:
        return "not_running"
    if decoder.paused:
        return "paused"  # never `docker restart` a container someone paused
    if decoder.restarting:
        return "restarting"  # Docker's own restart policy is already cycling it
    if s.dongle_status == "absent":
        return "absent"
    if s.dongle_status == "ambiguous":
        return "ambiguous"
    if (
        s.dongle_status != "present"
        or s.dongle_seen_mono is None
        or now - s.dongle_seen_mono < settle_s
    ):
        return "settling"
    actions = s.persisted.actions
    if actions and now - actions[-1].mono < cfg.restart_verify_s:
        return "verify_window"
    started = s.start_mono
    if s.container_started_mono is not None:
        started = max(started, s.container_started_mono)
    if now - started < cfg.startup_grace_s:
        return "startup_grace"
    if len(recent) >= cfg.budget_per_hour:
        return "budget"
    if trigger == "reappeared" and len(recent) >= reappearance_budget(cfg):
        return "budget_reserve"
    if now < s.persisted.next_allowed_mono:
        return "backoff"
    return None


def _fold_pending(prev: State, s: State, cfg: Config) -> bool:
    """Whether a reappearance restart is pending after this tick's observation."""
    if not cfg.restart_on_reappearance:
        return False  # setting 0: never set; a flag loaded from an earlier run is dropped
    # A reappearance, never the first sighting at start (which does not count one).
    # A further one while pending keeps it pending; _fold_dongle re-armed the settle.
    return s.persisted.reappearance_pending or s.reappearances > prev.reappearances


def _trigger(s: State, cfg: Config, now: float) -> RestartReason | None:
    """The restart due this tick, before the gates; ``reappeared`` wins over ``not_live``."""
    if (
        cfg.restart_on_reappearance
        and s.persisted.reappearance_pending
        and s.dongle_status == "present"
        and s.dongle_seen_mono is not None
        and now - s.dongle_seen_mono >= cfg.settle_s
    ):
        return "reappeared"
    if s.decoder_status == "dead":
        return "not_live"
    return None


def _fold_restart_check(
    obs: Observation, s: State, cfg: Config, now: float, out: list[Log]
) -> tuple[RestartCheck | None, Start | None]:
    """Resolve the pending check of the watchdog's own latest restart (issue #296).

    Returns the check to keep (None once resolved) and the follow-up ``Start`` when
    the restart demonstrably left the decoder stopped. Never starts a container that
    anything (the restart itself, an operator, compose) started after the restart
    was issued (a different StartedAt), nor one that was removed or is running.
    """
    check = s.persisted.restart_check
    if check is None:
        return None, None
    age = now - check.mono
    if check.target != cfg.decoder_container:
        return None, None
    # (An answered check needs no expiry: this observation resolves or drops it.)
    if check.answered_mono is None:
        since = age if check.returned_mono is None else now - check.returned_mono
        limit = RESTART_CHECK_EXPIRY_S if check.returned_mono is None else UNANSWERED_AFTER_RETURN_S
        if since > limit:
            return None, None
    if not obs.docker.reachable:
        # An answered check is only good for the first observation after the call.
        return (None if check.answered_mono is not None else check), None
    decoder = obs.docker.decoder
    if decoder is None or not decoder.exists:
        return None, None
    if decoder.started_at != check.started_at:
        return None, None  # started since the restart was issued: it completed
    if decoder.running:
        # Answered: the restart never stopped it (restart_failed was logged), so a
        # stop from now on is someone else's. Unanswered: same once the stop phase
        # is over; before that it may still be stopping.
        if check.answered_mono is not None or age >= INCOMPLETE_RESTART_S:
            return None, None
        return check, None
    if check.answered_mono is None and age < INCOMPLETE_RESTART_S:
        return check, None
    out.append(
        Log(
            "restart_incomplete",
            {"target": check.target, "since_s": round(age, 1), "dry_run": cfg.dry_run},
        )
    )
    if cfg.dry_run:
        return None, None
    out.append(Log("decoder_start", {"reason": "restart_incomplete", "target": check.target}))
    return None, Start(target=check.target, check=check)


def decide(
    obs: Observation, state: State, cfg: Config, now_mono: float
) -> tuple[list[PolicyAction], State]:
    """Fold one observation into the state and decide whether to restart the decoder."""
    now = now_mono
    logs: list[Log] = []
    s = _fold_liveness(obs.stats, state, cfg, now, logs)
    s = _fold_dongle(obs.dongle, s, now, logs)
    s = _fold_docker(obs.docker, state, s, now, logs)

    check, start = _fold_restart_check(obs, s, cfg, now, logs)
    recent = recent_actions(s.persisted, now)
    persisted = replace(
        s.persisted,
        actions=recent,
        reappearance_pending=_fold_pending(state, s, cfg),
        restart_check=check,
    )
    # Liveness counts from the latest attempt: a decoder that stayed live across a
    # short restart (shorter than the liveness window) was live before it, which is no
    # evidence the attempt helped. And a reappearance restart still pending means the
    # condition persists. So a dongle flapping every minute still escalates the backoff.
    last_action_mono = persisted.actions[-1].mono if persisted.actions else 0.0
    if (
        s.decoder_status == "live"
        and not persisted.reappearance_pending
        and s.live_since_mono is not None
        and now - max(s.live_since_mono, last_action_mono) >= cfg.backoff_reset_live_s
        and (persisted.failures or persisted.backoff_s or persisted.next_allowed_mono)
    ):
        persisted = replace(persisted, failures=0, backoff_s=0.0, next_allowed_mono=0.0)
    s = replace(s, persisted=persisted)
    if len(recent) < cfg.budget_per_hour:
        s = replace(s, budget_exhausted_logged=False)

    actions: list[PolicyAction] = []
    trigger = _trigger(s, cfg, now)
    if trigger is None:
        actions.extend(logs)
        if start is not None:
            actions.append(start)
        return actions, replace(s, skip_reason=None, trigger=None)

    reason = _skip_reason(obs, s, cfg, now, recent, trigger)
    if (
        reason == "budget_reserve"
        and s.decoder_status == "dead"
        and _skip_reason(obs, s, cfg, now, recent, "not_live") is None
    ):
        # The reserved slot is the dead decoder's: restart for it (which also re-runs
        # the init the pending reappearance wanted), since its own gates allow it.
        trigger, reason = "not_live", None
    if reason is not None:
        if (reason, trigger) != (s.skip_reason, s.trigger):
            logs.append(Log("decoder_restart_skipped", _skip_fields(s, reason, trigger)))
        if reason == "budget" and not s.budget_exhausted_logged:
            until = recent[0].mono + HOUR_S - now
            logs.append(Log("budget_exhausted", {"until_s": round(until, 1)}))
            s = replace(s, budget_exhausted_logged=True)
        actions.extend(logs)
        if start is not None:
            actions.append(start)
        return actions, replace(s, skip_reason=reason, trigger=trigger)

    # One restart serves both triggers (it re-runs the container init either way), so
    # it clears a pending reappearance. Same budget/backoff/verify accounting for both.
    attempt = persisted.failures + 1
    backoff = backoff_for_attempt(attempt, cfg)
    target = cfg.decoder_container
    persisted = Persisted(
        actions=(*recent, ActionRecord(mono=now, target=target, reason=trigger)),
        failures=attempt,
        backoff_s=backoff,
        next_allowed_mono=now + cfg.restart_verify_s + backoff,
        reappearance_pending=False,
        restart_check=None
        if cfg.dry_run
        else RestartCheck(mono=now, target=target, started_at=s.decoder_started_at),
    )
    logs.append(
        Log(
            "decoder_restart",
            {
                "reason": trigger,
                "attempt": attempt,
                "backoff_s": backoff,
                "dry_run": cfg.dry_run,
                "stats_error": _err(s.stats_error),
            },
        )
    )
    actions.extend(logs)
    if not cfg.dry_run:
        actions.append(Restart(target=target, attempt=attempt))
    last = LastAction(mono=now, target=target, reason=trigger, attempt=attempt, dry_run=cfg.dry_run)
    return actions, replace(
        s, persisted=persisted, skip_reason=None, trigger=trigger, last_action=last
    )


def _skip_fields(state: State, reason: SkipReason, trigger: RestartReason) -> dict[str, FieldValue]:
    return {"reason": reason, "trigger": trigger, "stats_error": _err(state.stats_error)}


def skip_fields(state: State, reason: SkipReason) -> dict[str, FieldValue]:
    """The fields of a ``decoder_restart_skipped`` line decided outside :func:`decide`.

    ``state`` is the state :func:`decide` returned with the restart that was dropped.
    """
    return _skip_fields(state, reason, state.trigger or "not_live")


def cancel_restart(before: State, after: State, reason: SkipReason) -> State:
    """Undo the restart ``after`` decided (``before`` = the state it was decided from).

    The attempt never happened: budget, backoff and ``last_action`` stay as they were.
    A dropped reappearance restart stays pending, so it is issued later (or by the
    next watchdog process, from ``state.json``).
    """
    pending = before.persisted.reappearance_pending or after.trigger == "reappeared"
    return replace(
        after,
        persisted=replace(before.persisted, reappearance_pending=pending),
        last_action=before.last_action,
        skip_reason=reason,
    )


def record_restart_result(state: State, ok: bool, rc: int, now: float) -> State:
    """Attach the outcome of the restart just executed to ``last_action``, and mark
    its restart check answered when the daemon answered (``rc`` is not -1: the
    client neither timed out nor failed to run)."""
    check = state.persisted.restart_check
    if check is not None:
        check = replace(check, returned_mono=now, answered_mono=now if rc != -1 else None)
        state = replace(state, persisted=replace(state.persisted, restart_check=check))
    if state.last_action is None:
        return state
    return replace(state, last_action=replace(state.last_action, ok=ok, rc=rc))
