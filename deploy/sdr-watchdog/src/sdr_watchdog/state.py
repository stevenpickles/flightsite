"""Persistence: ``state.json`` (budget/backoff, tagged with the boot id), ``status.json``
and the durable ``armed.json`` (arming gate, design 105 §3).

All files are written atomically (temporary file in the same directory, fsync,
``os.replace``). State from another boot, or state that cannot be read or
validated, is discarded and the watchdog starts fresh (design §3, §4.4).
``armed.json`` lives outside ``/run`` so it survives reboots; it records only the
stats URL an advance was seen on and when (UTC).
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sdr_watchdog.policy import ActionRecord, Persisted, RestartCheck

STATE_VERSION = 1
ARMED_VERSION = 1
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
STATE_FILE = "state.json"
STATUS_FILE = "status.json"
ARMED_FILE = "armed.json"


def read_boot_id(path: str = BOOT_ID_PATH) -> str:
    """The kernel boot id; raises OSError/ValueError if it cannot be read."""
    text = Path(path).read_text(encoding="ascii").strip()
    if not text:
        raise ValueError(f"empty boot id in {path}")
    return text


def atomic_write_json(
    path: Path, document: dict[str, Any], *, fsync: bool = True, mode: int = 0o600
) -> None:
    """Write ``document`` atomically with permission ``mode`` (mkstemp creates 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(document, sort_keys=True, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _finite(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("not a number")
    try:
        number = float(value)
    except OverflowError as exc:  # an int too large for a float
        raise ValueError("not finite") from exc
    if not math.isfinite(number):
        raise ValueError("not finite")
    return number


def persisted_to_json(persisted: Persisted, boot_id: str) -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "boot_id": boot_id,
        "actions": [
            {"mono": a.mono, "target": a.target, "reason": a.reason} for a in persisted.actions
        ],
        "failures": persisted.failures,
        "backoff_s": persisted.backoff_s,
        "next_allowed_mono": persisted.next_allowed_mono,
        "reappearance_pending": persisted.reappearance_pending,
        "restart_check": _check_to_json(persisted.restart_check),
    }


def _check_to_json(check: RestartCheck | None) -> dict[str, Any] | None:
    if check is None:
        return None
    return {
        "mono": check.mono,
        "target": check.target,
        "started_at": check.started_at,
        "answered_mono": check.answered_mono,
    }


def _check_from_json(raw: Any) -> RestartCheck | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("restart_check")
    target, started = raw.get("target"), raw.get("started_at")
    if not isinstance(target, str) or not (started is None or isinstance(started, str)):
        raise ValueError("restart_check")
    raw_answered = raw.get("answered_mono")
    answered = None if raw_answered is None else _finite(raw_answered)
    return RestartCheck(
        mono=_finite(raw.get("mono")), target=target, started_at=started, answered_mono=answered
    )


def persisted_from_json(data: Any) -> tuple[str, Persisted]:
    """Validate a ``state.json`` document; raise ValueError if it is not one."""
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        raise ValueError("unsupported version")
    boot_id = data.get("boot_id")
    if not isinstance(boot_id, str):
        raise ValueError("boot_id")
    raw_actions = data.get("actions")
    if not isinstance(raw_actions, list):
        raise ValueError("actions")
    actions: list[ActionRecord] = []
    for item in raw_actions:
        if not isinstance(item, dict):
            raise ValueError("action")
        target, reason = item.get("target"), item.get("reason")
        if not isinstance(target, str) or not isinstance(reason, str):
            raise ValueError("action")
        actions.append(ActionRecord(mono=_finite(item.get("mono")), target=target, reason=reason))
    failures = data.get("failures")
    if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
        raise ValueError("failures")
    backoff = _finite(data.get("backoff_s"))
    next_allowed = _finite(data.get("next_allowed_mono"))
    if backoff < 0:
        raise ValueError("backoff_s")
    # Optional (added after v1 shipped): a file without it is a v1 file, not pending.
    pending = data.get("reappearance_pending", False)
    if not isinstance(pending, bool):
        raise ValueError("reappearance_pending")
    # Optional too (slice 105): absent or null = no restart awaiting confirmation.
    check = _check_from_json(data.get("restart_check"))
    actions.sort(key=lambda a: a.mono)
    return boot_id, Persisted(
        actions=tuple(actions),
        failures=failures,
        backoff_s=backoff,
        next_allowed_mono=next_allowed,
        reappearance_pending=pending,
        restart_check=check,
    )


@dataclass(frozen=True)
class LoadResult:
    persisted: Persisted
    discarded: str | None = None  # reason, when a state file existed but was not used


class StateStore:
    def __init__(self, state_dir: str, *, fsync: bool = True) -> None:
        self.directory = Path(state_dir)
        self._fsync = fsync
        self.state_path = self.directory / STATE_FILE
        self.status_path = self.directory / STATUS_FILE

    def load(self, boot_id: str, now_mono: float, *, max_wait_s: float) -> LoadResult:
        """Load this boot's state; ``max_wait_s`` bounds ``next_allowed_mono`` ahead of now.

        Monotonic stamps from this boot can never lie in the future, so an action
        stamp later than ``now_mono`` is clamped to ``now_mono`` (it still counts
        against the hourly budget) and ``next_allowed_mono`` is clamped to
        ``now_mono + max_wait_s`` (verify window + maximum backoff).
        """
        try:
            text = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return LoadResult(Persisted())
        except (OSError, UnicodeDecodeError):
            return LoadResult(Persisted(), discarded="unreadable")
        try:
            saved_boot, persisted = persisted_from_json(json.loads(text))
        except (ValueError, RecursionError):  # RecursionError: absurdly deep JSON
            return LoadResult(Persisted(), discarded="invalid")
        if saved_boot != boot_id:
            return LoadResult(Persisted(), discarded="boot_id_mismatch")
        actions = tuple(
            a if a.mono <= now_mono else replace(a, mono=now_mono) for a in persisted.actions
        )
        next_allowed = min(persisted.next_allowed_mono, now_mono + max_wait_s)
        check = persisted.restart_check
        if check is not None and check.mono > now_mono:
            check = replace(check, mono=now_mono)
        return LoadResult(
            replace(persisted, actions=actions, next_allowed_mono=next_allowed, restart_check=check)
        )

    def save(self, persisted: Persisted, boot_id: str) -> None:
        atomic_write_json(self.state_path, persisted_to_json(persisted, boot_id), fsync=self._fsync)

    def save_status(self, document: dict[str, Any]) -> None:
        # status.json is for humans (world-readable, no secrets): no fsync on every tick.
        atomic_write_json(self.status_path, document, fsync=False, mode=0o644)


@dataclass(frozen=True)
class ArmedLoad:
    armed: bool
    discarded: str | None = None  # reason, when a file existed but was not usable


class ArmStore:
    """``armed.json`` in the durable data directory: the arming gate (issue #294).

    Armed means a stats.json advance was once seen **for this stats URL** on this
    host. Keyed by the URL, so changing ``SDRWD_STATS_URL`` to a wrong value cannot
    inherit the old arming.
    """

    def __init__(self, data_dir: str, *, fsync: bool = True) -> None:
        self.path = Path(data_dir) / ARMED_FILE
        self._fsync = fsync

    def load(self, stats_url: str) -> ArmedLoad:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ArmedLoad(armed=False)
        except (OSError, UnicodeDecodeError):
            return ArmedLoad(armed=False, discarded="unreadable")
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return ArmedLoad(armed=False, discarded="invalid")
        if (
            not isinstance(data, dict)
            or data.get("version") != ARMED_VERSION
            or not isinstance(data.get("stats_url"), str)
        ):
            return ArmedLoad(armed=False, discarded="invalid")
        return ArmedLoad(armed=data["stats_url"] == stats_url)

    def save(self, stats_url: str, now_utc: datetime | None = None) -> None:
        when = (now_utc or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
        document = {"version": ARMED_VERSION, "stats_url": stats_url, "armed_utc": when}
        atomic_write_json(self.path, document, fsync=self._fsync, mode=0o644)
