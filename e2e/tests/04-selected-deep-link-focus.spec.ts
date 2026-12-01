/**
 * Flow (d) follow-up — a `?selected=<icao>` deep link brings the aircraft
 * into view (roadmap slice 129, issue #362). Before, the link selected the
 * aircraft and opened its detail panel but left the camera where it was, so
 * an aircraft outside the opening view stayed off screen. The mount effect
 * now goes through `focusAircraftOnMap`, which eases the camera to the
 * aircraft once the map, its record and a position are there.
 *
 * Asserted through the live MapLibre instance (`window.__flightsiteMap`, as
 * `support/liveMap.ts` does): once the ease settles the aircraft projects
 * near the centre of the map container. Demo aircraft keep moving, hence a
 * generous tolerance rather than an exact centre.
 */

import {
  browserHasWebGl,
  type CurrentAircraft,
  fetchPositionedAircraft,
  waitForAircraftLayer,
  waitForLiveAircraft,
} from "./support/liveMap";
import { expect, test } from "./support/fixtures";

const CENTRE_TOLERANCE_PX = 120;

/** The live, positioned aircraft farthest from the traffic's centroid, so the
 * map's opening view (centred on the receiver) is unlikely to have it near
 * the centre already and the test proves a move rather than a coincidence. */
function pickOutlier(items: CurrentAircraft[]): CurrentAircraft {
  const positioned = items.filter(
    (item) => item.position !== null && item.state === "live",
  );
  if (positioned.length === 0) {
    throw new Error("no positioned, live aircraft available to select");
  }
  const lat =
    positioned.reduce((sum, item) => sum + item.position!.lat, 0) /
    positioned.length;
  const lon =
    positioned.reduce((sum, item) => sum + item.position!.lon, 0) /
    positioned.length;
  const distance = (item: CurrentAircraft) =>
    Math.hypot(item.position!.lat - lat, item.position!.lon - lon);
  return positioned.reduce((far, item) =>
    distance(item) > distance(far) ? item : far,
  );
}

test.describe("?selected= deep link", () => {
  test("selects the aircraft and eases the map to it", async ({
    page,
    request,
  }) => {
    const aircraft = pickOutlier(await fetchPositionedAircraft(request));

    await page.goto(`/?selected=${aircraft.icao}`);
    test.skip(
      !(await browserHasWebGl(page)),
      "browser has no WebGL — the map cannot render; the focus request is unit-tested",
    );
    await waitForLiveAircraft(page);
    await waitForAircraftLayer(page);

    await expect(page.getByTestId("aircraft-detail-panel")).toBeVisible();

    // Distance, in pixels, from the aircraft's current projected position to
    // the centre of the map container. Reads the aircraft's latest position
    // from the API each poll, so its own movement does not skew the check.
    await expect
      .poll(
        async () => {
          const current = (await fetchPositionedAircraft(request)).find(
            (item) => item.icao === aircraft.icao,
          );
          if (!current?.position) {
            throw new Error(
              `aircraft ${aircraft.icao} dropped out of the positioned set while waiting for the map to centre on it`,
            );
          }
          return page.evaluate(
            ({ lat, lon }) => {
              const map = (
                window as unknown as {
                  __flightsiteMap?: {
                    project: (ll: [number, number]) => {
                      x: number;
                      y: number;
                    };
                    getContainer: () => {
                      clientWidth: number;
                      clientHeight: number;
                    };
                  };
                }
              ).__flightsiteMap;
              if (!map) {
                return Number.POSITIVE_INFINITY;
              }
              const point = map.project([lon, lat]);
              const container = map.getContainer();
              // Centred in the area the desktop detail panel leaves uncovered.
              const panelWidth =
                document
                  .querySelector('[data-map-overlay="detail"]')
                  ?.getBoundingClientRect().width ?? 0;
              return Math.hypot(
                point.x - (container.clientWidth - panelWidth) / 2,
                point.y - container.clientHeight / 2,
              );
            },
            { lat: current.position.lat, lon: current.position.lon },
          );
        },
        { timeout: 15_000 },
      )
      .toBeLessThan(CENTRE_TOLERANCE_PX);
  });
});
