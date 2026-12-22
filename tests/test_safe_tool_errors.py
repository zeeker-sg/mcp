"""
SAFE-1 / COMPAT-1 (matrix rows 10-11) — every tool-call failure reaches the client as
a fixed catalog literal: no caller input, no caller-supplied argument name, no type
repr, no pydantic docs URL, no raw upstream exception text.

Covers the three failure families that bypassed the catalog before PR 12:

* framework argument validation (unknown argument, wrong type, out of range,
  missing argument) — raised by FastMCP/pydantic before the handler runs;
* any non-catalogued exception escaping a handler (FastMCP wraps it as
  ``Error calling tool '<name>': <exception text>``);
* the ``unknown_*`` helpers, which used to interpolate the caller's identifier.

Driven through the real in-memory MCP client with the offline legacy harness, and
once more with a request ID bound so the ``[request_id: ...]`` suffix is checked.
"""

from __future__ import annotations

import re

import httpx
import pytest
from structlog.contextvars import bind_contextvars, clear_contextvars

from mcp_zeeker.core.errors import CATALOG
from tests.perf.harness import legacy_env

CANARY = "ZK_SAFE_CANARY_7f3e"
JUDG = {"database": "zeeker-judgements", "table": "judgments"}

# (tool, arguments, exact expected text)
VALIDATION_CASES: list[tuple[str, dict, str]] = [
    # unknown argument names on every tool
    ("list_databases", {CANARY: CANARY}, "invalid_query: unknown argument"),
    ("list_tables", {"database": "pdpc", CANARY: 1}, "invalid_query: unknown argument"),
    ("describe_table", {**JUDG, "bogus": CANARY}, "invalid_query: unknown argument"),
    ("query_table", {**JUDG, "bogus": CANARY}, "invalid_query: unknown argument"),
    ("search", {"query": "appeal", "bogus": CANARY}, "invalid_query: unknown argument"),
    ("fetch", {**JUDG, "url": "https://x", CANARY: CANARY}, "invalid_query: unknown argument"),
    # missing required arguments
    ("list_tables", {}, "invalid_query: missing required argument"),
    ("describe_table", {"database": "pdpc"}, "invalid_query: missing required argument"),
    ("fetch", JUDG, "invalid_query: missing required argument"),
    ("search", {}, "invalid_query: missing required argument"),
    # wrong types / out of range
    ("list_tables", {"database": 12345}, "invalid_query: invalid argument value"),
    (
        "describe_table",
        {"database": "pdpc", "table": [CANARY]},
        "invalid_query: invalid argument value",
    ),
    ("query_table", {**JUDG, "limit": 99999}, "invalid_query: invalid argument value"),
    ("query_table", {**JUDG, "limit": CANARY}, "invalid_query: invalid argument value"),
    ("query_table", {**JUDG, "filters": CANARY}, "invalid_query: invalid argument value"),
    ("query_table", {**JUDG, "columns": CANARY}, "invalid_query: invalid argument value"),
    ("query_table", {**JUDG, "sort": [CANARY]}, "invalid_query: invalid argument value"),
    (
        "query_table",
        {**JUDG, "filters": [{"column": "court", "op": "exact", "value": "x", CANARY: 1}]},
        "invalid_query: unknown argument",
    ),
    ("search", {"query": 5}, "invalid_query: invalid argument value"),
    ("search", {"query": "appeal", "limit": 0}, "invalid_query: invalid argument value"),
    ("search", {"query": "appeal", "databases": CANARY}, "invalid_query: invalid argument value"),
    ("fetch", {**JUDG, "url": 5}, "invalid_query: invalid argument value"),
    # filter operator outside the enum: still the filter-op code
    (
        "query_table",
        {**JUDG, "filters": [{"column": "court", "op": CANARY, "value": "x"}]},
        "invalid_filter_op: unsupported filter operator",
    ),
    # a cursor of the wrong type: still the cursor code
    ("query_table", {**JUDG, "cursor": {"c": CANARY}}, "invalid_cursor: cursor is malformed"),
    # unknown tool name
    ("no_such_tool_" + CANARY, {}, "invalid_query: Unknown tool"),
]

