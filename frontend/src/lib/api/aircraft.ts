/**
 * Typed client for the Aircraft page's endpoints — `GET /api/v1/aircraft`
 * and `GET /api/v1/aircraft/{icao}` (`docs/API.md` §3.5, roadmap slice 029).
 *
 * These are the one corner of `/api/v1` (docs/API.md §2.5) this frontend
 * talks to directly rather than through the WebSocket-fed live store, so
 * this module — unlike `lib/api/client.ts`'s `apiFetch`, which parses the
 * unversioned internal API's `{"detail": ...}` error body — parses the
 * external API's `{"error": {"code", "message", "detail"}}` envelope.
 */
import {
  keepPreviousData,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";

import { fetchOrNetworkError } from "@/lib/api/client";
import type { Classification } from "@/lib/api/live";
import {
  LIBRARY_DEFAULT_RETRY,
  retryUnlessOverBudget,
} from "@/lib/api/queryBudget";

/** §3.5's documented sort keys. */
export type AircraftSortKey =
  | "registration"
  | "icao"
  | "type"
  | "operator"
  | "classification"
  | "first_seen"
  | "last_seen"
  | "sighting_count"
  | "closest_approach_nm"
  | "max_range_nm";

export type SortOrder = "asc" | "desc";

/** SPEC §53's lifetime record block. */
export interface LifetimeRecord {
  first_seen: string;
  last_seen: string;
  sighting_count: number;
  /** Total observed time across every sighting, **including** one still in
   * progress. It used to sum closed sightings only — a storage detail that
   * reached the screen as "Cumulative observed time 0s" for an aircraft that
   * had been overhead for sixteen minutes (review R2-02). */
  cumulative_duration_s: number;
  /** How much of {@link LifetimeRecord.cumulative_duration_s} is still
   * accruing, in seconds; `null` when no sighting is open. */
  open_sighting_elapsed_s: number | null;
  closest_approach_nm: number | null;
  max_range_nm: number | null;
  lowest_altitude_ft: number | null;
  highest_altitude_ft: number | null;
}

/** One row of the Aircraft page (SPEC §56). Field names mirror
 * `LiveAircraft` where the same fact appears, so both feed
 * `IdentityMetadataSection` without reshaping. */
export interface AircraftListRow {
  icao: string;
  registration: string | null;
  aircraft_type: string | null;
  model: string | null;
  operator: string | null;
  operator_group: string | null;
  classification: Classification | null;
  /** The last ADS-B emitter category the airframe transmitted (slice 086);
   * absent from a backend older than that slice. */
  emitter_category?: string | null;
  first_seen: string;
  last_seen: string;
  sighting_count: number;
  closest_approach_nm: number | null;
  max_range_nm: number | null;
  provenance: Record<string, string>;
}

export interface AircraftListResponse {
  items: AircraftListRow[];
  /** May be `null` (§2.4 allows omitting/approximating it); this endpoint
   * currently always returns an exact count. */
  total: number | null;
  limit: number;
  offset: number;
}

/** `GET /api/v1/aircraft/{icao}` — identity, metadata, classification and
 * the lifetime block for one airframe, live or not. */
export interface AircraftDetail {
  icao: string;
  registration: string | null;
  aircraft_type: string | null;
  model: string | null;
  manufacture_year: number | null;
  operator: string | null;
  operator_group: string | null;
  owner: string | null;
  classification: Classification | null;
  /** The last ADS-B emitter category the airframe transmitted (slice 086). */
  emitter_category?: string | null;
  /** Unique airframes of `aircraft_type` this receiver has recorded, this one
   * included (SPEC §44). `null` when the type is unknown, or while the server
   * has not yet counted this airframe (issue #380): never a false `0`. */
  type_count?: number | null;
  /** Whether this airframe is in the live picture right now. */
  live: boolean;
  lifetime: LifetimeRecord;
  provenance: Record<string, string>;
}

interface ApiV1ErrorBody {
  error?: { code?: string; message?: string; detail?: unknown };
}

/** Thrown for any non-2xx response from `/api/v1`. `code` is the §2.5
 * machine-readable slug (`"not_found"`, `"validation_error"`, …), `null`
 * when the response did not carry the documented envelope at all. */
export class ApiV1Error extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, body: ApiV1ErrorBody | undefined) {
    super(body?.error?.message ?? `Request failed with status ${status}`);
    this.name = "ApiV1Error";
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
    throw new ApiV1Error(response.status, body);
  }
  return (await response.json()) as T;
}

export interface AircraftListParams {
  limit: number;
  offset: number;
  sort: AircraftSortKey;
  order: SortOrder;
  classification?: string;
  operatorGroup?: string;
  type?: string;
  /** Case-insensitive prefix over ICAO, registration, most recent callsign,
   * type and operator (`docs/API.md` §3.5, slice 083). */
  q?: string | undefined;
}

