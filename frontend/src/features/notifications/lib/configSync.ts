/**
 * Mirrors the server's notification settings into
 * {@link useNotificationStore}, so the dispatcher can read the user's choices
 * on a WebSocket frame without a React subscription.
 *
 * Called from `RootLayout` on every config load — the same seam, for the same
 * reason, as `features/setup/lib/mapConfigSync.ts`'s
 * `applyServerConfigToMapStore`: the config document is fetched once and
 * cached by TanStack Query, and the stores that need a slice of it are fed
 * from that one load rather than each opening a query of their own.
 *
 * This is a mirror, never a source. `config.notifications` (SPEC §46/§48) is
 * written by the setup wizard and the Settings page and stored in
 * `config.yaml`; nothing here writes back.
 */

import {
  DEFAULT_SIGHTING_CLOSE_S,
  useNotificationStore,
} from "@/features/notifications/store/useNotificationStore";
import type { FlightSiteConfig } from "@/lib/api/config";

export function applyServerConfigToNotificationStore(
  config: FlightSiteConfig,
): void {
  const store = useNotificationStore.getState();
  store.setPreferences(config.notifications);
  // Roadmap slice 088. Absent from an older backend, which has no such
  // toggle — and no self-alerts — so off is the only honest reading.
  store.setFeederSelfAlerts(
    config.self_alerts?.feeder_offline_enabled ?? false,
  );
  // Roadmap slice 133: how long a notification held for a position survives
  // its aircraft's absence — until the sighting would have closed.
  store.setSightingCloseS(config.sighting?.close_s ?? DEFAULT_SIGHTING_CLOSE_S);
}
