"""Remove the false rarity alert matches recorded because of issue #360.

Slice 126. Until slice 125 the alert engine evaluated a new sighting before
the metadata cache had resolved its airframe, and read the unresolved rarity
count as "never seen here". So every sighting matched every ``rare_aircraft``
rule (the shipped "First-ever aircraft", ``max_sightings=1``, and "Locally
rare aircraft", ``max_sightings=2``) whatever the airframe's history. The
owner approved deleting that history. This revision is data only: no schema
change.

Which matches are false
-----------------------

A **rule** match (``builtin_key`` matches, the emergencies, are never
touched) is false when:

* its rule has a rarity condition,
  ``json_extract(alert_rules.conditions_json, '$.rare_aircraft.max_sightings')``
  is not ``NULL``; and
* the airframe's sightings strictly earlier than the matched one, ordered by
  ``(started_ms, id)``, number **at least** that ``max_sightings``.

The condition is "at most N sightings here, this one included"
(:class:`flightsite.alerts.model.RarityCondition`), so ``prior + 1 > N``
means it did not hold. A rule's conditions are ANDed
(:func:`flightsite.alerts.evaluator.matches`), so one false condition makes
the whole match false, whatever else the rule also checks.

What is deleted and recomputed, per affected sighting
-----------------------------------------------------

1. The match's ``alert_triggered`` activity event: dedupe key
   ``alert_triggered:{rule_id}:{sighting_id}``, and a payload ``match_id``
   equal to the match's id or absent (events written before issue #104 have
   no ``match_id``).
2. The sighting's ``alert_matched`` / ``alert_severity_upgraded`` timeline is
   reconciled to what
   :meth:`flightsite.sightings.state.ActiveSighting.apply_alert_severity`
   would have written for the surviving matches. Replayed in
   ``(matched_ms, rank descending, id)`` order (the engine writes one
   instant's matches highest severity first), each fact that strictly
   outranks the standing severity emits ``alert_matched`` (nothing standing
   yet) or ``alert_severity_upgraded`` (``from``/``to``), at ``ts_ms =
   matched_ms``, with the match's ``reason``. An existing event is tied to
   its match by ``(ts_ms, reason)``. It is kept in place (and retyped or
   re-payloaded if needed), and an event that belonged to a deleted match is
   deleted. This covers the "upgrade becomes the first event, so it is
   retyped ``alert_matched``" case. It also covers the case where a surviving
   match of the *same* severity wrote no event, because it did not outrank
   the false one: it gets the ``alert_matched`` the engine would have written.
   An alert event that belongs to no match, current or deleted (a deleted
   rule's: rule deletion keeps the sighting's events and severity), is kept
   as a fact in the replay, so its severity still counts.
3. ``sightings.max_alert_severity`` becomes the highest of those facts by
   :attr:`flightsite.alerts.vocabulary.AlertSeverity.rank`, or ``NULL``.
4. The ``alert_matches`` rows are deleted.

The whole revision is **one transaction**. :func:`flightsite.db.migrate.upgrade`
runs it under ``engine.begin()`` and Alembic's ``begin_transaction()``, and
nothing in the batch loop commits. So a run that is interrupted (a crash, a
kill, a full disk) rolls back completely, ``alembic_version`` still says 0020,
and the next start does the whole purge again from the beginning. The batches
bound the Python-side working set; they are not commit points. The revision is
also idempotent: on a database that has no false matches left (a second run,
or a rule that was edited back), it selects nothing and writes nothing.

The match's ``notified`` flag goes with the row. Notifications and webhooks
already delivered cannot be recalled.

Other derived data: ``daily_stats.interesting`` counts sightings with a
non-null ``max_alert_severity``. It is a fold of ``sightings`` by
receiver-local day, and the day depends on the receiver's zone, so it is not
recomputed here. Deleting the ``analytics_rollup_through_day`` watermark
makes the next startup repair rebuild every day from the corrected sightings
(:mod:`flightsite.analytics.backfill`, the path a timezone change takes).
This happens only when something was purged. Nothing else stores a count of
matches. The live "interesting" state is the engine's memory, rehydrated
from ``alert_matches`` at boot.

Caveats (also in ``docs/DATA_MODEL.md``): a rule whose threshold was edited is
judged at its *current* value; a deleted rule's matches went with the rule;
freed pages are not returned to the filesystem (``VACUUM`` is a manual,
optional step); take a backup first.

Cost: the affected sightings are walked in batches of :data:`_BATCH`, so the
rows held in Python at any moment are one batch's, whatever the history. The
database side is not bounded that way. Because it is one transaction, the WAL
keeps every page the purge modifies until the commit (estimated at 0.6 to
0.8 GB for the production database below), and the candidates (with the other
matches on their sightings) are a ``TEMP`` table in a temporary file
(``temp_store`` is the default, file), about 100 MB there. Plan for free disk
space of about the database's own size. The WAL file stays at its high-water
size until a truncating checkpoint. The rarity count is one window function
over ``sightings``, not a correlated count per match. On a copy of a
production database (1.3 GB, 378,505 sightings, 678,318 false matches) the
migration took about 60 s on a desktop x86-64 with NVMe. Estimate 3 to 5
minutes on a Pi, during which the backend does not answer health checks
(``docs/INSTALL.md`` §8.1).

Downgrade is a no-op: deleted history cannot be restored, except from a
backup.

Revision ID: 0021
Revises: 0020
Created: 2026-11-29
"""

