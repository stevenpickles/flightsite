/**
 * The Webhook section's draft and patch (roadmap slice 111).
 *
 * Kept beside, not inside, `draft.ts`: the section owns two secrets with the
 * same "never shown, only replaced or cleared" contract the AeroDataBox key
 * has, and keeping its state here keeps the shared draft module unchanged.
 *
 * A secret input is always empty on load. Leaving it untouched omits the
 * field from the patch (the stored value is kept); typing replaces it; the
 * explicit "Clear" action sends `null`.
 */
import type { ConfigPatch, WebhookConfig } from "@/lib/api/config";

export type WebhookScope = WebhookConfig["scope"];
export type WebhookSeverity = WebhookConfig["min_severity"];

export interface WebhookDraft {
  enabled: boolean;
  scope: WebhookScope;
  minSeverity: WebhookSeverity;
  urlInput: string;
  urlTouched: boolean;
  headerName: string;
  headerValueInput: string;
  headerValueTouched: boolean;
  linkBaseUrl: string;
}

export const DEFAULT_WEBHOOK: WebhookConfig = {
  enabled: false,
  url: null,
  scope: "self_alerts",
  min_severity: "interesting",
  header_name: null,
  header_value: null,
  link_base_url: null,
};

export function webhookDraftFromConfig(
  config: WebhookConfig | undefined,
): WebhookDraft {
  const hook = config ?? DEFAULT_WEBHOOK;
  return {
    enabled: hook.enabled,
    scope: hook.scope,
    minSeverity: hook.min_severity,
    urlInput: "",
    urlTouched: false,
    headerName: hook.header_name ?? "",
    headerValueInput: "",
    headerValueTouched: false,
    linkBaseUrl: hook.link_base_url ?? "",
  };
}

export function isWebhookDirty(
  draft: WebhookDraft,
  baseline: WebhookDraft,
): boolean {
  return (
    draft.enabled !== baseline.enabled ||
    draft.scope !== baseline.scope ||
    draft.minSeverity !== baseline.minSeverity ||
    draft.headerName.trim() !== baseline.headerName.trim() ||
    draft.linkBaseUrl.trim() !== baseline.linkBaseUrl.trim() ||
    draft.urlTouched ||
    draft.headerValueTouched
  );
}

/** `null` when `value` is empty or an `http(s)://` URL with a host. */
export function validateHttpUrl(value: string): string | null {
  const trimmed = value.trim();
  if (trimmed.length === 0) {
    return null;
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return "Enter a full URL, starting with http:// or https://";
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return "Only http:// and https:// URLs are supported";
  }
  if (parsed.hostname.length === 0) {
    return "The URL must name a host";
  }
  return null;
}

const HEADER_NAME_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$/;
const RESERVED_HEADERS = new Set([
  "host",
  "content-type",
  "content-length",
  "transfer-encoding",
  "connection",
  "te",
  "upgrade",
]);

/** Mirrors `WebhookSettings._header_name_shape`. */
export function validateHeaderName(value: string): string | null {
  const trimmed = value.trim();
  if (trimmed.length === 0) {
    return null;
  }
  if (!HEADER_NAME_RE.test(trimmed)) {
    return "Use an HTTP header name: letters, digits and hyphens";
  }
  if (RESERVED_HEADERS.has(trimmed.toLowerCase())) {
    return `FlightSite sets ${trimmed} itself`;
  }
  return null;
}

/** Mirrors `WebhookSettings._header_value_shape`: an HTTP header value
 * must be printable ASCII — an accented letter cannot be encoded and would
 * make every delivery fail. */
export function validateHeaderValue(value: string): string | null {
  const trimmed = value.trim();
  for (const char of trimmed) {
    const code = char.codePointAt(0) ?? 0;
    if (code < 0x20 || code > 0x7e) {
      return "Use printable ASCII only (no accents or control characters)";
    }
  }
  return null;
}

export function buildWebhookPatch(draft: WebhookDraft): ConfigPatch {
  const headerName = draft.headerName.trim();
  const webhook: Partial<WebhookConfig> = {
    enabled: draft.enabled,
    scope: draft.scope,
    min_severity: draft.minSeverity,
    header_name: headerName.length > 0 ? headerName : null,
    link_base_url:
      draft.linkBaseUrl.trim().length > 0 ? draft.linkBaseUrl.trim() : null,
  };
  if (draft.urlTouched) {
    const url = draft.urlInput.trim();
    webhook.url = url.length > 0 ? url : null;
  }
  if (headerName.length === 0) {
    // A value with no name is never sent; do not keep one stored.
    webhook.header_value = null;
  } else if (draft.headerValueTouched) {
    const value = draft.headerValueInput.trim();
    webhook.header_value = value.length > 0 ? value : null;
  }
  return { webhook };
}
