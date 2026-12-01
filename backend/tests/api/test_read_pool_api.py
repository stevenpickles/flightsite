"""``503 read_pool_exhausted`` on ``/api/v1`` (slice 123, ADR-0020 as amended).

The exhaustion is real: the test checks out every read connection itself and
holds them, so an API request finds the pool empty whatever the machine. The
request's checkout bound is shortened so the test does not wait the
production 5 s. The test's own sessions are not inside an ``/api/v1`` request,
so they take the pool's long wait, exactly as a background reader does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.types import Receive, Scope, Send

from flightsite.api import context as context_module
from flightsite.api import read_pool as read_pool_module
from flightsite.api.read_pool import ApiReadCheckoutMiddleware
from flightsite.counters import READ_POOL_EXHAUSTIONS, counters
from flightsite.db import engine as engine_module
from flightsite.db.engine import READ_POOL_SIZE, ReadPoolExhausted, bounded_read_checkout
from flightsite.diagnostics import STATUS_DEGRADED, STATUS_OK
from flightsite.diagnostics import service as diagnostics_service

from ..analytics.test_api import Harness, build_harness, seed

TEST_BOUND_S = 0.1

#: Reads of several shapes: a detail, a budgeted list, an analytics card, and
#: the receiver block, whose only read is T0 behind a broad ``except`` that
#: must let a busy pool through (it would otherwise answer 200, T0 unknown).
READS = [
    "/api/v1/aircraft/a00001",
    "/api/v1/sightings?preset=t0",
    "/api/v1/analytics/summary?preset=t0",
    "/api/v1/receiver",
]


class RecordingLogger:
    """Stands in for the module logger (see ``test_query_budget_api``)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def warning(self, event: str, **fields: Any) -> None:
        self.events.append(("warning", event, fields))


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    monkeypatch.setattr(read_pool_module, "API_READ_CHECKOUT_TIMEOUT_S", TEST_BOUND_S)
    async for value in build_harness(monkeypatch):
        await seed(value)
        yield value


@pytest.fixture
async def rest(harness: Harness) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=harness.app), base_url="http://testserver"
    ) as client:
        yield client


async def _hold_every_read_connection(harness: Harness, stack: AsyncExitStack) -> None:
    for _ in range(READ_POOL_SIZE):
        session = await stack.enter_async_context(harness.database.read_session())
        await session.connection()


