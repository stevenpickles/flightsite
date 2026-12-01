"""Networks fed by ultrafeeder connectors — the ``ultrafeeder`` kind.

ADS-B Exchange and AeroDataBox are not containers of their own on the owner's
receiver: each is a *connector* inside ultrafeeder, which runs one
mlat-client and one Beast output per network. So one feeder of this kind is
two signals, read two ways.

MLAT — over HTTP, always
------------------------

Each mlat-client writes a statistics document ultrafeeder serves at
``/mlat-client-stats/<host>:<mlat_port>.json``, refreshed about every 15 s.

================================== ==========================================
Field                              Used as
================================== ==========================================
``now``                            staleness (epoch seconds)
``peer_count``                     ``mlat.peers``
``good_sync_percentage_last_hour`` ``mlat.good_sync_pct``
``bad_sync_timeout``               ``mlat.bad_sync_timeout_s``
``outlier_percent``                ``detail.outlier_pct``
``last_bad_sync``                  ``mlat.last_bad_sync_at`` (``-1`` = never)
================================== ==========================================

``peer_count == 0`` does **not** mean down. A connected client with no peers
to synchronise against is still sending its data; AeroDataBox's server flaps
between 0 and 1 peers routinely. Zero peers becomes ``degraded`` only after
:data:`ZERO_PEER_TOLERANCE` consecutive polls, and never ``down``.

ADS-B out — from ultrafeeder's logs, when the Docker socket is set
-------------------------------------------------------------------

readsb logs a Beast output (``BeastReduce TCP output: …``) only when
something happens to it, and the probe sorts every line naming this host and
port as whole tokens (:func:`beast_line_matcher`, issue #406: port ``3000``
is not ``30004``, host ``example.com`` is not ``feed.example.com``) — or, for
a name-resolution failure, which names no port, this host — into one of four
kinds (:func:`classify_beast_line`; the wording is readsb's
``net_io.c``, wiedehopf/readsb commit
``bc57f2ddd83016e5628f63012eea1a51155623a5``):

``established``
    ``Connection established: <host> … port <n>``: the connection opened.
``closed``
    a real close or failure: ``Remote server disconnected``, ``Send Error``,
    ``Couldn't send any data … disconnecting``, ``send() weirdness``,
    ``No data or heartbeat received … reconnecting``, ``Socket Error``, the
    connect attempts ``Connection to <host> … port <n> failed …`` /
    ``… timed out.``, ``<host> port <n>: Ignoring this DNS reply: <addr>``
    (net_io.c:662-672: a ``0.0.0.0`` or ``::`` answer, e.g. a Pi-hole
    sinkhole, abandons the attempt; the next one tries the next address if
    there is one, otherwise readsb resolves again), and ``Name resolution for
    <host> failed: <reason>`` (``serviceConnect``, net_io.c:626-633). That
    last one names no port, so it is matched for every configured feed on
    that host (issue #376). ``serviceConnect`` runs only for a connector that
    is not connected (net_io.c:740, :755), and a failed resolve returns before
    any socket exists, so the line can never describe a feed whose newest
    state line is ``established``: it belongs to a sibling on the same host.
    It therefore never replaces an established state, whether held from an
    earlier read or set earlier in the same one; it closes a feed whose
    state is already closed.

    A feed whose state is unknown (its own ``Connection established`` line
    is older than the log tail, or it has logged no state line at all) is
    closed by the line only when no *sibling* could have written it (issue
    #414). A sibling is another configured ``ultrafeeder`` entry in the same
    container (``container`` or ``ultrafeeder``), on the same host compared
    case-insensitively (the matcher stays case-sensitive, so the sibling test
    can only err toward unknown), reading a different Beast port. With a sibling the
    line is skipped and the feed stays unknown, judged on MLAT; with none,
    the line closes it as before. Each DNS line is judged in log order
    against the state so far: this read's newest accepted state line, else
    the held one. The probe asks the service once per read whether it has a
    sibling (:attr:`~flightsite.feeders.protocol.ProbeContext.shares_beast_host`),
    so adding or removing one takes effect on the next read and never
    rewrites a held state. The consequence: with siblings, a host whose name
    never resolves reads unknown for ADS-B out, not down, and the feed is
    judged on MLAT alone.

    Known limitation: a readsb connector FlightSite is not configured to
    watch can share the host and write the line. A probe cannot know about
    it, so a feed with no configured sibling is still closed by that
    connector's DNS failure while its own state is unknown. This is
    documented, not fixable from the logs, which name no port.
``lossy``
    ``<host> port <n>: Bad connection, dropping data (connection lost N% of
    data) (suppress msg for 300 s)``. A warning on a connection that stays
    open: readsb discards half the output for a while, because it could not
    write everything (two seconds) or because the remote asked it to reduce
    with a ``W S`` command. ``N`` is ``100 - bytesSent / bytesFromWriter *
    100`` (``dropHalfUntil``, net_io.c:1545-1548), cumulative since the
    connection opened (both counters are zeroed when the client is created)
    and printed ``%4.1f``. ``dropHalfUntil`` prints the line only when the
    client's anti-spam time has passed (``now > dropHalfAntiSpam``, which it
    then sets 300 s ahead; 10 s under ``--debug net``, 2 s under ``--debug
    flush``) and, without those debug flags, never in the connection's first
    10 s (net_io.c:1532-1543).
    So readsb writes one line about every 300 s while the trouble lasts, and
    one line for a single short episode.
``benign``
    readsb's known notes that say nothing about the state. They are ignored
    without a warning (issue #376): ``Attempting connection to …``
    (net_io.c:684, ``--debug net`` only), and
    ``Unable to set TCP_NODELAY`` / ``Unable to set keepalive`` on a fresh
    socket (``setSockopts``, net_io.c:277-284).

Only ``established`` and ``closed`` lines are state: "connected" means "the
newest of them says established", and ``since`` is that line's time. A
``lossy`` line never moves the state; it overlays it. A matched line of none
of these kinds moves nothing and is logged as a warning, once. The first read
goes a long way back (:data:`FIRST_READ_TAIL` lines, filtered as they stream)
to find the newest state line; with none in the tail, ``connected`` is
unknown. Later reads only ask for what is new since the previous one. With no
socket, ``adsb_out`` is ``null`` and the feeder is judged on MLAT alone. The
``/run/adsbexchange-stats`` documents are never read: they carry the
feeder's UUID.

When a lossy line degrades (issue #375)
---------------------------------------

``N`` is a lifetime share of the connection, not a current rate. A current
rate cannot be derived from these lines: the bytes offered between two of
them are not in the log, and at ``%4.1f`` a two-second half-drop (about one
second of output lost) on a connection more than about half an hour old does
not move ``N`` at all. So the
probe publishes no "current %". It keeps the lossy lines of the *current*
connection and, while that connection is up, reads ``degraded`` when either

- at least :data:`LOSSY_RECENT_LINES` of them are at most
  :data:`LOSSY_RECENT_MS` old: readsb wrote a second warning at least 300 s
  after the first, so the trouble persisted or came back; or
- the newest is at most :data:`LOSSY_RECENT_MS` old and its ``N`` is higher
  than the previous lossy line's on the same connection, however old that one
  is: the share lost grew
  between them, so the output lost more than its lifetime average in that
  interval.

Otherwise it stays ``up``. A single warning, whatever its ``N``, is one
episode readsb has already recovered from. ``detail.adsb_out_loss_pct``
carries the newest ``N`` (lifetime) and ``detail.adsb_out_lossy_lines_recent``
the number of this connection's lossy lines in the window. The message names
the reason: "ADS-B output dropping data (2 warnings in the last 15 min; 4.2%
lost since it connected)" or "ADS-B output dropping data (the share lost
since it connected rose from 1.0% to 4.2%)". A close, or a newer
``established`` line, forgets the previous connection's lines.

A silent log is not evidence (slice 101, issue #276)
-----------------------------------------------------

A transition line says what the output did *then*. It stays the truth only
while the container goes on logging: readsb reconnects within seconds of a
drop, and if its reconnection is not logged — ultrafeeder's ``LOGLEVEL=error``
and readsb's ``--quiet`` both silence it — a "disconnected" line would stand
for ever. The owner's receiver showed two feeds offline for hours on the
strength of a log that had written nothing for a month. So the probe watches
the newest line of *any* kind, and once nothing has been logged for
:data:`LOG_SILENT_AFTER_MS` the latest transition, whichever way it pointed,
is no longer offered as the state: ``adsb_out.connected`` is ``None``, the
message names the silence, and the feeder is judged on MLAT. A transition
newer than that is honoured as soon as it appears. A real outage on a logging
container keeps logging its reconnection attempts, and so keeps its verdict.
Every transition the probe acts on is logged, with its timestamp and text,
so the next false outage can be explained from the backend log alone.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

import httpx
import structlog

from flightsite.feeders.docker import DockerClient, LogLine
from flightsite.feeders.fetch import FetchError, count, fetch_json, join_url, number
from flightsite.feeders.model import (
    AdsbOutStatus,
    DetailValue,
    FeederState,
    MetricValue,
    MlatStatus,
    Observability,
    ProbeResult,
)

#: Consecutive zero-peer polls tolerated before MLAT reads ``degraded``.
ZERO_PEER_TOLERANCE: Final = 3

#: An mlat-client statistics document older than this is a client that stopped.
MLAT_STALE_AFTER_MS: Final = 60 * 1000

#: Log lines scanned (filtered while streaming) on the first read.
FIRST_READ_TAIL: Final = 20_000

#: Log lines asked for on each later read, which only covers one poll interval.
NEXT_READ_TAIL: Final = 2_000

#: Seconds of overlap between consecutive log reads, so a line logged at the
#: boundary second is never missed. Re-reading it is harmless.
LOG_OVERLAP_S: Final = 5

#: A container that has logged nothing at all for this long is not reporting
#: its Beast output: the last transition it logged is no longer the state. An
#: hour is far beyond the gaps of a logging ultrafeeder (its mlat-client
#: writes a statistics line every 15 s) and far short of a false outage that
#: would otherwise last until the next restart.
LOG_SILENT_AFTER_MS: Final = 60 * 60 * 1000

#: The window of recent lossy lines. Two lines of the current connection in
#: it, or a newest line in it whose ``N`` rose over the previous line's,
#: degrade the feeder. readsb repeats the warning about every 300 s while the
#: trouble lasts, so a persisting problem has at least two lines this recent.
LOSSY_RECENT_MS: Final = 15 * 60 * 1000

#: Lossy lines of the current connection inside :data:`LOSSY_RECENT_MS` from
#: which the feeder reads ``degraded``.
LOSSY_RECENT_LINES: Final = 2

logger = structlog.get_logger(__name__)

_BEAST_MARKER: Final = "BeastReduce TCP output"

#: Values mlat-client uses for "never" and plausibility floors for epoch values.
_EPOCH_FLOOR_S: Final = 1_000_000_000


def mlat_stats_path(host: str, mlat_port: int) -> str:
    """The statistics document path for one network's mlat-client."""
    return f"mlat-client-stats/{host}:{mlat_port}.json"


