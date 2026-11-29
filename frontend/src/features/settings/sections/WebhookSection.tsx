import { Send, Webhook } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { FieldError } from "@/features/setup/components/FieldError";
import { SectionSaveBar } from "@/features/settings/components/SectionSaveBar";
import { SettingsSection } from "@/features/settings/components/SettingsSection";
import {
  fieldErrorsFrom,
  fieldMessage,
  generalErrorMessage,
} from "@/features/settings/lib/errors";
import {
  buildWebhookPatch,
  isWebhookDirty,
  validateHeaderName,
  validateHeaderValue,
  validateHttpUrl,
  webhookDraftFromConfig,
  type WebhookDraft,
  type WebhookScope,
  type WebhookSeverity,
} from "@/features/settings/lib/webhook";
import { usePutConfigMutation } from "@/lib/api/config";
import type { FlightSiteConfig } from "@/lib/api/config";
import { useSendWebhookTestMutation } from "@/lib/api/webhook";

export interface WebhookSectionProps {
  config: FlightSiteConfig;
  /** `secrets_set` from the config response: whether a URL and a header
   * value are stored. The values themselves never reach the browser. */
  secretsSet: Record<string, boolean>;
}

const URL_SECRET = "webhook.url";
const HEADER_SECRET = "webhook.header_value";

const SEVERITY_OPTIONS: { value: WebhookSeverity; label: string }[] = [
  { value: "info", label: "Info and above" },
  { value: "interesting", label: "Interesting and above" },
  { value: "high", label: "High and above" },
  { value: "critical", label: "Critical only" },
];

/**
 * The optional alert webhook (roadmap slice 111, ADR-0019): one outbound
 * JSON `POST` per alert to a URL the owner chooses — ntfy, Gotify, Home
 * Assistant, Discord and the like — so a decoder outage reaches them with
 * no FlightSite tab open. Off by default.
 *
 * The URL is treated as a secret (it usually carries a token), exactly like
 * the AeroDataBox key: never displayed once saved, replaced by typing a new
 * one, removed only by the explicit "Clear". The optional header value is
 * the same. No restart badge: the backend reads the section on every
 * delivery.
 *
 * **Send test** posts to the *saved* configuration, so it is disabled while
 * the section has unsaved changes — testing what is on screen rather than
 * what is stored would report on a URL the backend does not have.
 */
