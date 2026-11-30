"""Scheduled metadata updates (slice 131, SPEC §27 owner amendment, ADR-0021).

Two layers, tested separately. The decision — :func:`next_due_ms` and
:func:`plan_auto_update` — is a pure function of the stored source rows, the
interval and the time, so its rules are stated as a table. The clock —
:class:`MetadataAutoUpdater` — is driven tick by tick against a real
:class:`~flightsite.metadata.MetadataService` over in-memory providers and a
hand-moved clock, so what is asserted is the real import path (the same
single-flight run the Settings button uses), not a stand-in. Nothing here
touches the network.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from flightsite.config.models import MetadataSettings
from flightsite.db import Database
from flightsite.live import LiveStore
from flightsite.metadata import ImportRun, MetadataService, SourceRegistry
from flightsite.metadata.autoupdate import (
    DEFAULT_AUTO_UPDATE_DAYS,
    ESCALATED_BACKOFF_MS,
    MAX_AUTO_UPDATE_DAYS,
    MIN_AUTO_UPDATE_DAYS,
    RETRY_BACKOFF_MS,
    MetadataAutoUpdater,
    TickOutcome,
    next_due_ms,
    plan_auto_update,
)
from flightsite.metadata.registry import (
    ImportPhase,
    SourceRunState,
    SourceStatus,
    SourceStatusRecord,
)

from .conftest import IMPORT_MS, record
from .provider import InMemoryMetadataProvider

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
T0 = IMPORT_MS

RECORD_A = record("a00001", registration="N1AA", type_code="B738")
RECORD_B = record("a00002", registration="N2BB", type_code="A320")


def status(
    source: str = "mictronics",
    *,
    last_success_ms: int | None = T0,
    last_attempt_ms: int | None = None,
    running: bool = False,
) -> SourceStatusRecord:
    return SourceStatusRecord(
        source=source,
        status=SourceStatus.OK if last_success_ms is not None else SourceStatus.NEVER_RUN,
        last_success_ms=last_success_ms,
        last_attempt_ms=last_attempt_ms if last_attempt_ms is not None else last_success_ms,
        run=SourceRunState(running=running),
    )


# ------------------------------------------------------------------ decision


def test_a_source_is_due_one_interval_after_its_last_success() -> None:
    assert next_due_ms(status(), interval_days=30) == T0 + 30 * DAY_MS


def test_zero_days_is_off() -> None:
    assert next_due_ms(status(), interval_days=0) is None


def test_a_source_that_never_succeeded_is_never_run_automatically() -> None:
    """Ruling 21: the first import of a source stays a manual act."""
    never_run = status(last_success_ms=None)
    failed_only = status(last_success_ms=None, last_attempt_ms=T0)

    assert next_due_ms(never_run, interval_days=30) is None
    assert next_due_ms(failed_only, interval_days=30) is None


def test_a_failed_attempt_backs_off_a_day_from_the_attempt() -> None:
    due = T0 + 30 * DAY_MS
    failed = status(last_attempt_ms=due + HOUR_MS)

    assert next_due_ms(failed, interval_days=30) == due + HOUR_MS + RETRY_BACKOFF_MS


def test_an_attempt_that_never_finished_backs_off_too() -> None:
    """``last_attempt_ms`` is written when an attempt starts: a crash counts."""
    due = T0 + 30 * DAY_MS
    interrupted = SourceStatusRecord(
        source="mictronics",
        status=SourceStatus.OK,  # the crash never got to record a failure
        last_success_ms=T0,
        last_attempt_ms=due,
    )

    assert next_due_ms(interrupted, interval_days=30) == due + RETRY_BACKOFF_MS


def test_a_source_failing_for_a_week_backs_off_a_week() -> None:
    due = T0 + 30 * DAY_MS
    week_overdue = status(last_attempt_ms=due + 7 * DAY_MS)

    assert next_due_ms(week_overdue, interval_days=30) == due + 7 * DAY_MS + ESCALATED_BACKOFF_MS


def test_a_manual_failure_before_the_due_date_does_not_move_it() -> None:
    failed_early = status(last_attempt_ms=T0 + 2 * DAY_MS)

    assert next_due_ms(failed_early, interval_days=30) == T0 + 30 * DAY_MS


def test_the_plan_is_per_source() -> None:
    """Ruling 19: each source keeps its own clock; one run takes all that are due."""
    plan = plan_auto_update(
        [
            status("faa", last_success_ms=T0),
            status("mictronics", last_success_ms=T0 + 10 * DAY_MS),
            status("airports", last_success_ms=None),
            status("routes", last_success_ms=T0, running=True),
            status("retired", last_success_ms=T0),
        ],
        registered=["faa", "mictronics", "airports", "routes"],
        interval_days=30,
        now_ms=T0 + 31 * DAY_MS,
    )

    assert [(entry.source, entry.due) for entry in plan] == [
        ("faa", True),
        ("mictronics", False),
        ("airports", False),
        ("routes", False),  # already running
    ]
    assert plan[1].next_ms == T0 + 40 * DAY_MS
    assert plan[2].next_ms is None


def test_sources_falling_due_within_a_day_join_the_run() -> None:
    """Ruling 19 after review: one run must survive its own staggered stamps.

    The importer stamps each source's ``last_success_ms`` with that source's own
    start, so sources imported in one run fall due minutes apart. Once one is
    due, the others due within the 24 h horizon go with it — but not one in
    back-off, one never imported, or one due later than the horizon.
    """
    plan = plan_auto_update(
        [
            status("airports", last_success_ms=T0),
            status("faa", last_success_ms=T0 + 4 * 60_000),
            status("mictronics", last_success_ms=T0 + 20 * HOUR_MS),
            status("routes", last_success_ms=T0 + 2 * DAY_MS),
            status(
                "opensky", last_success_ms=T0, last_attempt_ms=T0 + 30 * DAY_MS - HOUR_MS
            ),  # failed an hour ago: in back-off, due again within the horizon
            status("never", last_success_ms=None),
        ],
        registered=["airports", "faa", "mictronics", "routes", "opensky", "never"],
        interval_days=30,
        now_ms=T0 + 30 * DAY_MS,
    )

    assert {entry.source for entry in plan if entry.due} == {"airports", "faa", "mictronics"}
    # Each source still reports its own due time.
    assert plan[1].next_ms == T0 + 4 * 60_000 + 30 * DAY_MS


def test_nothing_is_coalesced_while_nothing_is_due() -> None:
    plan = plan_auto_update(
        [status("faa", last_success_ms=T0)],
        registered=["faa"],
        interval_days=30,
        now_ms=T0 + 30 * DAY_MS - HOUR_MS,
    )

    assert plan[0].due is False


# --------------------------------------------------------------- the setting


def test_the_setting_defaults_to_thirty_days() -> None:
    assert MetadataSettings().auto_update_days == DEFAULT_AUTO_UPDATE_DAYS == 30


@pytest.mark.parametrize("value", [0, MIN_AUTO_UPDATE_DAYS, 30, MAX_AUTO_UPDATE_DAYS])
def test_the_setting_accepts_zero_or_the_range(value: int) -> None:
    assert MetadataSettings(auto_update_days=value).auto_update_days == value


@pytest.mark.parametrize("value", [-1, 1, MIN_AUTO_UPDATE_DAYS - 1, MAX_AUTO_UPDATE_DAYS + 1])
def test_the_setting_rejects_values_outside_the_range(value: int) -> None:
    with pytest.raises(ValidationError):
        MetadataSettings(auto_update_days=value)


# ------------------------------------------------------------------ the clock


class Clock:
    """A hand-moved UTC epoch-millisecond clock."""

    def __init__(self, now_ms: int) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, ms: int) -> None:
        self.now_ms += ms


class Harness:
    """A real service and updater on one hand-moved clock."""

    def __init__(
        self, service: MetadataService, clock: Clock, runs: list[ImportRun], data_dir: Path
    ) -> None:
        self.service = service
        self.clock = clock
        self.runs = runs
        self.interval_days = 30
        self.free_bytes: int | None = None
        self.updater = MetadataAutoUpdater(
            service=service,
            interval_days=lambda: self.interval_days,
            data_dir=data_dir,
            clock=clock,
            free_space=lambda _path: self.free_bytes,
            grace_s=0,
            tick_s=3600,
        )

    async def tick(self) -> TickOutcome:
        outcome = await self.updater.tick()
        task = self.service.update_task
        if task is not None:
            await task
        return outcome


@pytest.fixture
async def harness(
    database: Database, live: LiveStore, registry: SourceRegistry, isolated_data_dir: Path
) -> AsyncIterator[Harness]:
    clock = Clock(T0)
    runs: list[ImportRun] = []

    async def capture(run: ImportRun) -> None:
        runs.append(run)

    service = MetadataService(
        database=database,
        live=live,
        data_dir=isolated_data_dir,
        registry=registry,
        clock=clock,
        listeners=(capture,),
    )
    await service.start()
    instance = Harness(service, clock, runs, isolated_data_dir)
    try:
        yield instance
    finally:
        await instance.updater.stop()
        await service.cancel_update()
        await service.stop()


async def _manual_import(harness: Harness) -> None:
    await harness.service.start_update().task


async def test_nothing_runs_on_an_install_that_never_imported(
    harness: Harness, registry: SourceRegistry
) -> None:
    provider = InMemoryMetadataProvider([RECORD_A])
    registry.register("mictronics", provider)
    harness.clock.advance(365 * DAY_MS)

    assert await harness.tick() is TickOutcome.NOTHING_DUE
    assert provider.downloads == 0


async def test_a_stale_source_is_updated_through_the_same_run_path(
    harness: Harness, registry: SourceRegistry
) -> None:
    provider = InMemoryMetadataProvider([RECORD_A], version="v1")
    registry.register("mictronics", provider)
    await _manual_import(harness)
    assert harness.runs[-1].automatic is False

    harness.clock.advance(30 * DAY_MS - HOUR_MS)
    assert await harness.tick() is TickOutcome.NOTHING_DUE
    assert provider.downloads == 1

    harness.clock.advance(HOUR_MS)
    provider.version = "v2"
    assert await harness.tick() is TickOutcome.STARTED

    assert provider.downloads == 2
    run = harness.runs[-1]
    assert run.automatic is True
    assert run.succeeded == ("mictronics",)
    statuses = {entry.source: entry for entry in await harness.service.statuses()}
    assert statuses["mictronics"].dataset_version == "v2"
    assert statuses["mictronics"].last_success_ms == harness.clock.now_ms


async def test_only_the_sources_that_are_due_run(
    harness: Harness, registry: SourceRegistry
) -> None:
    stale = InMemoryMetadataProvider([RECORD_A])
    fresh = InMemoryMetadataProvider([RECORD_B])
    registry.register("mictronics", stale)
    registry.register("faa", fresh)
    await _manual_import(harness)

    harness.clock.advance(10 * DAY_MS)
    await harness.service.start_update(["faa"]).task  # a manual run of one source

    harness.clock.advance(20 * DAY_MS)
    assert await harness.tick() is TickOutcome.STARTED

    assert [result.source for result in harness.runs[-1].results] == ["mictronics"]
    assert (stale.downloads, fresh.downloads) == (2, 2)


async def test_sources_imported_minutes_apart_stay_in_one_run(
    harness: Harness, registry: SourceRegistry
) -> None:
    """The review's probe: staggered stamps must not split the next cycle."""
    first = InMemoryMetadataProvider([RECORD_A])
    second = InMemoryMetadataProvider([RECORD_B])
    registry.register("faa", first)
    registry.register("mictronics", second)
    await harness.service.start_update(["faa"]).task
    harness.clock.advance(7 * 60_000)  # the second source's import starts later
    await harness.service.start_update(["mictronics"]).task

    harness.clock.advance(30 * DAY_MS - 7 * 60_000)
    assert await harness.tick() is TickOutcome.STARTED

    assert [result.source for result in harness.runs[-1].results] == ["faa", "mictronics"]
    harness.clock.advance(HOUR_MS)
    assert await harness.tick() is TickOutcome.NOTHING_DUE
    assert (first.downloads, second.downloads) == (2, 2)


