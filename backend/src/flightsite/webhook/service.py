"""The webhook delivery service: off the hot path, bounded, and secret-safe.

Where it sits
-------------

It is one more listener on the activity service's publish seam
(:meth:`~flightsite.activity.ActivityService.subscribe`), beside the WebSocket
broadcaster. That seam hands over only events a pass actually *created*, after
its transaction committed — so the webhook inherits the feed's exactly-once
guarantee (one raise and one restore per self-alert episode, one event per
alert match, nothing re-sent after a restart) instead of building its own.

Nothing it does can block anything else
---------------------------------------

* :meth:`WebhookService.on_activity` is synchronous by the seam's contract: it
  reads the settings, builds the messages and ``put_nowait``\\ s them on a
  bounded queue. A full queue drops the message and counts it. It never
  awaits, never does I/O and never raises.
* One task (:meth:`_run`) drains the queue, applies the delivery policy
  (:mod:`flightsite.webhook.policy`) and posts one message at a time, each
  attempt under a hard timeout, with a small number of retries and backoff.
  A receiver that is slow, down or hostile costs that task time and nothing
  else: ingestion, the alert engine and the activity pass never wait on it.

The URL is a secret
-------------------

A webhook URL usually carries its credential (an ntfy topic name is a shared
secret, a Discord or Home Assistant webhook id is a bearer token, Gotify's
``?token=``), and the optional header value is an ``Authorization``. Neither is
ever logged, put in an error string, or published: failures are described by
FlightSite's own words — ``timeout``, ``connection failed``, ``HTTP 503`` —
never by the exception's text, which for :mod:`httpx` often embeds the URL.
Diagnostics reports only whether a URL is configured.

Egress
------

The owner's receiver is normally on their LAN, so private and loopback
addresses are allowed; the scheme is limited to ``http``/``https`` by the
settings model. The client never follows a redirect (a ``3xx`` is a failure,
not a hop to wherever it points), ignores proxy environment variables, and
never reads the response body — only the status line and headers are
consumed before the stream is closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final

import httpx
import structlog

from flightsite import __version__
from flightsite.activity.model import StoredActivityEvent
from flightsite.config.models import Settings, WebhookSettings
from flightsite.db.clock import utc_now_ms
from flightsite.webhook.message import (
    WebhookMessage,
    build_test_message,
    iso_ms,
    message_for_event,
)
from flightsite.webhook.policy import DeliveryPolicy

logger = structlog.get_logger(__name__)

#: Messages waiting for the delivery task. Self-alerts are a handful a day;
#: this only fills while a receiver is unreachable under ``scope: all``.
DEFAULT_QUEUE_SIZE: Final = 64
#: Per-attempt budget, connect included. A webhook receiver answers in
#: milliseconds or not at all.
DEFAULT_TIMEOUT_S: Final = 5.0
CONNECT_TIMEOUT_S: Final = 3.0
#: Attempts per message, and the pauses between them.
DEFAULT_MAX_ATTEMPTS: Final = 3
DEFAULT_BACKOFF_S: Final[tuple[float, ...]] = (2.0, 10.0)

USER_AGENT: Final = f"FlightSite/{__version__} (alert webhook)"

#: Reads the live settings on every use — the read-late pattern, so a
#: Settings save is the whole of applying it.
SettingsProbe = Callable[[], Settings | None]
ClientFactory = Callable[[], httpx.AsyncClient]
Sleeper = Callable[[float], Awaitable[None]]


def build_client() -> httpx.AsyncClient:
    """The delivery client: no redirects, no proxies from the environment."""
    return httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(DEFAULT_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
        headers={"User-Agent": USER_AGENT},
    )


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """One attempt's outcome, in words safe to log and to return."""

    ok: bool
    status_code: int | None = None
    error: str | None = None
    retryable: bool = False
    elapsed_ms: int = 0


def _status_result(status_code: int, elapsed_ms: int) -> DeliveryResult:
    if 200 <= status_code < 300:
        return DeliveryResult(ok=True, status_code=status_code, elapsed_ms=elapsed_ms)
    if 300 <= status_code < 400:
        return DeliveryResult(
            ok=False,
            status_code=status_code,
            error=f"HTTP {status_code} (redirects are not followed)",
            elapsed_ms=elapsed_ms,
        )
    return DeliveryResult(
        ok=False,
        status_code=status_code,
        error=f"HTTP {status_code}",
        retryable=status_code == 429 or status_code >= 500,
        elapsed_ms=elapsed_ms,
    )


def _iso_or_none(epoch_ms: int | None) -> str | None:
    return None if epoch_ms is None else iso_ms(epoch_ms)


