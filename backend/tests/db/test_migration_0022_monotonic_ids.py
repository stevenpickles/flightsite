"""Migration 0022: ``alert_rules`` and ``watchlists`` rebuilt with AUTOINCREMENT (#390).

Starts from the revision-0021 shape with the rows production has: rules with
matches referencing them (``alert_matches.rule_id``, no ``ON DELETE``),
watchlists with entries (``watchlist_entries.watchlist_id``, ``ON DELETE
CASCADE``), and ``alert_triggered`` activity events naming a rule id that was
deleted before the upgrade. Every FlightSite connection runs
``PRAGMA foreign_keys=ON``, so a drop under enforcement would fail on the
matches and silently cascade away every watchlist entry; these tests are what
stands between that and a release.

Then the resumability the revision promises: an interruption at each step of
each rebuild, replayed through the revision's own functions, followed by a
normal start, must land on exactly the schema, rows and high-water marks a
clean upgrade produces.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from flightsite.db import migrate
from flightsite.db.migrations import rebuild
from tests.db.harness import create_sql, database_at, table_names

REVISION = "0022"
PREVIOUS = "0021"
RULES = "alert_rules"
WATCHLISTS = "watchlists"
TABLES = (RULES, WATCHLISTS)
STAGING = {RULES: "alert_rules_rebuild", WATCHLISTS: "watchlists_rebuild"}

#: Rule ids present at upgrade time. Rule 5 was the newest and is gone; rule 7
#: was deleted too, but an ``alert_triggered`` event still names it.
RULE_IDS = (1, 2, 3, 4)
DELETED_RULE_WITH_EVENTS = 7
#: Watchlists present; a rule's conditions still name the deleted watchlist 9.
WATCHLIST_IDS = (1, 2, 3)
DELETED_WATCHLIST_NAMED_BY_A_RULE = 9

SIGHTINGS = 50

#: Wall-clock bound for the populated upgrade, and for the downgrade. A
#: regression gate on a shared CI runner, not a benchmark: the measured figure
#: is in the revision docstring.
MIGRATION_BUDGET_S = 30.0

#: Sightings in the perf fixture: four matches and four alert events each.
PERF_SIGHTINGS = 5000


def _module() -> ModuleType:
    module = migrate.script_directory().get_revision(REVISION).module
    assert isinstance(module, ModuleType)
    return module


def _seed(
    db_path: Path,
    *,
    sightings: int = SIGHTINGS,
    matches_per_sighting: int = 1,
    alert_events: int = 0,
) -> None:
    """Fill a 0021 database the way an older build wrote it (stdlib sqlite3)."""
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO aircraft (id, icao24, first_seen_ms, last_seen_ms) "
            "VALUES (1, 'ae1463', 1, 2)"
        )
        connection.executemany(
            "INSERT INTO sightings (id, aircraft_id, started_ms) VALUES (?, 1, ?)",
            [(index, index * 1000) for index in range(1, sightings + 1)],
        )
        connection.executemany(
            "INSERT INTO watchlists (id, name, description, created_ms) VALUES (?, ?, NULL, 1)",
            [(index, f"List {index}") for index in WATCHLIST_IDS],
        )
        connection.executemany(
            "INSERT INTO watchlist_entries (watchlist_id, kind, value, note, created_ms) "
            "VALUES (?, 'icao24', ?, NULL, 1)",
            [
                (watchlist, f"{watchlist:02d}{entry:04x}")
                for watchlist in WATCHLIST_IDS
                for entry in range(4)
            ],
        )
        rules = [
            (rule_id, f"Rule {rule_id}", '{"max_distance_nm":50.0,"version":2}')
            for rule_id in RULE_IDS
        ]
        rules[-1] = (
            RULE_IDS[-1],
            "Watched",
            f'{{"version":2,"watchlist_id":{DELETED_WATCHLIST_NAMED_BY_A_RULE}}}',
        )
        connection.executemany(
            "INSERT INTO alert_rules (id, name, description, severity, enabled, "
            "template_key, conditions_json, created_ms, updated_ms) "
            "VALUES (?, ?, NULL, 'high', 1, NULL, ?, 1, 2)",
            rules,
        )
        # Rule 5 existed and was deleted, so a plain rowid table would hand 5
        # out again; that is the reuse the revision ends.
        connection.executemany(
            "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, "
            "severity, reason) VALUES (?, ?, 1, ?, 'high', 'Rule')",
            [
                (rule_id, sighting, sighting * 1000)
                for sighting in range(1, sightings + 1)
                for rule_id in RULE_IDS[:matches_per_sighting]
            ],
        )
        connection.execute(
            "INSERT INTO activity_events (ts_ms, type, severity, aircraft_id, sighting_id, "
            "dedupe_key) VALUES (1, 'alert_triggered', 'high', 1, 1, ?)",
            (f"alert_triggered:{DELETED_RULE_WITH_EVENTS}:1",),
        )
        connection.executemany(
            "INSERT INTO activity_events (ts_ms, type, severity, aircraft_id, dedupe_key) "
            "VALUES (?, 'alert_triggered', 'high', 1, ?)",
            [(index, f"alert_triggered:{RULE_IDS[0]}:x{index}") for index in range(alert_events)],
        )
        # Keys that sort beside the alert events but are not theirs.
        connection.execute(
            "INSERT INTO activity_events (ts_ms, type, severity, dedupe_key) "
            "VALUES (1, 'emergency_squawk', 'critical', 'alert_triggeredx:99:1')"
        )


def _snapshot(db_path: Path) -> dict[str, list[tuple[object, ...]]]:
    """Every row of the rebuilt tables and their children."""
    with sqlite3.connect(db_path) as connection:
        return {
            table: list(connection.execute(f"SELECT * FROM {table} ORDER BY id"))
            for table in (RULES, WATCHLISTS, "watchlist_entries", "alert_matches")
        }


def _sequence(db_path: Path) -> dict[str, int]:
    with sqlite3.connect(db_path) as connection:
        return {
            str(name): int(seq)
            for name, seq in connection.execute("SELECT name, seq FROM sqlite_sequence")
        }


def _violations(db_path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(db_path) as connection:
        return list(connection.execute("PRAGMA foreign_key_check"))


def _schema(db_path: Path) -> dict[str, str]:
    """The stored SQL of every table and index touching the rebuilt tables."""
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE tbl_name IN (?, ?) ORDER BY name",
            TABLES,
        ).fetchall()
    return {str(name): str(sql) for name, sql in rows}


def _unquoted(schema: dict[str, str]) -> dict[str, str]:
    return {name: sql.replace('"', "") for name, sql in schema.items()}


def _new_ids(db_path: Path) -> tuple[int, int]:
    """Create one rule and one watchlist as the app would; their ids."""
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        rule = connection.execute(
            "INSERT INTO alert_rules (name, severity, conditions_json, created_ms, "
            "updated_ms) VALUES ('New', 'info', '{}', 3, 3) RETURNING id"
        ).fetchone()[0]
        watchlist = connection.execute(
            "INSERT INTO watchlists (name, created_ms) VALUES ('New', 3) RETURNING id"
        ).fetchone()[0]
    return int(rule), int(watchlist)


@pytest.fixture
async def populated_0021(db_path: Path) -> Path:
    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path)
    return db_path


# ----------------------------------------------------------------- the upgrade


async def test_both_tables_become_autoincrement(populated_0021: Path) -> None:
    async with database_at(populated_0021, REVISION) as database:
        assert await database.current_revision() == REVISION

    for table in TABLES:
        assert "AUTOINCREMENT" in create_sql(populated_0021, table).upper()
    assert not set(STAGING.values()) & table_names(populated_0021)


async def test_every_row_and_every_child_survives_with_its_id(populated_0021: Path) -> None:
    """Including every watchlist entry: under enforcement the drop would have
    cascaded them all away."""
    before = _snapshot(populated_0021)
    assert len(before["alert_matches"]) == SIGHTINGS
    assert len(before["watchlist_entries"]) == 4 * len(WATCHLIST_IDS)

    async with database_at(populated_0021, REVISION):
        pass

    assert _snapshot(populated_0021) == before
    assert _violations(populated_0021) == []


async def test_the_children_still_reference_the_rebuilt_tables(populated_0021: Path) -> None:
    """The foreign keys bind to the new tables: the watchlist cascade still
    works, and a match still cannot name a missing rule."""
    async with database_at(populated_0021, REVISION):
        pass

    with sqlite3.connect(populated_0021) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("DELETE FROM watchlists WHERE id = 1")
        remaining = connection.execute(
            "SELECT COUNT(*) FROM watchlist_entries WHERE watchlist_id = 1"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM alert_rules WHERE id = 1")
    assert remaining == 0


async def test_the_high_water_mark_covers_ids_still_referenced(populated_0021: Path) -> None:
    """A rule id an activity event still names, and a watchlist id a rule still
    names, are never handed out again — even though both rows were deleted
    before the upgrade."""
    async with database_at(populated_0021, REVISION):
        pass

    assert _sequence(populated_0021) == {
        RULES: DELETED_RULE_WITH_EVENTS,
        WATCHLISTS: DELETED_WATCHLIST_NAMED_BY_A_RULE,
    }
    assert _new_ids(populated_0021) == (
        DELETED_RULE_WITH_EVENTS + 1,
        DELETED_WATCHLIST_NAMED_BY_A_RULE + 1,
    )


async def test_without_dangling_references_the_mark_is_the_largest_id(db_path: Path) -> None:
    async with database_at(db_path, PREVIOUS):
        pass
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO alert_rules (id, name, severity, conditions_json, created_ms, "
            "updated_ms) VALUES (3, 'Only', 'info', '{}', 1, 1)"
        )

    async with database_at(db_path, REVISION):
        pass

    # An empty table copied by INSERT … SELECT still gets a mark, of zero.
    assert _sequence(db_path) == {RULES: 3, WATCHLISTS: 0}
    assert _new_ids(db_path) == (4, 1)


async def test_an_empty_database_upgrades_and_ids_start_at_one(db_path: Path) -> None:
    async with database_at(db_path, REVISION):
        pass

    assert _new_ids(db_path) == (1, 1)


async def test_the_rebuild_runs_with_foreign_keys_off_and_restores_them(
    populated_0021: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read back on the migration's own connection, as 0015's test does."""
    during: list[bool] = []
    after_each_change: list[bool] = []
    original_check = rebuild.check_foreign_keys
    original_set = rebuild.set_foreign_keys

    def check_spy(bind: sa.Connection, table: str) -> None:
        during.append(rebuild.foreign_keys_enabled(bind))
        original_check(bind, table)

    def set_spy(bind: sa.Connection, *, enabled: bool) -> None:
        original_set(bind, enabled=enabled)
        after_each_change.append(rebuild.foreign_keys_enabled(bind))

    monkeypatch.setattr(rebuild, "check_foreign_keys", check_spy)
    monkeypatch.setattr(rebuild, "set_foreign_keys", set_spy)

    async with database_at(populated_0021, REVISION):
        pass

    assert during == [False, False]
    assert after_each_change == [False, True, False, True]


