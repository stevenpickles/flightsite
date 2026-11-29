"""Feeder domain types — FlightSite's own vocabulary, no vendor's.

Every vendor module (:mod:`~flightsite.feeders.piaware`,
:mod:`~flightsite.feeders.fr24`, :mod:`~flightsite.feeders.ultrafeeder`,
:mod:`~flightsite.feeders.readsb`, :mod:`~flightsite.feeders.opensky`) turns
whatever its network's software publishes into a :class:`ProbeResult`, and
nothing above those modules sees anything else. The names here say what a
value *is* — ``dropped_samples``, ``max_range_nm``, ``peers`` — never which
field of which document happened to supply it
(``tests/feeders/test_field_isolation.py`` enforces the boundary).

Absence is a value, as everywhere in FlightSite (SPEC §39, ``docs/API.md``
§2.7): a metric a source does not publish is ``None``, never a zero, and a
signal FlightSite has no way to observe is :attr:`FeederState.UNKNOWN` with
:attr:`Observability.NONE`, never :attr:`FeederState.DOWN`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

#: A value a vendor module may put in a feeder's ``detail`` block: scalars only,
#: so the block serializes as-is and can never carry a nested document (and
#: with it an unreviewed vendor field) through to the API.
DetailValue = str | int | float | bool | None

#: A value in a sample's ``metrics`` block. Numbers only — these are chart
#: series, and ``None`` is a gap, not a zero.
MetricValue = int | float | None


class FeederState(StrEnum):
    """What a feeder is doing, as far as FlightSite can tell.

    ``unknown`` is not a softer ``down``: it is "FlightSite cannot see this" —
    no Docker socket for a log-only feed, a statistics block gone quiet, a
    link-only entry. A feeder is only ever ``down`` on positive evidence that
    it is not feeding, and only after the service's two-poll debounce.
    """

    UP = "up"
    DEGRADED = "degraded"
    DOWN = "down"
    UNKNOWN = "unknown"


class Observability(StrEnum):
    """Where a feeder's current state was read from."""

    HTTP = "http"
    DOCKER = "docker"
    NONE = "none"


class FeederKind(StrEnum):
    """The probe kinds a configured entry can name (``docs/CONFIGURATION.md``)."""

    READSB = "readsb"
    PIAWARE = "piaware"
    FR24 = "fr24"
    ULTRAFEEDER = "ultrafeeder"
    OPENSKY_LOGS = "opensky_logs"
    DOCKER_HEALTH = "docker_health"
    LINK_ONLY = "link_only"


#: Kinds that forward the local decoder's data to their network by default:
#: while the decoder is down or silent they have nothing to send, whatever their
#: own status says (issue #290, ADR-0017 amendment of 2026-11-28). ``readsb``
#: *is* the decoder, and ``docker_health`` / ``link_only`` say nothing about
#: what a container forwards, so none of those three is in the set. A feeder
#: entry's ``uses_local_decoder`` overrides this per entry (issue #320); read
#: it through :func:`feeder_uses_local_decoder`, never this set directly.
DECODER_FED_KINDS: Final = frozenset(
    {FeederKind.PIAWARE, FeederKind.FR24, FeederKind.ULTRAFEEDER, FeederKind.OPENSKY_LOGS}
)


def feeder_uses_local_decoder(kind: str, override: bool | None = None) -> bool:
    """Whether a feeder's data comes from the local decoder (issue #320).

    ``override`` is the entry's ``uses_local_decoder``: when set it wins (a
    piaware with its own dongle says ``False``); ``None`` keeps the by-kind
    default of :data:`DECODER_FED_KINDS`.
    """
    if override is not None:
        return override
    return kind in DECODER_FED_KINDS


class NotSendingReason(StrEnum):
    """Why a feeder whose own status reads fine is judged to be forwarding nothing.

    ``decoder_down`` and ``decoder_silent`` are judged by the service from the
    receiver, for feeders that use the local decoder
    (:func:`feeder_uses_local_decoder`); ``no_data_sent`` is a
    probe's own evidence (OpenSky's cumulative byte count standing still).
    """

    #: The decoder connection is down, or the ``readsb`` feeder reads ``down``.
    DECODER_DOWN = "decoder_down"
    #: The ``readsb`` feeder answers but decoded no messages in the last minute.
    DECODER_SILENT = "decoder_silent"
    #: The feeder's own counters show nothing sent since its previous report.
    NO_DATA_SENT = "no_data_sent"


#: Kinds that can only be observed through the Docker socket. Without it they
#: read ``unknown`` / ``none``, never ``down`` (ADR-0017).
SOCKET_ONLY_KINDS: Final = frozenset({FeederKind.OPENSKY_LOGS, FeederKind.DOCKER_HEALTH})


