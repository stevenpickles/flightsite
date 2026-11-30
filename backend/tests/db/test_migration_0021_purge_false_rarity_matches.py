"""Migration 0021: remove the false rarity matches recorded by issue #360.

Slice 126. The fixture is a database at 0020 populated the way the buggy
engine populated it. Every sighting matched both shipped rarity rules, and the
sighting timeline and activity feed were written as
:meth:`~flightsite.sightings.state.ActiveSighting.apply_alert_severity` and
:func:`~flightsite.activity.producers.alert_events` write them. The tests
assert that the upgrade removes exactly the false matches and what was derived
from them, reconciles each timeline to what the fixed engine would have
written, recomputes ``max_alert_severity``, and leaves every other row alone.
"""

from __future__ import annotations

import io
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from flightsite.db import migrate
from flightsite.logging import configure_logging
from tests.db.harness import database_at

REVISION = "0021"
PREVIOUS = "0020"

FIRST_EVER = 1  # info, max_sightings 1
LOCALLY_RARE = 2  # interesting, max_sightings 2
MILITARY = 3  # high, no rarity condition
RARE_MILITARY = 4  # high, classification AND max_sightings 1
WATCHLIST = 5  # interesting, no rarity condition
UNREADABLE = 6  # conditions_json that does not parse

RULES = {
    FIRST_EVER: (
        "First-ever aircraft",
        "info",
        '{"rare_aircraft":{"max_sightings":1},"version":1}',
    ),
    LOCALLY_RARE: (
        "Locally rare aircraft",
        "interesting",
        '{"rare_aircraft":{"max_sightings":2},"version":1}',
    ),
    MILITARY: ("Military aircraft", "high", '{"classification":{"military":true},"version":1}'),
    RARE_MILITARY: (
        "Rare military",
        "high",
        '{"classification":{"military":true},"rare_aircraft":{"max_sightings":1},"version":2}',
    ),
    WATCHLIST: ("Watchlist match", "interesting", '{"version":1,"watchlist_any":true}'),
    UNREADABLE: ("Broken", "high", "{not json"),
}

RANK = {"info": 0, "interesting": 1, "high": 2, "critical": 3}

EMERGENCY_REASON = "Emergency squawk 7700"


def _reason(rule_id: int) -> str:
    return f"Rule: {RULES[rule_id][0]}"


