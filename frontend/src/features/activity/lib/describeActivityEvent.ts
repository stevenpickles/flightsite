/**
 * Plain-language labels for the activity feed (SPEC §55) — one entry per
 * `docs/API.md` §3.9 event type, plus every `receiver_record` and `milestone`
 * sub-kind.
 *
 * **This module is where the English lives, and that is deliberate.** The
 * backend ships structured payloads — `{range_nm: 412.75, previous_nm: 401.2}`
 * — rather than sentences, because a stored sentence is a stored rendering
 * decision: it cannot be re-worded, re-ordered or translated after the fact,
 * and it would freeze a formatting choice into a table retained indefinitely
 * (`docs/DATA_MODEL.md` §11). So the row's wording is a pure function of the
 * event, computed here, mirroring `features/sighting-detail/lib/eventDescriptions.ts`.
 *
 * Every path degrades rather than throws. `payload` arrives as
 * `Record<string, unknown>` — from a REST page or, unvalidated beyond its
 * envelope, from a WebSocket frame — so nothing here indexes into it without
 * checking the type it got back, and a missing field drops out of the detail
 * line instead of rendering `undefined`. An event type this build has never
 * heard of still produces a readable label from its own slug, which is what
 * lets a client survive a backend that has learned to say something new (§6).
 */

import type { ActivityEvent } from "@/lib/api/activity";
import type { UnitSystem } from "@/lib/api/config";
import { emergencyHeadline } from "@/lib/emergency";
import { formatSightingDuration } from "@/features/sightings/lib/format";
import {
  cardinalFromDegrees,
  formatDistance,
} from "@/features/receiver/lib/format";

export interface ActivityDescription {
  /** The row's headline. Never empty. */
  label: string;
  /** The secondary line, or `null` when the event has nothing to add. */
  detail: string | null;
}

type Payload = Record<string, unknown>;

function str(payload: Payload, key: string): string | null {
  const value = payload[key];
  return typeof value === "string" && value.length > 0 ? value : null;
}

