"""Observation adapters: USB sysfs scan, readsb ``stats.json``, ``docker inspect``.

Every adapter turns expected failures (missing files, HTTP errors, timeouts,
malformed documents, an unreachable Docker daemon) into data; none of them raise
for those. The I/O primitives (HTTP fetch, subprocess run) are injected.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from sdr_watchdog.config import Config

# --- USB / sysfs -------------------------------------------------------------


@dataclass(frozen=True)
class UsbDevice:
    sysfs: str
    busnum: int | None
    devnum: int | None

    def label(self) -> str:
        bus = "???" if self.busnum is None else f"{self.busnum:03d}"
        dev = "???" if self.devnum is None else f"{self.devnum:03d}"
        return f"{bus}/{dev}@{self.sysfs}"


@dataclass(frozen=True)
class DongleObs:
    matches: tuple[UsbDevice, ...]

    @property
    def status(self) -> Literal["absent", "present", "ambiguous"]:
        if not self.matches:
            return "absent"
        if len(self.matches) == 1:
            return "present"
        return "ambiguous"


def _read_attr(directory: Path, name: str) -> str | None:
    try:
        return (directory / name).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None


def _read_int(directory: Path, name: str) -> int | None:
    text = _read_attr(directory, name)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def scan_usb(sysfs_root: str, vid: str, pid: str, serial: str) -> DongleObs:
    """Find USB devices matching VID/PID (and serial, if set) — never by port path."""
    devices_dir = Path(sysfs_root) / "bus" / "usb" / "devices"
    try:
        names = sorted(entry.name for entry in os.scandir(devices_dir))
    except OSError:
        return DongleObs(matches=())
    matches: list[UsbDevice] = []
    for name in names:
        directory = devices_dir / name
        vendor = _read_attr(directory, "idVendor")
        if vendor is None or vendor.lower() != vid:
            continue  # interfaces (``1-1:1.0``) have no idVendor
        product = _read_attr(directory, "idProduct")
        if product is None or product.lower() != pid:
            continue
        if serial and _read_attr(directory, "serial") != serial:
            continue
        matches.append(
            UsbDevice(
                sysfs=name,
                busnum=_read_int(directory, "busnum"),
                devnum=_read_int(directory, "devnum"),
            )
        )
    return DongleObs(matches=tuple(matches))


# --- decoder stats.json ------------------------------------------------------

HttpFetch = Callable[[str, float], bytes]
"""``fetch(url, timeout_s) -> body``; raises on any HTTP or transport failure."""

MAX_STATS_BYTES = 1 << 20


@dataclass(frozen=True)
class StatsDoc:
    now: float
    samples_processed: float


@dataclass(frozen=True)
class StatsObs:
    doc: StatsDoc | None
    error: str | None = None


class _NoRedirect(HTTPRedirectHandler):
    """Refuse redirects: a 3xx surfaces as an ``HTTPError`` (a fetch error, no advance)."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def urllib_fetch(url: str, timeout_s: float) -> bytes:
    """Real HTTP GET; ignores proxy environment variables (the decoder is local)."""
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    request = Request(url, headers={"User-Agent": "flightsite-sdr-watchdog"})  # noqa: S310
    with opener.open(request, timeout=timeout_s) as response:
        body: bytes = response.read(MAX_STATS_BYTES + 1)
    if len(body) > MAX_STATS_BYTES:
        raise ValueError("stats document too large")
    return body


