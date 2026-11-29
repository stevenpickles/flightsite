"""The Sightings list's plans are the same with or without ``ANALYZE`` statistics.

Two defects, both measured on slice 050's three-year Scenario A volume
(1.64M sightings; ``docs/design/110-sightings-query-cost.md``):

* **#241.** Once ``sqlite_stat1`` existed — and the daily maintenance
  ``PRAGMA optimize`` can write it — the default page (``started_at``
  descending, no filter) stopped walking ``ix_sightings_started`` and planned
  ``SCAN aircraft`` → ``SEARCH sightings USING INDEX ix_sightings_aircraft`` →
  sort every row: 2.8 s for a page the index answers in 0.3 ms.
* **#272.** The unindexed numeric sorts walked ``ix_sightings_aircraft`` and
  fetched every sighting by rowid in airframe order to feed a sort of the full
  display rows: 10-18 s, against 0.5 s for one pass over the table.

Slice 110 makes :func:`flightsite.api.sightings.page_query` a deferred join:
an inner query chooses the page's ids from ``sightings`` (joined to the
metadata only for the three text keys), and the display join runs over just
those rows. These tests pin that shape on the statement the endpoint itself
compiles, three ways:

1. without statistics (a fresh install);
2. after ``ANALYZE`` of the in-suite smoke dataset;
3. with the ``sqlite_stat1`` rows ANALYZE wrote for the three-year dataset
   injected — the statistics that actually produced #241's plan, which a
   fortnight of smoke traffic is too small to provoke on its own.

Plans, not wall-clock: they do not vary with how busy the runner is. The
module-scoped dataset is shared, so the tests run in file order — cold first.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects import sqlite

from flightsite.api.sightings import SORT_COLUMNS, page_query
from flightsite.db import Database

from .conftest import Dataset
from .test_indexes import plan, scans_without_an_index

#: ``sqlite_stat1`` as ``ANALYZE`` wrote it for slice 050's three-year Scenario
#: A history (1,642,515 sightings, 120,640 airframes; slice 110's measurement).
THREE_YEAR_STAT1: tuple[tuple[str, str, str], ...] = (
    ("sightings", "ix_sightings_callsign_first", "1642515 15 1"),
    ("sightings", "ix_sightings_callsign", "1642515 15 1"),
    ("sightings", "ix_sightings_max_range", "1642515 1 1"),
    ("sightings", "ix_sightings_open", "0 0"),
    ("sightings", "ix_sightings_started", "1642515 1"),
    ("sightings", "ix_sightings_aircraft", "1642515 14 1"),
    ("aircraft", "ix_aircraft_sightings", "120640 554"),
    ("aircraft", "ix_aircraft_last_seen", "120640 1"),
    ("aircraft", "ix_aircraft_first_seen", "120640 1"),
    ("aircraft", "sqlite_autoindex_aircraft_1", "120640 1"),
    ("aircraft_metadata_resolved", "ix_amr_operator_nocase", "94260 2357"),
    ("aircraft_metadata_resolved", "ix_amr_registration_nocase", "94260 2"),
    ("aircraft_metadata_resolved", "ix_amr_opgroup", "94260 2357"),
    ("aircraft_metadata_resolved", "ix_amr_type", "94260 1886"),
    ("aircraft_metadata_resolved", "ix_amr_registration", "94260 2"),
    ("aircraft_metadata_resolved", "aircraft_metadata_resolved", "94260 1"),
    ("aircraft_classification", "ix_class_mission", "10234 5117"),
    ("aircraft_classification", "ix_class_law", "0 0"),
    ("aircraft_classification", "ix_class_gov", "3556 3556"),
    ("aircraft_classification", "ix_class_mil", "6678 6678"),
    ("aircraft_classification", "aircraft_classification", "10234 1"),
    ("operator_groups", "sqlite_autoindex_operator_groups_1", "40 1"),
)

#: Every sort key the endpoint publishes, in both directions.
SORTS = tuple((sort, order) for sort in SORT_COLUMNS for order in ("desc", "asc"))

#: The keys an index on ``sightings`` serves directly.
INDEXED_SORTS = {"started_at": "ix_sightings_started", "max_range_nm": "ix_sightings_max_range"}

#: The keys that order by joined metadata, so the page-choosing query joins.
METADATA_SORTS = {"tail", "aircraft_type", "operator"}

#: A window's lower bound — any value works for planning.
WINDOW_FROM_MS = 1_754_000_000_000
WINDOW_TO_MS = 1_756_600_000_000

#: Window shapes, and how ``EXPLAIN QUERY PLAN`` names the range each reads.
WINDOWS: tuple[tuple[dict[str, int], str], ...] = (
    ({"from_ms": WINDOW_FROM_MS, "to_ms": WINDOW_TO_MS}, "started_ms>? and started_ms<?"),
    ({"from_ms": WINDOW_FROM_MS}, "started_ms>?"),
    ({"to_ms": WINDOW_TO_MS}, "started_ms<?"),
)


def _sql(**params: Any) -> str:
    statement = page_query(limit=50, offset=0, **params)
    return str(statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))


def _split(rendered: str) -> tuple[str, str]:
    """The page-choosing query's steps, and the display join's.

    SQLite plans the inner query as the ``page`` subquery — a co-routine on
    3.49 and later, materialized on 3.40 (production's Debian bookworm
    libsqlite3) — then scans that page and joins each of its rows.
    """
    prefix = next((p for p in _PAGE_PREFIXES if rendered.startswith(p)), None)
    assert prefix is not None, f"no longer a deferred join: {rendered}"
    inner, marker, outer = rendered.partition("| scan page")
    assert marker, f"the page is not what drives the display join: {rendered}"
    return inner.removeprefix(prefix).strip(), outer


#: How the page subquery's plan opens, per SQLite version.
_PAGE_PREFIXES = ("co-routine page |", "materialize page |")


def _assert_display_join(outer: str, rendered: str) -> None:
    """Only the page's rows are joined: each by primary key, nothing scanned."""
    steps = [step.strip() for step in outer.split("|") if step.strip()]
    assert steps[0] == "search sightings using integer primary key (rowid=?)", rendered
    assert "search aircraft using integer primary key (rowid=?) left-join" in outer, rendered
    assert not any(step.startswith("scan") for step in steps), rendered


