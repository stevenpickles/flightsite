"""Migration 0023: ``alert_matches`` rebuilt with AUTOINCREMENT (#395).

Starts from the revision-0022 shape with the rows production has: rule matches
and built-in matches referencing their rule, sighting and aircraft, some of
the newest matches already deleted, and alert activity events whose payload
``match_id`` names a match that is gone. Every FlightSite connection runs
``PRAGMA foreign_keys=ON``, so the rebuild suspends enforcement and checks the
references afterwards; these tests hold it to that.

Then the resumability the revision promises: an interruption at each step of
the rebuild, replayed through the revision's own functions, followed by a
normal start, must land on exactly the schema, rows and high-water mark a
clean upgrade produces.
"""

from __future__ import annotations

import json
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
from tests.db.harness import create_sql, database_at, index_names, table_names

REVISION = "0023"
PREVIOUS = "0022"
TABLE = "alert_matches"
STAGING = "alert_matches_rebuild"
INDEXES = {"ux_amatch_rule_sighting", "ux_amatch_builtin_sighting", "ix_amatch_matched"}

RULE_IDS = (1, 2)
SIGHTINGS = 40
#: Built-in emergency matches, one per sighting for the first few sightings.
EMERGENCY_SIGHTINGS = 5
#: Matches deleted before the upgrade: the newest one, so a plain rowid table
#: would hand its id out again, and one from the middle.
DELETED_MATCH_IDS = (SIGHTINGS * len(RULE_IDS) + EMERGENCY_SIGHTINGS, 7)
SURVIVING_MAX_ID = SIGHTINGS * len(RULE_IDS) + EMERGENCY_SIGHTINGS - 1
#: Ids freed long ago that alert events still name in their payload.
DELETED_MATCH_IN_ALERT_EVENT = SURVIVING_MAX_ID + 20
DELETED_MATCH_IN_EMERGENCY_EVENT = SURVIVING_MAX_ID + 10

#: Wall-clock bound for the populated upgrade. A regression gate on a shared
#: CI runner, not a benchmark: the measured figure is in the revision docstring.
MIGRATION_BUDGET_S = 30.0

#: Sightings in the perf fixture: two rule matches and two alert events each.
PERF_SIGHTINGS = 10_000


def _module() -> ModuleType:
    module = migrate.script_directory().get_revision(REVISION).module
    assert isinstance(module, ModuleType)
    return module


def _payload(match_id: int | None) -> str:
    body: dict[str, object] = {"icao": "ae1463", "severity": "high"}
    if match_id is not None:
        body["match_id"] = match_id
    return json.dumps(body)


def _seed(db_path: Path, *, sightings: int = SIGHTINGS, events: bool = True) -> None:
    """Fill a 0022 database the way an older build wrote it (stdlib sqlite3)."""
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
            "INSERT INTO alert_rules (id, name, description, severity, enabled, "
            "template_key, conditions_json, created_ms, updated_ms) "
            "VALUES (?, ?, NULL, 'high', 1, NULL, '{\"version\":2}', 1, 2)",
            [(rule_id, f"Rule {rule_id}") for rule_id in RULE_IDS],
        )
        connection.executemany(
            "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, "
            "severity, reason, notified) VALUES (?, ?, 1, ?, 'high', 'Rule', ?)",
            [
                (rule_id, sighting, sighting * 1000, sighting % 2)
                for sighting in range(1, sightings + 1)
                for rule_id in RULE_IDS
            ],
        )
        connection.executemany(
            "INSERT INTO alert_matches (builtin_key, sighting_id, aircraft_id, matched_ms, "
            "severity, reason) VALUES ('emergency_7700', ?, 1, ?, 'critical', 'Squawk')",
            [(sighting, sighting * 1000 + 1) for sighting in range(1, EMERGENCY_SIGHTINGS + 1)],
        )
        connection.executemany(
            "DELETE FROM alert_matches WHERE id = ?", [(i,) for i in DELETED_MATCH_IDS]
        )
        if not events:
            return
        alert_events = [
            ("alert_triggered", "alert_triggered:1:1", _payload(DELETED_MATCH_IN_ALERT_EVENT)),
            (
                "emergency_squawk",
                "emergency_squawk:emergency_7700:1",
                _payload(DELETED_MATCH_IN_EMERGENCY_EVENT),
            ),
            # Written before issue #104: no match_id.
            ("alert_triggered", "alert_triggered:2:1", _payload(None)),
            # Not JSON at all; must not stop the upgrade.
            ("alert_triggered", "alert_triggered:2:2", "{not json"),
            ("alert_triggered", "alert_triggered:2:3", None),
            # Another type whose payload happens to say match_id: not a match.
            ("milestone", "milestone:x", _payload(10_000)),
        ]
        connection.executemany(
            "INSERT INTO activity_events (ts_ms, type, severity, aircraft_id, dedupe_key, "
            "payload_json) VALUES (1, ?, 'high', 1, ?, ?)",
            alert_events,
        )


