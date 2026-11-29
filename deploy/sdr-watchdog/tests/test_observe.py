from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from sdr_watchdog.act import restart_container
from sdr_watchdog.config import Config
from sdr_watchdog.observe import (
    INSPECT_FORMAT,
    ContainerState,
    DockerUnreachableError,
    RunResult,
    UsbDevice,
    fetch_stats,
    inspect_containers,
    observe_docker,
    parse_stats,
    scan_usb,
    urllib_fetch,
)
from tests.fakes import FakeContainer, FakeDocker, FakeSysfs

REAL_SAMPLE = {
    "now": 1795872025.0,
    "total": {
        "messages": 764974,
        "local": {"samples_processed": 6691618816, "samples_dropped": 0, "modes": 1},
    },
    "last1min": {"messages": 12},
}

# --- sysfs -------------------------------------------------------------------


def test_scan_matches_by_vid_pid_and_ignores_hubs_and_interfaces(tmp_path: Path) -> None:
    sysfs = FakeSysfs(tmp_path)
    sysfs.plug("1-1", busnum=1, devnum=16)
    obs = scan_usb(str(tmp_path), "0bda", "2838", "")
    assert obs.status == "present"
    assert obs.matches == (UsbDevice("1-1", 1, 16),)


def test_scan_is_case_insensitive_on_ids(tmp_path: Path) -> None:
    sysfs = FakeSysfs(tmp_path)
    sysfs.plug("1-1.2", vid="0BDA", pid="2838")
    assert scan_usb(str(tmp_path), "0bda", "2838", "").status == "present"


def test_scan_absent_and_missing_root(tmp_path: Path) -> None:
    FakeSysfs(tmp_path / "a")
    assert scan_usb(str(tmp_path / "a"), "0bda", "2838", "").status == "absent"
    assert scan_usb(str(tmp_path / "nowhere"), "0bda", "2838", "").status == "absent"


def test_scan_ambiguous_without_serial_and_resolved_with_serial(tmp_path: Path) -> None:
    sysfs = FakeSysfs(tmp_path)
    sysfs.plug("1-1", devnum=2, serial="AAA")
    sysfs.plug("1-2", devnum=3)  # no serial file at all
    assert scan_usb(str(tmp_path), "0bda", "2838", "").status == "ambiguous"
    picked = scan_usb(str(tmp_path), "0bda", "2838", "AAA")
    assert picked.matches == (UsbDevice("1-1", 1, 2),)


def test_scan_tolerates_missing_bus_and_dev_numbers(tmp_path: Path) -> None:
    sysfs = FakeSysfs(tmp_path)
    sysfs.plug("1-1")
    (sysfs.devices / "1-1" / "devnum").write_text("garbage\n")
    (sysfs.devices / "1-1" / "busnum").unlink()
    assert scan_usb(str(tmp_path), "0bda", "2838", "").matches == (UsbDevice("1-1", None, None),)
    assert UsbDevice("1-1", None, None).label() == "???/???@1-1"


# --- stats.json --------------------------------------------------------------


def test_parse_real_sample() -> None:
    obs = parse_stats(json.dumps(REAL_SAMPLE).encode())
    assert obs.error is None
    assert obs.doc is not None
    assert obs.doc.now == 1795872025.0
    assert obs.doc.samples_processed == 6691618816


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "malformed"),
        (b"{nope", "malformed"),
        (b"[1, 2]", "malformed"),
        (b"\xff\xfe", "malformed"),
        (b'{"now": 1}', "missing_keys"),
        (b'{"now": 1, "total": {"local": {}}}', "missing_keys"),
        (b'{"now": "1", "total": {"local": {"samples_processed": 1}}}', "missing_keys"),
        (b'{"now": true, "total": {"local": {"samples_processed": 1}}}', "missing_keys"),
        (b'{"now": NaN, "total": {"local": {"samples_processed": 1}}}', "missing_keys"),
        # An int too large for a float (OverflowError) and absurdly deep nesting
        # (RecursionError) are malformed, not a crash.
        (
            b'{"now": 1' + b"0" * 400 + b', "total": {"local": {"samples_processed": 1}}}',
            "malformed",
        ),
        (
            b'{"now": 1, "total": {"local": {"samples_processed": 1' + b"0" * 400 + b"}}}",
            "malformed",
        ),
        (b"[" * 200_000 + b"]" * 200_000, "malformed"),
        (b'{"a":' * 200_000 + b"1" + b"}" * 200_000, "malformed"),
    ],
)
def test_parse_bad_documents(body: bytes, error: str) -> None:
    obs = parse_stats(body)
    assert obs.doc is None
    assert obs.error == error


