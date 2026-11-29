"""How often the webhook may speak: coalescing per condition, a cap on the rest.

The activity feed already makes every event exactly-once — one raise and one
restore per self-alert episode, one event per alert match — and the
self-alert conditions are hysteretic (:mod:`flightsite.alerts.self_alerts`).
What neither guarantees is a *quiet phone*: a decoder that drops for six
minutes every ten produces a raise and a restore every ten minutes, all day,
and a busy sky under ``scope: all`` can match dozens of rules an hour. This
policy is the last line, and it is pure — the clock is an argument — so it is
tested without sleeping.

Two rules
---------

* **Per condition** (messages with a ``coalesce_key``): at most one message
  per key per :data:`KEY_MIN_INTERVAL_MS`. A message that arrives sooner is
  *deferred*, not dropped — a later one for the same key replaces it — and when
  the interval has passed the deferred message is sent **only if it changes
  what the receiver was last told**. A raise-restore-raise flap inside the
  interval therefore costs one message and the final state is always
  delivered: an owner can be told late, but never left believing a decoder is
  back when it is down.
* **Everything else** (aircraft alerts): at most :data:`HOURLY_CAP` in any
  rolling hour; beyond that the message is dropped and counted.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Final

from flightsite.webhook.message import WebhookMessage

#: Minimum spacing of two messages about the same condition. Longer than any
#: one decoder reconnect cycle the self-alert hysteresis lets through, short
#: enough that a real recovery is reported within minutes.
KEY_MIN_INTERVAL_MS: Final = 5 * 60 * 1000

#: Aircraft-alert messages allowed per rolling hour.
HOURLY_CAP: Final = 30

_HOUR_MS: Final = 60 * 60 * 1000


@dataclass(slots=True)
class _KeyState:
    last_sent_ms: int
    last_resolved: bool
    deferred: WebhookMessage | None = None


class DeliveryPolicy:
    """Decides, per message, whether it goes now, later, or not at all.

    Counters (``coalesced``, ``rate_limited``) are cumulative for the process
    and published by diagnostics.
    """

    __slots__ = ("_cap", "_interval_ms", "_keys", "_sent", "coalesced", "rate_limited")

    def __init__(
        self, *, key_interval_ms: int = KEY_MIN_INTERVAL_MS, hourly_cap: int = HOURLY_CAP
    ) -> None:
        if key_interval_ms < 0:
            raise ValueError("key_interval_ms must not be negative")
        if hourly_cap < 1:
            raise ValueError("hourly_cap must be at least one")
        self._interval_ms = key_interval_ms
        self._cap = hourly_cap
        self._keys: dict[str, _KeyState] = {}
        self._sent: deque[int] = deque()
        self.coalesced = 0
        self.rate_limited = 0

    def admit(self, message: WebhookMessage, now_ms: int) -> WebhookMessage | None:
        """The message to send now for ``message``, or ``None`` (deferred/dropped)."""
        key = message.coalesce_key
        if key is None:
            return self._admit_capped(message, now_ms)
        state = self._keys.get(key)
        if state is None:
            self._keys[key] = _KeyState(last_sent_ms=now_ms, last_resolved=message.resolved)
            return message
        if state.deferred is None and now_ms - state.last_sent_ms >= self._interval_ms:
            state.last_sent_ms = now_ms
            state.last_resolved = message.resolved
            return message
        if state.deferred is not None:
            # Superseded before it was ever sent.
            self.coalesced += 1
        state.deferred = message
        return None

    def _admit_capped(self, message: WebhookMessage, now_ms: int) -> WebhookMessage | None:
        horizon = now_ms - _HOUR_MS
        while self._sent and self._sent[0] <= horizon:
            self._sent.popleft()
        if len(self._sent) >= self._cap:
            self.rate_limited += 1
            return None
        self._sent.append(now_ms)
        return message

    def due(self, now_ms: int) -> list[WebhookMessage]:
        """Deferred messages whose interval has passed and that still say something."""
        ready: list[WebhookMessage] = []
        for state in self._keys.values():
            deferred = state.deferred
            if deferred is None or now_ms - state.last_sent_ms < self._interval_ms:
                continue
            state.deferred = None
            if deferred.resolved == state.last_resolved:
                # The receiver already holds this state: a flap that ended
                # where it began says nothing new.
                self.coalesced += 1
                continue
            state.last_sent_ms = now_ms
            state.last_resolved = deferred.resolved
            ready.append(deferred)
        return ready

    def next_due_ms(self) -> int | None:
        """When :meth:`due` next has something to consider, or ``None``."""
        times = [
            state.last_sent_ms + self._interval_ms
            for state in self._keys.values()
            if state.deferred is not None
        ]
        return min(times) if times else None

    @property
    def deferred(self) -> int:
        """Messages currently held back by the per-condition interval."""
        return sum(1 for state in self._keys.values() if state.deferred is not None)


__all__ = ["HOURLY_CAP", "KEY_MIN_INTERVAL_MS", "DeliveryPolicy"]
