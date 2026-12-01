"""Slices 144 and 147: the Mictronics, routes and OurAirports downloads stream to disk.

All three providers used to collect the whole body in a list of chunks and
write it once at the end (Mictronics and routes until slice 144, #382; the
OurAirports airport dataset until slice 147, #400). These tests pin the
replacement down for each of them:

* the body is consumed chunk by chunk and written as it arrives, and
  ``Response.aread`` (a whole-body read) is never called;
* the size cap still stops the read as soon as it is crossed;
* a partial file is removed after a transport error, an oversize abort and a
  cancellation, and the importer's working directory is gone either way;
* what lands on disk, its hash, validation and every transformed record are
  identical to what the buffered implementation produced from the same bytes.

No socket is opened: every response body is an in-memory
:class:`httpx.AsyncByteStream` served through ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import random
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from flightsite.airports import ourairports
from flightsite.airports.ourairports import OurAirportsDownloadError, OurAirportsProvider
from flightsite.metadata import MetadataImporter, SourceRegistry
from flightsite.metadata.importer import WORK_DIRNAME
from flightsite.metadata.records import MetadataError, SourceArtifact
from flightsite.metadata.sources import mictronics, routes
from flightsite.metadata.sources.mictronics import MictronicsDownloadError, MictronicsProvider
from flightsite.metadata.sources.routes import StandingDataDownloadError, VrsRoutesProvider
from tests.airports.test_ourairports import FIXTURE_ROWS, csv_bytes
from tests.metadata.sources.test_routes import ROOT, healthy_members

#: Bigger than any file buffer Python puts in front of the write, so a chunk
#: that has been written is visible on disk straight away.
CHUNK = 64 * 1024


@dataclass(frozen=True)
class Source:
    """One of the providers slices 144 and 147 changed, and how to drive it."""

    name: str
    module: Any
    filename: str
    oversize_error: type[MetadataError]
    build: Callable[[httpx.AsyncBaseTransport], Any]


SOURCES = (
    Source(
        name="mictronics",
        module=mictronics,
        filename=mictronics.ARTIFACT_FILENAME,
        oversize_error=MictronicsDownloadError,
        build=lambda transport: MictronicsProvider(
            client_factory=lambda: httpx.AsyncClient(transport=transport)
        ),
    ),
    Source(
        name="routes",
        module=routes,
        filename=routes.ARTIFACT_FILENAME,
        oversize_error=StandingDataDownloadError,
        build=lambda transport: VrsRoutesProvider(
            client_factory=lambda: httpx.AsyncClient(transport=transport)
        ),
    ),
    Source(
        name="ourairports",
        module=ourairports,
        filename=ourairports.ARTIFACT_FILENAME,
        oversize_error=OurAirportsDownloadError,
        build=lambda transport: OurAirportsProvider(
            client_factory=lambda: httpx.AsyncClient(transport=transport)
        ),
    ),
)


@pytest.fixture(params=SOURCES, ids=[source.name for source in SOURCES])
def source(request: pytest.FixtureRequest) -> Source:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture(autouse=True)
def _small_floors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scale the genuine-snapshot floors down to fixture size."""
    monkeypatch.setattr(mictronics, "MIN_ARTIFACT_BYTES", 10)
    monkeypatch.setattr(routes, "MIN_ARTIFACT_BYTES", 10)
    monkeypatch.setattr(routes, "MIN_ROUTE_FILES", 1)
    monkeypatch.setattr(routes, "MIN_EXPECTED_ROWS", 1)
    monkeypatch.setattr(ourairports, "MIN_ARTIFACT_BYTES", 10)


