/**
 * Typed client for the Analytics endpoints — `GET /api/v1/analytics/*`
 * (`docs/API.md` §3.7, roadmap slice 031/032/036). All seven §3.7 endpoints
 * are covered here; `/analytics/summary` (SPEC §59) is roadmap slice 036's —
 * the Live Map's "Today at a glance" widget in `features/today/`.
 *
 * Every endpoint takes the same window parameters and echoes back the
 * `AnalyticsWindow` it actually resolved (§3.7: presets resolve against the
 * *receiver's* local calendar, never the browser's), so every response type
 * here carries a `window` field the caller renders rather than re-derives.
 *
 * Reuses the `{"error": {...}}` envelope pattern `lib/api/sightings.ts`
 * established for `/api/v1` — duplicated rather than imported so this module
 * stays a self-contained read of one small file, the same call every other
 * `/api/v1` client in this directory makes.
 */
import {
  keepPreviousData,
  useQuery,
  type UseQueryResult,
} from "@tanstack/react-query";

import { fetchOrNetworkError } from "@/lib/api/client";
import { retryUnlessOverBudget } from "@/lib/api/queryBudget";

/** §3.7's time presets, spelled as the query values. */
export type AnalyticsPreset = "today" | "7d" | "30d" | "ytd" | "t0";

export const ANALYTICS_PRESETS: readonly AnalyticsPreset[] = [
  "today",
  "7d",
  "30d",
  "ytd",
  "t0",
];

/** The window an analytics response was actually computed over — echoed on
 * every §3.7 payload. `first_day`/`last_day` are receiver-local calendar
 * dates (`YYYY-MM-DD`). */
export interface AnalyticsWindow {
  preset: AnalyticsPreset | null;
  from: string;
  to: string;
  first_day: string;
  last_day: string;
  timezone: string;
}

/** One receiver-local day of the §3.7 `daily` series. `receiver_*` fields are
 * slice 033's joined activity for the same day, `null` where that slice
 * recorded none.
 *
 * `complete` (R3-02/A1) is `false` for a day whose rollup has not been
 * computed yet — every field below except `day` and `new_aircraft` (always
 * live-derived, never null) is then `null`, meaning "not computed yet", not
 * "counted zero". Once `complete` is `true`, `null` reverts to its original,
 * narrower meaning for the couple of fields that could always carry one
 * (`max_range_nm` with no positioned sighting that day, `busiest_hour`
 * before any traffic) — a real zero is a real zero. */
export interface AnalyticsDailyRow {
  day: string;
  complete: boolean;
  unique_aircraft: number | null;
  new_aircraft: number;
  sightings: number | null;
  interesting: number | null;
  military: number | null;
  government: number | null;
  law_enforcement: number | null;
  max_range_nm: number | null;
  busiest_hour: number | null;
  receiver_messages: number | null;
  receiver_positions: number | null;
  receiver_aircraft_max: number | null;
  receiver_max_range_nm: number | null;
}

export interface AnalyticsDailyResponse {
  window: AnalyticsWindow;
  items: AnalyticsDailyRow[];
}

/** One airframe in a §3.7 ranking or rarity list. `classification` is a
 * short mission-category slug (e.g. `"military_transport"`), not the full
 * `Classification` block the live/history APIs return. */
export interface AnalyticsAircraftRow {
  icao: string;
  registration: string | null;
  type: string | null;
  model: string | null;
  operator: string | null;
  /** Registry owner (FAA, where released) — the fallback for "who flies it"
   * when no operator is known (slice 095). Optional so a payload recorded
   * before the field existed (the visual-test HAR) still parses. */
  owner?: string | null;
  operator_group: string | null;
  classification: string | null;
  military: boolean;
  government: boolean;
  law_enforcement: boolean;
  /** Sightings inside the window; the lifetime total for a since-T0 window. */
  sightings: number;
  first_seen_at: string;
  last_seen_at: string;
  max_range_nm: number | null;
}

export interface AnalyticsAircraftResponse {
  window: AnalyticsWindow;
  items: AnalyticsAircraftRow[];
}

