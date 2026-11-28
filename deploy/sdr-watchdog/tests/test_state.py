from __future__ import annotations

import json
from pathlib import Path

import pytest

from sdr_watchdog.policy import ActionRecord, Persisted
from sdr_watchdog.state import StateStore, atomic_write_json, read_boot_id
from tests.fakes import BOOT_A, BOOT_B

P = Persisted(
    actions=(ActionRecord(mono=100.0, target="ultrafeeder", reason="not_live"),),
    failures=1,
    backoff_s=30.0,
    next_allowed_mono=190.0,
)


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
    }
    loaded = store.load(BOOT_A, now_mono=200.0)
    assert loaded.discarded is None
    assert loaded.persisted == P


def test_missing_file_is_fresh_not_discarded(tmp_path: Path) -> None:
    loaded = StateStore(str(tmp_path / "none")).load(BOOT_A, 0.0)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), None)


def test_other_boot_is_discarded(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    loaded = store.load(BOOT_B, 200.0)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), "boot_id_mismatch")


def test_future_monotonic_stamp_is_discarded(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path))
    store.save(P, BOOT_A)
    assert store.load(BOOT_A, 50.0).discarded == "future_timestamp"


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
        [],
    ],
)
def test_invalid_documents_are_discarded(tmp_path: Path, doc: object) -> None:
    (tmp_path / "state.json").write_text(json.dumps(doc))
    loaded = StateStore(str(tmp_path)).load(BOOT_A, 1e9)
    assert (loaded.persisted, loaded.discarded) == (Persisted(), "invalid")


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
