"""The feeder service: debounce, episodes, flushing, hot apply, report, history.

Driven one :meth:`~flightsite.feeders.service.FeederService.poll_once` at a
time against a hand-driven clock and scripted probes, so every transition in
a test is one the test asked for.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
import pytest
from pydantic import SecretStr

from flightsite.activity import FeederEpisode as OutageFact
from flightsite.config import FeederSettings
from flightsite.counters import CounterRegistry
from flightsite.db import Database
from flightsite.feeders import FeederService
from flightsite.feeders.docker import DockerClient
from flightsite.feeders.model import (
    FeederEpisode,
    FeederState,
    MlatStatus,
    NotSendingReason,
    Observability,
    ProbeResult,
    ReceiverUplink,
)
from flightsite.feeders.protocol import FeederEntryLike, FeederProbe, ProbeContext
from flightsite.feeders.repository import FeederRepository
from flightsite.feeders.service import (
    NOT_SENDING_HOLD_MS,
    READSB_FRESH_MS,
    availability_pct,
    build_probe,
)

from .conftest import (
    FIXTURE_NOW_MS,
    SECRET_STATS_URL,
    Entry,
    ManualClock,
    Page,
    Settings,
    Transitions,
    framed_log,
)

UP = ProbeResult(state=FeederState.UP, observability=Observability.HTTP, metrics={"mlat_peers": 3})
DOWN = ProbeResult(
    state=FeederState.DOWN, observability=Observability.HTTP, message="gone", failed=True
)
DEGRADED = ProbeResult(state=FeederState.DEGRADED, observability=Observability.HTTP)


@dataclass
class ScriptedProbe:
    """Answers with the next scripted result, repeating the last one."""

    name: str
    kind: str
    script: list[ProbeResult] = field(default_factory=lambda: [UP])
    stats_fallback: str | None = None
    calls: int = 0

    async def probe(self, now_ms: int) -> ProbeResult:
        self.calls += 1
        if len(self.script) > 1:
            return self.script.pop(0)
        return self.script[0]


class Factory:
    """A probe factory that remembers what it built, per name."""

    def __init__(self, scripts: dict[str, list[ProbeResult]] | None = None) -> None:
        self.scripts = scripts or {}
        self.built: dict[str, ScriptedProbe] = {}
        self.contexts: list[ProbeContext] = []

    def __call__(self, entry: FeederEntryLike, context: ProbeContext) -> FeederProbe:
        self.contexts.append(context)
        probe = ScriptedProbe(entry.name, str(entry.kind), list(self.scripts.get(entry.name, [UP])))
        self.built[entry.name] = probe
        return probe


def settings(*names: str, **overrides: object) -> Settings:
    entries = tuple(Entry(name=name, label=name.title(), kind="fr24") for name in names)
    values: dict[str, object] = {"entries": entries}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def make(
    database: Database,
    clock: ManualClock,
    counters: CounterRegistry,
    config: Settings | None,
    factory: Factory,
    transitions: Transitions | None = None,
    docker_factory: Callable[[str], DockerClient] = DockerClient,
) -> FeederService:
    return FeederService(
        database=database,
        settings=config,
        on_transition=transitions,
        probe_factory=factory,
        docker_factory=docker_factory,
        clock=clock,
        counters=counters,
    )


async def test_first_poll_opens_an_episode_in_the_observed_state(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    transitions = Transitions()
    service = make(database, clock, counters, settings("fr24"), Factory(), transitions)

    statuses = await service.poll_once()

    assert statuses[0].state is FeederState.UP
    assert statuses[0].since_ms == FIXTURE_NOW_MS
    episodes = await FeederRepository(database).episodes_between("fr24", 0, FIXTURE_NOW_MS + 1)
    assert episodes == [
        FeederEpisode(feeder="fr24", started_ms=FIXTURE_NOW_MS, state=FeederState.UP)
    ]
    assert transitions.facts == []  # only outages are announced
    await service.stop()


async def test_down_is_committed_only_after_two_consecutive_polls(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    transitions = Transitions()
    factory = Factory({"fr24": [UP, DOWN, UP, DOWN, DOWN, DOWN]})
    service = make(database, clock, counters, settings("fr24"), factory, transitions)

    states = []
    for _ in range(6):
        states.append((await service.poll_once())[0].state)
        clock.advance(15)

    assert states == [
        FeederState.UP,
        FeederState.UP,  # one down reading is held back
        FeederState.UP,
        FeederState.UP,
        FeederState.DOWN,  # the second consecutive one commits
        FeederState.DOWN,
    ]
    # One announcement, dated from the first failing poll of the committed run.
    outage_start = FIXTURE_NOW_MS + 45_000
    assert transitions.facts == [
        OutageFact(
            feeder="fr24",
            label="Fr24",
            kind="fr24",
            offline=True,
            since_ms=outage_start,
            at_ms=outage_start,
        )
    ]
    status = service.status("fr24")
    assert status is not None and status.since_ms == outage_start
    assert counters.snapshot()["feeder_poll_failures"] == 4
    await service.stop()


async def test_restoration_closes_the_down_episode_then_opens_up(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    transitions = Transitions()
    factory = Factory({"fr24": [UP, DOWN, DOWN, UP]})
    service = make(database, clock, counters, settings("fr24"), factory, transitions)
    for _ in range(4):
        await service.poll_once()
        clock.advance(15)

    outage_start, restored_at = FIXTURE_NOW_MS + 15_000, FIXTURE_NOW_MS + 45_000
    assert [(f.offline, f.since_ms, f.at_ms) for f in transitions.facts] == [
        (True, outage_start, outage_start),
        (False, outage_start, restored_at),
    ]
    assert transitions.facts[1].outage_ms == 30_000
    episodes = await FeederRepository(database).episodes_between("fr24", 0, clock.now_ms)
    assert [(e.state, e.started_ms, e.ended_ms) for e in episodes] == [
        (FeederState.UP, FIXTURE_NOW_MS, outage_start),
        (FeederState.DOWN, outage_start, restored_at),
        (FeederState.UP, restored_at, None),
    ]
    await service.stop()


async def test_unknown_during_an_outage_neither_ends_it_nor_starts_another(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    unknown = ProbeResult(state=FeederState.UNKNOWN, observability=Observability.NONE)
    transitions = Transitions()
    factory = Factory({"fr24": [DOWN, DOWN, unknown, DOWN, DOWN, DEGRADED]})
    service = make(database, clock, counters, settings("fr24"), factory, transitions)
    for _ in range(6):
        await service.poll_once()
        clock.advance(15)

    assert [(f.offline, f.since_ms) for f in transitions.facts] == [
        (True, FIXTURE_NOW_MS),
        (False, FIXTURE_NOW_MS),
    ]
    assert transitions.facts[1].at_ms == FIXTURE_NOW_MS + 75_000
    await service.stop()


async def test_degraded_and_unknown_commit_immediately(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    unknown = ProbeResult(state=FeederState.UNKNOWN, observability=Observability.NONE)
    service = make(
        database, clock, counters, settings("fr24"), Factory({"fr24": [UP, DEGRADED, unknown]})
    )

    states = [(await service.poll_once())[0].state for _ in range(3)]

    assert states == [FeederState.UP, FeederState.DEGRADED, FeederState.UNKNOWN]
    await service.stop()


async def test_a_raising_listener_or_probe_never_stops_polling(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    def explode(fact: OutageFact) -> None:
        raise RuntimeError("listener bug")

    class Broken:
        name = "broken"
        kind = "fr24"

        async def probe(self, now_ms: int) -> ProbeResult:
            raise RuntimeError("probe bug")

    scripted = Factory({"fr24": [DOWN]})

    def factory(entry: FeederEntryLike, context: ProbeContext) -> FeederProbe:
        return Broken() if entry.name == "broken" else scripted(entry, context)

    service = FeederService(
        database=database,
        settings=settings("broken", "fr24"),
        on_transition=explode,
        probe_factory=factory,
        clock=clock,
        counters=counters,
    )

    await service.poll_once()
    statuses = await service.poll_once()  # commits fr24 down: the listener raises

    assert [s.state for s in statuses] == [FeederState.UNKNOWN, FeederState.DOWN]
    assert counters.snapshot()["feeder_poll_failures"] == 4
    await service.stop()


async def test_an_undeclared_counter_never_stops_polling(
    database: Database, clock: ManualClock
) -> None:
    service = make(
        database,
        clock,
        CounterRegistry(("db_errors",)),
        settings("fr24"),
        Factory({"fr24": [DOWN]}),
    )

    await service.poll_once()
    await service.stop()


async def test_transitions_are_written_at_once_and_samples_on_the_flush_interval(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    service = make(database, clock, counters, settings("fr24"), Factory())
    repository = FeederRepository(database)

    await service.poll_once()  # opens an episode: flushed immediately
    episodes = await repository.episodes_between("fr24", 0, FIXTURE_NOW_MS + 1)
    assert [(e.state, e.ended_ms) for e in episodes] == [(FeederState.UP, None)]

    for _ in range(4):  # one sample per minute, flushed once a minute
        clock.advance(15)
        await service.poll_once()
    samples = await repository.samples_between("fr24", 0, clock.now_ms + 1)
    assert [s.ts_ms for s in samples] == [FIXTURE_NOW_MS, FIXTURE_NOW_MS + 60_000]
    assert samples[0].metrics == {"mlat_peers": 3}
    await service.stop()


async def test_stop_closes_open_episodes_silently_and_start_closes_dangling_ones(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    transitions = Transitions()
    service = make(database, clock, counters, settings("fr24"), Factory(), transitions)
    await service.poll_once()
    clock.advance(30)
    await service.stop()

    episodes = await FeederRepository(database).episodes_between("fr24", 0, clock.now_ms + 1)
    assert episodes[0].ended_ms == FIXTURE_NOW_MS + 30_000
    assert transitions.facts == []  # stopping is not a transition

    # An unclean stop: a non-outage episode left open, no sample after it.
    repository = FeederRepository(database)
    dangling = FeederEpisode(feeder="fr24", started_ms=clock.now_ms, state=FeederState.DEGRADED)
    await repository.record([], [dangling])
    restarted = make(database, clock, counters, settings("fr24"), Factory())
    clock.advance(600)
    await restarted.start()
    await restarted.stop()

    stored = await repository.episodes_between("fr24", 0, clock.now_ms + 1)
    degraded = next(e for e in stored if e.state is FeederState.DEGRADED)
    assert degraded.ended_ms == dangling.started_ms  # closed at its start, not at restart


async def test_start_with_no_entries_starts_no_task_and_apply_starts_one(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    gate = asyncio.Event()

    async def sleep(seconds: float) -> None:
        await gate.wait()

    service = FeederService(
        database=database,
        settings=None,
        probe_factory=Factory(),
        clock=clock,
        sleep=sleep,
        counters=counters,
    )
    await service.start()
    assert not service.running
    assert service.docker_client is None

    await service.apply_settings(settings("fr24"))
    assert service.running

    await service.apply_settings(settings())
    assert not service.running
    await service.stop()


async def test_no_socket_means_no_docker_client_and_a_socket_means_one(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    built: list[str] = []

    def docker_factory(path: str) -> DockerClient:
        built.append(path)
        return DockerClient(path)

    factory = Factory()
    service = make(
        database, clock, counters, settings("fr24"), factory, docker_factory=docker_factory
    )
    assert service.docker_client is None
    assert service.docker_socket_status == "unset"
    assert factory.contexts[-1].docker is None

    await service.apply_settings(settings("fr24", docker_socket="/var/run/docker.sock"))

    assert built == ["/var/run/docker.sock"]
    assert service.docker_client is not None
    assert factory.contexts[-1].docker is service.docker_client
    await service.stop()


async def test_hot_apply_keeps_state_for_surviving_names_and_rebuilds_changed_probes(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    factory = Factory({"a": [DEGRADED]})
    service = make(database, clock, counters, settings("a", "b"), factory)
    await service.poll_once()
    probe_a, probe_b = factory.built["a"], factory.built["b"]

    changed = Settings(
        entries=(
            Entry(name="a", label="A", kind="fr24"),
            Entry(name="b", label="Renamed B", kind="fr24", url="http://b.test/monitor.json"),
            Entry(name="c", label="C", kind="fr24"),
        ),
        poll_interval_s=30,
    )
    await service.apply_settings(changed)

    assert service.names == ("a", "b", "c")
    assert service.poll_interval_s == 30
    assert factory.built["a"] is probe_a  # unchanged entry keeps its probe
    assert factory.built["b"] is not probe_b  # changed entry gets a new one
    status_a = service.status("a")
    assert status_a is not None
    assert status_a.state is FeederState.DEGRADED  # and no state was lost
    assert status_a.since_ms == FIXTURE_NOW_MS
    status_b = service.status("b")
    assert status_b is not None and status_b.label == "Renamed B"

    await service.apply_settings(settings("c"))
    episodes = await FeederRepository(database).episodes_between("a", 0, clock.now_ms + 1)
    assert episodes[0].ended_ms == clock.now_ms  # removed feeder's episode closed
    await service.stop()


# ------------------------------- same-host ultrafeeder siblings (issue #414)

SIBLING_HOST = "feed.example.com"
SIBLING_SOCKET = "/var/run/docker.sock"
SIBLING_DNS_LINE = (
    "2026-09-21T14:13:00.000000000Z [readsb] BeastReduce TCP output:"
    f" Name resolution for {SIBLING_HOST} failed: Temporary failure in name resolution"
)


def ultrafeeder_entry(name: str = "a", **changes: object) -> Entry:
    values: dict[str, object] = {
        "name": name,
        "label": name.upper(),
        "kind": "ultrafeeder",
        "host": SIBLING_HOST,
        "beast_port": 30004,
        "container": None,
    }
    values.update(changes)
    return Entry(**values)  # type: ignore[arg-type]


def dns_only_docker(path: str) -> DockerClient:
    """A socket whose every log read is the host's DNS failure line."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            return httpx.Response(200, content=framed_log([SIBLING_DNS_LINE]))
        return httpx.Response(200, text="OK")

    return DockerClient(path, transport=httpx.MockTransport(handle))


