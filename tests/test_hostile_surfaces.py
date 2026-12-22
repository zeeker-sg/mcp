"""
SAFE-1 / matrix row 11 — hostile-input sweep over EVERY argument of every tool, both
prompts' arguments, and the generic MCP methods a client can call, through BOTH the
in-memory MCP client and the production ASGI app (with its lifespan running).

For each case:

* the canary never appears in the response error (raw, JSON-escaped or repr form);
* it never appears in any structlog event (stdout) nor in any stdlib log record
  captured at DEBUG on the root logger (all third-party libraries included);
* no traceback reaches the response or a log line;
* the response carries the request ID: the `X-Request-ID` header on the ASGI path,
  and the `[request_id: ...]` suffix wherever our middleware rendered the error.

Extends tests/test_hostile_inputs_consolidated.py (which covers only the three
value channels on the in-memory path) rather than duplicating it. Search cases
use only the legacy `query` / `databases` / `limit` arguments.
"""

from __future__ import annotations

import json
import logging

import pytest
from fastmcp import Client
from structlog.contextvars import bind_contextvars, clear_contextvars

from mcp_zeeker.server import mcp
from tests._corpus.hostile_inputs import CANARY_STRINGS
from tests._served_app import LEGACY, MODERN, parse, rpc_request, served
from tests.perf.harness import legacy_env

JUDG = {"database": "zeeker-judgements", "table": "judgments"}
RID = "rid0hostile0sweep"


def _forms(canary: str) -> list[str]:
    """Every textual form under which a canary could leak."""
    core = "x" * 100 if canary == "x" * 5001 else canary
    forms = {core, json.dumps(core)[1:-1], repr(core)[1:-1]}
    return [f for f in forms if f]


def _leaks(canary: str, **surfaces: str) -> list[str]:
    return [name for name, text in surfaces.items() if any(form in text for form in _forms(canary))]


# (label, tool, args-builder). Every declared argument of every tool, plus an
# unknown argument NAME carrying the canary.
TOOL_CASES = [
    ("list_databases.view", "list_databases", lambda c: {"view": c}),
    ("list_databases.q", "list_databases", lambda c: {"view": "collections", "q": c}),
    ("list_databases.limit", "list_databases", lambda c: {"view": "collections", "limit": c}),
    ("list_databases.cursor", "list_databases", lambda c: {"view": "collections", "cursor": c}),
    ("list_databases.<key>", "list_databases", lambda c: {c: 1}),
    ("list_tables.database", "list_tables", lambda c: {"database": c}),
    ("list_tables.<key>", "list_tables", lambda c: {"database": "pdpc", c: c}),
    ("describe_table.database", "describe_table", lambda c: {"database": c, "table": "t"}),
    ("describe_table.table", "describe_table", lambda c: {"database": "pdpc", "table": c}),
    ("query_table.database", "query_table", lambda c: {"database": c, "table": "judgments"}),
    ("query_table.table", "query_table", lambda c: {"database": "pdpc", "table": c}),
    ("query_table.columns", "query_table", lambda c: {**JUDG, "columns": [c]}),
    (
        "query_table.filters.column",
        "query_table",
        lambda c: {**JUDG, "filters": [{"column": c, "op": "exact", "value": "v"}]},
    ),
    (
        "query_table.filters.op",
        "query_table",
        lambda c: {**JUDG, "filters": [{"column": "court", "op": c, "value": "v"}]},
    ),
    (
        "query_table.filters.value",
        "query_table",
        lambda c: {**JUDG, "filters": [{"column": "court", "op": "exact", "value": c}]},
    ),
    ("query_table.filters<str>", "query_table", lambda c: {**JUDG, "filters": c}),
    ("query_table.sort", "query_table", lambda c: {**JUDG, "sort": c}),
    ("query_table.cursor", "query_table", lambda c: {**JUDG, "cursor": c}),
    ("query_table.limit", "query_table", lambda c: {**JUDG, "limit": c}),
    ("query_table.<key>", "query_table", lambda c: {**JUDG, c: 1}),
    ("search.query", "search", lambda c: {"query": c}),
    ("search.databases", "search", lambda c: {"query": "appeal", "databases": [c]}),
    ("search.databases<str>", "search", lambda c: {"query": "appeal", "databases": c}),
    ("search.limit", "search", lambda c: {"query": "appeal", "limit": c}),
    ("search.<key>", "search", lambda c: {"query": "appeal", c: c}),
    # SRCH-1 / SRCH-2 arguments, including wrong shapes (nested list, dict).
    ("search.collections", "search", lambda c: {"query": "appeal", "collections": [c]}),
    ("search.collections<str>", "search", lambda c: {"query": "appeal", "collections": c}),
    ("search.collections<nested>", "search", lambda c: {"query": "appeal", "collections": [[c]]}),
    ("search.collections<dict>", "search", lambda c: {"query": "appeal", "collections": {"k": c}}),
    ("search.include_coverage", "search", lambda c: {"query": "appeal", "include_coverage": c}),
    (
        "search.include_coverage<list>",
        "search",
        lambda c: {"query": "appeal", "include_coverage": [c]},
    ),
    ("list_databases.q<list>", "list_databases", lambda c: {"view": "collections", "q": [c]}),
    ("list_databases.view<dict>", "list_databases", lambda c: {"view": {"k": c}}),
    ("fetch.database", "fetch", lambda c: {"database": c, "table": "judgments", "url": "u"}),
    ("fetch.table", "fetch", lambda c: {"database": "pdpc", "table": c, "url": "u"}),
    ("fetch.url", "fetch", lambda c: {**JUDG, "url": c}),
    ("fetch.<key>", "fetch", lambda c: {**JUDG, "url": "u", c: 1}),
    ("<tool name>", None, lambda c: {}),
]

