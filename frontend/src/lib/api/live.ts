/**
 * TypeScript shapes for the live `/api/v1` payloads (`docs/API.md` §3.2/§3.3).
 *
 * These mirror `backend/src/flightsite/api/schemas.py` exactly, including the
 * metadata keys that are present-and-`null` until slices 021–024 fill them in:
 * §2.7 makes `null` the representation of "unknown" and §6 promises the key set
 * only grows, so the frontend codes against the full object now and needs no
 * change when values start arriving.
 *
 * The same object is served by `GET /api/v1/aircraft/current` and carried by
 * every WebSocket `snapshot` / `delta` frame — one shape, one type.
 */

import { fetchOrNetworkError } from "@/lib/api/client";

/** §2.8 / SPEC §21. `none` means tracked without a valid position (Mode S
 * only), which is a first-class live entry rather than an error. */
export type PositionSource = "adsb" | "mlat" | "none" | "other";

/** §2.8's decoder emergency-state vocabulary (slice 086): the ADS-B
 * emergency/priority status, broadcast independently of the squawk. "No
 * emergency" is `null`, not a member. */
export type DecoderEmergency =
  "general" | "lifeguard" | "minfuel" | "nordo" | "unlawful" | "downed";

/** Lifecycle state of a live record; `stale` aircraft fade rather than vanish. */
export type AircraftState = "live" | "stale";

/** A WGS-84 surface position in decimal degrees. */
export interface GeoPosition {
  lat: number;
  lon: number;
}

/** Military / government / law-enforcement classification (slice 024).
 * `icon_category` is the metadata-driven icon hint the icon resolver will
 * consume once that slice populates it; it is `null` on every live payload
 * this slice can receive. */
export interface Classification {
  military: boolean;
  government: boolean;
  law_enforcement: boolean;
  mission: string | null;
  icon_category: string | null;
  confidence: string | null;
}

/** Origin and destination of the flight — `docs/API.md` §2.6, filled by
 * route enrichment (slice 026) and attributed in `provenance.route`.
 *
 * Never `null` as a whole: both keys are always present and either may be
 * `null` on its own, so the panel renders `Unknown` without having to tell an
 * absent block from a block of nulls (§2.7). External data only — local
 * arrival/departure inference is a separate field, kept distinct on purpose
 * (SPEC §41). */
export interface RouteInfo {
  origin: string | null;
  destination: string | null;
  /** The airport's name, resolved locally from the airports metadata table
   * (slice 070). `null` whenever the ident is `null` or is not one this
   * install knows, and **absent entirely** from a payload produced by a
   * backend older than slice 070 — hence optional here, and normalised to
   * `null` at every render site. */
  origin_name?: string | null;
  destination_name?: string | null;
}

/** Locally inferred flight phase relative to a nearby field (slice 027).
 * `docs/DATA_MODEL.md` §2.3's `inferred_phase` vocabulary. The panel renders
 * these as *likely arriving* / *likely departing* and labels them inferred —
 * SPEC §41 requires the hedge, and it belongs in the wording, not the value. */
export type InferredPhase = "arriving" | "departing";

/** Nearest-airport context — `docs/API.md` §3.3, SPEC §41.
 *
 * Nullable **as a whole**, unlike {@link RouteInfo}. A route is a thing every
 * flight has whether or not FlightSite knows it, so an object of nulls is the
 * honest shape there; a nearest airport is something most aircraft genuinely
 * do not have — at cruise there is no nearest field in any useful sense — and
 * an object of nulls would imply the question was asked and came back empty.
 *
 * Everything here is a local heuristic, attributed `heuristic` under
 * `provenance.nearest_airport`, and it is a different field from `route` on
 * purpose: what FlightSite guessed and what somebody told it stay apart. */
export interface NearestAirportInfo {
  ident: string;
  name: string;
  distance_nm: number;
  /** `null` whenever the kinematics were ambiguous — which is most of the
   * time, including whenever the aircraft is on the ground. */
  phase: InferredPhase | null;
}

