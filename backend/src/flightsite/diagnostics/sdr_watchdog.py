"""The optional host SDR watchdog, as the Health page sees it (slice 107, issue #291).

ADR-0018's watchdog runs on the host, outside every FlightSite container, and
writes a small, world-readable ``status.json`` into its runtime directory every
tick (``deploy/sdr-watchdog/src/sdr_watchdog/act.py``, ``status_document``).
FlightSite never talks to the watchdog: when the owner opts in, compose bind-
mounts that directory read-only into the backend at the same path, and this
module reads the file on each diagnostics request. Without the mount — every
install that has not opted in, and every install without the watchdog — the
file is simply absent and the section reads ``not_installed``.

What this reader promises
-------------------------

* **Schema-versioned.** Only ``version`` 1 (the format slice 103 shipped,
  ``docs/design/103-sdr-watchdog.md`` §4.4) is interpreted; any other version
  reads ``unsupported_version`` with nothing else, so a future format change
  can never be misread as the old one.
* **Tolerant.** Unknown keys are ignored (slice 105 may add some to version 1),
  and a field of the wrong type is ``None`` rather than a failed read — a
  watchdog that published half a document yields half a card.
* **Allowlisting.** Every published value is copied field by field and
  type-checked; free text is limited to two tokens matched against strict
  patterns (the restarted container's name and the restart reason). The
  dongle's sysfs path and bus/device numbers, and the restart's exit code, are
  never read into the payload.
* **Bounded.** A file over :data:`MAX_STATUS_BYTES` is not parsed; a number
  too large to be real (a version, a count, a float that overflows) reads
  ``None``. The reader never raises.
* **Arming.** Slice 105 adds an optional top-level ``armed`` flag to version
  1 (the watchdog will not restart the decoder until it has seen it live
  once); it is read when present and ``None`` otherwise.

Timestamps
----------

The watchdog stamps its document with ``CLOCK_MONOTONIC`` seconds
(``updated_mono``, ``last_action.mono``), which mean nothing as wall-clock
times. The file's own modification time is used instead: it is rewritten
atomically on every tick, so its mtime *is* when the document was written.
The last action's time is that mtime minus the monotonic distance between the
action and the document — two readings of the same clock, so the difference
is exact whatever the container's view of the clock. A document older than
:data:`STALE_AFTER_S` reads ``stale``: the watchdog stopped writing (stopped
for maintenance, crashed, or uninstalled with its directory left behind).
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

#: Where the watchdog writes (``RuntimeDirectory=flightsite-sdr-watchdog``) and
#: where the opt-in compose mount puts it inside the backend container.
STATUS_PATH: Final = Path("/run/flightsite-sdr-watchdog/status.json")

#: The only ``status.json`` format this build interprets.
SUPPORTED_VERSION: Final = 1

#: The watchdog rewrites the file every 5 s tick, but one tick can hold it
#: back far longer: an observe is bounded at ~80 s (a 30 s HTTP timeout plus
#: 10 s for each of up to five ``docker inspect`` calls) and a restart in the
#: same tick at another ~80 s (``SDRWD_DOCKER_TIMEOUT_S``), so a healthy
#: watchdog can go ~160 s between writes. Older than this — comfortably above
#: that worst case — is ``stale``.
STALE_AFTER_S: Final = 300.0

#: Larger versions or counts are not plausible and are not published.
_MAX_VERSION: Final = 1_000
_MAX_COUNT: Final = 1_000_000_000

#: Larger than any document the watchdog writes, by two orders of magnitude.
MAX_STATUS_BYTES: Final = 64 * 1024

STATUS_NOT_INSTALLED: Final = "not_installed"
STATUS_OK: Final = "ok"
STATUS_STALE: Final = "stale"
STATUS_UNREADABLE: Final = "unreadable"
STATUS_UNSUPPORTED: Final = "unsupported_version"

#: The watchdog's own container-name validation (ADR-0018 Consequences).
_CONTAINER_NAME: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
#: Restart reasons are short snake_case tokens (``not_live``, ``reappeared``).
_REASON: Final = re.compile(r"^[a-z][a-z_]{0,31}$")

#: Reads the diagnostics section at an instant. Synchronous (file I/O).
WatchdogSource = Callable[[datetime], dict[str, Any]]


def empty_section(status: str = STATUS_NOT_INSTALLED) -> dict[str, Any]:
    """The section with every field ``null`` — the stable key set (``docs/API.md`` §2.7)."""
    return {
        "status": status,
        "schema_version": None,
        "updated_at": None,
        "age_s": None,
        "dry_run": None,
        "armed": None,
        "budget_left": None,
        "dongle": None,
        "decoder": None,
        "last_action": None,
    }


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_COUNT:
        return None
    return value


def _seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer beyond any float
        return None
    return number if math.isfinite(number) else None


def _token(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _block(document: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    value = document.get(key)
    return value if isinstance(value, dict) else None


def _last_action(
    action: Mapping[str, Any], *, updated_mono: float | None, written_at: datetime
) -> dict[str, Any]:
    mono = _seconds(action.get("mono"))
    at: str | None = None
    if mono is not None and updated_mono is not None and updated_mono >= mono:
        try:
            at = _iso(written_at - timedelta(seconds=updated_mono - mono))
        except (OverflowError, ValueError):  # a distance no calendar can hold
            at = None
    return {
        "at": at,
        "target": _token(action.get("target"), _CONTAINER_NAME),
        "reason": _token(action.get("reason"), _REASON),
        "attempt": _count(action.get("attempt")),
        "dry_run": _bool(action.get("dry_run")),
        "ok": _bool(action.get("ok")),
    }


def parse_status(document: object, *, written_at: datetime, now: datetime) -> dict[str, Any]:
    """Turn one decoded ``status.json`` into the diagnostics section."""
    if not isinstance(document, dict):
        return empty_section(STATUS_UNREADABLE)
    version = document.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        return empty_section(STATUS_UNREADABLE)
    if version != SUPPORTED_VERSION:
        published = version if 0 < version <= _MAX_VERSION else None
        return {**empty_section(STATUS_UNSUPPORTED), "schema_version": published}

    age_s = max(0.0, (now - written_at).total_seconds())
    dongle = _block(document, "dongle")
    decoder = _block(document, "decoder")
    action = _block(document, "last_action")
    advance_age = None if decoder is None else _seconds(decoder.get("last_advance_age_s"))
    return {
        "status": STATUS_STALE if age_s > STALE_AFTER_S else STATUS_OK,
        "schema_version": version,
        "updated_at": _iso(written_at),
        "age_s": round(age_s, 1),
        "dry_run": _bool(document.get("dry_run")),
        "armed": _bool(document.get("armed")),
        "budget_left": _count(document.get("budget_left")),
        "dongle": None
        if dongle is None
        else {
            "present": _bool(dongle.get("present")),
            "reappearances": _count(dongle.get("reappearances")),
        },
        "decoder": None
        if decoder is None
        else {
            "live": _bool(decoder.get("live")),
            "last_advance_age_s": None if advance_age is None or advance_age < 0 else advance_age,
        },
        "last_action": None
        if action is None
        else _last_action(
            action, updated_mono=_seconds(document.get("updated_mono")), written_at=written_at
        ),
    }


def read_status(path: Path, *, now: datetime) -> dict[str, Any]:
    """Read and parse the file at ``path``. Never raises.

    Absent (or its directory absent) is ``not_installed``; anything else that
    stops the read — a permission, a directory where the file should be, an
    oversized or undecodable file — is ``unreadable``.
    """
    try:
        with path.open("rb") as handle:
            # The open file's own mtime: the watchdog replaces the file, so a
            # second lookup by name could stat a newer document than was read.
            written_at = datetime.fromtimestamp(os.fstat(handle.fileno()).st_mtime, tz=UTC)
            raw = handle.read(MAX_STATUS_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return empty_section(STATUS_NOT_INSTALLED)
    except (OSError, OverflowError, ValueError):
        return empty_section(STATUS_UNREADABLE)
    if len(raw) > MAX_STATUS_BYTES:
        return empty_section(STATUS_UNREADABLE)
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return empty_section(STATUS_UNREADABLE)
    return parse_status(document, written_at=written_at, now=now)


def file_source(path: Path = STATUS_PATH) -> WatchdogSource:
    """The production source: the mounted ``status.json``."""

    def read(now: datetime) -> dict[str, Any]:
        return read_status(path, now=now)

    return read


__all__ = [
    "MAX_STATUS_BYTES",
    "STALE_AFTER_S",
    "STATUS_NOT_INSTALLED",
    "STATUS_OK",
    "STATUS_PATH",
    "STATUS_STALE",
    "STATUS_UNREADABLE",
    "STATUS_UNSUPPORTED",
    "SUPPORTED_VERSION",
    "WatchdogSource",
    "empty_section",
    "file_source",
    "parse_status",
    "read_status",
]
