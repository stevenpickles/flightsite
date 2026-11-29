import { DetailRow, HealthCard } from "@/features/health/components/HealthCard";
import {
  StatusPill,
  type StatusTone,
} from "@/features/health/components/StatusPill";
import {
  formatCount,
  formatReceiverLocalDateTime,
} from "@/features/receiver/lib/format";
import type { DiagnosticsWebhook } from "@/lib/api/diagnostics";

interface WebhookHealthCardProps {
  webhook: DiagnosticsWebhook;
  timezone: string;
}

type WebhookState =
  | "disabled"
  | "not_configured"
  | "not_running"
  | "failing"
  | "ready"
  | "healthy";

const STATE: Record<WebhookState, { tone: StatusTone; label: string }> = {
  disabled: { tone: "idle", label: "Disabled" },
  not_configured: { tone: "warn", label: "Not configured" },
  not_running: { tone: "warn", label: "Not running" },
  failing: { tone: "warn", label: "Last delivery failed" },
  ready: { tone: "ok", label: "Ready" },
  healthy: { tone: "ok", label: "Delivering" },
};

const NOTE: Partial<Record<WebhookState, string>> = {
  disabled: "The alert webhook is switched off. Enable it in Settings.",
  not_configured:
    "The webhook is enabled but has no URL, so nothing is being sent. Add one in Settings.",
  not_running:
    "The webhook is enabled and configured, but its delivery worker is not running, so nothing is being sent.",
  failing:
    "The most recent delivery failed. A successful delivery clears this; a test send does not.",
  ready:
    "The webhook is configured and waiting for its first alert. Nothing has been delivered yet.",
};

/** `last_error` never clears on success, so it only means "the last delivery
 * failed" when the last failure is not older than the last success. */
function lastDeliveryFailed(webhook: DiagnosticsWebhook): boolean {
  if (webhook.last_error == null) return false;
  const failure = webhook.last_failure_at;
  const success = webhook.last_success_at;
  if (failure == null || success == null) return true;
  return Date.parse(failure) >= Date.parse(success);
}

function webhookState(webhook: DiagnosticsWebhook): WebhookState {
  if (!webhook.enabled) return "disabled";
  if (!webhook.configured) return "not_configured";
  if (webhook.running === false) return "not_running";
  const failed = lastDeliveryFailed(webhook);
  if (failed) return "failing";
  return webhook.sent === 0 ? "ready" : "healthy";
}

/**
 * Roadmap slice 117 (issue #318): the optional alert webhook's delivery
 * counters from slice 111 (`diagnostics.webhook`, `docs/API.md` §3.11).
 *
 * `last_error` is FlightSite's own short wording (`timeout`, `HTTP 503`),
 * never the URL or a header value, and is shown exactly as received. Every
 * state carries a word and an icon, never colour alone (SPEC §80). Rendered
 * only when the block is present — absent from a backend older than slice 111.
 */
export function WebhookHealthCard({
  webhook,
  timezone,
}: WebhookHealthCardProps) {
  const state = webhookState(webhook);
  const { tone, label } = STATE[state];
  const note = NOTE[state];
  const active = state !== "disabled" && state !== "not_configured";
  const when = (iso: string | null | undefined) =>
    iso == null ? null : formatReceiverLocalDateTime(iso, timezone);
  const lastSuccess = when(webhook.last_success_at);
  const lastFailure = when(webhook.last_failure_at);

  return (
    <HealthCard
      titleId="health-webhook"
      title="Alert webhook"
      description="Optional outbound webhook for alerts; counts are since FlightSite started."
      status={<StatusPill tone={tone} label={label} />}
    >
      {note !== undefined && (
        <p className="mb-2 text-xs text-muted-foreground">{note}</p>
      )}
      {active && (
        <div data-testid="webhook-figures">
          <DetailRow
            label="Deliveries sent"
            value={formatCount(webhook.sent)}
          />
          <DetailRow
            label="Deliveries failed"
            value={formatCount(webhook.failed)}
          />
          <DetailRow label="Dropped" value={formatCount(webhook.dropped)} />
          <DetailRow
            label="Rate limited"
            value={formatCount(webhook.rate_limited)}
          />
          <DetailRow label="Coalesced" value={formatCount(webhook.coalesced)} />
          {lastSuccess !== null && (
            <DetailRow label="Last success" value={lastSuccess} />
          )}
          {webhook.last_error != null && (
            <>
              <DetailRow
                label={
                  lastDeliveryFailed(webhook)
                    ? "Last error"
                    : "Last error (since recovered)"
                }
                value={
                  <span className="break-words">{webhook.last_error}</span>
                }
              />
              {lastFailure !== null && (
                <DetailRow label="Last failure" value={lastFailure} />
              )}
            </>
          )}
        </div>
      )}
    </HealthCard>
  );
}