async def test_a_failed_source_waits_out_the_back_off(
    harness: Harness, registry: SourceRegistry
) -> None:
    provider = InMemoryMetadataProvider([RECORD_A])
    registry.register("mictronics", provider)
    await _manual_import(harness)

    provider.fail_at = ImportPhase.DOWNLOAD
    harness.clock.advance(30 * DAY_MS)
    assert await harness.tick() is TickOutcome.STARTED
    assert harness.runs[-1].failed == ("mictronics",)

    harness.clock.advance(HOUR_MS)
    assert await harness.tick() is TickOutcome.NOTHING_DUE
    harness.clock.advance(RETRY_BACKOFF_MS - HOUR_MS)
    assert await harness.tick() is TickOutcome.STARTED
    assert provider.downloads == 3


async def test_a_run_in_flight_is_never_joined_by_a_second(
    harness: Harness, registry: SourceRegistry
) -> None:
    """Single-flight across both callers: the scheduler and the button."""
    hold = asyncio.Event()
    provider = InMemoryMetadataProvider([RECORD_A], hold=hold)
    registry.register("mictronics", provider)
    hold.set()
    await _manual_import(harness)

    hold.clear()
    provider.started.clear()
    harness.clock.advance(30 * DAY_MS)
    assert await harness.updater.tick() is TickOutcome.STARTED
    async with asyncio.timeout(2):
        await provider.started.wait()

    manual = harness.service.start_update()
    assert manual.started is False
    assert manual.task is harness.service.update_task
    assert await harness.updater.tick() is TickOutcome.BUSY

    hold.set()
    await manual.task
    assert provider.downloads == 2