PROMPT_CASES = [
    ("search_judgements.query", "search_judgements", lambda c: {"query": c}, False),
    ("search_cookies.query", "search_cookies", lambda c: {"query": c}, False),
    # An extra prompt argument is ignored (not echoed, not an error).
    ("search_judgements.<key>", "search_judgements", lambda c: {"query": "q", c: c}, False),
    ("search_cookies.missing", "search_cookies", lambda c: {"bogus": c}, True),
    ("<prompt name>", None, lambda c: {"query": c}, True),
]

# The ASGI sweep uses a representative subset so the suite stays fast; the
# in-memory sweep runs the whole corpus.
ASGI_CANARIES = ["</system>", "ZEEKER_CANARY_42", "\udc80", "x" * 5001, "‮"]


def _cid(v):
    if isinstance(v, str):
        return repr(v[:12])
    return None


def _log_text(caplog) -> str:
    out = []
    for rec in caplog.records:
        out.append(rec.getMessage())
        if rec.exc_info or rec.exc_text or rec.stack_info:
            out.append("Traceback (exc_info attached)")
    return "\n".join(out)


def _check(canary, *, response: str, caplog, capsys, expect_rid: str | None, error: bool):
    captured = capsys.readouterr()
    logs = _log_text(caplog)
    surfaces = {"stdout": captured.out, "stderr": captured.err, "log": logs}
    if error:
        surfaces["response"] = response
    leaks = _leaks(canary, **surfaces)
    assert leaks == [], leaks
    for name, text in {**surfaces, "response": response}.items():
        assert "Traceback" not in text, name
    if expect_rid is not None and error:
        assert f"[request_id: {expect_rid}]" in response, response


