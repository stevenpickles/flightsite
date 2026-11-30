import { create } from "zustand";

import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";

/**
 * A request to bring one aircraft into view on the Live Map (issue #358).
 *
 * Selecting an aircraft opens its detail panel and highlights its marker, but
 * the camera stays where it is — right for a map click, where the aircraft is
 * already under the cursor, and wrong for the callers that select from
 * *outside* the map's view: a browser alert notification (SPEC §48, "clicking
 * should open/select the aircraft"), the "Live now — view on map" link on the
 * aircraft detail page, and a row of the non-positioned list. Those callers
 * go through {@link focusAircraftOnMap}, which selects and records this
 * request; `features/map/aircraft/useFocusSelectedAircraft.ts`, mounted with
 * the map, consumes it by easing the camera to the aircraft.
 *
 * It is a store rather than a direct camera call for two reasons, both about
 * timing. A notification can be clicked from any route (ADR-0015), so the map
 * that has to move may not be mounted yet; and an aircraft heard only in
 * Mode S has no position to move to, so the request waits — one-shot, for this
 * selection only — until the first position (or a backfilled last known one)
 * arrives. It is never a follow mode (deferred, SPEC §79): once consumed, the
 * camera is the user's again.
 */
interface MapFocusRequestState {
  /** The ICAO the map should bring into view, or `null` for no request. */
  icao: string | null;
  requestFocus: (icao: string) => void;
  clearFocus: () => void;
}

export const useMapFocusRequestStore = create<MapFocusRequestState>((set) => ({
  icao: null,
  requestFocus: (icao) => set({ icao }),
  // Returning `state` when there is nothing to clear keeps the map's
  // subscription from re-running for a no-op.
  clearFocus: () =>
    set((state) => (state.icao === null ? state : { icao: null })),
}));

/**
 * Selects `icao` and asks the map to bring it into view.
 *
 * Selection first, request second, always: the map drops a request that names
 * anything but the current selection (that is how a request made stale by a
 * later click is discarded), so the opposite order would discard this one.
 */
export function focusAircraftOnMap(icao: string): void {
  useLiveAircraftStore.getState().selectAircraft(icao);
  useMapFocusRequestStore.getState().requestFocus(icao);
}
