"""CAT-2 (review comment 20): a Boolean `limit` is rejected, not coerced.

Lax integer validation turns JSON `true` into 1 before `check_options` can
see it, so `list_databases(view="collections", limit=true)` returned one row.
Both Boolean values must fail with the fixed `invalid_query` literal and zero
upstream requests — in memory and over the real HTTP transport on every
protocol version the suite covers. Coercions that work today ("5", 1.0, "1.0")
keep working; "true" stays rejected. The served input schema is unchanged.
"""

from __future__ import annotations

import json

import pytest

from tests.perf.harness import legacy_env

# no_upstream_clients: any reach for a Datasette client or cache fails the
# call (patched in-process, so it also covers the live_server thread).
from tests.test_directory_view import _call, _text, no_upstream_clients  # noqa: F401
from tests.test_protocol_versions import (
    LEGACY_VERSIONS,
    MODERN_VERSION,
    _initialize_body,
    _modern_meta,
    _parse_response,
    _post,
    _post_modern,
)

LIMIT_LITERAL = "invalid_query: limit must be an integer from 1 to 20"


@pytest.mark.parametrize("value", [True, False])
async def test_boolean_limit_is_invalid_query_in_memory(value):
    async with legacy_env() as env:
        env.upstream.reset_records()
        result = await _call(env.client, view="collections", limit=value)
        assert result.is_error, result.structured_content
        assert _text(result).startswith(LIMIT_LITERAL), _text(result)
        assert env.upstream.paths == []


@pytest.mark.parametrize(
    ("value", "rows"),
    [("5", 5), (1.0, 1), ("1.0", 1), (5, 5)],
)
async def test_existing_limit_coercions_are_kept(value, rows):
    async with legacy_env() as env:
        result = await _call(env.client, view="collections", limit=value)
        assert not result.is_error, _text(result)
        assert len(result.structured_content["data"]) == rows
        assert env.upstream.paths == []


@pytest.mark.parametrize("value", ["true", "false", 2.5])
async def test_non_integer_limits_stay_rejected(value):
    async with legacy_env() as env:
        result = await _call(env.client, view="collections", limit=value)
        assert result.is_error
        assert _text(result).startswith(LIMIT_LITERAL)
        assert env.upstream.paths == []


def _call_body(value, *, modern: bool) -> dict:
    params: dict = {"name": "list_databases", "arguments": {"view": "collections", "limit": value}}
    if modern:
        params["_meta"] = _modern_meta()
    return {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}


def _tool_result(resp) -> dict:
    assert resp.status_code == 200, resp.text
    msg = _parse_response(resp)
    assert msg is not None and "result" in msg, msg
    return msg["result"]


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("version", [MODERN_VERSION, *LEGACY_VERSIONS])
def test_boolean_limit_is_invalid_query_over_transport(
    live_server,
    no_upstream_clients,  # noqa: F811
    version,
    value,
):
    if version == MODERN_VERSION:
        resp = _post_modern(live_server, _call_body(value, modern=True), mcp_name="list_databases")
    else:
        assert _post(live_server, _initialize_body(version)).status_code == 200
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": version,
        }
        resp = _post(live_server, _call_body(value, modern=False), headers)
    result = _tool_result(resp)
    text = " ".join(c.get("text", "") for c in result.get("content", []))
    assert result.get("isError") is True, json.dumps(result)[:400]
    assert text.startswith(LIMIT_LITERAL), text
