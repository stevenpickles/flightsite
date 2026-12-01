"""Typed response models for the published ``/api/v1`` OpenAPI schema.

``docs/API.md`` §2.10 puts an OpenAPI document at ``/api/v1/openapi.json``, and
a schema is only worth serving if it is accurate. These models are therefore
not decoration: every REST endpoint in this slice declares one as its
``response_model``, so FastAPI validates the dict
:mod:`flightsite.api.serializers` produced against the shape it just published.
A serializer that drifted from the documented shape fails the request instead
of quietly serving something the schema denies.

The WebSocket endpoint has no entry here because OpenAPI 3.1 does not describe
WebSockets; its protocol is documented in :mod:`flightsite.api.ws`, and the
aircraft objects it carries are exactly :class:`AircraftView` — the same
serializer builds both.

Every field is optional-by-value rather than optional-by-absence: §2.7 makes
``null`` the representation of unknown, and §6 lets v1 add fields but not
remove them, so a client can rely on the key set being stable.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: ``docs/API.md`` §2.8 / SPEC §21. ``none`` means tracked without a valid
#: position (Mode S only), which is a first-class live entry, not an error.
PositionSourceLiteral = Literal["adsb", "mlat", "none", "other"]

#: ``docs/API.md`` §2.8's decoder emergency-state vocabulary (slice 086);
#: :data:`flightsite.ingest.types.DecoderEmergency` is the same six values.
DecoderEmergencyLiteral = Literal["general", "lifeguard", "minfuel", "nordo", "unlawful", "downed"]

#: An ADS-B emitter category, ``A0``-``D7`` (slice 086, ``docs/API.md`` §3.3).
EmitterCategoryField = Annotated[str, Field(pattern=r"^[A-D][0-7]$", examples=["A3"])]

#: §2.2: UTC ISO-8601 with a ``Z`` suffix and millisecond precision.
IsoTimestamp = Annotated[str, Field(examples=["2026-08-31T14:03:22.418Z"])]


class _Model(BaseModel):
    """Base for the response models: no extra keys, no silent coercion."""

    model_config = ConfigDict(extra="forbid")


class GeoPosition(_Model):
    """A WGS-84 surface position in decimal degrees."""

    lat: float
    lon: float


class Classification(_Model):
    """Military / government / law-enforcement classification (slice 024).

    Modelled now because it is part of the §3.3 object a client codes against;
    live payloads carry ``null`` until the classification engine lands.
    """

    military: bool
    government: bool
    law_enforcement: bool
    mission: str | None = None
    icon_category: str | None = None
    confidence: str | None = None


class RouteView(_Model):
    """Origin and destination of the flight — ``docs/API.md`` §2.6.

    Externally reported only (slice 026), and attributed in ``provenance``
    under the key ``route``. Local arrival/departure inference (slice 027) is
    deliberately a different field: SPEC §41 keeps what somebody told
    FlightSite structurally apart from what FlightSite guessed.

    Both idents are always present; either may be ``null`` on its own — a
    provider that named one airport and not the other is reporting half a
    route, which is information, not an error.

    ``origin_name`` and ``destination_name`` (slice 070) are those idents
    resolved against the **local** ``airports`` table (slice 027), which is the
    only place FlightSite looks: no second provider call, and no name at all
    until an airports import has run. A name is therefore ``null`` far more
    often than its ident is, and it never replaces one — a client renders the
    name when there is one and the code when there is not.
    """

    origin: str | None = None
    #: Local name of :attr:`origin`, or ``null`` when the ident is unknown
    #: locally (or absent). Carries no provenance of its own: the ident's
    #: ``route`` entry names where the route came from, and this is a label
    #: for it, not a second claim.
    origin_name: str | None = None
    destination: str | None = None
    #: Local name of :attr:`destination` — see :attr:`origin_name`.
    destination_name: str | None = None


class NearestAirportView(_Model):
    """Locally inferred airport context — ``docs/API.md`` §3.3, SPEC §41.

    Nullable **as a whole**, unlike :class:`RouteView`. A route is a thing every
    flight has whether or not FlightSite knows it, so an object of nulls is the
    honest shape; a nearest airport is something most aircraft genuinely do not
    have, and an object of nulls there would imply the question was asked and
    came back empty.

    Everything here is attributed ``heuristic`` in ``provenance`` under the key
    ``nearest_airport``, and it is deliberately a different field from
    :class:`RouteView`: SPEC §41 requires arrival/departure status to be clearly
    labeled as inferred, and keeping what FlightSite guessed structurally apart
    from what somebody told it is how that survives any later rendering.

    ``phase`` is ``null`` far more often than not — an aircraft can be
    confidently four miles from a field with its intentions unreadable, which is
    exactly what an aircraft on the ground is.
    """

    ident: str
    name: str
    #: Great-circle range from the aircraft to the field, nautical miles.
    distance_nm: float
    #: ``docs/DATA_MODEL.md`` §2.3's ``inferred_phase`` vocabulary. The UI
    #: renders these as *likely arriving* / *likely departing*; the hedging is
    #: display, the value is the enum.
    phase: Literal["arriving", "departing"] | None = None


class InterestingMatch(_Model):
    """An active alert match (slice 038); ``null`` when nothing matches."""

    severity: Literal["info", "interesting", "high", "critical"]
    reasons: list[str] = Field(default_factory=list)


class AircraftView(_Model):
    """One live aircraft — ``docs/API.md`` §3.3.

    The same object appears in ``GET /api/v1/aircraft/current`` and in every
    WebSocket ``snapshot`` and ``delta`` frame.
    """

    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    callsign: str | None = None
    registration: str | None = None

    position: GeoPosition | None = None
    position_source: PositionSourceLiteral = "none"
    altitude_ft: float | None = None
    ground_speed_kt: float | None = None
    track_deg: float | None = None
    vertical_rate_fpm: float | None = None
    squawk: str | None = None
    emergency: Literal["7500", "7600", "7700"] | None = None
    #: The ADS-B emergency/priority status, independent of the squawk
    #: (slice 086). ``null`` when none is declared or none was received.
    decoder_emergency: DecoderEmergencyLiteral | None = None
    #: ADS-B emitter category (slice 086).
    emitter_category: EmitterCategoryField | None = None
    #: Autopilot-selected altitude, feet: the MCP/FCU value, else the FMS one.
    selected_altitude_ft: float | None = None
    on_ground: bool | None = None

    distance_nm: float | None = None
    bearing_deg: float | None = None
    rssi_db: float | None = None
    message_count: int | None = None
    seen_s: float | None = None
    seen_pos_s: float | None = None

    last_seen: IsoTimestamp
    state: Literal["live", "stale"]
    sighting_id: int | None = None

    aircraft_type: str | None = None
    model: str | None = None
    #: Year of manufacture from the resolved metadata (slice 109).
    manufacture_year: int | None = None
    operator: str | None = None
    operator_group: str | None = None
    classification: Classification | None = None
    #: Never ``null`` as a whole — see :class:`RouteView`.
    route: RouteView = Field(default_factory=RouteView)
    #: ``null`` whenever there is nothing to say — see
    #: :class:`NearestAirportView`.
    nearest_airport: NearestAirportView | None = None
    interesting: InterestingMatch | None = None
    #: Watchlist names this aircraft currently matches (SPEC §42, slice 037).
    #: Always present; ``[]`` when nothing matches — never a missing key.
    watchlists: list[str] = Field(default_factory=list)

    #: §2.6. Keys name fields; values are the canonical provenance vocabulary.
    #: A field with no entry is decoder-direct.
    provenance: dict[str, str] = Field(default_factory=dict)


class CurrentAircraftResponse(_Model):
    """The full live picture — positioned and non-positioned (SPEC §20).

    ``items``/``total`` is the §2.4 list envelope. ``limit`` and ``offset`` are
    absent on purpose: this endpoint is not paginated (a truncated live picture
    would be a wrong one), so a page window would be a field that never means
    anything. ``total`` is the exact size of the returned set.
    """

    items: list[AircraftView] = Field(default_factory=list)
    total: int


#: §3.5's documented sort keys for ``GET /api/v1/aircraft``.
AircraftSortKey = Literal[
    "registration",
    "icao",
    "type",
    "operator",
    "classification",
    "first_seen",
    "last_seen",
    "sighting_count",
    "closest_approach_nm",
    "max_range_nm",
]

#: §2.4's sort direction.
SortOrder = Literal["asc", "desc"]


class LifetimeRecord(_Model):
    """Receiver-relative lifetime records — SPEC §53, ``docs/API.md`` §3.5."""

    first_seen: IsoTimestamp
    last_seen: IsoTimestamp
    sighting_count: int
    #: SPEC §53's cumulative observation duration — and it *includes* the
    #: sighting still running, if there is one. `aircraft.total_observed_ms`
    #: accrues only at close (to avoid double-counting across flushes), which
    #: is correct for the column and would be a wrong answer here: an
    #: airframe sixteen minutes overhead is not one this receiver has watched
    #: for `0` seconds.
    cumulative_duration_s: int
    #: How much of `cumulative_duration_s` is still accruing — the open
    #: sighting's elapsed time, or `null` when this airframe has none open.
    #: Published separately so a client can say "16m so far, still running"
    #: instead of inferring an ongoing sighting from a total that moves.
    open_sighting_elapsed_s: int | None = None
    closest_approach_nm: float | None = None
    max_range_nm: float | None = None
    lowest_altitude_ft: int | None = None
    highest_altitude_ft: int | None = None


class AircraftHistoryRow(_Model):
    """One row of the Aircraft page — ``docs/API.md`` §3.5, SPEC §56.

    Field names mirror :class:`AircraftView` where the same fact appears, so
    a live aircraft and a historical row render through the same frontend
    field components.
    """

    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    registration: str | None = None
    aircraft_type: str | None = None
    model: str | None = None
    operator: str | None = None
    operator_group: str | None = None
    classification: Classification | None = None
    #: The last ADS-B emitter category the airframe transmitted (slice 086);
    #: decoder-reported, so it has no ``provenance`` entry.
    emitter_category: EmitterCategoryField | None = None
    first_seen: IsoTimestamp
    last_seen: IsoTimestamp
    sighting_count: int
    closest_approach_nm: float | None = None
    max_range_nm: float | None = None

    #: §2.6. See :class:`AircraftView`'s field of the same name.
    provenance: dict[str, str] = Field(default_factory=dict)


class AircraftHistoryListResponse(_Model):
    """``GET /api/v1/aircraft`` — the §2.4 paginated list envelope."""

    items: list[AircraftHistoryRow] = Field(default_factory=list)
    #: Exact count of matching rows. See :mod:`flightsite.api.history` for
    #: why this endpoint computes it rather than exercising §2.4's
    #: allowance to omit or approximate it.
    total: int | None = None
    limit: int
    offset: int


class AircraftDetail(_Model):
    """``GET /api/v1/aircraft/{icao}`` — ``docs/API.md`` §3.5.

    Identity, metadata with provenance, classification and the SPEC §53
    lifetime block for one airframe, whether or not it is currently live.
    """

    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    registration: str | None = None
    aircraft_type: str | None = None
    model: str | None = None
    manufacture_year: int | None = None
    operator: str | None = None
    operator_group: str | None = None
    owner: str | None = None
    classification: Classification | None = None
    #: The last ADS-B emitter category the airframe transmitted (slice 086).
    emitter_category: EmitterCategoryField | None = None
    #: Unique airframes of ``aircraft_type`` this receiver has recorded,
    #: including this one (SPEC §44 type rarity), resolved when the request is
    #: served (issue #380). ``null`` when the type is unknown, or while the
    #: count does not yet include this airframe: never a false ``0``.
    type_count: int | None = None
    #: True when this airframe is in the live picture right now — the
    #: frontend's cue to offer a jump to its Live Map selection.
    live: bool
    lifetime: LifetimeRecord

    #: §2.6. See :class:`AircraftView`'s field of the same name.
    provenance: dict[str, str] = Field(default_factory=dict)


#: ``docs/API.md`` §3.6's documented sort keys for ``GET /api/v1/sightings``.
SightingSortKey = Literal[
    "started_at",
    "ended_at",
    "duration_s",
    "tail",
    "aircraft_type",
    "operator",
    "closest_approach_nm",
    "max_range_nm",
    "lowest_altitude_ft",
    "highest_altitude_ft",
    "position_count",
]

#: Sort keys of ``GET /analytics/aircraft`` and ``/analytics/types`` (slice 100).
SeenAircraftSortKey = Literal[
    "sightings", "registration", "type", "operator", "first_seen", "last_seen"
]
SeenTypeSortKey = Literal["sightings", "type", "aircraft", "first_seen", "last_seen"]

#: §2.8's ``closure_reason`` vocabulary.
ClosureReasonLiteral = Literal["gap_timeout", "shutdown_recovery", "data_reset"]

#: §2.8's alert severity ladder — carried by ``max_alert_severity`` ahead of
#: slice 038, which is the first to ever write a non-``null`` value.
AlertSeverityLiteral = Literal["info", "interesting", "high", "critical"]

#: ``docs/DATA_MODEL.md`` §2.5's ``sighting_events.type`` vocabulary.
SightingEventTypeLiteral = Literal[
    "callsign_change",
    "squawk_change",
    "emergency_start",
    "emergency_end",
    "route_enriched",
    "classification_available",
    "alert_matched",
    "alert_severity_upgraded",
]


class SightingRow(_Model):
    """One row of the Sightings page — ``docs/API.md`` §3.6, SPEC §57.

    Field names mirror :class:`AircraftHistoryRow` where the same fact
    appears, for the same reason: one set of frontend field components
    renders both a historical aircraft row and a sighting row.
    """

    id: int
    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    callsign: str | None = None
    registration: str | None = None
    aircraft_type: str | None = None
    model: str | None = None
    operator: str | None = None
    operator_group: str | None = None
    classification: Classification | None = None
    started_at: IsoTimestamp
    #: ``null`` while the sighting is open (§3.7).
    ended_at: IsoTimestamp | None = None
    #: ``null`` while the sighting is open — the *recorded* duration is only
    #: meaningful once it has actually ended. While it is open, ``elapsed_s``
    #: is the live answer.
    duration_s: int | None = None
    #: Whether this sighting is still running. ``ended_at is null`` says the
    #: same thing, but saying it out loud is the point: a client that has to
    #: infer a state from an absence renders "Unknown" — the word §2.7
    #: reserves for "the decoder never reported this" — for a sighting the
    #: page beside it calls "Ongoing".
    open: bool = False
    #: Seconds from ``started_at`` to the instant this response was built —
    #: present only while ``open``. A finished sighting's answer is
    #: ``duration_s``; "time since it started" would then describe the age of
    #: the record rather than the length of the flight.
    elapsed_s: int | None = None
    closure_reason: ClosureReasonLiteral | None = None
    closest_approach_nm: float | None = None
    max_range_nm: float | None = None
    lowest_altitude_ft: int | None = None
    highest_altitude_ft: int | None = None
    position_count: int
    had_emergency: bool
    max_alert_severity: AlertSeverityLiteral | None = None
    #: True when this sighting contains the airframe's first-ever
    #: observation by this receiver (slice 098).
    first_sighting: bool = False

    #: §2.6. See :class:`AircraftView`'s field of the same name.
    provenance: dict[str, str] = Field(default_factory=dict)


class SightingListResponse(_Model):
    """``GET /api/v1/sightings`` and ``GET /api/v1/aircraft/{icao}/sightings``
    — the §2.4 paginated list envelope.
    """

    items: list[SightingRow] = Field(default_factory=list)
    #: Always ``null``: §2.4 names ``/sightings`` the canonical case for
    #: omitting an exact filtered count at multi-year scale. See
    #: :mod:`flightsite.api.sightings` for why this endpoint never computes
    #: it, unlike ``/aircraft``.
    total: int | None = None
    limit: int
    offset: int


class OverheadPassRow(_Model):
    """One ranked result of ``GET /api/v1/overhead`` (roadmap slice 090).

    The sighting, who it was, and its **closest stored position fix** inside
    the window — a point the sighting actually stored, with that point's own
    time, altitude and source; never an interpolated position
    (:mod:`flightsite.sightings.overhead`). Identity fields follow
    :class:`SightingRow`'s names.
    """

    sighting_id: int
    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    callsign: str | None = None
    registration: str | None = None
    aircraft_type: str | None = None
    model: str | None = None
    operator: str | None = None
    #: The sighting has not closed; its fixes come from the checkpointed tail.
    open: bool
    #: When the closest stored fix was recorded (§2.2).
    fix_at: IsoTimestamp
    lat: float
    lon: float
    #: ``null`` where the fix carried no altitude (§2.7).
    altitude_ft: int | None = None
    #: What results are ranked by: slant distance when ``altitude_ft`` is
    #: known, ground distance otherwise — ``distance_kind`` says which.
    distance_nm: float
    distance_kind: Literal["slant", "ground"]
    #: Great-circle distance over the ground, always present.
    ground_distance_nm: float
    #: Degrees true from the receiver to the fix.
    bearing_deg: float
    position_source: PositionSourceLiteral


class OverheadResponse(_Model):
    """``GET /api/v1/overhead`` — "What was that?" (roadmap slice 090)."""

    #: The moment asked about, and the window around it (§2.2, inclusive).
    at: IsoTimestamp
    window_minutes: int
    window_start: IsoTimestamp
    window_end: IsoTimestamp
    #: Always ``closest_position_fix``: every row is a stored fix, never an
    #: interpolated position.
    method: Literal["closest_position_fix"] = "closest_position_fix"
    #: ``false`` when no receiver location is set; ``items`` is then empty
    #: and ``reason`` says why, rather than the request failing (§2.7).
    receiver_configured: bool
    reason: Literal["receiver_location_unset"] | None = None
    #: Sightings with a position whose span overlapped the window.
    candidates: int
    #: ``true`` if the candidate cap cut the search short.
    truncated: bool = False
    items: list[OverheadPassRow] = Field(default_factory=list)


class ReceptionStats(_Model):
    """Reception statistics for one sighting — ``docs/API.md`` §3.6, SPEC §51."""

    rssi_peak_db: float | None = None
    rssi_avg_db: float | None = None
    rssi_min_db: float | None = None
    message_count: int
    position_count: int
    #: Percentage of the sighting spent with a valid position.
    pct_with_position: float | None = None


class SightingRecords(_Model):
    """Per-sighting extremes — ``docs/API.md`` §3.6."""

    closest_approach_nm: float | None = None
    max_range_nm: float | None = None
    lowest_altitude_ft: int | None = None
    highest_altitude_ft: int | None = None


class SightingEventView(_Model):
    """One entry of a sighting's event timeline — SPEC §52."""

    at: IsoTimestamp
    type: SightingEventTypeLiteral
    detail: dict[str, str | None] | None = None


