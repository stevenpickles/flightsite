"""What one webhook delivery says: the JSON document, built from an activity event.

Pure and synchronous: no I/O, no clock, no settings object — everything a
message depends on is an argument, so the wording is testable on its own.

Which events become messages
----------------------------

The webhook carries the same two families the browser notifications do
(``frontend/src/features/notifications/lib/compose.ts``), and the same gates:

* **Receiver self-alerts** — ``self_alert_raised`` / ``self_alert_restored``
  (emitted only while their condition is switched on) and slice 077's
  ``feeder_offline`` / ``feeder_restored`` while
  ``self_alerts.feeder_offline_enabled`` is on. Sent under both scopes, and the
  *restore* is sent too: an owner told the decoder is down is exactly the owner
  who needs to be told it is back.
* **Aircraft alerts** — ``alert_triggered`` / ``emergency_squawk`` — only under
  ``scope: all`` and at or above ``min_severity``.

Every other activity type (records, milestones, metadata imports, the
decoder's own ``receiver_offline`` narration) is feed news, not an alert, and
never leaves the box.

What a message may contain
--------------------------

The rule ``docs/SECURITY.md`` §5 sets for notifications holds here: aircraft
data, condition names, thresholds, rates, a feeder's display label and
timestamps — never a URL, a key, or the configuration. Every payload field read
below is named explicitly; nothing forwards an unrecognised key.

The document is generic on purpose (``docs/API.md`` §7) but shaped so the
common receivers need no adapter: ``title`` / ``message`` / ``priority`` are
Gotify's own fields, ``content`` is the one field a Discord webhook requires,
and the rest is plain data a Home Assistant automation can template on.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal

from flightsite.activity.model import StoredActivityEvent

#: Bumped only on an incompatible change to the document (``docs/API.md`` §7).
SCHEMA_VERSION: Final = 1

Category = Literal["self_alert", "aircraft_alert", "test"]
UnitSystem = Literal["aviation", "metric"]

SELF_ALERT_TYPES: Final = frozenset({"self_alert_raised", "self_alert_restored"})
FEEDER_TYPES: Final = frozenset({"feeder_offline", "feeder_restored"})
AIRCRAFT_ALERT_TYPES: Final = frozenset({"alert_triggered", "emergency_squawk"})

#: SPEC §46's ladder, lowest first.
SEVERITY_RANK: Final[Mapping[str, int]] = {"info": 0, "interesting": 1, "high": 2, "critical": 3}

#: Gotify's 0-10 priority scale, which most receivers that have a priority
#: at all read the same way (ntfy 1-5 maps from it by ``priority // 2``).
_PRIORITY: Final[Mapping[str, int]] = {"info": 2, "interesting": 5, "high": 8, "critical": 10}

#: Caps on the human text. Every value is FlightSite's own wording plus
#: bounded aircraft fields, so these are a guard, not a limit anyone meets.
TITLE_MAX: Final = 200
MESSAGE_MAX: Final = 1000

_EMERGENCY_KINDS: Final[Mapping[str, str]] = {
    "general": "General emergency",
    "lifeguard": "Lifeguard / medical",
    "minfuel": "Minimum fuel",
    "nordo": "No radio",
    "unlawful": "Unlawful interference",
    "downed": "Downed",
}

_KM_PER_NM: Final = 1.852
_M_PER_FT: Final = 0.3048


@dataclass(frozen=True, slots=True)
class WebhookMessage:
    """One message, before it is serialized.

    ``coalesce_key`` names the *condition* a self-alert is about
    (``decoder_down``, ``feeder_offline:fr24``) so the delivery policy can
    collapse a flapping one (:mod:`flightsite.webhook.policy`); aircraft alerts
    have none — each is already a distinct match.
    """

    type: str
    category: Category
    severity: str
    title: str
    message: str
    ts_ms: int
    resolved: bool = False
    condition: str | None = None
    subject: str | None = None
    since_ms: int | None = None
    event_id: int | None = None
    icao24: str | None = None
    link: str | None = None
    coalesce_key: str | None = None

    def document(self) -> dict[str, Any]:
        """The JSON body (``docs/API.md`` §7)."""
        title = _clip(self.title, TITLE_MAX)
        message = _clip(self.message, MESSAGE_MAX)
        return {
            "source": "flightsite",
            "schema": SCHEMA_VERSION,
            "type": self.type,
            "category": self.category,
            "condition": self.condition,
            "subject": self.subject,
            "resolved": self.resolved,
            "severity": self.severity,
            "priority": _PRIORITY.get(self.severity, 5),
            "title": title,
            "message": message,
            "content": f"**{title}**\n{message}" if message else f"**{title}**",
            "timestamp": iso_ms(self.ts_ms),
            "since": None if self.since_ms is None else iso_ms(self.since_ms),
            "event_id": self.event_id,
            "icao24": self.icao24,
            "link": self.link,
            # Discord: never turn "@everyone" / "@here" or a role mention in an
            # aircraft-sourced string (a callsign, an operator) into a ping.
            "allowed_mentions": {"parse": []},
        }


def iso_ms(epoch_ms: int) -> str:
    """``docs/API.md`` §2.2 UTC ISO-8601 with milliseconds and a literal ``Z``."""
    moment = datetime.fromtimestamp(epoch_ms / 1000, UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _str(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _num(payload: Mapping[str, Any], key: str) -> float | None:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _int(payload: Mapping[str, Any], key: str) -> int | None:
    value = payload.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _join(parts: list[str | None], separator: str = " · ") -> str | None:
    present = [part for part in parts if part]
    return separator.join(present) if present else None


def format_duration(seconds: float) -> str:
    """``45 s``, ``12 min``, ``1 h 5 min``, ``2 d 3 h`` — the feed's own scale."""
    total = max(0, round(seconds))
    if total < 60:
        return f"{total} s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def _distance(nm: float | None, units: UnitSystem) -> str | None:
    if nm is None:
        return None
    if units == "metric":
        return f"{nm * _KM_PER_NM:.1f} km"
    return f"{nm:.1f} nm"


