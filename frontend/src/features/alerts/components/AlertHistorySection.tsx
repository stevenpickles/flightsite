import { useId } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { AlertSeverityBadge } from "@/features/sightings/components/AlertSeverityBadge";
import {
  builtinKeyLabel,
  SEVERITY_OPTIONS,
} from "@/features/alerts/lib/vocabulary";
import {
  formatAltitude,
  formatDistance,
  formatReceiverLocalDateTime,
} from "@/features/aircraft-detail/lib/format";
import {
  ALERT_MATCHES_POLL_MS,
  useAlertMatchesQuery,
  type AlertMatch,
} from "@/lib/api/alertMatches";
import { useConfigQuery, type UnitSystem } from "@/lib/api/config";
import type { AlertSeverity } from "@/lib/api/sightings";

const SELECT_CLASSES =
  "flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm shadow-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-50";

const PAGE_SIZE = 25;

/** URL parameters this section owns, beside the page's `tab` / `rule_id`. */
const SEVERITY_PARAM = "severity";
const OFFSET_PARAM = "offset";

/** `?severity=` as a known severity, or `""` (every severity) for anything
 * else — a hand-edited or stale link must degrade to the unfiltered view
 * rather than send the endpoint a value it rejects. */
function parseSeverity(raw: string | null): AlertSeverity | "" {
  return SEVERITY_OPTIONS.find((option) => option.value === raw)?.value ?? "";
}

/** `?offset=` as a non-negative integer, or 0 for anything else. */
function parseOffset(raw: string | null): number {
  if (raw === null || !/^\d+$/.test(raw)) {
    return 0;
  }
  const parsed = Number.parseInt(raw, 10);
  return Number.isSafeInteger(parsed) ? parsed : 0;
}

/**
 * The detector behind a match that no rule produced (SPEC §47).
 *
 * Only ever rendered for a built-in. For a *rule* match the stored `reason`
 * already is `"Rule: " + rule.name`, so printing the rule's name beside it
 * put the same string on the row twice — two of the five things a row said
 * were one thing said twice (R4-08). `match.rule` stays in the payload to
 * link to and to survive a rename; it is not a second label.
 */
function builtinLabel(match: AlertMatch): string {
  return match.builtin_key !== null
    ? builtinKeyLabel(match.builtin_key)
    : "Built-in detector";
}

/**
 * The aircraft in terms a person recognises — `"RCH492 · C17 · 05-5153"`.
 *
 * Whatever of callsign, type and registration is known, in that order: the
 * callsign is what a listener heard, the type is what they looked up, the
 * registration is what is painted on the tail. All three may be absent on a
 * fresh install whose metadata import has not run, and `null` there means
 * §2.7's absence — so the fallback is the ICAO address itself rather than
 * the word "Unknown", which would name nothing at all.
 */
function identityLabel(match: AlertMatch): string {
  const parts = [match.callsign, match.aircraft_type, match.registration];
  // Non-empty string, not merely `!== null`: a recorded fixture or an older
  // backend that predates these fields sends them as absent rather than as
  // null, and `undefined` passing a null check would render the word
  // "undefined" into the one line whose whole job is to be recognisable.
  const known = parts.filter(
    (part): part is string => typeof part === "string" && part.length > 0,
  );
  return known.length > 0 ? known.join(" · ") : match.icao.toUpperCase();
}

interface MatchRowProps {
  match: AlertMatch;
  timezone: string;
  units: UnitSystem;
}

function MatchRow({ match, timezone, units }: MatchRowProps) {
  const identity = identityLabel(match);
  const address = match.icao.toUpperCase();
  // `?? null` for the same reason `identityLabel` checks the type: a payload
  // that predates these fields omits them, and the formatters answer `null`
  // for a value they do not have rather than for one that is missing.
  const closest = formatDistance(match.closest_approach_nm ?? null, units);
  const lowest = formatAltitude(match.lowest_altitude_ft ?? null, units);
  return (
    <li className="flex flex-wrap items-baseline gap-x-3 gap-y-1 rounded-md border border-border bg-card px-3 py-2">
      <time
        dateTime={match.at}
        className="font-mono text-xs text-muted-foreground"
      >
        {formatReceiverLocalDateTime(match.at, timezone)}
      </time>
      <AlertSeverityBadge severity={match.severity} />
      <Link
        to={`/aircraft/${match.icao}`}
        className="text-sm font-medium text-accent hover:underline"
      >
        {identity}
      </Link>
      {/* The address, once, and only when the identity is not already it. */}
      {identity !== address && (
        <span className="font-mono text-xs text-muted-foreground">
          {address}
        </span>
      )}
      <span className="text-sm text-foreground">{match.reason}</span>
      {match.rule === null && (
        <span className="text-xs text-muted-foreground">
          {builtinLabel(match)}
        </span>
      )}
      {/* The sighting's records, which is what they are: `alert_matches`
          stores no position of its own, so these are not a snapshot of the
          instant the rule fired. */}
      {closest !== null && (
        <span className="text-xs text-muted-foreground">Closest {closest}</span>
      )}
      {lowest !== null && (
        <span className="text-xs text-muted-foreground">Lowest {lowest}</span>
      )}
      <Link
        to={`/sightings/${String(match.sighting_id)}`}
        className="text-xs text-accent hover:underline"
      >
        Sighting {match.sighting_id}
      </Link>
      {match.notified && (
        <span className="text-xs text-muted-foreground">Notified</span>
      )}
    </li>
  );
}