IDENTIFIER_CASES: list[tuple[str, dict, str]] = [
    ("list_tables", {"database": CANARY}, "unknown_database: Database not found"),
    (
        "describe_table",
        {"database": CANARY, "table": CANARY},
        "unknown_database: Database not found",
    ),
    ("describe_table", {"database": "pdpc", "table": CANARY}, "unknown_table: Table not found"),
    ("query_table", {"database": "pdpc", "table": CANARY}, "unknown_table: Table not found"),
    ("fetch", {"database": "pdpc", "table": CANARY, "url": "u"}, "unknown_table: Table not found"),
    ("query_table", {**JUDG, "sort": CANARY}, "unknown_column: Column not found"),
    ("query_table", {**JUDG, "columns": [CANARY]}, "unknown_column: Column not found"),
    (
        "query_table",
        {**JUDG, "filters": [{"column": CANARY, "op": "exact", "value": "v"}]},
        "unknown_column: Column not found",
    ),
    ("search", {"query": "appeal", "databases": [CANARY]}, "unknown_database: Database not found"),
]

_LEAK_MARKERS = (
    "input_value",
    "input_type",
    "errors.pydantic.dev",
    "validation error",
    "Traceback",
)


def _assert_safe(text: str, expected: str) -> None:
    assert text == expected, text
    assert CANARY not in text
    for marker in _LEAK_MARKERS:
        assert marker not in text


async def _call(client, tool: str, args: dict) -> str:
    result = await client.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    assert len(result.content) == 1
    return result.content[0].text


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    VALIDATION_CASES + IDENTIFIER_CASES,
    ids=lambda v: v if isinstance(v, str) and len(v) < 40 else None,
)
async def test_tool_error_is_fixed_literal(tool, args, expected):
    async with legacy_env() as env:
        text = await _call(env.client, tool, args)
    _assert_safe(text, expected)


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    VALIDATION_CASES[:3] + IDENTIFIER_CASES[:2],
    ids=lambda v: v if isinstance(v, str) and len(v) < 40 else None,
)
async def test_tool_error_carries_request_id(tool, args, expected):
    bind_contextvars(request_id="rid0123abcd")
    try:
        async with legacy_env() as env:
            text = await _call(env.client, tool, args)
    finally:
        clear_contextvars()
    _assert_safe(text, f"{expected} [request_id: rid0123abcd]")


# ---------------------------------------------------------------------------
# Non-catalogued exceptions escaping a handler (defect 2)
# ---------------------------------------------------------------------------


async def test_list_tables_upstream_timeout_is_catalogued():
    async with legacy_env(failures={"/zeeker-judgements.json": "timeout"}) as env:
        text = await _call(env.client, "list_tables", {"database": "zeeker-judgements"})
    _assert_safe(text, "upstream_unavailable: upstream call failed")


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (httpx.ConnectError(f"boom {CANARY}"), "upstream_unavailable: upstream call failed"),
        (httpx.ReadTimeout(f"slow {CANARY}"), "upstream_unavailable: upstream call failed"),
        (RuntimeError(f"bug {CANARY}"), "Tool call failed"),
        (KeyError(CANARY), "Tool call failed"),
    ],
    ids=["httpx-connect", "httpx-timeout", "runtime", "keyerror"],
)
async def test_any_escaping_exception_is_rendered_as_fixed_literal(
    monkeypatch, caplog, exc, expected
):
    """Catch-all: whatever a handler lets escape becomes a fixed literal plus the
    request ID; the server log records only the exception class and tool name."""
    from mcp_zeeker.core.datasette_client import DatasetteClient

    async def _explode(self, *a, **k):
        raise exc

    monkeypatch.setattr(DatasetteClient, "get_database", _explode)
    bind_contextvars(request_id="ridcatchall")
    try:
        with caplog.at_level("DEBUG"):
            async with legacy_env() as env:
                text = await _call(env.client, "list_tables", {"database": "pdpc"})
    finally:
        clear_contextvars()
    _assert_safe(text, f"{expected} [request_id: ridcatchall]")
    for rec in caplog.records:
        assert CANARY not in rec.getMessage()
        assert rec.exc_info is None or CANARY not in str(rec.exc_info[1])


async def test_catalogued_query_timeout_passes_through_unchanged(monkeypatch):
    """The catch-all must never swallow or re-map a catalogued error raised below it
    (another PR makes query_timeout reachable)."""
    from fastmcp.exceptions import ToolError

    from mcp_zeeker.core.datasette_client import DatasetteClient

    async def _timeout(self, *a, **k):
        raise ToolError("query_timeout: Query timed out")

    monkeypatch.setattr(DatasetteClient, "get_database", _timeout)
    async with legacy_env() as env:
        text = await _call(env.client, "list_tables", {"database": "pdpc"})
    assert text == "query_timeout: Query timed out"


def test_every_literal_uses_a_catalog_code_or_none():
    for _tool, _args, expected in VALIDATION_CASES + IDENTIFIER_CASES:
        code = expected.split(": ", 1)[0]
        assert code in CATALOG
    assert not re.match(r"^[a-z_]+: ", "Tool call failed")
