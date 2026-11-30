import { vi } from "vitest";

import type {
  ConfigResponse,
  EnrichmentConfig,
  FeedersConfig,
  FlightSiteConfig,
} from "@/lib/api/config";
import type { ConnectionTestResult } from "@/lib/api/decoder";
import type { MetadataStatusResponse } from "@/lib/api/metadata";

/** The schema-default enrichment block. A helper of its own because tests
 * that care about one enrichment field still have to supply the whole
 * section when overriding it. */
export function defaultEnrichmentConfig(
  overrides: Partial<EnrichmentConfig> = {},
): EnrichmentConfig {
  return {
    aerodatabox_enabled: false,
    aerodatabox_api_key: null,
    daily_lookup_budget: 0,
    route_ttl_days: 7,
    ...overrides,
  };
}

/** The schema-default feeders block: no entries, no local pages, no stats
 * URLs configured — a fresh install has nothing to poll yet (slice 077). */
export function defaultFeedersConfig(
  overrides: Partial<FeedersConfig> = {},
): FeedersConfig {
  return {
    poll_interval_s: 15,
    docker_socket: null,
    entries: [],
    local_pages: [],
    stats_urls: {},
    ...overrides,
  };
}

/** A schema-default `FlightSiteConfig`, mirroring
 * `flightsite.config.models.Settings()` — used as the base every test
 * starts from and overrides piecemeal. */
export function defaultFlightSiteConfig(
  overrides: Partial<FlightSiteConfig> = {},
): FlightSiteConfig {
  return {
    log_level: "INFO",
    log_file_enabled: true,
    units: "aviation",
    timezone: "UTC",
    display_radius_nm: 250,
    alert_radius_nm: null,
    receiver: {
      host: "127.0.0.1",
      port: 8080,
      path: "/data/aircraft.json",
      poll_interval_s: 1,
    },
    location: {
      latitude: null,
      longitude: null,
      site_name: null,
      antenna_height_ft: null,
    },
    sighting: { stale_s: 15, remove_s: 60, close_s: 600 },
    retention: { high_res_metric_days: 14 },
    map: {
      basemap: "dark-aviation",
      range_rings_enabled: true,
      range_ring_radii_nm: [50, 100, 150, 200],
    },
    enrichment: defaultEnrichmentConfig(),
    metadata: { opensky_enabled: false, auto_update_days: 30 },
    notifications: {
      enabled: true,
      info: false,
      interesting: true,
      high: true,
      critical: true,
    },
    alerts: { enabled_templates: [] },
    feeders: defaultFeedersConfig(),
    self_alerts: {
      message_rate_enabled: true,
      message_rate_share_pct: 40,
      message_rate_minutes: 15,
      decoder_down_enabled: true,
      decoder_down_minutes: 5,
      feeder_offline_enabled: true,
    },
    ...overrides,
  };
}

export function successConnectionTestResult(
  overrides: Partial<ConnectionTestResult> = {},
): ConnectionTestResult {
  return {
    ok: true,
    url: "http://127.0.0.1:8080/data/aircraft.json",
    elapsed_ms: 12.5,
    error: null,
    detail: null,
    aircraft_count: 37,
    positioned_count: 24,
    flavor: "readsb",
    decoder_time: "2026-08-31T00:00:00Z",
    ...overrides,
  };
}

export function failureConnectionTestResult(
  overrides: Partial<ConnectionTestResult> = {},
): ConnectionTestResult {
  return {
    ok: false,
    url: "http://127.0.0.1:8080/data/aircraft.json",
    elapsed_ms: 8000,
    error: "unreachable",
    detail: "Connection refused",
    aircraft_count: null,
    positioned_count: null,
    flavor: null,
    decoder_time: null,
    ...overrides,
  };
}

