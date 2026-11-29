"""Slice 105 hardening scenarios (issues #294-#299), end to end over the fakes."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_watchdog.config import Config
from sdr_watchdog.policy import INCOMPLETE_RESTART_S, reappearance_budget
from tests.fakes import FakeClock, FakeContainer, FakeDocker, Harness

CFG = Config()


def started(tmp_path: Path, cfg: Config | None = None, **kwargs: object) -> Harness:
    """A harness with the dongle plugged, started, past startup grace, decoder live."""
    h = Harness(tmp_path, cfg, **kwargs)  # type: ignore[arg-type]
    h.sysfs.plug(devnum=2)
    h.start()
    h.tick()
    h.run_for(CFG.startup_grace_s + 10)
    return h


def skip_reasons(h: Harness) -> list[str]:
    return [e["reason"] for e in h.named("decoder_restart_skipped")]


def record_restarts(h: Harness) -> list[float]:
    times: list[float] = []
    h.docker.on_restart.append(lambda: times.append(h.clock.now))
    return times


# --- #294 arming gate ----------------------------------------------------------


def test_a_wrong_stats_url_never_restarts_a_healthy_decoder(tmp_path: Path) -> None:
    # The issue's probe: 16 restarts in 6 h with a stats URL that never answers.
    h = Harness(tmp_path, armed=False)
    h.stats.mode = "404"
    h.sysfs.plug()
    h.start()
    h.run_for(6 * 3600)
    assert h.restarts() == 0
    assert h.named("unarmed") == [{"event": "unarmed", "stats_url": CFG.stats_url}]
    assert h.named("armed") == []
    # Explained once, with the stats error that points at the URL.
    skipped = h.named("decoder_restart_skipped")
    assert skipped == [
        {
            "event": "decoder_restart_skipped",
            "reason": "unarmed",
            "trigger": "not_live",
            "stats_error": "http_404",
        }
    ]
    assert not h.arm_store.path.exists()
    status = json.loads((h.state_dir / "status.json").read_text())
    assert status["armed"] is False


def test_the_first_advance_arms_durably_and_restarts_are_then_allowed(tmp_path: Path) -> None:
    h = Harness(tmp_path, armed=False)
    h.sysfs.plug()
    h.start()
    h.run_for(CFG.startup_grace_s + 10)
    assert len(h.named("armed")) == 1
    assert h.arm_store.load(h.cfg.stats_url).armed is True
    h.stats.alive = False
    h.run_for(120)
    assert h.restarts() == 1


def test_a_host_armed_before_still_acts_on_a_decoder_dead_from_boot(tmp_path: Path) -> None:
    # The owner's trade-off: armed.json survives the reboot (it is outside /run), so a
    # watchdog that boots while the dongle is already dead still restarts it.
    h = Harness(tmp_path, armed=True)
    h.stats.alive = False  # never advances in this boot
    h.sysfs.plug()
    h.start()
    h.run_for(CFG.startup_grace_s + 60)
    assert h.named("unarmed") == []
    assert h.restarts() == 1


def test_arming_for_another_stats_url_does_not_count(tmp_path: Path) -> None:
    h = Harness(tmp_path, armed=False)
    h.arm_store.save("http://127.0.0.1:9999/data/stats.json")
    h.stats.alive = False
    h.sysfs.plug()
    h.start()
    h.run_for(CFG.startup_grace_s + 60)
    assert h.restarts() == 0
    assert "unarmed" in skip_reasons(h)


def test_a_corrupt_armed_file_is_reported_and_reads_unarmed(tmp_path: Path) -> None:
    h = Harness(tmp_path, armed=False)
    h.arm_store.path.parent.mkdir(parents=True)
    h.arm_store.path.write_text("{oops")
    h.sysfs.plug()
    h.start()
    assert {"event": "state_discarded", "reason": "invalid", "file": "armed.json"} in h.events
    h.run_for(30)
    assert h.arm_store.load(h.cfg.stats_url).armed is True  # rewritten on the first advance


def test_dry_run_arms_too(tmp_path: Path) -> None:
    h = Harness(tmp_path, replace(CFG, dry_run=True), armed=False)
    h.sysfs.plug()
    h.start()
    h.run_for(30)
    assert h.arm_store.load(h.cfg.stats_url).armed is True


def test_failing_to_save_the_armed_file_is_logged_not_fatal(tmp_path: Path) -> None:
    h = Harness(tmp_path, armed=False)
    h.data_dir.parent.mkdir(parents=True, exist_ok=True)
    h.data_dir.write_text("not a directory")  # the store cannot create armed.json
    h.sysfs.plug()
    h.start()
    h.run_for(CFG.startup_grace_s + 10)
    assert len(h.named("armed_save_failed")) == 1
    h.stats.alive = False
    h.run_for(120)
    assert h.restarts() == 1  # armed in memory for this process


# --- #296 incomplete restart -----------------------------------------------------


def _stop_only_restart(h: Harness) -> None:
    """Kill the decoder's liveness and let the next restart stop it without a start."""
    h.docker.restart_mode = "stop_only"
    h.stats.alive = False
    while not h.docker.restarts:
        h.step()