def _request_parts(hook: WebhookSettings) -> tuple[str, dict[str, str]] | None:
    if hook.url is None:
        return None
    headers = {"Content-Type": "application/json"}
    if hook.header_name and hook.header_value is not None:
        headers[hook.header_name] = hook.header_value.get_secret_value()
    return hook.url.get_secret_value(), headers


class WebhookService:
    """Delivers alert messages to the owner's webhook. See the module docstring.

    Args:
        settings: reads the live settings (``None`` before any are loaded).
        client_factory: builds the HTTP client; tests pass one bound to a local
            server or a mock transport.
        clock: UTC epoch milliseconds, for timestamps and the policy.
        sleep: awaited between retries; injected so tests do not wait.
        queue_size, max_attempts, backoff_s, timeout_s: the bounds above.
        policy: the coalescing and rate rules; injectable for tests.
    """

    __slots__ = (
        "_backoff_s",
        "_client",
        "_client_factory",
        "_clock",
        "_max_attempts",
        "_overflowing",
        "_policy",
        "_queue",
        "_settings",
        "_sleep",
        "_task",
        "_timeout_s",
        "dropped",
        "failed",
        "last_error",
        "last_failure_ms",
        "last_status",
        "last_success_ms",
        "retries",
        "sent",
    )

    def __init__(
        self,
        *,
        settings: SettingsProbe,
        client_factory: ClientFactory = build_client,
        clock: Callable[[], int] = utc_now_ms,
        sleep: Sleeper = asyncio.sleep,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_s: Sequence[float] = DEFAULT_BACKOFF_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        policy: DeliveryPolicy | None = None,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be at least one")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        self._settings = settings
        self._client_factory = client_factory
        self._clock = clock
        self._sleep = sleep
        self._max_attempts = max_attempts
        self._backoff_s = tuple(backoff_s)
        self._timeout_s = timeout_s
        self._policy = policy if policy is not None else DeliveryPolicy()
        self._queue: asyncio.Queue[WebhookMessage] = asyncio.Queue(maxsize=queue_size)
        self._task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None
        self._overflowing = False
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.retries = 0
        self.last_success_ms: int | None = None
        self.last_failure_ms: int | None = None
        self.last_error: str | None = None
        self.last_status: int | None = None

    # ------------------------------------------------------------ inspection

    @property
    def running(self) -> bool:
        """True while the delivery task is alive."""
        return self._task is not None and not self._task.done()

    @property
    def queued(self) -> int:
        """Messages waiting for the delivery task."""
        return self._queue.qsize()

    @property
    def policy(self) -> DeliveryPolicy:
        """The coalescing and rate rules in force."""
        return self._policy

    def _hook(self) -> WebhookSettings | None:
        settings = self._settings()
        return None if settings is None else settings.webhook

    def snapshot(self) -> dict[str, Any]:
        """The diagnostics block (``docs/API.md`` §3.10). Never the URL or header."""
        hook = self._hook()
        return {
            "enabled": bool(hook is not None and hook.enabled),
            "configured": bool(hook is not None and hook.url is not None),
            "scope": None if hook is None else hook.scope,
            "running": self.running,
            "queued": self.queued,
            "deferred": self._policy.deferred,
            "sent": self.sent,
            "failed": self.failed,
            "retries": self.retries,
            "dropped": self.dropped,
            "rate_limited": self._policy.rate_limited,
            "coalesced": self._policy.coalesced,
            "last_success_at": None
            if self.last_success_ms is None
            else iso_ms(self.last_success_ms),
            "last_failure_at": None
            if self.last_failure_ms is None
            else iso_ms(self.last_failure_ms),
            "last_status": self.last_status,
            "last_error": self.last_error,
        }

    # --------------------------------------------------------------- the seam

    def on_activity(self, events: Sequence[StoredActivityEvent]) -> None:
        """The activity listener: build and enqueue, never block, never raise."""
        try:
            settings = self._settings()
            if settings is None:
                return
            hook = settings.webhook
            if not hook.enabled or hook.url is None:
                return
            link_base = None if hook.link_base_url is None else str(hook.link_base_url)
            for event in events:
                message = message_for_event(
                    event,
                    scope=hook.scope,
                    min_severity=hook.min_severity,
                    feeder_alerts=settings.self_alerts.feeder_offline_enabled,
                    link_base=link_base,
                    units=settings.units,
                )
                if message is not None:
                    self._enqueue(message)
        except Exception as exc:  # pragma: no cover - defensive: the seam must not fail
            logger.warning("webhook_enqueue_failed", error_type=type(exc).__name__)

    def _enqueue(self, message: WebhookMessage) -> None:
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            self.dropped += 1
            if not self._overflowing:
                # Once per overflow episode, not once per dropped message.
                self._overflowing = True
                logger.warning("webhook_queue_full", queue_size=self._queue.maxsize)
            return
        self._overflowing = False

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Start the delivery task. Idempotent."""
        if self.running:
            return
        self._task = asyncio.create_task(self._run(), name="flightsite-webhook")

    async def stop(self) -> None:
        """Stop the delivery task and close the client. Idempotent.

        Whatever is still queued is abandoned: a shutdown must not wait on a
        receiver that is not answering, and the next process will not resend
        it (the activity seam is exactly-once).
        """
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _run(self) -> None:
        while True:
            message = await self._next()
            try:
                if message is not None:
                    admitted = self._policy.admit(message, self._clock())
                    if admitted is not None:
                        await self._deliver(admitted)
                for deferred in self._policy.due(self._clock()):
                    await self._deliver(deferred)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive: keep the task alive
                logger.warning("webhook_delivery_error", error_type=type(exc).__name__)

    async def _next(self) -> WebhookMessage | None:
        """The next queued message, or ``None`` when a deferred one falls due."""
        due = self._policy.next_due_ms()
        if due is None:
            return await self._queue.get()
        timeout = max(0.0, (due - self._clock()) / 1000.0)
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    # -------------------------------------------------------------- delivery

    async def _deliver(self, message: WebhookMessage) -> None:
        """Post one message with retries. Settings are re-read at send time."""
        hook = self._hook()
        if hook is None or not hook.enabled:
            return
        parts = _request_parts(hook)
        if parts is None:
            return
        url, headers = parts
        body = json.dumps(message.document(), ensure_ascii=False).encode("utf-8")
        result = DeliveryResult(ok=False, error="not attempted")
        for attempt in range(self._max_attempts):
            if attempt:
                self.retries += 1
                if self._backoff_s:
                    await self._sleep(self._backoff_s[min(attempt - 1, len(self._backoff_s) - 1)])
            result = await self._post(url, headers, body)
            if result.ok or not result.retryable:
                break
        self.last_status = result.status_code
        if result.ok:
            self.sent += 1
            self.last_success_ms = self._clock()
            logger.info(
                "webhook_delivered",
                type=message.type,
                status=result.status_code,
                elapsed_ms=result.elapsed_ms,
            )
            return
        self.failed += 1
        self.last_failure_ms = self._clock()
        self.last_error = result.error
        logger.warning(
            "webhook_delivery_failed",
            type=message.type,
            error=result.error,
            status=result.status_code,
        )

    async def _post(self, url: str, headers: dict[str, str], body: bytes) -> DeliveryResult:
        """One attempt. Never raises; never puts exception text in the result."""
        if self._client is None:
            self._client = self._client_factory()
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            async with asyncio.timeout(self._timeout_s * 2):
                # `stream` so the body is never read: the status line is the
                # whole answer, and closing the stream discards the rest.
                async with self._client.stream(
                    "POST", url, content=body, headers=headers
                ) as response:
                    status_code = response.status_code
        except (TimeoutError, httpx.TimeoutException):
            return DeliveryResult(ok=False, error="timeout", retryable=True, elapsed_ms=elapsed())
        except httpx.ConnectError:
            return DeliveryResult(
                ok=False, error="connection failed", retryable=True, elapsed_ms=elapsed()
            )
        except httpx.TransportError as exc:
            return DeliveryResult(
                ok=False,
                error=f"transport error ({type(exc).__name__})",
                retryable=True,
                elapsed_ms=elapsed(),
            )
        except httpx.HTTPError as exc:
            # InvalidURL and friends: a configuration problem, not a blip.
            return DeliveryResult(
                ok=False, error=f"request failed ({type(exc).__name__})", elapsed_ms=elapsed()
            )
        return _status_result(status_code, elapsed())

    async def send_test(self) -> DeliveryResult:
        """Post the test document once, now, to the *saved* configuration.

        Bypasses the queue and the policy and makes a single attempt, so the
        Settings page gets an answer in seconds. Works whether or not the
        webhook is enabled — testing before switching it on is the point — and
        does not move the delivery counters.
        """
        hook = self._hook()
        parts = None if hook is None else _request_parts(hook)
        if hook is None or parts is None:
            return DeliveryResult(ok=False, error="no webhook URL is configured")
        url, headers = parts
        link_base = None if hook.link_base_url is None else str(hook.link_base_url)
        message = build_test_message(now_ms=self._clock(), link_base=link_base)
        body = json.dumps(message.document(), ensure_ascii=False).encode("utf-8")
        result = await self._post(url, headers, body)
        logger.info("webhook_test", ok=result.ok, status=result.status_code, error=result.error)
        return result


__all__ = [
    "DEFAULT_BACKOFF_S",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_QUEUE_SIZE",
    "DEFAULT_TIMEOUT_S",
    "DeliveryResult",
    "WebhookService",
    "build_client",
]