/**
 * Why an empty page is empty, in the narrowest terms that are true: an
 * unfiltered history that has never fired reads differently from a rule that
 * has caught nothing, and both read differently from paging past the end.
 */
function emptyMessage({
  offset,
  severity,
  ruleFilter,
}: {
  offset: number;
  severity: AlertSeverity | "";
  ruleFilter: { id: number; name: string } | null;
}): string {
  if (offset > 0) {
    return "No more alerts in this direction.";
  }
  if (ruleFilter !== null) {
    return severity === ""
      ? `“${ruleFilter.name}” has not fired yet.`
      : `“${ruleFilter.name}” has not fired at this severity.`;
  }
  return severity === ""
    ? "No alerts have fired yet."
    : "No alerts have fired at this severity.";
}

export interface AlertHistorySectionProps {
  /**
   * The rule the history is narrowed to, or `null` for every rule (issue
   * #98). The *name* travels with the id because the heading has to say
   * which rule is on screen, and this section never reads the rule list —
   * asking for it purely to resolve one name it was already handed would be
   * a second request for a string the caller has.
   */
  ruleFilter?: { id: number; name: string } | null;
  /** Drops back to every rule. Absent when the caller offers no per-rule
   * drill-down at all, in which case the clear control is not rendered. */
  onClearRuleFilter?: () => void;
}

/**
 * The alert match history (docs/API.md §3.9, roadmap slice 041): every alert
 * that has actually fired, newest first.
 *
 * A record rather than a re-derivation. Each row shows the `reason` that was
 * stored when the match happened, so renaming or retuning a rule afterwards
 * does not rewrite what the user was told at the time — and a match whose
 * rule has since been deleted is simply gone, because deleting a rule
 * deletes the matches it produced.
 *
 * A record that keeps up with itself. The newest page re-reads every
 * {@link ALERT_MATCHES_POLL_MS} while it is on screen, because a page whose
 * subject is "every alert that has fired" and which cannot show an alert
 * that fired a minute ago is not telling the truth about its own subject —
 * it was possible to sit on this tab while five alerts reached the database
 * and see none of them. Only the newest unfiltered page polls; see
 * `isNewestPage` below for why paging back switches it off.
 *
 * Paging is "older/newer" rather than numbered: the endpoint deliberately
 * reports no total, the history growing without bound over a multi-year
 * install, so a page count would be a number nobody can compute. A page
 * that comes back short of `PAGE_SIZE` is the end.
 *
 * The rule filter (issue #98) is a *prop*, not state of this section: the
 * "Show matches" affordance that sets it lives on a rule card in a sibling
 * area, so the page above both owns the choice. Filtering is server-side —
 * `rule_id` reaches the endpoint and takes part in the query key — rather
 * than a client-side filter of the current page, which would show a
 * near-empty page whenever the rule in question was not the noisy one.
 *
 * The heading that names the filtered rule appears only *while* a filter is
 * on. Unfiltered, the History tab already says what this is and a permanent
 * "all rules" heading would only restate it; a heading that appears when the
 * view is narrowed and disappears when it is not is the state change worth
 * announcing. It also leaves the unfiltered section — the one the visual
 * baselines photograph — pixel-identical.
 */
