"""Vendor parsers and probes against captured-shape fixtures.

One section per vendor module. Each reads the fixture its field table in
``docs/design/077-feeders-page.md`` describes, then mutates one field at a
time to prove each state rule — so a rule is tested by the field that drives
it, not by a second hand-written document that might drift from the first.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from flightsite.feeders import ultrafeeder as ultrafeeder_module
from flightsite.feeders.docker import DockerClient, LogLine, split_timestamp
from flightsite.feeders.fr24 import Fr24Probe, parse_monitor
from flightsite.feeders.model import FeederState, NotSendingReason, Observability
from flightsite.feeders.opensky import (
    MIN_IDLE_GAP_MS,
    STALE_AFTER_MS,
    OpenSkyLogsProbe,
    StatisticsBlock,
    block_result,
    last_statistics_block,
)
from flightsite.feeders.piaware import PiawareProbe, parse_status
from flightsite.feeders.readsb import ReadsbProbe
from flightsite.feeders.ultrafeeder import (
    LOG_SILENT_AFTER_MS,
    LOSSY_RECENT_LINES,
    LOSSY_RECENT_MS,
    ZERO_PEER_TOLERANCE,
    BeastLineKind,
    UltrafeederProbe,
    beast_line_matcher,
    classify_beast_line,
    is_dns_failure,
    mlat_stats_path,
    parse_mlat_stats,
)

from .conftest import (
    FIXTURE_NOW_MS,
    FIXTURE_NOW_S,
    client_for,
    framed_log,
    load_json,
    load_lines,
)

# ------------------------------------------------------------------ piaware


def piaware() -> dict[str, Any]:
    document: dict[str, Any] = load_json("piaware_status.json")
    return document


def test_piaware_all_green_is_up_with_detail() -> None:
    result, fallback = parse_status(piaware(), now_ms=FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.observability is Observability.HTTP
    assert result.last_data_sent_ms == FIXTURE_NOW_MS
    assert result.detail["version"] == "10.2"
    assert result.detail["cpu_temp_c"] == 48.7
    assert result.detail["connection"] == "green"
    assert result.detail["mlat"] == "green"
    assert fallback is not None and fallback.startswith("https://www.flightaware.com/")


def test_piaware_red_connection_is_down_with_its_message() -> None:
    document = piaware()
    document["adept"] = {"status": "red", "message": "Not connected to FlightAware"}

    result, _ = parse_status(document, now_ms=FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.message == "Not connected to FlightAware"
    assert result.last_data_sent_ms is None


def test_piaware_amber_light_or_unsynchronized_mlat_is_degraded() -> None:
    amber = piaware()
    amber["radio"] = {"status": "amber", "message": "No recent data"}
    mlat = piaware()
    mlat["mlat"] = {"status": "amber", "message": "MLAT not synchronized"}

    assert parse_status(amber, now_ms=FIXTURE_NOW_MS)[0].state is FeederState.DEGRADED
    result, _ = parse_status(mlat, now_ms=FIXTURE_NOW_MS)
    assert result.state is FeederState.DEGRADED
    assert result.message == "MLAT not synchronized"


def test_piaware_expired_status_is_down() -> None:
    result, _ = parse_status(piaware(), now_ms=FIXTURE_NOW_MS + 11_000)

    assert result.state is FeederState.DOWN
    assert "stopped refreshing" in (result.message or "")


async def test_piaware_probe_keeps_the_site_link_only_as_its_fallback() -> None:
    client = client_for({"/status.json": piaware()})
    probe = PiawareProbe("flightaware", url="http://piaware.test/status.json", client=client)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert probe.stats_fallback is not None
    assert "SENTINEL-FA-USER" in probe.stats_fallback
    assert "SENTINEL" not in repr(result)


async def test_piaware_probe_unreachable_is_a_failed_down() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    probe = PiawareProbe("flightaware", url="http://piaware.test/status.json", client=client)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.failed


# --------------------------------------------------------------------- fr24


def fr24() -> dict[str, Any]:
    document: dict[str, Any] = load_json("fr24_monitor.json")
    return document


def test_fr24_connected_is_up_with_coerced_strings() -> None:
    result = parse_monitor(fr24(), now_ms=FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.last_data_sent_ms == (FIXTURE_NOW_S - 2) * 1000
    assert result.detail["aircraft_sent"] == 38
    assert result.detail["messages"] == 12_345_678
    assert result.detail["receiver_input"] is True
    assert result.detail["server"] == "185.218.24.22"
    assert result.detail["version"] == "1.0.48-0"


def test_fr24_disconnected_is_down_with_the_status_message() -> None:
    document = fr24()
    document["feed_status"] = "disconnected"
    document["feed_status_message"] = "Network timeout"

    result = parse_monitor(document, now_ms=FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.message == "Network timeout"


def test_fr24_without_receiver_input_is_down() -> None:
    document = fr24()
    document["rx_connected"] = "0"

    assert parse_monitor(document, now_ms=FIXTURE_NOW_MS).state is FeederState.DOWN


def test_fr24_connected_but_silent_is_degraded() -> None:
    document = fr24()
    document["feed_last_ac_sent_time"] = str(FIXTURE_NOW_S - 600)

    assert parse_monitor(document, now_ms=FIXTURE_NOW_MS).state is FeederState.DEGRADED


def test_fr24_stale_monitor_is_down_but_a_misparsed_date_is_ignored() -> None:
    stale = fr24()
    stale["time_update_utc"] = str(FIXTURE_NOW_S - 300)
    nonsense = fr24()
    nonsense["time_update_utc"] = "1999-01-01 00:00:00"

    assert parse_monitor(stale, now_ms=FIXTURE_NOW_MS).state is FeederState.DOWN
    assert parse_monitor(nonsense, now_ms=FIXTURE_NOW_MS).state is FeederState.UP


async def test_fr24_probe_reads_the_configured_document() -> None:
    probe = Fr24Probe(
        "fr24", url="http://fr24.test/monitor.json", client=client_for({"/monitor.json": fr24()})
    )

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert not result.failed


# ------------------------------------------------------------------- readsb


def readsb_client(stats: dict[str, Any] | None = None) -> httpx.AsyncClient:
    return client_for(
        {
            "/data/status.json": load_json("readsb_status.json"),
            "/data/stats.json": stats if stats is not None else load_json("readsb_stats.json"),
        }
    )


async def test_readsb_reports_the_uplink_and_no_rate_on_the_first_poll() -> None:
    probe = ReadsbProbe("receiver", url="http://readsb.test:8080/", client=readsb_client())

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    uplink = result.receiver
    assert uplink is not None
    assert uplink.messages_per_min == 31_234
    assert uplink.positions_per_min == 5_620
    assert uplink.aircraft_with_pos == 37
    assert uplink.aircraft == 49
    assert uplink.mlat_inbound == 3
    assert uplink.dropped_samples == 0
    assert uplink.max_range_nm == 212.7
    assert uplink.gain_db == 43.9
    assert uplink.signal_db == -17.4
    assert uplink.noise_db == -31.6
    assert uplink.bytes_out_rate_per_s is None


async def test_readsb_bytes_out_rate_is_differenced_between_polls() -> None:
    stats = load_json("readsb_stats.json")
    later = copy.deepcopy(stats)
    later["total"]["remote"]["bytes_out"] += 45_000
    documents = iter([stats, later])

    def serve_stats(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(documents))

    client = client_for(
        {"/data/status.json": load_json("readsb_status.json"), "/data/stats.json": serve_stats}
    )
    probe = ReadsbProbe("receiver", url="http://readsb.test:8080", client=client)

    await probe.probe(FIXTURE_NOW_MS)
    result = await probe.probe(FIXTURE_NOW_MS + 15_000)

    assert result.receiver is not None
    assert result.receiver.bytes_out_rate_per_s == 3000.0
    assert result.metrics["bytes_out_rate_per_s"] == 3000.0
    assert result.last_data_sent_ms == FIXTURE_NOW_MS + 15_000


async def test_readsb_counter_reset_yields_no_rate_rather_than_a_negative_one() -> None:
    stats = load_json("readsb_stats.json")
    reset = copy.deepcopy(stats)
    reset["total"]["remote"]["bytes_out"] = 10
    documents = iter([stats, reset])
    client = client_for(
        {
            "/data/status.json": load_json("readsb_status.json"),
            "/data/stats.json": lambda request: httpx.Response(200, json=next(documents)),
        }
    )
    probe = ReadsbProbe("receiver", url="http://readsb.test:8080/", client=client)

    await probe.probe(FIXTURE_NOW_MS)
    result = await probe.probe(FIXTURE_NOW_MS + 15_000)

    assert result.receiver is not None
    assert result.receiver.bytes_out_rate_per_s is None


async def test_readsb_stale_status_is_down_and_silence_is_degraded() -> None:
    probe = ReadsbProbe("receiver", url="http://readsb.test:8080/", client=readsb_client())
    silent_stats = load_json("readsb_stats.json")
    silent_stats["last1min"]["messages"] = 0
    silent = ReadsbProbe(
        "receiver", url="http://readsb.test:8080/", client=readsb_client(silent_stats)
    )

    assert (await probe.probe(FIXTURE_NOW_MS + 120_000)).state is FeederState.DOWN
    assert (await silent.probe(FIXTURE_NOW_MS)).state is FeederState.DEGRADED


async def test_readsb_missing_stats_document_still_reports_the_status_half() -> None:
    client = client_for({"/data/status.json": load_json("readsb_status.json")})
    probe = ReadsbProbe("receiver", url="http://readsb.test:8080/", client=client)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.receiver is not None
    assert result.receiver.aircraft_with_pos == 37
    assert result.receiver.messages_per_min is None


async def test_readsb_never_carries_the_receiver_coordinates() -> None:
    probe = ReadsbProbe("receiver", url="http://readsb.test:8080/", client=readsb_client())

    result = await probe.probe(FIXTURE_NOW_MS)

    assert "51.12345678" not in repr(result)
    assert "1.98765432" not in repr(result)


# -------------------------------------------------------------- ultrafeeder

ADSBX = "feed.adsbexchange.com"
ADB = "feed.aerodatabox.com"


def mlat_doc(**changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = load_json("mlat_client_stats.json")
    document.update(changes)
    return document


def docker_with_logs(lines: list[str]) -> DockerClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            return httpx.Response(200, content=framed_log(lines))
        return httpx.Response(200, text="OK")

    return DockerClient("/var/run/docker.sock", transport=httpx.MockTransport(handle))


def ultrafeeder(
    host: str, documents: dict[str, Any], docker: DockerClient | None = None
) -> UltrafeederProbe:
    return UltrafeederProbe(
        host.split(".")[1],
        url="http://ultrafeeder.test:8080/",
        host=host,
        mlat_port=31090,
        beast_port=30004,
        container="ultrafeeder",
        client=client_for(documents),
        docker=docker,
    )


def test_mlat_stats_are_normalized() -> None:
    status, outliers, written_ms = parse_mlat_stats(mlat_doc())

    assert status.peers == 14
    assert status.good_sync_pct == 93.4
    assert status.bad_sync_timeout_s == 0
    assert status.last_bad_sync_ms is None  # -1 means never
    assert outliers == 0.8
    assert written_ms == FIXTURE_NOW_MS - 3200


def test_mlat_last_bad_sync_epoch_is_kept() -> None:
    status, _, _ = parse_mlat_stats(mlat_doc(last_bad_sync=FIXTURE_NOW_S - 60))

    assert status.last_bad_sync_ms == (FIXTURE_NOW_S - 60) * 1000


async def test_ultrafeeder_without_a_socket_is_judged_on_mlat_over_http() -> None:
    path = "/" + mlat_stats_path(ADSBX, 31090)
    probe = ultrafeeder(ADSBX, {path: mlat_doc()})

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.observability is Observability.HTTP
    assert result.adsb_out is None
    assert result.mlat is not None and result.mlat.peers == 14


async def test_zero_peers_is_tolerated_then_degraded_never_down() -> None:
    path = "/" + mlat_stats_path(ADB, 31090)
    probe = ultrafeeder(ADB, {path: mlat_doc(peer_count=0)})

    states = [(await probe.probe(FIXTURE_NOW_MS)).state for _ in range(ZERO_PEER_TOLERANCE + 1)]

    assert states[: ZERO_PEER_TOLERANCE - 1] == [FeederState.UP] * (ZERO_PEER_TOLERANCE - 1)
    assert states[ZERO_PEER_TOLERANCE - 1 :] == [FeederState.DEGRADED] * 2


async def test_a_single_peer_resets_the_zero_peer_tolerance() -> None:
    path = "/" + mlat_stats_path(ADB, 31090)
    counts = iter([0, 0, 1, 0, 0])
    probe = ultrafeeder(
        ADB,
        {path: lambda request: httpx.Response(200, json=mlat_doc(peer_count=next(counts)))},
    )

    states = [(await probe.probe(FIXTURE_NOW_MS)).state for _ in range(5)]

    assert states == [FeederState.UP] * 5


async def test_stale_or_missing_mlat_stats_without_a_socket_is_down() -> None:
    stale = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()})
    missing = ultrafeeder(ADSBX, {})

    assert (await stale.probe(FIXTURE_NOW_MS + 120_000)).state is FeederState.DOWN
    result = await missing.probe(FIXTURE_NOW_MS)
    assert result.state is FeederState.DOWN
    assert result.failed


async def test_adsb_out_connected_from_the_latest_established_line() -> None:
    docker = docker_with_logs(load_lines("ultrafeeder.log"))
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.observability is Observability.DOCKER
    assert result.adsb_out is not None
    assert result.adsb_out.connected is True
    assert result.last_data_sent_ms == FIXTURE_NOW_MS


async def test_adsb_out_disconnected_is_down_even_with_healthy_mlat() -> None:
    docker = docker_with_logs(load_lines("ultrafeeder.log"))
    probe = ultrafeeder(ADB, {"/" + mlat_stats_path(ADB, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.adsb_out is not None
    assert result.adsb_out.connected is False
    assert result.message == "ADS-B output disconnected"


async def test_adsb_out_connected_with_mlat_unwell_is_degraded() -> None:
    docker = docker_with_logs(load_lines("ultrafeeder.log"))
    probe = ultrafeeder(ADSBX, {}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DEGRADED
    assert result.adsb_out is not None and result.adsb_out.connected is True


def docker_with_reads(reads: list[list[str]]) -> DockerClient:
    """A socket whose successive log reads answer with successive line sets."""
    answers = iter(reads)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            return httpx.Response(200, content=framed_log(next(answers, [])))
        return httpx.Response(200, text="OK")

    return DockerClient("/var/run/docker.sock", transport=httpx.MockTransport(handle))


def stamped(offset_s: int, text: str) -> str:
    """A log line Docker stamped ``offset_s`` seconds after the fixture's now."""
    from datetime import UTC, datetime

    moment = datetime.fromtimestamp(FIXTURE_NOW_S + offset_s, UTC)
    return f"{moment.strftime('%Y-%m-%dT%H:%M:%S')}.000000000Z {text}"


