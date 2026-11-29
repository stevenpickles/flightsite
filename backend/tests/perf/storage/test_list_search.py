"""The list pages' ``q`` search is index-driven on slice 050's synthetic history.

Slice 083's acceptance criterion is that ``q`` answers within the analytics
query budget on a three-year dataset. A three-year dataset takes twenty
minutes to generate, so it belongs to ``flightsite-storage-qual`` (whose
query probes include the searches; ``docs/PERFORMANCE.md`` §7). What the
in-suite smoke dataset can prove, and prove independently of how busy the
machine is, is *why* the search stays flat as history grows: every table it
touches is entered through a named index, and neither ``aircraft``,
``aircraft_metadata_resolved`` nor ``sightings`` is ever read row by row
(:mod:`tests.perf.storage.test_indexes`' distinction).

The statements checked are the repositories' own, compiled — not hand-copied
SQL that could drift from what the endpoints issue. Each is planned twice:
cold, and after ``ANALYZE`` (the daily maintenance ``PRAGMA optimize`` can
write ``sqlite_stat1``, and a plan that is only good without statistics is a
plan that changes under a user overnight).

The aircraft search is also planned with each of the page's other filters
(slice 116, #323): those sit on LEFT JOINed tables, and without statistics a
filter there once became the way in, with the candidate list walked per row.

Measured on the row counts of the three-year Scenario A run
(``docs/PERFORMANCE.md`` §7.6.1) before and after rev 0018, on a development
machine: the aircraft search went from ~1 s per query (twice, with the count)
to under 10 ms for a three-character prefix and ~430 ms page-plus-count for a
single letter; a ``/sightings`` prefix matching nothing went from 1.6 s to
2 ms.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects import sqlite

from flightsite.api import history, sightings
from flightsite.api.history import AircraftHistoryRepository
from flightsite.api.sightings import SightingsRepository
from flightsite.db import Database
from flightsite.db.models import Aircraft

from .test_indexes import plan, scans_without_an_index

#: ``docs/PERFORMANCE.md``'s ``analytics_query_ms`` budget — what slice 083's
#: acceptance criterion names — applied to the smoke dataset, where it is a
#: generous ceiling rather than a measurement.
QUERY_BUDGET_MS = 500.0

#: A callsign prefix the generator's airline roster (``demo/roster.py``) uses,
#: an address prefix, a single letter (the broadest query there is) and a
#: prefix that matches nothing.
QUERIES = ("dal", "4f", "a", "zz9")


def _sql(statement: Any) -> str:
    """``statement`` as SQLite text with its parameters inlined."""
    return str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))


#: The Aircraft page's other filters, alone and together, as
#: :meth:`AircraftHistoryRepository.list_aircraft` takes them. Each is on a
#: LEFT JOINed table, which is what once let the planner drive the search from
#: that table's index and walk the whole candidate list per row (#323).
SECOND_FILTERS: tuple[tuple[str, dict[str, str]], ...] = (
    ("type", {"type_code": "b738"}),
    ("classification", {"classification": "commercial_passenger"}),
    ("operator group", {"operator_group": "delta"}),
    ("type and classification", {"type_code": "b738", "classification": "commercial_passenger"}),
)


def _aircraft_filtered(q: str, filters: dict[str, str]) -> Any:
    return history._filtered_query(
        classification=filters.get("classification"),
        operator_group=filters.get("operator_group"),
        type_code=filters.get("type_code"),
        q=q,
    )


def _aircraft_page(q: str, filters: dict[str, str] | None = None) -> str:
    filtered = _aircraft_filtered(q, filters or {})
    return _sql(
        filtered.order_by(
            history._direction(history.SORT_COLUMNS["last_seen"], "desc"),
            Aircraft.icao24.asc(),
        ).limit(50)
    )


def _aircraft_count(q: str, filters: dict[str, str] | None = None) -> str:
    filtered = _aircraft_filtered(q, filters or {})
    return _sql(select(func.count()).select_from(filtered.subquery()))


def _sightings_page(q: str) -> str:
    return _sql(sightings.page_query(limit=50, offset=0, q=q))


def _assert_aircraft_search_is_indexed(rendered: str) -> None:
    for index in (
        "sqlite_autoindex_aircraft_1",
        "ix_amr_registration_nocase",
        "ix_amr_type",
        "ix_amr_operator_nocase",
        "ix_sightings_callsign ",
        "ix_sightings_callsign_first",
    ):
        assert index in rendered, f"the aircraft search no longer reads {index}: {rendered}"
    # "Any callsign ever flown" needs no per-airframe latest-sighting lookup.
    assert "correlated" not in rendered, rendered
    for table in ("aircraft", "aircraft_metadata_resolved", "sightings"):
        assert not scans_without_an_index(rendered, table), (
            f"the aircraft search reads every {table} row: {rendered}"
        )
    # Aliased tables plan under their alias; none may be a bare scan either.
    assert not any(
        step.strip().startswith("scan ") and "using" not in step for step in rendered.split("|")
    ), f"the aircraft search scans a table: {rendered}"


def _assert_search_drives_the_filtered_list(rendered: str) -> None:
    """With a second filter, the candidate list is still the way in (#323).

    The first step reads the search's own ``aircraft`` alias through the
    candidate list. The one exception is ``operator_groups`` by its unique slug,
    which is at most one row, and then ``search_hit`` must be the very next
    step, so the list is still walked once. Either way ``search_hit`` comes
    before every outer ``aircraft``, ``aircraft_metadata_resolved`` and
    ``aircraft_classification`` lookup. The trailing ``" using"`` in those
    prefixes leaves out the ``_1``/``_2`` aliases inside the ``IN``.

    This is the guard for #323, not the ``CROSS JOIN`` alone: that only pins
    ``search_hit`` ahead of the outer ``aircraft``. A filtered LEFT JOIN that
    SQLite turns into an inner join could legally be planned ahead of
    ``search_hit``, and then the list would be walked once per row of that
    table. The planner avoids it on cost, and this assertion checks that it does.

    The plan that hung did two things this rules out: it entered through the
    second filter's index (``ix_amr_type`` or ``ix_class_mission`` on an
    equality), and it used the candidate list as an index constraint on each
    airframe lookup, ``(icao24=? AND rowid=?)``. That walked the list once per row.
    """
    _assert_aircraft_search_is_indexed(rendered)
    steps = [step.strip() for step in rendered.split("|")]
    if steps[0].startswith("search operator_groups using"):
        assert "sqlite_autoindex_operator_groups_1 (slug=?)" in steps[0], rendered
        assert len(steps) > 1 and steps[1].startswith(
            "search search_hit using integer primary key"
        ), f"operator_groups is not followed by the candidate list: {rendered}"
    else:
        assert steps[0].startswith("search search_hit using integer primary key"), (
            f"the filtered search is not entered through its candidate list: {rendered}"
        )
    hit = next(i for i, step in enumerate(steps) if step.startswith("search search_hit "))
    outer = [
        i
        for i, step in enumerate(steps)
        if step.startswith(
            (
                "search aircraft using",
                "search aircraft_metadata_resolved using",
                "search aircraft_classification using",
            )
        )
    ]
    assert all(hit < i for i in outer), (
        f"a joined table is read before the candidate list: {rendered}"
    )
    # Only on `aircraft` and its alias: after `ANALYZE` the smoke dataset reads
    # `operator_groups` as `(slug=? AND rowid=?)`, which is a join key, not the list.
    assert not any(
        step.strip().startswith(("search aircraft ", "search search_hit "))
        and "and rowid=?" in step
        for step in rendered.split("|")
    ), f"the filtered search probes the candidate list per row: {rendered}"
    assert "ix_amr_type (type_code=?)" not in rendered, rendered
    assert "ix_class_mission (mission_category=?)" not in rendered, rendered
    for table in ("aircraft_classification", "operator_groups", "search_hit"):
        assert not scans_without_an_index(rendered, table), (
            f"the filtered search reads every {table} row: {rendered}"
        )


def test_the_search_fixes_its_join_order() -> None:
    """The ``CROSS JOIN`` is what holds the candidate alias outside the filters.

    Version-independent, like the windowed-search check in this module: an inner
    ``JOIN`` there would plan the same on the smoke dataset today and leave the
    order to the planner.
    """
    for q in ("dal", "a"):
        for filters in ({}, *(dict(f) for _label, f in SECOND_FILTERS)):
            sql = _aircraft_page(q, filters)
            assert "FROM aircraft AS search_hit CROSS JOIN aircraft ON" in sql, sql
            assert "search_hit.id IN (" in sql, sql
    unsearched = _sql(
        history._filtered_query(classification=None, operator_group=None, type_code="b738")
    )
    assert "search_hit" not in unsearched, unsearched
    assert "CROSS JOIN" not in unsearched, unsearched


def _assert_sightings_search_is_indexed(rendered: str) -> None:
    assert "ix_sightings_callsign " in rendered, rendered
    assert "ix_sightings_callsign_first" in rendered, rendered
    assert "ix_sightings_aircraft" in rendered, rendered
    assert not scans_without_an_index(rendered, "sightings"), (
        f"the sightings search reads every sighting: {rendered}"
    )
    # The page-choosing query (slice 110) reads `sightings` alone, so a walk of
    # all history newest-first would show as `ix_sightings_started`, covering
    # or not; the search's own index reads must answer instead.
    assert "ix_sightings_started" not in rendered, (
        f"the sightings search walks all history newest-first: {rendered}"
    )


#: The windows the Sightings page can send: its presets resolve to both bounds,
#: and a hand-built URL may give one. A half-open `started_ms` range once planned
#: a per-airframe probe of the whole table once `sqlite_stat1` existed.
WINDOWS: tuple[tuple[str, dict[str, int | None]], ...] = (
    ("two-sided", {"from_ms": 1_700_000_000_000, "to_ms": 1_800_000_000_000}),
    ("from only", {"from_ms": 1_700_000_000_000, "to_ms": None}),
    ("to only", {"from_ms": None, "to_ms": 1_800_000_000_000}),
)


def _windowed_sightings_page(q: str, window: dict[str, int | None]) -> str:
    """The page the Sightings page actually asks for: ``q`` with a window."""
    return _sql(
        sightings.page_query(
            limit=50, offset=0, q=q, from_ms=window["from_ms"], to_ms=window["to_ms"]
        )
    )


def _assert_windowed_search_reads_the_window(rendered: str) -> None:
    """The window bounds the outer read; the search never sweeps all history.

    A ``sightings.id IN (<every match>)`` candidate list would build the whole
    history's matches to keep today's — the shape slice 112 reserves for the
    unbounded read.
    """
    assert "search sightings using index ix_sightings_started (started_ms>?" in rendered, rendered
    assert "compound query" not in rendered, rendered
    assert not scans_without_an_index(rendered, "sightings"), rendered
    assert not scans_without_an_index(rendered, "aircraft"), rendered
    assert "sightings_1" not in rendered, rendered


def test_a_windowed_search_keeps_its_callsign_terms_off_the_indexes() -> None:
    """Version-independent: SQLite 3.54 never plans the multi-index ``OR`` this guards.

    A plain ``OR`` of the indexable callsign terms is planned over those
    indexes on SQLite 3.40-3.49 whatever the window, so a revert to it passes
    on 3.54. The unary plus on both terms is what keeps the window's own index
    the way in, and the unbounded read uses none of it.
    """
    for _label, window in WINDOWS:
        sql = _windowed_sightings_page("dal", window)
        assert "+ sightings.callsign_last" in sql, sql
        assert "+ sightings.callsign_first" in sql, sql
        assert "UNION ALL" not in sql, sql
    unbounded = _sightings_page("dal")
    assert "+ sightings" not in unbounded, unbounded
    assert "UNION ALL" in unbounded, unbounded


async def _plans_hold(database: Database) -> None:
    for q in QUERIES:
        for _label, filters in (("none", {}), *SECOND_FILTERS):
            _assert_search_drives_the_filtered_list(
                await plan(database, _aircraft_page(q, filters))
            )
            _assert_search_drives_the_filtered_list(
                await plan(database, _aircraft_count(q, filters))
            )
        _assert_sightings_search_is_indexed(await plan(database, _sightings_page(q)))
        for _label, window in WINDOWS:
            _assert_windowed_search_reads_the_window(
                await plan(database, _windowed_sightings_page(q, window))
            )


async def test_the_searches_are_index_driven_without_statistics(database: Database) -> None:
    await _plans_hold(database)


@pytest.mark.perf
@pytest.mark.parametrize("q", QUERIES)
async def test_the_searches_answer_inside_the_budget(database: Database, q: str) -> None:
    """Through the repositories the endpoints call, page and count together."""
    aircraft = AircraftHistoryRepository(database)
    log = SightingsRepository(database)

    started = time.perf_counter()
    rows, total = await aircraft.list_aircraft(limit=50, offset=0, q=q)
    aircraft_ms = (time.perf_counter() - started) * 1_000.0
    started = time.perf_counter()
    await log.list_sightings(limit=50, offset=0, q=q)
    sightings_ms = (time.perf_counter() - started) * 1_000.0

    print(f"q={q!r}: aircraft {aircraft_ms:.1f} ms ({total} rows), sightings {sightings_ms:.1f} ms")
    assert aircraft_ms < QUERY_BUDGET_MS
    assert sightings_ms < QUERY_BUDGET_MS
    assert len(rows) <= 50


@pytest.mark.perf
@pytest.mark.parametrize(("label", "filters"), SECOND_FILTERS, ids=[f[0] for f in SECOND_FILTERS])
@pytest.mark.parametrize("q", ["dal", "a"])
async def test_a_filtered_search_answers_inside_the_budget(
    database: Database, q: str, label: str, filters: dict[str, str]
) -> None:
    """``q`` with a second filter, cold, page and count together (#323).

    Before slice 116, ``q=dal&type=b738`` did not finish in 15 s at three
    years without ``sqlite_stat1``; it now costs what ``q`` alone does. This
    runs before the ``ANALYZE`` test below, so it is the cold case.

    On the smoke dataset this is a ceiling, not a measurement: the candidate
    lists are too short for the per-row walk to show. The guard for #323 is
    the plan assertions (:func:`_assert_search_drives_the_filtered_list`).
    """
    started = time.perf_counter()
    rows, total = await AircraftHistoryRepository(database).list_aircraft(
        limit=50, offset=0, q=q, **filters
    )
    elapsed_ms = (time.perf_counter() - started) * 1_000.0

    print(f"q={q!r} + {label}: aircraft {elapsed_ms:.1f} ms ({total} rows)")
    assert elapsed_ms < QUERY_BUDGET_MS
    assert len(rows) <= 50


def _old_search_shape(q: str, filters: dict[str, str]) -> Any:
    """Slice 112's statement: ``aircraft.id IN (…)`` on the outer join.

    The reference for :func:`test_the_filtered_search_returns_what_the_old_shape_did`.
    On the smoke dataset it finishes, because the candidate lists are short.
    """
    conditions = history._filters(
        classification=filters.get("classification"),
        operator_group=filters.get("operator_group"),
        type_code=filters.get("type_code"),
    )
    return history._joined_query().where(*conditions, history._search_condition(q, Aircraft))


#: Sort keys from each family: indexed, text on a joined table, the address
#: tiebreaker and an unindexed nullable number.
_SORTS = (
    ("last_seen", "desc"),
    ("registration", "asc"),
    ("icao", "desc"),
    ("closest_approach_nm", "asc"),
    ("classification", "desc"),
)


async def test_the_filtered_search_returns_what_the_old_shape_did(database: Database) -> None:
    """Rows and ``total`` are unchanged by slice 116's join order.

    Values are taken from the dataset so each combination has rows to compare,
    and the operator group is whichever one the dataset has, if any.
    """
    async with database.read_session() as session:
        type_code = await session.scalar(
            text(
                "SELECT m.type_code FROM aircraft_metadata_resolved m "
                "JOIN aircraft a ON a.icao24 = m.icao24 WHERE m.type_code IS NOT NULL "
                "GROUP BY m.type_code ORDER BY count(*) DESC, m.type_code LIMIT 1"
            )
        )
        # Among airframes of that type, so the two filters together still match.
        mission = await session.scalar(
            text(
                "SELECT c.mission_category FROM aircraft_classification c "
                "JOIN aircraft_metadata_resolved m ON m.icao24 = c.icao24 "
                "JOIN aircraft a ON a.icao24 = c.icao24 WHERE m.type_code = :type_code "
                "GROUP BY c.mission_category ORDER BY count(*) DESC, c.mission_category LIMIT 1"
            ),
            {"type_code": type_code},
        )
        group = await session.scalar(
            text(
                "SELECT g.slug FROM operator_groups g JOIN aircraft_metadata_resolved m "
                "ON m.operator_group_id = g.id GROUP BY g.slug ORDER BY count(*) DESC LIMIT 1"
            )
        )
    assert type_code is not None
    assert mission is not None
    matrix: list[dict[str, str]] = [
        {},
        {"type_code": str(type_code).lower()},
        {"classification": str(mission)},
        {"type_code": str(type_code), "classification": str(mission)},
        {"operator_group": str(group) if group is not None else "delta"},
    ]

    repository = AircraftHistoryRepository(database)
    matched: set[int] = set()
    for q in (*QUERIES, "g-"):
        for index, filters in enumerate(matrix):
            old = _old_search_shape(q, filters)
            async with database.read_session() as session:
                old_total = await session.scalar(select(func.count()).select_from(old.subquery()))
            for sort, order in _SORTS:
                for limit, offset in ((50, 0), (7, 7)):
                    rows, total = await repository.list_aircraft(
                        limit=limit, offset=offset, sort=sort, order=order, q=q, **filters
                    )
                    page = (
                        old.order_by(
                            history._direction(history.SORT_COLUMNS[sort], order),
                            Aircraft.icao24.asc(),
                        )
                        .limit(limit)
                        .offset(offset)
                    )
                    async with database.read_session() as session:
                        expected = (await session.execute(page)).mappings().all()
                    context = (q, filters, sort, order, offset)
                    assert total == old_total, context
                    assert [dict(row) for row in rows] == [dict(row) for row in expected], context
                    if rows:
                        matched.add(index)
    # Not vacuous: every filter combination has rows to compare for some `q`,
    # and the operator group too when the dataset has one.
    assert matched >= {0, 1, 2, 3}, matched
    assert group is None or 4 in matched, matched


async def test_a_roster_callsign_prefix_finds_real_rows(database: Database) -> None:
    """The dataset exercises the callsign branches rather than planning empty ones."""
    rows, total = await AircraftHistoryRepository(database).list_aircraft(
        limit=50, offset=0, q="DAL"
    )
    logged = await SightingsRepository(database).list_sightings(limit=50, offset=0, q="dal")

    assert total > 0
    assert rows
    assert logged
    assert all(str(row["callsign_last"]).upper().startswith("DAL") for row in logged)


async def test_the_searches_stay_index_driven_after_analyze(database: Database) -> None:
    """Last in the module: it writes ``sqlite_stat1`` into the shared dataset."""
    async with database.writer_session() as session:
        await session.execute(text("ANALYZE"))

    await _plans_hold(database)