def test_a_restart_that_left_the_decoder_stopped_gets_one_start(tmp_path: Path) -> None:
    h = started(tmp_path)
    _stop_only_restart(h)
    assert len(h.named("restart_failed")) == 1
    c = h.docker.containers["ultrafeeder"]
    assert c.running is False
    h.run_for(INCOMPLETE_RESTART_S - 10)
    assert h.docker.starts == []  # the daemon gets its chance first
    h.run_for(15)
    assert h.docker.starts == ["ultrafeeder"]
    assert c.running is True
    (incomplete,) = h.named("restart_incomplete")
    assert incomplete["target"] == "ultrafeeder"
    assert float(incomplete["since_s"]) >= INCOMPLETE_RESTART_S
    assert h.named("decoder_start") == [
        {"event": "decoder_start", "reason": "restart_incomplete", "target": "ultrafeeder"}
    ]
    h.docker.restart_mode = "ok"  # later restarts of the still-dead decoder complete
    h.run_for(3600)
    assert h.restarts() > 1
    assert h.docker.starts == ["ultrafeeder"]  # one-shot, and only for an incomplete restart
    status = json.loads((h.state_dir / "status.json").read_text())
    assert status["restart_unconfirmed"] is False


def test_the_pending_check_survives_a_watchdog_restart(tmp_path: Path) -> None:
    # The watchdog itself killed mid-restart (systemd SIGKILL, a crash): the next
    # process loads the check from state.json and completes the restart.
    h1 = started(tmp_path)
    _stop_only_restart(h1)
    h2 = Harness(
        tmp_path,
        clock=h1.clock,
        docker=h1.docker,
        state_dir=h1.state_dir,
        sysfs=h1.sysfs,
    )
    h2.clock.advance(10)  # RestartSec=10
    h2.start()
    h2.run_for(INCOMPLETE_RESTART_S)
    assert h2.docker.starts == ["ultrafeeder"]


def test_an_operator_stop_after_a_completed_restart_is_never_undone(tmp_path: Path) -> None:
    h = started(tmp_path)
    times = record_restarts(h)
    h.stats.alive = False
    while not times:
        h.step()
    h.step()  # the restart is seen to complete (new StartedAt)
    h.docker.containers["ultrafeeder"].running = False  # `docker stop ultrafeeder`
    h.run_for(3600)
    assert h.docker.starts == []
    assert h.named("restart_incomplete") == []


