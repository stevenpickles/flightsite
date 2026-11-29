/**
 * Typed client for `POST /api/internal/webhook/test` (roadmap slice 111,
 * docs/API.md §5). Posts the test document once to the *saved* webhook
 * configuration; the answer never carries the URL.
 */
import { useMutation, type UseMutationResult } from "@tanstack/react-query";

import { apiFetch } from "@/lib/api/client";

/** Mirrors the endpoint's response: `error` is FlightSite's own short
 * wording (`timeout`, `connection failed`, `HTTP 404`, `no webhook URL is
 * configured`), never the receiver's text. */
export interface WebhookTestResult {
  ok: boolean;
  status_code: number | null;
  error: string | null;
  elapsed_ms: number;
}

const WEBHOOK_TEST_PATH = "/api/internal/webhook/test";

export function sendWebhookTest(): Promise<WebhookTestResult> {
  return apiFetch<WebhookTestResult>(WEBHOOK_TEST_PATH, { method: "POST" });
}

export function useSendWebhookTestMutation(): UseMutationResult<
  WebhookTestResult,
  Error,
  void
> {
  return useMutation({ mutationFn: sendWebhookTest });
}