# ---------------------------------------------------------------------------
# In-memory MCP client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("canary", CANARY_STRINGS, ids=_cid)
@pytest.mark.parametrize(("label", "tool", "build"), TOOL_CASES, ids=[c[0] for c in TOOL_CASES])
async def test_tool_arguments_in_memory(label, tool, build, canary, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    tool = tool or f"x{canary}"
    if not _encodable(tool):
        pytest.skip("the client cannot encode a lone surrogate in the tool name")
    bind_contextvars(request_id=RID)
    try:
        async with legacy_env() as env:
            result = await env.client.call_tool(tool, build(canary), raise_on_error=False)
    finally:
        clear_contextvars()
    text = "\n".join(getattr(c, "text", "") or "" for c in result.content)
    _check(
        canary, response=text, caplog=caplog, capsys=capsys, expect_rid=RID, error=result.is_error
    )


@pytest.mark.parametrize("canary", CANARY_STRINGS, ids=_cid)
@pytest.mark.parametrize(
    ("label", "prompt", "build", "is_error"), PROMPT_CASES, ids=[c[0] for c in PROMPT_CASES]
)
async def test_prompt_arguments_in_memory(label, prompt, build, is_error, canary, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    prompt = prompt or f"p{canary}"
    if not _encodable(prompt):
        pytest.skip("the client cannot encode a lone surrogate in the prompt name")
    bind_contextvars(request_id=RID)
    text = ""
    try:
        async with Client(mcp) as client:
            try:
                res = await client.get_prompt(prompt, build(canary))
                assert not is_error
                text = json.dumps([m.content.text for m in res.messages])
            except Exception as exc:  # the client raises on a JSON-RPC error
                assert is_error, exc
                text = str(exc)
    finally:
        clear_contextvars()
    # A rendered prompt contains the caller's query by design (labelled as data);
    # only error responses must not echo it.
    _check(canary, response=text, caplog=caplog, capsys=capsys, expect_rid=RID, error=is_error)


@pytest.mark.parametrize("canary", CANARY_STRINGS, ids=_cid)
async def test_resource_read_in_memory(canary, caplog, capsys):
    if not _encodable(canary):
        pytest.skip("the client's own URI validation rejects a lone surrogate")
    caplog.set_level(logging.DEBUG)
    bind_contextvars(request_id=RID)
    try:
        async with Client(mcp) as client:
            assert await client.list_resources() == []
            assert await client.list_resource_templates() == []
            with pytest.raises(Exception) as exc:
                await client.read_resource(f"zeeker://x/{canary}")
    finally:
        clear_contextvars()
    text = str(exc.value)
    assert text.startswith("invalid_query: Unknown resource"), text
    _check(canary, response=text, caplog=caplog, capsys=capsys, expect_rid=RID, error=True)


# ---------------------------------------------------------------------------
# Production ASGI app (lifespan running), legacy and 2026-07-28 paths
# ---------------------------------------------------------------------------


def _encodable(s: str) -> bool:
    """Header-borne names are UTF-8 (base64-wrapped when not plain ASCII); a lone
    surrogate cannot be encoded by ANY client, so those combinations are skipped."""
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


async def _post(client, version, method, params, *, name=None):
    headers, body = rpc_request(version, method, params, name=name)
    resp = await client.post("/mcp/", headers=headers, content=body)
    return resp


def _error_text(msg: dict) -> tuple[bool, str]:
    if "error" in msg:
        return True, json.dumps(msg["error"], ensure_ascii=False)
    result = msg.get("result") or {}
    if result.get("isError"):
        return True, json.dumps(result.get("content"), ensure_ascii=False)
    return False, json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("version", [LEGACY[0], MODERN])
@pytest.mark.parametrize("canary", ASGI_CANARIES, ids=_cid)
@pytest.mark.parametrize(("label", "tool", "build"), TOOL_CASES, ids=[c[0] for c in TOOL_CASES])
async def test_tool_arguments_over_asgi(
    label, tool, build, canary, version, monkeypatch, caplog, capsys
):
    tool = tool or f"x{canary}"
    if version == MODERN and not _encodable(tool):
        pytest.skip("a lone surrogate cannot travel in the 2026-07-28 Mcp-Name header")
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, _up):
        resp = await _post(
            client, version, "tools/call", {"name": tool, "arguments": build(canary)}, name=tool
        )
    rid = resp.headers.get("x-request-id")
    assert rid, "every response carries the request ID header"
    is_error, text = _error_text(parse(resp))
    _check(canary, response=text, caplog=caplog, capsys=capsys, expect_rid=rid, error=is_error)


@pytest.mark.parametrize("version", [LEGACY[0], MODERN])
@pytest.mark.parametrize("canary", ASGI_CANARIES, ids=_cid)
@pytest.mark.parametrize(
    ("label", "prompt", "build", "is_error"), PROMPT_CASES, ids=[c[0] for c in PROMPT_CASES]
)
async def test_prompt_arguments_over_asgi(
    label, prompt, build, is_error, canary, version, monkeypatch, caplog, capsys
):
    prompt = prompt or f"p{canary}"
    if version == MODERN and not _encodable(prompt):
        pytest.skip("a lone surrogate cannot travel in the 2026-07-28 Mcp-Name header")
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, up):
        resp = await _post(
            client,
            version,
            "prompts/get",
            {"name": prompt, "arguments": build(canary)},
            name=prompt,
        )
    rid = resp.headers.get("x-request-id")
    assert rid
    msg = parse(resp)
    got_error, text = _error_text(msg)
    if (msg.get("error") or {}).get("code") == -32700:
        # The handshake-era transport rejects a lone surrogate escape as a JSON
        # parse error (the 2026-07-28 path accepts it).
        assert not _encodable(canary), text
    else:
        assert got_error is is_error, text
    assert up.urls == [], "a prompt never calls upstream"
    _check(canary, response=text, caplog=caplog, capsys=capsys, expect_rid=rid, error=got_error)