# No ``from __future__ import annotations`` here, unlike the other revisions:
# Alembic loads a revision without registering it in ``sys.modules``, and a
# dataclass with string annotations looks its module up there.
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

import sqlalchemy as sa
from alembic import op
from sqlalchemy import Connection

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Affected sightings handled per batch. It bounds memory and the ``IN`` lists
#: (well under SQLite's oldest 999-parameter limit).
_BATCH = 500

_CANDIDATES = "_purge_false_rarity_matches"

logger = logging.getLogger(f"alembic.runtime.migration.{revision}")

#: Frozen here rather than imported: a revision must keep meaning what it
#: meant when it was written (``AlertSeverity`` ranks, slice 038).
_RANK = {"info": 0, "interesting": 1, "high": 2, "critical": 3}

_MATCHED = "alert_matched"
_UPGRADED = "alert_severity_upgraded"

#: ``flightsite.analytics.repository.META_KEY_ROLLUP_THROUGH_DAY``.
_ROLLUP_WATERMARK = "analytics_rollup_through_day"

#: Every match on an affected sighting, with ``purge`` set on the false ones.
#: A copy, because ``alert_matches`` has no index led by ``sighting_id``, so
#: reading a batch's matches from it would be a full scan per batch.
_CREATE_CANDIDATES = f"""
CREATE TEMP TABLE {_CANDIDATES} (
    id INTEGER PRIMARY KEY,
    sighting_id INTEGER NOT NULL,
    rule_id INTEGER,
    matched_ms INTEGER NOT NULL,
    severity TEXT NOT NULL,
    reason TEXT NOT NULL,
    purge INTEGER NOT NULL
)
"""

_SELECT_CANDIDATES = f"""
INSERT INTO {_CANDIDATES} (id, sighting_id, rule_id, matched_ms, severity, reason, purge)
WITH ranked AS (
    SELECT id,
           ROW_NUMBER() OVER (PARTITION BY aircraft_id ORDER BY started_ms, id) - 1 AS prior
    FROM sightings
),
rarity AS (
    SELECT id,
           CASE WHEN json_valid(conditions_json)
                THEN json_extract(conditions_json, '$.rare_aircraft.max_sightings')
           END AS max_sightings
    FROM alert_rules
)
SELECT m.id, m.sighting_id, m.rule_id, m.matched_ms, m.severity, m.reason, 1
FROM alert_matches AS m
JOIN rarity AS r ON r.id = m.rule_id
JOIN ranked AS p ON p.id = m.sighting_id
WHERE m.rule_id IS NOT NULL
  AND m.builtin_key IS NULL
  AND r.max_sightings IS NOT NULL
  AND p.prior >= r.max_sightings
"""

_SELECT_NEIGHBOURS = f"""
INSERT OR IGNORE INTO {_CANDIDATES}
    (id, sighting_id, rule_id, matched_ms, severity, reason, purge)
SELECT id, sighting_id, rule_id, matched_ms, severity, reason, 0
FROM alert_matches
WHERE sighting_id IN (SELECT sighting_id FROM {_CANDIDATES})
"""


@dataclass(slots=True)
class _Fact:
    """One severity the sighting reached: a match, or an orphan event."""

    ts_ms: int
    severity: str
    reason: str
    order: int
    #: The existing event this fact is tied to, if any.
    event_id: int | None = None


@dataclass(slots=True)
class _Event:
    id: int
    ts_ms: int
    type: str
    payload_json: str | None
    reason: str | None = field(init=False)
    severity: str | None = field(init=False)

    def __post_init__(self) -> None:
        try:
            payload = json.loads(self.payload_json) if self.payload_json else {}
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        reason = payload.get("reason")
        severity = payload.get("severity" if self.type == _MATCHED else "to")
        self.reason = reason if isinstance(reason, str) else None
        self.severity = severity if severity in _RANK else None


