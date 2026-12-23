"""PUB-1: `query_table` and `describe_table` need the structured-query grant.

A table can be public through another operation (here: record search only).
Table membership in the public surface is then not enough to serve its schema
or rows. A search-only table must fail `describe_table` / `query_table`
exactly like a nonexistent table — same error text, same upstream requests —
and must not be offered by the structured-query browsing surfaces
(`list_tables`, `list_databases.table_count`), while staying searchable.
"""

from __future__ import annotations

import dataclasses

import pytest

from mcp_zeeker import config
from tests.perf.harness import FIXTURES, FakeUpstream, _load, freeze_retrieved_at
from tests.test_catalog_publication import _strip_request_id, marker_env

# Public in the captured fixtures, searchable on records, URL-keyed.
DB = "sglawwatch"
TABLE = "headlines"
NOPE = "zz_nope_tbl_sq"


def _search_only(monkeypatch, db: str = DB, table: str = TABLE) -> None:
    tables = tuple(
        dataclasses.replace(t, structured_query=False)
        if (t.database, t.table) == (db, table)
        else t
        for t in config.CATALOG.tables
    )
    monkeypatch.setattr(config, "CATALOG", dataclasses.replace(config.CATALOG, tables=tables))


async def _call(tool: str, args: dict):
    upstream = FakeUpstream()
    async with marker_env(upstream) as (client, _):
        result = await client.call_tool(tool, args, raise_on_error=False)
    return result, list(upstream.paths)


@pytest.mark.parametrize(
    "tool,extra",
    [
        ("describe_table", {}),
        ("query_table", {}),
        ("query_table", {"columns": ["title"], "limit": 1}),
        (
            "query_table",
            {"filters": [{"column": "title", "op": "contains", "value": "court"}]},
        ),
    ],
    ids=["describe", "query-default", "query-columns", "query-filter"],
)
async def test_search_only_table_fails_like_an_unknown_table(tool, extra, monkeypatch):
    freeze_retrieved_at(monkeypatch)
    _search_only(monkeypatch)
    denied, denied_paths = await _call(tool, {"database": DB, "table": TABLE, **extra})
    missing, missing_paths = await _call(tool, {"database": DB, "table": NOPE, **extra})
    assert denied.is_error and missing.is_error
    expected = _strip_request_id(missing.content[0].text).replace(NOPE, TABLE)
    assert _strip_request_id(denied.content[0].text) == expected
    assert expected.startswith("unknown_table:")
    # Same upstream requests: the denial happens before any schema/row work.
    assert denied_paths == missing_paths


async def test_search_only_table_stays_searchable(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    _search_only(monkeypatch)
    upstream = FakeUpstream()
    async with marker_env(upstream) as (client, _):
        res = await client.call_tool("search", {"query": "court", "databases": [DB]})
        # fetch has its own grant (URL fetch) and stays open.
        link = _load(FIXTURES / "sglawwatch__headlines__light.json")["rows"][0]["source_link"]
        fetched = await client.call_tool(
            "fetch", {"database": DB, "table": TABLE, "url": link}, raise_on_error=False
        )
    assert not res.is_error
    assert f"/{DB}/{TABLE}.json" in upstream.paths
    assert not fetched.is_error, fetched.content[0].text


async def test_search_only_table_is_not_listed_or_counted(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    async with marker_env(FakeUpstream()) as (client, _):
        tables_before = await client.call_tool("list_tables", {"database": DB})
        dbs_before = await client.call_tool("list_databases", {})
    _search_only(monkeypatch)
    async with marker_env(FakeUpstream()) as (client, _):
        tables_after = await client.call_tool("list_tables", {"database": DB})
        dbs_after = await client.call_tool("list_databases", {})

    def names(res):
        return [r["name"] for r in res.structured_content["data"]]

    def count(res):
        return {r["name"]: r["table_count"] for r in res.structured_content["data"]}[DB]

    assert TABLE in names(tables_before)
    assert TABLE not in names(tables_after)
    assert count(dbs_after) == count(dbs_before) - 1
    # table_count keeps matching what list_tables lists.
    assert count(dbs_after) == len(names(tables_after))


def test_catalog_rejects_a_query_table_lookup_on_a_table_without_the_grant(monkeypatch):
    # The guidance collection tells callers to use query_table on its tables.
    _search_only(monkeypatch, "pdpc", "guidance_by_topic")
    problems = config.CATALOG.problems()
    assert any("guidance" in p and "query_table" in p for p in problems), problems