async def test_a_dangling_match_is_raised_and_enforcement_restored(
    populated_0021: Path,
) -> None:
    """The check after the rebuild is what replaces enforcement, so it bites:
    a match naming a rule that is not there stops the upgrade at 0021."""
    with sqlite3.connect(populated_0021) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, "
            "severity, reason) VALUES (42, 1, 1, 1, 'high', 'orphan')"
        )

    with pytest.raises(rebuild.DanglingForeignKeys):
        async with database_at(populated_0021, REVISION):
            pass

    async with database_at(populated_0021, PREVIOUS) as database:
        assert await database.current_revision() == PREVIOUS


@pytest.mark.perf
async def test_the_upgrade_is_bounded_with_production_scale_children(db_path: Path) -> None:
    """Many matches and alert events: the only things the verification scans."""
    async with database_at(db_path, PREVIOUS):
        pass
    _seed(
        db_path,
        sightings=PERF_SIGHTINGS,
        matches_per_sighting=len(RULE_IDS),
        alert_events=PERF_SIGHTINGS * len(RULE_IDS),
    )

    started = time.perf_counter()
    async with database_at(db_path, REVISION):
        pass
    elapsed = time.perf_counter() - started

    assert elapsed < MIGRATION_BUDGET_S, f"upgrade took {elapsed:.2f}s"


