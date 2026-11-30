"""The historical Aircraft page's queries — ``docs/API.md`` §3.5, SPEC §53/§56.

Unlike the live path (:mod:`flightsite.api.context`), this module reads
SQLite directly and on the request path: the Aircraft page is a paginated,
sortable view over ``aircraft`` joined to the resolved metadata and
classification tables, and there is no in-memory structure that could answer
"every aircraft this receiver has ever seen, sorted by closest approach"
without a query. Every read goes through
:meth:`~flightsite.db.engine.Database.read_session` (ADR-0001), so it can
never become a second writer and never blocks the persistence worker.

One query shape, two callers
-----------------------------

:func:`_joined_query` is the single ``SELECT`` both the list and the detail
endpoint build on: ``aircraft`` LEFT JOINed to
``aircraft_metadata_resolved`` (identity/metadata), ``operator_groups``
(the resolved operator's curated group name) and ``aircraft_classification``
(SPEC §39). ``aircraft`` is the driving table — a row here is exactly "this
receiver has heard this airframe at least once" (SPEC §53), which is what
makes the Aircraft page a *receiver history* rather than a dump of every
airframe the metadata database happens to know about. The two joined tables
cover the whole metadata database and may have no matching row for a given
address (a freshly-seen airframe with no metadata import yet, or one no
source has ever heard of); LEFT JOIN is what keeps such a row on the page
with ``null`` fields rather than dropping it (§2.7).

Sorting and pagination
-----------------------

§2.4 offset pagination over a documented column set (§3.5). Every sort adds
``icao24`` ascending as a final tiebreaker: SQLite's plan for a tied sort key
is not guaranteed stable across two reads with different ``LIMIT``/``OFFSET``
values, and an unstable tiebreak would let the same row appear on two pages
or vanish from both.

Nulls sort last in **both** directions (:func:`_direction`). Seven of the ten
documented sort keys are nullable — an airframe no metadata import has ever
heard of has no registration, type, operator or classification, and one never
seen with a position has no closest approach or maximum range — and SQLite's
default puts ``NULL`` first on ``ASC``. That made "closest approach,
ascending" answer with the aircraft that have *no* closest approach: §2.7
says a missing value is the absence of an answer, not the smallest one, so it
belongs after every real answer whichever way the column is read.

Total is computed, not omitted
-------------------------------

§2.4 allows ``/aircraft`` to omit or approximate ``total`` because an exact
filtered count can be too expensive at multi-year scale. The Aircraft page's
own table is bounded by *unique airframes ever heard*, not by sighting
volume — it grows by one row per new aircraft, not per sighting — so even
years of history keep it in the thousands, not the millions that make
``/sightings``' count expensive. One ``COUNT(*)`` over the same filtered
join is cheap at that scale, so it is computed exactly rather than omitted;
:mod:`tests.api.test_aircraft_history_perf` is the sanity check that this
premise still holds against a several-thousand-row fixture.

The open sighting, on the detail read only
-------------------------------------------

``aircraft.total_observed_ms`` counts *closed* sightings — by design; see
:mod:`flightsite.sightings.repository`. That makes it the wrong number to
publish on its own as SPEC §53's "cumulative observation duration" for an
airframe that is overhead right now, so :meth:`
AircraftHistoryRepository.get_aircraft` also selects
:data:`_OPEN_SIGHTING_STARTED_MS`, and the serializer adds the elapsed time
of the sighting still running.

It is on the detail query alone, not on :func:`_joined_query`. The list
payload has no cumulative-duration field to correct, and a correlated
subquery in the shared join would be evaluated once per row of every page —
a cost the Aircraft page would pay on every read for a column it never
renders.

Search: ``q`` (slice 083)
--------------------------

``q`` is a case-insensitive, literal *prefix* over five identifiers — ICAO
address, registration, any callsign the airframe has flown, ICAO type
designator and operator name — with the shared semantics in
:mod:`flightsite.api.search`. It filters this list only; it is not a global
search (SPEC §37, §79).

It is *not* one ``WHERE`` with five ``OR``-ed ``LIKE`` terms over the join.
That shape reads every ``aircraft`` row, and a callsign term — callsigns
live on *sightings*, not on ``aircraft`` — adds an index seek
into ``sightings`` per row on top: measured at about a second per query over
120,640 airframes and 1.64M sightings (slice 050's three-year Scenario A row
counts), paid twice because ``total`` counts the same filter. Instead
:func:`_search_condition` builds an ``id IN (…)`` from one branch per column,
each starting from an index range, so the work is bounded by how many rows
*match* rather than by how much history exists. Each searched column is its own
``UNION ALL`` branch:

* the ICAO address, from ``aircraft``'s own unique index;
* registration, type and operator, one branch each, from the
  resolved-metadata indexes (rev 0018 adds the two ``NOCASE`` ones; type reads
  ``ix_amr_type``);
* the callsign, one branch each from ``ix_sightings_callsign`` and
  ``ix_sightings_callsign_first`` (rev 0018): every airframe with *any*
  sighting whose first or last callsign starts with the query. An airliner
  flies a different flight number most days, so the callsign someone
  remembers from last week is rarely the one it flies today; "ever flown"
  finds it, "most recent" would not. Splitting a table's ``OR`` into
  one branch per column is deliberate: SQLite 3.54 stopped planning the
  multi-index ``OR`` for prefix-range ``AND LIKE`` terms and scanned the
  table, where a branch with one range reads its index on every version. The
  work is the matching sightings, not the table. Over the three-year row counts this measured
  under 10 ms for a typical prefix, ~80 ms for an airline prefix matching
  ~4,000 airframes, and ~430 ms page-plus-count for a single letter.

``total`` stays exact under ``q``: the count is taken over the same filtered
join, exactly as for the other filters.

``q`` with a second filter (slice 116, #323)
---------------------------------------------

The candidate list is not a ``WHERE`` term on the outer ``aircraft``. It is a
second, aliased ``aircraft`` (``search_hit``) that the outer join hangs off
through ``CROSS JOIN`` (:func:`_filtered_query`). The ``IN`` applies to that
alias. The reason is ``type``, ``classification`` and ``operator_group``: each
filters a LEFT JOINed table, which makes SQLite turn that join into an inner
one and free to drive the plan from it. With no ``sqlite_stat1``, SQLite did:
it read ``ix_amr_type`` or ``ix_class_mission`` first, then looked each
airframe up as ``(icao24=? AND rowid=?)``, using the ``IN`` list as an index
constraint. That walks the whole candidate list once per outer row.
``q=dal&type=b738`` did not finish in 15 s at three years (measured on 3.49
and 3.54; the slice-112 review saw the same on every version it tried).

SQLite documents that the left table of a ``CROSS JOIN`` stays in an outer
loop relative to the right table. That pins ``search_hit`` ahead of the outer
``aircraft`` and nothing more. ``search_hit`` is joined to nothing but the
outer ``aircraft``, so its only way in is the candidate list: each candidate
is read once, and the second filter is checked on the primary-key lookups that
follow. The cost is that of ``q`` alone, with or without statistics.

The documented rule does not stop a filtered LEFT JOIN, once SQLite has made
it inner, from being planned ahead of ``search_hit``. That plan would walk the
list once per row of that table again. What keeps SQLite from choosing it is
cost: with ``search_hit`` unconstrained by that table, the plan is priced as a
product of the two. Nothing guarantees that across versions, so the guard is
the plan assertion in ``tests/perf/storage/test_list_search.py``
(``_assert_search_drives_the_filtered_list``). It requires ``search_hit``
ahead of every joined-table lookup, cold and after ``ANALYZE``, for each filter
combination. The one exception is ``operator_groups`` by its unique slug, which
is at most one row. Measured at three years, cold: ``q=dal&type=b738``
about 40 ms page and about 40 ms count; ``q=a&type=b738`` about 230 ms each,
the same as ``q=a`` alone.

Sorting indexes
----------------

No migration shipped with slice 029. ``ix_aircraft_first_seen``,
``ix_aircraft_last_seen`` and ``ix_aircraft_sightings`` (``docs/DATA_MODEL.md``
§2.2) cover three of the ten documented sort keys directly; the rest —
notably ``closest_approach_nm`` and ``max_range_nm``, which carry no index —
fall back to SQLite sorting the filtered result set in memory. That is an
acceptable cost at the row counts this table reaches (see above), which the
perf test measures rather than assumes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, Join, Select, UnaryExpression, func, select, union_all
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import InstrumentedAttribute
from sqlalchemy.orm.util import AliasedClass
from sqlalchemy.sql.compiler import SQLCompiler

from flightsite.api.search import normalize_query, prefix_match
from flightsite.db import Database
from flightsite.db.models import (
    Aircraft,
    AircraftClassification,
    AircraftMetadataResolved,
    OperatorGroup,
    Sighting,
)

#: §3.5's documented sort keys, mapped to the column each one orders by.
#: Typed ``Any`` rather than ``ColumnElement[Any]``: a mapped class's
#: attributes are ``InstrumentedAttribute``, which behaves as a column
#: everywhere SQLAlchemy Core accepts one but is not itself a
#: ``ColumnElement`` subtype mypy will unify a mixed collection of them into.
SORT_COLUMNS: Final[Mapping[str, Any]] = {
    "registration": AircraftMetadataResolved.registration,
    "icao": Aircraft.icao24,
    "type": AircraftMetadataResolved.type_code,
    "operator": AircraftMetadataResolved.operator_name,
    "classification": AircraftClassification.mission_category,
    "first_seen": Aircraft.first_seen_ms,
    "last_seen": Aircraft.last_seen_ms,
    "sighting_count": Aircraft.sighting_count,
    "closest_approach_nm": Aircraft.closest_approach_nm,
    "max_range_nm": Aircraft.max_range_nm,
}

#: §3.5's documented default. Typed as the same literal
#: :data:`~flightsite.api.schemas.AircraftSortKey` / ``SortOrder`` values
#: rather than plain ``str`` so it type-checks directly as a default for
#: those query parameters.
DEFAULT_SORT: Final[Literal["last_seen"]] = "last_seen"
DEFAULT_ORDER: Final[Literal["desc"]] = "desc"

#: Every column either payload (list row or detail) needs. Selected once so
#: the list and detail queries can never drift into reading a different
#: shape of row than their shared serializers expect.
_COLUMNS: Final[tuple[Any, ...]] = (
    Aircraft.icao24,
    Aircraft.first_seen_ms,
    Aircraft.last_seen_ms,
    Aircraft.sighting_count,
    Aircraft.total_observed_ms,
    Aircraft.closest_approach_nm,
    Aircraft.max_range_nm,
    Aircraft.lowest_alt_ft,
    Aircraft.highest_alt_ft,
    Aircraft.emitter_category,
    AircraftMetadataResolved.registration,
    AircraftMetadataResolved.registration_src,
    AircraftMetadataResolved.type_code,
    AircraftMetadataResolved.type_code_src,
    AircraftMetadataResolved.model,
    AircraftMetadataResolved.model_src,
    AircraftMetadataResolved.manufacture_year,
    AircraftMetadataResolved.year_src,
    AircraftMetadataResolved.operator_name,
    AircraftMetadataResolved.operator_src,
    AircraftMetadataResolved.owner,
    AircraftMetadataResolved.owner_src,
    OperatorGroup.name.label("operator_group"),
    OperatorGroup.slug.label("operator_group_slug"),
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


#: How long the airframe's currently-open sighting, if any, has been
#: running — as the ``started_ms`` of that sighting, for the caller to
#: measure against its own "now".
#:
#: ``MIN`` rather than a bare column because a scalar subquery must yield at
#: most one row and SQL has no way to promise that from the shape of the
#: table alone. SPEC §18 gives an airframe at most one open sighting at a
#: time, so in practice the aggregate reduces to that one row; where it is
#: load-bearing is the case the invariant does not cover — a crash-recovery
#: window that left two rows open — in which the *earliest* start is the
#: honest "how long have I been watching this", and a plain column reference
#: would have made the query fail instead.
_OPEN_SIGHTING_STARTED_MS: Final[Any] = (
    select(func.min(Sighting.started_ms))
    .where(Sighting.aircraft_id == Aircraft.id, Sighting.ended_ms.is_(None))
    .correlate(Aircraft)
    .scalar_subquery()
    .label("open_sighting_started_ms")
)


def _direction(column: Any, order: str) -> UnaryExpression[Any]:
    """One sort key as an ``ORDER BY`` term, with nulls last either way.

    ``nulls_last()`` on the descending branch too, not only the ascending
    one: SQLite happens to sort ``NULL`` last on ``DESC`` already, but that
    is a property of one engine's default, not of the contract this endpoint
    publishes — saying it explicitly is what keeps "unknown is not an answer"
    true of both directions rather than true of one by accident.
    """
    ordered: UnaryExpression[Any] = column.asc() if order == "asc" else column.desc()
    return ordered.nulls_last()


class _CrossJoin(Join):
    """An inner join rendered ``CROSS JOIN``, the order SQLite will not change.

    SQLite keeps the left table of a ``CROSS JOIN`` in an outer loop relative to
    the right table. It is the documented way to fix the join order, and
    :func:`_filtered_query` relies on it for the search (see the module
    docstring, "``q`` with a second filter").
    """

    inherit_cache = True


@compiles(_CrossJoin)
def _render_cross_join(element: _CrossJoin, compiler: SQLCompiler, **kw: Any) -> str:
    # The left side is a bare aliased table, so the first " JOIN " in the
    # rendered text is this join's own keyword. `visit_join` rather than
    # rendering the three parts here: it also records the join for
    # SQLAlchemy's cartesian-product linter. It is untyped upstream and is
    # compiler internals rather than public API. If an upgrade changes it,
    # `test_the_search_fixes_its_join_order` (tests/perf/storage) fails on the
    # rendered SQL.
    rendered: str = compiler.visit_join(element, **kw)  # type: ignore[no-untyped-call]
    left, keyword, right = rendered.partition(" JOIN ")
    if not keyword:
        raise AssertionError(f"not a rendered join: {rendered}")
    return f"{left} CROSS JOIN {right}"


def _joined_query(source: Join | None = None) -> Select[Any]:
    """The shared ``aircraft`` → resolved metadata → classification join.

    ``aircraft`` drives the join (see the module docstring); the other two
    are LEFT JOINed so an airframe with no resolved metadata or no
    classification row still appears, with ``null`` fields, rather than being
    silently dropped from a receiver's own history.

    ``source`` replaces the bare ``aircraft`` at the head of the join. The
    search uses it to put its candidate alias in front (:func:`_filtered_query`).
    """
    return (
        select(*_COLUMNS)
        .select_from(Aircraft if source is None else source)
        .outerjoin(AircraftMetadataResolved, AircraftMetadataResolved.icao24 == Aircraft.icao24)
        .outerjoin(OperatorGroup, OperatorGroup.id == AircraftMetadataResolved.operator_group_id)
        .outerjoin(AircraftClassification, AircraftClassification.icao24 == Aircraft.icao24)
    )


def _search_condition(
    term: str, hit: type[Aircraft] | AliasedClass[Aircraft]
) -> ColumnElement[bool]:
    """``q``: the airframe ``hit`` matches ``term`` on any of the five identifiers.

    Built as ``hit.id IN (<union of index-driven branches>)``. See the module
    docstring for why, and for the measurement behind it. ``hit`` is the
    search's own alias of ``aircraft``, which :func:`_filtered_query` puts ahead
    of the outer join. Every table inside the ``IN`` is an alias too: an
    un-aliased ``Aircraft`` there would be auto-correlated to the outer query's
    ``aircraft`` and turn each branch into a per-row subquery, which is
    precisely the plan this shape exists to avoid.

    ``UNION ALL`` rather than ``UNION``: an airframe matching on two fields
    appears twice in the candidate list, which ``IN`` tolerates for free,
    where ``UNION`` would sort the candidates to remove duplicates first.
    """
    by_icao = aliased(Aircraft)
    by_metadata = aliased(Aircraft)
    metadata = aliased(AircraftMetadataResolved)
    flown = aliased(Sighting)

    icao_branch = select(by_icao.id).where(prefix_match(by_icao.icao24, term, fold="lower"))

    # One branch per matched column rather than one `OR` per table: SQLite
    # 3.54 stopped planning the multi-index `OR` for a prefix-range `AND LIKE`
    # term, and fell back to scanning the whole table. A branch with a single
    # range reads its index on every SQLite version.
    def metadata_branch(predicate: ColumnElement[bool]) -> Select[tuple[int]]:
        return (
            select(by_metadata.id)
            .select_from(metadata)
            .join(by_metadata, by_metadata.icao24 == metadata.icao24)
            .where(predicate)
        )

    # Any callsign ever flown: first or last of any sighting, each answered
    # from `ix_sightings_callsign` / `ix_sightings_callsign_first` — bounded
    # by the matching sightings.
    branches = (
        icao_branch,
        metadata_branch(prefix_match(metadata.registration, term, fold="nocase")),
        metadata_branch(prefix_match(metadata.type_code, term, fold="upper")),
        metadata_branch(prefix_match(metadata.operator_name, term, fold="nocase")),
        select(flown.aircraft_id).where(prefix_match(flown.callsign_last, term, fold="nocase")),
        select(flown.aircraft_id).where(prefix_match(flown.callsign_first, term, fold="nocase")),
    )
    hit_id: InstrumentedAttribute[int] = hit.id
    return hit_id.in_(union_all(*branches))


def _filters(
    *,
    classification: str | None,
    operator_group: str | None,
    type_code: str | None,
) -> list[ColumnElement[bool]]:
    """§3.5's documented equality filters as SQL predicates, combined with ``AND``.

    ``classification`` matches ``mission_category`` exactly — the same
    column the ``classification`` sort key orders by, so a filtered,
    sorted column is one consistent notion of "classification" rather than
    two. ``operator_group`` matches the curated group's *slug* (the stable,
    URL-safe identifier — ``docs/DATA_MODEL.md`` §3.5), not its display name.
    ``type`` matches the resolved ICAO type designator, normalized to
    upper case the way every stored one is. The ``q`` search is not one of
    these: it changes the join itself (:func:`_filtered_query`).
    """
    conditions: list[ColumnElement[bool]] = []
    if classification is not None:
        conditions.append(AircraftClassification.mission_category == classification)
    if operator_group is not None:
        conditions.append(OperatorGroup.slug == operator_group)
    if type_code is not None:
        conditions.append(AircraftMetadataResolved.type_code == type_code.upper())
    return conditions


def _filtered_query(
    *,
    classification: str | None,
    operator_group: str | None,
    type_code: str | None,
    q: str | None = None,
) -> Select[Any]:
    """The shared join with every §3.5 filter applied: what the page and count read.

    ``q`` is slice 083's prefix search (:func:`_search_condition`), already
    trimmed by the caller. With ``q``, the join starts from the search's own
    alias of ``aircraft``, ``CROSS JOIN``ed to the outer one on ``id``, so the
    candidate list drives the plan however many other filters there are (see
    the module docstring, "``q`` with a second filter").
    """
    conditions = _filters(
        classification=classification, operator_group=operator_group, type_code=type_code
    )
    if q is None:
        query = _joined_query()
    else:
        hit = aliased(Aircraft, name="search_hit")
        query = _joined_query(_CrossJoin(hit, Aircraft, hit.id == Aircraft.id))
        conditions.append(_search_condition(q, hit))
    return query.where(*conditions) if conditions else query


class AircraftHistoryRepository:
    """Reads the Aircraft page's list and detail queries through the database."""

    __slots__ = ("_database",)

    def __init__(self, database: Database) -> None:
        self._database = database

    async def list_aircraft(
        self,
        *,
        limit: int,
        offset: int,
        sort: str = DEFAULT_SORT,
        order: str = DEFAULT_ORDER,
        classification: str | None = None,
        operator_group: str | None = None,
        type_code: str | None = None,
        q: str | None = None,
        budget_s: float | None = None,
    ) -> tuple[Sequence[RowMapping], int]:
        """One page of the historical aircraft list, plus the filtered total.

        Args:
            sort: one of :data:`SORT_COLUMNS`'s keys — validated by the
                caller (the endpoint's ``Literal`` query parameter), so an
                unrecognized key here would be a programming error, not user
                input; :exc:`KeyError` is deliberately not caught.
            order: ``"asc"`` or ``"desc"``.
            q: the slice-083 prefix search, as the user typed it. Trimmed
                here, and blank means no search
                (:func:`flightsite.api.search.normalize_query`).
            budget_s: ADR-0020's read-statement budget in seconds, shared by
                every statement here; past it this raises
                :exc:`~flightsite.db.QueryBudgetExceeded`. ``None`` runs unbudgeted.
        """
        filtered = _filtered_query(
            classification=classification,
            operator_group=operator_group,
            type_code=type_code,
            q=normalize_query(q),
        )
        direction = _direction(SORT_COLUMNS[sort], order)

        query = filtered.order_by(direction, Aircraft.icao24.asc()).limit(limit).offset(offset)
        # Counted from the same filtered join as a subquery, rather than a
        # bare `SELECT count(*) FROM aircraft`, so a filtered count always
        # agrees with what the filtered page actually contains.
        count_query = select(func.count()).select_from(filtered.subquery())

        async with self._database.read_session(budget_s=budget_s) as session:
            rows = (await session.execute(query)).mappings().all()
            total = await session.scalar(count_query)
        return rows, int(total or 0)

    async def get_aircraft(self, icao24: str) -> RowMapping | None:
        """The joined row for one airframe, or ``None`` if never sighted.

        Carries ``open_sighting_started_ms`` beyond the shared join's columns
        — see :data:`_OPEN_SIGHTING_STARTED_MS` and the module docstring for
        why the list query does not — and ``aircraft_id``, which the metadata
        cache needs to tell whether its type count already includes this
        airframe (issue #380).
        """
        query = (
            _joined_query()
            .add_columns(_OPEN_SIGHTING_STARTED_MS, Aircraft.id.label("aircraft_id"))
            .where(Aircraft.icao24 == icao24)
        )
        async with self._database.read_session() as session:
            return (await session.execute(query)).mappings().first()


__all__ = [
    "DEFAULT_ORDER",
    "DEFAULT_SORT",
    "SORT_COLUMNS",
    "AircraftHistoryRepository",
]