export function AlertHistorySection({
  ruleFilter = null,
  onClearRuleFilter,
}: AlertHistorySectionProps = {}) {
  // Severity and page offset live in the URL beside the page's `tab` and
  // `rule_id` (issue #211), so a refresh on page 3 filtered to High returns
  // to page 3 filtered to High.
  const [searchParams, setSearchParams] = useSearchParams();
  const severity = parseSeverity(searchParams.get(SEVERITY_PARAM));
  const offset = parseOffset(searchParams.get(OFFSET_PARAM));

  /** Writes the history's own params, dropping each at its default so the
   * unfiltered newest page keeps a clean URL. */
  function updateHistoryParams(next: {
    severity?: AlertSeverity | "";
    offset?: number;
  }) {
    setSearchParams(
      (previous) => {
        const params = new URLSearchParams(previous);
        if (next.severity !== undefined) {
          if (next.severity === "") {
            params.delete(SEVERITY_PARAM);
          } else {
            params.set(SEVERITY_PARAM, next.severity);
          }
        }
        if (next.offset !== undefined) {
          if (next.offset === 0) {
            params.delete(OFFSET_PARAM);
          } else {
            params.set(OFFSET_PARAM, String(next.offset));
          }
        }
        return params;
      },
      { replace: true },
    );
  }
  const severityId = useId();
  const headingId = useId();

  const configQuery = useConfigQuery();
  const timezone = configQuery.data?.config.timezone ?? "UTC";
  const units = configQuery.data?.config.units ?? "aviation";

  // The newest page of the history is a live record; anything else is a
  // fixed window into the past. Polling only the former is what lets an
  // alert that just fired appear without also shuffling rows under a reader
  // who paged back or narrowed by severity deliberately. A rule filter is
  // not an exclusion: "what is this rule catching" is just as live a
  // question as "what is firing", and it is still page one.
  const isNewestPage = offset === 0 && severity === "";

  const matchesQuery = useAlertMatchesQuery(
    {
      limit: PAGE_SIZE,
      offset,
      ...(severity === "" ? {} : { severity }),
      ...(ruleFilter === null ? {} : { rule_id: ruleFilter.id }),
    },
    { refetchInterval: isNewestPage ? ALERT_MATCHES_POLL_MS : false },
  );

  const items = matchesQuery.data?.items ?? [];
  const hasOlder = items.length === PAGE_SIZE;

  return (
    <div
      className="flex flex-col gap-4"
      {...(ruleFilter === null
        ? {}
        : // aria-labelledby is prohibited on a generic div, so the name needs
          // a role that accepts one (#398). Only when filtered: unfiltered
          // there is no heading to name it.
          { role: "region", "aria-labelledby": headingId })}
    >
      {ruleFilter !== null && (
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 id={headingId} className="text-sm font-semibold text-foreground">
            Alert history: {ruleFilter.name}
          </h2>
          {onClearRuleFilter && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => {
                // The caller's clear also resets the offset, in the same
                // navigation — a second `setSearchParams` here would be
                // overwritten by it.
                onClearRuleFilter();
              }}
            >
              Show all rules
            </Button>
          )}
        </div>
      )}

      <div className="flex flex-col gap-1.5 sm:max-w-56">
        <Label htmlFor={severityId}>Severity</Label>
        <select
          id={severityId}
          className={SELECT_CLASSES}
          value={severity}
          onChange={(event) => {
            updateHistoryParams({
              severity: parseSeverity(event.target.value),
              offset: 0,
            });
          }}
        >
          <option value="">All severities</option>
          {SEVERITY_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </div>

      {matchesQuery.isPending && (
        <p className="text-sm text-muted-foreground">Loading alert history…</p>
      )}

      {matchesQuery.isError && (
        <p role="alert" className="text-sm text-destructive">
          Could not load the alert history
          {matchesQuery.error instanceof Error
            ? `: ${matchesQuery.error.message}`
            : "."}
        </p>
      )}

      {matchesQuery.data && items.length === 0 && (
        <p className="text-sm text-muted-foreground">
          {emptyMessage({ offset, severity, ruleFilter })}
        </p>
      )}

      {items.length > 0 && (
        <ul aria-label="Alert history" className="flex flex-col gap-2">
          {items.map((match) => (
            <MatchRow
              key={match.id}
              match={match}
              timezone={timezone}
              units={units}
            />
          ))}
        </ul>
      )}

      <div className="flex gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={offset === 0}
          onClick={() => {
            updateHistoryParams({ offset: Math.max(0, offset - PAGE_SIZE) });
          }}
        >
          Newer
        </Button>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!hasOlder}
          onClick={() => {
            updateHistoryParams({ offset: offset + PAGE_SIZE });
          }}
        >
          Older
        </Button>
      </div>
    </div>
  );
}