class SightingPathPoint(_Model):
    """One point of a sighting's simplified path — SPEC §19."""

    t: IsoTimestamp
    lat: float
    lon: float
    altitude_ft: int | None = None
    source: PositionSourceLiteral


class SightingDetail(_Model):
    """``GET /api/v1/sightings/{id}`` — ``docs/API.md`` §3.6.

    Flight context, reception stats, per-sighting records, the event
    timeline and the simplified path. ``path`` is the Douglas-Peucker
    simplified, timestamp-ordered track for a closed sighting; an open
    sighting (``ended_at: null``) reports its checkpointed track so far
    instead (see :mod:`flightsite.api.sightings`).
    """

    id: int
    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    callsign: str | None = None
    squawk: str | None = None
    started_at: IsoTimestamp
    #: ``null`` while the sighting is open (§3.7).
    ended_at: IsoTimestamp | None = None
    #: ``null`` while the sighting is open — see :class:`SightingRow`.
    duration_s: int | None = None
    #: Whether this sighting is still running. ``ended_at is null`` says the
    #: same thing, but saying it out loud is the point: a client that has to
    #: infer a state from an absence renders "Unknown" — the word §2.7
    #: reserves for "the decoder never reported this" — for a sighting the
    #: page beside it calls "Ongoing".
    open: bool = False
    #: Seconds from ``started_at`` to the instant this response was built —
    #: present only while ``open``. A finished sighting's answer is
    #: ``duration_s``; "time since it started" would then describe the age of
    #: the record rather than the length of the flight.
    elapsed_s: int | None = None
    closure_reason: ClosureReasonLiteral | None = None
    #: Never ``null`` as a whole — see :class:`RouteView`.
    route: RouteView = Field(default_factory=RouteView)
    reception: ReceptionStats
    records: SightingRecords
    events: list[SightingEventView] = Field(default_factory=list)
    path: list[SightingPathPoint] = Field(default_factory=list)

    #: §2.6. See :class:`AircraftView`'s field of the same name.
    provenance: dict[str, str] = Field(default_factory=dict)


