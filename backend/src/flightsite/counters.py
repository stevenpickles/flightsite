"""Internal counters registry.

A small, dependency-free registry of named integer counters that any subsystem
can increment. It is safe to call from both synchronous and asynchronous
(asyncio) code because a plain ``threading.Lock`` protects a short, non-blocking
critical section — there is never an ``await`` while the lock is held, so it
cannot deadlock or stall the event loop.

Counter names are predeclared: later slices (ingestion, persistence,
enrichment, WebSocket broadcaster) increment these as they land. This slice
only exposes the registry and its zeroed snapshot via the health payload.
"""

from __future__ import annotations

import threading
from typing import Final

#: Live domain events shed because an event-stream subscriber fell behind
#: (``flightsite.live.events``). Shedding is the documented backpressure
#: response — a slow consumer must never stall ingestion — so it has to be
#: visible rather than silent.
LIVE_EVENTS_DROPPED: Final = "live_events_dropped"

#: WebSocket clients the server had to abandon: a slow consumer whose outbound
#: queue overflowed, or one that ignored two consecutive pings
#: (``docs/API.md`` §4.5). A clean disconnect — the client closing, or the
#: process shutting down — is not counted here, so a rising value always means
#: distribution shed a client rather than stalling for it.
WS_DISCONNECTS: Final = "ws_disconnects"

#: Feeder status polls that failed outright — a refused connection, a timeout,
#: an unparseable document (slice 077, ``flightsite.feeders``). A failed poll
#: is not yet a ``down`` feeder (that takes the two-poll debounce), so this is
#: the early signal the Health page can show before any state changes.
FEEDER_POLL_FAILURES: Final = "feeder_poll_failures"

#: List requests SQLite interrupted at their read-statement budget and answered
#: with ``503 query_budget_exceeded`` (slice 122, ADR-0020). A count only: what
#: was slow (endpoint, sort key, elapsed time) is in the warning log line, and
#: the statement and its parameters are recorded nowhere.
QUERY_BUDGET_ABORTS: Final = "query_budget_aborts"

#: ``/api/v1`` requests that found every read connection busy for their whole
#: checkout bound and were answered with ``503 read_pool_exhausted`` (slice
#: 123, ADR-0020 as amended). A rising value means the read pool is saturated;
#: the warning log line names the method, path and wait.
READ_POOL_EXHAUSTIONS: Final = "read_pool_exhaustions"

KNOWN_COUNTERS: Final[tuple[str, ...]] = (
    "ingestion_failures",
    "db_errors",
    "enrichment_failures",
    WS_DISCONNECTS,
    LIVE_EVENTS_DROPPED,
    FEEDER_POLL_FAILURES,
    QUERY_BUDGET_ABORTS,
    READ_POOL_EXHAUSTIONS,
)


class CounterRegistry:
    """Thread-safe / asyncio-safe registry of named integer counters."""

    def __init__(self, names: tuple[str, ...] = KNOWN_COUNTERS) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, int] = dict.fromkeys(names, 0)

    def increment(self, name: str, amount: int = 1) -> None:
        """Increment a predeclared counter by ``amount`` (default 1).

        Raises ``KeyError`` if ``name`` was not predeclared, to catch typos
        early rather than silently creating unbounded counter names.
        """
        with self._lock:
            if name not in self._counters:
                raise KeyError(f"Unknown counter: {name!r}")
            self._counters[name] += amount

    def snapshot(self) -> dict[str, int]:
        """Return an independent copy of the current counter values."""
        with self._lock:
            return dict(self._counters)

    def reset(self) -> None:
        """Zero every predeclared counter, keeping the declared names.

        The module-level :data:`counters` registry is process-global, so the
        test suite resets it between tests to keep one test's failures out of
        another's assertions.
        """
        with self._lock:
            self._counters = dict.fromkeys(self._counters, 0)


counters = CounterRegistry()
