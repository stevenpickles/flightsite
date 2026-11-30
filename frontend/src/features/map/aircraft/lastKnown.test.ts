import { describe, expect, it } from "vitest";

import {
  focusTarget,
  lastKnownPosition,
} from "@/features/map/aircraft/lastKnown";
import type { LiveAircraftRecord } from "@/features/map/aircraft/store/useLiveAircraftStore";
import type { LiveAircraft } from "@/lib/api/live";
import { makeRecord } from "@/test/liveAircraftFixtures";

function aircraftOf(
  entry: Partial<LiveAircraft>,
): Record<string, LiveAircraftRecord> {
  const record = makeRecord({ icao: "acc31a", ...entry });
  return { [record.aircraft.icao]: record };
}

const point = { lat: 30.45, lon: -81.28, at: 1_000 };
const track = {
  icao: "acc31a",
  points: [{ lat: 30.5, lon: -81.3, at: 0 }, point],
};

describe("lastKnownPosition", () => {
  it("is the newest track point, by identity, for a selected aircraft with no position", () => {
    expect(
      lastKnownPosition({
        aircraft: aircraftOf({ position: null }),
        selectedIcao: "acc31a",
        track,
      }),
    ).toBe(point);
  });

  it("is null while the aircraft has a current position", () => {
    expect(
      lastKnownPosition({
        aircraft: aircraftOf({ position: { lat: 1, lon: 2 } }),
        selectedIcao: "acc31a",
        track,
      }),
    ).toBeNull();
  });

  it("is null with no selection, no live record or an empty track", () => {
    const aircraft = aircraftOf({ position: null });
    expect(
      lastKnownPosition({ aircraft, selectedIcao: null, track }),
    ).toBeNull();
    expect(
      lastKnownPosition({ aircraft: {}, selectedIcao: "acc31a", track }),
    ).toBeNull();
    expect(
      lastKnownPosition({
        aircraft,
        selectedIcao: "acc31a",
        track: { icao: "acc31a", points: [] },
      }),
    ).toBeNull();
  });
});

describe("focusTarget", () => {
  it("prefers the current position over the last known one", () => {
    expect(
      focusTarget({
        aircraft: aircraftOf({ position: { lat: 1, lon: 2 } }),
        selectedIcao: "acc31a",
        track,
      }),
    ).toEqual({ lat: 1, lon: 2 });
  });

  it("falls back to the last known position, then to nothing", () => {
    const aircraft = aircraftOf({ position: null });
    expect(focusTarget({ aircraft, selectedIcao: "acc31a", track })).toBe(
      point,
    );
    expect(
      focusTarget({ aircraft, selectedIcao: "acc31a", track: null }),
    ).toBeNull();
  });
});
