/**
 * Alert notifications held back until their aircraft has a position (roadmap
 * slice 133, SPEC §48 owner amendment of 2026-11-30).
 *
 * A notification exists to be clicked, and a click selects the aircraft and
 * flies the map to it. For an aircraft heard only in Mode S there is nowhere
 * to fly: the owner clicked one and got a "No position" panel. Their decision
 * — *"Wait for a position"* — is implemented here: an aircraft alert whose
 * aircraft cannot be shown on the map is parked, keyed by ICAO, and released
 * to `dispatch.ts` the moment the live picture gives it a place.
 *
 * **What counts as a place** is exactly what the click would fly to:
 * `focusTarget` (`map/aircraft/lastKnown.ts`) asked as if the aircraft were
 * selected. That is the live record's current position, or — only for the
 * aircraft that already *is* selected, since only its sighting path has been
 * backfilled into the client — the last known point of its current sighting.
 * Nothing is fetched for this: an unselected aircraft without a live position
 * simply waits.
 *
 * **When a held alert is dropped instead**, never to be shown: when its
 * aircraft leaves the live set (`removed` on the socket, or a snapshot that no
 * longer lists it — the sighting is ending, and it ended with no position);
 * and when its aircraft never appears in the live set at all within
 * {@link NEVER_SEEN_GRACE_MS}, which bounds the map against an event for an
 * airframe the client will never hear about. The alert itself is still
 * recorded — Interesting panel, Alerts history, activity feed — and a dropped
 * one is not reported as notified, because no notification existed.
 *
 * **Scope: one tab, one page load.** The map is module state, like the dedupe
 * set it sits in front of; a reload forgets what was held, so an aircraft that
 * gains its position after a reload is not notified. That loss is accepted:
 * the alert is still on the Alerts page, and persisting a queue of
 * not-yet-shown notifications would be a second, durable delivery system for
 * a corner case.
 *
 * The live store is subscribed to only while something is held, so an idle
 * tab pays nothing per frame.
 */

import { focusTarget } from "@/features/map/aircraft/lastKnown";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import type { ActivityEvent } from "@/lib/api/activity";

/** How long a held alert waits for its aircraft to appear in the live set at
 * all before it is dropped. Generous: the activity feed is flushed on its own
 * interval and normally arrives *after* the aircraft's first delta, so this
 * only ever fires for an event the client will never see an aircraft for. */
export const NEVER_SEEN_GRACE_MS = 60_000;

interface Held {
  event: ActivityEvent;
  /** When it was held, for {@link NEVER_SEEN_GRACE_MS}. */
  heldAt: number;
  /** Whether the aircraft's live record has been seen since. */
  seen: boolean;
}

/** ICAO → event id → held alert. Keyed by id within an ICAO so a repeated
 * frame for the same match is held once, not twice. */
const held = new Map<string, Map<number, Held>>();

let release: ((event: ActivityEvent) => void) | null = null;
let unsubscribe: (() => void) | null = null;

/**
 * Whether the map could show `icao` right now, by the same rule the
 * notification's click uses to move the camera.
 */
export function canShowOnMap(icao: string): boolean {
  const live = useLiveAircraftStore.getState();
  return (
    focusTarget({
      aircraft: live.aircraft,
      selectedIcao: icao,
      track: live.track,
    }) !== null
  );
}

/**
 * Parks `event` until its aircraft (`icao`) can be shown on the map, then
 * hands it to `onReady` — once. `onReady` is the dispatcher itself, so the
 * user's switches, severity choices and permission are re-checked at the
 * moment of showing, not at the moment of holding.
 */
export function holdUntilPositioned(
  icao: string,
  event: ActivityEvent,
  onReady: (event: ActivityEvent) => void,
  now: number = Date.now(),
): void {
  release = onReady;
  let forIcao = held.get(icao);
  if (forIcao === undefined) {
    forIcao = new Map();
    held.set(icao, forIcao);
  }
  if (!forIcao.has(event.id)) {
    forIcao.set(event.id, {
      event,
      heldAt: now,
      seen: useLiveAircraftStore.getState().aircraft[icao] !== undefined,
    });
  }
  if (unsubscribe === null) {
    unsubscribe = useLiveAircraftStore.subscribe(() => {
      recheckHeldNotifications();
    });
  }
}

/**
 * Releases every held alert whose aircraft can now be shown, and drops the
 * ones whose aircraft has gone. Run on every live-store change while anything
 * is held; exported for tests.
 */
export function recheckHeldNotifications(now: number = Date.now()): void {
  const aircraft = useLiveAircraftStore.getState().aircraft;
  const ready: ActivityEvent[] = [];
  for (const [icao, forIcao] of held) {
    const present = aircraft[icao] !== undefined;
    if (present && canShowOnMap(icao)) {
      for (const entry of forIcao.values()) {
        ready.push(entry.event);
      }
      held.delete(icao);
      continue;
    }
    for (const [id, entry] of forIcao) {
      if (present) {
        entry.seen = true;
      } else if (entry.seen || now - entry.heldAt > NEVER_SEEN_GRACE_MS) {
        forIcao.delete(id);
      }
    }
    if (forIcao.size === 0) {
      held.delete(icao);
    }
  }
  if (held.size === 0 && unsubscribe !== null) {
    unsubscribe();
    unsubscribe = null;
  }
  // After the bookkeeping, so a release that re-enters `holdUntilPositioned`
  // (a preference changed in between) finds a consistent map.
  const onReady = release;
  if (onReady !== null) {
    for (const event of ready) {
      onReady(event);
    }
  }
}

/** How many alerts are held, across all aircraft. */
export function heldNotificationCount(): number {
  let count = 0;
  for (const forIcao of held.values()) {
    count += forIcao.size;
  }
  return count;
}

/** Forgets everything held — for tests, like `resetNotificationDedupe`. */
export function resetHeldNotifications(): void {
  held.clear();
  if (unsubscribe !== null) {
    unsubscribe();
    unsubscribe = null;
  }
  release = null;
}
