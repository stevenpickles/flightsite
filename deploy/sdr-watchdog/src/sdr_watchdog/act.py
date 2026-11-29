"""Act / persist / report: execute policy actions and run the tick loop.

All I/O primitives are injected (:class:`Deps`) so the whole loop runs under test
with fakes: observer, docker runner, monotonic clock, state store, arm store, boot
id, notifier and logger.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

from sdr_watchdog import __version__
from sdr_watchdog.config import Config
from sdr_watchdog.logfmt import Logger, excerpt
from sdr_watchdog.observe import Observation, Runner
from sdr_watchdog.policy import (
    Log,
    PolicyAction,
    Restart,
    Start,
    State,
    budget_left,
    cadence_s,
    cancel_restart,
    decide,
    initial_state,
    record_restart_result,
    skip_fields,
)
from sdr_watchdog.state import ArmStore, StateStore

STATUS_VERSION = 1
# Consecutive failed ticks (≈ 1 min at the default 5 s tick) after which the loop gives
# up: exit 1 and let systemd restart it, instead of petting WATCHDOG=1 while doing nothing.
MAX_CONSECUTIVE_TICK_ERRORS = 12


class TickErrorLimitError(Exception):
    """Observing/deciding failed ``consecutive`` ticks in a row (last: ``error``)."""

    def __init__(self, error: str, consecutive: int) -> None:
        super().__init__(f"{consecutive} consecutive tick errors, last {error}")
        self.error = error
        self.consecutive = consecutive


@dataclass(frozen=True)
class RestartOutcome:
    ok: bool
    rc: int
    stderr: str


def restart_container(run: Runner, docker: str, name: str, timeout_s: float) -> RestartOutcome:
    """``docker restart -t 20 <name>`` via argv."""
    return _docker_action(run, [docker, "restart", "-t", "20", name], timeout_s)


def start_container(run: Runner, docker: str, name: str, timeout_s: float) -> RestartOutcome:
    """``docker start <name>`` via argv: only ever the follow-up to a watchdog restart
    that left the container stopped (issue #296, policy ``Start``)."""
    return _docker_action(run, [docker, "start", name], timeout_s)


def _docker_action(run: Runner, argv: list[str], timeout_s: float) -> RestartOutcome:
    try:
        result = run(argv, timeout_s)
    except subprocess.TimeoutExpired:
        return RestartOutcome(ok=False, rc=-1, stderr=f"timed out after {timeout_s:g}s")
    except (OSError, subprocess.SubprocessError) as exc:
        return RestartOutcome(ok=False, rc=-1, stderr=f"{type(exc).__name__}: {exc}")
    return RestartOutcome(ok=result.returncode == 0, rc=result.returncode, stderr=result.stderr)


def status_document(state: State, cfg: Config, now: float) -> dict[str, Any]:
    """The ``status.json`` document (§4.4) — derived only from state and effective config."""
    dev = state.dongle_device if state.dongle_status == "present" else None
    advance = state.last_advance_mono
    advance_age = None if advance is None else round(now - advance, 1)
    last = None if state.last_action is None else asdict(state.last_action)
    return {
        "version": STATUS_VERSION,
        "updated_mono": now,
        "dongle": {
            "present": state.dongle_status in ("present", "ambiguous"),
            "sysfs": None if dev is None else dev.sysfs,
            "busnum": None if dev is None else dev.busnum,
            "devnum": None if dev is None else dev.devnum,
            "reappearances": state.reappearances,
        },
        "decoder": {
            "live": state.decoder_status == "live",
            "last_advance_age_s": advance_age,
        },
        "last_action": last,
        "budget_left": budget_left(state.persisted, cfg, now),
        "dry_run": cfg.dry_run,
        # slice 105 (additive, same version): arming gate, stats cadence, and whether
        # the watchdog's latest restart is still awaiting confirmation.
        "armed": state.armed,
        "stats_cadence_s": cadence_s(state),
        "restart_unconfirmed": state.persisted.restart_check is not None,
    }


def action_to_json(action: PolicyAction) -> dict[str, Any]:
    if isinstance(action, Log):
        return {"type": "log", "event": action.event, "fields": dict(action.fields)}
    if isinstance(action, Start):
        return {"type": "start", "target": action.target}
    return {"type": "restart", "target": action.target, "attempt": action.attempt}


@dataclass(frozen=True)
class TickResult:
    now: float
    observation: Observation
    actions: list[PolicyAction]
    state: State

    def to_json(self) -> dict[str, Any]:
        return {
            "now_mono": self.now,
            "observation": asdict(self.observation),
            "decision": {
                "decoder": self.state.decoder_status,
                "dongle": self.state.dongle_status,
                "skip_reason": self.state.skip_reason,
                "trigger": self.state.trigger,
                "actions": [action_to_json(a) for a in self.actions],
            },
        }


@dataclass(frozen=True)
class Deps:
    observe: Callable[[], Observation]
    run: Runner
    clock: Callable[[], float]
    store: StateStore
    arm_store: ArmStore
    boot_id: Callable[[], str]
    logger: Logger
    notify: Callable[[str], None]


@dataclass(frozen=True)
class _Plan:
    """One tick's observation and decision, before anything is acted on or written."""

    now: float
    observation: Observation
    actions: list[PolicyAction]
    state: State


def _never() -> bool:
    return False


def _skip_for_stop(
    actions: list[PolicyAction], before: State, after: State
) -> tuple[list[PolicyAction], State]:
    """Drop the restart a stop request overtook; keep budget and backoff as ``before``
    (and a reappearance restart pending)."""
    kept: list[PolicyAction] = [
        a
        for a in actions
        if not isinstance(a, Restart) and not (isinstance(a, Log) and a.event == "decoder_restart")
    ]
    kept.append(Log("decoder_restart_skipped", skip_fields(after, "stopping")))
    return kept, cancel_restart(before, after, "stopping")


class Watchdog:
    """Owns the policy state between ticks and performs the I/O around ``decide``.

    ``persist=False`` (``--once``) never writes ``state.json`` or ``status.json``.
    ``should_stop`` reports a pending stop request (SIGTERM/SIGINT): it is checked
    before the first tick and before every restart, so a stop that arrives during
    observe/decide never leads to a ``docker restart`` afterwards.
    """

    def __init__(
        self,
        cfg: Config,
        deps: Deps,
        *,
        persist: bool = True,
        should_stop: Callable[[], bool] = _never,
    ) -> None:
        self.cfg = cfg
        self.deps = deps
        self.persist = persist
        self.should_stop = should_stop
        self._boot_id = ""
        self._saved: Any = None
        self._tick_error: str | None = None
        self._tick_errors = 0
        self._armed_saved = False
        self._armed_save_error: str | None = None
        self.state: State | None = None

    @property
    def _writes_state(self) -> bool:
        # Dry-run simulates actions in memory only, so it never consumes the real budget.
        return self.persist and not self.cfg.dry_run

    def start(self) -> None:
        d = self.deps
        d.logger.event("start", {"version": __version__, "dry_run": self.cfg.dry_run})
        d.logger.event("config", dict(self.cfg.env_items()))
        self._boot_id = d.boot_id()
        now = d.clock()
        max_wait = float(self.cfg.restart_verify_s + self.cfg.backoff_max_s)
        loaded = d.store.load(self._boot_id, now, max_wait_s=max_wait)
        if loaded.discarded is not None:
            d.logger.event("state_discarded", {"reason": loaded.discarded, "file": "state.json"})
        armed = d.arm_store.load(self.cfg.stats_url)
        if armed.discarded is not None:
            d.logger.event("state_discarded", {"reason": armed.discarded, "file": "armed.json"})
        if not armed.armed:
            # Arming gate (issue #294): a wrong SDRWD_STATS_URL never sees an advance,
            # so it must not read as a dead decoder to restart.
            d.logger.event("unarmed", {"stats_url": self.cfg.stats_url})
        self._armed_saved = armed.armed
        persisted = loaded.persisted
        check = persisted.restart_check
        if check is not None and check.answered_mono is not None:
            # An answered restart is resolved by the first observation after it, in
            # the process that issued it; after a watchdog restart a stopped decoder
            # may be someone else's doing (ADR-0018 decision 8).
            persisted = replace(persisted, restart_check=None)
        self.state = initial_state(now, persisted, armed=armed.armed)
        self._saved = loaded.persisted if loaded.discarded is None else None

    def _save_state(self, state: State) -> None:
        if self._writes_state and state.persisted != self._saved:
            self.deps.store.save(state.persisted, self._boot_id)
            self._saved = state.persisted

    def tick(self) -> TickResult:
        return self._execute(self._plan())

    def _plan(self) -> _Plan:
        """Observe and decide. Writes nothing; an exception here loses only this tick."""
        if self.state is None:
            raise RuntimeError("Watchdog.start() was not called")
        d = self.deps
        observation = d.observe()
        # One observe may take up to the HTTP timeout + 10 s per docker inspect; pet
        # systemd's watchdog here so that gap and a restart are bounded separately.
        d.notify("WATCHDOG=1")
        now = d.clock()
        actions, state = decide(observation, self.state, self.cfg, now)
        if any(isinstance(a, Restart) for a in actions) and self.should_stop():
            actions, state = _skip_for_stop(actions, self.state, state)
        return _Plan(now=now, observation=observation, actions=actions, state=state)

    def _execute(self, plan: _Plan) -> TickResult:
        """Log, act and persist. Failures here (state.json, status.json) are fatal."""
        d = self.deps
        now, actions, state = plan.now, plan.actions, plan.state
        for action in actions:
            if isinstance(action, Log):
                d.logger.event(action.event, action.fields)
            elif isinstance(action, Restart):
                state = self._restart(action, state)
            elif isinstance(action, Start):
                state = self._start(action, state)
        self._save_state(state)
        if self.persist:
            self._save_armed(state)
            d.store.save_status(status_document(state, self.cfg, now))
        self.state = state
        return TickResult(now=now, observation=plan.observation, actions=actions, state=state)

    def _restart(self, action: Restart, state: State) -> State:
        if self.cfg.dry_run or not self.persist:
            return state  # belt and braces: the policy emits no Restart in dry-run
        if self.should_stop() and self.state is not None:
            # Last check right before acting: a stop that landed after _plan (during
            # the log writes) still wins. The attempt never happened, so keep the
            # previous budget and backoff (and a reappearance restart pending).
            self.deps.logger.event("decoder_restart_skipped", skip_fields(state, "stopping"))
            return cancel_restart(self.state, state, "stopping")
        # Persist the attempt BEFORE acting, so a crash cannot reset the budget.
        self._save_state(state)
        # A restart may block for up to SDRWD_DOCKER_TIMEOUT_S; pet systemd's watchdog
        # first so a slow but healthy restart cannot get this process killed.
        self.deps.notify("WATCHDOG=1")
        outcome = restart_container(
            self.deps.run, self.cfg.docker, action.target, float(self.cfg.docker_timeout_s)
        )
        if not outcome.ok:
            self.deps.logger.event(
                "restart_failed", {"rc": outcome.rc, "stderr": excerpt(outcome.stderr)}
            )
        return record_restart_result(state, outcome.ok, outcome.rc, self.deps.clock())

    def _save_armed(self, state: State) -> None:
        """Record arming durably (also in dry-run: it is an observation, not an action).

        Not fatal: the gate is kept in memory and the write is retried every tick
        until it succeeds; failing here must not take the watchdog down.
        """
        if not state.armed or self._armed_saved:
            return
        try:
            self.deps.arm_store.save(self.cfg.stats_url)
        except OSError as exc:
            # Retried every tick; logged once per change of error type.
            error = type(exc).__name__
            if error != self._armed_save_error:
                self.deps.logger.event("armed_save_failed", {"error": error})
            self._armed_save_error = error
            return
        self._armed_saved = True
        self._armed_save_error = None

    def _start(self, action: Start, state: State) -> State:
        if self.cfg.dry_run or not self.persist:
            return state  # belt and braces: the policy emits no Start in dry-run
        if self.should_stop():
            # Not issued: keep the check in state.json. The next process decides again
            # only for an unanswered restart (within 90 s of issue); it drops an
            # answered one, so then no start follows.
            self.deps.logger.event(
                "decoder_start_skipped", {"reason": "stopping", "target": action.target}
            )
            return replace(state, persisted=replace(state.persisted, restart_check=action.check))
        # The check is already cleared in ``state``: persist that first, so a crash
        # mid-start cannot lead to a second start.
        self._save_state(state)
        self.deps.notify("WATCHDOG=1")
        outcome = start_container(
            self.deps.run, self.cfg.docker, action.target, float(self.cfg.docker_timeout_s)
        )
        if not outcome.ok:
            self.deps.logger.event(
                "start_failed", {"rc": outcome.rc, "stderr": excerpt(outcome.stderr)}
            )
        return state

    def _drop_answered_check(self) -> None:
        """An answered restart check is only good for the first observation after the
        call; a failed tick is that observation lost, so a stop seen later could be
        anyone's (ADR-0018 decision 8). Persisted with the next good tick."""
        state = self.state
        if state is None:
            return
        check = state.persisted.restart_check
        if check is not None and check.answered_mono is not None:
            self.state = replace(state, persisted=replace(state.persisted, restart_check=None))

    def _guarded_tick(self) -> None:
        """One loop tick: an unexpected error while observing/deciding is logged (once
        per change of error type) and the loop carries on, until
        ``MAX_CONSECUTIVE_TICK_ERRORS`` ticks in a row failed (:class:`TickErrorLimitError`);
        errors acting on the decision or writing state.json/status.json propagate (the
        process exits 1).
        """
        try:
            plan = self._plan()
        except Exception as exc:
            error = type(exc).__name__
            if error != self._tick_error:
                self.deps.logger.event("tick_error", {"error": error})
            self._tick_error = error
            self._tick_errors += 1
            self._drop_answered_check()
            if self._tick_errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                raise TickErrorLimitError(error, self._tick_errors) from exc
            return
        self._tick_error = None
        self._tick_errors = 0
        self._execute(plan)

    def run(self, wait: Callable[[float], bool]) -> None:
        """Tick until ``wait(seconds)`` returns True or ``should_stop()`` holds."""
        if self.should_stop():
            return
        ready = False
        while True:
            began = self.deps.clock()
            self._guarded_tick()
            if not ready:
                self.deps.notify("READY=1")
                ready = True
            self.deps.notify("WATCHDOG=1")
            elapsed = self.deps.clock() - began
            if wait(max(0.0, self.cfg.tick_s - elapsed)):
                return


def monotonic() -> float:
    return time.monotonic()
