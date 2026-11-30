/**
 * Delivery: one alert activity event in, at most one browser notification out
 * (SPEC §48, roadmap slice 040).
 *
 * Called from `features/live/useLiveConnection.ts` for every `activity`
 * frame, beside the store write that feeds the activity panel — the socket is
 * where live alerts actually arrive, and putting delivery anywhere downstream
 * would mean re-deriving "is this new?" from a store that resets on
 * connection loss.
 *
 * **Why this never prompts.** A WebSocket frame carries no user activation, so
 * calling `requestPermission()` from here would be refused by Firefox and
 * Safari outright — and would be precisely the unprompted request
 * `docs/SECURITY.md` §5 forbids. An alert that arrives without permission is
 * counted as suppressed and shown as such in Settings; the ask stays with the
 * two clicks that own it (the wizard's Finish, and the settings button).
 *
 * **Background and minimized tabs.** Nothing here consults
 * `document.hidden`. SPEC §48 requires notifications to work *"including
 * background/minimized tabs"* and asks for no suppression when the tab is
 * focused, so a match is delivered whichever state the tab is in — the
 * behaviour is then one rule rather than two, and the demo acceptance test can
 * observe it in a visible tab.
 *
 * **What goes back.** A notification that was actually shown is reported to
 * `POST /api/internal/alerts/matches/{id}/notified` (issue #104), which is the
 * only write path for `alert_matches.notified` and therefore the only reason
 * the Alerts page's "Notified" column can say anything but `false`. It happens
 * here rather than on the server because *here* is where the fact exists: the
 * backend broadcasting an event knows a socket took some bytes, while this
 * module knows whether a `Notification` was constructed. It is fire-and-forget
 * — see `reportNotified` below.
 *
 * Since ADR-0015 the socket is owned by the app shell, so this runs for a tab
 * parked on any FlightSite route — Analytics, Settings, the map — which is
 * the case SPEC §48 describes: a tab left open and then backgrounded. Only
 * the setup wizard, which renders outside the shell, delivers nothing.
 *
 * **Waiting for a position** (roadmap slice 133, SPEC §48 owner amendment of
 * 2026-11-30). An aircraft alert whose aircraft the map cannot show yet — a
 * Mode S-only contact with no position, current or last known — is not shown
 * at once: it is held (`lib/pending.ts`) and shown when the first position
 * arrives, so a click always lands on the aircraft. If its sighting ends
 * without one, the notification is never shown; the alert itself is still
 * recorded and listed as before. Two exceptions: a **critical-severity** alert
 * (such as an emergency squawk) is shown at once, position or not, because
 * being told promptly matters more than where the click lands — a Fable
 * ruling, pending the owner's confirmation (SPEC §48); and receiver
 * self-alerts have no aircraft and are never held.
 */

import {
  composeAlertNotification,
  composeSelfAlertNotification,
} from "@/features/notifications/lib/compose";
import {
  claimNotification,
  hasNotified,
} from "@/features/notifications/lib/dedupe";
import {
  canShowOnMap,
  holdUntilPositioned,
} from "@/features/notifications/lib/pending";
import { canNotify } from "@/features/notifications/lib/permission";
import {
  useNotificationStore,
  wantsSeverity,
} from "@/features/notifications/store/useNotificationStore";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { focusAircraftOnMap } from "@/features/map/store/useMapFocusRequestStore";
import type { ActivityEvent } from "@/lib/api/activity";
import type { AlertSeverity } from "@/lib/api/sightings";
import { markAlertMatchNotified } from "@/lib/api/alertMatches";
import { navigateTo } from "@/lib/navigation";

/**
 * Why an event did or did not become a notification.
 *
 * Returned rather than logged so the tests can assert the *reason*, and so the
 * three "the user would have wanted this" outcomes (`blocked`, `failed`) stay
 * distinguishable from the two where they would not (`disabled`, `muted`).
 */
export type DispatchOutcome =
  | "not-an-alert"
  | "disabled"
  | "muted"
  | "duplicate"
  | "blocked"
  | "held"
  | "failed"
  | "delivered";

