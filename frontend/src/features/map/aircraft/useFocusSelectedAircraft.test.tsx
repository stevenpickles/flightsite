import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AircraftLayer } from "@/features/map/aircraft/AircraftLayer";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { resetOverlayMemory } from "@/features/map/aircraft/mapOverlays";
import { getDefaultBasemap } from "@/features/map/basemaps";
import { DEV_PLACEHOLDER_MAP_CONFIG } from "@/features/map/mapConfig";
import { MapLibreMap } from "@/features/map/MapLibreMap";
import {
  focusAircraftOnMap,
  useMapFocusRequestStore,
} from "@/features/map/store/useMapFocusRequestStore";
import { makeAircraft } from "@/test/liveAircraftFixtures";
import {
  getLastMockMap,
  type MapLibreMockMap,
  resetMapLibreMock,
} from "@/test/maplibreGlMock";
import { installOverlaysApiMock } from "@/test/overlaysApiMock";

/**
 * Issue #358: a notification click (and the other select-from-outside-the-map
 * callers) selected the aircraft but never moved the camera, so the
 * highlighted marker was usually off screen — and for an aircraft with no
 * position yet there was nothing to move to at all. Driven through the real
 * `AircraftLayer` on the mocked map, the same seam `AircraftLayer.test.tsx`
 * uses.
 */

beforeEach(() => {
  resetMapLibreMock();
  useLiveAircraftStore.getState().reset();
  useMapFocusRequestStore.getState().clearFocus();
  installOverlaysApiMock();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function renderLayer(): { map: MapLibreMockMap; unmount: () => void } {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const { unmount } = render(
    <QueryClientProvider client={queryClient}>
      <MapLibreMap
        config={DEV_PLACEHOLDER_MAP_CONFIG}
        basemap={getDefaultBasemap()}
      >
        <AircraftLayer />
      </MapLibreMap>
    </QueryClientProvider>,
  );
  return { map: getLastMockMap(), unmount };
}

function snapshot(position: { lat: number; lon: number } | null): void {
  useLiveAircraftStore.getState().applySnapshot({
    aircraft: [
      makeAircraft({
        icao: "acc31a",
        position,
        position_source: position === null ? "none" : "adsb",
      }),
    ],
    receiver: null,
  });
}

describe("useFocusSelectedAircraft: review follow-ups", () => {
  it("drops a pending request once the aircraft's live record, seen before, disappears", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));
    expect(useMapFocusRequestStore.getState().icao).toBe("acc31a");

    act(() => {
      useLiveAircraftStore
        .getState()
        .applySnapshot({ aircraft: [], receiver: null });
    });
    expect(useMapFocusRequestStore.getState().icao).toBeNull();

    act(() => snapshot({ lat: 30.41, lon: -81.27 }));
    expect(map.easeTo).not.toHaveBeenCalled();
  });

  it("keeps a request whose live record has not arrived yet", () => {
    renderLayer();
    act(() => focusAircraftOnMap("acc31a"));

    act(() => {
      useLiveAircraftStore
        .getState()
        .applySnapshot({ aircraft: [], receiver: null });
    });

    expect(useMapFocusRequestStore.getState().icao).toBe("acc31a");
  });

  it("waits afresh for a second request for the same aircraft after its record went", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));
    act(() => {
      useLiveAircraftStore
        .getState()
        .applySnapshot({ aircraft: [], receiver: null });
    });
    expect(useMapFocusRequestStore.getState().icao).toBeNull();

    // Asked again while the record is still gone: this request has not seen
    // the record, so it waits rather than being dropped at once.
    act(() => focusAircraftOnMap("acc31a"));
    expect(useMapFocusRequestStore.getState().icao).toBe("acc31a");

    act(() => snapshot({ lat: 30.41, lon: -81.27 }));
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-81.27, 30.41],
      offset: [-200, 0],
    });
  });

  it("offsets the move on the phone layout so the aircraft lands above the half-open sheet", () => {
    vi.stubGlobal(
      "matchMedia",
      (query: string) =>
        ({
          matches: true,
          media: query,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
        }) as unknown as MediaQueryList,
    );
    const { map } = renderLayer();
    map.containerHeight = 800;
    act(() => snapshot({ lat: 30.4, lon: -81.27 }));

    act(() => focusAircraftOnMap("acc31a"));

    // Centred in the visible upper half: a quarter of the height up. An
    // offset, never a padding — MapLibre keeps an easeTo padding after the
    // transition, so it would leak into every later camera move.
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-81.27, 30.4],
      offset: [0, -200],
    });
    expect(map.easeTo.mock.calls[0]?.[0]).not.toHaveProperty("padding");
  });
});

