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
  /** Width the docked detail panel covers (open or about to open). */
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
 * Measures the overlays over `container`. `detailOpen` says a detail panel is
 * (about to be) showing: if its element is not in the DOM yet, the
 * last-known width stands in for it.
 */
export function measureOverlays(
  container: MeasurableContainer,
  detailOpen: boolean,
): MapOverlays {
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
  if (detailOpen && !detailMeasured) {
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
