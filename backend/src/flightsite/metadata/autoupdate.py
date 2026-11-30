"""Scheduled metadata updates (SPEC §27 owner amendment of 2026-11-30, ADR-0021).

The owner, verbatim: *"I want metadata sources to be automatically updated
every 30 days."* This module is that, and nothing more: the same import the
"Update Aircraft Metadata" button runs, started by a clock instead of a click.

Two halves, deliberately separable:

* :func:`next_due_ms` / :func:`plan_auto_update` — the **decision**, a pure
  function of the stored ``metadata_sources`` rows, the configured interval and
  the time. Everything ADR-0021 rules on (interval, never-succeeded sources,
  back-off, escalation) lives here, so the tests can state it as a table.
* :class:`MetadataAutoUpdater` — the **clock**: a 30-minute startup grace, then
  an hourly tick that asks the decision what is due and hands the due sources
  to :meth:`~flightsite.metadata.service.MetadataService.start_update` as one
  run. That is the service's single-flight entrypoint, the same one the
  Settings button goes through, so a scheduled run and a manual one can never
  overlap.

The rules, in the order the decision applies them:

1. ``metadata.auto_update_days`` of ``0`` means off. It is read on every tick
   (and by the status endpoint), never captured, so a change applies on save.
2. A source that has **never succeeded** is never run automatically: the first
   import of every source stays a manual act (ADR-0021; Fable's ruling 21,
   confirmed by the owner on 2026-11-30). Nobody gets a 300 MB download
   they did not ask for on an install that has never imported anything.
3. Otherwise a source is due ``interval`` after its ``last_success_ms``. Per
   source, not per run: a manual run that refreshed only some sources resets
   only their clocks, and one scheduled run takes every source due at that
   tick.
4. A source whose last attempt did not succeed (``last_attempt_ms`` newer than
   ``last_success_ms``) waits out a back-off from that attempt before it is
   tried again: 24 h for the first week it is overdue, then 7 days. Keyed on
   ``last_attempt_ms`` because the importer writes it when an attempt
   *starts* — so an attempt that took the process down with it (an OOM on a
   Pi mid-download) still counts, and a restart loop cannot turn into a
   download loop.
5. Once any source is due, every other source that would fall due within
   :data:`COALESCE_HORIZON_MS` (24 h) — and whose newest attempt succeeded,
   so it is in no back-off — runs with it. Without this, "one run" would not
   survive its first cycle: the importer stamps each source's
   ``last_success_ms`` with that source's own start time, so sources imported
   together fall due minutes apart and would split across successive ticks.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

import structlog

from flightsite.db import utc_now_ms
from flightsite.metadata.importer import ClockFn
from flightsite.metadata.registry import SourceStatusRecord
from flightsite.metadata.service import MetadataService

logger = structlog.get_logger(__name__)

_MS_PER_HOUR: Final = 3_600_000
_MS_PER_DAY: Final = 24 * _MS_PER_HOUR

#: ``metadata.auto_update_days``: the default, and the bounds of a non-zero
#: value. :class:`~flightsite.config.models.MetadataSettings` spells the same
#: numbers as literals (it cannot import this module); a test asserts they agree.
DEFAULT_AUTO_UPDATE_DAYS: Final = 30
MIN_AUTO_UPDATE_DAYS: Final = 7
MAX_AUTO_UPDATE_DAYS: Final = 365

#: How long after startup the first tick waits. An upgrade or a restart is
#: the moment the owner is watching the Pi come back; a 300 MB download
#: starting under them would slow exactly that.
STARTUP_GRACE_S: Final = 30 * 60

#: How often the updater asks what is due. An hour is nothing against a
#: 30-day interval and keeps an idle tick to one small read an hour.
TICK_INTERVAL_S: Final = 60 * 60

#: Back-off after a failed (or interrupted) attempt, and the longer one a
#: source moves to once it has been overdue for :data:`ESCALATE_AFTER_MS`.
RETRY_BACKOFF_MS: Final = _MS_PER_DAY
ESCALATED_BACKOFF_MS: Final = 7 * _MS_PER_DAY
ESCALATE_AFTER_MS: Final = 7 * _MS_PER_DAY

#: Free bytes the data volume must have before a *scheduled* run starts.
#: An import stages a second copy of the source's rows beside the live ones
#: and the swap grows the WAL by about that much again, on top of the download
#: itself (ADR-0021 "Unattended risks"). 2 GiB covers the largest source
#: (Mictronics, ~620k airframes, a few hundred MB through the pipeline) with
#: room to spare on a Pi's SD card. A manual run is not guarded: the owner is
#: there to see it fail.
MIN_FREE_BYTES: Final = 2 * 1024**3

#: After a skipped run is recorded in the Activity feed, how long before
#: another skip is recorded. The guard is re-checked every tick; the feed is
#: not told about it every hour.
SKIP_NOTICE_INTERVAL_MS: Final = _MS_PER_DAY

#: Once a source is due, sources falling due within this horizon join its run
#: (rule 5 above), so sources imported together stay together.
COALESCE_HORIZON_MS: Final = _MS_PER_DAY

#: Reads the configured interval in days, live.
IntervalFn = Callable[[], int]
#: Free bytes on the filesystem holding a directory, or ``None`` if unknown.
FreeSpaceFn = Callable[[Path], int | None]


def _free_space(directory: Path) -> int | None:
    try:
        return shutil.disk_usage(directory).free
    except OSError:
        return None


def next_due_ms(record: SourceStatusRecord, *, interval_days: int) -> int | None:
    """When ``record``'s source is next due an automatic update, or ``None``.

    ``None`` means never automatically: automatic updates are off
    (``interval_days`` is ``0``) or the source has never succeeded. The
    result can be in the past — that is a source already due.
    """
    if interval_days <= 0 or record.last_success_ms is None:
        return None
    due_ms = record.last_success_ms + interval_days * _MS_PER_DAY
    attempt_ms = record.last_attempt_ms
    if attempt_ms is not None and attempt_ms > record.last_success_ms:
        # The newest attempt did not succeed: it failed, or it never finished.
        overdue_ms = attempt_ms - due_ms
        backoff_ms = ESCALATED_BACKOFF_MS if overdue_ms >= ESCALATE_AFTER_MS else RETRY_BACKOFF_MS
        due_ms = max(due_ms, attempt_ms + backoff_ms)
    return due_ms


@dataclass(frozen=True, slots=True)
class SourceSchedule:
    """One source's place in the automatic-update schedule."""

    source: str
    #: When it is next due (see :func:`next_due_ms`); ``None`` = never automatically.
    next_ms: int | None
    #: Due now: ``next_ms`` has passed and the source is not already running.
    due: bool


