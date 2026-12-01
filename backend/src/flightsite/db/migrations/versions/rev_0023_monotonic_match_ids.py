"""Never reuse an alert match id (issue #395).

Slice 145. ``alert_matches.id`` was a plain ``INTEGER PRIMARY KEY``, for which
SQLite hands out ``max(rowid) + 1``: delete the newest match and its id goes to
the next match recorded. Matches are deleted by retention, by deleting a rule's
matches and by revision 0021, and a match id is held *outside* its row:

* a browser notification holds the ``match_id`` of the activity event it shows
  for up to ``sighting.close_s`` (slice 133) and then posts
  ``POST /api/internal/alerts/matches/{id}/notified``. Landing on a reused id,
  that marker silently flags a different match as notified;
* every ``alert_triggered`` and ``emergency_squawk`` activity event carries the
  match's id as ``match_id`` in its payload (issue #104), persisted for as long
  as the event is kept, and revision 0021 dereferenced it.

``AUTOINCREMENT`` makes SQLite keep a high-water mark per table in
``sqlite_sequence`` and never hand out an id at or below it. SQLite cannot add
it to an existing table, so the table is **rebuilt**, as revision 0022 rebuilt
``alert_rules`` and ``watchlists``: create the new shape under a staging name,
copy every row with its id, drop the old table, rename, create the indexes.

The indexes
-----------

``alert_matches`` carries three indexes (revision 0012): the two partial
``UNIQUE`` indexes that are the once-per-sighting-per-rule guarantee of SPEC
§48, and ``ix_amatch_matched``. Index names are global in SQLite, so the
staging table cannot carry them while the original still does; and building an
index once over the copied rows is cheaper than maintaining it row by row
during the copy. They are therefore created **after** the rename. Until they
exist the table is not finished, so "is there anything to do" asks for all
three as well as the ``AUTOINCREMENT`` keyword.

The high-water mark
-------------------

Copying the rows sets the table's ``sqlite_sequence`` entry to its largest
surviving id. Ids freed *before* this revision ran can still be held, though,
so the mark is raised to the largest ``match_id`` any ``alert_triggered`` or
``emergency_squawk`` activity event names. Only values from 1 to
:data:`MATCH_ID_CEILING` (``2**52``) count. The ceiling is absolute, not
relative to the ids in the table, so it cannot reject a real id: a rule that
recorded millions of matches and was then deleted leaves an empty table whose
events still name them all. Anything outside the range (a corrupt or
hand-edited payload naming, say, an id near ``2**63``) is ignored rather than
pinning the sequence where the next insert would fail with ``SQLITE_FULL``.
Read through
``ix_activity_type_ts`` as two type ranges, so it touches only the alert
events. A notification held across the upgrade by a tab that was already open
names an id at most that large (the event it shows was written before the
upgrade), so it can no longer land on a new match.

The mark is only ever raised, never lowered, and it is applied on every run
(including one that finds the table already rebuilt), so an interruption
between the rebuild and the mark is repaired by the next start.

Foreign keys (issue #178)
-------------------------

``alert_matches`` references ``alert_rules``, ``sightings`` and ``aircraft``,
and nothing references it. Dropping it under ``PRAGMA foreign_keys=ON`` would
not cascade anything, but the rebuild still runs inside
:func:`flightsite.db.migrations.rebuild.rebuilding`, as every rebuild does:
enforcement is turned off (read back, outside a transaction), the table is
rebuilt, ``PRAGMA foreign_key_check`` runs over it (and any table that has come
to reference it), and enforcement is restored in a ``finally``. A match whose
rule, sighting or aircraft is missing therefore stops the upgrade at 0022
rather than being carried forward unenforced.

Resumability
------------

SQLite DDL is not transactional under Alembic, so a restart after a failure
re-runs this revision over whatever the failure left. The step is decided from
``sqlite_master`` rather than assumed:

* no staging table and the table already has the target id policy → only the
  missing indexes are created, if any (no pragma is touched);
* a staging table *and* the original table → the staging table is a discarded
  partial copy: drop it and rebuild from the top;
* a staging table and *no* original table → the crash landed between the drop
  and the rename, and the staging table **is** the data: rename it into place
  and create the indexes.

In practice only the first two states, and only with an empty staging table,
come out of a real crash. On the production path (one revision stepped over,
entered outside a transaction) the staging table's ``CREATE`` commits on its
own, and pysqlite then opens a transaction at the copy's ``INSERT`` that the
drop, the rename and the index builds join: the copy, drop, rename and index
sequence commits as one transaction. A crash therefore leaves either the intact
original (beside, at most, an empty staging table) or the finished table. The
other states are handled defensively, for a driver or a run that commits
between the steps.

Cost
----

Unlike revision 0022 the rebuilt table is the large one: production holds
about 80,000 matches, and the table grows by roughly a hundred a day. The work
is one sequential copy of the table, one ``DROP``, three index builds,
``foreign_key_check`` over the table (three primary-key probes per match) and a
scan of the alert activity events for the mark. Nothing reads ``sightings``
beyond those probes, the tracks or the rollups that make up almost all of a
large database's size. **Measured** on a developer x86-64 SSD, including
opening the database: 200,000 alert matches and 200,000 alert activity events
(a 77 MB file) upgrade in 0.8 s; 80,000 of each (production's count, 30 MB)
in 0.4 s. ``tests/db/test_migration_0023_monotonic_match_ids.py`` holds a
bound. The file's total size does not enter into it, so on the production
database the expectation is a few seconds at most on a Raspberry Pi with a
cold page cache.

The drop puts the old table's pages and its three indexes' pages on the
freelist (6.6 MB at 80,000 matches, 16.5 MB at 200,000), and the database runs with
``auto_vacuum=NONE``, so ``PRAGMA incremental_vacuum`` cannot return them and
turning auto-vacuum on would itself need a ``VACUUM``. SQLite hands freed pages
to the next allocations, so the file does not grow again until they are used
up. A ``VACUUM`` of the production file is deliberately not run here.

Downgrade rebuilds the table back to a plain ``INTEGER PRIMARY KEY`` with the
same discipline. Dropping an ``AUTOINCREMENT`` table removes its
``sqlite_sequence`` row.

Revision ID: 0023
Revises: 0022
Created: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import Connection

from flightsite.db.migrations import rebuild

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "alert_matches"
STAGING = "alert_matches_rebuild"

#: Frozen here rather than imported from the models: a revision must keep
#: meaning what it meant when it was written (revision 0012's predicates).
_SEVERITY_CHECK = "severity IN ('info', 'interesting', 'high', 'critical')"
_ORIGIN_CHECK = "rule_id IS NOT NULL OR builtin_key IS NOT NULL"

#: Every column, in declaration order. The copy names them so a mismatch fails
#: loudly rather than shifting values a column over.
COLUMNS: tuple[str, ...] = (
    "id",
    "rule_id",
    "builtin_key",
    "sighting_id",
    "aircraft_id",
    "matched_ms",
    "severity",
    "reason",
    "notified",
)

#: The activity event types whose payload names a match (issue #104).
MATCH_EVENT_TYPES: tuple[str, ...] = ("alert_triggered", "emergency_squawk")

#: The largest payload ``match_id`` taken as a real, since-deleted match.
#: Absolute rather than relative to the surviving ids, so no real id is ever
#: rejected: ``2**52`` is far beyond any count of matches a receiver records.
#: Match ids reach the browser as JavaScript numbers, whose largest exactly
#: held integer (``Number.MAX_SAFE_INTEGER``) is ``2**53 - 1``; a sequence
#: raised to ``2**52`` leaves ``2**52 - 1`` later ids that are all still safe.
MATCH_ID_CEILING = 2**52


def create_alert_matches(name: str, *, autoincrement: bool) -> None:
    """Create one shape of ``alert_matches`` under ``name`` (revision 0012's columns).

    Without its indexes: see :func:`create_indexes`.
    """
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("rule_id", sa.Integer(), nullable=True),
        sa.Column("builtin_key", sa.Text(), nullable=True),
        sa.Column("sighting_id", sa.Integer(), nullable=False),
        sa.Column("aircraft_id", sa.Integer(), nullable=False),
        sa.Column("matched_ms", sa.Integer(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("notified", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint(_SEVERITY_CHECK, name="ck_alert_matches_severity"),
        sa.CheckConstraint(_ORIGIN_CHECK, name="ck_alert_matches_origin"),
        sa.ForeignKeyConstraint(["rule_id"], ["alert_rules.id"]),
        sa.ForeignKeyConstraint(["sighting_id"], ["sightings.id"]),
        sa.ForeignKeyConstraint(["aircraft_id"], ["aircraft.id"]),
        sa.PrimaryKeyConstraint("id"),
        sqlite_autoincrement=autoincrement,
    )


def _ux_rule_sighting() -> None:
    op.create_index(
        "ux_amatch_rule_sighting",
        TABLE,
        ["rule_id", "sighting_id"],
        unique=True,
        sqlite_where=sa.text("rule_id IS NOT NULL"),
    )


def _ux_builtin_sighting() -> None:
    op.create_index(
        "ux_amatch_builtin_sighting",
        TABLE,
        ["builtin_key", "sighting_id"],
        unique=True,
        sqlite_where=sa.text("builtin_key IS NOT NULL"),
    )


def _ix_matched() -> None:
    op.create_index("ix_amatch_matched", TABLE, ["matched_ms"], unique=False)


#: Revision 0012's three indexes, in its creation order.
INDEXES = {
    "ux_amatch_rule_sighting": _ux_rule_sighting,
    "ux_amatch_builtin_sighting": _ux_builtin_sighting,
    "ix_amatch_matched": _ix_matched,
}


def create_indexes(bind: Connection) -> None:
    """Create whichever of the table's indexes are missing."""
    for name, create in INDEXES.items():
        if not rebuild.has_index(bind, name):
            create()


def has_autoincrement(bind: Connection, table: str) -> bool:
    """True if ``table`` exists and was declared ``AUTOINCREMENT``."""
    sql = bind.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).scalar()
    return sql is not None and "AUTOINCREMENT" in str(sql).upper()


