"""Degraded-state rendering for the diagnostics aggregator (SPEC §67).

:func:`collect_diagnostics` reads only ``app.state``, so these tests drive it
with a stub instead of a running application. That is the point: the states
worth testing — a decoder that is down, an integrity check that failed, a
database that cannot be read at all — are awkward to provoke in a real app and
trivial to describe here, and the roadmap asks for "sensible degraded-state
rendering" for every item rather than only the healthy path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from flightsite.api.schemas import DiagnosticsMetadata
from flightsite.counters import READ_POOL_EXHAUSTIONS, CounterRegistry
from flightsite.db import ReadPoolExhausted
from flightsite.diagnostics import STATUS_DEGRADED, STATUS_DOWN, STATUS_OK
from flightsite.diagnostics.errors import DATABASE, INGESTION, ErrorRing
from flightsite.diagnostics.service import collect_diagnostics
from flightsite.ingest.health import AdapterHealth, HealthState
from flightsite.ingest.types import AircraftStateUpdate
from flightsite.live.aircraft import appear
from flightsite.live.events import AircraftAppeared, EventDispatcher, LiveEvent
from flightsite.maintenance.model import (
    JobOutcome,
    JobReport,
    MaintenanceReport,
    QuickCheckOutcome,
    VacuumRefusal,
)
from flightsite.metadata.registry import SourceRunState, SourceStatus, SourceStatusRecord
from flightsite.sightings.recovery import RecoveryReport

NOW = datetime(2026, 8, 31, 14, 0, 0, tzinfo=UTC)


@dataclass
class _FakeIngestion:
    health_value: AdapterHealth
    batches_ingested: int = 0
    updates_ingested: int = 0

    def health(self) -> AdapterHealth:
        return self.health_value


class _FakeMetadata:
    def __init__(self, records: tuple[SourceStatusRecord, ...]) -> None:
        self._records = records

    async def statuses(self) -> tuple[SourceStatusRecord, ...]:
        return self._records


def _app(**state: Any) -> Any:
    """A stand-in exposing only what the collector reads."""
    return SimpleNamespace(state=SimpleNamespace(**state))


def _connected_decoder() -> _FakeIngestion:
    """A healthy decoder, so a roll-up assertion isolates what it is testing.

    Without one the collector correctly reports ``unconfigured`` and degrades
    the whole install — which would make a metadata assertion pass for the
    wrong reason.
    """
    return _FakeIngestion(AdapterHealth(state=HealthState.CONNECTED))


async def _collect(**state: Any) -> dict[str, Any]:
    return await collect_diagnostics(
        _app(**state),
        counters=CounterRegistry(),
        ring=ErrorRing(),
        now=NOW,
    )


class TestDecoderState:
    @pytest.mark.asyncio
    async def test_no_decoder_reads_as_unconfigured_not_down(self) -> None:
        """A first-run install is not an outage — there is nothing to be down."""
        payload = await _collect(ingestion=None)

        assert payload["decoder"]["state"] == "unconfigured"
        assert payload["decoder"]["configured"] is False
        assert payload["status"] == STATUS_DEGRADED

    @pytest.mark.asyncio
    async def test_a_connected_decoder_is_ok(self) -> None:
        payload = await _collect(
            ingestion=_FakeIngestion(
                AdapterHealth(
                    state=HealthState.CONNECTED,
                    last_success=NOW - timedelta(seconds=2),
                    total_successes=91,
                ),
                batches_ingested=12,
                updates_ingested=340,
            )
        )

        decoder = payload["decoder"]
        assert decoder["state"] == "connected"
        assert decoder["last_success"] == "2026-08-31T13:59:58.000Z"
        assert decoder["batches_ingested"] == 12
        assert payload["status"] == STATUS_OK

    @pytest.mark.asyncio
    async def test_a_down_decoder_drives_the_overall_status_down(self) -> None:
        payload = await _collect(
            ingestion=_FakeIngestion(
                AdapterHealth(
                    state=HealthState.DOWN,
                    consecutive_failures=7,
                    last_error="connection refused",
                    last_failure=NOW - timedelta(seconds=5),
                    next_retry_delay_s=30.0,
                )
            )
        )

        assert payload["decoder"]["state"] == "down"
        assert payload["decoder"]["last_error"] == "connection refused"
        assert payload["decoder"]["next_retry_delay_s"] == 30.0
        assert payload["status"] == STATUS_DOWN

    @pytest.mark.asyncio
    async def test_a_degraded_decoder_is_reported_as_degraded(self) -> None:
        payload = await _collect(
            ingestion=_FakeIngestion(AdapterHealth(state=HealthState.DEGRADED))
        )

        assert payload["decoder"]["state"] == "degraded"
        assert payload["status"] == STATUS_DEGRADED


class TestLivePicture:
    @pytest.mark.asyncio
    async def test_the_freshest_last_seen_is_the_last_aircraft_update(self) -> None:
        live = SimpleNamespace(
            counts=lambda: SimpleNamespace(total=2, positioned=1, non_positioned=1, stale=0),
            snapshot=lambda: (
                SimpleNamespace(last_seen=NOW - timedelta(seconds=30)),
                SimpleNamespace(last_seen=NOW - timedelta(seconds=4)),
            ),
        )
        payload = await _collect(live=live)

        assert payload["live"]["last_aircraft_update"] == "2026-08-31T13:59:56.000Z"
        assert payload["live"]["last_aircraft_update_age_s"] == 4.0
        assert payload["live"]["total"] == 2

    @pytest.mark.asyncio
    async def test_an_empty_sky_reports_null_rather_than_an_error(self) -> None:
        """No aircraft is a normal night, not a fault."""
        live = SimpleNamespace(
            counts=lambda: SimpleNamespace(total=0, positioned=0, non_positioned=0, stale=0),
            snapshot=lambda: (),
        )
        payload = await _collect(live=live)

        assert payload["live"]["last_aircraft_update"] is None
        assert payload["live"]["last_aircraft_update_age_s"] is None


class TestLiveEventAttribution:
    """Issue #185: a shed event is reported against the queue that shed it."""

    @staticmethod
    def _event() -> LiveEvent:
        aircraft = appear(AircraftStateUpdate(icao="4ca7b3", timestamp=NOW), now=0.0)
        return AircraftAppeared(aircraft=aircraft, at=aircraft.last_seen)

    @classmethod
    def _live(cls, dispatcher: EventDispatcher) -> Any:
        return SimpleNamespace(
            counts=lambda: SimpleNamespace(total=0, positioned=0, non_positioned=0, stale=0),
            snapshot=lambda: (),
            events=dispatcher,
        )

    @pytest.mark.asyncio
    async def test_a_subscriber_is_reported_under_its_own_name(self) -> None:
        dispatcher = EventDispatcher()
        dispatcher.subscribe("persistence", maxsize=1)
        dispatcher.subscribe("websocket", maxsize=16)
        for _ in range(4):
            dispatcher.publish(self._event())

        payload = await _collect(live=self._live(dispatcher))

        subscribers = {row["name"]: row for row in payload["live_events"]["subscribers"]}
        assert subscribers["persistence"]["dropped"] == 3
        assert subscribers["persistence"]["capacity"] == 1
        assert subscribers["persistence"]["overflowed"] is True
        assert subscribers["websocket"]["dropped"] == 0
        assert subscribers["websocket"]["pending"] == 4
        assert payload["live_events"]["published"] == 4

    @pytest.mark.asyncio
    async def test_the_total_is_the_sum_of_the_subscribers(self) -> None:
        dispatcher = EventDispatcher()
        dispatcher.subscribe("persistence", maxsize=1)
        dispatcher.subscribe("alerts", maxsize=2)
        for _ in range(5):
            dispatcher.publish(self._event())

        payload = await _collect(live=self._live(dispatcher))

        assert payload["live_events"]["dropped"] == sum(
            row["dropped"] for row in payload["live_events"]["subscribers"]
        )
        assert payload["live_events"]["dropped"] == 7

    @pytest.mark.asyncio
    async def test_the_websocket_section_reports_only_its_own_drops(self) -> None:
        """The whole point of the slice: the browser feed is not blamed for
        events the persistence worker shed during a metadata import."""
        dispatcher = EventDispatcher()
        dispatcher.subscribe("persistence", maxsize=1)
        dispatcher.subscribe("websocket", maxsize=2)
        for _ in range(5):
            dispatcher.publish(self._event())

        payload = await _collect(live=self._live(dispatcher))

        assert payload["websocket"]["events_dropped"] == 3
        assert payload["live_events"]["dropped"] == 7

    @pytest.mark.asyncio
    async def test_a_stopped_websocket_keeps_its_record(self) -> None:
        dispatcher = EventDispatcher()
        subscription = dispatcher.subscribe("websocket", maxsize=1)
        dispatcher.publish(self._event())
        dispatcher.publish(self._event())
        subscription.close()

        payload = await _collect(live=self._live(dispatcher))

        assert payload["live_events"]["subscribers"] == []
        assert payload["websocket"]["events_dropped"] == 1

    @pytest.mark.asyncio
    async def test_no_live_store_reports_zeros_rather_than_failing(self) -> None:
        payload = await _collect()

        assert payload["live_events"] == {"published": 0, "dropped": 0, "subscribers": []}
        assert payload["websocket"]["events_dropped"] == 0


