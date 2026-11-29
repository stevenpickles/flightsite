from __future__ import annotations

import pytest

from sdr_watchdog.config import KNOWN_VARIABLES, Config, ConfigError, load_config


def test_defaults_match_the_design_table() -> None:
    cfg = load_config({})
    assert cfg == Config()
    assert cfg.env_items() == {
        "SDRWD_DECODER_CONTAINER": "ultrafeeder",
        "SDRWD_FEEDER_CONTAINERS": "piaware,fr24,opensky",
        "SDRWD_STATS_URL": "http://127.0.0.1:8080/data/stats.json",
        "SDRWD_USB_VID": "0bda",
        "SDRWD_USB_PID": "2838",
        "SDRWD_USB_SERIAL": "",
        "SDRWD_TICK_S": "5",
        "SDRWD_LIVENESS_WINDOW_S": "30",
        "SDRWD_SETTLE_S": "8",
        "SDRWD_DECODER_GRACE_S": "40",
        "SDRWD_STARTUP_GRACE_S": "120",
        "SDRWD_RESTART_VERIFY_S": "60",
        "SDRWD_BACKOFF_INITIAL_S": "30",
        "SDRWD_BACKOFF_MAX_S": "1800",
        "SDRWD_BACKOFF_RESET_LIVE_S": "600",
        "SDRWD_BUDGET_PER_HOUR": "6",
        "SDRWD_RESTART_ON_REAPPEARANCE": "1",
        "SDRWD_DRY_RUN": "0",
        "SDRWD_STATE_DIR": "/run/flightsite-sdr-watchdog",
        "SDRWD_DATA_DIR": "/var/lib/flightsite-sdr-watchdog",
        "SDRWD_SYSFS_ROOT": "/sys",
        "SDRWD_DOCKER": "/usr/bin/docker",
        "SDRWD_HTTP_TIMEOUT_S": "3",
        "SDRWD_DOCKER_TIMEOUT_S": "60",
    }
    assert set(KNOWN_VARIABLES) == set(cfg.env_items())


def test_values_are_parsed() -> None:
    cfg = load_config(
        {
            "SDRWD_DECODER_CONTAINER": "readsb.1",
            "SDRWD_FEEDER_CONTAINERS": "piaware, fr24",
            "SDRWD_STATS_URL": "https://decoder.local/data/stats.json",
            "SDRWD_USB_VID": "0BDA",
            "SDRWD_USB_PID": "2832",
            "SDRWD_USB_SERIAL": "00001090",
            "SDRWD_TICK_S": "10",
            "SDRWD_BACKOFF_INITIAL_S": "60",
            "SDRWD_BACKOFF_MAX_S": "60",
            "SDRWD_DRY_RUN": "1",
            "SDRWD_STATE_DIR": "/var/lib/x",
            "PATH": "/usr/bin",  # non-SDRWD keys are ignored
        }
    )
    assert cfg.decoder_container == "readsb.1"
    assert cfg.feeder_containers == ("piaware", "fr24")
    assert cfg.usb_vid == "0bda"
    assert cfg.usb_serial == "00001090"
    assert cfg.tick_s == 10
    assert cfg.backoff_max_s == 60
    assert cfg.dry_run is True


def test_four_feeders_are_allowed() -> None:
    cfg = load_config({"SDRWD_FEEDER_CONTAINERS": "a,b,c,d"})
    assert cfg.feeder_containers == ("a", "b", "c", "d")


def test_empty_feeder_list_and_serial_are_allowed() -> None:
    cfg = load_config({"SDRWD_FEEDER_CONTAINERS": "", "SDRWD_USB_SERIAL": ""})
    assert cfg.feeder_containers == ()
    assert cfg.usb_serial == ""


@pytest.mark.parametrize(("raw", "expected"), [("0", False), ("1", True)])
def test_restart_on_reappearance_accepts_0_and_1(raw: str, expected: bool) -> None:
    cfg = load_config({"SDRWD_RESTART_ON_REAPPEARANCE": raw})
    assert cfg.restart_on_reappearance is expected
    assert cfg.env_items()["SDRWD_RESTART_ON_REAPPEARANCE"] == raw


def test_restart_on_reappearance_defaults_on() -> None:
    assert load_config({}).restart_on_reappearance is True


def test_dry_run_override_beats_env() -> None:
    assert load_config({"SDRWD_DRY_RUN": "0"}, dry_run_override=True).dry_run is True


