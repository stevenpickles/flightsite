/**
 * Typed client for the Receiver stats endpoints — `docs/API.md` §3.8
 * (roadmap slice 034): scorecard, time-series, range-by-bearing,
 * signal-distribution, lifetime.
 *
 * Reuses the `ApiV1Error`/`apiV1Fetch` pattern `lib/api/sightings.ts`
 * established for the external `/api/v1` surface's `{"error": {...}}`
 * envelope (§2.5) — duplicated rather than imported, the same call that
 * module itself makes relative to `aircraft.ts`.
 */
import {
  keepPreviousData,
  useQuery,
  type UseQueryResult,
} from "@tanstack/react-query";

import { fetchOrNetworkError } from "@/lib/api/client";

/** `docs/API.md` §3.8's receiver-health summary — deliberately coarse; full
 * diagnostics is roadmap slice 042's scope. */
export type ReceiverHealth = "ok" | "no_stats" | "unknown" | "demo";

export interface ReceiverScorecard {
  current_visible: number;
  current_positioned: number;
  messages_per_sec: number | null;
  positions_per_sec: number | null;
  max_range_today_nm: number | null;
  max_range_ever_nm: number | null;
  unique_aircraft_today: number;
  unique_aircraft_since_t0: number;
  decoder_uptime_s: number | null;
  flightsite_uptime_s: number;
  health: ReceiverHealth;
}

/** SPEC §62's v1 chart catalog, minus the two endpoints with their own shape
 * (range-by-bearing, signal-distribution). */
export type ReceiverSeriesMetric =
  | "messages_per_sec"
  | "positions_per_sec"
  | "aircraft_count"
  | "max_range_nm"
  | "messages_total"
  | "positions_total"
  | "unique_aircraft";

export type ReceiverSeriesResolution = "high" | "hourly" | "daily";

export interface ReceiverSeriesPoint {
  t: string;
  value: number | null;
}

export interface ReceiverMetricSeries {
  metric: ReceiverSeriesMetric;
  resolution: ReceiverSeriesResolution;
  points: ReceiverSeriesPoint[];
}

export interface ReceiverBearingSector {
  /** Sector midpoint, degrees true. 0 is North, increasing clockwise. */
  bearing_deg: number;
  max_range_nm: number | null;
  at: string | null;
  icao: string | null;
}

export interface ReceiverRangeByBearing {
  sector_width_deg: number;
  today: ReceiverBearingSector[];
  ever: ReceiverBearingSector[];
}

/** `GET /api/v1/receiver/coverage`'s window (roadmap slice 087): whole
 * receiver-local days ending today, or every stored day. */
export type ReceiverCoverageWindow = "7d" | "30d" | "90d" | "all";

/** The three altitude bands, by barometric altitude. */
export type ReceiverCoverageBandKey = "below_10k" | "10k_25k" | "above_25k";

export interface ReceiverCoverageSector {
  /** Sector midpoint, degrees true. 0 is North, increasing clockwise. */
  bearing_deg: number;
  /** `null` when nothing in the band was heard here in the window — never 0. */
  max_range_nm: number | null;
  at: string | null;
  icao: string | null;
  samples: number;
  days: number;
  /** `max_range_nm / horizon_nm`; `null` when either is unknown. Not clamped. */
  share_of_horizon: number | null;
}

export interface ReceiverCoverageBand {
  key: ReceiverCoverageBandKey;
  label: string;
  min_ft: number | null;
  max_ft: number | null;
  reference_ft: number;
  /** 4/3-Earth radio horizon; `null` while the antenna height is unset. */
  horizon_nm: number | null;
  sectors: ReceiverCoverageSector[];
}

export interface ReceiverCoverageFinding {
  band: ReceiverCoverageBandKey;
  start_deg: number;
  end_deg: number;
  compass: string;
  max_range_nm: number;
  horizon_nm: number;
  share_of_horizon: number;
  samples: number;
  days: number;
  /** Canonical-units sentence; the page composes its own units-aware one. */
  message: string;
}

export interface ReceiverCoverage {
  window: ReceiverCoverageWindow;
  from_day: string | null;
  to_day: string;
  sector_width_deg: number;
  /** Above ground level. `null` when not configured. */
  antenna_height_ft: number | null;
  criteria: { share_below: number; min_samples: number; min_days: number };
  bands: ReceiverCoverageBand[];
  findings: ReceiverCoverageFinding[];
}

export interface ReceiverSignalBucket {
  min_db: number;
  max_db: number;
  count: number;
}