def _snapshot(db_path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(db_path) as connection:
        return list(connection.execute(f"SELECT * FROM {TABLE} ORDER BY id"))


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
    """The stored SQL of the table and its indexes."""
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? ORDER BY name", (TABLE,)
        ).fetchall()
    return {str(name): str(sql) for name, sql in rows}


def _unquoted(schema: dict[str, str]) -> dict[str, str]:
    return {name: sql.replace('"', "") for name, sql in schema.items()}


def _new_match_id(db_path: Path, sighting_id: int = 1) -> int:
    """Record one match as the app would; its id."""
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        row = connection.execute(
            "INSERT INTO alert_matches (builtin_key, sighting_id, aircraft_id, matched_ms, "
            "severity, reason) VALUES ('emergency_7600', ?, 1, 9, 'high', 'New') RETURNING id",
            (sighting_id,),
        ).fetchone()
    return int(row[0])


@pytest.fixture
async def populated_0022(db_path: Path) -> Path:
    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path)
    return db_path


# ----------------------------------------------------------------- the upgrade


async def test_the_table_becomes_autoincrement_with_its_indexes(populated_0022: Path) -> None:
    async with database_at(populated_0022, REVISION) as database:
        assert await database.current_revision() == REVISION

    assert "AUTOINCREMENT" in create_sql(populated_0022, TABLE).upper()
    assert index_names(populated_0022, TABLE) == INDEXES
    assert STAGING not in table_names(populated_0022)


async def test_every_match_survives_with_its_id(populated_0022: Path) -> None:
    before = _snapshot(populated_0022)
    assert len(before) == SIGHTINGS * len(RULE_IDS) + EMERGENCY_SIGHTINGS - 2

    async with database_at(populated_0022, REVISION):
        pass

    assert _snapshot(populated_0022) == before
    assert _violations(populated_0022) == []


async def test_the_partial_unique_indexes_still_guard_once_per_sighting(
    populated_0022: Path,
) -> None:
    """SPEC §48's guarantee lives in the two partial indexes, so they must be
    back, and still partial: two built-ins on one sighting are fine, the same
    rule twice is not."""
    async with database_at(populated_0022, REVISION):
        pass

    with sqlite3.connect(populated_0022) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, "
                "severity, reason) VALUES (1, 1, 1, 1, 'high', 'Again')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO alert_matches (builtin_key, sighting_id, aircraft_id, matched_ms, "
                "severity, reason) VALUES ('emergency_7700', 1, 1, 1, 'high', 'Again')"
            )
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM alert_matches WHERE matched_ms > 5"
        ).fetchall()
    assert "ix_amatch_matched" in " ".join(str(row[-1]) for row in plan)


async def test_the_references_are_still_enforced(populated_0022: Path) -> None:
    async with database_at(populated_0022, REVISION):
        pass

    with sqlite3.connect(populated_0022) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM alert_rules WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, "
                "severity, reason) VALUES (42, 1, 1, 1, 'high', 'Orphan')"
            )


async def test_the_high_water_mark_covers_ids_alert_events_still_name(
    populated_0022: Path,
) -> None:
    """A match id an alert event's payload still names is never handed out
    again, even though the match was deleted before the upgrade. Other event
    types, events without a match_id and payloads that are not JSON are
    ignored."""
    async with database_at(populated_0022, REVISION):
        pass

    assert _sequence(populated_0022)[TABLE] == DELETED_MATCH_IN_ALERT_EVENT
    assert _new_match_id(populated_0022) == DELETED_MATCH_IN_ALERT_EVENT + 1


