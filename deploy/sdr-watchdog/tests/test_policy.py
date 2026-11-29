"""Policy scenarios end to end: Watchdog + decide() over fakes on a fake monotonic clock."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_watchdog.config import Config
from sdr_watchdog.logfmt import FieldValue
from sdr_watchdog.observe import (
    DockerObs,
    DongleObs,
    Observation,
    StatsDoc,
    StatsObs,
    UsbDevice,
)
from sdr_watchdog.policy import (
    Log,
    Persisted,
    Restart,
    backoff_for_attempt,
    decide,
    initial_state,
    reappearance_budget,
)
from tests.fakes import BOOT_B, FakeContainer, FakeDocker, Harness

CFG = Config()
SETTLE_TOTAL = CFG.settle_s + CFG.decoder_grace_s


def started(tmp_path: Path, cfg: Config | None = None, **kwargs: object) -> Harness:
    """A harness with the dongle plugged, started, past startup grace, decoder live."""
    h = Harness(tmp_path, cfg, **kwargs)  # type: ignore[arg-type]
    h.sysfs.plug(devnum=2)
    h.start()
    h.tick()
    h.run_for(CFG.startup_grace_s + 10)
    return h


def decoder(h: Harness) -> str:
    """The latest decoder status (a plain str so mypy does not narrow across ticks)."""
    return h.results[-1].state.decoder_status


def skip_reason(h: Harness) -> str | None:
    """The latest skip reason (widened so mypy does not narrow across ticks)."""
    return h.results[-1].state.skip_reason


def revive_on_restart(h: Harness) -> list[float]:
    """Make a restart bring readsb back (counters reset); return the restart times."""
    times: list[float] = []

    def hook() -> None:
        times.append(h.clock.now)
        h.stats.alive = True
        h.stats.reset_counters()

    h.docker.on_restart.append(hook)
    return times


def record_restarts(h: Harness) -> list[float]:
    times: list[float] = []
    h.docker.on_restart.append(lambda: times.append(h.clock.now))
    return times


def no_reappear(cfg: Config = CFG) -> Config:
    """``cfg`` with SDRWD_RESTART_ON_REAPPEARANCE=0 (pure layer-0 self-recovery)."""
    return replace(cfg, restart_on_reappearance=False)


def pending(h: Harness) -> bool:
    """Whether a reappearance restart is pending after the latest tick."""
    return h.results[-1].state.persisted.reappearance_pending


def reappear(h: Harness, devnum: int = 7) -> float:
    """Re-enumerate the dongle (new devnum) between two ticks; return the tick that saw it."""
    before = len(h.named("dongle_reappeared"))
    h.sysfs.plug(devnum=devnum)
    h.step()
    assert len(h.named("dongle_reappeared")) == before + 1
    return h.clock.now


def restart_reasons(h: Harness) -> list[str]:
    return [e["reason"] for e in h.named("decoder_restart")]


# --- liveness ----------------------------------------------------------------


def test_healthy_decoder_is_live_and_never_restarted(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.run_for(3600)
    assert h.restarts() == 0
    assert len(h.named("decoder_live")) == 1
    assert h.named("decoder_dead") == []
    assert h.named("decoder_restart_skipped") == []


def test_quiet_airspace_is_not_a_dead_decoder(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.stats.messages_flat = True  # no aircraft: messages flat, samples still advancing
    h.run_for(1800)
    assert h.restarts() == 0
    assert h.named("decoder_dead") == []
    assert decoder(h) == "live"


def test_unchanged_document_on_consecutive_ticks_is_neither_advance_nor_death(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    h.stats.frozen = h.stats(h.cfg.stats_url, 3.0)  # readsb stops rewriting the file
    # Inside the liveness window an identical document is not a death...
    h.run_for(CFG.liveness_window_s - 10)
    assert decoder(h) == "live"
    assert h.named("decoder_dead") == []
    # ...but no advance for longer than the window is.
    h.run_for(15)
    assert decoder(h) == "dead"
    assert len(h.named("decoder_dead")) == 1


def test_now_advancing_with_flat_samples_is_dead(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.stats.alive = False  # readsb still writes stats.json but processes no samples
    h.run_for(CFG.liveness_window_s + 15)
    assert decoder(h) == "dead"


@pytest.mark.parametrize("mode", ["404", "timeout", "malformed", "missing_keys", "refused"])
def test_stats_failures_are_no_advance(tmp_path: Path, mode: str) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    h.stats.mode = mode  # type: ignore[assignment]
    h.run_for(CFG.liveness_window_s + 15)
    assert decoder(h) == "dead"
    assert h.results[-1].observation.stats.doc is None
    assert h.results[-1].observation.stats.error is not None
    # With the dongle settled and grace over, a dead decoder is restarted once.
    h.run_for(10)
    assert len(times) == 1


def test_first_tick_liveness_is_unknown_not_dead(tmp_path: Path) -> None:
    h = Harness(tmp_path, replace(CFG, startup_grace_s=0, settle_s=0, decoder_grace_s=0))
    h.sysfs.plug()
    h.start()
    h.tick()
    assert decoder(h) == "unknown"
    assert h.restarts() == 0


# --- dongle ------------------------------------------------------------------


def test_reappearance_with_setting_0_restarts_a_dead_decoder_after_settle_and_grace(
    tmp_path: Path,
) -> None:
    h = started(tmp_path, no_reappear())
    times = revive_on_restart(h)
    h.sysfs.unplug()
    h.stats.alive = False
    h.step()
    assert len(h.named("dongle_absent")) == 1
    h.step()
    h.sysfs.plug(devnum=16)
    replug_tick = h.clock.now + CFG.tick_s
    h.step()
    reappeared = h.named("dongle_reappeared")
    assert reappeared == [
        {"event": "dongle_reappeared", "old": "001/002@1-1", "new": "001/016@1-1"}
    ]
    h.run_for(120)
    assert len(times) == 1
    assert SETTLE_TOTAL <= times[0] - replug_tick < SETTLE_TOTAL + CFG.tick_s
    assert decoder(h) == "live"
    assert h.results[-1].state.reappearances == 1
    restart = h.named("decoder_restart")
    assert restart == [
        {
            "event": "decoder_restart",
            "reason": "not_live",
            "attempt": "1",
            "backoff_s": "30.0",
            "dry_run": "false",
            "stats_error": "none",
        }
    ]


def _layer0_port_disable_timeline(h: Harness) -> float:
    """Port disable with layer 0 applied; return the tick that saw the reappearance."""
    h.sysfs.unplug()
    h.stats.alive = False
    h.stats.mode = "404"
    h.run_for(10)  # 3 s disabled + the last stats write up to 10 s before the drop
    h.sysfs.plug(devnum=28)
    h.step()
    seen = h.clock.now
    h.run_for(20)  # readsb reopened ~13 s in; first document lands ~28 s after re-enable
    assert decoder(h) == "dead"
    h.stats.reset_counters()
    h.stats.alive = True
    h.stats.mode = "ok"
    h.step()
    # The first document of the restarted readsb (smaller counters) is itself the
    # evidence: live at once, not one stats period later.
    assert decoder(h) == "live"
    h.run_for(600)
    assert decoder(h) == "live"
    return seen


def test_layer0_self_recovery_with_setting_0_is_not_restarted(tmp_path: Path) -> None:
    """The fermi hardware timeline (2026-11-28, port disable with layer 0 applied).

    The dongle vanishes, stats.json 404s while readsb's loop waits, the dongle
    re-enumerates 2 s after re-enable, readsb reopens it by itself ~13 s later and
    its first document carries reset (smaller) counters ~28 s after re-enable. With
    SDRWD_RESTART_ON_REAPPEARANCE=0 the watchdog must read that as live and leave the
    container alone.
    """
    h = started(tmp_path, no_reappear())
    restarts = record_restarts(h)
    _layer0_port_disable_timeline(h)
    assert restarts == []
    assert h.named("decoder_restart") == []


def test_layer0_self_recovery_restarts_once_for_the_reappearance_by_default(
    tmp_path: Path,
) -> None:
    """Same timeline, default settings: one restart so the container's init re-runs."""
    h = started(tmp_path)
    restarts = record_restarts(h)
    seen = _layer0_port_disable_timeline(h)
    assert len(restarts) == 1
    assert CFG.settle_s <= restarts[0] - seen < CFG.settle_s + CFG.tick_s
    assert [e["reason"] for e in h.named("decoder_restart")] == ["reappeared"]


