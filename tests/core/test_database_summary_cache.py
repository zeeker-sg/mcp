"""
Tests for #6c / #10 — DatabaseSummaryCache: TTL caching + single-flight.

Asserts:
- Cache hit: second get_database call for the same DB within TTL makes no
  additional upstream HTTP request.
- TTL expiry: after TTL, a new upstream fetch occurs.
- Single-flight: concurrent get_database calls for the same DB share one fetch.
- Stale-on-error: if a refresh fails, the cached value is served.
- Singleton + contextvar lifecycle (bind/reset/clear_singleton).
- force_refresh bypasses TTL.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import pytest_httpx

from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient


def _db_url(name: str) -> str:
    base = config.UPSTREAM_URL.rstrip("/")
    return f"{base}/{name}.json"


def _sample_payload() -> dict:
    return {
        "tables": [
            {
                "name": "judgments",
                "hidden": False,
                "count": 219,
                "columns": ["id", "citation", "case_name", "source_url"],
                "primary_keys": ["id"],
                "fts_table": "judgments_fts",
            },
        ]
    }


@pytest.fixture
async def cache_and_client(httpx_mock: pytest_httpx.HTTPXMock):
    """Bind a DatabaseSummaryCache wrapping a DatasetteClient."""
    httpx_mock.add_response(
        url=_db_url("zeeker-judgements"), json=_sample_payload(), is_reusable=True
    )
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)
        cache = DatabaseSummaryCache(dc, ttl=300)
        cache_token = DatabaseSummaryCache.bind(cache)
        yield cache, dc
        DatabaseSummaryCache.reset(cache_token)
        DatasetteClient.reset(token)
        DatabaseSummaryCache.clear_singleton()


async def test_cache_hit_no_second_fetch(cache_and_client, httpx_mock: pytest_httpx.HTTPXMock):
    """Second get_database within TTL makes no additional upstream request."""
    cache, _ = cache_and_client

    result1 = await cache.get_database("zeeker-judgements")
    assert result1.tables[0].name == "judgments"

    result2 = await cache.get_database("zeeker-judgements")
    assert result2.tables[0].name == "judgments"

    # Only one upstream request should have been made.
    db_requests = [
        r for r in httpx_mock.get_requests() if str(r.url) == _db_url("zeeker-judgements")
    ]
    assert len(db_requests) == 1, f"expected 1 upstream fetch, got {len(db_requests)}"


async def test_ttl_expiry_triggers_refetch(cache_and_client, httpx_mock: pytest_httpx.HTTPXMock):
    """After TTL expires, a new upstream fetch occurs."""
    cache, _ = cache_and_client
    cache._ttl = 0  # expire immediately

    await cache.get_database("zeeker-judgements")
    await cache.get_database("zeeker-judgements")

    db_requests = [
        r for r in httpx_mock.get_requests() if str(r.url) == _db_url("zeeker-judgements")
    ]
    assert len(db_requests) == 2, f"expected 2 fetches with TTL=0, got {len(db_requests)}"


async def test_single_flight_concurrent_misses(
    cache_and_client, httpx_mock: pytest_httpx.HTTPXMock
):
    """Concurrent get_database calls for the same DB share one fetch (single-flight)."""
    cache, _ = cache_and_client

    # Fire 8 concurrent calls — the 8-parallel-search burst pattern from #6.
    results = await asyncio.gather(*[cache.get_database("zeeker-judgements") for _ in range(8)])

    # All results are the same object (or equivalent).
    assert all(r.tables[0].name == "judgments" for r in results)

    # Only one upstream fetch.
    db_requests = [
        r for r in httpx_mock.get_requests() if str(r.url) == _db_url("zeeker-judgements")
    ]
    assert len(db_requests) == 1, (
        f"single-flight should share 1 fetch for 8 concurrent calls, got {len(db_requests)}"
    )


async def test_expired_summary_never_served_after_failed_refresh(
    httpx_mock: pytest_httpx.HTTPXMock,
):
    """PUB-1 (stale decisions never permit access): once the TTL has expired,
    a failed refresh re-raises like a cold miss — the cached summary, which may
    still show a table or field upstream has since hidden, is NOT served."""
    from mcp_zeeker.core.datasette_client import UpstreamCallFailed

    httpx_mock.add_response(url=_db_url("zeeker-judgements"), json=_sample_payload())

    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)
        cache = DatabaseSummaryCache(dc, ttl=0)  # always stale → always refresh
        cache_token = DatabaseSummaryCache.bind(cache)
        try:
            result1 = await cache.get_database("zeeker-judgements")
            assert result1.tables[0].name == "judgments"

            # Refresh fails (retry-once means 2x 502 responses).
            httpx_mock.add_response(url=_db_url("zeeker-judgements"), status_code=502)
            httpx_mock.add_response(url=_db_url("zeeker-judgements"), status_code=502)
            with pytest.raises(UpstreamCallFailed):
                await cache.get_database("zeeker-judgements")
        finally:
            DatabaseSummaryCache.reset(cache_token)
            DatasetteClient.reset(token)
            DatabaseSummaryCache.clear_singleton()


async def test_waiters_behind_a_refresh_read_the_new_summary_not_the_expired_one(
    httpx_mock: pytest_httpx.HTTPXMock,
):
    """PUB-1: a caller arriving while a refresh is in flight waits for it
    (single-flight: still one upstream request) instead of being handed the
    expired summary."""
    import anyio

    gate = anyio.Event()
    calls = {"n": 0}
    first = _sample_payload()
    second = {"tables": [{**first["tables"][0], "columns": ["id", "case_name"]}]}

    async def _respond(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=first)
        await gate.wait()
        return httpx.Response(200, json=second)

    httpx_mock.add_callback(_respond, url=_db_url("zeeker-judgements"), is_reusable=True)

    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        cache = DatabaseSummaryCache(dc, ttl=300)
        await cache.get_database("zeeker-judgements")
        cache._last_fetch["zeeker-judgements"] = float("-inf")  # expire it
        results: list = []

        async def _reader() -> None:
            results.append(await cache.get_database("zeeker-judgements"))

        async with anyio.create_task_group() as tg:
            tg.start_soon(_reader)
            tg.start_soon(_reader)
            await anyio.sleep(0.05)
            assert results == []  # nobody got the expired summary
            gate.set()

    assert calls["n"] == 2  # one initial fetch + ONE shared refresh
    assert [r.tables[0].columns for r in results] == [["id", "case_name"]] * 2


async def test_force_refresh_bypasses_ttl(cache_and_client, httpx_mock: pytest_httpx.HTTPXMock):
    """force_refresh triggers a new upstream fetch even within TTL."""
    cache, _ = cache_and_client

    # Reusable responses only: a single-use response registered after a
    # reusable one leaves response-consumption order implementation-defined
    # and could strand an unconsumed mock at teardown (spurious CI error).
    httpx_mock.add_response(
        url=_db_url("zeeker-judgements"), json=_sample_payload(), is_reusable=True
    )

    await cache.get_database("zeeker-judgements")
    before = len(
        [r for r in httpx_mock.get_requests() if str(r.url) == _db_url("zeeker-judgements")]
    )
    assert before == 1, f"expected 1 fetch on first get_database, got {before}"

    await cache.force_refresh("zeeker-judgements")

    after = len(
        [r for r in httpx_mock.get_requests() if str(r.url) == _db_url("zeeker-judgements")]
    )
    assert after > before, (
        f"force_refresh must hit upstream again (had {before} fetches, still {after})"
    )


async def test_cache_isolated_per_context(httpx_mock: pytest_httpx.HTTPXMock):
    """Each contextvar-bound cache is independent (test isolation)."""
    httpx_mock.add_response(
        url=_db_url("zeeker-judgements"), json=_sample_payload(), is_reusable=True
    )

    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)

        cache1 = DatabaseSummaryCache(dc, ttl=300)
        token1 = DatabaseSummaryCache.bind(cache1)
        assert DatabaseSummaryCache.current() is cache1
        # Actually fetch to consume the mocked response.
        await cache1.get_database("zeeker-judgements")

        cache2 = DatabaseSummaryCache(dc, ttl=300)
        token2 = DatabaseSummaryCache.bind(cache2)
        assert DatabaseSummaryCache.current() is cache2

        DatabaseSummaryCache.reset(token2)
        assert DatabaseSummaryCache.current() is cache1

        DatabaseSummaryCache.reset(token1)
        DatasetteClient.reset(token)
        DatabaseSummaryCache.clear_singleton()


async def test_waiters_behind_a_failed_refresh_share_its_failure(
    httpx_mock: pytest_httpx.HTTPXMock,
):
    """PUB-1 + single-flight: callers queued behind a refresh that fails get
    that failure; they do not each retry upstream in turn (no extra dispatch)
    and never fall back to the expired summary."""
    import anyio

    from mcp_zeeker.core.datasette_client import UpstreamCallFailed

    gate = anyio.Event()
    calls = {"n": 0}
    healthy = {"v": False}

    async def _respond(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1 or healthy["v"]:
            return httpx.Response(200, json=_sample_payload())
        await gate.wait()
        return httpx.Response(502)

    httpx_mock.add_callback(_respond, url=_db_url("zeeker-judgements"), is_reusable=True)

    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        cache = DatabaseSummaryCache(DatasetteClient(http), ttl=300)
        await cache.get_database("zeeker-judgements")
        cache._last_fetch["zeeker-judgements"] = float("-inf")  # expire it
        outcomes: list[str] = []

        async def _reader() -> None:
            try:
                await cache.get_database("zeeker-judgements")
                outcomes.append("served")
            except UpstreamCallFailed:
                outcomes.append("failed")

        async with anyio.create_task_group() as tg:
            for _ in range(3):
                tg.start_soon(_reader)
            await anyio.sleep(0.05)
            gate.set()

        assert outcomes == ["failed"] * 3
        refresh_requests = calls["n"] - 1
        assert refresh_requests <= 2  # ONE refresh (DatasetteClient retries once)

        # A later caller is not poisoned: it starts its own refresh.
        healthy["v"] = True
        await anyio.sleep(0.001)
        summary = await cache.get_database("zeeker-judgements")
        assert summary.tables[0].name == "judgments"
