"""EVID-1 (review comment 6, level 08): the locator guard on EVERY public
table accepts only a usable link.

Level 02 gave the two guidance tables a locator and a blank check. This
level declares a locator for all 20 public record tables and cites passages
through their parent. A placeholder ("unavailable"), a relative link or a
non-string in the locator column used to pass, and came out as a citation
and a lookup pointing at the unusable value. Every route now uses
`core.citation.locator_url_usable`: a string starting with http:// or
https:// with a host that has no whitespace; nothing stricter (a space in the
path is real publisher data and stays citable, emitted as stored).
"""

from __future__ import annotations

import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.citation import locator_url_usable
from tests.core.evidence_fusion_scenarios import snapshot_row
from tests.perf.catalog_upstream import RECORD, catalog_env
from tests.perf.harness import freeze_retrieved_at
from tests.tools.test_evidence_citability import (
    _FRAGMENTS,
    EXPECTED_LOCATORS,
    FETCHABLE_TABLES,
    PUBLIC_RECORD_TABLES,
    SEARCHABLE_TABLES,
    UNAVAILABLE_CALL,
    UNAVAILABLE_SEARCH,
    _collection_of,
)
from tests.tools.test_search_evidence import FilteringUpstream

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
UNUSABLE = {
    "placeholder": "unavailable",
    "relative": "/gd/s/2026_SGHC_10",
    "no_scheme": "www.example.test/x",
    "no_host": "https://",
    "space_in_host": "https://exa mple.test/x",
    "non_string": 12345,
}
USABLE = {
    "plain": "https://example.test/doc/1",
    "space_in_path": "https://example.test/files/annex b (1 feb 2021).pdf",
    "upper_scheme": "HTTPS://Example.test/doc/1",
}


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


def _rows(db: str, table: str, value: object) -> list[dict]:
    locator = EXPECTED_LOCATORS[(db, table)]
    return [snapshot_row(db, table, i, **{locator: value}) for i in range(2)]


def test_every_declared_locator_is_a_url_column() -> None:
    """The guard validates URLs, so every declared locator must be a URL
    column: by name, and by the value the schema-snapshot rows carry."""
    assert set(config.CITATION_LOCATOR_COLUMNS.values()) == {
        "source_url",
        "decision_url",
        "page_url",
        "item_url",
        "link",
        "source_link",
    }
    assert config.CITATION_LOCATOR_COLUMNS == EXPECTED_LOCATORS
    for (db, table), locator in EXPECTED_LOCATORS.items():
        assert locator_url_usable(snapshot_row(db, table, 0)[locator])
        # Where the table has a fetch key, it is the same column.
        url_column = config.URL_COLUMNS.get(f"{db}.{table}")
        assert url_column in (None, locator)


# ---------------------------------------------------------------------------
# query_table — every public table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unusable", list(UNUSABLE))
@pytest.mark.parametrize("db_table", PUBLIC_RECORD_TABLES, ids=lambda k: ".".join(k))
async def test_query_table_row_with_an_unusable_locator_fails_the_call(db_table, unusable) -> None:
    db, table = db_table
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, _rows(db, table, UNUSABLE[unusable]))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table", {"database": db, "table": table}, raise_on_error=False
        )
    assert result.is_error
    assert result.content[0].text == UNAVAILABLE_CALL


@pytest.mark.parametrize("usable", list(USABLE))
@pytest.mark.parametrize("db_table", PUBLIC_RECORD_TABLES, ids=lambda k: ".".join(k))
async def test_query_table_emits_a_usable_locator_as_stored(db_table, usable) -> None:
    db, table = db_table
    locator = EXPECTED_LOCATORS[(db, table)]
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, _rows(db, table, USABLE[usable]))
    async with catalog_env(up) as env:
        result = await env.client.call_tool("query_table", {"database": db, "table": table})
    rows = result.structured_content["data"]
    assert len(rows) == 2
    for row in rows:
        assert USABLE[usable] in row["_citation"]
        if locator in row:
            assert row[locator] == USABLE[usable]