def test_reset_counters_count_as_live_even_with_a_tight_grace(tmp_path: Path) -> None:
    """With grace shorter than readsb's retry + first write, a reset still means live."""
    cfg = replace(CFG, settle_s=0, decoder_grace_s=0, liveness_window_s=25)
    h = started(tmp_path, cfg)
    restarts = record_restarts(h)
    h.stats.alive = False
    h.stats.mode = "404"
    h.run_for(cfg.liveness_window_s + 2 * cfg.tick_s)
    assert decoder(h) == "dead"
    # readsb came back by itself in the tick the restart gate would open.
    h.stats.reset_counters()
    h.stats.alive = True
    h.stats.mode = "ok"
    h.step()
    assert decoder(h) == "live"
    before = len(restarts)
    h.run_for(300)
    assert len(restarts) == before


def test_counter_reset_with_zero_samples_is_not_an_advance(tmp_path: Path) -> None:
    h = started(tmp_path)
    if h.clock.now % 10 != 5:
        h.step()  # align so the next tick reads a new stats document (FakeStats: 10 s)
    before = h.results[-1].state.last_advance_mono
    prev_now = h.results[-1].state.prev_doc_now
    h.stats.reset_counters()
    h.stats.alive = False
    h.stats._samples = 0  # a document from a readsb that has processed nothing
    h.step()
    doc = h.results[-1].observation.stats.doc
    assert doc is not None
    assert prev_now is not None
    assert (doc.now > prev_now, doc.samples_processed) == (True, 0)  # only "> 0" rejects it
    assert h.results[-1].state.last_advance_mono == before
    h.run_for(CFG.liveness_window_s + 3 * CFG.tick_s)
    assert decoder(h) == "dead"


def test_samples_changing_without_now_growing_is_not_an_advance() -> None:
    s = initial_state(0.0)
    _, s = decide(_obs(now=10.0, samples=100.0), s, CFG, 0.0)
    _, s = decide(_obs(now=20.0, samples=200.0), s, CFG, 5.0)
    assert s.last_advance_mono == 5.0
    _, s = decide(_obs(now=20.0, samples=300.0), s, CFG, 10.0)  # same now
    assert s.last_advance_mono == 5.0
    _, s = decide(_obs(now=15.0, samples=400.0), s, CFG, 15.0)  # now went backwards
    assert s.last_advance_mono == 5.0