def _payload(payload: dict[str, str]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


@dataclass
class _Fixture:
    """Writes rows the way the pre-125 code wrote them."""

    connection: sqlite3.Connection
    next_sighting: int = 1
    next_match: int = 1
    #: Match ids the migration must delete.
    false_matches: set[int] = field(default_factory=set)
    standing: dict[int, str | None] = field(default_factory=dict)

    def aircraft(self, aircraft_id: int) -> int:
        self.connection.execute(
            "INSERT INTO aircraft (id, icao24, first_seen_ms, last_seen_ms) VALUES (?, ?, 1, 2)",
            (aircraft_id, f"{aircraft_id:06x}"),
        )
        return aircraft_id

    def sighting(self, aircraft_id: int, started_ms: int) -> int:
        sighting_id = self.next_sighting
        self.next_sighting += 1
        self.connection.execute(
            "INSERT INTO sightings (id, aircraft_id, started_ms, ended_ms) VALUES (?, ?, ?, ?)",
            (sighting_id, aircraft_id, started_ms, started_ms + 60_000),
        )
        self.standing[sighting_id] = None
        return sighting_id

    def cycle(
        self,
        sighting_id: int,
        at_ms: int,
        rules: list[int],
        *,
        false: tuple[int, ...] = (),
        builtin: bool = False,
        with_match_id: bool = True,
    ) -> dict[int, int]:
        """One engine cycle: matches highest severity first, then their effects."""
        aircraft_id = self.connection.execute(
            "SELECT aircraft_id FROM sightings WHERE id = ?", (sighting_id,)
        ).fetchone()[0]
        proposals: list[tuple[int | None, str, str]] = [
            (rule, RULES[rule][1], _reason(rule)) for rule in rules
        ]
        if builtin:
            proposals.append((None, "critical", EMERGENCY_REASON))
        proposals.sort(key=lambda item: -RANK[item[1]])
        ids: dict[int, int] = {}
        for rule_id, severity, reason in proposals:
            match_id = self.next_match
            self.next_match += 1
            self.connection.execute(
                "INSERT INTO alert_matches (id, rule_id, builtin_key, sighting_id, aircraft_id, "
                "matched_ms, severity, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    match_id,
                    rule_id,
                    None if rule_id is not None else "emergency_7700",
                    sighting_id,
                    aircraft_id,
                    at_ms,
                    severity,
                    reason,
                ),
            )
            if rule_id in false:
                self.false_matches.add(match_id)
            if rule_id is not None:
                ids[rule_id] = match_id
                payload: dict[str, object] = {
                    "reason": reason,
                    "severity": severity,
                    "rule_id": rule_id,
                }
                if with_match_id:
                    payload["match_id"] = match_id
                self.activity(f"alert_triggered:{rule_id}:{sighting_id}", at_ms, payload)
            else:
                self.activity(
                    f"emergency_squawk:emergency_7700:{sighting_id}",
                    at_ms,
                    {"match_id": match_id, "reason": reason},
                    event_type="emergency_squawk",
                )
            self.apply_severity(sighting_id, severity, reason, at_ms)
        return ids

    def apply_severity(self, sighting_id: int, severity: str, reason: str, at_ms: int) -> None:
        previous = self.standing[sighting_id]
        if previous is not None and RANK[severity] <= RANK[previous]:
            return
        self.standing[sighting_id] = severity
        if previous is None:
            self.event(
                sighting_id, at_ms, "alert_matched", {"severity": severity, "reason": reason}
            )
        else:
            self.event(
                sighting_id,
                at_ms,
                "alert_severity_upgraded",
                {"from": previous, "to": severity, "reason": reason},
            )
        self.connection.execute(
            "UPDATE sightings SET max_alert_severity = ? WHERE id = ?", (severity, sighting_id)
        )

    def event(self, sighting_id: int, ts_ms: int, kind: str, payload: dict[str, str]) -> None:
        self.connection.execute(
            "INSERT INTO sighting_events (sighting_id, ts_ms, type, payload_json) "
            "VALUES (?, ?, ?, ?)",
            (sighting_id, ts_ms, kind, _payload(payload)),
        )

    def activity(
        self,
        key: str,
        ts_ms: int,
        payload: dict[str, object],
        *,
        event_type: str = "alert_triggered",
    ) -> None:
        self.connection.execute(
            "INSERT INTO activity_events (ts_ms, type, severity, payload_json, dedupe_key) "
            "VALUES (?, ?, 'info', ?, ?)",
            (ts_ms, event_type, json.dumps(payload), key),
        )


@dataclass(frozen=True)
class _Seeded:
    false_matches: frozenset[int]
    sightings: dict[str, int]


T = 1_788_000_000_000
HOUR = 3_600_000