ESTABLISHED = "[readsb] BeastReduce TCP output: Connection established: {host} (1.2.3.4) port 30004"
DISCONNECTED = (
    "[readsb] BeastReduce TCP output: Remote server disconnected: {host} (1.2.3.4) port 30004"
)
#: Old enough that nothing logged since counts as silence.
AGES_AGO_S = -30 * 24 * 3600


class RecordingLogger:
    """Stands in for the module logger: the real one may be a cached bound
    logger ``capture_logs`` cannot intercept once the app has been built."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def _record(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))

    debug = info = warning = error = _record


@pytest.fixture
def transition_log(monkeypatch: pytest.MonkeyPatch) -> RecordingLogger:
    recorder = RecordingLogger()
    monkeypatch.setattr(ultrafeeder_module, "logger", recorder)
    return recorder


async def test_a_silent_log_withholds_a_stale_disconnect_and_judges_on_mlat(
    transition_log: RecordingLogger,
) -> None:
    """The owner's case (issue #276): the container has logged nothing for a
    month, its last word on the Beast output is a disconnect, and the feed
    is in fact up. The disconnect is not evidence of anything any more."""
    docker = docker_with_reads(
        [
            [
                stamped(AGES_AGO_S, ESTABLISHED.format(host=ADB)),
                stamped(AGES_AGO_S + 60, DISCONNECTED.format(host=ADB)),
            ]
        ]
    )
    probe = ultrafeeder(ADB, {"/" + mlat_stats_path(ADB, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.observability is Observability.DOCKER
    assert result.adsb_out is not None
    assert result.adsb_out.connected is None
    assert result.last_data_sent_ms is None
    assert result.message is not None
    assert "logged nothing" in result.message
    assert "ultrafeeder" in result.message
    assert "LOGLEVEL" in result.message


async def test_a_silent_log_withholds_a_stale_established_line_too() -> None:
    """Symmetry: a months-old "established" is no more the state than a
    months-old disconnect. The feeder is judged on MLAT either way."""
    docker = docker_with_reads([[stamped(AGES_AGO_S, ESTABLISHED.format(host=ADSBX))]])
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.adsb_out is not None and result.adsb_out.connected is None
    assert result.metrics["adsb_out_connected"] is None
    # With MLAT unwell as well, nothing says the feed is up.
    silent = docker_with_reads([[stamped(AGES_AGO_S, ESTABLISHED.format(host=ADSBX))]])
    unwell = ultrafeeder(ADSBX, {}, silent)
    assert (await unwell.probe(FIXTURE_NOW_MS)).state is FeederState.DOWN


async def test_a_fresh_transition_is_honoured_whatever_the_log_did_before() -> None:
    """A disconnect logged a moment ago is evidence; one logged a month ago
    is not. The same probe, two reads."""
    docker = docker_with_reads(
        [
            [stamped(AGES_AGO_S, ESTABLISHED.format(host=ADB))],
            [stamped(-10, DISCONNECTED.format(host=ADB))],
            [],
        ]
    )
    # MLAT stays healthy throughout: its document is as fresh as each poll.
    clock = {"now_s": FIXTURE_NOW_S}
    documents = {
        "/" + mlat_stats_path(ADB, 31090): lambda request: httpx.Response(
            200, json=mlat_doc(now=clock["now_s"])
        )
    }
    probe = ultrafeeder(ADB, documents, docker)

    first = await probe.probe(FIXTURE_NOW_MS)
    clock["now_s"] += 15
    second = await probe.probe(FIXTURE_NOW_MS + 15_000)
    clock["now_s"] += LOG_SILENT_AFTER_MS // 1000 + 60
    much_later = await probe.probe(FIXTURE_NOW_MS + 15_000 + LOG_SILENT_AFTER_MS + 60_000)

    assert first.state is FeederState.UP
    assert first.adsb_out is not None and first.adsb_out.connected is None
    assert second.state is FeederState.DOWN
    assert second.adsb_out is not None and second.adsb_out.connected is False
    assert second.message == "ADS-B output disconnected"
    # ...and once the container falls silent again, so does the verdict.
    assert much_later.state is FeederState.UP
    assert much_later.adsb_out is not None and much_later.adsb_out.connected is None


async def test_a_logging_container_keeps_its_disconnect_verdict() -> None:
    """Chatter of any kind keeps the log alive: readsb retrying a dead
    connection logs the retries, and the mlat-client logs its statistics."""
    docker = docker_with_reads(
        [
            [stamped(-3 * 3600, DISCONNECTED.format(host=ADB))],
            [stamped(-30, f"[mlat-client][{ADB}] peer_count: 1")],
        ]
    )
    probe = ultrafeeder(ADB, {"/" + mlat_stats_path(ADB, 31090): mlat_doc()}, docker)

    first = await probe.probe(FIXTURE_NOW_MS)
    second = await probe.probe(FIXTURE_NOW_MS + 15_000)

    # Three hours old with nothing since: withheld...
    assert first.state is FeederState.UP
    assert first.adsb_out is not None and first.adsb_out.connected is None
    # ...but an unrelated line a moment ago shows the container is talking,
    # so its last word on the Beast output stands.
    assert second.state is FeederState.DOWN
    assert second.adsb_out is not None and second.adsb_out.connected is False


async def test_every_transition_acted_on_is_logged_with_its_evidence(
    transition_log: RecordingLogger,
) -> None:
    docker = docker_with_reads(
        [
            [stamped(-120, ESTABLISHED.format(host=ADSBX))],
            [],
            [stamped(-5, DISCONNECTED.format(host=ADSBX))],
        ]
    )
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    await probe.probe(FIXTURE_NOW_MS)
    await probe.probe(FIXTURE_NOW_MS + 15_000)
    await probe.probe(FIXTURE_NOW_MS + 30_000)

    events = [
        fields for event, fields in transition_log.events if event == "feeder_adsb_out_transition"
    ]
    assert [e["read"] for e in events] == ["first", "incremental"]
    assert [e["connected"] for e in events] == [True, False]
    assert all(e["feeder"] == "adsbexchange" and e["container"] == "ultrafeeder" for e in events)
    assert events[0]["line_ts_ms"] == FIXTURE_NOW_MS - 120_000
    assert events[1]["line_ts_ms"] == FIXTURE_NOW_MS - 5_000
    assert "Remote server disconnected" in events[1]["line"]
    assert events[1]["applied"] is True
    assert events[1]["matched"] == 1


# ------------------------------------- ultrafeeder: kinds of Beast-output line


def beast_fixture() -> list[tuple[BeastLineKind, str]]:
    """readsb's own wording per kind, from ``readsb_beast_lines.tsv`` (issue #369)."""
    rows = []
    for row in load_lines("readsb_beast_lines.tsv"):
        if row and not row.startswith("#"):
            kind, text = row.split("\t", 1)
            rows.append((BeastLineKind(kind), text))
    return rows