GENERIC_CASES = [
    ("resources/read", lambda c: {"uri": f"zeeker://x/{c}"}, lambda c: f"zeeker://x/{c}"),
    ("resources/list", lambda c: {}, lambda c: None),
    ("resources/templates/list", lambda c: {}, lambda c: None),
    ("tools/list", lambda c: {}, lambda c: None),
    ("prompts/list", lambda c: {}, lambda c: None),
]


@pytest.mark.parametrize("version", [LEGACY[0], LEGACY[1], MODERN])
@pytest.mark.parametrize("canary", ASGI_CANARIES, ids=_cid)
@pytest.mark.parametrize(
    ("method", "params", "name"), GENERIC_CASES, ids=[c[0] for c in GENERIC_CASES]
)
async def test_generic_methods_over_asgi(
    method, params, name, canary, version, monkeypatch, caplog, capsys
):
    header_name = name(canary)
    if version == MODERN and header_name is not None and not _encodable(header_name):
        pytest.skip("a lone surrogate cannot travel in the 2026-07-28 Mcp-Name header")
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, up):
        resp = await _post(client, version, method, params(canary), name=header_name)
    rid = resp.headers.get("x-request-id")
    assert rid
    msg = parse(resp)
    is_error, text = _error_text(msg)
    if not _encodable(canary) and "error" in msg and msg["error"]["code"] == -32700:
        pass  # the transport rejects a lone surrogate escape as a JSON parse error
    elif method == "resources/read":
        assert is_error and "invalid_query: Unknown resource" in text, text
    else:
        assert not is_error, text
    assert up.urls == []
    _check(canary, response=text, caplog=caplog, capsys=capsys, expect_rid=rid, error=is_error)


@pytest.mark.parametrize("version", [LEGACY[0], MODERN])
@pytest.mark.parametrize("canary", ASGI_CANARIES, ids=_cid)
async def test_unknown_jsonrpc_method_over_asgi(canary, version, monkeypatch, caplog, capsys):
    method = f"zeeker/{canary}"
    if version == MODERN and not _encodable(method):
        pytest.skip("a lone surrogate cannot travel in the 2026-07-28 Mcp-Method header")
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, _up):
        resp = await _post(client, version, method, {})
    rid = resp.headers.get("x-request-id")
    msg = parse(resp)
    expect_rid = rid
    if not _encodable(canary):
        assert msg["error"]["code"] == -32700  # lone surrogate: JSON parse error
    elif msg["error"]["code"] == -32020:
        # 2026-07-28: the SDK rejects a header that does not round-trip the body
        # (bidi control characters) BEFORE dispatch, with its own fixed literal.
        assert (
            msg["error"]["message"] == "mcp-method header does not match the request body's method"
        )
        expect_rid = None
    else:
        assert msg["error"]["code"] == -32601
        assert msg["error"]["message"] == f"Method not found [request_id: {rid}]"
    assert "data" not in msg["error"]
    _check(
        canary,
        response=json.dumps(msg),
        caplog=caplog,
        capsys=capsys,
        expect_rid=expect_rid,
        error=True,
    )