class BuiltProbes:
    """The production :func:`build_probe`, remembering what it built, per name."""

    def __init__(self) -> None:
        self.built: dict[str, FeederProbe] = {}

    def __call__(self, entry: FeederEntryLike, context: ProbeContext) -> FeederProbe:
        probe = build_probe(entry, context)
        self.built[entry.name] = probe
        return probe


def sibling_service(
    database: Database,
    clock: ManualClock,
    counters: CounterRegistry,
    entries: tuple[Entry, ...],
    factory: BuiltProbes,
) -> FeederService:
    return FeederService(
        database=database,
        settings=Settings(entries=entries, docker_socket=SIBLING_SOCKET),
        probe_factory=factory,
        docker_factory=dns_only_docker,
        clock=clock,
        counters=counters,
    )


async def adsb_out_connected(probe: FeederProbe, now_ms: int) -> bool | None:
    """What one read of the DNS-only log leaves the feed's ADS-B out at."""
    result = await probe.probe(now_ms)
    assert result.adsb_out is not None
    return result.adsb_out.connected


@pytest.mark.parametrize(
    ("other", "siblings"),
    [
        pytest.param(ultrafeeder_entry("b", beast_port=30005), True, id="different-port"),
        pytest.param(
            ultrafeeder_entry("b", beast_port=30005, container="ultrafeeder"),
            True,
            id="container-none-vs-ultrafeeder",
        ),
        pytest.param(
            ultrafeeder_entry("b", beast_port=30005, host=SIBLING_HOST.upper()),
            True,
            id="host-case-differs",
        ),
        pytest.param(
            ultrafeeder_entry("b", beast_port=30005, container="ultrafeeder2"),
            False,
            id="different-container",
        ),
        pytest.param(ultrafeeder_entry("b", beast_port=None), False, id="no-beast-port"),
        pytest.param(ultrafeeder_entry("b"), False, id="same-beast-port"),
        pytest.param(
            ultrafeeder_entry("b", kind="readsb", beast_port=30005), False, id="other-kind"
        ),
        pytest.param(ultrafeeder_entry("a", beast_port=30005), False, id="self"),
    ],
)
async def test_same_host_ultrafeeder_feeds_are_siblings(
    database: Database,
    clock: ManualClock,
    counters: CounterRegistry,
    other: Entry,
    siblings: bool,
) -> None:
    """Through the real :func:`build_probe`: a DNS-only log leaves feed ``a``
    unknown when ``other`` is its sibling, and closes it otherwise."""
    factory = BuiltProbes()
    service = sibling_service(database, clock, counters, (ultrafeeder_entry("a"), other), factory)

    connected = await adsb_out_connected(factory.built["a"], clock.now_ms)

    assert connected is (None if siblings else False)
    await service.stop()


