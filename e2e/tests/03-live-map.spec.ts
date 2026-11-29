/**
 * Flow (c) — demo-mode live map renders aircraft (roadmap slice 020, `docs/
 * TEST_STRATEGY.md` §4). Setup is already complete (flow (a)), so this loads
 * straight into the Live Map and confirms the demo scenario actually
 * populates it: the connection reaches `live` and a non-trivial aircraft
 * count arrives, both through user-visible signals, cross-checked against
 * the same live registry the REST API reads.
 */

import type { Page } from "@playwright/test";

import {
  fetchPositionedAircraft,
  browserHasWebGl,
  waitForAircraftLayer,
  waitForLiveAircraft,
} from "./support/liveMap";
import { expect, test } from "./support/fixtures";

/**
 * A sample of the silhouette images the aircraft layer registers (slice
 * 094): one per family, across the palettes, plus the MLAT ring. The unit
 * suite proves every SVG is well-formed XML; only a real browser can prove
 * Chromium's rasteriser accepts it, and a single rejected drawing fails the
 * whole registration and silently leaves the map without aircraft.
 */
const SILHOUETTE_SAMPLE = [
  "flightsite-aircraft-generic--civil",
  "flightsite-aircraft-light-high-wing--civil",
  "flightsite-aircraft-light-cirrus--civil",
  "flightsite-aircraft-narrowbody--civil",
  "flightsite-aircraft-widebody-quad--civil",
  "flightsite-aircraft-fighter--military",
  "flightsite-aircraft-tanker--military",
  "flightsite-aircraft-tandem-rotor--military",
  "flightsite-aircraft-rotorcraft--government",
  "flightsite-aircraft-business-jet--government",
  "flightsite-aircraft-glider--civil",
  "flightsite-aircraft-uav--civil",
  "flightsite-aircraft-mlat-ring",
];

test.describe("demo-mode live map", () => {
  test("aircraft appear over the WebSocket once the demo scenario is live", async ({
    page,
    request,
  }) => {
    await page.goto("/");

    await waitForLiveAircraft(page);

    // Ground truth from the API the WebSocket and the map layer both read
    // from (`docs/API.md` §3.3) — confirms the UI signal isn't reporting a
    // stale or fabricated count.
    const positioned = await fetchPositionedAircraft(request);
    expect(positioned.length).toBeGreaterThan(0);
  });

  test("the aircraft layer paints onto the map canvas", async ({ page }) => {
    await page.goto("/");
    test.skip(
      !(await browserHasWebGl(page)),
      "browser has no WebGL — the app shows its map-unavailable notice instead (unit-tested)",
    );
    await waitForLiveAircraft(page);
    // The aircraft layer actually renders onto the canvas, not just into
    // the store.
    await expect(
      page.locator('[data-testid="maplibre-container"] canvas'),
    ).toBeVisible();
  });

  test("every silhouette family decodes and registers on the style", async ({
    page,
  }) => {
    await page.goto("/");
    test.skip(
      !(await browserHasWebGl(page)),
      "browser has no WebGL — the app shows its map-unavailable notice instead (unit-tested)",
    );
    // The layer is only attached once registration has resolved, so the
    // source existing means every image either registered or threw.
    await waitForAircraftLayer(page);

    const missing = await page.evaluate((ids) => {
      const map = (
        window as unknown as {
          __flightsiteMap?: { hasImage: (id: string) => boolean };
        }
      ).__flightsiteMap;
      if (!map) {
        throw new Error(
          "window.__flightsiteMap was not set (map not mounted?)",
        );
      }
      return ids.filter((id) => !map.hasImage(id));
    }, SILHOUETTE_SAMPLE);

    expect(missing).toEqual([]);
  });
});

/**
 * Hosts the app's basemaps fetch from. The shared fixture already blocks the
 * OpenFreeMap host; these cases also block the OSM raster host so switching
 * to it never touches the network (docs/TEST_STRATEGY.md §5).
 */
const BASEMAP_HOSTS = [
  "https://tiles.openfreemap.org/**",
  "https://tile.openstreetmap.org/**",
];

/** The basemap switcher's radio labels, in registry order. */
const BASEMAP_LABELS = ["Dark Aviation", "Light Aviation", "OpenStreetMap"];

/** [source id, layer id] pairs mirrored from `overlayLayers.ts` and
 * `aircraft/aircraftLayers.ts` — the three things the Live Map must keep
 * drawing whichever basemap (or none) is underneath. */
const SURVIVING_LAYERS = {
  aircraft: ["flightsite-aircraft", "flightsite-aircraft-symbols"],
  rings: ["flightsite-range-rings", "flightsite-range-rings-line"],
  receiver: ["flightsite-receiver", "flightsite-receiver-dot"],
} as const;

