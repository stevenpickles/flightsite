"""``503 query_budget_exceeded`` on the four budgeted list endpoints (ADR-0020).

The abort is real, not mocked: the budget is forced to zero and the progress
handler to fire on every SQLite instruction, so the endpoint's first budgeted
statement is interrupted at once, whatever the data or the machine. That
exercises the whole path (arm, interrupt, error-code match, the domain
exception, the envelope) with no timing in the test.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from flightsite.api import v1 as v1_module
from flightsite.api.context import LiveApiContext
from flightsite.api.sightings import SightingsRepository
from flightsite.counters import QUERY_BUDGET_ABORTS, counters
from flightsite.db import engine as engine_module

from ..analytics.test_api import Harness, build_harness, seed

#: The four endpoints ADR-0020 budgets, each with a slow-shaped request.
BUDGETED = [
    ("/api/v1/sightings", {"preset": "t0", "sort": "tail", "order": "asc"}, "tail"),
    ("/api/v1/aircraft", {"sort": "operator", "order": "desc"}, "operator"),
    ("/api/v1/analytics/aircraft", {"preset": "t0", "sort": "type"}, "type"),
    ("/api/v1/analytics/types", {"preset": "t0", "sort": "type"}, "type"),
]

#: Reads that share the same tables and the same read pool but are not
#: budgeted, so a forced abort must leave them untouched.
UNBUDGETED = [
    "/api/v1/aircraft/a00001",
    "/api/v1/aircraft/a00001/sightings",
    "/api/v1/analytics/counts?preset=t0",
    "/api/v1/analytics/summary?preset=t0",
    "/api/v1/activity",
    "/api/v1/alerts/matches",
]


class RecordingLogger:
    """Stands in for the module logger, which may be a cached bound logger
    that ``structlog.testing.capture_logs`` cannot intercept."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def warning(self, event: str, **fields: Any) -> None:
        self.events.append(("warning", event, fields))


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    async for value in build_harness(monkeypatch):
        await seed(value)
        yield value


@pytest.fixture
async def rest(harness: Harness) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=harness.app), base_url="http://testserver"
    ) as client:
        yield client


@pytest.fixture
def budget_already_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every budgeted session is interrupted at its first instruction."""
    monkeypatch.setattr(LiveApiContext, "query_budget_s", property(lambda _self: 0.0))
    monkeypatch.setattr(engine_module, "PROGRESS_HANDLER_OPCODES", 1)


@pytest.mark.usefixtures("budget_already_spent")
@pytest.mark.parametrize(("path", "params", "sort"), BUDGETED)
async def test_a_list_past_its_budget_answers_503_in_the_error_envelope(
    rest: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    params: dict[str, str],
    sort: str,
) -> None:
    counters.reset()
    log = RecordingLogger()
    monkeypatch.setattr(v1_module, "logger", log)

    response = await rest.get(path, params=params)

    assert response.status_code == 503
    assert "retry-after" not in response.headers
    body = response.json()
    assert body == {
        "error": {
            "code": "query_budget_exceeded",
            "message": body["error"]["message"],
            "detail": None,
        }
    }
    assert body["error"]["message"]
    # No SQL leaks into the human text.
    assert "select" not in body["error"]["message"].lower()

    assert counters.snapshot()[QUERY_BUDGET_ABORTS] == 1
    assert len(log.events) == 1
    level, event, warning = log.events[0]
    assert (level, event) == ("warning", "query_budget_exceeded")
    assert warning["endpoint"] == path.removeprefix("/api/v1")
    assert warning["sort"] == sort
    assert warning["elapsed_s"] >= 0.0
    # Endpoint, sort, timings: nothing that could carry SQL or a parameter.
    assert set(warning) == {"endpoint", "sort", "elapsed_s", "budget_s"}


@pytest.mark.usefixtures("budget_already_spent")
@pytest.mark.parametrize("path", UNBUDGETED)
async def test_unbudgeted_reads_are_untouched_by_the_budget(rest: AsyncClient, path: str) -> None:
    response = await rest.get(path)

    assert response.status_code == 200, response.text


@pytest.mark.usefixtures("budget_already_spent")
async def test_the_pool_still_serves_reads_after_an_abort(rest: AsyncClient) -> None:
    aborted = await rest.get("/api/v1/sightings", params={"preset": "t0", "sort": "tail"})
    assert aborted.status_code == 503

    # Every read connection that served a budgeted request is back in the
    # pool and answering; the harness's pool is five connections, so cycle
    # through more requests than that.
    for _ in range(8):
        response = await rest.get("/api/v1/aircraft/a00001/sightings")
        assert response.status_code == 200


async def test_lists_within_budget_answer_normally(rest: AsyncClient) -> None:
    for path, params, _sort in BUDGETED:
        response = await rest.get(path, params=params)
        assert response.status_code == 200, (path, response.text)


async def test_another_database_error_is_not_mapped_to_503(
    rest: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an interrupt at the deadline is a budget abort; a real fault is not."""
    counters.reset()

    async def disk_fault(self: SightingsRepository, **_: Any) -> Any:
        raise OperationalError("SELECT 1", {}, sqlite3.OperationalError("disk I/O error"))

    monkeypatch.setattr(SightingsRepository, "list_sightings", disk_fault)

    with pytest.raises(OperationalError):
        await rest.get("/api/v1/sightings", params={"preset": "t0"})
    assert counters.snapshot()[QUERY_BUDGET_ABORTS] == 0


async def test_the_budget_is_read_from_the_running_settings_on_each_request(
    rest: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PUT /config`` changes the budget for the next request, no restart."""
    seen: list[float | None] = []
    real = SightingsRepository.list_sightings

    async def spy(self: SightingsRepository, **kwargs: Any) -> Any:
        seen.append(kwargs.get("budget_s"))
        return await real(self, **kwargs)

    monkeypatch.setattr(SightingsRepository, "list_sightings", spy)

    await rest.get("/api/v1/sightings")
    updated = await rest.put("/api/internal/config", json={"history": {"query_budget_s": 42.5}})
    assert updated.status_code == 200, updated.text
    await rest.get("/api/v1/sightings")
    # The per-aircraft log shares the repository but runs unbudgeted.
    await rest.get("/api/v1/aircraft/a00001/sightings")

    assert seen == [10.0, 42.5, None]


async def test_openapi_declares_the_503_on_exactly_the_budgeted_routes(
    rest: AsyncClient,
) -> None:
    spec = (await rest.get("/api/v1/openapi.json")).json()

    declared = {
        path
        for path, operations in spec["paths"].items()
        for operation in operations.values()
        if "503" in operation.get("responses", {})
        and "query_budget_exceeded" in str(operation["responses"]["503"])
    }

    assert declared == {path for path, _params, _sort in BUDGETED}