def _seed(path: Path) -> _Seeded:
    connection = sqlite3.connect(path)
    fixture = _Fixture(connection)
    connection.executemany(
        "INSERT INTO alert_rules (id, name, severity, enabled, conditions_json, created_ms, "
        "updated_ms) VALUES (?, ?, ?, 1, ?, 1, 1)",
        [(rule_id, name, severity, doc) for rule_id, (name, severity, doc) in RULES.items()],
    )
    connection.executemany(
        "INSERT INTO meta (key, value, updated_ms) VALUES (?, ?, 1)",
        [("analytics_rollup_through_day", "2026-11-28"), ("t0_ms", "1")],
    )
    rarity = [FIRST_EVER, LOCALLY_RARE]
    named: dict[str, int] = {}

    # A genuinely new airframe: both rarity matches are true.
    fixture.aircraft(1)
    named["new"] = fixture.sighting(1, T)
    fixture.cycle(named["new"], T + 1_000, rarity)

    # Two sightings with the same start: the order is (started_ms, id), so the
    # second is a second sighting. First-ever is false there, Locally rare
    # true. Its timeline already shows Locally rare, the higher severity.
    fixture.aircraft(2)
    named["pair_first"] = fixture.sighting(2, T)
    fixture.cycle(named["pair_first"], T + 1_000, rarity)
    named["pair_second"] = fixture.sighting(2, T)
    fixture.cycle(named["pair_second"], T + 2_000, rarity, false=(FIRST_EVER,))

    # A returning airframe: two earlier sightings, then six that each falsely
    # matched both rarity rules (the earlier two are its true matches).
    fixture.aircraft(3)
    first = fixture.sighting(3, T + 1 * HOUR)
    fixture.cycle(first, T + 1 * HOUR + 1_000, rarity)
    second = fixture.sighting(3, T + 2 * HOUR)
    fixture.cycle(second, T + 2 * HOUR + 1_000, rarity, false=(FIRST_EVER,))

    def returning(name: str, hour: int) -> tuple[int, int]:
        sighting_id = fixture.sighting(3, T + hour * HOUR)
        named[name] = sighting_id
        return sighting_id, T + hour * HOUR + 1_000

    # Only the false rarity matches: everything goes.
    sid, at = returning("only_false", 3)
    fixture.cycle(sid, at, rarity, false=(FIRST_EVER, LOCALLY_RARE))
    # A true high match in the same instant: its alert_matched stays as it is.
    sid, at = returning("same_instant", 4)
    fixture.cycle(sid, at, [*rarity, MILITARY], false=(FIRST_EVER, LOCALLY_RARE))
    connection.execute(
        "INSERT INTO sighting_events (sighting_id, ts_ms, type, payload_json) "
        'VALUES (?, ?, \'callsign_change\', \'{"from":"A","to":"B"}\')',
        (sid, at - 500),
    )
    # A later upgrade becomes the first alert event, so it is retyped.
    sid, at = returning("upgrade", 5)
    fixture.cycle(sid, at, rarity, false=(FIRST_EVER, LOCALLY_RARE))
    fixture.cycle(sid, at + 60_000, [MILITARY])
    # The same for a built-in emergency, which is never purged itself.
    sid, at = returning("emergency", 6)
    fixture.cycle(sid, at, rarity, false=(FIRST_EVER, LOCALLY_RARE), with_match_id=False)
    fixture.cycle(sid, at + 60_000, [], builtin=True)
    # A same-severity match wrote no event behind the false one. It gets the
    # alert_matched the fixed engine would have written.
    sid, at = returning("tie", 7)
    fixture.cycle(sid, at, rarity, false=(FIRST_EVER, LOCALLY_RARE))
    fixture.cycle(sid, at + 60_000, [WATCHLIST])
    # A rule with another condition besides rarity: false rarity is enough.
    sid, at = returning("rare_military", 8)
    fixture.cycle(sid, at, [RARE_MILITARY], false=(RARE_MILITARY,))
    # An unreadable rule's match is not a rarity match.
    sid, at = returning("unreadable", 9)
    fixture.cycle(sid, at, [UNREADABLE])
    # A deleted rule's upgrade: no match row any more, but its event stays and
    # its severity still counts.
    sid, at = returning("orphan", 10)
    fixture.cycle(sid, at, rarity, false=(FIRST_EVER, LOCALLY_RARE))
    fixture.apply_severity(sid, "high", "Rule: Deleted rule", at + 60_000)

    # A sighting with no alert at all.
    fixture.aircraft(4)
    named["quiet"] = fixture.sighting(4, T)

    connection.commit()
    connection.close()
    return _Seeded(frozenset(fixture.false_matches), named)


def _rows(path: Path, sql: str, *args: object) -> list[tuple[object, ...]]:
    with sqlite3.connect(path) as connection:
        return [tuple(row) for row in connection.execute(sql, args).fetchall()]