def test_an_operator_stop_racing_a_failed_restart_is_never_undone(tmp_path: Path) -> None:
    # The restart failed before stopping anything (still running, old StartedAt);
    # once that is seen after the stop phase, the check is resolved.
    h = started(tmp_path)
    h.docker.restart_rc = 1
    h.docker.restart_stderr = "Error response from daemon: boom"
    h.stats.alive = False
    while not h.docker.restarts:
        h.step()
    h.run_for(INCOMPLETE_RESTART_S + 5)
    h.docker.containers["ultrafeeder"].running = False
    h.run_for(600)
    assert h.docker.starts == []


def test_a_removed_container_is_not_started(tmp_path: Path) -> None:
    h = started(tmp_path)
    _stop_only_restart(h)
    del h.docker.containers["ultrafeeder"]  # `docker compose down`
    h.run_for(600)
    assert h.docker.starts == []


def test_a_failed_follow_up_start_is_logged_and_not_retried(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.docker.start_rc = 1
    _stop_only_restart(h)
    h.run_for(3600)
    assert h.docker.starts == ["ultrafeeder"]
    (failed,) = h.named("start_failed")
    assert failed["rc"] == "1"


def test_a_stop_request_keeps_the_check_for_the_next_process(tmp_path: Path) -> None:
    h = started(tmp_path)
    _stop_only_restart(h)
    h.stop_requested = True
    h.run_for(INCOMPLETE_RESTART_S + 5)
    assert h.docker.starts == []
    assert h.named("decoder_start_skipped")[0]["reason"] == "stopping"
    saved = json.loads((h.state_dir / "state.json").read_text())
    assert saved["restart_check"]["target"] == "ultrafeeder"


def test_dry_run_never_records_a_check_or_starts(tmp_path: Path) -> None:
    h = started(tmp_path, replace(CFG, dry_run=True))
    h.docker.restart_mode = "stop_only"
    h.stats.alive = False
    h.run_for(600)
    assert h.docker.restarts == []
    assert h.docker.starts == []


# --- #298 budget reserved for a dead decoder ------------------------------------


def _reappear(h: Harness, devnum: int) -> None:
    h.sysfs.plug(devnum=devnum)
    h.step()


def test_reappearance_restarts_leave_the_dead_decoder_a_slot(tmp_path: Path) -> None:
    # The issue's probe: reappearance restarts at 5-minute spacing, then the decoder
    # dies 290 s after the last one. Before, the shared budget was exhausted and the
    # not_live restart waited 1785 s; now a slot is reserved for it.
    h = started(tmp_path)
    times = record_restarts(h)
    for i in range(CFG.budget_per_hour):
        _reappear(h, devnum=10 + i)
        h.run_for(300 - CFG.tick_s)
    assert len(times) == reappearance_budget(CFG)
    assert "budget_reserve" in skip_reasons(h)
    assert h.named("budget_exhausted") == []
    first_dead = h.clock.now
    h.stats.alive = False
    while len(times) == reappearance_budget(CFG):
        h.step()
        assert h.clock.now - first_dead < 1785, "the dead decoder waited on the budget"
    reasons = [e["reason"] for e in h.named("decoder_restart")]
    assert reasons[-1] == "not_live"
    assert "budget" not in skip_reasons(h)


def test_a_pending_reappearance_at_the_reserve_uses_it_when_the_decoder_is_dead(
    tmp_path: Path,
) -> None:
    cfg = replace(CFG, budget_per_hour=2, backoff_initial_s=1, backoff_max_s=1)
    h = started(tmp_path, cfg)
    times = record_restarts(h)
    _reappear(h, devnum=10)
    h.run_for(200)
    assert len(times) == 1
    _reappear(h, devnum=11)
    h.run_for(30)
    assert "budget_reserve" in skip_reasons(h)
    h.stats.alive = False
    h.run_for(200)
    assert len(times) == 2
    assert [e["reason"] for e in h.named("decoder_restart")] == ["reappeared", "not_live"]
    assert h.results[-1].state.persisted.reappearance_pending is False


def test_a_budget_of_one_reserves_nothing(tmp_path: Path) -> None:
    cfg = replace(CFG, budget_per_hour=1)
    assert reappearance_budget(cfg) == 1
    h = started(tmp_path, cfg)
    _reappear(h, devnum=10)
    h.run_for(60)
    assert h.restarts() == 1


# --- #299 ambiguous -> single ----------------------------------------------------


def test_ambiguous_then_single_at_start_is_a_first_sighting(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug("1-1", devnum=2)
    h.sysfs.plug("1-2", devnum=3)
    h.start()
    h.run_for(30)
    assert len(h.named("dongle_ambiguous")) == 1
    h.sysfs.unplug("1-2")
    h.run_for(CFG.startup_grace_s + 60)
    assert h.named("dongle_reappeared") == []
    assert h.named("dongle_present") == [
        {"event": "dongle_present", "sysfs": "1-1", "bus": "1", "dev": "2"}
    ]
    assert h.restarts() == 0
    assert h.results[-1].state.reappearances == 0


def test_ambiguous_then_a_different_single_after_a_sighting_is_a_reappearance(
    tmp_path: Path,
) -> None:
    h = started(tmp_path)  # 1-1 seen unambiguously
    h.sysfs.plug("1-2", devnum=3)
    h.step()
    h.sysfs.unplug("1-1")
    h.step()
    assert len(h.named("dongle_reappeared")) == 1


# --- #297 stats cadence ----------------------------------------------------------


def test_a_cadence_slower_than_the_window_blocks_not_live_restarts(tmp_path: Path) -> None:
    # The issue's probe: 8 restarts in 2 h with a 60 s cadence and a 30 s window.
    h = Harness(tmp_path)
    h.stats.period = 60.0
    h.sysfs.plug()
    h.start()
    h.run_for(2 * 3600)
    assert h.restarts() == 0
    (cadence,) = h.named("stats_cadence")
    assert cadence["status"] == "too_slow"
    assert cadence["cadence_s"] == "60.0"
    assert cadence["liveness_window_s"] == "30"
    assert "stats_cadence" in skip_reasons(h)
    status = json.loads((h.state_dir / "status.json").read_text())
    assert status["stats_cadence_s"] == 60.0


def test_a_cadence_above_half_the_window_is_warned_about(tmp_path: Path) -> None:
    h = started(tmp_path, clock=FakeClock(start=1000.0))
    h.stats.period = 20.0
    h.run_for(300)
    statuses = [e["status"] for e in h.named("stats_cadence")]
    assert statuses == ["slow"]


def test_the_default_cadence_logs_nothing(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.run_for(600)
    assert h.named("stats_cadence") == []


def test_fetch_errors_do_not_inflate_the_cadence(tmp_path: Path) -> None:
    h = started(tmp_path)
    h.stats.mode = "refused"
    h.run_for(120)
    h.stats.mode = "ok"
    h.run_for(120)
    assert h.named("stats_cadence") == []


def test_the_cadence_recovering_is_logged(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.stats.period = 60.0
    h.sysfs.plug()
    h.start()
    h.run_for(600)
    h.stats.period = 10.0
    h.run_for(600)
    assert [e["status"] for e in h.named("stats_cadence")] == ["too_slow", "ok"]


# --- #295 one docker inspect per tick --------------------------------------------


@pytest.mark.parametrize("feeders", [(), ("piaware", "fr24", "opensky")])
def test_one_docker_inspect_per_tick(tmp_path: Path, feeders: tuple[str, ...]) -> None:
    cfg = replace(CFG, feeder_containers=feeders)
    docker = FakeDocker()
    h = Harness(tmp_path, cfg, docker=docker)
    for name in ("ultrafeeder", *feeders):
        docker.containers[name] = FakeContainer()
    h.sysfs.plug()
    h.start()
    h.run_for(100)
    assert docker.inspects() == len(h.results)
