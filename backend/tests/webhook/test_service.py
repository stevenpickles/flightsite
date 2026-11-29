"""Webhook delivery against a real local HTTP receiver (slice 111)."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from flightsite.activity.model import StoredActivityEvent
from flightsite.config import Settings
from flightsite.webhook import DeliveryPolicy, WebhookService

from .conftest import Planned, Receiver

pytestmark = pytest.mark.usefixtures("isolated_data_dir")

TOKEN = "SENTINELTOKEN9f3a"
HEADER_SECRET = "Bearer SENTINELHDR77c1"


class RecordedLogs:
    """Stands in for the module logger (see ``tests/enrichment/test_economy.py``)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def _record(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))

    debug = info = warning = error = _record

    def named(self, event: str) -> list[dict[str, Any]]:
        return [fields for name, fields in self.events if name == event]


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> RecordedLogs:
    recorder = RecordedLogs()
    monkeypatch.setattr("flightsite.webhook.service.logger", recorder)
    return recorder


def settings_for(url: str | None, **webhook: Any) -> Settings:
    section: dict[str, Any] = {"enabled": url is not None, "url": url}
    section.update(webhook)
    return Settings.model_validate({"webhook": section})


def decoder_down(raised: bool = True, event_id: int = 1) -> StoredActivityEvent:
    return StoredActivityEvent(
        id=event_id,
        ts_ms=1_795_000_000_000,
        type="self_alert_raised" if raised else "self_alert_restored",
        severity="high" if raised else "info",
        payload={"condition": "decoder_down", "minutes": 5, "since_ms": 1_794_999_700_000},
    )


class Harness:
    def __init__(self, settings: Settings, **options: Any) -> None:
        self.settings: Settings | None = settings
        self.sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            await asyncio.sleep(0)

        options.setdefault("sleep", fake_sleep)
        self.service = WebhookService(settings=lambda: self.settings, **options)

    async def settle(self, predicate: Any, timeout_s: float = 5.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not reached")


@pytest.fixture
async def started() -> AsyncIterator[list[Harness]]:
    """Harnesses created through this list are stopped at teardown."""
    harnesses: list[Harness] = []
    yield harnesses
    for harness in harnesses:
        await harness.service.stop()


async def run(started: list[Harness], settings: Settings, **options: Any) -> Harness:
    harness = Harness(settings, **options)
    started.append(harness)
    await harness.service.start()
    return harness


def done(service: WebhookService) -> Any:
    return lambda: service.sent + service.failed > 0


async def test_a_self_alert_is_posted_as_json_with_the_configured_header(
    receiver: Receiver, started: list[Harness]
) -> None:
    url = f"{receiver.url}/hook/{TOKEN}?priority=high"
    harness = await run(
        started,
        settings_for(url, header_name="Authorization", header_value=HEADER_SECRET),
    )
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert harness.service.sent == 1
    assert len(receiver.requests) == 1
    request = receiver.requests[0]
    assert request.path == f"/hook/{TOKEN}?priority=high"
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Authorization"] == HEADER_SECRET
    assert request.headers["User-Agent"].startswith("FlightSite/")
    document = json.loads(request.body)
    assert document["type"] == "self_alert_raised"
    assert document["condition"] == "decoder_down"
    assert document["title"] == "Self-alert: decoder down"
    assert document["timestamp"].endswith("Z")


async def test_the_restore_is_sent_too(receiver: Receiver, started: list[Harness]) -> None:
    harness = await run(
        started,
        settings_for(receiver.url),
        policy=DeliveryPolicy(key_interval_ms=0),
    )
    harness.service.on_activity([decoder_down(True, 1)])
    harness.service.on_activity([decoder_down(False, 2)])
    await harness.settle(lambda: harness.service.sent == 2)
    assert [json.loads(r.body)["resolved"] for r in receiver.requests] == [False, True]


async def test_a_restore_inside_the_interval_is_delivered_once_it_passes(
    receiver: Receiver, started: list[Harness]
) -> None:
    harness = await run(
        started, settings_for(receiver.url), policy=DeliveryPolicy(key_interval_ms=300)
    )
    began = time.monotonic()
    harness.service.on_activity([decoder_down(True, 1), decoder_down(False, 2)])
    await harness.settle(lambda: harness.service.sent == 2)
    assert time.monotonic() - began >= 0.25
    assert [json.loads(r.body)["type"] for r in receiver.requests] == [
        "self_alert_raised",
        "self_alert_restored",
    ]


async def test_a_server_error_is_retried_with_backoff(
    receiver: Receiver, started: list[Harness]
) -> None:
    receiver.plan = [Planned(status=503), Planned(status=200)]
    harness = await run(started, settings_for(receiver.url), backoff_s=(2.0, 10.0))
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert len(receiver.requests) == 2
    assert harness.service.sent == 1
    assert harness.service.retries == 1
    assert harness.sleeps == [2.0]


async def test_retries_are_limited(receiver: Receiver, started: list[Harness]) -> None:
    receiver.default = Planned(status=500)
    harness = await run(started, settings_for(receiver.url), max_attempts=3)
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert len(receiver.requests) == 3
    assert harness.service.failed == 1
    assert harness.service.last_error == "HTTP 500"
    assert harness.sleeps == [2.0, 10.0]


async def test_a_client_error_is_not_retried(receiver: Receiver, started: list[Harness]) -> None:
    receiver.default = Planned(status=404)
    harness = await run(started, settings_for(receiver.url))
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert len(receiver.requests) == 1
    assert harness.service.failed == 1
    assert harness.service.last_status == 404
    assert harness.service.last_error == "HTTP 404"


async def test_a_redirect_is_not_followed(receiver: Receiver, started: list[Harness]) -> None:
    receiver.default = Planned(status=302, headers={"Location": f"{receiver.url}/elsewhere"})
    harness = await run(started, settings_for(f"{receiver.url}/hook"))
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert [r.path for r in receiver.requests] == ["/hook"]
    assert harness.service.failed == 1
    assert harness.service.last_error == "HTTP 302 (redirects are not followed)"


async def test_a_slow_receiver_times_out(receiver: Receiver, started: list[Harness]) -> None:
    receiver.default = Planned(delay_s=1.5)
    harness = await run(started, settings_for(receiver.url), timeout_s=0.1, max_attempts=2)
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert harness.service.failed == 1
    assert harness.service.last_error == "timeout"
    assert harness.service.retries == 1


async def test_an_unreachable_receiver_is_a_connection_failure_without_the_url(
    started: list[Harness], logs: RecordedLogs
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Nothing listens on `port` once the probe socket is closed.
    harness = await run(started, settings_for(f"http://127.0.0.1:{port}/{TOKEN}"), max_attempts=1)
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))

    assert harness.service.last_error == "connection failed"
    assert TOKEN not in json.dumps(harness.service.snapshot())
    assert TOKEN not in repr(logs.events)
    assert logs.named("webhook_delivery_failed")[0]["error"] == "connection failed"


