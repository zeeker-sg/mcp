"""R12 sibling (second review) — the `/-/metadata.json` document is cached
only if the parts the server reads have the shape it relies on.

Invariant: `MetadataCache` keeps a fetched document only when `databases` is
an object of objects whose `license` / `license_url` are strings (or absent),
whose `tables` is an object of objects, and whose table `description` and
column descriptions are strings (or absent). Anything else is a failed
refresh: the existing stale-on-error path (previous document, else the
config fallbacks), never kept, so the next call fetches again.

Before the fix a document such as `{"databases": {"zeeker-judgements": []}}`
was cached for the metadata TTL and every `list_tables` / `describe_table`
for that database failed with an unmapped AttributeError until it expired.
"""

from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.metadata_cache import MetadataCache
from tests.perf.harness import FIXTURES, _load, legacy_env

DB = "zeeker-judgements"
META = "/-/metadata.json"
_GOOD_DESC = "MARK table description"


def _good() -> dict:
    return {"databases": {DB: {"tables": {"judgments": {"description": _GOOD_DESC}}}}}


def _db(value) -> dict:
    return {"databases": {DB: value}}


def _table(value) -> dict:
    return _db({"tables": {"judgments": value}})


BAD_DOCS = {
    "not_an_object": [],
    "databases_list": {"databases": [DB]},
    "database_list": _db([]),
    "database_string": _db("x"),
    "tables_list": _db({"tables": ["judgments"]}),
    "table_list": _table([]),
    "table_string": _table("description"),
    "description_number": _table({"description": 5}),
    "columns_list": _table({"columns": ["citation"]}),
    "column_description_number": _table({"columns": {"citation": 5}}),
    "license_number": _db({"license": 5}),
    "license_url_list": _db({"license_url": ["x"]}),
}


def test_the_captured_production_document_is_accepted() -> None:
    """The validator must not reject the real upstream shape."""
    from mcp_zeeker.core.metadata_cache import normalize_metadata

    doc = _load(FIXTURES / "database_metadata" / "_global_metadata.json")
    assert DB in normalize_metadata(doc)


def test_odd_entries_outside_the_served_databases_are_tolerated() -> None:
    """Only what is looked up is checked: a list under the `*` defaults or
    under a database the server does not serve does not fail the document
    (a rejected document is re-fetched on every lookup)."""
    from mcp_zeeker.core.metadata_cache import normalize_metadata

    doc = _good()
    doc["databases"]["*"] = {"tables": []}
    doc["databases"]["zz-unserved"] = []
    assert normalize_metadata(doc)[DB] == _good()["databases"][DB]


@pytest.mark.parametrize("doc", BAD_DOCS.values(), ids=BAD_DOCS.keys())
async def test_cold_malformed_document_is_not_cached(doc) -> None:
    calls: list[str] = []
    state = {"doc": doc}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=state["doc"])

    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(handler)
    ) as http:
        cache = MetadataCache(http, config.UPSTREAM_URL, ttl=300)
        # First call: no exception, the config fallbacks.
        assert await cache.get_table_metadata(DB, "judgments") is None
        assert await cache.get_column_description(DB, "judgments", "citation") is None
        assert await cache.license_for(DB) == config.LICENSES.get(DB, ("", ""))
        assert cache.license_for_sync(DB) == config.LICENSES.get(DB, ("", ""))
        assert cache._data is None, "nothing malformed is cached"
        # Corrected upstream is read on the very next call.
        state["doc"] = _good()
        before = len(calls)
        meta = await cache.get_table_metadata(DB, "judgments")
        assert len(calls) == before + 1
        assert meta == {"description": _GOOD_DESC}


@pytest.mark.parametrize(
    "doc", [BAD_DOCS["database_list"], BAD_DOCS["description_number"]], ids=["db", "desc"]
)
async def test_warm_document_expiring_into_a_malformed_one_keeps_the_old(doc) -> None:
    state = {"doc": _good()}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=state["doc"])

    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(handler)
    ) as http:
        cache = MetadataCache(http, config.UPSTREAM_URL, ttl=300)
        assert (await cache.get_table_metadata(DB, "judgments"))["description"] == _GOOD_DESC
        state["doc"] = doc
        cache._last_fetch = float("-inf")
        meta = await cache.get_table_metadata(DB, "judgments")
        assert meta == {"description": _GOOD_DESC}  # stale-on-error, as before
        assert cache._data == {DB: _good()["databases"][DB]}


@pytest.mark.parametrize("tool", ["list_tables", "describe_table"])
@pytest.mark.parametrize("doc", [BAD_DOCS["database_list"], BAD_DOCS["table_list"]])
async def test_tools_answer_and_recover(tool, doc) -> None:
    args = {"database": DB} if tool == "list_tables" else {"database": DB, "table": "judgments"}
    async with legacy_env() as env:
        state = {"doc": doc}
        original = env.upstream._route

        def route(request):
            if request.url.path == META:
                return httpx.Response(200, json=state["doc"])
            return original(request)

        env.upstream._route = route
        env.upstream.reset_records()
        first = await env.client.call_tool(tool, args, raise_on_error=False)
        assert not first.is_error, first.content[0].text
        state["doc"] = _good()
        env.upstream.reset_records()
        again = await env.client.call_tool(tool, args, raise_on_error=False)
        assert not again.is_error
        assert Counter(env.upstream.paths)[META] == 1
        assert _GOOD_DESC in json.dumps(again.structured_content)
