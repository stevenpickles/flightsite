import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { SdrWatchdogHealthCard } from "@/features/health/components/SdrWatchdogHealthCard";
import type { DiagnosticsSdrWatchdog } from "@/lib/api/diagnostics";

function watchdog(
  overrides: Partial<DiagnosticsSdrWatchdog> = {},
): DiagnosticsSdrWatchdog {
  return {
    status: "ok",
    schema_version: 1,
    updated_at: "2026-11-28T11:59:58.000Z",
    age_s: 2,
    dry_run: false,
    budget_left: 5,
    dongle: { present: true, reappearances: 2 },
    decoder: { live: true, last_advance_age_s: 1.4 },
    last_action: {
      at: "2026-11-28T11:49:58.000Z",
      target: "ultrafeeder",
      reason: "reappeared",
      attempt: 1,
      dry_run: false,
      ok: true,
    },
    ...overrides,
  };
}

const EMPTY: Partial<DiagnosticsSdrWatchdog> = {
  schema_version: null,
  updated_at: null,
  age_s: null,
  dry_run: null,
  budget_left: null,
  dongle: null,
  decoder: null,
  last_action: null,
};

function renderCard(overrides: Partial<DiagnosticsSdrWatchdog> = {}) {
  render(
    <SdrWatchdogHealthCard watchdog={watchdog(overrides)} timezone="UTC" />,
  );
  return screen.getByRole("region", { name: "SDR watchdog" });
}

function pill(card: HTMLElement): HTMLElement {
  return card.querySelector("[data-tone]") as HTMLElement;
}

describe("SdrWatchdogHealthCard", () => {
  it("shows a running watchdog's figures", () => {
    const card = renderCard();
    const scoped = within(card);

    expect(pill(card)).toHaveTextContent("Running");
    expect(pill(card)).toHaveAttribute("data-tone", "ok");
    expect(scoped.getByText("Present")).toBeInTheDocument();
    expect(scoped.getByText("Live (samples advancing)")).toBeInTheDocument();
    expect(scoped.getByText("Restarts left this hour")).toBeInTheDocument();
    expect(scoped.getByText("5")).toBeInTheDocument();
    expect(
      scoped.getByText(/Restarted ultrafeeder — dongle reappeared at/),
    ).toBeInTheDocument();
  });

  it("calls not installed a calm, explained state rather than an error", () => {
    const card = renderCard({ status: "not_installed", ...EMPTY });

    expect(pill(card)).toHaveTextContent("Not installed");
    expect(pill(card)).toHaveAttribute("data-tone", "idle");
    expect(within(card).getByText(/SDR dongle resilience/)).toBeInTheDocument();
    expect(within(card).queryByText("Dongle")).not.toBeInTheDocument();
  });

  it("warns, in words, when the watchdog stopped reporting", () => {
    const card = renderCard({ status: "stale", age_s: 3600 });

    expect(pill(card)).toHaveTextContent("Not reporting");
    expect(pill(card)).toHaveAttribute("data-tone", "warn");
    expect(within(card).getByText(/stopped updating/)).toBeInTheDocument();
    // The last figures it wrote are still shown — but as history, muted.
    expect(within(card).getByText("Present")).toBeInTheDocument();
    expect(
      within(card).getByText("Dongle (as of last report)"),
    ).toBeInTheDocument();
    expect(
      within(card).getByText("Decoder (as of last report)"),
    ).toBeInTheDocument();
    expect(within(card).getByTestId("sdr-watchdog-figures")).toHaveClass(
      "text-muted-foreground",
    );
  });

  it("labels current figures plainly while the watchdog reports", () => {
    const card = renderCard();
    expect(within(card).getByText("Dongle")).toBeInTheDocument();
    expect(
      within(card).queryByText(/as of last report/),
    ).not.toBeInTheDocument();
  });

  it("warns when slice 105's watchdog is not armed yet", () => {
    const card = renderCard({ armed: false });

    expect(pill(card)).toHaveTextContent("Not armed");
    expect(pill(card)).toHaveAttribute("data-tone", "warn");
    expect(
      within(card).getByText(/will not restart the decoder until it has seen/),
    ).toBeInTheDocument();
  });

  it("reads armed or absent as running", () => {
    expect(pill(renderCard({ armed: true }))).toHaveTextContent("Running");
  });

  it("shows an unknown reason token verbatim, even a prototype name", () => {
    const card = renderCard({
      last_action: {
        at: null,
        target: "ultrafeeder",
        reason: "constructor",
        attempt: 1,
        dry_run: false,
        ok: true,
      },
    });
    expect(
      within(card).getByText("Restarted ultrafeeder — constructor"),
    ).toBeInTheDocument();
  });

  it("names an unknown format", () => {
    expect(
      pill(renderCard({ status: "unsupported_version", ...EMPTY })),
    ).toHaveTextContent("Unknown format");
  });

  it("names an unreadable file", () => {
    expect(
      pill(renderCard({ status: "unreadable", ...EMPTY })),
    ).toHaveTextContent("Unreadable");
  });

  it("says when it is only rehearsing and when a restart failed", () => {
    const card = renderCard({
      dry_run: true,
      last_action: {
        at: null,
        target: "ultrafeeder",
        reason: "not_live",
        attempt: 2,
        dry_run: true,
        ok: false,
      },
    });

    expect(pill(card)).toHaveTextContent("Running (dry run)");
    expect(
      within(card).getByText(
        "Would restart ultrafeeder (failed) — decoder stopped processing samples",
      ),
    ).toBeInTheDocument();
  });

  it("reads absent figures as not available, never as zero", () => {
    const card = renderCard({
      dongle: { present: null, reappearances: null },
      decoder: null,
      budget_left: null,
      last_action: null,
    });

    expect(
      within(card).getByText("None since the watchdog started"),
    ).toBeInTheDocument();
    expect(within(card).queryByText("0")).not.toBeInTheDocument();
  });
});