/** One type designator or operator group in a §3.7 ranking. `key` is the
 * stable identifier, `label` what to display, and `description` the long
 * form behind a type designator's shorthand ("Boeing 737-800" for B738) —
 * `null` when the metadata has none, and always `null` for an operator
 * group (slice 074). */
export interface AnalyticsGroupRow {
  key: string;
  label: string | null;
  description: string | null;
  sightings: number;
  unique_aircraft: number;
  days_seen: number;
  first_seen_at: string | null;
  last_seen_at: string | null;
}

export interface AnalyticsGroupResponse {
  window: AnalyticsWindow;
  items: AnalyticsGroupRow[];
}

export interface AnalyticsClassificationResponse {
  window: AnalyticsWindow;
  military: number;
  government: number;
  law_enforcement: number;
  interesting: number;
  /** `false` when the window includes a day whose rollup is not computed
   * yet (R3-02/A1) — the totals above are summed over whatever `series`
   * rows are `complete`, so they may be an undercount while this is
   * `false`. */
  complete: boolean;
  series: AnalyticsDailyRow[];
}

/** One locally rare type designator (receiver-relative, since T0). */
export interface AnalyticsRareType {
  type: string;
  /** The long form behind the designator, as on a top-types row (slice
   * 097). Optional so a payload recorded before the field existed still
   * parses. */
  description?: string | null;
  unique_aircraft: number;
  total_sightings: number;
  first_seen_at: string;
  last_seen_at: string;
}

/** One UTC-hour bucket of a receiver-local day (`GET
 * /api/v1/analytics/hourly`, slice 097). The traffic counts are `null` only
 * for an hour that has not begun — a zero is a measurement; the receiver
 * figures are `null` where no hourly metrics row exists. */
export interface AnalyticsHourlyRow {
  /** UTC instant the bucket begins. */
  t: string;
  /** The receiver-local hour the bucket begins in, 0–23. A fall-back day
   * names one hour twice; a spring-forward day skips one. */
  hour: number;
  /** Sightings that started in the hour — the day's buckets sum to its
   * sighting count. */
  sightings: number | null;
  /** Distinct aircraft heard during the hour. Not additive across hours. */
  unique_aircraft: number | null;
  /** Sightings started in the hour by the airframe's classification — the
   * per-hour form of the daily row's figures (slice 099). Optional so a
   * payload recorded before the fields existed still parses. */
  military?: number | null;
  government?: number | null;
  law_enforcement?: number | null;
  /** Aircraft first ever heard in the hour (slice 099). */
  new_aircraft?: number | null;
  messages: number | null;
  positions: number | null;
  max_range_nm: number | null;
}

export interface AnalyticsHourlyResponse {
  /** Receiver-local `YYYY-MM-DD`. */
  day: string;
  timezone: string;
  items: AnalyticsHourlyRow[];
}

/** A window's four headline figures, counted live (`GET
 * /api/v1/analytics/counts`, slice 098). */
export interface AnalyticsCountsResponse {
  window: AnalyticsWindow;
  sightings: number;
  unique_aircraft: number;
  /** Distinct ICAO type designators among the window's aircraft. */
  unique_types: number;
  /** Aircraft whose first-ever observation fell inside the window. */
  new_aircraft: number;
}

/** One distinct aircraft heard in a window: the ranking row plus whether the
 * receiver had never heard it before the window. */
export interface AnalyticsSeenAircraftRow extends AnalyticsAircraftRow {
  new: boolean;
}

export interface AnalyticsSeenAircraftResponse {
  window: AnalyticsWindow;
  items: AnalyticsSeenAircraftRow[];
  total: number;
  limit: number;
  offset: number;
}

/** One distinct ICAO type designator heard in a window. */
export interface AnalyticsSeenTypeRow {
  type: string;
  description: string | null;
  sightings: number;
  unique_aircraft: number;
  /** The receiver's first-ever observation of the type. */
  first_seen_at: string;
  /** The latest sighting start of the type inside the window. */
  last_seen_at: string;
  /** True when the receiver had never heard the type before the window. */
  new: boolean;
}

