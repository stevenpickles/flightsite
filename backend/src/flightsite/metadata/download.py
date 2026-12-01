"""Stream one HTTP download to a file, hashing it as it goes (slices 144, 147).

Shared by the sources whose artifacts used to be buffered whole in memory:
:mod:`~flightsite.metadata.sources.mictronics`,
:mod:`~flightsite.metadata.sources.routes` and, since slice 147,
:mod:`~flightsite.airports.ourairports`. It follows the shape
:mod:`~flightsite.metadata.sources.opensky` and
:mod:`~flightsite.metadata.sources.faa` already use: each chunk is written to
disk and fed to the hash as it arrives, so peak memory is one chunk, not the
artifact. Scheduled metadata updates (ADR-0021) run this unattended on a Pi,
where holding a whole snapshot in RAM was the risk.

Slice 144 added it as the private ``metadata/sources/_download`` module.
Slice 147 made it public here so the airports adapter does not import a
private module. It sits outside the ``sources`` package on purpose: that
package's ``__init__`` imports every provider, and the routes provider's
imports lead back to :mod:`flightsite.airports`, so importing it from there
would be circular.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx

from flightsite.metadata.records import MetadataError


async def stream_to_file(
    client: httpx.AsyncClient,
    url: str,
    path: Path,
    *,
    max_bytes: int,
    oversize_error: type[MetadataError],
    what: str,
) -> tuple[str, int]:
    """GET ``url`` into ``path``, capped at ``max_bytes``. Returns ``(hex digest, size)``.

    The body is read with :meth:`httpx.Response.aiter_bytes`, never
    ``aread``. A body past ``max_bytes`` raises ``oversize_error`` the moment
    the cap is crossed, so a misbehaving endpoint costs at most the cap in disk
    and one chunk in memory.

    A partial file is deleted on *any* exit that is not success, including
    cancellation. The import pipeline also deletes the whole working directory
    afterwards (``importer.py``); this keeps the provider tidy on its own.
    """
    hasher = hashlib.sha256()
    size = 0
    try:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            with path.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise oversize_error(f"{what} exceeds {max_bytes} bytes")
                    handle.write(chunk)
                    hasher.update(chunk)
    except BaseException:
        # Off the event loop like the importer's own cleanup. The thread
        # finishes the unlink even if this await is itself cancelled.
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise
    return hasher.hexdigest(), size


__all__ = ["stream_to_file"]
