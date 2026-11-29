"""The webhook's delivery policy: per-condition slots, retry-until-delivered, the cap."""

from __future__ import annotations

import pytest

from flightsite.webhook.message import WebhookMessage
from flightsite.webhook.policy import DeliveryPolicy

MIN = 60_000


def self_alert(resolved: bool, key: str = "decoder_down") -> WebhookMessage:
    return WebhookMessage(
        type="self_alert_restored" if resolved else "self_alert_raised",
        category="self_alert",
        severity="info" if resolved else "high",
        title="t",
        message="m",
        ts_ms=0,
        resolved=resolved,
        condition=key,
        coalesce_key=key,
    )


def aircraft(n: int, severity: str = "high") -> WebhookMessage:
    return WebhookMessage(
        type="alert_triggered",
        category="aircraft_alert",
        severity=severity,
        title=f"a{n}",
        message="",
        ts_ms=0,
    )


def send(policy: DeliveryPolicy, now: int, *, ok: bool = True) -> list[WebhookMessage]:
    """Take what is due and report every one delivered (or failed)."""
    taken: list[WebhookMessage] = []
    while (message := policy.next_due(now)) is not None:
        policy.delivered(message, ok=ok)
        taken.append(message)
        if not ok:
            # A failed message is back in its slot; stop rather than loop.
            break
    return taken


def test_first_message_for_a_condition_goes_immediately() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    raise_ = self_alert(False)
    policy.offer(raise_)
    assert policy.next_due_ms(0) == 0
    assert send(policy, 0) == [raise_]
    assert policy.next_due_ms(0) is None


def test_a_restore_after_the_interval_goes_immediately() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False))
    send(policy, 0)
    restore = self_alert(True)
    policy.offer(restore)
    assert send(policy, 6 * MIN) == [restore]


def test_a_restore_inside_the_interval_waits_for_it() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False))
    send(policy, 0)
    restore = self_alert(True)
    policy.offer(restore)
    assert send(policy, 2 * MIN) == []
    assert policy.deferred == 1
    assert policy.next_due_ms(2 * MIN) == 5 * MIN
    assert send(policy, 5 * MIN) == [restore]
    assert policy.deferred == 0


def test_a_flap_that_ends_where_it_began_costs_one_message() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False))
    send(policy, 0)
    policy.offer(self_alert(True))
    policy.offer(self_alert(False))
    assert send(policy, 5 * MIN) == []
    assert policy.coalesced == 2


def test_the_final_state_is_always_delivered() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False))
    send(policy, 0)
    for resolved in (True, False, True):
        policy.offer(self_alert(resolved))
    assert [m.resolved for m in send(policy, 5 * MIN)] == [True]


class TestDeliveryFailures:
    """'What the receiver was told' moves only on a delivery that succeeded."""

    def test_a_failed_raise_is_retried_an_interval_later(self) -> None:
        """Scenario A."""
        policy = DeliveryPolicy(key_interval_ms=5 * MIN)
        raise_ = self_alert(False)
        policy.offer(raise_)
        assert send(policy, 0, ok=False) == [raise_]
        assert policy.deferred == 1
        assert send(policy, 4 * MIN) == []
        assert send(policy, 5 * MIN, ok=False) == [raise_]
        # Retried until delivered, one slot only.
        assert send(policy, 10 * MIN) == [raise_]
        assert policy.deferred == 0

    def test_a_failed_raise_then_a_restore_raise_flap_still_sends_the_raise(self) -> None:
        """Scenario B: the receiver was never told 'down', so the later raise is news."""
        policy = DeliveryPolicy(key_interval_ms=5 * MIN)
        policy.offer(self_alert(False))
        send(policy, 0, ok=False)
        policy.offer(self_alert(True))
        policy.offer(self_alert(False))
        sent = send(policy, 5 * MIN)
        assert [m.resolved for m in sent] == [False]

    def test_a_failed_restore_is_retried_and_not_lost_to_the_known_raise(self) -> None:
        """Scenario C: the mirror — 'down' delivered, 'back' failed."""
        policy = DeliveryPolicy(key_interval_ms=5 * MIN)
        policy.offer(self_alert(False))
        send(policy, 0)
        policy.offer(self_alert(True))
        assert [m.resolved for m in send(policy, 5 * MIN, ok=False)] == [True]
        assert [m.resolved for m in send(policy, 10 * MIN)] == [True]

    def test_a_newer_message_arriving_during_a_failed_attempt_wins(self) -> None:
        policy = DeliveryPolicy(key_interval_ms=5 * MIN)
        policy.offer(self_alert(False))
        in_flight = policy.next_due(0)
        assert in_flight is not None
        newer = self_alert(True)
        policy.offer(newer)
        policy.delivered(in_flight, ok=False)
        # The failed raise does not overwrite the restore that replaced it;
        # the receiver was told nothing, so the restore is still news.
        assert send(policy, 5 * MIN) == [newer]

    def test_drain_ignores_the_interval(self) -> None:
        policy = DeliveryPolicy(key_interval_ms=5 * MIN)
        policy.offer(self_alert(False))
        send(policy, 0)
        restore = self_alert(True)
        policy.offer(restore)
        assert policy.next_due(1) is None
        assert policy.next_due(1, ignore_interval=True) is restore