class ReceiverInfo(_Model):
    """Non-secret receiver identity and configuration — ``docs/API.md`` §3.2."""

    site_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    antenna_height_ft: float | None = None
    timezone: str
    units: Literal["aviation", "metric"]
    display_radius_nm: float
    alert_radius_nm: float | None = None
    demo_mode: bool
    #: SPEC §16: when FlightSite first persisted an observation. ``null`` on an
    #: install that has not seen an aircraft yet.
    t0: IsoTimestamp | None = None


#: ``docs/API.md`` §3.8's receiver-health summary. Deliberately coarse — full
#: diagnostics (decoder connection detail, error ring buffers) is slice 042's
#: scope, out of this slice's per the roadmap; this is only what the SPEC §61
#: scorecard needs to render one health cue.
ReceiverHealthLiteral = Literal["ok", "no_stats", "unknown", "demo"]


class ReceiverScorecard(_Model):
    """``GET /api/v1/receiver/scorecard`` — SPEC §61."""

    current_visible: int
    current_positioned: int
    #: The most recent raw sample's own rate — not a windowed average.
    messages_per_sec: float | None = None
    positions_per_sec: float | None = None
    max_range_today_nm: float | None = None
    max_range_ever_nm: float | None = None
    unique_aircraft_today: int
    unique_aircraft_since_t0: int
    #: The decoder's own reported uptime, ``null`` when it reports no
    #: statistics (SPEC §60).
    decoder_uptime_s: float | None = None
    flightsite_uptime_s: float
    health: ReceiverHealthLiteral


#: SPEC §62 v1 chart catalog for ``GET /api/v1/receiver/metrics``, minus the
#: two endpoints with their own shape (range-by-bearing, signal-distribution).
ReceiverSeriesMetric = Literal[
    "messages_per_sec",
    "positions_per_sec",
    "aircraft_count",
    "max_range_nm",
    "messages_total",
    "positions_total",
    "unique_aircraft",
]

#: ``docs/DATA_MODEL.md`` §6's three storage tiers (ADR-0009).
ReceiverSeriesResolution = Literal["high", "hourly", "daily"]


class ReceiverSeriesPoint(_Model):
    """One point of a receiver time-series chart."""

    t: IsoTimestamp
    value: float | None = None


class ReceiverMetricSeries(_Model):
    """``GET /api/v1/receiver/metrics`` — one SPEC §62 chart's data."""

    metric: ReceiverSeriesMetric
    #: The resolution actually used — always ``"daily"`` for
    #: ``metric="unique_aircraft"`` regardless of what was requested.
    resolution: ReceiverSeriesResolution
    points: list[ReceiverSeriesPoint] = Field(default_factory=list)


class ReceiverBearingSector(_Model):
    """One 5° sector of the range-by-bearing polar plot (§6.3)."""

    #: The sector's midpoint, degrees true — ``0`` is North, increasing
    #: clockwise, matching ``docs/DATA_MODEL.md`` §6.3's bucket convention.
    bearing_deg: float
    max_range_nm: float | None = None
    at: IsoTimestamp | None = None
    icao: str | None = None


class ReceiverRangeByBearing(_Model):
    """``GET /api/v1/receiver/range-by-bearing`` — SPEC §62's polar plot.

    Always 72 sectors in each of ``today`` and ``ever``, in bucket order —
    :data:`~flightsite.receiver_metrics.model.BEARING_BUCKETS` many, covering
    the full compass regardless of how much of it the receiver has actually
    heard from.
    """

    sector_width_deg: float
    today: list[ReceiverBearingSector]
    ever: list[ReceiverBearingSector]


#: ``GET /api/v1/receiver/coverage``'s window choices (slice 087).
ReceiverCoverageWindow = Literal["7d", "30d", "90d", "all"]

#: The altitude bands of the coverage analysis, by barometric altitude.
ReceiverCoverageBandKey = Literal["below_10k", "10k_25k", "above_25k"]


class ReceiverCoverageSector(_Model):
    """One 5° sector of one altitude band over the window (§3.8, slice 087).

    ``max_range_nm`` (and its ``at``/``icao``) is ``null`` when nothing in the
    band was heard in this sector in the window — never ``0``. ``samples``
    and ``days`` are real counts and are ``0`` then.
    """

    #: The sector's midpoint, degrees true; ``0`` is North, clockwise.
    bearing_deg: float
    max_range_nm: float | None = None
    at: IsoTimestamp | None = None
    icao: str | None = None
    #: Receiver samples (one per ~15 s) that heard anything in this cell.
    samples: int
    #: Receiver-local days in the window with any data in this cell.
    days: int
    #: ``max_range_nm / horizon_nm``; ``null`` when either is unknown. Not
    #: clamped — above 1 is a real observation.
    share_of_horizon: float | None = None


class ReceiverCoverageBand(_Model):
    """One altitude band: its radio horizon and its 72 sectors."""

    key: ReceiverCoverageBandKey
    label: str
    #: Inclusive lower edge, ft; ``null`` for the bottom band.
    min_ft: float | None = None
    #: Exclusive upper edge, ft; ``null`` for the top band.
    max_ft: float | None = None
    #: The altitude the horizon is computed for (the lower edge, or 3,000 ft).
    reference_ft: float
    #: 4/3-Earth radio horizon, nm; ``null`` when the antenna height is unset.
    horizon_nm: float | None = None
    sectors: list[ReceiverCoverageSector]


class ReceiverCoverageCriteria(_Model):
    """The documented thresholds a finding must meet."""

    share_below: float
    min_samples: int
    min_days: int


class ReceiverCoverageFinding(_Model):
    """A run of adjacent sectors in one band that look obstructed."""

    band: ReceiverCoverageBandKey
    #: The run's first bearing and its exclusive end, degrees true. A run
    #: through North has ``start_deg > end_deg`` (e.g. 350 to 10).
    start_deg: float
    end_deg: float
    #: 16-point compass name of the run's middle bearing.
    compass: str
    max_range_nm: float
    horizon_nm: float
    share_of_horizon: float
    samples: int
    #: The fewest days any sector of the run was heard on.
    days: int
    #: A plain sentence in canonical units, e.g. "NE 40-60° reaches 58 % of
    #: the radio horizon above 25,000 ft — likely obstruction".
    message: str


class ReceiverCoverage(_Model):
    """``GET /api/v1/receiver/coverage`` — coverage by bearing and altitude band.

    Roadmap slice 087 (issue #230). Always three bands of 72 sectors each, in
    band then bucket order; ``findings`` is empty whenever the antenna height
    is unset or nothing has enough evidence.
    """

    window: ReceiverCoverageWindow
    #: First and last receiver-local day the window covers (``YYYY-MM-DD``).
    #: ``from_day`` is ``null`` for ``window=all`` on an install with no data.
    from_day: str | None = None
    to_day: str
    sector_width_deg: float
    #: ``receiver.location.antenna_height_ft`` — above ground level.
    antenna_height_ft: float | None = None
    criteria: ReceiverCoverageCriteria
    bands: list[ReceiverCoverageBand]
    findings: list[ReceiverCoverageFinding] = Field(default_factory=list)


class ReceiverSignalBucket(_Model):
    """One bar of the signal-strength distribution."""

    min_db: float
    max_db: float
    count: int


class ReceiverSignalDistribution(_Model):
    """``GET /api/v1/receiver/signal-distribution`` — SPEC §62.

    Built from per-sighting ``rssi_avg_db`` (slice 052), not raw receiver
    metric samples — see ``flightsite.receiver_metrics``'s module docstring.
    """

    #: The requested window bounds, echoed back; ``null`` means unbounded on
    #: that side (§2.7) — the default when a client omits ``from``/``to``.
    from_ts: IsoTimestamp | None = None
    to_ts: IsoTimestamp | None = None
    bucket_width_db: float
    buckets: list[ReceiverSignalBucket] = Field(default_factory=list)
    sample_count: int
    min_db: float | None = None
    max_db: float | None = None
    avg_db: float | None = None