@pytest.mark.parametrize(("kind", "text"), beast_fixture())
def test_each_readsb_line_is_classified_by_its_kind(kind: BeastLineKind, text: str) -> None:
    assert beast_line_matcher(ADSBX, 30004)(text)
    assert classify_beast_line(text)[0] is kind


def test_the_loss_percentage_is_read_from_a_lossy_line() -> None:
    lossy = [text for kind, text in beast_fixture() if kind is BeastLineKind.LOSSY]

    assert [classify_beast_line(text)[1] for text in lossy] == [0.0, 12.5, 100.0]
    assert classify_beast_line(lossy[0].replace(" 0.0%", "-nan%")) == (BeastLineKind.LOSSY, None)


def lossy_line(host: str, pct: float) -> str:
    return (
        f"[readsb] BeastReduce TCP output: {host} port 30004: Bad connection, dropping data"
        f" (connection lost {pct:4.1f}% of data) (suppress msg for 300 s)"
    )


def at(iso: str, text: str) -> str:
    """A log line Docker stamped at an absolute UTC instant."""
    return f"{iso.removesuffix('Z')}000000Z {text}"


def ms(iso: str) -> int:
    from datetime import datetime

    return int(datetime.fromisoformat(iso).timestamp() * 1000)


#: The reference install's log at the v0.17.0 upgrade (issue #369): each output
#: opened on 2026-11-28, warned once that evening at 0.0% and stayed open; the
#: backend restarted on 2026-11-30 and its first read took the warning for a close.
FERMI_NOW = "2026-11-30T13:25:39.000Z"
FERMI_LOG = [
    at(
        "2026-11-28T13:48:02.113Z",
        "[2026-11-28 13:48:02.113][readsb] "
        + ESTABLISHED.format(host=ADSBX).removeprefix("[readsb] "),
    ),
    at("2026-11-28T13:48:02.540Z", ESTABLISHED.format(host=ADB)),
    at(
        "2026-11-28T20:33:43.689Z",
        "[2026-11-28 20:33:43.689][readsb] BeastReduce TCP output:"
        " feed.adsbexchange.com port 30004: Bad connection, dropping data"
        " (connection lost  0.0% of data) (suppress msg for 300 s)",
    ),
    at("2026-11-28T20:41:07.002Z", lossy_line(ADB, 0.0)),
    at("2026-11-30T13:25:30.000Z", f"[mlat-client][{ADSBX}] peer_count: 12"),
]