@dataclass(slots=True)
class _Plan:
    """The writes that reconcile one batch of sightings."""

    updates: list[dict[str, object]] = field(default_factory=list)
    inserts: list[dict[str, object]] = field(default_factory=list)
    deletes: list[int] = field(default_factory=list)
    severities: list[dict[str, object]] = field(default_factory=list)


def _payload(payload: dict[str, str]) -> str:
    """``PendingEvent.payload_json``'s encoding: compact, sorted keys."""
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _claim(events: list[_Event], ts_ms: int, reason: str) -> int | None:
    for index, event in enumerate(events):
        if event.ts_ms == ts_ms and event.reason == reason:
            return events.pop(index).id
    return None


def _reconcile(
    sighting_id: int,
    stored_severity: str | None,
    surviving: list[tuple[int, int, str, str]],
    purged: list[tuple[int, int, str, str]],
    events: list[_Event],
    plan: _Plan,
) -> None:
    """Plan one sighting's events and severity from its surviving matches.

    ``surviving`` and ``purged`` are ``(id, matched_ms, severity, reason)``.
    ``events`` are the sighting's alert events in ``(ts_ms, id)`` order.
    """
    unclaimed = list(events)
    by_id = {event.id: event for event in events}
    facts = [
        _Fact(ts_ms=ts, severity=severity, reason=reason, order=match_id)
        for match_id, ts, severity, reason in surviving
    ]
    for fact in facts:
        fact.event_id = _claim(unclaimed, fact.ts_ms, fact.reason)
    for _, ts, _, reason in purged:
        claimed = _claim(unclaimed, ts, reason)
        if claimed is not None:
            plan.deletes.append(claimed)
    # What is left belongs to no match: a deleted rule's, or a write the
    # engine raced. Its severity was reached, so it stays a fact.
    for event in unclaimed:
        if event.severity is None or event.reason is None:
            continue  # Unreadable: left exactly as it is.
        facts.append(
            _Fact(
                ts_ms=event.ts_ms,
                severity=event.severity,
                reason=event.reason,
                order=-1,
                event_id=event.id,
            )
        )

    facts.sort(key=lambda fact: (fact.ts_ms, -_RANK[fact.severity], fact.order))
    standing: str | None = None
    for fact in facts:
        if standing is not None and _RANK[fact.severity] <= _RANK[standing]:
            if fact.event_id is not None:
                plan.deletes.append(fact.event_id)
            continue
        if standing is None:
            event_type = _MATCHED
            payload = _payload({"severity": fact.severity, "reason": fact.reason})
        else:
            event_type = _UPGRADED
            payload = _payload({"from": standing, "to": fact.severity, "reason": fact.reason})
        standing = fact.severity
        if fact.event_id is None:
            plan.inserts.append(
                {
                    "sighting_id": sighting_id,
                    "ts_ms": fact.ts_ms,
                    "type": event_type,
                    "payload_json": payload,
                }
            )
            continue
        existing = by_id[fact.event_id]
        if existing.type != event_type or existing.payload_json != payload:
            plan.updates.append({"id": fact.event_id, "type": event_type, "payload_json": payload})

    if standing != stored_severity:
        plan.severities.append({"id": sighting_id, "severity": standing})


def _in(name: str) -> sa.BindParameter[list[int]]:
    return sa.bindparam(name, expanding=True)


