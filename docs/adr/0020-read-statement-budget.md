# ADR-0020: Read-statement budget for list queries

**Status:** Accepted (2026-11-29; decision by Fable on issue
[#321](https://github.com/stevenpickles/flightsite/issues/321), implemented in slice 122;
amended 2026-11-30 with decision 9, read-pool checkout, implemented in slice 123, by
Fable's ruling on the v0.18.0 plan.)

## Context

[ADR-0001](0001-sqlite-sole-persistence-store.md) makes one SQLite file the only store, and
[ADR-0008](0008-asyncio-write-behind-persistence.md) puts every read on a small pool of
read-only connections beside the single writer. The read pool is five connections
(`READ_POOL_SIZE`, `db/engine.py`), and until now nothing bounded how long one of them
could be held.

Slice 110 (`docs/design/110-sightings-query-cost.md`) made most list sorts sub-second, but
it could not make the text sorts cheap. `tail`, `aircraft_type` and `operator` on
`/api/v1/sightings` look up every sighting in range in `aircraft` and
`aircraft_metadata_resolved`, and no index on `sightings` can serve a key that lives in
another table. At fermi's rate (~4M sightings in three years), slice 110 estimated a Since T0
`tail` sort at about 11.6 s on a Pi 5 and 23–35 s on a Pi 4. Those figures scale the
*desktop* measurement (design doc §3). Extrapolating slice 122's *fermi* measurement
instead gives about 6 s on the Pi 5 (design doc §5). Both are estimates; neither is a
Pi 4 measurement. A long window is worse, not
better: the lookups arrive in time order. Page 1 polls every 30 s, so one open tab could
keep a read connection busy most of every minute. Slice 110 shipped a client-side pause
(auto-refresh stops after a response slower than 2 s). That does not protect the server
from a second tab, a stale client, or a script.

Issue #321 left two server-side options open: a statement budget, or a per-airframe sort
key kept on `aircraft`.

### Options considered

| Option | Verdict |
|---|---|
| Per-airframe sort key on `aircraft` (denormalised `tail` / type / operator text) | Rejected for now. It is a write-path change: the persistence worker and the metadata import would both maintain it, and it reopens the index write cost #115 / rev 0013 settled. It also helps only `/sightings`'s text keys, not the next slow shape. |
| Event-loop timer + `sqlite3.Connection.interrupt()` | Rejected. An interrupt is an *event*, not a *state*: it aborts whatever statement is running at that instant. `/aircraft` runs a page query and then a count query; a timer that fires between them aborts nothing, and the count then runs unbounded. It would also need the raw `sqlite3` connection from another thread at a moment the event loop does not control. |
| A progress handler installed on every read connection at connect | Rejected. Every `read_session` call site (about a hundred in `backend/src`) shares the pool, including background readers (analytics rollups, maintenance, metadata, alerts). A global budget would abort work that has no client to tell. |
| Cap the slow sorts (e.g. ignore history older than N days) | Rejected: it changes what the API means, and silently. |
| **A per-session SQLite progress handler, armed only by the slow list endpoints** | **Chosen.** |

## Decision

1. **Mechanism.** `Database.read_session(budget_s=...)` arms SQLite's progress handler on
   the session's pooled connection, reached as
   `(await (await session.connection()).get_raw_connection()).driver_connection` (the
   `aiosqlite.Connection`), with `await set_progress_handler(handler, 100_000)`. The
   handler is a closure over a small deadline holder. It returns 1 once
   `time.monotonic()` has reached the deadline, and does no logging and no I/O. Every
   100,000 SQLite instructions is about a millisecond of work, so the deadline is kept to
   within milliseconds. Measured on a 1.64M-sighting `tail` sort, the overhead is within
   run-to-run noise.
2. **One deadline per request.** The deadline is fixed when the session starts and spans
   every statement it runs, so `/aircraft`'s count query gets no fresh allowance after its
   page query.
3. **Clearing.** The arming call itself sits inside the `try` whose `finally` clears it.
   If the request is cancelled while `set_progress_handler(handler, …)` is in flight,
   aiosqlite's thread may still install the handler, and the `finally` must still
   neutralise it. On exit the holder is neutralised synchronously first
   (`deadline = None`), then the handler is removed best-effort
   (`set_progress_handler(None, 0)`). If arming or removal is cancelled or fails, the
   pooled connection keeps an inert handler that never interrupts, and the next budgeted
   session on that connection overwrites it. An interrupted read leaves the connection
   usable: SQLite resets the statement and the connection goes back to the pool.
4. **Detection by error code.** The session catches `sqlalchemy.exc.OperationalError`
   whose `orig` (the raw `sqlite3.OperationalError` under the aiosqlite adapter) has
   `sqlite_errorcode == sqlite3.SQLITE_INTERRUPT`, and only if the deadline has passed.
   It raises the domain `QueryBudgetExceeded` (budget and elapsed time, never the
   statement), chained `from None` so the SQL text cannot reach a log through the
   traceback. Any other `OperationalError` propagates unchanged.
5. **Scope: four endpoints.** `GET /api/v1/sightings`, `GET /api/v1/aircraft`,
   `GET /api/v1/analytics/aircraft` and `GET /api/v1/analytics/types` (the two "seen"
   lists). Nothing else is budgeted. That includes the detail endpoints,
   `/aircraft/{icao}/sightings` (one airframe's index range), `/activity`,
   `/alerts/matches`, the analytics cards, receiver statistics, `/overhead`,
   `/api/internal`, the WebSocket, every background reader and the writer engine.
6. **The answer.** `503` with the §2.5 envelope,
   `{"error": {"code": "query_budget_exceeded", "message": <fixed text>, "detail": null}}`,
   via `JSONResponse` and declared in each route's OpenAPI `responses`. There is no
   `Retry-After`: the same request over the same history fails the same way, so it is
   not a "try again later". The route logs one `warning` with the endpoint, the sort key
   and the elapsed time (no SQL, no parameters) and increments the
   `query_budget_aborts` counter, which `/api/v1/health` and `/api/v1/diagnostics`
   publish.
7. **Configuration.** `history.query_budget_s`: a float, default 10, range 1–120, read on
   every request (a `PUT /api/internal/config` applies at once), with no Settings-page
   control.
8. **Clients.** The four frontend hooks never retry a `query_budget_exceeded`, and keep
   their retry policy for anything else. The Sightings and Aircraft pages treat it as a
   slow response whatever its elapsed time: auto-refresh pauses until the request
   changes or a manual refresh answers in time. They show an inline message chosen from
   `error.code`, never from the message text.
9. **Read-pool checkout** (*amended 2026-11-30, slice 123*). The budget bounds how long
   a request *holds* a read connection; this bounds how long one *waits* for it.
   - **API requests only.** An ASGI middleware opens `bounded_read_checkout(5 s)` around
     every HTTP request under `/api/v1/`. It is a context variable, so every
     `read_session` the request opens, at any depth, sees it without a parameter at
     about a hundred call sites. Such a session checks its connection out at once under
     `asyncio.timeout`, and past the bound raises the domain `ReadPoolExhausted`
     (bound and wait only, chained `from None`). A cancelled wait on the pool's
     `asyncio.Queue` gives its place up without losing a connection. The bound is per
   read session, not per request: each read a request makes waits at most 5 s.
   A broad `except` on an `/api/v1` read path must let `ReadPoolExhausted` through
   (as `LiveApiContext._t0` does), or the request waits a second bound or answers
   `200` uncounted. `/api/v1/diagnostics` is the one deliberate catcher: it answers
   `200` with `database.busy: true`, counts and logs the exhaustion itself, and skips
   its remaining reads (slice 141,
   [#377](https://github.com/stevenpickles/flightsite/issues/377)).
   `Database.current_revision()` goes through `read_session`, so it honours the bound
   too.
   - **Background readers keep the long wait.** About a hundred background readers
     share the pool (rollups, maintenance, metadata, alerts), and a bound shorter than
     `query_budget_s` would fail them when waiting would succeed, with no client to tell.
     So there is no engine-wide short `pool_timeout`: everything outside an `/api/v1`
     HTTP request, the WebSocket and `/api/internal` included, keeps SQLAlchemy's 30 s.
   - **Why 5 s.** A read normally checks out in well under a millisecond, so any wait
     means saturation. The longest hold is a budgeted list query (default 10 s); half
     that keeps a waiting read from outliving a running one by much (worst case for a
     budgeted list about 5 s of waiting plus the budget), rides out a burst, and answers well before
     SQLAlchemy's 30 s. It is a constant, not a setting: it follows the budget and the
     pool size, and nothing measured says it should differ.
   - **The answer.** The app's first exception handler maps `ReadPoolExhausted` to
     `503` with the §2.5 envelope, code `read_pool_exhausted`, a fixed message and
     `Retry-After: 5`. It is distinct from `query_budget_exceeded`: exhaustion is
     transient, so clients keep their default retry and the pages need no special UI.
     The handler increments `read_pool_exhaustions` (published by `/api/v1/health` and
     `/api/v1/diagnostics`) and logs one `warning` with the method, the path (never the
     query string) and the wait. Every `/api/v1` operation declares the `503` in
     OpenAPI.

## Consequences

- No single list request can hold a read connection for more than about the budget.
  Five concurrent worst-case requests still fill the pool (`READ_POOL_SIZE`,
  `max_overflow=0`) for that long. Since slice 123 (decision 9) each read of an
  `/api/v1` request that arrives then waits at most 5 s, and the request is answered
  `503 read_pool_exhausted`, a counted, transient error, rather than hanging for 30 s
  and surfacing as an unmapped `500`. Background readers still wait the pool's 30 s and are never failed by the API's
  bound. The pool size is unchanged; changing it needs a measurement.
- On fermi today (Pi 5, ~379k sightings) the slowest budgeted request measures 2.6 s,
  well inside the default. The budget is the bound for larger histories and slower
  hardware. No Pi 4 was measured; the budget bounds the worst case on any hardware.
- At fermi's rate, the year-window text sorts on `/sightings` (`tail`, `aircraft_type`,
  `operator`) reach the 10 s default at about a year of history: extrapolated from
  fermi's measurement, ~9 s at 1.3M sightings in the window. From then on those
  requests may answer 503 on fermi itself, and the page will say to narrow the window
  or sort by time.
- A Since T0 text sort on a large enough history on a Pi 4 will now answer 503 where it
  used to answer slowly. That is the intended trade: the page says to narrow the window
  or change the sort, and the pool stays free for everyone else.
- The per-airframe sort key stays available as a later optimisation if owners hit the
  budget in practice. It would make the text sorts fast, not merely bounded.
- Any new list endpoint that can sort all history should opt in with
  `read_session(budget_s=...)` and the same 503 mapping.
