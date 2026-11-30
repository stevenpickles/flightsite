"""Never reuse an alert rule id or a watchlist id (issue #390).

Slice 135. ``alert_rules.id`` and ``watchlists.id`` were plain ``INTEGER
PRIMARY KEY`` columns, for which SQLite hands out ``max(rowid) + 1``: delete
the newest row and its id goes to the next one created. Both ids are used as
keys *outside* their own rows, so a reused id inherits whatever those keys
still said about the deleted row:

* the alert engine's per-sighting dedupe key ``rule:{id}``, which survives a
  rule set reload (so a re-created rule stayed silent for every aircraft the
  deleted rule had matched in its open sighting — the bug in #390);
* the activity feed's ``alert_triggered:{rule_id}:{sighting_id}`` dedupe key,
  which is persisted and outlives the rule, so a re-created rule's feed event
  for the same sighting would be refused as a duplicate;
* a rule's ``watchlist_id`` condition, which lives in ``conditions_json`` and is
  resolved to a watchlist when the rule set is compiled. A rule still naming a
  deleted watchlist is reported as unresolved; with reuse it would silently
  start matching whatever watchlist was created next.

``AUTOINCREMENT`` makes SQLite keep a high-water mark per table in
``sqlite_sequence`` and never hand out an id at or below it. SQLite cannot add
it to an existing table, so both tables are **rebuilt**: create the new shape
under a staging name, copy every row with its id, drop the old table, rename.
The engine-side half of the fix (pruning a deleted rule's keys from the fired
sets) is in :meth:`flightsite.alerts.engine.AlertEngine.set_rules`.

The high-water mark
-------------------

Copying the rows sets each table's ``sqlite_sequence`` entry to its largest
surviving id. Ids freed *before* this revision ran can still be referenced,
though, so the mark is raised to cover them:

* ``alert_rules``: the largest rule id named by an ``alert_triggered`` activity
  event's dedupe key. Read through the ``UNIQUE`` index on ``dedupe_key`` as a
  prefix range, so it touches only the alert events.
* ``watchlists``: the largest ``watchlist_id`` any rule's conditions name.

The mark is only ever raised, never lowered, and it is applied on every run
(including one that finds the tables already rebuilt), so an interruption
between the rebuild and the mark is repaired by the next start.

Foreign keys (issue #178)
-------------------------

``alert_matches.rule_id`` references ``alert_rules.id`` and
``watchlist_entries.watchlist_id`` references ``watchlists.id`` — the second
with ``ON DELETE CASCADE``. Every FlightSite connection runs
``PRAGMA foreign_keys=ON``, under which ``DROP TABLE watchlists`` would
**delete every watchlist entry** and ``DROP TABLE alert_rules`` would fail on
the production database's match rows. Each rebuild therefore runs inside
:func:`flightsite.db.migrations.rebuild.rebuilding`: enforcement is turned off
(read back, outside a transaction), the table is rebuilt, ``PRAGMA
foreign_key_check`` runs over it and every table referencing it, and
enforcement is restored in a ``finally``.

Resumability
------------

SQLite DDL is not transactional under Alembic, so a restart after a failure
re-runs this revision over whatever the failure left. Each table's step is
decided from ``sqlite_master`` rather than assumed:

* no staging table and the table already has the target shape → nothing to do
  (no pragma is touched);
* a staging table *and* the original table → the staging table is a discarded
  partial copy: drop it and rebuild from the top;
* a staging table and *no* original table → the crash landed between the drop
  and the rename, and the staging table **is** the data: rename it into place.
  It already has the target shape, so that is the whole step.

Cost
----

Both tables hold human-scale row counts (rules and watchlists are configured
by hand through the UI), so the copy, the drop and the rename are each a few
pages. What scales with history is the verification: ``foreign_key_check``
over ``alert_matches`` (three primary-key probes per match) and
``watchlist_entries``, and the prefix scan of the alert activity events. Nothing
reads ``sightings``, the tracks or the rollups that make up almost all of a
large database's size. **Measured** on a developer x86-64 SSD, including
opening the database: 200,000 alert matches and 200,000 alert activity events
(a 49 MB file) upgrade in 0.18 s; 400,000 of each (99 MB) in 0.22 s.
``tests/db/test_migration_0022_monotonic_ids.py`` holds a bound. The file's
total size does not enter into it, so on the production database (1.3 GB) the
expectation is well under a second on a desktop and a few seconds at most on
a Raspberry Pi with a cold page cache.

Each drop puts the old table's pages on the freelist, and the database runs
with ``auto_vacuum=NONE``, so ``PRAGMA incremental_vacuum`` cannot return them
and turning auto-vacuum on would itself need a ``VACUUM``. No ordering avoids
it: the copy needs the old table and the new one at once, and the last drop
has nothing after it to reuse its pages. They are a few pages (two on a fresh
database: ``watchlists`` and its ``UNIQUE`` index; the ``alert_rules`` page is
reused by the ``watchlists`` staging table), and SQLite hands them to the next
allocation. A ``VACUUM`` of the production file is deliberately not run here.

Downgrade rebuilds both tables back to plain ``INTEGER PRIMARY KEY`` with the
same discipline. Dropping an ``AUTOINCREMENT`` table removes its
``sqlite_sequence`` row; the (then empty) ``sqlite_sequence`` table itself is
SQLite's and stays.

Revision ID: 0022
Revises: 0021
Created: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import Connection

from flightsite.db.migrations import rebuild

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ALERT_RULES = "alert_rules"
WATCHLISTS = "watchlists"

#: Staging name for each rebuilt table.
STAGING = {ALERT_RULES: "alert_rules_rebuild", WATCHLISTS: "watchlists_rebuild"}

#: Frozen here rather than imported from the models: a revision must keep
#: meaning what it meant when it was written (revision 0012's predicate).
_SEVERITY_CHECK = "severity IN ('info', 'interesting', 'high', 'critical')"

#: Every column of each table, in declaration order. The copy names them so a
#: mismatch fails loudly rather than shifting values a column over.
COLUMNS: dict[str, tuple[str, ...]] = {
    ALERT_RULES: (
        "id",
        "name",
        "description",
        "severity",
        "enabled",
        "template_key",
        "conditions_json",
        "created_ms",
        "updated_ms",
    ),
    WATCHLISTS: ("id", "name", "description", "created_ms"),
}

#: The dedupe-key prefix of an ``alert_triggered`` activity event, and the key
#: just past every such key (``;`` sorts immediately after ``:``).
_ALERT_EVENT_PREFIX = "alert_triggered:"
_ALERT_EVENT_END = "alert_triggered;"


def create_alert_rules(name: str, *, autoincrement: bool) -> None:
    """Create one shape of ``alert_rules`` under ``name`` (revision 0012's columns)."""
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("template_key", sa.Text(), nullable=True),
        sa.Column("conditions_json", sa.Text(), nullable=False),
        sa.Column("created_ms", sa.Integer(), nullable=False),
        sa.Column("updated_ms", sa.Integer(), nullable=False),
        sa.CheckConstraint(_SEVERITY_CHECK, name="ck_alert_rules_severity"),
        sa.PrimaryKeyConstraint("id"),
        sqlite_autoincrement=autoincrement,
    )


