"""Fakes for every injected adapter: clock, sysfs tree, stats.json, docker CLI, logger."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import subprocess
import urllib.error
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from sdr_watchdog.act import Deps, TickResult, Watchdog
from sdr_watchdog.config import Config
from sdr_watchdog.logfmt import Logger
from sdr_watchdog.observe import INSPECT_FORMAT, Observer, RunResult
from sdr_watchdog.state import ArmStore, StateStore

BOOT_A = "11111111-2222-3333-4444-555555555555"
BOOT_B = "99999999-8888-7777-6666-555555555555"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _interface(device: str) -> str:
    # Real interface entries are ``1-1:1.0``; ``:`` is not a legal file name on Windows.
    return f"{device}{'#' if os.name == 'nt' else ':'}1.0"


class FakeSysfs:
    """A ``$SDRWD_SYSFS_ROOT`` tree: ``bus/usb/devices/{usb1,1-1,1-1:1.0,...}``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.devices = root / "bus" / "usb" / "devices"
        self.devices.mkdir(parents=True)
        self._write("usb1", {"idVendor": "1d6b", "idProduct": "0002", "busnum": "1", "devnum": "1"})

    def _write(self, name: str, attrs: dict[str, str]) -> None:
        directory = self.devices / name
        directory.mkdir(exist_ok=True)
        for key, value in attrs.items():
            (directory / key).write_text(value + "\n", encoding="ascii")

    def plug(
        self,
        name: str = "1-1",
        *,
        busnum: int = 1,
        devnum: int = 2,
        vid: str = "0bda",
        pid: str = "2838",
        serial: str | None = None,
    ) -> None:
        self.unplug(name)
        attrs = {"idVendor": vid, "idProduct": pid, "busnum": str(busnum), "devnum": str(devnum)}
        if serial is not None:
            attrs["serial"] = serial
        self._write(name, attrs)
        # The interface directory has no idVendor and must never match.
        self._write(_interface(name), {"bInterfaceNumber": "00"})

    def unplug(self, name: str = "1-1") -> None:
        for entry in (self.devices / name, self.devices / _interface(name)):
            if entry.exists():
                for child in entry.iterdir():
                    child.unlink()
                entry.rmdir()


StatsMode = Literal["ok", "404", "timeout", "malformed", "missing_keys", "refused"]


class FakeStats:
    """readsb ``stats.json``: rewritten every ``period`` s (10) of fake time; samples
    advance while alive."""

    SAMPLES_PER_10S = 24_000_000

    def __init__(self, clock: FakeClock, period: float = 10.0) -> None:
        self.clock = clock
        self.period = period
        self.now_offset = 0.0  # a wall-clock step in readsb's `now` (NTP after boot)
        self.alive = True
        self.mode: StatsMode = "ok"
        self.messages_flat = False
        self._samples = 6_691_618_816
        self._messages = 764_974
        self._last_slot: int | None = None
        self.calls = 0
        self.frozen: bytes | None = None

    def _slot(self) -> int:
        return math.floor(self.clock.now / self.period)

    def document(self) -> dict[str, object]:
        slot = self._slot()
        if self._last_slot is None:
            self._last_slot = slot
        elif slot > self._last_slot:
            steps = slot - self._last_slot
            if self.alive:
                self._samples += steps * self.SAMPLES_PER_10S
                if not self.messages_flat:
                    self._messages += steps * 500
            self._last_slot = slot
        return {
            "now": 1795872000.0 + slot * self.period + self.now_offset,
            "total": {
                "messages": self._messages,
                "local": {"samples_processed": self._samples, "samples_dropped": 0},
            },
        }

    def reset_counters(self) -> None:
        """A restarted readsb starts counting from zero."""
        self._samples = 1000
        self._messages = 0

    def __call__(self, url: str, timeout_s: float) -> bytes:
        self.calls += 1
        if self.mode == "404":
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
        if self.mode == "timeout":
            raise TimeoutError("timed out")
        if self.mode == "refused":
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        if self.mode == "malformed":
            return b"{not json"
        if self.frozen is not None:
            return self.frozen
        if self.mode == "missing_keys":
            return json.dumps({"now": 1.0, "total": {"messages": 3}}).encode()
        return json.dumps(self.document()).encode()


@dataclass
class FakeContainer:
    running: bool = True
    started_at: str = "2026-11-27T10:00:00.000000000Z"
    health: str | None = None
    paused: bool = False
    restarting: bool = False
    cid: str | None = None  # the container id; None = derived from its name


