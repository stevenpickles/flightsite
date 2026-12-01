"""Async SQLite engine, connection pragmas, and the single-writer discipline.

FlightSite persists everything in one SQLite file inside the data directory
(``docs/ARCHITECTURE.md`` §2.1, ADR-0001). This module owns how that file is
opened and — more importantly — *who is allowed to write to it*.

Single-writer discipline
------------------------

SQLite permits exactly one writer at a time. ADR-0001 and ADR-0008 turn that
constraint into an explicit architectural rule: every write goes through one
serialized writer, and reads use separate connections that WAL keeps
unblocked. :class:`Database` enforces the rule *by construction* rather than by
convention:

* :meth:`Database.writer_session` is the only way to obtain a writable
  session. It is guarded by an :class:`asyncio.Lock`, so overlapping callers
  queue in the application instead of racing for SQLite's file lock, and it is
  bound to a writer engine capped at a single pooled connection. The session
  commits on clean exit and rolls back on any exception, which is the
  "batched short transactions" shape ADR-0008 asks for.
* :meth:`Database.read_session` hands out sessions from a separate read engine
  whose connections set ``PRAGMA query_only=ON``. A stray write on a read
  session raises instead of quietly becoming a second writer.

From slice 009 onward the write-behind persistence worker is the principal
caller of :meth:`writer_session` — and the only writer of ``aircraft`` and
``sightings``. The subsystems that own tables of their own reach them the same
way: the metadata import, the airport dataset, and the receiver metrics each
take this lock rather than opening a writer of their own. API queries and
analytics use :meth:`read_session`. The lock means a second writer degrades to
serialization, never to ``SQLITE_BUSY`` storms or interleaved transactions.

Connection pragmas
------------------

Applied on **every** connection of both engines (SQLite pragmas are per
connection, not per database, except ``journal_mode`` which persists in the
file):

===================== ============================================================
``journal_mode=WAL``  Readers never block the writer and vice versa; survives a
                      power cut with the WAL recovery path SPEC §71 assumes.
``synchronous=NORMAL`` The WAL-appropriate durability point: safe against process
                      crashes, trading a small window on a full power loss for
                      far less SD-card wear on a Pi 4.
``foreign_keys=ON``   SQLite defaults to *off*; ADR-0001 requires it on so the
                      referential integrity in ``docs/DATA_MODEL.md`` is real.
``busy_timeout``      Waits instead of failing instantly if a lock is briefly
                      held (e.g. by a maintenance job or a backup snapshot).
``query_only``        Read engine only — makes read sessions structurally
                      incapable of writing.
===================== ============================================================

Read-statement budget
---------------------

A few list queries can sort every sighting in history (slice 110, #321): seconds
on a desktop and tens of seconds on a Pi. ``read_session(budget_s=...)`` arms an
SQLite progress handler on the session's pooled connection for the life of that
one session, so every statement it runs shares one deadline; past it, SQLite
interrupts the statement and the session raises :exc:`QueryBudgetExceeded`
(ADR-0020). Only the list endpoints ADR-0020 names ask for a budget. Every
other read session, and the writer engine, runs unbudgeted, and the handler is
never installed on connect, because every reader shares the read pool.

Read-pool checkout bound
------------------------

The read pool is :data:`READ_POOL_SIZE` connections with no overflow, shared by
API requests and by every background reader (analytics rollups, maintenance,
metadata, alerts). When all of them are busy a new session waits for one to
come back. Background readers keep SQLAlchemy's long wait (``pool_timeout``,
30 s): they have no client waiting on them, and failing one early would fail
work that waiting would have finished. An API request should not wait that
long, so :func:`bounded_read_checkout` lets a caller (the ``/api/v1`` HTTP
middleware, slice 123) bound the checkout of every read session opened within
it. Past the bound the session raises :exc:`ReadPoolExhausted`, which the API
answers with ``503 read_pool_exhausted`` (ADR-0020, amended).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry

from flightsite.db import migrate

#: Database filename inside the data directory (``docs/ARCHITECTURE.md`` §2.1).
DB_FILENAME = "flightsite.sqlite3"

#: How long SQLite waits for a held lock before raising ``SQLITE_BUSY``.
BUSY_TIMEOUT_MS = 5000

#: Concurrent read connections. Reads are short and the backend is a single
#: asyncio process, so a small pool is plenty and keeps file handles bounded.
READ_POOL_SIZE = 5

#: ``PRAGMA quick_check`` returns this single row on a healthy database.
QUICK_CHECK_OK = "ok"

#: SQLite virtual-machine instructions between progress-handler calls on a
#: budgeted read session. A millisecond or so of work, so the deadline is
#: honoured to within a few milliseconds, and the check itself (one clock
#: read) costs nothing measurable (``docs/design/110-sightings-query-cost.md``
#: §5).
PROGRESS_HANDLER_OPCODES = 100_000


class QueryBudgetExceeded(Exception):
    """A budgeted read session ran past its deadline and SQLite interrupted it.

    Carries the budget and how long the session had run when it was
    interrupted. It never carries the statement or its parameters.
    """

    def __init__(self, *, budget_s: float, elapsed_s: float) -> None:
        super().__init__(f"read statement budget of {budget_s:g} s exceeded")
        self.budget_s = budget_s
        self.elapsed_s = elapsed_s


class ReadPoolExhausted(Exception):
    """Every read connection stayed busy for the whole checkout bound.

    Raised by :meth:`Database.read_session` only inside
    :func:`bounded_read_checkout`; an unbounded caller keeps waiting on the
    pool's own timeout instead. Carries the bound and how long the session
    waited, nothing about any statement.
    """

    def __init__(self, *, timeout_s: float, waited_s: float) -> None:
        super().__init__(f"no read connection free within {timeout_s:g} s")
        self.timeout_s = timeout_s
        self.waited_s = waited_s


#: The checkout bound for read sessions opened in the current context, or
#: ``None`` for the pool's own (long) wait. Set only through
#: :func:`bounded_read_checkout`.
_checkout_timeout_s: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "flightsite_read_checkout_timeout_s", default=None
)


@contextmanager
def bounded_read_checkout(timeout_s: float) -> Iterator[None]:
    """Bound the read-pool checkout of every read session opened in this context.

    A context variable, so it follows the current task and nothing else. A task
    created inside the block copies the context and inherits the bound: open it
    only around work that answers a client (an ``/api/v1`` request), never
    around code that starts a long-lived background task.
    """
    token = _checkout_timeout_s.set(timeout_s)
    try:
        yield
    finally:
        _checkout_timeout_s.reset(token)


async def _checkout_within(session: AsyncSession, timeout_s: float) -> None:
    """Check ``session``'s read connection out now, waiting at most ``timeout_s``.

    A full pool hands connections back through an :class:`asyncio.Queue`, and
    a cancelled ``Queue.get`` gives up its place without losing a connection,
    so bounding the wait with :func:`asyncio.timeout` leaves the pool intact.
    A pool with room opens a new connection instead, which takes milliseconds;
    if even that is cancelled, the pool's own handler gives the slot back. The
    engine's own ``pool_timeout`` (30 s) is far longer and is caught as well.
    """
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout_s):
            await session.connection()
    except (TimeoutError, PoolTimeoutError):
        raise ReadPoolExhausted(timeout_s=timeout_s, waited_s=time.monotonic() - started) from None


class _Deadline:
    """The one value the progress handler reads: a monotonic deadline.

    ``None`` makes the handler inert. The handler runs on aiosqlite's worker
    thread; reading and assigning one attribute are atomic in CPython, so the
    event loop can neutralise it without a lock.
    """

    __slots__ = ("at",)

    def __init__(self, at: float | None) -> None:
        self.at = at

    def passed(self) -> bool:
        at = self.at
        return at is not None and time.monotonic() >= at


def _is_interrupt(exc: OperationalError) -> bool:
    """True when the DB-API error is SQLite's ``SQLITE_INTERRUPT``.

    Matched on the error code, never on message text. Under SQLAlchemy's
    aiosqlite adapter ``exc.orig`` is the raw :class:`sqlite3.OperationalError`.
    """
    orig = exc.orig
    return (
        isinstance(orig, sqlite3.Error)
        and getattr(orig, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
    )


@asynccontextmanager
async def _statement_budget(session: AsyncSession, budget_s: float) -> AsyncIterator[None]:
    """Arm a progress handler on ``session``'s connection for ``budget_s`` seconds.

    The deadline is fixed once, here, and spans every statement the session
    runs: ``/aircraft`` issues a page query and then a count query, and the
    second must not get a fresh allowance. The handler is a closure over a
    :class:`_Deadline`, with no logging and no I/O, just a clock read.

    On the way out the deadline is cleared synchronously *first*, then the
    handler is removed best-effort. If removing it is cancelled or fails, the
    pooled connection keeps an inert handler that never interrupts anything,
    and the next budgeted session on that connection overwrites it.
    """
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection  # the aiosqlite.Connection
    if driver is None:  # pragma: no cover - a checked-out connection always has one
        raise RuntimeError("read session has no driver connection")
    started = time.monotonic()
    deadline = _Deadline(started + budget_s)

    def handler() -> int:
        return 1 if deadline.passed() else 0

    try:
        # Inside the `try`: if this await is cancelled, aiosqlite's thread may
        # still install the handler, and only the `finally` below can make it
        # inert again.
        await driver.set_progress_handler(handler, PROGRESS_HANDLER_OPCODES)
        yield
    except OperationalError as exc:
        if _is_interrupt(exc) and deadline.passed():
            # `from None`: the chained DB-API error carries the statement text,
            # which must not reach a log through this exception's traceback.
            raise QueryBudgetExceeded(
                budget_s=budget_s, elapsed_s=time.monotonic() - started
            ) from None
        raise
    finally:
        deadline.at = None
        with contextlib.suppress(Exception):
            await driver.set_progress_handler(None, 0)


def database_path(data_dir: Path) -> Path:
    """Path of the application database inside ``data_dir``."""
    return data_dir / DB_FILENAME


def sqlite_url(path: Path) -> str:
    """Async SQLAlchemy URL for a SQLite file at ``path``.

    ``as_posix`` keeps Windows paths (``C:\\...``) valid inside a URL, so the
    same code works on a developer laptop and on the Pi.
    """
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def _apply_pragmas(
    dbapi_connection: DBAPIConnection,
    connection_record: ConnectionPoolEntry,
    *,
    read_only: bool,
) -> None:
    """Apply FlightSite's SQLite pragmas to a freshly opened connection."""
    cursor = dbapi_connection.cursor()
    try:
        # journal_mode must precede query_only: switching a database to WAL is
        # itself a write to the file header (a no-op returning 'wal' once set).
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        if read_only:
            cursor.execute("PRAGMA query_only=ON")
    finally:
        cursor.close()


