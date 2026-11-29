"""The webhook delivery service: off the hot path, bounded, and secret-safe.

Where it sits
-------------

It is one more listener on the activity service's publish seam
(:meth:`~flightsite.activity.ActivityService.subscribe`), beside the WebSocket
broadcaster. That seam hands over only events a pass actually *created*, after
its transaction committed, so each alert event reaches this service once.

What it guarantees
------------------

* **Self-alerts** (a ``coalesce_key``) are kept in one slot per condition and
  retried — an interval apart, three attempts at a time — **until delivered**
  while the process runs (:mod:`flightsite.webhook.policy`). The receiver is
  never left holding a state that a later, undelivered message contradicts.
  Across a restart: ``stop()`` makes one short, bounded attempt to deliver
  what is still pending, and a grace (90 s) after ``start()`` — or after the
  receiver changes — every self-alert that is still active is re-announced
  (suffixed "Still active after a FlightSite restart"), so a receiver that
  missed the raise hears it — and one that did not hears it twice. A restore
  that was pending at a shutdown whose final attempt failed is lost; the next
  process has nothing active to announce.
* **Aircraft alerts** are best-effort: at most one delivery attempt sequence
  (three attempts), dropped and counted when the queue is full or the hourly
  cap is reached (``critical`` is never capped).

Nothing it does can block anything else
---------------------------------------

* :meth:`WebhookService.on_activity` is synchronous by the seam's contract: it
  reads the settings and builds the messages. Self-alerts go into their
  per-condition slot (they can never be shed by a full queue); aircraft
  alerts are ``put_nowait`` on a bounded queue that drops and counts. It never
  awaits, never does I/O and never raises.
* One task (:meth:`_run`) delivers one message at a time, each attempt under a
  hard timeout, with a small number of retries and backoff. A receiver that is
  slow, down or hostile costs that task time and nothing else: ingestion, the
  alert engine and the activity pass never wait on it.

The URL is a secret
-------------------

A webhook URL usually carries its credential (an ntfy topic name is a shared
secret, a Discord or Home Assistant webhook id is a bearer token, Gotify's
``?token=``), and the optional header value is an ``Authorization``. Neither is
ever logged, put in an error string, or published: failures are described by
FlightSite's own words — ``timeout``, ``connection failed``, ``HTTP 503`` —
or an exception's *type name*, never by its text, which for :mod:`httpx`
often embeds the URL. Diagnostics reports only whether a URL is configured.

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
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

import httpx
import structlog

from flightsite import __version__
from flightsite.activity.model import StoredActivityEvent
from flightsite.config.models import Settings, WebhookSettings
from flightsite.db.clock import utc_now_ms
from flightsite.webhook.message import (
    CURRENTLY_ACTIVE_SUFFIX,
    STILL_ACTIVE_SUFFIX,
    WebhookMessage,
    build_test_message,
    iso_ms,
    message_for_active,
    message_for_event,
)
from flightsite.webhook.policy import DeliveryPolicy

logger = structlog.get_logger(__name__)

#: Aircraft-alert messages waiting for the delivery task. Self-alerts do not
#: use the queue (one slot per condition), so this only fills while a receiver
#: is unreachable under ``scope: all``.
DEFAULT_QUEUE_SIZE: Final = 64
#: Per-attempt budget, connect included. A webhook receiver answers in
#: milliseconds or not at all.
DEFAULT_TIMEOUT_S: Final = 5.0
CONNECT_TIMEOUT_S: Final = 3.0
#: Attempts per message, and the pauses between them.
DEFAULT_MAX_ATTEMPTS: Final = 3
DEFAULT_BACKOFF_S: Final[tuple[float, ...]] = (2.0, 10.0)
#: Total budget for the last attempt at shutdown.
DEFAULT_SHUTDOWN_BUDGET_S: Final = 2.5
#: How long after start (or after the receiver changes) still-active
#: self-alerts are re-announced. Long enough that a condition which clears
#: right after a restart sends nothing, and that a crash loop faster than this
#: never re-announces at all.
DEFAULT_ANNOUNCE_GRACE_S: Final = 90.0
#: Minimum spacing of two **Send test** requests.
TEST_COOLDOWN_S: Final = 2.0

USER_AGENT: Final = f"FlightSite/{__version__} (alert webhook)"

#: Reads the live settings on every use — the read-late pattern, so a
#: Settings save is the whole of applying it.
SettingsProbe = Callable[[], Settings | None]
ClientFactory = Callable[[], httpx.AsyncClient]
Sleeper = Callable[[float], Awaitable[None]]


class ActiveAlertLike(Protocol):
    """The fields of :class:`~flightsite.alerts.self_alerts.ActiveSelfAlert` read here."""

    @property
    def condition(self) -> str: ...
    @property
    def since_ms(self) -> int: ...
    @property
    def subject(self) -> str | None: ...
    @property
    def label(self) -> str | None: ...
    @property
    def detail(self) -> Mapping[str, Any]: ...


#: The self-alerts active now (the monitor's ``active()``), for ``start()``.
ActiveProbe = Callable[[], Sequence[ActiveAlertLike]]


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


def _request_parts(hook: WebhookSettings | None) -> tuple[str, dict[str, str]] | None:
    if hook is None or hook.url is None:
        return None
    headers = {"Content-Type": "application/json"}
    if hook.header_name and hook.header_value is not None:
        headers[hook.header_name] = hook.header_value.get_secret_value()
    return hook.url.get_secret_value(), headers


def _encode(message: WebhookMessage) -> bytes:
    return json.dumps(message.document(), ensure_ascii=False).encode("utf-8")


class WebhookService:
    """Delivers alert messages to the owner's webhook. See the module docstring.

    Args:
        settings: reads the live settings (``None`` before any are loaded).
        active: reads the self-alerts active now, for the start-up
            announcement; ``None`` announces nothing.
        client_factory: builds the HTTP client; tests pass one bound to a local
            server or a mock transport.
        clock: UTC epoch milliseconds, for timestamps and the policy.
        sleep: awaited between retries; injected so tests do not wait.
        queue_size, max_attempts, backoff_s, timeout_s, shutdown_budget_s,
        announce_grace_s, test_cooldown_s: the bounds above.
        policy: the coalescing and rate rules; injectable for tests.
    """

    __slots__ = (
        "_active",
        "_announce_at_ms",
        "_announce_suffix",
        "_backoff_s",
        "_client",
        "_client_factory",
        "_clock",
        "_grace_ms",
        "_last_test",
        "_max_attempts",
        "_overflowing",
        "_policy",
        "_queue",
        "_receiver",
        "_settings",
        "_shutdown_budget_s",
        "_sleep",
        "_started_ms",
        "_task",
        "_test_cooldown_s",
        "_test_lock",
        "_timeout_s",
        "_wake",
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
        active: ActiveProbe | None = None,
        client_factory: ClientFactory = build_client,
        clock: Callable[[], int] = utc_now_ms,
        sleep: Sleeper = asyncio.sleep,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_s: Sequence[float] = DEFAULT_BACKOFF_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        shutdown_budget_s: float = DEFAULT_SHUTDOWN_BUDGET_S,
        announce_grace_s: float = DEFAULT_ANNOUNCE_GRACE_S,
        test_cooldown_s: float = TEST_COOLDOWN_S,
        policy: DeliveryPolicy | None = None,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be at least one")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        self._settings = settings
        self._active = active
        self._client_factory = client_factory
        self._clock = clock
        self._sleep = sleep
        self._max_attempts = max_attempts
        self._backoff_s = tuple(backoff_s)
        self._timeout_s = timeout_s
        self._shutdown_budget_s = shutdown_budget_s
        self._grace_ms = int(announce_grace_s * 1000)
        self._started_ms: int | None = None
        self._announce_at_ms: int | None = None
        self._announce_suffix = STILL_ACTIVE_SUFFIX
        self._receiver: str | None = None
        self._test_cooldown_s = test_cooldown_s
        self._policy = policy if policy is not None else DeliveryPolicy()
        self._queue: asyncio.Queue[WebhookMessage] = asyncio.Queue(maxsize=queue_size)
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None
        self._test_lock = asyncio.Lock()
        self._last_test: float | None = None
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
        """Aircraft-alert messages waiting for the delivery task."""
        return self._queue.qsize()

    @property
    def policy(self) -> DeliveryPolicy:
        """The coalescing and rate rules in force."""
        return self._policy

    def _hook(self) -> WebhookSettings | None:
        settings = self._settings()
        return None if settings is None else settings.webhook

    def snapshot(self) -> dict[str, Any]:
        """The diagnostics block (``docs/API.md`` §3.11). Never the URL or header."""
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
            "last_success_at": _iso_or_none(self.last_success_ms),
            "last_failure_at": _iso_or_none(self.last_failure_ms),
            "last_status": self.last_status,
            "last_error": self.last_error,
        }

    # --------------------------------------------------------------- the seam

    def on_activity(self, events: Sequence[StoredActivityEvent]) -> None:
        """The activity listener: build and hand over, never block, never raise."""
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
                    self._hand_over(message)
        except Exception as exc:  # pragma: no cover - defensive: the seam must not fail
            logger.warning("webhook_enqueue_failed", error_type=type(exc).__name__)

    def _hand_over(self, message: WebhookMessage) -> None:
        if message.coalesce_key is not None:
            # One slot per condition: never shed by a full queue.
            self._policy.offer(message)
            self._wake.set()
            return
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
        self._wake.set()

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Start the delivery task, with a still-active announcement due. Idempotent.

        The announcement is *deferred* by the grace (``announce_grace_s``): a
        condition that clears within it sends nothing beyond its own restore,
        and the condition's interval is not stamped, so a quick recovery is
        not held back. A process restarting faster than the grace never
        re-announces.
        """
        if self.running:
            return
        now_ms = self._clock()
        self._started_ms = now_ms
        self._receiver = self._receiver_id()
        if self._active is not None:
            self._announce_at_ms = now_ms + self._grace_ms
            self._announce_suffix = STILL_ACTIVE_SUFFIX
        self._task = asyncio.create_task(self._run(), name="flightsite-webhook")

    def _receiver_id(self) -> str | None:
        """Identifies the receiver in use: ``None`` while off, else a URL digest."""
        hook = self._hook()
        if hook is None or not hook.enabled or hook.url is None:
            return None
        return hashlib.sha256(hook.url.get_secret_value().encode("utf-8")).hexdigest()

    def apply_settings(self) -> None:
        """A configuration save happened: react if the receiver changed.

        Called from ``PUT /api/internal/config``'s apply step. Turning the
        webhook on, or pointing it at another URL, is a *new* receiver: what
        the old one was told says nothing about it, so the policy forgets it,
        and the self-alerts active now are announced — once the start grace
        has passed, or immediately if it already has.
        """
        self._check_receiver()
        self._wake.set()

    def _check_receiver(self) -> None:
        receiver = self._receiver_id()
        if receiver == self._receiver:
            return
        self._receiver = receiver
        if receiver is None:
            return
        self._policy.forget_receiver()
        if self._active is not None and self._started_ms is not None:
            self._announce_at_ms = max(self._clock(), self._started_ms + self._grace_ms)
            # A new receiver cares what is active, not that FlightSite restarted.
            self._announce_suffix = CURRENTLY_ACTIVE_SUFFIX

    def _announce_active(self) -> None:
        """Re-announce what is active now: the monitor resumed it silently.

        A process that stopped between an episode's raise and its delivery —
        or whose receiver was down then — would otherwise leave the receiver
        never knowing. The cost is a duplicate after a restart when the raise
        *was* delivered; that is the documented trade.
        """
        if self._active is None:
            return
        try:
            settings = self._settings()
            if settings is None or not settings.webhook.enabled or settings.webhook.url is None:
                return
            hook = settings.webhook
            link_base = None if hook.link_base_url is None else str(hook.link_base_url)
            now_ms = self._clock()
            for alert in self._active():
                self._hand_over(
                    message_for_active(
                        condition=alert.condition,
                        since_ms=alert.since_ms,
                        now_ms=now_ms,
                        detail=alert.detail,
                        subject=alert.subject,
                        label=alert.label,
                        link_base=link_base,
                        suffix=self._announce_suffix,
                    )
                )
        except Exception as exc:  # pragma: no cover - defensive: start must not fail
            logger.warning("webhook_announce_failed", error_type=type(exc).__name__)

    async def stop(self) -> None:
        """Stop the task, make one short last attempt, close the client. Idempotent.

        The last attempt covers pending **self-alerts** only — one attempt
        each, all within ``shutdown_budget_s`` — because those are the
        messages the receiver's picture depends on. Queued aircraft alerts are
        abandoned: a shutdown must not wait on a receiver that is not
        answering.
        """
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await self._final_attempt()
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _final_attempt(self) -> None:
        """One attempt per pending self-alert, one at a time, within the budget."""
        tried: set[str] = set()
        try:
            async with asyncio.timeout(self._shutdown_budget_s):
                while message := self._policy.next_due(
                    self._clock(), ignore_interval=True, exclude=tried
                ):
                    if message.coalesce_key is not None:
                        tried.add(message.coalesce_key)
                    await self._deliver(message, attempts=1)
        except TimeoutError:
            logger.warning("webhook_shutdown_budget_exhausted")

    async def _run(self) -> None:
        while True:
            await self._wait()
            try:
                await self._pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive: keep the task alive
                # `_deliver` has already handed its message back.
                logger.warning("webhook_delivery_error", error_type=type(exc).__name__)

    async def _pass(self) -> None:
        self._check_receiver()
        if self._announce_at_ms is not None and self._clock() >= self._announce_at_ms:
            self._announce_at_ms = None
            self._announce_active()
        # One keyed message at a time: each `next_due` sees every newer
        # message that arrived while the previous one was being posted.
        while (message := self._policy.next_due(self._clock())) is not None:
            await self._deliver(message)
        if not self._queue.empty():
            candidate = self._queue.get_nowait()
            admitted = self._policy.admit(candidate, self._clock())
            if admitted is not None:
                await self._deliver(admitted)

    async def _wait(self) -> None:
        """Until a message is waiting, a slot falls due, or the announcement does."""
        if not self._queue.empty():
            return
        now_ms = self._clock()
        deadlines = [
            t for t in (self._policy.next_due_ms(now_ms), self._announce_at_ms) if t is not None
        ]
        due = min(deadlines) if deadlines else None
        if due is not None and due <= now_ms:
            return
        timeout = None if due is None else (due - now_ms) / 1000.0
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=timeout)
        self._wake.clear()

    # -------------------------------------------------------------- delivery

    async def _deliver(self, message: WebhookMessage, *, attempts: int | None = None) -> None:
        """Post one message with retries, reporting the outcome to the policy.

        The configuration is re-read before **every** attempt, so a retry
        follows a new URL or header, and stops if the webhook was disabled
        or its URL removed in the meantime.
        """
        try:
            result = await self._attempt(message, attempts)
        except BaseException:
            # Stopped (or broken) mid-delivery: back into its slot, so stop()'s
            # last attempt or the next pass still has it.
            self._policy.delivered(message, ok=False)
            raise
        if result is None:
            # Switched off mid-flight: not a failure, and nothing to retry.
            self._policy.discard(message)
            return
        self._policy.delivered(message, ok=result.ok)
        self._record(message, result)

    async def _attempt(
        self, message: WebhookMessage, attempts: int | None
    ) -> DeliveryResult | None:
        """The attempts for one message; ``None`` if the webhook was switched off."""
        body = _encode(message)
        limit = self._max_attempts if attempts is None else attempts
        result: DeliveryResult | None = None
        for attempt in range(limit):
            if attempt:
                self.retries += 1
                if self._backoff_s:
                    await self._sleep(self._backoff_s[min(attempt - 1, len(self._backoff_s) - 1)])
            hook = self._hook()
            parts = _request_parts(hook) if hook is not None and hook.enabled else None
            if parts is None:
                return None
            url, headers = parts
            if self._client is None:
                self._client = self._client_factory()
            result = await self._post(self._client, url, headers, body)
            if result.ok or not result.retryable:
                break
        assert result is not None
        return result

    def _record(self, message: WebhookMessage, result: DeliveryResult) -> None:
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
            will_retry=message.coalesce_key is not None,
        )

    async def _post(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str], body: bytes
    ) -> DeliveryResult:
        """One attempt. Never raises; never puts exception text in the result."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            async with asyncio.timeout(self._timeout_s * 2):
                # `stream` so the body is never read: the status line is the
                # whole answer, and closing the stream discards the rest.
                async with client.stream("POST", url, content=body, headers=headers) as response:
                    status_code = response.status_code
        except asyncio.CancelledError:
            raise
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
        except Exception as exc:
            # InvalidURL, an IDNA error, a header that will not encode: a
            # configuration problem, not a blip — and its text may hold the
            # URL, so only the type name leaves this function.
            return DeliveryResult(
                ok=False, error=f"request failed ({type(exc).__name__})", elapsed_ms=elapsed()
            )
        return _status_result(status_code, elapsed())

    async def send_test(self) -> DeliveryResult:
        """Post the test document once, now, to the *saved* configuration.

        Bypasses the queue and the policy and makes a single attempt, so the
        Settings page gets an answer in seconds. Works whether or not the
        webhook is enabled — testing before switching it on is the point — and
        does not move the delivery counters. One at a time, at most one per
        ``test_cooldown_s``, on a client of its own that is closed afterwards
        (so a test after :meth:`stop` leaks nothing).
        """
        if self._test_lock.locked():
            return DeliveryResult(ok=False, error="a test is already in progress")
        async with self._test_lock:
            now = time.monotonic()
            if self._last_test is not None and now - self._last_test < self._test_cooldown_s:
                return DeliveryResult(ok=False, error="wait a moment before testing again")
            hook = self._hook()
            parts = _request_parts(hook)
            if hook is None or parts is None:
                return DeliveryResult(ok=False, error="no webhook URL is configured")
            self._last_test = now
            url, headers = parts
            link_base = None if hook.link_base_url is None else str(hook.link_base_url)
            body = _encode(build_test_message(now_ms=self._clock(), link_base=link_base))
            client = self._client_factory()
            try:
                result = await self._post(client, url, headers, body)
            finally:
                with contextlib.suppress(Exception):
                    await client.aclose()
        logger.info("webhook_test", ok=result.ok, status=result.status_code, error=result.error)
        return result


__all__ = [
    "DEFAULT_BACKOFF_S",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_QUEUE_SIZE",
    "DEFAULT_TIMEOUT_S",
    "ActiveAlertLike",
    "DeliveryResult",
    "WebhookService",
    "build_client",
]