def _batch(bind: Connection, sighting_ids: list[int]) -> tuple[int, int]:
    """Purge one batch of sightings. Returns (matches, activity events) deleted."""
    params = {"ids": sighting_ids}
    false_ids: list[int] = []
    surviving: dict[int, list[tuple[int, int, str, str]]] = {}
    purged: dict[int, list[tuple[int, int, str, str]]] = {}
    activity_keys: list[dict[str, object]] = []
    matches = bind.execute(
        sa.text(
            "SELECT id, sighting_id, rule_id, matched_ms, severity, reason, purge "
            f"FROM {_CANDIDATES} WHERE sighting_id IN :ids ORDER BY sighting_id, id"
        ).bindparams(_in("ids")),
        params,
    )
    for match_id, sighting_id, rule_id, matched_ms, severity, reason, purge in matches:
        entry = (int(match_id), int(matched_ms), str(severity), str(reason))
        if purge:
            false_ids.append(int(match_id))
            purged.setdefault(int(sighting_id), []).append(entry)
            activity_keys.append(
                {"key": f"alert_triggered:{rule_id}:{sighting_id}", "match_id": int(match_id)}
            )
        else:
            surviving.setdefault(int(sighting_id), []).append(entry)

    events: dict[int, list[_Event]] = {}
    for event_id, sighting_id, ts_ms, event_type, payload_json in bind.execute(
        sa.text(
            "SELECT id, sighting_id, ts_ms, type, payload_json FROM sighting_events "
            f"WHERE sighting_id IN :ids AND type IN ('{_MATCHED}', '{_UPGRADED}') "
            "ORDER BY sighting_id, ts_ms, id"
        ).bindparams(_in("ids")),
        params,
    ):
        events.setdefault(int(sighting_id), []).append(
            _Event(int(event_id), int(ts_ms), str(event_type), payload_json)
        )

    plan = _Plan()
    for sighting_id, stored in bind.execute(
        sa.text("SELECT id, max_alert_severity FROM sightings WHERE id IN :ids").bindparams(
            _in("ids")
        ),
        params,
    ):
        _reconcile(
            int(sighting_id),
            stored,
            surviving.get(int(sighting_id), []),
            purged.get(int(sighting_id), []),
            events.get(int(sighting_id), []),
            plan,
        )

    activity = 0
    if activity_keys:
        result = bind.execute(
            sa.text(
                "DELETE FROM activity_events WHERE dedupe_key = :key "
                "AND type = 'alert_triggered' "
                "AND coalesce(CASE WHEN json_valid(payload_json) "
                "THEN json_extract(payload_json, '$.match_id') END, :match_id) = :match_id"
            ),
            activity_keys,
        )
        activity = result.rowcount
    if plan.deletes:
        bind.execute(
            sa.text("DELETE FROM sighting_events WHERE id IN :ids").bindparams(_in("ids")),
            {"ids": plan.deletes},
        )
    if plan.updates:
        bind.execute(
            sa.text(
                "UPDATE sighting_events SET type = :type, payload_json = :payload_json "
                "WHERE id = :id"
            ),
            plan.updates,
        )
    if plan.inserts:
        bind.execute(
            sa.text(
                "INSERT INTO sighting_events (sighting_id, ts_ms, type, payload_json) "
                "VALUES (:sighting_id, :ts_ms, :type, :payload_json)"
            ),
            plan.inserts,
        )
    if plan.severities:
        bind.execute(
            sa.text("UPDATE sightings SET max_alert_severity = :severity WHERE id = :id"),
            plan.severities,
        )
    if false_ids:
        bind.execute(
            sa.text("DELETE FROM alert_matches WHERE id IN :ids").bindparams(_in("ids")),
            {"ids": sorted(false_ids)},
        )
    return len(false_ids), activity


def upgrade() -> None:
    bind = op.get_bind()
    started = time.monotonic()
    bind.exec_driver_sql(f"DROP TABLE IF EXISTS temp.{_CANDIDATES}")
    bind.exec_driver_sql(_CREATE_CANDIDATES)
    try:
        bind.exec_driver_sql(_SELECT_CANDIDATES)
        candidates = bind.exec_driver_sql(f"SELECT COUNT(*) FROM {_CANDIDATES}").scalar() or 0
        logger.info(
            "Found %d false rarity alert matches in %.1f s", candidates, time.monotonic() - started
        )
        if not candidates:
            return
        bind.exec_driver_sql(_SELECT_NEIGHBOURS)
        bind.exec_driver_sql(
            f"CREATE INDEX temp.ix_{_CANDIDATES}_sighting ON {_CANDIDATES} (sighting_id)"
        )
        # Only when something is purged: a database with nothing to purge
        # keeps its watermark and is spared a full rollup rebuild. It commits
        # with the purge, in the revision's one transaction.
        bind.execute(sa.text("DELETE FROM meta WHERE key = :key"), {"key": _ROLLUP_WATERMARK})

        after = -1
        sightings = matches = activity = 0
        while True:
            sighting_ids = [
                int(row[0])
                for row in bind.execute(
                    sa.text(
                        f"SELECT DISTINCT sighting_id FROM {_CANDIDATES} "
                        "WHERE sighting_id > :after ORDER BY sighting_id LIMIT :limit"
                    ),
                    {"after": after, "limit": _BATCH},
                )
            ]
            if not sighting_ids:
                break
            purged, announced = _batch(bind, sighting_ids)
            sightings += len(sighting_ids)
            matches += purged
            activity += announced
            after = sighting_ids[-1]
        logger.info(
            "Purged %d false rarity alert matches on %d sightings (%d activity events) in %.1f s",
            matches,
            sightings,
            activity,
            time.monotonic() - started,
        )
    finally:
        bind.exec_driver_sql(f"DROP TABLE IF EXISTS temp.{_CANDIDATES}")


def downgrade() -> None:
    """No-op: deleted history cannot be restored, except from a backup."""
