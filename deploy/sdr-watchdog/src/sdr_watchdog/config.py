"""Configuration from ``SDRWD_*`` environment variables (design §4.1).

Every variable has a default; any unknown ``SDRWD_*`` key or invalid value is a
:class:`ConfigError` (the CLI exits 2). Only the effective configuration is ever
reported; the rest of the environment is never read or echoed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

PREFIX = "SDRWD_"

_CONTAINER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
_CONTAINER_RE = re.compile(_CONTAINER_PATTERN)
_HEX4_RE = re.compile(r"^[0-9a-f]{4}$")
_INT_RE = re.compile(r"^[0-9]+$")
# The decoder and every feeder are inspected by one `docker inspect` call (10 s
# timeout) per tick, so with the stats fetch (<= 30 s) one observe stays <= 40 s,
# well under the unit's WatchdogSec=90 (design 105 §5). The cap keeps the log and
# the status document small.
MAX_FEEDERS = 4


class ConfigError(Exception):
    """One or more configuration problems; ``str()`` lists them all."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Config:
    decoder_container: str = "ultrafeeder"
    feeder_containers: tuple[str, ...] = ("piaware", "fr24", "opensky")
    stats_url: str = "http://127.0.0.1:8080/data/stats.json"
    usb_vid: str = "0bda"
    usb_pid: str = "2838"
    usb_serial: str = ""
    tick_s: int = 5
    liveness_window_s: int = 30
    settle_s: int = 8
    decoder_grace_s: int = 40
    startup_grace_s: int = 120
    restart_verify_s: int = 60
    backoff_initial_s: int = 30
    backoff_max_s: int = 1800
    backoff_reset_live_s: int = 600
    budget_per_hour: int = 6
    restart_on_reappearance: bool = True
    dry_run: bool = False
    state_dir: str = "/run/flightsite-sdr-watchdog"
    data_dir: str = "/var/lib/flightsite-sdr-watchdog"
    sysfs_root: str = "/sys"
    docker: str = "/usr/bin/docker"
    http_timeout_s: int = 3
    docker_timeout_s: int = 60

    def env_items(self) -> dict[str, str]:
        """The effective configuration keyed by environment variable name."""
        out: dict[str, str] = {}
        for f in fields(self):
            value: Any = getattr(self, f.name)
            if isinstance(value, bool):
                text = "1" if value else "0"
            elif isinstance(value, tuple):
                text = ",".join(value)
            else:
                text = str(value)
            out[PREFIX + f.name.upper()] = text
        return out


def _is_absolute(text: str) -> bool:
    # The watchdog runs on Linux (POSIX paths); also accept the native form so the
    # test suite can point it at a temporary directory on any development OS.
    return PurePosixPath(text).is_absolute() or Path(text).is_absolute()


def _container(text: str) -> str:
    if not _CONTAINER_RE.match(text):
        raise ValueError(f"must match {_CONTAINER_PATTERN}")
    return text


def _container_list(text: str) -> tuple[str, ...]:
    if text == "":
        return ()
    names = tuple(part.strip() for part in text.split(","))
    for name in names:
        if not _CONTAINER_RE.match(name):
            raise ValueError(f"container name {name!r} must match {_CONTAINER_PATTERN}")
    if len(set(names)) != len(names):
        raise ValueError("duplicate container name")
    if len(names) > MAX_FEEDERS:
        raise ValueError(f"at most {MAX_FEEDERS} names")
    return names


def _url(text: str) -> str:
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("must be an http:// or https:// URL")
    if "@" in parts.netloc:
        raise ValueError("must not contain user info (user:password@)")
    return text


def _hex4(text: str) -> str:
    lowered = text.lower()
    if not _HEX4_RE.match(lowered):
        raise ValueError("must be 4 hex digits")
    return lowered


def _serial(text: str) -> str:
    if len(text) > 64 or not text.isprintable():
        raise ValueError("must be at most 64 printable characters")
    return text


def _abs_path(text: str) -> str:
    if not _is_absolute(text):
        raise ValueError("must be an absolute path")
    return text


def _flag(text: str) -> bool:
    if text not in ("0", "1"):
        raise ValueError("must be 0 or 1")
    return text == "1"


def _int_range(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        if not _INT_RE.match(text):
            raise ValueError(f"must be a whole number from {low} to {high}")
        value = int(text)
        if not low <= value <= high:
            raise ValueError(f"must be from {low} to {high}")
        return value

    return parse


_PARSERS: dict[str, Callable[[str], Any]] = {
    "decoder_container": _container,
    "feeder_containers": _container_list,
    "stats_url": _url,
    "usb_vid": _hex4,
    "usb_pid": _hex4,
    "usb_serial": _serial,
    "tick_s": _int_range(1, 30),
    "liveness_window_s": _int_range(25, 600),
    "settle_s": _int_range(0, 120),
    "decoder_grace_s": _int_range(0, 600),
    "startup_grace_s": _int_range(0, 3600),
    "restart_verify_s": _int_range(10, 600),
    "backoff_initial_s": _int_range(1, 3600),
    "backoff_max_s": _int_range(1, 86400),
    "backoff_reset_live_s": _int_range(60, 86400),
    "budget_per_hour": _int_range(1, 60),
    "restart_on_reappearance": _flag,
    "dry_run": _flag,
    "state_dir": _abs_path,
    "data_dir": _abs_path,
    "sysfs_root": _abs_path,
    "docker": _abs_path,
    "http_timeout_s": _int_range(1, 30),
    "docker_timeout_s": _int_range(5, 80),
}

# Variables where an empty value is meaningful (not "invalid").
_EMPTY_ALLOWED = frozenset({"usb_serial", "feeder_containers"})

KNOWN_VARIABLES = tuple(PREFIX + name.upper() for name in _PARSERS)


def load_config(env: Mapping[str, str], *, dry_run_override: bool = False) -> Config:
    """Build the effective :class:`Config` from ``env``; raise :class:`ConfigError`."""
    problems: list[str] = []
    known = set(KNOWN_VARIABLES)
    for key in sorted(env):
        if key.startswith(PREFIX) and key not in known:
            problems.append(f"{key}: unknown variable")

    values: dict[str, Any] = {}
    for name, parse in _PARSERS.items():
        key = PREFIX + name.upper()
        if key not in env:
            continue
        raw = env[key]
        if raw == "" and name not in _EMPTY_ALLOWED:
            problems.append(f"{key}: empty value (unset it to use the default)")
            continue
        try:
            values[name] = parse(raw)
        except ValueError as exc:
            problems.append(f"{key}: {exc}")

    if not problems:
        initial = values.get("backoff_initial_s", Config.backoff_initial_s)
        maximum = values.get("backoff_max_s", Config.backoff_max_s)
        if maximum < initial:
            problems.append(
                f"{PREFIX}BACKOFF_MAX_S: must be >= {PREFIX}BACKOFF_INITIAL_S ({initial})"
            )
        tick = values.get("tick_s", Config.tick_s)
        window = values.get("liveness_window_s", Config.liveness_window_s)
        if tick * 2 > window:
            # A tick longer than half the window misses documents (the measured
            # stats.json cadence becomes a multiple of the tick) and leaves too few
            # observations per window to tell a live decoder from a dead one.
            problems.append(
                f"{PREFIX}TICK_S: must be <= half of {PREFIX}LIVENESS_WINDOW_S ({window})"
            )
    if problems:
        raise ConfigError(problems)
    if dry_run_override:
        values["dry_run"] = True
    return Config(**values)
