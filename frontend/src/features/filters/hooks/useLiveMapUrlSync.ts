/**
 * Keeps the Live Map's URL (`?selected=<icao>` plus the filter params) and its
 * two stores (`useLiveAircraftStore.selectedIcao`, `useFilterStore.filters`)
 * in sync. Mounted once, at `LiveMapPage`. It replaced the separate
 * `useFilterUrlSync` (roadmap slice 017) and `useSelectionUrlSync` (R1-09)
 * hooks in slice 138; see "One writer" below for why they had to merge.
 *
 * One-way on each edge, not a loop:
 *
 * - **URL -> stores, mount only.** The URL is read exactly once, to seed the
 *   filter store (a shared/bookmarked filtered link) and to select — and ask
 *   the map to bring into view (issue #362) — a `?selected=` aircraft. If
 *   that aircraft is not (yet) in the live set the selection is still made:
 *   the store holds the intent and `AircraftDetailPanel` renders "No live
 *   data for this aircraft" until a record arrives. A URL naming nothing
 *   never overwrites a selection made before this page mounted (a
 *   notification click from another route, SPEC §48, via
 *   `features/notifications/lib/dispatch.ts`).
 * - **Stores -> URL, on every change, replacing.** Never `push`: neither a
 *   selection nor a filter tweak is a page a user expects Back to step
 *   through. `FILTER_URL_KEYS` and `SELECTED_ICAO_PARAM` scope the write to
 *   the params this feature owns, so any unrelated query param survives.
 *
 * **One writer (issue #392).** `setSearchParams(fn)` hands `fn` the
 * `searchParams` of the render that created it, not the URL as already
 * updated by an earlier call in the same tick. Two hooks each issuing a
 * functional update on the mount commit therefore both started from the
 * same stale query string, and the last navigation won: after a
 * notification click from another route, the filter hook's write (provoked
 * by its own seeding re-render) erased the `?selected=` the selection hook
 * had just added. Now a single effect writes *both* owned key sets, reading
 * their values from the stores at effect time (`getState()`), so the result
 * depends only on store state — never on a stale `previous` for the keys it
 * owns — and no skip-the-first-write bookkeeping is needed: the mount effect
 * runs first and has already seeded the stores synchronously, so the first
 * write just restates what the URL (or the pre-mount selection) already
 * says. A write that would not change the query string is not issued.
 */

import { useEffect } from "react";
import { useSearchParams } from "react-router-dom";

import {
  parseSelectedIcaoFromSearchParams,
  SELECTED_ICAO_PARAM,
  withSelectedIcaoInSearchParams,
} from "@/features/filters/lib/selectionUrlSync";
import {
  FILTER_URL_KEYS,
  parseFiltersFromSearchParams,
  serializeFiltersToSearchParams,
} from "@/features/filters/lib/urlSync";
import { useFilterStore } from "@/features/filters/store/useFilterStore";
import type { LiveFilters } from "@/features/filters/types";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { focusAircraftOnMap } from "@/features/map/store/useMapFocusRequestStore";

function withOwnedParams(
  previous: URLSearchParams,
  filters: LiveFilters,
  selectedIcao: string | null,
): URLSearchParams {
  const next = new URLSearchParams(previous);
  next.delete(SELECTED_ICAO_PARAM);
  for (const key of FILTER_URL_KEYS) {
    next.delete(key);
  }
  for (const [key, value] of serializeFiltersToSearchParams(filters)) {
    next.set(key, value);
  }
  // Re-added last, so `?selected=` always follows the filter params.
  return withSelectedIcaoInSearchParams(next, selectedIcao);
}

export function useLiveMapUrlSync(): void {
  const [searchParams, setSearchParams] = useSearchParams();
  const filters = useFilterStore((state) => state.filters);
  const selectedIcao = useLiveAircraftStore((state) => state.selectedIcao);

  useEffect(() => {
    useFilterStore
      .getState()
      .replaceFilters(parseFiltersFromSearchParams(searchParams));
    const icaoFromUrl = parseSelectedIcaoFromSearchParams(searchParams);
    if (
      icaoFromUrl !== null &&
      icaoFromUrl !== useLiveAircraftStore.getState().selectedIcao
    ) {
      focusAircraftOnMap(icaoFromUrl);
    }
    // Deliberately mount-only — see the module doc comment.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    // The render's `filters` / `selectedIcao` only trigger this effect; the
    // values written are the stores' current ones (see "One writer").
    const currentFilters = useFilterStore.getState().filters;
    const currentSelected = useLiveAircraftStore.getState().selectedIcao;
    const next = withOwnedParams(searchParams, currentFilters, currentSelected);
    if (next.toString() === searchParams.toString()) {
      return;
    }
    setSearchParams(
      (previous) => withOwnedParams(previous, currentFilters, currentSelected),
      { replace: true },
    );
    // `searchParams` is read only to skip a no-op write. It is deliberately
    // not a dep, but react-router 7's `setSearchParams` is memoised on
    // `searchParams`, so this effect re-runs on every URL change anyway. That
    // re-run is load-bearing: it heals a skipped write and echoes the stores
    // back after an external navigation. Do not "stabilise" the dep (a ref,
    // a custom wrapper) or that healing is lost.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filters, selectedIcao, setSearchParams]);
}