function listPath(params: AircraftListParams): string {
  const query = new URLSearchParams({
    limit: String(params.limit),
    offset: String(params.offset),
    sort: params.sort,
    order: params.order,
  });
  if (params.classification !== undefined) {
    query.set("classification", params.classification);
  }
  if (params.operatorGroup !== undefined) {
    query.set("operator_group", params.operatorGroup);
  }
  if (params.type !== undefined) {
    query.set("type", params.type);
  }
  if (params.q !== undefined) {
    query.set("q", params.q);
  }
  return `/api/v1/aircraft?${query.toString()}`;
}

export function getAircraftList(
  params: AircraftListParams,
): Promise<AircraftListResponse> {
  return apiV1Fetch<AircraftListResponse>(listPath(params));
}

export function getAircraftDetail(icao: string): Promise<AircraftDetail> {
  return apiV1Fetch<AircraftDetail>(
    `/api/v1/aircraft/${encodeURIComponent(icao)}`,
  );
}

/** Query key namespace shared by both hooks below, so a detail fetch (e.g.
 * after a row click) can share cache identity with the list it came from. */
export const aircraftQueryKeys = {
  list: (params: AircraftListParams) => ["aircraft", "list", params] as const,
  detail: (icao: string) => ["aircraft", "detail", icao] as const,
};

/**
 * Per-query refresh policy (review R2-03).
 *
 * Polling is opt-in at the call site rather than a default here, and never a
 * `lib/queryClient.ts` default: the same hook is a window onto a growing
 * table on `/aircraft` page 1 and a one-off read behind a detail view the
 * user opened deliberately, and only the caller knows which it is. What is
 * *not* optional is `refetchOnWindowFocus` — returning to a tab is the one
 * moment a stale history page is guaranteed to be looked at.
 */
export interface RefreshOptions {
  /** Poll interval in milliseconds, or `false` (the default) for no poll.
   * Never runs while the tab is hidden (`refetchIntervalInBackground: false`),
   * so a forgotten tab costs a Pi nothing. */
  refetchInterval?: number | false;
}

/** {@link useAircraftListQuery}'s options: the refresh policy, plus the one
 * exception to "always refetch on focus" — the Aircraft page's slow-response
 * pause (slices 110 and 122), when a refocus would re-run a request already
 * known to be slow. */
export interface AircraftListQueryOptions extends RefreshOptions {
  /** Defaults to `true`. */
  refetchOnWindowFocus?: boolean;
}

/** One page of the Aircraft page's table. `placeholderData: keepPreviousData`
 * keeps the previous page's rows on screen while the next page loads, so
 * sorting/paging never flashes to an empty table. */
export function useAircraftListQuery(
  params: AircraftListParams,
  options: AircraftListQueryOptions = {},
): UseQueryResult<AircraftListResponse> {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: aircraftQueryKeys.list(params),
    queryFn: () => getAircraftList(params),
    placeholderData: keepPreviousData,
    refetchInterval: options.refetchInterval ?? false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: options.refetchOnWindowFocus ?? true,
    // The client's own retry policy, except for a budget abort (slice 122):
    // the same request would only fail the same way again.
    retry: retryUnlessOverBudget(
      queryClient.getDefaultOptions().queries?.retry ?? LIBRARY_DEFAULT_RETRY,
    ),
  });
}

/** One aircraft's full detail. `enabled: false` when `icao` is absent so a
 * route rendered without one (never expected, but TypeScript-visible) does
 * not fire a request that can only 422.
 *
 * `refetchInterval` here means *while the airframe is live*: a historical
 * airframe's lifetime block cannot move until it is sighted again, so a poll
 * against it would only ever return the bytes it already has. The condition
 * is enforced here rather than at the call site because only this hook can
 * see the payload that answers it. */
export function useAircraftDetailQuery(
  icao: string | undefined,
  options: RefreshOptions = {},
): UseQueryResult<AircraftDetail> {
  const interval = options.refetchInterval ?? false;
  return useQuery({
    queryKey: aircraftQueryKeys.detail(icao ?? ""),
    queryFn: () => getAircraftDetail(icao as string),
    enabled: icao !== undefined,
    refetchInterval: (query) =>
      interval !== false && query.state.data?.live === true ? interval : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    retry: (failureCount, error) =>
      // A 404 is a real answer ("never sighted"), not a transient failure —
      // retrying it would just show a spinner for three round trips before
      // reaching the same not-found state.
      !(error instanceof ApiV1Error && error.status === 404) &&
      failureCount < 2,
    // A short, fixed delay rather than TanStack Query's default exponential
    // backoff: a genuinely transient failure on a detail page a person is
    // actively looking at should settle in well under a second, not climb
    // toward a 30s ceiling.
    retryDelay: 100,
  });
}
