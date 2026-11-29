import { describe, expect, it } from "vitest";

import {
  feederPresentation,
  feederStatePresentation,
  NOT_SENDING_PRESENTATION,
  notSendingExplanation,
  observabilityNote,
  worstFeederState,
} from "@/features/feeders/lib/status";

describe("feederPresentation (slice 107)", () => {
  const notSending = {
    reason: "decoder_down" as const,
    since: "2026-09-26T14:00:00.000Z",
  };

  it("shows Not sending over an up or degraded feeder, with its own icon", () => {
    expect(feederPresentation({ state: "up", not_sending: notSending })).toBe(
      NOT_SENDING_PRESENTATION,
    );
    expect(
      feederPresentation({ state: "degraded", not_sending: notSending }),
    ).toBe(NOT_SENDING_PRESENTATION);
    expect(NOT_SENDING_PRESENTATION.label).toBe("Not sending");
    expect(NOT_SENDING_PRESENTATION.icon).toBeDefined();
  });

  it("lets down and unknown win, and is the plain state otherwise", () => {
    expect(
      feederPresentation({ state: "down", not_sending: notSending }).label,
    ).toBe("Down");
    expect(
      feederPresentation({ state: "unknown", not_sending: notSending }).label,
    ).toBe("Unknown");
    expect(feederPresentation({ state: "up", not_sending: null }).label).toBe(
      "Up",
    );
    // A backend older than slice 107 sends no `not_sending` key at all.
    expect(feederPresentation({ state: "up" }).label).toBe("Up");
  });

  it("explains every reason in words", () => {
    expect(notSendingExplanation("decoder_down")).toMatch(/decoder is down/);
    expect(notSendingExplanation("decoder_silent")).toMatch(/no messages/);
    expect(notSendingExplanation("no_data_sent")).toMatch(/has not moved/);
  });
});

describe("feederStatePresentation", () => {
  it("maps every state to a tone and label", () => {
    expect(feederStatePresentation("up")).toEqual({ tone: "ok", label: "Up" });
    expect(feederStatePresentation("degraded")).toEqual({
      tone: "warn",
      label: "Degraded",
    });
    expect(feederStatePresentation("down")).toEqual({
      tone: "bad",
      label: "Down",
    });
    expect(feederStatePresentation("unknown")).toEqual({
      tone: "unknown",
      label: "Unknown",
    });
  });
});

describe("worstFeederState", () => {
  it("is unknown for an empty list", () => {
    expect(worstFeederState([])).toBe("unknown");
  });

  it("prefers down over everything else", () => {
    expect(worstFeederState(["up", "degraded", "down", "unknown"])).toBe(
      "down",
    );
  });

  it("prefers degraded over unknown and up", () => {
    expect(worstFeederState(["up", "unknown", "degraded"])).toBe("degraded");
  });

  it("prefers unknown over up", () => {
    expect(worstFeederState(["up", "unknown"])).toBe("unknown");
  });

  it("is up only when every state is up", () => {
    expect(worstFeederState(["up", "up"])).toBe("up");
  });
});

describe("observabilityNote", () => {
  it("explains the socket-off case", () => {
    expect(observabilityNote("none")).toBe(
      "Needs the Docker socket — see Settings",
    );
  });

  it("is null for http and docker observability", () => {
    expect(observabilityNote("http")).toBeNull();
    expect(observabilityNote("docker")).toBeNull();
  });
});