def test_fetch_errors_become_no_document() -> None:
    import urllib.error

    def raise_(exc: BaseException) -> object:
        def fetch(_url: str, _timeout: float) -> bytes:
            raise exc

        return fetch

    cases: list[tuple[BaseException, str]] = [
        (urllib.error.HTTPError("u", 404, "nf", hdrs=None, fp=None), "http_404"),  # type: ignore[arg-type]
        (TimeoutError(), "timeout"),
        (urllib.error.URLError(TimeoutError()), "timeout"),
        (urllib.error.URLError(ConnectionRefusedError()), "fetch_failed:URLError"),
        (ValueError("too large"), "fetch_failed:ValueError"),
    ]
    for exc, error in cases:
        obs = fetch_stats(raise_(exc), "http://x", 3.0)  # type: ignore[arg-type]
        assert (obs.doc, obs.error) == (None, error)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/stats.json")
            self.end_headers()
            return
        body = json.dumps(REAL_SAMPLE).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def stats_server() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_urllib_fetch_reads_a_document(stats_server: str) -> None:
    obs = fetch_stats(urllib_fetch, f"{stats_server}/stats.json", 3.0)
    assert obs.error is None
    assert obs.doc is not None


def test_urllib_fetch_does_not_follow_redirects(stats_server: str) -> None:
    obs = fetch_stats(urllib_fetch, f"{stats_server}/redirect", 3.0)
    assert (obs.doc, obs.error) == (None, "http_302")


def test_fetch_passes_url_and_timeout() -> None:
    seen: list[tuple[str, float]] = []

    def fetch(url: str, timeout: float) -> bytes:
        seen.append((url, timeout))
        return json.dumps(REAL_SAMPLE).encode()

    assert fetch_stats(fetch, "http://127.0.0.1:8080/data/stats.json", 3.0).doc is not None
    assert seen == [("http://127.0.0.1:8080/data/stats.json", 3.0)]


# --- docker inspect / restart -------------------------------------------------


ALL = ("ultrafeeder", "piaware", "fr24", "opensky")
INSPECT_ARGV = ["/usr/bin/docker", "inspect", "--type", "container", "--format", INSPECT_FORMAT]


def test_inspect_running_container_with_health() -> None:
    docker = FakeDocker(containers={"ultrafeeder": FakeContainer(health="healthy")})
    states = inspect_containers(docker, "/usr/bin/docker", ("ultrafeeder",))
    assert states == {
        "ultrafeeder": ContainerState(
            exists=True, running=True, started_at="2026-11-27T10:00:00.000000000Z", health="healthy"
        )
    }
    assert docker.calls == [[*INSPECT_ARGV, "ultrafeeder"]]


@pytest.mark.parametrize(
    ("paused", "restarting", "summary"),
    [(True, False, "paused"), (False, True, "restarting"), (False, False, "running")],
)
def test_inspect_reads_paused_and_restarting(paused: bool, restarting: bool, summary: str) -> None:
    docker = FakeDocker(
        containers={"ultrafeeder": FakeContainer(paused=paused, restarting=restarting)}
    )
    state = inspect_containers(docker, "/usr/bin/docker", ("ultrafeeder",))["ultrafeeder"]
    assert state is not None
    assert (state.running, state.paused, state.restarting) == (True, paused, restarting)
    assert state.summary() == summary


def test_inspect_without_paused_or_restarting_keys_reads_false() -> None:
    def run(argv: list[str], timeout: float) -> RunResult:
        return RunResult(0, '/x 0a1b2c3d4e5f {"Running": true, "StartedAt": "x"}\n', "")

    state = inspect_containers(run, "/d", ("x",))["x"]
    assert state is not None
    assert (state.paused, state.restarting) == (False, False)


def test_one_inspect_process_for_the_decoder_and_every_feeder() -> None:
    # Issue #295: one `docker inspect` per tick instead of one per container.
    docker = FakeDocker(containers={n: FakeContainer() for n in ALL})
    obs = observe_docker(docker, Config())
    assert docker.calls == [[*INSPECT_ARGV, *ALL]]
    assert obs.reachable is True
    assert set(obs.feeders) == {"piaware", "fr24", "opensky"}