async def test_an_emergency_event_raises_the_mark_too(db_path: Path) -> None:
    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path, events=False)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO activity_events (ts_ms, type, severity, dedupe_key, payload_json) "
            "VALUES (1, 'emergency_squawk', 'critical', 'emergency_squawk:e:1', ?)",
            (_payload(DELETED_MATCH_IN_EMERGENCY_EVENT),),
        )

    async with database_at(db_path, REVISION):
        pass

    assert _sequence(db_path)[TABLE] == DELETED_MATCH_IN_EMERGENCY_EVENT


@pytest.mark.parametrize("implausible", [2**63 - 1, 2**53 + 1, -5, 0])
async def test_an_implausible_payload_match_id_is_ignored(db_path: Path, implausible: int) -> None:
    """A corrupt payload must not pin the sequence: near 2**63 the next insert
    would fail with SQLITE_FULL. Values above 2**53, and non-positive ones,
    are ignored; the plausible one wins."""
    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path, events=False)
    with sqlite3.connect(db_path) as connection:
        connection.executemany(
            "INSERT INTO activity_events (ts_ms, type, severity, dedupe_key, payload_json) "
            "VALUES (1, 'alert_triggered', 'high', ?, ?)",
            [
                ("alert_triggered:1:1", _payload(implausible)),
                ("alert_triggered:1:2", _payload(DELETED_MATCH_IN_ALERT_EVENT)),
            ],
        )

    async with database_at(db_path, REVISION):
        pass

    assert _sequence(db_path)[TABLE] == DELETED_MATCH_IN_ALERT_EVENT
    assert _new_match_id(db_path) == DELETED_MATCH_IN_ALERT_EVENT + 1


@pytest.mark.parametrize("referenced", [1_500_000, 2**53])
async def test_a_large_payload_id_over_an_empty_table_is_honoured(
    db_path: Path, referenced: int
) -> None:
    """A broad rule recorded over a million matches and was then deleted: the
    table is empty but the feed still names its ids. The bound is absolute, so
    none of them is rejected and none is handed out again."""
    async with database_at(db_path, PREVIOUS):
        pass
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO aircraft (id, icao24, first_seen_ms, last_seen_ms) "
            "VALUES (1, 'ae1463', 1, 2)"
        )
        connection.execute("INSERT INTO sightings (id, aircraft_id, started_ms) VALUES (1, 1, 1)")
        connection.execute(
            "INSERT INTO activity_events (ts_ms, type, severity, dedupe_key, payload_json) "
            "VALUES (1, 'alert_triggered', 'high', 'alert_triggered:1:1', ?)",
            (_payload(referenced),),
        )

    async with database_at(db_path, REVISION):
        pass

    assert _sequence(db_path)[TABLE] == referenced
    assert _new_match_id(db_path) == referenced + 1


async def test_without_events_the_mark_is_the_largest_surviving_id(db_path: Path) -> None:
    """The newest match was deleted before the upgrade and nothing names it, so
    its id is not protected; every id still in the table is."""
    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path, events=False)

    async with database_at(db_path, REVISION):
        pass

    assert _sequence(db_path)[TABLE] == SURVIVING_MAX_ID
    assert _new_match_id(db_path) == SURVIVING_MAX_ID + 1


async def test_a_deleted_newest_match_id_is_not_reused_after_the_upgrade(
    populated_0022: Path,
) -> None:
    """Issue #395 itself: delete the newest match, record another."""
    async with database_at(populated_0022, REVISION):
        pass
    newest = _new_match_id(populated_0022)
    with sqlite3.connect(populated_0022) as connection:
        connection.execute("DELETE FROM alert_matches WHERE id = ?", (newest,))

    assert _new_match_id(populated_0022) == newest + 1


async def test_an_empty_database_upgrades_and_ids_start_at_one(db_path: Path) -> None:
    async with database_at(db_path, REVISION):
        pass
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO aircraft (id, icao24, first_seen_ms, last_seen_ms) "
            "VALUES (1, 'ae1463', 1, 2)"
        )
        connection.execute("INSERT INTO sightings (id, aircraft_id, started_ms) VALUES (1, 1, 1)")

    # An empty table copied by INSERT ... SELECT still gets a mark, of zero.
    assert _sequence(db_path)[TABLE] == 0
    assert _new_match_id(db_path) == 1


