import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { formatReceiverLocalDateTime } from "@/features/aircraft-detail/lib/format";
import { MetadataSection } from "@/features/settings/sections/MetadataSection";
import type { FlightSiteConfig } from "@/lib/api/config";
import {
  defaultFlightSiteConfig,
  installConfigApiMock,
} from "@/test/configApiMock";
import { installMetadataApiMock, metadataSource } from "@/test/metadataApiMock";

const TIMEZONE = "UTC";
//: A fixed instant far enough in the past that its relative age never
// resolves to something like "just now" no matter when the suite runs.
const OK_SUCCESS_MS = Date.UTC(2020, 0, 15, 8, 30, 0);
// R4-12: metadata is routinely weeks old, so the section now names the
// date, not just the wall-clock time.
const EXPECTED_LOCAL_TIME = formatReceiverLocalDateTime(
  new Date(OK_SUCCESS_MS).toISOString(),
  TIMEZONE,
);

function renderSection(config: FlightSiteConfig = defaultFlightSiteConfig()) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MetadataSection timezone={TIMEZONE} config={config} />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("MetadataSection", () => {
  it("renders a never-run source and an overall 'never' age line", async () => {
    installMetadataApiMock({
      statusSequence: [{ sources: [metadataSource({ name: "mictronics" })] }],
    });
    renderSection();

    expect(await screen.findByText("Mictronics")).toBeInTheDocument();
    expect(screen.getByText("Never run")).toBeInTheDocument();
    expect(screen.getByText("Never updated.")).toBeInTheDocument();
    expect(screen.getByText("never")).toBeInTheDocument();
  });

  it("renders a successful source with version, row count and the age line", async () => {
    installMetadataApiMock({
      statusSequence: [
        {
          sources: [
            metadataSource({
              name: "mictronics",
              status: "ok",
              last_success_ms: OK_SUCCESS_MS,
              dataset_version: "2026-08-01",
              row_count: 42_000,
            }),
          ],
        },
      ],
    });
    renderSection();

    expect(await screen.findByText("Up to date")).toBeInTheDocument();
    expect(
      screen.getByText("Version 2026-08-01 · 42,000 aircraft"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(new RegExp(`Last updated ${EXPECTED_LOCAL_TIME}`)),
    ).toBeInTheDocument();
    // The overall age line uses the same successful timestamp.
    expect(screen.getByText(/metadata last updated:/i)).toHaveTextContent(
      EXPECTED_LOCAL_TIME,
    );
  });

  it("names the flight-route directory and credits where its data came from", async () => {
    // Slice 071: `routes` rides the same importer as every other source, so
    // it must read as a dataset in its own right — with a label that says
    // whose routes these are and a credit for the people who published them.
    installMetadataApiMock({
      statusSequence: [
        {
          sources: [
            metadataSource({
              name: "routes",
              status: "ok",
              last_success_ms: OK_SUCCESS_MS,
              dataset_version: "2026-09-01",
              row_count: 118_402,
            }),
          ],
        },
      ],
    });
    renderSection();

    expect(await screen.findByText("Flight routes (VRS)")).toBeInTheDocument();
    // Its rows are routes, not airframes — the count says which.
    expect(
      screen.getByText("Version 2026-09-01 · 118,402 routes"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("metadata-source-credit")).toHaveTextContent(
      "Route data from Virtual Radar Server standing data (CC0).",
    );
  });

  it("labels the airports directory from its own name and counts airports", async () => {
    // `airports` carries no entry in the label map on purpose: capitalising
    // the source name already reads correctly, and this pins that it does.
    installMetadataApiMock({
      statusSequence: [
        {
          sources: [
            metadataSource({
              name: "airports",
              status: "ok",
              last_success_ms: OK_SUCCESS_MS,
              dataset_version: "2026-08-01",
              row_count: 80_412,
            }),
          ],
        },
      ],
    });
    renderSection();

    expect(await screen.findByText("Airports")).toBeInTheDocument();
    expect(
      screen.getByText("Version 2026-08-01 · 80,412 airports"),
    ).toBeInTheDocument();
    // Only the datasets FlightSite serves the contents of carry a credit.
    expect(screen.queryByTestId("metadata-source-credit")).toBeNull();
  });

  it("renders a failing source with its error and a data-safety reassurance, independent of a healthy source", async () => {
    installMetadataApiMock({
      statusSequence: [
        {
          sources: [
            metadataSource({
              name: "mictronics",
              status: "ok",
              last_success_ms: OK_SUCCESS_MS,
              dataset_version: "2026-08-01",
              row_count: 42_000,
            }),
            metadataSource({
              name: "faa",
              status: "failed",
              last_error: "upstream unreachable",
            }),
          ],
        },
      ],
    });
    renderSection();

    // The failing source's own card:
    expect(await screen.findByText("upstream unreachable")).toBeInTheDocument();
    expect(
      screen.getByText(/Previous FAA data is unaffected/i),
    ).toBeInTheDocument();

    // The healthy source is unobscured — its own success still renders in full.
    expect(screen.getByText("Up to date")).toBeInTheDocument();
    expect(
      screen.getByText("Version 2026-08-01 · 42,000 aircraft"),
    ).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
  });

  it("shows a load error without crashing the section", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("boom", { status: 500 })),
    );
    renderSection();

    expect(
      await screen.findByText(/could not load metadata source status/i),
    ).toBeInTheDocument();
  });

  it("never claims 'never' while the status is still loading (R4-11)", async () => {
    let resolveStatus!: (value: Response) => void;
    const pendingStatus = new Promise<Response>((resolve) => {
      resolveStatus = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = (init?.method ?? "GET").toUpperCase();
        if (url === "/api/internal/metadata/status" && method === "GET") {
          return pendingStatus;
        }
        throw new Error(`Unhandled fetch in test: ${method} ${url}`);
      }),
    );
    renderSection();

    expect(screen.getByText("Checking…")).toBeInTheDocument();
    expect(screen.queryByText("never")).toBeNull();
    // Nothing is known about whether an update is already running, so the
    // button must not read as available.
    expect(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    ).toBeDisabled();
    // Skeleton cards, not "no sources are registered" (empty sources and
    // unknown sources must not render identically).
    expect(
      screen.getByRole("status", { name: "Loading metadata sources" }),
    ).toBeInTheDocument();

    resolveStatus(
      new Response(JSON.stringify({ sources: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    expect(await screen.findByText("never")).toBeInTheDocument();
  });

  it("says 'Unknown', not 'never', once the status read has failed (R4-11)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("boom", { status: 500 })),
    );
    renderSection();

    expect(
      await screen.findByText(/unknown — could not read source status/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("never")).toBeNull();
    expect(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    ).toBeDisabled();
  });

  it("triggers an update and reflects the in-progress state from the very next poll", async () => {
    installMetadataApiMock({
      statusSequence: [
        { sources: [metadataSource({ name: "mictronics", status: "ok" })] },
        {
          sources: [metadataSource({ name: "mictronics", status: "running" })],
        },
      ],
      triggerResult: {
        started: true,
        already_running: false,
        started_ms: 1_756_600_000_000,
      },
    });
    const user = userEvent.setup();
    renderSection();

    await screen.findByText("Up to date");
    await user.click(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    );

    expect(await screen.findByText("Running")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /updating/i })).toBeDisabled();
  });

  it("polls until the run settles, then stops showing the running state", async () => {
    installMetadataApiMock({
      statusSequence: [
        {
          sources: [
            metadataSource({ name: "mictronics", status: "never-run" }),
          ],
        },
        {
          sources: [metadataSource({ name: "mictronics", status: "running" })],
        },
        {
          sources: [
            metadataSource({
              name: "mictronics",
              status: "ok",
              last_success_ms: OK_SUCCESS_MS,
              dataset_version: "2026-08-01",
              row_count: 10,
            }),
          ],
        },
      ],
    });
    const user = userEvent.setup();
    renderSection();

    await screen.findByText("Never run");
    await user.click(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    );

    await screen.findByText("Running");
    // The next scheduled poll (METADATA_POLL_INTERVAL_MS) picks up the
    // settled state — no further click or manual refetch involved.
    expect(
      await screen.findByText("Up to date", {}, { timeout: 4000 }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    ).toBeEnabled();
  });

  it("reports a coalesced trigger without claiming a fresh run started", async () => {
    // This tab still shows "ok" (it has not polled since another tab, or a
    // very close double-click, started a run) — the button is enabled, and
    // the backend is what tells this trigger it coalesced.
    installMetadataApiMock({
      statusSequence: [
        { sources: [metadataSource({ name: "mictronics", status: "ok" })] },
      ],
      triggerResult: {
        started: false,
        already_running: true,
        started_ms: 1_756_600_000_000,
      },
    });
    const user = userEvent.setup();
    renderSection();

    await screen.findByText("Up to date");
    await user.click(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    );

    expect(
      await screen.findByText(/an update was already running/i),
    ).toBeInTheDocument();
  });

  it("shows a trigger error without losing the previously loaded status", async () => {
    vi.stubGlobal("fetch", (async (
      input: RequestInfo | URL,
      init?: RequestInit,
    ) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      if (url === "/api/internal/metadata/status" && method === "GET") {
        return new Response(
          JSON.stringify({ sources: [metadataSource({ name: "mictronics" })] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/internal/metadata/update" && method === "POST") {
        return new Response(JSON.stringify({ detail: "boom" }), {
          status: 500,
        });
      }
      throw new Error(`Unhandled fetch: ${method} ${url}`);
    }) as typeof fetch);
    const user = userEvent.setup();
    renderSection();

    await screen.findByText("Never run");
    await user.click(
      screen.getByRole("button", { name: /update aircraft metadata/i }),
    );

    expect(await screen.findByText("boom")).toBeInTheDocument();
    // The section keeps showing the status it already had.
    expect(screen.getByText("Never run")).toBeInTheDocument();
  });
});

describe("MetadataSection — the opt-in OpenSky source (ADR-0013)", () => {
  it("renders the toggle off by default", async () => {
    installConfigApiMock();
    renderSection();

    const toggle = await screen.findByTestId("metadata-opensky-toggle");
    expect(toggle).not.toBeChecked();
  });

  it("states the licensing caveat beside the control", async () => {
    installConfigApiMock();
    renderSection();

    // The wording is the deliverable here, not decoration: the user is being
    // asked to make a licensing judgement, so the constraint has to be at the
    // point of decision rather than in the docs.
    expect(
      await screen.findByText(
        /general terms restrict OpenSky data to non-commercial use/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/provided as-is/i)).toBeInTheDocument();
  });

  it("tells the user it only fills gaps", async () => {
    installConfigApiMock();
    renderSection();

    expect(await screen.findByText(/Fills gaps only/i)).toBeInTheDocument();
    expect(
      screen.getByText(/never replaces what they provide/i),
    ).toBeInTheDocument();
  });

  it("badges the OpenSky toggle as restart-required, and describes it with the badge", async () => {
    // The source registry is built at startup, so a freshly-enabled source
    // appears only after a restart. Nothing else in this section waits, so
    // the badge sits on the toggle rather than the section header.
    installConfigApiMock();
    renderSection();

    expect(
      await screen.findByText(/applies on next restart/i),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("metadata-opensky-toggle"),
    ).toHaveAccessibleDescription(/applies on next restart/i);
  });

  it("keeps the badge out of the toggle's accessible name", async () => {
    installConfigApiMock();
    renderSection();

    expect(
      await screen.findByTestId("metadata-opensky-toggle"),
    ).not.toHaveAccessibleName(/applies on next restart/i);
  });

  it("saves the toggle and reflects the persisted value", async () => {
    installConfigApiMock();
    const user = userEvent.setup();
    renderSection();

    const toggle = await screen.findByTestId("metadata-opensky-toggle");
    await user.click(toggle);
    await user.click(screen.getByRole("button", { name: /save/i }));

    await waitFor(() => {
      expect(screen.getByTestId("metadata-opensky-toggle")).toBeChecked();
    });
  });

  describe("automatic update interval (slice 143)", () => {
    function daysInput() {
      return screen.findByRole("textbox", {
        name: /automatic update interval/i,
      });
    }

    it("shows the stored interval and explains 0 and offline installs", async () => {
      installConfigApiMock({
        config: { metadata: { opensky_enabled: false, auto_update_days: 14 } },
      });
      renderSection(
        defaultFlightSiteConfig({
          metadata: { opensky_enabled: false, auto_update_days: 14 },
        }),
      );

      expect(await daysInput()).toHaveValue("14");
      expect(
        screen.getByText(/enter 0 to turn automatic updates off/i),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/without internet access, set 0/i),
      ).toBeInTheDocument();
    });

    it.each([
      ["0", true],
      ["7", true],
      ["365", true],
      ["6", false],
      ["366", false],
      ["10.5", false],
      ["abc", false],
      ["", false],
    ])("validates %j (valid: %s)", async (value, valid) => {
      installConfigApiMock();
      const user = userEvent.setup();
      renderSection();

      const input = await daysInput();
      await user.clear(input);
      if (value !== "") {
        await user.type(input, value);
      }

      expect(input).toHaveAttribute("aria-invalid", valid ? "false" : "true");
      expect(screen.getByRole("button", { name: /save/i })).toHaveProperty(
        "disabled",
        !valid || value === "30",
      );
    });

    it("saves the new interval and refreshes the metadata status", async () => {
      const mock = installConfigApiMock();
      const user = userEvent.setup();
      renderSection();

      const input = await daysInput();
      await user.clear(input);
      await user.type(input, "0");
      const statusReads = () =>
        mock.fetchMock.mock.calls.filter(
          ([url]) => String(url) === "/api/internal/metadata/status",
        ).length;
      const before = statusReads();
      await user.click(screen.getByRole("button", { name: /save/i }));

      await waitFor(() => {
        expect(mock.getCurrentConfig().config.metadata.auto_update_days).toBe(
          0,
        );
      });
      await waitFor(() => {
        expect(statusReads()).toBeGreaterThan(before);
      });
      expect(await daysInput()).toHaveValue("0");
    });
  });

  it("renders the toggle on when the stored config has it enabled", async () => {
    installConfigApiMock();
    renderSection(
      defaultFlightSiteConfig({
        metadata: { opensky_enabled: true, auto_update_days: 30 },
      }),
    );

    expect(await screen.findByTestId("metadata-opensky-toggle")).toBeChecked();
  });

  it("labels an OpenSky status card with the source's proper name", async () => {
    installConfigApiMock({
      metadataStatus: {
        sources: [
          metadataSource({ name: "mictronics" }),
          metadataSource({ name: "opensky" }),
        ],
      },
    });
    renderSection();

    // Without the SOURCE_LABELS entry this would render the raw source name
    // capitalized ("Opensky"), which is not how the project spells itself.
    expect(await screen.findByText("OpenSky")).toBeInTheDocument();
    expect(screen.getByText("Mictronics")).toBeInTheDocument();
  });

  describe("automatic updates (slice 131)", () => {
    const NEXT_MS = Date.UTC(2099, 5, 1, 12, 0, 0);
    const NEXT_LOCAL = formatReceiverLocalDateTime(
      new Date(NEXT_MS).toISOString(),
      TIMEZONE,
    );

    it("shows the next automatic update, overall and on the source", async () => {
      installMetadataApiMock({
        statusSequence: [
          {
            sources: [
              metadataSource({
                name: "mictronics",
                status: "ok",
                last_success_ms: OK_SUCCESS_MS,
                next_auto_update_ms: NEXT_MS,
              }),
              metadataSource({ name: "faa" }),
            ],
            auto_update: { enabled: true, interval_days: 30, next_ms: NEXT_MS },
          },
        ],
      });
      renderSection();

      expect(
        await screen.findByTestId("metadata-auto-update-line"),
      ).toHaveTextContent(
        `Next automatic update: ${NEXT_LOCAL} (every 30 days)`,
      );
      const perSource = screen.getAllByTestId("metadata-source-next-auto");
      expect(perSource).toHaveLength(1);
      expect(perSource[0]).toHaveTextContent(NEXT_LOCAL);
    });

    it("says a due update starts within the hour", async () => {
      installMetadataApiMock({
        statusSequence: [
          {
            sources: [metadataSource({ status: "ok" })],
            auto_update: {
              enabled: true,
              interval_days: 30,
              next_ms: OK_SUCCESS_MS,
            },
          },
        ],
      });
      renderSection();

      expect(
        await screen.findByTestId("metadata-auto-update-line"),
      ).toHaveTextContent("Next automatic update: within the hour");
    });

    it("says when automatic updates are off", async () => {
      installMetadataApiMock({
        statusSequence: [
          {
            sources: [metadataSource({ status: "ok" })],
            auto_update: { enabled: false, interval_days: 0, next_ms: null },
          },
        ],
      });
      renderSection();

      expect(
        await screen.findByTestId("metadata-auto-update-line"),
      ).toHaveTextContent("Automatic updates off");
    });

    it("says the first import stays manual when nothing has been imported", async () => {
      installMetadataApiMock({
        statusSequence: [
          {
            sources: [metadataSource()],
            auto_update: { enabled: true, interval_days: 30, next_ms: null },
          },
        ],
      });
      renderSection();

      expect(
        await screen.findByTestId("metadata-auto-update-line"),
      ).toHaveTextContent(
        "Automatic updates every 30 days, once a source has been updated here for the first time",
      );
    });

    it("says nothing about a schedule an older backend does not report", async () => {
      installMetadataApiMock({
        statusSequence: [{ sources: [metadataSource()] }],
      });
      renderSection();

      expect(await screen.findByText("Mictronics")).toBeInTheDocument();
      expect(
        screen.queryByTestId("metadata-auto-update-line"),
      ).not.toBeInTheDocument();
    });
  });
});