class TestDatabaseHealth:
    @pytest.mark.asyncio
    async def test_a_failed_quick_check_takes_the_database_down(self) -> None:
        report = MaintenanceReport(
            quick_check=QuickCheckOutcome(
                healthy=False,
                checked_ms=int((NOW - timedelta(minutes=5)).timestamp() * 1000),
                rows=("row 3 missing from index",),
                error=None,
            )
        )
        payload = await _collect(maintenance=SimpleNamespace(report=report, running=True))

        assert payload["database"]["quick_check"]["healthy"] is False
        assert payload["database"]["quick_check"]["rows"] == ["row 3 missing from index"]
        assert payload["database"]["status"] == STATUS_DOWN
        assert payload["status"] == STATUS_DOWN

    @pytest.mark.asyncio
    async def test_a_never_run_quick_check_is_unknown_not_unhealthy(self) -> None:
        payload = await _collect(
            maintenance=SimpleNamespace(report=MaintenanceReport(), running=True)
        )

        assert payload["database"]["quick_check"]["healthy"] is None
        assert payload["database"]["status"] == STATUS_OK

    @pytest.mark.asyncio
    async def test_a_failed_maintenance_job_degrades_the_database(self) -> None:
        report = MaintenanceReport(
            cycles=4,
            last_cycle_ms=int(NOW.timestamp() * 1000),
            jobs={
                "retention": JobReport(
                    name="retention",
                    outcome=JobOutcome.FAILED,
                    started_ms=int(NOW.timestamp() * 1000),
                    duration_ms=12,
                    detail={"error": "disk full"},
                )
            },
        )
        payload = await _collect(maintenance=SimpleNamespace(report=report, running=True))

        maintenance = payload["database"]["maintenance"]
        assert maintenance["healthy"] is False
        assert maintenance["cycles"] == 4
        assert maintenance["jobs"]["retention"]["outcome"] == "failed"
        assert maintenance["jobs"]["retention"]["detail"] == {"error": "disk full"}
        assert payload["database"]["status"] == STATUS_DEGRADED

    @pytest.mark.asyncio
    async def test_a_vacuum_refusal_reaches_diagnostics_with_its_numbers(self) -> None:
        """Issue #116: the Health page's only route to "why has this never run?".

        The gap travels with the reason because the free-space requirement
        scales with the database — without both numbers an operator cannot see
        that this particular refusal will never clear on its own.
        """
        report = MaintenanceReport(
            cycles=9,
            last_cycle_ms=int(NOW.timestamp() * 1000),
            vacuum_refusal=VacuumRefusal(
                reason="insufficient_free_space",
                required_free_bytes=9_000_000_000,
                available_free_bytes=3_100_000_000,
            ),
        )
        payload = await _collect(maintenance=SimpleNamespace(report=report, running=True))

        refusal = payload["database"]["maintenance"]["vacuum_refusal"]
        assert refusal == {
            "reason": "insufficient_free_space",
            "required_free_bytes": 9_000_000_000,
            "available_free_bytes": 3_100_000_000,
        }
        # Declining to rewrite a healthy database is the policy working, so it
        # informs without degrading the database's status.
        assert payload["database"]["status"] == STATUS_OK

    @pytest.mark.asyncio
    async def test_no_vacuum_refusal_is_reported_as_null_not_omitted(self) -> None:
        """The key set stays stable; ``null`` is how "nothing to report" is said."""
        payload = await _collect(
            maintenance=SimpleNamespace(report=MaintenanceReport(cycles=1), running=True)
        )

        assert payload["database"]["maintenance"]["vacuum_refusal"] is None

    @pytest.mark.asyncio
    async def test_recovery_anomalies_are_surfaced(self) -> None:
        worker = SimpleNamespace(recovery=RecoveryReport(recovered=3, orphan_sightings=2, failed=1))
        payload = await _collect(persistence=worker)

        assert payload["database"]["recovery"]["recovered"] == 3
        assert payload["database"]["recovery"]["anomalies"] == 3
        assert payload["database"]["status"] == STATUS_DEGRADED

    @pytest.mark.asyncio
    async def test_a_clean_recovery_is_not_a_problem(self) -> None:
        worker = SimpleNamespace(recovery=RecoveryReport(recovered=5, continued=2))
        payload = await _collect(persistence=worker)

        assert payload["database"]["recovery"]["anomalies"] == 0
        assert payload["database"]["status"] == STATUS_OK

    @pytest.mark.asyncio
    async def test_an_unreadable_database_is_reported_not_raised(self) -> None:
        """The rest of the page is still worth rendering."""

        class _BrokenDatabase:
            def read_session(self) -> Any:
                raise OSError("disk I/O error")

        payload = await _collect(database=_BrokenDatabase())

        assert payload["database"]["reachable"] is False
        # Unreachable is not "busy": a broken file is down, not a full pool (#377).
        assert payload["database"]["busy"] is False
        assert payload["database"]["status"] == STATUS_DOWN
        assert payload["database"]["storage"]["database_bytes"] is None
        # The key set stays stable even on the failure path (§2.7).
        assert "file_bytes" in payload["database"]["storage"]
        assert payload["versions"]["backend"]