def container_id(name: str) -> str:
    """A fake 64-hex-digit container id, stable per name."""
    return hashlib.sha256(name.encode()).hexdigest()


DockerMode = Literal["ok", "unreachable", "timeout", "no_binary", "garbage"]
# "ok": restart stops and starts the container; "stop_only": it stops the container
# and the CLI times out without the daemon ever starting it (issue #296);
# "stop_fail": it stops the container and the daemon answers with an error.
RestartMode = Literal["ok", "stop_only", "stop_fail"]


@dataclass
class FakeDocker:
    containers: dict[str, FakeContainer] = field(default_factory=dict)
    mode: DockerMode = "ok"
    restart_rc: int = 0
    restart_stderr: str = ""
    restart_mode: RestartMode = "ok"
    start_rc: int = 0
    starts: list[str] = field(default_factory=list)
    calls: list[list[str]] = field(default_factory=list)
    broken: set[str] = field(default_factory=set)  # names whose inspect output is garbage
    images: set[str] = field(default_factory=set)  # image/volume names (not containers)
    restarts: list[str] = field(default_factory=list)
    on_restart: list[object] = field(default_factory=list)
    clock: FakeClock | None = None  # advanced by restart_duration during a restart
    restart_duration: float = 0.0
    _restart_count: int = 0

    def __call__(self, argv: list[str], timeout_s: float) -> RunResult:
        self.calls.append(list(argv))
        if self.mode == "no_binary":
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        if self.mode == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout_s)
        if self.mode == "unreachable":
            return RunResult(
                1,
                "",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                "Is the docker daemon running?\n",
            )
        verb, name = argv[1], argv[-1]
        if verb == "inspect":
            return self._inspect(argv)
        if verb == "restart":
            assert argv[2:4] == ["-t", "20"]
            self.restarts.append(name)
            if self.clock is not None:
                self.clock.advance(self.restart_duration)
            if self.restart_mode == "stop_only":
                found = self.lookup(name)
                assert found is not None
                found[1].running = False
                raise subprocess.TimeoutExpired(argv, timeout_s)
            if self.restart_mode == "stop_fail":
                found = self.lookup(name)
                assert found is not None
                found[1].running = False
                return RunResult(1, "", "Error response from daemon: cannot start\n")
            if self.restart_rc != 0:
                return RunResult(self.restart_rc, "", self.restart_stderr)
            self._start(name)
            for hook in self.on_restart:
                assert callable(hook)
                hook()
            return RunResult(0, name + "\n", "")
        if verb == "start":
            assert len(argv) == 3
            self.starts.append(name)
            if self.start_rc != 0:
                return RunResult(self.start_rc, "", "Error response from daemon: boom\n")
            self._start(name)
            return RunResult(0, name + "\n", "")
        raise AssertionError(f"unexpected docker argv {argv}")

    def lookup(self, ref: str) -> tuple[str, FakeContainer] | None:
        """Resolve like Docker: a name first, then a unique id prefix."""
        if ref in self.containers:
            return ref, self.containers[ref]
        hits = [(n, c) for n, c in self.containers.items() if self.cid(n).startswith(ref)]
        return hits[0] if len(hits) == 1 else None

    def cid(self, name: str) -> str:
        c = self.containers.get(name)
        return c.cid if c is not None and c.cid is not None else container_id(name)

    def _start(self, name: str) -> None:
        self._restart_count += 1
        found = self.lookup(name)
        assert found is not None
        c = found[1]
        c.running = True
        c.started_at = f"2026-11-28T12:{self._restart_count:02d}:00.000000000Z"

    def _inspect(self, argv: list[str]) -> RunResult:
        """``docker inspect --type container --format INSPECT_FORMAT NAME...``
        as Docker 29 answers it: found containers on stdout, one stderr line per
        missing name, exit 1 if any is missing."""
        assert argv[2:6] == ["--type", "container", "--format", INSPECT_FORMAT]
        names = argv[6:]
        assert names
        if self.mode == "garbage":
            return RunResult(0, "<<not json>>\n", "")
        out: list[str] = []
        err: list[str] = []
        for ref in names:
            found = self.lookup(ref)
            if ref in self.broken:
                out.append(f"/{ref} {container_id(ref)} <<not json>>")
            elif found is None:
                err.append(f"Error response from daemon: No such container: {ref}")
            else:
                name, c = found
                state: dict[str, object] = {
                    "Running": c.running,
                    "Paused": c.paused,
                    "Restarting": c.restarting,
                    "StartedAt": c.started_at,
                }
                if c.health is not None:
                    state["Health"] = {"Status": c.health}
                out.append(f"/{name} {self.cid(name)} {json.dumps(state)}")
        stdout = "".join(line + "\n" for line in out)
        stderr = "".join(line + "\n" for line in err)
        return RunResult(1 if err else 0, stdout, stderr)

    def inspects(self) -> int:
        return sum(1 for call in self.calls if call[1] == "inspect")