@pytest.fixture(autouse=True)
def _no_whole_body_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test in which a provider reads a response body whole."""

    async def refuse(self: httpx.Response) -> bytes:
        raise AssertionError("the response body was read whole")

    monkeypatch.setattr(httpx.Response, "aread", refuse)


@pytest.fixture
def payload(source: Source, sample_csv_bytes: bytes) -> bytes:
    """A real-format artifact for ``source``, several chunks long.

    The Mictronics sample is repeated and stored uncompressed (gzip level 0),
    the routes archive carries an incompressible filler member, and the
    airports CSV carries generated filler airports, so each reaches several
    chunks while staying a file its provider accepts.
    """
    if source.name == "mictronics":
        data = gzip.compress(sample_csv_bytes * 150, compresslevel=0)
    elif source.name == "ourairports":
        filler = [
            {
                "id": str(700_000 + index),
                "ident": f"STR{index:05d}",
                "type": "small_airport",
                "name": f"Streamed Field {index}",
                "latitude_deg": f"{(index % 170) - 85}.25",
                "longitude_deg": f"{(index % 350) - 175}.5",
                "iso_country": "US",
            }
            for index in range(6_000)
        ]
        data = csv_bytes((*FIXTURE_ROWS, *filler))
    else:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, member in healthy_members().items():
                archive.writestr(name, member)
            archive.writestr(f"{ROOT}/aircraft/filler.bin", random.Random(144).randbytes(CHUNK * 4))
        data = buffer.getvalue()
    assert len(data) > 4 * CHUNK
    return data


class ChunkedBody(httpx.AsyncByteStream):
    """A response body produced one chunk at a time, watching the file fill.

    Before producing each chunk it records how many bytes are already on disk
    at ``path``, which is how a test tells "written as it arrives" from
    "collected, then written once". After ``fail_after`` chunks it raises a
    transport error; after ``stall_after`` it blocks until cancelled. With
    ``endless`` it never runs out.
    """

    def __init__(
        self,
        data: bytes,
        path: Path,
        *,
        fail_after: int | None = None,
        stall_after: int | None = None,
        endless: bool = False,
        chunk: int = CHUNK,
    ) -> None:
        self._chunks = [data[i : i + chunk] for i in range(0, len(data), chunk)]
        self._path = path
        self._fail_after = fail_after
        self._stall_after = stall_after
        self._endless = endless
        self.on_disk_before: list[int] = []
        self.produced = 0
        self.stalled = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        index = 0
        while self._endless or index < len(self._chunks):
            if self._fail_after is not None and self.produced >= self._fail_after:
                raise httpx.ReadError("connection reset mid-download")
            if self._stall_after is not None and self.produced >= self._stall_after:
                self.stalled.set()
                await asyncio.Event().wait()
            self.on_disk_before.append(self._path.stat().st_size if self._path.exists() else 0)
            chunk = self._chunks[index % len(self._chunks)]
            index += 1
            self.produced += 1
            yield chunk


def transport_for(body: ChunkedBody) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=body)

    return httpx.MockTransport(handler)


def buffered_artifact(data: bytes, path: Path) -> SourceArtifact:
    """What the pre-slice-144 buffered download produced from ``data``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    return SourceArtifact(
        path=path,
        version=f"sha256:{digest[:16]}",
        content_hash=f"sha256:{digest}",
        size_bytes=len(data),
    )


# ------------------------------------------------------------------- streaming


async def test_the_body_is_written_chunk_by_chunk(
    source: Source, payload: bytes, tmp_path: Path
) -> None:
    path = tmp_path / source.filename
    body = ChunkedBody(payload, path)
    provider = source.build(transport_for(body))

    artifact = await provider.download(tmp_path)

    # Each chunk was asked for only after every earlier one had reached disk.
    # A buffering download would see 0 bytes on disk before every chunk.
    expected = [min(i * CHUNK, len(payload)) for i in range(body.produced)]
    assert body.on_disk_before == expected
    assert body.produced > 3
    assert artifact.path == path
    assert artifact.path.read_bytes() == payload


async def test_the_cap_stops_the_read_and_removes_the_partial_file(
    source: Source, payload: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source.module, "MAX_ARTIFACT_BYTES", 3 * CHUNK)
    path = tmp_path / source.filename
    body = ChunkedBody(payload, path, endless=True)
    provider = source.build(transport_for(body))

    with pytest.raises(source.oversize_error, match="exceeds"):
        await provider.download(tmp_path)

    # An endless body: only the chunk that crossed the cap was read past it.
    assert body.produced == 4
    assert not path.exists()


