"""The read side: ``docs/API.md`` §3.7's seven endpoints, as SQL.

Every query here runs on the request path through
:meth:`~flightsite.db.engine.Database.read_session` (ADR-0001), so none of it
can become a second writer and none of it blocks the persistence worker. The
maintenance side — what keeps the rows these queries read correct — is
:mod:`flightsite.analytics.repository` and :mod:`flightsite.analytics.service`.

Rollups first, sightings only where they must be
------------------------------------------------

The rollup tables exist so a year of analytics is a few hundred row reads
instead of an aggregate over a million sightings, and these queries use them
wherever the figure is *derivable* from them. Two classes of figure are not:

* **Distinct-aircraft counts over a multi-day window.** ``daily_stats`` records
  how many distinct airframes each day saw; summing that across seven days
  counts an aircraft heard on three of them three times. So a windowed
  "unique aircraft" is a real ``COUNT(DISTINCT aircraft_id)`` over
  ``ix_sightings_started``, which is the range scan ``docs/DATA_MODEL.md`` §6.5
  sizes at *"≤ ~45k rows for a 30-day window on a busy receiver"*.
* **Per-airframe rankings.** §6.5 states outright that "most frequently seen
  aircraft" is deliberately not rolled up per (day, aircraft): it is a
  ``GROUP BY aircraft_id`` over the same index.

The whole-history shortcut
--------------------------

§6.5 also names the escape hatch for the one window where those scans would be
a million rows: *"the Since-T0 variant reads ``aircraft.sighting_count``"*. A
window that provably covers every observation this receiver has ever made
(:attr:`~flightsite.analytics.bucketing.Window.whole_history`) needs no scan at
all — one row per airframe already carries its lifetime totals, and one row per
type designator already carries the since-T0 type figures. Every query that has
such a form takes it, keyed on that one flag and on nothing else, so the
``t0`` preset is the *cheapest* preset rather than the most expensive.

Day granularity of the rollup-derived figures
----------------------------------------------

The five presets all begin at a receiver-local midnight, so summing whole days
of rollup over the days a preset touches is exact to the instant. An explicit
``from``/``to`` that begins or ends mid-day is different: the rollup-derived
figures then cover the whole local days the window touches. Every response
therefore carries the window it actually used — bounds *and* day range — rather
than leaving the client to assume.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from flightsite.activity.model import ActivityEventType
from flightsite.analytics.bucketing import Window, day_bounds_ms, day_start_ms, local_hour
from flightsite.db import (
    ActivityEvent,
    Aircraft,
    AircraftClassification,
    AircraftMetadataResolved,
    DailyOperatorStats,
    DailyStats,
    DailyTypeStats,
    Database,
    OperatorGroup,
    ReceiverMetricDaily,
    ReceiverMetricHourly,
    Sighting,
    TypeStats,
)

#: Default rows in a "top N" list, and the cap on the ``limit`` parameter.
#: A leaderboard, not a paginated table — ``docs/API.md`` §2.4's list envelope
#: belongs to endpoints a client scrolls, and none of §3.7's do.
DEFAULT_TOP_LIMIT: Final = 10
MAX_TOP_LIMIT: Final = 100

#: Lifetime sighting count at or below which an airframe reads as *locally
#: rare* (SPEC §44's "seen fewer than N times", from this receiver's point of
#: view). Two rather than one so a single repeat visit does not immediately
#: stop an airframe being notable.
DEFAULT_RARE_MAX_SIGHTINGS: Final = 2

#: Airframes at or below which a type designator reads as locally rare.
DEFAULT_RARE_MAX_TYPE_AIRCRAFT: Final = 2

#: Sort keys of the two "what a window held" lists (slice 100), and the one
#: both default to: the busiest first.
DEFAULT_SEEN_SORT: Final = "sightings"
SEEN_AIRCRAFT_SORTS: Final = (
    "sightings",
    "registration",
    "type",
    "operator",
    "first_seen",
    "last_seen",
)
SEEN_TYPE_SORTS: Final = ("sightings", "type", "aircraft", "first_seen", "last_seen")

_MS_PER_HOUR: Final = 3_600_000

#: How far before a day's first hour a sighting may have started and still be
#: counted as overlapping it (:meth:`AnalyticsQueries.hourly`). A sighting
#: closes after ten quiet minutes, so one that has run for a whole day is not
#: a thing that happens; the bound exists to keep the read an index range over
#: ``ix_sightings_started`` rather than a scan of every sighting before the day.
_HOURLY_SIGHTING_LOOKBACK_MS: Final = 24 * _MS_PER_HOUR

#: SPEC §59's "new milestones/records" — the ``activity_events`` types that
#: are, per :mod:`flightsite.activity.model`, either a milestone (fires once)
#: or a rolling record (can be beaten), as opposed to a routine operational
#: event (``metadata_updated``, ``receiver_offline``/``restored``) or a
#: phase-6 alert event neither word describes.
MILESTONE_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        ActivityEventType.FIRST_EVER_AIRCRAFT.value,
        ActivityEventType.NEW_TYPE.value,
        ActivityEventType.RANGE_RECORD.value,
        ActivityEventType.RECEIVER_RECORD.value,
        ActivityEventType.MILESTONE.value,
    }
)


@dataclass(frozen=True, slots=True)
class DailyRow:
    """One day of the ``GET /analytics/daily`` series.

    **A rollup-derived figure is ``None`` until the rollup exists.** The
    rollup pipeline has real latency — the flush pass runs every 30 s and only
    for days something touched — and a day it has not folded yet is not a day
    with no traffic. Zero-filling the gap was defended as "the zero is the
    measurement", and for a quiet Tuesday it is; for the first minute of an
    install it is a fabrication, and the review found a young install
    reporting "0 aircraft, 0 sightings" as fact over traffic it was watching
    arrive (issue #205, finding R3-02). :attr:`complete` says which of the two
    a reader is looking at, and every figure it governs is ``None`` when it is
    ``False``, so a client that ignores the flag still cannot print a zero
    that was never measured.
    """

    day: str
    #: True when ``daily_stats`` holds a row for this day — the counts below
    #: are a measurement. False means "not computed yet", and they are all
    #: ``None``.
    complete: bool = False
    unique_aircraft: int | None = None
    #: Airframes first ever heard on this day. Derived live from
    #: ``aircraft.first_seen_ms`` rather than from the rollup (see
    #: :meth:`AnalyticsQueries._new_aircraft_by_day`), so it is the one count
    #: here that is always a measurement, whatever :attr:`complete` says.
    new_aircraft: int = 0
    sightings: int | None = None
    interesting: int | None = None
    military: int | None = None
    government: int | None = None
    law_enforcement: int | None = None
    max_range_nm: float | None = None
    busiest_hour: int | None = None
    #: Slice 033's receiver activity for the same local day (§6.2), or ``None``
    #: where that slice recorded none — a day before metrics existed, or one
    #: the receiver was off for.
    messages_total: int | None = None
    positions_total: int | None = None
    aircraft_max: int | None = None
    receiver_max_range_nm: float | None = None


@dataclass(frozen=True, slots=True)
class Summary:
    """SPEC §59's at-a-glance block, resolved over a window.

    Unlike :class:`DailyRow`, the figures here stay numbers when a day of the
    window has no rollup yet: a total over seven days of which six are folded
    is a real total, and blanking the card would hide six days of history to
    describe one. :attr:`complete` is what says so — ``False`` means at least
    one day in the window is still pending and the sums below are over the
    rest (issue #205, finding R3-02).
    """

    #: True when every day in the window has a ``daily_stats`` row.
    complete: bool = False
    unique_aircraft: int = 0
    new_aircraft: int = 0
    sightings: int = 0
    interesting: int = 0
    military: int = 0
    government: int = 0
    law_enforcement: int = 0
    max_range_nm: float | None = None
    busiest_hour: int | None = None
    #: Where ``busiest_hour`` came from: ``daily_stats`` for a closed day,
    #: ``receiver_metrics_hourly`` for the day still in progress (§6.5's dual
    #: source), or ``None`` when neither could answer.
    busiest_hour_source: str | None = None
    first_sighting_ms: int | None = None
    last_sighting_ms: int | None = None
    #: Count of ``activity_events`` rows in :data:`MILESTONE_EVENT_TYPES`
    #: whose ``ts_ms`` falls inside the window (SPEC §59's "new milestones/
    #: records"). Not derivable from the rollups — milestones and records are
    #: activity-feed facts, not per-sighting ones — so this is its own count.
    new_milestones: int = 0


@dataclass(frozen=True, slots=True)
class AircraftRank:
    """One row of ``GET /analytics/top-aircraft``."""

    icao24: str
    sightings: int
    first_seen_ms: int
    last_seen_ms: int
    registration: str | None = None
    type_code: str | None = None
    model: str | None = None
    operator_name: str | None = None
    #: The registry owner (FAA, where released) — who holds the airframe when
    #: no operator is known; a leasing trust as often as an airline.
    owner: str | None = None
    operator_group: str | None = None
    mission_category: str | None = None
    military: bool = False
    government: bool = False
    law_enforcement: bool = False
    max_range_nm: float | None = None


@dataclass(frozen=True, slots=True)
class GroupRank:
    """One row of ``GET /analytics/top-types`` or ``/top-operators``."""

    key: str
    label: str | None
    sightings: int
    unique_aircraft: int
    days_seen: int
    first_seen_ms: int | None = None
    last_seen_ms: int | None = None
    #: The long form behind a type designator's shorthand — ``Boeing 737-800``
    #: for ``B738`` — derived from the imported metadata (see
    #: :meth:`AnalyticsQueries.top_types`). Always ``None`` for an operator
    #: group, whose ``label`` is already the readable form.
    description: str | None = None


@dataclass(frozen=True, slots=True)
class WindowCounts:
    """The four figures the Sightings page heads a window with (slice 098).

    All four are live reads — no rollup stands between a sighting being
    recorded and its being counted here — so the line agrees with the log
    beneath it to the second.
    """

    sightings: int = 0
    unique_aircraft: int = 0
    #: Distinct ICAO type designators among the window's aircraft. An airframe
    #: no registry gives a type is counted in ``unique_aircraft`` and in no type.
    unique_types: int = 0
    #: Airframes whose first-ever observation falls inside the window.
    new_aircraft: int = 0


@dataclass(frozen=True, slots=True)
class TypeSeen:
    """One ICAO type designator heard in a window (slice 098)."""

    type_code: str
    #: Sightings of the type that started inside the window.
    sightings: int
    #: Distinct airframes of the type with such a sighting.
    unique_aircraft: int
    #: The receiver's first-ever observation of any airframe of the type.
    first_seen_ms: int
    #: The latest sighting start of the type inside the window.
    last_seen_ms: int
    #: True when that first-ever observation falls inside the window — a type
    #: this receiver had never heard before it.
    new: bool = False
    #: The long form behind the designator, as on :class:`GroupRank`.
    description: str | None = None


#: How each :data:`SEEN_TYPE_SORTS` key orders a :class:`TypeSeen`.
_SEEN_TYPE_KEYS: Final[dict[str, Any]] = {
    "sightings": lambda row: row.sightings,
    # What the row leads with: the name in words, else the designator.
    "type": lambda row: (row.description or row.type_code).casefold(),
    "aircraft": lambda row: row.unique_aircraft,
    "first_seen": lambda row: row.first_seen_ms,
    "last_seen": lambda row: row.last_seen_ms,
}


@dataclass(frozen=True, slots=True)
class HourlyRow:
    """One UTC-hour bucket of ``GET /analytics/hourly`` (slice 097).

    The traffic counts are live reads over ``sightings`` and are therefore
    real numbers for every hour that has begun — a zero is a measurement —
    and ``None`` only for an hour still in the future. The receiver figures
    come from slice 033's ``receiver_metrics_hourly`` and are ``None`` where
    that table has no row: before recording started, or an hour the receiver
    was not running.
    """

    hour_start_ms: int
    #: The receiver-local hour the bucket begins in, ``0``-``23``.
    hour: int
    #: Sightings that *started* in the hour, so a day's buckets sum to its
    #: sighting count.
    sightings: int | None = None
    #: Distinct airframes with a sighting overlapping the hour — "aircraft
    #: heard this hour". Not additive across hours: an aircraft overhead from
    #: 09:50 to 10:10 is one aircraft in each.
    unique_aircraft: int | None = None
    #: Sightings that started in the hour whose airframe is classified
    #: military / government / law enforcement — the per-hour form of the
    #: daily row's figures of the same names (slice 099). Like ``sightings``,
    #: a real number for every hour that has begun.
    military: int | None = None
    government: int | None = None
    law_enforcement: int | None = None
    #: Airframes whose first-ever observation fell in the hour; a day's
    #: buckets sum to its "never seen before" count.
    new_aircraft: int | None = None
    messages: int | None = None
    positions: int | None = None
    max_range_nm: float | None = None


@dataclass(frozen=True, slots=True)
class RareType:
    """One locally rare type designator."""

    type_code: str
    unique_aircraft: int
    total_sightings: int
    first_seen_ms: int
    last_seen_ms: int
    #: The long form behind the designator, derived exactly as
    #: :attr:`GroupRank.description` is; ``None`` when no imported airframe of
    #: the type carries a model (slice 097).
    description: str | None = None


@dataclass(frozen=True, slots=True)
class Rarity:
    """``GET /analytics/rarity`` — never-seen-before counts and rare lists."""

    never_seen_before: int = 0
    rare_aircraft: tuple[AircraftRank, ...] = ()
    rare_types: tuple[RareType, ...] = ()
    rare_max_sightings: int = DEFAULT_RARE_MAX_SIGHTINGS
    rare_max_type_aircraft: int = DEFAULT_RARE_MAX_TYPE_AIRCRAFT


@dataclass(frozen=True, slots=True)
class ClassificationActivity:
    """``GET /analytics/classification-activity`` — SPEC §58's mil/gov/police view."""

    #: True when every day in the window has a rollup row; see
    #: :class:`Summary` for why the totals are still totals when it is False.
    complete: bool = False
    military: int = 0
    government: int = 0
    law_enforcement: int = 0
    interesting: int = 0
    series: tuple[DailyRow, ...] = field(default_factory=tuple)


#: The metadata/classification columns every airframe payload carries.
_AIRFRAME_COLUMNS: Final[tuple[Any, ...]] = (
    Aircraft.icao24,
    Aircraft.first_seen_ms,
    Aircraft.last_seen_ms,
    Aircraft.max_range_nm,
    AircraftMetadataResolved.registration,
    AircraftMetadataResolved.type_code,
    AircraftMetadataResolved.model,
    AircraftMetadataResolved.operator_name,
    AircraftMetadataResolved.owner,
    OperatorGroup.name.label("operator_group"),
    AircraftClassification.mission_category,
    AircraftClassification.military,
    AircraftClassification.government,
    AircraftClassification.law_enforcement,
)


def _airframe_join(statement: Select[Any]) -> Select[Any]:
    """LEFT JOIN an ``aircraft``-driven select to metadata and classification.

    LEFT rather than inner throughout: an airframe no metadata source has ever
    heard of is still one this receiver saw, and dropping it from its own
    history would be wrong (``docs/API.md`` §2.7).
    """
    return (
        statement.outerjoin(
            AircraftMetadataResolved, AircraftMetadataResolved.icao24 == Aircraft.icao24
        )
        .outerjoin(OperatorGroup, OperatorGroup.id == AircraftMetadataResolved.operator_group_id)
        .outerjoin(AircraftClassification, AircraftClassification.icao24 == Aircraft.icao24)
    )


def _total(values: Iterable[int | None]) -> int:
    """Sum the days that have been rolled up, ignoring the ones that have not.

    A window total is not blanked because one of its days is still pending —
    see :class:`Summary`. The ``complete`` flag beside it is what says the sum
    is over part of the window.
    """
    return sum(value for value in values if value is not None)


def _complete(rows: Sequence[DailyRow]) -> bool:
    """True when every day in a non-empty series has been rolled up."""
    return bool(rows) and all(row.complete for row in rows)


def _rank(row: Any, sightings: int) -> AircraftRank:
    return AircraftRank(
        icao24=str(row.icao24),
        sightings=sightings,
        first_seen_ms=int(row.first_seen_ms),
        last_seen_ms=int(row.last_seen_ms),
        registration=row.registration,
        type_code=row.type_code,
        model=row.model,
        operator_name=row.operator_name,
        owner=row.owner,
        operator_group=row.operator_group,
        mission_category=row.mission_category,
        military=bool(row.military),
        government=bool(row.government),
        law_enforcement=bool(row.law_enforcement),
        max_range_nm=None if row.max_range_nm is None else float(row.max_range_nm),
    )


class AnalyticsQueries:
    """Serves ``docs/API.md`` §3.7 from the rollups, falling back to sightings.

    Args:
        database: the application database; every read takes a read session.
        timezone: the receiver's IANA zone, needed only to name the local hour
            of a slice-033 hourly bucket.
    """

    __slots__ = ("_database", "_zone")

    def __init__(self, database: Database, *, timezone: str = "UTC") -> None:
        self._database = database
        self._zone = ZoneInfo(timezone)

    # ---------------------------------------------------------------- daily

    async def daily(self, window: Window) -> tuple[DailyRow, ...]:
        """Per-day counts for the window, joined to slice 033's receiver totals.

        Every day in the window gets a row, including days with no traffic:
        a chart of "aircraft per day" with holes in it would read as missing
        data rather than as a quiet Tuesday, and a rebuilt day's zero *is* the
        measurement. A day that has not been rebuilt at all is the other case
        entirely, and its row says so — see :class:`DailyRow`.
        """
        days = window.days
        if not days:
            return ()
        async with self._database.read_session() as session:
            rollups = {
                str(row.day): row
                for row in (
                    await session.scalars(select(DailyStats).where(DailyStats.day.in_(days)))
                ).all()
            }
            receiver = {
                str(row.day): row
                for row in (
                    await session.scalars(
                        select(ReceiverMetricDaily).where(ReceiverMetricDaily.day.in_(days))
                    )
                ).all()
            }
            new_aircraft = await self._new_aircraft_by_day(session, window, days)
        return tuple(
            self._daily_row(day, rollups.get(day), receiver.get(day), new_aircraft.get(day, 0))
            for day in days
        )

    async def _new_aircraft_by_day(
        self, session: AsyncSession, window: Window, days: Sequence[str]
    ) -> dict[str, int]:
        """Airframes first ever heard on each day of the window.

        One definition of *never seen before*, and this is it (issue #205,
        finding R3-03): an airframe whose ``aircraft.first_seen_ms`` falls
        inside the window, attributed to the receiver-local day that instant
        fell in. ``GET /analytics/rarity`` counts exactly this predicate over
        exactly these bounds, so the "Never seen before" card and the "Locally
        rare" card beside it cannot print different numbers for one quantity —
        the page previously said ``0`` and ``99`` in the same breath, because
        one read the rollup and the other read ``aircraft``.

        ``daily_stats.new_aircraft`` holds the same figure and is left where
        it is (``docs/DATA_MODEL.md`` §6.5), but it is not what is served:
        this form is exact for an explicit window that begins mid-day, and it
        answers before the day's rollup has been computed at all.

        The cost is one range scan of ``ix_aircraft_first_seen`` bounded by
        the airframes *first heard* inside the window — for ``t0`` that is
        every airframe the receiver has ever heard, the same order as the
        whole-history ``COUNT(*)`` in :meth:`unique_aircraft`. The day
        boundaries are computed once and the sorted values walked against
        them, so no row costs a zone conversion of its own.
        """
        values = (
            await session.scalars(
                select(Aircraft.first_seen_ms)
                .where(
                    Aircraft.first_seen_ms >= window.start_ms,
                    Aircraft.first_seen_ms < window.end_ms,
                )
                .order_by(Aircraft.first_seen_ms)
            )
        ).all()
        counts = dict.fromkeys(days, 0)
        starts = [day_start_ms(day, self._zone) for day in days]
        index = 0
        for value in values:
            while index + 1 < len(starts) and value >= starts[index + 1]:
                index += 1
            counts[days[index]] += 1
        return counts

    @staticmethod
    def _daily_row(day: str, rollup: Any, receiver: Any, new_aircraft: int) -> DailyRow:
        base = (
            DailyRow(day=day, new_aircraft=new_aircraft)
            if rollup is None
            else DailyRow(
                day=day,
                complete=True,
                unique_aircraft=int(rollup.unique_aircraft),
                new_aircraft=new_aircraft,
                sightings=int(rollup.sightings),
                interesting=int(rollup.interesting),
                military=int(rollup.military),
                government=int(rollup.government),
                law_enforcement=int(rollup.law_enforcement),
                max_range_nm=None if rollup.max_range_nm is None else float(rollup.max_range_nm),
                busiest_hour=rollup.busiest_hour,
            )
        )
        if receiver is None:
            return base
        return replace(
            base,
            messages_total=receiver.messages_total,
            positions_total=receiver.positions_total,
            aircraft_max=receiver.aircraft_max,
            receiver_max_range_nm=receiver.max_range_nm,
        )

    async def classification_activity(self, window: Window) -> ClassificationActivity:
        """Military / government / police activity over time (SPEC §58)."""
        series = await self.daily(window)
        return ClassificationActivity(
            complete=_complete(series),
            military=_total(row.military for row in series),
            government=_total(row.government for row in series),
            law_enforcement=_total(row.law_enforcement for row in series),
            interesting=_total(row.interesting for row in series),
            series=series,
        )

    # -------------------------------------------------------------- summary

    async def summary(self, window: Window) -> Summary:
        """SPEC §59's block over the window.

        ``unique_aircraft`` is a true distinct count — see the module docstring
        for why it cannot be summed out of the rollups — and takes the
        whole-history shortcut when the window allows it. Everything else is a
        sum or a maximum over the window's ``daily_stats`` rows, which are
        exactly the figures §6.5 stores because they *are* summable.
        """
        rows = await self.daily(window)
        unique = await self.unique_aircraft(window)
        busiest, source = await self._busiest_hour(window, rows)
        span = await self._sighting_span(window)
        milestones = await self.new_milestones(window)
        return Summary(
            complete=_complete(rows),
            unique_aircraft=unique,
            new_aircraft=sum(row.new_aircraft for row in rows),
            sightings=_total(row.sightings for row in rows),
            interesting=_total(row.interesting for row in rows),
            military=_total(row.military for row in rows),
            government=_total(row.government for row in rows),
            law_enforcement=_total(row.law_enforcement for row in rows),
            max_range_nm=max(
                (row.max_range_nm for row in rows if row.max_range_nm is not None), default=None
            ),
            busiest_hour=busiest,
            busiest_hour_source=source,
            first_sighting_ms=span[0],
            last_sighting_ms=span[1],
            new_milestones=milestones,
        )

    async def new_milestones(self, window: Window) -> int:
        """Count of §59's "new milestones/records" struck inside the window.

        A plain count over ``activity_events`` — the milestone/record vocabulary
        is small and the table is not the write-heavy one, so this needs no
        rollup of its own, unlike ``unique_aircraft``'s multi-day case.
        """
        if window.empty:
            return 0
        statement = (
            select(func.count())
            .select_from(ActivityEvent)
            .where(
                ActivityEvent.type.in_(MILESTONE_EVENT_TYPES),
                ActivityEvent.ts_ms >= window.start_ms,
                ActivityEvent.ts_ms < window.end_ms,
            )
        )
        async with self._database.read_session() as session:
            return int(await session.scalar(statement) or 0)

    async def unique_aircraft(self, window: Window) -> int:
        """Distinct airframes with a sighting that started inside the window.

        The whole-history form is ``COUNT(*) FROM aircraft``: a row there is by
        definition an airframe this receiver has heard at least once (SPEC
        §53), so no scan of ``sightings`` can find one it does not already have.
        """
        if window.empty:
            return 0
        async with self._database.read_session() as session:
            if window.whole_history:
                return int(await session.scalar(select(func.count()).select_from(Aircraft)) or 0)
            statement = select(func.count(func.distinct(Sighting.aircraft_id))).where(
                *self._range(window)
            )
            return int(await session.scalar(statement) or 0)

    async def _sighting_span(self, window: Window) -> tuple[int | None, int | None]:
        """First and last sighting start inside the window (SPEC §58's first/last seen)."""
        if window.empty:
            return None, None
        statement = select(func.min(Sighting.started_ms), func.max(Sighting.started_ms)).where(
            *self._range(window)
        )
        async with self._database.read_session() as session:
            first, last = (await session.execute(statement)).one()
        return (
            None if first is None else int(first),
            None if last is None else int(last),
        )

    async def _busiest_hour(
        self, window: Window, rows: Sequence[DailyRow]
    ) -> tuple[int | None, str | None]:
        """§6.5's dual-source busiest hour.

        A window whose last day has closed reads ``daily_stats.busiest_hour``,
        the finalized value. A window that includes the day still in progress
        cannot: that column is deliberately ``NULL`` until the day ends, so the
        in-progress day's busiest hour comes from slice 033's
        ``receiver_metrics_hourly`` instead — the hour of today whose peak
        simultaneous-aircraft count was highest.

        A multi-day window reports the busiest hour of its **most recent day**
        with an answer, which is what "busiest hour" means on a page showing a
        range: the hour of the day, not an hour of the range.
        """
        for row in reversed(rows):
            if row.busiest_hour is not None:
                return row.busiest_hour, "daily_stats"
        hour = await self._busiest_hour_today(window)
        return (hour, "receiver_metrics_hourly") if hour is not None else (None, None)

    async def _busiest_hour_today(self, window: Window) -> int | None:
        """The in-progress day's busiest hour, from slice 033's hourly table.

        ``receiver_metrics_hourly`` is keyed by **UTC** hour (§6.2), so the
        buckets considered are those that begin inside the window. In a zone
        whose offset is not a whole number of hours the bucket straddling local
        midnight is therefore excluded rather than attributed to a day it is
        only half inside — which is the honest reading of a bucket that spans
        two local days, and costs at most the first half hour of the day.
        """
        if window.empty:
            return None
        statement = (
            select(ReceiverMetricHourly.hour_start_ms, ReceiverMetricHourly.aircraft_max)
            .where(
                ReceiverMetricHourly.hour_start_ms >= window.start_ms,
                ReceiverMetricHourly.hour_start_ms < window.end_ms,
                ReceiverMetricHourly.aircraft_max.is_not(None),
            )
            .order_by(
                ReceiverMetricHourly.aircraft_max.desc(),
                ReceiverMetricHourly.hour_start_ms,
            )
            .limit(1)
        )
        async with self._database.read_session() as session:
            row = (await session.execute(statement)).first()
        if row is None:
            return None
        return local_hour(int(row[0]), self._zone)

    # ------------------------------------------------- what a window held

    async def window_counts(self, window: Window) -> WindowCounts:
        """Sightings, distinct aircraft, distinct types and new aircraft.

        The Sightings page's summary line (slice 098). Counted live rather
        than summed from ``daily_stats``: the page lists sightings as they are
        recorded, and a heading that trailed its own table by a rollup pass
        would be the first thing a reader noticed.

        The whole-history forms read ``aircraft`` alone — one row per airframe
        ever heard — instead of scanning every sighting.
        """
        if window.empty:
            return WindowCounts()
        typed = AircraftMetadataResolved.type_code.is_not(None)
        async with self._database.read_session() as session:
            sightings = int(
                await session.scalar(
                    select(func.count()).select_from(Sighting).where(*self._range(window))
                )
                or 0
            )
            if window.whole_history:
                types_statement = (
                    select(func.count(func.distinct(AircraftMetadataResolved.type_code)))
                    .select_from(Aircraft)
                    .join(
                        AircraftMetadataResolved,
                        AircraftMetadataResolved.icao24 == Aircraft.icao24,
                    )
                    .where(typed)
                )
            else:
                types_statement = (
                    select(func.count(func.distinct(AircraftMetadataResolved.type_code)))
                    .select_from(Sighting)
                    .join(Aircraft, Aircraft.id == Sighting.aircraft_id)
                    .join(
                        AircraftMetadataResolved,
                        AircraftMetadataResolved.icao24 == Aircraft.icao24,
                    )
                    .where(*self._range(window), typed)
                )
            unique_types = int(await session.scalar(types_statement) or 0)
            new_aircraft = int(
                await session.scalar(
                    select(func.count())
                    .select_from(Aircraft)
                    .where(
                        Aircraft.first_seen_ms >= window.start_ms,
                        Aircraft.first_seen_ms < window.end_ms,
                    )
                )
                or 0
            )
        return WindowCounts(
            sightings=sightings,
            unique_aircraft=await self.unique_aircraft(window),
            unique_types=unique_types,
            new_aircraft=new_aircraft,
        )

    async def aircraft_seen(
        self,
        window: Window,
        *,
        limit: int,
        offset: int = 0,
        type_code: str | None = None,
        sort: str = DEFAULT_SEEN_SORT,
        order: str = "desc",
        budget_s: float | None = None,
    ) -> tuple[tuple[AircraftRank, ...], int]:
        """Every distinct airframe heard in the window, most-sighted first.

        :meth:`top_aircraft` without its ceiling: a page of the list and the
        exact number of airframes in it, optionally narrowed to one type
        designator. Over the whole history this is the ``aircraft`` table
        itself — every discrete airframe this receiver has ever heard.

        Args:
            sort: one of :data:`SEEN_AIRCRAFT_SORTS` (validated by the caller).
                The text keys order by what the row displays: the registration
                or else the address; the model or else the designator; the
                operator or else the registered owner.
            order: ``"asc"`` or ``"desc"``. Unknown values sort last either way.
            budget_s: ADR-0020's read-statement budget in seconds, shared by
                every statement here; past it this raises
                :exc:`~flightsite.db.QueryBudgetExceeded`. ``None`` runs unbudgeted.

        Returns:
            ``(rows, total)``. ``sightings`` on each row is the count inside
            the window; the lifetime total for a whole-history window.
        """
        if window.empty or limit < 1:
            return (), 0
        metadata = AircraftMetadataResolved
        async with self._database.read_session(budget_s=budget_s) as session:
            if window.whole_history:
                sightings_column: Any = Aircraft.sighting_count
                base = select(Aircraft.id, sightings_column.label("sightings")).select_from(
                    Aircraft
                )
            else:
                counted = (
                    select(Sighting.aircraft_id, func.count().label("sightings"))
                    .where(*self._range(window))
                    .group_by(Sighting.aircraft_id)
                    .subquery()
                )
                sightings_column = counted.c.sightings
                base = (
                    select(Aircraft.id, sightings_column.label("sightings"))
                    .select_from(counted)
                    .join(Aircraft, Aircraft.id == counted.c.aircraft_id)
                )
            # LEFT: an airframe no registry describes is still in the list.
            base = base.outerjoin(metadata, metadata.icao24 == Aircraft.icao24)
            if type_code is not None:
                base = base.where(metadata.type_code == type_code)

            keys: dict[str, Any] = {
                "sightings": sightings_column,
                "registration": func.lower(func.coalesce(metadata.registration, Aircraft.icao24)),
                "type": func.lower(func.coalesce(metadata.model, metadata.type_code)),
                "operator": func.lower(func.coalesce(metadata.operator_name, metadata.owner)),
                "first_seen": Aircraft.first_seen_ms,
                "last_seen": Aircraft.last_seen_ms,
            }
            key = keys[sort]
            direction = (key.asc() if order == "asc" else key.desc()).nulls_last()

            total = int(
                await session.scalar(select(func.count()).select_from(base.subquery())) or 0
            )
            # The address breaks ties, ascending whatever the direction, so
            # paging a tied key never repeats or skips an airframe.
            page = (
                await session.execute(
                    base.order_by(direction, Aircraft.icao24.asc()).limit(limit).offset(offset)
                )
            ).all()
            if not page:
                return (), total
            counts = {int(row[0]): int(row[1]) for row in page}
            detail = await self._airframes(session, counts)
        return (
            tuple(
                _rank(detail[aircraft_id], count)
                for aircraft_id, count in counts.items()
                if aircraft_id in detail
            ),
            total,
        )

    async def types_seen(
        self,
        window: Window,
        *,
        limit: int,
        offset: int = 0,
        sort: str = DEFAULT_SEEN_SORT,
        order: str = "desc",
        budget_s: float | None = None,
    ) -> tuple[tuple[TypeSeen, ...], int]:
        """Every distinct type designator heard in the window, busiest first.

        Counted live from ``sightings`` for a bounded window. Over the whole
        history it is grouped from ``aircraft`` — one row per airframe, each
        already carrying its lifetime sighting count and first/last seen — so
        "every type this receiver has ever heard" costs a pass over the
        airframes rather than over every sighting, and depends on no rollup.

        The grouped rows are ordered and paged here rather than in SQL. There
        is one row per type — hundreds at most — the aggregate has to visit
        every one of them whatever the page, and two of the sort keys are not
        columns of the windowed aggregate at all: when the receiver *first
        ever* heard the type, and the type's name in words.

        Args:
            sort: one of :data:`SEEN_TYPE_SORTS` (validated by the caller).
                ``type`` orders by what a row leads with — the description,
                else the designator — case-insensitively, as the aircraft
                list's ``type`` does; a list headed by names and ordered by
                the codes beneath them reads as unsorted.
            order: ``"asc"`` or ``"desc"``.
            budget_s: ADR-0020's read-statement budget in seconds, shared by
                every statement here; past it this raises
                :exc:`~flightsite.db.QueryBudgetExceeded`. ``None`` runs unbudgeted.

        An airframe no registry gives a type belongs to no row here.
        """
        if window.empty or limit < 1:
            return (), 0
        type_column = AircraftMetadataResolved.type_code
        async with self._database.read_session(budget_s=budget_s) as session:
            if window.whole_history:
                grouped = (
                    select(
                        type_column,
                        func.sum(Aircraft.sighting_count).label("sightings"),
                        func.count().label("unique_aircraft"),
                        func.min(Aircraft.first_seen_ms).label("first_ms"),
                        func.max(Aircraft.last_seen_ms).label("last_ms"),
                    )
                    .select_from(Aircraft)
                    .join(
                        AircraftMetadataResolved,
                        AircraftMetadataResolved.icao24 == Aircraft.icao24,
                    )
                    .where(type_column.is_not(None))
                    .group_by(type_column)
                )
            else:
                grouped = (
                    select(
                        type_column,
                        func.count().label("sightings"),
                        func.count(func.distinct(Sighting.aircraft_id)).label("unique_aircraft"),
                        func.min(Sighting.started_ms).label("first_ms"),
                        func.max(Sighting.started_ms).label("last_ms"),
                    )
                    .select_from(Sighting)
                    .join(Aircraft, Aircraft.id == Sighting.aircraft_id)
                    .join(
                        AircraftMetadataResolved,
                        AircraftMetadataResolved.icao24 == Aircraft.icao24,
                    )
                    .where(*self._range(window), type_column.is_not(None))
                    .group_by(type_column)
                )
            groups = (await session.execute(grouped)).all()
            if not groups:
                return (), 0
            lifetime_first: dict[str, int] = {}
            if not window.whole_history:
                # When the receiver first heard each type, at all: what makes
                # a type "new" in this window, and what "first seen" shows.
                lifetime_first = {
                    str(code): int(first)
                    for code, first in (
                        await session.execute(
                            select(type_column, func.min(Aircraft.first_seen_ms))
                            .select_from(Aircraft)
                            .join(
                                AircraftMetadataResolved,
                                AircraftMetadataResolved.icao24 == Aircraft.icao24,
                            )
                            .where(type_column.in_([str(row[0]) for row in groups]))
                            .group_by(type_column)
                        )
                    ).all()
                }

        seen: list[TypeSeen] = []
        for row in groups:
            code = str(row[0])
            first_ms = min(lifetime_first.get(code, int(row.first_ms)), int(row.first_ms))
            seen.append(
                TypeSeen(
                    type_code=code,
                    sightings=int(row.sightings or 0),
                    unique_aircraft=int(row.unique_aircraft),
                    first_seen_ms=first_ms,
                    last_seen_ms=int(row.last_ms),
                    new=window.start_ms <= first_ms < window.end_ms,
                )
            )
        # Stable sorts, least significant first: the designator breaks ties
        # ascending whatever the direction, as the address does for aircraft.
        seen.sort(key=lambda row: row.type_code)
        if sort == "type":
            # The one key that needs every row described before the page is
            # cut, rather than only the rows of the page.
            seen = await self._described(seen)
        seen.sort(key=_SEEN_TYPE_KEYS[sort], reverse=order != "asc")
        page = seen[offset : offset + limit]
        if sort != "type":
            page = await self._described(page)
        return tuple(page), len(seen)

    async def _described(self, rows: Sequence[TypeSeen]) -> list[TypeSeen]:
        """``rows`` with each type's description filled in, order kept."""
        described = await self._type_descriptions([row.type_code for row in rows])
        return [replace(row, description=described.get(row.type_code)) for row in rows]

    # --------------------------------------------------------------- hourly

    async def hourly(self, day: str, *, now_ms: int) -> tuple[HourlyRow, ...]:
        """One receiver-local day, hour by hour (slice 097).

        The Analytics page's day-granular charts have a single point to draw
        when the window is one day, which is no chart at all; this is the same
        day at the resolution that shows its shape.

        Buckets are **UTC hours** — the key of ``receiver_metrics_hourly``
        (§6.2) — that begin inside the local day, each labelled with the local
        hour it begins in. In a zone whose offset is a whole number of hours
        that is exactly the day's 24 (or, across a DST change, 23 or 25) local
        hours. In a half-hour zone the bucket straddling local midnight at the
        start of the day belongs to the day before, by the same rule
        :meth:`_busiest_hour_today` applies, and for the same reason: a bucket
        that spans two local days is attributed to the one it begins in.

        Every bucket of the day is returned, the future ones with ``None``
        counts, so a chart can lay out the whole day and fill it as it happens.
        """
        start_ms, end_ms = day_bounds_ms(day, self._zone)
        first_ms = -(-start_ms // _MS_PER_HOUR) * _MS_PER_HOUR
        buckets = range(first_ms, end_ms, _MS_PER_HOUR)
        if not buckets:
            return ()
        last_end_ms = buckets[-1] + _MS_PER_HOUR

        started = [0] * len(buckets)
        military = [0] * len(buckets)
        government = [0] * len(buckets)
        law_enforcement = [0] * len(buckets)
        newly_heard = [0] * len(buckets)
        heard: list[set[int]] = [set() for _ in buckets]
        async with self._database.read_session() as session:
            sightings = (
                await session.execute(
                    select(
                        Sighting.aircraft_id,
                        Sighting.started_ms,
                        Sighting.ended_ms,
                        AircraftClassification.military,
                        AircraftClassification.government,
                        AircraftClassification.law_enforcement,
                    )
                    .select_from(Sighting)
                    .join(Aircraft, Aircraft.id == Sighting.aircraft_id)
                    # LEFT: an airframe nothing classifies is still a sighting.
                    .outerjoin(
                        AircraftClassification,
                        AircraftClassification.icao24 == Aircraft.icao24,
                    )
                    .where(
                        Sighting.started_ms >= first_ms - _HOURLY_SIGHTING_LOOKBACK_MS,
                        Sighting.started_ms < last_end_ms,
                    )
                )
            ).all()
            first_heard = (
                await session.scalars(
                    select(Aircraft.first_seen_ms).where(
                        Aircraft.first_seen_ms >= first_ms,
                        Aircraft.first_seen_ms < last_end_ms,
                    )
                )
            ).all()
            receiver = {
                int(row.hour_start_ms): row
                for row in (
                    await session.execute(
                        select(
                            ReceiverMetricHourly.hour_start_ms,
                            ReceiverMetricHourly.messages_total,
                            ReceiverMetricHourly.positions_total,
                            ReceiverMetricHourly.max_range_nm,
                        ).where(
                            ReceiverMetricHourly.hour_start_ms >= first_ms,
                            ReceiverMetricHourly.hour_start_ms < last_end_ms,
                        )
                    )
                ).all()
            }

        for first_seen_ms in first_heard:
            newly_heard[(int(first_seen_ms) - first_ms) // _MS_PER_HOUR] += 1

        for aircraft_id, sighting_start, sighting_end, is_mil, is_gov, is_le in sightings:
            # An open sighting is still being heard: it runs to now.
            until_ms = now_ms if sighting_end is None else int(sighting_end)
            if until_ms < first_ms:
                continue
            if first_ms <= sighting_start < last_end_ms:
                bucket = (int(sighting_start) - first_ms) // _MS_PER_HOUR
                started[bucket] += 1
                military[bucket] += bool(is_mil)
                government[bucket] += bool(is_gov)
                law_enforcement[bucket] += bool(is_le)
            lo = max(int(sighting_start), first_ms)
            hi = min(until_ms, last_end_ms - 1)
            for index in range(
                (lo - first_ms) // _MS_PER_HOUR, (hi - first_ms) // _MS_PER_HOUR + 1
            ):
                heard[index].add(int(aircraft_id))

        rows: list[HourlyRow] = []
        for index, bucket_ms in enumerate(buckets):
            begun = bucket_ms <= now_ms
            metrics = receiver.get(bucket_ms)
            rows.append(
                HourlyRow(
                    hour_start_ms=bucket_ms,
                    hour=local_hour(bucket_ms, self._zone),
                    sightings=started[index] if begun else None,
                    unique_aircraft=len(heard[index]) if begun else None,
                    military=military[index] if begun else None,
                    government=government[index] if begun else None,
                    law_enforcement=law_enforcement[index] if begun else None,
                    new_aircraft=newly_heard[index] if begun else None,
                    messages=None if metrics is None else metrics.messages_total,
                    positions=None if metrics is None else metrics.positions_total,
                    max_range_nm=(
                        None
                        if metrics is None or metrics.max_range_nm is None
                        else float(metrics.max_range_nm)
                    ),
                )
            )
        return tuple(rows)

    # --------------------------------------------------------- top aircraft

    async def top_aircraft(
        self, window: Window, *, limit: int = DEFAULT_TOP_LIMIT
    ) -> tuple[AircraftRank, ...]:
        """Most frequently seen airframes in the window (SPEC §58).

        Two shapes, per §6.5. Whole history sorts ``aircraft.sighting_count``
        over ``ix_aircraft_sightings`` — no aggregate at all. A bounded window
        groups ``sightings`` by airframe over ``ix_sightings_started`` and then
        joins the winners, which keeps the metadata join to ``limit`` rows
        rather than to every airframe in the range.
        """
        if window.empty or limit < 1:
            return ()
        async with self._database.read_session() as session:
            if window.whole_history:
                statement = _airframe_join(
                    select(*_AIRFRAME_COLUMNS, Aircraft.sighting_count).select_from(Aircraft)
                ).order_by(Aircraft.sighting_count.desc(), Aircraft.icao24)
                rows = (await session.execute(statement.limit(limit))).all()
                return tuple(_rank(row, int(row.sighting_count)) for row in rows)

            counted = (
                await session.execute(
                    select(Sighting.aircraft_id, func.count().label("sightings"))
                    .where(*self._range(window))
                    .group_by(Sighting.aircraft_id)
                    .order_by(func.count().desc(), Sighting.aircraft_id)
                    .limit(limit)
                )
            ).all()
            if not counted:
                return ()
            counts = {int(row[0]): int(row[1]) for row in counted}
            detail = await self._airframes(session, counts)
        return tuple(
            _rank(detail[aircraft_id], count)
            for aircraft_id, count in counts.items()
            if aircraft_id in detail
        )

    @staticmethod
    async def _airframes(session: AsyncSession, counts: dict[int, int]) -> dict[int, Any]:
        statement = _airframe_join(
            select(Aircraft.id, *_AIRFRAME_COLUMNS).select_from(Aircraft)
        ).where(Aircraft.id.in_(list(counts)))
        return {int(row.id): row for row in (await session.execute(statement)).all()}

    # ------------------------------------------------- top types / operators

    async def top_types(
        self, window: Window, *, limit: int = DEFAULT_TOP_LIMIT
    ) -> tuple[GroupRank, ...]:
        """Most frequently seen ICAO type designators (SPEC §58).

        Ranked from ``daily_type_stats`` — the rollup exists precisely so this
        does not scan ``sightings`` — with ``days_seen`` falling out of the same
        grouping. The distinct-airframe figure cannot be summed out of daily
        rows (an airframe heard on three days appears in three of them), so it
        is counted exactly, once, for the ranked designators only.

        Each ranked designator also carries a ``description`` — the long form
        a reader would not know by heart — looked up for the ranked keys only
        (see :meth:`_type_descriptions`).
        """
        if window.whole_history:
            ranks = await self._whole_history_types(limit)
        else:
            ranks = await self._windowed_groups(
                window,
                limit=limit,
                day_column=DailyTypeStats.day,
                key_column=DailyTypeStats.type_code,
                model=DailyTypeStats,
                fact_key=AircraftMetadataResolved.type_code,
                labels={},
            )
        if not ranks:
            return ()
        described = await self._type_descriptions([rank.key for rank in ranks])
        return tuple(replace(rank, description=described.get(rank.key)) for rank in ranks)

    async def _type_descriptions(self, type_codes: Sequence[str]) -> dict[str, str]:
        """The long-form description behind each ranked type designator.

        No metadata source ships an ICAO Doc 8643 designator table, and
        bundling one would be a new dataset with its own licence and refresh
        cycle for a single label. What the imported metadata *does* carry is a
        free-text model per airframe (``Boeing 737-800``), so a designator's
        description is the model string most of its known airframes agree on
        — the honest, data-derived answer, and one that improves by itself as
        the sources do. Ties break alphabetically so the answer is stable
        across runs. A designator whose airframes carry no model at all gets
        no description rather than a guess (SPEC §26).

        Bounded by the ranked keys: ``ix_amr_type`` narrows the scan to the
        airframes of those designators, and the ``GROUP BY`` collapses them to
        one row per distinct spelling, so the result set is tens of rows for
        a ten-row ranking rather than a walk over the whole metadata table.
        """
        if not type_codes:
            return {}
        airframes = func.count().label("airframes")
        statement = (
            select(AircraftMetadataResolved.type_code, AircraftMetadataResolved.model, airframes)
            .where(
                AircraftMetadataResolved.type_code.in_(list(type_codes)),
                AircraftMetadataResolved.model.is_not(None),
            )
            .group_by(AircraftMetadataResolved.type_code, AircraftMetadataResolved.model)
            .order_by(
                AircraftMetadataResolved.type_code,
                airframes.desc(),
                AircraftMetadataResolved.model,
            )
        )
        described: dict[str, str] = {}
        async with self._database.read_session() as session:
            for type_code, model, _ in (await session.execute(statement)).all():
                # Ordered most-common first per designator, so the first
                # spelling seen for a key is the winner.
                described.setdefault(str(type_code), str(model))
        return described

    async def top_operators(
        self, window: Window, *, limit: int = DEFAULT_TOP_LIMIT
    ) -> tuple[GroupRank, ...]:
        """Most common curated operator groups (SPEC §58).

        The same shape as :meth:`top_types` over ``daily_operator_stats``, with
        the group's display name resolved from ``operator_groups`` for the
        ranked ids only. There is no whole-history shortcut here — §6.5 gives
        types a since-T0 table and operators none — so the since-T0 preset
        takes the same path as any other window, over ``daily_operator_stats``
        rows that are one per (day, group) and therefore already small.
        """
        statement = select(OperatorGroup.id, OperatorGroup.name)
        async with self._database.read_session() as session:
            rows = (await session.execute(statement)).all()
        labels = {int(row.id): str(row.name) for row in rows}
        return await self._windowed_groups(
            window,
            limit=limit,
            day_column=DailyOperatorStats.day,
            key_column=DailyOperatorStats.operator_group_id,
            model=DailyOperatorStats,
            fact_key=AircraftMetadataResolved.operator_group_id,
            labels=labels,
        )

    async def _whole_history_types(self, limit: int) -> tuple[GroupRank, ...]:
        """Since-T0 type ranking straight off ``type_stats`` (§6.5)."""
        if limit < 1:
            return ()
        statement = (
            select(TypeStats)
            .order_by(TypeStats.total_sightings.desc(), TypeStats.type_code)
            .limit(limit)
        )
        async with self._database.read_session() as session:
            rows = (await session.scalars(statement)).all()
        return tuple(
            GroupRank(
                key=str(row.type_code),
                label=str(row.type_code),
                sightings=int(row.total_sightings),
                unique_aircraft=int(row.unique_aircraft),
                days_seen=0,
                first_seen_ms=int(row.first_seen_ms),
                last_seen_ms=int(row.last_seen_ms),
            )
            for row in rows
        )

    async def _windowed_groups(
        self,
        window: Window,
        *,
        limit: int,
        day_column: Any,
        key_column: Any,
        model: Any,
        fact_key: Any,
        labels: dict[int, str],
    ) -> tuple[GroupRank, ...]:
        """Rank one daily breakdown table over a window, then count distincts."""
        days = window.days
        if not days or limit < 1:
            return ()
        async with self._database.read_session() as session:
            ranked = (
                await session.execute(
                    select(
                        key_column,
                        func.sum(model.sightings).label("sightings"),
                        func.count().label("days_seen"),
                    )
                    .where(day_column.in_(days))
                    .group_by(key_column)
                    .order_by(func.sum(model.sightings).desc(), key_column)
                    .limit(limit)
                )
            ).all()
            if not ranked:
                return ()
            keys = [row[0] for row in ranked]
            unique = await self._distinct_by_key(session, window, fact_key, keys)
        return tuple(
            GroupRank(
                key=str(row[0]),
                label=labels.get(row[0], str(row[0])) if labels else str(row[0]),
                sightings=int(row[1]),
                unique_aircraft=unique.get(row[0], 0),
                days_seen=int(row[2]),
            )
            for row in ranked
        )

    @staticmethod
    async def _distinct_by_key(
        session: AsyncSession, window: Window, fact_key: Any, keys: Sequence[Any]
    ) -> dict[Any, int]:
        """Exact distinct-airframe counts for the ranked keys, over the window."""
        statement = (
            select(fact_key, func.count(func.distinct(Sighting.aircraft_id)))
            .select_from(Sighting)
            .join(Aircraft, Aircraft.id == Sighting.aircraft_id)
            .join(AircraftMetadataResolved, AircraftMetadataResolved.icao24 == Aircraft.icao24)
            .where(
                Sighting.started_ms >= window.start_ms,
                Sighting.started_ms < window.end_ms,
                fact_key.in_(list(keys)),
            )
            .group_by(fact_key)
        )
        return {row[0]: int(row[1]) for row in (await session.execute(statement)).all()}

    # --------------------------------------------------------------- rarity

    async def rarity(
        self,
        window: Window,
        *,
        limit: int = DEFAULT_TOP_LIMIT,
        max_sightings: int = DEFAULT_RARE_MAX_SIGHTINGS,
        max_type_aircraft: int = DEFAULT_RARE_MAX_TYPE_AIRCRAFT,
    ) -> Rarity:
        """Never-seen-before counts and the locally rare lists (SPEC §58, §44).

        *Never seen before* is counted from ``aircraft.first_seen_ms`` over
        ``ix_aircraft_first_seen`` rather than summed out of ``new_aircraft``:
        the two agree for a preset, and this one stays exact for an explicit
        mid-day window too.

        Both rare lists are restricted to what the window actually contained.
        "Rare aircraft" with no bound on when they were heard would be the same
        list every day forever, which is a catalogue, not an observation.
        """
        if window.empty:
            return Rarity(
                rare_max_sightings=max_sightings, rare_max_type_aircraft=max_type_aircraft
            )
        async with self._database.read_session() as session:
            never_seen = int(
                await session.scalar(
                    select(func.count())
                    .select_from(Aircraft)
                    .where(
                        Aircraft.first_seen_ms >= window.start_ms,
                        Aircraft.first_seen_ms < window.end_ms,
                    )
                )
                or 0
            )
            rare_rows = (
                await session.execute(
                    _airframe_join(
                        select(*_AIRFRAME_COLUMNS, Aircraft.sighting_count).select_from(Aircraft)
                    )
                    .where(
                        Aircraft.sighting_count <= max_sightings,
                        Aircraft.last_seen_ms >= window.start_ms,
                        Aircraft.last_seen_ms < window.end_ms,
                    )
                    .order_by(Aircraft.sighting_count, Aircraft.last_seen_ms.desc())
                    .limit(max(limit, 0))
                )
            ).all()
            type_rows = (
                await session.scalars(
                    select(TypeStats)
                    .where(
                        TypeStats.unique_aircraft <= max_type_aircraft,
                        TypeStats.last_seen_ms >= window.start_ms,
                    )
                    .order_by(TypeStats.unique_aircraft, TypeStats.last_seen_ms.desc())
                    .limit(max(limit, 0))
                )
            ).all()
        described = await self._type_descriptions([str(row.type_code) for row in type_rows])
        return Rarity(
            never_seen_before=never_seen,
            rare_aircraft=tuple(_rank(row, int(row.sighting_count)) for row in rare_rows),
            rare_types=tuple(
                RareType(
                    type_code=str(row.type_code),
                    unique_aircraft=int(row.unique_aircraft),
                    total_sightings=int(row.total_sightings),
                    first_seen_ms=int(row.first_seen_ms),
                    last_seen_ms=int(row.last_seen_ms),
                    description=described.get(str(row.type_code)),
                )
                for row in type_rows
            ),
            rare_max_sightings=max_sightings,
            rare_max_type_aircraft=max_type_aircraft,
        )

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _range(window: Window) -> tuple[ColumnElement[bool], ...]:
        """The half-open ``started_ms`` predicate every windowed query shares."""
        return (
            Sighting.started_ms >= window.start_ms,
            Sighting.started_ms < window.end_ms,
        )


__all__ = [
    "DEFAULT_RARE_MAX_SIGHTINGS",
    "DEFAULT_RARE_MAX_TYPE_AIRCRAFT",
    "DEFAULT_SEEN_SORT",
    "DEFAULT_TOP_LIMIT",
    "MAX_TOP_LIMIT",
    "MILESTONE_EVENT_TYPES",
    "SEEN_AIRCRAFT_SORTS",
    "SEEN_TYPE_SORTS",
    "AircraftRank",
    "AnalyticsQueries",
    "ClassificationActivity",
    "DailyRow",
    "GroupRank",
    "HourlyRow",
    "RareType",
    "Rarity",
    "Summary",
    "TypeSeen",
    "WindowCounts",
]