class _BusyMetadata:
    """A metadata service whose status read finds the read pool busy."""

    def __init__(self) -> None:
        self.calls = 0

    async def statuses(self) -> tuple[SourceStatusRecord, ...]:
        self.calls += 1
        raise ReadPoolExhausted(timeout_s=5.0, waited_s=5.0)


class TestBusyReadPool:
    """#377: a busy read pool is busy, not unreachable, and it is counted."""

    @pytest.mark.asyncio
    async def test_a_busy_probe_is_busy_counted_once_and_skips_the_metadata_read(self) -> None:
        class _BusyDatabase:
            def read_session(self) -> Any:
                raise ReadPoolExhausted(timeout_s=5.0, waited_s=5.0)

        metadata = _BusyMetadata()
        registry = CounterRegistry()
        payload = await collect_diagnostics(
            _app(database=_BusyDatabase(), metadata=metadata, ingestion=_connected_decoder()),
            counters=registry,
            ring=ErrorRing(),
            now=NOW,
        )

        assert payload["database"]["busy"] is True
        assert payload["database"]["reachable"] is True
        assert payload["database"]["status"] == STATUS_DEGRADED
        assert payload["status"] == STATUS_DEGRADED
        assert registry.snapshot()[READ_POOL_EXHAUSTIONS] == 1
        assert payload["counters"][READ_POOL_EXHAUSTIONS] == 1
        # No second wait on the same busy pool.
        assert metadata.calls == 0
        assert payload["metadata"] == {"sources": [], "newest_success_at": None, "age_s": None}

    @pytest.mark.asyncio
    async def test_a_busy_metadata_read_is_busy_too(self) -> None:
        registry = CounterRegistry()
        payload = await collect_diagnostics(
            _app(metadata=_BusyMetadata(), ingestion=_connected_decoder()),
            counters=registry,
            ring=ErrorRing(),
            now=NOW,
        )

        assert payload["database"]["busy"] is True
        assert payload["database"]["reachable"] is True
        assert payload["database"]["status"] == STATUS_DEGRADED
        assert registry.snapshot()[READ_POOL_EXHAUSTIONS] == 1
        assert payload["counters"][READ_POOL_EXHAUSTIONS] == 1
        assert payload["metadata"] == {"sources": [], "newest_success_at": None, "age_s": None}

    @pytest.mark.asyncio
    async def test_no_metadata_service_publishes_the_schema_key_set(self) -> None:
        """The no-service path once published ``oldest_success_at``, which the
        schema (extra keys forbidden) would have turned into a 500."""
        payload = await _collect(metadata=None)

        assert set(payload["metadata"]) == set(DiagnosticsMetadata.model_fields)
        assert payload["metadata"] == {"sources": [], "newest_success_at": None, "age_s": None}
        DiagnosticsMetadata.model_validate(payload["metadata"])

    @pytest.mark.asyncio
    async def test_a_free_pool_is_not_busy(self) -> None:
        payload = await _collect()

        assert payload["database"]["busy"] is False
        assert payload["counters"][READ_POOL_EXHAUSTIONS] == 0