async def test_a_manual_run_resets_the_clock(harness: Harness, registry: SourceRegistry) -> None:
    provider = InMemoryMetadataProvider([RECORD_A])
    registry.register("mictronics", provider)
    await _manual_import(harness)

    harness.clock.advance(29 * DAY_MS)
    await _manual_import(harness)
    harness.clock.advance(2 * DAY_MS)

    assert await harness.tick() is TickOutcome.NOTHING_DUE


async def test_the_interval_is_read_on_every_tick(
    harness: Harness, registry: SourceRegistry
) -> None:
    provider = InMemoryMetadataProvider([RECORD_A])
    registry.register("mictronics", provider)
    await _manual_import(harness)
    harness.clock.advance(10 * DAY_MS)

    assert await harness.tick() is TickOutcome.NOTHING_DUE
    harness.interval_days = 7
    assert await harness.tick() is TickOutcome.STARTED
    harness.interval_days = 0
    harness.clock.advance(365 * DAY_MS)
    assert await harness.tick() is TickOutcome.OFF


async def test_low_disk_skips_the_run_and_says_so_once_a_day(
    harness: Harness, registry: SourceRegistry
) -> None:
    provider = InMemoryMetadataProvider([RECORD_A])
    registry.register("mictronics", provider)
    await _manual_import(harness)
    before = {entry.source: entry for entry in await harness.service.statuses()}
    runs_before = len(harness.runs)

    harness.free_bytes = 100 * 1024**2
    harness.clock.advance(30 * DAY_MS)
    assert await harness.tick() is TickOutcome.SKIPPED_LOW_DISK

    assert provider.downloads == 1
    skipped = harness.runs[-1]
    assert skipped.skipped is True
    assert skipped.automatic is True
    assert skipped.failed == ("mictronics",)
    assert skipped.results[0].error is not None
    assert "free on the data volume" in skipped.results[0].error
    # A skip is not an attempt: the stored row (and so the back-off) is untouched.
    after = {entry.source: entry for entry in await harness.service.statuses()}
    assert after["mictronics"].last_attempt_ms == before["mictronics"].last_attempt_ms
    assert after["mictronics"].status is SourceStatus.OK

    harness.clock.advance(HOUR_MS)
    assert await harness.tick() is TickOutcome.SKIPPED_LOW_DISK
    assert len(harness.runs) == runs_before + 1  # no second notice the same day

    harness.free_bytes = None  # unknown: never blocks
    harness.clock.advance(HOUR_MS)
    assert await harness.tick() is TickOutcome.STARTED
    assert provider.downloads == 2