export interface AnalyticsSeenTypesResponse {
  window: AnalyticsWindow;
  items: AnalyticsSeenTypeRow[];
  total: number;
  limit: number;
  offset: number;
}

export interface AnalyticsRarityResponse {
  window: AnalyticsWindow;
  /** Airframes whose first-ever observation fell inside the window. */
  never_seen_before: number;
  rare_max_sightings: number;
  rare_max_type_aircraft: number;
  rare_aircraft: AnalyticsAircraftRow[];
  rare_types: AnalyticsRareType[];
}

/** SPEC §59's at-a-glance block. Every key here is always present — `null`
 * only where a figure genuinely has nothing to report (`max_range_nm` with
 * no positioned sighting yet, `busiest_hour` before any traffic) — so a
 * client never has to guess whether a stat has "not started counting" versus
 * "counted zero". `interesting` is real and live today, but reads `0` on
 * every install until roadmap slice 038's alert engine starts setting
 * `sightings.max_alert_severity` — the key itself never disappears. */
export interface AnalyticsSummary {
  unique_aircraft: number;
  new_aircraft: number;
  sightings: number;
  interesting: number;
  military: number;
  government: number;
  law_enforcement: number;
  max_range_nm: number | null;
  busiest_hour: number | null;
  /** `"daily_stats"` for a closed day's finalized value, or
   * `"receiver_metrics_hourly"` for the in-progress day (`docs/DATA_MODEL.md`
   * §6.5's dual source) — `null` only alongside a `null` `busiest_hour`. */
  busiest_hour_source: "daily_stats" | "receiver_metrics_hourly" | null;
  first_sighting_at: string | null;
  last_sighting_at: string | null;
  /** SPEC §59's "new milestones/records": `activity_events` rows of type
   * `first_ever_aircraft`, `new_type`, `range_record`, `receiver_record` or
   * `milestone` whose moment falls inside the window. */
  new_milestones: number;
  /** `false` when the window includes a day whose rollup is not computed
   * yet (R3-02/A1) — every total above still stays a number (never `null`),
   * this is only the caveat that one may be an undercount. */
  complete: boolean;
}

export interface AnalyticsSummaryResponse {
  window: AnalyticsWindow;
  summary: AnalyticsSummary;
}

interface ApiV1ErrorBody {
  error?: { code?: string; message?: string; detail?: unknown };
}

/** Thrown for any non-2xx response. `code` is the §2.5 machine-readable
 * slug, `null` when the response did not carry the documented envelope. */
export class AnalyticsApiError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, body: ApiV1ErrorBody | undefined) {
    super(body?.error?.message ?? `Request failed with status ${status}`);
    this.name = "AnalyticsApiError";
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
    throw new AnalyticsApiError(response.status, body);
  }
  return (await response.json()) as T;
}

/** Every §3.7 endpoint takes the same `preset` (and an optional `limit` for
 * the ranking endpoints). This slice only ever drives the presets, never an
 * explicit `from`/`to` range — that stays available to a future comparison
 * feature (out of scope here, roadmap slice 032). */
export interface AnalyticsWindowParams {
  preset: AnalyticsPreset;
}

export interface AnalyticsTopParams extends AnalyticsWindowParams {
  limit?: number;
}

export interface AnalyticsRarityParams extends AnalyticsTopParams {
  maxSightings?: number;
}

function windowQuery(params: AnalyticsWindowParams): URLSearchParams {
  return new URLSearchParams({ preset: params.preset });
}

