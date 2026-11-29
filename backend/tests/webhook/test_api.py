"""The webhook through the running app: config, Send test, diagnostics, the seam."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from flightsite.activity.model import StoredActivityEvent
from flightsite.app import create_app
from flightsite.config import SECRET_MASK

from .conftest import Receiver

TOKEN = "SENTINELTOKEN9f3a"
HEADER_SECRET = "Bearer SENTINELHDR77c1"


@pytest.fixture
def client(isolated_data_dir: Path) -> Iterator[TestClient]:
    with TestClient(create_app(isolated_data_dir)) as test_client:
        yield test_client


def configure(client: TestClient, url: str, **extra: object) -> dict[str, object]:
    section: dict[str, object] = {
        "enabled": True,
        "url": url,
        "header_name": "Authorization",
        "header_value": HEADER_SECRET,
    }
    section.update(extra)
    response = client.put("/api/internal/config", json={"webhook": section})
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


def test_off_by_default(client: TestClient) -> None:
    body = client.get("/api/internal/config").json()
    assert body["config"]["webhook"] == {
        "enabled": False,
        "url": None,
        "scope": "self_alerts",
        "min_severity": "interesting",
        "header_name": None,
        "header_value": None,
        "link_base_url": None,
    }
    assert body["secrets_set"]["webhook.url"] is False


def test_the_url_and_header_are_stored_as_secrets_and_masked(
    client: TestClient, isolated_data_dir: Path
) -> None:
    body = configure(client, f"https://ntfy.example/{TOKEN}")
    text = json.dumps(body)
    assert TOKEN not in text
    assert "SENTINELHDR" not in text
    webhook = body["config"]["webhook"]  # type: ignore[index]
    assert webhook["url"] == SECRET_MASK
    assert webhook["header_value"] == SECRET_MASK
    assert body["secrets_set"]["webhook.url"] is True  # type: ignore[index]

    config_yaml = (isolated_data_dir / "config.yaml").read_text(encoding="utf-8")
    assert TOKEN not in config_yaml
    secrets = yaml.safe_load((isolated_data_dir / "secrets.yaml").read_text(encoding="utf-8"))
    assert secrets["webhook"]["url"] == f"https://ntfy.example/{TOKEN}"

    # Sending the masked document back leaves the secrets unchanged.
    again = client.put("/api/internal/config", json={"webhook": webhook}).json()
    assert again["secrets_set"]["webhook.url"] is True


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", f"ftp://host/{TOKEN}", f"gopher://{TOKEN}", "http:///nohost"]
)
def test_a_rejected_url_is_not_echoed(client: TestClient, url: str) -> None:
    response = client.put("/api/internal/config", json={"webhook": {"url": url}})
    assert response.status_code == 422
    assert TOKEN not in response.text
    assert "webhook.url" in response.text


def test_enabling_requires_a_url(client: TestClient) -> None:
    response = client.put("/api/internal/config", json={"webhook": {"enabled": True}})
    assert response.status_code == 422


def test_a_reserved_header_is_rejected(client: TestClient) -> None:
    response = client.put("/api/internal/config", json={"webhook": {"header_name": "Host"}})
    assert response.status_code == 422


def test_send_test_posts_to_the_saved_url(client: TestClient, receiver: Receiver) -> None:
    configure(client, f"{receiver.url}/{TOKEN}", link_base_url="http://fermi.local:8090")
    response = client.post("/api/internal/webhook/test")

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["status_code"] == 204
    assert TOKEN not in response.text
    document = json.loads(receiver.requests[0].body)
    assert document["type"] == "test"
    assert receiver.requests[0].headers["Authorization"] == HEADER_SECRET


def test_send_test_without_a_url_reports_it(client: TestClient) -> None:
    response = client.post("/api/internal/webhook/test")
    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "status_code": None,
        "error": "no webhook URL is configured",
        "elapsed_ms": 0,
    }


def test_the_internal_route_is_not_in_the_published_schema(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    assert not any("webhook" in path for path in paths)


def test_diagnostics_reports_delivery_without_the_secrets(
    client: TestClient, receiver: Receiver
) -> None:
    configure(client, f"{receiver.url}/{TOKEN}")
    response = client.get("/api/v1/diagnostics")

    assert response.status_code == 200
    webhook = response.json()["webhook"]
    assert webhook["enabled"] is True
    assert webhook["configured"] is True
    assert webhook["running"] is True
    assert TOKEN not in response.text
    assert "SENTINELHDR" not in response.text


def test_a_published_self_alert_reaches_the_receiver(
    client: TestClient, receiver: Receiver
) -> None:
    """End to end from the activity seam: what the WebSocket gets, the webhook gets."""
    configure(client, f"{receiver.url}/{TOKEN}")
    app = client.app
    event = StoredActivityEvent(
        id=501,
        ts_ms=1_795_000_000_000,
        type="self_alert_raised",
        severity="high",
        payload={"condition": "decoder_down", "minutes": 5},
    )
    app.state.activity._publish([event])  # type: ignore[attr-defined]

    deadline = time.monotonic() + 5.0
    while not receiver.requests and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(receiver.requests) == 1
    assert json.loads(receiver.requests[0].body)["event_id"] == 501


def test_enabling_by_put_announces_an_active_self_alert(
    client: TestClient, receiver: Receiver
) -> None:
    """Pins the config apply step (`_apply_webhook`): no event is needed."""
    from flightsite.alerts.self_alerts import ActiveSelfAlert

    app = client.app
    webhook = app.state.webhook  # type: ignore[attr-defined]
    # The monitor has nothing active in a test app; stand in for its `active()`.
    webhook._active = lambda: (
        ActiveSelfAlert(
            condition="decoder_down", since_ms=1_795_000_000_000, detail={"minutes": 5}
        ),
    )
    webhook._grace_ms = 0
    webhook._announce_at_ms = None

    configure(client, f"{receiver.url}/{TOKEN}")

    deadline = time.monotonic() + 5.0
    while not receiver.requests and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(receiver.requests) == 1
    document = json.loads(receiver.requests[0].body)
    assert document["condition"] == "decoder_down"
    assert document["message"].endswith("Currently active")
