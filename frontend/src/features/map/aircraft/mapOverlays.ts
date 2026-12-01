/**
 * The desktop overlays that cover part of the Live Map (issue #374), for the
 * "is the aircraft actually visible" test and the plain-focus offset in
 * `useFocusSelectedAircraft`.
 *
 * Overlays mark themselves with `data-map-overlay="<kind>"` and are measured
 * with `getBoundingClientRect` against the map container at check time, so
 * nothing here hard-codes a layout, except the one thing that cannot be
 * measured: the floating detail panel is not mounted yet when the selection
 * that opens it is first handled (the focus check runs synchronously from the
 * store subscription, before React commits). For that case the last width
 * measured is remembered, starting from the panel's CSS width.
 */

/** The data attribute an overlay marks itself with. */
export const MAP_OVERLAY_ATTRIBUTE = "data-map-overlay";

/** The floating aircraft detail panel (right edge, full height). */
export const DETAIL_OVERLAY = "detail";
/** The bottom-left Interesting aircraft card. */
export const INTERESTING_OVERLAY = "interesting";

/**
 * The desktop (non-docked) FilterDrawer over the right edge. Its own kind, so
 * `measureOverlays` never mistakes it for the detail panel's width.
 */
export const FILTERS_OVERLAY = "filters";

/** `AircraftDetailPanel`'s `md:w-[400px]`: the width assumed until measured. */
const DEFAULT_DETAIL_WIDTH_PX = 400;

let lastDetailWidth = DEFAULT_DETAIL_WIDTH_PX;

/** Resets the remembered width (tests). */
export function resetOverlayMemory(): void {
  lastDetailWidth = DEFAULT_DETAIL_WIDTH_PX;
}

/** A rectangle in map-container pixels. */
export interface OverlayRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface MapOverlays {
  /** Rectangles of the overlays that can hide an aircraft. */
  rects: OverlayRect[];
  /** Width the floating detail panel covers (open or about to open). */
  detailWidth: number;
}

interface MeasurableContainer {
  getBoundingClientRect?: () => {
    left: number;
    top: number;
    width: number;
    height: number;
  };
  clientWidth: number;
}

/**
 * Measures the overlays over `container`. A desktop focus always comes with a
 * selection, which opens the detail panel, so if its element is not in the
 * DOM yet the last-known width stands in for it.
 */
export function measureOverlays(container: MeasurableContainer): MapOverlays {
  const origin = container.getBoundingClientRect?.() ?? {
    left: 0,
    top: 0,
    width: container.clientWidth,
    height: 0,
  };
  const rects: OverlayRect[] = [];
  let detailWidth = 0;
  let detailMeasured = false;
  const elements = document.querySelectorAll(`[${MAP_OVERLAY_ATTRIBUTE}]`);
  for (const element of elements) {
    const raw = element.getBoundingClientRect();
    if (raw.width <= 0 || raw.height <= 0) {
      continue;
    }
    const rect: OverlayRect = {
      left: raw.left - origin.left,
      top: raw.top - origin.top,
      right: raw.right - origin.left,
      bottom: raw.bottom - origin.top,
    };
    rects.push(rect);
    if (element.getAttribute(MAP_OVERLAY_ATTRIBUTE) === DETAIL_OVERLAY) {
      detailMeasured = true;
      // The part of the map it actually covers, right-aligned.
      detailWidth = Math.max(0, Math.min(rect.right, origin.width) - rect.left);
      lastDetailWidth = raw.width;
    }
  }
  if (!detailMeasured) {
    detailWidth = lastDetailWidth;
    rects.push({
      left: origin.width - detailWidth,
      top: 0,
      right: origin.width,
      bottom: origin.height,
    });
  }
  return { rects, detailWidth };
}

interface Candidate {
  area: number;
  dist: number;
  left: number;
  top: number;
  cx: number;
  cy: number;
}