async def test_the_rebuild_runs_with_foreign_keys_off_and_restores_them(
    populated_0022: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read back on the migration's own connection, as 0022's test does."""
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

    async with database_at(populated_0022, REVISION):
        pass

    assert during == [False]
    assert after_each_change == [False, True]


async def test_a_dangling_match_is_raised_and_enforcement_restored(
    populated_0022: Path,
) -> None:
    """The check after the rebuild is what replaces enforcement, so it bites:
    a match naming a rule that is not there stops the upgrade at 0022."""
    with sqlite3.connect(populated_0022) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, "
            "severity, reason) VALUES (42, 1, 1, 1, 'high', 'orphan')"
        )

    with pytest.raises(rebuild.DanglingForeignKeys):
        async with database_at(populated_0022, REVISION):
            pass

    async with database_at(populated_0022, PREVIOUS) as database:
        assert await database.current_revision() == PREVIOUS


def _seed_perf(db_path: Path, sightings: int) -> None:
    """Two rule matches and two alert events per sighting."""
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO aircraft (id, icao24, first_seen_ms, last_seen_ms) "
            "VALUES (1, 'ae1463', 1, 2)"
        )
        connection.executemany(
            "INSERT INTO sightings (id, aircraft_id, started_ms) VALUES (?, 1, ?)",
            [(index, index * 1000) for index in range(1, sightings + 1)],
        )
        connection.executemany(
            "INSERT INTO alert_rules (id, name, severity, conditions_json, created_ms, "
            "updated_ms) VALUES (?, 'Rule', 'high', '{}', 1, 2)",
            [(rule_id,) for rule_id in RULE_IDS],
        )
        connection.executemany(
            "INSERT INTO alert_matches (id, rule_id, sighting_id, aircraft_id, matched_ms, "
            "severity, reason) VALUES (?, ?, ?, 1, ?, 'high', "
            "'Rule matched: altitude below 30,000 ft within 50 nm')",
            [
                (sighting * 2 + rule_id, rule_id, sighting, sighting * 1000)
                for sighting in range(1, sightings + 1)
                for rule_id in RULE_IDS
            ],
        )
        connection.executemany(
            "INSERT INTO activity_events (ts_ms, type, severity, aircraft_id, sighting_id, "
            "dedupe_key, payload_json) VALUES (?, 'alert_triggered', 'high', 1, ?, ?, ?)",
            [
                (
                    sighting * 1000,
                    sighting,
                    f"alert_triggered:{rule_id}:{sighting}",
                    _payload(sighting * 2 + rule_id),
                )
                for sighting in range(1, sightings + 1)
                for rule_id in RULE_IDS
            ],
        )


@pytest.mark.perf
async def test_the_upgrade_is_bounded_with_production_scale_matches(db_path: Path) -> None:
    async with database_at(db_path, PREVIOUS):
        pass
    _seed_perf(db_path, PERF_SIGHTINGS)

    started = time.perf_counter()
    async with database_at(db_path, REVISION):
        pass
    elapsed = time.perf_counter() - started

    assert elapsed < MIGRATION_BUDGET_S, f"upgrade took {elapsed:.2f}s"
    assert _sequence(db_path)[TABLE] == PERF_SIGHTINGS * 2 + RULE_IDS[-1]


# ---------------------------------------------------------------- the downgrade


async def test_the_downgrade_restores_plain_ids_and_keeps_every_row(
    populated_0022: Path,
) -> None:
    before = _snapshot(populated_0022)
    previous_schema = _schema(populated_0022)
    async with database_at(populated_0022, REVISION) as database:
        await database.downgrade_to(PREVIOUS)
        assert await database.current_revision() == PREVIOUS

    assert _snapshot(populated_0022) == before
    assert _violations(populated_0022) == []
    # The rename quotes the table name in the stored SQL; nothing else differs.
    assert _unquoted(_schema(populated_0022)) == _unquoted(previous_schema)
    assert TABLE not in _sequence(populated_0022)

    async with database_at(populated_0022, REVISION):
        pass
    assert _snapshot(populated_0022) == before


# ------------------------------------------------------------ resumability


def _replay(db_path: Path, steps: Callable[[ModuleType, Operations], None]) -> None:
    """Leave the database as an interrupted 0023 attempt would.

    Run through Alembic's operations against the revision module itself, so
    the objects the next attempt finds are the ones the failed attempt made.
    ``alembic_version`` still names 0022.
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


Step = Callable[[ModuleType, Operations], None]


def _staging_created(autoincrement: bool) -> Step:
    def steps(module: ModuleType, operations: Operations) -> None:
        module.create_alert_matches(STAGING, autoincrement=autoincrement)

    return steps


def _staging_filled(autoincrement: bool) -> Step:
    def steps(module: ModuleType, operations: Operations) -> None:
        _staging_created(autoincrement)(module, operations)
        carried = ", ".join(module.COLUMNS)
        operations.execute(f"INSERT INTO {STAGING} ({carried}) SELECT {carried} FROM {TABLE}")

    return steps


def _original_dropped(autoincrement: bool) -> Step:
    def steps(module: ModuleType, operations: Operations) -> None:
        _staging_filled(autoincrement)(module, operations)
        operations.drop_table(TABLE)

    return steps


def _renamed(autoincrement: bool) -> Step:
    def steps(module: ModuleType, operations: Operations) -> None:
        _original_dropped(autoincrement)(module, operations)
        operations.rename_table(STAGING, TABLE)

    return steps


def _renamed_one_index(autoincrement: bool) -> Step:
    def steps(module: ModuleType, operations: Operations) -> None:
        _renamed(autoincrement)(module, operations)
        module.INDEXES["ux_amatch_rule_sighting"]()

    return steps


def _rebuilt_no_mark(module: ModuleType, operations: Operations) -> None:
    module.rebuild_table(autoincrement=True)


INTERRUPTIONS: dict[str, Step] = {
    "staging created": _staging_created(True),
    "staging filled": _staging_filled(True),
    "original dropped, not renamed": _original_dropped(True),
    "renamed, no indexes": _renamed(True),
    "renamed, one index of three": _renamed_one_index(True),
    "rebuilt, high-water mark not raised": _rebuilt_no_mark,
}

DOWNGRADE_INTERRUPTIONS: dict[str, Step] = {
    "staging created": _staging_created(False),
    "staging filled": _staging_filled(False),
    "original dropped, not renamed": _original_dropped(False),
    "renamed, one index of three": _renamed_one_index(False),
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
    assert STAGING not in table_names(db_path)


@pytest.mark.parametrize("interruption", list(DOWNGRADE_INTERRUPTIONS))
async def test_a_downgrade_rerun_after_an_interruption_matches_a_clean_downgrade(
    db_path: Path, tmp_path: Path, interruption: str
) -> None:
    """The downgrade is a rebuild too, and resumes the same way."""
    clean = tmp_path / "clean.sqlite3"
    async with database_at(clean, PREVIOUS):
        pass
    _seed(clean)
    async with database_at(clean, REVISION) as database:
        await database.downgrade_to(PREVIOUS)

    async with database_at(db_path, PREVIOUS):
        pass
    _seed(db_path)
    async with database_at(db_path, REVISION):
        pass
    _replay(db_path, DOWNGRADE_INTERRUPTIONS[interruption])

    async with database_at(db_path, REVISION) as database:
        assert await database.current_revision() == REVISION
        await database.downgrade_to(PREVIOUS)
        assert await database.current_revision() == PREVIOUS

    assert "AUTOINCREMENT" not in create_sql(db_path, TABLE).upper()
    assert _schema(db_path) == _schema(clean)
    assert _snapshot(db_path) == _snapshot(clean)
    assert _sequence(db_path) == _sequence(clean)
    assert _violations(db_path) == []
    assert STAGING not in table_names(db_path)


async def test_running_the_upgrade_again_on_the_new_shape_changes_nothing(
    populated_0022: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already AUTOINCREMENT with every index is a no-op: no rebuild, and not
    even the pragma."""
    async with database_at(populated_0022, REVISION):
        pass
    before = (_schema(populated_0022), _snapshot(populated_0022), _sequence(populated_0022))
    toggled: list[bool] = []
    monkeypatch.setattr(
        rebuild, "set_foreign_keys", lambda bind, *, enabled: toggled.append(enabled)
    )

    _replay(populated_0022, lambda module, operations: module.upgrade())

    assert toggled == []
    assert (_schema(populated_0022), _snapshot(populated_0022), _sequence(populated_0022)) == (
        before
    )
