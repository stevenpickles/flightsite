/**
 * Where the selected aircraft *was*, when the live picture cannot say where it
 * *is* (issue #358).
 *
 * The live record carries no position for an aircraft the receiver hears only
 * in Mode S: a distant airliner can transmit for minutes before the decoder
 * assembles its first CPR pair, and the alert rules that fire at sighting open
 * ("first-ever aircraft", "locally rare aircraft") fire in exactly that window.
 * The backend keeps a decoded position sticky for as long as the aircraft stays
 * in the live set (`backend/src/flightsite/live/aircraft.py`), so a record with
 * no position either never had one, or was re-admitted after a silence longer
 * than `sighting.remove_s` while its sighting stayed open — in which case the
 * sighting's recorded path does hold positions, and the track backfill
 * (`useTrackBackfill`) has already put them in the selected track.
 *
 * The newest point of that track is therefore the honest last known position:
 * every point in it is dated by its fix (live points by the store's fix anchor,
 * backfilled ones by the sighting path's own timestamps), it belongs to the
 * aircraft's *current* sighting, and it needs no API of its own.
 */

import type { LiveAircraftRecord } from "@/features/map/aircraft/store/useLiveAircraftStore";
import type { SelectedTrack, TrackPoint } from "@/features/map/aircraft/track";

/** The slice of the live store these helpers read. */
export interface LastKnownSource {
  aircraft: Record<string, LiveAircraftRecord>;
  selectedIcao: string | null;
  track: SelectedTrack | null;
}

/**
 * The selected aircraft's last known position, or `null` when it has a
 * current one (the map then draws the aircraft itself), has left the live set,
 * or has no recorded point at all in this sighting.
 *
 * Returns the track's own point object, not a copy, so a React selector over
 * this is referentially stable between frames that do not change the track.
 */
export function lastKnownPosition(source: LastKnownSource): TrackPoint | null {
  const { aircraft, selectedIcao, track } = source;
  if (selectedIcao === null) {
    return null;
  }
  const record = aircraft[selectedIcao];
  if (record === undefined || record.aircraft.position !== null) {
    return null;
  }
  if (track === null || track.icao !== selectedIcao) {
    return null;
  }
  return track.points[track.points.length - 1] ?? null;
}

/**
 * Where the map should centre to show the selected aircraft: its current
 * position, else its last known one, else `null` (nothing to show yet).
 *
 * The raw reported position rather than the interpolated one: the camera eases
 * over a few hundred milliseconds, in which a projection would move the target
 * by less than the icon's own width.
 */
export function focusTarget(
  source: LastKnownSource,
): { lat: number; lon: number } | null {
  const { aircraft, selectedIcao } = source;
  if (selectedIcao === null) {
    return null;
  }
  const position = aircraft[selectedIcao]?.aircraft.position ?? null;
  if (position !== null) {
    return position;
  }
  return lastKnownPosition(source);
}