def plan_auto_update(
    statuses: Iterable[SourceStatusRecord],
    *,
    registered: Iterable[str],
    interval_days: int,
    now_ms: int,
) -> tuple[SourceSchedule, ...]:
    """The schedule for every registered source, in ``statuses`` order.

    A stored row for a source this build no longer registers is left out: there
    is nothing to run it with. ``next_ms`` is each source's own due time; a
    source can run earlier than that when it is coalesced into another's run
    (rule 5 in the module docstring).
    """
    names = frozenset(registered)
    rows: list[tuple[SourceStatusRecord, int | None]] = [
        (record, next_due_ms(record, interval_days=interval_days))
        for record in statuses
        if record.source in names
    ]
    any_due = any(
        next_ms is not None and now_ms >= next_ms and not record.run.running
        for record, next_ms in rows
    )
    plan: list[SourceSchedule] = []
    for record, next_ms in rows:
        due = (
            any_due
            and next_ms is not None
            and not record.run.running
            and (
                now_ms >= next_ms or (_settled(record) and next_ms - now_ms <= COALESCE_HORIZON_MS)
            )
        )
        plan.append(SourceSchedule(source=record.source, next_ms=next_ms, due=due))
    return tuple(plan)


def _settled(record: SourceStatusRecord) -> bool:
    """True when the source's newest attempt succeeded — it is in no back-off."""
    return record.last_attempt_ms is None or (
        record.last_success_ms is not None and record.last_attempt_ms <= record.last_success_ms
    )


class TickOutcome(StrEnum):
    """What one tick did — returned for tests and logged for operators."""

    OFF = "off"
    NOTHING_DUE = "nothing_due"
    BUSY = "busy"
    SKIPPED_LOW_DISK = "skipped_low_disk"
    STARTED = "started"


