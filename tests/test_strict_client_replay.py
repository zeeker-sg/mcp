"""
COMPAT-1 / matrix row 10 — a STRICT legacy client replays today's server.

A client built against 3171d2f is modelled two independent ways:

* pydantic models with ``extra="forbid"`` for the envelope, provenance and
  pagination blocks (unknown keys are a hard failure, as in a generated client);
* ``jsonschema`` validation of every structured result against the frozen legacy
  ``outputSchema`` in tests/fixtures/contract/legacy_3171d2f/tools.json.

Every scenario in tests/perf/harness.py is replayed (all six tools). For each call
the structured content AND the text block are checked: no unknown key, no row key
the legacy golden did not have, and no null where the legacy golden had no key
(listed corrections in expected_corrections.json apply). The text block must parse
to exactly the structured content.

Also here: a genuine 3171d2f cursor is still accepted; the tool contract
(schemas, annotations, TOOL_TRAILER, server name, /mcp/, X-Request-ID) is stable
across protocol versions 2025-06-18, 2025-11-25 and 2026-07-28; and all 11 error
codes are table-driven through the real tool surface.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import jsonschema
import pydantic
import pytest
from pydantic import BaseModel, ConfigDict

from mcp_zeeker import config
from mcp_zeeker.core.errors import CATALOG
from tests._served_app import (
    ACCEPT,
    LEGACY,
    MODERN,
    RecordingUpstream,
    make_app,
    modern_meta,
    parse,
    rpc_request,
    served,
)
from tests.perf.catalog_upstream import CatalogUpstream, catalog_env
from tests.perf.compat import check_compatible
from tests.perf.contract import expected_golden
from tests.perf.harness import (
    CONTRACT_DIR,
    CURSOR_PAGES_DIR,
    ERROR_SCENARIOS,
    SCENARIOS,
    Scenario,
    freeze_retrieved_at,
    legacy_env,
    run_calls,
)
from tests.perf.virtual_clock import run_virtual

LEGACY_TOOLS = {t["name"]: t for t in json.loads((CONTRACT_DIR / "tools.json").read_text())}
VERSIONS = (*LEGACY, MODERN)

# ---------------------------------------------------------------------------
# The strict client
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Provenance(_Strict):
    source: str
    database: str | None
    table: str | None
    retrieved_at: str
    license: str
    license_url: str | None = None
    attribution: str


class Pagination(_Strict):
    next_cursor: str | None = None
    next_offset: int | None = None
    total: int | None = None
    truncated: bool = False
    failed_tables: int = 0
    upstream_total_hits: dict[str, int] = {}


class Envelope(_Strict):
    data: list[dict[str, Any]]
    provenance: Provenance
    pagination: Pagination | None = None


def _null_paths(obj: Any, path: str = "") -> set[str]:
    out: set[str] = set()
    if obj is None:
        out.add(path)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out |= _null_paths(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out |= _null_paths(v, f"{path}/{i}")
    return out


def _key_paths(obj: Any, path: str = "") -> set[str]:
    out: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(f"{path}/{k}")
            out |= _key_paths(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out |= _key_paths(v, f"{path}/{i}")
    return out


def strict_check(tool: str, record: dict, golden: dict | None) -> None:
    assert record["is_error"] is False, record["text_blocks"]
    structured = record["structured_content"]
    Envelope.model_validate(structured)
    jsonschema.validate(structured, LEGACY_TOOLS[tool]["outputSchema"])
    assert len(record["text_blocks"]) == 1
    assert json.loads(record["text_blocks"][0]) == structured
    if golden is None:
        return
    gold = golden["structured_content"]
    gold_keys = set().union(*(set(r) for r in gold["data"])) if gold["data"] else set()
    for row in structured["data"]:
        assert set(row) <= gold_keys, f"{tool}: unknown row key {set(row) - gold_keys}"
    new_keys = _key_paths(structured) - _key_paths(gold)
    assert not new_keys, f"{tool}: keys absent from the legacy golden: {sorted(new_keys)[:5]}"
    new_nulls = {p for p in _null_paths(structured) - _null_paths(gold)}
    assert not new_nulls, f"{tool}: new null fields {sorted(new_nulls)[:5]}"


def test_strict_models_reject_unknown_keys():
    """The checker is not vacuous: one extra key anywhere fails it."""
    gold = expected_golden("payloads/query_table_light.json")[0]
    bad = json.loads(json.dumps(gold["structured_content"]))
    bad["provenance"]["extra"] = 1
    with pytest.raises(pydantic.ValidationError):
        Envelope.model_validate(bad)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, LEGACY_TOOLS["query_table"]["outputSchema"])
    rec = {**gold, "structured_content": {**gold["structured_content"], "data": [{"zz": None}]}}
    rec["text_blocks"] = [json.dumps(rec["structured_content"])]
    with pytest.raises(AssertionError):
        strict_check("query_table", rec, gold)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
async def test_strict_legacy_client_replays_every_scenario(scenario, monkeypatch):
    freeze_retrieved_at(monkeypatch)
    golden = expected_golden(f"payloads/{scenario.name}.json")
    async with legacy_env(failures=scenario.failures) as env:
        recs = await run_calls(env.client, scenario.calls)
    assert {r["tool"] for r in recs} <= set(LEGACY_TOOLS)
    for rec, gold in zip(recs, golden, strict=True):
        strict_check(rec["tool"], rec, gold)


def test_scenarios_cover_all_six_tools():
    assert {tool for sc in SCENARIOS for tool, _ in sc.calls} == set(LEGACY_TOOLS)


@pytest.mark.parametrize("version", VERSIONS)
async def test_strict_client_over_asgi_every_protocol_version(version, monkeypatch):
    """The same strict check on the wire (SSE/JSON over the production app)."""
    freeze_retrieved_at(monkeypatch)
    async with served(monkeypatch) as (client, _up):
        for sc in SCENARIOS:
            if sc.failures or len(sc.calls) != 1:
                continue
            tool, args = sc.calls[0]
            headers, body = rpc_request(
                version, "tools/call", {"name": tool, "arguments": args}, name=tool
            )
            resp = await client.post("/mcp/", headers=headers, content=body)
            assert resp.status_code == 200 and resp.headers.get("x-request-id")
            result = parse(resp)["result"]
            rec = {
                "is_error": bool(result.get("isError")),
                "structured_content": result.get("structuredContent"),
                "text_blocks": [c.get("text") for c in result["content"]],
            }
            strict_check(tool, rec, expected_golden(f"payloads/{sc.name}.json")[0])


# ---------------------------------------------------------------------------
# A genuine 3171d2f cursor is still accepted
# ---------------------------------------------------------------------------

# Minted by the 3171d2f server and frozen in the legacy golden (second call of the
# cursor round-trip). Read from the raw golden file, which is never edited, and
# cross-checked against the corrected view.
LEGACY_CURSOR_GOLDEN = "payloads/query_table_cursor_roundtrip.json"


def _legacy_cursor() -> str:
    raw = json.loads((CONTRACT_DIR / LEGACY_CURSOR_GOLDEN).read_text())
    return raw[1]["arguments"]["cursor"]


async def test_old_3171d2f_cursor_is_accepted_and_advances_to_the_right_page(monkeypatch):
    """A cursor minted by 3171d2f decodes to the upstream token page one handed out and
    returns the DISTINCT second page (the mock rejects any other token, review 19)."""
    freeze_retrieved_at(monkeypatch)
    cursor = _legacy_cursor()
    assert cursor and cursor == expected_golden(LEGACY_CURSOR_GOLDEN)[1]["arguments"]["cursor"]
    args = {"database": "pdpc", "table": "enforcement_decisions", "limit": 2, "cursor": cursor}
    page_two = json.loads(
        (CURSOR_PAGES_DIR / "pdpc__enforcement_decisions__page2.json").read_text()
    )["rows"]
    async with legacy_env(distinct_page_two=True) as env:  # fresh state: no prior first page
        recs = await run_calls(env.client, (("query_table", args),))
    gold = expected_golden(LEGACY_CURSOR_GOLDEN)[1]
    # old-shaped: same keys, no new nulls, validates against the legacy output schema
    strict_check("query_table", recs[0], gold)
    got = recs[0]["structured_content"]
    assert [r["title"] for r in got["data"]] == [r["title"] for r in page_two]
    assert not {r["title"] for r in got["data"]} & {
        r["title"] for r in gold["structured_content"]["data"]
    }, "page two must be a different page from page one"
    assert got["pagination"] == gold["structured_content"]["pagination"]  # terminal page
    assert env.upstream.unexpected_next == []  # the decoded token is exactly page one's


# ---------------------------------------------------------------------------
# Tool contract across protocol versions
# ---------------------------------------------------------------------------


# Tools whose served output schema has gained OPTIONAL properties since 3171d2f
# (COMPAT-1 allows that and nothing else). `search` gained the optional
# `pagination.coverage` block (SRCH-2). Every other tool must stay identical.
_OUTPUT_SCHEMA_EXTENDED = frozenset({"search"})


def _frozen_payloads(tool: str):
    """Every successful structured response of `tool` in the frozen goldens,
    both raw (as 3171d2f served it) and corrected (as today's server must
    serve it, expected_corrections.json applied)."""
    for path in sorted((CONTRACT_DIR / "payloads").glob("*.json")):
        rel = f"payloads/{path.name}"
        for view, records in (
            ("raw", json.loads(path.read_text())),
            ("corrected", expected_golden(rel)),
        ):
            for i, rec in enumerate(records):
                if rec["tool"] == tool and not rec["is_error"] and rec["structured_content"]:
                    yield f"{rel}[{i}] {view}", rec["structured_content"]


def _assert_frozen_payloads_validate(name: str, old_out: dict, new_out: dict) -> None:
    """R17: every frozen response validates against BOTH the legacy and the
    served output schema, so a served schema that rejects one fails here
    directly, whatever the compatibility checker concluded."""
    seen = 0
    for label, payload in _frozen_payloads(name):
        for which, schema in (("legacy", old_out), ("served", new_out)):
            try:
                jsonschema.validate(payload, schema)
            except jsonschema.ValidationError as exc:
                path = "/".join(map(str, exc.absolute_path))
                raise AssertionError(
                    f"{name}: frozen {label} rejected by the {which} output schema at /{path}"
                ) from None
        seen += 1
    assert seen, f"{name}: no frozen successful response to replay"


def _assert_tool_contract(tools: list[dict]) -> None:
    by_name = {t["name"]: t for t in tools}
    assert set(by_name) == set(LEGACY_TOOLS)
    for name, legacy in LEGACY_TOOLS.items():
        now = by_name[name]
        old_out, new_out = legacy["outputSchema"], now["outputSchema"]
        _assert_frozen_payloads_validate(name, old_out, new_out)
        if name in _OUTPUT_SCHEMA_EXTENDED:
            # optional additions only: a strict 3171d2f client still validates
            assert check_compatible(old_out, new_out, old_out, new_out, name, output=True) == []
            assert new_out != old_out, f"{name}: drop it from _OUTPUT_SCHEMA_EXTENDED"
        else:
            assert new_out == old_out, name
        # the wire omits null annotation hints; the legacy dump kept them as None
        legacy_ann = {k: v for k, v in legacy["annotations"].items() if v is not None}
        now_ann = {k: v for k, v in (now.get("annotations") or {}).items() if v is not None}
        assert now_ann == legacy_ann, name
        assert (now["description"] or "").rstrip().endswith(config.TOOL_TRAILER), name
        # input: every legacy argument still accepted with the same schema; nothing
        # newly required (additions are optional)
        old_in, new_in = legacy["inputSchema"], now["inputSchema"]

        def _shape(schema):  # descriptions are documentation, not contract
            if isinstance(schema, dict):
                return {
                    k: _shape(v) for k, v in schema.items() if k not in ("description", "title")
                }
            if isinstance(schema, list):
                return [_shape(v) for v in schema]
            return schema

        for prop, schema in old_in["properties"].items():
            assert _shape(new_in["properties"].get(prop)) == _shape(schema), (name, prop)
        assert set(new_in.get("required", [])) == set(old_in.get("required", [])), name


def _search_value_type_to_string(schema: dict) -> None:
    """The R17 reproduction: `upstream_total_hits` values integer -> string."""
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            hits = node.get("properties", {}).get("upstream_total_hits")
            if hits is not None:
                for branch in hits.get("anyOf", [hits]):
                    if isinstance(branch.get("additionalProperties"), dict):
                        assert branch["additionalProperties"]["type"] == "integer"
                        branch["additionalProperties"]["type"] = "string"
                        return
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    raise AssertionError("no upstream_total_hits value schema")


def _search_requires(schema: dict) -> None:
    """A property every frozen search response lacks becomes required."""
    schema.setdefault("required", []).append("coverage_summary")
    schema["properties"]["coverage_summary"] = {"type": "string"}


def _search_const_source(schema: dict) -> None:
    """Narrow a value every frozen response carries to one it never had."""
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            source = node.get("properties", {}).get("source")
            if source is not None and source.get("type") == "string":
                source["const"] = "never-served"
                return
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    raise AssertionError("no provenance.source")


@pytest.mark.parametrize(
    "mutate", [_search_value_type_to_string, _search_requires, _search_const_source]
)
async def test_replay_rejects_a_schema_that_rejects_a_frozen_response(
    mcp_client, mutate, monkeypatch
):
    """R17 invariant: a served output schema under which a frozen 3171d2f
    response is invalid fails the replay directly — whatever the
    compatibility checker says (here it is disabled to prove that)."""
    from tests.perf.contract import capture_tools

    tools = await capture_tools(mcp_client)
    _assert_tool_contract(tools)  # the real, unmutated schemas pass
    search = next(t for t in tools if t["name"] == "search")
    search["outputSchema"] = json.loads(json.dumps(search["outputSchema"]))
    mutate(search["outputSchema"])
    with pytest.raises(AssertionError):  # the compatibility gate catches it ...
        _assert_tool_contract(tools)
    # ... and so does the replay on its own.
    monkeypatch.setitem(globals(), "check_compatible", lambda *_a, **_k: [])
    with pytest.raises(AssertionError, match="frozen"):
        _assert_tool_contract(tools)


async def _tools_list_and_name(client, version: str) -> tuple[list[dict], str, str]:
    if version == MODERN:
        headers, body = rpc_request(version, "server/discover", {"_meta": modern_meta()})
        resp = await client.post("/mcp/", headers=headers, content=body)
        meta = parse(resp)["result"]["_meta"]
        name = meta["io.modelcontextprotocol/serverInfo"]["name"]
    else:
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": version,
                    "capabilities": {},
                    "clientInfo": {"name": "strict-client", "version": "1"},
                },
            }
        )
        resp = await client.post(
            "/mcp/", headers={"content-type": "application/json", "accept": ACCEPT}, content=body
        )
        result = parse(resp)["result"]
        assert result["protocolVersion"] == version
        name = result["serverInfo"]["name"]
    rid = resp.headers.get("x-request-id")
    headers, body = rpc_request(version, "tools/list")
    resp = await client.post("/mcp/", headers=headers, content=body)
    assert resp.headers.get("x-request-id")
    return parse(resp)["result"]["tools"], name, rid


@pytest.mark.parametrize("version", VERSIONS)
async def test_tool_contract_stable_across_protocol_versions_asgi(version, monkeypatch):
    async with served(monkeypatch) as (client, _up):
        tools, name, rid = await _tools_list_and_name(client, version)
    assert name == "zeeker" and rid
    _assert_tool_contract(tools)


@pytest.mark.parametrize("version", VERSIONS)
async def test_tool_contract_stable_across_protocol_versions_live(version, live_server):
    """Same contract against a real uvicorn socket at /mcp (no trailing slash is
    the published URL; Caddy rewrites it, uvicorn redirects it)."""
    assert live_server.endswith("/mcp/")
    async with httpx.AsyncClient(base_url=live_server.removesuffix("/mcp/")) as client:

        class _Prefixed:
            async def post(self, path, **kw):
                return await client.post(path, **kw)

        tools, name, rid = await _tools_list_and_name(_Prefixed(), version)
    assert name == "zeeker" and rid
    _assert_tool_contract(tools)


# ---------------------------------------------------------------------------
# All 11 error codes, table-driven through the real tool surface
# ---------------------------------------------------------------------------

_BY_CODE: dict[str, tuple[str, Scenario]] = {}
for _code, _label, _sc in ERROR_SCENARIOS:
    _BY_CODE.setdefault(_code, (_label, _sc))

TOOL_CODES = [c for c in CATALOG if c not in ("rate_limited", "query_timeout")]


def test_eleven_codes_and_table_is_complete():
    assert len(CATALOG) == 11 and len(set(CATALOG)) == 11
    assert set(TOOL_CODES) <= set(_BY_CODE)


def _echo_candidates(args: dict) -> list[str]:
    vals: list[str] = []
    for k, v in args.items():
        if k in ("database", "table"):
            continue  # public names may legitimately appear in no literal anyway
        if isinstance(v, str) and len(v.strip()) >= 4:
            vals.append(v)
    return vals


@pytest.mark.parametrize("code", TOOL_CODES)
async def test_error_code_in_memory(code):
    label, sc = _BY_CODE[code]
    async with legacy_env(failures=sc.failures) as env:
        recs = await run_calls(env.client, sc.calls)
    rec = recs[-1]
    gold = expected_golden(f"errors/{label}.json")["calls"][-1]
    assert rec["is_error"] and rec["structured_content"] is None
    assert rec["text_blocks"] == gold["text_blocks"]
    assert rec["text_blocks"][0].startswith(f"{code}: ")
    for value in _echo_candidates(sc.calls[-1][1]):
        assert value not in rec["text_blocks"][0]


@pytest.mark.parametrize("code", TOOL_CODES)
@pytest.mark.parametrize("version", (LEGACY[0], MODERN))
async def test_error_code_over_asgi_carries_request_id(code, version, monkeypatch):
    label, sc = _BY_CODE[code]
    gold_text = expected_golden(f"errors/{label}.json")["calls"][-1]["text_blocks"][0]
    upstream = RecordingUpstream(failures=dict(sc.failures))
    async with served(monkeypatch, upstream=upstream) as (client, _up):
        tool, args = sc.calls[-1]
        headers, body = rpc_request(
            version, "tools/call", {"name": tool, "arguments": args}, name=tool
        )
        resp = await client.post("/mcp/", headers=headers, content=body)
    rid = resp.headers["x-request-id"]
    result = parse(resp)["result"]
    assert result["isError"] is True and result.get("structuredContent") is None
    assert result["content"][0]["text"] == f"{gold_text} [request_id: {rid}]"


async def test_rate_limited_code_over_asgi(monkeypatch):
    t = [0.0]
    app = make_app(lambda: t[0])
    async with served(monkeypatch, app=app) as (client, _up):
        headers, body = rpc_request(LEGACY[0], "tools/list")
        headers["x-forwarded-for"] = "198.51.100.77"
        for _ in range(config.RATE_BURST):
            assert (await client.post("/mcp/", headers=headers, content=body)).status_code == 200
        resp = await client.post("/mcp/", headers=headers, content=body)
    assert resp.status_code == 429
    err = resp.json()["error"]
    assert err["code"] == "rate_limited" and err["request_id"] == resp.headers["x-request-id"]
    assert resp.headers["retry-after"] == str(err["retry_after_seconds"])


def test_query_timeout_code_in_memory():
    """The eleventh code. A direct tool whose call as a whole runs past the
    request deadline fails with `query_timeout` (PERF-1). One upstream request
    that times out on its own is still `upstream_unavailable`, so the trigger
    here is an upstream that never answers, on a virtual clock."""

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.fail("pdpc", "enforcement_decisions", "other", "hang")
            return await env.client.call_tool(
                "query_table",
                {"database": "pdpc", "table": "enforcement_decisions"},
                raise_on_error=False,
            )

    result = run_virtual(main)
    assert result.is_error and result.structured_content is None
    assert result.content[0].text == "query_timeout: Query timed out"
