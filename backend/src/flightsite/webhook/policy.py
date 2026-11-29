"""How often the webhook may speak, and what it owes the receiver.

The activity feed already makes every event exactly-once — one raise and one
restore per self-alert episode, one event per alert match — and the
self-alert conditions are hysteretic (:mod:`flightsite.alerts.self_alerts`).
What neither guarantees is a *quiet phone*: a decoder that drops for six
minutes every ten produces a raise and a restore every ten minutes, all day,
and a busy sky under ``scope: all`` can match dozens of rules an hour. This
policy is the last line, and it is pure — the clock is an argument — so it is
tested without sleeping.

Self-alerts: one slot per condition, retried until delivered
------------------------------------------------------------

Every message with a ``coalesce_key`` (a self-alert condition, or one feeder's
outage) lives in that key's **single pending slot** until it is delivered. A
newer message for the same key replaces the pending one. The slot is offered
for delivery at most once per :data:`KEY_MIN_INTERVAL_MS` (measured from the
previous *attempt*), and when it is offered it is sent **only if it differs
from what the receiver was last successfully told** — so a
raise-restore-raise flap inside the interval costs one message.

"What the receiver was told" is recorded **only on a successful delivery**.
A message whose attempts all fail goes back into its slot (unless a newer one
is already waiting) and is offered again an interval later — indefinitely, but
never more than one message per condition. An owner can therefore be told late,
but is never left believing a decoder is back when it is down because the
message that said otherwise was lost.

Aircraft alerts: a rolling cap
------------------------------

Messages without a key are capped at :data:`HOURLY_CAP` per rolling hour and
dropped (counted) beyond it — except ``critical`` ones (an emergency squawk),
which are never rate-limited and do not use up the cap.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection
from dataclasses import dataclass
from typing import Final

from flightsite.webhook.message import WebhookMessage

#: Minimum spacing of two attempts about the same condition. Longer than any
#: one decoder reconnect cycle the self-alert hysteresis lets through, short
#: enough that a real recovery is reported within minutes.
KEY_MIN_INTERVAL_MS: Final = 5 * 60 * 1000

#: Non-critical aircraft-alert messages allowed per rolling hour.
HOURLY_CAP: Final = 30

_HOUR_MS: Final = 60 * 60 * 1000


@dataclass(slots=True)
class _KeyState:
    #: What the receiver was last *successfully* told: ``resolved`` of the last
    #: delivered message, or ``None`` before anything was delivered.
    told_resolved: bool | None = None
    #: When the last attempt for this key began, or ``None``.
    last_attempt_ms: int | None = None
    pending: WebhookMessage | None = None
    in_flight: bool = False
    #: The receiver generation the in-flight message was taken under.
    in_flight_generation: int = 0


class DeliveryPolicy:
    """Decides, per message, whether it goes now, later, or not at all.

    The caller's contract: every keyed message returned by :meth:`next_due`
    is reported back once through :meth:`delivered` (or :meth:`discard`)
    before the next one is taken — one message in flight at a time, so a
    newer message for any other condition still replaces its pending one
    while the first is being posted, and a stop or an error mid-delivery can
    only ever strand the one message it was posting (which the caller hands
    back). Counters (``coalesced``,
    ``rate_limited``) are cumulative for the process.
    """

    __slots__ = (
        "_cap",
        "_generation",
        "_interval_ms",
        "_keys",
        "_sent",
        "coalesced",
        "rate_limited",
    )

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
        #: Bumped by :meth:`forget_receiver`; a delivery taken under an older
        #: generation went to the *previous* receiver and teaches nothing.
        self._generation = 0
        self.coalesced = 0
        self.rate_limited = 0

    # ---------------------------------------------------------------- keyed

    def offer(self, message: WebhookMessage) -> None:
        """Put a keyed message in its condition's slot, replacing a pending one."""
        key = message.coalesce_key
        if key is None:
            raise ValueError("offer() takes keyed messages; use admit() for the rest")
        state = self._keys.setdefault(key, _KeyState())
        if state.pending is not None:
            # Superseded before it was ever delivered.
            self.coalesced += 1
        state.pending = message

    def _take(
        self, state: _KeyState, now_ms: int, *, ignore_interval: bool
    ) -> WebhookMessage | None:
        message = state.pending
        if message is None or state.in_flight:
            return None
        if (
            not ignore_interval
            and state.last_attempt_ms is not None
            and now_ms - state.last_attempt_ms < self._interval_ms
        ):
            return None
        state.pending = None
        if message.resolved == state.told_resolved:
            # The receiver already holds this state: a flap that ended where
            # it began says nothing new.
            self.coalesced += 1
            return None
        state.in_flight = True
        state.in_flight_generation = self._generation
        state.last_attempt_ms = now_ms
        return message

    def next_due(
        self,
        now_ms: int,
        *,
        ignore_interval: bool = False,
        exclude: Collection[str] = (),
    ) -> WebhookMessage | None:
        """The one keyed message to attempt now, or ``None``.

        Interval passed (unless ``ignore_interval``, for the shutdown's last
        attempt, where waiting is not an option — which then passes the keys
        it already tried as ``exclude``, so a failure is not retried in a
        loop), and still news. Taking one at a time is the point: see the
        class docstring.
        """
        for key, state in self._keys.items():
            if key in exclude:
                continue
            message = self._take(state, now_ms, ignore_interval=ignore_interval)
            if message is not None:
                return message
        return None

    def forget_receiver(self) -> None:
        """The receiver changed (a new URL, or the webhook re-enabled).

        What the *old* receiver was told says nothing about the new one, so
        every condition's "told" state and attempt time are cleared: the next
        message for a condition is news, and goes without waiting out an
        interval measured against someone else. A message in flight to the
        old receiver when this happens cannot write its success back.
        """
        self._generation += 1
        for state in self._keys.values():
            state.told_resolved = None
            state.last_attempt_ms = None

    def delivered(self, message: WebhookMessage, *, ok: bool) -> None:
        """Record the outcome of a message this policy handed out.

        On success the receiver now holds ``message``'s state. On failure the
        message goes back into its slot — unless a newer one arrived while it
        was in flight — to be offered again an interval after this attempt.
        """
        key = message.coalesce_key
        if key is None:
            return
        state = self._keys.setdefault(key, _KeyState())
        stale = state.in_flight and state.in_flight_generation != self._generation
        state.in_flight = False
        if ok:
            # A success against the receiver that was replaced mid-flight says
            # nothing about the new one (worst case: one duplicate to it).
            if not stale:
                state.told_resolved = message.resolved
        elif state.pending is None:
            state.pending = message

    def discard(self, message: WebhookMessage) -> None:
        """Forget a handed-out message that was not attempted (webhook disabled)."""
        key = message.coalesce_key
        if key is not None and key in self._keys:
            self._keys[key].in_flight = False

    def next_due_ms(self, now_ms: int) -> int | None:
        """When :meth:`next_due` next has something to consider, or ``None``."""
        times = [
            now_ms if state.last_attempt_ms is None else state.last_attempt_ms + self._interval_ms
            for state in self._keys.values()
            if state.pending is not None and not state.in_flight
        ]
        return min(times) if times else None

    @property
    def deferred(self) -> int:
        """Keyed messages waiting in their slots."""
        return sum(1 for state in self._keys.values() if state.pending is not None)

    # -------------------------------------------------------------- unkeyed

    def admit(self, message: WebhookMessage, now_ms: int) -> WebhookMessage | None:
        """An unkeyed message to send now, or ``None`` when over the hourly cap.

        ``critical`` messages are always admitted and do not count against
        the cap, so a burst of rule matches can never silence an emergency.
        """
        if message.coalesce_key is not None:
            raise ValueError("admit() takes unkeyed messages; use offer() for keyed ones")
        if message.severity == "critical":
            return message
        horizon = now_ms - _HOUR_MS
        while self._sent and self._sent[0] <= horizon:
            self._sent.popleft()
        if len(self._sent) >= self._cap:
            self.rate_limited += 1
            return None
        self._sent.append(now_ms)
        return message


__all__ = ["HOURLY_CAP", "KEY_MIN_INTERVAL_MS", "DeliveryPolicy"]