def _last_bad_sync_ms(value: object, written_s: float | None) -> int | None:
    stamp = number(value)
    if stamp is None or stamp <= 0:
        return None
    if stamp >= _EPOCH_FLOOR_S:
        return int(stamp * 1000)
    # A small value is an age in seconds relative to the document.
    return None if written_s is None else int((written_s - stamp) * 1000)


def parse_mlat_stats(document: object) -> tuple[MlatStatus, float | None, int | None]:
    """Normalize one statistics document: the status, outlier %, and its own time."""
    doc: dict[str, Any] = document if isinstance(document, dict) else {}
    written_s = number(doc.get("now"))
    status = MlatStatus(
        peers=count(doc.get("peer_count")),
        good_sync_pct=number(doc.get("good_sync_percentage_last_hour")),
        bad_sync_timeout_s=number(doc.get("bad_sync_timeout")),
        last_bad_sync_ms=_last_bad_sync_ms(doc.get("last_bad_sync"), written_s),
    )
    written_ms = None if written_s is None else int(written_s * 1000)
    return status, number(doc.get("outlier_percent")), written_ms


def beast_line_matcher(host: str, beast_port: int) -> Callable[[str], bool]:
    """A predicate selecting the Beast output lines for one network.

    A line names the host and the port as whole tokens (issue #406), in one of
    readsb's two shapes (net_io.c at the commit in the module docstring):

    - a connector line prints ``%s%s port %s``: the configured address, then
      a space and ``(<resolved address>)`` only when that differs from it
      (net_io.c:674-680), then the port: ``Connection established: <host> (<ip>) port <n>`` and
      its ``… port <n> (sent UUID)`` form (:552-555), ``Connection to <host>
      (<ip>) port <n> failed …`` / ``timed out.``;
    - a client line has no parenthesis: ``<host> port <n>``, followed by
      ``:``, `` (fd …``, the end of the line, or another suffix.

    So the host must start the token (whitespace or the start of the line
    before it: ``example.com`` is not ``feed.example.com``, nor the
    ``1.2.3.4`` inside ``(1.2.3.4)``), may be followed by one parenthesised
    address, and then a space and ``port <n>`` with no further digit (port ``3000`` is
    not ``30004``). Nothing is anchored after the port, since every shape has
    its own suffix.

    readsb's name-resolution failure names the host only (net_io.c:628), so it
    is matched by host alone, as the whole token between ``for`` and
    ``failed:``. It is selected for every feed on the host (issue #376); the
    probe then applies it only to a feed whose state so far is closed, or
    unknown with no configured same-host sibling (issue #414; see
    :func:`is_dns_failure`).
    """
    endpoint = re.compile(rf"(?<!\S){re.escape(host)}(?: \([^)]*\))? port {beast_port}(?!\d)")
    dns_marker = f"Name resolution for {host} failed:"

    def match(line: str) -> bool:
        if _BEAST_MARKER not in line:
            return False
        return endpoint.search(line) is not None or dns_marker in line

    return match