@pytest.mark.parametrize(
    ("host", "established_at"),
    [(ADSBX, "2026-11-28T13:48:02.113Z"), (ADB, "2026-11-28T13:48:02.540Z")],
)
async def test_the_reference_install_restart_reads_its_open_outputs_as_up(
    host: str, established_at: str, transition_log: RecordingLogger
) -> None:
    """Issue #369 replayed: a first read whose newest matched line is the
    0.0% warning. Both feeds are up, on both sides of a restart, and no
    "Feed offline" follows (that self-alert is raised by ``down`` only)."""
    now_ms = ms(FERMI_NOW)
    documents = {"/" + mlat_stats_path(host, 31090): mlat_doc(now=now_ms // 1000)}

    for _restart in range(2):
        probe = ultrafeeder(host, documents, docker_with_logs(FERMI_LOG))
        result = await probe.probe(now_ms)

        assert result.state is FeederState.UP
        assert result.message is None
        assert result.adsb_out is not None
        assert result.adsb_out.connected is True
        assert result.adsb_out.since_ms == ms(established_at)
        assert result.detail["adsb_out_loss_pct"] == 0.0
        assert result.metrics["adsb_out_connected"] == 1
        assert result.last_data_sent_ms == now_ms

    kinds = [f["kind"] for e, f in transition_log.events if e == "feeder_adsb_out_transition"]
    assert kinds == ["established", "lossy"] * 2


def chatty_mlat(clock: dict[str, int], host: str) -> dict[str, Any]:
    return {
        "/" + mlat_stats_path(host, 31090): lambda request: httpx.Response(
            200, json=mlat_doc(now=clock["now_s"])
        )
    }


CHATTER = f"[mlat-client][{ADSBX}] peer_count: 12"


async def probe_at(
    probe: UltrafeederProbe, clock: dict[str, int], offsets_s: tuple[int, ...]
) -> list[Any]:
    """Probe at each offset from the fixture's now, with MLAT kept fresh."""
    results = []
    for offset_s in offsets_s:
        clock["now_s"] = FIXTURE_NOW_S + offset_s
        results.append(await probe.probe(FIXTURE_NOW_MS + offset_s * 1000))
    return results


async def test_two_recent_lossy_lines_degrade_an_open_output_until_one_ages() -> None:
    """disconnect → established → lossy twice, 340 s apart, at the same N:
    degraded, not down, the connection's time unchanged. Once the older line
    leaves the 15-minute window, one recent line with no rise reads up."""
    docker = docker_with_reads(
        [
            [
                stamped(-1200, DISCONNECTED.format(host=ADSBX)),
                stamped(-1190, ESTABLISHED.format(host=ADSBX)),
                stamped(-400, lossy_line(ADSBX, 12.5)),
                stamped(-60, lossy_line(ADSBX, 12.5)),
            ],
        ]
    )
    clock = {"now_s": FIXTURE_NOW_S}
    probe = ultrafeeder(ADSBX, chatty_mlat(clock, ADSBX), docker)
    lossy, aged = await probe_at(probe, clock, (0, LOSSY_RECENT_MS // 1000 - 400 + 1))

    assert lossy.state is FeederState.DEGRADED
    assert lossy.message == (
        "ADS-B output dropping data (2 warnings in the last 15 min; 12.5% lost since it connected)"
    )
    assert lossy.adsb_out is not None and lossy.adsb_out.connected is True
    assert lossy.adsb_out.since_ms == FIXTURE_NOW_MS - 1_190_000
    assert lossy.detail["adsb_out_loss_pct"] == 12.5
    assert lossy.detail["adsb_out_lossy_lines_recent"] == LOSSY_RECENT_LINES
    assert lossy.metrics["adsb_out_connected"] == 1
    assert lossy.last_data_sent_ms == FIXTURE_NOW_MS
    assert aged.state is FeederState.UP
    assert aged.message is None
    assert aged.detail["adsb_out_loss_pct"] == 12.5
    assert aged.detail["adsb_out_lossy_lines_recent"] == 1


async def test_a_single_lossy_line_leaves_the_feed_up_whatever_its_share() -> None:
    """One warning is one episode readsb already recovered from; its N is a
    lifetime share, not a current rate, so no threshold on it degrades."""
    docker = docker_with_reads(
        [[stamped(-600, ESTABLISHED.format(host=ADSBX)), stamped(-30, lossy_line(ADSBX, 50.0))]]
    )
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.message is None
    assert result.detail["adsb_out_loss_pct"] == 50.0
    assert result.detail["adsb_out_lossy_lines_recent"] == 1


async def test_a_severe_episode_on_a_long_connection_degrades() -> None:
    """Issue #375: ten minutes of half-drop on a two-day connection moves N
    only from 0.1% to 0.2%, which the lifetime threshold never caught. Two
    warnings 300 s apart, N rising between them, degrade on both counts."""
    docker = docker_with_reads(
        [
            [
                stamped(-2 * 24 * 3600, ESTABLISHED.format(host=ADSBX)),
                stamped(-400, lossy_line(ADSBX, 0.1)),
                stamped(-100, lossy_line(ADSBX, 0.2)),
            ]
        ]
    )
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DEGRADED
    assert result.message == (
        "ADS-B output dropping data (2 warnings in the last 15 min;"
        " the share lost since it connected rose from 0.1% to 0.2%)"
    )
    assert result.detail["adsb_out_loss_pct"] == 0.2
    assert result.detail["adsb_out_lossy_lines_recent"] == 2


async def test_a_rise_over_the_previous_lossy_line_degrades_across_reads() -> None:
    """The previous lossy line can be hours old and from an earlier read; a
    newer line at a higher N degrades while it is recent. The read overlap's
    re-read of that line neither counts it twice nor compares it with itself."""
    rising = lossy_line(ADSBX, 0.6)
    docker = docker_with_reads(
        [
            [
                stamped(-3 * 3600, ESTABLISHED.format(host=ADSBX)),
                stamped(-2 * 3600, lossy_line(ADSBX, 0.4)),
                stamped(-5, CHATTER),
            ],
            [stamped(10, rising)],
            [stamped(10, rising)],
        ]
    )
    clock = {"now_s": FIXTURE_NOW_S}
    probe = ultrafeeder(ADSBX, chatty_mlat(clock, ADSBX), docker)
    aged_s = 10 + LOSSY_RECENT_MS // 1000 + 1
    before, rose, reread, aged = await probe_at(probe, clock, (0, 15, 30, aged_s))

    assert before.state is FeederState.UP
    assert before.detail["adsb_out_lossy_lines_recent"] == 0
    for result in (rose, reread):
        assert result.state is FeederState.DEGRADED
        assert result.message == (
            "ADS-B output dropping data (the share lost since it connected rose from 0.4% to 0.6%)"
        )
        assert result.detail["adsb_out_loss_pct"] == 0.6
        assert result.detail["adsb_out_lossy_lines_recent"] == 1
    assert aged.state is FeederState.UP
    assert aged.message is None


async def test_a_rise_over_a_lossy_line_outside_the_window_degrades() -> None:
    """The previous lossy line only anchors the comparison; it need not be
    recent. A 0.1% line days old, then a fresh 0.2% line: degraded."""
    docker = docker_with_reads(
        [
            [
                stamped(-5 * 24 * 3600, ESTABLISHED.format(host=ADSBX)),
                stamped(-3 * 24 * 3600, lossy_line(ADSBX, 0.1)),
                stamped(-60, lossy_line(ADSBX, 0.2)),
            ]
        ]
    )
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DEGRADED
    assert result.message == (
        "ADS-B output dropping data (the share lost since it connected rose from 0.1% to 0.2%)"
    )
    assert result.detail["adsb_out_lossy_lines_recent"] == 1


async def test_a_falling_share_on_one_recent_line_stays_up() -> None:
    docker = docker_with_reads(
        [
            [
                stamped(-3 * 3600, ESTABLISHED.format(host=ADSBX)),
                stamped(-2 * 3600, lossy_line(ADSBX, 3.0)),
                stamped(-60, lossy_line(ADSBX, 2.9)),
            ]
        ]
    )
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.message is None
    assert result.detail["adsb_out_loss_pct"] == 2.9
    assert result.detail["adsb_out_lossy_lines_recent"] == 1


async def test_a_lossy_only_tail_leaves_the_state_unknown() -> None:
    """With no established/closed line in the tail, a lossy one does not
    infer "up": the feeder is judged on MLAT, with no loss overlay."""
    docker = docker_with_reads(
        [[stamped(-400, lossy_line(ADSBX, 40.0)), stamped(-30, lossy_line(ADSBX, 50.0))]]
    )
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.adsb_out is not None
    assert result.adsb_out.connected is None
    assert result.adsb_out.since_ms is None
    assert "adsb_out_loss_pct" not in result.detail
    assert "adsb_out_lossy_lines_recent" not in result.detail
    assert result.message is None


async def test_lossy_with_mlat_unwell_is_degraded_with_both_reasons() -> None:
    docker = docker_with_reads(
        [
            [
                stamped(-600, ESTABLISHED.format(host=ADSBX)),
                stamped(-400, lossy_line(ADSBX, 5.0)),
                stamped(-30, lossy_line(ADSBX, 5.0)),
            ]
        ]
    )
    probe = ultrafeeder(ADSBX, {}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DEGRADED
    assert result.message is not None
    assert result.message.endswith(
        "; ADS-B output dropping data (2 warnings in the last 15 min; 5.0% lost since it connected)"
    )


async def test_lossy_lines_do_not_outlive_their_connection() -> None:
    """N is cumulative per connection: a close and a reopen start it again,
    so the new connection's first warning is neither counted with the old
    ones nor compared with the old N."""
    docker = docker_with_reads(
        [
            [
                stamped(-600, ESTABLISHED.format(host=ADSBX)),
                stamped(-400, lossy_line(ADSBX, 40.0)),
                stamped(-30, lossy_line(ADSBX, 40.0)),
            ],
            [stamped(5, DISCONNECTED.format(host=ADSBX))],
            [stamped(20, ESTABLISHED.format(host=ADSBX)), stamped(40, lossy_line(ADSBX, 50.0))],
        ]
    )
    clock = {"now_s": FIXTURE_NOW_S}
    probe = ultrafeeder(ADSBX, chatty_mlat(clock, ADSBX), docker)
    lossy, closed, reopened = await probe_at(probe, clock, (0, 15, 45))

    assert lossy.state is FeederState.DEGRADED
    assert closed.state is FeederState.DOWN
    assert closed.message == "ADS-B output disconnected"
    assert "adsb_out_loss_pct" not in closed.detail
    assert "adsb_out_lossy_lines_recent" not in closed.detail
    assert reopened.state is FeederState.UP
    assert reopened.message is None
    assert reopened.detail["adsb_out_loss_pct"] == 50.0
    assert reopened.detail["adsb_out_lossy_lines_recent"] == 1


# ------------------------------- ultrafeeder: DNS and benign lines (issue #376)

DNS_FAILED = (
    "[readsb] BeastReduce TCP output: Name resolution for {host} failed:"
    " Temporary failure in name resolution"
)


def ultrafeeder_on(
    host: str,
    beast_port: int,
    docker: DockerClient,
    *,
    sibling: bool | Callable[[], bool] = False,
) -> UltrafeederProbe:
    """A feed on ``host``; ``sibling`` says whether a configured same-host
    sibling exists, fixed or asked on each read (issue #414)."""
    return UltrafeederProbe(
        f"{host.split('.')[1]}-{beast_port}",
        url="http://ultrafeeder.test:8080/",
        host=host,
        mlat_port=31090,
        beast_port=beast_port,
        container="ultrafeeder",
        client=client_for({"/" + mlat_stats_path(host, 31090): mlat_doc()}),
        docker=docker,
        has_beast_sibling=sibling if callable(sibling) else lambda: sibling,
    )


def test_a_name_resolution_line_is_matched_by_host_alone() -> None:
    line = DNS_FAILED.format(host=ADSBX)

    assert beast_line_matcher(ADSBX, 30004)(line)
    assert beast_line_matcher(ADSBX, 30005)(line)
    assert not beast_line_matcher(ADB, 30004)(line)
    assert not beast_line_matcher("adsbexchange.com", 30004)(line)
    assert classify_beast_line(line) == (BeastLineKind.CLOSED, None)


async def test_a_name_resolution_failure_downs_every_feed_on_that_host() -> None:
    """Two feeds share a host (ports 30004 and 30005) and a third is on
    another host. Both connections drop, then the host's name stops
    resolving: both feeds on that host read down from the DNS line, which
    names no port; the other host's feed is untouched."""
    log = [
        stamped(-900, ESTABLISHED.format(host=ADSBX)),
        stamped(-900, ESTABLISHED.format(host=ADSBX).replace("port 30004", "port 30005")),
        stamped(-900, ESTABLISHED.format(host=ADB)),
        stamped(-300, DISCONNECTED.format(host=ADSBX)),
        stamped(-300, DISCONNECTED.format(host=ADSBX).replace("port 30004", "port 30005")),
        stamped(-20, DNS_FAILED.format(host=ADSBX)),
    ]
    probes = [
        ultrafeeder_on(ADSBX, 30004, docker_with_logs(log)),
        ultrafeeder_on(ADSBX, 30005, docker_with_logs(log)),
        ultrafeeder_on(ADB, 30004, docker_with_logs(log)),
    ]

    first, second, other = [await probe.probe(FIXTURE_NOW_MS) for probe in probes]

    for result in (first, second):
        assert result.state is FeederState.DOWN
        assert result.message == "ADS-B output disconnected"
        assert result.adsb_out is not None
        assert result.adsb_out.connected is False
        assert result.adsb_out.since_ms == FIXTURE_NOW_MS - 20_000
    assert other.state is FeederState.UP
    assert other.adsb_out is not None
    assert other.adsb_out.since_ms == FIXTURE_NOW_MS - 900_000


@pytest.mark.parametrize("has_sibling", [False, True])
async def test_a_dns_line_never_closes_an_open_feed_on_the_same_host(has_sibling: bool) -> None:
    """readsb resolves only for a connector that is not connected, so a DNS
    line on a host where this feed is established is a sibling's: the open
    feed stays up, whether its established line came earlier in the same read
    or in an earlier one, while the sibling it belongs to reads down. Its own
    close came first, so the sibling test (issue #414) does not change that."""
    reads = [
        [
            stamped(-900, ESTABLISHED.format(host=ADSBX)),
            stamped(-900, ESTABLISHED.format(host=ADSBX).replace("port 30004", "port 30005")),
            stamped(-300, DISCONNECTED.format(host=ADSBX).replace("port 30004", "port 30005")),
            stamped(-20, DNS_FAILED.format(host=ADSBX)),
        ],
        [stamped(10, DNS_FAILED.format(host=ADSBX))],
    ]
    clock = {"now_s": FIXTURE_NOW_S}
    open_feed = ultrafeeder_on(ADSBX, 30004, docker_with_reads(reads), sibling=has_sibling)
    sibling = ultrafeeder_on(ADSBX, 30005, docker_with_reads(reads), sibling=has_sibling)

    open_results = await probe_at(open_feed, clock, (0, 15))
    sibling_results = await probe_at(sibling, clock, (0, 15))

    for result in open_results:
        assert result.state is FeederState.UP
        assert result.adsb_out is not None
        assert result.adsb_out.connected is True
        assert result.adsb_out.since_ms == FIXTURE_NOW_MS - 900_000
    first, later = sibling_results
    assert first.state is FeederState.DOWN and later.state is FeederState.DOWN
    assert first.adsb_out is not None and first.adsb_out.since_ms == FIXTURE_NOW_MS - 20_000
    assert later.adsb_out is not None and later.adsb_out.since_ms == FIXTURE_NOW_MS + 10_000


async def test_an_ignored_dns_reply_closes_a_sinkholed_feed() -> None:
    """A feed whose name resolves to 0.0.0.0 logs nothing else; readsb has
    abandoned the attempt, so the feed reads down, not unknown for ever."""
    ignored = (
        f"[readsb] BeastReduce TCP output: {ADSBX} port 30004: Ignoring this DNS reply: 0.0.0.0"
    )
    docker = docker_with_reads([[stamped(-60, ignored), stamped(-30, ignored)]])
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.adsb_out is not None
    assert result.adsb_out.connected is False
    assert result.adsb_out.since_ms == FIXTURE_NOW_MS - 30_000


async def test_a_dns_only_tail_reads_a_single_feed_on_the_host_as_down() -> None:
    """Before slice 140 a feed whose name never resolved had no state line
    at all and read unknown; with no sibling on the host the DNS line is now
    its failure to connect."""
    log = [stamped(-60, DNS_FAILED.format(host=ADSBX)), stamped(-30, DNS_FAILED.format(host=ADSBX))]

    result = await ultrafeeder_on(ADSBX, 30004, docker_with_logs(log)).probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.adsb_out is not None
    assert result.adsb_out.connected is False
    assert result.adsb_out.since_ms == FIXTURE_NOW_MS - 30_000


async def test_a_dns_only_tail_reads_both_sibling_feeds_on_the_host_as_unknown() -> None:
    """With two configured feeds on the host, either could have written the
    line (issue #414): both read unknown for ADS-B out and are judged on MLAT."""
    log = [stamped(-60, DNS_FAILED.format(host=ADSBX)), stamped(-30, DNS_FAILED.format(host=ADSBX))]

    for port in (30004, 30005):
        probe = ultrafeeder_on(ADSBX, port, docker_with_logs(log), sibling=True)
        result = await probe.probe(FIXTURE_NOW_MS)

        assert result.state is FeederState.UP
        assert result.adsb_out is not None
        assert result.adsb_out.connected is None
        assert result.adsb_out.since_ms is None


async def test_a_dns_line_leaves_an_unknown_feed_with_a_same_host_sibling_unknown() -> None:
    """First read, DNS-only tail, a sibling on the host: the state stays
    unknown and the verdict comes from MLAT (issue #414)."""
    log = [stamped(-30, DNS_FAILED.format(host=ADSBX))]
    probe = ultrafeeder_on(ADSBX, 30004, docker_with_logs(log), sibling=True)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.adsb_out is not None
    assert result.adsb_out.connected is None
    assert result.adsb_out.since_ms is None
    assert result.state is FeederState.UP  # MLAT is fresh with peers
    assert result.message != "ADS-B output disconnected"
    assert result.metrics["adsb_out_connected"] is None


async def test_a_later_dns_line_leaves_an_unknown_sibling_feed_unknown() -> None:
    """The feed's own established line is older than the first read's tail;
    a later read brings only the host's DNS line, which a sibling could have
    written: the feed stays unknown."""
    reads = [
        [stamped(-60, CHATTER)],
        [stamped(10, DNS_FAILED.format(host=ADSBX))],
    ]
    clock = {"now_s": FIXTURE_NOW_S}
    probe = ultrafeeder_on(ADSBX, 30004, docker_with_reads(reads), sibling=True)

    results = await probe_at(probe, clock, (0, 15))

    for result in results:
        assert result.state is FeederState.UP
        assert result.message is None
        assert result.adsb_out is not None
        assert result.adsb_out.connected is None
        assert result.adsb_out.since_ms is None


async def test_a_dns_line_still_closes_an_unknown_feed_with_no_sibling() -> None:
    """One feed on the host: the DNS line closes it on the first read and on
    an incremental one, as before issue #414."""
    dns_only = ultrafeeder_on(
        ADSBX, 30004, docker_with_logs([stamped(-30, DNS_FAILED.format(host=ADSBX))])
    )
    first = await dns_only.probe(FIXTURE_NOW_MS)

    assert first.state is FeederState.DOWN
    assert first.message == "ADS-B output disconnected"
    assert first.adsb_out is not None
    assert first.adsb_out.connected is False
    assert first.adsb_out.since_ms == FIXTURE_NOW_MS - 30_000

    reads = [[stamped(-60, CHATTER)], [stamped(10, DNS_FAILED.format(host=ADSBX))]]
    clock = {"now_s": FIXTURE_NOW_S}
    later = ultrafeeder_on(ADSBX, 30004, docker_with_reads(reads))
    unknown, closed = await probe_at(later, clock, (0, 15))

    assert unknown.adsb_out is not None and unknown.adsb_out.connected is None
    assert closed.state is FeederState.DOWN
    assert closed.adsb_out is not None
    assert closed.adsb_out.connected is False
    assert closed.adsb_out.since_ms == FIXTURE_NOW_MS + 10_000


async def test_a_closed_feed_with_a_sibling_stays_closed_on_a_dns_line() -> None:
    """A closed feed is not made unknown by the sibling test: a DNS line on a
    closed state is accepted as a closed line, whether the close was held
    from an earlier read or came earlier in the same one."""
    reads = [
        [stamped(-300, DISCONNECTED.format(host=ADSBX))],
        [stamped(10, DNS_FAILED.format(host=ADSBX))],
    ]
    clock = {"now_s": FIXTURE_NOW_S}
    held = ultrafeeder_on(ADSBX, 30004, docker_with_reads(reads), sibling=True)
    closed, still_closed = await probe_at(held, clock, (0, 15))

    assert closed.adsb_out is not None
    assert closed.adsb_out.connected is False
    assert closed.adsb_out.since_ms == FIXTURE_NOW_MS - 300_000
    assert still_closed.state is FeederState.DOWN
    assert still_closed.adsb_out is not None
    assert still_closed.adsb_out.connected is False
    assert still_closed.adsb_out.since_ms == FIXTURE_NOW_MS + 10_000

    same_read = [
        stamped(-300, DISCONNECTED.format(host=ADSBX)),
        stamped(-20, DNS_FAILED.format(host=ADSBX)),
    ]
    probe = ultrafeeder_on(ADSBX, 30004, docker_with_logs(same_read), sibling=True)
    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.DOWN
    assert result.adsb_out is not None
    assert result.adsb_out.connected is False
    assert result.adsb_out.since_ms == FIXTURE_NOW_MS - 20_000


@pytest.mark.parametrize(
    ("own_line", "connected", "state"),
    [
        (ESTABLISHED, True, FeederState.UP),
        (DISCONNECTED, False, FeederState.DOWN),
    ],
)
async def test_a_dns_line_before_a_state_line_in_one_read_does_not_set_the_state(
    own_line: str, connected: bool, state: FeederState
) -> None:
    """With a sibling, a DNS line on an unknown state is skipped; the feed's
    own later line sets the state and its time."""
    log = [
        stamped(-60, DNS_FAILED.format(host=ADSBX)),
        stamped(-30, own_line.format(host=ADSBX)),
    ]
    probe = ultrafeeder_on(ADSBX, 30004, docker_with_logs(log), sibling=True)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is state
    assert result.adsb_out is not None
    assert result.adsb_out.connected is connected
    assert result.adsb_out.since_ms == FIXTURE_NOW_MS - 30_000


async def test_sibling_changes_between_reads_change_what_a_dns_line_does() -> None:
    """The sibling test is asked on every read and never rewrites a held
    state. An unknown feed whose sibling is removed is closed by the next DNS
    line it reads, even one re-read through the overlap; a feed closed before
    a sibling was added stays closed until its own established line."""
    dns = stamped(-2, DNS_FAILED.format(host=ADSBX))
    has_sibling = {"value": True}
    clock = {"now_s": FIXTURE_NOW_S}
    unknown_feed = ultrafeeder_on(
        ADSBX,
        30004,
        docker_with_reads([[dns], [dns]]),
        sibling=lambda: has_sibling["value"],
    )

    (unknown,) = await probe_at(unknown_feed, clock, (0,))
    has_sibling["value"] = False
    (closed,) = await probe_at(unknown_feed, clock, (15,))

    assert unknown.adsb_out is not None and unknown.adsb_out.connected is None
    assert closed.state is FeederState.DOWN
    assert closed.adsb_out is not None
    assert closed.adsb_out.connected is False
    assert closed.adsb_out.since_ms == FIXTURE_NOW_MS - 2_000

    has_sibling["value"] = False
    clock = {"now_s": FIXTURE_NOW_S}
    closed_feed = ultrafeeder_on(
        ADSBX,
        30004,
        docker_with_reads(
            [
                [dns],
                [stamped(10, DNS_FAILED.format(host=ADSBX))],
                [stamped(25, ESTABLISHED.format(host=ADSBX))],
            ]
        ),
        sibling=lambda: has_sibling["value"],
    )

    (first,) = await probe_at(closed_feed, clock, (0,))
    has_sibling["value"] = True
    still_closed, reopened = await probe_at(closed_feed, clock, (15, 30))

    assert first.adsb_out is not None and first.adsb_out.connected is False
    assert still_closed.state is FeederState.DOWN
    assert still_closed.adsb_out is not None
    assert still_closed.adsb_out.connected is False
    assert still_closed.adsb_out.since_ms == FIXTURE_NOW_MS + 10_000
    assert reopened.state is FeederState.UP
    assert reopened.adsb_out is not None
    assert reopened.adsb_out.connected is True
    assert reopened.adsb_out.since_ms == FIXTURE_NOW_MS + 25_000


async def test_benign_lines_keep_the_verdict_without_a_warning(
    transition_log: RecordingLogger,
) -> None:
    """readsb repeats these at every reconnect backoff with a new timestamp;
    they say nothing about the state and are not warned about."""
    benign = [text for kind, text in beast_fixture() if kind is BeastLineKind.BENIGN]
    docker = docker_with_reads(
        [
            [stamped(-60, ESTABLISHED.format(host=ADSBX))]
            + [stamped(-10 + i, text) for i, text in enumerate(benign)],
            [stamped(10 + i, text) for i, text in enumerate(benign)],
        ]
    )
    clock = {"now_s": FIXTURE_NOW_S}
    probe = ultrafeeder(ADSBX, chatty_mlat(clock, ADSBX), docker)

    results = await probe_at(probe, clock, (0, 15))

    assert len(benign) == 3
    assert all(r.state is FeederState.UP for r in results)
    assert all(
        r.adsb_out is not None and r.adsb_out.since_ms == FIXTURE_NOW_MS - 60_000 for r in results
    )
    events = [e for e, _ in transition_log.events]
    assert "feeder_adsb_out_unrecognised_line" not in events
    assert events.count("feeder_adsb_out_transition") == 1


async def test_an_unrecognised_line_keeps_the_verdict_and_is_warned_once(
    transition_log: RecordingLogger,
) -> None:
    odd = "[readsb] BeastReduce TCP output: feed.adsbexchange.com port 30004: Something new"
    docker = docker_with_reads(
        [
            # The same line twice in one read, then once more through the overlap.
            [stamped(-60, ESTABLISHED.format(host=ADSBX)), stamped(-2, odd), stamped(-2, odd)],
            [stamped(-2, odd)],
            [stamped(14, odd)],
        ]
    )
    clock = {"now_s": FIXTURE_NOW_S}
    probe = ultrafeeder(ADSBX, chatty_mlat(clock, ADSBX), docker)

    results = []
    for offset_s in (0, 15, 30):
        clock["now_s"] = FIXTURE_NOW_S + offset_s
        results.append(await probe.probe(FIXTURE_NOW_MS + offset_s * 1000))

    assert all(r.state is FeederState.UP for r in results)
    assert all(r.adsb_out is not None and r.adsb_out.connected is True for r in results)
    assert all(
        r.adsb_out is not None and r.adsb_out.since_ms == FIXTURE_NOW_MS - 60_000 for r in results
    )
    warnings = [f for e, f in transition_log.events if e == "feeder_adsb_out_unrecognised_line"]
    assert [w["line_ts_ms"] for w in warnings] == [FIXTURE_NOW_MS - 2_000, FIXTURE_NOW_MS + 14_000]
    assert all(w["line"] == odd for w in warnings)


async def test_an_unrecognised_line_alone_does_not_set_a_state() -> None:
    odd = "[readsb] BeastReduce TCP output: feed.adsbexchange.com port 30004: Something new"
    docker = docker_with_reads([[stamped(-2, odd)]])
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.adsb_out is not None and result.adsb_out.connected is None
    assert result.state is FeederState.UP


async def test_unreachable_socket_falls_back_to_mlat_and_says_so() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no socket", request=request)

    docker = DockerClient("/nope.sock", transport=httpx.MockTransport(refuse))
    probe = ultrafeeder(ADSBX, {"/" + mlat_stats_path(ADSBX, 31090): mlat_doc()}, docker)

    result = await probe.probe(FIXTURE_NOW_MS)

    assert result.state is FeederState.UP
    assert result.observability is Observability.HTTP
    assert result.adsb_out is None
    assert result.failed
    assert docker.reachable is False


# ------------------------- ultrafeeder: whole-token host and port (issue #406)

BEAST = "[readsb] BeastReduce TCP output: "


@pytest.mark.parametrize(("kind", "text"), beast_fixture())
def test_a_readsb_line_is_not_matched_by_a_colliding_host_or_port(
    kind: BeastLineKind, text: str
) -> None:
    """Every shape in the fixture names ``feed.adsbexchange.com`` and port
    30004 (or the host alone, for a DNS failure). A feed whose host or port
    merely contains, or is contained in, those is not selected by it."""
    au = text.replace(ADSBX, f"{ADSBX}.au")
    assert not beast_line_matcher(ADSBX, 30004)(au)  # host prefix of another host
    assert not beast_line_matcher("adsbexchange.com", 30004)(text)  # host suffix
    assert not beast_line_matcher("1.2.3.4", 30004)(text)  # the "(1.2.3.4)" address
    if not is_dns_failure(text):  # a DNS failure names no port: matched by host alone
        assert not beast_line_matcher(ADSBX, 3000)(text)  # port prefix
        assert not beast_line_matcher(ADSBX, 30004)(text.replace("port 30004", "port 3000"))
        assert not beast_line_matcher(ADSBX, 3000)(text.replace("port 30004", "port 300040"))


def test_the_sent_uuid_suffix_is_matched_after_the_port() -> None:
    line = f"{BEAST}Connection established: {ADSBX} (1.2.3.4) port 30004 (sent UUID)"

    assert beast_line_matcher(ADSBX, 30004)(line)
    assert not beast_line_matcher(ADSBX, 3000)(line)
    assert classify_beast_line(line) == (BeastLineKind.ESTABLISHED, None)


def test_a_parenthesised_ipv6_address_is_matched() -> None:
    established = f"{BEAST}Connection established: {ADSBX} (2001:db8::1) port 30004"
    timed_out = f"{BEAST}Connection to {ADSBX} (2001:db8::1) port 30004 timed out."

    for line in (established, timed_out):
        assert beast_line_matcher(ADSBX, 30004)(line)
        assert not beast_line_matcher(ADSBX, 3000)(line)
        assert not beast_line_matcher("2001:db8::1", 30004)(line)
        assert not beast_line_matcher("db8::1", 30004)(line)


def test_a_numeric_host_with_no_parenthesis_is_matched() -> None:
    """readsb drops the parenthesis when the resolved address is the
    configured one (net_io.c:674-680)."""
    for host in ("192.0.2.10", "2001:db8::1"):
        established = f"{BEAST}Connection established: {host} port 30004"
        closed = f"{BEAST}Remote server disconnected: {host} port 30004 (fd 12, SendQ 0, RecvQ 0)"
        lossy = (
            f"{BEAST}{host} port 30004: Bad connection, dropping data"
            " (connection lost  2.0% of data) (suppress msg for 300 s)"
        )
        for line in (established, closed, lossy):
            assert beast_line_matcher(host, 30004)(line)
            assert not beast_line_matcher(host, 3000)(line)
    assert not beast_line_matcher("2.0.2.10", 30004)(
        f"{BEAST}Connection established: 192.0.2.10 port 30004"
    )
    assert not beast_line_matcher("192.0.2.1", 30004)(
        f"{BEAST}Connection established: 192.0.2.10 port 30004"
    )
    assert not beast_line_matcher("db8::1", 30004)(
        f"{BEAST}Connection established: 2001:db8::1 port 30004"
    )


def test_a_dns_failure_is_matched_by_the_whole_host_only() -> None:
    line = DNS_FAILED.format(host=f"{ADSBX}.au")

    assert not beast_line_matcher(ADSBX, 30004)(line)
    assert beast_line_matcher(f"{ADSBX}.au", 30004)(line)


async def test_colliding_feeds_each_read_their_own_lines() -> None:
    """Four feeds whose hosts or ports contain one another. Before issue #406
    the open feed on port 30004 read the ``.au`` host's newer disconnect as its
    own, and the port-3000 feed read port 30004's lines."""
    log = [
        stamped(-900, ESTABLISHED.format(host=ADSBX)),
        stamped(-600, ESTABLISHED.format(host=ADSBX).replace("port 30004", "port 3000")),
        stamped(-60, DISCONNECTED.format(host=f"{ADSBX}.au")),
        stamped(-30, DISCONNECTED.format(host=ADSBX).replace("port 30004", "port 3000")),
    ]

    open_feed, port_3000, au, bare = [
        await ultrafeeder_on(host, port, docker_with_logs(log)).probe(FIXTURE_NOW_MS)
        for host, port in (
            (ADSBX, 30004),
            (ADSBX, 3000),
            (f"{ADSBX}.au", 30004),
            ("adsbexchange.com", 30004),
        )
    ]

    assert open_feed.state is FeederState.UP
    assert open_feed.adsb_out is not None
    assert open_feed.adsb_out.connected is True
    assert open_feed.adsb_out.since_ms == FIXTURE_NOW_MS - 900_000
    assert port_3000.state is FeederState.DOWN
    assert port_3000.adsb_out is not None
    assert port_3000.adsb_out.since_ms == FIXTURE_NOW_MS - 30_000
    assert au.state is FeederState.DOWN
    assert au.adsb_out is not None
    assert au.adsb_out.since_ms == FIXTURE_NOW_MS - 60_000
    assert bare.adsb_out is not None
    assert bare.adsb_out.connected is None


# ------------------------------------------------------------------ opensky


def opensky_lines() -> list[LogLine]:
    return [split_timestamp(line) for line in load_lines("opensky.log")]


def test_opensky_reads_the_newest_statistics_block() -> None:
    block = last_statistics_block(opensky_lines())

    assert block is not None
    assert block.online is True
    assert block.seconds_online == 86_790
    assert block.availability_pct == 99.77
    assert block.disconnections == 4
    assert block.bytes_sent == 51_588_567
    assert block.bytes_per_s == 1230.0
    assert block.logged_ms == (FIXTURE_NOW_S - 20 * 60) * 1000


def test_opensky_online_is_up_offline_is_down_stale_is_unknown() -> None:
    block = last_statistics_block(opensky_lines())
    lines = opensky_lines()
    offline_lines = [
        LogLine(line.ts_ms, line.text.replace("currently online", "currently offline"))
        for line in lines
    ]
    offline = last_statistics_block(offline_lines)

    assert block_result(block, now_ms=FIXTURE_NOW_MS).state is FeederState.UP
    assert block_result(offline, now_ms=FIXTURE_NOW_MS).state is FeederState.DOWN
    assert block is not None and block.logged_ms is not None
    stale = block_result(block, now_ms=block.logged_ms + STALE_AFTER_MS + 1)
    assert stale.state is FeederState.UNKNOWN
    assert block_result(None, now_ms=FIXTURE_NOW_MS).state is FeederState.UNKNOWN


async def test_opensky_without_a_socket_is_unknown_and_unobservable_never_down() -> None:
    result = await OpenSkyLogsProbe("opensky", container="opensky", docker=None).probe(
        FIXTURE_NOW_MS
    )

    assert result.state is FeederState.UNKNOWN
    assert result.observability is Observability.NONE
    assert not result.failed


async def test_opensky_probe_reads_logs_through_the_socket() -> None:
    docker = docker_with_logs(load_lines("opensky.log"))
    result = await OpenSkyLogsProbe("opensky", container="opensky", docker=docker).probe(
        FIXTURE_NOW_MS
    )

    assert result.state is FeederState.UP
    assert result.observability is Observability.DOCKER
    assert result.metrics["availability_pct"] == 99.77


# ------------------------------------------- opensky: data actually sent (#290)

_BLOCK_MS = (FIXTURE_NOW_S - 20 * 60) * 1000


def sent_block(bytes_sent: int | None, *, at_ms: int, online: bool = True) -> StatisticsBlock:
    return StatisticsBlock(logged_ms=at_ms, online=online, bytes_sent=bytes_sent)


def test_opensky_online_with_bytes_standing_still_is_not_sending() -> None:
    previous = sent_block(51_588_567, at_ms=_BLOCK_MS - 600_000)
    block = sent_block(51_588_567, at_ms=_BLOCK_MS)

    result = block_result(block, now_ms=FIXTURE_NOW_MS, previous=previous)

    # The feeder's own state is untouched: the overlay says the rest.
    assert result.state is FeederState.UP
    assert result.not_sending is NotSendingReason.NO_DATA_SENT
    assert result.last_data_sent_ms is None


def test_opensky_bytes_that_grew_or_reset_or_have_no_baseline_prove_nothing() -> None:
    previous = sent_block(51_234_567, at_ms=_BLOCK_MS - 600_000)

    def judge(block: StatisticsBlock, baseline: StatisticsBlock | None = previous) -> object:
        return block_result(block, now_ms=FIXTURE_NOW_MS, previous=baseline).not_sending

    assert judge(sent_block(51_588_567, at_ms=_BLOCK_MS)) is None  # grew
    assert judge(sent_block(1_000, at_ms=_BLOCK_MS)) is None  # feeder restarted
    assert judge(sent_block(51_234_567, at_ms=_BLOCK_MS), None) is None  # no baseline
    assert judge(sent_block(None, at_ms=_BLOCK_MS)) is None  # count not parsed
    assert judge(previous) is None  # the same block again
    # Two blocks under five minutes apart are too close to call.
    close = sent_block(51_234_567, at_ms=_BLOCK_MS - 600_000 + MIN_IDLE_GAP_MS - 1)
    assert judge(close) is None
    exactly = sent_block(51_234_567, at_ms=_BLOCK_MS - 600_000 + MIN_IDLE_GAP_MS)
    assert judge(exactly) is NotSendingReason.NO_DATA_SENT
    grew = block_result(
        sent_block(51_588_567, at_ms=_BLOCK_MS), now_ms=FIXTURE_NOW_MS, previous=previous
    )
    assert grew.last_data_sent_ms == _BLOCK_MS


def test_opensky_offline_with_bytes_standing_still_is_down_not_an_overlay() -> None:
    previous = sent_block(5, at_ms=_BLOCK_MS - 600_000, online=False)
    result = block_result(
        sent_block(5, at_ms=_BLOCK_MS, online=False), now_ms=FIXTURE_NOW_MS, previous=previous
    )

    assert result.state is FeederState.DOWN
    assert result.not_sending is None


async def test_opensky_probe_compares_with_the_previous_different_block() -> None:
    lines = load_lines("opensky.log")
    logs = {"lines": lines[:5]}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            return httpx.Response(200, content=framed_log(logs["lines"]))
        return httpx.Response(200, text="OK")

    docker = DockerClient("/var/run/docker.sock", transport=httpx.MockTransport(handle))
    probe = OpenSkyLogsProbe("opensky", container="opensky", docker=docker)

    first = await probe.probe(FIXTURE_NOW_MS)
    # The same block re-read is not a second report.
    again = await probe.probe(FIXTURE_NOW_MS)
    # A newer block whose cumulative count did not move.
    logs["lines"] = [*lines[:6], *(line.replace("51588567", "51234567") for line in lines[6:])]
    stalled = await probe.probe(FIXTURE_NOW_MS)
    # And one that moved again.
    logs["lines"] = [
        *lines[6:],
        *(
            line.replace("13:53:20", "14:03:20").replace("51588567", "51600000")
            for line in lines[6:]
        ),
    ]
    resumed = await probe.probe(FIXTURE_NOW_MS)

    assert first.not_sending is None
    assert again.not_sending is None
    assert stalled.not_sending is NotSendingReason.NO_DATA_SENT
    assert resumed.not_sending is None