class MetadataAutoUpdater:
    """The clock behind scheduled metadata updates.

    Started by the lifespan hook only on a healthy schema and never in demo
    mode (ADR-0021): it reads ``metadata_sources``, which a failed migration
    may not have created, and a demo has no business downloading anything.

    Args:
        service: the metadata service whose single-flight run it starts.
        interval_days: reads ``metadata.auto_update_days`` — live, every tick.
        data_dir: the data volume the free-space guard measures.
        clock: UTC epoch milliseconds, injected for tests.
        free_space: free bytes under a directory, injected for tests.
        grace_s: delay before the first tick.
        tick_s: delay between ticks.
        min_free_bytes: the free-space guard's threshold.
    """

    __slots__ = (
        "_clock",
        "_data_dir",
        "_free_space",
        "_grace_s",
        "_interval_days",
        "_min_free_bytes",
        "_not_before_ms",
        "_service",
        "_skip_notice_until_ms",
        "_task",
        "_tick_s",
    )

    def __init__(
        self,
        *,
        service: MetadataService,
        interval_days: IntervalFn,
        data_dir: Path,
        clock: ClockFn = utc_now_ms,
        free_space: FreeSpaceFn = _free_space,
        grace_s: float = STARTUP_GRACE_S,
        tick_s: float = TICK_INTERVAL_S,
        min_free_bytes: int = MIN_FREE_BYTES,
    ) -> None:
        self._service = service
        self._interval_days = interval_days
        self._data_dir = Path(data_dir)
        self._clock = clock
        self._free_space = free_space
        self._grace_s = grace_s
        self._tick_s = tick_s
        self._min_free_bytes = min_free_bytes
        self._task: asyncio.Task[None] | None = None
        self._not_before_ms: int | None = None
        self._skip_notice_until_ms = 0

    @property
    def running(self) -> bool:
        """True between :meth:`start` and :meth:`stop`."""
        return self._task is not None and not self._task.done()

    def interval_days(self) -> int:
        """The configured interval, read now; ``0`` = off."""
        return self._interval_days()

    async def start(self) -> None:
        """Start the tick loop. Idempotent."""
        if self.running:
            return
        self._not_before_ms = self._clock() + int(self._grace_s * 1000)
        self._task = asyncio.create_task(self._loop(), name="metadata-auto-update")
        logger.info(
            "metadata_auto_update_started",
            interval_days=self._interval_days(),
            grace_s=self._grace_s,
        )

    async def stop(self) -> None:
        """Stop the tick loop. Idempotent, and safe before start.

        Only the loop: a run it started is the service's, and the service's
        :meth:`~flightsite.metadata.service.MetadataService.cancel_update` is
        what shutdown calls for that.
        """
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    def schedule(self, statuses: Iterable[SourceStatusRecord]) -> tuple[SourceSchedule, ...]:
        """The current schedule over ``statuses``, for ``GET /metadata/status``.

        Each ``next_ms`` is moved past the startup grace when it falls inside
        it, because that is the earliest a run can actually start; the hourly
        tick means it starts within the hour after that.
        """
        plan = plan_auto_update(
            statuses,
            registered=self._service.registry.names,
            interval_days=self._interval_days(),
            now_ms=self._clock(),
        )
        floor = self._not_before_ms
        if floor is None:
            return plan
        return tuple(
            entry
            if entry.next_ms is None or entry.next_ms >= floor
            else SourceSchedule(source=entry.source, next_ms=floor, due=entry.due)
            for entry in plan
        )

    async def tick(self) -> TickOutcome:
        """Decide once, and start a run of every due source if there are any."""
        interval_days = self._interval_days()
        if interval_days <= 0:
            return TickOutcome.OFF
        if self._service.updating:
            # A run is already in flight — manual or an earlier tick's. Its
            # sources' rows change when it ends; the next tick decides afresh.
            return TickOutcome.BUSY
        now_ms = self._clock()
        plan = plan_auto_update(
            await self._service.statuses(),
            registered=self._service.registry.names,
            interval_days=interval_days,
            now_ms=now_ms,
        )
        due = tuple(entry.source for entry in plan if entry.due)
        if not due:
            return TickOutcome.NOTHING_DUE

        free = self._free_space(self._data_dir)
        if free is not None and free < self._min_free_bytes:
            reason = (
                f"Automatic update skipped: {_gib(free)} free on the data volume, "
                f"at least {_gib(self._min_free_bytes)} needed"
            )
            # Warn (and tell the feed) once a day, not every tick: an hourly
            # warning would crowd the diagnostics error ring for as long as
            # the disk stays full. Ticks in between log at debug.
            notify = now_ms >= self._skip_notice_until_ms
            log = logger.warning if notify else logger.debug
            log(
                "metadata_auto_update_skipped",
                reason="low_disk",
                free_bytes=free,
                required_bytes=self._min_free_bytes,
                sources=list(due),
            )
            if notify:
                self._skip_notice_until_ms = now_ms + SKIP_NOTICE_INTERVAL_MS
                await self._service.record_skipped(due, reason=reason)
            return TickOutcome.SKIPPED_LOW_DISK

        ticket = self._service.start_update(due, automatic=True)
        return TickOutcome.STARTED if ticket.started else TickOutcome.BUSY

    async def _loop(self) -> None:
        await asyncio.sleep(self._grace_s)
        while True:
            try:
                outcome = await self.tick()
                logger.debug("metadata_auto_update_tick", outcome=outcome.value)
            except Exception as exc:
                # A tick that fails (a locked read, a bug) must not end the
                # schedule; the next tick decides afresh.
                logger.error(
                    "metadata_auto_update_tick_failed",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            await asyncio.sleep(self._tick_s)


def _gib(value: int) -> str:
    return f"{value / 1024**3:.1f} GiB"


__all__ = [
    "COALESCE_HORIZON_MS",
    "DEFAULT_AUTO_UPDATE_DAYS",
    "ESCALATED_BACKOFF_MS",
    "ESCALATE_AFTER_MS",
    "MAX_AUTO_UPDATE_DAYS",
    "MIN_AUTO_UPDATE_DAYS",
    "MIN_FREE_BYTES",
    "RETRY_BACKOFF_MS",
    "STARTUP_GRACE_S",
    "TICK_INTERVAL_S",
    "MetadataAutoUpdater",
    "SourceSchedule",
    "TickOutcome",
    "next_due_ms",
    "plan_auto_update",
]
