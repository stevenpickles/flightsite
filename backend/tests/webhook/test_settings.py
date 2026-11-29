"""``WebhookSettings`` validation, and that a rejected secret is never echoed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from flightsite.config import ConfigStore, Settings, WebhookSettings
from flightsite.webhook import WebhookService

pytestmark = pytest.mark.usefixtures("isolated_data_dir")

SENTINEL = "SENTINELTOKEN9f3a"


@pytest.mark.parametrize(
    "url",
    [
        f"htps://discord.com/api/webhooks/1/{SENTINEL}",
        f"http://é..com/{SENTINEL}",
        f"http://exa mple.com/{SENTINEL}",
    ],
)
def test_a_rejected_url_never_appears_in_the_error(url: str) -> None:
    with pytest.raises(ValidationError) as caught:
        Settings.model_validate({"webhook": {"url": url}})
    assert SENTINEL not in str(caught.value)
    assert "webhook.url" in str(caught.value)


def test_a_typo_in_secrets_yaml_does_not_print_the_url_at_startup(
    isolated_data_dir: Path,
) -> None:
    (isolated_data_dir / "secrets.yaml").write_text(
        f"webhook:\n  url: htps://discord.com/api/webhooks/1/{SENTINEL}\n", encoding="utf-8"
    )
    with pytest.raises(ValidationError) as caught:
        ConfigStore(isolated_data_dir).load()
    assert SENTINEL not in str(caught.value)


def test_a_rejected_stats_url_is_not_printed_either(isolated_data_dir: Path) -> None:
    (isolated_data_dir / "secrets.yaml").write_text(
        f"feeders:\n  stats_urls:\n    fr24: ftp://x/{SENTINEL}\n", encoding="utf-8"
    )
    with pytest.raises(ValidationError) as caught:
        ConfigStore(isolated_data_dir).load()
    assert SENTINEL not in str(caught.value)


@pytest.mark.parametrize("value", ["Bearer t\u00f6k\u00e9n", "Bearer a\u0085b", "a\tb"])
def test_a_header_value_must_be_printable_ascii(value: str) -> None:
    with pytest.raises(ValidationError) as caught:
        Settings.model_validate(
            {"webhook": {"header_name": "Authorization", "header_value": value}}
        )
    assert "printable ASCII" in str(caught.value)
    assert value not in str(caught.value)


def test_a_valid_section_round_trips() -> None:
    settings = Settings.model_validate(
        {
            "webhook": {
                "enabled": True,
                "url": "http://192.168.1.20:8123/api/webhook/abc",
                "header_name": "X-Gotify-Key",
                "header_value": "abc123",
            }
        }
    )
    assert settings.webhook.url is not None


class TestSendTestGuards:
    def service(self, opened: list[httpx.AsyncClient], **options: object) -> WebhookService:
        async def slow_ok(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.05)
            return httpx.Response(204)

        def factory() -> httpx.AsyncClient:
            client = httpx.AsyncClient(transport=httpx.MockTransport(slow_ok))
            opened.append(client)
            return client

        settings = Settings.model_validate({"webhook": {"url": "http://127.0.0.1:9/hook"}})
        return WebhookService(
            settings=lambda: settings,
            client_factory=factory,
            **options,  # type: ignore[arg-type]
        )

    async def test_a_test_after_stop_leaks_no_client(self) -> None:
        opened: list[httpx.AsyncClient] = []
        service = self.service(opened)
        await service.start()
        await service.stop()
        result = await service.send_test()
        assert result.ok is True
        assert opened and all(client.is_closed for client in opened)

    async def test_tests_are_single_flight_and_cooled_down(self) -> None:
        opened: list[httpx.AsyncClient] = []
        service = self.service(opened, test_cooldown_s=60.0)
        first, second = await asyncio.gather(service.send_test(), service.send_test())
        assert first.ok is True
        assert second.error == "a test is already in progress"
        third = await service.send_test()
        assert third.error == "wait a moment before testing again"
        assert len(opened) == 1


def test_the_section_model_itself_never_echoes_a_rejected_secret() -> None:
    """Pins ``hide_input_in_errors`` on ``_ConfigModel``, not only on ``Settings``:
    a section validated on its own (``validate_assignment``, a test, a tool)
    must not print the value either."""
    with pytest.raises(ValidationError) as caught:
        WebhookSettings.model_validate({"url": f"htps://discord.com/api/webhooks/1/{SENTINEL}"})
    assert SENTINEL not in str(caught.value)
    hook = WebhookSettings()
    with pytest.raises(ValidationError) as assigned:
        hook.header_value = f"t\u00f6k{SENTINEL}"  # type: ignore[assignment]
    assert SENTINEL not in str(assigned.value)