def _altitude(ft: float | None, units: UnitSystem) -> str | None:
    if ft is None:
        return None
    if units == "metric":
        return f"{round(ft * _M_PER_FT):,} m"
    return f"{round(ft):,} ft"


def _rate(value: float) -> str:
    return f"{value:.1f} msg/s"


def _link(base: str | None, path: str) -> str | None:
    if not base:
        return None
    return base.rstrip("/") + path


# ---------------------------------------------------------------- self-alerts


def _self_alert(event: StoredActivityEvent, link_base: str | None) -> WebhookMessage:
    payload = event.payload
    raised = event.type == "self_alert_raised"
    condition = _str(payload, "condition") or "unknown"
    minutes = _int(payload, "minutes")
    duration = _num(payload, "duration_s")
    lasted = None if duration is None else f"Lasted {format_duration(duration)}"

    if condition == "decoder_down":
        if raised:
            title = "Self-alert: decoder down"
            # Deliberately not the decoder's `error`: its text can carry the
            # decoder's URL, and the webhook goes wherever the owner points it.
            message = None if minutes is None else f"Disconnected for over {minutes} min"
        else:
            title, message = "Self-alert cleared: decoder back", lasted
    elif condition == "message_rate":
        if raised:
            title = "Self-alert: message rate collapsed"
            current, usual = _num(payload, "rate_msgs_s"), _num(payload, "baseline_msgs_s")
            share = _int(payload, "share_pct")
            message = _join(
                [
                    None
                    if current is None or usual is None
                    else f"{_rate(current)} against a usual {_rate(usual)} for this hour",
                    None
                    if share is None or minutes is None
                    else f"below {share}% for {minutes} min",
                ]
            )
        else:
            title, message = "Self-alert cleared: message rate recovered", lasted
    else:
        # A condition this build predates: still say which way it went.
        title = "Self-alert raised" if raised else "Self-alert cleared"
        message = _join([condition.replace("_", " "), lasted])

    return WebhookMessage(
        type=event.type,
        category="self_alert",
        severity=event.severity,
        title=title,
        message=message or "",
        ts_ms=event.ts_ms,
        resolved=not raised,
        condition=condition,
        since_ms=_int(payload, "since_ms"),
        event_id=event.id,
        link=_link(link_base, "/health"),
        coalesce_key=condition,
    )


def _feeder(event: StoredActivityEvent, link_base: str | None) -> WebhookMessage:
    payload = event.payload
    offline = event.type == "feeder_offline"
    feeder = _str(payload, "feeder")
    label = _str(payload, "label") or feeder or "A feeder"
    outage = _num(payload, "outage_s")
    return WebhookMessage(
        type=event.type,
        category="self_alert",
        severity=event.severity,
        title=f"Self-alert: {label} offline" if offline else f"Self-alert cleared: {label} back",
        message="" if outage is None else f"Down for {format_duration(outage)}",
        ts_ms=event.ts_ms,
        resolved=not offline,
        condition="feeder_offline",
        subject=feeder,
        since_ms=_int(payload, "since_ms"),
        event_id=event.id,
        link=_link(link_base, "/health"),
        coalesce_key=f"feeder_offline:{feeder or label}",
    )


# ------------------------------------------------------------ aircraft alerts


def _emergency_headline(payload: Mapping[str, Any]) -> str:
    """``frontend/src/lib/emergency.ts``'s ``emergencyHeadline``, word for word."""
    squawk = _str(payload, "squawk")
    source = _str(payload, "emergency_source")
    kind = _str(payload, "emergency_kind")
    label = _EMERGENCY_KINDS.get(kind) if kind is not None else None
    if source == "decoder" or squawk is None:
        if label is not None:
            return f"Emergency: {label}"
        return "Emergency declared" if source == "decoder" else "Emergency squawk"
    return f"Emergency squawk {squawk}" if label is None else f"Emergency squawk {squawk} · {label}"


