/**
 * Consumes the map focus request (`useMapFocusRequestStore`, issue #358):
 * eases the camera to the selected aircraft once, as soon as there is
 * somewhere to go.
 *
 * Re-checked whenever the request or the live picture changes, because the
 * thing being waited for usually arrives in a frame: the request is made
 * before the map has mounted (a notification clicked from another route), or
 * before the aircraft has a position (an alert fired at sighting open, before
 * the first CPR decode), or before the track backfill has supplied a last
 * known one. Each check resolves to one of three outcomes:
 *
 * - the request names something other than the current selection — a later
 *   click or a deselect moved on — so it is dropped;
 * - there is a position (current, else last known, `lastKnown.ts`) — the map
 *   eases there, keeping its zoom, and the request is spent;
 * - there is none yet — it stays pending.
 *
 * A pending request is also dropped when the aircraft's live record, once
 * seen, disappears (it was removed from the live set: there is nothing left
 * to wait for), and when the user recentres on the receiver
 * (`RecenterButton`, an explicit camera action of their own).
 *
 * On the phone layout the detail sheet opens at its half snap over the bottom
 * of the map, so the move is *offset* upwards by a quarter of the map's
 * height: the aircraft lands in the middle of the half still visible above the
 * sheet rather than underneath it. An `offset`, deliberately, and never
 * `padding`: MapLibre keeps an `easeTo` padding once the transition ends, so
 * it would leak into every later camera move (a recentre would put the
 * receiver in the top half too), surviving the sheet closing and even a
 * crossing to the desktop layout. An offset applies to this move only.
 *
 * On desktop the floating detail panel covers the right edge, so the move is
 * offset left by half its width (measured, or the last-known width when the
 * panel is not mounted yet: `mapOverlays.ts`, issue #374). Again an `offset`,
 * never `padding`. When that centre is covered by another marked overlay (the
 * Interesting panel, an open FilterDrawer) the aircraft lands in the centre of
 * the largest uncovered rectangle instead (`computeFocusOffset`, issue #411).
 *
 * A request made `onlyIfOffscreen` (keyboard cycling, the Interesting list)
 * is spent without moving when the aircraft is already inside the visible
 * map (on the phone, the part above the sheet; on desktop, not under the
 * detail or Interesting panel), so stepping through
 * aircraft that are in view never lurches the camera.
 *
 * A pending request yields to the user: a pan or zoom they make while waiting
 * cancels it, so an aircraft that only decodes a position minutes later does
 * not yank a map they have since moved somewhere else. Only user-initiated
 * moves carry an `originalEvent`; the camera's own `easeTo` does not, so this
 * hook's move never cancels anything.
 *
 * Like the rest of the layer it never re-renders React: both stores are read
 * through `getState()` from subscriptions.
 */

import type { Map as MapLibreMap, MapLibreEvent } from "maplibre-gl";
import { useEffect, useRef } from "react";

import { useIsMobile } from "@/components/shell/useIsMobile";

import { focusTarget } from "@/features/map/aircraft/lastKnown";
import {
  computeFocusOffset,
  measureOverlays,
  type MapOverlays,
} from "@/features/map/aircraft/mapOverlays";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { useMapInstance } from "@/features/map/MapInstanceContext";
import { useMapFocusRequestStore } from "@/features/map/store/useMapFocusRequestStore";

type MoveStartEvent = MapLibreEvent<
  MouseEvent | TouchEvent | WheelEvent | undefined
>;

/** The share of the map's height the phone detail sheet covers at its default
 * (half) snap — `SNAP_HEIGHT_CLASS.half` in `AircraftDetailPanel`. */
const PHONE_SHEET_SHARE = 0.5;

/** Pixels kept clear at each edge: an aircraft hugging the border counts as
 * off screen, since its marker and label would be clipped. */
const VISIBLE_MARGIN_PX = 24;

/**
 * Whether `center` is inside the part of the map the user can actually see
 * (issue #362). On the phone layout the detail sheet covers the bottom
 * `PHONE_SHEET_SHARE` of the map, so only the upper part counts, the same
 * region the focus move itself centres within.
 */
