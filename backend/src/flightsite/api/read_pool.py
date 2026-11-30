"""Read-pool exhaustion on ``/api/v1``: ``503 read_pool_exhausted`` (slice 123).

The read pool is a handful of connections with no overflow, shared by API
requests and every background reader (:mod:`flightsite.db.engine`). When all
of them stay busy, SQLAlchemy makes a new session wait up to its
``pool_timeout`` (30 s) and then raises an unmapped ``TimeoutError``, which a
client used to see as a bare ``500``.

This module gives ``/api/v1`` HTTP requests a short wait of their own and a
documented answer when it runs out (ADR-0020, amended by slice 123):

* :class:`ApiReadCheckoutMiddleware` opens
  :func:`~flightsite.db.bounded_read_checkout` around every HTTP request whose
  path is under ``/api/v1/``. Every read session that request opens checks its
  connection out within :data:`API_READ_CHECKOUT_TIMEOUT_S` or raises
  :exc:`~flightsite.db.ReadPoolExhausted`. The WebSocket, ``/api/internal``,
  the lifespan and every background reader keep the pool's long wait.
* :func:`read_pool_exhausted_handler` is the app's exception handler for that
  error. It is the first app-level exception handler FlightSite has; the
  exception can only be raised inside the middleware's bound, so it only ever
  answers ``/api/v1`` requests. It counts the event in
  ``read_pool_exhaustions``, logs one ``warning`` (method, path and wait, never
  the query string, which can carry user input), and answers ``503`` in the
  §2.5 envelope with ``Retry-After``. Unlike ``query_budget_exceeded`` this is
  transient: the same request succeeds once a connection is free.
"""

from __future__ import annotations

import math
from typing import Any, Final

import structlog
from fastapi import Request, status
from fastapi.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from flightsite.counters import READ_POOL_EXHAUSTIONS, counters
from flightsite.db import ReadPoolExhausted, bounded_read_checkout

logger = structlog.get_logger(__name__)

#: How long an ``/api/v1`` request waits for a free read connection.
#:
#: A read normally checks out in well under a millisecond, so any wait at all
#: means the pool is saturated. What holds a connection longest is a budgeted
#: list query (``history.query_budget_s``, default 10 s, ADR-0020), so half
#: that default keeps a waiting request from outliving a running one by much:
#: the worst case is about 5 s of waiting plus the query's own budget. Long
#: enough to ride out a burst (a rollup pass, a page opening several cards at
#: once), short enough that a client sees a clear 503 instead of hanging for
#: SQLAlchemy's 30 s. Not a setting: the right value follows the budget and
#: the pool size, and neither has a measurement saying it should differ.
API_READ_CHECKOUT_TIMEOUT_S: Final = 5.0

#: The path prefix the bound applies to.
API_V1_PREFIX: Final = "/api/v1/"

#: §2.5's slug for a request that found every read connection busy.
READ_POOL_EXHAUSTED: Final = "read_pool_exhausted"

#: The fixed text of that error. It names nothing about the request.
READ_POOL_EXHAUSTED_MESSAGE: Final = (
    "The server is busy reading the database. Try again in a few seconds."
)

#: ``Retry-After`` on the answer, in whole seconds: one checkout bound.
RETRY_AFTER_S: Final = math.ceil(API_READ_CHECKOUT_TIMEOUT_S)

#: The OpenAPI entry the ``/api/v1`` router declares for every route.
READ_POOL_RESPONSES: Final[dict[int | str, dict[str, Any]]] = {
    503: {
        "description": (
            "Every read connection stayed busy for the request's checkout bound: "
            "`read_pool_exhausted` in the §2.5 envelope, with `Retry-After`. "
            "Transient; the same request succeeds once a connection is free."
        ),
        "content": {
            "application/json": {
                "example": {
                    "error": {
                        "code": READ_POOL_EXHAUSTED,
                        "message": READ_POOL_EXHAUSTED_MESSAGE,
                        "detail": None,
                    }
                }
            }
        },
    }
}


class ApiReadCheckoutMiddleware:
    """Bound the read-pool checkout of every ``/api/v1`` HTTP request.

    Pure ASGI, so the request runs in the same task that set the bound and the
    context variable reaches every read session it opens. Only ``http`` scopes
    are bounded: a WebSocket connection is long-lived and its reads are not a
    request a client is waiting on in the same way.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and str(scope.get("path", "")).startswith(API_V1_PREFIX):
            with bounded_read_checkout(API_READ_CHECKOUT_TIMEOUT_S):
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def read_pool_exhausted_handler(request: Request, exc: Exception) -> Response:
    """Answer a request that found every read connection busy (§2.5)."""
    waited_s = exc.waited_s if isinstance(exc, ReadPoolExhausted) else None
    counters.increment(READ_POOL_EXHAUSTIONS)
    logger.warning(
        "read_pool_exhausted",
        method=request.method,
        path=request.url.path,
        waited_s=None if waited_s is None else round(waited_s, 3),
        timeout_s=API_READ_CHECKOUT_TIMEOUT_S,
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "error": {
                "code": READ_POOL_EXHAUSTED,
                "message": READ_POOL_EXHAUSTED_MESSAGE,
                "detail": None,
            }
        },
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )
