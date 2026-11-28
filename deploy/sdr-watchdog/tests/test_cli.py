"""CLI and main loop: exit codes, --check-config, --once, signals, notify, no secrets."""

from __future__ import annotations

import io
import json
import signal
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_watchdog.__main__ import EXIT_CONFIG, EXIT_OK, EXIT_RUNTIME, main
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
    assert h.notified == ["STOPPING=1", "READY=1", "WATCHDOG=1"]
    status = (h.state_dir / "status.json").read_text()
    for text in (out, err, h.out.getvalue(), status):
        assert SECRET not in text


def test_runtime_error_in_loop_exits_1(tmp_path: Path, restore_signals: None) -> None:
    h = Harness(tmp_path)

    def boom() -> Observation:
        raise RuntimeError("unexpected")

    rc, _, err = run_main([], harness_env(h), deps=replace(h.deps, observe=boom))
    assert rc == EXIT_RUNTIME
    assert h.named("stop") == [{"event": "stop", "reason": "error", "error": "RuntimeError"}]
    assert "RuntimeError" in err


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
    assert h.notified == ["READY=1", "WATCHDOG=1", "WATCHDOG=1", "WATCHDOG=1"]
    assert waits == [5.0, 5.0, 5.0]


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
        "attempt",
        "backoff_s",
        "rc",
        "stderr",
        "until_s",
        "name",
        "signal",
        "error",
        *h.cfg.env_items(),
    }
    for event in h.events:
        assert set(event) <= allowed_keys
