"""PERF-1 — describe_table / query_table stop re-reading upstream metadata.

Before: `describe_table` fetched `/{db}.json` twice on a cold call and
`/{db}/_zeeker_schemas.json` on EVERY call; `query_table` re-read
`_zeeker_schemas.json` on every call. Now the summary read goes through
`DatabaseSummaryCache` and the column-type read is a second TTL'd,
single-flight entry of the same cache.

What must NOT change (PUB-1 / DISC-05): an expired entry is never served, and
a hidden identifier causes exactly the upstream requests a nonexistent one does.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient, UpstreamCallFailed
from tests.perf.harness import legacy_env

JUDGMENTS = {"database": "zeeker-judgements", "table": "judgments"}
SCHEMAS = "/zeeker-judgements/_zeeker_schemas.json"
SUMMARY = "/zeeker-judgements.json"


def age_caches() -> None:
    """Warm -> expired: age every summary and column-type entry past its TTL."""
    cache = DatabaseSummaryCache.current()
    for store in (cache._last_fetch, cache._types_last_fetch):
        for key in list(store):
            store[key] -= cache._ttl + 1


async def call(env, tool, args):
    env.upstream.reset_records()
    result = await env.client.call_tool(tool, args, raise_on_error=False)
    return result, Counter(env.upstream.paths)


# -- fewer requests ------------------------------------------------------------


async def test_describe_table_reads_each_upstream_document_once() -> None:
    async with legacy_env() as env:
        cold, paths = await call(env, "describe_table", JUDGMENTS)
        assert not cold.is_error
        assert paths == Counter({SUMMARY: 1, SCHEMAS: 1, "/-/metadata.json": 1})
        warm, paths = await call(env, "describe_table", JUDGMENTS)
        assert not warm.is_error
        assert paths == Counter(), "a warm describe_table makes no upstream request"
        assert warm.structured_content["data"] == cold.structured_content["data"]


async def test_query_table_reads_the_column_types_once_per_ttl() -> None:
    async with legacy_env() as env:
        _, cold = await call(env, "query_table", JUDGMENTS)
        assert cold == Counter({SUMMARY: 1, SCHEMAS: 1, "/zeeker-judgements/judgments.json": 1})
        _, warm = await call(env, "query_table", JUDGMENTS)
        assert warm == Counter({"/zeeker-judgements/judgments.json": 1})


async def test_concurrent_cold_calls_share_one_read_of_each_document() -> None:
    async with legacy_env(latency_s=0.01) as env:
        env.upstream.reset_records()
        results = await asyncio.gather(
            *(
                env.client.call_tool(tool, JUDGMENTS, raise_on_error=False)
                for tool in ("describe_table", "query_table") * 10
            )
        )
        assert not any(r.is_error for r in results)
        paths = Counter(env.upstream.paths)
        assert paths[SUMMARY] == 1 and paths[SCHEMAS] == 1 and paths["/-/metadata.json"] == 1


async def test_an_expired_entry_is_read_again() -> None:
    async with legacy_env() as env:
        await call(env, "describe_table", JUDGMENTS)
        age_caches()
        result, paths = await call(env, "describe_table", JUDGMENTS)
        assert not result.is_error
        # The summary and the column types are refreshed; the (descriptions-only)
        # metadata document keeps its own, longer TTL.
        assert paths == Counter({SUMMARY: 1, SCHEMAS: 1})


# -- never an expired answer ---------------------------------------------------


@pytest.mark.parametrize("tool", ["describe_table", "query_table"])
async def test_expired_summary_with_upstream_down_fails_instead_of_serving_stale(tool) -> None:
    async with legacy_env() as env:
        warm, _ = await call(env, tool, JUDGMENTS)
        assert not warm.is_error
        age_caches()
        env.upstream.failures[SUMMARY] = 500
        result, _ = await call(env, tool, JUDGMENTS)
        # The call fails; the expired summary is not used to answer. (The
        # error text of these two tools is not yet a fixed literal: tracked
        # as a separate finding, not changed here.)
        assert result.is_error
        assert result.structured_content is None
        assert "column_types" not in result.content[0].text


async def test_a_summary_that_hides_the_table_closes_it_after_expiry() -> None:
    """Upstream hides the table: the next call after expiry sees it as unknown."""
    async with legacy_env() as env:
        warm, _ = await call(env, "describe_table", JUDGMENTS)
        assert not warm.is_error
        age_caches()
        original = env.upstream._route

        def hidden(request):
            response = original(request)
            if request.url.path == SUMMARY:
                body = json.loads(response.content)
                for t in body["tables"]:
                    if t["name"] == "judgments":
                        t["hidden"] = True
                return type(response)(200, json=body)
            return response

        env.upstream._route = hidden
        result, _ = await call(env, "describe_table", JUDGMENTS)
        assert result.is_error and result.content[0].text.startswith("unknown_table")


class _TypesClient:
    """A stand-in client: the column-type read is scripted."""

    def __init__(self) -> None:
        self.script: list = []
        self.calls = 0

    async def read_column_types(self, database: str):
        self.calls += 1
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


async def test_expired_column_types_are_never_served() -> None:
    client = _TypesClient()
    cache = DatabaseSummaryCache(client, ttl=300)  # type: ignore[arg-type]
    client.script = [{"judgments": {"year": "INTEGER"}}, UpstreamCallFailed("down", status=503)]
    assert await cache.get_column_types("zeeker-judgements") == {"judgments": {"year": "INTEGER"}}
    assert await cache.get_column_types("zeeker-judgements") == {"judgments": {"year": "INTEGER"}}
    assert client.calls == 1
    age_cache = cache._types_last_fetch
    for key in age_cache:
        age_cache[key] -= 301
    # The refresh fails: the documented fallback (config types) applies; the
    # expired copy is not served, and the failure is not cached.
    assert await cache.get_column_types("zeeker-judgements") == {}
    client.script = [{"judgments": {"year": "TEXT"}}]
    assert await cache.get_column_types("zeeker-judgements") == {"judgments": {"year": "TEXT"}}
    assert client.calls == 3


async def test_a_failed_or_malformed_read_is_not_cached() -> None:
    client = _TypesClient()
    cache = DatabaseSummaryCache(client, ttl=300)  # type: ignore[arg-type]
    client.script = [
        UpstreamCallFailed("down", status=500),
        ValueError("bad"),
        {"t": {"c": "TEXT"}},
    ]
    assert await cache.get_column_types("pdpc") == {}
    assert await cache.get_column_types("pdpc") == {}
    assert await cache.get_column_types("pdpc") == {"t": {"c": "TEXT"}}
    assert client.calls == 3


async def test_a_missing_schema_table_is_a_definitive_answer() -> None:
    client = _TypesClient()
    cache = DatabaseSummaryCache(client, ttl=300)  # type: ignore[arg-type]
    client.script = [UpstreamCallFailed("no table", status=404)]
    assert await cache.get_column_types("pdpc") == {}
    assert await cache.get_column_types("pdpc") == {}
    assert client.calls == 1


async def test_only_allowed_databases_are_cached() -> None:
    client = _TypesClient()
    cache = DatabaseSummaryCache(client, ttl=300)  # type: ignore[arg-type]
    client.script = [{}, {}, {}]
    for name in ("a", "b", "c"):
        await cache.get_column_types(name)
    assert cache._types_last_fetch == {} and not cache._types_data


async def test_a_caller_that_gives_up_does_not_cancel_the_shared_read() -> None:
    gate = asyncio.Event()

    class Slow:
        calls = 0

        async def read_column_types(self, database: str):
            Slow.calls += 1
            await gate.wait()
            return {"t": {"c": "INTEGER"}}

    cache = DatabaseSummaryCache(Slow(), ttl=300)  # type: ignore[arg-type]
    first = asyncio.create_task(cache.get_column_types("pdpc"))
    await asyncio.sleep(0)
    first.cancel()
    gate.set()
    assert await cache.get_column_types("pdpc") == {"t": {"c": "INTEGER"}}
    assert Slow.calls == 1
    await cache.aclose()


async def test_the_client_wrapper_still_falls_back_to_empty() -> None:
    """`get_table_column_types` keeps its documented fail-soft contract."""
    async with legacy_env() as env:
        env.upstream.failures[SCHEMAS] = 500
        client = DatasetteClient.current()
        assert await client.get_table_column_types("zeeker-judgements") == {}
        with pytest.raises(UpstreamCallFailed):
            await client.read_column_types("zeeker-judgements")


# -- no presence side-channel --------------------------------------------------


@pytest.mark.parametrize("warm_first", [False, True], ids=["cold", "warm"])
async def test_hidden_and_unknown_table_cause_the_same_upstream_requests(warm_first) -> None:
    hidden = {"database": "zeeker-judgements", "table": "_zeeker_schemas"}
    unknown = {"database": "zeeker-judgements", "table": "no_such_table"}
    seen = {}
    texts = {}
    for label, args in (("hidden", hidden), ("unknown", unknown)):
        for tool in ("describe_table", "query_table"):
            async with legacy_env() as env:
                if warm_first:
                    await call(env, tool, JUDGMENTS)
                result, paths = await call(env, tool, args)
                assert result.is_error
                seen[(label, tool)] = paths
                texts[(label, tool)] = result.content[0].text.replace(args["table"], "<t>")
    for tool in ("describe_table", "query_table"):
        assert seen[("hidden", tool)] == seen[("unknown", tool)]
        assert texts[("hidden", tool)] == texts[("unknown", tool)]
        # A rejected table never reads the column types.
        assert SCHEMAS not in seen[("hidden", tool)]


@pytest.mark.parametrize("warm_first", [False, True], ids=["cold", "warm"])
async def test_hidden_and_unknown_column_cause_the_same_upstream_requests(warm_first) -> None:
    some_hidden = "id"  # globally hidden (config.HIDDEN_COLUMNS["*"]) but present upstream
    assert some_hidden in config.HIDDEN_COLUMNS["*"]
    seen = {}
    for label, column in (("hidden", some_hidden), ("unknown", "no_such_column")):
        async with legacy_env() as env:
            if warm_first:
                await call(env, "query_table", JUDGMENTS)
            result, paths = await call(env, "query_table", {**JUDGMENTS, "sort": column})
            assert result.is_error and result.content[0].text.startswith("unknown_column")
            seen[label] = paths
    assert seen["hidden"] == seen["unknown"]
    assert SCHEMAS not in seen["hidden"]
