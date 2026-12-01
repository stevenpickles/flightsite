"""The service: template instantiation, rule CRUD, and what recompiles the engine.

Two properties carry most of this module's weight and both are about *not*
doing something. Template instantiation must happen exactly once per install —
a user who deletes a shipped rule must not have it return on the next boot —
and a rule mutation must recompile the engine before the request answers, or
"rules created in the UI evaluate identically to API-created rules" (slice
041's round-trip criterion) is only eventually true.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from sqlalchemy import text

from flightsite.alerts import (
    AlertRuleNotFoundError,
    AlertRuleRecord,
    AlertRuleValueError,
    AlertSeverity,
)
from flightsite.alerts.model import ClassificationCondition, RarityCondition, RuleConditions
from flightsite.alerts.repository import AlertRepository, NewAlertMatch
from flightsite.alerts.templates import TEMPLATES_BY_KEY
from flightsite.db import Database
from flightsite.ingest import AircraftStateUpdate, Position
from flightsite.live import LiveStore
from flightsite.metadata import MetadataService
from flightsite.sightings import PersistenceWorker
from flightsite.watchlists import WatchlistEntryKind, WatchlistService

from .conftest import NOW_MS, ServiceFactory, settle

BASE_TIME = datetime.fromtimestamp(NOW_MS / 1000, tz=UTC)


def far_away(live: LiveStore, icao: str) -> None:
    """One observation of an aircraft well outside a 25 nm alert radius."""
    live.apply_updates(
        [
            AircraftStateUpdate(
                icao=icao,
                timestamp=BASE_TIME,
                position=Position(latitude=51.0, longitude=-40.0),
                position_source="adsb",
                altitude_ft=25_000.0,
                on_ground=False,
            )
        ]
    )


def near(live: LiveStore, icao: str, *, second: int = 0) -> None:
    """One observation of an aircraft directly over the receiver."""
    live.apply_updates(
        [
            AircraftStateUpdate(
                icao=icao,
                timestamp=BASE_TIME + timedelta(seconds=second),
                position=Position(latitude=51.0, longitude=-1.0),
                position_source="adsb",
                altitude_ft=25_000.0,
                on_ground=False,
            )
        ]
    )


MILITARY = RuleConditions(classification=ClassificationCondition(military=True))
RARE = RuleConditions(rare_aircraft=RarityCondition(max_sightings=1))
NEAR = RuleConditions(max_distance_nm=50.0)


# ------------------------------------------------------ template instantiation


async def test_starting_with_no_enabled_templates_creates_nothing(
    make_service: ServiceFactory,
) -> None:
    """SPEC §45: "do not silently enable every possible notification." The
    default configuration enables none, so a first boot alerts on nothing but
    emergency squawks."""
    service = make_service()
    await service.start()
    try:
        assert await service.list_rules() == ()
    finally:
        await service.stop()


async def test_starting_instantiates_exactly_the_enabled_templates(
    make_service: ServiceFactory,
) -> None:
    service = make_service(template_keys=["military", "watchlist"])
    await service.start()
    try:
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert [rule.template_key for rule in rules] == ["military", "watchlist"]
    assert [rule.name for rule in rules] == [
        TEMPLATES_BY_KEY["military"].name,
        TEMPLATES_BY_KEY["watchlist"].name,
    ]
    assert [rule.severity for rule in rules] == [AlertSeverity.HIGH, AlertSeverity.INTERESTING]
    assert all(rule.enabled for rule in rules)


async def test_the_emergency_template_instantiates_no_rule(
    make_service: ServiceFactory,
) -> None:
    """SPEC §47: emergency detection is built in, so enabling its template
    creates nothing to disable — and the squawks fire either way."""
    service = make_service(template_keys=["emergency_squawk"])
    await service.start()
    try:
        assert await service.list_rules() == ()
    finally:
        await service.stop()


async def test_instantiation_is_idempotent_across_restarts(
    make_service: ServiceFactory,
) -> None:
    """The guard that makes a second boot silent."""
    first = make_service(template_keys=["military"])
    await first.start()
    await first.stop()

    second = make_service(template_keys=["military"])
    await second.start()
    try:
        rules = await second.list_rules()
    finally:
        await second.stop()

    assert len(rules) == 1


async def test_a_deleted_shipped_rule_does_not_return_on_the_next_boot(
    make_service: ServiceFactory,
) -> None:
    """The reason the guard is "any template row at all" rather than a per-key
    check: a user who deleted a shipped rule meant it."""
    first = make_service(template_keys=["military", "watchlist"])
    await first.start()
    rules = await first.list_rules()
    await first.delete_rule(rules[0].id)
    await first.stop()

    second = make_service(template_keys=["military", "watchlist"])
    await second.start()
    try:
        remaining = await second.list_rules()
    finally:
        await second.stop()

    assert [rule.template_key for rule in remaining] == ["watchlist"]


async def test_enabling_more_templates_later_does_not_rewrite_the_rule_set(
    make_service: ServiceFactory,
) -> None:
    """Changing ``alerts.enabled_templates`` after first run is editing a wizard
    answer; from then on the Alerts page owns the rules."""
    first = make_service(template_keys=["military"])
    await first.start()
    await first.stop()

    second = make_service(template_keys=["military", "police", "government"])
    await second.start()
    try:
        rules = await second.list_rules()
    finally:
        await second.stop()

    assert [rule.template_key for rule in rules] == ["military"]


async def test_an_unknown_template_key_is_skipped_rather_than_fatal(
    make_service: ServiceFactory,
) -> None:
    """A key from another build is a normal upgrade artefact; refusing to start
    over one would be a config typo taking the install down."""
    service = make_service(template_keys=["military", "no_such_template"])
    await service.start()
    try:
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert [rule.template_key for rule in rules] == ["military"]


# --------------------------------------------- instantiation on a config save


async def test_a_config_save_instantiates_the_templates_it_just_enabled(
    make_service: ServiceFactory,
) -> None:
    """Issue #110, and the whole reason this path exists. ``start`` runs before
    the setup wizard has written anything, so on a fresh install the list it
    reads is empty; the wizard's save is the only edge that can create the
    rules the user just chose."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["military", "watchlist"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 2
    assert [rule.template_key for rule in rules] == ["military", "watchlist"]