class TestMetadataAge:
    @pytest.mark.asyncio
    async def test_the_newest_successful_import_is_the_overall_age(self) -> None:
        older = int((NOW - timedelta(days=9)).timestamp() * 1000)
        newer = int((NOW - timedelta(days=2)).timestamp() * 1000)
        service = _FakeMetadata(
            (
                SourceStatusRecord(
                    source="mictronics",
                    status=SourceStatus.OK,
                    last_success_ms=older,
                    row_count=100,
                ),
                SourceStatusRecord(
                    source="faa",
                    status=SourceStatus.OK,
                    last_success_ms=newer,
                    row_count=200,
                ),
            )
        )
        payload = await _collect(metadata=service, ingestion=_connected_decoder())

        assert payload["metadata"]["age_s"] == pytest.approx(2 * 86400)
        assert len(payload["metadata"]["sources"]) == 2
        assert payload["status"] == STATUS_OK

    @pytest.mark.asyncio
    async def test_a_failed_source_degrades_the_install(self) -> None:
        service = _FakeMetadata(
            (
                SourceStatusRecord(
                    source="faa",
                    status=SourceStatus.FAILED,
                    last_error="download timed out",
                    run=SourceRunState(running=False),
                ),
            )
        )
        payload = await _collect(metadata=service, ingestion=_connected_decoder())

        assert payload["metadata"]["sources"][0]["last_error"] == "download timed out"
        assert payload["status"] == STATUS_DEGRADED

    @pytest.mark.asyncio
    async def test_never_imported_metadata_has_no_age(self) -> None:
        service = _FakeMetadata(
            (SourceStatusRecord(source="mictronics", status=SourceStatus.NEVER_RUN),)
        )
        payload = await _collect(metadata=service, ingestion=_connected_decoder())

        assert payload["metadata"]["age_s"] is None
        assert payload["metadata"]["newest_success_at"] is None
        assert payload["status"] == STATUS_OK


