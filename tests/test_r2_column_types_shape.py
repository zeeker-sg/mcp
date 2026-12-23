"""R12 (second review) — a decoded column-type map is used only if it has
the shape the callers rely on.

Invariant: `_zeeker_schemas.json` decodes to {table name (non-empty str):
{column name (non-empty str): type (str)}}; any other shape is a failed read
that takes the documented fallback (config.COLUMN_TYPES, else TEXT) for the
whole database, and is never kept.

Before the fix a `column_definitions` cell holding the JSON text `[]` was
returned as a list, and `describe_table` / `query_table` failed building the
type mapping (`'list' object is not a mapping` reached the caller as an
unmapped tool error). The cache added at level 11 then kept the list for the
five-minute TTL (tests/test_r2_column_types_cache.py at that level).
"""

from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest

from mcp_zeeker.core import datasette_client
from tests.perf.harness import legacy_env

DB = "zeeker-judgements"
J = {"database": DB, "table": "judgments"}
SCHEMAS = f"/{DB}/_zeeker_schemas.json"
GOOD = {"citation": "MARKTYPE", "case_name": "TEXT"}
_COLS = ["resource_name", "column_definitions"]

# column_definitions cell values that are not a column → type mapping. Missing
# column vs missing value vs wrong type: each is its own case below.
BAD_CELLS = {
    "json_list": "[]",
    "json_list_of_pairs": json.dumps([["citation", "TEXT"]]),
    "json_non_string_value": json.dumps({"citation": 5}),
    "json_null_value": json.dumps({"citation": None}),
    "json_empty_column_name": json.dumps({"": "TEXT"}),
    "invalid_json": "{not json",
    "json_null": "null",
    "json_number": "5",
    "json_string_of_json": json.dumps(json.dumps(GOOD)),
    "raw_number": 5,
    "raw_list": [["citation", "TEXT"]],
    "raw_bool": True,
}

# Whole-payload shapes that are not the documented response.
BAD_PAYLOADS = {
    "not_an_object": [],
    "columns_missing": {"rows": []},
    "columns_not_a_list": {"columns": "resource_name,column_definitions", "rows": []},
    "rows_not_a_list": {"columns": _COLS, "rows": {"judgments": "{}"}},
    "row_not_a_list": {"columns": _COLS, "rows": ["judgments"]},
    "row_too_short": {"columns": _COLS, "rows": [["judgments"]]},
    "resource_name_null": {"columns": _COLS, "rows": [[None, json.dumps(GOOD)]]},
    "resource_name_number": {"columns": _COLS, "rows": [[5, json.dumps(GOOD)]]},
    "resource_name_empty": {"columns": _COLS, "rows": [["", json.dumps(GOOD)]]},
}


def _payload(cell) -> dict:
    return {"columns": _COLS, "rows": [["judgments", cell]]}


# -- the decode --------------------------------------------------------------


def decode_column_types(payload):
    return datasette_client.decode_column_types(payload)


@pytest.mark.parametrize("cell", BAD_CELLS.values(), ids=BAD_CELLS.keys())
def test_malformed_definitions_are_a_failed_read(cell) -> None:
    with pytest.raises(ValueError):
        decode_column_types(_payload(cell))


@pytest.mark.parametrize("payload", BAD_PAYLOADS.values(), ids=BAD_PAYLOADS.keys())
def test_malformed_payload_is_a_failed_read(payload) -> None:
    with pytest.raises((ValueError, KeyError)):
        decode_column_types(payload)


def test_non_string_key_after_decoding_is_a_failed_read() -> None:
    """Not reachable through JSON text (object keys are strings); an already
    decoded cell could carry one."""
    with pytest.raises(ValueError):
        decode_column_types(_payload({1: "TEXT"}))


def test_well_formed_shapes_decode() -> None:
    """`{}` is a valid map (no definitions recorded for the table): callers
    merge it with the fallback like any other map, so it cannot fail a call.
    A SQL NULL cell means the same (unchanged from before). An already
    decoded mapping is accepted as is."""
    assert decode_column_types(_payload(json.dumps(GOOD))) == {"judgments": GOOD}
    assert decode_column_types(_payload("{}")) == {"judgments": {}}
    assert decode_column_types(_payload(None)) == {"judgments": {}}
    assert decode_column_types(_payload(dict(GOOD))) == {"judgments": GOOD}
    assert decode_column_types({"columns": _COLS, "rows": []}) == {}
    assert decode_column_types({"columns": _COLS}) == {}


# -- what the caller sees ------------------------------------------------------


def _schemas_route(env, state: dict) -> None:
    original = env.upstream._table

    def table(db, name, params):
        if name == "_zeeker_schemas":
            return httpx.Response(200, json=state["body"])
        return original(db, name, params)

    env.upstream._table = table


async def _call(env, tool, args=J):
    env.upstream.reset_records()
    result = await env.client.call_tool(tool, args, raise_on_error=False)
    return result, Counter(env.upstream.paths)


def _types(result) -> dict[str, str]:
    return {c["name"]: c["type"] for c in result.structured_content["data"][0]["columns"]}


_ALL_BAD = {
    **{f"cell_{k}": _payload(v) for k, v in BAD_CELLS.items()},
    **{f"payload_{k}": v for k, v in BAD_PAYLOADS.items()},
}


@pytest.mark.parametrize("body", _ALL_BAD.values(), ids=_ALL_BAD.keys())
async def test_describe_and_query_take_the_fallback_then_recover(body) -> None:
    """First call: success with the fallback types (exactly what an empty
    schema table gives). Next call after upstream recovers: its types."""
    async with legacy_env() as env:
        state = {"body": {"columns": _COLS, "rows": []}}
        _schemas_route(env, state)
        baseline, _ = await _call(env, "describe_table")
        assert not baseline.is_error
        fallback = _types(baseline)

    async with legacy_env() as env:
        state = {"body": body}
        _schemas_route(env, state)
        first, paths = await _call(env, "describe_table")
        assert not first.is_error, first.content[0].text
        assert paths[SCHEMAS] == 1
        assert _types(first) == fallback
        q_first, _ = await _call(env, "query_table")
        assert not q_first.is_error, q_first.content[0].text

        state["body"] = _payload(json.dumps(GOOD))
        recovered, paths = await _call(env, "describe_table")
        assert not recovered.is_error
        assert _types(recovered)["citation"] == "MARKTYPE"
        q_next, _ = await _call(env, "query_table")
        assert not q_next.is_error


async def test_hidden_and_nonexistent_tables_stay_indistinguishable() -> None:
    """While the schema read is malformed, a hidden table and a nonexistent
    one give the same error and the same upstream requests."""
    async with legacy_env() as env:
        _schemas_route(env, {"body": _payload("[]")})
        original = env.upstream._route

        def hide(request):
            response = original(request)
            if request.url.path == f"/{DB}.json":
                body = json.loads(response.content)
                for t in body["tables"]:
                    if t["name"] == "judgments":
                        t["hidden"] = True
                return httpx.Response(200, json=body)
            return response

        env.upstream._route = hide
        nope = {"database": DB, "table": "zz_nope"}
        for tool in ("describe_table", "query_table"):
            await _call(env, tool, nope)  # warm the summary cache first
            hidden, h_paths = await _call(env, tool, J)
            missing, m_paths = await _call(env, tool, nope)
            assert hidden.is_error and missing.is_error
            assert hidden.content[0].text.replace("judgments", "T") == missing.content[
                0
            ].text.replace("zz_nope", "T")
            assert h_paths == m_paths