describe("useFocusSelectedAircraft: onlyIfOffscreen (issue #362)", () => {
  // The mock map's default bounds span lon -123..-121.9, lat 47..47.8.
  const IN_VIEW = { lat: 47.4, lon: -122.4 };
  const OFF_SCREEN = { lat: 40.0, lon: -100.0 };

  it("spends the request without moving for an aircraft already in view", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    act(() => snapshot(IN_VIEW));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).not.toHaveBeenCalled();
    expect(useMapFocusRequestStore.getState().icao).toBeNull();
    expect(useLiveAircraftStore.getState().selectedIcao).toBe("acc31a");
  });

  it("moves for an aircraft outside the viewport", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    act(() => snapshot(OFF_SCREEN));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-100.0, 40.0],
      offset: [-200, 0],
    });
  });

  it("treats the part of the map under the phone sheet as off screen", () => {
    vi.stubGlobal(
      "matchMedia",
      (query: string) =>
        ({
          matches: true,
          media: query,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
        }) as unknown as MediaQueryList,
    );
    const { map } = renderLayer();
    map.containerHeight = 800;
    // Latitude 47.1 projects to y = 700 of 800: on the map, under the sheet.
    act(() => snapshot({ lat: 47.1, lon: -122.4 }));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.4, 47.1],
      offset: [0, -200],
    });
  });

  it("does not skip while a camera move is in flight", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    map.moving = true;
    act(() => snapshot(IN_VIEW));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).toHaveBeenCalledTimes(1);
  });

  it("always moves for a plain request, even to an aircraft in view", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    act(() => snapshot(IN_VIEW));

    act(() => focusAircraftOnMap("acc31a"));

    expect(map.easeTo).toHaveBeenCalledTimes(1);
  });
});

describe("useFocusSelectedAircraft", () => {
  it("eases to a positioned aircraft once and spends the request", () => {
    const { map } = renderLayer();
    act(() => snapshot({ lat: 30.4, lon: -81.27 }));

    act(() => focusAircraftOnMap("acc31a"));

    expect(useLiveAircraftStore.getState().selectedIcao).toBe("acc31a");
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-81.27, 30.4],
      offset: [-200, 0],
    });
    expect(useMapFocusRequestStore.getState().icao).toBeNull();

    // Later frames do not move the camera again: this is not a follow mode.
    act(() => snapshot({ lat: 30.3, lon: -81.26 }));
    expect(map.easeTo).toHaveBeenCalledTimes(1);
  });

  it("honours a request made before the map mounted (a click from another route)", () => {
    snapshot({ lat: 30.4, lon: -81.27 });
    focusAircraftOnMap("acc31a");

    const { map } = renderLayer();

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-81.27, 30.4],
      offset: [-200, 0],
    });
  });

  it("waits for an aircraft with no position and flies when the first one arrives", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));

    act(() => focusAircraftOnMap("acc31a"));
    expect(map.easeTo).not.toHaveBeenCalled();
    expect(useMapFocusRequestStore.getState().icao).toBe("acc31a");

    act(() => snapshot({ lat: 30.41, lon: -81.27 }));
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-81.27, 30.41],
      offset: [-200, 0],
    });
  });

  it("flies to the backfilled last known position of an aircraft with none now", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));
    expect(map.easeTo).not.toHaveBeenCalled();

    act(() => {
      useLiveAircraftStore.getState().backfillTrack("acc31a", 378771, [
        { lat: 30.5, lon: -81.3, at: 1_000 },
        { lat: 30.45, lon: -81.28, at: 2_000 },
      ]);
    });

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-81.28, 30.45],
      offset: [-200, 0],
    });
  });

  it("gives up a pending request once the user moves the map themselves", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));

    act(() =>
      map.emit("movestart", { originalEvent: new MouseEvent("mousedown") }),
    );
    expect(useMapFocusRequestStore.getState().icao).toBeNull();

    act(() => snapshot({ lat: 30.41, lon: -81.27 }));
    expect(map.easeTo).not.toHaveBeenCalled();
  });

  it("is not cancelled by a programmatic camera move", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));

    act(() => map.emit("movestart", { originalEvent: undefined }));

    expect(useMapFocusRequestStore.getState().icao).toBe("acc31a");
  });

  it("drops a request the selection has moved on from", () => {
    const { map } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));

    act(() => useLiveAircraftStore.getState().selectAircraft(null));
    expect(useMapFocusRequestStore.getState().icao).toBeNull();

    act(() => {
      useLiveAircraftStore.getState().selectAircraft("acc31a");
      snapshot({ lat: 30.41, lon: -81.27 });
    });
    expect(map.easeTo).not.toHaveBeenCalled();
  });

  it("clears a pending request when the map unmounts", () => {
    const { unmount } = renderLayer();
    act(() => snapshot(null));
    act(() => focusAircraftOnMap("acc31a"));

    unmount();

    expect(useMapFocusRequestStore.getState().icao).toBeNull();
  });
});

