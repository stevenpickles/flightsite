"""The host SDR watchdog's ``status.json`` reader and its diagnostics section (slice 107).

The documents here follow ``deploy/sdr-watchdog``'s ``status_document``
(``docs/design/103-sdr-watchdog.md`` §4.4) field for field; that package is a
separate toolchain and is not importable from the backend, so its shape is
restated rather than imported.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from flightsite.api.schemas import DiagnosticsResponse, DiagnosticsSdrWatchdog
from flightsite.app import create_app
from flightsite.counters import CounterRegistry
from flightsite.demo.sdr_watchdog import DEMO_ACTION_AGO_S, demo_watchdog_status
from flightsite.diagnostics.errors import ErrorRing
from flightsite.diagnostics.sdr_watchdog import (
    MAX_STATUS_BYTES,
    STALE_AFTER_S,
    file_source,
    read_status,
)
from flightsite.diagnostics.service import collect_diagnostics

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
SYSFS = "/sys/devices/platform/scb/fd500000.pcie/pci0000:00/0000:00:00.0/usb1/1-1/1-1.3"


def document(**overrides: Any) -> dict[str, Any]:
    """A version-1 document as the watchdog writes it."""
    base: dict[str, Any] = {
        "version": 1,
        "updated_mono": 5000.0,
        "dongle": {
            "present": True,
            "sysfs": SYSFS,
            "busnum": 1,
            "devnum": 27,
            "reappearances": 2,
        },
        "decoder": {"live": True, "last_advance_age_s": 1.4},
        "last_action": {
            "mono": 4400.0,
            "target": "ultrafeeder",
            "reason": "reappeared",
            "attempt": 1,
            "dry_run": False,
            "ok": True,
            "rc": 0,
        },
        "budget_left": 5,
        "dry_run": False,
    }
    base.update(overrides)
    return base


def write(path: Path, content: object, *, age_s: float = 2.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding="utf-8")
    written = (NOW - timedelta(seconds=age_s)).timestamp()
    os.utime(path, (written, written))
    return path


@pytest.fixture
def status_path(tmp_path: Path) -> Path:
    return tmp_path / "flightsite-sdr-watchdog" / "status.json"


def test_an_absent_file_or_directory_is_not_installed(status_path: Path) -> None:
    section = read_status(status_path, now=NOW)

    assert section["status"] == "not_installed"
    assert set(section.values()) == {"not_installed", None}
    # The opt-in mount with no watchdog behind it: Docker made an empty dir.
    status_path.parent.mkdir(parents=True)
    assert read_status(status_path, now=NOW)["status"] == "not_installed"


def test_a_version_1_document_is_read_through_the_allowlist(status_path: Path) -> None:
    section = read_status(write(status_path, document()), now=NOW)

    assert section == {
        "status": "ok",
        "schema_version": 1,
        "updated_at": "2026-11-28T11:59:58.000Z",
        "age_s": 2.0,
        "dry_run": False,
        "armed": None,
        "budget_left": 5,
        "dongle": {"present": True, "reappearances": 2},
        "decoder": {"live": True, "last_advance_age_s": 1.4},
        "last_action": {
            # The file's mtime less the monotonic distance (5000 - 4400 s).
            "at": "2026-11-28T11:49:58.000Z",
            "target": "ultrafeeder",
            "reason": "reappeared",
            "attempt": 1,
            "dry_run": False,
            "ok": True,
        },
    }
    DiagnosticsSdrWatchdog.model_validate(section)
    rendered = json.dumps(section)
    for withheld in (SYSFS, "busnum", "devnum", "rc", "updated_mono", "mono"):
        assert withheld not in rendered


def test_an_old_document_is_stale(status_path: Path) -> None:
    section = read_status(write(status_path, document(), age_s=STALE_AFTER_S + 1), now=NOW)

    assert section["status"] == "stale"
    assert section["age_s"] == STALE_AFTER_S + 1
    assert section["decoder"] == {"live": True, "last_advance_age_s": 1.4}


def test_another_version_is_unsupported_and_says_nothing_else(status_path: Path) -> None:
    section = read_status(write(status_path, document(version=2)), now=NOW)

    assert section["status"] == "unsupported_version"
    assert section["schema_version"] == 2
    assert section["dongle"] is None
    assert section["updated_at"] is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[1, 2]",
        json.dumps({"dongle": {}}),  # no version
        json.dumps(document(version=True)),  # a bool is not a version
        json.dumps(document(version="1")),
        b"\xff\xfe".decode("latin-1"),
    ],
)
def test_an_undecodable_document_is_unreadable(status_path: Path, content: str) -> None:
    section = read_status(write(status_path, content), now=NOW)

    assert section["status"] == "unreadable"
    assert section["schema_version"] is None


def test_an_oversized_file_is_not_parsed(status_path: Path) -> None:
    padded = json.dumps(document(padding="x" * MAX_STATUS_BYTES))

    assert read_status(write(status_path, padded), now=NOW)["status"] == "unreadable"


def test_a_directory_where_the_file_should_be_is_unreadable(status_path: Path) -> None:
    status_path.mkdir(parents=True)

    assert read_status(status_path, now=NOW)["status"] == "unreadable"


def test_unknown_fields_are_ignored_and_wrong_types_read_as_null(status_path: Path) -> None:
    """Slice 105 may add fields to version 1; a mistyped one costs only itself."""
    doc = document(
        future_flag=True,
        armed="yes",
        budget_left=-1,
        dry_run="no",
        dongle={"present": "yes", "reappearances": 1.5, "serial": "00000001"},
        decoder={"live": 1, "last_advance_age_s": float("inf"), "extra": {}},
        last_action={
            "mono": 6000.0,  # later than the document: no time can be derived
            "target": "ultra feeder; rm -rf /",
            "reason": "Not Live!",
            "attempt": True,
            "dry_run": None,
            "ok": None,
        },
    )
    section = read_status(write(status_path, json.dumps(doc)), now=NOW)

    assert section["status"] == "ok"
    assert "future_flag" not in section
    assert section["armed"] is None
    assert section["budget_left"] is None
    assert section["dry_run"] is None
    assert section["dongle"] == {"present": None, "reappearances": None}
    assert section["decoder"] == {"live": None, "last_advance_age_s": None}
    assert section["last_action"] == {
        "at": None,
        "target": None,
        "reason": None,
        "attempt": None,
        "dry_run": None,
        "ok": None,
    }
    assert "00000001" not in json.dumps(section)
    DiagnosticsSdrWatchdog.model_validate(section)


@pytest.mark.parametrize("armed", [True, False])
def test_slice_105s_armed_flag_is_read_when_present(status_path: Path, armed: bool) -> None:
    section = read_status(write(status_path, document(armed=armed)), now=NOW)

    assert section["status"] == "ok"
    assert section["armed"] is armed
    DiagnosticsSdrWatchdog.model_validate(section)


def test_numbers_too_large_to_be_real_read_as_null_and_never_raise(status_path: Path) -> None:
    doc = document(
        updated_mono=1e300,  # the action is 1e300 s before the document
        budget_left=10**30,
        decoder={"live": True, "last_advance_age_s": 10**400},
        dongle={"present": True, "reappearances": 10**12},
    )
    section = read_status(write(status_path, json.dumps(doc)), now=NOW)

    assert section["status"] == "ok"
    assert section["last_action"]["at"] is None
    assert section["last_action"]["target"] == "ultrafeeder"
    assert section["budget_left"] is None
    assert section["decoder"]["last_advance_age_s"] is None
    assert section["dongle"]["reappearances"] is None
    DiagnosticsSdrWatchdog.model_validate(section)


@pytest.mark.parametrize("version", [10**30, -3, 0])
def test_an_implausible_version_is_unsupported_and_not_published(
    status_path: Path, version: int
) -> None:
    section = read_status(write(status_path, document(version=version)), now=NOW)

    assert section["status"] == "unsupported_version"
    assert section["schema_version"] is None


def test_missing_blocks_are_null_not_errors(status_path: Path) -> None:
    doc = {"version": 1, "last_action": None}
    section = read_status(write(status_path, doc), now=NOW)

    assert section["status"] == "ok"
    assert section["dongle"] is None
    assert section["decoder"] is None
    assert section["last_action"] is None


async def _collect(**state: Any) -> dict[str, Any]:
    app = SimpleNamespace(state=SimpleNamespace(**state))
    return await collect_diagnostics(app, counters=CounterRegistry(), ring=ErrorRing(), now=NOW)  # type: ignore[arg-type]


async def test_diagnostics_reads_the_configured_source(status_path: Path) -> None:
    write(status_path, document())

    payload = await _collect(sdr_watchdog=file_source(status_path))

    assert payload["sdr_watchdog"]["status"] == "ok"
    assert payload["sdr_watchdog"]["dongle"] == {"present": True, "reappearances": 2}
    assert SYSFS not in json.dumps(payload)


async def test_diagnostics_without_a_source_reads_not_installed_and_moves_nothing() -> None:
    payload = await _collect()

    assert payload["sdr_watchdog"]["status"] == "not_installed"


async def test_a_stale_watchdog_never_moves_the_overall_status(status_path: Path) -> None:
    write(status_path, document(decoder={"live": False}), age_s=3600)
    baseline = await _collect()

    payload = await _collect(sdr_watchdog=file_source(status_path))

    assert payload["sdr_watchdog"]["status"] == "stale"
    assert payload["status"] == baseline["status"]


def test_the_served_payload_carries_the_section(isolated_data_dir: Path) -> None:
    """The production source reads /run/flightsite-sdr-watchdog, absent on CI."""
    with TestClient(create_app(isolated_data_dir)) as client:
        body = client.get("/api/v1/diagnostics").json()

    DiagnosticsResponse.model_validate(body)
    assert body["sdr_watchdog"]["status"] in {"not_installed", "ok", "stale"}


def test_the_demo_watchdog_goes_through_the_parser() -> None:
    section = demo_watchdog_status(NOW)

    DiagnosticsSdrWatchdog.model_validate(section)
    assert section["status"] == "ok"
    assert section["dongle"] == {"present": True, "reappearances": 1}
    assert section["last_action"]["reason"] == "reappeared"
    expected = NOW - timedelta(seconds=3 + DEMO_ACTION_AGO_S)
    assert section["last_action"]["at"] == expected.isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    assert "sysfs" not in json.dumps(section)