# ---------------------------------------------------------------- the downgrade


async def test_the_downgrade_restores_plain_ids_and_keeps_every_row(
    populated_0021: Path,
) -> None:
    before = _snapshot(populated_0021)
    previous_schema = _schema(populated_0021)
    async with database_at(populated_0021, REVISION) as database:
        await database.downgrade_to(PREVIOUS)
        assert await database.current_revision() == PREVIOUS

    assert _snapshot(populated_0021) == before
    assert _violations(populated_0021) == []
    # The rename quotes the table name in the stored SQL; nothing else differs.
    assert _unquoted(_schema(populated_0021)) == _unquoted(previous_schema)
    assert RULES not in _sequence(populated_0021)

    async with database_at(populated_0021, REVISION):
        pass
    assert _snapshot(populated_0021) == before


# ------------------------------------------------------------ resumability


def _replay(db_path: Path, steps: Callable[[ModuleType, Operations], None]) -> None:
    """Leave the database as an interrupted 0022 attempt would.

    Run through Alembic's operations against the revision module itself, so
    the objects the next attempt finds are the ones the failed attempt made.
    ``alembic_version`` still names 0021.
    """
    module = _module()
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        context = MigrationContext.configure(connection)
        with Operations.context(context) as operations:
            steps(module, operations)
        connection.commit()
    engine.dispose()