describe("useFocusSelectedAircraft: desktop overlays (issue #374)", () => {
  // The mock map spans lon -123..-121.9 over 1000 px and lat 47..47.8 over
  // the 800 px height: lon -122.2 is x = 727, lat 47.4 is y = 400.
  const BEHIND_DETAIL = { lat: 47.4, lon: -122.2 };
  // lon -122.9 is x = 91, lat 47.1 is y = 700.
  const BEHIND_INTERESTING = { lat: 47.1, lon: -122.9 };
  const CLEAR = { lat: 47.4, lon: -122.6 };
  const added: HTMLElement[] = [];

  afterEach(() => {
    for (const element of added.splice(0)) {
      element.remove();
    }
    resetOverlayMemory();
  });

  function addOverlay(
    kind: "detail" | "interesting" | "filters",
    rect: { left: number; top: number; width: number; height: number },
  ): HTMLElement {
    const element = document.createElement("div");
    element.setAttribute("data-map-overlay", kind);
    element.getBoundingClientRect = () =>
      ({
        ...rect,
        right: rect.left + rect.width,
        bottom: rect.top + rect.height,
      }) as DOMRect;
    document.body.append(element);
    added.push(element);
    return element;
  }

  const DETAIL_RECT = { left: 600, top: 0, width: 400, height: 800 };
  const INTERESTING_RECT = { left: 12, top: 500, width: 288, height: 288 };

  it("counts an aircraft under the detail panel as off screen", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    addOverlay("detail", DETAIL_RECT);
    act(() => snapshot(BEHIND_DETAIL));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.2, 47.4],
      offset: [-200, 0],
    });
  });

  it("counts an aircraft under the Interesting panel as off screen", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    addOverlay("interesting", INTERESTING_RECT);
    act(() => snapshot(BEHIND_INTERESTING));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    // The only offset is the detail panel this selection opens; the
    // Interesting panel adds none.
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.9, 47.1],
      offset: [-200, 0],
    });
  });

  it("centres in the largest uncovered rectangle when the usual centre is covered (issue #411)", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    addOverlay("detail", DETAIL_RECT);
    // Tall expanded panel over the usual centre (300, 400).
    addOverlay("interesting", { left: 12, top: 100, width: 288, height: 600 });
    act(() => snapshot(CLEAR));

    act(() => focusAircraftOnMap("acc31a"));

    // Uncovered: x 324..576 over the full height, centre (450, 400).
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.6, 47.4],
      offset: [-50, 0],
    });
  });

  it("treats an open FilterDrawer as an overlay without changing the detail width", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    addOverlay("detail", DETAIL_RECT);
    addOverlay("filters", { left: 680, top: 0, width: 320, height: 800 });
    // lon -122.2 is x = 727: under the drawer.
    act(() => snapshot(BEHIND_DETAIL));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.2, 47.4],
      offset: [-200, 0],
    });
  });

  it("still skips an aircraft clear of every overlay", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    addOverlay("detail", DETAIL_RECT);
    addOverlay("interesting", INTERESTING_RECT);
    act(() => snapshot(CLEAR));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).not.toHaveBeenCalled();
  });

  it("assumes the panel's width on a first selection, before it is mounted", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    // No overlay element exists: the store subscription runs before React
    // commits the panel this selection opens.
    act(() => snapshot(BEHIND_DETAIL));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.2, 47.4],
      offset: [-200, 0],
    });
  });

  it("reuses the last measured width when the panel is not mounted", () => {
    const { map } = renderLayer();
    map.containerHeight = 800;
    const detail = addOverlay("detail", {
      left: 520,
      top: 0,
      width: 480,
      height: 800,
    });
    act(() => snapshot(CLEAR));
    act(() => focusAircraftOnMap("acc31a"));
    expect(map.easeTo).toHaveBeenLastCalledWith({
      center: [-122.6, 47.4],
      offset: [-240, 0],
    });

    detail.remove();
    act(() => useLiveAircraftStore.getState().selectAircraft(null));
    act(() => focusAircraftOnMap("acc31a"));
    expect(map.easeTo).toHaveBeenLastCalledWith({
      center: [-122.6, 47.4],
      offset: [-240, 0],
    });
  });

  it("keeps the phone path unchanged: sheet offset, overlays ignored", () => {
    vi.stubGlobal(
      "matchMedia",
      (query: string) =>
        ({
          matches: true,
          media: query,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
        }) as unknown as MediaQueryList,
    );
    const { map } = renderLayer();
    map.containerHeight = 800;
    addOverlay("detail", DETAIL_RECT);
    act(() => snapshot({ lat: 47.6, lon: -122.2 }));

    act(() => focusAircraftOnMap("acc31a", { onlyIfOffscreen: true }));

    // In view above the sheet: the desktop panel rectangle plays no part.
    expect(map.easeTo).not.toHaveBeenCalled();

    act(() => focusAircraftOnMap("acc31a"));
    expect(map.easeTo).toHaveBeenCalledExactlyOnceWith({
      center: [-122.2, 47.6],
      offset: [0, -200],
    });
  });
});
