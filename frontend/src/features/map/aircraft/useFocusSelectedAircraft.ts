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
 * A pending request yields to the user: a pan or zoom they make while waiting
 * cancels it, so an aircraft that only decodes a position minutes later does
 * not yank a map they have since moved somewhere else. Only user-initiated
 * moves carry an `originalEvent`; the camera's own `easeTo` does not, so this
 * hook's move never cancels anything.
 *
 * Like the rest of the layer it never re-renders React: both stores are read
 * through `getState()` from subscriptions.
 */

import type { MapLibreEvent } from "maplibre-gl";
import { useEffect } from "react";

import { focusTarget } from "@/features/map/aircraft/lastKnown";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { useMapInstance } from "@/features/map/MapInstanceContext";
import { useMapFocusRequestStore } from "@/features/map/store/useMapFocusRequestStore";

type MoveStartEvent = MapLibreEvent<
  MouseEvent | TouchEvent | WheelEvent | undefined
>;

export function useFocusSelectedAircraft(): void {
  const { map } = useMapInstance();

  useEffect(() => {
    if (!map) {
      return undefined;
    }
    const tryFocus = () => {
      const request = useMapFocusRequestStore.getState().icao;
      if (request === null) {
        return;
      }
      const live = useLiveAircraftStore.getState();
      if (live.selectedIcao !== request) {
        useMapFocusRequestStore.getState().clearFocus();
        return;
      }
      const target = focusTarget(live);
      if (target === null) {
        return;
      }
      useMapFocusRequestStore.getState().clearFocus();
      map.easeTo({ center: [target.lon, target.lat] });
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