class BeastLineKind(StrEnum):
    """What one matched Beast-output line says about the connection."""

    ESTABLISHED = "established"
    CLOSED = "closed"
    LOSSY = "lossy"
    BENIGN = "benign"
    UNRECOGNISED = "unrecognised"


# readsb's own wording, from net_io.c at wiedehopf/readsb commit
# bc57f2ddd83016e5628f63012eea1a51155623a5 (2026-11-27): checkServiceConnected,
# serviceConnect, serviceReconnectCallback, flushClient, dropHalfUntil and
# readClient. Each line starts "<service descr>: ".
_ESTABLISHED: Final = "Connection established:"
#: Lines printed as an open connection is closed (modesCloseClient follows).
_CLOSED_MARKERS: Final = (
    "Remote server disconnected:",
    "Send Error:",
    "send() weirdness:",
    "(Insufficient bandwidth?): disconnecting:",
    "reconnecting:",  # "No data or heartbeat received for N seconds, reconnecting:"
    "Socket Error:",  # --debug net only
    # serviceConnect on a connector that is not connected (net_io.c:662-672):
    # a 0.0.0.0 / :: answer abandons the attempt. Names host and port.
    ": Ignoring this DNS reply:",
)
#: serviceConnect (net_io.c:626-633): "Name resolution for <host> failed:
#: <gai error>". No port; a failure to connect of a connector on that host.
_DNS_FAILED: Final = re.compile(r"Name resolution for \S+ failed:")
#: Known notes that say nothing about the connection's state (issue #376):
#: serviceConnect's --debug net "Attempting connection" (net_io.c:684), and
#: setSockopts on a fresh socket (net_io.c:277-284).
_BENIGN_MARKERS: Final = (
    ": Attempting connection to ",
    ": Unable to set TCP_NODELAY:",
    ": Unable to set keepalive:",
)
#: A connect attempt that did not open: "failed: …", "failed (n): …",
#: "failed n times, suppressing …" and "timed out.".
_CONNECT_FAILED: Final = re.compile(r"Connection to .* port \d+ (?:failed|timed out)")
#: dropHalfUntil: "<host> port <n>: Bad connection, dropping data
#: (connection lost %4.1f%% of data) (suppress msg for %d s)". Called on a
#: write shortfall (flushClient, flushWrites) and on a remote "W S" reduce
#: command.
_LOSSY: Final = re.compile(r"Bad connection, dropping data \(connection lost\s*([^%)]*)%")