/**
 * Severities shown at once even for an aircraft without a position (slice
 * 133). An emergency squawk is the alert a user must not be kept waiting for:
 * a prompt notification whose click opens a "No position" panel beats a tidy
 * one that arrives minutes later or never.
 */
const SHOWN_WITHOUT_POSITION: ReadonlySet<AlertSeverity> = new Set([
  "critical",
]);

/** Resolved at call time so `vi.stubGlobal` works and so an environment
 * without the API (jsdom, an insecure origin) is a `null` rather than a
 * `ReferenceError` on the socket's frame handler. */
function notificationApi(): typeof Notification | null {
  const candidate = (globalThis as { Notification?: unknown }).Notification;
  return typeof candidate === "function"
    ? (candidate as typeof Notification)
    : null;
}

/**
 * SPEC §48's *"clicking should open/select the aircraft in FlightSite where
 * practical"*.
 *
 * Three steps: focus brings the tab forward from the background case the
 * notification exists for; a route change brings it to the Live Map if it
 * was parked anywhere else (`lib/navigation` — the shell skips it when the
 * tab is already there), since ADR-0015 lets an alert arrive on any route
 * and a selection is only visible on the map; and `focusAircraftOnMap`
 * selects the ICAO — opening `AircraftDetailPanel` on it — and asks the map
 * to bring it into view, the same call `LiveMapJumpLink` makes. The
 * selection is made after the navigation so that it lands in a store the
 * map is about to read rather than one `AircraftLayer` is unmounting.
 *
 * The focus request is what issue #358 added. Before it, the click selected
 * the aircraft and left the camera wherever it was: an alert is usually for
 * an aircraft the user is *not* looking at, so the highlighted marker was
 * typically off screen. The rules that fire at sighting open (first-ever,
 * locally rare) often fire before the decoder has a position at all; since
 * slice 133 those notifications wait for one (see the module comment), so by
 * the time such a notification can be clicked there is somewhere to fly. A
 * critical alert is the exception and can be clicked with no position yet —
 * the map then flies there when the first one arrives, and meanwhile draws the
 * sighting's last known position if it has one (`map/aircraft/lastKnown.ts`).
 */
function focusAircraft(icao: string | null, path: string): void {
  try {
    globalThis.window?.focus();
  } catch {
    // A browser that refuses to focus (a policy some engines apply outside a
    // user gesture) must not stop the selection below from happening.
  }
  navigateTo(path);
  if (icao !== null) {
    focusAircraftOnMap(icao);
  }
}

/**
 * Tells the backend this match was actually shown —
 * `POST /api/internal/alerts/matches/{id}/notified` (issue #104).
 *
 * **Fire and forget, and after the fact.** The notification is already on the
 * user's screen by the time this runs; nothing about it depends on the
 * request, so this neither awaits nor throws. A failed marker leaves the
 * Alerts page's "Notified" column reading `false` for one row, which is a
 * strictly smaller problem than a rejected promise on the socket's frame
 * handler.
 *
 * `matchId` is `null` for an event from a backend older than the field, and
 * for anything that lost the key on the way here. There is then nothing to
 * report and nothing to log — a `null` is an absent identifier, not an error.
 *
 * The call is made *once* per delivery, which is once per event: the dedupe
 * claim above it has already run, so a repeated frame does not repost. Two
 * tabs still both post for the same match, and the endpoint is idempotent
 * precisely because they do.
 */
function reportNotified(matchId: number | null): void {
  if (matchId === null) {
    return;
  }
  void markAlertMatchNotified(matchId).catch((error: unknown) => {
    console.warn(
      "Could not mark alert match %d as notified: %s",
      matchId,
      error instanceof Error ? error.message : String(error),
    );
  });
}

/**
 * The body of a notification shown after being held for a position, with a
 * last line saying when the alert was actually raised. A notification reads
 * as "this is happening now"; one held for a couple of minutes (the usual case
 * for an alert that fires at sighting open, before the first position) should
 * say that it is not.
 *
 * A clock time, not an age: the text is frozen once shown, so "2m ago" would
 * keep saying so in the notification centre an hour later, and an age would
 * also mix the browser's clock with the receiver's. The time is in the
 * receiver's configured timezone (§3.2), like every other time FlightSite
 * shows, or the browser's own until the live picture has said which that is.
 * An unparseable `at` leaves the body as it was.
 */
