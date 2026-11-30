"""The metadata subsystem as one object the application wires up.

``app.state`` should not have to know that "update the metadata" means *run the
importer, then, if anything actually changed, invalidate the cache*. That
sequencing is the subsystem's own business, so it lives here: the app holds one
:class:`MetadataService`, starts and stops it in the lifespan hook, and slice
025's ``POST /api/internal/metadata/update`` calls :meth:`MetadataService.update`.

The ordering is load-bearing in one direction only. Invalidation must follow a
completed import, never precede or accompany one: a cache repopulated while a
promotion is still in flight would refill from the *old* resolved rows and then
believe itself current. Because promotion is a single transaction, "after the
importer returns" is exactly "after the new rows are visible".

Slice 027 adds a second thing that has to happen on the same edge: the airport
index rebuilding after the ``airports`` source imports. Rather than teaching
this module about airports — which would invert the dependency, since
:mod:`flightsite.airports` consumes the import pipeline and not the reverse —
the "and then" becomes a list of :data:`ImportListener` callables the app wires
in. They run in registration order once the run has completed.

Listeners run on **every** completed run, not only on one that changed data.
That is slice 035's requirement and it is the right rule: SPEC §55 puts
*"metadata update results"* in the activity feed and SPEC §27 is explicit that
the user must be able to see which sources worked, so a run in which every
source failed is news rather than a non-event. Cache invalidation keeps its
narrower condition — a cache repopulated from rows nothing replaced would be a
repopulation for no new data — which is why the two are no longer one branch.
A listener that only cares about fresh data still guards on ``run.succeeded``,
exactly as the airport index rebuild does.

Slice 131 moves the **single-flight** rule in here too. It used to live in the
``POST /api/internal/metadata/update`` handler as ``app.state.metadata_update_task``,
which was enough while that handler was the only thing that could start a run.
The scheduled updater of ADR-0021 is a second caller, and two callers each
guarding their own task would race each other over the same staging rows — so
the in-flight task is the service's, and :meth:`MetadataService.start_update`
is the one way either caller starts a background run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

import structlog

from flightsite.classification.engine import classify
from flightsite.db import Database, utc_now_ms
from flightsite.live.store import LiveStore
from flightsite.metadata.cache import AircraftMetadataView, MetadataCache, OnResolvedFn
from flightsite.metadata.importer import (
    ClockFn,
    ImportRun,
    MetadataImporter,
    SourceImportResult,
)
from flightsite.metadata.registry import ImportPhase, SourceRegistry, SourceStatusRecord
from flightsite.metadata.repository import MetadataRepository

logger = structlog.get_logger(__name__)

#: Something to do once an import run has completed, whatever it achieved.
#: Receives the run, so a listener can decide from ``run.succeeded`` and
#: ``run.failed`` what it cares about. Exceptions are caught and logged: a
#: listener that fails must not turn an import into a failed request.
ImportListener = Callable[[ImportRun], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class UpdateTicket:
    """What :meth:`MetadataService.start_update` did.

    ``started`` is false when a run was already in flight and the call
    coalesced onto it; ``started_ms`` and ``task`` are then that run's, so a
    second trigger can report the same start the first one did.
    """

    started: bool
    started_ms: int
    task: asyncio.Task[ImportRun]


class MetadataService:
    """Import orchestration plus the live metadata cache.

    Args:
        database: the application database.
        live: the live store the cache subscribes to.
        data_dir: parent of the importer's working directory.
        registry: registered sources; an empty registry is valid — slice 021
            ships no concrete provider, so a stock install has nothing to
            import until slices 022/023 register theirs.
        clock: UTC epoch-millisecond source, injected for tests.
        listeners: called after every completed run, in order. Slice 027 wires
            the airport index rebuild in here and slice 035 the activity
            feed's per-source outcome events.
        on_resolved: forwarded to :class:`MetadataCache` — an optional
            observer notified whenever a cached entry's resolved view changes.
            Slice 037 wires the watchlist matcher's index update in here.
    """

    __slots__ = (
        "_cache",
        "_clock",
        "_importer",
        "_listeners",
        "_registry",
        "_repository",
        "_update_started_ms",
        "_update_task",
    )

    def __init__(
        self,
        *,
        database: Database,
        live: LiveStore,
        data_dir: Path,
        registry: SourceRegistry | None = None,
        clock: ClockFn = utc_now_ms,
        listeners: Sequence[ImportListener] = (),
        on_resolved: OnResolvedFn | None = None,
    ) -> None:
        self._registry = registry if registry is not None else SourceRegistry()
        self._repository = MetadataRepository(database)
        self._importer = MetadataImporter(
            database=database, registry=self._registry, data_dir=data_dir, clock=clock
        )
        self._cache = MetadataCache(database=database, live=live, on_resolved=on_resolved)
        self._listeners = tuple(listeners)
        self._clock = clock
        self._update_task: asyncio.Task[ImportRun] | None = None
        self._update_started_ms: int | None = None

    @property
    def cache(self) -> MetadataCache:
        """The live metadata & rarity cache."""
        return self._cache

    @property
    def registry(self) -> SourceRegistry:
        """The source registry slices 022/023 register their providers with."""
        return self._registry

    async def start(self) -> None:
        """Start the cache. Idempotent."""
        await self._cache.start()

    async def stop(self) -> None:
        """Stop the cache. Idempotent, and safe before start."""
        await self._cache.stop()

    async def lookup(self, icao24: str) -> AircraftMetadataView | None:
        """Resolved metadata and rarity for any airframe, live or historical.

        The lookup that spans both halves of the roadmap's *"joining live and
        persisted aircraft to metadata with provenance"*: a live aircraft is
        answered from the cache with no I/O at all, and one that is not live —
        an aircraft page for something last seen in March — costs one read.

        ``None`` means the address is unknown to FlightSite entirely: no
        metadata source describes it and it has never been observed. An
        airframe that has been seen but that nobody has metadata for comes back
        as a view with ``known`` false, which is the different (and honest)
        answer.

        **Not for the live path.** It is ``async`` and it can touch SQLite;
        anything on the per-update path reads
        :meth:`~flightsite.metadata.cache.MetadataCache.get` instead
        (``docs/ARCHITECTURE.md`` §3.1).
        """
        cached = self._cache.get(icao24)
        if cached is not None:
            return cached

        found = await self._repository.load_live_view([icao24])
        lookup = found.get(icao24)
        if lookup is None or (lookup.metadata is None and lookup.sighting_count is None):
            return None
        metadata = lookup.metadata
        type_code = None if metadata is None else metadata.type_code
        # No callsign: this path answers about an airframe that is not live, so
        # there is no transmission to read one from. The classification is the
        # metadata-only one, which is the same one the import wrote.
        evidence = lookup.evidence(icao24)
        return AircraftMetadataView(
            icao24=icao24,
            metadata=metadata,
            sighting_count=lookup.sighting_count,
            latest_sighting_id=lookup.latest_sighting_id,
            type_count=None if type_code is None else self._cache.type_count(type_code),
            operator_group=lookup.operator_group,
            evidence=evidence,
            classification=classify(evidence),
        )

    async def update(
        self, sources: Sequence[str] | None = None, *, automatic: bool = False
    ) -> ImportRun:
        """Run an import over ``sources`` and refresh the cache if it changed.

        The import itself, awaited in place. Returns per-source results —
        including failures, which are results rather than exceptions because
        the user needs to see which sources worked (SPEC §27). ``automatic``
        marks a run the scheduler started (ADR-0021), which the Activity feed
        says.

        **Not single-flight.** This is the run, not the guard around it: the
        "Update Aircraft Metadata" action and the scheduled updater both go
        through :meth:`start_update`, which is. Calling this directly while a
        background run is in flight would race it over the staging rows.
        """
        run = await self._importer.run(sources)
        if automatic:
            run = replace(run, automatic=True)
        if run.changed_data:
            await self._cache.invalidate()
        await self._notify(run)
        return run

    @property
    def update_task(self) -> asyncio.Task[ImportRun] | None:
        """The background run :meth:`start_update` last started, if any."""
        return self._update_task

    @property
    def updating(self) -> bool:
        """True while a background run started by :meth:`start_update` is in flight."""
        return self._update_task is not None and not self._update_task.done()

    def start_update(
        self, sources: Sequence[str] | None = None, *, automatic: bool = False
    ) -> UpdateTicket:
        """Start :meth:`update` as a background task, or join the one in flight.

        The single-flight rule for every caller (slice 025's endpoint and
        ADR-0021's scheduler). ``MetadataImporter`` imports its sources one at
        a time, and two overlapping runs would race each other over the same
        staging rows; so a call that arrives while a run is in flight starts
        nothing and returns that run's ticket. Synchronous on purpose: there
        is no ``await`` between checking for a run and recording the new one,
        so two callers on the same event loop cannot both observe "not
        running" and both start one.

        A coalesced call does not widen the running one: a manual trigger that
        lands during an automatic run of one stale source gets that run, not a
        run of every source. That is the same answer a second click has always
        had, and the user can press the button again when it finishes.
        """
        task = self._update_task
        if task is not None and not task.done():
            started_ms = self._update_started_ms
            return UpdateTicket(
                started=False,
                started_ms=started_ms if started_ms is not None else self._clock(),
                task=task,
            )
        started_ms = self._clock()
        task = asyncio.create_task(
            self.update(sources, automatic=automatic), name="metadata-update"
        )
        task.add_done_callback(_log_update_task_result)
        self._update_task = task
        self._update_started_ms = started_ms
        logger.info(
            "metadata_update_started",
            started_ms=started_ms,
            automatic=automatic,
            sources=None if sources is None else list(sources),
        )
        return UpdateTicket(started=True, started_ms=started_ms, task=task)

    async def cancel_update(self) -> None:
        """Cancel a background run still in flight, and wait for it to unwind.

        Called at shutdown: a run outlives the request (or the tick) that
        started it, so one can still be in flight when the process stops.
        Cancelling it rather than abandoning it means the writer session it
        holds rolls back cleanly (``Database.writer_session`` catches
        ``BaseException``) instead of racing the engines disposing under it.
        """
        task = self._update_task
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def record_skipped(self, sources: Sequence[str], *, reason: str) -> ImportRun:
        """Tell the listeners an automatic update of ``sources`` was skipped.

        No import ran and no ``metadata_sources`` row changes — a skip is not
        an attempt, so it must not start a back-off or mark a source failed on
        the Health page. It exists so the Activity feed can say why a due
        update did not happen (ADR-0021's free-space guard): each source gets a
        failed result whose error is ``reason``, on a run marked ``automatic``
        and ``skipped``.
        """
        at_ms = self._clock()
        run = ImportRun(
            results=tuple(
                SourceImportResult(source=name, ok=False, phase=ImportPhase.DOWNLOAD, error=reason)
                for name in sources
            ),
            started_ms=at_ms,
            finished_ms=at_ms,
            automatic=True,
            skipped=True,
        )
        await self._notify(run)
        return run

    async def _notify(self, run: ImportRun) -> None:
        """Run the post-import listeners, surviving any of them failing.

        A listener rebuilds a derived, in-memory structure; if one throws, the
        import itself still succeeded and its rows are still in the database.
        Turning that into an error the user sees would misreport what happened,
        so the failure is logged and the remaining listeners still run.
        """
        for listener in self._listeners:
            try:
                await listener(run)
            except Exception as exc:
                logger.error(
                    "metadata_import_listener_failed",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )

    async def statuses(self) -> tuple[SourceStatusRecord, ...]:
        """Per-source status, durable outcome merged with in-flight state.

        The row says how the last completed attempt went; the registry says
        whether one is happening right now. A caller wants both in one object,
        and neither alone is the whole answer.
        """
        stored = {record.source: record for record in await self._repository.read_statuses()}
        merged: list[SourceStatusRecord] = []
        for name in self._registry.names:
            record = stored.pop(name, SourceStatusRecord(source=name))
            merged.append(_with_run(record, self._registry))
        # Sources with a stored row but no registration: data from a source
        # this build no longer ships. Reported rather than hidden, so the row
        # explains where the rows in aircraft_metadata came from.
        merged.extend(stored[name] for name in sorted(stored))
        return tuple(merged)


def _with_run(record: SourceStatusRecord, registry: SourceRegistry) -> SourceStatusRecord:
    return replace(record, run=registry.run_state(record.source))


def _log_update_task_result(task: asyncio.Task[ImportRun]) -> None:
    """Consume a finished background run's exception, if any, into the log.

    Nothing ``await``s this task directly — the request or tick that started
    it has already moved on, which is the entire point of running it in the
    background — so nothing else would ever retrieve an exception it raised.
    Without this callback, a bug here would only surface as asyncio's "Task
    exception was never retrieved" warning at the next garbage collection,
    with no context to debug it, instead of a clean log line naming what
    happened. This is distinct from a source failing its own import: that is
    caught inside :meth:`~flightsite.metadata.MetadataImporter.run` and
    reported through ``GET /metadata/status`` as a result, never raised here.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("metadata_update_task_failed", error=str(exc), error_type=type(exc).__name__)


__all__ = ["ImportListener", "MetadataService", "UpdateTicket"]
