/**
 * Component-level axe checks (roadmap slice 048, SPEC §80).
 *
 * The CI-gated sweep over the main flows lives in the E2E suite
 * (`e2e/tests/05-accessibility.spec.ts`), which is where contrast can
 * actually be measured — jsdom has no layout or real cascade, so axe skips
 * the color rules here. This file covers the complement: component states
 * that are awkward to drive from a full-stack E2E run (an open modal, a
 * save bar mid-error) and the specific components slice 048 changed, so an
 * ARIA or labelling regression fails fast in the unit suite rather than
 * waiting on a Docker stack.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { axe } from "vitest-axe";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ShortcutSheet } from "@/components/shell/ShortcutSheet";
import { TooltipProvider } from "@/components/ui/tooltip";
import { AlertHistorySection } from "@/features/alerts/components/AlertHistorySection";
import { PresetSelector } from "@/features/analytics/components/PresetSelector";
import { BasemapSwitcher } from "@/features/map/BasemapSwitcher";
import { ClosureReasonTooltip } from "@/features/sightings/components/ClosureReasonTooltip";
import { ConfirmDangerDialog } from "@/features/settings/components/ConfirmDangerDialog";
import { RestartRequiredBadge } from "@/features/settings/components/RestartRequiredBadge";
import { SectionSaveBar } from "@/features/settings/components/SectionSaveBar";
import { SettingsSection } from "@/features/settings/components/SettingsSection";
import { MetadataSection } from "@/features/settings/sections/MetadataSection";
import { alertMatch, installAlertsApiMock } from "@/test/alertsApiMock";
import {
  defaultFlightSiteConfig,
  installConfigApiMock,
} from "@/test/configApiMock";
import { ShareControls } from "@/lib/share/ShareControls";
import { useShortcutSheetStore } from "@/lib/shortcuts/useShortcutSheetStore";

/** axe's own async work plus jsdom is slower than the 5s default. */
const AXE_TIMEOUT = 20_000;

/**
 * Asserts a clean axe run, reporting the rule id and the offending selectors
 * on failure.
 *
 * Deliberately not `vitest-axe`'s `toHaveNoViolations` matcher: that ships a
 * `declare global { namespace Vi }` augmentation for an older Vitest
 * assertion interface, which this project's Vitest 4 no longer resolves
 * (`tsc` rejects the matcher as unknown). Comparing the violation list
 * directly needs no type augmentation and prints the same detail.
 */
async function expectNoViolations(container: HTMLElement): Promise<void> {
  const results = await axe(container);
  const summary = results.violations.map(
    (violation: (typeof results.violations)[number]) => ({
      id: violation.id,
      help: violation.help,
      nodes: violation.nodes.map((node: (typeof violation.nodes)[number]) =>
        node.target.join(" "),
      ),
    }),
  );
  expect(summary).toEqual([]);
}

describe("component accessibility", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it(
    "the analytics preset selector is a well-formed radiogroup",
    async () => {
      const { container } = render(
        <PresetSelector preset="7d" onChange={() => {}} />,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the basemap switcher is a well-formed radiogroup",
    async () => {
      const { container } = render(<BasemapSwitcher />);
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the settings save bar is accessible in its error state",
    async () => {
      const { container } = render(
        <SectionSaveBar
          isDirty
          isPending={false}
          justSaved={false}
          errorMessage="Could not save the section."
          hasBlockingError={false}
          onSave={() => {}}
        />,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the settings save bar is accessible in its saved state",
    async () => {
      const { container } = render(
        <SectionSaveBar
          isDirty={false}
          isPending={false}
          justSaved
          errorMessage={null}
          hasBlockingError={false}
          onSave={() => {}}
        />,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the open danger-confirmation dialog is accessible",
    async () => {
      const { container } = render(
        <ConfirmDangerDialog
          open
          onClose={() => {}}
          title="Clear Metadata Cache"
          confirmPhrase="CLEAR METADATA"
          confirmLabel="Clear Metadata Cache"
          pendingLabel="Clearing…"
          isPending={false}
          onConfirm={() => {}}
        >
          <p>This removes every cached metadata row.</p>
        </ConfirmDangerDialog>,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "a restart-badged settings section is accessible",
    async () => {
      const { container } = render(
        <SettingsSection
          id="a-section"
          title="A section"
          description="Every setting here waits for a restart."
          restartRequired
        >
          <p>Body.</p>
        </SettingsSection>,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "a field-level restart badge is a valid description target",
    async () => {
      // The section-level badge is announced as text beside its heading; a
      // field-level one is only reachable through `aria-describedby`, so the
      // reference has to actually resolve (axe's aria-valid-attr-value).
      const { container } = render(
        <>
          <label htmlFor="a-field">A field</label>
          <input id="a-field" aria-describedby="a-field-restart" />
          <RestartRequiredBadge id="a-field-restart" />
        </>,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the closure-reason tooltip trigger is a properly-roled control",
    async () => {
      const { container } = render(
        <TooltipProvider>
          <ClosureReasonTooltip reason="gap_timeout" />
        </TooltipProvider>,
      );
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the open '?' shortcut sheet is accessible (roadmap slice 082)",
    async () => {
      useShortcutSheetStore.setState({ open: true });
      const { container } = render(<ShortcutSheet />);
      await expectNoViolations(container);
      useShortcutSheetStore.setState({ open: false });
    },
    AXE_TIMEOUT,
  );

  it(
    "the share controls, including the open QR popover, are accessible (roadmap slice 082)",
    async () => {
      const user = userEvent.setup();
      const { container } = render(
        <ShareControls
          url="https://flightsite.local/aircraft/ae1463"
          title="RCH471"
        />,
      );
      await user.click(screen.getByRole("button", { name: /qr code/i }));
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the settings metadata sources skeleton is a named status (#386)",
    async () => {
      // A fetch that never resolves pins the section in its pending state.
      vi.stubGlobal("fetch", () => new Promise<Response>(() => {}));
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const { container } = render(
        <QueryClientProvider client={queryClient}>
          <MetadataSection timezone="UTC" config={defaultFlightSiteConfig()} />
        </QueryClientProvider>,
      );
      expect(
        screen.getByRole("status", { name: "Loading metadata sources" }),
      ).toBeInTheDocument();
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the metadata card's auto-update field is labelled, in both valid and invalid states (slice 143)",
    async () => {
      installConfigApiMock();
      const user = userEvent.setup();
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const { container } = render(
        <QueryClientProvider client={queryClient}>
          <MetadataSection timezone="UTC" config={defaultFlightSiteConfig()} />
        </QueryClientProvider>,
      );
      const input = await screen.findByRole("textbox", {
        name: /automatic update interval/i,
      });
      await expectNoViolations(container);
      await user.clear(input);
      await user.type(input, "3");
      expect(await screen.findByText(/between 7 and 365/i)).toBeInTheDocument();
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );

  it(
    "the alert history is a named region when narrowed to one rule (#398)",
    async () => {
      installAlertsApiMock({ matches: [alertMatch()] });
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const { container } = render(
        <QueryClientProvider client={queryClient}>
          <MemoryRouter>
            <AlertHistorySection
              ruleFilter={{ id: 1, name: "Military aircraft" }}
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(
        await screen.findByRole("region", {
          name: "Alert history: Military aircraft",
        }),
      ).toBeInTheDocument();
      await expectNoViolations(container);
    },
    AXE_TIMEOUT,
  );
});
