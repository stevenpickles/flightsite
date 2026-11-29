"""CLI and main loop: exit codes, --check-config, --once, signals, notify, no secrets."""

from __future__ import annotations

import io
import json
import signal
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_watchdog.__main__ import EXIT_CONFIG, EXIT_OK, EXIT_RUNTIME, main
from sdr_watchdog.config import Config
from sdr_watchdog.observe import Observation
from tests.fakes import Harness

SECRET = "s3cr3t-feeder-key-0123456789"


def harness_env(h: Harness) -> dict[str, str]:
    return {
        "SDRWD_SYSFS_ROOT": h.cfg.sysfs_root,
        "SDRWD_STATE_DIR": h.cfg.state_dir,
        # Unrelated secrets in the same environment must never be echoed.
        "FR24KEY": SECRET,
        "PIAWARE_FEEDER_ID": SECRET,
        "OPENSKY_PASSWORD": SECRET,
    }


@pytest.fixture
def restore_signals() -> Iterator[None]:
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield
    for s, handler in saved.items():
        signal.signal(s, handler)


def run_main(argv: list[str], env: dict[str, str], **kwargs: object) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    rc = main(argv, env=env, stdout=out, stderr=err, **kwargs)  # type: ignore[arg-type]
    return rc, out.getvalue(), err.getvalue()


def test_check_config_prints_effective_config_and_exits_0() -> None:
    rc, out, err = run_main(["--check-config"], {"SDRWD_TICK_S": "7", "FR24KEY": SECRET})
    assert rc == EXIT_OK
    data = json.loads(out)
    assert data["SDRWD_TICK_S"] == "7"
    assert data["SDRWD_DRY_RUN"] == "0"
    assert SECRET not in out + err


def test_check_config_with_dry_run_flag() -> None:
    rc, out, _ = run_main(["--check-config", "--dry-run"], {})
    assert rc == EXIT_OK
    assert json.loads(out)["SDRWD_DRY_RUN"] == "1"


@pytest.mark.parametrize(
    "env",
    [
        {"SDRWD_TICK": "5"},
        {"SDRWD_TICK_S": "0"},
        {"SDRWD_DRY_RUN": "maybe"},
        {"SDRWD_STATS_URL": "file:///etc/passwd"},
    ],
)
def test_config_errors_exit_2_with_a_clear_message(env: dict[str, str]) -> None:
    rc, out, err = run_main([], env)
    assert rc == EXIT_CONFIG
    assert out == ""
    assert "configuration error" in err
    assert next(iter(env)) in err


def test_bad_flag_exits_2() -> None:
    with pytest.raises(SystemExit) as info:
        run_main(["--bogus"], {})
    assert info.value.code == 2