# ---------------------------------------------------------------------------
# search — every searchable table, every ranking mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ranking", RANKINGS)
@pytest.mark.parametrize("unusable", ["placeholder", "relative", "non_string"])
@pytest.mark.parametrize("db_table", SEARCHABLE_TABLES, ids=lambda k: ".".join(k))
async def test_search_target_with_an_unusable_locator_fails_explicitly(
    monkeypatch, ranking, db_table, unusable
) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    db, table = db_table
    value = UNUSABLE[unusable]
    up = FilteringUpstream(rows=1)
    up.set_rows(db, table, RECORD, _rows(db, table, value))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search",
            {"query": "retention", "collections": [_collection_of(db, table)]},
            raise_on_error=False,
        )
    if result.is_error:
        # Every other target of the collection also failed (or none exists).
        assert result.content[0].text == UNAVAILABLE_SEARCH
        return
    body = result.structured_content
    target = next(
        t
        for t in body["pagination"]["coverage"]["targets"]
        if t["table"] == table and t["channel"] == "record"
    )
    assert target["status"] == "failed" and target["reason"] == "uncitable_record"
    for row in body["data"]:
        # No row, citation or lookup carries the unusable value.
        assert locator_url_usable(row["url"]) and row["url"] in row["_citation"]
        assert row["url"] != value
        assert value not in list((row.get("lookup") or {}).values())


@pytest.mark.parametrize("ranking", RANKINGS)
@pytest.mark.parametrize("db_table", SEARCHABLE_TABLES, ids=lambda k: ".".join(k))
async def test_search_serves_a_link_with_a_space_in_its_path(
    monkeypatch, ranking, db_table
) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    db, table = db_table
    value = USABLE["space_in_path"]
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, _rows(db, table, value)[:1])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search", {"query": "retention", "collections": [_collection_of(db, table)]}
        )
    rows = [r for r in result.structured_content["data"] if r["table"] == table]
    assert rows and all(r["url"] == value and value in r["_citation"] for r in rows)
    target = next(
        t
        for t in result.structured_content["pagination"]["coverage"]["targets"]
        if t["table"] == table and t["channel"] == "record"
    )
    assert target["status"] == "completed"


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unusable", ["placeholder", "relative", "non_string"])
@pytest.mark.parametrize("db_table", FETCHABLE_TABLES, ids=lambda k: ".".join(k))
async def test_fetch_row_with_an_unusable_locator_fails_the_call(
    monkeypatch, db_table, unusable
) -> None:
    """The row fetch finds is uncitable when its locator is unusable. The
    locator is the fetch key, so the only way there is an upstream that
    ignores the key — play that."""
    db, table = db_table
    locator = EXPECTED_LOCATORS[(db, table)]
    url = "https://example.test/fetch/1"
    bad = snapshot_row(db, table, 0, **{locator: UNUSABLE[unusable]})
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, [bad])
    monkeypatch.setattr(
        FilteringUpstream,
        "_respond",
        lambda self, seen, request: (
            httpx.Response(
                200,
                json={
                    "rows": [bad],
                    "next": None,
                    "truncated": False,
                    "filtered_table_rows_count": 1,
                },
            )
            if seen.kind == "other" and seen.table == table
            else super(FilteringUpstream, self)._respond(seen, request)
        ),
    )
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "fetch", {"database": db, "table": table, "url": url}, raise_on_error=False
        )
    assert result.is_error and result.content[0].text == UNAVAILABLE_CALL


# ---------------------------------------------------------------------------
# Passages: the parent's locator goes through the same check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("unusable", ["placeholder", "relative"])
@pytest.mark.parametrize("db_table", sorted(_FRAGMENTS), ids=lambda k: k[1])
async def test_passage_of_a_parent_with_an_unusable_locator_fails_the_call(
    db_table, unusable
) -> None:
    """A fragment row is cited as `<parent locator> at [pinpoint]`. A parent
    whose stored URL is a placeholder cannot be cited, so the joined read
    fails closed instead of returning `unavailable at [7]`."""
    db, table = db_table
    parent_table, url_col, fk = _FRAGMENTS[(db, table)]
    value = UNUSABLE[unusable]
    up = FilteringUpstream(rows=0)
    up.set_rows(
        db, parent_table, RECORD, [snapshot_row(db, parent_table, 0, id="P1", **{url_col: value})]
    )
    up.set_rows(
        db, table, RECORD, [snapshot_row(db, table, 0, id="P1_0", paragraph_number=7, **{fk: "P1"})]
    )
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table",
            {
                "database": db,
                "table": table,
                "filters": [{"column": url_col, "op": "exact", "value": value}],
            },
            raise_on_error=False,
        )
    assert result.is_error, result.structured_content
    assert result.content[0].text == UNAVAILABLE_CALL