def parse_logfmt(line: str) -> dict[str, str]:
    """Parse one logfmt line (supports the quoting used by sdr_watchdog.logfmt)."""
    out: dict[str, str] = {}
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i] == " ":
            i += 1
        if i >= n:
            break
        eq = line.index("=", i)
        key = line[i:eq]
        i = eq + 1
        if i < n and line[i] == '"':
            i += 1
            buf: list[str] = []
            while line[i] != '"':
                if line[i] == "\\":
                    i += 1
                    buf.append({"n": "\n", "r": "\r", "t": "\t"}.get(line[i], line[i]))
                else:
                    buf.append(line[i])
                i += 1
            i += 1
            out[key] = "".join(buf)
        else:
            end = line.find(" ", i)
            end = n if end == -1 else end
            out[key] = line[i:end]
            i = end
    return out


class Harness:
    """A whole watchdog wired to fakes, ticking on a fake monotonic clock."""

    def __init__(
        self,
        tmp: Path,
        cfg: Config | None = None,
        *,
        boot_id: str = BOOT_A,
        clock: FakeClock | None = None,
        docker: FakeDocker | None = None,
        state_dir: Path | None = None,
        sysfs: FakeSysfs | None = None,
        armed: bool = True,
    ) -> None:
        self.tmp = tmp
        self.clock = clock or FakeClock()
        self.sysfs = sysfs or FakeSysfs(tmp / "sys")
        self.state_dir = state_dir or (tmp / "run")
        self.data_dir = tmp / "lib"
        base = cfg or Config()
        self.cfg = replace(
            base,
            sysfs_root=str(self.sysfs.root),
            state_dir=str(self.state_dir),
            data_dir=str(self.data_dir),
        )
        self.stats = FakeStats(self.clock)
        self.docker = docker or FakeDocker(
            containers={
                name: FakeContainer() for name in ("ultrafeeder", *self.cfg.feeder_containers)
            }
        )
        self.boot_id = boot_id
        self.out = io.StringIO()
        self.notified: list[str] = []
        self.store = StateStore(str(self.state_dir), fsync=False)
        self.arm_store = ArmStore(str(self.data_dir), fsync=False)
        if armed and not self.arm_store.path.exists():
            # Most scenarios are about a host whose stats URL is known to work.
            self.arm_store.save(self.cfg.stats_url)
        if self.docker.clock is None:
            self.docker.clock = self.clock
        observer = Observer(cfg=self.cfg, fetch=self.stats, run=self.docker)
        self.deps = Deps(
            observe=observer.observe,
            run=self.docker,
            clock=self.clock,
            store=self.store,
            arm_store=self.arm_store,
            boot_id=lambda: self.boot_id,
            logger=Logger(self.out),
            notify=self.notified.append,
        )
        self.stop_requested = False
        self.watchdog = Watchdog(self.cfg, self.deps, should_stop=lambda: self.stop_requested)
        self.results: list[TickResult] = []

    def start(self) -> Harness:
        self.watchdog.start()
        return self

    def tick(self) -> TickResult:
        result = self.watchdog.tick()
        self.results.append(result)
        return result

    def step(self, ticks: int = 1, *, seconds: float | None = None) -> None:
        """Advance the clock by one tick period and tick, ``ticks`` times."""
        for _ in range(ticks):
            self.clock.advance(self.cfg.tick_s if seconds is None else seconds)
            self.tick()

    def run_for(self, seconds: float) -> None:
        self.step(math.ceil(seconds / self.cfg.tick_s))

    @property
    def lines(self) -> list[str]:
        return [line for line in self.out.getvalue().splitlines() if line]

    @property
    def events(self) -> list[dict[str, str]]:
        return [parse_logfmt(line) for line in self.lines]

    def named(self, event: str) -> list[dict[str, str]]:
        return [e for e in self.events if e["event"] == event]

    def restarts(self) -> int:
        return len(self.docker.restarts)
