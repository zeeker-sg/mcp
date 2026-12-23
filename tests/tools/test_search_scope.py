"""SRCH-1 — choose scope before dispatch (acceptance-matrix row 04).

Drives the real `search` tool through the in-memory MCP client against an
upstream that plays the whole reviewed catalog, in every ranking mode.

"Exercise default, empty database list, explicit database, collection,
JSON-string lists and duplicates. Mixed selectors, unknown IDs, query-only
selection and oversized scope reject before dispatch. No unrelated database
probes."
"""

from __future__ import annotations

import json

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.search_plan import Channel, ScopeProblem
from mcp_zeeker.core.visibility import _INVALID_SCOPE_MESSAGES
from mcp_zeeker.tools import search as search_module
from tests.perf.catalog_upstream import (
    PASSAGE,
    RECORD,
    CatalogUpstream,
    add_synthetic_tables,
    catalog_env,
    synthetic_catalog,
)
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
MARKER = "SECRET_SCOPE_MARKER_9b1e"

DEFAULT_RECORDS = {
    ("sg-law-cookies", "cookies", RECORD),
    ("sg-law-cookies", "judgment_issues", RECORD),
    ("sg-law-cookies", "judgments", RECORD),
    ("sglawwatch", "about_singapore_law", RECORD),
    ("sglawwatch", "commentaries", RECORD),
    ("sglawwatch", "headlines", RECORD),
    ("zeeker-judgements", "judgments", RECORD),
}
DEFAULT_PASSAGES = {
    ("sglawwatch", "about_singapore_law", PASSAGE),
    ("zeeker-judgements", "judgments", PASSAGE),
}
PDPC_RECORDS = {
    ("pdpc", "enforcement_decisions", RECORD),
    ("pdpc", "guidance_by_topic", RECORD),
    ("pdpc", "regulatory_guidance", RECORD),
}
ENFORCEMENT_PASSAGE = {("pdpc", "enforcement_decisions", PASSAGE)}


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(params=RANKINGS)
def ranking(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


async def _search(env, **arguments):
    return await env.client.call_tool("search", {"query": "retention", **arguments})


async def _rejected(env, **arguments) -> str:
    result = await env.client.call_tool(
        "search", {"query": "retention", **arguments}, raise_on_error=False
    )
    assert result.is_error and result.structured_content is None
    assert len(result.content) == 1
    return result.content[0].text


# ---------------------------------------------------------------------------
# Default, empty list, explicit database
# ---------------------------------------------------------------------------


async def test_default_search_contacts_the_three_core_databases_only(ranking) -> None:
    async with catalog_env() as env:
        result = await _search(env)
    up = env.upstream
    assert sorted(up.summaries()) == ["sg-law-cookies", "sglawwatch", "zeeker-judgements"]
    assert up.databases_contacted() == set(config.SEARCH_DEFAULT_DATABASES)
    expected = DEFAULT_RECORDS | (DEFAULT_PASSAGES if ranking != "legacy" else set())
    assert set(up.dispatched()) == expected
    assert len(up.dispatched()) == len(expected), "each target dispatched exactly once"
    assert result.structured_content["pagination"]["failed_tables"] == 0


@pytest.mark.parametrize("empty", [[], "[]", None])
async def test_empty_or_null_databases_equals_the_default(ranking, empty) -> None:
    async with catalog_env() as env:
        default = await _search(env)
        env.upstream.reset_records()
        again = await _search(env, databases=empty)
        assert again.structured_content["data"] == default.structured_content["data"]
        assert again.structured_content["pagination"] == default.structured_content["pagination"]
        assert env.upstream.databases_contacted() == set(config.SEARCH_DEFAULT_DATABASES)


async def test_explicit_database_searches_only_that_database(ranking) -> None:
    async with catalog_env() as env:
        result = await _search(env, databases=["pdpc"])
    up = env.upstream
    assert up.summaries() == ["pdpc"]
    assert up.databases_contacted() == {"pdpc"}
    expected = PDPC_RECORDS | (ENFORCEMENT_PASSAGE if ranking != "legacy" else set())
    assert set(up.dispatched()) == expected
    assert {r["database"] for r in result.structured_content["data"]} == {"pdpc"}


async def test_unknown_database_error_is_preserved(ranking) -> None:
    async with catalog_env() as env:
        text = await _rejected(env, databases=["pdpc", "nope"])
    # Code prefix only: the wording after it belongs to the error catalog.
    assert text.startswith("unknown_database: ")
    assert env.upstream.seen == []


# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------


async def test_enforcement_alone_never_queries_guidance(ranking) -> None:
    async with catalog_env() as env:
        result = await _search(env, collections=["enforcement"])
    up = env.upstream
    assert up.summaries() == ["pdpc"]
    assert up.databases_contacted() == {"pdpc"}
    expected = {("pdpc", "enforcement_decisions", RECORD)}
    if ranking != "legacy":
        expected |= ENFORCEMENT_PASSAGE
    assert set(up.dispatched()) == expected
    assert not any("guidance" in (s.table or "") for s in up.seen)
    rows = result.structured_content["data"]
    assert rows and {r["table"] for r in rows} == {"enforcement_decisions"}


async def test_guidance_and_enforcement_in_one_search(ranking) -> None:
    """The PRD's headline workflow: both collections, one call, only pdpc
    contacted, rows from both with distinct sources."""
    async with catalog_env() as env:
        result = await _search(env, collections=["guidance", "enforcement"], limit=10)
    up = env.upstream
    assert up.databases_contacted() == {"pdpc"}
    expected = PDPC_RECORDS | (ENFORCEMENT_PASSAGE if ranking != "legacy" else set())
    assert set(up.dispatched()) == expected
    rows = result.structured_content["data"]
    tables = {r["table"] for r in rows}
    assert "enforcement_decisions" in tables
    assert tables & {"guidance_by_topic", "regulatory_guidance"}
    # Distinct sources: no URL is shared between a guidance and an enforcement row.
    urls = {r["table"]: {x["url"] for x in rows if x["table"] == r["table"]} for r in rows}
    guidance_urls = urls.get("guidance_by_topic", set()) | urls.get("regulatory_guidance", set())
    assert not guidance_urls & urls["enforcement_decisions"]
    assert all(r["_citation"] for r in rows)


async def test_collection_in_one_database_never_requests_another_summary(ranking) -> None:
    async with catalog_env() as env:
        for cid, db in (("hansard", "sg-parliament"), ("headlines", "sglawwatch")):
            env.upstream.reset_records()
            await _search(env, collections=[cid])
            assert env.upstream.databases_contacted() == {db}, cid
            assert {t[1] for t in env.upstream.dispatched()} <= set(
                config.CATALOG.collection(cid).tables
            )


async def test_json_string_collections_are_accepted(ranking) -> None:
    async with catalog_env() as env:
        as_list = await _search(env, collections=["guidance", "enforcement"])
        seen_list = sorted(env.upstream.dispatched())
        env.upstream.reset_records()
        as_string = await _search(env, collections='["guidance", "enforcement"]')
        assert sorted(env.upstream.dispatched()) == seen_list
    assert as_string.structured_content == as_list.structured_content


async def test_duplicates_and_order_canonicalise(ranking) -> None:
    async with catalog_env() as env:
        once = await _search(env, collections=["guidance", "enforcement"])
        n = len(env.upstream.dispatched())
        env.upstream.reset_records()
        again = await _search(env, collections=["enforcement", "guidance", "enforcement"])
        assert len(env.upstream.dispatched()) == n, "a duplicate ID never dispatches twice"
    assert again.structured_content == once.structured_content


@pytest.mark.parametrize("empty", [[], "[]"])
async def test_empty_databases_with_collections_is_both_selectors(ranking, empty) -> None:
    """PRD SRCH-1 (review comment 13): any non-null `databases` together with
    `collections` is two selectors — including `[]` and its JSON-string
    encoding `"[]"`. Rejected with the fixed literal, zero dispatch."""
    async with catalog_env() as env:
        text = await _rejected(env, databases=empty, collections=["guidance"])
    assert text == _INVALID_SCOPE_MESSAGES[ScopeProblem.BOTH_SELECTORS]
    assert env.upstream.seen == [], "no upstream request before the scope is valid"


# ---------------------------------------------------------------------------
# Rejections — fixed literal, no echo, zero upstream requests
# ---------------------------------------------------------------------------

REJECTIONS = [
    ({"collections": []}, ScopeProblem.COLLECTION_COUNT),
    ({"collections": "[]"}, ScopeProblem.COLLECTION_COUNT),
    ({"collections": ["guidance"] * 10}, ScopeProblem.COLLECTION_COUNT),
    ({"collections": [MARKER]}, ScopeProblem.UNKNOWN_COLLECTION),
    ({"collections": ["guidance", MARKER]}, ScopeProblem.UNKNOWN_COLLECTION),
    ({"collections": ["Guidance"]}, ScopeProblem.UNKNOWN_COLLECTION),
    ({"collections": ["pdpc"]}, ScopeProblem.UNKNOWN_COLLECTION),
    ({"collections": ["citing-cases"]}, ScopeProblem.QUERY_ONLY_COLLECTION),
    ({"collections": ["judgments", "citing-cases"]}, ScopeProblem.QUERY_ONLY_COLLECTION),
    ({"collections": ["guidance"], "databases": ["pdpc"]}, ScopeProblem.BOTH_SELECTORS),
    ({"collections": ["guidance"], "databases": [MARKER]}, ScopeProblem.BOTH_SELECTORS),
    ({"collections": [MARKER], "databases": ["pdpc"]}, ScopeProblem.BOTH_SELECTORS),
    ({"collections": ["guidance"], "databases": []}, ScopeProblem.BOTH_SELECTORS),
    ({"collections": ["guidance"], "databases": "[]"}, ScopeProblem.BOTH_SELECTORS),
]


@pytest.mark.parametrize(("arguments", "problem"), REJECTIONS)
async def test_invalid_scope_is_rejected_before_any_upstream_call(
    ranking, arguments, problem
) -> None:
    async with catalog_env() as env:
        text = await _rejected(env, **arguments)
    assert text == _INVALID_SCOPE_MESSAGES[problem]
    assert text.startswith("invalid_query: ")
    assert MARKER not in text and "retention" not in text
    assert env.upstream.seen == [], "no upstream request before the scope is valid"


async def test_citing_cases_rejection_points_to_query_table() -> None:
    async with catalog_env() as env:
        text = await _rejected(env, collections=["citing-cases"])
    assert "query_table" in text and "citing-cases" in text


async def test_all_nine_collections_is_rejected_as_query_only(ranking) -> None:
    nine = [c.id for c in config.CATALOG.collections]
    async with catalog_env() as env:
        text = await _rejected(env, collections=nine)
        assert env.upstream.seen == []
        # ... and the eight searchable ones together fit the cap.
        searchable = [c for c in nine if c != "citing-cases"]
        result = await _search(env, collections=searchable, limit=100)
    assert text == _INVALID_SCOPE_MESSAGES[ScopeProblem.QUERY_ONLY_COLLECTION]
    assert len(env.upstream.dispatched()) == (19 if ranking == "legacy" else 22)
    assert result.structured_content["pagination"]["failed_tables"] == 0


async def test_query_and_limit_are_validated_before_the_scope() -> None:
    async with catalog_env() as env:
        blank = await env.client.call_tool(
            "search", {"query": "   ", "collections": [MARKER]}, raise_on_error=False
        )
        assert env.upstream.seen == []
    assert blank.content[0].text == "invalid_query: query syntax not supported"


# ---------------------------------------------------------------------------
# 10x unrelated catalog: stable dispatch, oversized scope rejected
# ---------------------------------------------------------------------------


async def test_dispatch_is_stable_and_oversize_rejected_under_a_10x_catalog(
    ranking, monkeypatch
) -> None:
    async def run(env, **arguments):
        env.upstream.reset_records()
        await _search(env, **arguments)
        return sorted(env.upstream.dispatched()), sorted(env.upstream.summaries())

    async with catalog_env() as env:
        base_one = await run(env, collections=["enforcement"])
        base_two = await run(env, collections=["guidance", "enforcement"])
        base_default = await run(env)

    grown = synthetic_catalog(config.CATALOG, collections=90, tables_per_collection=2)
    grown = synthetic_catalog(
        grown, collections=30, tables_per_collection=4, database="pdpc", prefix="other"
    )
    assert len(grown.collections) >= 10 * len(config.CATALOG.collections)
    monkeypatch.setattr(config, "CATALOG", grown)
    upstream = CatalogUpstream()
    add_synthetic_tables(upstream, grown)
    add_synthetic_tables(upstream, grown, prefix="other")
    async with catalog_env(upstream) as env:
        # Same requests, same count, with 120 unrelated collections declared
        # AND present upstream (30 of them in the searched database itself).
        assert await run(env, collections=["enforcement"]) == base_one
        assert await run(env, collections=["guidance", "enforcement"]) == base_two
        assert await run(env) == base_default
        # A synthetic collection is searchable on its own ...
        one, _ = await run(env, collections=["other-0"])
        assert len(one) == 4 and env.upstream.databases_contacted() == {"pdpc"}
        # ... but nine of them (36 pairs) are rejected before dispatch.
        env.upstream.reset_records()
        text = await _rejected(env, collections=[f"other-{i}" for i in range(9)])
        assert text == _INVALID_SCOPE_MESSAGES[ScopeProblem.TOO_BROAD]
        assert "fewer" in text
        assert env.upstream.seen == []
        # The legacy selector is capped too (pdpc now plans far more than 32).
        text = await _rejected(env, databases=["pdpc"])
        assert text == _INVALID_SCOPE_MESSAGES[ScopeProblem.TOO_BROAD]
        assert env.upstream.seen == []


# ---------------------------------------------------------------------------
# Legacy shape, schema, and the row -> plan-target seam
# ---------------------------------------------------------------------------


async def test_collection_search_keeps_the_legacy_row_and_envelope_shape(ranking) -> None:
    async with catalog_env() as env:
        legacy = await _search(env, databases=["pdpc"])
        scoped = await _search(env, collections=["guidance", "enforcement"])
    for result in (legacy, scoped):
        body = result.structured_content
        assert set(body) == {"data", "provenance", "pagination"}
        assert json.loads(result.content[0].text) == body
    # EVID-1: a collection search reports coverage, so its rows carry the
    # evidence labels on top of the legacy row; with them removed the rows
    # are the legacy rows exactly. The legacy (databases=) rows gain nothing.
    from mcp_zeeker.core.evidence import LABEL_KEYS

    stripped = [
        {k: v for k, v in r.items() if k not in LABEL_KEYS}
        for r in scoped.structured_content["data"]
    ]
    assert stripped == legacy.structured_content["data"]
    for row in scoped.structured_content["data"]:
        assert set(LABEL_KEYS) <= set(row)
    for row in legacy.structured_content["data"]:
        assert not set(LABEL_KEYS) & set(row)


async def test_collections_argument_schema_is_flat_optional_and_documented() -> None:
    async with catalog_env() as env:
        tools = {t.name: t for t in await env.client.list_tools()}
    schema = tools["search"].input_schema
    assert schema["required"] == ["query"]
    prop = schema["properties"]["collections"]
    assert prop["default"] is None
    assert {"type": "null"} in prop["anyOf"]
    assert {"type": "array", "items": {"type": "string"}} in prop["anyOf"]
    assert prop["description"] == search_module._collections_field_description()
    for cid in ("judgments", "guidance", "enforcement", "hansard", "citing-cases"):
        assert cid in prop["description"]
    assert "query_table" in prop["description"]
    assert schema.get("additionalProperties") is False
    assert tools["search"].description.endswith(config.TOOL_TRAILER)
    assert "`collections`" in tools["search"].description


async def test_each_merged_row_keeps_its_plan_target(ranking, monkeypatch) -> None:
    """The seam for row-level evidence labels: every served row arrives at
    `_emit_rows` with the plan target (collection, public table, channel)
    that produced it."""
    captured = []
    original = search_module._emit_rows

    def spy(hits, plan, *, coverage, surfaces=None):
        captured.append((hits, plan))
        assert coverage is True  # a collection search always reports coverage
        return original(hits, plan, coverage=coverage, surfaces=surfaces)

    monkeypatch.setattr(search_module, "_emit_rows", spy)
    # Three passages, two matching records: the third passage's parent did
    # not match as a record, so it is a row of its own in every ranked mode.
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "enforcement_decisions", PASSAGE, rows=3)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance", "enforcement"], limit=50)
    (hits, plan) = captured[0]
    assert hits and len(hits) == len(result.structured_content["data"])
    assert [h.row["url"] for h in hits] == [r["url"] for r in result.structured_content["data"]]
    for hit in hits:
        assert hit.target in plan.targets
        assert hit.target.database == hit.row["database"]
        assert hit.target.table == hit.row["table"]
        assert hit.target.collection == (
            "enforcement" if hit.row["table"] == "enforcement_decisions" else "guidance"
        )
    channels = {h.target.channel for h in hits}
    assert Channel.RECORD in channels
    if ranking == "bm25":
        # Round-robin: a passage folds into its own parent record (SRCH-1),
        # and a passage whose parent did not match keeps its own row.
        assert Channel.PASSAGE in channels
        urls = [h.row["url"] for h in hits if h.row["table"] == "enforcement_decisions"]
        assert len(urls) == len(set(urls)) == 3
