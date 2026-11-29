/**
 * Transport failures from the `/api/v1` clients that keep their own envelope
 * parsing (issue #212): a rejected `fetch` must surface as `NetworkError`,
 * with its fixed user-facing text, never as the browser's raw exception.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { getAlertMatches } from "@/lib/api/alertMatches";
import {
  NetworkError,
  describeError,
  fetchOrNetworkError,
} from "@/lib/api/client";
import { getActivity } from "@/lib/api/activity";
import { getAircraftDetail } from "@/lib/api/aircraft";
import { getAnalyticsSummary } from "@/lib/api/analytics";
import { getDiagnostics } from "@/lib/api/diagnostics";
import { getFeeders } from "@/lib/api/feeders";
import { getCurrentAircraft } from "@/lib/api/live";
import { getOverhead } from "@/lib/api/overhead";
import { getAirports, getAirspace } from "@/lib/api/overlays";
import { getReceiver } from "@/lib/api/receiver";
import { getReceiverScorecard } from "@/lib/api/receiverStats";
import { getSightingDetail } from "@/lib/api/sightings";

afterEach(() => {
  vi.unstubAllGlobals();
});

function stubOffline(): void {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
  );
}

describe("/api/v1 clients on a transport failure", () => {
  it("getAlertMatches rejects with NetworkError", async () => {
    stubOffline();
    const error = await getAlertMatches({ limit: 25, offset: 0 }).catch(
      (caught: unknown) => caught,
    );
    expect(error).toBeInstanceOf(NetworkError);
    expect(describeError(error)).toBe(
      "FlightSite's backend is not responding.",
    );
  });

  it("getDiagnostics rejects with NetworkError", async () => {
    stubOffline();
    await expect(getDiagnostics()).rejects.toBeInstanceOf(NetworkError);
  });

  it("fetchOrNetworkError keeps the original failure as the cause", async () => {
    stubOffline();
    const error = (await fetchOrNetworkError("/x").catch(
      (caught: unknown) => caught,
    )) as NetworkError;
    expect(error.cause).toBeInstanceOf(TypeError);
  });

  it("fetchOrNetworkError returns a non-2xx response untouched", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("nope", { status: 503 })),
    );
    const response = await fetchOrNetworkError("/x");
    expect(response.status).toBe(503);
  });
});

// Slice 117 (issue #316): the remaining raw-`fetch` clients, one call each.
describe("every other /api/v1 client on a transport failure", () => {
  const clients: ReadonlyArray<readonly [string, () => Promise<unknown>]> = [
    ["getActivity", () => getActivity({} as never)],
    ["getAircraftDetail", () => getAircraftDetail("abc123")],
    ["getAnalyticsSummary", () => getAnalyticsSummary({} as never)],
    ["getReceiverScorecard", () => getReceiverScorecard()],
    ["getSightingDetail", () => getSightingDetail(1)],
    ["getOverhead", () => getOverhead({ window: 5 })],
    ["getAirports", () => getAirports({})],
    ["getAirspace", () => getAirspace()],
    ["getCurrentAircraft", () => getCurrentAircraft()],
    ["getFeeders", () => getFeeders()],
    ["getReceiver", () => getReceiver()],
  ];

  it.each(clients)("%s rejects with NetworkError", async (_name, call) => {
    stubOffline();
    const error = await call().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(NetworkError);
    expect(describeError(error)).toBe(
      "FlightSite's backend is not responding.",
    );
  });
});