def _number(value: Any) -> float | None:
    """A finite float, or None; raises OverflowError for an int too large for a float."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def parse_stats(body: bytes) -> StatsObs:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return StatsObs(doc=None, error="malformed")  # RecursionError: absurdly deep JSON
    if not isinstance(data, dict):
        return StatsObs(doc=None, error="malformed")
    total = data.get("total")
    local = total.get("local") if isinstance(total, dict) else None
    try:
        now = _number(data.get("now"))
        samples = _number(local.get("samples_processed")) if isinstance(local, dict) else None
    except OverflowError:
        return StatsObs(doc=None, error="malformed")
    if now is None or samples is None:
        return StatsObs(doc=None, error="missing_keys")
    return StatsObs(doc=StatsDoc(now=now, samples_processed=samples))


def fetch_stats(fetch: HttpFetch, url: str, timeout_s: float) -> StatsObs:
    try:
        body = fetch(url, timeout_s)
    except TimeoutError:
        return StatsObs(doc=None, error="timeout")
    except Exception as exc:  # any transport/HTTP failure is "no advance"
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            return StatsObs(doc=None, error="timeout")  # urllib wraps socket timeouts
        code = getattr(exc, "code", None)
        if isinstance(code, int):
            return StatsObs(doc=None, error=f"http_{code}")
        return StatsObs(doc=None, error=f"fetch_failed:{type(exc).__name__}")
    return parse_stats(body)


# --- docker inspect ----------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], float], RunResult]
"""``run(argv, timeout_s)``; may raise OSError or subprocess.TimeoutExpired."""

INSPECT_TIMEOUT_S = 10.0


def subprocess_run(argv: list[str], timeout_s: float) -> RunResult:
    """Real runner: argv only (never a shell), stdin closed, output captured."""
    completed = subprocess.run(  # noqa: S603
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )
    return RunResult(
        returncode=completed.returncode,
        stdout=completed.stdout.decode("utf-8", errors="replace"),
        stderr=completed.stderr.decode("utf-8", errors="replace"),
    )


@dataclass(frozen=True)
class ContainerState:
    exists: bool
    running: bool = False
    started_at: str | None = None
    health: str | None = None
    paused: bool = False
    restarting: bool = False

    def summary(self) -> str:
        """One word for logs: paused/restarting, the health status, else running/stopped/missing."""
        if not self.exists:
            return "missing"
        if not self.running:
            return "stopped"
        if self.paused:
            return "paused"
        if self.restarting:
            return "restarting"
        return self.health or "running"


class DockerUnreachableError(Exception):
    pass


_MISSING_MARKERS = ("No such object", "No such container")


def inspect_container(run: Runner, docker: str, name: str) -> ContainerState:
    """Inspect one container; raise :class:`DockerUnreachableError` if Docker is not usable."""
    # ``--type container``: a same-named image or volume reads as missing, not as an
    # unusable Docker.
    argv = [docker, "inspect", "--type", "container", "--format", "{{json .State}}", name]
    try:
        result = run(argv, INSPECT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DockerUnreachableError(type(exc).__name__) from exc
    if result.returncode != 0:
        if any(marker in result.stderr for marker in _MISSING_MARKERS):
            return ContainerState(exists=False)
        raise DockerUnreachableError(f"rc={result.returncode}")
    try:
        state = json.loads(result.stdout)
    except ValueError as exc:
        raise DockerUnreachableError("malformed inspect output") from exc
    if not isinstance(state, dict) or not isinstance(state.get("Running"), bool):
        raise DockerUnreachableError("malformed inspect output")
    started = state.get("StartedAt")
    health_obj = state.get("Health")
    health = health_obj.get("Status") if isinstance(health_obj, dict) else None
    return ContainerState(
        exists=True,
        running=state["Running"],
        started_at=started if isinstance(started, str) else None,
        health=health if isinstance(health, str) and health else None,
        # A paused container still reports Running=true; restarting too (Docker's own
        # restart policy is cycling it). Absent or non-bool reads as false.
        paused=state.get("Paused") is True,
        restarting=state.get("Restarting") is True,
    )


@dataclass(frozen=True)
class DockerObs:
    reachable: bool
    decoder: ContainerState | None = None
    # None = that feeder could not be inspected this tick (health "unknown").
    feeders: dict[str, ContainerState | None] = field(default_factory=dict)


def observe_docker(run: Runner, cfg: Config) -> DockerObs:
    """Inspect the decoder first; only a decoder failure makes Docker unreachable.

    A feeder that cannot be inspected is recorded as ``None`` (unknown) and does not
    stop decoder action: feeders are observed only (design §3).
    """
    try:
        decoder = inspect_container(run, cfg.docker, cfg.decoder_container)
    except DockerUnreachableError:
        return DockerObs(reachable=False)
    feeders: dict[str, ContainerState | None] = {}
    for name in cfg.feeder_containers:
        try:
            feeders[name] = inspect_container(run, cfg.docker, name)
        except DockerUnreachableError:
            feeders[name] = None
    return DockerObs(reachable=True, decoder=decoder, feeders=feeders)


# --- one tick's observation --------------------------------------------------


@dataclass(frozen=True)
class Observation:
    dongle: DongleObs
    stats: StatsObs
    docker: DockerObs


@dataclass(frozen=True)
class Observer:
    """Bundles the injected primitives so the main loop can observe in one call."""

    cfg: Config
    fetch: HttpFetch
    run: Runner

    def observe(self) -> Observation:
        cfg = self.cfg
        return Observation(
            dongle=scan_usb(cfg.sysfs_root, cfg.usb_vid, cfg.usb_pid, cfg.usb_serial),
            stats=fetch_stats(self.fetch, cfg.stats_url, float(cfg.http_timeout_s)),
            docker=observe_docker(self.run, cfg),
        )