async def test_a_transport_error_midway_removes_the_partial_file(
    source: Source, payload: bytes, tmp_path: Path
) -> None:
    path = tmp_path / source.filename
    body = ChunkedBody(payload, path, fail_after=2)
    provider = source.build(transport_for(body))

    with pytest.raises(httpx.ReadError):
        await provider.download(tmp_path)

    assert body.on_disk_before == [0, CHUNK]  # it really had started writing
    assert not path.exists()


async def test_a_cancelled_download_removes_the_partial_file(
    source: Source, payload: bytes, tmp_path: Path
) -> None:
    path = tmp_path / source.filename
    body = ChunkedBody(payload, path, stall_after=2)
    provider = source.build(transport_for(body))

    task = asyncio.create_task(provider.download(tmp_path))
    await asyncio.wait_for(body.stalled.wait(), timeout=5)
    assert path.stat().st_size == 2 * CHUNK
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert not path.exists()


# ---------------------------------------------------------- identical results


async def test_the_streamed_artifact_matches_the_buffered_one(
    source: Source, payload: bytes, tmp_path: Path
) -> None:
    streamed_dir = tmp_path / "streamed"
    streamed_dir.mkdir()
    provider = source.build(transport_for(ChunkedBody(payload, streamed_dir / source.filename)))

    streamed = await provider.download(streamed_dir)
    buffered = buffered_artifact(payload, tmp_path / "buffered" / source.filename)

    assert streamed.path.read_bytes() == buffered.path.read_bytes()
    assert (streamed.version, streamed.content_hash, streamed.size_bytes) == (
        buffered.version,
        buffered.content_hash,
        buffered.size_bytes,
    )
    streamed_report = provider.validate(streamed)
    assert streamed_report.ok
    assert streamed_report == provider.validate(buffered)
    streamed_records = list(provider.transform(streamed))
    assert streamed_records
    assert streamed_records == list(provider.transform(buffered))


# ------------------------------------------------------------- the importer


async def test_a_chunked_mictronics_import_matches_a_single_body_import(
    importer: MetadataImporter,
    registry: SourceRegistry,
    isolated_data_dir: Path,
    sample_gzip_bytes: bytes,
) -> None:
    """Through the real pipeline: same rows, same version, workdir gone."""
    workdir = isolated_data_dir / WORK_DIRNAME / "mictronics"
    body = ChunkedBody(sample_gzip_bytes, workdir / mictronics.ARTIFACT_FILENAME, chunk=256)
    registry.register("mictronics", SOURCES[0].build(transport_for(body)))

    run = await importer.run()

    result = run.results[0]
    assert result.ok
    assert result.rows_imported == 32  # the fixture's 32 real airframe rows
    digest = hashlib.sha256(sample_gzip_bytes).hexdigest()
    assert result.dataset_version == f"sha256:{digest[:16]}"
    assert body.produced > 1
    assert not workdir.exists()


async def test_a_cancelled_import_removes_the_importer_workdir(
    importer: MetadataImporter,
    registry: SourceRegistry,
    isolated_data_dir: Path,
    sample_gzip_bytes: bytes,
) -> None:
    """The importer's own workdir cleanup on cancel, not the helper's unlink.

    ``test_a_cancelled_download_removes_the_partial_file`` covers the helper;
    this covers ``MetadataImporter._run_source``'s ``finally``, which removes
    the whole ``metadata-work/<source>/`` directory.
    """
    workdir = isolated_data_dir / WORK_DIRNAME / "mictronics"
    body = ChunkedBody(
        sample_gzip_bytes, workdir / mictronics.ARTIFACT_FILENAME, stall_after=1, chunk=256
    )
    registry.register("mictronics", SOURCES[0].build(transport_for(body)))

    task = asyncio.create_task(importer.run())
    await asyncio.wait_for(body.stalled.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert not workdir.exists()