def test_partial_output_reads_found_and_missing_names_apart() -> None:
    # Docker 29 prints the containers it found and exits 1, naming each missing one.
    docker = FakeDocker(containers={n: FakeContainer() for n in ("ultrafeeder", "fr24")})
    states = inspect_containers(docker, "/usr/bin/docker", ALL)
    assert states["ultrafeeder"] is not None
    assert states["ultrafeeder"].running is True
    assert states["fr24"] is not None
    assert states["fr24"].running is True
    assert states["piaware"] == ContainerState(exists=False)
    assert states["opensky"] == ContainerState(exists=False)


def test_real_docker_29_partial_output_is_parsed() -> None:
    # Captured from Docker 29.9.3 on 2026-11-29 with INSPECT_FORMAT (slice 105 review):
    # one running container, one missing name, one created container.
    stdout = (
        "/sdrwd-t105-a 4b4d36a1291ffb630f903b1102206eec8ab66225bcb9c6d7c7d36b77dfc678b3 "
        '{"Dead":false,"Error":"","ExitCode":0,"FinishedAt":"0001-01-01T00:00:00Z",'
        '"OOMKilled":false,"Paused":false,"Pid":473,"Restarting":false,"Running":true,'
        '"StartedAt":"2026-11-29T05:28:26.052067389Z","Status":"running"}\n'
        "/sdrwd-t105-b 81d3b0e379855ab7cf9bdb9a38dea44c5c281948880e55d21880ac9b5d9a8bbe "
        '{"Dead":false,"Error":"","ExitCode":0,"FinishedAt":"0001-01-01T00:00:00Z",'
        '"OOMKilled":false,"Paused":false,"Pid":0,"Restarting":false,"Running":false,'
        '"StartedAt":"0001-01-01T00:00:00Z","Status":"created"}\n'
    )
    stderr = "Error response from daemon: No such container: nosuch1\n"

    def run(argv: list[str], timeout: float) -> RunResult:
        return RunResult(1, stdout, stderr)

    states = inspect_containers(run, "/d", ("sdrwd-t105-a", "nosuch1", "sdrwd-t105-b"))
    a, b = states["sdrwd-t105-a"], states["sdrwd-t105-b"]
    assert a is not None and a.running and a.started_at == "2026-11-29T05:28:26.052067389Z"
    assert b is not None and b.exists and not b.running
    assert states["nosuch1"] == ContainerState(exists=False)
    # The same output, asked for by id prefix (`docker ps` shows 12 hex digits).
    by_id = inspect_containers(run, "/d", ("4b4d36a1291f",))
    assert by_id["4b4d36a1291f"] == a


def test_a_hex_looking_name_is_never_matched_as_an_id_prefix() -> None:
    # Review regression: decoder named `cafe` is gone; Docker resolves `cafe` as an id
    # prefix of an unrelated container. That must not read as the decoder.
    docker = FakeDocker(containers={"other": FakeContainer(cid="cafe" + "0" * 60)})
    states = inspect_containers(docker, "/usr/bin/docker", ("cafe",))
    assert states == {"cafe": None}


def test_an_ambiguous_id_prefix_matches_nothing() -> None:
    prefix = "abcdef012345"
    stdout = (
        f'/one {prefix}{"1" * 52} {{"Running": true, "StartedAt": "x"}}\n'
        f'/two {prefix}{"2" * 52} {{"Running": true, "StartedAt": "y"}}\n'
    )

    def run(argv: list[str], timeout: float) -> RunResult:
        return RunResult(0, stdout, "")

    assert inspect_containers(run, "/d", (prefix,)) == {prefix: None}


def test_a_decoder_by_id_also_listed_as_a_feeder_by_name_is_one_container() -> None:
    # Docker prints the container once per argument; both lines carry the same id.
    docker = FakeDocker(containers={"ultrafeeder": FakeContainer()})
    ref = docker.cid("ultrafeeder")[:12]
    obs = observe_docker(docker, Config(decoder_container=ref, feeder_containers=("ultrafeeder",)))
    assert obs.reachable is True
    assert obs.decoder is not None and obs.decoder.running
    assert obs.feeders["ultrafeeder"] is not None


