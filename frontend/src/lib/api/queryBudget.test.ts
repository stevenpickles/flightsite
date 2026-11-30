/**
 * The budget abort (`503 query_budget_exceeded`, slice 122) is never
 * retried by the four list hooks, while every other failure keeps the retry
 * policy the hook had before.
 */
import { QueryClient } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiV1Error, useAircraftListQuery } from "@/lib/api/aircraft";
import {
  AnalyticsApiError,
  useAnalyticsSeenAircraftQuery,
  useAnalyticsSeenTypesQuery,
} from "@/lib/api/analytics";
import {
  QUERY_BUDGET_EXCEEDED,
  isQueryBudgetExceeded,
  retryUnlessOverBudget,
} from "@/lib/api/queryBudget";
import { SightingsApiError, useSightingListQuery } from "@/lib/api/sightings";
import { createQueryWrapper } from "@/test/queryWrapper";

afterEach(() => {
  vi.unstubAllGlobals();
});

const budgetBody = {
  error: {
    code: QUERY_BUDGET_EXCEEDED,
    message: "This list took too long to build and was stopped.",
    detail: null,
  },
};

const internalBody = {
  error: { code: "internal_error", message: "boom", detail: null },
};

describe("isQueryBudgetExceeded", () => {
  it("recognises the abort from every v1 client by status and code", () => {
    expect(isQueryBudgetExceeded(new SightingsApiError(503, budgetBody))).toBe(
      true,
    );
    expect(isQueryBudgetExceeded(new ApiV1Error(503, budgetBody))).toBe(true);
    expect(isQueryBudgetExceeded(new AnalyticsApiError(503, budgetBody))).toBe(
      true,
    );
  });

  it("reads the code, not the message", () => {
    const sameWords = {
      error: {
        code: "unavailable",
        message: budgetBody.error.message,
        detail: null,
      },
    };
    expect(isQueryBudgetExceeded(new SightingsApiError(503, sameWords))).toBe(
      false,
    );
  });

  it("is false for another status, a missing envelope, or a non-error", () => {
    expect(isQueryBudgetExceeded(new SightingsApiError(500, budgetBody))).toBe(
      false,
    );
    expect(isQueryBudgetExceeded(new SightingsApiError(503, undefined))).toBe(
      false,
    );
    expect(isQueryBudgetExceeded(new Error("query_budget_exceeded"))).toBe(
      false,
    );
    expect(isQueryBudgetExceeded(null)).toBe(false);
  });
});

describe("retryUnlessOverBudget", () => {
  const overBudget = new SightingsApiError(503, budgetBody);
  const other = new SightingsApiError(500, internalBody);

  it("never retries the budget abort, whatever the fallback", () => {
    expect(retryUnlessOverBudget(3)(0, overBudget)).toBe(false);
    expect(retryUnlessOverBudget(true)(0, overBudget)).toBe(false);
    expect(retryUnlessOverBudget(() => true)(0, overBudget)).toBe(false);
  });

  it("follows the fallback for anything else", () => {
    expect(retryUnlessOverBudget(1)(0, other)).toBe(true);
    expect(retryUnlessOverBudget(1)(1, other)).toBe(false);
    expect(retryUnlessOverBudget(false)(0, other)).toBe(false);
    expect(retryUnlessOverBudget(true)(9, other)).toBe(true);
    expect(retryUnlessOverBudget((count) => count < 2)(1, other)).toBe(true);
  });
});

/** A client with the app's own default (`lib/queryClient.ts`: one retry),
 * without the delay between attempts. */
function appLikeClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: 1, retryDelay: 0 } },
  });
}

function stubFetch(status: number, body: unknown) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function useBudgetedSightings() {
  return useSightingListQuery({
    limit: 50,
    offset: 0,
    sort: "tail",
    order: "asc",
    preset: "t0",
  });
}

function useBudgetedAircraft() {
  return useAircraftListQuery({
    limit: 50,
    offset: 0,
    sort: "operator",
    order: "desc",
  });
}

function useBudgetedSeenAircraft() {
  return useAnalyticsSeenAircraftQuery({ preset: "t0", limit: 50, offset: 0 });
}

function useBudgetedSeenTypes() {
  return useAnalyticsSeenTypesQuery({ preset: "t0", limit: 50, offset: 0 });
}

/** The parts of a query result these tests read, common to all four. */
interface ErrorView {
  isError: boolean;
  error: Error | null;
}

const LIST_HOOKS: [string, () => ErrorView][] = [
  ["sightings", useBudgetedSightings],
  ["aircraft", useBudgetedAircraft],
];

const ALL_HOOKS: [string, () => ErrorView][] = [
  ...LIST_HOOKS,
  ["seen aircraft", useBudgetedSeenAircraft],
  ["seen types", useBudgetedSeenTypes],
];

describe("the budgeted list hooks", () => {
  it.each(ALL_HOOKS)(
    "%s asks once and stops on a budget abort",
    async (_name, useHook) => {
      const fetchMock = stubFetch(503, budgetBody);
      const { result } = renderHook(() => useHook(), {
        wrapper: createQueryWrapper(appLikeClient()),
      });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(isQueryBudgetExceeded(result.current.error)).toBe(true);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );

  it.each(LIST_HOOKS)(
    "%s still retries another failure per the client default",
    async (_name, useHook) => {
      const fetchMock = stubFetch(500, internalBody);
      const { result } = renderHook(() => useHook(), {
        wrapper: createQueryWrapper(appLikeClient()),
      });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(fetchMock).toHaveBeenCalledTimes(2);
    },
  );
});