function topQuery(params: AnalyticsTopParams): URLSearchParams {
  const search = windowQuery(params);
  if (params.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  return search;
}

export function getAnalyticsSummary(
  params: AnalyticsWindowParams,
): Promise<AnalyticsSummaryResponse> {
  return apiV1Fetch<AnalyticsSummaryResponse>(
    `/api/v1/analytics/summary?${windowQuery(params).toString()}`,
  );
}

export function getAnalyticsDaily(
  params: AnalyticsWindowParams,
): Promise<AnalyticsDailyResponse> {
  return apiV1Fetch<AnalyticsDailyResponse>(
    `/api/v1/analytics/daily?${windowQuery(params).toString()}`,
  );
}

/** Sort keys of the distinct-aircraft list (slice 100). The text keys order
 * by what a row displays; unknown values sort last either way. */
export type SeenAircraftSortKey =
  | "sightings"
  | "registration"
  | "type"
  | "operator"
  | "first_seen"
  | "last_seen";

/** Sort keys of the distinct-type list; `type` is the designator. */
export type SeenTypeSortKey =
  "sightings" | "type" | "aircraft" | "first_seen" | "last_seen";

/** A page of one of the "what the window held" lists (slice 098). */
export interface AnalyticsPageParams extends AnalyticsWindowParams {
  limit: number;
  offset: number;
  order?: "asc" | "desc" | undefined;
}

export interface AnalyticsSeenAircraftParams extends AnalyticsPageParams {
  /** Restrict to one ICAO type designator. */
  type?: string | undefined;
  sort?: SeenAircraftSortKey | undefined;
}

export interface AnalyticsSeenTypesParams extends AnalyticsPageParams {
  sort?: SeenTypeSortKey | undefined;
}

function pageQuery(
  params: AnalyticsPageParams & { sort?: string | undefined },
): URLSearchParams {
  const search = windowQuery(params);
  search.set("limit", String(params.limit));
  search.set("offset", String(params.offset));
  if (params.sort !== undefined) {
    search.set("sort", params.sort);
  }
  if (params.order !== undefined) {
    search.set("order", params.order);
  }
  return search;
}

export function getAnalyticsCounts(
  params: AnalyticsWindowParams,
): Promise<AnalyticsCountsResponse> {
  return apiV1Fetch<AnalyticsCountsResponse>(
    `/api/v1/analytics/counts?${windowQuery(params).toString()}`,
  );
}

export function getAnalyticsSeenAircraft(
  params: AnalyticsSeenAircraftParams,
): Promise<AnalyticsSeenAircraftResponse> {
  const search = pageQuery(params);
  if (params.type !== undefined) {
    search.set("type", params.type);
  }
  return apiV1Fetch<AnalyticsSeenAircraftResponse>(
    `/api/v1/analytics/aircraft?${search.toString()}`,
  );
}

export function getAnalyticsSeenTypes(
  params: AnalyticsSeenTypesParams,
): Promise<AnalyticsSeenTypesResponse> {
  return apiV1Fetch<AnalyticsSeenTypesResponse>(
    `/api/v1/analytics/types?${pageQuery(params).toString()}`,
  );
}

/** One receiver-local day, hour by hour. `day` is `YYYY-MM-DD`. */
export function getAnalyticsHourly(
  day: string,
): Promise<AnalyticsHourlyResponse> {
  return apiV1Fetch<AnalyticsHourlyResponse>(
    `/api/v1/analytics/hourly?${new URLSearchParams({ day }).toString()}`,
  );
}

export function getAnalyticsClassificationActivity(
  params: AnalyticsWindowParams,
): Promise<AnalyticsClassificationResponse> {
  return apiV1Fetch<AnalyticsClassificationResponse>(
    `/api/v1/analytics/classification-activity?${windowQuery(params).toString()}`,
  );
}

export function getAnalyticsTopAircraft(
  params: AnalyticsTopParams,
): Promise<AnalyticsAircraftResponse> {
  return apiV1Fetch<AnalyticsAircraftResponse>(
    `/api/v1/analytics/top-aircraft?${topQuery(params).toString()}`,
  );
}

export function getAnalyticsTopTypes(
  params: AnalyticsTopParams,
): Promise<AnalyticsGroupResponse> {
  return apiV1Fetch<AnalyticsGroupResponse>(
    `/api/v1/analytics/top-types?${topQuery(params).toString()}`,
  );
}

export function getAnalyticsTopOperators(
  params: AnalyticsTopParams,
): Promise<AnalyticsGroupResponse> {
  return apiV1Fetch<AnalyticsGroupResponse>(
    `/api/v1/analytics/top-operators?${topQuery(params).toString()}`,
  );
}

export function getAnalyticsRarity(
  params: AnalyticsRarityParams,
): Promise<AnalyticsRarityResponse> {
  const search = topQuery(params);
  if (params.maxSightings !== undefined) {
    search.set("max_sightings", String(params.maxSightings));
  }
  return apiV1Fetch<AnalyticsRarityResponse>(
    `/api/v1/analytics/rarity?${search.toString()}`,
  );
}

export const analyticsQueryKeys = {
  /** `localDate` (the receiver-local `YYYY-MM-DD` "today") is part of the
   * key so a day rollover — computed client-side by
   * `features/today/lib/localDay.ts` against the receiver's zone — forces a
   * fresh fetch instead of serving yesterday's cached figures past midnight,
   * the same way `params` already forces one on a preset change. */
  summary: (params: AnalyticsWindowParams, localDate: string) =>
    ["analytics", "summary", params, localDate] as const,
  daily: (params: AnalyticsWindowParams) =>
    ["analytics", "daily", params] as const,
  hourly: (day: string | undefined) => ["analytics", "hourly", day] as const,
  counts: (params: AnalyticsWindowParams) =>
    ["analytics", "counts", params] as const,
  seenAircraft: (params: AnalyticsSeenAircraftParams) =>
    ["analytics", "aircraft", params] as const,
  seenTypes: (params: AnalyticsSeenTypesParams) =>
    ["analytics", "types", params] as const,
  classification: (params: AnalyticsWindowParams) =>
    ["analytics", "classification-activity", params] as const,
  topAircraft: (params: AnalyticsTopParams) =>
    ["analytics", "top-aircraft", params] as const,
  topTypes: (params: AnalyticsTopParams) =>
    ["analytics", "top-types", params] as const,
  topOperators: (params: AnalyticsTopParams) =>
    ["analytics", "top-operators", params] as const,
  rarity: (params: AnalyticsRarityParams) =>
    ["analytics", "rarity", params] as const,
};

/** How often an Analytics card re-asks its endpoint while the page is open
 * (R3-06) — nothing on this page polled at all before, so a tab left open
 * overnight (or simply across a receiver-local midnight, since every window
 * here is resolved against the *receiver's* calendar) kept showing the
 * figures it had on load, forever. */
export const ANALYTICS_REFETCH_INTERVAL_MS = 60_000;

/** Applied to every Analytics query below (R3-05/R3-06): the app-wide
 * default of `retry: 1`, no focus refetch and no polling (`lib/queryClient.ts`)
 * means a card that caught one transient 500 never asked again, and a card
 * that loaded fine never asked again either. `retry: 3` with a short, fixed
 * delay — the same `useAircraftDetailQuery` (`lib/api/aircraft.ts`) call,
 * rather than TanStack Query's default exponential backoff climbing toward a
 * 30 s ceiling: a card on a page someone has open should settle in well
 * under a second. `refetchOnWindowFocus: true` gives a returning user a free
 * extra chance beyond `refetchInterval`. */
const RESILIENT_QUERY_OPTIONS = {
  retry: 3,
  retryDelay: 250,
  refetchOnWindowFocus: true,
  refetchInterval: ANALYTICS_REFETCH_INTERVAL_MS,
} as const;

/** `staleTime`/`refetchOnWindowFocus`/`refetchInterval` are overridden past
 * the app-wide defaults (`lib/queryClient.ts`'s 30 s, no focus refetch, no
 * interval — never changed here): the Live Map's "Today at a glance" card is
 * meant to look current whether or not a user does anything at all. It is a
 * floating card left on screen for hours at a time, not a page visited once
 * and read, so `refetchInterval` polls every 60 s on its own rather than
 * only on mount or a window-focus round-trip — the same 60 s `staleTime`
 * already used, so a focus-triggered refetch and the interval's own tick
 * never race each other into two requests back to back. */
export function useAnalyticsSummaryQuery(
  params: AnalyticsWindowParams,
  localDate: string,
): UseQueryResult<AnalyticsSummaryResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.summary(params, localDate),
    queryFn: () => getAnalyticsSummary(params),
    staleTime: 60_000,
    ...RESILIENT_QUERY_OPTIONS,
    refetchInterval: 60_000,
  });
}

