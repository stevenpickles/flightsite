# ADR-0019: One optional out-of-browser channel — a generic alert webhook

**Status:** Accepted (2026-11-28; owner decision given to Fable that day and recorded in
the SPEC §48 and §79 amendments of the same date, implemented in slice 111, issue
[#293](https://github.com/stevenpickles/flightsite/issues/293).)

## Context

SPEC §48 made the browser the only notification channel in v1, and §79 lists Slack,
Home Assistant, email and native mobile push as non-goals. That held up until the
2026-11-27/28 outage on fermi: the SDR dongle re-enumerated, the decoder produced nothing
for 18 h 41 m, and FlightSite *did* notice — `receiver_offline` in the feed, then the
slice-088 `decoder_down` self-alert five minutes in — but a browser notification needs a
FlightSite tab open, and none was. The self-alert existed precisely for "is FlightSite
still hearing anything while I am not looking?" (issue #231) and could not answer it
where it mattered. The host watchdog of [ADR-0018](0018-host-sdr-watchdog.md) shortens
that class of outage; it does not tell the owner about the ones it cannot fix.

The owner was offered three answers in issue #293 — keep §48 as is, rely on the
watchdog, or admit a minimal channel — and chose the third: **a generic webhook**, off by
default, configurable for self-alerts only or for all alerts.

### Options considered

| Option | Verdict |
|---|---|
| Keep browser-only, rely on the ADR-0018 watchdog | Rejected by the owner: the watchdog fixes one failure mode; the alert is about all of them |
| Email (SMTP) | Rejected: credentials, TLS modes, deliverability and provider quirks are a subsystem, and §79 still names it a non-goal |
| Native / Web Push | Rejected: needs a push service, VAPID keys and a secure context the trusted-LAN deployment (§1 of SECURITY.md) usually lacks |
| Vendor integrations (ntfy, Gotify, Home Assistant, Discord, Slack apps) | Rejected: one adapter per vendor is the plugin surface §79 rules out |
| **A generic JSON webhook** | **Chosen** — one POST to an owner-supplied URL covers ntfy, Gotify, Home Assistant webhook triggers and Discord-style receivers with no per-vendor code |

## Decision

1. **One channel, off by default.** A `webhook` configuration section
   (`enabled: false` by default; `url`, `scope`, `min_severity`, `header_name`,
   `header_value`, `link_base_url`). `scope: self_alerts` (the default) sends the
   receiver self-alerts — `decoder_down`, `message_rate`, `feeder_offline` — and their
   resolutions; `scope: all` adds aircraft alert matches and emergencies at or above
   `min_severity`. Hot-applied: read on every delivery.
2. **It rides the activity seam.** The service is a second listener on the activity
   service's post-commit publish seam, beside the WebSocket broadcaster. That seam hands
   over only events a pass actually created, so each event reaches the webhook once,
   and the webhook needs no table of its own: **no migration**. The delivery guarantee
   built on that:
   - *Self-alerts* are held in one slot per condition and retried until delivered while
     the process runs; "what the receiver was told" is recorded only on success.
   - *Across a restart* — the state is in memory — `stop()` makes one bounded last
     attempt (≈2.5 s, one try per condition) at what is pending, and 90 s after
     `start()` every self-alert the monitor still reports active is re-announced. A
     condition that clears within the grace sends only its restore, and its interval is
     not stamped, so a quick recovery is not held back. A receiver can therefore see a
     raise twice across a restart; a restore pending at a shutdown whose last attempt
     failed is lost.
   - *Crash loops.* A process restarting more often than every 90 s never
     re-announces, and its raises and restores flow only as events are created — so a
     crash loop is bounded to the events themselves, at most one message per condition
     per 5 min within each process. A process living just past 90 s each time
     re-announces once per restart: about one message per condition per ~90 s at worst,
     which is the price of not losing a raise to a restart.
   - *Restores without a raise* are sent deliberately: after a restart the receiver may
     still hold the "down" a previous process delivered, and only the restore clears it.
   - *A new receiver* (webhook switched on, or a different URL saved) starts with no
     "told" state and is sent the self-alerts active now ("Currently active"), after the
     same grace. Each such save re-announces regardless of the 5-minute interval — the
     interval belongs to the old receiver — so the only bound is how often the owner
     saves. A success from a POST still in flight to the old URL is not recorded for the
     new one (a receiver generation), at the cost of at most one duplicate.
   - *Aircraft alerts* are best-effort: one round of attempts, then dropped.
3. **It can never block anything.** The listener only builds the message: a self-alert
   goes into its condition's slot (never shed), an aircraft alert is `put_nowait` on a
   bounded queue (64) that drops and counts. One task delivers serially, one message at
   a time: three attempts with 2 s / 10 s backoff for timeouts, connection failures,
   `429` and `5xx`, other `4xx` final; each attempt has 5 s httpx timeouts under a hard
   10 s cap, so a receiver that never answers costs about 42 s per round. The configuration is re-read before every
   attempt, so a retry follows a new URL and stops when the webhook is disabled.
   Ingestion, the alert engine and the activity pass never await it.
4. **A flapping condition cannot spam.** At most one message per condition (per feeder)
   every five minutes; a held message is replaced by a newer one and sent when the
   interval passes only if it differs from what the receiver was last *successfully*
   told, so the final state always arrives. Aircraft alerts are capped at 30 per rolling
   hour; `critical` ones are exempt, so a burst of rule matches cannot silence an
   emergency. Caveats: the interval also delays a retry, so a receiver that was down
   hears about a recovery up to five minutes after it comes back; and the cap is per
   process, reset by a restart.
5. **Resolutions are sent.** A self-alert's restore is a message (`resolved: true`) —
   the owner told the decoder is down needs to be told it is back.
6. **The URL is a secret.** `url` and `header_value` are `SecretStr`: written only to
   `secrets.yaml`, masked in the config API (`secrets_set` reports presence), redacted
   from diagnostics, and never echoed by a validation error — the settings models set
   `hide_input_in_errors`, which also covers a mistyped URL in `secrets.yaml` at
   startup. Errors are described in FlightSite's own words or an exception's *type
   name*, never its text (which embeds the URL). A URL the HTTP client would refuse
   and a header value that is not printable ASCII are rejected when saved. A decoder's
   own error text is left out of messages (it can name the decoder's URL). Diagnostics
   reports `configured: true|false`, counts and the last error.
7. **Egress posture.** The receiver is normally another appliance on the owner's LAN,
   so private and loopback addresses are allowed — this is not SSRF hardening against a
   hostile user (there is none on a trusted LAN, ADR-0010) but scoping what the one
   owner-configured request can do: `http`/`https` only, redirects never followed (a
   `3xx` is a failure), proxy environment variables ignored, response body never read.
8. **A documented, generic document.** `docs/API.md` §7 fixes the JSON shape
   (`schema: 1`), chosen so the common receivers need no adapter: `title` / `message`
   / `priority` are Gotify's, `content` is Discord's (with `allowed_mentions:
   {"parse": []}` so an `@everyone` in a callsign or operator name never pings), and the
   rest is data a Home Assistant automation can template on. It follows the `/api/v1` compatibility rule.
9. **Send test.** `POST /api/internal/webhook/test` posts a `type: "test"` document once
   to the saved configuration, on a client of its own, one at a time and at most one per
   two seconds, and answers in the same safe words.

## Consequences

- An outage like 2026-11-27's reaches the owner's phone within the
  `decoder_down_minutes` threshold, whether or not a browser is open — and a second
  message says when it ended.
- FlightSite gains one optional outbound connection, listed in SECURITY.md §10. With
  the webhook disabled, nothing new leaves the network and the service is one idle task.
- §79 keeps email, native push, Slack/Home Assistant *integrations* and plugins as
  non-goals; a request for any of them is answered by this channel or by a receiver the
  owner runs behind it, not by vendor code here.
- Self-alert delivery is retried while the process runs; aircraft alerts are
  best-effort. Neither is durable across a crash: the activity feed and the browser
  remain the record.
- ntfy given a plain topic URL shows the raw JSON; formatting it is the receiver's job
  (ntfy templating, or Home Assistant). Payload templating in FlightSite is out of scope.
- A follow-up may surface the diagnostics block on the Health page; it is visible in
  `/api/v1/diagnostics` from the start.