export interface ReceiverSignalDistribution {
  from_ts: string | null;
  to_ts: string | null;
  bucket_width_db: number;
  buckets: ReceiverSignalBucket[];
  sample_count: number;
  min_db: number | null;
  max_db: number | null;
  avg_db: number | null;
}

export interface ReceiverMaxRangeRecord {
  nm: number;
  at: string;
  bearing_deg: number;
  icao: string | null;
}

export interface ReceiverBusiestDay {
  day: string;
  message_count: number;
}

export interface ReceiverFrequentAircraft {
  icao: string;
  registration: string | null;
  sighting_count: number;
}

export interface ReceiverCommonRecord {
  value: string;
  aircraft_count: number;
}

export interface ReceiverLifetimeStats {
  since: string | null;
  unique_aircraft: number;
  total_sightings: number;
  total_positions: number | null;
  total_messages: number | null;
  max_range: ReceiverMaxRangeRecord | null;
  peak_message_rate_per_sec: number | null;
  peak_position_rate_per_sec: number | null;
  max_simultaneous_aircraft: number | null;
  busiest_day: ReceiverBusiestDay | null;
  most_frequent_aircraft: ReceiverFrequentAircraft | null;
  common_type: ReceiverCommonRecord | null;
  common_model: ReceiverCommonRecord | null;
  common_operator: ReceiverCommonRecord | null;
}

interface ApiV1ErrorBody {
  error?: { code?: string; message?: string; detail?: unknown };
}

/** Thrown for any non-2xx response. `code` is the §2.5 machine-readable
 * slug, `null` when the response did not carry the documented envelope. */
export class ReceiverStatsApiError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, body: ApiV1ErrorBody | undefined) {
    super(body?.error?.message ?? `Request failed with status ${status}`);
    this.name = "ReceiverStatsApiError";
    this.status = status;
    this.code = body?.error?.code ?? null;
  }
}

async function apiV1Fetch<T>(path: string): Promise<T> {
  const response = await fetchOrNetworkError(path);
  if (!response.ok) {
    let body: ApiV1ErrorBody | undefined;
    try {
      body = (await response.json()) as ApiV1ErrorBody;
    } catch {
      body = undefined;
    }
    throw new ReceiverStatsApiError(response.status, body);
  }
  return (await response.json()) as T;
}

/** How often a Receiver chart re-asks its endpoint while the page is open
 * (R3-06) — none of these polled at all before, so a tab left open kept
 * showing the figures it had on load, forever. Faster than the Analytics
 * page's 60 s (`lib/api/analytics.ts`): these are the receiver's own
 * near-real-time coverage/rate charts, not day-bucketed rollups. */
export const RECEIVER_CHART_REFETCH_INTERVAL_MS = 30_000;

/** Applied to every Receiver-stats query below except the scorecard, which
 * sets its own faster `refetchInterval` (R3-05): the app-wide default of
 * `retry: 1`, no focus refetch and no polling (`lib/queryClient.ts`) meant a
 * chart that caught one transient 500 never asked again, and a chart that
 * loaded fine never asked again either. `retry: 3` with a short, fixed delay
 * — the same `useAircraftDetailQuery` (`lib/api/aircraft.ts`) call, rather
 * than TanStack Query's default exponential backoff climbing toward a 30 s
 * ceiling: a chart on a page someone has open should settle in well under a
 * second. `refetchOnWindowFocus: true` gives a returning user a free extra
 * chance beyond `refetchInterval`. */
const RESILIENT_QUERY_OPTIONS = {
  retry: 3,
  retryDelay: 250,
  refetchOnWindowFocus: true,
  refetchInterval: RECEIVER_CHART_REFETCH_INTERVAL_MS,
} as const;

/** How often the scorecard is re-polled while the page is visible — short
 * enough that "current visible"/"messages per sec" reads as live without a
 * WebSocket subscription of its own. Set after the spread below so it wins
 * over `RESILIENT_QUERY_OPTIONS`'s slower chart-cadence default. */
export const SCORECARD_POLL_MS = 5_000;

export function getReceiverScorecard(): Promise<ReceiverScorecard> {
  return apiV1Fetch<ReceiverScorecard>("/api/v1/receiver/scorecard");
}

export function useReceiverScorecardQuery(): UseQueryResult<ReceiverScorecard> {
  return useQuery({
    queryKey: ["receiver", "scorecard"],
    queryFn: getReceiverScorecard,
    ...RESILIENT_QUERY_OPTIONS,
    refetchInterval: SCORECARD_POLL_MS,
  });
}

