"""PERF-1 — a database summary refresh outlives the caller that started it.

The refresh is shared by every caller of that database. If the first
caller's deadline cancelled it, a summary slower than the search deadline
could never be cached: each search would cancel the fetch and the next one
would start it again. So the refresh runs in its own bounded task; a caller
that runs out of time stops WAITING, and the refresh still lands.

Virtual clock (tests/perf/virtual_clock.py): exact timings, no real waiting.
"""

from __future__ import annotations

import asyncio
import contextlib

import anyio
import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient, QueryTimeoutError, UpstreamCallFailed
from mcp_zeeker.core.http_client import build_http_client
from mcp_zeeker.core.upstream_limiter import DIRECT, SEARCH, current_work_class, upstream_work_class
from tests.perf.catalog_upstream import CatalogUpstream
from tests.perf.virtual_clock import run_virtual, virtual_now

pytestmark = pytest.mark.strict_fts_index

DB = "sglawwatch"


@contextlib.asynccontextmanager
async def _env():
    upstream = CatalogUpstream()
    async with build_http_client(transport=httpx.MockTransport(upstream)) as http:
        cache = DatabaseSummaryCache(DatasetteClient(http), ttl=300)
        try:
            yield upstream, cache, http
        finally:
            await cache.aclose()


def test_refresh_survives_the_cancellation_of_the_caller_that_started_it() -> None:
    async def main():
        async with _env() as (upstream, cache, http):
            upstream.slow_summary(DB, 3.0)
            with anyio.move_on_after(1.0) as scope:
                await cache.get_database(DB)
            assert scope.cancelled_caught, "the caller gave up"
            assert upstream.cancelled == 0, "its refresh was not cancelled"
            # A later caller joins the SAME refresh: still one upstream request.
            summary = await cache.get_database(DB)
            assert summary.tables and virtual_now() == pytest.approx(3.0)
            assert upstream.summaries() == [DB]
            assert http.upstream_limiter.in_flight_total == 0

    run_virtual(main)


def test_refresh_lands_with_no_caller_left_waiting() -> None:
    async def main():
        async with _env() as (upstream, cache, _):
            upstream.slow_summary(DB, 3.0)
            with anyio.move_on_after(1.0):
                await cache.get_database(DB)
            await asyncio.sleep(2.5)
            upstream.reset_records()
            started = virtual_now()
            await cache.get_database(DB)
            assert virtual_now() == started
            assert upstream.summaries() == [], "served from what the abandoned refresh cached"

    run_virtual(main)


def test_concurrent_callers_share_one_refresh_and_its_failure() -> None:
    async def main():
        async with _env() as (upstream, cache, _):
            upstream.slow_summary(DB, 0.5)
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

    run_virtual(main)


def test_refresh_has_its_own_ceiling() -> None:
    """Not cancelled by callers, so bounded on its own: a refresh that hangs
    ends as a timeout failure and releases its slot."""

    async def main():
        async with _env() as (upstream, cache, http):
            upstream.hang_summary(DB)
            with pytest.raises(QueryTimeoutError):
                await cache.get_database(DB)
            assert virtual_now() == pytest.approx(config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S)
            assert upstream.cancelled == 1
            assert http.upstream_limiter.in_flight_total == 0

    run_virtual(main)


def test_refresh_does_not_inherit_the_callers_context() -> None:
    """The shared refresh must not run under the first caller's deadline or
    work class: it gets its own ceiling and the direct class."""

    async def main():
        async with _env() as (upstream, cache, http):
            seen = {}
            real_send = type(http).send

            async def spy(self, request, **kwargs):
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
            assert seen["remaining"] == pytest.approx(config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S)

    run_virtual(main)


def test_aclose_cancels_an_in_flight_refresh() -> None:
    async def main():
        async with _env() as (upstream, cache, http):
            upstream.hang_summary(DB)
            with anyio.move_on_after(1.0):
                await cache.get_database(DB)
            assert upstream.in_flight == 1
            await cache.aclose()
            assert upstream.in_flight == 0 and upstream.cancelled == 1
            assert http.upstream_limiter.in_flight_total == 0

    run_virtual(main)
