"""OpenSky Network — the ``opensky_logs`` kind. The only module that speaks it.

The OpenSky feeder publishes nothing over HTTP. Every ten minutes it logs a
statistics block, and that block is all there is:

.. code-block:: text

    Statistics
     - currently online
     - 86190 [99.76%] seconds online (overall)
     - 2 disconnections (overall)
     - 51234567 bytes sent (1.23 kB/s)

================================ =========================================
Line                             Used as
================================ =========================================
``currently online|offline``     the state
``N [P%] seconds online``        ``detail.seconds_online`` / ``availability_pct``
``N disconnections``             ``detail.disconnections``
``N bytes sent (R unit/s)``      ``detail.bytes_sent`` / ``bytes_out_rate_per_s``
================================ =========================================

The feeder stamps its lines in the container's *local* zone, so they are not
used: the logs are read with Docker's own UTC ``timestamps=1`` prefix
(:mod:`flightsite.feeders.docker`) and the block's age is measured on that.
A newest block older than :data:`STALE_AFTER_MS` — two and a half intervals —
reads ``unknown``: FlightSite has lost sight of the feed, which is not evidence
that the feed stopped. Only the socket makes this observable at all; without
it the feeder is ``unknown`` / ``none``.

"Currently online" is the feeder's link to OpenSky, not evidence that data
flows over it: through the whole 18 h decoder outage of 2026-11-27 the block
kept saying online (issue #290). So the probe also compares the cumulative
``bytes sent`` of the newest block with the previous, *different* block it
read: a count that stood still across a block interval while online is
``not_sending = no_data_sent`` (an overlay on ``up``, see
:mod:`flightsite.feeders.service`). A count that went down — the feeder
restarted — a first block, and two blocks less than
:data:`MIN_IDLE_GAP_MS` apart prove nothing either way.

This is a **best-effort** heuristic (ADR-0017, 2026-11-28 amendment): that
``bytes sent`` is cumulative, and that the feeder sends no keepalive bytes
while it has nothing to forward, are read from the format, not verified
against a log captured during a real outage.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from flightsite.feeders.docker import DockerClient, LogLine
from flightsite.feeders.model import (
    DetailValue,
    FeederState,
    MetricValue,
    NotSendingReason,
    Observability,
    ProbeResult,
)

#: The feeder logs a block every ten minutes; this is two and a half of them.
STALE_AFTER_MS: Final = 25 * 60 * 1000

#: How far back each read looks. Covers the stale window with room to spare.
LOOKBACK_S: Final = 30 * 60

#: Log lines asked for per read (the feeder is quiet between blocks).
LOG_TAIL: Final = 400

#: Two blocks closer than this (a feeder restart re-logging, a clock step)
#: are too close to call a standing-still count "nothing sent".
MIN_IDLE_GAP_MS: Final = 5 * 60 * 1000

_HEADER: Final = re.compile(r"\bStatistics\b")
_ONLINE: Final = re.compile(r"\bcurrently\s+(online|offline)\b", re.IGNORECASE)
_SECONDS: Final = re.compile(r"(\d+)\s*\[\s*([\d.]+)\s*%\s*\]\s*seconds online", re.IGNORECASE)
_DISCONNECTS: Final = re.compile(r"(\d+)\s+disconnections?", re.IGNORECASE)
_BYTES: Final = re.compile(
    r"(\d+)\s+bytes sent(?:\s*\(\s*([\d.]+)\s*([kKMG]?i?B|bytes)/s\s*\))?", re.IGNORECASE
)
_UNIT_BYTES: Final = {"b": 1.0, "bytes": 1.0, "kb": 1e3, "kib": 1024.0, "mb": 1e6, "mib": 1048576.0}


@dataclass(frozen=True, slots=True)
class StatisticsBlock:
    """One parsed statistics block."""

    logged_ms: int | None
    online: bool | None = None
    seconds_online: int | None = None
    availability_pct: float | None = None
    disconnections: int | None = None
    bytes_sent: int | None = None
    bytes_per_s: float | None = None


def _rate(value: str | None, unit: str | None) -> float | None:
    if value is None or unit is None:
        return None
    scale = _UNIT_BYTES.get(unit.lower())
    return None if scale is None else float(value) * scale


def last_statistics_block(lines: Sequence[LogLine]) -> StatisticsBlock | None:
    """The newest complete-enough statistics block in ``lines``, or ``None``."""
    start = None
    for index in range(len(lines) - 1, -1, -1):
        if _HEADER.search(lines[index].text):
            start = index
            break
    if start is None:
        return None

    fields: dict[str, object] = {}
    for line in lines[start + 1 :]:
        text = line.text
        if _HEADER.search(text):
            break
        if (online := _ONLINE.search(text)) is not None:
            fields["online"] = online.group(1).lower() == "online"
        elif (seconds := _SECONDS.search(text)) is not None:
            fields["seconds_online"] = int(seconds.group(1))
            fields["availability_pct"] = float(seconds.group(2))
        elif (disconnects := _DISCONNECTS.search(text)) is not None:
            fields["disconnections"] = int(disconnects.group(1))
        elif (sent := _BYTES.search(text)) is not None:
            fields["bytes_sent"] = int(sent.group(1))
            fields["bytes_per_s"] = _rate(sent.group(2), sent.group(3))

    def value[T](key: str, kind: type[T]) -> T | None:
        found = fields.get(key)
        return found if isinstance(found, kind) else None

    return StatisticsBlock(
        logged_ms=lines[start].ts_ms,
        online=value("online", bool),
        seconds_online=value("seconds_online", int),
        availability_pct=value("availability_pct", float),
        disconnections=value("disconnections", int),
        bytes_sent=value("bytes_sent", int),
        bytes_per_s=value("bytes_per_s", float),
    )


def bytes_stood_still(block: StatisticsBlock, previous: StatisticsBlock | None) -> bool:
    """Whether ``block`` reports no bytes sent since ``previous``, a different block."""
    if previous is None or block.bytes_sent is None or previous.bytes_sent is None:
        return False
    if block.logged_ms is None or previous.logged_ms is None:
        return False
    if block.logged_ms - previous.logged_ms < MIN_IDLE_GAP_MS:
        return False
    return block.bytes_sent == previous.bytes_sent


def block_result(
    block: StatisticsBlock | None,
    *,
    now_ms: int,
    previous: StatisticsBlock | None = None,
) -> ProbeResult:
    """Judge one statistics block (or its absence) at ``now_ms``.

    ``previous`` is the last different block the probe read, for the
    bytes-sent comparison described in the module docstring.
    """
    if block is None:
        return ProbeResult(
            state=FeederState.UNKNOWN,
            observability=Observability.DOCKER,
            message="No statistics logged in the last 30 minutes",
        )
    detail: dict[str, DetailValue] = {
        "seconds_online": block.seconds_online,
        "availability_pct": block.availability_pct,
        "disconnections": block.disconnections,
        "bytes_sent": block.bytes_sent,
        "statistics_at_ms": block.logged_ms,
    }
    metrics: dict[str, MetricValue] = {
        "bytes_out_rate_per_s": block.bytes_per_s,
        "availability_pct": block.availability_pct,
        "disconnections": block.disconnections,
    }
    if block.logged_ms is not None and now_ms - block.logged_ms > STALE_AFTER_MS:
        return ProbeResult(
            state=FeederState.UNKNOWN,
            observability=Observability.DOCKER,
            message="No statistics logged in the last 25 minutes",
            detail=detail,
            metrics=metrics,
        )
    if block.online is None:
        state, message = FeederState.UNKNOWN, "Statistics block did not say online or offline"
    elif block.online:
        state, message = FeederState.UP, None
    else:
        state, message = FeederState.DOWN, "OpenSky feeder reports offline"
    idle = bool(block.online) and bytes_stood_still(block, previous)
    return ProbeResult(
        state=state,
        observability=Observability.DOCKER,
        message=message,
        last_data_sent_ms=block.logged_ms if block.online and not idle else None,
        detail=detail,
        metrics=metrics,
        not_sending=NotSendingReason.NO_DATA_SENT if idle else None,
    )


class OpenSkyLogsProbe:
    """Reads the OpenSky feeder's statistics block from its container logs."""

    __slots__ = ("_container", "_current", "_docker", "_name", "_previous")

    kind = "opensky_logs"

    def __init__(self, name: str, *, container: str | None, docker: DockerClient | None) -> None:
        self._name = name
        self._container = container or "opensky"
        self._docker = docker
        #: The newest block read, and the different one read before it.
        self._current: StatisticsBlock | None = None
        self._previous: StatisticsBlock | None = None

    @property
    def name(self) -> str:
        return self._name

    async def probe(self, now_ms: int) -> ProbeResult:
        """One read of the recent logs. Never raises."""
        if self._docker is None:
            return ProbeResult(
                state=FeederState.UNKNOWN,
                observability=Observability.NONE,
                message="Docker socket not configured",
            )
        lines = await self._docker.logs(
            self._container, since_s=now_ms // 1000 - LOOKBACK_S, tail=LOG_TAIL
        )
        if lines is None:
            return ProbeResult(
                state=FeederState.UNKNOWN,
                observability=Observability.NONE,
                message="Could not read the container's logs",
                failed=True,
            )
        block = last_statistics_block(lines)
        if block is not None and (
            self._current is None or block.logged_ms != self._current.logged_ms
        ):
            self._previous, self._current = self._current, block
        return block_result(block, now_ms=now_ms, previous=self._previous)


__all__ = [
    "LOG_TAIL",
    "LOOKBACK_S",
    "MIN_IDLE_GAP_MS",
    "STALE_AFTER_MS",
    "OpenSkyLogsProbe",
    "StatisticsBlock",
    "block_result",
    "bytes_stood_still",
    "last_statistics_block",
]
