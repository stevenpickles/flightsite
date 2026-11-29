import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { WebhookSection } from "@/features/settings/sections/WebhookSection";
import type {
  ConfigResponse,
  FlightSiteConfig,
  WebhookConfig,
} from "@/lib/api/config";
import type { WebhookTestResult } from "@/lib/api/webhook";
import { defaultFlightSiteConfig } from "@/test/configApiMock";

const MASK = "•••";

function webhook(overrides: Partial<WebhookConfig> = {}): WebhookConfig {
  return {
    enabled: false,
    url: null,
    scope: "self_alerts",
    min_severity: "interesting",
    header_name: null,
    header_value: null,
    link_base_url: null,
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Server {
  fetchMock: ReturnType<typeof vi.fn>;
  puts: () => Record<string, unknown>[];
  tests: () => number;
}

/** Serves `PUT /api/internal/config` (echoing a masked webhook section) and
 * `POST /api/internal/webhook/test`. */
function installServer(
  testResult: WebhookTestResult = {
    ok: true,
    status_code: 204,
    error: null,
    elapsed_ms: 12,
  },
): Server {
  const fetchMock = vi.fn(
    (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      if (url === "/api/internal/config" && method === "PUT") {
        const patch = JSON.parse(String(init?.body)) as {
          webhook: Partial<WebhookConfig>;
        };
        const sent = patch.webhook;
        const urlSet = typeof sent.url === "string";
        const response: ConfigResponse = {
          first_run: false,
          config: defaultFlightSiteConfig({
            webhook: webhook({
              ...sent,
              url: urlSet ? MASK : null,
              header_value: typeof sent.header_value === "string" ? MASK : null,
            }),
          }),
          secrets_set: {
            "webhook.url": urlSet,
            "webhook.header_value": typeof sent.header_value === "string",
          },
        };
        return Promise.resolve(jsonResponse(response));
      }
      if (url === "/api/internal/webhook/test" && method === "POST") {
        return Promise.resolve(jsonResponse(testResult));
      }
      return Promise.reject(new Error(`unmocked ${method} ${url}`));
    },
  );
  vi.stubGlobal("fetch", fetchMock);
  return {
    fetchMock,
    puts: () =>
      fetchMock.mock.calls
        .filter(
          ([, init]) => (init as RequestInit | undefined)?.method === "PUT",
        )
        .map(
          ([, init]) =>
            JSON.parse(String((init as RequestInit).body)) as Record<
              string,
              unknown
            >,
        ),
    tests: () =>
      fetchMock.mock.calls.filter(
        ([input]) => String(input) === "/api/internal/webhook/test",
      ).length,
  };
}

function renderSection(
  config: FlightSiteConfig = defaultFlightSiteConfig(),
  secretsSet: Record<string, boolean> = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <WebhookSection config={config} secretsSet={secretsSet} />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("WebhookSection", () => {
  it("is off by default and cannot be enabled without a URL", () => {
    installServer();
    renderSection();

    const toggle = screen.getByRole("checkbox", {
      name: /send alerts to this webhook/i,
    });
    expect(toggle).not.toBeChecked();
    expect(toggle).toBeDisabled();
    expect(screen.getByText("Not configured.")).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: /receiver self-alerts only/i }),
    ).toBeChecked();
    expect(screen.getByRole("button", { name: /send test/i })).toBeDisabled();
  });

  it("saves a new URL, enables it, and never shows it back", async () => {
    const server = installServer();
    const user = userEvent.setup();
    renderSection();

    const input = screen.getByLabelText("URL");
    expect(input).toHaveAttribute("type", "password");
    await user.type(input, "https://ntfy.sh/secret-topic");
    expect(
      screen.getByRole("checkbox", { name: /send alerts to this webhook/i }),
    ).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(server.puts()).toEqual([
      {
        webhook: {
          enabled: true,
          scope: "self_alerts",
          min_severity: "interesting",
          header_name: null,
          link_base_url: null,
          url: "https://ntfy.sh/secret-topic",
          header_value: null,
        },
      },
    ]);
    expect(await screen.findByText("A URL is currently stored.")).toBeVisible();
    expect(screen.getByLabelText("URL")).toHaveValue("");
    expect(screen.queryByDisplayValue(/secret-topic/)).toBeNull();
  });

  it("leaves a stored URL out of the patch unless it is replaced or cleared", async () => {
    const server = installServer();
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({
        webhook: webhook({ enabled: true, url: MASK }),
      }),
      { "webhook.url": true },
    );

    await user.click(screen.getByRole("radio", { name: /all alerts/i }));
    await user.selectOptions(
      screen.getByLabelText(/aircraft alerts at/i),
      "high",
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    const [patch] = server.puts();
    const sent = (patch as { webhook: Record<string, unknown> }).webhook;
    expect(sent).not.toHaveProperty("url");
    expect(sent.scope).toBe("all");
    expect(sent.min_severity).toBe("high");
  });

  it("clears a stored URL explicitly and switches the webhook off", async () => {
    const server = installServer();
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({
        webhook: webhook({ enabled: true, url: MASK }),
      }),
      { "webhook.url": true },
    );

    await user.click(screen.getByRole("button", { name: /clear stored url/i }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    const sent = (server.puts()[0] as { webhook: Record<string, unknown> })
      .webhook;
    expect(sent.url).toBeNull();
    expect(sent.enabled).toBe(false);
  });

  it("rejects a non-http URL before saving", async () => {
    installServer();
    const user = userEvent.setup();
    renderSection();

    await user.type(screen.getByLabelText("URL"), "ftp://example.com/x");
    expect(
      screen.getByText("Only http:// and https:// URLs are supported"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("rejects a header FlightSite sets itself", async () => {
    installServer();
    const user = userEvent.setup();
    renderSection();

    await user.type(screen.getByLabelText(/extra header/i), "Content-Type");
    expect(
      screen.getByText("FlightSite sets Content-Type itself"),
    ).toBeInTheDocument();
  });

  it("sends a test to the saved configuration and reports the answer", async () => {
    const server = installServer();
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({
        webhook: webhook({ enabled: true, url: MASK }),
      }),
      { "webhook.url": true },
    );

    await user.click(screen.getByRole("button", { name: /send test/i }));
    expect(await screen.findByText("Delivered (HTTP 204).")).toBeVisible();
    expect(server.tests()).toBe(1);
  });

  it("reports a failed test in FlightSite's words", async () => {
    installServer({
      ok: false,
      status_code: null,
      error: "connection failed",
      elapsed_ms: 3,
    });
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({ webhook: webhook({ url: MASK }) }),
      { "webhook.url": true },
    );

    await user.click(screen.getByRole("button", { name: /send test/i }));
    expect(
      await screen.findByText("Not delivered: connection failed."),
    ).toBeVisible();
  });

  it("asks for a save before testing unsaved changes", async () => {
    installServer();
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({ webhook: webhook({ url: MASK }) }),
      { "webhook.url": true },
    );

    await user.type(screen.getByLabelText(/flightsite address/i), "http://x");
    expect(screen.getByRole("button", { name: /send test/i })).toBeDisabled();
    expect(screen.getByText(/save first/i)).toBeInTheDocument();
  });

  it("rejects a header value that cannot be sent", async () => {
    installServer();
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({
        webhook: webhook({ enabled: true, url: MASK }),
      }),
      { "webhook.url": true },
    );

    await user.type(screen.getByLabelText(/extra header/i), "Authorization");
    await user.type(screen.getByLabelText("Header value"), "Bearer t\u00f6ken");
    expect(
      screen.getByText(
        "Use printable ASCII only (no accents or control characters)",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("sends the header value only with a header name", async () => {
    const server = installServer();
    const user = userEvent.setup();
    renderSection(
      defaultFlightSiteConfig({
        webhook: webhook({ enabled: true, url: MASK }),
      }),
      { "webhook.url": true },
    );

    expect(screen.getByLabelText("Header value")).toBeDisabled();
    await user.type(screen.getByLabelText(/extra header/i), "Authorization");
    await user.type(screen.getByLabelText("Header value"), "Bearer abc");
    await user.click(screen.getByRole("button", { name: "Save" }));

    const sent = (server.puts()[0] as { webhook: Record<string, unknown> })
      .webhook;
    expect(sent.header_name).toBe("Authorization");
    expect(sent.header_value).toBe("Bearer abc");
  });
});