export function WebhookSection({ config, secretsSet }: WebhookSectionProps) {
  const [baseline, setBaseline] = useState(() =>
    webhookDraftFromConfig(config.webhook),
  );
  const [draft, setDraft] = useState<WebhookDraft>(baseline);
  const [urlStored, setUrlStored] = useState(secretsSet[URL_SECRET] ?? false);
  const [headerStored, setHeaderStored] = useState(
    secretsSet[HEADER_SECRET] ?? false,
  );
  const mutation = usePutConfigMutation();
  const testMutation = useSendWebhookTestMutation();

  const isDirty = isWebhookDirty(draft, baseline);
  const fieldErrors = fieldErrorsFrom(mutation.error);

  const urlField = fieldMessage(
    draft.urlTouched ? validateHttpUrl(draft.urlInput) : null,
    fieldErrors["webhook.url"] ?? fieldErrors.webhook,
  );
  const headerNameField = fieldMessage(
    validateHeaderName(draft.headerName),
    fieldErrors["webhook.header_name"],
  );
  const headerValueField = fieldMessage(
    draft.headerValueTouched
      ? validateHeaderValue(draft.headerValueInput)
      : null,
    fieldErrors["webhook.header_value"],
  );
  const linkField = fieldMessage(
    validateHttpUrl(draft.linkBaseUrl),
    fieldErrors["webhook.link_base_url"],
  );

  const willHaveUrl = draft.urlTouched
    ? draft.urlInput.trim().length > 0
    : urlStored;

  function update(patch: Partial<WebhookDraft>) {
    setDraft({ ...draft, ...patch });
  }

  function handleUrlChange(value: string) {
    const patch: Partial<WebhookDraft> = { urlInput: value, urlTouched: true };
    if (value.trim().length > 0 && !urlStored && !draft.enabled) {
      patch.enabled = true;
    } else if (value.trim().length === 0 && !urlStored) {
      patch.enabled = false;
    }
    update(patch);
  }

  function handleSave() {
    testMutation.reset();
    mutation.mutate(buildWebhookPatch(draft), {
      onSuccess: (response) => {
        const next = webhookDraftFromConfig(response.config.webhook);
        setBaseline(next);
        setDraft(next);
        setUrlStored(response.secrets_set[URL_SECRET] ?? false);
        setHeaderStored(response.secrets_set[HEADER_SECRET] ?? false);
      },
    });
  }

  const testResult = testMutation.data;

  return (
    <SettingsSection
      id="settings-webhook"
      title="Webhook"
      description="Optionally send alerts to another service — ntfy, Gotify, Home Assistant, Discord — as a JSON POST, so you hear about a decoder outage without FlightSite open."
    >
      <div className="flex max-w-lg flex-col gap-3 rounded-lg border border-border bg-background p-3">
        <div className="flex gap-3">
          <Webhook
            className="mt-0.5 size-5 shrink-0 text-muted-foreground"
            aria-hidden="true"
          />
          <div className="space-y-1">
            <p className="text-sm font-medium">Webhook URL</p>
            <p className="text-xs text-muted-foreground">
              Treated as a secret — never displayed once saved. Local network
              addresses are fine; redirects are not followed.
            </p>
          </div>
        </div>

        <div className="flex flex-col gap-1.5">
          <Label htmlFor="settings-webhook-url">URL</Label>
          <Input
            id="settings-webhook-url"
            type="password"
            autoComplete="off"
            value={draft.urlInput}
            placeholder={
              urlStored && !draft.urlTouched
                ? "•••••••• (configured — leave blank to keep)"
                : "https://ntfy.sh/your-topic"
            }
            aria-invalid={urlField.message !== null}
            aria-describedby={
              urlField.message !== null
                ? "settings-webhook-url-error"
                : undefined
            }
            onChange={(event) => {
              handleUrlChange(event.target.value);
            }}
          />
          <FieldError
            id="settings-webhook-url-error"
            message={urlField.message}
          />
          {urlStored && !draft.urlTouched && (
            <div className="flex items-center justify-between">
              <p className="text-xs text-muted-foreground">
                A URL is currently stored.
              </p>
              <button
                type="button"
                onClick={() => {
                  update({ urlInput: "", urlTouched: true, enabled: false });
                }}
                className="text-xs font-medium text-destructive hover:underline"
              >
                Clear stored URL
              </button>
            </div>
          )}
          {!urlStored && !draft.urlTouched && (
            <p className="text-xs text-muted-foreground">Not configured.</p>
          )}
        </div>

        <label className="flex items-start gap-3">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={draft.enabled}
            disabled={!willHaveUrl}
            onChange={(event) => {
              update({ enabled: event.target.checked });
            }}
          />
          <span className="flex flex-col gap-0.5">
            <span className="text-sm">Send alerts to this webhook</span>
            <span className="text-xs text-muted-foreground">
              Requires a URL above
              {willHaveUrl ? "" : " — enter one to enable this"}.
            </span>
          </span>
        </label>
      </div>

      <fieldset className="flex max-w-lg flex-col gap-2">
        <legend className="mb-1 text-sm font-medium">What to send</legend>
        {(
          [
            {
              value: "self_alerts",
              title: "Receiver self-alerts only",
              help: "Decoder down, message rate collapsed, feeder offline — and a message when each clears.",
            },
            {
              value: "all",
              title: "All alerts",
              help: "Self-alerts plus aircraft alert matches and emergency squawks.",
            },
          ] satisfies { value: WebhookScope; title: string; help: string }[]
        ).map((option) => (
          <label key={option.value} className="flex items-start gap-3">
            <input
              type="radio"
              name="settings-webhook-scope"
              className="mt-0.5"
              value={option.value}
              checked={draft.scope === option.value}
              onChange={() => {
                update({ scope: option.value });
              }}
            />
            <span className="flex flex-col gap-0.5">
              <span className="text-sm">{option.title}</span>
              <span className="text-xs text-muted-foreground">
                {option.help}
              </span>
            </span>
          </label>
        ))}
        {draft.scope === "all" && (
          <div className="flex flex-col gap-1.5 pl-6">
            <Label htmlFor="settings-webhook-severity">
              Aircraft alerts at
            </Label>
            <select
              id="settings-webhook-severity"
              className="h-9 rounded-md border border-input bg-background px-2 text-sm"
              value={draft.minSeverity}
              onChange={(event) => {
                update({ minSeverity: event.target.value as WebhookSeverity });
              }}
            >
              {SEVERITY_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
            <p className="text-xs text-muted-foreground">
              At most 30 aircraft alerts an hour are sent; a self-alert that
              flaps is sent at most once every 5 minutes, and its latest state
              always arrives.
            </p>
          </div>
        )}
      </fieldset>

      <div className="flex max-w-lg flex-col gap-4">
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="settings-webhook-header-name">
              Extra header (optional)
            </Label>
            <Input
              id="settings-webhook-header-name"
              autoComplete="off"
              value={draft.headerName}
              placeholder="Authorization"
              aria-invalid={headerNameField.message !== null}
              onChange={(event) => {
                update({ headerName: event.target.value });
              }}
            />
            <FieldError
              id="settings-webhook-header-name-error"
              message={headerNameField.message}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="settings-webhook-header-value">Header value</Label>
            <Input
              id="settings-webhook-header-value"
              type="password"
              autoComplete="off"
              value={draft.headerValueInput}
              disabled={draft.headerName.trim().length === 0}
              placeholder={
                headerStored && !draft.headerValueTouched
                  ? "•••••••• (configured)"
                  : "Bearer …"
              }
              onChange={(event) => {
                update({
                  headerValueInput: event.target.value,
                  headerValueTouched: true,
                });
              }}
              aria-invalid={headerValueField.message !== null}
            />
            <FieldError
              id="settings-webhook-header-value-error"
              message={headerValueField.message}
            />
            {headerStored && !draft.headerValueTouched && (
              <button
                type="button"
                onClick={() => {
                  update({ headerValueInput: "", headerValueTouched: true });
                }}
                className="self-start text-xs font-medium text-destructive hover:underline"
              >
                Clear stored value
              </button>
            )}
          </div>
        </div>
        <p className="-mt-2 text-xs text-muted-foreground">
          For receivers that want a token in a header rather than the URL. The
          value is a secret, like the URL.
        </p>

        <div className="flex flex-col gap-1.5">
          <Label htmlFor="settings-webhook-link">
            FlightSite address for links (optional)
          </Label>
          <Input
            id="settings-webhook-link"
            inputMode="url"
            value={draft.linkBaseUrl}
            placeholder="http://flightsite.local:8090"
            aria-invalid={linkField.message !== null}
            onChange={(event) => {
              update({ linkBaseUrl: event.target.value });
            }}
          />
          <FieldError
            id="settings-webhook-link-error"
            message={linkField.message}
          />
          <p className="text-xs text-muted-foreground">
            How you reach this FlightSite. When set, each message links to the
            page that explains it.
          </p>
        </div>
      </div>

      <div className="flex max-w-lg flex-wrap items-center gap-3">
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={isDirty || !urlStored || testMutation.isPending}
          onClick={() => {
            testMutation.mutate();
          }}
        >
          <Send className="size-4" aria-hidden="true" />
          {testMutation.isPending ? "Sending…" : "Send test"}
        </Button>
        <div role="status" aria-live="polite" className="text-xs">
          {isDirty && urlStored && (
            <span className="text-muted-foreground">
              Save first — the test uses the saved settings.
            </span>
          )}
          {!isDirty && testResult?.ok === true && (
            <span className="text-accent">
              Delivered
              {testResult.status_code === null
                ? ""
                : ` (HTTP ${String(testResult.status_code)})`}
              .
            </span>
          )}
          {!isDirty && testResult?.ok === false && (
            <span className="text-destructive">
              Not delivered: {testResult.error ?? "unknown error"}.
            </span>
          )}
          {!isDirty && testMutation.isError && (
            <span className="text-destructive">
              Could not run the test: {testMutation.error.message}
            </span>
          )}
        </div>
      </div>

      <SectionSaveBar
        isDirty={isDirty}
        isPending={mutation.isPending}
        justSaved={mutation.isSuccess && !isDirty}
        errorMessage={generalErrorMessage(mutation.error, fieldErrors)}
        hasBlockingError={
          urlField.blocking ||
          headerNameField.blocking ||
          headerValueField.blocking ||
          linkField.blocking
        }
        onSave={handleSave}
      />
    </SettingsSection>
  );
}
