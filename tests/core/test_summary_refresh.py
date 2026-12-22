"""PERF-1 — a database summary refresh outlives the caller that started it.

The refresh is shared by every caller of that database. If the first
caller's deadline cancelled it, a summary slower than the search deadline
could never be cached: each search would cancel the fetch and the next one
would start it again. So the refresh runs in its own bounded task; a caller
that runs out of time stops WAITING, and the refresh still lands.
"""

from __future__ import annotations

import asyncio

import anyio
import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient, QueryTimeoutError, UpstreamCallFailed
from mcp_zeeker.core.http_client import build_http_client
from tests.perf.catalog_upstream import CatalogUpstream

pytestmark = pytest.mark.strict_fts_index

DB = "sglawwatch"


@pytest.fixture
async def env():
    upstream = CatalogUpstream()
    async with build_http_client(transport=httpx.MockTransport(upstream)) as http:
        cache = DatabaseSummaryCache(DatasetteClient(http), ttl=300)
        try:
            yield upstream, cache, http
        finally:
            await cache.aclose()


async def test_refresh_survives_the_cancellation_of_the_caller_that_started_it(env) -> None:
    upstream, cache, http = env
    upstream.slow_summary(DB, 0.15)
    with anyio.move_on_after(0.03) as scope:
        await cache.get_database(DB)
    assert scope.cancelled_caught, "the caller gave up"
    assert upstream.cancelled == 0, "its refresh was not cancelled"
    # A later caller joins the SAME refresh: still one upstream request.
    summary = await cache.get_database(DB)
    assert summary.tables
    assert upstream.summaries() == [DB]
    assert http.upstream_limiter.in_flight_total == 0


async def test_refresh_lands_with_no_caller_left_waiting(env) -> None:
    upstream, cache, _ = env
    upstream.slow_summary(DB, 0.08)
    with anyio.move_on_after(0.02):
        await cache.get_database(DB)
    await asyncio.sleep(0.15)
    upstream.reset_records()
    await cache.get_database(DB)
    assert upstream.summaries() == [], "served from the cache the abandoned refresh filled"


async def test_concurrent_callers_share_one_refresh_and_its_failure(env) -> None:
    upstream, cache, _ = env
    upstream.slow_summary(DB, 0.05)
    upstream.fail_summary(DB, 500)
    results = await asyncio.gather(
        *(cache.get_database(DB) for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, UpstreamCallFailed) for r in results)
    assert upstream.summaries() == [DB], "one request, one failure, shared by all five"
    # The failure is not cached: the next caller tries again.
    upstream._fail.clear()
    assert (await cache.get_database(DB)).tables
    assert upstream.summaries() == [DB, DB]


async def test_refresh_has_its_own_ceiling(env, monkeypatch) -> None:
    """Not cancelled by callers, so bounded on its own: a refresh that hangs
    ends as a timeout failure and releases its slot."""
    upstream, cache, http = env
    monkeypatch.setattr(config, "DATABASE_SUMMARY_REFRESH_TIMEOUT_S", 0.05)
    upstream.hang_summary(DB)
    with pytest.raises(QueryTimeoutError):
        await cache.get_database(DB)
    assert upstream.cancelled == 1
    assert http.upstream_limiter.in_flight_total == 0


async def test_refresh_does_not_inherit_the_callers_context(env) -> None:
    """The shared refresh must not run under the first caller's deadline,
    work class or admission tally."""
    from mcp_zeeker.core import deadline
    from mcp_zeeker.core.upstream_limiter import DIRECT, SEARCH, upstream_work_class

    upstream, cache, http = env
    seen = {}
    real_send = type(http).send

    async def spy(self, request, **kwargs):
        from mcp_zeeker.core.upstream_limiter import current_work_class

        seen["class"] = current_work_class()
        seen["remaining"] = deadline.remaining()
        return await real_send(self, request, **kwargs)

    type(http).send = spy
    try:
        with upstream_work_class(SEARCH), deadline.budget(5.0):
            await cache.get_database(DB)
    finally:
        type(http).send = real_send
    assert seen["class"] == DIRECT
    # Its own ceiling (12 s by default), not what is left of the caller's 5 s.
    assert seen["remaining"] is not None and seen["remaining"] > 5.0


async def test_aclose_cancels_an_in_flight_refresh(env) -> None:
    upstream, cache, http = env
    upstream.hang_summary(DB)
    with anyio.move_on_after(0.02):
        await cache.get_database(DB)
    assert upstream.in_flight == 1
    await cache.aclose()
    assert upstream.in_flight == 0 and upstream.cancelled == 1
    assert http.upstream_limiter.in_flight_total == 0