async def test_the_loop_waits_out_the_grace_then_ticks(
    harness: Harness, registry: SourceRegistry
) -> None:
    provider = InMemoryMetadataProvider([RECORD_A])
    registry.register("mictronics", provider)
    await _manual_import(harness)
    provider.started.clear()
    harness.clock.advance(31 * DAY_MS)

    await harness.updater.start()
    assert harness.updater.running is True
    async with asyncio.timeout(2):
        await provider.started.wait()
    await harness.updater.stop()

    assert harness.updater.running is False
    task = harness.service.update_task
    assert task is not None
    await task
    assert harness.runs[-1].automatic is True


async def test_the_schedule_never_promises_a_run_inside_the_grace(
    database: Database, live: LiveStore, registry: SourceRegistry, isolated_data_dir: Path
) -> None:
    clock = Clock(T0)
    service = MetadataService(
        database=database, live=live, data_dir=isolated_data_dir, registry=registry, clock=clock
    )
    registry.register("mictronics", InMemoryMetadataProvider([RECORD_A]))
    await service.start_update().task
    clock.advance(60 * DAY_MS)  # long overdue
    updater = MetadataAutoUpdater(
        service=service,
        interval_days=lambda: 30,
        data_dir=isolated_data_dir,
        clock=clock,
        grace_s=1800,
    )
    await updater.start()
    try:
        (entry,) = updater.schedule(await service.statuses())
    finally:
        await updater.stop()

    assert entry.next_ms == clock.now_ms + 1800 * 1000