class TestEnrichmentSection:
    """The Health page's enrichment card reads these keys and no others."""

    #: 2026-08-31T00:00:00Z — the midnight after :data:`NOW`.
    MIDNIGHT_MS = 1_788_134_400_000

    @classmethod
    def _service(cls, **overrides: Any) -> Any:
        state: dict[str, Any] = {
            "enabled": True,
            "provider_name": "aerodatabox",
            "running": True,
            "circuit_open": False,
            "lookups": 308,
            "dropped": 0,
            "pending": 2,
            "budget": SimpleNamespace(
                limit=500, used_today=137, remaining=363, resets_at_ms=cls.MIDNIGHT_MS
            ),
            "cache_stats": SimpleNamespace(
                hits=4_112, misses=308, learned=57, stale_served=9, directory_hits=1_904
            ),
        }
        state.update(overrides)
        return SimpleNamespace(**state)

    @pytest.mark.asyncio
    async def test_the_budget_and_cache_counters_reach_the_payload(self) -> None:
        app = _app(enrichment=self._service())

        payload = await collect_diagnostics(
            app, counters=CounterRegistry(), ring=ErrorRing(), now=NOW
        )

        assert payload["enrichment"]["budget"] == {
            "limit": 500,
            "used_today": 137,
            "remaining": 363,
            "resets_at": "2026-08-31T00:00:00.000Z",
        }
        assert payload["enrichment"]["cache"] == {
            "hits": 4_112,
            "misses": 308,
            "learned": 57,
            "stale_served": 9,
            "directory_hits": 1_904,
        }
        assert payload["enrichment"]["provider"] == "aerodatabox"

    @pytest.mark.asyncio
    async def test_a_key_less_install_is_enabled_with_no_provider(self) -> None:
        """The two keys answer different questions (slice 071).

        ``enabled`` says route lookup is operating — the offline directory is
        enough for that — and ``provider`` says whether anything can reach past
        it. Reading one for the other would report a directory-only install as
        switched off.
        """
        service = self._service(provider_name=None)

        payload = await collect_diagnostics(
            _app(enrichment=service), counters=CounterRegistry(), ring=ErrorRing(), now=NOW
        )

        assert payload["enrichment"]["enabled"] is True
        assert payload["enrichment"]["provider"] is None

    @pytest.mark.asyncio
    async def test_a_service_from_before_the_new_counters_still_reports_zero(self) -> None:
        """Both keys are additive; a stats object without them is not a failure."""
        service = self._service(cache_stats=SimpleNamespace(hits=1, misses=2, learned=3))

        payload = await collect_diagnostics(
            _app(enrichment=service), counters=CounterRegistry(), ring=ErrorRing(), now=NOW
        )

        assert payload["enrichment"]["cache"]["stale_served"] == 0
        assert payload["enrichment"]["cache"]["directory_hits"] == 0

    @pytest.mark.asyncio
    async def test_an_uncapped_budget_reports_null_rather_than_zero(self) -> None:
        """``null`` means "no ceiling"; ``0`` would mean "nothing left today"."""
        service = self._service(
            budget=SimpleNamespace(
                limit=None, used_today=12, remaining=None, resets_at_ms=self.MIDNIGHT_MS
            )
        )

        payload = await collect_diagnostics(
            _app(enrichment=service), counters=CounterRegistry(), ring=ErrorRing(), now=NOW
        )

        budget = payload["enrichment"]["budget"]
        assert (budget["limit"], budget["remaining"]) == (None, None)
        assert budget["used_today"] == 12

    @pytest.mark.asyncio
    async def test_a_process_with_no_enrichment_service_still_answers(self) -> None:
        """Every section degrades rather than failing — including this one."""
        payload = await collect_diagnostics(
            _app(), counters=CounterRegistry(), ring=ErrorRing(), now=NOW
        )

        assert payload["enrichment"]["budget"] == {
            "limit": None,
            "used_today": 0,
            "remaining": None,
            "resets_at": "2026-09-01T00:00:00.000Z",
        }
        assert payload["enrichment"]["cache"] == {
            "hits": 0,
            "misses": 0,
            "learned": 0,
            "stale_served": 0,
            "directory_hits": 0,
        }
        assert payload["enrichment"]["provider"] is None