def create_watchlists(name: str, *, autoincrement: bool) -> None:
    """Create one shape of ``watchlists`` under ``name`` (revision 0011's columns)."""
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_ms", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uq_watchlists_name"),
        sqlite_autoincrement=autoincrement,
    )


CREATE: dict[str, Callable[..., None]] = {
    ALERT_RULES: create_alert_rules,
    WATCHLISTS: create_watchlists,
}


def has_autoincrement(bind: Connection, table: str) -> bool:
    """True if ``table`` exists and was declared ``AUTOINCREMENT``."""
    sql = bind.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).scalar()
    return sql is not None and "AUTOINCREMENT" in str(sql).upper()


def rebuild_table(table: str, *, autoincrement: bool) -> None:
    """Bring ``table`` to the requested id policy, resuming any earlier attempt.

    See the module docstring for the three states this decides between.
    """
    bind = op.get_bind()
    staging = STAGING[table]
    if not rebuild.has_table(bind, staging) and has_autoincrement(bind, table) is autoincrement:
        return
    with rebuild.rebuilding(bind, table):
        if rebuild.has_table(bind, staging):
            if rebuild.has_table(bind, table):
                op.drop_table(staging)
            else:
                op.rename_table(staging, table)
                if has_autoincrement(bind, table) is autoincrement:
                    return
        CREATE[table](staging, autoincrement=autoincrement)
        carried = ", ".join(COLUMNS[table])
        op.execute(f"INSERT INTO {staging} ({carried}) SELECT {carried} FROM {table}")
        rebuild.assert_copied(bind, table, staging)
        op.drop_table(table)
        op.rename_table(staging, table)


def referenced_rule_id_floor(bind: Connection) -> int:
    """The largest rule id an ``alert_triggered`` activity event names, or 0."""
    value = bind.exec_driver_sql(
        "SELECT MAX(CAST(substr(dedupe_key, ?, "
        "instr(substr(dedupe_key, ?), ':') - 1) AS INTEGER)) "
        "FROM activity_events WHERE dedupe_key >= ? AND dedupe_key < ?",
        (
            len(_ALERT_EVENT_PREFIX) + 1,
            len(_ALERT_EVENT_PREFIX) + 1,
            _ALERT_EVENT_PREFIX,
            _ALERT_EVENT_END,
        ),
    ).scalar()
    return int(value or 0)


def referenced_watchlist_id_floor(bind: Connection) -> int:
    """The largest watchlist id any rule's conditions name, or 0."""
    value = bind.exec_driver_sql(
        "SELECT MAX(CAST(json_extract(conditions_json, '$.watchlist_id') AS INTEGER)) "
        "FROM alert_rules WHERE json_valid(conditions_json)"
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
    rebuild_table(ALERT_RULES, autoincrement=True)
    rebuild_table(WATCHLISTS, autoincrement=True)
    raise_sequence(bind, ALERT_RULES, referenced_rule_id_floor(bind))
    raise_sequence(bind, WATCHLISTS, referenced_watchlist_id_floor(bind))


def downgrade() -> None:
    rebuild_table(WATCHLISTS, autoincrement=False)
    rebuild_table(ALERT_RULES, autoincrement=False)