class ReceiverMaxRangeRecord(_Model):
    """The furthest detection ever — one entry of SPEC §63's lifetime block."""

    nm: float
    at: IsoTimestamp
    bearing_deg: float
    icao: str | None = None


class ReceiverBusiestDay(_Model):
    """The receiver-local day with the greatest message total — SPEC §63."""

    day: str
    message_count: int


class ReceiverFrequentAircraft(_Model):
    """The most-sighted airframe — one entry of SPEC §63's lifetime block."""

    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    registration: str | None = None
    sighting_count: int


class ReceiverCommonRecord(_Model):
    """One "most common X" record — SPEC §63's type/model/operator entries."""

    value: str
    aircraft_count: int


class ReceiverLifetimeStats(_Model):
    """``GET /api/v1/receiver/lifetime`` — SPEC §63, since T0 where possible."""

    #: T0 (SPEC §16); ``null`` on an install that has never persisted an
    #: observation.
    since: IsoTimestamp | None = None
    unique_aircraft: int
    total_sightings: int
    total_positions: int | None = None
    total_messages: int | None = None
    max_range: ReceiverMaxRangeRecord | None = None
    peak_message_rate_per_sec: float | None = None
    peak_position_rate_per_sec: float | None = None
    max_simultaneous_aircraft: int | None = None
    busiest_day: ReceiverBusiestDay | None = None
    most_frequent_aircraft: ReceiverFrequentAircraft | None = None
    common_type: ReceiverCommonRecord | None = None
    common_model: ReceiverCommonRecord | None = None
    common_operator: ReceiverCommonRecord | None = None


#: The overlay's size-class vocabulary — mirrors
#: :data:`flightsite.airports.overlay.AirportSizeClass` exactly; duplicated
#: rather than imported so this module (the published-schema boundary) never
#: has to import the query layer to describe its own response shape.
AirportSizeClassLiteral = Literal["large", "medium", "small", "heliport"]


class AirportPointGeometry(_Model):
    """A GeoJSON ``Point`` geometry: ``[lon, lat]`` in that order (RFC 7946)."""

    type: Literal["Point"] = "Point"
    coordinates: tuple[float, float]


class AirportProperties(_Model):
    """One airport marker's properties — ``GET /api/v1/airports`` (slice 028)."""

    ident: str
    name: str
    size_class: AirportSizeClassLiteral
    iata: str | None = None
    elevation_ft: int | None = None


class AirportFeature(_Model):
    """One airport as a GeoJSON ``Feature`` with a ``Point`` geometry."""

    type: Literal["Feature"] = "Feature"
    geometry: AirportPointGeometry
    properties: AirportProperties


class AirportFeatureCollection(_Model):
    """``GET /api/v1/airports`` — airport markers for the map overlay (slice 028).

    A plain GeoJSON ``FeatureCollection`` rather than the §2.4 ``items``/
    ``total`` envelope: the response is meant to be handed to a map layer as-is,
    and every other overlay this codebase serves (range rings, receiver marker)
    is GeoJSON the frontend consumes the same way.
    """

    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[AirportFeature] = Field(default_factory=list)


class AirspaceFeatureCollection(_Model):
    """``GET /api/v1/airspace`` — the user-supplied airspace overlay (slice 028,
    ``docs/adr/0012-airspace-data-source.md``).

    ``features`` stays loosely typed (plain dicts) rather than a modeled
    ``AirspaceFeature``: FlightSite ships no default airspace data, so the only
    content ever behind this key is whatever GeoJSON a user supplied — geometry
    type and property keys (a ``class`` the frontend styles by, if present, or
    none) are entirely theirs to define.
    :func:`flightsite.airspace.loader.load_airspace` is what constrains the
    *shape* (a validated ``FeatureCollection``, never a half-parsed file); this
    model does not re-impose structure the loader deliberately left open.
    """

    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[dict[str, Any]] = Field(default_factory=list)


# --------------------------------------------------------------- analytics


#: ``docs/API.md`` §3.7's time presets, spelled as the query values.
AnalyticsPresetLiteral = Literal["today", "7d", "30d", "ytd", "t0"]


class AnalyticsWindow(_Model):
    """The window an analytics response was actually computed over.

    Returned on every §3.7 payload rather than left implicit, because a preset
    resolves against the *receiver's* local calendar and its own clock: a
    client that assumed UTC midnights, or that resolved "today" from a browser
    in another zone, would mislabel every chart. ``first_day``/``last_day`` are
    the receiver-local dates the rollup rows were read for.
    """

    preset: AnalyticsPresetLiteral | None = None
    from_: IsoTimestamp = Field(alias="from")
    to: IsoTimestamp
    first_day: str
    last_day: str
    timezone: str

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class AnalyticsDailyRow(_Model):
    """One receiver-local day of the §3.7 ``daily`` series.

    ``busiest_hour`` is ``null`` for the day still in progress: it is
    ``docs/DATA_MODEL.md`` §6.5's finalized closed-day value, and the
    in-progress day's is served on the summary block from slice 033's hourly
    metrics instead.

    The ``receiver_*`` fields are slice 033's activity for the same day (SPEC
    §58's "receiver activity over time"), ``null`` where that slice recorded
    none.

    ``complete`` is ``false`` for a day whose rollup has not been computed
    yet — a young install, or a day the flush pass has not reached — and every
    count it governs is then ``null`` rather than ``0``, so "not computed yet"
    is never rendered as a measured zero (issue #205, finding R3-02).
    ``new_aircraft`` is the exception: it is derived live from
    ``aircraft.first_seen_ms``, so it is a real figure on a pending day too.
    """

    day: str
    complete: bool = False
    unique_aircraft: int | None = None
    new_aircraft: int
    sightings: int | None = None
    interesting: int | None = None
    military: int | None = None
    government: int | None = None
    law_enforcement: int | None = None
    max_range_nm: float | None = None
    busiest_hour: int | None = None
    receiver_messages: int | None = None
    receiver_positions: int | None = None
    receiver_aircraft_max: int | None = None
    receiver_max_range_nm: float | None = None


class AnalyticsDailyResponse(_Model):
    """``GET /api/v1/analytics/daily``."""

    window: AnalyticsWindow
    items: list[AnalyticsDailyRow] = Field(default_factory=list)


class AnalyticsSummary(_Model):
    """SPEC §59's at-a-glance block over the selected window.

    ``complete`` is ``false`` when at least one day of the window has not been
    rolled up yet. Unlike a daily row the totals stay numbers — a total over
    six folded days of seven is a real total — so the flag is what lets a card
    say "as far as we have computed" instead of asserting (issue #205).
    """

    complete: bool = False
    unique_aircraft: int
    new_aircraft: int
    sightings: int
    interesting: int
    military: int
    government: int
    law_enforcement: int
    max_range_nm: float | None = None
    busiest_hour: int | None = None
    #: ``daily_stats`` (a closed day) or ``receiver_metrics_hourly`` (the day
    #: in progress) — ``docs/DATA_MODEL.md`` §6.5's dual source, named so a
    #: client can say where the figure came from.
    busiest_hour_source: str | None = None
    first_sighting_at: IsoTimestamp | None = None
    last_sighting_at: IsoTimestamp | None = None
    #: SPEC §59's "new milestones/records" — activity-feed milestone and
    #: record events (``first_ever_aircraft``, ``new_type``, ``range_record``,
    #: ``receiver_record``, ``milestone``) whose moment falls inside the
    #: window.
    new_milestones: int


class AnalyticsSummaryResponse(_Model):
    """``GET /api/v1/analytics/summary``."""

    window: AnalyticsWindow
    summary: AnalyticsSummary


class AnalyticsAircraftRow(_Model):
    """One airframe in a §3.7 ranking or rarity list."""

    icao: str
    registration: str | None = None
    type: str | None = None
    model: str | None = None
    operator: str | None = None
    #: Registry owner (FAA, where released): the fallback for "who flies it"
    #: when no operator is known (slice 095).
    owner: str | None = None
    operator_group: str | None = None
    classification: str | None = None
    military: bool = False
    government: bool = False
    law_enforcement: bool = False
    #: Sightings inside the window; the lifetime total for a since-T0 window.
    sightings: int
    first_seen_at: IsoTimestamp
    last_seen_at: IsoTimestamp
    max_range_nm: float | None = None


class AnalyticsAircraftResponse(_Model):
    """``GET /api/v1/analytics/top-aircraft``."""

    window: AnalyticsWindow
    items: list[AnalyticsAircraftRow] = Field(default_factory=list)


class AnalyticsGroupRow(_Model):
    """One type designator or operator group in a §3.7 ranking.

    ``key`` is the stable identifier a client filters by (the ICAO type
    designator, or the operator group id as a string); ``label`` is what to
    display. ``description`` is the long form behind a type designator's
    shorthand (``Boeing 737-800`` for ``B738``), derived from the imported
    metadata as the model string most of that type's known airframes carry;
    it is ``null`` when no airframe of the type has a model, and always
    ``null`` for an operator group, whose ``label`` is already readable.
    ``days_seen`` is how many days of the window the group appeared on, and
    is ``0`` for a since-T0 type ranking, which is read from the
    ``type_stats`` totals rather than from daily rows.
    """

    key: str
    label: str | None = None
    description: str | None = None
    sightings: int
    unique_aircraft: int
    days_seen: int
    first_seen_at: IsoTimestamp | None = None
    last_seen_at: IsoTimestamp | None = None


