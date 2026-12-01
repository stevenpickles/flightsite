import { afterEach, describe, expect, it } from "vitest";

import {
  computeFocusOffset,
  FILTERS_OVERLAY,
  measureOverlays,
  resetOverlayMemory,
  type OverlayRect,
} from "@/features/map/aircraft/mapOverlays";

const M = 24;

function rect(
  left: number,
  top: number,
  right: number,
  bottom: number,
): OverlayRect {
  return { left, top, right, bottom };
}

describe("computeFocusOffset (issue #411)", () => {
  it("keeps the slice-139 target when it is uncovered", () => {
    // 1000x800, detail 400 wide, Interesting panel bottom-left, clear of
    // the target at (300, 400).
    const rects = [rect(600, 0, 1000, 800), rect(12, 500, 300, 788)];
    expect(computeFocusOffset(1000, 800, rects, 400, M)).toEqual([-200, 0]);
  });

  it("falls back to the largest uncovered rectangle under the Interesting panel", () => {
    // 800x600; detail 400 wide: target (200, 300) sits under a tall panel.
    const rects = [rect(400, 0, 800, 600), rect(12, 100, 300, 588)];
    // Two strips are uncovered: above the panel (24..376 x 24..76, area
    // 352*52) and the one right of it (324..376 x 24..576, area 52*552).
    // The taller strip is larger and wins, centred at (350, 300).
    const [dx, dy] = computeFocusOffset(800, 600, rects, 400, M);
    expect([dx, dy]).toEqual([350 - 400, 300 - 300]);
  });

  it("avoids an open FilterDrawer as well as the detail panel", () => {
    const rects = [
      rect(600, 0, 1000, 800), // detail
      rect(680, 0, 1000, 800), // filters (inside the detail rect's span)
      rect(100, 300, 500, 500), // something over the target (300, 400)
    ];
    const [dx, dy] = computeFocusOffset(1000, 800, rects, 400, M);
    // Top band 24..576 x 24..276 (area 552*252) vs bottom band 24..576 x
    // 524..776 (same area): the tie goes to the nearer-to-centre, equal, then
    // the leftmost (equal), then the topmost.
    expect([dx, dy]).toEqual([300 - 500, 150 - 400]);
  });

  it("returns the slice-139 target for a container narrower than twice the margin", () => {
    const rects = [rect(0, 0, 40, 40)];
    expect(computeFocusOffset(40, 400, rects, 0, M)).toEqual([-0, 0]);
    expect(computeFocusOffset(400, 40, rects, 0, M)).toEqual([-0, 0]);
  });

  it("returns the slice-139 target when nothing is uncovered", () => {
    const rects = [rect(0, 0, 1000, 800)];
    expect(computeFocusOffset(1000, 800, rects, 400, M)).toEqual([-200, 0]);
  });

  it("prefers the equal-area band nearest the map centre over the leftmost", () => {
    // Full-height blockers leave three 200 px bands (24..224, 300..500,
    // 576..776); the target (500, 200) is covered by the second blocker. The
    // middle band is nearest the centre, so it beats the leftmost one.
    const rects = [
      rect(248, 0, 276, 400),
      rect(524, 0, 552, 400),
      rect(800, 0, 952, 400),
    ];
    // Middle band centre x = 400; the leftmost would give 124 - 500 = -376.
    expect(computeFocusOffset(1000, 400, rects, 0, M)).toEqual([-100, 0]);
  });

  it("breaks an equal-area, equal-distance tie leftmost", () => {
    // A full-height blocker in the middle leaves equal left and right bands.
    const rects = [rect(176, 0, 224, 400)];
    expect(computeFocusOffset(400, 400, rects, 0, M)).toEqual([-112, 0]);
  });

  it("breaks the tie topmost when the bands share a left edge", () => {
    // A full-width blocker leaves equal top and bottom bands.
    const rects = [rect(0, 176, 400, 224)];
    expect(computeFocusOffset(400, 400, rects, 0, M)).toEqual([0, -112]);
  });
});

describe("measureOverlays with the FilterDrawer", () => {
  afterEach(() => {
    document.body.innerHTML = "";
    resetOverlayMemory();
  });

  it("does not take the FilterDrawer for the detail panel", () => {
    const element = document.createElement("div");
    element.setAttribute("data-map-overlay", FILTERS_OVERLAY);
    element.getBoundingClientRect = () =>
      ({
        left: 680,
        top: 0,
        width: 320,
        height: 800,
        right: 1000,
        bottom: 800,
      }) as DOMRect;
    document.body.append(element);

    const measured = measureOverlays({
      clientWidth: 1000,
      getBoundingClientRect: () => ({
        left: 0,
        top: 0,
        width: 1000,
        height: 800,
      }),
    });

    // The drawer is a rect, but the detail width is still the assumed one.
    expect(measured.detailWidth).toBe(400);
    expect(measured.rects).toContainEqual(rect(680, 0, 1000, 800));
  });
});
