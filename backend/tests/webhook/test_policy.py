"""The webhook's delivery policy: per-condition coalescing and the hourly cap."""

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


def aircraft(n: int) -> WebhookMessage:
    return WebhookMessage(
        type="alert_triggered",
        category="aircraft_alert",
        severity="high",
        title=f"a{n}",
        message="",
        ts_ms=0,
    )


def test_first_message_for_a_condition_goes_immediately() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    raise_ = self_alert(False)
    assert policy.admit(raise_, 0) is raise_
    assert policy.next_due_ms() is None


def test_a_restore_after_the_interval_goes_immediately() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.admit(self_alert(False), 0)
    restore = self_alert(True)
    assert policy.admit(restore, 6 * MIN) is restore


def test_a_restore_inside_the_interval_is_deferred_then_delivered() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.admit(self_alert(False), 0)
    restore = self_alert(True)
    assert policy.admit(restore, 2 * MIN) is None
    assert policy.deferred == 1
    assert policy.next_due_ms() == 5 * MIN
    assert policy.due(4 * MIN) == []
    assert policy.due(5 * MIN) == [restore]
    assert policy.deferred == 0


def test_a_flap_that_ends_where_it_began_costs_one_message() -> None:
    """raise (sent) → restore → raise inside the interval: the receiver already
    believes the decoder is down, which is still true, so nothing more is sent."""
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.admit(self_alert(False), 0)
    assert policy.admit(self_alert(True), 1 * MIN) is None
    assert policy.admit(self_alert(False), 2 * MIN) is None
    assert policy.due(5 * MIN) == []
    assert policy.coalesced == 2


def test_the_final_state_is_always_delivered() -> None:
    """raise (sent) → restore → raise → restore: the last word is 'back'."""
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    policy.admit(self_alert(False), 0)
    for i, resolved in enumerate((True, False, True), start=1):
        assert policy.admit(self_alert(resolved), i * MIN) is None
    sent = policy.due(5 * MIN)
    assert [m.resolved for m in sent] == [True]


def test_an_hour_of_flapping_is_bounded_by_the_interval() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    sent = 0
    for minute in range(60):
        # A raise or restore every minute, alternating.
        if policy.admit(self_alert(minute % 2 == 1), minute * MIN) is not None:
            sent += 1
        sent += len(policy.due(minute * MIN))
    assert sent <= 60 // 5 + 1


def test_conditions_are_coalesced_independently() -> None:
    policy = DeliveryPolicy(key_interval_ms=5 * MIN)
    assert policy.admit(self_alert(False, "decoder_down"), 0) is not None
    assert policy.admit(self_alert(False, "feeder_offline:fr24"), 1) is not None


def test_aircraft_alerts_are_capped_per_rolling_hour() -> None:
    policy = DeliveryPolicy(hourly_cap=3)
    admitted = [policy.admit(aircraft(n), n * MIN) for n in range(5)]
    assert [m is not None for m in admitted] == [True, True, True, False, False]
    assert policy.rate_limited == 2
    # An hour after the first, its slot is free again.
    assert policy.admit(aircraft(9), 60 * MIN + 1) is not None


def test_invalid_bounds_are_rejected() -> None:
    with pytest.raises(ValueError, match="hourly_cap"):
        DeliveryPolicy(hourly_cap=0)
    with pytest.raises(ValueError, match="key_interval_ms"):
        DeliveryPolicy(key_interval_ms=-1)