class AnalyticsGroupResponse(_Model):
    """``GET /api/v1/analytics/top-types`` and ``/top-operators``."""

    window: AnalyticsWindow
    items: list[AnalyticsGroupRow] = Field(default_factory=list)


class AnalyticsClassificationResponse(_Model):
    """``GET /api/v1/analytics/classification-activity``."""

    window: AnalyticsWindow
    #: False when a day of the window has not been rolled up yet; the totals
    #: are then over the days that have (issue #205).
    complete: bool = False
    military: int
    government: int
    law_enforcement: int
    interesting: int
    series: list[AnalyticsDailyRow] = Field(default_factory=list)


class AnalyticsRareType(_Model):
    """One locally rare type designator (receiver-relative, since T0)."""

    type: str
    #: The long form behind the designator (slice 097), as on a top-types row.
    description: str | None = None
    unique_aircraft: int
    total_sightings: int
    first_seen_at: IsoTimestamp
    last_seen_at: IsoTimestamp


class AnalyticsHourlyRow(_Model):
    """One UTC-hour bucket of a receiver-local day (slice 097).

    The traffic counts are ``null`` only for an hour that has not begun; the
    receiver figures are ``null`` where no hourly metrics row exists.
    """

    t: IsoTimestamp
    #: The receiver-local hour the bucket begins in, 0-23.
    hour: int = Field(ge=0, le=23)
    sightings: int | None = None
    unique_aircraft: int | None = None
    #: Sightings started in the hour by airframe classification (slice 099).
    military: int | None = None
    government: int | None = None
    law_enforcement: int | None = None
    #: Airframes first ever heard in the hour (slice 099).
    new_aircraft: int | None = None
    messages: int | None = None
    positions: int | None = None
    max_range_nm: float | None = None


class AnalyticsHourlyResponse(_Model):
    """``GET /api/v1/analytics/hourly``."""

    day: str
    timezone: str
    items: list[AnalyticsHourlyRow]


class AnalyticsCountsResponse(_Model):
    """``GET /api/v1/analytics/counts`` — a window's four headline figures."""

    window: AnalyticsWindow
    sightings: int
    unique_aircraft: int
    #: Distinct ICAO type designators among the window's aircraft.
    unique_types: int
    #: Airframes whose first-ever observation fell inside the window.
    new_aircraft: int


class AnalyticsSeenAircraftRow(AnalyticsAircraftRow):
    """One distinct airframe heard in a window (slice 098)."""

    #: True when the airframe's first-ever observation fell inside the
    #: window. Always false over the whole history, where it would be true of
    #: every row.
    new: bool = False


class AnalyticsSeenAircraftResponse(_Model):
    """``GET /api/v1/analytics/aircraft`` — paginated (§2.4)."""

    window: AnalyticsWindow
    items: list[AnalyticsSeenAircraftRow]
    total: int
    limit: int
    offset: int


class AnalyticsSeenTypeRow(_Model):
    """One distinct ICAO type designator heard in a window (slice 098)."""

    type: str
    #: The long form behind the designator, as on a top-types row.
    description: str | None = None
    sightings: int
    unique_aircraft: int
    #: The receiver's first-ever observation of any airframe of the type.
    first_seen_at: IsoTimestamp
    #: The latest sighting start of the type inside the window.
    last_seen_at: IsoTimestamp
    #: True when the receiver had never heard the type before this window.
    new: bool = False


class AnalyticsSeenTypesResponse(_Model):
    """``GET /api/v1/analytics/types`` — paginated (§2.4)."""

    window: AnalyticsWindow
    items: list[AnalyticsSeenTypeRow]
    total: int
    limit: int
    offset: int


class AnalyticsRarityResponse(_Model):
    """``GET /api/v1/analytics/rarity``."""

    window: AnalyticsWindow
    #: Airframes whose first-ever observation fell inside the window.
    never_seen_before: int
    rare_max_sightings: int
    rare_max_type_aircraft: int
    rare_aircraft: list[AnalyticsAircraftRow] = Field(default_factory=list)
    rare_types: list[AnalyticsRareType] = Field(default_factory=list)


# ---------------------------------------------------------------- activity


#: ``docs/API.md`` §3.9 / SPEC §55's event vocabulary, spelled as the query and
#: response values. Deliberately a ``Literal`` on the API surface even though
#: ``activity_events.type`` carries no ``CHECK``: the column stays open so a
#: later slice can add a producer without a migration, while the *published*
#: schema names exactly what a client may receive today. Phase 6's
#: ``alert_triggered`` and ``emergency_squawk`` appear because §3.9 lists them;
#: no producer emits either until slice 039.
ActivityEventTypeLiteral = Literal[
    "alert_triggered",
    "first_ever_aircraft",
    "new_type",
    "range_record",
    "receiver_record",
    "emergency_squawk",
    "receiver_offline",
    "receiver_restored",
    "metadata_updated",
    "milestone",
    "feeder_offline",
    "feeder_restored",
    "self_alert_raised",
    "self_alert_restored",
]


class ActivityEventView(_Model):
    """One activity event — ``docs/API.md`` §3.9, and §4.4's frame body.

    One shape over REST and over the WebSocket, built by one serializer, for
    the same reason :class:`AircraftView` is: the feed's first page and the
    live events appended to it must be one kind of object, or the client ends
    up with two renderers that drift.

    ``payload`` is deliberately open. Each event type carries the facts needed
    to render *that* type — an airframe's identity, a record's value and the
    value it beat, an import's per-source outcome — and modelling ten variants
    as a discriminated union would publish a schema that has to change every
    time a producer learns to say something more. What is guaranteed is the
    envelope: every event has a ``type``, and the ``type`` says how to read the
    ``payload``.
    """

    id: int
    type: ActivityEventTypeLiteral
    severity: AlertSeverityLiteral
    at: IsoTimestamp
    #: The airframe this event is about, or ``null`` for a receiver-wide one.
    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])] | None = None
    #: The sighting this event happened during, where there is one — the link a
    #: feed row opens.
    sighting_id: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ActivityListResponse(_Model):
    """``GET /api/v1/activity`` — the §2.4 paginated list envelope."""

    items: list[ActivityEventView] = Field(default_factory=list)
    #: Always ``null``. Like ``/sightings`` this list grows without bound over a
    #: multi-year install (``docs/DATA_MODEL.md`` §11 retains activity events
    #: indefinitely), so §2.4's allowance to omit an exact filtered count
    #: applies: a client pages until a page comes back short of ``limit``.
    total: int | None = None
    limit: int
    offset: int


class InterestingAircraftResponse(_Model):
    """``GET /api/v1/aircraft/interesting`` — ``docs/API.md`` §3.4.

    The same aircraft object as §3.3, with ``interesting`` guaranteed non-null,
    ordered severity then distance. Not paginated, for the reason
    ``/aircraft/current`` is not: this is a view of the live picture, and a
    truncated one would be a wrong one.
    """

    items: list[AircraftView] = Field(default_factory=list)
    total: int


class AlertMatchRuleRef(_Model):
    """The rule an alert match names — ``null`` for a built-in (SPEC §47)."""

    id: int
    #: ``null`` only if the rule row vanished between the match and this read,
    #: which deleting a rule's matches with the rule makes impossible in
    #: practice.
    name: str | None = None


class AlertMatchView(_Model):
    """One recorded alert match — ``docs/API.md`` §3.9.

    ``reason`` is the text recorded when the match happened, not one recomposed
    from the rule as it stands now: history says what the user was shown.
    """

    id: int
    at: IsoTimestamp
    severity: AlertSeverityLiteral
    reason: str
    icao: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", examples=["ae1463"])]
    sighting_id: int
    #: The airframe as it was known through this match's sighting — SPEC §48
    #: asks a notification to carry "callsign/tail, aircraft type", and the
    #: history is where someone looks when they missed the notification.
    #: ``null`` is §2.7's absence: nothing transmitted a callsign, or no
    #: metadata source has heard of this address.
    callsign: str | None = None
    registration: str | None = None
    aircraft_type: str | None = None
    #: The *sighting's* records, not a snapshot at the instant of the match:
    #: ``alert_matches`` stores no position, and these are the nearest true
    #: answer to "how close, how low was it". On a sighting still open they
    #: keep moving.
    closest_approach_nm: float | None = None
    lowest_altitude_ft: int | None = None
    #: ``null`` for a built-in emergency match, which has no rule.
    rule: AlertMatchRuleRef | None = None
    #: ``null`` for a rule match; a built-in detector's key otherwise.
    builtin_key: str | None = None
    #: Whether at least one FlightSite client actually showed a browser
    #: notification for this match. Asserted by that client after the
    #: ``Notification`` was constructed (issue #104), never by the server on
    #: broadcast.
    notified: bool = False


class AlertMatchListResponse(_Model):
    """``GET /api/v1/alerts/matches`` — the §2.4 paginated list envelope."""

    items: list[AlertMatchView] = Field(default_factory=list)
    #: Always ``null``, for the reason ``/activity`` gives: the history grows
    #: without bound, so §2.4's allowance to omit an exact filtered count
    #: applies and a client pages until a page comes back short.
    total: int | None = None
    limit: int
    offset: int


# --------------------------------------------------------------------------
# Diagnostics — docs/API.md §3.10, SPEC §67 (slice 042)
# --------------------------------------------------------------------------

#: Roll-up health of the whole install and of individual sections. Coarse on
#: purpose: the health area renders one banner from it, and the detail lives in
#: the sections themselves.
DiagnosticsStatusLiteral = Literal["ok", "degraded", "down"]