def _staging_created(table: str) -> Callable[[ModuleType, Operations], None]:
    def steps(module: ModuleType, operations: Operations) -> None:
        module.CREATE[table](STAGING[table], autoincrement=True)

    return steps


def _staging_filled(table: str) -> Callable[[ModuleType, Operations], None]:
    def steps(module: ModuleType, operations: Operations) -> None:
        _staging_created(table)(module, operations)
        carried = ", ".join(module.COLUMNS[table])
        operations.execute(
            f"INSERT INTO {STAGING[table]} ({carried}) SELECT {carried} FROM {table}"
        )

    return steps


def _original_dropped(table: str) -> Callable[[ModuleType, Operations], None]:
    def steps(module: ModuleType, operations: Operations) -> None:
        _staging_filled(table)(module, operations)
        operations.drop_table(table)

    return steps


def _rules_done_then(
    then: Callable[[ModuleType, Operations], None] | None,
) -> Callable[[ModuleType, Operations], None]:
    def steps(module: ModuleType, operations: Operations) -> None:
        module.rebuild_table(RULES, autoincrement=True)
        # The rebuild restores enforcement on its way out; the attempt being
        # replayed was inside the next table's rebuild, where it is off again.
        rebuild.set_foreign_keys(operations.get_bind(), enabled=False)
        if then is not None:
            then(module, operations)

    return steps


def _both_rebuilt_no_mark(module: ModuleType, operations: Operations) -> None:
    module.rebuild_table(RULES, autoincrement=True)
    module.rebuild_table(WATCHLISTS, autoincrement=True)


INTERRUPTIONS: dict[str, Callable[[ModuleType, Operations], None]] = {
    "rules: staging created": _staging_created(RULES),
    "rules: staging filled": _staging_filled(RULES),
    "rules: original dropped, not renamed": _original_dropped(RULES),
    "rules done, watchlists not started": _rules_done_then(None),
    "watchlists: staging created": _rules_done_then(_staging_created(WATCHLISTS)),
    "watchlists: staging filled": _rules_done_then(_staging_filled(WATCHLISTS)),
    "watchlists: original dropped, not renamed": _rules_done_then(_original_dropped(WATCHLISTS)),
    "both rebuilt, high-water marks not raised": _both_rebuilt_no_mark,
}


@pytest.mark.parametrize("interruption", list(INTERRUPTIONS))
async def test_a_rerun_after_an_interruption_matches_a_clean_upgrade(
    db_path: Path, tmp_path: Path, interruption: str
) -> None:
    clean = tmp_path / "clean.sqlite3"
    async with database_at(clean, PREVIOUS):
        pass
    _seed(clean)
    async with database_at(clean, REVISION):
        pass

    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path)
    _replay(db_path, INTERRUPTIONS[interruption])
    async with database_at(db_path, PREVIOUS) as database:
        assert await database.current_revision() == PREVIOUS

    async with database_at(db_path, REVISION) as database:
        assert await database.current_revision() == REVISION

    assert _schema(db_path) == _schema(clean)
    assert _snapshot(db_path) == _snapshot(clean)
    assert _sequence(db_path) == _sequence(clean)
    assert _violations(db_path) == []
    assert not set(STAGING.values()) & table_names(db_path)


async def test_running_the_upgrade_again_on_the_new_shape_changes_nothing(
    populated_0021: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already AUTOINCREMENT is a no-op: no rebuild, and not even the pragma."""
    async with database_at(populated_0021, REVISION):
        pass
    before = (_schema(populated_0021), _snapshot(populated_0021), _sequence(populated_0021))
    toggled: list[bool] = []
    monkeypatch.setattr(
        rebuild, "set_foreign_keys", lambda bind, *, enabled: toggled.append(enabled)
    )

    _replay(populated_0021, lambda module, operations: module.upgrade())

    assert toggled == []
    assert (_schema(populated_0021), _snapshot(populated_0021), _sequence(populated_0021)) == (
        before
    )
