"""The read-statement budget on :meth:`Database.read_session` (slice 122, ADR-0020).

Nothing here asserts how *fast* an abort is: a loaded runner may take longer
to notice the deadline, and that is fine. The tests assert only that the
abort happened, that it surfaced as :exc:`QueryBudgetExceeded`, and what the
pooled connection looks like afterwards. Every slow statement is a *bounded*
recursive CTE, so a broken mechanism fails the test (the statement finishes
and nothing was raised) instead of hanging it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from flightsite.db import Database, QueryBudgetExceeded
from flightsite.db import engine as engine_module

#: Enough rows that the statement runs for seconds unbudgeted on any machine
#: this suite runs on, and still finishes if the budget is broken.
SLOW_ROWS = 20_000_000

#: Long enough to need many progress-handler calls (100,000 opcodes apart)
#: and to outlast :data:`TINY_BUDGET_S`, short enough to keep the test quick.
MEDIUM_ROWS = 2_000_000

TINY_BUDGET_S = 0.05


def _count_to(rows: int) -> str:
    return (
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n "
        f"WHERE x < {rows}) SELECT count(*) FROM n"
    )


@pytest.fixture
async def single_reader(db_path: Path) -> AsyncIterator[Database]:
    """A database whose read pool holds exactly one connection.

    Every read session therefore reuses the connection the previous one
    returned, which is what makes "the pooled connection still works" a
    statement about the *same* connection.
    """
    instance = Database(db_path, read_pool_size=1)
    try:
        yield instance
    finally:
        await instance.dispose()


async def test_a_statement_past_its_budget_is_interrupted(database: Database) -> None:
    with pytest.raises(QueryBudgetExceeded) as raised:
        async with database.read_session(budget_s=TINY_BUDGET_S) as session:
            await session.scalar(text(_count_to(SLOW_ROWS)))

    assert raised.value.budget_s == TINY_BUDGET_S
    assert raised.value.elapsed_s >= TINY_BUDGET_S
    # The statement text must not ride along on the exception chain.
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


async def test_the_pooled_connection_is_usable_unbudgeted_after_an_abort(
    single_reader: Database,
) -> None:
    with pytest.raises(QueryBudgetExceeded):
        async with single_reader.read_session(budget_s=TINY_BUDGET_S) as session:
            await session.scalar(text(_count_to(SLOW_ROWS)))

    # The same (only) pooled connection, now unbudgeted, running a statement
    # that takes longer than the budget that interrupted the last one.
    started = time.monotonic()
    async with single_reader.read_session() as session:
        count = await session.scalar(text(_count_to(MEDIUM_ROWS)))
    elapsed = time.monotonic() - started

    assert count == MEDIUM_ROWS
    assert elapsed > TINY_BUDGET_S

    # And a fresh budget on it is a fresh deadline, not the expired one.
    async with single_reader.read_session(budget_s=60.0) as session:
        assert await session.scalar(text(_count_to(MEDIUM_ROWS))) == MEDIUM_ROWS


async def test_the_deadline_spans_every_statement_of_the_session(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One deadline per session: a second statement gets no fresh allowance.

    Driven by a hand-set clock rather than by waiting: the first statement
    runs while the clock reads zero, then the clock moves past the deadline,
    and the second statement is interrupted at its first progress callback.
    """
    now = [0.0]

    class _Clock:
        @staticmethod
        def monotonic() -> float:
            return now[0]

    monkeypatch.setattr(engine_module, "time", _Clock)

    with pytest.raises(QueryBudgetExceeded) as raised:
        async with database.read_session(budget_s=10.0) as session:
            assert await session.scalar(text(_count_to(MEDIUM_ROWS))) == MEDIUM_ROWS
            now[0] = 11.0
            await session.scalar(text(_count_to(MEDIUM_ROWS)))

    assert raised.value.elapsed_s == 11.0


async def test_another_database_error_propagates_unchanged(database: Database) -> None:
    with pytest.raises(OperationalError) as raised:
        async with database.read_session(budget_s=60.0) as session:
            await session.execute(text("SELECT * FROM no_such_table"))

    assert not isinstance(raised.value, QueryBudgetExceeded)
    assert "no such table" in str(raised.value.orig)


async def test_an_unbudgeted_session_is_never_interrupted(single_reader: Database) -> None:
    """The default stays unbudgeted, even on a connection a budget once armed."""
    async with single_reader.read_session(budget_s=60.0) as session:
        await session.scalar(text("SELECT 1"))

    async with single_reader.read_session() as session:
        assert await session.scalar(text(_count_to(MEDIUM_ROWS))) == MEDIUM_ROWS


async def test_a_handler_left_behind_is_inert(
    single_reader: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If clearing the handler fails, the one left on the connection never fires.

    The deadline is neutralised before the best-effort clear, so a connection
    that goes back to the pool still carrying the closure runs the next
    unbudgeted session to completion.
    """
    async with single_reader.read_session() as session:
        driver = (await (await session.connection()).get_raw_connection()).driver_connection
    assert driver is not None
    real = driver.set_progress_handler

    async def clear_fails(handler: object, n: int) -> None:
        if handler is None:
            raise RuntimeError("clear failed")
        await real(handler, n)

    monkeypatch.setattr(driver, "set_progress_handler", clear_fails)
    async with single_reader.read_session(budget_s=TINY_BUDGET_S) as session:
        await session.scalar(text("SELECT 1"))
    monkeypatch.undo()

    # The expired-deadline closure is still installed; it must not interrupt.
    started = time.monotonic()
    async with single_reader.read_session() as session:
        assert await session.scalar(text(_count_to(MEDIUM_ROWS))) == MEDIUM_ROWS
    assert time.monotonic() - started > TINY_BUDGET_S


async def test_a_cancellation_while_arming_leaves_the_handler_inert(
    single_reader: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled on the arming await, after aiosqlite installed the handler.

    The deadline must still be neutralised, or the pooled connection would
    later interrupt unbudgeted statements with a raw ``SQLITE_INTERRUPT``.
    """
    async with single_reader.read_session() as session:
        driver = (await (await session.connection()).get_raw_connection()).driver_connection
    assert driver is not None
    real = driver.set_progress_handler

    async def arm_then_cancel(handler: object, n: int) -> None:
        await real(handler, n)
        if handler is not None:
            raise asyncio.CancelledError

    monkeypatch.setattr(driver, "set_progress_handler", arm_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        async with single_reader.read_session(budget_s=TINY_BUDGET_S) as session:
            await session.scalar(text("SELECT 1"))
    monkeypatch.undo()

    # Well past the tiny budget, on the same (only) connection, unbudgeted.
    async with single_reader.read_session() as session:
        assert await session.scalar(text(_count_to(MEDIUM_ROWS))) == MEDIUM_ROWS