#: Decoder link state. ``unconfigured`` is the first-run install that has no
#: receiver yet — distinct from ``down``, which is a receiver that should be
#: answering and is not.
DecoderStateLiteral = Literal["unconfigured", "connected", "degraded", "down"]


class DiagnosticsVersions(_Model):
    """SPEC §67: frontend/backend version, plus the schema revision."""

    backend: str
    #: Served from the same image and build as the backend, so it is the same
    #: string rather than a second source that could disagree.
    frontend: str
    api: str
    schema_revision: str | None = None


class DiagnosticsUptime(_Model):
    """SPEC §67: backend uptime, and the decoder's own reported uptime."""

    backend_s: float | None = None
    #: Derived from the monotonic origin the process records; a duration clock
    #: cannot name an instant, so this is a reconstruction, not a measurement.
    started_at: IsoTimestamp | None = None
    decoder_s: float | None = None


class DiagnosticsDecoder(_Model):
    """SPEC §67: decoder connection state."""

    configured: bool
    state: DecoderStateLiteral
    last_success: IsoTimestamp | None = None
    last_failure: IsoTimestamp | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    total_failures: int = 0
    total_successes: int = 0
    next_retry_delay_s: float | None = None
    batches_ingested: int = 0
    updates_ingested: int = 0
    demo_mode: bool = False


class DiagnosticsLive(_Model):
    """SPEC §67: last successful aircraft update, and the current picture."""

    #: The freshest ``last_seen`` in the live picture. ``null`` on an empty
    #: sky, which is a different fact from a broken feed — read it together
    #: with :class:`DiagnosticsDecoder`.
    last_aircraft_update: IsoTimestamp | None = None
    last_aircraft_update_age_s: float | None = None
    total: int = 0
    positioned: int = 0
    non_positioned: int = 0
    stale: int = 0


class DiagnosticsLiveEventSubscriber(_Model):
    """One live-event consumer's shedding and backlog (slice 075).

    ``dropped`` is cumulative for the *name* and survives the consumer
    stopping and resubscribing, so a service that restarted does not appear
    to have a clean record. ``pending``/``capacity`` are the backlog right
    now, and ``overflowed`` is true only while the consumer has an
    unacknowledged gap and is resyncing from a snapshot.
    """

    name: str
    dropped: int = 0
    pending: int = 0
    capacity: int = 0
    overflowed: bool = False


class DiagnosticsLiveEvents(_Model):
    """The live event stream, attributed per consumer (slice 075, issue #185).

    ``dropped`` is the sum of the per-subscriber tallies — the same figure
    ``counters.live_events_dropped`` reports for the process — and
    ``subscribers`` is what says *whose* queue overflowed. Empty on an
    install whose live store has not been built yet.
    """

    published: int = 0
    dropped: int = 0
    subscribers: list[DiagnosticsLiveEventSubscriber] = Field(default_factory=list)


class DiagnosticsQuickCheck(_Model):
    """SPEC §67: database health, as the last retained integrity check."""

    #: ``null`` before maintenance has ever run one.
    healthy: bool | None = None
    checked_at: IsoTimestamp | None = None
    error: str | None = None
    rows: list[str] = Field(default_factory=list)


class DiagnosticsStorage(_Model):
    """SPEC §67: database size and free disk space."""

    database_bytes: int | None = None
    file_bytes: int | None = None
    wal_bytes: int | None = None
    reclaimable_bytes: int | None = None
    reclaimable_ratio: float | None = None
    disk_free_bytes: int | None = None
    page_count: int | None = None
    page_size: int | None = None


class DiagnosticsRowCounts(_Model):
    """SPEC §67: useful row counts.

    A curated set, not the whole schema: the question a user is asking is
    whether their data is accumulating. ``null`` means the count could not be
    read, which is itself worth showing.
    """

    aircraft: int | None = None
    sightings: int | None = None
    sighting_tracks: int | None = None
    activity_events: int | None = None
    alert_matches: int | None = None
    aircraft_metadata: int | None = None
    airports: int | None = None
    receiver_metrics_raw: int | None = None


class DiagnosticsMaintenanceJob(_Model):
    """One maintenance job's last attempt (SPEC §70)."""

    outcome: Literal["ok", "skipped", "failed"]
    started_at: IsoTimestamp | None = None
    duration_ms: int = 0
    detail: dict[str, Any] = Field(default_factory=dict)


class DiagnosticsVacuumRefusal(_Model):
    """Why the guarded ``VACUUM`` last declined to run (SPEC §70).

    ``required_free_bytes`` against ``available_free_bytes`` is the point:
    ``VACUUM`` builds a complete second copy, so the requirement scales with
    the database and on a multi-year history can exceed anything the card will
    ever have free — a refusal that never clears rather than one that clears
    tonight (issue #116).
    """

    reason: str
    required_free_bytes: int = 0
    available_free_bytes: int = 0


class DiagnosticsMaintenance(_Model):
    """Maintenance outcomes surfaced into diagnostics (SPEC §70)."""

    cycles: int = 0
    last_cycle_at: IsoTimestamp | None = None
    healthy: bool | None = None
    running: bool = False
    jobs: dict[str, DiagnosticsMaintenanceJob] = Field(default_factory=dict)
    #: ``None`` when the last evaluation let a ``VACUUM`` run, or before the
    #: job has ever been due.
    vacuum_refusal: DiagnosticsVacuumRefusal | None = None


class DiagnosticsRecovery(_Model):
    """Unclean-shutdown recovery outcome (SPEC §71)."""

    recovered: int = 0
    continued: int = 0
    points_recovered: int = 0
    orphan_checkpoints: int = 0
    orphan_sightings: int = 0
    failed: int = 0
    anomalies: int = 0


class DiagnosticsDatabase(_Model):
    """SPEC §67: database health, size, and row counts."""

    status: DiagnosticsStatusLiteral
    reachable: bool = True
    #: Every read connection stayed busy for the request's checkout bound
    #: (#377). The database is still reachable; ``status`` is ``degraded``.
    busy: bool = False
    quick_check: DiagnosticsQuickCheck = Field(default_factory=DiagnosticsQuickCheck)
    storage: DiagnosticsStorage = Field(default_factory=DiagnosticsStorage)
    row_counts: DiagnosticsRowCounts = Field(default_factory=DiagnosticsRowCounts)
    maintenance: DiagnosticsMaintenance = Field(default_factory=DiagnosticsMaintenance)
    recovery: DiagnosticsRecovery = Field(default_factory=DiagnosticsRecovery)


class DiagnosticsMetadataSource(_Model):
    """One metadata dataset's freshness (SPEC §67 "metadata database age")."""

    source: str
    status: Literal["never_run", "ok", "failed"]
    last_attempt_at: IsoTimestamp | None = None
    last_success_at: IsoTimestamp | None = None
    age_s: float | None = None
    dataset_version: str | None = None
    row_count: int | None = None
    last_error: str | None = None
    running: bool = False


class DiagnosticsMetadata(_Model):
    """SPEC §67: metadata database age, per source and overall."""

    sources: list[DiagnosticsMetadataSource] = Field(default_factory=list)
    #: The most recent successful import across sources — "how old is my
    #: metadata?" as one number.
    newest_success_at: IsoTimestamp | None = None
    age_s: float | None = None


class DiagnosticsNotifications(_Model):
    """SPEC §67: notification status, as far as the backend can know it.

    Browser permission is a client fact no server can observe, so
    ``permission_known_by`` is always ``"client"``: the health page joins this
    with slice 040's notification store to show the granted permission.
    """

    configured_enabled: bool = False
    severities: dict[str, bool] = Field(default_factory=dict)
    permission_known_by: Literal["client"] = "client"


class DiagnosticsEnrichmentBudget(_Model):
    """The day's lookup allowance (``enrichment.daily_lookup_budget``).

    ``limit`` and ``remaining`` are ``null`` on an uncapped install — the
    default — which is not the same as ``0``: one means there is no ceiling,
    the other would mean the ceiling has been reached.
    """

    limit: int | None = None
    used_today: int = 0
    remaining: int | None = None
    #: The next 00:00 UTC, when ``used_today`` returns to zero. The collector
    #: always names an instant; the key is nullable for the same reason every
    #: other one here is (§2.7 — a stable key, never a missing one).
    resets_at: IsoTimestamp | None = None


class DiagnosticsEnrichmentCache(_Model):
    """How the route cache is performing (slice 070)."""

    hits: int = 0
    misses: int = 0
    #: Rows confirmed on enough separate days to be frozen for 30 days.
    learned: int = 0
    #: Expired routes served because neither the offline directory nor the
    #: provider could refresh them — a spent budget, an open circuit, a 429 or
    #: a timeout (slice 071). The sighting keeps last week's route rather than
    #: losing it; a climbing number says something upstream is unavailable.
    stale_served: int = 0
    #: Lookups the offline route directory answered (slice 071). Separate from
    #: ``hits`` on purpose: both cost nothing, but this is the one that says
    #: the imported routes dataset is earning its place — and on an install
    #: with no API key it is the only column that counts a *new* answer,
    #: ``misses`` never moving and ``hits`` recording only the repeat sightings
    #: of what the directory already supplied.
    directory_hits: int = 0


class DiagnosticsEnrichment(_Model):
    """SPEC §67: enrichment failures, plus what the day's credits bought."""

    #: Route lookup is operating — there is a source to consult. Since slice
    #: 071 that is satisfied by the offline route directory alone, so this is
    #: ``true`` on a key-less install with the routes dataset imported.
    enabled: bool = False
    #: The **online** provider's name, or ``null`` where there is none. The
    #: other half of ``enabled``: together they distinguish "enriching from the
    #: local directory only" from "enriching with AeroDataBox as well".
    provider: str | None = None
    running: bool = False
    circuit_open: bool = False
    lookups: int = 0
    dropped: int = 0
    pending: int = 0
    failures: int = 0
    budget: DiagnosticsEnrichmentBudget = Field(default_factory=DiagnosticsEnrichmentBudget)
    cache: DiagnosticsEnrichmentCache = Field(default_factory=DiagnosticsEnrichmentCache)


