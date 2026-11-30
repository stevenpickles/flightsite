import { describe, expect, it } from "vitest";

import type { AircraftFrameInput } from "@/features/map/aircraft/geojson";
import {
  buildAircraftFeatureCollection,
  STALE_OPACITY,
} from "@/features/map/aircraft/geojson";
import type { LiveAircraftRecord } from "@/features/map/aircraft/store/useLiveAircraftStore";
import type { LiveAircraft } from "@/lib/api/live";
import { makeRecord } from "@/test/liveAircraftFixtures";

/**
 * Issue #358: a selected aircraft whose live record has no position, but
 * whose track (live or backfilled from the open sighting) has points, is
 * drawn at its last known position — dimmed, and labelled so the distinction
 * is not colour alone.
 */

const NOW = 1_800_000_000_000;

function records(
  ...entries: Partial<LiveAircraft>[]
): Record<string, LiveAircraftRecord> {
  const map: Record<string, LiveAircraftRecord> = {};
  for (const entry of entries) {
    const record = makeRecord(entry, { receivedAt: NOW });
    map[record.aircraft.icao] = record;
  }
  return map;
}

function input(overrides: Partial<AircraftFrameInput>): AircraftFrameInput {
  return {
    aircraft: {},
    departing: {},
    selectedIcao: null,
    now: NOW,
    ...overrides,
  };
}

const nonPositioned: Partial<LiveAircraft> = {
  icao: "acc31a",
  callsign: "AAL3270",
  position: null,
  position_source: "none",
  altitude_ft: 32800,
};

const track = {
  icao: "acc31a",
  points: [
    { lat: 30.5, lon: -81.3, at: NOW - 200_000 },
    { lat: 30.45, lon: -81.28, at: NOW - 125_000 },
  ],
};

describe("buildAircraftFeatureCollection: last known position (#358)", () => {
  it("draws the selected aircraft with no position at its track's newest point, dimmed and labelled", () => {
    const collection = buildAircraftFeatureCollection(
      input({
        aircraft: records(nonPositioned),
        selectedIcao: "acc31a",
        track,
      }),
    );

    expect(collection.features).toHaveLength(1);
    const [marker] = collection.features;
    expect(marker?.geometry.coordinates).toEqual([-81.28, 30.45]);
    expect(marker?.properties).toMatchObject({
      icao: "acc31a",
      selected: true,
      lastKnown: true,
      stale: true,
      opacity: STALE_OPACITY,
    });
    expect(marker?.properties.label).toBe("AAL3270\nFL328\nLast known 2m ago");
  });

  it("draws no last-known marker for an aircraft that is not selected", () => {
    const collection = buildAircraftFeatureCollection(
      input({ aircraft: records(nonPositioned), selectedIcao: null, track }),
    );
    expect(collection.features).toHaveLength(0);
  });

  it("draws nothing for a selected aircraft whose sighting has no point yet", () => {
    // The observed case: an alert fired at sighting open, before the first
    // CPR decode, so there is genuinely nowhere to draw it.
    const collection = buildAircraftFeatureCollection(
      input({
        aircraft: records(nonPositioned),
        selectedIcao: "acc31a",
        track: { icao: "acc31a", points: [] },
      }),
    );
    expect(collection.features).toHaveLength(0);
  });

  it("draws the live marker, not a last-known one, once the aircraft has a position", () => {
    const collection = buildAircraftFeatureCollection(
      input({
        aircraft: records({
          ...nonPositioned,
          position: { lat: 30.4, lon: -81.27 },
          position_source: "adsb",
        }),
        selectedIcao: "acc31a",
        track,
      }),
    );
    expect(collection.features).toHaveLength(1);
    expect(collection.features[0]?.properties.lastKnown).toBe(false);
    expect(collection.features[0]?.geometry.coordinates).toEqual([
      -81.27, 30.4,
    ]);
  });

  it("ignores a track that belongs to another aircraft", () => {
    const collection = buildAircraftFeatureCollection(
      input({
        aircraft: records(nonPositioned),
        selectedIcao: "acc31a",
        track: { ...track, icao: "abc123" },
      }),
    );
    expect(collection.features).toHaveLength(0);
  });

  it("respects the live filters like every other marker", () => {
    const collection = buildAircraftFeatureCollection(
      input({
        aircraft: records(nonPositioned),
        selectedIcao: "acc31a",
        track,
        visibleIcaos: new Set(),
      }),
    );
    expect(collection.features).toHaveLength(0);
  });
});
