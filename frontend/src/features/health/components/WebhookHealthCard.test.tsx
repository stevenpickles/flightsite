import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { WebhookHealthCard } from "@/features/health/components/WebhookHealthCard";
import type { DiagnosticsWebhook } from "@/lib/api/diagnostics";
import {
  diagnostics,
  installDiagnosticsApiMock,
} from "@/test/diagnosticsApiMock";
import { renderApp } from "@/test/test-utils";

function webhook(
  overrides: Partial<DiagnosticsWebhook> = {},
): DiagnosticsWebhook {
  return { ...(diagnostics().webhook as DiagnosticsWebhook), ...overrides };
}

function renderCard(overrides: Partial<DiagnosticsWebhook> = {}) {
  render(<WebhookHealthCard webhook={webhook(overrides)} timezone="UTC" />);
  return screen.getByRole("region", { name: "Alert webhook" });
}

function pill(card: HTMLElement): HTMLElement {
  return card.querySelector("[data-tone]") as HTMLElement;
}

describe("WebhookHealthCard", () => {
  it("renders disabled calmly, with a word and no figures", () => {
    const card = renderCard({ enabled: false, configured: false });

    expect(pill(card)).toHaveTextContent("Disabled");
    expect(pill(card)).toHaveAttribute("data-tone", "idle");
    expect(within(card).getByText(/switched off/i)).toBeInTheDocument();
    expect(within(card).queryByTestId("webhook-figures")).toBeNull();
  });

  it("warns, in words, when enabled but not configured", () => {
    const card = renderCard({ enabled: true, configured: false });

    expect(pill(card)).toHaveTextContent("Not configured");
    expect(pill(card)).toHaveAttribute("data-tone", "warn");
    expect(within(card).getByText(/has no URL/i)).toBeInTheDocument();
    expect(within(card).queryByTestId("webhook-figures")).toBeNull();
  });

  it("shows the counters when healthy", () => {
    const card = renderCard({
      sent: 12,
      dropped: 1,
      rate_limited: 2,
      coalesced: 3,
    });
    const scoped = within(card);

    expect(pill(card)).toHaveTextContent("Delivering");
    expect(pill(card)).toHaveAttribute("data-tone", "ok");
    expect(scoped.getByText("Deliveries sent").nextSibling).toHaveTextContent(
      "12",
    );
    expect(scoped.getByText("Dropped").nextSibling).toHaveTextContent("1");
    expect(scoped.getByText("Rate limited").nextSibling).toHaveTextContent("2");
    expect(scoped.getByText("Coalesced").nextSibling).toHaveTextContent("3");
    expect(scoped.queryByText(/last error/i)).toBeNull();
  });

  it("shows a failing webhook's last_error verbatim and nothing else", () => {
    const card = renderCard({
      sent: 3,
      failed: 2,
      last_success_at: "2026-08-31T13:00:00.000Z",
      last_failure_at: "2026-08-31T13:50:00.000Z",
      last_status: 503,
      last_error: "HTTP 503",
    });
    const scoped = within(card);

    expect(pill(card)).toHaveTextContent("Last delivery failed");
    expect(pill(card)).toHaveAttribute("data-tone", "warn");
    expect(scoped.getByText("Last error").nextSibling).toHaveTextContent(
      /^HTTP 503$/,
    );
    expect(scoped.getByText("Deliveries failed").nextSibling).toHaveTextContent(
      "2",
    );
    expect(card.textContent).not.toMatch(/https?:\/\//i);
  });

  it("reports a failure with no success on record as failed", () => {
    const card = renderCard({
      sent: 0,
      failed: 1,
      last_success_at: null,
      last_failure_at: "2026-08-31T13:50:00.000Z",
      last_error: "timeout",
    });

    expect(pill(card)).toHaveTextContent("Last delivery failed");
    expect(pill(card)).toHaveAttribute("data-tone", "warn");
  });

  it("warns, in words, when the worker is not running", () => {
    const card = renderCard({ running: false });

    expect(pill(card)).toHaveTextContent("Not running");
    expect(pill(card)).toHaveAttribute("data-tone", "warn");
    expect(pill(card)).not.toHaveTextContent("Delivering");
  });

  it("says Ready when nothing has been delivered yet", () => {
    const card = renderCard({
      sent: 0,
      last_success_at: null,
      last_error: null,
    });

    expect(pill(card)).toHaveTextContent("Ready");
    expect(pill(card)).toHaveAttribute("data-tone", "ok");
  });

  it("calls a failure older than the last success recovered", () => {
    const card = renderCard({
      failed: 1,
      last_success_at: "2026-08-31T13:50:00.000Z",
      last_failure_at: "2026-08-31T13:00:00.000Z",
      last_error: "timeout",
    });

    expect(pill(card)).toHaveTextContent("Delivering");
    expect(
      within(card).getByText("Last error (since recovered)"),
    ).toBeVisible();
  });
});

describe("Health page webhook card", () => {
  it("renders the card when the block is present", async () => {
    installDiagnosticsApiMock();
    renderApp("/health");

    expect(
      await screen.findByRole("region", { name: "Alert webhook" }),
    ).toBeInTheDocument();
  });

  it("omits the card from a backend that predates the block", async () => {
    installDiagnosticsApiMock({
      diagnostics: diagnostics({ webhook: undefined }),
    });
    renderApp("/health");

    await screen.findByRole("group", { name: "Health summary" });
    expect(screen.queryByRole("region", { name: "Alert webhook" })).toBeNull();
  });
});
