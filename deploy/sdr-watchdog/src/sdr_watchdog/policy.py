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
]


@dataclass(frozen=True)
class ActionRecord:
    """One restart attempt, persisted for the sliding-hour budget and verify window."""

    mono: float
    target: str
    reason: str


@dataclass(frozen=True)
class Persisted:
    """The part of the state that survives a watchdog restart within one boot (§4.4)."""

    actions: tuple[ActionRecord, ...] = ()
    failures: int = 0
    backoff_s: float = 0.0
    next_allowed_mono: float = 0.0
    # A dongle reappearance whose decoder restart has not been issued yet.
    reappearance_pending: bool = False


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
    # dongle
    dongle_status: DongleStatus = "unknown"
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


def initial_state(start_mono: float, persisted: Persisted | None = None) -> State:
    return State(start_mono=start_mono, persisted=persisted or Persisted())


@dataclass(frozen=True)
class Log:
    event: str
    fields: dict[str, FieldValue] = field(default_factory=dict)


@dataclass(frozen=True)
class Restart:
    target: str
    attempt: int


PolicyAction = Log | Restart


# --- observation folding -----------------------------------------------------


def _fold_liveness(stats: StatsObs, s: State, cfg: Config, now: float, out: list[Log]) -> State:
    prev_now, prev_samples = s.prev_doc_now, s.prev_doc_samples
    last_advance = s.last_advance_mono
    doc = stats.doc
    if doc is not None and (doc.now, doc.samples_processed) != (prev_now, prev_samples):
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
    )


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
        return replace(s, dongle_status="absent", dongle_ambiguous_count=0)

    if status == "ambiguous":
        count = len(dongle.matches)
        if s.dongle_status != "ambiguous" or s.dongle_ambiguous_count != count:
            out.append(Log("dongle_ambiguous", {"count": count}))
        return replace(s, dongle_status="ambiguous", dongle_ambiguous_count=count)

    dev = dongle.matches[0]
    prev = s.dongle_device
    if s.dongle_status == "unknown":
        # First sighting since the watchdog started: settle from here (conservative),
        # but it is not a reappearance.
        out.append(_present_log(dev))
        return replace(
            s,
            dongle_status="present",
            dongle_device=dev,
            dongle_seen_mono=now,
            dongle_ambiguous_count=0,
        )
    changed = prev is None or _device_key(prev) != _device_key(dev)
    if s.dongle_status == "absent" or changed:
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


def _skip_reason(
    obs: Observation,
    s: State,
    cfg: Config,
    now: float,
    recent: tuple[ActionRecord, ...],
    settle_s: float,
) -> SkipReason | None:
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
    if now < s.persisted.next_allowed_mono:
        return "backoff"
    return None


def _fold_pending(prev: State, s: State, cfg: Config) -> bool:
    """Whether a reappearance restart is pending after this tick's observation."""
    if not cfg.restart_on_reappearance:
        # Setting 0: never set; a flag loaded from an earlier run is dropped once the
        # dongle is gone (it is never acted on meanwhile).
        return s.persisted.reappearance_pending and s.dongle_status != "absent"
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


def decide(
    obs: Observation, state: State, cfg: Config, now_mono: float
) -> tuple[list[PolicyAction], State]:
    """Fold one observation into the state and decide whether to restart the decoder."""
    now = now_mono
    logs: list[Log] = []
    s = _fold_liveness(obs.stats, state, cfg, now, logs)
    s = _fold_dongle(obs.dongle, s, now, logs)
    s = _fold_docker(obs.docker, state, s, now, logs)

    recent = recent_actions(s.persisted, now)
    persisted = replace(
        s.persisted, actions=recent, reappearance_pending=_fold_pending(state, s, cfg)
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
        return actions, replace(s, skip_reason=None, trigger=None)

    # The dead-decoder path also gives readsb's own retry loop its grace; a
    # reappearance restart only waits for the flap burst to end.
    settle = cfg.settle_s + (cfg.decoder_grace_s if trigger == "not_live" else 0)
    reason = _skip_reason(obs, s, cfg, now, recent, settle)
    if reason is not None:
        if (reason, trigger) != (s.skip_reason, s.trigger):
            logs.append(Log("decoder_restart_skipped", _skip_fields(s, reason, trigger)))
        if reason == "budget" and not s.budget_exhausted_logged:
            until = recent[0].mono + HOUR_S - now
            logs.append(Log("budget_exhausted", {"until_s": round(until, 1)}))
            s = replace(s, budget_exhausted_logged=True)
        actions.extend(logs)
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


def record_restart_result(state: State, ok: bool, rc: int) -> State:
    """Attach the outcome of the restart just executed to ``last_action``."""
    if state.last_action is None:
        return state
    return replace(state, last_action=replace(state.last_action, ok=ok, rc=rc))
