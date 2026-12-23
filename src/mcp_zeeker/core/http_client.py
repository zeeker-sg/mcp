# src/mcp_zeeker/core/http_client.py
# Source: 01-PATTERNS.md "src/mcp_zeeker/core/http_client.py" section
# (extracted from Pattern A lines 247–258)
from __future__ import annotations

import httpx
import structlog

from mcp_zeeker import config
from mcp_zeeker.core.upstream_limiter import (
    UpstreamLimiter,
    current_work_class,
    record_admission,
)

logger = structlog.get_logger()


class LimitedAsyncClient(httpx.AsyncClient):
    """The process-lifetime upstream client: every request holds a limiter slot.

    PERF-1: `send()` is the one method every httpx request path funnels
    through (`request`, `get`, ...), so overriding it gates every upstream
    request made with this client — `DatasetteClient`, the direct
    `MetadataCache` read, and anything added later — including requests that
    env-configured proxy mounts would route past a wrapped transport.

    The slot is held for the whole exchange INCLUDING the body read (a
    non-streaming `send()` reads the body before returning), so open
    connections never exceed the limiter total. Each retry attempt in
    `DatasetteClient._request_with_retry` is a separate `send()`, so the
    retry back-off sleep holds no slot.
    """

    def __init__(self, *, upstream_limiter: UpstreamLimiter, **kwargs) -> None:
        super().__init__(**kwargs)
        self.upstream_limiter = upstream_limiter
        # PERF-1 capacity gate ("zero pool timeouts"): upstream connection-pool
        # acquisition timeouts of this process-lifetime client, counted HERE,
        # before any caller translates the exception (DatasetteClient maps every
        # httpx timeout to `query_timeout`; MetadataCache lets it propagate).
        # Monotonic; read by the in-process capacity harness and carried in
        # the `upstream_pool_timeout` event for operators.
        self.pool_timeouts = 0

    async def send(self, request: httpx.Request, *, stream: bool = False, **kwargs):
        if stream:
            # A streamed response outlives send(); the slot would be released
            # before the body is read. This connector reads JSON eagerly.
            raise RuntimeError("streaming upstream responses is not supported")
        work_class = current_work_class()
        async with self.upstream_limiter.slot(work_class) as admission:
            record_admission(admission)
            try:
                return await super().send(request, stream=False, **kwargs)
            except httpx.PoolTimeout:
                self.pool_timeouts += 1
                emit_upstream_pool_timeout(work_class, self.pool_timeouts)
                raise


def emit_upstream_pool_timeout(work_class: str, total: int) -> None:
    """One `upstream_pool_timeout` event per pool-acquisition timeout (fields
    locked in `config.UPSTREAM_POOL_TIMEOUT_FIELDS`; request_id and ip_prefix
    come from the contextvars). A fixed work-class label and a count only —
    never the URL, its query, or anything else the caller sent."""
    logger.warning(
        "upstream_pool_timeout",
        work_class=work_class,
        pool_timeouts_total=total,
    )


def build_headers() -> dict[str, str]:
    """Upstream request headers. Adds the owner full-access bearer token
    (UPSTREAM_TOKEN) when configured so the upstream strip-columns
    lockdown exempts this server — without it, heavy-column retrieval
    gets stripped JSON and 403'd CSV/FTS endpoints."""
    headers = {"User-Agent": config.USER_AGENT}
    if config.UPSTREAM_TOKEN:
        headers["Authorization"] = f"Bearer {config.UPSTREAM_TOKEN}"
    return headers


def build_upstream_limiter() -> UpstreamLimiter:
    """The one limiter for this process's upstream client (config-sized)."""
    return UpstreamLimiter(
        total=config.UPSTREAM_MAX_CONCURRENCY,
        direct_reserved=config.UPSTREAM_DIRECT_RESERVED,
        background_max=config.UPSTREAM_BACKGROUND_MAX,
    )


def build_http_client(*, transport: httpx.AsyncBaseTransport | None = None) -> LimitedAsyncClient:
    """Single factory for the process-lifetime upstream client.

    `transport` is a test seam (instrumented / mock transports); production
    passes nothing and gets httpx's pooled transport sized by `limits`.
    """
    return LimitedAsyncClient(
        upstream_limiter=build_upstream_limiter(),
        base_url=config.UPSTREAM_URL,
        timeout=httpx.Timeout(connect=1.0, read=10.0, write=2.0, pool=2.0),
        limits=httpx.Limits(
            # PERF-1: the limiter admits at most UPSTREAM_MAX_CONCURRENCY
            # requests process-wide, so the pool (limiter total + a small
            # headroom for sockets still closing after a cancellation) is
            # never the queue — a PoolTimeout cannot be caused by our own
            # load. Keepalive matches the limiter total so steady load
            # reuses connections instead of churning them.
            max_connections=config.UPSTREAM_MAX_CONNECTIONS,
            max_keepalive_connections=config.UPSTREAM_MAX_CONCURRENCY,
            keepalive_expiry=30.0,
        ),
        headers=build_headers(),
        transport=transport,
    )
