"""The read-pool checkout bound on :meth:`Database.read_session` (slice 123).

Each test holds every read connection of a one-connection pool, so "the pool
is exhausted" is a fact of the test, not a timing accident. Nothing asserts
how quickly a bound fires, only that it fired (or did not) and what the pool
looks like afterwards.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from sqlalchemy import text

from flightsite.db import Database, ReadPoolExhausted, bounded_read_checkout
from flightsite.db import engine as engine_module

SHORT_BOUND_S = 0.05

#: Bounded checkouts that give up on a saturated pool in the no-leak test.
TIMEOUTS_WHILE_SATURATED = 25


@pytest.fixture
async def single_reader(db_path: Path) -> AsyncIterator[Database]:
    """A database whose read pool holds exactly one connection."""
    instance = Database(db_path, read_pool_size=1)
    try:
        yield instance
    finally:
        await instance.dispose()


async def _hold_every_connection(database: Database, stack: AsyncExitStack) -> None:
    session = await stack.enter_async_context(database.read_session())
    await session.connection()


async def test_a_bounded_session_raises_when_every_connection_is_busy(
    single_reader: Database,
) -> None:
    async with AsyncExitStack() as stack:
        await _hold_every_connection(single_reader, stack)

        with pytest.raises(ReadPoolExhausted) as raised, bounded_read_checkout(SHORT_BOUND_S):
            async with single_reader.read_session():
                pytest.fail("the session must not open")  # pragma: no cover

    assert raised.value.timeout_s == SHORT_BOUND_S
    # Not `>= SHORT_BOUND_S`: the loop clock and `time.monotonic` tick at ~15 ms
    # on Windows, so the measured wait can read a tick short of the bound.
    assert raised.value.waited_s > 0
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


async def test_an_unbounded_background_reader_keeps_waiting_and_is_not_failed(
    single_reader: Database,
) -> None:
    # Ruling 14: the short bound is the API's, never a background reader's.
    stack = AsyncExitStack()
    await _hold_every_connection(single_reader, stack)

    async def background_read() -> int:
        async with single_reader.read_session() as session:
            return int(await session.scalar(text("SELECT 7")) or 0)

    background = asyncio.create_task(background_read())
    with pytest.raises(ReadPoolExhausted), bounded_read_checkout(SHORT_BOUND_S):
        async with single_reader.read_session():
            pytest.fail("the session must not open")  # pragma: no cover

    # The API-bounded session has given up; the background one is still waiting.
    await asyncio.sleep(SHORT_BOUND_S)
    assert not background.done()

    await stack.aclose()
    assert await asyncio.wait_for(background, timeout=10) == 7


async def test_the_pool_is_intact_after_an_exhausted_checkout(single_reader: Database) -> None:
    async with AsyncExitStack() as stack:
        await _hold_every_connection(single_reader, stack)
        with pytest.raises(ReadPoolExhausted), bounded_read_checkout(SHORT_BOUND_S):
            async with single_reader.read_session():
                pytest.fail("the session must not open")  # pragma: no cover

    # The one connection came back and the timed-out waiter took nothing with it.
    with bounded_read_checkout(SHORT_BOUND_S):
        async with single_reader.read_session() as session:
            assert await session.scalar(text("SELECT 1")) == 1


async def test_repeated_timeouts_on_a_full_size_pool_leak_no_connection(db_path: Path) -> None:
    database = Database(db_path, read_pool_size=engine_module.READ_POOL_SIZE)
    pool = database._read_engine.pool
    try:
        async with AsyncExitStack() as stack:
            for _ in range(engine_module.READ_POOL_SIZE):
                await _hold_every_connection(database, stack)
            for _ in range(TIMEOUTS_WHILE_SATURATED):
                with pytest.raises(ReadPoolExhausted), bounded_read_checkout(0.005):
                    async with database.read_session():
                        pytest.fail("the session must not open")  # pragma: no cover

        # Every connection is still the pool's to hand out: all of them at
        # once, each within the bound.
        async with AsyncExitStack() as stack:
            with bounded_read_checkout(SHORT_BOUND_S * 20):
                sessions = [
                    await stack.enter_async_context(database.read_session())
                    for _ in range(engine_module.READ_POOL_SIZE)
                ]
            for session in sessions:
                assert await session.scalar(text("SELECT 1")) == 1
        assert pool.checkedout() == 0  # type: ignore[attr-defined]
    finally:
        await database.dispose()


async def test_the_bound_also_maps_the_pools_own_timeout(single_reader: Database) -> None:
    # Should the engine's `pool_timeout` ever be shorter than the bound, its
    # sqlalchemy TimeoutError is the same condition and maps the same way.
    single_reader._read_engine.pool._timeout = 0.01  # type: ignore[attr-defined]
    async with AsyncExitStack() as stack:
        await _hold_every_connection(single_reader, stack)
        with pytest.raises(ReadPoolExhausted), bounded_read_checkout(10.0):
            async with single_reader.read_session():
                pytest.fail("the session must not open")  # pragma: no cover


async def test_the_bound_is_scoped_to_its_block() -> None:
    assert engine_module._checkout_timeout_s.get() is None
    with bounded_read_checkout(SHORT_BOUND_S):
        assert engine_module._checkout_timeout_s.get() == SHORT_BOUND_S
    assert engine_module._checkout_timeout_s.get() is None