async def _assert_plans(database: Database, *, exact_full_pass: bool = True) -> None:
    for sort, order in SORTS:
        rendered = await plan(database, _sql(sort=sort, order=order))
        inner, outer = _split(rendered)
        _assert_display_join(outer, rendered)
        label = f"{sort} {order}: {rendered}"
        # #241: sightings drives — aircraft is never scanned whole with the
        # sightings found through it.
        assert inner.startswith("scan sightings"), label
        assert not scans_without_an_index(rendered, "aircraft"), label
        if sort in INDEXED_SORTS:
            # Read in index order, and stop after one page: no sort of the
            # table. (Descending still sorts within groups of equal keys —
            # "for last term", or "for right part" on 3.40 — because `id`
            # breaks ties ascending.)
            assert f"scan sightings using covering index {INDEXED_SORTS[sort]}" in inner, label
            assert "use temp b-tree for order by" not in inner, label
        elif sort in METADATA_SORTS:
            assert "search aircraft using integer primary key" in inner, label
            assert "search aircraft_metadata_resolved using primary key" in inner, label
        elif exact_full_pass:
            # #272: one pass over the table and a sort of bare keys — not an
            # index walk fetching every sighting by rowid in airframe order.
            assert inner == "scan sightings | use temp b-tree for order by", label
        else:
            # Statistics of a 560-row table: SQLite 3.40 (production's Debian
            # libsqlite3) may cost a full walk of another index as cheaper —
            # at that size every plan is microseconds, and from fermi's size
            # up (90 days, ~135k sightings) it scans the table again. What
            # must hold regardless is that sightings is read alone.
            assert "aircraft" not in inner, label
            assert inner.endswith("use temp b-tree for order by"), label

    # A time window (the page's default since slice 098) is entered by its
    # range, whatever the sort — two-sided and one-sided alike. No index walk
    # at all: a one-sided window once let `ix_sightings_max_range` drive and
    # read all history when the window held less than a page (8-9 s).
    for window, signature in WINDOWS:
        for sort, order in SORTS:
            rendered = await plan(database, _sql(sort=sort, order=order, **window))
            inner, outer = _split(rendered)
            _assert_display_join(outer, rendered)
            label = f"{sort} {order} over {window}: {rendered}"
            assert f"ix_sightings_started ({signature})" in inner, label
            assert "scan sightings" not in inner, label
            assert not scans_without_an_index(rendered, "aircraft"), label

    # The open filter and one aircraft's log are entered by their own index,
    # whatever the sort.
    for sort, order in SORTS:
        rendered = await plan(database, _sql(sort=sort, order=order, open_only=True))
        inner, outer = _split(rendered)
        _assert_display_join(outer, rendered)
        assert "ix_sightings_open (ended_ms=?)" in inner, f"{sort} {order}: {rendered}"
        assert "scan sightings" not in inner, f"{sort} {order}: {rendered}"

        rendered = await plan(database, _sql(sort=sort, order=order, icao="abc123"))
        inner, outer = _split(rendered)
        _assert_display_join(outer, rendered)
        assert "ix_sightings_aircraft (aircraft_id=?)" in inner, f"{sort} {order}: {rendered}"
        assert "scan sightings" not in inner, f"{sort} {order}: {rendered}"

    # A search inside a window stays bounded: by the window's range, or by
    # the search's own index reads — never a walk of all history.
    # With `q`, `_filters` closes a one-sided window (slice 112), so every
    # shape reads a two-sided `started_ms` range — never the multi-index `OR`
    # over the callsign indexes (every match in all history) nor the
    # unbounded `UNION ALL` candidate list.
    for window, _signature in WINDOWS:
        for q in ("dal", "a", "zz9"):
            rendered = await plan(database, _sql(q=q, **window))
            inner, outer = _split(rendered)
            _assert_display_join(outer, rendered)
            label = f"q={q!r} over {window}: {rendered}"
            assert "ix_sightings_started (started_ms>? and started_ms<?)" in inner, label
            assert "multi-index or" not in inner, label
            assert "compound query" not in inner, label
            assert not scans_without_an_index(inner, "sightings"), label
            # The plan dev's single joined SELECT chose for a one-sided window
            # under statistics: every airframe, then its sightings.
            assert not scans_without_an_index(rendered, "aircraft"), rendered

    # One aircraft's log: the address resolves once, then its own index range.
    for sort in ("started_at", "tail"):
        rendered = await plan(database, _sql(icao="abc123", sort=sort))
        inner, outer = _split(rendered)
        _assert_display_join(outer, rendered)
        assert "ix_sightings_aircraft (aircraft_id=?)" in inner, rendered
        assert "sqlite_autoindex_aircraft_1 (icao24=?)" in inner, rendered
        assert not scans_without_an_index(rendered, "sightings"), rendered