function withAlertTime(body: string, at: string): string {
  const raised = new Date(at);
  if (Number.isNaN(raised.getTime())) {
    return body;
  }
  const timezone = useLiveAircraftStore.getState().receiver?.timezone;
  let clock: string;
  try {
    clock = new Intl.DateTimeFormat(undefined, {
      timeZone: timezone,
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(raised);
  } catch {
    // An IANA name this browser does not know: its own zone is the honest
    // fallback for a wall-clock time.
    clock = new Intl.DateTimeFormat(undefined, {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(raised);
  }
  const line = `Alert raised ${clock}`;
  return body === "" ? line : `${body}\n${line}`;
}

/**
 * Delivers one activity event as a notification if it should be, and reports
 * what happened.
 *
 * `released` is set only by the hold in `lib/pending.ts`, when it hands back
 * an event it held for a position: the body then also says at what time the
 * alert was raised.
 *
 * The gates run cheapest-first and, deliberately, **dedupe last among the
 * checks that consume it**: an event the user has muted or has no permission
 * for does not claim its id, so nothing is silently swallowed by a preference
 * that changes a moment later.
 *
 * A **held** event (no position yet, see the module comment) has not claimed
 * its id either, and is not counted anywhere: it is not delivered, and it is
 * not *suppressed* in the Settings sense — that counter means "the browser
 * would not let FlightSite show something the user wanted", and a hold is the
 * owner's own delivery rule. When it is released, `lib/pending.ts` calls back
 * into this function, so every gate above is re-checked at the moment of
 * showing; one that is dropped instead (its sighting ended with no position)
 * is likewise counted nowhere and never reported as notified.
 */
export function dispatchAlertNotification(
  event: ActivityEvent,
  released: boolean = false,
): DispatchOutcome {
  const store = useNotificationStore.getState();
  const units = useLiveAircraftStore.getState().receiver?.units ?? "aviation";

  // Roadmap slice 088: a receiver self-alert takes the same path — the
  // same switches, permission, dedupe and delivery counters — composed by
  // its own function because it describes the station, not an aircraft.
  const content =
    composeAlertNotification(event, units) ??
    composeSelfAlertNotification(event, store.feederSelfAlerts);
  if (content === null) {
    return "not-an-alert";
  }
  if (!store.preferences.enabled) {
    return "disabled";
  }
  if (!wantsSeverity(store.preferences, content.severity)) {
    return "muted";
  }

  // Read fresh rather than trusting the mirrored value: the user can grant or
  // revoke permission in the browser's own UI at any moment, and a stale
  // "granted" would mean constructing a notification that throws.
  const permission = store.refreshPermission();
  if (!canNotify(permission)) {
    store.recordSuppressed();
    return "blocked";
  }

  const api = notificationApi();
  if (api === null) {
    store.recordSuppressed();
    return "blocked";
  }

  if (hasNotified(event.id)) {
    return "duplicate";
  }

  if (
    content.icao !== null &&
    !SHOWN_WITHOUT_POSITION.has(content.severity) &&
    !canShowOnMap(content.icao)
  ) {
    holdUntilPositioned(content.icao, event, (ready) => {
      dispatchAlertNotification(ready, true);
    });
    return "held";
  }

  if (!claimNotification(event.id)) {
    return "duplicate";
  }

  try {
    const notification = new api(content.title, {
      body: released ? withAlertTime(content.body, event.at) : content.body,
      tag: content.tag,
    });
    notification.onclick = () => {
      focusAircraft(content.icao, content.path);
      notification.close();
    };
    store.recordDelivered();
    // Only here: the `Notification` constructor returned, so a notification
    // genuinely exists. Every earlier return — muted, blocked, duplicate —
    // is a path on which nothing was shown, and `notified` would be a lie.
    reportNotified(content.matchId);
    return "delivered";
  } catch (error) {
    store.recordError(
      error instanceof Error ? error.message : "Notification failed",
    );
    return "failed";
  }
}
