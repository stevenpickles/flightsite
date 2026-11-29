"""The optional alert webhook (slice 111, ADR-0019).

One outbound HTTP ``POST`` of a small JSON document per alert to an
owner-configured URL — the one out-of-browser channel SPEC §48/§79 admit since
the owner amendment of 2026-11-28. Off by default.

* :mod:`flightsite.webhook.message` — which activity events become messages,
  and what they say.
* :mod:`flightsite.webhook.policy` — per-condition coalescing and the hourly
  cap that keep a flapping receiver from spamming.
* :mod:`flightsite.webhook.service` — the bounded, non-blocking delivery.
"""

from __future__ import annotations

from flightsite.webhook.message import (
    SCHEMA_VERSION,
    WebhookMessage,
    build_test_message,
    message_for_event,
)
from flightsite.webhook.policy import HOURLY_CAP, KEY_MIN_INTERVAL_MS, DeliveryPolicy
from flightsite.webhook.service import DeliveryResult, WebhookService, build_client

__all__ = [
    "HOURLY_CAP",
    "KEY_MIN_INTERVAL_MS",
    "SCHEMA_VERSION",
    "DeliveryPolicy",
    "DeliveryResult",
    "WebhookMessage",
    "WebhookService",
    "build_client",
    "build_test_message",
    "message_for_event",
]