async def test_plans_hold_without_statistics(database: Database) -> None:
    async with database.read_session() as session:
        present = (
            await session.execute(
                text("SELECT count(*) FROM sqlite_master WHERE name = 'sqlite_stat1'")
            )
        ).scalar_one()
    assert present == 0
    await _assert_plans(database)


async def test_plans_hold_after_analyze(database: Database, dataset: Dataset) -> None:
    """Writes ``sqlite_stat1`` into the module's dataset: runs after the cold test."""
    async with database.writer_session() as session:
        await session.execute(text("ANALYZE"))
    await database.dispose()

    # A new engine, so every connection loads the statistics just written.
    instance = Database(dataset.path)
    try:
        await _assert_plans(instance, exact_full_pass=False)
    finally:
        await instance.dispose()


async def test_plans_hold_under_three_year_statistics(database: Database, dataset: Dataset) -> None:
    """The statistics that produced #241's full scan, on the smoke schema."""
    async with database.writer_session() as session:
        await session.execute(text("ANALYZE"))
        await session.execute(text("DELETE FROM sqlite_stat1"))
        for table, index, stat in THREE_YEAR_STAT1:
            await session.execute(
                text("INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES (:t, :i, :s)"),
                {"t": table, "i": index, "s": stat},
            )
    await database.dispose()

    instance = Database(dataset.path)
    try:
        async with instance.read_session() as session:
            loaded = (
                await session.execute(
                    text("SELECT stat FROM sqlite_stat1 WHERE idx = 'ix_sightings_started'")
                )
            ).scalar_one()
        assert loaded == "1642515 1"
        await _assert_plans(instance)
    finally:
        await instance.dispose()