def test_one_message_is_in_flight_at_a_time() -> None:
    """A newer message for another condition replaces its pending one while the
    first is being posted, instead of the stale one being already taken."""
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False, "decoder_down"))
    policy.offer(self_alert(False, "feeder_offline:fr24"))
    first = policy.next_due(0)
    assert first is not None and first.coalesce_key == "decoder_down"
    # While it is in flight, fr24 recovers before its raise ever went out.
    restore = self_alert(True, "feeder_offline:fr24")
    policy.offer(restore)
    policy.delivered(first, ok=True)
    assert policy.next_due(0) is restore


def test_a_new_receiver_forgets_what_the_old_one_was_told() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False))
    send(policy, 0)
    policy.forget_receiver()
    raise_again = self_alert(False)
    policy.offer(raise_again)
    # Neither coalesced against the old receiver's state nor held by its interval.
    assert send(policy, 1) == [raise_again]


def test_conditions_are_independent() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.offer(self_alert(False, "decoder_down"))
    policy.offer(self_alert(False, "feeder_offline:fr24"))
    assert len(send(policy, 0)) == 2


def test_an_hour_of_flapping_is_bounded_by_the_interval() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    sent = 0
    for minute in range(60):
        policy.offer(self_alert(minute % 2 == 1))
        sent += len(send(policy, minute * MIN))
    assert sent <= 60 // 5 + 1


def test_aircraft_alerts_are_capped_per_rolling_hour() -> None:
    policy = DeliveryPolicy(hourly_cap=3)
    admitted = [policy.admit(aircraft(n), n * MIN) for n in range(5)]
    assert [m is not None for m in admitted] == [True, True, True, False, False]
    assert policy.rate_limited == 2
    assert policy.admit(aircraft(9), 60 * MIN + 1) is not None


def test_critical_alerts_are_never_capped() -> None:
    policy = DeliveryPolicy(hourly_cap=1)
    assert policy.admit(aircraft(0), 0) is not None
    assert policy.admit(aircraft(1), 1) is None
    assert policy.admit(aircraft(2, "critical"), 2) is not None
    assert policy.rate_limited == 1


def test_keyed_and_unkeyed_entry_points_are_not_interchangeable() -> None:
    policy = DeliveryPolicy()
    with pytest.raises(ValueError, match="offer"):
        policy.admit(self_alert(False), 0)
    with pytest.raises(ValueError, match="admit"):
        policy.offer(aircraft(0))


def test_invalid_bounds_are_rejected() -> None:
    with pytest.raises(ValueError, match="hourly_cap"):
        DeliveryPolicy(hourly_cap=0)
    with pytest.raises(ValueError, match="key_interval_ms"):
        DeliveryPolicy(key_interval_ms=-1)