def _alert_events(path: Path, sighting_id: int) -> list[tuple[object, ...]]:
    return [
        (ts, kind, json.loads(str(payload)))
        for ts, kind, payload in _rows(
            path,
            "SELECT ts_ms, type, payload_json FROM sighting_events "
            "WHERE sighting_id = ? AND type LIKE 'alert%' ORDER BY ts_ms, id",
            sighting_id,
        )
    ]


def _severity(path: Path, sighting_id: int) -> object:
    return _rows(path, "SELECT max_alert_severity FROM sightings WHERE id = ?", sighting_id)[0][0]


def _snapshot(path: Path) -> dict[str, list[tuple[object, ...]]]:
    return {
        "alert_matches": _rows(path, "SELECT * FROM alert_matches ORDER BY id"),
        "sighting_events": _rows(path, "SELECT * FROM sighting_events ORDER BY id"),
        "activity_events": _rows(path, "SELECT * FROM activity_events ORDER BY id"),
        "sightings": _rows(path, "SELECT * FROM sightings ORDER BY id"),
        "meta": _rows(path, "SELECT key, value FROM meta ORDER BY key"),
        "alert_rules": _rows(path, "SELECT * FROM alert_rules ORDER BY id"),
    }


async def _seeded(path: Path) -> _Seeded:
    async with database_at(path, PREVIOUS):
        pass
    return _seed(path)


def test_this_revision_sits_directly_on_the_previous_head() -> None:
    """The linear-history rule of ``docs/DEVELOPMENT.md`` §"Parallel migrations"."""
    script = migrate.script_directory().get_revision(REVISION)

    assert script.down_revision == PREVIOUS


async def test_exactly_the_false_matches_are_deleted(db_path: Path) -> None:
    seeded = await _seeded(db_path)
    before = {int(str(row[0])) for row in _rows(db_path, "SELECT id FROM alert_matches")}

    async with database_at(db_path, REVISION):
        pass

    after = {int(str(row[0])) for row in _rows(db_path, "SELECT id FROM alert_matches")}
    assert seeded.false_matches
    assert after == before - seeded.false_matches
    # True first-ever and locally-rare survive: the new airframe's, and the
    # second sighting's locally-rare.
    kept = _rows(
        db_path,
        "SELECT sighting_id, rule_id FROM alert_matches WHERE rule_id IN (?, ?) "
        "ORDER BY sighting_id, rule_id",
        FIRST_EVER,
        LOCALLY_RARE,
    )
    new, pair_first, pair_second = (
        seeded.sightings["new"],
        seeded.sightings["pair_first"],
        seeded.sightings["pair_second"],
    )
    assert (new, FIRST_EVER) in kept
    assert (new, LOCALLY_RARE) in kept
    assert (pair_first, FIRST_EVER) in kept
    assert (pair_second, LOCALLY_RARE) in kept
    assert (pair_second, FIRST_EVER) not in kept
    # The built-in and the other rules are untouched.
    assert _rows(db_path, "SELECT COUNT(*) FROM alert_matches WHERE builtin_key IS NOT NULL") == [
        (1,)
    ]
    assert _rows(
        db_path,
        "SELECT COUNT(*) FROM alert_matches WHERE rule_id IN (?, ?, ?)",
        MILITARY,
        WATCHLIST,
        UNREADABLE,
    ) == [(4,)]
    assert _rows(
        db_path, "SELECT COUNT(*) FROM alert_matches WHERE rule_id = ?", RARE_MILITARY
    ) == [(0,)]


async def test_the_activity_events_of_the_false_matches_are_deleted(db_path: Path) -> None:
    await _seeded(db_path)

    async with database_at(db_path, REVISION):
        pass

    # Every remaining match keeps its event, and every remaining alert event
    # has its match: including the emergency sighting's, written before
    # match_id was carried.
    keys = {
        str(row[0]) for row in _rows(db_path, "SELECT dedupe_key FROM activity_events ORDER BY id")
    }
    expected = {
        f"alert_triggered:{rule_id}:{sighting_id}"
        for rule_id, sighting_id in _rows(
            db_path, "SELECT rule_id, sighting_id FROM alert_matches WHERE rule_id IS NOT NULL"
        )
    } | {
        f"emergency_squawk:{key}:{sighting_id}"
        for key, sighting_id in _rows(
            db_path,
            "SELECT builtin_key, sighting_id FROM alert_matches WHERE builtin_key IS NOT NULL",
        )
    }
    assert keys == expected