export function useAnalyticsDailyQuery(
  params: AnalyticsWindowParams,
): UseQueryResult<AnalyticsDailyResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.daily(params),
    queryFn: () => getAnalyticsDaily(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}

/** Options for the Sightings page's queries: it refreshes on the list
 * pages' cadence, and only while the first page is showing. */
/** The two seen lists keep {@link RESILIENT_QUERY_OPTIONS}'s three retries,
 * except for a budget abort (slice 122): the server stopped a request that
 * would only run past its budget again. */
const SEEN_LIST_RETRY = {
  retry: retryUnlessOverBudget(RESILIENT_QUERY_OPTIONS.retry),
} as const;

export interface AnalyticsListQueryOptions {
  enabled?: boolean;
  refetchInterval?: number | false;
  /** `false` while the page's slow-response pause holds (slice 110). */
  refetchOnWindowFocus?: boolean;
}

export function useAnalyticsCountsQuery(
  params: AnalyticsWindowParams,
  options: AnalyticsListQueryOptions = {},
): UseQueryResult<AnalyticsCountsResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.counts(params),
    queryFn: () => getAnalyticsCounts(params),
    ...RESILIENT_QUERY_OPTIONS,
    ...options,
  });
}

/** One page of the window's distinct aircraft. `placeholderData` keeps the
 * previous page on screen while the next loads, as the list pages do. */