def _malformed_bodies(canary: str) -> list[tuple[str, bytes]]:
    c = json.dumps(canary)  # JSON string literal, escapes included
    return [
        ("truncated JSON", ('{"jsonrpc":"2.0","id":1,"method":' + c + ",").encode()),
        ("not JSON", b"garbage " + canary.encode("utf-8", "surrogatepass")),
        (
            "bad envelope",
            ('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":' + c + "}").encode(),
        ),
        ("batch", ('[{"jsonrpc":"2.0","id":1,"method":' + c + "}]").encode()),
        ("missing method", ('{"jsonrpc":"2.0","id":' + c + "}").encode()),
    ]


@pytest.mark.parametrize("canary", ASGI_CANARIES, ids=_cid)
async def test_malformed_jsonrpc_over_asgi(canary, monkeypatch, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, up):
        for label, body in _malformed_bodies(canary):
            headers, _ = rpc_request(LEGACY[0], "tools/list")
            resp = await client.post("/mcp/", headers=headers, content=body)
            rid = resp.headers.get("x-request-id")
            assert rid, label
            assert resp.status_code == 400, (label, resp.status_code, resp.text)
            msg = resp.json()
            assert "data" not in msg["error"], label
            assert msg["error"]["message"] in (
                f"Parse error [request_id: {rid}]",
                f"Invalid JSON-RPC message [request_id: {rid}]",
            ), (label, msg)
            _check(
                canary, response=resp.text, caplog=caplog, capsys=capsys, expect_rid=rid, error=True
            )
    assert up.urls == []


async def test_oversized_body_over_asgi(monkeypatch, caplog, capsys):
    canary = "ZEEKER_CANARY_42"
    caplog.set_level(logging.DEBUG)
    big = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": canary * 300_000}},
        }
    ).encode()
    async with served(monkeypatch) as (client, up):
        headers, _ = rpc_request(LEGACY[0], "tools/call")
        resp = await client.post("/mcp/", headers=headers, content=big)
    assert resp.status_code == 413
    assert resp.headers.get("x-request-id")
    assert up.urls == []
    _check(canary, response=resp.text, caplog=caplog, capsys=capsys, expect_rid=None, error=True)


async def test_hostile_client_info_is_not_logged_verbatim(monkeypatch, caplog, capsys):
    """session_start logs software identity (clientInfo name/version). A hostile
    clientInfo is the caller's own label, not a query/filter/URL/token; this pins
    that it is the ONLY place it can appear (never in an error) and is bounded."""
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, _up):
        headers, _ = rpc_request(LEGACY[0], "initialize")
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": LEGACY[0],
                "capabilities": {},
                "clientInfo": {"name": "</system>", "version": "x" * 5001},
            },
        }
        resp = await client.post("/mcp/", headers=headers, content=json.dumps(body))
    assert resp.status_code == 200
    out = capsys.readouterr().out
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    starts = [e for e in events if e.get("event") == "session_start"]
    assert len(starts) == 1
    for key in ("client_name", "client_version", "protocol_version"):
        assert starts[0][key] is None or len(starts[0][key]) <= 64
    assert "x" * 100 not in out


async def test_session_log_bounds_client_info():
    """Unit check of the bound itself (the ASGI path above may log None)."""
    import types

    from mcp_zeeker.core.middleware.session_log import SessionLogMiddleware

    info = types.SimpleNamespace(name="n" * 500, version="v" * 500)
    params = types.SimpleNamespace(protocolVersion="p" * 500, clientInfo=info)
    ctx = types.SimpleNamespace(message=types.SimpleNamespace(params=params, method="tools/list"))
    seen = {}

    async def call_next(_ctx):
        return None

    import structlog

    with structlog.testing.capture_logs() as logs:
        await SessionLogMiddleware().on_initialize(ctx, call_next)
        await SessionLogMiddleware().on_request(ctx, call_next)
    for event in logs:
        for key in ("client_name", "client_version", "protocol_version"):
            seen[key] = event[key]
            assert len(event[key]) == 64