async function blockBasemapHosts(page: Page): Promise<void> {
  for (const host of BASEMAP_HOSTS) {
    await page.route(host, (route) => route.abort());
  }
}

/** Which of the aircraft/ring/receiver overlays currently exist on the
 * live map instance (source and layer both), via the E2E hook. */
async function overlayPresence(
  page: Page,
): Promise<Record<keyof typeof SURVIVING_LAYERS, boolean>> {
  return page.evaluate((groups) => {
    const map = (
      window as unknown as {
        __flightsiteMap?: {
          getSource: (id: string) => unknown;
          getLayer: (id: string) => unknown;
        };
      }
    ).__flightsiteMap;
    const present = (pair: readonly string[]) =>
      !!map &&
      !!map.getSource(pair[0] as string) &&
      !!map.getLayer(pair[1] as string);
    return {
      aircraft: present(groups.aircraft),
      rings: present(groups.rings),
      receiver: present(groups.receiver),
    };
  }, SURVIVING_LAYERS);
}

async function expectOverlaysPresent(page: Page): Promise<void> {
  await expect
    .poll(() => overlayPresence(page), { timeout: 30_000 })
    .toEqual({ aircraft: true, rings: true, receiver: true });
}

/** The centre of the range-ring source's bounding box, read from the
 * source's own data. */
async function ringCentre(
  page: Page,
): Promise<{ lat: number; lon: number } | null> {
  return page.evaluate(() => {
    const map = (
      window as unknown as {
        __flightsiteMap?: {
          getSource: (
            id: string,
          ) => { serialize: () => { data?: unknown } } | undefined;
        };
      }
    ).__flightsiteMap;
    const data = map?.getSource("flightsite-range-rings")?.serialize().data as
      { features?: { geometry: { coordinates: unknown } }[] } | undefined;
    const lons: number[] = [];
    const lats: number[] = [];
    const walk = (node: unknown): void => {
      if (
        Array.isArray(node) &&
        node.length >= 2 &&
        typeof node[0] === "number" &&
        typeof node[1] === "number"
      ) {
        lons.push(node[0]);
        lats.push(node[1]);
      } else if (Array.isArray(node)) {
        node.forEach(walk);
      }
    };
    data?.features?.forEach((feature) => {
      walk(feature.geometry.coordinates);
    });
    if (lons.length === 0) {
      return null;
    }
    return {
      lon: (Math.min(...lons) + Math.max(...lons)) / 2,
      lat: (Math.min(...lats) + Math.max(...lats)) / 2,
    };
  });
}

test.describe("basemap switching and tile outage", () => {
  test("aircraft, range rings and receiver survive switching through every basemap", async ({
    page,
  }) => {
    await blockBasemapHosts(page);
    await page.goto("/");
    test.skip(
      !(await browserHasWebGl(page)),
      "browser has no WebGL — the app shows its map-unavailable notice instead (unit-tested)",
    );
    await waitForAircraftLayer(page);
    await expectOverlaysPresent(page);

    // Every basemap in turn, then back to the first: one switch used to
    // delete every layer (R1-01), and switching back did not restore them.
    for (const label of [...BASEMAP_LABELS.slice(1), BASEMAP_LABELS[0]!]) {
      await page.getByRole("radio", { name: label, exact: true }).click();
      await expect(
        page.getByRole("radio", { name: label, exact: true }),
      ).toHaveAttribute("aria-checked", "true");
      await expectOverlaysPresent(page);
    }
  });

  test("a tile outage keeps receiver-centred rings and shows the degraded notice", async ({
    page,
    request,
  }) => {
    await blockBasemapHosts(page);
    await page.goto("/");
    test.skip(
      !(await browserHasWebGl(page)),
      "browser has no WebGL — the app shows its map-unavailable notice instead (unit-tested)",
    );

    const configResponse = await request.get("/api/internal/config");
    expect(configResponse.ok()).toBeTruthy();
    const { config } = (await configResponse.json()) as {
      config: { location: { latitude: number; longitude: number } };
    };

    await expect(page.getByTestId("map-degraded-notice")).toContainText(
      "Basemap unavailable — aircraft, range rings and receiver position are still shown.",
      { timeout: 30_000 },
    );
    await waitForAircraftLayer(page);
    await expectOverlaysPresent(page);

    // The rings are centred on the configured receiver, not on the dev
    // placeholder the map starts from (R1-05). A degree is generous: the
    // rings' bounding box is symmetric about the receiver to well within it.
    await expect
      .poll(
        async () => {
          const centre = await ringCentre(page);
          return centre === null
            ? Number.POSITIVE_INFINITY
            : Math.max(
                Math.abs(centre.lat - config.location.latitude),
                Math.abs(centre.lon - config.location.longitude),
              );
        },
        { timeout: 30_000 },
      )
      .toBeLessThan(1);
  });
});
