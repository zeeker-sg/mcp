"""
The production ASGI app, served in-process WITH its lifespan (PR 12 test helper).

The `asgi_client` fixture in conftest.py does not run the Starlette lifespan, so
every `/mcp/` request dies inside FastMCP's session manager. This helper:

* builds a FRESH FastMCP http app (`StreamableHTTPSessionManager.run()` may only
  be called once per instance) and points `mcp_zeeker.app` at it;
* replaces the upstream with the offline `FakeUpstream` from tests/perf/harness.py
  (every upstream request URL is recorded on `.urls`);
* enters `mcp_zeeker.app.lifespan` — the same cache/client bindings production uses;
* yields an `httpx.AsyncClient` over `ASGITransport` and the upstream.

`make_app(time_provider=...)` returns a Starlette app with the production routes
and middleware order but a rate limiter on an injectable clock, so limit tests
never sleep.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable

import httpx
from mcp.shared.inbound import encode_header_value
from starlette.applications import Starlette
from starlette.middleware import Middleware

import mcp_zeeker.app as appmod
from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.fragment_join import ParentPKCache
from mcp_zeeker.core.http_client import build_http_client
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.core.middleware.origin import OriginAllowlistMiddleware
from mcp_zeeker.core.middleware.protocol_errors import TransportErrorRedactionMiddleware
from mcp_zeeker.core.middleware.rate_limit import RateLimitMiddleware
from mcp_zeeker.core.middleware.request_id import RequestIdMiddleware
from mcp_zeeker.server import mcp
from tests.perf.harness import FakeUpstream

ACCEPT = "application/json, text/event-stream"
MODERN = "2026-07-28"
LEGACY = ("2025-06-18", "2025-11-25")


class RecordingUpstream(FakeUpstream):
    """FakeUpstream that also records each full upstream URL (tests only)."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.urls: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        return await super().__call__(request)


def make_app(time_provider: Callable[[], float] | None = None) -> Starlette:
    """Production routes + middleware order; optional fake-clock limiter."""
    kw = {} if time_provider is None else {"time_provider": time_provider}
    return Starlette(
        routes=appmod.app.routes,
        middleware=[
            Middleware(RequestIdMiddleware),
            Middleware(OriginAllowlistMiddleware, allowed_origins=config.ALLOWED_ORIGINS),
            Middleware(
                RateLimitMiddleware,
                burst=config.RATE_BURST,
                sustained_per_second=config.RATE_SUSTAINED_PER_SECOND,
                daily_limit=config.RATE_DAILY_LIMIT,
                store_cap=config.RATE_STORE_CAP,
                idle_ttl_seconds=config.RATE_IDLE_TTL_SECONDS,
                **kw,
            ),
        ],
    )


@contextlib.asynccontextmanager
async def served(
    monkeypatch, *, app=None, upstream: RecordingUpstream | None = None
) -> AsyncIterator[tuple[httpx.AsyncClient, RecordingUpstream]]:
    upstream = upstream or RecordingUpstream()
    fresh = mcp.http_app(path="/", stateless_http=True)
    monkeypatch.setattr(appmod, "mcp_app", fresh)
    monkeypatch.setattr(appmod, "_mcp_asgi", TransportErrorRedactionMiddleware(fresh))
    monkeypatch.setattr(
        appmod,
        "build_http_client",
        lambda: build_http_client(transport=httpx.MockTransport(upstream)),
    )
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    target = app or appmod.app
    try:
        async with appmod.lifespan(target):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=target), base_url="http://testserver"
            ) as client:
                yield client, upstream
    finally:
        for cls in (MetadataCache, DatasetteClient, DatabaseSummaryCache, ParentPKCache):
            cls.clear_singleton()


def modern_meta() -> dict:
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "pr12-test", "version": "1"},
    }


def rpc_request(
    version: str, method: str, params: dict | None = None, *, name: str | None = None
) -> tuple[dict, bytes]:
    """Headers and body for one JSON-RPC request on the given protocol path."""
    headers = {"content-type": "application/json", "accept": ACCEPT}
    params = dict(params or {})
    if version == MODERN:
        headers["mcp-protocol-version"] = MODERN
        headers["mcp-method"] = encode_header_value(method)
        if name is not None:
            headers["mcp-name"] = encode_header_value(name)
        params["_meta"] = modern_meta()
    else:
        headers["mcp-protocol-version"] = version
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return headers, body.encode()


def parse(resp: httpx.Response) -> dict:
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                return json.loads(line[5:].strip())
        raise AssertionError("no SSE data frame")
    return json.loads(resp.text)