def classify_beast_line(line: str) -> tuple[BeastLineKind, float | None]:
    """The kind of one matched Beast-output line, and its loss % when lossy."""
    if _ESTABLISHED in line:
        return BeastLineKind.ESTABLISHED, None
    lossy = _LOSSY.search(line)
    if lossy is not None:
        try:
            pct = float(lossy.group(1))
        except ValueError:
            return BeastLineKind.LOSSY, None
        return BeastLineKind.LOSSY, pct if math.isfinite(pct) else None
    if any(marker in line for marker in _BENIGN_MARKERS):
        return BeastLineKind.BENIGN, None
    if (
        any(marker in line for marker in _CLOSED_MARKERS)
        or _CONNECT_FAILED.search(line)
        or _DNS_FAILED.search(line)
    ):
        return BeastLineKind.CLOSED, None
    return BeastLineKind.UNRECOGNISED, None


def is_dns_failure(line: str) -> bool:
    """Whether a matched line is readsb's host-only name-resolution failure.

    It is ``closed``, but it may be a sibling connector's on the same host, and
    it can never be about a connector that is connected (net_io.c:740, :755,
    :626-633), so it never replaces an ``established`` state. Nor does it
    close an unknown state while a configured same-host sibling could have
    written it (issue #414); it closes a closed state, or an unknown one with
    no sibling.
    """
    return _DNS_FAILED.search(line) is not None