async def test_the_timelines_are_what_the_fixed_engine_would_have_written(
    db_path: Path,
) -> None:
    seeded = await _seeded(db_path)
    names = seeded.sightings
    before = {name: _alert_events(db_path, sighting) for name, sighting in names.items()}

    async with database_at(db_path, REVISION):
        pass

    events = {name: _alert_events(db_path, sighting) for name, sighting in names.items()}
    for unchanged in ("new", "pair_first", "pair_second", "same_instant", "unreadable", "quiet"):
        assert events[unchanged] == before[unchanged], unchanged
    assert events["only_false"] == []
    assert events["rare_military"] == []

    ts = before["upgrade"][1][0]
    assert events["upgrade"] == [
        (ts, "alert_matched", {"severity": "high", "reason": _reason(MILITARY)})
    ]
    ts = before["emergency"][1][0]
    assert events["emergency"] == [
        (ts, "alert_matched", {"severity": "critical", "reason": EMERGENCY_REASON})
    ]
    ts = int(str(before["tie"][0][0]))
    assert before["tie"] == [
        (ts, "alert_matched", {"severity": "interesting", "reason": _reason(LOCALLY_RARE)})
    ]
    assert events["tie"] == [
        (ts + 60_000, "alert_matched", {"severity": "interesting", "reason": _reason(WATCHLIST)})
    ]
    ts = before["orphan"][1][0]
    assert events["orphan"] == [
        (ts, "alert_matched", {"severity": "high", "reason": "Rule: Deleted rule"})
    ]
    # Events of other types are not touched.
    assert _rows(
        db_path,
        "SELECT COUNT(*) FROM sighting_events WHERE sighting_id = ? AND type = 'callsign_change'",
        names["same_instant"],
    ) == [(1,)]


async def test_max_alert_severity_is_recomputed(db_path: Path) -> None:
    seeded = await _seeded(db_path)
    names = seeded.sightings

    async with database_at(db_path, REVISION):
        pass

    assert {name: _severity(db_path, sighting) for name, sighting in names.items()} == {
        "new": "interesting",
        "pair_first": "interesting",
        "pair_second": "interesting",
        "only_false": None,
        "same_instant": "high",
        "upgrade": "high",
        "emergency": "critical",
        "tie": "interesting",
        "rare_military": None,
        "unreadable": "high",
        "orphan": "high",
        "quiet": None,
    }


async def test_the_rollup_watermark_is_dropped_and_nothing_else(db_path: Path) -> None:
    await _seeded(db_path)

    async with database_at(db_path, REVISION):
        pass

    assert _rows(db_path, "SELECT key, value FROM meta ORDER BY key") == [("t0_ms", "1")]
    assert _rows(db_path, "PRAGMA foreign_key_check") == []
    assert _rows(db_path, "PRAGMA integrity_check") == [("ok",)]
    # The candidate table was TEMP and is gone with the connection anyway,
    # but it must not have been created in the main schema.
    assert _rows(db_path, "SELECT name FROM sqlite_master WHERE name LIKE '%purge%'") == []


async def test_a_database_without_false_matches_is_untouched(db_path: Path) -> None:
    async with database_at(db_path, PREVIOUS):
        pass
    connection = sqlite3.connect(db_path)
    fixture = _Fixture(connection)
    connection.executemany(
        "INSERT INTO alert_rules (id, name, severity, enabled, conditions_json, created_ms, "
        "updated_ms) VALUES (?, ?, ?, 1, ?, 1, 1)",
        [(rule_id, name, severity, doc) for rule_id, (name, severity, doc) in RULES.items()],
    )
    connection.execute(
        "INSERT INTO meta (key, value, updated_ms) VALUES ('analytics_rollup_through_day', "
        "'2026-11-28', 1)"
    )
    fixture.aircraft(1)
    fixture.cycle(fixture.sighting(1, T), T + 1_000, [FIRST_EVER, LOCALLY_RARE, MILITARY])
    connection.commit()
    connection.close()
    before = _snapshot(db_path)

    async with database_at(db_path, REVISION):
        pass

    assert _snapshot(db_path) == before