def _aircraft_alert(
    event: StoredActivityEvent, link_base: str | None, units: UnitSystem
) -> WebhookMessage:
    payload = event.payload
    icao = event.icao24 or _str(payload, "icao")
    name = (
        _str(payload, "callsign")
        or _str(payload, "registration")
        or (icao.upper() if icao else None)
        or "Unknown aircraft"
    )
    emergency = event.type == "emergency_squawk"
    lead = (
        _emergency_headline(payload)
        if emergency
        else (_str(payload, "reason") or _str(payload, "rule_name") or "Alert")
    )
    type_code, model = _str(payload, "type_code"), _str(payload, "model")
    tail = _str(payload, "registration")
    classification = _join(
        [
            "Military" if payload.get("military") is True else None,
            "Government" if payload.get("government") is True else None,
            "Law enforcement" if payload.get("law_enforcement") is True else None,
        ],
        ", ",
    )
    message = _join(
        [
            _str(payload, "reason") if emergency else None,
            _join(
                [
                    None if tail == name else tail,
                    f"{type_code} · {model}" if type_code and model else (model or type_code),
                    _str(payload, "operator"),
                ]
            ),
            classification,
            _join(
                [
                    _distance(_num(payload, "distance_nm"), units),
                    _altitude(_num(payload, "altitude_ft"), units),
                ]
            ),
        ],
        "\n",
    )
    return WebhookMessage(
        type=event.type,
        category="aircraft_alert",
        severity=event.severity,
        title=f"{name} · {lead}",
        message=message or "",
        ts_ms=event.ts_ms,
        event_id=event.id,
        icao24=icao,
        link=_link(link_base, f"/aircraft/{icao}" if icao else "/alerts"),
    )


# ------------------------------------------------------------------- entry


def message_for_event(
    event: StoredActivityEvent,
    *,
    scope: str,
    min_severity: str,
    feeder_alerts: bool,
    link_base: str | None = None,
    units: UnitSystem = "aviation",
) -> WebhookMessage | None:
    """The message ``event`` justifies under these settings, or ``None``."""
    if event.type in SELF_ALERT_TYPES:
        return _self_alert(event, link_base)
    if event.type in FEEDER_TYPES:
        return _feeder(event, link_base) if feeder_alerts else None
    if event.type in AIRCRAFT_ALERT_TYPES and scope == "all":
        floor = SEVERITY_RANK.get(min_severity, 0)
        if SEVERITY_RANK.get(event.severity, 0) < floor:
            return None
        return _aircraft_alert(event, link_base, units)
    return None


#: Appended to a still-active self-alert re-announced after a restart.
STILL_ACTIVE_SUFFIX: Final = "Still active after a FlightSite restart"
#: Appended to one announced to a newly configured receiver.
CURRENTLY_ACTIVE_SUFFIX: Final = "Currently active"


def message_for_active(
    *,
    condition: str,
    since_ms: int,
    now_ms: int,
    detail: Mapping[str, Any] | None = None,
    subject: str | None = None,
    label: str | None = None,
    link_base: str | None = None,
    suffix: str = STILL_ACTIVE_SUFFIX,
) -> WebhookMessage:
    """A raise for a self-alert that is active *now*, for an announcement.

    ``suffix`` says why: :data:`STILL_ACTIVE_SUFFIX` after a restart,
    :data:`CURRENTLY_ACTIVE_SUFFIX` for a newly configured receiver.

    Built through the same wording as the live raise, so the receiver cannot
    tell the two apart except by the suffix and the missing ``event_id``.
    """
    if condition == "feeder_offline":
        feeder_event = StoredActivityEvent(
            id=0,
            ts_ms=now_ms,
            type="feeder_offline",
            severity="high",
            payload={"feeder": subject, "label": label, "since_ms": since_ms},
        )
        base = _feeder(feeder_event, link_base)
    else:
        payload: dict[str, Any] = dict(detail or {})
        payload.update(condition=condition, since_ms=since_ms)
        event = StoredActivityEvent(
            id=0, ts_ms=now_ms, type="self_alert_raised", severity="high", payload=payload
        )
        base = _self_alert(event, link_base)
    text = _join([base.message or None, suffix]) or suffix
    return replace(base, event_id=None, message=text)


def build_test_message(*, now_ms: int, link_base: str | None = None) -> WebhookMessage:
    """The document **Send test** posts: the shape of a real one, marked ``test``."""
    return WebhookMessage(
        type="test",
        category="test",
        severity="info",
        title="FlightSite test message",
        message="Your FlightSite webhook is working.",
        ts_ms=now_ms,
        link=_link(link_base, "/"),
    )


__all__ = [
    "AIRCRAFT_ALERT_TYPES",
    "FEEDER_TYPES",
    "SCHEMA_VERSION",
    "SELF_ALERT_TYPES",
    "SEVERITY_RANK",
    "WebhookMessage",
    "build_test_message",
    "format_duration",
    "iso_ms",
    "message_for_active",
    "message_for_event",
]
