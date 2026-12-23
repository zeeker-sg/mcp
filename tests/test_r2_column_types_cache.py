"""R12 (second review) at the column-type cache (PERF-1, level 11).

Invariant: a decoded column-type map is cached only if it has the shape the
callers rely on ({table: {column: type}}, names non-empty strings, types
strings). A malformed read takes the documented fallback WITHOUT being
cached, so the very next call reads upstream again and picks up a corrected
schema; a well-formed read is cached for the TTL as before.

Before the fix a `column_definitions` cell holding the JSON text `[]` was
cached as a list for `judgments`: `describe_table` and `query_table` failed
building their type mapping, and kept failing for the five-minute TTL after
upstream recovered, with no further schema read.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter

import httpx
import pytest

from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from tests.perf.harness import legacy_env
from tests.test_r2_column_types_shape import _ALL_BAD, GOOD, SCHEMAS, J, _payload

_EMPTY = {"columns": ["resource_name", "column_definitions"], "rows": []}


def _route_schemas(env, state: dict) -> None:
    original = env.upstream._table

    def table(db, name, params):
        if name == "_zeeker_schemas":
            return httpx.Response(200, json=state["body"])
        return original(db, name, params)

    env.upstream._table = table


async def _call(env, tool):
    env.upstream.reset_records()
    result = await env.client.call_tool(tool, J, raise_on_error=False)
    return result, Counter(env.upstream.paths)


def _types(result) -> dict[str, str]:
    return {c["name"]: c["type"] for c in result.structured_content["data"][0]["columns"]}


async def _fallback_types() -> dict[str, str]:
    async with legacy_env() as env:
        _route_schemas(env, {"body": _EMPTY})
        result, _ = await _call(env, "describe_table")
        return _types(result)


def _cached_types() -> dict:
    return dict(DatabaseSummaryCache.current()._types_data)


def _age() -> None:
    cache = DatabaseSummaryCache.current()
    for store in (cache._last_fetch, cache._types_last_fetch):
        for key in list(store):
            store[key] -= cache._ttl + 1


@pytest.mark.parametrize("body", _ALL_BAD.values(), ids=_ALL_BAD.keys())
async def test_cold_malformed_read_is_not_cached_and_recovers_next_call(body) -> None:
    fallback = await _fallback_types()
    async with legacy_env() as env:
        state = {"body": body}
        _route_schemas(env, state)
        first, paths = await _call(env, "describe_table")
        assert not first.is_error, first.content[0].text
        assert _types(first) == fallback
        assert paths[SCHEMAS] == 1
        assert _cached_types() == {}, "nothing malformed is cached"

        again, paths = await _call(env, "query_table")
        assert not again.is_error, again.content[0].text
        assert paths[SCHEMAS] == 1, "the next call reads the schema again"

        state["body"] = _payload(json.dumps(GOOD))
        recovered, paths = await _call(env, "describe_table")
        assert paths[SCHEMAS] == 1
        assert _types(recovered)["citation"] == "MARKTYPE"
        warm, paths = await _call(env, "query_table")
        assert not warm.is_error
        assert paths[SCHEMAS] == 0, "a well-formed read is cached as before"


@pytest.mark.parametrize(
    "body",
    [_payload("[]"), _payload(json.dumps(json.dumps(GOOD)))],
    ids=["json_list", "json_string_of_json"],
)
async def test_warm_entry_expiring_into_a_malformed_read(body) -> None:
    """Warm good entry → expired → malformed upstream: the fallback is
    served, the expired entry is not, nothing malformed replaces it, and
    the next call reads again."""
    fallback = await _fallback_types()
    async with legacy_env() as env:
        state = {"body": _payload(json.dumps(GOOD))}
        _route_schemas(env, state)
        warm, _ = await _call(env, "describe_table")
        assert _types(warm)["citation"] == "MARKTYPE"
        _age()
        state["body"] = body
        result, paths = await _call(env, "describe_table")
        assert not result.is_error
        assert paths[SCHEMAS] == 1
        assert _types(result) == fallback
        assert all(
            isinstance(v, dict) and all(isinstance(t, str) for t in v.values())
            for types in _cached_types().values()
            for v in types.values()
        )
        _, paths = await _call(env, "query_table")
        assert paths[SCHEMAS] == 1


async def test_concurrent_callers_of_a_malformed_read_all_fall_back() -> None:
    async with legacy_env(latency_s=0.01) as env:
        state = {"body": _payload("[]")}
        _route_schemas(env, state)
        env.upstream.reset_records()
        results = await asyncio.gather(
            *(
                env.client.call_tool(tool, J, raise_on_error=False)
                for tool in ("describe_table", "query_table") * 5
            )
        )
        assert not any(r.is_error for r in results)
        assert _cached_types() == {}
        state["body"] = _payload(json.dumps(GOOD))
        recovered, paths = await _call(env, "describe_table")
        assert paths[SCHEMAS] == 1
        assert _types(recovered)["citation"] == "MARKTYPE"
