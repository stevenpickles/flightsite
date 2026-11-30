/**
 * `503 query_budget_exceeded` (slice 122, ADR-0020, `docs/API.md` §2.5).
 *
 * Four `/api/v1` list endpoints (`/sightings`, `/aircraft`,
 * `/analytics/aircraft`, `/analytics/types`) stop a request that runs past
 * the server's read-statement budget and answer with this code. It is not
 * transient: the same request over the same history fails the same way, so
 * the hooks that fetch those lists never retry it, and the pages pause their
 * auto-refresh and say what to change instead.
 *
 * Read from `error.code` on the v1 error classes (`SightingsApiError`,
 * `ApiV1Error`, `AnalyticsApiError`), all of which carry `status` and
 * `code`. The message text is never inspected.
 */

export const QUERY_BUDGET_EXCEEDED = "query_budget_exceeded";

/** True when `error` is the budget abort, from any of the v1 clients. */
export function isQueryBudgetExceeded(error: unknown): boolean {
  if (!(error instanceof Error)) {
    return false;
  }
  const { status, code } = error as { status?: unknown; code?: unknown };
  return status === 503 && code === QUERY_BUDGET_EXCEEDED;
}

/** TanStack Query's `retry` option, in the three forms it accepts. */
export type RetryPolicy =
  boolean | number | ((failureCount: number, error: Error) => boolean);

/** A `retry` predicate that never retries the budget abort and otherwise
 * follows `otherwise`: a count, a boolean, or another predicate. The two
 * list hooks pass the client's own default here, so "the app-wide policy,
 * except for this one error" stays true whatever that default is. */
export function retryUnlessOverBudget(
  otherwise: RetryPolicy,
): (failureCount: number, error: Error) => boolean {
  return (failureCount, error) => {
    if (isQueryBudgetExceeded(error)) {
      return false;
    }
    if (typeof otherwise === "function") {
      return otherwise(failureCount, error);
    }
    if (typeof otherwise === "boolean") {
      return otherwise;
    }
    return failureCount < otherwise;
  };
}

/** TanStack Query's own default when a client sets no `retry`. */
export const LIBRARY_DEFAULT_RETRY = 3;
