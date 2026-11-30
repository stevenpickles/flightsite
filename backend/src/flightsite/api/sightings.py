"""The Sightings page's queries — ``docs/API.md`` §3.6, SPEC §57.

Mirrors :mod:`flightsite.api.history`'s shape: every read goes through
:meth:`~flightsite.db.engine.Database.read_session` (ADR-0001), so this module
can never become a second writer and never blocks the persistence worker that
owns these same tables.

One query shape, two callers
-----------------------------

:func:`page_query` is the single ``SELECT`` the sightings list and the
per-aircraft sightings list (its ``icao`` filter used alone) both issue. Its
display half, :func:`_joined_query`, joins the resolved metadata, operator
group and classification tables the same way :mod:`flightsite.api.history`
joins them for ``aircraft`` — so a sighting row and a historical aircraft row
describe an airframe's type/operator/classification identically.

Choosing the page, then joining it (slice 110, issues #241 and #272)
---------------------------------------------------------------------

:func:`page_query` is a *deferred join*. An inner query chooses the page —
``SELECT id FROM sightings WHERE … ORDER BY <key>, id LIMIT … OFFSET …`` —
and the outer query joins the display columns onto those (at most ``limit``)
rows and re-applies the same order. Every filter is phrased on ``sightings``
(:func:`_filters`; ``icao`` included), so for every sort key except the three
metadata ones the inner query reads that one table and nothing else; for
``tail``, ``aircraft_type`` and ``operator`` it joins ``aircraft`` and the
resolved metadata, the two tables those keys read. Both halves were measured
on slice 050's three-year Scenario A volume (1.64M sightings;
``docs/design/110-sightings-query-cost.md`` has the tables):

* **#241.** The single joined ``SELECT`` this replaces let SQLite choose the
  join order, and once ``ANALYZE`` statistics existed (the daily
  ``PRAGMA optimize`` can write them) it planned the default page as
  ``SCAN aircraft`` → ``SEARCH sightings USING INDEX ix_sightings_aircraft``
  → sort every row: 2.8 s against 0.3 ms from ``ix_sightings_started``. A
  one-table ORDER BY … LIMIT has no join order to get wrong; it walks the
  index whatever the statistics say.
* **#272.** For the unindexed numeric keys the same joined ``SELECT`` walked
  ``ix_sightings_aircraft`` and fetched every sighting by rowid in airframe
  order to feed a sort of whole display rows — 10-18 s over Since T0. The
  inner query is one pass over the table sorting bare keys.

``aircraft`` is LEFT JOINed in both halves. Every sighting has one (SPEC §18,
a ``NOT NULL`` foreign key), so the rows are the INNER JOIN's; LEFT fixes the
join order — SQLite never puts the right-hand table of a LEFT JOIN outside
the left — so a metadata sort's inner query is driven by ``sightings`` too.
``tests/perf/storage/test_sightings_plans.py`` pins every plan with and
without statistics.

Total is omitted, not computed
--------------------------------

Unlike ``/aircraft`` — bounded by *unique airframes ever heard*, and therefore
cheap to count exactly (see :mod:`flightsite.api.history`) — ``/sightings`` is
bounded by *sighting volume*, which grows without bound over a multi-year
install (SPEC §65: sightings are retained indefinitely). §2.4 names
``/sightings`` the canonical case for the allowance to omit ``total``
entirely, so this module never issues the ``COUNT(*)`` history does; a client
pages until a page comes back short of ``limit``.

Sighting detail's path: two sources, one shape
-------------------------------------------------

A closed sighting's path lives packed in ``sighting_tracks``, decoded through
:mod:`flightsite.sightings.track_codec` — reused directly via
:class:`~flightsite.sightings.repository.SightingRepository.load_track` rather
than reimplemented here, so there is exactly one decoder for that format. An
*open* sighting has no ``sighting_tracks`` row yet (it is written once, at
close): its path so far is the checkpointed tail in
``sighting_track_checkpoints`` — the same crash-recovery record ADR-0005
already keeps durable while the sighting is open — decoded by
:meth:`SightingsRepository._load_checkpoints` into the same
:class:`~flightsite.sightings.tracks.TrackSample` shape, so the serializer
never has to know which source a given sighting's path came from.

Which sorts an index covers
----------------------------

``ix_sightings_started`` covers the documented default sort key directly;
``ix_sightings_aircraft`` (a composite on ``(aircraft_id, started_ms)``)
covers the ``icao`` filter — including the per-aircraft sightings endpoint,
which is that filter used alone — combined with `started_at` ordering. The
partial index ``ix_sightings_open`` (``ended_ms IS NULL``) keeps the ``open``
filter cheap regardless of history.

``max_range_nm`` joined them in rev 0013 as ``ix_sightings_max_range``
(``(max_range_nm, id)``, the sort key plus this module's pagination
tiebreaker): slice 050 measured that sort at 8.0 s over 1.64M sightings, an
unbounded cost on a table retained indefinitely. Both directions read it —
forward for ``asc``, backward for ``desc``. The descending plan still names a
temporary B-tree "for last term of order by", because ``Sighting.id`` breaks
ties ascending in *both* directions and a reverse walk hands ``id`` back
descending; that sorts only within groups of equal ranges, not the table.

Nulls sort last in both directions, exactly as
:func:`flightsite.api.history._direction` orders the Aircraft page and for
the same §2.7 reason. Most of this endpoint's sort keys are nullable,
and ``duration_s`` is the one that made the defect unmissable: an *open*
sighting has no recorded duration yet, so SQLite's ``NULL``-first ``ASC``
answered "shortest sighting first" with nothing but open sightings, page
after page, and put the shortest closed sighting out of reach of the sort
entirely. It costs ``ix_sightings_max_range`` nothing: SQLite plans
``max_range_nm ASC NULLS LAST`` as the same covering index scan it plans for
plain ``ASC``, skipping the index's ``NULL`` prefix rather than sorting, and
the descending plan is unchanged.

``duration_s`` and ``closest_approach_nm`` sorts, and the ``interesting``
filter, still carry no index and fall back to SQLite scanning the filtered
result — as does every key slice 100 added so that each column of the
Sightings page can order it (``ended_at``, the two altitudes,
``position_count``, and the text keys ``tail``, ``aircraft_type`` and
``operator``, which order by joined metadata no index on ``sightings`` could
cover). Since slice 098 the page asks for a time window, today's by default,
so what such a sort scans is the window rather than the table; over the whole
history it is a pass over every sighting. Slice 110 measured that pass over
slice 050's three years (1.64M sightings, development machine): 0.25-0.5 s
for every unindexed numeric key, 1.4-2.2 s for ``aircraft_type`` and
``operator`` and ~3.5 s for ``tail`` — the text keys pay for 1.64M metadata
lookups, which no index on ``sightings`` could save
(``docs/design/110-sightings-query-cost.md``).

That is a write-cost decision rather than an oversight: every index on
``sightings`` is maintained on the INSERT *and* on each 30-second flush that
rewrites an open sighting's running columns, and a second sort index measured
~2.6x the baseline per-sighting write cost again (rev 0013's docstring carries
the numbers; issue #115). :mod:`tests.api.test_sightings_perf` is the sanity
check against a large fixture — sighting volume being the scale ``/sightings``
actually has to answer at.

Search: ``q`` (slice 083)
--------------------------

``q`` finds sightings whose ICAO address *or* callsign — the first or the
last, since a callsign can change mid-sighting — starts with the query,
case-insensitive and literal, per :mod:`flightsite.api.search`. It is
added beside ``icao`` rather than loosening it: ``icao`` keeps its exact,
six-hex-digit contract for every existing caller, and ``q`` is the one the
Sightings page's filter box sends. Like ``/aircraft``'s ``q`` it filters this
list only; it is not a global search (SPEC §37, §79).

The callsign terms are why rev 0018 adds ``ix_sightings_callsign`` and
``ix_sightings_callsign_first``. Without them
a prefix that matched nothing walked every sighting newest-first before
answering "none" — 1.6 s over slice 050's 1.64M three-year sightings — and
with it that answer is an empty index range. The broadest query, one letter,
is a union of two index reads and a sort of what they found — about 400 ms at
that scale on the original multi-index ``OR`` plan, against a few milliseconds
for a typical three-character prefix. A window, ``icao`` or ``open`` bounds the
read instead, and the search is then tested on that slice; see
:func:`_search_condition` for the two plans.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from sqlalchemy import (
    ColumnElement,
    Select,
    Subquery,
    UnaryExpression,
    func,
    or_,
    select,
    union_all,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import aliased
from sqlalchemy.sql.operators import custom_op

from flightsite.api.search import normalize_query, prefix_match
from flightsite.db import Database
from flightsite.db.models import (
    Aircraft,
    AircraftClassification,
    AircraftMetadataResolved,
    OperatorGroup,
    Sighting,
    SightingEvent,
    SightingTrackCheckpoint,
)
from flightsite.sightings import SightingRepository, TrackSample
from flightsite.sightings.vocabulary import position_source_name

#: §3.6's documented sort keys, mapped to the column each one orders by.
SORT_COLUMNS: Final[Mapping[str, Any]] = {
    "started_at": Sighting.started_ms,
    "ended_at": Sighting.ended_ms,
    "duration_s": Sighting.duration_ms,
    "closest_approach_nm": Sighting.closest_approach_nm,
    "max_range_nm": Sighting.max_range_nm,
    "lowest_altitude_ft": Sighting.lowest_alt_ft,
    "highest_altitude_ft": Sighting.highest_alt_ft,
    "position_count": Sighting.pos_count,
    # The text keys (slice 100) order by what the row displays, without
    # regard to case: the tail or else the callsign; the model or else the
    # designator; the operator. They sort on joined metadata, so over the
    # whole history they cost a pass over every sighting — which is why the
    # page asks for a time window first.
    "tail": func.lower(
        func.coalesce(AircraftMetadataResolved.registration, Sighting.callsign_last)
    ),
    "aircraft_type": func.lower(
        func.coalesce(AircraftMetadataResolved.model, AircraftMetadataResolved.type_code)
    ),
    "operator": func.lower(AircraftMetadataResolved.operator_name),
}

#: The sort keys that read joined metadata rather than ``sightings`` alone, so
#: the page-choosing query (:func:`page_query`) has to join for them.
_METADATA_SORTS: Final[frozenset[str]] = frozenset({"tail", "aircraft_type", "operator"})

#: The sort keys with an index of their own that a bounding filter's index
#: must not compete with (:func:`page_query`). `started_at` is not one:
#: `ix_sightings_started` *is* the window's index, `ix_sightings_aircraft`
#: orders by it within an airframe, and the open filter's partial index is
#: preferred over it (``tests/perf/storage/test_sightings_plans.py`` pins all
#: three).
_SORT_INDEXED_OUTSIDE_BOUNDS: Final[frozenset[str]] = frozenset({"max_range_nm"})

#: §3.6's documented default.
DEFAULT_SORT: Final[Literal["started_at"]] = "started_at"
DEFAULT_ORDER: Final[Literal["desc"]] = "desc"

#: Every column the list row payload needs.
_LIST_COLUMNS: Final[tuple[Any, ...]] = (
    Sighting.id,
    Sighting.started_ms,
    Sighting.ended_ms,
    Sighting.duration_ms,
    Sighting.closure_reason,
    Sighting.callsign_last,
    Sighting.closest_approach_nm,
    Sighting.max_range_nm,
    Sighting.lowest_alt_ft,
    Sighting.highest_alt_ft,
    Sighting.pos_count,
    Sighting.had_emergency,
    Sighting.max_alert_severity,
    Aircraft.icao24,
    Aircraft.first_seen_ms,
    AircraftMetadataResolved.registration,
    AircraftMetadataResolved.registration_src,
    AircraftMetadataResolved.type_code,
    AircraftMetadataResolved.type_code_src,
    AircraftMetadataResolved.model,
    AircraftMetadataResolved.model_src,
    AircraftMetadataResolved.operator_name,
    AircraftMetadataResolved.operator_src,
    OperatorGroup.name.label("operator_group"),
    AircraftClassification.military,
    AircraftClassification.military_src,
    AircraftClassification.military_conf,
    AircraftClassification.government,
    AircraftClassification.government_src,
    AircraftClassification.government_conf,
    AircraftClassification.law_enforcement,
    AircraftClassification.law_enforcement_src,
    AircraftClassification.law_enforcement_conf,
    AircraftClassification.mission_category,
    AircraftClassification.mission_src,
    AircraftClassification.mission_conf,
    AircraftClassification.icon_category,
)

#: Every column the detail payload needs, beyond the events/path queries.
_DETAIL_COLUMNS: Final[tuple[Any, ...]] = (
    Sighting.id,
    Sighting.started_ms,
    Sighting.ended_ms,
    Sighting.duration_ms,
    Sighting.closure_reason,
    Sighting.callsign_last,
    Sighting.squawk_last,
    Sighting.origin_ident,
    Sighting.destination_ident,
    Sighting.route_source,
    Sighting.rssi_peak_db,
    Sighting.rssi_avg_db,
    Sighting.rssi_min_db,
    Sighting.msg_count,
    Sighting.pos_count,
    Sighting.pos_time_pct,
    Sighting.closest_approach_nm,
    Sighting.max_range_nm,
    Sighting.lowest_alt_ft,
    Sighting.highest_alt_ft,
    Aircraft.icao24,
)


def _direction(column: Any, order: str) -> UnaryExpression[Any]:
    """One sort key as an ``ORDER BY`` term, with nulls last either way.

    :func:`flightsite.api.history._direction` verbatim, deliberately not
    imported: the two endpoints publish the same ordering contract but not a
    shared one, and a private helper reached across module boundaries would
    make one page's sort a hostage to the other page's next change.
    """
    ordered: UnaryExpression[Any] = column.asc() if order == "asc" else column.desc()
    return ordered.nulls_last()


def _joined_query(page: Subquery) -> Select[Any]:
    """The display join, over the page of sighting ids :func:`page_query` chose.

    The page drives: each of its (at most ``limit``) ids finds its sighting by
    primary key, and that sighting LEFT JOINs to ``aircraft`` — the same rows
    an INNER JOIN would give, since every sighting has its airframe (SPEC §18,
    a ``NOT NULL`` foreign key), but a join order SQLite may not invert (see
    the module docstring). Resolved metadata, operator group and
    classification stay LEFT JOINed exactly as
    :func:`flightsite.api.history._joined_query` joins them, so an airframe
    with no resolved metadata or classification still produces a row, with
    ``null`` fields (§2.7).
    """
    return (
        select(*_LIST_COLUMNS)
        .select_from(page)
        .join(Sighting, Sighting.id == page.c.id)
        .outerjoin(Aircraft, Aircraft.id == Sighting.aircraft_id)
        .outerjoin(AircraftMetadataResolved, AircraftMetadataResolved.icao24 == Aircraft.icao24)
        .outerjoin(OperatorGroup, OperatorGroup.id == AircraftMetadataResolved.operator_group_id)
        .outerjoin(AircraftClassification, AircraftClassification.icao24 == Aircraft.icao24)
    )


#: A `started_ms` upper bound later than any real sighting (year 9999, in ms).
_END_OF_TIME_MS: Final = 253_402_300_799_999


def _unindexed(column: Any) -> ColumnElement[Any]:
    """``column`` as SQLite's unary-plus expression, which no index can serve.

    A plain ``OR`` of indexable terms is planned as a multi-index ``OR`` over
    the callsign indexes on SQLite 3.40-3.49 — every match in all of history,
    then the window applied — however narrow the window. Making the callsign
    terms non-indexable leaves the window's own index (``ix_sightings_started``,
    ``ix_sightings_aircraft`` or ``ix_sightings_open``) as the only way in, and
    the three terms are tested on that slice.
    """
    return UnaryExpression(column, operator=custom_op("+"), type_=column.type)


def _search_condition(term: str, *, bounded: bool) -> ColumnElement[bool]:
    """``q``: the sighting's ICAO address or either callsign starts with ``term``.

    Every term is phrased on ``sightings`` itself — the address as
    ``aircraft_id IN (<airframes under the prefix>)`` rather than as a
    predicate on the joined ``aircraft`` row — so the search never leaves
    the plan as "walk every sighting newest-first and test each": fast when
    the prefix is common, a full read of a table retained forever when it
    matches nothing (see the module docstring's measurement). ``by_icao`` and
    ``flown`` are aliases so the subqueries are not correlated to the outer
    join's ``aircraft`` and ``sightings``.

    Two shapes, chosen by whether another filter already bounds the read
    (``bounded``: a window, ``icao`` or ``open``):

    * **bounded** — an ``OR`` whose callsign terms cannot use an index
      (:func:`_unindexed`), so the planner reads the bounding index
      (``ix_sightings_started`` / ``ix_sightings_aircraft`` /
      ``ix_sightings_open``) and tests the three terms on that slice: a few
      milliseconds for any prefix that has matches, on SQLite 3.40, 3.49 and
      3.54. A prefix that matches *nothing* has to walk its whole window, so
      that cost is linear in the window: at slice 050's 1.64M sightings and
      two-sided, ``q=zz9`` took 13-16 ms over 30 days, 145-170 ms over ~335
      days (year to date in December) and 490-600 ms over the whole history,
      native; roughly ten times that where IO-bound (a Pi 4 estimate of 1-2 s
      per poll for year to date). That is no regression against the plain
      ``OR`` this replaced for the UI's presets, which are all two-sided. A
      one-sided window is closed in :func:`_filters` first, because a
      half-open ``started_ms`` range plans a per-airframe probe of the whole
      table once ``sqlite_stat1`` exists.
    * **unbounded** — ``sightings.id IN (<one branch per term>)``. SQLite 3.54
      stopped planning the multi-index ``OR`` for prefix-range ``AND LIKE``
      terms and walked the whole table, whereas one branch per term reads one
      index each on every version. The candidate set is materialised in
      full, so it is only right when nothing else narrows the read — with a
      window it would build the whole history's matches to keep today's.
    """
    by_icao = aliased(Aircraft)
    airframes = select(by_icao.id).where(prefix_match(by_icao.icao24, term, fold="lower"))
    if bounded:
        return or_(
            Sighting.aircraft_id.in_(airframes),
            prefix_match(_unindexed(Sighting.callsign_last), term, fold="nocase"),
            prefix_match(_unindexed(Sighting.callsign_first), term, fold="nocase"),
        )
    flown = aliased(Sighting)
    candidates = union_all(
        select(flown.id).where(flown.aircraft_id.in_(airframes)),
        select(flown.id).where(prefix_match(flown.callsign_last, term, fold="nocase")),
        select(flown.id).where(prefix_match(flown.callsign_first, term, fold="nocase")),
    )
    return Sighting.id.in_(candidates)


def _filters(
    *,
    icao: str | None,
    from_ms: int | None,
    to_ms: int | None,
    interesting: bool | None,
    open_only: bool | None,
    q: str | None = None,
) -> list[ColumnElement[bool]]:
    """§3.6's documented filters, plus ``open`` and slice 083's ``q``.

    ``icao`` stays an *exact* address match, unchanged, so every existing
    caller — the per-aircraft log among them — keeps its meaning; ``q`` is
    the separate, prefix-shaped search (:func:`_search_condition`). Both may
    be given, and combine with ``AND`` like every other filter.
    """
    conditions: list[ColumnElement[bool]] = []
    if icao is not None:
        # Phrased on `sightings` (as `q`'s address term is) so the
        # page-choosing query can stay on that one table; `ix_sightings_aircraft`
        # answers it, ordered by `started_ms` within the airframe. An address
        # that was never heard is a NULL subquery and matches nothing.
        by_icao = aliased(Aircraft)
        conditions.append(
            Sighting.aircraft_id
            == select(by_icao.id).where(by_icao.icao24 == icao).scalar_subquery()
        )
    if q is not None:
        bounded = from_ms is not None or to_ms is not None or icao is not None or bool(open_only)
        conditions.append(_search_condition(q, bounded=bounded))
        # A one-sided window leaves `started_ms` half-open, and once
        # `sqlite_stat1` exists SQLite then plans a full `SCAN aircraft` probing
        # `ix_sightings_aircraft (aircraft_id=? AND started_ms>?)` per
        # airframe: ~10 s at slice 050's scale. Closing the other side costs
        # nothing semantically and keeps the range two-sided.
        if from_ms is not None and to_ms is None:
            to_ms = _END_OF_TIME_MS
        elif to_ms is not None and from_ms is None:
            from_ms = 0
    if from_ms is not None:
        conditions.append(Sighting.started_ms >= from_ms)
    if to_ms is not None:
        conditions.append(Sighting.started_ms <= to_ms)
    if interesting:
        conditions.append(Sighting.max_alert_severity.is_not(None))
    if open_only:
        conditions.append(Sighting.ended_ms.is_(None))
    return conditions


def page_query(
    *,
    limit: int,
    offset: int,
    sort: str = DEFAULT_SORT,
    order: str = DEFAULT_ORDER,
    icao: str | None = None,
    from_ms: int | None = None,
    to_ms: int | None = None,
    interesting: bool | None = None,
    open_only: bool | None = None,
    q: str | None = None,
) -> Select[Any]:
    """The one statement :meth:`SightingsRepository.list_sightings` issues.

    A deferred join (see the module docstring's "Choosing the page, then
    joining it"): an inner query picks the page's sighting ids — from
    ``sightings`` alone for every key but the three metadata ones — and the
    outer query joins the display columns onto just those rows, re-applying
    the same order. Every filter is phrased on ``sightings`` (:func:`_filters`),
    which is what lets the inner query stay on that table.

    Public so the plan tests (``tests/perf/storage/test_sightings_plans.py``)
    compile exactly what the endpoint runs rather than a hand-copied query.
    """
    conditions = _filters(
        icao=icao,
        from_ms=from_ms,
        to_ms=to_ms,
        interesting=interesting,
        open_only=open_only,
        q=normalize_query(q),
    )
    # A stable tiebreaker, exactly as `flightsite.api.history` uses
    # `Aircraft.icao24` — ascending regardless of the primary direction,
    # so paginating a tied sort key never repeats or skips a row.
    ordering = (_direction(SORT_COLUMNS[sort], order), Sighting.id.asc())

    # A window, an address or the open filter bounds the read through its own
    # index. A sort key with an index of its own must not compete with it:
    # given a one-sided window, SQLite walked `ix_sightings_max_range` from
    # the smallest range to fill a page from the window's rows — all of
    # history when the window holds fewer than a page (8-9 s at three
    # years). The unary plus makes the key an expression no index serves, so
    # the bounding index drives and the window's rows are sorted. Unbounded,
    # the sort index is exactly what should drive, and is left alone.
    bounded = from_ms is not None or to_ms is not None or icao is not None or bool(open_only)
    chooser_ordering = ordering
    if bounded and sort in _SORT_INDEXED_OUTSIDE_BOUNDS:
        chooser_ordering = (_direction(_unindexed(SORT_COLUMNS[sort]), order), Sighting.id.asc())

    chooser = select(Sighting.id).select_from(Sighting)
    if sort in _METADATA_SORTS:
        chooser = chooser.outerjoin(Aircraft, Aircraft.id == Sighting.aircraft_id).outerjoin(
            AircraftMetadataResolved, AircraftMetadataResolved.icao24 == Aircraft.icao24
        )
    if conditions:
        chooser = chooser.where(*conditions)
    page = chooser.order_by(*chooser_ordering).limit(limit).offset(offset).subquery("page")

    return _joined_query(page).order_by(*ordering)


class SightingsRepository:
    """Reads the Sightings page's list and detail queries through the database."""

    __slots__ = ("_database", "_tracks")

    def __init__(self, database: Database) -> None:
        self._database = database
        # Reused for the one thing it already does correctly: decoding a
        # closed sighting's packed track (see the module docstring).
        self._tracks = SightingRepository(database)

    # ------------------------------------------------------------------ list

    async def list_sightings(
        self,
        *,
        limit: int,
        offset: int,
        sort: str = DEFAULT_SORT,
        order: str = DEFAULT_ORDER,
        icao: str | None = None,
        from_ms: int | None = None,
        to_ms: int | None = None,
        interesting: bool | None = None,
        open_only: bool | None = None,
        q: str | None = None,
        budget_s: float | None = None,
    ) -> Sequence[RowMapping]:
        """One page of the sightings log — chronological by default (§3.6).

        Args:
            sort: one of :data:`SORT_COLUMNS`'s keys — validated by the
                caller (the endpoint's ``Literal`` query parameter).
            order: ``"asc"`` or ``"desc"``.
            q: the slice-083 ICAO-or-callsign prefix, as the user typed it.
                Trimmed here, and blank means no search
                (:func:`flightsite.api.search.normalize_query`).
            budget_s: ADR-0020's read-statement budget in seconds, shared by
                every statement here; past it this raises
                :exc:`~flightsite.db.QueryBudgetExceeded`. ``None`` runs unbudgeted.
        """
        query = page_query(
            limit=limit,
            offset=offset,
            sort=sort,
            order=order,
            icao=icao,
            from_ms=from_ms,
            to_ms=to_ms,
            interesting=interesting,
            open_only=open_only,
            q=q,
        )
        async with self._database.read_session(budget_s=budget_s) as session:
            return (await session.execute(query)).mappings().all()

    # ---------------------------------------------------------------- detail

    async def get_sighting(self, sighting_id: int) -> RowMapping | None:
        """The joined row for one sighting, or ``None`` if it doesn't exist."""
        query = (
            select(*_DETAIL_COLUMNS)
            .select_from(Sighting)
            .join(Aircraft, Aircraft.id == Sighting.aircraft_id)
            .where(Sighting.id == sighting_id)
        )
        async with self._database.read_session() as session:
            return (await session.execute(query)).mappings().first()

    async def get_events(self, sighting_id: int) -> Sequence[RowMapping]:
        """The sighting's event timeline, oldest first (SPEC §52).

        ``SightingEvent.id`` breaks a tie between two events the worker
        emitted at the same millisecond (a callsign and a squawk change on
        the same observation), so the timeline is always in the order they
        were decided rather than an arbitrary one.
        """
        query = (
            select(SightingEvent.ts_ms, SightingEvent.type, SightingEvent.payload_json)
            .where(SightingEvent.sighting_id == sighting_id)
            .order_by(SightingEvent.ts_ms, SightingEvent.id)
        )
        async with self._database.read_session() as session:
            return (await session.execute(query)).mappings().all()

    async def get_path(self, sighting_id: int, *, is_open: bool) -> tuple[TrackSample, ...]:
        """The sighting's path — decoded, timestamp-ordered — from the right source.

        Args:
            is_open: ``True`` (``ended_at`` is still ``null``) reads the
                checkpointed tail; ``False`` decodes the packed
                ``sighting_tracks`` row. See the module docstring.
        """
        if is_open:
            return await self._load_checkpoints(sighting_id)
        return await self._tracks.load_track(sighting_id)

    async def _load_checkpoints(self, sighting_id: int) -> tuple[TrackSample, ...]:
        query = (
            select(
                SightingTrackCheckpoint.ts_ms,
                SightingTrackCheckpoint.lat,
                SightingTrackCheckpoint.lon,
                SightingTrackCheckpoint.alt_ft,
                SightingTrackCheckpoint.gs_kt,
                SightingTrackCheckpoint.track_deg,
                SightingTrackCheckpoint.pos_source,
            )
            .where(SightingTrackCheckpoint.sighting_id == sighting_id)
            .order_by(SightingTrackCheckpoint.seq)
        )
        async with self._database.read_session() as session:
            rows = (await session.execute(query)).all()
        return tuple(
            TrackSample(
                ts_ms=row.ts_ms,
                latitude=row.lat,
                longitude=row.lon,
                position_source=position_source_name(row.pos_source),
                altitude_ft=row.alt_ft,
                ground_speed_kt=row.gs_kt,
                track_deg=row.track_deg,
            )
            for row in rows
        )


__all__ = [
    "DEFAULT_ORDER",
    "DEFAULT_SORT",
    "SORT_COLUMNS",
    "SightingsRepository",
]
