import { focusManager } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PAGE_SIZE } from "@/features/sightings/lib/urlState";
import { installSightingsApiMock, sightingRow } from "@/test/sightingsApiMock";
import { renderApp } from "@/test/test-utils";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  // Back to the browser's own focus state after a test that drove it.
  focusManager.setFocused(undefined);
});

/** `503 query_budget_exceeded`, as the backend sends it (slice 122). */
const BUDGET_BODY = {
  error: {
    code: "query_budget_exceeded",
    message: "Server-side wording the page must not depend on.",
    detail: null,
  },
};

function lastFetchedSightingsUrl(fetchMock: ReturnType<typeof vi.fn>): URL {
  const calls = fetchMock.mock.calls as [string][];
  const match = [...calls]
    .reverse()
    .find(([url]) => url.toString().startsWith("/api/v1/sightings?"));
  if (!match) {
    throw new Error("no /api/v1/sightings request was made");
  }
  return new URL(match[0], "http://localhost");
}

describe("SightingsPage", () => {
  it("shows a loading state before the log resolves", () => {
    let resolveList!: (value: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (resolveList = resolve))),
    );

    renderApp("/sightings");

    expect(screen.getByText(/loading sightings/i)).toBeInTheDocument();
    resolveList(new Response("{}", { status: 200 }));
  });

  it("shows an empty state when nothing matches", async () => {
    installSightingsApiMock({
      list: { items: [], total: null, limit: PAGE_SIZE, offset: 0 },
    });

    renderApp("/sightings");

    expect(
      await screen.findByText(
        /no sightings match this window and these filters/i,
      ),
    ).toBeInTheDocument();
  });

  it("renders the documented row fields", async () => {
    installSightingsApiMock({
      list: {
        items: [
          sightingRow({
            id: 1,
            icao: "ae1463",
            registration: "N302DN",
            closure_reason: "gap_timeout",
          }),
        ],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });

    renderApp("/sightings");

    expect(await screen.findByText("N302DN")).toBeInTheDocument();
    expect(screen.getByText("Delta Air Lines")).toBeInTheDocument();
    expect(screen.getByText("Timed out")).toBeInTheDocument();
  });

  it("renders 'Ongoing' for an open sighting instead of an end time", async () => {
    installSightingsApiMock({
      list: {
        items: [sightingRow({ id: 1, ended_at: null, duration_s: null })],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });

    renderApp("/sightings");

    expect(await screen.findAllByText("Ongoing")).not.toHaveLength(0);
  });

  it("says how long an open sighting has been running, not Unknown (R2-02)", async () => {
    installSightingsApiMock({
      list: {
        items: [
          sightingRow({
            id: 1,
            ended_at: null,
            duration_s: null,
            elapsed_s: 964,
          }),
        ],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });

    renderApp("/sightings");

    // `Unknown` means "the decoder never reported this". A sighting the same
    // row calls "Ongoing" two columns to the left is a different fact.
    const duration = await screen.findByText(
      "Still open · running for 16m 04s",
    );
    expect(duration.closest("td")).not.toHaveTextContent("Unknown");
  });

  it("pauses auto-refresh while the list answers slowly, and resumes on a fast sort (slice 110)", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    // Every `sort=tail` response "takes" three seconds: the clock jumps as
    // it arrives.
    let offsetMs = 0;
    const realNow = Date.now.bind(Date);
    vi.spyOn(Date, "now").mockImplementation(() => realNow() + offsetMs);
    vi.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const response = await fetchMock(input, init);
        const url = new URL(input.toString(), "http://localhost");
        if (
          url.pathname === "/api/v1/sightings" &&
          url.searchParams.get("sort") === "tail"
        ) {
          offsetMs += 3_000;
        }
        return response;
      },
    );
    const user = userEvent.setup();
    renderApp("/sightings");
    await screen.findByText("N302DN");
    expect(screen.queryByTestId("auto-refresh-paused")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Tail / callsign" }));

    const note = await screen.findByTestId("auto-refresh-paused");
    expect(note).toHaveAttribute("role", "status");
    expect(note).toHaveTextContent(/auto-refresh paused/i);
    expect(screen.getByRole("button", { name: /refresh/i })).toHaveAttribute(
      "title",
      "Fetch the latest data now",
    );

    await user.click(screen.getByRole("button", { name: "Duration" }));

    await waitFor(() => {
      expect(
        screen.queryByTestId("auto-refresh-paused"),
      ).not.toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /refresh/i })).toHaveAttribute(
      "title",
      "Refreshes automatically every 30s",
    );
  });

  it("does not re-run a slow list request when the tab regains focus (slice 110)", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    let offsetMs = 0;
    const realNow = Date.now.bind(Date);
    vi.spyOn(Date, "now").mockImplementation(() => realNow() + offsetMs);
    vi.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const response = await fetchMock(input, init);
        const url = new URL(input.toString(), "http://localhost");
        if (
          url.pathname === "/api/v1/sightings" &&
          url.searchParams.get("sort") === "tail"
        ) {
          offsetMs += 3_000;
        }
        return response;
      },
    );
    const listRequests = (sort: string) =>
      (fetchMock.mock.calls as [string][]).filter(([url]) => {
        const parsed = new URL(url.toString(), "http://localhost");
        return (
          parsed.pathname === "/api/v1/sightings" &&
          (parsed.searchParams.get("sort") ?? "started_at") === sort
        );
      }).length;
    const refocus = () =>
      act(() => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
    const user = userEvent.setup();
    renderApp("/sightings");
    await screen.findByText("N302DN");

    // Not paused: a refocus re-runs the list (the control for the next part).
    const before = listRequests("started_at");
    refocus();
    await waitFor(() => {
      expect(listRequests("started_at")).toBeGreaterThan(before);
    });

    await user.click(screen.getByRole("button", { name: "Tail / callsign" }));
    await screen.findByTestId("auto-refresh-paused");
    const slowBefore = listRequests("tail");
    refocus();
    // Give any focus-triggered fetch the chance to start.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(listRequests("tail")).toBe(slowBefore);
  });

  it("sorts by a clicked sortable column, descending first, and toggles on a second click", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings");
    await screen.findByText("N302DN");

    await user.click(screen.getByRole("button", { name: "Duration" }));

    await waitFor(() => {
      expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("sort")).toBe(
        "duration_s",
      );
    });
    expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("order")).toBe(
      "desc",
    );
    expect(router.state.location.search).toContain("sort=duration_s");

    await user.click(screen.getByRole("button", { name: "Duration" }));

    await waitFor(() => {
      expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("order")).toBe(
        "asc",
      );
    });
  });

  it("searches by an address prefix and persists it in the URL as q (slice 083)", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings?page=3");
    await screen.findByText("N302DN");

    await user.type(screen.getByLabelText(/aircraft or callsign/i), "ae14");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("q")).toBe(
        "ae14",
      );
    });
    expect(lastFetchedSightingsUrl(fetchMock).searchParams.has("icao")).toBe(
      false,
    );
    expect(router.state.location.search).toContain("q=ae14");
    expect(router.state.location.search).not.toContain("page=");
  });

  it("accepts a callsign prefix — what used to be rejected as not hex", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings");
    await screen.findByText("N302DN");

    const field = screen.getByLabelText(/aircraft or callsign/i);
    expect(field).toHaveAccessibleDescription(/icao address or callsign/i);
    await user.type(field, "  baw ");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("q")).toBe(
        "baw",
      );
    });
    expect(field).toHaveValue("baw");
    expect(field).not.toHaveAttribute("aria-invalid", "true");
    expect(router.state.location.search).toContain("q=baw");
  });

  it("keeps an exact icao link working, and replaces it once the box is edited", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    // The aircraft detail page's "all sightings" link.
    const { router } = renderApp("/sightings?icao=ae1463");
    await screen.findByText("N302DN");

    expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("icao")).toBe(
      "ae1463",
    );
    const field = screen.getByLabelText(/aircraft or callsign/i);
    expect(field).toHaveValue("ae1463");

    await user.clear(field);
    await user.type(field, "DAL");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("q")).toBe(
        "DAL",
      );
    });
    expect(lastFetchedSightingsUrl(fetchMock).searchParams.has("icao")).toBe(
      false,
    );
    expect(router.state.location.search).not.toContain("icao=");
  });

  it("holds back a one-character search with a hint", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings");
    await screen.findByText("N302DN");

    await user.type(screen.getByLabelText(/aircraft or callsign/i), "b");
    await user.keyboard("{Enter}");

    expect(
      await screen.findByText("Type at least 2 characters."),
    ).toBeInTheDocument();
    expect(router.state.location.search).not.toContain("q=");
    expect(lastFetchedSightingsUrl(fetchMock).searchParams.has("q")).toBe(
      false,
    );
  });

  it("says nothing matches when a search finds no sightings", async () => {
    installSightingsApiMock({
      list: { items: [], total: null, limit: PAGE_SIZE, offset: 0 },
    });

    renderApp("/sightings?q=ZZZ9");

    expect(
      await screen.findByText(
        /no sightings match this window and these filters/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/aircraft or callsign/i)).toHaveValue("ZZZ9");
  });

  it("toggles the open-now filter and persists it in the URL", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings");
    await screen.findByText("N302DN");

    await user.click(screen.getByRole("button", { name: /open now/i }));

    await waitFor(() => {
      expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("open")).toBe(
        "true",
      );
    });
    expect(router.state.location.search).toContain("open=true");
  });

  it("pages through the result using 'a full page came back' since total is omitted", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: (url) => {
        const offset = Number(url.searchParams.get("offset") ?? "0");
        return {
          items: Array.from(
            { length: offset === 0 ? PAGE_SIZE : 3 },
            (_, index) =>
              sightingRow({
                id: offset + index + 1,
                registration: offset === 0 ? "PAGE-ONE" : "PAGE-TWO",
              }),
          ),
          total: null,
          limit: PAGE_SIZE,
          offset,
        };
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings");
    await screen.findAllByText("PAGE-ONE");

    expect(screen.getByRole("button", { name: /previous/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /next/i })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: /next/i }));

    await screen.findAllByText("PAGE-TWO");
    expect(router.state.location.search).toContain("page=2");
    expect(lastFetchedSightingsUrl(fetchMock).searchParams.get("offset")).toBe(
      String(PAGE_SIZE),
    );
    // A short (< limit) page means there is no next page.
    expect(screen.getByRole("button", { name: /next/i })).toBeDisabled();
  });

  it("says what to change and stops polling when the server stops the log at its budget (slice 122)", async () => {
    const { fetchMock } = installSightingsApiMock({
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const overBudget = vi.fn(
      () =>
        new Response(JSON.stringify(BUDGET_BODY), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(input.toString(), "http://localhost");
        if (
          url.pathname === "/api/v1/sightings" &&
          url.searchParams.get("sort") === "tail"
        ) {
          // Answered at once: a budget abort pauses however fast it is.
          return overBudget();
        }
        return fetchMock(input, init);
      },
    );
    const user = userEvent.setup();
    renderApp("/sightings");
    await screen.findByText("N302DN");

    await user.click(screen.getByRole("button", { name: "Tail / callsign" }));

    // A new sort has no rows of its own yet, so the failure is the list.
    const banner = await screen.findByTestId(/^query-error-(banner|state)$/);
    expect(banner).toHaveTextContent(/narrow the window, or sort by time/i);
    // Chosen from the code, never the server's message.
    expect(banner).not.toHaveTextContent(BUDGET_BODY.error.message);
    expect(await screen.findByTestId("auto-refresh-paused")).toBeVisible();
    expect(screen.getByRole("button", { name: /^refresh$/i })).toHaveAttribute(
      "title",
      "Fetch the latest data now",
    );
    expect(overBudget).toHaveBeenCalledTimes(1);
  });

  it("names the window and the sort when a grouped list is stopped at its budget (slice 122)", async () => {
    const { fetchMock } = installSightingsApiMock({});
    vi.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(input.toString(), "http://localhost");
        if (url.pathname === "/api/v1/analytics/aircraft") {
          return new Response(JSON.stringify(BUDGET_BODY), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
        return fetchMock(input, init);
      },
    );
    renderApp("/sightings?group=aircraft&preset=t0&sort=type&order=asc");

    const state = await screen.findByTestId("query-error-state");
    expect(state).toHaveTextContent(/narrow the window, or change the sort/i);
    expect(await screen.findByTestId("auto-refresh-paused")).toBeVisible();
  });

  it("keeps the log on screen and offers a retry when a refresh fails (R2-04)", async () => {
    let failing = false;
    installSightingsApiMock({
      listStatus: () => (failing ? 500 : null),
      list: {
        items: [sightingRow()],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    renderApp("/sightings");
    await screen.findByText("N302DN");

    failing = true;
    await user.click(screen.getByRole("button", { name: /^refresh$/i }));

    const banner = await screen.findByTestId("query-error-banner");
    expect(banner).toHaveAttribute("role", "alert");
    expect(screen.getByText("N302DN")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Duration" }),
    ).toBeInTheDocument();

    failing = false;
    await user.click(
      within(banner).getByRole("button", { name: /try again/i }),
    );

    await waitFor(() =>
      expect(
        screen.queryByTestId("query-error-banner"),
      ).not.toBeInTheDocument(),
    );
  });

  it("keeps Status on screen and defers the columns that crowded it out (R2-08, R2-13)", async () => {
    installSightingsApiMock({
      list: {
        items: [sightingRow({ id: 1 })],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });

    renderApp("/sightings");
    await screen.findByText("N302DN");

    const header = (label: string) =>
      screen.getByRole("columnheader", { name: label });

    // §57's alert/interesting column is essential — it is the one a
    // 1440x900 desktop could not see at all.
    expect(header("Status").className).not.toContain("hidden");
    expect(header("Start").className).not.toContain("hidden");
    // The four that were costing it that width wait for a wide window, and
    // their header and body cell agree about it.
    for (const label of ["Classification", "Lowest alt.", "Positions"]) {
      expect(header(label).className).toContain("2xl:table-cell");
    }
    const row = screen.getByTestId("sighting-row");
    expect(within(row).getByText("2210").className).toContain("2xl:table-cell");
  });

  it("gives every row a keyboard route into its sighting (R2-07)", async () => {
    installSightingsApiMock({
      list: {
        items: [sightingRow({ id: 42 }), sightingRow({ id: 43 })],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });

    renderApp("/sightings");
    await screen.findAllByText("N302DN");

    // The review audited fifty rendered rows and found zero anchors, zero
    // buttons and zero `[tabindex]` — no keyboard or screen-reader user
    // could open any sighting from the log at all.
    const rows = screen.getAllByTestId("sighting-row");
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      const link = within(row).getByRole("link");
      expect(link).toHaveAttribute(
        "href",
        `/sightings/${row.getAttribute("data-sighting-id")}`,
      );
    }
  });

  it("opens the sighting detail route when a row is clicked", async () => {
    installSightingsApiMock({
      list: {
        items: [sightingRow({ id: 42 })],
        total: null,
        limit: PAGE_SIZE,
        offset: 0,
      },
    });
    const user = userEvent.setup();
    const { router } = renderApp("/sightings");
    const row = (await screen.findByText("N302DN")).closest("tr");
    expect(row).not.toBeNull();

    await user.click(within(row as HTMLElement).getByText("N302DN"));

    await waitFor(() => {
      expect(router.state.location.pathname).toBe("/sightings/42");
    });
  });
});
