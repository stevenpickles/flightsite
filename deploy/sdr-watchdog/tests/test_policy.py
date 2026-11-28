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


def test_reappearance_restarts_once_after_settle_and_grace(tmp_path: Path) -> None:
    h = started(tmp_path)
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


def test_layer0_self_recovery_with_reset_counters_is_not_restarted(tmp_path: Path) -> None:
    """The fermi hardware timeline (2026-11-28, port disable with layer 0 applied).

    The dongle vanishes, stats.json 404s while readsb's loop waits, the dongle
    re-enumerates 2 s after re-enable, readsb reopens it by itself ~13 s later and
    its first document carries reset (smaller) counters ~28 s after re-enable. The
    watchdog must read that as live and leave the container alone.
    """
    h = started(tmp_path)
    restarts = record_restarts(h)
    h.sysfs.unplug()
    h.stats.alive = False
    h.stats.mode = "404"
    h.run_for(10)  # 3 s disabled + the last stats write up to 10 s before the drop
    h.sysfs.plug(devnum=28)
    h.run_for(25)  # readsb reopened ~13 s in; first document lands ~28 s after re-enable
    assert decoder(h) == "dead"
    h.stats.reset_counters()
    h.stats.alive = True
    h.stats.mode = "ok"
    h.step()
    # The first document of the restarted readsb (smaller counters) is itself the
    # evidence: live at once, not one stats period later.
    assert decoder(h) == "live"
    h.run_for(600)
    assert restarts == []
    assert decoder(h) == "live"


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


def test_twenty_event_flap_burst_causes_at_most_one_restart(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = revive_on_restart(h)
    h.stats.alive = False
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
    h.run_for(600)
    assert len(times) == 1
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
        {"event": "decoder_restart_skipped", "reason": "absent", "stats_error": "http_404"}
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
        {"event": "decoder_restart_skipped", "reason": "not_running", "stats_error": "http_404"}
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
        {"event": "decoder_restart_skipped", "reason": flag, "stats_error": "http_404"}
    ]


def test_missing_container_is_never_acted_on(tmp_path: Path) -> None:
    h = started(tmp_path)
    del h.docker.containers["ultrafeeder"]
    h.stats.mode = "404"
    h.run_for(3600)
    assert h.restarts() == 0
    assert h.named("decoder_restart_skipped") == [
        {"event": "decoder_restart_skipped", "reason": "missing", "stats_error": "http_404"}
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
        {"event": "decoder_restart_skipped", "reason": "docker_unreachable", "stats_error": "none"}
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
        {"event": "state_discarded", "reason": "boot_id_mismatch"}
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
    assert h.named("state_discarded") == [{"event": "state_discarded", "reason": reason}]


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
        "stats_error": "none",
    }
    h.run_for(cfg.restart_verify_s)
    assert h.clock.now - attempt_at >= cfg.restart_verify_s
    assert skip_reason(h) == "backoff"
    assert len(h.docker.restarts) == 1


def test_skip_reason_logged_once_per_change(tmp_path: Path) -> None:
    h = started(tmp_path, replace(CFG, decoder_grace_s=120))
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
    }
    assert status["version"] == 1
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
    s = initial_state(0.0)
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