async def test_a_second_run_changes_nothing(db_path: Path) -> None:
    await _seeded(db_path)
    async with database_at(db_path, REVISION):
        pass
    after_first = _snapshot(db_path)

    async with database_at(db_path, REVISION) as database:
        await database.downgrade_to(PREVIOUS)
        assert _snapshot(db_path) == after_first  # The downgrade is a no-op.
    async with database_at(db_path, REVISION):
        pass

    assert _snapshot(db_path) == after_first


async def test_a_leftover_false_match_is_cleaned_on_re_run(db_path: Path) -> None:
    """A false match that is all that is left of its sighting's alerts is still removed.

    Not a resumed run: the revision is one transaction, so an interrupted run
    rolls back whole and leaves nothing half-done. This is the narrower case of
    a false match whose events, severity and activity row are already gone,
    which a re-run over the downgraded (no-op) revision must clean up without
    disturbing anything else.
    """
    seeded = await _seeded(db_path)
    async with database_at(db_path, REVISION) as database:
        await database.downgrade_to(PREVIOUS)
    expected = _snapshot(db_path)
    # One false match with nothing derived from it left:
    # no event, no severity, no activity row.
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO alert_matches (rule_id, sighting_id, aircraft_id, matched_ms, severity, "
            "reason) VALUES (?, ?, 3, ?, 'interesting', ?)",
            (
                LOCALLY_RARE,
                seeded.sightings["only_false"],
                T + 3 * HOUR + 1_000,
                _reason(LOCALLY_RARE),
            ),
        )

    async with database_at(db_path, REVISION):
        pass

    assert _snapshot(db_path) == expected


async def test_a_failed_run_rolls_back_whole(db_path: Path) -> None:
    """The revision is one transaction: a failure part way leaves nothing changed."""
    await _seeded(db_path)
    before = _snapshot(db_path)
    with sqlite3.connect(db_path) as connection:
        # The first batch's activity and event writes run before this fires.
        connection.execute(
            "CREATE TRIGGER fail_purge BEFORE DELETE ON alert_matches "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )

    with pytest.raises(Exception, match="simulated failure"):
        async with database_at(db_path, REVISION):
            pass

    assert _rows(db_path, "SELECT version_num FROM alembic_version") == [(PREVIOUS,)]
    assert _snapshot(db_path) == before
    with sqlite3.connect(db_path) as connection:
        connection.execute("DROP TRIGGER fail_purge")
    async with database_at(db_path, REVISION):
        pass
    assert _rows(db_path, "SELECT version_num FROM alembic_version") == [(REVISION,)]


async def test_the_summary_reaches_the_app_log(db_path: Path) -> None:
    """The ``Purged ...`` line ``docs/INSTALL.md`` §8.1 points at is in the app's output."""
    await _seeded(db_path)
    root = logging.getLogger()
    saved_level, saved_handlers = root.level, list(root.handlers)
    stream = io.StringIO()
    try:
        configure_logging(level="INFO")
        for handler in root.handlers:
            handler.stream = stream  # type: ignore[attr-defined]
        async with database_at(db_path, REVISION):
            pass
        for handler in root.handlers:
            handler.flush()
    finally:
        root.setLevel(saved_level)
        root.handlers[:] = saved_handlers

    lines = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    purged = [line for line in lines if str(line.get("event", "")).startswith("Purged ")]
    assert len(purged) == 1
    assert purged[0]["logger"] == f"alembic.runtime.migration.{REVISION}"
    assert purged[0]["level"] == "info"