async def test_the_rules_a_save_created_are_in_force_before_it_returns(
    make_service: ServiceFactory,
) -> None:
    """Same property ``start`` has, for the same reason: the wizard's user is
    watching the map, not waiting for a later reconciliation pass."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        await service.apply_enabled_templates(["military", "first_ever"])

        assert len(service.engine.rules) == 2
    finally:
        await service.stop()


async def test_a_save_that_does_not_change_the_list_instantiates_nothing(
    make_service: ServiceFactory,
) -> None:
    """Every save about the receiver, the map or the units re-sends the alerts
    section unchanged; none of them may touch the rule set."""
    service = make_service(template_keys=["military"])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["military"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 0
    assert len(rules) == 1


async def test_a_save_adds_only_the_keys_it_added(
    make_service: ServiceFactory,
) -> None:
    """The delta, not the list: the templates already enabled already have
    their rules, and the user may have tuned them since."""
    service = make_service(template_keys=["military"])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["military", "government"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 1
    assert [rule.template_key for rule in rules] == ["military", "government"]


async def test_a_deleted_shipped_rule_is_not_resurrected_by_a_later_save(
    make_service: ServiceFactory,
) -> None:
    """The startup guard's purpose, preserved on the save path. The deleted
    template is still *enabled* in the configuration, so a later save did not
    add it — and rule deletion is a hard delete, so the delta is the only thing
    that can tell "deleted" from "never instantiated"."""
    service = make_service(template_keys=["military", "watchlist"])
    await service.start()
    try:
        rules = await service.list_rules()
        await service.delete_rule(rules[0].id)

        # A save that also enables `government` — the kind of save that would
        # rewrite the rule set if this diffed against the database alone.
        await service.apply_enabled_templates(["military", "watchlist", "government"])
        remaining = await service.list_rules()
    finally:
        await service.stop()

    assert [rule.template_key for rule in remaining] == ["watchlist", "government"]


async def test_a_deleted_rule_stays_deleted_across_any_number_of_saves(
    make_service: ServiceFactory,
) -> None:
    """Not just the next save: the template is enabled in every list from here
    on, so it is never again something a save added."""
    service = make_service(template_keys=["military"])
    await service.start()
    try:
        rules = await service.list_rules()
        await service.delete_rule(rules[0].id)

        for _ in range(3):
            await service.apply_enabled_templates(["military"])
        remaining = await service.list_rules()
    finally:
        await service.stop()

    assert remaining == ()


async def test_re_enabling_a_template_the_user_deleted_creates_it_again(
    make_service: ServiceFactory,
) -> None:
    """Documented, deliberate, and the other half of the guarantee above: a
    deletion is not *silently* undone, but unticking and re-ticking is the user
    asking for the rule again in the only vocabulary the settings page has."""
    service = make_service(template_keys=["military"])
    await service.start()
    try:
        rules = await service.list_rules()
        await service.delete_rule(rules[0].id)

        await service.apply_enabled_templates([])
        created = await service.apply_enabled_templates(["military"])
        remaining = await service.list_rules()
    finally:
        await service.stop()

    assert created == 1
    assert [rule.template_key for rule in remaining] == ["military"]


async def test_a_save_does_not_duplicate_a_template_the_gallery_created(
    make_service: ServiceFactory,
) -> None:
    """Condition 2: provenance already present means the template has its row,
    whoever made it. The startup guard cannot serve here — "no template row at
    all" would refuse the wizard's first save on exactly this install."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        await service.instantiate_template("military")

        created = await service.apply_enabled_templates(["military", "watchlist"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 1
    assert [rule.template_key for rule in rules] == ["military", "watchlist"]


async def test_disabling_a_template_on_a_save_deletes_nothing(
    make_service: ServiceFactory,
) -> None:
    """Unticking is not a delete. From first run on the Alerts page owns the
    rules, and a rule the user may have tuned is not thrown away by a checkbox
    on a different screen."""
    service = make_service(template_keys=["military", "watchlist"])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["military"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 0
    assert [rule.template_key for rule in rules] == ["military", "watchlist"]


async def test_a_save_naming_the_alias_creates_the_police_rule(
    make_service: ServiceFactory,
) -> None:
    """Issue #111's compatibility half, end to end through the save path."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["law_enforcement"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 1
    assert [rule.template_key for rule in rules] == ["police"]


async def test_correcting_the_alias_spelling_does_not_create_a_second_rule(
    make_service: ServiceFactory,
) -> None:
    """The upgrade path: the fixed wizard re-saves the same answer spelled
    ``police``, which is the same template and must stay one rule."""
    service = make_service(template_keys=["law_enforcement"])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["police"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 0
    assert [rule.template_key for rule in rules] == ["police"]


async def test_the_emergency_template_creates_no_rule_on_a_save_either(
    make_service: ServiceFactory,
) -> None:
    """SPEC §47: built in and always on, so there is nothing to instantiate."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["emergency_squawk"])
    finally:
        await service.stop()

    assert created == 0


async def test_an_unknown_key_on_a_save_is_skipped_rather_than_fatal(
    make_service: ServiceFactory,
) -> None:
    """The save must not fail over a key from another build — the rest of the
    configuration has already been written and is already live."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        created = await service.apply_enabled_templates(["military", "no_such_template"])
        rules = await service.list_rules()
    finally:
        await service.stop()

    assert created == 1
    assert [rule.template_key for rule in rules] == ["military"]


async def test_a_service_that_never_started_records_the_list_without_touching_the_db(
    make_service: ServiceFactory,
) -> None:
    """The app builds this service even when a failed migration stopped it from
    starting it, and a save must not then try to write rules."""
    service = make_service(template_keys=[])

    created = await service.apply_enabled_templates(["military"])

    assert created == 0
    # The list is still recorded, so a later start is configured from the save
    # rather than from whatever was on disk when the process booted.
    assert await service.list_rules() == ()


# ------------------------------------------------ what a skipped key says out loud


@pytest.fixture
def captured_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Route structlog through the stdlib logger ``caplog`` can see."""
    structlog.configure(
        processors=[structlog.stdlib.render_to_log_kwargs],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )
    caplog.set_level(logging.DEBUG)
    yield caplog
    structlog.reset_defaults()


def swept(records: list[logging.LogRecord]) -> str:
    """Every log record flattened into one string to search."""
    return "\n".join(f"{record.getMessage()} {record.__dict__}" for record in records)


async def test_an_unknown_key_on_a_save_is_warned_about(
    make_service: ServiceFactory, captured_logs: pytest.LogCaptureFixture
) -> None:
    """Silence is what let issue #111 ship: the wizard sent a key no template
    had, it was skipped, and the only evidence was the rule the user never
    got."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        captured_logs.clear()
        await service.apply_enabled_templates(["military", "no_such_template"])
    finally:
        await service.stop()

    logged = swept(captured_logs.records)
    assert "alert_template_unknown" in logged
    assert "no_such_template" in logged


async def test_an_unknown_key_at_startup_is_warned_about(
    make_service: ServiceFactory, captured_logs: pytest.LogCaptureFixture
) -> None:
    """The same warning on the boot path, which is where an install carrying a
    bad key from an older build announces itself first."""
    service = make_service(template_keys=["no_such_template"])
    captured_logs.clear()
    await service.start()
    await service.stop()

    assert "alert_template_unknown" in swept(captured_logs.records)


async def test_a_recognized_key_is_not_warned_about(
    make_service: ServiceFactory, captured_logs: pytest.LogCaptureFixture
) -> None:
    """A warning every ordinary save emits is one nobody reads."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        captured_logs.clear()
        await service.apply_enabled_templates(["military"])
    finally:
        await service.stop()

    logged = swept(captured_logs.records)
    assert "alert_template_unknown" not in logged
    assert "alert_template_key_deprecated" not in logged


async def test_the_alias_is_warned_about_as_deprecated_rather_than_unknown(
    make_service: ServiceFactory, captured_logs: pytest.LogCaptureFixture
) -> None:
    """It works, so it is not an error; it is also not a spelling a client may
    keep using, so accepting it silently would leave the file quietly wrong."""
    service = make_service(template_keys=[])
    await service.start()
    try:
        captured_logs.clear()
        await service.apply_enabled_templates(["law_enforcement"])
    finally:
        await service.stop()

    logged = swept(captured_logs.records)
    assert "alert_template_key_deprecated" in logged
    assert "law_enforcement" in logged
    assert "police" in logged
    assert "alert_template_unknown" not in logged


async def test_the_shipped_rules_are_in_force_the_moment_the_service_starts(
    make_service: ServiceFactory,
) -> None:
    """A first boot must evaluate its shipped rules on the very first decoder
    poll, not on the one after the next reload."""
    service = make_service(template_keys=["military", "first_ever"])
    await service.start()
    try:
        assert len(service.engine.rules) == 2
    finally:
        await service.stop()


# ------------------------------------------------------------------- rule CRUD


async def test_a_created_rule_is_in_force_before_the_call_returns(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        record = await service.create_rule(
            name="Military aircraft",
            description=None,
            severity=AlertSeverity.HIGH,
            conditions=MILITARY,
        )

        assert [compiled.rule.id for compiled in service.engine.rules] == [record.id]
    finally:
        await service.stop()


async def test_a_created_rule_has_no_template_provenance(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        record = await service.create_rule(
            name="Mine", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
        )
    finally:
        await service.stop()

    assert record.template_key is None


async def test_a_blank_rule_name_is_refused(make_service: ServiceFactory) -> None:
    service = make_service()
    await service.start()
    try:
        with pytest.raises(AlertRuleValueError, match="must not be blank"):
            await service.create_rule(
                name="   ", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
            )
    finally:
        await service.stop()


async def test_a_rule_name_is_trimmed_and_a_blank_description_becomes_null(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        record = await service.create_rule(
            name="  Military  ",
            description="   ",
            severity=AlertSeverity.INFO,
            conditions=MILITARY,
        )
    finally:
        await service.stop()

    assert record.name == "Military"
    assert record.description is None


async def test_updating_a_rule_puts_the_new_definition_in_force(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        record = await service.create_rule(
            name="Military", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
        )

        await service.update_rule(
            record.id,
            name="Rare",
            description=None,
            severity=AlertSeverity.CRITICAL,
            conditions=RARE,
        )

        (compiled,) = service.engine.rules
        assert compiled.rule.conditions == RARE
        assert compiled.rule.severity is AlertSeverity.CRITICAL
    finally:
        await service.stop()


async def test_disabling_a_rule_leaves_it_in_the_set_but_matching_nothing(
    make_service: ServiceFactory,
) -> None:
    """A disabled rule keeps its id — and therefore its dedupe identity — which
    is why disabling and re-enabling one mid-sighting does not re-alert."""
    service = make_service()
    await service.start()
    try:
        record = await service.create_rule(
            name="Military", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
        )
        await service.update_rule(
            record.id,
            name="Military",
            description=None,
            severity=AlertSeverity.INFO,
            conditions=MILITARY,
            enabled=False,
        )

        (compiled,) = service.engine.rules
        assert compiled.rule.id == record.id
        assert not compiled.rule.enabled
    finally:
        await service.stop()


async def test_updating_a_rule_that_does_not_exist_raises(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        with pytest.raises(AlertRuleNotFoundError):
            await service.update_rule(
                404,
                name="Nope",
                description=None,
                severity=AlertSeverity.INFO,
                conditions=MILITARY,
            )
    finally:
        await service.stop()


async def test_deleting_a_rule_removes_it_from_the_set(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        record = await service.create_rule(
            name="Military", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
        )

        assert await service.delete_rule(record.id) is True
        assert service.engine.rules == ()
    finally:
        await service.stop()


async def test_deleting_a_rule_that_does_not_exist_answers_false(
    make_service: ServiceFactory,
) -> None:
    service = make_service()
    await service.start()
    try:
        assert await service.delete_rule(404) is False
    finally:
        await service.stop()


# ------------------------------------------------- serialised reloads (#409)


class GatedRepository:
    """A fake over the real repository, holding one reload's read open on an event.

    Issue #409's race needs a precise interleaving: the first reload has read
    the rule set but not yet applied it, while a second mutation commits and
    reloads. Sleeps would only make that likely; events make it certain. Once
    :meth:`hold_next_read` is called, the next :meth:`list_rules` reads the
    database, sets :attr:`held`, and waits for :attr:`release` before handing
    its (by then stale) answer back. Every rule write sets :attr:`committed`.
    Anything else the service asks for goes straight to the real repository.
    """

    def __init__(self, database: Database) -> None:
        self._real = AlertRepository(database)
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.committed = asyncio.Event()
        self.reads_started = 0
        self._hold_next = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def hold_next_read(self) -> None:
        self._hold_next = True

    async def list_rules(self) -> tuple[AlertRuleRecord, ...]:
        self.reads_started += 1
        hold, self._hold_next = self._hold_next, False
        rules = await self._real.list_rules()
        if hold:
            self.held.set()
            await self.release.wait()
        return rules

    async def create_rule(
        self,
        *,
        name: str,
        description: str | None,
        severity: AlertSeverity,
        conditions: RuleConditions,
        enabled: bool,
        template_key: str | None,
        now_ms: int,
    ) -> AlertRuleRecord:
        record = await self._real.create_rule(
            name=name,
            description=description,
            severity=severity,
            conditions=conditions,
            enabled=enabled,
            template_key=template_key,
            now_ms=now_ms,
        )
        self.committed.set()
        return record

    async def delete_rule(self, rule_id: int) -> bool:
        deleted = await self._real.delete_rule(rule_id)
        self.committed.set()
        return deleted


#: Upper bound on the whole race; it settles in milliseconds when nothing is wrong.
RACE_TIMEOUT_S = 5.0


async def race_two_mutations(
    repository: GatedRepository,
    first: Coroutine[Any, Any, object],
    second: Callable[[], Coroutine[Any, Any, object]],
) -> None:
    """Hold ``first``'s reload after its read, then commit ``second`` under it.

    Asserts the property the lock exists for: the second mutation's reload
    does not even *start* reading while the first reload holds a set it has
    yet to apply. Unserialised it would — and could then apply its newer set
    before the first reload applied the older one over it.

    Every wait is bounded by :data:`RACE_TIMEOUT_S`, and whatever is still
    running afterwards is cancelled: the repo has no pytest timeout, so a
    regression that deadlocks a reload must fail here rather than hang CI.
    """
    tasks: list[asyncio.Task[object]] = []
    try:
        async with asyncio.timeout(RACE_TIMEOUT_S):
            repository.hold_next_read()
            tasks.append(asyncio.create_task(first))
            await repository.held.wait()
            reads_before = repository.reads_started
            repository.committed.clear()
            tasks.append(asyncio.create_task(second()))
            # Set inside the second task once its write has committed. By the
            # time this resumes, that task has run on to its next real
            # suspension point: the reload lock, or (unserialised) the second
            # read's database I/O.
            await repository.committed.wait()
            assert repository.reads_started == reads_before, (
                "a second reload read the rules while the first had not yet applied its own"
            )
            repository.release.set()
            await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()


async def test_two_concurrent_creates_end_on_the_newer_rule_set(
    make_service: ServiceFactory, database: Database
) -> None:
    service = make_service()
    await service.start()
    repository = GatedRepository(database)
    service._repository = repository  # type: ignore[assignment]
    try:
        await race_two_mutations(
            repository,
            service.create_rule(
                name="First", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
            ),
            lambda: service.create_rule(
                name="Second", description=None, severity=AlertSeverity.INFO, conditions=RARE
            ),
        )

        assert [compiled.rule.name for compiled in service.engine.rules] == ["First", "Second"]
    finally:
        await service.stop()


async def test_a_rule_deleted_during_another_reload_never_comes_back(
    make_service: ServiceFactory, database: Database
) -> None:
    service = make_service()
    await service.start()
    repository = GatedRepository(database)
    service._repository = repository  # type: ignore[assignment]
    try:
        doomed = await service.create_rule(
            name="Doomed", description=None, severity=AlertSeverity.INFO, conditions=MILITARY
        )

        await race_two_mutations(
            repository,
            service.create_rule(
                name="Kept", description=None, severity=AlertSeverity.INFO, conditions=RARE
            ),
            lambda: service.delete_rule(doomed.id),
        )

        assert [compiled.rule.name for compiled in service.engine.rules] == ["Kept"]
    finally:
        await service.stop()


async def test_a_rule_re_created_after_the_newest_is_deleted_gets_a_new_id_and_fires(
    make_service: ServiceFactory,
    live: LiveStore,
    metadata: MetadataService,
    persistence: PersistenceWorker,
    database: Database,
) -> None:
    """Issue #390 end to end: delete the newest rule, create another, and the
    new one has an id never used before and fires for an aircraft whose open
    sighting the deleted rule had already matched."""
    service = make_service()
    await service.start()
    try:
        deleted = await service.create_rule(
            name="Near", description=None, severity=AlertSeverity.HIGH, conditions=NEAR
        )
        near(live, "ae1463")
        await settle(metadata)
        await persistence.process_pending()
        assert (await service.engine.process_pending()).recorded == 1

        assert await service.delete_rule(deleted.id) is True
        created = await service.create_rule(
            name="Near again", description=None, severity=AlertSeverity.HIGH, conditions=NEAR
        )
        near(live, "ae1463", second=1)
        result = await service.engine.process_pending()
    finally:
        await service.stop()

    assert created.id > deleted.id
    assert result.recorded == 1
    async with database.read_session() as session:
        rule_ids = (await session.execute(text("SELECT rule_id FROM alert_matches"))).scalars()
        assert list(rule_ids) == [created.id]


async def test_a_watchlist_re_created_after_the_newest_is_deleted_gets_a_new_id(
    watchlists: WatchlistService,
) -> None:
    """A rule's ``watchlist_id`` outlives the watchlist, so the id is not reused."""
    first = await watchlists.create_watchlist(name="First", description=None)
    await watchlists.delete_watchlist(first.id)

    second = await watchlists.create_watchlist(name="Second", description=None)

    assert second.id > first.id


# ------------------------------------------------- watchlist name resolution


async def test_a_watchlist_id_condition_compiles_to_the_watchlists_name(
    make_service: ServiceFactory, watchlists: WatchlistService
) -> None:
    created = await watchlists.create_watchlist(name="Locals", description=None)
    service = make_service()
    await service.start()
    try:
        await service.create_rule(
            name="Watched",
            description=None,
            severity=AlertSeverity.INTERESTING,
            conditions=RuleConditions(watchlist_id=created.id),
        )

        (compiled,) = service.engine.rules
        assert compiled.watchlist_name == "Locals"
        assert not compiled.unresolved_watchlist
    finally:
        await service.stop()


async def test_renaming_a_watchlist_recompiles_the_rule_that_names_it(
    make_service: ServiceFactory, watchlists: WatchlistService
) -> None:
    """A rename happens through the watchlist API, not this one, so the two are
    connected by the index seam — without it the rule would keep matching the
    old name for the rest of the process's life."""
    created = await watchlists.create_watchlist(name="Locals", description=None)
    service = make_service()
    await service.start()
    try:
        await service.create_rule(
            name="Watched",
            description=None,
            severity=AlertSeverity.INTERESTING,
            conditions=RuleConditions(watchlist_id=created.id),
        )

        await watchlists.rename_watchlist(created.id, name="Neighbours", description=None)

        (compiled,) = service.engine.rules
        assert compiled.watchlist_name == "Neighbours"
    finally:
        await service.stop()


async def test_deleting_a_watchlist_leaves_its_rule_matching_nothing(
    make_service: ServiceFactory, watchlists: WatchlistService
) -> None:
    """The honest outcome: a rule about a watchlist that no longer exists has
    no aircraft it can be true of."""
    created = await watchlists.create_watchlist(name="Locals", description=None)
    await watchlists.add_entry(
        created.id, kind=WatchlistEntryKind.ICAO24, value="ae1463", note=None
    )
    service = make_service()
    await service.start()
    try:
        await service.create_rule(
            name="Watched",
            description=None,
            severity=AlertSeverity.INTERESTING,
            conditions=RuleConditions(watchlist_id=created.id),
        )

        await watchlists.delete_watchlist(created.id)

        (compiled,) = service.engine.rules
        assert compiled.unresolved_watchlist
    finally:
        await service.stop()


async def test_stopping_the_service_detaches_the_watchlist_seam(
    make_service: ServiceFactory, watchlists: WatchlistService, database: Database
) -> None:
    """A stopped service must not keep recompiling: its engine is gone."""
    service = make_service()
    await service.start()
    await service.stop()

    # No exception, and no work: the listener is no longer registered.
    await watchlists.create_watchlist(name="After", description=None)

    assert not service.engine.running


# ------------------------------------------------------------- alert radius


async def test_the_configured_alert_radius_bounds_a_rule_end_to_end(
    make_service: ServiceFactory,
    live: LiveStore,
    metadata: MetadataService,
    persistence: PersistenceWorker,
    database: Database,
) -> None:
    """SPEC §66's radius is a property of the installation, so it reaches the
    engine through the service rather than through any rule — and it is read
    through a callable, because ``PUT /api/internal/config`` can change it on a
    running app."""
    service = make_service(alert_radius_nm=25.0)
    await service.start()
    try:
        await service.create_rule(
            name="First ever",
            description=None,
            severity=AlertSeverity.INFO,
            conditions=RARE,
        )
        far_away(live, "ae1463")
        await settle(metadata)
        await persistence.process_pending()

        assert (await service.engine.process_pending()).recorded == 0
    finally:
        await service.stop()


# ------------------------------------------------------------ delivery state


async def seed_match(database: Database) -> int:
    """One airframe, one sighting, one recorded emergency match; its id.

    Written through the repository over hand-seeded parent rows rather than by
    running the engine: these tests are about what the service does with a
    match id, not about how a match came to exist.
    """
    async with database.writer_session() as session:
        await session.execute(
            text(
                "INSERT INTO aircraft (id, icao24, first_seen_ms, last_seen_ms) "
                "VALUES (1, 'ae1463', :now, :now)"
            ),
            {"now": NOW_MS},
        )
        await session.execute(
            text("INSERT INTO sightings (id, aircraft_id, started_ms) VALUES (10, 1, :now)"),
            {"now": NOW_MS},
        )
    (match_id,) = await AlertRepository(database).record_matches(
        [
            NewAlertMatch(
                sighting_id=10,
                aircraft_id=1,
                matched_ms=NOW_MS,
                severity=AlertSeverity.CRITICAL,
                reason="Emergency squawk 7700 (general emergency)",
                builtin_key="emergency_7700",
            )
        ]
    )
    assert match_id is not None
    return match_id


async def test_marking_a_match_notified_is_reported_by_the_history(
    make_service: ServiceFactory, database: Database
) -> None:
    """Issue #104's whole point: before this there was no write path, so the
    Alerts page's "Notified" marker was a field stuck at ``false``."""
    match_id = await seed_match(database)
    service = make_service()

    assert await service.mark_match_notified(match_id) is True

    (stored,) = await AlertRepository(database).list_matches(limit=10, offset=0)
    assert stored.notified is True


async def test_marking_a_match_notified_again_is_a_no_op_success(
    make_service: ServiceFactory, database: Database
) -> None:
    """Two tabs on one receiver both deliver and both report; the second says
    nothing new and must not fail for saying it."""
    match_id = await seed_match(database)
    service = make_service()
    await service.mark_match_notified(match_id)

    assert await service.mark_match_notified(match_id) is True


async def test_marking_an_unknown_match_answers_false(
    make_service: ServiceFactory, database: Database
) -> None:
    await seed_match(database)

    assert await make_service().mark_match_notified(9_999) is False


async def test_marking_a_match_notified_needs_no_started_service(
    make_service: ServiceFactory, database: Database
) -> None:
    """Nothing about a rule changes, so unlike every CRUD method above it this
    recompiles nothing — and therefore needs no engine to recompile."""
    match_id = await seed_match(database)

    assert await make_service().mark_match_notified(match_id) is True