function isInView(
  map: MapLibreMap,
  center: [number, number],
  isMobile: boolean,
  overlays: MapOverlays | null,
): boolean {
  const container = map.getContainer();
  const width = container.clientWidth;
  const height = container.clientHeight;
  const visibleHeight = isMobile ? height * (1 - PHONE_SHEET_SHARE) : height;
  const point = map.project(center);
  if (
    point.x < VISIBLE_MARGIN_PX ||
    point.x > width - VISIBLE_MARGIN_PX ||
    point.y < VISIBLE_MARGIN_PX ||
    point.y > visibleHeight - VISIBLE_MARGIN_PX
  ) {
    return false;
  }
  // Desktop overlays (issue #374), with the same margin as the map's edges.
  return !(overlays?.rects ?? []).some(
    (rect) =>
      point.x >= rect.left - VISIBLE_MARGIN_PX &&
      point.x <= rect.right + VISIBLE_MARGIN_PX &&
      point.y >= rect.top - VISIBLE_MARGIN_PX &&
      point.y <= rect.bottom + VISIBLE_MARGIN_PX,
  );
}

export function useFocusSelectedAircraft(): void {
  const { map } = useMapInstance();
  const isMobile = useIsMobile();
  // Read by the subscriptions below, which must not be re-created on a
  // breakpoint crossing.
  const isMobileRef = useRef(isMobile);
  useEffect(() => {
    isMobileRef.current = isMobile;
  }, [isMobile]);

  useEffect(() => {
    if (!map) {
      return undefined;
    }
    // Which request has had its live record seen, so a record that then
    // disappears (removed from the live set) drops the request, while one
    // that has not arrived yet does not. It belongs to one request: reset
    // whenever the request is spent, cleared (from anywhere — the clear
    // re-runs `tryFocus` with no request) or names another ICAO, so a later
    // request for the same aircraft waits for its record afresh.
    let seenFor: string | null = null;
    const endRequest = () => {
      seenFor = null;
      useMapFocusRequestStore.getState().clearFocus();
    };
    const tryFocus = () => {
      const request = useMapFocusRequestStore.getState().icao;
      if (request === null) {
        seenFor = null;
        return;
      }
      if (seenFor !== null && seenFor !== request) {
        seenFor = null;
      }
      const live = useLiveAircraftStore.getState();
      if (live.selectedIcao !== request) {
        endRequest();
        return;
      }
      if (live.aircraft[request] !== undefined) {
        seenFor = request;
      } else if (seenFor === request) {
        endRequest();
        return;
      }
      const target = focusTarget(live);
      if (target === null) {
        return;
      }
      const onlyIfOffscreen =
        useMapFocusRequestStore.getState().onlyIfOffscreen;
      endRequest();
      const center: [number, number] = [target.lon, target.lat];
      // An in-flight move counts as not in view: the aircraft may project
      // inside the current transform yet be carried off screen by the ease.
      // Measured now, synchronously: this runs from the store subscription,
      // before React commits the detail panel this selection opens, so
      // `measureOverlays` stands in for a panel not mounted yet. No rAF: it
      // is paused in a hidden tab.
      const overlays = isMobileRef.current
        ? null
        : measureOverlays(map.getContainer());
      if (
        onlyIfOffscreen &&
        !map.isMoving() &&
        isInView(map, center, isMobileRef.current, overlays)
      ) {
        return;
      }
      if (isMobileRef.current) {
        const height = map.getContainer().clientHeight;
        map.easeTo({
          center,
          offset: [0, -Math.round((height * PHONE_SHEET_SHARE) / 2)],
        });
      } else {
        // Centre in the part the floating detail panel leaves uncovered, or
        // in the largest uncovered rectangle when that centre is itself
        // under another overlay (issue #411).
        const container = map.getContainer();
        map.easeTo({
          center,
          offset: computeFocusOffset(
            container.clientWidth,
            container.clientHeight,
            overlays?.rects ?? [],
            overlays?.detailWidth ?? 0,
            VISIBLE_MARGIN_PX,
          ),
        });
      }
    };
    const handleMoveStart = (event: MoveStartEvent) => {
      if (event.originalEvent) {
        useMapFocusRequestStore.getState().clearFocus();
      }
    };

    tryFocus();
    const unsubscribeLive = useLiveAircraftStore.subscribe(tryFocus);
    const unsubscribeRequest = useMapFocusRequestStore.subscribe(tryFocus);
    map.on("movestart", handleMoveStart);
    return () => {
      unsubscribeLive();
      unsubscribeRequest();
      map.off("movestart", handleMoveStart);
    };
  }, [map]);
}