def rebuild_table(*, autoincrement: bool) -> None:
    """Bring ``alert_matches`` to the requested id policy, resuming any earlier attempt.

    See the module docstring for the three states this decides between.
    """
    bind = op.get_bind()
    if not rebuild.has_table(bind, STAGING) and has_autoincrement(bind, TABLE) is autoincrement:
        create_indexes(bind)
        return
    with rebuild.rebuilding(bind, TABLE):
        if rebuild.has_table(bind, STAGING):
            if rebuild.has_table(bind, TABLE):
                op.drop_table(STAGING)
            else:
                op.rename_table(STAGING, TABLE)
                if has_autoincrement(bind, TABLE) is autoincrement:
                    create_indexes(bind)
                    return
        create_alert_matches(STAGING, autoincrement=autoincrement)
        carried = ", ".join(COLUMNS)
        op.execute(f"INSERT INTO {STAGING} ({carried}) SELECT {carried} FROM {TABLE}")
        rebuild.assert_copied(bind, TABLE, STAGING)
        op.drop_table(TABLE)
        op.rename_table(STAGING, TABLE)
        create_indexes(bind)


def referenced_match_id_floor(bind: Connection) -> int:
    """The largest plausible match id an alert activity event's payload names, or 0.

    Plausible: from 1 to :data:`MATCH_ID_CEILING`. Other values are ignored,
    not clamped to the bound.
    """
    placeholders = ", ".join("?" for _ in MATCH_EVENT_TYPES)
    value = bind.exec_driver_sql(
        "SELECT MAX(match_id) FROM ("
        "SELECT CAST(json_extract(payload_json, '$.match_id') AS INTEGER) AS match_id "
        f"FROM activity_events WHERE type IN ({placeholders}) "
        "AND json_valid(payload_json)"
        ") WHERE match_id BETWEEN 1 AND ?",
        (*MATCH_EVENT_TYPES, MATCH_ID_CEILING),
    ).scalar()
    return int(value or 0)


def raise_sequence(bind: Connection, table: str, floor: int) -> None:
    """Make ``sqlite_sequence`` say at least ``floor`` for ``table``. Never lowers it."""
    if floor <= 0:
        return
    current = bind.exec_driver_sql(
        "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
    ).scalar()
    if current is None:
        bind.exec_driver_sql(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, floor)
        )
    elif int(current) < floor:
        bind.exec_driver_sql("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (floor, table))


def upgrade() -> None:
    bind = op.get_bind()
    rebuild_table(autoincrement=True)
    raise_sequence(bind, TABLE, referenced_match_id_floor(bind))


def downgrade() -> None:
    rebuild_table(autoincrement=False)
