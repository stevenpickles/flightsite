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
 * sighting has ended with no position. The client does not see sightings
 * close, so it applies the backend's own rule: a sighting closes after
 * `sighting.close_s` of silence (default 600 s), and silence long enough to
 * close it is longer than the live set keeps an aircraft (`remove_s`, 60 s).
 * So leaving the live set is *not* the end: a Mode S contact that goes quiet
 * for a minute is removed, and may come back, with a position, in the same
 * sighting (`backend/src/flightsite/live/store.py`). A held alert therefore
 * survives an absence and is dropped only after its aircraft has been
 * continuously absent from the live set for the close bound — by then the
 * sighting has closed. The same bound covers an aircraft never seen at all,
 * which keeps the map bounded. The alert itself is still recorded —
 * Interesting panel, Alerts history, activity feed — and a dropped one is not
 * reported as notified, because no notification existed.
 *
 * The bound is read from `useNotificationStore.sightingCloseS`, mirrored from
 * `config.sighting.close_s` by `configSync.ts`; until the config has loaded it
 * is the backend default.
 *
 * **Scope: one tab, one page load.** The map is module state, like the dedupe
 * set it sits in front of; a reload forgets what was held, so an aircraft that
 * gains its position after a reload is not notified. That loss is accepted:
 * the alert is still on the Alerts page, and persisting a queue of
 * not-yet-shown notifications would be a second, durable delivery system for
 * a corner case.
 *
 * The live store is subscribed to only while something is held, so an idle
 * tab pays nothing per frame. Absence is timed on those same store changes,
 * which a connected tab sees about once a second.
 */

import { focusTarget } from "@/features/map/aircraft/lastKnown";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { useNotificationStore } from "@/features/notifications/store/useNotificationStore";
import type { ActivityEvent } from "@/lib/api/activity";

interface Held {
  event: ActivityEvent;
  /** When the aircraft was last found missing from the live set after being
   * present (or since it was held, if it was never there); `null` while it is
   * present. */
  absentSince: number | null;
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

/** How long, in milliseconds, an aircraft may be continuously absent from the
 * live set before its sighting has closed and its held alerts are dropped. */
function absenceBoundMs(): number {
  return useNotificationStore.getState().sightingCloseS * 1000;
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
    const present =
      useLiveAircraftStore.getState().aircraft[icao] !== undefined;
    forIcao.set(event.id, { event, absentSince: present ? null : now });
  }
  if (unsubscribe === null) {
    unsubscribe = useLiveAircraftStore.subscribe(() => {
      recheckHeldNotifications();
    });
  }
}

/**
 * Releases every held alert whose aircraft can now be shown, and drops the
 * ones whose aircraft has been gone for the sighting-close bound. Run on
 * every live-store change while anything is held; exported for tests.
 */
export function recheckHeldNotifications(now: number = Date.now()): void {
  const aircraft = useLiveAircraftStore.getState().aircraft;
  const bound = absenceBoundMs();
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
        entry.absentSince = null;
      } else if (entry.absentSince === null) {
        entry.absentSince = now;
      } else if (now - entry.absentSince >= bound) {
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