def test_unknown_key_is_an_error() -> None:
    with pytest.raises(ConfigError) as info:
        load_config({"SDRWD_TICKS": "5"})
    assert info.value.problems == ["SDRWD_TICKS: unknown variable"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SDRWD_DECODER_CONTAINER", "-bad"),
        ("SDRWD_DECODER_CONTAINER", "a" * 129),
        ("SDRWD_DECODER_CONTAINER", "ultra feeder"),
        ("SDRWD_FEEDER_CONTAINERS", "piaware,,fr24"),
        ("SDRWD_FEEDER_CONTAINERS", "piaware,piaware"),
        ("SDRWD_FEEDER_CONTAINERS", "a,b,c,d,e"),  # > 4: one observe must fit WatchdogSec
        ("SDRWD_STATS_URL", "ftp://x/stats.json"),
        ("SDRWD_STATS_URL", "127.0.0.1:8080/data/stats.json"),
        ("SDRWD_STATS_URL", "http://user:pass@127.0.0.1:8080/data/stats.json"),
        ("SDRWD_STATS_URL", "http://user@127.0.0.1:8080/data/stats.json"),
        ("SDRWD_USB_VID", "bda"),
        ("SDRWD_USB_PID", "28g8"),
        ("SDRWD_USB_SERIAL", "x" * 65),
        ("SDRWD_USB_SERIAL", "ab\ncd"),
        ("SDRWD_TICK_S", "0"),
        ("SDRWD_TICK_S", "31"),
        ("SDRWD_TICK_S", "5.5"),
        ("SDRWD_TICK_S", "-1"),
        ("SDRWD_TICK_S", "five"),
        ("SDRWD_TICK_S", ""),
        ("SDRWD_LIVENESS_WINDOW_S", "24"),
        ("SDRWD_LIVENESS_WINDOW_S", "601"),
        ("SDRWD_SETTLE_S", "121"),
        ("SDRWD_DECODER_GRACE_S", "601"),
        ("SDRWD_STARTUP_GRACE_S", "3601"),
        ("SDRWD_RESTART_VERIFY_S", "9"),
        ("SDRWD_BACKOFF_INITIAL_S", "0"),
        ("SDRWD_BACKOFF_MAX_S", "86401"),
        ("SDRWD_BACKOFF_MAX_S", "29"),  # < default initial
        ("SDRWD_BACKOFF_RESET_LIVE_S", "59"),
        ("SDRWD_BUDGET_PER_HOUR", "0"),
        ("SDRWD_BUDGET_PER_HOUR", "61"),
        ("SDRWD_DRY_RUN", "yes"),
        ("SDRWD_DRY_RUN", "true"),
        ("SDRWD_RESTART_ON_REAPPEARANCE", "2"),
        ("SDRWD_RESTART_ON_REAPPEARANCE", "yes"),
        ("SDRWD_RESTART_ON_REAPPEARANCE", "true"),
        ("SDRWD_RESTART_ON_REAPPEARANCE", ""),
        ("SDRWD_STATE_DIR", "relative/dir"),
        ("SDRWD_SYSFS_ROOT", "sys"),
        ("SDRWD_DOCKER", "docker"),
        ("SDRWD_HTTP_TIMEOUT_S", "31"),
        ("SDRWD_DOCKER_TIMEOUT_S", "4"),
        ("SDRWD_DOCKER_TIMEOUT_S", "81"),
    ],
)
def test_invalid_values_are_errors(key: str, value: str) -> None:
    with pytest.raises(ConfigError) as info:
        load_config({key: value})
    assert len(info.value.problems) == 1
    assert info.value.problems[0].startswith(f"{key}: ")


def test_all_problems_are_reported_together() -> None:
    with pytest.raises(ConfigError) as info:
        load_config({"SDRWD_TICK_S": "0", "SDRWD_NOPE": "1", "SDRWD_DRY_RUN": "2"})
    assert len(info.value.problems) == 3


def test_range_boundaries_are_inclusive() -> None:
    cfg = load_config(
        {
            "SDRWD_TICK_S": "30",
            "SDRWD_LIVENESS_WINDOW_S": "600",
            "SDRWD_SETTLE_S": "0",
            "SDRWD_RESTART_VERIFY_S": "10",
            "SDRWD_BACKOFF_INITIAL_S": "3600",
            "SDRWD_BACKOFF_MAX_S": "86400",
            "SDRWD_BUDGET_PER_HOUR": "60",
            "SDRWD_DOCKER_TIMEOUT_S": "5",
        }
    )
    assert (cfg.tick_s, cfg.liveness_window_s, cfg.settle_s) == (30, 600, 0)
    # the window's lower bound, with the longest tick it allows
    assert (
        load_config({"SDRWD_TICK_S": "12", "SDRWD_LIVENESS_WINDOW_S": "25"}).liveness_window_s == 25
    )


def test_a_tick_longer_than_half_the_liveness_window_is_rejected() -> None:
    # Review of slice 105: with SDRWD_TICK_S above the stats.json cadence the
    # measured cadence is a multiple of the tick (tick 30, window 25 read a healthy
    # 10 s readsb as too slow).
    with pytest.raises(ConfigError) as info:
        load_config({"SDRWD_TICK_S": "30", "SDRWD_LIVENESS_WINDOW_S": "25"})
    assert info.value.problems == ["SDRWD_TICK_S: must be <= half of SDRWD_LIVENESS_WINDOW_S (25)"]
    with pytest.raises(ConfigError):
        load_config({"SDRWD_TICK_S": "16"})
    assert load_config({"SDRWD_TICK_S": "15"}).tick_s == 15
    assert load_config({"SDRWD_TICK_S": "30", "SDRWD_LIVENESS_WINDOW_S": "60"}).tick_s == 30