export interface ReceiverMetricSeriesParams {
  metric: ReceiverSeriesMetric;
  resolution: ReceiverSeriesResolution;
  /** Full ISO instant. Omit for the endpoint's resolution-sized default lookback. */
  from?: string;
  to?: string;
}

function seriesQuery(params: ReceiverMetricSeriesParams): string {
  const search = new URLSearchParams({
    metric: params.metric,
    resolution: params.resolution,
  });
  if (params.from !== undefined) {
    search.set("from", params.from);
  }
  if (params.to !== undefined) {
    search.set("to", params.to);
  }
  return search.toString();
}

export function getReceiverMetricSeries(
  params: ReceiverMetricSeriesParams,
): Promise<ReceiverMetricSeries> {
  return apiV1Fetch<ReceiverMetricSeries>(
    `/api/v1/receiver/metrics?${seriesQuery(params)}`,
  );
}

export interface ReceiverMetricSeriesQueryOptions {
  /** `false` skips fetching — for `ReceiverSeriesChart`'s "high" fallback
   * (R3-02/A1), only fetched once the primary "hourly" query has resolved
   * to an empty series. Defaults to `true`. */
  enabled?: boolean;
}

export function useReceiverMetricSeriesQuery(
  params: ReceiverMetricSeriesParams,
  options: ReceiverMetricSeriesQueryOptions = {},
): UseQueryResult<ReceiverMetricSeries> {
  return useQuery({
    queryKey: ["receiver", "metrics", params],
    queryFn: () => getReceiverMetricSeries(params),
    enabled: options.enabled ?? true,
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function getReceiverRangeByBearing(): Promise<ReceiverRangeByBearing> {
  return apiV1Fetch<ReceiverRangeByBearing>(
    "/api/v1/receiver/range-by-bearing",
  );
}

export function useReceiverRangeByBearingQuery(): UseQueryResult<ReceiverRangeByBearing> {
  return useQuery({
    queryKey: ["receiver", "range-by-bearing"],
    queryFn: getReceiverRangeByBearing,
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function getReceiverCoverage(
  window: ReceiverCoverageWindow,
): Promise<ReceiverCoverage> {
  return apiV1Fetch<ReceiverCoverage>(
    `/api/v1/receiver/coverage?window=${window}`,
  );
}

/** Coverage by bearing and altitude band (roadmap slice 087). Built from
 * daily rollups, so it is polled at the shared chart cadence like every
 * other Receiver chart rather than any faster. */
export function useReceiverCoverageQuery(
  window: ReceiverCoverageWindow,
): UseQueryResult<ReceiverCoverage> {
  return useQuery({
    queryKey: ["receiver", "coverage", window],
    queryFn: () => getReceiverCoverage(window),
    // A window switch keeps the previous answer on screen until the new one
    // lands, rather than collapsing the card to "Loading…" and back.
    placeholderData: keepPreviousData,
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export interface ReceiverSignalDistributionParams {
  from?: string;
  to?: string;
  bucketWidthDb?: number;
}

function signalQuery(params: ReceiverSignalDistributionParams): string {
  const search = new URLSearchParams();
  if (params.from !== undefined) {
    search.set("from", params.from);
  }
  if (params.to !== undefined) {
    search.set("to", params.to);
  }
  if (params.bucketWidthDb !== undefined) {
    search.set("bucket_width_db", String(params.bucketWidthDb));
  }
  return search.toString();
}

export function getReceiverSignalDistribution(
  params: ReceiverSignalDistributionParams = {},
): Promise<ReceiverSignalDistribution> {
  const search = signalQuery(params);
  const path = search
    ? `/api/v1/receiver/signal-distribution?${search}`
    : "/api/v1/receiver/signal-distribution";
  return apiV1Fetch<ReceiverSignalDistribution>(path);
}

export function useReceiverSignalDistributionQuery(
  params: ReceiverSignalDistributionParams = {},
): UseQueryResult<ReceiverSignalDistribution> {
  return useQuery({
    queryKey: ["receiver", "signal-distribution", params],
    queryFn: () => getReceiverSignalDistribution(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function getReceiverLifetimeStats(): Promise<ReceiverLifetimeStats> {
  return apiV1Fetch<ReceiverLifetimeStats>("/api/v1/receiver/lifetime");
}

export function useReceiverLifetimeStatsQuery(): UseQueryResult<ReceiverLifetimeStats> {
  return useQuery({
    queryKey: ["receiver", "lifetime"],
    queryFn: getReceiverLifetimeStats,
    ...RESILIENT_QUERY_OPTIONS,
  });
}