def test_missing_marker_matches_the_whole_name_only() -> None:
    def run(argv: list[str], timeout: float) -> RunResult:
        return RunResult(1, "", "Error: No such object: fr24x\n")

    states = inspect_containers(run, "/d", ("fr24", "fr24x"))
    assert states == {"fr24": None, "fr24x": ContainerState(exists=False)}


def test_missing_container() -> None:
    docker = FakeDocker()
    assert inspect_containers(docker, "/usr/bin/docker", ("ultrafeeder",)) == {
        "ultrafeeder": ContainerState(exists=False)
    }


def test_a_same_named_image_or_volume_is_missing_not_docker_unreachable() -> None:
    # The inspect is typed (``--type container``): an image of that name is not read.
    docker = FakeDocker(images={"ultrafeeder"})
    obs = observe_docker(docker, Config(feeder_containers=()))
    assert obs.reachable is True
    assert obs.decoder == ContainerState(exists=False)
    assert docker.calls[0][2:4] == ["--type", "container"]


@pytest.mark.parametrize("mode", ["timeout", "no_binary"])
def test_inspect_that_cannot_run_raises_unreachable(mode: str) -> None:
    docker = FakeDocker(containers={"ultrafeeder": FakeContainer()}, mode=mode)  # type: ignore[arg-type]
    with pytest.raises(DockerUnreachableError):
        inspect_containers(docker, "/usr/bin/docker", ("ultrafeeder",))


@pytest.mark.parametrize("mode", ["unreachable", "timeout", "no_binary", "garbage"])
def test_observe_docker_unreachable(mode: str) -> None:
    docker = FakeDocker(containers={n: FakeContainer() for n in ALL}, mode=mode)  # type: ignore[arg-type]
    obs = observe_docker(docker, Config())
    assert obs.reachable is False
    assert len(docker.calls) == 1


def test_inspect_uses_a_ten_second_timeout() -> None:
    seen: list[float] = []

    def run(argv: list[str], timeout: float) -> RunResult:
        seen.append(timeout)
        return RunResult(0, '/x 0a1b2c3d4e5f {"Running": false, "StartedAt": "x"}\n', "")

    state = inspect_containers(run, "/d", ("x",))["x"]
    assert state is not None
    assert state.running is False
    assert seen == [10.0]


def test_a_feeder_inspect_failure_is_unknown_not_docker_unreachable() -> None:
    docker = FakeDocker(containers={n: FakeContainer() for n in ALL}, broken={"fr24"})
    obs = observe_docker(docker, Config())
    assert obs.reachable is True
    assert obs.decoder is not None
    assert obs.decoder.running is True
    assert obs.feeders["fr24"] is None
    piaware = obs.feeders["piaware"]
    assert piaware is not None
    assert piaware.running is True


def test_a_decoder_inspect_failure_is_docker_unreachable() -> None:
    docker = FakeDocker(
        containers={n: FakeContainer() for n in ("ultrafeeder", "piaware")},
        broken={"ultrafeeder"},
    )
    assert observe_docker(docker, Config()).reachable is False


def test_a_decoder_also_listed_as_a_feeder_is_inspected_once() -> None:
    docker = FakeDocker(containers={n: FakeContainer() for n in ("ultrafeeder", "fr24")})
    obs = observe_docker(docker, Config(feeder_containers=("ultrafeeder", "fr24")))
    assert docker.calls == [[*INSPECT_ARGV, "ultrafeeder", "fr24"]]
    assert set(obs.feeders) == {"ultrafeeder", "fr24"}


def test_restart_argv_and_timeout() -> None:
    seen: list[tuple[list[str], float]] = []

    def run(argv: list[str], timeout: float) -> RunResult:
        seen.append((argv, timeout))
        return RunResult(0, "ultrafeeder\n", "")

    outcome = restart_container(run, "/usr/bin/docker", "ultrafeeder", 60.0)
    assert outcome.ok
    assert seen == [(["/usr/bin/docker", "restart", "-t", "20", "ultrafeeder"], 60.0)]


def test_restart_timeout_and_missing_binary_are_failures() -> None:
    def timeout(argv: list[str], t: float) -> RunResult:
        raise subprocess.TimeoutExpired(argv, t)

    def missing(argv: list[str], t: float) -> RunResult:
        raise FileNotFoundError(2, "No such file", argv[0])

    assert restart_container(timeout, "/d", "x", 60.0).ok is False
    out = restart_container(missing, "/d", "x", 60.0)
    assert (out.ok, out.rc) == (False, -1)