@dataclass(frozen=True, slots=True)
class MlatStatus:
    """A multilateration client's link to its network's MLAT server."""

    peers: int | None = None
    good_sync_pct: float | None = None
    bad_sync_timeout_s: float | None = None
    last_bad_sync_ms: int | None = None


@dataclass(frozen=True, slots=True)
class AdsbOutStatus:
    """Whether the ADS-B (Beast) output connection to a network is open."""

    connected: bool | None = None
    #: When the connection last changed state, as far as the logs say.
    since_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ReceiverUplink:
    """The receiver's own view of what it decodes and sends onward.

    The summary tiles at the top of the Feeders page. Every field is
    independently optional: a decoder that publishes half of them yields half
    a summary rather than none.
    """

    #: Bytes per second to *all* network connectors together, differenced
    #: between two polls of a cumulative counter.
    bytes_out_rate_per_s: float | None = None
    messages_per_min: int | None = None
    positions_per_min: int | None = None
    aircraft: int | None = None
    aircraft_with_pos: int | None = None
    #: Aircraft positioned by multilateration results coming back *in*.
    mlat_inbound: int | None = None
    dropped_samples: int | None = None
    max_range_nm: float | None = None
    gain_db: float | None = None
    signal_db: float | None = None
    noise_db: float | None = None
    uptime_s: float | None = None
    updated_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """One probe's reading of one feeder — never an exception.

    ``state`` is the *raw* reading. The service, not the probe, owns the
    two-poll debounce before ``down`` and the episodes a committed change
    produces, so a probe only has to say what it sees right now.

    ``failed`` marks a genuine poll failure — an unreachable endpoint, a
    malformed document — which is what ``feeder_poll_failures`` counts. A
    source that answered and said "offline" is a successful poll of a down
    feeder, and is not a failure.
    """

    state: FeederState
    observability: Observability
    message: str | None = None
    last_data_sent_ms: int | None = None
    mlat: MlatStatus | None = None
    adsb_out: AdsbOutStatus | None = None
    detail: Mapping[str, DetailValue] = field(default_factory=dict)
    metrics: Mapping[str, MetricValue] = field(default_factory=dict)
    receiver: ReceiverUplink | None = None
    failed: bool = False
    #: The probe's own evidence that nothing is being sent, if it has any.
    not_sending: NotSendingReason | None = None


@dataclass(frozen=True, slots=True)
class NotSending:
    """A feeder judged to be forwarding nothing although its state is fine.

    An overlay on the committed state, not a state of its own: it opens no
    episode, sends no activity event and leaves availability alone. The one
    outage it reflects is the decoder's, and that already has its own
    (``receiver_offline``, the ``decoder_down`` self-alert, the receiver
    feeder's episodes).
    """

    reason: NotSendingReason
    #: When this run of not sending began (any reason).
    since_ms: int


@dataclass(frozen=True, slots=True)
class FeederStatus:
    """A feeder's committed, debounced state — one card on the Feeders page."""

    name: str
    label: str
    kind: str
    state: FeederState
    observability: Observability
    #: When the current committed state began; ``None`` before the first poll.
    since_ms: int | None
    last_polled_ms: int | None
    last_success_ms: int | None
    last_data_sent_ms: int | None
    message: str | None
    mlat: MlatStatus | None
    adsb_out: AdsbOutStatus | None
    detail: Mapping[str, DetailValue]
    web_url: str | None
    #: Whether a stats link exists — never the link itself.
    stats_link: bool
    #: Set while the feeder is judged to be forwarding nothing (issue #290).
    not_sending: NotSending | None = None


@dataclass(frozen=True, slots=True)
class FeederSample:
    """One stored reading of one feeder (``docs/DATA_MODEL.md`` §6.6)."""

    feeder: str
    ts_ms: int
    state: FeederState
    metrics: Mapping[str, MetricValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FeederEpisode:
    """A span of one committed state for one feeder.

    ``ended_ms`` is ``None`` while the episode is the feeder's current state.
    The transition listener sees every episode twice: once as it opens
    (``ended_ms is None``) and once as it closes, so a consumer reacting to
    "went down" and "came back" needs no memory of its own.
    """

    feeder: str
    started_ms: int
    state: FeederState
    ended_ms: int | None = None

    @property
    def open(self) -> bool:
        """True while this is the feeder's current state."""
        return self.ended_ms is None


__all__ = [
    "DECODER_FED_KINDS",
    "SOCKET_ONLY_KINDS",
    "AdsbOutStatus",
    "DetailValue",
    "FeederEpisode",
    "FeederKind",
    "FeederSample",
    "FeederState",
    "FeederStatus",
    "MetricValue",
    "MlatStatus",
    "NotSending",
    "NotSendingReason",
    "Observability",
    "ProbeResult",
    "ReceiverUplink",
    "feeder_uses_local_decoder",
]
