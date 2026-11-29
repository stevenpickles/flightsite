from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from sdr_watchdog.policy import ActionRecord, Persisted, RestartCheck
from sdr_watchdog.state import ArmStore, StateStore, atomic_write_json, read_boot_id
from tests.fakes import BOOT_A, BOOT_B

P = Persisted(
    actions=(ActionRecord(mono=100.0, target="ultrafeeder", reason="not_live"),),
    failures=1,
    backoff_s=30.0,
    next_allowed_mono=190.0,
)
MAX_WAIT = 60.0 + 1800.0  # default restart_verify_s + backoff_max_s


def test_round_trip_and_schema(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    data = json.loads((tmp_path / "state.json").read_text())
    assert data == {
        "version": 1,
        "boot_id": BOOT_A,
        "actions": [{"mono": 100.0, "target": "ultrafeeder", "reason": "not_live"}],
        "failures": 1,
        "backoff_s": 30.0,
        "next_allowed_mono": 190.0,
        "reappearance_pending": False,
        "restart_check": None,
    }
    loaded = store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT)
    assert loaded.discarded is None
    assert loaded.persisted == P


def test_reappearance_pending_round_trips(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(replace(P, reappearance_pending=True), BOOT_A)
    assert json.loads((tmp_path / "state.json").read_text())["reappearance_pending"] is True
    loaded = store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT)
    assert loaded.discarded is None
    assert loaded.persisted.reappearance_pending is True


def test_v1_state_without_reappearance_pending_loads_as_not_pending(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(replace(P, reappearance_pending=True), BOOT_A)
    data = json.loads((tmp_path / "state.json").read_text())
    del data["reappearance_pending"]  # a state file written before the key existed
    (tmp_path / "state.json").write_text(json.dumps(data))
    loaded = store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT)
    assert loaded.discarded is None
    assert loaded.persisted == P
    assert loaded.persisted.reappearance_pending is False


@pytest.mark.parametrize("value", [1, 0, "yes", None, []])
def test_non_boolean_reappearance_pending_is_invalid(tmp_path: Path, value: object) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    data = json.loads((tmp_path / "state.json").read_text())
    data["reappearance_pending"] = value
    (tmp_path / "state.json").write_text(json.dumps(data))
    loaded = store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), "invalid")


def test_missing_file_is_fresh_not_discarded(tmp_path: Path) -> None:
    loaded = StateStore(str(tmp_path / "none")).load(BOOT_A, 0.0, max_wait_s=MAX_WAIT)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), None)


def test_other_boot_is_discarded(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    loaded = store.load(BOOT_B, 200.0, max_wait_s=MAX_WAIT)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), "boot_id_mismatch")


def test_future_monotonic_stamp_is_clamped_to_now_and_keeps_the_budget(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    loaded = store.load(BOOT_A, 50.0, max_wait_s=MAX_WAIT)
    assert loaded.discarded is None
    assert loaded.persisted.actions == (
        ActionRecord(mono=50.0, target="ultrafeeder", reason="not_live"),
    )
    assert loaded.persisted.failures == 1


def test_next_allowed_is_clamped_to_verify_plus_max_backoff(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    far = Persisted(failures=3, backoff_s=120.0, next_allowed_mono=1e12)
    store.save(far, BOOT_A)
    loaded = store.load(BOOT_A, 500.0, max_wait_s=MAX_WAIT)
    assert loaded.discarded is None
    assert loaded.persisted.next_allowed_mono == 500.0 + MAX_WAIT
    store.save(P, BOOT_A)  # an ordinary, in-range value is kept as saved
    assert store.load(BOOT_A, 150.0, max_wait_s=MAX_WAIT).persisted.next_allowed_mono == 190.0


@pytest.mark.parametrize(
    "doc",
    [
        {"version": 1},
        {
            "version": 1,
            "boot_id": BOOT_A,
            "actions": [],
            "failures": -1,
            "backoff_s": 0,
            "next_allowed_mono": 0,
        },
        {
            "version": 1,
            "boot_id": BOOT_A,
            "actions": [{"mono": "x", "target": "t", "reason": "r"}],
            "failures": 0,
            "backoff_s": 0,
            "next_allowed_mono": 0,
        },
        {
            "version": 1,
            "boot_id": BOOT_A,
            "actions": [],
            "failures": True,
            "backoff_s": 0,
            "next_allowed_mono": 0,
        },
        {
            "version": 1,
            "boot_id": BOOT_A,
            "actions": [],
            "failures": 0,
            "backoff_s": -5,
            "next_allowed_mono": 0,
        },
        {
            "version": 1,
            "boot_id": BOOT_A,
            "actions": [{"mono": 10**400, "target": "t", "reason": "r"}],
            "failures": 0,
            "backoff_s": 0,
            "next_allowed_mono": 0,
        },
        {
            "version": 1,
            "boot_id": BOOT_A,
            "actions": [],
            "failures": 0,
            "backoff_s": 0,
            "next_allowed_mono": 10**400,
        },
        [],
    ],
)
def test_invalid_documents_are_discarded(tmp_path: Path, doc: object) -> None:
    (tmp_path / "state.json").write_text(json.dumps(doc))
    loaded = StateStore(str(tmp_path)).load(BOOT_A, 1e9, max_wait_s=MAX_WAIT)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), "invalid")