class DiagnosticsWebSocket(_Model):
    """SPEC §67: WebSocket issues."""

    clients: int = 0
    running: bool = False
    #: Only clients the server had to shed; a clean disconnect is not counted.
    disconnects: int = 0
    #: Live events shed from the **WebSocket broadcaster's own** queue since
    #: slice 075. Before that this carried the process-wide
    #: ``live_events_dropped`` counter, which reported the persistence and
    #: alert queues' drops under this name (issue #185). For the process
    #: total read ``counters.live_events_dropped`` or ``live_events.dropped``;
    #: for the per-consumer breakdown read ``live_events.subscribers``.
    events_dropped: int = 0


# ------------------------------------------------ diagnostics: feeders (077)
#
# Slice 077's diagnostics block, kept apart from the feeder API models
# (``GET /api/v1/feeders``) that live elsewhere in this module: this one is
# counts only, and it is what the Health page's feeders card and the status
# roll-up read.


class DiagnosticsFeeders(_Model):
    """Slice 077: configured feeders by state, and the Docker socket's state.

    ``up + degraded + down + unknown == configured``. Any ``down`` rolls the
    overall ``status`` up to ``degraded``. ``docker_socket`` never carries the
    path (``docs/SECURITY.md`` §9): ``unset`` when the owner has not opted in,
    ``unreachable`` when it is set and the feeder service could not reach it.
    """

    configured: int = 0
    up: int = 0
    degraded: int = 0
    down: int = 0
    unknown: int = 0
    #: Slice 107 (issue #290): feeders that read ``up``/``degraded`` but are
    #: judged to be forwarding nothing — a subset of ``up + degraded``, not a
    #: fifth state. Does not move the overall ``status``.
    not_sending: int = 0
    docker_socket: Literal["available", "unset", "unreachable"] = "unset"


# ---------------------------------------- diagnostics: host SDR watchdog (107)


#: How the optional host SDR watchdog's ``status.json`` read (slice 107).
SdrWatchdogStatusLiteral = Literal[
    "not_installed", "ok", "stale", "unreadable", "unsupported_version"
]


class DiagnosticsSdrWatchdogDongle(_Model):
    """The RTL-SDR dongle as the watchdog last saw it. No device path is published."""

    present: bool | None = None
    reappearances: int | None = None


class DiagnosticsSdrWatchdogDecoder(_Model):
    """The decoder's liveness as the watchdog judges it (samples advancing)."""

    live: bool | None = None
    last_advance_age_s: float | None = None


class DiagnosticsSdrWatchdogAction(_Model):
    """The watchdog's most recent decoder restart (or dry-run of one)."""

    at: IsoTimestamp | None = None
    target: str | None = None
    reason: str | None = None
    attempt: int | None = None
    dry_run: bool | None = None
    ok: bool | None = None


class DiagnosticsSdrWatchdog(_Model):
    """Slice 107 (issue #291): the optional host SDR watchdog (ADR-0018).

    Read from the watchdog's own ``status.json`` through an opt-in read-only
    bind mount; ``not_installed`` whenever the file is absent, which is every
    install that has not opted in. Allowlisted fields only. Never moves the
    overall ``status``.
    """

    status: SdrWatchdogStatusLiteral = "not_installed"
    schema_version: int | None = None
    updated_at: IsoTimestamp | None = None
    age_s: float | None = None
    dry_run: bool | None = None
    #: Slice 105's optional flag: ``false`` until the watchdog has seen the
    #: decoder live once (it will not restart before that); ``null`` when the
    #: watchdog does not publish it.
    armed: bool | None = None
    budget_left: int | None = None
    dongle: DiagnosticsSdrWatchdogDongle | None = None
    decoder: DiagnosticsSdrWatchdogDecoder | None = None
    last_action: DiagnosticsSdrWatchdogAction | None = None


# --------------------------------------------- diagnostics: self-alerts (088)


class DiagnosticsSelfAlertCondition(_Model):
    """One receiver self-alert condition's state (slice 088).

    ``state`` is ``disabled``, ``ok``, ``pending`` (a bad run has begun but not
    yet lasted its minimum), or ``active``; the message-rate condition also
    reports ``learning`` (fewer than two weeks of this hour-of-week) or
    ``quiet`` (a baseline too small to judge) in place of ``ok``.
    """

    enabled: bool = False
    state: Literal["disabled", "ok", "pending", "active", "learning", "quiet"] = "disabled"
    minutes: int | None = None
    share_pct: int | None = None
    #: The hour-of-week median the rate is judged against, msgs/s.
    baseline_msgs_s: float | None = None
    baseline_weeks: int | None = None
    #: ``feeder_offline`` only: how many feeders are down right now.
    count: int | None = None


class DiagnosticsActiveSelfAlert(_Model):
    """One currently raised self-alert, as the Health page lists it."""

    condition: Literal["decoder_down", "message_rate", "feeder_offline"]
    #: When the condition began (not when it was raised).
    since: IsoTimestamp | None = None
    severity: str = "high"
    #: ``feeder_offline`` only: the feeder's entry name and display label.
    subject: str | None = None
    label: str | None = None


class DiagnosticsSelfAlerts(_Model):
    """Slice 088: the receiver self-alert conditions and what is active now."""

    conditions: dict[str, DiagnosticsSelfAlertCondition] = Field(default_factory=dict)
    active: list[DiagnosticsActiveSelfAlert] = Field(default_factory=list)


# ------------------------------------------------- diagnostics: webhook (111)


class DiagnosticsWebhook(_Model):
    """Slice 111: the optional alert webhook's delivery state.

    **Never the URL or the header value** — both are secrets
    (``docs/SECURITY.md`` §3): ``configured`` says only whether a URL is
    stored. ``last_error`` is FlightSite's own short wording (``timeout``,
    ``connection failed``, ``HTTP 503``), never an exception's text. Counters
    are cumulative for the process: ``sent`` and ``failed`` count messages
    (after retries), ``retries`` extra attempts, ``dropped`` messages shed by
    a full queue, ``rate_limited`` aircraft alerts over the hourly cap, and
    ``coalesced`` self-alert messages a flapping condition made redundant.
    """

    enabled: bool = False
    configured: bool = False
    scope: Literal["self_alerts", "all"] | None = None
    running: bool = False
    queued: int = 0
    deferred: int = 0
    sent: int = 0
    failed: int = 0
    retries: int = 0
    dropped: int = 0
    rate_limited: int = 0
    coalesced: int = 0
    last_success_at: IsoTimestamp | None = None
    last_failure_at: IsoTimestamp | None = None
    last_status: int | None = None
    last_error: str | None = None


class DiagnosticsError(_Model):
    """One captured recent error.

    Every string here has already passed the diagnostics redaction boundary
    (``docs/SECURITY.md`` §3), so no field can carry a configured secret.
    """

    at: IsoTimestamp
    category: Literal["ingestion", "database", "enrichment", "websocket", "feeders", "other"]
    event: str
    level: str
    logger: str
    detail: str | None = None


class DiagnosticsResponse(_Model):
    """``GET /api/v1/diagnostics`` — every SPEC §67 item.

    **Never contains secrets** (``docs/API.md`` §3.10, ``docs/SECURITY.md`` §3):
    the payload passes through a whole-tree redaction against the configured
    secret values before serialization, and a test asserts a sentinel key
    cannot appear anywhere in this response.
    """

    generated_at: IsoTimestamp
    status: DiagnosticsStatusLiteral
    ready: bool = False
    subsystems: dict[str, bool] = Field(default_factory=dict)
    versions: DiagnosticsVersions
    uptime: DiagnosticsUptime = Field(default_factory=DiagnosticsUptime)
    decoder: DiagnosticsDecoder
    live: DiagnosticsLive = Field(default_factory=DiagnosticsLive)
    live_events: DiagnosticsLiveEvents = Field(default_factory=DiagnosticsLiveEvents)
    database: DiagnosticsDatabase
    metadata: DiagnosticsMetadata = Field(default_factory=DiagnosticsMetadata)
    notifications: DiagnosticsNotifications = Field(default_factory=DiagnosticsNotifications)
    enrichment: DiagnosticsEnrichment = Field(default_factory=DiagnosticsEnrichment)
    websocket: DiagnosticsWebSocket = Field(default_factory=DiagnosticsWebSocket)
    feeders: DiagnosticsFeeders = Field(default_factory=DiagnosticsFeeders)
    sdr_watchdog: DiagnosticsSdrWatchdog = Field(default_factory=DiagnosticsSdrWatchdog)
    #: ``null`` only from an app built without the monitor (a test harness).
    self_alerts: DiagnosticsSelfAlerts | None = None
    #: ``null`` only from an app built without the webhook service.
    webhook: DiagnosticsWebhook | None = None
    counters: dict[str, int] = Field(default_factory=dict)
    #: Keyed by category; each list is newest-first and bounded.
    recent_errors: dict[str, list[DiagnosticsError]] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# Feeders — docs/API.md §3.12 (slice 077)
# --------------------------------------------------------------------------

#: A feeder's committed state. ``unknown`` is "FlightSite cannot see this"
#: (no Docker socket, a statistics block gone quiet, a link-only entry) and is
#: never a softer ``down``.
FeederStateLiteral = Literal["up", "degraded", "down", "unknown"]