@pytest.mark.parametrize("path", READS)
async def test_a_request_that_finds_the_pool_exhausted_answers_503_in_the_envelope(
    harness: Harness, rest: AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    log = RecordingLogger()
    monkeypatch.setattr(read_pool_module, "logger", log)
    counters.reset()

    async with AsyncExitStack() as stack:
        await _hold_every_read_connection(harness, stack)
        response = await rest.get(path)

    assert response.status_code == 503
    assert response.headers["retry-after"] == str(read_pool_module.RETRY_AFTER_S)
    assert response.json() == {
        "error": {
            "code": "read_pool_exhausted",
            "message": read_pool_module.READ_POOL_EXHAUSTED_MESSAGE,
            "detail": None,
        }
    }
    assert counters.snapshot()[READ_POOL_EXHAUSTIONS] == 1
    [(level, event, fields)] = log.events
    assert (level, event) == ("warning", "read_pool_exhausted")
    assert fields["method"] == "GET"
    # The path only: the query string can carry user input (`q`).
    assert fields["path"] == path.split("?")[0]
    assert fields["timeout_s"] == TEST_BOUND_S


async def test_a_busy_pool_is_not_reported_as_an_unreadable_t0(
    harness: Harness, rest: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = RecordingLogger()
    monkeypatch.setattr(context_module, "logger", log)
    counters.reset()

    async with AsyncExitStack() as stack:
        await _hold_every_read_connection(harness, stack)
        response = await rest.get("/api/v1/receiver")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "read_pool_exhausted"
    assert counters.snapshot()[READ_POOL_EXHAUSTIONS] == 1
    assert [event for _, event, _ in log.events if event == "t0_unavailable"] == []


async def test_the_same_request_succeeds_once_a_connection_is_free(
    harness: Harness, rest: AsyncClient
) -> None:
    async with AsyncExitStack() as stack:
        await _hold_every_read_connection(harness, stack)
        assert (await rest.get(READS[0])).status_code == 503

    assert (await rest.get(READS[0])).status_code == 200


async def test_an_unexhausted_pool_counts_nothing(rest: AsyncClient) -> None:
    counters.reset()
    for path in READS:
        assert (await rest.get(path)).status_code == 200
    assert counters.snapshot()[READ_POOL_EXHAUSTIONS] == 0


async def test_the_counter_is_published_by_health_and_diagnostics(rest: AsyncClient) -> None:
    health = (await rest.get("/api/v1/health")).json()
    diagnostics = (await rest.get("/api/v1/diagnostics")).json()

    assert READ_POOL_EXHAUSTIONS in health["counters"]
    assert READ_POOL_EXHAUSTIONS in diagnostics["counters"]


#: #417: the response model serialises an uncounted table as null, never omits it.
ALL_NULL_ROW_COUNTS = dict.fromkeys(
    (
        "aircraft",
        "sightings",
        "sighting_tracks",
        "activity_events",
        "alert_matches",
        "aircraft_metadata",
        "airports",
        "receiver_metrics_raw",
    )
)


async def test_diagnostics_shows_a_busy_pool_as_busy_and_counts_it(
    harness: Harness, rest: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#377: busy is not unreachable. The page still answers, says busy, counts it."""
    log = RecordingLogger()
    monkeypatch.setattr(diagnostics_service, "logger", log)
    monkeypatch.setattr(read_pool_module, "logger", log)
    counters.reset()

    async with AsyncExitStack() as stack:
        await _hold_every_read_connection(harness, stack)
        response = await rest.get("/api/v1/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["database"]["busy"] is True
    assert payload["database"]["reachable"] is True
    assert payload["database"]["status"] == STATUS_DEGRADED
    assert payload["status"] != "down"
    # #417: the wire shape keeps every row-count key, null for "not counted".
    assert payload["database"]["row_counts"] == ALL_NULL_ROW_COUNTS
    # Counted once, and already visible in the same payload.
    assert counters.snapshot()[READ_POOL_EXHAUSTIONS] == 1
    assert payload["counters"][READ_POOL_EXHAUSTIONS] == 1
    [(level, event, fields)] = log.events
    assert (level, event) == ("warning", "read_pool_exhausted")
    assert fields["path"] == "/api/v1/diagnostics"
    assert fields["timeout_s"] == TEST_BOUND_S


async def test_diagnostics_on_a_free_pool_is_not_busy(rest: AsyncClient) -> None:
    counters.reset()
    payload = (await rest.get("/api/v1/diagnostics")).json()

    assert payload["database"]["busy"] is False
    assert payload["database"]["reachable"] is True
    assert payload["database"]["status"] == STATUS_OK
    assert counters.snapshot()[READ_POOL_EXHAUSTIONS] == 0


async def test_diagnostics_still_shows_an_unreachable_database_as_unreachable(
    rest: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_: Any) -> Any:
        raise OSError("disk I/O error")

    monkeypatch.setattr(diagnostics_service, "gather_stats", broken)
    counters.reset()
    payload = (await rest.get("/api/v1/diagnostics")).json()

    assert payload["database"]["reachable"] is False
    assert payload["database"]["busy"] is False
    assert payload["database"]["row_counts"] == ALL_NULL_ROW_COUNTS
    assert payload["status"] == "down"
    assert counters.snapshot()[READ_POOL_EXHAUSTIONS] == 0


async def test_current_revision_honours_the_bound_and_waits_outside_it(
    harness: Harness,
) -> None:
    """#377: no longer an unbounded read inside ``/api/v1``; startup is unchanged."""
    async with AsyncExitStack() as stack:
        await _hold_every_read_connection(harness, stack)
        with bounded_read_checkout(TEST_BOUND_S), pytest.raises(ReadPoolExhausted):
            await harness.database.current_revision()

    # Outside the bound (startup's path) it reads as before.
    assert await harness.database.current_revision() is not None


async def test_every_v1_operation_declares_the_503(rest: AsyncClient) -> None:
    schema = (await rest.get("/api/v1/openapi.json")).json()
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            assert "read_pool_exhausted" in str(operation["responses"].get("503")), (
                method,
                path,
            )


async def _bound_seen_by(scope: Scope) -> float | None:
    seen: list[float | None] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(engine_module._checkout_timeout_s.get())

    async def receive() -> dict[str, Any]:  # pragma: no cover - never called
        return {}

    async def send(message: Any) -> None:  # pragma: no cover - never called
        return None

    await ApiReadCheckoutMiddleware(app)(scope, receive, send)
    [bound] = seen
    return bound


@pytest.mark.parametrize(
    ("scope_type", "path", "bounded"),
    [
        ("http", "/api/v1/aircraft", True),
        ("http", "/api/v1/health", True),
        ("http", "/api/internal/config", False),
        ("http", "/api/v1x", False),
        ("http", "/", False),
        ("websocket", "/api/v1/ws/live", False),
    ],
)
async def test_only_v1_http_requests_are_bounded(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, path: str, bounded: bool
) -> None:
    monkeypatch.setattr(read_pool_module, "API_READ_CHECKOUT_TIMEOUT_S", TEST_BOUND_S)
    bound = await _bound_seen_by({"type": scope_type, "path": path})
    assert bound == (TEST_BOUND_S if bounded else None)
    # And the bound does not outlive the request.
    assert engine_module._checkout_timeout_s.get() is None