export function useAnalyticsSeenAircraftQuery(
  params: AnalyticsSeenAircraftParams,
  options: AnalyticsListQueryOptions = {},
): UseQueryResult<AnalyticsSeenAircraftResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.seenAircraft(params),
    queryFn: () => getAnalyticsSeenAircraft(params),
    placeholderData: keepPreviousData,
    ...RESILIENT_QUERY_OPTIONS,
    ...SEEN_LIST_RETRY,
    ...options,
  });
}

/** One page of the window's distinct types. */
export function useAnalyticsSeenTypesQuery(
  params: AnalyticsSeenTypesParams,
  options: AnalyticsListQueryOptions = {},
): UseQueryResult<AnalyticsSeenTypesResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.seenTypes(params),
    queryFn: () => getAnalyticsSeenTypes(params),
    placeholderData: keepPreviousData,
    ...RESILIENT_QUERY_OPTIONS,
    ...SEEN_LIST_RETRY,
    ...options,
  });
}

/** The hourly breakdown of one receiver-local day. Disabled until a day is
 * known — the page only asks for it when its window is a single day. */
export function useAnalyticsHourlyQuery(
  day: string | undefined,
): UseQueryResult<AnalyticsHourlyResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.hourly(day),
    queryFn: () => getAnalyticsHourly(day ?? ""),
    enabled: day !== undefined,
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function useAnalyticsClassificationActivityQuery(
  params: AnalyticsWindowParams,
): UseQueryResult<AnalyticsClassificationResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.classification(params),
    queryFn: () => getAnalyticsClassificationActivity(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function useAnalyticsTopAircraftQuery(
  params: AnalyticsTopParams,
): UseQueryResult<AnalyticsAircraftResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.topAircraft(params),
    queryFn: () => getAnalyticsTopAircraft(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function useAnalyticsTopTypesQuery(
  params: AnalyticsTopParams,
): UseQueryResult<AnalyticsGroupResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.topTypes(params),
    queryFn: () => getAnalyticsTopTypes(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function useAnalyticsTopOperatorsQuery(
  params: AnalyticsTopParams,
): UseQueryResult<AnalyticsGroupResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.topOperators(params),
    queryFn: () => getAnalyticsTopOperators(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}

export function useAnalyticsRarityQuery(
  params: AnalyticsRarityParams,
): UseQueryResult<AnalyticsRarityResponse> {
  return useQuery({
    queryKey: analyticsQueryKeys.rarity(params),
    queryFn: () => getAnalyticsRarity(params),
    ...RESILIENT_QUERY_OPTIONS,
  });
}
