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
 * visible: inside the map and clear of every marked overlay. Demo aircraft
 * keep moving, so this is a visibility check rather than an exact centre.
 */

import {
  browserHasWebGl,
  type CurrentAircraft,
  distanceFromMapCentrePx,
  fetchPositionedAircraft,
  isPointClearOfOverlays,
  waitForAircraftLayer,
  waitForLiveAircraft,
} from "./support/liveMap";
import { expect, test } from "./support/fixtures";

/** How far, in pixels, the receiver must have moved from the map's centre
 * for the camera to count as having left the opening view (which is centred
 * on it). A real focus offsets the aircraft by about half the detail panel's
 * width, far more than this; a focus that never ran leaves it near 0. */
const CAMERA_MOVED_MIN_PX = 40;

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

    // Two things must hold once the ease settles. The aircraft is visible:
    // inside the map and clear of every marked overlay (it is read from the
    // API each poll, so its own movement does not skew the check). And the
    // camera really left the opening view: the map opens centred on the
    // receiver, so the receiver must no longer sit at the container centre,
    // which a focus that never ran would leave at about 0 px. Visibility
    // alone would pass without the focus, since the opening view (zoom 6) is
    // wide enough to show most of the traffic.
    const configResponse = await request.get("/api/internal/config");
    expect(configResponse.ok()).toBeTruthy();
    const { config } = (await configResponse.json()) as {
      config: { location: { latitude: number; longitude: number } };
    };
    const receiver = {
      lat: config.location.latitude,
      lon: config.location.longitude,
    };
    await expect
      .poll(
        async () => {
          if (
            (await distanceFromMapCentrePx(page, receiver)) <
            CAMERA_MOVED_MIN_PX
          ) {
            return false;
          }
          const current = (await fetchPositionedAircraft(request)).find(
            (item) => item.icao === aircraft.icao,
          );
          if (!current?.position) {
            throw new Error(
              `aircraft ${aircraft.icao} dropped out of the positioned set while waiting for the map to centre on it`,
            );
          }
          return isPointClearOfOverlays(page, current.position);
        },
        { timeout: 15_000 },
      )
      .toBe(true);
  });
});