function isBetter(next: Candidate, best: Candidate | null): boolean {
  if (best === null || next.area > best.area) {
    return true;
  }
  if (next.area < best.area) {
    return false;
  }
  if (next.dist !== best.dist) {
    return next.dist < best.dist;
  }
  if (next.left !== best.left) {
    return next.left < best.left;
  }
  return next.top < best.top;
}

function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value));
}

/** Sorted distinct candidate edges along one axis. */
function edges(
  low: number,
  high: number,
  pairs: ReadonlyArray<readonly [number, number]>,
): number[] {
  const all = [low, high];
  for (const [a, b] of pairs) {
    all.push(clamp(a, low, high), clamp(b, low, high));
  }
  return [...new Set(all)].sort((a, b) => a - b);
}

/**
 * Where a plain desktop focus should land (issue #411), as an x/y camera
 * `offset` from the container centre (never padding).
 *
 * The slice-139 target is the centre of the area left of the detail panel,
 * `[-detailWidth / 2, 0]`. It stands unless that point is covered, that is
 * inside any overlay rectangle inflated by `margin`. Then the aircraft lands
 * in the centre of the largest uncovered rectangle instead: the candidate
 * edges are the container inset by `margin` plus the inflated overlay edges.
 * Ties go to the rectangle nearest the map centre, then the leftmost, then
 * the topmost. Edges are sorted and de-duplicated, so on a full tie the first
 * rectangle found wins (the smaller right edge, i.e. narrower and taller); the
 * result does not depend on DOM order. With no uncovered rectangle, or a
 * container narrower or shorter than twice the margin, the slice-139 target
 * stands.
 */
export function computeFocusOffset(
  width: number,
  height: number,
  rects: readonly OverlayRect[],
  detailWidth: number,
  margin: number,
): [number, number] {
  const fallback: [number, number] = [-Math.round(detailWidth / 2), 0];
  if (width < 2 * margin || height < 2 * margin) {
    return fallback;
  }
  const targetX = width / 2 - detailWidth / 2;
  const targetY = height / 2;
  const inflated = rects.map((rect) => ({
    left: rect.left - margin,
    top: rect.top - margin,
    right: rect.right + margin,
    bottom: rect.bottom + margin,
  }));
  const covered = inflated.some(
    (rect) =>
      targetX >= rect.left &&
      targetX <= rect.right &&
      targetY >= rect.top &&
      targetY <= rect.bottom,
  );
  if (!covered) {
    return fallback;
  }

  const xs = edges(
    margin,
    width - margin,
    inflated.map((r) => [r.left, r.right] as const),
  );
  const ys = edges(
    margin,
    height - margin,
    inflated.map((r) => [r.top, r.bottom] as const),
  );

  let best: Candidate | null = null;
  for (let xi = 0; xi < xs.length; xi += 1) {
    for (let xj = xi + 1; xj < xs.length; xj += 1) {
      const x0 = xs[xi] as number;
      const x1 = xs[xj] as number;
      for (let yi = 0; yi < ys.length; yi += 1) {
        for (let yj = yi + 1; yj < ys.length; yj += 1) {
          const y0 = ys[yi] as number;
          const y1 = ys[yj] as number;
          if (
            inflated.some(
              (r) => x0 < r.right && x1 > r.left && y0 < r.bottom && y1 > r.top,
            )
          ) {
            continue;
          }
          const cx = (x0 + x1) / 2;
          const cy = (y0 + y1) / 2;
          const next: Candidate = {
            area: (x1 - x0) * (y1 - y0),
            dist: Math.hypot(cx - width / 2, cy - height / 2),
            left: x0,
            top: y0,
            cx,
            cy,
          };
          if (isBetter(next, best)) {
            best = next;
          }
        }
      }
    }
  }
  if (best === null) {
    return fallback;
  }
  return [Math.round(best.cx - width / 2), Math.round(best.cy - height / 2)];
}