/** An active alert match (slice 038); `null` when nothing matches. */
export interface InterestingMatch {
  severity: "info" | "interesting" | "high" | "critical";
  reasons: string[];
}

/** One live aircraft — `docs/API.md` §3.3. */
export interface LiveAircraft {
  icao: string;
  callsign: string | null;
  registration: string | null;

  position: GeoPosition | null;
  position_source: PositionSource;
  altitude_ft: number | null;
  ground_speed_kt: number | null;
  track_deg: number | null;
  vertical_rate_fpm: number | null;
  squawk: string | null;
  emergency: "7500" | "7600" | "7700" | null;
  /** The decoder's emergency state (slice 086) — separate from `emergency`,
   * which only ever restates the squawk. Optional because a backend older
   * than slice 086 does not send it; read it as `?? null`. */
  decoder_emergency?: DecoderEmergency | null;
  /** ADS-B emitter category, `"A0"`–`"D7"` (slice 086). Optional for the
   * same reason as `decoder_emergency`. */
  emitter_category?: string | null;
  /** Autopilot-selected altitude in feet — MCP/FCU, else FMS (slice 086). */
  selected_altitude_ft?: number | null;
  on_ground: boolean | null;

  distance_nm: number | null;
  bearing_deg: number | null;
  rssi_db: number | null;
  message_count: number | null;
  seen_s: number | null;
  seen_pos_s: number | null;

  last_seen: string;
  state: AircraftState;
  sighting_id: number | null;

  aircraft_type: string | null;
  model: string | null;
  /** Year of manufacture from resolved metadata; `null` when unknown (slice 109). */
  manufacture_year: number | null;
  operator: string | null;
  operator_group: string | null;
  classification: Classification | null;
  route: RouteInfo;
  /** `null` whenever there is nothing to say — see {@link NearestAirportInfo}. */
  nearest_airport: NearestAirportInfo | null;
  interesting: InterestingMatch | null;
  /** Watchlist names this aircraft currently matches (SPEC §42, slice 037).
   * Always an array, `[]` when nothing matches — never absent, the same
   * always-present/empty-when-none shape §2.7's null pattern takes for a
   * list rather than a scalar field. */
  watchlists: string[];

  /** §2.6: keys name fields, values name the source. A field with no entry is
   * decoder-direct. */
  provenance: Record<string, string>;
}

/** `docs/API.md` §2.4's list envelope as `/aircraft/current` returns it:
 * `items` and `total` only, because the live picture is not paginated (a
 * truncated one would be a wrong one). */
export interface CurrentAircraftResponse {
  items: LiveAircraft[];
  total: number;
}

export const CURRENT_AIRCRAFT_PATH = "/api/v1/aircraft/current";

/**
 * The whole live picture over REST — the fallback for when the socket is
 * down (issue R1-03).
 *
 * It answers with exactly the objects the socket's `snapshot` carries, so a
 * client that has lost the stream can keep a true picture instead of an
 * empty one. Deliberately a plain function rather than a TanStack Query
 * hook: its caller is `features/live/useLiveConnection`, which polls it on
 * its own schedule only while the connection is down and stops the moment a
 * snapshot lands — a cadence no query cache should be second-guessing, and
 * one that must not be shared with any other consumer.
 */
export async function getCurrentAircraft(): Promise<LiveAircraft[]> {
  const response = await fetchOrNetworkError(CURRENT_AIRCRAFT_PATH);
  if (!response.ok) {
    throw new Error(`Request failed with status ${response.status}`);
  }
  const body = (await response.json()) as CurrentAircraftResponse;
  return Array.isArray(body.items) ? body.items : [];
}

/** Non-secret receiver identity and configuration — `docs/API.md` §3.2. */
export interface ReceiverInfo {
  site_name: string | null;
  latitude: number | null;
  longitude: number | null;
  antenna_height_ft: number | null;
  timezone: string;
  units: "aviation" | "metric";
  display_radius_nm: number;
  alert_radius_nm: number | null;
  demo_mode: boolean;
  t0: string | null;
}