def create_sqlite_engine(url: str, *, read_only: bool = False, **kwargs: Any) -> AsyncEngine:
    """Create an async SQLite engine with FlightSite's pragmas attached.

    Every engine that touches the FlightSite database — the writer, the
    readers, and the one Alembic's ``env.py`` builds for CLI runs — is created
    here, so there is exactly one definition of the connection contract.
    """
    engine = create_async_engine(url, **kwargs)

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(
        dbapi_connection: DBAPIConnection, connection_record: ConnectionPoolEntry
    ) -> None:
        _apply_pragmas(dbapi_connection, connection_record, read_only=read_only)

    return engine


class Database:
    """The application database: one writer, many readers, one schema owner.

    Construction is side-effect free — no directory is created and no
    connection opened until :meth:`upgrade_to` runs or a session is requested —
    so building a :class:`Database` in an app factory never touches the disk.
    """

    def __init__(
        self, path: Path, *, echo: bool = False, read_pool_size: int = READ_POOL_SIZE
    ) -> None:
        self._path = path
        url = sqlite_url(path)
        # pool_size=1/max_overflow=0 makes "one writer connection" a property of
        # the engine as well as of the lock below.
        self._writer_engine = create_sqlite_engine(
            url, read_only=False, echo=echo, pool_size=1, max_overflow=0
        )
        self._read_engine = create_sqlite_engine(
            url, read_only=True, echo=echo, pool_size=read_pool_size, max_overflow=0
        )
        self._writer_lock = asyncio.Lock()
        self._writer_sessions = async_sessionmaker(self._writer_engine, expire_on_commit=False)
        self._read_sessions = async_sessionmaker(self._read_engine, expire_on_commit=False)

    @property
    def path(self) -> Path:
        """Filesystem path of the SQLite database file."""
        return self._path

    def ensure_directory(self) -> None:
        """Create the parent data directory if it does not exist yet."""
        self._path.parent.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def writer_session(self) -> AsyncIterator[AsyncSession]:
        """The single serialized writer session (ADR-0001, ADR-0008).

        Commits on clean exit, rolls back and re-raises otherwise. Never nest
        writer contexts: the guarding lock is not reentrant, and nesting would
        deadlock rather than silently open a second writer.
        """
        async with self._writer_lock, self._writer_sessions() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    @property
    def writer_busy(self) -> bool:
        """True while some caller holds the single writer lock.

        A point sample of write contention, offered for exactly one purpose:
        slice 044's maintenance service uses it as half of the cheap heuristic
        that keeps a ``VACUUM`` away from a busy period. It is deliberately not
        a wait, a count or a guarantee — by the time a caller reads it the lock
        may already be free — so nothing may branch on it for correctness.
        """
        return self._writer_lock.locked()

    @asynccontextmanager
    async def maintenance_connection(self) -> AsyncIterator[AsyncConnection]:
        """A raw autocommit connection on the writer engine, under the lock.

        SQLite refuses to run ``VACUUM`` inside a transaction, and
        ``PRAGMA wal_checkpoint(TRUNCATE)`` cannot reset the log from inside
        one either, so these statements cannot go through
        :meth:`writer_session`. They are still writes — they rewrite the
        database file and the write-ahead log — so they take the same writer
        lock everything else does, and a concurrent writer queues in the
        application rather than racing SQLite's file lock.

        Never nest this inside :meth:`writer_session` (or itself): the lock is
        not reentrant.
        """
        async with self._writer_lock, self._writer_engine.connect() as connection:
            yield await connection.execution_options(isolation_level="AUTOCOMMIT")

    @asynccontextmanager
    async def read_session(self, *, budget_s: float | None = None) -> AsyncIterator[AsyncSession]:
        """A read-only session (``PRAGMA query_only=ON``) for queries.

        Args:
            budget_s: when given, the wall-clock seconds every statement of
                this session may take *together* (ADR-0020). Past it SQLite
                interrupts the running statement and this context raises
                :exc:`QueryBudgetExceeded`; any other database error propagates
                unchanged. ``None``, the default for every caller except the
                list endpoints ADR-0020 names, runs unbudgeted.

        Inside :func:`bounded_read_checkout` the session checks its connection
        out at once and raises :exc:`ReadPoolExhausted` if none is free within
        the bound. Elsewhere it waits on the pool as before.
        """
        async with self._read_sessions() as session:
            checkout_timeout_s = _checkout_timeout_s.get()
            if checkout_timeout_s is not None:
                await _checkout_within(session, checkout_timeout_s)
            if budget_s is None:
                yield session
                return
            async with _statement_budget(session, budget_s):
                yield session

    async def upgrade_to(self, revision: str = "head") -> None:
        """Run Alembic migrations up to ``revision`` on the writer connection.

        Schema changes are writes, so they take the writer lock like any other
        write — the single-writer rule has no exemption for DDL.
        """
        self.ensure_directory()
        async with self._writer_lock:
            await migrate.upgrade(self._writer_engine, revision)

    async def downgrade_to(self, revision: str) -> None:
        """Roll the schema back to ``revision`` (SPEC §107, where practical)."""
        async with self._writer_lock:
            await migrate.downgrade(self._writer_engine, revision)

    async def current_revision(self) -> str | None:
        """The Alembic revision stamped in the database, or ``None`` if unstamped.

        Goes through :meth:`read_session`, so inside an ``/api/v1`` request it
        honours the bounded checkout (#377) and can raise
        :exc:`ReadPoolExhausted`; at startup it waits on the pool as before.
        """
        async with self.read_session() as session:
            connection = await session.connection()
            return await connection.run_sync(migrate.current_revision)

    async def quick_check(self) -> Sequence[str]:
        """Run ``PRAGMA quick_check`` and return its result rows.

        A healthy database returns exactly ``["ok"]``; anything else is a
        corruption report that the caller must surface.
        """
        async with self._writer_lock, self._writer_engine.connect() as connection:
            result = await connection.exec_driver_sql("PRAGMA quick_check")
            return [str(row[0]) for row in result.fetchall()]

    async def dispose(self) -> None:
        """Close both engines' pooled connections."""
        await self._writer_engine.dispose()
        await self._read_engine.dispose()
