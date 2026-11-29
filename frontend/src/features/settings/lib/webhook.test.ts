import { describe, expect, it } from "vitest";

import {
  buildWebhookPatch,
  isWebhookDirty,
  validateHeaderName,
  validateHeaderValue,
  validateHttpUrl,
  webhookDraftFromConfig,
} from "@/features/settings/lib/webhook";

describe("webhook draft", () => {
  it("starts from the schema defaults when the backend predates the section", () => {
    const draft = webhookDraftFromConfig(undefined);
    expect(draft.enabled).toBe(false);
    expect(draft.scope).toBe("self_alerts");
    expect(draft.urlInput).toBe("");
  });

  it("is dirty once a secret is touched, even back to empty", () => {
    const baseline = webhookDraftFromConfig(undefined);
    expect(isWebhookDirty(baseline, baseline)).toBe(false);
    expect(isWebhookDirty({ ...baseline, urlTouched: true }, baseline)).toBe(
      true,
    );
  });

  it("omits untouched secrets and drops a header value with no name", () => {
    const draft = webhookDraftFromConfig({
      enabled: true,
      url: "•••",
      scope: "all",
      min_severity: "high",
      header_name: null,
      header_value: "•••",
      link_base_url: "http://fermi.local:8090/",
    });
    expect(buildWebhookPatch(draft)).toEqual({
      webhook: {
        enabled: true,
        scope: "all",
        min_severity: "high",
        header_name: null,
        header_value: null,
        link_base_url: "http://fermi.local:8090/",
      },
    });
  });
});

describe("validators", () => {
  it.each([
    ["", null],
    ["https://ntfy.sh/topic", null],
    ["http://192.168.1.20:8123/api/webhook/abc", null],
    ["ntfy.sh/topic", "Enter a full URL, starting with http:// or https://"],
    ["ftp://host/x", "Only http:// and https:// URLs are supported"],
  ])("validateHttpUrl(%j)", (value, expected) => {
    expect(validateHttpUrl(value)).toBe(expected);
  });

  it.each([
    ["", null],
    ["Authorization", null],
    ["X-Gotify-Key", null],
    ["Bad Header", "Use an HTTP header name: letters, digits and hyphens"],
    ["host", "FlightSite sets host itself"],
  ])("validateHeaderName(%j)", (value, expected) => {
    expect(validateHeaderName(value)).toBe(expected);
  });

  it.each([
    ["", null],
    ["Bearer abc.DEF-123", null],
    [
      "Bearer t\u00f6k\u00e9n",
      "Use printable ASCII only (no accents or control characters)",
    ],
    ["a\tb", "Use printable ASCII only (no accents or control characters)"],
  ])("validateHeaderValue(%j)", (value, expected) => {
    expect(validateHeaderValue(value)).toBe(expected);
  });
});