class _StateSoFar(StrEnum):
    """The Beast output state a DNS line is judged against (issue #414)."""

    ESTABLISHED = "established"
    CLOSED = "closed"
    UNKNOWN = "unknown"


def _no_sibling() -> bool:
    """The default sibling test: this feed shares its host with no other."""
    return False


@dataclass(frozen=True, slots=True)
class _Loss:
    """One lossy line of the current connection."""

    ts_ms: int | None
    pct: float | None
    text: str


class UltrafeederProbe:
    """One ultrafeeder connector: MLAT over HTTP, ADS-B out from the logs."""

    __slots__ = (
        "_adsb_out",
        "_beast_port",
        "_client",
        "_container",
        "_docker",
        "_has_beast_sibling",
        "_host",
        "_log_cursor_s",
        "_log_newest_ms",
        "_losses",
        "_mlat_port",
        "_name",
        "_unrecognised_seen",
        "_url",
        "_zero_peer_polls",
    )

    kind = "ultrafeeder"

    def __init__(
        self,
        name: str,
        *,
        url: str | None,
        host: str | None,
        mlat_port: int | None,
        beast_port: int | None,
        container: str | None,
        client: httpx.AsyncClient,
        docker: DockerClient | None,
        has_beast_sibling: Callable[[], bool] = _no_sibling,
    ) -> None:
        self._name = name
        self._url = url
        self._host = host
        self._mlat_port = mlat_port
        self._beast_port = beast_port
        self._container = container or "ultrafeeder"
        self._client = client
        self._docker = docker
        #: Whether another configured feed could write this host's DNS line;
        #: asked once per log read, never cached (issue #414).
        self._has_beast_sibling = has_beast_sibling
        self._zero_peer_polls = 0
        self._adsb_out: AdsbOutStatus | None = None
        self._log_cursor_s: int | None = None
        #: When the container last logged anything, matched or not.
        self._log_newest_ms: int | None = None
        #: The current connection's lossy lines, oldest first (issue #375).
        self._losses: list[_Loss] = []
        #: Unrecognised lines already warned about, by (text, time): the read
        #: overlap re-reads the previous read's last seconds.
        self._unrecognised_seen: set[tuple[str, int | None]] = set()

    @property
    def name(self) -> str:
        return self._name

    async def _read_mlat(
        self, now_ms: int
    ) -> tuple[FeederState | None, MlatStatus | None, float | None, str | None, bool]:
        """(state, status, outlier %, message, failed); state ``None`` = not configured."""
        if self._url is None or self._host is None or self._mlat_port is None:
            return None, None, None, None, False
        url = join_url(self._url, mlat_stats_path(self._host, self._mlat_port))
        try:
            document = await fetch_json(self._client, url)
        except FetchError as exc:
            self._zero_peer_polls = 0
            return FeederState.DOWN, None, None, f"MLAT client not reporting ({exc})", True
        status, outliers, written_ms = parse_mlat_stats(document)
        if written_ms is not None and now_ms - written_ms > MLAT_STALE_AFTER_MS:
            return FeederState.DOWN, status, outliers, "MLAT client statistics are stale", False
        if status.peers == 0:
            self._zero_peer_polls += 1
            if self._zero_peer_polls >= ZERO_PEER_TOLERANCE:
                return FeederState.DEGRADED, status, outliers, "MLAT has no peers", False
        else:
            self._zero_peer_polls = 0
        return FeederState.UP, status, outliers, None, False

    def _observe(self, line: LogLine) -> None:
        """Note the newest line of any kind the container has logged."""
        if line.ts_ms is not None and (
            self._log_newest_ms is None or line.ts_ms > self._log_newest_ms
        ):
            self._log_newest_ms = line.ts_ms

    def _log_silent(self, now_ms: int) -> bool:
        """Whether the container has logged nothing for :data:`LOG_SILENT_AFTER_MS`."""
        return self._log_newest_ms is None or now_ms - self._log_newest_ms > LOG_SILENT_AFTER_MS

    async def _read_adsb_out(self, now_ms: int) -> tuple[bool, bool]:
        """Refresh the Beast output state; (observed through Docker, read failed)."""
        if self._docker is None or self._host is None or self._beast_port is None:
            return False, False
        now_s = now_ms // 1000
        first = self._log_cursor_s is None
        lines = await self._docker.logs(
            self._container,
            since_s=None if first else (self._log_cursor_s or 0) - LOG_OVERLAP_S,
            tail=FIRST_READ_TAIL if first else NEXT_READ_TAIL,
            match=beast_line_matcher(self._host, self._beast_port),
            observe=self._observe,
        )
        if lines is None:
            return False, True
        self._log_cursor_s = now_s
        has_sibling = self._has_beast_sibling()
        state_line: LogLine | None = None
        lossy_lines: list[tuple[LogLine, float | None]] = []
        seen: set[tuple[str, int | None]] = set()
        for line in lines:
            kind, pct = classify_beast_line(line.text)
            if kind is BeastLineKind.LOSSY:
                lossy_lines.append((line, pct))
            elif kind is BeastLineKind.BENIGN:
                continue
            elif kind is BeastLineKind.UNRECOGNISED:
                key = (line.text, line.ts_ms)
                if key not in self._unrecognised_seen and key not in seen:
                    logger.warning(
                        "feeder_adsb_out_unrecognised_line",
                        feeder=self._name,
                        container=self._container,
                        line_ts_ms=line.ts_ms,
                        line=line.text,
                    )
                seen.add(key)
            else:
                if is_dns_failure(line.text):
                    so_far = self._state_so_far(state_line)
                    if so_far is _StateSoFar.ESTABLISHED:
                        # A sibling connector's failure on the same host (issue #376).
                        continue
                    if so_far is _StateSoFar.UNKNOWN and has_sibling:
                        # Perhaps a sibling's: the state stays unknown (issue #414).
                        continue
                state_line = line
                # A lossy line before a state line belongs to an earlier connection.
                lossy_lines = []
        self._unrecognised_seen = seen
        if state_line is not None:
            self._apply_state_line(state_line, first=first, matched=len(lines))
        elif self._adsb_out is None:
            self._adsb_out = AdsbOutStatus(connected=None, since_ms=None)
        for lossy, pct in lossy_lines:
            self._apply_lossy_line(lossy, pct, first=first, matched=len(lines))
        return True, False

    def _state_so_far(self, state_line: LogLine | None) -> _StateSoFar:
        """The state a DNS line is judged against: this read's newest accepted
        state line if it has one, otherwise the state held from earlier reads,
        where no held state or ``connected is None`` is unknown."""
        if state_line is not None:
            if classify_beast_line(state_line.text)[0] is BeastLineKind.ESTABLISHED:
                return _StateSoFar.ESTABLISHED
            return _StateSoFar.CLOSED
        held = self._adsb_out.connected if self._adsb_out is not None else None
        if held is None:
            return _StateSoFar.UNKNOWN
        return _StateSoFar.ESTABLISHED if held else _StateSoFar.CLOSED

    def _apply_state_line(self, line: LogLine, *, first: bool, matched: int) -> None:
        """Take an established/closed line as the state unless an applied one is newer."""
        since = line.ts_ms
        connected = classify_beast_line(line.text)[0] is BeastLineKind.ESTABLISHED
        current = self._adsb_out
        applied = (
            current is None
            or since is None
            or current.since_ms is None
            or (since >= current.since_ms)
        )
        if applied:
            self._adsb_out = AdsbOutStatus(connected=connected, since_ms=since)
            # Lossy lines older than this one were the previous connection's.
            self._losses = [
                loss
                for loss in self._losses
                if since is not None and loss.ts_ms is not None and loss.ts_ms >= since
            ]
        # The evidence behind every verdict, on the record (issue #276).
        logger.info(
            "feeder_adsb_out_transition",
            feeder=self._name,
            container=self._container,
            read="first" if first else "incremental",
            matched=matched,
            kind=str(BeastLineKind.ESTABLISHED if connected else BeastLineKind.CLOSED),
            line_ts_ms=since,
            line=line.text,
            connected=connected,
            applied=applied,
        )

    def _apply_lossy_line(
        self, line: LogLine, pct: float | None, *, first: bool, matched: int
    ) -> None:
        """Note a lossy line of the current connection; it never moves the state."""
        ts = line.ts_ms
        if any(loss.ts_ms == ts and loss.text == line.text for loss in self._losses):
            return  # Re-read through the overlap of consecutive reads.
        current = self._adsb_out
        since = current.since_ms if current is not None else None
        newest = self._losses[-1] if self._losses else None
        applied = (since is None or ts is None or ts >= since) and (
            newest is None or newest.ts_ms is None or ts is None or ts >= newest.ts_ms
        )
        if applied:
            self._losses.append(_Loss(ts_ms=ts, pct=pct, text=line.text))
            self._prune_losses()
        logger.info(
            "feeder_adsb_out_transition",
            feeder=self._name,
            container=self._container,
            read="first" if first else "incremental",
            matched=matched,
            kind=str(BeastLineKind.LOSSY),
            line_ts_ms=ts,
            line=line.text,
            loss_pct=pct,
            applied=applied,
        )

    def _prune_losses(self) -> None:
        """Keep the two newest lossy lines and any inside the window of the newest."""
        losses = self._losses
        newest_ts = losses[-1].ts_ms
        if newest_ts is None or len(losses) <= 2:
            return
        horizon = newest_ts - LOSSY_RECENT_MS
        keep_from = len(losses) - 2
        self._losses = [
            loss
            for index, loss in enumerate(losses)
            if index >= keep_from or (loss.ts_ms is not None and loss.ts_ms >= horizon)
        ]

    def _loss_overlay(
        self, now_ms: int, connected: bool | None
    ) -> tuple[float | None, int | None, str | None]:
        """The lifetime loss %, the recent lossy-line count, and the degraded note.

        All three are the current connection's; see "When a lossy line
        degrades" in the module docstring.
        """
        losses = self._losses
        if connected is not True or not losses:
            return None, None, None
        newest = losses[-1]
        recent = sum(
            1
            for loss in losses
            if loss.ts_ms is not None and now_ms - loss.ts_ms <= LOSSY_RECENT_MS
        )
        newest_recent = newest.ts_ms is not None and now_ms - newest.ts_ms <= LOSSY_RECENT_MS
        previous = losses[-2].pct if len(losses) >= 2 else None
        reasons: list[str] = []
        if recent >= LOSSY_RECENT_LINES:
            reasons.append(f"{recent} warnings in the last {LOSSY_RECENT_MS // 60_000} min")
        if (
            newest_recent
            and previous is not None
            and newest.pct is not None
            and newest.pct > previous
        ):
            reasons.append(
                f"the share lost since it connected rose from {previous:.1f}% to {newest.pct:.1f}%"
            )
        elif reasons and newest.pct is not None:
            reasons.append(f"{newest.pct:.1f}% lost since it connected")
        note = f"ADS-B output dropping data ({'; '.join(reasons)})" if reasons else None
        return newest.pct, recent, note

    def _reported_adsb_out(self, now_ms: int) -> tuple[AdsbOutStatus | None, str | None]:
        """The ADS-B out state to offer, and a note when it cannot be one.

        The last transition stands only while the container goes on logging;
        after :data:`LOG_SILENT_AFTER_MS` of silence it is withheld either
        way, and the note says why.
        """
        current = self._adsb_out
        if current is None or current.connected is None or not self._log_silent(now_ms):
            return current, None
        silent_for_h = (now_ms - (self._log_newest_ms or now_ms)) // (60 * 60 * 1000)
        note = (
            f"ADS-B output not observed: container {self._container} has logged nothing "
            f"for {silent_for_h} h (LOGLEVEL?)"
        )
        return AdsbOutStatus(connected=None, since_ms=current.since_ms), note

    async def probe(self, now_ms: int) -> ProbeResult:
        """Read both signals and combine them. Never raises."""
        mlat_state, mlat, outliers, mlat_message, mlat_failed = await self._read_mlat(now_ms)
        via_docker, docker_failed = await self._read_adsb_out(now_ms)
        adsb_out, silent_note = self._reported_adsb_out(now_ms) if via_docker else (None, None)
        connected = adsb_out.connected if adsb_out is not None else None
        loss_pct, lossy_recent, lossy_note = self._loss_overlay(now_ms, connected)

        detail: dict[str, DetailValue] = {
            "host": self._host,
            "outlier_pct": outliers,
        }
        if loss_pct is not None:
            detail["adsb_out_loss_pct"] = loss_pct
        if lossy_recent is not None:
            detail["adsb_out_lossy_lines_recent"] = lossy_recent
        metrics: dict[str, MetricValue] = {
            "mlat_peers": mlat.peers if mlat is not None else None,
            "good_sync_pct": mlat.good_sync_pct if mlat is not None else None,
            "adsb_out_connected": None if connected is None else int(connected),
        }

        message: str | None
        if connected is False:
            state, message = FeederState.DOWN, "ADS-B output disconnected"
        elif mlat_state is None:
            state = FeederState.UP if connected else FeederState.UNKNOWN
            message = None if connected else "Nothing observable is configured"
        elif mlat_state is FeederState.UP:
            state, message = FeederState.UP, None
        elif connected:
            # Beast data is flowing; only the MLAT side is unwell.
            state, message = FeederState.DEGRADED, mlat_message
        else:
            state, message = mlat_state, mlat_message
        if lossy_note is not None:
            # Lossy degrades, never downs: the connection is open (issue #369).
            if state is FeederState.UP:
                state = FeederState.DEGRADED
            message = lossy_note if message is None else f"{message}; {lossy_note}"
        if docker_failed and message is None:
            message = "Docker socket unreachable; ADS-B output not observed"
        if silent_note is not None:
            message = silent_note if message is None else f"{message}; {silent_note}"

        if via_docker:
            observability = Observability.DOCKER
        elif mlat_state is not None:
            observability = Observability.HTTP
        else:
            observability = Observability.NONE
        return ProbeResult(
            state=state,
            observability=observability,
            message=message,
            last_data_sent_ms=now_ms if connected else None,
            mlat=mlat,
            adsb_out=adsb_out,
            detail=detail,
            metrics=metrics,
            failed=mlat_failed or docker_failed,
        )


__all__ = [
    "FIRST_READ_TAIL",
    "LOG_SILENT_AFTER_MS",
    "LOSSY_RECENT_LINES",
    "LOSSY_RECENT_MS",
    "MLAT_STALE_AFTER_MS",
    "NEXT_READ_TAIL",
    "ZERO_PEER_TOLERANCE",
    "BeastLineKind",
    "UltrafeederProbe",
    "beast_line_matcher",
    "classify_beast_line",
    "is_dns_failure",
    "mlat_stats_path",
    "parse_mlat_stats",
]