class TestCountersAndErrors:
    @pytest.mark.asyncio
    async def test_counter_values_reach_their_sections(self) -> None:
        registry = CounterRegistry()
        registry.increment("enrichment_failures", 4)
        registry.increment("ws_disconnects", 2)
        registry.increment("live_events_dropped", 9)

        payload = await collect_diagnostics(_app(), counters=registry, ring=ErrorRing(), now=NOW)

        assert payload["enrichment"]["failures"] == 4
        assert payload["websocket"]["disconnects"] == 2
        # `live_events_dropped` stays the process total and is published as a
        # counter; since slice 075 it is no longer the WebSocket's figure.
        assert payload["counters"]["live_events_dropped"] == 9
        assert payload["websocket"]["events_dropped"] == 0
        assert payload["counters"]["enrichment_failures"] == 4

    @pytest.mark.asyncio
    async def test_recent_errors_are_grouped_by_category(self) -> None:
        ring = ErrorRing()
        ring.record(
            at=NOW,
            category=INGESTION,
            event="decoder_poll_failed",
            level="WARNING",
            logger="flightsite.ingest.readsb",
        )
        ring.record(
            at=NOW,
            category=DATABASE,
            event="write_failed",
            level="ERROR",
            logger="flightsite.sightings.worker",
        )

        payload = await collect_diagnostics(_app(), counters=CounterRegistry(), ring=ring, now=NOW)

        assert payload["recent_errors"]["ingestion"][0]["event"] == "decoder_poll_failed"
        assert payload["recent_errors"]["database"][0]["level"] == "ERROR"
        assert payload["recent_errors"]["enrichment"] == []

    @pytest.mark.asyncio
    async def test_the_wire_list_is_bounded_even_when_the_ring_holds_more(self) -> None:
        """A long outage must not produce an unbounded response."""
        ring = ErrorRing(capacity=200)
        for index in range(200):
            ring.record(
                at=NOW,
                category=INGESTION,
                event=f"failure-{index}",
                level="WARNING",
                logger="flightsite.ingest.readsb",
            )

        payload = await collect_diagnostics(_app(), counters=CounterRegistry(), ring=ring, now=NOW)

        assert len(payload["recent_errors"]["ingestion"]) == 20