function num(payload: Payload, key: string): number | null {
  const value = payload[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function bool(payload: Payload, key: string): boolean | null {
  const value = payload[key];
  return typeof value === "boolean" ? value : null;
}

/** Joins the parts of a detail line, dropping every absent one. Returns
 * `null` rather than an empty string so callers never render a blank line. */
function join(
  parts: readonly (string | null)[],
  separator = " · ",
): string | null {
  const present = parts.filter((part): part is string => part !== null);
  return present.length === 0 ? null : present.join(separator);
}

function count(value: number): string {
  return value.toLocaleString();
}

/** A one-decimal distance in the receiver's display units. */
function distanceIn(units: UnitSystem): (valueNm: number) => string {
  return (valueNm) => formatDistance(valueNm, units) ?? "";
}

/**
 * `"receiver_offline"` -> `"Receiver offline"`.
 *
 * A local four-line helper rather than an import of
 * `features/analytics/lib/format.ts`'s equivalent: the Analytics feature is
 * route-level `lazy` precisely to keep its module graph out of the initial
 * bundle, and reaching into it for one string function would pull a piece of
 * that graph back into the Live Map's chunk.
 */
function humanize(slug: string): string {
  const spaced = slug.replaceAll("_", " ").trim();
  if (spaced.length === 0) {
    return "Activity";
  }
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

/**
 * The airframe identity line every aircraft-scoped event shares: whichever
 * of registration / model / operator the metadata actually resolved, falling
 * back to the ICAO address so a row about an unknown airframe still names it
 * (`docs/API.md` §2.7 — unknown is `null`, not a blank).
 *
 * The callsign sits between the two (review R2-15). It is not metadata, it
 * is broadcast, so it is present on a fresh install with nothing imported —
 * exactly the state in which this function used to fall all the way through
 * to the hex and make every feed row read "First ever sighting · 1D1713"
 * while the payload carried `"callsign": "N355MD"`. SPEC §49's sibling
 * surface asks for "callsign/tail" precisely because a hex address is not
 * how a human identifies an aircraft.
 *
 * When the callsign stands in for the address, the address follows it: a
 * callsign names a flight, and the hex is what the rest of the app — the
 * row's own link included — identifies the airframe by.
 */
function airframe(payload: Payload, icao: string | null): string | null {
  const hex = (icao ?? str(payload, "icao"))?.toUpperCase() ?? null;
  const registration = str(payload, "registration");
  const callsign = str(payload, "callsign");
  const identity = registration ?? callsign ?? hex;
  const address = registration === null && callsign !== null ? hex : null;
  return join([
    identity,
    address,
    str(payload, "model"),
    str(payload, "operator"),
  ]);
}

/** `"412.8 nm (previous 401.2 nm)"`, or just the value when there is no
 * previous — the first record of its kind has nothing to have beaten. */
function beating(
  value: number,
  previous: number | null,
  format: (n: number) => string,
): string {
  return previous === null
    ? format(value)
    : `${format(value)} (previous ${format(previous)})`;
}

function describeRecord(payload: Payload): ActivityDescription {
  switch (str(payload, "record")) {
    case "max_simultaneous": {
      const value = num(payload, "value");
      return {
        label: "New record: most aircraft at once",
        detail:
          value === null
            ? null
            : `${beating(value, num(payload, "previous"), count)} aircraft`,
      };
    }
    case "busiest_day": {
      const value = num(payload, "value");
      const day = str(payload, "day");
      const previousDay = str(payload, "previous_day");
      return {
        label: "New busiest day",
        detail: join([
          day,
          value === null ? null : `${count(value)} messages`,
          previousDay === null ? null : `previous ${previousDay}`,
        ]),
      };
    }
    case "longest_sighting": {
      const seconds = num(payload, "duration_s");
      const previous = num(payload, "previous_s");
      return {
        label: "New longest sighting",
        detail:
          seconds === null
            ? null
            : beating(seconds, previous, formatSightingDuration),
      };
    }
    default:
      // A record kind this build does not know — the `receiver_record` type is
      // open on the backend precisely so a new one is a producer rather than a
      // migration, so the row says what it can and stays.
      return { label: "New receiver record", detail: null };
  }
}

function describeMilestone(
  payload: Payload,
  icao: string | null,
): ActivityDescription {
  switch (str(payload, "kind")) {
    case "unique_aircraft": {
      const threshold = num(payload, "threshold");
      return {
        label:
          threshold === null
            ? "Unique-aircraft milestone"
            : `${count(threshold)}th unique aircraft`,
        detail: airframe(payload, icao),
      };
    }
    case "first_military":
      return {
        label: "First military aircraft ever seen",
        detail: airframe(payload, icao),
      };
    default: {
      // Every milestone carries its natural key (`first_type_B52`,
      // `unique_aircraft_1000`), so even an unrecognised kind has something
      // honest to show.
      const key = str(payload, "key");
      return {
        label: key === null ? "Milestone reached" : humanize(key),
        detail: airframe(payload, icao),
      };
    }
  }
}

/** `"12 msg/s"` — one decimal below ten, where a decimal still means something. */
function rate(value: number): string {
  return `${value.toFixed(value < 10 ? 1 : 0)} msg/s`;
}

/**
 * A receiver self-alert (roadmap slice 088) — `self_alert_raised` /
 * `self_alert_restored`.
 *
 * Payloads per `activity.producers.self_alert_events`: `{condition,
 * since_ms, duration_s, ...detail}`, where `decoder_down`'s detail is
 * `{minutes, error}` and `message_rate`'s is `{rate_msgs_s, baseline_msgs_s,
 * share_pct, minutes, baseline_weeks}`. Exported because the browser
 * notification for the same event says the same thing
 * (`features/notifications/lib/compose.ts`) — one wording, two surfaces.
 */
export function describeSelfAlert(
  payload: Payload,
  raised: boolean,
): ActivityDescription {
  const condition = str(payload, "condition");
  const minutes = num(payload, "minutes");
  const duration = num(payload, "duration_s");
  const lasted =
    duration === null ? null : `lasted ${formatSightingDuration(duration)}`;

  if (condition === "decoder_down") {
    return raised
      ? {
          label: "Self-alert: decoder down",
          detail: join([
            minutes === null ? null : `disconnected for over ${minutes} min`,
            str(payload, "error"),
          ]),
        }
      : { label: "Self-alert cleared: decoder back", detail: lasted };
  }

  if (condition === "message_rate") {
    if (!raised) {
      return {
        label: "Self-alert cleared: message rate recovered",
        detail: lasted,
      };
    }
    const current = num(payload, "rate_msgs_s");
    const baseline = num(payload, "baseline_msgs_s");
    const share = num(payload, "share_pct");
    return {
      label: "Self-alert: message rate collapsed",
      detail: join([
        current === null || baseline === null
          ? null
          : `${rate(current)} against a usual ${rate(baseline)} for this hour`,
        share === null || minutes === null
          ? null
          : `below ${share}% for ${minutes} min`,
      ]),
    };
  }

  // A condition this build predates: still say which way it went.
  return {
    label: raised ? "Self-alert raised" : "Self-alert cleared",
    detail: condition === null ? lasted : join([humanize(condition), lasted]),
  };
}

export function describeActivityEvent(
  event: ActivityEvent,
  units: UnitSystem = "aviation",
): ActivityDescription {
  const { payload, icao } = event;
  switch (event.type) {
    case "first_ever_aircraft":
      return {
        label: "First ever sighting",
        detail: join([airframe(payload, icao), str(payload, "type_code")]),
      };

    case "new_type": {
      const typeCode = str(payload, "type_code");
      return {
        label:
          typeCode === null
            ? "First example of a new type"
            : `New aircraft type: ${typeCode}`,
        detail: airframe(payload, icao),
      };
    }

    case "range_record": {
      const rangeNm = num(payload, "range_nm");
      const bearing = num(payload, "bearing_deg");
      return {
        label: "New maximum range record",
        detail: join([
          rangeNm === null
            ? null
            : beating(rangeNm, num(payload, "previous_nm"), distanceIn(units)),
          bearing === null
            ? null
            : `bearing ${Math.round(bearing)}° ${cardinalFromDegrees(bearing)}`,
        ]),
      };
    }

    case "receiver_record":
      return describeRecord(payload);

    case "milestone":
      return describeMilestone(payload, icao);

    case "receiver_offline": {
      const uptime = num(payload, "uptime_s");
      return {
        label: "Receiver went offline",
        detail: join([
          str(payload, "error"),
          uptime === null ? null : `after ${formatSightingDuration(uptime)} up`,
        ]),
      };
    }

    case "receiver_restored": {
      const outage = num(payload, "outage_s");
      return {
        label: "Receiver back online",
        detail:
          outage === null
            ? null
            : `after ${formatSightingDuration(outage)} offline`,
      };
    }

    case "metadata_updated": {
      const source = str(payload, "source");
      // `ok` is the authoritative outcome; a payload that omits it is treated
      // as a plain update rather than as a failure, so a missing flag never
      // invents an error the backend did not report.
      const failed = bool(payload, "ok") === false;
      const rows = num(payload, "rows_imported");
      const rejected = num(payload, "rows_rejected");
      // Slice 131 (ADR-0021): a run the scheduler started says so, and one it
      // skipped (low disk) is not reported as a failed download. Both flags
      // are absent from events recorded before slice 131 — read as a manual
      // run, which is what every one of them was.
      const automatic = bool(payload, "automatic") === true;
      const skipped = bool(payload, "skipped") === true;
      const label = skipped
        ? "Automatic metadata update skipped"
        : failed
          ? automatic
            ? "Automatic metadata update failed"
            : "Metadata update failed"
          : automatic
            ? "Metadata updated automatically"
            : "Metadata updated";
      return {
        label: source === null ? label : `${label}: ${source}`,
        detail: failed
          ? str(payload, "error")
          : join([
              rows === null ? null : `${count(rows)} rows`,
              rejected === null || rejected === 0
                ? null
                : `${count(rejected)} rejected`,
              str(payload, "dataset_version"),
            ]),
      };
    }

    // The two alert types. Slice 038's engine emits them; slice 039 makes
    // them say something. `reason` is the engine's own sentence for the
    // match ("Rule: Military aircraft", "Emergency squawk 7700 (general
    // emergency)"), and it is the one payload field this module passes
    // through rather than rewording: it names a rule the *user* wrote, so
    // re-deriving a sentence here would drift from what the alert history
    // and the interesting panel say about the very same match.
    case "alert_triggered": {
      const reason = str(payload, "reason") ?? str(payload, "rule_name");
      return {
        // One prefix, not two: the engine's own `reason` already reads
        // "Rule: Military aircraft", and "Alert: Rule: Military aircraft"
        // was the result (review R2-05). The engine's wording is left alone
        // otherwise — it names a rule the *user* wrote.
        label:
          reason === null
            ? "Alert triggered"
            : `Alert: ${reason.replace(/^Rule:\s*/, "")}`,
        detail: airframe(payload, icao),
      };
    }

    // Slice 077 (`docs/design/077-feeders-page.md` "Activity"). Payloads
    // per the design record: `feeder_offline` carries `{feeder, label,
    // kind, since_ms, outage_s}`; `feeder_restored` carries the same
    // `feeder`/`label` plus `outage_s` for the episode that just closed.
    // Neither is aircraft-scoped (`icao` is always `null` for these), so
    // there is no airframe line — the feeder's own label is the subject.
    case "feeder_offline": {
      const label = str(payload, "label") ?? str(payload, "feeder");
      const outage = num(payload, "outage_s");
      return {
        label: label === null ? "Feed offline" : `Feed offline: ${label}`,
        detail:
          outage === null ? null : `down for ${formatSightingDuration(outage)}`,
      };
    }

    case "feeder_restored": {
      const label = str(payload, "label") ?? str(payload, "feeder");
      const outage = num(payload, "outage_s");
      return {
        label: label === null ? "Feed restored" : `Feed restored: ${label}`,
        detail:
          outage === null ? null : `down for ${formatSightingDuration(outage)}`,
      };
    }

    // Roadmap slice 088. One pair for every self-alert condition the backend
    // detects itself; `payload.condition` says which (a feeder outage is
    // announced by `feeder_offline` instead).
    case "self_alert_raised":
    case "self_alert_restored":
      return describeSelfAlert(payload, event.type === "self_alert_raised");

    case "emergency_squawk": {
      return {
        // SPEC §47 wants these prominent rather than one entry among the
        // alerts — which is why the backend gives them a type of their own —
        // so the code, and since slice 086 the kind in plain words, go in
        // the headline rather than the detail line. The same type carries an
        // emergency the decoder's emergency state declared with no squawk
        // at all; `emergencyHeadline` leads with the kind then, and the
        // engine's `reason` ("Decoder emergency state: minimum fuel") names
        // the source in the detail line.
        label: emergencyHeadline(
          str(payload, "squawk"),
          str(payload, "emergency_source"),
          str(payload, "emergency_kind"),
        ),
        detail: join([str(payload, "reason"), airframe(payload, icao)]),
      };
    }

    default:
      // Exhaustive over today's vocabulary; this arm exists for a backend that
      // has learned a type this build predates (§6). Rendering the humanized
      // slug is strictly better than rendering nothing.
      return { label: humanize(event.type), detail: null };
  }
}