#: Where the state was read from; ``none`` when it could not be read at all.
FeederObservabilityLiteral = Literal["http", "docker", "none"]

#: The probe kinds a configured entry can name.
FeederKindLiteral = Literal[
    "readsb", "piaware", "fr24", "ultrafeeder", "opensky_logs", "docker_health", "link_only"
]

#: Whether the opt-in Docker socket is configured and answering.
DockerSocketLiteral = Literal["available", "unset", "unreachable"]

#: ``GET /api/v1/feeders/{name}/history`` windows.
FeederHistoryWindowLiteral = Literal["24h", "7d", "30d"]


class FeederReceiverUplink(_Model):
    """The receiver's own uplink summary — the tiles atop the Feeders page.

    Every field is independently ``null`` when the decoder does not publish
    it. ``bytes_out_rate_per_s`` is to *all* network connectors together and is
    ``null`` until two polls have been differenced.
    """

    bytes_out_rate_per_s: float | None = None
    messages_per_min: int | None = None
    positions_per_min: int | None = None
    #: Aircraft currently tracked, positioned or not.
    aircraft: int | None = None
    aircraft_with_pos: int | None = None
    #: Aircraft positioned by multilateration results coming back in.
    mlat_inbound: int | None = None
    samples_dropped: int | None = None
    max_range_nm: float | None = None
    gain_db: float | None = None
    signal_db: float | None = None
    noise_db: float | None = None
    uptime_s: float | None = None
    updated_at: IsoTimestamp | None = None


class FeederMlat(_Model):
    """A multilateration client's link to its network."""

    peers: int | None = None
    good_sync_pct: float | None = None
    bad_sync_timeout_s: float | None = None
    last_bad_sync_at: IsoTimestamp | None = None


class FeederAdsbOut(_Model):
    """The ADS-B (Beast) output connection, as the ultrafeeder logs report it."""

    connected: bool | None = None
    since: IsoTimestamp | None = None


#: Why a feeder is judged to be forwarding nothing (slice 107, issue #290).
FeederNotSendingReasonLiteral = Literal["decoder_down", "decoder_silent", "no_data_sent"]


class FeederNotSendingView(_Model):
    """A feeder whose own state is fine but which is forwarding nothing.

    An overlay on ``up``/``degraded``, never on ``down``/``unknown``; ``since``
    is when this run of not sending began.
    """

    reason: FeederNotSendingReasonLiteral
    since: IsoTimestamp | None = None


class FeederView(_Model):
    """One configured feeder — one card on the Feeders page.

    ``stats_link`` says only whether ``GET /api/internal/feeders/{name}/stats-link``
    has somewhere to redirect to; the URL itself is a secret and never appears
    in ``/api/v1``. ``detail`` is kind-specific, scalar-valued and redacted at
    its source (``docs/API.md`` §3.12).
    """

    name: str
    label: str
    kind: str
    state: FeederStateLiteral
    observability: FeederObservabilityLiteral
    since: IsoTimestamp | None = None
    last_polled_at: IsoTimestamp | None = None
    last_success_at: IsoTimestamp | None = None
    last_data_sent_at: IsoTimestamp | None = None
    message: str | None = None
    mlat: FeederMlat | None = None
    adsb_out: FeederAdsbOut | None = None
    detail: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    web_url: str | None = None
    stats_link: bool = False
    #: Slice 107: ``null`` unless the feeder is judged to be forwarding nothing.
    not_sending: FeederNotSendingView | None = None


class FeederLocalPage(_Model):
    """A link to another page hosted beside FlightSite (tar1090, graphs1090, ...)."""

    label: str
    url: str


class FeedersResponse(_Model):
    """``GET /api/v1/feeders`` — every configured feeder's current status."""

    generated_at: IsoTimestamp
    poll_interval_s: float
    docker_socket: DockerSocketLiteral
    receiver: FeederReceiverUplink | None = None
    feeders: list[FeederView] = Field(default_factory=list)
    local_pages: list[FeederLocalPage] = Field(default_factory=list)


class FeederEpisodeView(_Model):
    """One span of one state; ``ended_at`` is ``null`` for the current one."""

    state: FeederStateLiteral
    started_at: IsoTimestamp
    ended_at: IsoTimestamp | None = None


class FeederSampleView(_Model):
    """One stored reading: the state and the kind's numeric chart series."""

    t: IsoTimestamp
    state: FeederStateLiteral
    metrics: dict[str, float | int | None] = Field(default_factory=dict)


class FeederHistoryResponse(_Model):
    """``GET /api/v1/feeders/{name}/history`` — episodes, samples, availability.

    ``availability_pct`` is the share of the *observed* window spent ``up`` or
    ``degraded``; ``unknown`` time is excluded rather than counted against the
    feeder, and the value is ``null`` when nothing in the window was observed.
    """

    episodes: list[FeederEpisodeView] = Field(default_factory=list)
    samples: list[FeederSampleView] = Field(default_factory=list)
    availability_pct: float | None = None


__all__ = [
    "ActivityEventTypeLiteral",
    "ActivityEventView",
    "ActivityListResponse",
    "AircraftDetail",
    "AircraftHistoryListResponse",
    "AircraftHistoryRow",
    "AircraftSortKey",
    "AircraftView",
    "AirportFeature",
    "AirportFeatureCollection",
    "AirportPointGeometry",
    "AirportProperties",
    "AirportSizeClassLiteral",
    "AirspaceFeatureCollection",
    "AlertMatchListResponse",
    "AlertMatchRuleRef",
    "AlertMatchView",
    "AlertSeverityLiteral",
    "AnalyticsAircraftResponse",
    "AnalyticsAircraftRow",
    "AnalyticsClassificationResponse",
    "AnalyticsCountsResponse",
    "AnalyticsDailyResponse",
    "AnalyticsDailyRow",
    "AnalyticsGroupResponse",
    "AnalyticsGroupRow",
    "AnalyticsHourlyResponse",
    "AnalyticsHourlyRow",
    "AnalyticsPresetLiteral",
    "AnalyticsRareType",
    "AnalyticsRarityResponse",
    "AnalyticsSeenAircraftResponse",
    "AnalyticsSeenAircraftRow",
    "AnalyticsSeenTypeRow",
    "AnalyticsSeenTypesResponse",
    "AnalyticsSummary",
    "AnalyticsSummaryResponse",
    "AnalyticsWindow",
    "Classification",
    "ClosureReasonLiteral",
    "CurrentAircraftResponse",
    "DecoderStateLiteral",
    "DiagnosticsActiveSelfAlert",
    "DiagnosticsDatabase",
    "DiagnosticsDecoder",
    "DiagnosticsEnrichment",
    "DiagnosticsEnrichmentBudget",
    "DiagnosticsEnrichmentCache",
    "DiagnosticsError",
    "DiagnosticsFeeders",
    "DiagnosticsLive",
    "DiagnosticsLiveEventSubscriber",
    "DiagnosticsLiveEvents",
    "DiagnosticsMaintenance",
    "DiagnosticsMaintenanceJob",
    "DiagnosticsMetadata",
    "DiagnosticsMetadataSource",
    "DiagnosticsNotifications",
    "DiagnosticsQuickCheck",
    "DiagnosticsRecovery",
    "DiagnosticsResponse",
    "DiagnosticsRowCounts",
    "DiagnosticsSelfAlertCondition",
    "DiagnosticsSelfAlerts",
    "DiagnosticsStatusLiteral",
    "DiagnosticsStorage",
    "DiagnosticsUptime",
    "DiagnosticsVacuumRefusal",
    "DiagnosticsVersions",
    "DiagnosticsWebSocket",
    "DiagnosticsWebhook",
    "DockerSocketLiteral",
    "FeederAdsbOut",
    "FeederEpisodeView",
    "FeederHistoryResponse",
    "FeederHistoryWindowLiteral",
    "FeederKindLiteral",
    "FeederLocalPage",
    "FeederMlat",
    "FeederObservabilityLiteral",
    "FeederReceiverUplink",
    "FeederSampleView",
    "FeederStateLiteral",
    "FeederView",
    "FeedersResponse",
    "GeoPosition",
    "InterestingAircraftResponse",
    "InterestingMatch",
    "IsoTimestamp",
    "LifetimeRecord",
    "NearestAirportView",
    "OverheadPassRow",
    "OverheadResponse",
    "PositionSourceLiteral",
    "ReceiverBearingSector",
    "ReceiverBusiestDay",
    "ReceiverCommonRecord",
    "ReceiverCoverage",
    "ReceiverCoverageBand",
    "ReceiverCoverageBandKey",
    "ReceiverCoverageCriteria",
    "ReceiverCoverageFinding",
    "ReceiverCoverageSector",
    "ReceiverCoverageWindow",
    "ReceiverFrequentAircraft",
    "ReceiverHealthLiteral",
    "ReceiverInfo",
    "ReceiverLifetimeStats",
    "ReceiverMaxRangeRecord",
    "ReceiverMetricSeries",
    "ReceiverRangeByBearing",
    "ReceiverScorecard",
    "ReceiverSeriesMetric",
    "ReceiverSeriesPoint",
    "ReceiverSeriesResolution",
    "ReceiverSignalBucket",
    "ReceiverSignalDistribution",
    "ReceptionStats",
    "RouteView",
    "SeenAircraftSortKey",
    "SeenTypeSortKey",
    "SightingDetail",
    "SightingEventTypeLiteral",
    "SightingEventView",
    "SightingListResponse",
    "SightingPathPoint",
    "SightingRecords",
    "SightingRow",
    "SightingSortKey",
    "SortOrder",
]