class TestNotificationsAndVersions:
    @pytest.mark.asyncio
    async def test_the_backend_defers_browser_permission_to_the_client(self) -> None:
        """No server can observe a browser permission; saying so is the honest answer."""
        payload = await _collect()

        assert payload["notifications"]["permission_known_by"] == "client"

    @pytest.mark.asyncio
    async def test_configured_notification_preferences_are_reported(self) -> None:
        from flightsite.config.models import Settings

        settings = Settings()
        settings.notifications.enabled = True
        settings.notifications.critical = True
        payload = await _collect(settings=settings)

        assert payload["notifications"]["configured_enabled"] is True
        assert payload["notifications"]["severities"]["critical"] is True

    @pytest.mark.asyncio
    async def test_versions_are_always_present(self) -> None:
        """Version is the one item that must never be unknown."""
        payload = await _collect()

        assert payload["versions"]["backend"]
        assert payload["versions"]["frontend"] == payload["versions"]["backend"]
        assert payload["versions"]["api"] == "v1"

    @pytest.mark.asyncio
    async def test_uptime_is_derived_from_the_monotonic_origin(self) -> None:
        import time

        payload = await _collect(start_time=time.monotonic() - 3600)

        assert payload["uptime"]["backend_s"] == pytest.approx(3600, abs=5)
        assert payload["uptime"]["started_at"] is not None

    @pytest.mark.asyncio
    async def test_uptime_is_unknown_before_the_app_records_a_start(self) -> None:
        payload = await _collect()

        assert payload["uptime"]["backend_s"] is None
        assert payload["uptime"]["started_at"] is None