async def test_adding_or_removing_a_sibling_does_not_rebuild_the_probe(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    """The probe keeps its log cursor and held state across a reload that
    changes only its siblings, and follows them on its next read."""
    factory = BuiltProbes()
    alone = (ultrafeeder_entry("a"),)
    paired = (ultrafeeder_entry("a"), ultrafeeder_entry("b", beast_port=30005))
    service = sibling_service(database, clock, counters, alone, factory)
    probe = factory.built["a"]

    await service.apply_settings(Settings(entries=paired, docker_socket=SIBLING_SOCKET))

    assert factory.built["a"] is probe
    assert await adsb_out_connected(probe, clock.now_ms) is None

    await service.apply_settings(Settings(entries=alone, docker_socket=SIBLING_SOCKET))

    assert factory.built["a"] is probe
    assert await adsb_out_connected(probe, clock.now_ms + 15_000) is False
    await service.stop()


async def test_rebuilt_probes_still_see_their_siblings(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    factory = BuiltProbes()
    paired = (ultrafeeder_entry("a"), ultrafeeder_entry("b", beast_port=30005))
    service = sibling_service(database, clock, counters, paired, factory)
    before = factory.built["a"]

    service._rebuild_all()

    rebuilt = factory.built["a"]
    assert rebuilt is not before
    assert await adsb_out_connected(rebuilt, clock.now_ms) is None
    assert await adsb_out_connected(factory.built["b"], clock.now_ms) is None
    await service.stop()


async def test_report_shape_and_stats_link_is_a_boolean(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    mlat_result = ProbeResult(
        state=FeederState.UP,
        observability=Observability.HTTP,
        mlat=MlatStatus(peers=4, good_sync_pct=91.0, last_bad_sync_ms=FIXTURE_NOW_MS),
        receiver=ReceiverUplink(messages_per_min=900, updated_ms=FIXTURE_NOW_MS),
        detail={"host": "feed.example"},
        last_data_sent_ms=FIXTURE_NOW_MS - 1000,
    )
    config = Settings(
        entries=(
            Entry(name="adsbx", label="ADS-B Exchange", kind="ultrafeeder", web_url="http://w/"),
            Entry(name="opensky", label="OpenSky", kind="opensky_logs"),
        ),
        local_pages=(Page(label="tar1090", url="http://fermi.local:8080/"),),
        stats_urls={"adsbx": SecretStr(SECRET_STATS_URL), "opensky": SecretStr("  ")},
    )
    service = make(database, clock, counters, config, Factory({"adsbx": [mlat_result]}))
    await service.poll_once()

    report = service.report()

    assert report["generated_at"] == "2026-09-21T14:13:20.000Z"
    assert report["poll_interval_s"] == 15.0
    assert report["docker_socket"] == "unset"
    assert report["receiver"]["messages_per_min"] == 900
    assert report["local_pages"] == [{"label": "tar1090", "url": "http://fermi.local:8080/"}]
    adsbx, opensky = report["feeders"]
    assert adsbx["stats_link"] is True
    assert opensky["stats_link"] is False  # a blank secret is no link
    assert adsbx["mlat"] == {
        "peers": 4,
        "good_sync_pct": 91.0,
        "bad_sync_timeout_s": None,
        "last_bad_sync_at": "2026-09-21T14:13:20.000Z",
    }
    assert adsbx["adsb_out"] is None
    assert adsbx["web_url"] == "http://w/"
    assert adsbx["last_data_sent_at"] == "2026-09-21T14:13:19.000Z"
    assert SECRET_STATS_URL not in repr(report)
    assert service.stats_url("adsbx") == SECRET_STATS_URL
    assert service.stats_url("opensky") is None
    assert service.stats_url("unknown") is None
    await service.stop()


async def test_a_probe_fallback_is_used_only_when_nothing_is_configured(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    class Fallback(Factory):
        def __call__(self, entry: FeederEntryLike, context: ProbeContext) -> FeederProbe:
            probe = super().__call__(entry, context)
            assert isinstance(probe, ScriptedProbe)
            probe.stats_fallback = "https://fallback.example/"
            return probe

    service = make(database, clock, counters, settings("flightaware"), Fallback())

    assert service.stats_url("flightaware") == "https://fallback.example/"
    await service.apply_settings(
        settings("flightaware", stats_urls={"flightaware": SecretStr(SECRET_STATS_URL)})
    )
    assert service.stats_url("flightaware") == SECRET_STATS_URL
    await service.stop()


async def test_summary_counts_states(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    service = make(database, clock, counters, settings("a", "b", "c"), Factory({"b": [DEGRADED]}))
    await service.poll_once()

    assert service.summary() == {
        "configured": 3,
        "up": 2,
        "degraded": 1,
        "down": 0,
        "unknown": 0,
        "not_sending": 0,
        "docker_socket": "unset",
    }
    await service.stop()


async def test_history_merges_stored_and_pending_rows(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    factory = Factory({"fr24": [UP, DOWN, DOWN, DOWN, UP]})
    service = make(database, clock, counters, settings("fr24"), factory)
    for _ in range(5):
        await service.poll_once()
        clock.advance(60)

    history = await service.history("fr24", "24h")

    assert history is not None
    assert [e["state"] for e in history["episodes"]] == ["up", "down", "up"]
    assert history["episodes"][-1]["ended_at"] is None
    assert len(history["samples"]) == 5
    # 1 min up, 3 min down (dated from the first failing poll), 1 min up.
    assert history["availability_pct"] == 40.0
    assert await service.history("nope", "24h") is None
    with pytest.raises(ValueError):
        await service.history("fr24", "1y")
    await service.stop()


def test_availability_ignores_unknown_and_uncovered_time() -> None:
    episodes = [
        FeederEpisode("x", 0, FeederState.UP, 100),
        FeederEpisode("x", 100, FeederState.UNKNOWN, 300),
        FeederEpisode("x", 300, FeederState.DOWN, 400),
        FeederEpisode("x", 900, FeederState.DEGRADED, None),
    ]

    assert availability_pct(episodes, from_ms=50, to_ms=1000) == 60.0
    assert availability_pct([], from_ms=0, to_ms=10) is None


async def test_maintenance_prunes_old_samples_and_closed_episodes(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    repository = FeederRepository(database)
    day = 24 * 3600 * 1000
    from flightsite.feeders.model import FeederSample

    await repository.record(
        [
            FeederSample("fr24", FIXTURE_NOW_MS - 15 * day, FeederState.UP, {}),
            FeederSample("fr24", FIXTURE_NOW_MS - 13 * day, FeederState.UP, {}),
        ],
        [
            FeederEpisode(
                "fr24", FIXTURE_NOW_MS - 100 * day, FeederState.UP, FIXTURE_NOW_MS - 95 * day
            ),
            FeederEpisode(
                "fr24", FIXTURE_NOW_MS - 95 * day, FeederState.DOWN, FIXTURE_NOW_MS - 80 * day
            ),
            FeederEpisode("old", FIXTURE_NOW_MS - 200 * day, FeederState.UNKNOWN, None),
        ],
    )
    service = make(database, clock, counters, settings("fr24"), Factory())

    assert await service.run_maintenance() == (1, 1)
    assert len(await repository.samples_between("fr24", 0, FIXTURE_NOW_MS)) == 1
    remaining = await repository.episodes_between("fr24", 0, FIXTURE_NOW_MS)
    assert [e.state for e in remaining] == [FeederState.DOWN]
    # An open episode is the feeder's current state and is never pruned.
    assert len(await repository.episodes_between("old", 0, FIXTURE_NOW_MS)) == 1
    await service.stop()


async def test_a_failed_flush_keeps_the_batch_for_the_next_one(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    service = make(database, clock, counters, settings("fr24"), Factory())
    repository = FeederRepository(database)

    class Refusing(FeederRepository):
        async def record(self, *args: object, **kwargs: object) -> None:
            raise OSError("disk full")

    service._repository = Refusing(database)
    await service.poll_once()

    assert service.pending_samples == 1
    assert counters.snapshot()["db_errors"] == 1

    service._repository = repository
    assert await service.flush()
    assert service.pending_samples == 0
    assert len(await repository.episodes_between("fr24", 0, clock.now_ms + 1)) == 1


async def test_the_application_s_constructor_keywords_and_config_models(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    """``app.py`` passes the section's parts, as B's validated config models."""
    config = FeederSettings.model_validate(
        {
            "poll_interval_s": 20,
            "entries": [
                {
                    "name": "fr24",
                    "label": "FlightRadar24",
                    "kind": "fr24",
                    "url": "http://host.docker.internal:8754/monitor.json",
                    "web_url": "http://fermi.local:8754/",
                }
            ],
            "local_pages": [{"label": "tar1090", "url": "http://fermi.local:8080/"}],
            "stats_urls": {"fr24": SECRET_STATS_URL},
        }
    )
    factory = Factory()
    service = FeederService(
        database=database,
        entries=config.entries,
        docker_socket=config.docker_socket,
        poll_interval_s=config.poll_interval_s,
        clock=clock,
        on_transition=Transitions(),
        probe_factory=factory,
        counters=counters,
    )
    await service.poll_once()

    assert service.poll_interval_s == 20
    assert service.docker_client is None
    status = service.status("fr24")
    assert status is not None
    assert status.web_url == "http://fermi.local:8754/"
    assert status.stats_link is False  # not given the secrets ...
    live = service.report(stats_urls=config.stats_urls, local_pages=config.local_pages)
    assert live["feeders"][0]["stats_link"] is True  # ... until the live section is passed
    assert live["local_pages"] == [{"label": "tar1090", "url": "http://fermi.local:8080/"}]
    assert service.stats_url("fr24", config.stats_urls) == SECRET_STATS_URL

    await service.apply_settings(config)  # the hot-apply path gets the whole section
    assert service.stats_url("fr24") == SECRET_STATS_URL
    assert factory.built["fr24"].calls == 1  # the unchanged entry kept its probe
    await service.stop()


async def test_supplied_probes_replace_construction(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    fixed = ScriptedProbe("fr24", "fr24", [DEGRADED])
    factory = Factory()
    service = FeederService(
        database=database,
        entries=settings("fr24", "other").entries,
        probes=[fixed],
        probe_factory=factory,
        clock=clock,
        counters=counters,
    )

    statuses = await service.poll_once()

    assert [s.state for s in statuses] == [FeederState.DEGRADED, FeederState.UP]
    assert set(factory.built) == {"other"}
    assert fixed.calls == 1
    await service.stop()


async def _open_rows(database: Database) -> list[FeederEpisode]:
    return await FeederRepository(database).open_episodes()


async def _start_without_loop(service: FeederService) -> None:
    """``start()``, with its poll task cancelled before it runs, so polls are the test's."""
    await service.start()
    await service._cancel_tasks()


@pytest.mark.parametrize("clean", [True, False])
async def test_a_restart_mid_outage_resumes_it(
    database: Database, clock: ManualClock, counters: CounterRegistry, clean: bool
) -> None:
    """One offline event before the restart, one restored after, same since_ms."""
    before = Transitions()
    first = make(
        database, clock, counters, settings("fr24", "other"), Factory({"fr24": [DOWN]}), before
    )
    await _start_without_loop(first)
    await first.poll_once()
    await first.poll_once()
    outage_start = FIXTURE_NOW_MS
    assert [(f.offline, f.since_ms) for f in before.facts] == [(True, outage_start)]
    if clean:
        await first.stop()
    else:
        await first._cancel_tasks()  # the process dies: nothing is closed or flushed
        await first.flush()
        await first._close_clients()

    clock.advance(600)
    after = Transitions()
    second = make(
        database, clock, counters, settings("fr24", "other"), Factory({"fr24": [DOWN, UP]}), after
    )
    await _start_without_loop(second)
    status = second.status("fr24")
    assert status is not None
    assert status.state is FeederState.DOWN
    assert status.since_ms == outage_start
    await second.poll_once()  # still down: nothing new to say
    assert after.facts == []
    clock.advance(15)
    await second.poll_once()  # recovered

    assert [(f.offline, f.since_ms, f.at_ms) for f in after.facts] == [
        (False, outage_start, clock.now_ms)
    ]
    episodes = await FeederRepository(database).episodes_between("fr24", 0, clock.now_ms + 1)
    down = [e for e in episodes if e.state is FeederState.DOWN]
    assert [(e.started_ms, e.ended_ms) for e in down] == [(outage_start, clock.now_ms)]
    await second.stop()
    assert await _open_rows(database) == []


async def test_a_removed_feeder_s_open_episode_is_closed_at_start(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    repository = FeederRepository(database)
    await repository.record([], [FeederEpisode("gone", FIXTURE_NOW_MS - 60_000, FeederState.DOWN)])
    transitions = Transitions()
    service = make(database, clock, counters, settings("fr24"), Factory(), transitions)

    await service.start()

    (episode,) = await repository.episodes_between("gone", 0, clock.now_ms + 1)
    assert episode.ended_ms == clock.now_ms
    assert transitions.facts == []
    assert service.status("gone") is None
    await service.stop()
    assert await _open_rows(database) == []


async def test_a_cancelled_flush_still_lands_and_stop_does_not_wait_on_the_pool(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    """A cancellation mid-write must not strand the single writer connection.

    Before the fix, cancelling the poll task while ``record()`` was inside
    aiosqlite left the connection checked out; ``stop()``'s final flush then
    waited out the pool timeout and failed, leaving episodes open.
    """
    transitions = Transitions()
    service = make(database, clock, counters, settings("fr24"), Factory(), transitions)
    repository = service._repository
    entered = asyncio.Event()

    class SlowRepository:
        """The real repository with a write slow enough to cancel into."""

        def __getattr__(self, name: str) -> object:
            return getattr(repository, name)

        async def record(self, samples: object, episodes: object) -> None:
            entered.set()
            await asyncio.sleep(0.2)
            await repository.record(samples, episodes)  # type: ignore[arg-type]

    service._repository = SlowRepository()  # type: ignore[assignment]
    service._pending_episodes[("fr24", clock.now_ms)] = FeederEpisode(
        "fr24", clock.now_ms, FeederState.UP
    )

    flush = asyncio.create_task(service.flush())
    await entered.wait()
    flush.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flush

    # The write the cancelled flush had started must still land on its own
    # — before ``stop()``'s final flush gets a chance to re-issue it.
    await asyncio.sleep(0.4)
    (landed,) = await repository.episodes_between("fr24", 0, clock.now_ms + 1)
    assert landed.state is FeederState.UP

    before = counters.snapshot().get("db_errors", 0)
    await asyncio.wait_for(service.stop(), timeout=5)

    assert counters.snapshot().get("db_errors", 0) == before
    (episode,) = await repository.episodes_between("fr24", 0, clock.now_ms + 1)
    assert episode.state is FeederState.UP


# -------------------------------------------------- not sending (issue #290)

POLL_S = 15
HOLD_POLLS = NOT_SENDING_HOLD_MS // (POLL_S * 1000)  # polls after the first


class ReceiverProbe:
    """The ``readsb`` feeder, scripted by mode and stamped with the poll's clock."""

    kind = "readsb"

    def __init__(self, mode: str = "live") -> None:
        self.name = "receiver"
        self.mode = mode

    async def probe(self, now_ms: int) -> ProbeResult:
        if self.mode == "down":
            return ProbeResult(
                state=FeederState.DOWN,
                observability=Observability.HTTP,
                message="The decoder stopped updating its status",
            )
        silent = self.mode == "silent"
        # "stale": answers ``up`` with messages, but from a status document
        # older than a veto may rest on.
        written_ms = now_ms - READSB_FRESH_MS - 1 if self.mode == "stale" else now_ms
        return ProbeResult(
            state=FeederState.DEGRADED if silent else FeederState.UP,
            observability=Observability.HTTP,
            receiver=ReceiverUplink(messages_per_min=0 if silent else 900, updated_ms=written_ms),
        )


def station(*, receiver: bool = True) -> Settings:
    """The owner's station: the receiver plus every kind it feeds."""
    entries: tuple[Entry, ...] = (
        Entry(name="flightaware", label="FlightAware", kind="piaware"),
        Entry(name="fr24", label="FlightRadar24", kind="fr24"),
        Entry(name="adsbx", label="ADS-B Exchange", kind="ultrafeeder"),
        Entry(name="opensky", label="OpenSky", kind="opensky_logs"),
        Entry(name="container", label="Some container", kind="docker_health"),
    )
    if receiver:
        entries = (Entry(name="receiver", label="Receiver", kind="readsb"), *entries)
    return Settings(entries=entries)


class DecoderSwitch:
    """A hand-driven ``decoder_down`` reading."""

    def __init__(self) -> None:
        self.down = False

    def __call__(self) -> bool:
        return self.down


def make_station(
    database: Database,
    clock: ManualClock,
    counters: CounterRegistry,
    *,
    receiver: ReceiverProbe | None = None,
    decoder_down: Callable[[], bool] | None = None,
    scripts: dict[str, list[ProbeResult]] | None = None,
    transitions: Transitions | None = None,
) -> FeederService:
    return FeederService(
        database=database,
        settings=station(receiver=receiver is not None),
        probes=[receiver] if receiver is not None else None,
        probe_factory=Factory(scripts),
        decoder_down=decoder_down,
        on_transition=transitions,
        clock=clock,
        counters=counters,
    )


def not_sending(service: FeederService) -> dict[str, tuple[str, int] | None]:
    return {
        status.name: (
            None
            if status.not_sending is None
            else (status.not_sending.reason.value, status.not_sending.since_ms)
        )
        for status in service.statuses()
    }


def none_marked(service: FeederService) -> bool:
    return set(not_sending(service).values()) == {None}


def state_of(service: FeederService, name: str) -> FeederState:
    status = service.status(name)
    assert status is not None
    return status.state


async def polls(service: FeederService, clock: ManualClock, count: int) -> None:
    for _ in range(count):
        clock.advance(POLL_S)
        await service.poll_once()


async def test_a_sustained_decoder_outage_marks_feeders_after_the_hold_backdated(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    decoder = DecoderSwitch()
    service = make_station(database, clock, counters, decoder_down=decoder)
    await service.poll_once()
    assert none_marked(service)

    decoder.down = True
    await polls(service, clock, 1)
    down_at = clock.now_ms
    await polls(service, clock, HOLD_POLLS - 1)
    assert none_marked(service)  # 45 s in: a decoder restart is not an outage

    await polls(service, clock, 1)
    marked = not_sending(service)
    for name in ("flightaware", "fr24", "adsbx", "opensky"):
        # The feeder's own state is untouched; the overlay is dated from the
        # first poll that saw the decoder down, not from the end of the hold.
        assert marked[name] == ("decoder_down", down_at), name
        assert state_of(service, name) is FeederState.UP
    # A container FlightSite cannot tie to the decoder is not marked.
    assert marked["container"] is None
    assert service.summary()["not_sending"] == 4
    condition = service.decoder_not_sending()
    assert condition is not None
    assert condition.since_ms == down_at

    report = {feeder["name"]: feeder for feeder in service.report()["feeders"]}
    assert report["flightaware"]["state"] == "up"
    assert report["flightaware"]["not_sending"] == {
        "reason": "decoder_down",
        "since": "2026-09-21T14:13:35.000Z",
    }

    # Recovery clears at once — no hold on the way back.
    decoder.down = False
    await polls(service, clock, 1)
    assert none_marked(service)
    assert service.decoder_not_sending() is None
    await service.stop()


async def test_a_one_poll_blip_sets_nothing_and_restarts_the_hold(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    decoder = DecoderSwitch()
    service = make_station(database, clock, counters, decoder_down=decoder)
    await service.poll_once()

    decoder.down = True
    await polls(service, clock, HOLD_POLLS - 1)
    decoder.down = False
    await polls(service, clock, 1)
    decoder.down = True
    await polls(service, clock, HOLD_POLLS)  # the blip reset the clock

    assert none_marked(service)
    await service.stop()


async def test_a_fresh_up_receiver_with_messages_vetoes_ingest_down(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    """FlightSite failing to reach the decoder is not the decoder failing to feed."""
    decoder = DecoderSwitch()
    receiver = ReceiverProbe("live")
    service = make_station(database, clock, counters, receiver=receiver, decoder_down=decoder)
    await service.poll_once()

    decoder.down = True
    await polls(service, clock, HOLD_POLLS * 2)
    assert none_marked(service)

    # Once the receiver itself decodes nothing, nothing vetoes the ingest.
    receiver.mode = "silent"
    await polls(service, clock, 1)
    silent_at = clock.now_ms
    await polls(service, clock, HOLD_POLLS)
    assert not_sending(service)["flightaware"] == ("decoder_down", silent_at)
    assert not_sending(service)["receiver"] is None  # the decoder is not its own feeder
    await service.stop()


async def test_a_receiver_down_or_silent_is_enough_without_ingest_health(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    receiver = ReceiverProbe("silent")
    service = make_station(database, clock, counters, receiver=receiver)

    await service.poll_once()
    silent_at = clock.now_ms
    await polls(service, clock, HOLD_POLLS - 1)
    assert none_marked(service)  # one quiet minute is not an outage
    await polls(service, clock, 1)
    assert not_sending(service)["flightaware"] == ("decoder_silent", silent_at)

    # The first ``down`` reading is held back by the receiver's own debounce
    # (still degraded and silent); the second commits ``down``.
    receiver.mode = "down"
    await polls(service, clock, 2)
    assert state_of(service, "receiver") is FeederState.DOWN
    # One run of not sending, whatever moves its cause: ``since`` stays put.
    assert not_sending(service)["flightaware"] == ("decoder_down", silent_at)

    receiver.mode = "live"
    await polls(service, clock, 1)
    assert none_marked(service)
    await service.stop()


async def test_only_up_or_degraded_feeders_carry_the_overlay(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    unknown = ProbeResult(state=FeederState.UNKNOWN, observability=Observability.NONE)
    service = make_station(
        database,
        clock,
        counters,
        receiver=ReceiverProbe("down"),
        scripts={"fr24": [DOWN], "opensky": [unknown], "flightaware": [DEGRADED]},
    )
    await service.poll_once()
    await polls(service, clock, HOLD_POLLS + 2)

    marked = not_sending(service)
    assert marked["fr24"] is None  # offline says more
    assert marked["opensky"] is None  # unseen says more
    flightaware = marked["flightaware"]
    assert flightaware is not None
    assert flightaware[0] == "decoder_down"
    await service.stop()


async def test_a_probes_own_no_data_sent_evidence_is_an_overlay_too(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    idle = ProbeResult(
        state=FeederState.UP,
        observability=Observability.DOCKER,
        not_sending=NotSendingReason.NO_DATA_SENT,
    )
    service = make_station(
        database, clock, counters, receiver=ReceiverProbe(), scripts={"opensky": [idle, UP]}
    )

    # Already spans two statistics blocks: no hold of its own.
    await service.poll_once()
    assert not_sending(service)["opensky"] == ("no_data_sent", clock.now_ms)
    assert not_sending(service)["flightaware"] is None

    await polls(service, clock, 1)
    assert not_sending(service)["opensky"] is None
    await service.stop()


async def test_not_sending_opens_no_episode_and_announces_nothing(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    decoder = DecoderSwitch()
    transitions = Transitions()
    service = make_station(database, clock, counters, decoder_down=decoder, transitions=transitions)
    await service.poll_once()
    decoder.down = True
    await polls(service, clock, HOLD_POLLS + 2)
    assert not_sending(service)["flightaware"] is not None

    history = await service.history("flightaware", "24h")
    assert history is not None
    assert [episode["state"] for episode in history["episodes"]] == ["up"]
    assert history["availability_pct"] == 100.0
    assert transitions.facts == []
    await service.stop()


async def test_a_failing_decoder_reading_is_not_evidence(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    def broken() -> bool:
        raise RuntimeError("ingestion is restarting")

    service = make_station(database, clock, counters, decoder_down=broken)
    await service.poll_once()
    await polls(service, clock, HOLD_POLLS + 1)

    assert none_marked(service)
    await service.stop()


async def test_a_stale_up_receiver_does_not_veto_ingest_down(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    """Only a fresh status may overrule the ingest reading."""
    decoder = DecoderSwitch()
    receiver = ReceiverProbe("stale")
    service = make_station(database, clock, counters, receiver=receiver, decoder_down=decoder)
    await service.poll_once()

    decoder.down = True
    await polls(service, clock, 1)
    down_at = clock.now_ms
    await polls(service, clock, HOLD_POLLS)

    assert state_of(service, "receiver") is FeederState.UP
    assert not_sending(service)["flightaware"] == ("decoder_down", down_at)
    await service.stop()


async def test_a_clock_jump_between_two_bad_polls_restarts_the_hold(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    """A Pi without an RTC: fake-hwclock time, then NTP steps the clock forward."""
    decoder = DecoderSwitch()
    decoder.down = True
    service = make_station(database, clock, counters, decoder_down=decoder)
    await service.poll_once()

    clock.advance(6 * 3600)  # NTP sync
    await service.poll_once()
    jumped_at = clock.now_ms
    assert none_marked(service)  # not "not sending since six hours ago"

    clock.advance(-3600)  # and a step backwards is no run either
    await service.poll_once()
    assert none_marked(service)
    backwards_at = clock.now_ms
    await polls(service, clock, HOLD_POLLS)
    assert not_sending(service)["flightaware"] == ("decoder_down", backwards_at)
    assert backwards_at < jumped_at
    await service.stop()


async def test_a_reconfiguration_gap_restarts_the_hold(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    decoder = DecoderSwitch()
    decoder.down = True
    service = make_station(database, clock, counters, decoder_down=decoder)
    await service.poll_once()
    await polls(service, clock, HOLD_POLLS - 1)

    await service.apply_settings(Settings(entries=()))  # every feeder removed
    clock.advance(30)
    await service.apply_settings(station(receiver=False))  # and added back
    await polls(service, clock, 1)
    readded_at = clock.now_ms

    assert none_marked(service)  # not applied at once, backdated across the gap
    await polls(service, clock, HOLD_POLLS)
    assert not_sending(service)["flightaware"] == ("decoder_down", readded_at)
    await service.stop()


async def test_stop_forgets_the_decoder_run(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    decoder = DecoderSwitch()
    decoder.down = True
    service = make_station(database, clock, counters, decoder_down=decoder)
    await service.poll_once()
    await polls(service, clock, HOLD_POLLS - 1)
    await service.stop()

    await polls(service, clock, 1)
    assert none_marked(service)
    await service.stop()


def override_station(overrides: dict[str, bool | None]) -> Settings:
    """A piaware (decoder-fed by kind) and a docker_health (not), each overridden."""
    return Settings(
        entries=(
            Entry(
                name="flightaware",
                label="FlightAware",
                kind="piaware",
                uses_local_decoder=overrides.get("flightaware"),
            ),
            Entry(
                name="container",
                label="Container",
                kind="docker_health",
                uses_local_decoder=overrides.get("container"),
            ),
        )
    )


@pytest.mark.parametrize(
    ("overrides", "flightaware_marked", "container_marked"),
    [
        ({}, True, False),  # null / absent: by kind
        ({"flightaware": None, "container": None}, True, False),
        ({"flightaware": True, "container": True}, True, True),
        ({"flightaware": False, "container": False}, False, False),
    ],
)
async def test_uses_local_decoder_overrides_the_by_kind_default(
    database: Database,
    clock: ManualClock,
    counters: CounterRegistry,
    overrides: dict[str, bool | None],
    flightaware_marked: bool,
    container_marked: bool,
) -> None:
    decoder = DecoderSwitch()
    service = FeederService(
        database=database,
        settings=override_station(overrides),
        probe_factory=Factory(),
        decoder_down=decoder,
        clock=clock,
        counters=counters,
    )
    await service.poll_once()
    decoder.down = True
    await polls(service, clock, HOLD_POLLS + 1)
    marked = not_sending(service)
    assert (marked["flightaware"] is not None) is flightaware_marked
    assert (marked["container"] is not None) is container_marked
    await service.stop()


async def test_uses_local_decoder_hot_applies_on_a_settings_save(
    database: Database, clock: ManualClock, counters: CounterRegistry
) -> None:
    decoder = DecoderSwitch()
    service = FeederService(
        database=database,
        settings=override_station({}),
        probe_factory=Factory(),
        decoder_down=decoder,
        clock=clock,
        counters=counters,
    )
    await service.poll_once()
    decoder.down = True
    await polls(service, clock, HOLD_POLLS + 1)
    assert not_sending(service)["flightaware"] is not None

    await service.apply_settings(override_station({"flightaware": False}))
    await polls(service, clock, 1)
    assert not_sending(service)["flightaware"] is None
    await service.stop()
