/**
 * Turning a {@link FeederState} into the health area's shared presentation
 * vocabulary (roadmap slice 077) — the same `StatusTone`/label pattern
 * `features/health/lib/status.ts` established, reused rather than
 * duplicated since this page sits right beside Health and Receiver and
 * should read as the same app.
 */
import { Unplug, type LucideIcon } from "lucide-react";

import type { StatusTone } from "@/features/health/components/StatusPill";
import type {
  FeederEntry,
  FeederNotSendingReason,
  FeederObservability,
  FeederState,
} from "@/lib/api/feeders";

export interface StatusPresentation {
  tone: StatusTone;
  label: string;
  /** Only set where the tone's own icon would make two states look alike. */
  icon?: LucideIcon;
}

/** Roadmap slice 107 (issue #290): a feeder whose own status reads fine but
 * which is forwarding nothing. `warn` like Degraded — something needs a look
 * — but its own word and icon, so the two never read alike in greyscale
 * (SPEC §80), and never `bad`: the feeder is not offline, the decoder is. */
export const NOT_SENDING_PRESENTATION: StatusPresentation = {
  tone: "warn",
  label: "Not sending",
  icon: Unplug,
};

const NOT_SENDING_REASON: Record<FeederNotSendingReason, string> = {
  decoder_down:
    "The local decoder is down, so this feeder has nothing to forward — whatever its own status says.",
  decoder_silent:
    "The local decoder decoded no messages in the last minute, so this feeder has nothing to forward.",
  no_data_sent:
    "The feeder reports it is online, but its sent-bytes count has not moved since its previous report.",
};

/** The card's one-sentence explanation of a not-sending reason. */
export function notSendingExplanation(reason: FeederNotSendingReason): string {
  return NOT_SENDING_REASON[reason];
}

/** What a feeder card's pill shows: the committed state, unless the backend
 * judged an up/degraded feeder to be forwarding nothing. `down`/`unknown`
 * always win — the backend never sets the overlay on them, and if one ever
 * did, offline and unseen are the stronger claims. */
export function feederPresentation(
  feeder: Pick<FeederEntry, "state" | "not_sending">,
): StatusPresentation {
  if (
    feeder.not_sending != null &&
    (feeder.state === "up" || feeder.state === "degraded")
  ) {
    return NOT_SENDING_PRESENTATION;
  }
  return feederStatePresentation(feeder.state);
}

const FEEDER_STATE: Record<FeederState, StatusPresentation> = {
  up: { tone: "ok", label: "Up" },
  degraded: { tone: "warn", label: "Degraded" },
  down: { tone: "bad", label: "Down" },
  unknown: { tone: "unknown", label: "Unknown" },
};

export function feederStatePresentation(
  state: FeederState,
): StatusPresentation {
  return FEEDER_STATE[state];
}

/** The worst (most concerning) of a set of feeder states — for
 * `FeedersSummaryCard`'s single roll-up pill. Order matches the tone
 * severity `StatusPill` renders: a problem anywhere outranks an unknown
 * anywhere, which outranks everything being degraded, which outranks a
 * clean "up" across the board. An empty list reads as `"unknown"` — no
 * feeders configured is not the same claim as "every feeder is healthy". */
const SEVERITY: readonly FeederState[] = ["down", "degraded", "unknown", "up"];

export function worstFeederState(states: readonly FeederState[]): FeederState {
  if (states.length === 0) {
    return "unknown";
  }
  for (const candidate of SEVERITY) {
    if (states.includes(candidate)) {
      return candidate;
    }
  }
  return "unknown";
}

/** A feeder's socket-off explanation (design record: "an observability note
 * when `none`: 'Needs the Docker socket — see Settings'") — `null` for any
 * other observability, so the card only ever shows this note when it is
 * actually true. */
export function observabilityNote(
  observability: FeederObservability,
): string | null {
  return observability === "none"
    ? "Needs the Docker socket — see Settings"
    : null;
}