async def test_secrets_never_reach_the_snapshot_or_the_logs(
    receiver: Receiver, started: list[Harness], logs: RecordedLogs
) -> None:
    receiver.plan = [Planned(status=500), Planned(status=204)]
    harness = await run(
        started,
        settings_for(f"{receiver.url}/{TOKEN}", header_name="X-Token", header_value=HEADER_SECRET),
    )
    harness.service.on_activity([decoder_down()])
    await harness.settle(done(harness.service))
    await harness.service.send_test()

    snapshot = json.dumps(harness.service.snapshot())
    assert harness.service.snapshot()["configured"] is True
    for secret in (TOKEN, "SENTINELHDR"):
        assert secret not in snapshot
        assert secret not in repr(logs.events)


async def test_a_full_queue_drops_and_counts(logs: RecordedLogs) -> None:
    harness = Harness(settings_for("http://127.0.0.1:9/hook"), queue_size=2)
    # Not started: nothing drains the queue.
    harness.service.on_activity([decoder_down(True, n) for n in range(5)])
    assert harness.service.queued == 2
    assert harness.service.dropped == 3
    # One warning per overflow episode, not one per message.
    assert len(logs.named("webhook_queue_full")) == 1


async def test_the_seam_never_blocks_on_a_slow_receiver(
    receiver: Receiver, started: list[Harness]
) -> None:
    receiver.default = Planned(delay_s=0.5)
    harness = await run(started, settings_for(receiver.url))
    began = time.perf_counter()
    for n in range(20):
        harness.service.on_activity([decoder_down(n % 2 == 0, n)])
    assert time.perf_counter() - began < 0.05


async def test_nothing_is_queued_while_disabled() -> None:
    harness = Harness(settings_for(None))
    harness.service.on_activity([decoder_down()])
    assert harness.service.queued == 0
    harness.settings = Settings.model_validate(
        {"webhook": {"enabled": False, "url": "http://127.0.0.1:9/"}}
    )
    harness.service.on_activity([decoder_down()])
    assert harness.service.queued == 0


async def test_aircraft_alerts_need_scope_all() -> None:
    alert = StoredActivityEvent(
        id=3, ts_ms=0, type="alert_triggered", severity="high", payload={"reason": "Rule: x"}
    )
    harness = Harness(settings_for("http://127.0.0.1:9/"))
    harness.service.on_activity([alert])
    assert harness.service.queued == 0
    harness.settings = settings_for("http://127.0.0.1:9/", scope="all")
    harness.service.on_activity([alert])
    assert harness.service.queued == 1


async def test_disabling_after_enqueue_stops_delivery(
    receiver: Receiver, started: list[Harness]
) -> None:
    harness = Harness(settings_for(receiver.url))
    started.append(harness)
    harness.service.on_activity([decoder_down()])
    harness.settings = Settings.model_validate({"webhook": {"enabled": False, "url": receiver.url}})
    await harness.service.start()
    await harness.settle(lambda: harness.service.queued == 0)
    await asyncio.sleep(0.05)
    assert receiver.requests == []


class TestSendTest:
    async def test_posts_the_test_document_once(self, receiver: Receiver) -> None:
        receiver.default = Planned(status=500)
        harness = Harness(settings_for(receiver.url, link_base_url="http://fermi.local:8090"))
        result = await harness.service.send_test()
        await harness.service.stop()

        assert len(receiver.requests) == 1  # no retries for a test
        assert result.ok is False
        assert result.status_code == 500
        document = json.loads(receiver.requests[0].body)
        assert document["type"] == "test"
        assert document["link"] == "http://fermi.local:8090/"
        assert harness.service.failed == 0  # tests do not move the counters

    async def test_works_before_the_webhook_is_enabled(self, receiver: Receiver) -> None:
        harness = Harness(
            Settings.model_validate({"webhook": {"enabled": False, "url": receiver.url}})
        )
        result = await harness.service.send_test()
        await harness.service.stop()
        assert result.ok is True
        assert result.status_code == 204

    async def test_reports_a_missing_url(self) -> None:
        harness = Harness(settings_for(None))
        result = await harness.service.send_test()
        assert result.ok is False
        assert result.error == "no webhook URL is configured"
