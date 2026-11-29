import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { StatusPill } from "./StatusPill";

describe("StatusPill", () => {
  it("colours the warn tone with the contrast-checked warning token", () => {
    render(<StatusPill tone="warn" label="Not sending" />);
    const pill = screen.getByText("Not sending");
    expect(pill).toHaveAttribute("data-tone", "warn");
    // `text-amber-600` measured ~3.2:1 on the light card, under WCAG AA
    // (issue #324); `--warning` is tuned per theme.
    expect(pill.className).toContain("text-warning");
    expect(pill.className).not.toContain("amber");
  });
});