def test_absurdly_deep_json_is_discarded_not_raised(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text("[" * 200_000 + "]" * 200_000)
    loaded = StateStore(str(tmp_path)).load(BOOT_A, 1e9, max_wait_s=MAX_WAIT)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), "invalid")


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_state_is_0600_and_status_is_0644(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    store.save_status({"version": 1})
    assert stat.S_IMODE((tmp_path / "state.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "status.json").stat().st_mode) == 0o644


def test_atomic_write_replaces_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "status.json"
    atomic_write_json(target, {"a": 1})
    atomic_write_json(target, {"a": 2})
    assert json.loads(target.read_text()) == {"a": 2}
    assert sorted(p.name for p in target.parent.iterdir()) == ["status.json"]


def test_atomic_write_failure_keeps_old_file(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_json(target, {"a": 1})
    with pytest.raises(TypeError):
        atomic_write_json(target, {"a": object()})
    assert json.loads(target.read_text()) == {"a": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_read_boot_id(tmp_path: Path) -> None:
    path = tmp_path / "boot_id"
    path.write_text(BOOT_A + "\n")
    assert read_boot_id(str(path)) == BOOT_A
    path.write_text("")
    with pytest.raises(ValueError):
        read_boot_id(str(path))


# --- restart check (issue #296) and armed.json (issue #294) ---------------------


def test_restart_check_round_trips(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    check = RestartCheck(mono=150.0, target="ultrafeeder", started_at="2026-11-27T10:00:00Z")
    store.save(replace(P, restart_check=check), BOOT_A)
    assert json.loads((tmp_path / "state.json").read_text())["restart_check"] == {
        "mono": 150.0,
        "target": "ultrafeeder",
        "started_at": "2026-11-27T10:00:00Z",
        "answered_mono": None,
    }
    loaded = store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT)
    assert loaded.persisted.restart_check == check


def test_state_without_restart_check_loads_as_none(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    data = json.loads((tmp_path / "state.json").read_text())
    del data["restart_check"]
    (tmp_path / "state.json").write_text(json.dumps(data))
    assert store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT).persisted.restart_check is None


def test_future_restart_check_is_clamped_to_now(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(replace(P, restart_check=RestartCheck(900.0, "ultrafeeder", None)), BOOT_A)
    check = store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT).persisted.restart_check
    assert check == RestartCheck(200.0, "ultrafeeder", None)


@pytest.mark.parametrize(
    "value",
    [[], "x", {"mono": 1.0, "target": 3, "started_at": None}, {"target": "u", "started_at": 1}],
)
def test_invalid_restart_check_is_invalid(tmp_path: Path, value: object) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    data = json.loads((tmp_path / "state.json").read_text())
    data["restart_check"] = value
    (tmp_path / "state.json").write_text(json.dumps(data))
    assert store.load(BOOT_A, now_mono=200.0, max_wait_s=MAX_WAIT).discarded == "invalid"


URL = "http://127.0.0.1:8080/data/stats.json"


def test_armed_is_keyed_by_the_stats_url(tmp_path: Path) -> None:
    arm = ArmStore(str(tmp_path / "lib"))
    assert arm.load(URL).armed is False
    assert arm.load(URL).discarded is None
    arm.save(URL)  # creates the directory
    assert arm.load(URL).armed is True
    # A changed (possibly wrong) URL does not inherit the arming.
    assert arm.load("http://127.0.0.1:8081/data/stats.json").armed is False
    data = json.loads(arm.path.read_text())
    assert set(data) == {"version", "stats_url", "armed_utc"}
    assert data["armed_utc"].endswith("Z")


@pytest.mark.parametrize(
    "content", ["{not json", '{"version": 2, "stats_url": "x"}', "[]", '{"version": 1}']
)
def test_bad_armed_file_is_unarmed_and_reported(tmp_path: Path, content: str) -> None:
    arm = ArmStore(str(tmp_path))
    arm.path.write_text(content)
    loaded = arm.load(URL)
    assert (loaded.armed, loaded.discarded) == (False, "invalid")
