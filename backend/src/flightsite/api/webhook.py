"""Internal alert-webhook actions: ``/api/internal/webhook`` (slice 111).

A router module of its own, mounted from :mod:`flightsite.api.internal` with a
single ``include_router`` line, for the reason :mod:`flightsite.api.alert_rules`
states. It inherits ``include_in_schema=False`` from the app-level mount
(ADR-0007), so it never reaches the published OpenAPI document.

Configuration itself goes through ``PUT /api/internal/config`` like every other
section — the URL and header value are secrets there, masked on the way out.
This module adds only the one action the Settings page needs beside it:
**Send test**, which posts the test document once to the *saved* configuration
and answers with what happened, in words that never contain the URL.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from flightsite.webhook import WebhookService

router = APIRouter()


@router.post("/webhook/test")
async def send_webhook_test(request: Request) -> dict[str, Any]:
    """Post the test message once and report the outcome.

    ``200`` whatever the receiver said — the outcome *is* the answer: ``ok``,
    the receiver's HTTP status when it answered, a short ``error`` when it did
    not (``timeout``, ``connection failed``, ``HTTP 404``, or ``no webhook URL
    is configured``), and the elapsed time. ``503`` only when the app has no
    webhook service at all.
    """
    service: WebhookService | None = getattr(request.app.state, "webhook", None)
    if service is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="webhook unavailable")
    result = await service.send_test()
    return {
        "ok": result.ok,
        "status_code": result.status_code,
        "error": result.error,
        "elapsed_ms": result.elapsed_ms,
    }


__all__ = ["router"]