export interface MockConfigApiOptions {
  firstRun?: boolean;
  config?: Partial<FlightSiteConfig>;
  secretsSet?: Record<string, boolean>;
  /** Result returned by `POST /api/internal/decoder/test`, or a function
   * of the request body for tests that need to vary the outcome. */
  decoderTestResult?:
    ConnectionTestResult | ((body: unknown) => ConnectionTestResult);
  /** Result returned by `GET /api/internal/metadata/status`. Defaults to no
   * registered sources — page-level tests that do not care about the
   * Aircraft Metadata section's content just need this endpoint answered,
   * not populated; `MetadataSection.test.tsx` covers its actual states with
   * its own dedicated mock (`@/test/metadataApiMock`). */
  metadataStatus?: MetadataStatusResponse;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** Shallow-merges a `PUT /api/internal/config` patch into the in-memory
 * config, mirroring `ConfigStore.apply_update`'s "partial or full document"
 * semantics closely enough for these tests: each top-level section in the
 * patch replaces (via a one-level merge) the corresponding section of the
 * current config; sections the patch omits are left untouched. */
function applyPatch(
  base: ConfigResponse,
  patch: Record<string, unknown>,
): ConfigResponse {
  const config: Record<string, unknown> = { ...base.config };
  for (const [key, value] of Object.entries(patch)) {
    const existing = config[key];
    if (isPlainObject(existing) && isPlainObject(value)) {
      config[key] = { ...existing, ...value };
    } else {
      config[key] = value;
    }
  }

  // `feeders.stats_urls` is a dict secret: an untouched entry name must
  // survive a save the same way an untouched `aerodatabox_api_key` does —
  // the one-level merge above replaces `stats_urls` wholesale (it is itself
  // a plain object), which would otherwise drop every name the patch didn't
  // mention. Merged per-key here instead, mirroring the real config store's
  // secret-merge semantics closely enough for these tests.
  const existingFeeders = base.config.feeders;
  const feedersValue = patch.feeders;
  if (
    isPlainObject(existingFeeders) &&
    isPlainObject(feedersValue) &&
    isPlainObject(feedersValue.stats_urls)
  ) {
    const existingStatsUrls = isPlainObject(existingFeeders.stats_urls)
      ? existingFeeders.stats_urls
      : {};
    config.feeders = {
      ...(config.feeders as Record<string, unknown>),
      stats_urls: { ...existingStatsUrls, ...feedersValue.stats_urls },
    };
  }

  const secretsSet = { ...base.secrets_set };
  const enrichmentPatch = patch.enrichment;
  if (
    isPlainObject(enrichmentPatch) &&
    "aerodatabox_api_key" in enrichmentPatch
  ) {
    secretsSet["enrichment.aerodatabox_api_key"] =
      enrichmentPatch.aerodatabox_api_key !== null;
  }

  // `feeders.stats_urls` is a dict secret keyed by entry name (see
  // `FeedersConfig.stats_urls`'s doc comment) — each key the patch touches
  // gets its own `secrets_set["feeders.stats_urls.<name>"]` boolean, the
  // same way `aerodatabox_api_key` gets one un-namespaced key above.
  const feedersPatch = patch.feeders;
  if (isPlainObject(feedersPatch) && isPlainObject(feedersPatch.stats_urls)) {
    for (const [name, value] of Object.entries(feedersPatch.stats_urls)) {
      secretsSet[`feeders.stats_urls.${name}`] = value !== null;
    }
  }

  return {
    first_run: false,
    config: config as unknown as FlightSiteConfig,
    secrets_set: secretsSet,
  };
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Installs a `global.fetch` stub that serves `GET`/`PUT
 * /api/internal/config` and `POST /api/internal/decoder/test` from an
 * in-memory document, so component/integration tests can exercise the real
 * `lib/api/*` client + TanStack Query hooks without a running backend.
 * Any other URL throws, surfacing an un-mocked request as a test failure
 * instead of a silent network error. */
export function installConfigApiMock(options: MockConfigApiOptions = {}) {
  let current: ConfigResponse = {
    first_run: options.firstRun ?? false,
    config: defaultFlightSiteConfig(options.config),
    secrets_set: {
      "enrichment.aerodatabox_api_key": false,
      ...options.secretsSet,
    },
  };

  const fetchMock = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();

      if (url === "/api/internal/config" && method === "GET") {
        return jsonResponse(current);
      }
      if (url === "/api/internal/config" && method === "PUT") {
        const patch = init?.body
          ? (JSON.parse(String(init.body)) as Record<string, unknown>)
          : {};
        current = applyPatch(current, patch);
        return jsonResponse(current);
      }
      if (url === "/api/internal/decoder/test" && method === "POST") {
        const body: unknown = init?.body
          ? JSON.parse(String(init.body))
          : undefined;
        const result =
          typeof options.decoderTestResult === "function"
            ? options.decoderTestResult(body)
            : (options.decoderTestResult ?? successConnectionTestResult());
        return jsonResponse(result);
      }
      if (url === "/api/internal/metadata/status" && method === "GET") {
        return jsonResponse(options.metadataStatus ?? { sources: [] });
      }

      throw new Error(`Unhandled fetch in test: ${method} ${url}`);
    },
  );

  vi.stubGlobal("fetch", fetchMock);

  return {
    fetchMock,
    getCurrentConfig: () => current,
  };
}
