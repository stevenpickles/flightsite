import { DetailRow, HealthCard } from "@/features/health/components/HealthCard";
import {
  StatusPill,
  type StatusTone,
} from "@/features/health/components/StatusPill";
import { formatAgeAgo, NOT_AVAILABLE } from "@/features/health/lib/format";
import {
  formatDurationCompact,
  formatReceiverLocalDateTime,
} from "@/features/receiver/lib/format";
import type {
  DiagnosticsSdrWatchdog,
  SdrWatchdogStatus,
} from "@/lib/api/diagnostics";

interface SdrWatchdogHealthCardProps {
  watchdog: DiagnosticsSdrWatchdog;
  timezone: string;
}

const STATUS: Record<SdrWatchdogStatus, { tone: StatusTone; label: string }> = {
  not_installed: { tone: "idle", label: "Not installed" },
  ok: { tone: "ok", label: "Running" },
  stale: { tone: "warn", label: "Not reporting" },
  unreadable: { tone: "warn", label: "Unreadable" },
  unsupported_version: { tone: "unknown", label: "Unknown format" },
};

/** What the card says under its header when there are no figures to show. */
const NOTE: Partial<Record<SdrWatchdogStatus, string>> = {
  not_installed:
    'The optional host watchdog restarts the decoder after an SDR dongle drops off USB. It is not installed here, or its status directory is not mounted into FlightSite — see INSTALL.md, "SDR dongle resilience".',
  stale:
    "The watchdog has stopped updating its status: it is stopped (perhaps for maintenance), or has been uninstalled.",
  unreadable: "The watchdog's status file could not be read.",
  unsupported_version:
    "The watchdog writes a status format this FlightSite version does not know. Upgrade FlightSite to read it.",
};

const REASON_LABEL: Record<string, string> = {
  not_live: "decoder stopped processing samples",
  reappeared: "dongle reappeared",
};

function yesNo(
  value: boolean | null | undefined,
  yes: string,
  no: string,
): string {
  return value === true ? yes : value === false ? no : NOT_AVAILABLE;
}

function actionSummary(
  action: NonNullable<DiagnosticsSdrWatchdog["last_action"]>,
  timezone: string,
): string {
  const verb = action.dry_run === true ? "Would restart" : "Restarted";
  const target = action.target ?? "the decoder";
  const reason =
    action.reason === null
      ? null
      : (REASON_LABEL[action.reason] ?? action.reason);
  const when =
    action.at === null
      ? null
      : formatReceiverLocalDateTime(action.at, timezone);
  const outcome = action.ok === false ? " (failed)" : "";
  return [
    `${verb} ${target}${outcome}`,
    reason === null ? null : `— ${reason}`,
    when === null ? null : `at ${when}`,
  ]
    .filter((part) => part !== null)
    .join(" ");
}

/**
 * Roadmap slice 107 (issue #291): the optional host SDR watchdog of
 * ADR-0018, read from its own `status.json` through an opt-in read-only
 * mount (`diagnostics.sdr_watchdog`, `docs/API.md` §3.11).
 *
 * "Not installed" is a normal state rendered calmly (`idle`), not an error:
 * most installs never need the watchdog. Every state carries a word and an
 * icon, never colour alone (SPEC §80). Rendered only when the block is
 * present — absent from a backend older than the slice.
 */
export function SdrWatchdogHealthCard({
  watchdog,
  timezone,
}: SdrWatchdogHealthCardProps) {
  const status = STATUS[watchdog.status] ?? STATUS.unreadable;
  const note = NOTE[watchdog.status];
  const hasFigures = watchdog.status === "ok" || watchdog.status === "stale";
  const label =
    watchdog.status === "ok" && watchdog.dry_run === true
      ? "Running (dry run)"
      : status.label;

  return (
    <HealthCard
      titleId="health-sdr-watchdog"
      title="SDR watchdog"
      description="Optional host service that restarts the decoder after a USB dongle drop (ADR-0018)."
      status={<StatusPill tone={status.tone} label={label} />}
    >
      {note !== undefined && (
        <p className="mb-2 text-xs text-muted-foreground">{note}</p>
      )}
      {hasFigures && (
        <>
          <DetailRow
            label="Last report"
            value={
              watchdog.updated_at === null
                ? NOT_AVAILABLE
                : `${formatAgeAgo(watchdog.age_s)} (${formatReceiverLocalDateTime(watchdog.updated_at, timezone)})`
            }
          />
          <DetailRow
            label="Dongle"
            value={yesNo(watchdog.dongle?.present, "Present", "Absent")}
          />
          <DetailRow
            label="Dongle reappearances"
            value={watchdog.dongle?.reappearances ?? NOT_AVAILABLE}
          />
          <DetailRow
            label="Decoder"
            value={yesNo(
              watchdog.decoder?.live,
              "Live (samples advancing)",
              "Not live",
            )}
          />
          {watchdog.decoder?.last_advance_age_s != null && (
            <DetailRow
              label="Last sample advance"
              value={`${formatDurationCompact(watchdog.decoder.last_advance_age_s)} ago`}
            />
          )}
          <DetailRow
            label="Restarts left this hour"
            value={watchdog.budget_left ?? NOT_AVAILABLE}
          />
          <DetailRow
            label="Last action"
            value={
              watchdog.last_action === null
                ? "None since the watchdog started"
                : actionSummary(watchdog.last_action, timezone)
            }
          />
        </>
      )}
    </HealthCard>
  );
}