def test_devnum_change_between_ticks_is_a_reappearance(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.sysfs.plug(devnum=27)  # re-enumerated entirely between two ticks
    h.step()
    assert h.results[-1].state.dongle_seen_mono == h.clock.now
    assert len(h.named("dongle_reappeared")) == 1
    h.sysfs.plug(name="1-2", devnum=27)  # physical move: path changes, VID/PID match
    h.sysfs.unplug("1-1")
    h.step()
    assert len(h.named("dongle_reappeared")) == 2


def _flap_burst(h: Harness) -> None:
    """20 bus events, several of them between two ticks, then the dongle settles."""
    devnum = 2
    for event in range(20):
        if event % 2 == 0:
            h.sysfs.unplug()
        else:
            devnum += 1
            h.sysfs.plug(devnum=devnum)
        # Several bus events can land between ticks; tick after every other event.
        if event % 3 != 2:
            h.step()
    h.sysfs.plug(devnum=devnum + 1)  # burst over: settles


@pytest.mark.parametrize(("on", "reason"), [(True, "reappeared"), (False, "not_live")])
def test_twenty_event_flap_burst_causes_at_most_one_restart(
    tmp_path: Path, on: bool, reason: str
) -> None:
    h = started(tmp_path, replace(CFG, restart_on_reappearance=on))
    times = revive_on_restart(h)
    h.stats.alive = False
    _flap_burst(h)
    h.run_for(600)
    assert len(times) == 1
    assert [e["reason"] for e in h.named("decoder_restart")] == [reason]
    assert decoder(h) == "live"


@pytest.mark.parametrize(("on", "expected"), [(True, ["reappeared"]), (False, [])])
def test_flap_burst_with_layer0_self_recovery(
    tmp_path: Path, on: bool, expected: list[str]
) -> None:
    """readsb keeps reopening the dongle by itself (samples advance throughout)."""
    h = started(tmp_path, replace(CFG, restart_on_reappearance=on))
    times = record_restarts(h)
    _flap_burst(h)
    h.run_for(3600)
    assert [e["reason"] for e in h.named("decoder_restart")] == expected
    assert len(times) == len(expected)
    assert decoder(h) == "live"


def test_flap_burst_with_decoder_never_recovering_is_still_bounded(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    h.stats.alive = False
    for event in range(20):
        if event % 2:
            h.sysfs.plug(devnum=10 + event)
        else:
            h.sysfs.unplug()
        h.step()
    assert times == []  # never settled during the burst


def test_absent_dongle_never_restarts_and_logs_once_per_change(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.sysfs.unplug()
    h.stats.mode = "404"
    h.run_for(120)
    lines_after_settling_in = len(h.lines)
    h.run_for(7200)
    assert h.restarts() == 0
    assert len(h.lines) == lines_after_settling_in  # nothing per tick
    assert len(h.named("dongle_absent")) == 1
    assert h.named("decoder_restart_skipped") == [
        {
            "event": "decoder_restart_skipped",
            "reason": "absent",
            "trigger": "not_live",
            "stats_error": "http_404",
        }
    ]
    assert len(h.named("decoder_dead")) == 1


def test_absent_at_start_then_present_is_a_reappearance(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.start()
    h.tick()
    assert h.named("dongle_absent") == [{"event": "dongle_absent"}]
    h.sysfs.plug(devnum=5)
    h.step()
    assert h.named("dongle_reappeared") == [
        {"event": "dongle_reappeared", "old": "none", "new": "001/005@1-1"}
    ]


def test_first_sighting_is_present_not_reappeared(tmp_path: Path) -> None:
    h = started(tmp_path)
    assert h.named("dongle_present") == [
        {"event": "dongle_present", "sysfs": "1-1", "bus": "1", "dev": "2"}
    ]
    assert h.named("dongle_reappeared") == []


def test_ambiguous_dongle_takes_no_action(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.sysfs.plug(name="1-2", devnum=9)  # a second identical dongle, no serial configured
    h.stats.alive = False
    h.run_for(600)
    assert h.restarts() == 0
    assert h.named("dongle_ambiguous") == [{"event": "dongle_ambiguous", "count": "2"}]
    assert {
        "event": "decoder_restart_skipped",
        "reason": "ambiguous",
        "trigger": "not_live",
        "stats_error": "none",
    } in h.events


def test_serial_disambiguates_two_dongles(tmp_path: Path) -> None:
    cfg = replace(CFG, usb_serial="00001090")
    h = Harness(tmp_path, cfg)
    h.sysfs.plug(name="1-1", devnum=2, serial="00001090")
    h.sysfs.plug(name="1-2", devnum=3, serial="00000002")
    h.start()
    h.tick()
    assert h.results[-1].state.dongle_status == "present"
    assert h.results[-1].state.dongle_device == UsbDevice("1-1", 1, 2)


def test_wrong_vid_pid_does_not_match(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug(vid="0bdb", pid="2838")
    h.start()
    h.tick()
    assert h.results[-1].state.dongle_status == "absent"


# --- containers --------------------------------------------------------------


def test_stopped_container_is_never_started_or_restarted(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.docker.containers["ultrafeeder"].running = False
    h.stats.mode = "404"
    h.run_for(3600)
    assert h.restarts() == 0
    assert not any(call[1] in ("start", "restart") for call in h.docker.calls)
    assert h.named("decoder_restart_skipped") == [
        {
            "event": "decoder_restart_skipped",
            "reason": "not_running",
            "trigger": "not_live",
            "stats_error": "http_404",
        }
    ]


@pytest.mark.parametrize("flag", ["paused", "restarting"])
def test_paused_or_restarting_container_is_never_restarted(tmp_path: Path, flag: str) -> None:
    h = started(tmp_path)
    setattr(h.docker.containers["ultrafeeder"], flag, True)  # Running stays true
    h.stats.mode = "404"
    h.run_for(3600)
    assert h.restarts() == 0
    assert not any(call[1] in ("start", "restart", "unpause") for call in h.docker.calls)
    assert h.named("decoder_restart_skipped") == [
        {
            "event": "decoder_restart_skipped",
            "reason": flag,
            "trigger": "not_live",
            "stats_error": "http_404",
        }
    ]


def test_missing_container_is_never_acted_on(tmp_path: Path) -> None:
    h = started(tmp_path)
    del h.docker.containers["ultrafeeder"]
    h.stats.mode = "404"
    h.run_for(3600)
    assert h.restarts() == 0
    assert h.named("decoder_restart_skipped") == [
        {
            "event": "decoder_restart_skipped",
            "reason": "missing",
            "trigger": "not_live",
            "stats_error": "http_404",
        }
    ]


def test_startup_grace_from_watchdog_start(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    times = record_restarts(h)
    h.sysfs.plug()
    h.stats.alive = False
    h.start()
    start = h.clock.now
    h.tick()
    h.run_for(CFG.startup_grace_s - CFG.tick_s)
    assert times == []
    assert {
        "event": "decoder_restart_skipped",
        "reason": "startup_grace",
        "trigger": "not_live",
        "stats_error": "none",
    } in h.events
    h.run_for(2 * CFG.tick_s)
    assert len(times) == 1
    assert CFG.startup_grace_s <= times[0] - start < CFG.startup_grace_s + CFG.tick_s


def test_startup_grace_rearmed_by_observed_container_start(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    h.stats.alive = False
    h.run_for(30)
    # Someone (compose, an operator) restarts the container: grace starts again.
    h.docker.containers["ultrafeeder"].started_at = "2026-11-28T13:00:00.000000000Z"
    h.step()
    seen = h.clock.now
    h.run_for(CFG.startup_grace_s - CFG.tick_s)
    assert times == []
    h.run_for(2 * CFG.tick_s)
    assert len(times) == 1
    assert times[0] - seen >= CFG.startup_grace_s


@pytest.mark.parametrize("mode", ["unreachable", "timeout", "no_binary", "garbage"])
def test_docker_unreachable_takes_no_action(tmp_path: Path, mode: str) -> None:
    h = started(tmp_path)
    h.stats.alive = False
    h.docker.mode = mode  # type: ignore[assignment]
    h.run_for(1800)
    assert h.restarts() == 0
    assert len(h.named("docker_unreachable")) == 1
    assert h.named("decoder_restart_skipped") == [
        {
            "event": "decoder_restart_skipped",
            "reason": "docker_unreachable",
            "trigger": "not_live",
            "stats_error": "none",
        }
    ]


def test_feeders_are_observed_and_never_restarted(tmp_path: Path) -> None:
    h = started(tmp_path)
    initial = h.named("feeder_health")
    assert {"event": "feeder_health", "name": "fr24", "old": "unknown", "new": "running"} in initial
    h.docker.containers["piaware"].health = "unhealthy"
    h.docker.containers["fr24"].running = False
    del h.docker.containers["opensky"]
    h.step()
    h.run_for(3600)
    changes = h.named("feeder_health")[len(initial) :]
    assert changes == [
        {"event": "feeder_health", "name": "piaware", "old": "running", "new": "unhealthy"},
        {"event": "feeder_health", "name": "fr24", "old": "running", "new": "stopped"},
        {"event": "feeder_health", "name": "opensky", "old": "running", "new": "missing"},
    ]
    assert h.restarts() == 0


def test_feeder_inspect_failure_does_not_block_the_decoder_restart(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    h.docker.broken.add("fr24")
    h.stats.alive = False
    h.run_for(120)
    assert len(times) == 1
    assert h.named("docker_unreachable") == []
    assert {"event": "feeder_health", "name": "fr24", "old": "running", "new": "unknown"} in (
        h.named("feeder_health")
    )
    h.docker.broken.clear()
    h.step()
    assert h.named("feeder_health")[-1] == {
        "event": "feeder_health",
        "name": "fr24",
        "old": "unknown",
        "new": "running",
    }


# --- stop requests -----------------------------------------------------------


def _first_restart_time(tmp_path: Path) -> float:
    h = started(tmp_path)
    times = record_restarts(h)
    h.stats.alive = False
    h.run_for(120)
    assert len(times) == 1
    return times[0]


def test_stop_requested_during_observe_prevents_the_restart(tmp_path: Path) -> None:
    restart_at = _first_restart_time(tmp_path / "reference")
    h = started(tmp_path / "stopped")
    inner = h.deps.observe

    def observe_then_stop() -> Observation:
        obs = inner()
        if h.clock.now >= restart_at:
            h.stop_requested = True  # SIGTERM while this tick is observing
        return obs

    h.watchdog.deps = replace(h.deps, observe=observe_then_stop)
    h.stats.alive = False
    h.run_for(120)
    assert h.clock.now > restart_at
    assert h.restarts() == 0
    assert not any(call[1] == "restart" for call in h.docker.calls)
    assert h.named("decoder_restart") == []
    assert {
        "event": "decoder_restart_skipped",
        "reason": "stopping",
        "trigger": "not_live",
        "stats_error": "none",
    } in h.events
    # The skipped attempt consumed no budget and recorded no action.
    assert h.results[-1].state.persisted.actions == ()
    assert h.results[-1].state.last_action is None


def test_stop_landing_during_the_restart_log_write_still_prevents_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gap between decide and the docker call: a SIGTERM there must still win."""
    h = started(tmp_path)
    logger = h.deps.logger
    original = logger.event

    def event_then_stop(name: str, fields: Mapping[str, FieldValue] | None = None) -> None:
        original(name, fields)
        if name == "decoder_restart":
            h.stop_requested = True  # SIGTERM while the restart decision is being logged

    monkeypatch.setattr(logger, "event", event_then_stop)
    h.stats.alive = False
    h.run_for(120)
    assert not any(call[1] == "restart" for call in h.docker.calls)
    assert {
        "event": "decoder_restart_skipped",
        "reason": "stopping",
        "trigger": "not_live",
        "stats_error": "none",
    } in h.events
    assert h.results[-1].state.persisted.actions == ()
    assert h.results[-1].state.last_action is None


def test_run_does_not_tick_when_stop_was_requested_before_it(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    h.start()
    h.stop_requested = True
    waits: list[float] = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return True

    h.watchdog.run(wait)
    assert h.stats.calls == 0
    assert h.docker.calls == []
    assert waits == []
    assert h.notified == []


# --- budget, backoff, persistence -------------------------------------------


def _assert_sliding_budget(times: list[float], budget: int) -> None:
    for t in times:
        assert sum(1 for u in times if t <= u < t + 3600) <= budget


def _assert_backoff_gaps(times: list[float], cfg: Config, first_attempt: int = 1) -> None:
    for i in range(1, len(times)):
        attempt = first_attempt + i - 1
        assert times[i] - times[i - 1] >= cfg.restart_verify_s + backoff_for_attempt(attempt, cfg)


def test_permanently_broken_decoder_holds_budget_and_backoff(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    h.stats.alive = False
    h.run_for(3 * 3600)
    assert 6 < len(times) < 20
    _assert_sliding_budget(times, CFG.budget_per_hour)
    _assert_backoff_gaps(times, CFG)
    assert len(h.named("budget_exhausted")) >= 1
    first = h.named("budget_exhausted")[0]
    assert 0 < float(first["until_s"]) <= 3600
    attempts = [int(e["attempt"]) for e in h.named("decoder_restart")]
    assert attempts == list(range(1, len(times) + 1))
    assert h.results[-1].state.persisted.backoff_s == CFG.backoff_max_s


def test_budget_and_backoff_survive_a_watchdog_restart(tmp_path: Path) -> None:
    h1 = started(tmp_path)
    times = record_restarts(h1)
    h1.stats.alive = False
    h1.run_for(800)
    assert len(times) == 5
    saved = json.loads((h1.state_dir / "state.json").read_text())
    assert saved["boot_id"] == h1.boot_id
    assert saved["failures"] == 5
    assert len(saved["actions"]) == 5

    # The watchdog process restarts (crash, upgrade): same boot, same docker, same dongle.
    h2 = Harness(tmp_path, clock=h1.clock, docker=h1.docker, state_dir=h1.state_dir, sysfs=h1.sysfs)
    h2.stats.alive = False
    # h1's hook on the shared FakeDocker keeps recording restart times.
    h2.start()
    h2.tick()
    h2.run_for(2 * 3600)
    assert h2.named("state_discarded") == []
    assert h2.results[0].state.persisted.failures == 5
    _assert_sliding_budget(times, CFG.budget_per_hour)
    _assert_backoff_gaps(times, CFG)
    # A fresh state would have restarted right after the 120 s startup grace.
    assert times[5] - h2.results[0].now > CFG.startup_grace_s


def test_state_from_another_boot_is_discarded(tmp_path: Path) -> None:
    h1 = started(tmp_path)
    times = record_restarts(h1)
    h1.stats.alive = False
    h1.run_for(800)
    assert len(times) == 5

    h2 = Harness(
        tmp_path,
        boot_id=BOOT_B,
        clock=h1.clock,
        docker=h1.docker,
        state_dir=h1.state_dir,
        sysfs=h1.sysfs,
    )
    h2.stats.alive = False
    # h1's hook on the shared FakeDocker keeps recording restart times.
    h2.start()
    start = h2.clock.now
    h2.tick()
    assert h2.named("state_discarded") == [
        {"event": "state_discarded", "reason": "boot_id_mismatch", "file": "state.json"}
    ]
    assert h2.results[0].state.persisted == Persisted()
    h2.run_for(CFG.startup_grace_s + CFG.tick_s)
    assert len(times) == 6
    assert times[5] - start < CFG.startup_grace_s + CFG.tick_s
    assert json.loads((h2.state_dir / "state.json").read_text())["boot_id"] == BOOT_B


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("{not json", "invalid"),
        ('{"version": 2}', "invalid"),
        ('{"version": 1, "boot_id": "x", "actions": "nope"}', "invalid"),
    ],
)
def test_invalid_state_is_discarded(tmp_path: Path, content: str, reason: str) -> None:
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "state.json").write_text(content)
    h = Harness(tmp_path)
    h.start()
    assert h.named("state_discarded") == [
        {"event": "state_discarded", "reason": reason, "file": "state.json"}
    ]


def test_backoff_resets_only_after_continuous_liveness(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    h.stats.alive = False
    h.run_for(120)
    assert len(times) == 1
    assert h.results[-1].state.persisted.failures == 1
    # Live for less than BACKOFF_RESET_LIVE_S, then dead again: failures carry over.
    h.run_for(CFG.backoff_reset_live_s - 120)
    assert h.results[-1].state.persisted.failures == 1
    h.stats.alive = False
    h.run_for(300)
    assert len(times) == 2
    assert int(h.named("decoder_restart")[-1]["attempt"]) == 2
    # Now continuously live for the reset period: failures and backoff reset.
    h.run_for(CFG.backoff_reset_live_s + 30)
    persisted = h.results[-1].state.persisted
    assert (persisted.failures, persisted.backoff_s, persisted.next_allowed_mono) == (0, 0.0, 0.0)
    assert len(persisted.actions) == 2  # the hourly budget still counts them
    h.stats.alive = False
    h.run_for(300)
    assert int(h.named("decoder_restart")[-1]["attempt"]) == 1


def test_restarts_the_decoder_stays_live_through_still_escalate_backoff(
    tmp_path: Path,
) -> None:
    """A dongle re-enumerating every 60 s while readsb keeps decoding (layer 0).

    Liveness that started before a restart attempt is no evidence the attempt helped:
    it must not reset the backoff on the next tick.
    """
    h = started(tmp_path)
    times = record_restarts(h)
    devnum = 10
    end = h.clock.now + 3 * 3600
    while h.clock.now < end:
        devnum += 1
        reappear(h, devnum=devnum)
        h.run_for(60 - CFG.tick_s)
    assert decoder(h) == "live"
    restarts = h.named("decoder_restart")
    attempts = [int(e["attempt"]) for e in restarts]
    assert attempts == list(range(1, len(times) + 1))
    assert [float(e["backoff_s"]) for e in restarts] == [
        backoff_for_attempt(a, CFG) for a in attempts
    ]
    assert restarts[-1]["backoff_s"] == str(float(CFG.backoff_max_s))
    _assert_backoff_gaps(times, CFG)
    _assert_sliding_budget(times, CFG.budget_per_hour)
    # Settled at the capped backoff: about two restarts an hour.
    assert len([t for t in times if t >= end - 2 * 3600]) <= 5


def test_a_reappearance_restart_followed_by_continuous_liveness_resets_backoff(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    reappear(h)
    while h.restarts() == 0:
        h.step()
    attempt_at = h.results[-1].state.persisted.actions[-1].mono
    assert decoder(h) == "live"  # live throughout: liveness is counted from the attempt
    while h.clock.now + CFG.tick_s - attempt_at < CFG.backoff_reset_live_s:
        h.step()
    assert h.results[-1].state.persisted.failures == 1
    h.step()
    persisted = h.results[-1].state.persisted
    assert (persisted.failures, persisted.backoff_s, persisted.next_allowed_mono) == (0, 0.0, 0.0)


def test_state_is_persisted_before_the_restart_is_invoked(tmp_path: Path) -> None:
    h = started(tmp_path)
    seen: list[int] = []

    def hook() -> None:
        saved = json.loads((h.state_dir / "state.json").read_text())
        seen.append(len(saved["actions"]))

    h.docker.on_restart.append(hook)
    h.stats.alive = False
    h.run_for(120)
    assert seen == [1]


def test_restart_failure_is_logged_with_truncated_stderr(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.docker.restart_rc = 1
    h.docker.restart_stderr = "Error response from daemon: " + "x" * 500 + "\n"
    h.stats.alive = False
    h.run_for(120)
    failed = h.named("restart_failed")
    assert len(failed) == 1
    assert failed[0]["rc"] == "1"
    assert len(failed[0]["stderr"]) == 200
    status = json.loads((h.state_dir / "status.json").read_text())
    assert status["last_action"]["ok"] is False
    assert status["last_action"]["rc"] == 1


def test_verify_window_holds_off_a_retry_after_a_failed_restart(tmp_path: Path) -> None:
    # startup_grace 0 and a failing `docker restart` (StartedAt unchanged) leave the
    # verify window as the only gate right after the attempt; backoff takes over after.
    cfg = replace(CFG, startup_grace_s=0)
    h = started(tmp_path, cfg)
    h.docker.restart_rc = 1
    h.docker.restart_stderr = "Error response from daemon: boom"
    h.stats.alive = False
    h.run_for(CFG.liveness_window_s + 2 * CFG.tick_s)
    assert len(h.docker.restarts) == 1
    attempt_at = h.results[-1].state.persisted.actions[-1].mono
    h.step()
    assert skip_reason(h) == "verify_window"
    assert h.named("decoder_restart_skipped")[-1] == {
        "event": "decoder_restart_skipped",
        "reason": "verify_window",
        "trigger": "not_live",
        "stats_error": "none",
    }
    h.run_for(cfg.restart_verify_s)
    assert h.clock.now - attempt_at >= cfg.restart_verify_s
    assert skip_reason(h) == "backoff"
    assert len(h.docker.restarts) == 1


def test_skip_reason_logged_once_per_change(tmp_path: Path) -> None:
    h = started(tmp_path, no_reappear(replace(CFG, decoder_grace_s=120)))
    h.stats.alive = False
    h.sysfs.plug(devnum=40)
    h.run_for(45)
    h.sysfs.unplug()
    h.run_for(30)
    h.sysfs.plug(devnum=41)
    h.run_for(10)
    reasons = [e["reason"] for e in h.named("decoder_restart_skipped")]
    assert reasons == ["settling", "absent", "settling"]


# --- dry run -----------------------------------------------------------------


def test_dry_run_decides_and_logs_but_never_acts(tmp_path: Path) -> None:
    h = started(tmp_path, replace(CFG, dry_run=True))
    h.stats.alive = False
    h.run_for(3 * 3600)
    assert h.restarts() == 0
    assert not any(call[1] == "restart" for call in h.docker.calls)
    restarts = h.named("decoder_restart")
    assert restarts
    assert all(e["dry_run"] == "true" for e in restarts)
    assert not (h.state_dir / "state.json").exists()
    status = json.loads((h.state_dir / "status.json").read_text())
    assert status["dry_run"] is True


# --- restart after a reappearance (bias tee) ---------------------------------
#
# ultrafeeder enables the RTL-SDR bias tee (LNA power over the coax) only in a
# container-start init script. A power-losing replug resets it to off; with layer 0
# readsb reopens the dongle without a container restart, so samples advance (live)
# but there is no signal (fermi, 2026-11-28: 0 messages for 49 min). By default the
# watchdog restarts the decoder once after each reappearance so the init re-runs.

REAPPEARED_SKIP = {"event": "decoder_restart_skipped", "trigger": "reappeared"}


def _physical_move(h: Harness) -> float:
    """Unplug, absent 10 s, plug into another controller (3-2, bus 3); layer 0 recovers."""
    h.sysfs.unplug()
    h.stats.alive = False
    h.stats.mode = "404"
    h.run_for(10)
    h.sysfs.plug(name="3-2", busnum=3, devnum=2)
    h.step()
    seen = h.clock.now
    assert h.named("dongle_reappeared") == [
        {"event": "dongle_reappeared", "old": "001/002@1-1", "new": "003/002@3-2"}
    ]
    # Layer 0: readsb reopens the dongle by itself; samples advance again.
    h.stats.reset_counters()
    h.stats.alive = True
    h.stats.mode = "ok"
    return seen


def test_physical_move_restarts_the_decoder_once_after_settle(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    seen = _physical_move(h)
    h.run_for(3600)
    assert len(times) == 1
    assert CFG.settle_s <= times[0] - seen < CFG.settle_s + CFG.tick_s
    assert h.named("decoder_restart") == [
        {
            "event": "decoder_restart",
            "reason": "reappeared",
            "attempt": "1",
            "backoff_s": "30.0",
            "dry_run": "false",
            "stats_error": "none",
        }
    ]
    assert decoder(h) == "live"
    assert pending(h) is False
    # The watchdog's own restart does not re-enumerate the dongle: no restart loop.
    assert len(h.named("dongle_reappeared")) == 1
    assert h.results[-1].state.reappearances == 1


def test_physical_move_with_setting_0_is_pure_layer0_self_recovery(tmp_path: Path) -> None:
    h = started(tmp_path, no_reappear())
    times = record_restarts(h)
    _physical_move(h)
    h.run_for(3600)
    assert times == []
    assert h.named("decoder_restart") == []
    assert h.named("decoder_restart_skipped") == []
    assert pending(h) is False
    assert decoder(h) == "live"


def test_first_sighting_at_start_is_not_a_reappearance_restart(tmp_path: Path) -> None:
    h = Harness(tmp_path, replace(CFG, startup_grace_s=0))
    h.sysfs.plug()
    h.start()
    h.tick()
    assert pending(h) is False
    h.run_for(3600)
    assert h.restarts() == 0
    assert pending(h) is False


def test_dry_run_simulates_the_reappearance_restart_once(tmp_path: Path) -> None:
    h = started(tmp_path, replace(CFG, dry_run=True))
    reappear(h)
    h.run_for(3600)
    assert h.restarts() == 0
    assert not any(call[1] == "restart" for call in h.docker.calls)
    assert [(e["reason"], e["dry_run"]) for e in h.named("decoder_restart")] == [
        ("reappeared", "true")
    ]


def test_reappearance_during_startup_grace_restarts_when_it_ends(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    times = record_restarts(h)
    h.sysfs.plug(devnum=2)
    h.start()
    start = h.clock.now
    h.tick()
    h.run_for(30)
    reappear(h, devnum=3)
    h.run_for(30)  # settled, still inside the 120 s startup grace
    assert times == []
    assert pending(h) is True
    assert h.named("decoder_restart_skipped") == [
        {**REAPPEARED_SKIP, "reason": "startup_grace", "stats_error": "none"}
    ]
    h.run_for(CFG.startup_grace_s)
    assert len(times) == 1
    assert CFG.startup_grace_s <= times[0] - start < CFG.startup_grace_s + CFG.tick_s
    h.run_for(3600)
    assert len(times) == 1
    assert restart_reasons(h) == ["reappeared"]
    assert pending(h) is False


def _dead_decoder_restarted(h: Harness) -> float:
    """Let the decoder die and be restarted (it revives); return the restart time."""
    times = revive_on_restart(h)
    h.stats.alive = False
    while not times:
        h.step()
    assert restart_reasons(h) == ["not_live"]
    return times[0]


def test_reappearance_inside_verify_window_and_backoff_waits_for_both(tmp_path: Path) -> None:
    cfg = replace(CFG, startup_grace_s=0)
    h = started(tmp_path, cfg)
    first = _dead_decoder_restarted(h)
    reappear(h)
    h.run_for(cfg.restart_verify_s + cfg.backoff_initial_s + 2 * cfg.tick_s)
    reasons = [
        e["reason"] for e in h.named("decoder_restart_skipped") if e["trigger"] == "reappeared"
    ]
    assert reasons == ["verify_window", "backoff"]
    restarts = h.results[-1].state.persisted.actions
    assert [a.reason for a in restarts] == ["not_live", "reappeared"]
    gap = cfg.restart_verify_s + backoff_for_attempt(1, cfg)
    assert gap <= restarts[1].mono - first < gap + cfg.tick_s
    # Same failure accounting as a dead-decoder restart: the first attempt was not
    # followed by BACKOFF_RESET_LIVE_S of continuous liveness yet.
    assert h.named("decoder_restart")[-1]["attempt"] == "2"
    assert pending(h) is False


def test_reappearance_with_the_budget_exhausted_waits_for_the_hour(tmp_path: Path) -> None:
    cfg = replace(CFG, startup_grace_s=0, budget_per_hour=1)
    h = started(tmp_path, cfg)
    first = _dead_decoder_restarted(h)
    h.run_for(120)
    reappear(h)
    h.run_for(60)
    assert pending(h) is True
    assert {**REAPPEARED_SKIP, "reason": "budget", "stats_error": "none"} in h.events
    assert len(h.named("budget_exhausted")) == 1
    h.run_for(3600)
    restarts = h.results[-1].state.persisted.actions
    assert [a.reason for a in restarts] == ["reappeared"]  # the first one left the hour
    assert 3600 <= restarts[0].mono - first < 3600 + cfg.tick_s
    assert restart_reasons(h) == ["not_live", "reappeared"]
    assert pending(h) is False


def _close_gate(h: Harness, gate: str) -> None:
    c = h.docker.containers["ultrafeeder"]
    if gate == "not_running":
        c.running = False
    elif gate == "missing":
        del h.docker.containers["ultrafeeder"]
    elif gate == "paused":
        c.paused = True
    elif gate == "restarting":
        c.restarting = True
    else:
        h.docker.mode = "unreachable"


def _open_gate(h: Harness, gate: str) -> None:
    if gate == "not_running":  # someone starts it again: a new StartedAt
        c = h.docker.containers["ultrafeeder"]
        c.running = True
        c.started_at = "2026-11-28T14:00:00.000000000Z"
    elif gate == "missing":
        h.docker.containers["ultrafeeder"] = FakeContainer(
            started_at="2026-11-28T14:00:00.000000000Z"
        )
    elif gate == "paused":
        h.docker.containers["ultrafeeder"].paused = False
    elif gate == "restarting":
        h.docker.containers["ultrafeeder"].restarting = False
    else:
        h.docker.mode = "ok"


@pytest.mark.parametrize(
    "gate", ["not_running", "missing", "paused", "restarting", "docker_unreachable"]
)
def test_reappearance_while_the_container_cannot_be_restarted_stays_pending(
    tmp_path: Path, gate: str
) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    _close_gate(h, gate)
    reappear(h)
    h.run_for(3600)
    assert times == []
    assert not any(call[1] in ("start", "unpause") for call in h.docker.calls)
    assert pending(h) is True
    assert h.named("decoder_restart_skipped") == [
        {**REAPPEARED_SKIP, "reason": gate, "stats_error": "none"}
    ]
    _open_gate(h, gate)
    h.step()
    opened = h.clock.now
    h.run_for(3600)
    if gate in ("not_running", "missing"):
        # Someone started it again with the dongle present: that start re-ran the
        # container init, so the watchdog has nothing left to do.
        assert times == []
        assert h.named("decoder_restart") == []
        assert pending(h) is False
        return
    assert len(times) == 1
    assert times[0] - opened < CFG.tick_s
    assert restart_reasons(h) == ["reappeared"]
    assert pending(h) is False


def test_further_reappearances_while_pending_rearm_settle_and_restart_once(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    h.docker.containers["ultrafeeder"].paused = True
    reappear(h, devnum=7)
    h.run_for(60)
    h.docker.containers["ultrafeeder"].paused = False
    seen = reappear(h, devnum=8)  # unpaused in the same tick: settle is re-armed
    h.run_for(3600)
    assert len(times) == 1
    assert CFG.settle_s <= times[0] - seen < CFG.settle_s + CFG.tick_s
    assert restart_reasons(h) == ["reappeared"]


MANUAL_START = "2026-11-28T15:00:00.000000000Z"


def test_owner_restart_after_a_replug_clears_the_pending_restart(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    reappear(h)
    h.step()
    assert pending(h) is True
    # A few seconds later the owner restarts ultrafeeder by hand: its init re-ran.
    h.docker.containers["ultrafeeder"].started_at = MANUAL_START
    h.step()
    assert pending(h) is False
    h.run_for(3600)
    assert times == []
    assert h.named("decoder_restart") == []
    assert h.named("decoder_restart_skipped") == []


def test_owner_restart_while_the_budget_is_exhausted_clears_the_pending_restart(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    allowed = reappearance_budget(CFG)  # one slot stays reserved for a dead decoder
    for i in range(allowed):
        before = len(times)
        reappear(h, devnum=10 + i)
        while len(times) == before:
            h.step()
    reappear(h, devnum=20)  # one replug more than reappearances may use in the hour
    while skip_reason(h) != "budget_reserve":
        h.step()
    assert pending(h) is True
    h.run_for(60)
    h.docker.containers["ultrafeeder"].started_at = MANUAL_START
    h.step()
    assert pending(h) is False
    h.run_for(2 * 3600)
    assert len(times) == allowed
    assert restart_reasons(h) == ["reappeared"] * allowed


def test_container_start_while_the_dongle_is_absent_keeps_the_restart_pending(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    c = h.docker.containers["ultrafeeder"]
    c.running = False
    reappear(h)
    h.run_for(30)
    h.sysfs.unplug()
    h.step()
    c.running = True
    c.started_at = MANUAL_START  # started while the dongle is gone: init cannot reach it
    h.step()
    assert pending(h) is True
    h.run_for(60)
    reappear(h, devnum=9)
    h.run_for(3600)
    assert len(times) == 1
    assert restart_reasons(h) == ["reappeared"]
    assert pending(h) is False


def test_container_start_seen_with_a_new_reappearance_keeps_the_restart_pending(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    c = h.docker.containers["ultrafeeder"]
    c.running = False
    reappear(h)
    h.run_for(30)
    c.running = True
    c.started_at = MANUAL_START
    reappear(h, devnum=9)  # the start and a re-enumeration land in the same tick
    assert pending(h) is True
    h.run_for(3600)
    assert len(times) == 1
    assert restart_reasons(h) == ["reappeared"]
    assert pending(h) is False


def test_dead_decoder_and_reappearance_due_together_restart_once_as_reappeared(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    h.docker.containers["ultrafeeder"].paused = True
    h.stats.alive = False
    reappear(h)
    h.run_for(120)  # both triggers due, both held by the pause
    assert decoder(h) == "dead"
    assert times == []
    h.docker.containers["ultrafeeder"].paused = False
    h.step()
    assert len(times) == 1
    h.run_for(3600)
    assert len(times) == 1
    assert restart_reasons(h) == ["reappeared"]
    assert decoder(h) == "live"


@pytest.mark.parametrize("where", ["plan", "act"])
def test_stop_before_a_reappearance_restart_keeps_it_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    h = started(tmp_path)
    seen = reappear(h)
    while h.clock.now + CFG.tick_s - seen < CFG.settle_s:
        h.step()  # stop on the tick the restart is due
    if where == "plan":
        h.stop_requested = True  # SIGTERM while observing/deciding
    else:
        logger = h.deps.logger
        original = logger.event

        def event_then_stop(name: str, fields: Mapping[str, FieldValue] | None = None) -> None:
            original(name, fields)
            if name == "decoder_restart":
                h.stop_requested = True  # SIGTERM while the decision is being logged

        monkeypatch.setattr(logger, "event", event_then_stop)
    h.step()
    assert h.restarts() == 0
    assert h.named("decoder_restart_skipped") == [
        {**REAPPEARED_SKIP, "reason": "stopping", "stats_error": "none"}
    ]
    assert pending(h) is True
    assert h.results[-1].state.persisted.actions == ()
    assert json.loads((h.state_dir / "state.json").read_text())["reappearance_pending"] is True
    # The stop did not happen after all (or the next watchdog process): restart once.
    h.stop_requested = False
    monkeypatch.undo()
    h.step()
    assert h.restarts() == 1
    assert pending(h) is False


def test_pending_reappearance_survives_a_watchdog_restart(tmp_path: Path) -> None:
    h1 = started(tmp_path)
    times = record_restarts(h1)
    reappear(h1)  # the watchdog restarts before the dongle settled
    assert json.loads((h1.state_dir / "state.json").read_text())["reappearance_pending"] is True
    h2 = Harness(tmp_path, clock=h1.clock, docker=h1.docker, state_dir=h1.state_dir, sysfs=h1.sysfs)
    h2.start()
    start = h2.clock.now
    h2.tick()
    assert h2.named("dongle_reappeared") == []  # its first sighting
    assert pending(h2) is True
    h2.run_for(3600)
    assert len(times) == 1
    assert CFG.startup_grace_s <= times[0] - start < CFG.startup_grace_s + CFG.tick_s
    assert restart_reasons(h2) == ["reappeared"]
    assert pending(h2) is False


def test_pending_reappearance_from_another_boot_is_dropped(tmp_path: Path) -> None:
    h1 = started(tmp_path)
    times = record_restarts(h1)
    reappear(h1)
    h2 = Harness(
        tmp_path,
        boot_id=BOOT_B,
        clock=h1.clock,
        docker=h1.docker,
        state_dir=h1.state_dir,
        sysfs=h1.sysfs,
    )
    h2.start()
    h2.tick()
    assert pending(h2) is False
    h2.run_for(3600)
    assert times == []


def test_setting_0_drops_a_loaded_pending_reappearance_at_once(tmp_path: Path) -> None:
    h1 = started(tmp_path)
    times = record_restarts(h1)
    reappear(h1)
    h2 = Harness(
        tmp_path,
        no_reappear(),
        clock=h1.clock,
        docker=h1.docker,
        state_dir=h1.state_dir,
        sysfs=h1.sysfs,
    )
    h2.start()
    h2.tick()
    assert pending(h2) is False  # dropped on the first tick, dongle still present
    assert json.loads((h2.state_dir / "state.json").read_text())["reappearance_pending"] is False
    h2.run_for(600)
    assert times == []  # setting 0: never acted on


# --- status.json -------------------------------------------------------------


def test_status_document_schema(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    h.stats.alive = False
    h.run_for(120)
    assert len(times) == 1
    status = json.loads((h.state_dir / "status.json").read_text())
    assert set(status) == {
        "version",
        "updated_mono",
        "dongle",
        "decoder",
        "last_action",
        "budget_left",
        "dry_run",
        "armed",
        "stats_cadence_s",
        "restart_unconfirmed",
    }
    assert status["version"] == 1
    assert status["armed"] is True
    assert status["stats_cadence_s"] == 10.0
    assert status["restart_unconfirmed"] is False  # the restart was seen to complete
    assert status["updated_mono"] == h.clock.now
    assert status["dongle"] == {
        "present": True,
        "sysfs": "1-1",
        "busnum": 1,
        "devnum": 2,
        "reappearances": 0,
    }
    assert set(status["decoder"]) == {"live", "last_advance_age_s"}
    assert status["last_action"]["target"] == "ultrafeeder"
    assert status["last_action"]["ok"] is True
    assert status["budget_left"] == CFG.budget_per_hour - 1
    assert status["dry_run"] is False


# --- purity ------------------------------------------------------------------


def _obs(*, now: float, samples: float, running: bool = True) -> Observation:
    from sdr_watchdog.observe import ContainerState

    return Observation(
        dongle=DongleObs(matches=(UsbDevice("1-1", 1, 2),)),
        stats=StatsObs(doc=StatsDoc(now=now, samples_processed=samples)),
        docker=DockerObs(
            reachable=True,
            decoder=ContainerState(exists=True, running=running, started_at="s"),
        ),
    )


def test_decide_is_pure_and_deterministic() -> None:
    state = initial_state(0.0)
    obs = _obs(now=1.0, samples=1.0)
    first = decide(obs, state, CFG, 5.0)
    second = decide(obs, state, CFG, 5.0)
    assert first == second
    assert state == initial_state(0.0)


def test_decide_emits_restart_only_when_every_gate_holds() -> None:
    s = initial_state(0.0, armed=True)  # a host that has seen an advance before
    t = 0.0
    actions: list[object] = []
    for i in range(40):  # stuck document: never advances
        t = 5.0 * i
        acts, s = decide(_obs(now=1.0, samples=1.0), s, CFG, t)
        actions.extend(acts)
    restarts = [a for a in actions if isinstance(a, Restart)]
    assert len(restarts) == 1
    assert restarts[0] == Restart(target="ultrafeeder", attempt=1)
    logs = [a.event for a in actions if isinstance(a, Log)]
    assert logs.count("decoder_restart") == 1


def test_container_stopped_after_fakes_round_trip(tmp_path: Path) -> None:
    docker = FakeDocker(containers={"ultrafeeder": FakeContainer(running=False)})
    h = Harness(tmp_path, replace(CFG, feeder_containers=()), docker=docker)
    h.sysfs.plug()
    h.start()
    h.tick()
    obs = h.results[-1].observation
    assert obs.docker.decoder is not None
    assert obs.docker.decoder.running is False
    assert obs.docker.feeders == {}


# --- diagnosability: the last stats error on the decision lines (R3) ----------


def test_misconfigured_stats_url_names_the_error_on_every_decision_line(tmp_path: Path) -> None:
    # A wrong SDRWD_STATS_URL (e.g. the UI is not on host port 8080): stats is always
    # 404 while the dongle is present and the container healthy.
    h = started(tmp_path)
    h.stats.mode = "404"
    h.run_for(CFG.liveness_window_s + CFG.startup_grace_s + 60)
    assert h.restarts() >= 1
    dead, restart = h.named("decoder_dead"), h.named("decoder_restart")
    skipped = h.named("decoder_restart_skipped")
    assert dead and restart and skipped
    for event in (*dead, *restart, *skipped):
        assert event["stats_error"] == "http_404", event


def test_documents_that_stop_advancing_report_stats_error_none(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.stats.alive = False  # readsb writes stats.json but processes no samples
    h.run_for(CFG.liveness_window_s + 15)
    assert [e["stats_error"] for e in h.named("decoder_dead")] == ["none"]


def test_stop_skip_carries_the_stats_error(tmp_path: Path) -> None:
    h = started(tmp_path)
    inner = h.deps.observe

    def observe_then_stop() -> Observation:
        obs = inner()
        if h.results and h.results[-1].state.decoder_status == "dead":
            h.stop_requested = True
        return obs

    h.watchdog.deps = replace(h.deps, observe=observe_then_stop)
    h.stats.mode = "refused"
    h.run_for(180)
    stopping = [e for e in h.named("decoder_restart_skipped") if e["reason"] == "stopping"]
    assert stopping
    assert stopping[0]["stats_error"].startswith("fetch_failed:")