def test_once_prints_observation_and_decision_and_writes_nothing(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug(devnum=16)
    rc, out, err = run_main(["--once"], harness_env(h), deps=h.deps)
    assert rc == EXIT_OK
    data = json.loads(out)
    assert set(data) == {"now_mono", "observation", "decision"}
    assert data["observation"]["dongle"]["matches"] == [{"sysfs": "1-1", "busnum": 1, "devnum": 16}]
    assert data["observation"]["stats"]["doc"]["samples_processed"] > 0
    assert data["observation"]["docker"]["decoder"]["running"] is True
    assert data["decision"]["decoder"] == "unknown"
    assert not any(a["type"] == "restart" for a in data["decision"]["actions"])
    assert not h.state_dir.exists()
    assert h.docker.restarts == []
    assert SECRET not in out + err + h.out.getvalue()


def test_once_runtime_error_exits_1(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    def boom() -> Observation:
        raise RuntimeError("unexpected")

    rc, _, err = run_main(["--once"], harness_env(h), deps=replace(h.deps, observe=boom))
    assert rc == EXIT_RUNTIME
    assert "RuntimeError" in err


def test_sigterm_stops_cleanly_with_notifications(tmp_path: Path, restore_signals: None) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    inner = h.deps.observe

    def observe_then_sigterm() -> Observation:
        signal.raise_signal(signal.SIGTERM)
        return inner()

    rc, out, err = run_main([], harness_env(h), deps=replace(h.deps, observe=observe_then_sigterm))
    assert rc == EXIT_OK, err
    events = [e["event"] for e in h.events]
    assert events[0:2] == ["start", "config"]
    assert events[-1] == "stop"
    assert h.named("stop") == [{"event": "stop", "reason": "signal", "signal": "SIGTERM"}]
    assert h.notified == ["STOPPING=1", "WATCHDOG=1", "READY=1", "WATCHDOG=1"]
    status = (h.state_dir / "status.json").read_text()
    for text in (out, err, h.out.getvalue(), status):
        assert SECRET not in text


def test_sigterm_during_the_wait_wakes_the_loop_at_once(
    tmp_path: Path, restore_signals: None
) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    env = {
        **harness_env(h),
        "SDRWD_TICK_S": "30",
        "SDRWD_LIVENESS_WINDOW_S": "60",
    }  # the loop sleeps 30 s real time
    timer = threading.Timer(0.5, signal.raise_signal, args=(signal.SIGTERM,))
    began = time.monotonic()
    timer.start()
    try:
        rc, _, err = run_main([], env, deps=h.deps)
    finally:
        timer.cancel()
    assert rc == EXIT_OK, err
    assert time.monotonic() - began < 10.0
    assert h.named("stop") == [{"event": "stop", "reason": "signal", "signal": "SIGTERM"}]
    assert h.notified[-1] == "STOPPING=1"


def test_error_while_observing_is_logged_and_the_loop_continues(
    tmp_path: Path, restore_signals: None
) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    inner = h.deps.observe
    calls: list[int] = []

    def flaky() -> Observation:
        calls.append(1)
        if len(calls) <= 2:
            raise RuntimeError("unexpected")
        signal.raise_signal(signal.SIGTERM)
        return inner()

    env = {**harness_env(h), "SDRWD_TICK_S": "1"}
    rc, _, err = run_main([], env, deps=replace(h.deps, observe=flaky))
    assert rc == EXIT_OK, err
    assert len(calls) == 3
    # Logged once per change of error type, then a normal tick.
    assert h.named("tick_error") == [{"event": "tick_error", "error": "RuntimeError"}]
    assert len(h.named("dongle_present")) == 1
    assert h.named("stop") == [{"event": "stop", "reason": "signal", "signal": "SIGTERM"}]


def test_tick_error_is_logged_again_after_a_good_tick(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    h.start()
    inner = h.deps.observe
    script = ["TypeError", "TypeError", "ok", "TypeError", "OverflowError"]

    def scripted() -> Observation:
        kind = script.pop(0)
        if kind == "TypeError":
            raise TypeError("x")
        if kind == "OverflowError":
            raise OverflowError("x")
        return inner()

    h.watchdog.deps = replace(h.deps, observe=scripted)
    h.watchdog.run(lambda _s: not script)
    assert [e["error"] for e in h.named("tick_error")] == [
        "TypeError",
        "TypeError",
        "OverflowError",
    ]


def test_twelve_consecutive_tick_errors_stop_the_watchdog_with_exit_1(
    tmp_path: Path, restore_signals: None
) -> None:
    """A persistent error must not leave systemd petted by a watchdog that does nothing."""
    h = Harness(tmp_path)
    calls: list[int] = []

    def broken() -> Observation:
        calls.append(1)
        h.clock.advance(h.cfg.tick_s)  # the fake clock makes every wait zero-length
        if len(calls) >= 20:
            signal.raise_signal(signal.SIGTERM)  # bounds the test if the loop never gives up
        raise RuntimeError("persistent")

    rc, _, err = run_main([], harness_env(h), deps=replace(h.deps, observe=broken))
    assert rc == EXIT_RUNTIME
    assert len(calls) == 12
    assert h.named("tick_error") == [{"event": "tick_error", "error": "RuntimeError"}]
    assert h.named("stop") == [
        {"event": "stop", "reason": "error", "error": "RuntimeError", "consecutive": "12"}
    ]
    assert "RuntimeError" in err


def test_a_good_tick_resets_the_consecutive_tick_error_count(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    h.start()
    inner = h.deps.observe
    script = ["err"] * 11 + ["ok"] + ["err"] * 11 + ["ok"]

    def scripted() -> Observation:
        if script.pop(0) == "err":
            raise RuntimeError("x")
        return inner()

    h.watchdog.deps = replace(h.deps, observe=scripted)
    h.watchdog.run(lambda _s: not script)  # 22 failures in all, never 12 in a row
    assert script == []
    assert len(h.named("tick_error")) == 2


def test_state_write_failure_in_loop_exits_1(tmp_path: Path, restore_signals: None) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()

    def broken_save(document: object) -> None:
        raise OSError(30, "Read-only file system")

    h.store.save_status = broken_save  # type: ignore[method-assign]
    rc, _, err = run_main([], harness_env(h), deps=h.deps)
    assert rc == EXIT_RUNTIME
    assert h.named("tick_error") == []
    assert h.named("stop") == [{"event": "stop", "reason": "error", "error": "OSError"}]
    assert "OSError" in err


def test_boot_id_failure_exits_1(tmp_path: Path, restore_signals: None) -> None:
    h = Harness(tmp_path)

    def no_boot_id() -> str:
        raise FileNotFoundError(2, "No such file", "/proc/sys/kernel/random/boot_id")

    rc, _, err = run_main([], harness_env(h), deps=replace(h.deps, boot_id=no_boot_id))
    assert "FileNotFoundError" in err
    assert rc == EXIT_RUNTIME
    assert h.named("stop") == [{"event": "stop", "reason": "error", "error": "FileNotFoundError"}]


def test_config_event_is_exactly_the_effective_config(tmp_path: Path) -> None:
    h = Harness(tmp_path).start()
    config = h.named("config")[0]
    del config["event"]
    assert config == h.cfg.env_items()
    assert h.named("start")[0]["dry_run"] == "false"


def test_run_loop_notifies_ready_once_and_watchdog_every_tick(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    h.start()
    waits: list[float] = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        h.clock.advance(seconds)
        return len(waits) >= 3

    h.watchdog.run(wait)
    # WATCHDOG=1 once after each observe and once after each completed tick.
    assert h.notified == ["WATCHDOG=1", "READY=1", "WATCHDOG=1", *["WATCHDOG=1"] * 4]
    assert waits == [5.0, 5.0, 5.0]


def test_watchdog_is_pinged_between_observe_and_restart(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.sysfs.plug()
    h.start()
    h.tick()
    h.run_for(Config().startup_grace_s + 10)
    inner = h.deps.observe

    def marked() -> Observation:
        obs = inner()
        h.notified.append("<observed>")
        return obs

    h.watchdog.deps = replace(h.deps, observe=marked)
    h.docker.on_restart.append(lambda: h.notified.append("<restart>"))
    h.stats.alive = False
    h.notified.clear()
    h.run_for(60)
    assert h.restarts() == 1
    i = h.notified.index("<restart>")
    assert h.notified[i - 3 : i] == ["<observed>", "WATCHDOG=1", "WATCHDOG=1"]


def test_status_and_journal_contain_only_effective_config(tmp_path: Path) -> None:
    h = Harness(tmp_path).start()
    h.sysfs.plug()
    h.tick()
    h.run_for(600)
    status = json.loads((h.state_dir / "status.json").read_text())
    blob = json.dumps(status) + h.out.getvalue()
    assert SECRET not in blob
    # Every key=value in the journal is either an event field or a config value.
    allowed_keys = {
        "event",
        "version",
        "dry_run",
        "sysfs",
        "bus",
        "dev",
        "old",
        "new",
        "count",
        "since_s",
        "reason",
        "trigger",
        "attempt",
        "backoff_s",
        "rc",
        "stderr",
        "until_s",
        "name",
        "signal",
        "error",
        "stats_error",
        "consecutive",
        *h.cfg.env_items(),
    }
    for event in h.events:
        assert set(event) <= allowed_keys
