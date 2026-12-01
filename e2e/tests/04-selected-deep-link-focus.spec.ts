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
 * on it). After a focus the receiver sits |offset - d| from the centre,
 * where `d` is the aircraft's pixel vector from the receiver and `offset`
 * points left (about -200 px: half the detail panel). For an aircraft east
 * of the receiver `d.x > 0`, so that distance is at least |offset|, far above
 * this; a focus that never ran leaves it near 0. (West of the receiver it
 * could cancel to nothing, which is why `pickOutlier` only takes eastern
 * aircraft.) */
const CAMERA_MOVED_MIN_PX = 40;

/** The live, positioned aircraft east of the receiver farthest from the
 * traffic's centroid, so the map's opening view (centred on the receiver) is
 * unlikely to have it near the centre already and the test proves a move
 * rather than a coincidence. East only, so the camera-moved check cannot be
 * cancelled by the aircraft sitting where the focus offset puts the
 * receiver. */
function pickOutlier(
  items: CurrentAircraft[],
  receiverLon: number,
): CurrentAircraft {
  const positioned = items.filter(
    (item) =>
      item.position !== null &&
      item.state === "live" &&
      item.position.lon > receiverLon,
  );
  if (positioned.length === 0) {
    throw new Error(
      "no positioned, live aircraft east of the receiver available to select",
    );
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
    const configResponse = await request.get("/api/internal/config");
    expect(configResponse.ok()).toBeTruthy();
    const { config } = (await configResponse.json()) as {
      config: { location: { latitude: number; longitude: number } };
    };
    const receiver = {
      lat: config.location.latitude,
      lon: config.location.longitude,
    };
    const aircraft = pickOutlier(
      await fetchPositionedAircraft(request),
      receiver.lon,
    );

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
