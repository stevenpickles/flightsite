"""Which activity events become webhook messages, and what they say (slice 111)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from flightsite.activity.model import StoredActivityEvent
from flightsite.webhook.message import (
    SCHEMA_VERSION,
    build_test_message,
    format_duration,
    message_for_event,
)

T0 = 1_795_000_000_000  # 2026-11-18T11:06:40Z


def event(type_: str, severity: str = "high", **payload: Any) -> StoredActivityEvent:
    return StoredActivityEvent(id=7, ts_ms=T0, type=type_, severity=severity, payload=payload)


def build(ev: StoredActivityEvent, **overrides: Any) -> Any:
    options: dict[str, Any] = {
        "scope": "self_alerts",
        "min_severity": "interesting",
        "feeder_alerts": True,
        "link_base": None,
    }
    options.update(overrides)
    return message_for_event(ev, **options)


class TestSelfAlerts:
    def test_decoder_down_raise_names_the_threshold_never_the_decoder_error(self) -> None:
        message = build(
            event(
                "self_alert_raised",
                condition="decoder_down",
                minutes=5,
                error="GET http://192.168.1.20:8080/data/aircraft.json: connection refused",
                since_ms=T0 - 300_000,
            )
        )
        assert message.title == "Self-alert: decoder down"
        assert message.message == "Disconnected for over 5 min"
        assert "http" not in json.dumps(message.document())
        assert message.resolved is False
        assert message.coalesce_key == "decoder_down"
        assert message.since_ms == T0 - 300_000

    def test_decoder_down_restore_is_a_resolution_with_the_duration(self) -> None:
        message = build(
            event("self_alert_restored", "info", condition="decoder_down", duration_s=3900.0)
        )
        assert message.title == "Self-alert cleared: decoder back"
        assert message.message == "Lasted 1 h 5 min"
        assert message.resolved is True
        assert message.severity == "info"
        assert message.coalesce_key == "decoder_down"

    def test_message_rate_raise_reports_rate_against_baseline(self) -> None:
        message = build(
            event(
                "self_alert_raised",
                condition="message_rate",
                rate_msgs_s=12.0,
                baseline_msgs_s=310.5,
                share_pct=40,
                minutes=15,
            )
        )
        assert message.title == "Self-alert: message rate collapsed"
        assert message.message == (
            "12.0 msg/s against a usual 310.5 msg/s for this hour · below 40% for 15 min"
        )

    def test_an_unknown_condition_still_says_which_way_it_went(self) -> None:
        message = build(event("self_alert_raised", condition="gps_lost"))
        assert message.title == "Self-alert raised"
        assert message.message == "gps lost"

    def test_self_alerts_are_sent_under_either_scope(self) -> None:
        ev = event("self_alert_raised", condition="decoder_down", minutes=5)
        assert build(ev, scope="self_alerts") is not None
        assert build(ev, scope="all") is not None

    def test_feeder_outage_and_restore(self) -> None:
        down = build(event("feeder_offline", feeder="fr24", label="FlightRadar24"))
        back = build(
            event("feeder_restored", "info", feeder="fr24", label="FlightRadar24", outage_s=125.0)
        )
        assert down.title == "Self-alert: FlightRadar24 offline"
        assert down.subject == "fr24"
        assert down.coalesce_key == "feeder_offline:fr24"
        assert back.title == "Self-alert cleared: FlightRadar24 back"
        assert back.message == "Down for 2 min"
        assert back.resolved is True

    def test_feeder_events_follow_the_feeder_toggle(self) -> None:
        assert build(event("feeder_offline", feeder="fr24"), feeder_alerts=False) is None


class TestAircraftAlerts:
    MATCH: dict[str, Any] = {  # noqa: RUF012 - read-only fixture
        "match_id": 41,
        "icao": "ae1463",
        "callsign": "RCH123",
        "registration": "05-5140",
        "type_code": "C17",
        "model": "Boeing C-17A Globemaster III",
        "operator": "United States Air Force",
        "reason": "Rule: Military aircraft",
        "distance_nm": 12.34,
        "altitude_ft": 24000,
        "military": True,
        "government": True,
        "law_enforcement": False,
    }

    def alert(self, severity: str = "high", **extra: Any) -> StoredActivityEvent:
        return StoredActivityEvent(
            id=9,
            ts_ms=T0,
            type="alert_triggered",
            severity=severity,
            icao24="ae1463",
            payload={**self.MATCH, **extra},
        )

    def test_only_sent_under_scope_all(self) -> None:
        assert build(self.alert(), scope="self_alerts") is None
        assert build(self.alert(), scope="all") is not None

    @pytest.mark.parametrize(
        ("severity", "floor", "sent"),
        [
            ("info", "interesting", False),
            ("interesting", "interesting", True),
            ("high", "critical", False),
            ("critical", "critical", True),
        ],
    )
    def test_min_severity_gates_aircraft_alerts(
        self, severity: str, floor: str, sent: bool
    ) -> None:
        message = build(self.alert(severity), scope="all", min_severity=floor)
        assert (message is not None) is sent

    def test_wording_follows_the_browser_notification(self) -> None:
        message = build(self.alert(), scope="all", link_base="http://fermi.local:8090/")
        assert message.title == "RCH123 · Rule: Military aircraft"
        assert message.message.split("\n") == [
            "05-5140 · C17 · Boeing C-17A Globemaster III · United States Air Force",
            "Military, Government",
            "12.3 nm · 24,000 ft",
        ]
        assert message.icao24 == "ae1463"
        assert message.link == "http://fermi.local:8090/aircraft/ae1463"
        assert message.coalesce_key is None

    def test_metric_units_convert_the_text_only(self) -> None:
        message = build(self.alert(), scope="all", units="metric")
        assert message.message.split("\n")[-1] == "22.9 km · 7,315 m"

    def test_emergency_squawk_leads_with_the_code(self) -> None:
        ev = StoredActivityEvent(
            id=10,
            ts_ms=T0,
            type="emergency_squawk",
            severity="critical",
            icao24="400abc",
            payload={
                "callsign": "BAW12",
                "reason": "Emergency squawk 7700 (general emergency)",
                "squawk": "7700",
                "emergency_source": "squawk",
                "emergency_kind": "general",
            },
        )
        message = build(ev, scope="all")
        assert message.title == "BAW12 · Emergency squawk 7700 · General emergency"
        assert message.message == "Emergency squawk 7700 (general emergency)"


def test_feed_news_never_becomes_a_message() -> None:
    for type_ in ("first_ever_aircraft", "range_record", "receiver_offline", "metadata_updated"):
        assert build(event(type_, "info"), scope="all", min_severity="info") is None


def test_document_carries_the_documented_fields() -> None:
    message = build(
        event("self_alert_raised", condition="decoder_down", minutes=5, since_ms=T0 - 60_000),
        link_base="https://flightsite.example/",
    )
    document = message.document()
    assert document == {
        "source": "flightsite",
        "schema": SCHEMA_VERSION,
        "type": "self_alert_raised",
        "category": "self_alert",
        "condition": "decoder_down",
        "subject": None,
        "resolved": False,
        "severity": "high",
        "priority": 8,
        "title": "Self-alert: decoder down",
        "message": "Disconnected for over 5 min",
        "content": "**Self-alert: decoder down**\nDisconnected for over 5 min",
        "timestamp": "2026-11-18T11:06:40.000Z",
        "since": "2026-11-18T11:05:40.000Z",
        "event_id": 7,
        "icao24": None,
        "link": "https://flightsite.example/health",
        "allowed_mentions": {"parse": []},
    }
    json.dumps(document)  # serializable as-is


def test_long_text_is_clipped() -> None:
    message = build(event("self_alert_raised", condition="gps_lost" + "x" * 5000))
    document = message.document()
    assert len(document["message"]) == 1000
    assert document["message"].endswith("…")


def test_test_message_is_marked_as_a_test() -> None:
    document = build_test_message(now_ms=T0, link_base=None).document()
    assert document["type"] == "test"
    assert document["category"] == "test"
    assert document["link"] is None


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0 s"),
        (59, "59 s"),
        (60, "1 min"),
        (3600, "1 h"),
        (3660, "1 h 1 min"),
        (90000, "1 d 1 h"),
    ],
)
def test_format_duration(seconds: float, text: str) -> None:
    assert format_duration(seconds) == text


def test_an_announcement_says_why_it_was_sent() -> None:
    from flightsite.webhook.message import CURRENTLY_ACTIVE_SUFFIX, message_for_active

    restart = message_for_active(condition="decoder_down", since_ms=T0, now_ms=T0)
    receiver = message_for_active(
        condition="feeder_offline",
        since_ms=T0,
        now_ms=T0,
        subject="fr24",
        label="FlightRadar24",
        suffix=CURRENTLY_ACTIVE_SUFFIX,
    )
    assert restart.message == "Still active after a FlightSite restart"
    assert receiver.title == "Self-alert: FlightRadar24 offline"
    assert receiver.message == "Currently active"
    assert receiver.event_id is None
